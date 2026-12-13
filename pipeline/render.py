"""渲染成片（流程第 06 步）。

    python -m pipeline.render data/episodes/<本期>

吃 `04-clips.approved.json` + `03-audio/`，吐 `05-final.mp4`。
**只吃 approved 版**——`04-clips.json` 是机器排的，没过人眼不许进渲染，
见 CLAUDE.md「人类在 02.5 / 05 / 09 出现」。
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait as _futures_wait
from dataclasses import dataclass
import functools
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from . import bgm, ffmpeg_env, paths
from .keys import EP_NUM_LOOSE, SP_NUM_LOOSE, ep_key, sp_key
from .music import FOREGROUND_LUFS, SOUNDBITE_FADE_S, SOUNDBITE_LUFS  # 前景/同期声响度与淡入出，music.py 单源
from .align import SEG_TOL, has_clips_approved_diff, verify_alignment, verify_script_vo_hash   # 叶子模块，无环；不挂 clips（否则把检索的 ML 栈拖进渲染）

# 输出规格。片源是 1920x1080 / 23.976fps / yuv420p10le，成片降到 8bit：
# 抖音和 B 站的转码链对 10bit 支持不稳，而我们又不做调色，10bit 没有收益。
W = paths.conf("video.width", 1920)
H = paths.conf("video.height", 1080)
FPS = paths.conf("video.fps", "24000/1001")
# 二压素材，源已经压过一次，这里给足码率避免二次劣化。
# 软件编码默认 preset 从 medium 改为 faster（2026-11 实测：libx264 faster 比 medium 快 39%，
# 1080p 动漫二创 VMAF 差仅 -0.15，肉眼不可辨）。
CRF = paths.conf("video.crf", "18")
PRESET = paths.conf("video.preset", "faster")
# 最终合成编码器策略（2026-11 实测，仅作用于最终合成，绝不用于 cut() 6 路并发中间切片——
# 并发 6 路 VT 争抢 Apple Silicon 单媒体引擎反而比 libx264 ultrafast 慢 22%）：
# - "auto"（默认）：macOS 且本机 h264_videotoolbox 试编通过时走硬件编码（实测提速 3.43×，
#   体积比 libx264 crf=18 反小 4.8%，限幅 yuv420p 与 qc 10/10 全过）；其余环境自动回退 libx264。
# - "videotoolbox"：强制硬件编码，本机不可用直接报错，不静默降级。
# - "libx264"：强制软件编码。
ENCODER = str(paths.conf("video.encoder", "auto"))
# VideoToolbox 恒定质量档（1–100，越大码率越高）：2D 番剧实测 q=75 与 libx264 crf=18 体积相当
# （-4.9%、VMAF 96+）；含大量实拍/Live/颗粒素材时码率会偏高，可在项目配置中下调至 65–68 或切 libx264。
# 配合 -color_range tv -profile:v high -spatial_aq 1 保证限幅色彩范围与暗场细节。
VT_QUALITY = str(paths.conf("video.vt_quality", "75"))
# 硬件能力探测用固定合法质量值，与用户可调的 VT_QUALITY 解耦，
# 避免非法配置值把能力探测打挂并静默误报为「硬件不可用」。
_VT_PROBE_QUALITY = "65"
# ITU-R BT.2100 HDR10 (PQ) / HLG 传输特性：命中时必须线性化并做 Hable 色调映射回 BT.709 限幅 yuv420p。
HDR_TRANSFERS = frozenset({"smpte2084", "arib-std-b67"})
# FFmpeg 隔行扫描场序标记：命中时必须前置 bwdif 去隔行，避免实拍/档案素材出现拉丝锯齿。
INTERLACED_ORDERS = frozenset({"tt", "bb", "tb", "bt"})
# 中间临时切片参数：拼成 video.mp4 后最终合成还会经最终编码器重编码烧字幕，
# 中间段改用高码率快编码，避免整片慢编两遍且减少一代有损压缩。
CUT_CRF = paths.conf("video.cut_crf", "12")
CUT_PRESET = paths.conf("video.cut_preset", "ultrafast")
# 音频 afade 并行线程上限：短 WAV 解码+淡入淡出极轻量，8 线程可在 M4 上把 100+ 段从 6s+ 压到 ~1s，
# 又不会触发过多子进程调度抖动。
AFADE_WORKERS = 8
# 切片内容寻址缓存（Perf v2 P1，存放在期目录 05-work/clip_cache/）：
# 显式逻辑版本号（同 SYNTH_LOGIC_VERSION 思路）：修改切片滤镜拓扑或缩放算法时递增即可整批安全失效。
CLIP_CACHE_VERSION = "1"
# 单期常见 60–120 切片，留 2× 余量允许同一期来回对比两版排片而不过早驱逐，同时封顶单期磁盘占用。
CLIP_CACHE_MAX_FILES = 240
# 普通期音频并行门槛：少于 4 个新切片时视频总耗时 <3s，起后台线程与取消同步收益低于复杂度；
# ≥4 切片时音频准备（8–25s）可完全藏进切片时间里。
AUDIO_PARALLEL_MIN_CUTS = 4

# 字幕样式。1080p 下 54px 约等于画面高度的 5%，是竖屏解说号的常见字号；
# MarginV 90 把字托在下方安全区内，MarginL/R 各 120 保证不顶到边——
# 这三个数直接决定质检的「字幕不超框」过不过。
#
# **字体名必须是本机 fontconfig 认得的。** libass 找不到会静默退到默认字体，
# 而默认字体多半没有中文字形——渲出来是一屏方块，不报错。换机器先确认这个名字存在：
#     fc-list :lang=zh family | head
FONT = paths.conf("subtitle.font", "Hiragino Sans GB")
FONT_SIZE = paths.conf("subtitle.size", 54)
MARGIN_V = paths.conf("subtitle.margin_v", 90)
MARGIN_LR = paths.conf("subtitle.margin_lr", 120)
# D86：试看块的原片台词样式（`SRC`）。只在有原片台词时才写进样式表，旁白期的 vo.ass 逐字节不变。
# 与旁白同款：2026-10-13 人在《伪恋》S01E07 真实帧上比过 A（同款）/ B（46px 淡黄），选 A。
SRC_STYLE_LINE = (
    f"Style: SRC,{FONT},{FONT_SIZE},&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,3,1,2,"
    f"{MARGIN_LR},{MARGIN_LR},{MARGIN_V},1\n"
)

# 响度目标，见 CLAUDE.md「质检门禁」
LUFS = paths.conf("audio.lufs", -16)
TRUE_PEAK = paths.conf("audio.true_peak_max", -1.0) - 0.5   # 归一留 0.5dB 余量给编码
LRA = 11

# 段落首尾的淡入淡出。见下方拼人声轨处的注释——TTS 的尾音是被硬切的，
# 不磨掉阶跃就会在每个段落交界听到「蹬」的一声。
FADE_IN, FADE_OUT = 0.008, 0.012

# 试听型音乐段画面的放慢上限（见 cut 的 slow 参数）。
#
# 上限的意义：试听段的 `画面:` 可以指向比槽位短的素材，渲染时按比例放慢铺满。
# 但放慢到一定程度就不是“滑得很慢”，而是“卡住了”——8× 以上一个源帧停 8 帧，
# 跟静止画面在观感上已经分不出来，而 2026-08-16 用户拍过试听段不允许静止画面。
# 8 这个量级是沿用已有的「定格延展上限 8.0s」——同一个“多长还能算动”的直觉。
# 越限直接 FAIL 并告诉写稿人两个杠杆：把起点往前挪，或换长素材。
MAX_SLOW = 8.0

# BGM 相关。曲目在 config/bgm.json，见 CLAUDE.md「BGM 约定」。
#
# **靠闪避，不靠选曲。** 2026-07-29 量过 8 首原声碟曲子在语音带（300–3400Hz）的能量
# 占比，全都是 67–82%——管弦和钢琴本来就是宽频的，指望挑出一首「不占语音带」的不现实。
# 所以用侧链压缩让 BGM 在口播出声时自动让路，选曲就可以纯按听感来。
# 参数是量出来的，不是拍的。2026-07-29 把闪避后的 BGM 单独输出来量，人声 -20.9 dBFS：
#     gain=0.22 thr=0.02 ratio=6    BGM -54.8 dBFS   低于人声 33.9dB  →  听不见，等于没加
#     gain=0.30 thr=0.06 ratio=3    BGM -41.7 dBFS   低于人声 20.8dB  →  偏轻
#     gain=0.35 thr=0.10 ratio=2.5  BGM -37.2 dBFS   低于人声 16.3dB  ←  取这个
#     gain=0.40 thr=0.15 ratio=2    BGM -34.0 dBFS   低于人声 13.1dB  →  偏抢
# 旁白类视频的常规是 BGM 低于人声 15–22dB。
#
# **别在句尾后 100ms 之内量闪避深度**——释放时间 200ms，那时压缩器还没松开，
# 量到的是过程不是稳态。初版就这么量的，得出「闪避 26dB」的错误结论。
#
# **音量控制量是「归一到目标响度」，不是「乘一个固定系数」。** 初版写的是
# volume=0.35，那个 0.35 是对着 繋ぎとめた世界（-16.9 LUFS）调出来的，只对这一首成立。
# 2026-07-29 量完全表才看清：劇伴 -14.4…-18.1，OP/ED 单曲伴奏 -7.1…-13.2，极差 11dB。
# 换成 芽ぐみの雨（-7.1）而不改系数，BGM 会凭空大 9.8dB 直接压过口播——
# 而且不会报错，只会某一期突然特别吵。所以按每首的实测 LUFS 折算增益，
# 目标值就取当初那组参数的等效值：-16.9 + 20·log10(0.35) = -26.0。
BGM_TARGET_LUFS = -26.0
BGM_THRESHOLD = 0.10   # 侧链触发门限
BGM_RATIO = 2.5        # 压缩比
BGM_ATTACK, BGM_RELEASE = 20, 200   # ms
BGM_FADE = 2.0         # 片头淡入 / 片尾淡出的秒数

# 结尾换曲（CLAUDE.md 允许「最多两首：正文一首、结尾一首」）。
# 换曲点卡在**段落边界**而不是固定秒数——BGM 在句子中间换会很突兀。
# 往回找最后一个「离片尾还有 ≥ BGM_OUTRO_MIN 秒」的段落起点：本期最后一段只有 2.35s，
# 卡在那里等于没换，退到段 20 才给得出 19.3 秒的收尾。
BGM_OUTRO_MIN = 15.0
BGM_XFADE = 3.0


def _ffprobe(path: Path, entries: str, stream: str | None = None) -> str:
    cmd = [ffmpeg_env.ffprobe_cmd_name(), "-v", "error"]
    if stream:
        cmd += ["-select_streams", stream]
    cmd += ["-show_entries", entries, "-of", "csv=p=0", str(path)]
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip()


def _parse_duration_field(fmt: dict, path: Path, name: str) -> float:
    raw = fmt.get("duration")
    if raw is None:
        raise SystemExit(f"FAIL {path.name} 取不到时长（ffprobe format={name}）")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"FAIL {path.name} 时长非法：{raw!r}（ffprobe format={name}）") from exc
    if not math.isfinite(val) or val <= 0:
        raise SystemExit(f"FAIL {path.name} 时长非法：{raw!r}（ffprobe format={name}）")
    return val


def duration(path: Path) -> float:
    """媒体时长（秒）。静态图片直接报错（N31）：ffprobe 对 jpg 报单帧 0.04 s，不拦会静默切出 0.04 s 的片段。"""
    out = subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-show_entries", "format=format_name,duration", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    fmt = json.loads(out).get("format", {})
    name = str(fmt.get("format_name", ""))
    if name == "image2" or name.endswith("_pipe"):
        raise SystemExit(
            f"FAIL {path.name} 是静态图片（ffprobe format={name}），render 只接视频："
            "图片先经补丁池入库（ingest_patch / acquire register）转成视频"
        )
    return _parse_duration_field(fmt, path, name)


def _fps_to_frame_time(fps_str: str) -> float:
    raw = str(fps_str).strip()
    if "/" in raw:
        parts = raw.split("/")
        if len(parts) != 2:
            raise ValueError(f"非法帧率：{fps_str!r}")
        num, den = int(parts[0]), int(parts[1])
        if num <= 0 or den <= 0:
            raise ValueError(f"非法帧率：{fps_str!r}")
        return den / num
    val = float(raw)
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"非法帧率：{fps_str!r}")
    return 1.0 / val


def frame_time(path: Path) -> float:
    """源片一帧多少秒。

    **不许写死 0.034（30fps）。** CLAUDE.md 原文那个括号是按 30fps 写的，
    但番剧片源普遍是 23.976（24000/1001），一帧 0.0417s——按 0.034 卡会把
    合格的切片判成不合格。这里从 r_frame_rate 现算。
    """
    num, den = (int(x) for x in _ffprobe(path, "stream=r_frame_rate", "v:0")
                .split(",")[0].split("/"))
    return den / num


def frame_count(path: Path) -> int:
    """视频流实际有几帧（逐包数，不信容器头）。"""
    out = subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-count_packets", "-select_streams", "v:0",
         "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True).stdout.strip()
    return int(out.split(",")[0])


def _video_tail_gap(path: Path, src_dur: float) -> float:
    """容器时长比视频流末尾多出的秒数（音轨比画面长时 > 0）。流不报时长（mkv 常见）记 0。"""
    raw = _ffprobe(path, "stream=start_time,duration", "v:0").split(",")
    try:
        end = float(raw[0]) + float(raw[1])
    except (IndexError, ValueError):
        return 0.0
    return max(0.0, src_dur - end)


_DEFAULT_DURATION = duration
_DEFAULT_FRAME_TIME = frame_time
_DEFAULT_FRAME_COUNT = frame_count
_DEFAULT_TAIL_GAP = _video_tail_gap


def _src_cache_key(path: str | Path) -> str:
    """统一源片缓存键为绝对规范路径，避免相对路径与 _source_path() 绝对路径键不一致导致未命中。"""
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(path)


def _probe_source(path: Path) -> tuple[float, float, float]:
    """单次 ffprobe 取齐源片三项元信息：(容器时长, 单帧时长, 视频流尾差)。

    等价于 (duration(path), frame_time(path), _video_tail_gap(path, src_dur))，
    保持 N31 静态图片拒收守卫不变，把每个切片切前的 3 次 ffprobe 合并为 1 次并支持同源复用。
    """
    out = subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-select_streams", "v:0",
         "-show_entries", "format=format_name,duration:stream=r_frame_rate,start_time,duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    info = json.loads(out)
    fmt = info.get("format", {})
    name = str(fmt.get("format_name", ""))
    if name == "image2" or name.endswith("_pipe"):
        raise SystemExit(
            f"FAIL {path.name} 是静态图片（ffprobe format={name}），render 只接视频："
            "图片先经补丁池入库（ingest_patch / acquire register）转成视频"
        )
    src_dur = _parse_duration_field(fmt, path, name)
    streams = info.get("streams") or []
    if not streams or not streams[0].get("r_frame_rate"):
        raise SystemExit(f"FAIL {path.name} 取不到视频帧率")
    st = streams[0]
    try:
        src_ft = _fps_to_frame_time(str(st["r_frame_rate"]))
    except ValueError as exc:
        raise SystemExit(f"FAIL {path.name} 视频帧率非法：{st['r_frame_rate']!r}") from exc
    tail_gap = 0.0
    if st.get("start_time") is not None and st.get("duration") is not None:
        try:
            tail_gap = max(0.0, src_dur - (float(st["start_time"]) + float(st["duration"])))
        except (TypeError, ValueError):
            tail_gap = 0.0
    return src_dur, src_ft, tail_gap


_DEFAULT_PROBE_SOURCE = _probe_source


def _spec_has_video_meta(rec: dict | None) -> bool:
    """sources.json 记录是否已包含 M1 色彩与扫描规格（老记录或补丁池通常缺失，需即时 probe）。"""
    return bool(rec) and "color_transfer" in rec and "field_order" in rec


def _probe_source_spec(path: Path) -> dict:
    """即时 probe 单个片源的分辨率、色彩与扫描规格，供补丁池或老 sources.json 缺字段时回退。"""
    out = subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,color_transfer,color_primaries,color_space,field_order",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    streams = json.loads(out).get("streams") or []
    if not streams:
        return {}
    s = streams[0]
    spec: dict[str, object] = {
        "color_transfer": str(s.get("color_transfer") or "unknown"),
        "color_primaries": str(s.get("color_primaries") or "unknown"),
        "color_space": str(s.get("color_space") or "unknown"),
        "field_order": str(s.get("field_order") or "progressive"),
    }
    if s.get("width") is not None:
        spec["width"] = int(s["width"])
    if s.get("height") is not None:
        spec["height"] = int(s["height"])
    return spec


def _probe_cut_result(path: Path) -> tuple[int, float]:
    """单次 ffprobe 取齐切后/拼后视频的 (逐包帧数, 容器时长)。

    严格保留 `-count_packets` 逐包计数（不信容器头）与 N31 静态图片守卫，
    把切后守卫 2 的 2 次 ffprobe（frame_count + duration）合并为 1 次。
    """
    out = subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-count_packets", "-select_streams", "v:0",
         "-show_entries", "format=format_name,duration:stream=nb_read_packets",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    info = json.loads(out)
    fmt = info.get("format", {})
    name = str(fmt.get("format_name", ""))
    if name == "image2" or name.endswith("_pipe"):
        raise SystemExit(
            f"FAIL {path.name} 是静态图片（ffprobe format={name}），render 只接视频："
            "图片先经补丁池入库（ingest_patch / acquire register）转成视频"
        )
    cut_dur = _parse_duration_field(fmt, path, name)
    streams = info.get("streams") or []
    if not streams or streams[0].get("nb_read_packets") is None:
        raise SystemExit(f"FAIL {path.name} 逐包数帧失败（无 nb_read_packets）")
    try:
        n_pkts = int(streams[0]["nb_read_packets"])
    except (TypeError, ValueError) as exc:
        raise SystemExit(
            f"FAIL {path.name} 逐包数帧非法：{streams[0]['nb_read_packets']!r}"
        ) from exc
    return n_pkts, cut_dur


def _source_stat(path: Path) -> tuple[int, int] | None:
    """读取源片 `(size, mtime_ns)`；不存在或无法 stat 返回 None（不启用缓存复用）。"""
    try:
        st = path.stat()
    except OSError:
        return None
    return int(st.st_size), int(st.st_mtime_ns)


def _normalize_video_spec(spec: dict | None) -> dict[str, object]:
    """规范化影响切片像素/扫描/色彩/HDR 的片源规格字段（纯函数）。"""
    s = spec or {}
    w_raw = s.get("width")
    h_raw = s.get("height")
    return {
        "width": int(w_raw) if w_raw is not None and not isinstance(w_raw, bool) else None,
        "height": int(h_raw) if h_raw is not None and not isinstance(h_raw, bool) else None,
        "color_transfer": str(s.get("color_transfer") or "unknown").strip().lower(),
        "color_primaries": str(s.get("color_primaries") or "unknown").strip().lower(),
        "color_space": str(s.get("color_space") or "unknown").strip().lower(),
        "field_order": str(s.get("field_order") or "progressive").strip().lower(),
    }


def _clip_cache_key(
    source: str | Path,
    src_stat: tuple[int, int],
    *,
    start: float,
    frames: int,
    want: float,
    ext: float = 0.0,
    slow: float = 1.0,
    video_spec: dict | None = None,
    pillarbox_mode: str = "black",
    fps: str | None = None,
    width: int | None = None,
    height: int | None = None,
    cut_crf: str | int | None = None,
    cut_preset: str | None = None,
    version: str | None = None,
) -> str:
    """计算单切片内容寻址缓存键（纯函数）：完整纳入所有会影响像素或帧数的输入维度。"""
    payload = {
        "kind": "clip",
        "version": str(CLIP_CACHE_VERSION if version is None else version),
        "source": _src_cache_key(source),
        "size": int(src_stat[0]),
        "mtime_ns": int(src_stat[1]),
        "start": f"{float(start) + 0.0:.6f}",
        "frames": int(frames),
        "want": f"{float(want) + 0.0:.6f}",
        "ext": f"{float(ext) + 0.0:.6f}",
        "slow": f"{float(slow) + 0.0:.6f}",
        "video_spec": _normalize_video_spec(video_spec),
        "pillarbox_mode": str(pillarbox_mode or "black").strip().lower(),
        "fps": str(FPS if fps is None else fps).strip(),
        "w": int(W if width is None else width),
        "h": int(H if height is None else height),
        "cut_crf": str(CUT_CRF if cut_crf is None else cut_crf).strip(),
        "cut_preset": str(CUT_PRESET if cut_preset is None else cut_preset).strip(),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _still_cache_key(
    src_clip: str | Path,
    src_stat: tuple[int, int],
    *,
    sseof: bool,
    frames: int,
    src_key: str | None = None,
    fps: str | None = None,
    width: int | None = None,
    height: int | None = None,
    cut_crf: str | int | None = None,
    cut_preset: str | None = None,
    version: str | None = None,
) -> str:
    """计算定格段缓存键（纯函数）：来源片段已知内容键时按内容键 + size 锚定，防 mtime 刷新造成误失配。"""
    src_ref: dict[str, object]
    if src_key is not None:
        src_ref = {"src_key": src_key, "size": int(src_stat[0])}
    else:
        src_ref = {
            "source": _src_cache_key(src_clip),
            "size": int(src_stat[0]),
            "mtime_ns": int(src_stat[1]),
        }
    payload = {
        "kind": "still",
        "version": str(CLIP_CACHE_VERSION if version is None else version),
        "src": src_ref,
        "sseof": bool(sseof),
        "frames": int(frames),
        "fps": str(FPS if fps is None else fps).strip(),
        "w": int(W if width is None else width),
        "h": int(H if height is None else height),
        "cut_crf": str(CUT_CRF if cut_crf is None else cut_crf).strip(),
        "cut_preset": str(CUT_PRESET if cut_preset is None else cut_preset).strip(),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _concat_manifest_key(
    part_keys: list[str],
    video_frames: int,
    video_total: float,
    *,
    fps: str | None = None,
    version: str | None = None,
) -> str:
    """计算整轨 video.mp4 拼接清单指纹（纯函数）。"""
    payload = {
        "kind": "concat",
        "version": str(CLIP_CACHE_VERSION if version is None else version),
        "fps": str(FPS if fps is None else fps).strip(),
        "frames": int(video_frames),
        "total_ms": round(float(video_total) * 1000),
        "parts": list(part_keys),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _should_parallel_audio(music_plan: dict | None, new_cuts: int) -> bool:
    """普通期（music_plan is None）且本次实际需新切片段数 >= AUDIO_PARALLEL_MIN_CUTS 时并行音频。"""
    return music_plan is None and int(new_cuts) >= int(AUDIO_PARALLEL_MIN_CUTS)


def _concat_entry(p: Path) -> str:
    """生成 ffmpeg concat demuxer 文件行（支持跨目录绝对路径与单引号转义）。"""
    escaped = str(p.resolve()).replace("'", r"'\''")
    return f"file '{escaped}'\n"


def _verify_cached_clip(path: Path, frames: int) -> bool:
    """复核缓存切片存在、非空且逐包帧数与时长严丝合缝（与 cut() 守卫 2 同口径）。"""
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        out_ft = _fps_to_frame_time(FPS)
        if frame_count is _DEFAULT_FRAME_COUNT and duration is _DEFAULT_DURATION:
            got_n, got = _probe_cut_result(path)
        else:
            got_n = frame_count(path)
            got = duration(path)
    except (OSError, SystemExit, subprocess.SubprocessError, ValueError):
        return False
    return got_n == frames and abs(got - frames * out_ft) <= out_ft / 2


def _format_video_sig(sig: str, stat: tuple[int, int]) -> str:
    """序列化整轨 video.mp4 拼接签名与落盘 `(size, mtime_ns)` 锚点（纯函数）。"""
    return f"{sig} {int(stat[0])} {int(stat[1])}\n"


def _match_video_sig(raw: str, sig: str, stat: tuple[int, int] | None) -> bool:
    """校验 video.sig 同时匹配拼接指纹与当前 video.mp4 的 `(size, mtime_ns)`（纯函数）。"""
    if stat is None or stat[0] <= 0:
        return False
    parts = raw.strip().split()
    if len(parts) != 3:
        return False
    return parts[0] == sig and parts[1] == str(int(stat[0])) and parts[2] == str(int(stat[1]))


_STALE_TMP_RE = re.compile(r"^\.[^.]+\.(\d+)\.\d+(?:\.\d+)?\.tmp\.mp4$")


def _pid_is_dead(pid: int) -> bool:
    """判断给定 PID 是否已退出；无权限探测（PermissionError）或当前进程均按存活保守处理。"""
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _cleanup_stale_tmps(directory: Path) -> list[Path]:
    """清理此前被 SIGKILL 遗留的死进程 `.tmp.mp4` 残留，不碰活跃进程或无 PID 临时文件。"""
    if not directory.is_dir():
        return []
    removed: list[Path] = []
    for p in directory.iterdir():
        if not p.is_file():
            continue
        m = _STALE_TMP_RE.match(p.name)
        if not m or not _pid_is_dead(int(m.group(1))):
            continue
        try:
            p.unlink(missing_ok=True)
            removed.append(p)
        except OSError:
            pass
    return removed


def _atomic_cache_produce(
    cache_dir: Path,
    key: str,
    seq: int,
    fallback_dest: Path,
    produce: Callable[[Path], None],
) -> Path:
    """先落同目录 `.tmp.mp4` 再 `os.replace` 原子发布 `<key>.mp4`，中断或失败绝不留半截坏文件。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"{key}.mp4"
    tmp = cache_dir / f".{key}.{os.getpid()}.{threading.get_ident()}.{seq}.tmp.mp4"
    try:
        produce(tmp)
        if tmp.is_file():
            os.replace(tmp, cache_path)
            return cache_path
        return fallback_dest
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _prune_clip_cache(
    cache_dir: Path,
    used_names: set[str],
    max_files: int = CLIP_CACHE_MAX_FILES,
) -> list[Path]:
    """按 mtime 清理超出 max_files 且本期未引用的旧孤儿缓存；本期在用切片绝不误删。"""
    if not cache_dir.is_dir():
        return []
    used_existing: list[Path] = []
    orphans: list[tuple[int, str, Path]] = []
    for p in cache_dir.iterdir():
        if not p.is_file() or p.suffix != ".mp4" or p.name.endswith(".tmp.mp4"):
            continue
        if p.name in used_names:
            used_existing.append(p)
            continue
        try:
            mtime_ns = p.stat().st_mtime_ns
        except OSError:
            continue
        orphans.append((mtime_ns, p.name, p))
    limit = max(0, int(max_files))
    keep_orphans = max(0, limit - len(used_existing))
    if len(orphans) <= keep_orphans:
        return []
    orphans.sort(key=lambda item: (item[0], item[1]), reverse=True)
    removed: list[Path] = []
    for _mt, _nm, victim in orphans[keep_orphans:]:
        try:
            victim.unlink(missing_ok=True)
            removed.append(victim)
        except OSError:
            pass
    return removed


