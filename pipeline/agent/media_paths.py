"""媒体读域路径解析、软链防逃逸校验与文件新鲜度指纹（ADR-0034 / D186）。

支持三类只读媒体域：
- `episode`：当期/当卷目录内音视频（沿用 `READ_DENY_PARTS` 与 `READ_DENY_BASENAMES` 硬排除）；
- `bgm`：`data/library/bgm/` 曲库音频；
- `raw`：`data/library/raw/` 原片库音视频（支持 `.mkv` 与 GB 级片源，采用毫秒级采样指纹避免全盘哈希与整集拷贝）。
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

ALLOWED_AREAS: frozenset[str] = frozenset({"episode", "bgm", "raw"})
ALLOWED_VIDEO_SUFFIXES: frozenset[str] = frozenset({".mp4", ".mov", ".webm", ".mkv"})
ALLOWED_AUDIO_SUFFIXES: frozenset[str] = frozenset({".wav", ".mp3", ".m4a", ".flac"})
ALLOWED_MEDIA_SUFFIXES: frozenset[str] = ALLOWED_VIDEO_SUFFIXES | ALLOWED_AUDIO_SUFFIXES

VIDEO_MIME_BY_SUFFIX: dict[str, str] = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
}
AUDIO_MIME_BY_SUFFIX: dict[str, str] = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
}

MAX_FILE_BYTES = 200 * 1024 * 1024                # 当期/BGM 源文件上限 200 MB
MAX_RAW_FILE_BYTES = 10 * 1024 * 1024 * 1024      # 原片库单集上限 10 GB（裁剪窗口内按需 seek，不整集拷盘）
RAW_SAMPLE_CHUNK_BYTES = 64 * 1024                # 原片快速三段采样指纹每段 64 KB


@dataclass(frozen=True)
class ResolvedMedia:
    """读域白名单校验通过后的规范路径与边界根。"""

    target: Path
    root: Path
    repo_root: Path | None
    kind: str
    orig_mime: str
    display_path: str


def open_regular_fd(path: Path) -> int:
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


def hash_file_bounded(path: Path, *, max_bytes: int = MAX_FILE_BYTES) -> tuple[str, int]:
    """在单次 O_NOFOLLOW 打开句柄内有界校验体积并计算全量 sha256，消除 stat/read 间 TOCTOU。"""
    fd = open_regular_fd(path)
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


def fingerprint_raw_fd(
    fd: int,
    display_name: str,
    *,
    max_bytes: int = MAX_RAW_FILE_BYTES,
) -> tuple[str, int]:
    """在已持有的 O_NOFOLLOW 常规文件描述符上计算快速新鲜度指纹（含不可伪造的 ctime_ns + 三段 64 KB 采样）。"""
    st = os.fstat(fd)
    size = int(st.st_size)
    if size <= 0:
        raise ValueError(f"媒体文件为空: {display_name}")
    if size > max_bytes:
        raise ValueError(f"原片文件 {size} 字节，超过上限 {max_bytes}: {display_name}")
    h = hashlib.sha256()
    # 纳入内核强制刷新的 st_ctime_ns：原地改写采样区外字节或恢复 mtime 均会改变 ctime_ns
    h.update(f"raw-v2:{size}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_ino}:".encode("ascii"))
    offsets = [0]
    if size > RAW_SAMPLE_CHUNK_BYTES * 2:
        offsets.append(max(0, (size - RAW_SAMPLE_CHUNK_BYTES) // 2))
    if size > RAW_SAMPLE_CHUNK_BYTES:
        offsets.append(max(0, size - RAW_SAMPLE_CHUNK_BYTES))
    for off in offsets:
        os.lseek(fd, off, os.SEEK_SET)
        remaining = RAW_SAMPLE_CHUNK_BYTES
        h.update(f"@{off}:".encode("ascii"))
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            h.update(chunk)
            remaining -= len(chunk)
    os.lseek(fd, 0, os.SEEK_SET)
    return f"raw-sample:{h.hexdigest()}", size


def fingerprint_raw_file(path: Path, *, max_bytes: int = MAX_RAW_FILE_BYTES) -> tuple[str, int]:
    """原片库毫秒级采样指纹：O_NOFOLLOW 打开后校验体积与 ctime_ns 并采样首/中/尾各 64 KB。"""
    fd = open_regular_fd(path)
    try:
        return fingerprint_raw_fd(fd, path.name, max_bytes=max_bytes)
    finally:
        os.close(fd)


def validate_library_subdir_root(repo_root: Path, subdir: str, raw: str) -> tuple[Path, Path, Path]:
    """校验 `data/library/<subdir>`（`bgm` / `raw`）：允许单一外置盘挂载软链 `data/`，严禁下级软链逃逸。

    返回 `(subdir_resolved, data_resolved, repo_resolved)`。
    """
    label = "曲库" if subdir == "bgm" else "原片库"
    missing_msg = f"{label}目录不存在: data/library/{subdir}/"
    try:
        repo_resolved = repo_root.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"仓库根目录解析失败: {exc}") from exc

    data_dir = repo_root / "data"
    try:
        data_resolved = data_dir.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"{label}路径解析失败（可能存在循环软链）: {raw}（{exc}）") from exc
    if data_resolved == repo_resolved:
        raise PermissionError(f"越界被拒（data 目录指向仓库根目录自身）: {raw}")
    if not data_dir.is_dir():
        raise FileNotFoundError(missing_msg)

    library_path = data_resolved / "library"
    if library_path.is_symlink():
        try:
            lib_link = library_path.resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"{label}路径解析失败（可能存在循环软链）: {raw}（{exc}）") from exc
        if lib_link == data_resolved or not lib_link.is_relative_to(data_resolved):
            raise PermissionError(f"越界被拒（{label}父目录 library 软链逃逸 data 根）: {raw}")
    if not library_path.is_dir():
        raise FileNotFoundError(missing_msg)
    try:
        library_resolved = library_path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"{label}路径解析失败（可能存在循环软链）: {raw}（{exc}）") from exc
    if library_resolved == data_resolved or not library_resolved.is_relative_to(data_resolved):
        raise PermissionError(f"越界被拒（{label}父目录 library resolve 后不在 data 根内）: {raw}")

    sub_path = library_resolved / subdir
    if sub_path.is_symlink():
        try:
            sub_link = sub_path.resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"{label}路径解析失败（可能存在循环软链）: {raw}（{exc}）") from exc
        if sub_link == library_resolved or not sub_link.is_relative_to(library_resolved):
            raise PermissionError(f"越界被拒（{label}目录 {subdir} 软链逃逸 data/library/）: {raw}")
    if not sub_path.is_dir():
        raise FileNotFoundError(missing_msg)
    try:
        sub_resolved = sub_path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"{label}路径解析失败（可能存在循环软链）: {raw}（{exc}）") from exc
    if (
        sub_resolved == library_resolved
        or not sub_resolved.is_relative_to(library_resolved)
        or not sub_resolved.is_relative_to(data_resolved)
    ):
        raise PermissionError(f"越界被拒（{label}目录 resolve 后不在 data/library/ 内）: {raw}")
    return sub_resolved, data_resolved, repo_resolved


def resolve_media_path(raw: str, area: str, ctx: Any) -> ResolvedMedia:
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
        subdir = "bgm" if area == "bgm" else "raw"
        label = "曲库" if subdir == "bgm" else "原片库"
        root, data_resolved, repo_resolved = validate_library_subdir_root(Path(ctx.base), subdir, raw)
        try:
            target = (root / rel).resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"{label}路径解析失败（可能存在循环软链）: {raw}（{exc}）") from exc
        if target == root or not target.is_relative_to(root) or not target.is_relative_to(data_resolved):
            raise PermissionError(f"越界被拒（resolve 后不在 data/library/{subdir}/ 内）: {raw}")
        allowed_suffixes = ALLOWED_AUDIO_SUFFIXES if area == "bgm" else ALLOWED_MEDIA_SUFFIXES
        display_path = f"data/library/{subdir}/{rel.as_posix()}"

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
        return ResolvedMedia(
            target=target,
            root=root,
            repo_root=repo_resolved,
            kind="video",
            orig_mime=VIDEO_MIME_BY_SUFFIX[final_sfx],
            display_path=display_path,
        )
    return ResolvedMedia(
        target=target,
        root=root,
        repo_root=repo_resolved,
        kind="audio",
        orig_mime=AUDIO_MIME_BY_SUFFIX[final_sfx],
        display_path=display_path,
    )


def resolve_verified_ref_path(ref: dict[str, Any]) -> Path | None:
    """复核媒体引用仍严格落在允许读域内，未在 inspect 与附媒之间被替换为软链或逃逸目录。"""
    from pipeline.agent.tools import READ_DENY_BASENAMES, deny_dir_hit

    abs_path = str(ref.get("abs_path") or "")
    allowed_root_s = str(ref.get("allowed_root") or "")
    area = str(ref.get("area") or "")
    if not abs_path or not allowed_root_s or area not in ALLOWED_AREAS:
        return None
    try:
        allowed_root = Path(allowed_root_s).resolve()
        if area in ("bgm", "raw"):
            repo_root_s = str(ref.get("repo_root") or "")
            if not repo_root_s:
                return None
            sub_root, _data_resolved, _repo_resolved = validate_library_subdir_root(
                Path(repo_root_s), area, str(ref.get("path") or abs_path)
            )
            if sub_root != allowed_root:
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


@lru_cache(maxsize=8)
def ffmpeg_has_drawtext(ffmpeg_exe: str) -> bool:
    """探测指定 ffmpeg 二进制是否编入 drawtext 滤镜（结果按路径缓存）。"""
    try:
        proc = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-filters"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and bool(
        re.search(r"^\s*[A-Z.]{2,4}\s+drawtext\s+", proc.stdout or "", re.M)
    )
