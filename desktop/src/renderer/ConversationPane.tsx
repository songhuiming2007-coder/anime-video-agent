// Spec 10 §2.3 / §4.3：对话流（foldConv 的行）。纯展示，不含任何答复/发送类方法名（TG-4′/TG-10/TG-16）。
// D46 修订（人 2026-10-08）：助手回复（answer/wrapup）与思考块渲染 Markdown，渲染器关掉链接与图片（ChatMarkdown，H-3 前提仍成立）；
// 卡片、本地说明、工具原文仍是纯文本。失败调用的 observation 逐字、不截断，默认收起（紧凑态先露出 1–2 行错误摘要）。
// D173（2A / 3A / 4A，对齐 Pi Agent 1.7.0）：取消成功回合自动整块折叠与连续 bash 的二次折叠壳；
// 常规回合（工具 ≤ 6）全量扁平直出，超长回合（> 6）仅收拢早期连续成功步骤为按类计数折条；
// 工具块附带受控结果元信息与紧凑预览，思考块流式展开、定型自动收拢，支持点击与 Ctrl+O / Ctrl+T 全局切换。
import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { cardParts, cardPhrase, type ClaimsReason, type ContextReading, type ConvRow, type ThinkingRow, type ToolRow } from "../shared/convFold";
import type { ConvActivity } from "../shared/convFrames";
import { stringifyLossless } from "../shared/losslessJson";
import type { ConvPhase } from "../shared/protocol";
import {
  collapsedLabel,
  compactPreview,
  compactSuggestion,
  durText,
  firstLine,
  formatActivity,
  handoffTickets,
  mainText,
  REQUESTING_SLOW_HINT_SECS,
  statusWord,
  subText,
  thinkingCharsText,
  thinkingHeadline,
  toolArgEntries,
  toolCategory,
  toolRowTitle,
  toolStatus,
  turnSegments,
  type Segment,
  type TimelineItem,
} from "../shared/toolView";
import { MAX_QUOTES_PER_MESSAGE, normalizeQuoteText, parseQuotedMessage } from "../shared/quoteFormat";
import type { MediaRoot } from "../shared/mediaUrl";
import { countUniqueImages, formatBoxPercent, shortImageName } from "../shared/regionComments";
import { CopyButton } from "./copy";
import { FloatingAnchor, type VirtualRect } from "./floating";
import { Icon, type IconName } from "./icons";
import { Collapsible, Disclosure, MOTION_EXIT, prefersReducedMotion, usePresence } from "./motion";
import { ChatMarkdown } from "./PreviewPane";

/** 离底部不超过这么多像素就算「人在看最新」：新行到来时跟到底；人往上翻了就不打扰（D39 S2） */
const STICK_PX = 48;
/** 往上翻超过这么多像素时浮出「回到底部」胶囊 */
const JUMP_PX = 240;

const CATEGORY_ICON: Readonly<Record<string, IconName>> = {
  终端: "terminal",
  读取: "file",
  写入: "pen",
  流水线: "stack",
  搜索: "search",
  网页: "globe",
  素材: "image",
};

type Opens = { get: (key: string, dflt: boolean) => boolean; toggle: (key: string, current: boolean) => void };

function rowAnimKey(r: ConvRow, index: number): string {
  if (r.k === "tool") return `tool:${r.id}`;
  if (r.k === "thinking") return `think:${r.id}`;
  if (r.k === "card") return `card:${r.requestId}`;
  return `${r.k}:${index}:${r.at}`;
}

function tailSignature(rows: readonly ConvRow[]): string {
  const n = rows.length;
  if (n === 0) return "0";
  const last = rows[n - 1];
  switch (last.k) {
    case "assistant":
      return `${n}:a:${last.text.length}:${last.state === "streaming" ? 1 : 0}`;
    case "thinking":
      return `${n}:th:${last.id}:${last.text.length}:${last.state === "streaming" ? 1 : 0}`;
    case "tool":
      return `${n}:t:${last.id}:${String(last.ok)}:${last.logs.length}`;
    case "card":
      return `${n}:c:${last.requestId}:${last.status}`;
    case "user":
      return `${n}:u:${last.text.length}`;
    case "notice":
      return `${n}:n:${last.code}:${last.text.length}`;
    default:
      return `${n}:${last.k}:${last.at}`;
  }
}

/**
 * D82（人选 C）：输入框上方的工单提示条。本会话开过的每张工单一条，一步复制交接文本。
 * 只取本会话的工具行（帧里的 handoff），不读工单文件。
 */
export function HandoffStrip({ rows }: { rows: ConvRow[] }) {
  const [dismissed, setDismissed] = useState<ReadonlySet<string>>(() => new Set());
  const tickets = handoffTickets(rows).filter((t) => !dismissed.has(`t:${t.id}`));
  // D159：启动期的工单提醒（notice：ticket_fixed）也归到这里——它本来就是说工单的事，不该在对话流里占行
  const notes = rows.filter(
    (r): r is Extract<ConvRow, { k: "notice" }> =>
      r.k === "notice" && r.code === "ticket_fixed" && !dismissed.has(`n:${r.at}:${r.text}`),
  );
  const hasItems = tickets.length > 0 || notes.length > 0;
  const dismiss = (key: string) =>
    setDismissed((prev) => {
      const next = new Set(prev);
      next.add(key);
      return next;
    });
  return (
    <Disclosure open={hasItems} keepLastContent>
      {hasItems && (
        <div className="conv-handoff" data-testid="handoff-strip">
          {notes.map((n) => {
            const key = `n:${n.at}:${n.text}`;
            return (
              <div key={key} className="conv-handoff-row ui-card-enter" data-testid="handoff-note">
                <Icon name={n.level === "error" ? "alert" : "info"} size="sm" />
                <span className="conv-handoff-text">{n.text}</span>
                <button
                  type="button"
                  className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon"
                  aria-label="关闭提醒"
                  onClick={() => dismiss(key)}
                >
                  <Icon name="close" size="sm" />
                </button>
              </div>
            );
          })}
          {tickets.map((t) => {
            const key = `t:${t.id}`;
            return (
              <div key={t.id} className="conv-handoff-row ui-card-enter" data-ticket={t.id}>
                <span>本会话开了工单</span>
                <span className="conv-handoff-id">{t.id}</span>
                <span>（待修）</span>
                <span className="spacer" />
                <CopyButton text={t.handoff} label="复制给 coding agent" testId="handoff-strip-copy" />
                <button
                  type="button"
                  className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon"
                  aria-label="隐藏该工单提示"
                  onClick={() => dismiss(key)}
                >
                  <Icon name="close" size="sm" />
                </button>
              </div>
            );
          })}
        </div>
      )}
    </Disclosure>
  );
}

/**
 * D4A：非阻塞 `/compact` 建议条（保持 `auto_trigger: false`，不自动触发破坏性压缩）。
 * 回合末上下文达到工作预算软线或因溢出/超时中断时浮出，点击只预填 `/compact` 到输入框由人确认发送。
 */
