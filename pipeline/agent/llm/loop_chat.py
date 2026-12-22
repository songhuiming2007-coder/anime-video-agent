"""单步请求投影老化、流式/重试/超限/首包超时降级恢复与异常收尾（wrapup/stop_turn）。"""

from __future__ import annotations

import contextlib
import math
import time
from typing import Any

from pipeline.agent import media, media_caps, model_switch, vision
from pipeline.agent.aging import age_current_turn_tool_results
from pipeline.agent.compact import (
    CHARS_PER_TOKEN,
    estimate_tokens,
    message_chars,
    messages_utf8_bytes,
)
from . import loop_state, loop_types, settings, transport, wire_google


def estimate_projected_tokens(state: loop_state.LoopState, aged: list[dict[str, Any]]) -> int:
    cur_images = vision.count_turn_images(aged)
    cur_media_tokens = media.estimate_turn_media_tokens(aged)
    usage_anchor = state.usage_anchor
    if usage_anchor is not None and usage_anchor[1] <= len(aged):
        anchor_tokens, anchor_len, anchor_chars, anchor_images = usage_anchor
        prefix_chars = sum(message_chars(m) for m in aged[:anchor_len])
        anchor_media_tokens = media.estimate_turn_media_tokens(aged[:anchor_len])
        delta_img_tokens = max(0, cur_images - anchor_images) * settings.EST_TOKENS_PER_IMAGE
        if prefix_chars == anchor_chars:
            anchor_non_media = (
                anchor_tokens
                if anchor_media_tokens == 0
                else max(
                    estimate_tokens(aged[:anchor_len]) + anchor_images * settings.EST_TOKENS_PER_IMAGE,
                    anchor_tokens - anchor_media_tokens,
                )
            )
            return (
                anchor_non_media
                + estimate_tokens(aged[anchor_len:])
                + delta_img_tokens
                + cur_media_tokens
            )
        anchor_prior_non_text = min(
            anchor_tokens,
            anchor_images * settings.EST_TOKENS_PER_IMAGE + anchor_media_tokens,
        )
        anchor_text_est = anchor_tokens - anchor_prior_non_text
        non_text_overhead = max(0, anchor_text_est - math.ceil(anchor_chars / CHARS_PER_TOKEN))
        active_non_text = cur_images * settings.EST_TOKENS_PER_IMAGE + cur_media_tokens
        full_est = (
            estimate_tokens(aged)
            + active_non_text
            + non_text_overhead
        )
        if anchor_media_tokens == 0 and non_text_overhead == 0 and anchor_chars > 0 and prefix_chars < anchor_chars:
            scaled_prefix = active_non_text + math.ceil(anchor_text_est * (prefix_chars / anchor_chars))
            scaled_est = scaled_prefix + estimate_tokens(aged[anchor_len:])
            return min(full_est, scaled_est)
        return full_est
    return estimate_tokens(aged) + cur_images * settings.EST_TOKENS_PER_IMAGE + cur_media_tokens


