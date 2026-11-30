#!/usr/bin/env python3
"""2.5D 物理通道拆解工具：把静态图像拆成精细前景抠图、干净背景补全与可选深度/法线图。

常用入口：
    # 1. 跨镜光学焊缝 / 2.5D 分层视差（默认只拆 fg.png + bg_clean.png，约 9s/帧）
    uv run python tools/motion_decompose.py <输入图.png> --out-dir <期>/motion/_scratch/channels/<名> --inspect

    # 2. 需要动态法线重打光或内部 3D 浮雕时附加深度与法线图（+0.8s/帧，Apple Silicon 自动 MPS）
    uv run python tools/motion_decompose.py <输入图.png> --out-dir <期>/motion/_scratch/channels/<名> \\
        --with-depth --inspect

设计要点：
- 零新增第三方依赖：复用 .venv 既有的 onnxruntime / pillow / numpy / transformers / torch；
- 顶层只导入标准库与 pipeline.paths，确保 HF 缓存钉在 data/models/hub/ 且 CI 导入不拖入重库；
- 产物按输入文件与参数的 SHA-256 指纹缓存（meta.json），重渲场景页零重复推理。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 必须排在任何第三方 import 前面：把 HF_HOME / HF_HUB_CACHE 钉到 data/models/hub/。
from pipeline import paths  # noqa: E402

# 模型 ID（2026-11-30 实测：三者均公开免鉴权，动漫 1080p 帧轮廓与背景补全稳定）
BIREFNET_REPO = "onnx-community/BiRefNet_lite-ONNX"
BIREFNET_FILE = "onnx/model.onnx"
LAMA_REPO = "Carve/LaMa-ONNX"
LAMA_FILE = "lama_fp32.onnx"
DEPTH_REPO = "depth-anything/Depth-Anything-V2-Base-hf"

# 默认参数与取值依据（见 docs/dev/plans/2026-11-30-motion-asset-v3-spec.md §四）：
# - DILATE_PX=16：吃掉 BiRefNet 发丝半透明边缘色晕，避免 LaMa 把前景颜色带进补全背景；
# - FEATHER_SIGMA=4.0：LaMa 512² 放大回 1080p 后只在遮罩内部羽化融合，保留遮罩外原图 100% 锐度；
# - DEPTH_PATCH=14 / DEPTH_SHORT_SIDE=518：Depth Anything V2 ViT-B/14 要求 14 倍数，16:9 → 924×518；
# - DEPTH_NORM_LOW/HIGH=1.0/99.5：滤除单像素离群噪点对深度动态范围的压缩；
# - NORMAL_STRENGTH=16.0 / NORMAL_SIGMA=3.0：平滑离散台阶同时保留人物肩背与发丝立体法线梯度。
DECOMPOSE_DILATE_PX = 16
DECOMPOSE_FEATHER_SIGMA = 4.0
DEPTH_PATCH_SIZE = 14
DEPTH_SHORT_SIDE = 518
DEPTH_NORM_LOW = 1.0
DEPTH_NORM_HIGH = 99.5
NORMAL_STRENGTH = 16.0
NORMAL_SIGMA = 3.0
MATTE_ALPHA_THRESHOLD = 0.25


def fail(msg: str) -> None:
    raise SystemExit(f"FAIL {msg}")


# ---------- 纯函数层（全部可脱离模型与数据盘做单测） ----------


def compute_depth_input_size(
    width: int,
    height: int,
    *,
    patch: int = DEPTH_PATCH_SIZE,
    short_side: int = DEPTH_SHORT_SIDE,
) -> tuple[int, int]:
    """按画幅比计算 Depth Anything V2 输入尺寸，保证宽高均为 patch（14）的整数倍。"""
    if width <= 0 or height <= 0:
        raise ValueError(f"输入分辨率必须为正整数（当前 {width}x{height}）")
    if patch <= 0 or short_side < patch:
        raise ValueError(f"patch={patch}, short_side={short_side} 参数无效")

    if width >= height:
        h = max(patch, round(short_side / patch) * patch)
        w = max(patch, round((h * (width / height)) / patch) * patch)
    else:
        w = max(patch, round(short_side / patch) * patch)
        h = max(patch, round((w * (height / width)) / patch) * patch)
    return (int(w), int(h))


def input_fingerprint(img_path: Path, opts: dict[str, Any]) -> str:
    """结合输入图像字节与拆解参数生成稳定 SHA-256 指纹，用于幂等缓存复用。"""
    h = hashlib.sha256()
    with img_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    canonical = json.dumps(opts, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    h.update(canonical.encode("utf-8"))
    return h.hexdigest()[:24]


def required_outputs(*, with_depth: bool, inspect: bool) -> list[str]:
    """给定选项下应当落盘的产物文件名清单。"""
    files = ["color.png", "fg.png", "bg_clean.png", "meta.json"]
    if with_depth:
        files.extend(["depth.png", "normal.png"])
    if inspect:
        files.append("inspect.jpg")
    return files


def _required_meta_file_keys(*, with_depth: bool, inspect: bool) -> list[tuple[str, str]]:
    """返回 (meta['files'] 键名, 磁盘文件名) 对应表。"""
    pairs = [("color", "color.png"), ("fg", "fg.png"), ("bg_clean", "bg_clean.png")]
    if with_depth:
        pairs.extend([("depth", "depth.png"), ("normal", "normal.png")])
    if inspect:
        pairs.append(("inspect", "inspect.jpg"))
    return pairs


def cache_is_valid(out_dir: Path, fingerprint: str, *, with_depth: bool, inspect: bool) -> bool:
    """检查目标目录是否已有同指纹且与 meta.json 记录一致的完整拆解产物。

    同时校验 meta['files'] 登记与磁盘存在性，防止跨图复用同一目录时旧 inspect.jpg / depth.png 制造假命中。
    """
    meta_path = out_dir / "meta.json"
    if not meta_path.is_file():
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(meta, dict) or meta.get("fingerprint") != fingerprint:
        return False
    files = meta.get("files")
    if not isinstance(files, dict):
        return False
    for key, name in _required_meta_file_keys(with_depth=with_depth, inspect=inspect):
        if not files.get(key):
            return False
        if not (out_dir / name).is_file():
            return False
    return True


def _gaussian_blur_f32(arr2d, sigma: float):
    """纯 numpy 可分离 1D 累加 float32 高斯模糊（免 scipy 依赖，1080p 峰值内存约 8 MB）。"""
    import numpy as np

    if not isinstance(sigma, (int, float)) or isinstance(sigma, bool) or not math.isfinite(sigma) or sigma < 0.0:
        raise ValueError(f"sigma 必须为非负有限数（当前 {sigma}）")
    arr = np.asarray(arr2d, dtype=np.float32)
    if arr.ndim != 2:
        raise ValueError(f"_gaussian_blur_f32 需要 2D 数组（当前 shape={arr.shape}）")
    if sigma == 0.0:
        return arr.copy()

    r = max(1, int(math.ceil(float(sigma) * 3.0)))
    xs = np.arange(-r, r + 1, dtype=np.float32)
    k = np.exp(-0.5 * (xs / float(sigma)) ** 2).astype(np.float32)
    k /= float(k.sum())

    h, w = arr.shape
    px = np.pad(arr, ((0, 0), (r, r)), mode="edge")
    tmp = np.zeros((h, w), dtype=np.float32)
    for i, weight in enumerate(k):
        tmp += float(weight) * px[:, i : i + w]

    py = np.pad(tmp, ((r, r), (0, 0)), mode="edge")
    out = np.zeros((h, w), dtype=np.float32)
    for i, weight in enumerate(k):
        out += float(weight) * py[i : i + h, :]
    return out


def dilate_binary_mask(mask_bool, radius: int):
    """纯 numpy 可分离矩形膨胀（用于前景遮罩外扩，免 scipy 依赖）。"""
    import numpy as np

    mask = np.asarray(mask_bool, dtype=bool)
    if radius <= 0:
        return mask.copy()
    h, w = mask.shape
    # 沿水平轴利用滑动前缀和实现 O(H*W) 精确膨胀
    pad_x = np.pad(mask.astype(np.int32), ((0, 0), (radius, radius)), mode="edge")
    cs_x = np.cumsum(np.pad(pad_x, ((0, 0), (1, 0))), axis=1)
    win = 2 * radius + 1
    hx = (cs_x[:, win:] - cs_x[:, :-win]) > 0
    # 沿垂直轴同理
    pad_y = np.pad(hx.astype(np.int32), ((radius, radius), (0, 0)), mode="edge")
    cs_y = np.cumsum(np.pad(pad_y, ((1, 0), (0, 0))), axis=0)
    hy = (cs_y[win:, :] - cs_y[:-win, :]) > 0
    return hy[:h, :w]


def normalize_depth_percentiles(
    pred,
    *,
    low: float = DEPTH_NORM_LOW,
    high: float = DEPTH_NORM_HIGH,
):
    """按分位数将模型预测深度稳健归一化到 [0, 1]（值越大离镜头越近）。"""
    import numpy as np

    if (
        not math.isfinite(low)
        or not math.isfinite(high)
        or not (0.0 <= low < high <= 100.0)
    ):
        raise ValueError(f"分位区间必须满足 0 <= low < high <= 100（当前 low={low}, high={high}）")
    arr = np.asarray(pred, dtype=np.float32)
    if arr.size == 0:
        raise ValueError("深度数组不能为空")
    lo, hi = np.percentile(arr, [low, high])
    span = float(hi - lo)
    if not np.isfinite(span) or span <= 1e-6:
        return np.zeros_like(arr, dtype=np.float32)
    return np.clip((arr - float(lo)) / span, 0.0, 1.0).astype(np.float32)


def depth_to_normal_rgb(
    depth,
    *,
    strength: float = NORMAL_STRENGTH,
    sigma: float = NORMAL_SIGMA,
):
    """由归一化深度图推导切线空间法线 RGB（uint8，平面深度朝向镜头为 (128,128,255)）。

    像素为正方形，X 与 Y 必须使用同一各向同性标度 min(H, W)，避免 16:9 画面 X 轴法线相对 Y 轴被拉长 1.78×。
    """
    import numpy as np

    if not math.isfinite(strength) or strength < 0.0:
        raise ValueError(f"strength 必须为非负有限数（当前 {strength}）")
    d = np.asarray(depth, dtype=np.float32)
    if d.ndim != 2:
        raise ValueError(f"深度图必须为 2D 数组（当前 shape={d.shape}）")
    ds = _gaussian_blur_f32(d, sigma=sigma)
    gy, gx = np.gradient(ds)
    # 图像 Y 向下、法线 Y 向上；X 朝右、Z 朝向镜头（+1）；使用各向同性标度 min(H, W)
    scale = float(min(d.shape[0], d.shape[1])) * 0.05
    nx = -gx * float(strength) * scale
    ny = gy * float(strength) * scale
    nz = np.ones_like(ds, dtype=np.float32)
    norm = np.sqrt(nx * nx + ny * ny + nz * nz) + 1e-8
    nx /= norm
    ny /= norm
    nz /= norm
    rgb = np.stack([nx * 0.5 + 0.5, ny * 0.5 + 0.5, nz * 0.5 + 0.5], axis=-1)
    return np.clip(np.rint(rgb * 255.0), 0, 255).astype(np.uint8)


def blend_inpainted_background(
    orig_rgb,
    inpaint_rgb,
    mask_full,
    *,
    feather_sigma: float = DECOMPOSE_FEATHER_SIGMA,
    core_mask=None,
):
    """仅在遮罩内部做平滑内羽化替换 LaMa 补全结果，遮罩外（mask == 0）严格保留原图 100% 原始清晰度。

    传入可选 `core_mask`（未膨胀的前景核心区）时，保证核心区内按 core_mask 权重彻底抹除前景、零鬼影残留，
    同时在外扩过渡带内平滑衰减至 0，遮罩外仍 100% 零 LaMa 混入。
    """
    import numpy as np

    orig = np.asarray(orig_rgb, dtype=np.float32)
    inp = np.asarray(inpaint_rgb, dtype=np.float32)
    mask = np.asarray(mask_full, dtype=np.float32)
    if (
        orig.ndim != 3
        or inp.ndim != 3
        or mask.ndim != 2
        or orig.shape != inp.shape
        or orig.shape[:2] != mask.shape
    ):
        raise ValueError(
            f"输入形状不一致（需要 3D RGB + 2D mask）：orig={orig.shape}, inpaint={inp.shape}, mask={mask.shape}"
        )
    if not math.isfinite(feather_sigma) or feather_sigma < 0.0:
        raise ValueError(f"feather_sigma 必须为非负有限数（当前 {feather_sigma}）")

    core = None
    if core_mask is not None:
        core = np.asarray(core_mask, dtype=np.float32)
        if core.ndim != 2 or core.shape != mask.shape:
            raise ValueError(f"core_mask 形状不一致：core={core.shape}, mask={mask.shape}")
        core = np.clip(core, 0.0, 1.0)

    m = np.clip(mask, 0.0, 1.0)
    if feather_sigma == 0.0:
        feather = m
    else:
        # 相对自身幅值归一化后做 (ratio - 0.5) * 2 内羽化：
        # 既保证 0/1 膨胀遮罩外侧严格 0% 外溢且边界 C0 连续，又兼容任意 [0, 1] 软遮罩不归零。
        blurred = _gaussian_blur_f32(m, sigma=feather_sigma)
        ratio = blurred / np.maximum(m, 1e-6)
        feather = np.where(m > 0.0, np.clip((ratio - 0.5) * 2.0, 0.0, 1.0) * m, 0.0).astype(np.float32)
    if core is not None:
        feather = np.where(m > 0.0, np.maximum(feather, core), 0.0).astype(np.float32)
    f3 = feather[..., None]
    return np.clip(orig * (1.0 - f3) + inp * f3, 0.0, 1.0).astype(np.float32)


def _path_is_under(target: Path, root: Path) -> bool:
    """判断 target 是否落在 root 下（同时检查字面绝对路径与 resolve 路径，兼容悬空软链或未建目录）。"""
    abs_t = Path(os.path.abspath(target))
    abs_r = Path(os.path.abspath(root))
    if abs_t.is_relative_to(abs_r):
        return True
    try:
        return target.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _ensure_data_guard(target: Path, *, data_root: Path | None = None) -> None:
    """凡指向 data/ 下的路径，必须经 paths.require_data_at 确认挂载与骨架完整，绝不静默建假 data/。"""
    root = paths.DATA if data_root is None else data_root
    if _path_is_under(target, root):
        paths.require_data_at(root)


def _ensure_model_cache_ready(*, data_root: Path | None = None) -> None:
    """确认模型缓存父目录可达，遵守「脚本绝不自动创建 data/」约束。"""
    cache_dir = Path(os.environ.get("HF_HUB_CACHE", str(paths.MODELS / "hub")))
    _ensure_data_guard(cache_dir, data_root=data_root)


# ---------- 模型推理层（延迟导入重依赖） ----------


def _run_birefnet(im):
    """用 BiRefNet_lite ONNX 提取 0..1 精细前景 Alpha 遮罩。"""
    import numpy as np
    import onnxruntime as ort
    from huggingface_hub import hf_hub_download
    from PIL import Image

    t0 = time.perf_counter()
    fp = hf_hub_download(repo_id=BIREFNET_REPO, filename=BIREFNET_FILE)
    sess = ort.InferenceSession(fp, providers=["CPUExecutionProvider"])
    inp = sess.get_inputs()[0]
    h = inp.shape[2] if isinstance(inp.shape[2], int) else 1024
    w = inp.shape[3] if isinstance(inp.shape[3], int) else 1024

    resized = im.convert("RGB").resize((w, h), Image.Resampling.BILINEAR)
    arr = np.asarray(resized, dtype=np.float32) / 255.0
    mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
    std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
    x = np.transpose((arr - mean) / std, (2, 0, 1))[None, ...]

    out = sess.run(None, {inp.name: x})[-1]
    logits = np.squeeze(out)
    if logits.min() < -0.05 or logits.max() > 1.05:
        alpha = 1.0 / (1.0 + np.exp(-np.clip(logits, -30.0, 30.0)))
    else:
        alpha = np.clip(logits, 0.0, 1.0)
    alpha_im = Image.fromarray((alpha * 255.0).astype(np.uint8)).resize(
        (im.width, im.height), Image.Resampling.BILINEAR
    )
    res = np.asarray(alpha_im, dtype=np.float32) / 255.0
    print(f"[matting] BiRefNet_lite 完成 ({time.perf_counter() - t0:.2f}s, 前景占比 {100.0 * (res > 0.5).mean():.1f}%)", flush=True)
    return res


def _run_lama(im, alpha, *, dilate_px: int, feather_sigma: float):
    """用 LaMa ONNX 修补前景遮挡区，输出无边缘拉丝的干净背景板。"""
    import numpy as np
    import onnxruntime as ort
    from huggingface_hub import hf_hub_download
    from PIL import Image

    t0 = time.perf_counter()
    fp = hf_hub_download(repo_id=LAMA_REPO, filename=LAMA_FILE)
    sess = ort.InferenceSession(fp, providers=["CPUExecutionProvider"])
    in_specs = sess.get_inputs()
    h_in = in_specs[0].shape[2] if isinstance(in_specs[0].shape[2], int) else 512
    w_in = in_specs[0].shape[3] if isinstance(in_specs[0].shape[3], int) else 512

    orig_rgb = np.asarray(im.convert("RGB"), dtype=np.float32) / 255.0
    core_bool = alpha > MATTE_ALPHA_THRESHOLD
    mask_full = dilate_binary_mask(core_bool, dilate_px).astype(np.float32)

    img_small = (
        np.asarray(im.convert("RGB").resize((w_in, h_in), Image.Resampling.BILINEAR), dtype=np.float32) / 255.0
    )
    # 用 BILINEAR 缩小后 > 0.0 二值化，防止 NEAREST 跳过细发丝/线稿对应的单像素遮罩
    mask_small = (
        np.asarray(
            Image.fromarray((mask_full * 255.0).astype(np.uint8)).resize((w_in, h_in), Image.Resampling.BILINEAR),
            dtype=np.float32,
        )
        / 255.0
    )
    mask_small = (mask_small > 0.0).astype(np.float32)

    img_t = np.transpose(img_small, (2, 0, 1))[None, ...].astype(np.float32)
    mask_t = mask_small[None, None, ...].astype(np.float32)

    feeds = {spec.name: (mask_t if "mask" in spec.name.lower() else img_t) for spec in in_specs}
    out = sess.run(None, feeds)[0][0]
    out_hwc = np.transpose(out, (1, 2, 0))
    # Carve/LaMa-ONNX lama_fp32.onnx 实测（2026-11-30 zeros/1-255/0.5/1.0 四档）固定输出 [0, 255] float32，
    # 必须无条件除以 255.0，不可按 max > 2.0 猜量纲（极暗夜场 max ≈ 1.17 会被误放大成纯白块）。
    out_hwc = np.clip(out_hwc / 255.0, 0.0, 1.0)
    inpaint_full = (
        np.asarray(
            Image.fromarray((out_hwc * 255.0).astype(np.uint8)).resize(
                (im.width, im.height), Image.Resampling.BICUBIC
            ),
            dtype=np.float32,
        )
        / 255.0
    )

    eff_sigma = min(float(feather_sigma), float(dilate_px) / 2.5) if dilate_px > 0 else 0.0
    comp = blend_inpainted_background(
        orig_rgb,
        inpaint_full,
        mask_full,
        feather_sigma=eff_sigma,
        core_mask=core_bool.astype(np.float32),
    )
    print(f"[inpaint] LaMa 完成 ({time.perf_counter() - t0:.2f}s, dilate={dilate_px}px)", flush=True)
    return Image.fromarray(np.clip(np.rint(comp * 255.0), 0, 255).astype(np.uint8))


def _run_depth(im):
    """用 Depth Anything V2 Base 估计归一化深度图（纯 PIL+numpy 前处理，免 torchvision 依赖）。"""
    import numpy as np
    import torch
    from PIL import Image
    from transformers import AutoModelForDepthEstimation

    t0 = time.perf_counter()
    model = AutoModelForDepthEstimation.from_pretrained(DEPTH_REPO)
    if torch.backends.mps.is_available():
        device = "mps"
    elif torch.cuda.is_available():
        device = "cuda"
    else:
        device = "cpu"
    model = model.to(device).eval()

    w_in, h_in = compute_depth_input_size(im.width, im.height)
    resized = im.convert("RGB").resize((w_in, h_in), Image.Resampling.BICUBIC)
    arr = np.asarray(resized, dtype=np.float32) / 255.0
    mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
    std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
    pixel_values = torch.from_numpy(np.transpose((arr - mean) / std, (2, 0, 1))[None, ...]).to(device)

    with torch.no_grad():
        pred = model(pixel_values=pixel_values).predicted_depth
    pred = (
        torch.nn.functional.interpolate(
            pred.unsqueeze(1), size=(im.height, im.width), mode="bicubic", align_corners=False
        )
        .squeeze(0)
        .squeeze(0)
        .cpu()
        .numpy()
    )
    depth = normalize_depth_percentiles(pred)
    print(f"[depth] Depth-Anything-V2-Base ({device}) 完成 ({time.perf_counter() - t0:.2f}s, {w_in}x{h_in})", flush=True)
    return depth


def _save_inspect_sheet(
    out_path: Path,
    orig_im,
    fg_rgba,
    bg_clean_im,
    depth=None,
) -> None:
    """生成 2×2 物理通道验收拼图，供 view_image 核查边缘抠图与背景补全质量。"""
    import numpy as np
    from PIL import Image

    tw = 640
    th = max(1, round(tw * (orig_im.height / max(1, orig_im.width))))
    sheet = Image.new("RGB", (tw * 2, th * 2), (18, 20, 24))
    sheet.paste(orig_im.resize((tw, th), Image.Resampling.LANCZOS), (0, 0))

    if depth is not None:
        d_rgb = np.stack([depth, depth * 0.85, 1.0 - depth * 0.4], axis=-1)
        top_right = Image.fromarray((np.clip(d_rgb, 0.0, 1.0) * 255.0).astype(np.uint8))
    else:
        alpha_u8 = fg_rgba.split()[-1]
        top_right = Image.merge("RGB", (alpha_u8, alpha_u8, alpha_u8))
    sheet.paste(top_right.resize((tw, th), Image.Resampling.LANCZOS), (tw, 0))

    fg_prev = Image.new("RGB", orig_im.size, (12, 26, 38))
    fg_prev.paste(fg_rgba, (0, 0), fg_rgba.split()[-1])
    sheet.paste(fg_prev.resize((tw, th), Image.Resampling.LANCZOS), (0, th))
    sheet.paste(bg_clean_im.resize((tw, th), Image.Resampling.LANCZOS), (tw, th))
    sheet.save(out_path, format="JPEG", quality=92)


def _build_cache_options(
    *,
    with_depth: bool,
    dilate_px: int,
    feather_sigma: float,
    normal_strength: float,
) -> dict[str, Any]:
    """构造缓存指纹选项字典：with_depth=False 时不绑定法线参数，并纳入模型 revision 与关键阈值。"""
    opts: dict[str, Any] = {
        "with_depth": bool(with_depth),
        "dilate_px": int(dilate_px),
        "feather_sigma": float(feather_sigma),
        "matte_alpha_threshold": float(MATTE_ALPHA_THRESHOLD),
        "birefnet": BIREFNET_REPO,
        "birefnet_rev": paths.model_revision(BIREFNET_REPO),
        "lama": LAMA_REPO,
        "lama_rev": paths.model_revision(LAMA_REPO),
    }
    if with_depth:
        opts["depth"] = DEPTH_REPO
        opts["depth_rev"] = paths.model_revision(DEPTH_REPO)
        opts["normal_strength"] = float(normal_strength)
        opts["normal_sigma"] = float(NORMAL_SIGMA)
    return opts


def _remove_if_exists(p: Path) -> None:
    try:
        if p.exists():
            p.unlink()
    except OSError:
        pass


def _generate_inspect_from_cache(out_dir: Path, meta: dict[str, Any], *, with_depth: bool) -> dict[str, Any]:
    """核心通道缓存命中但仅缺 inspect.jpg 时，直接读盘补拼验收图，避免重跑神经网络。"""
    import numpy as np
    from PIL import Image

    inspect_path = out_dir / "inspect.jpg"
    with (
        Image.open(out_dir / "color.png") as im_c,
        Image.open(out_dir / "fg.png") as im_fg,
        Image.open(out_dir / "bg_clean.png") as im_bg,
    ):
        depth = None
        if with_depth:
            with Image.open(out_dir / "depth.png") as im_d:
                depth = np.asarray(im_d.convert("L"), dtype=np.float32) / 255.0
        _save_inspect_sheet(inspect_path, im_c.convert("RGB"), im_fg.convert("RGBA"), im_bg.convert("RGB"), depth=depth)

    meta = dict(meta)
    files = dict(meta.get("files") or {})
    files["inspect"] = str(inspect_path)
    meta["files"] = files
    paths.atomic_write(out_dir / "meta.json", json.dumps(meta, ensure_ascii=False, indent=2))
    print(f"[CACHE] 命中已有拆解通道并补生验收拼图 -> {inspect_path}")
    return meta


def decompose_image(
    src_path: Path,
    out_dir: Path,
    *,
    with_depth: bool = False,
    dilate_px: int = DECOMPOSE_DILATE_PX,
    feather_sigma: float = DECOMPOSE_FEATHER_SIGMA,
    normal_strength: float = NORMAL_STRENGTH,
    inspect: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """执行完整拆解并按指纹缓存到 out_dir，返回产物元数据字典。"""
    if not src_path.is_file():
        fail(f"找不到输入图像：{src_path}")
    if dilate_px < 0:
        fail(f"--dilate 不能为负数（当前 {dilate_px}）")
    if not math.isfinite(feather_sigma) or feather_sigma < 0:
        fail(f"--feather-sigma 必须为非负有限数（当前 {feather_sigma}）")
    if not math.isfinite(normal_strength) or normal_strength < 0:
        fail(f"--normal-strength 必须为非负有限数（当前 {normal_strength}）")

    opts = _build_cache_options(
        with_depth=with_depth,
        dilate_px=dilate_px,
        feather_sigma=feather_sigma,
        normal_strength=normal_strength,
    )
    fp = input_fingerprint(src_path, opts)
    if not force and cache_is_valid(out_dir, fp, with_depth=with_depth, inspect=inspect):
        meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
        print(f"[CACHE] 命中已有拆解通道（指纹 {fp}）：{out_dir}")
        return meta

    # 若核心通道已命中指纹，仅新加了 --inspect，直接读盘补生 inspect.jpg 而免重跑神经网络
    if not force and inspect and cache_is_valid(out_dir, fp, with_depth=with_depth, inspect=False):
        meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
        return _generate_inspect_from_cache(out_dir, meta, with_depth=with_depth)

    _ensure_data_guard(out_dir)
    _ensure_model_cache_ready()

    try:
        import numpy as np
        from PIL import Image, ImageOps
    except ImportError as exc:
        fail(f"缺少基础图像依赖（numpy / pillow）：{exc}")

    try:
        import onnxruntime  # noqa: F401
    except ImportError as exc:
        fail(f"缺少 onnxruntime（BiRefNet 与 LaMa 依赖它）：{exc}")

    if with_depth:
        try:
            import torch  # noqa: F401
            import transformers  # noqa: F401
        except ImportError as exc:
            fail(f"--with-depth 需要 torch 与 transformers：{exc}")

    out_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(src_path) as raw_im:
        im = ImageOps.exif_transpose(raw_im).convert("RGB")
    color_path = out_dir / "color.png"
    im.save(color_path, format="PNG")

    alpha = _run_birefnet(im)
    rgb_u8 = np.asarray(im, dtype=np.uint8)
    a_u8 = np.clip(np.rint(alpha * 255.0), 0, 255).astype(np.uint8)
    fg_rgba = Image.fromarray(np.dstack([rgb_u8, a_u8]), mode="RGBA")
    fg_path = out_dir / "fg.png"
    fg_rgba.save(fg_path, format="PNG")

    bg_clean = _run_lama(im, alpha, dilate_px=dilate_px, feather_sigma=feather_sigma)
    bg_path = out_dir / "bg_clean.png"
    bg_clean.save(bg_path, format="PNG")

    depth = None
    depth_path: Path | None = None
    normal_path: Path | None = None
    if with_depth:
        depth = _run_depth(im)
        depth_path = out_dir / "depth.png"
        Image.fromarray(np.clip(np.rint(depth * 255.0), 0, 255).astype(np.uint8)).save(depth_path, format="PNG")
        normal_rgb = depth_to_normal_rgb(depth, strength=normal_strength, sigma=NORMAL_SIGMA)
        normal_path = out_dir / "normal.png"
        Image.fromarray(normal_rgb, mode="RGB").save(normal_path, format="PNG")
    else:
        # 覆写同一目录且本次不生成深度时清理旧残余，避免误读上一张图的深度/法线
        _remove_if_exists(out_dir / "depth.png")
        _remove_if_exists(out_dir / "normal.png")

    inspect_path: Path | None = None
    if inspect:
        inspect_path = out_dir / "inspect.jpg"
        _save_inspect_sheet(inspect_path, im, fg_rgba, bg_clean, depth=depth)
    else:
        # 清理旧图残余的 inspect.jpg，防止后续同目录操作或人眼误看旧验收图
        _remove_if_exists(out_dir / "inspect.jpg")

    # 首次冷缓存下载模型后 refs/main 才落盘（model_revision 由 None 变为真实 commit sha），
    # 推理结束重算 opts 与 fp 再写 meta.json，保证第二次同参运行立即命中缓存。
    opts = _build_cache_options(
        with_depth=with_depth,
        dilate_px=dilate_px,
        feather_sigma=feather_sigma,
        normal_strength=normal_strength,
    )
    fp = input_fingerprint(src_path, opts)

    meta = {
        "fingerprint": fp,
        "source": str(src_path.resolve()),
        "width": im.width,
        "height": im.height,
        "options": opts,
        "files": {
            "color": str(color_path),
            "fg": str(fg_path),
            "bg_clean": str(bg_path),
            "depth": str(depth_path) if depth_path else None,
            "normal": str(normal_path) if normal_path else None,
            "inspect": str(inspect_path) if inspect_path else None,
        },
    }
    paths.atomic_write(out_dir / "meta.json", json.dumps(meta, ensure_ascii=False, indent=2))
    print(f"[OK] 通道拆解完成 -> {out_dir}")
    for k, v in meta["files"].items():
        if v:
            print(f"    {k:8s}: {v}")
    return meta


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("image", type=Path, help="输入静态图像（如 --context 导出的原帧或静图素材）")
    ap.add_argument("--out-dir", type=Path, required=True, help="通道输出目录（推荐 <期>/motion/_scratch/channels/<名>）")
    ap.add_argument("--with-depth", action="store_true", help="同时生成 Depth Anything V2 深度图与推导法线图")
    ap.add_argument("--dilate", type=int, default=DECOMPOSE_DILATE_PX, help=f"背景补全遮罩膨胀像素（默认 {DECOMPOSE_DILATE_PX}）")
    ap.add_argument("--feather-sigma", type=float, default=DECOMPOSE_FEATHER_SIGMA, help=f"背景融合羽化 σ（默认 {DECOMPOSE_FEATHER_SIGMA}）")
    ap.add_argument("--normal-strength", type=float, default=NORMAL_STRENGTH, help=f"法线梯度强度（默认 {NORMAL_STRENGTH}）")
    ap.add_argument("--inspect", action="store_true", help="生成 2×2 自查拼图 inspect.jpg 供 view_image 验收")
    ap.add_argument("--force", action="store_true", help="忽略指纹缓存强制重新推理")
    a = ap.parse_args()

    decompose_image(
        a.image,
        a.out_dir,
        with_depth=a.with_depth,
        dilate_px=a.dilate,
        feather_sigma=a.feather_sigma,
        normal_strength=a.normal_strength,
        inspect=a.inspect,
        force=a.force,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
