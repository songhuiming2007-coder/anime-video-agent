"""渲染常量、ffprobe 探测、源视频元信息解析与内容寻址切片缓存。"""

from __future__ import annotations
from collections.abc import Callable
import hashlib
import json
import math
import os
import re
import subprocess
import threading
from pathlib import Path
from .. import bgm, ffmpeg_env, paths
from ..keys import EP_NUM_LOOSE, SP_NUM_LOOSE, ep_key, sp_key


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
VT_PROBE_QUALITY = "65"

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

# 试听型音乐段画面的放慢上限（见 cut 的 slow 参数）。
#
# 上限的意义：试听段的 `画面:` 可以指向比槽位短的素材，渲染时按比例放慢铺满。
# 但放慢到一定程度就不是“滑得很慢”，而是“卡住了”——8× 以上一个源帧停 8 帧，
# 跟静止画面在观感上已经分不出来，而 2026-08-16 用户拍过试听段不允许静止画面。
# 8 这个量级是沿用已有的「定格延展上限 8.0s」——同一个“多长还能算动”的直觉。
# 越限直接 FAIL 并告诉写稿人两个杠杆：把起点往前挪，或换长素材。
MAX_SLOW = 8.0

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

def fps_to_frame_time(fps_str: str) -> float:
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

def video_tail_gap(path: Path, src_dur: float) -> float:
    """容器时长比视频流末尾多出的秒数（音轨比画面长时 > 0）。流不报时长（mkv 常见）记 0。"""
    raw = _ffprobe(path, "stream=start_time,duration", "v:0").split(",")
    try:
        end = float(raw[0]) + float(raw[1])
    except (IndexError, ValueError):
        return 0.0
    return max(0.0, src_dur - end)

DEFAULT_DURATION = duration

DEFAULT_FRAME_TIME = frame_time

DEFAULT_FRAME_COUNT = frame_count

DEFAULT_TAIL_GAP = video_tail_gap

def src_cache_key(path: str | Path) -> str:
    """统一源片缓存键为绝对规范路径，避免相对路径与 _source_path() 绝对路径键不一致导致未命中。"""
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(path)

def probe_source_impl(path: Path) -> tuple[float, float, float]:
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
        src_ft = fps_to_frame_time(str(st["r_frame_rate"]))
    except ValueError as exc:
        raise SystemExit(f"FAIL {path.name} 视频帧率非法：{st['r_frame_rate']!r}") from exc
    tail_gap = 0.0
    if st.get("start_time") is not None and st.get("duration") is not None:
        try:
            tail_gap = max(0.0, src_dur - (float(st["start_time"]) + float(st["duration"])))
        except (TypeError, ValueError):
            tail_gap = 0.0
    return src_dur, src_ft, tail_gap

DEFAULT_PROBE_SOURCE = probe_source_impl

def spec_has_video_meta(rec: dict | None) -> bool:
    """sources.json 记录是否已包含 M1 色彩与扫描规格（老记录或补丁池通常缺失，需即时 probe）。"""
    return bool(rec) and "color_transfer" in rec and "field_order" in rec

def probe_source_spec(path: Path) -> dict:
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

def probe_cut_result(path: Path) -> tuple[int, float]:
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

def source_stat(path: Path) -> tuple[int, int] | None:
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

def clip_cache_key(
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
        "source": src_cache_key(source),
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

def still_cache_key(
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
            "source": src_cache_key(src_clip),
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

def concat_manifest_key(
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

def should_parallel_audio(music_plan: dict | None, new_cuts: int) -> bool:
    """普通期（music_plan is None）且本次实际需新切片段数 >= AUDIO_PARALLEL_MIN_CUTS 时并行音频。"""
    return music_plan is None and int(new_cuts) >= int(AUDIO_PARALLEL_MIN_CUTS)

def concat_entry(p: Path) -> str:
    """生成 ffmpeg concat demuxer 文件行（支持跨目录绝对路径与单引号转义）。"""
    escaped = str(p.resolve()).replace("'", r"'\''")
    return f"file '{escaped}'\n"

def verify_cached_clip(path: Path, frames: int) -> bool:
    """复核缓存切片存在、非空且逐包帧数与时长严丝合缝（与 cut() 守卫 2 同口径）。"""
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        out_ft = fps_to_frame_time(FPS)
        if frame_count is DEFAULT_FRAME_COUNT and duration is DEFAULT_DURATION:
            got_n, got = probe_cut_result(path)
        else:
            got_n = frame_count(path)
            got = duration(path)
    except (OSError, SystemExit, subprocess.SubprocessError, ValueError):
        return False
    return got_n == frames and abs(got - frames * out_ft) <= out_ft / 2

def format_video_sig(sig: str, stat: tuple[int, int]) -> str:
    """序列化整轨 video.mp4 拼接签名与落盘 `(size, mtime_ns)` 锚点（纯函数）。"""
    return f"{sig} {int(stat[0])} {int(stat[1])}\n"

def match_video_sig(raw: str, sig: str, stat: tuple[int, int] | None) -> bool:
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

def cleanup_stale_tmps(directory: Path) -> list[Path]:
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

def atomic_cache_produce(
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

def prune_clip_cache(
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

def load_source_specs() -> dict[str, dict]:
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
            out[src_cache_key(p)] = rec
            if not p.is_absolute():
                out[src_cache_key(paths.ROOT / p)] = rec
    return out

def resolve_tag_impl(episode: Path, ep_tag: str) -> tuple[str, str]:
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

def source_record_impl(episode: Path, ep_tag: str) -> tuple[Path, dict]:
    """`S01E01` / `罪恶王冠 S01E01` → `(片源路径, sources.json 记录)`。归属规则见 `_resolve_tag`。"""
    anime, ep_tag = resolve_tag_impl(episode, ep_tag)
    # 不走 ingest.load_sources：它会连带 subindex 的 ML 栈，渲染刻意不背；
    # 表的结构就是 {番: {集键: 记录}}，这里只做查 key 这一件事
    sources = json.loads((paths.DATA / "library" / "sources.json")
                         .read_text(encoding="utf-8"))
    rec = sources.get(anime, {}).get(ep_tag)
    if not rec:
        raise SystemExit(f"FAIL sources.json 里没有 {anime}/{ep_tag} 的片源")
    return paths.ROOT / rec["path"], rec

def source_path(episode: Path, ep_tag: str) -> Path:
    """`S01E01` / `罪恶王冠 S01E01` → 该集片源路径（data/library/sources.json）。归属规则见 `_resolve_tag`。"""
    return source_record_impl(episode, ep_tag)[0]

DEFAULT_SOURCE_PATH = source_path

def hhmmss_to_sec_impl(s: str) -> float:
    """`0:00` / `1:33.75` / `93.75` → 秒。负数当场报错——它会绕过截取守卫的
    上界检查（`-2 > src_dur` 为假），切出片尾倒数的错误画面（2026-08-16 审计 2-12）。"""
    parts = [float(x) for x in s.split(":")]
    sec = sum(p * (60 ** (len(parts) - 1 - i)) for i, p in enumerate(parts))
    if sec < 0:
        raise SystemExit(f"FAIL 画面时间码是负数：{s}。检查 `画面:` 行写对了没有")
    return sec

FINAL = "05-final.mp4"

FINAL_PART = ".05-final.partial.mp4"

def probe_source(*args, **kwargs):
    return probe_source_impl(*args, **kwargs)

def source_record(*args, **kwargs):
    return source_record_impl(*args, **kwargs)

resolve_tag = resolve_tag_impl

hhmmss_to_sec = hhmmss_to_sec_impl
