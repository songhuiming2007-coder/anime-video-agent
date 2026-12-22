"""M2a × M2b 动效词级时间轴与动效音效位集成测试（真实 ffmpeg，零 mock ffmpeg）。

覆盖：
1. M2b `--splice` 动效音效位接入 `tools/motion_render.py`：
   - 纯函数 `build_splice_mux_cmd` 4 种组合（纯人声 / BGM / SFX / BGM+SFX）；
   - 真实 ffmpeg 端到端 `run_splice_preview`：无 `motion/sfx.json` 零回归、有 `motion/sfx.json`
     在精确 `prev_dur + offset_s` 位置混出可听 3000Hz 音效且保人声、非法/越界/未知 SFX 硬报错不产片。
2. M2a `MOTION.words` 与 M2b `motion/sfx.json` 同集共存零冲突（按关键词起点触发音效）。
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from pipeline import ffmpeg_env, motion_words, paths
from pipeline.render import motion_sfx
from tools import motion_render as MR

needs_ffmpeg = pytest.mark.skipif(
    ffmpeg_env.resolve_ffmpeg() is None or ffmpeg_env.resolve_ffprobe() is None,
    reason="本机未安装 ffmpeg/ffprobe",
)


def _gen_sine_wav(dest: Path, freq: int, dur: float, *, vol_db: float = 0.0, channels: int = 1) -> Path:
    cmd = [
        ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"sine=f={freq}:r=48000:d={dur:.3f}",
        "-af", f"volume={vol_db:.1f}dB",
        "-ar", "48000", "-ac", str(channels), "-c:a", "pcm_s16le", str(dest),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, f"生成测试 WAV 失败: {r.stderr}"
    return dest


def _gen_color_mp4(dest: Path, color: str, dur: float) -> Path:
    cmd = [
        ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c={color}:s=320x180:r=24:d={dur:.3f}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-an", "-movflags", "+faststart", str(dest),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, f"生成测试 MP4 失败: {r.stderr}"
    return dest


def _window_band_mean_db(media_path: Path, start_s: float, dur_s: float, freq: int) -> float:
    cmd = [
        ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-v", "info",
        "-ss", f"{start_s:.3f}", "-t", f"{dur_s:.3f}", "-i", str(media_path),
        "-af", f"bandpass=f={freq}:width_type=h:w=300,volumedetect",
        "-f", "null", "-",
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, f"volumedetect 失败: {r.stderr}"
    m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", r.stderr)
    assert m is not None, f"未解析到 mean_volume: {r.stderr}"
    return float(m.group(1))


def test_build_splice_mux_cmd_four_combinations(tmp_path: Path):
    sfx_wav = tmp_path / "impact.wav"
    sfx_wav.write_bytes(b"placeholder")
    ev = motion_sfx.ResolvedSfxEvent(
        seg=2,
        offset_s=0.5,
        abs_start_s=0.5,
        duration_s=0.4,
        sfx_id="impact_soft",
        path=sfx_wav,
        requested_gain_db=0.0,
        applied_gain_db=-6.0,
        effective_lufs=-24.0,
        clamped=False,
        peak_ceiling_db=-6.0,
    )
    v_list, a_list = tmp_path / "v.txt", tmp_path / "a.txt"
    out_mp4, vo_full, bgm = tmp_path / "out.mp4", tmp_path / "vo.wav", tmp_path / "bgm.wav"

    # (a) 无 BGM 无 SFX：保持直通 concat，不额外合并 vo_full
    cmd_plain, need_vo, n_sfx = motion_sfx.build_splice_mux_cmd(
        v_list=v_list, a_list=a_list, out_mp4=out_mp4, vo_full=vo_full,
    )
    assert need_vo is False and n_sfx == 0
    assert "-filter_complex" not in cmd_plain
    assert str(a_list) in cmd_plain

    # (b) 有 BGM 无 SFX：2 路 amix，零回归
    cmd_bgm, need_vo, n_sfx = motion_sfx.build_splice_mux_cmd(
        v_list=v_list, a_list=a_list, out_mp4=out_mp4, vo_full=vo_full, bgm_file=bgm,
    )
    assert need_vo is True and n_sfx == 0
    assert "[1:a][2:a]amix=inputs=2:duration=first:normalize=0[aout]" in cmd_bgm

    # (c) 无 BGM 有 SFX：input 1=vo_full, input 2=sfx，输出 [aout]
    cmd_sfx, need_vo, n_sfx = motion_sfx.build_splice_mux_cmd(
        v_list=v_list, a_list=a_list, out_mp4=out_mp4, vo_full=vo_full,
        sfx_events=[ev], motion_start_s=1.0, motion_play_dur_s=2.0, total_dur_s=4.0,
    )
    assert need_vo is True and n_sfx == 1
    assert str(sfx_wav) in cmd_sfx
    fc_sfx = cmd_sfx[cmd_sfx.index("-filter_complex") + 1]
    assert "[2:a]" in fc_sfx and "adelay=1500:all=1" in fc_sfx
    assert "[sp_vo][sfxbus]amix=inputs=2:duration=first:normalize=0[aout]" in fc_sfx

    # (d) 有 BGM 且有 SFX：input 1=vo_full, input 2=bgm, input 3=sfx，3 路 amix
    cmd_both, need_vo, n_sfx = motion_sfx.build_splice_mux_cmd(
        v_list=v_list, a_list=a_list, out_mp4=out_mp4, vo_full=vo_full,
        bgm_file=bgm, sfx_events=[ev], motion_start_s=1.0, motion_play_dur_s=2.0, total_dur_s=4.0,
    )
    assert need_vo is True and n_sfx == 1
    fc_both = cmd_both[cmd_both.index("-filter_complex") + 1]
    assert "[3:a]" in fc_both and "[sp_vo][sp_bgm][sfxbus]amix=inputs=3:duration=first:normalize=0[aout]" in fc_both


@needs_ffmpeg
def test_motion_render_splice_mixes_declared_sfx_and_fails_loudly_on_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """端到端真实 ffmpeg：tools/motion_render.py --splice 自动混入段内 SFX，无配置零变化，非法 SFX 硬报错。"""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    monkeypatch.setattr(paths, "ROOT", tmp_path)
    monkeypatch.setattr(paths, "CONFIG", cfg_dir)
    monkeypatch.setattr(paths, "_CONF", None)
    monkeypatch.setattr(MR, "W", 320)
    monkeypatch.setattr(MR, "H", 180)

    ep = tmp_path / "data" / "episodes" / "2026-12-21-splice-sfx"
    aud_dir = ep / "03-audio"
    patch_dir = ep / "patch_assets"
    scratch_dir = ep / "motion" / "_scratch"
    aud_dir.mkdir(parents=True)
    patch_dir.mkdir(parents=True)
    scratch_dir.mkdir(parents=True)

    _gen_sine_wav(aud_dir / "01.wav", 440, 1.5, vol_db=0.0)
    _gen_sine_wav(aud_dir / "02.wav", 440, 2.0, vol_db=0.0)
    _gen_sine_wav(aud_dir / "03.wav", 440, 1.5, vol_db=0.0)
    (aud_dir / "manifest.json").write_text(
        json.dumps({
            "segments": [
                {"index": 1, "file": "01.wav", "duration": 1.5},
                {"index": 2, "file": "02.wav", "duration": 2.0},
                {"index": 3, "file": "03.wav", "duration": 1.5},
            ]
        }),
        encoding="utf-8",
    )

    _gen_color_mp4(tmp_path / "prev.mp4", "#223344", 1.5)
    motion_mp4 = _gen_color_mp4(patch_dir / "hero-motion.mp4", "#335577", 2.0)
    _gen_color_mp4(tmp_path / "next.mp4", "#445533", 1.5)
    (ep / "04-clips.json").write_text(
        json.dumps({
            "segments": [
                {"index": 1, "clips": [{"source": "prev.mp4", "start": 0.0, "dur": 1.5}]},
                {"index": 2, "clips": [{"source": str(motion_mp4.relative_to(tmp_path)), "start": 0.0, "dur": 2.0}]},
                {"index": 3, "clips": [{"source": "next.mp4", "start": 0.0, "dur": 1.5}]},
            ]
        }),
        encoding="utf-8",
    )

    # 1. 无 motion/sfx.json：连切预览保持纯人声，3000Hz 频段全程静默
    out_plain = scratch_dir / "splice-plain.mp4"
    rc = MR.run_splice_preview(ep, 2, motion_mp4, out_plain, pad=1.0, include_bgm=False)
    assert rc == 0 and out_plain.is_file()
    assert (scratch_dir / "splice-plain-seams.png").is_file()
    plain_stdout = capsys.readouterr().out
    assert "[SFX:" not in plain_stdout
    assert _window_band_mean_db(out_plain, 1.55, 0.25, 3000) < -55.0
    assert _window_band_mean_db(out_plain, 1.55, 0.25, 440) > -25.0

    # 2. 注册 3000Hz 音效并在段 2 +0.50s 声明（映射到连切时间轴 prev_dur(1.0) + 0.50 = 1.50–1.90s）
    sfx_wav = _gen_sine_wav(tmp_path / "impact_soft.wav", 3000, 0.40, vol_db=0.0)
    (cfg_dir / "sfx.local.json").write_text(
        json.dumps({
            "sfx": {
                "impact_soft": {
                    "path": str(sfx_wav),
                    "lufs": -18.0,
                    "duration_s": 0.40,
                    "default_gain_db": 0.0,
                }
            }
        }),
        encoding="utf-8",
    )
    (ep / "motion" / "sfx.json").write_text(
        json.dumps([{"seg": 2, "offset_s": 0.50, "sfx_id": "impact_soft", "gain_db": 0.0}]),
        encoding="utf-8",
    )

    out_sfx = scratch_dir / "splice-sfx.mp4"
    rc2 = MR.run_splice_preview(ep, 2, motion_mp4, out_sfx, pad=1.0, include_bgm=False)
    assert rc2 == 0 and out_sfx.is_file()
    sfx_stdout = capsys.readouterr().out
    assert "[SFX: 1 条]" in sfx_stdout
    e_prev = _window_band_mean_db(out_sfx, 0.20, 0.45, 3000)
    e_hit = _window_band_mean_db(out_sfx, 1.55, 0.25, 3000)
    e_after = _window_band_mean_db(out_sfx, 2.20, 0.45, 3000)
    assert e_hit - e_prev >= 20.0, f"SFX 应落在 prev_dur+0.5s：{e_prev=:.1f}, {e_hit=:.1f}"
    assert e_hit - e_after >= 20.0, f"SFX 结束后 3000Hz 应回落：{e_hit=:.1f}, {e_after=:.1f}"
    assert _window_band_mean_db(out_sfx, 1.55, 0.25, 440) > -25.0

    # 3. 越界 SFX 必须快速硬报错且不产出文件
    (ep / "motion" / "sfx.json").write_text(
        json.dumps([{"seg": 2, "offset_s": 1.85, "sfx_id": "impact_soft"}]),
        encoding="utf-8",
    )
    out_bad = scratch_dir / "splice-bad-oob.mp4"
    with pytest.raises(SystemExit) as exc_oob:
        MR.run_splice_preview(ep, 2, motion_mp4, out_bad, pad=1.0, include_bgm=False)
    assert "超出段尾边界" in str(exc_oob.value)
    assert not out_bad.exists()

    # 4. 未知 sfx_id 必须硬报错且不产出文件
    (ep / "motion" / "sfx.json").write_text(
        json.dumps([{"seg": 2, "offset_s": 0.50, "sfx_id": "nonexistent_boom"}]),
        encoding="utf-8",
    )
    out_unknown = scratch_dir / "splice-bad-id.mp4"
    with pytest.raises(SystemExit) as exc_id:
        MR.run_splice_preview(ep, 2, motion_mp4, out_unknown, pad=1.0, include_bgm=False)
    assert "未知 sfx_id" in str(exc_id.value)
    assert not out_unknown.exists()


@needs_ffmpeg
def test_m2a_word_timings_and_m2b_sfx_sidecar_coexist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """同一期同时使用 M2a 词级缓存与 M2b 动效音效侧车，互不干扰。"""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    monkeypatch.setattr(paths, "ROOT", tmp_path)
    monkeypatch.setattr(paths, "CONFIG", cfg_dir)
    monkeypatch.setattr(paths, "_CONF", None)

    ep = tmp_path / "data" / "episodes" / "2026-12-21-coexist"
    aud_dir = ep / "03-audio"
    aud_dir.mkdir(parents=True)
    (ep / "motion" / "_scratch").mkdir(parents=True)

    wav2 = _gen_sine_wav(aud_dir / "02.wav", 440, 2.0)
    (aud_dir / "manifest.json").write_text(
        json.dumps({"segments": [{"index": 2, "file": "02.wav", "duration": 2.0, "sentences": []}]}),
        encoding="utf-8",
    )
    (ep / "02-script.md").write_text("## 段落 2\n配音：关键一击落下。\n", encoding="utf-8")

    words = motion_words.align_script_words(
        "关键一击落下。",
        [
            {"word": "关键", "start": 0.2, "end": 0.5},
            {"word": "一击", "start": 0.6, "end": 0.9},
            {"word": "落下", "start": 1.0, "end": 1.4},
        ],
        duration=2.0,
    )
    motion_words.save_word_timings_cache(
        motion_words.words_cache_path(ep, 2),
        seg=2,
        wav_path=wav2,
        script_text="关键一击落下。",
        duration=2.0,
        words=words,
    )

    sfx_wav = _gen_sine_wav(tmp_path / "hit.wav", 2400, 0.25)
    (cfg_dir / "sfx.local.json").write_text(
        json.dumps({"sfx": {"impact_soft": {"path": str(sfx_wav), "lufs": -18.0, "duration_s": 0.25}}}),
        encoding="utf-8",
    )
    hit_sec = motion_words.word_start_sec(words, "一击")
    assert hit_sec == pytest.approx(0.6)
    (ep / "motion" / "sfx.json").write_text(
        json.dumps([{"seg": 2, "offset_s": hit_sec, "sfx_id": "impact_soft"}]),
        encoding="utf-8",
    )

    payload, eff_dur, _ = MR.prepare_scene_motion(episode=ep, seg=2, duration=None)
    assert eff_dur == pytest.approx(2.0)
    assert motion_words.word_start_ms(payload["words"], "一击") == 600

    resolved = motion_sfx.resolve_segment_sfx(ep, 2, eff_dur)
    assert len(resolved) == 1
    assert resolved[0].offset_s == pytest.approx(0.6)
    assert resolved[0].sfx_id == "impact_soft"
