// Spec 10 §3.2：会话进程出站帧的校验（host 唯一的帧入口）。消费 Spec 9 §3.1 v1 + S9-R1/R2/R4。
// 纯函数、零 I/O：stdout 切行与字节上限在 host/sessions.ts，这里只管「一行是不是合法帧」。
// 规则 3~5：t 必须在出站闭集里；按 t 检查必需键存在且为预期原始类型；多出的键忽略（向前兼容）；
// 任何整数若 !Number.isSafeInteger 一律 malformed（Spec 8 RF-23 同一教训：JSON 数字越过 2^53 已经失真）。

export const OUT_TYPES = [
  "ready",
  "history",
  "turn_started",
  "thinking_delta",
  "thinking",
  "assistant_delta",
  "assistant",
  "tool",
  "request",
  "request_closed",
  "command_result",
  "stop_points",
  "turn_finished",
  "log",
  "notice",
  "error",
  "bye",
  // D79：回合在途时发来的消息排队（照 Pi 的 steering）：入队回执 / 送达模型 / 回合非正常结束退回输入框
  "queued",
  "steer_delivered",
  "steer_returned",
  // D80 R1：会话首轮结束后后台起好的标题（帧级 sid 即该会话）；侧栏据此重取会话列表
  "session_title",
  // D91：本会话实际模型与推理强度（ready 之后一帧、每次切换后一帧）；输入框下的模型 / 推理按钮据此显示
  "model_config",
  // 重构：单一权威运行态事件流（瞬态槽位，不进 entries[] 历史缓冲）
  "activity",
  // ADR-0033：选题会话经 create_episode 审批卡原地建期并转正，通知宿主重键会话、刷新侧栏并切期
  "episode_bound",
] as const;

export type OutType = (typeof OUT_TYPES)[number];

export const ACTIVITY_PHASES = [
  "requesting",
  "thinking",
  "streaming",
  "tools",
  "retrying",
  "compacting",
  "awaiting_human",
  "wrapup",
] as const;

export type ActivityPhase = (typeof ACTIVITY_PHASES)[number];

export interface ActiveToolInfo {
  index: number;
  name: string;
  summary: string;
  startedMs: number;
}

export type ConvActivity =
  | {
      turnId: string;
      phase: "requesting";
      step: number;
      sinceMs: number;
      payloadBytes: number;
      estTokens: number;
      model: string;
      effort: string | null;
      timeoutS: number | null;
    }
  | { turnId: string; phase: "thinking"; step: number; sinceMs: number; hasStream: boolean }
  | { turnId: string; phase: "streaming"; step: number; sinceMs: number }
  | { turnId: string; phase: "tools"; step: number; sinceMs: number; active: ActiveToolInfo[] }
  | {
      turnId: string;
      phase: "retrying";
      step: number;
      sinceMs: number;
      attempt: number;
      maxAttempts: number;
      delayS: number;
      reason: string;
      action: string;
    }
  | { turnId: string; phase: "compacting"; step: number; sinceMs: number; reason: string }
  | {
      turnId: string;
      phase: "awaiting_human";
      step: number;
      sinceMs: number;
      requestId: string;
      kind: string;
      tool: string | null;
    }
  | { turnId: string; phase: "wrapup"; step: number; sinceMs: number; reason: string };

export type OutFrame = { v: 1; t: OutType; seq: number; sid: string | null } & Record<string, unknown>;

export type ParseResult = { ok: true; frame: OutFrame } | { ok: false; reason: "malformed" };

type Kind = "string" | "number" | "boolean" | "array" | "object" | "null";

/**
 * 每类帧的必需键与允许类型（null 表示允许为 null）。缺键或类型不符即 malformed。
 * 导出只为 TX-0（Spec 10 PR4）：拿真实 core 实际发出的键集合与这张表逐类比对，两侧不各写期望。
 */
