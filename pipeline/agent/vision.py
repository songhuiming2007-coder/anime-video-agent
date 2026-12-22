"""看图（D90，ADR-0030）：`view_image` 工具实现 + 请求时附图投影。

为什么附图不放进 tool 消息：本机代理（CLIProxyAPI → Gemini）把 `role:"tool"` 里的 `image_url`
当成文本转发，模型不报错、照样「描述」——描述是编的（2026-10-13 合成图实测：红圆 / 绿方块 /
ZEBRA 73 被说成蓝圆 / 绿三角 / Shape）。同一张图放进 user 消息才认得对。所以工具结果只回尺寸，
图由 `attach_images` 在发请求前以一条宿主 user 消息附在这批工具结果之后。

`attach_images` 与 aging 同一纪律：请求时纯投影，convo 与 session.jsonl 一字不动（base64 不进日志）。
只附**本回合**的图：跨回合背着旧图每轮多几千 token，而且图可能已经变了——要看现状就重新看。
"""

from __future__ import annotations

import base64
import hashlib
import io
import math
from pathlib import Path
from typing import Any

# 工具结果里的私有键：`llm._tool_message` 把它移到消息内部键 `IMAGE_KEY`，不进模型看到的 JSON
OUTCOME_IMAGE_KEY = "_image"
# 消息内部键（llm._INTERNAL_KEYS 收录，进请求体前删除）
IMAGE_KEY = "_ava_image"
# 用户图片区域批注内部键（只存路径/坐标/批注元数据，绝不存 base64；llm._INTERNAL_KEYS 收录，请求时由 attach_images 投影）
ANNOTATIONS_KEY = "_ava_annotations"

VIEW_IMAGE_SCHEMA: dict[str, Any] = {
    "name": "view_image",
    "side_effect": False,
    "adr": "ADR-0031",
    "description": "查看期目录内图片（.png/.jpg/.jpeg/.webp，只读免卡，硬排除 03-audio/ 与 04-patch/）。图片仅附于本回合。",
    "parameters": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "期目录相对路径，如 07-cover/edit-1.png"},
        },
        "required": ["path"],
        "additionalProperties": False,
    },
}

ALLOWED_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})
ALLOWED_ANNOTATION_ROOTS = frozenset({"episodes", "shots"})
MAX_FILE_BYTES = 30 * 1024 * 1024
MAX_PIXELS = 60_000_000          # 约 8K×7K；再大当解压炸弹拒
SHOWN_LONG_SIDE = 1568           # 发给模型的长边：1080p 封面上手机端可读的字号仍看得清
JPEG_QUALITY = 85
MAX_IMAGES_PER_TURN = 4          # `view_image` 工具单回合最多附最近 4 张（对比两三版够用，token 有上界）

# 用户显式框选的图片区域批注上限与投影参数（与 desktop/src/shared/regionComments.ts 同口径）
MAX_REGION_COMMENTS_PER_MESSAGE = 12   # 单条消息最多 12 处批注（覆盖 3 张封面 × 每张 4 处，超限明确拒收，绝不静默丢弃）
MAX_ANNOTATION_IMAGES_PER_TURN = 16    # 单回合批注投影最多附 16 张图（3 封面×4 区域 = 3 总览 + 12 局部 = 15；保底所有局部裁切不丢）
ANNOTATION_OVERVIEW_LONG_SIDE = 1024   # 带编号红框的全图总览长边：看清构图与框位即可，细节由局部裁切承担，省约一半像素 token
ANNOTATION_CROP_LONG_SIDE = 1024       # 带留白上下文的局部裁切长边上限：小选区保持原像素不放大，大选区限流防爆 token
CROP_CONTEXT_RATIO = 0.15              # 选区四周各扩 15% 上下文留白（至少 16px），让模型看清字与周边人物/边缘的相对位置
CROP_CONTEXT_MIN_PX = 16
FULL_FRAME_SKIP_THRESHOLD = 0.85       # 单框覆盖 ≥85%×85% 且该图已附总览时跳过冗余局部裁切，避免传两张几乎一样的图
MIN_BOX_NORM = 0.002
COMMENT_MAX_CHARS = 2000
REL_MAX_CHARS = 512
MAX_PATH_SEG_BYTES = 255         # APFS / POSIX 单段文件名上限，提前在纯校验层拒收防 OSError(ENAMETOOLONG)
_BOX_EPS = 1e-6

_CACHE: dict[tuple[str, str], tuple[str, int, int]] = {}   # (abs, sha) → (data URL, 宽, 高)
_CACHE_MAX = 16
_ANNOT_CACHE: dict[tuple[Any, ...], tuple[str, int, int]] = {}
_ANNOT_CACHE_MAX = 32


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _shown_size(width: int, height: int, max_long_side: int = SHOWN_LONG_SIDE) -> tuple[int, int]:
    long_side = max(width, height)
    if long_side <= max_long_side:
        return width, height
    scale = max_long_side / long_side
    return max(1, round(width * scale)), max(1, round(height * scale))


