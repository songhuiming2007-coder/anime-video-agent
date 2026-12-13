// Spec 11/12 停机点（script / voice / time.read / cover.import）单一职责操作模块。
// I1：本模块对 data/ 零写入、零 mkdir、零 spawn（所有 core 调用均经注入的 core 回调）。
import type { ConfirmOptions } from "../shared/lifecycle";
import {
  IMPORT_COVER_MAX_BYTES,
  SAVE_SCRIPT_MAX_BYTES,
  VOICE_PARSE_MAX_BYTES,
} from "../shared/constants";
import { parseLossless } from "../shared/losslessJson";
import { parseVoiceInfo } from "../shared/voiceInfo";
import { reduceHumanTime, type HumanTimeRecord } from "../shared/humanTime";
import type {
  ImportedCoverJson,
  SavedFingerprintJson,
  ScriptStatJson,
  TimeReadJson,
  VoiceCheckJson,
  VoiceInfoJson,
  VoicePatchJson,
} from "../shared/protocol";
import type { FsRead } from "./fsio";
import type { EpisodeEntry } from "./episodes";
import { REVIEW_RE, type CoreResult, type SpawnTag, type Template, type TemplateArgs, type VoiceReadingArgs } from "./spawner";
import { fingerOf, formatBytes, linesOf, RpcFail } from "./hostReadUtils";

export interface StopPointHost {
  readonly fs: FsRead;
  readonly losslessJson: boolean;
  confirm(title: string, detail: string, opts?: ConfirmOptions): Promise<boolean>;
  core<T extends Template>(t: T, args: TemplateArgs[T], tag?: SpawnTag, stdinData?: string | Uint8Array): Promise<CoreResult>;
}

/** D50-A S6：RPC 参数 → 读音参数（只取声明过的键；core 再校验二选一） */
export function readingOf(p: Record<string, string | undefined>): VoiceReadingArgs {
  const a: VoiceReadingArgs = { word: p.word ?? "" };
  if (p.pinyin !== undefined) a.pinyin = p.pinyin;
  if (p.homophone !== undefined) a.homophone = p.homophone;
  if (p.expect !== undefined) a.expect = p.expect;
  if (p.latin !== undefined) a.latin = p.latin;
  return a;
}

/** Spec 11/12 停机点（script / voice / time.read / cover.import）操作集合。 */
export class StopPointOps {
  constructor(private readonly host: StopPointHost) {}

  /** 编辑器的基线指纹（只读；两项都缺席 = 既无正稿也无草稿）。 */
  scriptStat(e: EpisodeEntry): ScriptStatJson {
    return {
      script: fingerOf(this.host.fs, `${e.abs}/02-script.md`),
      draft: fingerOf(this.host.fs, `${e.abs}/02-script.draft.md`),
    };
  }

  /**
   * 保存正文（指纹不符即拒存）。stdout 指纹经 `parseLossless` 解析：
   * `mtime_ns` 是约 1.8e18 的纳秒值，普通 `JSON.parse` 丢精度后「刚存完就冲突」（Spec 11 红队 🟡-2）。
   */
  async scriptSave(e: EpisodeEntry, text: string, expectSize: string, expectMtimeNs: string): Promise<SavedFingerprintJson> {
    if (!this.host.losslessJson) throw new RpcFail("E_CAPABILITY", "当前运行环境不支持高精度文件校验，无法校验保存结果");
    if (Buffer.byteLength(text, "utf-8") > SAVE_SCRIPT_MAX_BYTES) throw new RpcFail("E_BAD_REQUEST", `正文超过 ${formatBytes(SAVE_SCRIPT_MAX_BYTES)} 上限`);
    const r = await this.host.core("SAVE_SCRIPT", { ep: e.abs, size: expectSize, mtimeNs: expectMtimeNs }, {}, text);
    const tails = { stdoutTail: r.stdoutTail, stderrTail: r.stderrTail };
    if (r.timedOut) throw new RpcFail("E_TIMEOUT", "保存超时，请刷新确认磁盘版本", tails);
    if (r.code !== 0) {
      const msg = r.stderrTail.trim() || `保存失败（core 退出码 ${r.code ?? `信号 ${r.signal}`}）`;
      throw new RpcFail(msg.includes("磁盘版本已变") ? "E_STALE" : "E_CORE", msg, tails);
    }
    let parsed: unknown;
    try {
      parsed = parseLossless(r.stdoutTail.trim());
    } catch {
      parsed = null;
    }
    const fp = parsed as { size?: unknown; mtime_ns?: unknown } | null;
    if (!fp || typeof fp.size !== "number" || typeof fp.mtime_ns !== "bigint") {
      throw new RpcFail("E_CORE", "core 未返回可信的新指纹，请刷新后重试", tails);
    }
    return { size: fp.size, mtimeNs: fp.mtime_ns.toString() };
  }

