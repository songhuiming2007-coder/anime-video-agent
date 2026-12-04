"""D172：02.5 协同改稿失忆根治三支柱测试。

覆盖：
1. 支柱一：`read_artifact` 的 `segments` / `start_line`+`end_line` / `query`（含穿透 200KB 查大 facts.jsonl、
   互斥校验、安全硬排除、工具行摘要）；
2. 支柱二：外部人工改稿自动增量同步（小改动内联最新段落原文保前缀缓存、模型自写不误报、大幅改/累计漂移标脏、
   回合回滚恢复同步基准、--continue 离线改稿检测、内部键剥除与列表标题排除）；
3. 支柱三：D65 活跃主稿件跨回合保鲜（同路径去重只留最新、最新超上限不复活旧版、当前回合重读则旧版老化、
   stale 标脏换 `[文件已过期]` 占位、防爆仓/400 超限优先释放 pinned 保本回合结果、compact 口径一致）。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from pipeline.agent import aging, protocol as proto_mod, vision
from pipeline.agent import compact as cp
from pipeline.agent import llm as llm_mod
from pipeline.agent import session_log as slog
from pipeline.agent.aging import (
    AGED_TOOL_MAX_CHARS,
    PINNED_TOOL_MAX_CHARS,
    age_tool_results,
    pinned_budget_chars,
)
from pipeline.agent.artifact_slice import (
    SCRIPT_SYNC_MAX_DRIFT_SEGMENTS,
    count_script_drift,
    diff_script_for_sync,
    parse_script_sections,
    query_artifact,
    slice_segments,
)
from pipeline.agent.assembly import SessionContextTracker
from pipeline.agent.llm import run_tool_loop
from pipeline.agent.session import AgentSession, SessionHost, prepare_resume, tool_summary
from pipeline.agent.tools import (
    MAX_READ_BYTES,
    MAX_SLICE_SOURCE_BYTES,
    ToolContext,
    active_script_path,
    execute_tool,
)
from tests.test_agent_compact_session import Script as CompactScript
from tests.test_agent_compact_session import _cfg as _compact_cfg
from tests.test_agent_compact_session import _main as _compact_main
from tests.test_agent_loop import CFG as LOOP_CFG
from tests.test_agent_loop import Script as LoopScript
from tests.test_agent_loop import build_control, patch_execute
from tests.test_agent_session import (  # noqa: F401 - 夹具按名注入
    FakeChannel,
    _clean_leases,
    _no_real_popen,
    episode,
    root,
)


def _make_script(n: int = 12, *, body_pad: str = "") -> str:
    lines = ["# 01-smoke 剧本定稿", "", "## 章节 · 第一章", "", "### 子节 · 开篇", ""]
    for i in range(1, n + 1):
        if i == 7:
            lines.extend(["### 子节 · 转折", ""])
        lines.extend([
            f"## 段落 {i}",
            "",
            f"配音：第{i}段原文内容。{body_pad}",
            "",
        ])
    return "\n".join(lines)


def _user(text: str, **extra) -> dict:
    return {"role": "user", "content": text, **extra}


def _call(call_id: str, name: str = "read_artifact", **args) -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
        }],
    }


def _tool(call_id: str, content: str) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def _ok_read_payload(path: str, text: str, *, sliced: bool = False, truncated: bool = False) -> str:
    res: dict = {"path": path, "text": text, "truncated": truncated}
    if sliced:
        res["sliced"] = True
    return json.dumps({"ok": True, "result": res}, ensure_ascii=False)


# ---- 支柱一：read_artifact 切片与定点检索 ----


def test_read_artifact_segments_slices_with_chapter_context(root: Path, episode: Path) -> None:
    (episode / "02-script.md").write_text(_make_script(12), encoding="utf-8")
    ctx = ToolContext(scope="creative", episode_dir=episode, root=root)

    out = execute_tool("read_artifact", {"path": "02-script.md", "segments": "2、7-8,99"}, ctx)
    assert out["ok"], out
    res = out["result"]
    assert res["sliced"] is True
    assert res["matched_segments"] == ["2", "7", "8"]
    assert res["missing_segments"] == ["99"]
    assert res["total_segments"] == 12
    assert res["segment_range"] == "1-12"
    assert "## 章节 · 第一章" in res["text"]
    assert "### 子节 · 开篇" in res["text"]
    assert "### 子节 · 转折" in res["text"]
    assert "## 段落 2" in res["text"] and "## 段落 7" in res["text"] and "## 段落 8" in res["text"]
    assert "## 段落 3" not in res["text"]

    # 非稿件文件用 segments 必须明确报错
    (episode / "plain.txt").write_text("普通文本无段落标题\n第二行\n", encoding="utf-8")
    bad = execute_tool("read_artifact", {"path": "plain.txt", "segments": "1"}, ctx)
    assert not bad["ok"] and "段落" in bad["error"]


def test_read_artifact_lines_preserves_raw_text_without_line_prefix(root: Path, episode: Path) -> None:
    lines = [f"LINE-{i:03d} 原始正文" for i in range(1, 251)]
    (episode / "notes.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    ctx = ToolContext(scope="creative", episode_dir=episode, root=root)

    # 指定闭区间：正文保持纯净（无 "10: " 前缀，便于 edits 直接匹配）
    r1 = execute_tool("read_artifact", {"path": "notes.md", "start_line": 10, "end_line": 12}, ctx)
    assert r1["ok"], r1
    assert r1["result"]["start_line"] == 10 and r1["result"]["end_line"] == 12
    assert r1["result"]["total_lines"] == 250
    assert r1["result"]["text"] == "LINE-010 原始正文\nLINE-011 原始正文\nLINE-012 原始正文\n"

    # 省略 end_line 时默认向后 200 行窗口
    r2 = execute_tool("read_artifact", {"path": "notes.md", "start_line": 20}, ctx)
    assert r2["ok"] and r2["result"]["start_line"] == 20 and r2["result"]["end_line"] == 219

    # 逆序/非法参数报错
    assert not execute_tool("read_artifact", {"path": "notes.md", "start_line": 20, "end_line": 10}, ctx)["ok"]
    assert not execute_tool("read_artifact", {"path": "notes.md", "start_line": 0}, ctx)["ok"]


def test_read_artifact_query_jsonl_penetrates_200kb_truncation(root: Path, episode: Path) -> None:
    # 构造 >250KB 的 facts.jsonl，确保 F155 落在 MAX_READ_BYTES(200KB) 之后
    rows: list[str] = []
    for i in range(1, 155):
        rows.append(json.dumps({
            "id": f"F{i:03d}",
            "claim": f"第 {i} 条事实记录：" + ("填充文字" * 160),
            "url": f"https://example.com/{i}",
        }, ensure_ascii=False))
    rows.append(json.dumps({
        "id": "F155",
        "claim": "2016 年 5 月 5 日 Zepp Tokyo 惊喜嘉宾合唱",
        "url": "https://www.lisani.jp/0000013532/",
    }, ensure_ascii=False))
    rows.append(json.dumps({
        "id": "F156",
        "claim": "LisAni! 高解析度音源评测：微细控制",
        "url": "https://www.lisani.jp/0000100618/",
    }, ensure_ascii=False))
    raw = "\n".join(rows) + "\n"
    assert len(raw.encode("utf-8")) > MAX_READ_BYTES + 50_000
    (episode / "facts.jsonl").write_text(raw, encoding="utf-8")
    ctx = ToolContext(scope="creative", episode_dir=episode, root=root)

    # 全量直读被截断：F155 不在全量返回里，但带 total_bytes 与 hint
    full = execute_tool("read_artifact", {"path": "facts.jsonl"}, ctx)
    assert full["ok"] and full["result"]["truncated"] is True
    assert "F155" not in full["result"]["text"]
    assert full["result"]["total_bytes"] == len(raw.encode("utf-8"))
    assert "query" in full["result"]["hint"]

    # query 按 ID 精确查询穿透 200KB 截断线
    q_id = execute_tool("read_artifact", {"path": "facts.jsonl", "query": "F001, F155"}, ctx)
    assert q_id["ok"], q_id
    assert q_id["result"]["match_mode"] == "id"
    assert q_id["result"]["matched_count"] == 2
    assert "Zepp Tokyo" in q_id["result"]["text"] and '"F001"' in q_id["result"]["text"]

    # query 按多词关键词检索
    q_kw = execute_tool("read_artifact", {"path": "facts.jsonl", "query": "LisAni 高解析"}, ctx)
    assert q_kw["ok"] and q_kw["result"]["match_mode"] == "keyword"
    assert q_kw["result"]["matched_count"] == 1
    assert "F156" in q_kw["result"]["text"]

    # 普通文本 query 合并重叠上下文并附行号区块头
    (episode / "memo.md").write_text(
        "\n".join([f"第{i}行" for i in range(1, 20)]).replace("第10行", "第10行 关键锚点A").replace("第12行", "第12行 关键锚点B"),
        encoding="utf-8",
    )
    q_txt = execute_tool("read_artifact", {"path": "memo.md", "query": "关键锚点"}, ctx)
    assert q_txt["ok"] and q_txt["result"]["matched_lines"] == 2
    assert q_txt["result"]["returned_blocks"] == 1  # L8-L12 与 L10-L14 合并为 L8-L14
    assert "--- L8-L14 ---" in q_txt["result"]["text"]


def test_read_artifact_slice_validation_and_security_unchanged(root: Path, episode: Path) -> None:
    (episode / "02-script.md").write_text(_make_script(3), encoding="utf-8")
    (episode / "03-audio").mkdir(exist_ok=True)
    (episode / "03-audio" / "manifest.json").write_text('{"secret": 1}', encoding="utf-8")
    ctx = ToolContext(scope="creative", episode_dir=episode, root=root)

    # 互斥参数报错
    r = execute_tool("read_artifact", {"path": "02-script.md", "segments": "1", "query": "第1段"}, ctx)
    assert not r["ok"] and "只能选一种" in r["error"]

    # 硬排除目录在切片模式下照样拦截
    r_deny = execute_tool("read_artifact", {"path": "03-audio/manifest.json", "query": "secret"}, ctx)
    assert not r_deny["ok"] and "硬排除" in r_deny["error"]

    # 摘要：普通读保持纯路径（不破坏 golden），切片读带定位后缀
    assert tool_summary("read_artifact", {"path": "01-topic.md"}) == "01-topic.md"
    assert tool_summary("read_artifact", {"path": "02-script.md", "segments": "147-151"}) == "02-script.md · 段 147-151"
    assert tool_summary("read_artifact", {"path": "facts.jsonl", "query": "F078"}) == "facts.jsonl · 查 F078"
    assert tool_summary("read_artifact", {"path": "02-script.md", "start_line": 10, "end_line": 30}) == "02-script.md · L10-30"


# ---- 支柱三：D65 活跃工作稿件保鲜与标脏占位 ----


def test_aging_pins_only_latest_active_script_and_handles_dedup_and_cap() -> None:
    p_script = "/tmp/ep/02-script.md"
    p_facts = "/tmp/ep/facts.jsonl"
    p_sibling = "/tmp/ep_v1/02-script.md"

    v1 = _ok_read_payload(p_script, "旧版稿件" + "甲" * 6_000)
    v2 = _ok_read_payload(p_script, "新版稿件" + "乙" * 6_000)
    facts_big = _ok_read_payload(p_facts, "事实库" + "丙" * 10_000)
    sib_big = _ok_read_payload(p_sibling, "兄弟卷" + "丁" * 6_000)
    assert len(v1) > AGED_TOOL_MAX_CHARS and len(v2) > AGED_TOOL_MAX_CHARS

    msgs = [
        _user("回合一"),
        _call("c1", "read_artifact", path="02-script.md"), _tool("c1", v1),
        _call("c2", "read_artifact", path="facts.jsonl"), _tool("c2", facts_big),
        _call("c3", "read_artifact", path="01-v1/02-script.md", area="project"), _tool("c3", sib_big),
        _user("回合二"),
        _call("c4", "read_artifact", path="02-script.md"), _tool("c4", v2),
        _user("回合三"),
    ]
    snapshot = copy.deepcopy(msgs)
    aged = age_tool_results(msgs, pin_latest_paths=frozenset({p_script}))

    assert msgs == snapshot, "纯函数不得变异入参"
    assert aged[2]["content"].startswith("[工具结果已老化｜"), "同路径旧副本必须老化"
    assert aged[4]["content"].startswith("[工具结果已老化｜"), "非活跃工作文件 facts.jsonl 必须老化"
    assert "勿凭印象" in aged[4]["content"] and "可切片/检索" in aged[4]["content"]
    assert aged[6]["content"].startswith("[工具结果已老化｜"), "兄弟卷路径不同，必须老化"
    assert aged[9] is msgs[9] and aged[9]["content"] == v2, "最新一份当期主稿件原样保鲜"

    # 若当前回合重新全量读了同一主稿件，上一回合那份立刻老化（绝不同时发两份）
    v3 = _ok_read_payload(p_script, "当轮重读" + "戊" * 6_000)
    msgs_reread = [*msgs, _call("c5", "read_artifact", path="02-script.md"), _tool("c5", v3)]
    aged_reread = age_tool_results(msgs_reread, pin_latest_paths=frozenset({p_script}))
    assert aged_reread[9]["content"].startswith("[工具结果已老化｜"), "当轮已重读，上轮副本不再 pin"
    assert aged_reread[-1] is msgs_reread[-1] and aged_reread[-1]["content"] == v3

    # 若最新一次读取超出 max_pinned_chars，更早的短旧版绝不能顶替复活！
    v_huge = _ok_read_payload(p_script, "超长新版" + "己" * 12_000)
    msgs_cap = [
        _user("回合一"), _call("c1", "read_artifact", path="02-script.md"), _tool("c1", v1),
        _user("回合二"), _call("c2", "read_artifact", path="02-script.md"), _tool("c2", v_huge),
        _user("回合三"),
    ]
    aged_cap = age_tool_results(msgs_cap, pin_latest_paths=frozenset({p_script}), max_pinned_chars=8_000)
    assert aged_cap[2]["content"].startswith("[工具结果已老化｜"), "旧短版绝不可顶替超限新版复活"
    assert aged_cap[5]["content"].startswith("[工具结果已老化｜"), "超上限新版同样老化"

    # stale_paths 命中时换为明确 `[文件已过期]` 占位
    aged_stale = age_tool_results(
        msgs, pin_latest_paths=frozenset({p_script}), stale_paths=frozenset({p_script}),
    )
    assert aged_stale[9]["content"].startswith("[文件已过期｜")
    assert "02-script.md 已被大幅修改" in aged_stale[9]["content"]
    assert aged_stale[2]["content"].startswith("[文件已过期｜")

    # 窗口预算函数边界
    assert pinned_budget_chars(None) == PINNED_TOOL_MAX_CHARS
    assert pinned_budget_chars(128_000) == 32_000
    assert pinned_budget_chars(1_048_576) == PINNED_TOOL_MAX_CHARS


def test_proactive_guard_and_400_release_pinned_script_before_current_turn(
    root: Path, episode: Path, monkeypatch,
) -> None:
    """防爆仓与 400 超限均应先释放跨回合保鲜主稿件，尽量保住本回合刚取回的新结果。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    script_file = episode / "02-script.md"
    script_file.write_text(_make_script(10, body_pad="甲" * 600), encoding="utf-8")
    p_script = str(script_file.resolve())

    # 1) 主动防爆仓：窗口 40,000（pinned 预算 10,000；safe_tokens = 30,000）。
    #    上轮保鲜主稿件 8k + 历史文本 18k + 本轮新工具结果 6k = 32k > 30k；
    #    先释放跨回合 pinned（降 7.6k → ~24.4k ≤ 30k），本轮刚取回的 r_cur 原样保留！
    _compact_cfg(root, window=40_000, auto=False)
    old_script_payload = _ok_read_payload(p_script, "旧稿" + "甲" * 8_000)
    r_cur = "CUR-" + "乙" * 6_000 + "-CUREND"
    patch_execute(monkeypatch, lambda name, args, ctx: {"ok": True, "result": {"data": r_cur}})

    script_llm = LoopScript([
        _call("c_cur", "read_artifact", path="notes.md"),
        {"role": "assistant", "content": "完成"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script_llm)
    convo: list[dict] = [
        {"role": "system", "content": "S"},
        _user("回合一"),
        _call("c_old", "read_artifact", path="02-script.md"),
        _tool("c_old", old_script_payload),
        {"role": "assistant", "content": "已读" + "评" * 18_000},
        _user("回合二"),
    ]
    out = run_tool_loop(
        convo,
        ctx=ToolContext(scope="creative", episode_dir=episode, root=root),
        config=LOOP_CFG,
        control=build_control(convo),
    )
    assert out["stopped"] == "done"
    # 回合二第 1 次请求（总量 ~26k ≤ 30k）：跨回合主稿件仍保鲜
    req1_tools = [m["content"] for m in script_llm.requests[0]["messages"] if m.get("role") == "tool"]
    assert "旧稿" + "甲" * 100 in req1_tools[0]
    # 回合二第 2 次请求（加 r_cur 后超 30k）：先释放跨回合 pinned，本轮 r_cur 完整保留！
    req2_tools = [m["content"] for m in script_llm.requests[1]["messages"] if m.get("role") == "tool"]
    assert req2_tools[0].startswith("[工具结果已老化｜"), "超安全线先释放跨回合 pinned"
    assert r_cur in req2_tools[1], "本回合新工具结果保持原文不被误砍"

    # 2) 被动 400 超限（未知模型窗口）：同样先释放跨回合 pinned 即自救成功
    unknown_cfg = llm_mod.LLMConfig(base_url=LOOP_CFG.base_url, model="unlisted-model", api_key="k")
    convo2: list[dict] = [
        {"role": "system", "content": "S"},
        _user("回合一"),
        _call("c_old", "read_artifact", path="02-script.md"),
        _tool("c_old", old_script_payload),
        {"role": "assistant", "content": "已读"},
        _user("回合二"),
    ]
    seen_400: list[list[dict]] = []

    def fake_chat_400(messages, tools=None, **kw):
        seen_400.append(copy.deepcopy(messages))
        tool_chars = sum(len(str(m.get("content") or "")) for m in messages if m.get("role") == "tool")
        if tool_chars > 5_000:
            raise llm_mod.LLMError("LLM HTTP 400: input token count exceeds the maximum allowed", status_code=400)
        return {"role": "assistant", "content": "释放保鲜后自救成功"}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat_400)
    notices: list[str] = []
    ctrl2 = build_control(convo2)
    ctrl2.on_context_guard = notices.append
    out2 = run_tool_loop(
        convo2,
        ctx=ToolContext(scope="creative", episode_dir=episode, root=root),
        config=unknown_cfg,
        control=ctrl2,
    )
    assert out2["stopped"] == "done" and out2["final"]["content"] == "释放保鲜后自救成功"
    assert len(seen_400) == 2
    assert any("释放跨回合保鲜" in n for n in notices)


# ---- 支柱二：外部人工改稿同步（端到端会话与纯函数） ----


def test_diff_script_for_sync_inline_vs_summary_and_drift_count() -> None:
    v1 = _make_script(10)
    # 1) 小改动：改 1 段
    v2 = v1.replace("第3段原文内容。", "第3段人改新版。")
    diff1 = diff_script_for_sync(v1, v2, filename="02-script.md")
    assert diff1 is not None and diff1.mode == "inline"
    assert diff1.changed_segments == ("3",)
    assert "第3段人改新版。" in diff1.message and "第4段原文内容。" not in diff1.message

    # 2) 大幅改动：一次改 8 段（超 SCRIPT_SYNC_MAX_DRIFT_SEGMENTS=6）
    v_big = v1
    for i in range(1, 9):
        v_big = v_big.replace(f"第{i}段原文内容。", f"第{i}段重写。")
    changed, non_seg = count_script_drift(v1, v_big)
    assert len(changed) == 8 and non_seg is False
    diff_big = diff_script_for_sync(v1, v_big, filename="02-script.md", cumulative_changed=changed)
    assert diff_big is not None and diff_big.mode == "summary"
    assert "1-8" in diff_big.message and "read_artifact" in diff_big.message

    # 3) 即使 stale_full_read=True，单轮 1 段小改依然内联该段最新原文，同时提醒其他段已过期
    diff_stale_small = diff_script_for_sync(
        v1, v2, filename="02-script.md", cumulative_changed=["1", "2", "3", "4", "5", "6", "7"], stale_full_read=True,
    )
    assert diff_stale_small is not None and diff_stale_small.mode == "inline"
    assert "第3段人改新版。" in diff_stale_small.message and "累计大幅漂移" in diff_stale_small.message


def test_session_external_edit_sync_model_write_drift_rollback_and_resume(
    root: Path, episode: Path, monkeypatch,
) -> None:
    """全链路验证：外部小改内联同步 → 模型自写不误报 → 累计漂移标脏 → 回滚保同步 → 重启恢复检出离线改稿。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    script_file = episode / "02-script.md"
    v1 = _make_script(12, body_pad="甲" * 450)  # > 5000 字符，触发 D65 阈值
    script_file.write_text(v1, encoding="utf-8")
    assert active_script_path(episode) == script_file.resolve()

    host = SessionHost(episode, root=root, channel=FakeChannel([]))
    host.llm_config = LOOP_CFG
    messages: list[dict] = []
    host.bind_main(messages)
    tracker = SessionContextTracker()

    sent_payloads: list[list[dict]] = []
    scripted_replies: list[dict | BaseException] = [
        # Turn 1：模型全量读 02-script.md，答复
        _call("c1", "read_artifact", path="02-script.md"),
        {"role": "assistant", "content": "已读完初版。"},
        # Turn 2（人改段落 2 后）：模型零工具直接答复
        {"role": "assistant", "content": "看到了你刚改好的第2段。"},
        # Turn 3（磁盘无改动）：模型零工具答复，检查不重复注入且 v1 仍保鲜
        {"role": "assistant", "content": "继续看第3段。"},
        # Turn 4：模型自己 write_episode_file 改段落 3
        _call(
            "c4", "write_episode_file",
            filename="02-script.md",
            edits=[{"old": "第3段原文内容。", "new": "第3段模型自改。"}],
        ),
        {"role": "assistant", "content": "已写入第3段。"},
        # Turn 5（模型自写后，人未改）：绝不误报人工编辑
        {"role": "assistant", "content": "接着看。"},
        # Turn 6（人大幅改 8 段）：本轮故意抛 LLMError 触发回滚
        llm_mod.LLMError("模拟瞬时故障", retryable=False),
        # Turn 7（重试）：回滚后必须重新检出那次大幅改动，且旧全量读本被标脏为 `[文件已过期]`
        {"role": "assistant", "content": "收到大幅改动提示。"},
    ]

    def fake_chat(msgs, tools=None, **kw):
        # 走一遍 _wire_messages 确认内部键被剥除
        wired = llm_mod._wire_messages(msgs, "reasoning")
        assert all(cp.FILE_SYNC_KEY not in m for m in wired)
        sent_payloads.append(copy.deepcopy(msgs))
        nxt = scripted_replies.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)

    # Turn 1：读全文
    out1 = host.dispatch("先读稿", messages, episode, "creative", tracker=tracker, root=root)
    assert out1["stopped"] == "done"
    assert tracker.script_sync["path"] == str(script_file.resolve())
    assert tracker.script_sync["stale"] is False

    # 人类在外部编辑器修改段落 2
    v2 = v1.replace("第2段原文内容。", "第2段人类刚手改的新句。")
    script_file.write_text(v2, encoding="utf-8")

    # Turn 2：自动注入段落 2 最新原文，且 Turn 1 的全量读本原样保鲜
    out2 = host.dispatch("看看第2段", messages, episode, "creative", tracker=tracker, root=root)
    assert out2["stopped"] == "done"
    req_t2 = sent_payloads[-1]
    sync_msgs_t2 = [m for m in req_t2 if cp.is_file_sync(m)]
    assert len(sync_msgs_t2) == 1
    assert "第2段人类刚手改的新句。" in sync_msgs_t2[0]["content"]
    t2_script_tools = [m["content"] for m in req_t2 if m.get("role") == "tool"]
    assert len(t2_script_tools) == 1 and not t2_script_tools[0].startswith("[工具结果已老化｜"), \
        "小改动保鲜旧全文 + 末尾增量同步，保前缀稳定"

    # Turn 3：无外部改动 → 不新增同步消息
    out3 = host.dispatch("顺便看第3段", messages, episode, "creative", tracker=tracker, root=root)
    assert out3["stopped"] == "done"
    assert len([m for m in sent_payloads[-1] if cp.is_file_sync(m)]) == 1

    # Turn 4：模型自己 write_episode_file 改段落 3
    out4 = host.dispatch("帮我把第3段改一下", messages, episode, "creative", tracker=tracker, root=root)
    assert out4["stopped"] == "done"
    assert "第3段模型自改。" in script_file.read_text(encoding="utf-8")

    # Turn 5：紧接着下一轮，模型自己的改写绝不能被误报成「人工编辑」
    out5 = host.dispatch("继续", messages, episode, "creative", tracker=tracker, root=root)
    assert out5["stopped"] == "done"
    assert len([m for m in sent_payloads[-1] if cp.is_file_sync(m)]) == 1, "模型自写不得误报人工编辑"

    # 人类外部大幅改动 8 段（超 6 段漂移门槛）
    v_large = script_file.read_text(encoding="utf-8")
    for i in range(4, 12):
        v_large = v_large.replace(f"第{i}段原文内容。", f"第{i}段人类重写。")
    script_file.write_text(v_large, encoding="utf-8")

    # Turn 6：触发错误回滚，sync 基准必须随回滚恢复
    out6 = host.dispatch("看下整体", messages, episode, "creative", tracker=tracker, root=root)
    assert out6["stopped"] == "error"
    assert tracker.script_sync["stale"] is False, "回滚后 stale 标志与基准必须恢复"

    # Turn 7：重试时重新检出大幅改动，并将 Turn 1 的旧全量读本标脏替换为 `[文件已过期]`
    out7 = host.dispatch("看下整体", messages, episode, "creative", tracker=tracker, root=root)
    assert out7["stopped"] == "done"
    req_t7 = sent_payloads[-1]
    sync_msgs_t7 = [m for m in req_t7 if cp.is_file_sync(m)]
    assert len(sync_msgs_t7) == 2 and "已有较大变动" in sync_msgs_t7[-1]["content"]
    t7_read_tool = next(m["content"] for m in req_t7 if m.get("role") == "tool" and "02-script.md" in m["content"])
    assert t7_read_tool.startswith("[文件已过期｜"), "大幅漂移后旧全量读本必须换为过期占位"

    # 会话标题摘要绝不误取 `[工作文件更新]`
    raw_log = (episode / "session.jsonl").read_bytes()
    summaries = slog.list_sessions(raw_log)
    assert summaries and summaries[0].first_user == "先读稿"

    # 模拟 `--continue` 重启（经真实 prepare_resume，先验证离线零改动零误报，再验证离线改段 1 精准内联检出）
    host_r1 = SessionHost(episode, root=root, channel=FakeChannel([]))
    host_r1.llm_config = LOOP_CFG
    host_r1.ensure_lease()
    resumed1 = prepare_resume(host_r1, host.sid)
    assert resumed1["status"] == "resumed"
    msgs_r1: list[dict] = [{"role": "system", "content": "R"}, *resumed1["messages"]]
    host_r1.bind_main(msgs_r1)
    tr_r1 = SessionContextTracker()
    s_r1 = host_r1.session(persist=True, scope_mode="creative")
    s_r1.messages = msgs_r1
    s_r1._open_session("creative", tr_r1, root)
    before_count = len([m for m in msgs_r1 if cp.is_file_sync(m)])
    s_r1._sync_active_script(msgs_r1, tr_r1)
    assert len([m for m in msgs_r1 if cp.is_file_sync(m)]) == before_count, "离线零改动不得误报或重复注入"
    assert tr_r1.script_sync["stale"] is True, "恢复后保持原有的 stale 状态"

    # 离线期间人类改了段落 1，重新恢复应精准内联检出「第1段离线改稿。」（绝非误打大改摘要）
    script_file.write_text(v_large.replace("第1段原文内容。", "第1段离线改稿。"), encoding="utf-8")
    host_r2 = SessionHost(episode, root=root, channel=FakeChannel([]))
    host_r2.llm_config = LOOP_CFG
    host_r2.ensure_lease()
    resumed2 = prepare_resume(host_r2, host.sid)
    msgs_r2: list[dict] = [{"role": "system", "content": "R"}, *resumed2["messages"]]
    host_r2.bind_main(msgs_r2)
    tr_r2 = SessionContextTracker()
    s_r2 = host_r2.session(persist=True, scope_mode="creative")
    s_r2.messages = msgs_r2
    s_r2._open_session("creative", tr_r2, root)
    s_r2._sync_active_script(msgs_r2, tr_r2)
    new_syncs = [m for m in msgs_r2 if cp.is_file_sync(m)]
    assert len(new_syncs) == before_count + 1
    assert "第1段离线改稿。" in new_syncs[-1]["content"] and "累计大幅漂移" in new_syncs[-1]["content"]


def test_compact_summarizer_still_ages_pinned_region_and_preserves_sync_baseline(
    root: Path, episode: Path, monkeypatch,
) -> None:
    """压缩摘要区不吃保鲜全文；若压缩移出旧全量读本，清空 full_read 但保留 last_sync 继续追踪人工改稿。"""
    _compact_cfg(root, window=100_000, tail_ratio=0.05)
    script_file = episode / "02-script.md"
    v1 = _make_script(12, body_pad="甲" * 600)
    script_file.write_text(v1, encoding="utf-8")
    p_script = str(script_file.resolve())

    script = CompactScript(summaries=[{"role": "assistant", "content": "紧凑摘要"}])
    host, session, messages, tracker = _compact_main(root, episode, monkeypatch, script)
    tracker.script_sync = {
        "path": p_script,
        "filename": "02-script.md",
        "last_sync_sha": "sha1",
        "last_sync_text": v1,
        "full_read_sha": "sha1",
        "full_read_text": v1,
        "stale": False,
    }
    history: list[dict] = [
        _user("回合一"),
        _call("c1", "read_artifact", path="02-script.md"),
        _tool("c1", _ok_read_payload(p_script, v1)),
        {"role": "assistant", "content": "已读"},
    ]
    for i in range(12):
        history.extend([_user(f"问{i}"), {"role": "assistant", "content": f"答{i}"}])
    messages.extend(history)

    res = session.compact(messages, tracker=tracker, root=root, scope="creative", trigger="manual")
    assert res["ok"] is True, res
    body = script.summarizer[0]["messages"][1]["content"]
    assert "[工具结果已老化｜" in body and "甲" * 350 not in body, "摘要器绝不吃到被压全量稿件"
    assert tracker.script_sync["full_read_text"] == "", "旧读本移出尾部后清空 full_read 基准"
    assert tracker.script_sync["last_sync_text"] == v1, "保留 last_sync 继续追踪人工增量改稿"


def test_cumulative_small_edits_trigger_stale_then_reread_clears_and_draft_switch(
    root: Path, episode: Path, monkeypatch,
) -> None:
    """累计 7 轮各改 1 段 → 第 7 轮越线标脏旧全文但仍内联该 1 段；全量重读后解除 stale；草稿切定稿有提示。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    draft_file = episode / "02-script.draft.md"
    v0 = _make_script(10, body_pad="甲" * 500)
    draft_file.write_text(v0, encoding="utf-8")

    host = SessionHost(episode, root=root, channel=FakeChannel([]))
    host.llm_config = LOOP_CFG
    messages: list[dict] = []
    host.bind_main(messages)
    tracker = SessionContextTracker()

    sent: list[list[dict]] = []
    replies: list[dict] = [
        # Turn 1：读草稿全文
        _call("c1", "read_artifact", path="02-script.draft.md"),
        {"role": "assistant", "content": "已读草稿。"},
        # Turn 2（草稿→定稿切换）
        {"role": "assistant", "content": "已切到定稿。"},
        # Turn 3：读定稿全文
        _call("c3", "read_artifact", path="02-script.md"),
        {"role": "assistant", "content": "已读定稿。"},
        # Turn 4–10（连续 7 轮各改 1 段）
        *[{"role": "assistant", "content": f"收到第{k}次微调"} for k in range(1, 8)],
        # Turn 11：模型重读定稿全文，清除 stale
        _call("c11", "read_artifact", path="02-script.md"),
        {"role": "assistant", "content": "已重新读完定稿。"},
        # Turn 12：确认新读本恢复保鲜
        {"role": "assistant", "content": "新读本在上下文里。"},
    ]

    def fake_chat(msgs, tools=None, **kw):
        sent.append(copy.deepcopy(msgs))
        return replies.pop(0)

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)

    # Turn 1 读草稿
    assert host.dispatch("读草稿", messages, episode, "creative", tracker=tracker, root=root)["stopped"] == "done"
    assert tracker.script_sync["filename"] == "02-script.draft.md"

    # 人类由草稿新建同内容定稿 02-script.md
    script_file = episode / "02-script.md"
    script_file.write_text(v0, encoding="utf-8")
    assert host.dispatch("我建定稿了", messages, episode, "creative", tracker=tracker, root=root)["stopped"] == "done"
    assert any("切换为 02-script.md" in m["content"] for m in sent[-1] if cp.is_file_sync(m))

    # Turn 3 读定稿全文，建立 full_read 基准
    assert host.dispatch("读定稿", messages, episode, "creative", tracker=tracker, root=root)["stopped"] == "done"
    assert tracker.script_sync["filename"] == "02-script.md" and tracker.script_sync["stale"] is False

    # 连续 6 轮各改 1 段（累计漂移 ≤ 6）：旧全文保持保鲜，不标脏
    cur = v0
    for seg_no in range(1, SCRIPT_SYNC_MAX_DRIFT_SEGMENTS + 1):
        cur = cur.replace(f"第{seg_no}段原文内容。", f"第{seg_no}段微调。")
        script_file.write_text(cur, encoding="utf-8")
        assert host.dispatch(f"看段{seg_no}", messages, episode, "creative", tracker=tracker, root=root)["stopped"] == "done"
        assert tracker.script_sync["stale"] is False

    # 第 7 轮再改第 7 段（累计 7 > 6）：标脏旧全文，但仍内联第 7 段最新原文！
    cur = cur.replace("第7段原文内容。", "第7段越线微调。")
    script_file.write_text(cur, encoding="utf-8")
    assert host.dispatch("看段7", messages, episode, "creative", tracker=tracker, root=root)["stopped"] == "done"
    assert tracker.script_sync["stale"] is True
    last_sync = [m["content"] for m in sent[-1] if cp.is_file_sync(m)][-1]
    assert "第7段越线微调。" in last_sync and "累计大幅漂移" in last_sync
    t10_tools = [m["content"] for m in sent[-1] if m.get("role") == "tool"]
    assert t10_tools[-1].startswith("[文件已过期｜"), "越过 6 段漂移线后旧定稿读本必须标脏"

    # Turn 11：模型重读定稿全文 → stale 清零
    assert host.dispatch("重读一下定稿", messages, episode, "creative", tracker=tracker, root=root)["stopped"] == "done"
    assert tracker.script_sync["stale"] is False

    # Turn 12：下一轮新全量读本恢复保鲜，更早的那份已老化
    assert host.dispatch("再问一句", messages, episode, "creative", tracker=tracker, root=root)["stopped"] == "done"
    t12_tools = [m["content"] for m in sent[-1] if m.get("role") == "tool"]
    assert t12_tools[-2].startswith("[工具结果已老化｜"), "更早的定稿副本已被老化"
    assert "第7段越线微调。" in t12_tools[-1] and not t12_tools[-1].startswith("["), "重读后的新全量定稿恢复保鲜"


