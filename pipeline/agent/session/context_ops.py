"""AgentSession 的上下文注入、活动稿件同步与自动/手动压缩协作者（组合 + 显式端口协议，零 Mixin 私有耦合）。"""

from __future__ import annotations

import copy
import hashlib
import secrets
import time
from pathlib import Path
from typing import Any, Protocol

from pipeline.agent import llm as llm_module  # 晚绑定：测试打桩 pipeline.agent.llm.run_tool_loop 要生效
from . import gate, script_sync, types


def build_session_status_card(host: Any, scope: str, status: Any) -> str:
    """按宿主会话类型生成当期或企划状态卡正文。"""
    from pipeline.agent.status_card import build_project_card, build_status_card

    if host.session_kind == "project" and host.project_dir is not None:
        return build_project_card(host.project_dir)
    return build_status_card(
        host.ep_dir,
        status,
        scope=scope,
        project_dir=host.project_dir if host.session_kind == "volume" else None,
    )


def _select_summary_purpose(
    cfg: Any,
    ccfg: Any,
    scope_purpose: str,
    scope_model: str,
    scope_win: Any,
    request_tokens: int,
) -> str:
    """摘要器默认走 `light` 档；若 `light` 窗口小于主会话模型且请求超出其安全输入预算，回落至主会话 `scope_purpose`。"""
    from pipeline.agent import compact as cp

    light_model = cfg.model_for("light")
    if light_model == scope_model:
        return "light"
    light_win = ccfg.window_for(light_model)
    if (
        light_win is not None
        and light_win.reliable is not None
        and scope_win is not None
        and scope_win.reliable is not None
        and light_win.reliable < scope_win.reliable
        and request_tokens > int(light_win.reliable * cp.DEFAULT_WORKING_SOFT_RATIO)
    ):
        return scope_purpose
    return "light"


class SessionContextPort(Protocol):
    """`SessionContextOps` 访问 `AgentSession` 的唯一显式端口（禁止跨类触碰私有字段）。"""

    host: Any
    channel: types.HumanChannel
    interrupt: types.TurnInterrupt
    persist: bool
    auto_compact_disabled: bool

    @property
    def log_broken(self) -> bool: ...

    @property
    def turn_id(self) -> str: ...

    @property
    def current_step(self) -> int: ...

    @property
    def current_scope(self) -> str: ...

    @property
    def active_root(self) -> Path | None: ...

    @property
    def active_ep_dir(self) -> Path | None: ...

    @property
    def active_tracker(self) -> Any: ...

    @property
    def egress_trusted(self) -> list[str]: ...

    def build_status_card(self, scope: str, status: Any) -> str: ...

    def commit_message(
        self, message: dict[str, Any], origin: str, docs: list[dict[str, str]] | None = None
    ) -> None: ...

    def record_event(self, record: dict[str, Any], origin: str | None = None) -> None: ...

    def ensure_session_opened(self, scope: str, tracker: Any, root: Path | None) -> None: ...

    def consume_injected_docs(self) -> dict[str, str]: ...

    def record_compaction_mark(
        self,
        messages_len: int,
        tracker_snapshot: Any,
        tokens_before: int | None,
        tokens_after: int,
    ) -> None: ...


