"""原生多模态看短片与听音频（M1 / ADR-0034）：`inspect_media` 工具与请求时纯投影。

复刻 `vision.py`（ADR-0031）的核心纪律：
1. `session.jsonl` 与对话历史仅记录路径、时间窗、`sha256`、模态与元信息（消息内部键 `_ava_media`），
   媒体二进制与 Base64 永不落盘进会话史或工具帧；
2. 仅附本回合媒体（最多 2 段），单片段时长 <= 30 秒，超长文件必须显式传 `start`/`duration` 裁剪窗，
   由 `ffmpeg` 在临时目录裁剪后编码并确定性清理临时文件；
3. 读域双端 `resolve()` 白名单对齐 `view_image`（当期目录硬排除 `READ_DENY_PARTS` 与 `READ_DENY_BASENAMES`，
   另支持只读曲库音频 `area="bgm"` 严格限定在 `data/library/bgm/` 内），阻断软链逃逸；
4. 附媒前核对文件仍在且 `sha256` 未变，绝不拿旧文件冒充现状；
5. 发包前经 `media_caps` 硬守卫核验当前模型与协议能力，不支持即诚实拒发，绝不静默丢弃。
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pipeline import ffmpeg_env
from pipeline.agent import media_caps

# 工具结果里的私有键：由 `loop_types.tool_message` 拆至消息内部键 `MEDIA_KEY`，绝不进模型可见 JSON 或工具帧
OUTCOME_MEDIA_KEY = "_media"
# 消息内部键（`settings._INTERNAL_KEYS` 收录，进线协议前剥除）
MEDIA_KEY = "_ava_media"
MEDIA_PART_TYPE = media_caps.MEDIA_PART_TYPE

ALLOWED_AREAS: frozenset[str] = frozenset({"episode", "bgm"})
ALLOWED_VIDEO_SUFFIXES: frozenset[str] = frozenset({".mp4", ".mov", ".webm"})
ALLOWED_AUDIO_SUFFIXES: frozenset[str] = frozenset({".wav", ".mp3", ".m4a", ".flac"})
ALLOWED_MEDIA_SUFFIXES: frozenset[str] = ALLOWED_VIDEO_SUFFIXES | ALLOWED_AUDIO_SUFFIXES

VIDEO_MIME_BY_SUFFIX: dict[str, str] = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
}
AUDIO_MIME_BY_SUFFIX: dict[str, str] = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
}

MAX_CLIP_DURATION_S = 30.0
MIN_CLIP_DURATION_S = 0.1
MAX_FILE_BYTES = 200 * 1024 * 1024       # 源文件上限 200 MB（防止探针/裁剪误碰数 GB 整集蓝光原盘）
MAX_INLINE_BYTES = 12 * 1024 * 1024      # 单段内联载荷上限 12 MB（Base64 约 16 MB，低于 Gemini 20 MB 限制）
MAX_TURN_INLINE_BYTES = 14 * 1024 * 1024  # 单回合全部保留段合计原始字节上限 14 MB（Base64 约 18.7 MB < Gemini 20 MB 顶棚）
MAX_MEDIA_PER_TURN = 2                   # 单回合最多附最近 2 段音视频，控制 token 与时延上界
FFMPEG_TIMEOUT_S = 60.0
FFPROBE_TIMEOUT_S = 20.0

# Token 估算口径（Gemini 官方视频约 263–300 tok/s、音频约 32 tok/s）
EST_TOKENS_PER_VIDEO_SECOND = 300
EST_TOKENS_PER_AUDIO_SECOND = 32

_HOST_IMAGE_PREFIX = "[宿主附图，不是人发的消息]"
_HOST_MEDIA_PREFIX = "[宿主附媒体，不是人发的消息]"

# (abs_path, sha256, start_s, duration_s, wire_mime) -> (b64_data, wire_mime, raw_bytes_len)
_CACHE: dict[tuple[str, str, float, float, str], tuple[str, str, int]] = {}
_CACHE_MAX = 8

INSPECT_MEDIA_SCHEMA: dict[str, Any] = {
    "name": "inspect_media",
    "side_effect": False,
    "adr": "ADR-0034",
    "description": (
        "查看受控短片或试听音频（视频 .mp4/.mov/.webm，音频 .wav/.mp3/.m4a/.flac；只读免卡）。"
        "默认读当期目录（硬排除 03-audio/、04-patch/、session-trash/、script-sync/）；"
        "传 area=\"bgm\" 时只读曲库 data/library/bgm/ 内音频。"
        "单段上限 30 秒：超长文件必须传 start 与 duration 裁剪时间窗，禁止整集/整期长片直接送入。"
        "媒体仅在当前回合由支持原生多模态的模型/协议（如 Gemini 原生协议）附上，不支持时显式报错。"
        "结果仅作自查辅助，不替代机器质检门禁（pipeline.qc）与 03.5/05 人工终审。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": (
                    "相对路径：area=episode 时相对当期目录（如 motion/_scratch/splice-seg3.mp4），"
                    "area=bgm 时相对 data/library/bgm/（如 track.mp3）"
                ),
            },
            "area": {
                "type": "string",
                "enum": ["episode", "bgm"],
                "description": "读域：episode（默认，当期目录音视频）或 bgm（data/library/bgm/ 曲库音频）",
            },
            "start": {
                "type": "number",
                "minimum": 0,
                "description": "可选起始秒数（>=0）；源文件超过 30 秒时必须同时传 start 与 duration",
            },
            "duration": {
                "type": "number",
                "minimum": 0.1,
                "maximum": 30,
                "description": "可选裁剪时长（0.1–30 秒）；源文件超过 30 秒时必传",
            },
        },
        "required": ["path"],
        "additionalProperties": False,
    },
}


@dataclass(frozen=True)
class MediaProbe:
    """ffprobe 抽取的音视频基础元数据。"""

    kind: str
    duration_s: float
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    has_audio: bool = False
    sample_rate: int | None = None
    channels: int | None = None


@dataclass(frozen=True)
class MediaWindow:
    """校验后的单段媒体裁剪窗。"""

    start_s: float
    duration_s: float
    end_s: float
    is_subwindow: bool


@dataclass(frozen=True)
class _ResolvedMedia:
    """读域白名单校验通过后的规范路径与边界根。"""

    target: Path
    root: Path
    repo_root: Path | None
    kind: str
    orig_mime: str
    display_path: str


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _open_regular_fd(path: Path) -> int:
    """以 O_NOFOLLOW 仅打开常规文件，阻断打开瞬间的软链替换竞态。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"媒体路径非常规文件: {path.name}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _hash_file_bounded(path: Path, *, max_bytes: int = MAX_FILE_BYTES) -> tuple[str, int]:
    """在单次 O_NOFOLLOW 打开句柄内有界校验体积并计算 sha256，消除 stat/read 间 TOCTOU。"""
    fd = _open_regular_fd(path)
    h = hashlib.sha256()
    total = 0
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if st.st_size > max_bytes:
            raise ValueError(f"媒体文件 {st.st_size} 字节，超过源文件上限 {max_bytes}: {path.name}")
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"媒体文件 {total} 字节，超过源文件上限 {max_bytes}: {path.name}")
            h.update(chunk)
    if total <= 0:
        raise ValueError(f"媒体文件为空: {path.name}")
    return h.hexdigest(), total


