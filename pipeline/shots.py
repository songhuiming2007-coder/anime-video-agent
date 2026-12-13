"""镜头切分与代表帧（Phase 0 动作，一部番做一次）。

    python -m pipeline.shots calibrate <视频>          # 定阈值，先跑这个
    python -m pipeline.shots build <视频> --anime 春物 --season 1 --episode 3
    python -m pipeline.shots frames 春物 S01E03        # 每镜头抽一张代表帧
    python -m pipeline.shots caption-frames 罪恶王冠 S01E01  # VLM 打标专用帧（长镜头多帧）
    python -m pipeline.shots gallery EGOIST SP05       # 出镜头画廊 HTML（看图选锚点）

**检索单元是镜头，不是帧**（ADR-0003）。字幕索引的单元是「2 行滑窗 + 时间码」，
是时间区间；视觉索引若以帧为单位，两边对不上，融合时要做区间到点的映射，凭空多一层。
镜头同样是时间区间，天然可交。而且镜头才是排片真正要的东西——
切一个镜头出来是完整的，切半个镜头是穿帮。

产物 `data/library/shots/<番>_SxxEyy.json`，与字幕索引、片源登记表并列。
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import html
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Iterator

from . import ffmpeg_env, paths, sheet
from .keys import format_key, key_sort, parse_key

# **`ingest` 不在模块顶层 import。** 它经 `subindex` 拖进 pysubs2 与整条字幕栈，
# 而 `shots` 里只有 `build()` 真正要片源登记表（`load()`/`frames()`/`caption_frames()`
# 只需要镜头表与 meta 里的 source 路径）。这条依赖本来也不便宜：ADR-0016 把云端的
# 角色定成**纯无头推理节点**，而 `vindex captions` 要 import `shots`——顶层拖进字幕栈，
# 云端就得为了给镜头抽帧装一整套字幕解析，而它一行都用不上（2026-09-11 实测：
# 云端 it-venv 没有 pysubs2，导入直接炸）。

SHOTS_DIR = paths.DATA / "library" / "shots"
FRAMES_DIR = SHOTS_DIR / "frames"

# **扫描阈值，不是判定阈值。** 用一个比任何可能采用的判定阈值都低的数扫一遍，
# 把候选切点连同分数全存下来；判定阈值随后在这份数据上过滤即可。
#
# 这样做的依据是实测出来的一条性质：**scdet 低阈值的输出是高阈值输出的严格超集，
# 且同一个切点的分数一字不差**（2026-08-03 在 S01E01 的 30 秒窗口上比对：
# threshold=3 出 6 条，threshold=10 出 4 条，那 4 条的 score 完全相同）。
#
# 它值钱的地方在于成本：一集解码要一分钟，41 集四十分钟。没有这条性质，
# `calibrate` 试六个阈值就要解码六遍，而阈值本来就是要反复试的——
# ADR-0003 写着「镜头切分阈值要实测定，不许抄默认值」。
SCAN_THRESHOLD = 3.0

# 标定时对比的阈值档位。不是候选答案清单，是让人看见「密度随阈值怎么变」的取样。
CALIBRATE_GRID = (5.0, 8.0, 10.0, 12.0, 15.0, 20.0)

# 实拍可选切镜后端（M3）：`scdet`（默认，保持存量动漫兼容）或 `transnetv2`（解决实拍叠化/慢淡出/手持晃动）。
# TransNetV2 输出每帧转场概率 ∈ [0, 1]：扫描下限 0.1 保留候选峰值供免解码 rebuild，标定档位覆盖 0.1–0.7。
VALID_SHOT_DETECTORS = ("scdet", "transnetv2")
TRANSNET_REPO = "elya5/transnetv2"
TRANSNET_ONNX = "transnetv2.onnx"
TRANSNET_SCAN_THRESHOLD = 0.1
TRANSNET_CALIBRATE_GRID = (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7)
TRANSNET_FRAME_W = 48
TRANSNET_FRAME_H = 27
TRANSNET_WINDOW = 100
TRANSNET_STRIDE = 50
TRANSNET_PAD = 25

# scdet 的日志行。**不能按行切**：ffmpeg 的进度行会和它挤在同一行里
# （实测 `frame= 346 fps=0.0 ... [scdet @ 0x...] lavfi.scd.score: ...`），
# 按行切会漏掉挤在一起的那些。所以在整段输出上 finditer。
SCD = re.compile(r"lavfi\.scd\.score:\s*([\d.]+),\s*lavfi\.scd\.time:\s*([\d.]+)")

# 代表帧的宽度。448 是 WD-Tagger 的输入边长；画面通道的 CLIP 只要 224，
# 取大的那个，小的自己缩——反过来就要重抽。
FRAME_W = 448

# Phase 0 批量镜头扫描/抽帧按集并发与单路 ffmpeg 线程上限（Perf v2 P6）：
# 外置 T7 SSD 顺序读 ~1 GB/s 可轻松喂饱 3 路 1080p 蓝光流（每路 ~3–8 MB/s），
# 每路 scdet 限 2 线程总计 6 线程，留足系统与桌面交互核余量；
# 硬上限 6 路（12 线程并接近 Apple Silicon VideoToolbox 并发会话上限，防 16GB 机型内存抖动/软解回退）。
SHOTS_SCAN_WORKERS = 3
SHOTS_MAX_WORKERS = 6
SHOTS_SCAN_THREADS = 2


def shot_detector(anime: str, key: str | None = None) -> str:
    """该素材池启用的切镜后端（`visual.shot_detector.<池>`，默认 `scdet` 保持存量兼容）。"""
    table = paths.conf("visual.shot_detector")
    raw = table.get(f"{anime}/{key}") if (isinstance(table, dict) and key) else None
    if raw is None and isinstance(table, dict):
        raw = table.get(anime)
    det = "scdet" if raw is None else str(raw).strip()
    if det not in VALID_SHOT_DETECTORS:
        raise SystemExit(
            f"FAIL config/project.json 的 visual.shot_detector[{anime!r}] = {det!r} 不认识，"
            f"可选：{'、'.join(VALID_SHOT_DETECTORS)}"
        )
    return det


def _meta_detector_id(detector: str) -> str:
    """配置后端名 → `shots/*.json` `meta.detector` 规范标识。"""
    if detector == "scdet":
        return "ffmpeg-scdet"
    if detector == "transnetv2":
        return "transnetv2"
    raise SystemExit(f"FAIL 不认识的切镜后端：{detector!r}（可选：{'、'.join(VALID_SHOT_DETECTORS)}）")


def _detector_from_meta(raw: str | None) -> str:
    """`meta.detector` → 规范配置后端名（旧镜头表缺省无 detector 字段时按 `scdet` 兼容）。"""
    if raw is None or raw in ("ffmpeg-scdet", "scdet"):
        return "scdet"
    if raw == "transnetv2":
        return "transnetv2"
    return str(raw)


def threshold(anime: str, key: str | None = None) -> float:
    """镜头切分阈值。**没有默认值，缺配置就失败。**

    ADR-0003：「镜头切分用 ffmpeg 的场景检测。阈值要实测定，不许抄默认值」。

    **按番分键**（2026-09-05 审计 P1-1）：全局单一标量时代，给新番标定就得改
    全局值，旧番镜头表随即被 load() 对账判死——「换一部番就要动全局配置」正是
    总纲点名的缺陷。改成 {番: 值} 后新番标定只加一行，旧番不动。
    旧的单标量配置拒绝沿用：静默当全局值用等于回到「抄默认值」。

    **按集键覆盖**（2026-09-07，EGOIST 企划池）：`"<番>/<集键>"` 扁平键优先，
    没有就回退 `"<番>"`。SP 池里 MV/Live/微动共用番名键，而 load() 会对账——
    Live 用高阈值建的表，不能因 config 换成 MV 的值就永远判死。扁平键而不是
    嵌套 dict：不碰既有值的结构假定（用户定）。
    """
    table = paths.conf("visual.scene_threshold")
    t = table.get(f"{anime}/{key}") if (isinstance(table, dict) and key) else None
    if t is None:
        t = table.get(anime) if isinstance(table, dict) else None
    if t is None:
        raise SystemExit(
            f"FAIL config/project.json 的 visual.scene_threshold 里没有《{anime}》。\n"
            f"     阈值逐番标定、按番分键（ADR-0003）：\n"
            f"     python -m pipeline.shots calibrate <该番一集视频>\n"
            f"     看完对照表把选定的数写进 visual.scene_threshold 的「{anime}」键\n"
            f"     （单素材覆盖用扁平键「{anime}/{key or '集键'}」，如 EGOIST/SP04）"
        )
    return float(t)


def min_shot() -> float:
    """短于这个秒数的镜头并进前一个镜头。

    **代价要说清楚：合并会把一段时间划给邻居的角色集合**，于是「这个镜头里有 X」
    这个判断在被合并的那一小段上可能是假的。角色过滤整条链建在「检测到 X 可信」上，
    所以这里取值要小——只吃掉几帧的闪帧和转场残留，不吃真镜头。

    0.5 秒的依据是动画的镜头长度分布：单镜头通常 2–5 秒（`cover.MIN_GAP` 同源），
    半秒以下基本不是叙事镜头，是切换过程里被判成一刀的中间帧。
    """
    return float(paths.conf("visual.min_shot", 0.5))


_TRANSNET_SESS = None
_TRANSNET_LOCK = threading.Lock()


def _local_transnetv2_path() -> Path | None:
    cfg_path = paths.conf("visual.transnetv2_model")
    cands = []
    if cfg_path:
        cands.append(Path(str(cfg_path)))
    cands.append(paths.MODELS / "transnetv2" / TRANSNET_ONNX)
    for p in cands:
        if p.is_file():
            return p
    return None


def _transnetv2_session():
    """延迟加载 TransNetV2 ONNX 推理会话（零顶层 ML 导入，HF 缓存受 paths 钉盘）。"""
    global _TRANSNET_SESS
    with _TRANSNET_LOCK:
        if _TRANSNET_SESS is None:
            import onnxruntime as ort

            local = _local_transnetv2_path()
            if local is not None:
                model_path = str(local)
            else:
                from huggingface_hub import hf_hub_download

                model_path = hf_hub_download(TRANSNET_REPO, TRANSNET_ONNX)
            _TRANSNET_SESS = ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])
        return _TRANSNET_SESS


def iter_transnetv2_windows(chunks) -> Iterator[tuple[list, int]]:
    """TransNetV2 流式 100 帧滑窗生成器（纯函数，`scan_transnetv2` 唯一真源）。

    接收每次 `<= TRANSNET_STRIDE`（50）帧的块迭代器，按「左 25 帧上下文 + 当前核心（≤50）+
    右 25 帧上下文」产出 `(长度为 100 的窗口帧列表, 当前核心帧数)`；
    片首复制第 0 帧补左上下文，片尾复制末帧补齐至 100 帧，保证拼接后与源片帧数严格相等。
    """
    it = iter(chunks)
    cur = list(next(it, ()))
    if not cur:
        return
    prev_tail = [cur[0]] * TRANSNET_PAD
    nxt = list(next(it, ()))
    while cur:
        last_frame = nxt[-1] if nxt else cur[-1]
        right = nxt[:TRANSNET_PAD]
        win = prev_tail + cur + right
        if len(win) < TRANSNET_WINDOW:
            win = win + [last_frame] * (TRANSNET_WINDOW - len(win))
        else:
            win = win[:TRANSNET_WINDOW]
        yield win, len(cur)
        if not nxt:
            break
        combined = prev_tail + cur
        prev_tail = combined[-TRANSNET_PAD:]
        cur = nxt
        nxt = list(next(it, ()))


def transnetv2_windows(n_frames: int) -> list[tuple[list[int], int, int]]:
    """基于 `iter_transnetv2_windows` 生成 `n_frames` 帧的 100 帧滑窗计划：`[(长度 100 源帧下标, 核心起点, 核心终点)]`。"""
    if n_frames <= 0:
        return []
    chunks = [
        list(range(s, min(n_frames, s + TRANSNET_STRIDE)))
        for s in range(0, n_frames, TRANSNET_STRIDE)
    ]
    out: list[tuple[list[int], int, int]] = []
    cursor = 0
    for win, core_len in iter_transnetv2_windows(chunks):
        out.append((win, cursor, cursor + core_len))
        cursor += core_len
    return out


def _extract_transnetv2_single_probs(raw_outputs, *, expected_len: int = TRANSNET_WINDOW) -> list[float]:
    """从 TransNetV2 ONNX 输出张量提取单帧转场概率序列（纯函数，硬校验形状与 `[0, 1]` 概率契约）。

    实测 `elya5/transnetv2/transnetv2.onnx`（2026-12-11）：
    - 输入 `input`：`[1, 100, 27, 48, 3]` `float32`，值域 `[0, 255]`（图内自带归一化，绝不提前 `/255`）；
    - 输出 `534`（single_frame_pred）与 `535`（all_frames_pred）：均为 `[1, 100, 1]` `float32`，
      图内已过 sigmoid，直接输出 `[0, 1]` 概率。
    这里不做逐窗启发式 sigmoid（防止 logits 模型在局部窗口落进 `[0, 1]` 时量纲漂移），
    形状或值域不符当场硬失败，杜绝静默长度折叠成空切片。
    """
    import numpy as np

    if not raw_outputs:
        raise SystemExit("FAIL TransNetV2 ONNX 未返回任何输出张量")
    arr = np.asarray(raw_outputs[0], dtype=np.float32)
    if arr.ndim == 3 and arr.shape[0] == 1 and arr.shape[1] == expected_len and arr.shape[2] >= 1:
        vec = arr[0, :, 0]
    elif arr.ndim == 2 and arr.shape[0] == 1 and arr.shape[1] == expected_len:
        vec = arr[0, :]
    elif arr.ndim == 2 and arr.shape[0] == expected_len and arr.shape[1] >= 1:
        vec = arr[:, 0]
    elif arr.ndim == 1 and arr.shape[0] == expected_len:
        vec = arr
    else:
        raise SystemExit(
            f"FAIL TransNetV2 输出形状 {tuple(arr.shape)} 不符合契约"
            f"（期望 [1, {expected_len}, 1] 等时间维 T={expected_len} 的单帧概率张量）"
        )
    if not bool(np.all(np.isfinite(vec))):
        raise SystemExit("FAIL TransNetV2 输出包含 NaN/Inf，拒绝使用")
    lo, hi = float(vec.min()), float(vec.max())
    if lo < -1e-4 or hi > 1.0 + 1e-4:
        raise SystemExit(
            f"FAIL TransNetV2 输出值域 [{lo:.4f}, {hi:.4f}] 超出概率区间 [0, 1]"
            f"（疑似未经 sigmoid 的 logits 模型，与默认契约不符）"
        )
    vec = np.clip(vec, 0.0, 1.0)
    return [float(x) for x in vec]


def transnetv2_probs_to_cuts(
    probs,
    fps: float,
    scan_threshold: float = TRANSNET_SCAN_THRESHOLD,
) -> list[tuple[float, float]]:
    """逐帧转场概率 → 候选切点 `[(时刻, 峰值概率)]`（纯函数）。

    保留所有 `>= scan_threshold` 的局部峰值（含平顶平台取中点），将峰值帧 `f` 映射为
    新镜头首帧时刻 `(f + 1) / fps`（与 TransNetV2 `predictions_to_scenes` 同源）。
    提高阈值时输出严格为低阈值子集且分数不变，保证免解码 `rebuild` 成立。
    """
    if fps <= 0:
        raise ValueError(f"fps 必须 > 0，收到 {fps}")
    vals = [float(p) for p in probs]
    n = len(vals)
    if n < 2:
        return []

    cuts: list[tuple[float, float]] = []
    i = 0
    while i < n:
        v = vals[i]
        if v < scan_threshold:
            i += 1
            continue
        j = i
        while j + 1 < n and vals[j + 1] == v:
            j += 1
        left_ok = (i == 0) or (v > vals[i - 1])
        right_ok = (j == n - 1) or (v > vals[j + 1])
        if left_ok and right_ok:
            peak = (i + j) // 2
            if peak < n - 1:
                cuts.append((round((peak + 1) / fps, 4), round(v, 4)))
        i = j + 1
    cuts.sort()
    return cuts


def _prepare_transnetv2_input(window_rgb, inp_shape, inp_type: str):
    """按 ONNX 输入契约整理单窗 `[100, 27, 48, 3]` RGB 张量（纯函数，保留 `[0, 255]` 值域）。

    支持并校验标准 `[1, 100, 27, 48, 3]`（`elya5/transnetv2` 实测契约）及常见转置变体
    （`[1, 100, 3, 27, 48]`、`[1, 3, 100, 27, 48]`、`[1, 100, 48, 27, 3]`、`[100, 27, 48, 3]`）；
    不认识的维度当场硬失败，不静默喂错轴。
    """
    import numpy as np

    x = np.asarray(window_rgb)
    if x.shape != (TRANSNET_WINDOW, TRANSNET_FRAME_H, TRANSNET_FRAME_W, 3):
        raise SystemExit(
            f"FAIL TransNetV2 单窗帧形状为 {x.shape}，期望 "
            f"({TRANSNET_WINDOW}, {TRANSNET_FRAME_H}, {TRANSNET_FRAME_W}, 3)"
        )
    shape = tuple(inp_shape)
    if len(shape) == 5:
        if shape[1] == 3 and shape[4] != 3:
            # [B, C, T, H, W]
            x = x.transpose(3, 0, 1, 2)
        elif shape[2] == 3 and shape[4] != 3:
            # [B, T, C, H, W]
            x = x.transpose(0, 3, 1, 2)
        elif shape[2] == TRANSNET_FRAME_W and shape[3] == TRANSNET_FRAME_H and shape[4] == 3:
            # [B, T, W, H, C]
            x = x.transpose(0, 2, 1, 3)
        elif shape[2] in (TRANSNET_FRAME_H, None) or isinstance(shape[2], str):
            # 标准 [B, T, H, W, C]（含动态符号维）
            pass
        else:
            raise SystemExit(f"FAIL 不认识的 TransNetV2 5D 输入形状：{shape}")
        x = x[None]
    elif len(shape) == 4:
        if shape[1] == TRANSNET_FRAME_W and shape[2] == TRANSNET_FRAME_H and shape[3] == 3:
            x = x.transpose(0, 2, 1, 3)
        elif shape[1] in (TRANSNET_FRAME_H, None) or isinstance(shape[1], str):
            pass
        else:
            raise SystemExit(f"FAIL 不认识的 TransNetV2 4D 输入形状：{shape}")
    else:
        raise SystemExit(f"FAIL 不认识的 TransNetV2 输入维数：{shape}")

    if "uint8" in inp_type:
        return x.astype(np.uint8)
    # 实测 elya5/transnetv2/transnetv2.onnx 吃 float32 [0, 255]（图内已含归一化；除以 255 会令切点峰值由 0.99 塌缩到 0.01）
    return x.astype(np.float32)


def _run_transnetv2_window(sess, window_rgb) -> list[float]:
    """执行单窗（100 帧 27×48×3 RGB）ONNX 推理并校验输出长度与概率值域。"""
    inp = sess.get_inputs()[0]
    x = _prepare_transnetv2_input(window_rgb, inp.shape, inp.type)
    with _TRANSNET_LOCK:
        outs = sess.run(None, {inp.name: x})
    return _extract_transnetv2_single_probs(outs, expected_len=TRANSNET_WINDOW)


def effective_scan_fps(
    r_fps: str | None,
    avg_fps: str | None = None,
    *,
    field_order: str | None = None,
) -> float:
    """计算流式逐帧解码的实际帧率（纯函数，与 `_transnetv2_ffmpeg_cmd` 的 `-fps_mode passthrough` 配对）。

    广电/DVD 1080i 隔行源常报场率 `r_frame_rate=60000/1001` 而 `avg_frame_rate=30000/1001`
    （`r ≈ 2 × avg`）。配合 `-fps_mode passthrough` 原样吐编码帧（不按 `r_frame_rate` 复制帧）时，
    应以帧率 `avg_frame_rate`（30000/1001）换算时间码，避免 0.5× 压缩或 CFR 复制导致 2× 翻倍。
    """
    r = _parse_fps_ratio(r_fps)
    avg = _parse_fps_ratio(avg_fps)
    if r is not None and avg is not None and str(field_order or "").strip().lower() in INTERLACED_ORDERS:
        if abs(r - 2.0 * avg) / (2.0 * avg) <= VFR_TOL:
            return avg
    fps = r if r is not None else avg
    if fps is None:
        raise SystemExit(f"FAIL 无法解析片源帧率（r={r_fps!r}, avg={avg_fps!r}）")
    return fps


def _transnetv2_ffmpeg_cmd(video: Path, duration: float | None = None) -> list[str]:
    """构造 TransNetV2 流式解码 ffmpeg 命令（纯函数）。

    必须显式传 `-fps_mode passthrough`（与 `_extract_cmd` 同源）：`-f rawvideo` 默认走 `-fps_mode cfr`，
    遇 1080i 隔行源（`r_frame_rate ≈ 2 × avg_frame_rate`）会把每帧复制成 2 帧补到场率，
    再除以 `effective_scan_fps` 会把全部切点时间码静默翻倍（2×）并截断后半片。
    """
    cmd = [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-v", "error"]
    if duration is not None:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += [
        "-i", str(video), "-an", "-sn", "-dn",
        "-vf", f"scale={TRANSNET_FRAME_W}:{TRANSNET_FRAME_H}:flags=bilinear",
        "-fps_mode", "passthrough",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    ]
    return cmd


def scan_transnetv2(video: Path, duration: float | None = None) -> list[tuple[float, float]]:
    """使用 TransNetV2 扫描实拍片源，返回同构候选切点 `[(时刻, 概率分数)]`。

    通过 ffmpeg 管道按 48×27 RGB24 + `-fps_mode passthrough` 流式解码（不依赖 OpenCV、原生支持 10-bit HEVC/HDR/MKV），
    `stderr` 重定向到临时文件杜绝长片告警写满 64KB 管道死锁；
    每次仅驻留 100 帧窗口（< 1 MB 内存），输出全部 `>= TRANSNET_SCAN_THRESHOLD` 的峰值候选供免解码 `rebuild`。
    """
    import numpy as np

    r_fps, avg_fps, field_order = _probe_vfr(video)
    fps = effective_scan_fps(r_fps, avg_fps, field_order=field_order)

    sess = _transnetv2_session()
    cmd = _transnetv2_ffmpeg_cmd(video, duration)
    frame_bytes = TRANSNET_FRAME_W * TRANSNET_FRAME_H * 3

    probs: list[float] = []
    with tempfile.TemporaryFile() as err_f:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err_f)
        assert proc.stdout is not None

        def _iter_chunks() -> Iterator[list[np.ndarray]]:
            need = frame_bytes * TRANSNET_STRIDE
            while True:
                parts: list[bytes] = []
                got = 0
                while got < need:
                    piece = proc.stdout.read(need - got)
                    if not piece:
                        break
                    parts.append(piece)
                    got += len(piece)
                buf = b"".join(parts)
                n_got = len(buf) // frame_bytes
                if n_got == 0:
                    return
                arr = np.frombuffer(buf[: n_got * frame_bytes], dtype=np.uint8).reshape(
                    n_got, TRANSNET_FRAME_H, TRANSNET_FRAME_W, 3
                )
                yield [arr[k] for k in range(n_got)]

        try:
            for win, core_len in iter_transnetv2_windows(_iter_chunks()):
                win_probs = _run_transnetv2_window(sess, np.stack(win, axis=0))
                if len(win_probs) != TRANSNET_WINDOW:
                    raise SystemExit(
                        f"FAIL TransNetV2 单窗输出 {len(win_probs)} 帧，期望 {TRANSNET_WINDOW}"
                    )
                probs.extend(win_probs[TRANSNET_PAD : TRANSNET_PAD + core_len])
            rc = proc.wait()
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        finally:
            proc.stdout.close()
        err_f.seek(0)
        stderr_txt = err_f.read().decode("utf-8", errors="replace")
    if rc != 0:
        raise SystemExit(f"FAIL ffmpeg 解码失败（transnetv2 扫描）：{video}\n{stderr_txt[-800:]}")
    return transnetv2_probs_to_cuts(probs, fps)


def _scdet_ffmpeg_cmd(
    video: Path,
    duration: float | None = None,
    *,
    threads: int | None = None,
) -> list[str]:
    """构造 ffmpeg-scdet 场景检测命令（纯函数）。

    单集默认 `threads=None` 保持原行为；并发批量扫描时显式传 `-threads SHOTS_SCAN_THREADS`
    置于 `-i` 之前，防止多路 ffmpeg 抢满全部 CPU 核。
    """
    cmd = [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-v", "info", "-nostats"]
    if threads is not None:
        if isinstance(threads, bool) or not isinstance(threads, int) or threads < 1:
            raise ValueError(f"threads 必须是 >= 1 的整数，实得 {threads!r}")
        cmd += ["-threads", str(threads)]
    if duration is not None:
        # 显式拼在 `-i` 之前作为输入截断时长；此前按魔数下标 `cmd[6:6]` 插入，
        # 补加 `-nostdin` 后把 `-t` 塞进 `-i` 与视频路径之间导致 ffmpeg 直接报错。
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-i", str(video), "-an", "-sn", "-dn",
            "-vf", f"scdet=threshold={SCAN_THRESHOLD}", "-f", "null", "-"]
    return cmd


def resolve_batch_workers(
    workers: int,
    detectors: list[str] | tuple[str, ...] | set[str] = (),
) -> int:
    """解析批量镜头扫描的有效并发度（纯函数）。

    - 校验 `workers` 为 >= 1 的正整数；
    - 若本批任一集启用 `transnetv2` 神经切镜，自动把并发度收窄为 `1`
      （避免多份模型推理并发吃爆 GPU/内存，且绝不静默降级为 scdet）；
    - 否则夹紧至安全上限 `SHOTS_MAX_WORKERS`（防止传入超大值打爆内存/外置盘/硬解会话）。
    """
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise SystemExit(f"FAIL --workers 必须是 >= 1 的整数，实得 {workers!r}")
    if any(d == "transnetv2" for d in detectors):
        return 1
    return min(workers, SHOTS_MAX_WORKERS)


def resolve_scan_threads(eff_workers: int, n_items: int) -> int | None:
    """并发批量扫描时返回每路 scdet 线程上限 `SHOTS_SCAN_THREADS`，单集或串行保持原行为 `None`（纯函数）。"""
    return SHOTS_SCAN_THREADS if (eff_workers > 1 and n_items > 1) else None


def scan(
    video: Path,
    duration: float | None = None,
    *,
    detector: str = "scdet",
    threads: int | None = None,
) -> list[tuple[float, float]]:
    """解码全片跑场景检测，返回 [(时间, 分数)]，按时间升序。

    默认走 `scdet`（一集约一分钟，实测 120 秒素材 5.06 秒挂钟）；
    `detector="transnetv2"` 切至实拍神经切镜后端。
    并发批量扫描时传入 `threads=SHOTS_SCAN_THREADS` 限制单路 ffmpeg 线程数；单集默认 `None` 保持原行为。
    """
    if detector == "transnetv2":
        return scan_transnetv2(video, duration)
    if detector != "scdet":
        raise SystemExit(f"FAIL 不认识的切镜后端：{detector!r}（可选：{'、'.join(VALID_SHOT_DETECTORS)}）")
    cmd = _scdet_ffmpeg_cmd(video, duration, threads=threads)
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"FAIL ffmpeg 场景检测失败：{video}\n{r.stderr[-800:]}")
    cuts = [(float(t), float(s)) for s, t in SCD.findall(r.stderr)]
    cuts.sort()
    return cuts


def cut(cuts: list[tuple[float, float]], thr: float, duration: float,
        floor: float) -> list[dict]:
    """候选切点 → 镜头表。纯函数，不碰 ffmpeg。

    切点报的是**新镜头的第一帧**，所以镜头是 [切点, 下一个切点)，
    首尾分别补上 0 和片长。

    短于 `floor` 的镜头并进前一个（首个镜头无处可并，就并进后一个）。
    """
    marks = sorted(t for t, s in cuts if s >= thr and 0.0 < t < duration)
    bounds = [0.0] + marks + [duration]

    shots: list[list[float]] = []
    for a, b in zip(bounds, bounds[1:]):
        if b - a < floor and shots:
            shots[-1][1] = b            # 太短，并进前一个
        else:
            shots.append([a, b])
    # 首个镜头太短时上面并不掉（没有前一个），这里并进后一个
    while len(shots) > 1 and shots[0][1] - shots[0][0] < floor:
        shots[1][0] = shots[0][0]
        shots.pop(0)

    return [{"i": i, "start": round(a, 3), "end": round(b, 3),
             "rep": round((a + b) / 2, 3)}
            for i, (a, b) in enumerate(shots)]


def _key(season: int | None, episode: int) -> str:
    # season=None 是 SP 特典集（ADR-0010 决策二）；season=0 已被 OVA（S00E0x）占用，别拿它占 SP
    return format_key(season, episode)


#: VFR 判定门槛：1% 偏离容忍容器舍入，可靠拦截可变帧率片源（全仓唯一真源，ingest.py 复用）。
VFR_TOL = 0.01
INTERLACED_ORDERS = frozenset({"tt", "bb", "tb", "bt"})
_STANDARD_CFR = (
    ("24000/1001", 24000 / 1001),
    ("24", 24.0),
    ("25", 25.0),
    ("30000/1001", 30000 / 1001),
    ("30", 30.0),
    ("50", 50.0),
    ("60000/1001", 60000 / 1001),
    ("60", 60.0),
)


def _parse_fps_ratio(raw: str | None) -> float | None:
    if not raw:
        return None
    s = str(raw).strip()
    if "/" in s:
        parts = s.split("/")
        if len(parts) != 2:
            return None
        try:
            num, den = int(parts[0]), int(parts[1])
        except ValueError:
            return None
        return num / den if (num > 0 and den > 0) else None
    try:
        v = float(s)
    except ValueError:
        return None
    return v if v > 0 else None


def is_vfr_rates(
    r_fps: str | None,
    avg_fps: str | None,
    tol: float = VFR_TOL,
    *,
    field_order: str | None = None,
) -> bool:
    """比较 r_frame_rate 与 avg_frame_rate 判断片源是否为可变帧率（VFR）。纯函数。

    广电/DVD 1080i 隔行源常报场率 r_frame_rate=60000/1001 与帧率 avg_frame_rate=30000/1001
    （r ≈ 2 × avg），此类标准隔行场率标定不误判为 VFR。
    """
    r = _parse_fps_ratio(r_fps)
    avg = _parse_fps_ratio(avg_fps)
    if r is None or avg is None:
        return False
    if str(field_order or "").strip().lower() in INTERLACED_ORDERS:
        if abs(r - 2.0 * avg) / (2.0 * avg) <= tol:
            return False
    return abs(avg - r) / r > tol


def _cfr_target_fps(r_fps: str | None, avg_fps: str | None) -> str:
    """为转 CFR 指引命令选择合理目标帧率（避免手机/录屏时间基 r_frame_rate=1000/1 污染 -r）。"""
    r = _parse_fps_ratio(r_fps)
    if r is not None and 1.0 <= r <= 120.0:
        return str(r_fps).strip()
    avg = _parse_fps_ratio(avg_fps)
    if avg is not None and 1.0 <= avg <= 120.0:
        best_label, best_val = min(_STANDARD_CFR, key=lambda kv: abs(kv[1] - avg))
        if abs(best_val - avg) / best_val <= 0.05:
            return best_label
        return f"{avg:.3f}".rstrip("0").rstrip(".")
    return "24000/1001"


def check_cfr(
    video: Path,
    r_fps: str | None,
    avg_fps: str | None = None,
    *,
    is_vfr: bool | None = None,
    field_order: str | None = None,
) -> None:
    """VFR 守卫：检测到可变帧率片源时显式报错并给转 CFR 指引，禁止静默按帧号错位抽帧。"""
    if is_vfr is True or is_vfr_rates(r_fps, avg_fps, field_order=field_order):
        target_fps = _cfr_target_fps(r_fps, avg_fps)
        rate_note = f"（r_frame_rate={r_fps}, avg_frame_rate={avg_fps}）" if avg_fps else "（片源登记为 VFR）"
        raise SystemExit(
            f"FAIL 检测到可变帧率（VFR）片源：{video.name}{rate_note}。\n"
            f"     `shots frames` 依赖恒定帧率按帧号定位，VFR 会导致代表帧/打标帧静默整体错位。\n"
            f"     请先将片源转为恒定帧率（CFR）再重新入库与切镜：\n"
            f"     ffmpeg -i \"{video}\" -c:v libx264 -crf 18 -fps_mode cfr -r {target_fps} -c:a copy \"{video.stem}.cfr.mp4\""
        )


def _probe_vfr(video: Path) -> tuple[str | None, str | None, str | None]:
    out = subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=r_frame_rate,avg_frame_rate,field_order",
         "-of", "json", str(video)],
        capture_output=True, text=True, check=True,
    ).stdout
    streams = json.loads(out).get("streams") or []
    if not streams:
        return None, None, None
    s = streams[0]
    return s.get("r_frame_rate"), s.get("avg_frame_rate"), s.get("field_order")


_DEFAULT_PROBE_VFR = _probe_vfr
_DEFAULT_SCAN = scan


def build(video: Path, anime: str, season: int | None, episode: int,
          out_dir: Path = SHOTS_DIR, *, scan_threads: int | None = None) -> dict:
    """切分一集，落 `<番>_SxxEyy.json`（SP 特典落 `<番>_SPxx.json`，season=None）。

    **候选切点连同分数一起存。** 判定阈值改了不必重新解码——直接在存下来的
    `cuts` 上重算即可（`rebuild`）。阈值本来就是要反复试的，而重解码一集要一分钟。
    """
    from .ingest import load_sources      # 延迟 import，理由见文件顶部的注释

    src = load_sources(anime).get(_key(season, episode))
    if src is None:
        raise SystemExit(
            f"FAIL 片源登记表里没有 {anime} {_key(season, episode)}，先跑 `ingest phase0`")
    if src.get("is_vfr"):
        check_cfr(video, src.get("fps"), is_vfr=True)
    elif "is_vfr" not in src and (scan is _DEFAULT_SCAN or _probe_vfr is not _DEFAULT_PROBE_VFR):
        r_fps, avg_fps, field_order = _probe_vfr(video)
        check_cfr(video, r_fps, avg_fps, field_order=field_order)

    t0 = time.perf_counter()
    # 切分阈值与后端从 meta 拿，不在此处另调一次 threshold()/shot_detector()：
    # 两个调用点各调一次的下场就是集键覆盖只改了 meta 的记录而实际切分仍用番键
    # （2026-09-07 SP04 踩过）——meta 是唯一的取值点，同时在解码前就校验阈值合法性。
    det = shot_detector(anime, _key(season, episode))
    m = meta(anime, season, episode, src, detector=det)
    if det == "scdet":
        cuts = scan(video) if scan_threads is None else scan(video, threads=scan_threads)
    else:
        cuts = scan(video, detector=det)
    shots = cut(cuts, m["scene_threshold"], src["duration"], min_shot())
    elapsed = time.perf_counter() - t0

    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{anime}_{_key(season, episode)}.json"
    paths.atomic_write(dest, json.dumps({
        "meta": m,
        # 全部候选切点（scdet >= 3.0 / transnetv2 >= 0.1），供改阈值时免解码重算
        "cuts": [[round(t, 3), round(s, 4 if det == "transnetv2" else 3)] for t, s in cuts],
        "shots": shots,
    }, ensure_ascii=False))
    return {"path": dest, "shots": len(shots), "cuts": len(cuts), "sec": elapsed}


def build_batch(
    anime: str,
    keys: list[str] | None = None,
    *,
    out_dir: Path = SHOTS_DIR,
    workers: int = SHOTS_SCAN_WORKERS,
    force: bool = False,
) -> tuple[list[dict], int]:
    """按集限流并发批量建镜头表。返回 `(按目标集键保序的结果列表, 失败集数)`。

    - `scdet` 默认按 `SHOTS_SCAN_WORKERS` 并发，每路显式传入 `scan_threads=SHOTS_SCAN_THREADS`；
    - 任一待扫集启用 `transnetv2` 时自动将并发度收窄为 `1`（避免多份模型同时吃爆 GPU/内存），不降级；
    - 每集产物 JSON 经 `paths.atomic_write` 原子落盘，单集失败不中断其余集。
    """
    # 入口最先校验 --workers，避免先吐若干 SKIP/FAIL 行后再报错
    capped_base = resolve_batch_workers(workers, ())
    from .ingest import load_sources  # 延迟 import，理由见文件顶部注释

    sources = load_sources(anime)
    if keys is None:
        target_keys = sorted(sources.keys(), key=key_sort)
        if not target_keys:
            raise SystemExit(f"FAIL 片源登记表里《{anime}》没有任何集")
    else:
        target_keys = list(dict.fromkeys(keys))
        missing = [k for k in target_keys if k not in sources]
        if missing:
            raise SystemExit(
                f"FAIL 片源登记表里没有 {anime} {', '.join(missing)}，先跑 `ingest phase0`"
            )

    parsed_items: list[tuple[int, str, int | None, int]] = []
    for idx, k in enumerate(target_keys):
        parsed = parse_key(k)
        if parsed is None:
            raise SystemExit(f"FAIL 非法集键：{k!r}（应为 SxxEyy 或 SPxx）")
        parsed_items.append((idx, k, parsed[0], parsed[1]))

    results: list[dict | None] = [None] * len(parsed_items)
    pending: list[tuple[int, str, int | None, int, Path, str]] = []
    for idx, k, season, ep in parsed_items:
        dest = out_dir / f"{anime}_{k}.json"
        if not force and dest.exists():
            results[idx] = {"key": k, "status": "SKIP", "path": dest}
            print(f"SKIP  {k:<12} 已存在，--force 可重建", flush=True)
            continue
        det = shot_detector(anime, k)
        try:
            src_path = _resolve_source(sources[k]["path"])
        except SystemExit as e:
            msg = str(e).strip()
            results[idx] = {"key": k, "status": "FAIL", "error": msg}
            print(f"FAIL  {k:<12} {msg}", flush=True)
            continue
        pending.append((idx, k, season, ep, src_path, det))

    pending_detectors = [item[5] for item in pending]
    eff_workers = resolve_batch_workers(workers, pending_detectors)
    scan_threads = resolve_scan_threads(eff_workers, len(pending))
    if workers > 1 and eff_workers == 1 and any(d == "transnetv2" for d in pending_detectors):
        print("INFO  transnetv2 神经切镜自动收窄并发为 1（不降级）", flush=True)
    elif workers > capped_base:
        print(
            f"INFO  --workers {workers} 超出安全上限 {SHOTS_MAX_WORKERS}，已夹紧为 {eff_workers}",
            flush=True,
        )

    cancel_event = threading.Event()

    def _run_one(item: tuple[int, str, int | None, int, Path, str]) -> tuple[int, dict]:
        idx, k, season, ep, src_path, _det = item
        if cancel_event.is_set():
            return idx, {"key": k, "status": "CANCELLED"}
        try:
            if scan_threads is None:
                out = build(src_path, anime, season, ep, out_dir=out_dir)
            else:
                out = build(src_path, anime, season, ep, out_dir=out_dir, scan_threads=scan_threads)
            return idx, {"key": k, "status": "OK", **out}
        except (SystemExit, subprocess.CalledProcessError, OSError) as e:
            return idx, {"key": k, "status": "FAIL", "error": str(e).strip() or e.__class__.__name__}

    def _report(res: dict) -> None:
        if res["status"] == "OK":
            print(
                f"OK    {res['key']:<12} {res['shots']} 个镜头"
                f"（候选切点 {res['cuts']}，{res['sec']:.1f}s）→ {res['path']}",
                flush=True,
            )
        else:
            print(f"FAIL  {res['key']:<12} {res['error']}", flush=True)

    if eff_workers == 1 or len(pending) <= 1:
        for item in pending:
            idx, res = _run_one(item)
            results[idx] = res
            _report(res)
    else:
        pool = ThreadPoolExecutor(max_workers=min(eff_workers, len(pending)))
        try:
            futs = [pool.submit(_run_one, item) for item in pending]
            for fut in as_completed(futs):
                idx, res = fut.result()
                results[idx] = res
                _report(res)
        except BaseException:
            cancel_event.set()
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        else:
            pool.shutdown(wait=True)

    ordered = [r for r in results if r is not None]
    bad = sum(1 for r in ordered if r["status"] == "FAIL")
    ok_n = sum(1 for r in ordered if r["status"] == "OK")
    skip_n = sum(1 for r in ordered if r["status"] == "SKIP")
    print("-" * 60, flush=True)
    print(f"{ok_n} 集建表，{skip_n} 集跳过，{bad} 集失败", flush=True)
    return ordered, bad


def _discover_shot_keys(anime: str, out_dir: Path = SHOTS_DIR) -> list[str]:
    """扫描 `out_dir` 中某番已建好的全部规范集键（纯目录扫描，按 `key_sort` 升序）。"""
    prefix = f"{anime}_"
    keys: list[str] = []
    if out_dir.is_dir():
        for p in out_dir.glob(f"{prefix}*.json"):
            k = p.stem[len(prefix):]
            if parse_key(k) is not None:
                keys.append(k)
    return sorted(set(keys), key=key_sort)


def _run_frame_batch(
    anime: str,
    keys: list[str] | None,
    *,
    fn,
    label: str,
    out_dir: Path = SHOTS_DIR,
    dest_dir: Path = FRAMES_DIR,
    workers: int = SHOTS_SCAN_WORKERS,
    check_config: bool = True,
) -> tuple[list[dict], int]:
    capped_workers = resolve_batch_workers(workers, ())
    if workers > capped_workers:
        print(
            f"INFO  --workers {workers} 超出安全上限 {SHOTS_MAX_WORKERS}，已夹紧为 {capped_workers}",
            flush=True,
        )
    # 主线程预热配置缓存，避免并发工作线程首次初始化 paths._CONF
    paths.conf("visual")
    if keys is None:
        target_keys = _discover_shot_keys(anime, out_dir)
        if not target_keys:
            raise SystemExit(f"FAIL {out_dir} 里没有《{anime}》的镜头表，先跑 `shots build`")
    else:
        target_keys = list(dict.fromkeys(keys))

    cancel_event = threading.Event()

    def _one(idx: int, k: str) -> tuple[int, dict]:
        if cancel_event.is_set():
            return idx, {"key": k, "status": "CANCELLED"}
        try:
            out = fn(anime, k, out_dir=out_dir, dest_dir=dest_dir, check_config=check_config)
            return idx, {"key": k, "status": "OK", "path": out}
        except (SystemExit, subprocess.CalledProcessError, OSError) as e:
            return idx, {"key": k, "status": "FAIL", "error": str(e).strip() or e.__class__.__name__}

    def _report(res: dict) -> None:
        if res["status"] == "OK":
            print(f"OK    {res['key']:<12} {label} → {res['path']}", flush=True)
        else:
            print(f"FAIL  {res['key']:<12} {res['error']}", flush=True)

    results: list[dict | None] = [None] * len(target_keys)
    eff_workers = 1 if len(target_keys) <= 1 else min(capped_workers, len(target_keys))
    if eff_workers == 1:
        for idx, k in enumerate(target_keys):
            _, res = _one(idx, k)
            results[idx] = res
            _report(res)
    else:
        pool = ThreadPoolExecutor(max_workers=eff_workers)
        try:
            futs = [pool.submit(_one, idx, k) for idx, k in enumerate(target_keys)]
            for fut in as_completed(futs):
                idx, res = fut.result()
                results[idx] = res
                _report(res)
        except BaseException:
            cancel_event.set()
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        else:
            pool.shutdown(wait=True)

    ordered = [r for r in results if r is not None]
    bad = sum(1 for r in ordered if r["status"] == "FAIL")
    ok_n = sum(1 for r in ordered if r["status"] == "OK")
    print("-" * 60, flush=True)
    print(f"{ok_n} 集{label}完成，{bad} 集失败", flush=True)
    return ordered, bad


def frames_batch(
    anime: str,
    keys: list[str] | None = None,
    *,
    out_dir: Path = SHOTS_DIR,
    dest_dir: Path = FRAMES_DIR,
    workers: int = SHOTS_SCAN_WORKERS,
    check_config: bool = True,
) -> tuple[list[dict], int]:
    """按集限流并发批量抽取代表帧。"""
    return _run_frame_batch(
        anime, keys, fn=frames, label="代表帧",
        out_dir=out_dir, dest_dir=dest_dir, workers=workers, check_config=check_config,
    )


def caption_frames_batch(
    anime: str,
    keys: list[str] | None = None,
    *,
    out_dir: Path = SHOTS_DIR,
    dest_dir: Path = FRAMES_DIR,
    workers: int = SHOTS_SCAN_WORKERS,
    check_config: bool = True,
) -> tuple[list[dict], int]:
    """按集限流并发批量抽取 VLM caption 帧。"""
    return _run_frame_batch(
        anime, keys, fn=caption_frames, label="caption 帧",
        out_dir=out_dir, dest_dir=dest_dir, workers=workers, check_config=check_config,
    )


def _validate_detector_threshold(anime: str, det: str, thr: float) -> None:
    """按切镜后端对称校验阈值量纲与扫描下限（`meta` 与 `rebuild` 唯一真源）。"""
    if det == "transnetv2":
        if not (TRANSNET_SCAN_THRESHOLD <= thr <= 1.0):
            raise SystemExit(
                f"FAIL 《{anime}》使用 transnetv2 切镜，阈值必须是 [{TRANSNET_SCAN_THRESHOLD}, 1.0] 概率值，"
                f"收到 {thr}（低于扫描下限 {TRANSNET_SCAN_THRESHOLD} 会破坏免解码 rebuild 超集不变式，或疑似误填 scdet 阈值）"
            )
    elif det == "scdet":
        if thr < SCAN_THRESHOLD:
            raise SystemExit(
                f"FAIL 《{anime}》使用 scdet 切镜，阈值必须 >= 扫描下限 {SCAN_THRESHOLD}，"
                f"收到 {thr}（疑似从 transnetv2 切回 scdet 后遗留了概率阈值，会把片源切碎）"
            )


def rebuild(anime: str, key: str, out_dir: Path = SHOTS_DIR,
            also_cut: list[float] | None = None) -> dict:
    """阈值改了之后，在已存的候选切点上重算镜头表，不重新解码。

    **手动补刀**（2026-09-07，ADR-0012）：scdet 对「黑底缓淡出」原理性失明
    （横滨终场消散实测：消散区分数全部低于扫描下限 3.0，调阈值无救），
    这种人眼看准的切点用 `also_cut` 注入为强制边界（以无穷大分数混进候选，
    照常过 min_shot 归并）。切点写进 meta.manual_cuts 留痕，后续 rebuild
    自动重放；要撤销就删表重跑 build。手动切点只能来自看过的画面，不许脑补。
    """
    dest = out_dir / f"{anime}_{key}.json"
    if not dest.exists():
        raise SystemExit(f"FAIL 没有 {dest}，先跑 `shots build`")
    d = json.loads(dest.read_text(encoding="utf-8"))
    want_det = shot_detector(anime, key)
    file_det = _detector_from_meta(d["meta"].get("detector"))
    if file_det != want_det:
        raise SystemExit(
            f"FAIL {dest.name} 是 {d['meta'].get('detector', 'ffmpeg-scdet')} 扫描的，"
            f"当前配置 visual.shot_detector={want_det}（{_meta_detector_id(want_det)}）。\n"
            f"     不同切镜后端的候选分数量纲不可比，无法免解码 rebuild，请重跑 `python -m pipeline.shots build`"
        )
    thr = threshold(anime, key)
    _validate_detector_threshold(anime, want_det, thr)
    manual = sorted(set(d["meta"].get("manual_cuts", [])) | set(also_cut or ()))
    for t in manual:
        if not 0.0 < t < d["meta"]["duration"]:
            raise SystemExit(f"FAIL 手动切点 {t}s 超出 {key} 片长 "
                             f"{d['meta']['duration']:.1f}s——看表核对时刻")
    cuts = [(t, s) for t, s in d["cuts"]] + [(t, float("inf")) for t in manual]
    d["shots"] = cut(cuts, thr, d["meta"]["duration"], min_shot())
    d["meta"]["scene_threshold"] = thr
    d["meta"]["min_shot"] = min_shot()
    if manual:
        d["meta"]["manual_cuts"] = manual
    paths.atomic_write(dest, json.dumps(d, ensure_ascii=False))
    return {"path": dest, "shots": len(d["shots"])}


def _mmss(text: str) -> list[float]:
    """`12:55,13:10.5` → 秒列表。时刻格式与锚点语法同源（分钟多位、秒可小数）。"""
    out = []
    for part in text.split(","):
        p = part.strip()
        m = re.fullmatch(r"(\d{1,3}):(\d{2}(?:\.\d+)?)", p)
        if not m:
            raise SystemExit(f"FAIL 切点「{p}」不是 MM:SS 格式（如 12:55 或 13:10.5）")
        out.append(int(m.group(1)) * 60 + float(m.group(2)))
    return out


def _store_source(raw: str) -> str:
    """meta.source 的现行落盘形态：相对 data 根（D24③，2026-09-28 拍板）。

    存量有三种形态：相对仓库根（`data/library/...`，216 个）、绝对路径（15 个，
    换盘/改名即失效——夏隧那条就指向改名前的旧仓库）。新写一律相对 data 根；
    绝对路径在 data 根之外的（理论上不存在）保持绝对。
    """
    p = Path(raw)
    if p.is_absolute():
        try:
            return str(p.relative_to(paths.DATA.resolve()))
        except ValueError:
            real = _resolve_source(raw)
            try:
                return str(real.relative_to(paths.DATA.resolve()))
            except ValueError:
                return str(real)
    if p.parts and p.parts[0] == "data":
        return str(Path(*p.parts[1:]))
    return raw


def _resolve_source(raw: str) -> Path:
    """把 meta.source 的任一落盘形态解析回真实路径；失效给可操作报错（D24③）。

    绝对路径失效时按 data 根重定位：取 `library/` 起的尾部拼到当前 data 根
    （换盘/换挂载点/仓库改名的正解都在这一歨）。
    """
    p = Path(raw)
    cands: list[Path] = []
    if p.is_absolute():
        cands.append(p)
        if "library" in p.parts:
            cands.append(paths.DATA.joinpath(*p.parts[p.parts.index("library"):]))
    else:
        cands += [paths.DATA / raw, paths.ROOT / raw]
    for c in cands:
        if c.exists():
            return c
    raise SystemExit(
        f"FAIL 镜头表记录的片源找不到：{raw}\n"
        f"     已按当前 data 根（{paths.DATA}）重定位仍不存在。\n"
        f"     若片源挪了位置：改 data/library/sources.json 里该集的 path 后重跑 shots build")


def meta(anime: str, season: int | None, episode: int, src: dict,
         *, detector: str | None = None) -> dict:
    """镜头表的自描述元信息。

    视觉索引加载时拿它对账：**切分参数或切镜后端变了，索引里的镜头编号就不再指向同一段时间**，
    而这种错不会崩——余弦照样算得出来，分数照样正常，切出来的画面对不上。
    """
    key = _key(season, episode)
    det = detector if detector is not None else shot_detector(anime, key)
    thr = threshold(anime, key)
    _validate_detector_threshold(anime, det, thr)
    return {
        "kind": "shots",
        "anime": anime, "season": season, "episode": episode,
        "detector": _meta_detector_id(det),
        "scan_threshold": TRANSNET_SCAN_THRESHOLD if det == "transnetv2" else SCAN_THRESHOLD,
        "scene_threshold": thr,
        "min_shot": min_shot(),
        "duration": src["duration"],
        "fps": src["fps"],
        "is_vfr": bool(src.get("is_vfr", False)),
        "source": _store_source(src["path"]),
    }


def load(anime: str, key: str, out_dir: Path = SHOTS_DIR, check_config: bool = True) -> dict:
    """读一集的镜头表，并校验切镜后端与切分参数与当前配置一致。"""
    dest = out_dir / f"{anime}_{key}.json"
    if not dest.exists():
        raise SystemExit(
            f"FAIL 没有 {anime} {key} 的镜头表，先跑：\n"
            f"     python -m pipeline.shots build <该集视频> --anime {anime} ...")
    d = json.loads(dest.read_text(encoding="utf-8"))
    m = d["meta"]
    if check_config:
        want_det = shot_detector(anime, key)
        file_det = _detector_from_meta(m.get("detector"))
        if file_det != want_det:
            raise SystemExit(
                f"FAIL {dest.name} 的切镜后端与当前配置不一致："
                f"文件 detector={m.get('detector', 'ffmpeg-scdet')}，"
                f"配置 visual.shot_detector={want_det}（{_meta_detector_id(want_det)}）。\n"
                f"     不同切镜后端的候选分数不可比，须重跑 `python -m pipeline.shots build`"
            )
        if abs(m["scene_threshold"] - threshold(anime, key)) > 1e-9 or abs(m["min_shot"] - min_shot()) > 1e-9:
            raise SystemExit(
                f"FAIL {dest.name} 的切分参数与当前配置不一致："
                f"文件 threshold={m['scene_threshold']} min_shot={m['min_shot']}，"
                f"配置 threshold={threshold(anime, key)} min_shot={min_shot()}\n"
                f"     python -m pipeline.shots rebuild --anime {anime} --episode {key}")
    return d


def at(shots: list[dict], t: float, eps: float = 0.0) -> dict | None:
    """时刻 t 落在哪个镜头里。镜头按时间升序且首尾相接，二分即可。

    若给定 eps > 0，当 t 贴近下一个镜头的切点边界时（距下个镜头起点 <= eps，
    典型如 MM:SS.xx 两位小数截断舍入导致比真实切点小千分之几秒），向前吸附到目标镜头，
    杜绝「抄了当前镜头起始码却判给上一镜」的离散量化错位。
    """
    if not shots:
        return None
    if eps > 0 and 0 <= t < shots[0]["start"] and (shots[0]["start"] - t) <= eps:
        return shots[0]

    lo, hi = 0, len(shots) - 1
    found_idx = -1
    while lo <= hi:
        mid = (lo + hi) // 2
        s = shots[mid]
        if t < s["start"]:
            hi = mid - 1
        elif t >= s["end"]:
            lo = mid + 1
        else:
            found_idx = mid
            break

    if found_idx == -1:
        return None

    if eps > 0 and found_idx + 1 < len(shots):
        next_s = shots[found_idx + 1]
        if (next_s["start"] - t) <= eps:
            return next_s

    return shots[found_idx]


def between(shots: list[dict], start: float, end: float) -> list[dict]:
    """与区间 [start, end) 相交的所有镜头。台词单元跨镜头是常态，所以返回列表。"""
    return [s for s in shots if s["start"] < end and start < s["end"]]


def _frame_no(t: float, fps: str) -> int:
    num, den = (int(x) for x in fps.split("/"))
    return int(round(t * num / den))


def frames(anime: str, key: str, out_dir: Path = SHOTS_DIR,
           dest_dir: Path = FRAMES_DIR, check_config: bool = True) -> Path:
    """一趟解码抽出全部代表帧。

    **不要逐个 `-ss` 抽。** 一集五百个镜头就是五百次 ffmpeg 调用，41 集两万次，
    光进程开销就是几小时；而 `select` 一次解码全部抽完，成本与场景检测同量级。

    帧号用 `round(t × fps)` 精确算，不用时间窗匹配：源片是 CFR（实测全部 24000/1001），
    帧号是精确的，而 `lt(abs(t-r),eps)` 这种窗口在 0.0417 秒的帧距上不是漏就是重。

    **抽完核对张数。** 输出文件按选中顺序命名，与镜头顺序一一对应；
    少抽一张，后面每一张都会错位一个镜头，而这种错位不会报错——
    它表现为「角色过滤偶尔选错镜头」，查起来极难。
    """
    d = load(anime, key, out_dir, check_config=check_config)
    shots, m = d["shots"], d["meta"]
    out = dest_dir / f"{anime}_{key}"
    # 上一次跑剩下的帧先清掉（D59：原先报错让人去终端 rm）。只清本集目录里的 *.jpg——
    # 都是从片源重抽得出的派生物；清完再对不上张数，只剩「非恒定帧率」一种成因，照旧报错。
    for stale in out.glob("*.jpg") if out.is_dir() else ():
        stale.unlink()

    src_path = _resolve_source(m["source"])
    if m.get("is_vfr"):
        check_cfr(src_path, m.get("fps"), is_vfr=True)
    elif _extract is _DEFAULT_EXTRACT or _probe_vfr is not _DEFAULT_PROBE_VFR:
        r_fps, avg_fps, field_order = _probe_vfr(src_path)
        check_cfr(src_path, r_fps, avg_fps, field_order=field_order)

    _extract(src_path, [_frame_no(s["rep"], m["fps"]) for s in shots],
             out, "%05d.jpg")

    # 这里用 glob 而不是按预期文件名数，是**故意的**：上一次跑剩下的多余帧同样要报错。
    # 张数对不上的两种成因（这次少抽了 / 上次剩下的没清）后果一样，都是整体错位。
    got = sorted(out.glob("*.jpg"))
    if len(got) != len(shots):
        raise SystemExit(
            f"FAIL {key} 应抽 {len(shots)} 张代表帧，实得 {len(got)} 张。"
            f"张数对不上就会整体错位一个镜头且不报错，不许继续。\n"
            f"     旧帧已在抽帧前清掉，仍对不上说明该集不是恒定帧率，要改用逐帧号定位")
    return out


def frame_path(anime: str, key: str, i: int, dest_dir: Path = FRAMES_DIR) -> Path:
    """第 i 个镜头的代表帧。编号从 1 开始（ffmpeg 的 `%05d` 从 1 开始）。"""
    return dest_dir / f"{anime}_{key}" / f"{i + 1:05d}.jpg"


# **caption 专用帧。它和上面那条 448px 单帧的路并列，不合并。**
#
# 上游是 `vindex captions`（ADR-0015）：VLM 要回答的比「画面里有谁」多一层——
# 时间/空间、人物动作、光影色调、情绪氛围——长镜头里这四样会变，而 50% 单帧
# 只能拍到其中一瞬，于是排片拿到的描述与镜头实际内容对不上。
#
# 8.0 秒的依据是**库里实测的分布**，不是拍的数：2026-09-11 量了 `data/library/shots/`
# 下全部 S01 级镜头表共 36,895 个镜头，中位 2.84s、P90 7.76s、P95 10.09s。
# 8s 略高于 P90。设计文档原估「8s 是 P95 量级」，实测 P95 是 10.1s——
# 取 8s 落在 P90 是更保守的一侧（多帧更多），代价只是视觉 token 与机器时间，
# 不影响正确性；漏掉长镜头的中段才是会露馅的那类错。
CAPTION_LONG_SHOT = 8.0
CAPTION_POINTS = (0.25, 0.5, 0.75)
# M3 实拍超长镜头自适应采样（电影长镜头/纪录片访谈常达 30–120s）：
# >20s 每 10s 采 1 帧，上限 8 帧（兼顾场景位移与云端 Qwen3-VL 视觉 token 预算上限）。
# 规格同步写入 captions.json meta（vindex.caption_input_spec），新旧规格加载硬校验绝不混用。
CAPTION_ULTRA_LONG_SHOT = 20.0
CAPTION_ADAPTIVE_STEP_S = 10.0
CAPTION_MAX_FRAMES = 8

# caption 帧宽。448 是 WD-Tagger 的训练输入边长（tagger 那条路不能动，动了等于
# 给模型喂没见过的分布）；VLM 打标吃分辨率——896 宽（16:9 时约 896×504）在
# Qwen3-VL 的像素预算之内，长镜头多帧也撑得住。把它写进 captions.json 的 meta，
# 改了等于换了输入规格，加载时对不上就硬失败。
CAPTION_FRAME_W = 896


# VLM 打标口径常量与解析（shots 与 vindex 唯一真源：两端绝不各自写一份解析逻辑导致帧数与读帧分叉）
CAPTION_PROMPT_VERSION_V1 = "v1"
CAPTION_PROMPT_VERSION = "v2"
VALID_PROMPT_VERSIONS = (CAPTION_PROMPT_VERSION_V1, CAPTION_PROMPT_VERSION)

CAPTION_PROFILE_ANIME = "anime"
CAPTION_PROFILE_LIVE = "live_action"
VALID_PROMPT_PROFILES = (CAPTION_PROFILE_ANIME, CAPTION_PROFILE_LIVE)


def resolve_caption_policy(anime: str | None = None) -> tuple[str, str]:
    """解析素材池的 VLM 打标口径 `(prompt_version, prompt_profile)`（纯配置读取，shots / vindex 共用）。

    规则：
    1. `visual.caption_prompt_version.<池>` 与 `visual.caption_prompt_profile.<池>` 均做 `.strip()` 与合法枚举校验；
    2. 显式配了 `prompt_version` 时遵循显式值（禁止 `v1 + live_action` 矛盾组合）；
    3. 未显式配 `prompt_version` 时：`live_action` 自动走 `v2`，默认/存量 `anime` 池保持 `v1` 不判死存量库。
    """
    raw_ver = None
    raw_prof = None
    if anime:
        vtab = paths.conf("visual.caption_prompt_version")
        if isinstance(vtab, dict) and vtab.get(anime) is not None:
            raw_ver = str(vtab[anime]).strip()
        ptab = paths.conf("visual.caption_prompt_profile")
        if isinstance(ptab, dict) and ptab.get(anime) is not None:
            raw_prof = str(ptab[anime]).strip()
    prof = CAPTION_PROFILE_ANIME if raw_prof is None else raw_prof
    if prof not in VALID_PROMPT_PROFILES:
        raise SystemExit(
            f"FAIL visual.caption_prompt_profile[{anime!r}] = {prof!r} 不认识，"
            f"可选：{'、'.join(VALID_PROMPT_PROFILES)}"
        )
    if raw_ver is not None:
        ver = raw_ver
    elif prof == CAPTION_PROFILE_LIVE:
        ver = CAPTION_PROMPT_VERSION
    else:
        ver = CAPTION_PROMPT_VERSION_V1
    if ver not in VALID_PROMPT_VERSIONS:
        raise SystemExit(
            f"FAIL visual.caption_prompt_version[{anime!r}] = {ver!r} 不认识，"
            f"可选：{'、'.join(VALID_PROMPT_VERSIONS)}"
        )
    if ver == CAPTION_PROMPT_VERSION_V1 and prof != CAPTION_PROFILE_ANIME:
        raise SystemExit(
            f"FAIL 《{anime}》同时配置了 prompt_version=v1 与 prompt_profile={prof}："
            f"live_action 模板仅在 v2 可用"
        )
    return ver, prof


def _caption_adaptive(anime: str) -> bool:
    """判断该素材池是否启用超长镜头自适应采样（与 `vindex.caption_prompt_version` 严格同源）。"""
    return resolve_caption_policy(anime)[0] != CAPTION_PROMPT_VERSION_V1


def caption_points(start: float, end: float, *, adaptive: bool = True) -> list[float]:
    """一个镜头的 caption 采样时刻（纯函数）。

    - `<= 8s`：50% 单帧（与镜头表 `rep` 同表达式）；
    - `8s < d <= 20s`：25% / 50% / 75% 三帧（中帧与 `rep` 相同）；
    - `> 20s`（`adaptive=True`）：自适应等距内点采样，每 `10s` 采 1 帧（至少 4 帧），上限 `8` 帧；
      奇数帧时中帧与 `rep` 相同，避开切点首尾过渡帧。
    """
    mid = round((start + end) / 2, 3)
    d = end - start
    if adaptive and d > CAPTION_ULTRA_LONG_SHOT:
        n = min(CAPTION_MAX_FRAMES, max(len(CAPTION_POINTS) + 1, math.ceil(d / CAPTION_ADAPTIVE_STEP_S)))
        pts = [round(start + d * k / (n + 1), 3) for k in range(1, n + 1)]
        if n % 2 == 1:
            pts[n // 2] = mid
        return pts
    if d > CAPTION_LONG_SHOT:
        return [round(start + d * 0.25, 3), mid, round(start + d * 0.75, 3)]
    return [mid]


def caption_plan(shots: list[dict], *, adaptive: bool = True) -> list[tuple[int, int, float]]:
    """采样计划：`[(镜头号, 位点序号, 时刻)]`，按镜头与位点排序。

    **纯函数，本地抽帧与云端打标从同一处取。** 两边各算一份的后果是帧与镜头
    静默错配——描述看着通顺，只是写的不是那个镜头，而没有任何一处会报错。
    """
    return [(s["i"], k, t)
            for s in shots
            for k, t in enumerate(caption_points(s["start"], s["end"], adaptive=adaptive))]


def caption_frame_dir(anime: str, key: str, dest_dir: Path = FRAMES_DIR) -> Path:
    """caption 帧目录。**与 `frames/` 分开**，理由见下面 `caption_frames`。"""
    return dest_dir / f"{anime}_{key}_cap"


def caption_frame_path(anime: str, key: str, i: int, k: int,
                       dest_dir: Path = FRAMES_DIR) -> Path:
    """第 i 个镜头的第 k 个采样帧。**文件名自带镜头号**，见 `caption_frames`。"""
    return caption_frame_dir(anime, key, dest_dir) / f"{i + 1:05d}_{k}.jpg"


def caption_frames(anime: str, key: str, out_dir: Path = SHOTS_DIR,
                   dest_dir: Path = FRAMES_DIR, check: bool = True,
                   check_config: bool | None = None) -> Path:
    """抽 VLM 打标用的帧：长镜头三帧（25/50/75%），其余单帧（ADR-0015）。

    **不动 `frames/` 的既有产物。** 那条路（每镜头一张 448px）服务 tagger/CLIP/画廊，
    张数与镜头数严格相等是个被检查的不变量（`frames()` 与 `gallery()` 都靠它抓错位）；
    多帧塞进同一个目录会当场把这套对账机制撞坏。

    这里换个更硬的做法：**文件名带镜头号与位点序号**（`00012_1.jpg`），
    所以错位从「静默发生」变成「文件对不上镜头表」。抽帧仍是一趟解码
    （`select` 命中全部位点），先按 ffmpeg 的顺序落临时名，再按计划改名。
    """
    chk = check if check_config is None else check_config
    d = load(anime, key, out_dir, check_config=chk)
    plan = caption_plan(d["shots"], adaptive=_caption_adaptive(anime))
    out = caption_frame_dir(anime, key, dest_dir)
    # 清理上次中断留下的 tmp-*.jpg（与 frames() D59 同源，避免半截残留污染下次张数对账）
    for tmp_file in out.glob("tmp-*.jpg") if out.is_dir() else ():
        tmp_file.unlink()

    src_path = _resolve_source(d["meta"]["source"])
    if d["meta"].get("is_vfr"):
        check_cfr(src_path, d["meta"].get("fps"), is_vfr=True)
    elif _extract is _DEFAULT_EXTRACT or _probe_vfr is not _DEFAULT_PROBE_VFR:
        r_fps, avg_fps, field_order = _probe_vfr(src_path)
        check_cfr(src_path, r_fps, avg_fps, field_order=field_order)

    nos = [_frame_no(t, d["meta"]["fps"]) for _, _, t in plan]
    _extract(src_path, nos, out, "tmp-%05d.jpg",
             width=CAPTION_FRAME_W)

    got = sorted(out.glob("tmp-*.jpg"))
    if len(got) != len(plan):
        raise SystemExit(
            f"FAIL {key} 应抽 {len(plan)} 张 caption 帧，实得 {len(got)} 张。"
            f"位点帧号撞车或解码丢帧都会让帧与镜头错位且不报错，不许继续。\n"
            f"     删掉 {out} 重跑；仍不对说明该集不是恒定帧率")
    for p, (i, k, _t) in zip(got, plan):
        os.replace(p, caption_frame_path(anime, key, i, k, dest_dir))

    # 改名之后按预期文件名核对，不按张数：上一次跑剩下的多余帧必须报错，
    # 不能让它们混进「这次抽的」里（与 `frames()` 同一条纪律）。
    want = {caption_frame_path(anime, key, i, k, dest_dir) for i, k, _ in plan}
    have = set(out.glob("*.jpg"))
    if have != want:
        raise SystemExit(
            f"FAIL {key} caption 帧对不上计划：缺 {len(want - have)} 张、多 {len(have - want)} 张。\n"
            f"     删掉 {out} 重跑（残留的旧帧不会被自动清）")
    return out


def _fmt_t(t: float) -> str:
    """时刻 → `MM:SS.ss`（分钟三位上限，锚点语法本就允许小数秒与三位分钟）。"""
    return f"{int(t // 60):02d}:{t % 60:05.2f}"


def gallery(anime: str, key: str, out_dir: Path = SHOTS_DIR,
            dest_dir: Path = FRAMES_DIR, check: bool = True,
            check_config: bool | None = None) -> Path:
    """给一部素材出镜头画廊：零依赖单文件 HTML，看图选镜头、一键复制锚点行。

    **图片相对路径引用，不内嵌 base64**：几百张帧内嵌会把单文件撑到几十 MB，
    浏览器解析 DOM 都卡；相对引用 + `loading=\"lazy\"` 滚到哪加载到哪，双击即开，
    不用起 HTTP 服务。复制文本的时间码取镜头 start 精确到小数秒——吸附正中
    本镜头，且消除「取整落到前一镜头尾帧」的边界歧义。
    """
    chk = check if check_config is None else check_config
    d = load(anime, key, out_dir, check_config=chk)
    shots, m = d["shots"], d["meta"]
    fr = dest_dir / f"{anime}_{key}"
    got = len(list(fr.glob("*.jpg"))) if fr.is_dir() else 0
    if got != len(shots):
        raise SystemExit(
            f"FAIL {fr} 有 {got} 张代表帧，镜头表有 {len(shots)} 个镜头——\n"
            f"     先跑 `python -m pipeline.shots frames {anime} {key}`，"
            f"画廊不产出裂图")

    cards = []
    # 画廊落在 out_dir，帧在 dest_dir——相对路径算出来，不许假设 frames/ 是子目录
    rel = os.path.relpath(fr, out_dir).replace(os.sep, "/")
    safe_rel = html.escape(urllib.parse.quote(rel, safe="/"), quote=True)
    for s in shots:
        n = s["i"] + 1
        anchor = f"锚点: {anime} {key} {_fmt_t(s['start'])}"
        cards.append(
            f'<div class="card"><img loading="lazy" decoding="async" src="{safe_rel}/{n:05d}.jpg" alt="#{n}">'
            f'<div class="meta"><b>#{n}</b> {_fmt_t(s["start"])} – {_fmt_t(s["end"])}'
            f'（{s["end"] - s["start"]:.1f}s）</div>'
            f'<button type="button" data-label="复制锚点" onclick="cp(this, {html.escape(json.dumps(anchor, ensure_ascii=False))})">'
            f'复制锚点</button></div>')
    safe_title = html.escape(f"{anime} {key}")
    safe_summary = (f"{safe_title} · {len(shots)} 个镜头 · 阈值 {m['scene_threshold']:g} · "
                    f"{html.escape(Path(m['source']).name)}")
    page_html = _GALLERY_TPL.replace("__TITLE__", safe_title).replace(
        "__SUMMARY__", safe_summary).replace("__CARDS__", "\n".join(cards))
    dest = out_dir / f"{anime}_{key}_gallery.html"
    paths.atomic_write(dest, page_html)
    return dest


def patch_gallery(episode: Path, key: str) -> Path:
    """本期补丁池（`04-patch/`）里某个 SPxx 的画廊（D59，取代 runbook 里的 `python -c` 片段）。

    补丁池的镜头表用主番阈值切、池名不在 config 里，所以不对账配置（check_config=False）；
    代表帧单独抽进 `04-patch/rep-frames/`——`04-patch/frames/` 是 VLM 打标帧（长镜头三帧），
    张数与镜头数不等，画廊拿它会被「张数 = 镜头数」的不变量拒掉。
    """
    patch = Path(episode) / "04-patch"
    pool_file = patch / "pool.json"
    if not pool_file.exists():
        raise SystemExit(f"FAIL {episode} 还没有补丁池（缺 04-patch/pool.json），先跑 ingest_patch")
    pool = json.loads(pool_file.read_text(encoding="utf-8")).get("pool")
    if not pool:
        raise SystemExit(f"FAIL {pool_file} 缺 pool 字段，重建补丁池：ingest_patch --reset")
    shots_dir, rep_dir = patch / "shots", patch / "rep-frames"
    frames(pool, key, out_dir=shots_dir, dest_dir=rep_dir, check_config=False)
    return gallery(pool, key, out_dir=shots_dir, dest_dir=rep_dir, check_config=False)


# 画廊模板。零依赖单文件：内联 CSS/JS，无框架无外部字体。
# 复制走 clipboard API，`file://` 下不可用的浏览器退化到 execCommand 兜底。
_GALLERY_TPL = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>__TITLE__ · 镜头画廊</title>
<style>
:root{--bg:#0f1115;--card:#1a1d24;--border:#262a33;--text:#e8eaed;--muted:#9aa0a6;
--btn:#262a33;--btn-h:#2f343f;--btn-t:#8ab4f8;--ok-bg:#1e3a2f;--ok-t:#81c995;
--err-bg:#3b1f22;--err-t:#f28b82;--toast-bg:rgba(34,38,47,.9);--toast-t:#e8eaed;
--shadow:0 6px 20px rgba(0,0,0,.24);
--ease:cubic-bezier(.22,1,.36,1);--dur-press:90ms;--dur-fast:140ms;--dur-base:220ms}
@media (prefers-color-scheme: light){:root{--bg:#f7f8fa;--card:#ffffff;--border:#e2e5ea;
--text:#1a1c20;--muted:#5f6672;--btn:#eef1f6;--btn-h:#e3e8f0;--btn-t:#1d4ed8;
--ok-bg:#e6f4ea;--ok-t:#137333;--err-bg:#fce8e6;--err-t:#c5221f;--toast-bg:rgba(31,35,43,.9);--toast-t:#ffffff;
--shadow:0 6px 18px rgba(15,23,42,.09)}}
body{background:var(--bg);color:var(--text);font:14px/1.5 -apple-system,"PingFang SC",sans-serif;margin:0;padding:20px 20px 56px}
header{margin:0 auto 16px;max-width:1400px;color:var(--muted)}
header b{color:var(--text);font-size:18px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:14px;max-width:1400px;margin:0 auto}
.card{background:var(--card);border:1px solid var(--border);border-radius:10px;overflow:hidden;
content-visibility:auto;contain-intrinsic-size:auto 230px;
transition:transform var(--dur-fast) var(--ease),border-color var(--dur-fast) var(--ease),box-shadow var(--dur-base) var(--ease)}
.card:hover{transform:translateY(-2px);border-color:color-mix(in srgb, var(--btn-t) 65%, var(--border));box-shadow:var(--shadow)}
.card img{width:100%;display:block;aspect-ratio:16/9;object-fit:cover;background:#000}
.meta{padding:8px 10px;color:var(--muted);font-size:12.5px;font-variant-numeric:tabular-nums}
.meta b{color:var(--text);margin-right:6px}
button{width:100%;border:0;border-top:1px solid var(--border);background:var(--btn);color:var(--btn-t);
padding:8px;cursor:pointer;font-size:12.5px;font-weight:500;
transition:background var(--dur-fast) var(--ease),color var(--dur-fast) var(--ease),transform var(--dur-press) var(--ease)}
button:hover{background:var(--btn-h)}
button:active{transform:scale(.975)}
button:focus-visible{outline:2px solid var(--btn-t);outline-offset:-2px}
button.ok{background:var(--ok-bg);color:var(--ok-t)}
button.err{background:var(--err-bg);color:var(--err-t)}
.toast{position:fixed;left:50%;bottom:20px;transform:translate(-50%,10px) scale(.97);opacity:0;pointer-events:none;
background:var(--toast-bg);color:var(--toast-t);padding:8px 14px;border-radius:999px;font-size:12.5px;
backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);
box-shadow:0 8px 24px rgba(0,0,0,.28);max-width:90vw;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
transition:opacity var(--dur-fast) var(--ease),transform var(--dur-base) var(--ease)}
.toast.show{opacity:1;transform:translate(-50%,0) scale(1)}
@media (max-width:600px){body{padding:14px 14px 56px}.grid{grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:10px}}
@media (prefers-reduced-motion: reduce){.card,button,.toast{transition:none}.card:hover,button:active{transform:none}.toast{transform:translate(-50%,0)}}
</style></head><body>
<header><b>__TITLE__</b> · 镜头画廊<br>__SUMMARY__</header>
<div class="grid">
__CARDS__
</div>
<div id="toast" class="toast" role="status" aria-live="polite"></div>
<script>
var _toastTimer;
function showToast(msg) {
  var el = document.getElementById('toast');
  if (!el) return;
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(function() { el.classList.remove('show'); }, 2000);
}
function cp(btn, text) {
  var label = btn.getAttribute('data-label') || '复制锚点';
  var reset = function(ms) {
    clearTimeout(btn._t);
    btn._t = setTimeout(function() {
      btn.textContent = label; btn.classList.remove('ok', 'err');
    }, ms);
  };
  var done = function() {
    btn.textContent = '\u2713 已复制'; btn.classList.remove('err'); btn.classList.add('ok');
    showToast('已复制：' + text);
    reset(1500);
  };
  var fail = function() {
    btn.textContent = '复制失败'; btn.classList.remove('ok'); btn.classList.add('err');
    showToast('复制失败，请手动选中复制');
    reset(2000);
  };
  var legacy = function() {
    var ta = document.createElement('textarea');
    ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    try { if (document.execCommand('copy')) done(); else fail(); } catch (e) { fail(); }
    document.body.removeChild(ta);
  };
  if (navigator.clipboard && navigator.clipboard.writeText)
    navigator.clipboard.writeText(text).then(done, legacy);
  else legacy();
}
</script></body></html>
"""