export function CompactSuggestStrip({
  phase,
  reading,
  rows,
  onCompact,
}: {
  phase: ConvPhase;
  reading: ContextReading | null;
  rows: readonly ConvRow[];
  onCompact: () => void;
}) {
  const [dismissed, setDismissed] = useState<ReadonlySet<string>>(() => new Set());
  const suggestion = phase === "idle" ? compactSuggestion(reading, rows) : null;
  const visible = suggestion !== null && !dismissed.has(suggestion.key);
  const dismiss = (key: string) =>
    setDismissed((prev) => {
      const next = new Set(prev);
      next.add(key);
      return next;
    });
  return (
    <Disclosure open={visible} keepLastContent>
      {visible && suggestion !== null && (
        <div className="conv-compact-suggest ui-card-enter" data-testid="compact-suggest" data-kind={suggestion.kind} role="note">
          <Icon name="alert" size="sm" />
          <span className="conv-compact-suggest-text">{suggestion.text}</span>
          <button type="button" className="ui-btn ui-btn--sm" data-testid="compact-suggest-btn" onClick={onCompact}>
            填入 /compact
          </button>
          <button
            type="button"
            className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon"
            aria-label="关闭建议"
            onClick={() => dismiss(suggestion.key)}
          >
            <Icon name="close" size="sm" />
          </button>
        </div>
      )}
    </Disclosure>
  );
}

/**
 * running：回合在跑；awaiting：有待人答复的卡（这时该看的是待答区，末尾不放指示行）。
 * toolsExpanded（Ctrl+O）：全局切换工具详情与早期收拢条的默认展开态；
 * thinkingExpanded（Ctrl+T）：全局切换定型思考块的常驻展开态。
 * `cards`：D80 R6（人选方案 C）待答的请求卡，挂在对话流末尾（由 App 传入——本组件不含任何答复方法，TG-4′）。
 */
const EMPTY_OPENED: Readonly<Record<string, boolean>> = {};

/** 判断当前是否存在非折叠选区（O(1) 零布局读取，供滚动/resize 守卫复用，支持选区滚出再滚回重新浮现）。 */
function hasNonCollapsedSelection(): boolean {
  const sel = window.getSelection();
  return Boolean(sel && !sel.isCollapsed && sel.rangeCount > 0);
}

/** 仅解析当前单条可引用助手回复内的有效 Range（供选区读取与轻量几何追踪共用）。 */
function resolveAssistantRange(streamEl: HTMLElement): { sel: Selection; range: Range } | null {
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || sel.rangeCount === 0) return null;
  const range = sel.getRangeAt(0);
  const startEl = range.startContainer.nodeType === Node.ELEMENT_NODE ? (range.startContainer as Element) : range.startContainer.parentElement;
  const endEl = range.endContainer.nodeType === Node.ELEMENT_NODE ? (range.endContainer as Element) : range.endContainer.parentElement;
  if (!startEl || !endEl) return null;

  const startBox = startEl.closest('[data-quotable-assistant="1"]');
  if (!startBox || !streamEl.contains(startBox)) return null;
  let endBox = endEl.closest('[data-quotable-assistant="1"]');
  let effectiveRange: Range = range;
  if (endBox !== startBox) {
    // Chromium 三击末段 <p> 时常把 range.endContainer 落到下一个兄弟容器 offset 0；
    // 仅当 endOffset === 0 且 startBox 末尾到 endContainer 之间不含任何文本时，收缩用于几何定位的 effectiveRange。
    if (range.endOffset === 0) {
      try {
        const tail = document.createRange();
        tail.setStart(startBox, startBox.childNodes.length);
        tail.setEnd(range.endContainer, 0);
        if (tail.toString().trim() === "") {
          endBox = startBox;
          const shrunk = range.cloneRange();
          shrunk.setEnd(startBox, startBox.childNodes.length);
          effectiveRange = shrunk;
        }
      } catch {
        // range 端点顺序异常时回落拒收
      }
    }
  }
  if (endBox !== startBox) return null;

  const startBtn = startEl.closest("button");
  if (startBtn && startBtn === endEl.closest("button")) return null;
  return { sel, range: effectiveRange };
}

/** 从 Range 与对话流视口计算裁切后的虚拟锚点矩形；滚出视口或容器隐藏时返回 null（零字符串提取开销）。 */
function rangeToVisibleRect(effectiveRange: Range, streamEl: HTMLElement): VirtualRect | null {
  let rawRect = effectiveRange.getBoundingClientRect();
  if (rawRect.width === 0 && rawRect.height === 0) {
    const rects = effectiveRange.getClientRects();
    let found: DOMRect | null = null;
    for (let i = 0; i < rects.length; i += 1) {
      const r = rects[i];
      if (r.width > 0 || r.height > 0) {
        found = r;
        break;
      }
    }
    if (!found) return null;
    rawRect = found;
  }

  const streamRect = streamEl.getBoundingClientRect();
  if (streamRect.width <= 0 || streamRect.height <= 0) return null;
  // 选区完全滚出对话流可见视口时隐藏浮动操作条，避免飘出容器
  if (rawRect.bottom <= streamRect.top + 4 || rawRect.top >= streamRect.bottom - 4) return null;
  if (rawRect.right <= streamRect.left + 4 || rawRect.left >= streamRect.right - 4) return null;

  const top = Math.max(rawRect.top, streamRect.top);
  const bottom = Math.min(rawRect.bottom, streamRect.bottom);
  const left = Math.max(rawRect.left, streamRect.left);
  const right = Math.min(rawRect.right, streamRect.right);
  if (bottom <= top || right <= left) return null;
  return { top, left, right, bottom, width: right - left, height: bottom - top };
}

/** 轻量读取当前助手选区的可视矩形（供 FloatingAnchor autoUpdate 每帧追踪，不调 sel.toString()）。 */
function readAssistantSelectionRect(streamEl: HTMLElement): VirtualRect | null {
  const resolved = resolveAssistantRange(streamEl);
  if (!resolved) return null;
  return rangeToVisibleRect(resolved.range, streamEl);
}

/** 读取当前位于单条可引用助手回复内、且在对话流视口可见的文本选区。 */
function readAssistantSelection(streamEl: HTMLElement): { text: string; rect: VirtualRect } | null {
  const resolved = resolveAssistantRange(streamEl);
  if (!resolved) return null;
  // 必须用 Selection.toString() 而非 Range.toString()：前者尊重 CSS user-select:none（自动剔除代码块「复制」按钮）并保留块级/表格换行
  const text = normalizeQuoteText(resolved.sel.toString());
  if (text === "") return null;
  const rect = rangeToVisibleRect(resolved.range, streamEl);
  if (!rect) return null;
  return { text, rect };
}