class SessionContextOps:
    """会话上下文注入、活动稿件同步与历史压缩协作者（由 `AgentSession` 组合持有）。"""

    def __init__(self, port: SessionContextPort) -> None:
        self._port = port
        self._compact_warned: set[str] = set()  # 「自动压缩不可用」只提示一次
        self._egress_skip_turn = ""  # 本回合已提示过「预检不过、这次不压」

    def inject_memory(
        self, messages: list[dict[str, Any]], tracker: Any, scope: str, *, root: Path | None
    ) -> None:
        from pipeline.agent.assembly import resolve_memory_injection
        from pipeline.agent.memory import MEMORY_REL_PATH

        if MEMORY_REL_PATH in tracker.injected_paths:
            return
        resolved = resolve_memory_injection(scope, root=root)
        if resolved is None:
            return
        doc, is_warning = resolved
        if not is_warning:
            # 告警正文不记 sha：记了会让恢复后把真正的记忆当成「已注入」而不再注入（N56）
            self._port.commit_message(
                {"role": "user", "content": doc.content}, "memory", docs=script_sync.doc_shas([doc])
            )
            tracker.injected_paths.add(doc.rel_path)
        elif not tracker.memory_warn_injected:
            self._port.commit_message({"role": "user", "content": doc.content}, "memory")
            tracker.memory_warn_injected = True
            if not tracker.memory_warn_printed:
                self._port.channel.show("stderr", {"text": f"[WARN] {doc.content}"})
                tracker.memory_warn_printed = True

    def inject_project(self, tracker: Any, *, root: Path | None) -> None:
        """D81 §4.6：卷 / 企划会话注入「企划文件」与「企划记忆」各一条，每轮比 sha、变了再注「（已更新）」。"""
        host = self._port.host
        if host.session_kind not in ("volume", "project") or host.project_dir is None:
            return
        for path, text, warning in script_sync.project_injections(host.project_dir, root):
            sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if tracker.project_injected.get(path) == sha:
                continue
            updated = path in tracker.project_injected
            content = text.replace("]", "]（已更新）", 1) if updated else text
            self._port.commit_message(
                {"role": "user", "content": content},
                "injection",
                docs=[{"path": path, "sha256": sha}],
            )
            tracker.project_injected[path] = sha
            tracker.project_texts[path] = content
            if warning == "unconfirmed" and not tracker.project_memory_notice_sent:
                tracker.project_memory_notice_sent = True
                self._port.channel.show(
                    "notice",
                    {
                        "level": "warn",
                        "code": "project_memory_unconfirmed",
                        "text": "企划记忆 00-memory.md 有 ava 之外的改动，本会话未注入；请人运行 /memory --project ack 看 diff 后对账。",
                    },
                )

    def reinject_changed(
        self,
        messages: list[dict[str, Any]],
        tracker: Any,
        scope: str,
        status: Any,
        *,
        root: Path | None,
    ) -> None:
        """恢复后的第一轮：已注入文档的当前 sha 变了就追加新正文（§2.7 第 3 条）。"""
        injected_docs = self._port.consume_injected_docs()
        if not injected_docs:
            return

        from pipeline.agent.assembly import (
            load_injected_doc,
            resolve_memory_injection,
            resolve_step_docs,
            step_key_of,
            trusted_texts_of_docs,
        )

        # (文档, 能否进出网可信集)：只有 resolve_step_docs 的候选可以；记忆永不可信（Spec 16 §5.2.3）
        candidates: list[tuple[Any, bool]] = []
        step_key = step_key_of(status.current_step if status else None)
        for path in resolve_step_docs(scope, step_key, root=root, ep_dir=self._port.host.ep_dir):
            doc = load_injected_doc(path.as_posix(), root=root)
            if doc is not None:
                candidates.append((doc, True))
        memory_doc = resolve_memory_injection(scope, root=root)
        if memory_doc is not None and not memory_doc[1]:  # 记忆此刻只剩告警：不当作「已修订」重注入
            candidates.append((memory_doc[0], False))
        for doc, trustable in candidates:
            recorded = injected_docs.get(doc.rel_path)
            if not recorded:
                continue
            current = hashlib.sha256(doc.content.encode("utf-8")).hexdigest()
            if current == recorded:
                continue
            self._port.commit_message(
                {
                    "role": "user",
                    "content": f"[系统提示更新] 规程已修订：{doc.rel_path}\n\n{doc.content}",
                },
                "injection",
                docs=[{"path": doc.rel_path, "sha256": current}],
            )
            tracker.injected_paths.add(doc.rel_path)
            if trustable:
                tracker.trust(trusted_texts_of_docs([doc], root))  # 可信集 (a) 修订重注入

    def stale_script_paths(self) -> frozenset[str]:
        """D172：当前因大幅外部修改或累计漂移超限而需标脏的规范稿件路径集合。"""
        tracker = self._port.active_tracker
        if tracker is None:
            return frozenset()
        state = getattr(tracker, "script_sync", None) or {}
        if state.get("stale") and isinstance(state.get("path"), str) and state["path"]:
            return frozenset({state["path"]})
        return frozenset()

    def has_full_script_read(self, messages: list[dict[str, Any]], target_str: str) -> bool:
        """检查消息序列中是否仍留存对 `target_str` 的成功全量 `read_artifact` 读本。"""
        from pipeline.agent import aging

        meta_by_idx = aging.tool_calls_meta_by_tool_index(messages)
        for i in range(len(messages) - 1, -1, -1):
            msg = messages[i]
            if not (isinstance(msg, dict) and msg.get("role") == "tool" and isinstance(msg.get("content"), str)):
                continue
            tool_name, call_args = meta_by_idx.get(i, ("", {}))
            if tool_name == "read_artifact" and aging.read_artifact_full_path(msg["content"], call_args) == target_str:
                return True
        return False

    def _resume_sync_pair(self) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """D172（R2-P0-1）：统一从 host.resume_state 取恢复态稿件同步快照与元数据。"""
        resume = self._port.host.resume_state
        if not isinstance(resume, dict):
            return None, None
        raw_sync = resume.get("script_sync")
        raw_meta = resume.get("script_sync_meta")
        sync = copy.deepcopy(raw_sync) if isinstance(raw_sync, dict) and raw_sync.get("path") else None
        meta = dict(raw_meta) if isinstance(raw_meta, dict) and raw_meta.get("path") else None
        return sync, meta

    def _compact_script_sync_source(
        self, messages: list[dict[str, Any]], tracker: Any, ep_dir: Path | None
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """D172（R2-P1-1）：压缩时统一取回活跃稿件同步状态（含 --continue 后未发新消息直接 /compact）。"""
        existing = getattr(tracker, "script_sync", None)
        if isinstance(existing, dict) and existing.get("path"):
            return copy.deepcopy(existing), None
        rs_sync, rs_meta = self._resume_sync_pair()
        if rs_sync is not None:
            return rs_sync, None
        seeded = script_sync.replay_script_sync_messages(messages, ep_dir)
        if rs_meta is not None:
            if (
                seeded is not None
                and seeded.get("path") == rs_meta["path"]
                and seeded.get("last_sync_sha") == rs_meta["last_sync_sha"]
            ):
                seeded["stale"] = bool(rs_meta.get("stale"))
                return seeded, None
            return {}, dict(rs_meta)
        if seeded is not None:
            return seeded, None
        return {}, None

    def sync_active_script(self, messages: list[dict[str, Any]], tracker: Any) -> None:
        """D172：检测当期活跃主稿件是否被人类在编辑器中修改，并在本轮 user 前同步增量原文或标脏重读。"""
        from pipeline.agent.artifact_slice import (
            SCRIPT_SYNC_MAX_DRIFT_SEGMENTS,
            count_script_drift,
            diff_script_for_sync,
        )
        from pipeline.agent.compact import FILE_SYNC_KEY
        from pipeline.agent.tools import (
            MAX_SLICE_SOURCE_BYTES,
            active_script_path,
            read_bounded_bytes,
            scrub_restricted,
        )

        ep_dir = self._port.active_ep_dir
        target = active_script_path(ep_dir)
        if target is None:
            return
        try:
            blob = read_bounded_bytes(target, MAX_SLICE_SOURCE_BYTES)
        except OSError:
            return
        if blob is None:
            return
        disk_text = blob.decode("utf-8", errors="replace")
        disk_sha = hashlib.sha256(disk_text.encode("utf-8")).hexdigest()
        target_str = str(target)
        filename = target.name

        state: dict[str, Any] = getattr(tracker, "script_sync", None) or {}
        if not state:
            rs_sync, rmeta = self._resume_sync_pair()
            if rs_sync is not None:
                tracker.script_sync = rs_sync
                state = tracker.script_sync
            else:
                seeded = script_sync.replay_script_sync_messages(messages, ep_dir)
                if isinstance(rmeta, dict) and rmeta.get("path"):
                    if (
                        seeded is not None
                        and seeded.get("path") == rmeta["path"]
                        and seeded.get("last_sync_sha") == rmeta["last_sync_sha"]
                    ):
                        seeded["stale"] = bool(rmeta.get("stale"))
                        tracker.script_sync = seeded
                        state = tracker.script_sync
                    elif rmeta["path"] == target_str and rmeta["last_sync_sha"] == disk_sha:
                        tracker.script_sync = {
                            "path": target_str,
                            "filename": filename,
                            "last_sync_sha": disk_sha,
                            "last_sync_text": disk_text,
                            "full_read_sha": str(rmeta.get("full_read_sha") or ""),
                            "full_read_text": (
                                seeded["full_read_text"]
                                if seeded and seeded.get("full_read_sha") == rmeta.get("full_read_sha")
                                else ""
                            ),
                            "stale": bool(rmeta.get("stale")),
                        }
                        return
                    else:
                        stale_flag = bool(rmeta.get("full_read_sha")) and rmeta["path"] == target_str
                        notice = (
                            f"[工作文件更新] 会话恢复期间，{filename} 已有变动。"
                            f'此前对话中的旧版已过期，引用或核对稿件原文前请先调用 read_artifact(path="{filename}", segments="...") 读取最新内容。'
                        )
                        self._port.commit_message(
                            {"role": "user", "content": scrub_restricted(notice), FILE_SYNC_KEY: True},
                            "injection",
                        )
                        tracker.script_sync = {
                            "path": target_str,
                            "filename": filename,
                            "last_sync_sha": disk_sha,
                            "last_sync_text": disk_text,
                            "full_read_sha": str(rmeta.get("full_read_sha") or "") if rmeta["path"] == target_str else "",
                            "full_read_text": "",
                            "stale": stale_flag,
                        }
                        return
                elif seeded is not None:
                    tracker.script_sync = seeded
                    state = tracker.script_sync
                else:
                    return

        if state.get("path") != target_str:
            old_filename = str(state.get("filename") or Path(str(state.get("path") or "")).name)
            old_text = str(state.get("last_sync_text") or "")
            if disk_sha == state.get("last_sync_sha"):
                notice = (
                    f"[工作文件更新] 人类已由 {old_filename} 切换为 {filename}（内容暂一致），"
                    f"后续核对与修改请以 {filename} 为准。"
                )
                self._port.commit_message(
                    {"role": "user", "content": scrub_restricted(notice), FILE_SYNC_KEY: True},
                    "injection",
                )
            else:
                diff = diff_script_for_sync(old_text, disk_text, filename=filename)
                if diff is not None:
                    self._port.commit_message(
                        {"role": "user", "content": scrub_restricted(diff.message), FILE_SYNC_KEY: True},
                        "injection",
                    )
            tracker.script_sync = {
                "path": target_str,
                "filename": filename,
                "last_sync_sha": disk_sha,
                "last_sync_text": disk_text,
                "full_read_sha": "",
                "full_read_text": "",
                "stale": False,
            }
            return

        if disk_sha == state.get("last_sync_sha"):
            return

        full_read_text = str(state.get("full_read_text") or "")
        cum_changed: list[str] | None = None
        cum_stale = bool(state.get("stale"))
        if full_read_text:
            cum_changed, _ = count_script_drift(full_read_text, disk_text)
            if len(cum_changed) > SCRIPT_SYNC_MAX_DRIFT_SEGMENTS:
                cum_stale = True

        diff = diff_script_for_sync(
            str(state.get("last_sync_text") or ""),
            disk_text,
            filename=filename,
            cumulative_changed=cum_changed,
            stale_full_read=cum_stale,
        )
        if diff is not None:
            self._port.commit_message(
                {"role": "user", "content": scrub_restricted(diff.message), FILE_SYNC_KEY: True},
                "injection",
            )
            if cum_stale or diff.mode == "summary":
                state["stale"] = True
        state["last_sync_sha"] = disk_sha
        state["last_sync_text"] = disk_text

    def on_tool_committed(
        self, name: str, args: dict[str, Any], outcome: dict[str, Any]
    ) -> None:
        """D172 + 云端会话授权同步：主线程落史后更新云端槽位授权与主稿件基准。"""
        host = self._port.host
        if name == "run_pipeline":
            res = outcome.get("result") if isinstance(outcome, dict) else None
            if isinstance(res, dict):
                argv_done = [str(a) for a in (res.get("argv") or [])]
                raw_rest_done = argv_done[argv_done.index("-m") + 2:] if "-m" in argv_done else []
                eff_root = self._port.active_root or host.root
                scope_info = gate.cloud_scope_from_argv(argv_done, root=eff_root)
                if scope_info is not None:
                    sub_done, eff_prov, norm_slot, _, _, _ = scope_info
                    rc_done = res.get("returncode")
                    cmd_ok = outcome.get("ok") is True and res.get("ok") is True and rc_done == 0
                    if sub_done == "up":
                        if cmd_ok and norm_slot != "auto" and not gate.has_help_flag(raw_rest_done):
                            host.cloud_session_authorized.add((eff_prov, norm_slot))
                        elif not cmd_ok:
                            host.cloud_session_authorized.discard((eff_prov, norm_slot))
                    elif sub_done == "down" and cmd_ok:
                        host.cloud_session_authorized.discard((eff_prov, norm_slot))
            return

        tracker = self._port.active_tracker
        ep_dir = self._port.active_ep_dir
        if not outcome.get("ok") or tracker is None or ep_dir is None:
            return
        if name not in ("read_artifact", "write_episode_file"):
            return

        from pipeline.agent.artifact_slice import (
            SCRIPT_SYNC_MAX_DRIFT_SEGMENTS,
            count_script_drift,
        )
        from pipeline.agent.tools import (
            MAX_SLICE_SOURCE_BYTES,
            active_script_path,
            read_bounded_bytes,
        )

        target = active_script_path(ep_dir)
        if target is None:
            return
        target_str = str(target)
        filename = target.name

        if name == "read_artifact":
            res = outcome.get("result")
            if not isinstance(res, dict) or res.get("path") != target_str:
                return
            if not res.get("sliced") and not res.get("truncated") and not res.get("spilled"):
                text = res.get("text")
                if not isinstance(text, str):
                    return
                sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                tracker.script_sync = {
                    "path": target_str,
                    "filename": filename,
                    "last_sync_sha": sha,
                    "last_sync_text": text,
                    "full_read_sha": sha,
                    "full_read_text": text,
                    "stale": False,
                }
                return
            if (tracker.script_sync or {}).get("path") != target_str:
                try:
                    blob = read_bounded_bytes(target, MAX_SLICE_SOURCE_BYTES)
                except OSError:
                    blob = None
                if blob is not None:
                    disk_text = blob.decode("utf-8", errors="replace")
                    disk_sha = hashlib.sha256(disk_text.encode("utf-8")).hexdigest()
                    tracker.script_sync = {
                        "path": target_str,
                        "filename": filename,
                        "last_sync_sha": disk_sha,
                        "last_sync_text": disk_text,
                        "full_read_sha": "",
                        "full_read_text": "",
                        "stale": False,
                    }
            return

        written_name = Path(str(args.get("filename", ""))).name
        if written_name != filename:
            return
        try:
            blob = read_bounded_bytes(target, MAX_SLICE_SOURCE_BYTES)
        except OSError:
            return
        if blob is None:
            return
        disk_text = blob.decode("utf-8", errors="replace")
        disk_sha = hashlib.sha256(disk_text.encode("utf-8")).hexdigest()
        state = tracker.script_sync
        if not state or state.get("path") != target_str:
            tracker.script_sync = {
                "path": target_str,
                "filename": filename,
                "last_sync_sha": disk_sha,
                "last_sync_text": disk_text,
                "full_read_sha": "",
                "full_read_text": "",
                "stale": False,
            }
            return
        state["last_sync_sha"] = disk_sha
        state["last_sync_text"] = disk_text
        if args.get("content") is not None:
            if state.get("full_read_sha") and disk_sha != state["full_read_sha"]:
                state["stale"] = True
        elif state.get("full_read_text"):
            cum_changed, _ = count_script_drift(str(state["full_read_text"]), disk_text)
            if len(cum_changed) > SCRIPT_SYNC_MAX_DRIFT_SEGMENTS:
                state["stale"] = True

    # ---- 上下文压缩（D62） ----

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
        """把 `messages[1:cut]` 换成一条摘要（spec §4.2–4.8）。手动 `/compact` 与自动触发共用。"""
        from pipeline.agent import compact as cp

        port = self._port
        host = port.host
        manual = trigger == "manual"

        def fail(reason: str, text: str, *, disable: bool = False) -> dict[str, Any]:
            if disable:
                port.auto_compact_disabled = True
            return {"ok": False, "reason": reason, "text": text}

        if not port.persist or messages is not host.main_messages:
            return fail("not_main", "只有主会话可以压缩（子会话短且单次，不压）")
        if len(messages) < 2:
            return fail("nothing", "没有可压缩的内容：会话还没有对话")
        host.ensure_lease()
        effective_scope = scope or port.current_scope
        cfg = host.effective_llm_config(root)  # D91：摘要器与本会话用同一个模型
        if cfg is None:
            return fail("no_llm", "LLM 不可用（缺配置或密钥），无法生成摘要")
        try:
            ccfg = cp.load_compact_config(root)
        except cp.CompactConfigError as exc:
            return fail("bad_config", f"config/agent/compact.json 不合法：{exc}", disable=True)
        purpose = llm_module.purpose_for_scope(effective_scope)
        model = cfg.model_for(purpose)
        budget = ccfg.tail_budget_tokens(model)
        if budget is None:
            return fail(
                "no_window",
                f"窗口表里没有当前模型 {model}：先在 config/agent/compact.json 登记它的窗口（不猜）",
            )
        if not cp.is_closed(messages):
            return fail("open_calls", "历史里有还没配上结果的工具调用，现在压缩会切坏配对")

        from pipeline.agent import aging
        from pipeline.agent.tools import active_script_path

        win = ccfg.window_for(model)
        max_pinned = aging.pinned_budget_chars(win.reliable if win is not None else None)
        ep_for_pin = port.active_ep_dir or host.ep_dir
        active_sp = active_script_path(ep_for_pin)
        pin_paths = frozenset({str(active_sp)}) if active_sp is not None else frozenset()
        sync_state, fallback_sync_meta = self._compact_script_sync_source(messages, tracker, ep_for_pin)
        stale_source = sync_state or fallback_sync_meta or {}
        stale_paths = (
            frozenset({str(stale_source["path"])})
            if stale_source.get("stale") and stale_source.get("path")
            else frozenset()
        )

        aged = aging.age_tool_results(
            messages,
            exempt_last_turn=True,
            pin_latest_paths=pin_paths,
            stale_paths=stale_paths,
            max_pinned_chars=max_pinned,
        )
        cut = cp.choose_cut(aged, token_budget=budget, max_messages=ccfg.tail_max_messages)
        raw_region = aged[1:cut] if cut > 1 else []
        sent_region = [m for m in raw_region if not cp.is_status_card(m)]
        unaged_region = [m for m in (messages[1:cut] if cut > 1 else []) if not cp.is_status_card(m)]
        if not sent_region or not cp.strip_marked(sent_region):
            return fail("nothing", "没有可压缩的内容：较早的历史已经全在保留的近期原文里")
        summary_region = aging.age_tool_results(sent_region, exempt_last_turn=False)

        before = reading if reading is not None else cp.context_reading(None, aged)
        card = cp.card_message(reinject_card) if reinject_card else None
        tail = cp.kept_tail(messages, cut)
        if not manual:
            from pipeline.agent.tools import assert_egress_boundary

            kept_wire = llm_module.wire_messages([messages[0], *([card] if card else []), *tail], purpose)
            try:
                assert_egress_boundary(cfg.endpoint, {"messages": kept_wire}, trusted_texts=port.egress_trusted)
            except PermissionError as exc:
                return fail("egress", f"压缩后留下的原文过不了出网断言（{exc}），不压")
        facts_dir = host.project_dir if host.session_kind == "project" else ep_for_pin
        src_dir = host.project_dir if host.project_dir is not None else ep_for_pin
        src_area = "project" if host.project_dir is not None else "episode"
        facts_anchor = cp.facts_disk_anchor(
            facts_dir,
            project_facts_dir=host.project_dir if host.session_kind == "volume" else None,
            sources_dir=src_dir,
            sources_area=src_area,
        )
        request, input_hits = cp.build_summary_request(
            summary_region,
            status_card=status_card,
            raw_region=unaged_region,
            facts_anchor=facts_anchor,
        )
        summary_purpose = _select_summary_purpose(
            cfg, ccfg, purpose, model, win, cp.estimate_tokens(request)
        )
        if port.channel is not None:
            port.channel.show(
                "activity",
                {
                    "turn_id": port.turn_id,
                    "phase": "compacting",
                    "step": port.current_step,
                    "since_ms": int(time.time() * 1000),
                    "reason": "manual" if manual else "auto",
                },
            )
        try:
            reply = llm_module.chat_complete(
                request,
                None,
                config=cfg,
                root=root,
                timeout=cp.COMPACT_TIMEOUT_S,
                scope=effective_scope,
                purpose=summary_purpose,
            )
        except KeyboardInterrupt:
            if not manual:
                raise
            return fail("interrupted", "压缩被中断，历史未改动")
        except (llm_module.LLMError, PermissionError) as exc:
            return fail("error", f"摘要器调用失败，历史未改动：{exc}", disable=True)
        text = str(reply.get("content") or "").strip()
        if reply.get("degraded") or not text:
            return fail("empty", "摘要器没有返回可用摘要，历史未改动", disable=True)
        if cp.is_bloated(text, sent_region):
            return fail(
                "bloated",
                f"按实际发送口径（大体积工具结果已老化占位），摘要省不出更多"
                f"（≥ 发送口径原文的 {cp.BLOAT_RATIO:.0%}），历史未改动",
                disable=True,
            )

        summary_body = cp.annotate_redactions(text, input_hits)
        if facts_anchor and facts_anchor not in summary_body:
            summary_body = summary_body.rstrip() + "\n\n" + facts_anchor
        summary = cp.summary_message(summary_body)
        after = cp.compacted_history(messages, cut, summary, card)
        aged_after = aging.age_tool_results(
            after,
            exempt_last_turn=True,
            pin_latest_paths=pin_paths,
            stale_paths=stale_paths,
            max_pinned_chars=max_pinned,
        )
        chars_before = sum(cp.message_chars(m) for m in aged)
        chars_after = sum(cp.message_chars(m) for m in aged_after)
        if before.source == "usage" and before.tokens is not None and chars_before:
            tokens_after, after_source = round(before.tokens * chars_after / chars_before), "scaled"
        else:
            tokens_after, after_source = cp.estimate_tokens(aged_after), "estimate"
        kept_docs = self._kept_injected(tracker, tail, effective_scope, root)
        kept_project = cp.kept_doc_paths(tracker.project_texts, tail)
        post_sync = copy.deepcopy(sync_state) if sync_state else {}
        if post_sync:
            if active_sp is not None and post_sync.get("path") == str(active_sp):
                if not self.has_full_script_read(tail, str(active_sp)):
                    post_sync["full_read_sha"] = ""
                    post_sync["full_read_text"] = ""
                    post_sync["stale"] = False
            post_sync_meta = script_sync.script_sync_meta(post_sync)
        elif fallback_sync_meta is not None:
            post_sync_meta = dict(fallback_sync_meta)
            if active_sp is not None and post_sync_meta.get("path") == str(active_sp):
                if not self.has_full_script_read(tail, str(active_sp)):
                    post_sync_meta["full_read_sha"] = ""
                    post_sync_meta["stale"] = False
        else:
            post_sync_meta = None
        info = {
            "ok": True,
            "trigger": trigger,
            "compacted": len(sent_region),
            "kept": len(tail),
            "tokens_before": before.tokens,
            "tokens_before_source": before.source,
            "tokens_after": tokens_after,
            "tokens_after_source": after_source,
        }
        record: dict[str, Any] = {
            "k": "compaction",
            **{k: v for k, v in info.items() if k != "ok"},
            "summary": summary,
            "card": card,
            "tail": tail,
            "docs_kept": sorted(kept_docs | kept_project),
            "summary_sha256": hashlib.sha256(summary["content"].encode("utf-8")).hexdigest(),
            "turn_id": f"compact-{secrets.token_hex(4)}" if manual or not port.turn_id else port.turn_id,
        }
        if post_sync_meta is not None:
            record["script_sync_meta"] = post_sync_meta
        try:
            with port.interrupt.defer(), types.sigint_blocked():
                port.ensure_session_opened(effective_scope, tracker, root)
                port.record_event(record)
                cp.apply_compaction(messages, cut, summary, card)
                tracker.injected_paths = kept_docs
                tracker.project_injected = {k: v for k, v in tracker.project_injected.items() if k in kept_project}
                tracker.project_texts = {k: v for k, v in tracker.project_texts.items() if k in kept_project}
                tracker.active_step_key = None
                if post_sync:
                    tracker.script_sync = post_sync
                    if port.persist and not port.log_broken and ep_for_pin is not None and host.sid:
                        script_sync.persist_script_sync_snapshot(ep_for_pin, host.sid, post_sync)
                    if isinstance(host.resume_state, dict):
                        host.resume_state["script_sync"] = copy.deepcopy(post_sync)
                        host.resume_state["script_sync_meta"] = copy.deepcopy(post_sync_meta)
                elif post_sync_meta is not None and isinstance(host.resume_state, dict):
                    host.resume_state["script_sync"] = None
                    host.resume_state["script_sync_meta"] = copy.deepcopy(post_sync_meta)
                tracker.memory_warn_injected = False
                if not manual:
                    port.record_compaction_mark(
                        len(messages), copy.deepcopy(tracker), before.tokens, tokens_after
                    )
                port.channel.show(
                    "notice",
                    {
                        "level": "info",
                        "code": "compacted",
                        "text": (
                            f"上下文已压缩（{'手动' if manual else '自动'}）：{len(sent_region)} 条较早消息并成一条摘要，"
                            f"保留近期 {len(tail)} 条；约 {types.k(before.tokens)} → 约 {types.k(tokens_after)} token。"
                        ),
                    },
                )
        except KeyboardInterrupt:
            if not manual:
                raise
        return info

    def _kept_injected(
        self, tracker: Any, tail: list[dict[str, Any]], scope: str, root: Path | None
    ) -> set[str]:
        """已注入文档里正文仍逐字留在保留尾部的那些；其余的压缩后要让装配器重注。"""
        from pipeline.agent import compact as cp
        from pipeline.agent.assembly import load_injected_doc, resolve_memory_injection
        from pipeline.agent.memory import MEMORY_REL_PATH

        contents: dict[str, str] = {}
        for path in tracker.injected_paths:
            if path == MEMORY_REL_PATH:
                resolved = resolve_memory_injection(scope, root=root)
                doc = resolved[0] if resolved is not None and not resolved[1] else None
            else:
                doc = load_injected_doc(path, root=root)
            if doc is not None:
                contents[path] = doc.content
        return cp.kept_doc_paths(contents, tail)

    def auto_compact(
        self, convo: list[dict[str, Any]], tokens_hint: int | None
    ) -> dict[str, Any] | None:
        """工具循环的自动触发点（PR3，spec §4.1 双触发）。返回 None = 没压；`{"ok": False, "abort": True}` = 中止回合交人。"""
        from pipeline.agent import compact as cp

        port = self._port
        host = port.host
        if not port.persist or port.auto_compact_disabled or convo is not host.main_messages:
            return None
        try:
            ccfg = cp.load_compact_config(port.active_root)
        except cp.CompactConfigError as exc:
            port.auto_compact_disabled = True
            port.channel.show(
                "notice",
                {
                    "level": "error",
                    "code": "compact_config",
                    "text": f"config/agent/compact.json 不合法，本会话不自动压缩：{exc}",
                },
            )
            return None
        if not ccfg.auto_trigger:
            return None
        cfg = host.effective_llm_config(port.active_root)
        if cfg is None:
            return None
        model = cfg.model_for(llm_module.purpose_for_scope(port.current_scope))
        decision = cp.decide_trigger(ccfg, model, tokens_hint, convo)
        if decision.reason in ("no_window", "no_reading"):
            if decision.reason not in self._compact_warned:
                self._compact_warned.add(decision.reason)
                why = (
                    f"窗口表里没有当前模型 {model}"
                    if decision.reason == "no_window"
                    else "服务商没给 token 读数、字数也估不出"
                )
                port.channel.show(
                    "notice",
                    {
                        "level": "warn",
                        "code": "compact_unavailable",
                        "text": f"自动压缩不可用：{why}。上下文会一直涨，必要时手动 /compact。",
                    },
                )
            return None
        if not decision.fire:
            return None
        if host.ep_dir is None:
            from pipeline.agent.status_card import build_idea_card

            card = build_idea_card()
        else:
            from pipeline.status import inspect_episode

            card = port.build_status_card(port.current_scope, inspect_episode(host.ep_dir))
        result = self.compact(
            convo,
            tracker=port.active_tracker,
            root=port.active_root,
            scope=port.current_scope,
            trigger="auto",
            status_card=card,
            reinject_card=card,
            reading=decision.reading,
        )
        if result["ok"]:
            return result
        if result["reason"] == "egress":
            if self._egress_skip_turn != port.turn_id:
                self._egress_skip_turn = port.turn_id
                port.channel.show(
                    "notice",
                    {
                        "level": "warn",
                        "code": "compact_skipped",
                        "text": f"已到压缩线，这次不压：{result['text']}。",
                    },
                )
            return None
        if result["reason"] in ("nothing", "no_window", "open_calls", "not_main", "no_llm"):
            port.auto_compact_disabled = True
            port.channel.show(
                "notice",
                {
                    "level": "warn",
                    "code": "compact_skipped",
                    "text": f"已到压缩线但压不了：{result['text']}。本会话不再自动压缩。",
                },
            )
            return None
        port.channel.show(
            "notice",
            {
                "level": "error",
                "code": "compact_failed",
                "text": f"自动压缩失败：{result['text']}。本回合停止，本会话不再自动压缩。",
            },
        )
        return {"ok": False, "abort": True, "text": result["text"]}
