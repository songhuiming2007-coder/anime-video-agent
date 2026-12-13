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
    # P1-1 回归：首行前导 Fontconfig / dyld / library mismatch 警告不得阻断后续 Filter 行识别
    warn_prefixed = (
        "Fontconfig warning: ignoring UTF-8: not a valid region tag\n"
        "WARNING: library configuration mismatch\n"
        "Filter ass\n"
        "  Render ASS subtitles onto input video using the libass library.\n"
    )
    assert fe.parse_filter_help_available("ass", warn_prefixed) is True
    assert fe.parse_filter_help_available("ass", "Filter ass\tRender subtitles\n") is True
    assert fe.parse_filter_help_available("ass", "Unknown filter 'ass'.\n") is False
    # 前缀近似名（如 Filter asset）不得误判为 ass
    assert fe.parse_filter_help_available("ass", "Filter asset\n") is False
    assert fe.parse_filter_help_available("ass", "") is False


def test_resolve_ffmpeg_与_ffmpeg_cmd_name_keg_only回落(tmp_path: Path):
    path_ff = tmp_path / "hb_bin" / "ffmpeg"
    full_dir = tmp_path / "ffmpeg_full" / "bin"
    full_ff = full_dir / "ffmpeg"
    full_fp = full_dir / "ffprobe"
    for p in (path_ff, full_ff, full_fp):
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

    # 场景 4（P0-4 / P2）：PATH 中无任何 ffmpeg/ffprobe（纯 keg-only 安装）→ 均统一回落 ffmpeg-full
    assert fe.resolve_ffmpeg(require_libass=False, which=lambda _: None, extra_dirs=(str(full_dir),)) == str(full_ff)
    assert fe.ffmpeg_cmd_name(require_libass=False, which=lambda _: None, extra_dirs=(str(full_dir),)) == str(full_ff)
    assert fe.resolve_ffprobe(which=lambda _: None, extra_dirs=(str(full_dir),)) == str(full_fp)
    assert fe.ffprobe_cmd_name(which=lambda _: None, extra_dirs=(str(full_dir),)) == str(full_fp)
    assert fe.ffprobe_cmd_name(which=lambda _: str(full_fp), extra_dirs=(str(full_dir),)) == "ffprobe"

    # 场景 5：candidate_bins 遇到指向同一真实二进制的 symlink 自动去重
    link_ff = tmp_path / "symlink_bin" / "ffmpeg"
    link_ff.parent.mkdir(parents=True, exist_ok=True)
    link_ff.symlink_to(full_ff)
    cands = fe.candidate_bins("ffmpeg", which=lambda _: str(link_ff), extra_dirs=(str(full_dir),))
    assert cands == [str(link_ff)]


