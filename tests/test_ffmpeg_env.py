"""pipeline.ffmpeg_env 纯函数与真实观测值边界测试。

覆盖：
1. `parse_filter_help_available`：兼容真实 `ffmpeg -h filter=ass` 与未知滤镜报错输出；
2. `resolve_ffmpeg` / `ffmpeg_cmd_name`：PATH 优先；FFmpeg 9 默认配方缺 libass 时自动回落
   Homebrew keg-only `ffmpeg-full`；全部缺 libass 时诚实失败且给出 `ffmpeg-full` 指引；
3. `probe_filter_script_flag`：优先 `-/filter:v`，老版 FFmpeg 自动回落 `-filter_script:v`，
   两者皆不支持时报错；
4. `extract_loudnorm_json`：前后夹杂含花括号日志仍精准定位 `input_i` JSON 块；
5. `parse_blackdetect`：兼容多空白、整数/小数及科学计数法时间码；
6. 本机真实 `ffmpeg_env.probe_toolchain_capabilities()` 自检（不 mock ffmpeg）。
"""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from pipeline import ffmpeg_env as fe


def test_parse_filter_help_available_正反例():
    real_ass_help = (
        "Filter ass\n"
        "  Render ASS subtitles onto input video using the libass library.\n"
        "    Inputs:\n"
    )
    assert fe.parse_filter_help_available("ass", real_ass_help) is True
    assert fe.parse_filter_help_available("ass", "\n\nFilter ass\n") is True
    assert fe.parse_filter_help_available("ass", "Unknown filter 'ass'.\n") is False
    # 前缀近似名（如 Filter asset）不得误判为 ass
    assert fe.parse_filter_help_available("ass", "Filter asset\n") is False
    assert fe.parse_filter_help_available("ass", "") is False


def test_resolve_ffmpeg_与_ffmpeg_cmd_name_keg_only回落(tmp_path: Path):
    path_ff = tmp_path / "hb_bin" / "ffmpeg"
    full_dir = tmp_path / "ffmpeg_full" / "bin"
    full_ff = full_dir / "ffmpeg"
    for p in (path_ff, full_ff):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("#!/bin/sh\n", encoding="utf-8")
        p.chmod(0o755)

    # 场景 1：PATH 中的 ffmpeg（如 FFmpeg 9 默认配方）不含 ass，ffmpeg-full 含 ass
    def _has_filter_keg(name: str, exe: str) -> bool:
        return name == "ass" and Path(exe).resolve() == full_ff.resolve()

    resolved_any = fe.resolve_ffmpeg(
        require_libass=False,
        which=lambda _: str(path_ff),
        extra_dirs=(str(full_dir),),
        has_filter_fn=_has_filter_keg,
    )
    assert resolved_any == str(path_ff)

    resolved_ass = fe.resolve_ffmpeg(
        require_libass=True,
        which=lambda _: str(path_ff),
        extra_dirs=(str(full_dir),),
        has_filter_fn=_has_filter_keg,
    )
    assert resolved_ass == str(full_ff)

    cmd_ass = fe.ffmpeg_cmd_name(
        require_libass=True,
        which=lambda _: str(path_ff),
        extra_dirs=(str(full_dir),),
        has_filter_fn=_has_filter_keg,
    )
    assert cmd_ass == str(full_ff)

    # 场景 2：PATH 中的 ffmpeg 已含 ass → 保持返回简短名 "ffmpeg"
    cmd_path_ok = fe.ffmpeg_cmd_name(
        require_libass=True,
        which=lambda _: str(path_ff),
        extra_dirs=(str(full_dir),),
        has_filter_fn=lambda name, exe: name == "ass",
    )
    assert cmd_path_ok == "ffmpeg"

    # 场景 3：所有候选均缺 ass → 诚实失败并提示 ffmpeg-full
    assert fe.resolve_ffmpeg(
        require_libass=True,
        which=lambda _: str(path_ff),
        extra_dirs=(str(full_dir),),
        has_filter_fn=lambda _n, _e: False,
    ) is None
    with pytest.raises(SystemExit, match="ffmpeg-full"):
        fe.ffmpeg_cmd_name(
            require_libass=True,
            which=lambda _: str(path_ff),
            extra_dirs=(str(full_dir),),
            has_filter_fn=lambda _n, _e: False,
        )


def test_probe_filter_script_flag_现代优先与旧版回落():
    seen: list[list[str]] = []

    def _modern_ok(cmd, **_kw):
        seen.append(list(cmd))
        if fe.FILTER_SCRIPT_MODERN in cmd:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 1, "", "Unrecognized option")

    assert fe.probe_filter_script_flag("/fake/ffmpeg", runner=_modern_ok) == fe.FILTER_SCRIPT_MODERN
    assert len(seen) == 1

    # 模拟 FFmpeg 6/7.0：不支持 `-/filter:v`，支持 `-filter_script:v`
    seen.clear()

    def _legacy_only(cmd, **_kw):
        seen.append(list(cmd))
        if fe.FILTER_SCRIPT_MODERN in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "Unrecognized option '/filter:v'.")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    assert fe.probe_filter_script_flag("/fake/ffmpeg6", runner=_legacy_only) == fe.FILTER_SCRIPT_LEGACY
    assert len(seen) == 2

    # 两者均失败 → 抛 RuntimeError，不静默猜测
    def _both_fail(cmd, **_kw):
        return subprocess.CompletedProcess(cmd, 1, "", "broken binary")

    with pytest.raises(RuntimeError, match="既不支持"):
        fe.probe_filter_script_flag("/fake/broken", runner=_both_fail)


def test_extract_loudnorm_json_免疫前后花括号日志():
    noisy = (
        "[info] metadata {title: 'foo', note: 'bar'}\n"
        "[Parsed_loudnorm_0 @ 0xabc] {\n"
        '  "input_i" : "-16.10",\n'
        '  "input_tp" : "-1.80",\n'
        '  "input_lra" : "6.20",\n'
        '  "input_thresh" : "-26.50",\n'
        '  "target_offset" : "0.10"\n'
        "}\n"
        "[warn] trailing {not_json}\n"
    )
    doc = fe.extract_loudnorm_json(noisy)
    assert doc is not None
    assert doc["input_i"] == "-16.10"
    assert doc["target_offset"] == "0.10"
    assert fe.extract_loudnorm_json("no json here") is None
    assert fe.extract_loudnorm_json('{"other": 1}') is None


def test_parse_blackdetect_兼容空白与科学计数法():
    err = (
        "[blackdetect @ 0x1] black_start:0 black_end:0.75 black_duration:0.75\n"
        "[blackdetect @ 0x1] black_start: 1.25e+01   black_end: 13.50 black_duration:1\n"
    )
    assert fe.parse_blackdetect(err) == [(0.0, 0.75), (12.5, 13.5)]
    assert fe.parse_blackdetect("") == []


def test_本机真实ffmpeg能力探针通过():
    cap = fe.probe_toolchain_capabilities()
    assert cap["ok"] is True, f"本机 ffmpeg 能力自检失败: {cap}"
    assert cap["ffmpeg_libass"] is not None
    assert cap["ffprobe"] is not None
    assert cap["filter_script_flag"] in (fe.FILTER_SCRIPT_MODERN, fe.FILTER_SCRIPT_LEGACY)
    assert cap["missing_filters"] == []
