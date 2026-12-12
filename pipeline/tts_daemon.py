"""本地 MLX 配音短保活推理守护进程（Perf v2 P4）。

解决 03.5 顺听修音期间每次点「只重配这 1–2 段」都要冷加载 15–30 秒本地 MLX 权重的等待。
只承接「常驻单份本地 MLX 模型权重 + 合成单句 wav 到目标临时路径」，上层锁（`_synth_lock`）、
种子口径（`SYNTH_LOGIC_VERSION`）、读音表/拼音注入、ASR 回读与 `manifest.json` 原子落盘
全部留在 `pipeline/tts.py` 原封不动。

核心不变量：
1. `from . import paths` 排在任何 HF/ML 导入之前（`test_repo_guards.py` E5），绝不引入 Web 框架；
2. 仅限本地 MLX 推理路径（`qwen3_tts_cuda` 等云端引擎绝不触发守护）；
3. Socket 按 UID + 仓库路径哈希隔离在 `/tmp/ava-tts-<uid>-<repo_hash>.sock`（`0600` + 父目录安全校验）；
4. 模型缓存按 `(engine, resolved_model_dir, ref_audio_path, ref_audio_size, ref_audio_mtime_ns)` 精确建键
   （辅以 ICL 锚点/多音色配置指纹），切换时先显式释放旧权重 + `gc.collect()` + MLX 缓存清理再载新权重，
   严禁双倍常驻统一内存；
5. 空闲默认 `TTS_DAEMON_IDLE_S = 300` 秒后自动退出并清理 socket/pid/meta（`voice.daemon_idle_s = 0` 关闭守护）；
6. 客户端遇守护不可用/超时/启动失败/中途断连时打印明确降级提示并自动无缝回退到本地进程直跑。
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import math
import os
import selectors
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import paths  # 必须在任何 HF/ML 导入之前，把模型缓存钉到 SSD

# 03.5 顺听连续听 5–10 段约 1–3 分钟，5 分钟足够覆盖整轮修音不断链；
# 空闲超过 5 分钟自动退出释放 GB 级 Apple Silicon 统一内存（Perf v2 §4）。
TTS_DAEMON_IDLE_S: float = 300.0
# 本地 UDS 探活与连接超时（毫秒级通信，2 秒已涵盖系统短暂抖动）
CONNECT_TIMEOUT_S: float = 2.0
# 守护冷启只导入标准库与 paths、绑完 socket 就响应（不预载 MLX 权重），5 秒留足重盘余量
STARTUP_TIMEOUT_S: float = 5.0
# 单句请求上限：含首次懒载权重 15–30s + 串行排队与单句生成
SYNTH_TIMEOUT_S: float = 300.0
# 单条 JSONL 协议行上限，防止异常写入撑爆内存
MAX_LINE_BYTES: int = 1024 * 1024
SOCKET_MODE: int = 0o600
# 仅透传 Engine 构造与合成实际需要的字段，不把庞大的 readings/overlay 搬过 UDS
_ENGINE_CFG_KEYS: tuple[str, ...] = (
    "engine",
    "model",
    "ref_audio",
    "ref_text",
    "lang_code",
    "icl_anchor_audio",
    "icl_anchor_text",
    "voices",
    "emotions",
    "seed_offset",
    "segment_seeds",
)
_UNSET = object()


class DaemonUnavailableError(RuntimeError):
    """守护不可用/连接超时/启动失败/中途断连/安全校验未通过——客户端应自动回退本地直跑。"""


class DaemonSecurityError(DaemonUnavailableError):
    """Socket 或其父目录权限/属主/符号链接校验不通过。"""


class DaemonRemoteError(RuntimeError):
    """守护存活且返回结构化业务错误。"""

    def __init__(
        self,
        message: str,
        *,
        phase: str = "synthesize",
        error_type: str = "RuntimeError",
        is_system_exit: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.phase = phase
        self.error_type = error_type
        self.is_system_exit = is_system_exit


@dataclass(frozen=True)
class DaemonPaths:
    """单仓单用户隔离的守护配套文件路径。"""

    sock_path: Path
    pid_path: Path
    meta_path: Path
    spawn_lock_path: Path


@dataclass(frozen=True)
class ModelCacheKey:
    """守护模型缓存键。

    核心五维 `(engine, resolved_model_dir, ref_audio_path, ref_audio_size, ref_audio_mtime_ns)`
    显式落字段，外加 `extra_fingerprint` 覆盖 ICL 锚点 / 多音色 / 语种变化，防陈旧声学档案复用。
    """

    engine: str
    resolved_model_dir: str
    ref_audio_path: str
    ref_audio_size: int
    ref_audio_mtime_ns: int
    extra_fingerprint: str = ""

    def core_tuple(self) -> tuple[str, str, str, int, int]:
        return (
            self.engine,
            self.resolved_model_dir,
            self.ref_audio_path,
            self.ref_audio_size,
            self.ref_audio_mtime_ns,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "engine": self.engine,
            "resolved_model_dir": self.resolved_model_dir,
            "ref_audio_path": self.ref_audio_path,
            "ref_audio_size": self.ref_audio_size,
            "ref_audio_mtime_ns": self.ref_audio_mtime_ns,
            "extra_fingerprint": self.extra_fingerprint,
        }


def daemon_supported() -> bool:
    """当前平台是否支持 Unix Domain Socket 守护（Windows / 无 AF_UNIX 自动直跑）。"""
    return os.name == "posix" and hasattr(socket, "AF_UNIX")


def is_local_mlx_engine(cfg: dict) -> bool:
    """判断是否属于本地 MLX 推理路径（云端 CUDA 引擎绝不启用守护）。纯函数。"""
    kind = str(cfg.get("engine") or "").strip().lower()
    if not kind:
        return False
    if kind == "qwen3_tts_cuda" or kind.endswith("_cuda") or "cuda" in kind:
        return False
    return True


def resolve_daemon_idle_s(raw: object = _UNSET) -> float:
    """解析空闲超时秒数（`config/project.json` 的 `voice.daemon_idle_s`，默认 300s，0 表示关闭守护）。"""
    val = paths.conf("voice.daemon_idle_s", TTS_DAEMON_IDLE_S) if raw is _UNSET else raw
    if val is None:
        return float(TTS_DAEMON_IDLE_S)
    if isinstance(val, bool):
        raise ValueError(f"voice.daemon_idle_s 不能为布尔值（收到 {val!r}）")
    try:
        secs = float(val)
    except (TypeError, ValueError) as ex:
        raise ValueError(f"voice.daemon_idle_s 必须为非负数字（收到 {val!r}）") from ex
    if not math.isfinite(secs) or secs < 0.0:
        raise ValueError(f"voice.daemon_idle_s 必须为有限非负数（收到 {val!r}）")
    return secs


def daemon_paths(
    repo_root: Path | None = None,
    uid: int | None = None,
    base_dir: Path | None = None,
) -> DaemonPaths:
    """按 UID + 仓库路径哈希生成隔离路径：`/tmp/ava-tts-<uid>-<repo_hash>.sock`。纯函数。"""
    root = (repo_root if repo_root is not None else paths.ROOT).resolve()
    eff_uid = os.getuid() if uid is None else int(uid)
    repo_hash = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:12]
    stem = f"ava-tts-{eff_uid}-{repo_hash}"
    parent = Path("/tmp") if base_dir is None else Path(base_dir)
    return DaemonPaths(
        sock_path=parent / f"{stem}.sock",
        pid_path=parent / f"{stem}.pid",
        meta_path=parent / f"{stem}.meta.json",
        spawn_lock_path=parent / f"{stem}.spawn.lock",
    )


def validate_socket_parent(sock_path: Path, *, expected_uid: int | None = None) -> None:
    """校验 socket 父目录安全属性并拒绝符号链接劫持。

    - 父目录必须存在且为目录；
    - 若为全局可写目录（如 `/tmp` / `/private/tmp`），必须带 sticky bit（`0o1000`）且属主为 root 或当前用户；
    - 若非全局可写，属主必须为当前用户或 root；
    - 目标 `sock_path` 本身绝不能是符号链接。
    """
    uid = os.getuid() if expected_uid is None else int(expected_uid)
    parent = sock_path.parent
    try:
        st = os.stat(parent)
    except OSError as ex:
        raise DaemonSecurityError(f"socket 父目录不可访问：{parent}（{ex}）") from ex
    if not stat.S_ISDIR(st.st_mode):
        raise DaemonSecurityError(f"socket 父路径不是目录：{parent}")

    mode = stat.S_IMODE(st.st_mode)
    is_world_writable = bool(mode & 0o002)
    if is_world_writable:
        if not (st.st_mode & stat.S_ISVTX):
            raise DaemonSecurityError(
                f"socket 父目录 {parent} 全局可写且未设置 sticky bit（mode={oct(mode)}），拒绝使用"
            )
        if st.st_uid not in (0, uid):
            raise DaemonSecurityError(
                f"socket 父目录 {parent} 属主异常（uid={st.st_uid}，期望 0 或 {uid}）"
            )
    else:
        if st.st_uid not in (0, uid):
            raise DaemonSecurityError(
                f"socket 父目录 {parent} 不属于当前用户或 root（uid={st.st_uid}，期望 {uid}）"
            )

    try:
        lst = os.lstat(sock_path)
    except FileNotFoundError:
        return
    except OSError as ex:
        raise DaemonSecurityError(f"无法检查 socket 路径 {sock_path}：{ex}") from ex
    if stat.S_ISLNK(lst.st_mode):
        raise DaemonSecurityError(f"拒绝使用符号链接作为 socket：{sock_path}")


def validate_socket_file(sock_path: Path, *, expected_uid: int | None = None) -> None:
    """校验已存在的 socket 文件属主、类型与权限（严禁 group/other 位）。"""
    uid = os.getuid() if expected_uid is None else int(expected_uid)
    try:
        lst = os.lstat(sock_path)
    except FileNotFoundError as ex:
        raise DaemonUnavailableError(f"socket 不存在：{sock_path}") from ex
    except OSError as ex:
        raise DaemonSecurityError(f"无法检查 socket 文件 {sock_path}：{ex}") from ex

    if stat.S_ISLNK(lst.st_mode):
        raise DaemonSecurityError(f"socket 路径是符号链接：{sock_path}")
    if not stat.S_ISSOCK(lst.st_mode):
        raise DaemonSecurityError(f"目标路径不是 Unix socket：{sock_path}")
    if lst.st_uid != uid:
        raise DaemonSecurityError(
            f"socket 属主不匹配：{sock_path}（uid={lst.st_uid}，期望 {uid}）"
        )
    mode = stat.S_IMODE(lst.st_mode)
    if mode & 0o077:
        raise DaemonSecurityError(
            f"socket 权限过宽：{sock_path}（mode={oct(mode)}，要求 0600）"
        )


def resolve_model_dir_str(model_ref: str | Path, repo_root: Path | None = None) -> str:
    """与 `tts._resolve_model` 同口径解析模型目录（本地目录优先，否则保留 HF 仓库名）。"""
    root = paths.ROOT if repo_root is None else repo_root
    local = root / str(model_ref)
    if local.is_dir():
        return str(local.resolve())
    return str(model_ref)


def _file_fp(raw_path: str | Path | None, root: Path) -> tuple[str, int, int] | None:
    if not raw_path:
        return None
    p = (root / str(raw_path)).resolve()
    try:
        st = p.stat()
    except OSError:
        return (str(p), -1, -1)
    return (str(p), int(st.st_size), int(st.st_mtime_ns))


def build_model_cache_key(cfg: dict, repo_root: Path | None = None) -> ModelCacheKey:
    """构造精确模型缓存键 `(engine, resolved_model_dir, ref_audio_path, ref_audio_size, ref_audio_mtime_ns)`。

    同时把影响预提取声学档案的 `icl_anchor_audio`（含 size/mtime_ns）、`icl_anchor_text`、`ref_text`、
    `lang_code`、命名 `voices` 与情绪覆盖锚点文件指纹折叠进 `extra_fingerprint`，
    确保这些配置变动也能触发安全释放与重载；而 `readings` / `pinyin_injections` / `segment_seeds` /
    `overlay` 不进入缓存键，保证 03.5 连续修音 100% 命中常驻权重。
    """
    root = paths.ROOT if repo_root is None else repo_root
    engine = str(cfg.get("engine") or "").strip()
    model_dir = resolve_model_dir_str(cfg.get("model", ""), repo_root=root)
    ref_path = (root / str(cfg["ref_audio"])).resolve()
    st = ref_path.stat()

    extra_payload: dict[str, object] = {
        "ref_text": cfg.get("ref_text"),
        "lang_code": cfg.get("lang_code", "auto"),
        "icl_anchor_audio": _file_fp(cfg.get("icl_anchor_audio"), root),
        "icl_anchor_text": cfg.get("icl_anchor_text"),
    }
    raw_voices = cfg.get("voices")
    if isinstance(raw_voices, dict):
        voices_fp: dict[str, object] = {}
        for k in sorted(str(x) for x in raw_voices if not str(x).startswith("_")):
            entry = raw_voices[k]
            if not isinstance(entry, dict):
                continue
            voices_fp[k] = {
                "ref_audio": _file_fp(entry.get("ref_audio"), root),
                "ref_text": entry.get("ref_text"),
                "icl_anchor_audio": _file_fp(entry.get("icl_anchor_audio"), root),
                "icl_anchor_text": entry.get("icl_anchor_text"),
                "lang_code": entry.get("lang_code"),
            }
        if voices_fp:
            extra_payload["voices"] = voices_fp

    raw_emotions = cfg.get("emotions")
    if isinstance(raw_emotions, dict):
        emo_anchors: dict[str, object] = {}
        for k in sorted(str(x) for x in raw_emotions if not str(x).startswith("_")):
            entry = raw_emotions[k]
            if not isinstance(entry, dict):
                continue
            anc_a = entry.get("icl_anchor_audio")
            anc_t = entry.get("icl_anchor_text")
            if anc_a and anc_t:
                emo_anchors[k] = {
                    "icl_anchor_audio": _file_fp(anc_a, root),
                    "icl_anchor_text": anc_t,
                }
        if emo_anchors:
            extra_payload["emotion_anchors"] = emo_anchors

    extra_fp = hashlib.sha256(
        json.dumps(extra_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]

    return ModelCacheKey(
        engine=engine,
        resolved_model_dir=model_dir,
        ref_audio_path=str(ref_path),
        ref_audio_size=int(st.st_size),
        ref_audio_mtime_ns=int(st.st_mtime_ns),
        extra_fingerprint=extra_fp,
    )


def _json_safe(obj: object) -> object:
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


def _sanitize_daemon_cfg(cfg: dict) -> dict:
    return {
        k: _json_safe(cfg[k])
        for k in _ENGINE_CFG_KEYS
        if k in cfg
    }


def _clear_mlx_cache() -> None:
    """显式清理 MLX 统一内存池缓存（仅在 mlx.core 已加载时调用，不额外导入）。"""
    mx = sys.modules.get("mlx.core")
    if mx is None:
        return
    clear = getattr(mx, "clear_cache", None)
    if callable(clear):
        try:
            clear()
            return
        except Exception:  # noqa: BLE001
            pass
    metal = getattr(mx, "metal", None)
    metal_clear = getattr(metal, "clear_cache", None)
    if callable(metal_clear):
        try:
            metal_clear()
        except Exception:  # noqa: BLE001
            pass


def release_engine_memory(engine: object) -> None:
    """显式解绑旧引擎权重引用并触发 GC + MLX 统一内存回收，严禁新旧双倍常驻。"""
    if engine is not None:
        close_fn = getattr(engine, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:  # noqa: BLE001
                pass
        for attr in (
            "model",
            "voice_prompt",
            "_default_xvec_prompt",
            "_mlx_spk_embed",
            "_mlx_anchor_codes",
            "_mlx_anchor_text_ids",
            "ref_mel",
            "_voice_profiles",
            "_emotion_profiles",
        ):
            if hasattr(engine, attr):
                try:
                    setattr(engine, attr, None)
                except Exception:  # noqa: BLE001
                    pass
    del engine
    gc.collect()
    _clear_mlx_cache()


class ModelCache:
    """单槽位精确模型缓存：切换键时严格先释放旧权重，再载入新权重。"""

    def __init__(
        self,
        *,
        loader: Callable[[dict], object],
        release_fn: Callable[[object], None] = release_engine_memory,
    ) -> None:
        self._loader = loader
        self._release_fn = release_fn
        self._key: ModelCacheKey | None = None
        self._engine: object | None = None

    @property
    def current_key(self) -> ModelCacheKey | None:
        return self._key

    @property
    def has_model(self) -> bool:
        return self._engine is not None

    def get_or_load(self, cfg: dict, key: ModelCacheKey) -> tuple[object, bool]:
        if self._engine is not None and self._key == key:
            return self._engine, True
        # 切换引擎/模型/参考音：先显式置空并释放旧权重，再载新权重（杜绝双倍常驻内存）
        if self._engine is not None:
            old = self._engine
            self._engine = None
            self._key = None
            self._release_fn(old)
            del old
        new_engine = self._loader(cfg)
        self._engine = new_engine
        self._key = key
        return new_engine, False

    def clear(self) -> None:
        if self._engine is not None:
            old = self._engine
            self._engine = None
            self._key = None
            self._release_fn(old)
            del old


def _atomic_write_private(dest: Path, text: str) -> None:
    """以 0600 权限原子落盘守护配套 pid/meta 文件。"""
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}_{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, SOCKET_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, SOCKET_MODE)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _is_tts_daemon_pid(pid: int) -> bool:
    """二次核验 PID 确属 `pipeline.tts_daemon` 进程，防止 OS PID 复用导致误杀无关进程。"""
    if not _pid_alive(pid):
        return False
    try:
        out = subprocess.check_output(
            ["ps", "-p", str(pid), "-o", "command="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        ).strip()
    except Exception:  # noqa: BLE001
        return False
    return "pipeline.tts_daemon" in out


def _read_pid_file(pid_path: Path) -> int | None:
    try:
        lst = os.lstat(pid_path)
    except OSError:
        return None
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        return None
    try:
        raw = pid_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(raw) if raw.isdigit() else None


def _safe_unlink_owned(path: Path, expected_uid: int) -> None:
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError:
        return
    if stat.S_ISLNK(lst.st_mode):
        return
    if lst.st_uid != expected_uid:
        return
    try:
        path.unlink()
    except OSError:
        pass


def _recv_json_line(conn: socket.socket, *, max_bytes: int = MAX_LINE_BYTES) -> dict:
    buf = bytearray()
    while True:
        chunk = conn.recv(65536)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ValueError(f"单条协议报文超过上限 {max_bytes} 字节")
        if b"\n" in chunk:
            break
    if not buf:
        raise EOFError("对端在返回完整报文前关闭了连接")
    line = bytes(buf).split(b"\n", 1)[0]
    data = json.loads(line.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("协议报文顶层必须是 JSON 对象")
    return data


def _send_json_line(conn: socket.socket, payload: dict) -> None:
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    conn.sendall(raw)


def _default_loader(cfg: dict) -> object:
    from . import tts

    return tts.Engine(cfg)


def _default_synthesizer(
    engine: object,
    text: str,
    dest: Path,
    attempt: int,
    seed: int,
    emo_params: dict | None,
    voice: str | None,
) -> int:
    """调用本地 Engine.synthesize 写到同目录临时文件再原子替换至 dest，防中途崩溃留残片。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = dest.with_name(f".{dest.name}.d{os.getpid()}.tmp")
    try:
        synth = getattr(engine, "synthesize")
        if voice is not None:
            rate = synth(text, tmp_wav, attempt, seed=seed, emo_params=emo_params, voice=voice)
        else:
            rate = synth(text, tmp_wav, attempt, seed=seed, emo_params=emo_params)
        os.replace(tmp_wav, dest)
        return int(rate)
    finally:
        tmp_wav.unlink(missing_ok=True)


