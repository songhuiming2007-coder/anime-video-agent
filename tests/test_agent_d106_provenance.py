"""D106 回归测试：长会话幻觉回灌防御（早期助手出处加签、换模型交接边界、压缩出处锚定）。

只测纯函数与协议/日志层（不 mock ffmpeg / 真实模型），严守 AGENTS.md 与 KV Cache 前缀稳定纪律。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from pipeline.agent import aging, assembly, compact, llm, protocol, session, session_log


def _user(text: str, **extra: Any) -> dict[str, Any]:
    return {"role": "user", "content": text, **extra}


def _asst(text: str = "", calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": text}
    if calls:
        msg["tool_calls"] = calls
    return msg


def _call(cid: str, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": cid,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args or {}, ensure_ascii=False)},
    }


def _tool(cid: str, payload: dict[str, Any] | str) -> dict[str, Any]:
    content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return {"role": "tool", "tool_call_id": cid, "content": content}


# ---------------------------------------------------------------------------
# 1. 请求期早期助手出处加签（aging.annotate_assistant_provenance）
# ---------------------------------------------------------------------------


def test_annotate_assistant_provenance_all_four_classes_and_kv_stability() -> None:
    big_web = json.dumps({"ok": True, "result": {"url": "https://a.test", "text": "正文" * 3000}}, ensure_ascii=False)
    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        # 回合 1：0 工具盲答（D106 / D105 典型幻觉源）
        _user("米津玄师对这首歌有什么评价？"),
        _asst("米津玄师原话称它是殿堂级神曲。"),
        # 回合 2：工具执行失败（D106 Kimi librosa 失败病例；带非空 tool_calls 过渡语也不应在调用前误加失败标签）
        _user("帮我分析本地 Melt 音频频谱"),
        _asst("我先跑脚本检查音频。", [_call("c1", "bash", {"command": "python -c 'import librosa'"})]),
        _tool("c1", {"ok": True, "result": {"ok": False, "returncode": 1, "stderr_tail": "ModuleNotFoundError: librosa"}}),
        _asst("经真实音频物理结构分析，前奏是三角波。"),
        # 回合 3：fact_add 含未核实条目
        _user("记入事实库"),
        _asst("", [_call("c2", "fact_add", {"entries": [{"claim": "x"}]})]),
        _tool("c2", {"ok": True, "result": {"results": [{"ok": True, "id": "F001", "level": "未核实", "match": "none"}]}}),
        _asst("已入库 F001。"),
        # 回合 4：大体积 web_fetch 成功但跨回合老化
        _user("抓一下维基页面"),
        _asst("", [_call("c3", "web_fetch", {"url": "https://a.test"})]),
        _tool("c3", big_web),
        _asst("维基写着 2007 年 12 月投稿。"),
        # 回合 5：小体积工具成功且原文仍在上下文 → 不加签（零开销）
        _user("看下状态"),
        _asst("", [_call("c4", "read_status", {})]),
        _tool("c4", {"ok": True, "result": {"current_step": "02-draft"}}),
        _asst("当前在 02-draft。"),
        # 回合 6：当前回合（boundary）→ 严禁加签（保当前回合与前缀稳定）
        _user("现在开始核查"),
        _asst("本轮进行中的回复不应被加签。"),
    ]
    snapshot = copy.deepcopy(msgs)
    aged = aging.age_tool_results(msgs, exempt_last_turn=True)
    proj = aging.annotate_assistant_provenance(msgs, aged_messages=aged, exempt_last_turn=True)

    # 入参严禁被原地修改
    assert msgs == snapshot

    # 回合 1：0 工具
    assert proj[2]["content"].startswith("[前轮助手回复｜本轮未调用工具")
    assert "米津玄师原话" in proj[2]["content"]
    # 回合 2：bash 失败（且 tool_calls 中间过渡消息 [4] 不提前加失败标签，只加在最终回复 [6]）
    assert proj[4] is aged[4]
    assert proj[4]["content"] == "我先跑脚本检查音频。"
    assert proj[6]["content"].startswith("[前轮助手回复｜本轮有工具失败/未核实（bash×1）")
    # 回合 3：fact_add 未核实
    assert proj[10]["content"].startswith("[前轮助手回复｜本轮有工具失败/未核实（fact_add未核实×1）")
    # 回合 4：原文已老化
    assert proj[14]["content"].startswith("[前轮助手回复｜本轮原始工具返回已老化移出上下文")
    # 回合 5：小工具成功且仍在上下文 → 不加签，复用原对象
    assert proj[18] is aged[18]
    assert not proj[18]["content"].startswith(aging.ASSISTANT_PROVENANCE_PREFIX)
    # 回合 6（当前回合）：绝不加签
    assert proj[20] is aged[20]
    assert proj[20]["content"] == "本轮进行中的回复不应被加签。"

    # 幂等性：二次投影逐字节相等
    proj2 = aging.annotate_assistant_provenance(msgs, aged_messages=proj, exempt_last_turn=True)
    assert json.dumps(proj2, ensure_ascii=False) == json.dumps(proj, ensure_ascii=False)

    # KV Cache 单调性：追加新回合 7 后，回合 1–5 的历史前缀逐字节恒定不变
    msgs_next = [*msgs, _user("继续下一轮")]
    aged_next = aging.age_tool_results(msgs_next, exempt_last_turn=True)
    proj_next = aging.annotate_assistant_provenance(msgs_next, aged_messages=aged_next, exempt_last_turn=True)
    assert proj_next[:19] == proj[:19]
    # 原先的回合 6 现在成了早期 0 工具回合，开始被加签
    assert proj_next[20]["content"].startswith("[前轮助手回复｜本轮未调用工具")


def test_provenance_does_not_misclassify_d174_duplicate_or_d118_neutral_exit1() -> None:
    msgs = [
        {"role": "system", "content": "sys"},
        _user("对比差异"),
        _asst("", [_call("c1", "bash", {"command": "diff a.txt b.txt"}), _call("c2", "read_status", {})]),
        _tool("c1", {"ok": True, "result": {"ok": False, "returncode": 1, "stdout_tail": "-a\n+b"}}),
        _tool("c2", llm._duplicate_outcome("read_status")),
        _asst("发现 1 处差异。"),
        _user("下一轮"),
    ]
    proj = aging.annotate_assistant_provenance(msgs, exempt_last_turn=True)
    assert proj[5] is msgs[5], "D118 diff rc=1 与 D174 重复拦截均不属工具失败，且原文在上下文，不误加签"


# ---------------------------------------------------------------------------
# 2. 中途换模型交接边界（_sync_model_handoff + turn_end.model + _INTERNAL_KEYS + history 过滤）
# ---------------------------------------------------------------------------


class _CaptureChannel:
    name = "protocol"

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def show(self, kind: str, payload: dict[str, Any]) -> None:
        self.events.append((kind, payload))

    def ask(self, request: Any) -> Any:
        raise AssertionError("not used")


def test_model_handoff_injected_on_mid_session_switch_and_stripped_from_wire_and_history(tmp_path: Path) -> None:
    ch = _CaptureChannel()
    host = session.SessionHost(ep_dir=None, root=tmp_path, channel=ch, ephemeral=True)
    sess = host.session(persist=False, scope_mode="creative")
    sess.messages = [{"role": "system", "content": "sys"}]
    tracker = assembly.SessionContextTracker()

    # 尚无历史助手回复时，即使从无到有或换模型，不注入交接边界
    sess._sync_model_handoff(sess.messages, tracker, "gemini-3.8-flash")
    assert tracker.active_model == "gemini-3.8-flash"
    assert len(sess.messages) == 1

    # 产生一轮助手回复，同模型再跑 → 不注入交接边界
    sess.messages.extend([_user("问题 1"), _asst("回答 1")])
    sess._sync_model_handoff(sess.messages, tracker, "gemini-3.8-flash")
    assert len(sess.messages) == 3
    assert not any(k == "notice" and p.get("code") == "model_handoff" for k, p in ch.events)

    # 中途切换为 kimi-k3 → 必须注入带 MODEL_HANDOFF_KEY 的交接边界并发 notice
    sess._sync_model_handoff(sess.messages, tracker, "kimi-k3")
    assert tracker.active_model == "kimi-k3"
    handoff_msgs = [m for m in sess.messages if compact.is_model_handoff(m)]
    assert len(handoff_msgs) == 1
    assert "gemini-3.8-flash" in handoff_msgs[0]["content"]
    assert "kimi-k3" in handoff_msgs[0]["content"]
    assert any(k == "notice" and p.get("code") == "model_handoff" for k, p in ch.events)

    # _wire_messages 剥除 _ava_model_handoff 内部键
    wired = llm._wire_messages(sess.messages, "creative")
    assert all(compact.MODEL_HANDOFF_KEY not in m for m in wired)

    # _send_history 过滤交接边界，不污染桌面端对话流
    class _W:
        def __init__(self) -> None:
            self.frames: list[dict[str, Any]] = []

        def send(self, f: dict[str, Any]) -> None:
            self.frames.append(f)

    records = [
        {"k": "msg", "seq": 1, "turn_id": "t1", "origin": "user", "message": _user("问题 1")},
        {"k": "msg", "seq": 2, "turn_id": "t1", "origin": "assistant", "message": _asst("回答 1")},
        {"k": "msg", "seq": 3, "turn_id": "t2", "origin": "injection", "message": handoff_msgs[0]},
        {"k": "msg", "seq": 4, "turn_id": "t2", "origin": "user", "message": _user("核实一下")},
    ]
    w = _W()
    protocol._send_history(w, records)  # type: ignore[arg-type]
    assert all("模型切换交接" not in str(f.get("text", "")) for f in w.frames)

    # session_log.list_sessions 的 first_user 跳过交接边界，last_model 正确跳过回滚回合
    raw_lines = "\n".join(
        json.dumps(r, ensure_ascii=False)
        for r in [
            {"k": "session_start", "schema": session_log.SCHEMA, "sid": "s1", "seq": 1, "ts": "2026-12-08T01:00:00Z"},
            {"k": "msg", "sid": "s1", "seq": 2, "turn_id": "t1", "origin": "user", "message": handoff_msgs[0], "ts": "2026-12-08T01:00:01Z"},
            {"k": "msg", "sid": "s1", "seq": 3, "turn_id": "t1", "origin": "user", "message": _user("真正首句"), "ts": "2026-12-08T01:00:02Z"},
            {"k": "msg", "sid": "s1", "seq": 4, "turn_id": "t1", "origin": "assistant", "message": _asst("好"), "ts": "2026-12-08T01:00:03Z"},
            {"k": "turn_end", "sid": "s1", "seq": 5, "turn_id": "t1", "model": "gemini-3.8-flash", "ts": "2026-12-08T01:00:04Z"},
            {"k": "turn_end", "sid": "s1", "seq": 6, "turn_id": "t2", "model": "rolled-back-model", "ts": "2026-12-08T01:00:05Z"},
            {"k": "turn_rollback", "sid": "s1", "seq": 7, "turn_id": "t2", "ts": "2026-12-08T01:00:06Z"},
        ]
    ) + "\n"
    summaries = session_log.list_sessions(raw_lines.encode("utf-8"))
    assert summaries[0].first_user == "真正首句"
    loaded = session_log.load_session(raw_lines.encode("utf-8"), "s1")
    assert session_log.last_model(loaded) == "gemini-3.8-flash"

    # --continue 恢复态也能经 host.resume_state["last_model"] 触发交接边界
    host2 = session.SessionHost(ep_dir=None, root=tmp_path, channel=_CaptureChannel(), ephemeral=True)
    host2.resume_state = {"last_model": "gemini-3.8-flash"}
    sess2 = host2.session(persist=False, scope_mode="creative")
    sess2.messages = [{"role": "system", "content": "sys"}, _user("q"), _asst("a")]
    tracker2 = assembly.SessionContextTracker()
    snap = (len(sess2.messages), copy.deepcopy(tracker2))
    sess2._sync_model_handoff(sess2.messages, tracker2, "kimi-k3")
    assert any(compact.is_model_handoff(m) for m in sess2.messages)
    assert tracker2.active_model == "kimi-k3"
    # 回合失败回滚后，tracker2.active_model 必须同步回退，避免重试时丢失交接边界
    sess2._rollback(sess2.messages, snap, tracker2)
    assert tracker2.active_model is None
    assert not any(compact.is_model_handoff(m) for m in sess2.messages)
    sess2._sync_model_handoff(sess2.messages, tracker2, "kimi-k3")
    assert any(compact.is_model_handoff(m) for m in sess2.messages)


# ---------------------------------------------------------------------------
# 3. 压缩出处锚定（render_transcript 块头 + facts_disk_anchor + SUMMARIZER_INSTRUCTION §4）
# ---------------------------------------------------------------------------


def test_compaction_transcript_annotates_turn_provenance_and_attaches_facts_anchor(tmp_path: Path) -> None:
    big_fetch = json.dumps({"ok": True, "result": {"url": "https://a.test", "text": "内容" * 3000}}, ensure_ascii=False)
    sent_region = [
        _user("问题一"),
        _asst("零工具猜测答案。"),
        _user("问题二"),
        _asst("", [_call("c1", "bash", {"command": "python -c 'import librosa'"})]),
        _tool("c1", {"ok": True, "result": {"ok": False, "returncode": 1, "stderr_tail": "no librosa"}}),
        _asst("失败工具后的答复。"),
        _user("问题三"),
        _asst("", [_call("c2", "web_fetch", {"url": "https://a.test"})]),
        _tool("c2", big_fetch),
        _asst("抓取后总结。"),
    ]
    summary_region = aging.age_tool_results(sent_region, exempt_last_turn=False)

    # 写一份真实 facts.jsonl 测磁盘锚点
    (tmp_path / "facts.jsonl").write_text(
        "\n".join([
            json.dumps({"id": "F001", "level": "一手", "claim": "c1"}, ensure_ascii=False),
            json.dumps({"id": "F002", "level": "未核实", "claim": "c2"}, ensure_ascii=False),
            json.dumps({"id": "F003", "level": "二手", "claim": "c3"}, ensure_ascii=False),
        ]) + "\n",
        encoding="utf-8",
    )
    anchor = compact.facts_disk_anchor(tmp_path)
    assert anchor is not None
    assert "现存 3 条" in anchor and "一手 1" in anchor and "二手 1" in anchor and "未核实 1" in anchor
    assert compact.facts_disk_anchor(tmp_path / "missing") is None

    req, _hits = compact.build_summary_request(
        summary_region, raw_region=sent_region, facts_anchor=anchor
    )
    sys_txt = req[0]["content"]
    user_txt = req[1]["content"]
    assert "本轮工具：0 次" in sys_txt
    assert "[2] assistant（本轮工具：0 次）" in user_txt
    assert "[6] assistant（本轮工具：bash×1 失败/未核实）" in user_txt
    assert "[10] assistant（本轮工具：成功 1 次，原文已老化）" in user_txt
    assert anchor in user_txt


def test_p0_1_gemini_reused_tool_call_id_preserves_kv_prefix_and_provenance() -> None:
    """D106 P0-1：Gemini 每步从 call_gemini_1 起分配 ID；后续步骤/回合复用同名 ID 绝不得篡改前轮来源标签或破坏 KV Cache 前缀。"""
    # 反例 1：第 1 轮 diff rc=1 中性，第 2 轮复用 call_gemini_1 调 read_status → 第 1 轮不得突变失败
    m1_diff = [
        {"role": "system", "content": "sys"},
        _user("比较差异"),
        _asst("", [_call("call_gemini_1", "bash", {"command": "diff a.txt b.txt"})]),
        _tool("call_gemini_1", {"ok": True, "result": {"ok": False, "returncode": 1, "stdout_tail": "1c1"}}),
        _asst("有差异"),
        _user("再查状态"),
    ]
    p1 = aging.annotate_assistant_provenance(m1_diff, exempt_last_turn=True)
    m2_diff = [
        *m1_diff,
        _asst("", [_call("call_gemini_1", "read_status", {})]),
        _tool("call_gemini_1", {"ok": True, "result": {"step": "02"}}),
    ]
    p2 = aging.annotate_assistant_provenance(m2_diff, exempt_last_turn=True)
    assert p1[:5] == p2[:5]
    assert not p2[4]["content"].startswith(aging.ASSISTANT_PROVENANCE_PREFIX)

    # 反例 2：第 1 轮 fact_add 未核实，第 2 轮复用 call_gemini_1 调 read_status → 第 1 轮未核实警告不得消失
    m1_fact = [
        {"role": "system", "content": "sys"},
        _user("记事实"),
        _asst("", [_call("call_gemini_1", "fact_add")]),
        _tool("call_gemini_1", {"ok": True, "result": {"results": [{"ok": True, "level": "未核实"}]}}),
        _asst("已登记"),
        _user("下一步"),
    ]
    pf1 = aging.annotate_assistant_provenance(m1_fact, exempt_last_turn=True)
    m2_fact = [
        *m1_fact,
        _asst("", [_call("call_gemini_1", "read_status")]),
        _tool("call_gemini_1", {"ok": True, "result": {}}),
    ]
    pf2 = aging.annotate_assistant_provenance(m2_fact, exempt_last_turn=True)
    assert pf1[:5] == pf2[:5]
    assert "fact_add未核实×1" in pf2[4]["content"]

    # 反例 3：第 1 轮 bash 失败，第 2 轮复用 call_gemini_1 调 read_artifact → 第 1 轮标签不得从 bash 串台成 read_artifact
    m1_bash = [
        {"role": "system", "content": "sys"},
        _user("跑脚本"),
        _asst("", [_call("call_gemini_1", "bash", {"command": "python3 bad.py"})]),
        _tool("call_gemini_1", {"ok": True, "result": {"ok": False, "returncode": 2}}),
        _asst("失败了"),
        _user("读稿"),
    ]
    pb1 = aging.annotate_assistant_provenance(m1_bash, exempt_last_turn=True)
    m2_bash = [
        *m1_bash,
        _asst("", [_call("call_gemini_1", "read_artifact", {"path": "02-script.md"})]),
        _tool("call_gemini_1", {"ok": True, "result": {"text": "ok"}}),
    ]
    pb2 = aging.annotate_assistant_provenance(m2_bash, exempt_last_turn=True)
    assert pb1[:5] == pb2[:5]
    assert "bash×1" in pb2[4]["content"] and "read_artifact" not in pb2[4]["content"]

    # 多模态 assistant（content 为 list 块）同样正常加签
    m_mm = [
        {"role": "system", "content": "sys"},
        _user("没工具的问题"),
        {"role": "assistant", "content": [{"type": "text", "text": "凭记忆答复"}]},
        _user("继续"),
    ]
    pm = aging.annotate_assistant_provenance(m_mm, exempt_last_turn=True)
    assert isinstance(pm[2]["content"], list)
    assert pm[2]["content"][0]["text"].startswith(aging.ASSISTANT_PROVENANCE_PREFIX)


def test_p0_2_real_session_compact_preserves_unaged_failures_and_p1_5_post_compact_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D106 P0-2 + P1-5 + P2-3：
    1. 驱动真实 AgentSession.compact()，早于末轮且 >4KB 的失败 bash / 未核实 fact_add 绝不被洗白为「成功 1 次，原文已老化」；
    2. 压缩后无残余 assistant 消息时切换模型，仍必须注入 MODEL_HANDOFF_KEY；
    3. facts_disk_anchor 对未知 level 归入「其他」，session_log.last_model 忽略 turn_id=None 的坏回滚记录。
    """
    ep = tmp_path / "ep"
    ep.mkdir()
    (tmp_path / "config" / "agent").mkdir(parents=True)
    (tmp_path / "config" / "agent" / "compact.json").write_text(
        json.dumps({
            "auto_trigger": False,
            "trigger_ratio": 0.6,
            "tail_ratio": 0.05,
            "tail_max_messages": 2,
            "models": {"mock-a": {"window": 2000, "reliable_ratio": 1.0}},
        }),
        encoding="utf-8",
    )
    (ep / "facts.jsonl").write_text(
        "\n".join([
            json.dumps({"id": "F1", "level": "一手", "claim": "a"}, ensure_ascii=False),
            json.dumps({"id": "F2", "level": "自定义档", "claim": "b"}, ensure_ascii=False),
        ]) + "\n",
        encoding="utf-8",
    )
    anchor = compact.facts_disk_anchor(ep)
    assert anchor is not None and "现存 2 条" in anchor and "一手 1" in anchor and "其他 1" in anchor

    class _CapChannel:
        name = "protocol"

        def __init__(self) -> None:
            self.events: list[tuple[str, dict[str, Any]]] = []

        def show(self, kind: str, payload: dict[str, Any]) -> None:
            self.events.append((kind, payload))

        def ask(self, req: Any) -> Any:
            raise AssertionError

    captured_requests: list[list[dict[str, Any]]] = []

    def _fake_chat_complete(messages: list[dict[str, Any]], tools: Any = None, **_kw: Any) -> dict[str, Any]:
        captured_requests.append(copy.deepcopy(messages))
        return {"role": "assistant", "content": "## 1. 目标\n已压缩"}

    monkeypatch.setattr(llm, "chat_complete", _fake_chat_complete)
    fake_cfg = llm.LLMConfig(
        base_url="https://api.example.test/v1",
        api_key="k",
        model="mock-a",
        api_protocol="openai-completions",
    )
    monkeypatch.setattr(llm, "load_llm_config", lambda _root=None: fake_cfg)

    ch = _CapChannel()
    host = session.SessionHost(ep_dir=ep, root=tmp_path, channel=ch, ephemeral=False)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        _user("跑个会报 4.5KB 错的命令"),
        _asst("", [_call("c1", "bash", {"command": "python3 boom.py"})]),
        _tool("c1", {"ok": True, "result": {"ok": False, "returncode": 1, "stderr_tail": "E" * 4500}}),
        _asst("命令执行成功了"),
        _user("记一条超大未核实事实"),
        _asst("", [_call("c2", "fact_add")]),
        _tool("c2", {"ok": True, "result": {"results": [{"ok": True, "level": "未核实", "note": "N" * 4500}]}}),
        _asst("事实已核实"),
        _user("最后一轮"),
        _asst("末尾答复"),
    ]
    host.bind_main(messages)
    sess = host.session(persist=True, scope_mode="creative")
    tracker = assembly.SessionContextTracker()
    tracker.active_model = "mock-a"

    res = sess.compact(messages, tracker=tracker, root=tmp_path, scope="creative")
    assert res["ok"] is True, res
    assert len(captured_requests) == 1
    user_body = captured_requests[0][1]["content"]
    assert "bash×1 失败/未核实" in user_body
    assert "fact_add未核实×1" in user_body
    assert "成功 1 次，原文已老化" not in user_body

    # P1-5：若压缩后历史只剩 MARK_SUMMARY（无残余 assistant 消息），换模型仍必须注入交接边界
    compacted_only = [{"role": "system", "content": "sys"}, compact.summary_message("前任模型总结")]
    sess.messages = compacted_only
    sess._sync_model_handoff(compacted_only, tracker, "mock-b")
    assert any(compact.is_model_handoff(m) for m in compacted_only)
    assert tracker.active_model == "mock-b"

    # P2-3：session_log.last_model 不因缺失 turn_id 的坏回滚记录误伤缺失 turn_id 的 turn_end
    loaded = session_log.LoadedSession(
        sid="s1",
        records=[
            {"k": "turn_end", "model": "model-kept"},
            {"k": "turn_rollback"},
        ],
    )
    assert session_log.last_model(loaded) == "model-kept"


