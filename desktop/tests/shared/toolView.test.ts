// D80 → D173（2A / 3A / 4A）：扁平时间线、长任务早期步骤收拢、紧凑预览、思考摘要与回合切段。
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import type { ConvRow, ThinkingRow, ToolRow } from "../../src/shared/convFold";
import {
  buildTimeline,
  collapsedLabel,
  COMPACT_PREVIEW_LINES,
  compactPreview,
  compactSuggestion,
  DUPLICATE_STATUS_WORD,
  durText,
  firstLine,
  formatActivity,
  formatPayloadBytes,
  handoffTickets,
  INLINE_TOOL_THRESHOLD,
  isToolFail,
  mainText,
  SEARCH_COMPACT_LINES,
  spanText,
  statusWord,
  subText,
  TAIL_VISIBLE_TOOLS,
  THINKING_HEADLINE_MAX,
  thinkingCharsText,
  thinkingHeadline,
  TOOL_CATEGORY,
  toolArgEntries,
  toolCategory,
  toolRowTitle,
  toolStatus,
  ticketIdOf,
  turnSegments,
  type Segment,
} from "../../src/shared/toolView";

const tool = (name: string, ok: boolean | null, o: Partial<ToolRow> = {}): ToolRow => ({
  k: "tool",
  at: 0,
  id: `${name}-${String(Math.random())}`,
  name,
  summary: "",
  ok,
  duplicate: false,
  durationMs: null,
  observation: null,
  logs: [],
  command: null,
  description: null,
  handoff: null,
  verdict: null,
  resultMeta: null,
  resultPreview: null,
  args: null,
  ...o,
});
const thinking = (text: string, o: Partial<ThinkingRow> = {}): ThinkingRow => ({
  k: "thinking",
  at: 0,
  id: `think-${String(Math.random())}`,
  text,
  ...o,
});
const user = (text: string, at = 0): ConvRow => ({ k: "user", at, text });
const answer = (text: string, at = 0): ConvRow => ({ k: "assistant", at, kind: "answer", text, label: null });
const footer = (stopped = "done", at = 0): ConvRow => ({
  k: "footer",
  at,
  text: "…",
  stopped,
  brief: "1 次模型调用",
  claims: [],
  llmCalls: 1,
  toolCalls: 0,
  thoughtsTokens: null,
  durationS: null,
});
const turns = (segs: Segment[]) => segs.filter((s): s is Extract<Segment, { k: "turn" }> => s.k === "turn");

describe("R2 ② 类别词", () => {
  it("工具全部有类别词（直接读 config/agent/tools.json 比对，加工具漏登记就红），未登记的原样", () => {
    const repoTools = JSON.parse(
      readFileSync(resolve(__dirname, "../../../config/agent/tools.json"), "utf-8"),
    ) as { tools: string[] };
    expect(Object.keys(TOOL_CATEGORY).sort()).toEqual([...repoTools.tools].sort());
    expect(toolCategory("view_image")).toBe("读取");
    expect(toolCategory("inspect_media")).toBe("读取");
    expect(toolCategory("bash")).toBe("终端");
    expect(toolCategory("read_status")).toBe("读取");
    expect(toolCategory("cover_edit")).toBe("写入");
    expect(toolCategory("run_pipeline")).toBe("流水线");
    expect(toolCategory("search_notes")).toBe("搜索");
    expect(toolCategory("browser")).toBe("网页");
    expect(toolCategory("acquire_propose")).toBe("素材");
    expect(toolCategory("future_tool")).toBe("future_tool");
  });
});

describe("D118 退出码 1 属正常结果：中性状态词、不计回合失败", () => {
  it("带 verdict 的失败显示 verdict，不是「执行失败」；没有 verdict 照旧失败", () => {
    const diff = tool("bash", false, { verdict: "有差异" });
    expect(toolStatus(diff, false)).toBe("note");
    expect(statusWord(diff, toolStatus(diff, false))).toBe("有差异");
    const cat = tool("bash", false);
    expect(statusWord(cat, toolStatus(cat, false))).toBe("执行失败");
  });
  it("回合 outcome 与失败数只数真失败", () => {
    const rows: ConvRow[] = [
      user("看看改了什么"),
      tool("bash", false, { verdict: "有差异" }),
      tool("run_pipeline", false, { verdict: "机检未通过" }),
      answer("改了两处"),
      footer(),
    ];
    const [seg] = turns(turnSegments(rows, false));
    expect(seg.outcome).toBe("done");
    expect(seg.fails).toBe(0);
    const real: ConvRow[] = [user("x"), tool("bash", false, { verdict: "有差异" }), tool("bash", false), answer("y"), footer()];
    expect(turns(turnSegments(real, false))[0].fails).toBe(1);
    expect(turns(turnSegments(real, false))[0].outcome).toBe("fail");
  });
});

