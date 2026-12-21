"""LLM 配置模型、路由解析、流式回调 ContextVar 与跨协议思考签名隔离。"""

from __future__ import annotations
import contextvars
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from pipeline import paths
from pipeline.agent import media, vision
from pipeline.agent.compact import (
    COMPACT_KEY,
    FILE_SYNC_KEY,
    MODEL_HANDOFF_KEY,
    STATUS_CARD_KEY,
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

sleep = time.sleep  # 测试替换点

# HTTP 状态里属于「过一会儿再试可能就好」的：与 OpenAI / Anthropic SDK、Pi 的 provider-retry 同一口径。
# 其余 4xx（400 模型名失效、401 密钥错，见 D85）重试只会白等。
RETRYABLE_HTTP = frozenset({408, 409, 429})

# D56：最近一次 chat_complete 响应里的 `usage`（服务商按自己的分词器算的 token 数）。
# 走 ContextVar 而不是改返回值：chat_complete 有约 60 处测试替身按固定签名拦截，替身不写它，
# 读出来就是 None，调用方回落到字数口径。
LAST_USAGE: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("ava_llm_last_usage", default=None)

# 流式文本增量回调：与 _LAST_USAGE 同走 ContextVar，避免改 chat_complete 签名而撞碎 ~60 处固定签名测试替身。
ON_TEXT_DELTA: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar(
    "ava_llm_on_text_delta", default=None
)

# D173：流式思考增量回调（与 _ON_TEXT_DELTA 对称，供非 Google 协议与任何主动返回 thought 块的后端实时推思考）
ON_THINKING_DELTA: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar(
    "ava_llm_on_thinking_delta", default=None
)

# 流式实质进展回调：各协议流解析器在收到首个实质生成增量（正文/思考/工具调用）时触发，
# 用于把 socket 超时从首包等待（300 s）收紧至块间空闲（60 s），避免 message_start / response.created /
# SSE 心跳注释等控制帧过早触发收紧而误杀长思考请求。
ON_STREAM_PROGRESS: contextvars.ContextVar[Callable[[], None] | None] = contextvars.ContextVar(
    "ava_llm_on_stream_progress", default=None
)

# 当前请求的仓库根目录上下文（供 _google_thinking_config 读取 custom_root/config/agent/compact.json，
# 同时保持 _PROTOCOL_ADAPTERS 与测试替身固定签名不变）。
REQUEST_ROOT: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "ava_llm_request_root", default=None
)

# Google 原生协议 includeThoughts 覆写：
# None = 按 compact.json 的 google_include_thoughts 决定（默认 False）；
# True = 探针强制开启；False = 运行期熔断降级关闭。
GOOGLE_THOUGHTS_OVERRIDE: contextvars.ContextVar[bool | None] = contextvars.ContextVar(
    "ava_llm_google_thoughts_override", default=None
)

# 最近一次 chat_complete 发往 Google 原生协议时实际是否附带了 includeThoughts=True，及对应模型名
LAST_GOOGLE_INCLUDE_THOUGHTS: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "ava_llm_last_google_include_thoughts", default=False
)

LAST_GOOGLE_THOUGHTS_MODEL: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "ava_llm_last_google_thoughts_model", default=None
)

# 统一运行态观测钩子：序列化完请求体发包前 / 收到 SSE 响应头时触发（保持 chat_complete 固定签名不变）
ON_REQUEST_SENT: contextvars.ContextVar[Callable[[dict[str, Any]], None] | None] = contextvars.ContextVar(
    "ava_llm_on_request_sent", default=None
)

ON_RESPONSE_HEADERS: contextvars.ContextVar[Callable[[dict[str, Any]], None] | None] = contextvars.ContextVar(
    "ava_llm_on_response_headers", default=None
)

# 最近一次 load_llm_config() 因已登录凭据异常（如 OAuth 过期且续期失败）而返回 None 时的具体原因
_LAST_CONFIG_ERROR: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "ava_llm_last_config_error", default=None
)

def last_llm_config_error() -> str | None:
    """最近一次 `load_llm_config()` 因认证凭据异常而返回 None 时的原因；常规缺配置/缺密钥为 None。"""
    return _LAST_CONFIG_ERROR.get()

def emit_text_delta(text: str) -> None:
    if not text:
        return
    cb = ON_TEXT_DELTA.get()
    if cb is not None:
        cb(text)

def emit_thinking_delta(text: str) -> None:
    if not text:
        return
    cb = ON_THINKING_DELTA.get()
    if cb is not None:
        cb(text)

def mark_stream_progress() -> None:
    cb = ON_STREAM_PROGRESS.get()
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

# 模型按用途分层（ADR-0023 + M3 认知模态分工）：档位由调用所在的 scope / 调用点查表写死，**不看内容**。
PURPOSES = ("reasoning", "writing", "visual_motion", "light")

# 认知模态专档（writing / visual_motion）未单配时先回落到通用强档 reasoning，再回落到单一 model；
# light（及未登记用途名）直接回落到单一 model，保证仅配 reasoning 的旧配置不会把轻量请求静默升级成强模型。
_REASONING_FALLBACK_PURPOSES: frozenset[str] = frozenset({"writing", "visual_motion"})

