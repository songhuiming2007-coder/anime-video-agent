"""OpenAI Chat Completions 与 Codex Responses 线协议请求构造与 SSE 流式组装。"""

from __future__ import annotations
import hashlib
import json
from collections.abc import Iterator
from typing import Any
from pipeline.agent import media_caps, model_switch
from . import settings


def assemble_stream(lines: Iterator[str]) -> tuple[dict[str, Any], dict[str, Any] | None]:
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
            raise settings.LLMError(f"LLM 流式响应行非 JSON: {exc}") from None
        if not isinstance(chunk, dict):
            raise settings.LLMError("LLM 流式响应行不是对象")
        if chunk.get("error") is not None:
            raise settings.stream_error(chunk["error"])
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
                        settings.mark_stream_progress()
                        if key == "content":
                            settings.emit_text_delta(val)
                        else:
                            settings.emit_thinking_delta(val)
            elif key == "tool_calls":
                saw_calls = True
                if val:
                    settings.mark_stream_progress()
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
        raise settings.LLMError("LLM 流式响应中途断开（没有 [DONE] 也没有 finish_reason）", retryable=True)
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

def codex_request(
    cfg: settings.LLMConfig,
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
            t = settings.content_text(msg.get("content"))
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
            txt = settings.content_text(msg.get("content"))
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
                "output": settings.content_text(msg.get("content")),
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
                    elif isinstance(part, dict) and part.get("type") == media_caps.MEDIA_PART_TYPE:
                        media_caps.assert_media_capability(
                            cfg,
                            purpose,
                            str(part.get("kind") or ""),
                            mime_type=str(part.get("mime_type") or ""),
                            error_cls=settings.LLMError,
                        )
                        raise settings.LLMError(
                            f"协议 {cfg.api_protocol}（模型 {model_name}）不支持内联音视频输入，请切换至原生多模态模型",
                            retryable=False,
                            error_kind=media_caps.MEDIA_UNSUPPORTED_ERROR_KIND,  # type: ignore[arg-type]
                        )
                    elif isinstance(part, dict):
                        content_parts.append({"type": "input_text", "text": str(part.get("text") or "")})
            else:
                content_parts.append({"type": "input_text", "text": settings.content_text(raw_c)})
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
    settings.merge_extra_headers(headers, cfg.extra_headers)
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

def codex_json_to_message(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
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

def assemble_codex_stream(lines: Iterator[str]) -> tuple[dict[str, Any], dict[str, Any] | None]:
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
            raise settings.LLMError(f"Codex 流式响应行非 JSON: {exc}") from None
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type")
        if etype in ("error", "response.failed"):
            err = ev.get("error") or (ev.get("response") or {}).get("error") or ev
            raise settings.stream_error(err)
        if etype == "response.output_text.delta":
            t_chunk = str(ev.get("delta") or "")
            texts.append(t_chunk)
            if t_chunk:
                settings.mark_stream_progress()
                settings.emit_text_delta(t_chunk)
        elif etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            r_chunk = str(ev.get("delta") or "")
            thinkings.append(r_chunk)
            if r_chunk:
                settings.mark_stream_progress()
                settings.emit_thinking_delta(r_chunk)
        elif etype == "response.output_item.added":
            item = ev.get("item") or {}
            if item.get("type") == "function_call":
                settings.mark_stream_progress()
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
                    settings.mark_stream_progress()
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
                return codex_json_to_message(resp_obj)[0], usage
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
        raise settings.LLMError("Codex 流式响应中途断开（缺少 response.completed）", retryable=True)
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

def completions_request(
    cfg: settings.LLMConfig,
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
        raw_c = clean.get("content")
        if isinstance(raw_c, list) and any(
            isinstance(p, dict) and p.get("type") == media_caps.MEDIA_PART_TYPE for p in raw_c
        ):
            oai_parts: list[Any] = []
            for part in raw_c:
                if isinstance(part, dict) and part.get("type") == media_caps.MEDIA_PART_TYPE:
                    kind = str(part.get("kind") or "")
                    mime = str(part.get("mime_type") or "")
                    b64 = str(part.get("data") or "")
                    media_caps.assert_media_capability(
                        cfg, purpose, kind, mime_type=mime, error_cls=settings.LLMError
                    )
                    if not b64:
                        raise settings.LLMError(
                            f"媒体载荷为空，无法发往 {cfg.wire_model_for(purpose)}（kind={kind}, mime={mime}）",
                            retryable=False,
                            error_kind=media_caps.MEDIA_ERROR_KIND,  # type: ignore[arg-type]
                        )
                    fmt = media_caps.openai_input_audio_format(mime)
                    if kind != "audio" or fmt is None:
                        raise settings.LLMError(
                            f"OpenAI 协议不支持该媒体格式（kind={kind}, mime={mime}）；仅支持 wav/mp3 音频",
                            retryable=False,
                            error_kind=media_caps.MEDIA_UNSUPPORTED_ERROR_KIND,  # type: ignore[arg-type]
                        )
                    oai_parts.append({"type": "input_audio", "input_audio": {"data": b64, "format": fmt}})
                else:
                    oai_parts.append(part)
            clean["content"] = oai_parts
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
    settings.merge_extra_headers(headers, cfg.extra_headers)
    return payload, headers

def completions_json_to_message(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    usage = body.get("usage") if isinstance(body, dict) else None
    try:
        return body["choices"][0]["message"], usage if isinstance(usage, dict) else None
    except (KeyError, IndexError, TypeError) as exc:
        raise settings.LLMError(f"LLM 响应缺少 choices[0].message: {exc}") from None