def _pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))]


def calibrate(video: Path, duration: float | None = None,
              *, detector: str = "scdet") -> list[dict]:
    """一趟解码，报各阈值下的镜头密度。**这是定阈值的动作，不是建索引的动作。**

    只给数，不给推荐值：镜头切得对不对要看画面，看不出来的量不该由代码替人拍板
    （CLAUDE.md「一个量能用来卡门槛，不代表它能用来排序」的同源纪律）。
    """
    cuts = scan(video, duration) if detector == "scdet" else scan(video, duration, detector=detector)
    total = duration if duration is not None else _probe_duration(video)
    grid = TRANSNET_CALIBRATE_GRID if detector == "transnetv2" else CALIBRATE_GRID
    rows = []
    for thr in grid:
        shots = cut(cuts, thr, total, min_shot())
        lens = [s["end"] - s["start"] for s in shots]
        rows.append({
            "threshold": thr, "shots": len(shots),
            "per_min": len(shots) / (total / 60.0),
            "p10": _pct(lens, 0.10), "median": _pct(lens, 0.50), "p90": _pct(lens, 0.90),
            "max": max(lens) if lens else 0.0,
        })
    return rows


def _probe_duration(video: Path) -> float:
    return _probe(video)[0]


def _probe(video: Path) -> tuple[float, str]:
    out = subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=r_frame_rate", "-show_entries", "format=duration",
         "-of", "json", str(video)],
        capture_output=True, text=True, check=True).stdout
    d = json.loads(out)
    return float(d["format"]["duration"]), d["streams"][0]["r_frame_rate"]