def _parse_fps(raw: Any) -> float | None:
    s = str(raw or "").strip()
    if not s or s in ("0/0", "N/A"):
        return None
    if "/" in s:
        num_s, den_s = s.split("/", 1)
        try:
            num, den = float(num_s), float(den_s)
        except ValueError:
            return None
        if den <= 0 or num <= 0:
            return None
        return round(num / den, 3)
    try:
        val = float(s)
    except ValueError:
        return None
    return round(val, 3) if val > 0 and math.isfinite(val) else None


def parse_ffprobe_payload(data: dict[str, Any], expected_kind: str) -> MediaProbe:
    """纯函数：校验 ffprobe JSON 结构与流类型，提取时长及音视频参数。"""
    if not isinstance(data, dict):
        raise ValueError("ffprobe 返回结构非法")
    streams = data.get("streams")
    if not isinstance(streams, list):
        raise ValueError("ffprobe 输出缺少 streams 字段")
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}

    video_streams = [
        s for s in streams
        if isinstance(s, dict)
        and s.get("codec_type") == "video"
        and int(((s.get("disposition") or {}).get("attached_pic")) or 0) == 0
    ]
    audio_streams = [
        s for s in streams
        if isinstance(s, dict) and s.get("codec_type") == "audio"
    ]

    if expected_kind == "video" and not video_streams:
        raise ValueError("文件不含有效视频流（可能已损坏或非视频文件）")
    if expected_kind == "audio" and not audio_streams:
        raise ValueError("文件不含有效音频流（可能已损坏或非音频文件）")

    dur_candidates: list[float] = []
    for raw_d in (
        fmt.get("duration"),
        *(s.get("duration") for s in (video_streams if expected_kind == "video" else audio_streams)),
    ):
        if raw_d is None or str(raw_d).strip() in ("", "N/A"):
            continue
        try:
            val = float(raw_d)
        except (TypeError, ValueError):
            continue
        if math.isfinite(val) and val > 0:
            dur_candidates.append(val)
    if not dur_candidates:
        raise ValueError("无法读取媒体有效时长（文件可能损坏或为空）")
    duration_s = round(dur_candidates[0], 3)

    if expected_kind == "video":
        vs = video_streams[0]
        w = vs.get("width")
        h = vs.get("height")
        width = int(w) if isinstance(w, int) and not isinstance(w, bool) and w > 0 else None
        height = int(h) if isinstance(h, int) and not isinstance(h, bool) and h > 0 else None
        fps = _parse_fps(vs.get("avg_frame_rate")) or _parse_fps(vs.get("r_frame_rate"))
        sr = None
        ch = None
        if audio_streams:
            a0 = audio_streams[0]
            try:
                sr = int(a0["sample_rate"]) if a0.get("sample_rate") else None
            except (TypeError, ValueError):
                sr = None
            ch = int(a0["channels"]) if isinstance(a0.get("channels"), int) and not isinstance(a0.get("channels"), bool) else None
        return MediaProbe(
            kind="video",
            duration_s=duration_s,
            width=width,
            height=height,
            fps=fps,
            has_audio=bool(audio_streams),
            sample_rate=sr,
            channels=ch,
        )

    a0 = audio_streams[0]
    try:
        sr = int(a0["sample_rate"]) if a0.get("sample_rate") else None
    except (TypeError, ValueError):
        sr = None
    ch = int(a0["channels"]) if isinstance(a0.get("channels"), int) and not isinstance(a0.get("channels"), bool) else None
    return MediaProbe(
        kind="audio",
        duration_s=duration_s,
        has_audio=True,
        sample_rate=sr,
        channels=ch,
    )