def _parse_vt_quality(raw: str | int) -> str:
    """校验 video.vt_quality 必须为 1–100 的整数，避免非法配置值在能力探测中被静默吞掉。"""
    try:
        q = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise SystemExit(
            f"FAIL video.vt_quality 必须是 1–100 的整数，收到 {raw!r}"
        ) from exc
    if not (1 <= q <= 100):
        raise SystemExit(
            f"FAIL video.vt_quality 必须是 1–100 的整数，收到 {raw!r}"
        )
    return str(q)


@functools.lru_cache(maxsize=1)
def _videotoolbox_available() -> bool:
    """探测本机 ffmpeg 是否可真正跑通 h264_videotoolbox 硬件编码（进程内缓存）。

    使用固定测试质量 `_VT_PROBE_QUALITY` 跑 1 帧 64x64 空输出，与可调 `VT_QUALITY` 解耦，
    既避免「无头/虚拟机无法建 VT 会话」或旧版 ffmpeg 不认 `-spatial_aq` 在正式合成中途炸掉，
    也防止配置错误被误判为硬件不可用。
    """
    if sys.platform != "darwin":
        return False
    try:
        r = subprocess.run(
            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "color=c=black:s=64x64:r=24:d=0.05",
             "-frames:v", "1", "-c:v", "h264_videotoolbox", "-q:v", _VT_PROBE_QUALITY,
             "-pix_fmt", "yuv420p", "-color_range", "tv",
             "-profile:v", "high", "-spatial_aq", "1",
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def resolve_vt_quality(pool: str | None = None) -> str:
    """按素材池解析 VideoToolbox 质量档（纯函数）：`video.vt_quality_by_pool.<池>` 优先，默认回退 VT_QUALITY（75）。"""
    if pool:
        by_pool = paths.conf("video.vt_quality_by_pool", {})
        if isinstance(by_pool, dict) and pool in by_pool:
            return _parse_vt_quality(by_pool[pool])
    return _parse_vt_quality(VT_QUALITY)


def final_video_encoder_args(
    encoder: str | None = None, pool: str | None = None
) -> list[str]:
    """最终合成的视频编码参数：支持 auto（macOS 优先 VT、其余回退 libx264）/ videotoolbox / libx264。"""
    mode = (ENCODER if encoder is None else encoder).strip().lower()
    if mode not in ("auto", "videotoolbox", "libx264"):
        raise SystemExit(
            f"FAIL video.encoder 不支持 {mode!r}（仅允许 auto / videotoolbox / libx264）"
        )
    if mode == "videotoolbox":
        vt_q = resolve_vt_quality(pool)
        if not _videotoolbox_available():
            raise SystemExit(
                "FAIL video.encoder=videotoolbox 但本机 ffmpeg 无法启用 h264_videotoolbox；"
                "请改回 auto 或 libx264"
            )
        return [
            "-c:v", "h264_videotoolbox", "-q:v", vt_q,
            "-pix_fmt", "yuv420p", "-color_range", "tv",
            "-profile:v", "high", "-spatial_aq", "1",
        ]
    if mode == "auto" and _videotoolbox_available():
        vt_q = resolve_vt_quality(pool)
        return [
            "-c:v", "h264_videotoolbox", "-q:v", vt_q,
            "-pix_fmt", "yuv420p", "-color_range", "tv",
            "-profile:v", "high", "-spatial_aq", "1",
        ]
    return ["-c:v", "libx264", "-preset", PRESET, "-crf", CRF, "-pix_fmt", "yuv420p"]


_DEFAULT_FINAL_VIDEO_ENCODER_ARGS = final_video_encoder_args


# ITU-R BS.775 5.1/7.1 → 立体声对白保护下混滤镜：先显式切至 fltp 浮点域（防 FLAC/TrueHD/DTS-HD/PCM 等
# 整型解码流在 pan 系数和 > 1.0 时于滤镜内当场硬削波），再将中置 FC 取 -3 dB（0.707）送入左右声道、
# 环绕声（BL/BR/SL/SR）衰减至 0.35，保留峰值交下游 pcm_f32le + bgm.measure 线性归一。
SURROUND_DOWNMIX_FILTER = (
    "aformat=sample_fmts=fltp,"
    "pan=stereo|FL=0.5*FL+0.707*FC+0.35*BL+0.35*SL"
    "|FR=0.5*FR+0.707*FC+0.35*BR+0.35*SR"
)
# 普通 BGM 遇到 `## 原声段` 槽位时淡出静音让路、槽后恢复的斜坡秒数（300ms 听感自然且不吃字）。
BGM_MUTE_RAMP_S = 0.3


def surround_downmix_filter(channels: int | None) -> str | None:
    """5.1/7.1（channels >= 6）片源的对白保护下混滤镜；双声道/单声道返回 None。纯函数。"""
    if channels is not None and not isinstance(channels, bool) and int(channels) >= 6:
        return SURROUND_DOWNMIX_FILTER
    return None


def resolve_audio_stream_spec(rec: dict | None) -> str:
    """从 sources.json 片源记录读取音轨流定位符（`a:<idx>`），缺省回退 `a:0`。纯函数。"""
    if not rec or rec.get("audio_stream") is None:
        return "a:0"
    raw = rec["audio_stream"]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise SystemExit(f"FAIL sources.json 的 audio_stream 必须为非负整数，收到 {raw!r}")
    return f"a:{raw}"


def audio_slice_params(block: dict) -> tuple[float, float]:
    """返回源片原声切片的 `(目标响度 LUFS, 淡入出秒数)`。纯函数。

    - `## 原声段`（kind == "soundbite"）：语音级响度 `SOUNDBITE_LUFS`（默认 -16.0）+ 短斜坡（默认 0.06s）；
    - `## 音乐段` 音画同源块：维持音乐前景响度 `FOREGROUND_LUFS`（-19.0）+ `VOL_RAMP`（0.5s）。
    """
    if block.get("kind") == "soundbite":
        return float(SOUNDBITE_LUFS), float(block.get("fade_s", SOUNDBITE_FADE_S))
    return float(FOREGROUND_LUFS), float(VOL_RAMP)


def build_source_audio_extract_cmd(
    src: Path,
    dest: Path,
    t0: float,
    dur: float,
    *,
    audio_stream: str = "a:0",
    channels: int | None = None,
) -> list[str]:
    """构造抽取源片原声切片的 ffmpeg 命令（纯函数）：选轨 + 5.1/7.1 对白保护下混 + 32-bit 浮点立体声 48kHz PCM。

    临时切片用 `pcm_f32le` 而非 `pcm_s16le`：5.1/7.1 对白保护 pan 系数和超过 1.0，大动态多声道源片
    写入 16-bit 整型会产生永久硬削波；32-bit 浮点无损保留峰值，交下游 `bgm.measure` + 线性增益归一。
    """
    cmd = [
        ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
        "-ss", f"{t0:.3f}", "-t", f"{dur:.3f}", "-i", str(src),
        "-map", f"0:{audio_stream}", "-vn",
    ]
    downmix = surround_downmix_filter(channels)
    if downmix is not None:
        cmd += ["-af", downmix]
    cmd += ["-ac", "2", "-ar", "48000", "-c:a", "pcm_f32le", str(dest)]
    return cmd


def _balanced_piecewise_expr(segs: list[tuple[float, str]], default_expr: str = "1") -> str:
    """将严格递增的分段区间 `[(t_end, expr), ...]` + 尾段 `default_expr` 编译为平衡二叉树 if() 表达式。

    线性右嵌套在 ≥25 个槽位（~100 层）会撞上 FFmpeg `av_expr_parse` 的 `MAX_RECURSION_DEPTH=100` 崩溃（rc=234）；
    平衡二叉树将 25–1000 个槽位的递归深度压到 7–12 层。
    """
    if not segs:
        return default_expr
    splits = [t_end for t_end, _ in segs]
    leaves = [expr for _, expr in segs] + [default_expr]

    def _build(lo: int, hi: int) -> str:
        if lo == hi:
            return leaves[lo]
        mid = (lo + hi) // 2
        return f"if(lt(t,{splits[mid]:.3f}),{_build(lo, mid)},{_build(mid + 1, hi)})"

    return _build(0, len(leaves) - 1)


def build_bgm_mute_expr(
    slots: list[tuple[float, float]],
    *,
    ramp_s: float = BGM_MUTE_RAMP_S,
) -> str | None:
    """将原声段静音槽位列表编译为 ffmpeg `volume` 平衡二叉树分段线性表达式（纯函数）。

    槽前 `ramp_s` 秒平滑淡出至 0，槽内 `[a, b]` 严格静音为 0，槽后 `ramp_s` 秒平滑恢复至 1。
    斜坡触发门槛收紧为 `>= 0.001s` 防止格式化为 `/0.000` 触发除零；无槽位返回 None。
    """
    clean = sorted((max(0.0, float(a)), max(0.0, float(b))) for a, b in slots if float(b) > float(a) + 1e-6)
    if not clean:
        return None
    # 合并重叠或间距极小（<= 0.05s）的相邻槽位，避免槽间闪出短暂底噪
    merged: list[list[float]] = [[clean[0][0], clean[0][1]]]
    for a, b in clean[1:]:
        if a <= merged[-1][1] + 0.05:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])

    r = max(0.0, float(ramp_s))
    segs: list[tuple[float, str]] = []
    n = len(merged)
    for idx, (a, b) in enumerate(merged):
        prev_b = merged[idx - 1][1] if idx > 0 else 0.0
        nxt_a = merged[idx + 1][0] if idx + 1 < n else float("inf")
        gap_before = a - prev_b
        gap_after = nxt_a - b
        r_in = min(r, gap_before / 2.0) if idx > 0 else min(r, a)
        r_out = min(r, gap_after / 2.0) if idx + 1 < n else r

        fade_out_st = a - r_in if r_in >= 0.001 else a
        if fade_out_st > (segs[-1][0] if segs else 0.0) + 1e-6:
            segs.append((fade_out_st, "1"))
        if r_in >= 0.001:
            segs.append((a, f"(1-(t-{fade_out_st:.3f})/{r_in:.3f})"))
        segs.append((b, "0"))
        if r_out >= 0.001:
            segs.append((b + r_out, f"((t-{b:.3f})/{r_out:.3f})"))

    return _balanced_piecewise_expr(segs, "1")


def build_stereo_mix_filter(
    want: float,
    *,
    has_bgm: bool,
    has_soundbite: bool,
) -> str:
    """构造立体声混音 filtergraph（纯函数）：单声道 TTS 自动置中上混至立体声，BGM/原声保持立体声。

    单声道人声经 `aformat=channel_layouts=stereo` 恒功率上混后每声道幅度降 -3.01 dB（1/√2），
    `sidechaincompress` 默认 `link=average` 按 `(|L|+|R|)/2` 触发，需传 `level_sc=1.4142`
    补回 +3.01 dB 以对齐单声道标定的 `BGM_THRESHOLD=0.10` 闪避深度。
    独立原声段（`sb_bed`）始终旁路侧链压缩，杜绝前一段尾音 200ms 释放期误压原声首字。
    """
    sc_filter = (
        f"sidechaincompress=threshold={BGM_THRESHOLD}:ratio={BGM_RATIO}:"
        f"attack={BGM_ATTACK}:release={BGM_RELEASE}:makeup=1:level_sc=1.4142"
    )
    if has_bgm and has_soundbite:
        return (
            f"[0:a]aresample=48000,aformat=channel_layouts=stereo[bed];"
            f"[1:a]aresample=48000,aformat=channel_layouts=stereo,apad=whole_dur={want:.3f},asplit=2[sc][vo];"
            f"[bed][sc]{sc_filter}[duck];"
            f"[2:a]aresample=48000,aformat=channel_layouts=stereo[sb];"
            f"[duck][vo][sb]amix=inputs=3:duration=longest:normalize=0[out]"
        )
    if has_bgm:
        return (
            f"[0:a]aresample=48000,aformat=channel_layouts=stereo[bed];"
            f"[1:a]aresample=48000,aformat=channel_layouts=stereo,apad=whole_dur={want:.3f},asplit=2[sc][vo];"
            f"[bed][sc]{sc_filter}[duck];"
            f"[duck][vo]amix=inputs=2:duration=longest:normalize=0[out]"
        )
    if has_soundbite:
        return (
            f"[0:a]aresample=48000,aformat=channel_layouts=stereo,apad=whole_dur={want:.3f}[vo];"
            f"[1:a]aresample=48000,aformat=channel_layouts=stereo[sb];"
            f"[vo][sb]amix=inputs=2:duration=longest:normalize=0[out]"
        )
    raise ValueError("build_stereo_mix_filter 至少需要 BGM 或原声段之一")


