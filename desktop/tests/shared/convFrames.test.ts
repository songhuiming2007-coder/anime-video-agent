// TV-1：出站帧校验（Spec 10 §3.2 规则 3~5）。
import { describe, expect, it } from "vitest";
import { OUT_TYPES, parseOutFrame } from "../../src/shared/convFrames";

const base = { v: 1, seq: 1, sid: "s1" };
const valid: Record<string, Record<string, unknown>> = {
  ready: { episode: "E", scope: "pipeline", continue_status: "new", llm: "ok", degrade_reason: null, code_freeze_ok: true, history_count: 0, session_bytes: 0, other_sessions: [], resume_prompt_tokens: null, resume_prompt_chars: null, context_window: null, session_kind: "volume", project: "P", model: "fake", reasoning_effort: null, model_source: "default", effort_source: "default" },
  history: { index: 0, role: "user", text: "hi", name: null },
  turn_started: { turn_id: "t1" },
  thinking_delta: { turn_id: "t1", text: "先核对时间码" },
  thinking: { turn_id: "t1", text: "先核对时间码，再读草稿" },
  assistant_delta: { turn_id: "t1", text: "你好" },
  assistant: { turn_id: "t1", kind: "answer", text: "ok" },
  tool: { turn_id: "t1", phase: "start", index: 0, name: "read_episode_file", summary: "02-script.md", ok: null, observation: null, duplicate: false },
  request: { request_id: "q1", kind: "tool_call", turn_id: "t1", title: "t", card_text: "c", fields: { tool: "browser" }, options: ["approve", "reject"], feedback_allowed: true },
  request_closed: { request_id: "q1", reason: "answered", decision: "approve" },
  command_result: { name: "scope", ok: true, text: "asset" },
  stop_points: { items: [], turn_id: "t1" },
  turn_finished: { turn_id: "t1", stopped: "done", llm_calls: 1, tool_calls: 1, tool_executions: 1, duplicates_rejected: 0, checkpoints: 0, wrapup: "none", duration_s: 1, prompt_chars: 10, lookups: null, prompt_tokens: null, compacted: false, tokens_before: null, tokens_after: null, context_window: null },
  log: { stream: "stdout", text: "x" },
  notice: { level: "warn", code: "code_freeze", text: "n" },
  error: { code: "E_BUSY", message: "busy" },
  bye: { reason: "eof" },
  queued: { id: "q1", text: "改成 X" },
  steer_delivered: { turn_id: "t1", ids: ["q1"] },
  steer_returned: { items: [{ id: "q1", text: "改成 X" }] },
  session_title: { title: "检查稿件字数", source: "generated" },
  model_config: { model: "kimi-k3", reasoning_effort: null, model_source: "session", effort_source: "default" },
  activity: { turn_id: "t1", phase: "streaming", step: 1, since_ms: 1700000000000 },
  episode_bound: { episode: "2026-12-20-尼古喵喵-测试", session_kind: "episode", scope: "creative", migrated: true, messages: 6 },
};