def view_image(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """`view_image` 工具实现：只认期目录内的图，返回尺寸；图本身由 `attach_images` 附上。

    读域：期目录内（resolve 后再判，软链逃不出去），沿用 read_artifact 的硬排除目录。
    """
    from pipeline.agent.tools import (
        NO_EPISODE_MESSAGE,
        PROJECT_VOLUME_ONLY_MESSAGE,
        READ_DENY_PARTS,
        deny_dir_hit,
    )

    # 两条与 review 层共用文案（NEEDS_EPISODE_TOOLS / PROJECT_VOLUME_ONLY_TOOLS 双保险）
    if ctx.episode_dir is None:
        raise PermissionError(NO_EPISODE_MESSAGE)
    if ctx.session_kind == "project":
        raise PermissionError(PROJECT_VOLUME_ONLY_MESSAGE.format(tool="view_image"))
    raw = str(args.get("path", "")).strip()
    if not raw:
        raise ValueError("path 不能为空")
    rel = Path(raw)
    if rel.is_absolute() or ".." in rel.parts:
        raise PermissionError(f"只看期目录内的图（相对路径，不含 ..）: {raw}")
    root = Path(ctx.episode_dir).resolve()
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        raise PermissionError(f"越界被拒（resolve 后不在期目录内）: {raw}")
    for p in (rel, target):
        if p.suffix.casefold() not in ALLOWED_SUFFIXES:
            raise PermissionError(f"只看图片 {sorted(ALLOWED_SUFFIXES)}，拒看: {raw}")
        hit = deny_dir_hit(p)
        if hit:
            raise PermissionError(
                f"读域硬排除 {hit}/（{sorted(READ_DENY_PARTS)} 与 read_artifact 同一清单），拒看: {raw}"
            )
    if not target.is_file():
        raise FileNotFoundError(f"图片不存在: {raw}")
    size = target.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ValueError(f"图片 {size} 字节，超过上限 {MAX_FILE_BYTES}: {raw}")

    from PIL import Image

    try:
        with Image.open(target) as img:
            width, height = img.size
    except Exception as exc:
        raise ValueError(f"图片打不开: {raw}（{exc}）") from exc
    if width * height > MAX_PIXELS:
        raise ValueError(f"图片 {width}×{height} 像素过大（上限 {MAX_PIXELS}）: {raw}")
    sw, sh = _shown_size(width, height)
    return {
        "path": raw,
        "width": width,
        "height": height,
        "shown": f"{sw}×{sh}",
        "note": "图片附在本批工具结果之后的宿主消息里（只在本回合附；下一回合要看现状请重新调用）",
        OUTCOME_IMAGE_KEY: {"abs_path": str(target), "sha256": _sha256(target)},
    }


def split_outcome(outcome: Any) -> tuple[Any, dict[str, Any] | None]:
    """把工具结果里的私有图片键拆出来：返回 (给模型的结果, 图片引用)。不 mutate 入参。"""
    if not isinstance(outcome, dict):
        return outcome, None
    result = outcome.get("result")
    if not isinstance(result, dict) or OUTCOME_IMAGE_KEY not in result:
        return outcome, None
    image = result.get(OUTCOME_IMAGE_KEY)
    clean = {k: v for k, v in result.items() if k != OUTCOME_IMAGE_KEY}
    return {**outcome, "result": clean}, image if isinstance(image, dict) else None


def _encode(abs_path: str, sha: str) -> tuple[str, int, int] | None:
    """读盘 → 缩放 → JPEG data URL。文件没了或 sha 对不上返回 None（不发旧图冒充现状）。"""
    key = (abs_path, sha)
    if key in _CACHE:
        return _CACHE[key]
    path = Path(abs_path)
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if hashlib.sha256(data).hexdigest() != sha:
        return None
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            rgb = img.convert("RGB")
    except Exception:
        return None
    sw, sh = _shown_size(*rgb.size)
    if (sw, sh) != rgb.size:
        rgb = rgb.resize((sw, sh), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=JPEG_QUALITY)
    url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[key] = (url, sw, sh)
    return _CACHE[key]


_HOST_IMAGE_PREFIX = "[宿主附图，不是人发的消息]"
_HOST_MEDIA_PREFIX = "[宿主附媒体，不是人发的消息]"


def _is_host_attachment_user_msg(msg: dict[str, Any]) -> bool:
    """识别 `attach_images` 或 `media.attach_media` 注入的宿主 user 消息，避免任意组合顺序下误判回合起点。"""
    content = msg.get("content")
    if not isinstance(content, list) or not content:
        return False
    first = content[0]
    if not isinstance(first, dict) or first.get("type") != "text":
        return False
    txt = str(first.get("text") or "")
    return txt.startswith(_HOST_IMAGE_PREFIX) or txt.startswith(_HOST_MEDIA_PREFIX)


def _turn_boundary(messages: list[Any]) -> int:
    """本回合起点：最后一条真正的人类 user 消息（跳过收尾 / 排队 / 工作文件同步 / 宿主附媒标记，与 aging 同一判据）。"""
    from pipeline.agent import compact, llm

    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if (
            isinstance(m, dict)
            and m.get("role") == "user"
            and llm.WRAPUP_KEY not in m
            and llm.STEER_KEY not in m
            and compact.FILE_SYNC_KEY not in m
            and compact.MODEL_HANDOFF_KEY not in m
            and not _is_host_attachment_user_msg(m)
        ):
            return i
    return 0


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _round4(value: float) -> float:
    return round(float(value), 4)


def validate_annotations_payload(raw: Any) -> list[dict[str, Any]]:
    """纯结构校验 `user_message.annotations`（零磁盘 I/O，供协议入站校验与 resolve_annotations 共用）。"""
    if not isinstance(raw, list):
        raise ValueError("user_message.annotations 必须是数组")
    if not raw:
        raise ValueError("user_message.annotations 不能为空数组")
    if len(raw) > MAX_REGION_COMMENTS_PER_MESSAGE:
        raise ValueError(
            f"单次最多附带 {MAX_REGION_COMMENTS_PER_MESSAGE} 处图片区域批注（收到 {len(raw)} 处），请分批发送或删减"
        )
    allowed_keys = frozenset({"root", "rel", "x", "y", "w", "h", "comment"})
    cleaned: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"annotations[{idx}] 必须是对象")
        keys = set(item.keys())
        if keys != allowed_keys:
            raise ValueError(f"annotations[{idx}] 的键必须恰为 {sorted(allowed_keys)}，收到 {sorted(keys)}")
        root = item["root"]
        if not isinstance(root, str) or root not in ALLOWED_ANNOTATION_ROOTS:
            raise ValueError(f"annotations[{idx}].root 必须是 {sorted(ALLOWED_ANNOTATION_ROOTS)}")
        rel = item["rel"]
        if not isinstance(rel, str) or not rel or len(rel) > REL_MAX_CHARS:
            raise ValueError(f"annotations[{idx}].rel 必须是非空字符串（≤{REL_MAX_CHARS} 字符）")
        if rel.startswith("/") or "\\" in rel or "\x00" in rel:
            raise ValueError(f"annotations[{idx}].rel 路径非法: {rel!r}")
        segs = rel.split("/")
        if any(s in ("", ".", "..") for s in segs):
            raise ValueError(f"annotations[{idx}].rel 不允许空段或点段: {rel!r}")
        if any(len(s.encode("utf-8")) > MAX_PATH_SEG_BYTES for s in segs):
            raise ValueError(f"annotations[{idx}].rel 路径段超过 {MAX_PATH_SEG_BYTES} 字节上限: {rel!r}")
        if Path(rel).suffix.casefold() not in ALLOWED_SUFFIXES:
            raise ValueError(f"annotations[{idx}].rel 只支持图片 {sorted(ALLOWED_SUFFIXES)}: {rel!r}")
        x, y, w, h = item["x"], item["y"], item["w"], item["h"]
        if not all(_is_finite_number(v) for v in (x, y, w, h)):
            raise ValueError(f"annotations[{idx}] 坐标必须是有限数字")
        xf, yf, wf, hf = float(x), float(y), float(w), float(h)
        if not (0.0 <= xf <= 1.0 and 0.0 <= yf <= 1.0 and MIN_BOX_NORM <= wf <= 1.0 and MIN_BOX_NORM <= hf <= 1.0):
            raise ValueError(f"annotations[{idx}] 归一化坐标越界或选区过小")
        if xf + wf > 1.0 + _BOX_EPS or yf + hf > 1.0 + _BOX_EPS:
            raise ValueError(f"annotations[{idx}] 选区超出图片边界 [0, 1]")
        comment = item["comment"]
        if not isinstance(comment, str) or not comment.strip():
            raise ValueError(f"annotations[{idx}].comment 不能为空")
        if len(comment) > COMMENT_MAX_CHARS:
            raise ValueError(f"annotations[{idx}].comment 超过 {COMMENT_MAX_CHARS} 字上限")
        nx = _round4(xf)
        ny = _round4(yf)
        nw = _round4(min(1.0 - nx, wf))
        nh = _round4(min(1.0 - ny, hf))
        if nw < MIN_BOX_NORM or nh < MIN_BOX_NORM:
            raise ValueError(f"annotations[{idx}] 选区过小")
        cleaned.append({
            "root": root,
            "rel": rel,
            "x": nx,
            "y": ny,
            "w": nw,
            "h": nh,
            "comment": comment.strip(),
        })
    return cleaned