def probe_media_file(path: Path, expected_kind: str) -> MediaProbe:
    """调用真实 `ffprobe`（经 `pipeline.ffmpeg_env` 统一解析）校验媒体文件流信息与时长。"""
    ffprobe_exe = ffmpeg_env.ffprobe_cmd_name()
    try:
        proc = subprocess.run(
            [
                ffprobe_exe,
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=FFPROBE_TIMEOUT_S,
        )
    except FileNotFoundError as exc:
        raise OSError("未找到 ffprobe，无法探测音视频文件") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"ffprobe 探测超时（>{FFPROBE_TIMEOUT_S:.0f}s）: {path.name}") from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:200]
        raise ValueError(f"媒体文件打不开或已损坏（ffprobe 退出 {proc.returncode}）: {err or path.name}")
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"ffprobe 输出非 JSON: {exc}") from exc
    return parse_ffprobe_payload(payload, expected_kind)


def plan_media_window(
    source_duration_s: float,
    start: Any = None,
    duration: Any = None,
    *,
    max_clip_duration_s: float = MAX_CLIP_DURATION_S,
    min_clip_duration_s: float = MIN_CLIP_DURATION_S,
) -> MediaWindow:
    """纯函数：校验并计算媒体查看窗口。超长文件强制要求显式传入 `start` 与 `duration`。"""
    if not _is_finite_number(source_duration_s) or float(source_duration_s) <= 0:
        raise ValueError(f"源文件时长非法: {source_duration_s!r}")
    src_dur = float(source_duration_s)

    if start is not None:
        if not _is_finite_number(start):
            raise ValueError(f"start 必须是有限数字: {start!r}")
        if float(start) < 0:
            raise ValueError(f"start 不能为负数: {start}")

    if duration is not None:
        if not _is_finite_number(duration):
            raise ValueError(f"duration 必须是有限数字: {duration!r}")
        dur_f = float(duration)
        if dur_f < min_clip_duration_s:
            raise ValueError(f"duration 过短（{dur_f:.3f}s < 下限 {min_clip_duration_s}s）")
        if dur_f > max_clip_duration_s:
            raise ValueError(
                f"单段查看时长 {dur_f:.2f}s 超过上限 {max_clip_duration_s:.0f}s，请缩小 duration 窗口"
            )

    if src_dur > max_clip_duration_s and (start is None or duration is None):
        raise ValueError(
            f"文件总时长 {src_dur:.2f}s 超过单次上限 {max_clip_duration_s:.0f}s，"
            "禁止整片直接送入；请显式传 start 与 duration 指定不超过 30 秒的裁剪窗口"
        )

    start_s = 0.0 if start is None else float(start)
    if start_s >= src_dur:
        raise ValueError(f"start={start_s:.2f}s 超出文件总时长 {src_dur:.2f}s")

    remaining = src_dur - start_s
    eff_dur = remaining if duration is None else min(float(duration), remaining)
    if eff_dur < min_clip_duration_s:
        raise ValueError(
            f"有效窗口时长 {eff_dur:.3f}s 过短（下限 {min_clip_duration_s}s；文件总长 {src_dur:.2f}s，start={start_s:.2f}s）"
        )
    if eff_dur > max_clip_duration_s + 1e-6:
        raise ValueError(
            f"有效窗口时长 {eff_dur:.2f}s 超过上限 {max_clip_duration_s:.0f}s，请显式指定 duration"
        )

    is_subwindow = (start_s > 1e-6) or (eff_dur < src_dur - 0.05)
    start_r = round(start_s, 3)
    dur_r = round(eff_dur, 3)
    end_r = round(start_r + dur_r, 3)
    return MediaWindow(start_s=start_r, duration_s=dur_r, end_s=end_r, is_subwindow=is_subwindow)