export const REQUIRED: Record<OutType, Record<string, readonly Kind[]>> = {
  ready: {
    episode: ["string", "null"],
    scope: ["string"],
    continue_status: ["string"],
    llm: ["string"],
    degrade_reason: ["string", "null"],
    code_freeze_ok: ["boolean"],
    history_count: ["number"],
    session_bytes: ["number"],
    other_sessions: ["array"],
    resume_prompt_tokens: ["number", "null"], // D64：继续会话带回上次 turn_end 的 prompt_tokens；新会话 / 没测到为 null
    context_window: ["number", "null"], // D62 人裁决⑤：读数分母 = 当前模型标称窗口；窗口表里没有该模型为 null
    resume_prompt_chars: ["number", "null"], // D64：同上，prompt_chars（服务商不给 token 时的回落口径）
    session_kind: ["string"], // D81：episode | volume | project | idea
    project: ["string", "null"], // D81：卷 / 企划会话所属企划目录名；普通期与选题为 null
    // D91：本会话实际模型与推理强度（同 model_config 帧）
    model: ["string", "null"],
    reasoning_effort: ["string", "null"],
    model_source: ["string"],
    effort_source: ["string"],
  },
  history: { index: ["number"], role: ["string"], text: ["string"], name: ["string", "null"] },
  turn_started: { turn_id: ["string"] },
  thinking_delta: { turn_id: ["string"], text: ["string"] },
  thinking: { turn_id: ["string"], text: ["string"] },
  assistant_delta: { turn_id: ["string"], text: ["string"] },
  assistant: { turn_id: ["string"], kind: ["string"], text: ["string"] },
  tool: {
    turn_id: ["string"],
    phase: ["string"],
    index: ["number"],
    name: ["string"],
    summary: ["string"],
    ok: ["boolean", "null"],
    observation: ["string", "null"],
    duplicate: ["boolean"],
  },
  request: {
    request_id: ["string"],
    kind: ["string"],
    turn_id: ["string", "null"],
    title: ["string"],
    card_text: ["string"],
    fields: ["object"],
    options: ["array"],
    feedback_allowed: ["boolean"],
  },
  request_closed: { request_id: ["string"], reason: ["string"], decision: ["string", "null"] },
  command_result: { name: ["string"], ok: ["boolean"], text: ["string"] },
  stop_points: { items: ["array"], turn_id: ["string", "null"] },
  turn_finished: {
    turn_id: ["string"],
    stopped: ["string"],
    llm_calls: ["number"],
    tool_calls: ["number"],
    tool_executions: ["number"],
    duplicates_rejected: ["number"],
    checkpoints: ["number"],
    wrapup: ["string"],
    duration_s: ["number"],
    prompt_chars: ["number"],
    prompt_tokens: ["number", "null"], // D56：服务商响应 usage.prompt_tokens；不给为 null
    lookups: ["object", "null"], // D48 ①：本回合查证调用按类计数（subs/presence/notes/web）；无模型回合为 null
    compacted: ["boolean"], // D62 人裁决②：本回合压缩过上下文（含对话框 /compact 的压缩回合）
    tokens_before: ["number", "null"], // D62：本回合首次压缩前的读数；没压缩为 null
    tokens_after: ["number", "null"], // D62：本回合末次压缩后的读数；没压缩为 null
    context_window: ["number", "null"], // D62 人裁决⑤：本回合所用模型的标称窗口；表里没有为 null
  },
  log: { stream: ["string"], text: ["string"] },
  notice: { level: ["string"], code: ["string"], text: ["string"] },
  error: { code: ["string"], message: ["string"] },
  bye: { reason: ["string"] },
  queued: { id: ["string"], text: ["string"] },
  steer_delivered: { turn_id: ["string"], ids: ["array"] },
  steer_returned: { items: ["array"] },
  session_title: { title: ["string"], source: ["string"] },
  model_config: {
    model: ["string", "null"], // 缺配置时为 null
    reasoning_effort: ["string", "null"], // null = 不发推理参数（模型默认）
    model_source: ["string"], // "session" = 本会话设置；"default" = 默认配置
    effort_source: ["string"],
  },
  activity: {
    turn_id: ["string"],
    phase: ["string"],
    step: ["number"],
    since_ms: ["number"],
  },
  episode_bound: {
    episode: ["string"],
    session_kind: ["string"],
    scope: ["string"],
    migrated: ["boolean"],
    messages: ["number"],
  },
};

/** history 的 tool 条目多一个必需键 ok（S9-R1）；bash 的 tool 帧与 history 的 bash 条目多一个必需键 command
 *  （D76：完整命令，工具行复制用；继续会话后的旧工具行同样能复制）。 */
