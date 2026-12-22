"""工具调用状态机的显式回合状态 `LoopState`（去重、老化追踪、批溢出落盘与结果装配）。"""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pipeline.agent import media
from pipeline.agent.aging import (
    age_tool_results,
    age_tool_results_at_indices,
    annotate_assistant_provenance,
    last_turn_boundary,
    pinned_budget_chars,
)
from pipeline.agent.compact import WorkingBudget
from pipeline.agent.tools import (
    MAX_BATCH_TOOL_CHARS,
    TOOL_SCHEMAS,
    ToolContext,
    active_script_path,
    spill_tool_outcome,
)
from . import loop_types, settings


def tool_activity_summary(name: str, args: dict[str, Any]) -> str:
    for key in ("description", "path", "filename", "url", "query", "command", "anime"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            s = " ".join(val.split())
            return s[:60] + ("…" if len(s) > 60 else "")
    return name


@dataclass
class LoopState:
    """`run_tool_loop` 单回合显式可变状态，替代 25 个嵌套闭包共享 nonlocal。"""

    convo: list[dict[str, Any]]
    context: ToolContext
    effective_root: Path | None
    cfg: settings.LLMConfig
    tools: list[dict[str, Any]]
    purpose: str
    bare: bool
    control: loop_types.LoopControl
    egress_trusted: Sequence[str]
    model_window: int | None
    working_budget: WorkingBudget
    max_pinned_chars: int
    disabled_thoughts_models: set[str]
    loop_spill_tag: str = field(default_factory=lambda: f"turn-{secrets.token_hex(3)}")

    # D175：dedup 键 → 当前活跃已提交工具消息在 convo 中的下标（预登记 / 被拒为 None）
    dedup: dict[tuple[str, str], int | None] = field(default_factory=dict)
    dedup_index_to_entry: dict[int, tuple[tuple[str, str], dict[str, Any]]] = field(default_factory=dict)
    aged_releases: dict[tuple[str, str], int] = field(default_factory=dict)
    aged_exhausted: set[tuple[str, str]] = field(default_factory=set)
    turn_tally: dict[str, int] = field(default_factory=dict)

    llm_calls: int = 0
    tool_calls_made: int = 0
    tool_executions: int = 0
    duplicates_rejected: int = 0
    checkpoints: int = 0
    llm_retries: int = 0
    replies_since_cp: int = 0
    execs_since_cp: int = 0

    prompt_chars: int = 0
    sent_message_chars: int = 0
    sent_message_bytes: int = 0
    sent_wire_bytes: int = 0
    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    thoughts_tokens: int | None = None
    usage_anchor: tuple[int, int, int, int] | None = None

    intra_turn_aged_indices: set[int] = field(default_factory=set)
    pin_released: bool = False
    proactive_notified: bool = False
    proactive_hard_notified: bool = False

    step_seq: int = 0
    current_step: int = 0
    active_tools: dict[int, dict[str, Any]] = field(default_factory=dict)
    comp: dict[str, Any] = field(
        default_factory=lambda: {"compacted": False, "tokens_before": None, "tokens_after": None}
    )
    lookups: dict[str, int] = field(default_factory=loop_types.zero_lookups)
    started: float = field(default_factory=time.monotonic)
    live: dict[str, Any] = field(
        default_factory=lambda: {
            "calls": [],
            "index": 0,
            "call": None,
            "stage": None,
            "outcome": None,
            "name": "",
            "args": {},
            "parallel": None,
            "rest_from": None,
        }
    )

    @classmethod
    def create(
        cls,
        *,
        convo: list[dict[str, Any]],
        context: ToolContext,
        effective_root: Path | None,
        cfg: settings.LLMConfig,
        tools: list[dict[str, Any]],
        purpose: str,
        bare: bool,
        control: loop_types.LoopControl,
        egress_trusted: Sequence[str],
    ) -> LoopState:
        model_window, working_budget = loop_types.working_budget_for_loop(cfg, purpose, effective_root)
        disabled_models = (
            control.google_thoughts_disabled_models
            if control.google_thoughts_disabled_models is not None
            else set()
        )
        return cls(
            convo=convo,
            context=context,
            effective_root=effective_root,
            cfg=cfg,
            tools=tools,
            purpose=purpose,
            bare=bare,
            control=control,
            egress_trusted=egress_trusted,
            model_window=model_window,
            working_budget=working_budget,
            max_pinned_chars=pinned_budget_chars(model_window),
            disabled_thoughts_models=disabled_models,
            loop_spill_tag=f"{(context.session_id or 'turn')[:12]}-{secrets.token_hex(3)}",
        )

    def emit_activity(self, phase: str, *, step: int | None = None, **fields: Any) -> None:
        if self.control.on_activity is None:
            return
        self.control.on_activity({
            "phase": phase,
            "step": self.current_step if step is None else step,
            "since_ms": int(time.time() * 1000),
            **fields,
        })

    def emit_tools_activity(self) -> None:
        if self.active_tools:
            self.emit_activity("tools", active=[self.active_tools[k] for k in sorted(self.active_tools)])

    def active_pin_paths(self) -> frozenset[str]:
        if self.pin_released:
            return frozenset()
        p = active_script_path(self.context.episode_dir)
        return frozenset({str(p)}) if p is not None else frozenset()

    def current_stale_paths(self) -> frozenset[str]:
        if self.control.stale_paths is None:
            return frozenset()
        return frozenset(self.control.stale_paths())

    def base_aged(self, msgs: list[dict[str, Any]], *, allow_pin: bool = True) -> list[dict[str, Any]]:
        aged = age_tool_results(
            msgs,
            pin_latest_paths=self.active_pin_paths() if allow_pin else frozenset(),
            stale_paths=self.current_stale_paths(),
            max_pinned_chars=self.max_pinned_chars,
        )
        if self.intra_turn_aged_indices:
            aged = age_tool_results_at_indices(aged, self.intra_turn_aged_indices)
        # D106：请求期确定性出处加签（仅早于本轮边界的已结束回合，保 KV Cache 单调稳定、不改 session.jsonl）
        return annotate_assistant_provenance(msgs, aged_messages=aged, exempt_last_turn=True)

    def clear_dedup(self) -> None:
        self.dedup.clear()
        self.dedup_index_to_entry.clear()
        self.aged_releases.clear()
        self.aged_exhausted.clear()

    def maybe_release_stale_media_dedup(self, name: str, key: tuple[str, str]) -> None:
        """若同回合先前 `inspect_media` 文件已变脏/缺失，或期间已看过其他媒体需要回看，则按配额释放判重键。"""
        if name != "inspect_media" or key not in self.dedup:
            return
        prev_idx = self.dedup[key]
        if prev_idx is None or not (0 <= prev_idx < len(self.convo)):
            return
        prev_msg = self.convo[prev_idx]
        prev_ref = prev_msg.get(settings.MEDIA_KEY) if isinstance(prev_msg, dict) else None
        if isinstance(prev_ref, dict) and not media.is_media_ref_fresh(prev_ref):
            self.dedup.pop(key, None)
            self.aged_exhausted.discard(key)
            return
        # D186：媒体改为仅紧邻步挂载后，若期间已执行过 >= MAX_MEDIA_PER_TURN 次其他 inspect_media，
        # 允许受配额保护地回看先前片段；紧邻连续同参重调仍严格判重防打转。
        later_media_calls = sum(
            1
            for m in self.convo[prev_idx + 1 :]
            if isinstance(m, dict) and m.get("role") == "tool" and isinstance(m.get(settings.MEDIA_KEY), dict)
        )
        if later_media_calls >= media.MAX_MEDIA_PER_TURN:
            count = self.aged_releases.get(key, 0)
            if count < settings.MAX_AGED_DEDUP_RELEASES:
                self.aged_releases[key] = count + 1
                self.dedup.pop(key, None)
            else:
                self.aged_exhausted.add(key)

    def release_media_dedup_for_call_ids(self, call_ids: set[str]) -> None:
        """`attach_media` 因文件变脏或单回合段数/字节预算省略而未附媒时，按原因释放对应 `inspect_media` 判重键。"""
        if not call_ids or not self.dedup_index_to_entry:
            return
        for idx, (key, msg_obj) in list(self.dedup_index_to_entry.items()):
            if key[0] != "inspect_media" or self.dedup.get(key) != idx:
                continue
            cid = str(msg_obj.get("tool_call_id") or "")
            if not cid or cid not in call_ids:
                continue
            ref = msg_obj.get(settings.MEDIA_KEY)
            if isinstance(ref, dict) and not media.is_media_ref_fresh(ref):
                self.dedup.pop(key, None)
                self.aged_exhausted.discard(key)
            else:
                count = self.aged_releases.get(key, 0)
                if count < settings.MAX_AGED_DEDUP_RELEASES:
                    self.aged_releases[key] = count + 1
                    self.dedup.pop(key, None)
                else:
                    self.aged_exhausted.add(key)

    def reconcile_dedup_after_compaction(self) -> None:
        """D175：回合内自动压缩原地改写 convo 后，重置老化重读配额、重映射保留在 tail 的只读下标并释放已压进摘要的键。"""
        self.aged_releases.clear()
        self.aged_exhausted.clear()
        if not self.dedup_index_to_entry:
            return
        msg_id_to_idx: dict[int, int] = {}
        call_id_to_idx: dict[str, int] = {}
        for new_idx, m in enumerate(self.convo):
            if isinstance(m, dict) and m.get("role") == "tool":
                msg_id_to_idx[id(m)] = new_idx
                cid = str(m.get("tool_call_id") or "")
                if cid:
                    call_id_to_idx[cid] = new_idx
        remapped: dict[int, tuple[tuple[str, str], dict[str, Any]]] = {}
        surviving_latest: dict[tuple[str, str], int] = {}
        tracked_keys: set[tuple[str, str]] = set()
        for _old_idx, (key, msg_obj) in sorted(self.dedup_index_to_entry.items()):
            tracked_keys.add(key)
            new_idx = msg_id_to_idx.get(id(msg_obj))
            if new_idx is None:
                cid = str(msg_obj.get("tool_call_id") or "")
                if cid:
                    new_idx = call_id_to_idx.get(cid)
            if new_idx is not None:
                remapped[new_idx] = (key, self.convo[new_idx])
                surviving_latest[key] = new_idx
        for key, new_idx in surviving_latest.items():
            if key not in self.dedup or self.dedup[key] is not None:
                self.dedup[key] = new_idx
        for key in tracked_keys - set(surviving_latest):
            if self.dedup.get(key) is not None:
                self.dedup.pop(key, None)
        self.dedup_index_to_entry.clear()
        self.dedup_index_to_entry.update(remapped)

    def commit_tool(
        self,
        call: dict[str, Any],
        name: str,
        args: dict[str, Any],
        outcome: dict[str, Any],
        *,
        raw_outcome: dict[str, Any] | None = None,
    ) -> None:
        msg = loop_types.tool_message(call, outcome)
        self.control.commit(msg, "tool")
        if (
            not self.bare
            and self.convo
            and isinstance(self.convo[-1], dict)
            and self.convo[-1].get("role") == "tool"
            and self.convo[-1].get("tool_call_id") == msg.get("tool_call_id")
        ):
            key = loop_types.dedup_key(name, args)
            # 仅对无副作用只读工具（fail-closed，与 session.py 同口径）登记老化/压缩可释放映射；
            # bash / run_pipeline / fact_add / write_* 等有副作用工具保持 dedup[key]=None，兑现 aging.py 禁止重放契约。
            if key in self.dedup and TOOL_SCHEMAS.get(name, {}).get("side_effect") is False:
                res_obj = outcome.get("result") if isinstance(outcome, dict) else None
                if isinstance(res_obj, dict) and res_obj.get("spilled") and not res_obj.get("spill_path"):
                    self.dedup.pop(key, None)
                else:
                    idx = len(self.convo) - 1
                    self.dedup_index_to_entry[idx] = (key, self.convo[idx])
                    self.dedup[key] = idx
        if self.control.on_tool_committed is not None:
            self.control.on_tool_committed(
                name, args, raw_outcome if raw_outcome is not None else outcome
            )

    def record_aged_indices(self, base: list[dict[str, Any]], cand: list[dict[str, Any]]) -> None:
        boundary = last_turn_boundary(base)
        for idx, (old_m, new_m) in enumerate(zip(base, cand)):
            if boundary is not None and idx <= boundary:
                continue
            if old_m is not new_m and isinstance(new_m, dict) and new_m.get("role") == "tool":
                if idx in self.intra_turn_aged_indices:
                    continue
                self.intra_turn_aged_indices.add(idx)
                entry = self.dedup_index_to_entry.get(idx)
                if entry is not None:
                    key = entry[0]
                    if self.dedup.get(key) == idx:
                        count = self.aged_releases.get(key, 0)
                        if count < settings.MAX_AGED_DEDUP_RELEASES:
                            self.aged_releases[key] = count + 1
                            self.dedup.pop(key, None)
                        else:
                            self.aged_exhausted.add(key)

    def synthesize_rest(self, start: int, text: str) -> None:
        for rest in self.live["calls"][start:]:
            self.control.commit(
                loop_types.tool_message(rest, {"ok": False, "error": text}), "synthetic_tool"
            )

    def deliver_steer(self, answered: str | None = None) -> bool:
        """D79：把排队消息逐条写史（user 消息带 STEER_KEY）。返回是否送达了任何消息。"""
        if self.control.drain_steer is None:
            return False
        items = self.control.drain_steer()
        if not items:
            return False
        for item in items:
            msg: dict[str, Any] = {
                "role": "user",
                "content": str(
                    item.get("formatted_text")
                    if item.get("formatted_text") is not None
                    else item.get("text", "")
                ),
                settings.STEER_KEY: True,
            }
            if isinstance(item.get("annotations_meta"), dict):
                msg[settings.ANNOTATIONS_KEY] = item["annotations_meta"]
            self.control.commit(msg, "user_steer")
        if self.control.on_steer is not None:
            self.control.on_steer([str(item.get("id", "")) for item in items], answered)
        return True

    def local_note(self, reason: str, wrapup_error: str | None) -> str:
        detail = "、".join(f"{name}×{count}" for name, count in self.turn_tally.items()) or "无"
        why = f"失败（{wrapup_error}）" if wrapup_error else "未产生可用答复"
        return (
            f"[收尾·本地] 本轮在第 {self.llm_calls} 次模型调用后因{loop_types.STOP_REASON_TEXT.get(reason, reason)}"
            f"停止；工具调用 {self.tool_calls_made} 次（{detail}）；收尾调用{why}。"
            "已执行的工具结果保留在会话中。"
        )

    def spill_dir(self) -> Path | None:
        if self.context.episode_dir is not None:
            return Path(self.context.episode_dir)
        if self.context.project_dir is not None:
            return Path(self.context.project_dir)
        return None

    def maybe_spill_single_outcome(
        self,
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
            spill_dir=self.spill_dir(),
            max_inline_chars=cap,
            turn_id=f"{self.loop_spill_tag}-s{self.llm_calls}",
        )
        return slimmed, len(json.dumps(slimmed, ensure_ascii=False))

    def apply_parallel_batch_budget(
        self,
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
        spill_base = self.spill_dir()
        turn_tag = f"{self.loop_spill_tag}-s{self.llm_calls}"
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

    def build_result(
        self,
        *,
        stopped: str,
        final: dict[str, Any] | None = None,
        local_note: str | None = None,
        rollback: bool = False,
        wrapup: str = "none",
        error: str | None = None,
        final_step: int | None = None,
    ) -> dict[str, Any]:
        return loop_types.loop_result(
            self.convo,
            final=final,
            local_note=local_note,
            stopped=stopped,
            rollback=rollback,
            llm_calls=self.llm_calls,
            tool_calls_made=self.tool_calls_made,
            tool_executions=self.tool_executions,
            duplicates_rejected=self.duplicates_rejected,
            checkpoints=self.checkpoints,
            wrapup=wrapup,
            error=error,
            prompt_chars=self.prompt_chars,
            lookups=self.lookups,
            prompt_tokens=self.prompt_tokens,
            cached_tokens=self.cached_tokens,
            thoughts_tokens=self.thoughts_tokens,
            compaction=self.comp,
            llm_retries=self.llm_retries,
            elapsed_s=time.monotonic() - self.started,
            final_step=final_step,
        )