describe("D174 重复调用防重拦截：中性 note 态、不摊报错、不计失败、不劈断超长回合收拢", () => {
  const dupObs = '{"ok":false,"error":"重复调用：本轮已用完全相同的参数调用过 read_artifact（上次结果见上文）。"}';
  it("duplicate=true 归为中性 note 态与「已跳过（重复）」，isToolFail=false，compactPreview=null", () => {
    const dup = tool("read_artifact", false, { duplicate: true, observation: dupObs });
    expect(toolStatus(dup, false)).toBe("note");
    expect(statusWord(dup, toolStatus(dup, false))).toBe(DUPLICATE_STATUS_WORD);
    expect(DUPLICATE_STATUS_WORD).toBe("已跳过（重复）");
    expect(isToolFail(dup)).toBe(false);
    expect(compactPreview(dup, false)).toBeNull();
    // 即使携带 resultPreview，重复跳过也不在紧凑态摊开预览
    expect(compactPreview(tool("bash", false, { duplicate: true, observation: dupObs, resultPreview: "line1\nline2" }), false)).toBeNull();
  });

  it("含重复拦截但无真失败的回合：fails=0 且 outcome=done；同轮另含真失败时只计真失败", () => {
    const okWithDup: ConvRow[] = [
      user("查事实"),
      tool("read_artifact", true, { summary: "facts.jsonl · 查 Galileo" }),
      tool("read_artifact", false, { summary: "facts.jsonl · 查 Galileo", duplicate: true, observation: dupObs }),
      answer("查完了"),
      footer(),
    ];
    const [seg] = turns(turnSegments(okWithDup, false));
    expect([seg.outcome, seg.fails, seg.tools]).toEqual(["done", 0, 2]);

    const mixed: ConvRow[] = [
      user("查"),
      tool("read_artifact", false, { duplicate: true, observation: dupObs }),
      tool("bash", false, { observation: "No such file" }),
      answer("缺文件"),
      footer(),
    ];
    const [segMixed] = turns(turnSegments(mixed, false));
    expect([segMixed.outcome, segMixed.fails]).toEqual(["fail", 1]);
  });

  it("超 6 步长回合内早期出现 duplicate=true 不劈断连续收拢条（复现 D174 24 步病例）", () => {
    const rows: ConvRow[] = [
      user("深度核查"),
      ...Array.from({ length: 19 }, () => tool("read_artifact", true)),
      tool("read_artifact", false, { duplicate: true, observation: dupObs }),
      ...Array.from({ length: 4 }, () => tool("read_artifact", true)),
      ...Array.from({ length: 4 }, () => tool("read_artifact", true)), // 末尾 4 步可见
      answer("整理完成"),
      footer(),
    ];
    const [seg] = turns(turnSegments(rows, false));
    expect(seg.outcome).toBe("done");
    expect(seg.fails).toBe(0);
    const collapsed = seg.items.filter((it) => it.k === "collapsed");
    expect(collapsed).toHaveLength(1);
    if (collapsed[0].k === "collapsed") {
      expect(collapsed[0].toolCount).toBe(24);
      expect(collapsedLabel(collapsed[0])).toBe("已收起早期 24 个步骤（读取 24）");
    }
  });

  it("未结束的重复调用（ok=null, duplicate=true）保持 run/stopped 态、不判失败且不被早期收拢吞掉", () => {
    const pendingDup = tool("read_artifact", null, { duplicate: true });
    expect(toolStatus(pendingDup, true)).toBe("run");
    expect(toolStatus(pendingDup, false)).toBe("stopped");
    expect(isToolFail(pendingDup)).toBe(false);

    const rows: ConvRow[] = Array.from({ length: 7 }, (_, i) =>
      i === 1 ? tool("read_artifact", null, { duplicate: true }) : tool("read_artifact", true),
    );
    const items = buildTimeline(rows, rows.map((_, i) => i), false);
    expect(items.some((it) => it.k === "row" && it.index === 1)).toBe(true);
  });
});

describe("R2 ② 状态词", () => {
  it("未结束：所属回合在跑 = 执行中，否则 = 已停止；结束看 ok", () => {
    expect(toolStatus(tool("bash", null), true)).toBe("run");
    expect(toolStatus(tool("bash", null), false)).toBe("stopped");
    expect(toolStatus(tool("bash", true), true)).toBe("ok");
    expect(toolStatus(tool("bash", false), false)).toBe("fail");
  });
});

