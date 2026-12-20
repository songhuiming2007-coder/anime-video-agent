// 桌面端 v1 主界面（Spec 8 §2.11；Spec 10 PR1 版面重排：产物树移左栏、中栏 = 工序卡 + 待答区）。
// UI 自身零判定：工序一律取 status --json，只呈现确定性事实；不做 LLM 推荐（direction §5）。
// 类名与元素种类按 Spec 14 §3.1/§3.2 的契约（可点击的行一律原生 <button class="ui-row">，VS-8）。
import { useCallback, useEffect, useReducer, useRef, useState } from "react";
import type { ApprovalJson } from "../shared/contracts";
import { isStopType } from "../shared/contracts";
import { foldOf, emptyConvStore, reduceConvs, type ConvAction, type ConvStore } from "./convStore";
import { lastContextReading } from "../shared/convFold";
import { MAX_QUOTES_PER_MESSAGE, normalizeQuoteText, restoreQuoteDrafts, type QuoteDraft } from "../shared/quoteFormat";
import type { MediaRoot } from "../shared/mediaUrl";
import { MAX_REGION_COMMENTS_PER_MESSAGE, restoreRegionDrafts, type DraftRegionComment, type ImageAnnotation } from "../shared/regionComments";
import type { ConvDelta, ConvEntry, ConvKey, ConvSnapshot, CreatedEpisode, EpisodeDelta, EpisodeSnapshot, EpisodesList, Health, SessionRow, TreeEntry } from "../shared/protocol";
import { STOP_PREVIEW } from "../shared/stopPreview";
import { initialAutoOpen, step, type AutoOpenState } from "./autoOpen";
import { projectTitle } from "../shared/projectView";
import { AnswerDock, RequestCards } from "./HumanCards";
import { clearComposerState, Composer } from "./Composer";
import { CompactSuggestStrip, ConversationPane, HandoffStrip } from "./ConversationPane";
import { isScriptDirty, ScriptEditor } from "./ScriptEditor";
import { VoicePanel } from "./VoicePanel";
import { healthAlerts, ModelControls, modelInfo, readyInfo, SessionHeader, type ModelOpenReq } from "./SessionHeader";
import { FloatingTooltip, TooltipGroup } from "./floating";
import { Disclosure, MOTION_ENTER, MOTION_EXIT, usePaneTransition, usePresence } from "./motion";
import { Icon, type IconName } from "./icons";
import { NewEpisodeForm } from "./NewEpisodeForm";
import { FatalPanel, HealthPanel, PreviewRail, reachLabel, SessionNotes, ThemeMenu } from "./AppChromePanels";
import { EpisodeList, ProjectHeader, Timeline } from "./EpisodeSidebar";
import { clampLeft, effectivePreviewW, gridColumns, LEFT_DEFAULT, LEFT_MAX, LEFT_MIN, previewMax, PREVIEW_MIN, type Layout } from "./layout";
import { Splitter } from "./Splitter";
import { titleTick } from "./SessionList";
import { PreviewPane, type PreviewQuickAction, type PreviewTarget } from "./PreviewPane";
import { PreviewSwitcher } from "./PreviewSwitcher";
import { generatingOf } from "../shared/artifactGroups";
import { errText, RpcClient } from "./rpc";
import { readLayout, readTheme, readThinkingExpanded, saveLayout, saveThinkingExpanded } from "./theme";
import { approvalsOf, emptyStore, reduce, select, type Action, type Store } from "./store";
import { CrashProbe, installTestHooks } from "./testHooks";
import { PaneBoundary } from "./PaneBoundary";
import { JobBar } from "./JobBar";
import { activeJobs } from "../shared/jobBar";

const rpc = new RpcClient(window);
const EMPTY_QUOTES: readonly QuoteDraft[] = [];
const EMPTY_REGION_COMMENTS: readonly DraftRegionComment[] = [];

/** 熔断后 main 把 renderer 换成致命面板（§2.9）：内容随 URL 查询参数带来，不再连接任何 host */
const FATAL = new URLSearchParams(window.location.search).get("fatal");

/**
 * 门禁 14 已退役（Spec 11 S8-R15，2026-09-26）：人时记账命令（/record-time）落地，
 * 桌面端审阅面可见即计时并落 human_time.json，不再需要「数据源不完整」旁标。
 */

function storeReducer(s: Store, a: Action): Store {
  return reduce(s, a).store;
}

function convReducer(s: ConvStore, a: ConvAction): ConvStore {
  return reduceConvs(s, a).store;
}

/** 从会话条目里取出已在界面提醒过的记忆待确认（notice{code:"memory_unconfirmed"}）。 */
function hasMemoryAsk(entries: readonly ConvEntry[]): boolean {
  return entries.some((e) => e.k === "frame" && e.frame.t === "notice" && e.frame.code === "memory_unconfirmed");
}

export function App() {
  return FATAL !== null ? (
    <FatalPanel text={FATAL} />
  ) : (
    <TooltipGroup>
      <Main />
    </TooltipGroup>
  );
}