@functools.lru_cache(maxsize=1)
def _aac_at_available() -> bool:
    """探测本机 ffmpeg 是否可跑通 macOS AudioToolbox 的 aac_at 编码器（进程内缓存）。

    2026-12-01 实测：FFmpeg 内置软件 aac 在 192k 人声瞬态上会出现约 +1.7 dB 的
    量化过冲（把 loudnorm 压在 -1.50 dBTP 的平滑波形打到 +0.16 dBTP，与 supercell 卷一
    1.89 dBTP 同源）；macOS 原生 aac_at 在同源输入上仅 +0.12 dB（-1.38 dBTP），且产出的
    mp4a / AAC-LC / 48000 / stereo 流签名与内置 aac 完全一致，不影响 assemble 拼接与 qc 包校验。
    """
    if sys.platform != "darwin":
        return False
    try:
        r = subprocess.run(
            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
             "-t", "0.1", "-c:a", "aac_at", "-b:a", "192k", "-ar", "48000",
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def final_audio_encoder_args() -> list[str]:
    """最终合成的音频编码参数：macOS 优先 aac_at 192k，其余回退内置 aac 256k。"""
    if _aac_at_available():
        return ["-c:a", "aac_at", "-b:a", "192k", "-ar", "48000"]
    return ["-c:a", "aac", "-b:a", "256k", "-ar", "48000"]


def _frame_edge(t: float) -> int:
    """成片时间 t 最近的输出帧边界序号。"""
    return math.floor(t / _fps_to_frame_time(FPS) + 0.5)


def span_frames(t0: float, t1: float) -> int:
    """成片区间 [t0, t1) 在画面轨里占几帧（D145）。

    按计划时间轴的累计边界分帧：n = B(t1) − B(t0)。相邻片段共用同一个边界，
    拼接后第 k 段的第一帧正好是 B(t0_k)，任一位置离计划不超过半帧。
    此前每段各按 `-t dur` 截，编码器把尾巴凑到整帧，平均每段多约 18.6 ms，
    单段在 1 帧容差内、守卫放行，卷三 191 段累积到片尾晚了 3.6 s。
    """
    return _frame_edge(t1) - _frame_edge(t0)


def segment_clip_frames(segments: list[dict],
                        seg_span: dict[int, tuple[float, float]]) -> list[int]:
    """每个段落切片的帧数，顺序同 `[c for s in segments for c in s["clips"]]`。

    段内按 dur(+extend) 累计推边界；末片的终点钉在本段计划终点（= 配音结束），
    段内 Σdur 与配音的差（≤ SEG_TOL）由末片吸收，不带进下一段。
    """
    out: list[int] = []
    for s in segments:
        if s["index"] not in seg_span:
            raise SystemExit(f"FAIL 段落 {s['index']} 不在成片时间轴里")
        t, end = seg_span[s["index"]]
        clips = s["clips"]
        for j, c in enumerate(clips):
            t1 = end if j == len(clips) - 1 else t + c["dur"] + c.get("extend", 0.0)
            n = span_frames(t, t1)
            if n < 1:
                raise SystemExit(
                    f"FAIL 段{s['index']} 第 {j + 1} 个片段在成片里不足 1 帧"
                    f"（{t:.3f}–{t1:.3f}s）")
            out.append(n)
            t = t1
    return out


def check_tiling(spans: list[tuple[float, float, str]], total: float) -> None:
    """画面轨是按顺序拼的，各占位必须首尾相接铺满 [0, total]，否则拼出来的位置就不是计划位置。"""
    t = 0.0
    for t0, t1, name in sorted(spans, key=lambda x: x[0]):
        if abs(t0 - t) > 1e-3:
            raise SystemExit(
                f"FAIL 画面占位不连续：{name} 计划 {t0:.3f}s 起，上一段到 {t:.3f}s 止"
                f"（差 {(t0 - t) * 1000:+.0f}ms）——画面轨顺序拼接会把它放错位置")
        t = t1
    if abs(t - total) > 1e-3:
        raise SystemExit(f"FAIL 画面占位到 {t:.3f}s 止，成片计划 {total:.3f}s")


def check_video_track(video: Path, frames: int, total: float) -> None:
    """拼完、合成前核画面轨（D145）：帧数等于分帧之和，时长与计划差 ≤ 1 帧。

    合成用 `-shortest` 按音频截尾，画面多出来的尾巴在成片里看不见，
    所以这一关只能放在 mux 之前。
    """
    ft = _fps_to_frame_time(FPS)
    if frame_count is _DEFAULT_FRAME_COUNT and duration is _DEFAULT_DURATION:
        got_n, got = _probe_cut_result(video)
    else:
        got_n = frame_count(video)
        got = duration(video)
    if got_n != frames or abs(got - total) > ft + 1e-6:
        raise SystemExit(
            f"FAIL 画面轨与计划不符：{got_n} 帧 / {got:.3f}s，"
            f"应为 {frames} 帧 / 计划 {total:.3f}s（差 {(got - total) * 1000:+.0f}ms，"
            f"容差 1 帧 {ft * 1000:.1f}ms）")


# ffmpeg setparams 滤镜接受的合法色域/色彩矩阵枚举，避免受损 VUI 的 "reserved"/"unspecified" 触发 exit 234。
_SETPARAMS_PRIMARIES = frozenset({
    "bt709", "bt470m", "bt470bg", "smpte170m", "smpte240m", "film",
    "bt2020", "smpte428", "smpte431", "smpte432", "jedec-p22",
})
_SETPARAMS_COLORSPACES = frozenset({
    "rgb", "bt709", "fcc", "bt470bg", "smpte170m", "smpte240m", "ycgco",
    "bt2020nc", "bt2020c", "smpte2085", "chroma-derived-nc", "chroma-derived-c", "ictcp",
})


def is_hdr_spec(spec: dict | None) -> bool:
    """片源是否为 HDR10 (PQ) / HLG，需要线性化 + Hable 色调映射回 BT.709。"""
    if not spec:
        return False
    return str(spec.get("color_transfer") or "").strip().lower() in HDR_TRANSFERS


def is_interlaced_spec(spec: dict | None) -> bool:
    """片源是否为隔行扫描（tt/bb/tb/bt），需要前置 bwdif 去隔行。"""
    if not spec:
        return False
    return str(spec.get("field_order") or "").strip().lower() in INTERLACED_ORDERS


def build_video_filter(
    spec: dict | None = None,
    *,
    width: int | None = None,
    height: int | None = None,
    slow: float = 1.0,
    pad: float | None = None,
    pillarbox_mode: str = "black",
) -> tuple[str, bool]:
    """构造切片视频滤镜链，返回 `(filter_str, is_complex)`（纯函数）。

    - 隔行源（`tt`/`bb`/`tb`/`bt`）前置 `bwdif=mode=send_frame:parity=auto:deint=interlaced`；
    - HDR10 / HLG（`smpte2084`/`arib-std-b67`）走线性化 + Hable 色调映射回 BT.709 限幅 `yuv420p`；
    - `pillarbox_mode="black"`（默认）：普通 `-vf` 黑边缩放填充，存量 SDR 逐行片源输出与原串逐字节一致；
    - `pillarbox_mode="blur"`：`-filter_complex` 高斯模糊背景铺底 + 原比例前景居中叠加（4:3 / 竖屏档案片源用）。
    """
    mode = str(pillarbox_mode or "black").strip().lower()
    if mode not in ("black", "blur"):
        raise SystemExit(f"FAIL video.pillarbox_mode 不支持 {pillarbox_mode!r}（仅允许 black / blur）")
    w = W if width is None else width
    h = H if height is None else height

    pre: list[str] = []
    if is_interlaced_spec(spec):
        pre.append("bwdif=mode=send_frame:parity=auto:deint=interlaced")
    if is_hdr_spec(spec):
        # 缺失或损坏 colormatrix / colorprim（unknown / reserved / unspecified）的重封装 HDR10/HLG
        # 在 zscale / setparams 会直接崩溃（exit 187 / 234）；按 BT.2100 白名单兜底后再线性化映射回 BT.709。
        trc = str((spec or {}).get("color_transfer") or "smpte2084").strip().lower()
        prim = str((spec or {}).get("color_primaries") or "").strip().lower()
        if prim not in _SETPARAMS_PRIMARIES:
            prim = "bt2020"
        space = str((spec or {}).get("color_space") or "").strip().lower()
        if space not in _SETPARAMS_COLORSPACES:
            space = "bt2020nc"
        pre.append(
            f"setparams=color_primaries={prim}:color_trc={trc}:colorspace={space},"
            "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
            "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
        )

    post: list[str] = []
    if slow > 1.0:
        post.append(f"setpts=PTS*{slow:.6f}")
    if pad is not None:
        post.append(f"tpad=stop_mode=clone:stop_duration={pad:.3f}")

    if mode == "black":
        core = (
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p"
        )
        return ",".join([*pre, core, *post]), False

    head = f"[0:v]{','.join(pre)},split=2[bg][fg];" if pre else "[0:v]split=2[bg][fg];"
    mid = (
        f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,"
        f"crop={w}:{h},gblur=sigma=24,setsar=1[bg2];"
        f"[fg]scale={w}:{h}:force_original_aspect_ratio=decrease,setsar=1[fg2];"
        f"[bg2][fg2]overlay=(W-w)/2:(H-h)/2,format=yuv420p"
    )
    tail = ("," + ",".join(post)) if post else ""
    return f"{head}{mid}{tail}[vout]", True


_PILLARBOX_TOPIC_RE = re.compile(r"^\s*(?:画幅填充|pillarbox)\s*[:：]\s*(\S+)", re.M | re.I)


def resolve_pillarbox_mode(
    episode: Path | None = None, pool: str | None = None
) -> str:
    """解析 4:3 / 竖屏画幅填充模式（期级 01-topic.md > 池级配置 > 全局配置 > 默认 black）。"""
    raw: str | None = None
    if episode is not None:
        topic = episode / "01-topic.md"
        if topic.is_file():
            m = _PILLARBOX_TOPIC_RE.search(topic.read_text(encoding="utf-8"))
            if m:
                raw = m.group(1)
    if raw is None and pool:
        by_pool = paths.conf("video.pillarbox_by_pool", {})
        if isinstance(by_pool, dict) and pool in by_pool:
            raw = str(by_pool[pool])
    if raw is None:
        raw = str(paths.conf("video.pillarbox_mode", "black"))
    mode = raw.strip().lower()
    if mode not in ("black", "blur"):
        raise SystemExit(f"FAIL 画幅填充模式不支持 {raw!r}（仅允许 black / blur）")
    return mode


def _load_source_specs() -> dict[str, dict]:
    """从 sources.json 构建 `{规范路径: 片源记录}`，供渲染查色彩/隔行规格；缺文件返回空。"""
    src_path = paths.DATA / "library" / "sources.json"
    if not src_path.is_file():
        return {}
    try:
        db = json.loads(src_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, dict] = {}
    if not isinstance(db, dict):
        return out
    for pool_recs in db.values():
        if not isinstance(pool_recs, dict):
            continue
        for rec in pool_recs.values():
            if not isinstance(rec, dict) or not rec.get("path"):
                continue
            p = Path(rec["path"])
            out[_src_cache_key(p)] = rec
            if not p.is_absolute():
                out[_src_cache_key(paths.ROOT / p)] = rec
    return out


def cut(
    clip: dict,
    dest: Path,
    slow: float = 1.0,
    *,
    frames: int,
    src_info: tuple[float, float, float] | None = None,
    video_spec: dict | None = None,
    pillarbox_mode: str = "black",
) -> None:
    """切一个片段，切前切后都校验（CLAUDE.md「截取守卫」，缺一不可）。

    ffmpeg 在请求时长超出源片剩余长度时**静默截断且不报错**，踩到就整条音画错位
    而没有任何提示。所以两头都要卡。负起点是同一类静默错：ffmpeg 的 `-ss`
    对负值按片尾倒数解释，切出完全不相干的画面，而时长复核照样通过
    （2026-08-16 审计 2-12，人工写 `画面:` 时间码的试听型路径会踩到）。

    `slow > 1`：槽位比素材长时把**声明的起点到源片末尾**这一段按比例放慢铺满
    （`take = want / slow`），用于试听型音乐段的短素材（6s 封面微动铺 17/32/11s，
    2026-09-13 三期）。放弃「素材长度不够就报错」的那条路 —— 试听段的画面就是这样
    指定的，报错只会逼写稿人换一个不相干的源。**放慢不是静止**：滑镜仍在滑，只是慢，
    不碰 2026-08-16「试听段不允许静止画面」那条裁定。上限见 MAX_SLOW。

    `frames`：输出帧数，由调用方按成片时间轴分好（`span_frames`，D145）。
    输出按帧数截（`-frames:v`），不按时长截：`-t` 会被编码器凑到整帧，逐段多出的
    零头在拼接后累积成音画错位。
    """
    src = Path(clip["source"])
    want = clip["dur"]
    # 尾帧定格延展（ok_extended 段，2026-09-07）：锚点段素材不够长时，末帧克隆
    # 补足口播时长。定格不读源片 extend 部分，守卫 1 仍只按真实素材时长卡。
    ext = round(float(clip.get("extend", 0.0)), 3)
    if slow < 1.0:
        raise SystemExit(f"FAIL 截取放慢系数小于 1（没有加速这条路径）：slow={slow}")
    take = want / slow          # 真正要从源片读的秒数

    # 守卫 0：负起点（在守卫 1 之前，连 ffprobe 都不必跑就能拦下）
    if clip["start"] < 0:
        raise SystemExit(
            f"FAIL 截取起点为负：{src.name} start={clip['start']:.3f}s。\n"
            f"     ffmpeg 的 -ss 对负值按片尾倒数解释，会切出错误画面且不报错。"
            f"检查 `画面:` 行的时间码"
        )

    # 守卫 1：切之前。放慢时卡的是 take，不是 want —— 真正的边界是「读到哪儿」。
    # 生产路径用单次 JSON ffprobe（或外层按源文件缓存的 src_info），测试若 monkeypatch
    # duration/frame_time/_video_tail_gap 则自动沿用旧三连路径。
    if src_info is not None:
        src_dur, src_ft, tail_gap = src_info
    elif (
        duration is _DEFAULT_DURATION
        and frame_time is _DEFAULT_FRAME_TIME
        and _video_tail_gap is _DEFAULT_TAIL_GAP
    ):
        src_dur, src_ft, tail_gap = _probe_source(src)
    else:
        src_dur = duration(src)
        src_ft = None
        tail_gap = None

    if clip["start"] + take > src_dur + 1e-6:
        raise SystemExit(
            f"FAIL 截取越界：{src.name}\n"
            f"     请求 {clip['start']:.3f}+{take:.3f}="
            f"{clip['start'] + take:.3f}s > 源时长 {src_dur:.3f}s"
            + (f"（槽位 {want:.3f}s 已按 {slow:.2f}× 折算）" if slow > 1.0 else "")
        )

    out_ft = _fps_to_frame_time(FPS)
    if src_ft is None:
        src_ft = frame_time(src)
    if tail_gap is None:
        tail_gap = _video_tail_gap(src, src_dur)
    # 分帧后的输出长度与 want+ext 差不到 1 帧（末片另吸收段内 ≤ SEG_TOL 的零头）
    if abs(frames * out_ft - (want + ext)) > SEG_TOL + 2 * out_ft:
        raise SystemExit(
            f"FAIL 切片帧数与时长对不上：{dest.name} 要 {want + ext:.3f}s，"
            f"分到 {frames} 帧 = {frames * out_ft:.3f}s")
    # 末帧克隆垫底，只补读到源片末尾时的三样零头，再由 -frames:v 截到恰好 frames 帧：
    # ① 分帧后比 want+ext 多要的部分；② 末帧时长不随 setpts 拉长，差一个源帧 × slow；
    # ③ 守卫 1 按容器时长卡，视频流可能比容器早结束（D144：SP05 容器 378.541 s、
    # 视频流 378.51 s，放慢 1.42× 后 ②③ 合计短 70 ms）。另留一个输出帧给帧率换算的取整。
    # 源片真不够长由守卫 1 拦，不靠垫。
    pad = (ext + max(0.0, frames * out_ft - (want + ext))
           + slow * (src_ft + tail_gap) + out_ft)
    filt, is_complex = build_video_filter(
        video_spec, slow=slow, pad=pad, pillarbox_mode=pillarbox_mode
    )
    cmd = [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
           "-ss", f"{clip['start']:.3f}"]
    if slow > 1.0:
        # 输入级 -t（放在 -i 前）：只读 take 秒，交给 setpts 拉成 want。
        # 若写成输出级 -t take，它会按**输出**时长截，放慢后正好被砍成 1/slow。
        cmd += ["-t", f"{take:.3f}"]
    cmd += ["-i", str(src), "-frames:v", str(frames), "-an", "-sn"]
    if is_complex:
        cmd += ["-filter_complex", filt, "-map", "[vout]"]
    else:
        cmd += ["-vf", filt]
    cmd += ["-r", FPS, "-c:v", "libx264", "-preset", CUT_PRESET, "-crf", CUT_CRF,
            str(dest)]
    subprocess.run(cmd, check=True, capture_output=True)

    # 守卫 2：切之后。帧数必须恰好是分到的帧数，时长与帧数差不过半帧
    if frame_count is _DEFAULT_FRAME_COUNT and duration is _DEFAULT_DURATION:
        got_n, got = _probe_cut_result(dest)
    else:
        got_n = frame_count(dest)
        got = duration(dest)
    if got_n != frames or abs(got - frames * out_ft) > out_ft / 2:
        raise SystemExit(
            f"FAIL 切后时长不符：{dest.name}\n"
            f"     要 {frames} 帧 = {frames * out_ft:.3f}s，实得 {got_n} 帧 / {got:.3f}s"
        )


def _ass_time(t: float) -> str:
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def usable_width() -> float:
    """边距之内按约定宽度算放得下多少格（一格 = 字号 FONT_SIZE 像素）。

    这是折行约定的上限，不是像素：libass 渲出来一个汉字约 46.5 px，不是 54 px（D146）。
    qc 的「字幕不超宽」按真实像素卡边距（`subtitle_metrics`），不按它。
    """
    return (W - MARGIN_LR * 2) / FONT_SIZE


def per_line() -> float:
    """折行的目标宽度，比硬上限少半格。

    这半格是留给避头尾的：收尾标点即使超出目标也要留在本行，最多多占半格。
    折行目标和硬上限分开，超宽检查才不会被这个设计内的溢出误报。
    """
    return int(usable_width()) - 0.5


# 不能出现在行首的标点（避头尾）。断在这里会让标点孤零零挂在下一行开头。
_NO_LINE_START = "，。、；：？！）」』】〉》…”’·—"
_OPENING = "（「『【〈《“‘"


def char_width(ch: str) -> float:
    """折行约定里的字符宽度，以一个汉字为 1：中文标点与 ASCII 记半格。

    这是定「一行放多少字」的约定，不是像素。2026-10-25 实测（D146）中文标点在行中
    占满一个汉字宽、大写与数字比半格宽；约定宽度对汉字偏大（1 格 = 54 px，实际约 46.5 px），
    至今的稿子都还在边距内。真实像素宽见 `subtitle_metrics.text_px`，qc 按它卡边距。
    """
    if ch in _NO_LINE_START or ch in _OPENING:
        return 0.5
    return 1.0 if ord(ch) > 0x2E80 else 0.5


def line_width(s: str) -> float:
    return sum(char_width(c) for c in s)


# 连续 ASCII 单词（含数字与所有格撇号，如 Tower / Lovers / Mind's / 250），
# 折行时优先保持整词不拆；只有单词本身超过整行宽度时才退回逐字符折断。
_ASCII_WORD = re.compile(r"[A-Za-z0-9']+")


def wrap(text: str, width: float) -> list[str]:
    """按视觉宽度折行。

    **必须自己折，不能指望 libass。** ASS 的 WrapStyle 依赖空格找断点，
    中文整句没有空格，libass 就不折——2026-07-29 实测，91 字的段落被渲成一整行
    横贯画面，两端各被切掉十几个字，而质检的「字幕不超框」还判了通过
    （它算的是「应该折成几行」，没验「实际折没折」）。
    """
    lines: list[str] = []
    cur, w = "", 0.0

    def _push_char(ch: str) -> None:
        nonlocal cur, w
        cw = char_width(ch)
        # 避头尾：收尾标点即使超宽也留在本行，不许挂到下一行开头
        if w + cw > width and ch not in _NO_LINE_START and cur:
            lines.append(cur)
            cur, w = "", 0.0
        cur += ch
        w += cw

    i, n = 0, len(text)
    while i < n:
        m = _ASCII_WORD.match(text, i)
        if m:
            tok = m.group(0)
            i = m.end()
            tw = line_width(tok)
            if w + tw <= width:
                cur += tok
                w += tw
                continue
            if tw <= width and cur:
                lines.append(cur)
                cur, w = tok, tw
                continue
            # 单个词本身超过整行宽度或当前行为空：退回逐字符折断
            for ch in tok:
                _push_char(ch)
            continue
        _push_char(text[i])
        i += 1
    if cur:
        lines.append(cur)
    return lines


# 句内可以断卡的地方，按优先级。只在单句一行放不下时才用。
_SUB_BREAK = "，、；：？！"
# 破折号也是断卡点。它在这个稿子的声音里**本来就是一个停顿**（见 skills/write-script/VOICE.md
# 「破折号做转折与补充，念的时候正好是一个停顿」），所以在这儿断卡与配音天然合拍。
#
# 2026-07-30 加的：「跟这种人相处最省心的就在这儿——你永远不用猜她那句"好啊"后面藏着什么。」
# 33.5 格，一行放不下，而句中一个逗号都没有，`_SUB_BREAK` 找不到断点只能让它折两行。
# 唯一的天然停顿就是那个破折号。
#
# **中文破折号是两个字符，必须等一对补全再断**，否则会留下孤零零一个「—」在行尾。
_DASH = "——"


_OPEN_BRACKET_BREAK = "《「『"
_CLOSE_BRACKET_BREAK = "》」』"
_ATTACH_AFTER_CLOSE = "的里上中之与和"


def _split_by_brackets(piece: str, limit: float) -> list[str]:
    """片段仍超单行上限时，兜底在书名号/引号外边界断卡，避免因缺逗号折成两行。"""
    if line_width(piece) <= limit:
        return [piece]

    # 只允许在边界外侧切：开括前（前面须有实质内容且非连续左括），闭括后（后面须有实质内容且非避行首标点或黏连虚词）
    bbreaks = [
        b for b in range(1, len(piece))
        if (
            piece[b] in _OPEN_BRACKET_BREAK
            and piece[:b].strip()
            and piece[b - 1] not in _OPENING
        ) or (
            piece[b - 1] in _CLOSE_BRACKET_BREAK
            and piece[b:].strip()
            and piece[b] not in _NO_LINE_START
            and piece[b] not in _ATTACH_AFTER_CLOSE
        )
    ]
    if not bbreaks:
        return [piece]

    out, start = [], 0
    while start < len(piece):
        if line_width(piece[start:]) <= limit:
            out.append(piece[start:])
            break
        fits = [b for b in bbreaks if b > start and line_width(piece[start:b]) <= limit]
        if fits:
            # 剩余一段就能两卡收尾时选两侧长度最均衡的断点，避免首片只剩一两个字或尾片失衡
            two_way = [b for b in fits if line_width(piece[b:]) <= limit]
            if two_way:
                b = min(two_way, key=lambda x: abs(line_width(piece[start:x]) - line_width(piece[x:])))
            else:
                b = fits[-1]
        else:
            nxt = [b for b in bbreaks if b > start]
            if not nxt:
                out.append(piece[start:])
                break
            b = nxt[0]
        out.append(piece[start:b])
        start = b
    return out


def _split_long(sent: dict) -> list[dict]:
    """单句一行放不下时，在逗号处再切，时长按字数比例分。

    合成的单位是句子，字幕的单位是「一行放得下的一段」——两者不必相同。
    2026-07-29 实测 46 张卡里有 2 张是单句就有 40 字（「在户部告白之前，当着所有人的
    面走过去，说我从很早以前就开始喜欢你了，请和我交往吧。」），一行塞不下。
    在句中断卡不影响配音，因为音频是连续的，只是字幕换一张。
    按字数比例分时长是近似，但同一句内语速本来就基本恒定，误差在几十毫秒量级。
    """
    text = sent["text"]
    limit = per_line()
    if line_width(text) <= limit:
        return [sent]

    # 断点候选：标点之后，或破折号**成对**之后。
    # 中文破折号是两个字符，断在第一个后面会在行尾留下孤零零一个「—」。
    breaks = [i + 1 for i, ch in enumerate(text)
              if ch in _SUB_BREAK or text[max(0, i - 1):i + 1] == _DASH]
    if not breaks:
        pieces = [text]
    else:
        # **贪心断行：在放得下的断点里取最远的。**
        #
        # 原先的写法是「攒够半行且遇到标点就断」，那个 0.5 的系数是个魔法数，
        # 而且它的失败方式是错的：断点不达标就整句放弃、折成两行——
        # **而折行比稍短的卡更糟**，正是这个检查项要防的东西。
        # 2026-07-30 踩的：「跟这种人相处最省心的就在这儿——你永远不用猜…」
        # 破折号处正好 15.0 格，半行门槛 15.25，差 0.25 格，于是折了两行。
        #
        # 换成贪心之后没有可调参数：能放下就继续往后，放不下就在上一个断点收。
        pieces, start = [], 0
        while start < len(text):
            fits = [b for b in breaks
                    if b > start and line_width(text[start:b]) <= limit]
            if fits:
                start, piece = fits[-1], text[start:fits[-1]]
            else:
                # 一个断点都放不下（两个标点之间就超宽），取最近的那个：
                # 宁可这一片超宽，也别把整句退回去折行
                nxt = [b for b in breaks if b > start]
                if not nxt:
                    break
                start, piece = nxt[0], text[start:nxt[0]]
            pieces.append(piece)
        if start < len(text):              # 末尾没有标点收尾时的残余
            pieces.append(text[start:])

    # 对仍超单行上限的片段（句内缺少逗号但含书名号/引号），再按括界兜底拆分
    pieces = [sub for p in pieces for sub in _split_by_brackets(p, limit)]

    if len(pieces) > 1 and line_width(pieces[-1]) < limit * 0.25 \
            and line_width(pieces[-2] + pieces[-1]) <= limit:
        pieces[-2:] = [pieces[-2] + pieces[-1]]   # 尾巴太短就并回上一片
    if len(pieces) <= 1:
        return [sent]

    total = sum(line_width(p) for p in pieces) or 1.0
    out, at = [], sent["start"]
    for p in pieces:
        d = sent["duration"] * line_width(p) / total
        out.append({"text": p, "start": round(at, 3), "duration": round(d, 3)})
        at += d
    return out


def cards(take: dict, seg_dur: float) -> list[tuple[str, float, float]]:
    """把一段拆成若干张字幕卡：(文本, 段内起点, 时长)。

    **一张卡放一行，不许折行。** 整段一张卡的时候，91 字的段落要折三行糊住半个画面。
    分卡的天然单位是句子——按句合成本来就把每句的时长单独量出来了（`sentences`），
    时间轴直接拿来用，与配音严丝合缝，不需要估算。

    短句合并：连着的短句只要合起来还能塞进一行就并成一张卡，
    否则「对。」「你没听错。」这种四五个字的句子会一闪一张，反而更花。
    """
    sents = take.get("sentences")
    if not sents:                      # 旧 manifest 没这个字段，退回整段一张卡
        return [(take["text"], 0.0, seg_dur)]

    sents = [x for s in sents for x in _split_long(s)]
    out: list[tuple[str, float, float]] = []
    buf, buf_start, buf_end = "", None, None
    for s in sents:
        merged = buf + s["text"]
        if buf and line_width(merged) > per_line():
            out.append((buf, buf_start, buf_end - buf_start))
            buf, buf_start = "", None
        if buf_start is None:
            buf_start = s["start"]
        buf += s["text"]
        buf_end = s["start"] + s["duration"]
    if buf:
        # 最后一张卡挂到段末，别在段尾留一小段没字幕的空档
        out.append((buf, buf_start, max(buf_end, seg_dur) - buf_start))
    return out


def _ass_escape(text: str) -> str:
    r"""ASS 正文转义（2026-08-16 审计 2-24；二次审计 §6-3 补反斜杠）：
    `{...}` 是 override 标签块的语法，稿件文本带着花括号会被 libass 当标签
    整段吃掉——字幕内容凭空消失且不报错；换行会拆坏 Dialogue 行结构；
    `\N`/`\h` 在花括号**外**同样是标签（折行/硬空格），字面反斜杠进稿件
    会被吃成折行或丢字。花括号与反斜杠都换成全角同形字符，换行压成空格——
    全角替换在中文语境里视觉几乎无差，且和花括号同一条取舍。"""
    return (text.replace("\\", "＼")
                .replace("{", "｛").replace("}", "｝")
                .replace("\r", " ").replace("\n", " "))


# D132 字幕显示替换表（2026-10-23 supercell 二期）：配音要中文数字与罗马字（TTS 读得准），
# 字幕要阿拉伯数字与日文原名（观众看得快）。字幕取自 manifest 的句子原文，改稿件会让 tts
# 判「文本变了」整段重配——所以只在上屏这一层换，配音与台词哈希都不动。
# 键必须原样出现在某张字幕的句子里：一个都没命中的键当场报——拼错的键静默不生效，
# 观众看到的还是旧写法，正是要防的。
SUBTITLE_MAP = "02-subtitles.json"


def load_subtitle_map(episode: Path) -> dict[str, str]:
    """读本期 `02-subtitles.json`（{原文: 上屏写法}，`_` 开头的键是注释）。没有文件 = 空表。"""
    p = episode / SUBTITLE_MAP
    if not p.exists():
        return {}
    raw = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SystemExit(f"FAIL {SUBTITLE_MAP} 必须是 {{原文: 上屏写法}} 对象")
    table = {k: v for k, v in raw.items() if not k.startswith("_")}
    bad = [k for k, v in table.items() if not k or not isinstance(v, str) or not v.strip()]
    if bad:
        raise SystemExit(f"FAIL {SUBTITLE_MAP} 有空键或空值：{bad[:8]}")
    return table


def apply_subtitle_map(audio: list[dict], table: dict[str, str]) -> list[dict]:
    """返回替换过上屏文本的 manifest 段副本（原 manifest 不动）。

    一遍扫描、长键优先：替换结果不再参与匹配，`十一` 不会把已换好的值再换一次。
    命中按真正上屏的单位算（有 `sentences` 就按句）——跨句的键整段文本里找得到、
    上屏时却换不到，必须算没命中。
    """
    if not table:
        return audio
    pat = re.compile("|".join(re.escape(k) for k in sorted(table, key=len, reverse=True)))
    hit: set[str] = set()

    def sub(text: str) -> str:
        def one(m: re.Match) -> str:
            hit.add(m.group(0))
            return table[m.group(0)]
        return pat.sub(one, text)

    out = []
    for a in audio:
        b = dict(a)
        if a.get("sentences"):
            b["sentences"] = [dict(s, text=sub(s["text"])) for s in a["sentences"]]
            b["text"] = pat.sub(lambda m: table[m.group(0)], a["text"])
        else:
            b["text"] = sub(a["text"])
        out.append(b)
    miss = [k for k in table if k not in hit]
    if miss:
        raise SystemExit(
            f"FAIL {SUBTITLE_MAP} 有 {len(miss)} 个键在字幕句子里找不到（拼错，或跨了句）：{miss[:8]}")
    return out


@dataclass(frozen=True)
class SubtitleCardInfo:
    """单张上屏字幕卡的折行与宽度实测快照（供 render / qc / check_script 共用）。"""

    card_id: str
    text: str
    lines: list[str]
    grid_width: float
    line_px: list[float]


@dataclass(frozen=True)
class SubtitleReport:
    """字幕四项检查的共享结果。"""

    cards: list[SubtitleCardInfo]
    empty: list[str]
    too_wide: list[tuple[str, int]]
    multi: list[SubtitleCardInfo]
    too_tall: list[tuple[str, int]]
    cap_px: int
    max_lines: int
    widest_px: float
    tallest: int


def inspect_subtitles(
    items: list[tuple[str, dict, dict]],
    *,
    check_px: bool = True,
    measure_px: Callable[[str], float] | None = None,
    margin_v: int | None = None,
) -> SubtitleReport:
    """对即将上屏的字幕卡执行统一版式检查：空段 / 像素超宽 / 折行 / 超高。

    `items` = [(前缀, 段落, manifest 段)]，由 `render.verify_subtitles`、`qc._subtitle_checks`
    与 `check_script` 共用同一份分卡、折行与超宽判据，避免三处各写各的而漂移。
    """
    from . import subtitle_metrics as sm

    cap = sm.max_px()
    eff_margin_v = int(MARGIN_V) if margin_v is None else int(margin_v)
    max_lines = max(1, int((H - eff_margin_v * 2) // (FONT_SIZE * 1.2)))
    px_fn = measure_px if measure_px is not None else (sm.text_px if check_px else None)
    target_w = per_line()

    empty: list[str] = []
    card_infos: list[SubtitleCardInfo] = []
    too_wide: list[tuple[str, int]] = []
    multi: list[SubtitleCardInfo] = []
    too_tall: list[tuple[str, int]] = []
    widest = 0.0
    tallest = 0

    for pre, s, a in items:
        seg_id = f"{pre}{s['index']}"
        seg_text = s["text"] if s.get("text") is not None else (a.get("text") or "")
        if not str(seg_text).strip():
            empty.append(seg_id)
        raw_dur = s.get("duration") if s.get("duration") is not None else a.get("duration")
        dur = float(1.0 if raw_dur is None else raw_dur)
        for j, (card, _, _) in enumerate(cards(a, dur)):
            cid = f"{seg_id}-{j + 1}"
            stripped = card.strip()
            if not stripped:
                if seg_id not in empty:
                    empty.append(cid)
                continue
            ls = wrap(stripped, target_w)
            ws = [px_fn(x) for x in ls] if px_fn is not None else []
            info = SubtitleCardInfo(
                card_id=cid,
                text=stripped,
                lines=ls,
                grid_width=line_width(stripped),
                line_px=ws,
            )
            card_infos.append(info)
            if ws:
                mx = max(ws)
                widest = max(widest, mx)
                if mx > cap:
                    too_wide.append((cid, round(mx)))
            tallest = max(tallest, len(ls))
            if len(ls) > max_lines:
                too_tall.append((cid, len(ls)))
            if len(ls) > 1 or any(w > cap for w in ws):
                multi.append(info)

    return SubtitleReport(
        cards=card_infos,
        empty=empty,
        too_wide=too_wide,
        multi=multi,
        too_tall=too_tall,
        cap_px=cap,
        max_lines=max_lines,
        widest_px=widest,
        tallest=tallest,
    )


def verify_subtitles(
    segments: list[dict],
    audio: list[dict],
    *,
    measure_px: Callable[[str], float] | None = None,
    margin_v: int | None = None,
) -> SubtitleReport:
    """渲染入口的 0 秒 fail-fast 字幕门禁（D171）：切片与 ffmpeg 编码前拦截空段/超宽/折行。"""
    rep = inspect_subtitles(
        [("", s, a) for s, a in zip(segments, audio)],
        check_px=True,
        measure_px=measure_px,
        margin_v=margin_v,
    )
    if not (rep.empty or rep.too_wide or rep.multi or rep.too_tall):
        return rep

    lines = ["FAIL 字幕预检未通过（切片前拦截，避免空跑渲染）："]
    if rep.empty:
        lines.append(f"  [字幕无空段] 空段/空卡：{'、'.join(rep.empty[:10])}")
    if rep.too_wide:
        lines.append(
            f"  [字幕不超宽] {len(rep.too_wide)} 张卡单行超出 {rep.cap_px} px："
            + "、".join(f"{cid}({px}px)" for cid, px in rep.too_wide[:8])
        )
    if rep.too_tall:
        lines.append(f"  [字幕不超高] 最多 {rep.tallest} 行 > 上限 {rep.max_lines}：{rep.too_tall[:8]}")
    if rep.multi:
        lines.append(
            f"  [字幕每卡一行] {len(rep.multi)} 张卡折行或超宽"
            f"（折行目标 {per_line():g} 格，像素上限 {rep.cap_px} px）："
        )
        for c in rep.multi[:20]:
            if len(c.lines) > 1:
                px_note = f"，最宽行 {round(max(c.line_px))} px / 上限 {rep.cap_px} px" if c.line_px else ""
                lines.append(
                    f"    - {c.card_id}：折成 {len(c.lines)} 行"
                    f"（宽 {c.grid_width:g} 格 > {per_line():g} 格{px_note}）：「{c.text}」"
                )
            else:
                lines.append(
                    f"    - {c.card_id}：单行超宽"
                    f"（实测 {round(max(c.line_px))} px > 上限 {rep.cap_px} px，约定宽 {c.grid_width:g} 格）：「{c.text}」"
                )
        if len(rep.multi) > 20:
            lines.append(f"    ... 另有 {len(rep.multi) - 20} 张未展开")
    lines.append("     修法：在超格长子句内加逗号/破折号断卡，或调整 02-subtitles.json 上屏写法后再渲染。")
    raise SystemExit("\n".join(lines))


_BG_BOX_TOPIC_RE = re.compile(r"^\s*(?:字幕底框|subtitle_bg_box)\s*[:：]\s*(\S+)", re.M | re.I)
_MARGIN_V_TOPIC_RE = re.compile(r"^\s*(?:字幕下边距|subtitle_margin_v)\s*[:：]\s*(\S+)", re.M | re.I)


def _parse_bool_flag(raw: object, field: str) -> bool:
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in ("true", "1", "yes", "on", "开", "开启"):
        return True
    if s in ("false", "0", "no", "off", "关", "关闭"):
        return False
    raise SystemExit(f"FAIL {field} 不支持 {raw!r}（仅允许 开/关 或 true/false）")


def resolve_subtitle_style(
    episode: Path | None = None, pool: str | None = None
) -> dict[str, object]:
    """解析硬字幕避让样式（期级 01-topic.md > 池级配置 > 全局配置 > 默认关闭）。

    默认 `bg_box=False`、`margin_v=MARGIN_V`，保证存量动漫成片 vo.ass 逐字节不变。
    """
    bg_box_raw: object = None
    margin_v_raw: object = None
    if episode is not None:
        topic = episode / "01-topic.md"
        if topic.is_file():
            text = topic.read_text(encoding="utf-8")
            if m := _BG_BOX_TOPIC_RE.search(text):
                bg_box_raw = m.group(1)
            if m := _MARGIN_V_TOPIC_RE.search(text):
                margin_v_raw = m.group(1)

    if bg_box_raw is None and pool:
        by_pool = paths.conf("subtitle.bg_box_by_pool", {})
        if isinstance(by_pool, dict) and pool in by_pool:
            bg_box_raw = by_pool[pool]
    if bg_box_raw is None:
        bg_box_raw = paths.conf("subtitle.bg_box", False)
    bg_box = _parse_bool_flag(bg_box_raw, "subtitle.bg_box")

    if margin_v_raw is None and pool:
        mv_by_pool = paths.conf("subtitle.margin_v_by_pool", {})
        if isinstance(mv_by_pool, dict) and pool in mv_by_pool:
            margin_v_raw = mv_by_pool[pool]
    if margin_v_raw is None:
        margin_v = int(MARGIN_V)
    else:
        try:
            margin_v = int(str(margin_v_raw).strip())
        except (TypeError, ValueError) as exc:
            raise SystemExit(f"FAIL subtitle.margin_v 必须是正整数，收到 {margin_v_raw!r}") from exc
        if margin_v < 0:
            raise SystemExit(f"FAIL subtitle.margin_v 必须为非负整数，收到 {margin_v_raw!r}")
    return {"bg_box": bg_box, "margin_v": margin_v}


def subtitle_style_line(
    name: str = "VO", *, bg_box: bool = False, margin_v: int | None = None
) -> str:
    """生成单行 ASS Style 定义（纯函数）。

    - `bg_box=False`（默认）：`BorderStyle=1,Outline=3,Shadow=1`，与既有 `VO`/`SRC` 样式逐字节一致；
    - `bg_box=True`：`BorderStyle=3,Outline=8,Shadow=0` + 半透明黑底框 `&H66000000`，遮挡源片自带硬字幕。
    """
    mv = int(MARGIN_V) if margin_v is None else int(margin_v)
    if bg_box:
        return (
            f"Style: {name},{FONT},{FONT_SIZE},&H00FFFFFF,&H66000000,&H66000000,"
            f"0,0,0,0,100,100,0,0,3,8,0,2,{MARGIN_LR},{MARGIN_LR},{mv},1"
        )
    return (
        f"Style: {name},{FONT},{FONT_SIZE},&H00FFFFFF,&H00000000,&H80000000,"
        f"0,0,0,0,100,100,0,0,1,3,1,2,{MARGIN_LR},{MARGIN_LR},{mv},1"
    )


def build_ass(segments: list[dict], audio: list[dict], dest: Path,
              starts: dict[int, float] | None = None,
              extra: list[tuple[float, float, str]] | None = None,
              hud: tuple[str, list[str]] | None = None,
              *,
              bg_box: bool = False,
              margin_v: int | None = None) -> Path:
    """口播原文按句上屏。时间轴取自配音每句的真实时长，天然严丝合缝。

    试听型的段落起点带音乐段偏移（`starts`：段落号 → 成片起点）；
    `starts` 为 None 时段落连续累计（普通期，行为不变）。
    `extra`（D86）：试看块的原片台词（成片起、止、文本），用 `SRC` 样式上屏；
    `hud`：方案 C 章节顶栏 `(样式行, 事件行)`；None = 不加，vo.ass 逐字节不变。
    `bg_box` / `margin_v`：硬字幕避让底框（ASS `BorderStyle=3`）与下边距覆盖；默认关闭，vo.ass 逐字节不变。

    用 ASS 而不是 SRT：SRT 没有样式，字号边距要在滤镜里另外传，
    而 `force_style` 对中文字体名的转义在不同 ffmpeg 构建上表现不一致。
    """
    vo_style = subtitle_style_line("VO", bg_box=bg_box, margin_v=margin_v)
    src_style = (subtitle_style_line("SRC", bg_box=bg_box, margin_v=margin_v) + "\n") if extra else ""
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
{vo_style}
{src_style}{hud[0] if hud else ""}
[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""
    lines, t = [], 0.0
    for s, a in zip(segments, audio):
        if starts is not None:
            t = starts.get(s["index"], t)
        for card, start, dur in cards(a, s["duration"]):
            if not card.strip():
                raise SystemExit(
                    f"FAIL 段落 {s['index']} 有一张空字幕卡——空内容报错，"
                    f"不静默渲一张空卡（qc 的「字幕无空段」查的是段落文本，"
                    f"这里的守卫兜分卡后的空片）")
            body = r"\N".join(wrap(_ass_escape(card.strip()), per_line()))
            lines.append(
                f"Dialogue: 0,{_ass_time(t + start)},{_ass_time(t + start + dur)},"
                f"VO,,0,0,0,,{body}"
            )
        t += s["duration"]
    for start, end, text in extra or []:
        if not text.strip():
            continue
        body = r"\N".join(wrap(_ass_escape(text.strip()), per_line()))
        lines.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},SRC,,0,0,0,,{body}")
    if hud:
        lines.extend(hud[1])
    dest.write_text(head + "\n".join(lines) + "\n", encoding="utf-8")
    return dest


def _extract_loudnorm_json(stderr: str) -> dict:
    """从 `loudnorm=...:print_format=json` 的 stderr 提取测量 JSON。

    纯函数，好测。委托 `ffmpeg_env.extract_loudnorm_json` 按含 `input_i` 键的独立块定位，
    免疫前后普通日志/警告中出现其他花括号的干扰。
    """
    doc = ffmpeg_env.extract_loudnorm_json(
        stderr,
        required_keys=ffmpeg_env.LOUDNORM_REQUIRED_KEYS | {"target_offset"},
    )
    if doc is None:
        raise SystemExit("FAIL loudnorm 测量输出里没有 JSON")
    return doc


def _measure_loudnorm(path: Path) -> dict:
    """两遍归一的第一遍：量整条音频的 input_i/input_tp/input_lra/thresh/offset。

    为什么两遍（2026-08-16 改，试听型实测踩的坑）：loudnorm 单次调用是
    **动态模式**（逐帧增益），音乐响的时段把增益压低后，紧随其后的旁白段被
    连带压掉——实测段落 8 人声 -13.3 dBFS vs 段落 1 -8.2，差 5dB，而两段
    TTS 原始电平几乎相同。普通期音乐全程平铺没触发；试听型前景/natural
    大音量音乐 + 旁白交替必踩。第二遍用测到的值做**线性增益**重放
    （linear=true），段落间相对响度与混音时完全一致。
    """
    cmd = [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-loglevel", "info",
           "-i", str(path),
           "-af", f"loudnorm=I={LUFS}:TP={TRUE_PEAK}:LRA={LRA}:print_format=json",
           "-f", "null", "-"]
    r = subprocess.run(cmd, capture_output=True, text=True, check=True)
    m = _extract_loudnorm_json(r.stderr)
    return {k: m[k] for k in ("input_i", "input_tp", "input_lra",
                              "input_thresh", "target_offset")}


def _outro_start(starts: list[float], total: float) -> float | None:
    """结尾曲从哪一秒切入。返回 None 表示这条片子太短，不值得换曲。

    卡段落边界，不卡固定秒数——BGM 在句子中间换掉会很突兀。
    取「离片尾还有 ≥ BGM_OUTRO_MIN 秒」的最后一个段落起点。
    """
    ok = [s for s in starts if total - s >= BGM_OUTRO_MIN]
    return max(ok) if ok else None


BODY_ENTRY = re.compile(r"^\s*BGM正文切入点\s*[:：]\s*([\d.]+)\s*秒", re.M)


def _body_entry_delay(episode: Path) -> float:
    """`01-topic.md` 的 `BGM正文切入点: N秒` → 正文 BGM 从第 N 秒才开始（前面留静音，给片头曲/开场让位）。

    没写就是 0（BGM 从片头就铺）。写了但格式不对直接报错——静默退回 0 是
    「写错了却不报」，等于让人以为配了实际没配。
    """
    topic = episode / "01-topic.md"
    if not topic.exists():
        return 0.0
    text = topic.read_text(encoding="utf-8")
    m = BODY_ENTRY.search(text)
    if m:
        return float(m.group(1))
    if "BGM正文切入点" in text:
        raise SystemExit("FAIL `BGM正文切入点` 格式不对，应为 `BGM正文切入点: 36秒`")
    return 0.0


BGM_MID_ENTRY = re.compile(r"^\s*BGM中段切入点\s*[:：]\s*([\d.]+)\s*秒", re.M)
BGM_OUTRO_ENTRY = re.compile(r"^\s*BGM结尾切入点\s*[:：]\s*([\d.]+)\s*秒", re.M)


# `BGM:` 列表解析在 bgm.py（D89：check_script 也要读，它不能 import render）；名字照旧导出，既有调用方不改
from .bgm import BGM_ITEM, BGM_ITEM_AT, BGM_ITEM_OFFSET, BGM_LIST_HEAD  # noqa: E402,F401
from .bgm import topic_bgm_list as _bgm_list  # noqa: E402


def _seg_entry(episode: Path, slot: str, pattern: re.Pattern) -> float | None:
    """读 `BGM{slot}切入点: N秒`。写了但格式不对直接报错，不静默退回。"""
    topic = episode / "01-topic.md"
    if not topic.exists():
        return None
    text = topic.read_text(encoding="utf-8")
    m = pattern.search(text)
    if m:
        return float(m.group(1))
    if f"BGM{slot}切入点" in text:
        raise SystemExit(f"FAIL `BGM{slot}切入点` 格式不对，应为 `BGM{slot}切入点: N秒`")
    return None


def _bgm_plan(episode: Path, total: float, starts: list[float]) -> list[tuple[dict, float, float]] | None:
    """拼 BGM 段序列 [(曲目记录, 绝对起点, 曲内偏移)]。起点显式或自动接上一首结尾。

    没配曲目表返回 None（渲染无 BGM 版，允许状态）。`BGM:` 列表优先，
    没有就退回命名槽位。

    配了 BGM 却读不到 `番:` 字段 → 报错，不静默渲无 BGM 版（2026-08-16
    审计 2-11）。「没配曲库不拦渲染」指的是允许不配 BGM；配了却被静默丢弃
    是「写错了却不报」，与试听型路径（`_maybe_music_plan`）同一口径。
    """
    seq = _bgm_list(episode)
    anime = bgm.anime_of(episode)
    if not anime:
        if seq or bgm.episode_choice(episode, "正文"):
            raise SystemExit(
                "FAIL 01-topic.md 配了 BGM（`BGM:` 列表或 `BGM正文`）但读不到"
                " `番: ` 字段，渲染会静默丢掉全部 BGM。补 `番: <番名>` 再跑")
        return None
    # 跨番/企划池（2026-09-06）：曲库回查顺序 = 番字段（可为企划名，如 EGOIST）
    # 在前 + 素材番剧在后。单番期池长 1，与旧版行为一致。
    pools = list(dict.fromkeys([anime] + bgm.animes_of(episode)))

    if seq is not None:
        plan: list[tuple[dict, float, float]] = []
        for name, at, offset in seq:
            rec = bgm.resolve(pools, "列表", name)
            if not 0 <= offset < rec["dur"]:
                raise SystemExit(
                    f"FAIL BGM「{name}」曲内偏移 {offset:g}s 越界（曲长 {rec['dur']:g}s）")
            if at is None:
                # 自动接棒点 = 上一首起点 + 上一首有效曲长（曲内偏移要吃掉片头）
                at = plan[-1][1] + (plan[-1][0]["dur"] - plan[-1][2]) if plan else 0.0
            plan.append((rec, at, offset))
        return plan

    body = bgm.resolve(pools, "正文", bgm.episode_choice(episode, "正文"))
    if not body:
        return None
    plan = [(body, _body_entry_delay(episode), 0.0)]
    mid = bgm.episode_choice(episode, "中段")
    if mid:
        c1 = _seg_entry(episode, "中段", BGM_MID_ENTRY)
        if c1 is None:
            raise SystemExit("FAIL 有 `BGM中段` 就必须写 `BGM中段切入点: N秒`")
        plan.append((bgm.resolve(pools, "中段", mid), c1, 0.0))
    outro = bgm.episode_choice(episode, "结尾")
    if outro:
        c2 = _seg_entry(episode, "结尾", BGM_OUTRO_ENTRY)
        if c2 is None:
            c2 = _outro_start(starts, total)
        if c2 is not None:
            plan.append((bgm.resolve(pools, "结尾", outro), c2, 0.0))
    return plan


def _bgm_layout(plan: list[tuple[dict, float, float]], total: float) -> tuple[list[float], list[int]]:
    """每段的循环输入长度 + 各 run 的首段下标。纯函数，好测。

    - 曲内偏移 o：从曲内第 o 秒放起，有效曲长 = dur - o，接棒/交叉/停顿判定全用它。
    - 非末段、后一段起点 ≤ 本段自然结尾 → 交叉，长度 = 距后一段 + XFADE。
    - 非末段、后一段起点 > 本段自然结尾 → 停顿，长度 = 有效曲长（放一遍即止）。
    - 末段 → 铺到片尾，长度 = total - 起点。
    run = 连续可交叉的一段链；run 与 run 之间有停顿，靠 adelay 各自定位、amix 合并。
    """
    n = len(plan)
    lens: list[float] = []
    run_starts: list[int] = []
    for i, (rec, s, o) in enumerate(plan):
        d = rec["dur"] - o
        if i == n - 1:
            lens.append(total - s)
        elif plan[i + 1][1] <= s + d:
            lens.append(plan[i + 1][1] - s + BGM_XFADE)
        else:
            lens.append(d)
        if i == 0 or plan[i][1] > plan[i - 1][1] + (plan[i - 1][0]["dur"] - plan[i - 1][2]):
            run_starts.append(i)
    return lens, run_starts


def _bgm_bed(
    plan: list[tuple[dict, float, float]] | None,
    total: float,
    work: Path,
    *,
    mute_slots: list[tuple[float, float]] | None = None,
) -> Path | None:
    """铺 BGM 垫底轨：`01-topic.md` 的 BGM 序列逐首拼接，全长 `total` 秒（立体声 48kHz）。

    `plan` 由 run() 入口的 `_bgm_plan` 解析（配置前置校验，切片前就把曲名/
    文件/响度的错报掉）；这里只执行。每首从自己的起点播放：
    - 后一首起点 ≤ 前一首自然结尾 → acrossfade 交叉（qsin，功率恒定），
      前一首多播 XFADE 秒供重叠。
    - 后一首起点 > 前一首自然结尾 → 停顿（前一首放完即止，间隙留白）。
    最后一首循环/裁剪铺到片尾。
    `mute_slots`：独立 `## 原声段` 槽位列表，槽前淡出、槽内严格静音让路、槽后恢复。

    没配曲目表（plan 为 None）就返回 None，渲染出无 BGM 版——这是允许的状态，不报错。
    曲内偏移 o > 0 时输入加 `-ss o` 从曲内第 o 秒放起（跳片头引子）。
    """
    if not plan:
        return None

    for i, (rec, s, o) in enumerate(plan):
        if s < 0 or s >= total - BGM_FADE:
            raise SystemExit(
                f"FAIL 第 {i + 1} 首 BGM 起点 {s:g}s 越界，须在 "
                f"[0, {total - BGM_FADE:.0f})（太晚会盖掉片尾淡出）")
        if i and s <= plan[i - 1][1]:
            raise SystemExit(
                f"FAIL BGM 起点必须严格递增：第 {i + 1} 首 {s:g}s 不晚于"
                f" 第 {i} 首 {plan[i - 1][1]:g}s")

    def gain(rec: dict) -> str:
        return f"{BGM_TARGET_LUFS - rec['lufs']:.2f}dB"

    lens, run_starts = _bgm_layout(plan, total)
    for i, (rec, s, o) in enumerate(plan):
        if o and rec["dur"] - o < lens[i]:
            raise SystemExit(
                f"FAIL 第 {i + 1} 首 BGM 从曲内 {o:g}s 放起只剩 {rec['dur'] - o:.1f}s，"
                f"不够铺 {lens[i]:.1f}s。`-ss` 与 `-stream_loop` 的回绕组合没实测过，"
                "不许静默绕——把起点后移、缩短偏移或换更长的曲")
    start_run = set(run_starts)
    bed = work / "bgm.wav"
    fades = (f"afade=t=in:st={plan[0][1]:.3f}:d={BGM_FADE},"
             f"afade=t=out:st={max(0.0, total - BGM_FADE):.3f}:d={BGM_FADE}")
    mute_expr = build_bgm_mute_expr(mute_slots or [])
    # asetnsamples=n=512 将 frame 粒度收紧到 ~10.7ms（48kHz），消除槽口前 ~50ms 帧级残留
    tail_fx = f"{fades},asetnsamples=n=512,volume='{mute_expr}':eval=frame" if mute_expr else fades

    inputs, fg = [], []
    for i, (rec, s, o) in enumerate(plan):
        inputs += ["-stream_loop", "-1"]
        if o:
            # 输入级 seek 跳片头引子。gain 仍按全曲实测 lufs 算：跳过的引子比全曲
            # 安静时实际响度略高于表值，归一后 BGM 略偏小——偏小是安全方向
            # （压过口播才是事故），不单独重测。
            inputs += ["-ss", f"{o:.3f}"]
        inputs += ["-t", f"{lens[i]:.3f}", "-i", str(rec["path"])]
        v = f"aresample=48000,aformat=channel_layouts=stereo,volume={gain(rec)}"
        if i in start_run and s > 0:
            v += f",adelay={int(round(s * 1000))}:all=1"
        fg.append(f"[{i}:a]{v}[s{i}];")

    # 每个 run 内部 acrossfade 串成一条链；run 与 run 之间不重叠（有停顿），amix 合并。
    labels, i = [], 0
    while i < len(plan):
        j = i
        while (j + 1 < len(plan)
               and plan[j + 1][1] <= plan[j][1] + (plan[j][0]["dur"] - plan[j][2])):
            j += 1
        if j == i:
            labels.append(f"[s{i}]")
        else:
            cur = f"[s{i}]"
            for k in range(i, j):
                out = f"[x{k}]"
                # 曲线用 qsin（四分之一正弦）不用默认的 tri。两首不同的曲子互不相关，
                # 功率相加而不是幅度相加：线性交叉走到中点时两边各剩半幅，
                # 合成功率只有 √(0.5²+0.5²)=0.707，听感上是个坑。实测 tri 掉 4–5dB。
                # qsin 满足 sin²+cos²=1，不相关信号的功率全程恒定。
                fg.append(f"{cur}[s{k + 1}]acrossfade=d={BGM_XFADE}:"
                          f"c1=qsin:c2=qsin{out};")
                cur = out
            labels.append(cur)
        i = j + 1

    if len(labels) == 1:
        fg.append(f"{labels[0]}{tail_fx}[out]")
    else:
        fg.append("".join(labels)
                  + f"amix=inputs={len(labels)}:duration=longest:normalize=0,"
                  + f"{tail_fx}[out]")

    cmd = [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
           *inputs, "-filter_complex", "".join(fg),
           "-map", "[out]", "-ac", "2", "-ar", "48000",
           "-c:a", "pcm_s16le", str(bed)]
    subprocess.run(cmd, check=True, capture_output=True)

    print("  BGM  " + " → ".join(
        f"{rec['name']}（{s:.0f}s 起{f' 曲内+{o:g}s' if o else ''}）" for rec, s, o in plan))
    return bed


# 前景↔BGM 音量切换的斜坡秒数。阶跃切换会「登」；0.5s 对听感平滑且
# 短到不影响任何语义边界（段落/音乐段边界都远大于 0.5s）。
VOL_RAMP = 0.5


def _runs(events: list[dict]) -> list[list[dict]]:
    """把「曲目内位置连续」的事件合并成一个 run。

    连续 = 前一事件 t1 与后一事件 t0 相同（同一音轨继续播放，只是音量状态
    变化）**且成片位置也连续**。run 内用音量表达式做斜坡过渡（审查 F2：
    各事件独立成段再做淡入淡出会在交界处剪出 V 形断口，违反「不重新切
    一份音频」）。

    成片连续性必须显式判（2026-09-08 皮套囚徒期实测）：自然收尾事件的
    曲目内位置接前景块（M2 94s 续播），但成片位置在最后一个段落之后
    （503s），与前景块的成片位置（96s）隔几百秒——只判曲目连续会把
    230s 收尾错摆到前景块后面，音乐床比成片短一半（不变量 4.5 拦下）。
    第一期 M6 前景→收尾两处都连续，补判后行为不变。
    """
    runs: list[list[dict]] = []
    for ev in events:
        if runs:
            prev = runs[-1][-1]
            track_cont = abs(prev["t1"] - ev["t0"]) < 1e-6
            # 缺 at 的是合成事件（测试），走旧的纯曲目连续判定；
            # 生产事件必带 at（build_timeline 写入）
            out_cont = (prev.get("at") is None or ev.get("at") is None
                        or abs(prev["at"] + (prev["t1"] - prev["t0"]) - ev["at"]) < 1e-6)
            if track_cont and out_cont:
                runs[-1].append(ev)
                continue
        runs.append([ev])
    return runs


def _vol_expr(events: list[dict], lufs: float) -> str:
    """run 内音量表达式：每事件一个目标增益，切换处 VOL_RAMP 秒线性斜坡。

    **表达式必须用线性域，不能用 dB 值。** volume 滤镜的 dB 后缀只对字面量
    有效（volume=-4.00dB 是 -4dB），放进表达式（volume='if(...)dB'）直接解析
    报错，而裸数字（volume='-4.00'）被当成**线性倍率**——-4.00 是 4 倍放大、
    相位反转，-15.90 比 -4.00 响得多，前景/BGM 关系完全反转（2026-08-16
    二轮审查实测：BGM 平台比前景响 8dB、整床响 20-36dB）。
    所以这里把每个平台的 dB 增益预算为线性常量 pow(10, dB/20)，斜坡在
    线性值之间插值（对音量来说线性插值就是对数域的 dB 斜坡，听感平滑）。
    """
    targets = [(ev["t1"] - ev["t0"],
                10 ** ((BGM_TARGET_LUFS - lufs if ev["vol"] == "bgm"
                        else FOREGROUND_LUFS - lufs) / 20))
               for ev in events]
    if len(targets) == 1:
        return f"{targets[0][1]:.4f}"
    parts, t, closes = [], 0.0, 0
    for i in range(len(targets) - 1):
        dur, g = targets[i]
        ng = targets[i + 1][1]
        switch = t + dur
        parts.append(f"if(lt(t,{switch:.3f}),{g:.4f},"
                     f"if(lt(t,{switch + VOL_RAMP:.3f}),"
                     f"{g:.4f}+({ng:.4f}-{g:.4f})*(t-{switch:.3f})/{VOL_RAMP:.2f},")
        t = switch  # 斜坡占用下一段开头，不延长时间轴
        closes += 2
    return "".join(parts) + f"{targets[-1][1]:.4f}" + ")" * closes


def _probe_audio_stream(src: Path, audio_stream: str) -> tuple[bool, int | None]:
    """探测源片指定音轨是否存在并返回实际声道数。"""
    p = subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-select_streams", audio_stream,
         "-show_entries", "stream=codec_type,channels", "-of", "json", str(src)],
        capture_output=True, text=True, check=True,
    )
    try:
        streams = json.loads(p.stdout).get("streams") or []
    except ValueError:
        return False, None
    if not streams:
        return False, None
    ch_raw = streams[0].get("channels")
    try:
        ch = int(ch_raw) if ch_raw is not None else None
    except (TypeError, ValueError):
        ch = None
    return True, ch


def _extract_source_audio_slices(
    blocks: list[dict],
    episode: Path | None,
    work: Path,
    *,
    start_idx: int = 0,
) -> tuple[list[str], list[str], list[str], int]:
    """抽取 `## 原声段` 与 `## 音乐段` 音画同源块的源片原声切片并构造立体声滤镜段。"""
    inputs: list[str] = []
    fg: list[str] = []
    labels: list[str] = []
    n = start_idx
    for b in blocks:
        av = b.get("avsync")
        if not av:
            continue
        is_sb = b.get("kind") == "soundbite"
        kind_name = "原声段" if is_sb else "音乐段"
        if episode is None:
            raise SystemExit(f"FAIL {kind_name}需要 episode 解析源片路径（内部调用错误）")
        if _source_path is _DEFAULT_SOURCE_PATH:
            src, rec = _source_record(episode, av)
        else:
            src, rec = _source_path(episode, av), {}
        t0, dur, at = b["t0"], b["dur"], b["start"]
        # 切前守卫（E11 同口径）：ffmpeg 对超界区间静默截短，当场失败不静默。
        if t0 + dur > duration(src) + frame_time(src):
            raise SystemExit(
                f"FAIL {kind_name} {b['label']} 源片原声区间越界："
                f"{t0:.2f}+{dur:.2f}s > 源片 {duration(src):.2f}s（{src.name}）")
        stream_spec = resolve_audio_stream_spec(rec)
        has_audio, probed_ch = _probe_audio_stream(src, stream_spec)
        if not has_audio:
            raise SystemExit(
                f"FAIL {kind_name} {b['label']} 的源片 {src.name} 没有音频流（0:{stream_spec}），"
                f"无法抽取源片原声——检查 sources.json 的 audio_stream 或更换有声源片")
        channels = probed_ch if probed_ch is not None else rec.get("audio_channels")
        slice_path = work / f"{'soundbite' if is_sb else 'avsync'}-{n:02d}.wav"
        subprocess.run(
            build_source_audio_extract_cmd(
                src, slice_path, t0, dur, audio_stream=stream_spec, channels=channels,
            ),
            check=True, capture_output=True,
        )
        # 切后时长守卫：捕获源片音轨比容器早结束导致的静默截短
        got_dur = duration(slice_path)
        if abs(got_dur - dur) > 0.1:
            raise SystemExit(
                f"FAIL {kind_name} {b['label']} 源片原声切片时长不符："
                f"要 {dur:.2f}s，实得 {got_dur:.2f}s（疑似源片音轨提前结束）"
            )
        measured = bgm.measure(slice_path)["lufs"]
        if measured is None or not math.isfinite(measured):
            raise SystemExit(
                f"FAIL {kind_name} {b['label']} 源片原声切片响度测量无效（{measured!r}，疑似纯静音或过短）"
            )
        target_lufs, fade_s = audio_slice_params(b)
        gain = target_lufs - measured
        out_s = f"s{n}"
        fade_chain = ""
        if fade_s > 0.0:
            fade_chain = (
                f",afade=t=in:st=0:d={fade_s:.3f}"
                f",afade=t=out:st={max(0.0, dur - fade_s):.3f}:d={fade_s:.3f}"
            )
        fg.append(
            f"[{n}:a]volume={gain:.2f}dB,aresample=48000,aformat=channel_layouts=stereo"
            f"{fade_chain},adelay={int(round(at * 1000))}:all=1[{out_s}];"
        )
        labels.append(f"[{out_s}]")
        inputs += ["-i", str(slice_path)]
        n += 1
        ch_note = f"，{channels}ch→2.0对白保护" if surround_downmix_filter(channels) else ""
        print(
            f"  {'原声段' if is_sb else '音画同源'} {b['label']}：{src.name} {t0:.1f}-{t0 + dur:.1f}s"
            f"（实测 {measured:.1f} → 目标 {target_lufs:.1f} LUFS，增益 {gain:+.1f} dB，"
            f"淡入出 {fade_s:g}s{ch_note}）",
            file=sys.stderr,
        )
    return inputs, fg, labels, n


def _soundbite_bed(plan: dict, work: Path, episode: Path | None = None) -> Path | None:
    """独立原声段音轨（立体声 48kHz）：用于无 `## 音乐段`、仅有 `## 原声段` 的普通期。"""
    sb_blocks = [b for b in plan.get("blocks", []) if b.get("kind") == "soundbite"]
    if not sb_blocks:
        return None
    inputs, fg, labels, n = _extract_source_audio_slices(sb_blocks, episode, work, start_idx=0)
    if not labels:
        return None
    if len(labels) == 1:
        fg.append(f"{labels[0]}anull[out]")
    else:
        fg.append("".join(labels) + f"amix=inputs={n}:duration=longest:normalize=0[out]")
    bed = work / "soundbites.wav"
    subprocess.run(
        [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
         *inputs, "-filter_complex", "".join(fg),
         "-map", "[out]", "-ac", "2", "-ar", "48000",
         "-c:a", "pcm_s16le", str(bed)],
        check=True, capture_output=True,
    )
    return bed


def _music_bed(plan: dict, work: Path, episode: Path | None = None) -> Path | None:
    """试听型音乐床（立体声 48kHz）：按 `music.build_timeline` 的事件序列生成整条音乐轨。

    每个 run（曲目内位置连续的事件链）切成一个输入段，音量用表达式自动化
    （前景 -19 / BGM -26，切换处 0.5s 斜坡）；淡入淡出只加在真正跳点的两端
    （run 开头淡入、run 末尾淡出）。natural（自然收尾）不淡出——
    cue 原则「让歌曲自然结束」。事件按成片起点 adelay 后 amix 合并。
    侧链闪避在混音阶段统一做（前景段无口播触发，自然不被压）。

    形态 2（音画同源，ADR-0013）与独立 `## 原声段` 统一通过 `_extract_source_audio_slices`
    抽轨：音乐同源块走 `FOREGROUND_LUFS` / `VOL_RAMP`，原声段走 `SOUNDBITE_LUFS` / `fade_s`。
    """
    inputs, fg, labels = [], [], []
    n = 0
    runs_by_track = {tr["name"]: _runs(tr["events"]) for tr in plan["tracks"]}
    for tr in plan["tracks"]:
        for run in runs_by_track[tr["name"]]:
            t0, t1 = run[0]["t0"], run[-1]["t1"]
            dur, at = t1 - t0, run[0]["at"]
            inputs += ["-ss", f"{t0:.3f}", "-t", f"{dur:.3f}",
                       "-i", str(tr["path"])]
            out_s = f"s{n}"
            chain = (f"volume='{_vol_expr(run, tr['lufs'])}':eval=frame,"
                     f"aresample=48000,aformat=channel_layouts=stereo,"
                     f"afade=t=in:st=0:d={VOL_RAMP:.2f}")
            if run[-1]["vol"] != "natural":
                chain += (f",afade=t=out:st={max(0.0, dur - VOL_RAMP):.3f}"
                          f":d={VOL_RAMP:.2f}")
            fg.append(f"[{n}:a]{chain},"
                      f"adelay={int(round(at * 1000))}:all=1[{out_s}];")
            labels.append(f"[{out_s}]")
            n += 1
    # 音乐床仅承接曲库事件与 `## 音乐段` 音画同源块；`## 原声段` 由 `_soundbite_bed` 独立抽取并旁路侧链压缩
    music_av_blocks = [b for b in plan["blocks"] if b.get("kind") != "soundbite"]
    av_in, av_fg, av_lbls, n = _extract_source_audio_slices(
        music_av_blocks, episode, work, start_idx=n,
    )
    inputs.extend(av_in)
    fg.extend(av_fg)
    labels.extend(av_lbls)
    if not labels:
        return None
    fg.append("".join(labels)
              + f"amix=inputs={n}:duration=longest:normalize=0[out]")
    bed = work / "music-bed.wav"
    print(f"  音乐床 {n} 个 run…", file=sys.stderr)
    cmd = [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
           *inputs, "-filter_complex", "".join(fg),
           "-map", "[out]", "-ac", "2", "-ar", "48000",
           "-c:a", "pcm_s16le", str(bed)]
    subprocess.run(cmd, check=True, capture_output=True)
    print("  音乐床 " + " + ".join(
        f"{name}({len(runs)}段)" for name, runs in runs_by_track.items()))
    return bed


def _maybe_music_plan(episode: Path, manifest: dict) -> dict | None:
    """时间轴判定：稿子有 `音乐段` 或 `原声段` 块就构建统一时间轴，否则返回 None（普通连续路径）。

    - 含 `## 音乐段`（无论是否同时含 `## 原声段`）：加载曲库，`has_music_blocks=True`；
    - 仅含 `## 原声段`（不含 `## 音乐段`）：不强依赖曲库，`has_music_blocks=False`，
      仍沿用 `01-topic.md` 的 `BGM:` 配置并在原声段槽位自动让路。
    """
    from . import music as music_mod
    script = episode / "02-script.md"
    if not script.exists():
        return None
    if music_mod.parse_script_music(script):
        block = music_mod.load_tracks_multi(episode)
        return music_mod.build_timeline(episode, manifest, block)
    if music_mod.parse_script_soundbites(script):
        return music_mod.build_timeline(episode, manifest, {"tracks": {}})
    return None


def music_visual_slots(plan: dict) -> list[tuple[float, float, str | None]]:
    """时间轴上要画面的非口播块（音乐段 + 原声段 + 自然收尾）：[(成片起点, 时长, 画面声明或 None)]，按起点排序。"""
    # 画面占位段 = 前景块 + 原声段 + natural 事件（at 在最后一个段落之后）。
    # natural 段继承同曲目最后一个前景块的画面源并**连续接续**（起点 += 前景时长），
    # 保证同一曲目的画面与音乐一样不重切。
    visual: list[tuple[float, float, str | None]] = []
    for b in plan["blocks"]:
        if b.get("kind") == "soundbite":
            # 独立原声段：不写 `画面:` 为音画同源，写了 `画面:` 则压画面切 B-roll
            vis = b.get("visual") or f"{b['avsync']} {b['t0']:.2f}"
            visual.append((b["start"], b["dur"], vis))
            continue
        if b.get("avsync"):
            # 形态 2（ADR-0013）：画面与声音切自同一源片同一时间码，
            # 不走 `画面:` 声明（解析期已强制为「同源」）。
            visual.append((b["start"], b["dur"], f"{b['avsync']} {b['t0']:.2f}"))
            continue
        visual.append((b["start"], b["dur"], b.get("visual")))
    last_seg_end = max(s["start"] + s["dur"] for s in plan["segments"])
    for tr in plan["tracks"]:
        for ev in tr["events"]:
            if ev["vol"] == "natural" and ev["at"] >= last_seg_end - 1e-6:
                vis = ev.get("visual")
                if vis is None:
                    fgs = [b for b in plan["blocks"] if b["title"] == tr["name"]]
                    if fgs and fgs[-1].get("visual"):
                        ep_tag, start_s = fgs[-1]["visual"].rsplit(None, 1)
                        # 统一走 _hhmmss_to_sec（审查 B3'：float() 只认纯秒数，
                        # 换期写 `1:33.75` 冒号格式会 ValueError 崩溃）
                        vis = f"{ep_tag} {_hhmmss_to_sec(start_s) + fgs[-1]['dur']:.2f}"
                visual.append((ev["at"], ev["t1"] - ev["t0"], vis))
    visual.sort(key=lambda v: v[0])
    return visual


def _still_frames(
    episode: Path,
    plan: dict,
    parts_by_seg: dict[int, list[Path]],
    work: Path,
    *,
    workers: int = 1,
    src_cache: dict[str, tuple[float, float, float]] | None = None,
    src_specs: dict[str, dict] | None = None,
    pillarbox_mode: str = "black",
    clip_cache_dir: Path | None = None,
    force: bool = False,
    cache_tracker: dict[str, object] | None = None,
) -> list[tuple[Path, float, float, int]]:
    """音乐段画面。

    前景音乐段（blocks）与结尾自然收尾段（natural 事件）都要画面——
    声明了 `画面:` 的段从源片切实画面（OP/ED/插曲/回忆场景，2026-08-16
    用户拍板：不允许静止画面）；没声明的回退为上一段最后一帧定格。
    natural 段继承同曲目最后前景块的画面源并连续接续。
    返回 [(视频段, 时长, 成片起点, 帧数)]；帧数按成片时间轴分（span_frames，D145）。
    """
    seg_starts = sorted((s["index"], s["start"]) for s in plan["segments"])
    visual = music_visual_slots(plan)
    slots_out: list[tuple[Path, float, float, int] | None] = [None] * len(visual)
    vis_jobs: list[tuple[int, dict, Path, int, float, float, float, float, tuple[float, float, float] | None, dict | None, str | None]] = []
    local_cache: dict[str, tuple[float, float, float]] = (
        {_src_cache_key(k): v for k, v in src_cache.items()} if src_cache else {}
    )
    use_fast_probe = (
        duration is _DEFAULT_DURATION
        and frame_time is _DEFAULT_FRAME_TIME
        and _video_tail_gap is _DEFAULT_TAIL_GAP
    )
    tracker_keys: dict[Path, str] | None = (
        cache_tracker["keys"] if cache_tracker is not None else None  # type: ignore[assignment]
    )
    tracker_used: set[str] | None = (
        cache_tracker["used"] if cache_tracker is not None else None  # type: ignore[assignment]
    )
    part_keys: dict[Path, str] = (
        cache_tracker.get("part_keys") or {} if cache_tracker is not None else {}  # type: ignore[assignment]
    )

    for k, (start, dur, vis) in enumerate(visual):
        n = span_frames(start, start + dur)
        # 声明了 `画面:` 的段先在主线程做全量解析与 MAX_SLOW 前置校验，再多线程并行切片；
        # 没声明的回退为上一段最后一帧定格。
        if vis:
            ep_tag, start_s = vis.rsplit(None, 1)
            src = _source_path(episode, ep_tag)
            clip_start = _hhmmss_to_sec(start_s)
            # 素材比槽位短 → 按比例放慢铺满（试听型短片源，三期 6s 封面微动铺 17/32/11s）。
            # 上限 MAX_SLOW：越限声称自己“还在动”就不成立了，当场 FAIL 而不是
            # 静默出一个卡帧的伪静止画面。
            slow = 1.0
            src_key = _src_cache_key(src)
            info = local_cache.get(src_key)
            if info is not None:
                src_dur = info[0]
            elif use_fast_probe:
                info = _probe_source(Path(src))
                local_cache[src_key] = info
                src_dur = info[0]
            else:
                src_dur = duration(src)
            avail = src_dur - clip_start
            if clip_start + dur > src_dur + 1e-6:
                slow = dur / avail if avail > 0 else float("inf")
                if slow > MAX_SLOW:
                    raise SystemExit(
                        f"FAIL 音乐段画面放慢超限：{vis}\n"
                        f"     槽位 {dur:.2f}s，源片从 {clip_start:.2f}s 起只剩"
                        f" {avail:.2f}s，要放慢 {slow:.2f}× > 上限 {MAX_SLOW:g}×。\n"
                        f"     报错的诱因是素材太短：把 `画面:` 的起点往前挪（用满整段源）"
                        f"或改指一个更长的源片，不要指望放慢到卡住还看着像在动"
                    )
            spec = src_specs.get(src_key) if src_specs is not None else None
            if (
                not _spec_has_video_meta(spec)
                and _probe_source is _DEFAULT_PROBE_SOURCE
                and Path(src).is_file()
            ):
                spec = _probe_source_spec(Path(src))
                if src_specs is not None:
                    src_specs[src_key] = spec
            slot_pool = _resolve_tag(episode, ep_tag)[0] if (ep_tag and bgm.anime_of(episode)) else None
            slot_pb = resolve_pillarbox_mode(episode, slot_pool) if slot_pool else pillarbox_mode
            clip = {"source": str(src), "start": clip_start, "dur": dur, "_pillarbox": slot_pb}
            seg_path = work / f"visual-{k:02d}.mp4"
            vkey: str | None = None
            if clip_cache_dir is not None:
                st = _source_stat(Path(src))
                if st is not None:
                    vkey = _clip_cache_key(
                        src, st,
                        start=clip_start, frames=n, want=dur, ext=0.0,
                        slow=slow, video_spec=spec, pillarbox_mode=slot_pb,
                    )
                    cpath = clip_cache_dir / f"{vkey}.mp4"
                    if not force and _verify_cached_clip(cpath, n):
                        slots_out[k] = (cpath, dur, start, n)
                        if tracker_keys is not None and tracker_used is not None:
                            tracker_keys[cpath] = vkey
                            tracker_used.add(cpath.name)
                        continue
                    if not force and cpath.exists():
                        cpath.unlink(missing_ok=True)
            if cache_tracker is not None:
                cache_tracker["all_hits"] = False
            vis_jobs.append((k, clip, seg_path, n, slow, avail, dur, start, info, spec, vkey))
            continue
        prev = [idx for idx, st in seg_starts if st <= start + 1e-6]
        if not prev:
            # 片头音乐段（成片第 0 秒）前面没有段落——取第一段的第一帧预告画面
            first = min(seg_starts, key=lambda x: x[1])[0]
            src, sseof = parts_by_seg[first][0], False
        else:
            src, sseof = parts_by_seg[prev[-1]][-1], True
        skey_still: str | None = None
        if clip_cache_dir is not None:
            st = _source_stat(src)
            if st is not None:
                skey_still = _still_cache_key(
                    src, st, sseof=sseof, frames=n, src_key=part_keys.get(src),
                )
                cpath = clip_cache_dir / f"{skey_still}.mp4"
                if not force and _verify_cached_clip(cpath, n):
                    slots_out[k] = (cpath, dur, start, n)
                    if tracker_keys is not None and tracker_used is not None:
                        tracker_keys[cpath] = skey_still
                        tracker_used.add(cpath.name)
                    continue
                if not force and cpath.exists():
                    cpath.unlink(missing_ok=True)
        if cache_tracker is not None:
            cache_tracker["all_hits"] = False
        frame = work / f"still-{k:02d}.png"
        subprocess.run(
            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
             *(["-sseof", "-0.05"] if sseof else []),
             "-i", str(src), "-frames:v", "1", str(frame)],
            check=True, capture_output=True,
        )
        still = work / f"still-{k:02d}.mp4"
        # 抽帧存 PNG 而非 JPEG（审查 B1：JPEG 是 yuvj420p 全范围，
        # -pix_fmt 只打标签不做范围转换，concat 后整轨按限幅解释，
        # 黑场压扁白场溢出）；PNG 的 RGB→限幅 YUV 转换定义良好，
        # 再加 -vf format=yuv420p 显式走滤镜转换双保险。
        # 定格段用 CUT_PRESET：单帧循环帧间冗余极大，编码快且后续合成会重编。
        def _encode_still(dest: Path, _frame: Path = frame, _n: int = n) -> None:
            subprocess.run(
                [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
                 "-loop", "1", "-framerate", FPS, "-i", str(_frame),
                 "-frames:v", str(_n),
                 "-vf", "format=yuv420p",
                 "-c:v", "libx264", "-preset", CUT_PRESET, "-crf", CUT_CRF,
                 "-pix_fmt", "yuv420p", "-r", FPS, str(dest)],
                check=True, capture_output=True,
            )

        if clip_cache_dir is not None and skey_still is not None:
            out_still = _atomic_cache_produce(clip_cache_dir, skey_still, k, still, _encode_still)
            if (
                tracker_keys is not None
                and tracker_used is not None
                and out_still == clip_cache_dir / f"{skey_still}.mp4"
            ):
                tracker_keys[out_still] = skey_still
                tracker_used.add(out_still.name)
        else:
            _encode_still(still)
            out_still = still
        print(f"  定格段 {k + 1}/{len(visual)}（{dur:.0f}s）", file=sys.stderr)
        slots_out[k] = (out_still, dur, start, n)

    if vis_jobs:
        # 同键音乐段画面单飞去重：每个唯一 vkey 仅切一次并原子落盘，结果回填全部同键槽位
        vis_groups: list[list[tuple[int, dict, Path, int, float, float, float, float, tuple[float, float, float] | None, dict | None, str | None]]] = []
        vis_by_key: dict[str, list[tuple[int, dict, Path, int, float, float, float, float, tuple[float, float, float] | None, dict | None, str | None]]] = {}
        for job in vis_jobs:
            vkey = job[10]
            if vkey is not None and vkey in vis_by_key:
                vis_by_key[vkey].append(job)
            else:
                grp = [job]
                vis_groups.append(grp)
                if vkey is not None:
                    vis_by_key[vkey] = grp

        def _run_vis_group(grp):
            k, clip, seg_path, n, slow, _avail, _dur, _start, info, spec, vkey = grp[0]
            job_pb = str(clip.get("_pillarbox") or pillarbox_mode)

            def _do_vis_cut(dest: Path) -> None:
                if spec is not None or job_pb != "black":
                    cut(
                        clip, dest, slow=slow, frames=n, src_info=info,
                        video_spec=spec, pillarbox_mode=job_pb,
                    )
                else:
                    cut(clip, dest, slow=slow, frames=n, src_info=info)

            if clip_cache_dir is not None and vkey is not None:
                out_p = _atomic_cache_produce(clip_cache_dir, vkey, k, seg_path, _do_vis_cut)
                key_out = vkey if out_p == clip_cache_dir / f"{vkey}.mp4" else None
            else:
                _do_vis_cut(seg_path)
                out_p = seg_path
                key_out = None
            return grp, out_p, key_out

        if workers > 1 and len(vis_groups) > 1:
            with ThreadPoolExecutor(max_workers=min(workers, len(vis_groups))) as pool:
                group_results = list(pool.map(_run_vis_group, vis_groups))
        else:
            group_results = [_run_vis_group(grp) for grp in vis_groups]
        for grp, out_p, key_out in group_results:
            if key_out is not None and tracker_keys is not None and tracker_used is not None:
                tracker_keys[out_p] = key_out
                tracker_used.add(out_p.name)
            for k, _clip, _seg_path, n, slow, avail, dur, start, _info, _spec, _vkey in grp:
                if slow > 1.0:
                    print(f"  放慢 {slow:.2f}×（{avail:.1f}s → {dur:.1f}s）", file=sys.stderr)
                slots_out[k] = (out_p, dur, start, n)

    return [item for item in slots_out if item is not None]