  /** 封板：有草稿且有改动走 `git diff --no-index`，缺草稿/免改时落显式封板留痕（D182）。 */
  async scriptSeal(e: EpisodeEntry): Promise<{ bytes: number }> {
    const r = await this.host.core("SEAL_SCRIPT", { ep: e.abs });
    const tails = { stdoutTail: r.stdoutTail, stderrTail: r.stderrTail };
    if (r.timedOut) throw new RpcFail("E_TIMEOUT", "封板超时", tails);
    if (r.code !== 0) throw new RpcFail("E_CORE", r.stderrTail.trim() || `封板失败（core 退出码 ${r.code ?? `信号 ${r.signal}`}）`, tails);
    const n = Number.parseInt(r.stdoutTail.trim(), 10);
    return { bytes: Number.isFinite(n) ? n : 0 };
  }

  /** 机检：PASS/FAIL/INFO 原文照传，UI 不解析判定语义（退出码 1 = 有 FAIL，不是错误）。 */
  async scriptCheck(e: EpisodeEntry): Promise<{ code: number | null; stdoutTail: string; stderrTail: string }> {
    const scriptAbs = `${e.abs}/02-script.md`;
    if (fingerOf(this.host.fs, scriptAbs) === null) throw new RpcFail("E_STALE", "找不到 02-script.md");
    const r = await this.host.core("CHECK_SCRIPT", { scriptAbs });
    if (r.timedOut) throw new RpcFail("E_TIMEOUT", "机检超时", { stdoutTail: r.stdoutTail, stderrTail: r.stderrTail });
    return { code: r.code, stdoutTail: r.stdoutTail, stderrTail: r.stderrTail };
  }

  async voiceInfo(e: EpisodeEntry): Promise<VoiceInfoJson> {
    const r = await this.host.core("VOICE_INFO", { ep: e.abs });
    const tails = { stdoutTail: r.stdoutTail, stderrTail: r.stderrTail };
    if (r.timedOut) throw new RpcFail("E_TIMEOUT", "voice-info 超时", tails);
    if (r.code !== 0) throw new RpcFail("E_CORE", r.stderrTail.trim() || "voice-info 失败", tails);
    const parsed = parseVoiceInfo((r.stdoutFull ?? r.stdoutTail).trim());
    if (!parsed.ok) throw new RpcFail("E_CORE", "core 的 /voice-info 输出不符合 schema v1", tails);
    return parsed.info;
  }

  async voiceParse(e: EpisodeEntry, text: string): Promise<VoicePatchJson> {
    if (Buffer.byteLength(text, "utf-8") > VOICE_PARSE_MAX_BYTES) throw new RpcFail("E_BAD_REQUEST", `纠错原文超过 ${formatBytes(VOICE_PARSE_MAX_BYTES)} 上限`);
    const r = await this.host.core("VOICE_PARSE", { ep: e.abs }, {}, text);
    const tails = { stdoutTail: r.stdoutTail, stderrTail: r.stderrTail };
    if (r.timedOut) throw new RpcFail("E_TIMEOUT", "解析超时", tails);
    if (r.code !== 0) throw new RpcFail("E_CORE", r.stderrTail.trim() || "纠错原文解析失败", tails);
    try {
      return JSON.parse(r.stdoutTail.trim()) as VoicePatchJson;
    } catch {
      throw new RpcFail("E_CORE", "core 的 /voice-parse 输出不是 JSON", tails);
    }
  }

