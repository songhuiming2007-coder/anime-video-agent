// spawn 闭集（Spec 8 §3.4）。desktop/ 中唯一 import node:child_process 的文件（TG-3）。
// 全部以 argv 数组调用：shell:false、stdin ignore、detached（子进程为进程组组长）、cwd = repoRoot、环境变量白名单。
import { spawn, type ChildProcess } from "node:child_process";
import {
  SPAWN_KILL_GRACE_MS,
  SPAWN_LOG_MAX,
  SPAWN_TAIL_BYTES,
  SPAWN_TIMEOUT_ACK_MS,
  SPAWN_TIMEOUT_REVIEW_MS,
  SPAWN_TIMEOUT_SHORT_MS,
  STATUS_STDOUT_MAX_BYTES,
  VOICE_INFO_STDOUT_MAX_BYTES,
  SESSIONS_STDOUT_MAX_BYTES,
  SESSION_ID_RE,
  KEYCHAIN_SERVICE,
} from "../shared/constants";
import type { StopType } from "../shared/contracts";
import { LineSplitter } from "../shared/jsonl";
import { stringifyLossless } from "../shared/losslessJson";
import { titleProblem } from "../shared/sessionTitle";

export type Template =
  | "PROBE_APPROVALS"
  | "PROBE_FREEZE"
  | "GIT_HEAD"
  | "GIT_DESKTOP_DIFF"
  | "STATUS"
  | "HEAL"
  | "APPROVE"
  | "REJECT"
  | "REVIEW_APPROVE"
  // D89：05 批准前查本期补丁段（只读）；非空则宿主弹确认框，确认后 REVIEW_APPROVE 带 --confirm-patch
  | "REVIEW_PATCH_SEGS"
  | "NEW_EPISODE"
  | "NEW_PROJECT"
  | "NEW_VOLUME"
  | "PROJECT_META"
  // Spec 10 S8-R3：密钥探测与钥匙串读取（短命令，规则同现状）
  | "PROBE_KEY_ENV"
  | "KEYCHAIN_READ"
  // D153：无会话进程时 conv.models 的降级取列表（core 读生效配置的 base_url、直连代理 /models）
  | "PROBE_MODEL_LIST"
  // Spec 15 §2.7：web 检索链上声明的密钥变量名（短命令，同 PROBE_KEY_ENV）
  | "PROBE_WEB_KEY_ENVS"
  // Spec 11 §3.4：02.5 编辑器 / 03.5 顺听 / 人时（S8-R13 闭集）
  | "SCRIPT_STAT"
  | "SAVE_SCRIPT"
  | "SEAL_SCRIPT"
  | "CHECK_SCRIPT"
  | "VOICE_INFO"
  | "VOICE_PARSE"
  | "VOICE_ADD"
  | "VOICE_REVERT"
  | "VOICE_RETRACT"
  | "RECORD_TIME"
  | "RUN_TTS_APPLY_PATCH"
  // D50-A S6：读音核对 / 全局读音表写入 / 按全局表普通重跑
  | "VOICE_CHECK"
  | "VOICE_GLOBAL"
  | "RUN_TTS"
  | "CLEAR_TTS_STALE_LOCK"
  // D50-A S7：03.5 卡内结构化打点（只写 manifest 的 human_review，不重合成）
  | "TTS_REVIEW"
  // Spec 12 S8-R18：封面导入（字节走 stdin）
  | "IMPORT_COVER"
  // D45：会话列表 / 删除（移进回收站）
  | "LIST_SESSIONS"
  // D57：选题会话的只读列表（`ava idea /list-sessions`）
  | "LIST_IDEA_SESSIONS"
  // D58：删除一段选题对话（`ava idea /delete-session --sid=`）
  | "DELETE_IDEA_SESSION"
  | "DELETE_SESSION"
  // D66：回收站查看、还原与彻底清空（`ava <期> /list-trash`、`/restore-trash --file=`、`/purge-trash --file=`；idea 两叉不带期目录）
  | "LIST_TRASH"
  | "LIST_IDEA_TRASH"
  | "RESTORE_TRASH"
  | "RESTORE_IDEA_TRASH"
  | "PURGE_TRASH"
  | "PURGE_IDEA_TRASH"
  // D80：会话改名（`ava <期> /rename-session --sid= --title=`；idea 两叉不带期目录）
  | "RENAME_SESSION"
  | "RENAME_IDEA_SESSION"
  // D170：AVA 独立多服务商登录 CLI 子命令
  | "AUTH_STATUS"
  | "AUTH_START"
  | "AUTH_COMPLETE"
  | "AUTH_LOGOUT";

/** D50-A S6：读音参数——`pinyin`、`homophone + expect`、`latin`（英文改写）三选一（core 再校验一遍） */
export interface VoiceReadingArgs {
  word: string;
  pinyin?: string;
  homophone?: string;
  expect?: string;
  latin?: string;
}

/** 03.5 打点只许这三维、各 1–5（core 的 parse_review_arg 再校验一遍；05 的两维不在这张卡上） */
export const REVIEW_RE = /^voice=[1-5],prosody=[1-5],misread=[1-5]$/;

function readingFlags(a: VoiceReadingArgs): string[] {
  const out = [`--word=${a.word}`];
  if (a.pinyin !== undefined) out.push(`--pinyin=${a.pinyin}`);
  if (a.homophone !== undefined) out.push(`--homophone=${a.homophone}`);
  if (a.expect !== undefined) out.push(`--expect=${a.expect}`);
  if (a.latin !== undefined) out.push(`--latin=${a.latin}`);
  return out;
}

/** 长驻会话进程模板（Spec 10 S8-R3）；不经 runCore（stdin pipe、无超时），只用 sessionArgv。 */
export type SessionTemplate = "SESSION_NEW" | "SESSION_CONTINUE" | "SESSION_IDEA" | "SESSION_PROJECT";

