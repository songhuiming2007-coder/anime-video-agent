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
from pipeline.agent import session_log, session_titles, model_switch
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

                # 第二回合：不再受限于 idea，read_status 直接作用在新期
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

            ep_dir = root / "data" / "episodes" / final_name
            assert (ep_dir / "01-topic.md").is_file()
            assert (ep_dir / session_log.LOG_NAME).is_file()
            assert (idea_dir / session_log.LOG_NAME).read_bytes() == b""
            assert session_titles.load(ep_dir)[sid_pre]["title"] == "尼古喵喵选题"
            ov, warn = model_switch.load(ep_dir, sid_pre)
            assert warn is None and ov.reasoning_effort == "high"
            # 退出后两处均无残留活锁
            assert idea_ops_live_empty(idea_dir) and idea_ops_live_empty(ep_dir)


def idea_ops_live_empty(d: Path) -> bool:
    live = d / "_agent" / "live"
    if not live.is_dir():
        return True
    return not any(session_log.sid_alive(d, p.stem) for p in live.glob("*.pid"))
