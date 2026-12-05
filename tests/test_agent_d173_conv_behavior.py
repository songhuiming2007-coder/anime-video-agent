"""D173（1A / 3A / 历史回放一致性）：思考流、工具结果受控提炼与 history 回放修复单测。"""

from __future__ import annotations

import json
import os
from typing import Any

from pipeline.agent import llm, protocol, session


def _capture_frames(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    r_fd, w_fd = os.pipe()
    writer = protocol.FrameWriter(w_fd)
    writer.sid = "sid-test"
    try:
        protocol._send_history(writer, records)
    finally:
        writer.close()
        os.close(w_fd)
    with os.fdopen(r_fd, "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


# ---------------------------------------------------------------------------
# 1A：Google 守卫（绝不回退 0248e08 引入 includeThoughts）+ 多协议思考增量回调
# ---------------------------------------------------------------------------


def test_google_request_never_sends_include_thoughts_1a():
    for effort in ("low", "medium", "high"):
        cfg = llm.LLMConfig(
            base_url="https://generativelanguage.googleapis.com/v1beta",
            model="gemini-3-pro",
            api_key="test-key",
            api_protocol="google-generative-ai",
            reasoning_effort=effort,
        )
        body, _ = llm._google_request(
            cfg,
            [{"role": "user", "content": "查一下第 3 段"}],
            None,
            None,
            None,
        )
        tcfg = body.get("generationConfig", {}).get("thinkingConfig", {})
        assert "includeThoughts" not in tcfg


def test_google_candidate_emits_thinking_delta_when_present():
    deltas: list[str] = []
    texts: list[str] = []
    thinkings: list[str] = []
    thinking_blocks: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    tok = llm._ON_THINKING_DELTA.set(deltas.append)
    try:
        llm._collect_google_candidate(
            {
                "content": {
                    "parts": [
                        {"thought": True, "text": "先核对时间码"},
                        {"text": "已核对完毕。"},
                    ]
                }
            },
            texts,
            thinkings,
            thinking_blocks,
            calls,
            emit_delta=True,
        )
    finally:
        llm._ON_THINKING_DELTA.reset(tok)
    assert deltas == ["先核对时间码"]
    assert thinkings == ["先核对时间码"]
    assert texts == ["已核对完毕。"]


def test_openai_stream_emits_thinking_delta_and_accumulates_reasoning():
    chunks = [
        'data: {"choices":[{"delta":{"reasoning_content":"第一步："}}]}\n',
        'data: {"choices":[{"delta":{"reasoning_content":"查草稿。"}}]}\n',
        'data: {"choices":[{"delta":{"content":"好了"}}]}\n',
        "data: [DONE]\n",
    ]
    deltas: list[str] = []
    tok = llm._ON_THINKING_DELTA.set(deltas.append)
    try:
        msg, _usage = llm._assemble_stream(iter(chunks))
    finally:
        llm._ON_THINKING_DELTA.reset(tok)
    assert deltas == ["第一步：", "查草稿。"]
    assert msg["reasoning_content"] == "第一步：查草稿。"
    assert msg["content"] == "好了"


def test_anthropic_stream_emits_thinking_delta_and_keeps_thinking_blocks():
    chunks = [
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":"开头"}}\n',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"继续推导"}}\n',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"sig1"}}\n',
        'data: {"type":"content_block_stop","index":0}\n',
        'data: {"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}}\n',
        'data: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"答复正文"}}\n',
        'data: {"type":"content_block_stop","index":1}\n',
        'data: {"type":"message_stop"}\n',
    ]
    deltas: list[str] = []
    tok = llm._ON_THINKING_DELTA.set(deltas.append)
    try:
        msg, _usage = llm._assemble_anthropic_stream(iter(chunks))
    finally:
        llm._ON_THINKING_DELTA.reset(tok)
    assert deltas == ["开头", "继续推导"]
    assert msg["content"] == "答复正文"
    assert session.extract_thinking_text(msg) == "开头继续推导"


def test_codex_stream_emits_reasoning_deltas():
    chunks = [
        'data: {"type":"response.reasoning_summary_text.delta","delta":"先读状态"}\n',
        'data: {"type":"response.reasoning_text.delta","delta":"再核查"}\n',
        'data: {"type":"response.output_text.delta","delta":"完成"}\n',
        'data: {"type":"response.completed","response":{}}\n',
    ]
    deltas: list[str] = []
    tok = llm._ON_THINKING_DELTA.set(deltas.append)
    try:
        msg, _usage = llm._assemble_codex_stream(iter(chunks))
    finally:
        llm._ON_THINKING_DELTA.reset(tok)
    assert deltas == ["先读状态", "再核查"]
    assert msg["reasoning_content"] == "先读状态再核查"
    assert msg["content"] == "完成"


# ---------------------------------------------------------------------------
# extract_thinking_text & tool_result_preview（3A）
# ---------------------------------------------------------------------------


def test_extract_thinking_text_handles_all_formats():
    assert session.extract_thinking_text(None) is None
    assert session.extract_thinking_text({"role": "assistant", "content": "hi"}) is None
    assert session.extract_thinking_text({"reasoning_content": "  思考一\x00  "}) == "思考一"
    assert (
        session.extract_thinking_text(
            {
                "thinking_blocks": [
                    {"type": "thinking", "thinking": "第一段"},
                    {"type": "thinking", "thinking": "第二段"},
                ]
            }
        )
        == "第一段\n\n第二段"
    )
    assert (
        session.extract_thinking_text(
            {"thinking_blocks": [{"type": "redacted_thinking", "data": "enc"}]}
        )
        == "[已加密思考块]"
    )


def test_tool_result_preview_covers_core_tools_and_enforces_hard_bounds(tmp_path):
    from pipeline import facts

    # read_artifact（全量 + 切片）：严格不超过 RESULT_PREVIEW_MAX_LINES（含省略提示行）
    big_text = "\n".join(f"第 {i} 行：" + ("字" * 200) for i in range(1, 200))
    meta, preview = session.tool_result_preview(
        "read_artifact",
        {"path": "02-script.md"},
        {"ok": True, "result": {"text": big_text, "truncated": True}},
    )
    assert meta is not None and "已截断" in meta and len(meta) <= session.RESULT_META_MAX_CHARS
    assert preview is not None
    assert len(preview) <= session.RESULT_PREVIEW_MAX_CHARS
    assert preview.count("\n") + 1 <= session.RESULT_PREVIEW_MAX_LINES

    slice_meta, _ = session.tool_result_preview(
        "read_artifact",
        {"path": "02-script.md", "start_line": 10, "end_line": 40},
        {"ok": True, "result": {"text": "abc\ndef", "sliced": True, "start_line": 10, "end_line": 40, "total_lines": 120}},
    )
    assert slice_meta is not None and "L10-40/120" in slice_meta

    # write_episode_file 局部 edits（使用真实参数键 old / new）
    w_meta, w_preview = session.tool_result_preview(
        "write_episode_file",
        {"filename": "02-script.md", "edits": [{"old": "旧句", "new": "新句"}]},
        {"ok": True, "result": {"bytes": 2048}},
    )
    assert w_meta is not None and "局部 1 处" in w_meta
    assert w_preview is not None and "- 旧句" in w_preview and "+ 新句" in w_preview

    # bash 保留尾部输出（对齐 Pi bash keep="end"）且完整剥除 ANSI CSI 序列（不留 [31m 碎片），行数严格 <= 12
    bash_lines = "\n".join(
        f"\x1b[31mout-{i}\x1b[0m" if i == 39 else f"out-{i}" for i in range(1, 40)
    )
    b_meta, b_preview = session.tool_result_preview(
        "bash",
        {"command": "ls"},
        {"ok": True, "result": {"returncode": 0, "stdout_tail": bash_lines, "stderr_tail": ""}},
    )
    assert b_meta == "退出码 0 · 39 行输出"
    assert b_preview is not None
    assert b_preview.count("\n") + 1 <= session.RESULT_PREVIEW_MAX_LINES
    assert "out-39" in b_preview and "[31m" not in b_preview and "out-1\n" not in b_preview

    # search_notes 三种真实返回结构：notes(path/snippet)、subs 检索(ep/time/text)、subs 整集(episode/transcript)
    sn_meta, sn_prev = session.tool_result_preview(
        "search_notes",
        {"query": "访谈"},
        {"ok": True, "result": {"query": "访谈", "hits": [{"path": "notes/aimer.md", "snippet": "2011 年出道访谈"}]}},
    )
    assert sn_meta == "命中 1 条"
    assert sn_prev is not None and "[notes/aimer.md] 2011 年出道访谈" in sn_prev

    sub_meta, sub_prev = session.tool_result_preview(
        "search_notes",
        {"source": "subs", "query": "破晓"},
        {"ok": True, "result": {"source": "subs", "hits": [{"ep": "S01E05", "time": "12:32", "text": "破晓之前"}]}},
    )
    assert sub_meta == "命中 1 条"
    assert sub_prev is not None and "[S01E05 12:32] 破晓之前" in sub_prev

    tr_meta, tr_prev = session.tool_result_preview(
        "search_notes",
        {"source": "subs", "episode": "S01E05"},
        {"ok": True, "result": {"source": "subs", "episode": "S01E05", "transcript": "00:01 第一句台词\n00:05 第二句"}},
    )
    assert tr_meta is not None and tr_meta.startswith("整集字幕 S01E05 · ")
    assert tr_prev is not None and "第一句台词" in tr_prev

    # browser / chrome 截图真实返回键 file + size
    br_meta, br_prev = session.tool_result_preview(
        "browser",
        {"action": "screenshot"},
        {"ok": True, "result": {"action": "screenshot", "file": "/tmp/shot-1.png", "size": [1200, 800], "title": "某网页"}},
    )
    assert br_meta == "已保存 shot-1.png · 1200×800"
    assert br_prev is None

    # web_search
    ws_meta, ws_prev = session.tool_result_preview(
        "web_search",
        {"query": "Aimer"},
        {"ok": True, "result": {"provider": "tavily", "results": [{"title": "访谈", "url": "https://a.test"}]}},
    )
    assert ws_meta == "1 条结果 · tavily"
    assert ws_prev == "访谈 — https://a.test"

    # fact_add：直接调用真实 fetch_log.record + facts.add 生成返回体（杜绝假夹具），含成功（exact）与校验失败项
    from pipeline.agent import fetch_log

    (tmp_path / "data").mkdir()
    fetch_log.record(
        url="https://example.test/bio",
        final_url="https://example.test/bio",
        kind="fetch",
        text="资料记载 Aimer 于 2011 年 9 月出道并发行首张单曲。",
        sid="s1",
        root=tmp_path,
    )
    raw_entries = [
        {
            "claim": "Aimer 于 2011 年 9 月出道",
            "url": "https://example.test/bio",
            "excerpts": ["2011 年 9 月出道"],
            "proposed_level": "一手",
        },
        {
            "claim": "",  # 非法条目：触发 facts._validate 失败
            "url": "https://example.test/bad",
            "excerpts": [],
        },
    ]
    real_fact_res = facts.add(
        raw_entries,
        target=tmp_path,
        sid="s1",
        root=tmp_path,
    )
    fa_meta, fa_prev = session.tool_result_preview(
        "fact_add",
        {"entries": raw_entries},
        {"ok": True, "result": real_fact_res},
    )
    assert fa_meta == "写入 1 条（逐字命中 1） · 失败 1 条"
    assert fa_prev is not None
    assert "F001 · 待核 · 逐字命中 · Aimer 于 2011 年 9 月出道" in fa_prev
    assert "✗ " in fa_prev

    st_meta, st_prev = session.tool_result_preview(
        "read_status",
        {},
        {"ok": True, "result": {"current_step": "02.5-审改", "is_blocked": True, "card": "当前停在 02.5"}},
    )
    assert st_meta == "02.5-审改 · 待审批"
    assert st_prev == "当前停在 02.5"

    # P2-3：4 类列表工具超 12 条时保留完整省略提示「…（余 N 行）」，且总行数严格 <= 12
    _, sn_many = session.tool_result_preview(
        "search_notes",
        {"query": "q"},
        {"ok": True, "result": {"hits": [{"path": f"n/{i}.md", "snippet": f"s{i}"} for i in range(20)]}},
    )
    assert sn_many is not None and sn_many.endswith("…（余 9 行）") and sn_many.count("\n") + 1 == 12
    _, ws_many = session.tool_result_preview(
        "web_search",
        {"query": "q"},
        {"ok": True, "result": {"provider": "tavily", "results": [{"title": f"t{i}", "url": f"https://a.test/{i}"} for i in range(18)]}},
    )
    assert ws_many is not None and ws_many.endswith("…（余 7 行）") and ws_many.count("\n") + 1 == 12
    _, pg_many = session.tool_result_preview(
        "browser",
        {"action": "tabs"},
        {"ok": True, "result": {"pages": [{"id": i, "title": f"p{i}", "url": f"https://a.test/{i}"} for i in range(15)]}},
    )
    assert pg_many is not None and pg_many.endswith("…（余 4 行）") and pg_many.count("\n") + 1 == 12
    _, fa_many = session.tool_result_preview(
        "fact_add",
        {"entries": [{"claim": f"c{i}"} for i in range(16)]},
        {"ok": True, "result": {"results": [{"ok": True, "id": f"F{i:03d}", "level": "待核", "match": "exact"} for i in range(16)]}},
    )
    assert fa_many is not None and fa_many.endswith("…（余 5 行）") and fa_many.count("\n") + 1 == 12

    # 非法 JSON / 非 dict 优雅返回 None
    assert session.tool_result_preview("bash", {}, "not-json") == (None, None)


# ---------------------------------------------------------------------------
# protocol._send_history 修复：滤除 turn_rollback、去空工具助手幽灵行、回放 thinking & turn_end
# ---------------------------------------------------------------------------


def test_send_history_filters_rollback_removes_ghost_assistant_and_replays_thinking_and_turn_end():
    records: list[dict[str, Any]] = [
        # 回合 1：带思考 + 仅含 tool_calls 的空正文 assistant + tool 结果 + 终稿 + turn_end
        {"k": "msg", "seq": 1, "turn_id": "t1", "origin": "user", "message": {"role": "user", "content": "帮我看下 02-script.md"}},
        {
            "k": "msg",
            "seq": 2,
            "turn_id": "t1",
            "origin": "assistant",
            "message": {
                "role": "assistant",
                "content": "",
                "reasoning_content": "先读稿件正文",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "read_artifact", "arguments": json.dumps({"path": "02-script.md"})},
                    }
                ],
            },
        },
        {
            "k": "msg",
            "seq": 3,
            "turn_id": "t1",
            "origin": "tool",
            "message": {
                "role": "tool",
                "tool_call_id": "call_1",
                "content": json.dumps({"ok": True, "result": {"text": "## 段落 1\n内容", "truncated": False}}),
            },
        },
        {
            "k": "msg",
            "seq": 4,
            "turn_id": "t1",
            "origin": "assistant",
            "message": {"role": "assistant", "content": "看完了，第 1 段没问题。"},
        },
        {
            "k": "turn_end",
            "seq": 5,
            "turn_id": "t1",
            "stopped": "done",
            "llm_calls": 2,
            "tool_calls": 1,
            "tool_executions": 1,
            "duplicates_rejected": 0,
            "checkpoints": 0,
            "wrapup": "none",
            "duration_s": 8.4,
            "prompt_chars": 1500,
            "prompt_tokens": 3200,
            "thoughts_tokens": 1100,
            "lookups": {"subs": 0, "presence": 0, "notes": 0, "web": 0},
            "compacted": False,
        },
        # 回合 2：被 turn_rollback 回滚的回合（如实查 seq=69 残留），整回合不应出现在 history 帧里；
        # 另混入一条 turn_id=None 的异常 turn_rollback，不得误杀无 turn_id 的末张状态卡（P2-2）
        {"k": "msg", "seq": 6, "turn_id": "t2", "origin": "user", "message": {"role": "user", "content": "这条要被回滚"}},
        {"k": "turn_rollback", "seq": 7, "turn_id": "t2", "reason": "llm_error"},
        {"k": "turn_rollback", "seq": 75, "turn_id": None, "reason": "corrupt"},
        {"k": "turn_end", "seq": 8, "turn_id": "t2", "stopped": "error", "llm_calls": 0, "tool_calls": 0},
        # 回合 3：0 工具回合 + user_steer 回放带 steer=True + command 回合（command 的 turn_end 不应发）
        {"k": "msg", "seq": 9, "turn_id": "t3", "origin": "user", "message": {"role": "user", "content": "直接回答我"}},
        {"k": "msg", "seq": 10, "turn_id": "t3", "origin": "assistant", "message": {"role": "assistant", "content": "好的。"}},
        {"k": "msg", "seq": 105, "turn_id": "t3", "origin": "user_steer", "message": {"role": "user", "content": "顺便补一句"}},
        {"k": "msg", "seq": 106, "turn_id": "t3", "origin": "assistant", "message": {"role": "assistant", "content": "补上了。"}},
        # P2-4a：仅含 reasoning_content（无正文、无 tool_calls）以及纯空正文 assistant 均不得产出空 assistant 历史行
        {
            "k": "msg",
            "seq": 107,
            "turn_id": "t3",
            "origin": "assistant",
            "message": {"role": "assistant", "content": None, "reasoning_content": "纯思考无正文"},
        },
        {
            "k": "msg",
            "seq": 108,
            "turn_id": "t3",
            "origin": "assistant",
            "message": {"role": "assistant", "content": None},
        },
        {
            "k": "turn_end",
            "seq": 11,
            "turn_id": "t3",
            "stopped": "done",
            "llm_calls": 2,
            "tool_calls": 0,
            "tool_executions": 0,
            "duplicates_rejected": 0,
            "checkpoints": 0,
            "wrapup": "none",
            "duration_s": 2.1,
            "prompt_chars": 800,
            "prompt_tokens": 1800,
            "lookups": {"subs": 0, "presence": 0, "notes": 0, "web": 0},
            "compacted": False,
        },
        {"k": "turn_end", "seq": 12, "turn_id": "t4", "stopped": "command", "llm_calls": 0, "tool_calls": 0},
    ]

    frames = _capture_frames(records)
    roles = [f["role"] for f in frames]
    assert roles == ["user", "thinking", "tool", "assistant", "turn_end", "user", "assistant", "user", "assistant", "thinking", "turn_end"]

    # 回滚回合的 user 绝不泄漏
    assert all("这条要被回滚" not in f.get("text", "") for f in frames)
    # 绝无空白正文 assistant 历史帧
    assert all(f["text"].strip() for f in frames if f["role"] == "assistant")
    # 思考块排在 tool 之前，且没有幽灵空正文 assistant 行
    assert frames[1]["text"] == "先读稿件正文"
    assert frames[2]["name"] == "read_artifact"
    assert frames[2]["summary"] == "02-script.md"
    assert frames[2]["result_meta"] is not None
    assert "## 段落 1" in frames[2]["result_preview"]
    # turn_end 遥测含 thoughts_tokens，0 工具回合精确还原 tool_calls=0；user_steer 带 steer=True 条件键
    assert frames[4]["thoughts_tokens"] == 1100
    assert frames[4]["tool_calls"] == 1
    assert "steer" not in frames[5]
    assert frames[7]["steer"] is True
    assert frames[9]["text"] == "纯思考无正文"
    assert frames[10]["tool_calls"] == 0
    assert "thoughts_tokens" not in frames[10]
    # index 连续递增
    assert [f["index"] for f in frames] == list(range(len(frames)))


