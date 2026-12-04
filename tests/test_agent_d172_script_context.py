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

from pipeline.agent import aging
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
)
from pipeline.agent.assembly import SessionContextTracker
from pipeline.agent.llm import run_tool_loop
from pipeline.agent.session import AgentSession, SessionHost, tool_summary
from pipeline.agent.tools import (
    MAX_READ_BYTES,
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

    # 模拟 `--continue` 重启：全新 tracker，离线期间人类再改段落 1
    script_file.write_text(
        v_large.replace("第1段原文内容。", "第1段离线改稿。"),
        encoding="utf-8",
    )
    rebuilt = slog.rebuild_messages(slog.load_session(raw_log, host.sid))
    tracker2 = SessionContextTracker()
    session2 = AgentSession(host, scope_mode="creative", persist=False)
    session2.messages = rebuilt
    session2._assemble(rebuilt, tracker2, None, "creative", "我回来了", root=root)
    new_syncs = [m for m in rebuilt if cp.is_file_sync(m)]
    assert "已有较大变动" in new_syncs[-1]["content"] or "第1段离线改稿。" in new_syncs[-1]["content"]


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