# ---- 红队评审 7 组回归用例（P0-1 ~ P0-5 / P1-1 ~ P1-5 / P2-1） ----


def test_send_history_filters_file_sync_and_render_transcript_labels_sync() -> None:
    """P0-1 + P2-1：_send_history 滤除 _ava_file_sync 不发前端气泡；render_transcript 标为系统同步而非 user。"""
    sync_msg = {"role": "user", "content": "[工作文件更新] 变动段落：2", cp.FILE_SYNC_KEY: True}
    records = [
        {"k": "msg", "seq": 1, "turn_id": "t1", "origin": "user", "message": {"role": "user", "content": "先读稿"}},
        {"k": "msg", "seq": 2, "turn_id": "t1", "origin": "assistant", "message": {"role": "assistant", "content": "A1"}},
        {"k": "msg", "seq": 3, "turn_id": "t2", "origin": "injection", "message": sync_msg},
        {"k": "msg", "seq": 4, "turn_id": "t2", "origin": "user", "message": {"role": "user", "content": "看段2"}},
        {"k": "msg", "seq": 5, "turn_id": "t2", "origin": "assistant", "message": {"role": "assistant", "content": "A2"}},
    ]

    class _Writer:
        def __init__(self) -> None:
            self.frames: list[dict] = []

        def send(self, frame: dict) -> None:
            self.frames.append(frame)

    w = _Writer()
    proto_mod._send_history(w, records)  # type: ignore[arg-type]
    assert [f["text"] for f in w.frames] == ["先读稿", "A1", "看段2", "A2"]
    assert all(f["role"] != "system_note" for f in w.frames)

    transcript = cp.render_transcript([sync_msg])
    assert "[1] 系统同步（工作文件更新）" in transcript
    assert "[1] user" not in transcript