describe("R2 ① 主文本 / 次文本 / 耗时 / 错误首行", () => {
  it("bash 有用途：用途是主文本、命令摘要退到次文本；没用途：命令摘要是主文本、无次文本", () => {
    const withDesc = tool("bash", true, { summary: "wc -m 02-script.md", description: "统计稿件字数" });
    expect([mainText(withDesc), subText(withDesc)]).toEqual(["统计稿件字数", "wc -m 02-script.md"]);
    const bare = tool("bash", true, { summary: "ls -la" });
    expect([mainText(bare), subText(bare)]).toEqual(["ls -la", ""]);
  });
  it("其余工具用摘要；read_status / list_episodes 摘要为空时兜底", () => {
    expect(mainText(tool("read_artifact", true, { summary: "01-topic.md" }))).toBe("01-topic.md");
    expect(mainText(tool("read_status", true))).toBe("期状态");
    expect(mainText(tool("list_episodes", true))).toBe("期列表");
    expect(mainText(tool("web_search", true))).toBe("");
  });
  it("耗时 < 1s 不显示，≥ 1s 一位小数", () => {
    expect([durText(null), durText(0), durText(999), durText(1000), durText(3240)]).toEqual(["", "", "", "1.0s", "3.2s"]);
  });
  it("错误首行取第一处非空行", () => {
    expect(firstLine("\n  \ncat: x: No such file\nTraceback")).toBe("cat: x: No such file");
    expect(firstLine(null)).toBe("");
  });
  it("回合用时 <60 秒写秒，否则分秒", () => {
    expect([spanText(0), spanText(59_999), spanText(72_000), spanText(-5)]).toEqual(["0 秒", "59 秒", "1分12秒", "0 秒"]);
  });
});

describe("D173（4A）思考块摘要与字数", () => {
  it("thinkingHeadline 剥除 Markdown 标记并在上限处截断", () => {
    expect(thinkingHeadline("\n\n### **先核对第 3 段台词**\n第二行")).toBe("先核对第 3 段台词");
    expect(thinkingHeadline("- 核实出处")).toBe("核实出处");
    expect(thinkingHeadline("   \n")).toBe("");
    const long = "甲".repeat(THINKING_HEADLINE_MAX + 10);
    const out = thinkingHeadline(long);
    expect(out.length).toBe(THINKING_HEADLINE_MAX);
    expect(out.endsWith("…")).toBe(true);
  });
  it("thinkingCharsText：<10k 写字，≥10k 写 k 字", () => {
    expect(thinkingCharsText("你好世界")).toBe("4 字");
    expect(thinkingCharsText("a".repeat(12_400))).toBe("12.4k 字");
  });
});

describe("D173（3A）紧凑预览规则", () => {
  it("真失败直接露 1–2 行错误摘要；bash/run_pipeline 从尾部取真正报错行，不露省略头；无原文返回 null", () => {
    const failed = tool("bash", false, { observation: "\nline1\nline2\nline3" });
    expect(compactPreview(failed, false)).toEqual({ text: "line1\nline2", truncated: true, tone: "fail" });
    const failBash = tool("bash", false, {
      resultPreview: "…（省略前 18 行）\n中间无关日志\nFileNotFoundError: 缺文件\nRuntimeError: boom",
      observation: "完整错误原文",
    });
    expect(compactPreview(failBash, false)).toEqual({
      text: "FileNotFoundError: 缺文件\nRuntimeError: boom",
      truncated: true,
      tone: "fail",
    });
    // P1-9：无论短 Traceback 还是长 Traceback，紧凑态均应露出最末帧与真实异常根因行，而非只露 Traceback 首行
    const shortTb = tool("run_pipeline", false, {
      resultPreview: [
        "Traceback (most recent call last):",
        '  File "a.py", line 10, in main',
        '  File "b.py", line 20, in run',
        "    model.forward()",
        "RuntimeError: CUDA out of memory",
      ].join("\n"),
      observation: "完整 traceback",
    });
    expect(compactPreview(shortTb, false)).toEqual({
      text: "    model.forward()\nRuntimeError: CUDA out of memory",
      truncated: true,
      tone: "fail",
    });
    expect(compactPreview(tool("bash", false), false)).toBeNull();
  });
  it("bash / run_pipeline 露末 4 行；write_* 露前 4 行；搜索露前 3 行；read_artifact 紧凑态不露正文；正常右括号不误标截断", () => {
    const sixLines = "L1\nL2\nL3\nL4\nL5\nL6";
    expect(compactPreview(tool("bash", true, { resultPreview: sixLines }), false)).toEqual({
      text: ["L3", "L4", "L5", "L6"].slice(-COMPACT_PREVIEW_LINES).join("\n"),
      truncated: true,
      tone: "normal",
    });
    expect(compactPreview(tool("write_episode_file", true, { resultPreview: sixLines }), false)).toEqual({
      text: ["L1", "L2", "L3", "L4"].slice(0, COMPACT_PREVIEW_LINES).join("\n"),
      truncated: true,
      tone: "normal",
    });
    expect(compactPreview(tool("write_episode_file", true, { resultPreview: "+ 已更新（第 2 段）" }), false)).toEqual({
      text: "+ 已更新（第 2 段）",
      truncated: false,
      tone: "normal",
    });
    expect(compactPreview(tool("write_episode_file", true, { resultPreview: "+ 超长单行…" }), false)).toEqual({
      text: "+ 超长单行…",
      truncated: true,
      tone: "normal",
    });
    expect(compactPreview(tool("web_search", true, { resultPreview: "R1\nR2\nR3\nR4" }), false)).toEqual({
      text: ["R1", "R2", "R3"].slice(0, SEARCH_COMPACT_LINES).join("\n"),
      truncated: true,
      tone: "normal",
    });
    expect(compactPreview(tool("read_artifact", true, { resultPreview: sixLines }), false)).toBeNull();
  });
});

