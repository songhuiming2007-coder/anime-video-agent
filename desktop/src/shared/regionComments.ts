// 图片预览区域批注（Region Comment）：归一化坐标、屏幕几何映射、入站校验与草稿辅助（零 DOM / Node 依赖，TG-3）。
//
// 为什么统一用 [0, 1] 归一化坐标：
// 窗口缩放、预览栏分隔条拖拽、图片滚轮缩放/平移时，前端直接用原图尺寸与容器尺寸映射显示矩形，
// 零偏移、不依赖 DOM 回流；Python 侧用原图像素尺寸乘以归一化坐标并 clamp 裁切，两端几何口径完全一致。
import { extOf, MEDIA_ROOTS, relPathProblem, type MediaRoot } from "./mediaUrl";

/** 单条消息允许附带的图片区域批注上限（与 Python vision.py 保持一致，超限明确提示/拒收，绝不静默丢弃） */
export const MAX_REGION_COMMENTS_PER_MESSAGE = 12;
/** 归一化框最小宽/高：滤除误点击 1px 退化框，同时允许 4K 图上标出约 8px 的细节文字 */
export const MIN_BOX_NORM = 0.002;
/** 单条批注正文字符上限：防止异常粘贴撑爆 1 MiB 入站帧上限 */
export const COMMENT_MAX_CHARS = 2000;
/** 相对路径字符上限 */
export const REL_MAX_CHARS = 512;
/** 单段路径 UTF-8 字节上限（APFS / POSIX 限制，提前拒收防后端 ENAMETOOLONG） */
export const MAX_PATH_SEG_BYTES = 255;

const UTF8 = new TextEncoder();
const ALLOWED_IMAGE_EXTS: ReadonlySet<string> = new Set([".png", ".jpg", ".jpeg", ".webp"]);
const ALLOWED_ANNOTATION_KEYS: ReadonlySet<string> = new Set(["root", "rel", "x", "y", "w", "h", "comment"]);
const EPS = 1e-6;

export interface NormalizedBox {
  x: number;
  y: number;
  w: number;
  h: number;
}

/** 线协议与历史回放共用的图片区域批注（只含 root+rel、归一化坐标与批注文本，不含绝对路径与图片字节） */
export interface ImageAnnotation extends NormalizedBox {
  root: MediaRoot;
  rel: string;
  comment: string;
}

/** 渲染进程草稿态批注（带本地 id，发给 host 前由 stripDraftAnnotations 剥离 id） */
export interface DraftRegionComment extends ImageAnnotation {
  id: string;
}

export interface DisplayRect {
  left: number;
  top: number;
  width: number;
  height: number;
}

export interface ImageViewTransform {
  x: number;
  y: number;
  z: number;
}

function round4(n: number): number {
  return Math.round(n * 10000) / 10000;
}

function clamp01(n: number): number {
  if (n <= 0) return 0;
  if (n >= 1) return 1;
  return n;
}

/** 由任意两点归一化坐标生成裁剪到 [0, 1] 的合法选区；面积过小或含非有限数时返回 null。 */
export function clampNormalizedBox(x1: number, y1: number, x2: number, y2: number): NormalizedBox | null {
  if (!Number.isFinite(x1) || !Number.isFinite(y1) || !Number.isFinite(x2) || !Number.isFinite(y2)) {
    return null;
  }
  const left = clamp01(Math.min(x1, x2));
  const right = clamp01(Math.max(x1, x2));
  const top = clamp01(Math.min(y1, y2));
  const bottom = clamp01(Math.max(y1, y2));
  const x = round4(left);
  const y = round4(top);
  const w = round4(Math.min(1 - x, right - left));
  const h = round4(Math.min(1 - y, bottom - top));
  if (w < MIN_BOX_NORM || h < MIN_BOX_NORM) return null;
  return { x, y, w, h };
}

