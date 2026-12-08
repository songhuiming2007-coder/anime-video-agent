"""极简 OpenAI 兼容 LLM 客户端与工具调用循环（Spec §2.5, §5 PR4）。

零新依赖：只用 stdlib `urllib` POST `{base_url}/chat/completions`。代价是自己追
协议变化——接受，因为工具表 11 个、字段用量是协议的最小公约数（Y11）。

两条硬边界：
1. 密钥只从 `config/agent.json` 的 `api_key_env` 指名环境变量读，绝不落盘/打印/回传；
2. 本模块与 `pipeline.agent.web` 是仓库仅有的两条出网路径：发请求前都必须过 `assert_egress_boundary`。

配置或密钥缺失时不抛异常，降级为本地纯指示模式，且降级显式可辨（返回消息带
`degraded` 与原因）——静默换一条假回答是家规禁项。
"""

from __future__ import annotations

import atexit
import base64
import concurrent.futures
import configparser
import contextlib
import contextvars
import datetime
import hashlib
import hmac
import http.client
import io
import json
import math
import os
import re
import secrets
import select
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from pipeline import paths
from pipeline.agent import model_switch, vision
from pipeline.agent.aging import (
    _last_turn_boundary,
    age_current_turn_tool_results,
    age_tool_results,
    age_tool_results_at_indices,
    annotate_assistant_provenance,
    pinned_budget_chars,
)
from pipeline.agent.compact import (
    CHARS_PER_TOKEN,
    COMPACT_KEY,
    FILE_SYNC_KEY,
    MODEL_HANDOFF_KEY,
    STATUS_CARD_KEY,
    CompactConfig,
    CompactConfigError,
    WorkingBudget,
    estimate_tokens,
    load_compact_config,
    message_chars,
    messages_utf8_bytes,
)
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

# D93：单次请求的超时（秒）——只用来判「连接已死」，不是给模型快慢设门槛。300 = Pi（`httpIdleTimeoutMs`）
# 与 Codex CLI（`stream_idle_timeout_ms`）的默认值；实测本机代理 + gemini-3.8-flash-high 在 58–64k 上下文的
# 健康调用最长 56 s 且随上下文增长，原先写死的 60 s 两回合连杀（2026-10-14 supercell 企划会话）。
# 代理在模型思考期间一个字节都不发，所以这一段静默整个算在超时里。配置 `request_timeout_s` 可覆盖，0 = 不设。
# 人随时可点停止，不靠这个数兜底。
DEFAULT_REQUEST_TIMEOUT_S = 300

# 流式首包到达后的块间空闲超时（秒）：首包前仍尊重 request_timeout_s（默认 300 s，兼容长思考静默），
# 一旦开始收包，若连接中途假死超过 60 s 无新字节即主动断开重试，避免在半死连接上白等满 300 s
# （2026-11-24 03-破晓淬火实测单次流假死触发 300 s 死等共卡 316.6 s）。
STREAM_CHUNK_IDLE_TIMEOUT_S = 60.0

# HTTP Keep-Alive 连接池参数（2026-11-24 实测 generativelanguage.googleapis.com 单次冷 TLS 握手
# p50 = 1,519 ms，urllib 无复用每轮多交 ~1,857 ms；池化复用后首包头从 3,477 ms 降至 1,620 ms）。
# 50 s 略低于 Google / Cloudflare / nginx 常见 60 s keep-alive 空闲回收线，提前丢弃快过期连接；
# 每目标最多保留 4 条连接，足够工具循环与后台标题/压缩并发复用且不占过多 fd。
_KEEPALIVE_IDLE_TTL_S = 50.0
_KEEPALIVE_MAX_PER_KEY = 4

# 同一批 tool_calls 中允许并发执行的 I/O 密集型只读免卡工具白名单（均无写盘副作用、无需人审卡）：
# 2026-11-24 实测 6 URL web_fetch 串行 19.43 s → 6 并发 3.59 s（5.41×），大调研回合可省 70%–80% 工具耗时；
# 本地毫秒级读盘工具（read_artifact / read_status / list_episodes，p50 < 5 ms）保持串行，避免线程切换开销
# 并保持既有单步中断落点契约（TL-7）。并发上限 6 兼顾外部站点礼貌限流与线程内存占用。
PARALLEL_READONLY_TOOLS: frozenset[str] = frozenset({
    "web_fetch",
    "web_search",
    "crawl",
    "search_notes",
})
MAX_PARALLEL_READONLY_TOOLS = 6

# D93：可重试错误（超时、连不上、408/409/429/5xx）的自动重试：最多 3 次，等 2 / 4 / 8 s。
# 取 Pi 的默认（`retry.maxRetries` 3、`baseDelayMs` 2000）；Codex 是 5 次。只在工具循环里重试
# （主回合与收尾调用），标题 / 压缩 / 对抗审查保持单次。等待中点停止照常中断。
LLM_MAX_RETRIES = 3
LLM_RETRY_BASE_S = 2.0
_sleep = time.sleep  # 测试替换点

# HTTP 状态里属于「过一会儿再试可能就好」的：与 OpenAI / Anthropic SDK、Pi 的 provider-retry 同一口径。
# 其余 4xx（400 模型名失效、401 密钥错，见 D85）重试只会白等。
_RETRYABLE_HTTP = frozenset({408, 409, 429})

# D56：最近一次 chat_complete 响应里的 `usage`（服务商按自己的分词器算的 token 数）。
# 走 ContextVar 而不是改返回值：chat_complete 有约 60 处测试替身按固定签名拦截，替身不写它，
# 读出来就是 None，调用方回落到字数口径。
_LAST_USAGE: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("ava_llm_last_usage", default=None)
# 流式文本增量回调：与 _LAST_USAGE 同走 ContextVar，避免改 chat_complete 签名而撞碎 ~60 处固定签名测试替身。
_ON_TEXT_DELTA: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar(
    "ava_llm_on_text_delta", default=None
)
# D173：流式思考增量回调（与 _ON_TEXT_DELTA 对称，供非 Google 协议与任何主动返回 thought 块的后端实时推思考）
_ON_THINKING_DELTA: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar(
    "ava_llm_on_thinking_delta", default=None
)
# 流式实质进展回调：各协议流解析器在收到首个实质生成增量（正文/思考/工具调用）时触发，
# 用于把 socket 超时从首包等待（300 s）收紧至块间空闲（60 s），避免 message_start / response.created /
# SSE 心跳注释等控制帧过早触发收紧而误杀长思考请求。
_ON_STREAM_PROGRESS: contextvars.ContextVar[Callable[[], None] | None] = contextvars.ContextVar(
    "ava_llm_on_stream_progress", default=None
)
# 当前请求的仓库根目录上下文（供 _google_thinking_config 读取 custom_root/config/agent/compact.json，
# 同时保持 _PROTOCOL_ADAPTERS 与测试替身固定签名不变）。
_REQUEST_ROOT: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "ava_llm_request_root", default=None
)
# Google 原生协议 includeThoughts 覆写：
# None = 按 compact.json 的 google_include_thoughts 决定（默认 False）；
# True = 探针强制开启；False = 运行期熔断降级关闭。
_GOOGLE_THOUGHTS_OVERRIDE: contextvars.ContextVar[bool | None] = contextvars.ContextVar(
    "ava_llm_google_thoughts_override", default=None
)
# 最近一次 chat_complete 发往 Google 原生协议时实际是否附带了 includeThoughts=True，及对应模型名
_LAST_GOOGLE_INCLUDE_THOUGHTS: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "ava_llm_last_google_include_thoughts", default=False
)
_LAST_GOOGLE_THOUGHTS_MODEL: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "ava_llm_last_google_thoughts_model", default=None
)
# 统一运行态观测钩子：序列化完请求体发包前 / 收到 SSE 响应头时触发（保持 chat_complete 固定签名不变）
_ON_REQUEST_SENT: contextvars.ContextVar[Callable[[dict[str, Any]], None] | None] = contextvars.ContextVar(
    "ava_llm_on_request_sent", default=None
)
_ON_RESPONSE_HEADERS: contextvars.ContextVar[Callable[[dict[str, Any]], None] | None] = contextvars.ContextVar(
    "ava_llm_on_response_headers", default=None
)
# 最近一次 load_llm_config() 因已登录凭据异常（如 OAuth 过期且续期失败）而返回 None 时的具体原因
_LAST_CONFIG_ERROR: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "ava_llm_last_config_error", default=None
)


def last_llm_config_error() -> str | None:
    """最近一次 `load_llm_config()` 因认证凭据异常而返回 None 时的原因；常规缺配置/缺密钥为 None。"""
    return _LAST_CONFIG_ERROR.get()


def _emit_text_delta(text: str) -> None:
    if not text:
        return
    cb = _ON_TEXT_DELTA.get()
    if cb is not None:
        cb(text)


def _emit_thinking_delta(text: str) -> None:
    if not text:
        return
    cb = _ON_THINKING_DELTA.get()
    if cb is not None:
        cb(text)


def _mark_stream_progress() -> None:
    cb = _ON_STREAM_PROGRESS.get()
    if cb is not None:
        cb()

# 裸循环硬上限（D166）：bare=True 没有交互通道也没有判重保护，模型回复满 BARE_LOOP_CAP 条
# **或**工具执行满 BARE_LOOP_CAP 次（先到先停）直接收尾停止——防死循环最后一道。
# 交互会话的检查点弹窗已于 2026-11-11 被人裁决取消（推翻 Spec 9 §2.3 第 6 条）：打断无人值守
# 长任务，防失控已有「人中断 + 本轮判重 + D62 自动压缩」三层兜底。交互路径防失控仍**没有**
# 固定轮数硬上限（2026-09-24 用户裁决，D28）。
BARE_LOOP_CAP = 50

# 收尾指令（Spec 9 §3.5，逐字冻结；reason 用 replace 注入，不用 format——正文里有花括号）。
WRAPUP_INSTRUCTION = (
    "[系统收尾] 本轮因{reason}停止，不再执行任何工具。请只基于上文已获得的信息作答："
    "① 目前能确定的结论；② 还缺什么信息、为什么没拿到；③ 需要人做什么决定或操作。"
    "不要假装已完成未完成的步骤。"
)

# 停止原因 → 收尾指令里的中文短语。
_STOP_REASON_TEXT = {
    "interrupted": "人类中断",
    "error": "出错",
    "checkpoint_stop": "检查点停止",
    "compact_failed": "上下文压缩失败",
}

# 合成工具结果（Spec 9 §2.2.4 表，逐字）。
_SYNTH_HUMAN_VOIDED = "人审请求因人类中断作废，未执行"
_SYNTH_HUMAN_UNEXECUTED = "未执行：人类中断"
_SYNTH_UNKNOWN = "已中断：执行被打断，结果未知"
_SYNTH_CHECKPOINT = "未执行：检查点停止"
_SYNTH_WRAPUP = "未执行：收尾阶段禁止调用工具"

# 模型按用途分层（Spec 7 §2.7）：档位由调用所在的 scope 查表决定，**不看内容**。
PURPOSES = ("reasoning", "light")
SCOPE_PURPOSE: dict[str, str] = {
    "idea": "reasoning",
    "creative": "reasoning",
    "asset": "reasoning",
    "pipeline": "light",
}

# 宿主内部档位标记：只进会话史，进请求体前由 _wire_messages 一律删除。
_TIER_KEY = "_ava_tier"
# D65（§3.4，红队 F1）：收尾指令消息的内部标记——老化的边界扫描跳过它，否则收尾总结会在
# 「刚拿到的大结果」被老化、且 tool_choice=none 禁止重读的双重 degradation 下生成。
_WRAPUP_KEY = "_ava_wrapup"
# D79：回合中途送达的排队消息（照 Pi 的 steering）的内部标记——老化边界扫描跳过它，否则回合中途
# 插一条用户消息会把本回合前半段、模型正在用的工具结果当成旧回合换成占位串
STEER_KEY = "_ava_steer"
# D90：view_image 结果消息上的图片引用（路径 + sha），附图由 vision.attach_images 在请求时投影
_IMAGE_KEY = vision.IMAGE_KEY
# 图片区域批注元数据（只存路径/归一化坐标/评论，不落盘 base64；本回合请求时由 vision.attach_images 投影）
_ANNOTATIONS_KEY = vision.ANNOTATIONS_KEY
# 进请求体前一律删除的宿主内部字段：档位 + D62 压缩标记（摘要 / 一次性重注入卡）+ D65 收尾标记 + D79 排队标记
# + D90 图片引用 + 图片区域批注元数据 + 状态卡身份键 + D172 工作文件同步标记
_INTERNAL_KEYS = frozenset({
    _TIER_KEY, COMPACT_KEY, _WRAPUP_KEY, STEER_KEY, _IMAGE_KEY, _ANNOTATIONS_KEY,
    STATUS_CARD_KEY, FILE_SYNC_KEY, MODEL_HANDOFF_KEY,
})

# 进程级 WARN 锁存（Spec 7 §1.1 🔵-1）：键 = 配置文件路径 + 问题描述。
_WARN_LATCH: set[tuple[str, str]] = set()


def _reset_warn_latch_for_testing() -> None:
    _WARN_LATCH.clear()


def purpose_for_scope(scope: str) -> str:
    """scope → 档位。未知 scope 回落到 reasoning（风险不对称：错配弱档是事故）。"""
    return SCOPE_PURPOSE.get(scope, "reasoning")


ErrorKind = Literal[
    "ttfb_timeout",
    "stream_idle_timeout",
    "timeout",
    "malformed",
    "empty_response",
    "context_overflow",
    "rate_limit",
    "http_5xx",
    "network",
    "auth",
    "other",
]


def _infer_error_kind(
    message: str, status_code: int | None, raw_detail: str | None
) -> ErrorKind:
    if status_code == 429:
        return "rate_limit"
    if status_code in (401, 403):
        return "auth"
    if status_code == 408:
        return "timeout"
    if status_code is not None and status_code >= 500:
        return "http_5xx"
    combined = f"{message}\n{raw_detail}" if raw_detail else message
    if not _RATE_LIMIT_RE.search(combined) and _CONTEXT_OVERFLOW_RE.search(combined):
        return "context_overflow"
    return "other"


class LLMError(RuntimeError):
    """网络/HTTP/协议层失败（领域异常，不是裸 urllib 报错）。

    `retryable`（D93）：超时、连不上、408/409/429/5xx 为真，工具循环据此自动重试；默认假。
    `error_kind`：结构化错误分类，供降级熔断（Google includeThoughts）、大载荷超时减重与前端重试态使用。
    """

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        status_code: int | None = None,
        raw_detail: str | None = None,
        error_kind: ErrorKind | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code
        self.raw_detail = raw_detail
        self.error_kind: ErrorKind = (
            error_kind if error_kind is not None else _infer_error_kind(message, status_code, raw_detail)
        )


def _warn_once(cfg_file: Path, kind: str, message: str) -> None:
    key = (str(cfg_file), kind)
    if key in _WARN_LATCH:
        return
    _WARN_LATCH.add(key)
    print(f"[WARN] {message}", file=sys.stderr)


@dataclass
class LLMConfig:
    base_url: str
    model: str
    api_key: str
    models: dict[str, str] = field(default_factory=dict)
    # D91：请求体 `reasoning_effort`；None = 不发（请求体与加这个字段之前逐字节相同）
    reasoning_effort: str | None = None
    # D93：单次请求超时（秒）；None = 不设（配置写 0）
    request_timeout_s: float | None = DEFAULT_REQUEST_TIMEOUT_S
    # D170：多协议路由与额外请求头/云平台参数
    api_protocol: str = "openai-completions"
    extra_headers: dict[str, str] = field(default_factory=dict)
    extra_config: dict[str, str] = field(default_factory=dict)
    auth_type: str | None = None
    # 已匹配/归属的服务商规范 ID 与凭据来源（env | auth_match | auth_fallback | auth_fallback_unmatched）
    provider: str | None = None
    credential_source: Literal["env", "auth_match", "auth_fallback", "auth_fallback_unmatched"] = "env"

    def wire_model_for(self, purpose: str | None) -> str:
        """发往上游协议层的真实模型 ID：剥离已归属服务商的单层 `<provider>/` 前缀，不误剥二层 vendor 或原生带斜杠模型。"""
        raw = self.model_for(purpose)
        if "/" not in raw:
            return raw
        prefix, rest = raw.split("/", 1)
        wire = rest.strip()
        if not wire:
            return raw
        from pipeline.agent import auth

        spec = auth.PROVIDER_MAP.get(prefix)
        if spec is None:
            return raw
        if raw in spec.default_models:
            return raw
        if spec.wire_models_have_org_prefix and "/" not in wire:
            return raw
        if self.provider:
            return wire if spec.id == self.provider else raw
        base_specs = auth._known_providers_for_base_url(self.base_url)
        if any(sp.id == spec.id for sp in base_specs):
            return wire
        if spec.api_protocol == self.api_protocol and self.api_protocol in auth._EXCLUSIVE_API_PROTOCOLS:
            return wire
        return raw

    def _effective_model(self, purpose: str | None) -> str:
        raw = self.wire_model_for(purpose)
        if self.api_protocol == "azure-openai-responses":
            dep = str(self.extra_config.get("deployment_name") or "").strip()
            if dep:
                return dep
        return raw

    def endpoint_for(self, purpose: str | None = None) -> str:
        base = self.base_url.rstrip("/")
        proto = self.api_protocol
        if proto == "anthropic-messages":
            if base.endswith("/messages"):
                return base
            return f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
        if proto in ("openai-codex-responses", "openai-responses"):
            if base.endswith("/responses"):
                return base
            if proto == "openai-codex-responses":
                parsed_codex = urllib.parse.urlparse(base)
                host = (parsed_codex.hostname or "").lower()
                path_part = parsed_codex.path.rstrip("/")
                if (
                    (host == "chatgpt.com" or host.endswith(".chatgpt.com"))
                    and (path_part == "/backend-api" or path_part.startswith("/backend-api/"))
                    and not path_part.endswith("/codex")
                ):
                    return f"{base}/codex/responses"
            return f"{base}/responses"
        if proto == "azure-openai-responses":
            parsed = urllib.parse.urlparse(base)
            path_part = parsed.path.rstrip("/")
            if not path_part.endswith("/responses"):
                path_part = f"{path_part}/responses"
            qs = urllib.parse.parse_qs(parsed.query)
            if "api-version" not in qs:
                api_ver = str(self.extra_config.get("api_version") or os.environ.get("AZURE_OPENAI_API_VERSION") or "v1").strip() or "v1"
                qs["api-version"] = [api_ver]
            query_str = urllib.parse.urlencode([(k, v) for k, vals in qs.items() for v in vals])
            return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, path_part, "", query_str, ""))
        if proto == "google-generative-ai":
            if ":streamGenerateContent" in base or ":generateContent" in base:
                return base
            model_id = urllib.parse.quote(self.wire_model_for(purpose), safe="")
            return f"{base}/models/{model_id}:streamGenerateContent?alt=sse"
        if proto == "google-vertex":
            if ":streamGenerateContent" in base or ":generateContent" in base:
                return base
            model_id = urllib.parse.quote(self.wire_model_for(purpose), safe="")
            project_id = str(self.extra_config.get("project_id") or os.environ.get("GOOGLE_CLOUD_PROJECT") or "").strip()
            location = str(self.extra_config.get("location") or os.environ.get("GOOGLE_CLOUD_LOCATION") or "us-central1").strip() or "us-central1"
            if project_id and "/projects/" not in base:
                return f"{base}/projects/{urllib.parse.quote(project_id, safe='')}/locations/{urllib.parse.quote(location, safe='')}/publishers/google/models/{model_id}:streamGenerateContent?alt=sse"
            return f"{base}/models/{model_id}:streamGenerateContent?alt=sse"
        if proto == "bedrock-converse-stream":
            if base.endswith("/converse") or base.endswith("/converse-stream"):
                return base
            model_id = urllib.parse.quote(self.wire_model_for(purpose), safe="")
            return f"{base}/model/{model_id}/converse"
        if proto == "mistral-conversations":
            if base.endswith("/chat/completions"):
                return base
            return f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"

    @property
    def endpoint(self) -> str:
        return self.endpoint_for(None)

    def model_for(self, purpose: str | None) -> str:
        """purpose=None 或该档未配置 → 回落到单一 model。"""
        if purpose is None:
            return self.model
        return self.models.get(purpose) or self.model

    @property
    def tiering_active(self) -> bool:
        """只有两档真的配成不同模型时才算分档生效。"""
        return self.model_for("reasoning") != self.model_for("light")


def _parse_models(data: dict[str, Any], cfg_file: Path) -> dict[str, str]:
    """解析 models 段（Spec 7 §2.7 回落表）：非法即**整段作废**，不半信半疑。"""
    raw = data.get("models")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        _warn_once(cfg_file, "models-shape", "models 段不是对象，整段作废，两档都回落到 model")
        return {}
    if set(raw) - set(PURPOSES) or any(not isinstance(v, str) for v in raw.values()):
        _warn_once(
            cfg_file, "models-keys",
            f"models 段含未知键或非字符串值，整段作废，两档都回落到 model（合法键: {list(PURPOSES)}）",
        )
        return {}
    parsed: dict[str, str] = {}
    for purpose in PURPOSES:
        value = str(raw.get(purpose, "")).strip()
        if value:
            parsed[purpose] = value
    return parsed


def _load_agent_cfg(root: Path | None) -> tuple[dict[str, Any], Path, bool, Path] | None:
    """读生效的 agent 配置：`(data, cfg_file, using_local, local_cfg)`；读不到/损坏返回 None。

    local 整文件优先，其次 agent.json。四个值一起返回，是为了让调用方**只读一次**：
    取名字与取密钥必须来自同一份数据（两次读取之间配置被改会拿到互相矛盾的组合）。
    """
    cfg_dir = Path(root or paths.ROOT) / "config"
    local_cfg = cfg_dir / "agent.local.json"
    using_local = local_cfg.exists()
    cfg_file = local_cfg if using_local else (cfg_dir / "agent.json")
    if not cfg_file.exists():
        return None
    try:
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data, cfg_file, using_local, local_cfg


def _env_name_of(data: dict[str, Any]) -> str | None:
    """三个字段缺一即 None——`api_key_env_name` 与 `load_llm_config` 共用这一段。"""
    base_url = str(data.get("base_url") or "").strip()
    model = str(data.get("model") or "").strip()
    env_name = str(data.get("api_key_env") or "").strip()
    if not (base_url and model and env_name):
        return None
    return env_name


def configured_base_url(root: Path | None = None) -> str | None:
    """当前生效配置的 base_url（只读配置，**不**读环境变量）。

    D153：桌面端在会话进程不存在时经 PROBE_BASE_URL 取它去直连代理
    `GET /models`——与 `api_key_env_name` 同一目的（TS 侧不出现第二份
    「local 优先」规则）。字段缺失 / 配置损坏 → None。
    """
    loaded = _load_agent_cfg(root)
    if loaded is None:
        return None
    base_url = str(loaded[0].get("base_url") or "").strip()
    return base_url or None


def configured_model_name(root: Path | None = None) -> str | None:
    """D168：当前生效配置的默认模型名（只读配置，不读环境变量与钥匙串）。"""
    loaded = _load_agent_cfg(root)
    if loaded is None:
        return None
    model = str(loaded[0].get("model") or "").strip()
    return model or None


def api_key_env_name(root: Path | None = None) -> str | None:
    """当前生效配置指名的密钥环境变量名（只读配置，**不**读环境变量）。

    Spec 10 C10-R2：桌面端从钥匙串取值前先问 core「该注入哪个名字」，TS 侧
    因此不需要第二份「local 优先」规则。`base_url` / `model` / `api_key_env`
    缺一即 None，与 `load_llm_config` 同一段选择逻辑。
    """
    loaded = _load_agent_cfg(root)
    if loaded is None:
        return None
    return _env_name_of(loaded[0])


def _has_agent_cfg_file(root: Path | None) -> bool:
    """仓库中是否存在 `config/agent.local.json` 或 `config/agent.json`（含损坏或字段不全情形）。"""
    cfg_dir = Path(root or paths.ROOT) / "config"
    return (cfg_dir / "agent.local.json").exists() or (cfg_dir / "agent.json").exists()


def _load_auth_fallback_cfg(
    root: Path | None,
    *,
    reasoning_effort: str | None = None,
    request_timeout_s: float | None = DEFAULT_REQUEST_TIMEOUT_S,
    unmatched_config: bool = False,
) -> LLMConfig | None:
    """D170：`agent*.json` 未就绪时，回落到 `config/auth.local.json` 的首个已登录服务商。"""
    from pipeline.agent import auth

    try:
        cred = auth.first_authenticated_config(root)
    except auth.AuthError as exc:
        msg = f"读取已登录凭据失败：{exc}"
        _LAST_CONFIG_ERROR.set(msg)
        print(f"[WARN] {msg}（已回落降级模式）", file=sys.stderr)
        return None
    if cred is None:
        return None
    return LLMConfig(
        base_url=str(cred["base_url"]),
        model=str(cred["model"]),
        api_key=str(cred.get("api_key") or ""),
        models={},
        reasoning_effort=reasoning_effort,
        request_timeout_s=request_timeout_s,
        api_protocol=str(cred.get("api_protocol") or "openai-completions"),
        extra_headers=dict(cred.get("extra_headers") or {}),
        extra_config=dict(cred.get("extra_config") or {}),
        auth_type=cred.get("auth_type"),
        provider=str(cred["provider"]) if cred.get("provider") else None,
        credential_source="auth_fallback_unmatched" if unmatched_config else "auth_fallback",
    )


