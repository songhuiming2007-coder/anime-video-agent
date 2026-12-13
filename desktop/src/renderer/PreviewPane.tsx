// PreviewPane（Spec 8 §2.7）：按扩展名分发五类预览；文件内容一律经 ava-media://（单一读闸）。
// 切换活跃期时由父组件以 key 卸载本组件，媒体元素随之卸载、请求中止（TP-3、TP-6）。
// Spec 14 PR2：预览区加文件头（D6：图标 + 相对路径 + 类型徽标）、空/错/载三态统一为 StateView、
// 折叠三角与音频队列项改为原生 <button>（VS-8，键盘可达）。
import MarkdownIt from "markdown-it";
import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState, type PointerEvent, type ReactNode } from "react";
import { TEXT_PREVIEW_MAX_BYTES } from "../shared/constants";
import { encodeMediaUrl, type MediaRoot } from "../shared/mediaUrl";
import { formatMediaTime, naturalAudioQueue, previewKind, type PreviewKind } from "../shared/previewKind";
import {
  clampNormalizedBox,
  clientToNormalized,
  COMMENT_MAX_CHARS,
  computePinPlacement,
  countUniqueImages,
  formatBoxPercent,
  imageDisplayRect,
  MAX_REGION_COMMENTS_PER_MESSAGE,
  normBoxToDisplayRect,
  type DisplayRect,
  type DraftRegionComment,
  type ImageAnnotation,
  type NormalizedBox,
} from "../shared/regionComments";
import { copyText, useCodeCopyButtons } from "./copy";
import { FloatingAnchor, type VirtualRect } from "./floating";
import { Icon, type IconName } from "./icons";
import { Disclosure, IconSwap, MOTION_BASE, MOTION_EXIT, prefersReducedMotion, SegmentedBar, useCountBump, usePresence } from "./motion";
import { Badge, StateView } from "./ui";

export type PreviewTarget =
  | { kind: "file"; root: MediaRoot; rel: string; size: number | null }
  | { kind: "dir"; root: MediaRoot; rel: string; entries: string[] };

const md = new MarkdownIt({ html: false, linkify: false });
/** D46：助手回复用的渲染器，比 md 再收一档——链接、自动链接、引用式链接定义、图片四条规则关掉，
 *  输出里不可能出现 <a> 与 <img>（不可点、不加载外部资源），这是放开 Spec 10 H-3 的前提（RF-13）。 */
const chatMd = new MarkdownIt({ html: false, linkify: false }).disable(["link", "autolink", "reference", "image"]);

export function renderMarkdown(text: string): string {
  return md.render(text);
}

export function renderChatMarkdown(text: string): string {
  return chatMd.render(text);
}

/** 类型徽标的文案（Spec 14 §2.8 的 N2；目录另算） */
const KIND_LABEL: Record<PreviewKind | "dir", string> = {
  html: "HTML",
  video: "视频",
  audio: "音频",
  image: "图片",
  markdown: "Markdown",
  json: "JSON",
  text: "文本",
  other: "其他",
  dir: "目录",
};

const KIND_ICON: Record<PreviewKind | "dir", IconName> = {
  html: "file",
  video: "film",
  audio: "wave",
  image: "image",
  markdown: "file",
  json: "file",
  text: "file",
  other: "file",
  dir: "folder",
};

function nameOf(rel: string): string {
  return rel.slice(rel.lastIndexOf("/") + 1);
}

