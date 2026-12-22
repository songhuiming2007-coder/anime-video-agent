"""只读免卡工具并行批执行、批溢出落盘与中断排空。"""

from __future__ import annotations

import concurrent.futures
import json
import time
from dataclasses import replace
from typing import Any

from pipeline.agent import vision
from pipeline.agent.tools import ToolContext, execute_tool, lookup_kind
from . import loop_state, loop_types, settings


def exec_parallel_item(
    name: str, args: dict[str, Any], exec_ctx: ToolContext
) -> dict[str, Any]:
    try:
        return execute_tool(name, args, exec_ctx)
    except Exception as exc:  # noqa: BLE001 - 单条工具异常作为数据回喂，避免破坏同批 tool_call_id 配对
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def drain_parallel_abort(
    state: loop_state.LoopState, unexecuted_text: str, started_fallback_text: str
) -> None:
    live = state.live
    control = state.control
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
            control.commit(
                loop_types.tool_message(
                    c,
                    loop_types.duplicate_outcome(
                        entry["name"], aged_exhausted=bool(entry.get("aged_exhausted"))
                    ),
                ),
                "synthetic_tool",
            )
        elif entry["kind"] == "rejected":
            control.commit(
                loop_types.tool_message(c, loop_types.reject_outcome(entry["decision"])),
                "synthetic_tool",
            )
        elif j in done_map:
            state.tool_executions += 1
            kind = lookup_kind(entry["name"], entry["args"])
            if kind is not None:
                state.lookups[kind] += 1
            state.commit_tool(c, entry["name"], entry["args"], done_map[j])
        else:
            control.commit(
                loop_types.tool_message(c, {"ok": False, "error": fallback_err}),
                "synthetic_tool",
            )
        committed.add(j)
    if (
        not par.get("started")
        and live["call"] is not None
        and live["index"] not in entry_indices
        and live["index"] not in committed
    ):
        text = loop_types.SYNTH_HUMAN_VOIDED if live["stage"] == "review" else unexecuted_text
        control.commit(
            loop_types.tool_message(live["call"], {"ok": False, "error": text}),
            "synthetic_tool",
        )
        committed.add(live["index"])
        rest_start = max(live["index"] + 1, max(committed) + 1)
    else:
        rest_start = max(par["next_index"], (max(committed) + 1) if committed else par["next_index"])
    state.synthesize_rest(rest_start, unexecuted_text)
    live["parallel"] = None
    live["call"] = None


def _plan_parallel_batch(
    state: loop_state.LoopState,
    calls: list[dict[str, Any]],
    start: int,
    run_end: int,
    par_state: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, int]:
    batch_entries: list[dict[str, Any]] = par_state["entries"]
    runnable: list[dict[str, Any]] = []
    human_tail: dict[str, Any] | None = None
    stop_at = run_end
    live = state.live
    control = state.control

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
        state.maybe_release_stale_media_dedup(name, key)
        if key in state.dedup:
            state.tool_calls_made += 1
            state.turn_tally[name] = state.turn_tally.get(name, 0) + 1
            state.duplicates_rejected += 1
            batch_entries.append({
                "kind": "duplicate",
                "index": j,
                "call": call,
                "name": name,
                "args": args,
                "trace_args": trace_args,
                "aged_exhausted": key in state.aged_exhausted,
            })
            live["call"] = None
            par_state["next_index"] = j + 1
            continue
        live["stage"] = "review"
        par_decision = control.review(name, args)
        live["stage"] = "tool"
        state.tool_calls_made += 1
        state.turn_tally[name] = state.turn_tally.get(name, 0) + 1
        state.dedup[key] = None
        if not par_decision.ok:
            batch_entries.append({
                "kind": "rejected",
                "index": j,
                "call": call,
                "name": name,
                "args": args,
                "trace_args": trace_args,
                "decision": par_decision,
            })
            live["call"] = None
            par_state["next_index"] = j + 1
            continue
        if par_decision.provenance == "human":
            # 已由人审批准：保留已拿到的 decision，在前面并发项完成后串行执行（不二次弹卡）
            human_tail = {
                "index": j,
                "call": call,
                "name": name,
                "args": args,
                "trace_args": trace_args,
                "decision": par_decision,
            }
            stop_at = j + 1
            live["call"] = None
            par_state["next_index"] = j
            break
        eff_llm_cfg = settings.resolve_config_for_purpose(state.cfg, state.purpose, root=state.effective_root)
        exec_ctx = replace(
            state.context,
            confirmed=True,
            human_approved=False,
            bound=None,
            llm_config=eff_llm_cfg,
            llm_purpose=state.purpose,
        )
        entry = {
            "kind": "run",
            "index": j,
            "call": call,
            "name": name,
            "args": args,
            "trace_args": trace_args,
            "exec_ctx": exec_ctx,
        }
        batch_entries.append(entry)
        runnable.append(entry)
        live["call"] = None
        par_state["next_index"] = j + 1
    return runnable, human_tail, stop_at


