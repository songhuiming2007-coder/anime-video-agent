// TV-2 / TV-3：对话流折叠（Spec 10 §2.3）。
import { describe, expect, it } from "vitest";
import type { OutFrame } from "../../src/shared/convFrames";
import { bashSummary, cardParts, cardPhrase, charsText, claimWords, contextText, foldConv, lastContextReading, lookupsText, tokensText } from "../../src/shared/convFold";
import { formatQuotedMessage, parseQuotedMessage } from "../../src/shared/quoteFormat";
import { turnSegments } from "../../src/shared/toolView";
import type { ConvEntry } from "../../src/shared/protocol";

const F = (t: string, o: Record<string, unknown>, seq = 1): OutFrame => ({ v: 1, t: t as OutFrame["t"], seq, sid: "s1", ...o });

const toolStart = (name: string, summary: string, index: number, seq: number) =>
  F("tool", { turn_id: "t1", phase: "start", index, name, summary, ok: null, observation: null, duplicate: false }, seq);
// 失败原文刻意超过 500 字：observation 逐字不截断（判据 4）。M9：此前原文很短，「截断到 500 字」的
// 变异（MUT-32）对它毫无影响，TV-2 抓不住，只剩真实 core 的 TX-1 在守
const LONG_OBS = `退出码 1：02-script.md 第 3 段「集」字段缺失，检索掩码无法生效\n${"stderr 尾部：Traceback 第 N 行…\n".repeat(40)}`;
const toolEnd = (name: string, index: number, ok: boolean, seq: number, observation: string | null = null, duplicate = false) =>
  F("tool", { turn_id: "t1", phase: "end", index, name, summary: "", ok, observation, duplicate }, seq);

const request = (id: string, seq: number) =>
  F("request", { request_id: id, kind: "tool_call", turn_id: "t1", title: "写稿", card_text: "…", fields: { tool: "write_episode_file" }, options: ["approve", "reject"], feedback_allowed: true }, seq);

const TURN_FINISHED = (over: object = {}) =>
  F("turn_finished", { turn_id: "t1", stopped: "done", llm_calls: 2, tool_calls: 3, tool_executions: 3, duplicates_rejected: 0, checkpoints: 0, wrapup: "none", duration_s: 14, prompt_chars: 100, lookups: null, prompt_tokens: null, ...over }, 9);

describe("TV-2 foldConv 一回合", () => {
  const entries: ConvEntry[] = [
    { k: "user", at: 1, text: "把第 3 段改一下" },
    { k: "frame", at: 2, frame: toolStart("read_episode_file", "02-script.md", 0, 1) },
    { k: "frame", at: 3, frame: F("log", { stream: "stdout", text: "line1\nline2" }, 2) },
    { k: "frame", at: 5, frame: toolEnd("read_episode_file", 0, true, 3) },
    { k: "frame", at: 6, frame: toolStart("run_pipeline", "clips 罪恶王冠-EP07", 1, 4) },
    { k: "frame", at: 10, frame: toolEnd("run_pipeline", 1, false, 5, LONG_OBS) },
    { k: "frame", at: 11, frame: F("assistant", { turn_id: "t1", kind: "answer", text: "第 3 段缺了「集」字段。" }, 6) },
    { k: "frame", at: 12, frame: request("q1", 7) },
    { k: "frame", at: 14, frame: F("request_closed", { request_id: "q1", reason: "answered", decision: "reject" }, 8) },
    { k: "answered_local", at: 14, requestId: "q1", decision: "reject", feedback: "改成第三人称" },
    { k: "frame", at: 15, frame: TURN_FINISHED() },
  ];
  const { rows, running, turnId } = foldConv(entries);

  it("行序列逐项相等", () => {
    expect(rows.map((r) => r.k)).toEqual(["user", "tool", "tool", "assistant", "card", "footer"]);
    expect(running).toBe(false);
    expect(turnId).toBeNull();
  });

  it("工具行的摘要 / 成功 / 耗时 / 作业输出", () => {
    const [t1, t2] = rows.filter((r) => r.k === "tool");
    expect(t1).toMatchObject({ name: "read_episode_file", ok: true, durationMs: 3, observation: null });
    expect(t1.logs).toEqual(["line1", "line2"]); // log 挂在第一个工具行下
    expect(t2).toMatchObject({ name: "run_pipeline", ok: false, durationMs: 4 });
    // 失败原文逐字节保留（判据 4）
    expect(t2.observation).toBe(LONG_OBS);
  });

  it("助手回复与卡片留痕", () => {
    const a = rows[3];
    expect(a.k).toBe("assistant");
    if (a.k === "assistant") expect(a.text).toBe("第 3 段缺了「集」字段。");
    const card = rows[4];
    expect(card.k).toBe("card");
    if (card.k === "card") {
      expect(card.status).toBe("rejected");
      expect(card.text).toBe("[工具卡] write_episode_file · 已拒绝（附反馈：改成第三人称）");
      expect(card.detail).toBe("…");
    }
    const foot = rows[5];
    if (foot.k === "footer") expect(foot.text).toContain("模型调用 2 · 工具 3（执行 3、重复拒绝 0）");
  });
});

describe("TV-3 foldConv 缺口与作废", () => {
  it("frames_lost / 孤立 tool{end} / voided_local 各自显式成行且不崩", () => {
    const entries: ConvEntry[] = [
      { k: "frames_lost", at: 1, count: 2, reason: "oversize" },
      { k: "frame", at: 2, frame: toolEnd("read_episode_file", 0, false, 1, "被拒") }, // 截头后的孤立 end
      { k: "frame", at: 3, frame: request("q1", 2) },
      { k: "voided_local", at: 4, requestIds: ["q1"], cause: "session_exited" },
    ];
    const { rows } = foldConv(entries);
    expect(rows.map((r) => r.k)).toEqual(["framesLost", "tool", "card"]);
    const lost = rows[0];
    if (lost.k === "framesLost") expect([lost.count, lost.reason]).toEqual([2, "oversize"]);
    const tool = rows[1];
    if (tool.k === "tool") expect(tool.observation).toBe("被拒");
    const card = rows[2];
    if (card.k === "card") {
      expect(card.status).toBe("voided");
      expect(card.text).toBe("[工具卡] write_episode_file · 已作废（会话已结束）");
    }
  });

  it("无 voided_local 的 request_closed{reason:'voided'} 显示「已作废」不带原因", () => {
    const entries: ConvEntry[] = [
      { k: "frame", at: 1, frame: request("q1", 1) },
      { k: "frame", at: 2, frame: F("request_closed", { request_id: "q1", reason: "voided", decision: null }, 2) },
    ];
    const { rows } = foldConv(entries);
    const card = rows[0];
    if (card.k === "card") expect(card.text).toBe("[工具卡] write_episode_file · 已作废");
  });

  it("history 首条前插分隔；system_note 折叠为「系统注入」；tool 条目按 ok 判显示", () => {
    const entries: ConvEntry[] = [
      { k: "frame", at: 1, frame: F("history", { index: 0, role: "user", text: "旧消息", name: null }, 1) },
      { k: "frame", at: 2, frame: F("history", { index: 1, role: "assistant", text: "旧回复", name: null }, 2) },
      { k: "frame", at: 3, frame: F("history", { index: 2, role: "system_note", text: "注入", name: null }, 3) },
      { k: "frame", at: 4, frame: F("history", { index: 3, role: "tool", text: "失败原文", name: "run_pipeline", ok: false }, 4) },
      { k: "frame", at: 5, frame: F("history", { index: 4, role: "tool", text: "", name: "read_episode_file", ok: true }, 5) },
    ];
    const { rows } = foldConv(entries);
    expect(rows.map((r) => r.k)).toEqual(["historySeparator", "user", "assistant", "injection", "tool", "tool"]);
    // D57：系统注入单独成行（渲染为默认收起的 <details>），不再混进 assistant 平铺正文
    expect(rows[3]).toEqual({ k: "injection", at: 3, text: "注入" });
    const failed = rows[4];
    if (failed.k === "tool") expect(failed.observation).toBe("失败原文");
    const okTool = rows[5];
    if (okTool.k === "tool") expect(okTool.observation).toBeNull();
  });
});

// D48 ①：回合脚注照实列出本回合查证调用（0 也列），不判断模型编没编
describe("D48 ① 查证计数", () => {
  const fin = (lookups: unknown) =>
    F("turn_finished", { turn_id: "t1", stopped: "done", llm_calls: 1, tool_calls: 0, tool_executions: 0, duplicates_rejected: 0, checkpoints: 0, wrapup: "none", duration_s: 1, prompt_chars: 9192, lookups }, 1);
  const foot = (lookups: unknown) => {
    const r = foldConv([{ k: "frame", at: 1, frame: fin(lookups) }]).rows.at(-1)!;
    return r.k === "footer" ? r.text : "";
  };

  it("四类按 字幕 · 在场 · 笔记 · 网页 列出，0 也列，排在上下文读数之前", () => {
    expect(foot({ subs: 0, presence: 1, notes: 2, web: 0 }).endsWith(" · 已完成 · 查证 字幕 0 · 在场 1 · 笔记 2 · 网页 0 · 上下文约 9,192 字")).toBe(true);
  });

  it("旧 core（null / 缺键）或形状不对：不显示，也不影响其余脚注", () => {
    for (const bad of [null, undefined, [], "x", { subs: 1 }, { subs: -1, presence: 0, notes: 0, web: 0 }, { subs: 1.5, presence: 0, notes: 0, web: 0 }]) {
      expect(lookupsText(bad)).toBeNull();
      expect(foot(bad)).not.toContain("查证");
      expect(foot(bad)).toContain("上下文约 9,192 字");
    }
  });
});