def test_resume_no_false_sync_after_model_edit_and_keeps_sync_after_compact_and_draft_switch(
    root: Path, episode: Path, monkeypatch,
) -> None:
    """P0-2 全景：① 模型自改后恢复零误报（持久化 + 纯历史回放双路径）；② /compact 后恢复仍检出离线改稿；③ 离线草稿切定稿。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    sf = episode / "02-script.md"
    v1 = _make_script(10, body_pad="甲" * 450)
    v2 = v1.replace("第1段原文内容。", "第1段模型自改。")
    sf.write_text(v2, encoding="utf-8")

    # ① 纯历史回放兜底（无持久化缓存）：读 V1 → 模型 edits 改为 V2 → 恢复离线零改动不得误报
    msgs_mem = [
        {"role": "system", "content": "S"},
        _user("读"),
        _call("c1", "read_artifact", path="02-script.md"),
        _tool("c1", _ok_read_payload(str(sf.resolve()), v1)),
        {"role": "assistant", "content": "已读"},
        _user("改"),
        _call("c2", "write_episode_file", filename="02-script.md", edits=[{"old": "第1段原文内容。", "new": "第1段模型自改。"}]),
        _tool("c2", json.dumps({"ok": True, "result": {"written": str(sf.resolve()), "bytes": len(v2.encode())}})),
        {"role": "assistant", "content": "改好"},
    ]
    sess_mem = AgentSession(SessionHost(episode, root=root, channel=FakeChannel([]), ephemeral=True), scope_mode="creative", persist=False)
    sess_mem.messages = msgs_mem
    sess_mem._sync_active_script(msgs_mem, SessionContextTracker())
    assert not [m for m in msgs_mem if cp.is_file_sync(m)], "历史回放模型自改后离线零改动不得误报"

    # ② /compact 压出全量读本后持久化 script_sync → 重启恢复仍能检出离线改 1 段
    _compact_cfg(root, window=100_000, tail_ratio=0.05)
    script_c = CompactScript(summaries=[{"role": "assistant", "content": "## 1. 目标\n" + "摘要" * 750}])
    host, sess, msgs, tr = _compact_main(root, episode, monkeypatch, script_c)
    tr.script_sync = {
        "path": str(sf.resolve()),
        "filename": "02-script.md",
        "last_sync_sha": "dummy",
        "last_sync_text": v2,
        "full_read_sha": "dummy",
        "full_read_text": v2,
        "stale": False,
    }
    import hashlib
    sha_v2 = hashlib.sha256(v2.encode("utf-8")).hexdigest()
    tr.script_sync["last_sync_sha"] = sha_v2
    tr.script_sync["full_read_sha"] = sha_v2
    msgs.extend([
        _user("读"),
        _call("c1", "read_artifact", path="02-script.md"),
        _tool("c1", _ok_read_payload(str(sf.resolve()), v2)),
        {"role": "assistant", "content": "已读"},
        *[m for i in range(12) for m in (_user(f"问{i}"), {"role": "assistant", "content": f"答{i}"})],
    ])
    cres = sess.compact(msgs, tracker=tr, root=root, scope="creative", trigger="manual")
    assert cres["ok"] is True, cres

    # 离线期间人类改了段落 4
    sf.write_text(v2.replace("第4段原文内容。", "第4段压缩后离线改。"), encoding="utf-8")
    host2 = SessionHost(episode, root=root, channel=FakeChannel([]))
    host2.ensure_lease()
    resumed = prepare_resume(host2, host.sid)
    assert resumed["status"] == "resumed" and resumed["script_sync"] is not None
    msgs2: list[dict] = [{"role": "system", "content": "S"}, *resumed["messages"]]
    host2.bind_main(msgs2)
    tr2 = SessionContextTracker()
    s2 = host2.session(persist=True, scope_mode="creative")
    s2.messages = msgs2
    s2._open_session("creative", tr2, root)
    s2._sync_active_script(msgs2, tr2)
    syncs = [m for m in msgs2 if cp.is_file_sync(m)]
    assert len(syncs) == 1 and "第4段压缩后离线改。" in syncs[0]["content"]

    # ③ 离线草稿切定稿（纯历史只有草稿读本，离线人新建定稿）→ 必须触发切换通知
    sf.unlink()
    df = episode / "02-script.draft.md"
    df.write_text(v1, encoding="utf-8")
    msgs_sw = [
        {"role": "system", "content": "S"},
        _user("读草稿"),
        _call("c1", "read_artifact", path="02-script.draft.md"),
        _tool("c1", _ok_read_payload(str(df.resolve()), v1)),
        {"role": "assistant", "content": "已读草稿"},
    ]
    sf.write_text(v1, encoding="utf-8")  # 离线人由草稿新建同内容定稿
    sess_sw = AgentSession(SessionHost(episode, root=root, channel=FakeChannel([]), ephemeral=True), scope_mode="creative", persist=False)
    sess_sw.messages = msgs_sw
    sess_sw._sync_active_script(msgs_sw, SessionContextTracker())
    sw_syncs = [m for m in msgs_sw if cp.is_file_sync(m)]
    assert len(sw_syncs) == 1 and "切换为 02-script.md" in sw_syncs[0]["content"]


def test_model_full_write_does_not_resurrect_stale_read_and_edits_drift_marks_stale(
    root: Path, episode: Path,
) -> None:
    """P0-3：① 模型整篇覆写草稿不得复活更早的 read_artifact 旧本；② 模型 edits 累计改 >6 段必须标脏旧读本。"""
    import hashlib

    df = episode / "02-script.draft.md"
    v1 = _make_script(10, body_pad="旧" * 500)
    v2 = v1.replace("旧" * 500, "新" * 500)
    df.write_text(v2, encoding="utf-8")
    p_draft = str(df.resolve())
    sha_v1 = hashlib.sha256(v1.encode("utf-8")).hexdigest()

    sess = AgentSession(SessionHost(episode, root=root, channel=FakeChannel([]), ephemeral=True), scope_mode="creative", persist=False)
    tr = SessionContextTracker()
    sess._tracker = tr
    tr.script_sync = {
        "path": p_draft, "filename": "02-script.draft.md",
        "last_sync_sha": sha_v1, "last_sync_text": v1,
        "full_read_sha": sha_v1, "full_read_text": v1, "stale": False,
    }
    sess._on_tool_committed("write_episode_file", {"filename": "02-script.draft.md", "content": v2}, {"ok": True, "result": {"written": p_draft}})
    assert tr.script_sync["stale"] is True, "整篇覆写必须把早先的 read_artifact 旧本标脏，不得复活"
    msgs = [
        _user("t1"),
        _call("c1", "read_artifact", path="02-script.draft.md"),
        _tool("c1", _ok_read_payload(p_draft, v1)),
        _user("t2"),
    ]
    aged = age_tool_results(msgs, pin_latest_paths={p_draft}, stale_paths=sess._stale_script_paths())
    assert aged[2]["content"].startswith("[文件已过期｜")

    # ② 模型 edits 累计修改 7 段（>6）同样标脏旧读本
    sf = episode / "02-script.md"
    s_v1 = _make_script(10, body_pad="甲" * 500)
    sf.write_text(s_v1, encoding="utf-8")
    p_script = str(sf.resolve())
    sha_s1 = hashlib.sha256(s_v1.encode("utf-8")).hexdigest()
    tr.script_sync = {
        "path": p_script, "filename": "02-script.md",
        "last_sync_sha": sha_s1, "last_sync_text": s_v1,
        "full_read_sha": sha_s1, "full_read_text": s_v1, "stale": False,
    }
    cur = s_v1
    for i in range(1, SCRIPT_SYNC_MAX_DRIFT_SEGMENTS + 2):
        cur = cur.replace(f"第{i}段原文内容。", f"第{i}段模型改。")
        sf.write_text(cur, encoding="utf-8")
        sess._on_tool_committed(
            "write_episode_file",
            {"filename": "02-script.md", "edits": [{"old": f"第{i}段原文内容。", "new": f"第{i}段模型改。"}]},
            {"ok": True, "result": {"written": p_script}},
        )
    assert tr.script_sync["stale"] is True, "模型 edits 累计改超 6 段后必须标脏旧全量读本"


def test_active_script_path_and_slice_reject_symlink_escape_and_oversize(
    root: Path, episode: Path, monkeypatch,
) -> None:
    """P0-4 + 切片安全：拒绝软链逃逸出当期目录、拒绝越界/记忆/本地凭据、拒绝超 MAX_SLICE_SOURCE_BYTES。"""
    sec = root / "config" / "auth.local.json"
    sec.parent.mkdir(parents=True, exist_ok=True)
    sec.write_text('{"token":"sk-secret-do-not-leak"}', encoding="utf-8")
    (episode / "02-script.md").symlink_to(sec)
    assert active_script_path(episode) is None, "指向期目录外凭据的软链必须被 active_script_path 拒绝"

    # 指向期外普通非凭据文件也必须被 resolved.parent == base 拒绝（专杀同目录护栏缺失）
    outside = root / "outside_note.md"
    outside.write_text("## 段落 1\n配音：期外机密\n", encoding="utf-8")
    (episode / "02-script.md").unlink()
    (episode / "02-script.md").symlink_to(outside)
    assert active_script_path(episode) is None, "指向期外任意普通文件的软链也必须被拒绝"
    (episode / "02-script.md").unlink()
    (episode / "02-script.md").symlink_to(sec)

    # 哪怕曾有草稿同步基准，软链 02-script.md 出现后 _sync_active_script 绝不读取并泄露凭据
    draft = episode / "02-script.draft.md"
    draft.write_text("## 段落 1\n配音：原草稿\n", encoding="utf-8")
    assert active_script_path(episode) == draft.resolve()
    sess = AgentSession(SessionHost(episode, root=root, channel=FakeChannel([]), ephemeral=True), scope_mode="creative", persist=False)
    msgs: list[dict] = [{"role": "system", "content": "S"}]
    sess.messages = msgs
    tr = SessionContextTracker()
    tr.script_sync = {
        "path": str(draft.resolve()), "filename": "02-script.draft.md",
        "last_sync_sha": "old", "last_sync_text": "old",
        "full_read_sha": "", "full_read_text": "", "stale": False,
    }
    sess._sync_active_script(msgs, tr)
    assert all("sk-secret-do-not-leak" not in str(m) for m in msgs)

    # 切片模式同样守住全部安全边界
    ctx = ToolContext(scope="creative", episode_dir=episode, root=root)
    assert not execute_tool("read_artifact", {"path": "../../config/auth.local.json", "query": "token"}, ctx)["ok"]
    assert not execute_tool("read_artifact", {"path": "config/auth.local.json", "area": "repo", "query": "token"}, ctx)["ok"]
    assert not execute_tool("read_artifact", {"path": "02-script.md", "query": "token"}, ctx)["ok"]
    mem = root / "data" / "library" / "memory.md"
    mem.parent.mkdir(parents=True, exist_ok=True)
    mem.write_text("secret memory", encoding="utf-8")
    assert not execute_tool("read_artifact", {"path": "memory.md", "area": "library", "query": "secret"}, ctx)["ok"]

    # 超 MAX_SLICE_SOURCE_BYTES 拒读（用小 monkeypatch 避免真写 10MB 文件）
    import pipeline.agent.tools as tools_mod
    big_txt = episode / "big.txt"
    big_txt.write_text("x" * 200, encoding="utf-8")
    monkeypatch.setattr(tools_mod, "MAX_SLICE_SOURCE_BYTES", 100)
    r_big = execute_tool("read_artifact", {"path": "big.txt", "query": "x"}, ctx)
    assert not r_big["ok"] and "上限" in r_big["error"]
    assert MAX_SLICE_SOURCE_BYTES == 10_000_000


def test_proactive_guard_with_real_usage_anchor_preserves_current_turn_after_unpin(
    root: Path, episode: Path, monkeypatch,
) -> None:
    """P0-5：真实 _LAST_USAGE（0.5 tok/char）下，释放 pinned 后 projected 严格下降，不误砍本回合最新批次。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    sf = episode / "02-script.md"
    sf.write_text("## 段落 1\n配音：t\n", encoding="utf-8")
    _compact_cfg(root, window=40_000, auto=False)  # safe=30k, hard=38k
    old_p = _ok_read_payload(str(sf.resolve()), "a" * 8_000)
    r_cur = "CUR-" + "x" * 19_000 + "-END"
    patch_execute(monkeypatch, lambda n, a, c: {"ok": True, "result": {"data": r_cur}})

    sent: list[list[dict]] = []
    reps = [_call("c2", "read_artifact", path="a.md"), {"role": "assistant", "content": "ok"}]

    def fake_chat(m, tools=None, **kw):
        sent.append(copy.deepcopy(m))
        llm_mod._LAST_USAGE.set({"prompt_tokens": int(sum(cp.message_chars(x) for x in m) * 0.5)})
        return reps.pop(0)

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    convo = [
        {"role": "system", "content": "S"},
        _user("t1"),
        _call("c1", "read_artifact", path="02-script.md"),
        _tool("c1", old_p),
        {"role": "assistant", "content": "R" * 20_000},
        _user("t2"),
    ]
    out = run_tool_loop(convo, ctx=ToolContext(scope="creative", episode_dir=episode, root=root), config=LOOP_CFG, control=build_control(convo))
    assert out["stopped"] == "done"
    req2_tools = [m["content"] for m in sent[1] if m.get("role") == "tool"]
    assert req2_tools[0].startswith("[工具结果已老化｜"), "第一级减重先释放跨回合 pinned"
    assert r_cur in req2_tools[1], "释放 pinned 后 projected 应单调下降，绝不得误砍本回合最新批次"


