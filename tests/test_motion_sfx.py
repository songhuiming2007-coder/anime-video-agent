"""M2b 动效音效位（侧车事件轨）纯函数单测与真实 ffmpeg / qc 边界验证。

零 mock ffmpeg：纯函数校验时间轴换算、越界与未知 ID 硬报错、人声下限钳位、
立体声/连切预览 filter_complex 拼接与零 SFX 向后兼容；真实 ffmpeg 边界测试使用
`tmp_path` 合成微型正弦 WAV 验证 `alimiter` 峰值上限、精准落点、端到端 `prepare_audio`
及 `pipeline.qc` 响度/真峰值门禁零豁免覆盖。
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from pathlib import Path

import pytest

from pipeline import ffmpeg_env, paths, qc, render
from pipeline.render import motion_sfx

needs_ffmpeg = pytest.mark.skipif(
    ffmpeg_env.resolve_ffmpeg() is None or ffmpeg_env.resolve_ffprobe() is None,
    reason="本机未安装 ffmpeg/ffprobe",
)


@pytest.fixture
def isolated_conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """隔离 paths.CONFIG / paths._CONF，避免受本机 config/*.json 影响。"""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    monkeypatch.setattr(paths, "CONFIG", cfg_dir)
    monkeypatch.setattr(paths, "_CONF", None)

    def write_project(obj: dict) -> Path:
        p = cfg_dir / "project.json"
        p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(paths, "_CONF", None)
        return p

    return cfg_dir, write_project


def _make_library(
    tmp_path: Path,
    *,
    create_files: bool = True,
    target_lufs: float = -24.0,
    max_target_lufs: float = -20.0,
    peak_ceiling_db: float = -6.0,
    voice_lufs: float = -16.0,
) -> tuple[motion_sfx.SfxLibrary, dict[str, Path]]:
    sfx_dir = tmp_path / "sfx"
    sfx_dir.mkdir(exist_ok=True)
    files = {
        "impact_soft": sfx_dir / "impact_soft.wav",
        "whoosh_low": sfx_dir / "whoosh_low.wav",
        "data_tick": sfx_dir / "data_tick.wav",
    }
    if create_files:
        for p in files.values():
            p.write_bytes(b"placeholder")
    policy = motion_sfx.SfxPolicy(
        target_lufs=target_lufs,
        max_target_lufs=max_target_lufs,
        peak_ceiling_db=peak_ceiling_db,
        voice_lufs=voice_lufs,
        min_headroom_db=4.0,
    )
    entries = {
        "impact_soft": motion_sfx.SfxEntry(
            sfx_id="impact_soft", path=files["impact_soft"], lufs=-18.0, duration_s=0.45, default_gain_db=-2.0
        ),
        "whoosh_low": motion_sfx.SfxEntry(
            sfx_id="whoosh_low", path=files["whoosh_low"], lufs=-20.0, duration_s=0.60, default_gain_db=-1.5
        ),
        "data_tick": motion_sfx.SfxEntry(
            sfx_id="data_tick", path=files["data_tick"], lufs=-21.0, duration_s=0.12, default_gain_db=-3.0
        ),
    }
    return motion_sfx.SfxLibrary(entries=entries, policy=policy, source=tmp_path / "sfx.json"), files


def _write_sfx_config(cfg_path: Path, sfx_entries: dict[str, dict], defaults: dict | None = None) -> Path:
    doc: dict[str, object] = {"sfx": sfx_entries}
    if defaults is not None:
        doc["defaults"] = defaults
    cfg_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg_path


# ---------------------------------------------------------------------------
# 1. 配置模板、安全默认值与缺配置零回归
# ---------------------------------------------------------------------------


class TestConfigAndDefaults:
    def test_example_config_合法且涵盖四类默认过渡音效(self):
        ex = paths.ROOT / "config" / "sfx.example.json"
        assert ex.is_file()
        raw_text = ex.read_text(encoding="utf-8")
        assert "/Users/" not in raw_text and "/Volumes/" not in raw_text

        lib = motion_sfx.load_sfx_library(config_path=ex)
        assert {"impact_soft", "page_flip", "whoosh_low", "data_tick"} <= set(lib.entries)
        assert lib.policy.target_lufs == pytest.approx(-24.0)
        assert lib.policy.max_target_lufs <= lib.policy.voice_lufs - lib.policy.min_headroom_db
        assert lib.policy.peak_ceiling_db == pytest.approx(-6.0)
        for entry in lib.entries.values():
            assert entry.duration_s > 0.0
            assert -70.0 <= entry.lufs <= 0.0

    def test_默认本地sfx配置受gitignore隔离且模板不被忽略(self):
        ig_local = subprocess.run(
            ["git", "-C", str(paths.ROOT), "check-ignore", "-q", motion_sfx.DEFAULT_SFX_CONFIG],
            check=False,
        )
        assert ig_local.returncode == 0, f"{motion_sfx.DEFAULT_SFX_CONFIG} 必须被 .gitignore 忽略"

        ig_example = subprocess.run(
            ["git", "-C", str(paths.ROOT), "check-ignore", "-q", "config/sfx.example.json"],
            check=False,
        )
        assert ig_example.returncode != 0, "config/sfx.example.json 不得被 .gitignore 忽略"

    def test_缺sfx配置且无侧车时静默关闭零回归(self, isolated_conf, tmp_path: Path):
        ep = tmp_path / "ep"
        ep.mkdir()
        mf = {"segments": [{"index": 1, "file": "01.wav", "duration": 3.0}]}

        lib = motion_sfx.load_sfx_library()
        assert lib.entries == {}
        assert lib.source is None
        assert lib.policy.target_lufs == pytest.approx(-24.0)
        assert lib.policy.max_target_lufs == pytest.approx(-20.0)
        assert motion_sfx.resolve_episode_sfx(ep, mf) == ()

        # 空事件列表与 {"events": []} 包装形态同样零报错关闭
        (ep / "motion").mkdir()
        (ep / "motion" / "sfx.json").write_text("[]", encoding="utf-8")
        assert motion_sfx.resolve_episode_sfx(ep, mf) == ()
        (ep / "motion" / "sfx.json").write_text('{"_note": "空事件表", "events": []}', encoding="utf-8")
        assert motion_sfx.resolve_episode_sfx(ep, mf) == ()

    def test_paths_conf_覆写优先于sfx_defaults且不削弱人声下限(self, isolated_conf, tmp_path: Path):
        cfg_dir, write_project = isolated_conf
        custom_sfx = tmp_path / "custom_sfx.json"
        _write_sfx_config(
            custom_sfx,
            {"tick": {"path": str(tmp_path / "t.wav"), "lufs": -20.0, "duration_s": 0.1}},
            # 试图把 max_target_lufs 抬到高于人声 (-10 > -16 - 4 = -20)，且把 min_headroom 降到 1.0
            defaults={
                "target_lufs": -12.0,
                "max_target_lufs": -10.0,
                "peak_ceiling_db": -5.0,
                "min_headroom_below_voice_db": 1.0,
            },
        )
        # 1. project.json 仅设 config 与 min_headroom=4.0 → 其余未设键由 sfx["defaults"] 生效，且仍受人声下限钳制
        write_project({
            "audio": {"lufs": -16.0},
            "motion_sfx": {
                "config": str(custom_sfx),
                "min_headroom_below_voice_db": 4.0,
            },
        })
        lib = motion_sfx.load_sfx_library()
        assert lib.source == custom_sfx
        assert "tick" in lib.entries
        assert lib.policy.min_headroom_db == pytest.approx(4.0)
        assert lib.policy.max_target_lufs == pytest.approx(-20.0)
        assert lib.policy.target_lufs == pytest.approx(-20.0)
        assert lib.policy.peak_ceiling_db == pytest.approx(-5.0)

        # 2. project.json 显式配置全部四项 → 必须压过 sfx["defaults"]，且 sfx 不可把 min_headroom 削弱到 1.0
        write_project({
            "audio": {"lufs": -16.0},
            "motion_sfx": {
                "config": str(custom_sfx),
                "target_lufs": -28.0,
                "max_target_lufs": -22.0,
                "peak_ceiling_db": -10.0,
                "min_headroom_below_voice_db": 8.0,
            },
        })
        lib_override = motion_sfx.load_sfx_library()
        assert lib_override.policy.target_lufs == pytest.approx(-28.0)
        assert lib_override.policy.peak_ceiling_db == pytest.approx(-10.0)
        assert lib_override.policy.min_headroom_db == pytest.approx(8.0)
        # voice(-16) - headroom(8) = -24 < max_target_lufs(-22) → 有效上限 -24.0
        assert lib_override.policy.max_target_lufs == pytest.approx(-24.0)

        # 3. project.json 未设 motion_sfx.* → 默认读 config/sfx.local.json，sfx["defaults"] 正常生效
        write_project({})
        _write_sfx_config(
            cfg_dir / "sfx.local.json",
            {"local_only": {"path": str(tmp_path / "b.wav"), "lufs": -20.0, "duration_s": 0.1}},
            defaults={"target_lufs": -25.0, "max_target_lufs": -21.0, "peak_ceiling_db": -7.5},
        )
        lib_local = motion_sfx.load_sfx_library()
        assert lib_local.source == cfg_dir / "sfx.local.json"
        assert set(lib_local.entries) == {"local_only"}
        assert lib_local.policy.target_lufs == pytest.approx(-25.0)
        assert lib_local.policy.max_target_lufs == pytest.approx(-21.0)
        assert lib_local.policy.peak_ceiling_db == pytest.approx(-7.5)

    def test_显式禁用motion_sfx_config时报错语义诚实区分缺配置(self, isolated_conf, tmp_path: Path):
        cfg_dir, write_project = isolated_conf
        sfx_wav = tmp_path / "tick.wav"
        sfx_wav.write_bytes(b"x")
        # 即使盘上存在合法 sfx.local.json，显式禁用 motion_sfx.config 后也不得静默加载或谎报「缺文件」
        _write_sfx_config(
            cfg_dir / "sfx.local.json",
            {"data_tick": {"path": str(sfx_wav), "lufs": -21.0, "duration_s": 0.12}},
        )
        ep = tmp_path / "ep_disabled"
        (ep / "motion").mkdir(parents=True)
        mf = {"segments": [{"index": 1, "duration": 2.0}]}

        for disabled_val in (False, "", "   "):
            write_project({"motion_sfx": {"config": disabled_val}})
            lib = motion_sfx.load_sfx_library()
            assert lib.disabled is True and lib.source is None and lib.entries == {}

            # 无事件时干净关闭
            (ep / "motion" / "sfx.json").write_text("[]", encoding="utf-8")
            assert motion_sfx.resolve_episode_sfx(ep, mf) == ()

            # 声明了事件时诚实报「已显式禁用」，绝不误报「未找到音效库配置」
            (ep / "motion" / "sfx.json").write_text(
                json.dumps([{"seg": 1, "offset_s": 0.2, "sfx_id": "data_tick"}]),
                encoding="utf-8",
            )
            with pytest.raises(SystemExit) as exc_info:
                motion_sfx.resolve_episode_sfx(ep, mf)
            msg = str(exc_info.value)
            assert "已显式禁用动效音效" in msg
            assert "未找到音效库配置" not in msg

    def test_畸形sfx库配置硬报错(self, tmp_path: Path):
        bad_json = tmp_path / "bad.json"
        bad_json.write_text("{not json", encoding="utf-8")
        with pytest.raises(SystemExit, match="不是合法 JSON"):
            motion_sfx.load_sfx_library(config_path=bad_json)

        bad_dur = tmp_path / "bad_dur.json"
        _write_sfx_config(bad_dur, {"x": {"path": "a.wav", "lufs": -20.0, "duration_s": 0.0}})
        with pytest.raises(SystemExit, match="duration_s"):
            motion_sfx.load_sfx_library(config_path=bad_dur)

        bad_peak = tmp_path / "bad_peak.json"
        _write_sfx_config(
            bad_peak,
            {"x": {"path": "a.wav", "lufs": -20.0, "duration_s": 0.2}},
            defaults={"peak_ceiling_db": 0.0},
        )
        with pytest.raises(SystemExit, match="peak_ceiling_db"):
            motion_sfx.load_sfx_library(config_path=bad_peak)

        bad_key = tmp_path / "bad_key.json"
        _write_sfx_config(bad_key, {"x": {"path": "a.wav", "lufs": -20.0, "duration_s": 0.2, "typo": 1}})
        with pytest.raises(SystemExit, match="未知字段"):
            motion_sfx.load_sfx_library(config_path=bad_key)


# ---------------------------------------------------------------------------
# 2. 时间轴换算、严格越界/缺失拦截、增益上限钳位
# ---------------------------------------------------------------------------


class TestTimelineAndStrictValidation:
    def test_普通期与试听期时间轴换算及稳定排序(self, tmp_path: Path):
        lib, _ = _make_library(tmp_path)
        manifest = {
            "segments": [
                {"index": 1, "file": "01.wav", "duration": 3.0},
                {"index": 2, "file": "02.wav", "duration": 4.0},
                {"index": 3, "file": "03.wav", "duration": 2.5},
            ]
        }
        spans_ord, total_ord = motion_sfx.segment_spans(manifest)
        assert spans_ord == {1: (0.0, 3.0), 2: (3.0, 4.0), 3: (7.0, 2.5)}
        assert total_ord == pytest.approx(9.5)

        raw = [
            {"seg": 3, "offset_s": 0.5, "sfx_id": "data_tick"},
            {"seg": 1, "offset_s": 1.25, "sfx_id": "impact_soft", "gain_db": -1.0},
            {"seg": 2, "offset_s": 0.0, "sfx_id": "whoosh_low", "gain_db": 0.0},
        ]
        resolved = motion_sfx.resolve_sfx_events(raw, spans_ord, lib, total_duration=total_ord)
        assert [e.sfx_id for e in resolved] == ["impact_soft", "whoosh_low", "data_tick"]
        assert [e.abs_start_s for e in resolved] == pytest.approx([1.25, 3.0, 7.5])
        # data_tick 省略 gain_db 时继承 entry.default_gain_db (-3.0)
        assert resolved[2].requested_gain_db == pytest.approx(-3.0)
        # impact_soft: target -24 + (-1) = -25 LUFS; entry lufs -18 -> applied -7.0 dB
        assert resolved[0].effective_lufs == pytest.approx(-25.0)
        assert resolved[0].applied_gain_db == pytest.approx(-7.0)
        assert resolved[0].clamped is False

        # 含音乐段/原声段空档的 music_plan：段 2 从 12.0s 起（非 3.0s）
        mplan = {
            "total_duration": 20.0,
            "segments": [
                {"index": 1, "start": 0.0, "dur": 3.0},
                {"index": 2, "start": 12.0, "dur": 4.0},
            ],
        }
        spans_mp, total_mp = motion_sfx.segment_spans(manifest, mplan)
        assert spans_mp == {1: (0.0, 3.0), 2: (12.0, 4.0)}
        res_mp = motion_sfx.resolve_sfx_events(
            [{"seg": 2, "offset_s": 1.5, "sfx_id": "impact_soft", "gain_db": 0.0}],
            spans_mp,
            lib,
            total_duration=total_mp,
        )
        assert res_mp[0].abs_start_s == pytest.approx(13.5)

    def test_越界_未知id_缺文件_畸形字段一律硬拦截(self, isolated_conf, tmp_path: Path):
        lib, files = _make_library(tmp_path)
        spans = {1: (0.0, 2.0), 2: (2.0, 3.0)}

        # 1. 负 offset_s
        with pytest.raises(SystemExit, match="不能为负"):
            motion_sfx.resolve_sfx_events([{"seg": 1, "offset_s": -0.01, "sfx_id": "data_tick"}], spans, lib)

        # 2. offset_s == seg_duration 与 > seg_duration
        with pytest.raises(SystemExit, match="越界"):
            motion_sfx.resolve_sfx_events([{"seg": 1, "offset_s": 2.0, "sfx_id": "data_tick"}], spans, lib)
        with pytest.raises(SystemExit, match="越界"):
            motion_sfx.resolve_sfx_events([{"seg": 1, "offset_s": 2.5, "sfx_id": "data_tick"}], spans, lib)

        # 3. 音效尾端超出段边界（offset 1.7 + dur 0.45 = 2.15 > 2.0）
        with pytest.raises(SystemExit, match="超出段尾边界"):
            motion_sfx.resolve_sfx_events([{"seg": 1, "offset_s": 1.7, "sfx_id": "impact_soft"}], spans, lib)

        # 4. 超出成片总时长边界
        with pytest.raises(SystemExit, match="超出成片总时长边界"):
            motion_sfx.resolve_sfx_events(
                [{"seg": 2, "offset_s": 2.0, "sfx_id": "impact_soft"}],
                spans,
                lib,
                total_duration=4.2,
            )

        # 5. 不存在的段落号 / bool 段号
        with pytest.raises(SystemExit, match="不存在的段落"):
            motion_sfx.resolve_sfx_events([{"seg": 99, "offset_s": 0.1, "sfx_id": "data_tick"}], spans, lib)
        with pytest.raises(SystemExit, match="必须是整数"):
            motion_sfx.resolve_sfx_events([{"seg": True, "offset_s": 0.1, "sfx_id": "data_tick"}], spans, lib)

        # 6. 未知 sfx_id
        with pytest.raises(SystemExit, match="未知 sfx_id"):
            motion_sfx.resolve_sfx_events([{"seg": 1, "offset_s": 0.1, "sfx_id": "laser_boom"}], spans, lib)

        # 7. 有事件但缺 config/sfx.json → 硬报错绝不静默跳过
        ep = tmp_path / "ep_missing_cfg"
        (ep / "motion").mkdir(parents=True)
        (ep / "motion" / "sfx.json").write_text(
            json.dumps([{"seg": 1, "offset_s": 0.2, "sfx_id": "impact_soft"}]),
            encoding="utf-8",
        )
        with pytest.raises(SystemExit, match="未找到音效库配置"):
            motion_sfx.resolve_episode_sfx(ep, {"segments": [{"index": 1, "duration": 2.0}]})

        # 8. 音频文件缺失
        files["data_tick"].unlink()
        with pytest.raises(SystemExit, match="音频文件不存在"):
            motion_sfx.resolve_sfx_events([{"seg": 1, "offset_s": 0.1, "sfx_id": "data_tick"}], spans, lib)

        # 9. 非法 gain_db 与未知事件字段
        for bad_gain in ("loud", True, float("nan"), float("inf"), -99.0, 99.0):
            with pytest.raises(SystemExit, match="gain_db"):
                motion_sfx.resolve_sfx_events(
                    [{"seg": 1, "offset_s": 0.1, "sfx_id": "impact_soft", "gain_db": bad_gain}],
                    spans,
                    lib,
                )
        with pytest.raises(SystemExit, match="未知字段"):
            motion_sfx.resolve_sfx_events(
                [{"seg": 1, "offset_s": 0.1, "sfx_id": "impact_soft", "gain": -3.0}],
                spans,
                lib,
            )

        # 10. 畸形 motion/sfx.json（裸对象而非数组 / 坏 JSON）
        bad_sidecar = tmp_path / "bad_sfx.json"
        bad_sidecar.write_text('{"seg": 1, "offset_s": 0.1, "sfx_id": "impact_soft"}', encoding="utf-8")
        with pytest.raises(SystemExit, match="必须是事件数组"):
            motion_sfx.load_episode_sfx_events(tmp_path, sfx_path=bad_sidecar)

    def test_过高增益钳位至人声下限(self, tmp_path: Path):
        lib, _ = _make_library(tmp_path, target_lufs=-24.0, max_target_lufs=-20.0, voice_lufs=-16.0)
        spans = {1: (0.0, 3.0)}
        # 请求 +12 dB -> 原始目标 -12.0 LUFS，高于上限 -20.0 LUFS，必须被钳位到 -20.0 LUFS
        res = motion_sfx.resolve_sfx_events(
            [{"seg": 1, "offset_s": 0.5, "sfx_id": "impact_soft", "gain_db": 12.0}],
            spans,
            lib,
        )
        ev = res[0]
        assert ev.clamped is True
        assert ev.effective_lufs == pytest.approx(-20.0)
        assert ev.effective_lufs <= lib.policy.voice_lufs - lib.policy.min_headroom_db
        # entry.lufs = -18.0 -> applied_gain_db = -20.0 - (-18.0) = -2.0 dB（不是 +10.0 dB）
        assert ev.applied_gain_db == pytest.approx(-2.0)


# ---------------------------------------------------------------------------
# 3. 立体声混音与 --splice 预览 filter_complex 纯函数断言
# ---------------------------------------------------------------------------


class TestFilterGraphBuilders:
    def test_build_stereo_mix_filter全组合与零SFX兼容(self):
        # 零 SFX：与既有行为完全一致
        fg_bgm = render.build_stereo_mix_filter(40.0, has_bgm=True, has_soundbite=False)
        assert fg_bgm == render.build_stereo_mix_filter(40.0, has_bgm=True, has_soundbite=False, has_sfx=False)
        assert "[duck][vo]amix=inputs=2:duration=longest:normalize=0[out]" in fg_bgm
        assert "[sfx]" not in fg_bgm

        # 纯人声 + SFX（无 BGM、无原声段）
        fg_sfx_only = render.build_stereo_mix_filter(40.0, has_bgm=False, has_soundbite=False, has_sfx=True)
        assert "sidechaincompress" not in fg_sfx_only
        assert "[0:a]aresample=48000,aformat=channel_layouts=stereo,apad=whole_dur=40.000[vo];" in fg_sfx_only
        assert "[1:a]aresample=48000,aformat=channel_layouts=stereo[sfx];" in fg_sfx_only
        assert "[vo][sfx]amix=inputs=2:duration=longest:normalize=0[out]" in fg_sfx_only

        # BGM + 人声 + SFX：SFX 必须旁路侧链，避免口播把卡点音效压没
        fg_bgm_sfx = render.build_stereo_mix_filter(40.0, has_bgm=True, has_soundbite=False, has_sfx=True)
        assert "sidechaincompress" in fg_bgm_sfx and "level_sc=1.4142" in fg_bgm_sfx
        assert "[2:a]aresample=48000,aformat=channel_layouts=stereo[sfx];" in fg_bgm_sfx
        assert "[duck][vo][sfx]amix=inputs=3:duration=longest:normalize=0[out]" in fg_bgm_sfx

        # 原声段 + 人声 + SFX
        fg_sb_sfx = render.build_stereo_mix_filter(40.0, has_bgm=False, has_soundbite=True, has_sfx=True)
        assert "[vo][sb][sfx]amix=inputs=3:duration=longest:normalize=0[out]" in fg_sb_sfx

        # BGM + 人声 + 原声段 + SFX 四轨齐全
        fg_all = render.build_stereo_mix_filter(40.0, has_bgm=True, has_soundbite=True, has_sfx=True)
        assert "[3:a]aresample=48000,aformat=channel_layouts=stereo[sfx];" in fg_all
        assert "[duck][vo][sb][sfx]amix=inputs=4:duration=longest:normalize=0[out]" in fg_all

        with pytest.raises(ValueError):
            render.build_stereo_mix_filter(40.0, has_bgm=False, has_soundbite=False, has_sfx=False)

    def test_build_sfx_bus_filter包含精准延迟与峰值限幅(self, tmp_path: Path):
        lib, _ = _make_library(tmp_path)
        events = motion_sfx.resolve_sfx_events(
            [
                {"seg": 1, "offset_s": 0.0, "sfx_id": "data_tick", "gain_db": 0.0},
                {"seg": 2, "offset_s": 1.25, "sfx_id": "impact_soft", "gain_db": -2.0},
            ],
            {1: (0.0, 2.0), 2: (5.0, 3.0)},
            lib,
            total_duration=8.0,
        )
        fg = motion_sfx.build_sfx_bus_filter(events, total_duration=8.0)
        # 事件 0 在 0.0s 无冗余 adelay；事件 1 在 5.0 + 1.25 = 6.25s = 6250ms
        assert "adelay=0" not in fg
        assert "adelay=6250:all=1" in fg
        assert "amix=inputs=2:duration=longest:normalize=0" in fg
        assert "alimiter=limit=0.5012:attack=5:release=50:level=disabled:latency=true" in fg
        assert "atrim=0:8.000000" in fg

    def test_splice预览辅助API构造输入与filter_complex(self, tmp_path: Path):
        lib, _ = _make_library(tmp_path)
        events = motion_sfx.resolve_sfx_events(
            [
                {"seg": 2, "offset_s": 0.5, "sfx_id": "impact_soft", "gain_db": 0.0},
                {"seg": 2, "offset_s": 2.8, "sfx_id": "data_tick", "gain_db": 0.0},
            ],
            {2: (0.0, 4.0)},
            lib,
            total_duration=4.0,
        )
        assert motion_sfx.build_splice_sfx_mix_args([]) is None

        # 1. 无 BGM（vo=1 -> sfx 自动从 2 起），prev_dur=3.0s
        res_no_bgm = motion_sfx.build_splice_sfx_mix_args(
            events,
            voice_input_idx=1,
            bgm_input_idx=None,
            motion_start_s=3.0,
            total_dur_s=10.0,
        )
        assert res_no_bgm is not None
        in_args, fc = res_no_bgm
        assert in_args == ["-i", str(events[0].path), "-i", str(events[1].path)]
        assert "[2:a]" in fc and "[3:a]" in fc
        assert "adelay=3500:all=1" in fc
        assert "adelay=5800:all=1" in fc
        assert "[sp_vo][sfxbus]amix=inputs=2:duration=first:normalize=0[aout]" in fc

        # 2. 有 BGM（vo=1, bgm=2 -> sfx 自动从 3 起）
        res_bgm = motion_sfx.build_splice_sfx_mix_args(
            events,
            voice_input_idx=1,
            bgm_input_idx=2,
            motion_start_s=3.0,
            total_dur_s=10.0,
        )
        assert res_bgm is not None
        _, fc_bgm = res_bgm
        assert "[3:a]" in fc_bgm and "[4:a]" in fc_bgm
        assert "[sp_vo][sp_bgm][sfxbus]amix=inputs=3:duration=first:normalize=0[aout]" in fc_bgm

        # 3. 多锚点子镜头窗口：motion_audio_offset_s=2.0, play_dur=1.5 -> 只保留 offset=2.8s，落点 = 3.0 + 0.8 = 3.8s
        res_sub = motion_sfx.build_splice_sfx_mix_args(
            events,
            voice_input_idx=1,
            motion_start_s=3.0,
            motion_audio_offset_s=2.0,
            motion_play_dur_s=1.5,
            total_dur_s=7.5,
        )
        assert res_sub is not None
        sub_in, sub_fc = res_sub
        assert len(sub_in) == 2 and sub_in[1] == str(events[1].path)
        assert "adelay=3800:all=1" in sub_fc

        # 4. 多事件输入索引区间冲突与 bool 索引必须硬拒绝（防止 [2:a] 被重复绑定）
        with pytest.raises(ValueError, match="冲突"):
            motion_sfx.build_splice_sfx_mix_args(
                events,
                voice_input_idx=2,
                bgm_input_idx=3,
                first_sfx_input_idx=1,
            )
        with pytest.raises(ValueError, match="非负整数"):
            motion_sfx.build_splice_sfx_mix_args(events, voice_input_idx=True)
        with pytest.raises(ValueError, match="非负整数"):
            motion_sfx.build_splice_sfx_mix_args(events, voice_input_idx=1, bgm_input_idx=False)
        with pytest.raises(ValueError, match="非负整数"):
            motion_sfx.build_splice_sfx_mix_args(events, voice_input_idx=1, first_sfx_input_idx=True)
        with pytest.raises(ValueError, match="非负整数"):
            motion_sfx.build_sfx_bus_filter(events, first_input_idx=True)

    def test_resolve_segment_sfx按段筛选并严格验界(self, isolated_conf, tmp_path: Path):
        cfg_dir, _ = isolated_conf
        sfx_wav = tmp_path / "tick.wav"
        sfx_wav.write_bytes(b"x")
        _write_sfx_config(
            cfg_dir / "sfx.local.json",
            {"data_tick": {"path": str(sfx_wav), "lufs": -21.0, "duration_s": 0.12}},
        )
        ep = tmp_path / "ep"
        (ep / "motion").mkdir(parents=True)
        (ep / "motion" / "sfx.json").write_text(
            json.dumps([
                {"seg": 1, "offset_s": 0.4, "sfx_id": "data_tick"},
                {"seg": 2, "offset_s": 1.2, "sfx_id": "data_tick"},
            ]),
            encoding="utf-8",
        )
        seg2 = motion_sfx.resolve_segment_sfx(ep, seg=2, seg_duration=3.0)
        assert len(seg2) == 1 and seg2[0].seg == 2 and seg2[0].abs_start_s == pytest.approx(1.2)
        assert motion_sfx.resolve_segment_sfx(ep, seg=3, seg_duration=3.0) == ()

        with pytest.raises(SystemExit, match="越界"):
            motion_sfx.resolve_segment_sfx(ep, seg=2, seg_duration=1.0)


# ---------------------------------------------------------------------------
# 4. orchestrator.run 前置 fail-fast 校验（不切片即拦下坏 sfx.json）
# ---------------------------------------------------------------------------


class TestOrchestratorFailFast:
    def test_坏motion_sfx在视频切片前即被拦截(self, isolated_conf, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from pipeline.align import compute_script_vo_hash

        ep = tmp_path / "ep_ff"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "motion").mkdir(parents=True)
        (ep / "02-script.md").write_text("## 段落 1\n\n配音：第一段。\n", encoding="utf-8")
        (ep / "03-audio" / "01.wav").write_bytes(b"")
        (ep / "03-audio" / "manifest.json").write_text(
            json.dumps({
                "script_vo_hash": compute_script_vo_hash(ep / "02-script.md"),
                "segments": [{"index": 1, "file": "01.wav", "duration": 2.0, "text": "第一段。", "sentences": None}],
            }),
            encoding="utf-8",
        )
        (ep / "04-clips.approved.json").write_text(
            json.dumps({
                "total_duration": 2.0,
                "segments": [{
                    "index": 1, "status": "ok", "duration": 2.0, "text": "第一段。",
                    "clips": [{"source": str(tmp_path / "src.mp4"), "start": 0.0, "dur": 2.0}],
                }],
            }),
            encoding="utf-8",
        )
        # 声明未知 sfx_id
        (ep / "motion" / "sfx.json").write_text(
            json.dumps([{"seg": 1, "offset_s": 0.5, "sfx_id": "nonexistent_sfx"}]),
            encoding="utf-8",
        )
        cut_called = []
        monkeypatch.setattr(render, "cut", lambda *a, **kw: cut_called.append(1))
        monkeypatch.setattr(render, "verify_subtitles", lambda *a, **kw: None)

        with pytest.raises(SystemExit, match="未找到音效库配置"):
            render.run(ep)
        assert cut_called == [], "motion/sfx.json 校验失败必须在任何视频切片之前拦截"


# ---------------------------------------------------------------------------
# 5. 真实 ffmpeg I/O 边界 + pipeline.qc 响度与真峰值门禁覆盖（零 mock）
# ---------------------------------------------------------------------------


def _gen_sine_wav(dest: Path, freq: int, dur: float, *, vol_db: float = 0.0, channels: int = 1) -> Path:
    ff = ffmpeg_env.ffmpeg_cmd_name()
    af = f"volume={vol_db:.1f}dB"
    if channels == 2:
        af += ",aformat=channel_layouts=stereo"
    subprocess.run(
        [
            ff, "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"sine=f={freq}:r=48000:d={dur:.3f}",
            "-af", af, "-ac", str(channels), "-ar", "48000", "-c:a", "pcm_s16le",
            str(dest),
        ],
        check=True,
        capture_output=True,
    )
    return dest


def _window_band_mean_db(path: Path, st: float, dur: float, freq: int) -> float:
    ff = ffmpeg_env.ffmpeg_cmd_name()
    r = subprocess.run(
        [
            ff, "-nostdin", "-loglevel", "info",
            "-ss", f"{st:.3f}", "-t", f"{dur:.3f}", "-i", str(path),
            "-af", f"bandpass=f={freq}:width_type=h:w=120,volumedetect",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    m = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", r.stderr)
    assert m is not None, r.stderr
    return float(m.group(1))


def _max_volume_db(path: Path) -> float:
    ff = ffmpeg_env.ffmpeg_cmd_name()
    r = subprocess.run(
        [ff, "-nostdin", "-loglevel", "info", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    m = re.search(r"max_volume:\s*([-\d.]+)\s*dB", r.stderr)
    assert m is not None, r.stderr
    return float(m.group(1))


@needs_ffmpeg
class TestRealFfmpegMotionSfxAndQc:
    def test_真实ffmpeg_alimiter锁死峰值上限且精确落点(self, tmp_path: Path):
        # 构造高电平 3000Hz SFX（+16 dB 驱动至近满幅），经 alimiter(-6 dBFS) 限幅后不得超 -5.9 dBFS
        hot_wav = _gen_sine_wav(tmp_path / "hot.wav", 3000, 0.35, vol_db=16.0, channels=1)
        policy = motion_sfx.SfxPolicy(
            target_lufs=-24.0, max_target_lufs=-20.0, peak_ceiling_db=-6.0, voice_lufs=-16.0, min_headroom_db=4.0
        )
        # 故意登记较低 lufs(-32.0) 使 applied_gain_db=+12dB 触发限幅器
        lib = motion_sfx.SfxLibrary(
            entries={
                "hot": motion_sfx.SfxEntry(sfx_id="hot", path=hot_wav, lufs=-32.0, duration_s=0.35),
            },
            policy=policy,
            source=tmp_path / "sfx.json",
        )
        events = motion_sfx.resolve_sfx_events(
            [{"seg": 1, "offset_s": 1.0, "sfx_id": "hot", "gain_db": 6.0}],
            {1: (0.0, 3.0)},
            lib,
            total_duration=3.0,
        )
        assert events[0].clamped is True
        bed = motion_sfx.render_sfx_bed(events, 3.0, tmp_path / "sfx-bed.wav")
        assert bed is not None and bed.is_file()
        assert render.probe.duration(bed) <= 3.0 + 0.02
        peak = _max_volume_db(bed)
        assert peak <= -5.8, f"alimiter 必须将总线峰值压在 -6.0 dBFS 附近，实测 {peak:.2f} dBFS"
        # 精确落点：0.2–0.7s 无声，1.05–1.30s 有强 3000Hz 能量
        assert _window_band_mean_db(bed, 0.2, 0.5, 3000) < -75.0
        assert _window_band_mean_db(bed, 1.05, 0.22, 3000) > -25.0

        # 同拍点叠加两条热音效：amix 线性叠加后仍必须被 alimiter 死锁在 -6.0 dBFS 下
        overlap_events = motion_sfx.resolve_sfx_events(
            [
                {"seg": 1, "offset_s": 1.0, "sfx_id": "hot", "gain_db": 6.0},
                {"seg": 1, "offset_s": 1.0, "sfx_id": "hot", "gain_db": 6.0},
            ],
            {1: (0.0, 3.0)},
            lib,
            total_duration=3.0,
        )
        overlap_bed = motion_sfx.render_sfx_bed(overlap_events, 3.0, tmp_path / "sfx-overlap.wav")
        assert overlap_bed is not None
        overlap_peak = _max_volume_db(overlap_bed)
        assert overlap_peak <= -5.8, f"重叠热音效叠加后仍须压在 -6.0 dBFS 附近，实测 {overlap_peak:.2f} dBFS"

    def test_真实ffmpeg_prepare_audio混入动效音效与splice预览与qc门禁全覆盖(
        self, isolated_conf, tmp_path: Path
    ):
        cfg_dir, _ = isolated_conf
        ep = tmp_path / "ep_real"
        aud_dir = ep / "03-audio"
        aud_dir.mkdir(parents=True)
        (ep / "motion").mkdir()

        # 人声：两段各 2.0s 的 440Hz 单声道正弦（模拟口播，能量集中在低中频）
        _gen_sine_wav(aud_dir / "01.wav", 440, 2.0, vol_db=0.0, channels=1)
        _gen_sine_wav(aud_dir / "02.wav", 440, 2.0, vol_db=0.0, channels=1)
        # 动效音效：0.40s 的 3000Hz 频段特征音（便于带通测量精准定位）
        sfx_wav = _gen_sine_wav(tmp_path / "impact_soft.wav", 3000, 0.40, vol_db=0.0, channels=1)
        _write_sfx_config(
            cfg_dir / "sfx.local.json",
            {
                "impact_soft": {
                    "path": str(sfx_wav),
                    "lufs": -18.0,
                    "duration_s": 0.40,
                    "default_gain_db": 0.0,
                }
            },
        )
        # 在段 2（起点 2.0s）的 +0.50s 处叠入 SFX → 成片 2.50–2.90s
        (ep / "motion" / "sfx.json").write_text(
            json.dumps([{"seg": 2, "offset_s": 0.50, "sfx_id": "impact_soft", "gain_db": 0.0}]),
            encoding="utf-8",
        )
        manifest = {
            "segments": [
                {"index": 1, "file": "01.wav", "duration": 2.0},
                {"index": 2, "file": "02.wav", "duration": 2.0},
            ]
        }

        # 1. 纯人声 + SFX（无 BGM、无原声段）端到端 prepare_audio
        work_vo = tmp_path / "w_vo"
        work_vo.mkdir()
        mixed_vo, loud_vo = render.prepare_audio(ep, aud_dir, manifest, None, None, work_vo)
        assert abs(render.probe.duration(mixed_vo) - 4.0) < 0.05
        assert "input_i" in loud_vo and "input_tp" in loud_vo
        # 0.5–1.5s 无 3000Hz SFX；2.55–2.85s 有明显 3000Hz SFX 能量
        e_before = _window_band_mean_db(mixed_vo, 0.5, 0.6, 3000)
        e_during = _window_band_mean_db(mixed_vo, 2.55, 0.28, 3000)
        e_after = _window_band_mean_db(mixed_vo, 3.2, 0.5, 3000)
        assert e_during - e_before >= 25.0, f"段 2 +0.5s 处应听到 SFX：{e_before=:.1f}, {e_during=:.1f}"
        assert e_during - e_after >= 25.0, f"SFX 结束后 3000Hz 应回落：{e_during=:.1f}, {e_after=:.1f}"
        # SFX 必须压在人声（440Hz）之下
        vo_440 = _window_band_mean_db(mixed_vo, 2.55, 0.28, 440)
        assert vo_440 > e_during + 2.0, f"SFX({e_during:.1f}dB) 不得盖过人声({vo_440:.1f}dB)"

        # 2. BGM + 人声 + SFX 端到端 prepare_audio
        bgm_wav = _gen_sine_wav(tmp_path / "bgm.wav", 220, 4.0, vol_db=0.0, channels=2)
        bplan = [({"name": "测试BGM", "path": str(bgm_wav), "dur": 4.0, "lufs": -18.0}, 0.0, 0.0)]
        work_bgm = tmp_path / "w_bgm"
        work_bgm.mkdir()
        mixed_bgm, loud_bgm = render.prepare_audio(ep, aud_dir, manifest, None, bplan, work_bgm)
        assert abs(render.probe.duration(mixed_bgm) - 4.0) < 0.05
        assert _window_band_mean_db(mixed_bgm, 2.55, 0.28, 3000) - _window_band_mean_db(mixed_bgm, 0.5, 0.6, 3000) >= 20.0

        # 2b. 四轨全开（BGM + 人声 + 原声段 + SFX）端到端 prepare_audio（验证 music_plan 段起点偏移）
        sb_src = tmp_path / "sb_src.mkv"
        subprocess.run(
            [
                ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-v", "error",
                "-f", "lavfi", "-i", "color=c=black:s=64x64:r=24:d=3.0",
                "-f", "lavfi", "-i", "sine=f=880:r=48000:d=3.0",
                "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "flac", str(sb_src),
            ],
            check=True,
            capture_output=True,
        )
        bgm_6s = _gen_sine_wav(tmp_path / "bgm_6s.wav", 220, 6.0, vol_db=0.0, channels=2)
        mplan_4 = {
            "has_music_blocks": False,
            "total_duration": 6.0,
            "segments": [{"index": 1, "start": 0.0, "dur": 2.0}, {"index": 2, "start": 4.0, "dur": 2.0}],
            "blocks": [{
                "kind": "soundbite", "label": "C1", "start": 2.0, "dur": 2.0,
                "avsync": "测试番 SP01", "t0": 0.2, "fade_s": 0.06,
            }],
            "tracks": [],
        }
        orig_sp = render.probe.source_path
        render.probe.source_path = lambda _e, _tag: sb_src
        try:
            work_4 = tmp_path / "w_4track"
            work_4.mkdir()
            bplan_6 = [({"name": "测试BGM6", "path": str(bgm_6s), "dur": 6.0, "lufs": -18.0}, 0.0, 0.0)]
            mixed_4, _ = render.prepare_audio(ep, aud_dir, manifest, mplan_4, bplan_6, work_4)
        finally:
            render.probe.source_path = orig_sp
        assert abs(render.probe.duration(mixed_4) - 6.0) < 0.05
        # 在 mplan_4 下，段 2 起点为 4.0s，offset=0.5s → 成片 4.50–4.90s（2.55s 处不再有 SFX）
        assert _window_band_mean_db(mixed_4, 4.55, 0.28, 3000) - _window_band_mean_db(mixed_4, 2.55, 0.28, 3000) >= 20.0

        # 3. 真实 ffmpeg 跑 build_splice_sfx_mix_args：prev_dur=1.0s + offset=0.5s = 1.50s
        seg2_events = motion_sfx.resolve_segment_sfx(ep, seg=2, seg_duration=2.0)
        vo_splice = _gen_sine_wav(tmp_path / "vo_splice.wav", 440, 3.0, vol_db=0.0, channels=2)
        splice_mix = motion_sfx.build_splice_sfx_mix_args(
            seg2_events,
            voice_input_idx=0,
            bgm_input_idx=None,
            motion_start_s=1.0,
            total_dur_s=3.0,
            out_label="aout",
        )
        assert splice_mix is not None
        sfx_args, splice_fc = splice_mix
        splice_out = tmp_path / "splice_out.wav"
        subprocess.run(
            [
                ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-v", "error",
                "-i", str(vo_splice), *sfx_args,
                "-filter_complex", splice_fc,
                "-map", "[aout]", "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
                str(splice_out),
            ],
            check=True,
            capture_output=True,
        )
        assert abs(render.probe.duration(splice_out) - 3.0) < 0.05
        assert _window_band_mean_db(splice_out, 1.55, 0.28, 3000) - _window_band_mean_db(splice_out, 0.2, 0.5, 3000) >= 25.0

        # 4. 走完两遍 loudnorm 压制真实成片 MP4，验证 pipeline.qc 响度与真峰值门禁自动覆盖（零豁免）
        ff = ffmpeg_env.ffmpeg_cmd_name()
        loudnorm_af = (
            f"loudnorm=I={render.LUFS}:TP={render.TRUE_PEAK}:LRA={render.LRA}:linear=true"
            f":measured_I={loud_bgm['input_i']}"
            f":measured_TP={loud_bgm['input_tp']}"
            f":measured_LRA={loud_bgm['input_lra']}"
            f":measured_thresh={loud_bgm['input_thresh']}"
            f":offset={loud_bgm['target_offset']}"
        )
        final_mp4 = tmp_path / "final_with_sfx.mp4"
        subprocess.run(
            [
                ff, "-nostdin", "-y", "-v", "error",
                "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=24:d=4.0",
                "-i", str(mixed_bgm),
                "-af", loudnorm_af,
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000",
                "-shortest", str(final_mp4),
            ],
            check=True,
            capture_output=True,
        )
        checks_ok = qc.check(final_mp4)
        loud_chk = next(c for c in checks_ok if c.name.startswith("响度"))
        tp_chk = next(c for c in checks_ok if c.name.startswith("真峰值"))
        assert loud_chk.ok is True, loud_chk
        assert tp_chk.ok is True, tp_chk

        # 5. 反例：削波过载音频（不走 loudnorm 且 +22 dB）进入成片 MP4，qc 真峰值门禁必须判 FAIL（零豁免）
        clipped_mp4 = tmp_path / "final_clipped.mp4"
        subprocess.run(
            [
                ff, "-nostdin", "-y", "-v", "error",
                "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=24:d=3.0",
                "-i", str(mixed_vo),
                "-af", "volume=22dB",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000",
                "-shortest", str(clipped_mp4),
            ],
            check=True,
            capture_output=True,
        )
        checks_bad = qc.check(clipped_mp4)
        tp_bad = next(c for c in checks_bad if c.name.startswith("真峰值"))
        assert tp_bad.ok is False, f"削波成片必须被 qc 真峰值门禁拦截：{tp_bad}"
        assert math.isfinite(float(tp_bad.detail.split()[0]))