def test_session_thinking_delta_batching_flush_and_discard():
    shown: list[tuple[str, dict[str, Any]]] = []

    class _Chan:
        name = "protocol"

        def show(self, kind: str, payload: dict[str, Any]) -> None:
            shown.append((kind, dict(payload)))

        def ask(self, request: Any) -> Any:
            raise AssertionError("unexpected ask")

    sess = object.__new__(session.AgentSession)
    sess.channel = _Chan()  # type: ignore[assignment]
    sess._turn_id = "turn-1"
    sess._think_buf = []
    sess._think_buf_chars = 0
    sess._think_last_flush = 1e18  # 防止因时间自动 flush，精准测批量与事件边界
    sess._stream_buf = []
    sess._stream_buf_chars = 0
    sess._stream_last_flush = 1e18

    # 1) 小块思考增量暂存，正文一到立刻先冲出 thinking_delta 再发 assistant_delta
    sess._on_thinking_delta("先核")
    sess._on_thinking_delta("对稿件")
    assert shown == []
    sess._on_text_delta("正文一" * 20)
    assert shown[0] == ("thinking_delta", {"turn_id": "turn-1", "step": 0, "text": "先核对稿件"})
    assert shown[1][0] == "assistant_delta"

    # 2) 重试时丢弃未冲出的残缺思考缓冲，不泄漏给 UI
    shown.clear()
    sess._think_last_flush = 1e18
    sess._on_thinking_delta("半截思考")
    sess._discard_thinking_delta()
    sess._flush_thinking_delta()
    assert shown == []


