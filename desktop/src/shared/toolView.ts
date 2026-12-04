// D173（2A / 3A / 4A）：对齐 Pi Agent 1.7.0 的对话流时间线与工具/思考展示模型——纯函数、零 DOM。
// 核心变化：取消 D80「成功回合结束自动整块折叠」与连续 bash 的二次折叠壳；常规回合（工具 ≤ 6）全量扁平直出；
// 超长回合（> 6）保留运行中 / 真失败 / 审批卡 / 工单与末尾 4 条工具可见，早期连续成功步骤收拢为带按类计数的摘要折条。
import type { ConvRow, ToolRow } from "./convFold";

/** 工具名 → 中文类别词。18 个名字与 config/agent/tools.json 逐一核对；未登记的原样显示 */
export const TOOL_CATEGORY: Readonly<Record<string, string>> = {
  bash: "终端",
  read_artifact: "读取",
  view_image: "读取",
  read_status: "读取",
  list_episodes: "读取",
  write_episode_file: "写入",
  write_note: "写入",
  write_memory: "写入",
  cover_edit: "写入",
  fact_add: "写入",
  run_pipeline: "流水线",
  web_search: "搜索",
  search_notes: "搜索",
  web_fetch: "网页",
  crawl: "网页",
  browser: "网页",
  chrome: "网页",
  acquire_propose: "素材",
};

export function toolCategory(name: string): string {
  return TOOL_CATEGORY[name] ?? name;
}

/** 摘要为空时的主文本兜底：这两个工具的参数本来就可以为空，只剩类别词「读取」说不清读了什么 */
const MAIN_FALLBACK: Readonly<Record<string, string>> = { read_status: "期状态", list_episodes: "期列表" };

/**
 * D173（2A）：常规回合扁平直出上限与长任务防刷屏窗口。
 * - INLINE_TOOL_THRESHOLD = 6：02.5 协同改稿与常规核查通常为 1–6 个工具，全部直接可见不折叠；
 * - TAIL_VISIBLE_TOOLS = 4：真实生产存在 50–115 步调研回合，保留末尾 4 步与全部失败/运行中/卡/工单可见，
 *   其余早期连续成功步骤收拢为一条带按类计数的折条（点击或 Ctrl+O 可展开）。
 */
export const INLINE_TOOL_THRESHOLD = 6;
export const TAIL_VISIBLE_TOOLS = 4;

/** D173（3A）：工具块紧凑态默认露出的预览行数上限（对齐 Pi bash 5 行 / edit diff，兼顾桌面 GUI 密度） */
export const COMPACT_PREVIEW_LINES = 4;
export const SEARCH_COMPACT_LINES = 3;

/** D173（4A）：定型思考块单行摘要标题最大字数 */
export const THINKING_HEADLINE_MAX = 72;

/**
 * 状态词。`run` 只在所属回合还在跑时成立：回合已结束却没收到结束帧的行（中断、进程退出）是「已停止」，
 * 不能假装还在动（D46 同一条）。「已拒绝」不在这里：拒绝是卡片行的状态，host 不解析工具原文去猜（S9-R1）。
 */
export type ToolStatus = "run" | "ok" | "fail" | "stopped" | "note";
export const STATUS_WORD: Readonly<Record<Exclude<ToolStatus, "note">, string>> = {
  run: "执行中",
  ok: "已执行",
  fail: "执行失败",
  stopped: "已停止",
};

/** D174：防重拦截（duplicate === true）的中性状态词（与 D118 verdict 同走 note 态，不算执行失败） */
export const DUPLICATE_STATUS_WORD = "已跳过（重复）";

/**
 * D118（人选 A）+ D174：`note` = 中性非失败结果——包括退出码 1 属正常结果（diff 有差异、grep 无匹配、
 * 机检有 FAIL 项，状态词用 core 给的 verdict）以及防重拦截（duplicate === true，状态词「已跳过（重复）」）。
 * 不染红、不计回合失败、允许长回合早期连续步骤一并收拢；模型看到的原文与展开区逐字原文原样不动。
 */
export function toolStatus(row: ToolRow, turnRunning: boolean): ToolStatus {
  if (row.ok === null) return turnRunning ? "run" : "stopped";
  if (row.ok) return "ok";
  return row.duplicate || row.verdict !== null ? "note" : "fail";
}