# 抽帧线程与表达式树常量（2026-12-10 实测 124min 10-bit HEVC 电影 60s 窗口）：
# 现行纯软解 + 不限线程 + 21.7KB 线性 select 吃满 712–815% CPU 卡死 16GB 桌面；
# macOS VideoToolbox 硬解 + 2 线程 + 平衡二叉树 filter_script 将 CPU 降至 51%，挂钟 1.60s ≈ 持平。
EXTRACT_THREADS_HW = 2
EXTRACT_THREADS_SW = 4
_SELECT_LEAF_MAX = 4


def _select_expr(frame_nos: list[int]) -> str:
    """将升序帧号构造成平衡二叉搜索 select 表达式（纯函数）。

    线性 `eq(n,k1)+eq(n,k2)+...` 在 1000+ 帧时每帧求值 O(K) 且命令行可达 20KB+；
    平衡二叉树 `if(lte(n,mid), left, right)` 利用 ffmpeg eval 短路将每帧比较降为 O(log K)。
    """
    uniq = sorted(set(frame_nos))
    if not uniq:
        raise ValueError("frame_nos 不能为空")

    def _build(arr: list[int]) -> str:
        if len(arr) <= _SELECT_LEAF_MAX:
            return "+".join(f"eq(n,{x})" for x in arr)
        mid = len(arr) // 2
        return f"if(lte(n,{arr[mid - 1]}),{_build(arr[:mid])},{_build(arr[mid:])})"

    return _build(uniq)