export const CONDITIONAL: Partial<Record<OutType, (f: Record<string, unknown>) => Record<string, readonly Kind[]> | null>> = {
  // 凭据由 auth.local.json 满足时 core 带出 credential_source（auth_match | auth_fallback）；有键才查，必须是字符串
  ready: (f) => ("credential_source" in f ? { credential_source: ["string"] } : null),
  history: (f): Record<string, readonly Kind[]> | null => {
    if (f.role === "tool") {
      return {
        ...(f.name === "bash" ? { ok: ["boolean"], command: ["string"], description: ["string"] } : { ok: ["boolean"] }),
        ...("summary" in f ? { summary: ["string"] as const } : {}),
        ...("args" in f ? { args: ["object"] as const } : {}),
        ...("result_meta" in f ? { result_meta: ["string"] as const } : {}),
        ...("result_preview" in f ? { result_preview: ["string"] as const } : {}),
        ...("handoff" in f ? { handoff: ["string"] as const } : {}),
        ...("verdict" in f ? { verdict: ["string"] as const } : {}),
        ...("duplicate" in f ? { duplicate: ["boolean"] as const } : {}),
      };
    }
    if (f.role === "user") {
      const extra: Record<string, readonly Kind[]> = {
        ...("steer" in f ? { steer: ["boolean"] as const } : {}),
        ...("annotations" in f ? { annotations: ["array"] as const } : {}),
      };
      return Object.keys(extra).length > 0 ? extra : null;
    }
    if (f.role === "turn_end") {
      return {
        stopped: ["string"],
        llm_calls: ["number"],
        tool_calls: ["number"],
        tool_executions: ["number"],
        duplicates_rejected: ["number"],
        checkpoints: ["number"],
        wrapup: ["string"],
        duration_s: ["number"],
        prompt_chars: ["number"],
        prompt_tokens: ["number", "null"],
        lookups: ["object", "null"],
        compacted: ["boolean"],
        tokens_before: ["number", "null"],
        tokens_after: ["number", "null"],
        ...("thoughts_tokens" in f ? { thoughts_tokens: ["number"] as const } : {}),
      };
    }
    return null;
  },
  // D80：bash 另带 description（模型给的用途，工具行主文本）；与 command 同为模型参数、不是工具结果
  // D82：成功的 tickets open 带 handoff（交接文本，core 模板生成）；有键才查，必须是字符串
  // D118：退出码 1 属正常结果的失败调用带 verdict（有差异 / 无匹配 / 机检未通过，core 判定）；有键才查
  // D173（3A）：core 侧受控提炼的工具结果元信息与截断预览（桌面端不解析工具 JSON）；有键才查
  tool: (f) => {
    const extra: Record<string, readonly Kind[]> = {
      ...(f.name === "bash" ? { command: ["string"], description: ["string"] } : {}),
      ...("args" in f ? { args: ["object"] } : {}),
      ...("result_meta" in f ? { result_meta: ["string"] } : {}),
      ...("result_preview" in f ? { result_preview: ["string"] } : {}),
      ...("handoff" in f ? { handoff: ["string"] } : {}),
      ...("verdict" in f ? { verdict: ["string"] } : {}),
    };
    return Object.keys(extra).length > 0 ? extra : null;
  },
  // D173（1A）：服务商报告的思考 token（如 Google thoughtsTokenCount）；有键才查，必须是整数
  turn_finished: (f) => ("thoughts_tokens" in f ? { thoughts_tokens: ["number"] } : null),
  // D82 Q5（人选 K1）：开单卡带卡面摘要；有键才查，必须是字符串（其余卡不带）
  request: (f) => ("card_summary" in f ? { card_summary: ["string"] } : null),
  // 图片区域批注随排队回执透传；有键才查，必须是数组
  queued: (f) => ("annotations" in f ? { annotations: ["array"] } : null),
  // 回合内模型调用序号（1-based）；有键才查，必须是数字（按 (turn_id, step) 精确对齐流式与定型内容块）
  thinking_delta: (f) => ("step" in f ? { step: ["number"] } : null),
  thinking: (f) => ("step" in f ? { step: ["number"] } : null),
  assistant_delta: (f) => ("step" in f ? { step: ["number"] } : null),
  assistant: (f) => ("step" in f ? { step: ["number"] } : null),
  // 单一权威运行态帧按 phase 精确校验（与 pipeline/agent/protocol.py::_build_activity_frame 逐键对拍，严守 TX-0）
  activity: (f): Record<string, readonly Kind[]> | null => {
    switch (f.phase) {
      case "requesting":
        return {
          payload_bytes: ["number"],
          est_tokens: ["number"],
          model: ["string"],
          effort: ["string", "null"],
          timeout_s: ["number", "null"],
        };
      case "thinking":
        return { has_stream: ["boolean"] };
      case "streaming":
        return null;
      case "tools":
        return { active: ["array"] };
      case "retrying":
        return {
          attempt: ["number"],
          max_attempts: ["number"],
          delay_s: ["number"],
          reason: ["string"],
          action: ["string"],
        };
      case "compacting":
        return { reason: ["string"] };
      case "awaiting_human":
        return { request_id: ["string"], kind: ["string"], tool: ["string", "null"] };
      case "wrapup":
        return { reason: ["string"] };
      default:
        return null;
    }
  },
};

function kindOf(v: unknown): Kind {
  if (v === null) return "null";
  if (typeof v === "string") return "string";
  if (typeof v === "number") return "number";
  if (typeof v === "boolean") return "boolean";
  if (Array.isArray(v)) return "array";
  if (typeof v === "object") return "object";
  return "string"; // 不会命中任何允许列表
}