def _decode_verified_rgb_bytes(data: bytes) -> Any:
    """严格按「图头像素上限 → 全量像素解码 → EXIF 旋正 → RGB」顺序解码图片字节，防解压炸弹与坐标旋转错位。"""
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(data)) as img:
        w, h = img.size
        if w <= 0 or h <= 0 or w * h > MAX_PIXELS:
            raise ValueError(f"图片 {w}×{h} 像素非法或超过上限 {MAX_PIXELS}")
        img.load()
        transposed = ImageOps.exif_transpose(img)
        return transposed.convert("RGB")


def _file_matches_sha(abs_path: str, sha: str) -> bool:
    """轻量校验文件仍存在、未超字节上限且 sha256 未变（零 PIL 像素解码，供缓存命中快路径使用）。"""
    path = Path(abs_path)
    try:
        if not path.is_file():
            return False
        if path.stat().st_size > MAX_FILE_BYTES:
            return False
        return _sha256(path) == sha
    except (OSError, RuntimeError):
        return False


def resolve_annotations(
    raw: Any,
    *,
    repo_root: Path,
    ep_dir: Path | None,
) -> list[dict[str, Any]]:
    """校验并解析用户提交的图片区域批注（安全路径边界 + 解压炸弹防线 + EXIF 旋正 + sha256）。

    读域策略（与 view_image / D81 企划同口径）：
    - `episodes` 根：要求会话绑定具体期或企划（`ep_dir is not None`；`--idea` 拒读期目录，防软链逃逸与跨期越权）。
      普通期与单卷只允许解析后留在 `ep_dir.resolve()` 内；企划会话与 `tools._project_read_roots` 同一口径，
      仅额外允许 `project_members(ep_dir)` 判定的正式成员卷（须含 `01-topic.md`）软链，严拒非卷软链目录外泄，
      也不允许成员卷内部再通过软链逃逸出该卷。
    - `shots` 根：严格要求解析后留在 `data/library/shots/` 内（`--idea`/期/企划会话均可用）。
    - 只返回轻量结构化元数据（绝不含 base64 图片字节）；文件不存在/越界/损坏直接抛异常 fail-closed。
    """
    from pipeline.agent.tools import (
        NO_EPISODE_MESSAGE,
        READ_DENY_BASENAMES,
        READ_DENY_PARTS,
        deny_dir_hit,
    )
    from pipeline.project import classify_dir, episode_key, name_key, project_members

    items = validate_annotations_payload(raw)
    base_root = Path(repo_root)
    episodes_dir = base_root / "data" / "episodes"
    try:
        shots_dir = (base_root / "data" / "library" / "shots").resolve()
        ep_resolved = Path(ep_dir).resolve() if ep_dir is not None else None
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"批注根目录解析失败: {exc}") from exc

    ep_key = episode_key(ep_dir, base_root) if ep_dir is not None else None
    is_project = bool(ep_dir is not None and classify_dir(ep_dir, base_root) == "project")
    project_member_roots: list[Path] = []
    if is_project and ep_dir is not None:
        for member in project_members(Path(ep_dir)):
            try:
                project_member_roots.append(member.resolve())
            except (OSError, RuntimeError):
                continue

    file_cache: dict[Path, tuple[str, int, int]] = {}
    resolved: list[dict[str, Any]] = []

    for idx, item in enumerate(items, start=1):
        root = item["root"]
        rel = item["rel"]
        rel_path = Path(rel)
        sub_rel_for_display: str | None = None
        if root == "episodes":
            if ep_dir is None or ep_resolved is None:
                raise PermissionError(NO_EPISODE_MESSAGE)
            allowed_roots: list[Path] = [ep_resolved, *project_member_roots]
            if ep_key is not None:
                if (
                    len(rel_path.parts) <= len(ep_key)
                    or tuple(name_key(p) for p in rel_path.parts[: len(ep_key)])
                    != tuple(name_key(p) for p in ep_key)
                ):
                    raise PermissionError(f"越界被拒（批注图片不在当前期/企划目录内）: {rel}")
                sub_parts = rel_path.parts[len(ep_key) :]
                sub_rel_for_display = Path(*sub_parts).as_posix()
                candidate = Path(ep_dir).joinpath(*sub_parts)
            else:
                candidate = episodes_dir / rel_path
            try:
                target = candidate.resolve()
            except (OSError, RuntimeError) as exc:
                raise ValueError(f"批注图片路径解析失败（可能存在循环软链）: {rel}（{exc}）") from exc
            if not any(target != r and r in target.parents for r in allowed_roots):
                raise PermissionError(f"越界被拒（批注图片不在当前期/企划目录内）: {rel}")
        else:
            try:
                target = (shots_dir / rel_path).resolve()
            except (OSError, RuntimeError) as exc:
                raise ValueError(f"批注图片路径解析失败（可能存在循环软链）: {rel}（{exc}）") from exc
            if target == shots_dir or shots_dir not in target.parents:
                raise PermissionError(f"越界被拒（resolve 后不在 data/library/shots/ 内）: {rel}")

        for p in (rel_path, target):
            if p.suffix.casefold() not in ALLOWED_SUFFIXES:
                raise PermissionError(f"只允许图片 {sorted(ALLOWED_SUFFIXES)}，拒看: {rel}")
            hit = deny_dir_hit(p)
            if hit:
                raise PermissionError(
                    f"读域硬排除 {hit}/（{sorted(READ_DENY_PARTS)}），拒看: {rel}"
                )
            if p.name in READ_DENY_BASENAMES or p.name.endswith(".log.jsonl"):
                raise PermissionError(f"受限文件不可读: {rel}")

        if target not in file_cache:
            try:
                is_f = target.is_file()
            except (OSError, RuntimeError) as exc:
                raise ValueError(f"批注图片路径不可访问: {rel}（{exc}）") from exc
            if not is_f:
                raise FileNotFoundError(f"批注图片不存在: {rel}")
            try:
                size = target.stat().st_size
            except OSError as exc:
                raise ValueError(f"批注图片无法读取属性: {rel}（{exc}）") from exc
            if size > MAX_FILE_BYTES:
                raise ValueError(f"图片 {size} 字节，超过上限 {MAX_FILE_BYTES}: {rel}")
            try:
                data = target.read_bytes()
            except OSError as exc:
                raise ValueError(f"批注图片读取失败: {rel}（{exc}）") from exc
            if len(data) > MAX_FILE_BYTES:
                raise ValueError(f"图片 {len(data)} 字节，超过上限 {MAX_FILE_BYTES}: {rel}")
            try:
                rgb = _decode_verified_rgb_bytes(data)
            except ValueError as exc:
                raise ValueError(f"{exc}: {rel}") from exc
            except Exception as exc:
                raise ValueError(f"图片打不开或已损坏: {rel}（{exc}）") from exc
            width, height = rgb.size
            file_cache[target] = (hashlib.sha256(data).hexdigest(), width, height)

        sha, width, height = file_cache[target]
        if root == "episodes" and sub_rel_for_display is not None:
            display_path = sub_rel_for_display
        elif root == "episodes" and ep_resolved is not None:
            display_path = target.relative_to(ep_resolved).as_posix()
        else:
            display_path = f"data/library/shots/{rel}"

        resolved.append({
            "index": idx,
            "root": root,
            "rel": rel,
            "display_path": display_path,
            "abs_path": str(target),
            "sha256": sha,
            "width": width,
            "height": height,
            "x": item["x"],
            "y": item["y"],
            "w": item["w"],
            "h": item["h"],
            "comment": item["comment"],
        })
    return resolved