/** 严格校验 `conv.send` / 帧里的 `annotations` 数组（host 入口与帧折叠共用）。 */
export function validateImageAnnotations(
  raw: unknown,
): { ok: true; value: ImageAnnotation[] } | { ok: false; error: string } {
  if (!Array.isArray(raw)) return { ok: false, error: "annotations 必须是数组" };
  if (raw.length === 0) return { ok: false, error: "annotations 不能为空数组" };
  if (raw.length > MAX_REGION_COMMENTS_PER_MESSAGE) {
    return {
      ok: false,
      error: `单次最多附带 ${MAX_REGION_COMMENTS_PER_MESSAGE} 处图片区域批注（收到 ${raw.length} 处）`,
    };
  }
  const out: ImageAnnotation[] = [];
  for (let i = 0; i < raw.length; i += 1) {
    const item = raw[i];
    if (item === null || typeof item !== "object" || Array.isArray(item)) {
      return { ok: false, error: `annotations[${i}] 必须是对象` };
    }
    const o = item as Record<string, unknown>;
    for (const k of Object.keys(o)) {
      if (!ALLOWED_ANNOTATION_KEYS.has(k)) {
        return { ok: false, error: `annotations[${i}] 包含未知字段 ${k}` };
      }
    }
    const root = o.root;
    if (typeof root !== "string" || !(MEDIA_ROOTS as readonly string[]).includes(root)) {
      return { ok: false, error: `annotations[${i}].root 非法` };
    }
    const rel = o.rel;
    if (typeof rel !== "string" || rel.length === 0 || rel.length > REL_MAX_CHARS) {
      return { ok: false, error: `annotations[${i}].rel 必须为非空字符串` };
    }
    const relProb = relPathProblem(rel);
    if (relProb !== null) {
      return { ok: false, error: `annotations[${i}].rel 路径非法（${relProb}）` };
    }
    for (const seg of rel.split("/")) {
      if (UTF8.encode(seg).length > MAX_PATH_SEG_BYTES) {
        return { ok: false, error: `annotations[${i}].rel 路径段超过 ${MAX_PATH_SEG_BYTES} 字节上限` };
      }
    }
    if (!ALLOWED_IMAGE_EXTS.has(extOf(rel))) {
      return { ok: false, error: `annotations[${i}].rel 不是受支持的图片格式` };
    }
    const x = o.x;
    const y = o.y;
    const w = o.w;
    const h = o.h;
    if (
      typeof x !== "number" || !Number.isFinite(x) ||
      typeof y !== "number" || !Number.isFinite(y) ||
      typeof w !== "number" || !Number.isFinite(w) ||
      typeof h !== "number" || !Number.isFinite(h)
    ) {
      return { ok: false, error: `annotations[${i}] 坐标必须是有限数字` };
    }
    if (x < 0 || x > 1 || y < 0 || y > 1 || w < MIN_BOX_NORM || w > 1 || h < MIN_BOX_NORM || h > 1) {
      return { ok: false, error: `annotations[${i}] 坐标越界或过小` };
    }
    if (x + w > 1 + EPS || y + h > 1 + EPS) {
      return { ok: false, error: `annotations[${i}] 选区超出图片边界` };
    }
    const comment = o.comment;
    if (typeof comment !== "string" || comment.trim() === "") {
      return { ok: false, error: `annotations[${i}].comment 不能为空` };
    }
    if (comment.length > COMMENT_MAX_CHARS) {
      return { ok: false, error: `annotations[${i}].comment 超过 ${COMMENT_MAX_CHARS} 字上限` };
    }
    const nx = round4(x);
    const ny = round4(y);
    const nw = round4(Math.min(1 - nx, w));
    const nh = round4(Math.min(1 - ny, h));
    if (nw < MIN_BOX_NORM || nh < MIN_BOX_NORM) {
      return { ok: false, error: `annotations[${i}] 选区过小` };
    }
    out.push({
      root: root as MediaRoot,
      rel,
      x: nx,
      y: ny,
      w: nw,
      h: nh,
      comment: comment.trim(),
    });
  }
  return { ok: true, value: out };
}

/** 帧折叠用的宽松解析：非法时返回 undefined，不让整条会话崩溃。 */
export function parseAnnotationsLoose(raw: unknown): ImageAnnotation[] | undefined {
  if (raw === undefined) return undefined;
  const r = validateImageAnnotations(raw);
  return r.ok ? r.value : undefined;
}

/**
 * 与 `.image-wrap img`（`max-width: 100%; max-height: 100%; object-fit: contain` + flex 居中）
 * 精确对齐的基础显示矩形（不含用户平移缩放）。
 */
export function containRect(wrapW: number, wrapH: number, natW: number, natH: number): DisplayRect {
  if (wrapW <= 0 || wrapH <= 0 || natW <= 0 || natH <= 0) {
    return { left: 0, top: 0, width: 0, height: 0 };
  }
  const scale = Math.min(1, wrapW / natW, wrapH / natH);
  const width = natW * scale;
  const height = natH * scale;
  return {
    left: (wrapW - width) / 2,
    top: (wrapH - height) / 2,
    width,
    height,
  };
}

/** 叠加 `transform: translate(view.x, view.y) scale(view.z)`（transform-origin: center）后的图片显示矩形。 */
export function imageDisplayRect(
  wrapW: number,
  wrapH: number,
  natW: number,
  natH: number,
  view: ImageViewTransform,
): DisplayRect {
  const base = containRect(wrapW, wrapH, natW, natH);
  if (base.width <= 0 || base.height <= 0) return base;
  const width = base.width * view.z;
  const height = base.height * view.z;
  return {
    left: wrapW / 2 + view.x - width / 2,
    top: wrapH / 2 + view.y - height / 2,
    width,
    height,
  };
}