class TTSDaemonServer:
    """单进程串行 UDS 推理守护服务（支持可注入回调与极短 idle 实测）。"""

    def __init__(
        self,
        dp: DaemonPaths,
        *,
        idle_s: float = TTS_DAEMON_IDLE_S,
        repo_root: Path | None = None,
        loader: Callable[[dict], object] | None = None,
        synthesizer: Callable[
            [object, str, Path, int, int, dict | None, str | None], int
        ] | None = None,
        release_fn: Callable[[object], None] = release_engine_memory,
        now_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if idle_s <= 0:
            raise ValueError(f"守护进程 idle_s 必须大于 0（收到 {idle_s!r}）")
        self.dp = dp
        self.idle_s = float(idle_s)
        self.repo_root = (paths.ROOT if repo_root is None else repo_root).resolve()
        self._cache = ModelCache(
            loader=loader or _default_loader,
            release_fn=release_fn,
        )
        self._synthesizer = synthesizer or _default_synthesizer
        self._now = now_fn
        self._started_wall = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._last_activity = self._now()
        self._requests_served = 0
        self._stop_requested = False
        self._synth_lock = threading.Lock()
        self._ready_event = threading.Event()
        self._uid = os.getuid()

    def request_stop(self) -> None:
        self._stop_requested = True

    def wait_ready(self, timeout: float = 5.0) -> bool:
        return self._ready_event.wait(timeout=timeout)

    def _remaining_idle_s(self) -> float:
        return max(0.0, self.idle_s - (self._now() - self._last_activity))

    def _status_payload(self) -> dict[str, object]:
        cur = self._cache.current_key
        return {
            "ok": True,
            "pid": os.getpid(),
            "repo_root": str(self.repo_root),
            "sock_path": str(self.dp.sock_path),
            "started_at": self._started_wall,
            "idle_s": round(self.idle_s, 3),
            "remaining_idle_s": round(self._remaining_idle_s(), 3),
            "requests_served": self._requests_served,
            "loaded": cur.to_dict() if cur is not None else None,
        }

    def _write_meta(self) -> None:
        _atomic_write_private(
            self.dp.meta_path,
            json.dumps(self._status_payload(), ensure_ascii=False, indent=2),
        )

    def handle_request(self, req: dict) -> dict:
        """处理单条 UDS 请求（串行持锁，捕获所有异常回传而不崩守护）。"""
        op = req.get("op")
        if op == "status":
            return self._status_payload()
        if op == "stop":
            self._stop_requested = True
            return {"ok": True, "stopping": True, "pid": os.getpid()}
        if op != "synthesize":
            return {
                "ok": False,
                "phase": "protocol",
                "error_type": "ValueError",
                "error": f"不支持的请求操作：{op!r}",
                "is_system_exit": False,
            }

        with self._synth_lock:
            phase = "validate"
            try:
                cfg = req.get("cfg")
                text = req.get("text")
                dest_raw = req.get("dest")
                attempt = req.get("attempt")
                seed = req.get("seed")
                emo_params = req.get("emo_params")
                voice = req.get("voice")

                if not isinstance(cfg, dict):
                    raise ValueError("synthesize 请求缺少合法 cfg 字典")
                if not is_local_mlx_engine(cfg):
                    raise ValueError(
                        f"守护进程仅限本地 MLX 推理路径，拒绝云端/非本地引擎：{cfg.get('engine')!r}"
                    )
                if not isinstance(text, str):
                    raise ValueError("synthesize 请求缺少合法 text 字符串")
                if not isinstance(dest_raw, str) or not dest_raw:
                    raise ValueError("synthesize 请求缺少合法 dest 路径")
                dest = Path(dest_raw)
                if not dest.is_absolute():
                    raise ValueError(f"synthesize 的 dest 必须为绝对路径：{dest_raw!r}")
                if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
                    raise ValueError(f"synthesize 的 attempt 非法：{attempt!r}")
                if isinstance(seed, bool) or not isinstance(seed, int):
                    raise ValueError(f"synthesize 的 seed 非法：{seed!r}")
                if emo_params is not None and not isinstance(emo_params, dict):
                    raise ValueError("synthesize 的 emo_params 必须为字典或 null")
                if voice is not None and not isinstance(voice, str):
                    raise ValueError("synthesize 的 voice 必须为字符串或 null")

                phase = "load"
                key = build_model_cache_key(cfg, repo_root=self.repo_root)
                engine, cache_hit = self._cache.get_or_load(cfg, key)

                phase = "synthesize"
                rate = self._synthesizer(engine, text, dest, attempt, seed, emo_params, voice)

                self._requests_served += 1
                self._last_activity = self._now()
                self._write_meta()
                return {
                    "ok": True,
                    "sample_rate": int(rate),
                    "cache_hit": cache_hit,
                }
            except SystemExit as ex:
                self._last_activity = self._now()
                return {
                    "ok": False,
                    "phase": phase,
                    "error_type": "SystemExit",
                    "error": str(ex),
                    "is_system_exit": True,
                }
            except Exception as ex:  # noqa: BLE001
                self._last_activity = self._now()
                return {
                    "ok": False,
                    "phase": phase,
                    "error_type": type(ex).__name__,
                    "error": str(ex),
                    "is_system_exit": False,
                }

    def _prepare_socket(self) -> socket.socket:
        validate_socket_parent(self.dp.sock_path, expected_uid=self._uid)
        if self.dp.sock_path.exists():
            # 若已有同仓活守护在监听，拒绝重复拉起
            try:
                resp = send_request(
                    self.dp.sock_path,
                    {"op": "status"},
                    connect_timeout_s=0.5,
                    read_timeout_s=1.0,
                    expected_uid=self._uid,
                )
                if resp.get("ok"):
                    raise RuntimeError(
                        f"已有活跃 TTS 守护进程在监听 {self.dp.sock_path}（pid={resp.get('pid')}）"
                    )
            except DaemonUnavailableError:
                pass
            _safe_unlink_owned(self.dp.sock_path, self._uid)

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o177)
        try:
            srv.bind(str(self.dp.sock_path))
            os.chmod(self.dp.sock_path, SOCKET_MODE)
        except BaseException:
            srv.close()
            _safe_unlink_owned(self.dp.sock_path, self._uid)
            raise
        finally:
            os.umask(old_umask)

        validate_socket_file(self.dp.sock_path, expected_uid=self._uid)
        srv.listen(16)
        srv.setblocking(False)
        return srv

    def _cleanup_files(self) -> None:
        # 仅在 pid 文件仍属于本进程（或不存在）时清理，避免旧进程退出误删新拉起守护的文件
        owner_pid = _read_pid_file(self.dp.pid_path)
        if owner_pid is None or owner_pid == os.getpid():
            _safe_unlink_owned(self.dp.sock_path, self._uid)
            _safe_unlink_owned(self.dp.pid_path, self._uid)
            _safe_unlink_owned(self.dp.meta_path, self._uid)

    def serve_forever(self) -> None:
        if not daemon_supported():
            raise RuntimeError("当前平台不支持 Unix Domain Socket 守护进程")

        srv = self._prepare_socket()
        sel = selectors.DefaultSelector()
        sel.register(srv, selectors.EVENT_READ)

        prev_handlers: dict[int, object] = {}
        is_main = threading.current_thread() is threading.main_thread()
        if is_main:
            def _on_signal(_signum: int, _frame: object) -> None:
                self._stop_requested = True

            for sig in (signal.SIGTERM, signal.SIGINT):
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _on_signal)

        try:
            _atomic_write_private(self.dp.pid_path, f"{os.getpid()}\n")
            self._last_activity = self._now()
            self._write_meta()
            self._ready_event.set()

            while not self._stop_requested:
                remaining = self._remaining_idle_s()
                if remaining <= 0.0:
                    break
                wait_s = min(0.25, remaining)
                try:
                    events = sel.select(timeout=wait_s)
                except InterruptedError:
                    continue
                if not events:
                    continue
                for _key, _mask in events:
                    try:
                        conn, _ = srv.accept()
                    except BlockingIOError:
                        continue
                    with conn:
                        conn.settimeout(5.0)
                        try:
                            req = _recv_json_line(conn)
                        except Exception as ex:  # noqa: BLE001
                            try:
                                _send_json_line(conn, {
                                    "ok": False,
                                    "phase": "protocol",
                                    "error_type": type(ex).__name__,
                                    "error": str(ex),
                                    "is_system_exit": False,
                                })
                            except OSError:
                                pass
                            continue
                        resp = self.handle_request(req)
                        try:
                            _send_json_line(conn, resp)
                        except OSError:
                            pass
                    if self._stop_requested:
                        break
        finally:
            self._cache.clear()
            try:
                sel.unregister(srv)
            except Exception:  # noqa: BLE001
                pass
            sel.close()
            srv.close()
            self._cleanup_files()
            if is_main:
                for sig, prev in prev_handlers.items():
                    try:
                        signal.signal(sig, prev)
                    except Exception:  # noqa: BLE001
                        pass


