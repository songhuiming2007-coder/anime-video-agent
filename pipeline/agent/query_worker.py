"""桌面端 host 常驻只读 Python Query Worker（Perf v2 P3）。

协议（JSONL，一请求一行、一响应一行）：
- stdin  请求: {"id": str, "op": str, "args": dict, "stdoutMax"?: int}
- stdout 响应: {"id": str, "ok": bool, "stdout": str, "stderr": str, "returncode": int, "stdoutOverflow": bool}

安全与隔离边界：
1. 硬白名单仅放行 6 个纯只读查询（STATUS / VOICE_INFO / AUTH_STATUS / PROBE_MODEL_LIST / PROJECT_META / SCRIPT_STAT），
   严禁接入任何写操作；非白名单 op 直接拒绝且不执行。
2. 所有业务直接复用现有模块函数，绝不复制业务逻辑；每次执行前清空相关配置进程级缓存，确保与短命冷启结果一致。
3. 执行期严格重定向 sys.stdout / sys.stderr / sys.stdin，杜绝内部 print 污染协议帧或偷读后续请求。
4. 单条请求异常（含 SystemExit）隔离捕获回传，不崩 worker；stdin EOF 时干净退出（exit 0）。
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import stat as stat_mod
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any, TextIO

# 与 desktop/src/shared/constants.ts 同口径的 stdout/stderr 字节上限
SPAWN_TAIL_BYTES = 8 * 1024
STATUS_STDOUT_MAX_BYTES = 64 * 1024
VOICE_INFO_STDOUT_MAX_BYTES = 1024 * 1024
SESSIONS_STDOUT_MAX_BYTES = 1024 * 1024
MAX_STDOUT_LIMIT_BYTES = 4 * 1024 * 1024

ALLOWED_OPS: frozenset[str] = frozenset({
    "STATUS",
    "VOICE_INFO",
    "AUTH_STATUS",
    "PROBE_MODEL_LIST",
    "PROJECT_META",
    "SCRIPT_STAT",
})

DEFAULT_STDOUT_MAX: dict[str, int] = {
    "STATUS": STATUS_STDOUT_MAX_BYTES,
    "VOICE_INFO": VOICE_INFO_STDOUT_MAX_BYTES,
    "AUTH_STATUS": SESSIONS_STDOUT_MAX_BYTES,
    "PROBE_MODEL_LIST": SESSIONS_STDOUT_MAX_BYTES,
    "PROJECT_META": STATUS_STDOUT_MAX_BYTES,
    "SCRIPT_STAT": STATUS_STDOUT_MAX_BYTES,
}


def _utf8_tail(data: bytes, max_bytes: int) -> str:
    """保留 UTF-8 字节序列的末尾 max_bytes 字节，避开多字节字符中间截断导致的乱码。"""
    if len(data) <= max_bytes:
        return data.decode("utf-8", errors="replace")
    tail = data[-max_bytes:]
    # 跳过开头可能残余的 UTF-8 续字节（10xxxxxx）
    i = 0
    while i < len(tail) and (tail[i] & 0xC0) == 0x80:
        i += 1
    return tail[i:].decode("utf-8", errors="replace")


class _BoundedTextBuffer(io.TextIOBase):
    """按 UTF-8 字节计上限的文本捕获流：超限后置 overflow=True，仅保留末尾 tail_bytes。"""

    def __init__(self, max_bytes: int, tail_bytes: int = SPAWN_TAIL_BYTES) -> None:
        self.max_bytes = max(1, max_bytes)
        self.tail_bytes = max(1, tail_bytes)
        self.overflow = False
        self._total = 0
        self._chunks: list[bytes] = []
        self._tail = bytearray()

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        if not s:
            return 0
        raw = s.encode("utf-8", errors="replace")
        self._total += len(raw)
        if not self.overflow:
            if self._total > self.max_bytes:
                self.overflow = True
                combined = b"".join(self._chunks) + raw
                self._chunks.clear()
                self._tail = bytearray(combined[-self.tail_bytes:])
            else:
                self._chunks.append(raw)
        else:
            if len(raw) >= self.tail_bytes:
                self._tail = bytearray(raw[-self.tail_bytes:])
            else:
                self._tail.extend(raw)
                excess = len(self._tail) - self.tail_bytes
                if excess > 0:
                    del self._tail[:excess]
        return len(s)

    def flush(self) -> None:
        return None

    def getvalue(self) -> str:
        if not self.overflow:
            return b"".join(self._chunks).decode("utf-8", errors="replace")
        return _utf8_tail(bytes(self._tail), self.tail_bytes)


class _FallbackToColdRun(Exception):
    """目标模块被测试夹具替换为非标准替身脚本时，通知 host 透明回退一次性冷启。"""


def _refresh_process_caches() -> None:
    """清掉已导入模块的进程级磁盘/认证/探测缓存，确保常驻 worker 与短命冷启结果一致。"""
    paths_mod = sys.modules.get("pipeline.paths")
    if paths_mod is not None and hasattr(paths_mod, "_CONF"):
        paths_mod._CONF = None
    tts_mod = sys.modules.get("pipeline.tts")
    if tts_mod is not None:
        for fn_name in ("_voice_cfg", "_injections_for"):
            fn = getattr(tts_mod, fn_name, None)
            if fn is not None and hasattr(fn, "cache_clear"):
                fn.cache_clear()
    auth_mod = sys.modules.get("pipeline.agent.auth")
    if auth_mod is not None:
        reset_fn = getattr(auth_mod, "reset_process_caches", None)
        if callable(reset_fn):
            reset_fn()
        elif hasattr(auth_mod, "_invalidate_secrets_cache"):
            auth_mod._invalidate_secrets_cache()


def _require_str_arg(args: dict[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val:
        raise ValueError(f"缺少合法字符串参数: {key}")
    return val


def _load_attr_or_fallback(mod_name: str, attr_name: str) -> Any:
    mod = importlib.import_module(mod_name)
    fn = getattr(mod, attr_name, None)
    if fn is None:
        sys.modules.pop(mod_name, None)
        raise _FallbackToColdRun(f"{mod_name} 缺少 {attr_name}，回退冷启")
    return fn


def _op_status(args: dict[str, Any]) -> int:
    from pipeline import paths

    inspect_episode = _load_attr_or_fallback("pipeline.status", "inspect_episode")

    ep = _require_str_arg(args, "ep")
    p = Path(ep)
    if p.exists():
        target = p
    else:
        candidate = paths.ROOT / "data" / "episodes" / ep
        target = candidate if candidate.exists() else p
    if not target.exists():
        print(f"[ERROR] 目标期目录不存在：{target}", file=sys.stderr)
        return 1
    status = inspect_episode(target)
    print(json.dumps(asdict(status), ensure_ascii=False, indent=2))
    return 0


def _op_voice_info(args: dict[str, Any]) -> int:
    _cmd_voice_info = _load_attr_or_fallback("pipeline.agent.cli", "_cmd_voice_info")
    explain_episode_target = _load_attr_or_fallback("pipeline.agent.cli", "explain_episode_target")

    ep = _require_str_arg(args, "ep")
    ep_dir, why = explain_episode_target(ep)
    if not ep_dir:
        print(f"[ERROR] {why}", file=sys.stderr)
        return 1
    return _cmd_voice_info(ep_dir)


def _op_auth_status(_args: dict[str, Any]) -> int:
    from pipeline.agent.auth import dispatch_auth_cli

    rc = dispatch_auth_cli(["--auth-status"])
    return 0 if rc is None else rc


def _op_probe_model_list(_args: dict[str, Any]) -> int:
    from pipeline.agent.model_switch import probe_models_and_efforts_payload

    sys.stdout.write(json.dumps(probe_models_and_efforts_payload(), ensure_ascii=False))
    return 0


def _op_project_meta(args: dict[str, Any]) -> int:
    from pipeline import project as project_mod

    classify_dir = _load_attr_or_fallback("pipeline.agent.cli", "classify_dir")
    project_meta_payload = _load_attr_or_fallback("pipeline.agent.cli", "project_meta_payload")

    proj = _require_str_arg(args, "proj")
    pdir = project_mod.literal_episode_path(proj)
    if pdir is None or classify_dir(pdir) != "project":
        print(f"[ERROR] 不是企划目录：{proj}", file=sys.stderr)
        return 2
    print(json.dumps(project_meta_payload(pdir), ensure_ascii=False))
    return 0


def _stat_regular(path: Path) -> dict[str, Any] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    if not stat_mod.S_ISREG(st.st_mode):
        return None
    return {"size": int(st.st_size), "mtimeNs": str(st.st_mtime_ns)}


def _op_script_stat(args: dict[str, Any]) -> int:
    ep = _require_str_arg(args, "ep")
    ep_path = Path(ep)
    if not ep_path.is_dir():
        print(f"[ERROR] 目标期目录不存在：{ep_path}", file=sys.stderr)
        return 1
    payload = {
        "script": _stat_regular(ep_path / "02-script.md"),
        "draft": _stat_regular(ep_path / "02-script.draft.md"),
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0


_HANDLERS: dict[str, Callable[[dict[str, Any]], int]] = {
    "STATUS": _op_status,
    "VOICE_INFO": _op_voice_info,
    "AUTH_STATUS": _op_auth_status,
    "PROBE_MODEL_LIST": _op_probe_model_list,
    "PROJECT_META": _op_project_meta,
    "SCRIPT_STAT": _op_script_stat,
}


def _resolve_stdout_max(op: str, raw_limit: Any) -> int:
    default_limit = DEFAULT_STDOUT_MAX.get(op, STATUS_STDOUT_MAX_BYTES)
    if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit > 0:
        return min(raw_limit, MAX_STDOUT_LIMIT_BYTES)
    return default_limit


def handle_request(
    req: Any,
    handlers: dict[str, Callable[[dict[str, Any]], int]] | None = None,
) -> dict[str, Any]:
    """处理单条解码后的请求对象，永不向上抛出业务异常。"""
    if not isinstance(req, dict):
        return {
            "id": "",
            "ok": False,
            "stdout": "",
            "stderr": "请求必须是 JSON 对象",
            "returncode": 2,
            "stdoutOverflow": False,
        }
    raw_id = req.get("id")
    req_id = raw_id if isinstance(raw_id, str) else ""
    op = req.get("op")
    args = req.get("args")
    if not isinstance(op, str) or op not in ALLOWED_OPS:
        return {
            "id": req_id,
            "ok": False,
            "stdout": "",
            "stderr": f"拒绝非白名单只读操作：{op!r}",
            "returncode": 2,
            "stdoutOverflow": False,
        }
    if not isinstance(args, dict):
        return {
            "id": req_id,
            "ok": False,
            "stdout": "",
            "stderr": "请求参数 args 必须是对象",
            "returncode": 2,
            "stdoutOverflow": False,
        }

    table = _HANDLERS if handlers is None else handlers
    handler = table.get(op)
    if handler is None:
        return {
            "id": req_id,
            "ok": False,
            "stdout": "",
            "stderr": f"未注册只读处理器：{op}",
            "returncode": 2,
            "stdoutOverflow": False,
        }

    stdout_max = _resolve_stdout_max(op, req.get("stdoutMax"))
    out_buf = _BoundedTextBuffer(stdout_max, tail_bytes=SPAWN_TAIL_BYTES)
    err_buf = _BoundedTextBuffer(SPAWN_TAIL_BYTES, tail_bytes=SPAWN_TAIL_BYTES)

    _refresh_process_caches()

    rc = 0
    fallback = False
    orig_stdin = sys.stdin
    try:
        sys.stdin = io.StringIO("")
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = int(handler(args))
    except _FallbackToColdRun as exc:
        err_buf.write(f"{exc}\n")
        rc = 1
        fallback = True
    except SystemExit as exc:
        code = exc.code
        if code is None:
            rc = 0
        elif isinstance(code, int):
            rc = code
        else:
            err_buf.write(f"{code}\n")
            rc = 1
    except Exception as exc:
        err_buf.write(f"{exc}\n")
        rc = 1
    finally:
        sys.stdin = orig_stdin

    resp: dict[str, Any] = {
        "id": req_id,
        "ok": rc == 0 and not out_buf.overflow and not fallback,
        "stdout": out_buf.getvalue(),
        "stderr": err_buf.getvalue(),
        "returncode": rc,
        "stdoutOverflow": out_buf.overflow,
    }
    if fallback:
        resp["fallback"] = True
    return resp


def _open_isolated_stdio() -> tuple[TextIO, TextIO]:
    """将 JSONL 协议通道迁移到非继承的独立 OS fd，并把真实 fd 0/1 分别重定向至 /dev/null 与 stderr。

    防两类 OS 层污染：
    1. C 扩展、os.write(1, ...) 或缓存了旧 sys.stdout 的日志直接写 fd 1 打碎协议帧；
    2. 内部子进程（如 /usr/bin/security）继承 fd 0 偷读后续排队的 JSONL 请求。
    """
    proto_in_fd = os.dup(0)
    proto_out_fd = os.dup(1)
    os.set_inheritable(proto_in_fd, False)
    os.set_inheritable(proto_out_fd, False)

    devnull_fd = os.open(os.devnull, os.O_RDWR)
    try:
        os.dup2(devnull_fd, 0)
        try:
            os.dup2(2, 1)
        except OSError:
            os.dup2(devnull_fd, 1)
    finally:
        os.close(devnull_fd)

    proto_in = os.fdopen(proto_in_fd, "r", encoding="utf-8", errors="replace")
    proto_out = os.fdopen(proto_out_fd, "w", encoding="utf-8", buffering=1)
    return proto_in, proto_out


def run_loop(
    in_stream: TextIO | None = None,
    out_stream: TextIO | None = None,
    handlers: dict[str, Callable[[dict[str, Any]], int]] | None = None,
) -> int:
    """逐行读取 stdin JSONL 并向协议输出写出单行 JSON，EOF 干净退出（exit 0）。"""
    reader = sys.stdin if in_stream is None else in_stream
    writer = sys.stdout if out_stream is None else out_stream

    for raw_line in reader:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp: dict[str, Any] = {
                "id": "",
                "ok": False,
                "stdout": "",
                "stderr": f"请求 JSON 解析失败：{exc}",
                "returncode": 2,
                "stdoutOverflow": False,
            }
        else:
            resp = handle_request(req, handlers=handlers)
        writer.write(json.dumps(resp, ensure_ascii=False) + "\n")
        writer.flush()
    return 0


def main(handlers: dict[str, Callable[[dict[str, Any]], int]] | None = None) -> int:
    proto_in, proto_out = _open_isolated_stdio()
    try:
        return run_loop(proto_in, proto_out, handlers=handlers)
    finally:
        try:
            proto_out.flush()
        except OSError:
            pass
        proto_out.close()
        proto_in.close()


if __name__ == "__main__":
    raise SystemExit(main())
