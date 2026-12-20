"""SessionHost 进程级会话宿主与会话恢复预检入口。"""

from __future__ import annotations
from pathlib import Path
from typing import Any, Callable
from pipeline.agent import llm as llm_module  # 晚绑定：测试打桩 pipeline.agent.llm.run_tool_loop 要生效
from pipeline.agent import model_switch
from pipeline.agent.session_log import (
    EpisodeLease,
    SessionLocked,
    SessionLogBroken,
    list_sessions,
    last_context_reading,
    last_model,
    last_script_sync_meta,
    load_session,
    plan_repairs,
    rebuild_messages,
    resume_target,
)
from . import types, script_sync, runtime


class SessionHost:
    """进程内每期一个：持有租约、中断控制、主会话对象与其 messages 列表对象（§2.6）。

    `log_dir`（Spec 18 §3.1）：会话记录所在目录，缺省即期目录；idea 会话传 `data/_idea`，
    `ep_dir` 保持 `None`——日志的家不是期目录，需期工具照报「先建期」。
    """

    def __init__(
        self,
        ep_dir: Path | str | None,
        *,
        root: Path | None = None,
        channel: types.HumanChannel,
        ephemeral: bool = False,
        log_dir: Path | str | None = None,
    ) -> None:
        self.ep_dir = Path(ep_dir).resolve() if ep_dir is not None else None
        self.log_dir = Path(log_dir).resolve() if log_dir is not None else self.ep_dir
        # D81 §4.2：会话类型由树规则在**字面路径**上得出（软链卷的企划归属按字面，红队 R-5）；
        # 企划目录本身作期目录绑定时是企划会话。project_dir 保持字面路径（注入、读域、记忆都从它取）
        from pipeline import project as project_mod

        self.session_kind = "idea"
        self.project_dir: Path | None = None
        if ep_dir is not None:
            literal = project_mod.literal_episode_path(ep_dir, root)
            kind = project_mod.classify_dir(literal, root) if literal is not None else None
            if kind == "project":
                self.session_kind, self.project_dir = "project", literal
            elif kind == "volume":
                self.session_kind, self.project_dir = "volume", project_mod.project_of(literal, root)
            else:
                self.session_kind = "episode"
        self.root = root
        self.channel = channel
        self.ephemeral = ephemeral
        self.interrupt = types.TurnInterrupt()
        self.lease: EpisodeLease | None = None
        self.lease_error: str | None = None
        self.main_messages: list[dict[str, Any]] | None = None
        # D91：本会话的模型 / 推理强度设置（按 sid 落盘，见 sid 的 setter）。先于 sid 赋值初始化
        self.model_override = model_switch.Override()
        self.model_override_warning: str | None = None
        self._sid: str | None = None
        self.sid = None
        # 抓取执行器注入点（§2.4.4 第 4 条）：生产默认走 run_pipeline，测试注入替身
        # D100：提议后核对钩子的执行器注入点（测试用）；None = 经 run_pipeline 跑 `acquire check`
        self.check_executor: Callable[[list[int]], dict[str, Any]] | None = None
        self._main: runtime.AgentSession | None = None
        self._scope_override: str | None = None
        self.resume_state: dict[str, Any] | None = None
        # ADR-0030 决策 5：「本会话都批准」过的同类键。只在进程内存，换会话 / 重启即失效
        self.session_allow: set[str] = set()
        # ADR-0030 修订：本会话已批准开机的活跃云端 `(provider, slot)`；`cloud down` 成功后自动撤销
        self.cloud_session_authorized: set[tuple[str, str]] = set()
        # D79 排队消息（照 Pi 的 steering）：协议进程注入取队列函数，返回 [{id, text}]；
        # 终端没有排队，保持 None。送达通知同理（协议下发 steer_delivered 帧）
        self.steer_source: Callable[[], list[dict[str, str]]] | None = None
        self.on_steer_delivered: Callable[[list[str]], None] | None = None

    # ---- D91：会话级模型设置 ----

    @property
    def sid(self) -> str | None:
        return self._sid

    @sid.setter
    def sid(self, value: str | None) -> None:
        """sid 一确定就对齐本会话的模型设置：盘上有 → 读回（重开旧会话）；盘上没有而内存里有
        （新会话发第一条消息之前就 /model 过）→ 写下去。sid 只在会话开头赋一次。"""
        self._sid = value
        if value is None or self._persist_dir() is None:
            return
        stored, warning = model_switch.load(self._persist_dir(), value)
        self.model_override_warning = warning
        if not stored.empty:
            self.model_override = stored
        elif not self.model_override.empty and warning is None:
            self._save_override()

    def _persist_dir(self) -> Path | None:
        return None if self.ephemeral else self.log_dir

    def _save_override(self) -> None:
        d = self._persist_dir()
        if d is None or self._sid is None:
            return
        try:
            model_switch.save(d, self._sid, self.model_override)
        except (OSError, model_switch.ModelSwitchError) as exc:
            self.model_override_warning = f"本会话模型设置没能落盘（{exc}），重开会话后会回到默认"

    def set_model_override(self, override: "model_switch.Override") -> None:
        """改本会话设置：内存立即生效（下一轮起），有 sid 就落盘；没有 sid 等 sid 确定时再写。"""
        self.model_override = override
        self._save_override()

    def effective_llm_config(self, root: Path | None = None) -> Any:
        """默认配置叠本会话设置——回合、压缩、起标题、读数分母都取这一份（D91）。"""
        eff_root = root or self.root
        return model_switch.effective_config(
            llm_module.load_llm_config(eff_root), self.model_override, root=eff_root  # 晚绑定：测试可打桩
        )

    # ---- 登记 ----

    def matches(self, ep_dir: Path | str | None) -> bool:
        """期目录一致性（resolve 后比较）：不一致即按「没有登记」处理（§2.6）。"""
        if ep_dir is None or self.ep_dir is None:
            return ep_dir is None and self.ep_dir is None
        try:
            return Path(ep_dir).resolve() == self.ep_dir
        except OSError:
            return False

    def bind_main(self, messages: list[dict[str, Any]]) -> None:
        self.main_messages = messages

    def ensure_lease(self) -> EpisodeLease | None:
        """懒取租约（§2.5）：首个 agent 回合取，进程生命期持有。失败只记原因，不抛。

        只服务期会话。idea 会话的租约在启动时由 `acquire_idea_lease` 当场取、取不到就退出
        （Spec 18 §3.1：不许走这里的静默路径退回非持久）。
        """
        if self.ephemeral or self.log_dir is None:
            return None
        if self.lease is not None or self.lease_error is not None:
            return self.lease
        try:
            self.lease = EpisodeLease.acquire(self.log_dir)
        except (SessionLocked, SessionLogBroken) as exc:
            self.lease_error = str(exc)
        return self.lease

    def session(self, *, persist: bool, scope_mode: str, extra_prompt: str = "") -> runtime.AgentSession:
        if persist and self._main is not None:
            self._main.extra_prompt = extra_prompt
            return self._main
        session = runtime.AgentSession(
            self, scope_mode=scope_mode, persist=persist, extra_prompt=extra_prompt
        )
        if persist:
            self._main = session
        return session

    @property
    def scope_override(self) -> str | None:
        return self._scope_override

    def set_scope_override(self, value: str | None) -> None:
        self._scope_override = value
        if self._main is not None:
            self._main.set_scope_override(value)

    def graduate_to_episode(self, ep_dir: Path | str, *, root: Path | None = None) -> dict[str, Any]:
        """ADR-0033：选题会话建期后原地将宿主绑定、租约与 presence 切入新期。"""
        from pipeline.agent.idea_ops import graduate_host_to_episode

        return graduate_host_to_episode(self, Path(ep_dir), root=root)

    # ---- 分派 ----

    def dispatch(
        self,
        line: str,
        messages: list[dict[str, Any]],
        ep_dir: Path | str | None,
        scope: str,
        status: Any = None,
        extra_prompt: str = "",
        root: Path | None = None,
        approve_cb: Callable[[str, dict], Any] | None = None,
        tracker: Any = None,
    ) -> dict[str, Any]:
        """一轮对话（`cli._dispatch_agent_turn` 的全部语义）。"""
        persist = messages is self.main_messages
        self.ensure_lease()
        session = self.session(
            persist=persist, scope_mode=scope, extra_prompt=extra_prompt
        )
        return session.run_turn(
            line,
            messages=messages,
            scope=scope,
            status=status,
            tracker=tracker,
            root=root if root is not None else self.root,
            approve_cb=approve_cb,
            ep_dir=ep_dir,
        )