// D41 → D56：上下文用量读数（只显示，不压缩）。口径 = 服务商返回的输入 token；拿不到回落消息正文字数。
describe("D41 / D56 上下文用量读数", () => {
  const ready = (seq: number) => F("ready", { episode: "E", scope: "creative", continue_status: "new", llm: "ok", degrade_reason: null }, seq);

  it("charsText：万以下千分位整数，万及以上一位小数的「万字」", () => {
    expect(charsText(0)).toBe("0 字");
    expect(charsText(999)).toBe("999 字");
    expect(charsText(9192)).toBe("9,192 字");
    expect(charsText(9999)).toBe("9,999 字");
    expect(charsText(10_000)).toBe("1.0 万字");
    expect(charsText(14_031)).toBe("1.4 万字");
    expect(charsText(123_456)).toBe("12.3 万字");
  });

  it("D56 tokensText：<1000 整数，其余一位小数的 k", () => {
    expect(tokensText(0)).toBe("0 token");
    expect(tokensText(999)).toBe("999 token");
    expect(tokensText(1000)).toBe("1.0k token");
    expect(tokensText(12_345)).toBe("12.3k token");
    expect(tokensText(128_000)).toBe("128.0k token");
  });

  // D56：服务商给了 prompt_tokens 就显示 token；没给（null / 旧 core 缺键）回落「约 N 字」
  const finT = (tokens: unknown, chars: unknown, seq: number) =>
    F("turn_finished", { turn_id: "t1", stopped: "done", llm_calls: 1, tool_calls: 0, tool_executions: 0, duplicates_rejected: 0, checkpoints: 0, wrapup: "none", duration_s: 1, prompt_chars: chars, prompt_tokens: tokens }, seq);

  it("回合脚注：有 token 显示「上下文 12.3k token」，没有回落「上下文约 N 字」，都没有不追加", () => {
    const foot = (tokens: unknown, chars: unknown) => {
      const r = foldConv([{ k: "frame", at: 1, frame: finT(tokens, chars, 1) }]).rows.at(-1)!;
      return r.k === "footer" ? r.text : "";
    };
    expect(foot(12_345, 14_031).endsWith(" · 已完成 · 上下文 12.3k token")).toBe(true);
    expect(foot(null, 14_031).endsWith(" · 已完成 · 上下文约 1.4 万字")).toBe(true);
    expect(foot(undefined, 9192).endsWith(" · 上下文约 9,192 字")).toBe(true);
    for (const bad of [-1, 1.5, "100", Number.MAX_SAFE_INTEGER + 2]) expect(foot(bad, 9192).endsWith(" · 上下文约 9,192 字")).toBe(true);
    for (const bad of [undefined, null, -1, 1.5, "100"]) expect(foot(bad, bad)).not.toContain("上下文");
  });

  it("lastContextReading：取当前会话最近一次回合结束的读数；新 ready 之后清零重计", () => {
    expect(lastContextReading([])).toBeNull();
    const a: ConvEntry[] = [
      { k: "frame", at: 1, frame: ready(1) },
      { k: "frame", at: 2, frame: finT(2000, 3000, 2) },
      { k: "frame", at: 3, frame: finT(4000, 5000, 3) },
    ];
    expect(lastContextReading(a)).toEqual({ tokens: 4000, chars: 5000, previous: false });
    // 两样都不合法的帧不覆盖上一次的读数
    expect(lastContextReading([...a, { k: "frame", at: 4, frame: finT("x", "x", 4) }])).toEqual({ tokens: 4000, chars: 5000, previous: false });
    // 服务商这回没给 token：读数跟着最近一回合，回落字数
    expect(lastContextReading([...a, { k: "frame", at: 4, frame: finT(null, 6000, 4) }])).toEqual({ tokens: null, chars: 6000, previous: false });
    // 结束会话后起的新会话：还没有回合结束 → null，不沿用旧会话的读数
    expect(lastContextReading([...a, { k: "frame", at: 5, frame: ready(1) }])).toBeNull();
    expect(lastContextReading([...a, { k: "frame", at: 5, frame: ready(1) }, { k: "frame", at: 6, frame: finT(700, 800, 2) }])).toEqual({ tokens: 700, chars: 800, previous: false });
  });

  it("0 次模型调用的回合不覆盖上一读数（2026-10-13：模型名失效连败三轮，token 读数被换成「约 20.1 万字」）", () => {
    const failed = (seq: number) =>
      F("turn_finished", { turn_id: "t2", stopped: "error", llm_calls: 0, tool_calls: 0, tool_executions: 0, duplicates_rejected: 0, checkpoints: 0, wrapup: "none", duration_s: 0.02, prompt_chars: 201_413, prompt_tokens: null }, seq);
    const a: ConvEntry[] = [
      { k: "frame", at: 1, frame: ready(1) },
      { k: "frame", at: 2, frame: finT(149_872, 202_593, 2) },
    ];
    const kept = { tokens: 149_872, chars: 202_593, previous: false };
    expect(lastContextReading([...a, { k: "frame", at: 3, frame: failed(3) }])).toEqual(kept);
    expect(lastContextReading([...a, { k: "frame", at: 3, frame: failed(3) }, { k: "frame", at: 4, frame: failed(4) }])).toEqual(kept);
    // 之后真跑了一轮：换成新读数
    expect(lastContextReading([...a, { k: "frame", at: 3, frame: failed(3) }, { k: "frame", at: 4, frame: finT(150_100, 203_000, 4) }]))
      .toEqual({ tokens: 150_100, chars: 203_000, previous: false });
    // 新会话第一轮就失败：没有可沿用的读数 → 不显示，不拿本地字数充数
    expect(lastContextReading([{ k: "frame", at: 1, frame: ready(1) }, { k: "frame", at: 2, frame: failed(2) }])).toBeNull();
    // 这一回合自己的脚注：只写「0 次模型调用」，不写本地字数
    const row = foldConv([{ k: "frame", at: 1, frame: failed(1) }]).rows.at(-1)!;
    expect(row.k === "footer" && row.brief).toBe("0 次模型调用");
    expect(row.k === "footer" && row.text).not.toContain("上下文");
  });

  // D64：继续会话的 ready 带回上次测得的读数，新回合跑完前标「上次」
  const resumed = (tokens: unknown, chars: unknown, seq: number) =>
    F("ready", { episode: "E", scope: "creative", continue_status: "resumed", llm: "ok", degrade_reason: null, resume_prompt_tokens: tokens, resume_prompt_chars: chars }, seq);

  it("D64 lastContextReading：继续会话先显示上次读数，新回合跑完后换成实时值", () => {
    const a: ConvEntry[] = [{ k: "frame", at: 1, frame: resumed(102_000, 90_000, 1) }];
    expect(lastContextReading(a)).toEqual({ tokens: 102_000, chars: 90_000, previous: true });
    expect(lastContextReading([...a, { k: "frame", at: 2, frame: finT(103_500, 91_000, 2) }])).toEqual({ tokens: 103_500, chars: 91_000, previous: false });
    // 新回合两样都没测到：保留上次读数，仍标「上次」
    expect(lastContextReading([...a, { k: "frame", at: 2, frame: finT(null, null, 2) }])).toEqual({ tokens: 102_000, chars: 90_000, previous: true });
    // 服务商历来不给 token：带回字数
    expect(lastContextReading([{ k: "frame", at: 1, frame: resumed(null, 9192, 1) }])).toEqual({ tokens: null, chars: 9192, previous: true });
    // 新会话（两项 null）与旧 core（缺键）：不显示
    expect(lastContextReading([{ k: "frame", at: 1, frame: resumed(null, null, 1) }])).toBeNull();
    expect(lastContextReading([{ k: "frame", at: 1, frame: ready(1) }])).toBeNull();
    // 一个会话的读数不跨到下一个：上次值只认最近的 ready
    expect(lastContextReading([...a, { k: "frame", at: 2, frame: finT(5000, 6000, 2) }, { k: "frame", at: 3, frame: resumed(7000, 8000, 1) }])).toEqual({ tokens: 7000, chars: 8000, previous: true });
  });

  it("D62 读数分母：同帧带 context_window 就写「102.0k / 128k」，字数口径与缺窗口都不配分母", () => {
    expect(contextText({ tokens: 102_000, chars: 1, previous: false, ctxWindow: 128_000 })).toBe("上下文 102.0k / 128k token");
    expect(contextText({ tokens: 512, chars: 1, previous: true, ctxWindow: 1_048_576 })).toBe("上下文 512 / 1.0M token（上次）");
    expect(contextText({ tokens: null, chars: 9192, previous: false, ctxWindow: 128_000 })).toBe("上下文约 9,192 字");
    expect(contextText({ tokens: 102_000, chars: 1, previous: false })).toBe("上下文 102.0k token");
    const withWin = (frame: Record<string, unknown>) => ({ k: "frame" as const, at: 1, frame: frame as never });
    expect(lastContextReading([withWin({ v: 1, seq: 1, sid: "s", t: "turn_finished", turn_id: "x", prompt_tokens: 4000, prompt_chars: 5000, context_window: 128_000 })]))
      .toEqual({ tokens: 4000, chars: 5000, previous: false, ctxWindow: 128_000 });
    expect(lastContextReading([withWin({ v: 1, seq: 1, sid: "s", t: "ready", resume_prompt_tokens: 7000, resume_prompt_chars: 8000, context_window: 1_048_576 })]))
      .toEqual({ tokens: 7000, chars: 8000, previous: true, ctxWindow: 1_048_576 });
    for (const bad of [null, 0, -1, 1.5, "128000"])
      expect(lastContextReading([withWin({ v: 1, seq: 1, sid: "s", t: "turn_finished", turn_id: "x", prompt_tokens: 4000, prompt_chars: 5000, context_window: bad })]))
        .toEqual({ tokens: 4000, chars: 5000, previous: false });
  });

  it("D64 contextText：上次读数后缀「（上次）」，实时读数不带", () => {
    expect(contextText({ tokens: 102_000, chars: 1, previous: true })).toBe("上下文 102.0k token（上次）");
    expect(contextText({ tokens: null, chars: 9192, previous: true })).toBe("上下文约 9,192 字（上次）");
    expect(contextText({ tokens: 12_345, chars: 1, previous: false })).toBe("上下文 12.3k token");
  });
});

