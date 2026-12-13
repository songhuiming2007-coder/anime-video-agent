"""FFmpeg / FFprobe 运行时能力探测与统一解析（E8：新增能力独立成模块）。

原则：不猜版本号，按真实可执行文件的能力做一次探测并进程内缓存：
1. Homebrew 自 FFmpeg 9 起将 `libass` 迁入 keg-only 的 `ffmpeg-full`，不再随默认 `ffmpeg`
   符号链接进 `/opt/homebrew/bin`。需烧字幕（`ass` 滤镜）的路径先查 PATH 中的 `ffmpeg`，
   若其缺少 `libass`，自动探测 Homebrew 标准 `ffmpeg-full` 前缀；仍不可用则诚实报错并
   给出准确安装与 PATH 指引。
2. FFmpeg 9 移除了 `-filter_script:v`，FFmpeg 7.1+ 引入了 `-/filter:v`；通过 1 帧 `lavfi`
   实测探测当前二进制支持的参数形态，同时兼容 FFmpeg 6/7/8/9+。
3. 集中维护 `loudnorm` JSON 与 `blackdetect` stderr 解析纯函数，避免多处正则分叉与
   FFmpeg 跨版本日志格式变化引发静默漏检。
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Collection, Sequence
import functools
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any

# Homebrew 在 Apple Silicon 与 Intel macOS 上安装 keg-only `ffmpeg-full` 的标准前缀（E3：
# FFmpeg 9 起默认 `ffmpeg` 配方不再编入 `libass`，需显式 `brew install ffmpeg-full`）。
HOMEBREW_FFMPEG_FULL_DIRS: tuple[str, ...] = (
    "/opt/homebrew/opt/ffmpeg-full/bin",
    "/usr/local/opt/ffmpeg-full/bin",
)

# 流水线依赖的核心滤镜集合（`--check` 逐项验证真实存在）
REQUIRED_FILTERS: tuple[str, ...] = (
    "ass",
    "loudnorm",
    "blackdetect",
    "silencedetect",
    "scdet",
)

# `loudnorm=print_format=json` 必需的标准测量字段集（缺任一字段下游 render.py/qc.py 会 KeyError）
LOUDNORM_REQUIRED_KEYS: frozenset[str] = frozenset({
    "input_i",
    "input_tp",
    "input_lra",
    "input_thresh",
})

# 滤镜脚本参数形态：FFmpeg 7.1+/8/9+ 用 `-/filter:v`（FFmpeg 9 已移除 `-filter_script:v`），
# FFmpeg ≤7.0 自动回退旧参数。
FILTER_SCRIPT_MODERN = "-/filter:v"
FILTER_SCRIPT_LEGACY = "-filter_script:v"

FFMPEG_FULL_INSTALL_HINT = (
    "Homebrew FFmpeg 9+ 已将 libass 迁至 keg-only 的 ffmpeg-full："
    "请执行 `brew install ffmpeg-full`，并将 `$(brew --prefix ffmpeg-full)/bin` "
    "加到 PATH 开头（或在终端执行 `export PATH=\"$(brew --prefix ffmpeg-full)/bin:$PATH\"`）。"
)

_BLACKDETECT_RE = re.compile(
    r"black_start:\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s+"
    r"black_end:\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
)


def _default_is_exec(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def parse_filter_help_available(filter_name: str, output: str) -> bool:
    """判定 `ffmpeg -hide_banner -h filter=<name>` 输出是否表明该滤镜已编入（纯函数）。

    逐行精确匹配 `Filter <name>`（整行或后跟空白），免疫首行前导 Fontconfig / dyld /
    library configuration mismatch 等警告行，同时不误匹配 `Filter <name>xxx` 前缀近似名。
    """
    prefix = f"Filter {filter_name}"
    for line in (output or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if s == prefix or s.startswith(prefix + " ") or s.startswith(prefix + "\t"):
            return True
    return False


def candidate_bins(
    name: str,
    *,
    which: Callable[[str], str | None] | None = None,
    extra_dirs: Sequence[str] = HOMEBREW_FFMPEG_FULL_DIRS,
    is_exec: Callable[[Path], bool] = _default_is_exec,
) -> list[str]:
    """返回指定工具（`ffmpeg` / `ffprobe`）的有序去重候选路径：PATH 优先，其次 Homebrew `ffmpeg-full`。"""
    _which = shutil.which if which is None else which
    out: list[str] = []
    seen_real: set[str] = set()

    def _add(cand: str) -> None:
        try:
            key = str(Path(cand).resolve())
        except OSError:
            key = cand
        if key not in seen_real:
            seen_real.add(key)
            out.append(cand)

    from_path = _which(name)
    if from_path:
        _add(from_path)
    for d in extra_dirs:
        p = Path(d) / name
        if is_exec(p):
            _add(str(p))
    return out


def _probe_filter_uncached(filter_name: str, ffmpeg_exe: str) -> bool:
    try:
        proc = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-h", f"filter={filter_name}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    # ffmpeg -h filter=<name> 正常打印在 stdout；优先只扫 stdout 避免 stderr 警告干扰，
    # 仅在 stdout 为空时才兜底检查 stderr。
    out = proc.stdout or ""
    text = out if out.strip() else (proc.stderr or "")
    return parse_filter_help_available(filter_name, text)


@functools.lru_cache(maxsize=64)
def _cached_has_filter(filter_name: str, ffmpeg_exe: str, sig: str) -> bool:
    _ = sig
    return _probe_filter_uncached(filter_name, ffmpeg_exe)


def binary_sig(exe: str | None) -> str:
    """用可执行文件的真实路径 + mtime/size 生成签名，升版后自动失效缓存且零额外子进程。"""
    if not exe:
        return "missing"
    try:
        rp = Path(exe).resolve()
        st = os.stat(rp)
        return f"{rp}|{st.st_mtime_ns}|{st.st_size}"
    except OSError:
        return exe


def has_filter(
    filter_name: str,
    ffmpeg_exe: str | None = None,
    *,
    probe_fn: Callable[[str, str], bool] | None = None,
) -> bool:
    """检测指定 ffmpeg 二进制是否编入了 `filter_name`（进程内按二进制签名缓存）。"""
    exe = ffmpeg_exe or resolve_ffmpeg(require_libass=False)
    if not exe:
        return False
    if probe_fn is not None:
        return bool(probe_fn(filter_name, exe))
    return _cached_has_filter(filter_name, exe, binary_sig(exe))


def resolve_ffmpeg(
    *,
    require_libass: bool = False,
    which: Callable[[str], str | None] | None = None,
    extra_dirs: Sequence[str] = HOMEBREW_FFMPEG_FULL_DIRS,
    is_exec: Callable[[Path], bool] = _default_is_exec,
    has_filter_fn: Callable[[str, str], bool] | None = None,
) -> str | None:
    """解析满足能力要求的 `ffmpeg` 绝对路径；无合适构建时返回 None（不返回残缺二进制）。"""
    cands = candidate_bins("ffmpeg", which=which, extra_dirs=extra_dirs, is_exec=is_exec)
    if not cands:
        return None
    if not require_libass:
        return cands[0]
    checker = has_filter_fn or (lambda name, exe: has_filter(name, exe))
    for cand in cands:
        if checker("ass", cand):
            return cand
    return None


def resolve_ffprobe(
    *,
    which: Callable[[str], str | None] | None = None,
    extra_dirs: Sequence[str] = HOMEBREW_FFMPEG_FULL_DIRS,
    is_exec: Callable[[Path], bool] = _default_is_exec,
) -> str | None:
    """解析 `ffprobe` 绝对路径（PATH 优先，其次 Homebrew `ffmpeg-full`）。"""
    cands = candidate_bins("ffprobe", which=which, extra_dirs=extra_dirs, is_exec=is_exec)
    return cands[0] if cands else None


def ffmpeg_cmd_name(
    *,
    require_libass: bool = False,
    which: Callable[[str], str | None] | None = None,
    extra_dirs: Sequence[str] = HOMEBREW_FFMPEG_FULL_DIRS,
    is_exec: Callable[[Path], bool] = _default_is_exec,
    has_filter_fn: Callable[[str, str], bool] | None = None,
) -> str:
    """返回子进程 argv[0] 应使用的 ffmpeg 命令名。

    - 若 PATH 中的 `ffmpeg` 已满足能力要求，保持返回 `"ffmpeg"`（不破坏既有 PATH 习惯与命令形态）；
    - 若仅 keg-only `ffmpeg-full` 满足 `require_libass=True`，返回其绝对路径；
    - 若 `require_libass=True` 且所有候选均缺 `ass` 滤镜，立即 `SystemExit` 报明确修法。
    """
    _which = shutil.which if which is None else which
    from_path = _which("ffmpeg")
    resolved = resolve_ffmpeg(
        require_libass=require_libass,
        which=_which,
        extra_dirs=extra_dirs,
        is_exec=is_exec,
        has_filter_fn=has_filter_fn,
    )
    if resolved is None:
        if require_libass:
            raise SystemExit(
                f"FAIL 未找到带 libass（ass 滤镜）的 ffmpeg，无法测量或烧录字幕。\n     {FFMPEG_FULL_INSTALL_HINT}"
            )
        return "ffmpeg"
    if from_path:
        try:
            if Path(resolved).resolve() == Path(from_path).resolve():
                return "ffmpeg"
        except OSError:
            if resolved == from_path:
                return "ffmpeg"
    return resolved


def ffprobe_cmd_name(
    *,
    which: Callable[[str], str | None] | None = None,
    extra_dirs: Sequence[str] = HOMEBREW_FFMPEG_FULL_DIRS,
    is_exec: Callable[[Path], bool] = _default_is_exec,
) -> str:
    """返回子进程 argv[0] 应使用的 ffprobe 命令名（PATH 优先，缺省时回落 keg-only `ffmpeg-full`）。"""
    _which = shutil.which if which is None else which
    from_path = _which("ffprobe")
    resolved = resolve_ffprobe(which=_which, extra_dirs=extra_dirs, is_exec=is_exec)
    if resolved is None:
        return "ffprobe"
    if from_path:
        try:
            if Path(resolved).resolve() == Path(from_path).resolve():
                return "ffprobe"
        except OSError:
            if resolved == from_path:
                return "ffprobe"
    return resolved


def ffmpeg_binary_sig(*, require_libass: bool = False) -> str:
    """返回当前生效 `ffmpeg` 二进制的身份签名（供 `subtitle_metrics` 缓存失效校验复用）。"""
    return binary_sig(resolve_ffmpeg(require_libass=require_libass))


def probe_filter_script_flag(
    ffmpeg_exe: str,
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    """通过 1 帧 `lavfi` 空滤镜文件实测当前 ffmpeg 支持的滤镜脚本参数（S1：测真实行为）。

    优先尝试 `-/filter:v`（FFmpeg 7.1+/8/9+），不支持时回退 `-filter_script:v`（FFmpeg ≤7.0）；
    两者均失败时抛出 `RuntimeError`，绝不静默猜测。
    """
    with tempfile.TemporaryDirectory(prefix="ava-ffprobe-flag-") as td:
        flt = Path(td) / "null.flt"
        flt.write_text("null\n", encoding="utf-8")
        last_err = ""
        for flag in (FILTER_SCRIPT_MODERN, FILTER_SCRIPT_LEGACY):
            cmd = [
                ffmpeg_exe, "-nostdin", "-hide_banner", "-v", "error",
                "-f", "lavfi", "-i", "nullsrc=s=16x16:d=0.04",
                flag, str(flt),
                "-frames:v", "1", "-f", "null", "-",
            ]
            try:
                proc = runner(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                last_err = str(exc)
                continue
            if proc.returncode == 0:
                return flag
            last_err = (proc.stderr or "").strip()[-200:]
    raise RuntimeError(
        f"ffmpeg（{ffmpeg_exe}）既不支持 {FILTER_SCRIPT_MODERN} 也不支持 {FILTER_SCRIPT_LEGACY}"
        + (f"：{last_err}" if last_err else "")
    )


@functools.lru_cache(maxsize=8)
def _cached_filter_script_flag(ffmpeg_exe: str, sig: str) -> str:
    _ = sig
    return probe_filter_script_flag(ffmpeg_exe)


def filter_script_flag(ffmpeg_exe: str | None = None) -> str:
    """返回当前环境 ffmpeg 支持的视频滤镜脚本参数（`-/filter:v` 或 `-filter_script:v`）。

    无可用 ffmpeg 可执行文件时（如纯函数单测隔离环境）默认返回现代语法 `-/filter:v`。
    """
    exe = ffmpeg_exe or resolve_ffmpeg(require_libass=False)
    if not exe:
        return FILTER_SCRIPT_MODERN
    return _cached_filter_script_flag(exe, binary_sig(exe))


def extract_loudnorm_json(
    stderr: str,
    *,
    required_keys: Collection[str] = LOUDNORM_REQUIRED_KEYS,
) -> dict[str, Any] | None:
    """从 ffmpeg `loudnorm=...:print_format=json` stderr 提取测量 JSON 对象（纯函数）。

    使用 `json.JSONDecoder().raw_decode` 扫描所有合法 JSON 对象（支持嵌套花括号）：
    - 优先返回最后一个同时满足 `LOUDNORM_REQUIRED_KEYS | required_keys` 的完整 loudnorm 块；
    - 仅当未找到完整块且调用方显式指定了 `required_keys` 时，退回满足 `required_keys` 的最后一个块；
    - 免疫前导日志花括号与仅含 `input_i` 的残缺块抢先命中。
    """
    if not stderr:
        return None
    req = frozenset(required_keys)
    full_req = LOUDNORM_REQUIRED_KEYS | req
    decoder = json.JSONDecoder()
    last_full: dict[str, Any] | None = None
    last_partial: dict[str, Any] | None = None
    pos = 0
    n = len(stderr)
    while pos < n:
        brace = stderr.find("{", pos)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(stderr, brace)
        except ValueError:
            pos = brace + 1
            continue
        if isinstance(obj, dict):
            if full_req.issubset(obj.keys()):
                last_full = obj
            elif req and req.issubset(obj.keys()):
                last_partial = obj
        pos = max(end, brace + 1)
    return last_full if last_full is not None else last_partial


def parse_blackdetect(stderr: str) -> list[tuple[float, float]]:
    """解析 ffmpeg `blackdetect` stderr 中的黑场起止秒数列表（纯函数，兼容空白与科学计数法变体）。"""
    if not stderr:
        return []
    return [(float(a), float(b)) for a, b in _BLACKDETECT_RE.findall(stderr)]


def probe_version_line(ffmpeg_exe: str) -> str:
    """读取 `ffmpeg -version` 首行（仅作诊断展示，不参与任何能力分支判断）。"""
    try:
        proc = subprocess.run(
            [ffmpeg_exe, "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        return lines[0] if lines else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def probe_toolchain_capabilities(
    *,
    which: Callable[[str], str | None] | None = None,
    extra_dirs: Sequence[str] = HOMEBREW_FFMPEG_FULL_DIRS,
    is_exec: Callable[[Path], bool] = _default_is_exec,
    has_filter_fn: Callable[[str, str], bool] | None = None,
    flag_probe_fn: Callable[[str], str] | None = None,
    version_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """汇总本机 FFmpeg / FFprobe 实际能力快照（供 preflight 与 CI 门禁消费）。

    多版本混装场景（PATH 默认 `ffmpeg` 缺 `libass`，keg-only `ffmpeg-full` 提供 `libass`）下，
    对运行时实际会被调用的 `default_ff`（非字幕路径）与 `libass_ff`（字幕路径）分别验真，
    避免只探测 `ffmpeg-full` 掩盖 PATH 默认 `ffmpeg` 缺滤镜或参数不兼容的问题（P0-4）。
    """
    checker = has_filter_fn or (lambda name, exe: has_filter(name, exe))
    prober = flag_probe_fn or filter_script_flag
    ver_reader = version_fn or probe_version_line

    default_ff = resolve_ffmpeg(
        require_libass=False, which=which, extra_dirs=extra_dirs, is_exec=is_exec, has_filter_fn=checker
    )
    libass_ff = resolve_ffmpeg(
        require_libass=True, which=which, extra_dirs=extra_dirs, is_exec=is_exec, has_filter_fn=checker
    )
    ffprobe_exe = resolve_ffprobe(which=which, extra_dirs=extra_dirs, is_exec=is_exec)
    active_ff = libass_ff or default_ff
    used_fallback = bool(
        default_ff and libass_ff and binary_sig(default_ff) != binary_sig(libass_ff)
    )

    default_filters: dict[str, bool] = {}
    libass_filters: dict[str, bool] = {}
    filters: dict[str, bool] = {}
    for name in REQUIRED_FILTERS:
        def_ok = checker(name, default_ff) if default_ff else False
        lib_ok = checker(name, libass_ff) if libass_ff else False
        default_filters[name] = def_ok
        libass_filters[name] = lib_ok
        if name == "ass":
            filters[name] = lib_ok
        elif used_fallback:
            # 混装时非字幕路径走 default_ff、字幕终混走 libass_ff，两侧都必须具备该非 ass 核心滤镜
            filters[name] = bool(def_ok and lib_ok)
        else:
            filters[name] = bool(checker(name, active_ff)) if active_ff else False

    flag: str | None = None
    default_flag: str | None = None
    flag_error: str | None = None
    flag_errors: list[str] = []
    if default_ff:
        try:
            default_flag = prober(default_ff)
        except RuntimeError as exc:
            flag_errors.append(f"default({default_ff}): {exc}")
    if libass_ff and (not default_ff or used_fallback):
        try:
            flag = prober(libass_ff)
        except RuntimeError as exc:
            flag_errors.append(f"libass({libass_ff}): {exc}")
    else:
        flag = default_flag if libass_ff else None

    if flag_errors:
        flag_error = "; ".join(flag_errors)
    effective_flag = default_flag if (default_ff and not used_fallback) else (
        default_flag if (default_flag is not None and flag is not None) else None
    )

    missing_filters = [k for k, ok in filters.items() if not ok]
    ok = bool(
        default_ff
        and libass_ff
        and ffprobe_exe
        and not missing_filters
        and effective_flag is not None
        and flag_error is None
    )
    return {
        "ok": ok,
        "ffmpeg": default_ff,
        "ffmpeg_libass": libass_ff,
        "ffmpeg_version": ver_reader(active_ff) if active_ff else "",
        "ffprobe": ffprobe_exe,
        "filter_script_flag": effective_flag,
        "default_filter_script_flag": default_flag,
        "libass_filter_script_flag": flag,
        "filter_script_error": flag_error,
        "filters": filters,
        "default_filters": default_filters,
        "libass_filters": libass_filters,
        "missing_filters": missing_filters,
        "used_keg_only_fallback": used_fallback,
    }


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ffmpeg_env", description="探测本机 FFmpeg / FFprobe 真实能力")
    ap.add_argument("--check", action="store_true", help="缺失必需能力时以非零退出码失败")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出完整能力快照")
    args = ap.parse_args(argv)

    cap = probe_toolchain_capabilities()
    if args.json:
        print(json.dumps(cap, ensure_ascii=False, indent=2))
    else:
        print(f"ffmpeg        : {cap['ffmpeg'] or 'MISSING'}")
        print(f"ffmpeg(libass): {cap['ffmpeg_libass'] or 'MISSING'}")
        if cap["ffmpeg_version"]:
            print(f"version       : {cap['ffmpeg_version']}")
        print(f"ffprobe       : {cap['ffprobe'] or 'MISSING'}")
        print(f"filter_flag   : {cap['filter_script_flag'] or 'FAILED'}")
        for name, present in cap["filters"].items():
            print(f"filter {name:<13s}: {'OK' if present else 'FAIL'}")
        if not cap["ffmpeg_libass"]:
            print(f"提示：{FFMPEG_FULL_INSTALL_HINT}")

    if args.check and not cap["ok"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