_DEFAULT_STILL_FRAMES = _still_frames


def _resolve_tag(episode: Path, ep_tag: str) -> tuple[str, str]:
    """`S01E01` / `罪恶王冠 S01E01` / `EGOIST SP04` → (番, 规范集键)。

    番名前缀（跨番混剪，2026-09-06）：写了番名就归该番，没写归主番；写了番表里没有的
    名字当场报错，不静默落到主番同季同集上。D86 从 `_source_path` 抽出：试看字幕要同一份归属。
    """
    anime = bgm.anime_of(episode)
    if anime is None:
        raise SystemExit(f"FAIL 音乐段画面需要 01-topic.md 的 `番: `字段")
    m = re.fullmatch(
        rf"(?:(.+?)\s+)?(S\d{{1,2}}E{EP_NUM_LOOSE}|SP{SP_NUM_LOOSE}(?:[-_][^\s:]+)?)",
        ep_tag,
        re.I,
    )
    if m and m.group(1):
        prefix = m.group(1).strip()
        declared = list(dict.fromkeys([anime] + bgm.animes_of(episode)))
        if declared and prefix not in declared:
            raise SystemExit(
                f"FAIL 音乐段画面指定了《{prefix}》，但 01-topic.md 的番表是："
                f"{'、'.join(declared)}")
        anime = prefix
        ep_tag = m.group(2)
    sp_m = re.fullmatch(rf"SP({SP_NUM_LOOSE})(?:[-_][^\s:]+)?", ep_tag, re.I)
    if sp_m:
        ep_tag = sp_key(int(sp_m.group(1)))
    else:
        ep_m = re.fullmatch(rf"S(\d{{1,2}})E({EP_NUM_LOOSE})", ep_tag, re.I)
        if ep_m:
            ep_tag = ep_key(int(ep_m.group(1)), int(ep_m.group(2)))
    return anime, ep_tag