SCOPE_PURPOSE: dict[str, str] = {
    "idea": "writing",
    "creative": "writing",
    "asset": "visual_motion",
    "project": "reasoning",
    "pipeline": "light",
}

# 宿主内部档位标记：只进会话史，进请求体前由 _wire_messages 一律删除。
_TIER_KEY = "_ava_tier"

# D65（§3.4，红队 F1）：收尾指令消息的内部标记——老化的边界扫描跳过它，否则收尾总结会在
# 「刚拿到的大结果」被老化、且 tool_choice=none 禁止重读的双重 degradation 下生成。
WRAPUP_KEY = "_ava_wrapup"

# D79：回合中途送达的排队消息（照 Pi 的 steering）的内部标记——老化边界扫描跳过它，否则回合中途
# 插一条用户消息会把本回合前半段、模型正在用的工具结果当成旧回合换成占位串
STEER_KEY = "_ava_steer"

# D90：view_image 结果消息上的图片引用（路径 + sha），附图由 vision.attach_images 在请求时投影
IMAGE_KEY = vision.IMAGE_KEY

# 图片区域批注元数据（只存路径/归一化坐标/评论，不落盘 base64；本回合请求时由 vision.attach_images 投影）
ANNOTATIONS_KEY = vision.ANNOTATIONS_KEY

# M1 / ADR-0034：inspect_media 结果消息上的媒体引用（路径 + 窗口 + sha），媒体体由 media.attach_media 在请求时投影
MEDIA_KEY = media.MEDIA_KEY