def clamp_pixel_box(x: float, y: float, w: float, h: float, img_w: int, img_h: int) -> tuple[int, int, int, int]:
    """将归一化坐标 [0, 1] 映射到合法像素边界 (x0, y0, x1, y1)，保证至少 1×1 且不越界。"""
    if img_w <= 0 or img_h <= 0:
        raise ValueError(f"非法图片尺寸: {img_w}×{img_h}")
    x0 = max(0, min(img_w - 1, math.floor(max(0.0, min(1.0, x)) * img_w)))
    y0 = max(0, min(img_h - 1, math.floor(max(0.0, min(1.0, y)) * img_h)))
    x1 = max(x0 + 1, min(img_w, math.ceil(max(0.0, min(1.0, x + w)) * img_w)))
    y1 = max(y0 + 1, min(img_h, math.ceil(max(0.0, min(1.0, y + h)) * img_h)))
    return x0, y0, x1, y1


def crop_bounds_with_context(
    x0: int, y0: int, x1: int, y1: int, img_w: int, img_h: int,
) -> tuple[int, int, int, int]:
    """在选区四周增加上下文留白（默认各扩 15%，至少 16px），并 clamp 到原图边界。"""
    bw = max(1, x1 - x0)
    bh = max(1, y1 - y0)
    pad_x = max(CROP_CONTEXT_MIN_PX, round(bw * CROP_CONTEXT_RATIO))
    pad_y = max(CROP_CONTEXT_MIN_PX, round(bh * CROP_CONTEXT_RATIO))
    return (
        max(0, x0 - pad_x),
        max(0, y0 - pad_y),
        min(img_w, x1 + pad_x),
        min(img_h, y1 + pad_y),
    )