def _warn_models_shadowed(using_local: bool, data: dict[str, Any], cfg_dir: Path, local_cfg: Path) -> None:
    if using_local and "models" not in data:
        # local 是整文件取代：写在 agent.json 的 models 会被静默埋掉，必须响亮
        try:
            peer = json.loads((cfg_dir / "agent.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            peer = None
        if isinstance(peer, dict) and "models" in peer:
            _warn_once(
                local_cfg, "models-shadowed",
                "models 段写在 agent.json，但本机 agent.local.json 整文件取代它，分档未生效",
            )


def load_llm_config(root: Path | None = None) -> LLMConfig | None:
    """读 config/agent.local.json（优先）或 config/agent.json + 指名环境变量；缺省时匹配或回落已登录服务商。

    无配置 / JSON 损坏 / 字段不全 / 密钥空 → 先尝试按配置匹配 `auth.local.json`（保留 model/models/effort/timeout），
    未命中再回落 `auth.local.json` 首个已登录服务商；均不可用 → None。没有 models 段时行为与单模型完全一致。
    """
    _LAST_CONFIG_ERROR.set(None)
    loaded = _load_agent_cfg(root)
    if loaded is None:
        return _load_auth_fallback_cfg(root, unmatched_config=_has_agent_cfg_file(root))
    data, cfg_file, using_local, local_cfg = loaded
    cfg_dir = cfg_file.parent
    effort = _parse_effort(data, cfg_file)
    timeout = _parse_timeout(data, cfg_file)
    base_url = str(data.get("base_url") or "").strip()
    model = str(data.get("model") or "").strip()
    raw_env_name = str(data.get("api_key_env") or "").strip()
    raw_protocol = str(data.get("api_protocol") or "").strip()
    env_name = _env_name_of(data)  # 与 api_key_env_name 同一段规则，但不再重读配置文件
    api_key = os.environ.get(env_name, "").strip() if env_name is not None else ""
    if api_key:
        _warn_models_shadowed(using_local, data, cfg_dir, local_cfg)
        protocol = raw_protocol or "openai-completions"
        return LLMConfig(
            base_url=base_url,
            model=model,
            api_key=api_key,
            models=_parse_models(data, cfg_file),
            reasoning_effort=effort,
            request_timeout_s=timeout,
            api_protocol=protocol,
            credential_source="env",
        )

    if model:
        from pipeline.agent import auth

        try:
            matched = auth.match_stored_provider_credential(
                root,
                api_key_env=raw_env_name,
                model=model,
                base_url=base_url,
                api_protocol=raw_protocol,
            )
        except auth.AuthError as exc:
            pid = getattr(exc, "provider", None)
            hint = f"（请执行 /login {pid} 重新登录）" if pid else ""
            msg = f"认证凭据不可用或续期失败: {exc}{hint}"
            _LAST_CONFIG_ERROR.set(msg)
            print(f"[WARN] {msg}", file=sys.stderr)
            return None
        if matched is not None:
            spec, cred = matched
            _warn_models_shadowed(using_local, data, cfg_dir, local_cfg)
            cred_base = str(cred["base_url"])
            cred_protocol = str(cred.get("api_protocol") or "openai-completions")
            norm_base = auth._norm_base_url(base_url)
            norm_default = auth._norm_base_url(spec.default_base_url)
            norm_cred = auth._norm_base_url(cred_base)
            want_host = auth._norm_host(base_url)
            spec_hosts = {auth._norm_host(spec.default_base_url), auth._norm_host(cred_base)} - {None}
            spec_urls = {norm_default, norm_cred} - {""}
            foreign_host = bool(want_host and want_host not in spec_hosts)
            other_provider_url = auth._url_belongs_to_other_provider(norm_base, spec, spec_urls)
            other_provider_env = bool(raw_env_name and raw_env_name not in spec.env_vars)
            # 非 api_key 凭据（OAuth/ADC/SigV4）或 agent*.json 的 base_url/api_key_env 未登记在该服务商下时，
            # 强制走目标服务商自身端点与协议，绝不向陌生中转或别家服务商泄露凭据
            force_cred_endpoint = (
                cred.get("auth_type") != "api_key"
                or foreign_host
                or other_provider_url
                or other_provider_env
            )
            if force_cred_endpoint or not base_url or (norm_default and norm_base == norm_default):
                eff_base = cred_base
            else:
                eff_base = base_url
            norm_eff = auth._norm_base_url(eff_base)
            if force_cred_endpoint:
                eff_protocol = cred_protocol
            elif raw_protocol:
                eff_protocol = raw_protocol
            elif not base_url or norm_eff in {norm_cred, norm_default}:
                eff_protocol = cred_protocol
            else:
                eff_protocol = "openai-completions"
            return LLMConfig(
                base_url=eff_base,
                model=model,
                api_key=str(cred.get("api_key") or ""),
                models=_parse_models(data, cfg_file),
                reasoning_effort=effort,
                request_timeout_s=timeout,
                api_protocol=eff_protocol,
                extra_headers=dict(cred.get("extra_headers") or {}),
                extra_config=dict(cred.get("extra_config") or {}),
                auth_type=cred.get("auth_type"),
                provider=spec.id,
                credential_source="auth_match",
            )

    return _load_auth_fallback_cfg(
        root, reasoning_effort=effort, request_timeout_s=timeout, unmatched_config=True
    )


def _parse_timeout(data: dict[str, Any], cfg_file: Path) -> float | None:
    """D93：可选的单次请求超时（秒）。缺省 → 默认值；0 → None（不设）；不合法 → 警告一次、回落默认。"""
    raw = data.get("request_timeout_s")
    if raw is None:
        return DEFAULT_REQUEST_TIMEOUT_S
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not raw >= 0 or raw == float("inf"):
        _warn_once(
            cfg_file, "request-timeout",
            f"request_timeout_s={raw!r} 不是非负秒数（0 = 不设超时），已回落默认 {DEFAULT_REQUEST_TIMEOUT_S} s",
        )
        return DEFAULT_REQUEST_TIMEOUT_S
    return None if raw == 0 else raw


def _parse_effort(data: dict[str, Any], cfg_file: Path) -> str | None:
    """D91/D168：配置里可选的默认推理强度。`off` 归一成 `none`；不合法 → 警告一次、当没配。"""
    from pipeline.agent.model_switch import EFFORT_ORDER

    raw = data.get("reasoning_effort")
    if raw is None:
        return None
    value = str(raw).strip().lower()
    if value == "off":
        value = "none"
    if value not in EFFORT_ORDER:
        _warn_once(cfg_file, "effort", f"reasoning_effort={raw!r} 不在 {list(EFFORT_ORDER)} 里，已忽略")
        return None
    return value


def local_directive_message(scope: str, reason: str) -> dict[str, Any]:
    """降级输出：打开文件 + 打印 checklist，不假装有 LLM 在场。清单随 scope 变。"""
    if scope == "creative":
        steps = (
            "  1. 01-topic.md：番 / 类型 / 锚点 / 张力 是否填齐（张力是唯一编辑判断，不许代填）；\n"
            "  2. 02-script.draft.md：写完跑 `python -m pipeline.check_script` 至全绿；\n"
        )
    elif scope == "idea":
        steps = (
            "  1. 人工阅读 `data/library/notes/` 对应的番剧笔记，梳理候选张力与锚点；\n"
            "  2. 想好选题后运行 `ava new <名>` 创建新期并进入对话；\n"
        )
    else:
        steps = (
            f"  1. 本 scope（{scope}）的清单见 docs/WORKFLOW.md 与对应 runbook，逐条人工核对；\n"
            "  2. 机器步骤用 `ava <期> /run <命令>` 推进（先回显、按 y 执行）；\n"
        )
    return {
        "role": "assistant",
        "degraded": True,
        "degrade_reason": reason,
        "content": (
            f"[降级模式·本地纯指示] LLM 不可用（{reason}）。\n"
            f"本回合不生成内容，请人工按 {scope} scope 的清单逐条走：\n"
            f"{steps}"
            "  3. 到达人工停机点（02.5 / 03.5 / 05 / 09）必须停下等人拍板。"
        ),
    }


def _standard_message(message: dict[str, Any]) -> dict[str, Any]:
    """跨档重放前的白名单字段复制（Spec 7 §2.7 决策 7b）。"""
    clean: dict[str, Any] = {"role": message.get("role"), "content": message.get("content")}
    calls = message.get("tool_calls")
    if calls:
        clean["tool_calls"] = [
            {
                "id": call.get("id"),
                "type": call.get("type"),
                "function": {
                    "name": (call.get("function") or {}).get("name"),
                    "arguments": (call.get("function") or {}).get("arguments"),
                },
            }
            for call in calls
        ]
    return clean


def _wire_messages(messages: list[dict[str, Any]], purpose: str | None) -> list[dict[str, Any]]:
    """请求体用的消息序列（Spec 7 §2.7 决策 7b）。

    没有任何消息带宿主内部标记（档位 / D62 压缩标记 / 状态卡键）→ **原样返回同一个列表对象**。
    压缩标记只删不改：摘要与重注入卡对模型就是普通 user 消息，模型看不见标记、也仿写不出（D62 §4.4）。
    历史状态卡不再在请求时从前缀中段删除（2026-11-24 实测 ~65k token 下删掉早先状态卡会让 Google
    Implicit KV Cache 命中率从 96.8% 直接归零为 0.0%；重复未变的状态卡改为在 session._assemble 侧
    直接不重复追加，旧卡留待压缩时由 kept_tail 统一清理）。
    """
    if not any(isinstance(m, dict) and not _INTERNAL_KEYS.isdisjoint(m) for m in messages):
        return messages
    wired: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            wired.append(message)
            continue
        tier = message.get(_TIER_KEY)
        clean = {k: v for k, v in message.items() if k not in _INTERNAL_KEYS}
        if tier is not None and tier != purpose:
            clean = _standard_message(clean)
        wired.append(clean)
    return wired


_PROTECTED_AUTH_HEADERS = frozenset({"authorization", "x-api-key", "x-goog-api-key", "api-key", "content-type"})


def _merge_extra_headers(headers: dict[str, str], extra_headers: dict[str, str] | None) -> dict[str, str]:
    """合并附加请求头，但禁止覆写或注入鉴权 / Content-Type 头（D170 安全底线）。"""
    if not extra_headers:
        return headers
    for k, v in extra_headers.items():
        if k.lower() in _PROTECTED_AUTH_HEADERS:
            continue
        headers[k] = v
    return headers


def _stream_error(err: Any) -> LLMError:
    """流里的 `data: {"error": …}`：按其中的状态码分类，与 HTTPError 同一套可重试口径（D93）。"""
    info = err if isinstance(err, dict) else {"message": err}
    code = info.get("code", info.get("status"))
    try:
        num = int(code)
    except (TypeError, ValueError):
        num = None
    retryable = num is not None and (num in _RETRYABLE_HTTP or num >= 500)
    raw_msg = str(info.get("message", info))[:200]
    return LLMError(
        f"LLM 流式响应报错 {code}: {raw_msg}",
        retryable=retryable,
        status_code=num,
        raw_detail=raw_msg,
    )


def _assemble_stream(lines: Iterator[str]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """D94：SSE 增量块拼回与非流式同形的 `choices[0].message`，并取末块的 `usage`。

    - `content` / `reasoning_content` 字符串累加；累加结果为空（全程 null 或只有空串）→ `None`；
      `reasoning_content` 从没出现过就不带这个键。
    - `tool_calls` 按 `index` 归并：`id` / `type` / `function.name` 取首次非空，`function.arguments` 累加；
      `index` 只用来归并、不留在结果里。键出现过但全程为 null → `None`。
    - 以上空值与键形状照 2026-10-15 探针同题非流式回复与旧会话日志（都是 `null`、调用里没有 `index`），
      夹具 tests/fixtures/llm_stream_probe/。
    - 其余 delta 字段取最后一次非 null。
    - 既没有 `[DONE]` 也没有 `finish_reason` → 断流，可重试（不拿半截回复当结果）。
    """
    text: dict[str, list[str]] = {}
    calls: dict[int, dict[str, Any]] = {}
    extra: dict[str, Any] = {}
    role: str | None = None
    usage: dict[str, Any] | None = None
    ended = False
    saw_calls = False
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(":") or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            ended = True
            continue
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError as exc:
            raise LLMError(f"LLM 流式响应行非 JSON: {exc}") from None
        if not isinstance(chunk, dict):
            raise LLMError("LLM 流式响应行不是对象")
        if chunk.get("error") is not None:
            raise _stream_error(chunk["error"])
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        choices = chunk.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            continue
        if choices[0].get("finish_reason") is not None:
            ended = True
        delta = choices[0].get("delta") or {}
        for key, val in delta.items():
            if key == "role":
                role = role or val
            elif key in ("content", "reasoning_content"):
                parts = text.setdefault(key, [])
                if isinstance(val, str):
                    parts.append(val)
                    if val:
                        _mark_stream_progress()
                        if key == "content":
                            _emit_text_delta(val)
                        else:
                            _emit_thinking_delta(val)
            elif key == "tool_calls":
                saw_calls = True
                if val:
                    _mark_stream_progress()
                for part in val or []:
                    idx = part.get("index", len(calls))
                    slot = calls.setdefault(idx, {"index": idx, "function": {"name": None, "arguments": ""}})
                    for k in ("id", "type"):
                        if part.get(k) and not slot.get(k):
                            slot[k] = part[k]
                    fn = part.get("function") or {}
                    if fn.get("name") and not slot["function"]["name"]:
                        slot["function"]["name"] = fn["name"]
                    if isinstance(fn.get("arguments"), str):
                        slot["function"]["arguments"] += fn["arguments"]
            elif val is not None:
                extra[key] = val
    if not ended:
        raise LLMError("LLM 流式响应中途断开（没有 [DONE] 也没有 finish_reason）", retryable=True)
    message: dict[str, Any] = {"role": role or "assistant", "content": "".join(text.get("content", [])) or None}
    if "reasoning_content" in text:
        message["reasoning_content"] = "".join(text["reasoning_content"]) or None
    if calls:
        message["tool_calls"] = [{k: v for k, v in calls[i].items() if k != "index"} for i in sorted(calls)]
    elif saw_calls:
        message["tool_calls"] = None
    for key, val in extra.items():
        message.setdefault(key, val)
    return message, usage


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") in ("text", "input_text", "output_text"):
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    return "" if content is None else str(content)


def _anthropic_content_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return [{"type": "text", "text": _content_text(content)}]
    blocks: list[dict[str, Any]] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "image_url":
            url = str(((item.get("image_url") or {}).get("url")) or "")
            if url.startswith("data:") and ";base64," in url:
                header, b64 = url.split(";base64,", 1)
                media_type = header[5:] or "image/png"
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64}})
                continue
        if isinstance(item, dict) and item.get("type") in ("text", "input_text", "output_text"):
            blocks.append({"type": "text", "text": str(item.get("text") or "")})
        elif isinstance(item, str):
            blocks.append({"type": "text", "text": item})
    return blocks or [{"type": "text", "text": ""}]


def _append_anthropic_msg(out: list[dict[str, Any]], role: str, blocks: list[dict[str, Any]]) -> None:
    if out and out[-1]["role"] == role:
        prev = out[-1]["content"]
        if isinstance(prev, str):
            out[-1]["content"] = [{"type": "text", "text": prev}, *blocks]
        else:
            prev.extend(blocks)
        return
    out.append({"role": role, "content": blocks})


_ANTHROPIC_MAX_OUTPUT_TOKENS = 64000


def _anthropic_request(
    cfg: LLMConfig,
    wired: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    purpose: str | None,
    tool_choice: str | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    from pipeline.agent import model_switch

    model_name = cfg.wire_model_for(purpose)
    system_parts: list[str] = []
    anth_msgs: list[dict[str, Any]] = []
    for msg in wired:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        if role == "system":
            t = _content_text(msg.get("content"))
            if t:
                system_parts.append(t)
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            # Anthropic Messages 开启 thinking 且带工具循环时，历史 assistant 须把带签名的 thinking 块放前面原样回传
            raw_tblocks = msg.get("thinking_blocks")
            if isinstance(raw_tblocks, list) and raw_tblocks:
                for tb in raw_tblocks:
                    if not isinstance(tb, dict):
                        continue
                    tb_type = tb.get("type")
                    if tb_type == "thinking" and tb.get("signature"):
                        if _is_foreign_thinking_sig(tb, "anthropic-messages"):
                            continue
                        blocks.append({
                            "type": "thinking",
                            "thinking": str(tb.get("thinking") or ""),
                            "signature": str(tb["signature"]),
                        })
                    elif tb_type == "redacted_thinking" and tb.get("data"):
                        blocks.append({"type": "redacted_thinking", "data": str(tb["data"])})
            elif msg.get("reasoning_content") and msg.get("reasoning_signature"):
                blocks.append({
                    "type": "thinking",
                    "thinking": str(msg["reasoning_content"]),
                    "signature": str(msg["reasoning_signature"]),
                })
            txt = _content_text(msg.get("content"))
            if txt:
                blocks.append({"type": "text", "text": txt})
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                blocks.append({
                    "type": "tool_use",
                    "id": str(call.get("id") or ""),
                    "name": str(fn.get("name") or ""),
                    "input": _parse_tool_args(fn.get("arguments")),
                })
            _append_anthropic_msg(anth_msgs, "assistant", blocks or [{"type": "text", "text": ""}])
        elif role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": str(msg.get("tool_call_id") or ""),
                "content": _content_text(msg.get("content")),
            }
            _append_anthropic_msg(anth_msgs, "user", [block])
        else:
            _append_anthropic_msg(anth_msgs, "user", _anthropic_content_blocks(msg.get("content")))

    payload: dict[str, Any] = {
        "model": model_name,
        "max_tokens": 16384,
        "messages": anth_msgs,
        "stream": True,
    }
    if system_parts:
        payload["system"] = "\n\n".join(system_parts)
    if tools:
        anth_tools = []
        for t in tools:
            if t.get("type") == "function" and isinstance(t.get("function"), dict):
                fn = t["function"]
                anth_tools.append({
                    "name": fn.get("name"),
                    "description": fn.get("description") or "",
                    "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
                })
        if anth_tools:
            payload["tools"] = anth_tools
    if tool_choice is not None:
        if tool_choice == "auto":
            payload["tool_choice"] = {"type": "auto"}
        elif tool_choice == "required":
            payload["tool_choice"] = {"type": "any"}
        elif tool_choice == "none":
            payload["tool_choice"] = {"type": "none"}
        elif isinstance(tool_choice, str):
            payload["tool_choice"] = {"type": "tool", "name": tool_choice}
    if cfg.reasoning_effort is not None:
        model_switch.apply_effort_to_extra_body(
            payload, model_name, cfg.reasoning_effort, protocol="anthropic-messages",
        )
        thinking = payload.get("thinking")
        if isinstance(thinking, dict) and thinking.get("type") == "enabled":
            thinking = dict(thinking)
            budget = int(thinking.get("budget_tokens") or 0)
            if budget > 0:
                budget = min(budget, _ANTHROPIC_MAX_OUTPUT_TOKENS - 4096)
                thinking["budget_tokens"] = budget
                payload["max_tokens"] = min(
                    _ANTHROPIC_MAX_OUTPUT_TOKENS,
                    max(int(payload["max_tokens"]), budget + 4096),
                )
            payload["thinking"] = thinking

    is_oauth = cfg.auth_type == "oauth" or cfg.api_key.startswith("sk-ant-oat")
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
    }
    if is_oauth:
        headers["Authorization"] = f"Bearer {cfg.api_key}"
        headers["anthropic-beta"] = "claude-code-20250219,oauth-2025-04-20,interleaved-thinking-2025-05-14"
    else:
        headers["x-api-key"] = cfg.api_key
        headers["anthropic-beta"] = "interleaved-thinking-2025-05-14"
    _merge_extra_headers(headers, cfg.extra_headers)
    return payload, headers