def test_compact_with_pinned_script_normal_1500_char_summary_not_bloated(
    root: Path, episode: Path, monkeypatch,
) -> None:
    """P1-2：1500 字正常摘要压缩含 24KB pinned 稿件的区间，按发送口径 sent_region 不得误判膨胀。"""
    _compact_cfg(root, window=100_000, tail_ratio=0.05)
    sf = episode / "02-script.md"
    v = "\n".join(f"## 段落 {i}\n配音：{'甲' * 2000}\n" for i in range(1, 13))
    sf.write_text(v, encoding="utf-8")

    script_c = CompactScript(summaries=[{"role": "assistant", "content": "## 1. 目标\n" + "摘要" * 750}])
    _, sess, msgs, tr = _compact_main(root, episode, monkeypatch, script_c)
    msgs.extend([
        _user("读"),
        _call("c1", "read_artifact", path="02-script.md"),
        _tool("c1", _ok_read_payload(str(sf.resolve()), v)),
        {"role": "assistant", "content": "已读"},
        *[m for i in range(12) for m in (_user(f"问{i}"), {"role": "assistant", "content": f"答{i}"})],
    ])
    res = sess.compact(msgs, tracker=tr, root=root, scope="creative", trigger="manual")
    assert res["ok"] is True, res
    assert sess.auto_compact_disabled is False
    # 摘要器输入依然老化，绝不吃 24KB 全文
    body = script_c.summarizer[0]["messages"][1]["content"]
    assert "[工具结果已老化｜" in body and "甲" * 400 not in body


