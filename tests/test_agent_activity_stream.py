"""Phase 3：统一运行态事件流 `t: "activity"`（8 态精确键集 + 并发工具活集合 + step 单调对齐）测试。"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from pipeline.agent import llm as llm_mod
from pipeline.agent import protocol as proto_mod
from pipeline.agent.tools import ToolContext
from tests.test_agent_loop import ROOT_URL, build_control, patch_execute
from tests.test_agent_tools import make_agent_root

CFG = llm_mod.LLMConfig(base_url=ROOT_URL, model="mock-model", api_key="sk-test")

BASE_ACTIVITY_KEYS = {"t", "turn_id", "phase", "step", "since_ms"}
PHASE_EXTRA_KEYS: dict[str, set[str]] = {
    "requesting": {"payload_bytes", "est_tokens", "model", "effort", "timeout_s"},
    "thinking": {"has_stream"},
    "streaming": set(),
    "tools": {"active"},
    "retrying": {"attempt", "max_attempts", "delay_s", "reason", "action"},
    "compacting": {"reason"},
    "awaiting_human": {"request_id", "kind", "tool"},
    "wrapup": {"reason"},
}


def test_build_activity_frame_strict_key_whitelist_for_all_8_phases() -> None:
    samples: list[dict[str, Any]] = [
        {
            "phase": "requesting",
            "step": 1,
            "payload_bytes": 12345,
            "est_tokens": 5000,
            "model": "gemini-4-neon",
            "effort": "high",
            "timeout_s": 300,
            "stray_key": "must_drop",
        },
        {"phase": "thinking", "step": 1, "has_stream": True, "extra": 1},
        {"phase": "streaming", "step": 1, "extra": 2},
        {
            "phase": "tools",
            "step": 1,
            "active": [{"index": 0, "name": "web_fetch", "summary": "https://a", "started_ms": 1000, "bogus": 1}],
        },
        {
            "phase": "retrying",
            "step": 2,
            "attempt": 1,
            "max_attempts": 3,
            "delay_s": 2.0,
            "reason": "timeout",
            "action": "aged_retry",
        },
        {"phase": "compacting", "step": 0, "reason": "manual"},
        {"phase": "awaiting_human", "step": 2, "request_id": "req1", "kind": "tool_call", "tool": "bash"},
        {"phase": "wrapup", "step": 3, "reason": "error"},
    ]
    for s in samples:
        frame = proto_mod._build_activity_frame(s, "turn-x")
        assert frame is not None
        phase = s["phase"]
        assert set(frame.keys()) == BASE_ACTIVITY_KEYS | PHASE_EXTRA_KEYS[phase], phase
        assert frame["turn_id"] == "turn-x"
        if phase == "tools":
            assert set(frame["active"][0].keys()) == {"index", "name", "summary", "started_ms"}
    assert proto_mod._build_activity_frame({"phase": "unknown_phase"}, "turn-x") is None


def test_parallel_tools_activity_tracks_live_active_set_when_last_finishes_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """并发 3 个只读工具中，第 3 个（index=2）最先结束、前 2 个仍在执行时，activity 必须持续维持 tools 态并准确列举剩余工具。"""
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    gate_slow = threading.Event()
    fast_done = threading.Event()

    def fake_exec(name: str, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        u = str(args.get("url", ""))
        if u.endswith("/2"):
            fast_done.set()
            return {"ok": True, "result": {"text": "fast"}}
        # 等待第 3 个先结束后再放行前 2 个
        gate_slow.wait(timeout=3.0)
        return {"ok": True, "result": {"text": "slow"}}

    patch_execute(monkeypatch, fake_exec)

    calls = [
        {"id": f"c{i}", "type": "function", "function": {"name": "web_fetch", "arguments": json.dumps({"url": f"https://example.org/{i}"})}}
        for i in range(3)
    ]
    replies = iter([
        {"role": "assistant", "content": None, "tool_calls": calls},
        {"role": "assistant", "content": "done"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", lambda msgs, tools=None, **kw: next(replies))

    activities: list[dict[str, Any]] = []

    def on_act(ev: dict[str, Any]) -> None:
        activities.append(ev)
        # 一旦观察到 fast 工具（index=2）从 active 消失且仍有 2 个活跃工具，立即放行慢工具
        if ev["phase"] == "tools":
            idxs = [item["index"] for item in ev["active"]]
            if idxs == [0, 1]:
                gate_slow.set()

    convo: list[dict[str, Any]] = [{"role": "system", "content": "S"}, {"role": "user", "content": "并发抓 3 页"}]
    ctrl = build_control(convo)
    ctrl.on_activity = on_act
    out = llm_mod.run_tool_loop(
        convo,
        ctx=ToolContext(scope="creative", root=root),
        config=CFG,
        control=ctrl,
    )
    assert out["stopped"] == "done"

    tool_events = [e for e in activities if e["phase"] == "tools"]
    assert len(tool_events) >= 2
    assert [item["index"] for item in tool_events[0]["active"]] == [0, 1, 2]
    assert [item["index"] for item in tool_events[1]["active"]] == [0, 1], "第 3 个先结束时，activity 必须维持 tools 态并准确报告剩余 [0, 1]"


def test_activity_transitions_for_thinking_streaming_retry_and_wrapup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    sleeps: list[float] = []
    monkeypatch.setattr(llm_mod, "_sleep", sleeps.append)

    step = 0

    def fake_chat(msgs, tools=None, **kw):
        nonlocal step
        step += 1
        if step == 1:
            raise llm_mod.LLMError("LLM HTTP 503: busy", retryable=True, status_code=503)
        if step == 2:
            llm_mod._emit_thinking_delta("先推理")
            llm_mod._emit_thinking_delta("再验证")
            llm_mod._emit_text_delta("答案")
            llm_mod._emit_text_delta("如下")
            return {
                "role": "assistant",
                "content": "答案如下",
                "reasoning_content": "先推理再验证",
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "read_artifact", "arguments": '{"path":"a.md"}'}}
                ],
            }
        if step == 3:
            raise llm_mod.LLMError("LLM HTTP 400: bad", retryable=False, status_code=400)
        # step 4: wrapup
        return {"role": "assistant", "content": "收尾答复"}

    patch_execute(monkeypatch, lambda n, a, c: {"ok": True, "result": {"text": "ok"}})
    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)

    activities: list[dict[str, Any]] = []
    convo: list[dict[str, Any]] = [{"role": "system", "content": "S"}, {"role": "user", "content": "测试状态机"}]
    ctrl = build_control(convo)
    ctrl.on_activity = activities.append

    out = llm_mod.run_tool_loop(
        convo,
        ctx=ToolContext(scope="creative", root=root),
        config=CFG,
        control=ctrl,
    )
    assert out["stopped"] == "error" and out["wrapup"] == "ok"

    phases = [(e["phase"], e["step"]) for e in activities]
    assert ("requesting", 1) in phases
    assert ("retrying", 1) in phases
    assert ("thinking", 1) in phases
    assert ("streaming", 1) in phases
    assert ("tools", 1) in phases
    assert ("requesting", 2) in phases
    # P1-1：失败步进入 wrapup 必须推进独立 step（3），不与失败的第 2 步撞块
    assert ("wrapup", 3) in phases
    assert out["final_step"] == 3

    # thinking / streaming 每个 step 只在状态切换时发一次，不按 chunk 刷屏
    assert phases.count(("thinking", 1)) == 1
    assert phases.count(("streaming", 1)) == 1
    retry_ev = next(e for e in activities if e["phase"] == "retrying")
    assert retry_ev["attempt"] == 1 and retry_ev["max_attempts"] == 3 and retry_ev["action"] == "same_payload"
    think_ev = next(e for e in activities if e["phase"] == "thinking")
    assert think_ev["has_stream"] is True
    wrapup_ev = next(e for e in activities if e["phase"] == "wrapup")
    assert wrapup_ev["reason"] == "error"


def test_failed_step_wrapup_discards_stale_buffer_and_advances_step() -> None:
    """P1-1：失败步进入 wrapup 时，AgentSession 必须清空未刷出缓冲并切换到独立 step。"""
    from pipeline.agent import session as session_mod

    shown: list[tuple[str, dict[str, Any]]] = []

    class DummyChannel:
        def show(self, kind: str, payload: dict[str, Any]) -> None:
            shown.append((kind, dict(payload)))

    s = session_mod.AgentSession.__new__(session_mod.AgentSession)
    s.channel = DummyChannel()
    s._turn_id = "t1"
    s._current_step = 2
    s._root = None
    s._think_buf, s._think_buf_chars, s._think_last_flush = [], 0, 0.0
    s._stream_buf, s._stream_buf_chars, s._stream_last_flush = [], 0, 0.0

    s._on_thinking_delta("t-part1")
    s._on_thinking_delta("t-STALE")
    s._on_text_delta("s-part1")
    s._on_text_delta("s-STALE")
    s._on_activity({"phase": "wrapup", "step": 3, "since_ms": 1, "reason": "interrupted"})
    assert s._current_step == 3
    s._on_text_delta("Wrapup\n")

    deltas = [p for k, p in shown if k == "assistant_delta"]
    assert not any("s-STALE" in d["text"] for d in deltas)
    assert deltas[-1]["step"] == 3 and deltas[-1]["text"] == "Wrapup\n"


def test_activity_frame_filters_non_finite_floats_and_none_channel_safe() -> None:
    """P1-7：_build_activity_frame 拦截 NaN/Inf 防写出非法 JSON；channel=None 下熔断/护栏/重试回调零崩溃。"""
    from pipeline.agent import protocol as proto_mod
    from pipeline.agent import session as session_mod

    for bad in (float("nan"), float("inf"), float("-inf")):
        f_req = proto_mod._build_activity_frame({"phase": "requesting", "timeout_s": bad}, "t1")
        assert f_req is not None and f_req["timeout_s"] is None
        assert "NaN" not in proto_mod._dump(f_req).decode("utf-8")
        assert "Infinity" not in proto_mod._dump(f_req).decode("utf-8")

        f_ret = proto_mod._build_activity_frame({"phase": "retrying", "delay_s": bad}, "t1")
        assert f_ret is not None and f_ret["delay_s"] == 0.0
        assert "NaN" not in proto_mod._dump(f_ret).decode("utf-8")

    s = session_mod.AgentSession.__new__(session_mod.AgentSession)
    s.channel = None
    s._root = None
    s._think_buf, s._think_buf_chars, s._think_last_flush = ["a"], 1, 1.0
    s._stream_buf, s._stream_buf_chars, s._stream_last_flush = ["b"], 1, 1.0
    s._on_thoughts_degraded("降级")
    s._on_context_guard("护栏")
    s._on_llm_retry(1, 3, 2.0, "timeout")
    assert s._think_buf == [] and s._stream_buf == []