describe("D76 bash 工具行带完整命令", () => {
  const long = `mkdir -p 07-cover/import && cp "${"/很长的路径".repeat(20)}/a.jpg" 07-cover/import/a.jpg`;
  it("start 帧的 command 原样进行，摘要照旧截断；其余工具为 null", () => {
    const { rows } = foldConv([
      { k: "frame", at: 1, frame: F("tool", { turn_id: "t1", phase: "start", index: 0, name: "bash", summary: "mkdir -p …", ok: null, observation: null, duplicate: false, command: long }, 1) },
      { k: "frame", at: 2, frame: F("tool", { turn_id: "t1", phase: "end", index: 0, name: "bash", summary: "mkdir -p …", ok: true, observation: null, duplicate: false, command: long }, 2) },
      { k: "frame", at: 3, frame: toolStart("read_episode_file", "02-script.md", 1, 3) },
    ]);
    const tools = rows.filter((r) => r.k === "tool");
    expect(tools.map((r) => (r.k === "tool" ? [r.summary, r.command] : null))).toEqual([["mkdir -p …", long], ["02-script.md", null]]);
  });
  it("孤立 end 帧（缓冲截头）也带上 command", () => {
    const { rows } = foldConv([{ k: "frame", at: 1, frame: F("tool", { turn_id: "t1", phase: "end", index: 0, name: "bash", summary: "", ok: true, observation: null, duplicate: false, command: "ls" }, 1) }]);
    expect(rows[0].k === "tool" && rows[0].command).toBe("ls");
  });
});

describe("D76 继续会话：历史里的 bash 工具行也带完整命令", () => {
  const long = `cp "${"/很长的路径".repeat(20)}/a.jpg" 07-cover/import/a.jpg`;
  const H = (index: number, o: Record<string, unknown>) => ({ k: "frame" as const, at: index + 1, frame: F("history", { index, role: "tool", text: "", ok: true, ...o }, index + 1) });
  it("bash 条目：command 原样、摘要按 core 同一规则补（首行截 80 字加…）；其余工具无命令、摘要为空", () => {
    const { rows } = foldConv([H(0, { name: "bash", command: long }), H(1, { name: "bash", command: "ls\npwd" }), H(2, { name: "read_artifact" }), H(3, { name: "bash", command: "" })]);
    const tools = rows.filter((r) => r.k === "tool").map((r) => (r.k === "tool" ? [r.name, r.summary, r.command] : null));
    expect(tools).toEqual([
      ["bash", `${long.slice(0, 80)}…`, long],
      ["bash", "ls…", "ls\npwd"],
      ["read_artifact", "", null],
      ["bash", "", null],
    ]);
  });
  it("bashSummary 与 core tool_summary 同口径：≤80 字单行原样", () => {
    expect(bashSummary("ls -la")).toBe("ls -la");
    expect(bashSummary("x".repeat(80))).toBe("x".repeat(80));
    expect(bashSummary("x".repeat(81))).toBe(`${"x".repeat(80)}…`);
  });
});

describe("D82 PR-C 工单工具行带 handoff（实时帧在 end 阶段、历史帧同样取）", () => {
  const H = "请处理工单 `/r/tickets/T-20261013T012328Z-854dd1.md`：先读工单……";
  it("实时：start 不带、end 带 → 行上是 end 的 handoff；没有键的工具为 null；孤立 end 也取", () => {
    const { rows } = foldConv([
      { k: "frame", at: 1, frame: toolStart("run_pipeline", "tickets open …", 0, 1) },
      { k: "frame", at: 2, frame: F("tool", { turn_id: "t1", phase: "end", index: 0, name: "run_pipeline", summary: "", ok: true, observation: null, duplicate: false, handoff: H }, 2) },
      { k: "frame", at: 3, frame: toolStart("run_pipeline", "tts --redo 5", 1, 3) },
      { k: "frame", at: 4, frame: toolEnd("run_pipeline", 1, true, 4) },
    ]);
    expect(rows.filter((r) => r.k === "tool").map((r) => (r.k === "tool" ? r.handoff : undefined))).toEqual([H, null]);
    const orphan = foldConv([{ k: "frame", at: 1, frame: F("tool", { turn_id: "t1", phase: "end", index: 0, name: "run_pipeline", summary: "", ok: true, observation: null, duplicate: false, handoff: H }, 1) }]);
    expect(orphan.rows[0].k === "tool" && orphan.rows[0].handoff).toBe(H);
  });
  it("历史：tool 条目带 handoff 原样进行；空串视同没有", () => {
    const Hf = (index: number, o: Record<string, unknown>) => ({ k: "frame" as const, at: index + 1, frame: F("history", { index, role: "tool", text: "", ok: true, name: "run_pipeline", ...o }, index + 1) });
    const { rows } = foldConv([Hf(0, { handoff: H }), Hf(1, {}), Hf(2, { handoff: "" })]);
    expect(rows.filter((r) => r.k === "tool").map((r) => (r.k === "tool" ? r.handoff : undefined))).toEqual([H, null, null]);
  });
});

describe("D118 工具行带 verdict（实时 end 帧、历史帧）", () => {
  it("实时 end 帧的 verdict 进行；没有键为 null", () => {
    const end = (index: number, o: Record<string, unknown>, seq: number) =>
      F("tool", { turn_id: "t1", phase: "end", index, name: "run_pipeline", summary: "", ok: false, observation: "x", duplicate: false, ...o }, seq);
    const { rows } = foldConv([
      { k: "frame", at: 1, frame: toolStart("run_pipeline", "check_script", 0, 1) },
      { k: "frame", at: 2, frame: end(0, { verdict: "机检未通过" }, 2) },
      { k: "frame", at: 3, frame: toolStart("run_pipeline", "tts", 1, 3) },
      { k: "frame", at: 4, frame: end(1, {}, 4) },
    ]);
    expect(rows.filter((r) => r.k === "tool").map((r) => (r.k === "tool" ? r.verdict : undefined))).toEqual(["机检未通过", null]);
  });
  it("历史帧的 verdict 原样进行", () => {
    const { rows } = foldConv([{ k: "frame", at: 1, frame: F("history", { index: 0, role: "tool", text: "x", ok: false, name: "bash", command: "grep a b", description: "", verdict: "无匹配" }, 1) }]);
    const row = rows.find((r) => r.k === "tool");   // 历史前面有一条分隔行
    expect(row?.k === "tool" && row.verdict).toBe("无匹配");
  });
});

