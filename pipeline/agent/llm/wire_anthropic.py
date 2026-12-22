"""Anthropic Messages 线协议请求构造与 SSE 流式组装。"""

from __future__ import annotations
import json
from collections.abc import Iterator
from typing import Any
from pipeline.agent import media_caps
from . import settings


def _anthropic_content_blocks(
    content: Any,
    *,
    cfg: settings.LLMConfig | None = None,
    purpose: str | None = None,
) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return [{"type": "text", "text": settings.content_text(content)}]
    blocks: list[dict[str, Any]] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == media_caps.MEDIA_PART_TYPE:
            if cfg is not None:
                media_caps.assert_media_capability(
                    cfg,
                    purpose,
                    str(item.get("kind") or ""),
                    mime_type=str(item.get("mime_type") or ""),
                    error_cls=settings.LLMError,
                )
            raise settings.LLMError(
                "Anthropic Messages 协议不支持视频/音频内联输入，请切换至原生多模态模型或改用 view_image 查看关键帧",
                retryable=False,
                error_kind=media_caps.MEDIA_UNSUPPORTED_ERROR_KIND,  # type: ignore[arg-type]
            )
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

def anthropic_request(
    cfg: settings.LLMConfig,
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
            t = settings.content_text(msg.get("content"))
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
                        if settings.is_foreign_thinking_sig(tb, "anthropic-messages"):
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
            txt = settings.content_text(msg.get("content"))
            if txt:
                blocks.append({"type": "text", "text": txt})
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                blocks.append({
                    "type": "tool_use",
                    "id": str(call.get("id") or ""),
                    "name": str(fn.get("name") or ""),
                    "input": settings.parse_tool_args(fn.get("arguments")),
                })
            _append_anthropic_msg(anth_msgs, "assistant", blocks or [{"type": "text", "text": ""}])
        elif role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": str(msg.get("tool_call_id") or ""),
                "content": settings.content_text(msg.get("content")),
            }
            _append_anthropic_msg(anth_msgs, "user", [block])
        else:
            _append_anthropic_msg(
                anth_msgs, "user", _anthropic_content_blocks(msg.get("content"), cfg=cfg, purpose=purpose)
            )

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
    settings.merge_extra_headers(headers, cfg.extra_headers)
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

def anthropic_json_to_message(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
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

def assemble_anthropic_stream(lines: Iterator[str]) -> tuple[dict[str, Any], dict[str, Any] | None]:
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
            raise settings.LLMError(f"Anthropic 流式响应行非 JSON: {exc}") from None
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type")
        if etype == "error":
            raise settings.stream_error(ev.get("error") or ev)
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
                settings.mark_stream_progress()
                settings.emit_text_delta(str(blk["text"]))
            elif btype == "thinking" and blk.get("thinking"):
                settings.mark_stream_progress()
                settings.emit_thinking_delta(str(blk["thinking"]))
            elif btype == "tool_use":
                settings.mark_stream_progress()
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
                    settings.mark_stream_progress()
                    settings.emit_text_delta(t_chunk)
            elif dtype == "thinking_delta":
                t_chunk = str(delta.get("thinking") or "")
                slot["thinking"].append(t_chunk)
                if t_chunk:
                    settings.mark_stream_progress()
                    settings.emit_thinking_delta(t_chunk)
            elif dtype == "signature_delta":
                slot.setdefault("signature", []).append(str(delta.get("signature") or ""))
            elif dtype == "input_json_delta":
                p_json = str(delta.get("partial_json") or "")
                slot["input_parts"].append(p_json)
                if p_json:
                    settings.mark_stream_progress()
        elif etype == "message_delta":
            u = ev.get("usage")
            if isinstance(u, dict):
                usage_raw.update(u)
        elif etype == "message_stop":
            ended = True
    if not ended:
        raise settings.LLMError("Anthropic 流式响应中途断开（缺少 message_stop）", retryable=True)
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