export interface TemplateArgs {
  PROBE_APPROVALS: Record<string, never>;
  PROBE_FREEZE: Record<string, never>;
  GIT_HEAD: Record<string, never>;
  GIT_DESKTOP_DIFF: { buildHead: string };
  STATUS: { ep: string };
  HEAL: { ep: string };
  /** cover/title 只在 09 定稿时给出（Spec 12 S3-R12：空格固定位置四个独立 argv 元素） */
  APPROVE: { ep: string; stop: StopType; approvalId: string; cover?: string; title?: string };
  REJECT: { ep: string; stop: StopType; approvalId: string; target: string; problem: string };
  /** size / mtimeNs 取自对象钉住的 04-clips.json 指纹；mtimeNs 为 bigint，argv 里写 String(bigint)（§3.1 规则 8） */
  REVIEW_APPROVE: { ep: string; size: number; mtimeNs: bigint; confirmPatch?: boolean };
  REVIEW_PATCH_SEGS: { ep: string };
  /** 建期（Spec 10 S8-R2/§3.7）：期名作为单个 argv 元素传给 core，校验全在 core */
  NEW_EPISODE: { name: string; ideaSid?: string; skipIdea?: boolean };
  /** D81：建企划（`ava new-project <名>`）与在企划下建卷（`ava new --project <企划> <卷名>`）；名字单个 argv 元素，校验全在 core */
  NEW_PROJECT: { name: string };
  NEW_VOLUME: { project: string; name: string };
  /** D81：`/project-meta --dir=<企划绝对路径>`（只读；00-project.md 的解析只在 core，TS 不另写解析器） */
  PROJECT_META: { proj: string };
  PROBE_KEY_ENV: Record<string, never>;
  /** Spec 10 §2.9：账户名 = core 回答的变量名 */
  KEYCHAIN_READ: { envName: string };
  PROBE_MODEL_LIST: Record<string, never>;
  PROBE_WEB_KEY_ENVS: Record<string, never>;
  // ---- Spec 11 §3.4 / Spec 12 §3.5 ----
  /** 只读脚本指纹查询（`02-script.md` 与 `02-script.draft.md` 的 size / mtimeNs；当前 HostService.scriptStat 走本地 fs.statBig 微秒级路径，此处保留兼容/直接调用口径） */
  SCRIPT_STAT: { ep: string };
  /** mtimeNs 为十进制字符串（沿用规则 8/9）；`-1/-1` 断言文件不存在（从草稿新建） */
  SAVE_SCRIPT: { ep: string; size: string; mtimeNs: string };
  SEAL_SCRIPT: { ep: string };
  /** `scriptAbs` = 期目录内 02-script.md 的绝对路径（core 侧 parser 收 Path） */
  CHECK_SCRIPT: { scriptAbs: string };
  VOICE_INFO: { ep: string };
  VOICE_PARSE: { ep: string };
  VOICE_ADD: { ep: string };
  VOICE_REVERT: { ep: string; label: string };
  VOICE_RETRACT: { ep: string; id: string };
  RECORD_TIME: { ep: string; stop: string; entered: string; left: string };
  /** 长任务：无超时、app 退出不发信号（S8-R17） */
  RUN_TTS_APPLY_PATCH: { ep: string };
  /** 用户输入的词与读音一律 `--flag=value` 单个 argv 元素：值以 `-` 开头也不会被当成选项 */
  VOICE_CHECK: VoiceReadingArgs;
  VOICE_GLOBAL: VoiceReadingArgs & { ep: string; supersede: boolean };
  /** 长任务：同 RUN_TTS_APPLY_PATCH（无超时、退出不发信号） */
  RUN_TTS: { ep: string };
  CLEAR_TTS_STALE_LOCK: { ep: string };
  /** review 在宿主侧先过 REVIEW_RE（只许三维 1–5），作为单个 argv 元素 */
  TTS_REVIEW: { ep: string; review: string };
  /** 原始文件名作为单个 argv 元素；图片字节走 stdin */
  IMPORT_COVER: { ep: string; name: string };
  LIST_SESSIONS: { ep: string };
  LIST_IDEA_SESSIONS: Record<string, never>;
  DELETE_IDEA_SESSION: { sid: string };
  /** sid 先过 SESSION_ID_RE，不合格抛错不 spawn */
  DELETE_SESSION: { ep: string; sid: string };
  LIST_TRASH: { ep: string };
  LIST_IDEA_TRASH: Record<string, never>;
  /** file 先过 checkedTrashFile（basename 校验），不合格抛错不 spawn */
  RESTORE_TRASH: { ep: string; file: string };
  RESTORE_IDEA_TRASH: { file: string };
  PURGE_TRASH: { ep: string; file: string };
  RENAME_SESSION: { ep: string; sid: string; title: string };
  RENAME_IDEA_SESSION: { sid: string; title: string };
  PURGE_IDEA_TRASH: { file: string };
  // D170：多服务商登录管理（AUTH_COMPLETE 的载荷经 stdin 传，不进 argv / spawn 日志）
  AUTH_STATUS: Record<string, never>;
  AUTH_START: { provider: string; mode?: string; payload?: string };
  AUTH_COMPLETE: { provider: string };
  AUTH_LOGOUT: { provider: string };
}

/** 写进 spawn 日志的归属标签：heal 的触发编号、decide 关联号（TA-2/TA-11 只统计该次 decide 关联的 spawn） */
export interface SpawnTag {
  trigger?: string;
  decide?: number;
}

export interface CoreResult {
  code: number | null;
  signal: string | null;
  stdoutTail: string;
  stderrTail: string;
  timedOut: boolean;
  /** 仅要求完整读入的模板（STATUS）非 null：逐块累积的完整 stdout；超过上限时为 null 且 stdoutOverflow 为 true */
  stdoutFull: string | null;
  stdoutOverflow: boolean;
}

const GIT = "/usr/bin/git";
/** Spec 10 §2.9：固定服务名；账户名 = 变量名。 */
const DEFAULT_KEYCHAIN_EXEC = "/usr/bin/security";
let keychainExec = DEFAULT_KEYCHAIN_EXEC;

/**
 * 仅未打包构建的测试钩子（TG-6，Spec 10 §3.4）：把 KEYCHAIN_READ 的可执行路径换成夹具脚本。
 * 打包版没有任何调用点；标识以 `__avaTest` 前缀，由 guards.test.ts 的 HOOK_IDENT 覆盖。
 */
export function __avaTestSetKeychainExec(path: string): void {
  keychainExec = path;
}

export function keychainExecPath(): string {
  return keychainExec;
}

export function pythonOf(repoRoot: string): string {
  return `${repoRoot}/.venv/bin/python`;
}

/** buildArgv 的产物：argv + 超时 + stdout 上限 + stdin/PATH 两类受控例外。 */
export interface BuiltCore {
  argv: string[];
  /** null = 无超时（RUN_TTS_APPLY_PATCH，Spec 11 S8-R17 的模板级开口） */
  timeoutMs: number | null;
  stdoutMax?: number;
  /** stdin pipe 例外（Spec 11 S8-R13 / Spec 12 S8-R18）：写入端写完即 end() */
  stdinPipe?: boolean;
  /** git/ffprobe 在 /opt/homebrew/bin（SEAL_SCRIPT 与 RUN_TTS_APPLY_PATCH，A3；SESSION_* 在 spawnSession 里恒开，N49） */
  homebrewPath?: boolean;
}

