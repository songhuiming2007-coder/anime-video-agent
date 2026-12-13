"""工具调用状态机 `run_tool_loop` 与并行只读批调度。"""

from __future__ import annotations
import concurrent.futures
import contextlib
import json
import math
import secrets
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from pipeline.agent import model_switch, vision
from pipeline.agent.aging import (
    age_current_turn_tool_results,
    age_tool_results,
    age_tool_results_at_indices,
    annotate_assistant_provenance,
    last_turn_boundary as _last_turn_boundary,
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
from . import settings, wire_google, transport, loop_types


def run_tool_loop(
    messages: list[dict[str, Any]],
    *,
    ctx: ToolContext | None = None,
    scope: str = "creative",
    config: settings.LLMConfig | None = None,
    root: Path | None = None,
    approve: Callable[[str, dict[str, Any]], bool | tuple[bool, str]] | None = None,
    control: loop_types.LoopControl | None = None,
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
    cfg = config if config is not None else settings.load_llm_config(effective_root)

    if cfg is None:
        final = settings.local_directive_message(context.scope, "缺少 config/agent.json 或环境变量密钥")
        return loop_types.loop_result(list(messages), final=final, stopped="degraded")

    tools = build_tool_schemas(effective_root)
    # 同一次工具循环的所有迭代用同一档（Spec 7 §2.7 决策 7a）
    purpose = settings.purpose_for_scope(context.scope)

    bare = control is None
    # 裸循环照旧复制（调用方随后 clear+extend，与改造前一致）；有 control 时用**调用方的那个
    # 列表对象**：commit 的契约就是「写盘 → 追加进内存 messages」（Spec 9 §2.5）。
    convo = list(messages) if bare else messages
    if bare:
        control = loop_types.LoopControl(
            interrupt=None,
            commit=lambda message, origin: convo.append(message),
            review=loop_types.bare_review(approve),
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
    model_window, working_budget = loop_types.working_budget_for_loop(cfg, purpose, effective_root)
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
    lookups = loop_types.zero_lookups()  # D48 ①：本回合实际执行的查证调用，按类计数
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
        msg = loop_types.tool_message(call, outcome)
        control.commit(msg, "tool")  # type: ignore[union-attr]
        if (
            not bare
            and convo
            and isinstance(convo[-1], dict)
            and convo[-1].get("role") == "tool"
            and convo[-1].get("tool_call_id") == msg.get("tool_call_id")
        ):
            key = loop_types.dedup_key(name, args)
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
                        if count < settings.MAX_AGED_DEDUP_RELEASES:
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
            delta_img_tokens = max(0, cur_images - anchor_images) * settings.EST_TOKENS_PER_IMAGE
            if prefix_chars == anchor_chars:
                return anchor_tokens + estimate_tokens(aged[anchor_len:]) + delta_img_tokens
            # 前缀因较早批老化或释放跨回合保鲜主稿件而缩水：
            # 1) 固定图像预算（anchor_img_est）不随文本缩水，防止带图会话 unpin 文本后把真实图像 token 一并缩没（R2-P1-2）；
            # 2) 若扣除图像后仍存在非文本开销（如 Schema），保留开销叠加全文估算；
            # 3) 常规文本按前缀缩水比例缩放文本部分，防止释放大文本后口径从实测跳回 CHARS_PER_TOKEN=1.0
            #    导致 projected 反向暴涨误砍本回合最新批次（P0-5）。
            anchor_img_est = min(anchor_tokens, min(cur_images, anchor_images) * settings.EST_TOKENS_PER_IMAGE)
            anchor_text_est = anchor_tokens - anchor_img_est
            non_text_overhead = max(0, anchor_text_est - math.ceil(anchor_chars / CHARS_PER_TOKEN))
            full_est = estimate_tokens(aged) + anchor_img_est + non_text_overhead + delta_img_tokens
            if non_text_overhead == 0 and anchor_chars > 0 and prefix_chars < anchor_chars:
                scaled_prefix = anchor_img_est + math.ceil(anchor_text_est * (prefix_chars / anchor_chars))
                scaled_est = scaled_prefix + estimate_tokens(aged[anchor_len:]) + delta_img_tokens
                return min(full_est, scaled_est)
            return full_est
        return estimate_tokens(aged) + cur_images * settings.EST_TOKENS_PER_IMAGE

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
        max_retries = settings.LLM_MAX_RETRIES if max_retries_override is None else max_retries_override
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
            except settings.LLMError as exc:
                if settings.LAST_GOOGLE_INCLUDE_THOUGHTS.get() and exc.error_kind in (
                    "malformed",
                    "empty_response",
                ):
                    degraded_model = settings.LAST_GOOGLE_THOUGHTS_MODEL.get() or cfg.wire_model_for(purpose)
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
                if loop_types.is_context_overflow_error(exc):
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
                    or effective_wire_bytes > settings.TIMEOUT_SLIM_BYTES
                    or sent_message_chars > settings.TIMEOUT_SLIM_CHARS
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
                            if best_ratio >= settings.TIMEOUT_SLIM_MIN_REDUCTION_RATIO:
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
                                delay_s=settings.LLM_RETRY_BASE_S,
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
                                control.on_llm_retry(1, 1, settings.LLM_RETRY_BASE_S, str(exc))  # type: ignore[union-attr]
                            settings.sleep(settings.LLM_RETRY_BASE_S)
                            continue
                        raise settings.LLMError(
                            f"{exc}（请求体约 {kb_now} KB，无法进一步减重 ≥20%，已停止盲重试；建议执行 /compact 或拆小任务）",
                            retryable=False,
                            error_kind="ttfb_timeout",
                        ) from None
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
                llm_retries += 1
                delay = settings.LLM_RETRY_BASE_S * 2 ** (attempt - 1)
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
                settings.sleep(delay)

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
        settings.LAST_USAGE_impl.set(None)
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
            tcfg_preview = wire_google.google_thinking_config(wire_model, eff_lvl, effective_root)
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
            _emit_activity("wrapup", reason=wrapup_reason)
        elif transport.chat_complete is not transport.ORIG_CHAT_COMPLETE:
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

        delta_token = settings.ON_TEXT_DELTA_impl.set(
            _wrapped_text_delta
            if (control.on_text_delta is not None or control.on_activity is not None)  # type: ignore[union-attr]
            else None
        )
        think_token = settings.ON_THINKING_DELTA_impl.set(
            _wrapped_thinking_delta
            if (control.on_thinking_delta is not None or control.on_activity is not None)  # type: ignore[union-attr]
            else None
        )
        req_sent_token = settings.ON_REQUEST_SENT.set(_on_req_sent_hook)
        resp_hdr_token = settings.ON_RESPONSE_HEADERS.set(
            _on_resp_headers_hook if control.on_activity is not None else None  # type: ignore[union-attr]
        )
        root_token = settings.REQUEST_ROOT.set(effective_root)
        thoughts_token = (
            settings.GOOGLE_THOUGHTS_OVERRIDE_impl.set(False) if thoughts_disabled else None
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
            reply = transport.chat_complete(
                # D90：本回合 view_image 的图附在各批工具结果之后（同为请求时投影；字符统计在附图之前算）
                vision.attach_images(aged),
                **call_kwargs,
            )
        finally:
            if thoughts_token is not None:
                settings.GOOGLE_THOUGHTS_OVERRIDE_impl.reset(thoughts_token)
            settings.REQUEST_ROOT.reset(root_token)
            settings.ON_RESPONSE_HEADERS.reset(resp_hdr_token)
            settings.ON_REQUEST_SENT.reset(req_sent_token)
            settings.ON_THINKING_DELTA_impl.reset(think_token)
            settings.ON_TEXT_DELTA_impl.reset(delta_token)
        prompt_tokens = loop_types.prompt_tokens_of(settings.LAST_USAGE_impl.get())
        last_usage = settings.LAST_USAGE_impl.get()
        cached_tokens = loop_types.usage_int(last_usage, "cached_tokens")
        step_thoughts = loop_types.usage_int(last_usage, "thoughts_tokens")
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
                loop_types.tool_message(rest, {"ok": False, "error": text}), "synthetic_tool"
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
                settings.STEER_KEY: True,
            }
            if isinstance(item.get("annotations_meta"), dict):
                msg[settings.ANNOTATIONS_KEY] = item["annotations_meta"]
            control.commit(msg, "user_steer")  # type: ignore[union-attr]
        if control.on_steer is not None:  # type: ignore[union-attr]
            control.on_steer([str(item.get("id", "")) for item in items], answered)  # type: ignore[union-attr]
        return True

    def _local_note(reason: str, wrapup_error: str | None) -> str:
        # 本轮**全部**调用（跨回复累计）：只看最后一条回复会在多轮后写成「（无）」
        detail = "、".join(f"{name}×{count}" for name, count in turn_tally.items()) or "无"
        why = f"失败（{wrapup_error}）" if wrapup_error else "未产生可用答复"
        return (
            f"[收尾·本地] 本轮在第 {llm_calls} 次模型调用后因{loop_types.STOP_REASON_TEXT.get(reason, reason)}"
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
                "content": settings.WRAPUP_INSTRUCTION.replace(
                    "{reason}", loop_types.STOP_REASON_TEXT.get(reason, reason)
                ),
                settings.WRAPUP_KEY_impl: True,  # D65 §3.4：老化的边界扫描跳过收尾指令（红队 F1）
            },
            "wrapup_instruction",
        )
        slim_mode = overflow or slim
        try:
            reply = _chat(
                tool_choice="none",
                overflow_wrapup=slim_mode,
                timeout_override=settings.WRAPUP_SLIM_TIMEOUT_S if slim_mode else None,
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
                loop_types.tool_message(call, {"ok": False, "error": loop_types.SYNTH_WRAPUP}), "synthetic_tool"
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
                    loop_types.tool_message(
                        c, loop_types.duplicate_outcome(entry["name"], aged_exhausted=bool(entry.get("aged_exhausted")))
                    ),
                    "synthetic_tool",
                )
            elif entry["kind"] == "rejected":
                control.commit(  # type: ignore[union-attr]
                    loop_types.tool_message(c, loop_types.reject_outcome(entry["decision"])), "synthetic_tool"
                )
            elif j in done_map:
                tool_executions += 1
                kind = lookup_kind(entry["name"], entry["args"])
                if kind is not None:
                    lookups[kind] += 1
                _commit_tool(c, entry["name"], entry["args"], done_map[j])
            else:
                control.commit(  # type: ignore[union-attr]
                    loop_types.tool_message(c, {"ok": False, "error": fallback_err}), "synthetic_tool"
                )
            committed.add(j)
        if (
            not par.get("started")
            and live["call"] is not None
            and live["index"] not in entry_indices
            and live["index"] not in committed
        ):
            text = loop_types.SYNTH_HUMAN_VOIDED if live["stage"] == "review" else unexecuted_text
            control.commit(  # type: ignore[union-attr]
                loop_types.tool_message(live["call"], {"ok": False, "error": text}), "synthetic_tool"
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
            args = settings.parse_tool_args(raw_arg)
            trace_args = loop_types.trace_tool_args(raw_arg, args)
            live["name"] = name
            key = loop_types.dedup_key(name, args)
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
                    dup_out = loop_types.duplicate_outcome(name, aged_exhausted=bool(entry.get("aged_exhausted")))
                    loop_types.trace(control, j, name, trace_args, duplicate=True)
                    with loop_types.deferring(control):
                        try:
                            control.commit(  # type: ignore[union-attr]
                                loop_types.tool_message(call, dup_out), "synthetic_tool"
                            )
                        finally:
                            committed_set.add(j)
                    batch_used_chars += len(json.dumps(dup_out, ensure_ascii=False))
                    loop_types.trace(control, j, name, trace_args, content=dup_out, duplicate=True)
                elif entry["kind"] == "rejected":
                    rejected = loop_types.reject_outcome(entry["decision"])
                    loop_types.trace(control, j, name, trace_args)
                    with loop_types.deferring(control):
                        try:
                            control.commit(  # type: ignore[union-attr]
                                loop_types.tool_message(call, rejected), "synthetic_tool"
                            )
                        finally:
                            committed_set.add(j)
                    batch_used_chars += len(json.dumps(rejected, ensure_ascii=False))
                    loop_types.trace(
                        control, j, name, trace_args, content=rejected,
                        human_rejected=(entry["decision"].provenance == "human"),
                    )
                else:
                    loop_types.trace(control, j, name, trace_args)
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
                    loop_types.trace(control, j, name, trace_args, content=vision.split_outcome(outcome)[0])
                    outcome, out_len = _maybe_spill_single_outcome(
                        outcome,
                        call_id=str(call.get("id") or f"p{j}"),
                        name=name,
                        total_calls_in_step=len(calls),
                        used_chars=batch_used_chars,
                    )
                    batch_used_chars += out_len
                    done_outcomes[j] = outcome
                    with loop_types.deferring(control):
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
                    loop_types.trace(control, entry["index"], entry["name"], entry.get("trace_args", entry["args"]))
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
            workers = min(len(runnable), settings.MAX_PARALLEL_READONLY_TOOLS)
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
                        loop_types.trace(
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
                    dup_out = loop_types.duplicate_outcome(name, aged_exhausted=bool(entry.get("aged_exhausted")))
                    loop_types.trace(control, j, name, trace_args, duplicate=True)
                    with loop_types.deferring(control):
                        try:
                            control.commit(  # type: ignore[union-attr]
                                loop_types.tool_message(call, dup_out), "synthetic_tool"
                            )
                        finally:
                            committed_set.add(j)
                    batch_used_chars += len(json.dumps(dup_out, ensure_ascii=False))
                    loop_types.trace(control, j, name, trace_args, content=dup_out, duplicate=True)
                elif entry["kind"] == "rejected":
                    rejected = loop_types.reject_outcome(entry["decision"])
                    loop_types.trace(control, j, name, trace_args)
                    with loop_types.deferring(control):
                        try:
                            control.commit(  # type: ignore[union-attr]
                                loop_types.tool_message(call, rejected), "synthetic_tool"
                            )
                        finally:
                            committed_set.add(j)
                    batch_used_chars += len(json.dumps(rejected, ensure_ascii=False))
                    loop_types.trace(
                        control, j, name, trace_args, content=rejected,
                        human_rejected=(entry["decision"].provenance == "human"),
                    )
                else:
                    outcome = done_outcomes[j]
                    with loop_types.deferring(control):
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
            loop_types.trace(control, j, name, tail_trace_args)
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
            loop_types.trace(control, j, name, tail_trace_args, content=vision.split_outcome(outcome)[0])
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
            with loop_types.deferring(control):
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
            return loop_types.loop_result(
                convo, stopped=reason, llm_calls=llm_calls, tool_calls_made=tool_calls_made,
                tool_executions=tool_executions, duplicates_rejected=duplicates_rejected,
                checkpoints=checkpoints, wrapup="skipped", error=error,
                prompt_chars=prompt_chars, lookups=lookups, prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens, thoughts_tokens=thoughts_tokens,
                compaction=comp, llm_retries=llm_retries, elapsed_s=time.monotonic() - started,
            )
        if llm_calls == 0:
            return loop_types.loop_result(
                convo, stopped=reason, rollback=True, llm_calls=llm_calls,
                tool_calls_made=tool_calls_made, tool_executions=tool_executions,
                duplicates_rejected=duplicates_rejected, checkpoints=checkpoints,
                error=error, prompt_chars=prompt_chars, lookups=lookups, prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens, thoughts_tokens=thoughts_tokens,
                compaction=comp, llm_retries=llm_retries, elapsed_s=time.monotonic() - started,
            )
        state, final, note, wrapup_error = _wrapup(reason, overflow=overflow, slim=slim_wrapup)
        return loop_types.loop_result(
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
            if bare and (replies_since_cp >= settings.BARE_LOOP_CAP or execs_since_cp >= settings.BARE_LOOP_CAP):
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
                            + delta_imgs * settings.EST_TOKENS_PER_IMAGE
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
                    return loop_types.loop_result(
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
                return loop_types.loop_result(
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
                    and cname in settings.PARALLEL_READONLY_TOOLS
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
                args = settings.parse_tool_args(raw_arg)
                trace_args = loop_types.trace_tool_args(raw_arg, args)
                live["name"] = name
                live["args"] = args
                tool_calls_made += 1
                turn_tally[name] = turn_tally.get(name, 0) + 1

                # 裸循环执行计数**每次执行之前**查（🟡-A）：同一条回复里的并行调用也逐个受约束
                if bare and execs_since_cp >= settings.BARE_LOOP_CAP:
                    checkpoints += 1
                    _synthesize_rest(index, loop_types.SYNTH_CHECKPOINT)
                    live["call"] = None
                    return _stop("checkpoint_stop")

                if bare:
                    key: tuple[str, str] | None = None
                else:
                    key = loop_types.dedup_key(name, args)
                    if key in dedup:
                        duplicates_rejected += 1
                        dup_out = loop_types.duplicate_outcome(name, aged_exhausted=key in aged_exhausted)
                        loop_types.trace(control, index, name, trace_args, duplicate=True)
                        control.commit(  # type: ignore[union-attr]
                            loop_types.tool_message(call, dup_out), "synthetic_tool"
                        )
                        loop_types.trace(control, index, name, trace_args, content=dup_out, duplicate=True)
                        index += 1
                        continue
                    dedup[key] = None  # 预登记：中断落在这里也算「已调过」

                live["stage"] = "review"
                decision = control.review(name, args)  # type: ignore[union-attr]
                live["stage"] = "tool"
                if not decision.ok:
                    rejected = loop_types.reject_outcome(decision)
                    loop_types.trace(control, index, name, trace_args)
                    control.commit(  # type: ignore[union-attr]
                        loop_types.tool_message(call, rejected), "synthetic_tool"
                    )
                    loop_types.trace(
                        control, index, name, trace_args, content=rejected,
                        human_rejected=(decision.provenance == "human"),
                    )
                    index += 1
                    continue

                loop_types.trace(control, index, name, trace_args)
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
                loop_types.trace(control, index, name, trace_args, content=vision.split_outcome(outcome)[0])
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
        with loop_types.stopping(control):
            _drain_parallel_abort(loop_types.SYNTH_HUMAN_UNEXECUTED, loop_types.SYNTH_UNKNOWN)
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
                    text = loop_types.SYNTH_HUMAN_VOIDED if live["stage"] == "review" else loop_types.SYNTH_UNKNOWN
                    control.commit(  # type: ignore[union-attr]
                        loop_types.tool_message(call, {"ok": False, "error": text}), "synthetic_tool"
                    )
                _synthesize_rest(live["index"] + 1, loop_types.SYNTH_HUMAN_UNEXECUTED)
                live["call"] = None
            elif live.get("rest_from") is not None:
                _synthesize_rest(live["rest_from"], loop_types.SYNTH_HUMAN_UNEXECUTED)
                live["rest_from"] = None
        return _stop(
            "interrupted",
            slim_wrapup=(
                live.get("stage") == "model"
                and (
                    max(sent_wire_bytes, sent_message_bytes) > settings.TIMEOUT_SLIM_BYTES
                    or sent_message_chars > settings.TIMEOUT_SLIM_CHARS
                )
            ),
        )
    except PermissionError as exc:
        # 出网断言拒绝（llm.py::assert_egress_boundary）：不做收尾（同一份历史必然再被拒），回滚
        return loop_types.loop_result(
            convo, stopped="blocked", rollback=True, llm_calls=llm_calls,
            tool_calls_made=tool_calls_made, tool_executions=tool_executions,
            duplicates_rejected=duplicates_rejected, checkpoints=checkpoints, error=str(exc),
            prompt_chars=prompt_chars, lookups=lookups, prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens, thoughts_tokens=thoughts_tokens,
            compaction=comp, llm_retries=llm_retries, elapsed_s=time.monotonic() - started,
        )
    except settings.LLMError as exc:
        is_ovf = loop_types.is_context_overflow_error(exc)
        is_slim = is_ovf or exc.error_kind in (
            "ttfb_timeout",
            "stream_idle_timeout",
            "timeout",
            "context_overflow",
        )
        return _stop("error", error=str(exc), overflow=is_ovf, slim_wrapup=is_slim)
    except Exception as exc:  # noqa: BLE001 - 意外异常也走「先收尾后停」，不假装无事发生
        if live.get("parallel") is not None:
            with loop_types.stopping(control):
                err_text = f"工具批执行异常中止（{type(exc).__name__}: {exc}）"
                _drain_parallel_abort(err_text, err_text)
        return _stop("error", error=f"{type(exc).__name__}: {exc}")
