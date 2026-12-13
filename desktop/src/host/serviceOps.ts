// host 服务纯辅助函数、只读树遍历与停机点（Spec 11/12：script/voice/time/cover）操作模块。
// I1：本模块对 data/ 零写入、零 mkdir、零 spawn（所有 core 调用均经注入的 core 回调）。
import * as fs from "node:fs";
import { join } from "node:path";
import type { ConfirmOptions } from "../shared/lifecycle";
import type { Reach } from "../shared/contracts";
import { formatRelTime } from "../shared/relTime";
import {
  IMPORT_COVER_MAX_BYTES,
  SAVE_SCRIPT_MAX_BYTES,
  VOICE_PARSE_MAX_BYTES,
} from "../shared/constants";
import { parseLossless } from "../shared/losslessJson";
import { parseVoiceInfo } from "../shared/voiceInfo";
import { reduceHumanTime, type HumanTimeRecord } from "../shared/humanTime";
import { relPathProblem } from "../shared/mediaUrl";
import { repoRootProblem } from "../shared/repoRoot";
import type {
  ErrCode,
  FingerJson,
  ImportedCoverJson,
  SavedFingerprintJson,
  ScriptStatJson,
  ShotsEntry,
  TimeReadJson,
  TreeEntry,
  VoiceCheckJson,
  VoiceInfoJson,
  VoicePatchJson,
} from "../shared/protocol";
import { errnoOf, type FsRead } from "./fsio";
import type { EpisodeEntry } from "./episodes";
import { REVIEW_RE, type CoreResult, type SpawnTag, type Template, type TemplateArgs, type VoiceReadingArgs } from "./spawner";

export class RpcFail extends Error {
  constructor(
    readonly code: ErrCode,
    message: string,
    readonly tails: { stdoutTail?: string; stderrTail?: string } = {},
  ) {
    super(message);
  }
}

export const HIDDEN_TREE = (name: string) => name === ".DS_Store" || name.endsWith(".tmp") || name.endsWith(".lock");

export function defaultPidAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    return errnoOf(e) === "EPERM"; // 进程存在但无权发信号
  }
}

export function validateRepoRoot(repoRoot: string): string | null {
  return repoRootProblem(repoRoot, {
    readText: (p) => {
      try {
        return fs.readFileSync(p, "utf-8");
      } catch {
        return null;
      }
    },
    isExecutable: (p) => {
      try {
        fs.accessSync(p, fs.constants.X_OK);
        return true;
      } catch {
        return false;
      }
    },
    exists: (p) => fs.existsSync(p),
  });
}

export function fingerOf(fsRead: FsRead, abs: string): FingerJson | null {
  try {
    const st = fsRead.statBig(abs);
    if (!st.isFile()) return null;
    return { size: Number(st.size), mtimeNs: st.mtimeNs.toString() };
  } catch {
    return null;
  }
}

/** 镜头画廊（shots 根顶层 *.html；内容仍经 ava-media:// 读）。 */
export function listShots(fsRead: FsRead, dataRoot: string | null, reach: Reach, reachDetail: string): ShotsEntry[] {
  if (!dataRoot || reach !== "ok") throw new RpcFail("E_UNREACHABLE", reachDetail);
  const root = join(dataRoot, "library/shots");
  let names: string[];
  try {
    names = fsRead.readdir(root);
  } catch {
    return []; // shots 根尚未建立：没有画廊，不是错误
  }
  const out: ShotsEntry[] = [];
  for (const name of names) {
    if (!name.endsWith(".html") || name.startsWith(".")) continue;
    try {
      const st = fsRead.stat(`${root}/${name}`);
      if (st.isFile()) out.push({ name, size: st.size, mtimeMs: st.mtimeMs });
    } catch {
      /* 悬空链接等：跳过 */
    }
  }
  return out.sort((a, b) => a.name.localeCompare(b.name, "en", { numeric: true }));
}