def _validate_bgm_root(repo_root: Path, raw: str) -> tuple[Path, Path, Path]:
    """校验曲库根 `data/library/bgm`：允许单一外置盘挂载软链 `data/`，严禁 `library/` 或 `bgm/` 软链逃逸。

    返回 `(bgm_resolved, data_resolved, repo_resolved)`。
    """
    try:
        repo_resolved = repo_root.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"仓库根目录解析失败: {exc}") from exc

    # 允许操作者将唯一存储根 `<repo>/data` 软链到外置盘（匹配 paths.require_data_at），仅拦截自指循环与悬空/缺失
    data_dir = repo_root / "data"
    try:
        data_resolved = data_dir.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"曲库路径解析失败（可能存在循环软链）: {raw}（{exc}）") from exc
    if data_resolved == repo_resolved:
        raise PermissionError(f"越界被拒（data 目录指向仓库根目录自身）: {raw}")
    if not data_dir.is_dir():
        raise FileNotFoundError("曲库目录不存在: data/library/bgm/")

    library_path = data_resolved / "library"
    if library_path.is_symlink():
        try:
            lib_link = library_path.resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"曲库路径解析失败（可能存在循环软链）: {raw}（{exc}）") from exc
        if lib_link == data_resolved or not lib_link.is_relative_to(data_resolved):
            raise PermissionError(f"越界被拒（曲库父目录 library 软链逃逸 data 根）: {raw}")
    if not library_path.is_dir():
        raise FileNotFoundError("曲库目录不存在: data/library/bgm/")
    try:
        library_resolved = library_path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"曲库路径解析失败（可能存在循环软链）: {raw}（{exc}）") from exc
    if library_resolved == data_resolved or not library_resolved.is_relative_to(data_resolved):
        raise PermissionError(f"越界被拒（曲库父目录 library resolve 后不在 data 根内）: {raw}")

    bgm_path = library_resolved / "bgm"
    if bgm_path.is_symlink():
        try:
            bgm_link = bgm_path.resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"曲库路径解析失败（可能存在循环软链）: {raw}（{exc}）") from exc
        if bgm_link == library_resolved or not bgm_link.is_relative_to(library_resolved):
            raise PermissionError(f"越界被拒（曲库目录 bgm 软链逃逸 data/library/）: {raw}")
    if not bgm_path.is_dir():
        raise FileNotFoundError("曲库目录不存在: data/library/bgm/")
    try:
        bgm_resolved = bgm_path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"曲库路径解析失败（可能存在循环软链）: {raw}（{exc}）") from exc
    if (
        bgm_resolved == library_resolved
        or not bgm_resolved.is_relative_to(library_resolved)
        or not bgm_resolved.is_relative_to(data_resolved)
    ):
        raise PermissionError(f"越界被拒（曲库目录 resolve 后不在 data/library/ 内）: {raw}")
    return bgm_resolved, data_resolved, repo_resolved


def _resolve_media_path(raw: str, area: str, ctx: Any) -> _ResolvedMedia:
    """双端 resolve() 读域白名单校验（返回规范目标路径、允许根、模态、MIME 与展示路径）。"""
    from pipeline.agent.tools import (
        NO_EPISODE_MESSAGE,
        PROJECT_VOLUME_ONLY_MESSAGE,
        READ_DENY_BASENAMES,
        READ_DENY_PARTS,
        deny_dir_hit,
    )

    if area not in ALLOWED_AREAS:
        raise ValueError(f"area 只能是 {sorted(ALLOWED_AREAS)}，收到: {area!r}")

    if not raw:
        raise ValueError("path 不能为空")
    if "\x00" in raw or "\\" in raw or any(ord(ch) < 0x20 for ch in raw):
        raise PermissionError(f"媒体路径包含非法字符: {raw!r}")
    rel = Path(raw)
    if rel.is_absolute() or ".." in rel.parts:
        raise PermissionError(f"只允许相对路径且不含 ..: {raw}")

    repo_resolved: Path | None = None
    if area == "episode":
        if ctx.episode_dir is None:
            raise PermissionError(NO_EPISODE_MESSAGE)
        if ctx.session_kind == "project":
            raise PermissionError(PROJECT_VOLUME_ONLY_MESSAGE.format(tool="inspect_media"))
        try:
            root = Path(ctx.episode_dir).resolve()
            target = (root / rel).resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"媒体路径解析失败（可能存在循环软链）: {raw}（{exc}）") from exc
        if target == root or not target.is_relative_to(root):
            raise PermissionError(f"越界被拒（resolve 后不在期目录内）: {raw}")
        allowed_suffixes = ALLOWED_MEDIA_SUFFIXES
        display_path = rel.as_posix()
    else:
        root, data_resolved, repo_resolved = _validate_bgm_root(Path(ctx.base), raw)
        try:
            target = (root / rel).resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"曲库路径解析失败（可能存在循环软链）: {raw}（{exc}）") from exc
        if target == root or not target.is_relative_to(root) or not target.is_relative_to(data_resolved):
            raise PermissionError(f"越界被拒（resolve 后不在 data/library/bgm/ 内）: {raw}")
        allowed_suffixes = ALLOWED_AUDIO_SUFFIXES
        display_path = f"data/library/bgm/{rel.as_posix()}"

    for p in (rel, target):
        sfx = p.suffix.casefold()
        if sfx not in allowed_suffixes:
            kind_desc = "音频" if area == "bgm" else "音视频"
            raise PermissionError(f"只允许{kind_desc} {sorted(allowed_suffixes)}，拒看: {raw}")
        hit = deny_dir_hit(p)
        if hit:
            raise PermissionError(
                f"读域硬排除 {hit}/（{sorted(READ_DENY_PARTS)} 与 view_image/read_artifact 同一清单），拒看: {raw}"
            )
        if p.name in READ_DENY_BASENAMES or p.name.endswith(".log.jsonl"):
            raise PermissionError(f"受限文件不可读: {raw}")

    if not target.is_file():
        raise FileNotFoundError(f"媒体文件不存在: {raw}")

    final_sfx = target.suffix.casefold()
    if final_sfx in ALLOWED_VIDEO_SUFFIXES:
        return _ResolvedMedia(
            target=target,
            root=root,
            repo_root=repo_resolved,
            kind="video",
            orig_mime=VIDEO_MIME_BY_SUFFIX[final_sfx],
            display_path=display_path,
        )
    return _ResolvedMedia(
        target=target,
        root=root,
        repo_root=repo_resolved,
        kind="audio",
        orig_mime=AUDIO_MIME_BY_SUFFIX[final_sfx],
        display_path=display_path,
    )