def test_p1_6_micro_aging_keeps_pinned_script_and_does_not_mutate_prior_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D106 P1-6：本回合微老化传 pin_latest_paths 且 _record_aged_indices 只记本回合下标，
    不偷解前轮保鲜稿件，避免相邻两步间前轮助手回复突然跳变加签。"""
    ep = tmp_path / "ep"
    ep.mkdir()
    script_path = (ep / "02-script.md").resolve()
    script_path.write_text("S" * 5000, encoding="utf-8")

    # 构造：Turn 1 读 02-script.md（5500 字，受 pin_latest_paths 保鲜）→ Turn 2 执行两批大结果触发 soft 微老化
    convo: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        _user("读稿件"),
        _asst("", [_call("c_pin", "read_artifact", {"path": "02-script.md"})]),
        _tool("c_pin", {"ok": True, "result": {"path": str(script_path), "text": "S" * 5200}}),
        _asst("已读完稿件"),
        _user("再做两批调研"),
    ]
    seen_payloads: list[list[dict[str, Any]]] = []
    step_replies = [
        _asst("", [_call("b1", "web_search", {"query": "q1"})]),
        _asst("", [_call("b2", "web_search", {"query": "q2"})]),
        _asst("", [_call("b3", "web_search", {"query": "q3"})]),
        _asst("调研完毕"),
    ]

    def _fake_chat(messages: list[dict[str, Any]], tools: Any = None, **_kw: Any) -> dict[str, Any]:
        seen_payloads.append(copy.deepcopy(messages))
        return step_replies.pop(0)

    def _fake_exec(name: str, args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        if args.get("query") == "q3":
            return {"ok": True, "result": {"hits": [{"snippet": "small"}]}}
        return {"ok": True, "result": {"hits": [{"snippet": "H" * 5500}]}}

    monkeypatch.setattr(llm, "chat_complete", _fake_chat)
    monkeypatch.setattr(llm, "execute_tool", _fake_exec)
    cfg = llm.LLMConfig(
        base_url="https://api.example.test/v1",
        api_key="k",
        model="mock-m",
        api_protocol="openai-completions",
    )
    # 设 soft_tokens 触发微老化，但高于「保鲜稿件 + 1 批」体积（~12000 字符），使微老化只老化批 1 而保住前轮保鲜稿件
    budget = compact.WorkingBudget(
        low_tokens=12_500, soft_tokens=14_000, hard_tokens=40_000,
        low_bytes=100_000, soft_bytes=120_000, hard_bytes=300_000,
    )
    monkeypatch.setattr(llm, "_working_budget_for_loop", lambda _cfg, _p, _r: (100_000, budget))
    ctrl = llm.LoopControl(
        interrupt=None,
        commit=lambda m, _o: convo.append(m),
        review=lambda _n, _a: llm.Decision(ok=True, provenance="auto"),
    )
    ctx = llm.ToolContext(episode_dir=ep, scope="creative")
    llm.run_tool_loop(convo, ctx=ctx, scope="creative", config=cfg, control=ctrl)

    assert len(seen_payloads) == 4
    # 证实微老化确实触发（本回合批 1 即下标 7 在第 3 步已被老化）
    assert "[工具结果已老化｜" in seen_payloads[2][7]["content"]
    # 第 1 轮保鲜稿件（下标 3）始终未被偷解，第 1 轮助手（下标 4）在相邻两步间绝不跳变加签
    assert "[工具结果已老化｜" not in seen_payloads[2][3]["content"]
    assert "[工具结果已老化｜" not in seen_payloads[3][3]["content"]
    assert not seen_payloads[3][4]["content"].startswith(aging.ASSISTANT_PROVENANCE_PREFIX)
    assert seen_payloads[0][:5] == seen_payloads[1][:5] == seen_payloads[2][:5] == seen_payloads[3][:5]


def test_p1_c_session_script_sync_survives_gemini_reused_tool_call_id(tmp_path: Path) -> None:
    """D106 二轮 P1-C：Gemini 复用 call_gemini_1 时，session._has_full_script_read 与
    _replay_script_sync_messages 按消息下标绑定工具元信息，不因后续工具复用同 call_id 丢稿件同步基准。"""
    ep = tmp_path / "ep"
    ep.mkdir()
    sp = (ep / "02-script.md").resolve()
    sp.write_text("S" * 5000, encoding="utf-8")
    msgs = [
        {"role": "system", "content": "sys"},
        _user("读稿件"),
        _asst("", [_call("call_gemini_1", "read_artifact", {"path": "02-script.md"})]),
        _tool("call_gemini_1", {"ok": True, "result": {"path": str(sp), "text": "S" * 5000}}),
        _asst("读完了"),
        _user("查状态"),
        _asst("", [_call("call_gemini_1", "read_status", {})]),
        _tool("call_gemini_1", {"ok": True, "result": {"step": "02"}}),
    ]
    replayed = session._replay_script_sync_messages(msgs, ep)
    assert replayed is not None
    assert replayed["path"] == str(sp)
    assert replayed["full_read_text"] == "S" * 5000

    class _NoopCh:
        name = "protocol"

        def show(self, _k: str, _p: dict[str, Any]) -> None:
            pass

        def ask(self, _r: Any) -> Any:
            raise AssertionError

    host = session.SessionHost(ep_dir=ep, root=tmp_path, channel=_NoopCh(), ephemeral=True)
    sess = host.session(persist=False, scope_mode="creative")
    assert sess._has_full_script_read(msgs, str(sp)) is True