function formatSize(n: number | null): string | null {
  if (n === null || n < 0) return null;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function mediaErrorText(code: number | undefined): string {
  switch (code) {
    case 1:
      return "媒体读取被中止";
    case 2:
      return "读取中断，请检查数据目录连接";
    case 3:
      return "媒体解码失败，文件可能已损坏";
    case 4:
      return "不支持该媒体格式或文件不可读";
    default:
      return `媒体加载失败（错误码 ${code ?? "未知"}）`;
  }
}

function Head({ rel, kind }: { rel: string; kind: PreviewKind | "dir" }) {
  return (
    <div className="preview-head" data-testid="preview-head">
      <Icon name={KIND_ICON[kind]} size="sm" />
      <span className="ui-row-title">{rel}</span>
      <Badge>{KIND_LABEL[kind]}</Badge>
    </div>
  );
}

export interface PreviewQuickAction {
  id: string;
  label: string;
  icon: IconName;
  onClick: () => void;
}

/** `head=false`：外面已有文件切换器当标题（D49-A S4），不再重复一行文件名 */
export function PreviewPane({
  target,
  head = true,
  hasEpisode = false,
  quickActions = [],
  visible = true,
  onPickFile,
  annotations = [],
  onAddAnnotation,
  onUpdateAnnotation,
  onDeleteAnnotation,
  onFocusComposer,
}: {
  target: PreviewTarget | null;
  head?: boolean;
  hasEpisode?: boolean;
  /** 空态快捷直达当前工序核心文件（按存在性与工序由宿主筛选，只出确定性已有项） */
  quickActions?: readonly PreviewQuickAction[];
  /** 预览面板当前是否处于可见展开态（⌘J 收起时不卸载，用于收起批注浮层并禁用 Space 平移接管） */
  visible?: boolean;
  onPickFile?: (dirRel: string, fileName: string) => void;
  annotations?: readonly DraftRegionComment[];
  onAddAnnotation?: (item: ImageAnnotation) => string | null;
  onUpdateAnnotation?: (id: string, comment: string) => void;
  onDeleteAnnotation?: (id: string) => void;
  onFocusComposer?: () => void;
}) {
  if (!target) {
    return (
      <div className="preview-body">
        <StateView kind="empty" title={hasEpisode ? "在顶部选择本期产物文件查看" : "选择一期或文件后可在这里预览"} />
        {hasEpisode && quickActions.length > 0 && (
          <div className="preview-empty-actions ui-fade-swap" data-testid="preview-quick-actions">
            {quickActions.map((act) => (
              <button
                key={act.id}
                type="button"
                className="ui-btn ui-btn--sm"
                data-testid="preview-quick-action"
                onClick={act.onClick}
              >
                <Icon name={act.icon} size="sm" />
                {act.label}
              </button>
            ))}
          </div>
        )}
      </div>
    );
  }
  if (target.kind === "dir") {
    const queue = naturalAudioQueue(target.entries);
    const body =
      queue.length === 0 ? (
        <DirMeta rel={target.rel} entries={target.entries} onPickFile={onPickFile} />
      ) : (
        <AudioQueue key={target.rel} root={target.root} dir={target.rel} files={queue} />
      );
    return (
      <>
        {head && <Head rel={target.rel || "（期目录）"} kind={queue.length === 0 ? "dir" : "audio"} />}
        <div key={`dir:${target.root}:${target.rel}`} className="preview-body ui-fade-swap">
          {body}
        </div>
      </>
    );
  }
  const name = nameOf(target.rel);
  const kind = previewKind(name);
  const url = encodeMediaUrl(target.root, target.rel);
  const size = target.size;
  // key = url：换文件即重建组件，不让上一个文件的状态（正文、缩放、播放位置）串到下一个文件
  let body: ReactNode;
  switch (kind) {
    case "html":
      body = <HtmlFrame key={url} url={url} root={target.root} />;
      break;
    case "video":
      body = <VideoPreview key={url} url={url} />;
      break;
    case "audio":
      body = <AudioQueue key={url} root={target.root} dir="" files={[]} single={url} />;
      break;
    case "image":
      body = (
        <ImagePreview
          key={url}
          url={url}
          target={{ root: target.root, rel: target.rel }}
          visible={visible}
          annotations={annotations}
          onAddAnnotation={onAddAnnotation}
          onUpdateAnnotation={onUpdateAnnotation}
          onDeleteAnnotation={onDeleteAnnotation}
          onFocusComposer={onFocusComposer}
        />
      );
      break;
    case "markdown":
    case "json":
    case "text":
      body = <TextPreview key={url} url={url} name={name} size={size} />;
      break;
    default:
      body = <DirMeta key={url} rel={name} size={size} entries={[]} note="该类型暂不支持直接预览，只显示元数据" />;
  }
  return (
    <>
      {head && <Head rel={target.rel} kind={kind} />}
      <div key={url} className="preview-body ui-fade-swap">
        {body}
      </div>
    </>
  );
}

function DirMeta({
  rel,
  size = null,
  entries,
  note,
  onPickFile,
}: {
  rel: string;
  size?: number | null;
  entries: string[];
  note?: string;
  onPickFile?: (dirRel: string, fileName: string) => void;
}) {
  const sizeStr = formatSize(size);
  return (
    <div className="meta">
      <div className="meta-title">{rel || "（期目录）"}</div>
      {sizeStr && <div className="muted">大小：{sizeStr}</div>}
      {note && <div className="muted">{note}</div>}
      {!note && entries.length === 0 && <div className="muted">（空目录）</div>}
      {entries.length > 0 && <div className="muted">{entries.length} 项</div>}
      {onPickFile && entries.length > 0 && (
        <div className="dir-file-list">
          {entries.map((name) => (
            <button
              type="button"
              key={name}
              className="ui-row dir-file-btn"
              data-testid="dir-file-row"
              data-name={name}
              onClick={() => onPickFile(rel, name)}
            >
              <Icon name={KIND_ICON[previewKind(name)] ?? "file"} size="sm" />
              <span className="ui-row-title">{name}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

// ---- html：沙箱 iframe，绝不加 allow-same-origin ----
const HTML_MISSING_RECHECK_MS = 2000;

function HtmlFrame({ url, root }: { url: string; root: MediaRoot }) {
  const [state, setState] = useState<"probing" | "ok" | "missing">("probing");
  const [loaded, setLoaded] = useState(false);
  useEffect(() => {
    setLoaded(false);
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const probe = () => {
      fetch(url, { method: "HEAD" }).then(
        (r) => {
          if (!alive) return;
          if (r.status !== 404) setState("ok");
          else {
            setState("missing");
            timer = setTimeout(probe, HTML_MISSING_RECHECK_MS);
          }
        },
        () => {
          if (alive) setState("ok");
        },
      );
    };
    probe();
    return () => {
      alive = false;
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [url]);
  if (state === "probing") return <StateView kind="loading" title="打开页面…" />;
  if (state === "missing") {
    const isReview = url.endsWith("/04-review.html");
    return (
      <div data-testid="html-missing">
        <StateView
          kind="empty"
          title={isReview ? "审看页 04-review.html 还没生成" : "这个文件还不存在"}
          detail={isReview ? "让 ava 跑 review（只抽帧出页，不会批准）；生成后这里会自动显示。" : "生成后这里会自动显示。"}
        />
      </div>
    );
  }
  // episodes 根下的 04-review.html 不含 <script>（review.py 生成）→ sandbox=""；shots 根的 gallery 有内联脚本 → allow-scripts
  const sandbox = root === "shots" ? "allow-scripts" : "";
  return (
    <div className="html-frame-wrap">
      <div className="html-frame-loading" data-hidden={loaded ? "1" : "0"} aria-hidden={loaded || undefined}>
        <StateView kind="loading" title="加载页面…" />
      </div>
      <iframe
        className="html-frame"
        title="html 预览"
        src={url}
        sandbox={sandbox}
        data-testid="html-frame"
        data-loaded={loaded ? "1" : "0"}
        onLoad={() => setLoaded(true)}
      />
    </div>
  );
}

// ---- 视频：原生 <video> + rVFC mediaTime 浮层（点击可复制时间码） ----
type RVFCVideo = HTMLVideoElement & {
  requestVideoFrameCallback?: (cb: (now: number, meta: { mediaTime: number }) => void) => number;
  cancelVideoFrameCallback?: (h: number) => void;
};

function VideoPreview({ url }: { url: string }) {
  const ref = useRef<RVFCVideo>(null);
  const [t, setT] = useState<string>(formatMediaTime(0));
  const [err, setErr] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    const v = ref.current;
    if (!v) return;
    let h = 0;
    const onFallback = () => {
      if (Number.isFinite(v.currentTime)) setT(formatMediaTime(v.currentTime));
    };
    if (v.requestVideoFrameCallback) {
      const tick = (_: number, meta: { mediaTime: number }) => {
        setT(formatMediaTime(meta.mediaTime));
        h = v.requestVideoFrameCallback!(tick);
      };
      h = v.requestVideoFrameCallback(tick);
    }
    v.addEventListener("seeked", onFallback);
    v.addEventListener("loadedmetadata", onFallback);
    return () => {
      if (h) v.cancelVideoFrameCallback?.(h);
      v.removeEventListener("seeked", onFallback);
      v.removeEventListener("loadedmetadata", onFallback);
    };
  }, [url]);
  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(false), 1200);
    return () => clearTimeout(timer);
  }, [copied]);
  return (
    <div className="video-wrap">
      <video
        ref={ref}
        src={url}
        controls
        preload="metadata"
        data-testid="video"
        onError={() => setErr(mediaErrorText(ref.current?.error?.code))}
      />
      <button
        type="button"
        className="timecode"
        data-testid="timecode"
        title="点击复制当前时间码"
        onClick={() => {
          void copyText(t).then((ok) => {
            if (ok) setCopied(true);
          });
        }}
      >
        <IconSwap
          active={copied ? "done" : "idle"}
          items={[
            { key: "idle", icon: <Icon name="copy" size="sm" /> },
            { key: "done", icon: <Icon name="check" size="sm" />, tone: "ok" },
          ]}
        />
        {copied ? "已复制" : t}
      </button>
      {err && <StateView kind="error" title={err} />}
    </div>
  );
}

// ---- 音频：原生 <audio> + 连续播放队列 ----
function AudioQueue({ root, dir, files, single }: { root: MediaRoot; dir: string; files: string[]; single?: string }) {
  const urls = useMemo(
    () => (single ? [single] : files.map((f) => encodeMediaUrl(root, dir ? `${dir}/${f}` : f))),
    [root, dir, files, single],
  );
  const [i, setI] = useState(0);
  const [err, setErr] = useState<string | null>(null);
  const ref = useRef<HTMLAudioElement>(null);
  const listRef = useRef<HTMLOListElement>(null);
  const autoplay = useRef(false);
  useEffect(() => {
    setErr(null);
    if (autoplay.current) void ref.current?.play().catch(() => {});
  }, [i]);
  useEffect(() => {
    const active = listRef.current?.querySelector("li.current");
    if (active instanceof HTMLElement) {
      active.scrollIntoView({ block: "nearest", behavior: prefersReducedMotion() ? "auto" : "smooth" });
    }
  }, [i]);
  return (
    <div className="audio-wrap">
      <audio
        ref={ref}
        src={urls[i]}
        controls
        data-testid="audio"
        onError={() => setErr(mediaErrorText(ref.current?.error?.code))}
        onEnded={() => {
          if (i + 1 < urls.length) {
            autoplay.current = true;
            setI(i + 1);
          }
        }}
      />
      {err && (
        <div className="notice notice--err ui-error-shake" role="alert">
          <Icon name="alert" size="sm" />
          <span>{err}</span>
        </div>
      )}
      {!single && (
        <ol className="queue" ref={listRef} data-testid="audio-queue">
          {files.map((f, k) => (
            <li key={f} className={k === i ? "current" : ""}>
              <button
                type="button"
                className="ui-row"
                aria-current={k === i ? "true" : undefined}
                onClick={() => {
                  autoplay.current = true;
                  setI(k);
                }}
              >
                {f}
              </button>
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}

/** 将容器内局部矩形转为视口矩形并裁切到容器可视范围，避免缩放/平移后批注气泡飘出预览窗；容器不可见时返回 null */
function toClampedVirtualRect(box: NormalizedBox, imgRect: DisplayRect, wrapEl: HTMLElement | null): VirtualRect | null {
  if (!wrapEl || imgRect.width <= 0 || imgRect.height <= 0) return null;
  const wrap = wrapEl.getBoundingClientRect();
  if (wrap.width <= 0 || wrap.height <= 0) return null;
  const r = normBoxToDisplayRect(box, imgRect);
  const rawLeft = wrap.left + r.left;
  const rawTop = wrap.top + r.top;
  const rawRight = rawLeft + r.width;
  const rawBottom = rawTop + r.height;
  const left = Math.max(wrap.left + 4, Math.min(wrap.right - 4, rawLeft));
  const right = Math.max(left, Math.min(wrap.right - 4, rawRight));
  const top = Math.max(wrap.top + 4, Math.min(wrap.bottom - 4, rawTop));
  const bottom = Math.max(top, Math.min(wrap.bottom - 4, rawBottom));
  return { left, top, right, bottom, width: Math.max(1, right - left), height: Math.max(1, bottom - top) };
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target.isContentEditable;
}

function isPinElement(event: MouseEvent): boolean {
  return event.target instanceof Element && event.target.closest(".image-annot-pin") !== null;
}

/** 框选最小拖拽距离（CSS 像素）：防轻点误触发批注弹窗 */
const MIN_DRAW_DRAG_PX = 8;

// ---- 图片：光标锚定比例缩放 + 指针捕获直接跟手平移 + 归一化坐标框选批注 ----
function ImagePreview({
  url,
  target,
  visible = true,
  annotations = [],
  onAddAnnotation,
  onUpdateAnnotation,
  onDeleteAnnotation,
  onFocusComposer,
}: {
  url: string;
  target?: { root: MediaRoot; rel: string };
  visible?: boolean;
  annotations?: readonly DraftRegionComment[];
  onAddAnnotation?: (item: ImageAnnotation) => string | null;
  onUpdateAnnotation?: (id: string, comment: string) => void;
  onDeleteAnnotation?: (id: string) => void;
  onFocusComposer?: () => void;
}) {
  const canAnnotate = Boolean(target && onAddAnnotation);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const draftInputRef = useRef<HTMLTextAreaElement | null>(null);
  const editInputRef = useRef<HTMLTextAreaElement | null>(null);
  const pointerInWrapRef = useRef(false);
  const spacePanActiveRef = useRef(false);
  const [view, setView] = useState({ z: 1, x: 0, y: 0 });
  const viewRef = useRef(view);
  viewRef.current = view;
  const [mode, setMode] = useState<"annotate" | "pan">(() => (canAnnotate ? "annotate" : "pan"));
  const [spacePan, setSpacePan] = useState(false);
  const [showBoxes, setShowBoxes] = useState(true);
  const [dragging, setDragging] = useState(false);
  const [imgLoaded, setImgLoaded] = useState(false);
  const [imgErr, setImgErr] = useState(false);
  const [wrapSize, setWrapSize] = useState({ w: 0, h: 0 });
  const [natSize, setNatSize] = useState({ w: 0, h: 0 });
  const [drawBox, setDrawBox] = useState<NormalizedBox | null>(null);
  const [draftPopover, setDraftPopover] = useState<{ box: NormalizedBox; text: string } | null>(null);
  const [activePinId, setActivePinId] = useState<string | null>(null);
  const [editingPin, setEditingPin] = useState(false);
  const [editText, setEditText] = useState("");
  const [capWarn, setCapWarn] = useState<string | null>(null);
  const [deletedAnnot, setDeletedAnnot] = useState<ImageAnnotation | null>(null);
  const deleteUndoTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // ⌘J 收起预览栏时不卸载组件：必须立即关闭 Portal 浮层与 Space 平移态，防止浮层悬空残留
  useEffect(() => {
    if (visible) return;
    pointerInWrapRef.current = false;
    spacePanActiveRef.current = false;
    setSpacePan(false);
    setDrawBox(null);
    setDraftPopover(null);
    setActivePinId(null);
    setEditingPin(false);
  }, [visible]);

  const drag = useRef<
    | { kind: "pan"; id: number; sx: number; sy: number; ox: number; oy: number }
    | { kind: "draw"; id: number; sx: number; sy: number; startNx: number; startNy: number }
    | null
  >(null);
  const resetRafRef = useRef<number | null>(null);

  const cancelResetAnim = () => {
    if (resetRafRef.current !== null) {
      window.cancelAnimationFrame(resetRafRef.current);
      resetRafRef.current = null;
    }
  };

  /** 可打断 rAF 阻尼插值复位：图片、SVG 框选与角标逐帧同步归位，零错位 */
  const reset = () => {
    cancelResetAnim();
    if (prefersReducedMotion()) {
      setView({ z: 1, x: 0, y: 0 });
      return;
    }
    const from = viewRef.current;
    const t0 = performance.now();
    const tick = (now: number) => {
      const p = Math.min(1, (now - t0) / MOTION_BASE);
      const ease = 1 - (1 - p) ** 3;
      setView({
        z: from.z + (1 - from.z) * ease,
        x: from.x * (1 - ease),
        y: from.y * (1 - ease),
      });
      if (p < 1) {
        resetRafRef.current = window.requestAnimationFrame(tick);
      } else {
        resetRafRef.current = null;
      }
    };
    resetRafRef.current = window.requestAnimationFrame(tick);
  };

  useEffect(() => {
    return () => {
      cancelResetAnim();
      if (deleteUndoTimerRef.current !== null) clearTimeout(deleteUndoTimerRef.current);
    };
  }, []);

  // 追踪预览容器尺寸：窗口缩放、分隔条拖拽时 SVG 选区与角标同步贴合图片，零偏移
  useLayoutEffect(() => {
    const el = wrapRef.current;
    if (!el) return;
    const sync = () => setWrapSize({ w: el.clientWidth, h: el.clientHeight });
    sync();
    const ro = new ResizeObserver(sync);
    ro.observe(el);
    return () => ro.disconnect();
  }, [imgErr]);

  // 框选模式下按住 Space 临时切平移，松手恢复框选；
  // 仅在 annotate 模式、预览可见、非浮层/模态焦点且不劫持他栏交互按钮时接管，
  // 并在 keydown + keyup 双双 preventDefault 阻止预览工具栏聚焦按钮误触发 click 与中栏误滚屏
  useEffect(() => {
    if (!canAnnotate || !visible || mode !== "annotate") {
      spacePanActiveRef.current = false;
      setSpacePan(false);
      return;
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.code !== "Space" || isEditableTarget(e.target)) return;
      if (document.querySelector(".ui-modal-backdrop")) return;
      const targetEl = e.target instanceof Element ? e.target : null;
      if (targetEl?.closest(".ui-popover, .ui-modal-backdrop") !== null && targetEl !== null) return;
      const stageEl = stageRef.current;
      const inStage = stageEl !== null && e.target instanceof Node && stageEl.contains(e.target);
      // 焦点落在左/中栏其他面板的交互控件（如审批卡按钮）上时，即便鼠标停在图片上也绝不吞掉 Space
      if (!inStage && targetEl?.closest("button, a, [role='button'], [role='menuitem']") !== null && targetEl !== null) {
        return;
      }
      if (!pointerInWrapRef.current && !inStage) return;
      e.preventDefault();
      if (!e.repeat) {
        spacePanActiveRef.current = true;
        setSpacePan(true);
      }
    };
    const onKeyUp = (e: KeyboardEvent) => {
      if (e.code !== "Space") return;
      if (!spacePanActiveRef.current) return;
      e.preventDefault();
      spacePanActiveRef.current = false;
      setSpacePan(false);
    };
    const onBlur = () => {
      spacePanActiveRef.current = false;
      setSpacePan(false);
    };
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("keyup", onKeyUp);
    window.addEventListener("blur", onBlur);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("keyup", onKeyUp);
      window.removeEventListener("blur", onBlur);
    };
  }, [canAnnotate, visible, mode]);

  // 非 passive 滚轮监听：按 deltaY 比例缩放并以鼠标光标位置为缩放锚点
  useEffect(() => {
    const el = wrapRef.current;
    if (!el) return;
    const onWheel = (e: globalThis.WheelEvent) => {
      e.preventDefault();
      cancelResetAnim();
      const rect = el.getBoundingClientRect();
      const cx = e.clientX - (rect.left + rect.width / 2);
      const cy = e.clientY - (rect.top + rect.height / 2);
      const sensitivity = e.ctrlKey ? 0.01 : 0.0025;
      const factor = Math.exp(-e.deltaY * sensitivity);
      setView((v) => {
        const nz = Math.min(20, Math.max(0.1, v.z * factor));
        const ratio = nz / v.z;
        return {
          z: nz,
          x: cx - (cx - v.x) * ratio,
          y: cy - (cy - v.y) * ratio,
        };
      });
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, []);

  const imgRect = useMemo(
    () => imageDisplayRect(wrapSize.w, wrapSize.h, natSize.w, natSize.h, view),
    [wrapSize.w, wrapSize.h, natSize.w, natSize.h, view],
  );

  const currentItems = useMemo(() => {
    if (!target) return [] as { item: DraftRegionComment; globalIdx: number }[];
    const out: { item: DraftRegionComment; globalIdx: number }[] = [];
    for (let i = 0; i < annotations.length; i += 1) {
      const a = annotations[i];
      if (a.root === target.root && a.rel === target.rel) {
        out.push({ item: a, globalIdx: i + 1 });
      }
    }
    return out;
  }, [annotations, target]);

  const activePin = useMemo(
    () => (activePinId ? currentItems.find((x) => x.item.id === activePinId) ?? null : null),
    [activePinId, currentItems],
  );

  useEffect(() => {
    if (activePinId && !activePin) {
      setActivePinId(null);
      setEditingPin(false);
    }
  }, [activePin, activePinId]);

  const effectivePan = !canAnnotate || mode === "pan" || spacePan;

  const onPointerDown = (e: PointerEvent<HTMLDivElement>) => {
    if ((e.target as HTMLElement).closest("button")) return;
    const wantPan = e.button === 1 || (e.button === 0 && effectivePan);
    if (wantPan) {
      cancelResetAnim();
      e.currentTarget.setPointerCapture(e.pointerId);
      drag.current = { kind: "pan", id: e.pointerId, sx: e.clientX, sy: e.clientY, ox: view.x, oy: view.y };
      setDragging(true);
      return;
    }
    if (e.button !== 0 || !canAnnotate || imgRect.width <= 0 || imgRect.height <= 0) return;
    const wrapEl = wrapRef.current;
    if (!wrapEl) return;
    const pt = clientToNormalized(e.clientX, e.clientY, wrapEl.getBoundingClientRect(), imgRect);
    if (!pt) return;
    cancelResetAnim();
    setActivePinId(null);
    setEditingPin(false);
    setDraftPopover(null);
    setCapWarn(null);
    e.currentTarget.setPointerCapture(e.pointerId);
    drag.current = { kind: "draw", id: e.pointerId, sx: e.clientX, sy: e.clientY, startNx: pt.nx, startNy: pt.ny };
    setDragging(true);
    setDrawBox(null);
  };

  const onPointerMove = (e: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d || d.id !== e.pointerId) return;
    if (d.kind === "pan") {
      setView((v) => ({ ...v, x: d.ox + (e.clientX - d.sx), y: d.oy + (e.clientY - d.sy) }));
      return;
    }
    const wrapEl = wrapRef.current;
    if (!wrapEl) return;
    const pt = clientToNormalized(e.clientX, e.clientY, wrapEl.getBoundingClientRect(), imgRect);
    if (!pt) return;
    setDrawBox(clampNormalizedBox(d.startNx, d.startNy, pt.nx, pt.ny));
  };

  const finishDrag = (e: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d || d.id !== e.pointerId) return;
    drag.current = null;
    if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId);
    setDragging(false);
    if (d.kind !== "draw") return;
    const dist = Math.hypot(e.clientX - d.sx, e.clientY - d.sy);
    const wrapEl = wrapRef.current;
    const pt = wrapEl ? clientToNormalized(e.clientX, e.clientY, wrapEl.getBoundingClientRect(), imgRect) : null;
    const box = pt && dist >= MIN_DRAW_DRAG_PX ? clampNormalizedBox(d.startNx, d.startNy, pt.nx, pt.ny) : null;
    setDrawBox(null);
    if (!box) return;
    if (annotations.length >= MAX_REGION_COMMENTS_PER_MESSAGE) {
      setCapWarn(`单次最多附 ${MAX_REGION_COMMENTS_PER_MESSAGE} 处区域批注，请先发送或删减后再标。`);
      return;
    }
    setShowBoxes(true);
    setDraftPopover({ box, text: "" });
  };

  /** pointercancel / lostpointercapture 属于被系统手势或切窗中断：只清理临时态，绝不误弹批注窗 */
  const cancelDrag = (e: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d || d.id !== e.pointerId) return;
    drag.current = null;
    if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId);
    setDragging(false);
    setDrawBox(null);
  };

  const saveDraft = () => {
    if (!draftPopover || !target || !onAddAnnotation) return;
    const comment = draftPopover.text.trim();
    if (!comment) return;
    if (comment.length > COMMENT_MAX_CHARS) {
      setCapWarn(`单条批注不能超过 ${COMMENT_MAX_CHARS} 字（当前 ${comment.length} 字）。`);
      return;
    }
    const err = onAddAnnotation({
      root: target.root,
      rel: target.rel,
      ...draftPopover.box,
      comment,
    });
    if (err) {
      setCapWarn(err);
      return;
    }
    setDraftPopover(null);
    setCapWarn(null);
  };

  const moved = Math.abs(view.z - 1) > 0.005 || Math.abs(view.x) > 0.5 || Math.abs(view.y) > 0.5;
  const pill = usePresence(moved, MOTION_EXIT);
  const currentBump = useCountBump(currentItems.length);
  const totalBump = useCountBump(annotations.length);
  const draftAnchorRect = visible && draftPopover ? toClampedVirtualRect(draftPopover.box, imgRect, wrapRef.current) : null;
  const activePinAnchorRect = visible && activePin ? toClampedVirtualRect(activePin.item, imgRect, wrapRef.current) : null;
  const previewDrawBox = drawBox ?? draftPopover?.box ?? null;

  if (imgErr) {
    return <StateView kind="error" title="图片无法加载" detail="请确认文件存在且格式受支持（PNG / JPEG / WebP）。" />;
  }

  return (
    <div ref={stageRef} className="image-stage">
      {canAnnotate && (
        <div className="image-toolbar" data-testid="image-annot-toolbar">
          <SegmentedBar activeKey={mode} label="图片交互模式">
            <button
              type="button"
              aria-pressed={mode === "annotate"}
              data-testid="image-mode-annotate"
              onClick={() => setMode("annotate")}
            >
              <Icon name="crop" size="sm" />
              框选批注
            </button>
            <button
              type="button"
              aria-pressed={mode === "pan"}
              data-testid="image-mode-pan"
              onClick={() => setMode("pan")}
            >
              <Icon name="hand" size="sm" />
              平移
            </button>
          </SegmentedBar>
          <span className="image-toolbar-hint">
            {mode === "annotate" ? "拖拽框选 · 按住空格平移 · 滚轮缩放" : "拖拽平移 · 双击复位 · 滚轮缩放"}
          </span>
          <span className="spacer" />
          {currentItems.length > 0 && (
            <button
              type="button"
              className="ui-btn ui-btn--ghost ui-btn--sm"
              aria-pressed={showBoxes}
              data-testid="image-toggle-boxes"
              title={showBoxes ? "暂时隐藏框选标记" : "显示框选标记"}
              onClick={() => setShowBoxes((v) => !v)}
            >
              <IconSwap
                active={showBoxes ? "on" : "off"}
                items={[
                  { key: "on", icon: <Icon name="eye" size="sm" /> },
                  { key: "off", icon: <Icon name="eye-off" size="sm" /> },
                ]}
              />
              本图 <span className="ui-count" data-bump={currentBump ? "1" : undefined}>{currentItems.length}</span> 处
            </button>
          )}
          {annotations.length > 0 && (
            <button
              type="button"
              className="ui-btn ui-btn--ghost ui-btn--sm image-toolbar-count"
              data-testid="image-annot-summary-btn"
              title="跳转到输入框查看并发送全部图片批注"
              onClick={() => onFocusComposer?.()}
            >
              待发 <span className="ui-count" data-bump={totalBump ? "1" : undefined}>{annotations.length}/{MAX_REGION_COMMENTS_PER_MESSAGE}</span>（{countUniqueImages(annotations)} 图）
            </button>
          )}
        </div>
      )}
      <Disclosure open={capWarn !== null} keepLastContent>
        {capWarn && (
          <div className="image-annot-warn ui-error-shake" role="alert" data-testid="image-annot-warn">
            <Icon name="alert" size="sm" />
            <span>{capWarn}</span>
            <span className="spacer" />
            <button type="button" className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon" aria-label="关闭提示" onClick={() => setCapWarn(null)}>
              <Icon name="close" size="sm" />
            </button>
          </div>
        )}
      </Disclosure>
      <Disclosure open={deletedAnnot !== null} keepLastContent>
        {deletedAnnot && (
          <div className="composer-undo-bar ui-card-enter" role="status" data-testid="image-annot-undo">
            <Icon name="info" size="sm" />
            <span className="composer-undo-text">已删除区域批注</span>
            <button
              type="button"
              className="ui-btn ui-btn--ghost ui-btn--sm"
              data-testid="image-annot-undo-btn"
              onClick={() => {
                if (deleteUndoTimerRef.current !== null) {
                  clearTimeout(deleteUndoTimerRef.current);
                  deleteUndoTimerRef.current = null;
                }
                const saved = deletedAnnot;
                setDeletedAnnot(null);
                const err = onAddAnnotation?.(saved);
                if (err) setCapWarn(err);
              }}
            >
              <Icon name="undo" size="sm" />
              撤销
            </button>
            <button
              type="button"
              className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon"
              aria-label="关闭撤销提示"
              onClick={() => {
                if (deleteUndoTimerRef.current !== null) {
                  clearTimeout(deleteUndoTimerRef.current);
                  deleteUndoTimerRef.current = null;
                }
                setDeletedAnnot(null);
              }}
            >
              <Icon name="close" size="sm" />
            </button>
          </div>
        )}
      </Disclosure>
      <div
        ref={wrapRef}
        className="image-wrap"
        data-mode={effectivePan ? "pan" : "annotate"}
        data-dragging={dragging ? "1" : "0"}
        onPointerEnter={() => {
          pointerInWrapRef.current = true;
        }}
        onPointerLeave={() => {
          pointerInWrapRef.current = false;
        }}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={finishDrag}
        onPointerCancel={cancelDrag}
        onLostPointerCapture={cancelDrag}
        onDoubleClick={() => {
          if (effectivePan) reset();
        }}
      >
        <img
          src={url}
          alt=""
          draggable={false}
          data-testid="image"
          data-loaded={imgLoaded ? "1" : "0"}
          onLoad={(e) => {
            setNatSize({ w: e.currentTarget.naturalWidth, h: e.currentTarget.naturalHeight });
            setImgLoaded(true);
          }}
          onError={() => setImgErr(true)}
          style={{ transform: `translate(${view.x}px, ${view.y}px) scale(${view.z})` }}
        />
        {canAnnotate && imgRect.width > 0 && imgRect.height > 0 && (currentItems.length > 0 || previewDrawBox !== null) && (
          <svg
            className="image-annot-svg"
            aria-hidden="true"
            data-testid="image-annot-svg"
            data-hidden={!showBoxes && previewDrawBox === null ? "1" : "0"}
          >
            {showBoxes && currentItems.map(({ item }) => {
              const r = normBoxToDisplayRect(item, imgRect);
              const active = activePinId === item.id;
              return (
                <rect
                  key={item.id}
                  x={r.left}
                  y={r.top}
                  width={Math.max(1, r.width)}
                  height={Math.max(1, r.height)}
                  rx={3}
                  className={active ? "image-annot-rect image-annot-rect--active" : "image-annot-rect"}
                />
              );
            })}
            {previewDrawBox && (() => {
              const r = normBoxToDisplayRect(previewDrawBox, imgRect);
              return (
                <rect
                  x={r.left}
                  y={r.top}
                  width={Math.max(1, r.width)}
                  height={Math.max(1, r.height)}
                  rx={3}
                  className="image-annot-rect image-annot-rect--draft"
                />
              );
            })()}
          </svg>
        )}
        {canAnnotate && currentItems.length > 0 && imgRect.width > 0 && imgRect.height > 0 && (
          <div className="image-annot-pins" data-hidden={showBoxes ? "0" : "1"} inert={!showBoxes}>
            {currentItems.map(({ item, globalIdx }) => {
              const r = normBoxToDisplayRect(item, imgRect);
              const pos = computePinPlacement(r, wrapSize.w, wrapSize.h);
              if (!pos) return null;
              const active = activePinId === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  className={`image-annot-pin${active ? " image-annot-pin--active" : ""}`}
                  data-testid="image-annot-pin"
                  data-index={String(globalIdx)}
                  title={`#${globalIdx} ${item.comment}`}
                  style={{ transform: `translate(${pos.x}px, ${pos.y}px)` }}
                  onClick={() => {
                    setDraftPopover(null);
                    setEditingPin(false);
                    setEditText(item.comment);
                    setActivePinId((cur) => (cur === item.id ? null : item.id));
                  }}
                >
                  <span className="image-annot-pin-inner">#{globalIdx}</span>
                </button>
              );
            })}
          </div>
        )}
        {pill.mounted && (
          <button
            ref={pill.ref}
            type="button"
            className="image-zoom-pill"
            data-status={pill.status}
            data-testid="image-zoom-reset"
            title="点击复位缩放与位置"
            onClick={reset}
          >
            {Math.round(view.z * 100)}% · 复位
          </button>
        )}
      </div>

      {canAnnotate && (
        <FloatingAnchor
          open={visible && draftPopover !== null}
          anchorRect={draftAnchorRect}
          getAnchorRect={() => (visible && draftPopover ? toClampedVirtualRect(draftPopover.box, imgRect, wrapRef.current) : null)}
          contextElement={wrapRef.current}
          onOpenChange={(next) => {
            if (!next) setDraftPopover(null);
          }}
          placement="bottom-start"
          offsetPx={8}
          manageFocus={true}
          initialFocus={draftInputRef}
          className="ui-popover image-annot-pop"
          testId="image-annot-draft-pop"
          ariaLabel="添加图片区域批注"
        >
          {draftPopover && (
            <div className="image-annot-form">
              <div className="image-annot-pop-head">
                <span className="image-annot-pop-title">区域批注 #{annotations.length + 1}</span>
                <span className="muted image-annot-coords">{formatBoxPercent(draftPopover.box)}</span>
              </div>
              <textarea
                ref={draftInputRef}
                className="ui-textarea image-annot-textarea"
                data-testid="image-annot-input"
                rows={2}
                maxLength={COMMENT_MAX_CHARS}
                placeholder="写下这一区域的修改意见（Enter 保存，Shift+Enter 换行）"
                value={draftPopover.text}
                onChange={(e) => setDraftPopover((cur) => (cur ? { ...cur, text: e.target.value } : null))}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && e.keyCode !== 229) {
                    e.preventDefault();
                    saveDraft();
                  }
                }}
              />
              <div className="image-annot-pop-actions">
                {draftPopover.text.length >= COMMENT_MAX_CHARS - 200 && (
                  <span
                    className={`image-annot-char-count${draftPopover.text.length > COMMENT_MAX_CHARS ? " image-annot-char-count--over" : ""}`}
                  >
                    {draftPopover.text.length}/{COMMENT_MAX_CHARS}
                  </span>
                )}
                <button type="button" className="ui-btn ui-btn--ghost ui-btn--sm" onClick={() => setDraftPopover(null)}>
                  取消
                </button>
                <button
                  type="button"
                  className="ui-btn ui-btn--primary ui-btn--sm"
                  data-testid="image-annot-save"
                  disabled={draftPopover.text.trim() === "" || draftPopover.text.trim().length > COMMENT_MAX_CHARS}
                  onClick={saveDraft}
                >
                  保存批注
                </button>
              </div>
            </div>
          )}
        </FloatingAnchor>
      )}

      {canAnnotate && (
        <FloatingAnchor
          open={visible && activePin !== null}
          anchorRect={activePinAnchorRect}
          getAnchorRect={() => (visible && activePin ? toClampedVirtualRect(activePin.item, imgRect, wrapRef.current) : null)}
          contextElement={wrapRef.current}
          ignoreOutsidePress={isPinElement}
          onOpenChange={(next) => {
            if (!next) {
              setActivePinId(null);
              setEditingPin(false);
            }
          }}
          placement="bottom-start"
          offsetPx={8}
          manageFocus={editingPin}
          initialFocus={editingPin ? editInputRef : -1}
          className="ui-popover image-annot-pop"
          testId="image-annot-view-pop"
          ariaLabel="查看或编辑区域批注"
        >
          {activePin && (
            <div className="image-annot-form">
              <div className="image-annot-pop-head">
                <span className="image-annot-pop-title">区域 #{activePin.globalIdx}</span>
                <span className="muted image-annot-coords">{formatBoxPercent(activePin.item)}</span>
              </div>
              {editingPin ? (
                <>
                  <textarea
                    ref={editInputRef}
                    className="ui-textarea image-annot-textarea"
                    data-testid="image-annot-edit-input"
                    rows={2}
                    maxLength={COMMENT_MAX_CHARS}
                    value={editText}
                    onChange={(e) => setEditText(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && e.keyCode !== 229) {
                        e.preventDefault();
                        const next = editText.trim();
                        if (next && next.length <= COMMENT_MAX_CHARS) {
                          onUpdateAnnotation?.(activePin.item.id, next);
                          setEditingPin(false);
                        }
                      }
                    }}
                  />
                  <div className="image-annot-pop-actions">
                    {editText.length >= COMMENT_MAX_CHARS - 200 && (
                      <span
                        className={`image-annot-char-count${editText.length > COMMENT_MAX_CHARS ? " image-annot-char-count--over" : ""}`}
                      >
                        {editText.length}/{COMMENT_MAX_CHARS}
                      </span>
                    )}
                    <button
                      type="button"
                      className="ui-btn ui-btn--ghost ui-btn--sm"
                      onClick={() => {
                        setEditText(activePin.item.comment);
                        setEditingPin(false);
                      }}
                    >
                      取消
                    </button>
                    <button
                      type="button"
                      className="ui-btn ui-btn--primary ui-btn--sm"
                      data-testid="image-annot-edit-save"
                      disabled={editText.trim() === "" || editText.trim().length > COMMENT_MAX_CHARS}
                      onClick={() => {
                        const next = editText.trim();
                        if (!next || next.length > COMMENT_MAX_CHARS) return;
                        onUpdateAnnotation?.(activePin.item.id, next);
                        setEditingPin(false);
                      }}
                    >
                      保存
                    </button>
                  </div>
                </>
              ) : (
                <>
                  <div className="image-annot-comment-body" data-testid="image-annot-comment-body">
                    {activePin.item.comment}
                  </div>
                  <div className="image-annot-pop-actions">
                    <button
                      type="button"
                      className="ui-btn ui-btn--ghost ui-btn--sm"
                      data-testid="image-annot-edit-btn"
                      onClick={() => {
                        setEditText(activePin.item.comment);
                        setEditingPin(true);
                      }}
                    >
                      <Icon name="pen" size="sm" />
                      编辑
                    </button>
                    <button
                      type="button"
                      className="ui-btn ui-btn--ghost ui-btn--sm image-annot-del-btn"
                      data-testid="image-annot-delete-btn"
                      onClick={() => {
                        const { id, ...saved } = activePin.item;
                        onDeleteAnnotation?.(id);
                        setActivePinId(null);
                        if (deleteUndoTimerRef.current !== null) clearTimeout(deleteUndoTimerRef.current);
                        setDeletedAnnot(saved);
                        deleteUndoTimerRef.current = setTimeout(() => {
                          deleteUndoTimerRef.current = null;
                          setDeletedAnnot(null);
                        }, 5000);
                      }}
                    >
                      <Icon name="trash" size="sm" />
                      删除
                    </button>
                  </div>
                </>
              )}
            </div>
          )}
        </FloatingAnchor>
      )}
    </div>
  );
}

// ---- markdown 渲染（html:false，链接不导航）：PreviewPane 是唯一持有 markdown-it 的文件（TG-13）。
// Spec 11 的编辑器预览也复用本组件（同一渲染参数），避免第二份 markdown 实现。
export const MarkdownBody = memo(function MarkdownBody({ text }: { text: string }) {
  const html = useMemo(() => renderMarkdown(text), [text]);
  return (
    <div
      className="markdown"
      data-testid="markdown"
      onClick={(e) => {
        if ((e.target as HTMLElement).closest("a")) e.preventDefault(); // 链接点击不导航
      }}
      dangerouslySetInnerHTML={{ __html: html }}
    />
  );
});

/** D46：对话区的助手回复（answer / wrapup）。卡片、本地说明、工具原文仍是纯文本。
 *  D76：代码块的「复制」按钮由宿主在渲染后挂上（useCodeCopyButtons），不进 renderChatMarkdown 的输出。 */
export const ChatMarkdown = memo(function ChatMarkdown({ text }: { text: string }) {
  const html = useMemo(() => renderChatMarkdown(text), [text]);
  const ref = useCodeCopyButtons(html);
  return <div ref={ref} className="markdown chat-md" data-testid="chat-markdown" dangerouslySetInnerHTML={{ __html: html }} />;
});

// ---- 文本：md 渲染（html:false）、json 折叠树、其余纯文本；超 5 MiB 截断 ----
function TextPreview({ url, name, size }: { url: string; name: string; size: number | null }) {
  const [text, setText] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [retryCount, setRetryCount] = useState(0);
  const truncated = size !== null && size > TEXT_PREVIEW_MAX_BYTES;
  useEffect(() => {
    const ac = new AbortController();
    setText(null);
    setErr(null);
    const headers: Record<string, string> = truncated ? { Range: `bytes=0-${TEXT_PREVIEW_MAX_BYTES - 1}` } : {};
    fetch(url, { signal: ac.signal, headers })
      .then(async (r) => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        setText(await r.text());
      })
      .catch((e: unknown) => {
        if (!ac.signal.aborted) setErr(e instanceof Error ? e.message : String(e));
      });
    return () => ac.abort();
  }, [url, truncated, retryCount]);
  if (err) {
    return (
      <div className="pane-crash">
        <StateView kind="error" title={`读取失败：${err}`} />
        <button type="button" className="ui-btn ui-btn--sm" onClick={() => setRetryCount((n) => n + 1)}>
          重试
        </button>
      </div>
    );
  }
  if (text === null) return <StateView kind="loading" title="读取中…" />;
  const kind = previewKind(name);
  return (
    <div className="text-wrap">
      {truncated && (
        <div className="notice" data-testid="truncated">
          <Icon name="info" size="sm" />
          文件超过 5 MiB，只显示前 5 MiB 原文
        </div>
      )}
      {kind === "markdown" && !truncated ? (
        <MarkdownBody text={text} />
      ) : kind === "json" && !truncated ? (
        <JsonView text={text} />
      ) : (
        <pre className="plain" data-testid="plain">{text}</pre>
      )}
    </div>
  );
}