/** 产物树列表（只读；符号链接不得越出期目录）。 */
export function listTree(
  fsRead: FsRead,
  reach: Reach,
  reachDetail: string,
  dirExists: (p: string) => boolean,
  refreshEpisodes: () => void,
  e: EpisodeEntry,
  relDir: string,
): TreeEntry[] {
  if (relDir !== "" && relPathProblem(relDir) !== null) throw new RpcFail("E_BAD_REQUEST", `非法目录 ${relDir}`);
  if (reach !== "ok") throw new RpcFail("E_UNREACHABLE", reachDetail);
  const dir = relDir === "" ? e.abs : `${e.abs}/${relDir}`;
  let names: string[];
  try {
    // 期目录内的符号链接目录不许把浏览带出期目录：子目录的实路径必须是期目录实路径的严格后代
    // （期目录本身可以是软链期目录，对齐 cli.py 的 is_dir()；比较的是两边的 realpath）
    if (relDir !== "") {
      const epReal = fsRead.realpath(e.abs);
      const dirReal = fsRead.realpath(dir);
      if (!dirReal.startsWith(`${epReal}/`)) throw new RpcFail("E_BAD_REQUEST", `目录经符号链接指向期目录之外：${relDir}`);
    }
    names = fsRead.readdir(dir);
  } catch (err) {
    if (err instanceof RpcFail) throw err;
    if (!dirExists(e.abs)) {
      refreshEpisodes();
      throw new RpcFail("E_STALE", "期目录已不存在");
    }
    throw new RpcFail("E_UNREACHABLE", `目录不可读：${errnoOf(err) ?? String(err)}`);
  }
  const out: TreeEntry[] = [];
  for (const name of names) {
    if (HIDDEN_TREE(name)) continue;
    const rel = relDir === "" ? name : `${relDir}/${name}`;
    try {
      const st = fsRead.stat(`${dir}/${name}`);
      out.push({ name, rel, kind: st.isDirectory() ? "dir" : st.isFile() ? "file" : "other", size: st.size, mtimeMs: st.mtimeMs });
    } catch {
      out.push({ name, rel, kind: "other", size: 0, mtimeMs: 0 });
    }
  }
  return out.sort((a, b) => (a.kind === "dir") !== (b.kind === "dir") ? (a.kind === "dir" ? -1 : 1) : a.name.localeCompare(b.name, "en", { numeric: true }));
}

export interface StopPointHost {
  readonly fs: FsRead;
  readonly losslessJson: boolean;
  confirm(title: string, detail: string, opts?: ConfirmOptions): Promise<boolean>;
  core<T extends Template>(t: T, args: TemplateArgs[T], tag?: SpawnTag, stdinData?: string | Uint8Array): Promise<CoreResult>;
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
      // 「磁盘版本已变」是语义上的陈旧（而非引擎故障）：UI 据此转入冲突分支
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

  /** 落盘：stdin 传**原文**（core 重新解析）。跨进程只回读条目 dict，不回传解析结果（Spec 11 §2.3）。 */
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

  /** done：本地可回滚的增量重配（无超时、app 退出不发信号、进度经 events.jsonl 观测；S8-R16/R17）。
   *  重配前旧 wav 自动留存 attic 可一键回滚，直接点击执行，不再重复弹确认框。 */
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
      records = []; // 缺席 / 损坏 / 半写：呈现层事实定为「暂无记录」，不是错误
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

/** D50-A S6：RPC 参数 → 读音参数（只取声明过的键；core 再校验二选一） */
export function readingOf(p: Record<string, string | undefined>): VoiceReadingArgs {
  const a: VoiceReadingArgs = { word: p.word ?? "" };
  if (p.pinyin !== undefined) a.pinyin = p.pinyin;
  if (p.homophone !== undefined) a.homophone = p.homophone;
  if (p.expect !== undefined) a.expect = p.expect;
  if (p.latin !== undefined) a.latin = p.latin;
  return a;
}

export function linesOf(stdout: string, stderr: string): string[] {
  return `${stdout}\n${stderr}`.split("\n").map((l) => l.trimEnd()).filter((l) => l !== "");
}

export function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) {
    const kb = n / 1024;
    return `${kb >= 100 || Number.isInteger(kb) ? Math.round(kb) : kb.toFixed(1)} KB`;
  }
  const mb = n / (1024 * 1024);
  return `${mb >= 100 || Number.isInteger(mb) ? Math.round(mb) : mb.toFixed(1)} MB`;
}

export function relTimeOfIso(iso: string, nowMs: number): string {
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? formatRelTime(ms, nowMs) : iso;
}

/** 严格规范化 https:// 链接（大小写无关协议、拒控制字符与凭据段），不合式返回 null。 */
export function normalizeHttpsUrl(rawUrl: string): string | null {
  const trimmed = rawUrl.trim();
  if (!trimmed || trimmed.length > 4096 || /[\x00-\x1f\x7f]/.test(trimmed)) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "https:" || !parsed.hostname || parsed.username || parsed.password) return null;
    return parsed.toString();
  } catch {
    return null;
  }
}
