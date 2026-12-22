"""多模态音视频能力矩阵与发包前硬守卫（M1 / ADR-0034）。

设计原则（保守 fail-closed）：
- 缺省一律 `supports_video=False, supports_audio=False`；
- 绝不假定任意 OpenAI 兼容反代/中转支持视频或音频（即使模型名像 Gemini）；
- 仅对协议线格式明确支持且经文档/实证确认的原生协议家族开启：
  1. Google 原生 `google-generative-ai` / `google-vertex` 上的 Gemini 2.x/3.x/4.x+（video + audio，`inlineData`）；
  2. OpenAI `openai-completions` 官方端点上的音频专用模型（`gpt-4o-audio-preview*` /
     `gpt-4o-mini-audio-preview*` / `gpt-audio*`，仅 wav/mp3，`input_audio`）；
- `anthropic-messages`、`bedrock-converse-stream`、`openai-responses`、`openai-codex-responses`、
  `azure-openai-responses`、`mistral-conversations` 一律显式拒收内联音视频，绝不静默丢弃。
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

GOOGLE_MEDIA_PROTOCOLS: frozenset[str] = frozenset({
    "google-generative-ai",
    "google-vertex",
})

OPENAI_AUDIO_PROTOCOLS: frozenset[str] = frozenset({
    "openai-completions",
})

GOOGLE_VIDEO_MIMES: frozenset[str] = frozenset({
    "video/mp4",
    "video/quicktime",
    "video/webm",
})

GOOGLE_AUDIO_MIMES: frozenset[str] = frozenset({
    "audio/wav",
    "audio/x-wav",
    "audio/mpeg",
    "audio/mp3",
    "audio/mp4",
    "audio/x-m4a",
    "audio/flac",
})

OPENAI_AUDIO_MIMES: frozenset[str] = frozenset({
    "audio/wav",
    "audio/x-wav",
    "audio/mpeg",
    "audio/mp3",
})

_OPENAI_AUDIO_FMT_BY_MIME: dict[str, str] = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
}

_GEMINI_MULTIMODAL_RE = re.compile(
    r"^gemini-(?:[2-9](?:\.\d+)?|flash-latest|pro-latest|flash-lite-latest"
    r"|helium|neon|carbon|hydrogen|argon|omni)(?:$|[-_])",
    re.IGNORECASE,
)

_GEMINI_NON_MEDIA_RE = re.compile(
    r"(?:^|[-_])(?:embedding|imagen|veo|aqa|tts|bison|gecko"
    r"|transcribe|computer-use|robotics|nano-banana)(?:$|[-_0-9])|-image(?:$|-)",
    re.IGNORECASE,
)

_OPENAI_AUDIO_MODEL_RE = re.compile(
    r"^(?:gpt-4o(?:-[a-z0-9.]+)?-audio-preview|gpt-audio)(?:$|-)",
    re.IGNORECASE,
)

# 官方 Google Vertex AI 端点（全局 aiplatform.googleapis.com、区域 <loc>-aiplatform.googleapis.com 与子域 *.aiplatform.googleapis.com）
_GOOGLE_VERTEX_HOST_RE = re.compile(
    r"^(?:aiplatform|[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?-aiplatform"
    r"|[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.aiplatform)"
    r"\.googleapis\.com$"
)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})

MEDIA_PART_TYPE = "media_inline"
MEDIA_UNSUPPORTED_ERROR_KIND = "media_unsupported"
MEDIA_ERROR_KIND = "media_error"
NON_WRAPUP_MEDIA_ERROR_KINDS: frozenset[str] = frozenset({
    MEDIA_UNSUPPORTED_ERROR_KIND,
    MEDIA_ERROR_KIND,
})


@dataclass(frozen=True)
class MediaCapabilities:
    """给定配置与用途解析出的音视频模态能力快照。"""

    supports_video: bool = False
    supports_audio: bool = False
    video_mimes: frozenset[str] = frozenset()
    audio_mimes: frozenset[str] = frozenset()
    protocol: str = ""
    model: str = ""
    reason: str = ""


@dataclass(frozen=True)
class CapabilityDecision:
    """针对具体媒体类型（及可选 MIME）的能力核查结果。"""

    supported: bool
    kind: str
    protocol: str
    model: str
    reason: str
    hint: str = ""


def _parse_override(extra_config: Any, key: str) -> bool | None:
    if not isinstance(extra_config, dict) or key not in extra_config:
        return None
    raw = extra_config.get(key)
    if isinstance(raw, bool):
        return raw
    s = str(raw or "").strip().lower()
    if s in _TRUTHY:
        return True
    if s in _FALSY:
        return False
    return None


def _normalize_bare_model(model: str) -> str:
    bare = str(model or "").strip()
    if "/models/" in bare:
        bare = bare.rsplit("/models/", 1)[1]
    elif bare.startswith("models/"):
        bare = bare[len("models/") :]
    return bare.strip()


def effective_wire_model(cfg: Any, purpose: str | None = None) -> str:
    """提取配置发往上游的真实模型名（鸭子类型，不反向导入 llm 子模块）。"""
    if cfg is None:
        return ""
    wire_fn = getattr(cfg, "wire_model_for", None)
    if callable(wire_fn):
        return str(wire_fn(purpose) or "").strip()
    model_fn = getattr(cfg, "model_for", None)
    if callable(model_fn):
        return str(model_fn(purpose) or "").strip()
    return str(getattr(cfg, "model", "") or "").strip()


def _is_official_https_port(parsed: urllib.parse.ParseResult) -> bool:
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    return port in (None, 443)


def _is_official_openai_target(cfg: Any) -> bool:
    base_url = str(getattr(cfg, "base_url", "") or "").strip()
    if base_url:
        parsed = urllib.parse.urlparse(base_url)
        host = (parsed.hostname or "").lower().rstrip(".")
        return _is_official_https_port(parsed) and host == "api.openai.com"
    provider = str(getattr(cfg, "provider", "") or "").strip().lower()
    return provider == "openai"


def _is_official_google_target(cfg: Any, protocol: str) -> bool:
    base_url = str(getattr(cfg, "base_url", "") or "").strip()
    if not base_url:
        return True
    parsed = urllib.parse.urlparse(base_url)
    if not _is_official_https_port(parsed):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if protocol == "google-generative-ai":
        return host == "generativelanguage.googleapis.com"
    if protocol == "google-vertex":
        return bool(_GOOGLE_VERTEX_HOST_RE.match(host))
    return False


def _is_verified_gemini_media_model(model: str) -> bool:
    bare = _normalize_bare_model(model)
    if not bare:
        return False
    if _GEMINI_NON_MEDIA_RE.search(bare):
        return False
    return bool(_GEMINI_MULTIMODAL_RE.match(bare))


def _is_verified_openai_audio_model(model: str) -> bool:
    bare = _normalize_bare_model(model)
    if "/" in bare:
        bare = bare.rsplit("/", 1)[1]
    return bool(_OPENAI_AUDIO_MODEL_RE.match(bare))


def openai_input_audio_format(mime_type: str | None) -> str | None:
    """将 MIME 映射为 OpenAI Chat Completions `input_audio.format`（仅 wav / mp3）。"""
    norm = str(mime_type or "").split(";", 1)[0].strip().lower()
    return _OPENAI_AUDIO_FMT_BY_MIME.get(norm)


def resolve_capabilities(cfg: Any, purpose: str | None = None) -> MediaCapabilities:
    """按协议 + 模型（+ 受协议约束的显式 extra_config 覆写）解析音视频能力。"""
    protocol = str(getattr(cfg, "api_protocol", "") or "openai-completions").strip().lower()
    model = effective_wire_model(cfg, purpose)
    extra = getattr(cfg, "extra_config", None)
    video_override = _parse_override(extra, "media_supports_video")
    audio_override = _parse_override(extra, "media_supports_audio")

    if protocol in GOOGLE_MEDIA_PROTOCOLS:
        official_target = _is_official_google_target(cfg, protocol)
        default_ok = _is_verified_gemini_media_model(model) and official_target
        can_video = default_ok if video_override is None else video_override
        can_audio = default_ok if audio_override is None else audio_override
        if can_video or can_audio:
            reason = "Google 原生 Gemini 2.x/3.x+ 协议支持内联视频与音频（inlineData）"
        elif not official_target:
            base_url = str(getattr(cfg, "base_url", "") or "").strip()
            reason = (
                f"协议 {protocol} 指向非官方端点（{base_url}），保守默认关闭原生音视频能力"
                "（如需开启请在 extra_config 显式声明 media_supports_video / media_supports_audio）"
            )
        else:
            reason = f"Google 协议上的模型 {model or '<unknown>'} 不在已验证原生音视频模型列表内"
        return MediaCapabilities(
            supports_video=can_video,
            supports_audio=can_audio,
            video_mimes=GOOGLE_VIDEO_MIMES if can_video else frozenset(),
            audio_mimes=GOOGLE_AUDIO_MIMES if can_audio else frozenset(),
            protocol=protocol,
            model=model,
            reason=reason,
        )

    if protocol in OPENAI_AUDIO_PROTOCOLS:
        # OpenAI Chat Completions 无标准内联视频协议，即使显式覆写也不放行视频
        default_audio = _is_verified_openai_audio_model(model) and _is_official_openai_target(cfg)
        can_audio = default_audio if audio_override is None else audio_override
        reason = (
            "OpenAI Chat Completions 仅支持音频专用模型通过 input_audio 接收 wav/mp3（不支持视频）"
            if can_audio
            else f"协议 {protocol}（模型 {model or '<unknown>'}）未验证原生视频/音频能力（保守默认关闭）"
        )
        return MediaCapabilities(
            supports_video=False,
            supports_audio=can_audio,
            video_mimes=frozenset(),
            audio_mimes=OPENAI_AUDIO_MIMES if can_audio else frozenset(),
            protocol=protocol,
            model=model,
            reason=reason,
        )

    return MediaCapabilities(
        supports_video=False,
        supports_audio=False,
        video_mimes=frozenset(),
        audio_mimes=frozenset(),
        protocol=protocol,
        model=model,
        reason=f"协议 {protocol}（模型 {model or '<unknown>'}）不支持内联视频或音频输入",
    )


def supports_video(cfg: Any, purpose: str | None = None) -> bool:
    """当前配置与用途是否支持原生视频输入（保守默认 False）。"""
    return resolve_capabilities(cfg, purpose).supports_video


def supports_audio(cfg: Any, purpose: str | None = None) -> bool:
    """当前配置与用途是否支持原生音频输入（保守默认 False）。"""
    return resolve_capabilities(cfg, purpose).supports_audio


def check_media_capability(
    cfg: Any,
    purpose: str | None,
    kind: str,
    *,
    mime_type: str | None = None,
) -> CapabilityDecision:
    """发包前能力硬检查：返回结构化决策与面向用户的可执行切换建议。"""
    caps = resolve_capabilities(cfg, purpose)
    norm_kind = str(kind or "").strip().lower()
    norm_mime = str(mime_type or "").split(";", 1)[0].strip().lower()
    model_label = caps.model or "<未指定模型>"

    if norm_kind not in ("video", "audio"):
        return CapabilityDecision(
            supported=False,
            kind=norm_kind,
            protocol=caps.protocol,
            model=caps.model,
            reason=f"非法媒体模态 kind={kind!r}（仅支持 'video' 或 'audio'）",
        )

    if norm_kind == "video":
        if not caps.supports_video:
            hint = (
                "请切换至原生多模态模型与协议（如 Google 原生 google-generative-ai / google-vertex "
                "的 Gemini 2.5/3.x），或回落使用 view_image 查看关键帧/连切接缝图（如 splice-segN-seams.png）。"
            )
            return CapabilityDecision(
                supported=False,
                kind="video",
                protocol=caps.protocol,
                model=caps.model,
                reason=f"当前模型不支持原生视频输入（protocol={caps.protocol}, model={model_label}）。{hint}",
                hint=hint,
            )
        if norm_mime and norm_mime not in caps.video_mimes:
            hint = f"协议 {caps.protocol} 仅接受视频格式 {sorted(caps.video_mimes)}。"
            return CapabilityDecision(
                supported=False,
                kind="video",
                protocol=caps.protocol,
                model=caps.model,
                reason=f"当前协议不支持该视频 MIME（{norm_mime}；protocol={caps.protocol}, model={model_label}）。{hint}",
                hint=hint,
            )
        return CapabilityDecision(
            supported=True,
            kind="video",
            protocol=caps.protocol,
            model=caps.model,
            reason=caps.reason,
        )

    # norm_kind == "audio"
    if not caps.supports_audio:
        hint = (
            "请切换至支持原生音频的模型与协议（如 Google 原生 Gemini 2.5/3.x，或 OpenAI 官方 "
            "gpt-4o-audio-preview / gpt-audio），或由人工在本地播放核对。"
        )
        return CapabilityDecision(
            supported=False,
            kind="audio",
            protocol=caps.protocol,
            model=caps.model,
            reason=f"当前模型不支持原生音频输入（protocol={caps.protocol}, model={model_label}）。{hint}",
            hint=hint,
        )
    if norm_mime and norm_mime not in caps.audio_mimes:
        hint = (
            f"协议 {caps.protocol} 仅支持音频格式 {sorted(caps.audio_mimes)}；"
            "请改用 wav/mp3 或切换至 Google 原生 Gemini 协议。"
        )
        return CapabilityDecision(
            supported=False,
            kind="audio",
            protocol=caps.protocol,
            model=caps.model,
            reason=f"当前协议不支持该音频 MIME（{norm_mime}；protocol={caps.protocol}, model={model_label}）。{hint}",
            hint=hint,
        )
    return CapabilityDecision(
        supported=True,
        kind="audio",
        protocol=caps.protocol,
        model=caps.model,
        reason=caps.reason,
    )


def assert_media_capability(
    cfg: Any,
    purpose: str | None,
    kind: str,
    *,
    mime_type: str | None = None,
    error_cls: type[Exception] | None = None,
) -> CapabilityDecision:
    """校验不通过时立即抛非重试 `LLMError`（绝不静默降级或丢弃附件）。"""
    decision = check_media_capability(cfg, purpose, kind, mime_type=mime_type)
    if decision.supported:
        return decision
    exc_type = error_cls
    if exc_type is None:
        from pipeline.agent import llm as llm_facade

        exc_type = llm_facade.LLMError
    try:
        raise exc_type(decision.reason, retryable=False, error_kind=MEDIA_UNSUPPORTED_ERROR_KIND)  # type: ignore[call-arg]
    except TypeError:
        raise exc_type(decision.reason)


def iter_media_inline_parts(messages: Iterable[Any]) -> list[dict[str, Any]]:
    """提取消息列表中全部标准化内联媒体部件（`type == "media_inline"`）。"""
    found: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") == MEDIA_PART_TYPE:
                found.append(part)
    return found


def validate_messages_media_capability(
    cfg: Any,
    purpose: str | None,
    messages: Iterable[Any],
    *,
    error_cls: type[Exception] | None = None,
) -> None:
    """扫描待发消息中的全部 `media_inline` 部件并逐个做能力硬守卫。"""
    for part in iter_media_inline_parts(messages):
        assert_media_capability(
            cfg,
            purpose,
            str(part.get("kind") or ""),
            mime_type=str(part.get("mime_type") or ""),
            error_cls=error_cls,
        )