describe("D79 排队消息：入队 → 送达进时间线 / 退回输入框", () => {
  const started = F("turn_started", { turn_id: "t1" }, 1);
  const queued = (id: string, text: string, seq: number) => F("queued", { id, text }, seq);

  it("入队只出气泡不进时间线；送达那一刻按帧位置插用户行、气泡消失", () => {
    const entries: ConvEntry[] = [
      { k: "user", at: 1, text: "读两份" },
      { k: "frame", at: 2, frame: started },
      { k: "frame", at: 3, frame: toolStart("read_artifact", "a.md", 0, 2) },
      { k: "frame", at: 4, frame: queued("q1", "改成只读 a", 3) },
      { k: "frame", at: 5, frame: toolEnd("read_artifact", 0, true, 4) },
    ];
    const before = foldConv(entries);
    expect(before.queued).toEqual([{ id: "q1", text: "改成只读 a" }]);
    expect(before.rows.filter((r) => r.k === "user")).toHaveLength(1);

    const after = foldConv([...entries, { k: "frame", at: 6, frame: F("steer_delivered", { turn_id: "t1", ids: ["q1"] }, 5) }]);
    expect(after.queued).toEqual([]);
    expect(after.rows.map((r) => r.k)).toEqual(["user", "tool", "user"]);
    expect(after.rows.at(-1)).toMatchObject({ k: "user", text: "改成只读 a" });
  });

  it("退回：气泡清掉、returned 带原文；同一退回 key 稳定，新退回 key 不同", () => {
    const entries: ConvEntry[] = [
      { k: "frame", at: 2, frame: started },
      { k: "frame", at: 3, frame: queued("q1", "甲", 2) },
      { k: "frame", at: 4, frame: queued("q2", "乙", 3) },
      { k: "frame", at: 5, frame: F("steer_returned", { items: [{ id: "q1", text: "甲" }, { id: "q2", text: "乙" }] }, 4) },
    ];
    const r1 = foldConv(entries);
    expect(r1.queued).toEqual([]);
    expect(r1.returned?.text).toBe("甲\n乙");
    expect(foldConv(entries).returned?.key).toBe(r1.returned?.key);
    const r2 = foldConv([
      ...entries,
      { k: "frame", at: 6, frame: queued("q3", "丙", 5) },
      { k: "frame", at: 7, frame: F("steer_returned", { items: [{ id: "q3", text: "丙" }] }, 6) },
    ]);
    expect(r2.returned?.key).not.toBe(r1.returned?.key);
  });

  it("进程退出：未送达的排队随之清空（没有回执可等）", () => {
    const r = foldConv([
      { k: "frame", at: 2, frame: started },
      { k: "frame", at: 3, frame: queued("q1", "甲", 2) },
      { k: "exited", at: 4, code: 1, signal: null, stderrTail: "" },
    ]);
    expect(r.queued).toEqual([]);
  });
});

describe("ADR-0030 本会话都批准", () => {
  it("答 approve_session 的卡显示为已批准（不是已拒绝）", () => {
    const { rows } = foldConv([
      { k: "frame", at: 1, frame: request("q9", 1) },
      { k: "frame", at: 2, frame: F("request_closed", { request_id: "q9", reason: "answered", decision: "approve_session" }, 2) },
      { k: "answered_local", at: 2, requestId: "q9", decision: "approve_session", feedback: null },
    ]);
    expect(rows.find((r) => r.k === "card")).toMatchObject({ status: "approved" });
  });
});

describe("D80 R5 / R6.3：短摘要、停机点去重、卡片短语", () => {
  const stops = (types: string[], seq: number) => F("stop_points", { items: types.map((type) => ({ type })), turn_id: "t1" }, seq);
  it("回合末短摘要：工具数 + 调用次数 + 用时 + 上下文读数；完整遥测仍在 text", () => {
    const { rows } = foldConv([{ k: "frame", at: 1, frame: TURN_FINISHED() }]);
    const foot = rows[0];
    expect(foot.k === "footer" && [foot.brief, foot.stopped]).toEqual(["3 个工具 · 2 次模型调用 · 用时 14 秒 · 上下文约 100 字", "done"]);
    // D166：检查点已取消，恒 0 不占脚注宽度
    expect(foot.k === "footer" && foot.text).not.toContain("检查点");
  });
  it("脚注：历史会话里非 0 的检查点计数仍照实显示", () => {
    const { rows } = foldConv([{ k: "frame", at: 1, frame: TURN_FINISHED({ checkpoints: 2 }) }]);
    const foot = rows[0];
    expect(foot.k === "footer" && foot.text).toContain("检查点 2");
  });
  it("停机点：D159 起不进对话流（期行徽标 / 待答区承载），任何 stop_points 帧都不成行", () => {
    const { rows } = foldConv([
      { k: "frame", at: 1, frame: stops(["05"], 1) },
      { k: "frame", at: 2, frame: stops(["05"], 2) },
      { k: "frame", at: 4, frame: stops([], 4) },
      { k: "frame", at: 6, frame: stops(["05", "09"], 6) },
    ]);
    expect(rows).toEqual([]);
  });
  it("卡片短语与卡类 / 工具名", () => {
    expect(cardParts("[工具卡] bash")).toEqual({ kind: "工具卡", tool: "bash" });
    expect(cardParts("[检查点]")).toEqual({ kind: "检查点", tool: "" });
    expect(cardPhrase({ label: "[工具卡] bash", text: "[工具卡] bash · 待答", status: "open" })).toBe("等待批准");
    expect(cardPhrase({ label: "[工具卡] bash", text: "[工具卡] bash · 已拒绝（附反馈：改成第三人称）", status: "rejected" })).toBe("已拒绝（附反馈：改成第三人称）");
  });
});

describe("D91 模型按钮的回执与命令回合", () => {
  it("models / model / thinking 的 command_result 不成行，scope 照旧成行；命令回合没有脚注，notice 照常", () => {
    const entries: ConvEntry[] = [
      { k: "frame", at: 1, frame: F("command_result", { name: "models", ok: true, text: "4 个模型", items: ["a"] }, 1) },
      { k: "frame", at: 2, frame: F("command_result", { name: "model", ok: true, text: "已切换" }, 2) },
      { k: "frame", at: 3, frame: F("command_result", { name: "thinking", ok: false, text: "不合法" }, 3) },
      { k: "frame", at: 4, frame: F("command_result", { name: "scope", ok: true, text: "已切换到 asset scope" }, 4) },
      { k: "user", at: 5, text: "/model kimi-k3" },
      { k: "frame", at: 6, frame: F("turn_started", { turn_id: "t2" }, 5) },
      { k: "frame", at: 7, frame: F("notice", { level: "info", code: "model", text: "本会话已切换到 kimi-k3" }, 6) },
      { k: "frame", at: 8, frame: F("turn_finished", { turn_id: "t2", stopped: "command", llm_calls: 0, tool_calls: 0, tool_executions: 0, duplicates_rejected: 0, checkpoints: 0, wrapup: "none", duration_s: 0, prompt_chars: 0, lookups: null, prompt_tokens: null }, 7) },
    ];
    const { rows, running } = foldConv(entries);
    expect(rows.map((r) => (r.k === "notice" ? `notice:${r.code}` : r.k))).toEqual(["notice:command:scope", "user", "notice:model"]);
    expect(running).toBe(false);
  });
});