def _commit_nonrun_entry(
    state: loop_state.LoopState, entry: dict[str, Any], committed_set: set[int]
) -> int:
    control = state.control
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
                control.commit(loop_types.tool_message(call, dup_out), "synthetic_tool")
            finally:
                committed_set.add(j)
        loop_types.trace(control, j, name, trace_args, content=dup_out, duplicate=True)
        return len(json.dumps(dup_out, ensure_ascii=False))
    rejected = loop_types.reject_outcome(entry["decision"])
    loop_types.trace(control, j, name, trace_args)
    with loop_types.deferring(control):
        try:
            control.commit(loop_types.tool_message(call, rejected), "synthetic_tool")
        finally:
            committed_set.add(j)
    loop_types.trace(
        control,
        j,
        name,
        trace_args,
        content=rejected,
        human_rejected=(entry["decision"].provenance == "human"),
    )
    return len(json.dumps(rejected, ensure_ascii=False))


def _execute_human_tail(
    state: loop_state.LoopState,
    human_tail: dict[str, Any],
    *,
    total_calls: int,
    batch_used_chars: int,
) -> int:
    control = state.control
    live = state.live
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
    if control.on_exec_started is not None:
        control.on_exec_started(str(call.get("id", "")), name)
    eff_llm_cfg = settings.resolve_config_for_purpose(state.cfg, state.purpose, root=state.effective_root)
    exec_ctx = replace(
        state.context,
        confirmed=True,
        human_approved=True,
        bound=tail_decision.bind,
        llm_config=eff_llm_cfg,
        llm_purpose=state.purpose,
    )
    state.active_tools[j] = {
        "index": j,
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
        state.active_tools.pop(j, None)
    outcome = live["outcome"]
    live["outcome"] = None
    state.tool_executions += 1
    state.execs_since_cp += 1
    kind = lookup_kind(name, args)
    if kind is not None:
        state.lookups[kind] += 1
    if name == "acquire_propose" and outcome.get("ok") and control.post_execute is not None:
        live["stage"] = "hook"
        try:
            outcome = control.post_execute(name, args, outcome)
        except KeyboardInterrupt as exc:
            live["outcome"] = getattr(exc, "outcome", None) or outcome
            raise
        live["stage"] = "tool"
    loop_types.trace(control, j, name, tail_trace_args, content=vision.split_outcome(outcome)[0])
    raw_outcome = outcome
    outcome, tail_len = state.maybe_spill_single_outcome(
        outcome,
        call_id=str(call.get("id") or f"h{j}"),
        name=name,
        total_calls_in_step=total_calls,
        used_chars=batch_used_chars,
    )
    batch_used_chars += tail_len
    state.clear_dedup()
    with loop_types.deferring(control):
        try:
            state.commit_tool(call, name, args, outcome, raw_outcome=raw_outcome)
        finally:
            live["call"] = None
            live["rest_from"] = j + 1
    live["rest_from"] = None
    return batch_used_chars


def run_parallel_readonly_batch(
    state: loop_state.LoopState,
    calls: list[dict[str, Any]],
    start: int,
    run_end: int,
    *,
    prior_batch_chars: int = 0,
) -> int:
    """执行连续 >=2 条只读免卡工具调用：主线程预检判重/review，线程池并发执行，按原 index 顺序落史。"""
    control = state.control
    live = state.live
    batch_entries: list[dict[str, Any]] = []
    par_state: dict[str, Any] = {
        "entries": batch_entries,
        "done": {},
        "committed": set(),
        "started": False,
        "next_index": start,
    }
    live["parallel"] = par_state
    runnable, human_tail, stop_at = _plan_parallel_batch(state, calls, start, run_end, par_state)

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
            if entry["kind"] in ("duplicate", "rejected"):
                batch_used_chars += _commit_nonrun_entry(state, entry, committed_set)
                continue
            loop_types.trace(control, j, name, trace_args)
            if control.on_exec_started is not None:
                control.on_exec_started(str(call.get("id", "")), name)
            state.active_tools[j] = {
                "index": j,
                "name": name,
                "summary": loop_state.tool_activity_summary(name, args),
                "started_ms": int(time.time() * 1000),
            }
            state.emit_tools_activity()
            try:
                outcome = exec_parallel_item(name, args, entry["exec_ctx"])
            finally:
                state.active_tools.pop(j, None)
            loop_types.trace(control, j, name, trace_args, content=vision.split_outcome(outcome)[0])
            outcome, out_len = state.maybe_spill_single_outcome(
                outcome,
                call_id=str(call.get("id") or f"p{j}"),
                name=name,
                total_calls_in_step=len(calls),
                used_chars=batch_used_chars,
            )
            batch_used_chars += out_len
            done_outcomes[j] = outcome
            with loop_types.deferring(control):
                state.tool_executions += 1
                state.execs_since_cp += 1
                kind = lookup_kind(name, args)
                if kind is not None:
                    state.lookups[kind] += 1
                try:
                    state.commit_tool(call, name, args, outcome)
                finally:
                    committed_set.add(j)
        live["parallel"] = None
    else:
        now_ms = int(time.time() * 1000)
        for entry in batch_entries:
            if entry["kind"] == "run":
                loop_types.trace(control, entry["index"], entry["name"], entry.get("trace_args", entry["args"]))
                if control.on_exec_started is not None:
                    control.on_exec_started(str(entry["call"].get("id", "")), entry["name"])
                state.active_tools[entry["index"]] = {
                    "index": entry["index"],
                    "name": entry["name"],
                    "summary": loop_state.tool_activity_summary(entry["name"], entry["args"]),
                    "started_ms": now_ms,
                }
        state.emit_tools_activity()
        workers = min(len(runnable), settings.MAX_PARALLEL_READONLY_TOOLS)
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        fut_to_entry: dict[concurrent.futures.Future[dict[str, Any]], dict[str, Any]] = {}
        try:
            fut_to_entry = {
                pool.submit(exec_parallel_item, e["name"], e["args"], e["exec_ctx"]): e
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
                    state.active_tools.pop(e["index"], None)
                    loop_types.trace(
                        control,
                        e["index"],
                        e["name"],
                        e.get("trace_args", e["args"]),
                        content=vision.split_outcome(outcome)[0],
                    )
                if completed and state.active_tools:
                    state.emit_tools_activity()
        except BaseException:
            for e in runnable:
                state.active_tools.pop(e["index"], None)
            for fut in fut_to_entry:
                fut.cancel()
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            for e in runnable:
                state.active_tools.pop(e["index"], None)
            pool.shutdown(wait=True)

        batch_used_chars += state.apply_parallel_batch_budget(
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
            if entry["kind"] in ("duplicate", "rejected"):
                batch_used_chars += _commit_nonrun_entry(state, entry, committed_set)
                continue
            outcome = done_outcomes[j]
            with loop_types.deferring(control):
                state.tool_executions += 1
                state.execs_since_cp += 1
                kind = lookup_kind(name, args)
                if kind is not None:
                    state.lookups[kind] += 1
                try:
                    state.commit_tool(call, name, args, outcome)
                finally:
                    committed_set.add(j)
        live["parallel"] = None

    if human_tail is not None:
        _execute_human_tail(state, human_tail, total_calls=len(calls), batch_used_chars=batch_used_chars)
    return stop_at