def _extract_cmd(
    video: Path,
    filter_script: Path,
    out: Path,
    pattern: str,
    *,
    hwaccel: str | None,
    threads: int,
    filter_flag: str | None = None,
) -> list[str]:
    """组装抽帧 ffmpeg 命令（纯函数）：限线程 + filter_script 避免超长命令行与全核抢占。"""
    ff_bin = ffmpeg_env.ffmpeg_cmd_name(require_libass=False)
    flag = filter_flag or ffmpeg_env.filter_script_flag(None if ff_bin == "ffmpeg" else ff_bin)
    cmd = [ff_bin, "-nostdin", "-v", "error", "-y"]
    if hwaccel:
        cmd += ["-hwaccel", hwaccel]
    cmd += [
        "-threads", str(threads),
        "-i", str(video),
        "-an", "-sn", "-dn",
        flag, str(filter_script),
        "-fps_mode", "passthrough",
        "-q:v", "3",
        str(out / pattern),
    ]
    return cmd


def _extract(video: Path, frame_nos: list[int], out: Path, pattern: str,
             width: int = FRAME_W) -> None:
    """一趟解码抽指定帧号。帧号必须升序且去重，`select` 按解码顺序命中。

    `width` 只为 caption 那条路而存在（FRAME_W 是 tagger 的输入边长，见下面那段）。
    macOS 优先走 VideoToolbox 媒体引擎硬解（低 CPU 不卡桌面），遇不支持编码时
    自动回退有限线程软解。
    """
    out.mkdir(parents=True, exist_ok=True)
    script_body = f"select='{_select_expr(frame_nos)}',scale={width}:-2\n"
    attempts = (
        [("videotoolbox", EXTRACT_THREADS_HW), (None, EXTRACT_THREADS_SW)]
        if sys.platform == "darwin"
        else [(None, EXTRACT_THREADS_SW)]
    )
    with tempfile.TemporaryDirectory(prefix="shots-extract-") as td:
        flt = Path(td) / "select.flt"
        flt.write_text(script_body, encoding="utf-8")
        last_err = ""
        for hwaccel, threads in attempts:
            cmd = _extract_cmd(video, flt, out, pattern, hwaccel=hwaccel, threads=threads)
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode == 0:
                return
            last_err = r.stderr[-800:]
    raise SystemExit(f"FAIL 抽帧失败：{video}\n{last_err}")