/** 状态词：note 时防重用「已跳过（重复）」、D118 用 verdict 原文，其余查表 */
export function statusWord(row: ToolRow, status: ToolStatus): string {
  if (status === "note") return row.duplicate ? DUPLICATE_STATUS_WORD : (row.verdict ?? "");
  return STATUS_WORD[status];
}

/** 真失败：没结束的、成功的、防重拦截的、带 verdict 的都不算（回合 outcome、防刷屏保护与状态色用同一口径） */
export function isToolFail(r: ToolRow): boolean {
  return r.ok === false && !r.duplicate && r.verdict === null;
}

/** D82：交接文本里的工单号（路径的文件名部分；core 模板生成，形状同 pipeline.tickets._TICKET_ID）。取不到为 null */
export function ticketIdOf(handoff: string | null): string | null {
  return handoff === null ? null : (/T-\d{8}T\d{6}Z-[0-9a-f]{6}(?:-\d+)?/.exec(handoff)?.[0] ?? null);
}

/** D82（人选 C）：本会话开过的工单（按首次出现的顺序；同一张单被追加时取最后一次的交接文本），输入框上方提示条用 */
export function handoffTickets(rows: readonly ConvRow[]): { id: string; handoff: string }[] {
  const out = new Map<string, string>();
  for (const r of rows) {
    if (r.k !== "tool" || r.handoff === null) continue;
    const id = ticketIdOf(r.handoff);
    if (id !== null) out.set(id, r.handoff);
  }
  return [...out].map(([id, handoff]) => ({ id, handoff }));
}

/** 主文本：工单优先；bash 用模型给的用途，没有时用命令摘要；其余用 core 给的摘要 */
export function mainText(row: ToolRow): string {
  const ticket = ticketIdOf(row.handoff);
  if (ticket !== null) return `已开工单 ${ticket}`;
  if (row.name === "bash") return row.description ?? row.summary;
  return row.summary !== "" ? row.summary : (MAIN_FALLBACK[row.name] ?? "");
}

/** 次文本：bash 有用途时，命令摘要退到次文本（等宽灰）；否则无 */
export function subText(row: ToolRow): string {
  return row.name === "bash" && row.description !== null ? row.summary : "";
}

/** 耗时 < TOOL_SECS_MIN_MS 不显示：亚秒级耗时对人没有信息量，≥1s 才可能是「这一步慢」的线索 */
export const TOOL_SECS_MIN_MS = 1000;
export function durText(ms: number | null): string {
  return ms === null || ms < TOOL_SECS_MIN_MS ? "" : `${(ms / 1000).toFixed(1)}s`;
}

/** 失败状态词的提示或首行摘录：原文第一处非空行（只作紧凑摘要；展开区仍逐字不截断，S9-R1） */
export function firstLine(text: string | null): string {
  if (text === null) return "";
  return text.split("\n").find((l) => l.trim() !== "")?.trim() ?? "";
}

/** 回合用时：<60 秒写「N 秒」，否则「M分S秒」 */
export function spanText(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000));
  return s < 60 ? `${String(s)} 秒` : `${String(Math.floor(s / 60))}分${String(s % 60)}秒`;
}