def format_annotations_text(items: list[dict[str, Any]], user_text: str = "") -> str:
    """将解析后的图片批注与用户补充说明组织成清晰文本（落盘在 message.content，供跨回合与压缩保留语义）。"""
    unique_files = len({(str(i.get("root", "")), str(i.get("rel", ""))) for i in items})
    lines = [f"[图片区域批注（共 {len(items)} 处，涉及 {unique_files} 张图片）]"]
    for idx, item in enumerate(items, start=1):
        num = int(item.get("index") or idx)
        label = str(item.get("display_path") or item.get("rel") or "")
        x, y, w, h = float(item["x"]), float(item["y"]), float(item["w"]), float(item["h"])
        iw, ih = int(item.get("width") or 0), int(item.get("height") or 0)
        px_part = ""
        if iw > 0 and ih > 0:
            x0, y0, x1, y1 = clamp_pixel_box(x, y, w, h, iw, ih)
            px_part = f"; 像素 ({x0},{y0})→({x1},{y1}) / {iw}×{ih}"
        lines.append(
            f"- #{num} {label} 选区 (x={x * 100:.1f}%, y={y * 100:.1f}%, "
            f"w={w * 100:.1f}%, h={h * 100:.1f}%{px_part}): {item['comment']}"
        )
    extra = user_text.strip()
    if extra:
        lines.append("")
        lines.append("[补充说明]")
        lines.append(extra)
    return "\n".join(lines)


def make_annotations_meta(items: list[dict[str, Any]], user_text: str) -> dict[str, Any]:
    """构造挂在 user 消息内部键 `ANNOTATIONS_KEY` 的轻量元数据（绝不含 base64 字节）。"""
    return {"items": items, "user_text": user_text}


def public_annotations(meta: Any) -> list[dict[str, Any]] | None:
    """从消息内部元数据提取可发给桌面端的公开批注列表（剥离 abs_path/sha256 等宿主内部字段）。"""
    if not isinstance(meta, dict):
        return None
    raw_items = meta.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        return None
    out: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        root = item.get("root")
        rel = item.get("rel")
        comment = item.get("comment")
        if not isinstance(root, str) or not isinstance(rel, str) or not isinstance(comment, str):
            continue
        if not all(_is_finite_number(item.get(k)) for k in ("x", "y", "w", "h")):
            continue
        out.append({
            "root": root,
            "rel": rel,
            "x": float(item["x"]),
            "y": float(item["y"]),
            "w": float(item["w"]),
            "h": float(item["h"]),
            "comment": comment,
        })
    return out or None


def _is_near_full_frame(item: dict[str, Any]) -> bool:
    return float(item.get("w", 0.0)) >= FULL_FRAME_SKIP_THRESHOLD and float(item.get("h", 0.0)) >= FULL_FRAME_SKIP_THRESHOLD


def _plan_annotation_projection(
    items: list[dict[str, Any]],
    max_images: int = MAX_ANNOTATION_IMAGES_PER_TURN,
) -> tuple[list[tuple[tuple[str, str], list[dict[str, Any]]]], set[tuple[str, str]], set[int]]:
    """为单条消息的一批批注规划「带框总览图」与「带留白局部裁切图」，确保不超过预算。"""
    plans = _plan_turn_annotation_projections([{"items": items}], max_images=max_images)
    return plans[0]


def _plan_turn_annotation_projections(
    metas: list[dict[str, Any]],
    max_images: int = MAX_ANNOTATION_IMAGES_PER_TURN,
) -> list[tuple[list[tuple[tuple[str, str], list[dict[str, Any]]]], set[tuple[str, str]], set[int]]]:
    """跨本回合所有带批注用户消息（首条 + steer）统一规划附图配额，严格封顶 `max_images`。

    策略：
    - 全回合 `总览 + 非全图局部裁切 <= max_images` 时全部附上（覆盖常见单条 3 封面 × 4 处 = 15 张）；
    - 超出总预算时（如单条 9–12 张不同图，或回合内叠加多条 steer 批注）：
      1. 倒序优先（最新 steer 最先保证）为局部裁切分配额度，单条 ≤12 处必 100% 保留全部裁切；
      2. 剩余额度同样倒序优先、每条内多区域文件优先分配总览图；拿到总览且覆盖 ≥85%×85% 的区域
         释放冗余裁切槽位并返还预算给下一张总览。
    """
    per_msg_groups: list[list[tuple[tuple[str, str], list[dict[str, Any]]]]] = []
    per_msg_all_indices: list[list[int]] = []
    per_msg_non_full: list[set[int]] = []
    total_ideal = 0

    for meta in metas:
        raw_items = meta.get("items") if isinstance(meta, dict) else None
        items = raw_items if isinstance(raw_items, list) else []
        groups_map: dict[tuple[str, str], list[dict[str, Any]]] = {}
        all_idx: list[int] = []
        non_full: set[int] = set()
        for idx, item in enumerate(items, start=1):
            key = (str(item.get("abs_path", "")), str(item.get("sha256", "")))
            groups_map.setdefault(key, []).append(item)
            num = int(item.get("index") or idx)
            all_idx.append(num)
            if not _is_near_full_frame(item):
                non_full.add(num)
        groups = list(groups_map.items())
        per_msg_groups.append(groups)
        per_msg_all_indices.append(all_idx)
        per_msg_non_full.append(non_full)
        total_ideal += len(groups) + len(non_full)

    if total_ideal <= max_images:
        return [
            (groups, {g[0] for g in groups}, set(non_full))
            for groups, non_full in zip(per_msg_groups, per_msg_non_full)
        ]

    # 预算不足：第 1 阶段按倒序（最新消息优先）分配局部裁切
    rem = max(0, max_images)
    crop_sets: list[set[int]] = [set() for _ in metas]
    for msg_i in range(len(metas) - 1, -1, -1):
        for num in per_msg_all_indices[msg_i]:
            if rem <= 0:
                break
            crop_sets[msg_i].add(num)
            rem -= 1

    # 第 2 阶段：剩余额度倒序优先、每条内多区域图优先分配总览图
    overview_sets: list[set[tuple[str, str]]] = [set() for _ in metas]
    for msg_i in range(len(metas) - 1, -1, -1):
        if rem <= 0:
            break
        groups = per_msg_groups[msg_i]
        ordered = [(k, grp) for k, grp in groups if len(grp) >= 2] + [(k, grp) for k, grp in groups if len(grp) < 2]
        for key, grp in ordered:
            if rem <= 0:
                break
            overview_sets[msg_i].add(key)
            rem -= 1
            for k_idx, item in enumerate(grp, start=1):
                num = int(item.get("index") or k_idx)
                if _is_near_full_frame(item) and num in crop_sets[msg_i]:
                    crop_sets[msg_i].discard(num)
                    rem += 1

    return [
        (per_msg_groups[i], overview_sets[i], crop_sets[i])
        for i in range(len(metas))
    ]