def test_diff_whitespace_heading_delete_slice_edge_cases_short_stale_and_degraded(
    root: Path, episode: Path, monkeypatch,
) -> None:
    """P1-1 / P1-3 / P1-4 / P1-5 全部边界覆盖。"""
    # P1-1：① 仅空行/尾空格差异 → 返回 None，不误标脏
    v1 = "## 章节一\n\n### 子节一\n\n## 段落 1\n配音：甲\n\n## 段落 2\n配音：乙\n"
    assert diff_script_for_sync(v1, v1 + "\n  \n", filename="02-script.md") is None

    # P1-1：② 仅删除章节标题 → inline 模式，不标脏驱逐整篇
    v_del_chap = v1.replace("## 章节一\n\n", "")
    d_chap = diff_script_for_sync(v1, v_del_chap, filename="02-script.md")
    assert d_chap is not None and d_chap.mode == "inline" and "以下为本次变动后的最新原文：" not in d_chap.message

    # P1-1：③ 纯删 1 段 → 不重复列段号、不留悬空冒号
    v_del_seg = v1.replace("## 段落 2\n配音：乙\n", "")
    d_seg = diff_script_for_sync(v1, v_del_seg, filename="02-script.md")
    assert d_seg is not None and d_seg.mode == "inline"
    assert "已删段落：2" in d_seg.message and "变动段落：2" not in d_seg.message
    assert not d_seg.message.rstrip().endswith("：")

    # P1-3：① BOM 稿件与 BOM JSONL；② 中文紧接章节/子节；③ 圆圈数字不崩；④ JSONL 短语不被 id_mode 劫持；⑤ 前导零不误报缺失；⑥ 148a 落区间
    assert slice_segments("\ufeff## 段落 1\n配音：a\n", "1", max_bytes=9999)["matched_segments"] == ["1"]
    assert query_artifact('\ufeff{"id":"F001"}\n{"id":"F002"}\n', "F001,F002", is_jsonl=True, max_bytes=9999)["matched_count"] == 2
    assert [s.kind for s in parse_script_sections("## 章节一\n### 子节一\n## 段落 1\n配音：a\n")] == ["chapter", "subsection", "segment"]
    assert slice_segments("## 段落 ①\n配音：a\n", "1-3", max_bytes=9999)["matched_segments"] == []
    jsonl_phrase = '{"id":"S1","claim":"intro"}\n{"id":"S2","claim":"S1 ending climax"}\n'
    q_phrase = query_artifact(jsonl_phrase, "S1 ending", is_jsonl=True, max_bytes=9999)
    assert q_phrase["match_mode"] == "keyword" and q_phrase["matched_count"] == 1 and "S2" in q_phrase["text"]
    r_pad = slice_segments("## 段落 01\n配音：a\n## 段落 02\n配音：b\n", "1-2", max_bytes=9999)
    assert r_pad["matched_segments"] == ["01", "02"] and r_pad["missing_segments"] == []
    r_sub = slice_segments("## 段落 147\n配音：a\n## 段落 148a\n配音：b\n## 段落 149\n配音：c\n", "147-149", max_bytes=9999)
    assert r_sub["matched_segments"] == ["147", "148a", "149"]

    # P1-4：短稿件（≤4000 字）标脏后同样换 `[文件已过期]`，且二次投影幂等
    p = "/tmp/ep/02-script.md"
    short_msgs = [
        _user("t1"),
        _call("c1", "read_artifact", path="02-script.md"),
        _tool("c1", _ok_read_payload(p, "## 段落 1\n旧短稿")),
        _user("t2"),
    ]
    aged_short = age_tool_results(short_msgs, pin_latest_paths={p}, stale_paths={p})
    assert aged_short[2]["content"].startswith("[文件已过期｜")
    assert age_tool_results(aged_short, pin_latest_paths={p}, stale_paths={p}) == aged_short

    # P1-5：degraded 提前返回时不落盘孤立 _ava_file_sync；aging 与 vision 边界跳过 FILE_SYNC_KEY
    monkeypatch.delenv("AVA_TEST_KEY", raising=False)
    sf = episode / "02-script.md"
    sf.write_text("## 段落 1\n配音：改后\n", encoding="utf-8")
    host = SessionHost(episode, root=root, channel=FakeChannel([]), ephemeral=True)
    sess = AgentSession(host, scope_mode="creative", persist=False)
    tr = SessionContextTracker()
    tr.script_sync = {
        "path": str(sf.resolve()), "filename": "02-script.md",
        "last_sync_sha": "old", "last_sync_text": "## 段落 1\n配音：改前\n",
        "full_read_sha": "", "full_read_text": "", "stale": False,
    }
    msgs_deg: list[dict] = [{"role": "system", "content": "S"}]
    sess.messages = msgs_deg
    deg = sess._assemble(msgs_deg, tr, None, "creative", "问一句", root=root)
    assert deg is not None and deg.get("degraded") is True
    assert not [m for m in msgs_deg if cp.is_file_sync(m)], "degraded 不得落盘孤立 _ava_file_sync"

    # aging & vision 边界跳过孤立的 FILE_SYNC_KEY
    img_msgs = [
        _user("真回合"),
        _call("c1", "read_artifact", path="x.md"),
        _tool("c1", _ok_read_payload("/tmp/x.md", "大" * 5_000)),
        {"role": "tool", "tool_call_id": "v1", "content": "ok", vision.IMAGE_KEY: {"path": "/tmp/a.png"}},
        {"role": "user", "content": "[工作文件更新]", cp.FILE_SYNC_KEY: True},
    ]
    assert age_tool_results(img_msgs)[2]["content"] == img_msgs[2]["content"]
    assert vision.count_turn_images(img_msgs) == 1