def resume_idea(host: "SessionHost") -> dict[str, Any] | None:
    """idea 会话启动即恒恢复（Spec 18 §3.1）：取 `_idea` 里最近的可恢复段。

    无需 `--continue` 与 sid——逻辑上只有一个选题会话。没有可恢复段返回 `None`（全新会话）；
    段损坏等返回非 `resumed` 的状态，调用方照期会话的口径开新会话。`host.sid` 由调用方按
    各自入口的既有口径处理（协议置 sid、终端留空写 `segment_start`），与期会话 `--continue` 一致。
    D157：同 sid 的活进程用 `claim_sid` 挡；这里不再靠整期租约挡第二个选题会话进程。
    """
    if host.lease is None:
        return None
    target, _candidates = resume_target(list_sessions(host.lease.read()))
    if target is None:
        return None
    # D157：同一选题段至多一个活进程（多选题会话在框架上允许，但不许同段双写）
    from pipeline.agent.session_log import claim_sid

    claim_sid(host.lease.ep_dir, target.sid)
    state = prepare_resume(host, target.sid)
    if state["status"] != "resumed":
        host.resume_state = None
    return state

def prepare_resume(host: "SessionHost", sid: str) -> dict[str, Any]:
    """`--continue` 启动时（**持锁之后**）读日志、跑修复、重建历史（§2.8）。

    返回 `{status, sid, messages, docs, step_key, resident_sha256, last_seq, last_reading}`；状态非
    `resumed` 时历史为空，调用方按 `corrupt` / `schema_unknown` 开新会话。
    已提交的整行一字不改：截断只发生在末尾残行，修复全是追加。
    """
    lease = host.lease
    if lease is None:
        return {"status": "no_session", "sid": sid, "messages": [], "docs": {},
                "step_key": None, "resident_sha256": None, "last_seq": 0}
    loaded = load_session(lease.read(), sid)
    if loaded.status != "ok":
        return {"status": loaded.status, "sid": sid, "messages": [], "docs": {},
                "step_key": None, "resident_sha256": None, "last_seq": loaded.last_seq}
    if loaded.torn_tail_bytes:
        lease.truncate_torn_tail()
        loaded = load_session(lease.read(), sid)
    # 修复行也必须是**本会话**的记录：先登记 sid 与续号。否则 append 写成 sid=null、seq 从 1
    # 重来，`load_session` 一按 sid 过滤，这批修复等于没写（TP-8 实测：恢复后仍发配对不全的历史）。
    lease.begin(sid, resumed_from_seq=int(loaded.last_seq))
    repairs = plan_repairs(loaded)
    if repairs:
        for record in repairs:
            lease.append(record)
        loaded = load_session(lease.read(), sid)

    docs: dict[str, str] = {}
    step_key: str | None = None
    resident_sha: str | None = None
    for record in loaded.records:
        if record.get("k") in ("session_start", "segment_start") and record.get("resident_sha256"):
            resident_sha = str(record["resident_sha256"])
        elif record.get("k") == "turn_start" and record.get("step_key"):
            step_key = str(record["step_key"])
        elif record.get("k") == "compaction":
            # 压掉的规程不再算「已注入」（审查 #1）：只留事件记下的、正文仍在保留尾部里的那些
            kept = set(record.get("docs_kept") or [])
            docs = {path: sha for path, sha in docs.items() if path in kept}
            step_key = None
        elif record.get("k") == "msg":
            for item in record.get("docs") or []:
                if item.get("path"):
                    docs[str(item["path"])] = str(item.get("sha256", ""))
    # D67：存量日志（D52 之前写入）里受限字面量未脱敏，恢复即撞出网断言回滚（董香二期实证：
    # tool 正文与两条 user 规程注入都有，只 scrub tool 是假修复）。恢复时全 role 过一道投影，
    # **不动盘**（append-only 不破）；对干净文本幂等。scrub 就在构造 state["messages"] 这一步
    # 发生、下游不再复制——_auto_compact 认 `convo is main_messages` 的对象同一性。
    from pipeline.agent.tools import scrub_restricted

    messages = [
        ({**m, "content": scrubbed} if scrubbed != m["content"] else m)
        if isinstance(m, dict) and isinstance(m.get("content"), str)
        and (scrubbed := scrub_restricted(m["content"])) != m["content"]
        else m
        for m in rebuild_messages(loaded)
    ]
    sync_meta = last_script_sync_meta(loaded)
    sync_snapshot = script_sync.load_script_sync_snapshot(host.ep_dir, sid, sync_meta)
    trailing_msgs = script_sync.messages_after_last_sync_meta(loaded)
    if trailing_msgs:
        replayed = script_sync.replay_script_sync_messages(
            trailing_msgs, host.ep_dir, initial_state=sync_snapshot
        )
        if replayed is not None and replayed != sync_snapshot:
            sync_snapshot = replayed
            sync_meta = script_sync.script_sync_meta(replayed)
    state = {
        "status": "resumed",
        "sid": sid,
        "records": loaded.records,
        "messages": messages,
        "docs": docs,
        "step_key": step_key,
        "resident_sha256": resident_sha,
        "last_seq": loaded.last_seq,
        "last_reading": last_context_reading(loaded),  # D64：(prompt_tokens, prompt_chars)，随 ready 帧下发
        "last_model": last_model(loaded),  # D106：末条有效 turn_end 的模型名，续聊换模型时触发交接边界
        "script_sync_meta": sync_meta,
        "script_sync": sync_snapshot,
    }
    host.resume_state = state
    return state
