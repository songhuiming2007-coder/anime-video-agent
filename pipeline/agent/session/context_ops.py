"""AgentSession 的上下文注入、活动稿件同步与自动/手动压缩混入。"""

from __future__ import annotations
import copy
import hashlib
import json
import secrets
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, Protocol, Sequence
from pipeline.agent import llm as llm_module  # 晚绑定：测试打桩 pipeline.agent.llm.run_tool_loop 要生效
from . import types, gate, script_sync


class SessionContextMixin:
    """会话上下文注入、活动稿件同步与历史压缩（由 AgentSession 继承）。"""

    def _status_card(self, scope: str, status: Any) -> str:
        from pipeline.agent.status_card import build_project_card, build_status_card

        if self.host.session_kind == "project" and self.host.project_dir is not None:
            return build_project_card(self.host.project_dir)
        return build_status_card(
            self.host.ep_dir, status, scope=scope,
            project_dir=self.host.project_dir if self.host.session_kind == "volume" else None,
        )

    def _inject_memory(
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
            self._commit({"role": "user", "content": doc.content}, "memory", docs=script_sync.doc_shas([doc]))
            tracker.injected_paths.add(doc.rel_path)
        elif not tracker.memory_warn_injected:
            self._commit({"role": "user", "content": doc.content}, "memory")
            tracker.memory_warn_injected = True
            if not tracker.memory_warn_printed:
                self.channel.show("stderr", {"text": f"[WARN] {doc.content}"})
                tracker.memory_warn_printed = True

    def _inject_project(self, tracker: Any, *, root: Path | None) -> None:
        """D81 §4.6：卷 / 企划会话注入「企划文件」与「企划记忆」各一条，每轮比 sha、变了再注「（已更新）」。

        企划记忆不看 `memory.scopes`（人裁决 Q6）：卷 / 企划会话一律注入。注入文本过 scrub_restricted。
        """
        if self.host.session_kind not in ("volume", "project") or self.host.project_dir is None:
            return
        for path, text, warning in script_sync.project_injections(self.host.project_dir, root):
            sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if tracker.project_injected.get(path) == sha:
                continue
            updated = path in tracker.project_injected
            content = text.replace("]", "]（已更新）", 1) if updated else text
            self._commit({"role": "user", "content": content}, "injection",
                         docs=[{"path": path, "sha256": sha}])
            tracker.project_injected[path] = sha
            tracker.project_texts[path] = content
            if warning == "unconfirmed" and not tracker.project_memory_notice_sent:
                tracker.project_memory_notice_sent = True
                self.channel.show("notice", {
                    "level": "warn", "code": "project_memory_unconfirmed",
                    "text": "企划记忆 00-memory.md 有 ava 之外的改动，本会话未注入；请人运行 /memory --project ack 看 diff 后对账。",
                })

    def _reinject_changed(
        self, messages: list[dict[str, Any]], tracker: Any, scope: str, status: Any, *, root: Path | None
    ) -> None:
        """恢复后的第一轮：已注入文档的当前 sha 变了就追加新正文（§2.7 第 3 条）。"""
        if not self._injected_docs:
            return
        import hashlib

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
        for path in resolve_step_docs(scope, step_key, root=root, ep_dir=self.host.ep_dir):
            doc = load_injected_doc(path.as_posix(), root=root)
            if doc is not None:
                candidates.append((doc, True))
        memory_doc = resolve_memory_injection(scope, root=root)
        if memory_doc is not None and not memory_doc[1]:  # 记忆此刻只剩告警：不当作「已修订」重注入
            candidates.append((memory_doc[0], False))
        for doc, trustable in candidates:
            recorded = self._injected_docs.get(doc.rel_path)
            if not recorded:
                continue
            current = hashlib.sha256(doc.content.encode("utf-8")).hexdigest()
            if current == recorded:
                continue
            self._commit(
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
        self._injected_docs = {}

    def _stale_script_paths(self) -> frozenset[str]:
        """D172：当前因大幅外部修改或累计漂移超限而需标脏的规范稿件路径集合。"""
        tracker = self._tracker
        if tracker is None:
            return frozenset()
        state = getattr(tracker, "script_sync", None) or {}
        if state.get("stale") and isinstance(state.get("path"), str) and state["path"]:
            return frozenset({state["path"]})
        return frozenset()

    def _has_full_script_read(self, messages: list[dict[str, Any]], target_str: str) -> bool:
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
        """D172（R2-P0-1）：统一从 host.resume_state 取恢复态稿件同步快照与元数据。

        桌面端 protocol.py 在启动阶段即设置 host.sid，导致 _open_session 提前返回且每轮新建 AgentSession，
        因此不依赖实例属性缓存，直接按只读深拷贝读取 host.resume_state（首轮回滚时天然保留基准）。
        """
        resume = self.host.resume_state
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
        seeded = self._seed_script_sync_from_history(messages, ep_dir)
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

    def _seed_script_sync_from_history(
        self, messages: list[dict[str, Any]], ep_dir: Path | None
    ) -> dict[str, Any] | None:
        """无持久化快照时的兜底还原（P0-2）：按时间正序回放主稿件（定稿与草稿）的读/写与同步记录。"""
        return script_sync.replay_script_sync_messages(messages, ep_dir)

    def _sync_active_script(self, messages: list[dict[str, Any]], tracker: Any) -> None:
        """D172：检测当期活跃主稿件是否被人类在编辑器中修改，并在本轮 user 前同步增量原文或标脏重读。"""
        import hashlib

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

        target = active_script_path(self._ep_dir)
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
                seeded = self._seed_script_sync_from_history(messages, self._ep_dir)
                if isinstance(rmeta, dict) and rmeta.get("path"):
                    if seeded is not None and seeded.get("path") == rmeta["path"] and seeded.get("last_sync_sha") == rmeta["last_sync_sha"]:
                        seeded["stale"] = bool(rmeta.get("stale"))
                        tracker.script_sync = seeded
                        state = tracker.script_sync
                    elif rmeta["path"] == target_str and rmeta["last_sync_sha"] == disk_sha:
                        # 缓存文件丢失但 sha 一致：离线零改动，直接用当前磁盘版无声重建基准（零误报）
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
                        # 缓存文件丢失且磁盘离线变更：无旧原文可算增量，发摘要提示并标脏旧全文
                        stale_flag = bool(rmeta.get("full_read_sha")) and rmeta["path"] == target_str
                        notice = (
                            f"[工作文件更新] 会话恢复期间，{filename} 已有变动。"
                            f'此前对话中的旧版已过期，引用或核对稿件原文前请先调用 read_artifact(path="{filename}", segments="...") 读取最新内容。'
                        )
                        self._commit(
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
                self._commit(
                    {"role": "user", "content": scrub_restricted(notice), FILE_SYNC_KEY: True},
                    "injection",
                )
            else:
                diff = diff_script_for_sync(old_text, disk_text, filename=filename)
                if diff is not None:
                    self._commit(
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
            self._commit(
                {"role": "user", "content": scrub_restricted(diff.message), FILE_SYNC_KEY: True},
                "injection",
            )
            if cum_stale or diff.mode == "summary":
                state["stale"] = True
        state["last_sync_sha"] = disk_sha
        state["last_sync_text"] = disk_text

    def _on_tool_committed(
        self, name: str, args: dict[str, Any], outcome: dict[str, Any]
    ) -> None:
        """D172 + 云端会话授权同步：主线程落史后更新云端槽位授权与主稿件基准。"""
        import hashlib

        if name == "run_pipeline":
            res = outcome.get("result") if isinstance(outcome, dict) else None
            if isinstance(res, dict):
                argv_done = [str(a) for a in (res.get("argv") or [])]
                raw_rest_done = argv_done[argv_done.index("-m") + 2:] if "-m" in argv_done else []
                eff_root = self._root or self.host.root
                scope_info = gate.cloud_scope_from_argv(argv_done, root=eff_root)
                if scope_info is not None:
                    sub_done, eff_prov, norm_slot, _, _, _ = scope_info
                    rc_done = res.get("returncode")
                    cmd_ok = outcome.get("ok") is True and res.get("ok") is True and rc_done == 0
                    if sub_done == "up":
                        if cmd_ok and norm_slot != "auto" and not gate.has_help_flag(raw_rest_done):
                            self.host.cloud_session_authorized.add((eff_prov, norm_slot))
                        elif not cmd_ok:
                            # 开机未成功（或重建失败）立即撤销本次槽位授权，不留失效授权
                            self.host.cloud_session_authorized.discard((eff_prov, norm_slot))
                    elif sub_done == "down" and cmd_ok:
                        self.host.cloud_session_authorized.discard((eff_prov, norm_slot))
            return

        if not outcome.get("ok") or self._tracker is None or self._ep_dir is None:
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

        target = active_script_path(self._ep_dir)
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
                self._tracker.script_sync = {
                    "path": target_str,
                    "filename": filename,
                    "last_sync_sha": sha,
                    "last_sync_text": text,
                    "full_read_sha": sha,
                    "full_read_text": text,
                    "stale": False,
                }
                return
            # 首次直接切片读当期主稿件时建立同步基准，便于后续检测人类外部编辑
            if (self._tracker.script_sync or {}).get("path") != target_str:
                try:
                    blob = read_bounded_bytes(target, MAX_SLICE_SOURCE_BYTES)
                except OSError:
                    blob = None
                if blob is not None:
                    disk_text = blob.decode("utf-8", errors="replace")
                    disk_sha = hashlib.sha256(disk_text.encode("utf-8")).hexdigest()
                    self._tracker.script_sync = {
                        "path": target_str,
                        "filename": filename,
                        "last_sync_sha": disk_sha,
                        "last_sync_text": disk_text,
                        "full_read_sha": "",
                        "full_read_text": "",
                        "stale": False,
                    }
            return

        # write_episode_file（P0-3）：更新 last_sync 防止误报人工编辑；
        # 绝不清零 stale 或覆盖 full_read_text（整篇覆写不复活早先的 read_artifact 旧本；edits 漂移超限同样标脏）。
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
        state = self._tracker.script_sync
        if not state or state.get("path") != target_str:
            self._tracker.script_sync = {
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
        """把 `messages[1:cut]` 换成一条摘要（spec §4.2–4.8）。手动 `/compact` 与自动触发共用。

        失败一律历史不动、如实返回原因；摘要器失败 / 膨胀 / 配置坏 → 本会话禁用自动压缩。
        成功时**先写盘再原地改写**（与 `_commit` 同一纪律），并清掉被压掉的已注入文档登记，
        让下一轮装配器重注当前工序的规程（压缩发现 #1，spec §九）。
        中断：手动时吞掉并报「历史未改动」；自动（回合内）时照抛，交给工具循环的落点表。
        """
        import hashlib

        from pipeline.agent import compact as cp

        manual = trigger == "manual"

        def fail(reason: str, text: str, *, disable: bool = False) -> dict[str, Any]:
            if disable:
                self.auto_compact_disabled = True
            return {"ok": False, "reason": reason, "text": text}

        if not self.persist or messages is not self.host.main_messages:
            return fail("not_main", "只有主会话可以压缩（子会话短且单次，不压）")
        if len(messages) < 2:
            return fail("nothing", "没有可压缩的内容：会话还没有对话")
        self.host.ensure_lease()
        effective_scope = scope or self._scope
        cfg = self.host.effective_llm_config(root)   # D91：摘要器与本会话用同一个模型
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
        # D65（红队 F2，人拍板 2026-10-10）：压缩三处口径全按老化后（= 实际发送口径）——
        # 投影保序保长，切口下标回原列表取 tail / 写史；落盘与出网断言对象不变。
        # 手动 /compact 在单回合海量抓取后也会执行（无下一条真 user 划界）：先用 `exempt_last_turn=True`
        # 按实际发送体积划切口（防止 8 批×150k 先全老化被误判成 `nothing`，也防 >10 批把百万字原文放进 tail），
        # 再对切出的待压区间 `region` 无条件按 `exempt_last_turn=False` 老化送摘要器。
        from pipeline.agent import aging
        from pipeline.agent.tools import active_script_path

        win = ccfg.window_for(model)
        max_pinned = aging.pinned_budget_chars(win.reliable if win is not None else None)
        ep_for_pin = getattr(self, "_ep_dir", None) or self.host.ep_dir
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
        # P1-2：摘要器吃全老化后的 summary_region（不吃 27KB 全文）；膨胀尺用实际发送口径 sent_region
        summary_region = aging.age_tool_results(sent_region, exempt_last_turn=False)

        # 读数连同口径一起传进来（审查 #5）：自动触发的读数可能是估算，不许记成实测
        before = reading if reading is not None else cp.context_reading(None, aged)
        card = cp.card_message(reinject_card) if reinject_card else None
        tail = cp.kept_tail(messages, cut)
        if not manual:
            # 自动压缩后回合还要接着发请求：先用本回合的可信集把「压缩后会留下的原文」过一遍出网断言，
            # 过不了就不压——否则压缩后撞断言只能回到压缩点，脏串仍在尾部里，一轮轮卡死（审查 #2）。
            # 摘要不用查：它是输出侧脱敏后的文本。查在调摘要器之前，省一次注定白费的长调用
            from pipeline.agent.tools import assert_egress_boundary

            kept_wire = llm_module.wire_messages([messages[0], *([card] if card else []), *tail], purpose)
            try:
                assert_egress_boundary(cfg.endpoint, {"messages": kept_wire}, trusted_texts=self._egress_trusted)
            except PermissionError as exc:
                return fail("egress", f"压缩后留下的原文过不了出网断言（{exc}），不压")
        facts_dir = self.host.project_dir if self.host.session_kind == "project" else ep_for_pin
        facts_anchor = cp.facts_disk_anchor(facts_dir)
        # D106（P0-2 修复）：传从未老化 messages[1:cut] 切出的 unaged_region（与 sent_region / summary_region 等长），
        # 防止早于末轮且 >4KB 的失败工具或未核实 fact_add 在 render_transcript 中被误标为「成功 1 次，原文已老化」
        request, input_hits = cp.build_summary_request(
            summary_region,
            status_card=status_card,
            raw_region=unaged_region,
            facts_anchor=facts_anchor,
        )
        if self.channel is not None:
            self.channel.show(
                "activity",
                {
                    "turn_id": self._turn_id,
                    "phase": "compacting",
                    "step": self._current_step,
                    "since_ms": int(time.time() * 1000),
                    "reason": "manual" if manual else "auto",
                },
            )
        try:
            reply = llm_module.chat_complete(
                request, None, config=cfg, root=root, timeout=cp.COMPACT_TIMEOUT_S,
                scope=effective_scope, purpose=purpose,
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
            # 同一把尺：压缩前是服务商实测，压缩后按字数比例折算，不拿实测去比估算
            tokens_after, after_source = round(before.tokens * chars_after / chars_before), "scaled"
        else:
            tokens_after, after_source = cp.estimate_tokens(aged_after), "estimate"
        kept_docs = self._kept_injected(tracker, tail, effective_scope, root)
        # D81：企划注入的正文没留在尾部 → 下一轮重注（与规程同一判据）
        kept_project = cp.kept_doc_paths(tracker.project_texts, tail)
        post_sync = copy.deepcopy(sync_state) if sync_state else {}
        if post_sync:
            if active_sp is not None and post_sync.get("path") == str(active_sp):
                if not self._has_full_script_read(tail, str(active_sp)):
                    post_sync["full_read_sha"] = ""
                    post_sync["full_read_text"] = ""
                    post_sync["stale"] = False
            post_sync_meta = script_sync.script_sync_meta(post_sync)
        elif fallback_sync_meta is not None:
            post_sync_meta = dict(fallback_sync_meta)
            if active_sp is not None and post_sync_meta.get("path") == str(active_sp):
                if not self._has_full_script_read(tail, str(active_sp)):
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
            # 压缩后仍在上下文里的已注入文档：--continue 据此重置「已注入」登记（审查 #1）
            "docs_kept": sorted(kept_docs | kept_project),
            "summary_sha256": hashlib.sha256(summary["content"].encode("utf-8")).hexdigest(),
            # 手动压缩不属于任何回合：给自己的 id，免得挂在上一回合名下、跟着它的回滚记录走
            "turn_id": f"compact-{secrets.token_hex(4)}" if manual or not self._turn_id else self._turn_id,
        }
        if post_sync_meta is not None:
            record["script_sync_meta"] = post_sync_meta
        try:
            # 写盘、原地改写、登记与记账必须一起成立（审查 #3）。`defer()` 只在 yield 处接住异常，
            # 挡不住信号打断区内语句（见 _commit 注释）；所以这段在主线程上**屏蔽 SIGINT**，
            # 信号挂起到区段做完才浮出，再由 defer 接住、退出时抛出
            with self.interrupt.defer(), types.sigint_blocked():
                self._open_session(effective_scope, tracker, root)  # 恢复后还没跑过回合：先写 segment_start
                self._record(record)
                cp.apply_compaction(messages, cut, summary, card)
                tracker.injected_paths = kept_docs
                tracker.project_injected = {k: v for k, v in tracker.project_injected.items() if k in kept_project}
                tracker.project_texts = {k: v for k, v in tracker.project_texts.items() if k in kept_project}
                tracker.active_step_key = None  # 下一轮装配按当前工序重注被压掉的规程
                # D172：同步更新压缩后的 script_sync 并持久化，确保 --continue 后不失明
                if post_sync:
                    tracker.script_sync = post_sync
                    if self.persist and not self._log_broken and ep_for_pin is not None and self.host.sid:
                        script_sync.persist_script_sync_snapshot(ep_for_pin, self.host.sid, post_sync)
                    if isinstance(self.host.resume_state, dict):
                        self.host.resume_state["script_sync"] = copy.deepcopy(post_sync)
                        self.host.resume_state["script_sync_meta"] = copy.deepcopy(post_sync_meta)
                elif post_sync_meta is not None and isinstance(self.host.resume_state, dict):
                    self.host.resume_state["script_sync"] = None
                    self.host.resume_state["script_sync_meta"] = copy.deepcopy(post_sync_meta)
                tracker.memory_warn_injected = False
                if not manual:
                    self._rollback_mark = (len(messages), copy.deepcopy(tracker))
                    first = self._turn_compaction or {"tokens_before": before.tokens}
                    self._turn_compaction = {**first, "tokens_after": tokens_after}
                self.channel.show("notice", {
                    "level": "info", "code": "compacted",
                    "text": (
                        f"上下文已压缩（{'手动' if manual else '自动'}）：{len(sent_region)} 条较早消息并成一条摘要，"
                        f"保留近期 {len(tail)} 条；约 {types.k(before.tokens)} → 约 {types.k(tokens_after)} token。"
                    ),
                })
        except KeyboardInterrupt:
            if not manual:
                raise
        return info

    def _kept_injected(self, tracker: Any, tail: list[dict[str, Any]], scope: str, root: Path | None) -> set[str]:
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

    def _auto_compact(self, convo: list[dict[str, Any]], tokens_hint: int | None) -> dict[str, Any] | None:
        """工具循环的自动触发点（PR3，spec §4.1 双触发）。返回 None = 没压；`{"ok": False, "abort": True}` = 中止回合交人。"""
        from pipeline.agent import compact as cp

        if not self.persist or self.auto_compact_disabled or convo is not self.host.main_messages:
            return None
        try:
            ccfg = cp.load_compact_config(self._root)
        except cp.CompactConfigError as exc:
            self.auto_compact_disabled = True
            self.channel.show("notice", {"level": "error", "code": "compact_config",
                                         "text": f"config/agent/compact.json 不合法，本会话不自动压缩：{exc}"})
            return None
        if not ccfg.auto_trigger:
            return None
        cfg = self.host.effective_llm_config(self._root)   # D91：触发判据按本会话实际模型的窗口
        if cfg is None:
            return None
        model = cfg.model_for(llm_module.purpose_for_scope(self._scope))
        decision = cp.decide_trigger(ccfg, model, tokens_hint, convo)
        if decision.reason in ("no_window", "no_reading"):
            if decision.reason not in self._compact_warned:
                self._compact_warned.add(decision.reason)
                why = (f"窗口表里没有当前模型 {model}" if decision.reason == "no_window"
                       else "服务商没给 token 读数、字数也估不出")
                self.channel.show("notice", {"level": "warn", "code": "compact_unavailable",
                                             "text": f"自动压缩不可用：{why}。上下文会一直涨，必要时手动 /compact。"})
            return None
        if not decision.fire:
            return None
        if self.host.ep_dir is None:
            from pipeline.agent.status_card import build_idea_card

            card = build_idea_card()
        else:
            from pipeline.status import inspect_episode

            card = self._status_card(self._scope, inspect_episode(self.host.ep_dir))
        result = self.compact(
            convo, tracker=self._tracker, root=self._root, scope=self._scope, trigger="auto",
            status_card=card, reinject_card=card, reading=decision.reading,
        )
        if result["ok"]:
            return result
        if result["reason"] == "egress":
            # 只跳过这一次（复核 B）：脏消息会随本回合撞断言后的整回合回滚出历史，没理由连带关掉自动压缩。
            # 同一回合只提示一次——预检在摘要器之前、代价小，循环每轮重试也不白花长调用
            if self._egress_skip_turn != self._turn_id:
                self._egress_skip_turn = self._turn_id
                self.channel.show("notice", {"level": "warn", "code": "compact_skipped",
                                             "text": f"已到压缩线，这次不压：{result['text']}。"})
            return None
        if result["reason"] in ("nothing", "no_window", "open_calls", "not_main", "no_llm"):
            # 不是摘要器失败：压不了就照常跑（撞窗口时服务商报错如实交人），本会话不再反复尝试
            self.auto_compact_disabled = True
            self.channel.show("notice", {"level": "warn", "code": "compact_skipped",
                                         "text": f"已到压缩线但压不了：{result['text']}。本会话不再自动压缩。"})
            return None
        self.channel.show("notice", {"level": "error", "code": "compact_failed",
                                     "text": f"自动压缩失败：{result['text']}。本回合停止，本会话不再自动压缩。"})
        return {"ok": False, "abort": True, "text": result["text"]}
