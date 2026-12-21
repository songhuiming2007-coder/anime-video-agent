"""Google Generative AI / Vertex AI 线协议适配、JWT 鉴权与思维流解析。"""

from __future__ import annotations
import base64
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from pipeline.agent import media_caps, model_switch
from pipeline.agent.compact import (
    CompactConfigError,
    load_compact_config,
)
from . import settings


_GOOGLE_TOKEN_CACHE: dict[tuple[str, int], tuple[str, float]] = {}

_GOOGLE_TOKEN_LOCK = threading.Lock()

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
        raise settings.LLMError(f"Google Vertex 凭据 token_uri 格式非法：{token_uri!r}")
    if parsed.scheme == "https" and host in _ALLOWED_VERTEX_TOKEN_HOSTS:
        return clean
    if _ALLOW_LOOPBACK_VERTEX_TOKEN_URI and parsed.scheme in ("http", "https") and host in ("127.0.0.1", "localhost", "::1"):
        return clean
    raise settings.LLMError(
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
        raise settings.LLMError(f"未找到 Google Vertex 凭据文件：{cred_path}")
    try:
        st = cred_path.stat()
    except OSError as exc:
        raise settings.LLMError(f"读取 Google 凭据文件状态失败: {exc}") from None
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
        raise settings.LLMError(f"读取 Google 凭据 JSON 失败: {exc}") from None
    if not isinstance(info, dict):
        raise settings.LLMError("Google 凭据文件格式错误")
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
            raise settings.LLMError(f"Google Vertex 服务账号签名需要 cryptography 依赖: {exc}") from None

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
        raise settings.LLMError(f"不支持的 Google 凭据类型：{ctype or 'unknown'}")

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
        raise settings.LLMError(f"获取 Google OAuth 访问令牌失败: {exc}") from None
    access_token = str(tok.get("access_token") or "").strip()
    if not access_token:
        raise settings.LLMError("Google OAuth 未返回 access_token")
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

def uses_google_thinking_level(model_id: str, entry: Any = None) -> bool:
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
    eff = override if override is not None else settings.GOOGLE_THOUGHTS_OVERRIDE.get()
    if eff is False:
        return False
    if eff is True:
        return True
    return bool(entry is not None and getattr(entry, "google_include_thoughts", False))

def google_thinking_config(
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
    effective_root = root if root is not None else settings.REQUEST_ROOT.get()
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
        if uses_google_thinking_level(model_id, entry):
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

def google_request(
    cfg: settings.LLMConfig,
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
            t = settings.content_text(msg.get("content"))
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
                    is_google_sig = sig_proto in settings.GOOGLE_PROTOCOLS and sig_model == model_id
                    sig = str(raw_sig) if (raw_sig and is_google_sig) else None
                    t_text = str(tb.get("thinking") or "")
                    if not t_text and not sig:
                        continue
                    p: dict[str, Any] = {"thought": True, "text": t_text}
                    if sig:
                        p["thoughtSignature"] = sig
                    parts.append(p)
            txt = settings.content_text(msg.get("content"))
            text_sig_proto = msg.get("_ava_text_sig_protocol")
            text_sig_model = msg.get("_ava_text_sig_model")
            raw_text_sig = msg.get("text_thought_signature")
            text_sig = (
                str(raw_text_sig)
                if (
                    raw_text_sig
                    and (not text_sig_proto or text_sig_proto in settings.GOOGLE_PROTOCOLS)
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
                    "args": settings.parse_tool_args(fn.get("arguments")),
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
                "response": {"output": settings.content_text(msg.get("content"))},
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
                    elif isinstance(part, dict) and part.get("type") == media_caps.MEDIA_PART_TYPE:
                        kind = str(part.get("kind") or "")
                        mime = str(part.get("mime_type") or "")
                        b64 = str(part.get("data") or "")
                        media_caps.assert_media_capability(
                            cfg, purpose, kind, mime_type=mime, error_cls=settings.LLMError
                        )
                        if not b64:
                            raise settings.LLMError(
                                f"媒体载荷为空，无法发往 {model_id}（kind={kind}, mime={mime}）",
                                retryable=False,
                                error_kind=media_caps.MEDIA_ERROR_KIND,  # type: ignore[arg-type]
                            )
                        u_parts.append({"inlineData": {"mimeType": mime, "data": b64}})
                    elif isinstance(part, dict) and part.get("text"):
                        u_parts.append({"text": str(part["text"])})
            else:
                u_parts.append({"text": settings.content_text(raw_c)})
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
    thinking_cfg = google_thinking_config(model_id, lvl)
    if thinking_cfg is not None:
        payload["generationConfig"] = {"thinkingConfig": thinking_cfg}
    settings.LAST_GOOGLE_INCLUDE_THOUGHTS.set(bool(thinking_cfg and thinking_cfg.get("includeThoughts")))
    settings.LAST_GOOGLE_THOUGHTS_MODEL.set(model_id)

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if cfg.api_protocol == "google-vertex" and not cfg.api_key:
        bearer = _google_vertex_bearer_token(cfg.extra_config)
        headers["Authorization"] = f"Bearer {bearer}"
    elif cfg.api_key:
        headers["x-goog-api-key"] = cfg.api_key
    settings.merge_extra_headers(headers, cfg.extra_headers)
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
                settings.mark_stream_progress()
            if part.get("thought"):
                thinkings.append(t_str)
                if emit_delta and t_str:
                    settings.emit_thinking_delta(t_str)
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
                    settings.emit_text_delta(t_str)
                if sig and state is not None:
                    state["text_signature"] = sig
                last_kind = "text"
        elif isinstance(part.get("functionCall"), dict):
            if emit_delta:
                settings.mark_stream_progress()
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
        raise settings.stream_error(ev["error"])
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
        raise settings.LLMError(
            f"Gemini 返回异常终止 ({finish_reason}){suffix}",
            retryable=True,
            error_kind="malformed",
        )

    if not content_text and not calls:
        if block_reason:
            suffix = f": {block_msg}" if block_msg else ""
            raise settings.LLMError(f"Gemini 拒绝请求 ({block_reason}){suffix}", retryable=False, error_kind="other")
        if finish_reason in _GOOGLE_BLOCKED_FINISH_REASONS:
            suffix = f": {finish_msg}" if finish_msg else ""
            raise settings.LLMError(f"Gemini 终止输出 ({finish_reason}){suffix}", retryable=False, error_kind="other")
        if finish_reason and finish_reason != "STOP":
            suffix = f": {finish_msg}" if finish_msg else ""
            raise settings.LLMError(
                f"Gemini 返回异常终止 ({finish_reason}){suffix}",
                retryable=True,
                error_kind="empty_response",
            )
        raise settings.LLMError("Gemini 返回空响应", retryable=True, error_kind="empty_response")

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

def google_json_to_message(body: dict[str, Any] | list[Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    chunks = body if isinstance(body, list) else [body]
    state = _new_google_state()
    for chunk in chunks:
        if isinstance(chunk, dict):
            _consume_google_event(chunk, state)
    return _finalize_google_message(state)

def assemble_google_stream(lines: Iterator[str]) -> tuple[dict[str, Any], dict[str, Any] | None]:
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
            raise settings.LLMError(f"Gemini 流式响应行非 JSON: {exc}", error_kind="malformed") from None
        if not isinstance(ev, dict):
            continue
        saw_event = True
        _consume_google_event(ev, state, emit_delta=True)
    if not saw_event:
        raise settings.LLMError("Gemini 流式响应未收到有效数据", retryable=True, error_kind="empty_response")
    if state["finish_reason"] is None and not state["block_reason"]:
        raise settings.LLMError("Gemini 流式响应中途断开（缺少 finishReason）", retryable=True, error_kind="network")
    return _finalize_google_message(state)
