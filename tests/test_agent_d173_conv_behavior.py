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


def test_tool_result_preview_covers_core_tools_and_enforces_hard_bounds():
    # read_artifact（全量 + 切片）
    big_text = "\n".join(f"第 {i} 行：" + ("字" * 200) for i in range(1, 200))
    meta, preview = session.tool_result_preview(
        "read_artifact",
        {"filename": "02-script.md"},
        {"ok": True, "result": {"text": big_text, "truncated": True}},
    )
    assert meta is not None and "已截断" in meta and len(meta) <= session.RESULT_META_MAX_CHARS
    assert preview is not None
    assert len(preview) <= session.RESULT_PREVIEW_MAX_CHARS
    assert preview.count("\n") + 1 <= session.RESULT_PREVIEW_MAX_LINES + 1  # 含末尾省略提示行

    slice_meta, _ = session.tool_result_preview(
        "read_artifact",
        {"filename": "02-script.md", "start_line": 10, "end_line": 40},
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

    # bash 保留尾部输出（对齐 Pi bash keep="end"）
    bash_lines = "\n".join(f"out-{i}" for i in range(1, 40))
    b_meta, b_preview = session.tool_result_preview(
        "bash",
        {"command": "ls"},
        {"ok": True, "result": {"returncode": 0, "stdout_tail": bash_lines, "stderr_tail": ""}},
    )
    assert b_meta == "退出码 0 · 39 行输出"
    assert b_preview is not None and "out-39" in b_preview and "out-1\n" not in b_preview

    # web_search / fact_add / read_status / list_episodes
    ws_meta, ws_prev = session.tool_result_preview(
        "web_search",
        {"query": "Aimer"},
        {"ok": True, "result": {"provider": "tavily", "results": [{"title": "访谈", "url": "https://a.test"}]}},
    )
    assert ws_meta == "1 条结果 · tavily"
    assert ws_prev == "访谈 — https://a.test"

    fa_meta, fa_prev = session.tool_result_preview(
        "fact_add",
        {},
        {"ok": True, "result": {"results": [{"id": "F1", "status": "已核实", "claim": "2011 年出道"}]}},
    )
    assert fa_meta == "写入 1 条（已核实 1）"
    assert fa_prev is not None and "F1 · 已核实 · 2011 年出道" in fa_prev

    st_meta, st_prev = session.tool_result_preview(
        "read_status",
        {},
        {"ok": True, "result": {"current_step": "02.5-审改", "is_blocked": True, "card": "当前停在 02.5"}},
    )
    assert st_meta == "02.5-审改 · 待审批"
    assert st_prev == "当前停在 02.5"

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
        # 回合 2：被 turn_rollback 回滚的回合（如实查 seq=69 残留），整回合不应出现在 history 帧里
        {"k": "msg", "seq": 6, "turn_id": "t2", "origin": "user", "message": {"role": "user", "content": "这条要被回滚"}},
        {"k": "turn_rollback", "seq": 7, "turn_id": "t2", "reason": "llm_error"},
        {"k": "turn_end", "seq": 8, "turn_id": "t2", "stopped": "error", "llm_calls": 0, "tool_calls": 0},
        # 回合 3：0 工具回合 + command 回合（command 的 turn_end 不应发）
        {"k": "msg", "seq": 9, "turn_id": "t3", "origin": "user", "message": {"role": "user", "content": "直接回答我"}},
        {"k": "msg", "seq": 10, "turn_id": "t3", "origin": "assistant", "message": {"role": "assistant", "content": "好的。"}},
        {
            "k": "turn_end",
            "seq": 11,
            "turn_id": "t3",
            "stopped": "done",
            "llm_calls": 1,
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
    assert roles == ["user", "thinking", "tool", "assistant", "turn_end", "user", "assistant", "turn_end"]

    # 回滚回合的 user 绝不泄漏
    assert all("这条要被回滚" not in f.get("text", "") for f in frames)
    # 思考块排在 tool 之前，且没有幽灵空正文 assistant 行
    assert frames[1]["text"] == "先读稿件正文"
    assert frames[2]["name"] == "read_artifact"
    assert frames[2]["summary"] == "02-script.md"
    assert frames[2]["result_meta"] is not None
    assert "## 段落 1" in frames[2]["result_preview"]
    # turn_end 遥测含 thoughts_tokens，0 工具回合精确还原 tool_calls=0
    assert frames[4]["thoughts_tokens"] == 1100
    assert frames[4]["tool_calls"] == 1
    assert frames[7]["tool_calls"] == 0
    assert "thoughts_tokens" not in frames[7]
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
    assert shown[0] == ("thinking_delta", {"turn_id": "turn-1", "text": "先核对稿件"})
    assert shown[1][0] == "assistant_delta"

    # 2) 重试时丢弃未冲出的残缺思考缓冲，不泄漏给 UI
    shown.clear()
    sess._think_last_flush = 1e18
    sess._on_thinking_delta("半截思考")
    sess._discard_thinking_delta()
    sess._flush_thinking_delta()
    assert shown == []