def test_probe_toolchain_capabilities_混装双端验真与main失败退1(tmp_path: Path, monkeypatch):
    """P0-4 回归：PATH 默认 ffmpeg 缺非 ass 滤镜或 flag 失败时，即使 ffmpeg-full 完整也必须判 ok=False。"""
    path_dir = tmp_path / "hb_bin"
    full_dir = tmp_path / "ffmpeg_full" / "bin"
    for d in (path_dir, full_dir):
        d.mkdir(parents=True, exist_ok=True)
        for tool in ("ffmpeg", "ffprobe"):
            p = d / tool
            p.write_text(f"#!/bin/sh\n# {d.name}\n", encoding="utf-8")
            p.chmod(0o755)
    path_ff = path_dir / "ffmpeg"
    full_ff = full_dir / "ffmpeg"

    def _which(name: str) -> str | None:
        return str(path_dir / name)

    # 1. 混装健康：PATH default_ff 缺 ass 但具备其余 4 滤镜，full_ff 具备全部 5 滤镜 → ok=True
    cap_ok = fe.probe_toolchain_capabilities(
        which=_which,
        extra_dirs=(str(full_dir),),
        has_filter_fn=lambda name, exe: (name != "ass") if Path(exe).resolve() == path_ff.resolve() else True,
        flag_probe_fn=lambda _exe: fe.FILTER_SCRIPT_MODERN,
        version_fn=lambda _exe: "ffmpeg version 9.0",
    )
    assert cap_ok["ok"] is True
    assert cap_ok["used_keg_only_fallback"] is True
    assert cap_ok["default_filters"]["ass"] is False
    assert cap_ok["libass_filters"]["ass"] is True

    # 2. 混装残缺：PATH default_ff 缺 scdet（尽管 full_ff 全都有）→ 必须判 ok=False，杜绝 Split-Brain 假绿
    cap_bad_filter = fe.probe_toolchain_capabilities(
        which=_which,
        extra_dirs=(str(full_dir),),
        has_filter_fn=lambda name, exe: (
            name not in ("ass", "scdet") if Path(exe).resolve() == path_ff.resolve() else True
        ),
        flag_probe_fn=lambda _exe: fe.FILTER_SCRIPT_MODERN,
        version_fn=lambda _exe: "ffmpeg version 9.0",
    )
    assert cap_bad_filter["ok"] is False
    assert "scdet" in cap_bad_filter["missing_filters"]

    # 3. 混装 flag 故障：PATH default_ff 不支持脚本参数 → 必须判 ok=False
    def _default_flag_boom(exe: str) -> str:
        if Path(exe).resolve() == path_ff.resolve():
            raise RuntimeError("default broken")
        return fe.FILTER_SCRIPT_MODERN

    cap_bad_flag = fe.probe_toolchain_capabilities(
        which=_which,
        extra_dirs=(str(full_dir),),
        has_filter_fn=lambda name, exe: (name != "ass") if Path(exe).resolve() == path_ff.resolve() else True,
        flag_probe_fn=_default_flag_boom,
        version_fn=lambda _exe: "ffmpeg version 9.0",
    )
    assert cap_bad_flag["ok"] is False
    assert cap_bad_flag["filter_script_error"] is not None

    # 4. 失败态诊断准确性（P2）：default_ff 存在但全仓缺 libass 时，libass_filter_script_flag 须为 None
    cap_no_libass = fe.probe_toolchain_capabilities(
        which=_which,
        extra_dirs=(),
        has_filter_fn=lambda name, _exe: name != "ass",
        flag_probe_fn=lambda _exe: fe.FILTER_SCRIPT_MODERN,
        version_fn=lambda _exe: "ffmpeg version 9.0",
    )
    assert cap_no_libass["ok"] is False
    assert cap_no_libass["ffmpeg_libass"] is None
    assert cap_no_libass["default_filter_script_flag"] == fe.FILTER_SCRIPT_MODERN
    assert cap_no_libass["libass_filter_script_flag"] is None

    # 5. 默认 which=None 延迟绑定（P2）：运行期 monkeypatch shutil.which 立即生效
    monkeypatch.setattr(fe.shutil, "which", lambda _name: None)
    assert fe.ffmpeg_cmd_name(require_libass=False, extra_dirs=(str(full_dir),)) == str(full_ff)
    assert fe.ffprobe_cmd_name(extra_dirs=(str(full_dir),)) == str(full_dir / "ffprobe")

    # 6. CLI main(["--check"]) 在能力不足时返回退出码 1
    monkeypatch.setattr(fe, "probe_toolchain_capabilities", lambda: cap_bad_filter)
    assert fe.main(["--check"]) == 1
    monkeypatch.setattr(fe, "probe_toolchain_capabilities", lambda: cap_ok)
    assert fe.main(["--check"]) == 0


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

    # P1-2 回归：前导残缺块（仅有 input_i）不得抢先命中；多合法块时取末尾块；支持嵌套花括号
    partial_and_multi = (
        '[info] comment: {"input_i": "fake"}\n'
        '[Parsed_loudnorm_0] {"input_i": "-19.0", "input_tp": "-3.0", "input_lra": "5.0", "input_thresh": "-29.0"}\n'
        '[Parsed_loudnorm_1] {"input_i": "-15.2", "input_tp": "-1.1", "input_lra": "6.4", '
        '"input_thresh": "-25.8", "meta": {"pass": 2}}\n'
    )
    doc2 = fe.extract_loudnorm_json(partial_and_multi)
    assert doc2 is not None
    assert doc2["input_i"] == "-15.2"
    assert doc2["input_tp"] == "-1.1"
    assert doc2["meta"] == {"pass": 2}
    # 仅含残缺块（缺 input_tp/input_lra/input_thresh）返回 None，防止下游 KeyError
    assert fe.extract_loudnorm_json('{"input_i": "fake"}') is None


def test_parse_blackdetect_兼容空白与科学计数法():
    err = (
        "[blackdetect @ 0x1] black_start:0 black_end:0.75 black_duration:0.75\n"
        "[blackdetect @ 0x1] black_start: 1.25e+01   black_end: 13.50 black_duration:1\n"
    )
    assert fe.parse_blackdetect(err) == [(0.0, 0.75), (12.5, 13.5)]
    assert fe.parse_blackdetect("") == []


@pytest.mark.skipif(
    fe.resolve_ffmpeg(require_libass=False) is None,
    reason="无本机 ffmpeg 的纯函数环境跳过真机探针（CI macos job 由 ffmpeg_env --check 强制兜底）",
)
def test_本机真实ffmpeg能力探针通过():
    cap = fe.probe_toolchain_capabilities()
    assert cap["ok"] is True, f"本机 ffmpeg 能力自检失败: {cap}"
    assert cap["ffmpeg_libass"] is not None
    assert cap["ffprobe"] is not None
    assert cap["filter_script_flag"] in (fe.FILTER_SCRIPT_MODERN, fe.FILTER_SCRIPT_LEGACY)
    assert cap["missing_filters"] == []