def inspect_media(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """`inspect_media` 工具实现：校验读域/格式/时长窗口，返回轻量元数据；媒体体在请求时纯投影。"""
    raw = str(args.get("path", "")).strip()
    area = str(args.get("area") or "episode").strip().lower()
    resolved = _resolve_media_path(raw, area, ctx)

    # 先哈希校验再探测，并在探测后复核读域边界与 sha256，阻断探测窗口内的文件替换/篡改竞态
    sha_before, size = _hash_file_bounded(resolved.target, max_bytes=MAX_FILE_BYTES)
    probe = probe_media_file(resolved.target, resolved.kind)

    resolved_after = _resolve_media_path(raw, area, ctx)
    if resolved_after.target != resolved.target or resolved_after.root != resolved.root:
        raise ValueError(f"媒体文件在探测期间路径发生变化或被软链替换，已中止校验: {raw}")
    sha_after, size_after = _hash_file_bounded(resolved_after.target, max_bytes=MAX_FILE_BYTES)
    if sha_after != sha_before or size_after != size:
        raise ValueError(f"媒体文件在探测期间内容发生变化，已中止校验: {raw}")

    window = plan_media_window(probe.duration_s, args.get("start"), args.get("duration"))
    needs_clip = window.is_subwindow or (size > MAX_INLINE_BYTES)
    wire_mime = "video/mp4" if (needs_clip and resolved.kind == "video") else resolved.orig_mime

    out: dict[str, Any] = {
        "path": resolved.display_path,
        "area": area,
        "kind": resolved.kind,
        "mime_type": wire_mime,
        "source_duration_s": probe.duration_s,
        "start_s": window.start_s,
        "duration_s": window.duration_s,
        "end_s": window.end_s,
        "clipped": needs_clip,
        "source_bytes": size,
        "has_audio": probe.has_audio,
        "note": (
            "媒体附在本批工具结果之后的宿主消息里（仅本回合附，最多 2 段；"
            "仅原生多模态协议/模型可读，结果仅作自查辅助不替代机器门禁与人工终审）"
        ),
        OUTCOME_MEDIA_KEY: {
            "abs_path": str(resolved.target),
            "allowed_root": str(resolved.root),
            "repo_root": str(resolved.repo_root) if resolved.repo_root is not None else "",
            "path": resolved.display_path,
            "area": area,
            "sha256": sha_before,
            "kind": resolved.kind,
            "mime_type": wire_mime,
            "source_mime_type": resolved.orig_mime,
            "start_s": window.start_s,
            "duration_s": window.duration_s,
            "end_s": window.end_s,
            "source_duration_s": probe.duration_s,
            "needs_clip": needs_clip,
        },
    }
    if probe.width is not None and probe.height is not None:
        out["width"] = probe.width
        out["height"] = probe.height
    if probe.fps is not None:
        out["fps"] = probe.fps
    if probe.sample_rate is not None:
        out["sample_rate"] = probe.sample_rate
    if probe.channels is not None:
        out["channels"] = probe.channels
    return out


def split_outcome(outcome: Any) -> tuple[Any, dict[str, Any] | None]:
    """把工具结果里的私有媒体键拆出来：返回 (给模型的结果, 媒体引用)。不 mutate 入参。"""
    if not isinstance(outcome, dict):
        return outcome, None
    result = outcome.get("result")
    if not isinstance(result, dict) or OUTCOME_MEDIA_KEY not in result:
        return outcome, None
    ref = result.get(OUTCOME_MEDIA_KEY)
    clean = {k: v for k, v in result.items() if k != OUTCOME_MEDIA_KEY}
    return {**outcome, "result": clean}, ref if isinstance(ref, dict) else None


def build_clip_ffmpeg_cmd(
    src: Path,
    dst: Path,
    *,
    kind: str,
    mime_type: str,
    start_s: float,
    duration_s: float,
    ffmpeg_exe: str | None = None,
) -> list[str]:
    """纯函数：构造确定性 `ffmpeg` 裁剪/限流转码命令（经 `pipeline.ffmpeg_env` 解析二进制）。"""
    exe = ffmpeg_exe or ffmpeg_env.ffmpeg_cmd_name(require_libass=False)
    base = [
        exe,
        "-v",
        "error",
        "-y",
        "-ss",
        f"{max(0.0, float(start_s)):.3f}",
        "-i",
        str(src),
        "-t",
        f"{float(duration_s):.3f}",
    ]
    if kind == "video":
        return [
            *base,
            "-map",
            "0:V:0",
            "-map",
            "0:a?",
            "-vf",
            "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "28",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            str(dst),
        ]
    norm_mime = mime_type.split(";", 1)[0].strip().lower()
    if norm_mime in ("audio/wav", "audio/x-wav"):
        return [*base, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(dst)]
    if norm_mime in ("audio/mpeg", "audio/mp3"):
        return [*base, "-vn", "-ac", "1", "-ar", "24000", "-c:a", "libmp3lame", "-b:a", "96k", str(dst)]
    if norm_mime in ("audio/mp4", "audio/x-m4a"):
        return [*base, "-vn", "-ac", "1", "-ar", "24000", "-c:a", "aac", "-b:a", "96k", str(dst)]
    if norm_mime == "audio/flac":
        return [*base, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "flac", str(dst)]
    raise ValueError(f"不支持的音频裁剪 MIME: {mime_type!r}")


def _clip_extension_for(kind: str, mime_type: str) -> tuple[str, str]:
    if kind == "video":
        return ".mp4", "video/mp4"
    norm = mime_type.split(";", 1)[0].strip().lower()
    mapping = {
        "audio/wav": (".wav", "audio/wav"),
        "audio/x-wav": (".wav", "audio/wav"),
        "audio/mpeg": (".mp3", "audio/mpeg"),
        "audio/mp3": (".mp3", "audio/mpeg"),
        "audio/mp4": (".m4a", "audio/mp4"),
        "audio/x-m4a": (".m4a", "audio/mp4"),
        "audio/flac": (".flac", "audio/flac"),
    }
    if norm not in mapping:
        raise ValueError(f"不支持的音频 MIME: {mime_type!r}")
    return mapping[norm]


def _run_ffmpeg_clip_in_dir(
    src: Path,
    tmp_dir: Path,
    *,
    kind: str,
    mime_type: str,
    start_s: float,
    duration_s: float,
    max_bytes: int,
    display_name: str,
) -> tuple[bytes, str]:
    ext, out_mime = _clip_extension_for(kind, mime_type)
    out_path = tmp_dir / f"clip{ext}"
    cmd = build_clip_ffmpeg_cmd(
        src,
        out_path,
        kind=kind,
        mime_type=out_mime,
        start_s=start_s,
        duration_s=duration_s,
    )
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=FFMPEG_TIMEOUT_S,
        )
    except FileNotFoundError as exc:
        raise OSError("未找到 ffmpeg，无法裁剪媒体窗口") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"ffmpeg 裁剪超时（>{FFMPEG_TIMEOUT_S:.0f}s）: {display_name}") from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:240]
        raise ValueError(f"ffmpeg 裁剪失败（退出 {proc.returncode}）: {err or display_name}")
    if not out_path.is_file():
        raise ValueError(f"ffmpeg 裁剪未生成输出文件: {display_name}")
    out_size = out_path.stat().st_size
    if out_size <= 0:
        raise ValueError(f"ffmpeg 裁剪输出为空: {display_name}")
    if out_size > max_bytes:
        raise ValueError(
            f"裁剪后媒体体积 {out_size} 字节超过单次传输上限 {max_bytes} 字节，请进一步缩短 duration"
        )
    return out_path.read_bytes(), out_mime