export function ConversationPane({
  rows,
  lead,
  cards,
  running = false,
  activity = null,
  awaiting = false,
  toolsExpanded = false,
  thinkingExpanded = false,
  sessionGen = "",
  quoteCount = 0,
  onQuote,
  onOpenImage,
}: {
  rows: ConvRow[];
  lead?: ReactNode;
  cards?: ReactNode;
  running?: boolean;
  /** 单一权威运行态（来自 core `t: "activity"`，不靠 rows 末行猜测） */
  activity?: ConvActivity | null;
  awaiting?: boolean;
  toolsExpanded?: boolean;
  thinkingExpanded?: boolean;
  sessionGen?: string;
  /** 当前会话输入框已挂载的引用段数，用于达到上限时给出明确状态而非静默吞掉 */
  quoteCount?: number;
  /** 用户在助手回复中选中文本并点击「引用」时回调（只更新输入框引用草稿，不直接发送） */
  onQuote?: (text: string) => void;
  /** 点击用户批注气泡里的图片名时在右侧预览区打开该图片 */
  onOpenImage?: (root: MediaRoot, rel: string) => void;
}) {
  const ref = useRef<HTMLDivElement | null>(null);
  const stick = useRef(true);
  const jumpingRef = useRef(false);
  const jumpTimerRef = useRef<number | null>(null);
  const prevSigRef = useRef(tailSignature(rows));
  const [showJump, setShowJump] = useState(false);
  const [hasUnread, setHasUnread] = useState(false);
  const [quoteSel, setQuoteSel] = useState<{ text: string; rect: VirtualRect } | null>(null);
  const quoteSelRef = useRef(quoteSel);
  quoteSelRef.current = quoteSel;
  const selectingRef = useRef(false);
  const quoteRafRef = useRef<number | null>(null);
  // D80（R3 ④）：只有本次挂载之后才到达的行播入场；历史恢复、切会话重挂时已在的行不播（App 以 convKey 为 key 重挂）
  const mountedAt = useRef(Date.now());
  // 已完成首帧播入场的可折叠子行不再在重新展开 Disclosure 时重复播放滑入动画
  const playedInnerRef = useRef<Set<string>>(new Set());
  // D173（P2-3 / 二轮 P2-2）：按 sessionGen 分桶存储单项展开覆盖，同期切会话同步生效（零 1 帧闪烁），
  // 并同步推进 mountedAt 避免切回已看过的活会话时整屏重播入场动画
  const [openedState, setOpenedState] = useState<{ gen: string; map: Readonly<Record<string, boolean>> }>(() => ({
    gen: sessionGen,
    map: {},
  }));
  const opened = openedState.gen === sessionGen ? openedState.map : EMPTY_OPENED;
  const setOpened = useCallback(
    (updater: (prev: Readonly<Record<string, boolean>>) => Readonly<Record<string, boolean>>) => {
      setOpenedState((s) => ({ gen: sessionGen, map: updater(s.gen === sessionGen ? s.map : EMPTY_OPENED) }));
    },
    [sessionGen],
  );
  const prevGenRef = useRef(sessionGen);
  if (prevGenRef.current !== sessionGen) {
    const hadSession = prevGenRef.current !== "";
    prevGenRef.current = sessionGen;
    if (hadSession) {
      playedInnerRef.current.clear();
      if (rows.length > 0) mountedAt.current = Date.now();
    }
  }
  const jump = usePresence(showJump, MOTION_EXIT);

  const syncSelection = useCallback(() => {
    if (!onQuote) {
      setQuoteSel(null);
      return;
    }
    const el = ref.current;
    if (!el) {
      setQuoteSel(null);
      return;
    }
    const next = readAssistantSelection(el);
    setQuoteSel((prev) => {
      if (next === null) return prev === null ? prev : null;
      if (
        prev !== null &&
        prev.text === next.text &&
        Math.abs(prev.rect.top - next.rect.top) < 0.5 &&
        Math.abs(prev.rect.left - next.rect.left) < 0.5 &&
        Math.abs(prev.rect.width - next.rect.width) < 0.5 &&
        Math.abs(prev.rect.height - next.rect.height) < 0.5
      ) {
        return prev;
      }
      return next;
    });
  }, [onQuote]);

  const scheduleSyncSelection = useCallback(() => {
    if (quoteRafRef.current !== null) window.cancelAnimationFrame(quoteRafRef.current);
    quoteRafRef.current = window.requestAnimationFrame(() => {
      quoteRafRef.current = null;
      syncSelection();
    });
  }, [syncSelection]);

  useEffect(() => {
    setQuoteSel(null);
  }, [sessionGen]);

  // Ctrl+O / Ctrl+T 展开或收起上方折叠块可能把选区顶出或拉回视口，同步更新浮动引用条可见性
  useEffect(() => {
    if (!onQuote) return;
    if (hasNonCollapsedSelection() || quoteSelRef.current !== null) scheduleSyncSelection();
  }, [onQuote, toolsExpanded, thinkingExpanded, rows.length, scheduleSyncSelection]);

  useEffect(() => {
    if (!onQuote) {
      setQuoteSel(null);
      return;
    }
    const onSelectionChange = () => {
      if (!selectingRef.current) scheduleSyncSelection();
    };
    const onPointerUp = () => {
      if (!selectingRef.current) return;
      selectingRef.current = false;
      scheduleSyncSelection();
    };
    const onResize = () => {
      if (hasNonCollapsedSelection() || quoteSelRef.current !== null) scheduleSyncSelection();
    };
    const onResetSelect = () => {
      if (!selectingRef.current) return;
      selectingRef.current = false;
      scheduleSyncSelection();
    };
    const streamEl = ref.current;
    const ro = streamEl ? new ResizeObserver(onResize) : null;
    if (ro && streamEl) ro.observe(streamEl);
    document.addEventListener("selectionchange", onSelectionChange);
    document.addEventListener("contextmenu", onResetSelect);
    window.addEventListener("pointerup", onPointerUp);
    window.addEventListener("pointercancel", onPointerUp);
    window.addEventListener("blur", onResetSelect);
    window.addEventListener("resize", onResize);
    return () => {
      ro?.disconnect();
      document.removeEventListener("selectionchange", onSelectionChange);
      document.removeEventListener("contextmenu", onResetSelect);
      window.removeEventListener("pointerup", onPointerUp);
      window.removeEventListener("pointercancel", onPointerUp);
      window.removeEventListener("blur", onResetSelect);
      window.removeEventListener("resize", onResize);
      if (quoteRafRef.current !== null) {
        window.cancelAnimationFrame(quoteRafRef.current);
        quoteRafRef.current = null;
      }
    };
  }, [onQuote, scheduleSyncSelection]);

  // D173（对齐 Pi setToolsExpanded / setHideThinkingBlock）：全局快捷键切换时清掉对应单项覆盖，确保一键全展开/全收起
  const prevToolsExpanded = useRef(toolsExpanded);
  useEffect(() => {
    if (prevToolsExpanded.current === toolsExpanded) return;
    prevToolsExpanded.current = toolsExpanded;
    setOpened((prev) => {
      const next: Record<string, boolean> = {};
      for (const [k, v] of Object.entries(prev)) {
        if (!k.startsWith("tool:") && !k.startsWith("col:")) next[k] = v;
      }
      return next;
    });
  }, [toolsExpanded, setOpened]);

  const prevThinkingExpanded = useRef(thinkingExpanded);
  useEffect(() => {
    if (prevThinkingExpanded.current === thinkingExpanded) return;
    prevThinkingExpanded.current = thinkingExpanded;
    setOpened((prev) => {
      const next: Record<string, boolean> = {};
      for (const [k, v] of Object.entries(prev)) {
        if (!k.startsWith("think:")) next[k] = v;
      }
      return next;
    });
  }, [thinkingExpanded, setOpened]);

  const cancelJump = (restorePill = false) => {
    if (!jumpingRef.current) return;
    jumpingRef.current = false;
    if (jumpTimerRef.current !== null) {
      window.clearTimeout(jumpTimerRef.current);
      jumpTimerRef.current = null;
    }
    if (restorePill) {
      const el = ref.current;
      if (el && el.scrollHeight - el.scrollTop - el.clientHeight > JUMP_PX) {
        setShowJump(true);
      }
    }
  };

  const finishJump = () => {
    if (!jumpingRef.current) return;
    jumpingRef.current = false;
    if (jumpTimerRef.current !== null) {
      window.clearTimeout(jumpTimerRef.current);
      jumpTimerRef.current = null;
    }
    const el = ref.current;
    if (!el) return;
    el.scrollTop = el.scrollHeight;
    stick.current = true;
    setHasUnread(false);
    setShowJump(false);
  };

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const onScrollEnd = () => finishJump();
    el.addEventListener("scrollend", onScrollEnd);
    return () => {
      el.removeEventListener("scrollend", onScrollEnd);
      if (jumpTimerRef.current !== null) {
        window.clearTimeout(jumpTimerRef.current);
        jumpTimerRef.current = null;
      }
    };
  }, []);

  // 仅在对话内容或状态变化时跟到底（不随回到底部按钮的滚动状态重跑）；有卡片待答时不跟，由卡片自行入视野
  useLayoutEffect(() => {
    const el = ref.current;
    if (el && stick.current && !awaiting && !jumpingRef.current) el.scrollTop = el.scrollHeight;
  }, [rows, cards, running, awaiting, activity]);

  const sig = tailSignature(rows);
  useEffect(() => {
    if (sig !== prevSigRef.current && rows.length > 0 && !stick.current) {
      setHasUnread(true);
    }
    prevSigRef.current = sig;
  }, [sig, rows.length]);

  const markPlayed = useCallback((key: string) => {
    playedInnerRef.current.add(key);
  }, []);

  // 缓存消息树：滚动切出「回到底部」胶囊时跳过整条长对话（100+ 行 Markdown）的无谓重渲染
  const body = useMemo(() => {
    const opens: Opens = {
      get: (key, dflt) => opened[key] ?? dflt,
      toggle: (key, current) => setOpened((o) => ({ ...o, [key]: !current })),
    };
    const fresh = (r: ConvRow, key?: string) => {
      if (("hist" in r && r.hist) || r.at < mountedAt.current) return false;
      if (key !== undefined && playedInnerRef.current.has(key)) return false;
      return true;
    };
    const segments = turnSegments(rows, running);
    const showActivity =
      !awaiting &&
      activity !== null &&
      activity.phase !== "awaiting_human" &&
      (running || activity.phase === "compacting");
    const activityPlaced = segments.some((s) => s.k === "turn" && s.running);
    return (
      <>
        {segments.map((seg) =>
          seg.k === "loose" ? (
            <RowView
              key={seg.index}
              rows={rows}
              index={seg.index}
              running={running}
              fresh={fresh}
              markPlayed={markPlayed}
              opens={opens}
              toolsExpanded={toolsExpanded}
              thinkingExpanded={thinkingExpanded}
              onOpenImage={onOpenImage}
            />
          ) : (
            <Turn
              key={seg.key}
              seg={seg}
              rows={rows}
              fresh={fresh}
              markPlayed={markPlayed}
              opens={opens}
              toolsExpanded={toolsExpanded}
              thinkingExpanded={thinkingExpanded}
              onOpenImage={onOpenImage}
              activity={showActivity && seg.running ? <Activity activity={activity} /> : null}
            />
          ),
        )}
        {showActivity && !activityPlaced && <Activity activity={activity} />}
      </>
    );
  }, [rows, running, activity, awaiting, opened, setOpened, markPlayed, toolsExpanded, thinkingExpanded, onOpenImage]);

  return (
    <div className="conv-stream-wrap">
      <div
        className="conv-stream"
        data-testid="conv-stream"
        data-tools-expanded={toolsExpanded ? "1" : "0"}
        data-thinking-expanded={thinkingExpanded ? "1" : "0"}
        data-user-scrolled={showJump ? "1" : "0"}
        ref={ref}
        onWheel={() => cancelJump(true)}
        onPointerDown={(e) => {
          cancelJump(true);
          if (onQuote && e.button === 0) {
            selectingRef.current = true;
            if (quoteSelRef.current !== null) setQuoteSel(null);
          }
        }}
        onTouchStart={() => cancelJump(true)}
        onKeyDown={(e) => {
          if (e.key === "ArrowUp" || e.key === "PageUp" || e.key === "Home") cancelJump(true);
        }}
        onKeyUp={() => {
          if (onQuote) scheduleSyncSelection();
        }}
        onScroll={(e) => {
          const el = e.currentTarget;
          const gap = el.scrollHeight - el.scrollTop - el.clientHeight;
          const atBottom = gap <= STICK_PX;
          if (atBottom) {
            cancelJump();
            stick.current = true;
            setHasUnread(false);
            setShowJump(false);
          } else if (!jumpingRef.current) {
            stick.current = false;
            setShowJump(gap > JUMP_PX);
          }
          if (onQuote && (hasNonCollapsedSelection() || quoteSelRef.current !== null)) scheduleSyncSelection();
        }}
      >
        {lead}
        {body}
        {cards}
      </div>
      {jump.mounted && (
        <div ref={jump.ref} className="conv-jump-wrap" data-status={jump.status}>
          <button
            type="button"
            className="ui-btn ui-btn--sm conv-jump-btn"
            data-testid="conv-jump-bottom"
            data-unread={hasUnread ? "1" : "0"}
            onClick={() => {
              const el = ref.current;
              setShowJump(false);
              setHasUnread(false);
              if (!el) return;
              if (prefersReducedMotion()) {
                cancelJump();
                stick.current = true;
                el.scrollTop = el.scrollHeight;
              } else {
                jumpingRef.current = true;
                if (jumpTimerRef.current !== null) window.clearTimeout(jumpTimerRef.current);
                jumpTimerRef.current = window.setTimeout(finishJump, 1200);
                el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
              }
            }}
          >
            <Icon name="arrow-down" size="sm" />
            {hasUnread ? "有新消息 · 回到底部" : "回到底部"}
          </button>
        </div>
      )}
      {onQuote && (
        <FloatingAnchor
          open={quoteSel !== null}
          anchorRect={quoteSel?.rect ?? null}
          getAnchorRect={() => (ref.current ? readAssistantSelectionRect(ref.current) : null)}
          contextElement={ref.current}
          onOpenChange={(next) => {
            if (!next) setQuoteSel(null);
          }}
          placement="top"
          offsetPx={8}
          role="dialog"
          manageFocus={false}
          className="conv-quote-bar"
          testId="conv-quote-bar"
          ariaLabel="引用选中内容"
        >
          <button
            type="button"
            className="ui-btn ui-btn--ghost ui-btn--sm conv-quote-btn"
            data-testid="conv-quote-action"
            disabled={quoteCount >= MAX_QUOTES_PER_MESSAGE}
            title={quoteCount >= MAX_QUOTES_PER_MESSAGE ? `单条消息最多挂载 ${MAX_QUOTES_PER_MESSAGE} 段引用` : undefined}
            onMouseDown={(e) => e.preventDefault()}
            onClick={() => {
              if (quoteCount >= MAX_QUOTES_PER_MESSAGE) return;
              const picked = quoteSelRef.current;
              if (!picked) return;
              onQuote(picked.text);
              window.getSelection()?.removeAllRanges();
              setQuoteSel(null);
            }}
          >
            <Icon name="quote" size="sm" />
            {quoteCount >= MAX_QUOTES_PER_MESSAGE ? `已达上限 (${MAX_QUOTES_PER_MESSAGE})` : "引用"}
          </button>
        </FloatingAnchor>
      )}
    </div>
  );
}