def _source_record(episode: Path, ep_tag: str) -> tuple[Path, dict]:
    """`S01E01` / `罪恶王冠 S01E01` → `(片源路径, sources.json 记录)`。归属规则见 `_resolve_tag`。"""
    anime, ep_tag = _resolve_tag(episode, ep_tag)
    # 不走 ingest.load_sources：它会连带 subindex 的 ML 栈，渲染刻意不背；
    # 表的结构就是 {番: {集键: 记录}}，这里只做查 key 这一件事
    sources = json.loads((paths.DATA / "library" / "sources.json")
                         .read_text(encoding="utf-8"))
    rec = sources.get(anime, {}).get(ep_tag)
    if not rec:
        raise SystemExit(f"FAIL sources.json 里没有 {anime}/{ep_tag} 的片源")
    return paths.ROOT / rec["path"], rec


def _source_path(episode: Path, ep_tag: str) -> Path:
    """`S01E01` / `罪恶王冠 S01E01` → 该集片源路径（data/library/sources.json）。归属规则见 `_resolve_tag`。"""
    return _source_record(episode, ep_tag)[0]


_DEFAULT_SOURCE_PATH = _source_path


def _avsync_cues(episode: Path, plan: dict) -> list[tuple[float, float, str]]:
    """音画同源音乐段与独立原声段窗口内的原片台词 → [(成片起, 成片止, 台词)]（D86 + M2）。

    - 写了 `原声字幕: 关` 的块跳过；
    - 解除对 `SPxx` 的硬跳过：只要对应 `SPxx` 存在字幕索引且未设 `关`，同样烧录同步中文字幕；
    - 无字幕索引时：`SxxEyy` 硬报错，显式写 `原声字幕: 开` 的 `SPxx` 同样硬报错；未显式声明
      `原声字幕: 开` 的无索引 `SPxx`（如演唱会 Live / 纯音乐 MV）继续静默跳过，兼容既有期数。
    """
    from . import subcues

    out: list[tuple[float, float, str]] = []
    for b in plan.get("blocks", []):
        tag = b.get("avsync")
        if not tag or b.get("src_subs") is False:
            continue
        anime, key = _resolve_tag(episode, tag)
        all_cues = subcues.load_cues(anime, key)
        if all_cues is None:
            if key.startswith("SP") and not b.get("src_subs_explicit"):
                continue
            kind_name = "原声段" if b.get("kind") == "soundbite" else "音乐段"
            raise SystemExit(
                f"FAIL {kind_name} {b['label']} 切自《{anime}》{key}，但没有这一集的字幕索引"
                f"（{subcues.index_path(anime, key).name}），渲出来是没有中文字幕的原声对白。\n"
                f"     要么先给这一集建字幕索引，要么在块里写 `原声字幕: 关`")
        for a, z, text in subcues.window(all_cues, b["t0"], b["t0"] + b["dur"]):
            out.append((round(b["start"] + a, 3), round(b["start"] + z, 3), text))
    return out


