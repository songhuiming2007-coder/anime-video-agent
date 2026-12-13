"""Keep-Alive HTTP/HTTPS 连接池与多协议统一发包入口 `chat_complete`。"""

from __future__ import annotations
import atexit
import base64
import contextlib
import http.client
import io
import json
import select
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from pipeline.agent.tools import (
    LOOKUP_KINDS,
    MAX_BATCH_TOOL_CHARS,
    TOOL_SCHEMAS,
    ToolContext,
    active_script_path,
    assert_egress_boundary,
    build_tool_schemas,
    execute_tool,
    lookup_kind,
    scrub_restricted,
    spill_tool_outcome,
)
from . import settings, wire_openai, wire_anthropic, wire_google, wire_bedrock


# HTTP Keep-Alive 连接池参数（2026-11-24 实测 generativelanguage.googleapis.com 单次冷 TLS 握手
# p50 = 1,519 ms，urllib 无复用每轮多交 ~1,857 ms；池化复用后首包头从 3,477 ms 降至 1,620 ms）。
# 50 s 略低于 Google / Cloudflare / nginx 常见 60 s keep-alive 空闲回收线，提前丢弃快过期连接；
# 每目标最多保留 4 条连接，足够工具循环与后台标题/压缩并发复用且不占过多 fd。
_KEEPALIVE_IDLE_TTL_S = 50.0

_KEEPALIVE_MAX_PER_KEY = 4

_PROTOCOL_ADAPTERS: dict[str, tuple[Any, Any, Any]] = {
    "openai-completions": (wire_openai.completions_request, wire_openai.assemble_stream, wire_openai.completions_json_to_message),
    "mistral-conversations": (wire_openai.completions_request, wire_openai.assemble_stream, wire_openai.completions_json_to_message),
    "anthropic-messages": (wire_anthropic.anthropic_request, wire_anthropic.assemble_anthropic_stream, wire_anthropic.anthropic_json_to_message),
    "openai-codex-responses": (wire_openai.codex_request, wire_openai.assemble_codex_stream, wire_openai.codex_json_to_message),
    "openai-responses": (wire_openai.codex_request, wire_openai.assemble_codex_stream, wire_openai.codex_json_to_message),
    "azure-openai-responses": (wire_openai.codex_request, wire_openai.assemble_codex_stream, wire_openai.codex_json_to_message),
    "google-generative-ai": (wire_google.google_request, wire_google.assemble_google_stream, wire_google.google_json_to_message),
    "google-vertex": (wire_google.google_request, wire_google.assemble_google_stream, wire_google.google_json_to_message),
    "bedrock-converse-stream": (wire_bedrock.bedrock_request, wire_bedrock.bedrock_stream_unsupported, wire_bedrock.bedrock_json_to_message),
}

