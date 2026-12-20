"""Batch 2 单测：ADR-0033 `create_episode` 一等工具、人审卡改名绑定与选题会话原地转正。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from pipeline import paths
from pipeline.agent import idea_ops, session_log, session_titles, model_switch
from pipeline.agent.assembly import SessionContextTracker, assemble_resident_prompt
from pipeline.agent.session import (
    HumanAnswer,
    HumanRequest,
    SessionHost,
    review_tool_call,
)
from pipeline.agent.tools import ToolContext, execute_tool
from tests.test_agent_tools import API_KEY, make_agent_root, mock_llm_server, tool_call


class _RecordingChannel:
    name = "protocol"

    def __init__(self, decision: str = "approve", feedback: str | None = None) -> None:
        self.decision = decision
        self.feedback = feedback
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.requests: list[HumanRequest] = []

    def show(self, kind: str, payload: dict[str, Any]) -> None:
        self.events.append((kind, dict(payload)))

    def ask(self, request: HumanRequest) -> HumanAnswer:
        self.requests.append(request)
        return HumanAnswer(
            request_id=request.request_id,
            decision=self.decision,
            feedback=self.feedback,
            channel="protocol",
            latency_s=0.1,
        )


def _repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base_url: str = "http://127.0.0.1:9/v1") -> Path:
    root = make_agent_root(tmp_path / "repo", base_url)
    (root / "data" / "library").mkdir(parents=True, exist_ok=True)
    (root / "data" / "episodes").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(paths, "ROOT", root)
    monkeypatch.setattr(paths, "DATA", root / "data")
    monkeypatch.setenv("AVA_TEST_KEY", API_KEY)
    return root


class TestCreateEpisodeGateAndSecurity:
    def test_非选题会话弹卡前拒绝(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = _repo(tmp_path, monkeypatch)
        ep_dir = root / "data" / "episodes" / "2026-12-20-已有期"
        ep_dir.mkdir(parents=True)
        verdict = review_tool_call(
            "create_episode",
            {"name": "2026-12-20-新期"},
            ep_dir=ep_dir,
            scope="creative",
            root=root,
            session_kind="episode",
        )
        assert verdict.action == "reject"
        assert "不在选题会话" in verdict.reason

    def test_非法期名与重名与他锁均在弹卡前拒绝(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = _repo(tmp_path, monkeypatch)
        (root / "data" / "episodes" / "2026-12-20-已存在").mkdir(parents=True)

        bad = review_tool_call("create_episode", {"name": "../evil"}, ep_dir=None, scope="idea", root=root, session_kind="idea")
        assert bad.action == "reject"

        dup = review_tool_call("create_episode", {"name": "2026-12-20-已存在"}, ep_dir=None, scope="idea", root=root, session_kind="idea")
        assert dup.action == "reject" and "已存在" in dup.reason

        idea_dir = root / "data" / session_log.IDEA_DIR
        idea_dir.mkdir(parents=True, exist_ok=True)
        session_log.claim_sid(idea_dir, "bbbbbbbbbbbbbbbb")
        try:
            busy = review_tool_call(
                "create_episode",
                {"name": "2026-12-20-新期"},
                ep_dir=None,
                scope="idea",
                root=root,
                session_kind="idea",
                session_id="aaaaaaaaaaaaaaaa",
            )
            assert busy.action == "reject" and "其他选题会话进行中" in busy.reason
        finally:
            session_log.release_sid(idea_dir, "bbbbbbbbbbbbbbbb")

    def test_合规请求恒弹逐条人审卡且绑定建议期名(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = _repo(tmp_path, monkeypatch)
        verdict = review_tool_call(
            "create_episode",
            {"name": "2026-12-20-尼古喵喵-作死合集"},
            ep_dir=None,
            scope="idea",
            root=root,
            session_kind="idea",
        )
        assert verdict.action == "ask"
        assert verdict.allow_key is None
        assert verdict.bind == {"episode_name": "2026-12-20-尼古喵喵-作死合集"}
        assert verdict.request is not None
        assert verdict.request.options == ("approve", "reject")
        assert verdict.request.feedback_allowed is True
        assert "建议期名: 2026-12-20-尼古喵喵-作死合集" in verdict.request.card_text

    def test_执行层拒绝未经卡面批准或绕过绑定的调用(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = _repo(tmp_path, monkeypatch)
        # 未经人类批准（即使 confirmed=True）必须拒绝
        r1 = execute_tool(
            "create_episode",
            {"name": "2026-12-20-绕过测试"},
            ToolContext(scope="idea", episode_dir=None, root=root, confirmed=True, human_approved=False, session_kind="idea"),
        )
        assert r1["ok"] is False and "需人类在审批卡上确认期名" in r1["error"]
        assert not (root / "data" / "episodes" / "2026-12-20-绕过测试").exists()

        # 执行层只认 bound["episode_name"]，不认模型事后篡改的 args["name"]
        r2 = execute_tool(
            "create_episode",
            {"name": "2026-12-20-模型私改"},
            ToolContext(
                scope="idea",
                episode_dir=None,
                root=root,
                confirmed=True,
                human_approved=True,
                bound={"episode_name": "2026-12-20-人确认的名"},
                session_kind="idea",
            ),
        )
        assert r2["ok"] is True
        assert r2["result"]["episode"] == "2026-12-20-人确认的名"
        assert (root / "data" / "episodes" / "2026-12-20-人确认的名" / "01-topic.md").is_file()
        assert not (root / "data" / "episodes" / "2026-12-20-模型私改").exists()


class TestInPlaceGraduation:
    def test_卡面改名批准后原地转正且同回合可立即写01_topic(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        final_name = "2026-12-20-尼古喵喵-人定稿期名"
        topic_body = "---\n番: 尼古喵喵\n类型: 盘点\n模式: 吐槽\n张力:\n锚点:\n---\n\n# 选题\n"
        with mock_llm_server([
            tool_call("create_episode", {"name": "2026-12-20-尼古喵喵-模型初拟名"}),
            tool_call("write_episode_file", {"filename": "01-topic.md", "content": topic_body}),
            {"role": "assistant", "content": "已建期并写入 01-topic.md。"},
        ]) as (url, _state):
            root = _repo(tmp_path, monkeypatch, url + "/v1")
            channel = _RecordingChannel(decision="approve", feedback=final_name)
            idea_lease = session_log.acquire_idea_lease(root)
            host = SessionHost(None, root=root, channel=channel, log_dir=idea_lease.ep_dir)
            host.lease = idea_lease
            tracker = SessionContextTracker()
            tracker.resident_prompt = assemble_resident_prompt("idea", root=root).content
            tracker.active_scope = "idea"
            messages: list[dict[str, Any]] = []
            host.bind_main(messages)

            try:
                outcome = host.dispatch(
                    "选2吧，直接建期并把 01-topic.md 写进去",
                    messages,
                    None,
                    "idea",
                    None,
                    root=root,
                    tracker=tracker,
                )
            finally:
                if host.sid and host.lease is not None:
                    session_log.release_sid(host.lease.ep_dir, host.sid)
                if host.lease is not None:
                    host.lease.close()

            assert outcome["stopped"] == "done"
            assert host.session_kind == "episode"
            ep_dir = (root / "data" / "episodes" / final_name).resolve()
            assert host.ep_dir == ep_dir
            assert host.log_dir == ep_dir
            assert tracker.active_scope == "creative"

            # 同回合内紧跟的 write_episode_file 已经落盘到新期
            assert (ep_dir / "01-topic.md").read_text(encoding="utf-8") == topic_body
            assert not (root / "data" / "episodes" / "2026-12-20-尼古喵喵-模型初拟名").exists()

            # 通道收到 episode_bound 事件
            bound_evts = [p for k, p in channel.events if k == "episode_bound"]
            assert len(bound_evts) == 1
            assert bound_evts[0]["episode"] == final_name
            assert bound_evts[0]["migrated"] is True
            assert bound_evts[0]["scope"] == "creative"

            # _idea 已清空且无残留 presence；新期 session.jsonl 包含完整单调 seq 的整轮对话
            idea_dir = root / "data" / session_log.IDEA_DIR
            assert (idea_dir / session_log.LOG_NAME).read_bytes() == b""
            assert host.sid is not None
            assert not session_log.sid_alive(idea_dir, host.sid)
            loaded = session_log.load_session((ep_dir / session_log.LOG_NAME).read_bytes(), host.sid)
            assert loaded.status == "ok"
            seqs = [r["seq"] for r in loaded.records]
            assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))
            assert any(r.get("k") == "turn_end" and r.get("stopped") == "done" for r in loaded.records)

    def test_协议子进程原地转正发episode_bound帧且下回合在新期运行(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        final_name = "2026-12-20-尼古喵喵-协议实测"
        with mock_llm_server([
            tool_call("create_episode", {"name": "2026-12-20-尼古喵喵-建议名"}),
            {"role": "assistant", "content": "已建好新期。"},
            tool_call("read_status", {}),
            {"role": "assistant", "content": "已读到新期状态。"},
        ]) as (url, _state):
            root = _repo(tmp_path, monkeypatch, url + "/v1")
            # 预置一段已有选题对话、标题与模型设置，既验证一并迁移，又避免首轮后台起名线程抢占 mock 队列
            sid_pre = "abcdef0123456789"
            idea_lease = session_log.acquire_idea_lease(root)
            try:
                idea_lease.begin(sid_pre, resumed_from_seq=0)
                idea_lease.append({"k": "session_start", "schema": 1, "episode": "", "scope_mode": "idea", "pid": 1})
                idea_lease.append({"k": "turn_start", "turn_id": "t0", "scope": "idea", "step_key": "default"})
                idea_lease.append({"k": "msg", "origin": "user", "turn_id": "t0", "message": {"role": "user", "content": "先聊聊尼古喵喵"}})
                idea_lease.append({"k": "msg", "origin": "assistant", "turn_id": "t0", "message": {"role": "assistant", "content": "给两个候选"}})
                idea_lease.append({"k": "turn_end", "turn_id": "t0", "stopped": "done"})
            finally:
                idea_lease.close()
            idea_dir = root / "data" / session_log.IDEA_DIR
            session_titles.write(idea_dir, sid_pre, "尼古喵喵选题", "generated")
            model_switch.save(idea_dir, sid_pre, model_switch.Override(reasoning_effort="high"))

            env = {
                **os.environ,
                "AVA_TEST_KEY": API_KEY,
                "AVA_ROOT_OVERRIDE": str(root),
                "PYTHONPATH": str(Path(__file__).resolve().parent.parent),
            }
            # 用内联 runner 指定 paths.ROOT 为临时仓再跑 protocol.main(["--idea"])
            runner = (
                "from pathlib import Path; import sys; "
                "from pipeline import paths; from pipeline.agent import protocol; "
                f"paths.ROOT = Path({str(root)!r}); paths.DATA = paths.ROOT / 'data'; "
                "sys.exit(protocol.main(['--idea']))"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", runner],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            assert proc.stdin and proc.stdout

            def send(obj: dict[str, Any]) -> None:
                proc.stdin.write(json.dumps({"v": 1, **obj}, ensure_ascii=False) + "\n")
                proc.stdin.flush()

            def read_until(pred) -> list[dict[str, Any]]:
                got: list[dict[str, Any]] = []
                while True:
                    line = proc.stdout.readline()
                    assert line, f"进程提前退出，stderr={proc.stderr.read() if proc.stderr else ''}"
                    frame = json.loads(line)
                    got.append(frame)
                    if pred(frame):
                        return got

            try:
                read_until(lambda f: f["t"] == "stop_points")
                # P1-2：先在 idea 期间人为设一个 scope_override=asset，验证转正后 slots["scope_override"] 被彻底清除
                send({"t": "command", "name": "scope", "arg": "asset", "rid": "sc1"})
                read_until(lambda f: f["t"] == "command_result" and f.get("name") == "scope")
                send({"t": "user_message", "text": "直接建期", "rid": "r1"})
                frames1 = read_until(lambda f: f["t"] == "request")
                req = frames1[-1]
                assert req["fields"]["tool"] == "create_episode"
                send({
                    "t": "answer",
                    "request_id": req["request_id"],
                    "decision": "approve",
                    "feedback": final_name,
                    "rid": "a1",
                })
                frames2 = read_until(lambda f: f["t"] == "stop_points")
                bound = [f for f in frames2 if f["t"] == "episode_bound"]
                assert len(bound) == 1
                assert bound[0]["episode"] == final_name
                assert bound[0]["migrated"] is True
                assert bound[0]["scope"] == "creative"

                # 第二回合：不再受限于 idea，也不被旧 scope_override=asset 污染，read_status 直接作用在新期
                send({"t": "user_message", "text": "查一下状态", "rid": "r2"})
                frames3 = read_until(lambda f: f["t"] == "turn_finished")
                assert frames3[-1]["stopped"] == "done"
                tool_done = [f for f in frames3 if f["t"] == "tool" and f["phase"] == "end" and f["name"] == "read_status"]
                assert tool_done and tool_done[-1]["ok"] is True

                send({"t": "shutdown"})
                read_until(lambda f: f["t"] == "bye")
                assert proc.wait(timeout=10) == 0
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

            # 验证第二回合（index 2）发往模型的 system prompt 是 creative（而非残留的 asset）
            turn2_sys = str(_state["requests"][2]["body"]["messages"][0]["content"])
            assert "Creative" in turn2_sys or "creative" in turn2_sys
            assert "Asset" not in turn2_sys and "asset scope" not in turn2_sys

            ep_dir = root / "data" / "episodes" / final_name
            assert (ep_dir / "01-topic.md").is_file()
            assert (ep_dir / session_log.LOG_NAME).is_file()
            assert (idea_dir / session_log.LOG_NAME).read_bytes() == b""
            assert session_titles.load(ep_dir)[sid_pre]["title"] == "尼古喵喵选题"
            ov, warn = model_switch.load(ep_dir, sid_pre)
            assert warn is None and ov.reasoning_effort == "high"
            # 退出后两处均无残留活锁
            assert idea_ops_live_empty(idea_dir) and idea_ops_live_empty(ep_dir)

    def test_并发他锁致迁入失败时中止原地转正不写无头日志(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pipeline.agent import idea_ops

        root = _repo(tmp_path, monkeypatch)
        idea_dir = root / "data" / session_log.IDEA_DIR
        ep_dir = root / "data" / "episodes" / "2026-12-20-demo"
        idea_dir.mkdir(parents=True, exist_ok=True)
        ep_dir.mkdir(parents=True, exist_ok=True)

        lease = session_log.EpisodeLease.acquire(idea_dir)
        sid, other_sid = "1111111111111111", "2222222222222222"
        session_log.claim_sid(idea_dir, sid)
        lease.begin(sid, resumed_from_seq=0)
        lease.append({"k": "session_start", "schema": 1, "episode": "", "scope_mode": "idea", "pid": 1})
        lease.append({"k": "turn_start", "turn_id": "t1", "scope": "idea"})
        lease.append({"k": "msg", "origin": "user", "turn_id": "t1", "message": {"role": "user", "content": "hi"}})
        session_log.claim_sid(idea_dir, other_sid)
        host = SessionHost(None, root=root, channel=_RecordingChannel(), log_dir=idea_dir)
        host.lease, host.sid, host.session_kind = lease, sid, "idea"
        try:
            res = idea_ops.graduate_host_to_episode(host, ep_dir, root=root)
            assert res["graduated"] is False and res["migrated"] is False
            # 宿主保持在 _idea，绝不在目标期写出无头 session.jsonl
            assert host.ep_dir is None
            assert host.log_dir == idea_dir
            assert host.session_kind == "idea"
            assert not (ep_dir / session_log.LOG_NAME).exists()
            host.lease.append({"k": "msg", "origin": "tool", "turn_id": "t1", "message": {"role": "tool", "tool_call_id": "c1", "content": "ok"}})
            recs = [json.loads(line) for line in (idea_dir / session_log.LOG_NAME).read_text(encoding="utf-8").splitlines() if line.strip()]
            assert recs and recs[0].get("k") == "session_start"
        finally:
            session_log.release_sid(idea_dir, other_sid)
            session_log.release_sid(idea_dir, sid)
            lease.close()

    def test_空白feedback拒批_单次审批记账含耗时_不跨转正回滚与更新出网可信集(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pipeline.agent.assembly import assemble_resident_prompt, trusted_texts_of_resident

        # 1) 纯空白 feedback 必须拒绝，不静默回落模型建议名
        with mock_llm_server([
            tool_call("create_episode", {"name": "2026-12-20-模型原名"}),
            {"role": "assistant", "content": "已取消建期。"},
        ]) as (url, _state):
            root = _repo(tmp_path / "w1", monkeypatch, url + "/v1")
            channel = _RecordingChannel(decision="approve", feedback="   ")
            idea_lease = session_log.acquire_idea_lease(root)
            host = SessionHost(None, root=root, channel=channel, log_dir=idea_lease.ep_dir)
            host.lease = idea_lease
            tracker = SessionContextTracker()
            tracker.resident_prompt = assemble_resident_prompt("idea", root=root).content
            tracker.active_scope = "idea"
            messages: list[dict[str, Any]] = []
            host.bind_main(messages)
            try:
                outcome = host.dispatch("建期", messages, None, "idea", None, root=root, tracker=tracker)
            finally:
                if host.sid and host.log_dir is not None:
                    session_log.release_sid(host.log_dir, host.sid)
                if host.lease is not None:
                    host.lease.close()
            assert outcome["stopped"] == "done"
            assert host.ep_dir is None
            assert not (root / "data" / "episodes" / "2026-12-20-模型原名").exists()

        # 2) 转正后 approvals.jsonl 单条记账带真实 latency_s、tracker 信任 creative 常驻层、且 _rollback 不跨转正回滚
        with mock_llm_server([
            tool_call("create_episode", {"name": "2026-12-20-单记账期"}),
            {"role": "assistant", "content": "建期完成。"},
        ]) as (url, _state):
            root = _repo(tmp_path / "w2", monkeypatch, url + "/v1")
            channel = _RecordingChannel(decision="approve", feedback="2026-12-20-单记账期")
            idea_lease = session_log.acquire_idea_lease(root)
            host = SessionHost(None, root=root, channel=channel, log_dir=idea_lease.ep_dir)
            host.lease = idea_lease
            tracker = SessionContextTracker()
            tracker.resident_prompt = assemble_resident_prompt("idea", root=root).content
            tracker.active_scope = "idea"
            messages2: list[dict[str, Any]] = []
            host.bind_main(messages2)
            try:
                session = host.session(persist=True, scope_mode="idea")
                outcome2 = session.run_turn("建期", messages=messages2, scope="idea", status=None, tracker=tracker, root=root)
                ep_dir = (root / "data" / "episodes" / "2026-12-20-单记账期").resolve()
                assert outcome2["stopped"] == "done"
                # approvals.jsonl 恰好一条且透传 latency_s=0.1
                lines = [
                    json.loads(line)
                    for line in (ep_dir / "_agent" / "approvals.jsonl").read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                assert len(lines) == 1 and lines[0]["tool"] == "create_episode" and lines[0]["decision_latency_s"] == pytest.approx(0.1)
                # tracker.trusted_doc_texts 已含 creative 常驻层正文
                creative_res = assemble_resident_prompt("creative", root=root)
                for txt in trusted_texts_of_resident(creative_res, root):
                    assert txt in tracker.trusted_doc_texts
                # 对已转正回合调用 _rollback 返回 False、不回退 tracker 且不写入 turn_rollback
                before_len = len(messages2)
                assert session._rollback(messages2, (0, SessionContextTracker()), tracker) is False
                assert len(messages2) == before_len and tracker.active_scope == "creative"
                raw_log = (ep_dir / session_log.LOG_NAME).read_text(encoding="utf-8")
                assert '"turn_rollback"' not in raw_log
                # _finish_turn 收到 rollback=True 时，跳过回滚后必须同步置 outcome["rollback"]=False
                fake_out: dict[str, Any] = {"stopped": "blocked", "rollback": True, "error": "blocked"}
                session._finish_turn((0, SessionContextTracker()), tracker, fake_out, messages2)
                assert fake_out["rollback"] is False
            finally:
                if host.sid and host.log_dir is not None:
                    session_log.release_sid(host.log_dir, host.sid)
                if host.lease is not None:
                    host.lease.close()

    def test_协议转正清scope_override且标题线程写新期目录(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading
        from pipeline.agent import protocol

        root = _repo(tmp_path, monkeypatch)
        idea_dir = root / "data" / session_log.IDEA_DIR
        ep_dir = root / "data" / "episodes" / "2026-12-20-标题落新期"
        idea_dir.mkdir(parents=True, exist_ok=True)
        ep_dir.mkdir(parents=True, exist_ok=True)

        gate_evt = threading.Event()
        entered_evt = threading.Event()

        def slow_gen(*_a, **_kw) -> str:
            entered_evt.set()
            gate_evt.wait(timeout=5)
            return "转正后的真实标题"

        monkeypatch.setattr(session_titles, "generate", slow_gen)
        host = SessionHost(None, root=root, channel=_RecordingChannel(), log_dir=idea_dir)
        host.sid = "1234567890abcdef"
        sent: list[dict[str, Any]] = []

        class _Writer:
            def send(self, f: dict[str, Any]) -> None:
                sent.append(f)

        slots: dict[str, Any] = {}
        protocol._maybe_title(host, _Writer(), slots, "聊聊猫", "好的", "done", "idea")  # type: ignore[arg-type]
        assert entered_evt.wait(timeout=3)
        # 在标题线程生成期间宿主原地转正到新期
        host.log_dir = ep_dir
        host.ep_dir = ep_dir
        gate_evt.set()
        slots["title_thread"].join(timeout=5)
        assert session_titles.load(ep_dir)["1234567890abcdef"]["title"] == "转正后的真实标题"
        assert "1234567890abcdef" not in session_titles.load(idea_dir)
        assert any(f.get("t") == "session_title" and f.get("title") == "转正后的真实标题" for f in sent)

    def test_终端转正后允许compact且activate_host退出释放presence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pipeline.agent import cli

        root = _repo(tmp_path, monkeypatch)
        ep_dir = root / "data" / "episodes" / "2026-12-20-终端收口"
        ep_dir.mkdir(parents=True, exist_ok=True)
        compacted: list[str] = []
        monkeypatch.setattr(cli, "run_compact_command", lambda m, t, e, s, root=None: compacted.append(s))

        with cli.activate_host(None, root=root, channel=_RecordingChannel()) as host:
            main_msgs: list[dict[str, Any]] = []
            host.bind_main(main_msgs)
            host.ep_dir = ep_dir
            host.log_dir = ep_dir
            host.sid = "fedcba9876543210"
            session_log.claim_sid(ep_dir, host.sid)
            assert session_log.sid_alive(ep_dir, host.sid)
            # 转正后的主会话允许 /compact，独立子消息仍禁止
            assert cli._handle_submode_slash("/compact", main_msgs, SessionContextTracker(), ep_dir, "creative", root=root)
            assert compacted == ["creative"]
            assert cli._handle_submode_slash("/compact", [], SessionContextTracker(), ep_dir, "creative", root=root)
            assert compacted == ["creative"]
        # 退出 activate_host 后 presence 已释放
        assert not session_log.sid_alive(ep_dir, "fedcba9876543210")

    def test_转正接管新期失败时绝不清空idea且自动删除目标半写日志(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = _repo(tmp_path, monkeypatch)
        idea_dir = root / "data" / session_log.IDEA_DIR
        ep_dir = root / "data" / "episodes" / "2026-12-20-split-guard"
        idea_dir.mkdir(parents=True, exist_ok=True)
        ep_dir.mkdir(parents=True, exist_ok=True)
        lease = session_log.EpisodeLease.acquire(idea_dir)
        sid = "1111111111111111"
        session_log.claim_sid(idea_dir, sid)
        lease.begin(sid, resumed_from_seq=0)
        lease.append({"k": "session_start", "schema": 1, "episode": "", "scope_mode": "idea", "pid": 1})
        lease.append({"k": "turn_start", "turn_id": "t1", "scope": "idea"})
        lease.append({"k": "msg", "origin": "user", "turn_id": "t1", "message": {"role": "user", "content": "hi"}})
        lease.append({"k": "msg", "origin": "assistant", "turn_id": "t1", "message": {
            "role": "assistant", "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "create_episode", "arguments": "{}"}}],
        }})
        host = SessionHost(None, root=root, channel=_RecordingChannel(), log_dir=idea_dir)
        host.lease, host.sid, host.session_kind = lease, sid, "idea"
        real_claim = session_log.claim_sid

        def fail_target_claim(d: Path | str, s: str) -> Path:
            if Path(d).resolve() == ep_dir.resolve():
                raise OSError("disk hiccup")
            return real_claim(d, s)

        monkeypatch.setattr(session_log, "claim_sid", fail_target_claim)
        try:
            res = idea_ops.graduate_host_to_episode(host, ep_dir, root=root)
            assert res["graduated"] is False and res["migrated"] is False
            assert host.ep_dir is None and host.log_dir == idea_dir and host.lease is lease
            assert not (ep_dir / session_log.LOG_NAME).exists()
            host.lease.append({"k": "msg", "origin": "tool", "turn_id": "t1", "message": {
                "role": "tool", "tool_call_id": "c1", "content": "ok",
            }})
            recs = [json.loads(l) for l in (idea_dir / session_log.LOG_NAME).read_text(encoding="utf-8").splitlines() if l.strip()]
            assert recs and recs[0].get("k") == "session_start"
        finally:
            session_log.release_sid(idea_dir, sid)
            lease.close()

    def test_批准建期但执行失败时仍消费审计事件不丢埋点(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pipeline.agent import status_card

        root = _repo(tmp_path, monkeypatch)
        (root / "data" / "episodes" / "2026-12-20-已存在期").mkdir(parents=True, exist_ok=True)
        audit_calls: list[tuple[Any, str, str, str, Any]] = []
        real_log = status_card.log_approval_decision

        def spy_log(ep: Any, tool: str, target: str, decision: str, **kw: Any) -> None:
            audit_calls.append((ep, tool, target, decision, kw.get("latency_s")))
            real_log(ep, tool, target, decision, **kw)

        monkeypatch.setattr(status_card, "log_approval_decision", spy_log)
        with mock_llm_server([
            tool_call("create_episode", {"name": "2026-12-20-不冲突建议名"}),
            {"role": "assistant", "content": "目录已存在，请换个期名。"},
        ]) as (url, _state):
            root = _repo(tmp_path / "fail_audit", monkeypatch, url + "/v1")
            (root / "data" / "episodes" / "2026-12-20-已存在期").mkdir(parents=True, exist_ok=True)
            # 人在审批卡上把期名改成已存在的期名，导致 tool_create_episode 报 ValueError
            chan = _RecordingChannel(decision="approve", feedback="2026-12-20-已存在期")
            idea_lease = session_log.acquire_idea_lease(root)
            host = SessionHost(None, root=root, channel=chan, log_dir=idea_lease.ep_dir)
            host.lease = idea_lease
            tracker = SessionContextTracker()
            tracker.resident_prompt = assemble_resident_prompt("idea", root=root).content
            tracker.active_scope = "idea"
            messages: list[dict[str, Any]] = []
            host.bind_main(messages)
            try:
                session = host.session(persist=True, scope_mode="idea")
                outcome = session.run_turn("建期", messages=messages, scope="idea", status=None, tracker=tracker, root=root)
                assert outcome["stopped"] == "done"
                assert host.ep_dir is None
                assert session._pending_create_approval is None
                create_audits = [c for c in audit_calls if c[1] == "create_episode"]
                assert len(create_audits) == 1
                assert create_audits[0][0] is None and create_audits[0][2] == "2026-12-20-已存在期"
                assert create_audits[0][3] == "y" and create_audits[0][4] == pytest.approx(0.1)
            finally:
                if host.sid and host.log_dir is not None:
                    session_log.release_sid(host.log_dir, host.sid)
                if host.lease is not None:
                    host.lease.close()


def idea_ops_live_empty(d: Path) -> bool:
    live = d / "_agent" / "live"
    if not live.is_dir():
        return True
    return not any(session_log.sid_alive(d, p.stem) for p in live.glob("*.pid"))