/** 数字按源码原文显示：纳秒 mtime 超过 2^53，经 double 显示就是错的（§3.1 规则 8 同一教训） */
class RawNumber {
  constructor(readonly text: string) {}
}
type SourceReviver = (key: string, value: unknown, ctx?: { source?: string }) => unknown;
const parseKeepingNumbers = (text: string): unknown =>
  (JSON.parse as unknown as (t: string, r: SourceReviver) => unknown)(text, (_k, v, ctx) =>
    typeof v === "number" ? new RawNumber(ctx?.source ?? String(v)) : v,
  );

function JsonView({ text }: { text: string }) {
  const parsed = useMemo(() => {
    try {
      return { ok: true as const, v: parseKeepingNumbers(text) };
    } catch (e) {
      return { ok: false as const, e: e instanceof Error ? e.message : String(e) };
    }
  }, [text]);
  if (!parsed.ok) {
    return (
      <>
        <div className="notice notice--warn">
          <Icon name="alert" size="sm" />
          JSON 解析失败（已回退为原文显示）：{parsed.e}
        </div>
        <pre className="plain">{text}</pre>
      </>
    );
  }
  return (
    <div className="json" data-testid="json">
      <JsonNode k={null} v={parsed.v} depth={0} />
    </div>
  );
}

function JsonNode({ k, v, depth }: { k: string | null; v: unknown; depth: number }): ReactNode {
  const [open, setOpen] = useState(depth < 2);
  const label = k === null ? null : <span className="j-key">{JSON.stringify(k)}: </span>;
  if (v instanceof RawNumber) {
    return (
      <div className="j-leaf">
        {label}
        <span className="j-num">{v.text}</span>
      </div>
    );
  }
  if (v !== null && typeof v === "object") {
    const entries = Array.isArray(v) ? v.map((x, i) => [String(i), x] as const) : Object.entries(v as Record<string, unknown>);
    const [l, r] = Array.isArray(v) ? ["[", "]"] : ["{", "}"];
    return (
      <div className="j-node">
        <button type="button" className="j-toggle" data-testid="json-toggle" aria-expanded={open} onClick={() => setOpen(!open)}>
          <span className="ui-chev" data-open={open ? "1" : "0"}><Icon name="chevron-right" size="sm" /></span>
          {label}
          <span>{l}</span>
          {!open && <span className="j-collapsed"> …{entries.length} 项 {r}</span>}
        </button>
        <Disclosure open={open}>
          {() => (
            <>
              <div className="j-children">
                {entries.map(([ck, cv]) => (
                  <JsonNode key={ck} k={Array.isArray(v) ? null : ck} v={cv} depth={depth + 1} />
                ))}
              </div>
              <div>{r}</div>
            </>
          )}
        </Disclosure>
      </div>
    );
  }
  const cls = typeof v === "string" ? "j-str" : "j-lit";
  return (
    <div className="j-leaf">
      {label}
      <span className={cls}>{JSON.stringify(v)}</span>
    </div>
  );
}