def send_request(
    sock_path: Path,
    payload: dict,
    *,
    connect_timeout_s: float = CONNECT_TIMEOUT_S,
    read_timeout_s: float = SYNTH_TIMEOUT_S,
    expected_uid: int | None = None,
) -> dict:
    """向本机 UDS 守护发送单条 JSON 请求并读取单条响应。"""
    if not daemon_supported():
        raise DaemonUnavailableError("当前平台不支持 Unix Domain Socket")
    validate_socket_parent(sock_path, expected_uid=expected_uid)
    validate_socket_file(sock_path, expected_uid=expected_uid)

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(connect_timeout_s)
        sock.connect(str(sock_path))
        sock.settimeout(read_timeout_s)
        _send_json_line(sock, payload)
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        return _recv_json_line(sock)
    except DaemonUnavailableError:
        raise
    except (OSError, TimeoutError, EOFError, ValueError, json.JSONDecodeError) as ex:
        raise DaemonUnavailableError(f"UDS 通信失败（{type(ex).__name__}: {ex}）") from ex
    finally:
        sock.close()


def _spawn_daemon_process(
    dp: DaemonPaths,
    *,
    idle_s: float,
    repo_root: Path,
    base_dir: Path | None,
) -> subprocess.Popen:
    cmd = [
        sys.executable,
        "-m",
        "pipeline.tts_daemon",
        "serve",
        "--idle-s",
        str(idle_s),
        "--repo-root",
        str(repo_root),
    ]
    if base_dir is not None:
        cmd.extend(["--base-dir", str(base_dir)])
    env = os.environ.copy()
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return subprocess.Popen(
        cmd,
        cwd=str(repo_root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def ensure_daemon_running(
    dp: DaemonPaths,
    *,
    idle_s: float,
    repo_root: Path,
    base_dir: Path | None = None,
    startup_timeout_s: float = STARTUP_TIMEOUT_S,
    spawn_fn: Callable[..., subprocess.Popen] | None = None,
) -> dict:
    """确保本仓守护进程存活并返回 status 响应；启动或连接失败抛 `DaemonUnavailableError`。"""
    if not daemon_supported():
        raise DaemonUnavailableError("当前平台不支持 Unix Domain Socket")
    uid = os.getuid()
    validate_socket_parent(dp.sock_path, expected_uid=uid)

    # 快路径：守护已在线
    if dp.sock_path.exists():
        try:
            resp = send_request(
                dp.sock_path,
                {"op": "status"},
                connect_timeout_s=CONNECT_TIMEOUT_S,
                read_timeout_s=CONNECT_TIMEOUT_S,
                expected_uid=uid,
            )
            if resp.get("ok"):
                return resp
        except DaemonSecurityError:
            raise
        except DaemonUnavailableError:
            pass

    # 短暂拉起互斥锁，避免两个并发客户端同时拉起两份守护
    lock_fd: int | None = None
    for _ in range(2):
        try:
            lock_fd = os.open(
                dp.spawn_lock_path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                SOCKET_MODE,
            )
            os.write(lock_fd, f"{os.getpid()}\n".encode("utf-8"))
            break
        except FileExistsError:
            holder = _read_pid_file(dp.spawn_lock_path)
            if holder is not None and _pid_alive(holder):
                # 另一进程正在拉起：等它完成
                deadline = time.monotonic() + startup_timeout_s
                while time.monotonic() < deadline:
                    if dp.sock_path.exists():
                        try:
                            resp = send_request(
                                dp.sock_path,
                                {"op": "status"},
                                connect_timeout_s=0.5,
                                read_timeout_s=1.0,
                                expected_uid=uid,
                            )
                            if resp.get("ok"):
                                return resp
                        except DaemonUnavailableError:
                            pass
                    if not _pid_alive(holder):
                        break
                    time.sleep(0.05)
                raise DaemonUnavailableError("等待并发启动的 TTS 守护就绪超时")
            _safe_unlink_owned(dp.spawn_lock_path, uid)
        except OSError as ex:
            raise DaemonUnavailableError(f"无法获取守护拉起锁：{ex}") from ex

    if lock_fd is None:
        raise DaemonUnavailableError("无法获取守护拉起锁")

    try:
        # 持锁后再探一次，防止刚被另一个进程拉起
        if dp.sock_path.exists():
            try:
                resp = send_request(
                    dp.sock_path,
                    {"op": "status"},
                    connect_timeout_s=0.5,
                    read_timeout_s=1.0,
                    expected_uid=uid,
                )
                if resp.get("ok"):
                    return resp
            except DaemonSecurityError:
                raise
            except DaemonUnavailableError:
                # 仅在旧 PID 已不存活时清理陈旧文件
                old_pid = _read_pid_file(dp.pid_path)
                if old_pid is None or not _pid_alive(old_pid):
                    _safe_unlink_owned(dp.sock_path, uid)
                    _safe_unlink_owned(dp.pid_path, uid)
                    _safe_unlink_owned(dp.meta_path, uid)

        spawner = spawn_fn or _spawn_daemon_process
        try:
            proc = spawner(dp, idle_s=idle_s, repo_root=repo_root, base_dir=base_dir)
        except Exception as ex:  # noqa: BLE001
            raise DaemonUnavailableError(f"拉起 TTS 守护进程失败：{ex}") from ex

        deadline = time.monotonic() + startup_timeout_s
        last_err: str = "等待守护监听超时"
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise DaemonUnavailableError(f"TTS 守护进程启动后立即退出（exit={proc.returncode}）")
            if dp.sock_path.exists():
                try:
                    resp = send_request(
                        dp.sock_path,
                        {"op": "status"},
                        connect_timeout_s=0.5,
                        read_timeout_s=1.0,
                        expected_uid=uid,
                    )
                    if resp.get("ok"):
                        return resp
                except DaemonSecurityError:
                    raise
                except DaemonUnavailableError as ex:
                    last_err = str(ex)
            time.sleep(0.05)
        raise DaemonUnavailableError(f"TTS 守护进程启动超时（{startup_timeout_s:.1f}s；{last_err}）")
    finally:
        try:
            os.close(lock_fd)
        except OSError:
            pass
        _safe_unlink_owned(dp.spawn_lock_path, uid)


def _validate_cfg_files_before_daemon(cfg: dict, repo_root: Path) -> None:
    """与 `tts.Engine.__init__` 同口径做前置校验，缺干声直接早失败（不白拉守护）。"""
    ref_audio = (repo_root / str(cfg["ref_audio"])).resolve()
    if not ref_audio.exists():
        raise SystemExit(f"FAIL 参考干声不存在：{ref_audio}")
    raw_anc_a = cfg.get("icl_anchor_audio")
    raw_anc_t = cfg.get("icl_anchor_text")
    if bool(raw_anc_a) != bool(raw_anc_t):
        raise SystemExit("FAIL icl_anchor_audio 与 icl_anchor_text 必须成对配置")
    if raw_anc_a and raw_anc_t:
        anc_path = (repo_root / str(raw_anc_a)).resolve()
        if not anc_path.exists():
            raise SystemExit(f"FAIL ICL 锚点干声不存在：{anc_path}")


class DaemonEngineProxy:
    """与 `tts.Engine` 对齐的客户端代理：走本地 UDS 守护，不可用/中途断连自动回退本地直跑。"""

    def __init__(
        self,
        cfg: dict,
        *,
        direct_factory: Callable[[dict], object],
        dp: DaemonPaths,
        idle_s: float = TTS_DAEMON_IDLE_S,
        repo_root: Path | None = None,
        base_dir: Path | None = None,
        auto_start: bool = True,
        connect_timeout_s: float = CONNECT_TIMEOUT_S,
        read_timeout_s: float = SYNTH_TIMEOUT_S,
        spawn_fn: Callable[..., subprocess.Popen] | None = None,
    ) -> None:
        self.cfg = cfg
        self.kind = str(cfg["engine"])
        self.seed_offset = int(cfg.get("seed_offset", 0))
        self.segment_seeds = {
            str(k): int(v)
            for k, v in (cfg.get("segment_seeds") or {}).items()
            if not str(k).startswith("_")
        }
        self._direct_factory = direct_factory
        self._dp = dp
        self._idle_s = float(idle_s)
        self._repo_root = (paths.ROOT if repo_root is None else repo_root).resolve()
        self._base_dir = base_dir
        self._auto_start = auto_start
        self._connect_timeout_s = connect_timeout_s
        self._read_timeout_s = read_timeout_s
        self._spawn_fn = spawn_fn
        self._fallback_engine: object | None = None
        self._reported_hit = False

    @property
    def fell_back(self) -> bool:
        return self._fallback_engine is not None

    def _fallback_synthesize(
        self,
        reason: str,
        text: str,
        dest: Path,
        attempt: int,
        seed: int,
        emo_params: dict | None,
        voice: str | None,
    ) -> int:
        if self._fallback_engine is None:
            print(
                f"WARN [tts-daemon] 守护不可用（{reason}），自动回退到本地进程直跑",
                file=sys.stderr,
            )
            self._fallback_engine = self._direct_factory(self.cfg)
        synth = getattr(self._fallback_engine, "synthesize")
        if voice is not None:
            return int(synth(text, dest, attempt, seed=seed, emo_params=emo_params, voice=voice))
        return int(synth(text, dest, attempt, seed=seed, emo_params=emo_params))

    def synthesize(
        self,
        text: str,
        dest: Path,
        attempt: int,
        seed: int,
        emo_params: dict | None = None,
        voice: str | None = None,
    ) -> int:
        if self._fallback_engine is not None:
            return self._fallback_synthesize(
                "已切换直跑", text, dest, attempt, seed, emo_params, voice
            )

        abs_dest = Path(dest).resolve()
        abs_dest.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "op": "synthesize",
            "cfg": _sanitize_daemon_cfg(self.cfg),
            "text": text,
            "dest": str(abs_dest),
            "attempt": int(attempt),
            "seed": int(seed),
            "emo_params": _json_safe(emo_params) if emo_params is not None else None,
            "voice": voice,
        }
        try:
            try:
                resp = send_request(
                    self._dp.sock_path,
                    payload,
                    connect_timeout_s=self._connect_timeout_s,
                    read_timeout_s=self._read_timeout_s,
                )
            except DaemonSecurityError:
                raise
            except DaemonUnavailableError:
                if not self._auto_start:
                    raise
                ensure_daemon_running(
                    self._dp,
                    idle_s=self._idle_s,
                    repo_root=self._repo_root,
                    base_dir=self._base_dir,
                    spawn_fn=self._spawn_fn,
                )
                resp = send_request(
                    self._dp.sock_path,
                    payload,
                    connect_timeout_s=self._connect_timeout_s,
                    read_timeout_s=self._read_timeout_s,
                )
        except DaemonUnavailableError as ex:
            return self._fallback_synthesize(
                str(ex), text, dest, attempt, seed, emo_params, voice
            )

        if not resp.get("ok"):
            err = DaemonRemoteError(
                str(resp.get("error") or "未知守护错误"),
                phase=str(resp.get("phase") or "synthesize"),
                error_type=str(resp.get("error_type") or "RuntimeError"),
                is_system_exit=bool(resp.get("is_system_exit")),
            )
            if err.is_system_exit:
                raise SystemExit(err.message)
            if err.phase in ("load", "protocol"):
                return self._fallback_synthesize(
                    f"{err.error_type}: {err.message}",
                    text,
                    dest,
                    attempt,
                    seed,
                    emo_params,
                    voice,
                )
            raise RuntimeError(err.message)

        if resp.get("cache_hit") and not self._reported_hit:
            self._reported_hit = True
            print("[tts-daemon] 命中常驻本地模型权重（免冷加载）", file=sys.stderr)
        return int(resp["sample_rate"])


def create_engine_or_proxy(
    cfg: dict,
    *,
    direct_factory: Callable[[dict], object],
    repo_root: Path | None = None,
    idle_s: float | None = None,
    base_dir: Path | None = None,
    auto_start: bool = True,
    connect_timeout_s: float = CONNECT_TIMEOUT_S,
    read_timeout_s: float = SYNTH_TIMEOUT_S,
    spawn_fn: Callable[..., subprocess.Popen] | None = None,
) -> object:
    """`tts.py` 引擎创建入口：本地 MLX 路径且启用守护时返回代理，其余直接本地构造。

    - 云端引擎（如 `qwen3_tts_cuda`）绝不触碰守护；
    - `voice.daemon_idle_s == 0` 显式关闭守护走直跑；
    - 守护拉起失败/安全校验失败时打印降级提示并无缝回退 `direct_factory(cfg)`。
    """
    if not is_local_mlx_engine(cfg):
        return direct_factory(cfg)
    if not daemon_supported():
        return direct_factory(cfg)

    eff_idle = resolve_daemon_idle_s() if idle_s is None else resolve_daemon_idle_s(idle_s)
    if eff_idle <= 0.0:
        return direct_factory(cfg)

    root = (paths.ROOT if repo_root is None else repo_root).resolve()
    _validate_cfg_files_before_daemon(cfg, root)
    dp = daemon_paths(repo_root=root, base_dir=base_dir)

    if auto_start:
        try:
            ensure_daemon_running(
                dp,
                idle_s=eff_idle,
                repo_root=root,
                base_dir=base_dir,
                spawn_fn=spawn_fn,
            )
        except DaemonUnavailableError as ex:
            print(
                f"WARN [tts-daemon] 守护不可用（{ex}），自动回退到本地进程直跑",
                file=sys.stderr,
            )
            return direct_factory(cfg)

    return DaemonEngineProxy(
        cfg,
        direct_factory=direct_factory,
        dp=dp,
        idle_s=eff_idle,
        repo_root=root,
        base_dir=base_dir,
        auto_start=auto_start,
        connect_timeout_s=connect_timeout_s,
        read_timeout_s=read_timeout_s,
        spawn_fn=spawn_fn,
    )


def daemon_status(
    *,
    repo_root: Path | None = None,
    base_dir: Path | None = None,
) -> dict[str, object]:
    """查询本仓本地 MLX 配音守护状态（存活/加载模型/剩余保活时间）。"""
    root = (paths.ROOT if repo_root is None else repo_root).resolve()
    dp = daemon_paths(repo_root=root, base_dir=base_dir)
    configured_idle = resolve_daemon_idle_s()
    base_info: dict[str, object] = {
        "running": False,
        "pid": None,
        "sock_path": str(dp.sock_path),
        "idle_s": configured_idle,
        "remaining_idle_s": None,
        "requests_served": None,
        "loaded": None,
        "note": None,
    }
    if not daemon_supported():
        base_info["note"] = "当前平台不支持 Unix Domain Socket 守护"
        return base_info
    if not dp.sock_path.exists():
        stale_pid = _read_pid_file(dp.pid_path)
        if stale_pid is not None and not _pid_alive(stale_pid):
            base_info["note"] = f"发现残留 pid 文件（pid={stale_pid} 已退出）"
        return base_info
    try:
        resp = send_request(
            dp.sock_path,
            {"op": "status"},
            connect_timeout_s=CONNECT_TIMEOUT_S,
            read_timeout_s=CONNECT_TIMEOUT_S,
        )
    except DaemonUnavailableError as ex:
        base_info["note"] = str(ex)
        return base_info

    if not resp.get("ok"):
        base_info["note"] = str(resp.get("error") or "status 返回异常")
        return base_info

    return {
        "running": True,
        "pid": resp.get("pid"),
        "sock_path": str(dp.sock_path),
        "idle_s": resp.get("idle_s", configured_idle),
        "remaining_idle_s": resp.get("remaining_idle_s"),
        "requests_served": resp.get("requests_served"),
        "loaded": resp.get("loaded"),
        "note": None,
    }


def daemon_stop(
    *,
    repo_root: Path | None = None,
    base_dir: Path | None = None,
    timeout_s: float = 3.0,
) -> dict[str, object]:
    """立即停止本仓本地 MLX 配音守护并清理 socket/pid/meta 文件。"""
    root = (paths.ROOT if repo_root is None else repo_root).resolve()
    dp = daemon_paths(repo_root=root, base_dir=base_dir)
    uid = os.getuid()
    if not daemon_supported():
        return {"stopped": False, "was_running": False, "pid": None, "sock_path": str(dp.sock_path), "cleaned": False}

    pid: int | None = _read_pid_file(dp.pid_path)
    was_running = False

    if dp.sock_path.exists():
        try:
            resp = send_request(
                dp.sock_path,
                {"op": "stop"},
                connect_timeout_s=CONNECT_TIMEOUT_S,
                read_timeout_s=CONNECT_TIMEOUT_S,
                expected_uid=uid,
            )
            if resp.get("ok"):
                was_running = True
                if isinstance(resp.get("pid"), int):
                    pid = resp["pid"]
                deadline = time.monotonic() + timeout_s
                same_proc = pid is not None and pid == os.getpid()
                while time.monotonic() < deadline:
                    if same_proc:
                        if not dp.sock_path.exists() and not dp.pid_path.exists():
                            break
                    elif not dp.sock_path.exists() and (pid is None or not _pid_alive(pid)):
                        break
                    time.sleep(0.05)
        except DaemonSecurityError:
            raise
        except DaemonUnavailableError:
            pass

    # 若 UDS 未能及时退出（例如正在推理阻塞中）或 socket 已坏但原守护仍活着，核验命令行后 SIGTERM
    same_process = pid is not None and pid == os.getpid()
    if pid is not None and not same_process and _pid_alive(pid) and _is_tts_daemon_pid(pid):
        was_running = True
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline and _pid_alive(pid):
            time.sleep(0.05)

    had_files = any(p.exists() for p in (dp.sock_path, dp.pid_path, dp.meta_path))
    if pid is None or same_process or not _pid_alive(pid) or not _is_tts_daemon_pid(pid):
        _safe_unlink_owned(dp.sock_path, uid)
        _safe_unlink_owned(dp.pid_path, uid)
        _safe_unlink_owned(dp.meta_path, uid)

    cleaned = had_files and not dp.sock_path.exists() and not dp.pid_path.exists()
    if same_process:
        stopped = was_running and not dp.sock_path.exists() and not dp.pid_path.exists()
    else:
        stopped = was_running and (pid is None or not _pid_alive(pid))
    return {
        "stopped": stopped,
        "was_running": was_running,
        "pid": pid,
        "sock_path": str(dp.sock_path),
        "cleaned": cleaned,
    }


def format_daemon_status(info: dict[str, object]) -> str:
    """将 `daemon_status()` 结果格式化为终端可读输出。"""
    if not info.get("running"):
        idle_s = info.get("idle_s")
        disabled_note = "（已设 voice.daemon_idle_s=0 禁用）" if idle_s == 0 else f"（默认空闲退出 {idle_s}s）"
        extra = f"；{info['note']}" if info.get("note") else ""
        return f"TTS 守护进程未运行{disabled_note}（socket: {info['sock_path']}{extra}）"

    loaded = info.get("loaded")
    if isinstance(loaded, dict):
        model_desc = (
            f"engine={loaded.get('engine')}  model={loaded.get('resolved_model_dir')}\n"
            f"  ref_audio={loaded.get('ref_audio_path')}"
        )
    else:
        model_desc = "（尚未加载模型权重）"
    return (
        f"TTS 守护进程运行中（pid={info['pid']}，socket={info['sock_path']}）\n"
        f"  加载模型：{model_desc}\n"
        f"  已服务请求：{info.get('requests_served', 0)} 次  "
        f"剩余保活：{info.get('remaining_idle_s')}s / {info.get('idle_s')}s"
    )


def format_daemon_stop(info: dict[str, object]) -> str:
    """将 `daemon_stop()` 结果格式化为终端可读输出。"""
    if info.get("stopped"):
        return f"[OK] 已停止 TTS 守护进程（pid={info.get('pid')}）并释放模型内存"
    if info.get("was_running"):
        return f"WARN 已向 TTS 守护进程（pid={info.get('pid')}）发送停止信号，进程仍在收尾中"
    if info.get("cleaned"):
        return f"[OK] TTS 守护进程未运行，已清理残留文件（{info.get('sock_path')}）"
    return f"TTS 守护进程未运行（无需停机；socket: {info.get('sock_path')}）"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="本地 MLX 配音短保活守护进程")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="启动本地 MLX 配音短保活 UDS 守护进程")
    s.add_argument("--idle-s", type=float, default=TTS_DAEMON_IDLE_S,
                   help="空闲自动退出秒数（默认 %(default)s）")
    s.add_argument("--repo-root", type=Path, default=paths.ROOT,
                   help="仓库根目录（用于隔离 socket 与解析相对路径）")
    s.add_argument("--base-dir", type=Path, default=None,
                   help="覆盖 socket 父目录（默认 /tmp，主要用于隔离测试）")

    st = sub.add_parser("status", help="查看当前仓库配音守护状态")
    st.add_argument("--repo-root", type=Path, default=paths.ROOT)
    st.add_argument("--base-dir", type=Path, default=None)

    sp = sub.add_parser("stop", help="停止当前仓库配音守护并释放内存")
    sp.add_argument("--repo-root", type=Path, default=paths.ROOT)
    sp.add_argument("--base-dir", type=Path, default=None)

    args = ap.parse_args(argv)
    if args.cmd == "serve":
        repo_root = args.repo_root.resolve()
        paths.ROOT = repo_root
        dp = daemon_paths(repo_root=repo_root, base_dir=args.base_dir)
        server = TTSDaemonServer(dp, idle_s=args.idle_s, repo_root=repo_root)
        server.serve_forever()
        return 0
    if args.cmd == "status":
        print(format_daemon_status(daemon_status(repo_root=args.repo_root, base_dir=args.base_dir)))
        return 0
    if args.cmd == "stop":
        print(format_daemon_stop(daemon_stop(repo_root=args.repo_root, base_dir=args.base_dir)))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
