"""pipeline.agent.llm: 多协议 LLM 客户端与工具调用状态机（纯 stdlib，零第三方网络依赖）。"""

from __future__ import annotations

import datetime
import urllib
import urllib.error
import urllib.parse
import urllib.request
from pipeline.agent.tools import ToolContext
from pipeline.pkg_facade import build_owner_map, install_facade
from . import settings, wire_openai, wire_anthropic, wire_google, wire_bedrock, transport, loop_types, loop

_SUBMODULES = (settings, wire_openai, wire_anthropic, wire_google, wire_bedrock, transport, loop_types, loop)
_COMPAT_ALIASES = {
    "_ANNOTATIONS_KEY": (settings, "ANNOTATIONS_KEY"),
    "_CONTEXT_OVERFLOW_RE": (settings, "CONTEXT_OVERFLOW_RE"),
    "_EST_TOKENS_PER_IMAGE": (settings, "EST_TOKENS_PER_IMAGE"),
    "_GOOGLE_PROTOCOLS": (settings, "GOOGLE_PROTOCOLS"),
    "_GOOGLE_THOUGHTS_OVERRIDE": (settings, "GOOGLE_THOUGHTS_OVERRIDE_impl"),
    "_IMAGE_KEY": (settings, "IMAGE_KEY"),
    "_LAST_GOOGLE_INCLUDE_THOUGHTS": (settings, "LAST_GOOGLE_INCLUDE_THOUGHTS"),
    "_LAST_GOOGLE_THOUGHTS_MODEL": (settings, "LAST_GOOGLE_THOUGHTS_MODEL"),
    "_LAST_USAGE": (settings, "LAST_USAGE_impl"),
    "_ON_REQUEST_SENT": (settings, "ON_REQUEST_SENT"),
    "_ON_RESPONSE_HEADERS": (settings, "ON_RESPONSE_HEADERS"),
    "_ON_STREAM_PROGRESS": (settings, "ON_STREAM_PROGRESS"),
    "_ON_TEXT_DELTA": (settings, "ON_TEXT_DELTA_impl"),
    "_ON_THINKING_DELTA": (settings, "ON_THINKING_DELTA_impl"),
    "_ORIG_CHAT_COMPLETE": (transport, "ORIG_CHAT_COMPLETE"),
    "_RATE_LIMIT_RE": (settings, "RATE_LIMIT_RE"),
    "_REQUEST_ROOT": (settings, "REQUEST_ROOT"),
    "_RETRYABLE_HTTP": (settings, "RETRYABLE_HTTP"),
    "_STOP_REASON_TEXT": (loop_types, "STOP_REASON_TEXT"),
    "_SYNTH_CHECKPOINT": (loop_types, "SYNTH_CHECKPOINT"),
    "_SYNTH_HUMAN_UNEXECUTED": (loop_types, "SYNTH_HUMAN_UNEXECUTED"),
    "_SYNTH_HUMAN_VOIDED": (loop_types, "SYNTH_HUMAN_VOIDED"),
    "_SYNTH_UNKNOWN": (loop_types, "SYNTH_UNKNOWN"),
    "_SYNTH_WRAPUP": (loop_types, "SYNTH_WRAPUP"),
    "_WRAPUP_KEY": (settings, "WRAPUP_KEY_impl"),
    "_anthropic_json_to_message": (wire_anthropic, "anthropic_json_to_message"),
    "_anthropic_request": (wire_anthropic, "anthropic_request"),
    "_assemble_anthropic_stream": (wire_anthropic, "assemble_anthropic_stream"),
    "_assemble_codex_stream": (wire_openai, "assemble_codex_stream"),
    "_assemble_google_stream": (wire_google, "assemble_google_stream"),
    "_assemble_stream": (wire_openai, "assemble_stream"),
    "_bare_review": (loop_types, "bare_review"),
    "_bedrock_json_to_message": (wire_bedrock, "bedrock_json_to_message"),
    "_bedrock_request": (wire_bedrock, "bedrock_request"),
    "_bedrock_stream_unsupported": (wire_bedrock, "bedrock_stream_unsupported"),
    "_codex_json_to_message": (wire_openai, "codex_json_to_message"),
    "_codex_request": (wire_openai, "codex_request"),
    "_completions_json_to_message": (wire_openai, "completions_json_to_message"),
    "_completions_request": (wire_openai, "completions_request"),
    "_content_text": (settings, "content_text"),
    "_deferring": (loop_types, "deferring"),
    "_duplicate_outcome": (loop_types, "duplicate_outcome"),
    "_emit_text_delta": (settings, "emit_text_delta"),
    "_emit_thinking_delta": (settings, "emit_thinking_delta"),
    "_google_json_to_message": (wire_google, "google_json_to_message"),
    "_google_request": (wire_google, "google_request"),
    "_google_thinking_config": (wire_google, "google_thinking_config"),
    "_is_foreign_thinking_sig": (settings, "is_foreign_thinking_sig"),
    "_loop_result": (loop_types, "loop_result"),
    "_mark_stream_progress": (settings, "mark_stream_progress"),
    "_merge_extra_headers": (settings, "merge_extra_headers"),
    "_parse_tool_args": (settings, "parse_tool_args"),
    "_prompt_tokens_of": (loop_types, "prompt_tokens_of"),
    "_reject_outcome": (loop_types, "reject_outcome"),
    "_resolve_config_for_purpose": (settings, "resolve_config_for_purpose"),
    "_sign_aws_v4": (wire_bedrock, "sign_aws_v4"),
    "_sleep": (settings, "sleep"),
    "_stamp_sig_provenance": (settings, "stamp_sig_provenance"),
    "_stopping": (loop_types, "stopping"),
    "_stream_error": (settings, "stream_error"),
    "_tool_message": (loop_types, "tool_message"),
    "_trace": (loop_types, "trace"),
    "_trace_tool_args": (loop_types, "trace_tool_args"),
    "_usage_int": (loop_types, "usage_int"),
    "_wire_messages": (settings, "wire_messages_impl"),
    "_working_budget_for_loop": (loop_types, "working_budget_for_loop"),
    "_zero_lookups": (loop_types, "zero_lookups"),
    "assert_egress_boundary": (transport, "assert_egress_boundary"),
    "build_tool_schemas": (loop, "build_tool_schemas"),
    "execute_tool": (loop, "execute_tool"),
    "paths": (settings, "paths"),
}

install_facade(__name__, build_owner_map(_SUBMODULES, extra=_COMPAT_ALIASES))
