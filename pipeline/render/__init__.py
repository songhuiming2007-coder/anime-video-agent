"""pipeline.render: 画面切片缓存、字幕排版与 ASS 生成、BGM/原声混音及成片压制流水线。"""

from __future__ import annotations

from pipeline.pkg_facade import build_owner_map, install_facade
from . import probe, video_ops, subtitles, audio, orchestrator

_SUBMODULES = (probe, video_ops, subtitles, audio, orchestrator)
_COMPAT_ALIASES = {
    "_DEFAULT_DURATION": (probe, "DEFAULT_DURATION"),
    "_DEFAULT_FINAL_VIDEO_ENCODER_ARGS": (video_ops, "DEFAULT_FINAL_VIDEO_ENCODER_ARGS"),
    "_DEFAULT_FRAME_COUNT": (probe, "DEFAULT_FRAME_COUNT"),
    "_DEFAULT_FRAME_TIME": (probe, "DEFAULT_FRAME_TIME"),
    "_DEFAULT_PROBE_SOURCE": (probe, "DEFAULT_PROBE_SOURCE"),
    "_DEFAULT_SOURCE_PATH": (probe, "DEFAULT_SOURCE_PATH"),
    "_DEFAULT_STILL_FRAMES": (video_ops, "DEFAULT_STILL_FRAMES"),
    "_DEFAULT_TAIL_GAP": (probe, "DEFAULT_TAIL_GAP"),
    "_VT_PROBE_QUALITY": (probe, "VT_PROBE_QUALITY"),
    "_atomic_cache_produce": (probe, "atomic_cache_produce"),
    "_bgm_list": (audio, "bgm_list"),
    "_bgm_plan": (audio, "bgm_plan_impl"),
    "_cleanup_stale_tmps": (probe, "cleanup_stale_tmps"),
    "_clip_cache_key": (probe, "clip_cache_key"),
    "_concat_entry": (probe, "concat_entry"),
    "_concat_manifest_key": (probe, "concat_manifest_key"),
    "_format_video_sig": (probe, "format_video_sig"),
    "_fps_to_frame_time": (probe, "fps_to_frame_time"),
    "_hhmmss_to_sec": (probe, "hhmmss_to_sec_impl"),
    "_load_source_specs": (probe, "load_source_specs"),
    "_match_video_sig": (probe, "match_video_sig"),
    "_maybe_music_plan": (audio, "maybe_music_plan"),
    "_prepare_audio": (audio, "prepare_audio"),
    "_probe_cut_result": (probe, "probe_cut_result"),
    "_probe_source": (probe, "probe_source_impl"),
    "_probe_source_spec": (probe, "probe_source_spec"),
    "_prune_clip_cache": (probe, "prune_clip_cache"),
    "_resolve_tag": (probe, "resolve_tag_impl"),
    "_should_parallel_audio": (probe, "should_parallel_audio"),
    "_source_path": (probe, "source_path"),
    "_source_record": (probe, "source_record_impl"),
    "_source_stat": (probe, "source_stat"),
    "_spec_has_video_meta": (probe, "spec_has_video_meta"),
    "_src_cache_key": (probe, "src_cache_key"),
    "_still_cache_key": (probe, "still_cache_key"),
    "_still_frames": (video_ops, "still_frames"),
    "_verify_cached_clip": (probe, "verify_cached_clip"),
    "_video_tail_gap": (probe, "video_tail_gap"),
    "FOREGROUND_LUFS": (audio, "FOREGROUND_LUFS"),
    "SOUNDBITE_LUFS": (audio, "SOUNDBITE_LUFS"),
    "ThreadPoolExecutor": (orchestrator, "ThreadPoolExecutor"),
    "bgm": (audio, "bgm"),
    "os": (orchestrator, "os"),
    "subprocess": (probe, "subprocess"),
    "sys": (orchestrator, "sys"),
    "tempfile": (orchestrator, "tempfile"),
    "verify_alignment": (orchestrator, "verify_alignment"),
    "verify_script_vo_hash": (orchestrator, "verify_script_vo_hash"),
}

install_facade(__name__, build_owner_map(_SUBMODULES, extra=_COMPAT_ALIASES))