def _hhmmss_to_sec(s: str) -> float:
    """`0:00` / `1:33.75` / `93.75` → 秒。负数当场报错——它会绕过截取守卫的
    上界检查（`-2 > src_dur` 为假），切出片尾倒数的错误画面（2026-08-16 审计 2-12）。"""
    parts = [float(x) for x in s.split(":")]
    sec = sum(p * (60 ** (len(parts) - 1 - i)) for i, p in enumerate(parts))
    if sec < 0:
        raise SystemExit(f"FAIL 画面时间码是负数：{s}。检查 `画面:` 行写对了没有")
    return sec


FINAL = "05-final.mp4"
FINAL_PART = ".05-final.partial.mp4"


def _write_final(
    episode: Path,
    work: Path,
    cmd: list[str],
    *,
    extra_args: list[str] | None = None,
) -> Path:
    """最终合成：先写同目录的 `.05-final.partial.mp4`，ffmpeg 成功后原子替换成 `05-final.mp4`。

    此前 ffmpeg 直接写 `05-final.mp4`（这一步 5–10 分钟）：中途被打断（AVA 的作业被停是整组
    SIGKILL）留下半截文件——上一版好的成片已被 `-y` 覆盖没了，而 status 只看文件在不在，
    把这一期报成「渲染完成，待质检」。临时名放同目录（同一文件系统，os.replace 才是原子的），
    后缀仍是 .mp4，ffmpeg 按它推断封装格式。失败 / 中断就删掉临时文件，旧成片原样不动。
    `extra_args` 用于单遍多路输出（如同步落盘 `work/hud_clean_top.mp4`），默认 None 时 `cmd[-1]`
    仍是 `.05-final.partial.mp4`，与既有测试完全兼容。
    """
    out = episode / FINAL
    part = episode / FINAL_PART
    full_cmd = [*cmd, str(part.resolve()), *(extra_args or ())]
    try:
        subprocess.run(full_cmd, check=True, capture_output=True, cwd=work)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    os.replace(part, out)
    return out