def _normalize_anthropic_usage(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    cached = int(raw.get("cache_read_input_tokens") or 0)
    inp = int(raw.get("input_tokens") or 0) + cached + int(raw.get("cache_creation_input_tokens") or 0)
    out = int(raw.get("output_tokens") or 0)
    res: dict[str, Any] = {"prompt_tokens": inp, "completion_tokens": out, "total_tokens": inp + out}
    if cached > 0:
        res["cached_tokens"] = cached
    return res


def _anthropic_json_to_message(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    texts: list[str] = []
    thinkings: list[str] = []
    thinking_blocks: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    for block in body.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            texts.append(str(block.get("text") or ""))
        elif btype == "thinking":
            t_str = str(block.get("thinking") or "")
            thinkings.append(t_str)
            tb: dict[str, Any] = {"type": "thinking", "thinking": t_str}
            if block.get("signature"):
                tb["signature"] = str(block["signature"])
            thinking_blocks.append(tb)
        elif btype == "redacted_thinking" and block.get("data"):
            thinking_blocks.append({"type": "redacted_thinking", "data": str(block["data"])})
        elif btype == "tool_use":
            calls.append({
                "id": str(block.get("id") or ""),
                "type": "function",
                "function": {
                    "name": str(block.get("name") or ""),
                    "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                },
            })
    msg: dict[str, Any] = {"role": "assistant", "content": "".join(texts) or None}
    if thinkings:
        msg["reasoning_content"] = "".join(thinkings) or None
    if thinking_blocks:
        msg["thinking_blocks"] = thinking_blocks
    if calls:
        msg["tool_calls"] = calls
    return msg, _normalize_anthropic_usage(body.get("usage"))


def _assemble_anthropic_stream(lines: Iterator[str]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    blocks: dict[int, dict[str, Any]] = {}
    usage_raw: dict[str, Any] = {}
    ended = False
    for raw in lines:
        line = raw.strip()
        if not line or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            ev = json.loads(data)
        except json.JSONDecodeError as exc:
            raise LLMError(f"Anthropic 流式响应行非 JSON: {exc}") from None
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type")
        if etype == "error":
            raise _stream_error(ev.get("error") or ev)
        if etype == "message_start":
            u = (ev.get("message") or {}).get("usage")
            if isinstance(u, dict):
                usage_raw.update(u)
        elif etype == "content_block_start":
            idx = int(ev.get("index") or 0)
            blk = ev.get("content_block") or {}
            btype = blk.get("type")
            slot: dict[str, Any] = {
                "type": btype,
                "text": [str(blk.get("text") or "")] if btype == "text" and blk.get("text") else [],
                "thinking": [str(blk.get("thinking") or "")] if btype == "thinking" and blk.get("thinking") else [],
                "signature": [str(blk.get("signature") or "")] if btype == "thinking" and blk.get("signature") else [],
                "data": str(blk.get("data") or "") if btype == "redacted_thinking" else "",
                "id": blk.get("id"),
                "name": blk.get("name"),
                "input_parts": [],
                "init_input": blk.get("input") if isinstance(blk.get("input"), dict) and blk.get("input") else None,
            }
            if btype == "text" and blk.get("text"):
                _mark_stream_progress()
                _emit_text_delta(str(blk["text"]))
            elif btype == "thinking" and blk.get("thinking"):
                _mark_stream_progress()
                _emit_thinking_delta(str(blk["thinking"]))
            elif btype == "tool_use":
                _mark_stream_progress()
            blocks[idx] = slot
        elif etype == "content_block_delta":
            idx = int(ev.get("index") or 0)
            slot = blocks.setdefault(idx, {"type": "text", "text": [], "thinking": [], "signature": [], "input_parts": []})
            delta = ev.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                t_chunk = str(delta.get("text") or "")
                slot["text"].append(t_chunk)
                if t_chunk:
                    _mark_stream_progress()
                    _emit_text_delta(t_chunk)
            elif dtype == "thinking_delta":
                t_chunk = str(delta.get("thinking") or "")
                slot["thinking"].append(t_chunk)
                if t_chunk:
                    _mark_stream_progress()
                    _emit_thinking_delta(t_chunk)
            elif dtype == "signature_delta":
                slot.setdefault("signature", []).append(str(delta.get("signature") or ""))
            elif dtype == "input_json_delta":
                p_json = str(delta.get("partial_json") or "")
                slot["input_parts"].append(p_json)
                if p_json:
                    _mark_stream_progress()
        elif etype == "message_delta":
            u = ev.get("usage")
            if isinstance(u, dict):
                usage_raw.update(u)
        elif etype == "message_stop":
            ended = True
    if not ended:
        raise LLMError("Anthropic 流式响应中途断开（缺少 message_stop）", retryable=True)
    texts: list[str] = []
    thinkings: list[str] = []
    thinking_blocks: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    for idx in sorted(blocks):
        blk = blocks[idx]
        btype = blk.get("type")
        if btype == "text":
            texts.extend(blk["text"])
        elif btype == "thinking":
            t_str = "".join(blk["thinking"])
            sig_str = "".join(blk.get("signature") or [])
            thinkings.append(t_str)
            tb: dict[str, Any] = {"type": "thinking", "thinking": t_str}
            if sig_str:
                tb["signature"] = sig_str
            thinking_blocks.append(tb)
        elif btype == "redacted_thinking" and blk.get("data"):
            thinking_blocks.append({"type": "redacted_thinking", "data": str(blk["data"])})
        elif btype == "tool_use":
            raw_json = "".join(blk["input_parts"])
            if not raw_json and blk.get("init_input") is not None:
                raw_json = json.dumps(blk["init_input"], ensure_ascii=False)
            calls.append({
                "id": str(blk.get("id") or ""),
                "type": "function",
                "function": {"name": str(blk.get("name") or ""), "arguments": raw_json or "{}"},
            })
    msg: dict[str, Any] = {"role": "assistant", "content": "".join(texts) or None}
    if thinkings:
        msg["reasoning_content"] = "".join(thinkings) or None
    if thinking_blocks:
        msg["thinking_blocks"] = thinking_blocks
    if calls:
        msg["tool_calls"] = calls
    return msg, _normalize_anthropic_usage(usage_raw) if usage_raw else None


def _codex_request(
    cfg: LLMConfig,
    wired: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    purpose: str | None,
    tool_choice: str | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    from pipeline.agent import model_switch

    model_name = cfg._effective_model(purpose)
    instr_parts: list[str] = []
    items: list[dict[str, Any]] = []
    for msg in wired:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        if role == "system":
            t = _content_text(msg.get("content"))
            if t:
                instr_parts.append(t)
        elif role == "assistant":
            for tb in msg.get("thinking_blocks") or []:
                if isinstance(tb, dict) and tb.get("type") == "codex_reasoning" and isinstance(tb.get("item"), dict):
                    raw_item = tb["item"]
                    replayed = {
                        k: raw_item[k]
                        for k in ("type", "id", "summary", "encrypted_content")
                        if k in raw_item and raw_item[k] is not None
                    }
                    replayed["type"] = "reasoning"
                    items.append(replayed)
            txt = _content_text(msg.get("content"))
            if txt:
                items.append({
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": txt}],
                })
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                args = fn.get("arguments")
                items.append({
                    "type": "function_call",
                    "call_id": str(call.get("id") or ""),
                    "name": str(fn.get("name") or ""),
                    "arguments": args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False),
                })
        elif role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": str(msg.get("tool_call_id") or ""),
                "output": _content_text(msg.get("content")),
            })
        else:
            raw_c = msg.get("content")
            content_parts: list[dict[str, Any]] = []
            if isinstance(raw_c, list):
                for part in raw_c:
                    if isinstance(part, dict) and part.get("type") == "image_url":
                        url = str(((part.get("image_url") or {}).get("url")) or "")
                        if url:
                            content_parts.append({"type": "input_image", "image_url": url})
                    elif isinstance(part, dict):
                        content_parts.append({"type": "input_text", "text": str(part.get("text") or "")})
            else:
                content_parts.append({"type": "input_text", "text": _content_text(raw_c)})
            items.append({"type": "message", "role": "user", "content": content_parts})

    payload: dict[str, Any] = {
        "model": model_name,
        "instructions": "\n\n".join(instr_parts) if instr_parts else "You are AVA.",
        "input": items,
        "store": False,
        "stream": True,
    }
    if cfg.api_protocol != "azure-openai-responses":
        payload["include"] = ["reasoning.encrypted_content"]
    if tools:
        codex_tools = []
        for t in tools:
            if t.get("type") == "function" and isinstance(t.get("function"), dict):
                fn = t["function"]
                codex_tools.append({
                    "type": "function",
                    "name": fn.get("name"),
                    "description": fn.get("description") or "",
                    "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
                })
        if codex_tools:
            payload["tools"] = codex_tools
    if tool_choice is not None:
        payload["tool_choice"] = tool_choice
    if cfg.reasoning_effort is not None:
        model_switch.apply_effort_to_extra_body(
            payload, model_name, cfg.reasoning_effort, protocol="openai-codex-responses",
        )
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if cfg.api_key:
        if cfg.api_protocol == "azure-openai-responses":
            headers["api-key"] = cfg.api_key
        else:
            headers["Authorization"] = f"Bearer {cfg.api_key}"
    _merge_extra_headers(headers, cfg.extra_headers)
    return payload, headers


def _codex_reasoning_tb(item: dict[str, Any]) -> dict[str, Any] | None:
    snap = {
        k: item[k]
        for k in ("type", "id", "summary", "encrypted_content")
        if k in item and item[k] is not None
    }
    if not snap.get("encrypted_content") and not snap.get("summary") and not snap.get("id"):
        return None
    snap["type"] = "reasoning"
    return {"type": "codex_reasoning", "item": snap}


def _normalize_codex_usage(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    inp = int(raw.get("input_tokens") or raw.get("prompt_tokens") or 0)
    out = int(raw.get("output_tokens") or raw.get("completion_tokens") or 0)
    tot = int(raw.get("total_tokens") or (inp + out))
    res: dict[str, Any] = {"prompt_tokens": inp, "completion_tokens": out, "total_tokens": tot}
    in_det = raw.get("input_tokens_details") or raw.get("prompt_tokens_details")
    if isinstance(in_det, dict) and isinstance(in_det.get("cached_tokens"), int):
        res["cached_tokens"] = int(in_det["cached_tokens"])
    out_det = raw.get("output_tokens_details") or raw.get("completion_tokens_details")
    if isinstance(out_det, dict) and isinstance(out_det.get("reasoning_tokens"), int):
        res["thoughts_tokens"] = int(out_det["reasoning_tokens"])
    return res


def _codex_json_to_message(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    texts: list[str] = []
    thinkings: list[str] = []
    thinking_blocks: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    for item in body.get("output") or []:
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "message":
            for c in item.get("content") or []:
                if isinstance(c, dict) and c.get("type") in ("output_text", "text"):
                    texts.append(str(c.get("text") or ""))
        elif itype == "reasoning":
            for s in item.get("summary") or []:
                if isinstance(s, dict) and s.get("text"):
                    thinkings.append(str(s["text"]))
            tb = _codex_reasoning_tb(item)
            if tb is not None:
                thinking_blocks.append(tb)
        elif itype == "function_call":
            calls.append({
                "id": str(item.get("call_id") or item.get("id") or ""),
                "type": "function",
                "function": {"name": str(item.get("name") or ""), "arguments": str(item.get("arguments") or "{}")},
            })
    msg: dict[str, Any] = {"role": "assistant", "content": "".join(texts) or None}
    if thinkings:
        msg["reasoning_content"] = "".join(thinkings) or None
    if thinking_blocks:
        msg["thinking_blocks"] = thinking_blocks
    if calls:
        msg["tool_calls"] = calls
    return msg, _normalize_codex_usage(body.get("usage"))


def _assemble_codex_stream(lines: Iterator[str]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    texts: list[str] = []
    thinkings: list[str] = []
    thinking_blocks: list[dict[str, Any]] = []
    seen_reasoning_ids: set[str] = set()
    calls: dict[str, dict[str, Any]] = {}
    call_order: list[str] = []
    usage: dict[str, Any] | None = None
    ended = False
    for raw in lines:
        line = raw.strip()
        if not line or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            ev = json.loads(data)
        except json.JSONDecodeError as exc:
            raise LLMError(f"Codex 流式响应行非 JSON: {exc}") from None
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type")
        if etype in ("error", "response.failed"):
            err = ev.get("error") or (ev.get("response") or {}).get("error") or ev
            raise _stream_error(err)
        if etype == "response.output_text.delta":
            t_chunk = str(ev.get("delta") or "")
            texts.append(t_chunk)
            if t_chunk:
                _mark_stream_progress()
                _emit_text_delta(t_chunk)
        elif etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            r_chunk = str(ev.get("delta") or "")
            thinkings.append(r_chunk)
            if r_chunk:
                _mark_stream_progress()
                _emit_thinking_delta(r_chunk)
        elif etype == "response.output_item.added":
            item = ev.get("item") or {}
            if item.get("type") == "function_call":
                _mark_stream_progress()
                key = str(item.get("id") or item.get("call_id") or len(call_order))
                if key not in calls:
                    call_order.append(key)
                    calls[key] = {
                        "id": str(item.get("call_id") or item.get("id") or key),
                        "name": str(item.get("name") or ""),
                        "parts": [str(item.get("arguments"))] if item.get("arguments") else [],
                        "done": None,
                    }
        elif etype == "response.output_item.done":
            item = ev.get("item") or {}
            itype = item.get("type")
            if itype == "function_call":
                key = str(item.get("id") or item.get("call_id") or len(call_order))
                if key not in calls:
                    call_order.append(key)
                    calls[key] = {
                        "id": str(item.get("call_id") or item.get("id") or key),
                        "name": str(item.get("name") or ""),
                        "parts": [],
                        "done": str(item["arguments"]) if item.get("arguments") is not None else None,
                    }
                else:
                    if item.get("call_id"):
                        calls[key]["id"] = str(item["call_id"])
                    if item.get("name") and not calls[key]["name"]:
                        calls[key]["name"] = str(item["name"])
                    if calls[key]["done"] is None and item.get("arguments") is not None:
                        done_args = str(item["arguments"])
                        if not calls[key]["parts"] or len(done_args) >= sum(len(p) for p in calls[key]["parts"]):
                            calls[key]["done"] = done_args
            elif itype == "reasoning":
                tb = _codex_reasoning_tb(item)
                if tb is not None:
                    rid = str(item.get("id") or "")
                    if rid:
                        seen_reasoning_ids.add(rid)
                    thinking_blocks.append(tb)
                if not thinkings:
                    for s in item.get("summary") or []:
                        if isinstance(s, dict) and s.get("text"):
                            thinkings.append(str(s["text"]))
        elif etype == "response.function_call_arguments.delta":
            key = str(ev.get("item_id") or (call_order[-1] if call_order else ""))
            if key and key in calls:
                delta_str = str(ev.get("delta") or "")
                calls[key]["parts"].append(delta_str)
                if delta_str:
                    _mark_stream_progress()
        elif etype == "response.function_call_arguments.done":
            key = str(ev.get("item_id") or (call_order[-1] if call_order else ""))
            if key and key in calls:
                calls[key]["done"] = str(ev.get("arguments") or "")
        elif etype in ("response.completed", "response.incomplete"):
            ended = True
            resp_obj = ev.get("response") or {}
            usage = _normalize_codex_usage(resp_obj.get("usage"))
            out_items = resp_obj.get("output")
            if not texts and not calls and not thinking_blocks and isinstance(out_items, list):
                return _codex_json_to_message(resp_obj)[0], usage
            if isinstance(out_items, list):
                for item in out_items:
                    if not isinstance(item, dict) or item.get("type") != "reasoning":
                        continue
                    rid = str(item.get("id") or "")
                    if rid and rid in seen_reasoning_ids:
                        continue
                    tb = _codex_reasoning_tb(item)
                    if tb is not None:
                        if rid:
                            seen_reasoning_ids.add(rid)
                        thinking_blocks.append(tb)
    if not ended:
        raise LLMError("Codex 流式响应中途断开（缺少 response.completed）", retryable=True)
    msg: dict[str, Any] = {"role": "assistant", "content": "".join(texts) or None}
    if thinkings:
        msg["reasoning_content"] = "".join(thinkings) or None
    if thinking_blocks:
        msg["thinking_blocks"] = thinking_blocks
    if call_order:
        msg["tool_calls"] = [
            {
                "id": calls[k]["id"],
                "type": "function",
                "function": {
                    "name": calls[k]["name"],
                    "arguments": calls[k]["done"] if calls[k]["done"] is not None else ("".join(calls[k]["parts"]) or "{}"),
                },
            }
            for k in call_order
        ]
    return msg, usage


_GOOGLE_TOKEN_CACHE: dict[tuple[str, int], tuple[str, float]] = {}
_GOOGLE_TOKEN_LOCK = threading.Lock()


def _mistral_tool_call_id(raw_id: str, cache: dict[str, str]) -> str:
    if raw_id in cache:
        return cache[raw_id]
    used = set(cache.values())
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    attempt = 0
    while True:
        seed = raw_id if attempt == 0 else f"{raw_id}#{attempt}"
        digest = hashlib.sha256(seed.encode("utf-8")).digest()
        code = "".join(alphabet[b % len(alphabet)] for b in digest[:9])
        if code not in used:
            cache[raw_id] = code
            return code
        attempt += 1


def _completions_request(
    cfg: LLMConfig,
    wired: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    purpose: str | None,
    tool_choice: str | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    is_mistral = cfg.api_protocol == "mistral-conversations"
    id_cache: dict[str, str] = {}
    oai_msgs: list[dict[str, Any]] = []
    for m in wired:
        if not isinstance(m, dict):
            oai_msgs.append(m)
            continue
        clean = {
            k: v
            for k, v in m.items()
            if k not in (
                "thinking_blocks",
                "reasoning_signature",
                "text_thought_signature",
                "_ava_text_sig_model",
                "_ava_text_sig_protocol",
            )
        }
        if isinstance(clean.get("tool_calls"), list):
            clean["tool_calls"] = [
                {k: v for k, v in tc.items() if k not in ("thoughtSignature", "_ava_sig_model", "_ava_sig_protocol")}
                if isinstance(tc, dict)
                else tc
                for tc in clean["tool_calls"]
            ]
        if is_mistral:
            role = str(clean.get("role") or "")
            if role == "assistant" and isinstance(clean.get("tool_calls"), list):
                clean["tool_calls"] = [
                    {**tc, "id": _mistral_tool_call_id(str(tc.get("id") or ""), id_cache)}
                    if isinstance(tc, dict)
                    else tc
                    for tc in clean["tool_calls"]
                ]
            elif role == "tool" and clean.get("tool_call_id"):
                clean["tool_call_id"] = _mistral_tool_call_id(str(clean["tool_call_id"]), id_cache)
        oai_msgs.append(clean)

    model_name = cfg.wire_model_for(purpose)
    payload: dict[str, Any] = {
        "model": model_name,
        "messages": oai_msgs,
    }
    if tools:
        payload["tools"] = tools
    if tool_choice is not None:
        payload["tool_choice"] = "any" if (is_mistral and tool_choice == "required") else tool_choice
    if cfg.reasoning_effort is not None:
        # D155/D168：按协议与模型映射推理参数；reasoning_effort=none 语义 = 不发档
        model_switch.apply_effort_to_extra_body(
            payload,
            model_name,
            cfg.reasoning_effort,
            protocol="openai-completions",
        )
    # D94：一律请求流式；不支持流式的服务商回 application/json，按 Content-Type 分流解析
    payload["stream"] = True
    if not is_mistral:
        payload["stream_options"] = {"include_usage": True}
    headers: dict[str, str] = {"Content-Type": "application/json", "Authorization": f"Bearer {cfg.api_key}"}
    _merge_extra_headers(headers, cfg.extra_headers)
    return payload, headers


def _completions_json_to_message(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    usage = body.get("usage") if isinstance(body, dict) else None
    try:
        return body["choices"][0]["message"], usage if isinstance(usage, dict) else None
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError(f"LLM 响应缺少 choices[0].message: {exc}") from None


_GEMINI_DROP_SCHEMA_KEYS = frozenset({
    "$schema",
    "$id",
    "$ref",
    "$defs",
    "definitions",
    "$comment",
    "additionalProperties",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "allOf",
    "not",
    "const",
    "default",
    "uniqueItems",
    "prefixItems",
    "patternProperties",
    "unevaluatedProperties",
    "dependentRequired",
    "dependentSchemas",
    "if",
    "then",
    "else",
    "contentMediaType",
    "contentEncoding",
    "examples",
    "readOnly",
    "writeOnly",
    "deprecated",
})


def _clean_gemini_schema(schema: Any) -> Any:
    """将通用 JSON Schema 规整为 Gemini `FunctionDeclaration.parameters` 接受的 Protobuf Schema 子集。"""
    if isinstance(schema, list):
        return [_clean_gemini_schema(x) for x in schema]
    if not isinstance(schema, dict):
        return schema

    out: dict[str, Any] = {}
    nullable = bool(schema.get("nullable"))
    raw_type = schema.get("type")
    raw_enum = schema.get("enum")

    for k, v in schema.items():
        if k in _GEMINI_DROP_SCHEMA_KEYS or k == "enum":
            continue
        if k == "properties" and isinstance(v, dict):
            # properties 的键是参数名（如 "type" / "default"），不能按 schema 关键字过滤
            out["properties"] = {pk: _clean_gemini_schema(pv) for pk, pv in v.items()}
            continue
        if k == "type":
            if isinstance(v, list):
                has_null = "null" in v
                non_null = [str(x) for x in v if x != "null" and x is not None]
                if has_null:
                    nullable = True
                if len(non_null) == 1:
                    out["type"] = non_null[0]
                elif len(non_null) > 1:
                    out.setdefault("anyOf", [{"type": t} for t in non_null])
                elif has_null:
                    out["type"] = "string"
            elif v is not None:
                out["type"] = v
            continue
        if k == "oneOf" and isinstance(v, list):
            if "anyOf" not in out:
                out["anyOf"] = [_clean_gemini_schema(x) for x in v]
            continue
        if k == "anyOf" and isinstance(v, list):
            out["anyOf"] = [_clean_gemini_schema(x) for x in v]
            continue
        out[k] = _clean_gemini_schema(v)

    if isinstance(out.get("anyOf"), list):
        branches: list[Any] = []
        for branch in out["anyOf"]:
            if isinstance(branch, dict) and branch.get("type") == "null":
                nullable = True
            else:
                branches.append(branch)
        if len(branches) == 1 and isinstance(branches[0], dict) and "type" not in out:
            desc = out.get("description")
            merged = dict(branches[0])
            out.pop("anyOf", None)
            out.update(merged)
            if desc and not merged.get("description"):
                out["description"] = desc
        elif not branches:
            out.pop("anyOf", None)
            if nullable and "type" not in out:
                out["type"] = "string"
        else:
            out["anyOf"] = branches

    if nullable and ("type" in out or "anyOf" in out):
        out["nullable"] = True

    if isinstance(raw_enum, list) and raw_enum:
        if any(x is None for x in raw_enum) and ("type" in out or "anyOf" in out):
            out["nullable"] = True
        non_null_enum = [x for x in raw_enum if x is not None]
        if non_null_enum:
            eff_type = str(out.get("type") or (raw_type if isinstance(raw_type, str) else "")).lower()
            if eff_type == "string":
                out["enum"] = [str(x) for x in non_null_enum]
            elif not eff_type and all(isinstance(x, str) for x in non_null_enum):
                out["type"] = "string"
                out["enum"] = list(non_null_enum)
            else:
                # Gemini Schema.enum 仅支持 STRING 类型；非字符串枚举降级写入 description
                choices = ", ".join(str(x) for x in non_null_enum)
                desc = str(out.get("description") or "").strip()
                if choices not in desc:
                    out["description"] = f"{desc}（可选值：{choices}）" if desc else f"可选值：{choices}"

    return out


def _append_google_turn(contents: list[dict[str, Any]], role: str, parts: list[dict[str, Any]]) -> None:
    if not parts:
        return
    if contents and contents[-1]["role"] == role:
        contents[-1]["parts"].extend(parts)
    else:
        contents.append({"role": role, "parts": list(parts)})


_ALLOWED_VERTEX_TOKEN_HOSTS = frozenset({
    "oauth2.googleapis.com",
    "accounts.google.com",
    "www.googleapis.com",
    "sts.googleapis.com",
})
_ALLOW_LOOPBACK_VERTEX_TOKEN_URI = False


def _validate_vertex_token_uri(token_uri: str) -> str:
    clean = str(token_uri or "").strip()
    parsed = urllib.parse.urlparse(clean)
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or parsed.username is not None or parsed.password is not None:
        raise LLMError(f"Google Vertex 凭据 token_uri 格式非法：{token_uri!r}")
    if parsed.scheme == "https" and host in _ALLOWED_VERTEX_TOKEN_HOSTS:
        return clean
    if _ALLOW_LOOPBACK_VERTEX_TOKEN_URI and parsed.scheme in ("http", "https") and host in ("127.0.0.1", "localhost", "::1"):
        return clean
    raise LLMError(
        f"拒绝向不受信任的 Google Vertex token_uri 发送凭据：{token_uri!r}（仅允许 https:// 官方 Google OAuth 端点）"
    )


def _google_vertex_bearer_token(extra_config: dict[str, str]) -> str:
    cred_path_raw = (
        str(extra_config.get("credentials_path") or "").strip()
        or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    )
    if cred_path_raw:
        cred_path = Path(cred_path_raw).expanduser()
    else:
        cred_path = Path.home() / ".config" / "gcloud" / "application_default_credentials.json"
    if not cred_path.is_file():
        raise LLMError(f"未找到 Google Vertex 凭据文件：{cred_path}")
    try:
        st = cred_path.stat()
    except OSError as exc:
        raise LLMError(f"读取 Google 凭据文件状态失败: {exc}") from None
    cache_key = (str(cred_path.resolve()), int(st.st_mtime_ns))
    now = time.time()
    with _GOOGLE_TOKEN_LOCK:
        for stale_key in [k for k, v in _GOOGLE_TOKEN_CACHE.items() if v[1] <= now]:
            _GOOGLE_TOKEN_CACHE.pop(stale_key, None)
        cached = _GOOGLE_TOKEN_CACHE.get(cache_key)
        if cached and cached[1] - now > 60:
            return cached[0]
    try:
        info = json.loads(cred_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LLMError(f"读取 Google 凭据 JSON 失败: {exc}") from None
    if not isinstance(info, dict):
        raise LLMError("Google 凭据文件格式错误")
    ctype = str(info.get("type") or "")
    token_uri = _validate_vertex_token_uri(str(info.get("token_uri") or "https://oauth2.googleapis.com/token"))
    if ctype == "authorized_user":
        form_data = urllib.parse.urlencode({
            "client_id": str(info.get("client_id") or ""),
            "client_secret": str(info.get("client_secret") or ""),
            "refresh_token": str(info.get("refresh_token") or ""),
            "grant_type": "refresh_token",
        }).encode("utf-8")
    elif ctype == "service_account":
        try:
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import padding
        except ImportError as exc:
            raise LLMError(f"Google Vertex 服务账号签名需要 cryptography 依赖: {exc}") from None

        iat = int(now)
        header_b64 = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode("utf-8")).rstrip(b"=")
        claim_b64 = base64.urlsafe_b64encode(json.dumps({
            "iss": info["client_email"],
            "scope": "https://www.googleapis.com/auth/cloud-platform",
            "aud": token_uri,
            "iat": iat,
            "exp": iat + 3600,
        }).encode("utf-8")).rstrip(b"=")
        signing_input = header_b64 + b"." + claim_b64
        key = serialization.load_pem_private_key(str(info["private_key"]).encode("utf-8"), password=None)
        sig = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())  # type: ignore[union-attr]
        assertion = (signing_input + b"." + base64.urlsafe_b64encode(sig).rstrip(b"=")).decode("ascii")
        form_data = urllib.parse.urlencode({
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": assertion,
        }).encode("utf-8")
    else:
        raise LLMError(f"不支持的 Google 凭据类型：{ctype or 'unknown'}")

    class _TokenNoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
            raise urllib.error.HTTPError(req.full_url, code, "Vertex OAuth 拒绝重定向", headers, fp)

    req = urllib.request.Request(
        token_uri,
        data=form_data,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(_TokenNoRedirect())
    try:
        with opener.open(req, timeout=15.0) as resp:
            tok = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise LLMError(f"获取 Google OAuth 访问令牌失败: {exc}") from None
    access_token = str(tok.get("access_token") or "").strip()
    if not access_token:
        raise LLMError("Google OAuth 未返回 access_token")
    expires_in = float(tok.get("expires_in") or 3600)
    with _GOOGLE_TOKEN_LOCK:
        _GOOGLE_TOKEN_CACHE[cache_key] = (access_token, time.time() + expires_in)
    return access_token


_GEMINI_MAJOR_RE = re.compile(r"gemini(?:-live)?-(\d+)", re.IGNORECASE)
_GOOGLE_LEVEL_MODEL_RE = re.compile(r"(?:gemini-3(?:\.\d+)?-(?:pro|flash)|gemma-?4)", re.IGNORECASE)
_GOOGLE_MINIMAL_LEVEL_RE = re.compile(
    r"(?:gemini-3(?:\.1-flash-lite|\.5-flash|\.6-flash|-flash(?:-|$))|gemma-?4)",
    re.IGNORECASE,
)
_GOOGLE_TOOL_ID_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_-]")


def _get_gemini_major_version(model_id: str) -> int | None:
    m = _GEMINI_MAJOR_RE.search(model_id or "")
    return int(m.group(1)) if m else None


def _uses_google_thinking_level(model_id: str, entry: Any = None) -> bool:
    """对齐 Pi google-shared.js::usesGoogleThinkingLevel：Gemini 3+/4+ 与 Gemma 4 用 thinkingLevel，Gemini 2.5 用 thinkingBudget。"""
    if entry is not None and getattr(entry, "google_thinking_mode", None) is not None:
        return entry.google_thinking_mode == "level"
    low = (model_id or "").lower()
    major = _get_gemini_major_version(low)
    return bool(
        _GOOGLE_LEVEL_MODEL_RE.search(low)
        or (major is not None and major >= 4)
        or low in ("gemini-flash-latest", "gemini-flash-lite-latest")
    )


def _google_level_for_effort(model_id: str, lvl: str, entry: Any = None) -> str | None:
    """将内部 effort 档映射到 Google thinkingLevel 枚举，并按模型真实支持集就近钳制。"""
    if lvl == "auto":
        return None
    low = (model_id or "").lower()
    major = _get_gemini_major_version(low)
    efforts = getattr(entry, "efforts", None) if entry is not None else None
    if efforts is not None:
        supports_minimal = "minimal" in efforts
        supports_xhigh = "xhigh" in efforts
    else:
        supports_minimal = bool(
            _GOOGLE_MINIMAL_LEVEL_RE.search(low)
            or low in ("gemini-flash-latest", "gemini-flash-lite-latest")
        )
        # S7：未在 compact.json 实测登记 efforts 的模型绝不猜测支持 XHIGH，统一安全钳制到 HIGH
        supports_xhigh = False
    if lvl == "minimal":
        return "MINIMAL" if supports_minimal else "LOW"
    if lvl == "low":
        return "LOW"
    if lvl == "medium":
        return "MEDIUM"
    if lvl == "high":
        return "HIGH"
    if lvl in ("xhigh", "max"):
        return "XHIGH" if supports_xhigh else "HIGH"
    return "MEDIUM"


def _google_requires_tool_call_id(model_id: str) -> bool:
    """对齐 Pi google-shared.js::requiresToolCallId：Gemini 3+/4+ 与经 Google 协议转发的 Claude/GPT-OSS 须在工具调用/回包带 id。"""
    low = (model_id or "").lower()
    major = _get_gemini_major_version(low)
    return low.startswith(("claude-", "gpt-oss-")) or (major is not None and major >= 3)


def _normalize_google_tool_call_id(call_id: str) -> str:
    return _GOOGLE_TOOL_ID_SANITIZE_RE.sub("_", call_id)[:64]


def _google_include_thoughts_enabled(
    lvl: str | None,
    thinking_cfg: dict[str, Any] | None,
    entry: Any,
    override: bool | None = None,
) -> bool:
    if lvl == "none":
        return False
    if thinking_cfg is not None and thinking_cfg.get("thinkingBudget") == 0:
        return False
    eff = override if override is not None else _GOOGLE_THOUGHTS_OVERRIDE.get()
    if eff is False:
        return False
    if eff is True:
        return True
    return bool(entry is not None and getattr(entry, "google_include_thoughts", False))


def _google_thinking_config(
    model_id: str,
    lvl: str | None,
    root: Path | None = None,
    *,
    include_thoughts: bool | None = None,
) -> dict[str, Any] | None:
    """按模型能力配置（config/agent/compact.json）解析 Google 原生 thinkingConfig。

    - `lvl is None`：未指定推理档位；仅当模型开启 `google_include_thoughts`（或探针覆写）时返回
      `{"includeThoughts": True}`，否则省略 `thinkingConfig`。
    - `lvl == "none"`：仅当模型显式声明 `google_none_thinking_budget`（或 `effort_map["none"]`
      指向 `thinkingBudget` / `thinkingLevel`）时发送对应配置；永不附带 `includeThoughts`。
    - 其余档位：优先采用 `effort_map[lvl]`；否则 Gemini 3+/4+ 发 `thinkingLevel`（对齐 Pi），
      Gemini 2.5 等预算型模型发 `thinkingBudget`；并在实测准入或探针覆写开启时附带 `includeThoughts: True`。
    """
    entry = None
    effective_root = root if root is not None else _REQUEST_ROOT.get()
    try:
        entry = load_compact_config(effective_root).window_for(model_id)
    except CompactConfigError:
        entry = None

    cfg_dict: dict[str, Any] | None = None
    if lvl is None:
        if _google_include_thoughts_enabled(None, None, entry, include_thoughts):
            return {"includeThoughts": True}
        return None

    mapped = False
    if entry is not None and entry.effort_map is not None and lvl in entry.effort_map:
        spec = entry.effort_map[lvl]
        if spec.param is None:
            return None
        if spec.param in ("thinkingBudget", "thinkingLevel") and spec.value is not None:
            cfg_dict = {spec.param: spec.value}
            mapped = True
    if not mapped:
        if lvl == "none":
            if entry is not None and entry.google_none_thinking_budget is not None:
                return {"thinkingBudget": entry.google_none_thinking_budget}
            return None
        if _uses_google_thinking_level(model_id, entry):
            g_lvl = _google_level_for_effort(model_id, lvl, entry)
            if g_lvl is not None:
                cfg_dict = {"thinkingLevel": g_lvl}
        else:
            from pipeline.agent.compact import THINKING_BUDGETS

            budget = THINKING_BUDGETS.get(lvl, 8192)
            cfg_dict = {"thinkingBudget": budget}

    if _google_include_thoughts_enabled(lvl, cfg_dict, entry, include_thoughts):
        cfg_dict = dict(cfg_dict or {})
        cfg_dict["includeThoughts"] = True
    return cfg_dict or None


def _google_request(
    cfg: LLMConfig,
    wired: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    purpose: str | None,
    tool_choice: str | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    model_id = cfg.wire_model_for(purpose)
    send_call_id = _google_requires_tool_call_id(model_id)
    system_parts: list[dict[str, str]] = []
    contents: list[dict[str, Any]] = []
    call_names: dict[str, str] = {}
    norm_ids: dict[str, str] = {}
    for msg in wired:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        if role == "system":
            t = _content_text(msg.get("content"))
            if t:
                system_parts.append({"text": t})
        elif role == "assistant":
            parts: list[dict[str, Any]] = []
            for tb in msg.get("thinking_blocks") or []:
                if isinstance(tb, dict) and tb.get("type") == "thinking":
                    sig_proto = tb.get("_ava_sig_protocol")
                    sig_model = tb.get("_ava_sig_model")
                    raw_sig = tb.get("signature")
                    # 仅回放明确标明来自 Google 协议且同模型的 thoughtSignature，严禁把 Anthropic/Bedrock 或无来源戳的 signature 误发给 Gemini
                    is_google_sig = sig_proto in _GOOGLE_PROTOCOLS and sig_model == model_id
                    sig = str(raw_sig) if (raw_sig and is_google_sig) else None
                    t_text = str(tb.get("thinking") or "")
                    if not t_text and not sig:
                        continue
                    p: dict[str, Any] = {"thought": True, "text": t_text}
                    if sig:
                        p["thoughtSignature"] = sig
                    parts.append(p)
            txt = _content_text(msg.get("content"))
            text_sig_proto = msg.get("_ava_text_sig_protocol")
            text_sig_model = msg.get("_ava_text_sig_model")
            raw_text_sig = msg.get("text_thought_signature")
            text_sig = (
                str(raw_text_sig)
                if (
                    raw_text_sig
                    and (not text_sig_proto or text_sig_proto in _GOOGLE_PROTOCOLS)
                    and (not text_sig_model or text_sig_model == model_id)
                )
                else None
            )
            # 对齐 Pi google-shared.js:234-245：空文本块只要带 thoughtSignature 也必须原样回传，否则长推理链会断成空 STOP
            if txt or text_sig:
                tp: dict[str, Any] = {"text": txt}
                if text_sig:
                    tp["thoughtSignature"] = text_sig
                parts.append(tp)
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                cid = str(call.get("id") or "")
                cname = str(fn.get("name") or "")
                if cid and cname:
                    call_names[cid] = cname
                fc_obj: dict[str, Any] = {
                    "name": cname,
                    "args": _parse_tool_args(fn.get("arguments")),
                }
                if send_call_id and cid:
                    nid = _normalize_google_tool_call_id(cid)
                    norm_ids[cid] = nid
                    fc_obj["id"] = nid
                fc_part: dict[str, Any] = {"functionCall": fc_obj}
                sig_model = call.get("_ava_sig_model")
                if call.get("thoughtSignature") and (not sig_model or sig_model == model_id):
                    fc_part["thoughtSignature"] = str(call["thoughtSignature"])
                parts.append(fc_part)
            _append_google_turn(contents, "model", parts)
        elif role == "tool":
            cid = str(msg.get("tool_call_id") or "")
            cname = str(msg.get("name") or call_names.get(cid) or "tool")
            fr_obj: dict[str, Any] = {
                "name": cname,
                "response": {"output": _content_text(msg.get("content"))},
            }
            if send_call_id and cid:
                fr_obj["id"] = norm_ids.get(cid) or _normalize_google_tool_call_id(cid)
            _append_google_turn(contents, "user", [{"functionResponse": fr_obj}])
        else:
            raw_c = msg.get("content")
            u_parts: list[dict[str, Any]] = []
            if isinstance(raw_c, list):
                for part in raw_c:
                    if isinstance(part, dict) and part.get("type") == "image_url":
                        url = str(((part.get("image_url") or {}).get("url")) or "")
                        if url.startswith("data:") and ";base64," in url:
                            head, b64 = url.split(";base64,", 1)
                            u_parts.append({"inlineData": {"mimeType": head[5:] or "image/png", "data": b64}})
                    elif isinstance(part, dict) and part.get("text"):
                        u_parts.append({"text": str(part["text"])})
            else:
                u_parts.append({"text": _content_text(raw_c)})
            _append_google_turn(contents, "user", u_parts)

    payload: dict[str, Any] = {"contents": contents}
    if system_parts:
        payload["systemInstruction"] = {"parts": system_parts}
    if tools:
        decls = []
        for t in tools:
            if t.get("type") == "function" and isinstance(t.get("function"), dict):
                fn = t["function"]
                decls.append({
                    "name": fn.get("name"),
                    "description": fn.get("description") or "",
                    "parameters": _clean_gemini_schema(fn.get("parameters") or {"type": "object", "properties": {}}),
                })
        if decls:
            payload["tools"] = [{"functionDeclarations": decls}]
    if tool_choice is not None:
        mode_map = {"auto": "AUTO", "none": "NONE", "required": "ANY"}
        if tool_choice in mode_map:
            payload["toolConfig"] = {"functionCallingConfig": {"mode": mode_map[tool_choice]}}
        else:
            payload["toolConfig"] = {
                "functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [str(tool_choice)]}
            }
    lvl = model_switch.validate_effort(cfg.reasoning_effort) if cfg.reasoning_effort is not None else None
    thinking_cfg = _google_thinking_config(model_id, lvl)
    if thinking_cfg is not None:
        payload["generationConfig"] = {"thinkingConfig": thinking_cfg}
    _LAST_GOOGLE_INCLUDE_THOUGHTS.set(bool(thinking_cfg and thinking_cfg.get("includeThoughts")))
    _LAST_GOOGLE_THOUGHTS_MODEL.set(model_id)

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if cfg.api_protocol == "google-vertex" and not cfg.api_key:
        bearer = _google_vertex_bearer_token(cfg.extra_config)
        headers["Authorization"] = f"Bearer {bearer}"
    elif cfg.api_key:
        headers["x-goog-api-key"] = cfg.api_key
    _merge_extra_headers(headers, cfg.extra_headers)
    return payload, headers


def _normalize_google_usage(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    inp = int(raw.get("promptTokenCount") or 0)
    thoughts = int(raw.get("thoughtsTokenCount") or 0)
    out = int(raw.get("candidatesTokenCount") or 0) + thoughts
    tot = int(raw.get("totalTokenCount") or (inp + out))
    res: dict[str, Any] = {"prompt_tokens": inp, "completion_tokens": out, "total_tokens": tot}
    if "cachedContentTokenCount" in raw:
        res["cached_tokens"] = int(raw.get("cachedContentTokenCount") or 0)
    if "thoughtsTokenCount" in raw:
        res["thoughts_tokens"] = thoughts
    return res


def _collect_google_candidate(
    cand: dict[str, Any],
    texts: list[str],
    thinkings: list[str],
    thinking_blocks: list[dict[str, Any]],
    calls: list[dict[str, Any]],
    *,
    emit_delta: bool = False,
    state: dict[str, Any] | None = None,
) -> None:
    content = cand.get("content") or {}
    last_kind = state.get("last_part_kind") if state is not None else None
    for part in content.get("parts") or []:
        if not isinstance(part, dict):
            continue
        if part.get("text") is not None:
            t_str = str(part["text"])
            sig = str(part["thoughtSignature"]) if part.get("thoughtSignature") else ""
            if emit_delta and t_str:
                _mark_stream_progress()
            if part.get("thought"):
                thinkings.append(t_str)
                if emit_delta and t_str:
                    _emit_thinking_delta(t_str)
                # 对齐 Pi：流式连续 thought chunk 合并到同一个 thinking block 并保留末个非空 thoughtSignature
                if (
                    thinking_blocks
                    and thinking_blocks[-1].get("type") == "thinking"
                    and last_kind == "thought"
                ):
                    thinking_blocks[-1]["thinking"] = str(thinking_blocks[-1].get("thinking") or "") + t_str
                    if sig:
                        thinking_blocks[-1]["signature"] = sig
                else:
                    tb: dict[str, Any] = {"type": "thinking", "thinking": t_str}
                    if sig:
                        tb["signature"] = sig
                    thinking_blocks.append(tb)
                last_kind = "thought"
            else:
                texts.append(t_str)
                if emit_delta and t_str:
                    _emit_text_delta(t_str)
                if sig and state is not None:
                    state["text_signature"] = sig
                last_kind = "text"
        elif isinstance(part.get("functionCall"), dict):
            if emit_delta:
                _mark_stream_progress()
            fc = part["functionCall"]
            idx = len(calls) + 1
            cid = str(fc.get("id") or f"call_gemini_{idx}")
            tc_item: dict[str, Any] = {
                "id": cid,
                "type": "function",
                "function": {
                    "name": str(fc.get("name") or ""),
                    "arguments": json.dumps(fc.get("args") or {}, ensure_ascii=False),
                },
            }
            if part.get("thoughtSignature"):
                tc_item["thoughtSignature"] = str(part["thoughtSignature"])
            calls.append(tc_item)
            last_kind = "call"
    if state is not None:
        state["last_part_kind"] = last_kind


_GOOGLE_MALFORMED_FINISH_REASONS = frozenset({
    "MALFORMED_RESPONSE",
    "MALFORMED_FUNCTION_CALL",
    "UNEXPECTED_TOOL_CALL",
})
_GOOGLE_BLOCKED_FINISH_REASONS = frozenset({
    "SAFETY",
    "RECITATION",
    "LANGUAGE",
    "BLOCKLIST",
    "PROHIBITED_CONTENT",
    "SPII",
    "IMAGE_SAFETY",
    "IMAGE_PROHIBITED_CONTENT",
    "IMAGE_RECITATION",
    "NO_IMAGE",
})


def _new_google_state() -> dict[str, Any]:
    return {
        "texts": [],
        "thinkings": [],
        "thinking_blocks": [],
        "calls": [],
        "text_signature": None,
        "last_part_kind": None,
        "usage_raw": None,
        "finish_reason": None,
        "finish_message": None,
        "block_reason": None,
        "block_message": None,
    }


def _consume_google_event(
    ev: dict[str, Any], state: dict[str, Any], *, emit_delta: bool = False
) -> None:
    if isinstance(ev.get("error"), dict):
        raise _stream_error(ev["error"])
    if isinstance(ev.get("usageMetadata"), dict):
        state["usage_raw"] = ev["usageMetadata"]
    pf = ev.get("promptFeedback")
    if isinstance(pf, dict) and pf.get("blockReason"):
        state["block_reason"] = str(pf["blockReason"])
        if pf.get("blockReasonMessage"):
            state["block_message"] = str(pf["blockReasonMessage"])
    for cand in ev.get("candidates") or []:
        if not isinstance(cand, dict):
            continue
        if cand.get("finishReason"):
            state["finish_reason"] = str(cand["finishReason"])
            if cand.get("finishMessage"):
                state["finish_message"] = str(cand["finishMessage"])
        _collect_google_candidate(
            cand,
            state["texts"],
            state["thinkings"],
            state["thinking_blocks"],
            state["calls"],
            emit_delta=emit_delta,
            state=state,
        )


def _finalize_google_message(state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    content_text = "".join(state["texts"])
    calls = state["calls"]
    finish_reason = state["finish_reason"]
    finish_msg = state["finish_message"]
    block_reason = state["block_reason"]
    block_msg = state["block_message"]

    if finish_reason in _GOOGLE_MALFORMED_FINISH_REASONS:
        suffix = f": {finish_msg}" if finish_msg else ""
        raise LLMError(
            f"Gemini 返回异常终止 ({finish_reason}){suffix}",
            retryable=True,
            error_kind="malformed",
        )

    if not content_text and not calls:
        if block_reason:
            suffix = f": {block_msg}" if block_msg else ""
            raise LLMError(f"Gemini 拒绝请求 ({block_reason}){suffix}", retryable=False, error_kind="other")
        if finish_reason in _GOOGLE_BLOCKED_FINISH_REASONS:
            suffix = f": {finish_msg}" if finish_msg else ""
            raise LLMError(f"Gemini 终止输出 ({finish_reason}){suffix}", retryable=False, error_kind="other")
        if finish_reason and finish_reason != "STOP":
            suffix = f": {finish_msg}" if finish_msg else ""
            raise LLMError(
                f"Gemini 返回异常终止 ({finish_reason}){suffix}",
                retryable=True,
                error_kind="empty_response",
            )
        raise LLMError("Gemini 返回空响应", retryable=True, error_kind="empty_response")

    msg: dict[str, Any] = {"role": "assistant", "content": content_text or None}
    if state["thinkings"]:
        msg["reasoning_content"] = "".join(state["thinkings"]) or None
    if state["thinking_blocks"]:
        msg["thinking_blocks"] = state["thinking_blocks"]
    if state.get("text_signature"):
        msg["text_thought_signature"] = state["text_signature"]
    if calls:
        msg["tool_calls"] = calls
    return msg, _normalize_google_usage(state["usage_raw"])


def _google_json_to_message(body: dict[str, Any] | list[Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    chunks = body if isinstance(body, list) else [body]
    state = _new_google_state()
    for chunk in chunks:
        if isinstance(chunk, dict):
            _consume_google_event(chunk, state)
    return _finalize_google_message(state)


def _assemble_google_stream(lines: Iterator[str]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    state = _new_google_state()
    saw_event = False
    for raw in lines:
        line = raw.strip()
        if not line or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            ev = json.loads(data)
        except json.JSONDecodeError as exc:
            raise LLMError(f"Gemini 流式响应行非 JSON: {exc}", error_kind="malformed") from None
        if not isinstance(ev, dict):
            continue
        saw_event = True
        _consume_google_event(ev, state, emit_delta=True)
    if not saw_event:
        raise LLMError("Gemini 流式响应未收到有效数据", retryable=True, error_kind="empty_response")
    if state["finish_reason"] is None and not state["block_reason"]:
        raise LLMError("Gemini 流式响应中途断开（缺少 finishReason）", retryable=True, error_kind="network")
    return _finalize_google_message(state)


def _resolve_aws_iam_credentials(extra_config: dict[str, str]) -> tuple[str, str, str | None, str]:
    region = str(
        extra_config.get("aws_region")
        or os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or "us-east-1"
    ).strip()
    ak = str(extra_config.get("aws_access_key_id") or os.environ.get("AWS_ACCESS_KEY_ID") or "").strip()
    sk = str(extra_config.get("aws_secret_access_key") or os.environ.get("AWS_SECRET_ACCESS_KEY") or "").strip()
    tok = str(extra_config.get("aws_session_token") or os.environ.get("AWS_SESSION_TOKEN") or "").strip() or None
    if ak and sk:
        return ak, sk, tok, region
    profile = str(extra_config.get("aws_profile") or os.environ.get("AWS_PROFILE") or "default").strip()
    creds_file = Path.home() / ".aws" / "credentials"
    if creds_file.is_file():
        cp = configparser.ConfigParser()
        cp.read(creds_file, encoding="utf-8")
        if cp.has_section(profile):
            ak = cp.get(profile, "aws_access_key_id", fallback="").strip()
            sk = cp.get(profile, "aws_secret_access_key", fallback="").strip()
            tok = cp.get(profile, "aws_session_token", fallback="").strip() or None
            if ak and sk:
                return ak, sk, tok, region
    raise LLMError("Amazon Bedrock 缺少 Bearer Token 或 AWS IAM Access Key / Profile")


def _sign_aws_v4(
    endpoint: str,
    body_bytes: bytes,
    headers: dict[str, str],
    extra_config: dict[str, str],
) -> dict[str, str]:
    ak, sk, session_tok, region = _resolve_aws_iam_credentials(extra_config)
    parsed = urllib.parse.urlparse(endpoint)
    host = parsed.netloc
    canonical_uri = urllib.parse.quote(parsed.path or "/", safe="/-_.~")
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    amz_date = now_dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now_dt.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body_bytes).hexdigest()

    signed_headers_map = {
        "content-type": headers.get("Content-Type", "application/json"),
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if session_tok:
        signed_headers_map["x-amz-security-token"] = session_tok

    sorted_keys = sorted(signed_headers_map)
    canonical_headers = "".join(f"{k}:{signed_headers_map[k]}\n" for k in sorted_keys)
    signed_headers_str = ";".join(sorted_keys)
    canonical_request = "\n".join([
        "POST",
        canonical_uri,
        parsed.query,
        canonical_headers,
        signed_headers_str,
        payload_hash,
    ])
    scope = f"{date_stamp}/{region}/bedrock/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])

    def _hmac(key_b: bytes, msg_s: str) -> bytes:
        return hmac.new(key_b, msg_s.encode("utf-8"), hashlib.sha256).digest()

    k_date = _hmac(f"AWS4{sk}".encode("utf-8"), date_stamp)
    k_region = _hmac(k_date, region)
    k_service = _hmac(k_region, "bedrock")
    k_signing = _hmac(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    out = dict(headers)
    out["Host"] = host
    out["X-Amz-Date"] = amz_date
    out["X-Amz-Content-Sha256"] = payload_hash
    if session_tok:
        out["X-Amz-Security-Token"] = session_tok
    out["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={ak}/{scope}, SignedHeaders={signed_headers_str}, Signature={signature}"
    )
    return out


def _append_bedrock_msg(out: list[dict[str, Any]], role: str, blocks: list[dict[str, Any]]) -> None:
    if not blocks:
        return
    if out and out[-1]["role"] == role:
        out[-1]["content"].extend(blocks)
    else:
        out.append({"role": role, "content": list(blocks)})


_BEDROCK_ADAPTIVE_RE = re.compile(
    r"(?:opus-4[.-][678]|sonnet-4[.-]6|(?:opus|sonnet|haiku|fable)-5)(?:$|[-@:.])",
)
_BEDROCK_BLOCK_BINDING_RE = re.compile(
    r"(?:opus-4[.-][78]|(?:opus|sonnet|haiku|fable)-5)(?:$|[-@:.])",
)


def _bedrock_apply_reasoning(
    payload: dict[str, Any],
    model_name: str,
    reasoning_effort: str | None,
    extra_config: dict[str, str] | None = None,
) -> None:
    """将 reasoning_effort 按 Bedrock 目标模型家族映射为 additionalModelRequestFields / inferenceConfig。"""
    if not reasoning_effort:
        return
    lvl = str(reasoning_effort).strip().lower()
    if not lvl or lvl in ("none", "off"):
        return
    low = model_name.lower()
    if "claude" in low:
        is_adaptive = bool(_BEDROCK_ADAPTIVE_RE.search(low))
        if is_adaptive:
            use_binding = bool(_BEDROCK_BLOCK_BINDING_RE.search(low))
            region = str((extra_config or {}).get("aws_region") or os.environ.get("AWS_REGION") or "").lower()
            is_gov = region.startswith("us-gov-") or low.startswith(("us-gov.", "arn:aws-us-gov:"))
            effort_map = {
                "minimal": "low",
                "low": "low",
                "medium": "medium",
                "high": "high",
                "xhigh": "xhigh" if use_binding else "max",
                "max": "max",
                "auto": "medium",
            }
            thinking_cfg: dict[str, Any] = {"type": "adaptive"}
            add_fields: dict[str, Any] = {
                "thinking": thinking_cfg,
                "output_config": {"effort": effort_map.get(lvl, "medium")},
            }
            if use_binding and not is_gov:
                thinking_cfg["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}
                add_fields["anthropic_beta"] = ["thinking-binding-controls-2026-08-01"]
            payload["additionalModelRequestFields"] = add_fields
            return
        from pipeline.agent.compact import THINKING_BUDGETS

        clamped = "high" if lvl in ("xhigh", "max") else ("medium" if lvl == "auto" else lvl)
        budget = int(THINKING_BUDGETS.get(clamped, 8192))
        payload["additionalModelRequestFields"] = {
            "thinking": {"type": "enabled", "budget_tokens": budget},
            "anthropic_beta": ["interleaved-thinking-2025-05-14"],
        }
        payload["inferenceConfig"] = {"maxTokens": max(16384, budget + 4096)}
        return
    if "gpt-oss" in low:
        oss_map = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}
        payload["additionalModelRequestFields"] = {"reasoning_effort": oss_map.get(lvl, "medium")}
        return
    if "gpt-" in low:
        gpt_map = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}
        payload["additionalModelRequestFields"] = {"reasoning": {"effort": gpt_map.get(lvl, "medium")}}


def _bedrock_request(
    cfg: LLMConfig,
    wired: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    purpose: str | None,
    tool_choice: str | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    model_name = cfg.wire_model_for(purpose)
    is_claude = "claude" in model_name.lower() or "anthropic." in model_name.lower()
    system_blocks: list[dict[str, str]] = []
    bedrock_msgs: list[dict[str, Any]] = []
    for msg in wired:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        if role == "system":
            t = _content_text(msg.get("content"))
            if t:
                system_blocks.append({"text": t})
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            raw_tblocks = msg.get("thinking_blocks")
            if isinstance(raw_tblocks, list) and raw_tblocks:
                for tb in raw_tblocks:
                    if not isinstance(tb, dict):
                        continue
                    tb_type = tb.get("type")
                    if tb_type == "redacted_thinking" and tb.get("data"):
                        blocks.append({"reasoningContent": {"redactedContent": str(tb["data"])}})
                    elif tb_type == "thinking":
                        t_str = str(tb.get("thinking") or "")
                        if not t_str.strip():
                            continue
                        sig = (
                            ""
                            if _is_foreign_thinking_sig(tb, "bedrock-converse-stream")
                            else str(tb.get("signature") or "").strip()
                        )
                        if is_claude:
                            if sig:
                                blocks.append({"reasoningContent": {"reasoningText": {"text": t_str, "signature": sig}}})
                            else:
                                blocks.append({"text": t_str})
                        else:
                            blocks.append({"reasoningContent": {"reasoningText": {"text": t_str}}})
            elif msg.get("reasoning_content"):
                rc_text = str(msg["reasoning_content"])
                rc_sig = str(msg.get("reasoning_signature") or "").strip()
                if is_claude:
                    if rc_sig:
                        blocks.append({"reasoningContent": {"reasoningText": {"text": rc_text, "signature": rc_sig}}})
                    else:
                        blocks.append({"text": rc_text})
                else:
                    blocks.append({"reasoningContent": {"reasoningText": {"text": rc_text}}})
            txt = _content_text(msg.get("content"))
            if txt:
                blocks.append({"text": txt})
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                blocks.append({
                    "toolUse": {
                        "toolUseId": str(call.get("id") or ""),
                        "name": str(fn.get("name") or ""),
                        "input": _parse_tool_args(fn.get("arguments")),
                    }
                })
            _append_bedrock_msg(bedrock_msgs, "assistant", blocks or [{"text": ""}])
        elif role == "tool":
            _append_bedrock_msg(
                bedrock_msgs,
                "user",
                [{
                    "toolResult": {
                        "toolUseId": str(msg.get("tool_call_id") or ""),
                        "content": [{"text": _content_text(msg.get("content"))}],
                    }
                }],
            )
        else:
            raw_c = msg.get("content")
            u_blocks: list[dict[str, Any]] = []
            if isinstance(raw_c, list):
                for part in raw_c:
                    if isinstance(part, dict) and part.get("type") == "image_url":
                        url = str(((part.get("image_url") or {}).get("url")) or "")
                        if url.startswith("data:") and ";base64," in url:
                            head, b64 = url.split(";base64,", 1)
                            mime = (head[5:] or "image/jpeg").lower().split(";", 1)[0].strip()
                            fmt = mime.split("/", 1)[1] if "/" in mime else mime
                            if fmt == "jpg":
                                fmt = "jpeg"
                            if fmt not in ("png", "jpeg", "gif", "webp"):
                                fmt = "jpeg"
                            u_blocks.append({"image": {"format": fmt, "source": {"bytes": b64}}})
                    elif isinstance(part, dict) and part.get("text"):
                        u_blocks.append({"text": str(part["text"])})
            else:
                u_blocks.append({"text": _content_text(raw_c) or " "})
            _append_bedrock_msg(bedrock_msgs, "user", u_blocks or [{"text": " "}])

    payload: dict[str, Any] = {"messages": bedrock_msgs}
    if system_blocks:
        payload["system"] = system_blocks
    if tools and tool_choice != "none":
        specs = []
        for t in tools:
            if t.get("type") == "function" and isinstance(t.get("function"), dict):
                fn = t["function"]
                specs.append({
                    "toolSpec": {
                        "name": fn.get("name"),
                        "description": fn.get("description") or "tool",
                        "inputSchema": {"json": fn.get("parameters") or {"type": "object", "properties": {}}},
                    }
                })
        if specs:
            tc_obj: dict[str, Any] = {"tools": specs}
            if tool_choice == "auto":
                tc_obj["toolChoice"] = {"auto": {}}
            elif tool_choice == "required":
                tc_obj["toolChoice"] = {"any": {}}
            elif isinstance(tool_choice, str):
                tc_obj["toolChoice"] = {"tool": {"name": tool_choice}}
            payload["toolConfig"] = tc_obj

    _bedrock_apply_reasoning(payload, model_name, cfg.reasoning_effort, cfg.extra_config)

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"
    _merge_extra_headers(headers, cfg.extra_headers)
    return payload, headers


def _bedrock_json_to_message(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    content_blocks = ((body.get("output") or {}).get("message") or {}).get("content") or []
    texts: list[str] = []
    thinkings: list[str] = []
    thinking_blocks: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    for block in content_blocks:
        if not isinstance(block, dict):
            continue
        if "text" in block and block["text"] is not None:
            texts.append(str(block["text"]))
        elif isinstance(block.get("reasoningContent"), dict):
            rc = block["reasoningContent"]
            rt_obj = rc.get("reasoningText")
            if isinstance(rt_obj, dict):
                rt = str(rt_obj.get("text") or "")
                sig = rt_obj.get("signature")
                if rt:
                    thinkings.append(rt)
                tb: dict[str, Any] = {"type": "thinking", "thinking": rt}
                if sig:
                    tb["signature"] = str(sig)
                thinking_blocks.append(tb)
            if rc.get("redactedContent"):
                thinking_blocks.append({"type": "redacted_thinking", "data": str(rc["redactedContent"])})
        elif isinstance(block.get("toolUse"), dict):
            tu = block["toolUse"]
            calls.append({
                "id": str(tu.get("toolUseId") or ""),
                "type": "function",
                "function": {
                    "name": str(tu.get("name") or ""),
                    "arguments": json.dumps(tu.get("input") or {}, ensure_ascii=False),
                },
            })
    msg: dict[str, Any] = {"role": "assistant", "content": "".join(texts) or None}
    if thinkings:
        msg["reasoning_content"] = "".join(thinkings) or None
    if thinking_blocks:
        msg["thinking_blocks"] = thinking_blocks
    if calls:
        msg["tool_calls"] = calls
    raw_u = body.get("usage")
    usage = None
    if isinstance(raw_u, dict):
        inp = int(raw_u.get("inputTokens") or 0)
        out = int(raw_u.get("outputTokens") or 0)
        tot = int(raw_u.get("totalTokens") or (inp + out))
        usage = {"prompt_tokens": inp, "completion_tokens": out, "total_tokens": tot}
    return msg, usage


def _bedrock_stream_unsupported(lines: Iterator[str]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    raise LLMError("Amazon Bedrock Converse 协议当前仅支持 JSON 响应，不支持 text/event-stream 流式帧")


_PROTOCOL_ADAPTERS: dict[str, tuple[Any, Any, Any]] = {
    "openai-completions": (_completions_request, _assemble_stream, _completions_json_to_message),
    "mistral-conversations": (_completions_request, _assemble_stream, _completions_json_to_message),
    "anthropic-messages": (_anthropic_request, _assemble_anthropic_stream, _anthropic_json_to_message),
    "openai-codex-responses": (_codex_request, _assemble_codex_stream, _codex_json_to_message),
    "openai-responses": (_codex_request, _assemble_codex_stream, _codex_json_to_message),
    "azure-openai-responses": (_codex_request, _assemble_codex_stream, _codex_json_to_message),
    "google-generative-ai": (_google_request, _assemble_google_stream, _google_json_to_message),
    "google-vertex": (_google_request, _assemble_google_stream, _google_json_to_message),
    "bedrock-converse-stream": (_bedrock_request, _bedrock_stream_unsupported, _bedrock_json_to_message),
}


_GOOGLE_PROTOCOLS = frozenset({"google-generative-ai", "google-vertex"})
_CLAUDE_SIG_PROTOCOLS = frozenset({"anthropic-messages", "bedrock-converse-stream"})


def _is_foreign_thinking_sig(tb: dict[str, Any], target_protocol: str) -> bool:
    """判定 thinking_blocks 条目的 signature 是否来自不兼容协议（防 Google ↔ Anthropic/Bedrock 跨协议签名污染）。"""
    sig_proto = tb.get("_ava_sig_protocol")
    if isinstance(sig_proto, str) and sig_proto:
        if target_protocol in _CLAUDE_SIG_PROTOCOLS:
            return sig_proto not in _CLAUDE_SIG_PROTOCOLS
        return sig_proto != target_protocol
    sig_model = tb.get("_ava_sig_model")
    if isinstance(sig_model, str) and sig_model:
        # 兼容仅打过 _ava_sig_model 的旧 Google 帧：非 Claude 模型签名绝不发往 Anthropic / Bedrock
        if target_protocol in _CLAUDE_SIG_PROTOCOLS and "claude" not in sig_model.lower():
            return True
    return False


def _stamp_sig_provenance(msg: dict[str, Any], cfg: LLMConfig, purpose: str | None) -> dict[str, Any]:
    """为响应中的加密思考签名标注来源协议与模型，切模型或跨协议时严格隔离异源签名。"""
    proto = cfg.api_protocol
    if proto not in _GOOGLE_PROTOCOLS and proto not in _CLAUDE_SIG_PROTOCOLS:
        return msg
    model_id = cfg.wire_model_for(purpose)
    if proto in _GOOGLE_PROTOCOLS:
        for tc in msg.get("tool_calls") or []:
            if isinstance(tc, dict) and tc.get("thoughtSignature"):
                tc["_ava_sig_protocol"] = proto
                tc["_ava_sig_model"] = model_id
        for tb in msg.get("thinking_blocks") or []:
            if isinstance(tb, dict) and tb.get("signature"):
                tb["_ava_sig_protocol"] = proto
                tb["_ava_sig_model"] = model_id
        if msg.get("text_thought_signature"):
            msg["_ava_text_sig_protocol"] = proto
            msg["_ava_text_sig_model"] = model_id
        return msg
    for tb in msg.get("thinking_blocks") or []:
        if isinstance(tb, dict) and tb.get("signature"):
            tb["_ava_sig_protocol"] = proto
            tb["_ava_sig_model"] = model_id
    return msg


def _stamp_google_sig_model(msg: dict[str, Any], cfg: LLMConfig, purpose: str | None) -> dict[str, Any]:
    """向后兼容别名：为 Google / Vertex 响应的 thoughtSignature 标注来源协议与模型。"""
    if cfg.api_protocol not in _GOOGLE_PROTOCOLS:
        return msg
    return _stamp_sig_provenance(msg, cfg, purpose)


class _LLMNoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """LLM 请求禁用 3xx 重定向：Python urllib 跟随重定向会原样转发 Authorization / x-api-key 等鉴权头。"""

    def redirect_request(
        self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        raise LLMError(f"LLM 端点拒绝 HTTP {code} 重定向，以防凭据泄露", status_code=code)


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
                raise LLMError(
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


def _refresh_oauth_if_needed(cfg: LLMConfig, *, root: Path | None = None) -> LLMConfig:
    """长回合多次工具循环复用同一 cfg 时，检查 OAuth 凭据到期并自动续期（未过期不发网络请求）。"""
    if not cfg.provider or cfg.auth_type != "oauth" or cfg.credential_source == "env":
        return cfg
    from pipeline.agent import auth

    if not auth.auth_path(root).exists():
        return cfg
    try:
        cred = auth.resolve_provider_credential(cfg.provider, root=root, allow_env=False)
    except auth.AuthError as exc:
        raise LLMError(
            f"认证凭据不可用或续期失败: {exc}（请执行 /login {cfg.provider} 重新登录）",
            retryable=False,
            error_kind="auth",
        ) from exc
    if cred is None:
        return cfg
    new_key = str(cred.get("api_key") or "")
    new_headers = dict(cred.get("extra_headers") or {})
    new_extra = dict(cred.get("extra_config") or {})
    if new_key == cfg.api_key and new_headers == cfg.extra_headers and new_extra == cfg.extra_config:
        return cfg
    return replace(cfg, api_key=new_key, extra_headers=new_headers, extra_config=new_extra)


def resolve_routed_config(
    cfg: LLMConfig,
    target: str,
    *,
    explicit_override: bool = False,
    preserve_models: bool = False,
    is_tier_model: bool = False,
    root: Path | None = None,
) -> LLMConfig:
    """统一的 `<provider>/<wire>` 跨服务商路由解析（供 `model_switch.effective_config` 与 `_resolve_config_for_purpose` 共用）。"""
    if "/" not in target:
        return cfg
    prefix, rest = target.split("/", 1)
    wire = rest.strip()
    if not wire:
        return cfg
    from pipeline.agent import auth

    spec = auth.PROVIDER_MAP.get(prefix)
    if spec is None:
        return cfg

    if not explicit_override:
        if cfg.provider:
            if spec.id == cfg.provider:
                return cfg
            cfg_spec = auth.PROVIDER_MAP.get(cfg.provider)
            if cfg_spec is not None and (
                auth._accepts_slashed_wire_models(cfg_spec) or target in cfg_spec.default_models
            ):
                return cfg
        else:
            base_specs = auth._known_providers_for_base_url(cfg.base_url)
            if base_specs:
                if any(
                    sp.id == spec.id
                    or auth._accepts_slashed_wire_models(sp)
                    or target in sp.default_models
                    for sp in base_specs
                ):
                    return cfg
            elif cfg.credential_source == "env":
                # 未知第三方域名 / 本地 mock + env 密钥：主模型或自带前缀的多厂商中转分档均留在原配置
                if not is_tier_model or "/" in cfg.model:
                    return cfg
        if (
            cfg.credential_source == "env"
            and spec.api_protocol == cfg.api_protocol
            and cfg.api_protocol in auth._EXCLUSIVE_API_PROTOCOLS
        ):
            return cfg

    try:
        resolved = auth.resolve_model_provider(target, root=root)
        if resolved is None and not explicit_override and (cfg.credential_source != "env" or is_tier_model):
            cred = auth.resolve_provider_credential(spec.id, root=root, allow_env=False)
            if cred is not None:
                resolved = (spec.id, wire, cred)
    except auth.AuthError as exc:
        raise LLMError(
            f"认证凭据不可用或续期失败: {exc}（请执行 /login {spec.id} 重新登录）",
            retryable=False,
            error_kind="auth",
        ) from exc
    if resolved is None:
        return cfg
    pid, wire_model, cred = resolved
    return replace(
        cfg,
        base_url=str(cred["base_url"]),
        model=wire_model,
        api_key=str(cred.get("api_key") or ""),
        models=cfg.models if preserve_models else {},
        api_protocol=str(cred.get("api_protocol") or "openai-completions"),
        extra_headers=dict(cred.get("extra_headers") or {}),
        extra_config=dict(cred.get("extra_config") or {}),
        auth_type=cred.get("auth_type"),
        provider=pid,
        credential_source="env" if cred.get("auth_type") == "env" else "auth_match",
    )


def _resolve_config_for_purpose(
    cfg: LLMConfig,
    purpose: str | None,
    *,
    root: Path | None = None,
) -> LLMConfig:
    """发请求前解析当前 purpose 目标模型的 `<provider>/` 路由，并按需续期临期 OAuth 凭据。"""
    target = cfg.model_for(purpose)
    is_tier = purpose is not None and target != cfg.model
    routed = resolve_routed_config(
        cfg,
        target,
        explicit_override=False,
        preserve_models=False,
        is_tier_model=is_tier,
        root=root,
    )
    if routed is cfg:
        return _refresh_oauth_if_needed(cfg, root=root)
    return routed


def chat_complete(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    *,
    config: LLMConfig | None = None,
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
    eff_root = root if root is not None else _REQUEST_ROOT.get()
    cfg = config if config is not None else load_llm_config(eff_root)
    if cfg is None:
        return local_directive_message(scope, "缺少 config/agent.json 或环境变量密钥")
    cfg = _resolve_config_for_purpose(cfg, purpose, root=eff_root)

    wired = _wire_messages(messages, purpose)
    endpoint = cfg.endpoint_for(purpose)
    build_req, parse_stream, parse_json = _PROTOCOL_ADAPTERS.get(
        cfg.api_protocol,
        (_completions_request, _assemble_stream, _completions_json_to_message),
    )
    _LAST_GOOGLE_INCLUDE_THOUGHTS.set(False)
    _LAST_GOOGLE_THOUGHTS_MODEL.set(None)
    root_tok = _REQUEST_ROOT.set(root) if root is not None else None
    try:
        payload, headers = build_req(cfg, wired, tools, purpose, tool_choice)
    finally:
        if root_tok is not None:
            _REQUEST_ROOT.reset(root_tok)

    assert_egress_boundary(endpoint, payload, trusted_texts=egress_trusted)  # 出网前最后一道断言

    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if cfg.api_protocol == "bedrock-converse-stream" and not cfg.api_key:
        headers = _sign_aws_v4(endpoint, body_bytes, headers, cfg.extra_config)

    request = urllib.request.Request(
        endpoint,
        data=body_bytes,
        headers=headers,
        method="POST",
    )
    stream_progressed = False
    try:
        effective = timeout if timeout is not None else cfg.request_timeout_s
        on_req_sent = _ON_REQUEST_SENT.get()
        if on_req_sent is not None:
            on_req_sent({
                "payload_bytes": len(body_bytes),
                "model": cfg.wire_model_for(purpose),
                "effort": cfg.reasoning_effort,
                "timeout_s": effective,
                "has_thought_stream": bool(_LAST_GOOGLE_INCLUDE_THOUGHTS.get())
                or (cfg.api_protocol not in ("google-generative-ai", "google-vertex")),
            })
        with _open_llm_request(request, timeout=effective) as resp:
            resp_headers = getattr(resp, "headers", None)
            ctype = str(resp_headers.get("Content-Type", "") if resp_headers is not None else "").lower()
            if "text/event-stream" in ctype:
                on_resp_hdr = _ON_RESPONSE_HEADERS.get()
                if on_resp_hdr is not None:
                    on_resp_hdr({"is_sse": True})
                set_idle = getattr(resp, "set_stream_timeout", None)
                idle_t = (
                    min(effective, STREAM_CHUNK_IDLE_TIMEOUT_S)
                    if effective is not None and effective > STREAM_CHUNK_IDLE_TIMEOUT_S
                    else None
                )
                tightened = False

                def _tighten_on_progress() -> None:
                    nonlocal tightened, stream_progressed
                    stream_progressed = True
                    if not tightened and set_idle is not None and idle_t is not None:
                        set_idle(idle_t)
                        tightened = True

                progress_tok = _ON_STREAM_PROGRESS.set(_tighten_on_progress)
                try:
                    message, usage = parse_stream(
                        raw.decode("utf-8", errors="replace") for raw in resp
                    )
                finally:
                    _ON_STREAM_PROGRESS.reset(progress_tok)
                _LAST_USAGE.set(usage)
                return _stamp_sig_provenance(message, cfg, purpose)
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw_bytes = exc.read(4096) or b""
        raw_body = raw_bytes.decode("utf-8", errors="replace")
        detail = raw_body[:1024]
        retryable = exc.code in _RETRYABLE_HTTP or exc.code >= 500
        raise LLMError(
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
            kind: ErrorKind = "stream_idle_timeout" if stream_progressed else "ttfb_timeout"
            label = "流中途无响应" if stream_progressed else "等待首包超时"
            raise LLMError(
                f"LLM 请求失败（{label}）: {exc}",
                retryable=True,
                error_kind=kind,
            ) from None
        raise LLMError(f"LLM 请求失败: {exc}", retryable=True, error_kind="network") from None
    except json.JSONDecodeError as exc:
        raise LLMError(f"LLM 响应非 JSON: {exc}", error_kind="malformed") from None

    if not isinstance(body, (dict, list)) or (isinstance(body, dict) is False and cfg.api_protocol not in ("google-generative-ai", "google-vertex")):
        raise LLMError(f"{cfg.api_protocol} 响应不是 JSON 对象")
    msg, usage = parse_json(body)
    _LAST_USAGE.set(usage if isinstance(usage, dict) else None)
    return _stamp_sig_provenance(msg, cfg, purpose)


_ORIG_CHAT_COMPLETE = chat_complete


def _parse_tool_args(raw: Any) -> dict[str, Any]:
    """工具参数是 JSON 字符串；解析失败当空参数（由实现层自己报缺参）。"""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _trace_tool_args(raw: Any, parsed: dict[str, Any]) -> dict[str, Any]:
    """D176：实时 trace 侧保留无法解析为 JSON 对象的原始 arguments（与 protocol._history_calls 同口径）。"""
    if parsed or raw is None or raw == "" or isinstance(raw, dict):
        return parsed
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return parsed
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                return obj
        except (TypeError, ValueError):
            pass
    return {"_raw_arguments": str(raw)}


@dataclass(frozen=True)
class Decision:
    """结构化的人审/放行决定（Spec 9 §4.1）。

    `provenance` 是判重清空规则的唯一依据：只有 `provenance == "human"` 且真的执行了，
    才清空本轮判重表（§2.3 第 5 条）。`feedback` 是协议下自由文本拒绝的回喂内容。
    """

    ok: bool
    reason: str = ""
    provenance: Literal["human", "auto", "card_free", "precheck", "voided"] = "auto"
    feedback: str | None = None
    # D81 §4.4 卡上绑定：只在人在卡上批准时带卡面所依据的状态（如 00-project.md 的 base_sha）；其余路径一律 None
    bind: dict | None = None
    # 本会话同类放行命中的 allow_key（仅 provenance == "session_allow" 时携带，供执行层复核如 chrome origin）
    allow_key: str | None = None


@contextlib.contextmanager
def _stopping(control: LoopControl) -> Iterator[None]:
    """「停止中」（§2.2 状态表）：补合成结果 / 决定收尾期间到达的中断只置标志、不抛。

    这里**只吸收、不放延迟区**：`defer()` 会把异常挡在区内，代价是中止它包住的那段语句，
    合成结果就不齐了（实测：24 个调用只写出 9 条 tool 消息）。真正的临界区是 `commit()`
    自己的延迟区（§2.2 第 3 条的延迟区闭集）——信号落在那里被接住、按吸收标志丢弃，
    循环继续跑下一个。**收尾请求不在区内**：「收尾中」到达的中断照旧要能放弃收尾（TL-9）。
    """
    interrupt = control.interrupt
    if interrupt is None:
        yield
        return
    with interrupt.absorb():  # type: ignore[union-attr]
        yield


@contextlib.contextmanager
def _deferring(control: LoopControl) -> Iterator[None]:
    """正常落史临界区的延迟包装：区内中断延后到退出后再如实抛出（不吞用户停止指令）。

    与 `commit()` 内部 `defer()` 嵌套时，内层退出不立即抛异常，确保 `commit()` 与紧随的
    状态登记（如 `committed_set.add(j)`、`live["call"] = None`）原子完成；退出外层时
    `_depth` 归 0 并按非吸收语义重新抛出 `KeyboardInterrupt`。
    """
    interrupt = control.interrupt
    if interrupt is None:
        yield
        return
    with interrupt.defer():  # type: ignore[union-attr]
        yield


@dataclass
class LoopControl:
    """工具循环的外部控制面（Spec 9 §4.1）。

    `llm.py` 不认识 `session.py`，只认这里的鸭子类型（import 方向固定 session → llm，TG-7）。
    """

    interrupt: Any
    commit: Callable[[dict[str, Any], str], None]
    """唯一提交入口：写盘 → 追加进内存 `messages`（Spec 9 §2.5）。

    实现必须把消息追加进 `run_tool_loop` 收到的**同一个**列表对象，循环直接拿它当上下文。
    """
    review: Callable[[str, dict[str, Any]], Decision]
    post_execute: Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None
    fetch_executor: Callable[[int], dict[str, Any]] | None = None
    on_trace: Callable[[dict[str, Any]], None] | None = None
    on_exec_started: Callable[[str, str], None] | None = None
    critical_tools: frozenset[str] = frozenset()
    compact: Callable[[list[dict[str, Any]], int | None], dict[str, Any] | None] | None = None
    """D62 自动压缩触发点：`(messages, token 读数提示)` → None（没压）/ `{"ok": True, ...}`（已原地压缩）/
    `{"ok": False, "abort": True, "text": …}`（失败，中止回合交人）。读数提示 = 上一次请求的服务商实测
    + 其后新增消息的字数估算；拿不到实测为 None（回调自己回落估算）。"""
    drain_steer: Callable[[], list[dict[str, str]]] | None = None
    """D79 排队消息（照 Pi 的 steering）：取走回合在途期间人发来的消息 `[{id, text}]`。
    只在一批工具结果全部写史之后、下一次请求之前调用（assistant.tool_calls 之后必须先接齐 tool 消息）；
    模型给出最终答复时再调一次，非空则不收工、继续一轮。收尾调用期间不调。None = 没有排队（终端）。"""
    on_steer: Callable[[list[str], str | None], None] | None = None
    """D79：排队消息已写史（送达模型）后的通知：(送达的 id 列表, 被续上的那条答复正文)。
    第二个参数只在「模型已给最终答复、因排队而继续」时非 None——这条答复不再是回合终稿，
    协议层要先把它推上屏，否则人看不到。"""
    on_llm_retry: Callable[[int, int, float, str], None] | None = None
    """D93：模型请求遇可重试错误、即将等待重发时的通知：(第几次重试, 上限, 等几秒, 报错原文)。"""
    on_context_guard: Callable[[str], None] | None = None
    """回合内上下文防爆仓保护生效时的通知：(说明文本)。"""
    on_text_delta: Callable[[str], None] | None = None
    """流式增量正文回调：模型输出可见正文 chunk 时实时推送，不阻塞等到整条回复结束。"""
    on_thinking_delta: Callable[[str], None] | None = None
    """D173：流式增量思考回调：模型输出思考内容 chunk 时实时推送。"""
    stale_paths: Callable[[], frozenset[str]] | None = None
    """D172：动态查询因外部大幅编辑或累计漂移超限而需标脏的规范文件路径集合。"""
    on_tool_committed: Callable[[str, dict[str, Any], dict[str, Any]], None] | None = None
    """D172：真实工具结果在主线程落史后的通知 `(name, args, outcome)`，用于同步工作文件基准快照。"""
    google_thoughts_disabled_models: set[str] | None = None
    """Google 原生协议本会话已熔断降级关闭 includeThoughts 的模型集合（遇 MALFORMED_RESPONSE / 空包自动锁存）。"""
    on_thoughts_degraded: Callable[[str], None] | None = None
    """Google 原生协议运行期自动关闭 includeThoughts 降级重试时的通知回调：(说明文本)。"""
    on_activity: Callable[[dict[str, Any]], None] | None = None
    """统一运行态事件回调（单一权威状态源）：接收含 phase / step / since_ms 及对应条件键的字典。"""


def dedup_key(name: str, args: dict[str, Any]) -> tuple[str, str]:
    """本轮判重键（Spec 9 §2.3 第 5 条）：工具名 + 规范化参数串。

    顶层字符串 `strip()`；**不做 URL 或语义归一**（与 Spec 6 §2.3 同口径）。参数微扰
    （URL 加 `?`、`#`）挡不住，这是裁决时已知并接受的代价（RF-15），由检查点兜底。
    """
    normalized = {
        str(key): (value.strip() if isinstance(value, str) else value)
        for key, value in (args or {}).items()
    }
    return (
        name,
        json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":")),
    )


def _bare_review(
    approve: Callable[[str, dict[str, Any]], bool | tuple[bool, str]] | None,
) -> Callable[[str, dict[str, Any]], Decision]:
    """裸循环的 review：旧 `approve` 适配器（approve 为 None → 直接执行，与改造前相同）。"""

    def review(name: str, args: dict[str, Any]) -> Decision:
        if approve is None:
            return Decision(ok=True, provenance="auto")
        raw = approve(name, args)
        if isinstance(raw, bool):
            if raw:
                return Decision(ok=True, provenance="auto")
            return Decision(ok=False, provenance="human", reason="人类拒绝执行该工具调用")
        ok, reason = raw
        if ok:
            return Decision(ok=True, provenance="auto")
        return Decision(
            ok=False, provenance="human", reason=reason or "人类拒绝执行该工具调用"
        )

    return review


def _tool_message(call: dict[str, Any], outcome: dict[str, Any]) -> dict[str, Any]:
    """工具结果进会话的唯一序列化点。受限字样先脱敏（D52）：作业输出常带
    `…/03-audio/manifest.json` 这类路径，不脱敏的话下一次请求整轮被出网断言拦下回滚。
    人看的工具帧走 `_trace`，是原始结果；assistant 的 tool_calls 参数不脱敏（双保险，ADR-0026）。
    D90：view_image 结果里的私有图片键不进正文，挪到消息内部键上（附图在请求时投影）。
    """
    outcome, image = vision.split_outcome(outcome)
    message: dict[str, Any] = {
        "role": "tool",
        "tool_call_id": str(call.get("id", "")),
        "content": scrub_restricted(json.dumps(outcome, ensure_ascii=False)),
    }
    if image is not None:
        message[_IMAGE_KEY] = {**image, "path": str((outcome.get("result") or {}).get("path", ""))}
    return message


def _reject_outcome(decision: Decision) -> dict[str, Any]:
    """被拒时的合成工具结果（M15b：拒因**具体**回喂，不是一句固定文案）。

    预检拦截（`provenance == "precheck"`）额外标记 `precheck=True`，让会话层与桌面端将其归类为
    中性状态「预检拦截」，与真实运行期崩溃及人类拒绝明确区分。
    """
    if decision.feedback:
        return {"ok": False, "error": f"人类拒绝执行该工具调用：{decision.feedback}"}
    out: dict[str, Any] = {"ok": False, "error": decision.reason or "人类拒绝执行该工具调用"}
    if decision.provenance == "precheck":
        out["precheck"] = True
    return out


# D174 / D175：防重拦截报文统一前缀（供 session.is_duplicate_tool_result 在历史回放中识别，严守 S9-R1）
DUPLICATE_ERROR_PREFIX = "重复调用："
# D176：人类审批卡拒绝的统一错误前缀（供 session.is_human_rejected_tool_result 识别并对齐「已拒绝」状态词，不改模型看到的 JSON）
HUMAN_REJECT_ERROR_PREFIX = "人类拒绝执行该工具调用"

# D175：同一去重周期内单个 dedup_key 因本回合上下文老化最多释放的次数（初读 + 最多 2 次重读 = 3 次执行）。
# D166 已取消交互会话 50 轮检查点：若单条超大结果触发 keep_recent_batches=0 自环，或两条大结果在 k=1 下交替老化乒乓，
# 无上限会演变为无限原地死循环；上限 2 次兼顾长调研回合的合法重读与自动止损（人批 / write_episode_file 成功后清零）。
MAX_AGED_DEDUP_RELEASES = 2


def _duplicate_outcome(name: str, *, aged_exhausted: bool = False) -> dict[str, Any]:
    if aged_exhausted:
        hint = (
            "请改用切片/检索参数（如 segments / start_line-end_line / query）缩小单次读取体积，或换一条路基于已有信息作答。"
            if name == "read_artifact"
            else "请缩小单次查询/读取范围、换一条路，或基于已有信息作答。"
        )
        return {
            "ok": False,
            "error": (
                f"{DUPLICATE_ERROR_PREFIX}本轮内相同参数的 {name} 结果多次因上下文超限被老化移出，"
                f"不再重复拉取同一份超大结果。{hint}"
            ),
        }
    return {
        "ok": False,
        "error": (
            f"{DUPLICATE_ERROR_PREFIX}本轮已用完全相同的参数调用过 {name}（上次结果见上文）。"
            "换一条路，或基于已有信息作答。"
        ),
    }


def _trace(
    control: LoopControl,
    index: int,
    name: str,
    args: dict[str, Any],
    *,
    content: Any = None,
    duplicate: bool = False,
    human_rejected: bool = False,
) -> None:
    """工具帧轨迹（§3.1 的 `tool`）：start 在每次调用之前，end 在结果提交之前。

    `summary`/`ok`/`observation` 的判定在 session 侧做一次（core 只做一次），这里只给原始材料。
    """
    if control.on_trace is None:
        return
    frame: dict[str, Any] = {"index": index, "name": name, "duplicate": duplicate}
    if human_rejected:
        frame["human_rejected"] = True
    if content is None:
        frame["phase"] = "start"
        frame["args"] = args
    else:
        frame["phase"] = "end"
        frame["content"] = content
    control.on_trace(frame)


def _loop_result(
    convo: list[dict[str, Any]],
    *,
    final: dict[str, Any] | None = None,
    local_note: str | None = None,
    stopped: str,
    rollback: bool = False,
    llm_calls: int = 0,
    tool_calls_made: int = 0,
    tool_executions: int = 0,
    duplicates_rejected: int = 0,
    checkpoints: int = 0,
    wrapup: str = "none",
    error: str | None = None,
    prompt_chars: int = 0,
    elapsed_s: float = 0.0,
    lookups: dict[str, int] | None = None,
    prompt_tokens: int | None = None,
    cached_tokens: int | None = None,
    thoughts_tokens: int | None = None,
    compaction: dict[str, Any] | None = None,
    llm_retries: int = 0,
    final_step: int | None = None,
) -> dict[str, Any]:
    """返回契约（Spec 9 §3.4）。`iterations` 保留旧键名 = `llm_calls`。

    D62：本回合压缩过时 `rollback` 照报——回滚到哪由会话层决定（最近一次压缩点，spec §九 偏离 10）。
    """
    comp = compaction or {}
    return {
        "messages": convo,
        "final": final,
        "local_note": local_note,
        "stopped": stopped,
        "rollback": rollback,
        "iterations": llm_calls,
        "llm_calls": llm_calls,
        "final_step": llm_calls if final_step is None else final_step,
        "tool_calls_made": tool_calls_made,
        "tool_executions": tool_executions,
        "duplicates_rejected": duplicates_rejected,
        "checkpoints": checkpoints,
        "wrapup": wrapup,
        "error": error,
        "prompt_chars": prompt_chars,
        "elapsed_s": elapsed_s,
        "lookups": dict(lookups) if lookups else _zero_lookups(),
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "thoughts_tokens": thoughts_tokens,
        "compacted": bool(comp.get("compacted")),
        "tokens_before": comp.get("tokens_before"),   # 本回合第一次压缩前（峰值）
        "tokens_after": comp.get("tokens_after"),     # 本回合最后一次压缩后
        "llm_retries": llm_retries,                   # D93：本回合模型请求自动重试的次数
    }


def _usage_int(usage: dict[str, Any] | None, key: str) -> int | None:
    """`usage[key]` 是非负整数才收（bool 不算整数）；其余一律 None。"""
    v = usage.get(key) if usage else None
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _prompt_tokens_of(usage: dict[str, Any] | None) -> int | None:
    """`usage.prompt_tokens` 是非负整数才收（bool 不算整数）；其余一律 None。"""
    return _usage_int(usage, "prompt_tokens")


def _zero_lookups() -> dict[str, int]:
    return {k: 0 for k in LOOKUP_KINDS}


# ---- 回合内上下文防爆仓护栏 ----

# 与 compact.py DEFAULT_WORKING_SOFT_RATIO / HARD_RATIO 同口径（小窗沿用 75%/95%，大窗受 180k/280k 有效工作上限封顶）
INTRA_TURN_AGE_RATIO = 0.75
INTRA_TURN_HARD_RATIO = 0.95
_EST_TOKENS_PER_IMAGE = 2_000

# Layer 4 大载荷首包超时护栏（2026-12-05 春物事故实证：1.12 MB 载荷连续 3×300s 首包超时空转 17 分钟）：
# 载荷超过 200 KB（或 10 万字符）且首包 0 字节超时时，绝不原样盲重发 3 次，最多减重重试 1 次（须实测减重 ≥20%），
# 否则立即诚实失败；触发超时/溢出后的收尾调用强制 k=0 瘦身 + 单次上限 90 s + 0 重试，封堵二次卡死。
TIMEOUT_SLIM_BYTES = 200_000
TIMEOUT_SLIM_CHARS = 100_000
TIMEOUT_SLIM_MIN_REDUCTION_RATIO = 0.20
WRAPUP_SLIM_TIMEOUT_S = 90.0

_CONTEXT_OVERFLOW_RE = re.compile(
    r"(?:"
    r"input token count exceeds the maximum"
    r"|exceeds the maximum number of tokens"
    r"|maximum context length"
    r"|context_length_exceeded"
    r"|exceeded(?: [\w.-]+)? (?:model )?token limit"
    r"|prompt is too long"
    r"|input is too long"
    r"|request too large.*token"
    r"|too many tokens"
    r"|context window.*exceed"
    r"|exceeds?(?: the)?(?: model'?s?)? context window"
    r"|request_too_large"
    r"|payload size exceeds"
    r")",
    re.IGNORECASE,
)

_RATE_LIMIT_RE = re.compile(
    r"(?:HTTP\s+429\b|tokens?\s+per\s+min(?:ute)?\b|\bTPM\b|rate[ _-]?limit)",
    re.IGNORECASE,
)


def is_context_overflow_error(exc: BaseException) -> bool:
    """判断服务商错误是否属于输入上下文超出模型上限（排除 HTTP 429 / TPM 限流）。"""
    if isinstance(exc, LLMError) and exc.status_code == 429:
        return False
    text = (
        f"{exc}\n{exc.raw_detail}"
        if isinstance(exc, LLMError) and exc.raw_detail
        else str(exc)
    )
    if _RATE_LIMIT_RE.search(text):
        return False
    return bool(_CONTEXT_OVERFLOW_RE.search(text))


def _known_model_window(cfg: LLMConfig, purpose: str, root: Path | None) -> int | None:
    """查 `config/agent/compact.json` 里该模型的可靠窗口；未知或配置异常返回 None（不猜窗口）。"""
    try:
        table = load_compact_config(root)
    except CompactConfigError:
        return None
    window = table.window_for(cfg.model_for(purpose))
    return window.reliable if window is not None else None


def _working_budget_for_loop(cfg: LLMConfig, purpose: str, root: Path | None) -> tuple[int | None, WorkingBudget]:
    """同时取模型可靠窗口与有效工作预算（未知窗口或配置异常时仍启用默认 UTF-8 字节护栏）。"""
    try:
        table = load_compact_config(root)
    except CompactConfigError:
        table = CompactConfig()
    model_name = cfg.model_for(purpose)
    w = table.window_for(model_name)
    return (w.reliable if w is not None else None), table.working_budget_for(model_name)


def run_tool_loop(
    messages: list[dict[str, Any]],
    *,
    ctx: ToolContext | None = None,
    scope: str = "creative",
    config: LLMConfig | None = None,
    root: Path | None = None,
    approve: Callable[[str, dict[str, Any]], bool | tuple[bool, str]] | None = None,
    control: LoopControl | None = None,
    egress_trusted: Sequence[str] = (),
) -> dict[str, Any]:
    """多轮 tool_calls 状态机（Spec 9 §2.3、§4.7）。**没有固定轮数上限。**

    交互会话防失控两层：人中断、本轮判重（检查点弹窗已按 D166 人裁决取消）；
    `control is None` 的裸循环另有 `BARE_LOOP_CAP` 硬上限——没通道可问、没判重，到点直接停。
    任何非正常停止都先做一次 `tool_choice:"none"` 的无工具收尾（除非本轮一条回复都没拿到，
    或本轮被出网断言拒绝——那时收尾没有意义，直接回滚）。

    `control is None` 时是**裸循环**（仅测试与兼容用途，生产调用点必须传 `control`，TG-6）：
    不装中断处理器、不判重、有 `BARE_LOOP_CAP` 硬上限、`review` 是旧 `approve` 的适配器。
    「没有人审通道就拒绝运行」由内核（`AgentSession`）执行，不在这里（TK-5）。
    """
    context = ctx or ToolContext(scope=scope, root=root)
    # root 未显式给定时用 ctx 的（会话绑定的仓库根），否则 ctx.root 会被静默忽略
    effective_root = root if root is not None else context.root
    cfg = config if config is not None else load_llm_config(effective_root)

    if cfg is None:
        final = local_directive_message(context.scope, "缺少 config/agent.json 或环境变量密钥")
        return _loop_result(list(messages), final=final, stopped="degraded")

    tools = build_tool_schemas(effective_root)
    # 同一次工具循环的所有迭代用同一档（Spec 7 §2.7 决策 7a）
    purpose = purpose_for_scope(context.scope)

    bare = control is None
    # 裸循环照旧复制（调用方随后 clear+extend，与改造前一致）；有 control 时用**调用方的那个
    # 列表对象**：commit 的契约就是「写盘 → 追加进内存 messages」（Spec 9 §2.5）。
    convo = list(messages) if bare else messages
    if bare:
        control = LoopControl(
            interrupt=None,
            commit=lambda message, origin: convo.append(message),
            review=_bare_review(approve),
            critical_tools=frozenset(),
        )

    # D175：dedup 键 → 当前活跃已提交工具消息在 convo 中的下标（预登记 / 被拒为 None，确保拒绝不因老化放行）
    dedup: dict[tuple[str, str], int | None] = {}
    dedup_index_to_entry: dict[int, tuple[tuple[str, str], dict[str, Any]]] = {}
    aged_releases: dict[tuple[str, str], int] = {}
    aged_exhausted: set[tuple[str, str]] = set()
    turn_tally: dict[str, int] = {}   # 本轮调用名 → 次数（本地说明用，§2.3 第 4 条）
    llm_calls = tool_calls_made = tool_executions = duplicates_rejected = checkpoints = 0
    llm_retries = 0  # D93：本回合自动重试次数（跨请求累计）
    replies_since_cp = execs_since_cp = 0
    prompt_chars = 0
    sent_message_chars = 0
    sent_message_bytes = 0
    sent_wire_bytes = 0
    loop_spill_tag = f"{(context.session_id or 'turn')[:12]}-{secrets.token_hex(3)}"
    prompt_tokens: int | None = None  # D56：本回合最后一次请求的输入 token（服务商给的）；拿不到为 None
    cached_tokens: int | None = None  # 最近一次请求的缓存命中输入 token（Google cachedContentTokenCount 等）
    thoughts_tokens: int | None = None  # 本回合累计思考 token（Google thoughtsTokenCount 等；各步非空累加）
    # D62：触发读数提示的基准——最近一次请求时的实测 token、当时历史长度、完整消息字符数与附图数
    usage_anchor: tuple[int, int, int, int] | None = None
    model_window, working_budget = _working_budget_for_loop(cfg, purpose, effective_root)
    max_pinned_chars = pinned_budget_chars(model_window)
    # 单调老化水位：记录本回合内已老化为占位的 convo 消息下标。已老化下标不会复活，
    # 且未再次越过 safe_tokens 前不再改写新批次，避免每轮重写上一批击穿 KV Cache。
    intra_turn_aged_indices: set[int] = set()
    # D172：回合内一旦因上下文接近上限或 400 超限释放了跨回合保鲜主稿件，则本回合单调不再复活。
    pin_released = False
    proactive_notified = False
    proactive_hard_notified = False
    disabled_thoughts_models: set[str] = (
        control.google_thoughts_disabled_models  # type: ignore[union-attr]
        if control.google_thoughts_disabled_models is not None  # type: ignore[union-attr]
        else set()
    )
    step_seq = 0
    current_step = 0
    active_tools: dict[int, dict[str, Any]] = {}

    def _emit_activity(phase: str, *, step: int | None = None, **fields: Any) -> None:
        if control.on_activity is None:  # type: ignore[union-attr]
            return
        control.on_activity({  # type: ignore[union-attr]
            "phase": phase,
            "step": current_step if step is None else step,
            "since_ms": int(time.time() * 1000),
            **fields,
        })

    def _tool_activity_summary(name: str, args: dict[str, Any]) -> str:
        for key in ("description", "path", "filename", "url", "query", "command", "anime"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                s = " ".join(val.split())
                return s[:60] + ("…" if len(s) > 60 else "")
        return name

    def _emit_tools_activity() -> None:
        if active_tools:
            _emit_activity("tools", active=[active_tools[k] for k in sorted(active_tools)])
    comp: dict[str, Any] = {"compacted": False, "tokens_before": None, "tokens_after": None}
    lookups = _zero_lookups()  # D48 ①：本回合实际执行的查证调用，按类计数
    started = time.monotonic()
    # 中断落点（Spec 9 §2.2 第 4 条的表）：handler 据此决定补哪一条合成结果。
    live: dict[str, Any] = {
        "calls": [], "index": 0, "call": None, "stage": None, "outcome": None, "name": "",
        "args": {}, "parallel": None, "rest_from": None,
    }

    def _active_pin_paths() -> frozenset[str]:
        if pin_released:
            return frozenset()
        p = active_script_path(context.episode_dir)
        return frozenset({str(p)}) if p is not None else frozenset()

    def _current_stale_paths() -> frozenset[str]:
        if control.stale_paths is None:  # type: ignore[union-attr]
            return frozenset()
        return frozenset(control.stale_paths())  # type: ignore[union-attr]

    def _base_aged(msgs: list[dict[str, Any]], *, allow_pin: bool = True) -> list[dict[str, Any]]:
        aged = age_tool_results(
            msgs,
            pin_latest_paths=_active_pin_paths() if allow_pin else frozenset(),
            stale_paths=_current_stale_paths(),
            max_pinned_chars=max_pinned_chars,
        )
        if intra_turn_aged_indices:
            aged = age_tool_results_at_indices(aged, intra_turn_aged_indices)
        # D106：请求期确定性出处加签（仅早于本轮边界的已结束回合，保 KV Cache 单调稳定、不改 session.jsonl）
        aged = annotate_assistant_provenance(msgs, aged_messages=aged, exempt_last_turn=True)
        return aged

    def _clear_dedup() -> None:
        dedup.clear()
        dedup_index_to_entry.clear()
        aged_releases.clear()
        aged_exhausted.clear()

    def _reconcile_dedup_after_compaction() -> None:
        """D175：回合内自动压缩原地改写 convo 后，重置老化重读配额、重映射保留在 tail 的只读下标并释放已压进摘要的键。"""
        # 压缩已重置上下文水位：无论之前老化过 1–2 次还是已耗尽配额，均统一清零重读计数
        aged_releases.clear()
        aged_exhausted.clear()
        if not dedup_index_to_entry:
            return
        msg_id_to_idx: dict[int, int] = {}
        call_id_to_idx: dict[str, int] = {}
        for new_idx, m in enumerate(convo):
            if isinstance(m, dict) and m.get("role") == "tool":
                msg_id_to_idx[id(m)] = new_idx
                cid = str(m.get("tool_call_id") or "")
                if cid:
                    call_id_to_idx[cid] = new_idx
        remapped: dict[int, tuple[tuple[str, str], dict[str, Any]]] = {}
        surviving_latest: dict[tuple[str, str], int] = {}
        tracked_keys: set[tuple[str, str]] = set()
        for _old_idx, (key, msg_obj) in sorted(dedup_index_to_entry.items()):
            tracked_keys.add(key)
            new_idx = msg_id_to_idx.get(id(msg_obj))
            if new_idx is None:
                cid = str(msg_obj.get("tool_call_id") or "")
                if cid:
                    new_idx = call_id_to_idx.get(cid)
            if new_idx is not None:
                remapped[new_idx] = (key, convo[new_idx])
                surviving_latest[key] = new_idx
        for key, new_idx in surviving_latest.items():
            # 调用前已清空 intra_turn_aged_indices：留在 tail 的只读消息在下轮以完整原文重现，恢复 dedup 保护；
            # 若该键后续已被人拒（dedup[key] is None），保留 None 哨兵不降级。
            if key not in dedup or dedup[key] is not None:
                dedup[key] = new_idx
        for key in tracked_keys - set(surviving_latest):
            if dedup.get(key) is not None:
                dedup.pop(key, None)
        dedup_index_to_entry.clear()
        dedup_index_to_entry.update(remapped)

    def _commit_tool(
        call: dict[str, Any],
        name: str,
        args: dict[str, Any],
        outcome: dict[str, Any],
        *,
        raw_outcome: dict[str, Any] | None = None,
    ) -> None:
        msg = _tool_message(call, outcome)
        control.commit(msg, "tool")  # type: ignore[union-attr]
        if (
            not bare
            and convo
            and isinstance(convo[-1], dict)
            and convo[-1].get("role") == "tool"
            and convo[-1].get("tool_call_id") == msg.get("tool_call_id")
        ):
            key = dedup_key(name, args)
            # 仅对无副作用只读工具（fail-closed，与 session.py 同口径）登记老化/压缩可释放映射；
            # bash / run_pipeline / fact_add / write_* 等有副作用工具保持 dedup[key]=None，兑现 aging.py 禁止重放契约。
            if key in dedup and TOOL_SCHEMAS.get(name, {}).get("side_effect") is False:
                res_obj = outcome.get("result") if isinstance(outcome, dict) else None
                # 批溢出裁剪且无落盘路径（如 idea 无目录可落）时释放 dedup，避免按 hint 单独重调该只读工具撞判重死锁
                if isinstance(res_obj, dict) and res_obj.get("spilled") and not res_obj.get("spill_path"):
                    dedup.pop(key, None)
                else:
                    idx = len(convo) - 1
                    dedup_index_to_entry[idx] = (key, convo[idx])
                    dedup[key] = idx
        if control.on_tool_committed is not None:  # type: ignore[union-attr]
            # 传递未 spill 前的原始 outcome，防止批溢出剥离 result.argv / result.ok 破坏云端会话授权与撤销
            control.on_tool_committed(  # type: ignore[union-attr]
                name, args, raw_outcome if raw_outcome is not None else outcome
            )

    def _record_aged_indices(base: list[dict[str, Any]], cand: list[dict[str, Any]]) -> None:
        boundary = _last_turn_boundary(base)
        for idx, (old_m, new_m) in enumerate(zip(base, cand)):
            if boundary is not None and idx <= boundary:
                continue
            if old_m is not new_m and isinstance(new_m, dict) and new_m.get("role") == "tool":
                if idx in intra_turn_aged_indices:
                    continue
                intra_turn_aged_indices.add(idx)
                # 保留 dedup_index_to_entry 中的只读消息引用至 _clear_dedup 或压缩对账，
                # 以便压缩保留在 tail 的已老化消息复活完整原文时能准确恢复 dedup 保护。
                entry = dedup_index_to_entry.get(idx)
                if entry is not None:
                    key = entry[0]
                    if dedup.get(key) == idx:
                        count = aged_releases.get(key, 0)
                        if count < MAX_AGED_DEDUP_RELEASES:
                            aged_releases[key] = count + 1
                            dedup.pop(key, None)
                        else:
                            # 同一参数经老化已重读满上限仍超限：留在 dedup 防死循环，并切换为诚实超限文案
                            aged_exhausted.add(key)

    def _estimate_projected_tokens(aged: list[dict[str, Any]]) -> int:
        cur_images = vision.count_turn_images(aged)
        if usage_anchor is not None and usage_anchor[1] <= len(aged):
            anchor_tokens, anchor_len, anchor_chars, anchor_images = usage_anchor
            prefix_chars = sum(message_chars(m) for m in aged[:anchor_len])
            delta_img_tokens = max(0, cur_images - anchor_images) * _EST_TOKENS_PER_IMAGE
            if prefix_chars == anchor_chars:
                return anchor_tokens + estimate_tokens(aged[anchor_len:]) + delta_img_tokens
            # 前缀因较早批老化或释放跨回合保鲜主稿件而缩水：
            # 1) 固定图像预算（anchor_img_est）不随文本缩水，防止带图会话 unpin 文本后把真实图像 token 一并缩没（R2-P1-2）；
            # 2) 若扣除图像后仍存在非文本开销（如 Schema），保留开销叠加全文估算；
            # 3) 常规文本按前缀缩水比例缩放文本部分，防止释放大文本后口径从实测跳回 CHARS_PER_TOKEN=1.0
            #    导致 projected 反向暴涨误砍本回合最新批次（P0-5）。
            anchor_img_est = min(anchor_tokens, min(cur_images, anchor_images) * _EST_TOKENS_PER_IMAGE)
            anchor_text_est = anchor_tokens - anchor_img_est
            non_text_overhead = max(0, anchor_text_est - math.ceil(anchor_chars / CHARS_PER_TOKEN))
            full_est = estimate_tokens(aged) + anchor_img_est + non_text_overhead + delta_img_tokens
            if non_text_overhead == 0 and anchor_chars > 0 and prefix_chars < anchor_chars:
                scaled_prefix = anchor_img_est + math.ceil(anchor_text_est * (prefix_chars / anchor_chars))
                scaled_est = scaled_prefix + estimate_tokens(aged[anchor_len:]) + delta_img_tokens
                return min(full_est, scaled_est)
            return full_est
        return estimate_tokens(aged) + cur_images * _EST_TOKENS_PER_IMAGE

    def _project_messages(force_keep_batches: int | None = None) -> list[dict[str, Any]]:
        nonlocal pin_released, proactive_notified, proactive_hard_notified
        if force_keep_batches is not None:
            # 紧急降重或超限收尾：优先释放跨回合保鲜主稿件，再老化本回合工具批
            pin_released = True
            base = _base_aged(convo, allow_pin=False)
            cand, n_forced = age_current_turn_tool_results(
                base, keep_recent_batches=force_keep_batches, target_chars=None
            )
            if n_forced > 0:
                _record_aged_indices(base, cand)
            return cand

        aged = _base_aged(convo, allow_pin=True)
        projected = _estimate_projected_tokens(aged)
        aged_bytes = messages_utf8_bytes(aged)

        def _is_over_soft() -> bool:
            tok_over = working_budget.soft_tokens is not None and projected > working_budget.soft_tokens
            return tok_over or aged_bytes > working_budget.soft_bytes

        def _is_over_hard() -> bool:
            tok_over = working_budget.hard_tokens is not None and projected > working_budget.hard_tokens
            return tok_over or aged_bytes > working_budget.hard_bytes

        def _try_micro_age_to_low() -> int:
            nonlocal aged, projected, aged_bytes, proactive_notified
            aged_chars = sum(message_chars(m) for m in aged)
            target_chars: int | None = None
            if working_budget.low_tokens is not None and projected > working_budget.low_tokens:
                excess_chars = math.ceil((projected - working_budget.low_tokens) * CHARS_PER_TOKEN)
                target_chars = max(0, aged_chars - excess_chars)
            target_bytes: int | None = (
                working_budget.low_bytes if aged_bytes > working_budget.low_bytes else None
            )
            cand, n_aged = age_current_turn_tool_results(
                aged,
                keep_recent_batches=1,
                target_chars=target_chars,
                target_bytes=target_bytes,
                pin_latest_paths=_active_pin_paths(),
                stale_paths=_current_stale_paths(),
                max_pinned_chars=max_pinned_chars,
            )
            if n_aged > 0:
                _record_aged_indices(aged, cand)
                aged = cand
                projected = _estimate_projected_tokens(aged)
                aged_bytes = messages_utf8_bytes(aged)
                if not proactive_notified:
                    proactive_notified = True
                    if control.on_context_guard is not None:  # type: ignore[union-attr]
                        control.on_context_guard(  # type: ignore[union-attr]
                            f"本回合上下文超过有效工作预算，已将较早的 {n_aged} 条大体积工具结果"
                            "老化为结构化占位以保低延迟与前缀缓存（原文仍保留在会话与本地留档中）。"
                        )
            return n_aged

        # Layer 3 迟滞微老化：越过 High 水位时先老化较早调研批次降至 Low 水位（尽量保住活跃主稿件与最新 1 批）
        if _is_over_soft():
            _try_micro_age_to_low()
            if _is_over_soft() and not pin_released and _active_pin_paths():
                cand_unpinned = _base_aged(convo, allow_pin=False)
                if sum(message_chars(m) for m in cand_unpinned) < sum(message_chars(m) for m in aged):
                    pin_released = True
                    aged = cand_unpinned
                    projected = _estimate_projected_tokens(aged)
                    aged_bytes = messages_utf8_bytes(aged)
                    if _is_over_soft():
                        _try_micro_age_to_low()

        # 硬水位兜底：越过 Hard token / byte 线才允许老化最新 1 批（k=0）
        if _is_over_hard():
            if not pin_released and _active_pin_paths():
                cand_unpinned = _base_aged(convo, allow_pin=False)
                if sum(message_chars(m) for m in cand_unpinned) < sum(message_chars(m) for m in aged):
                    pin_released = True
                    aged = cand_unpinned
                    projected = _estimate_projected_tokens(aged)
                    aged_bytes = messages_utf8_bytes(aged)
            if _is_over_hard():
                aged_chars = sum(message_chars(m) for m in aged)
                target_chars_h: int | None = None
                if working_budget.hard_tokens is not None and projected > working_budget.hard_tokens:
                    excess_chars = math.ceil((projected - working_budget.hard_tokens) * CHARS_PER_TOKEN)
                    target_chars_h = max(0, aged_chars - excess_chars)
                target_bytes_h: int | None = (
                    working_budget.hard_bytes if aged_bytes > working_budget.hard_bytes else None
                )
                cand0, n0 = age_current_turn_tool_results(
                    aged,
                    keep_recent_batches=0,
                    target_chars=target_chars_h,
                    target_bytes=target_bytes_h,
                    pin_latest_paths=_active_pin_paths(),
                    stale_paths=_current_stale_paths(),
                    max_pinned_chars=max_pinned_chars,
                )
                if n0 > 0 and sum(message_chars(m) for m in cand0) < aged_chars:
                    _record_aged_indices(aged, cand0)
                    aged = cand0
                    if not proactive_hard_notified:
                        proactive_hard_notified = True
                        if control.on_context_guard is not None:  # type: ignore[union-attr]
                            control.on_context_guard(  # type: ignore[union-attr]
                                f"本回合上下文已逼近工作硬上限，已将本回合含最新批次在内的 {n0} 条大体积工具结果"
                                "按占位发送以防超限或超时（原文仍保留在会话与本地留档中）。"
                            )
        return aged

    def _chat(
        tool_choice: str | None = None,
        *,
        overflow_wrapup: bool = False,
        timeout_override: float | None = None,
        max_retries_override: int | None = None,
        wrapup_reason: str | None = None,
    ) -> dict[str, Any]:
        """一次模型请求；遇 Google 思维流异常自动降级、遇 400 超限逐级老化、遇大载荷首包超时最多减重重试 1 次。

        等待用 `_sleep`：人点停止 → SIGINT 打断等待 → KeyboardInterrupt 走调用方现有的中断落点。
        """
        nonlocal llm_retries, pin_released, step_seq
        step_seq += 1
        attempt = 0
        max_retries = LLM_MAX_RETRIES if max_retries_override is None else max_retries_override
        local_keep: int | None = 0 if overflow_wrapup else None
        timeout_slim_used = False
        while True:
            try:
                return _chat_once(
                    tool_choice,
                    force_keep_batches=local_keep,
                    timeout_override=timeout_override,
                    wrapup_reason=wrapup_reason,
                )
            except LLMError as exc:
                if _LAST_GOOGLE_INCLUDE_THOUGHTS.get() and exc.error_kind in (
                    "malformed",
                    "empty_response",
                ):
                    degraded_model = _LAST_GOOGLE_THOUGHTS_MODEL.get() or cfg.wire_model_for(purpose)
                    if degraded_model not in disabled_thoughts_models:
                        disabled_thoughts_models.add(degraded_model)
                        disabled_thoughts_models.add(cfg.wire_model_for(purpose))
                        if max_retries <= 0:
                            # 0 重试模式（如 slim wrapup）仅登记熔断不再重发，守住收尾超时预算
                            raise
                        msg = (
                            "当前模型开启思维流后返回异常空包，已自动关闭实时思维流并重试"
                            "（不影响思考本身）。"
                        )
                        _emit_activity(
                            "retrying",
                            attempt=1,
                            max_attempts=1,
                            delay_s=0,
                            reason=str(exc),
                            action="no_thoughts_retry",
                        )
                        if control.on_thoughts_degraded is not None:  # type: ignore[union-attr]
                            control.on_thoughts_degraded(msg)  # type: ignore[union-attr]
                        elif control.on_context_guard is not None:  # type: ignore[union-attr]
                            control.on_context_guard(msg)  # type: ignore[union-attr]
                        continue
                if is_context_overflow_error(exc):
                    if not pin_released and _active_pin_paths():
                        unpinned = _base_aged(convo, allow_pin=False)
                        if sum(message_chars(m) for m in unpinned) < sent_message_chars:
                            pin_released = True
                            _emit_activity(
                                "retrying",
                                attempt=1,
                                max_attempts=1,
                                delay_s=0,
                                reason=str(exc),
                                action="aged_retry",
                            )
                            if control.on_context_guard is not None:  # type: ignore[union-attr]
                                control.on_context_guard(  # type: ignore[union-attr]
                                    "请求超出模型上下文上限，已先释放跨回合保鲜的工作稿件占位并自动重试"
                                    "（原文仍保留在本地）。"
                                )
                            continue
                    candidates: tuple[int, ...] = (
                        (1, 0) if local_keep is None else ((0,) if local_keep > 0 else ())
                    )
                    switched = False
                    base_aged = _base_aged(convo, allow_pin=False)
                    for k in candidates:
                        cand_aged, _ = age_current_turn_tool_results(
                            base_aged, keep_recent_batches=k, target_chars=None
                        )
                        cand_chars = sum(message_chars(m) for m in cand_aged)
                        if cand_chars < sent_message_chars:
                            pin_released = True
                            local_keep = k
                            _record_aged_indices(base_aged, cand_aged)
                            _emit_activity(
                                "retrying",
                                attempt=1,
                                max_attempts=1,
                                delay_s=0,
                                reason=str(exc),
                                action="aged_retry",
                            )
                            if control.on_context_guard is not None:  # type: ignore[union-attr]
                                mode_label = "较早轮次" if k == 1 else "本回合全部"
                                control.on_context_guard(  # type: ignore[union-attr]
                                    f"请求超出模型上下文上限，已将{mode_label}大体积工具结果老化为摘要占位并自动重试"
                                    "（原文仍保留在本地）。"
                                )
                            switched = True
                            break
                    if switched:
                        continue
                    raise
                if not exc.retryable:
                    raise
                # Layer 4：大载荷首包超时（ttfb_timeout）按真实出线字节（含附图与 tools schema）判定，
                # 不再原样盲重发 3 次，最多减重重试 1 次（须实测减重 ≥20%），否则诚实快失败
                effective_wire_bytes = max(sent_wire_bytes, sent_message_bytes)
                if exc.error_kind == "ttfb_timeout" and (
                    timeout_slim_used
                    or effective_wire_bytes > TIMEOUT_SLIM_BYTES
                    or sent_message_chars > TIMEOUT_SLIM_CHARS
                ):
                    if max_retries <= 0:
                        raise
                    kb_now = max(1, effective_wire_bytes // 1024)
                    if not timeout_slim_used:
                        base_unpinned = _base_aged(convo, allow_pin=False)
                        slim_candidates: list[tuple[int | None, list[dict[str, Any]]]] = []
                        if not pin_released and _active_pin_paths():
                            slim_candidates.append((local_keep, base_unpinned))
                        for k in (
                            (1, 0) if local_keep is None else ((0,) if local_keep > 0 else ())
                        ):
                            cand_k, _ = age_current_turn_tool_results(
                                base_unpinned, keep_recent_batches=k, target_chars=None
                            )
                            slim_candidates.append((k, cand_k))
                        chosen: tuple[int | None, list[dict[str, Any]], int, float] | None = None
                        non_text_wire_bytes = max(0, effective_wire_bytes - sent_message_bytes)
                        for k_opt, cand_msgs in slim_candidates:
                            cand_b = messages_utf8_bytes(cand_msgs)
                            cand_c = sum(message_chars(m) for m in cand_msgs)
                            cand_wire_b = cand_b + non_text_wire_bytes
                            b_ratio = (
                                (effective_wire_bytes - cand_wire_b) / effective_wire_bytes
                                if effective_wire_bytes > 0
                                else 0.0
                            )
                            c_ratio = (
                                (sent_message_chars - cand_c) / sent_message_chars
                                if sent_message_chars > 0 and non_text_wire_bytes <= sent_message_bytes
                                else 0.0
                            )
                            best_ratio = max(b_ratio, c_ratio)
                            if best_ratio >= TIMEOUT_SLIM_MIN_REDUCTION_RATIO:
                                chosen = (k_opt, cand_msgs, cand_wire_b, best_ratio)
                                break
                        if chosen is not None:
                            k_opt, cand_msgs, cand_wire_b, ratio = chosen
                            timeout_slim_used = True
                            pin_released = True
                            local_keep = k_opt
                            _record_aged_indices(base_unpinned, cand_msgs)
                            llm_retries += 1
                            kb_new = max(1, cand_wire_b // 1024)
                            pct = int(round(ratio * 100))
                            _emit_activity(
                                "retrying",
                                attempt=1,
                                max_attempts=1,
                                delay_s=LLM_RETRY_BASE_S,
                                reason=str(exc),
                                action="aged_retry",
                            )
                            # 单次超时减重仅发一条提示（避免 context_guard 与 llm_retry 双弹告警）
                            if control.on_context_guard is not None:  # type: ignore[union-attr]
                                control.on_context_guard(  # type: ignore[union-attr]
                                    f"模型首包超时且请求体较大（约 {kb_now} KB），已减重至约 {kb_new} KB"
                                    f"（降幅 {pct}%）后自动重试 1 次（原文仍保留在本地）。"
                                )
                            elif control.on_llm_retry is not None:  # type: ignore[union-attr]
                                control.on_llm_retry(1, 1, LLM_RETRY_BASE_S, str(exc))  # type: ignore[union-attr]
                            _sleep(LLM_RETRY_BASE_S)
                            continue
                        raise LLMError(
                            f"{exc}（请求体约 {kb_now} KB，无法进一步减重 ≥20%，已停止盲重试；建议执行 /compact 或拆小任务）",
                            retryable=False,
                            error_kind="ttfb_timeout",
                        ) from None
                    raise LLMError(
                        f"{exc}（已减重重试 1 次仍首包超时，当前请求体约 {kb_now} KB；建议执行 /compact 或切换模型）",
                        retryable=False,
                        error_kind="ttfb_timeout",
                    ) from None
                if attempt >= max_retries:
                    if max_retries <= 0:
                        raise
                    raise LLMError(
                        f"{exc}（已自动重试 {max_retries} 次）",
                        error_kind=exc.error_kind,
                    ) from None
                attempt += 1
                llm_retries += 1
                delay = LLM_RETRY_BASE_S * 2 ** (attempt - 1)
                _emit_activity(
                    "retrying",
                    attempt=attempt,
                    max_attempts=max_retries,
                    delay_s=delay,
                    reason=str(exc),
                    action="same_payload",
                )
                if control.on_llm_retry is not None:  # type: ignore[union-attr]
                    control.on_llm_retry(attempt, max_retries, delay, str(exc))  # type: ignore[union-attr]
                _sleep(delay)

    def _chat_once(
        tool_choice: str | None,
        *,
        force_keep_batches: int | None = None,
        timeout_override: float | None = None,
        wrapup_reason: str | None = None,
    ) -> dict[str, Any]:
        nonlocal current_step, prompt_chars, sent_message_chars, sent_message_bytes, sent_wire_bytes, prompt_tokens, cached_tokens, thoughts_tokens, usage_anchor
        current_step = step_seq
        # D65：发送与字符统计都走老化投影（上一回合及更早的大工具结果换占位串）；
        # convo 与 session.jsonl 一字不动（纯函数投影，日志即事实）
        aged = _project_messages(force_keep_batches)
        prompt_chars = sum(
            len(str(m.get("content") or "")) for m in aged if isinstance(m, dict)
        )
        sent_message_chars = sum(message_chars(m) for m in aged)
        sent_message_bytes = messages_utf8_bytes(aged)
        sent_wire_bytes = sent_message_bytes
        sent_images = vision.count_turn_images(aged)
        est_tok = _estimate_projected_tokens(aged)
        requested_len = len(convo)
        _LAST_USAGE.set(None)
        wire_model = cfg.wire_model_for(purpose)
        thoughts_disabled = wire_model in disabled_thoughts_models
        pre_inc = False
        if (
            not thoughts_disabled
            and cfg.api_protocol in ("google-generative-ai", "google-vertex")
        ):
            eff_lvl = (
                model_switch.validate_effort(cfg.reasoning_effort)
                if cfg.reasoning_effort is not None
                else None
            )
            tcfg_preview = _google_thinking_config(wire_model, eff_lvl, effective_root)
            pre_inc = bool(tcfg_preview and tcfg_preview.get("includeThoughts"))
        _LAST_GOOGLE_INCLUDE_THOUGHTS.set(pre_inc)
        _LAST_GOOGLE_THOUGHTS_MODEL.set(wire_model if pre_inc else None)

        eff_timeout: float | None = None
        if timeout_override is not None:
            eff_timeout = (
                min(cfg.request_timeout_s, timeout_override)
                if cfg.request_timeout_s is not None
                else timeout_override
            )
        req_timeout_val = eff_timeout if eff_timeout is not None else cfg.request_timeout_s

        step_phase: str | None = None
        expected_thought_stream = pre_inc or (
            cfg.api_protocol not in ("google-generative-ai", "google-vertex")
        )
        if wrapup_reason is not None:
            _emit_activity("wrapup", reason=wrapup_reason)
        elif chat_complete is not _ORIG_CHAT_COMPLETE:
            # 真实 chat_complete 在 assert_egress_boundary 通过后由 _ON_REQUEST_SENT 发唯一一帧 requesting
            # （带真实序列化字节数且不误报被出网断言拦下的请求）；测试替身绕过原函数时在此补发。
            _emit_activity(
                "requesting",
                payload_bytes=sent_message_bytes,
                est_tokens=est_tok,
                model=wire_model,
                effort=cfg.reasoning_effort,
                timeout_s=req_timeout_val,
            )

        def _on_req_sent_hook(info: dict[str, Any]) -> None:
            nonlocal expected_thought_stream, sent_wire_bytes
            wire_b = int(info.get("payload_bytes") or sent_message_bytes)
            sent_wire_bytes = wire_b
            expected_thought_stream = bool(info.get("has_thought_stream", expected_thought_stream))
            if control.on_activity is not None and wrapup_reason is None and step_phase is None:  # type: ignore[union-attr]
                _emit_activity(
                    "requesting",
                    payload_bytes=wire_b,
                    est_tokens=est_tok,
                    model=str(info.get("model") or wire_model),
                    effort=info.get("effort"),
                    timeout_s=info.get("timeout_s"),
                )

        def _on_resp_headers_hook(_info: dict[str, Any]) -> None:
            nonlocal step_phase
            if (
                step_phase is None
                and wrapup_reason is None
                and not expected_thought_stream
                and cfg.reasoning_effort not in (None, "none")
            ):
                step_phase = "thinking_blind"
                _emit_activity("thinking", has_stream=False)

        def _wrapped_thinking_delta(chunk: str) -> None:
            nonlocal step_phase
            if step_phase != "thinking_stream":
                step_phase = "thinking_stream"
                _emit_activity("thinking", has_stream=True)
            if control.on_thinking_delta is not None:  # type: ignore[union-attr]
                control.on_thinking_delta(chunk)  # type: ignore[union-attr]

        def _wrapped_text_delta(chunk: str) -> None:
            nonlocal step_phase
            if step_phase != "streaming":
                step_phase = "streaming"
                _emit_activity("streaming")
            if control.on_text_delta is not None:  # type: ignore[union-attr]
                control.on_text_delta(chunk)  # type: ignore[union-attr]

        delta_token = _ON_TEXT_DELTA.set(
            _wrapped_text_delta
            if (control.on_text_delta is not None or control.on_activity is not None)  # type: ignore[union-attr]
            else None
        )
        think_token = _ON_THINKING_DELTA.set(
            _wrapped_thinking_delta
            if (control.on_thinking_delta is not None or control.on_activity is not None)  # type: ignore[union-attr]
            else None
        )
        req_sent_token = _ON_REQUEST_SENT.set(_on_req_sent_hook)
        resp_hdr_token = _ON_RESPONSE_HEADERS.set(
            _on_resp_headers_hook if control.on_activity is not None else None  # type: ignore[union-attr]
        )
        root_token = _REQUEST_ROOT.set(effective_root)
        thoughts_token = (
            _GOOGLE_THOUGHTS_OVERRIDE.set(False) if thoughts_disabled else None
        )
        try:
            call_kwargs: dict[str, Any] = {
                "tools": tools or None,
                "config": cfg,
                "scope": context.scope,
                "purpose": purpose,
                "tool_choice": tool_choice,
                "egress_trusted": egress_trusted,
            }
            if eff_timeout is not None:
                call_kwargs["timeout"] = eff_timeout
            reply = chat_complete(
                # D90：本回合 view_image 的图附在各批工具结果之后（同为请求时投影；字符统计在附图之前算）
                vision.attach_images(aged),
                **call_kwargs,
            )
        finally:
            if thoughts_token is not None:
                _GOOGLE_THOUGHTS_OVERRIDE.reset(thoughts_token)
            _REQUEST_ROOT.reset(root_token)
            _ON_RESPONSE_HEADERS.reset(resp_hdr_token)
            _ON_REQUEST_SENT.reset(req_sent_token)
            _ON_THINKING_DELTA.reset(think_token)
            _ON_TEXT_DELTA.reset(delta_token)
        prompt_tokens = _prompt_tokens_of(_LAST_USAGE.get())
        last_usage = _LAST_USAGE.get()
        cached_tokens = _usage_int(last_usage, "cached_tokens")
        step_thoughts = _usage_int(last_usage, "thoughts_tokens")
        if step_thoughts is not None:
            thoughts_tokens = (thoughts_tokens or 0) + step_thoughts
        usage_anchor = (
            None
            if prompt_tokens is None
            else (prompt_tokens, requested_len, sent_message_chars, sent_images)
        )
        return reply

    def _synthesize_rest(start: int, text: str) -> None:
        for rest in live["calls"][start:]:
            control.commit(  # type: ignore[union-attr]
                _tool_message(rest, {"ok": False, "error": text}), "synthetic_tool"
            )

    def _deliver_steer(answered: str | None = None) -> bool:
        """D79：把排队消息逐条写史（user 消息带 STEER_KEY）。返回是否送达了任何消息。"""
        if control.drain_steer is None:  # type: ignore[union-attr]
            return False
        items = control.drain_steer()  # type: ignore[union-attr]
        if not items:
            return False
        for item in items:
            msg: dict[str, Any] = {
                "role": "user",
                "content": str(item.get("formatted_text") if item.get("formatted_text") is not None else item.get("text", "")),
                STEER_KEY: True,
            }
            if isinstance(item.get("annotations_meta"), dict):
                msg[_ANNOTATIONS_KEY] = item["annotations_meta"]
            control.commit(msg, "user_steer")  # type: ignore[union-attr]
        if control.on_steer is not None:  # type: ignore[union-attr]
            control.on_steer([str(item.get("id", "")) for item in items], answered)  # type: ignore[union-attr]
        return True

    def _local_note(reason: str, wrapup_error: str | None) -> str:
        # 本轮**全部**调用（跨回复累计）：只看最后一条回复会在多轮后写成「（无）」
        detail = "、".join(f"{name}×{count}" for name, count in turn_tally.items()) or "无"
        why = f"失败（{wrapup_error}）" if wrapup_error else "未产生可用答复"
        return (
            f"[收尾·本地] 本轮在第 {llm_calls} 次模型调用后因{_STOP_REASON_TEXT.get(reason, reason)}"
            f"停止；工具调用 {tool_calls_made} 次（{detail}）；收尾调用{why}。"
            "已执行的工具结果保留在会话中。"
        )

    def _wrapup(
        reason: str, *, overflow: bool = False, slim: bool = False
    ) -> tuple[str, dict[str, Any] | None, str | None, str | None]:
        """收尾调用（§2.3 第 2 条）。返回 (wrapup 状态, final, local_note, error)。"""
        nonlocal llm_calls
        if control.interrupt is not None:  # type: ignore[union-attr]
            with contextlib.suppress(AttributeError):
                control.interrupt.wrapup_started = True  # type: ignore[union-attr]
        control.commit(  # type: ignore[union-attr]
            {
                "role": "user",
                "content": WRAPUP_INSTRUCTION.replace(
                    "{reason}", _STOP_REASON_TEXT.get(reason, reason)
                ),
                _WRAPUP_KEY: True,  # D65 §3.4：老化的边界扫描跳过收尾指令（红队 F1）
            },
            "wrapup_instruction",
        )
        slim_mode = overflow or slim
        try:
            reply = _chat(
                tool_choice="none",
                overflow_wrapup=slim_mode,
                timeout_override=WRAPUP_SLIM_TIMEOUT_S if slim_mode else None,
                max_retries_override=0 if slim_mode else None,
                wrapup_reason=reason,
            )
        except KeyboardInterrupt:
            return "aborted", None, None, None
        except Exception as exc:  # noqa: BLE001 - 收尾失败必须如实降级，不许假装答完
            return "failed", None, _local_note(reason, f"{type(exc).__name__}: {exc}"), str(exc)
        llm_calls += 1
        control.commit(reply, "assistant")  # type: ignore[union-attr]
        calls = reply.get("tool_calls") or []
        if not calls:
            return "ok", reply, None, None
        # A1 不成立：服务商忽略了 tool_choice:"none"。不执行，逐个补合成结果。
        for call in calls:
            control.commit(  # type: ignore[union-attr]
                _tool_message(call, {"ok": False, "error": _SYNTH_WRAPUP}), "synthetic_tool"
            )
        if str(reply.get("content") or ""):
            return "ok", reply, None, None
        return "failed", None, _local_note(reason, None), "收尾回复不含可用答复"

    def _exec_parallel_item(
        name: str, args: dict[str, Any], exec_ctx: ToolContext
    ) -> dict[str, Any]:
        try:
            return execute_tool(name, args, exec_ctx)
        except Exception as exc:  # noqa: BLE001 - 单条工具异常作为数据回喂，避免破坏同批 tool_call_id 配对
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _drain_parallel_abort(unexecuted_text: str, started_fallback_text: str) -> None:
        nonlocal tool_executions
        par = live.get("parallel")
        if par is None:
            return
        done_map: dict[int, dict[str, Any]] = par["done"]
        committed: set[int] = par.setdefault("committed", set())
        entry_indices = {e["index"] for e in par["entries"]}
        fallback_err = started_fallback_text if par.get("started") else unexecuted_text
        for entry in par["entries"]:
            j = entry["index"]
            if j in committed:
                continue
            c = entry["call"]
            if entry["kind"] == "duplicate":
                control.commit(  # type: ignore[union-attr]
                    _tool_message(
                        c, _duplicate_outcome(entry["name"], aged_exhausted=bool(entry.get("aged_exhausted")))
                    ),
                    "synthetic_tool",
                )
            elif entry["kind"] == "rejected":
                control.commit(  # type: ignore[union-attr]
                    _tool_message(c, _reject_outcome(entry["decision"])), "synthetic_tool"
                )
            elif j in done_map:
                tool_executions += 1
                kind = lookup_kind(entry["name"], entry["args"])
                if kind is not None:
                    lookups[kind] += 1
                _commit_tool(c, entry["name"], entry["args"], done_map[j])
            else:
                control.commit(  # type: ignore[union-attr]
                    _tool_message(c, {"ok": False, "error": fallback_err}), "synthetic_tool"
                )
            committed.add(j)
        if (
            not par.get("started")
            and live["call"] is not None
            and live["index"] not in entry_indices
            and live["index"] not in committed
        ):
            text = _SYNTH_HUMAN_VOIDED if live["stage"] == "review" else unexecuted_text
            control.commit(  # type: ignore[union-attr]
                _tool_message(live["call"], {"ok": False, "error": text}), "synthetic_tool"
            )
            committed.add(live["index"])
            rest_start = max(live["index"] + 1, max(committed) + 1)
        else:
            rest_start = max(par["next_index"], (max(committed) + 1) if committed else par["next_index"])
        _synthesize_rest(rest_start, unexecuted_text)
        live["parallel"] = None
        live["call"] = None

    def _spill_dir() -> Path | None:
        if context.episode_dir is not None:
            return Path(context.episode_dir)
        if context.project_dir is not None:
            return Path(context.project_dir)
        return None

    def _maybe_spill_single_outcome(
        outcome: dict[str, Any],
        *,
        call_id: str,
        name: str,
        total_calls_in_step: int,
        used_chars: int,
    ) -> tuple[dict[str, Any], int]:
        """Layer 2 单条步内预算守卫（串行 / len(runnable)==1 / human_tail 共用）：严控单步累计不超 MAX_BATCH_TOOL_CHARS。"""
        out_len = len(json.dumps(outcome, ensure_ascii=False))
        if total_calls_in_step < 2 or used_chars + out_len <= MAX_BATCH_TOOL_CHARS:
            return outcome, out_len
        fair_share = max(4_000, MAX_BATCH_TOOL_CHARS // total_calls_in_step)
        remaining = max(4_000, MAX_BATCH_TOOL_CHARS - used_chars)
        cap = min(fair_share, remaining)
        if out_len <= cap:
            return outcome, out_len
        slimmed = spill_tool_outcome(
            outcome,
            call_id=call_id,
            tool_name=name,
            spill_dir=_spill_dir(),
            max_inline_chars=cap,
            turn_id=f"{loop_spill_tag}-s{llm_calls}",
        )
        return slimmed, len(json.dumps(slimmed, ensure_ascii=False))

    def _apply_parallel_batch_budget(
        runnable_entries: list[dict[str, Any]],
        done_outcomes: dict[int, dict[str, Any]],
        *,
        total_calls_in_step: int,
        prior_batch_chars: int = 0,
    ) -> int:
        """Layer 2 Batch Ingestion Guard：同一步工具返回总量（含此前子批）超 MAX_BATCH_TOOL_CHARS 时将超大项落盘至 _agent/tool-outputs/。"""
        sizes: dict[int, int] = {
            e["index"]: len(json.dumps(done_outcomes[e["index"]], ensure_ascii=False))
            for e in runnable_entries
            if e["index"] in done_outcomes
        }
        total_size = sum(sizes.values())
        if prior_batch_chars + total_size <= MAX_BATCH_TOOL_CHARS or total_calls_in_step < 2:
            return total_size
        fair_share = max(4_000, MAX_BATCH_TOOL_CHARS // max(len(sizes), total_calls_in_step))
        by_idx = {e["index"]: e for e in runnable_entries}
        spill_base = _spill_dir()
        turn_tag = f"{loop_spill_tag}-s{llm_calls}"
        for idx, sz in sorted(sizes.items(), key=lambda kv: kv[1], reverse=True):
            if prior_batch_chars + total_size <= MAX_BATCH_TOOL_CHARS:
                break
            other_chars = prior_batch_chars + (total_size - sz)
            cap = min(fair_share, max(4_000, MAX_BATCH_TOOL_CHARS - other_chars))
            if sz <= cap:
                continue
            entry = by_idx[idx]
            slimmed = spill_tool_outcome(
                done_outcomes[idx],
                call_id=str(entry["call"].get("id") or f"p{idx}"),
                tool_name=str(entry["name"]),
                spill_dir=spill_base,
                max_inline_chars=cap,
                turn_id=turn_tag,
            )
            new_sz = len(json.dumps(slimmed, ensure_ascii=False))
            done_outcomes[idx] = slimmed
            total_size -= sz - new_sz
        return total_size

    def _run_parallel_readonly_batch(
        calls: list[dict[str, Any]], start: int, run_end: int, *, prior_batch_chars: int = 0
    ) -> int:
        """执行连续 >=2 条只读免卡工具调用：主线程预检判重/review，线程池并发执行，按原 index 顺序落史。"""
        nonlocal tool_calls_made, tool_executions, duplicates_rejected, execs_since_cp
        batch_entries: list[dict[str, Any]] = []
        runnable: list[dict[str, Any]] = []
        human_tail: dict[str, Any] | None = None
        stop_at = run_end
        par_state: dict[str, Any] = {
            "entries": batch_entries,
            "done": {},
            "committed": set(),
            "started": False,
            "next_index": start,
        }
        live["parallel"] = par_state
        for j in range(start, run_end):
            call = calls[j]
            live["index"] = j
            live["call"] = call
            par_state["next_index"] = j
            function = call.get("function") or {}
            name = str(function.get("name", ""))
            raw_arg = function.get("arguments")
            args = _parse_tool_args(raw_arg)
            trace_args = _trace_tool_args(raw_arg, args)
            live["name"] = name
            key = dedup_key(name, args)
            if key in dedup:
                tool_calls_made += 1
                turn_tally[name] = turn_tally.get(name, 0) + 1
                duplicates_rejected += 1
                batch_entries.append({
                    "kind": "duplicate", "index": j, "call": call, "name": name, "args": args,
                    "trace_args": trace_args,
                    "aged_exhausted": key in aged_exhausted,
                })
                live["call"] = None
                par_state["next_index"] = j + 1
                continue
            live["stage"] = "review"
            par_decision = control.review(name, args)  # type: ignore[union-attr]
            live["stage"] = "tool"
            tool_calls_made += 1
            turn_tally[name] = turn_tally.get(name, 0) + 1
            dedup[key] = None
            if not par_decision.ok:
                batch_entries.append({
                    "kind": "rejected", "index": j, "call": call, "name": name,
                    "args": args, "trace_args": trace_args, "decision": par_decision,
                })
                live["call"] = None
                par_state["next_index"] = j + 1
                continue
            if par_decision.provenance == "human":
                # 已由人审批准：保留已拿到的 decision，在前面并发项完成后串行执行（不二次弹卡）
                human_tail = {
                    "index": j, "call": call, "name": name, "args": args,
                    "trace_args": trace_args, "decision": par_decision,
                }
                stop_at = j + 1
                live["call"] = None
                par_state["next_index"] = j
                break
            exec_ctx = replace(context, confirmed=True, human_approved=False, bound=None)
            entry = {
                "kind": "run", "index": j, "call": call, "name": name,
                "args": args, "trace_args": trace_args, "exec_ctx": exec_ctx,
            }
            batch_entries.append(entry)
            runnable.append(entry)
            live["call"] = None
            par_state["next_index"] = j + 1

        done_outcomes: dict[int, dict[str, Any]] = par_state["done"]
        committed_set: set[int] = par_state["committed"]
        par_state["started"] = True
        par_state["next_index"] = stop_at if human_tail is None else human_tail["index"]

        batch_used_chars = prior_batch_chars
        if len(runnable) <= 1:
            for entry in batch_entries:
                j = entry["index"]
                call = entry["call"]
                name = entry["name"]
                args = entry["args"]
                trace_args = entry.get("trace_args", args)
                live["index"] = j
                live["name"] = name
                if entry["kind"] == "duplicate":
                    dup_out = _duplicate_outcome(name, aged_exhausted=bool(entry.get("aged_exhausted")))
                    _trace(control, j, name, trace_args, duplicate=True)
                    with _deferring(control):
                        try:
                            control.commit(  # type: ignore[union-attr]
                                _tool_message(call, dup_out), "synthetic_tool"
                            )
                        finally:
                            committed_set.add(j)
                    batch_used_chars += len(json.dumps(dup_out, ensure_ascii=False))
                    _trace(control, j, name, trace_args, content=dup_out, duplicate=True)
                elif entry["kind"] == "rejected":
                    rejected = _reject_outcome(entry["decision"])
                    _trace(control, j, name, trace_args)
                    with _deferring(control):
                        try:
                            control.commit(  # type: ignore[union-attr]
                                _tool_message(call, rejected), "synthetic_tool"
                            )
                        finally:
                            committed_set.add(j)
                    batch_used_chars += len(json.dumps(rejected, ensure_ascii=False))
                    _trace(
                        control, j, name, trace_args, content=rejected,
                        human_rejected=(entry["decision"].provenance == "human"),
                    )
                else:
                    _trace(control, j, name, trace_args)
                    if control.on_exec_started is not None:  # type: ignore[union-attr]
                        control.on_exec_started(str(call.get("id", "")), name)  # type: ignore[union-attr]
                    active_tools[j] = {
                        "index": j,
                        "name": name,
                        "summary": _tool_activity_summary(name, args),
                        "started_ms": int(time.time() * 1000),
                    }
                    _emit_tools_activity()
                    try:
                        outcome = _exec_parallel_item(name, args, entry["exec_ctx"])
                    finally:
                        active_tools.pop(j, None)
                    _trace(control, j, name, trace_args, content=vision.split_outcome(outcome)[0])
                    outcome, out_len = _maybe_spill_single_outcome(
                        outcome,
                        call_id=str(call.get("id") or f"p{j}"),
                        name=name,
                        total_calls_in_step=len(calls),
                        used_chars=batch_used_chars,
                    )
                    batch_used_chars += out_len
                    done_outcomes[j] = outcome
                    with _deferring(control):
                        tool_executions += 1
                        execs_since_cp = execs_since_cp + 1
                        kind = lookup_kind(name, args)
                        if kind is not None:
                            lookups[kind] += 1
                        try:
                            _commit_tool(call, name, args, outcome)
                        finally:
                            committed_set.add(j)
            live["parallel"] = None
        else:
            now_ms = int(time.time() * 1000)
            for entry in batch_entries:
                if entry["kind"] == "run":
                    _trace(control, entry["index"], entry["name"], entry.get("trace_args", entry["args"]))
                    if control.on_exec_started is not None:  # type: ignore[union-attr]
                        control.on_exec_started(  # type: ignore[union-attr]
                            str(entry["call"].get("id", "")), entry["name"]
                        )
                    active_tools[entry["index"]] = {
                        "index": entry["index"],
                        "name": entry["name"],
                        "summary": _tool_activity_summary(entry["name"], entry["args"]),
                        "started_ms": now_ms,
                    }
            _emit_tools_activity()
            workers = min(len(runnable), MAX_PARALLEL_READONLY_TOOLS)
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
            fut_to_entry: dict[concurrent.futures.Future[dict[str, Any]], dict[str, Any]] = {}
            try:
                fut_to_entry = {
                    pool.submit(_exec_parallel_item, e["name"], e["args"], e["exec_ctx"]): e
                    for e in runnable
                }
                pending = set(fut_to_entry.keys())
                while pending:
                    completed, pending = concurrent.futures.wait(
                        pending, timeout=0.1, return_when=concurrent.futures.FIRST_COMPLETED
                    )
                    for fut in completed:
                        e = fut_to_entry[fut]
                        outcome = fut.result()
                        done_outcomes[e["index"]] = outcome
                        active_tools.pop(e["index"], None)
                        _trace(
                            control, e["index"], e["name"], e.get("trace_args", e["args"]),
                            content=vision.split_outcome(outcome)[0],
                        )
                    if completed and active_tools:
                        _emit_tools_activity()
            except BaseException:
                for e in runnable:
                    active_tools.pop(e["index"], None)
                for fut in fut_to_entry:
                    fut.cancel()
                pool.shutdown(wait=False, cancel_futures=True)
                raise
            else:
                for e in runnable:
                    active_tools.pop(e["index"], None)
                pool.shutdown(wait=True)

            batch_used_chars += _apply_parallel_batch_budget(
                runnable,
                done_outcomes,
                total_calls_in_step=len(calls),
                prior_batch_chars=prior_batch_chars,
            )

            for entry in batch_entries:
                j = entry["index"]
                call = entry["call"]
                name = entry["name"]
                args = entry["args"]
                trace_args = entry.get("trace_args", args)
                if entry["kind"] == "duplicate":
                    dup_out = _duplicate_outcome(name, aged_exhausted=bool(entry.get("aged_exhausted")))
                    _trace(control, j, name, trace_args, duplicate=True)
                    with _deferring(control):
                        try:
                            control.commit(  # type: ignore[union-attr]
                                _tool_message(call, dup_out), "synthetic_tool"
                            )
                        finally:
                            committed_set.add(j)
                    batch_used_chars += len(json.dumps(dup_out, ensure_ascii=False))
                    _trace(control, j, name, trace_args, content=dup_out, duplicate=True)
                elif entry["kind"] == "rejected":
                    rejected = _reject_outcome(entry["decision"])
                    _trace(control, j, name, trace_args)
                    with _deferring(control):
                        try:
                            control.commit(  # type: ignore[union-attr]
                                _tool_message(call, rejected), "synthetic_tool"
                            )
                        finally:
                            committed_set.add(j)
                    batch_used_chars += len(json.dumps(rejected, ensure_ascii=False))
                    _trace(
                        control, j, name, trace_args, content=rejected,
                        human_rejected=(entry["decision"].provenance == "human"),
                    )
                else:
                    outcome = done_outcomes[j]
                    with _deferring(control):
                        tool_executions += 1
                        execs_since_cp = execs_since_cp + 1
                        kind = lookup_kind(name, args)
                        if kind is not None:
                            lookups[kind] += 1
                        try:
                            _commit_tool(call, name, args, outcome)
                        finally:
                            committed_set.add(j)
            live["parallel"] = None

        if human_tail is not None:
            j = human_tail["index"]
            call = human_tail["call"]
            name = human_tail["name"]
            args = human_tail["args"]
            tail_trace_args = human_tail.get("trace_args", args)
            tail_decision = human_tail["decision"]
            live["index"] = j
            live["call"] = call
            live["name"] = name
            live["args"] = args
            live["stage"] = "tool"
            _trace(control, j, name, tail_trace_args)
            if control.on_exec_started is not None:  # type: ignore[union-attr]
                control.on_exec_started(str(call.get("id", "")), name)  # type: ignore[union-attr]
            exec_ctx = replace(
                context, confirmed=True, human_approved=True, bound=tail_decision.bind,
            )
            active_tools[j] = {
                "index": j,
                "name": name,
                "summary": _tool_activity_summary(name, args),
                "started_ms": int(time.time() * 1000),
            }
            _emit_tools_activity()
            try:
                live["outcome"] = execute_tool(name, args, exec_ctx)
            finally:
                active_tools.pop(j, None)
            outcome = live["outcome"]
            live["outcome"] = None
            tool_executions += 1
            execs_since_cp = execs_since_cp + 1
            kind = lookup_kind(name, args)
            if kind is not None:
                lookups[kind] += 1
            _trace(control, j, name, tail_trace_args, content=vision.split_outcome(outcome)[0])
            raw_outcome = outcome
            outcome, tail_len = _maybe_spill_single_outcome(
                outcome,
                call_id=str(call.get("id") or f"h{j}"),
                name=name,
                total_calls_in_step=len(calls),
                used_chars=batch_used_chars,
            )
            batch_used_chars += tail_len
            _clear_dedup()
            with _deferring(control):
                try:
                    _commit_tool(call, name, args, outcome, raw_outcome=raw_outcome)
                finally:
                    live["call"] = None
                    live["rest_from"] = j + 1
            live["rest_from"] = None
        return stop_at

    def _stop(
        reason: str,
        *,
        error: str | None = None,
        overflow: bool = False,
        slim_wrapup: bool = False,
    ):
        """非正常停止的收尾闸：本轮一条回复都没拿到 → 回滚；否则收尾。"""
        if getattr(control.interrupt, "skip_wrapup", False):
            # SIGTERM（§2.2 第 5 条）：host 的 SIGKILL 倒计时只有 5 s，收尾最长 60 s → 跳过收尾
            return _loop_result(
                convo, stopped=reason, llm_calls=llm_calls, tool_calls_made=tool_calls_made,
                tool_executions=tool_executions, duplicates_rejected=duplicates_rejected,
                checkpoints=checkpoints, wrapup="skipped", error=error,
                prompt_chars=prompt_chars, lookups=lookups, prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens, thoughts_tokens=thoughts_tokens,
                compaction=comp, llm_retries=llm_retries, elapsed_s=time.monotonic() - started,
            )
        if llm_calls == 0:
            return _loop_result(
                convo, stopped=reason, rollback=True, llm_calls=llm_calls,
                tool_calls_made=tool_calls_made, tool_executions=tool_executions,
                duplicates_rejected=duplicates_rejected, checkpoints=checkpoints,
                error=error, prompt_chars=prompt_chars, lookups=lookups, prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens, thoughts_tokens=thoughts_tokens,
                compaction=comp, llm_retries=llm_retries, elapsed_s=time.monotonic() - started,
            )
        state, final, note, wrapup_error = _wrapup(reason, overflow=overflow, slim=slim_wrapup)
        return _loop_result(
            convo, final=final, local_note=note, stopped=reason, llm_calls=llm_calls,
            tool_calls_made=tool_calls_made, tool_executions=tool_executions,
            duplicates_rejected=duplicates_rejected, checkpoints=checkpoints,
            wrapup=state, error=error or wrapup_error,
            prompt_chars=prompt_chars, lookups=lookups, prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens, thoughts_tokens=thoughts_tokens,
            compaction=comp, llm_retries=llm_retries, elapsed_s=time.monotonic() - started,
            final_step=step_seq,
        )

    try:
        while True:
            if bare and (replies_since_cp >= BARE_LOOP_CAP or execs_since_cp >= BARE_LOOP_CAP):
                # D166：裸循环到硬上限直接停（没有交互通道可问）；交互会话不再设检查点
                checkpoints += 1
                live["call"] = None
                return _stop("checkpoint_stop")

            live["call"] = None
            live["calls"] = []
            live["index"] = 0
            live["parallel"] = None
            # D62 双触发（spec §4.1）：回合首次请求前 + 每批工具结果全部写史之后、下一次请求前。
            # 这里 live["call"] 已清空：压缩中途被中断，落点表不会给已配对的调用再补一条合成结果
            if control.compact is not None:  # type: ignore[union-attr]
                live["stage"] = "compact"
                hint = None
                if usage_anchor is not None and usage_anchor[1] <= len(convo):
                    compact_base = _base_aged(convo, allow_pin=True)
                    anchor_chars = sum(message_chars(m) for m in compact_base[: usage_anchor[1]])
                    if anchor_chars == usage_anchor[2]:
                        delta_imgs = max(
                            0, vision.count_turn_images(compact_base) - usage_anchor[3]
                        )
                        hint = (
                            usage_anchor[0]
                            + estimate_tokens(compact_base[usage_anchor[1] :])
                            + delta_imgs * _EST_TOKENS_PER_IMAGE
                        )
                compacted = control.compact(convo, hint)  # type: ignore[union-attr]
                if compacted is not None and compacted.get("ok"):
                    usage_anchor = None  # 历史已缩：旧实测不再对得上
                    intra_turn_aged_indices.clear()
                    _reconcile_dedup_after_compaction()
                    pin_released = False
                    if not comp["compacted"]:
                        comp["tokens_before"] = compacted.get("tokens_before")
                    comp["compacted"] = True
                    comp["tokens_after"] = compacted.get("tokens_after")
                elif compacted is not None and compacted.get("abort"):
                    # 失败中止交人（spec §4.5）：不做收尾——收尾请求带的正是那份压不下去的上下文
                    note = (
                        f"[压缩失败] {compacted.get('text', '')}。本回合停止，本会话不再自动压缩；"
                        "可手动 /compact 重试，或开新会话。"
                    )
                    return _loop_result(
                        convo, local_note=note, stopped="compact_failed", rollback=llm_calls == 0,
                        llm_calls=llm_calls, tool_calls_made=tool_calls_made,
                        tool_executions=tool_executions, duplicates_rejected=duplicates_rejected,
                        checkpoints=checkpoints, wrapup="skipped", error=str(compacted.get("text", "")),
                        prompt_chars=prompt_chars, lookups=lookups, prompt_tokens=prompt_tokens,
                        cached_tokens=cached_tokens, thoughts_tokens=thoughts_tokens,
                        compaction=comp, llm_retries=llm_retries,
                        elapsed_s=time.monotonic() - started,
                    )
            live["stage"] = "model"
            reply = _chat()
            control.commit(reply, "assistant")  # type: ignore[union-attr]
            llm_calls += 1
            replies_since_cp += 1

            calls = reply.get("tool_calls") or []
            if not calls:
                # D79（Pi 的「有排队就不收工」）：人在模型作答期间发来的消息，送达后继续一轮
                if _deliver_steer(str(reply.get("content") or "")):
                    continue
                return _loop_result(
                    convo, final=reply, stopped="done", llm_calls=llm_calls,
                    tool_calls_made=tool_calls_made, tool_executions=tool_executions,
                    duplicates_rejected=duplicates_rejected, checkpoints=checkpoints,
                    prompt_chars=prompt_chars, lookups=lookups, prompt_tokens=prompt_tokens,
                    cached_tokens=cached_tokens, thoughts_tokens=thoughts_tokens,
                    compaction=comp, llm_retries=llm_retries, elapsed_s=time.monotonic() - started,
                    final_step=step_seq,
                )

            live["calls"] = calls

            def _call_name_of(c: dict[str, Any]) -> str:
                return str(((c.get("function") or {}).get("name")) or "")

            def _is_parallel_candidate(c: dict[str, Any]) -> bool:
                cname = _call_name_of(c)
                return (
                    not bare
                    and cname in PARALLEL_READONLY_TOOLS
                    and cname not in control.critical_tools  # type: ignore[union-attr]
                )

            index = 0
            step_batch_chars = 0
            while index < len(calls):
                if _is_parallel_candidate(calls[index]):
                    run_end = index + 1
                    while run_end < len(calls) and _is_parallel_candidate(calls[run_end]):
                        run_end += 1
                    if run_end - index >= 2:
                        before_len = len(convo)
                        index = _run_parallel_readonly_batch(
                            calls, index, run_end, prior_batch_chars=step_batch_chars
                        )
                        step_batch_chars += sum(
                            len(str(m.get("content") or ""))
                            for m in convo[before_len:]
                            if isinstance(m, dict) and m.get("role") == "tool"
                        )
                        continue

                call = calls[index]
                live["index"] = index
                live["call"] = call
                function = call.get("function") or {}
                name = str(function.get("name", ""))
                raw_arg = function.get("arguments")
                args = _parse_tool_args(raw_arg)
                trace_args = _trace_tool_args(raw_arg, args)
                live["name"] = name
                live["args"] = args
                tool_calls_made += 1
                turn_tally[name] = turn_tally.get(name, 0) + 1

                # 裸循环执行计数**每次执行之前**查（🟡-A）：同一条回复里的并行调用也逐个受约束
                if bare and execs_since_cp >= BARE_LOOP_CAP:
                    checkpoints += 1
                    _synthesize_rest(index, _SYNTH_CHECKPOINT)
                    live["call"] = None
                    return _stop("checkpoint_stop")

                if bare:
                    key: tuple[str, str] | None = None
                else:
                    key = dedup_key(name, args)
                    if key in dedup:
                        duplicates_rejected += 1
                        dup_out = _duplicate_outcome(name, aged_exhausted=key in aged_exhausted)
                        _trace(control, index, name, trace_args, duplicate=True)
                        control.commit(  # type: ignore[union-attr]
                            _tool_message(call, dup_out), "synthetic_tool"
                        )
                        _trace(control, index, name, trace_args, content=dup_out, duplicate=True)
                        index += 1
                        continue
                    dedup[key] = None  # 预登记：中断落在这里也算「已调过」

                live["stage"] = "review"
                decision = control.review(name, args)  # type: ignore[union-attr]
                live["stage"] = "tool"
                if not decision.ok:
                    rejected = _reject_outcome(decision)
                    _trace(control, index, name, trace_args)
                    control.commit(  # type: ignore[union-attr]
                        _tool_message(call, rejected), "synthetic_tool"
                    )
                    _trace(
                        control, index, name, trace_args, content=rejected,
                        human_rejected=(decision.provenance == "human"),
                    )
                    index += 1
                    continue

                _trace(control, index, name, trace_args)
                if control.on_exec_started is not None:  # type: ignore[union-attr]
                    control.on_exec_started(str(call.get("id", "")), name)  # type: ignore[union-attr]
                live["outcome"] = None
                exec_ctx = (
                    replace(
                        context, confirmed=True,
                        # D81 §4.4：执行层据此分辨「人在卡上批了」与免卡 / 本会话已批（后两者 confirmed 也为真）
                        human_approved=bool(decision.ok and decision.provenance == "human"),
                        bound=decision.bind if decision.ok and decision.provenance == "human" else None,
                        session_allow_key=(
                            decision.allow_key if decision.ok and decision.provenance == "session_allow" else None
                        ),
                    ) if (approve is not None or not bare) else context
                )
                active_tools[index] = {
                    "index": index,
                    "name": name,
                    "summary": _tool_activity_summary(name, args),
                    "started_ms": int(time.time() * 1000),
                }
                _emit_tools_activity()
                try:
                    if control.interrupt is not None and name in control.critical_tools:  # type: ignore[union-attr]
                        with control.interrupt.defer():  # type: ignore[union-attr]
                            live["outcome"] = execute_tool(name, args, exec_ctx)
                    else:
                        live["outcome"] = execute_tool(name, args, exec_ctx)
                finally:
                    active_tools.pop(index, None)
                outcome = live["outcome"]
                live["outcome"] = None
                tool_executions += 1
                execs_since_cp += 1
                kind = lookup_kind(name, args)
                if kind is not None:
                    lookups[kind] += 1

                if name == "acquire_propose" and outcome.get("ok") and control.post_execute is not None:  # type: ignore[union-attr]
                    live["stage"] = "hook"
                    try:
                        outcome = control.post_execute(name, args, outcome)  # type: ignore[union-attr]
                    except KeyboardInterrupt as exc:
                        # 抓取钩子被中断（D35）：提案已执行、已计数，结果照常（带抓取记录）
                        live["outcome"] = getattr(exc, "outcome", None) or outcome
                        raise
                    live["stage"] = "tool"
                # 人看的工具帧同样不带 view_image 的私有图片键，且在批溢出落盘前预览（与并行批同口径，避免渲染 0 B）
                _trace(control, index, name, trace_args, content=vision.split_outcome(outcome)[0])
                raw_outcome = outcome
                outcome, out_len = _maybe_spill_single_outcome(
                    outcome,
                    call_id=str(call.get("id") or f"s{index}"),
                    name=name,
                    total_calls_in_step=len(calls),
                    used_chars=step_batch_chars,
                )
                step_batch_chars += out_len
                if decision.provenance == "human" or (name == "write_episode_file" and outcome.get("ok")):
                    # 经人批准的执行完成后清空（§2.3 第 5 条）。D48：成功写期文件后也清——D44 让草稿写入免卡后，
                    # 「改完再跑同一条 check_script」被判重复，模型换着写路径绕过去。只清写入后：只读检查免卡执行不清，
                    # 原地反复跑同一条检查仍判重
                    _clear_dedup()
                _commit_tool(call, name, args, outcome, raw_outcome=raw_outcome)
                index += 1

            # D79：这批工具结果已全部写史，下一次请求之前送达排队消息（Pi 的 steering 落点）
            live["call"] = None
            _deliver_steer()

    except KeyboardInterrupt:
        # 落点表（§2.2 第 4 条）：补合成结果 → 收尾或回滚。
        # 「停止中」：这期间到达的中断只置标志、不抛（合成结果必须齐全，不许丢）。
        # 随后的 `_stop` 在吸收区**之外**，所以「收尾中」的中断照旧能放弃收尾（TL-9）。
        with _stopping(control):
            _drain_parallel_abort(_SYNTH_HUMAN_UNEXECUTED, _SYNTH_UNKNOWN)
            call = live["call"]
            if call is not None:
                if live["stage"] == "hook":
                    # 抓取钩子里的中断：真实结果照常配对（执行计数在钩子之前已加过）
                    _commit_tool(call, str(live["name"]), dict(live.get("args") or {}), live["outcome"])
                    live["outcome"] = None
                elif live["stage"] == "tool" and live["outcome"] is not None:
                    # 临界区工具已经跑完，中断在延迟区退出时才浮出：用**真实结果**，配对不受影响
                    tool_executions += 1
                    _commit_tool(call, str(live["name"]), dict(live.get("args") or {}), live["outcome"])
                    live["outcome"] = None
                else:
                    text = _SYNTH_HUMAN_VOIDED if live["stage"] == "review" else _SYNTH_UNKNOWN
                    control.commit(  # type: ignore[union-attr]
                        _tool_message(call, {"ok": False, "error": text}), "synthetic_tool"
                    )
                _synthesize_rest(live["index"] + 1, _SYNTH_HUMAN_UNEXECUTED)
                live["call"] = None
            elif live.get("rest_from") is not None:
                _synthesize_rest(live["rest_from"], _SYNTH_HUMAN_UNEXECUTED)
                live["rest_from"] = None
        return _stop(
            "interrupted",
            slim_wrapup=(
                live.get("stage") == "model"
                and (
                    max(sent_wire_bytes, sent_message_bytes) > TIMEOUT_SLIM_BYTES
                    or sent_message_chars > TIMEOUT_SLIM_CHARS
                )
            ),
        )
    except PermissionError as exc:
        # 出网断言拒绝（llm.py::assert_egress_boundary）：不做收尾（同一份历史必然再被拒），回滚
        return _loop_result(
            convo, stopped="blocked", rollback=True, llm_calls=llm_calls,
            tool_calls_made=tool_calls_made, tool_executions=tool_executions,
            duplicates_rejected=duplicates_rejected, checkpoints=checkpoints, error=str(exc),
            prompt_chars=prompt_chars, lookups=lookups, prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens, thoughts_tokens=thoughts_tokens,
            compaction=comp, llm_retries=llm_retries, elapsed_s=time.monotonic() - started,
        )
    except LLMError as exc:
        is_ovf = is_context_overflow_error(exc)
        is_slim = is_ovf or exc.error_kind in (
            "ttfb_timeout",
            "stream_idle_timeout",
            "timeout",
            "context_overflow",
        )
        return _stop("error", error=str(exc), overflow=is_ovf, slim_wrapup=is_slim)
    except Exception as exc:  # noqa: BLE001 - 意外异常也走「先收尾后停」，不假装无事发生
        if live.get("parallel") is not None:
            with _stopping(control):
                err_text = f"工具批执行异常中止（{type(exc).__name__}: {exc}）"
                _drain_parallel_abort(err_text, err_text)
        return _stop("error", error=f"{type(exc).__name__}: {exc}")