def clip_media_to_bytes(
    src: Path,
    *,
    kind: str,
    mime_type: str,
    start_s: float,
    duration_s: float,
    max_bytes: int = MAX_INLINE_BYTES,
) -> tuple[bytes, str]:
    """在临时目录运行真实 `ffmpeg` 裁剪并校验体积上限，退出后确定性清理临时文件。"""
    with tempfile.TemporaryDirectory(prefix="ava-media-clip-") as tmp_dir:
        return _run_ffmpeg_clip_in_dir(
            src,
            Path(tmp_dir),
            kind=kind,
            mime_type=mime_type,
            start_s=start_s,
            duration_s=duration_s,
            max_bytes=max_bytes,
            display_name=src.name,
        )


def _resolve_verified_ref_path(ref: dict[str, Any]) -> Path | None:
    """复核媒体引用仍严格落在允许读域内，未在 inspect 与附媒之间被替换为软链或逃逸目录。"""
    from pipeline.agent.tools import READ_DENY_BASENAMES, deny_dir_hit

    abs_path = str(ref.get("abs_path") or "")
    allowed_root_s = str(ref.get("allowed_root") or "")
    area = str(ref.get("area") or "")
    if not abs_path or not allowed_root_s or area not in ALLOWED_AREAS:
        return None
    try:
        allowed_root = Path(allowed_root_s).resolve()
        if area == "bgm":
            repo_root_s = str(ref.get("repo_root") or "")
            if not repo_root_s:
                return None
            bgm_root, _data_resolved, _repo_resolved = _validate_bgm_root(
                Path(repo_root_s), str(ref.get("path") or abs_path)
            )
            if bgm_root != allowed_root:
                return None
        src_path = Path(abs_path)
        if src_path.is_symlink():
            return None
        resolved_src = src_path.resolve()
    except (OSError, RuntimeError, ValueError, PermissionError):
        return None

    if resolved_src != src_path:
        return None
    if resolved_src == allowed_root or not resolved_src.is_relative_to(allowed_root):
        return None
    allowed_suffixes = ALLOWED_AUDIO_SUFFIXES if area == "bgm" else ALLOWED_MEDIA_SUFFIXES
    if resolved_src.suffix.casefold() not in allowed_suffixes:
        return None
    if deny_dir_hit(resolved_src) is not None:
        return None
    if resolved_src.name in READ_DENY_BASENAMES or resolved_src.name.endswith(".log.jsonl"):
        return None
    return resolved_src


def is_media_ref_fresh(ref: dict[str, Any]) -> bool:
    """校验历史媒体引用当前仍在允许读域内、未被软链替换且内容 `sha256` 未变。"""
    sha = str(ref.get("sha256") or "")
    if not sha:
        return False
    verified = _resolve_verified_ref_path(ref)
    if verified is None:
        return False
    try:
        sha_now, _ = _hash_file_bounded(verified, max_bytes=MAX_FILE_BYTES)
    except (OSError, RuntimeError, ValueError, PermissionError):
        return False
    return sha_now == sha