/** 每秒走一次的时钟：只在叶节点启用，避免 1Hz tick 触发整段工具列表重渲染 */
function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [active]);
  return active ? now : Date.now();
}

function ElapsedSecs({ since, slowHintTimeoutS }: { since: number; slowHintTimeoutS?: number | null }) {
  const now = useNow(true);
  const secs = Math.max(0, Math.floor((now - since) / 1000));
  return (
    <>
      <span className="conv-activity-secs">· {secs} 秒</span>
      {slowHintTimeoutS !== undefined && secs >= REQUESTING_SLOW_HINT_SECS && (
        <span className="conv-activity-hint">
          {slowHintTimeoutS !== null
            ? `（首包超时上限 ${String(Math.round(slowHintTimeoutS))} 秒，可随时点击停止）`
            : "（响应较慢，可随时点击停止）"}
        </span>
      )}
    </>
  );
}

/** 对齐 Pi `RetryStatusIndicator`：退避等待期间每秒倒计时，归零后提示正在重发 */
function RetryCountdown({ since, delayS }: { since: number; delayS: number }) {
  const now = useNow(true);
  const elapsed = Math.max(0, (now - since) / 1000);
  const remain = Math.max(0, Math.ceil(delayS - elapsed));
  return <span className="conv-activity-secs">{remain > 0 ? `，${String(remain)} 秒后重发…` : "，正在重发…"}</span>;
}