def test_desktop_resume_with_preset_host_sid_loads_snapshot_across_compact_and_zero_edit(
    root: Path, episode: Path, monkeypatch,
) -> None:
    """R2-P0-1：桌面端 protocol.py 启动即置 host.sid 且每轮新建 AgentSession，必须仍正常恢复 script_sync 快照。"""
    import hashlib

    _compact_cfg(root, window=100_000, tail_ratio=0.05)
    sf = episode / "02-script.md"
    v1 = "\n".join(f"## 段落 {i}\n配音：第{i}段。" + "甲" * 450 + "\n" for i in range(1, 11))
    sf.write_text(v1, encoding="utf-8")

    # 子场景 A：/compact 压掉旧全量读本 → 模拟桌面端 protocol.py 恢复（host.sid 预置）→ 离线改稿必须检出
    script_c = CompactScript(summaries=[{"role": "assistant", "content": "## 1. 目标\n" + "摘要" * 750}])
    host, sess, msgs, tr = _compact_main(root, episode, monkeypatch, script_c)
    sha1 = hashlib.sha256(v1.encode("utf-8")).hexdigest()
    tr.script_sync = {
        "path": str(sf.resolve()), "filename": "02-script.md",
        "last_sync_sha": sha1, "last_sync_text": v1,
        "full_read_sha": sha1, "full_read_text": v1, "stale": False,
    }
    msgs.extend([
        _user("读"),
        _call("c1", "read_artifact", path="02-script.md"),
        _tool("c1", _ok_read_payload(str(sf.resolve()), v1)),
        {"role": "assistant", "content": "已读"},
        *[m for i in range(12) for m in (_user(f"问{i}"), {"role": "assistant", "content": f"答{i}"})],
    ])
    assert sess.compact(msgs, tracker=tr, root=root, scope="creative", trigger="manual")["ok"]

    # 离线改稿
    v2 = v1.replace("第4段。", "第4段离线改。")
    sf.write_text(v2, encoding="utf-8")

    hd = SessionHost(episode, root=root, channel=FakeChannel([]))
    hd.ensure_lease()
    st = prepare_resume(hd, host.sid)
    assert st["status"] == "resumed"
    hd.sid = host.sid  # 桌面端 protocol.py:701 启动即置 sid
    md = [{"role": "system", "content": "S"}, *st["messages"]]
    hd.bind_main(md)
    trd = SessionContextTracker()
    sd = hd.session(persist=True, scope_mode="creative")
    sd.messages = md
    sd._open_session("creative", trd, root)
    sd._sync_active_script(md, trd)
    assert any("第4段离线改。" in m["content"] for m in md if cp.is_file_sync(m))

    # 子场景 B：模拟桌面端首轮回滚（tracker.script_sync 恢复为空），下一轮新建 AgentSession 重试仍能载入基准
    trd_retry = SessionContextTracker()
    md_retry = [{"role": "system", "content": "S"}, *st["messages"]]
    sd_retry = hd.session(persist=True, scope_mode="creative")
    sd_retry.messages = md_retry
    sd_retry._sync_active_script(md_retry, trd_retry)
    assert any("第4段离线改。" in m["content"] for m in md_retry if cp.is_file_sync(m))

    # 子场景 C：Turn 1 读稿 → Turn 2 人工内联改稿 → 桌面端重启且离线零改动，绝不得误报重复改稿
    sd._finish_turn(
        (len(md), copy.deepcopy(trd)),
        trd,
        {"stopped": "done", "llm_calls": 1, "tool_calls_made": 0, "tool_executions": 0},
        md,
    )
    hd2 = SessionHost(episode, root=root, channel=FakeChannel([]))
    hd2.ensure_lease()
    st2 = prepare_resume(hd2, host.sid)
    hd2.sid = host.sid
    md2 = [{"role": "system", "content": "S"}, *st2["messages"]]
    hd2.bind_main(md2)
    before_syncs = sum(1 for m in md2 if cp.is_file_sync(m))
    trd2 = SessionContextTracker()
    sd2 = hd2.session(persist=True, scope_mode="creative")
    sd2.messages = md2
    sd2._sync_active_script(md2, trd2)
    after_syncs = sum(1 for m in md2 if cp.is_file_sync(m))
    assert after_syncs == before_syncs, "桌面端恢复后离线零改动不得误报重复改稿"