/** 将视口指针坐标映射到图片归一化坐标 [0, 1]；imgRect 尚未就绪返回 null。 */
export function clientToNormalized(
  clientX: number,
  clientY: number,
  wrapRect: { left: number; top: number },
  imgRect: DisplayRect,
): { nx: number; ny: number } | null {
  if (imgRect.width <= 0 || imgRect.height <= 0) return null;
  const localX = clientX - wrapRect.left;
  const localY = clientY - wrapRect.top;
  return {
    nx: clamp01((localX - imgRect.left) / imgRect.width),
    ny: clamp01((localY - imgRect.top) / imgRect.height),
  };
}

/** 将归一化选区映射为容器内相对像素矩形（供 SVG 框与悬浮气泡锚点使用）。 */
export function normBoxToDisplayRect(box: NormalizedBox, imgRect: DisplayRect): DisplayRect {
  return {
    left: imgRect.left + box.x * imgRect.width,
    top: imgRect.top + box.y * imgRect.height,
    width: box.w * imgRect.width,
    height: box.h * imgRect.height,
  };
}

/** 从草稿批注剥离本地 id，生成线协议负载（供 Composer 事件处理器直接调用，不含内联循环以守 TG-10）。 */
export function stripDraftAnnotations(drafts: readonly DraftRegionComment[]): ImageAnnotation[] {
  const out: ImageAnnotation[] = [];
  for (const d of drafts) {
    out.push({
      root: d.root,
      rel: d.rel,
      x: d.x,
      y: d.y,
      w: d.w,
      h: d.h,
      comment: d.comment,
    });
  }
  return out;
}

/** 计算 `#N` 编号角标在可视容器内的位置；当选区框完全滑出可视画布时返回 null（不堆叠贴边遮挡画面）。 */
export function computePinPlacement(
  boxRect: DisplayRect,
  wrapW: number,
  wrapH: number,
): { x: number; y: number } | null {
  if (wrapW <= 0 || wrapH <= 0) return null;
  const right = boxRect.left + boxRect.width;
  const bottom = boxRect.top + boxRect.height;
  if (right <= 0 || boxRect.left >= wrapW || bottom <= 0 || boxRect.top >= wrapH) {
    return null;
  }
  const visLeft = Math.max(0, boxRect.left);
  const visTop = Math.max(0, boxRect.top);
  const x = Math.max(4, Math.min(Math.max(4, wrapW - 34), visLeft));
  const preferAbove = boxRect.top >= 24 && boxRect.top <= wrapH - 4;
  const y = preferAbove
    ? boxRect.top - 22
    : Math.max(4, Math.min(Math.max(4, wrapH - 24), visTop + 4));
  return { x, y };
}

/** 发送失败或退回时把批注无损插回草稿队列前部，按 id 去重（绝不静默截断，超限时交由 UI 显式提示删减）。 */
export function restoreRegionDrafts(
  existing: readonly DraftRegionComment[],
  sent: readonly DraftRegionComment[],
): DraftRegionComment[] {
  const seen = new Set<string>();
  const out: DraftRegionComment[] = [];
  for (const item of [...sent, ...existing]) {
    if (seen.has(item.id)) continue;
    seen.add(item.id);
    out.push(item);
  }
  return out;
}

/** 将协议退回的 ImageAnnotation 列表补上本地 id 转成草稿。 */
export function draftsFromAnnotations(items: readonly ImageAnnotation[], idPrefix: string): DraftRegionComment[] {
  return items.map((item, idx) => ({ ...item, id: `${idPrefix}:${idx}` }));
}

export function shortImageName(rel: string): string {
  const slash = rel.lastIndexOf("/");
  return slash >= 0 ? rel.slice(slash + 1) : rel;
}

export function countUniqueImages(items: readonly { root: MediaRoot; rel: string }[]): number {
  const keys = new Set<string>();
  for (const item of items) keys.add(`${item.root}:${item.rel}`);
  return keys.size;
}

export function formatBoxPercent(box: NormalizedBox): string {
  const p = (n: number) => `${Math.round(n * 100)}%`;
  return `${p(box.x)},${p(box.y)} ${p(box.w)}×${p(box.h)}`;
}

export function regionCommentPreview(comment: string, maxChars = 64): string {
  const oneLine = comment.replace(/\s+/g, " ").trim();
  if (oneLine.length <= maxChars) return oneLine;
  return `${oneLine.slice(0, Math.max(1, maxChars - 1))}…`;
}