function Turn({
  seg,
  rows,
  fresh,
  markPlayed,
  opens,
  toolsExpanded,
  thinkingExpanded,
  onOpenImage,
  activity,
}: {
  seg: Extract<Segment, { k: "turn" }>;
  rows: ConvRow[];
  fresh: (r: ConvRow, key?: string) => boolean;
  markPlayed: (key: string) => void;
  opens: Opens;
  toolsExpanded: boolean;
  thinkingExpanded: boolean;
  onOpenImage?: (root: MediaRoot, rel: string) => void;
  activity: ReactNode;
}) {
  return (
    <div
      className="conv-turn"
      data-testid="conv-turn"
      data-outcome={seg.outcome}
      data-tools={String(seg.tools)}
    >
      <RowView
        rows={rows}
        index={seg.user}
        running={seg.running}
        fresh={fresh}
        markPlayed={markPlayed}
        opens={opens}
        toolsExpanded={toolsExpanded}
        thinkingExpanded={thinkingExpanded}
        onOpenImage={onOpenImage}
      />
      {seg.items.map((it) =>
        it.k === "row" ? (
          <RowView
            key={it.index}
            rows={rows}
            index={it.index}
            running={seg.running}
            fresh={fresh}
            markPlayed={markPlayed}
            opens={opens}
            toolsExpanded={toolsExpanded}
            thinkingExpanded={thinkingExpanded}
            onOpenImage={onOpenImage}
          />
        ) : (
          <CollapsedSteps
            key={it.key}
            item={it}
            rows={rows}
            turnRunning={seg.running}
            fresh={fresh}
            markPlayed={markPlayed}
            opens={opens}
            scope={seg.key}
            toolsExpanded={toolsExpanded}
            thinkingExpanded={thinkingExpanded}
            onOpenImage={onOpenImage}
          />
        ),
      )}
      {activity}
    </div>
  );
}

/** D173（2A）：超长回合（> 6 工具）早期连续成功步骤的按类计数收拢条；点击或 Ctrl+O 原地展开 */
function CollapsedSteps({
  item,
  rows,
  turnRunning,
  fresh,
  markPlayed,
  opens,
  scope,
  toolsExpanded,
  thinkingExpanded,
  onOpenImage,
}: {
  item: Extract<TimelineItem, { k: "collapsed" }>;
  rows: ConvRow[];
  turnRunning: boolean;
  fresh: (r: ConvRow, key?: string) => boolean;
  markPlayed: (key: string) => void;
  opens: Opens;
  scope: string;
  toolsExpanded: boolean;
  thinkingExpanded: boolean;
  onOpenImage?: (root: MediaRoot, rel: string) => void;
}) {
  const key = `col:${scope}/${item.key}`;
  const open = opens.get(key, toolsExpanded);
  return (
    <div
      className="conv-collapsed"
      data-testid="conv-collapsed"
      data-open={open ? "1" : "0"}
      data-count={String(item.toolCount)}
    >
      <button
        type="button"
        className="conv-collapsed-btn"
        data-testid="collapsed-toggle"
        aria-expanded={open}
        onClick={() => opens.toggle(key, open)}
      >
        <Icon name="stack" size="sm" />
        <span className="conv-collapsed-label">{collapsedLabel(item)}</span>
        <span className="conv-collapsed-action">{open ? "收起" : "展开"}</span>
        <span className="conv-chev" data-open={open ? "1" : "0"}>
          <Icon name="chevron-right" size="sm" />
        </span>
      </button>
      <Disclosure open={open}>
        {() => (
          <div className="conv-collapsed-body">
            {item.indices.map((i) => (
              <RowView
                key={i}
                rows={rows}
                index={i}
                running={turnRunning}
                fresh={fresh}
                markPlayed={markPlayed}
                opens={opens}
                toolsExpanded={toolsExpanded}
                thinkingExpanded={thinkingExpanded}
                onOpenImage={onOpenImage}
              />
            ))}
          </div>
        )}
      </Disclosure>
    </div>
  );
}

/** 行尾的展开箭头：鼠标点它与点摘要同效；键盘与读屏走摘要按钮（它带 aria-expanded），这里不进 Tab 序 */
function Chevron({ open, onToggle }: { open: boolean; onToggle: () => void }) {
  return (
    <button type="button" className="conv-chev conv-chev-btn" data-open={open ? "1" : "0"} tabIndex={-1} aria-hidden="true" onClick={onToggle}>
      <Icon name="chevron-right" size="sm" />
    </button>
  );
}

/** D173（4A）：模型思考块——流式生成期间默认展开，正文或工具开始后自动收拢为单行摘要；支持点击与 Ctrl+T 切换 */
const ThinkingBlock = memo(function ThinkingBlock({
  row,
  fresh,
  animKey,
  markPlayed,
  open,
  onToggle,
}: {
  row: ThinkingRow;
  fresh: boolean;
  animKey: string;
  markPlayed: (key: string) => void;
  open: boolean;
  onToggle: () => void;
}) {
  useEffect(() => {
    if (!fresh) return;
    const t = window.setTimeout(() => markPlayed(animKey), 280);
    return () => {
      window.clearTimeout(t);
    };
  }, [fresh, animKey, markPlayed]);

  const streaming = row.state === "streaming";
  const headline = thinkingHeadline(row.text);
  const chars = thinkingCharsText(row.text);

  return (
    <div
      className={`conv-think${fresh ? " conv-enter" : ""}`}
      data-testid="conv-row"
      data-kind="thinking"
      data-streaming={streaming ? "1" : "0"}
      data-open={open ? "1" : "0"}
      data-enter={fresh ? "1" : undefined}
    >
      <button
        type="button"
        className="conv-think-head"
        data-testid="thinking-toggle"
        aria-expanded={open}
        onClick={onToggle}
      >
        <Icon name="sparkles" size="sm" />
        <span className={`conv-think-label${streaming ? " conv-shimmer" : ""}`}>
          {streaming ? "正在思考" : "思考过程"}
        </span>
        {headline !== "" && (
          <span
            className="conv-think-headline"
            data-testid={open ? undefined : "thinking-headline"}
            data-hidden={open ? "1" : "0"}
            aria-hidden={open || undefined}
          >
            {headline}
          </span>
        )}
        <span className="conv-think-meta">{chars}</span>
        <span className="conv-chev" data-open={open ? "1" : "0"}>
          <Icon name="chevron-right" size="sm" />
        </span>
      </button>
      <Disclosure open={open}>
        {() => (
          <div className="conv-think-body conv-md" data-testid="thinking-body">
            <ChatMarkdown text={row.text} />
          </div>
        )}
      </Disclosure>
    </div>
  );
});

