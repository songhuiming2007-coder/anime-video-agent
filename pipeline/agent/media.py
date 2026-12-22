"""原生多模态看短片与听音频（M1 / ADR-0034 / D186）：`inspect_media` 工具与请求时纯投影。

核心纪律：
1. `session.jsonl` 与对话历史仅记录路径、时间窗、指纹、模态与元信息（消息内部键 `_ava_media`），
   媒体二进制与 Base64 永不落盘进会话史或工具帧；
2. 仅在**紧邻该批 `inspect_media` 调用的下一步模型请求**挂载媒体（单批最多 2 段、合计原始字节 <= 14 MB），
   同回合后续非媒体步骤绝不重复重传旧视频；单段时长 <= 30 秒，超长文件必须显式传 `start`/`duration` 裁剪窗；
3. 三域双端 `resolve()` 白名单（`episode` 当期目录、`raw` 只读原片库 `data/library/raw/`、`bgm` 只读曲库
   `data/library/bgm/`），硬排除 `READ_DENY_PARTS` 与 `READ_DENY_BASENAMES`，阻断软链逃逸；
4. 能力校验前置到 `inspect_media` 执行期返回 `ok: false` 让模型平滑回落 `view_image`，发包前 `media_caps` 硬守卫
   与四家线协议继续保留为纵深兜底防线，绝不静默丢弃；
5. 裁剪视频默认在左上角叠加原片绝对时间码（`HH:MM:SS.mmm`，可经 `timestamp_overlay=false` 关闭），并附文字时间映射。
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pipeline import ffmpeg_env
from pipeline.agent import media_caps, media_paths

# 工具结果里的私有键：由 `loop_types.tool_message` 拆至消息内部键 `MEDIA_KEY`，绝不进模型可见 JSON 或工具帧
OUTCOME_MEDIA_KEY = "_media"
# 消息内部键（`settings._INTERNAL_KEYS` 收录，进线协议前剥除）
MEDIA_KEY = "_ava_media"
MEDIA_PART_TYPE = media_caps.MEDIA_PART_TYPE

ALLOWED_AREAS = media_paths.ALLOWED_AREAS
ALLOWED_VIDEO_SUFFIXES = media_paths.ALLOWED_VIDEO_SUFFIXES
ALLOWED_AUDIO_SUFFIXES = media_paths.ALLOWED_AUDIO_SUFFIXES
ALLOWED_MEDIA_SUFFIXES = media_paths.ALLOWED_MEDIA_SUFFIXES
VIDEO_MIME_BY_SUFFIX = media_paths.VIDEO_MIME_BY_SUFFIX
AUDIO_MIME_BY_SUFFIX = media_paths.AUDIO_MIME_BY_SUFFIX

MAX_CLIP_DURATION_S = 30.0
MIN_CLIP_DURATION_S = 0.1
MAX_FILE_BYTES = media_paths.MAX_FILE_BYTES
MAX_RAW_FILE_BYTES = media_paths.MAX_RAW_FILE_BYTES
MAX_INLINE_BYTES = 12 * 1024 * 1024      # 单段内联载荷上限 12 MB（Base64 约 16 MB，低于 Gemini 20 MB 限制）
MAX_TURN_INLINE_BYTES = 14 * 1024 * 1024  # 单批全部保留段合计原始字节上限 14 MB（Base64 约 18.7 MB < Gemini 20 MB 顶棚）
MAX_MEDIA_PER_TURN = 2                   # 单批最多附最近 2 段音视频，控制 token 与时延上界
FFMPEG_TIMEOUT_S = 60.0
FFPROBE_TIMEOUT_S = 20.0

# Token 估算口径（Gemini 官方视频约 263–300 tok/s、音频约 32 tok/s）
EST_TOKENS_PER_VIDEO_SECOND = 300
EST_TOKENS_PER_AUDIO_SECOND = 32

_HOST_IMAGE_PREFIX = "[宿主附图，不是人发的消息]"
_HOST_MEDIA_PREFIX = "[宿主附媒体，不是人发的消息]"

# (abs_path, fingerprint, start_s, duration_s, wire_mime, timestamp_overlay) -> (b64_data, wire_mime, raw_bytes_len, overlay_applied)
_CACHE: dict[tuple[str, str, float, float, str, bool], tuple[str, str, int, bool]] = {}
_CACHE_MAX = 8

INSPECT_MEDIA_SCHEMA: dict[str, Any] = {
    "name": "inspect_media",
    "side_effect": False,
    "adr": "ADR-0034",
    "description": (
        "查看受控短片或试听音频（视频 .mp4/.mov/.webm/.mkv，音频 .wav/.mp3/.m4a/.flac；只读免卡）。"
        "支持三种读域：area=\"episode\"（默认，当期目录，硬排除 03-audio/、04-patch/、session-trash/、script-sync/）；"
        "area=\"raw\"（只读原片库 data/library/raw/，无需先手工拷贝或切临时文件到 _scratch/，支持 .mkv 与整集原盘按时间窗裁剪）；"
        "area=\"bgm\"（只读曲库 data/library/bgm/ 内音频）。"
        "硬限制：①单段时长上限 30 秒，超长文件必须同时传 start 与 duration；"
        "②单批最多附 2 段且合计原始体积上限 14 MB，切勿单次并发调用超过 2 段（超出的较早段会被省略）；"
        "③媒体仅在紧邻本批调用的下一次推理附上（不跨步重复携带），需再看请重调；"
        "④裁剪视频默认在左上角叠加原片绝对时间码（HH:MM:SS.mmm，可设 timestamp_overlay=false 关闭）。"
        "仅支持原生多模态的模型/协议可用（不支持时直接返回错误便于回落 view_image 抽帧）；"
        "结果仅作自查辅助，不替代机器质检门禁（pipeline.qc）与 03.5/05 人工终审。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": (
                    "相对路径：area=episode 时相对当期目录（如 motion/_scratch/splice-seg3.mp4），"
                    "area=raw 时相对 data/library/raw/（如 番名/S01/ep01.mp4 或 .mkv），"
                    "area=bgm 时相对 data/library/bgm/（如 track.mp3）"
                ),
            },
            "area": {
                "type": "string",
                "enum": ["episode", "raw", "bgm"],
                "description": (
                    "读域：episode（默认，当期目录音视频）、"
                    "raw（data/library/raw/ 只读原片库音视频）或 "
                    "bgm（data/library/bgm/ 曲库音频）"
                ),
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
            "timestamp_overlay": {
                "type": "boolean",
                "description": "可选，裁剪视频窗口时是否在左上角叠加原片绝对时间码（默认 true）",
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


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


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


def _compute_fingerprint(path: Path, area: str) -> tuple[str, int, str]:
    """按读域计算文件新鲜度指纹：episode/bgm 走全量 sha256，raw 走毫秒级三段采样指纹。"""
    if area == "raw":
        fp, size = media_paths.fingerprint_raw_file(path, max_bytes=MAX_RAW_FILE_BYTES)
        return fp, size, "raw_sample"
    sha, size = media_paths.hash_file_bounded(path, max_bytes=MAX_FILE_BYTES)
    return sha, size, "sha256"


def inspect_media(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """`inspect_media` 工具实现：校验读域/模型能力/格式/时长窗口，返回轻量元数据；媒体体在请求时纯投影。"""
    raw = str(args.get("path", "")).strip()
    area = str(args.get("area") or "episode").strip().lower()
    raw_overlay = args.get("timestamp_overlay")
    if raw_overlay is None:
        timestamp_overlay = True
    elif isinstance(raw_overlay, bool):
        timestamp_overlay = raw_overlay
    else:
        raise ValueError(f"timestamp_overlay 必须是布尔值，收到: {raw_overlay!r}")

    resolved = media_paths.resolve_media_path(raw, area, ctx)

    # D186 P0：能力校验前置到工具执行期，不支持时直接返回错误让模型当场回落 view_image，避免假成功后再硬杀整回合
    # 音频裁剪前后永不改 MIME，可直接带上 orig_mime 在全盘哈希/ffprobe 前即拦截不支持的音频格式（如 OpenAI 拒 .flac/.m4a）
    llm_cfg = getattr(ctx, "llm_config", None)
    llm_purpose = getattr(ctx, "llm_purpose", None)
    if llm_cfg is not None:
        coarse_mime = resolved.orig_mime if resolved.kind == "audio" else None
        coarse_decision = media_caps.check_media_capability(
            llm_cfg, llm_purpose, resolved.kind, mime_type=coarse_mime
        )
        if not coarse_decision.supported:
            raise PermissionError(coarse_decision.reason)

    # 先校验指纹再探测，探测后复核读域边界与指纹，阻断探测窗口内的文件替换/篡改竞态
    fp_before, size, fp_mode = _compute_fingerprint(resolved.target, area)
    probe = probe_media_file(resolved.target, resolved.kind)

    resolved_after = media_paths.resolve_media_path(raw, area, ctx)
    if resolved_after.target != resolved.target or resolved_after.root != resolved.root:
        raise ValueError(f"媒体文件在探测期间路径发生变化或被软链替换，已中止校验: {raw}")
    fp_after, size_after, _ = _compute_fingerprint(resolved_after.target, area)
    if fp_after != fp_before or size_after != size:
        raise ValueError(f"媒体文件在探测期间内容发生变化，已中止校验: {raw}")

    window = plan_media_window(probe.duration_s, args.get("start"), args.get("duration"))
    must_transcode = resolved.orig_mime == "video/x-matroska"
    needs_clip = window.is_subwindow or (size > MAX_INLINE_BYTES) or must_transcode
    wire_mime = "video/mp4" if (needs_clip and resolved.kind == "video") else resolved.orig_mime

    if llm_cfg is not None:
        fine_decision = media_caps.check_media_capability(
            llm_cfg, llm_purpose, resolved.kind, mime_type=wire_mime
        )
        if not fine_decision.supported:
            raise PermissionError(fine_decision.reason)

    use_overlay = bool(
        timestamp_overlay
        and resolved.kind == "video"
        and needs_clip
        and media_paths.ffmpeg_has_drawtext(ffmpeg_env.ffmpeg_cmd_name(require_libass=False))
    )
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
        "timestamp_overlay": use_overlay,
        "source_bytes": size,
        "has_audio": probe.has_audio,
        "note": (
            "媒体附在紧邻本批工具结果之后的下一次推理（仅当前批附，最多 2 段 / 总预算 14 MB；"
            "裁剪视频默认叠加原片时间码，若运行环境缺字体将自动回退无水印，以附媒头说明为准；"
            "仅原生多模态协议/模型可读，结果仅作自查辅助不替代机器门禁与人工终审）"
        ),
        OUTCOME_MEDIA_KEY: {
            "abs_path": str(resolved.target),
            "allowed_root": str(resolved.root),
            "repo_root": str(resolved.repo_root) if resolved.repo_root is not None else "",
            "path": resolved.display_path,
            "area": area,
            "sha256": fp_before,
            "fingerprint_mode": fp_mode,
            "kind": resolved.kind,
            "mime_type": wire_mime,
            "source_mime_type": resolved.orig_mime,
            "start_s": window.start_s,
            "duration_s": window.duration_s,
            "end_s": window.end_s,
            "source_duration_s": probe.duration_s,
            "needs_clip": needs_clip,
            "timestamp_overlay": use_overlay,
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
    timestamp_overlay: bool = False,
) -> list[str]:
    """纯函数：构造确定性 `ffmpeg` 裁剪/限流转码命令（可选左上角叠加原片绝对时间码）。"""
    exe = ffmpeg_exe or ffmpeg_env.ffmpeg_cmd_name(require_libass=False)
    start_val = max(0.0, float(start_s))
    base = [
        exe,
        "-v",
        "error",
        "-y",
        "-ss",
        f"{start_val:.3f}",
        "-i",
        str(src),
        "-t",
        f"{float(duration_s):.3f}",
    ]
    if kind == "video":
        vf = "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"
        if timestamp_overlay:
            vf += (
                f",drawtext=text='%{{pts\\:hms\\:{start_val:.3f}}}'"
                ":x=10:y=10:fontsize=max(12\\,min(26\\,h/24))"
                ":fontcolor=white:box=1:boxcolor=black@0.65:boxborderw=4"
            )
        return [
            *base,
            "-map",
            "0:V:0",
            "-map",
            "0:a?",
            "-vf",
            vf,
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
    timestamp_overlay: bool = False,
    pass_fds: tuple[int, ...] = (),
) -> tuple[bytes, str, bool]:
    ext, out_mime = _clip_extension_for(kind, mime_type)
    out_path = tmp_dir / f"clip{ext}"
    ffmpeg_exe = ffmpeg_env.ffmpeg_cmd_name(require_libass=False)
    overlay_applied = bool(
        timestamp_overlay and kind == "video" and media_paths.ffmpeg_has_drawtext(ffmpeg_exe)
    )
    overlay_candidates = (True, False) if overlay_applied else (False,)
    final_overlay = False
    proc: subprocess.CompletedProcess[str] | None = None
    for try_overlay in overlay_candidates:
        for fd in pass_fds:
            os.lseek(fd, 0, os.SEEK_SET)
        cmd = build_clip_ffmpeg_cmd(
            src,
            out_path,
            kind=kind,
            mime_type=out_mime,
            start_s=start_s,
            duration_s=duration_s,
            ffmpeg_exe=ffmpeg_exe,
            timestamp_overlay=try_overlay,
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
                pass_fds=pass_fds,
            )
        except FileNotFoundError as exc:
            raise OSError("未找到 ffmpeg，无法裁剪媒体窗口") from exc
        except subprocess.TimeoutExpired as exc:
            raise ValueError(f"ffmpeg 裁剪超时（>{FFMPEG_TIMEOUT_S:.0f}s）: {display_name}") from exc
        if proc.returncode == 0:
            final_overlay = try_overlay
            break
    assert proc is not None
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
    return out_path.read_bytes(), out_mime, final_overlay


def clip_media_to_bytes(
    src: Path,
    *,
    kind: str,
    mime_type: str,
    start_s: float,
    duration_s: float,
    max_bytes: int = MAX_INLINE_BYTES,
    timestamp_overlay: bool = False,
) -> tuple[bytes, str]:
    """在临时目录运行真实 `ffmpeg` 裁剪并校验体积上限，退出后确定性清理临时文件。"""
    with tempfile.TemporaryDirectory(prefix="ava-media-clip-") as tmp_dir:
        out_bytes, out_mime, _ = _run_ffmpeg_clip_in_dir(
            src,
            Path(tmp_dir),
            kind=kind,
            mime_type=mime_type,
            start_s=start_s,
            duration_s=duration_s,
            max_bytes=max_bytes,
            display_name=src.name,
            timestamp_overlay=timestamp_overlay,
        )
        return out_bytes, out_mime


def is_media_ref_fresh(ref: dict[str, Any]) -> bool:
    """校验历史媒体引用当前仍在允许读域内、未被软链替换且内容指纹未变。"""
    expected_fp = str(ref.get("sha256") or "")
    area = str(ref.get("area") or "")
    fp_mode = str(ref.get("fingerprint_mode") or ("raw_sample" if area == "raw" else "sha256"))
    if not expected_fp:
        return False
    verified = media_paths.resolve_verified_ref_path(ref)
    if verified is None:
        return False
    try:
        if fp_mode == "raw_sample":
            fp_now, _ = media_paths.fingerprint_raw_file(verified, max_bytes=MAX_RAW_FILE_BYTES)
        else:
            fp_now, _ = media_paths.hash_file_bounded(verified, max_bytes=MAX_FILE_BYTES)
    except (OSError, RuntimeError, ValueError, PermissionError):
        return False
    return fp_now == expected_fp


def _put_cache(
    key: tuple[str, str, float, float, str, bool],
    val: tuple[str, str, int, bool],
) -> tuple[str, str, int, bool]:
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[key] = val
    return val


def _encode_raw_media_ref(
    verified_src: Path,
    ref: dict[str, Any],
    *,
    expected_fp: str,
    kind: str,
    wire_mime: str,
    start_s: float,
    duration_s: float,
    needs_clip: bool,
    timestamp_overlay: bool,
) -> tuple[str, str, int, bool] | None:
    """原片库零 TOCTOU 编码：全程持有单次 O_NOFOLLOW 打开的 fd，经 /dev/fd/<fd> 锁死内核 inode 裁剪（零整集拷贝）。"""
    try:
        fd = media_paths.open_regular_fd(verified_src)
    except (OSError, PermissionError):
        return None

    try:
        try:
            fp_before, size = media_paths.fingerprint_raw_fd(
                fd, verified_src.name, max_bytes=MAX_RAW_FILE_BYTES
            )
        except (OSError, RuntimeError, ValueError, PermissionError):
            return None
        if fp_before != expected_fp:
            return None

        cache_key = (str(verified_src), expected_fp, start_s, duration_s, wire_mime, timestamp_overlay)
        if cache_key in _CACHE:
            return _CACHE[cache_key]

        overlay_applied = False
        if not needs_clip and size <= MAX_INLINE_BYTES:
            os.lseek(fd, 0, os.SEEK_SET)
            chunks: list[bytes] = []
            total = 0
            while total <= MAX_INLINE_BYTES:
                part = os.read(fd, min(1 << 20, MAX_INLINE_BYTES + 1 - total))
                if not part:
                    break
                chunks.append(part)
                total += len(part)
            raw = b"".join(chunks)
            if not raw or len(raw) > MAX_INLINE_BYTES:
                return None
            out_bytes, out_mime = raw, wire_mime
        else:
            dev_fd_path = Path(f"/dev/fd/{fd}")
            use_dev_fd = dev_fd_path.exists()
            with tempfile.TemporaryDirectory(prefix="ava-media-clip-") as tmp_dir:
                out_bytes, out_mime, overlay_applied = _run_ffmpeg_clip_in_dir(
                    dev_fd_path if use_dev_fd else verified_src,
                    Path(tmp_dir),
                    kind=kind,
                    mime_type=wire_mime,
                    start_s=start_s,
                    duration_s=duration_s,
                    max_bytes=MAX_INLINE_BYTES,
                    display_name=verified_src.name,
                    timestamp_overlay=timestamp_overlay,
                    pass_fds=(fd,) if use_dev_fd else (),
                )

        # 对同一已持有 fd 复核指纹未在编码期间原地修改
        try:
            fp_after, _ = media_paths.fingerprint_raw_fd(
                fd, verified_src.name, max_bytes=MAX_RAW_FILE_BYTES
            )
        except (OSError, RuntimeError, ValueError, PermissionError):
            return None
        if fp_after != expected_fp:
            return None
    finally:
        os.close(fd)

    b64 = base64.b64encode(out_bytes).decode("ascii")
    return _put_cache(cache_key, (b64, out_mime, len(out_bytes), overlay_applied))


def _encode_media_ref(ref: dict[str, Any]) -> tuple[str, str, int, bool] | None:
    """附媒编码：复核读域边界 + 指纹/sha 验真后直读或隔离快照裁剪。

    文件消失、被软链替换或内容已变更返回 None（绝不发旧媒体或逃逸文件）；裁剪/体积超限显式抛异常。
    """
    sha = str(ref.get("sha256") or "")
    area = str(ref.get("area") or "")
    fp_mode = str(ref.get("fingerprint_mode") or ("raw_sample" if area == "raw" else "sha256"))
    kind = str(ref.get("kind") or "")
    wire_mime = str(ref.get("mime_type") or "")
    start_s = float(ref.get("start_s") or 0.0)
    duration_s = float(ref.get("duration_s") or 0.0)
    needs_clip = bool(ref.get("needs_clip"))
    timestamp_overlay = bool(ref.get("timestamp_overlay"))
    if not sha or kind not in ("video", "audio") or not wire_mime:
        return None

    verified_src = media_paths.resolve_verified_ref_path(ref)
    if verified_src is None:
        return None

    if fp_mode == "raw_sample":
        return _encode_raw_media_ref(
            verified_src,
            ref,
            expected_fp=sha,
            kind=kind,
            wire_mime=wire_mime,
            start_s=start_s,
            duration_s=duration_s,
            needs_clip=needs_clip,
            timestamp_overlay=timestamp_overlay,
        )

    try:
        fd = media_paths.open_regular_fd(verified_src)
    except (OSError, PermissionError):
        return None

    cache_key = (str(verified_src), sha, start_s, duration_s, wire_mime, timestamp_overlay)
    overlay_applied = False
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
                out_bytes, out_mime, overlay_applied = _run_ffmpeg_clip_in_dir(
                    snap_path,
                    tmp_path,
                    kind=kind,
                    mime_type=wire_mime,
                    start_s=start_s,
                    duration_s=duration_s,
                    max_bytes=MAX_INLINE_BYTES,
                    display_name=verified_src.name,
                    timestamp_overlay=timestamp_overlay,
                )

    b64 = base64.b64encode(out_bytes).decode("ascii")
    return _put_cache(cache_key, (b64, out_mime, len(out_bytes), overlay_applied))


def _is_host_attachment_user_msg(msg: dict[str, Any]) -> bool:
    """识别 `vision.attach_images` 或 `media.attach_media` 注入的宿主 user 消息，避免误判批次边界。"""
    content = msg.get("content")
    if not isinstance(content, list) or not content:
        return False
    first = content[0]
    if not isinstance(first, dict) or first.get("type") != "text":
        return False
    txt = str(first.get("text") or "")
    return txt.startswith(_HOST_IMAGE_PREFIX) or txt.startswith(_HOST_MEDIA_PREFIX)


def _is_trailing_internal_user_msg(msg: Any) -> bool:
    """识别可尾随在最新工具批之后的宿主内部 user 消息（收尾/排队/文件同步/切换模型/宿主附图）。"""
    from pipeline.agent import compact, llm

    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    return (
        llm.WRAPUP_KEY in msg
        or llm.STEER_KEY in msg
        or compact.FILE_SYNC_KEY in msg
        or compact.MODEL_HANDOFF_KEY in msg
        or _is_host_attachment_user_msg(msg)
    )


def active_media_indices(messages: list[Any]) -> list[int]:
    """返回最新待消费工具批内的全部媒体 tool 消息索引（仅紧邻下一步挂载，不跨步重传）。"""
    pos = len(messages) - 1
    while pos >= 0 and _is_trailing_internal_user_msg(messages[pos]):
        pos -= 1
    if pos < 0 or not (isinstance(messages[pos], dict) and messages[pos].get("role") == "tool"):
        return []

    found: list[int] = []
    while pos >= 0:
        m = messages[pos]
        if isinstance(m, dict) and m.get("role") == "tool":
            if isinstance(m.get(MEDIA_KEY), dict):
                found.append(pos)
            pos -= 1
        elif isinstance(m, dict) and _is_host_attachment_user_msg(m):
            pos -= 1
        else:
            break
    found.reverse()
    return found


def has_turn_media(messages: list[Any]) -> bool:
    """当前待发请求是否存在紧邻工具批的待挂载媒体引用（零磁盘 I/O）。"""
    return bool(active_media_indices(messages))


def count_turn_media(messages: list[Any]) -> int:
    """统计当前待发请求实际挂载的媒体段数（封顶 `MAX_MEDIA_PER_TURN`，零磁盘 I/O）。"""
    return min(len(active_media_indices(messages)), MAX_MEDIA_PER_TURN)


def estimate_turn_media_tokens(messages: list[Any]) -> int:
    """估算当前待发请求待挂载音视频的 token 预算（零磁盘 I/O，供上下文护栏计入）。"""
    refs = active_media_indices(messages)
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
    """发包与裁剪前的能力硬守卫：当前待挂载媒体引用须先通过模型/协议能力核查。"""
    refs = active_media_indices(messages)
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
    """请求时媒体纯投影。无当前批待挂载媒体 → 原样返回同一个列表对象；绝不修改原 messages / session.jsonl。

    行为：
    - 仅附紧邻当前请求的最新工具批内最后 `MAX_MEDIA_PER_TURN`（2）段，且合计原始字节不超过 `MAX_TURN_INLINE_BYTES`（14 MB，优先保留最新段）；
    - 同回合后续非媒体步骤绝不重复重传旧视频；
    - 在该批连续 `role:"tool"` 消息之后插入一条宿主 `role:"user"` 消息；
    - 每段校验读域边界与指纹未变后再编码为 `media_inline` 部件，裁窗视频附带原片绝对时间码映射说明。
    """
    refs = active_media_indices(messages)
    if not refs:
        return messages
    kept_indices = refs[-MAX_MEDIA_PER_TURN:]
    keep = set(kept_indices)

    # 从最新到较早依次编码并扣减单批总内联字节预算（优先保留最新媒体，低于 Gemini 20 MB 内联总顶棚）
    encoded_by_idx: dict[int, tuple[str, str, int, bool] | None] = {}
    budget_omitted: set[int] = set()
    used_turn_bytes = 0
    for idx in reversed(kept_indices):
        enc = _encode_media_ref(messages[idx][MEDIA_KEY])
        encoded_by_idx[idx] = enc
        if enc is None:
            continue
        _b64, _wire_mime, raw_len, _overlay = enc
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
                        f"{label}：本批较早查看的媒体，已省略（单批最多附 {MAX_MEDIA_PER_TURN} 段）；"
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
                            f"{label}：本批较早查看的媒体，已省略（单批内联媒体总预算上限 "
                            f"{_format_budget_bytes(MAX_TURN_INLINE_BYTES)}，已优先保留最新媒体）；"
                            "需要再看请缩短窗口或重新调用 inspect_media"
                        ),
                    })
                else:
                    b64, wire_mime, raw_len, overlay_applied = enc
                    kind = str(ref.get("kind") or "")
                    kind_zh = "视频" if kind == "video" else "音频"
                    start_s = float(ref.get("start_s") or 0.0)
                    dur_s = float(ref.get("duration_s") or 0.0)
                    end_s = float(ref.get("end_s") or (start_s + dur_s))
                    kb = max(1, round(raw_len / 1024))
                    tc_note = ""
                    if start_s > 1e-6:
                        tc_note = f"，片段第 t 秒对应原片 {start_s:.2f}+t 秒"
                    if overlay_applied:
                        tc_note += "，左上角已叠加原片时间码"
                    pending.append({
                        "type": "text",
                        "text": (
                            f"{label}（{kind_zh}，原片窗口 {start_s:.2f}s–{end_s:.2f}s，"
                            f"时长 {dur_s:.2f}s{tc_note}，{wire_mime}，约 {kb} KB）："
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