describe("D173（2A）扁平时间线与超长回合早期步骤收拢", () => {
  it(`工具数 ≤ ${String(INLINE_TOOL_THRESHOLD)}（含连续 bash）：全部扁平直出，零收拢`, () => {
    const rows: ConvRow[] = [
      user("查一下"),
      thinking("先读状态"),
      tool("read_status", true),
      tool("bash", true),
      tool("bash", true),
      tool("bash", true),
      tool("read_artifact", true),
      tool("web_search", true),
      answer("查完了"),
      footer(),
    ];
    const [t] = turns(turnSegments(rows, false));
    expect(t.tools).toBe(6);
    expect(t.items.every((it) => it.k === "row")).toBe(true);
    expect(t.items.map((it) => (it.k === "row" ? it.index : -1))).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9]);
  });

  it(`工具数 > ${String(INLINE_TOOL_THRESHOLD)}：早期连续成功收拢为按类计数折条，保留开篇思考、末尾 ${String(TAIL_VISIBLE_TOOLS)} 步与失败/审批卡/工单/运行中`, () => {
    const handoff = "请处理工单 `/r/tickets/T-20261013T012328Z-854dd1.md`";
    const rows: ConvRow[] = [
      user("深度核查"), // 0
      thinking("先规划检索顺序"), // 1（边缘非工具行，应留在折条之外）
      tool("read_artifact", true), // 2 - early ok #1
      tool("web_search", true), // 3 - early ok #2
      tool("read_artifact", true), // 4 - early ok #3
      tool("bash", false), // 5 - 真失败（必须保留可见）
      tool("read_artifact", true), // 6 - 孤立单步（<2 工具不收拢）
      tool("run_pipeline", true, { handoff }), // 7 - 工单（必须保留可见）
      tool("bash", true), // 8 - tail #1
      tool("read_artifact", true), // 9 - tail #2
      tool("write_episode_file", true), // 10 - tail #3
      tool("bash", null), // 11 - tail #4（运行中）
    ];
    const body = rows.map((_, i) => i).slice(1);
    const items = buildTimeline(rows, body, true);
    expect(items).toEqual([
      { k: "row", index: 1 },
      {
        k: "collapsed",
        key: "c:2",
        indices: [2, 3, 4],
        toolCount: 3,
        counts: [
          { category: "读取", count: 2 },
          { category: "搜索", count: 1 },
        ],
      },
      { k: "row", index: 5 },
      { k: "row", index: 6 },
      { k: "row", index: 7 },
      { k: "row", index: 8 },
      { k: "row", index: 9 },
      { k: "row", index: 10 },
      { k: "row", index: 11 },
    ]);
    const col = items[1];
    expect(col.k).toBe("collapsed");
    if (col.k === "collapsed") {
      expect(collapsedLabel(col)).toBe("已收起早期 3 个步骤（读取 2 · 搜索 1）");
    }
  });

  it("P1-5：超长回合内早期未完成（ok=null）的工具在回合结束后仍保持可见，绝不折入成功步骤", () => {
    const rows: ConvRow[] = Array.from({ length: 7 }, (_, i) => tool("bash", i === 1 ? null : true));
    const items = buildTimeline(rows, rows.map((_, i) => i), false);
    expect(items.some((it) => it.k === "row" && it.index === 1)).toBe(true);
  });
});