const ToolLine = memo(function ToolLine({
  row,
  turnRunning,
  fresh,
  animKey,
  markPlayed,
  open,
  onToggle,
}: {
  row: ToolRow;
  turnRunning: boolean;
  fresh: boolean;
  animKey: string;
  markPlayed: (key: string) => void;
  open: boolean;
  onToggle: () => void;
}) {
  // 等 240ms 入场动效播完后再记入 playedInnerRef，避免流式输出 ~50ms 后的下一帧重渲染把 .conv-enter 半途撤掉
  useEffect(() => {
    if (!fresh) return;
    const t = window.setTimeout(() => markPlayed(animKey), 280);
    return () => {
      window.clearTimeout(t);
    };
  }, [fresh, animKey, markPlayed]);
  const status = toolStatus(row, turnRunning);
  const prevStatusRef = useRef(status);
  const statusSwapped = prevStatusRef.current !== status;
  useEffect(() => {
    prevStatusRef.current = status;
  }, [status]);
  const cat = toolCategory(row.name);
  const running = status === "run";
  const lastLog = row.logs.length > 0 ? row.logs[row.logs.length - 1] : "";
  // R3 ③：执行中的流水线作业，次文本换成最新一行作业输出（滚动替换）；core 不发进度，进度条只来回扫光
  const ticker = running && row.name === "run_pipeline" && lastLog.trim() !== "";
  const sub = ticker ? lastLog : subText(row);
  const dur = durText(row.durationMs);
  const fail = status === "fail" ? firstLine(row.resultPreview ?? row.observation) : "";
  const rawPreview = compactPreview(row, turnRunning);
  const argEntries = open ? toolArgEntries(row) : [];
  return (
    <div
      className={`conv-tool-row${fresh ? " conv-enter" : ""}`}
      data-testid="conv-row"
      data-kind="tool"
      data-ok={row.ok === null ? "pending" : row.ok ? "ok" : "fail"}
      data-status={status}
      data-open={open ? "1" : "0"}
      data-duplicate={row.duplicate ? "1" : "0"}
      data-enter={fresh ? "1" : undefined}
    >
      <div className="conv-tool" title={toolRowTitle(row)}>
        <button type="button" className="conv-tool-head" data-testid="tool-toggle" aria-expanded={open} onClick={onToggle}>
          <Icon name={CATEGORY_ICON[cat] ?? "pulse"} size="sm" />
          <span className={`conv-tool-cat${running ? " conv-shimmer" : ""}`} data-testid={running ? "conv-tool-shimmer" : undefined}>
            {cat}
          </span>
          <span className="conv-tool-main">{mainText(row)}</span>
          {sub !== "" && (
            <span key={ticker ? lastLog : "sub"} className={`conv-tool-sub${ticker ? " conv-ticker" : ""}`}>
              {sub}
            </span>
          )}
          {running && row.name === "run_pipeline" && (
            <span className="conv-progress" aria-hidden="true">
              <span />
            </span>
          )}
        </button>
        {row.resultMeta !== null && (
          <span className="conv-tool-meta" data-testid="tool-meta" title={row.resultMeta}>
            {row.resultMeta}
          </span>
        )}
        {row.command !== null && !open && (
          <CopyButton text={row.command} label={<Icon name="copy" size="sm" />} ariaLabel="复制命令" testId="tool-copy" className="conv-tool-copy" />
        )}
        {/* D82（人选 C）：已开工单的工具行行尾「复制给 coding agent」，复制的是帧里的交接文本原文（core 模板生成） */}
        {row.handoff !== null && <CopyButton text={row.handoff} label="复制给 coding agent" testId="tool-handoff" className="conv-tool-handoff" />}
        {dur !== "" && <span className="conv-tool-dur">{dur}</span>}
        <span
          key={statusSwapped ? status : "init"}
          className={`conv-tool-status${statusSwapped ? " ui-fade-swap" : ""}`}
          data-st={status}
          title={fail !== "" ? fail : undefined}
          data-testid="tool-status"
        >
          {statusWord(row, status)}
        </span>
        <Chevron open={open} onToggle={onToggle} />
      </div>
      <Disclosure open={!open && rawPreview !== null} keepLastContent>
        {rawPreview !== null && (
          <div
            className={`conv-tool-preview${rawPreview.tone === "fail" ? " conv-tool-preview--fail" : ""}`}
            data-testid={!open ? "tool-preview" : undefined}
            data-tone={rawPreview.tone}
          >
            <pre className="conv-tool-preview-pre">{rawPreview.text}</pre>
            {rawPreview.truncated && (
              <button
                type="button"
                className="conv-tool-more"
                title="点击展开，或按 Ctrl+O 切换全部工具详情"
                onClick={onToggle}
              >
                展开更多
              </button>
            )}
          </div>
        )}
      </Disclosure>
      <Disclosure open={open}>
        {() => (
          <div className="conv-tool-detail">
            {row.command !== null ? (
              <div className="conv-tool-cmd">
                <code>{row.command}</code>
                <CopyButton text={row.command} label={<Icon name="copy" size="sm" />} ariaLabel="复制命令" testId="tool-detail-copy" />
              </div>
            ) : (
              <div className="conv-tool-lbl">
                {row.name}
                {row.summary !== "" ? ` · ${row.summary}` : ""}
                {row.resultMeta !== null ? ` · ${row.resultMeta}` : ""}
              </div>
            )}
            {argEntries.length > 0 && row.args !== null && (
              <div className="conv-tool-args-wrap" data-testid="tool-args">
                <div className="conv-tool-args-head">
                  <span className="conv-tool-lbl">调用参数（{argEntries.length}）</span>
                  <CopyButton
                    text={stringifyLossless(row.args, 2) ?? ""}
                    label="复制参数 JSON"
                    ariaLabel="复制参数 JSON"
                    testId="tool-args-copy"
                  />
                </div>
                <dl className="conv-tool-args">
                  {argEntries.map((entry) => (
                    <div className="conv-tool-arg" key={entry.key} data-testid="tool-arg-row" data-key={entry.key}>
                      <dt className="conv-tool-arg-k">{entry.key}</dt>
                      <dd className="conv-tool-arg-v">
                        {entry.multiline ? (
                          <pre className="conv-tool-arg-pre">{entry.text}</pre>
                        ) : (
                          <code className="conv-tool-arg-code">{entry.text}</code>
                        )}
                      </dd>
                    </div>
                  ))}
                </dl>
              </div>
            )}
            {row.resultPreview !== null && row.observation === null && (
              <div data-testid="tool-result-preview">
                <div className="conv-tool-lbl">结果摘要</div>
                <pre className="conv-tool-out">{row.resultPreview}</pre>
              </div>
            )}
            {row.logs.length > 0 && (
              <div data-testid="conv-logs">
                <div className="conv-tool-lbl">作业输出（末 {row.logs.length} 行）</div>
                <pre className="conv-tool-out">{row.logs.join("\n")}</pre>
              </div>
            )}
            {row.observation !== null && (
              // 非成功才有：逐字、不截断（S9-R1 判定由 core 给出；host 不解析）
              <div data-testid="conv-observation">
                <div className="conv-tool-lbl">模型看到的原文</div>
                <pre className="conv-obs">{row.observation}</pre>
              </div>
            )}
          </div>
        )}
      </Disclosure>
    </div>
  );
});