/** 整数若超出安全范围即失真：JSON.parse 已经把它变成双精度，无法回头（Spec 9 承诺不含这种数）。 */
function badInteger(f: Record<string, unknown>): boolean {
  for (const v of Object.values(f)) {
    if (typeof v === "number" && Number.isInteger(v) && !Number.isSafeInteger(v)) return true;
  }
  return false;
}

function matches(f: Record<string, unknown>, required: Record<string, readonly Kind[]>): boolean {
  for (const [key, kinds] of Object.entries(required)) {
    if (!Object.prototype.hasOwnProperty.call(f, key)) return false;
    if (!kinds.includes(kindOf(f[key]))) return false;
  }
  return true;
}

function validActiveToolItem(v: unknown): boolean {
  if (v === null || typeof v !== "object" || Array.isArray(v)) return false;
  const o = v as Record<string, unknown>;
  if (typeof o.index !== "number" || !Number.isSafeInteger(o.index)) return false;
  if (typeof o.name !== "string" || typeof o.summary !== "string") return false;
  if (typeof o.started_ms !== "number" || !Number.isSafeInteger(o.started_ms)) return false;
  return true;
}

export function parseActivityFrame(f: OutFrame): ConvActivity | null {
  if (f.t !== "activity") return null;
  const phase = f.phase;
  if (typeof phase !== "string" || !(ACTIVITY_PHASES as readonly string[]).includes(phase)) return null;
  const turnId = String(f.turn_id);
  const step = Number(f.step);
  const sinceMs = Number(f.since_ms);
  switch (phase as ActivityPhase) {
    case "requesting":
      return {
        turnId,
        phase: "requesting",
        step,
        sinceMs,
        payloadBytes: Number(f.payload_bytes),
        estTokens: Number(f.est_tokens),
        model: String(f.model),
        effort: f.effort === null ? null : String(f.effort),
        timeoutS: f.timeout_s === null ? null : Number(f.timeout_s),
      };
    case "thinking":
      return { turnId, phase: "thinking", step, sinceMs, hasStream: f.has_stream === true };
    case "streaming":
      return { turnId, phase: "streaming", step, sinceMs };
    case "tools": {
      const raw = Array.isArray(f.active) ? f.active : [];
      const active: ActiveToolInfo[] = [];
      for (const item of raw) {
        if (!validActiveToolItem(item)) continue;
        const o = item as Record<string, unknown>;
        active.push({
          index: Number(o.index),
          name: String(o.name),
          summary: String(o.summary),
          startedMs: Number(o.started_ms),
        });
      }
      return { turnId, phase: "tools", step, sinceMs, active };
    }
    case "retrying":
      return {
        turnId,
        phase: "retrying",
        step,
        sinceMs,
        attempt: Number(f.attempt),
        maxAttempts: Number(f.max_attempts),
        delayS: Number(f.delay_s),
        reason: String(f.reason),
        action: String(f.action),
      };
    case "compacting":
      return { turnId, phase: "compacting", step, sinceMs, reason: String(f.reason) };
    case "awaiting_human":
      return {
        turnId,
        phase: "awaiting_human",
        step,
        sinceMs,
        requestId: String(f.request_id),
        kind: String(f.kind),
        tool: f.tool === null ? null : String(f.tool),
      };
    case "wrapup":
      return { turnId, phase: "wrapup", step, sinceMs, reason: String(f.reason) };
  }
}

export function parseOutFrame(line: string): ParseResult {
  let raw: unknown;
  try {
    raw = JSON.parse(line);
  } catch {
    return { ok: false, reason: "malformed" };
  }
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) return { ok: false, reason: "malformed" };
  const f = raw as Record<string, unknown>;
  if (f.v !== 1) return { ok: false, reason: "malformed" };
  const t = f.t;
  if (typeof t !== "string" || !(OUT_TYPES as readonly string[]).includes(t)) return { ok: false, reason: "malformed" };
  const type = t as OutType;
  if (typeof f.seq !== "number" || !Number.isFinite(f.seq)) return { ok: false, reason: "malformed" };
  if (!(f.sid === null || typeof f.sid === "string")) return { ok: false, reason: "malformed" };
  if (!matches(f, REQUIRED[type])) return { ok: false, reason: "malformed" };
  if (type === "activity") {
    if (typeof f.phase !== "string" || !(ACTIVITY_PHASES as readonly string[]).includes(f.phase)) {
      return { ok: false, reason: "malformed" };
    }
  }
  const extra = CONDITIONAL[type]?.(f);
  if (extra && !matches(f, extra)) return { ok: false, reason: "malformed" };
  if (type === "activity" && f.phase === "tools") {
    if (!Array.isArray(f.active) || !f.active.every(validActiveToolItem)) {
      return { ok: false, reason: "malformed" };
    }
  }
  if (badInteger(f)) return { ok: false, reason: "malformed" };
  return { ok: true, frame: f as OutFrame };
}