def project_messages(state: loop_state.LoopState, force_keep_batches: int | None = None) -> list[dict[str, Any]]:
    if force_keep_batches is not None:
        # 紧急降重或超限收尾：优先释放跨回合保鲜主稿件，再老化本回合工具批
        state.pin_released = True
        base = state.base_aged(state.convo, allow_pin=False)
        cand, n_forced = age_current_turn_tool_results(
            base, keep_recent_batches=force_keep_batches, target_chars=None
        )
        if n_forced > 0:
            state.record_aged_indices(base, cand)
        return cand

    working_budget = state.working_budget
    aged = state.base_aged(state.convo, allow_pin=True)
    projected = estimate_projected_tokens(state, aged)
    aged_bytes = messages_utf8_bytes(aged)

    def _is_over_soft() -> bool:
        tok_over = working_budget.soft_tokens is not None and projected > working_budget.soft_tokens
        return tok_over or aged_bytes > working_budget.soft_bytes

    def _is_over_hard() -> bool:
        tok_over = working_budget.hard_tokens is not None and projected > working_budget.hard_tokens
        return tok_over or aged_bytes > working_budget.hard_bytes

    def _try_micro_age_to_low() -> int:
        nonlocal aged, projected, aged_bytes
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
            pin_latest_paths=state.active_pin_paths(),
            stale_paths=state.current_stale_paths(),
            max_pinned_chars=state.max_pinned_chars,
        )
        if n_aged > 0:
            state.record_aged_indices(aged, cand)
            aged = cand
            projected = estimate_projected_tokens(state, aged)
            aged_bytes = messages_utf8_bytes(aged)
            if not state.proactive_notified:
                state.proactive_notified = True
                if state.control.on_context_guard is not None:
                    state.control.on_context_guard(
                        f"本回合上下文超过有效工作预算，已将较早的 {n_aged} 条大体积工具结果"
                        "老化为结构化占位以保低延迟与前缀缓存（原文仍保留在会话与本地留档中）。"
                    )
        return n_aged

    # Layer 3 迟滞微老化：越过 High 水位时先老化较早调研批次降至 Low 水位（尽量保住活跃主稿件与最新 1 批）
    if _is_over_soft():
        _try_micro_age_to_low()
        if _is_over_soft() and not state.pin_released and state.active_pin_paths():
            cand_unpinned = state.base_aged(state.convo, allow_pin=False)
            if sum(message_chars(m) for m in cand_unpinned) < sum(message_chars(m) for m in aged):
                state.pin_released = True
                aged = cand_unpinned
                projected = estimate_projected_tokens(state, aged)
                aged_bytes = messages_utf8_bytes(aged)
                if _is_over_soft():
                    _try_micro_age_to_low()

    # 硬水位兜底：越过 Hard token / byte 线才允许老化最新 1 批（k=0）
    if _is_over_hard():
        if not state.pin_released and state.active_pin_paths():
            cand_unpinned = state.base_aged(state.convo, allow_pin=False)
            if sum(message_chars(m) for m in cand_unpinned) < sum(message_chars(m) for m in aged):
                state.pin_released = True
                aged = cand_unpinned
                projected = estimate_projected_tokens(state, aged)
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
                pin_latest_paths=state.active_pin_paths(),
                stale_paths=state.current_stale_paths(),
                max_pinned_chars=state.max_pinned_chars,
            )
            if n0 > 0 and sum(message_chars(m) for m in cand0) < aged_chars:
                state.record_aged_indices(aged, cand0)
                aged = cand0
                if not state.proactive_hard_notified:
                    state.proactive_hard_notified = True
                    if state.control.on_context_guard is not None:
                        state.control.on_context_guard(
                            f"本回合上下文已逼近工作硬上限，已将本回合含最新批次在内的 {n0} 条大体积工具结果"
                            "按占位发送以防超限或超时（原文仍保留在会话与本地留档中）。"
                        )
    return aged