  /** 落盘：stdin 传原文（core 重新解析）。跨进程只回读条目 dict，不回传解析结果（Spec 11 §2.3）。 */
  async voiceAdd(e: EpisodeEntry, text: string): Promise<Record<string, unknown>> {
    if (Buffer.byteLength(text, "utf-8") > VOICE_PARSE_MAX_BYTES) throw new RpcFail("E_BAD_REQUEST", `纠错原文超过 ${formatBytes(VOICE_PARSE_MAX_BYTES)} 上限`);
    const r = await this.host.core("VOICE_ADD", { ep: e.abs }, {}, text);
    const tails = { stdoutTail: r.stdoutTail, stderrTail: r.stderrTail };
    if (r.timedOut) throw new RpcFail("E_TIMEOUT", "纠错落盘超时", tails);
    if (r.code !== 0) throw new RpcFail("E_CORE", r.stderrTail.trim() || "纠错落盘失败", tails);
    try {
      const v = JSON.parse(r.stdoutTail.trim()) as unknown;
      if (typeof v !== "object" || v === null || Array.isArray(v)) throw new Error("not an object");
      return v as Record<string, unknown>;
    } catch {
      throw new RpcFail("E_CORE", "core 的 /voice-add 输出不是 JSON 对象", tails);
    }
  }

  async voiceRevert(e: EpisodeEntry, label: string): Promise<null> {
    const r = await this.host.core("VOICE_REVERT", { ep: e.abs, label });
    if (r.timedOut) throw new RpcFail("E_TIMEOUT", "回滚超时", { stderrTail: r.stderrTail });
    if (r.code !== 0) throw new RpcFail("E_CORE", r.stderrTail.trim() || `回滚失败（core 退出码 ${r.code}）`, { stderrTail: r.stderrTail });
    return null;
  }

  async voiceRetract(e: EpisodeEntry, id: string): Promise<null> {
    const r = await this.host.core("VOICE_RETRACT", { ep: e.abs, id });
    if (r.timedOut) throw new RpcFail("E_TIMEOUT", "撤回超时", { stderrTail: r.stderrTail });
    if (r.code !== 0) throw new RpcFail("E_CORE", r.stderrTail.trim() || `撤回失败（core 退出码 ${r.code}）`, { stderrTail: r.stderrTail });
    return null;
  }

  /** done：本地可回滚的增量重配（无超时、app 退出不发信号、进度经 events.jsonl 观测；S8-R16/R17）。 */
  async voiceApplyPatch(e: EpisodeEntry): Promise<{ started: boolean }> {
    const r = await this.host.core("RUN_TTS_APPLY_PATCH", { ep: e.abs });
    const tails = { stdoutTail: r.stdoutTail, stderrTail: r.stderrTail };
    if (r.timedOut) throw new RpcFail("E_TIMEOUT", "增量重配超时", tails);
    if (r.code !== 0) throw new RpcFail("E_CORE", r.stderrTail.trim() || `增量重配失败（退出码 ${r.code ?? `信号 ${r.signal}`}）`, tails);
    return { started: true };
  }

  /** D50-A S6：读音核对（只读）。core 退出码 1 = 核对不通过——这是结果不是故障，原文行照传 */
  async voiceCheck(e: EpisodeEntry, a: VoiceReadingArgs): Promise<VoiceCheckJson> {
    void e;
    const r = await this.host.core("VOICE_CHECK", a);
    if (r.timedOut) throw new RpcFail("E_TIMEOUT", "读音核对超时", { stderrTail: r.stderrTail });
    if (r.code !== 0 && r.code !== 1) throw new RpcFail("E_CORE", r.stderrTail.trim() || "读音核对失败", { stderrTail: r.stderrTail });
    return { ok: r.code === 0, lines: linesOf(r.stdoutTail, r.stderrTail) };
  }

  /** D50-A S6：写全局读音表一个键。人点了「记下」还要过一道原生确认框：它影响所有作品、所有期 */
  async voiceGlobal(e: EpisodeEntry, a: VoiceReadingArgs, supersede: boolean): Promise<VoiceCheckJson> {
    const what =
      a.pinyin !== undefined ? `拼音直注 ${a.word} → ${a.pinyin}` : a.latin !== undefined ? `英文改写 ${a.word} → ${a.latin}` : `同音字 ${a.word} → ${a.homophone ?? ""}`;
    if (!(await this.host.confirm("写入全局读音表？", `config/voice.json：${what}${supersede ? "（并删除另一张表的同名条目）" : ""}。影响所有作品、所有期。`, { kind: "warning", confirmLabel: "写入全局表" }))) {
      return { ok: false, lines: ["已取消，未写入"] };
    }
    const r = await this.host.core("VOICE_GLOBAL", { ...a, ep: e.abs, supersede });
    if (r.timedOut) throw new RpcFail("E_TIMEOUT", "写全局读音表超时", { stderrTail: r.stderrTail });
    return { ok: r.code === 0, lines: linesOf(r.stdoutTail, r.stderrTail) };
  }