# 进请求体前一律删除的宿主内部字段：档位 + D62 压缩标记（摘要 / 一次性重注入卡）+ D65 收尾标记 + D79 排队标记
# + D90 图片引用 + 图片区域批注元数据 + M1 媒体引用 + 状态卡身份键 + D172 工作文件同步标记
_INTERNAL_KEYS = frozenset({
    _TIER_KEY, COMPACT_KEY, WRAPUP_KEY, STEER_KEY, IMAGE_KEY, ANNOTATIONS_KEY, MEDIA_KEY,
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
    if not RATE_LIMIT_RE.search(combined) and CONTEXT_OVERFLOW_RE.search(combined):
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
        base_specs = auth.known_providers_for_base_url(self.base_url)
        if any(sp.id == spec.id for sp in base_specs):
            return wire
        if spec.api_protocol == self.api_protocol and self.api_protocol in auth.EXCLUSIVE_API_PROTOCOLS:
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
        """用途 → 模型名（向后兼容旧两档/单模型配置）。

        - `purpose=None` → 单一 `model`；
        - `writing` / `visual_motion` → `models[purpose]` → `models["reasoning"]` → `model`；
        - `reasoning` / `light` / 其余未登记用途 → `models[purpose]` → `model`。
        """
        if purpose is None:
            return self.model
        direct = (self.models.get(purpose) or "").strip()
        if direct:
            return direct
        if purpose in _REASONING_FALLBACK_PURPOSES:
            reasoning = (self.models.get("reasoning") or "").strip()
            if reasoning:
                return reasoning
        return self.model

    @property
    def tiering_active(self) -> bool:
        """任两档解析出的实际模型不同即算分档生效（不再局限于 reasoning != light）。"""
        return len({self.model_for(p) for p in PURPOSES}) > 1

def _parse_models(data: dict[str, Any], cfg_file: Path) -> dict[str, str]:
    """解析 models 段（ADR-0023 / Spec 7 §2.7 回落表）：非法即**整段作废**，不半信半疑。"""
    raw = data.get("models")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        _warn_once(cfg_file, "models-shape", "models 段不是对象，整段作废，全部用途都回落到 model")
        return {}
    if set(raw) - set(PURPOSES) or any(not isinstance(v, str) for v in raw.values()):
        _warn_once(
            cfg_file, "models-keys",
            f"models 段含未知键或非字符串值，整段作废，全部用途都回落到 model（合法键: {list(PURPOSES)}）",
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
            norm_base = auth.norm_base_url(base_url)
            norm_default = auth.norm_base_url(spec.default_base_url)
            norm_cred = auth.norm_base_url(cred_base)
            want_host = auth.norm_host(base_url)
            spec_hosts = {auth.norm_host(spec.default_base_url), auth.norm_host(cred_base)} - {None}
            spec_urls = {norm_default, norm_cred} - {""}
            foreign_host = bool(want_host and want_host not in spec_hosts)
            other_provider_url = auth.url_belongs_to_other_provider(norm_base, spec, spec_urls)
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
            norm_eff = auth.norm_base_url(eff_base)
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
            "  1. 01-topic.md：番 / 类型 / 锚点（杂谈另须张力）是否填齐（张力不许代填）；\n"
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

def wire_messages(messages: list[dict[str, Any]], purpose: str | None) -> list[dict[str, Any]]:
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

def merge_extra_headers(headers: dict[str, str], extra_headers: dict[str, str] | None) -> dict[str, str]:
    """合并附加请求头，但禁止覆写或注入鉴权 / Content-Type 头（D170 安全底线）。"""
    if not extra_headers:
        return headers
    for k, v in extra_headers.items():
        if k.lower() in _PROTECTED_AUTH_HEADERS:
            continue
        headers[k] = v
    return headers

def stream_error(err: Any) -> LLMError:
    """流里的 `data: {"error": …}`：按其中的状态码分类，与 HTTPError 同一套可重试口径（D93）。"""
    info = err if isinstance(err, dict) else {"message": err}
    code = info.get("code", info.get("status"))
    try:
        num = int(code)
    except (TypeError, ValueError):
        num = None
    retryable = num is not None and (num in RETRYABLE_HTTP or num >= 500)
    raw_msg = str(info.get("message", info))[:200]
    return LLMError(
        f"LLM 流式响应报错 {code}: {raw_msg}",
        retryable=retryable,
        status_code=num,
        raw_detail=raw_msg,
    )

def content_text(content: Any) -> str:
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

GOOGLE_PROTOCOLS = frozenset({"google-generative-ai", "google-vertex"})

_CLAUDE_SIG_PROTOCOLS = frozenset({"anthropic-messages", "bedrock-converse-stream"})

def is_foreign_thinking_sig(tb: dict[str, Any], target_protocol: str) -> bool:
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

def stamp_sig_provenance(msg: dict[str, Any], cfg: LLMConfig, purpose: str | None) -> dict[str, Any]:
    """为响应中的加密思考签名标注来源协议与模型，切模型或跨协议时严格隔离异源签名。"""
    proto = cfg.api_protocol
    if proto not in GOOGLE_PROTOCOLS and proto not in _CLAUDE_SIG_PROTOCOLS:
        return msg
    model_id = cfg.wire_model_for(purpose)
    if proto in GOOGLE_PROTOCOLS:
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
    if cfg.api_protocol not in GOOGLE_PROTOCOLS:
        return msg
    return stamp_sig_provenance(msg, cfg, purpose)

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
                auth.accepts_slashed_wire_models(cfg_spec) or target in cfg_spec.default_models
            ):
                return cfg
        else:
            base_specs = auth.known_providers_for_base_url(cfg.base_url)
            if base_specs:
                if any(
                    sp.id == spec.id
                    or auth.accepts_slashed_wire_models(sp)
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
            and cfg.api_protocol in auth.EXCLUSIVE_API_PROTOCOLS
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

def resolve_config_for_purpose(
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

def parse_tool_args(raw: Any) -> dict[str, Any]:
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

# D174 / D175：防重拦截报文统一前缀（供 session.is_duplicate_tool_result 在历史回放中识别，严守 S9-R1）
DUPLICATE_ERROR_PREFIX = "重复调用："

# D176：人类审批卡拒绝的统一错误前缀（供 session.is_human_rejected_tool_result 识别并对齐「已拒绝」状态词，不改模型看到的 JSON）
HUMAN_REJECT_ERROR_PREFIX = "人类拒绝执行该工具调用"

# D175：同一去重周期内单个 dedup_key 因本回合上下文老化最多释放的次数（初读 + 最多 2 次重读 = 3 次执行）。
# D166 已取消交互会话 50 轮检查点：若单条超大结果触发 keep_recent_batches=0 自环，或两条大结果在 k=1 下交替老化乒乓，
# 无上限会演变为无限原地死循环；上限 2 次兼顾长调研回合的合法重读与自动止损（人批 / write_episode_file 成功后清零）。
MAX_AGED_DEDUP_RELEASES = 2

# ---- 回合内上下文防爆仓护栏 ----

# 与 compact.py DEFAULT_WORKING_SOFT_RATIO / HARD_RATIO 同口径（小窗沿用 75%/95%，大窗受 180k/280k 有效工作上限封顶）
INTRA_TURN_AGE_RATIO = 0.75

INTRA_TURN_HARD_RATIO = 0.95

EST_TOKENS_PER_IMAGE = 2_000

# Layer 4 大载荷首包超时护栏（2026-12-05 春物事故实证：1.12 MB 载荷连续 3×300s 首包超时空转 17 分钟）：
# 载荷超过 200 KB（或 10 万字符）且首包 0 字节超时时，绝不原样盲重发 3 次，最多减重重试 1 次（须实测减重 ≥20%），
# 否则立即诚实失败；触发超时/溢出后的收尾调用强制 k=0 瘦身 + 单次上限 90 s + 0 重试，封堵二次卡死。
TIMEOUT_SLIM_BYTES = 200_000

TIMEOUT_SLIM_CHARS = 100_000

TIMEOUT_SLIM_MIN_REDUCTION_RATIO = 0.20

WRAPUP_SLIM_TIMEOUT_S = 90.0

CONTEXT_OVERFLOW_RE = re.compile(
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

RATE_LIMIT_RE = re.compile(
    r"(?:HTTP\s+429\b|tokens?\s+per\s+min(?:ute)?\b|\bTPM\b|rate[ _-]?limit)",
    re.IGNORECASE,
)