def count_annotation_images(meta: Any) -> int:
    """估算单条带批注用户消息实际上网投影的图片张数（零磁盘 I/O）。"""
    if not isinstance(meta, dict):
        return 0
    items = meta.get("items")
    if not isinstance(items, list) or not items:
        return 0
    _, overview_files, crop_indices = _plan_annotation_projection(items)
    return len(overview_files) + len(crop_indices)


def _put_annot_cache(key: tuple[Any, ...], val: tuple[str, int, int]) -> tuple[str, int, int]:
    if len(_ANNOT_CACHE) >= _ANNOT_CACHE_MAX:
        _ANNOT_CACHE.pop(next(iter(_ANNOT_CACHE)))
    _ANNOT_CACHE[key] = val
    return val


def _load_verified_rgb(abs_path: str, sha: str) -> Any | None:
    """读盘并校验字节上限与 sha256，返回 EXIF 旋正后的 RGB PIL.Image；文件消失/变更/超限返回 None。"""
    path = Path(abs_path)
    try:
        if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            return None
        data = path.read_bytes()
    except (OSError, RuntimeError):
        return None
    if len(data) > MAX_FILE_BYTES or hashlib.sha256(data).hexdigest() != sha:
        return None
    try:
        return _decode_verified_rgb_bytes(data)
    except Exception:
        return None


def _draw_labeled_box(
    draw: Any,
    box: tuple[int, int, int, int],
    label: str | None,
    img_w: int,
    img_h: int,
) -> None:
    """在图像上绘制白描边 + 珊瑚红高对比选区框（以及可选的 #N 编号角标）。"""
    from PIL import ImageFont

    x0, y0, x1, y1 = box
    # Pillow rectangle 右下角为 inclusive，夹在 [0, w-1] × [0, h-1]
    rx0, ry0 = max(0, min(img_w - 1, x0)), max(0, min(img_h - 1, y0))
    rx1, ry1 = max(rx0, min(img_w - 1, x1 - 1)), max(ry0, min(img_h - 1, y1 - 1))
    # 先画 4px 白色外描边再叠 2px 珊瑚红线，深色画面与亮色叠字上都清晰可辨
    draw.rectangle([rx0, ry0, rx1, ry1], outline=(255, 255, 255), width=4)
    draw.rectangle([rx0, ry0, rx1, ry1], outline=(225, 45, 72), width=2)
    if not label:
        return
    try:
        font = ImageFont.load_default(size=14)
    except TypeError:
        font = ImageFont.load_default()
    tb = draw.textbbox((0, 0), label, font=font)
    tw, th = max(1, tb[2] - tb[0]), max(1, tb[3] - tb[1])
    pad_x, pad_y = 5, 2
    bw, bh = tw + pad_x * 2, th + pad_y * 2
    bx0 = max(0, min(img_w - bw, rx0))
    by0 = ry0 - bh - 2 if ry0 >= bh + 2 else min(max(0, img_h - bh), ry0 + 2)
    draw.rectangle([bx0, by0, min(img_w - 1, bx0 + bw), min(img_h - 1, by0 + bh)], fill=(225, 45, 72))
    draw.text((bx0 + pad_x - tb[0], by0 + pad_y - tb[1]), label, fill=(255, 255, 255), font=font)


def _encode_jpeg_data_url(rgb: Any) -> str:
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=JPEG_QUALITY)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _overview_cache_key(abs_path: str, sha: str, items: list[dict[str, Any]]) -> tuple[Any, ...]:
    boxes_sig = tuple(
        (int(i.get("index") or k), float(i["x"]), float(i["y"]), float(i["w"]), float(i["h"]))
        for k, i in enumerate(items, start=1)
    )
    return ("overview", abs_path, sha, boxes_sig)


def _crop_cache_key(abs_path: str, sha: str, item: dict[str, Any]) -> tuple[Any, ...]:
    num = int(item.get("index") or 1)
    return ("crop", abs_path, sha, num, float(item["x"]), float(item["y"]), float(item["w"]), float(item["h"]))