def test_resume_then_immediate_compact_persists_sync_meta_and_clears_evicted_full_read(
    root: Path, episode: Path, monkeypatch,
) -> None:
    """R2-P1-1：--continue 恢复后未发新消息直接 /compact，必须继承同步态、落盘 script_sync_meta 并清理被压掉的 full_read。"""
    import hashlib

    _compact_cfg(root, window=100_000, tail_ratio=0.05)
    sf = episode / "02-script.md"
    v1 = "\n".join(f"## 段落 {i}\n配音：第{i}段。" + "乙" * 450 + "\n" for i in range(1, 11))
    sf.write_text(v1, encoding="utf-8")

    script_c = CompactScript(summaries=[{"role": "assistant", "content": "## 1. 目标\n" + "摘要" * 750}])
    host, sess, msgs, tr = _compact_main(root, episode, monkeypatch, script_c)
    sess._open_session("creative", tr, root)
    sha1 = hashlib.sha256(v1.encode("utf-8")).hexdigest()
    tr.script_sync = {
        "path": str(sf.resolve()), "filename": "02-script.md",
        "last_sync_sha": sha1, "last_sync_text": v1,
        "full_read_sha": sha1, "full_read_text": v1, "stale": False,
    }
    sess._turn_id = "t1"
    for role_m, orig in [
        (_user("读"), "user"),
        (_call("c1", "read_artifact", path="02-script.md"), "assistant"),
        (_tool("c1", _ok_read_payload(str(sf.resolve()), v1)), "tool"),
        ({"role": "assistant", "content": "已读"}, "assistant"),
    ]:
        sess._commit(role_m, orig)
    for i in range(12):
        sess._commit(_user(f"问{i}"), "user")
        sess._commit({"role": "assistant", "content": f"答{i}"}, "assistant")
    sess._finish_turn(
        (1, SessionContextTracker()),
        tr,
        {"stopped": "done", "llm_calls": 1, "tool_calls_made": 1, "tool_executions": 1},
        msgs,
    )

    # 模拟桌面端重启后未发任何新消息，直接手动 /compact
    hd = SessionHost(episode, root=root, channel=FakeChannel([]))
    hd.ensure_lease()
    st = prepare_resume(hd, host.sid)
    assert st["status"] == "resumed"
    hd.sid = host.sid
    md = [{"role": "system", "content": "S"}, *st["messages"]]
    hd.bind_main(md)
    trd = SessionContextTracker()
    assert trd.script_sync == {}
    sd = hd.session(persist=True, scope_mode="creative")
    sd.messages = md
    res = sd.compact(md, tracker=trd, root=root, scope="creative", trigger="manual")
    assert res["ok"] is True, res
    # 旧全量读本已被压出 tail：full_read_* 必须清空，last_sync_* 必须保留
    assert trd.script_sync["last_sync_sha"] == sha1
    assert trd.script_sync["full_read_sha"] == ""
    assert trd.script_sync["full_read_text"] == ""
    assert hd.resume_state["script_sync"]["full_read_sha"] == ""

    # 再重启一次 + 离线改稿，依然能精确检出离线改动且不带旧 full_read 漂移
    v2 = v1.replace("第3段。", "第3段压缩后再离线改。")
    sf.write_text(v2, encoding="utf-8")
    hd2 = SessionHost(episode, root=root, channel=FakeChannel([]))
    hd2.ensure_lease()
    st2 = prepare_resume(hd2, host.sid)
    assert st2["script_sync_meta"]["full_read_sha"] == ""
    assert st2["script_sync"]["last_sync_sha"] == sha1
    hd2.sid = host.sid
    md2 = [{"role": "system", "content": "S"}, *st2["messages"]]
    hd2.bind_main(md2)
    trd2 = SessionContextTracker()
    sd2 = hd2.session(persist=True, scope_mode="creative")
    sd2.messages = md2
    sd2._sync_active_script(md2, trd2)
    assert any("第3段压缩后再离线改。" in m["content"] for m in md2 if cp.is_file_sync(m))