function Main() {
  const [health, setHealth] = useState<Health | null>(null);
  const [list, setList] = useState<EpisodesList | null>(null);
  const [store, dispatch] = useReducer(storeReducer, emptyStore);
  const storeRef = useRef(store);
  storeRef.current = store;
  const [convs, dispatchConv] = useReducer(convReducer, emptyConvStore);
  const convsRef = useRef(convs);
  convsRef.current = convs;
  const syncConv = useCallback((a: ConvAction) => { convsRef.current = reduceConvs(convsRef.current, a).store; dispatchConv(a); }, []);
  /** 左栏「选题」入口：未选期时中栏即为 idea 视图；不结束任何会话（后台期照常跑） */
  const [showIdea, setShowIdea] = useState(true);
  /** 刚建好的期：对话区首行本地提示（不是消息，H-8） */
  const [justCreated, setJustCreated] = useState<CreatedEpisode | null>(null);
  const [modelOpenReq, setModelOpenReq] = useState<ModelOpenReq | null>(null); // D91：输入框裸 /model、/thinking → 展开工具栏下拉
  const [prefillReq, setPrefillReq] = useState<{ text: string; n: number } | null>(null);
  /** 按会话保存选区引用草稿，切会话不丢失；切仓库时清空 */
  const [quotesByConv, setQuotesByConv] = useState<Readonly<Record<string, readonly QuoteDraft[]>>>({});
  /** 按会话保存图片区域批注草稿，跨图/切会话保留；切仓库时清空 */
  const [regionCommentsByConv, setRegionCommentsByConv] = useState<Readonly<Record<string, readonly DraftRegionComment[]>>>({});
  const [composerFocusNonce, setComposerFocusNonce] = useState(0);
  const quoteSeqRef = useRef(0);
  const annotSeqRef = useRef(0);
  /** Spec 18 §3.3 ④：选题讨论刚被带进哪一期（选题视图在新会话起来之前显示「已带入 <期名>」） */
  const [ideaCarriedTo, setIdeaCarriedTo] = useState<string | null>(null);
  const [ideaSavedCount, setIdeaSavedCount] = useState(0);
  const [ideaFreshFlag, setIdeaFreshFlag] = useState(false);
  const ideaFreshRef = useRef(ideaFreshFlag);
  ideaFreshRef.current = ideaFreshFlag;
  const ideaReqGenRef = useRef(0);
  const refreshIdeaSaved = useCallback(() => {
    const gen = (ideaReqGenRef.current += 1);
    void rpc.call<SessionRow[]>("conv.sessions", { convKey: "idea" }).then(
      (rows) => {
        if (ideaReqGenRef.current === gen) {
          setIdeaSavedCount(rows.filter((x) => x.resumable || x.live).length);
        }
      },
      () => undefined,
    );
  }, []);
  const [active, setActive] = useState<string | null>(null);
  const activeRef = useRef<string | null>(null);
  activeRef.current = active;
  /** D81：正在企划会话里的企划（projKey）；与 active（某卷 / 普通期）、showIdea 三者互斥——打开任一处即清另两处 */
  const [activeProject, setActiveProject] = useState<string | null>(null);
  const [linked, setLinked] = useState(false);
  /** 仓库切换代次：切仓时递增，通知 Composer 丢弃旧仓库在途请求的失败回灌 */
  const [repoGen, setRepoGen] = useState(0);
  /** 激活 / 刷新在途（载入含 heal 与 status），供界面与 e2e 判断载入是否结束 */
  const [loading, setLoading] = useState(0);
  const [preview, setPreview] = useState<PreviewTarget | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [diags, setDiags] = useState<string[]>([]);
  const [showHealth, setShowHealth] = useState(false);
  /** 停机点自动呼出状态机（Spec 10 §2.7）；PR1 回合状态恒为「未运行」，回合事件的接入随 PR3 */
  const autoRef = useRef<AutoOpenState>(initialAutoOpen);
  const [strip, setStrip] = useState<ApprovalJson | null>(null);
  const [autoOpened, setAutoOpened] = useState<{ id: string | null; count: number }>({ id: null, count: 0 });
  /** 封面导入成功后重挂产物树（导入人刚放下的图应在树里立刻可见） */
  const [treeBump, setTreeBump] = useState(0);
  /** D39 S2 分栏（方案 B）：预览默认收起；停机点自动呼出时不展开（不抢），只在窄条上亮点 */
  // D39 S3：跨重启记忆（全局一份，theme.ts / layout.ts::parseLayout；坏数据回落默认）。写失败只影响下次启动
  const [layout, setLayout] = useState<Layout>(() => readLayout());
  const layoutRef = useRef(layout);
  layoutRef.current = layout;
  // D173（对齐 Pi Ctrl+O / Ctrl+T）：全局切换工具详情展开（会话内）与思考过程常驻展开（持久化）
  const [toolsExpanded, setToolsExpanded] = useState(false);
  const [thinkingExpanded, setThinkingExpanded] = useState<boolean>(() => readThinkingExpanded());
  const toggleToolsExpanded = useCallback(() => setToolsExpanded((v) => !v), []);
  const toggleThinkingExpanded = useCallback(() => {
    setThinkingExpanded((v) => {
      const next = !v;
      saveThinkingExpanded(next);
      return next;
    });
  }, []);
  const [previewUnseen, setPreviewUnseen] = useState(false);
  const [paneDragging, setPaneDragging] = useState(false);
  // 拖拽分隔条时不频繁写 localStorage，松手或切换面板后才落盘
  useEffect(() => {
    if (!paneDragging) saveLayout(layout);
  }, [layout, paneDragging]);
  const [paneAnimating, setPaneAnimating] = useState(false);
  const paneAnimTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pulsePaneAnim = useCallback(() => {
    setPaneAnimating(true);
    if (paneAnimTimer.current !== null) clearTimeout(paneAnimTimer.current);
    paneAnimTimer.current = setTimeout(() => {
      paneAnimTimer.current = null;
      setPaneAnimating(false);
    }, MOTION_ENTER + 10);
  }, []);
  useEffect(() => () => { if (paneAnimTimer.current !== null) clearTimeout(paneAnimTimer.current); }, []);
  const mainRef = useRef<HTMLDivElement | null>(null);
  const [mainW, setMainW] = useState(() => Math.max(0, window.innerWidth - 8));
  useEffect(() => {
    const el = mainRef.current;
    if (!el) return;
    const ro = new ResizeObserver(() => setMainW(Math.max(0, el.clientWidth - 8)));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  const leftState = usePaneTransition(layout.leftOpen, MOTION_ENTER);
  const previewState = usePaneTransition(layout.previewOpen, MOTION_ENTER);
  const previewRail = usePresence(!layout.previewOpen, MOTION_EXIT);
  const setPreviewOpen = useCallback((open: boolean) => {
    pulsePaneAnim();
    setLayout((l) => ({ ...l, previewOpen: open }));
    if (open) {
      setPreviewUnseen(false);
    } else {
      autoRef.current = step(autoRef.current, { kind: "preview_closed" }, { mediaPlaying: false }).state;
      setStrip(autoRef.current.strip);
    }
  }, [pulsePaneAnim]);
  const [pendingNav, setPendingNav] = useState<(() => void) | null>(null);
  const guardDirty = useCallback((fn: () => void) => {
    if (isScriptDirty()) {
      setPendingNav(() => fn);
      return;
    }
    fn();
  }, []);

  const loadHealth = useCallback(() => rpc.call<Health>("app.health").then(setHealth, (e) => setError(errText(e))), []);

  const convKey: ConvKey = showIdea ? "idea" : activeProject !== null ? `proj:${activeProject}` : active ? `ep:${active}` : "idea";
  const convKeyRef = useRef<ConvKey>(convKey);
  convKeyRef.current = convKey;

  const addQuote = useCallback((rawText: string) => {
    const text = normalizeQuoteText(rawText);
    if (text === "") return;
    const key = convKeyRef.current;
    setQuotesByConv((prev) => {
      const cur = prev[key] ?? EMPTY_QUOTES;
      if (cur.length >= MAX_QUOTES_PER_MESSAGE) return prev;
      const id = `q-${(quoteSeqRef.current += 1)}`;
      return { ...prev, [key]: [...cur, { id, text }] };
    });
    setComposerFocusNonce((n) => n + 1);
  }, []);

  const removeQuote = useCallback((id: string) => {
    const key = convKeyRef.current;
    setQuotesByConv((prev) => {
      const cur = prev[key];
      if (!cur) return prev;
      const next = cur.filter((q) => q.id !== id);
      if (next.length === cur.length) return prev;
      if (next.length === 0) {
        const copy = { ...prev };
        delete copy[key];
        return copy;
      }
      return { ...prev, [key]: next };
    });
  }, []);

  const clearQuotes = useCallback((targetKey: ConvKey) => {
    setQuotesByConv((prev) => {
      if (!(targetKey in prev)) return prev;
      const copy = { ...prev };
      delete copy[targetKey];
      return copy;
    });
  }, []);

  const restoreQuotes = useCallback((targetKey: ConvKey, items: readonly QuoteDraft[]) => {
    if (items.length === 0) return;
    setQuotesByConv((prev) => ({
      ...prev,
      [targetKey]: restoreQuoteDrafts(prev[targetKey] ?? EMPTY_QUOTES, items),
    }));
  }, []);

  const regionCommentsRef = useRef(regionCommentsByConv);
  regionCommentsRef.current = regionCommentsByConv;

  const addRegionComment = useCallback((item: ImageAnnotation): string | null => {
    const key = convKeyRef.current;
    const cur = regionCommentsRef.current[key] ?? EMPTY_REGION_COMMENTS;
    if (cur.length >= MAX_REGION_COMMENTS_PER_MESSAGE) {
      return `单次最多附 ${MAX_REGION_COMMENTS_PER_MESSAGE} 处区域批注，请先发送或删减后再标。`;
    }
    const id = `rc-${(annotSeqRef.current += 1)}`;
    setRegionCommentsByConv((prev) => {
      const list = prev[key] ?? EMPTY_REGION_COMMENTS;
      if (list.length >= MAX_REGION_COMMENTS_PER_MESSAGE) return prev;
      return { ...prev, [key]: [...list, { ...item, id }] };
    });
    return null;
  }, []);

  const updateRegionComment = useCallback((id: string, comment: string) => {
    const trimmed = comment.trim();
    if (trimmed === "") return;
    const key = convKeyRef.current;
    setRegionCommentsByConv((prev) => {
      const list = prev[key];
      if (!list) return prev;
      let changed = false;
      const next = list.map((item) => {
        if (item.id !== id) return item;
        changed = true;
        return { ...item, comment: trimmed };
      });
      return changed ? { ...prev, [key]: next } : prev;
    });
  }, []);

  const removeRegionComment = useCallback((id: string) => {
    const key = convKeyRef.current;
    setRegionCommentsByConv((prev) => {
      const list = prev[key];
      if (!list) return prev;
      const next = list.filter((item) => item.id !== id);
      if (next.length === list.length) return prev;
      if (next.length === 0) {
        const copy = { ...prev };
        delete copy[key];
        return copy;
      }
      return { ...prev, [key]: next };
    });
  }, []);

  const clearRegionComments = useCallback((targetKey: ConvKey) => {
    setRegionCommentsByConv((prev) => {
      if (!(targetKey in prev)) return prev;
      const copy = { ...prev };
      delete copy[targetKey];
      return copy;
    });
  }, []);

  const restoreRegionComments = useCallback((targetKey: ConvKey, items: readonly DraftRegionComment[]) => {
    if (items.length === 0) return;
    setRegionCommentsByConv((prev) => ({
      ...prev,
      [targetKey]: restoreRegionDrafts(prev[targetKey] ?? EMPTY_REGION_COMMENTS, items),
    }));
  }, []);

  const focusComposer = useCallback(() => {
    setComposerFocusNonce((n) => n + 1);
  }, []);
  /** autoOpen 的 reset 事件只接受 none/idle/running/exited；starting/ending 视为 idle */
  const phaseForAuto = (p: ConvSnapshot["phase"]): "none" | "idle" | "running" | "exited" => (p === "starting" || p === "ending" ? "idle" : p);

  useEffect(() => {
    const offs = [
      rpc.on("episode.snapshot", (p) => dispatch({ type: "snapshot", snap: p.data as EpisodeSnapshot })),
      rpc.on("conv.snapshot", (p) => {
        const snap = p.data as ConvSnapshot;
        syncConv({ type: "snapshot", snap });
        if (snap.convKey === convKeyRef.current) applyAuto(step(autoRef.current, { kind: "reset", phase: phaseForAuto(snap.phase), turnId: snap.turnId, settlePending: snap.settlePending }, { mediaPlaying: false }));
      }),
      rpc.on("conv.delta", (p) => {
        const d = p.data as ConvDelta;
        const r = reduceConvs(convsRef.current, { type: "delta", delta: d });
        if (r.resnapshot) {
          void rpc.call<ConvSnapshot>("conv.snapshot", { convKey: r.resnapshot }).then((snap) => syncConv({ type: "snapshot", snap }), () => undefined);
        } else {
          convsRef.current = r.store;
          dispatchConv({ type: "delta", delta: d });
        }
        applyConvEventsRef.current(d.convKey, d.entries);
      }),
      rpc.on("episode.delta", (p) => {
        const delta = p.data as EpisodeDelta;
        const r = reduce(storeRef.current, { type: "delta", delta });
        if (r.resnapshot) {
          void rpc.call<EpisodeSnapshot>("episode.resnapshot", { epKey: r.resnapshot }).then(
            (snap) => dispatch({ type: "snapshot", snap }),
            () => undefined,
          );
        } else {
          storeRef.current = r.store;
          dispatch({ type: "delta", delta });
        }
      }),
      rpc.on("episodes.summary", (p) => setList(p.data as EpisodesList)),
      rpc.on("episode.bound", (p) => onBoundEpRef.current(p.data as CreatedEpisode)),
      rpc.on("reach", () => {
        void loadHealth();
        void rpc.call<EpisodesList>("episodes.list").then(setList, () => undefined);
      }),
      rpc.on("diag", (p) => setDiags((d) => [...d.slice(-49), String(p.data)])),
    ];
    rpc.onConnect(() => {
      setLinked(true);
      setIdeaFreshFlag(false);
      void rpc.call("app.setThemeSource", { theme: readTheme() }).catch(() => undefined);
      // 🟡-9：host 重连（或 renderer 重载）后清空全部会话桶——新 host 的 generation 带新 bootId
      syncConv({ type: "reset-convs" });
      autoRef.current = step(autoRef.current, { kind: "reset", phase: "none", turnId: null, settlePending: null }, { mediaPlaying: false }).state;
      setStrip(null);
      void loadHealth().then(() => undefined);
      void rpc
        .call<EpisodesList>("episodes.list")
        .then((l) => {
          setList(l);
          // 按新 host 认识的活会话取 snapshot（本 spec 只有「当前视图」与「活会话」两类）
          const keys: ConvKey[] = [convKeyRef.current];
          for (const e of l.episodes) if (e.conv?.live) keys.push(`ep:${e.epKey}`);
          for (const p of l.projects) if (p.conv?.live) keys.push(`proj:${p.projKey}`);
          if (l.idea?.live) keys.push("idea");
          const unique = [...new Set(keys)];
          unique.forEach((k) => fetchConvRef.current(k, k === convKeyRef.current));
        }, (e) => setError(errText(e)));
      // 重连后恢复活跃（H1，§2.12）
      const cur = activeRef.current;
      if (cur) void rpc.call<EpisodeSnapshot>("episode.activate", { epKey: cur }).then((snap) => dispatch({ type: "snapshot", snap }), (e) => setError(errText(e)));
    });
    rpc.onDisconnect(() => setLinked(false));
    return () => offs.forEach((f) => f());
  }, [loadHealth]);

  useEffect(() => {
    if (health && !health.isPackaged) installTestHooks(health.isPackaged, rpc);
  }, [health]);

  const openDirect = useCallback(async (epKey: string) => {
    setError(null);
    setPreview(null);
    setPreviewUnseen(false);
    setShowIdea(false);
    setActiveProject(null);
    setActive(epKey);
    setLoading((n) => n + 1);
    try {
      const snap = await rpc.call<EpisodeSnapshot>("episode.activate", { epKey });
      dispatch({ type: "snapshot", snap });
    } catch (e) {
      setError(errText(e));
    } finally {
      setLoading((n) => n - 1);
    }
  }, []);

  const open = useCallback((epKey: string) => {
    guardDirty(() => void openDirect(epKey));
  }, [guardDirty, openDirect]);

  /** D81：进企划会话。不激活任何期（中栏不显示工序卡，显示企划头部）；预览清空同切期 */
  const openProject = useCallback((projKey: string) => {
    guardDirty(() => {
      setError(null);
      setPreview(null);
      setPreviewUnseen(false);
      setShowIdea(false);
      setActive(null);
      setActiveProject(projKey);
    });
  }, [guardDirty]);

  /** 建期成功（两处「＋ 新建一期」及企划下「＋ 新建卷」共用）：经 guardDirty 保护当前未保存文稿；选题计数立即同步，避免用户取消切期后滞留旧值 */
  const onCreatedEp = useCallback((created: CreatedEpisode) => {
    if (created.migrated) {
      setIdeaSavedCount((n) => Math.max(0, n - 1));
      setIdeaFreshFlag(false);
      refreshIdeaSaved();
    }
    guardDirty(() => {
      setJustCreated(created);
      setIdeaCarriedTo(created.migrated ? created.epKey : null);
      setShowIdea(false);
      void openDirect(created.epKey);
    });
  }, [guardDirty, openDirect, refreshIdeaSaved]);
  /** ADR-0033 原地转正通知：仅当用户仍停留在原选题视图（未切去他期、未点新会话）时无缝切入新期，绝不抢焦点 */
  const onBoundEp = useCallback((created: CreatedEpisode) => {
    if (created.migrated) { setIdeaSavedCount((n) => Math.max(0, n - 1)); refreshIdeaSaved(); }
    if (convKeyRef.current !== "idea" || ideaFreshRef.current) return;
    if (created.migrated) setIdeaFreshFlag(false);
    setJustCreated(created.migrated ? created : null);
    setIdeaCarriedTo(created.migrated ? created.epKey : null);
    void openDirect(created.epKey);
  }, [openDirect, refreshIdeaSaved]);
  const onBoundEpRef = useRef(onBoundEp); onBoundEpRef.current = onBoundEp;

  const refresh = useCallback(async () => {
    if (!active && !activeProject) return;
    setLoading((n) => n + 1);
    try {
      if (active) {
        dispatch({ type: "snapshot", snap: await rpc.call<EpisodeSnapshot>("episode.refresh", { epKey: active }) });
      }
      void loadHealth();
      void rpc.call<EpisodesList>("episodes.list").then(setList, () => undefined);
    } catch (e) {
      setError(errText(e));
    } finally {
      setLoading((n) => n - 1);
    }
  }, [active, activeProject, loadHealth]);

  const changeRepoDirect = useCallback(async () => {
    setError(null);
    try {
      const r = await rpc.call<{ changed: boolean; repoRoot: string | null; problem: string | null }>("app.requestRepoRootChange");
      if (r.problem) setError(`仓库未切换：${r.problem}`);
      if (!r.changed) return;
      ideaReqGenRef.current += 1;
      setRepoGen((n) => n + 1);
      clearComposerState();
      setShowIdea(true);
      setActive(null);
      setActiveProject(null);
      setPreview(null);
      setIdeaSavedCount(0);
      setIdeaFreshFlag(false);
      setQuotesByConv({});
      setRegionCommentsByConv({});
      dispatch({ type: "reset" });
      syncConv({ type: "reset-convs" });
      autoRef.current = initialAutoOpen;
      setStrip(null);
      void loadHealth();
      setList(await rpc.call<EpisodesList>("episodes.list"));
    } catch (e) {
      setError(errText(e));
    }
  }, [loadHealth]);

  const changeRepo = useCallback(() => {
    guardDirty(() => void changeRepoDirect());
  }, [guardDirty, changeRepoDirect]);

  const ep = select(store, active);
  // D71：时间线展开状态提到这里——作业条的「看进度」要从预览区之外把它展开（切期即收起，同原先按期重挂载）
  const [timelineOpen, setTimelineOpen] = useState(false);
  useEffect(() => setTimelineOpen(false), [active]);
  const showProgress = useCallback(() => {
    setPreviewOpen(true);
    setTimelineOpen(true);
    requestAnimationFrame(() => document.querySelector("[data-testid=timeline]")?.scrollIntoView({ block: "nearest" }));
  }, [setPreviewOpen]);
  const conv = convs.convs[convKey];
  const folded = foldOf(conv);
  const rows = folded.rows;

  /** 打开停机点的预览目标（沿用 Spec 8 §2.5 的映射；这里只决定「看哪份文件」） */
  const showStopPreview = useCallback((epKey: string, a: ApprovalJson) => {
    if (!isStopType(a.type)) return;
    const t = STOP_PREVIEW[a.type];
    if (a.type === "03.5") {
      void rpc.call<TreeEntry[]>("tree.list", { epKey, relDir: t.rel }).then(
        (es) => setPreview({ kind: "dir", root: t.root, rel: t.rel, entries: es.map((x) => x.name) }),
        () => undefined,
      );
    } else {
      setPreview({ kind: "file", root: t.root, rel: `${epKey}/${t.rel}`, size: null });
    }
  }, []);

  /** 「人不空闲」的第二半：预览区里有媒体在播，或文稿编辑器有未保存改动（避免自动呼出静默卸载未保存文稿） */
  const previewBusy = () =>
    isScriptDirty() ||
    [...document.querySelectorAll("audio, video")].some((m) => {
      const el = m as HTMLMediaElement;
      return !el.paused && !el.ended;
    });

  const applyAuto = useCallback(
    (r: { open: ApprovalJson | null; state: AutoOpenState }) => {
      autoRef.current = r.state;
      setStrip(r.state.strip);
      if (r.open && activeRef.current) {
        showStopPreview(activeRef.current, r.open);
        setAutoOpened((s) => ({ id: r.open!.approval_id, count: s.count + 1 }));
        if (!layoutRef.current.previewOpen) setPreviewUnseen(true);
      }
    },
    [showStopPreview],
  );

  /** R1：活跃期对象库出现未见过的 pending。卡片不受此延迟影响，仍照常进待答区（§2.7） */
  useEffect(() => {
    if (!ep) return;
    const items = approvalsOf(ep).filter((a) => a.status === "pending" && isStopType(a.type));
    applyAuto(step(autoRef.current, { kind: "pendings", items }, { mediaPlaying: previewBusy() }));
  }, [ep, applyAuto]);

  /** R4：人从产物树 / 画廊点开文件（此后不再自动替换，只出「已就绪」条） */
  const pickHuman = useCallback((t: PreviewTarget) => {
    const switchingAwayFromScript =
      preview?.kind === "file" &&
      preview.root === "episodes" &&
      activeRef.current !== null &&
      preview.rel === `${activeRef.current}/02-script.md` &&
      !(t.kind === "file" && t.root === "episodes" && t.rel === `${activeRef.current}/02-script.md`);
    const go = () => {
      autoRef.current = step(autoRef.current, { kind: "human" }, { mediaPlaying: false }).state;
      setStrip(autoRef.current.strip);
      setPreview(t);
      // 人自己点开文件 = 要看它：展开预览（与停机点自动呼出不同，这不是「抢」）
      setPreviewOpen(true);
    };
    if (switchingAwayFromScript) guardDirty(go);
    else go();
  }, [guardDirty, preview, setPreviewOpen]);

  const jumpToImage = useCallback(
    (root: MediaRoot, rel: string) => {
      pickHuman({ kind: "file", root, rel, size: null });
    },
    [pickHuman],
  );

  /** R6：切期 / host 重连 / renderer 重载 → 预览清空、owner 归 none、deferred/strip 清空；`seen` 保留；
   * `awaiting` 从会话 snapshot 的三个顶层字段重建（不扫条目：长回合截头会丢 `turn_started`，四轮 🔵-3）。 */
  const resetAutoFor = useCallback((key: ConvKey) => {
    const c = convsRef.current.convs[key];
    const phase = c?.phase ?? "none";
    autoRef.current = step(autoRef.current, { kind: "reset", phase: phaseForAuto(phase), turnId: c?.turnId ?? null, settlePending: c?.settlePending ?? null }, { mediaPlaying: false }).state;
    setStrip(null);
  }, []);
  useEffect(() => {
    resetAutoFor(convKey);
  }, [convKey, resetAutoFor]);

  /** 会话帧驱动 autoOpen：turn_started（R2a）与 host 结算（R2b）。只对当前视图的会话生效。 */
  const applyConvEvents = useCallback(
    (key: ConvKey, entries: readonly ConvEntry[]) => {
      if (key !== convKeyRef.current) return;
      for (const e of entries) {
        if (e.k === "frame" && e.frame.t === "turn_started") applyAuto(step(autoRef.current, { kind: "turn_started", turnId: String(e.frame.turn_id) }, { mediaPlaying: previewBusy() }));
        if (e.k === "settled") {
          const epKey = key.startsWith("ep:") ? key.slice(3) : null;
          const items = epKey ? approvalsOf(select(storeRef.current, epKey)).filter((a) => a.status === "pending" && isStopType(a.type)) : [];
          applyAuto(step(autoRef.current, { kind: "settled", turnId: e.turnId, items }, { mediaPlaying: previewBusy() }));
        }
      }
    },
    [applyAuto],
  );
  const applyConvEventsRef = useRef(applyConvEvents);
  applyConvEventsRef.current = applyConvEvents;

  const fetchConv = useCallback(
    (key: ConvKey, resetAuto = false) => {
      void rpc.call<ConvSnapshot>("conv.snapshot", { convKey: key }).then(
        (snap) => {
          syncConv({ type: "snapshot", snap });
          if (resetAuto && snap.convKey === convKeyRef.current) applyAuto(step(autoRef.current, { kind: "reset", phase: phaseForAuto(snap.phase), turnId: snap.turnId, settlePending: snap.settlePending }, { mediaPlaying: false }));
        },
        () => undefined,
      );
    },
    [applyAuto],
  );
  const fetchConvRef = useRef(fetchConv);
  fetchConvRef.current = fetchConv;

  const reachOk = health?.reach === "ok";
  // 预览区空态快捷入口：只读一次当前期顶层条目，按当前工序挑 1–2 个确实存在的核心产物直达
  const [epRootEntries, setEpRootEntries] = useState<readonly TreeEntry[]>([]);
  useEffect(() => {
    if (showIdea || active === null || !reachOk || preview !== null) {
      if (showIdea || active === null) setEpRootEntries([]);
      return;
    }
    let alive = true;
    const targetEp = active;
    void rpc.call<TreeEntry[]>("tree.list", { epKey: targetEp, relDir: "" }).then(
      (es) => {
        if (alive && activeRef.current === targetEp) setEpRootEntries(es);
      },
      () => {
        if (alive && activeRef.current === targetEp) setEpRootEntries([]);
      },
    );
    return () => {
      alive = false;
    };
  }, [active, showIdea, reachOk, preview, treeBump]);

  const previewQuickActions: PreviewQuickAction[] = (() => {
    if (showIdea || active === null || preview !== null || epRootEntries.length === 0) return [];
    const byName = new Map(epRootEntries.map((e) => [e.name, e]));
    const stepStr = ep?.status.ok ? ep.status.value.current_step : "";
    const pendingStop = ep ? approvalsOf(ep).find((a) => a.status === "pending" && isStopType(a.type)) : undefined;
    const stopFile = pendingStop && isStopType(pendingStop.type) ? STOP_PREVIEW[pendingStop.type].rel : null;
    const baseOrder: readonly string[] =
      /^(05|06|07|08|09)/.test(stepStr)
        ? ["05-final.mp4", "07-titles.md", "04-review.html", "02-script.md"]
        : /^(04)/.test(stepStr)
          ? ["04-review.html", "04-clips.json", "03-audio", "02-script.md"]
          : /^(03)/.test(stepStr)
            ? ["03-audio", "02-script.md", "01-topic.md"]
            : ["02-script.md", "01-topic.md", "03-audio", "04-review.html"];
    const wantOrder: readonly string[] = stopFile ? [stopFile, ...baseOrder.filter((n) => n !== stopFile)] : baseOrder;
    const meta: Record<string, { label: string; icon: IconName; kind: "file" | "dir" }> = {
      "01-topic.md": { label: "选题 01-topic.md", icon: "file", kind: "file" },
      "02-script.md": { label: "文稿 02-script.md", icon: "pen", kind: "file" },
      "03-audio": { label: "顺听配音 03-audio", icon: "wave", kind: "dir" },
      "04-review.html": { label: "审看页 04-review.html", icon: "file", kind: "file" },
      "04-clips.json": { label: "排片 04-clips.json", icon: "file", kind: "file" },
      "05-final.mp4": { label: "成片 05-final.mp4", icon: "film", kind: "file" },
      "07-titles.md": { label: "标题 07-titles.md", icon: "file", kind: "file" },
    };
    const out: PreviewQuickAction[] = [];
    const epKeyNow = active;
    for (const name of wantOrder) {
      if (out.length >= 2) break;
      const entry = byName.get(name);
      const fromDraft = name === "02-script.md" && !entry && byName.has("02-script.draft.md");
      if (!entry && !fromDraft) continue;
      const m = meta[name];
      if (!m) continue;
      const stopPrefix = pendingStop && stopFile === name ? `待处理 ${pendingStop.type} · ` : "";
      out.push({
        id: name,
        label: fromDraft ? `${stopPrefix}从草稿编辑文稿` : `${stopPrefix}${m.label}`,
        icon: m.icon,
        onClick: () => {
          if (m.kind === "dir") {
            void rpc.call<TreeEntry[]>("tree.list", { epKey: epKeyNow, relDir: name }).then(
              (sub) =>
                pickHuman({
                  kind: "dir",
                  root: "episodes",
                  rel: `${epKeyNow}/${name}`,
                  entries: sub.filter((x) => x.kind === "file").map((x) => x.name),
                }),
              () => undefined,
            );
          } else {
            pickHuman({ kind: "file", root: "episodes", rel: `${epKeyNow}/${name}`, size: entry?.size ?? null });
          }
        },
      });
    }
    return out;
  })();

  const showSessions = useCallback(() => {
    if (!layoutRef.current.leftOpen) {
      pulsePaneAnim();
      setLayout((l) => ({ ...l, leftOpen: true }));
    }
    requestAnimationFrame(() => {
      document.querySelector('[data-testid="session-list"]')?.scrollIntoView({ block: "nearest" });
    });
  }, [pulsePaneAnim]);
  /** Spec 11 的深度组件按预览目标长出：02.5 编辑器长在 02-script.md 的 .md 预览旁；03.5 顺听面板替下 03-audio 队列 */
  const editorTarget = !showIdea && active !== null && preview?.kind === "file" && preview.root === "episodes" && preview.rel === `${active}/02-script.md`;
  // 03-audio 目标有两个来源：自动呼出（STOP_PREVIEW 的 rel 不带期名前缀）与产物树行（带期名前缀）
  // 顺听面板装载成功的那一期（null = 未成功 / 出错）：只有成功时才收起纯播放队列
  const [voiceOk, setVoiceOk] = useState<string | null>(null);
  const onVoiceReady = useCallback((ok: boolean) => setVoiceOk(ok ? activeRef.current : null), []);
  const voiceTarget = !showIdea && active !== null && preview?.kind === "dir" && preview.root === "episodes" && (preview.rel === "03-audio" || preview.rel === `${active}/03-audio`);
  const activeProjObj = activeProject !== null ? list?.projects.find((x) => x.projKey === activeProject) ?? null : null;
  const headerTitle = showIdea ? "选题" : activeProjObj ? projectTitle(activeProjObj) : activeProject ?? ep?.epKey ?? active ?? "AVA";
  const toggleLeft = useCallback(() => {
    pulsePaneAnim();
    setLayout((l) => ({ ...l, leftOpen: !l.leftOpen }));
  }, [pulsePaneAnim]);
  const alerts = healthAlerts(health);
  const healthSurfaced = alerts.length > 0 || !linked || showHealth;
  const openLogin = useCallback(() => setModelOpenReq((r) => ({ which: "login", n: (r?.n ?? 0) + 1 })), []);
  const focusSearch = useCallback(() => {
    if (!layoutRef.current.leftOpen) {
      pulsePaneAnim();
      setLayout((l) => ({ ...l, leftOpen: true }));
    }
    requestAnimationFrame(() => {
      const inp = document.querySelector<HTMLInputElement>('[data-testid="ep-search"]');
      inp?.focus();
      inp?.select();
    });
  }, [pulsePaneAnim]);

  // 全局高频快捷键：⌘B 侧栏、⌘J 预览、⌘K 搜期名、⌘R 刷新；⌃O 工具详情、⌃T 思考常驻（D173，对齐 Pi）
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.isComposing || e.altKey || (!e.metaKey && !e.ctrlKey)) return;
      if (document.querySelector(".ui-modal-backdrop")) return;
      const k = e.key.toLowerCase();
      if (e.ctrlKey && !e.metaKey && !e.shiftKey) {
        const inEditor = e.target instanceof Element && e.target.closest(".editor-shell") !== null;
        if (!inEditor && k === "o") {
          e.preventDefault();
          toggleToolsExpanded();
          return;
        }
        if (!inEditor && k === "t") {
          e.preventDefault();
          toggleThinkingExpanded();
          return;
        }
      }
      if (k === "b" && !e.shiftKey) {
        e.preventDefault();
        toggleLeft();
      } else if (k === "j" && !e.shiftKey) {
        e.preventDefault();
        setPreviewOpen(!layoutRef.current.previewOpen);
      } else if (k === "k" && !e.shiftKey) {
        e.preventDefault();
        focusSearch();
      } else if (k === "r" && !e.shiftKey && (activeRef.current || activeProject !== null)) {
        e.preventDefault();
        void refresh();
      }
    };
    const onMenu = (e: MessageEvent) => {
      if (e.source !== window || !e.data || e.data.type !== "ava-menu") return;
      if (document.querySelector(".ui-modal-backdrop")) return;
      const action = e.data.action;
      if (action === "toggle-left") toggleLeft();
      else if (action === "toggle-preview") setPreviewOpen(!layoutRef.current.previewOpen);
      else if (action === "focus-search") focusSearch();
      else if (action === "refresh-episode") void refresh();
    };
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("message", onMenu);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("message", onMenu);
    };
  }, [activeProject, focusSearch, refresh, setPreviewOpen, toggleLeft, toggleThinkingExpanded, toggleToolsExpanded]);

  const hasReachBanner = Boolean(health && health.reach !== "ok");
  const hasActiveJobs = Boolean(ep && activeJobs(ep.jobs).length > 0);
  const hasTopBar = hasReachBanner || hasActiveJobs || (showHealth && health !== null) || error !== null;
  // 侧栏收起时，若有后台期/企划/选题存在待答审批卡，在展开按钮上亮提示点
  const leftAttention = Boolean(
    list &&
      ((convKey !== "idea" && (list.idea?.openRequests ?? 0) > 0) ||
        list.episodes.some((e) => `ep:${e.epKey}` !== convKey && (e.conv?.openRequests ?? 0) > 0) ||
        list.projects.some((p) => `proj:${p.projKey}` !== convKey && (p.conv?.openRequests ?? 0) > 0)),
  );
  const ideaConv = convs.convs.idea;
  const ideaFocusedActive = Boolean(
    ideaConv &&
      (ideaConv.phase === "starting" ||
        ideaConv.phase === "running" ||
        ideaConv.phase === "idle" ||
        ideaConv.entries.some((e) => e.k === "user")),
  );
  const prevIdeaFocusedRef = useRef(ideaFocusedActive);
  useEffect(() => {
    if (!prevIdeaFocusedRef.current && ideaFocusedActive) setIdeaFreshFlag(false);
    prevIdeaFocusedRef.current = ideaFocusedActive;
  }, [ideaFocusedActive]);
  useEffect(() => {
    if (reachOk && linked) refreshIdeaSaved();
  }, [reachOk, linked, health?.repoRoot, refreshIdeaSaved]);
  const hasIdeaSession = Boolean(list?.idea?.live || ideaFocusedActive || ideaSavedCount > 0);
  const defaultFromIdea = showIdea && (!ideaFreshFlag || ideaFocusedActive);

  return (
    <div className="app" data-top-bar={hasTopBar ? "1" : "0"}>
      <div className="app-top-strip">
        <Disclosure open={hasReachBanner} keepLastContent>
          {health && health.reach !== "ok" && (
            <div className="banner banner-red ui-card-enter" data-testid="reach-banner">
              <Icon name="alert" size="sm" />
              <span>{reachLabel(health.reach)}（{health.reach}）：{health.reachDetail}</span>
              {health.repoRoot === null && (
                <>
                  <span className="spacer" />
                  <button type="button" className="ui-btn ui-btn--sm" onClick={changeRepo}>
                    选择仓库…
                  </button>
                </>
              )}
            </div>
          )}
        </Disclosure>
        {ep && <JobBar key={ep.epKey} jobs={ep.jobs} onShowProgress={showProgress} />}
        <Disclosure open={showHealth && health !== null}>
          {health && <HealthPanel health={health} diags={diags} linked={linked} onChangeRepo={changeRepo} onClose={() => setShowHealth(false)} />}
        </Disclosure>
        <Disclosure open={error !== null} keepLastContent>
          {error && (
            <div className="banner banner-red ui-card-enter" data-testid="error" role="alert">
              <Icon name="alert" size="sm" />
              <span>{error}</span>
              <span className="spacer" />
              <button type="button" className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon" aria-label="关闭错误提示" onClick={() => setError(null)} data-testid="error-dismiss">
                <Icon name="close" size="sm" />
              </button>
            </div>
          )}
        </Disclosure>
      </div>
      <div
        className={`main ${reachOk ? "" : "stale"}`}
        data-left={layout.leftOpen ? "1" : "0"}
        data-dragging={paneDragging ? "1" : "0"}
        data-animating={paneAnimating && !paneDragging ? "1" : "0"}
        ref={mainRef}
        style={{ gridTemplateColumns: gridColumns(mainW, layout) }}
      >
        <div className="left-slot">
          <nav
            className="left"
            id="ava-left"
            hidden={leftState === "closed"}
            data-pane-state={leftState}
            inert={leftState !== "open" ? true : undefined}
          >
            <div className="side-topbar">
              <span className="spacer" />
              <FloatingTooltip
                label={<><span>收起侧栏</span><kbd className="ui-kbd">⌘B</kbd></>}
                renderTrigger={(trigger) => (
                  <button
                    type="button"
                    ref={trigger.ref}
                    {...trigger.props}
                    className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon"
                    aria-label="侧栏"
                    aria-pressed={true}
                    aria-controls="ava-left"
                    onClick={toggleLeft}
                    data-testid={layout.leftOpen ? "toggle-left" : undefined}
                  >
                    <Icon name="panel-left" size="sm" />
                  </button>
                )}
              />
            </div>
            <NewEpisodeForm rpc={rpc} onCreated={onCreatedEp} defaultFromIdea={defaultFromIdea} hasIdeaSession={hasIdeaSession} />
            <EpisodeList
              rpc={rpc}
              list={list}
              active={active}
              activeProject={activeProject}
              showIdea={showIdea}
              onOpen={open}
              onOpenProject={openProject}
              onCreatedVolume={onCreatedEp}
              onIdea={() =>
                guardDirty(() => {
                  setShowIdea(true);
                  setActive(null);
                  setActiveProject(null);
                  setPreview(null);
                  setPreviewUnseen(false);
                  setJustCreated(null);
                })
              }
              stale={!reachOk}
              convPhase={conv?.phase ?? "none"}
              titles={titleTick(conv?.entries ?? [])}
              openCards={conv?.open.length ?? 0}
              onConvChanged={() => fetchConvRef.current(convKey, true)}
              onIdeaSavedCount={setIdeaSavedCount}
              onIdeaFresh={() => setIdeaFreshFlag(true)}
              onIdeaEntered={() => setIdeaFreshFlag(false)}
            />
          </nav>
        </div>
        <Splitter
          label="调整侧栏宽度"
          controls="ava-left"
          value={layout.leftW}
          min={LEFT_MIN}
          max={LEFT_MAX}
          dir={1}
          collapsed={!layout.leftOpen}
          onChange={(w) => setLayout((l) => ({ ...l, leftW: clampLeft(w) }))}
          onReset={() => { pulsePaneAnim(); setLayout((l) => ({ ...l, leftW: LEFT_DEFAULT })); }}
          onDraggingChange={setPaneDragging}
          testId="split-left"
        />
        <section className="center conv-shell" data-testid="center" data-ep={showIdea ? "" : active ?? ""} data-proj={showIdea ? "" : activeProject ?? ""} data-conv={convKey} data-loading={loading > 0 ? "1" : "0"}>
          <SessionHeader
            rpc={rpc}
            convKey={convKey}
            phase={conv?.phase ?? "none"}
            pendingScope={conv?.pending?.scope ?? null}
            info={readyInfo(conv?.entries ?? [])}
            memoryAsk={hasMemoryAsk(conv?.entries ?? [])}
            isIdea={convKey === "idea"}
            hasIdeaSession={hasIdeaSession}
            defaultFromIdea={!ideaFreshFlag || ideaFocusedActive}
            context={lastContextReading(conv?.entries ?? [])}
            onCreated={onCreatedEp}
            onEnded={() => fetchConvRef.current(convKey, true)}
            onOpenLogin={openLogin}
            onCompact={() => setPrefillReq((p) => ({ text: "/compact", n: (p?.n ?? 0) + 1 }))}
            onShowSessions={showSessions}
            title={headerTitle}
            ep={ep}
            leftOpen={layout.leftOpen}
            leftAttention={leftAttention}
            onToggleLeft={toggleLeft}
            health={health}
            linked={linked}
            healthSurfaced={healthSurfaced}
            canRefresh={!!active || activeProject !== null}
            refreshing={loading > 0}
            onRefresh={refresh}
            showHealth={showHealth}
            onToggleHealth={() => setShowHealth((v) => !v)}
            utilityRight={
              <>
                <ThemeMenu
                  rpc={rpc}
                  onChangeRepo={changeRepo}
                  onOpenLogin={openLogin}
                  showHealthEntry={!healthSurfaced}
                  showHealth={showHealth}
                  onToggleHealth={() => setShowHealth((v) => !v)}
                  toolsExpanded={toolsExpanded}
                  onToggleToolsExpanded={toggleToolsExpanded}
                  thinkingExpanded={thinkingExpanded}
                  onToggleThinkingExpanded={toggleThinkingExpanded}
                />
                <FloatingTooltip
                  label={<><span>{layout.previewOpen ? "收起预览" : "展开预览"}</span><kbd className="ui-kbd">⌘J</kbd></>}
                  renderTrigger={(trigger) => (
                    <button
                      type="button"
                      ref={trigger.ref}
                      {...trigger.props}
                      className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon"
                      aria-label="预览"
                      aria-pressed={layout.previewOpen}
                      aria-controls="ava-preview"
                      onClick={() => setPreviewOpen(!layout.previewOpen)}
                      data-testid="toggle-preview"
                    >
                      <Icon name="panel-right" size="sm" />
                    </button>
                  )}
                />
              </>
            }
          />
          {/* S8-R23：与 .main.stale 同一条件（不引入新判定），与 reach-banner 分工不同——横幅说原因，这里标出哪些区域是旧数据 */}
          <Disclosure open={!reachOk} keepLastContent>
            {!reachOk && (
              <div className="stale-note">
                <span className="ui-badge" data-testid="stale-mark">
                  陈旧
                </span>
              </div>
            )}
          </Disclosure>
          {!showIdea && activeProject !== null && <ProjectHeader p={activeProjObj} projKey={activeProject} />}
          <div className="conv">
            <Disclosure open={justCreated !== null && justCreated.epKey === active && !showIdea} keepLastContent>
              {justCreated !== null && justCreated.epKey === active && !showIdea && (
                <div className="conv-note ui-card-enter" data-testid="idea-note" data-migrated={justCreated.migrated ? "1" : "0"}>
                  {justCreated.migrated ? `已带入选题会话记录（${justCreated.messages} 条消息）` : "选题会话的讨论不会带入本期；需要的要点可在这里说明"}
                </div>
              )}
            </Disclosure>
            <Disclosure open={showIdea && ideaCarriedTo !== null && (conv?.phase ?? "none") === "none"} keepLastContent>
              {showIdea && ideaCarriedTo !== null && (conv?.phase ?? "none") === "none" && (
                <div className="conv-note ui-card-enter" data-testid="idea-carried">
                  已带入 {ideaCarriedTo}
                </div>
              )}
            </Disclosure>
            <ConversationPane
              key={`conv:${convKey}`}
              rows={rows}
              running={conv?.phase === "running"}
              activity={conv?.activity ?? null}
              awaiting={(conv?.open.length ?? 0) > 0}
              toolsExpanded={toolsExpanded}
              thinkingExpanded={thinkingExpanded}
              sessionGen={conv?.generation ?? ""}
              quoteCount={(quotesByConv[convKey] ?? EMPTY_QUOTES).length}
              onQuote={addQuote}
              onOpenImage={jumpToImage}
              lead={<SessionNotes info={readyInfo(conv?.entries ?? [])} keyProblem={conv?.keyProblem ?? null} onOpenLogin={openLogin} />}
              cards={
                <RequestCards
                  conv={conv}
                  rpc={rpc}
                  onEditScript={
                    active !== null && !showIdea
                      ? () => {
                          if (convKeyRef.current !== convKey) return;
                          pickHuman({ kind: "file", root: "episodes", rel: `${active}/02-script.md`, size: null });
                        }
                      : undefined
                  }
                />
              }
            />
            <AnswerDock ep={ep && !showIdea ? ep : undefined} health={health} rpc={rpc} treeBump={treeBump} />
            <HandoffStrip key={`handoff:${convKey}`} rows={rows} />
            <CompactSuggestStrip
              key={`compact-suggest:${convKey}`}
              phase={conv?.phase ?? "none"}
              reading={lastContextReading(conv?.entries ?? [])}
              rows={rows}
              onCompact={() => setPrefillReq((p) => ({ text: "/compact", n: (p?.n ?? 0) + 1 }))}
            />
            <ModelControls
              rpc={rpc}
              convKey={convKey}
              phase={conv?.phase ?? "none"}
              info={modelInfo(conv?.entries ?? [])}
              openReq={modelOpenReq}
              pending={conv?.pending ?? null}
              llmDegraded={readyInfo(conv?.entries ?? []).llm === "degraded"}
            >
              {(toolbar) => (
                <Composer
                  rpc={rpc}
                  convKey={convKey}
                  repoGen={repoGen}
                  running={conv?.phase === "running"}
                  turnId={conv?.turnId ?? null}
                  queued={folded.queued}
                  returned={folded.returned}
                  prefillReq={prefillReq}
                  quotes={quotesByConv[convKey] ?? EMPTY_QUOTES}
                  onRemoveQuote={removeQuote}
                  onClearQuotes={clearQuotes}
                  onRestoreQuotes={restoreQuotes}
                  regionComments={regionCommentsByConv[convKey] ?? EMPTY_REGION_COMMENTS}
                  onRemoveRegionComment={removeRegionComment}
                  onClearRegionComments={clearRegionComments}
                  onRestoreRegionComments={restoreRegionComments}
                  onJumpToImage={jumpToImage}
                  focusNonce={composerFocusNonce}
                  toolbar={toolbar}
                  onSlash={(cmd) => {
                    if (cmd === "/login") {
                      setModelOpenReq((r) => ({ which: "login", n: (r?.n ?? 0) + 1 }));
                      return true;
                    }
                    // D147/D149：none（存 pending）与 running（排队到回合收尾）也展开下拉；只有 starting/ending/exited 才照常发给 core
                    if (conv?.phase !== "idle" && conv?.phase !== "none" && conv?.phase !== "running") return false;
                    setModelOpenReq((r) => ({ which: cmd === "/model" ? "model" : "effort", n: (r?.n ?? 0) + 1 }));
                    return true;
                  }}
                  disabled={health?.reach !== "ok"}
                  placeholder={convKey === "idea" ? "描述本期想做什么（Enter 发送，Shift+Enter 换行）" : convKey.startsWith("proj:") ? "和 ava 定总纲与卷表、跨卷审查、总装（Enter 发送，Shift+Enter 换行）" : "告诉 ava 要做什么（Enter 发送，Shift+Enter 换行）"}
                />
              )}
            </ModelControls>
          </div>
        </section>
        <Splitter
          label="调整预览宽度"
          controls="ava-preview"
          value={effectivePreviewW(mainW, layout)}
          min={PREVIEW_MIN}
          max={previewMax(mainW, layout)}
          dir={-1}
          collapsed={!layout.previewOpen}
          onChange={(w) => setLayout((l) => ({ ...l, previewW: w }))}
          onReset={() => { pulsePaneAnim(); setLayout((l) => ({ ...l, previewW: null })); }}
          onDraggingChange={setPaneDragging}
          testId="split-preview"
        />
        <div className="right-slot">
          {previewRail.mounted && (
            <PreviewRail
              target={preview}
              attention={previewUnseen || strip !== null}
              status={previewRail.status}
              railRef={previewRail.ref}
              testId={!layout.previewOpen ? "preview-rail" : undefined}
              onOpen={() => setPreviewOpen(true)}
            />
          )}
          <section
            className="preview"
            id="ava-preview"
            hidden={previewState === "closed"}
            data-pane-state={previewState}
            inert={previewState !== "open" ? true : undefined}
            data-auto-open-approval-id={autoOpened.id ?? ""}
            data-auto-open-count={autoOpened.count}
          >
            {/* D49-A S4 + D169：预览区顶部的一站式文件切换器 + 镜头画廊 + 封面导入 */}
            <PreviewSwitcher
              epKey={ep && !showIdea && active !== null ? active : null}
              rpc={rpc}
              current={preview}
              running={ep ? ep.jobs.filter((j) => j.state === "running" || j.state === "pending").map((j) => j.command) : []}
              treeBump={treeBump}
              reachOk={reachOk}
              repoRoot={health?.repoRoot ?? null}
              onPick={pickHuman}
              onCoverImported={() => setTreeBump((n) => n + 1)}
            />
            <Disclosure key={`strip:${convKey}`} open={strip !== null} keepLastContent>
              {strip && (
                <div className="strip-bar">
                  <button
                    type="button"
                    className="strip ui-card-enter"
                    data-testid="auto-open-strip"
                    onClick={() => {
                      const go = () => applyAuto(step(autoRef.current, { kind: "strip" }, { mediaPlaying: false }));
                      if (strip.type !== "02.5") guardDirty(go);
                      else go();
                    }}
                  >
                    <Icon name="info" size="sm" />
                    停机点 {strip.type} 已就绪 · 查看
                  </button>
                  <button
                    type="button"
                    className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon strip-close"
                    aria-label="稍后再看"
                    title="稍后再看"
                    onClick={() => applyAuto(step(autoRef.current, { kind: "dismiss_strip" }, { mediaPlaying: false }))}
                  >
                    <Icon name="close" size="sm" />
                  </button>
                </div>
              )}
            </Disclosure>
            <PaneBoundary resetKey={`${active ?? "-"}|${preview?.kind ?? ""}|${preview?.rel ?? ""}`}>
              <CrashProbe isPackaged={health?.isPackaged ?? true} />
              {active !== null && editorTarget ? (
                <ScriptEditor
                  key={`script:${active}`}
                  epKey={active}
                  rpc={rpc}
                  pendingSwitch={pendingNav !== null}
                  onResolveSwitch={(action) => {
                    const fn = pendingNav;
                    setPendingNav(null);
                    if (action === "proceed" && fn) fn();
                    else if (action === "save-failed") setPreviewOpen(true);
                  }}
                />
              ) : (
                <>
                  {/* D50-A S1：03-audio 只留顺听面板一套播放器；面板取不到数据时退回 Spec 8 的纯播放队列 */}
                  {active !== null && voiceTarget && <VoicePanel
                      key={`voice:${active}`}
                      epKey={active}
                      rpc={rpc}
                      onReady={onVoiceReady}
                      live={!!ep && ep.jobs.some((j) => j.state === "running" && generatingOf([j.command]).has("03-audio"))}
                    />}
                  {!(voiceTarget && voiceOk === active) && (
                    <PreviewPane
                      key={active ?? "-"}
                      target={preview}
                      hasEpisode={Boolean(ep && !showIdea && active !== null)}
                      quickActions={previewQuickActions}
                      head={!(ep && !showIdea && active !== null)}
                      visible={layout.previewOpen && previewState === "open"}
                      annotations={regionCommentsByConv[convKey] ?? EMPTY_REGION_COMMENTS}
                      onAddAnnotation={addRegionComment}
                      onUpdateAnnotation={updateRegionComment}
                      onDeleteAnnotation={removeRegionComment}
                      onFocusComposer={focusComposer}
                      onPickFile={(dirRel, fileName) =>
                        pickHuman({
                          kind: "file",
                          root: "episodes",
                          rel: active ? (dirRel.startsWith(`${active}/`) ? `${dirRel}/${fileName}` : `${active}/${dirRel}/${fileName}`) : `${dirRel}/${fileName}`,
                          size: null,
                        })
                      }
                    />
                  )}
                </>
              )}
            </PaneBoundary>
            {ep && <Timeline key={ep.epKey} ep={ep} open={timelineOpen} onToggle={() => setTimelineOpen((o) => !o)} />}
          </section>
        </div>
      </div>
    </div>
  );
}

// ---------------- 顶栏与横幅 ----------------

