"""pipeline.tts: 本地/云端语音合成、回读质检、增量复用与多卡分片流水线。"""

from __future__ import annotations

from pipeline import paths
from pipeline.pkg_facade import build_owner_map, install_facade
from . import settings, qc_readback, backend, audio, sharding, runner

_SUBMODULES = (settings, qc_readback, backend, audio, sharding, runner)
_COMPAT_ALIASES = {
    "_KANA": (qc_readback, "KANA"),
    "_LATIN": (qc_readback, "LATIN"),
    "_Progress": (audio, "Progress"),
    "_active_config_path": (settings, "active_config_path"),
    "_asr_backends": (qc_readback, "asr_backends"),
    "_asr_blind_prone": (qc_readback, "asr_blind_prone"),
    "_cfg_with_overlay": (settings, "cfg_with_overlay"),
    "_create_engine": (backend, "create_engine"),
    "_cuda_device_index": (settings, "cuda_device_index"),
    "_current_voice_cfg": (settings, "current_voice_cfg"),
    "_display_model_ref": (backend, "display_model_ref"),
    "_emotion_anchor_key": (settings, "emotion_anchor_key"),
    "_emotion_anchor_key_for_reuse": (settings, "emotion_anchor_key_for_reuse"),
    "_emotion_anchor_pair": (settings, "emotion_anchor_pair"),
    "_non_latin_readback_passes": (qc_readback, "non_latin_readback_passes"),
    "_norm_voice": (settings, "norm_voice"),
    "_normalize_qwen3_dtype_name": (settings, "normalize_qwen3_dtype_name"),
    "_para_gap": (settings, "para_gap"),
    "_ref_text_for": (settings, "ref_text_for"),
    "_repad_tail": (audio, "repad_tail"),
    "_seed_for": (backend, "seed_for"),
    "_seed_pins": (audio, "seed_pins_impl"),
    "_stale_downstream": (audio, "stale_downstream"),
    "_synth_lock": (audio, "synth_lock"),
    "_unmeasured_titles": (qc_readback, "unmeasured_titles"),
    "_use_voice_cfg": (settings, "use_voice_cfg"),
    "_voice_ref_key": (settings, "voice_ref_key"),
    "_voice_ref_matches": (settings, "voice_ref_matches"),
    "asr": (qc_readback, "asr"),
    "compute_script_vo_hash": (runner, "compute_script_vo_hash"),
    "os": (audio, "os"),
    "parse_pause_value": (settings, "parse_pause_value"),
    "sys": (runner, "sys"),
}

install_facade(__name__, build_owner_map(_SUBMODULES, extra=_COMPAT_ALIASES))