def test_proactive_guard_preserves_image_tokens_when_unpinning_text(
    root: Path, episode: Path, monkeypatch,
) -> None:
    """R2-P1-2：anchor_tokens<=anchor_chars 且含本回合图片时，unpin 文本不得把固定图像 token 一并缩水。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    sf = episode / "02-script.md"
    sf.write_text("## 段落 1\n配音：t\n", encoding="utf-8")
    # window=100k → safe=75k, hard=95k, max_pinned=25k；12 图 = 12 * 2000 = 24k 图像 token
    _compact_cfg(root, window=100_000, auto=False)
    old_p = _ok_read_payload(str(sf.resolve()), "p" * 23_800 + "-PINEND")
    r_b1 = "B1-" + "x" * 15_000 + "-B1END"
    r_b2 = "B2-" + "y" * 38_000 + "-B2END"
    results = iter([
        {"ok": True, "result": {"data": r_b1}},
        {"ok": True, "result": {"data": r_b2}},
    ])
    patch_execute(monkeypatch, lambda n, a, c: next(results))

    monkeypatch.setattr(vision, "count_turn_images", lambda msgs: 12)
    monkeypatch.setattr(vision, "attach_images", lambda msgs, **kw: msgs)

    sent: list[list[dict]] = []
    call_idx = 0

    def fake_chat(m, tools=None, **kw):
        nonlocal call_idx
        call_idx += 1
        sent.append(copy.deepcopy(m))
        if call_idx == 1:
            # Call 1：prefix≈48k chars + 12 图(24k) = 72k <= safe(75k)，保持 pinned；实测 40k + r_b1(15k) = 55k <= 75k
            llm_mod._LAST_USAGE.set({"prompt_tokens": 40_000})
            return _call("c_b1", "read_artifact", path="b1.md")
        if call_idx == 2:
            # Call 2：prefix≈63k chars（24k pinned + 24k 文本 + 15k r_b1）+ 12 图，实测 48k <= 63k（non_text_overhead==0）
            llm_mod._LAST_USAGE.set({"prompt_tokens": 48_000})
            return _call("c_b2", "read_artifact", path="b2.md")
        llm_mod._LAST_USAGE.set({"prompt_tokens": 60_000})
        return {"role": "assistant", "content": "完成"}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    convo = [
        {"role": "system", "content": "S"},
        _user("t1"),
        _call("c1", "read_artifact", path="02-script.md"),
        _tool("c1", old_p),
        {"role": "assistant", "content": "R" * 24_000},
        _user("t2"),
    ]
    out = run_tool_loop(
        convo,
        ctx=ToolContext(scope="creative", episode_dir=episode, root=root),
        config=LOOP_CFG,
        control=build_control(convo),
    )
    assert out["stopped"] == "done"
    # 确认 Call 2 期间 old_p 真实处于 pinned 状态（否则不会走 unpin 缩水路径）
    req2_tools = [m["content"] for m in sent[1] if m.get("role") == "tool"]
    assert "-PINEND" in req2_tools[0], "Call 2 前跨回合主稿件必须处于 pinned 保鲜状态"
    # Call 3 前：unpin 释放 24k pinned（prefix 63k→39k）：
    # - 正确保留 12 图 24k token + 文本缩水 24k*39/63≈14.9k → 38.9k + r_b2(38k) ≈ 76.9k > safe(75k) → 必老化 r_b1、保留 r_b2；
    # - 若错误将图像预算一并缩水：48k*39/63≈29.7k + 38k ≈ 67.7k < 75k → 漏老 r_b1。
    req3_tools = [m["content"] for m in sent[2] if m.get("role") == "tool"]
    assert req3_tools[0].startswith("[工具结果已老化｜"), "跨回合 pinned 已释放"
    assert req3_tools[1].startswith("[工具结果已老化｜"), "保留图像 token 后 projected 超 safe，必须老化较早批次 r_b1"
    assert r_b2 in req3_tools[2], "最新批次 r_b2 仍应完整保留"


def test_diff_leading_blank_line_no_crash_and_reorder_triggers_summary() -> None:
    """R2-P0-2 + R2-P1-4：删首行空行不崩且返回 None；段落对调与跨章挪段触发 summary 标脏，纯删段仍 inline。"""
    # R2-P0-2：首行空行 / 多行空白删除不抛 IndexError 且视为无实质变动
    assert diff_script_for_sync("\n## 段落 1\n配音：甲\n", "## 段落 1\n配音：甲\n", filename="02-script.md") is None
    assert diff_script_for_sync("   \n\n## 段落 1\n配音：甲\n", "## 段落 1\n配音：甲\n", filename="02-script.md") is None

    # R2-P1-4：① 段落对调
    d_swap = diff_script_for_sync(
        "## 段落 1\n配音：甲\n\n## 段落 2\n配音：乙\n",
        "## 段落 2\n配音：乙\n\n## 段落 1\n配音：甲\n",
        filename="02-script.md",
    )
    assert d_swap is not None and d_swap.mode == "summary" and "结构顺序重排" in d_swap.message

    # R2-P1-4：② 跨章节挪段
    d_move = diff_script_for_sync(
        "## 章节一\n\n## 段落 1\n配音：甲\n\n## 段落 2\n配音：乙\n\n## 章节二\n\n## 段落 3\n配音：丙\n",
        "## 章节一\n\n## 段落 1\n配音：甲\n\n## 章节二\n\n## 段落 2\n配音：乙\n\n## 段落 3\n配音：丙\n",
        filename="02-script.md",
    )
    assert d_move is not None and d_move.mode == "summary" and "结构顺序重排" in d_move.message

    # 回归确认：单纯删除 1 段不是重排，仍保持 inline
    d_del = diff_script_for_sync(
        "## 段落 1\n配音：甲\n\n## 段落 2\n配音：乙\n\n## 段落 3\n配音：丙\n",
        "## 段落 1\n配音：甲\n\n## 段落 3\n配音：丙\n",
        filename="02-script.md",
    )
    assert d_del is not None and d_del.mode == "inline" and "结构顺序重排" not in d_del.message


def test_read_artifact_denies_script_sync_and_sigkill_mid_turn_write_recovers(
    root: Path, episode: Path,
) -> None:
    """P2-1 + P2-2：禁止 read_artifact 读 _agent/script-sync；回合中途 write 后强杀恢复不误报人工改稿。"""
    import hashlib

    # P2-1：_agent/script-sync/ 在 READ_DENY_PARTS 中，拒绝被模型直读
    sync_file = episode / "_agent" / "script-sync" / "deadbeef.json"
    sync_file.parent.mkdir(parents=True, exist_ok=True)
    sync_file.write_text('{"path":"x"}', encoding="utf-8")
    ctx = ToolContext(scope="creative", episode_dir=episode, root=root)
    res_deny = execute_tool("read_artifact", {"path": "_agent/script-sync/deadbeef.json"}, ctx)
    assert res_deny["ok"] is False and "script-sync" in res_deny["error"]

    # P2-2：Turn 1 读 V1 正常结束 → Turn 2 write_episode_file(edits) 落盘 V2 并提交 tool 后进程 SIGKILL（无 turn_end）
    sf = episode / "02-script.md"
    v1 = "## 段落 1\n配音：旧台词。\n\n## 段落 2\n配音：保持。\n"
    v2 = "## 段落 1\n配音：模型崩溃前刚改完。\n\n## 段落 2\n配音：保持。\n"
    sf.write_text(v1, encoding="utf-8")

    host1 = SessionHost(episode, root=root, channel=FakeChannel([]))
    host1.ensure_lease()
    sess1 = host1.session(persist=True, scope_mode="creative")
    msgs1: list[dict] = [{"role": "system", "content": "S"}]
    sess1.messages = msgs1
    tr1 = SessionContextTracker()
    sess1._open_session("creative", tr1, root)
    sess1._turn_id = "t1"
    sess1._record({"k": "turn_start", "step_key": "02"})
    sess1._commit(_user("读稿"), "user")
    sess1._commit(_call("c1", "read_artifact", path="02-script.md"), "assistant")
    sess1._commit(_tool("c1", _ok_read_payload(str(sf.resolve()), v1)), "tool")
    sess1._commit({"role": "assistant", "content": "已读"}, "assistant")
    sha1 = hashlib.sha256(v1.encode("utf-8")).hexdigest()
    tr1.script_sync = {
        "path": str(sf.resolve()), "filename": "02-script.md",
        "last_sync_sha": sha1, "last_sync_text": v1,
        "full_read_sha": sha1, "full_read_text": v1, "stale": False,
    }
    sess1._finish_turn(
        (1, SessionContextTracker()),
        tr1,
        {"stopped": "done", "llm_calls": 1, "tool_calls_made": 1, "tool_executions": 1},
        msgs1,
    )

    # Turn 2：模型执行 edits 写盘 V2 并提交工具消息后进程强杀（不调 _finish_turn）
    sess1._turn_id = "t2"
    sess1._record({"k": "turn_start", "step_key": "02"})
    sess1._commit(_user("把第1段改一下"), "user")
    sess1._commit(
        _call("c2", "write_episode_file", filename="02-script.md", edits=[{"old": "旧台词。", "new": "模型崩溃前刚改完。"}]),
        "assistant",
    )
    sf.write_text(v2, encoding="utf-8")
    sess1._commit(_tool("c2", json.dumps({"ok": True, "result": {"written": str(sf.resolve())}}, ensure_ascii=False)), "tool")

    # 重启恢复（模拟桌面端预置 sid）：应自动续演 Turn 2 的 write_episode_file，离线零改动不误报
    host2 = SessionHost(episode, root=root, channel=FakeChannel([]))
    host2.ensure_lease()
    st = prepare_resume(host2, host1.sid)
    assert st["status"] == "resumed"
    host2.sid = host1.sid
    msgs2 = [{"role": "system", "content": "S"}, *st["messages"]]
    host2.bind_main(msgs2)
    tr2 = SessionContextTracker()
    sess2 = host2.session(persist=True, scope_mode="creative")
    sess2.messages = msgs2
    sess2._sync_active_script(msgs2, tr2)
    assert not [m for m in msgs2 if cp.is_file_sync(m)], "崩溃前模型自写 V2 恢复后绝不得误报人工编辑"