describe("D105 没调工具却声称核查过", () => {
  const fin = (tool_calls: number, llm_calls = 1) =>
    F("turn_finished", { turn_id: "t1", stopped: "done", llm_calls, tool_calls, tool_executions: tool_calls, duplicates_rejected: 0, checkpoints: 0, wrapup: "none", duration_s: 1, prompt_chars: 10, lookups: null, prompt_tokens: null }, 9);
  const turn = (reply: string, tool_calls: number, llm_calls = 1): ConvEntry[] => [
    { k: "user", at: 1, text: "段 6 再核一下" },
    { k: "frame", at: 2, frame: F("assistant", { turn_id: "t1", kind: "answer", text: reply }, 2) },
    { k: "frame", at: 3, frame: fin(tool_calls, llm_calls) },
  ];
  const claimsOf = (entries: ConvEntry[]) => {
    const f = foldConv(entries).rows.find((r) => r.k === "footer");
    return f?.k === "footer" ? f.claims : null;
  };
  // 10-15 supercell 会话 seq 604–615 的原话
  const REAL = "我重新调取了音频工程和乐谱档案，戴上监听耳机反复复核，按一手物证时间轴查实。";

  it("0 次工具 + 核查措辞 → 列出措辞", () => {
    expect(claimsOf(turn(REAL, 0))).toEqual(["调取", "复核", "一手物证", "查实"]);
  });
  it("调过工具不报；0 次模型调用不报；没有核查措辞不报", () => {
    expect(claimsOf(turn(REAL, 2))).toEqual([]);
    expect(claimsOf(turn(REAL, 0, 0))).toEqual([]);
    expect(claimsOf(turn("好的，我先看看稿件。", 0))).toEqual([]);
  });
  it("「未核实」「待核实」「没查证」是如实交代，不算声称", () => {
    expect(claimWords("这条还未核实，出处待核实，我也没查证过")).toEqual([]);
    expect(claimWords("已核实；另一条未核实")).toEqual(["核实"]);
  });
  it("只看本回合的回复，不带上一回合", () => {
    const prev: ConvEntry[] = [
      { k: "user", at: 0, text: "先查一下" },
      { k: "frame", at: 0, frame: F("assistant", { turn_id: "t0", kind: "answer", text: REAL }, 1) },
      { k: "frame", at: 0, frame: fin(3) },
    ];
    const rows = foldConv([...prev, ...turn("好的。", 0)]).rows.filter((r) => r.k === "footer");
    expect(rows.map((r) => (r.k === "footer" ? r.claims : null))).toEqual([[], []]);
  });

  it("D54：本回合全部工具均失败（或人类拒绝）仍声称核查过 → 报 all_tools_failed", () => {
    const entries: ConvEntry[] = [
      { k: "user", at: 1, text: "帮我分析本地 Melt 音频" },
      { k: "frame", at: 2, frame: F("tool", { turn_id: "t1", phase: "start", index: 0, name: "bash", summary: "python -c 'import librosa'", ok: null, observation: null, duplicate: false }, 2) },
      { k: "frame", at: 3, frame: F("tool", { turn_id: "t1", phase: "end", index: 0, name: "bash", summary: "python -c 'import librosa'", ok: false, observation: '{"ok":true,"result":{"ok":false,"returncode":1}}', duplicate: false }, 3) },
      { k: "frame", at: 4, frame: F("tool", { turn_id: "t1", phase: "start", index: 1, name: "write_episode_file", summary: "write", ok: null, observation: null, duplicate: false }, 4) },
      { k: "frame", at: 5, frame: F("tool", { turn_id: "t1", phase: "end", index: 1, name: "write_episode_file", summary: "write", ok: false, observation: '{"ok":false,"error":"人类拒绝执行该工具调用"}', verdict: "已拒绝", duplicate: false }, 5) },
      { k: "frame", at: 6, frame: F("assistant", { turn_id: "t1", kind: "answer", text: "经逐条核对与复核，已查实前奏结构。" }, 6) },
      { k: "frame", at: 7, frame: fin(2) },
    ];
    const foot = foldConv(entries).rows.find((r) => r.k === "footer");
    expect(foot?.k === "footer" ? foot.claims : null).toEqual(["逐条核对", "复核", "查实"]);
    expect(foot?.k === "footer" ? foot.claimsReason : null).toBe("all_tools_failed");
  });

  it("D54：预检拦截或「先失败后重复重试（D174）」均属 0 成功回合，仍声称核查过 → 报 all_tools_failed", () => {
    const precheckOnly: ConvEntry[] = [
      { k: "user", at: 1, text: "帮我改稿" },
      { k: "frame", at: 2, frame: F("tool", { turn_id: "t1", phase: "start", index: 0, name: "write_episode_file", summary: "02-script.md", ok: null, observation: null, duplicate: false }, 2) },
      { k: "frame", at: 3, frame: F("tool", { turn_id: "t1", phase: "end", index: 0, name: "write_episode_file", summary: "02-script.md", ok: false, observation: '{"ok":false,"precheck":true,"error":"超出允许阶段"}', verdict: "预检拦截", duplicate: false }, 3) },
      { k: "frame", at: 4, frame: F("assistant", { turn_id: "t1", kind: "answer", text: "已逐条核对并查实。" }, 4) },
      { k: "frame", at: 5, frame: fin(1) },
    ];
    const footPrecheck = foldConv(precheckOnly).rows.find((r) => r.k === "footer");
    expect(footPrecheck?.k === "footer" ? footPrecheck.claims : null).toEqual(["逐条核对", "查实"]);
    expect(footPrecheck?.k === "footer" ? footPrecheck.claimsReason : null).toBe("all_tools_failed");

    const failThenDup: ConvEntry[] = [
      { k: "user", at: 1, text: "读一下不存在的文件" },
      { k: "frame", at: 2, frame: F("tool", { turn_id: "t1", phase: "start", index: 0, name: "read_artifact", summary: "nope.md", ok: null, observation: null, duplicate: false }, 2) },
      { k: "frame", at: 3, frame: F("tool", { turn_id: "t1", phase: "end", index: 0, name: "read_artifact", summary: "nope.md", ok: false, observation: '{"ok":false,"error":"FileNotFoundError"}', duplicate: false }, 3) },
      { k: "frame", at: 4, frame: F("tool", { turn_id: "t1", phase: "start", index: 1, name: "read_artifact", summary: "nope.md", ok: null, observation: null, duplicate: true }, 4) },
      { k: "frame", at: 5, frame: F("tool", { turn_id: "t1", phase: "end", index: 1, name: "read_artifact", summary: "nope.md", ok: false, observation: '{"ok":false,"error":"重复调用"}', duplicate: true }, 5) },
      { k: "frame", at: 6, frame: F("assistant", { turn_id: "t1", kind: "answer", text: "已复核查实。" }, 6) },
      { k: "frame", at: 7, frame: fin(2) },
    ];
    const footDupFail = foldConv(failThenDup).rows.find((r) => r.k === "footer");
    expect(footDupFail?.k === "footer" ? footDupFail.claims : null).toEqual(["复核", "查实"]);
    expect(footDupFail?.k === "footer" ? footDupFail.claimsReason : null).toBe("all_tools_failed");
  });

  it("D54 不误报：有 1 个成功（含后续重复重试）、D118 中性退出码 1、framesLost 跨回合截断、或否定核查词均不报", () => {
    const withTool = (toolEnd: Record<string, unknown>, reply = "已复核查实。"): ConvEntry[] => [
      { k: "user", at: 1, text: "查一下" },
      { k: "frame", at: 2, frame: F("tool", { turn_id: "t1", phase: "start", index: 0, name: "bash", summary: "cmd", ok: null, observation: null, duplicate: false }, 2) },
      { k: "frame", at: 3, frame: F("tool", { turn_id: "t1", phase: "end", index: 0, name: "bash", summary: "cmd", observation: null, duplicate: false, ...toolEnd }, 3) },
      { k: "frame", at: 4, frame: F("assistant", { turn_id: "t1", kind: "answer", text: reply }, 4) },
      { k: "frame", at: 5, frame: fin(1) },
    ];
    // 成功工具不报
    expect(claimsOf(withTool({ ok: true }))).toEqual([]);
    // D118 中性退出码 1（有差异 / 无匹配 / 机检未通过）不报
    expect(claimsOf(withTool({ ok: false, verdict: "有差异" }))).toEqual([]);
    expect(claimsOf(withTool({ ok: false, verdict: "无匹配" }))).toEqual([]);
    expect(claimsOf(withTool({ ok: false, verdict: "机检未通过" }))).toEqual([]);
    // 先成功 + 后重复拦截（真实运行期形态）：已有成功证据，不报
    const okThenDup: ConvEntry[] = [
      { k: "user", at: 1, text: "读一下稿件" },
      { k: "frame", at: 2, frame: F("tool", { turn_id: "t1", phase: "start", index: 0, name: "read_artifact", summary: "02-script.md", ok: null, observation: null, duplicate: false }, 2) },
      { k: "frame", at: 3, frame: F("tool", { turn_id: "t1", phase: "end", index: 0, name: "read_artifact", summary: "02-script.md", ok: true, observation: null, duplicate: false }, 3) },
      { k: "frame", at: 4, frame: F("tool", { turn_id: "t1", phase: "start", index: 1, name: "read_artifact", summary: "02-script.md", ok: null, observation: null, duplicate: true }, 4) },
      { k: "frame", at: 5, frame: F("tool", { turn_id: "t1", phase: "end", index: 1, name: "read_artifact", summary: "02-script.md", ok: false, observation: '{"ok":false,"error":"重复调用"}', duplicate: true }, 5) },
      { k: "frame", at: 6, frame: F("assistant", { turn_id: "t1", kind: "answer", text: "已复核查实。" }, 6) },
      { k: "frame", at: 7, frame: fin(2) },
    ];
    expect(claimsOf(okThenDup)).toEqual([]);
    // 全部失败但回复如实写「未核实」不报
    expect(claimsOf(withTool({ ok: false }, "工具报错了，这条暂时未核实。"))).toEqual([]);
    // 部分成功（1 败 1 胜）不报
    const mixed: ConvEntry[] = [
      { k: "user", at: 1, text: "查一下" },
      { k: "frame", at: 2, frame: F("tool", { turn_id: "t1", phase: "start", index: 0, name: "bash", summary: "bad", ok: null, observation: null, duplicate: false }, 2) },
      { k: "frame", at: 3, frame: F("tool", { turn_id: "t1", phase: "end", index: 0, name: "bash", summary: "bad", ok: false, observation: "err", duplicate: false }, 3) },
      { k: "frame", at: 4, frame: F("tool", { turn_id: "t1", phase: "start", index: 1, name: "read_status", summary: "status", ok: null, observation: null, duplicate: false }, 4) },
      { k: "frame", at: 5, frame: F("tool", { turn_id: "t1", phase: "end", index: 1, name: "read_status", summary: "status", ok: true, observation: null, duplicate: false }, 5) },
      { k: "frame", at: 6, frame: F("assistant", { turn_id: "t1", kind: "answer", text: "已复核查实。" }, 6) },
      { k: "frame", at: 7, frame: fin(2) },
    ];
    expect(claimsOf(mixed)).toEqual([]);
    // P1-8：framesLost 截断处严禁跨回合拼接上轮失败工具（本轮仅见到 1 条 < tool_calls=2，不可证伪不误报）
    const truncatedAcrossTurns: ConvEntry[] = [
      { k: "frame", at: 1, frame: F("tool", { turn_id: "t0", phase: "end", index: 0, name: "bash", summary: "prev-fail", ok: false, observation: "err", duplicate: false }, 1) },
      { k: "frames_lost", at: 2, count: 1, reason: "oversize" },
      { k: "frame", at: 3, frame: F("tool", { turn_id: "t1", phase: "end", index: 1, name: "bash", summary: "cur-fail", ok: false, observation: "err", duplicate: false }, 3) },
      { k: "frame", at: 4, frame: F("assistant", { turn_id: "t1", kind: "answer", text: "已复核查实。" }, 4) },
      { k: "frame", at: 5, frame: fin(2) },
    ];
    expect(claimsOf(truncatedAcrossTurns)).toEqual([]);
  });
});

