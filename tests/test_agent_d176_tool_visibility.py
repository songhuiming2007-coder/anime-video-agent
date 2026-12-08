"""D176 回归测试：工具入参透传视图、全量无损摘要、校验报错回显、人拒对齐与历史回放。

只测纯函数与协议帧组装（不 mock ffmpeg / 模型），严守 AGENTS.md 与 S9-R1。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pipeline import facts
from pipeline.agent import llm as llm_mod
from pipeline.agent import protocol, session, tools, web_browser, web_chrome


class _CaptureChannel:
    name = "protocol"

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def show(self, kind: str, payload: dict[str, Any]) -> None:
        self.events.append((kind, payload))

    def ask(self, request: Any) -> Any:
        raise AssertionError("not used")


# ---------------------------------------------------------------------------
# 1. tool_args_view：不丢键、脱敏、截断大值、整体字节硬上限
# ---------------------------------------------------------------------------


def test_tool_args_view_keeps_all_keys_scrubs_secrets_and_caps_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 空 dict / 非 dict 不发冗余 args
    assert session.tool_args_view("list_episodes", {}) is None
    assert session.tool_args_view("list_episodes", None) is None

    # 2026-12-05 D176 真实病例：4 个键（含冲突键 end_line）全量保留
    raw = {
        "path": "docs/dev/postmortems/workflow-history.md",
        "area": "repo",
        "query": "番剧笔记",
        "end_line": 200,
        "extra_unknown": None,
        "empty_str": "",
    }
    view = session.tool_args_view("read_artifact", raw, root=tmp_path)
    assert view == raw

    # 敏感凭据（通过真实环境密钥注入）必须经 scrub_secrets 脱敏
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-secret-token-1234567890")
    secret_args = {
        "url": "https://example.test",
        "reason": "key=tvly-secret-token-1234567890",
        "nested": {"token": "tvly-secret-token-1234567890"},
    }
    scrubbed = session.tool_args_view("web_fetch", secret_args, root=tmp_path)
    assert scrubbed is not None
    dumped = json.dumps(scrubbed, ensure_ascii=False)
    assert "tvly-secret-token-1234567890" not in dumped
    assert "[已脱敏]" in dumped

    # 超大正文与超长数组做有标注截断，整体 UTF-8 JSON <= TOOL_ARGS_MAX_JSON_BYTES 且顶层键一个不丢
    huge = {
        "filename": "02-script.md",
        "content": "正文" * 5000,
        "edits": [{"old": f"o{i}" * 200, "new": f"n{i}" * 200} for i in range(40)],
        "confirmed": False,
    }
    capped = session.tool_args_view("write_episode_file", huge, root=tmp_path)
    assert capped is not None
    assert set(capped.keys()) == {"filename", "content", "edits", "confirmed"}
    assert capped["filename"] == "02-script.md"
    assert capped["confirmed"] is False
    assert "…（共 " in str(capped["content"])
    assert len(json.dumps(capped, ensure_ascii=False).encode("utf-8")) <= session.TOOL_ARGS_MAX_JSON_BYTES


# ---------------------------------------------------------------------------
# 2. tool_summary：9 个工具修复互斥吞参、假 target 与错误 schema 键
# ---------------------------------------------------------------------------


def test_tool_summary_exposes_conflicting_and_real_schema_fields() -> None:
    # read_artifact：2026-12-05 真实病例，area / query / end_line 不再互斥吞参
    s_ra = session.tool_summary(
        "read_artifact",
        {"path": "docs/dev/postmortems/workflow-history.md", "area": "repo", "query": "番剧笔记", "end_line": 200},
    )
    assert "[repo]" in s_ra
    assert "docs/dev/postmortems/workflow-history.md" in s_ra
    assert "查 番剧笔记" in s_ra
    assert "L1-200" in s_ra
    # 单模式且无 area 保持既有文案不变
    assert session.tool_summary("read_artifact", {"path": "02-script.md", "query": "F078"}) == "02-script.md · 查 F078"

    # write_episode_file：同时传 edits + content + confirmed 全部暴露
    s_we = session.tool_summary(
        "write_episode_file",
        {"filename": "01-topic.md", "edits": [{"old": "a", "new": "b"}], "content": "hello", "confirmed": False},
    )
    assert "局部 1 处" in s_we and "整篇" in s_we and "confirmed=false" in s_we

    # write_note：非法 target 原样回显（不再伪造成「笔记」），同时暴露 report 与双传冲突
    s_wn = session.tool_summary(
        "write_note",
        {"anime": "春物", "target": "bogus", "report": "r.md", "edits": [{}], "content": "abc"},
    )
    assert "target='bogus'" in s_wn and "笔记" not in s_wn and "r.md" in s_wn
    assert "局部 1 处" in s_wn and "整篇" in s_wn

    # write_memory：读真实 schema 键 op / target / ids / pattern
    s_wm = session.tool_summary(
        "write_memory",
        {"op": "append", "target": "project", "ids": ["P1", "P2"], "pattern": "先查字幕再写时间码"},
    )
    assert "append" in s_wm and "project" in s_wm and "P1,P2" in s_wm and "先查字幕再写时间码" in s_wm

    # cover_edit：读真实 schema 键 source / output / lines
    s_ce = session.tool_summary(
        "cover_edit",
        {"source": "raw.png", "output": "07-cover/a.png", "lines": [{"text": "小恶魔茶艺学"}, {"text": "副标题"}]},
    )
    assert "raw.png → 07-cover/a.png" in s_ce and "2 行" in s_ce and "小恶魔茶艺学" in s_ce

    # fact_add：读真实 schema 键 entries
    s_fa = session.tool_summary(
        "fact_add",
        {"entries": [{"claim": "一色彩羽初次登场于第二季第2集", "url": "https://a.test", "excerpts": ["第2集"]}]},
    )
    assert "1 条" in s_fa and "一色彩羽初次登场" in s_fa

    # browser：url / selector / text / expect_text 不再互斥二选一
    s_br = session.tool_summary(
        "browser",
        {"action": "screenshot", "url": "https://a.test/p", "selector": "#main", "text": "原句", "expect_text": "原句"},
    )
    assert "screenshot" in s_br and "https://a.test/p" in s_br and "selector=#main" in s_br and "text=原句" in s_br

    # chrome：page_id + url + uid + save_evidence 全部可见
    s_ch = session.tool_summary(
        "chrome",
        {"action": "navigate", "page_id": 3, "url": "https://b.test", "uid": "n12", "save_evidence": True},
    )
    assert "navigate" in s_ch and "tab#3" in s_ch and "https://b.test" in s_ch and "uid=n12" in s_ch and "save_evidence" in s_ch

    # search_notes：subs 带 anime，非法 source 不落空吞掉
    s_sub = session.tool_summary("search_notes", {"source": "subs", "anime": "春物", "episode": "S02E02", "query": "一色"})
    assert "[字幕]" in s_sub and "春物" in s_sub and "S02E02" in s_sub and "一色" in s_sub
    s_bad_src = session.tool_summary("search_notes", {"source": "presence", "episode": "S02E02", "query": "一色"})
    assert "source='presence'" in s_bad_src and "S02E02" in s_bad_src

    # crawl：显式标 stealth
    assert "stealth" in session.tool_summary("crawl", {"url": "https://c.test", "stealth": True})


# ---------------------------------------------------------------------------
# 3. 校验报错回显实际收到的冲突键与非法值
# ---------------------------------------------------------------------------


def test_validation_errors_echo_received_conflicting_keys_and_values(tmp_path: Path) -> None:
    ep = tmp_path / "data" / "episodes" / "2026-12-08-test"
    ep.mkdir(parents=True)
    ctx = tools.ToolContext(episode_dir=ep, scope="creative", root=tmp_path)

    # read_artifact 模式冲突回显 query 与 end_line
    with pytest.raises(ValueError) as exc_ra:
        tools._tool_read_artifact(
            {"path": "02-script.md", "query": "番剧笔记", "end_line": 200},
            ctx,
        )
    msg_ra = str(exc_ra.value)
    assert "query='番剧笔记'" in msg_ra and "end_line=200" in msg_ra

    # read_artifact 文件不存在带显式 area
    with pytest.raises(FileNotFoundError) as exc_nf:
        tools._tool_read_artifact({"path": "nope.md", "area": "repo"}, ctx)
    assert "area='repo'" in str(exc_nf.value)

    # resolve_write_content 区分都没传 vs 都传了
    with pytest.raises(ValueError, match="两者均未提供"):
        tools.resolve_write_content(ep, {"filename": "02-script.md"})
    with pytest.raises(ValueError) as exc_both:
        tools.resolve_write_content(ep, {"filename": "02-script.md", "content": "abc", "edits": [{"old": "a", "new": "b"}]})
    assert "content=3 字" in str(exc_both.value) and "edits=1 项" in str(exc_both.value)

    # 01-topic.md 缺 confirmed 回显实际值
    with pytest.raises(PermissionError, match="confirmed=False"):
        tools.write_episode_file(ep, "01-topic.md", "# topic", confirmed=False, root=tmp_path)

    # search_notes / web_search / fact_add / acquire_propose 回显非法值
    with pytest.raises(ValueError, match="'ten'"):
        tools._tool_search_notes({"query": "x", "limit": "ten"}, ctx)
    with pytest.raises(ValueError, match="query='', episode=''"):
        tools._tool_search_notes({"source": "subs", "query": "", "episode": ""}, ctx)
    with pytest.raises(ValueError, match="传参键"):
        tools._tool_fact_add({"claim": "误把条目写顶层"}, ctx)
    with pytest.raises(ValueError, match="实际收到 dict"):
        tools._tool_acquire_propose({"candidates": {"title": "not-list"}}, ctx)

    # browser screenshot 区分同时传 selector+text 与都没传
    sec = web_browser.BrowserSection(
        profile_dir="data/browser-profile-firefox",
        headed=False,
        timeout_s=10.0,
    )
    with pytest.raises(ValueError) as exc_br:
        web_browser.browser_action(
            action="screenshot",
            url="https://example.test",
            reason="证据",
            selector="#a",
            text="原句",
            expect_text="原句",
            section=sec,
            root=tmp_path,
        )
    assert "selector='#a'" in str(exc_br.value) and "text='原句'" in str(exc_br.value)

    # chrome 参数校验回显实际值
    err_pid, _ = web_chrome._precheck_with_exc("snapshot", {"action": "snapshot", "page_id": "abc"}, root=tmp_path)
    assert err_pid is not None and "'abc'" in err_pid
    err_rt, _ = web_chrome._precheck_with_exc("list_pages", {"action": "list_pages", "resource_types": "xhr"}, root=tmp_path)
    assert err_rt is not None and "'xhr'" in err_rt

    # facts._validate 回显非法 excerpts / proposed_level
    with pytest.raises(ValueError, match="一手半"):
        facts._validate({"claim": "说法", "url": "", "excerpts": [], "proposed_level": "一手半"})


# ---------------------------------------------------------------------------
# 4. 失败预览清理裸 JSON、人拒对齐「已拒绝」、实时 _on_trace 与历史 _send_history 一致
# ---------------------------------------------------------------------------


def test_error_preview_and_human_reject_verdict_live_and_history(tmp_path: Path) -> None:
    # 1) 参数校验失败不再返回 (None, None)，提炼干净错误分类与正文（不暴露裸 JSON 壳）
    err_payload = json.dumps(
        {"ok": False, "error": "ValueError: segments、start_line/end_line、query 每次只能选一种切片/检索模式（实际同时收到：query='番剧笔记', end_line=200）"},
        ensure_ascii=False,
    )
    e_meta, e_prev = session.tool_result_preview("read_artifact", {"path": "a.md", "query": "番剧笔记", "end_line": 200}, err_payload)
    assert e_meta == "参数无效"
    assert e_prev is not None and "end_line=200" in e_prev and not e_prev.startswith("{")

    # 2) 防重拦截维持 (None, None)（不破 D174）
    dup_payload = json.dumps(llm_mod._duplicate_outcome("read_artifact"), ensure_ascii=False)
    assert session.tool_result_preview("read_artifact", {}, dup_payload) == (None, None)

    # 3) 人类拒绝：不改模型看到的 JSON（无 precheck 键），core 识别为 verdict="已拒绝"
    human_rej = llm_mod._reject_outcome(llm_mod.Decision(ok=False, provenance="human", feedback="改用切片"))
    assert "precheck" not in human_rej
    rej_json = json.dumps(human_rej, ensure_ascii=False)
    assert session.is_human_rejected_tool_result("synthetic_tool", rej_json) is True
    assert session.is_human_rejected_tool_result("tool", rej_json) is False
    assert session.tool_verdict("bash", "rm a", rej_json, human_rejected=True) == "已拒绝"
    assert session.tool_verdict("bash", "rm a", rej_json, human_rejected=False) is None
    r_meta, r_prev = session.tool_result_preview("bash", {"command": "rm a"}, rej_json, human_rejected=True)
    assert r_meta == "已拒绝" and "改用切片" in (r_prev or "")

    # 4) chrome navigate / close 结果提炼
    ch_meta, _ = session.tool_result_preview(
        "chrome", {"action": "navigate", "page_id": 2}, {"ok": True, "result": {"action": "navigate", "page_id": 2, "final_url": "https://x.test"}}
    )
    assert ch_meta == "tab#2 · https://x.test"
    cl_meta, _ = session.tool_result_preview(
        "chrome", {"action": "close", "page_id": 2}, {"ok": True, "result": {"action": "close", "page_id": 2, "closed": True}}
    )
    assert cl_meta == "已关闭 tab#2"

    # 5) 实时 _on_trace：start 与 end 帧均透传 args，且人拒带 verdict="已拒绝"
    ch = _CaptureChannel()
    host = session.SessionHost(ep_dir=None, root=tmp_path, channel=ch, ephemeral=True)
    sess = host.session(persist=False, scope_mode="creative")
    sess._turn_id = "t1"
    args_case = {"path": "docs/dev/postmortems/workflow-history.md", "area": "repo", "query": "番剧笔记", "end_line": 200}
    sess._on_trace({"phase": "start", "index": 0, "name": "read_artifact", "args": args_case})
    sess._on_trace({"phase": "end", "index": 0, "name": "read_artifact", "content": err_payload})
    sess._on_trace({"phase": "start", "index": 1, "name": "bash", "args": {"command": "rm x"}})
    sess._on_trace({"phase": "end", "index": 1, "name": "bash", "content": rej_json, "human_rejected": True})

    tool_frames = [p for k, p in ch.events if k == "tool"]
    assert tool_frames[0]["args"] == args_case
    assert tool_frames[1]["args"] == args_case
    assert tool_frames[1]["result_meta"] == "参数无效"
    assert "end_line=200" in tool_frames[1]["result_preview"]
    assert tool_frames[3]["verdict"] == "已拒绝"
    assert tool_frames[3]["result_meta"] == "已拒绝"

    # 6) 历史 _send_history：向后兼容存量 session.jsonl，透传 args、保留破损 JSON 原文、还原人拒 verdict
    records: list[dict[str, Any]] = [
        {
            "k": "msg",
            "seq": 1,
            "turn_id": "t1",
            "origin": "assistant",
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c1", "function": {"name": "read_artifact", "arguments": json.dumps(args_case, ensure_ascii=False)}},
                    {"id": "c2", "function": {"name": "bash", "arguments": json.dumps({"command": "rm x"}, ensure_ascii=False)}},
                    {"id": "c3", "function": {"name": "read_artifact", "arguments": "{broken-json"}},
                ],
            },
        },
        {
            "k": "msg",
            "seq": 2,
            "turn_id": "t1",
            "origin": "tool",
            "message": {"role": "tool", "tool_call_id": "c1", "content": err_payload},
        },
        {
            "k": "msg",
            "seq": 3,
            "turn_id": "t1",
            "origin": "synthetic_tool",
            "message": {"role": "tool", "tool_call_id": "c2", "content": rej_json},
        },
        {
            "k": "msg",
            "seq": 4,
            "turn_id": "t1",
            "origin": "tool",
            "message": {"role": "tool", "tool_call_id": "c3", "content": json.dumps({"ok": False, "error": "ValueError: bad json"})},
        },
    ]
    class _ListWriter:
        def __init__(self) -> None:
            self.frames: list[dict[str, Any]] = []

        def send(self, frame: dict[str, Any]) -> None:
            self.frames.append(frame)

    writer = _ListWriter()
    protocol._send_history(writer, records)  # type: ignore[arg-type]
    frames = writer.frames
    hist_tools = [f for f in frames if f.get("t") == "history" and f.get("role") == "tool"]
    assert len(hist_tools) == 3
    assert hist_tools[0]["args"] == args_case
    assert hist_tools[0]["result_meta"] == "参数无效"
    assert "L1-200" in hist_tools[0]["summary"]
    assert hist_tools[1]["verdict"] == "已拒绝"
    assert hist_tools[1]["result_meta"] == "已拒绝"
    assert hist_tools[2]["args"] == {"_raw_arguments": "{broken-json"}


def test_d176_review_hardening_caps_scrubbing_and_malformed_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D176 复审加固（P1-1 ~ P1-4）：
    1. 宽对象/超长键/孤立 UTF-16 代理/超大整数严格 <= 4096B 且绝不抛异常；
    2. _tool_request 对含 Path 等非 JSON 对象的 args 保留键并脱敏，不再静默清空为 {}；
    3. summary / command / description / result_preview / observation 全路径脱敏密钥（实时与历史一致）；
    4. bash 非字符串 command/description 与破损 JSON 参数在实时 trace 与历史回放完全对齐。
    """
    # P1-1：宽对象与超长键守住 4096B 硬上限；孤立代理与 10**5000 不抛异常
    v_long_key = session.tool_args_view("t", {"k" * 6000: 1}, secret_values=[])
    assert v_long_key is not None
    assert len(json.dumps(v_long_key, ensure_ascii=False).encode("utf-8")) <= session.TOOL_ARGS_MAX_JSON_BYTES
    wide_200 = {f"key_{i:03d}": "x" * 20 for i in range(200)}
    v_wide = session.tool_args_view("t", wide_200, secret_values=[])
    assert v_wide is not None
    assert len(json.dumps(v_wide, ensure_ascii=False).encode("utf-8")) <= session.TOOL_ARGS_MAX_JSON_BYTES
    assert v_wide.get("_truncated_keys", 0) > 0
    v_weird = session.tool_args_view("t", {"a": "bad\ud800x", "n": 10**5000, "big": 2**60}, secret_values=[])
    assert v_weird is not None
    assert "\ud800" not in str(v_weird["a"])
    assert isinstance(v_weird["n"], str) and "bits" in v_weird["n"]
    assert v_weird["big"] == str(2**60)

    # P1-2：_tool_request 审批卡 fields['args'] 对含 Path 对象保留键且脱敏
    secret = "tvly-d176-secret-leak-987654321"
    monkeypatch.setenv("TAVILY_API_KEY", secret)
    req = session._tool_request(
        "bash",
        {"path": Path("/tmp/demo"), "command": f"curl https://x.test?k={secret}"},
        argv=None,
        ep_dir=tmp_path,
        status=None,
        memory_plan=None,
        turn_id="t1",
        root=tmp_path,
    )
    assert isinstance(req.fields["args"], dict)
    assert req.fields["args"]["path"] == "/tmp/demo"
    assert secret not in req.fields["args"]["command"]
    assert "[已脱敏]" in req.fields["args"]["command"]

    # P1-3：tool_summary / 实时 _on_trace / 历史 _send_history 均不从任何侧信道泄漏密钥
    summary_leak = session.tool_summary("web_fetch", {"url": f"https://x.test?k={secret}"})
    assert secret not in summary_leak and "[已脱敏]" in summary_leak

    class _CapChannel:
        name = "protocol"

        def __init__(self) -> None:
            self.events: list[tuple[str, dict[str, Any]]] = []

        def show(self, kind: str, payload: dict[str, Any]) -> None:
            self.events.append((kind, payload))

        def ask(self, req: Any) -> Any:
            raise AssertionError

    ch = _CapChannel()
    host = session.SessionHost(ep_dir=None, root=tmp_path, channel=ch, ephemeral=True)
    sess = host.session(persist=False, scope_mode="creative")
    sess._turn_id = "t_sec"
    err_with_secret = json.dumps({"ok": False, "error": f"ValueError: 非法 token（实际收到 {secret!r}）"}, ensure_ascii=False)
    sess._on_trace({
        "phase": "start", "index": 0, "name": "bash",
        "args": {"command": f"echo {secret}", "description": f"查 {secret}"},
    })
    sess._on_trace({
        "phase": "end", "index": 0, "name": "bash",
        "args": {"command": f"echo {secret}", "description": f"查 {secret}"},
        "content": err_with_secret,
    })
    # P1-4：bash 非字符串 command / description 在实时态发空串（与历史态对齐，不再发 "None"）
    sess._on_trace({
        "phase": "start", "index": 1, "name": "bash",
        "args": {"command": None, "description": 42},
    })
    live_tools = [p for k, p in ch.events if k == "tool"]
    for f in live_tools[:2]:
        assert secret not in json.dumps(f, ensure_ascii=False)
    assert live_tools[2]["command"] == ""
    assert live_tools[2]["description"] == ""
    assert live_tools[2]["args"] == {"command": None, "description": 42}

    # 历史回放同样全字段脱敏
    class _ListWriter:
        def __init__(self) -> None:
            self.frames: list[dict[str, Any]] = []

        def send(self, frame: dict[str, Any]) -> None:
            self.frames.append(frame)

    w = _ListWriter()
    protocol._send_history(
        w,  # type: ignore[arg-type]
        [
            {
                "k": "msg", "seq": 1, "turn_id": "t_sec", "origin": "assistant",
                "message": {
                    "role": "assistant", "content": "",
                    "tool_calls": [{
                        "id": "c_sec",
                        "function": {
                            "name": "bash",
                            "arguments": json.dumps({"command": f"echo {secret}", "description": f"查 {secret}"}),
                        },
                    }],
                },
            },
            {
                "k": "msg", "seq": 2, "turn_id": "t_sec", "origin": "tool",
                "message": {"role": "tool", "tool_call_id": "c_sec", "content": err_with_secret},
            },
        ],
        root=tmp_path,
    )
    hist_tool = [f for f in w.frames if f.get("t") == "history" and f.get("role") == "tool"][0]
    assert secret not in json.dumps(hist_tool, ensure_ascii=False)

    # P1-4：llm._trace_tool_args 保留破损 JSON 原文供实时 trace，与历史 _history_calls 对齐
    assert llm_mod._trace_tool_args("{broken-json", llm_mod._parse_tool_args("{broken-json")) == {
        "_raw_arguments": "{broken-json"
    }
    assert llm_mod._trace_tool_args("[1, 2]", llm_mod._parse_tool_args("[1, 2]")) == {"_raw_arguments": "[1, 2]"}
    assert llm_mod._trace_tool_args('{"path": "a.md"}', llm_mod._parse_tool_args('{"path": "a.md"}')) == {"path": "a.md"}
    assert llm_mod._trace_tool_args("{}", llm_mod._parse_tool_args("{}")) == {}

    # 二轮 P1-A：先脱敏再截断，密钥横跨 40/60/80/1500 截断边界绝不泄漏前缀
    sec2 = "tvly-prod-secret-ABCDEFGHIJKLMN123456"
    monkeypatch.setenv("TAVILY_API_KEY", sec2)
    s_bash = session.tool_summary(
        "bash",
        {"command": "curl -s https://api.example.com/v1/search?q=anime&api_key=" + sec2},
        secret_values=[sec2],
    )
    assert "tvly-prod-secret" not in s_bash and "[已脱敏]" in s_bash
    s_read = session.tool_summary(
        "read_artifact",
        {"path": "a.md", "query": "prefix_twenty_five_chars_" + sec2},
        secret_values=[sec2],
    )
    assert "tvly-prod-secret" not in s_read and "[已脱敏]" in s_read
    s_browser = session.tool_summary(
        "browser",
        {"action": "open", "url": "https://api.example.com/very/long/endpoint/path?key=" + sec2},
        secret_values=[sec2],
    )
    assert "tvly-prod-secret" not in s_browser and "[已脱敏]" in s_browser
    long_err = json.dumps({"ok": False, "error": "x" * 1490 + sec2}, ensure_ascii=False)
    _m_err, p_err = session.tool_result_preview("read_artifact", {}, long_err, secret_values=[sec2])
    assert p_err is not None and "tvly-prod-secret" not in p_err
    chrome_url_res = json.dumps(
        {"ok": True, "result": {"page_id": 1, "url": "https://api.example.com/very/long/path/segment/extra/token=" + sec2}},
        ensure_ascii=False,
    )
    m_ch, _p_ch = session.tool_result_preview("chrome", {}, chrome_url_res, secret_values=[sec2])
    assert m_ch is not None and "tvly-prod" not in m_ch and "[已脱敏]" in m_ch

    # 二轮 P1-B：_tool_request 审批卡的 card_text / fields.target / card_summary 全量脱敏
    req2 = session._tool_request(
        "bash",
        {"command": f"curl https://x.test?k={sec2}", "description": f"查 {sec2}"},
        argv=None,
        ep_dir=tmp_path,
        status=None,
        memory_plan=None,
        turn_id="t2",
        card_summary=[f"将执行 curl {sec2}"],
        root=tmp_path,
    )
    assert sec2 not in req2.card_text and "tvly-prod-secret" not in req2.card_text
    assert sec2 not in str(req2.fields["target"])
    assert req2.card_summary is not None and sec2 not in req2.card_summary

    # 二轮 P2-2：纯空白 arguments 在历史 _history_calls 与实时 _trace_tool_args 一致归空 {}
    calls_ws: dict[str, tuple[str, Any]] = {}
    protocol._history_calls(
        {"tool_calls": [{"id": "c_ws", "function": {"name": "list_episodes", "arguments": "   "}}]},
        calls_ws,
    )
    assert calls_ws["c_ws"] == ("list_episodes", {})
    assert llm_mod._trace_tool_args("   ", llm_mod._parse_tool_args("   ")) == {}

    # 二轮 P2-3：54 < bit_length <= 14000 大整数（如 10**4200）服从 str_cap，保留键名且 <= 4096B
    v_huge_int = session.tool_args_view("t", {"n": 10**4200}, secret_values=[])
    assert v_huge_int is not None and "n" in v_huge_int and "_truncated_keys" not in v_huge_int
    assert len(json.dumps(v_huge_int, ensure_ascii=False).encode("utf-8")) <= session.TOOL_ARGS_MAX_JSON_BYTES