def chat_once(
    state: loop_state.LoopState,
    tool_choice: str | None,
    *,
    force_keep_batches: int | None = None,
    timeout_override: float | None = None,
    wrapup_reason: str | None = None,
) -> dict[str, Any]:
    state.current_step = state.step_seq
    aged = project_messages(state, force_keep_batches)
    state.prompt_chars = sum(
        len(str(m.get("content") or "")) for m in aged if isinstance(m, dict)
    )
    state.sent_message_chars = sum(message_chars(m) for m in aged)
    state.sent_message_bytes = messages_utf8_bytes(aged)
    state.sent_wire_bytes = state.sent_message_bytes
    sent_images = vision.count_turn_images(aged)
    est_tok = estimate_projected_tokens(state, aged)
    requested_len = len(state.convo)
    settings.LAST_USAGE.set(None)

    cfg = state.cfg
    control = state.control
    wire_model = cfg.wire_model_for(state.purpose)
    thoughts_disabled = wire_model in state.disabled_thoughts_models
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
        tcfg_preview = wire_google.google_thinking_config(wire_model, eff_lvl, state.effective_root)
        pre_inc = bool(tcfg_preview and tcfg_preview.get("includeThoughts"))
    settings.LAST_GOOGLE_INCLUDE_THOUGHTS.set(pre_inc)
    settings.LAST_GOOGLE_THOUGHTS_MODEL.set(wire_model if pre_inc else None)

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
        state.emit_activity("wrapup", reason=wrapup_reason)
    elif transport.chat_complete is not transport.ORIG_CHAT_COMPLETE:
        state.emit_activity(
            "requesting",
            payload_bytes=state.sent_message_bytes,
            est_tokens=est_tok,
            model=wire_model,
            effort=cfg.reasoning_effort,
            timeout_s=req_timeout_val,
        )

    def _on_req_sent_hook(info: dict[str, Any]) -> None:
        nonlocal expected_thought_stream
        wire_b = int(info.get("payload_bytes") or state.sent_message_bytes)
        state.sent_wire_bytes = wire_b
        expected_thought_stream = bool(info.get("has_thought_stream", expected_thought_stream))
        if control.on_activity is not None and wrapup_reason is None and step_phase is None:
            state.emit_activity(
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
            state.emit_activity("thinking", has_stream=False)

    def _wrapped_thinking_delta(chunk: str) -> None:
        nonlocal step_phase
        if step_phase != "thinking_stream":
            step_phase = "thinking_stream"
            state.emit_activity("thinking", has_stream=True)
        if control.on_thinking_delta is not None:
            control.on_thinking_delta(chunk)

    def _wrapped_text_delta(chunk: str) -> None:
        nonlocal step_phase
        if step_phase != "streaming":
            step_phase = "streaming"
            state.emit_activity("streaming")
        if control.on_text_delta is not None:
            control.on_text_delta(chunk)

    delta_token = settings.ON_TEXT_DELTA.set(
        _wrapped_text_delta
        if (control.on_text_delta is not None or control.on_activity is not None)
        else None
    )
    think_token = settings.ON_THINKING_DELTA.set(
        _wrapped_thinking_delta
        if (control.on_thinking_delta is not None or control.on_activity is not None)
        else None
    )
    req_sent_token = settings.ON_REQUEST_SENT.set(_on_req_sent_hook)
    resp_hdr_token = settings.ON_RESPONSE_HEADERS.set(
        _on_resp_headers_hook if control.on_activity is not None else None
    )
    root_token = settings.REQUEST_ROOT.set(state.effective_root)
    thoughts_token = (
        settings.GOOGLE_THOUGHTS_OVERRIDE.set(False) if thoughts_disabled else None
    )
    try:
        call_kwargs: dict[str, Any] = {
            "tools": state.tools or None,
            "config": cfg,
            "scope": state.context.scope,
            "purpose": state.purpose,
            "tool_choice": tool_choice,
            "egress_trusted": state.egress_trusted,
        }
        if eff_timeout is not None:
            call_kwargs["timeout"] = eff_timeout
        has_media = (force_keep_batches != 0) and (wrapup_reason is None) and media.has_turn_media(aged)
        if has_media:
            eff_cfg = settings.resolve_config_for_purpose(cfg, state.purpose, root=state.effective_root)
            media.preflight_check_turn_media(aged, eff_cfg, state.purpose, error_cls=settings.LLMError)
        projected = vision.attach_images(aged)
        omitted_media_cids: set[str] = set()
        if has_media:
            if wrapup_reason is None:
                n_media = media.count_turn_media(aged)
                state.emit_activity(
                    "tools",
                    active=[{
                        "index": 0,
                        "name": "inspect_media",
                        "summary": f"正在准备/裁剪媒体（{n_media} 段）…",
                        "started_ms": int(time.time() * 1000),
                    }],
                )
            try:
                projected = media.attach_media(projected, omitted_tool_call_ids=omitted_media_cids)
            except (ValueError, OSError) as exc:
                raise settings.LLMError(
                    f"媒体窗口裁剪或编码失败：{exc}",
                    retryable=False,
                    error_kind=media_caps.MEDIA_ERROR_KIND,  # type: ignore[arg-type]
                ) from None
        if omitted_media_cids:
            state.release_media_dedup_for_call_ids(omitted_media_cids)
        reply = transport.chat_complete(
            projected,
            **call_kwargs,
        )
    finally:
        if thoughts_token is not None:
            settings.GOOGLE_THOUGHTS_OVERRIDE.reset(thoughts_token)
        settings.REQUEST_ROOT.reset(root_token)
        settings.ON_RESPONSE_HEADERS.reset(resp_hdr_token)
        settings.ON_REQUEST_SENT.reset(req_sent_token)
        settings.ON_THINKING_DELTA.reset(think_token)
        settings.ON_TEXT_DELTA.reset(delta_token)

    state.prompt_tokens = loop_types.prompt_tokens_of(settings.LAST_USAGE.get())
    last_usage = settings.LAST_USAGE.get()
    state.cached_tokens = loop_types.usage_int(last_usage, "cached_tokens")
    step_thoughts = loop_types.usage_int(last_usage, "thoughts_tokens")
    if step_thoughts is not None:
        state.thoughts_tokens = (state.thoughts_tokens or 0) + step_thoughts
    state.usage_anchor = (
        None
        if state.prompt_tokens is None
        else (state.prompt_tokens, requested_len, state.sent_message_chars, sent_images)
    )
    return reply


def _try_recover_context_overflow(
    state: loop_state.LoopState, exc: settings.LLMError, local_keep: int | None
) -> tuple[bool, int | None]:
    control = state.control
    if not state.pin_released and state.active_pin_paths():
        unpinned = state.base_aged(state.convo, allow_pin=False)
        if sum(message_chars(m) for m in unpinned) < state.sent_message_chars:
            state.pin_released = True
            state.emit_activity(
                "retrying",
                attempt=1,
                max_attempts=1,
                delay_s=0,
                reason=str(exc),
                action="aged_retry",
            )
            if control.on_context_guard is not None:
                control.on_context_guard(
                    "请求超出模型上下文上限，已先释放跨回合保鲜的工作稿件占位并自动重试"
                    "（原文仍保留在本地）。"
                )
            return True, local_keep
    candidates: tuple[int, ...] = (1, 0) if local_keep is None else ((0,) if local_keep > 0 else ())
    base_aged = state.base_aged(state.convo, allow_pin=False)
    for k in candidates:
        cand_aged, _ = age_current_turn_tool_results(base_aged, keep_recent_batches=k, target_chars=None)
        cand_chars = sum(message_chars(m) for m in cand_aged)
        if cand_chars < state.sent_message_chars:
            state.pin_released = True
            state.record_aged_indices(base_aged, cand_aged)
            state.emit_activity(
                "retrying",
                attempt=1,
                max_attempts=1,
                delay_s=0,
                reason=str(exc),
                action="aged_retry",
            )
            if control.on_context_guard is not None:
                mode_label = "较早轮次" if k == 1 else "本回合全部"
                control.on_context_guard(
                    f"请求超出模型上下文上限，已将{mode_label}大体积工具结果老化为摘要占位并自动重试"
                    "（原文仍保留在本地）。"
                )
            return True, k
    return False, local_keep


def _try_slim_ttfb_timeout(
    state: loop_state.LoopState,
    exc: settings.LLMError,
    *,
    local_keep: int | None,
    effective_wire_bytes: int,
) -> tuple[int | None, bool]:
    kb_now = max(1, effective_wire_bytes // 1024)
    base_unpinned = state.base_aged(state.convo, allow_pin=False)
    slim_candidates: list[tuple[int | None, list[dict[str, Any]]]] = []
    if not state.pin_released and state.active_pin_paths():
        slim_candidates.append((local_keep, base_unpinned))
    for k in ((1, 0) if local_keep is None else ((0,) if local_keep > 0 else ())):
        cand_k, _ = age_current_turn_tool_results(base_unpinned, keep_recent_batches=k, target_chars=None)
        slim_candidates.append((k, cand_k))
    chosen: tuple[int | None, list[dict[str, Any]], int, float] | None = None
    non_text_wire_bytes = max(0, effective_wire_bytes - state.sent_message_bytes)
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
            (state.sent_message_chars - cand_c) / state.sent_message_chars
            if state.sent_message_chars > 0 and non_text_wire_bytes <= state.sent_message_bytes
            else 0.0
        )
        best_ratio = max(b_ratio, c_ratio)
        if best_ratio >= settings.TIMEOUT_SLIM_MIN_REDUCTION_RATIO:
            chosen = (k_opt, cand_msgs, cand_wire_b, best_ratio)
            break
    if chosen is None:
        raise settings.LLMError(
            f"{exc}（请求体约 {kb_now} KB，无法进一步减重 ≥20%，已停止盲重试；建议执行 /compact 或拆小任务）",
            retryable=False,
            error_kind="ttfb_timeout",
        ) from None
    k_opt, cand_msgs, cand_wire_b, ratio = chosen
    state.pin_released = True
    state.record_aged_indices(base_unpinned, cand_msgs)
    state.llm_retries += 1
    kb_new = max(1, cand_wire_b // 1024)
    pct = int(round(ratio * 100))
    state.emit_activity(
        "retrying",
        attempt=1,
        max_attempts=1,
        delay_s=settings.LLM_RETRY_BASE_S,
        reason=str(exc),
        action="aged_retry",
    )
    control = state.control
    if control.on_context_guard is not None:
        control.on_context_guard(
            f"模型首包超时且请求体较大（约 {kb_now} KB），已减重至约 {kb_new} KB"
            f"（降幅 {pct}%）后自动重试 1 次（原文仍保留在本地）。"
        )
    elif control.on_llm_retry is not None:
        control.on_llm_retry(1, 1, settings.LLM_RETRY_BASE_S, str(exc))
    settings.sleep(settings.LLM_RETRY_BASE_S)
    return k_opt, True


def chat_with_recovery(
    state: loop_state.LoopState,
    tool_choice: str | None = None,
    *,
    overflow_wrapup: bool = False,
    timeout_override: float | None = None,
    max_retries_override: int | None = None,
    wrapup_reason: str | None = None,
) -> dict[str, Any]:
    """一次模型请求；遇 Google 思维流异常自动降级、遇 400 超限逐级老化、遇大载荷首包超时最多减重重试 1 次。"""
    state.step_seq += 1
    attempt = 0
    max_retries = settings.LLM_MAX_RETRIES if max_retries_override is None else max_retries_override
    local_keep: int | None = 0 if overflow_wrapup else None
    timeout_slim_used = False
    control = state.control
    while True:
        try:
            return chat_once(
                state,
                tool_choice,
                force_keep_batches=local_keep,
                timeout_override=timeout_override,
                wrapup_reason=wrapup_reason,
            )
        except settings.LLMError as exc:
            if settings.LAST_GOOGLE_INCLUDE_THOUGHTS.get() and exc.error_kind in (
                "malformed",
                "empty_response",
            ):
                degraded_model = settings.LAST_GOOGLE_THOUGHTS_MODEL.get() or state.cfg.wire_model_for(state.purpose)
                if degraded_model not in state.disabled_thoughts_models:
                    state.disabled_thoughts_models.add(degraded_model)
                    state.disabled_thoughts_models.add(state.cfg.wire_model_for(state.purpose))
                    if max_retries <= 0:
                        raise
                    msg = (
                        "当前模型开启思维流后返回异常空包，已自动关闭实时思维流并重试"
                        "（不影响思考本身）。"
                    )
                    state.emit_activity(
                        "retrying",
                        attempt=1,
                        max_attempts=1,
                        delay_s=0,
                        reason=str(exc),
                        action="no_thoughts_retry",
                    )
                    if control.on_thoughts_degraded is not None:
                        control.on_thoughts_degraded(msg)
                    elif control.on_context_guard is not None:
                        control.on_context_guard(msg)
                    continue
            if loop_types.is_context_overflow_error(exc):
                switched, local_keep = _try_recover_context_overflow(state, exc, local_keep)
                if switched:
                    continue
                raise
            if not exc.retryable:
                raise
            effective_wire_bytes = max(state.sent_wire_bytes, state.sent_message_bytes)
            if exc.error_kind == "ttfb_timeout" and (
                timeout_slim_used
                or effective_wire_bytes > settings.TIMEOUT_SLIM_BYTES
                or state.sent_message_chars > settings.TIMEOUT_SLIM_CHARS
            ):
                if max_retries <= 0:
                    raise
                if not timeout_slim_used:
                    local_keep, timeout_slim_used = _try_slim_ttfb_timeout(
                        state, exc, local_keep=local_keep, effective_wire_bytes=effective_wire_bytes
                    )
                    continue
                kb_now = max(1, effective_wire_bytes // 1024)
                raise settings.LLMError(
                    f"{exc}（已减重重试 1 次仍首包超时，当前请求体约 {kb_now} KB；建议执行 /compact 或切换模型）",
                    retryable=False,
                    error_kind="ttfb_timeout",
                ) from None
            if attempt >= max_retries:
                if max_retries <= 0:
                    raise
                raise settings.LLMError(
                    f"{exc}（已自动重试 {max_retries} 次）",
                    error_kind=exc.error_kind,
                ) from None
            attempt += 1
            state.llm_retries += 1
            delay = settings.LLM_RETRY_BASE_S * 2 ** (attempt - 1)
            state.emit_activity(
                "retrying",
                attempt=attempt,
                max_attempts=max_retries,
                delay_s=delay,
                reason=str(exc),
                action="same_payload",
            )
            if control.on_llm_retry is not None:
                control.on_llm_retry(attempt, max_retries, delay, str(exc))
            settings.sleep(delay)


def wrapup(
    state: loop_state.LoopState, reason: str, *, overflow: bool = False, slim: bool = False
) -> tuple[str, dict[str, Any] | None, str | None, str | None]:
    """收尾调用（§2.3 第 2 条）。返回 (wrapup 状态, final, local_note, error)。"""
    control = state.control
    if control.interrupt is not None:
        with contextlib.suppress(AttributeError):
            control.interrupt.wrapup_started = True  # type: ignore[attr-defined]
    control.commit(
        {
            "role": "user",
            "content": settings.WRAPUP_INSTRUCTION.replace(
                "{reason}", loop_types.STOP_REASON_TEXT.get(reason, reason)
            ),
            settings.WRAPUP_KEY: True,  # D65 §3.4：老化的边界扫描跳过收尾指令（红队 F1）
        },
        "wrapup_instruction",
    )
    slim_mode = overflow or slim
    try:
        reply = chat_with_recovery(
            state,
            tool_choice="none",
            overflow_wrapup=slim_mode,
            timeout_override=settings.WRAPUP_SLIM_TIMEOUT_S if slim_mode else None,
            max_retries_override=0 if slim_mode else None,
            wrapup_reason=reason,
        )
    except KeyboardInterrupt:
        return "aborted", None, None, None
    except Exception as exc:  # noqa: BLE001 - 收尾失败必须如实降级，不许假装答完
        return "failed", None, state.local_note(reason, f"{type(exc).__name__}: {exc}"), str(exc)
    state.llm_calls += 1
    control.commit(reply, "assistant")
    calls = reply.get("tool_calls") or []
    if not calls:
        return "ok", reply, None, None
    # A1 不成立：服务商忽略了 tool_choice:"none"。不执行，逐个补合成结果。
    for call in calls:
        control.commit(
            loop_types.tool_message(call, {"ok": False, "error": loop_types.SYNTH_WRAPUP}),
            "synthetic_tool",
        )
    if str(reply.get("content") or ""):
        return "ok", reply, None, None
    return "failed", None, state.local_note(reason, None), "收尾回复不含可用答复"


def stop_turn(
    state: loop_state.LoopState,
    reason: str,
    *,
    error: str | None = None,
    overflow: bool = False,
    slim_wrapup: bool = False,
    skip_wrapup: bool = False,
) -> dict[str, Any]:
    """非正常停止的收尾闸：本轮一条回复都没拿到 → 回滚；显式跳过收尾或 SIGTERM → 不污染对话；否则收尾。"""
    if skip_wrapup or getattr(state.control.interrupt, "skip_wrapup", False):
        return state.build_result(stopped=reason, wrapup="skipped", error=error)
    if state.llm_calls == 0:
        return state.build_result(stopped=reason, rollback=True, error=error)
    w_state, final, note, wrapup_error = wrapup(state, reason, overflow=overflow, slim=slim_wrapup)
    return state.build_result(
        stopped=reason,
        final=final,
        local_note=note,
        wrapup=w_state,
        error=error or wrapup_error,
        final_step=state.step_seq,
    )