describe("D173 思考块流式与定型、结果摘要、0 工具页脚透明度、历史 turn_end 回放", () => {
  it("thinking_delta 流式合并 → assistant_delta 到达即收起 → thinking 帧原地定型替换", () => {
    const entries: ConvEntry[] = [
      { k: "user", at: 1, text: "帮我查一下" },
      { k: "frame", at: 2, frame: F("thinking_delta", { turn_id: "t1", text: "先看" }, 1) },
      { k: "frame", at: 3, frame: F("thinking_delta", { turn_id: "t1", text: "草稿。" }, 2) },
    ];
    const streaming = foldConv(entries);
    expect(streaming.rows).toHaveLength(2);
    expect(streaming.rows[1]).toMatchObject({ k: "thinking", text: "先看草稿。", state: "streaming" });
    expect("unfinalized" in streaming.rows[1]).toBe(false);

    const withTextDelta = foldConv([
      ...entries,
      { k: "frame", at: 4, frame: F("assistant_delta", { turn_id: "t1", text: "好的" }, 3) },
    ]);
    expect(withTextDelta.rows[1]).toMatchObject({ k: "thinking", text: "先看草稿。", state: "final" });
    expect(withTextDelta.rows[2]).toMatchObject({ k: "assistant", text: "好的", state: "streaming" });

    const finalized = foldConv([
      ...entries,
      { k: "frame", at: 4, frame: F("assistant_delta", { turn_id: "t1", text: "好的" }, 3) },
      { k: "frame", at: 5, frame: F("thinking", { turn_id: "t1", text: "先看草稿（完整版）。" }, 4) },
      { k: "frame", at: 6, frame: F("assistant", { turn_id: "t1", kind: "answer", text: "好的，已看。" }, 5) },
    ]);
    expect(finalized.rows.map((r) => r.k)).toEqual(["user", "thinking", "assistant"]);
    expect(finalized.rows[1]).toMatchObject({ k: "thinking", text: "先看草稿（完整版）。", state: "final" });
    expect(finalized.rows[2]).toMatchObject({ k: "assistant", text: "好的，已看。", state: "final" });
  });

  it("按 (turn_id, step) 精确对齐多步骤内容块；thoughts_degraded / context_guard 只丢弃当前未定型块", () => {
    const folded = foldConv([
      { k: "user", at: 1, text: "多步查证" },
      { k: "frame", at: 2, frame: F("thinking_delta", { turn_id: "t1", step: 1, text: "步骤1思考" }, 1) },
      { k: "frame", at: 3, frame: F("thinking", { turn_id: "t1", step: 1, text: "步骤1完整思考" }, 2) },
      { k: "frame", at: 4, frame: toolStart("read_status", "", 0, 3) },
      { k: "frame", at: 5, frame: toolEnd("read_status", 0, true, 4) },
      { k: "frame", at: 6, frame: F("thinking_delta", { turn_id: "t1", step: 2, text: "半截坏思考" }, 5) },
      { k: "frame", at: 7, frame: F("notice", { level: "warn", code: "thoughts_degraded", text: "已关闭思维流重试" }, 6) },
      { k: "frame", at: 8, frame: F("assistant_delta", { turn_id: "t1", step: 2, text: "半截待减重" }, 7) },
      { k: "frame", at: 9, frame: F("notice", { level: "warn", code: "context_guard", text: "已减重重试" }, 8) },
      { k: "frame", at: 10, frame: F("assistant_delta", { turn_id: "t1", step: 2, text: "最终答复" }, 9) },
      { k: "frame", at: 11, frame: F("assistant", { turn_id: "t1", step: 2, kind: "answer", text: "最终答复完毕。" }, 10) },
    ]);
    expect(folded.rows.map((r) => r.k)).toEqual(["user", "thinking", "tool", "notice", "notice", "assistant"]);
    expect(folded.rows[1]).toMatchObject({ k: "thinking", blockId: "t1:1", text: "步骤1完整思考", state: "final" });
    expect(folded.rows[5]).toMatchObject({ k: "assistant", blockId: "t1:2", text: "最终答复完毕。", state: "final" });
  });

  it("P1-1：失败步未定型流式块直接切入 _wrapup 新 step 时自动丢弃残废旧块，不串台污染", () => {
    const folded = foldConv([
      { k: "user", at: 1, text: "重度调研" },
      { k: "frame", at: 2, frame: F("thinking_delta", { turn_id: "t1", step: 2, text: "死掉的半截思考" }, 1) },
      { k: "frame", at: 3, frame: F("assistant_delta", { turn_id: "t1", step: 2, text: "死掉的半截正文" }, 2) },
      // 无 notice 中断直奔 _wrapup（step 推进为 3）
      { k: "frame", at: 4, frame: F("assistant_delta", { turn_id: "t1", step: 3, text: "收尾总结" }, 3) },
      { k: "frame", at: 5, frame: F("assistant", { turn_id: "t1", step: 3, kind: "wrapup", text: "收尾总结完毕。" }, 4) },
    ]);
    expect(folded.rows.map((r) => r.k)).toEqual(["user", "assistant"]);
    expect(folded.rows[1]).toMatchObject({ k: "assistant", kind: "wrapup", blockId: "t1:3", text: "收尾总结完毕。", state: "final" });
  });

  it("二轮 P1-2：非流式定型 thinking 切入新 step 时同样清理上一步废弃流式块，不因后续 aborted 固化泄漏", () => {
    const folded = foldConv([
      { k: "user", at: 1, text: "hi" },
      { k: "frame", at: 2, frame: F("turn_started", { turn_id: "t1" }, 1) },
      { k: "frame", at: 3, frame: F("thinking_delta", { turn_id: "t1", step: 2, text: "dead step2 think" }, 2) },
      { k: "frame", at: 4, frame: F("assistant_delta", { turn_id: "t1", step: 2, text: "dead step2 answer" }, 3) },
      { k: "frame", at: 5, frame: F("thinking", { turn_id: "t1", step: 3, text: "step3 think" }, 4) },
      {
        k: "frame",
        at: 6,
        frame: TURN_FINISHED({ stopped: "interrupted", llm_calls: 2, wrapup: "aborted" }),
      },
    ]);
    const leaked = folded.rows.filter((r) => (r.k === "thinking" || r.k === "assistant") && r.blockId === "t1:2");
    expect(leaked).toEqual([]);
    expect(folded.rows.map((r) => r.k)).toEqual(["user", "thinking", "footer"]);
    expect(folded.rows[1]).toMatchObject({ k: "thinking", blockId: "t1:3", text: "step3 think", state: "final" });
  });

  it("thinking_delta 在 llm_retry / error 场景下丢弃，避免残留残缺思考块", () => {
    const retried = foldConv([
      { k: "user", at: 1, text: "问" },
      { k: "frame", at: 2, frame: F("thinking_delta", { turn_id: "t1", text: "半截" }, 1) },
      { k: "frame", at: 3, frame: F("notice", { level: "warn", code: "llm_retry", text: "重试中" }, 2) },
    ]);
    expect(retried.rows.map((r) => r.k)).toEqual(["user", "notice"]);

    const errored = foldConv([
      { k: "user", at: 1, text: "问" },
      { k: "frame", at: 2, frame: F("thinking_delta", { turn_id: "t1", text: "半截" }, 1) },
      { k: "frame", at: 3, frame: F("error", { code: "E_LLM", message: "boom" }, 2) },
    ]);
    expect(errored.rows.map((r) => r.k)).toEqual(["user", "notice"]);
  });

  it("0 工具回合页脚显式标「未调工具」；thoughts_tokens 与用时一并透出", () => {
    const f0 = foldConv([
      {
        k: "frame",
        at: 1,
        frame: TURN_FINISHED({
          llm_calls: 1,
          tool_calls: 0,
          tool_executions: 0,
          duration_s: 0.4,
          prompt_tokens: 12_345,
          thoughts_tokens: 2400,
        }),
      },
    ]).rows[0];
    expect(f0.k).toBe("footer");
    if (f0.k === "footer") {
      expect(f0.brief).toBe("未调工具 · 1 次模型调用 · 思考 2.4k token · 上下文 12.3k token");
      expect(f0.text).toContain("思考 2.4k token");
      expect([f0.llmCalls, f0.toolCalls, f0.thoughtsTokens]).toEqual([1, 0, 2400]);
    }
  });

  it("实时 tool{end} 与历史 history(tool / thinking / turn_end) 全量还原摘要、思考与页脚", () => {
    const live = foldConv([
      { k: "frame", at: 1, frame: toolStart("read_artifact", "02-script.md", 0, 1) },
      {
        k: "frame",
        at: 2,
        frame: F("tool", {
          turn_id: "t1",
          phase: "end",
          index: 0,
          name: "read_artifact",
          summary: "",
          ok: true,
          observation: null,
          duplicate: false,
          result_meta: "共 120 行 · 4.1KB",
          result_preview: "## 第 1 段\n旁白内容",
        }, 2),
      },
    ]);
    expect(live.rows[0]).toMatchObject({
      k: "tool",
      resultMeta: "共 120 行 · 4.1KB",
      resultPreview: "## 第 1 段\n旁白内容",
    });

    const hist = foldConv([
      { k: "frame", at: 1, frame: F("history", { index: 0, role: "user", text: "核对第 2 段", name: null }, 1) },
      { k: "frame", at: 2, frame: F("history", { index: 1, role: "thinking", text: "先回忆原稿", name: null }, 2) },
      { k: "frame", at: 3, frame: F("history", { index: 2, role: "tool", text: "", name: "read_artifact", ok: true, summary: "02-script.md", result_meta: "共 90 行", result_preview: "片段" }, 3) },
      { k: "frame", at: 4, frame: F("history", { index: 3, role: "assistant", text: "已经核实过了。", name: null }, 4) },
      {
        k: "frame",
        at: 5,
        frame: F("history", {
          index: 4,
          role: "turn_end",
          text: "",
          name: null,
          stopped: "done",
          llm_calls: 1,
          tool_calls: 0,
          tool_executions: 0,
          duplicates_rejected: 0,
          checkpoints: 0,
          wrapup: "none",
          duration_s: 7.8,
          prompt_chars: 1200,
          lookups: { subs: 0, presence: 0, notes: 0, web: 0 },
          prompt_tokens: 5000,
          compacted: false,
          tokens_before: null,
          tokens_after: null,
          thoughts_tokens: 1200,
        }, 5),
      },
    ]);
    expect(hist.rows.map((r) => r.k)).toEqual(["historySeparator", "user", "thinking", "tool", "assistant", "footer"]);
    expect(hist.rows[2]).toMatchObject({ k: "thinking", text: "先回忆原稿", hist: true });
    expect(hist.rows[3]).toMatchObject({ k: "tool", summary: "02-script.md", resultMeta: "共 90 行", resultPreview: "片段", args: null, hist: true });
    expect(hist.rows[5]).toMatchObject({
      k: "footer",
      hist: true,
      brief: "未调工具 · 1 次模型调用 · 思考 1.2k token · 用时 7 秒 · 上下文 5.0k token",
      claims: ["核实"],
    });
  });

  it("P1-5 / P2-5：/compact 回合不误标「未调工具」；实时与历史 steer 均标记 steer=true", () => {
    const compacted = foldConv([
      { k: "user", at: 1, text: "/compact" },
      { k: "frame", at: 2, frame: F("assistant", { turn_id: "t1", kind: "answer", text: "已核实并整理上下文。" }, 1) },
      {
        k: "frame",
        at: 3,
        frame: TURN_FINISHED({ stopped: "compacted", llm_calls: 1, tool_calls: 0, tool_executions: 0, compacted: true, tokens_before: 10_000, tokens_after: 2_000 }),
      },
    ]);
    const foot = compacted.rows[2];
    expect(foot.k).toBe("footer");
    if (foot.k === "footer") {
      expect(foot.brief).not.toContain("未调工具");
      expect(foot.claims).toEqual([]);
    }

    const steered = foldConv([
      { k: "frame", at: 0, frame: F("turn_started", { turn_id: "t1" }, 0) },
      { k: "frame", at: 1, frame: F("queued", { id: "q1", text: "中途插话" }, 1) },
      { k: "frame", at: 2, frame: F("steer_delivered", { turn_id: "t1", ids: ["q1"] }, 2) },
      { k: "frame", at: 3, frame: F("history", { index: 0, role: "user", text: "历史插话", name: null, steer: true }, 3) },
    ]);
    expect(steered.rows[0]).toMatchObject({ k: "user", text: "中途插话", steer: true });
    expect(steered.rows[2]).toMatchObject({ k: "user", text: "历史插话", hist: true, steer: true });
  });

  it("二轮 P1-1 / P2-1：/compact 与 /model 后顺延送达开启独立回合（零 loose 孤儿）；0 工具中途 steer 后不漏报 D105", () => {
    // 1) /compact 结束（turn_finished(compacted) 后 steer_delivered{turn_id:""}）→ 精确 2 个 turn、0 个 loose
    const cmpFolded = foldConv([
      { k: "user", at: 1, text: "/compact" },
      { k: "frame", at: 2, frame: F("turn_started", { turn_id: "t1" }, 1) },
      { k: "frame", at: 3, frame: F("queued", { id: "q1", text: "改第 3 段" }, 2) },
      { k: "frame", at: 4, frame: TURN_FINISHED({ turn_id: "t1", stopped: "compacted", llm_calls: 1, tool_calls: 0, tool_executions: 0, compacted: true }) },
      { k: "frame", at: 5, frame: F("steer_delivered", { turn_id: "", ids: ["q1"] }, 4) },
      { k: "frame", at: 6, frame: F("turn_started", { turn_id: "t2" }, 5) },
      { k: "frame", at: 7, frame: F("assistant", { turn_id: "t2", kind: "answer", text: "已改好" }, 6) },
      { k: "frame", at: 8, frame: TURN_FINISHED({ turn_id: "t2", stopped: "done", llm_calls: 1, tool_calls: 0, tool_executions: 0 }) },
    ]);
    const cmpSegs = turnSegments(cmpFolded.rows, false);
    expect(cmpSegs.filter((s) => s.k === "turn")).toHaveLength(2);
    expect(cmpSegs.filter((s) => s.k === "loose")).toHaveLength(0);

    // 2) /model 命令无 footer，结束后的排队消息同样开启独立新回合（不被吞进 /model 回合）
    const cmdFolded = foldConv([
      { k: "user", at: 1, text: "/model" },
      { k: "frame", at: 2, frame: F("turn_started", { turn_id: "t1" }, 1) },
      { k: "frame", at: 3, frame: F("queued", { id: "q1", text: "查一下第 2 段" }, 2) },
      { k: "frame", at: 4, frame: F("notice", { level: "info", code: "model", text: "当前模型" }, 3) },
      { k: "frame", at: 5, frame: TURN_FINISHED({ turn_id: "t1", stopped: "command", llm_calls: 0, tool_calls: 0, tool_executions: 0 }) },
      { k: "frame", at: 6, frame: F("steer_delivered", { turn_id: "", ids: ["q1"] }, 5) },
      { k: "frame", at: 7, frame: F("turn_started", { turn_id: "t2" }, 6) },
      { k: "frame", at: 8, frame: F("assistant", { turn_id: "t2", kind: "answer", text: "第 2 段没问题" }, 7) },
      { k: "frame", at: 9, frame: TURN_FINISHED({ turn_id: "t2", stopped: "done", llm_calls: 1, tool_calls: 0, tool_executions: 0 }) },
    ]);
    const cmdSegs = turnSegments(cmdFolded.rows, false);
    expect(cmdSegs.filter((s) => s.k === "turn")).toHaveLength(2);
    expect(cmdSegs.filter((s) => s.k === "loose")).toHaveLength(0);

    // 3) P2-1：0 工具回合先宣称「核实」，中途 steer 一句后再普通收尾 → 仍捕获前段无工具核查宣称
    const steerClaim = foldConv([
      { k: "user", at: 1, text: "帮我查一下" },
      { k: "frame", at: 2, frame: F("turn_started", { turn_id: "t1" }, 1) },
      { k: "frame", at: 3, frame: F("assistant", { turn_id: "t1", kind: "answer", text: "我已核实过原稿。" }, 2) },
      { k: "frame", at: 4, frame: F("queued", { id: "q1", text: "顺便改下语气" }, 3) },
      { k: "frame", at: 5, frame: F("steer_delivered", { turn_id: "t1", ids: ["q1"] }, 4) },
      { k: "frame", at: 6, frame: F("assistant", { turn_id: "t1", kind: "answer", text: "好的，语气改柔和了。" }, 5) },
      { k: "frame", at: 7, frame: TURN_FINISHED({ turn_id: "t1", stopped: "done", llm_calls: 2, tool_calls: 0, tool_executions: 0 }) },
    ]);
    const foot = steerClaim.rows[steerClaim.rows.length - 1];
    expect(foot.k).toBe("footer");
    if (foot.k === "footer") {
      expect(foot.claims).toEqual(["核实"]);
    }
  });
});