describe("TV-1 parseOutFrame", () => {
  it("D82 PR-C：request 帧的 card_summary 有键才查，必须是字符串", () => {
    const req = { ...base, t: "request", request_id: "r1", kind: "tool_call", turn_id: "t1", title: "x", card_text: "全文", fields: {}, options: ["approve", "reject"], feedback_allowed: true };
    expect(parseOutFrame(JSON.stringify(req)).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...req, card_summary: "摘要" })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...req, card_summary: ["摘要"] })).ok).toBe(false);
    expect(parseOutFrame(JSON.stringify({ ...req, card_summary: null })).ok).toBe(false);
  });
  it("D82：tool / history 帧的 handoff 有键才查，必须是字符串", () => {
    const tool = { ...base, t: "tool", ...valid.tool, name: "run_pipeline", phase: "end", ok: true };
    expect(parseOutFrame(JSON.stringify(tool)).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...tool, handoff: "请处理工单 /x/tickets/T-1.md" })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...tool, handoff: 3 })).ok).toBe(false);
    const hist = { ...base, t: "history", index: 0, role: "tool", text: "", name: "run_pipeline", ok: true };
    expect(parseOutFrame(JSON.stringify({ ...hist, handoff: "x" })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...hist, handoff: null })).ok).toBe(false);
  });
  it("D118：tool / history 帧的 verdict 有键才查，必须是字符串", () => {
    const tool = { ...base, t: "tool", ...valid.tool, name: "bash", phase: "end", ok: false, command: "diff a b", description: "" };
    expect(parseOutFrame(JSON.stringify({ ...tool, verdict: "有差异" })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...tool, verdict: 1 })).ok).toBe(false);
    const hist = { ...base, t: "history", index: 0, role: "tool", text: "x", name: "run_pipeline", ok: false };
    expect(parseOutFrame(JSON.stringify({ ...hist, verdict: "机检未通过" })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...hist, verdict: null })).ok).toBe(false);
  });
  it("D174：history(tool) 条件键 duplicate 有键才查，必须是布尔值", () => {
    const hist = { ...base, t: "history", index: 0, role: "tool", text: '{"ok":false,"error":"重复调用：…"}', name: "read_artifact", ok: false };
    expect(parseOutFrame(JSON.stringify(hist)).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...hist, duplicate: true })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...hist, duplicate: false })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...hist, duplicate: "yes" })).ok).toBe(false);
    expect(parseOutFrame(JSON.stringify({ ...hist, duplicate: null })).ok).toBe(false);
  });
  it("D81：ready 缺 session_kind → malformed；project 为 null 合法、为数字 malformed", () => {
    const { session_kind: _drop, ...noKind } = valid.ready;
    expect(parseOutFrame(JSON.stringify({ ...base, t: "ready", ...noKind })).ok).toBe(false);
    expect(parseOutFrame(JSON.stringify({ ...base, t: "ready", ...valid.ready, project: null })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...base, t: "ready", ...valid.ready, project: 3 })).ok).toBe(false);
  });
  it("出站闭集每种各一个合法样例通过", () => {
    expect(Object.keys(valid).sort()).toEqual([...OUT_TYPES].sort());
    for (const t of OUT_TYPES) {
      const r = parseOutFrame(JSON.stringify({ ...base, t, ...valid[t] }));
      expect(r.ok, t).toBe(true);
    }
  });

  it("history 的 tool 条目要求 ok；其余角色不要求", () => {
    expect(parseOutFrame(JSON.stringify({ ...base, t: "history", index: 0, role: "tool", text: "x", name: "t", ok: false })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...base, t: "history", index: 0, role: "tool", text: "x", name: "t" })).ok).toBe(false);
    expect(parseOutFrame(JSON.stringify({ ...base, t: "history", index: 0, role: "user", text: "x", name: null })).ok).toBe(true);
  });

  it("D76 / D80：bash 的 tool 帧要求 command 与 description（字符串）；其余工具不要求", () => {
    const bash = { ...base, t: "tool", ...valid.tool, name: "bash", summary: "ls" };
    expect(parseOutFrame(JSON.stringify({ ...bash, command: "ls -la", description: "列目录" })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...bash, command: "ls -la", description: "" })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify(bash)).ok).toBe(false);
    expect(parseOutFrame(JSON.stringify({ ...bash, command: null, description: "" })).ok).toBe(false);
    expect(parseOutFrame(JSON.stringify({ ...bash, command: "ls -la" })).ok).toBe(false); // D80：缺 description
    expect(parseOutFrame(JSON.stringify({ ...bash, command: "ls -la", description: null })).ok).toBe(false);
    expect(parseOutFrame(JSON.stringify({ ...base, t: "tool", ...valid.tool })).ok).toBe(true);
  });

  it("D76 / D80：history 的 bash 条目要求 command 与 description；其余工具条目与非 tool 角色不要求", () => {
    const h = { ...base, t: "history", index: 0, role: "tool", text: "", ok: true };
    expect(parseOutFrame(JSON.stringify({ ...h, name: "bash", command: "ls", description: "" })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...h, name: "bash" })).ok).toBe(false);
    expect(parseOutFrame(JSON.stringify({ ...h, name: "bash", command: "ls" })).ok).toBe(false); // D80：缺 description
    expect(parseOutFrame(JSON.stringify({ ...h, name: "read_artifact" })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...h, name: null })).ok).toBe(true);
  });

  it("缺必需键、类型不符、v: 2、未知 t、非对象 → malformed", () => {
    expect(parseOutFrame(JSON.stringify({ ...base, t: "turn_started" }))).toEqual({ ok: false, reason: "malformed" });
    expect(parseOutFrame(JSON.stringify({ ...base, t: "turn_started", turn_id: 7 }))).toEqual({ ok: false, reason: "malformed" });
    expect(parseOutFrame(JSON.stringify({ ...base, v: 2, t: "bye", reason: "x" }))).toEqual({ ok: false, reason: "malformed" });
    expect(parseOutFrame(JSON.stringify({ ...base, t: "no_such", x: 1 }))).toEqual({ ok: false, reason: "malformed" });
    expect(parseOutFrame("[1,2]")).toEqual({ ok: false, reason: "malformed" });
    expect(parseOutFrame("null")).toEqual({ ok: false, reason: "malformed" });
    expect(parseOutFrame("not json")).toEqual({ ok: false, reason: "malformed" });
  });

  it("seq 为超过 2^53 的整数（以文本构造）→ malformed；多出的键被忽略", () => {
    const text = `{"v":1,"t":"bye","seq":9007199254740993,"sid":null,"reason":"x"}`;
    expect(parseOutFrame(text)).toEqual({ ok: false, reason: "malformed" });
    const extra = parseOutFrame(JSON.stringify({ ...base, t: "bye", reason: "x", future: { deep: [1, 2] }, more: "y" }));
    expect(extra.ok).toBe(true);
    if (extra.ok) expect((extra.frame as { future?: unknown }).future).toEqual({ deep: [1, 2] });
  });

  it("sid 允许 null，不允许数字", () => {
    expect(parseOutFrame(JSON.stringify({ v: 1, t: "bye", seq: 1, sid: null, reason: "x" })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ v: 1, t: "bye", seq: 1, sid: 3, reason: "x" })).ok).toBe(false);
  });

  it("D173：tool / history(tool) 条件键 result_meta / result_preview、turn_finished.thoughts_tokens 与 history(turn_end)", () => {
    const tool = { ...base, t: "tool", ...valid.tool, phase: "end", ok: true };
    expect(parseOutFrame(JSON.stringify({ ...tool, result_meta: "120 行 · 4.1KB", result_preview: "第 1 行" })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...tool, result_meta: 123 })).ok).toBe(false);
    expect(parseOutFrame(JSON.stringify({ ...tool, result_preview: null })).ok).toBe(false);

    const histTool = { ...base, t: "history", index: 0, role: "tool", text: "", name: "read_artifact", ok: true };
    expect(parseOutFrame(JSON.stringify({ ...histTool, result_meta: "共 80 行", result_preview: "preview" })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...histTool, result_meta: false })).ok).toBe(false);

    expect(parseOutFrame(JSON.stringify({ ...base, t: "history", index: 1, role: "thinking", text: "先查字幕", name: null })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...base, t: "history", index: 1, role: "user", text: "插话", name: null, steer: true })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...base, t: "history", index: 1, role: "user", text: "插话", name: null, steer: "yes" })).ok).toBe(false);

    const fin = { ...base, t: "turn_finished", ...valid.turn_finished };
    expect(parseOutFrame(JSON.stringify({ ...fin, thoughts_tokens: 2400 })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...fin, thoughts_tokens: null })).ok).toBe(false);
    expect(parseOutFrame(JSON.stringify({ ...fin, thoughts_tokens: "2400" })).ok).toBe(false);

    const histTurnEnd = {
      ...base,
      t: "history",
      index: 2,
      role: "turn_end",
      text: "",
      name: null,
      stopped: "done",
      llm_calls: 2,
      tool_calls: 1,
      tool_executions: 1,
      duplicates_rejected: 0,
      checkpoints: 0,
      wrapup: "none",
      duration_s: 5.4,
      prompt_chars: 1200,
      lookups: { subs: 0, presence: 0, notes: 1, web: 0 },
      prompt_tokens: 4200,
      compacted: false,
      tokens_before: null,
      tokens_after: null,
    };
    expect(parseOutFrame(JSON.stringify(histTurnEnd)).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...histTurnEnd, thoughts_tokens: 900 })).ok).toBe(true);
    const { stopped: _dropStopped, ...missingStopped } = histTurnEnd;
    expect(parseOutFrame(JSON.stringify(missingStopped)).ok).toBe(false);
    expect(parseOutFrame(JSON.stringify({ ...histTurnEnd, thoughts_tokens: "bad" })).ok).toBe(false);
  });

  it("history(user) 与 queued 条件键 annotations 有键才查，必须是数组", () => {
    const annots = [{ root: "episodes", rel: "ep1/07-cover/edit-16x9.png", x: 0.1, y: 0.2, w: 0.3, h: 0.2, comment: "放大标题" }];
    const histUser = { ...base, t: "history", index: 0, role: "user", text: "", name: null };
    expect(parseOutFrame(JSON.stringify({ ...histUser, annotations: annots })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...histUser, steer: true, annotations: annots })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...histUser, annotations: "bad" })).ok).toBe(false);

    const queued = { ...base, t: "queued", id: "q1", text: "" };
    expect(parseOutFrame(JSON.stringify({ ...queued, annotations: annots })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...queued, annotations: null })).ok).toBe(false);
  });

  it("ready 条件键 credential_source 有键才查，必须是字符串", () => {
    expect(parseOutFrame(JSON.stringify({ ...base, t: "ready", ...valid.ready })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...base, t: "ready", ...valid.ready, credential_source: "auth_match" })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...base, t: "ready", ...valid.ready, credential_source: "auth_fallback" })).ok).toBe(true);
    expect(parseOutFrame(JSON.stringify({ ...base, t: "ready", ...valid.ready, credential_source: null })).ok).toBe(false);
    expect(parseOutFrame(JSON.stringify({ ...base, t: "ready", ...valid.ready, credential_source: 123 })).ok).toBe(false);
  });

  it("activity 帧 8 种 phase 精确校验 + 非法 phase/缺键/坏 active 项判 malformed；step 条件键校验", () => {
    const phases: Record<string, Record<string, unknown>> = {
      requesting: { payload_bytes: 120_000, est_tokens: 40_000, model: "gemini-4-neon", effort: "high", timeout_s: 300 },
      thinking: { has_stream: true },
      streaming: {},
      tools: { active: [{ index: 0, name: "web_fetch", summary: "https://a", started_ms: 1000 }] },
      retrying: { attempt: 1, max_attempts: 2, delay_s: 2, reason: "timeout", action: "aged_retry" },
      compacting: { reason: "manual" },
      awaiting_human: { request_id: "q1", kind: "tool_call", tool: "bash" },
      wrapup: { reason: "interrupted" },
    };
    for (const [phase, extra] of Object.entries(phases)) {
      const f = { ...base, t: "activity", turn_id: "t1", phase, step: 1, since_ms: 1000, ...extra };
      expect(parseOutFrame(JSON.stringify(f)).ok, phase).toBe(true);
    }
    // requesting 的 effort 与 timeout_s 允许 null
    expect(parseOutFrame(JSON.stringify({ ...base, t: "activity", turn_id: "t1", phase: "requesting", step: 1, since_ms: 1000, payload_bytes: 100, est_tokens: 20, model: "m", effort: null, timeout_s: null })).ok).toBe(true);
    // awaiting_human 的 tool 允许 null
    expect(parseOutFrame(JSON.stringify({ ...base, t: "activity", turn_id: "t1", phase: "awaiting_human", step: 1, since_ms: 1000, request_id: "q1", kind: "checkpoint", tool: null })).ok).toBe(true);
    // 未知 phase / 缺条件键 / active 坏元素 → malformed
    expect(parseOutFrame(JSON.stringify({ ...base, t: "activity", turn_id: "t1", phase: "bogus", step: 1, since_ms: 1000 })).ok).toBe(false);
    expect(parseOutFrame(JSON.stringify({ ...base, t: "activity", turn_id: "t1", phase: "thinking", step: 1, since_ms: 1000 })).ok).toBe(false);
    expect(parseOutFrame(JSON.stringify({ ...base, t: "activity", turn_id: "t1", phase: "tools", step: 1, since_ms: 1000, active: [{ index: "0", name: "x", summary: "", started_ms: 1 }] })).ok).toBe(false);
    // step 条件键：有键必为数字
    for (const t of ["thinking_delta", "thinking", "assistant_delta", "assistant"] as const) {
      expect(parseOutFrame(JSON.stringify({ ...base, t, ...valid[t], step: 2 })).ok, t).toBe(true);
      expect(parseOutFrame(JSON.stringify({ ...base, t, ...valid[t], step: "2" })).ok, t).toBe(false);
    }
  });
});