/** D173（4A）：定型思考块单行摘要——取首处非空行，剥除常见 Markdown 标题/列表/引用符号后截断 */
export function thinkingHeadline(text: string): string {
  const first = text
    .split("\n")
    .map((line) => line.trim())
    .find((line) => line !== "");
  if (!first) return "";
  const cleaned = first
    .replace(/^#{1,6}\s+/, "")
    .replace(/^[-*+>]\s+/, "")
    .replace(/\*\*|__/g, "")
    .trim();
  const base = cleaned || first;
  return base.length > THINKING_HEADLINE_MAX ? `${base.slice(0, THINKING_HEADLINE_MAX - 1)}…` : base;
}

/** D173（4A）：思考块字数标签 */
export function thinkingCharsText(text: string): string {
  const n = text.length;
  return n < 10_000 ? `${String(n)} 字` : `${(n / 1000).toFixed(1)}k 字`;
}

export interface CompactPreview {
  text: string;
  truncated: boolean;
  tone: "normal" | "fail";
}

const TAIL_PREVIEW_TOOLS = new Set(["bash", "run_pipeline"]);
const HEAD_PREVIEW_TOOLS = new Set(["write_episode_file", "write_note", "fact_add"]);
const SEARCH_PREVIEW_TOOLS = new Set(["web_search", "search_notes"]);
const OMIT_HEAD_LINE_RE = /^…（省略前 \d+ 行）$/;
const TRUNC_START_RE = /^…（省略前 \d+ 行）|^…/;
const TRUNC_END_RE = /…（余 \d+ 行）$|…$/;

/**
 * D173（3A）：按工具类别决定紧凑态是否直接露出精简预览（对齐 Pi renderers/*.js）：
 * - 真失败：直接露出 1–2 行错误摘要（bash / run_pipeline 的 resultPreview 取末尾报错行，不露出前导省略提示）；
 * - bash / run_pipeline：露出末 4 行输出（对齐 Pi bash.js `keep: "end"`）；
 * - write_episode_file / write_note / fact_add：露出前 4 行变更/写入摘要；
 * - web_search / search_notes：露出前 3 条命中；
 * - read_artifact 等大段只读/抓取工具：紧凑态仅显标题 + resultMeta（对齐 Pi read.js），展开或 Ctrl+O 再看预览。
 */
export function compactPreview(row: ToolRow, turnRunning: boolean): CompactPreview | null {
  if (row.duplicate) return null;
  const status = toolStatus(row, turnRunning);
  if (status === "fail") {
    const fromPreview = row.resultPreview !== null && row.resultPreview.trim() !== "";
    const raw = fromPreview ? row.resultPreview : row.observation;
    if (raw === null) return null;
    const nonEmpty = raw
      .split("\n")
      .map((l) => l.trimEnd())
      .filter((l) => l.trim() !== "");
    if (nonEmpty.length === 0) return null;
    let kept: string[];
    if (fromPreview && TAIL_PREVIEW_TOOLS.has(row.name)) {
      const contentLines = nonEmpty.filter((l) => !OMIT_HEAD_LINE_RE.test(l));
      kept = (contentLines.length > 0 ? contentLines : nonEmpty).slice(-2);
    } else {
      kept = nonEmpty.slice(0, 2);
    }
    const text = kept.join("\n");
    const truncated =
      nonEmpty.length > kept.length ||
      TRUNC_START_RE.test(raw) ||
      TRUNC_END_RE.test(raw) ||
      (row.observation !== null && row.observation.trim() !== text.trim());
    return { text, truncated, tone: "fail" };
  }
  const preview = row.resultPreview;
  if (preview === null || preview.trim() === "") return null;
  const lines = preview.split("\n");
  if (TAIL_PREVIEW_TOOLS.has(row.name)) {
    const contentLines = lines.filter((l) => !OMIT_HEAD_LINE_RE.test(l));
    const source = contentLines.length > 0 ? contentLines : lines;
    const kept = source.slice(-COMPACT_PREVIEW_LINES);
    return {
      text: kept.join("\n"),
      truncated: source.length > COMPACT_PREVIEW_LINES || TRUNC_START_RE.test(preview),
      tone: "normal",
    };
  }
  if (HEAD_PREVIEW_TOOLS.has(row.name)) {
    const kept = lines.slice(0, COMPACT_PREVIEW_LINES);
    return {
      text: kept.join("\n"),
      truncated: lines.length > COMPACT_PREVIEW_LINES || TRUNC_END_RE.test(preview),
      tone: "normal",
    };
  }
  if (SEARCH_PREVIEW_TOOLS.has(row.name)) {
    const kept = lines.slice(0, SEARCH_COMPACT_LINES);
    return {
      text: kept.join("\n"),
      truncated: lines.length > SEARCH_COMPACT_LINES || TRUNC_END_RE.test(preview),
      tone: "normal",
    };
  }
  return null;
}

// ---------------- 扁平时间线与长任务早期步骤收拢 ----------------

export type CategoryCount = { category: string; count: number };

/** D173（2A）：回合时间线里的一项——普通行，或长任务超限回合内早期连续成功步骤收拢成的摘要折条 */
export type TimelineItem =
  | { k: "row"; index: number }
  | {
      k: "collapsed";
      key: string;
      indices: number[];
      toolCount: number;
      counts: CategoryCount[];
    };

export type TurnOutcome = "running" | "done" | "fail" | "rejected" | "stopped";

export type Segment =
  | { k: "loose"; index: number }
  | {
      k: "turn";
      /** 段首 user 行的下标——在一次挂载内稳定（行序列只追加） */
      key: string;
      user: number;
      /** D173（2A）：按真实发生顺序排列的扁平时间线（思考、工具、卡片、插话、答复、页脚全按原序） */
      items: TimelineItem[];
      running: boolean;
      outcome: TurnOutcome;
      tools: number;
      fails: number;
      /** 段首 user 行时刻；结束时刻 = 页脚时刻（无页脚时为 null） */
      startAt: number;
      endAt: number | null;
    };

/** 真正代表回合内执行中过程的行（不含静态系统注入 injection，防止误判 D79 steer） */
const ACTIVE_PROCESS_KINDS = new Set<ConvRow["k"]>(["tool", "log", "card", "thinking"]);

function countByCategory(rows: readonly ConvRow[], indices: readonly number[]): CategoryCount[] {
  const map = new Map<string, number>();
  for (const i of indices) {
    const r = rows[i];
    if (r.k !== "tool") continue;
    const cat = toolCategory(r.name);
    map.set(cat, (map.get(cat) ?? 0) + 1);
  }
  return [...map.entries()].map(([category, count]) => ({ category, count }));
}

function isCollapsibleEarlyRow(row: ConvRow): boolean {
  if (row.k === "tool") {
    // 仅收拢已完成（ok !== null）且非真失败、非工单的工具；运行中或异常中止/截头未完成的工具始终保持可见
    return row.ok !== null && !isToolFail(row) && row.handoff === null;
  }
  if (row.k === "thinking") {
    return !row.streaming && !row.unfinalized;
  }
  return row.k === "log" || row.k === "injection";
}

/**
 * D173（2A）：构建单回合扁平时间线。
 * - 工具数 ≤ INLINE_TOOL_THRESHOLD（6）：全量扁平直出，零收拢；
 * - 工具数 > 6：保护末尾 TAIL_VISIBLE_TOOLS（4）条工具及全部失败 / 运行中 / 未完成 / 审批卡 / 工单 / 答复 / 插话 / 页脚，
 *   把更早期的连续成功步骤（含夹在中间的定型思考与日志，且至少含 2 个工具）收拢为一条带按类计数的折条。
 */
export function buildTimeline(rows: readonly ConvRow[], body: readonly number[], _running: boolean): TimelineItem[] {
  const toolIndices = body.filter((i) => rows[i].k === "tool");
  if (toolIndices.length <= INLINE_TOOL_THRESHOLD) {
    return body.map((index) => ({ k: "row", index }));
  }
  const tailStartIdx = toolIndices[toolIndices.length - TAIL_VISIBLE_TOOLS];
  const out: TimelineItem[] = [];
  let run: number[] = [];

  const flushRun = () => {
    if (run.length === 0) return;
    let firstTool = -1;
    let lastTool = -1;
    let toolCount = 0;
    for (let k = 0; k < run.length; k += 1) {
      if (rows[run[k]].k === "tool") {
        if (firstTool === -1) firstTool = k;
        lastTool = k;
        toolCount += 1;
      }
    }
    if (toolCount < 2) {
      for (const idx of run) out.push({ k: "row", index: idx });
      run = [];
      return;
    }
    // 剥离边缘非工具行（如开篇思考保留在外，只收拢夹在工具群里的中间步骤）
    for (let k = 0; k < firstTool; k += 1) {
      out.push({ k: "row", index: run[k] });
    }
    const core = run.slice(firstTool, lastTool + 1);
    out.push({
      k: "collapsed",
      key: `c:${String(core[0])}`,
      indices: core,
      toolCount,
      counts: countByCategory(rows, core),
    });
    for (let k = lastTool + 1; k < run.length; k += 1) {
      out.push({ k: "row", index: run[k] });
    }
    run = [];
  };

  for (const idx of body) {
    if (idx < tailStartIdx && isCollapsibleEarlyRow(rows[idx])) {
      run.push(idx);
    } else {
      flushRun();
      out.push({ k: "row", index: idx });
    }
  }
  flushRun();
  return out;
}

/** 长任务早期收拢条的展示文案 */
export function collapsedLabel(item: Extract<TimelineItem, { k: "collapsed" }>): string {
  const breakdown = item.counts.map((c) => `${c.category} ${String(c.count)}`).join(" · ");
  return breakdown !== ""
    ? `已收起早期 ${String(item.toolCount)} 个步骤（${breakdown}）`
    : `已收起早期 ${String(item.toolCount)} 个步骤`;
}

/**
 * 把行序列切成回合段。段 = 一条 user 行起，到该回合页脚（含）为止；页脚之后、下一条 user 之前的行归入该段。
 * 回合中途送达的插话（D79 steer：user 行紧跟在未结束的执行过程之后）不另起一段，保持在原位置可见。
 * 旧历史无页脚时：一条 user 行若跟在答复之后即视为新一轮；第一条 user 之前的行是 loose。
 */
export function turnSegments(rows: readonly ConvRow[], convRunning: boolean): Segment[] {
  type Open = { user: number; body: number[]; closed: boolean; footer: number | null };
  const turns: Open[] = [];
  const out: (Segment | Open)[] = [];
  let cur: Open | null = null;
  const flushTrailingInjections = (t: Open | null) => {
    if (t === null || t.closed) return;
    let lastNonInjPos = -1;
    for (let k = t.body.length - 1; k >= 0; k -= 1) {
      if (rows[t.body[k]].k !== "injection") {
        lastNonInjPos = k;
        break;
      }
    }
    if (lastNonInjPos >= 0 && rows[t.body[lastNonInjPos]].k === "assistant" && lastNonInjPos < t.body.length - 1) {
      // 无 footer 的旧历史回放中，上一轮 assistant 终稿之后紧跟的系统注入不属于该轮，剥离为 loose
      const trailingInjections = t.body.splice(lastNonInjPos + 1);
      for (const injIdx of trailingInjections) {
        out.push({ k: "loose", index: injIdx });
      }
    }
  };
  rows.forEach((r, i) => {
    if (r.k === "user") {
      let lastNonInjPos = -1;
      if (cur !== null) {
        for (let k = cur.body.length - 1; k >= 0; k -= 1) {
          if (rows[cur.body[k]].k !== "injection") {
            lastNonInjPos = k;
            break;
          }
        }
      }
      const lastNonInj = cur !== null && lastNonInjPos >= 0 ? rows[cur.body[lastNonInjPos]] : null;
      const steer =
        cur !== null &&
        !cur.closed &&
        (r.steer === true ||
          (lastNonInj !== null &&
            lastNonInj.k !== "assistant" &&
            cur.body.some((j) => ACTIVE_PROCESS_KINDS.has(rows[j].k))));
      if (steer && cur) {
        cur.body.push(i);
        return;
      }
      flushTrailingInjections(cur);
      cur = { user: i, body: [], closed: false, footer: null };
      turns.push(cur);
      out.push(cur);
      return;
    }
    if (cur === null) {
      out.push({ k: "loose", index: i });
      return;
    }
    cur.body.push(i);
    if (r.k === "footer") {
      cur.closed = true;
      cur.footer = i;
      // 封口后立即置空 cur：下一轮装配前的系统注入、孤立崩溃页脚或空闲通知转为 loose，绝不污染已结束回合
      cur = null;
    }
  });
  flushTrailingInjections(cur);
  const lastTurn = turns.length > 0 ? turns[turns.length - 1] : null;
  return out.map((o) => ("k" in o ? o : finish(rows, o, convRunning && o === lastTurn && !o.closed)));
}

function finish(rows: readonly ConvRow[], t: { user: number; body: number[]; footer: number | null }, running: boolean): Segment {
  const toolRows = t.body.map((i) => rows[i]).filter((r): r is ToolRow => r.k === "tool");
  const fails = toolRows.filter(isToolFail).length;
  const footer = t.footer === null ? null : rows[t.footer];
  const rejected = t.body.some((i) => {
    const r = rows[i];
    return r.k === "card" && r.status === "rejected";
  });
  const stopped =
    (footer !== null && footer.k === "footer" && footer.stopped !== "done") ||
    t.body.some((i) => rows[i].k === "exited") ||
    (!running && toolRows.some((r) => r.ok === null));
  const outcome: TurnOutcome = running ? "running" : fails > 0 ? "fail" : rejected ? "rejected" : stopped ? "stopped" : "done";
  return {
    k: "turn",
    key: `t:${String(t.user)}`,
    user: t.user,
    items: buildTimeline(rows, t.body, running),
    running,
    outcome,
    tools: toolRows.length,
    fails,
    startAt: rows[t.user].at,
    endAt: footer !== null ? footer.at : null,
  };
}
