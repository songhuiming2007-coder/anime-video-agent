// D173（2A / 3A / 4A）：对齐 Pi Agent 1.7.0 的对话流时间线与工具/思考展示模型——纯函数、零 DOM。
// 核心变化：取消 D80「成功回合结束自动整块折叠」与连续 bash 的二次折叠壳；常规回合（工具 ≤ 6）全量扁平直出；
// 超长回合（> 6）保留运行中 / 真失败 / 审批卡 / 工单与末尾 4 条工具可见，早期连续成功步骤收拢为带按类计数的摘要折条。
import { contextText, tokensText, type ContextReading, type ConvRow, type ToolRow } from "./convFold";
import type { ActiveToolInfo, ConvActivity } from "./convFrames";
import { stringifyLossless } from "./losslessJson";

/** 工具名 → 中文类别词。21 个名字与 config/agent/tools.json 逐一核对；未登记的原样显示 */
export const TOOL_CATEGORY: Readonly<Record<string, string>> = {
  bash: "终端",
  read_artifact: "读取",
  view_image: "读取",
  inspect_media: "读取",
  read_status: "读取",
  list_episodes: "读取",
  write_episode_file: "写入",
  write_note: "写入",
  write_memory: "写入",
  cover_edit: "写入",
  fact_add: "写入",
  source_track: "调研",
  create_episode: "立项",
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

/** D176：工具行悬停提示，非命令行工具带完整 summary（不再只显示裸工具名） */
export function toolRowTitle(row: ToolRow): string {
  if (row.command !== null) return `${row.name}\n${row.command}`;
  return row.summary !== "" ? `${row.name} · ${row.summary}` : row.name;
}

export interface ToolArgEntry {
  key: string;
  text: string;
  multiline: boolean;
}

/** D176（方案 A）：单条参数值格式化（标量单行、长文本或复合对象多行块） */
export function formatArgValue(v: unknown): { text: string; multiline: boolean } {
  if (v === null) return { text: "null", multiline: false };
  if (typeof v === "string") {
    if (v === "") return { text: '""', multiline: false };
    return { text: v, multiline: v.includes("\n") || v.length > 80 };
  }
  if (typeof v === "number" || typeof v === "boolean") {
    return { text: String(v), multiline: false };
  }
  const json = stringifyLossless(v, 2) ?? String(v);
  return { text: json, multiline: json.includes("\n") || json.length > 80 };
}

/**
 * D176（方案 A）：生成工具展开区的结构化参数键值列表。
 * - `bash` 已有专用命令块展示 `command` 与行首展示 `description`，仅在收到额外键时补展多余键（不漏未知/冲突键）；
 * - 其余工具按原键顺序全量展出 `row.args` 的每个键。
 */
export function toolArgEntries(row: ToolRow): ToolArgEntry[] {
  if (row.args === null) return [];
  const entries = Object.entries(row.args);
  const filtered =
    row.name === "bash" && row.command !== null
      ? entries.filter(
          ([k, v]) =>
            !(k === "command" && typeof v === "string") &&
            !(k === "description" && typeof v === "string"),
        )
      : entries;
  return filtered.map(([key, value]) => {
    const { text, multiline } = formatArgValue(value);
    return { key, text, multiline };
  });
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
const HEAD_PREVIEW_TOOLS = new Set(["write_episode_file", "write_note", "fact_add", "source_track"]);
const SEARCH_PREVIEW_TOOLS = new Set(["web_search", "search_notes"]);
const OMIT_HEAD_LINE_RE = /^…（省略前 \d+ 行）$/;
const TRUNC_START_RE = /^…（省略前 \d+ 行）|^…/;
const TRUNC_END_RE = /…（余 \d+ 行）$|…$/;
const ERROR_SIGNAL_LINE_RE = /(?:^|\b)(?:FAIL\b|Error:|Exception:|usage:|拒绝执行)/i;
const TRACEBACK_HEAD_RE = /^\s*Traceback\b/i;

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
      const pool = contentLines.length > 0 ? contentLines : nonEmpty;
      // core 按高信号错误置顶（keep="start"）时从首部取根因；
      // Python Traceback 的真实异常根因在堆栈末行，以及带「省略前 N 行」头时均取末 2 行
      const isTracebackHead = TRACEBACK_HEAD_RE.test(pool[0]);
      const signalHead =
        !OMIT_HEAD_LINE_RE.test(nonEmpty[0]) &&
        !isTracebackHead &&
        (ERROR_SIGNAL_LINE_RE.test(pool[0]) || TRUNC_END_RE.test(raw));
      kept = signalHead ? pool.slice(0, 2) : pool.slice(-2);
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
  if (status === "note" && (row.verdict === "预检拦截" || row.verdict === "已拒绝")) {
    const kept = lines.slice(0, 2);
    return {
      text: kept.join("\n"),
      truncated: lines.length > 2 || TRUNC_END_RE.test(preview),
      tone: "normal",
    };
  }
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
    return row.state !== "streaming";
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

// ---------------- 单一权威运行态格式化与高上下文 /compact 建议（纯函数） ----------------

/** 请求首包超过此秒数后柔和提示超时上限与可随时停止（避免 60s+ 静默焦虑） */
export const REQUESTING_SLOW_HINT_SECS = 60;

/**
 * 桌面端非阻塞 `/compact` 建议门槛：
 * - 绝对上限 180k 与 Python `compact.py` Layer 1 工作预算软线对齐；
 * - 窗口比例取 65%（略早于 Python 75% 自动微老化线，给人留出主动压缩的缓冲窗口）。
 */
export const COMPACT_SUGGEST_TOKENS_CAP = 180_000;
export const COMPACT_SUGGEST_WINDOW_RATIO = 0.65;

export function formatPayloadBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${String(Math.round(bytes))} B`;
  const kb = bytes / 1024;
  if (kb < 10) return `${kb.toFixed(1)} KB`;
  if (kb < 1024) return `${String(Math.round(kb))} KB`;
  return `${(kb / 1024).toFixed(2)} MB`;
}

function truncateText(text: string, maxChars: number): string {
  const s = text.trim();
  return s.length > maxChars ? `${s.slice(0, maxChars - 1)}…` : s;
}

function summarizeActiveTools(active: readonly ActiveToolInfo[]): string {
  if (active.length === 0) return "正在执行工具";
  if (active.length === 1) {
    const t = active[0];
    const cat = toolCategory(t.name);
    const sum = truncateText(t.summary, 36);
    return sum !== "" ? `正在执行 ${cat}（${sum}）` : `正在执行 ${cat}`;
  }
  const counts = new Map<string, number>();
  for (const t of active) {
    const cat = toolCategory(t.name);
    counts.set(cat, (counts.get(cat) ?? 0) + 1);
  }
  const detail = [...counts.entries()].map(([cat, n]) => `${cat} ×${String(n)}`).join(" · ");
  return `正在执行 ${String(active.length)} 个工具（${detail}）`;
}

const RETRY_ACTION_LABEL: Readonly<Record<string, string>> = {
  aged_retry: "减重重试",
  no_thoughts_retry: "关闭思维流重试",
  same_payload: "重试",
};

const COMPACT_REASON_LABEL: Readonly<Record<string, string>> = {
  manual: "手动",
  auto: "自动",
  overflow: "溢出恢复",
  micro_age: "回合内瘦身",
};

export interface ActivityPresentation {
  what: "tool" | "model";
  tone: "normal" | "warn";
  label: string;
  meta: string | null;
  sinceMs: number;
  timerKind: "elapsed" | "countdown";
  delayS?: number;
  timeoutS?: number | null;
}

/**
 * 将 core 下发的单一权威运行态 `ConvActivity` 投影为可直接渲染的纯展示模型。
 * `awaiting_human` 返回 null（由审批卡主视图承载，不重复占位）。
 */
export function formatActivity(activity: ConvActivity | null): ActivityPresentation | null {
  if (activity === null || activity.phase === "awaiting_human") return null;
  switch (activity.phase) {
    case "requesting": {
      const metaParts: string[] = [];
      if (activity.payloadBytes > 0) metaParts.push(formatPayloadBytes(activity.payloadBytes));
      if (activity.estTokens > 0) metaParts.push(`约 ${tokensText(activity.estTokens)}`);
      return {
        what: "model",
        tone: "normal",
        label: "等待模型首包",
        meta: metaParts.length > 0 ? `（${metaParts.join(" · ")}）` : null,
        sinceMs: activity.sinceMs,
        timerKind: "elapsed",
        timeoutS: activity.timeoutS,
      };
    }
    case "thinking":
      return {
        what: "model",
        tone: "normal",
        // step === 0 仅来自旧脚本兜底（无 core activity）；真实 core（step >= 1）无思维流时如实告知
        label: activity.hasStream || activity.step === 0 ? "正在思考" : "等待模型推理（当前通道不返回思维流）",
        meta: null,
        sinceMs: activity.sinceMs,
        timerKind: "elapsed",
      };
    case "streaming":
      return {
        what: "model",
        tone: "normal",
        label: "正在输出正文",
        meta: null,
        sinceMs: activity.sinceMs,
        timerKind: "elapsed",
      };
    case "tools": {
      let sinceMs = activity.sinceMs;
      for (const item of activity.active) {
        if (item.startedMs > 0 && item.startedMs < sinceMs) sinceMs = item.startedMs;
      }
      return {
        what: "tool",
        tone: "normal",
        label: summarizeActiveTools(activity.active),
        meta: null,
        sinceMs,
        timerKind: "elapsed",
      };
    }
    case "retrying": {
      const actionLabel = RETRY_ACTION_LABEL[activity.action] ?? "重试";
      const reason = truncateText(activity.reason, 80);
      const reasonPart = reason !== "" ? `（${reason}）` : "";
      return {
        what: "model",
        tone: "warn",
        label: `请求失败${reasonPart}，正在第 ${String(activity.attempt)}/${String(activity.maxAttempts)} 次${actionLabel}`,
        meta: null,
        sinceMs: activity.sinceMs,
        timerKind: "countdown",
        delayS: activity.delayS,
      };
    }
    case "compacting": {
      const reasonLabel = COMPACT_REASON_LABEL[activity.reason] ?? activity.reason;
      return {
        what: "model",
        tone: "normal",
        label: reasonLabel !== "" ? `正在压缩上下文（${reasonLabel}）…` : "正在压缩上下文…",
        meta: null,
        sinceMs: activity.sinceMs,
        timerKind: "elapsed",
      };
    }
    case "wrapup":
      return {
        what: "model",
        tone: "normal",
        label: "正在整理收尾总结…",
        meta: null,
        sinceMs: activity.sinceMs,
        timerKind: "elapsed",
      };
  }
}

export interface CompactSuggestion {
  kind: "high" | "overflow";
  /** 当前建议所对应的稳定键（供单次关闭去重，不跨回合吞掉新提醒） */
  key: string;
  text: string;
}

const OVERFLOW_HINT_RE = /(context|上下文|溢出|overflow|超时|timeout|过长|载荷)/i;

/**
 * D4A：非阻塞 `/compact` 建议判定（保持 `auto_trigger: false`，把压缩决策权交给人）。
 * - 上一回合因溢出/超时失败结束 → `overflow`；
 * - 最近一次真实测得的上下文占用达到工作预算软线 `min(ctxWindow * 0.65, 180k)` → `high`。
 */
export function compactSuggestion(reading: ContextReading | null, rows: readonly ConvRow[]): CompactSuggestion | null {
  // 先查末尾回合是否刚因溢出/超时异常中止，并提取稳定回合锚点（不依赖 rows.length，避免空闲期插入 notice 导致已关闭建议条复活）
  let turnAnchorAt = 0;
  for (let i = rows.length - 1; i >= 0; i -= 1) {
    const r = rows[i];
    if (r.k === "user") {
      if (turnAnchorAt === 0) turnAnchorAt = r.at;
      break;
    }
    if (r.k === "footer") {
      turnAnchorAt = r.at;
      if (r.stopped === "compacted") return null;
      if (r.stopped === "error") {
        for (let j = i - 1; j >= 0; j -= 1) {
          const prev = rows[j];
          if (prev.k === "user" || prev.k === "footer") break;
          if (
            prev.k === "notice" &&
            (prev.code === "context_guard" || (prev.code === "turn_failed" && OVERFLOW_HINT_RE.test(prev.text)))
          ) {
            return {
              kind: "overflow",
              key: `overflow:${String(r.at)}`,
              text: "上一回合因上下文过大或请求超时中断，建议先执行 /compact 压缩早期对话后再继续。",
            };
          }
        }
      }
      break;
    }
  }
  if (reading === null || reading.previous) return null;
  if (reading.tokens !== null) {
    const soft = reading.ctxWindow
      ? Math.min(Math.round(reading.ctxWindow * COMPACT_SUGGEST_WINDOW_RATIO), COMPACT_SUGGEST_TOKENS_CAP)
      : COMPACT_SUGGEST_TOKENS_CAP;
    if (reading.tokens >= soft) {
      const label = contextText(reading) ?? tokensText(reading.tokens);
      return {
        kind: "high",
        key: `high:${String(reading.tokens)}:${String(turnAnchorAt)}`,
        text: `${label}，已达到推荐工作上限，建议执行 /compact 压缩以保持响应速度。`,
      };
    }
  } else if (reading.chars !== null && reading.chars >= COMPACT_SUGGEST_TOKENS_CAP) {
    const label = contextText(reading) ?? "";
    return {
      kind: "high",
      key: `high-chars:${String(reading.chars)}:${String(turnAnchorAt)}`,
      text: `${label}，上下文偏长，建议执行 /compact 压缩以保持响应速度。`,
    };
  }
  return null;
}