/** 单一权威运行态指示行：纯消费 core `t: "activity"`，零 `rows[last]` 猜测。 */
function Activity({ activity }: { activity: ConvActivity | null }) {
  const pres = formatActivity(activity);
  if (pres === null || activity === null) return null;
  const cls = pres.tone === "warn" ? "conv-activity conv-activity--warn ui-fade-swap" : "conv-activity ui-fade-swap";
  return (
    <div key={pres.what} className={cls} data-testid="conv-activity" data-what={pres.what} data-phase={activity.phase} role="status">
      {pres.tone === "warn" && <Icon name="alert" size="sm" />}
      <span className={pres.tone === "warn" ? "conv-activity-label" : "conv-shimmer"}>{pres.label}</span>
      {pres.meta !== null && <span className="conv-activity-meta">{pres.meta}</span>}
      {pres.timerKind === "countdown" ? (
        <RetryCountdown since={pres.sinceMs} delayS={pres.delayS ?? 0} />
      ) : (
        <ElapsedSecs
          since={pres.sinceMs}
          slowHintTimeoutS={activity.phase === "requesting" ? pres.timeoutS : undefined}
        />
      )}
    </div>
  );
}

function RowView({
  rows,
  index,
  running,
  fresh,
  markPlayed,
  opens,
  toolsExpanded,
  thinkingExpanded,
  onOpenImage,
}: {
  rows: ConvRow[];
  index: number;
  running: boolean;
  fresh: (r: ConvRow, key?: string) => boolean;
  markPlayed: (key: string) => void;
  opens: Opens;
  toolsExpanded: boolean;
  thinkingExpanded: boolean;
  onOpenImage?: (root: MediaRoot, rel: string) => void;
}) {
  const row = rows[index];
  if (row.k === "tool") {
    const key = `tool:${row.id}`;
    const open = opens.get(key, toolsExpanded);
    const animKey = rowAnimKey(row, index);
    return (
      <ToolLine
        row={row}
        turnRunning={running}
        fresh={fresh(row, animKey)}
        animKey={animKey}
        markPlayed={markPlayed}
        open={open}
        onToggle={() => opens.toggle(key, open)}
      />
    );
  }
  if (row.k === "thinking") {
    const key = `think:${row.id}`;
    const open = opens.get(key, row.state === "streaming" ? true : thinkingExpanded);
    const animKey = rowAnimKey(row, index);
    return (
      <ThinkingBlock
        row={row}
        fresh={fresh(row, animKey)}
        animKey={animKey}
        markPlayed={markPlayed}
        open={open}
        onToggle={() => opens.toggle(key, open)}
      />
    );
  }
  const cardOpen =
    row.k === "card" && row.status !== "open" && row.detail !== undefined
      ? opens.get(`card:${row.requestId}`, row.status === "rejected" && row.text.includes("我已参考你的建议"))
      : false;
  const toggleCard =
    row.k === "card" && row.status !== "open" && row.detail !== undefined
      ? () => opens.toggle(`card:${row.requestId}`, cardOpen)
      : undefined;
  const animKey = rowAnimKey(row, index);
  return (
    <Row
      row={row}
      fresh={fresh(row, animKey)}
      animKey={animKey}
      markPlayed={markPlayed}
      cardOpen={cardOpen}
      onToggleCard={toggleCard}
      onOpenImage={onOpenImage}
    />
  );
}

/** D80 R6.3：卡片结局的状态色——待批准用等待色、被拒用危险色，其余中性（语义色只给真实状态） */
const CARD_TONE: Readonly<Record<string, string>> = { open: "wait", approved: "ok-muted", rejected: "fail", voided: "ok-muted" };

/** D80 R5 → D173：回合末遥测默认显示短摘要（0 工具回合显式标「未调工具」徽标）；ⓘ 展开完整原文（字段一个不删，仍可选中复制） */
const Footer = memo(function Footer({
  text,
  brief,
  stopped,
  claims,
  claimsReason,
  llmCalls,
  toolCalls,
  enter,
}: {
  text: string;
  brief: string;
  stopped: string;
  claims: readonly string[];
  claimsReason?: ClaimsReason;
  llmCalls: number;
  toolCalls: number;
  enter: string;
}) {
  const [open, setOpen] = useState(false);
  const isCompactTurn = stopped === "compacted" || stopped === "not_compacted";
  const noTool = llmCalls > 0 && toolCalls === 0 && !isCompactTurn;
  const noToolPrefix = noTool && brief.startsWith("未调工具 · ");
  return (
    <>
      {claims.length > 0 && (
        // D105（人选 B）+ D54：回复下方单独一条警示，列出没有成功工具记录支撑的核查措辞；只提示，不拦截
        <div
          className={`conv-notice conv-notice--warn${enter}`}
          data-testid="unbacked-claims"
          data-reason={claimsReason ?? "no_tools"}
          role="note"
        >
          <Icon name="alert" size="sm" />
          <span>
            {claimsReason === "all_tools_failed"
              ? `本回合工具调用全部失败或未执行，没有任何成功的查证记录。回复里说的「${claims.join("」「")}」缺乏工具证实：指的是前几轮的查证就往上对照，否则按未核实看待。`
              : `本回合没有调用任何工具。回复里说的「${claims.join("」「")}」没有本回合的工具记录：指的是前几轮的查证就往上对照，否则按未核实看待。`}
          </span>
        </div>
      )}
      <div className={`conv-foot${enter}`} data-testid="conv-row" data-kind="footer" data-tools={String(toolCalls)}>
        <div className="conv-foot-line">
          <span className="conv-foot-brief" data-testid="footer-brief">
            {noToolPrefix ? (
              <>
                <span className="ui-badge conv-foot-notool" data-testid="footer-notool">未调工具</span>
                <span className="conv-foot-sep" aria-hidden="true"> · </span>
                <span>{brief.slice("未调工具 · ".length)}</span>
              </>
            ) : noTool && brief === "未调工具" ? (
              <span className="ui-badge conv-foot-notool" data-testid="footer-notool">未调工具</span>
            ) : (
              brief
            )}
          </span>
          <button type="button" className="conv-chev-btn conv-foot-more" data-testid="footer-more" aria-expanded={open} aria-label="完整遥测" title={text} onClick={() => setOpen((o) => !o)}>
            <Icon name="info" size="sm" />
          </button>
        </div>
        <Disclosure open={open}>{() => <div data-testid="footer-full">{text}</div>}</Disclosure>
      </div>
    </>
  );
});