def _prepare_audio(
    episode: Path,
    audio_dir: Path,
    manifest: dict,
    music_plan: dict | None,
    bgm_plan: list[tuple[dict, float, float]] | None,
    work: Path,
    *,
    cancel: threading.Event | None = None,
) -> tuple[Path, dict]:
    """构建人声轨 + 音乐床/BGM 侧链混音 + 试听型时长不变量核查 + loudnorm 第一遍测量。

    试听型（`music_plan is not None`）与需切新片段 `>= AUDIO_PARALLEL_MIN_CUTS` 的普通期
    均由 run() 放到独立后台线程与视频切片/画面构建并行执行，并通过 `cancel` 事件在主线程
    异常时尽早停止后续音频子阶段；其余情况在主线程顺序执行。
    """
    def _check_cancel() -> None:
        if cancel is not None and cancel.is_set():
            raise RuntimeError("audio preparation cancelled after video track error")

    _check_cancel()
    # 3. 拼人声轨。**每段首尾各加一小段淡入淡出再拼。**
    #
    # IndexTTS 的 mel 解码遇到停止符就收，尾音是被硬切掉的：2026-07-29 实测，
    # 段 1 最后 5ms 的包络峰值还有 6409，下一段开头是 1——从满音量直接掉到静音，
    # 这个包络阶跃就是听感上那声「蹬」。段落越响越明显。
    # 12ms 短到听不出是淡出，但足以把阶跃磨掉；不改时长，所以排片时间轴不受影响。
    segs = manifest["segments"]
    voice = work / "voice.wav"

    # 3.5 拼人声轨。
    # 普通期：多线程并行做首尾淡入淡出后 concat -c copy 连续拼接（旧行为）。
    # 试听型：直接把首尾 afade 并进 adelay+amix 单次滤镜图，省掉 N 次短 ffmpeg 启停与
    # 中间 v*.wav 磁盘往返，同时保持输入句柄数与原 3.5 步完全一致。
    if music_plan is not None:
        seg_start = {s["index"]: s["start"] for s in music_plan["segments"]}
        vfg, vin = [], []
        for i, s in enumerate(segs):
            src = (audio_dir / s["file"]).resolve()
            vin += ["-i", str(src)]
            vfg.append(
                f"[{i}:a]afade=t=in:st=0:d={FADE_IN},"
                f"afade=t=out:st={max(0.0, s['duration'] - FADE_OUT):.4f}:d={FADE_OUT},"
                f"aresample=48000,aformat=channel_layouts=stereo,"
                f"adelay={int(round(seg_start[s['index']] * 1000))}:all=1[v{i}];"
            )
        vfg.append(
            "".join(f"[v{i}]" for i in range(len(segs)))
            + f"amix=inputs={len(segs)}:duration=longest:normalize=0[outv]"
        )
        subprocess.run(
            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
             *vin, "-filter_complex", "".join(vfg),
             "-map", "[outv]", "-ac", "2", "-ar", "48000",
             "-c:a", "pcm_s16le", str(voice)],
            check=True, capture_output=True, cwd=work,
        )
    else:
        def _fade_one(s: dict) -> Path:
            _check_cancel()
            src = (audio_dir / s["file"]).resolve()
            dst = work / f"v{s['index']:03d}.wav"
            subprocess.run(
                [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error", "-i", str(src),
                 "-af", f"afade=t=in:st=0:d={FADE_IN},"
                        f"afade=t=out:st={max(0.0, s['duration'] - FADE_OUT):.4f}:d={FADE_OUT},"
                        f"aresample=48000,aformat=channel_layouts=stereo",
                 "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le", str(dst)],
                check=True, capture_output=True,
            )
            return dst

        if len(segs) > 1:
            with ThreadPoolExecutor(max_workers=min(AFADE_WORKERS, len(segs))) as fpool:
                faded = list(fpool.map(_fade_one, segs))
        else:
            faded = [_fade_one(s) for s in segs]

        _check_cancel()
        alst = work / "audio.txt"
        alst.write_text("".join(f"file '{p.name}'\n" for p in faded),
                        encoding="utf-8")
        subprocess.run(
            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error", "-f", "concat",
             "-safe", "0", "-i", str(alst), "-c", "copy", str(voice)],
            check=True, capture_output=True, cwd=work,
        )

    # 4. 音乐与原声段混音（立体声 48kHz）：
    # - 含 `## 音乐段`（无论是否兼含 `## 原声段`）：走统一音乐床 `_music_bed`；
    # - 仅含 `## 原声段`（无 `## 音乐段`）：沿用 `01-topic.md` 的 BGM（在原声段槽位自动静音让路）
    #   + 独立 `_soundbite_bed` 旁路侧链直混；
    # - 普通期：走全片 BGM 铺底 `_bgm_bed`。
    _check_cancel()
    total = duration(voice)
    has_music_blocks = bool(music_plan is not None and music_plan.get("has_music_blocks", True))
    voice_raw = voice  # 4.5 要查混音前的人声轨（B1'：混音总长测不出人声位置错）
    bed: Path | None = None
    sb_bed: Path | None = None
    if music_plan is not None and has_music_blocks:
        bed = _music_bed(music_plan, work, episode)
        sb_bed = _soundbite_bed(music_plan, work, episode)
    elif music_plan is not None:
        want = float(music_plan["total_duration"])
        sb_slots = [
            (float(b["start"]), float(b["start"]) + float(b["dur"]))
            for b in music_plan.get("blocks", [])
            if b.get("kind") == "soundbite"
        ]
        bed = _bgm_bed(bgm_plan, want, work, mute_slots=sb_slots)
        sb_bed = _soundbite_bed(music_plan, work, episode)
    else:
        bed = _bgm_bed(bgm_plan, total, work)
    _check_cancel()

    if bed or sb_bed:
        # sidechaincompress 的输出时长 = **先 EOF 的输入**（ffmpeg 8 实测，
        # 不是主输入时长）——试听型音乐床 796s、人声 510s，侧链先 EOF 会把
        # 音乐床尾部整段截掉（三审 S1'：natural 收尾 510-796s 静音消失）。
        # 侧链分支先 pad 到全轴：普通期 bed==voice 恒等长不踩，统一 pad 无害；
        # pad 出来的静音不触发压缩，旁白结束后的音乐段自然不被压。
        want = float(music_plan["total_duration"]) if music_plan is not None else total
        mixed = work / "mixed.wav"
        mix_inputs: list[str] = []
        if bed and sb_bed:
            mix_inputs = ["-i", str(bed), "-i", str(voice), "-i", str(sb_bed)]
        elif bed:
            mix_inputs = ["-i", str(bed), "-i", str(voice)]
        else:
            mix_inputs = ["-i", str(voice), "-i", str(sb_bed)]
        mix_fg = build_stereo_mix_filter(
            want, has_bgm=bed is not None, has_soundbite=sb_bed is not None,
        )
        subprocess.run(
            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
             *mix_inputs,
             "-filter_complex", mix_fg,
             "-map", "[out]", "-ac", "2", "-ar", "48000",
             "-c:a", "pcm_s16le", str(mixed)],
            check=True, capture_output=True,
        )
        voice = mixed

    # 4.5 时间轴不变量：各音轨分别校验时长，防「有轨没接时间轴」。
    _check_cancel()
    if music_plan is not None:
        want = music_plan["total_duration"]
        voice_end = max(s["start"] + s["dur"]
                        for s in music_plan["segments"])
        checks = [("人声轨", voice_raw, voice_end, 0.05)]
        if bed:
            if has_music_blocks and sb_bed is not None:
                bed_ends = [
                    float(e["at"]) + (float(e["t1"]) - float(e["t0"]))
                    for tr in music_plan.get("tracks", [])
                    for e in tr.get("events", [])
                ] + [
                    float(b["start"]) + float(b["dur"])
                    for b in music_plan.get("blocks", [])
                    if b.get("avsync") and b.get("kind") != "soundbite"
                ]
                bed_want = max(bed_ends, default=want)
            else:
                bed_want = want
            checks.append(("音乐床" if has_music_blocks else "BGM轨", bed, bed_want, 0.05))
        if sb_bed:
            sb_end = max(
                float(b["start"]) + float(b["dur"])
                for b in music_plan.get("blocks", [])
                if b.get("kind") == "soundbite"
            )
            checks.append(("原声段轨", sb_bed, sb_end, 0.05))
        checks.append(("混音轨", voice, want, 0.05))
        for name, p, want_len, tol in checks:
            got = duration(p)
            if abs(got - want_len) > tol:
                raise SystemExit(
                    f"FAIL {name}时长 {got:.1f}s != 应达 {want_len:.1f}s"
                    f"（容差 {tol:.2f}s）——有轨没接时间轴")

    # 响度归一两遍（2026-08-16 改）：先量整条音频，再线性增益重放——
    # 单次 loudnorm 动态模式会压掉音乐段后的旁白（实测差 5dB），
    # linear=true + measured_* 保证段落间相对响度与混音时一致。
    _check_cancel()
    loud = _measure_loudnorm(voice)
    return voice, loud