class _LLMNoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """LLM 请求禁用 3xx 重定向：Python urllib 跟随重定向会原样转发 Authorization / x-api-key 等鉴权头。"""

    def redirect_request(
        self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        raise settings.LLMError(f"LLM 端点拒绝 HTTP {code} 重定向，以防凭据泄露", status_code=code)

class _PooledHTTPResponse:
    """包装 `http.client.HTTPResponse`，提供与 `urllib` 响应相同的读取/迭代/上下文接口并在读完后归还连接。"""

    def __init__(
        self,
        pool: "_KeepAlivePool",
        key: tuple[str, str, int, str],
        conn: http.client.HTTPConnection,
        resp: http.client.HTTPResponse,
    ) -> None:
        self._pool = pool
        self._key = key
        self._conn = conn
        self._resp = resp
        self.headers = resp.headers
        self.status = resp.status
        self._eof = False
        self._closed = False

    def set_stream_timeout(self, timeout_s: float | None) -> None:
        if self._closed or self._conn.sock is None:
            return
        with contextlib.suppress(OSError):
            self._conn.sock.settimeout(timeout_s)

    def read(self, amt: int | None = None) -> bytes:
        data = self._resp.read(amt) if amt is not None else self._resp.read()
        if amt is None or (amt > 0 and not data):
            self._eof = True
        return data

    def __iter__(self) -> Iterator[bytes]:
        while True:
            line = self._resp.readline()
            if not line:
                self._eof = True
                break
            yield line

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        reusable = (
            self._eof
            and self._resp.isclosed()
            and not self._resp.will_close
            and 200 <= self._resp.status < 300
            and self._conn.sock is not None
        )
        if reusable:
            self._pool.release(self._key, self._conn)
        else:
            with contextlib.suppress(Exception):
                self._conn.close()

    def __enter__(self) -> "_PooledHTTPResponse":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Literal[False]:
        if exc_type is not None:
            self._eof = False
        self.close()
        return False

class _KeepAlivePool:
    """线程安全的 stdlib HTTP/HTTPS Keep-Alive 连接池（支持直连与 HTTP CONNECT 代理隧道，禁用 3xx 重定向）。"""

    def __init__(
        self,
        *,
        idle_ttl_s: float = _KEEPALIVE_IDLE_TTL_S,
        max_per_key: int = _KEEPALIVE_MAX_PER_KEY,
    ) -> None:
        self._idle_ttl_s = idle_ttl_s
        self._max_per_key = max_per_key
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str, int, str], list[tuple[http.client.HTTPConnection, float]]] = {}
        self._ssl_ctx: ssl.SSLContext | None = None

    def _ssl_context(self) -> ssl.SSLContext:
        if self._ssl_ctx is None:
            self._ssl_ctx = ssl.create_default_context()
        return self._ssl_ctx

    @staticmethod
    def _is_socket_idle_healthy(sock: Any) -> bool:
        """非阻塞探测闲置 socket：若对端已发 FIN/RST 或残留未读字节，select 立即可读，判定为不可复用。"""
        try:
            readable, _, _ = select.select([sock], [], [], 0.0)
        except (OSError, ValueError):
            return False
        return not readable

    @staticmethod
    def _proxy_auth_header(parsed_proxy: urllib.parse.ParseResult) -> str | None:
        if parsed_proxy.username is None and parsed_proxy.password is None:
            return None
        user = urllib.parse.unquote(parsed_proxy.username or "")
        pwd = urllib.parse.unquote(parsed_proxy.password or "")
        token = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        return f"Basic {token}"

    def _checkout(self, key: tuple[str, str, int, str]) -> http.client.HTTPConnection | None:
        now = time.monotonic()
        stale: list[http.client.HTTPConnection] = []
        chosen: http.client.HTTPConnection | None = None
        with self._lock:
            bucket = self._buckets.get(key)
            while bucket:
                conn, ts = bucket.pop()
                if (
                    now - ts <= self._idle_ttl_s
                    and conn.sock is not None
                    and self._is_socket_idle_healthy(conn.sock)
                ):
                    chosen = conn
                    break
                stale.append(conn)
            if bucket is not None and not bucket:
                self._buckets.pop(key, None)
        for conn in stale:
            with contextlib.suppress(Exception):
                conn.close()
        return chosen

    def release(self, key: tuple[str, str, int, str], conn: http.client.HTTPConnection) -> None:
        now = time.monotonic()
        evicted: http.client.HTTPConnection | None = None
        with self._lock:
            bucket = self._buckets.setdefault(key, [])
            if len(bucket) >= self._max_per_key:
                evicted, _ = bucket.pop(0)
            bucket.append((conn, now))
        if evicted is not None:
            with contextlib.suppress(Exception):
                evicted.close()

    def close_all(self) -> None:
        with self._lock:
            all_conns = [c for bucket in self._buckets.values() for c, _ in bucket]
            self._buckets.clear()
        for conn in all_conns:
            with contextlib.suppress(Exception):
                conn.close()

    def _new_conn(
        self,
        scheme: str,
        host: str,
        port: int,
        proxy_url: str | None,
        timeout: float | None,
    ) -> http.client.HTTPConnection:
        if proxy_url:
            pp = urllib.parse.urlparse(proxy_url)
            p_host = pp.hostname or ""
            p_port = pp.port or (443 if pp.scheme == "https" else 80)
            proxy_auth = self._proxy_auth_header(pp)
            if scheme == "https":
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                    p_host, p_port, timeout=timeout, context=self._ssl_context()
                )
                tunnel_headers = {"Proxy-Authorization": proxy_auth} if proxy_auth else None
                conn.set_tunnel(host, port, headers=tunnel_headers)
                return conn
            return http.client.HTTPConnection(p_host, p_port, timeout=timeout)
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ssl_context())
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def open(self, request: urllib.request.Request, *, timeout: float | None) -> Any:
        url = request.full_url
        parsed = urllib.parse.urlparse(url)
        scheme = (parsed.scheme or "").lower()
        host = parsed.hostname or ""
        if scheme not in ("http", "https") or not host:
            return _LLM_NO_REDIRECT_OPENER.open(request, timeout=timeout)
        port = parsed.port or (443 if scheme == "https" else 80)
        bracket_host = f"[{host}]" if ":" in host else host
        host_port = f"{bracket_host}:{port}" if parsed.port else bracket_host

        proxy_url: str | None = None
        if host not in ("127.0.0.1", "localhost", "::1") and not urllib.request.proxy_bypass(host_port):
            raw_proxy = urllib.request.getproxies().get(scheme)
            if raw_proxy:
                p_scheme = (urllib.parse.urlparse(raw_proxy).scheme or "").lower()
                if p_scheme != "http":
                    # socks / https-proxy 等非 HTTP CONNECT 代理走原生禁重定向 opener 兜底
                    return _LLM_NO_REDIRECT_OPENER.open(request, timeout=timeout)
                proxy_url = raw_proxy

        key = (scheme, host, port, proxy_url or "")
        req_target = url if (proxy_url and scheme == "http") else (
            (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        )
        headers = dict(request.header_items())
        if not any(k.lower() == "connection" for k in headers):
            headers["Connection"] = "keep-alive"
        if proxy_url and scheme == "http" and not any(k.lower() == "proxy-authorization" for k in headers):
            proxy_auth = self._proxy_auth_header(urllib.parse.urlparse(proxy_url))
            if proxy_auth:
                headers["Proxy-Authorization"] = proxy_auth
        body = request.data
        method = request.get_method()

        for attempt in range(2):
            conn = self._checkout(key) if attempt == 0 else None
            reused = conn is not None
            if conn is None:
                conn = self._new_conn(scheme, host, port, proxy_url, timeout)
            else:
                conn.timeout = timeout
                if conn.sock is not None:
                    with contextlib.suppress(OSError):
                        conn.sock.settimeout(timeout)
            try:
                conn.request(method, req_target, body=body, headers=headers)
                resp = conn.getresponse()
            except TimeoutError:
                # 服务端已收单进入长思考或网络超时：绝不在池层静默重发 POST（防双倍超时与重复计费）
                with contextlib.suppress(Exception):
                    conn.close()
                raise
            except (
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                BrokenPipeError,
                ConnectionResetError,
                ssl.SSLEOFError,
            ):
                with contextlib.suppress(Exception):
                    conn.close()
                if reused:
                    continue
                raise
            except BaseException:
                with contextlib.suppress(Exception):
                    conn.close()
                raise

            if 300 <= resp.status < 400:
                with contextlib.suppress(Exception):
                    conn.close()
                raise settings.LLMError(
                    f"LLM 端点拒绝 HTTP {resp.status} 重定向，以防凭据泄露",
                    status_code=resp.status,
                )
            if resp.status >= 400:
                try:
                    err_bytes = resp.read(4096) or b""
                finally:
                    with contextlib.suppress(Exception):
                        conn.close()
                raise urllib.error.HTTPError(
                    url, resp.status, resp.reason, resp.headers, io.BytesIO(err_bytes)
                )
            return _PooledHTTPResponse(self, key, conn, resp)
        return _LLM_NO_REDIRECT_OPENER.open(request, timeout=timeout)

_LLM_NO_REDIRECT_OPENER = urllib.request.build_opener(_LLMNoRedirectHandler())

_LLM_CONN_POOL = _KeepAlivePool()

atexit.register(_LLM_CONN_POOL.close_all)

_ORIG_URLOPEN = urllib.request.urlopen

def _open_llm_request(request: urllib.request.Request, *, timeout: float | None) -> Any:
    if urllib.request.urlopen is _ORIG_URLOPEN:
        return _LLM_CONN_POOL.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)