def _encode_annotated_overview(
    abs_path: str, sha: str, items: list[dict[str, Any]], rgb: Any | None = None,
) -> tuple[str, int, int] | None:
    """生成带编号红框的全图总览（长边 ≤ 1024px）。"""
    cache_key = _overview_cache_key(abs_path, sha, items)
    if cache_key in _ANNOT_CACHE:
        return _ANNOT_CACHE[cache_key]
    src = rgb if rgb is not None else _load_verified_rgb(abs_path, sha)
    if src is None:
        return None
    from PIL import Image, ImageDraw

    ow, oh = src.size
    sw, sh = _shown_size(ow, oh, ANNOTATION_OVERVIEW_LONG_SIDE)
    canvas = src.resize((sw, sh), Image.Resampling.LANCZOS) if (sw, sh) != (ow, oh) else src.copy()
    draw = ImageDraw.Draw(canvas)
    for k, item in enumerate(items, start=1):
        num = int(item.get("index") or k)
        box = clamp_pixel_box(float(item["x"]), float(item["y"]), float(item["w"]), float(item["h"]), sw, sh)
        _draw_labeled_box(draw, box, f"#{num}", sw, sh)
    return _put_annot_cache(cache_key, (_encode_jpeg_data_url(canvas), sw, sh))


def _encode_region_crop(
    abs_path: str, sha: str, item: dict[str, Any], rgb: Any | None = None,
) -> tuple[str, int, int] | None:
    """按归一化坐标裁切带上下文留白的局部高清图，并在缩放后叠加精确红框标出用户选区。"""
    num = int(item.get("index") or 1)
    cache_key = _crop_cache_key(abs_path, sha, item)
    if cache_key in _ANNOT_CACHE:
        return _ANNOT_CACHE[cache_key]
    src = rgb if rgb is not None else _load_verified_rgb(abs_path, sha)
    if src is None:
        return None
    from PIL import Image, ImageDraw

    ow, oh = src.size
    x0, y0, x1, y1 = clamp_pixel_box(float(item["x"]), float(item["y"]), float(item["w"]), float(item["h"]), ow, oh)
    cx0, cy0, cx1, cy1 = crop_bounds_with_context(x0, y0, x1, y1, ow, oh)
    crop = src.crop((cx0, cy0, cx1, cy1))
    cw, ch = crop.size
    sw, sh = _shown_size(cw, ch, ANNOTATION_CROP_LONG_SIDE)
    if (sw, sh) != (cw, ch):
        crop = crop.resize((sw, sh), Image.Resampling.LANCZOS)
    else:
        crop = crop.copy()
    sx = sw / cw
    sy = sh / ch
    inner_box = (
        max(0, min(sw - 1, math.floor((x0 - cx0) * sx))),
        max(0, min(sh - 1, math.floor((y0 - cy0) * sy))),
        max(1, min(sw, math.ceil((x1 - cx0) * sx))),
        max(1, min(sh, math.ceil((y1 - cy0) * sy))),
    )
    draw = ImageDraw.Draw(crop)
    _draw_labeled_box(draw, inner_box, f"#{num}", sw, sh)
    return _put_annot_cache(cache_key, (_encode_jpeg_data_url(crop), sw, sh))


def _project_annotations(
    meta: dict[str, Any],
    plan: tuple[list[tuple[tuple[str, str], list[dict[str, Any]]]], set[tuple[str, str]], set[int]] | None = None,
) -> list[dict[str, Any]]:
    """将单条 user 消息的 `ANNOTATIONS_KEY` 元数据投影为多模态 content parts（总览 + 局部细节裁切）。

    缓存命中时仅校验文件 sha256 未变更，避免重复触发 PIL 全图解码。
    """
    items = meta.get("items")
    if not isinstance(items, list) or not items:
        return []
    groups, overview_files, crop_indices = plan if plan is not None else _plan_annotation_projection(items)
    parts: list[dict[str, Any]] = []
    rgb_cache: dict[tuple[str, str], Any | None] = {}

    def get_rgb(abs_path: str, sha: str) -> Any | None:
        key = (abs_path, sha)
        if key not in rgb_cache:
            rgb_cache[key] = _load_verified_rgb(abs_path, sha)
        return rgb_cache[key]

    for file_key, grp in groups:
        abs_path, sha = file_key
        label = str(grp[0].get("display_path") or grp[0].get("rel") or abs_path)
        nums = ", ".join(f"#{int(i.get('index') or k)}" for k, i in enumerate(grp, start=1))
        has_overview = file_key in overview_files
        need_crops = [
            (int(item.get("index") or k), item)
            for k, item in enumerate(grp, start=1)
            if int(item.get("index") or k) in crop_indices
        ]
        # 文件存在且 sha256 未变才允许附缓存或重解码（绝不拿旧图冒充已改写文件）
        if not _file_matches_sha(abs_path, sha):
            parts.append({
                "type": "text",
                "text": f"{label}（区域 {nums}）：批注提交后文件已变更或不存在，未附旧图；请先核对文件现状。",
            })
            continue
        # 只有在存在缓存未命中项时才解码原图（每回合后续工具步 0 次 Image.open）
        overview_miss = has_overview and _overview_cache_key(abs_path, sha, grp) not in _ANNOT_CACHE
        crop_miss = any(_crop_cache_key(abs_path, sha, item) not in _ANNOT_CACHE for _, item in need_crops)
        rgb: Any | None = None
        if overview_miss or crop_miss:
            rgb = get_rgb(abs_path, sha)
            if rgb is None:
                parts.append({
                    "type": "text",
                    "text": f"{label}（区域 {nums}）：批注提交后文件已变更或损坏，未附旧图；请先核对文件现状。",
                })
                continue

        if has_overview:
            enc = _encode_annotated_overview(abs_path, sha, grp, rgb=rgb)
            if enc is not None:
                url, sw, sh = enc
                parts.append({
                    "type": "text",
                    "text": f"[总览图] {label}（已标红框 {nums}，发给你的是 {sw}×{sh}）：",
                })
                parts.append({"type": "image_url", "image_url": {"url": url}})
        elif need_crops:
            parts.append({
                "type": "text",
                "text": f"[说明] {label}（区域 {nums}）：本轮批注图片较多，省略该图全览、直接附带上下文留白的局部裁切图。",
            })

        for k, item in enumerate(grp, start=1):
            num = int(item.get("index") or k)
            if num not in crop_indices:
                if has_overview and _is_near_full_frame(item):
                    parts.append({
                        "type": "text",
                        "text": f"[局部 #{num}] 选区几乎覆盖整张 {label}，请直接参照上方总览图红框 #{num}（批注：{item['comment']}）。",
                    })
                else:
                    parts.append({
                        "type": "text",
                        "text": f"[局部 #{num}] 本回合批注附图已达上限（{MAX_ANNOTATION_IMAGES_PER_TURN} 张），较早消息的 {label} 区域 #{num} 省略附图、仅保留批注文字：{item['comment']}",
                    })
                continue
            crop_enc = _encode_region_crop(abs_path, sha, item, rgb=rgb)
            if crop_enc is not None:
                url, sw, sh = crop_enc
                parts.append({
                    "type": "text",
                    "text": f"[局部裁切 #{num}] {label}（红框为精确选区、外圈含上下文留白，{sw}×{sh}；批注：{item['comment']}）：",
                })
                parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