describe("D174 重复调用防重拦截：实时帧与历史回放一致还原 duplicate 标记", () => {
  const dupObs = '{"ok":false,"error":"重复调用：本轮已用完全相同的参数调用过 read_artifact（上次结果见上文）。"}';
  it("实时 tool{start/end, duplicate:true} 与历史 history{role:tool, duplicate:true} 均设 duplicate=true 并保留逐字原文", () => {
    const live = foldConv([
      { k: "frame", at: 1, frame: F("tool", { turn_id: "t1", phase: "start", index: 0, name: "read_artifact", summary: "facts.jsonl", ok: null, observation: null, duplicate: true }, 1) },
      { k: "frame", at: 2, frame: toolEnd("read_artifact", 0, false, 2, dupObs, true) },
    ]);
    expect(live.rows[0]).toMatchObject({ k: "tool", ok: false, duplicate: true, observation: dupObs, verdict: null });

    const hist = foldConv([
      { k: "frame", at: 1, frame: F("history", { index: 0, role: "tool", text: dupObs, name: "read_artifact", ok: false, summary: "facts.jsonl", duplicate: true }, 1) },
      { k: "frame", at: 2, frame: F("history", { index: 1, role: "tool", text: "real err", name: "bash", command: "cat missing", description: "读文件", ok: false }, 2) },
    ]);
    const histTools = hist.rows.filter((r) => r.k === "tool");
    expect(histTools).toHaveLength(2);
    expect(histTools[0]).toMatchObject({ k: "tool", ok: false, duplicate: true, observation: dupObs, verdict: null, hist: true });
    expect(histTools[1]).toMatchObject({ k: "tool", ok: false, duplicate: false, observation: "real err", verdict: null, hist: true });
  });

  it("仅收到 tool{start, duplicate:true}（尚无 end）与孤立 tool{end, duplicate:true}（无 start）均准确保留 duplicate 标记", () => {
    const startOnly = foldConv([
      { k: "frame", at: 1, frame: F("tool", { turn_id: "t1", phase: "start", index: 0, name: "read_artifact", summary: "facts.jsonl", ok: null, observation: null, duplicate: true }, 1) },
    ]);
    expect(startOnly.rows).toHaveLength(1);
    expect(startOnly.rows[0]).toMatchObject({ k: "tool", ok: null, duplicate: true, observation: null, verdict: null });

    const endOnly = foldConv([
      { k: "frame", at: 1, frame: toolEnd("read_artifact", 0, false, 1, dupObs, true) },
    ]);
    expect(endOnly.rows).toHaveLength(1);
    expect(endOnly.rows[0]).toMatchObject({ k: "tool", ok: false, duplicate: true, observation: dupObs, verdict: null });
  });
});