/** stdoutMax：要求完整读入 stdout 的模板给出上限（字节）；其余模板只保留尾部 */
export function buildArgv<T extends Template>(t: T, args: TemplateArgs[T], repoRoot: string): BuiltCore {
  const py = pythonOf(repoRoot);
  switch (t) {
    case "PROBE_APPROVALS":
      return { argv: [py, "-c", "import pipeline.approvals"], timeoutMs: SPAWN_TIMEOUT_SHORT_MS };
    case "PROBE_FREEZE":
      return {
        argv: [py, "-c", "import sys; from pipeline.agent.cli import check_code_freeze; sys.exit(0 if check_code_freeze() else 3)"],
        timeoutMs: SPAWN_TIMEOUT_SHORT_MS,
      };
    case "GIT_HEAD":
      return { argv: [GIT, "-C", repoRoot, "rev-parse", "HEAD"], timeoutMs: SPAWN_TIMEOUT_SHORT_MS };
    case "GIT_DESKTOP_DIFF": {
      const { buildHead } = args as TemplateArgs["GIT_DESKTOP_DIFF"];
      return { argv: [GIT, "-C", repoRoot, "diff", "--quiet", buildHead, "HEAD", "--", "desktop/"], timeoutMs: SPAWN_TIMEOUT_SHORT_MS };
    }
    case "STATUS": {
      const { ep } = args as TemplateArgs["STATUS"];
      // JSON 只能整份解析：取尾部会在输出超过尾部长度时截掉开头（S22 🔵6）
      return { argv: [py, "-m", "pipeline.status", ep, "--json"], timeoutMs: SPAWN_TIMEOUT_SHORT_MS, stdoutMax: STATUS_STDOUT_MAX_BYTES };
    }
    case "HEAL": {
      const { ep } = args as TemplateArgs["HEAL"];
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/approvals"], timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "APPROVE": {
      const { ep, stop, approvalId, cover, title } = args as TemplateArgs["APPROVE"];
      const argv = [py, "-m", "pipeline.agent.cli", ep, "/approve", stop, "--id", approvalId];
      // 09 定稿：argv 追加 --cover <路径> --title <标题>（空格固定位置，与裸形态同一套语法）
      if (cover !== undefined && title !== undefined) argv.push("--cover", cover, "--title", title);
      return { argv, timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "REJECT": {
      // target / problem 各为一个 argv 元素，不经 shell、不拼接（Spec 3 §4.2 第 1 条固定位置语法）
      const { ep, stop, approvalId, target, problem } = args as TemplateArgs["REJECT"];
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/reject", stop, "--id", approvalId, target, problem], timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "REVIEW_APPROVE": {
      // 必须用等号形式：tools.py _extract_positional_args 的 valued_flags 不含这两个旗标，
      // 空格形式会把值当成位置参数，validate_pipeline_command 随之不注入期目录（Spec 3 v0.6 §4.5）
      const { ep, size, mtimeNs, confirmPatch } = args as TemplateArgs["REVIEW_APPROVE"];
      // --confirm-patch 只在人刚在宿主确认框里确认过补丁段时追加（decide.ts）；不带时 argv 与 D89 前逐字节一致
      return {
        argv: [py, "-m", "pipeline.agent.cli", ep, "/run", "review", "--approve", `--expect-size=${size}`, `--expect-mtime-ns=${String(mtimeNs)}`, ...(confirmPatch ? ["--confirm-patch"] : [])],
        timeoutMs: SPAWN_TIMEOUT_REVIEW_MS,
      };
    }
    case "REVIEW_PATCH_SEGS": {
      // 只读：stdout 单行 JSON {"patch_segments": [7, 10]}
      const { ep } = args as TemplateArgs["REVIEW_PATCH_SEGS"];
      return { argv: [py, "-m", "pipeline.review", ep, "--patch-segments"], timeoutMs: SPAWN_TIMEOUT_SHORT_MS };
    }
    case "NEW_PROJECT": {
      const { name } = args as TemplateArgs["NEW_PROJECT"];
      return { argv: [py, "-m", "pipeline.agent.cli", "new-project", name], timeoutMs: SPAWN_TIMEOUT_SHORT_MS };
    }
    case "NEW_VOLUME": {
      const { project, name } = args as TemplateArgs["NEW_VOLUME"];
      return { argv: [py, "-m", "pipeline.agent.cli", "new", "--project", project, name], timeoutMs: SPAWN_TIMEOUT_SHORT_MS };
    }
    case "PROJECT_META": {
      // 等号形式单个 argv 元素：企划目录名可能以 - 开头之外的任意字符，--dir= 之后逐字节到达 core
      const { proj } = args as TemplateArgs["PROJECT_META"];
      return { argv: [py, "-m", "pipeline.agent.cli", "/project-meta", `--dir=${proj}`], timeoutMs: SPAWN_TIMEOUT_SHORT_MS, stdoutMax: STATUS_STDOUT_MAX_BYTES };
    }
    case "NEW_EPISODE": {
      // 期名单个 argv 元素（shell:false）：名字里的空格 / 中文 / 怪字符都逐字节到达 core，校验全在 core。
      // 默认带 --from-idea（Spec 18 §3.3）；仅当选题明确处于「＋ 新会话」空白态（skipIdea: true）时省略，避免意外带走无关旧讨论。
      // D58：ideaSid = 建期那一刻选题活会话的会话号，只带这一段（人裁决「只带当前这段」）；没有就带最近段
      const { name, ideaSid, skipIdea } = args as TemplateArgs["NEW_EPISODE"];
      if (skipIdea) return { argv: [py, "-m", "pipeline.agent.cli", "new", name], timeoutMs: SPAWN_TIMEOUT_SHORT_MS };
      const flag = ideaSid === undefined ? "--from-idea" : `--from-idea=${checkedSid(ideaSid)}`;
      return { argv: [py, "-m", "pipeline.agent.cli", "new", name, flag], timeoutMs: SPAWN_TIMEOUT_SHORT_MS };
    }
    case "PROBE_KEY_ENV":
      // 只读配置、不读环境变量（C10-R2）；stdout 就是变量名，缺失为空串
      return { argv: [py, "-c", "import sys; from pipeline.agent.llm import api_key_env_name; sys.stdout.write(api_key_env_name() or '')"], timeoutMs: SPAWN_TIMEOUT_SHORT_MS };
    case "PROBE_WEB_KEY_ENVS":
      // Spec 15 §2.7 第 1/6 条：只读配置、不读环境变量；stdout 每行一个名字（UTF-8、无其他内容），配置无效为空
      return {
        argv: [py, "-c", "import sys; from pipeline.agent.web import web_key_env_names; sys.stdout.write(''.join(n + '\\n' for n in web_key_env_names()))"],
        timeoutMs: SPAWN_TIMEOUT_SHORT_MS,
      };
    case "PROBE_MODEL_LIST":
      // D153/D168：core 内读生效配置的 base_url 并直连 /models，输出包含 items / efforts / model_efforts / active_model 的 JSON；
      // host/ 纪律禁止 fetch/node:http——出网只能经 spawn；失败 → stderr + 非零退出码
      return {
        argv: [
          py,
          "-c",
          "import json, sys; from pipeline.agent.model_switch import probe_models_and_efforts_payload; sys.stdout.write(json.dumps(probe_models_and_efforts_payload(), ensure_ascii=False))",
        ],
        timeoutMs: SPAWN_TIMEOUT_SHORT_MS,
        stdoutMax: SESSIONS_STDOUT_MAX_BYTES,
      };
    case "KEYCHAIN_READ": {
      const { envName } = args as TemplateArgs["KEYCHAIN_READ"];
      return { argv: [keychainExec, "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", envName, "-w"], timeoutMs: SPAWN_TIMEOUT_SHORT_MS };
    }
    // ---- Spec 11 §3.4：停机点组件子命令（全部是 core 裸形态，不过 validate_pipeline_command） ----
    case "SCRIPT_STAT": {
      // 当前 HostService.scriptStat 走本地 fs.statBig（微秒级），此处保留兼容/直接调用口径以与 query_worker.py 6 项白名单对称
      const { ep } = args as TemplateArgs["SCRIPT_STAT"];
      return {
        argv: [
          py,
          "-c",
          "import sys; from pipeline.agent.query_worker import _op_script_stat; sys.exit(_op_script_stat({'ep': sys.argv[1]}))",
          ep,
        ],
        timeoutMs: SPAWN_TIMEOUT_SHORT_MS,
        stdoutMax: STATUS_STDOUT_MAX_BYTES,
      };
    }
    case "SAVE_SCRIPT": {
      const { ep, size, mtimeNs } = args as TemplateArgs["SAVE_SCRIPT"];
      return {
        argv: [py, "-m", "pipeline.agent.cli", ep, "/save-script", `--expect-size=${size}`, `--expect-mtime-ns=${mtimeNs}`],
        timeoutMs: SPAWN_TIMEOUT_ACK_MS,
        stdinPipe: true,
      };
    }
    case "SEAL_SCRIPT": {
      const { ep } = args as TemplateArgs["SEAL_SCRIPT"];
      // 封板在 core 内跑 `git diff --no-index`：git 在 /opt/homebrew/bin，须显式开口（A3）
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/seal-script"], timeoutMs: SPAWN_TIMEOUT_ACK_MS, homebrewPath: true };
    }
    case "CHECK_SCRIPT": {
      const { scriptAbs } = args as TemplateArgs["CHECK_SCRIPT"];
      // D171：check_script 调用 subtitle_metrics（需 ffmpeg + fc-match），在 /opt/homebrew/bin 或 ffmpeg-full 下
      return { argv: [py, "-m", "pipeline.check_script", scriptAbs], timeoutMs: SPAWN_TIMEOUT_ACK_MS, homebrewPath: true };
    }
    case "VOICE_INFO": {
      const { ep } = args as TemplateArgs["VOICE_INFO"];
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/voice-info"], timeoutMs: SPAWN_TIMEOUT_ACK_MS, stdoutMax: VOICE_INFO_STDOUT_MAX_BYTES };
    }
    case "VOICE_PARSE": {
      const { ep } = args as TemplateArgs["VOICE_PARSE"];
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/voice-parse"], timeoutMs: SPAWN_TIMEOUT_ACK_MS, stdinPipe: true };
    }
    case "VOICE_ADD": {
      const { ep } = args as TemplateArgs["VOICE_ADD"];
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/voice-add"], timeoutMs: SPAWN_TIMEOUT_ACK_MS, stdinPipe: true };
    }
    case "VOICE_REVERT": {
      const { ep, label } = args as TemplateArgs["VOICE_REVERT"];
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/voice-revert", label], timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "VOICE_RETRACT": {
      const { ep, id } = args as TemplateArgs["VOICE_RETRACT"];
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/voice-retract", id], timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "RECORD_TIME": {
      const { ep, stop, entered, left } = args as TemplateArgs["RECORD_TIME"];
      return {
        argv: [py, "-m", "pipeline.agent.cli", ep, "/record-time", stop, `--entered=${entered}`, `--left=${left}`],
        timeoutMs: SPAWN_TIMEOUT_ACK_MS,
      };
    }
    case "RUN_TTS_APPLY_PATCH": {
      const { ep } = args as TemplateArgs["RUN_TTS_APPLY_PATCH"];
      // 无超时（长任务；S8-R17）；tts/ffprobe 在 PATH 白名单之外，须显式开口
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/run", "tts", "--apply-patch"], timeoutMs: null, homebrewPath: true };
    }
    case "VOICE_CHECK": {
      const a = args as TemplateArgs["VOICE_CHECK"];
      return { argv: [py, "-m", "pipeline.corrections", "check", ...readingFlags(a)], timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "VOICE_GLOBAL": {
      const a = args as TemplateArgs["VOICE_GLOBAL"];
      return {
        argv: [py, "-m", "pipeline.corrections", "global", a.ep, ...readingFlags(a), ...(a.supersede ? ["--supersede"] : [])],
        timeoutMs: SPAWN_TIMEOUT_ACK_MS,
      };
    }
    case "RUN_TTS": {
      const { ep } = args as TemplateArgs["RUN_TTS"];
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/run", "tts"], timeoutMs: null, homebrewPath: true };
    }
    case "CLEAR_TTS_STALE_LOCK": {
      const { ep } = args as TemplateArgs["CLEAR_TTS_STALE_LOCK"];
      return { argv: [py, "-m", "pipeline.tts", ep, "--clear-stale-lock"], timeoutMs: SPAWN_TIMEOUT_SHORT_MS };
    }
    case "TTS_REVIEW": {
      const { ep, review } = args as TemplateArgs["TTS_REVIEW"];
      if (!REVIEW_RE.test(review)) throw new Error(`打点格式不对：「${review}」`);
      return { argv: [py, "-m", "pipeline.tts", ep, `--review=${review}`], timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "IMPORT_COVER": {
      const { ep, name } = args as TemplateArgs["IMPORT_COVER"];
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/import-cover", `--name=${name}`], timeoutMs: SPAWN_TIMEOUT_ACK_MS, stdinPipe: true };
    }
    case "LIST_SESSIONS": {
      const { ep } = args as TemplateArgs["LIST_SESSIONS"];
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/list-sessions"], timeoutMs: SPAWN_TIMEOUT_SHORT_MS, stdoutMax: SESSIONS_STDOUT_MAX_BYTES };
    }
    case "LIST_IDEA_SESSIONS":
      return { argv: [py, "-m", "pipeline.agent.cli", "idea", "/list-sessions"], timeoutMs: SPAWN_TIMEOUT_SHORT_MS, stdoutMax: SESSIONS_STDOUT_MAX_BYTES };
    case "DELETE_IDEA_SESSION": {
      const { sid } = args as TemplateArgs["DELETE_IDEA_SESSION"];
      return { argv: [py, "-m", "pipeline.agent.cli", "idea", "/delete-session", `--sid=${checkedSid(sid)}`], timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "RENAME_SESSION": {
      const { ep, sid, title } = args as TemplateArgs["RENAME_SESSION"];
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/rename-session", `--sid=${checkedSid(sid)}`, `--title=${checkedTitle(title)}`], timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "RENAME_IDEA_SESSION": {
      const { sid, title } = args as TemplateArgs["RENAME_IDEA_SESSION"];
      return { argv: [py, "-m", "pipeline.agent.cli", "idea", "/rename-session", `--sid=${checkedSid(sid)}`, `--title=${checkedTitle(title)}`], timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "DELETE_SESSION": {
      const { ep, sid } = args as TemplateArgs["DELETE_SESSION"];
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/delete-session", `--sid=${checkedSid(sid)}`], timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "LIST_TRASH": {
      const { ep } = args as TemplateArgs["LIST_TRASH"];
      // stdoutMax 沿用 LIST_SESSIONS 先例（D66 红队发现 3）：无 stdoutMax 只有 8 KB 尾部，清单超长 JSON.parse 炸 E_CORE
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/list-trash"], timeoutMs: SPAWN_TIMEOUT_SHORT_MS, stdoutMax: SESSIONS_STDOUT_MAX_BYTES };
    }
    case "LIST_IDEA_TRASH":
      return { argv: [py, "-m", "pipeline.agent.cli", "idea", "/list-trash"], timeoutMs: SPAWN_TIMEOUT_SHORT_MS, stdoutMax: SESSIONS_STDOUT_MAX_BYTES };
    case "RESTORE_TRASH": {
      const { ep, file } = args as TemplateArgs["RESTORE_TRASH"];
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/restore-trash", `--file=${checkedTrashFile(file)}`], timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "RESTORE_IDEA_TRASH": {
      const { file } = args as TemplateArgs["RESTORE_IDEA_TRASH"];
      return { argv: [py, "-m", "pipeline.agent.cli", "idea", "/restore-trash", `--file=${checkedTrashFile(file)}`], timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "PURGE_TRASH": {
      const { ep, file } = args as TemplateArgs["PURGE_TRASH"];
      return { argv: [py, "-m", "pipeline.agent.cli", ep, "/purge-trash", `--file=${checkedTrashFile(file)}`], timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "PURGE_IDEA_TRASH": {
      const { file } = args as TemplateArgs["PURGE_IDEA_TRASH"];
      return { argv: [py, "-m", "pipeline.agent.cli", "idea", "/purge-trash", `--file=${checkedTrashFile(file)}`], timeoutMs: SPAWN_TIMEOUT_ACK_MS };
    }
    case "AUTH_STATUS":
      return { argv: [py, "-m", "pipeline.agent.cli", "--auth-status"], timeoutMs: SPAWN_TIMEOUT_SHORT_MS, stdoutMax: SESSIONS_STDOUT_MAX_BYTES };
    case "AUTH_START": {
      const { provider, mode, payload } = args as TemplateArgs["AUTH_START"];
      const argv = [py, "-m", "pipeline.agent.cli", "--auth-start", checkedProvider(provider)];
      if (mode) argv.push(checkedAuthMode(mode));
      if (payload) argv.push("--stdin");
      return {
        argv,
        timeoutMs: SPAWN_TIMEOUT_ACK_MS,
        stdoutMax: SESSIONS_STDOUT_MAX_BYTES,
        ...(payload ? { stdinPipe: true } : {}),
      };
    }
    case "AUTH_COMPLETE": {
      const { provider } = args as TemplateArgs["AUTH_COMPLETE"];
      return {
        argv: [py, "-m", "pipeline.agent.cli", "--auth-complete", checkedProvider(provider), "--stdin"],
        timeoutMs: SPAWN_TIMEOUT_REVIEW_MS,
        stdoutMax: SESSIONS_STDOUT_MAX_BYTES,
        stdinPipe: true,
      };
    }
    case "AUTH_LOGOUT": {
      const { provider } = args as TemplateArgs["AUTH_LOGOUT"];
      return {
        argv: [py, "-m", "pipeline.agent.cli", "--auth-logout", checkedProvider(provider)],
        timeoutMs: SPAWN_TIMEOUT_SHORT_MS,
        stdoutMax: SESSIONS_STDOUT_MAX_BYTES,
      };
    }
    default:
      throw new Error(`未知 spawn 模板 ${String(t)}`);
  }
}

const AUTH_MODES = new Set(["api_key", "proxy", "oauth_pkce", "oauth_device"]);

function checkedProvider(provider: string): string {
  if (!/^[a-z0-9-]+$/.test(provider)) throw new Error(`服务商 ID 形状不对：「${provider}」`);
  return provider;
}

function checkedAuthMode(mode: string): string {
  if (!AUTH_MODES.has(mode)) throw new Error(`认证模式不合法：「${mode}」`);
  return mode;
}

/** D80：标题作为单个 argv 元素（等号形式）传给 core；不合格抛错不 spawn（core 再按同规则校验） */
function checkedTitle(title: string): string {
  const problem = titleProblem(title);
  if (problem !== null) throw new Error(problem);
  return title.trim();
}

function checkedSid(sid: string): string {
  if (!SESSION_ID_RE.test(sid)) throw new Error(`会话号形状不对：「${sid}」`);
  return sid;
}

/** D66 §五.2：basename 主校验（拒分隔符、`..`、非 .jsonl 后缀）；core 侧同规则再校验一遍。 */
function checkedTrashFile(file: string): string {
  const base = file.split("/").pop() ?? "";
  if (base !== file || file === ".." || !file.endsWith(".jsonl")) throw new Error(`回收站文件名形状不对：「${file}」`);
  return file;
}

/** SESSION_* 的 argv（Spec 10 §3.4）：`ep` 为 host 映射且刚 stat 过的绝对路径。
 * D45：SESSION_CONTINUE 带 `sid` 时恢复指定会话（`--continue <sid>`），不带时恢复最近的可恢复会话。 */
export function sessionArgv(t: SessionTemplate, ep: string | undefined, repoRoot: string, sid?: string, fresh = false, cont = false): string[] {
  const py = pythonOf(repoRoot);
  switch (t) {
    case "SESSION_NEW":
      return [py, "-m", "pipeline.agent.protocol", ep as string];
    case "SESSION_CONTINUE":
      return sid === undefined
        ? [py, "-m", "pipeline.agent.protocol", ep as string, "--continue"]
        : [py, "-m", "pipeline.agent.protocol", ep as string, "--continue", checkedSid(sid)];
    case "SESSION_IDEA":
      // D58：选题会话可存多段——给 sid 恢复指定段，fresh 开新段，都不给恢复最近段（Spec 18 §3.1 原形态）
      if (sid !== undefined) return [py, "-m", "pipeline.agent.protocol", "--idea", "--continue", checkedSid(sid)];
      return fresh ? [py, "-m", "pipeline.agent.protocol", "--idea", "--fresh"] : [py, "-m", "pipeline.agent.protocol", "--idea"];
    case "SESSION_PROJECT": {
      // D81：企划会话。`ep` 是 host 映射且刚 stat 过的企划目录绝对路径（同 SESSION_NEW 纪律）；cont 时同期会话的 --continue
      const base = [py, "-m", "pipeline.agent.protocol", "--project", ep as string];
      if (!cont) return base;
      return sid === undefined ? [...base, "--continue"] : [...base, "--continue", checkedSid(sid)];
    }
  }
}

/**
 * 环境变量白名单（不继承 process.env）。PATH 固定：Finder 启动的 GUI app 拿不到 shell 的 PATH，
 * 固定后「将来加了需要 ffmpeg 的模板」会当场失败（RF-3）。明确排除 AVA_EVENTS_ROOT、*_API_KEY、*_TOKEN、NODE_OPTIONS、ELECTRON_*。
 */
export function childEnv(src: Record<string, string | undefined>, homebrewPath = false): Record<string, string> {
  // 系统目录始终排最前；Homebrew FFmpeg 9+ 将 libass 移至 keg-only 的 ffmpeg-full，
  // 将其排在 /opt/homebrew/bin 之前（不存在时 POSIX PATH 查找自动跳过，不破无 ffmpeg-full 的环境）。
  // 注：桌面端仅打包 Apple Silicon (mac arm64)，故仅包含 /opt/homebrew 前缀；Python 侧
  // pipeline/ffmpeg_env.py 与 preflight.sh 额外兼容 Intel macOS 的 /usr/local 前缀。
  const path = homebrewPath
    ? "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/opt/ffmpeg-full/bin:/opt/homebrew/bin"
    : "/usr/bin:/bin:/usr/sbin:/sbin";
  const env: Record<string, string> = {
    PATH: path,
    LANG: src.LANG || "en_US.UTF-8",
    PYTHONUTF8: "1",
    PYTHONUNBUFFERED: "1",
  };
  for (const k of ["HOME", "USER", "TMPDIR"] as const) {
    const v = src[k];
    if (v) env[k] = v;
  }
  return env;
}

class Tail {
  private chunks: Buffer[] = [];
  private bytes = 0;
  push(b: Buffer): void {
    this.chunks.push(b);
    this.bytes += b.length;
    while (this.chunks.length > 1 && this.bytes - this.chunks[0].length >= SPAWN_TAIL_BYTES) {
      this.bytes -= this.chunks.shift()!.length;
    }
  }
  text(): string {
    const all = Buffer.concat(this.chunks);
    return all.subarray(Math.max(0, all.length - SPAWN_TAIL_BYTES)).toString("utf-8");
  }
}

/** 完整读入：stdout 分多块到达，逐块累积；累计超过上限即标记溢出并停止累积（子进程输出无法回头重读） */
class Full {
  private chunks: Buffer[] = [];
  private bytes = 0;
  overflow = false;
  constructor(private readonly max: number) {}
  push(b: Buffer): void {
    if (this.overflow) return;
    this.bytes += b.length;
    if (this.bytes > this.max) {
      this.overflow = true;
      this.chunks = [];
      return;
    }
    this.chunks.push(b);
  }
  text(): string | null {
    return this.overflow ? null : Buffer.concat(this.chunks).toString("utf-8"); // 拼接后再解码：多字节字符可能跨块
  }
}

export interface SpawnLogEntry {
  template: Template | SessionTemplate;
  argv: string[];
  at: number;
  trigger?: string;
  decide?: number;
}

/** 测试与诊断用：本进程最近 SPAWN_LOG_MAX 次 spawn（按时间序，环形缓冲）。 */
export const spawnLog: SpawnLogEntry[] = [];
let spawnCount = 0;

/** 本进程累计 spawn 次数（单调）：「零 spawn」类断言用它，环形缓冲满后 spawnLog.length 不再增长 */
export function spawnTotal(): number {
  return spawnCount;
}

let spawnObserver: ((e: SpawnLogEntry) => void) | null = null;

/** 未打包构建的 e2e 观测口：host 入口据此把每次 spawn 打到 stdout（仅未打包构建接入，TG-6） */
export function setSpawnObserver(fn: ((e: SpawnLogEntry) => void) | null): void {
  spawnObserver = fn;
}

export function recordSpawn(e: SpawnLogEntry): void {
  spawnCount += 1;
  spawnLog.push(e);
  if (spawnLog.length > SPAWN_LOG_MAX) spawnLog.splice(0, spawnLog.length - SPAWN_LOG_MAX);
  spawnObserver?.(e);
}

export function runArgv(
  argv: string[],
  timeoutMs: number | null,
  cwd: string,
  env: Record<string, string>,
  stdoutMax?: number,
  stdinData?: string | Uint8Array,
): Promise<CoreResult> {
  return new Promise((resolve) => {
    const out = new Tail();
    const full = stdoutMax === undefined ? null : new Full(stdoutMax);
    const err = new Tail();
    let timedOut = false;
    let settled = false;
    let killTimer: NodeJS.Timeout | null = null;
    const pipe = stdinData !== undefined;
    const child = spawn(argv[0], argv.slice(1), {
      shell: false,
      stdio: [pipe ? "pipe" : "ignore", "pipe", "pipe"],
      detached: true,
      cwd,
      env,
    });
    if (pipe) {
      // 写入端写完即 end()：core 侧限流读取（Spec 11 §3.1 / Spec 12 §3.1）
      child.stdin?.on("error", () => undefined); // core 早退（如限流拒收）导致的 EPIPE 不炸 host
      child.stdin?.end(stdinData);
    }
    const finish = (r: CoreResult) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      if (killTimer) clearTimeout(killTimer);
      resolve(r);
    };
    child.stdout?.on("data", (b: Buffer) => {
      out.push(b);
      full?.push(b);
    });
    child.stderr?.on("data", (b: Buffer) => err.push(b));
    // 超时对整个进程组发信号：只杀直接子进程会让孙进程成孤儿继续写（红队 M2）
    const timer = timeoutMs === null ? null : setTimeout(() => {
      timedOut = true;
      const pid = child.pid;
      if (pid === undefined) return;
      try {
        process.kill(-pid, "SIGTERM");
      } catch {
        /* 进程组已不存在 */
      }
      killTimer = setTimeout(() => {
        try {
          process.kill(-pid, "SIGKILL");
        } catch {
          /* 进程组已不存在 */
        }
      }, SPAWN_KILL_GRACE_MS);
    }, timeoutMs ?? 0);
    const fullOf = () => ({ stdoutFull: full ? full.text() : null, stdoutOverflow: full?.overflow ?? false });
    child.on("error", (e) =>
      finish({ code: null, signal: null, stdoutTail: out.text(), stderrTail: `${err.text()}${e.message}`, timedOut, ...fullOf() }),
    );
    child.on("close", (code, signal) =>
      finish({ code, signal: signal ?? null, stdoutTail: out.text(), stderrTail: err.text(), timedOut, ...fullOf() }),
    );
  });
}

/**
 * Perf v2 P3：常驻只读 Python Query Worker 硬白名单。
 * 仅允许 6 个纯只读模板经常驻 worker 派发；所有写操作模板一律继续走独立短命子进程。
 */
export const QUERY_WORKER_TEMPLATES: ReadonlySet<Template> = new Set<Template>([
  "STATUS",
  "VOICE_INFO",
  "AUTH_STATUS",
  "PROBE_MODEL_LIST",
  "PROJECT_META",
  "SCRIPT_STAT",
]);

/** 通道隔离：含外网 I/O 的 PROBE_MODEL_LIST 走独立 network lane，防止队头阻塞毫秒级 local 磁盘查询。 */
export type QueryWorkerLane = "local" | "network";

export function queryWorkerLane(t: Template): QueryWorkerLane {
  return t === "PROBE_MODEL_LIST" ? "network" : "local";
}

function workerPoolKey(repoRoot: string, lane: QueryWorkerLane): string {
  return `${repoRoot}\0${lane}`;
}

/** JSONL 单行上限：VOICE_INFO/AUTH_STATUS 上限 1 MiB，留 4× 余量容纳 JSON 转义与封装字段。 */
const QUERY_WORKER_MAX_LINE_BYTES = 4 * 1024 * 1024;

type QueryWorkerErrorKind = "disposed" | "timeout" | "crash" | "fallback";

class QueryWorkerError extends Error {
  constructor(
    message: string,
    readonly kind: QueryWorkerErrorKind,
  ) {
    super(message);
  }
}

interface PendingQuery {
  resolve: (r: CoreResult) => void;
  reject: (err: QueryWorkerError) => void;
  timer: NodeJS.Timeout | null;
  stdoutMax?: number;
}

interface QueryWorkerFrame {
  id: string;
  ok: boolean;
  stdout: string;
  stderr: string;
  returncode: number;
  stdoutOverflow: boolean;
  fallback: boolean;
}

function utf8Tail(text: string, maxBytes: number): string {
  const buf = Buffer.from(text, "utf-8");
  if (buf.length <= maxBytes) return text;
  let start = buf.length - maxBytes;
  while (start < buf.length && (buf[start] & 0xc0) === 0x80) start += 1;
  return buf.subarray(start).toString("utf-8");
}

function parseQueryWorkerFrame(line: string): QueryWorkerFrame | null {
  let raw: unknown;
  try {
    raw = JSON.parse(line);
  } catch {
    return null;
  }
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) return null;
  const o = raw as Record<string, unknown>;
  if (
    typeof o.id !== "string" ||
    typeof o.ok !== "boolean" ||
    typeof o.stdout !== "string" ||
    typeof o.stderr !== "string" ||
    typeof o.returncode !== "number" ||
    typeof o.stdoutOverflow !== "boolean"
  ) {
    return null;
  }
  return {
    id: o.id,
    ok: o.ok,
    stdout: o.stdout,
    stderr: o.stderr,
    returncode: o.returncode,
    stdoutOverflow: o.stdoutOverflow,
    fallback: o.fallback === true,
  };
}

function setStreamRef(stream: unknown, ref: boolean): void {
  const s = stream as { ref?: () => void; unref?: () => void } | null | undefined;
  if (ref) s?.ref?.();
  else s?.unref?.();
}

let querySeq = 0;

class QueryWorkerHandle {
  readonly pid: number | undefined;
  alive = true;
  private readonly splitter = new LineSplitter(QUERY_WORKER_MAX_LINE_BYTES);
  private readonly pending = new Map<string, PendingQuery>();
  private killTimer: NodeJS.Timeout | null = null;
  private closed = false;

  constructor(
    readonly repoRoot: string,
    readonly lane: QueryWorkerLane,
    readonly envKey: string,
    private readonly child: ChildProcess,
    private readonly onDead: () => void,
  ) {
    this.pid = child.pid;
    this.updateRef();

    child.stdin?.on("error", () => {
      this.failAndDispose("query worker stdin 写入错误", "crash");
    });

    child.stdout?.on("data", (chunk: Buffer) => {
      if (!this.alive) return;
      const { lines, overflow } = this.splitter.push(chunk);
      if (overflow) {
        this.failAndDispose("query worker 响应行超过上限", "crash");
        return;
      }
      for (const line of lines) {
        if (!line.trim()) continue;
        const frame = parseQueryWorkerFrame(line);
        if (!frame) {
          this.failAndDispose("query worker 响应协议解析失败", "crash");
          return;
        }
        const entry = this.pending.get(frame.id);
        if (!entry) {
          this.failAndDispose(`query worker 返回未知请求 id: ${frame.id}`, "crash");
          return;
        }
        this.pending.delete(frame.id);
        if (entry.timer) clearTimeout(entry.timer);
        this.updateRef();

        if (frame.fallback) {
          entry.reject(new QueryWorkerError(frame.stderr.trim() || "query worker 请求回退冷启", "fallback"));
          continue;
        }

        const exceeded =
          entry.stdoutMax !== undefined &&
          !frame.stdoutOverflow &&
          Buffer.byteLength(frame.stdout, "utf-8") > entry.stdoutMax;
        const stdoutOverflow = frame.stdoutOverflow || exceeded;
        entry.resolve({
          code: frame.returncode,
          signal: null,
          stdoutTail: utf8Tail(frame.stdout, SPAWN_TAIL_BYTES),
          stderrTail: utf8Tail(frame.stderr, SPAWN_TAIL_BYTES),
          timedOut: false,
          stdoutFull: entry.stdoutMax === undefined ? null : stdoutOverflow ? null : frame.stdout,
          stdoutOverflow,
        });
      }
    });

    // stderr 仅消费防管道写满阻塞，不污染协议流
    child.stderr?.on("data", () => undefined);

    child.on("error", (err) => {
      this.closed = true;
      if (this.killTimer !== null) {
        clearTimeout(this.killTimer);
        this.killTimer = null;
      }
      this.failAndDispose(`query worker 启动失败: ${err.message}`, "crash");
    });
    child.on("close", (code, signal) => {
      this.closed = true;
      if (this.killTimer !== null) {
        clearTimeout(this.killTimer);
        this.killTimer = null;
      }
      this.failAndDispose(`query worker 提前退出 (code=${String(code)}, signal=${String(signal)})`, "crash");
    });
  }

  private updateRef(): void {
    const active = this.alive && this.pending.size > 0;
    if (active) this.child.ref();
    else this.child.unref();
    setStreamRef(this.child.stdin, active);
    setStreamRef(this.child.stdout, active);
    setStreamRef(this.child.stderr, active);
  }

  send(op: Template, args: Record<string, unknown>, timeoutMs: number | null, stdoutMax?: number): Promise<CoreResult> {
    if (!this.alive || !this.child.stdin || this.child.stdin.destroyed) {
      return Promise.reject(new QueryWorkerError("query worker 已不可用", "crash"));
    }
    const id = `q${++querySeq}`;
    const line = `${stringifyLossless({ id, op, args, ...(stdoutMax !== undefined ? { stdoutMax } : {}) })}\n`;
    return new Promise<CoreResult>((resolve, reject) => {
      const timer =
        timeoutMs === null
          ? null
          : setTimeout(() => {
              this.handleRequestTimeout(id, `query worker 请求超时 (${op}, ${timeoutMs}ms)`);
            }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer, stdoutMax });
      this.updateRef();
      try {
        this.child.stdin!.write(line);
      } catch (err) {
        this.failAndDispose(`query worker 写入失败: ${err instanceof Error ? err.message : String(err)}`, "crash");
      }
    });
  }

  /**
   * 单请求超时：仅对真正超时的队首请求记 kind="timeout"（不再二次冷启）；
   * 排在后面的连坐请求记 kind="crash"（允许透明回退冷启），同时立即击杀坏 worker 进程组。
   */
  private handleRequestTimeout(timedOutId: string, reason: string): void {
    if (!this.alive) return;
    this.alive = false;
    this.onDead();
    const headId = this.pending.keys().next().value as string | undefined;
    for (const [id, entry] of this.pending.entries()) {
      if (entry.timer) clearTimeout(entry.timer);
      const isActualTimedOut = id === timedOutId && id === headId;
      entry.reject(new QueryWorkerError(reason, isActualTimedOut ? "timeout" : "crash"));
    }
    this.pending.clear();
    this.terminateProcessGroup(false);
    this.updateRef();
  }

  private terminateProcessGroup(syncOnly = false): void {
    try {
      this.child.stdin?.end();
    } catch {
      /* 管道已关 */
    }
    if (this.closed) return;
    const pid = this.pid;
    if (pid === undefined) return;
    try {
      process.kill(-pid, "SIGTERM");
    } catch {
      /* 进程组已不存在 */
    }
    if (syncOnly) {
      try {
        process.kill(-pid, "SIGKILL");
      } catch {
        /* 进程组已不存在 */
      }
      return;
    }
    if (this.killTimer === null) {
      this.killTimer = setTimeout(() => {
        this.killTimer = null;
        try {
          process.kill(-pid, "SIGKILL");
        } catch {
          /* 进程组已不存在 */
        }
      }, SPAWN_KILL_GRACE_MS);
      this.killTimer.unref();
    }
  }

  failAndDispose(reason: string, kind: QueryWorkerErrorKind, syncOnly = false): void {
    if (!this.alive) return;
    this.alive = false;
    this.onDead();
    const err = new QueryWorkerError(reason, kind);
    for (const entry of this.pending.values()) {
      if (entry.timer) clearTimeout(entry.timer);
      entry.reject(err);
    }
    this.pending.clear();
    this.terminateProcessGroup(syncOnly);
    this.updateRef();
  }
}

const queryWorkers = new Map<string, QueryWorkerHandle>();
let exitHookInstalled = false;

function ensureQueryWorkerExitHook(): void {
  if (exitHookInstalled) return;
  exitHookInstalled = true;
  process.once("exit", () => {
    for (const [key, handle] of [...queryWorkers.entries()]) {
      queryWorkers.delete(key);
      handle.failAndDispose("host process exit", "disposed", true);
    }
  });
}

function getOrSpawnQueryWorker(
  repoRoot: string,
  lane: QueryWorkerLane,
  env: Record<string, string>,
  envKey: string,
): QueryWorkerHandle {
  ensureQueryWorkerExitHook();
  const key = workerPoolKey(repoRoot, lane);
  const existing = queryWorkers.get(key);
  if (existing && existing.alive) {
    if (existing.envKey === envKey) return existing;
    queryWorkers.delete(key);
    existing.failAndDispose("query worker 环境变量变化，重建", "crash");
  }
  const child = spawn(pythonOf(repoRoot), ["-m", "pipeline.agent.query_worker"], {
    shell: false,
    stdio: ["pipe", "pipe", "pipe"],
    detached: true,
    cwd: repoRoot,
    env,
  });
  let handle!: QueryWorkerHandle;
  handle = new QueryWorkerHandle(repoRoot, lane, envKey, child, () => {
    if (queryWorkers.get(key) === handle) queryWorkers.delete(key);
  });
  queryWorkers.set(key, handle);
  return handle;
}

/** 销毁指定仓库（或全部仓库）的全部 lane 常驻只读 query worker（切仓与 host 关闭时调用，确保零孤儿 Python 进程）。 */
export function disposeQueryWorker(repoRoot?: string): void {
  if (repoRoot !== undefined) {
    for (const lane of ["local", "network"] as const) {
      const key = workerPoolKey(repoRoot, lane);
      const h = queryWorkers.get(key);
      if (!h) continue;
      queryWorkers.delete(key);
      h.failAndDispose("disposed", "disposed");
    }
    return;
  }
  for (const [key, h] of [...queryWorkers.entries()]) {
    queryWorkers.delete(key);
    h.failAndDispose("disposed all", "disposed");
  }
}

/** 诊断用：返回当前仓库指定 lane 常驻 query worker 的 PID（无存活实例时为 null）。 */
export function queryWorkerPid(repoRoot: string, lane: QueryWorkerLane = "local"): number | null {
  const h = queryWorkers.get(workerPoolKey(repoRoot, lane));
  return h && h.alive && h.pid !== undefined ? h.pid : null;
}

/** 仅允许白名单只读模板走常驻 worker；崩溃/协议异常/非标准替身由调用方透明回退一次性 runArgv。 */
export function queryViaWorker<T extends Template>(
  t: T,
  args: TemplateArgs[T],
  repoRoot: string,
  timeoutMs: number | null,
  stdoutMax?: number,
  env: Record<string, string> = childEnv(process.env, false),
): Promise<CoreResult> {
  if (!QUERY_WORKER_TEMPLATES.has(t)) {
    return Promise.reject(new QueryWorkerError(`模板 ${t} 不在常驻只读 worker 白名单内`, "crash"));
  }
  const envKey = stringifyLossless(env);
  const worker = getOrSpawnQueryWorker(repoRoot, queryWorkerLane(t), env, envKey);
  return worker.send(t, args as Record<string, unknown>, timeoutMs, stdoutMax);
}

/**
 * 模板的长任务例外（S8-R17）：`RUN_TTS_APPLY_PATCH` **永不**向在途子进程发信号——
 * host 进程退出时该子进程是 detached 的孤儿，自行跑完（`apply_patch_lock` 的 finally 清锁）。
 * 这里只提供一个「是否长任务」的判定，宿主退出路径据此跳过收尾。
 */
export function isLongRunning(t: Template): boolean {
  // D50-A S6：RUN_TTS（按全局读音表普通重跑）同为配音长任务，同一例外
  return t === "RUN_TTS_APPLY_PATCH" || t === "RUN_TTS";
}

export async function runCore<T extends Template>(
  t: T,
  args: TemplateArgs[T],
  ctx: { repoRoot: string },
  tag: SpawnTag = {},
  stdinData?: string | Uint8Array,
): Promise<CoreResult> {
  const { argv, timeoutMs, stdoutMax, homebrewPath } = buildArgv(t, args, ctx.repoRoot);
  recordSpawn({ template: t, argv, at: Date.now(), ...tag });
  const env = childEnv(process.env, homebrewPath === true);
  if (QUERY_WORKER_TEMPLATES.has(t) && stdinData === undefined && homebrewPath !== true) {
    try {
      return await queryViaWorker(t, args, ctx.repoRoot, timeoutMs, stdoutMax, env);
    } catch (err) {
      if (err instanceof QueryWorkerError) {
        // 主动销毁（关停/切仓）绝不再起新的冷启子进程，防止孤儿进程
        if (err.kind === "disposed") {
          return {
            code: null,
            signal: "SIGTERM",
            stdoutTail: "",
            stderrTail: err.message,
            timedOut: false,
            stdoutFull: null,
            stdoutOverflow: false,
          };
        }
        // 队首真实超时：直接回报 timedOut=true，绝不二次派发冷启导致 2× 超时与重复探测
        if (err.kind === "timeout") {
          return {
            code: null,
            signal: "SIGTERM",
            stdoutTail: "",
            stderrTail: err.message,
            timedOut: true,
            stdoutFull: null,
            stdoutOverflow: false,
          };
        }
      }
      // worker 启动失败、协议解析出错、意外退出、非标准替身或被前序连坐中断：透明回退一次性冷启
    }
  }
  return runArgv(argv, timeoutMs, ctx.repoRoot, env, stdoutMax, stdinData);
}

/**
 * Spec 10 §3.4：会话进程的窄接口；`ChildProcess` 类型/API 不漏出本文件（TG-3）。
 * stdin 为 pipe、无超时（长驻）；detached 使其成为进程组组长，退出时 host 对整个进程组收尾（§2.10）。
 */
export interface SessionProc {
  readonly pid: number | undefined;
  write(line: string): void;
  onStdout(fn: (chunk: Buffer) => void): void;
  onStderr(fn: (chunk: Buffer) => void): void;
  onExit(fn: (code: number | null, signal: string | null) => void): void;
  /** group=true 时对整组发信号（结束序列的 SIGKILL）；SIGTERM 只发给会话 pid（§2.10）。 */
  signal(sig: NodeJS.Signals, group: boolean): void;
}

export function spawnSession(t: SessionTemplate, args: { ep?: string; sid?: string; fresh?: boolean; cont?: boolean }, ctx: { repoRoot: string }, extraEnv: Record<string, string>): SessionProc {
  const argv = sessionArgv(t, args.ep, ctx.repoRoot, args.sid, args.fresh === true, args.cont === true);
  // spawn 日志只记模板名与 argv，不记环境（§3.4）；密钥值绝不进任何日志（TH-6）
  recordSpawn({ template: t, argv, at: Date.now() });
  const child = spawn(argv[0], argv.slice(1), {
    shell: false,
    stdio: ["pipe", "pipe", "pipe"],
    detached: true,
    cwd: ctx.repoRoot,
    // N49：会话里 run_pipeline 起的作业（jobs.py 原样继承本 env）按名字调 ffmpeg/ffprobe（与 acquire 的 yt-dlp），
    // 它们只在 /opt/homebrew/bin——与 SEAL_SCRIPT、RUN_TTS_APPLY_PATCH 同一开口（A3）。追加在末尾，系统目录里的同名程序仍优先。
    // extraEnv 只可能是密钥变量：指名 PATH 的配置在注入前就被 validKeyEnvName 拒掉（TH-7），覆盖不到这里。
    env: { ...childEnv(process.env, true), ...extraEnv },
  });
  return {
    pid: child.pid,
    write: (line) => void child.stdin?.write(line),
    onStdout: (fn) => void child.stdout?.on("data", fn),
    onStderr: (fn) => void child.stderr?.on("data", fn),
    onExit: (fn) => child.on("exit", (code, signal) => fn(code, signal ?? null)),
    signal: (sig, group) => {
      const pid = child.pid;
      if (pid === undefined) return;
      try {
        process.kill(group ? -pid : pid, sig);
      } catch {
        /* 进程组已不存在 */
      }
    },
  };
}

/** §2.10 进程组清理：会话 pid 退出后若组内仍有成员，对整组发一次 SIGKILL。 */
export function killGroup(pid: number): void {
  try {
    process.kill(-pid, "SIGKILL");
  } catch {
    /* 进程组已不存在 */
  }
}

/** 组内是否仍有存活成员（探测用；EPERM 也表示存在）。 */
export function groupAlive(pid: number): boolean {
  try {
    process.kill(-pid, 0);
    return true;
  } catch (e) {
    return (e as NodeJS.ErrnoException).code === "EPERM";
  }
}