def run(episode: Path, keep: bool = False, force: bool = False) -> Path:
    plan_path = episode / "04-clips.approved.json"
    if not plan_path.exists():
        raise SystemExit(
            f"FAIL 缺 {plan_path}\n"
            f"     04-clips.json 是机器排的，要人抽检过时间码、另存为 approved 版才能渲染"
        )

    # approved 过期硬闸（Spec §4.2 R6 & R3）：
    # 04-clips.json 存在 ∧ approved 存在 ∧ 段级 diff 非空 → SystemExit 指向重走 05
    if not force and has_clips_approved_diff(episode):
        raise SystemExit(
            "FAIL 04-clips.approved.json 已过期（与当前 04-clips.json 存在段级内容差异）！\n"
            f"     必须重走 05 审片并重新批准：\n"
            f"     python -m pipeline.review {episode} --approve\n"
            f"     （若确认强制渲染旧 approved 版，可传 --force 跳过检查）"
        )

    audio_dir = episode / "03-audio"
    manifest = json.loads((audio_dir / "manifest.json").read_text(encoding="utf-8"))
    script_path = episode / "02-script.md"
    if script_path.exists():
        verify_script_vo_hash(script_path, manifest, force=force)
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    segments = plan["segments"]

    bad = [s["index"] for s in segments if s["status"] not in ("ok", "ok_extended")]
    if bad:
        raise SystemExit(f"FAIL 这些段落状态不是 ok，不许渲染：{bad}")

    # 段级不变量第二道闸（approve 是第一道）：防绕过 approve 直接改 approved 文件。
    violations = verify_alignment(segments, manifest["segments"])
    if violations:
        raise SystemExit("FAIL 段级时长不对齐（人审改过画面没 refit？）：\n  " + "\n  ".join(violations))
    # D132：替换表也是只读 JSON 就能判的配置，切片之前先判
    sub_audio = apply_subtitle_map(manifest["segments"], load_subtitle_map(episode))

    # 配置前置校验（fail-fast，2026-08-18 复盘②）：曲名打错、曲目文件不存在、
    # 缺 lufs、音乐段越界——这些只读 JSON 就能判，而切片要几分钟。先判再切，
    # 不许切完半片才炸。acc 与后面 voice 的实测等长（concat 不改时长），
    # 供 _bgm_plan 的结尾切入点自动定位用。
    starts, acc = [], 0.0
    for s in manifest["segments"]:
        starts.append(acc)
        acc += s["duration"]
    music_plan = _maybe_music_plan(episode, manifest)
    has_music_blocks = bool(music_plan is not None and music_plan.get("has_music_blocks", True))
    if music_plan is not None and has_music_blocks:
        # D89：BGM 出处在入口就核——01 的 `BGM:` 列表在试听型时间轴里不生效，此前要等到最后一步
        # 才以「音乐床时长不对——有轨没接时间轴」报出来（判据与 check_script「BGM 出处」同一份）
        from . import music as music_mod
        issue = music_mod.bgm_source_issue(music_mod.parse_script_music(episode / "02-script.md"),
                                           _bgm_list(episode))
        if issue is not None and issue[0] == "FAIL":
            raise SystemExit(f"FAIL {issue[1]}")
        if issue is not None:
            print(f"WARN {issue[1]}", file=sys.stderr)
        # D133：无音乐空档。此前淡出之后到下一个音乐段之间没人铺底，成片就是一段干口播，没有任何一关报
        gaps = [g for g in music_mod.music_gaps(music_plan) if g["dur"] > music_mod.MUSIC_GAP_MAX_S]
        if gaps:
            raise SystemExit(
                f"FAIL 成片有 {len(gaps)} 处没有音乐的口播、共 {sum(g['dur'] for g in gaps):.1f} s："
                f"{music_mod.describe_gaps(gaps)}\n"
                "     在空档前加背景铺底块，或把前一个前景块的 `过渡:` 改成 `降为 BGM`"
                "（check_script「无音乐空档」同一判据）")
        # 同版 MV 的声画同步靠波形定，不靠人眼估时间码；定不准直接交人审（D185）
        from . import music_sync as sync_mod
        for line in sync_mod.align_plan(episode, music_plan):
            print(f"  MV同步 {line}", file=sys.stderr)
    if music_plan is None:
        bgm_plan = _bgm_plan(episode, acc, starts)
    elif not has_music_blocks:
        # 仅含 `## 原声段` 而无 `## 音乐段`：沿用普通期 `01-topic.md` 的 `BGM:` 配置，
        # 在原声段槽位自动淡出静音让路、槽后恢复，不强制 `状态: 背景铺底` 也不触发 D133。
        bgm_plan = _bgm_plan(
            episode,
            float(music_plan["total_duration"]),
            [float(s["start"]) for s in music_plan["segments"]],
        )
    else:
        bgm_plan = None

    # D145：画面轨按成片时间轴分帧。段落在成片里的区间——试听型/原声段取时间轴，
    # 普通期段落按配音实测时长首尾相接（与人声轨 concat 同一口径）。
    if music_plan is not None:
        seg_span = {s["index"]: (s["start"], s["start"] + s["dur"])
                    for s in music_plan["segments"]}
        video_total = music_plan["total_duration"]
        slots = music_visual_slots(music_plan)
        # 切片要几分钟，占位不连续只读 JSON 就能判，先判
        check_tiling([(*seg_span[s["index"]], f"段{s['index']}") for s in segments]
                     + [(st, st + d, f"音乐段画面 {st:.1f}s") for st, d, _v in slots],
                     video_total)
    else:
        slots = []
        seg_span = {s["index"]: (t0, t0 + s["duration"])
                    for s, t0 in zip(manifest["segments"], starts)}
        video_total = acc
    clip_frames = segment_clip_frames(segments, seg_span)
    video_frames = sum(clip_frames) + sum(span_frames(st, st + d) for st, d, _v in slots)

    from . import chapters as chapters_mod
    resolved_chaps = None
    resolved_doc = ()
    fonts_dir: Path | None = None
    if script_path.exists():
        chap_spec = chapters_mod.parse_script_chapters(script_path)
        if chap_spec is not None:
            resolved_chaps = chapters_mod.resolve_chapters(
                episode, chap_spec, seg_span, music_plan, video_total
            )
            fonts_dir = chapters_mod.verify_hud_fonts()
        doc_specs = chapters_mod.parse_script_doc_overlays(script_path)
        if doc_specs:
            resolved_doc = chapters_mod.resolve_doc_overlays(doc_specs, seg_span, music_plan)
            if fonts_dir is None:
                fonts_dir = chapters_mod.verify_hud_fonts()
    music_spans = chapters_mod.collect_music_hud_spans(music_plan, bgm_plan, video_total)
    music_font: str | None = None
    if music_spans and fonts_dir is None:
        hud_fonts = paths.ROOT / str(paths.conf("hud.fonts_dir", "data/fonts"))
        if (hud_fonts / "SourceHanSansSC-Bold.otf").is_file():
            fonts_dir = hud_fonts
        else:
            music_font = FONT

    pool_name = bgm.anime_of(episode)
    pillarbox_mode = resolve_pillarbox_mode(episode, pool_name)
    sub_style = resolve_subtitle_style(episode, pool_name)

    # M3 fail-fast：切片前即构建并校验纪实 HUD 安全区，避免跑完高负载切片与混音才在第 5 步报冲突
    has_sub_chaps = bool(resolved_chaps and any(c.subs for c in resolved_chaps.chapters))
    doc_hud = (
        chapters_mod.build_doc_hud_ass(
            resolved_doc, W, H,
            has_top_bar=resolved_chaps is not None,
            has_music_hud=bool(music_spans),
            has_sub_chapters=has_sub_chaps,
            margin_v=int(sub_style["margin_v"]),
            font_size=int(FONT_SIZE),
            bg_box=bool(sub_style["bg_box"]),
        )
        if resolved_doc else None
    )

    # D171：所有纯 JSON/字体/HUD 安全区前置校验已过，切片与编码前做 0 秒字幕版式拦截，
    # 绝不跑完高负载全片编码才在 07 qc 因折行/超宽报错（同步生效的 margin_v）。
    verify_subtitles(segments, sub_audio, margin_v=int(sub_style["margin_v"]))

    src_specs = _load_source_specs()

    work = Path(tempfile.mkdtemp(prefix="render-", dir=str(episode)))
    try:
        # 1. 切片内容寻址缓存（05-work/clip_cache/）+ 逐个切片 + 普通期音频并行（Perf v2 P1）：
        #    - 仅在 force=False 时复用命中且经 _probe_cut_result 复核通过的缓存切片；
        #      坏文件或尺寸异常静默丢弃重切，写入走 .tmp.mp4 + os.replace 原子落盘；
        #    - 普通期（music_plan is None）实际需新切片段数 >= AUDIO_PARALLEL_MIN_CUTS 时，
        #      后台单线程预跑 _prepare_audio 与切片重叠（同时收窄切片并发留出核与 I/O 余量）；
        #    - 试听期（music_plan is not None）仍于步骤 2 启动后台音频线与 _still_frames 重叠，
        #      避免 112 段 amix 与 6 路切片同抢 P 核和外置盘带宽。
        cache_work = (episode / "05-work").resolve()
        clip_cache_dir = cache_work / "clip_cache"
        clips_flat = [c for s in segments for c in s["clips"]]
        n = len(clips_flat)
        workers = min(6, os.cpu_count() or 1)
        src_cache: dict[str, tuple[float, float, float]] = {}
        if (
            duration is _DEFAULT_DURATION
            and frame_time is _DEFAULT_FRAME_TIME
            and _video_tail_gap is _DEFAULT_TAIL_GAP
            and not any(c["start"] < 0 for c in clips_flat)
        ):
            uniq_srcs = list(dict.fromkeys(
                _src_cache_key(c["source"]) for c in clips_flat if Path(c["source"]).is_file()
            ))
            if len(uniq_srcs) > 1:
                with ThreadPoolExecutor(max_workers=min(workers, len(uniq_srcs))) as ppool:
                    for src_key, info in zip(uniq_srcs, ppool.map(lambda s: _probe_source(Path(s)), uniq_srcs)):
                        src_cache[src_key] = info
            elif uniq_srcs:
                src_cache[uniq_srcs[0]] = _probe_source(Path(uniq_srcs[0]))
            # 补丁池（04-patch/）或老 sources.json 缺失色彩/隔行字段时即时 probe 补齐，避免静默跳过 HDR/去隔行
            if _probe_source is _DEFAULT_PROBE_SOURCE:
                missing_specs = [s for s in uniq_srcs if not _spec_has_video_meta(src_specs.get(s))]
                if len(missing_specs) > 1:
                    with ThreadPoolExecutor(max_workers=min(workers, len(missing_specs))) as spool:
                        for skey, sp in zip(missing_specs, spool.map(lambda s: _probe_source_spec(Path(s)), missing_specs)):
                            src_specs[skey] = sp
                elif missing_specs:
                    src_specs[missing_specs[0]] = _probe_source_spec(Path(missing_specs[0]))

        src_stats: dict[str, tuple[int, int] | None] = {}
        planned: list[dict] = []
        for idx, (c, nf) in enumerate(zip(clips_flat, clip_frames), 1):
            skey = _src_cache_key(c["source"])
            if skey not in src_stats:
                src_stats[skey] = _source_stat(Path(c["source"]))
            st = src_stats[skey]
            spec = src_specs.get(skey)
            clip_pool = c.get("anime") or pool_name
            clip_pb = resolve_pillarbox_mode(episode, clip_pool)
            ext = round(float(c.get("extend", 0.0)), 3)
            ckey: str | None = None
            cpath: Path | None = None
            if st is not None:
                ckey = _clip_cache_key(
                    c["source"], st,
                    start=c["start"], frames=nf, want=c["dur"], ext=ext,
                    slow=1.0, video_spec=spec, pillarbox_mode=clip_pb,
                )
                cpath = clip_cache_dir / f"{ckey}.mp4"
            planned.append({
                "idx": idx,
                "clip": c,
                "fallback_dest": work / f"c{idx:03d}.mp4",
                "frames": nf,
                "skey": skey,
                "spec": spec,
                "clip_pb": clip_pb,
                "cache_key": ckey,
                "cache_path": cpath,
                "hit": False,
            })

        if not force:
            cand_by_path: dict[Path, list[dict]] = {}
            for item in planned:
                cp = item["cache_path"]
                if cp is not None and cp.is_file():
                    cand_by_path.setdefault(cp, []).append(item)
            if cand_by_path:
                uniq_cands = [(cp, grp[0]["frames"], grp) for cp, grp in cand_by_path.items()]

                def _check_hit(entry: tuple[Path, int, list[dict]]) -> tuple[Path, list[dict], bool]:
                    cp, nf, grp = entry
                    return cp, grp, _verify_cached_clip(cp, nf)

                if len(uniq_cands) > 1 and workers > 1:
                    with ThreadPoolExecutor(max_workers=min(workers, len(uniq_cands))) as vpool:
                        checked = list(vpool.map(_check_hit, uniq_cands))
                else:
                    checked = [_check_hit(entry) for entry in uniq_cands]
                for cp, grp, ok in checked:
                    if ok:
                        for item in grp:
                            item["hit"] = True
                    else:
                        cp.unlink(missing_ok=True)

        miss_items = [item for item in planned if not item["hit"]]
        # 同键切片单飞去重：同一期重复引用完全相同切片时仅切一次并原子落盘，避免并发重复编码与同路径竞写
        cut_groups: list[list[dict]] = []
        groups_by_key: dict[str, list[dict]] = {}
        for item in miss_items:
            ckey = item["cache_key"]
            if ckey is not None and ckey in groups_by_key:
                groups_by_key[ckey].append(item)
            else:
                grp = [item]
                cut_groups.append(grp)
                if ckey is not None:
                    groups_by_key[ckey] = grp
        hit_count = n - len(miss_items)
        all_segment_hits = (n > 0 and hit_count == n)

        video = work / "video.mp4"
        audio_pool: ThreadPoolExecutor | None = None
        audio_fut = None
        audio_cancel = threading.Event()
        if _should_parallel_audio(music_plan, len(cut_groups)):
            audio_pool = ThreadPoolExecutor(max_workers=1)
            audio_fut = audio_pool.submit(
                _prepare_audio, episode, audio_dir, manifest, music_plan, bgm_plan, work,
                cancel=audio_cancel,
            )

        part_cache_keys: dict[Path, str] = {}
        used_cache_names: set[str] = set()
        used_cache_paths: set[Path] = set()
        try:
            parts: list[Path | None] = [None] * n
            for item in planned:
                if item["hit"]:
                    p = item["cache_path"]
                    parts[item["idx"] - 1] = p
                    part_cache_keys[p] = item["cache_key"]
                    used_cache_names.add(p.name)
                    used_cache_paths.add(p)

            if cut_groups:
                cut_abort = threading.Event()
                if audio_fut is not None:
                    def _on_audio_done(fut) -> None:
                        if not audio_cancel.is_set() and not fut.cancelled() and fut.exception() is not None:
                            cut_abort.set()
                    audio_fut.add_done_callback(_on_audio_done)

                def _do_cut_group(group: list[dict]) -> tuple[list[dict], Path, str | None] | None:
                    if cut_abort.is_set():
                        return None
                    item = group[0]
                    c = item["clip"]
                    spec = item["spec"]
                    clip_pb = item["clip_pb"]
                    nf = item["frames"]
                    sinfo = src_cache.get(item["skey"])

                    def _run_cut(dest: Path) -> None:
                        if spec is not None or clip_pb != "black":
                            cut(
                                c, dest, frames=nf, src_info=sinfo,
                                video_spec=spec, pillarbox_mode=clip_pb,
                            )
                        else:
                            cut(c, dest, frames=nf, src_info=sinfo)

                    try:
                        ckey = item["cache_key"]
                        if ckey is not None:
                            out_p = _atomic_cache_produce(
                                clip_cache_dir, ckey, item["idx"], item["fallback_dest"], _run_cut,
                            )
                            return group, out_p, (ckey if out_p == item["cache_path"] else None)
                        _run_cut(item["fallback_dest"])
                        return group, item["fallback_dest"], None
                    except BaseException:
                        cut_abort.set()
                        audio_cancel.set()
                        raise

                done_so_far = hit_count

                def _record_group(res: tuple[list[dict], Path, str | None] | None) -> None:
                    nonlocal done_so_far
                    if res is None:
                        return
                    grp, dest, ckey = res
                    for it in grp:
                        parts[it["idx"] - 1] = dest
                    if ckey is not None:
                        part_cache_keys[dest] = ckey
                        used_cache_names.add(dest.name)
                        used_cache_paths.add(dest)
                    done_so_far += len(grp)
                    print(f"\r  切片 {done_so_far}/{n}", end="", flush=True)

                def _check_audio_failed() -> None:
                    # audio_cancel 专指视频侧已切错取消音频，绝不可在此抢抛取消异常吞掉后续 fut 中的视频根因
                    if audio_cancel.is_set():
                        return
                    if audio_fut is not None and audio_fut.done() and audio_fut.exception() is not None:
                        cut_abort.set()
                        audio_fut.result()

                # 与后台音频线重叠时收窄并发留出核与外置盘带宽余量，进度仍在主线程顺序打印；
                # 显式 submit + cancel_futures=True 确保首片切错或音频提前失败时立刻取消排队切片。
                cut_workers = max(1, min(workers - 2, 4)) if audio_pool is not None else workers
                if len(cut_groups) > 1 and cut_workers > 1:
                    pool = ThreadPoolExecutor(max_workers=min(cut_workers, len(cut_groups)))
                    try:
                        futs = [pool.submit(_do_cut_group, grp) for grp in cut_groups]
                        for fut in futs:
                            res = fut.result()
                            _record_group(res)
                            _check_audio_failed()
                    except BaseException:
                        cut_abort.set()
                        audio_cancel.set()
                        pool.shutdown(wait=True, cancel_futures=True)
                        raise
                    else:
                        pool.shutdown(wait=True)
                else:
                    for grp in cut_groups:
                        _check_audio_failed()
                        _record_group(_do_cut_group(grp))
                        _check_audio_failed()
                print()
            elif n > 0:
                print(f"  切片缓存全命中（{hit_count}/{n}）", file=sys.stderr)

            parts_ready: list[Path] = [p for p in parts if p is not None]

            # 2. 拼画面轨 + 音频轨（步骤 3–4.5 + loudnorm 测量）。
            #
            # 段落切片、定格段、OP 画面段全部用同一组编码参数
            # （cut 的 -vf/-r 与定格段的 -framerate/-r 都来自同一常量），
            # 所以统一走 concat demuxer + `-c copy`，秒级完成，不做全量重编码；
            # 若全部片段 + 定格段 100% 命中且拼接清单指纹一致、已有 05-work/video.mp4
            # 经复核通过则跳过拼接（仍跑完整 check_video_track 与最终合成）。
            if music_plan is not None:
                audio_pool = ThreadPoolExecutor(max_workers=1)
                audio_fut = audio_pool.submit(
                    _prepare_audio, episode, audio_dir, manifest, music_plan, bgm_plan, work,
                    cancel=audio_cancel,
                )

            all_hits = all_segment_hits
            if music_plan is not None:
                parts_by_seg: dict[int, list[Path]] = {}
                i = 0
                for s in segments:
                    parts_by_seg[s["index"]] = parts_ready[i:i + len(s["clips"])]
                    i += len(s["clips"])
                # 与后台音频线重叠时留出 2 核与外置盘带宽余量，避免 6 路 x264 拖慢 amix/loudnorm
                still_workers = max(1, min(workers - 2, 4))
                still_cache_tracker: dict[str, object] = {
                    "part_keys": part_cache_keys,
                    "keys": {},
                    "used": set(),
                    "all_hits": True,
                }
                if _still_frames is _DEFAULT_STILL_FRAMES:
                    stills = _still_frames(
                        episode, music_plan, parts_by_seg, work,
                        workers=still_workers, src_cache=src_cache,
                        src_specs=src_specs, pillarbox_mode=pillarbox_mode,
                        clip_cache_dir=clip_cache_dir, force=force,
                        cache_tracker=still_cache_tracker,
                    )
                else:
                    still_cache_tracker["all_hits"] = False
                    stills = _still_frames(
                        episode, music_plan, parts_by_seg, work,
                        workers=still_workers, src_cache=src_cache,
                        src_specs=src_specs, pillarbox_mode=pillarbox_mode,
                    )
                for p_s, k_s in still_cache_tracker["keys"].items():  # type: ignore[union-attr]
                    part_cache_keys[p_s] = k_s
                    used_cache_paths.add(p_s)
                used_cache_names.update(still_cache_tracker["used"])  # type: ignore[arg-type]
                all_hits = all_hits and bool(still_cache_tracker["all_hits"])
                # 按成片时间交错：段落切片序列与定格段按起点排序后依次 concat。
                elems: list[tuple[float, list[Path]]] = [
                    (seg_span[s["index"]][0], parts_by_seg[s["index"]])
                    for s in segments]
                for still, _dur, start, _n in stills:
                    elems.append((start, [still]))
                elems.sort(key=lambda e: e[0])
                concat_parts = [f for _at, files in elems for f in files]
            else:
                concat_parts = parts_ready

            concat_keys = [part_cache_keys.get(p) for p in concat_parts]
            concat_sig = (
                _concat_manifest_key([k for k in concat_keys if k is not None], video_frames, video_total)
                if concat_parts and all(k is not None for k in concat_keys)
                else None
            )
            cached_video = cache_work / "video.mp4"
            cached_video_sig = cache_work / "video.sig"
            reused_video = False
            if (
                not force
                and all_hits
                and concat_sig is not None
                and cached_video.is_file()
                and cached_video_sig.is_file()
            ):
                try:
                    stored_sig = cached_video_sig.read_text(encoding="utf-8")
                except OSError:
                    stored_sig = ""
                if _match_video_sig(stored_sig, concat_sig, _source_stat(cached_video)):
                    try:
                        check_video_track(cached_video, video_frames, video_total)
                    except (OSError, SystemExit, subprocess.SubprocessError, ValueError):
                        cached_video_sig.unlink(missing_ok=True)
                    else:
                        video = cached_video
                        reused_video = True
                        print(f"  复用画面轨（{len(concat_parts)} 段全命中）", file=sys.stderr)
                else:
                    cached_video_sig.unlink(missing_ok=True)

            if not reused_video:
                lst = work / "concat.txt"
                lst.write_text("".join(_concat_entry(p) for p in concat_parts),
                               encoding="utf-8")
                print(f"  拼画面轨（{len(concat_parts)} 段）…", file=sys.stderr)
                if concat_sig is not None:
                    cache_work.mkdir(parents=True, exist_ok=True)
                    tmp_video = cache_work / f".video.{os.getpid()}.{threading.get_ident()}.tmp.mp4"
                    try:
                        subprocess.run(
                            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error", "-f", "concat",
                             "-safe", "0", "-i", str(lst), "-c", "copy", str(tmp_video)],
                            check=True, capture_output=True, cwd=work,
                        )
                        check_video_track(tmp_video, video_frames, video_total)
                        if tmp_video.is_file():
                            # 先删旧签名再原子替换视频，消灭 SIGKILL 导致的「新视频 + 旧签名」撕裂窗
                            cached_video_sig.unlink(missing_ok=True)
                            os.replace(tmp_video, cached_video)
                            st_vid = _source_stat(cached_video)
                            if st_vid is not None:
                                paths.atomic_write(cached_video_sig, _format_video_sig(concat_sig, st_vid))
                            video = cached_video
                        else:
                            video = tmp_video
                    except BaseException:
                        tmp_video.unlink(missing_ok=True)
                        raise
                else:
                    subprocess.run(
                        [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error", "-f", "concat",
                         "-safe", "0", "-i", str(lst), "-c", "copy", str(video)],
                        check=True, capture_output=True, cwd=work,
                    )
                    check_video_track(video, video_frames, video_total)
        except BaseException:
            if audio_pool is not None:
                audio_cancel.set()
                if audio_fut is not None:
                    _futures_wait([audio_fut], timeout=0.1)
                    # shortcut: 后台音频已启动的单个长 ffmpeg 子进程无法跨线程强杀；超时后不阻塞异常传播，
                    # 若 keep=False 则挂回调在音频收尾后补删 work 防残余 render-*（长驻进程反复调用时再升 Popen.terminate）
                    if not keep and not audio_fut.done():
                        audio_fut.add_done_callback(lambda _f: shutil.rmtree(work, ignore_errors=True))
                audio_pool.shutdown(wait=False, cancel_futures=True)
            raise
        if audio_pool is not None and audio_fut is not None:
            try:
                voice, loud = audio_fut.result()
            finally:
                audio_pool.shutdown(wait=True)
        else:
            voice, loud = _prepare_audio(episode, audio_dir, manifest, music_plan, bgm_plan, work)

        # 5. 字幕 + 合成 + 响度归一（有章节或音乐顶栏时经 split=2 单遍同时落盘 hud_clean_top.mp4，
        #    避免单独二次解码整条 1080p video.mp4）
        seg_starts = None
        if music_plan is not None:
            seg_starts = {s["index"]: s["start"]
                          for s in music_plan["segments"]}
        chap_hud = chapters_mod.build_hud_ass(resolved_chaps, W) if resolved_chaps else None
        music_hud = (
            chapters_mod.build_music_hud_ass(
                music_spans, W, has_top_bar=resolved_chaps is not None, font_name=music_font,
            )
            if music_spans else None
        )
        ass = build_ass(segments, sub_audio, work / "vo.ass",
                        starts=seg_starts,
                        # D86 + M2：音画同源音乐段与独立原声段窗口内的原片中文台词一并上屏
                        extra=_avsync_cues(episode, music_plan) if music_plan is not None else None,
                        hud=chapters_mod.merge_hud_parts(chap_hud, music_hud, doc_hud),
                        bg_box=bool(sub_style["bg_box"]),
                        margin_v=int(sub_style["margin_v"]))
        vf_ass = f"ass={ass.name}"
        if fonts_dir is not None and (resolved_chaps is not None or music_spans or resolved_doc):
            fonts_link = work / "_fonts"
            if not fonts_link.exists():
                try:
                    os.symlink(fonts_dir.resolve(), fonts_link)
                except OSError:
                    shutil.copytree(fonts_dir.resolve(), fonts_link)
            vf_ass = f"ass={ass.name}:fontsdir=_fonts"
        enc_args = (
            final_video_encoder_args(pool=pool_name)
            if final_video_encoder_args is _DEFAULT_FINAL_VIDEO_ENCODER_ARGS
            else final_video_encoder_args()
        )
        audio_enc_args = final_audio_encoder_args()
        enc_label = "h264_videotoolbox" if "h264_videotoolbox" in enc_args else f"libx264/{PRESET}"
        print(f"  最终合成（{enc_label}）…", file=sys.stderr)
        loudnorm_af = (
            f"loudnorm=I={LUFS}:TP={TRUE_PEAK}:LRA={LRA}:linear=true"
            f":measured_I={loud['input_i']}"
            f":measured_TP={loud['input_tp']}"
            f":measured_LRA={loud['input_lra']}"
            f":measured_thresh={loud['input_thresh']}"
            f":offset={loud['target_offset']}"
        )
        need_clean_top = (
            resolved_chaps is not None
            or bool(music_spans)
            or any(o.corner for o in resolved_doc)
        )
        clean_top_tmp: Path | None = None
        final_ffmpeg = ffmpeg_env.ffmpeg_cmd_name(require_libass=True)
        if need_clean_top:
            clean_top_tmp = work / "hud_clean_top.mp4"
            strip_h = chapters_mod.doc_corner_strip_height(
                resolved_doc,
                H,
                has_top_bar=resolved_chaps is not None,
                has_music_hud=bool(music_spans),
                has_sub_chapters=has_sub_chaps,
            )
            # 音频 loudnorm 必须留在独立 `-af` 链，不可放进含视频的 `-filter_complex`：
            # 异源 concat 片段间若存在 color_range / pix_fmt 切换，libavfilter 会触发整图
            # reinit_filters，把同图里的 loudnorm 中途重建并静默丢弃 ~3 s 内部缓冲。
            fc = (
                f"[0:v:0]split=2[vmain][vhud];"
                f"[vmain]{vf_ass}[vout];"
                f"[vhud]crop={W}:{strip_h}:0:0[hout]"
            )
            final_cmd = [
                final_ffmpeg, "-nostdin", "-y", "-loglevel", "error",
                "-i", str(video.resolve()), "-i", str(voice.resolve()),
                # ass 滤镜要在工作目录里跑，路径带冒号/方括号会把滤镜串解析炸掉
                "-filter_complex", fc,
                "-map", "[vout]", "-map", "1:a:0",
                "-af", loudnorm_af,
                *enc_args,
                *audio_enc_args,
                "-ac", "2",
                "-shortest", "-movflags", "+faststart",
            ]
            # 净顶条是小画幅（如 1920x128）辅助资产，用 CPU libx264 veryfast crf 16 并发编码，
            # 既不与主画面争夺 Apple Silicon 媒体引擎，又保持与旧版 fast/16 接近的紧凑体积。
            extra_args = [
                "-map", "[hout]", "-an",
                "-frames:v", str(video_frames),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                "-pix_fmt", "yuv420p", "-r", FPS,
                str(clean_top_tmp.resolve()),
            ]
            out_video = _write_final(episode, work, final_cmd, extra_args=extra_args)
        else:
            out_video = _write_final(episode, work, [
                final_ffmpeg, "-nostdin", "-y", "-loglevel", "error",
                "-i", str(video.resolve()), "-i", str(voice.resolve()),
                # ass 滤镜要在工作目录里跑，路径带冒号/方括号会把滤镜串解析炸掉
                "-vf", vf_ass,
                "-af", loudnorm_af,
                *enc_args,
                *audio_enc_args,
                "-ac", "2",
                "-map", "0:v:0", "-map", "1:a:0", "-shortest",
                "-movflags", "+faststart"])
        if resolved_chaps is not None:
            chap_txt = chapters_mod.format_chapters_txt(
                chapters_mod.episode_chapter_entries(resolved_chaps), video_total
            )
            if chap_txt:
                paths.atomic_write(episode / "07-chapters.txt", chap_txt)
        if clean_top_tmp is not None and clean_top_tmp.is_file():
            agent_dir = episode / "_agent"
            agent_dir.mkdir(exist_ok=True)
            os.replace(clean_top_tmp, agent_dir / "hud_clean_top.mp4")
        # 渲染完成后刷新本期在用切片的 mtime，并按上限清理超出 CLIP_CACHE_MAX_FILES 的未引用旧孤儿缓存；
        # 无论 keep=False 或 keep=True，05-work/clip_cache/ 均随期留存并受上限约束，
        # keep 仅控制本次临时工作目录 render-XXXXXX/ 是否保留。
        for p in used_cache_paths:
            try:
                os.utime(p, None)
            except OSError:
                pass
        if clip_cache_dir.is_dir():
            _prune_clip_cache(clip_cache_dir, used_cache_names, CLIP_CACHE_MAX_FILES)
            _cleanup_stale_tmps(clip_cache_dir)
        if cache_work.is_dir():
            _cleanup_stale_tmps(cache_work)
        return out_video
    finally:
        if keep:
            print(f"  中间文件留在 {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("episode", type=Path)
    ap.add_argument("--keep", action="store_true", help="保留中间切片，便于排查")
    ap.add_argument("--force", action="store_true",
                     help="跳过 02-script.md 台词哈希与 03-audio 配音的因果一致性检查")
    a = ap.parse_args()
    paths.require_data()

    out = run(a.episode, a.keep, force=a.force)
    v = duration(out)
    plan = json.loads((a.episode / "04-clips.approved.json").read_text(encoding="utf-8"))
    # 审查 B7：试听型的成片基准是音乐时间轴，不是 04-clips 的段落排片
    music_plan = _maybe_music_plan(a.episode, json.loads(
        (a.episode / "03-audio" / "manifest.json").read_text(encoding="utf-8")))
    base = music_plan["total_duration"] if music_plan else plan["total_duration"]
    print(f"OK  {out}  {v:.3f}s  （时间轴 {base:.3f}s，"
          f"差 {abs(v - base) * 1000:.0f}ms）")
    return 0


# 跨模块公开契约（供 assemble / check_script / music_sync 调用；转发以兼容既有测试 monkeypatch）
def bgm_plan(*args, **kwargs):
    return _bgm_plan(*args, **kwargs)


def probe_source(*args, **kwargs):
    return _probe_source(*args, **kwargs)


def source_record(*args, **kwargs):
    return _source_record(*args, **kwargs)


def videotoolbox_available(*args, **kwargs):
    return _videotoolbox_available(*args, **kwargs)


parse_vt_quality = _parse_vt_quality
resolve_tag = _resolve_tag
hhmmss_to_sec = _hhmmss_to_sec


if __name__ == "__main__":
    raise SystemExit(main())
