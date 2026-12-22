"""AWS Bedrock Converse 线协议适配与 SigV4 签名。"""

from __future__ import annotations
import configparser
import datetime
import hashlib
import hmac
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from pipeline.agent import media_caps
from . import settings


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
    raise settings.LLMError("Amazon Bedrock 缺少 Bearer Token 或 AWS IAM Access Key / Profile")

def sign_aws_v4(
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

def bedrock_request(
    cfg: settings.LLMConfig,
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
            t = settings.content_text(msg.get("content"))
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
                            if settings.is_foreign_thinking_sig(tb, "bedrock-converse-stream")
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
            txt = settings.content_text(msg.get("content"))
            if txt:
                blocks.append({"text": txt})
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                blocks.append({
                    "toolUse": {
                        "toolUseId": str(call.get("id") or ""),
                        "name": str(fn.get("name") or ""),
                        "input": settings.parse_tool_args(fn.get("arguments")),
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
                        "content": [{"text": settings.content_text(msg.get("content"))}],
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
                    elif isinstance(part, dict) and part.get("type") == media_caps.MEDIA_PART_TYPE:
                        media_caps.assert_media_capability(
                            cfg,
                            purpose,
                            str(part.get("kind") or ""),
                            mime_type=str(part.get("mime_type") or ""),
                            error_cls=settings.LLMError,
                        )
                        raise settings.LLMError(
                            f"Amazon Bedrock Converse 协议（模型 {model_name}）不支持视频/音频内联输入，请切换至原生多模态模型",
                            retryable=False,
                            error_kind=media_caps.MEDIA_UNSUPPORTED_ERROR_KIND,  # type: ignore[arg-type]
                        )
                    elif isinstance(part, dict) and part.get("text"):
                        u_blocks.append({"text": str(part["text"])})
            else:
                u_blocks.append({"text": settings.content_text(raw_c) or " "})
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
    settings.merge_extra_headers(headers, cfg.extra_headers)
    return payload, headers

def bedrock_json_to_message(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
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

def bedrock_stream_unsupported(lines: Iterator[str]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    raise settings.LLMError("Amazon Bedrock Converse 协议当前仅支持 JSON 响应，不支持 text/event-stream 流式帧")