describe("图片区域批注折叠：实时、历史回放、排队送达与退回均完整保留 annotations", () => {
  const annotations = [
    { root: "episodes" as const, rel: "ep1/07-cover/edit-16x9.png", x: 0.1, y: 0.2, w: 0.3, h: 0.2, comment: "主标题偏小" },
  ];

  it("实时 user 条目与历史 history(user) 条目均折叠出 annotations", () => {
    const live = foldConv([{ k: "user", at: 1, text: "请修改", annotations }]);
    expect(live.rows[0]).toMatchObject({ k: "user", text: "请修改", annotations });

    const hist = foldConv([
      { k: "frame", at: 1, frame: F("history", { index: 0, role: "user", text: "", name: null, annotations }, 1) },
    ]);
    const userRow = hist.rows.find((r) => r.k === "user");
    expect(userRow).toMatchObject({ k: "user", text: "", annotations, hist: true });
  });

  it("排队中的图片批注在 steer_delivered 送达后进入对话流，在 steer_returned 退回时带回 annotations", () => {
    const delivered = foldConv([
      { k: "frame", at: 1, frame: F("turn_started", { turn_id: "t1" }, 1) },
      { k: "frame", at: 2, frame: F("queued", { id: "q1", text: "", annotations }, 2) },
      { k: "frame", at: 3, frame: F("steer_delivered", { turn_id: "t1", ids: ["q1"] }, 3) },
    ]);
    expect(delivered.queued).toHaveLength(0);
    expect(delivered.rows[0]).toMatchObject({ k: "user", text: "", annotations, steer: true });

    const ret = foldConv([
      { k: "frame", at: 1, frame: F("turn_started", { turn_id: "t1" }, 1) },
      { k: "frame", at: 2, frame: F("queued", { id: "q1", text: "补充", annotations }, 2) },
      { k: "frame", at: 3, frame: F("steer_returned", { items: [{ id: "q1", text: "补充", annotations }] }, 3) },
    ]);
    expect(ret.returned).toMatchObject({ text: "补充", annotations });
  });

  it("多条带引用/批注的排队消息在 steer_returned 或 exited 退回时不截断批注且无损合并引用信封", () => {
    const q1Text = formatQuotedMessage([{ text: "助手原话 A" }], "追问 A");
    const q2Text = formatQuotedMessage([{ text: "助手原话 B" }], "追问 B");
    const eight = Array.from({ length: 8 }, (_, i) => ({ ...annotations[0], comment: `a${i}` }));
    const six = Array.from({ length: 6 }, (_, i) => ({ ...annotations[0], comment: `b${i}` }));

    const ret = foldConv([
      { k: "frame", at: 1, frame: F("turn_started", { turn_id: "t1" }, 1) },
      { k: "frame", at: 2, frame: F("queued", { id: "q1", text: q1Text, annotations: eight }, 2) },
      { k: "frame", at: 3, frame: F("queued", { id: "q2", text: q2Text, annotations: six }, 3) },
      {
        k: "frame",
        at: 4,
        frame: F("steer_returned", {
          items: [
            { id: "q1", text: q1Text, annotations: eight },
            { id: "q2", text: q2Text, annotations: six },
          ],
        }, 4),
      },
    ]);
    expect(ret.returned?.annotations).toHaveLength(14);
    // 必须真正合成为标准单一信封，绝非简单 "\n" 拼接（防回退成 .join("\n") 变异逃逸）
    expect(ret.returned!.text).toContain("[引用助手原文 1]");
    expect(ret.returned!.text).toContain("[引用助手原文 2]");
    expect(ret.returned!.text).not.toContain("[引用助手原文]\n");
    expect(parseQuotedMessage(ret.returned!.text)).toEqual({
      quotes: ["助手原话 A", "助手原话 B"],
      body: "追问 A\n追问 B",
    });

    // 混排退回：[普通排队, 带引用排队] 合并后也必须是合法单信封
    const retMix = foldConv([
      { k: "frame", at: 1, frame: F("turn_started", { turn_id: "t1" }, 1) },
      {
        k: "frame",
        at: 2,
        frame: F("steer_returned", {
          items: [
            { id: "q1", text: "普通排队" },
            { id: "q2", text: q2Text },
          ],
        }, 2),
      },
    ]);
    expect(parseQuotedMessage(retMix.returned!.text)).toEqual({
      quotes: ["助手原话 B"],
      body: "普通排队\n追问 B",
    });

    const exited = foldConv([
      { k: "frame", at: 1, frame: F("turn_started", { turn_id: "t1" }, 1) },
      { k: "frame", at: 2, frame: F("queued", { id: "q1", text: "普通排队", annotations: eight }, 2) },
      { k: "frame", at: 3, frame: F("queued", { id: "q2", text: q2Text, annotations: six }, 3) },
      { k: "exited", at: 4, code: 1, signal: null, stderrTail: "" },
    ]);
    expect(exited.returned?.annotations).toHaveLength(14);
    expect(parseQuotedMessage(exited.returned!.text)).toEqual({
      quotes: ["助手原话 B"],
      body: "普通排队\n追问 B",
    });
  });

  it("D176：实时 start / 孤立 end / 历史 history(tool) 均完整保留结构化 args（空对象归 null）", () => {
    const conflictArgs = { path: "docs/a.md", area: "repo", query: "番剧笔记", end_line: 200 };
    const folded = foldConv([
      {
        k: "frame",
        at: 1,
        frame: F("history", {
          index: 0,
          role: "tool",
          name: "read_artifact",
          ok: false,
          text: '{"ok":false,"error":"ValueError"}',
          summary: "[repo] · docs/a.md · 查 番剧笔记 · L1-200",
          args: conflictArgs,
        }, 0),
      },
      {
        k: "frame",
        at: 2,
        frame: F("tool", {
          turn_id: "t1",
          phase: "start",
          index: 0,
          name: "read_artifact",
          summary: "[repo] · docs/a.md · 查 番剧笔记 · L1-200",
          ok: null,
          observation: null,
          duplicate: false,
          args: conflictArgs,
        }, 1),
      },
      {
        k: "frame",
        at: 3,
        frame: F("tool", {
          turn_id: "t1",
          phase: "end",
          index: 0,
          name: "read_artifact",
          summary: "[repo] · docs/a.md · 查 番剧笔记 · L1-200",
          ok: false,
          observation: '{"ok":false,"error":"ValueError"}',
          duplicate: false,
          args: conflictArgs,
        }, 2),
      },
      {
        k: "frame",
        at: 4,
        frame: F("tool", {
          turn_id: "t1",
          phase: "end",
          index: 9,
          name: "search_notes",
          summary: "春物",
          ok: true,
          observation: null,
          duplicate: false,
          args: { query: "春物", source: "subs" },
        }, 3),
      },
      {
        k: "frame",
        at: 5,
        frame: F("tool", {
          turn_id: "t1",
          phase: "start",
          index: 10,
          name: "list_episodes",
          summary: "",
          ok: null,
          observation: null,
          duplicate: false,
          args: {},
        }, 4),
      },
    ]);
    const toolRows = folded.rows.filter((r) => r.k === "tool");
    expect(toolRows).toHaveLength(4);
    expect(toolRows[0].args).toEqual(conflictArgs);
    expect(toolRows[1].args).toEqual(conflictArgs);
    expect(toolRows[2].args).toEqual({ query: "春物", source: "subs" });
    expect(toolRows[3].args).toBeNull();
  });
});