def chat_complete(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    *,
    config: settings.LLMConfig | None = None,
    root: Path | None = None,
    timeout: float | None = None,
    scope: str = "creative",
    purpose: str | None = None,
    tool_choice: str | None = None,
    egress_trusted: Sequence[str] = (),
) -> dict[str, Any]:
    """发一次统一多协议 LLM 请求，返回 OpenAI 同形 `choices[0].message`。

    配置缺失 → 降级消息（不抛）；网络/HTTP/协议失败 → `LLMError`。
    `tool_choice=None`（默认）时请求体**不含该键**——与加这个参数之前逐字节相同（TL-15）。
    `egress_trusted`：出网断言的可信文本集（仓库规程正文，Spec 16 §5.2），原样交给断言。
    `timeout=None`（默认）用配置的 `request_timeout_s`（D93）；显式传值的调用方（标题、压缩、对抗审查）照旧优先。
    """
    eff_root = root if root is not None else settings.REQUEST_ROOT.get()
    cfg = config if config is not None else settings.load_llm_config(eff_root)
    if cfg is None:
        return settings.local_directive_message(scope, "缺少 config/agent.json 或环境变量密钥")
    cfg = settings.resolve_config_for_purpose(cfg, purpose, root=eff_root)

    wired = settings.wire_messages_impl(messages, purpose)
    endpoint = cfg.endpoint_for(purpose)
    build_req, parse_stream, parse_json = _PROTOCOL_ADAPTERS.get(
        cfg.api_protocol,
        (wire_openai.completions_request, wire_openai.assemble_stream, wire_openai.completions_json_to_message),
    )
    settings.LAST_GOOGLE_INCLUDE_THOUGHTS.set(False)
    settings.LAST_GOOGLE_THOUGHTS_MODEL.set(None)
    root_tok = settings.REQUEST_ROOT.set(root) if root is not None else None
    try:
        payload, headers = build_req(cfg, wired, tools, purpose, tool_choice)
    finally:
        if root_tok is not None:
            settings.REQUEST_ROOT.reset(root_tok)

    assert_egress_boundary(endpoint, payload, trusted_texts=egress_trusted)  # 出网前最后一道断言

    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if cfg.api_protocol == "bedrock-converse-stream" and not cfg.api_key:
        headers = wire_bedrock.sign_aws_v4(endpoint, body_bytes, headers, cfg.extra_config)

    request = urllib.request.Request(
        endpoint,
        data=body_bytes,
        headers=headers,
        method="POST",
    )
    stream_progressed = False
    try:
        effective = timeout if timeout is not None else cfg.request_timeout_s
        on_req_sent = settings.ON_REQUEST_SENT.get()
        if on_req_sent is not None:
            on_req_sent({
                "payload_bytes": len(body_bytes),
                "model": cfg.wire_model_for(purpose),
                "effort": cfg.reasoning_effort,
                "timeout_s": effective,
                "has_thought_stream": bool(settings.LAST_GOOGLE_INCLUDE_THOUGHTS.get())
                or (cfg.api_protocol not in ("google-generative-ai", "google-vertex")),
            })
        with _open_llm_request(request, timeout=effective) as resp:
            resp_headers = getattr(resp, "headers", None)
            ctype = str(resp_headers.get("Content-Type", "") if resp_headers is not None else "").lower()
            if "text/event-stream" in ctype:
                on_resp_hdr = settings.ON_RESPONSE_HEADERS.get()
                if on_resp_hdr is not None:
                    on_resp_hdr({"is_sse": True})
                set_idle = getattr(resp, "set_stream_timeout", None)
                idle_t = (
                    min(effective, settings.STREAM_CHUNK_IDLE_TIMEOUT_S)
                    if effective is not None and effective > settings.STREAM_CHUNK_IDLE_TIMEOUT_S
                    else None
                )
                tightened = False

                def _tighten_on_progress() -> None:
                    nonlocal tightened, stream_progressed
                    stream_progressed = True
                    if not tightened and set_idle is not None and idle_t is not None:
                        set_idle(idle_t)
                        tightened = True

                progress_tok = settings.ON_STREAM_PROGRESS.set(_tighten_on_progress)
                try:
                    message, usage = parse_stream(
                        raw.decode("utf-8", errors="replace") for raw in resp
                    )
                finally:
                    settings.ON_STREAM_PROGRESS.reset(progress_tok)
                settings.LAST_USAGE_impl.set(usage)
                return settings.stamp_sig_provenance(message, cfg, purpose)
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw_bytes = exc.read(4096) or b""
        raw_body = raw_bytes.decode("utf-8", errors="replace")
        detail = raw_body[:1024]
        retryable = exc.code in settings.RETRYABLE_HTTP or exc.code >= 500
        raise settings.LLMError(
            f"LLM HTTP {exc.code}: {detail}",
            retryable=retryable,
            status_code=exc.code,
            raw_detail=raw_body,
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        # HTTPException：流读到一半连接被掐（IncompleteRead 等），与超时同属可重试
        is_timeout = isinstance(exc, TimeoutError) or (
            isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError)
        )
        if is_timeout:
            kind: settings.ErrorKind = "stream_idle_timeout" if stream_progressed else "ttfb_timeout"
            label = "流中途无响应" if stream_progressed else "等待首包超时"
            raise settings.LLMError(
                f"LLM 请求失败（{label}）: {exc}",
                retryable=True,
                error_kind=kind,
            ) from None
        raise settings.LLMError(f"LLM 请求失败: {exc}", retryable=True, error_kind="network") from None
    except json.JSONDecodeError as exc:
        raise settings.LLMError(f"LLM 响应非 JSON: {exc}", error_kind="malformed") from None

    if not isinstance(body, (dict, list)) or (isinstance(body, dict) is False and cfg.api_protocol not in ("google-generative-ai", "google-vertex")):
        raise settings.LLMError(f"{cfg.api_protocol} 响应不是 JSON 对象")
    msg, usage = parse_json(body)
    settings.LAST_USAGE_impl.set(usage if isinstance(usage, dict) else None)
    return settings.stamp_sig_provenance(msg, cfg, purpose)

ORIG_CHAT_COMPLETE = chat_complete