def test_session_real_lifecycle_commit_on_trace_protocol_channel_and_thoughts_accumulation(tmp_path, monkeypatch):
    """P1-4 / P1-7 / P2-4：真实 AgentSession + ProtocolChannel + _run_turn + run_tool_loop 生命周期回归。"""
    import os
    import shutil
    import threading

    from pipeline import paths
    from pipeline.agent.assembly import SessionContextTracker
    from pipeline.agent.protocol import FrameWriter, ProtocolChannel, _run_turn
    from pipeline.agent.session import SessionHost

    ep_dir = tmp_path / "data" / "episodes" / "EP-1"
    ep_dir.mkdir(parents=True)
    (tmp_path / "data" / "library").mkdir(parents=True)
    shutil.copytree(paths.ROOT / "config" / "agent", tmp_path / "config" / "agent")
    (tmp_path / "config" / "agent.json").write_text(
        json.dumps({"base_url": "http://127.0.0.1:1/v1", "model": "test-model", "api_key_env": "AVA_TEST_KEY"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AVA_TEST_KEY", "test-key")
    (ep_dir / "01-topic.md").write_text("番: 测试\n类型: 杂谈\n", encoding="utf-8")

    r_fd, w_fd = os.pipe()
    writer = FrameWriter(w_fd)
    writer.sid = "sid-test"
    slots: dict[str, Any] = {
        "in_flight": True,
        "turn_id": None,
        "steer": [],
        "steer_lock": threading.Lock(),
        "shutdown": False,
        "eof": False,
    }
    channel = ProtocolChannel(writer, slots)
    host = SessionHost(ep_dir, root=tmp_path, channel=channel, ephemeral=True)
    try:
        sess = host.session(persist=False, scope_mode="creative")

        # 1) _on_trace start → end 附带 result_meta/result_preview，并 pop _tool_args 不常驻整篇稿件
        sess._turn_id = "turn-trace"
        sess._on_trace({
            "phase": "start",
            "index": 0,
            "name": "write_episode_file",
            "args": {"filename": "02-script.md", "content": "整篇大稿件" * 500},
        })
        assert 0 in sess._tool_args
        sess._on_trace({
            "phase": "end",
            "index": 0,
            "name": "write_episode_file",
            "content": json.dumps({"ok": True, "result": {"written": "02-script.md", "bytes": 4096}}),
            "duplicate": False,
        })
        assert 0 not in sess._tool_args

        # 2) _commit(..., "assistant") 真实发出定型 thinking 帧且位于 assistant 之前（ProtocolChannel.show 真实序列化）
        sess.messages = []
        sess._commit(
            {"role": "assistant", "content": "已写完。", "reasoning_content": "先检查结构再落笔"},
            "assistant",
        )

        # 3) 多步工具循环累加 thoughts_tokens（第 1 步思考 3000 调工具，第 2 步思考 0 直出）并经 _run_turn 透传 turn_finished
        step = {"n": 0}

        def fake_chat_complete(_messages, **_kwargs):
            step["n"] += 1
            if step["n"] == 1:
                llm._emit_thinking_delta("先查一下目录")
                llm._LAST_USAGE.set({"prompt_tokens": 1000, "thoughts_tokens": 3000})
                return {
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": "先查一下目录",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "read_status", "arguments": "{}"}}
                    ],
                }
            llm._LAST_USAGE.set({"prompt_tokens": 1400, "thoughts_tokens": 0})
            return {"role": "assistant", "content": "查完了。"}

        monkeypatch.setattr(llm, "chat_complete", fake_chat_complete)
        # 模拟上一轮异常遗留未冲出的 _think_buf，验证 run_turn 开头必须清理，不泄漏到本轮
        sess._on_thinking_delta("脏残留思考")
        msgs: list[dict[str, Any]] = []
        tracker = SessionContextTracker()
        _run_turn(
            host,
            writer,
            slots,
            msgs,
            tracker,
            ep_dir,
            {"text": "查下状态"},
            rid="r1",
        )

        # 4) LLMError 逃逸路径必须清空 _think_buf，不泄漏到下一回合（P1-4）
        def fail_chat(_messages, **_kwargs):
            llm._emit_thinking_delta("失败前半截思考")
            raise llm.LLMError("boom")

        monkeypatch.setattr(llm, "chat_complete", fail_chat)
        sess.run_turn(
            "触发报错",
            messages=msgs,
            scope="creative",
            status=None,
            tracker=tracker,
            root=tmp_path,
            turn_id="turn-err",
        )
        assert sess._think_buf == [] and sess._think_buf_chars == 0
    finally:
        writer.close()
        os.close(w_fd)

    chunks: list[bytes] = []
    with os.fdopen(r_fd, "rb") as rf:
        chunks.append(rf.read())
    frames = [json.loads(line) for line in b"".join(chunks).decode("utf-8").splitlines() if line.strip()]

    # 验证 _on_trace end 帧带 result_meta 与 result_preview
    trace_end = next(f for f in frames if f["t"] == "tool" and f.get("turn_id") == "turn-trace" and f["phase"] == "end")
    assert "4.0 KB" in trace_end["result_meta"]
    assert "整篇大稿件" in trace_end["result_preview"]

    # 验证 _commit 真实通过 ProtocolChannel 发出定型 thinking 帧
    commit_thinks = [f for f in frames if f.get("turn_id") == "turn-trace" and f["t"] == "thinking"]
    assert len(commit_thinks) == 1 and commit_thinks[0]["text"] == "先检查结构再落笔"

    # 验证脏残留思考未进入 _run_turn，thinking 落在 tool/assistant 之前，且 turn_finished 累加 thoughts_tokens == 3000
    started = next(f for f in frames if f["t"] == "turn_started" and f.get("rid") == "r1")
    acc_tid = started["turn_id"]
    acc_frames = [f for f in frames if f.get("turn_id") == acc_tid]
    assert all("脏残留思考" not in str(f.get("text", "")) for f in acc_frames)
    acc_order = [f["t"] for f in acc_frames if f["t"] in ("thinking", "tool", "assistant", "turn_finished")]
    assert acc_order == ["thinking", "tool", "tool", "assistant", "turn_finished"]
    acc_finished = next(f for f in acc_frames if f["t"] == "turn_finished")
    assert acc_finished["thoughts_tokens"] == 3000
    assert acc_finished["llm_calls"] == 2
    assert acc_finished["tool_calls"] == 1


def test_compact_and_model_command_emit_steer_delivered_after_turn_finished(tmp_path):
    """二轮 P1-1：/compact 与 /model 期间的排队消息，必须先发 turn_finished + stop_points 再发 steer_delivered。"""
    import os
    import queue
    import shutil
    import threading

    from pipeline import paths
    from pipeline.agent.assembly import SessionContextTracker
    from pipeline.agent.protocol import (
        FrameWriter,
        ProtocolChannel,
        _run_compact_turn,
        _run_model_command_turn,
    )
    from pipeline.agent.session import SessionHost

    ep_dir = tmp_path / "data" / "episodes" / "EP-1"
    ep_dir.mkdir(parents=True)
    (tmp_path / "data" / "library").mkdir(parents=True)
    shutil.copytree(paths.ROOT / "config" / "agent", tmp_path / "config" / "agent")
    (ep_dir / "01-topic.md").write_text("番: 测试\n类型: 杂谈\n", encoding="utf-8")

    r_fd, w_fd = os.pipe()
    writer = FrameWriter(w_fd)
    writer.sid = "sid-order"
    out_q: queue.SimpleQueue = queue.SimpleQueue()
    slots: dict[str, Any] = {
        "in_flight": True,
        "turn_id": None,
        "steer": [{"id": "q1", "text": "改第 3 段"}],
        "steer_lock": threading.Lock(),
        "out": out_q,
        "shutdown": False,
        "eof": False,
    }
    host = SessionHost(ep_dir, root=tmp_path, channel=ProtocolChannel(writer, slots), ephemeral=True)
    try:
        _run_compact_turn(host, writer, slots, [], SessionContextTracker(), ep_dir, rid="rc")
        slots["steer"] = [{"id": "q2", "text": "继续写第 4 段"}]
        slots["in_flight"] = True
        _run_model_command_turn(host, writer, slots, [], ep_dir, "/model", rid="rm")
    finally:
        writer.close()
        os.close(w_fd)

    with os.fdopen(r_fd, "rb") as rf:
        frames = [json.loads(line) for line in rf.read().decode("utf-8").splitlines() if line.strip()]

    # /compact 回合：turn_finished 与 stop_points 均严格在 steer_delivered(q1) 之前
    fin_c = next(i for i, f in enumerate(frames) if f["t"] == "turn_finished" and f["stopped"] in ("compacted", "not_compacted"))
    sp_c = next(i for i, f in enumerate(frames) if f["t"] == "stop_points" and i > fin_c)
    deliv_c = next(i for i, f in enumerate(frames) if f["t"] == "steer_delivered" and f["ids"] == ["q1"])
    assert fin_c < sp_c < deliv_c

    # /model 回合：turn_finished(command) 与 stop_points 均严格在 steer_delivered(q2) 之前
    fin_m = next(i for i, f in enumerate(frames) if f["t"] == "turn_finished" and f["stopped"] == "command")
    sp_m = next(i for i, f in enumerate(frames) if f["t"] == "stop_points" and i > fin_m)
    deliv_m = next(i for i, f in enumerate(frames) if f["t"] == "steer_delivered" and f["ids"] == ["q2"])
    assert fin_m < sp_m < deliv_m

    queued_msgs = [out_q.get_nowait()[1]["text"], out_q.get_nowait()[1]["text"]]
    assert queued_msgs == ["改第 3 段", "继续写第 4 段"]