_DEFAULT_EXTRACT = _extract


def cut_sheet(video: Path, thr: float, n: int = 24,
              dest_dir: Path = SHOTS_DIR / "calibrate",
              *, detector: str = "scdet") -> Path:
    """切点抽检：每个切点出「前一帧 / 切点帧」两张并排。

    **表格只能证明数字稳，证明不了切得对。** 阈值 8–15 上镜头数只差 8%（实测 S01E01：
    382 / 372 / 364），光看这条平曲线会以为随便取——但它没回答两个问题：
    这些切点是不是真的切点，以及低分那批（溶解、摇镜）是不是被漏掉的真切点。
    这两个问题只有看画面能答。

    判据是明确的，不是审美：**真切点的前后两帧应当完全不同**；两帧看着几乎一样，
    说明那一刀切在镜头内部（快速运动、闪光、字幕弹出）。
    """
    duration, fps = _probe(video)
    raw_cuts = scan(video) if detector == "scdet" else scan(video, detector=detector)
    marks = [t for t, s in raw_cuts if s >= thr and 0 < t < duration]
    if not marks:
        raise SystemExit(f"FAIL 阈值 {thr} 下一个切点都没有")
    step = max(1, len(marks) // n)
    picked = marks[::step][:n]

    nos: list[int] = []
    for t in picked:
        k = _frame_no(t, fps)
        nos += [max(0, k - 1), k]
    nos = sorted(set(nos))

    frames_dir = dest_dir / "frames"
    _extract(video, nos, frames_dir, "cut-%03d.jpg")
    # **按预期文件名取，不 glob。** glob 会把上一次跑剩下的多余帧一起收进来，
    # 而多出来的那张会把后面每一格都顶偏一位——顶偏之后每一格看着都正常。
    cells = []
    for i, t in enumerate(picked):
        a, b = frames_dir / f"cut-{2 * i + 1:03d}.jpg", frames_dir / f"cut-{2 * i + 2:03d}.jpg"
        cells += [(a, f"{i + 1} 前 {t:.2f}s"), (b, f"{i + 1} 切点")]
    tag = f"{detector}-" if detector != "scdet" else ""
    return sheet.build(cells, dest_dir / f"cuts-{tag}t{thr:g}.jpg", cols=6)


def long_sheet(video: Path, thr: float, n: int = 8,
               dest_dir: Path = SHOTS_DIR / "calibrate",
               *, detector: str = "scdet") -> Path:
    """漏切抽检：最长的 n 个镜头各出首 / 中 / 尾三帧。

    **过切和漏切的代价不对称，所以这两张表要一起看。**

    - 过切（把一个镜头切成两个）：两个镜头内容几乎相同，各自都会被正确打标，
      对「这个镜头里有没有 X」这个布尔判断毫无影响。代价只是索引多几行。
    - 漏切（两场戏并成一个镜头）：角色集合变成两场戏的并集，于是
      **「检测到 X」不再意味着「X 在这段时间里出现」**——而整条角色过滤链
      正是建在「检测到 X 可信」上的（ADR-0003「检测的不对称」）。

    所以拿不准时应当往**低**阈值取，而不是往高取。这张表回答的就是高阈值那一侧
    的风险：一个 19 秒的「镜头」到底是长镜头，还是三场戏被并成了一个。
    """
    duration, fps = _probe(video)
    raw_cuts = scan(video) if detector == "scdet" else scan(video, detector=detector)
    shots = cut(raw_cuts, thr, duration, min_shot())
    top = sorted(shots, key=lambda s: s["start"] - s["end"])[:n]
    top.sort(key=lambda s: s["start"])

    picks: list[tuple[dict, list[float]]] = []
    for s in top:
        a, b = s["start"], s["end"]
        picks.append((s, [a + 0.2, (a + b) / 2, b - 0.2]))

    nos = sorted({_frame_no(t, fps) for _, ts in picks for t in ts})
    frames_dir = dest_dir / "long"
    _extract(video, nos, frames_dir, "long-%03d.jpg")

    cells, k = [], 1
    for s, ts in picks:
        for tag, t in zip(("首", "中", "尾"), ts):
            cells.append((frames_dir / f"long-{k:03d}.jpg",
                          f"{s['start']:.1f}s {s['end'] - s['start']:.1f}秒 {tag}"))
            k += 1
    tag = f"{detector}-" if detector != "scdet" else ""
    return sheet.build(cells, dest_dir / f"long-{tag}t{thr:g}.jpg", cols=6)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("calibrate", help="定阈值：一趟解码报各阈值下的镜头密度")
    c.add_argument("video", type=Path)
    c.add_argument("--seconds", type=float, help="只跑前 N 秒（试手用，定阈值请跑整集）")
    c.add_argument("--detector", choices=VALID_SHOT_DETECTORS, default="scdet",
                   help="切镜后端：scdet（默认）或 transnetv2（实拍叠化/慢淡出）")
    c.add_argument("--sheet", type=float, metavar="阈值",
                   help="出切点抽检联系表：该阈值下每个切点的前一帧与切点帧并排（查过切）")
    c.add_argument("--long", type=float, metavar="阈值",
                   help="出漏切抽检联系表：最长的几个镜头各出首中尾三帧（查漏切）")

    b = sub.add_parser("build", help="切分一集，或用 --all / --episodes 按集并发批量建表")
    b.add_argument("video", type=Path, nargs="?", default=None,
                   help="单集视频路径；批量建表时省略并改传 --all 或 --episodes")
    b.add_argument("--anime", default=paths.conf("anime.default"))
    b.add_argument("--season", type=int)
    b.add_argument("--episode", type=int)
    b.add_argument("--sp", type=int, metavar="N",
                   help="切分 SP 特典集 SP%%02d（MV/Live/物证，ADR-0010），"
                        "与 --season/--episode 互斥")
    b.add_argument("--all", action="store_true",
                   help="批量切分 sources.json 中该番全部已登记集")
    b.add_argument("--episodes", nargs="+", metavar="集键",
                   help="批量切分指定集键列表（如 S01E01 S01E02）")
    b.add_argument("--workers", type=int, default=SHOTS_SCAN_WORKERS,
                   help=f"批量并发数（默认 {SHOTS_SCAN_WORKERS}；transnetv2 自动收窄为 1）")
    b.add_argument("--force", action="store_true",
                   help="批量模式下强制重扫已有镜头表")

    r = sub.add_parser("rebuild", help="阈值改了，在已存切点上重算，不重新解码")
    r.add_argument("--anime", default=paths.conf("anime.default"))
    r.add_argument("--episode", required=True, help="SxxEyy 或 SPxx")
    r.add_argument("--also-cut", metavar="MM:SS[,MM:SS...]",
                   help="手动补刀：注入人眼看准的强制切点（scdet 对黑底缓出失明时用），"
                        "写入 meta.manual_cuts 留痕，后续 rebuild 自动重放")

    f = sub.add_parser("frames", help="抽代表帧，每镜头一张（支持多集键或 --all 并发）")
    f.add_argument("anime")
    f.add_argument("episode", nargs="*", help="SxxEyy 或 SPxx（可传多个；配合 --all 可省略）")
    f.add_argument("--all", action="store_true", help="批量抽取该番全部已有镜头表的代表帧")
    f.add_argument("--workers", type=int, default=SHOTS_SCAN_WORKERS,
                   help=f"批量抽帧并发数（默认 {SHOTS_SCAN_WORKERS}；传 1 退回串行）")

    cf = sub.add_parser("caption-frames",
                        help="抽 VLM 打标专用帧：长镜头三帧（25/50/75%%），>20s 每 10s 等距采 1 帧上限 8 帧，其余单帧")
    cf.add_argument("anime")
    cf.add_argument("episode", nargs="*", help="SxxEyy 或 SPxx（可传多个；配合 --all 可省略）")
    cf.add_argument("--all", action="store_true", help="批量抽取该番全部已有镜头表的 caption 帧")
    cf.add_argument("--workers", type=int, default=SHOTS_SCAN_WORKERS,
                    help=f"批量抽帧并发数（默认 {SHOTS_SCAN_WORKERS}；传 1 退回串行）")

    g = sub.add_parser("gallery", help="出镜头画廊 HTML（看图选镜头，一键复制锚点）")
    g.add_argument("anime", help="番名 / 池名；带 --patch 时省略")
    g.add_argument("episode", nargs="?", help="SxxEyy 或 SPxx")
    g.add_argument("--patch", type=Path, metavar="期目录",
                   help="本期补丁池（04-patch/）的某个 SPxx：`gallery --patch <期目录> SPxx`")

    a = ap.parse_args()
    if a.cmd in ("build", "rebuild") and not a.anime:
        raise SystemExit("FAIL 没指定番名：给 --anime，或在 config/project.json 里设 anime.default")
    paths.require_data()

    if a.cmd == "calibrate":
        # --sheet 与 --long 不互斥：过切/漏切是两个方向的问题，两张表本来就要一起看
        # （产物文件名不同，无冲突）。此前两个分支各自 return，同传时 --long 被静默
        # 跳过（2026-09-05 审计 P0）。
        if a.sheet is not None:
            p = (cut_sheet(a.video, a.sheet) if a.detector == "scdet"
                 else cut_sheet(a.video, a.sheet, detector=a.detector))
            print(f"OK 切点抽检 → {p}\n"
                  f"   判据：真切点的前后两帧应当完全不同。两帧几乎一样 = 这一刀切在镜头内部。")
        if a.long is not None:
            p = (long_sheet(a.video, a.long) if a.detector == "scdet"
                 else long_sheet(a.video, a.long, detector=a.detector))
            print(f"OK 漏切抽检 → {p}\n"
                  f"   判据：同一个镜头的首中尾三帧应当是同一场戏（人物动、场景不换）。"
                  f"三帧换了场景 = 这里漏切了。")
        if a.sheet is not None or a.long is not None:
            return 0
        rows = (calibrate(a.video, a.seconds) if a.detector == "scdet"
                else calibrate(a.video, a.seconds, detector=a.detector))
        print(f"{'阈值':>6} {'镜头数':>7} {'每分钟':>7} {'p10':>7} {'中位':>7} "
              f"{'p90':>7} {'最长':>8}")
        for r_ in rows:
            thr_fmt = f"{r_['threshold']:6.2f}" if a.detector == "transnetv2" else f"{r_['threshold']:6.1f}"
            print(f"{thr_fmt} {r_['shots']:7d} {r_['per_min']:7.1f} "
                  f"{r_['p10']:7.2f} {r_['median']:7.2f} {r_['p90']:7.2f} {r_['max']:8.1f}")
        print("-" * 60)
        if a.detector == "transnetv2":
            print(f"TransNetV2 阈值为转场概率 [{TRANSNET_SCAN_THRESHOLD}, 1.0]（常见 0.3–0.6）。\n"
                  "先写切镜后端再写阈值：calibration set visual.shot_detector.<池名> transnetv2 --evidence \"<实录>\"，\n"
                  "再写 calibration set visual.scene_threshold.<池名> <值> --evidence \"<实录>\"，然后跑 build。")
        else:
            print("动画单镜头通常 2–5 秒。中位数明显低于 2 秒说明切碎了（转场被当成切点），"
                  "明显高于 5 秒说明漏切。\n"
                  "人看表拍板后，agent 提议 calibration set visual.scene_threshold.<番名> <值> --evidence \"<实录>\"（弹卡写进 config），再跑 build。")
        return 0

    if a.cmd == "build":
        resolve_batch_workers(a.workers, ())
        if a.all or a.episodes:
            if a.all and a.episodes:
                raise SystemExit("FAIL --all 与 --episodes 二选一")
            if a.video is not None or a.season is not None or a.episode is not None or a.sp is not None:
                raise SystemExit("FAIL 批量建表（--all/--episodes）不可与单集参数 video/--season/--episode/--sp 同传")
            _, bad = build_batch(
                a.anime,
                keys=a.episodes if a.episodes else None,
                workers=a.workers,
                force=a.force,
            )
            return 1 if bad else 0
        if a.video is None:
            raise SystemExit("FAIL 缺视频路径（单集给 <视频> --season N --episode N；批量给 --all 或 --episodes）")
        if (a.sp is None) == (a.episode is None or a.season is None):
            raise SystemExit("FAIL 二选一：普通集给 --season N --episode N，特典给 --sp N")
        out = build(a.video, a.anime, a.season if a.sp is None else None,
                    a.episode if a.sp is None else a.sp)
        print(f"OK {out['shots']} 个镜头（候选切点 {out['cuts']}，"
              f"{out['sec']:.1f}s）→ {out['path']}")
        return 0

    if a.cmd == "rebuild":
        out = rebuild(a.anime, a.episode, also_cut=_mmss(a.also_cut) if a.also_cut else None)
        print(f"OK {out['shots']} 个镜头 → {out['path']}")
        return 0

    if a.cmd == "frames":
        resolve_batch_workers(a.workers, ())
        if a.all and a.episode:
            raise SystemExit("FAIL --all 与显式集键不可同传")
        if not a.all and not a.episode:
            raise SystemExit("FAIL 缺集键：frames <番> <SxxEyy|SPxx>... 或 frames <番> --all")
        if not a.all and len(a.episode) == 1:
            out = frames(a.anime, a.episode[0])
            print(f"OK 代表帧 → {out}")
            return 0
        _, bad = frames_batch(a.anime, keys=None if a.all else a.episode, workers=a.workers)
        return 1 if bad else 0

    if a.cmd == "caption-frames":
        resolve_batch_workers(a.workers, ())
        if a.all and a.episode:
            raise SystemExit("FAIL --all 与显式集键不可同传")
        if not a.all and not a.episode:
            raise SystemExit("FAIL 缺集键：caption-frames <番> <SxxEyy|SPxx>... 或 caption-frames <番> --all")
        if not a.all and len(a.episode) == 1:
            ep_key_str = a.episode[0]
            d = load(a.anime, ep_key_str)
            plan = caption_plan(d["shots"], adaptive=_caption_adaptive(a.anime))
            out = caption_frames(a.anime, ep_key_str)
            print(f"OK caption 帧 {len(plan)} 张（{len(d['shots'])} 个镜头，"
                  f"其中 {len(plan) - len(d['shots'])} 张来自 >{CAPTION_LONG_SHOT:g}s 的长镜头）"
                  f" → {out}")
            print(f"   云端打标：vindex captions 按同一套计划取帧，别手动改文件名")
            return 0
        _, bad = caption_frames_batch(a.anime, keys=None if a.all else a.episode, workers=a.workers)
        return 1 if bad else 0

    if a.patch is not None:
        if a.episode is not None:
            raise SystemExit("FAIL --patch 只接一个集键：gallery --patch <期目录> SPxx")
        out = patch_gallery(a.patch, a.anime)
    else:
        if a.episode is None:
            raise SystemExit("FAIL 缺集键：gallery <番> <SxxEyy|SPxx>")
        out = gallery(a.anime, a.episode)
    print(f"OK 画廊 → {out}")
    return 0


# 跨模块公开契约（供 calibration / clips / vindex / tools.raw_bucketize 复用）
detector_from_meta = _detector_from_meta
episode_key = _key
store_source = _store_source


if __name__ == "__main__":
    raise SystemExit(main())