describe("R4 ① 回合切段（扁平时间线）", () => {
  it("正常一轮：第一条 user 之前的是 loose；回合内按原序扁平排列", () => {
    const rows: ConvRow[] = [
      { k: "notice", at: 0, level: "warn", code: "code_freeze", text: "…" },
      user("看下进度", 1000),
      tool("read_status", true),
      tool("bash", true),
      tool("bash", true),
      answer("停在 05", 5000),
      footer("done", 73_000),
    ];
    const segs = turnSegments(rows, false);
    expect(segs[0]).toEqual({ k: "loose", index: 0 });
    const [t] = turns(segs);
    expect(t.items.map((it) => (it.k === "row" ? it.index : -1))).toEqual([2, 3, 4, 5, 6]);
    expect([t.outcome, t.tools, t.fails, t.running, t.startAt, t.endAt]).toEqual(["done", 3, 0, false, 1000, 73_000]);
  });

  it("有失败 / 被拒卡 / 页脚非 done / 进程退出 → outcome 准确归类", () => {
    const fail = turns(turnSegments([user("x"), tool("bash", false), answer("y"), footer()], false))[0];
    expect([fail.outcome, fail.fails]).toEqual(["fail", 1]);
    const rej = turns(turnSegments([user("x"), { k: "card", at: 0, requestId: "q", label: "[工具卡] bash", text: "…", status: "rejected" }, answer("y"), footer()], false))[0];
    expect(rej.outcome).toBe("rejected");
    const intr = turns(turnSegments([user("x", 0), tool("bash", true), footer("interrupted", 9000)], false))[0];
    expect(intr.outcome).toBe("stopped");
    const exited = turns(turnSegments([user("x"), tool("bash", null), { k: "exited", at: 0, code: 1, signal: null, stderrTail: "" }], false))[0];
    expect(exited.outcome).toBe("stopped");
  });

  it("最后一轮没页脚且会话在跑 = running；不在跑 = stopped", () => {
    const rows: ConvRow[] = [user("a", 0), tool("bash", true), answer("b"), footer(), user("c", 10_000), tool("bash", null)];
    const live = turns(turnSegments(rows, true));
    expect(live.map((t) => t.running)).toEqual([false, true]);
    expect(live[1].outcome).toBe("running");
    expect(turns(turnSegments(rows, false))[1].outcome).toBe("stopped");
  });

  it("D79 插话：user 紧跟工具行、回合未结束 → 不另起一段，保持在原时间顺序", () => {
    const rows: ConvRow[] = [user("改第 3 段"), tool("bash", true), user("顺便看下第 4 段"), tool("bash", true), answer("都改了"), footer()];
    const segs = turns(turnSegments(rows, false));
    expect(segs).toHaveLength(1);
    expect(segs[0].items.map((it) => (it.k === "row" ? it.index : -1))).toEqual([1, 2, 3, 4, 5]);
  });

  it("中途答复之后还有工具：保持真实顺序在同一回合内", () => {
    const rows: ConvRow[] = [user("x"), answer("先这样"), tool("read_artifact", true), answer("终稿"), footer()];
    const [t] = turns(turnSegments(rows, false));
    expect(t.items.map((it) => (it.k === "row" ? it.index : -1))).toEqual([1, 2, 3, 4]);
  });

  it("旧历史无页脚：user 跟在答复之后即新一轮", () => {
    const rows: ConvRow[] = [{ k: "historySeparator", at: 0 }, user("a"), tool("bash", true), answer("b"), user("c"), answer("d")];
    const segs = turnSegments(rows, false);
    expect(segs[0]).toEqual({ k: "loose", index: 0 });
    const ts = turns(segs);
    expect(ts.map((t) => [t.user, t.items.map((it) => (it.k === "row" ? it.index : -1))])).toEqual([
      [1, [2, 3]],
      [4, [5]],
    ]);
    expect([ts[0].outcome, ts[0].endAt]).toEqual(["done", null]);
  });

  it("纯聊天一轮：tools 为 0，答复与页脚原序直出", () => {
    const [t] = turns(turnSegments([user("你好"), answer("在"), footer()], false));
    expect([t.items.map((it) => (it.k === "row" ? it.index : -1)), t.tools]).toEqual([[1, 2], 0]);
  });

  it("D172（P0-1）：历史回放含回合间系统注入时不误判 steer", () => {
    const rows: ConvRow[] = [
      user("先读稿"),
      answer("A1"),
      { k: "injection", at: 0, text: "[工作文件更新] 改段2" },
      user("看段2"),
      answer("A2"),
      { k: "injection", at: 0, text: "[系统提示更新] 工序切换" },
      user("看段3"),
      answer("A3"),
    ];
    const ts = turns(turnSegments(rows, false));
    expect(ts).toHaveLength(3);
    expect(ts.map((t) => [t.user, t.items.map((it) => (it.k === "row" ? it.index : -1))])).toEqual([
      [0, [1]],
      [3, [4]],
      [6, [7]],
    ]);
    const noTool = turns(
      turnSegments(
        [user("u1"), { k: "injection", at: 0, text: "[系统]" }, { k: "notice", at: 0, level: "info", code: "x", text: "提示" }, user("u2"), answer("a2")],
        false,
      ),
    );
    expect(noTool).toHaveLength(2);
  });

  it("D172 R2-P1-3：末轮终稿后的孤立 injection 剥离为 loose；真 steer 保持单回合", () => {
    const trailingRows: ConvRow[] = [user("问"), answer("终稿"), { k: "injection", at: 0, text: "[系统提示更新]" }];
    const trailingSegs = turnSegments(trailingRows, false);
    const trailingTurns = turns(trailingSegs);
    expect(trailingTurns).toHaveLength(1);
    expect(trailingTurns[0].items).toEqual([{ k: "row", index: 1 }]);
    expect(trailingSegs[1]).toEqual({ k: "loose", index: 2 });

    const steerRows: ConvRow[] = [user("先跑检查"), tool("bash", true), user("顺便看第5段"), tool("read_artifact", true), answer("都看完了")];
    for (const running of [false, true]) {
      const st = turns(turnSegments(steerRows, running));
      expect(st).toHaveLength(1);
      expect(st[0].items.map((it) => (it.k === "row" ? it.index : -1))).toEqual([1, 2, 3, 4]);
    }
  });

  it("D173 P0-1：已结回合页脚后的系统注入与孤立崩溃页脚剥离为 loose，绝不污染上一轮 outcome", () => {
    const rows1: ConvRow[] = [
      user("u1"),
      tool("read_artifact", true),
      answer("a1"),
      footer("done"),
      { k: "injection", at: 0, text: "[下一轮规程注入]" },
      user("u2"),
      answer("a2"),
      footer("done"),
    ];
    const segs1 = turnSegments(rows1, false);
    expect(segs1[1]).toEqual({ k: "loose", index: 4 });
    const ts1 = turns(segs1);
    expect(ts1).toHaveLength(2);
    expect(ts1[0].items.map((it) => (it.k === "row" ? it.index : -1))).toEqual([1, 2, 3]);
    expect(ts1[0].outcome).toBe("done");

    const rows2: ConvRow[] = [
      user("u1"),
      answer("a1"),
      footer("done"),
      { k: "injection", at: 0, text: "[下一轮规程注入]" },
      footer("crashed"),
      user("u2"),
      answer("a2"),
    ];
    const segs2 = turnSegments(rows2, false);
    expect(segs2.slice(1, 3)).toEqual([
      { k: "loose", index: 3 },
      { k: "loose", index: 4 },
    ]);
    const ts2 = turns(segs2);
    expect(ts2[0].outcome).toBe("done");
    expect(ts2[0].items.map((it) => (it.k === "row" ? it.index : -1))).toEqual([1, 2]);
  });

  it("D173 P2-5：带 steer=true 的插话即使紧跟中途答复也保持在当前回合内", () => {
    const rows: ConvRow[] = [
      user("先分析第 1 段"),
      answer("先说初步看法"),
      { k: "user", at: 0, text: "顺便看第 2 段", steer: true },
      answer("两段都看完了"),
      footer("done"),
    ];
    const ts = turns(turnSegments(rows, false));
    expect(ts).toHaveLength(1);
    expect(ts[0].items.map((it) => (it.k === "row" ? it.index : -1))).toEqual([1, 2, 3, 4]);
  });
});