def _encode_media_ref(ref: dict[str, Any]) -> tuple[str, str, int] | None:
    """零 TOCTOU 附媒编码：复核读域边界 + O_NOFOLLOW 打开 + 同批字节验 sha 后直读或隔离快照裁剪。

    文件消失、被软链替换或内容已变更返回 None（绝不发旧媒体或逃逸文件）；裁剪/体积超限显式抛异常。
    """
    sha = str(ref.get("sha256") or "")
    kind = str(ref.get("kind") or "")
    wire_mime = str(ref.get("mime_type") or "")
    start_s = float(ref.get("start_s") or 0.0)
    duration_s = float(ref.get("duration_s") or 0.0)
    needs_clip = bool(ref.get("needs_clip"))
    if not sha or kind not in ("video", "audio") or not wire_mime:
        return None

    verified_src = _resolve_verified_ref_path(ref)
    if verified_src is None:
        return None

    try:
        fd = _open_regular_fd(verified_src)
    except (OSError, PermissionError):
        return None

    cache_key = (str(verified_src), sha, start_s, duration_s, wire_mime)
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if st.st_size <= 0 or st.st_size > MAX_FILE_BYTES:
            return None

        if cache_key in _CACHE:
            h = hashlib.sha256()
            total = 0
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_FILE_BYTES:
                    return None
                h.update(chunk)
            if total <= 0 or h.hexdigest() != sha:
                return None
            return _CACHE[cache_key]

        if not needs_clip and st.st_size <= MAX_INLINE_BYTES:
            raw = fh.read(MAX_INLINE_BYTES + 1)
            if not raw or len(raw) > MAX_INLINE_BYTES or hashlib.sha256(raw).hexdigest() != sha:
                return None
            out_bytes, out_mime = raw, wire_mime
        else:
            src_ext = verified_src.suffix.casefold() or _clip_extension_for(kind, wire_mime)[0]
            with tempfile.TemporaryDirectory(prefix="ava-media-clip-") as tmp_dir:
                tmp_path = Path(tmp_dir)
                snap_path = tmp_path / f"input{src_ext}"
                h = hashlib.sha256()
                copied = 0
                with snap_path.open("wb") as snap_fh:
                    while True:
                        chunk = fh.read(1 << 20)
                        if not chunk:
                            break
                        copied += len(chunk)
                        if copied > MAX_FILE_BYTES:
                            return None
                        h.update(chunk)
                        snap_fh.write(chunk)
                if copied <= 0 or h.hexdigest() != sha:
                    return None
                out_bytes, out_mime = _run_ffmpeg_clip_in_dir(
                    snap_path,
                    tmp_path,
                    kind=kind,
                    mime_type=wire_mime,
                    start_s=start_s,
                    duration_s=duration_s,
                    max_bytes=MAX_INLINE_BYTES,
                    display_name=verified_src.name,
                )

    b64 = base64.b64encode(out_bytes).decode("ascii")
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[cache_key] = (b64, out_mime, len(out_bytes))
    return _CACHE[cache_key]


def _is_host_attachment_user_msg(msg: dict[str, Any]) -> bool:
    """识别 `vision.attach_images` 或 `media.attach_media` 注入的宿主 user 消息，避免误判为新回合起点。"""
    content = msg.get("content")
    if not isinstance(content, list) or not content:
        return False
    first = content[0]
    if not isinstance(first, dict) or first.get("type") != "text":
        return False
    txt = str(first.get("text") or "")
    return txt.startswith(_HOST_IMAGE_PREFIX) or txt.startswith(_HOST_MEDIA_PREFIX)


def _turn_boundary(messages: list[Any]) -> int:
    """本回合起点：最后一条真正的人类 user 消息（跳过收尾/排队/文件同步/宿主附图等内部消息）。"""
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


def _current_turn_ref_indices(messages: list[Any]) -> list[int]:
    start = _turn_boundary(messages)
    return [
        i
        for i in range(start, len(messages))
        if isinstance(messages[i], dict)
        and messages[i].get("role") == "tool"
        and isinstance(messages[i].get(MEDIA_KEY), dict)
    ]


def has_turn_media(messages: list[Any]) -> bool:
    """当前回合是否存在待挂载的媒体引用（零磁盘 I/O）。"""
    return bool(_current_turn_ref_indices(messages))


def count_turn_media(messages: list[Any]) -> int:
    """统计当前回合实际上网挂载的媒体段数（封顶 `MAX_MEDIA_PER_TURN`，零磁盘 I/O）。"""
    return min(len(_current_turn_ref_indices(messages)), MAX_MEDIA_PER_TURN)


def estimate_turn_media_tokens(messages: list[Any]) -> int:
    """估算当前回合待挂载音视频的 token 预算（零磁盘 I/O，供上下文护栏计入）。"""
    refs = _current_turn_ref_indices(messages)
    if not refs:
        return 0
    kept = refs[-MAX_MEDIA_PER_TURN:]
    total = 0
    for idx in kept:
        ref = messages[idx][MEDIA_KEY]
        kind = str(ref.get("kind") or "")
        dur = max(0.0, float(ref.get("duration_s") or 0.0))
        rate = EST_TOKENS_PER_VIDEO_SECOND if kind == "video" else EST_TOKENS_PER_AUDIO_SECOND
        total += math.ceil(dur * rate)
    return total