  /** D50-A S7：03.5 卡内打点 → manifest 的 human_review（合并写，不重合成） */
  async voiceReview(e: EpisodeEntry, review: string): Promise<VoiceCheckJson> {
    if (!REVIEW_RE.test(review)) throw new RpcFail("E_BAD_REQUEST", `打点格式不对：${review}`);
    const r = await this.host.core("TTS_REVIEW", { ep: e.abs, review });
    if (r.timedOut) throw new RpcFail("E_TIMEOUT", "打点超时", { stderrTail: r.stderrTail });
    if (r.code !== 0) throw new RpcFail("E_CORE", r.stderrTail.trim() || "打点失败", { stderrTail: r.stderrTail });
    return { ok: true, lines: linesOf(r.stdoutTail, "") };
  }

  async voiceReTts(e: EpisodeEntry): Promise<{ started: boolean }> {
    const r = await this.host.core("RUN_TTS", { ep: e.abs });
    const tails = { stdoutTail: r.stdoutTail, stderrTail: r.stderrTail };
    if (r.code !== 0) throw new RpcFail("E_CORE", r.stderrTail.trim() || `重配失败（退出码 ${r.code ?? `信号 ${r.signal}`}）`, tails);
    return { started: true };
  }

  /** H7：一键清除已失效的 .apply_patch.lock（core 复核 pid 已不在才删，仍在跑则拒删） */
  async voiceClearStaleLock(e: EpisodeEntry): Promise<{ lines: string[] }> {
    const r = await this.host.core("CLEAR_TTS_STALE_LOCK", { ep: e.abs });
    const tails = { stdoutTail: r.stdoutTail, stderrTail: r.stderrTail };
    if (r.timedOut) throw new RpcFail("E_TIMEOUT", "清理残留锁超时", tails);
    if (r.code !== 0) throw new RpcFail("E_CORE", r.stderrTail.trim() || `清理残留锁失败（退出码 ${r.code ?? `信号 ${r.signal}`}）`, tails);
    return { lines: linesOf(r.stdoutTail, "") };
  }

  /** 人时读数：host 直读 `human_time.json`（整文件 `os.replace` 替换，与 approvals_store 同一安全论证；A4）。 */
  timeRead(e: EpisodeEntry): TimeReadJson {
    let records: HumanTimeRecord[] = [];
    try {
      const raw = JSON.parse(Buffer.from(this.host.fs.readFile(`${e.abs}/human_time.json`)).toString("utf-8")) as unknown;
      if (Array.isArray(raw)) records = raw as HumanTimeRecord[];
    } catch {
      records = [];
    }
    return reduceHumanTime(records);
  }

  /** 封面导入：字节走 stdin（core 侧限流 + 完整解码 + 不重编码落盘，Spec 12 §2.1）。 */
  async coverImport(e: EpisodeEntry, name: string, bytes: unknown): Promise<ImportedCoverJson> {
    if (!(bytes instanceof Uint8Array)) throw new RpcFail("E_BAD_REQUEST", "bytes 必须是字节数组");
    if (bytes.byteLength === 0) throw new RpcFail("E_BAD_REQUEST", "空的图片字节");
    if (bytes.byteLength > IMPORT_COVER_MAX_BYTES) throw new RpcFail("E_BAD_REQUEST", `图片大小超过 ${formatBytes(IMPORT_COVER_MAX_BYTES)} 上限`);
    const r = await this.host.core("IMPORT_COVER", { ep: e.abs, name }, {}, bytes);
    const tails = { stdoutTail: r.stdoutTail, stderrTail: r.stderrTail };
    if (r.timedOut) throw new RpcFail("E_TIMEOUT", "导入超时", tails);
    if (r.code === 2) throw new RpcFail("E_BAD_REQUEST", r.stderrTail.trim() || "导入参数不合法", tails);
    if (r.code !== 0) throw new RpcFail("E_CORE", r.stderrTail.trim() || `导入失败（core 退出码 ${r.code}）`, tails);
    try {
      const v = JSON.parse(r.stdoutTail.trim()) as ImportedCoverJson;
      if (typeof v.path !== "string") throw new Error("bad path");
      return v;
    } catch {
      throw new RpcFail("E_CORE", "core 的 /import-cover 输出不是合法 JSON", tails);
    }
  }
}