describe("D82 PR-C 工单号、主文本与提示条", () => {
  const h = (id: string) => `请处理工单 \`/r/tickets/${id}.md\`：先读工单……`;
  it("ticketIdOf：取路径里的工单号（含 -2 后缀）；不是交接文本为 null", () => {
    expect(ticketIdOf(h("T-20261013T012328Z-854dd1"))).toBe("T-20261013T012328Z-854dd1");
    expect(ticketIdOf(h("T-20261013T012328Z-854dd1-2"))).toBe("T-20261013T012328Z-854dd1-2");
    expect(ticketIdOf(null)).toBeNull();
    expect(ticketIdOf("随便一段话")).toBeNull();
  });
  it("mainText：带 handoff 的行是「已开工单 T-…」，其余照旧", () => {
    expect(mainText(tool("run_pipeline", true, { summary: "tickets open …", handoff: h("T-20261013T012328Z-854dd1") }))).toBe("已开工单 T-20261013T012328Z-854dd1");
    expect(mainText(tool("run_pipeline", true, { summary: "tts --redo 5" }))).toBe("tts --redo 5");
  });
  it("handoffTickets：每张工单一条、按首次出现排；同一张被追加取最后一次的交接文本；没有工单为空", () => {
    const a1 = h("T-20261013T012328Z-aaaaaa");
    const b = h("T-20261013T012400Z-bbbbbb");
    const a2 = `${a1}（第二次）`;
    const rows: ConvRow[] = [tool("run_pipeline", true, { handoff: a1 }), tool("bash", false), tool("run_pipeline", true, { handoff: b }), tool("run_pipeline", true, { handoff: a2 })];
    expect(handoffTickets(rows)).toEqual([
      { id: "T-20261013T012328Z-aaaaaa", handoff: a2 },
      { id: "T-20261013T012400Z-bbbbbb", handoff: b },
    ]);
    expect(handoffTickets([tool("bash", true)])).toEqual([]);
  });
});

