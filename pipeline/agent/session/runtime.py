"""AgentSession 主回合状态机、流式回调、人审门控与执行后钩子。"""

from __future__ import annotations
import copy
import os
import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from pipeline import paths
from pipeline.agent import llm as llm_module  # 晚绑定：测试打桩 pipeline.agent.llm.run_tool_loop 要生效
from pipeline.agent.llm import Decision, LoopControl
from pipeline.agent.session_log import (
    SCHEMA as SCHEMA_NAME,
    SessionLogBroken,
)
from . import types, presentation, gate, script_sync, context_ops

if TYPE_CHECKING:
    from .host import SessionHost


class AgentSession:
    """一条会话线（主会话或子会话）。"""

    def __init__(
        self,
        host: SessionHost,
        *,
        scope_mode: str,
        persist: bool,
        extra_prompt: str = "",
    ) -> None:
        self.host = host
        self.scope_mode = scope_mode
        self.persist = persist
        self.extra_prompt = extra_prompt
        self.interrupt = host.interrupt
        self.channel = host.channel
        self._scope_override = host.scope_override
        self.messages: list[dict[str, Any]] = []
        self._turn_id = ""
        self._draft_writes = 0  # 本轮已放行的草稿写入次数（2026-10-08 spec §A：免卡限次）
        self._scope = scope_mode
        self._log_broken = False
        self._last_records: list[dict[str, Any]] = []
        self._injected_docs: dict[str, str] = {}
        self._tool_summaries: dict[int, str] = {}  # 本条回复内 index → start 帧的 summary（end 帧复用）
        self._tool_args: dict[int, dict[str, Any]] = {}  # D173：本条回复内 index → start 帧的 args（end 帧提炼结果预览用）
        self._tool_commands: dict[int, str] = {}   # D76：bash 调用 index → 完整命令（摘要只有 80 字，复制要原文）
        self._tool_descriptions: dict[int, str] = {}  # D80：bash 调用 index → 模型给的用途（工具行主文本）
        self._turn_secrets: list[str] | None = None  # D176：单回合内缓存已知密钥列表，避免每条工具重复扫盘
        # D62 上下文压缩：摘要器失败 / 膨胀 / 压不了之后本会话不再自动压缩（spec §4.5）
        self.auto_compact_disabled = False
        # 本回合最近一次压缩点：(压缩后长度, tracker 快照)。回合要回滚时只回到这里（spec §九 偏离 10）
        self._rollback_mark: tuple[int, Any] | None = None
        self._turn_compaction: dict[str, Any] | None = None  # 本回合压缩记账：首次压缩前、末次压缩后
        self._tracker: Any = None
        self._egress_trusted: list[str] = []
        self._root: Path | None = None
        self._ep_dir: Path | None = host.ep_dir
        self._context_ops = context_ops.SessionContextOps(self)
        # 流式正文增量聚合缓冲（避免逐 token 发海量 IPC 帧：满 48 字、遇换行或距上次推送 >=50 ms 即刷出）
        self._stream_buf: list[str] = []
        self._stream_buf_chars = 0
        self._stream_last_flush = 0.0
        # D173：流式思考增量聚合缓冲（与正文增量同策略批攒刷出）
        self._think_buf: list[str] = []
        self._think_buf_chars = 0
        self._think_last_flush = 0.0
        # Google 原生协议本会话已触发 MALFORMED_RESPONSE / 空包熔断关闭 includeThoughts 的模型集合
        self._google_thoughts_disabled_models: set[str] = set()
        # 当前回合内第几次模型调用（1-based，由 llm.py 经 on_activity 推进；供流式/定型内容块精确按 (turn_id, step) 对齐）
        self._current_step = 0
        # D106：本回合实际生效的模型名（写入 turn_end.model，供中途换模型检测）
        self._turn_model: str | None = None

    # ---- 会话记录 ----

    def set_scope_override(self, value: str | None) -> None:
        self._scope_override = value

    # ---- SessionContextPort 显式端口（供 SessionContextOps 组合协作者调用） ----

    @property
    def log_broken(self) -> bool:
        return self._log_broken

    @property
    def turn_id(self) -> str:
        return self._turn_id

    @property
    def current_step(self) -> int:
        return self._current_step

    @property
    def current_scope(self) -> str:
        return self._scope

    @property
    def active_root(self) -> Path | None:
        return self._root

    @property
    def active_ep_dir(self) -> Path | None:
        return self._ep_dir

    @property
    def active_tracker(self) -> Any:
        return self._tracker

    @property
    def egress_trusted(self) -> list[str]:
        return self._egress_trusted

    def build_status_card(self, scope: str, status: Any) -> str:
        return self._status_card(scope, status)

    def commit_message(
        self, message: dict[str, Any], origin: str, docs: list[dict[str, str]] | None = None
    ) -> None:
        self._commit(message, origin, docs=docs)

    def record_event(self, record: dict[str, Any], origin: str | None = None) -> None:
        self._record(record, origin=origin)

    def ensure_session_opened(self, scope: str, tracker: Any, root: Path | None) -> None:
        self._open_session(scope, tracker, root)

    def consume_injected_docs(self) -> dict[str, str]:
        docs = self._injected_docs
        self._injected_docs = {}
        return docs

    def record_compaction_mark(
        self,
        messages_len: int,
        tracker_snapshot: Any,
        tokens_before: int | None,
        tokens_after: int,
    ) -> None:
        self._rollback_mark = (messages_len, tracker_snapshot)
        first = self._turn_compaction or {"tokens_before": tokens_before}
        self._turn_compaction = {**first, "tokens_after": tokens_after}

    def compact(
        self,
        messages: list[dict[str, Any]],
        *,
        tracker: Any,
        root: Path | None = None,
        scope: str | None = None,
        trigger: str = "manual",
        status_card: str | None = None,
        reinject_card: str | None = None,
        reading: Any = None,
    ) -> dict[str, Any]:
        return self._context_ops.compact(
            messages,
            tracker=tracker,
            root=root,
            scope=scope,
            trigger=trigger,
            status_card=status_card,
            reinject_card=reinject_card,
            reading=reading,
        )

    def _status_card(self, scope: str, status: Any) -> str:
        return context_ops.build_session_status_card(self.host, scope, status)

    def _stale_script_paths(self) -> frozenset[str]:
        return self._context_ops.stale_script_paths()

    def _has_full_script_read(self, messages: list[dict[str, Any]], target_str: str) -> bool:
        return self._context_ops.has_full_script_read(messages, target_str)

    def _sync_active_script(self, messages: list[dict[str, Any]], tracker: Any) -> None:
        self._context_ops.sync_active_script(messages, tracker)

    def _on_tool_committed(self, name: str, args: dict[str, Any], outcome: dict[str, Any]) -> None:
        self._context_ops.on_tool_committed(name, args, outcome)

    def _record(self, record: dict[str, Any], origin: str | None = None) -> None:
        if not self.persist or self._log_broken:
            return
        lease = self.host.lease
        if lease is None:
            return
        try:
            if origin is not None:
                record = {**record, "origin": origin}
            lease.append({**record, "turn_id": record.get("turn_id") or self._turn_id})
        except SessionLogBroken as exc:
            # 会话记录丢了就无法恢复：标记损坏，此后不再写盘，绝不静默继续（§2.5）
            self._log_broken = True
            self.channel.show("stderr", {"text": f"[会话] 记录写盘失败，本会话此后不再落盘：{exc}"})

    def _commit(self, message: dict[str, Any], origin: str, docs: list[dict[str, str]] | None = None) -> None:
        """唯一提交入口：写盘 → 追加进内存（§2.5）。中断不可能落在两步之间。"""
        if origin == "assistant":
            self._discard_thinking_delta()
            thinking_text = presentation.extract_thinking_text(message)
            if thinking_text and self.channel is not None:
                self.channel.show(
                    "thinking",
                    {"turn_id": self._turn_id, "step": getattr(self, "_current_step", 0), "text": thinking_text},
                )
            self._flush_text_delta()
        record: dict[str, Any] = {"k": "msg", "message": message}
        if docs:
            record["docs"] = docs
        # 延迟区闭集（§2.2 第 3 条）：区内到达的中断在退出时才抛，所以下面这两步
        # 不会被**撕开**（MUT-37）。注意 `defer()` 只是在 yield 处接住异常——落在
        # `_record` 里的信号照旧会丢掉后面的 `append`（盘上有、内存里没有 → 配对照
        # 不上 → 下次请求 400），所以这里显式把两步做完再抛。
        with self.interrupt.defer():
            try:
                self._record(record, origin)
            except KeyboardInterrupt:
                self.messages.append(message)
                raise
            self.messages.append(message)

    def _open_session(self, scope: str, tracker: Any, root: Path | None) -> None:
        """首个落盘回合写 `session_start`；带 `--continue` 时写 `segment_start`（§2.5）。"""
        if not self.persist or self.host.lease is None or self.host.sid is not None:
            return
        import hashlib

        resident = tracker.resident_prompt or ""
        resident_sha = hashlib.sha256(resident.encode("utf-8")).hexdigest()
        resume = self.host.resume_state
        if resume is None:
            sid = secrets.token_hex(8)
            # D157：新 sid 的 presence 在首个落盘回合登记（此前协议层还没有 sid 可 claim）
            from pipeline.agent.session_log import claim_sid

            try:
                claim_sid(self.host.lease.ep_dir, sid)
            except Exception:
                pass  # presence 写不进不挡会话：并发 append 的短锁仍保证行不撕裂
            self.host.lease.begin(sid, resumed_from_seq=0)
            self.host.sid = sid
            self._record({
                "k": "session_start", "schema": SCHEMA_NAME, "episode": self._episode_name(),
                "scope_mode": self.scope_mode, "resident_sha256": resident_sha,
                "pid": os.getpid(),
            })
            return
        sid = str(resume["sid"])
        self.host.lease.begin(sid, resumed_from_seq=int(resume.get("last_seq", 0)))
        self.host.sid = sid
        self._record({
            "k": "segment_start", "resident_sha256": resident_sha, "pid": os.getpid(),
            "resumed_from_seq": int(resume.get("last_seq", 0)),
        })
        self._injected_docs = dict(resume.get("docs") or {})
        if resume.get("resident_sha256") and resume["resident_sha256"] != resident_sha:
            self.channel.show("notice", {
                "level": "info", "code": "resident_changed",
                "text": "系统提示常驻层已按当前文件重建（规程/spec 有改动）。",
            })

    def _episode_name(self) -> str:
        return self.host.ep_dir.name if self.host.ep_dir is not None else ""

    # ---- 回合 ----

    def run_turn(
        self,
        line: str,
        *,
        messages: list[dict[str, Any]],
        scope: str,
        status: Any = None,
        tracker: Any = None,
        root: Path | None = None,
        approve_cb: Callable[[str, dict], Any] | None = None,
        turn_id: str | None = None,
        ep_dir: Path | str | None | object = types.HOST_EP,
        annotations: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """跑一轮（§4.7 的处理顺序）。

        `turn_id` 可由调用方给定：协议要先发 `turn_started{turn_id}` 出去，host 才可能
        发回 `interrupt{turn_id}`（§3.1）；终端路径不传，自行生成。
        `ep_dir` 由包装传入（§4.3）：工具上下文的期目录取它；不传（协议进程、测试直调）即登记本身的期。
        """
        from pipeline.agent.assembly import step_key_of
        from pipeline.agent.llm import LLMError, local_directive_message  # noqa: F401

        if tracker is None:
            raise ValueError(
                "tracker 必须由 run_agent_loop 创建并作为会话级单例传入，"
                "严禁在 _dispatch_agent_turn 轮内懒创建（Spec 1 M4 铁律）"
            )
        if self.channel is None:
            # 内核不变量（§2.4.2 第 5 条 / TK-5）：没有可问人的通道，工具循环一步都不许跑。
            # 模型自答的通道不存在，这条断言就是「答复只能来自人」的最后一道机制保证。
            raise RuntimeError("没有可用的通道：拒绝运行工具循环（Spec 9 §2.4.2）")

        self.messages = messages
        self._turn_id = turn_id or secrets.token_hex(8)
        self._current_step = 0
        self._draft_writes = 0
        self._tracker = tracker
        self._root = root
        self._rollback_mark = None
        self._turn_compaction = None
        self._graduated_this_turn = False
        self._pending_create_approval: tuple[str, float | None, str | None] | None = None
        self._discard_text_delta()
        self._discard_thinking_delta()
        self._tool_summaries.clear()
        self._tool_commands.clear()
        self._tool_descriptions.clear()
        self._tool_args.clear()
        self._turn_secrets = None
        self._ep_dir = self.host.ep_dir if ep_dir is types.HOST_EP else (
            Path(ep_dir).resolve() if ep_dir is not None else None  # type: ignore[arg-type]
        )
        effective_scope = self._scope_override or scope
        # 本轮的工具审查一律用调用方给的 scope（终端每轮热推导，M11 锚点不动）；
        # 绝不在这里从 status 重新推一份——那会把 pipeline scope 的回合按产物阶段错配成 creative。
        self._scope = effective_scope
        with self.interrupt.installed():
            snapshot = (len(messages), copy.deepcopy(tracker))
            outcome: dict[str, Any] | None = None
            try:
                # 回合起点的写盘临界区（§2.2 第 3 条）：区内到达的中断等退出后再抛，
                # 写盘与进内存不会被撕开。浮出后由本函数的 except 接住 → interrupted + 回滚。
                with self.interrupt.defer():
                    self._open_session(effective_scope, tracker, root)
                    self._record({
                        "k": "turn_start",
                        "scope": effective_scope,
                        "step_key": step_key_of(status.current_step if status else None),
                    })
                degraded = self._assemble(
                    messages, tracker, status, effective_scope, line, root=root, annotations=annotations,
                )
                if degraded is not None:
                    self.channel.show("stdout", {"text": f"\n{degraded['content']}"})
                    self._finish_turn(snapshot, tracker, {"stopped": "degraded"}, messages)
                    return {"stopped": "degraded", "messages": messages, "final": degraded}

                from pipeline.agent.assembly import route_trusted_texts

                # 出网断言可信集 = (a) 本进程已提交的规程正文 ∪ (b) 路由表当前正文（Spec 16 §5.2.4）
                egress_trusted = [
                    *tracker.trusted_doc_texts, *route_trusted_texts(effective_scope, root=root)
                ]
                self._egress_trusted = egress_trusted  # D62：自动压缩改写前用同一可信集预检
                outcome = llm_module.run_tool_loop(
                    messages,
                    ctx=self._tool_context(effective_scope, root),
                    # D91：本会话的模型 / 推理强度（没设过就是默认配置；缺配置时为 None → 循环自己降级）
                    config=self.host.effective_llm_config(root),
                    egress_trusted=egress_trusted,
                    # approve 显式传 None（裸循环适配器不用），control 才是生产路径。
                    # 现有多处打桩的签名带位置参数 approve，不传就当场 TypeError。
                    approve=None,
                    control=self._control(
                        turn_id=self._turn_id, status=status, root=root, approve_cb=approve_cb
                    ),
                )
            except KeyboardInterrupt:
                # 首个模型请求之前浮出（回合起点/装配期）：本轮 0 条回复 → 回滚（§2.3 第 3 条）
                outcome = {
                    "stopped": "interrupted", "rollback": True,
                    "llm_calls": 0, "tool_calls_made": 0, "tool_executions": 0,
                    "duplicates_rejected": 0, "checkpoints": 0,
                    "wrapup": "skipped" if self.interrupt.skip_wrapup else "none",
                }
            except LLMError as exc:
                self._discard_text_delta()
                self._discard_thinking_delta()
                self.channel.show("stdout", {"text": f"[FAIL] {exc}"})
                self._rollback(messages, snapshot, tracker)
                return {"stopped": "error", "messages": messages, "final": {}}
            except PermissionError as exc:
                self._discard_text_delta()
                self._discard_thinking_delta()
                self.channel.show("stdout", {"text": f"[BLOCKED] 出网被拦截：{exc}"})
                self.channel.show("stdout", {
                    "text": "          本次请求未发出。请改问不含受限内容（密钥/音频清单/补片素材）的问题。"
                })
                self._rollback(messages, snapshot, tracker)
                return {"stopped": "error", "messages": messages, "final": {}}
            self._finish_turn(snapshot, tracker, outcome, messages)
            if outcome.get("stopped") == "interrupted":
                # I-8：非正常停止要看得见（“不知为何停了”比多一行更难查）
                self.channel.show("stdout", {
                    "text": "[中断] 本轮已停止，已执行的工具结果保留在会话中。"
                })
            if self.interrupt.clear_dropped():
                self.channel.show("notice", {
                    "level": "info", "code": "interrupt_dropped",
                    "text": "回合并已结束，这次中断被丢弃（未带进空闲态）。",
                })
            return outcome

    def _finish_turn(
        self, snapshot: tuple, tracker: Any, outcome: dict[str, Any], messages: list[dict[str, Any]]
    ) -> None:
        if outcome.get("stopped") == "degraded":
            return
        if outcome.get("rollback") and not self._rollback(messages, snapshot, tracker):
            outcome["rollback"] = False
        # 压缩记账以会话层为准：压缩落完后才浮出的中断，工具循环那边记不上（审查 #3）
        compaction = self._turn_compaction or {}
        outcome["compacted"] = bool(compaction)
        outcome["tokens_before"] = compaction.get("tokens_before")
        outcome["tokens_after"] = compaction.get("tokens_after")
        from pipeline.agent.tools import turn_error_text  # 延迟 import：与本文件其余 tools 引用同口径（避循环）

        if outcome.get("rollback") or not outcome.get("final"):
            self._discard_thinking_delta()
            self._discard_text_delta()
        else:
            self._discard_thinking_delta()
            self._flush_text_delta()
        sync_state = getattr(tracker, "script_sync", None) or {}
        sync_meta = None if outcome.get("rollback") else script_sync.script_sync_meta(sync_state)
        recorded_model = None if outcome.get("rollback") else self._turn_model
        with self.interrupt.absorbed():
            self._record({
                "k": "turn_end",
                "stopped": outcome.get("stopped", "error"),
                "llm_calls": outcome.get("llm_calls", 0),
                "tool_calls": outcome.get("tool_calls_made", 0),
                "tool_executions": outcome.get("tool_executions", 0),
                "duplicates_rejected": outcome.get("duplicates_rejected", 0),
                "checkpoints": outcome.get("checkpoints", 0),
                "wrapup": outcome.get("wrapup", "none"),
                "duration_s": round(float(outcome.get("elapsed_s", 0.0)), 3),
                "prompt_chars": outcome.get("prompt_chars", 0),
                "prompt_tokens": outcome.get("prompt_tokens"),  # D56：服务商给的输入 token；拿不到为 None
                "cached_tokens": outcome.get("cached_tokens"),  # 服务商缓存命中 token（Google cachedContentTokenCount 等）
                "thoughts_tokens": outcome.get("thoughts_tokens"),  # 服务商思考 token（Google thoughtsTokenCount 等）
                "lookups": outcome.get("lookups"),  # D48 ①：本回合查证调用按类计数；本地指令等无模型回合为 None
                # 报错原文（脱敏、截断）：0 次模型调用就失败的回合，事后只能靠这一行知道是哪一类错（2026-10-13）
                "error": turn_error_text(outcome.get("error"), self._root),
                "recovered": False,
                # D62 人裁决②：压缩改写了工作前提，turn_end 如实带出（desktop 读数「压缩后（压缩前峰值）」用）
                "compacted": outcome["compacted"],
                "tokens_before": outcome["tokens_before"],
                "tokens_after": outcome["tokens_after"],
                "llm_retries": outcome.get("llm_retries", 0),  # D93：本回合模型请求自动重试次数
                **({"model": recorded_model} if recorded_model else {}),
                **({"script_sync_meta": sync_meta} if sync_meta is not None else {}),
            })
            if (
                sync_meta is not None
                and self.persist
                and not self._log_broken
                and self._ep_dir is not None
                and self.host.sid
            ):
                script_sync.persist_script_sync_snapshot(self._ep_dir, self.host.sid, sync_state)
            if isinstance(self.host.resume_state, dict):
                if sync_meta is not None:
                    self.host.resume_state["script_sync"] = copy.deepcopy(sync_state)
                    self.host.resume_state["script_sync_meta"] = copy.deepcopy(sync_meta)
                if recorded_model:
                    self.host.resume_state["last_model"] = recorded_model
            if self._log_broken:
                self.channel.show("notice", {
                    "level": "error", "code": "session_log_broken",
                    "text": "会话记录已损坏，本轮不再落盘。请开新会话（不加 --continue）。",
                })

    def _rollback(self, messages: list[dict[str, Any]], snapshot: tuple, tracker: Any) -> bool:
        """回滚 = 恢复到回合开始时的快照（§2.3 第 3 条）；已跨原地转正边界时禁止回滚以保护日志与状态对称。"""
        if getattr(self, "_graduated_this_turn", False):
            self.channel.show("notice", {
                "level": "warn", "code": "rollback_skipped_after_graduation",
                "text": "本回合已完成建期并原地转正，保留已落盘的立项与工具记录（不跨转正边界回滚）。",
            })
            return False
        mark = self._rollback_mark
        length, saved_tracker = mark if mark is not None else snapshot
        if mark is not None:
            self.channel.show("notice", {
                "level": "warn", "code": "rollback_to_compaction",
                "text": (
                    "本回合压缩过上下文：只回滚到压缩点，压缩本身保留（较早的对话已是摘要）；"
                    "压缩点之前本轮已提交的内容（含本轮的提问）仍在上下文里。"
                ),
            })
        del messages[length:]
        # §2.3 第 3 条 / 🔵-1 / 🟡-6：**只有**显示锁存不回退（`memory_warn_printed`，
        # 免得终端重复打印同一条告警）；告警消息本身随回滚出历史，下一轮重新注入。
        for name in (
            "injected_paths", "active_step_key", "resident_prompt", "active_scope",
            "memory_warn_injected",
            "script_sync",
            "active_model",
        ):
            value = getattr(saved_tracker, name)
            if isinstance(value, set):
                setattr(tracker, name, set(value))
            elif isinstance(value, dict):
                setattr(tracker, name, copy.deepcopy(value))
            else:
                setattr(tracker, name, value)
        self._record({"k": "turn_rollback"})
        return True

    # ---- 装配（原 cli.py:887-976 整段搬入，逻辑不改） ----

    def _assemble(
        self,
        messages: list[dict[str, Any]],
        tracker: Any,
        status: Any,
        scope: str,
        line: str,
        *,
        root: Path | None,
        annotations: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        from pipeline.agent.assembly import (
            assemble_resident_prompt,
            load_injected_doc,
            render_step_injection,
            resolve_step_docs,
            step_key_of,
            trusted_texts_of_docs,
            trusted_texts_of_resident,
        )
        from pipeline.agent.compact import STATUS_CARD_KEY
        from pipeline.agent.llm import last_llm_config_error, local_directive_message
        from pipeline.agent.status_card import build_idea_card

        if tracker.active_scope != scope or not tracker.resident_prompt:
            resident = assemble_resident_prompt(scope, root=root, extra_prompt=self.extra_prompt)
            tracker.resident_prompt = resident.content
            tracker.active_scope = scope
            # 可信集 (a) 常驻层：三份文件各自的原文，**不取** resident_prompt（它含 extra_prompt）
            tracker.trust(trusted_texts_of_resident(resident, root))
            if messages:
                messages[0] = {
                    "role": "system",
                    "content": tracker.get_initial_system_prompt(),
                }

        step_key = step_key_of(status.current_step if status else None)
        step_docs = [
            doc
            for doc in (
                load_injected_doc(p.as_posix(), root=root)
                for p in resolve_step_docs(scope, step_key, root=root, ep_dir=self.host.ep_dir)
            )
            if doc is not None
        ]
        status_card = (
            build_idea_card()
            if self.host.ep_dir is None
            else self._status_card(scope, status)
        )

        if not messages:
            self._commit(
                {"role": "system", "content": tracker.get_initial_system_prompt()},
                "injection",
            )
            if step_docs:
                injection = render_step_injection(
                    step_docs, step_name=status.current_step if status else None
                )
                self._commit({"role": "user", "content": injection}, "injection", docs=script_sync.doc_shas(step_docs))
                tracker.injected_paths.update(d.rel_path for d in step_docs)
                tracker.trust(trusted_texts_of_docs(step_docs, root))  # 可信集 (a) 工序层
            tracker.active_step_key = step_key
        else:
            # 工序切换或同工序条件文档新解锁（如 03.5 批准后解锁 04-clips、01 写完类型后解锁对应题材）均按已注入集去重追加；
            # 稳态回合 new_docs 为空，零追加、保持 KV Cache 前缀稳定
            new_docs = [d for d in step_docs if d.rel_path not in tracker.injected_paths]
            if new_docs:
                injection = render_step_injection(
                    new_docs, step_name=status.current_step if status else None
                )
                self._commit({"role": "user", "content": injection}, "injection", docs=script_sync.doc_shas(new_docs))
                tracker.injected_paths.update(d.rel_path for d in new_docs)
                tracker.trust(trusted_texts_of_docs(new_docs, root))  # 可信集 (a) 工序层
            if step_key != tracker.active_step_key:
                tracker.active_step_key = step_key

        self._context_ops.inject_memory(messages, tracker, scope, root=root)
        self._context_ops.reinject_changed(messages, tracker, scope, status, root=root)
        self._context_ops.inject_project(tracker, root=root)
        if status_card and status_card.strip():
            # 若最近一张状态卡与本轮完全逐字相同，不再重复追加（保持前缀稳定以命中 Implicit KV Cache，
            # 实测 02-长夜盲行连续 70+ 轮处于同一工序时状态卡字节级不变）。
            last_card_text: str | None = None
            for existing in reversed(messages):
                if isinstance(existing, dict) and existing.get(STATUS_CARD_KEY):
                    last_card_text = str(existing.get("content") or "")
                    break
            if last_card_text != status_card:
                self._commit(
                    {"role": "user", "content": status_card, STATUS_CARD_KEY: True},
                    "injection",
                )

        eff_cfg = self.host.effective_llm_config(root)
        if eff_cfg is None:
            return local_directive_message(scope, last_llm_config_error() or "缺少 config/agent.json 或环境变量密钥")
        # P1-5：仅在确定进入正常回合（非 degraded）后才同步外部改稿与模型交接边界，避免降级时落盘孤立注入
        self._sync_active_script(messages, tracker)
        current_model = eff_cfg.model_for(llm_module.purpose_for_scope(scope))
        self._turn_model = current_model or None
        self._sync_model_handoff(messages, tracker, current_model)
        if annotations:
            from pipeline.agent import vision

            user_msg: dict[str, Any] = {
                "role": "user",
                "content": vision.format_annotations_text(annotations, line),
                vision.ANNOTATIONS_KEY: vision.make_annotations_meta(annotations, line),
            }
            self._commit(user_msg, "user")
        else:
            self._commit({"role": "user", "content": line}, "user")
        return None

    def _sync_model_handoff(
        self, messages: list[dict[str, Any]], tracker: Any, current_model: str | None
    ) -> None:
        """D106：会话中途切换模型且历史已有助手回复时，注入交接边界阻止新模型把旧模型未核实说法当自己核实过的事实沿用。"""
        if not current_model:
            return
        prev_model = getattr(tracker, "active_model", None)
        if not prev_model and isinstance(self.host.resume_state, dict):
            prev_model = self.host.resume_state.get("last_model")
        from pipeline.agent.compact import MARK_SUMMARY, MODEL_HANDOFF_KEY, is_marked

        has_prior_assistant = any(
            isinstance(m, dict)
            and (m.get("role") == "assistant" or is_marked(m, MARK_SUMMARY))
            for m in messages
        )
        if prev_model and prev_model != current_model and has_prior_assistant:

            handoff_text = (
                f"[模型切换交接] 此前的助手回复由 {prev_model} 生成，现在起切换为 {current_model}。"
                "前任模型未落盘至磁盘产物（facts.jsonl、02-script.md、番剧笔记、fetch-log）的事实、引语或数据说法"
                "不得直接当作已核实事实沿用；涉及核查或引用前须重新调用工具或核对磁盘产物。"
            )
            self._commit(
                {"role": "user", "content": handoff_text, MODEL_HANDOFF_KEY: True},
                "injection",
            )
            self.channel.show(
                "notice",
                {
                    "level": "info",
                    "code": "model_handoff",
                    "text": f"模型已由 {prev_model} 切换为 {current_model}（已注入交接边界；严谨事实核查建议另开新会话）。",
                },
            )
        tracker.active_model = current_model

    def _tool_context(self, scope: str, root: Path | None):
        from pipeline.agent.tools import ToolContext

        # 期目录一律取自**包装收到的参数**，从不取自 SessionHost（五轮自查 / MUT-60）
        # D81：会话类型与所属企划取自宿主绑定（树规则得出），不取模型参数
        return ToolContext(
            scope=scope, episode_dir=self._ep_dir, root=root,
            session_kind=self.host.session_kind, project_dir=self.host.project_dir,
            session_id=self.host.sid,
        )

    # ---- 控制面 ----

    def _control(
        self,
        *,
        turn_id: str,
        status: Any,
        root: Path | None,
        approve_cb: Callable[[str, dict], Any] | None,
    ) -> LoopControl:
        return LoopControl(
            interrupt=self.interrupt,
            commit=self._commit,
            review=lambda name, args: self._review(name, args, turn_id, status, root, approve_cb),
            post_execute=self._post_execute,
            on_trace=self._on_trace,
            on_exec_started=lambda call_id, name: self._record({
                "k": "tool_exec_started", "tool_call_id": call_id, "name": name, "turn_id": turn_id,
            }),
            critical_tools=types.CRITICAL_TOOLS,
            # D62：子会话（persist=False）不自动压缩（spec §4.8，审查 #15）
            compact=self._context_ops.auto_compact if self.persist else None,
            # D79：排队消息只属于主会话（子会话没有人在对面打字）
            drain_steer=self.host.steer_source if self.persist else None,
            on_steer=self._on_steer,
            on_llm_retry=self._on_llm_retry,
            on_context_guard=self._on_context_guard,
            on_text_delta=self._on_text_delta,
            on_thinking_delta=self._on_thinking_delta,
            stale_paths=self._stale_script_paths,
            on_tool_committed=self._on_tool_committed,
            google_thoughts_disabled_models=self._google_thoughts_disabled_models,
            on_thoughts_degraded=self._on_thoughts_degraded,
            on_activity=self._on_activity,
        )

    def _on_activity(self, payload: dict[str, Any]) -> None:
        """统一运行态转发：同步当前 step、重试时丢弃未定型流式缓冲，并对重试错误做脱敏截断。"""
        step = payload.get("step")
        if isinstance(step, int) and not isinstance(step, bool) and step >= 0:
            self._current_step = step
        phase = str(payload.get("phase") or "")
        out = {"turn_id": self._turn_id, **payload}
        if phase in ("retrying", "wrapup"):
            self._discard_thinking_delta()
            self._discard_text_delta()
        if phase == "retrying":
            from pipeline.agent.tools import turn_error_text

            out["reason"] = turn_error_text(str(payload.get("reason") or ""), self._root)
        if self.channel is not None:
            self.channel.show("activity", out)

    def _on_thinking_delta(self, text: str) -> None:
        if not text:
            return
        now = time.monotonic()
        self._think_buf.append(text)
        self._think_buf_chars += len(text)
        if self._think_last_flush == 0.0 or self._think_buf_chars >= 48 or "\n" in text or (now - self._think_last_flush) >= 0.05:
            self._flush_thinking_delta(now)

    def _flush_thinking_delta(self, now: float | None = None) -> None:
        if not self._think_buf:
            return
        chunk = "".join(self._think_buf)
        self._think_buf.clear()
        self._think_buf_chars = 0
        self._think_last_flush = time.monotonic() if now is None else now
        if self.channel is not None:
            self.channel.show(
                "thinking_delta",
                {"turn_id": self._turn_id, "step": getattr(self, "_current_step", 0), "text": chunk},
            )

    def _discard_thinking_delta(self) -> None:
        self._think_buf.clear()
        self._think_buf_chars = 0
        self._think_last_flush = 0.0

    def _on_text_delta(self, text: str) -> None:
        if not text:
            return
        now = time.monotonic()
        if self._think_buf:
            self._flush_thinking_delta(now)
        self._stream_buf.append(text)
        self._stream_buf_chars += len(text)
        if self._stream_last_flush == 0.0 or self._stream_buf_chars >= 48 or "\n" in text or (now - self._stream_last_flush) >= 0.05:
            self._flush_text_delta(now)

    def _flush_text_delta(self, now: float | None = None) -> None:
        if not self._stream_buf:
            return
        chunk = "".join(self._stream_buf)
        self._stream_buf.clear()
        self._stream_buf_chars = 0
        self._stream_last_flush = time.monotonic() if now is None else now
        if self.channel is not None:
            self.channel.show(
                "assistant_delta",
                {"turn_id": self._turn_id, "step": getattr(self, "_current_step", 0), "text": chunk},
            )

    def _discard_text_delta(self) -> None:
        self._stream_buf.clear()
        self._stream_buf_chars = 0
        self._stream_last_flush = 0.0

    def _on_context_guard(self, text: str) -> None:
        """回合内防爆仓老化或超限重试生效时的前端提示。"""
        self._discard_thinking_delta()
        self._discard_text_delta()
        if self.channel is not None:
            self.channel.show("notice", {"level": "warn", "code": "context_guard", "text": text})

    def _on_thoughts_degraded(self, text: str) -> None:
        """Google 思维流运行期熔断降级重试时的一次性前端提示。"""
        self._discard_thinking_delta()
        self._discard_text_delta()
        if self.channel is not None:
            self.channel.show("notice", {"level": "warn", "code": "thoughts_degraded", "text": text})

    def _on_llm_retry(self, attempt: int, limit: int, delay: float, error: str) -> None:
        """D93：模型请求遇可重试错误、即将自动重发——上屏一行，人看得到「在重试」而不是干等。"""
        from pipeline.agent.tools import turn_error_text  # 延迟 import：与 turn_end 同口径（脱敏、截断）

        self._discard_thinking_delta()
        self._discard_text_delta()
        if self.channel is not None:
            self.channel.show("notice", {
                "level": "warn", "code": "llm_retry",
                "text": f"模型请求失败（{turn_error_text(error, self._root)}），{delay:g} 秒后自动重试"
                        f"（{attempt}/{limit}），点停止可放弃",
            })

    def _on_steer(self, ids: list[str], answered: str | None) -> None:
        """D79：排队消息已送达。被续上的答复先上屏，再报送达（协议下发 steer_delivered）。"""
        if answered:
            self.channel.show(
                "interim_answer",
                {"turn_id": self._turn_id, "step": getattr(self, "_current_step", 0), "text": answered},
            )
        if self.host.on_steer_delivered is not None:
            self.host.on_steer_delivered(ids)

    def _on_trace(self, payload: dict[str, Any]) -> None:
        """工具帧（§3.1 的 `tool`）：判定在这里做一次，terminal 忽略，协议通道转成帧。

        帧的键**恰为** §3.1 的 8 个（S9-R1）：原始 `args` 与工具结果 `content` 只是判定材料，
        不出进程（host 不解析工具内容；整份稿件也不该塞进帧里）。未在该阶段定义的键取中性值：
        start 的 ok/observation 为 null；end 的 summary 复用同一调用 start 时算出的值。
        M9 真实联调实测：此前只「添加」判定结果，start 缺 ok/observation、end 缺 summary，
        host 按 §3.2 整帧判 malformed 丢弃——界面上一条工具行都没有。
        唯一的条件键（D76）：`name == "bash"` 的两个阶段都多一个 `command`（完整命令原文，工具行「复制命令」用；
        摘要截在 80 字）。它是模型发出的参数、不是工具结果，TS 侧 `convFrames.CONDITIONAL` 同步登记。
        D80（R2 ①）：同一条件下再多一个 `description`（模型给的用途，剥控制字符，可为空串），工具行拿它当主文本。
        """
        name = str(payload.get("name", ""))
        index = int(payload.get("index", 0))
        is_start = payload.get("phase") == "start"
        if self._turn_secrets is None:
            from pipeline.agent.tools import secret_values as _get_secret_values

            self._turn_secrets = _get_secret_values(self._root or self.host.root)
        secrets = self._turn_secrets
        if is_start:
            args_dict = payload.get("args") if isinstance(payload.get("args"), dict) else {}
            summary = presentation.tool_summary(name, args_dict, root=self.host.root, secret_values=secrets)
            self._tool_summaries[index] = summary
            self._tool_args[index] = dict(args_dict)
            if name == "bash":
                raw_cmd = args_dict.get("command")
                raw_desc = args_dict.get("description")
                self._tool_commands[index] = (
                    presentation.scrub_raw(raw_cmd, self.host.root, secrets) if isinstance(raw_cmd, str) else ""
                )
                self._tool_descriptions[index] = (
                    presentation.clean(presentation.scrub_raw(raw_desc, self.host.root, secrets)).strip()
                    if isinstance(raw_desc, str)
                    else ""
                )
            ok, observation = None, None
            raw_args_for_view: Any = args_dict
        else:
            summary = self._tool_summaries.get(index, "")
            ok, observation = presentation.tool_flags(payload.get("content"))
            if observation is not None:
                observation = presentation.scrub_raw(observation, self.host.root, secrets)
            popped_args = self._tool_args.pop(index, None)
            raw_args_for_view = popped_args if popped_args is not None else payload.get("args")
        frame = {
            "turn_id": self._turn_id,
            "phase": payload.get("phase"),
            "index": index,
            "name": name,
            "summary": summary,
            "ok": ok,
            "observation": observation,
            "duplicate": bool(payload.get("duplicate", False)),
        }
        # D176：实时 start 与 end 帧均透传脱敏后的结构化入参视图（条件键，TS 侧 CONDITIONAL 登记），
        # 保障非命令行工具展开区及孤立 end 帧均能核对模型真实入参。
        args_view = presentation.tool_args_view(name, raw_args_for_view, root=self.host.root, secret_values=secrets)
        if args_view is not None:
            frame["args"] = args_view
        if name == "bash":
            frame["command"] = self._tool_commands.get(index, "")
            frame["description"] = self._tool_descriptions.get(index, "")
        human_rejected = bool(payload.get("human_rejected"))
        if not is_start:
            # D173（3A）+ D176：core 侧受控提炼结果元信息与截断预览（先脱敏再截断；条件键，TS 侧 CONDITIONAL 登记）
            r_meta, r_preview = presentation.tool_result_preview(
                name,
                raw_args_for_view if isinstance(raw_args_for_view, dict) else None,
                payload.get("content"),
                human_rejected=human_rejected,
                root=self.host.root,
                secret_values=secrets,
            )
            if r_meta is not None:
                frame["result_meta"] = presentation.clean(presentation.scrub_raw(r_meta, self.host.root, secrets))
            if r_preview is not None:
                frame["result_preview"] = presentation.scrub_str(r_preview, self.host.root, secrets)
        if name == "run_pipeline" and not is_start:
            # D82 §4.7：成功的 tickets open 带交接文本（core 模板生成；条件键，TS 侧 CONDITIONAL 登记）
            from pipeline.agent.tools import ticket_handoff

            handoff = ticket_handoff(payload.get("content"), self.host.root)
            if handoff is not None:
                frame["handoff"] = handoff
        if not is_start and ok is False:
            # D118 + D176：条件键，TS 侧 CONDITIONAL 登记
            verdict = presentation.tool_verdict(
                name,
                self._tool_commands.get(index, ""),
                payload.get("content"),
                human_rejected=human_rejected,
            )
            if verdict is not None:
                frame["verdict"] = verdict
        self.channel.show("tool", frame)

    def _review(
        self,
        name: str,
        args: dict[str, Any],
        turn_id: str,
        status: Any,
        root: Path | None,
        approve_cb: Callable[[str, dict], Any] | None,
    ) -> Decision:
        from pipeline.agent.status_card import log_approval_decision

        if approve_cb is not None:
            raw = approve_cb(name, args)
            if isinstance(raw, bool):
                return Decision(ok=raw, provenance="auto")
            ok, reason = raw
            return Decision(
                ok=bool(ok), reason="" if ok else str(reason), provenance="auto" if ok else "human"
            )

        from pipeline.agent.tools import DRAFT_FILENAME

        verdict = gate.review_tool_call(
            name, args, ep_dir=self.host.ep_dir, scope=self._scope,
            status=status, root=root, origin="model", turn_id=turn_id,
            draft_writes_this_turn=self._draft_writes,
            session_kind=self.host.session_kind, project_dir=self.host.project_dir,
            session_id=self.host.sid,
        )
        is_draft_write = (
            name == "write_episode_file" and str(args.get("filename", "")) == DRAFT_FILENAME
        )
        if verdict.action == "reject":
            self.channel.show("stdout", {"text": f"[REJECT] {verdict.reason}"})
            return Decision(ok=False, reason=verdict.reason, provenance="precheck")
        if verdict.action == "allow":
            if is_draft_write:
                self._draft_writes += 1
            if verdict.echo:
                # 终端回显走 kind="echo"（协议下由 tool 帧的 summary 承担，不再重复一份）
                self.channel.show("echo", {"text": verdict.echo})
            return Decision(ok=True, provenance="card_free")

        request = verdict.request
        assert request is not None
        if (
            verdict.cloud_run_auto_eligible
            and verdict.cloud_scope is not None
            and (verdict.cloud_scope[1], verdict.cloud_scope[2]) in self.host.cloud_session_authorized
        ):
            # ADR-0030 修订：同一活跃 `(provider, slot)` 在本会话已批准开机，常规白名单 `cloud run` 自动放行并留审计记录
            _, eff_prov, norm_slot = verdict.cloud_scope
            log_approval_decision(
                self.host.ep_dir, name, str(request.fields.get("target", "")), "y",
                latency_s=None, channel="cloud_session",
            )
            self.channel.show("echo", {"text": f"[云端已授权] run_pipeline:cloud run:{eff_prov}:{norm_slot}"})
            return Decision(ok=True, provenance="session_allow", allow_key=f"cloud_session:{eff_prov}:{norm_slot}")
        if (
            verdict.cloud_run_auto_eligible
            and verdict.cloud_scopes
            and all((p, s) in self.host.cloud_session_authorized for _, p, s in verdict.cloud_scopes)
        ):
            # D178 P0-3：多槽位 `--slots` 仅当涉及的全部 `(provider, slot)` 均已获批开机时才自动放行
            scope_tag = ",".join(f"{p}:{s}" for _, p, s in verdict.cloud_scopes)
            log_approval_decision(
                self.host.ep_dir, name, str(request.fields.get("target", "")), "y",
                latency_s=None, channel="cloud_session",
            )
            self.channel.show("echo", {"text": f"[云端已授权] run_pipeline:cloud run:slots:{scope_tag}"})
            return Decision(ok=True, provenance="session_allow", allow_key=f"cloud_session:slots:{scope_tag}")
        if verdict.allow_key is not None and verdict.allow_key in self.host.session_allow:
            # ADR-0030 决策 5：本会话已「都批准」过同类：不出卡，审批日志照记一行（可追溯谁放的行）
            log_approval_decision(
                self.host.ep_dir, name, str(request.fields.get("target", "")), "y",
                latency_s=None, channel="session_allow",
            )
            self.channel.show("echo", {"text": f"[本会话已批准同类] {verdict.allow_key}"})
            return Decision(ok=True, provenance="session_allow", allow_key=verdict.allow_key)
        self._record({
            "k": "request_opened", "request_id": request.request_id,
            "kind": request.kind, "title": request.title, "turn_id": turn_id,
        })
        try:
            answer = self.channel.ask(request)
        except KeyboardInterrupt:
            self._close_request(request, reason="voided", decision=None, latency_s=None,
                                cause="interrupted")
            raise
        approved = answer.decision in ("approve", types.SESSION_ALLOW_DECISION)
        if answer.decision == types.SESSION_ALLOW_DECISION and verdict.allow_key is not None:
            self.host.session_allow.add(verdict.allow_key)
        bind = verdict.bind
        blank_ep_fb = False
        if approved and name == "create_episode" and answer.feedback is not None:
            cleaned_ep = answer.feedback.strip()
            if not cleaned_ep:
                approved, blank_ep_fb = False, True
            else:
                bind = {**(verdict.bind or {}), "episode_name": cleaned_ep}
        if approved and name == "create_episode" and self.host.ep_dir is None:
            ep_target = str((bind or {}).get("episode_name") or request.fields.get("target", ""))
            self._pending_create_approval = (ep_target, answer.latency_s, answer.channel)
        else:
            log_approval_decision(
                self.host.ep_dir, name, str(request.fields.get("target", "")),
                "y" if approved else "n", latency_s=answer.latency_s, channel=answer.channel,
            )
        self._close_request(request, reason="answered", decision=answer.decision,
                            latency_s=answer.latency_s, cause=None)
        if approved:
            if is_draft_write:
                self._draft_writes = 0  # 人看过超限卡并放行：再给一个免卡额度
            return Decision(ok=True, provenance="human", bind=bind)
        if blank_ep_fb:
            self.channel.show("stdout", {"text": "[REJECT] 审批卡确认的期名不能为空"})
            return Decision(ok=False, provenance="human", reason="审批卡确认的期名不能为空")
        self.channel.show("stdout", {"text": "[CANCEL] 已取消执行"})
        return Decision(
            ok=False, provenance="human",
            reason="人类拒绝执行该工具调用",
            feedback=answer.feedback,
        )

    def _close_request(
        self, request: types.HumanRequest, *, reason: str, decision: str | None,
        latency_s: float | None, cause: str | None,
    ) -> None:
        self._record({
            "k": "request_closed", "request_id": request.request_id, "reason": reason,
            "decision": decision, "channel": getattr(self.channel, "name", None),
            "latency_s": latency_s, "cause": cause,
        })

    # ---- 提议后核对钩子（S6-R1 / §2.4.4；D100 起核对、不下载） ----

    def _post_execute(self, name: str, args: dict[str, Any], outcome: dict[str, Any]) -> dict[str, Any]:
        if name == "create_episode":
            return self._graduate_after_create_episode(outcome)
        if name != "acquire_propose" or not outcome.get("ok"):
            return outcome
        try:
            review = self._check_batch(gate.proposed_urls(args))
        except types.FetchHookInterrupted as stop:
            # D35：中断即整轮停——提案结果照常交回（带核对状态），中断继续往上浮给工具循环
            stop.outcome = {**outcome, "result": {**(outcome.get("result") or {}),
                                                  "review": stop.outcome["review"]}}
            raise
        except SystemExit as exc:  # 纵深防御：钩子里的任何 SystemExit 都转成 notice
            self.channel.show("notice", {"level": "error", "code": "fetch_hook_error",
                                         "text": str(exc)})
            return outcome
        if review:
            outcome = {**outcome, "result": {**(outcome.get("result") or {}), "review": review}}
        return outcome

    def _graduate_after_create_episode(self, outcome: dict[str, Any]) -> dict[str, Any]:
        """ADR-0033：建期后在延迟区内原地转正宿主与会话上下文（失败路径亦消费审批审计），并通知通道切期。"""
        from pipeline.agent.idea_ops import graduate_session_after_create

        pending = getattr(self, "_pending_create_approval", None)
        self._pending_create_approval = None
        with self.interrupt.defer():
            merged, ep_dir = graduate_session_after_create(
                host=self.host, tracker=self._tracker, messages=self.messages, channel=self.channel,
                root=self._root, extra_prompt=self.extra_prompt, outcome=outcome,
                egress_trusted=getattr(self, "_egress_trusted", None), pending_approval=pending,
            )
            if ep_dir is not None:
                self._ep_dir, self._scope, self._scope_override = ep_dir, "creative", None
                self.scope_mode, self._graduated_this_turn = "creative", True
        return merged

    def _check_batch(self, urls: list[str]) -> dict[str, Any] | None:
        """D100：对**本次输入**里、在清单中且不在台账的候选跑一次 `acquire check`，把机器表挂进工具结果。

        不下载（人 10-15 定第五节 ①）：人看过机器表点名后，由模型另发 `acquire fetch <号>`。
        候选清单只追加，号不会漂；核对按 URL 记账。
        """
        data_root = Path(paths.DATA)
        base_data = Path(self.host.root or paths.ROOT) / "data"
        if not data_root.exists():
            self.channel.show("notice", {
                "level": "warn", "code": "fetch_disabled_data_unreachable",
                "text": f"素材目录不可达（{data_root}），本轮不核对；提案结果照常。",
            })
            return None
        if os.path.realpath(data_root) != os.path.realpath(base_data):
            self.channel.show("notice", {
                "level": "warn", "code": "fetch_disabled_root_mismatch",
                "text": "会话根目录与素材目录不同源，本轮不核对（避免记错账）。",
            })
            return None

        incoming = data_root / "library" / "incoming"
        candidates = script_sync.read_json_list(incoming / "candidates.json")
        fetched_urls = {str(entry.get("url")) for entry in script_sync.read_json_list(incoming / "fetched.json")
                        if entry.get("url")}
        # D34（M9 实测）：只核本次输入的 URL，不把整份清单的历史候选一起翻出来
        position: dict[str, int] = {}
        for index, candidate in enumerate(candidates, 1):
            position.setdefault(str(candidate.get("url") or ""), index)
        nos = [position[u] for u in urls if u in position and u not in fetched_urls]
        if not nos:
            return None
        try:
            result = self._check_executor(nos)
        except KeyboardInterrupt:
            # §2.2「job 中」：job 进程组已被杀（jobs.py），核对结果不完整
            raise types.FetchHookInterrupted({"review": {"nos": nos, "status": "interrupted",
                                                   "message": "人类中断，核对 job 已被终止"}}) from None
        review: dict[str, Any] = {"nos": nos, "ok": bool(result.get("ok")),
                                  "returncode": result.get("returncode")}
        table = script_sync.read_review_table(str(result.get("stdout_tail", "")), incoming)
        if table is None:
            review["message"] = str(result.get("message", ""))
            review["stdout_tail"] = str(result.get("stdout_tail", ""))[-2000:]
        else:
            review["path"], review["table"] = table
        return review

    def _check_executor(self, nos: list[int]) -> dict[str, Any]:
        if self.host.check_executor is not None:
            return self.host.check_executor(nos)
        from pipeline.agent.tools import run_pipeline

        return run_pipeline(
            f"acquire check {','.join(str(n) for n in nos)}", episode_dir=self.host.ep_dir, scope="asset",
            confirmed=True,
        )

    # ---- 恢复 ----

    def memory_ack(self, target: str = "global") -> tuple[bool, str]:
        """`/memory ack` 与协议 `command{memory_ack}` 共用（Spec 7 §6.6 / S7-R1）。

        D81：`target="project"` 对账本企划的企划记忆（企划目录取自宿主绑定）。
        """
        from pipeline.agent import memory

        store = None
        if target == "project":
            if self.host.session_kind not in ("volume", "project") or self.host.project_dir is None:
                return False, "当前会话不属于任何企划，没有企划记忆可对账"
            store = memory.project_store(self.host.project_dir, self.host.root)

        captured: list[str] = []
        state: dict[str, float] = {"latency": 0.0}

        def confirm(text: str) -> tuple[bool, float]:
            captured.append(text)
            request = types.HumanRequest(
                request_id=types.new_request_id(), kind="memory_ack", turn_id=self._turn_id,
                title="记忆对账", card_text=text,
                fields={"text": text}, options=("approve", "reject"), feedback_allowed=False,
            )
            started = time.time()
            answer = self.channel.ask(request)
            state["latency"] = answer.latency_s or (time.time() - started)
            return answer.decision == "approve", state["latency"]

        ok = memory.ack_external(
            root=self.host.root,
            store=store,
            confirm=confirm,
            # 终端如实报 isatty；协议通道是 S7-R1 明确承认的部分反转（只能由人点击触发）
            is_tty=lambda: bool(getattr(self.channel, "is_tty", lambda: True)()),
        )
        if ok:
            from pipeline.agent.status_card import log_approval_decision

            log_approval_decision(
                self.host.ep_dir, "memory_ack", store.body if store is not None else "memory.md", "y",
                latency_s=state["latency"], emit_event=False, channel=self.channel.name,
            )
        return ok, (captured[0] if captured else "")