/** 非工具/思考行。D80：只有实时到达的行挂入场标记（R3 ④）；播完后记入 playedInnerRef，避免折叠重展时重播 */
const Row = memo(function Row({
  row,
  fresh,
  animKey,
  markPlayed,
  cardOpen,
  onToggleCard,
  onOpenImage,
}: {
  row: Exclude<ConvRow, ToolRow | ThinkingRow>;
  fresh: boolean;
  animKey: string;
  markPlayed: (key: string) => void;
  cardOpen: boolean;
  onToggleCard?: () => void;
  onOpenImage?: (root: MediaRoot, rel: string) => void;
}) {
  useEffect(() => {
    if (!fresh) return;
    const t = window.setTimeout(() => markPlayed(animKey), 280);
    return () => window.clearTimeout(t);
  }, [fresh, animKey, markPlayed]);
  const enter = fresh ? " conv-enter" : "";
  switch (row.k) {
    case "user": {
      const parsed = parseQuotedMessage(row.text);
      const annots = row.annotations ?? [];
      const hasRich = annots.length > 0 || parsed.quotes.length > 0;
      return (
        <div className={`conv-user${enter}`} data-testid="conv-row" data-kind="user" data-enter={fresh ? "1" : undefined}>
          {hasRich ? (
            <div className="conv-user-quoted" data-testid={parsed.quotes.length > 0 ? "user-quoted-msg" : undefined}>
              {annots.length > 0 && (
                <div className="conv-user-annots" data-testid="user-annots-block">
                  <div className="conv-user-annots-head">
                    <Icon name="crop" size="sm" />
                    <span>
                      图片区域批注 · {annots.length} 处（{countUniqueImages(annots)} 张图）
                    </span>
                  </div>
                  <div className="conv-user-annots-list">
                    {annots.map((a, i) => (
                      <div key={i} className="conv-user-annot-row" data-testid="user-annot-item">
                        <span className="ui-badge conv-user-annot-num">#{i + 1}</span>
                        {onOpenImage ? (
                          <button
                            type="button"
                            className="conv-user-annot-file"
                            title={`${a.rel}（${formatBoxPercent(a)}）`}
                            onClick={() => onOpenImage(a.root, a.rel)}
                          >
                            {shortImageName(a.rel)}
                          </button>
                        ) : (
                          <span className="conv-user-annot-file-text" title={`${a.rel}（${formatBoxPercent(a)}）`}>
                            {shortImageName(a.rel)}
                          </span>
                        )}
                        <span className="conv-user-annot-comment">{a.comment}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
              {parsed.quotes.length > 0 && (
                <div className="conv-user-quotes">
                  {parsed.quotes.map((q, i) => (
                    <div key={i} className="conv-user-quote" data-testid="user-quote-block">
                      <span className="conv-user-quote-icon" aria-hidden="true">
                        <Icon name="quote" size="sm" />
                      </span>
                      <div className="conv-user-quote-text">{q}</div>
                    </div>
                  ))}
                </div>
              )}
              {parsed.body !== "" && <div className="conv-user-reply">{parsed.body}</div>}
            </div>
          ) : row.text.trim() !== "" ? (
            row.text
          ) : (
            <span className="muted">（图片区域批注不可用）</span>
          )}
        </div>
      );
    }
    case "assistant": {
      const label = row.label ?? (row.kind === "wrapup" ? "收尾总结" : row.kind === "local_note" ? "本地说明（未进入会话历史）" : null);
      const quotable = row.kind === "answer" || row.kind === "wrapup";
      return (
        <div
          className={`${row.kind === "answer" ? "conv-assistant conv-md" : row.kind === "wrapup" ? "conv-note conv-md" : "conv-note"}${enter}`}
          data-testid="conv-row"
          data-kind={row.kind}
          data-enter={fresh ? "1" : undefined}
        >
          {label && <span className="conv-label" data-testid="conv-label">{label}</span>}
          {row.kind === "local_note" ? (
            row.text
          ) : (
            <div className="conv-quotable-body" data-quotable-assistant={quotable ? "1" : undefined}>
              <ChatMarkdown text={row.text} />
            </div>
          )}
        </div>
      );
    }
    case "injection":
      return (
        <Collapsible
          className={`conv-note${enter}`}
          testId="conv-row"
          dataKind="injection"
          summary={`系统注入（${row.text.length} 字：提示词、规程或记忆，模型当时看到的原文）`}
        >
          {() => <pre className="conv-obs">{row.text}</pre>}
        </Collapsible>
      );
    case "log":
      return (
        <Collapsible
          className={`conv-note${enter}`}
          testId="conv-row"
          dataKind="log"
          summary={`作业输出（末 ${row.lines.length} 行）`}
        >
          {() => <pre className="conv-obs">{row.lines.join("\n")}</pre>}
        </Collapsible>
      );
    case "card": {
      // D80 R6.3：与工具行同结构（方案 A）——类别词是卡类，主文本是工具名，状态词是卡的结局（被拒附反馈原文、作废附原因）
      const { kind, tool } = cardParts(row.label);
      const phrase = cardPhrase(row);
      if (row.status !== "open" && row.detail !== undefined && onToggleCard) {
        return (
          <div className={`conv-tool-row conv-card${enter}`} data-testid="conv-row" data-kind="card" data-request-id={row.requestId} data-status={row.status}>
            <div className="conv-tool" title={row.text}>
              <button type="button" className="conv-tool-head" data-testid="card-toggle" aria-expanded={cardOpen} onClick={onToggleCard}>
                <Icon name="alert" size="sm" />
                <span className="conv-tool-cat">{kind}</span>
                {tool !== "" && <span className="conv-tool-main">{tool}</span>}
              </button>
              <span className="conv-tool-status conv-card-phrase" data-st={CARD_TONE[row.status]}>
                {phrase}
              </span>
              <Chevron open={cardOpen} onToggle={onToggleCard} />
            </div>
            <Disclosure open={cardOpen}>
              {() => (
                <div className="conv-tool-detail">
                  <pre className="conv-tool-out" data-testid="card-detail-text">{row.detail}</pre>
                </div>
              )}
            </Disclosure>
          </div>
        );
      }
      return (
        <div className={`conv-tool-row conv-card${enter}`} data-testid="conv-row" data-kind="card" data-request-id={row.requestId} data-status={row.status}>
          <div className="conv-tool" title={row.text}>
            <span className="conv-tool-lead">
              <Icon name="alert" size="sm" />
              <span className="conv-tool-cat">{kind}</span>
              {tool !== "" && <span className="conv-tool-main">{tool}</span>}
            </span>
            <span className="conv-tool-status conv-card-phrase" data-st={CARD_TONE[row.status]}>
              {phrase}
            </span>
          </div>
        </div>
      );
    }
    case "notice":
      // D159：工单提醒归工单提示条（HandoffStrip），不再进对话流
      if (row.code === "ticket_fixed") return null;
      return (
        <div
          className={`conv-notice conv-notice--${row.level}${enter}`}
          data-testid="conv-row"
          data-kind="notice"
          data-code={row.code}
          data-level={row.level}
          title={row.level === "info" ? row.code : undefined}
        >
          <Icon name={row.level === "error" ? "alert" : "info"} size="sm" />
          {row.level !== "info" && <code>{row.code}</code>}
          <span>{row.text}</span>
        </div>
      );
    case "footer":
      return <Footer text={row.text} brief={row.brief} stopped={row.stopped} claims={row.claims} claimsReason={row.claimsReason} llmCalls={row.llmCalls} toolCalls={row.toolCalls} enter={enter} />;
    case "historySeparator":
      // 去掉底层记录文件名，同时遵守红线 3 / TG-14
      return (
        <div className="conv-foot" data-testid="conv-row" data-kind="history-separator">
          以下为恢复的历史记录（不含单条工具耗时与进程实时日志）
        </div>
      );
    case "exited": {
      const abnormal = row.code !== 0;
      return (
        <div className={enter ? enter.trim() : undefined} data-testid="conv-row" data-kind="exited">
          {abnormal ? (
            <div className="conv-notice conv-notice--error">
              <Icon name="alert" size="sm" />
              <span>会话异常退出（{row.code === null ? `信号 ${row.signal ?? "?"}` : `退出码 ${row.code}`}）</span>
            </div>
          ) : (
            <div className="conv-note">会话已结束</div>
          )}
          {row.stderrTail.trim() !== "" && (
            <Collapsible className="conv-note" summary="错误输出详情">
              {() => <pre className="conv-obs">{row.stderrTail}</pre>}
            </Collapsible>
          )}
        </div>
      );
    }
    case "framesLost":
      return (
        <div className={`conv-notice conv-notice--warn${enter}`} data-testid="conv-row" data-kind="frames-lost">
          <Icon name="alert" size="sm" />
          此处丢失 {row.count} 帧（{row.reason === "oversize" ? "超过单帧上限" : "无法解析"}）
        </div>
      );
  }
});