describe("单一权威运行态 formatActivity 与高上下文 /compact 建议", () => {
  it("formatActivity 精确映射 8 种运行态（并发工具汇总类别、无思维流诚实提示、重试倒计时、awaiting_human 返回 null）", () => {
    expect(formatActivity(null)).toBeNull();
    expect(formatActivity({ turnId: "t1", phase: "awaiting_human", step: 1, sinceMs: 1000, requestId: "q1", kind: "tool_call", tool: "bash" })).toBeNull();

    expect(
      formatActivity({
        turnId: "t1",
        phase: "requesting",
        step: 1,
        sinceMs: 1000,
        payloadBytes: 250_880,
        estTokens: 118_000,
        model: "gemini-4-neon",
        effort: "high",
        timeoutS: 300,
      }),
    ).toEqual({
      what: "model",
      tone: "normal",
      label: "等待模型首包",
      meta: "（245 KB · 约 118.0k token）",
      sinceMs: 1000,
      timerKind: "elapsed",
      timeoutS: 300,
    });

    expect(formatActivity({ turnId: "t1", phase: "thinking", step: 1, sinceMs: 2000, hasStream: true })?.label).toBe("正在思考");
    expect(formatActivity({ turnId: "t1", phase: "thinking", step: 1, sinceMs: 2000, hasStream: false })?.label).toBe(
      "等待模型推理（当前通道不返回思维流）",
    );
    expect(formatActivity({ turnId: "t1", phase: "thinking", step: 0, sinceMs: 2000, hasStream: false })?.label).toBe("正在思考");
    expect(formatActivity({ turnId: "t1", phase: "streaming", step: 1, sinceMs: 3000 })?.label).toBe("正在输出正文");

    // 并发 5 工具：按类别汇总、sinceMs 取最早开始时间、what=tool
    const multi = formatActivity({
      turnId: "t1",
      phase: "tools",
      step: 1,
      sinceMs: 5000,
      active: [
        { index: 0, name: "web_fetch", summary: "a", startedMs: 4200 },
        { index: 1, name: "web_fetch", summary: "b", startedMs: 4300 },
        { index: 2, name: "crawl", summary: "c", startedMs: 4400 },
        { index: 3, name: "search_notes", summary: "d", startedMs: 4100 },
        { index: 4, name: "web_search", summary: "e", startedMs: 4500 },
      ],
    });
    expect(multi).toEqual({
      what: "tool",
      tone: "normal",
      label: "正在执行 5 个工具（网页 ×3 · 搜索 ×2）",
      meta: null,
      sinceMs: 4100,
      timerKind: "elapsed",
    });

    const retry = formatActivity({
      turnId: "t1",
      phase: "retrying",
      step: 1,
      sinceMs: 6000,
      attempt: 1,
      maxAttempts: 2,
      delayS: 4,
      reason: "首包超时",
      action: "aged_retry",
    });
    expect(retry).toEqual({
      what: "model",
      tone: "warn",
      label: "请求失败（首包超时），正在第 1/2 次减重重试",
      meta: null,
      sinceMs: 6000,
      timerKind: "countdown",
      delayS: 4,
    });

    expect(formatActivity({ turnId: "t1", phase: "compacting", step: 0, sinceMs: 7000, reason: "manual" })?.label).toBe("正在压缩上下文（手动）…");
    expect(formatActivity({ turnId: "t1", phase: "wrapup", step: 2, sinceMs: 8000, reason: "interrupted" })?.label).toBe("正在整理收尾总结…");
    expect([formatPayloadBytes(512), formatPayloadBytes(4096), formatPayloadBytes(250_880), formatPayloadBytes(1_200_000)]).toEqual([
      "512 B",
      "4.0 KB",
      "245 KB",
      "1.14 MB",
    ]);
  });

  it("D4A compactSuggestion：1M 窗口按 180k 上限、200k 小窗口按 65%（130k）触发；溢出失败优先给建议；刚压缩过不重复打扰", () => {
    expect(compactSuggestion({ tokens: 179_000, chars: 200_000, previous: false, ctxWindow: 1_048_576 }, [])).toBeNull();
    expect(compactSuggestion({ tokens: 185_000, chars: 220_000, previous: false, ctxWindow: 1_048_576 }, [])?.kind).toBe("high");
    expect(compactSuggestion({ tokens: 132_000, chars: 150_000, previous: false, ctxWindow: 200_000 }, [])?.kind).toBe("high");
    expect(compactSuggestion({ tokens: 200_000, chars: 220_000, previous: true, ctxWindow: 1_048_576 }, [])).toBeNull();

    const overflowRows: ConvRow[] = [
      user("写厚笔记"),
      { k: "notice", at: 1, level: "error", code: "turn_failed", text: "请求首包超时（载荷 420 KB）" },
      footer("error", 2),
    ];
    expect(compactSuggestion({ tokens: 50_000, chars: 60_000, previous: false, ctxWindow: 1_048_576 }, overflowRows)?.kind).toBe("overflow");

    const compactedRows: ConvRow[] = [user("/compact"), answer("已压缩"), footer("compacted", 3)];
    expect(compactSuggestion({ tokens: 190_000, chars: 200_000, previous: false, ctxWindow: 1_048_576 }, compactedRows)).toBeNull();

    // P1-2：401 鉴权 / 429 限流等非溢出 turn_failed 绝不误弹 overflow 压缩建议
    const authFailRows: ConvRow[] = [
      user("hi"),
      { k: "notice", at: 10, level: "error", code: "turn_failed", text: "本轮已回滚。报错：LLM HTTP 401: invalid api key" },
      footer("error", 11),
    ];
    expect(compactSuggestion({ tokens: 50, chars: 100, previous: false, ctxWindow: 1_048_576 }, authFailRows)).toBeNull();

    // P2-2：空闲期追加无关 notice（/model 切换等）不得改变已关闭建议条的稳定 key
    const r1: ConvRow[] = [user("q"), answer("a"), footer("done", 20)];
    const r2: ConvRow[] = [...r1, { k: "notice", at: 21, level: "info", code: "model_switched", text: "已切换模型" }];
    const s1 = compactSuggestion({ tokens: 190_000, chars: 200_000, previous: false, ctxWindow: 1_048_576 }, r1);
    const s2 = compactSuggestion({ tokens: 190_000, chars: 200_000, previous: false, ctxWindow: 1_048_576 }, r2);
    expect(s1?.key).toBeDefined();
    expect(s1?.key).toBe(s2?.key);
  });

  it("预检拦截（verdict='预检拦截'）归类为中性 note 态且紧凑预览从首部展示 1-2 行；信号置顶失败预览不裁掉顶部 FAIL 行", () => {
    const pre = tool("run_pipeline", false, {
      verdict: "预检拦截",
      resultMeta: "预检拦截",
      resultPreview: "cloud 参数语法错误：unrecognized arguments: --bad\n第二行详情\n第三行详情",
    });
    expect(toolStatus(pre, false)).toBe("note");
    expect(statusWord(pre, "note")).toBe("预检拦截");
    expect(isToolFail(pre)).toBe(false);
    expect(compactPreview(pre, false)).toEqual({
      text: "cloud 参数语法错误：unrecognized arguments: --bad\n第二行详情",
      truncated: true,
      tone: "normal",
    });

    const sigFail = tool("run_pipeline", false, {
      resultPreview: "FAIL 远端任务 ava-tts 启动后立即退出（exit=1）：\nFAIL 找不到 data/library\n额外提示 1\n额外提示 2",
      observation: "full err",
    });
    expect(compactPreview(sigFail, false)).toEqual({
      text: "FAIL 远端任务 ava-tts 启动后立即退出（exit=1）：\nFAIL 找不到 data/library",
      truncated: true,
      tone: "fail",
    });
  });

  it("D176：toolArgEntries 全量展出非 bash 工具参数（含冲突键）、bash 仅展额外键；人拒 verdict='已拒绝' 归中性态并露 1-2 行反馈", () => {
    const ra = tool("read_artifact", false, {
      summary: "[repo] · docs/a.md · 查 番剧笔记 · L1-200",
      args: {
        path: "docs/a.md",
        area: "repo",
        query: "番剧笔记",
        end_line: 200,
        empty: "",
        nil: null,
        nested: { a: 1 },
      },
    });
    expect(toolRowTitle(ra)).toBe("read_artifact · [repo] · docs/a.md · 查 番剧笔记 · L1-200");
    const entries = toolArgEntries(ra);
    expect(entries.map((e) => e.key)).toEqual(["path", "area", "query", "end_line", "empty", "nil", "nested"]);
    expect(entries.find((e) => e.key === "end_line")).toEqual({ key: "end_line", text: "200", multiline: false });
    expect(entries.find((e) => e.key === "empty")).toEqual({ key: "empty", text: '""', multiline: false });
    expect(entries.find((e) => e.key === "nil")).toEqual({ key: "nil", text: "null", multiline: false });
    expect(entries.find((e) => e.key === "nested")?.multiline).toBe(true);

    // bash 有 command 时不重复列出 command/description，但未知多余键必须可见
    const bashClean = tool("bash", true, {
      command: "ls",
      description: "列目录",
      args: { command: "ls", description: "列目录" },
    });
    expect(toolArgEntries(bashClean)).toEqual([]);
    const bashExtra = tool("bash", false, {
      command: "ls",
      args: { command: "ls", timeout: 99 },
    });
    expect(toolArgEntries(bashExtra)).toEqual([{ key: "timeout", text: "99", multiline: false }]);
    // P1-4：bash 非字符串 description 或 null command 不得被过滤隐身
    const bashBadDesc = tool("bash", false, {
      command: "ls",
      args: { command: "ls", description: 42 },
    });
    expect(toolArgEntries(bashBadDesc)).toEqual([{ key: "description", text: "42", multiline: false }]);
    const bashNullCmd = tool("bash", false, {
      command: null,
      args: { command: null, description: 42 },
    });
    expect(toolArgEntries(bashNullCmd)).toEqual([
      { key: "command", text: "null", multiline: false },
      { key: "description", text: "42", multiline: false },
    ]);

    // 人类拒绝：verdict="已拒绝" → note 态，不计失败，紧凑态展示原因
    const rej = tool("bash", false, {
      verdict: "已拒绝",
      resultMeta: "已拒绝",
      resultPreview: "人类拒绝执行该工具调用：改用局部 edits",
      observation: '{"ok": false, "error": "人类拒绝执行该工具调用：改用局部 edits"}',
    });
    expect(toolStatus(rej, false)).toBe("note");
    expect(statusWord(rej, "note")).toBe("已拒绝");
    expect(isToolFail(rej)).toBe(false);
    expect(compactPreview(rej, false)).toEqual({
      text: "人类拒绝执行该工具调用：改用局部 edits",
      truncated: false,
      tone: "normal",
    });
  });
});