def count_turn_images(messages: list[Any]) -> int:
    """统计当前回合实际上网请求的附图数量（`view_image` + 本回合共享上限的用户图片批注投影，零磁盘 I/O）。"""
    start = _turn_boundary(messages)
    tool_count = sum(
        1
        for i in range(start, len(messages))
        if isinstance(messages[i], dict)
        and messages[i].get("role") == "tool"
        and isinstance(messages[i].get(IMAGE_KEY), dict)
    )
    annot_metas = [
        messages[i][ANNOTATIONS_KEY]
        for i in range(start, len(messages))
        if isinstance(messages[i], dict)
        and messages[i].get("role") == "user"
        and isinstance(messages[i].get(ANNOTATIONS_KEY), dict)
    ]
    annot_count = 0
    if annot_metas:
        plans = _plan_turn_annotation_projections(annot_metas)
        annot_count = sum(len(ov) + len(cr) for _, ov, cr in plans)
    return min(tool_count, MAX_IMAGES_PER_TURN) + annot_count


def attach_images(messages: list[Any]) -> list[Any]:
    """请求时附图投影。没有本回合的图 → 原样返回同一个列表对象。

    覆盖两类本回合视觉来源（绝不修改原 messages / session.jsonl，绝不跨回合携带旧图）：
    1. 本回合所有 `role:"user"` 消息上的 `ANNOTATIONS_KEY`：共享单回合 16 张总配额投影；
    2. 本回合每一批连续 `role:"tool"` 消息上的 `IMAGE_KEY`（`view_image`）：在工具批之后插宿主 user 消息。
    """
    start = _turn_boundary(messages)
    refs = [
        i for i in range(start, len(messages))
        if isinstance(messages[i], dict)
        and messages[i].get("role") == "tool"
        and isinstance(messages[i].get(IMAGE_KEY), dict)
    ]
    annot_indices = [
        i for i in range(start, len(messages))
        if isinstance(messages[i], dict)
        and messages[i].get("role") == "user"
        and isinstance(messages[i].get(ANNOTATIONS_KEY), dict)
    ]
    if not refs and not annot_indices:
        return messages
    keep = set(refs[-MAX_IMAGES_PER_TURN:])
    annot_plans: dict[int, Any] = {}
    if annot_indices:
        metas = [messages[i][ANNOTATIONS_KEY] for i in annot_indices]
        for idx, plan in zip(annot_indices, _plan_turn_annotation_projections(metas)):
            annot_plans[idx] = plan

    out: list[Any] = []
    pending: list[dict[str, Any]] = []
    for i, m in enumerate(messages):
        if i in annot_plans:
            parts = _project_annotations(m[ANNOTATIONS_KEY], plan=annot_plans[i])
            if parts:
                projected = {k: v for k, v in m.items() if k != ANNOTATIONS_KEY}
                projected["content"] = [{"type": "text", "text": str(m.get("content") or "")}, *parts]
                out.append(projected)
            else:
                out.append(m)
            continue
        out.append(m)
        if i in refs:
            ref = m[IMAGE_KEY]
            label = str(ref.get("path") or ref.get("abs_path") or "")
            if i not in keep:
                pending.append({"type": "text", "text": f"{label}：本回合较早看过的图，已省略；需要再看请重新调用 view_image"})
            else:
                enc = _encode(str(ref.get("abs_path", "")), str(ref.get("sha256", "")))
                if enc is None:
                    pending.append({"type": "text", "text": f"{label}：看图之后文件变了或不在了，不附旧图；需要现状请重新调用 view_image"})
                else:
                    url, sw, sh = enc
                    pending.append({"type": "text", "text": f"{label}（发给你的是 {sw}×{sh}）："})
                    pending.append({"type": "image_url", "image_url": {"url": url}})
        nxt = messages[i + 1] if i + 1 < len(messages) else None
        batch_ends = not (isinstance(nxt, dict) and nxt.get("role") == "tool")
        if pending and isinstance(m, dict) and m.get("role") == "tool" and batch_ends:
            out.append({
                "role": "user",
                "content": [{"type": "text", "text": "[宿主附图，不是人发的消息] view_image 的结果："}, *pending],
            })
            pending = []
    return out