def preflight_check_turn_media(
    messages: list[Any],
    cfg: Any,
    purpose: str | None,
    *,
    error_cls: type[Exception] | None = None,
) -> None:
    """发包与裁剪前的能力硬守卫：本回合所有保留媒体引用须先通过模型/协议能力核查。"""
    refs = _current_turn_ref_indices(messages)
    if not refs:
        return
    for idx in refs[-MAX_MEDIA_PER_TURN:]:
        ref = messages[idx][MEDIA_KEY]
        media_caps.assert_media_capability(
            cfg,
            purpose,
            str(ref.get("kind") or ""),
            mime_type=str(ref.get("mime_type") or ""),
            error_cls=error_cls,
        )


def _format_budget_bytes(num_bytes: int) -> str:
    mb = 1024 * 1024
    if num_bytes >= mb and num_bytes % mb == 0:
        return f"{num_bytes // mb} MB"
    if num_bytes >= mb:
        return f"{num_bytes / mb:.1f} MB"
    if num_bytes >= 1024:
        return f"{max(1, round(num_bytes / 1024))} KB"
    return f"{num_bytes} B"


def attach_media(
    messages: list[Any],
    *,
    omitted_tool_call_ids: set[str] | None = None,
) -> list[Any]:
    """请求时媒体纯投影。没有本回合媒体 → 原样返回同一个列表对象；绝不修改原 messages / session.jsonl。

    行为对齐 `vision.attach_images`：
    - 仅附本回合内最后 `MAX_MEDIA_PER_TURN`（2）段，且合计原始字节不超过 `MAX_TURN_INLINE_BYTES`（14 MB，优先保留最新段）；
    - 在每批连续 `role:"tool"` 消息之后插入一条宿主 `role:"user"` 消息；
    - 每段校验读域边界与 `sha256` 未变后再直读或隔离快照裁剪编码为 `media_inline` 部件。
    """
    refs = _current_turn_ref_indices(messages)
    if not refs:
        return messages
    kept_indices = refs[-MAX_MEDIA_PER_TURN:]
    keep = set(kept_indices)

    # 从最新到较早依次编码并扣减单回合总内联字节预算（优先保留最新媒体，低于 Gemini 20 MB 内联总顶棚）
    encoded_by_idx: dict[int, tuple[str, str, int] | None] = {}
    budget_omitted: set[int] = set()
    used_turn_bytes = 0
    for idx in reversed(kept_indices):
        enc = _encode_media_ref(messages[idx][MEDIA_KEY])
        encoded_by_idx[idx] = enc
        if enc is None:
            continue
        _b64, _wire_mime, raw_len = enc
        if used_turn_bytes + raw_len > MAX_TURN_INLINE_BYTES:
            budget_omitted.add(idx)
        else:
            used_turn_bytes += raw_len

    def _record_omitted(msg: dict[str, Any]) -> None:
        if omitted_tool_call_ids is not None:
            cid = str(msg.get("tool_call_id") or "")
            if cid:
                omitted_tool_call_ids.add(cid)

    refs_set = set(refs)
    out: list[Any] = []
    pending: list[dict[str, Any]] = []
    for i, m in enumerate(messages):
        out.append(m)
        if i in refs_set:
            ref = m[MEDIA_KEY]
            label = str(ref.get("path") or ref.get("abs_path") or "")
            if i not in keep:
                _record_omitted(m)
                pending.append({
                    "type": "text",
                    "text": (
                        f"{label}：本回合较早查看过的媒体，已省略（单回合最多附 {MAX_MEDIA_PER_TURN} 段）；"
                        "需要再看请重新调用 inspect_media"
                    ),
                })
            else:
                enc = encoded_by_idx.get(i)
                if enc is None:
                    _record_omitted(m)
                    pending.append({
                        "type": "text",
                        "text": f"{label}：查看之后文件变了或不在了，不附旧媒体；需要现状请重新调用 inspect_media",
                    })
                elif i in budget_omitted:
                    _record_omitted(m)
                    pending.append({
                        "type": "text",
                        "text": (
                            f"{label}：本回合较早查看过的媒体，已省略（本回合内联媒体总预算上限 "
                            f"{_format_budget_bytes(MAX_TURN_INLINE_BYTES)}，已优先保留最新媒体）；"
                            "需要再看请缩短窗口或重新调用 inspect_media"
                        ),
                    })
                else:
                    b64, wire_mime, raw_len = enc
                    kind = str(ref.get("kind") or "")
                    kind_zh = "视频" if kind == "video" else "音频"
                    start_s = float(ref.get("start_s") or 0.0)
                    dur_s = float(ref.get("duration_s") or 0.0)
                    end_s = float(ref.get("end_s") or (start_s + dur_s))
                    kb = max(1, round(raw_len / 1024))
                    pending.append({
                        "type": "text",
                        "text": (
                            f"{label}（{kind_zh}，窗口 {start_s:.2f}s–{end_s:.2f}s，"
                            f"时长 {dur_s:.2f}s，{wire_mime}，约 {kb} KB）："
                        ),
                    })
                    pending.append({
                        "type": MEDIA_PART_TYPE,
                        "kind": kind,
                        "mime_type": wire_mime,
                        "data": b64,
                    })
        nxt = messages[i + 1] if i + 1 < len(messages) else None
        batch_ends = not (isinstance(nxt, dict) and nxt.get("role") == "tool")
        if pending and isinstance(m, dict) and m.get("role") == "tool" and batch_ends:
            out.append({
                "role": "user",
                "content": [
                    {"type": "text", "text": f"{_HOST_MEDIA_PREFIX} inspect_media 的结果："},
                    *pending,
                ],
            })
            pending = []
    return out
