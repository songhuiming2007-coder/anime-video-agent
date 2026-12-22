"""工具调用状态机 `run_tool_loop` 主编排器（委托 `loop_state`、`loop_chat` 与 `loop_parallel`）。"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from pipeline.agent import media, media_caps, vision
from pipeline.agent.compact import estimate_tokens, message_chars
from pipeline.agent.tools import (
    ToolContext,
    build_tool_schemas,
    execute_tool,
    lookup_kind,
)
from . import loop_chat, loop_parallel, loop_state, loop_types, settings


def _maybe_compact_before_request(state: loop_state.LoopState) -> dict[str, Any] | None:
    """D62 双触发：回合首次请求前及每批工具结果落史后按需触发自动压缩；失败中止时返回结果字典。"""
    control = state.control
    if control.compact is None:
        return None
    state.live["stage"] = "compact"
    hint = None
    usage_anchor = state.usage_anchor
    if usage_anchor is not None and usage_anchor[1] <= len(state.convo):
        compact_base = state.base_aged(state.convo, allow_pin=True)
        anchor_chars = sum(message_chars(m) for m in compact_base[: usage_anchor[1]])
        if anchor_chars == usage_anchor[2]:
            anchor_media = media.estimate_turn_media_tokens(compact_base[: usage_anchor[1]])
            cur_media = media.estimate_turn_media_tokens(compact_base)
            delta_imgs = max(0, vision.count_turn_images(compact_base) - usage_anchor[3])
            anchor_non_media = (
                usage_anchor[0]
                if anchor_media == 0
                else max(
                    estimate_tokens(compact_base[: usage_anchor[1]])
                    + usage_anchor[3] * settings.EST_TOKENS_PER_IMAGE,
                    usage_anchor[0] - anchor_media,
                )
            )
            hint = (
                anchor_non_media
                + estimate_tokens(compact_base[usage_anchor[1] :])
                + delta_imgs * settings.EST_TOKENS_PER_IMAGE
                + cur_media
            )
    compacted = control.compact(state.convo, hint)
    if compacted is not None and compacted.get("ok"):
        state.usage_anchor = None  # 历史已缩：旧实测不再对得上
        state.intra_turn_aged_indices.clear()
        state.reconcile_dedup_after_compaction()
        state.pin_released = False
        if not state.comp["compacted"]:
            state.comp["tokens_before"] = compacted.get("tokens_before")
        state.comp["compacted"] = True
        state.comp["tokens_after"] = compacted.get("tokens_after")
        return None
    if compacted is not None and compacted.get("abort"):
        # 失败中止交人（spec §4.5）：不做收尾——收尾请求带的正是那份压不下去的上下文
        note = (
            f"[压缩失败] {compacted.get('text', '')}。本回合停止，本会话不再自动压缩；"
            "可手动 /compact 重试，或开新会话。"
        )
        return state.build_result(
            local_note=note,
            stopped="compact_failed",
            rollback=state.llm_calls == 0,
            wrapup="skipped",
            error=str(compacted.get("text", "")),
        )
    return None


def _is_parallel_candidate(state: loop_state.LoopState, call: dict[str, Any]) -> bool:
    cname = str(((call.get("function") or {}).get("name")) or "")
    return (
        not state.bare
        and cname in settings.PARALLEL_READONLY_TOOLS
        and cname not in state.control.critical_tools
    )


def _execute_serial_call(
    state: loop_state.LoopState,
    calls: list[dict[str, Any]],
    index: int,
    step_batch_chars: int,
    *,
    approve: Callable[[str, dict[str, Any]], bool | tuple[bool, str]] | None,
) -> tuple[int, dict[str, Any] | None]:
    """执行单条串行工具调用；若触达裸循环硬上限则返回停止结果，否则返回更新后的 step_batch_chars。"""
    control = state.control
    live = state.live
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
    state.tool_calls_made += 1
    state.turn_tally[name] = state.turn_tally.get(name, 0) + 1

    # 裸循环执行计数**每次执行之前**查（🟡-A）：同一条回复里的并行调用也逐个受约束
    if state.bare and state.execs_since_cp >= settings.BARE_LOOP_CAP:
        state.checkpoints += 1
        state.synthesize_rest(index, loop_types.SYNTH_CHECKPOINT)
        live["call"] = None
        return step_batch_chars, loop_chat.stop_turn(state, "checkpoint_stop")

    key: tuple[str, str] | None = None
    if not state.bare:
        key = loop_types.dedup_key(name, args)
        state.maybe_release_stale_media_dedup(name, key)
        if key in state.dedup:
            state.duplicates_rejected += 1
            dup_out = loop_types.duplicate_outcome(name, aged_exhausted=key in state.aged_exhausted)
            loop_types.trace(control, index, name, trace_args, duplicate=True)
            control.commit(loop_types.tool_message(call, dup_out), "synthetic_tool")
            loop_types.trace(control, index, name, trace_args, content=dup_out, duplicate=True)
            return step_batch_chars, None
        state.dedup[key] = None  # 预登记：中断落在这里也算「已调过」

    live["stage"] = "review"
    decision = control.review(name, args)
    live["stage"] = "tool"
    if not decision.ok:
        rejected = loop_types.reject_outcome(decision)
        loop_types.trace(control, index, name, trace_args)
        control.commit(loop_types.tool_message(call, rejected), "synthetic_tool")
        loop_types.trace(
            control,
            index,
            name,
            trace_args,
            content=rejected,
            human_rejected=(decision.provenance == "human"),
        )
        return step_batch_chars, None

    loop_types.trace(control, index, name, trace_args)
    if control.on_exec_started is not None:
        control.on_exec_started(str(call.get("id", "")), name)
    live["outcome"] = None
    eff_llm_cfg = settings.resolve_config_for_purpose(state.cfg, state.purpose, root=state.effective_root)
    exec_ctx = (
        replace(
            state.context,
            confirmed=True,
            # D81 §4.4：执行层据此分辨「人在卡上批了」与免卡 / 本会话已批（后两者 confirmed 也为真）
            human_approved=bool(decision.ok and decision.provenance == "human"),
            bound=decision.bind if decision.ok and decision.provenance == "human" else None,
            session_allow_key=(
                decision.allow_key if decision.ok and decision.provenance == "session_allow" else None
            ),
            llm_config=eff_llm_cfg,
            llm_purpose=state.purpose,
        )
        if (approve is not None or not state.bare)
        else replace(state.context, llm_config=eff_llm_cfg, llm_purpose=state.purpose)
    )
    state.active_tools[index] = {
        "index": index,
        "name": name,
        "summary": loop_state.tool_activity_summary(name, args),
        "started_ms": int(time.time() * 1000),
    }
    state.emit_tools_activity()
    try:
        if control.interrupt is not None and name in control.critical_tools:
            with control.interrupt.defer():
                live["outcome"] = execute_tool(name, args, exec_ctx)
        else:
            live["outcome"] = execute_tool(name, args, exec_ctx)
    finally:
        state.active_tools.pop(index, None)
    outcome = live["outcome"]
    live["outcome"] = None
    state.tool_executions += 1
    state.execs_since_cp += 1
    kind = lookup_kind(name, args)
    if kind is not None:
        state.lookups[kind] += 1

    if ((name == "acquire_propose" and outcome.get("ok")) or name == "create_episode") and control.post_execute is not None:
        live["stage"] = "hook"
        try:
            outcome = control.post_execute(name, args, outcome)
        except KeyboardInterrupt as exc:
            # 抓取钩子被中断（D35）：提案已执行、已计数，结果照常（带抓取记录）
            live["outcome"] = getattr(exc, "outcome", None) or outcome
            raise
        live["stage"] = "tool"
    if name == "create_episode" and outcome.get("ok"):
        res_data = outcome.get("result") or {}
        new_ep = res_data.get("episode_dir")
        if new_ep and res_data.get("graduated", True):
            from pathlib import Path

            state.context = replace(
                state.context,
                episode_dir=Path(str(new_ep)).resolve(),
                scope="creative",
                session_kind="episode",
                project_dir=None,
            )
    loop_types.trace(control, index, name, trace_args, content=vision.split_outcome(outcome)[0])
    raw_outcome = outcome
    outcome, out_len = state.maybe_spill_single_outcome(
        outcome,
        call_id=str(call.get("id") or f"s{index}"),
        name=name,
        total_calls_in_step=len(calls),
        used_chars=step_batch_chars,
    )
    step_batch_chars += out_len
    if decision.provenance == "human" or (name == "write_episode_file" and outcome.get("ok")):
        # 经人批准的执行完成后清空（§2.3 第 5 条）。D48：成功写期文件后也清
        state.clear_dedup()
    state.commit_tool(call, name, args, outcome, raw_outcome=raw_outcome)
    return step_batch_chars, None


def _handle_keyboard_interrupt(state: loop_state.LoopState) -> dict[str, Any]:
    """落点表（§2.2 第 4 条）：补合成结果 → 收尾或回滚。"""
    control = state.control
    live = state.live
    with loop_types.stopping(control):
        loop_parallel.drain_parallel_abort(
            state, loop_types.SYNTH_HUMAN_UNEXECUTED, loop_types.SYNTH_UNKNOWN
        )
        call = live["call"]
        if call is not None:
            if live["stage"] == "hook":
                state.commit_tool(call, str(live["name"]), dict(live.get("args") or {}), live["outcome"])
                live["outcome"] = None
            elif live["stage"] == "tool" and live["outcome"] is not None:
                state.tool_executions += 1
                state.commit_tool(call, str(live["name"]), dict(live.get("args") or {}), live["outcome"])
                live["outcome"] = None
            else:
                text = loop_types.SYNTH_HUMAN_VOIDED if live["stage"] == "review" else loop_types.SYNTH_UNKNOWN
                control.commit(
                    loop_types.tool_message(call, {"ok": False, "error": text}), "synthetic_tool"
                )
            state.synthesize_rest(live["index"] + 1, loop_types.SYNTH_HUMAN_UNEXECUTED)
            live["call"] = None
        elif live.get("rest_from") is not None:
            state.synthesize_rest(live["rest_from"], loop_types.SYNTH_HUMAN_UNEXECUTED)
            live["rest_from"] = None
    return loop_chat.stop_turn(
        state,
        "interrupted",
        slim_wrapup=(
            live.get("stage") == "model"
            and (
                max(state.sent_wire_bytes, state.sent_message_bytes) > settings.TIMEOUT_SLIM_BYTES
                or state.sent_message_chars > settings.TIMEOUT_SLIM_CHARS
            )
        ),
    )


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
    effective_root = root if root is not None else context.root
    cfg = config if config is not None else settings.load_llm_config(effective_root)

    if cfg is None:
        final = settings.local_directive_message(context.scope, "缺少 config/agent.json 或环境变量密钥")
        return loop_types.loop_result(list(messages), final=final, stopped="degraded")

    tools = build_tool_schemas(effective_root)
    purpose = settings.purpose_for_scope(context.scope)

    bare = control is None
    convo = list(messages) if bare else messages
    if bare:
        control = loop_types.LoopControl(
            interrupt=None,
            commit=lambda message, origin: convo.append(message),
            review=loop_types.bare_review(approve),
            critical_tools=frozenset(),
        )

    state = loop_state.LoopState.create(
        convo=convo,
        context=context,
        effective_root=effective_root,
        cfg=cfg,
        tools=tools,
        purpose=purpose,
        bare=bare,
        control=control,
        egress_trusted=egress_trusted,
    )

    try:
        while True:
            if state.bare and (
                state.replies_since_cp >= settings.BARE_LOOP_CAP
                or state.execs_since_cp >= settings.BARE_LOOP_CAP
            ):
                state.checkpoints += 1
                state.live["call"] = None
                return loop_chat.stop_turn(state, "checkpoint_stop")

            state.live["call"] = None
            state.live["calls"] = []
            state.live["index"] = 0
            state.live["parallel"] = None

            compact_abort = _maybe_compact_before_request(state)
            if compact_abort is not None:
                return compact_abort

            state.live["stage"] = "model"
            reply = loop_chat.chat_with_recovery(state)
            state.control.commit(reply, "assistant")
            state.llm_calls += 1
            state.replies_since_cp += 1

            calls = reply.get("tool_calls") or []
            if not calls:
                if state.deliver_steer(str(reply.get("content") or "")):
                    continue
                return state.build_result(final=reply, stopped="done", final_step=state.step_seq)

            state.live["calls"] = calls
            index = 0
            step_batch_chars = 0
            while index < len(calls):
                if _is_parallel_candidate(state, calls[index]):
                    run_end = index + 1
                    while run_end < len(calls) and _is_parallel_candidate(state, calls[run_end]):
                        run_end += 1
                    if run_end - index >= 2:
                        before_len = len(state.convo)
                        index = loop_parallel.run_parallel_readonly_batch(
                            state, calls, index, run_end, prior_batch_chars=step_batch_chars
                        )
                        step_batch_chars += sum(
                            len(str(m.get("content") or ""))
                            for m in state.convo[before_len:]
                            if isinstance(m, dict) and m.get("role") == "tool"
                        )
                        continue

                step_batch_chars, stop_res = _execute_serial_call(
                    state, calls, index, step_batch_chars, approve=approve
                )
                if stop_res is not None:
                    return stop_res
                index += 1

            state.live["call"] = None
            state.deliver_steer()

    except KeyboardInterrupt:
        return _handle_keyboard_interrupt(state)
    except PermissionError as exc:
        return state.build_result(stopped="blocked", rollback=True, error=str(exc))
    except settings.LLMError as exc:
        if exc.error_kind in media_caps.NON_WRAPUP_MEDIA_ERROR_KINDS:
            return loop_chat.stop_turn(state, "error", error=str(exc), skip_wrapup=True)
        is_ovf = loop_types.is_context_overflow_error(exc)
        is_slim = is_ovf or exc.error_kind in (
            "ttfb_timeout",
            "stream_idle_timeout",
            "timeout",
            "context_overflow",
        )
        return loop_chat.stop_turn(state, "error", error=str(exc), overflow=is_ovf, slim_wrapup=is_slim)
    except Exception as exc:  # noqa: BLE001 - 意外异常也走「先收尾后停」，不假装无事发生
        if state.live.get("parallel") is not None:
            with loop_types.stopping(state.control):
                err_text = f"工具批执行异常中止（{type(exc).__name__}: {exc}）"
                loop_parallel.drain_parallel_abort(state, err_text, err_text)
        return loop_chat.stop_turn(state, "error", error=f"{type(exc).__name__}: {exc}")
