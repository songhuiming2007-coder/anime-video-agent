"""工具结果老化（D65，spec `docs/dev/plans/2026-10-10-tool-result-aging-spec.md` §六）。

纯函数用例（§六 1–9）直接打 `aging.age_tool_results`；组合与会话级用例（10/11/13/14）
走真 session / run_tool_loop，LLM 全用脚本替身，不打真网、不碰真 data/。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

from pipeline.agent import aging, compact as cp
from pipeline.agent import llm as llm_mod
from pipeline.agent import session_log as slog
from pipeline.agent.aging import (
    AGE_HEAD_CHARS,
    AGED_TOOL_MAX_CHARS,
    age_current_turn_tool_results,
    age_tool_results,
)
from pipeline.agent.llm import _WRAPUP_KEY, run_tool_loop
from pipeline.agent.tools import ToolContext
from tests.test_agent_compact_session import Script as CompactScript
from tests.test_agent_compact_session import _cfg as _compact_cfg
from tests.test_agent_compact_session import _main as _compact_main
from tests.test_agent_loop import CFG as LOOP_CFG
from tests.test_agent_loop import Interrupt
from tests.test_agent_loop import Script as LoopScript
from tests.test_agent_loop import build_control, patch_execute
from tests.test_agent_session import (  # noqa: F401 - 夹具按名注入
    FakeChannel,
    _clean_leases,
    _no_real_popen,
    episode,
    root,
)


def _user(text: str, **extra) -> dict:
    return {"role": "user", "content": text, **extra}


def _call(call_id: str, name: str = "read_artifact", *, path: str = "01-topic.md") -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps({"path": path})},
        }],
    }


def _tool(call_id: str, content: str) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def _big(n: int, marker: str = "") -> str:
    """造一个长度恰为 n 的大正文；marker（若给）放在末尾，头部是身份区。"""
    head = '{"ok":true,"result":{"path":"01-topic.md","data":"'
    body = head + "填" * (n - len(head) - len(marker))
    assert len(body) + len(marker) == n
    return body + marker


# ---- §六.1 阈值边界 ----

def test_1_threshold_boundary() -> None:
    """恰 4000 不动、4001 老化（变异① ±1 的杀手）。"""
    exact = _big(AGED_TOOL_MAX_CHARS)
    over = _big(AGED_TOOL_MAX_CHARS + 1)
    for content, expect_aged in ((exact, False), (over, True)):
        msgs = [_user("第一回合"), _call("c1"), _tool("c1", content), _user("第二回合")]
        aged = age_tool_results(msgs)
        if expect_aged:
            assert aged[2]["content"].startswith("[工具结果已老化｜原 4001 字符｜")
        else:
            assert aged[2] is msgs[2], "恰在阈值上的消息必须原样（同一对象）"
            assert aged[2]["content"] == exact


# ---- §六.2 当前回合豁免 ----

def test_2_current_turn_exempt() -> None:
    """最后一条 user 之后的 tool 结果（哪怕 100k）原样保留（变异② 的杀手）。"""
    big = _big(100_000)
    msgs = [_user("本回合"), _call("c1"), _tool("c1", big)]
    aged = age_tool_results(msgs)
    assert aged[2] is msgs[2] and aged[2]["content"] == big


# ---- §六.3 wrapup 边界（红队 F1） ----

def test_3_wrapup_message_is_not_a_turn_boundary() -> None:
    """收尾指令（带 _WRAPUP_KEY）不作边界：本回合大结果不被老化；后面有真 user 则按真 user 划界（变异③ 的杀手）。"""
    big = _big(5_000)
    wrapup = _user("（收尾指令）", **{_WRAPUP_KEY: True})
    msgs = [_user("本回合"), _call("c1"), _tool("c1", big), wrapup]
    aged = age_tool_results(msgs)
    assert aged[2] is msgs[2], "wrapup 之后无真 user：收尾指令不算回合边界，大结果豁免"

    msgs2 = [*msgs, {"role": "assistant", "content": "收尾答复"}, _user("下一回合")]
    aged2 = age_tool_results(msgs2)
    assert aged2[2]["content"].startswith("[工具结果已老化｜"), "wrapup 之后有真 user：按真 user 划界"


# ---- §六.4 单调老化 ----

def test_4_monotone_and_stable_projection() -> None:
    """上一回合大结果老化、小结果不动；同一列表两次投影逐字节相等。"""
    big = _big(60_000)
    small = _tool("c2", '{"ok":true,"result":"小结果"}')
    msgs = [
        _user("回合一"), _call("c1"), _tool("c1", big),
        _user("回合二"), _call("c2"), small,
        _user("回合三"),
    ]
    aged = age_tool_results(msgs)
    assert aged[2]["content"].startswith("[工具结果已老化｜原 60000 字符｜")
    assert aged[5] is small, "小结果不动"
    again = age_tool_results(msgs)
    assert json.dumps(aged, ensure_ascii=False) == json.dumps(again, ensure_ascii=False), "同一输入恒得同一输出"
    twice = age_tool_results(aged)
    assert json.dumps(aged, ensure_ascii=False) == json.dumps(twice, ensure_ascii=False), "单调：已老化不再变"


# ---- §六.5 不变异入参 ----

def test_5_input_not_mutated() -> None:
    """投影后原列表每个对象与调用前逐字节相等（变异④ 的杀手）。"""
    big = _big(50_000)
    msgs = [_user("回合一"), _call("c1"), _tool("c1", big), _user("回合二")]
    snapshot = copy.deepcopy(msgs)
    aged = age_tool_results(msgs)
    assert aged is not msgs
    assert msgs == snapshot
    assert all(aged[i] is msgs[i] for i in (0, 1, 3)), "未被老化的消息复用原对象，不是复制件"
    assert aged[2] is not msgs[2], "被老化的那条是复制件"


# ---- §六.6 占位分文案（红队 F4） ----

def test_6_placeholder_copy_per_tool() -> None:
    """run_pipeline 指向 read_status 且不含「重新调用」；只读工具带工具名；查不到名字落通用文案（变异⑤⑥ 的杀手）。"""
    rp = _big(5_000)
    msgs = [
        _user("回合一"),
        _call("c1", "run_pipeline"), _tool("c1", rp),
        _call("c2", "read_artifact"), _tool("c2", _big(5_000)),
        _tool("orphan", _big(5_000)),   # 修复插入的合成结果：tool_call_id 查不到名字
        _user("回合二"),
    ]
    aged = age_tool_results(msgs)
    assert "该结果来自 run_pipeline，需要最新状态请调 read_status" in aged[2]["content"]
    assert "重新调用" not in aged[2]["content"]
    assert "需要全文请重新调用 read_artifact" in aged[4]["content"]
    assert "需要全文请重新调用同一工具" in aged[5]["content"]
    for i in (2, 4, 5):
        assert f"原 5000 字符" in aged[i]["content"]
        assert aged[i]["content"].endswith(_big(5_000)[:AGE_HEAD_CHARS]), "占位必须保留原文前 300 字符"


def test_6b_bash_placeholder_never_invites_replay() -> None:
    """D77：bash 与 run_pipeline 同为执行型——占位不许出现「重新调用」，指向只读命令重新查看。"""
    msgs = [_user("回合一"), _call("c1", "bash"), _tool("c1", _big(5_000)), _user("回合二")]
    content = age_tool_results(msgs)[2]["content"]
    assert "该结果来自 bash，不要重放原命令" in content
    assert "重新调用" not in content
    assert "原 5000 字符" in content and content.endswith(_big(5_000)[:AGE_HEAD_CHARS])


# ---- §六.7 非 tool 消息免疫 ----

def test_7_non_tool_messages_immune() -> None:
    """大正文 user / assistant 原样保留；assistant 的 tool_calls 参数不动（本 spec 明确不动它）。"""
    big_args = json.dumps({"path": "02-script.md", "content": "稿" * 60_000}, ensure_ascii=False)
    assistant = {
        "role": "assistant", "content": "长回复" * 30_000,
        "tool_calls": [{"id": "c1", "type": "function",
                        "function": {"name": "write_episode_file", "arguments": big_args}}],
    }
    msgs = [_user("旧" * 50_000), assistant, _user("当前回合")]
    aged = age_tool_results(msgs)
    assert aged[0] is msgs[0] and aged[1] is msgs[1]
    assert aged[1]["tool_calls"][0]["function"]["arguments"] == big_args


# ---- §六.8 无 user 消息 ----

def test_8_no_user_message_ages_everything() -> None:
    """整条列表视为「当前回合之前」（防御分支）。"""
    msgs = [{"role": "system", "content": "常驻层"}, _call("c1"), _tool("c1", _big(5_000))]
    aged = age_tool_results(msgs)
    assert aged[0] is msgs[0]
    assert aged[2]["content"].startswith("[工具结果已老化｜")


# ---- §六.9 pre-D52 内容（红队 F3） ----

def test_9_restricted_literal_in_head_is_not_rescrubbed() -> None:
    """含受限字面量的大结果：占位 head = 原文前 300 字符，不额外脱敏（脱敏不是老化的职责，断言层兜底）。

    本用例只锁「老化不引入新内容」：占位里出现的每个字符都来自原文。
    """
    head_zone = '{"ok":true,"path":"03-audio/manifest.json","data":"'
    content = head_zone + "填" * (5_000 - len(head_zone))
    assert "03-audio/manifest.json" in content[:AGE_HEAD_CHARS]
    msgs = [_user("回合一"), _call("c1"), _tool("c1", content), _user("回合二")]
    aged = age_tool_results(msgs)
    placeholder = aged[2]["content"]
    assert placeholder.endswith(content[:AGE_HEAD_CHARS])
    assert "[已脱敏]" not in placeholder, "老化不做脱敏，也不伪造脱敏标记"


# ---- 会话级组合件 ----

def _history_big_then_recent(big: str, *, filler_pairs: int = 10, recent_pairs: int = 2) -> list[dict]:
    """「一条 63.7k 老化结果 + 多条近期小消息」：大结果在较早回合（最后一条 user 之前）才会被老化。

    filler 把切口留在中间（region 非空）；recent 是近回合小消息。小消息 ~3 字符、
    老化占位 ~340 字符、assistant 调用 ~37 字符（CHARS_PER_TOKEN=1，先跑实现再断言切口）。
    """
    msgs: list[dict] = []
    for i in range(filler_pairs):
        msgs += [_user(f"旧{i}"), {"role": "assistant", "content": f"答{i}"}]
    msgs += [_user("开工"), _call("c1"), _tool("c1", big)]
    for i in range(recent_pairs):
        msgs += [_user(f"近{i}"), {"role": "assistant", "content": f"答近{i}"}]
    return msgs


def _compact_once(root: Path, episode: Path, monkeypatch, history: list[dict], summary_text: str):
    """在假仓库里对手造历史跑一次真 `session.compact`（摘要器走替身）。"""
    script = CompactScript(summaries=[{"role": "assistant", "content": summary_text}])
    host, session, messages, tracker = _compact_main(root, episode, monkeypatch, script)
    messages.extend(history)
    result = session.compact(messages, tracker=tracker, root=root, scope="creative",
                             reinject_card="状态卡正文")
    return host, session, messages, script, result


# ---- §六.10 组合：压缩投影之后（D62） ----

def test_10_rebuild_after_compaction_then_age(root: Path, episode: Path, monkeypatch) -> None:
    """先经 rebuild_messages（含 compaction 事件）重建、再老化：不炸；摘要/重注入卡能充当边界。"""
    _compact_cfg(root, window=8_400, tail_ratio=0.05)   # 尾部预算 420：老化占位进尾部、全文进不去
    big = _big(63_698, marker="BIGTAIL")
    host, session, messages, script, result = _compact_once(
        root, episode, monkeypatch, _history_big_then_recent(big), "摘要正文"
    )
    assert result["ok"], result

    loaded = slog.load_session((episode / "session.jsonl").read_bytes(), host.sid)
    rebuilt = slog.rebuild_messages(loaded)
    assert rebuilt[0].get(cp.COMPACT_KEY) == cp.MARK_SUMMARY
    assert any(m.get(cp.COMPACT_KEY) == cp.MARK_CARD for m in rebuilt), "重注入卡重建出来"
    big_msg = next(m for m in rebuilt if m.get("role") == "tool")
    assert big_msg["content"] == big, "重建不动保留尾部的原文"

    aged = age_tool_results(rebuilt)
    summary_aged = next(m for m in aged if isinstance(m, dict) and m.get(cp.COMPACT_KEY) == cp.MARK_SUMMARY)
    assert summary_aged["content"].endswith("摘要正文"), "摘要内容不被老化碰"
    tool_aged = next(m for m in aged if isinstance(m, dict) and m.get("role") == "tool")
    assert tool_aged["content"].startswith("[工具结果已老化｜原 63698 字符｜"), \
        "重建后大结果在最后一条真 user（近1）之前 → 老化投影照常生效（组合不炸）"

    # 摘要/重注入卡充当边界：压缩后尚无新 user 时，带 COMPACT_KEY 的 user 消息就是回合起点
    hand = [
        cp.summary_message("摘要正文"),
        cp.card_message("状态卡正文"),
        _call("c9"), _tool("c9", _big(5_000)), {"role": "assistant", "content": "接着干"},
    ]
    aged_hand = age_tool_results(hand)
    assert aged_hand[3]["content"] == hand[3]["content"], "重注入卡是边界：其后的大结果豁免"
    aged_hand2 = age_tool_results([*hand, _user("新回合")])
    assert aged_hand2[3]["content"].startswith("[工具结果已老化｜"), "真 user 出现后按它划界"


# ---- §六.11 compact 口径（红队 F2a/F2b） ----

def test_11_compact_uses_aged_sizes_for_cut_and_summarizer(root: Path, episode: Path, monkeypatch) -> None:
    """choose_cut 按老化后尺寸计（尾部留下更多）；摘要器 region 里大结果已是占位形态（变异⑦⑧ 的杀手）。"""
    _compact_cfg(root, window=8_400, tail_ratio=0.05)   # 尾部预算 420
    big = _big(63_698, marker="BIGTAIL")
    history = _history_big_then_recent(big)

    # 对拍两把尺（先算清期望值再进断言）：老化后切口留下 tool_big，未老化切口把它挤进摘要区
    budget = 420
    probe = [{"role": "system", "content": "常驻层"}, *history]
    cut_aged = cp.choose_cut(aging.age_tool_results(probe), token_budget=budget, max_messages=20)
    cut_raw = cp.choose_cut(copy.deepcopy(probe), token_budget=budget, max_messages=20)
    assert cut_aged < cut_raw, "夹具必须能区分两把尺：老化后切口更靠前（尾部更长）"
    assert any(m.get("role") == "tool" for m in probe[cut_aged:]), "老化口径：tool_big 进保留尾部"
    assert not any(m.get("role") == "tool" for m in probe[cut_raw:]), "未老化口径：tool_big 被挤出尾部"

    host, session, messages, script, result = _compact_once(root, episode, monkeypatch, history, "摘要正文")
    assert result["ok"], result
    assert result["kept"] == len(probe) - cut_aged, "保留条数按老化后切口"

    request = script.summarizer[0]["messages"]
    body = request[1]["content"]
    assert "[工具结果已老化｜原 63698 字符｜" not in body, "tool_big 在保留尾部，不进摘要区"
    assert "BIGTAIL" not in body and "填" * 100 not in body, "摘要器绝不吃到 63.7k 全文"
    # F2b 的另一面：若 region 没走投影，这里会看见全文——用一条**进摘要区**的大结果锁它
    assert len(script.summarizer) == 1

    assert any(m.get("role") == "tool" and m.get("content") == big for m in messages), \
        "老化后口径下 tool_big 留在保留尾部，全文不动"


def test_11b_summarizer_region_gets_placeholder(root: Path, episode: Path, monkeypatch) -> None:
    """F2b 正对：进摘要区的大结果，摘要器拿到的是占位串而不是全文（变异⑧ 的杀手）。"""
    _compact_cfg(root, window=6_000, tail_ratio=0.05)   # 尾部预算 300：老化占位也进不了尾部
    big_old = _big(20_000, marker="OLDTAIL")
    history = _history_big_then_recent(big_old)
    host, session, messages, script, result = _compact_once(root, episode, monkeypatch, history, "摘要正文")
    assert result["ok"], result
    body = script.summarizer[0]["messages"][1]["content"]
    assert "[工具结果已老化｜原 20000 字符｜" in body, "摘要区里的大结果以占位形态进摘要器"
    assert "OLDTAIL" not in body, "摘要器不吃到被压大结果的全文"

# ---- §六.13 is_bloated 口径（红队 F2 第三处） ----

def test_13_is_bloated_measures_aged_region(root: Path, episode: Path, monkeypatch) -> None:
    """region 全是大结果（老化后 ~1/40）：按老化后尺判膨胀、拒压缩，fail 文案含老化口径（变异⑨ 的杀手）。"""
    _compact_cfg(root, window=100_000, tail_ratio=0.15)   # 预算 15000，尾部上限 20 条
    history = [
        _user("开工"),
        *[m for i in range(5) for m in (_call(f"c{i}"), _tool(f"c{i}", _big(10_000, marker=f"T{i}")))],
        *[m for i in range(11) for m in (_user(f"近{i}"), {"role": "assistant", "content": f"答{i}"})],
    ]
    summary_text = "摘" * 3_000

    # 先证明夹具区分两把尺
    probe = [{"role": "system", "content": "常驻层"}, *history]
    aged_probe = aging.age_tool_results(probe)
    cut = cp.choose_cut(aged_probe, token_budget=15_000, max_messages=20)
    aged_region, raw_region = aged_probe[1:cut], probe[1:cut]
    assert cp.is_bloated(summary_text, aged_region) is True, "老化后 region ~2k，3k 摘要判膨胀"
    assert cp.is_bloated(summary_text, raw_region) is False, "未老化 region ~50k，同一摘要不判膨胀"

    script = CompactScript(summaries=[{"role": "assistant", "content": summary_text}])
    host, session, messages, tracker = _compact_main(root, episode, monkeypatch, script)
    snapshot = copy.deepcopy(history)
    messages.extend(history)
    result = session.compact(messages, tracker=tracker, root=root, scope="creative")
    assert result["ok"] is False and result["reason"] == "bloated"
    assert "老化" in result["text"] and "历史未改动" in result["text"], "fail 文案按老化口径说人话"
    assert messages[1:] == snapshot, "护栏拒压缩：历史不动"


# ---- §六.14 与 llm 集成（含 F1 回归锁） ----

def test_14_run_tool_loop_ages_across_turns_but_wrapup_sees_fresh_result(
    root: Path, monkeypatch,
) -> None:
    """两回合脚本：第二回合首请求里上一回合的 64k 结果已占位、内存 convo 原文一字未动；
    中断触发 _wrapup 后，收尾请求里本回合刚拿到的大结果仍是全文（红队 F1）。
    """
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    big1 = "上回合大结果" + "填" * 64_000
    big2 = "本回合大结果" + "填" * 64_000
    calls = iter([
        {"ok": True, "result": {"data": big1}},
        {"ok": True, "result": {"data": big2}},
    ])
    patch_execute(monkeypatch, lambda name, args, ctx: next(calls))

    # 回合一：user → 工具调用(64k 结果) → 文本收尾
    convo: list[dict] = [{"role": "system", "content": "常驻层"}, _user("回合一")]
    script1 = LoopScript([
        _call("c1"),
        {"role": "assistant", "content": "回合一完成"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script1)
    control1 = build_control(convo)
    out1 = run_tool_loop(convo, ctx=ToolContext(scope="creative", root=root),
                         config=LOOP_CFG, control=control1)
    assert out1["stopped"] == "done"
    req2_tools = [m for m in script1.requests[1]["messages"] if m.get("role") == "tool"]
    assert len(req2_tools) == 1 and big1 in req2_tools[0]["content"], "当回合大结果全量发送（豁免）"

    # 回合二：新 user → 又一次大工具结果 → 模型请求被中断 → wrapup 收尾
    convo.append(_user("回合二"))
    script2 = LoopScript([
        _call("c2"),
        KeyboardInterrupt(),
        {"role": "assistant", "content": "收尾总结"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script2)
    control2 = build_control(convo, interrupt=Interrupt())
    out2 = run_tool_loop(convo, ctx=ToolContext(scope="creative", root=root),
                         config=LOOP_CFG, control=control2)
    assert out2["stopped"] == "interrupted" and out2["wrapup"] == "ok", out2["error"]

    turn2_first = script2.requests[0]["messages"]
    aged_tool = next(m for m in turn2_first if m.get("role") == "tool")
    assert aged_tool["content"].startswith("[工具结果已老化｜原 "), "跨回合：上一回合大结果已占位"
    assert big1 not in aged_tool["content"]

    wrapup_req = script2.requests[-1]
    assert wrapup_req["tool_choice"] == "none"
    wrapup_tools = [m for m in wrapup_req["messages"] if m.get("role") == "tool"]
    assert any(big2 in m["content"] for m in wrapup_tools), "F1：收尾请求里本回合刚拿到的大结果仍是全文"
    aged_in_wrapup = next(m for m in wrapup_tools if m["content"].startswith("[工具结果已老化"))
    assert big1 not in aged_in_wrapup["content"], "上回合的老化结果在收尾里照样占位"
    # 替身绕过了真 chat_complete 的 _wire_messages，剥离在这里显式补做后再断言
    wired = llm_mod._wire_messages(wrapup_req["messages"], "reasoning")
    assert all(_WRAPUP_KEY not in m for m in wired), "内部标记不进请求体"

    # 落盘原文一字未动（loop 级证据：commit 进 convo 的就是会写盘的对象，投影从不改写它）
    on_disk_tools = [m for m in convo if m.get("role") == "tool"]
    assert any(m["content"].endswith(big1) or big1 in m["content"] for m in on_disk_tools)
    assert any(big2 in m["content"] for m in on_disk_tools)


# ---- 回合内防爆仓护栏 ----

def test_15_intra_turn_aging_ages_oldest_batches_first_and_preserves_newest() -> None:
    """age_current_turn_tool_results 优先保留最新 1 批，按从早到晚老化到 target_chars 即停，且不改原列表。"""
    old = _big(8_000, marker="OLD")
    b1 = _big(8_000, marker="B1")
    b2 = _big(8_000, marker="B2")
    b3 = _big(8_000, marker="B3")
    msgs = [
        _user("上回合"), _call("c0"), _tool("c0", old),
        _user("本回合"),
        _call("c1"), _tool("c1", b1),
        _call("c2"), _tool("c2", b2),
        _call("c3"), _tool("c3", b3),
    ]
    snapshot = copy.deepcopy(msgs)

    # 总字数在老回合老化后约 24k，压到 18k 只需老化 B1，不碰 B2/B3
    aged_early, count_early = age_current_turn_tool_results(msgs, keep_recent_batches=1, target_chars=18_000)
    assert count_early == 1
    assert aged_early[2]["content"].startswith("[工具结果已老化｜"), "跨回合旧结果必老化"
    assert aged_early[5]["content"].startswith("[工具结果已老化｜"), "本回合最老批 B1 老化"
    assert aged_early[7]["content"] == b2, "达到目标即停，不动 B2"
    assert aged_early[9]["content"] == b3, "最新批 B3 原样保留"

    # 不给 target_chars 时老化除最新 1 批外的全部较早批
    aged_keep1, count_keep1 = age_current_turn_tool_results(msgs, keep_recent_batches=1)
    assert count_keep1 == 2
    assert aged_keep1[5]["content"].startswith("[工具结果已老化｜")
    assert aged_keep1[7]["content"].startswith("[工具结果已老化｜")
    assert aged_keep1[9]["content"] == b3

    # keep_recent_batches=0（紧急兜底/超限收尾）允许老化本回合全部大结果
    aged_all, count_all = age_current_turn_tool_results(msgs, keep_recent_batches=0)
    assert count_all == 3
    assert all(aged_all[i]["content"].startswith("[工具结果已老化｜") for i in (5, 7, 9))
    assert msgs == snapshot, "纯函数不得变异入参"


def test_16_proactive_intra_turn_guard_fires_before_window_overflow(root: Path, monkeypatch) -> None:
    """单回合多轮连续抓大结果超过窗口 75% 时，主动老化本回合较早轮次、保留最新批，且 convo 原文不动。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    _compact_cfg(root, window=10_000, auto=False)  # 75% = 7,500
    r1 = "ROUND1-" + "填" * 6_000 + "-R1TAIL"
    r2 = "ROUND2-" + "填" * 6_000 + "-R2TAIL"
    results = iter([{"ok": True, "result": {"data": r1}}, {"ok": True, "result": {"data": r2}}])
    patch_execute(monkeypatch, lambda name, args, ctx: next(results))

    script = LoopScript([
        _call("c1", path="p1.md"),
        _call("c2", path="p2.md"),
        {"role": "assistant", "content": "已完成"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script)
    convo: list[dict] = [{"role": "system", "content": "S"}, _user("开始抓")]
    notices: list[str] = []
    control = build_control(convo)
    control.on_context_guard = notices.append

    out = run_tool_loop(convo, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=control)
    assert out["stopped"] == "done" and out["final"]["content"] == "已完成"
    assert len(notices) == 1 and "较早" in notices[0]

    req3_tools = [m["content"] for m in script.requests[2]["messages"] if m.get("role") == "tool"]
    assert req3_tools[0].startswith("[工具结果已老化｜"), "第 1 批超过安全线后已主动老化"
    assert "-R1TAIL" not in req3_tools[0]
    assert r2 in req3_tools[1], "最新第 2 批保持原文"

    raw_tools = [m["content"] for m in convo if m.get("role") == "tool"]
    assert r1 in raw_tools[0] and r2 in raw_tools[1], "会话原历史保持原文不动"


def test_17_reactive_400_overflow_recovery_in_loop(root: Path, monkeypatch) -> None:
    """即使模型未登记窗口（或单批骤爆），遇输入超限 400 会自动逐级老化本回合结果并重试成功。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    unknown_cfg = llm_mod.LLMConfig(base_url=LOOP_CFG.base_url, model="unlisted-model", api_key="k")
    r1 = "FIRST-" + "填" * 10_000
    r2 = "SECOND-" + "填" * 10_000
    results = iter([{"ok": True, "result": {"data": r1}}, {"ok": True, "result": {"data": r2}}])
    patch_execute(monkeypatch, lambda name, args, ctx: next(results))

    seen_requests: list[list[dict]] = []
    call_idx = 0

    def fake_chat(messages, tools=None, **kw):
        nonlocal call_idx
        call_idx += 1
        seen_requests.append(copy.deepcopy(messages))
        if call_idx == 1:
            return _call("c1", path="p1.md")
        if call_idx == 2:
            return _call("c2", path="p2.md")
        tool_chars = sum(len(str(m.get("content") or "")) for m in messages if m.get("role") == "tool")
        # 故意卡在 8,000：keep_recent_batches=1（10.4k）仍超限，必须再降到 keep_recent_batches=0（~0.8k）才放行
        if tool_chars > 8_000:
            raise llm_mod.LLMError(
                'LLM HTTP 400: {"error":{"code":400,"message":"The input token count exceeds the maximum '
                'number of tokens allowed (1048576); input token count: 1194489."}}'
            )
        return {"role": "assistant", "content": "逐级减重后成功"}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    convo: list[dict] = [{"role": "system", "content": "S"}, _user("开工")]
    notices: list[str] = []
    control = build_control(convo)
    control.on_context_guard = notices.append

    out = run_tool_loop(convo, ctx=ToolContext(scope="creative", root=root), config=unknown_cfg, control=control)
    assert out["stopped"] == "done" and out["final"]["content"] == "逐级减重后成功"
    assert len(notices) == 2 and "较早轮次" in notices[0] and "本回合全部" in notices[1]
    assert len(seen_requests) == 5, "第3轮原样400 -> keep1仍400 -> keep0通过"
    raw_tools = [m["content"] for m in convo if m.get("role") == "tool"]
    assert r1 in raw_tools[0] and r2 in raw_tools[1]


def test_18_overflow_wrapup_ages_current_turn_to_avoid_double_400(root: Path, monkeypatch) -> None:
    """主请求因上下文超限 400 彻底失败进入收尾时，收尾请求主动老化本回合全量工具结果，避免二次 400。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    big = "本回合超高结果-" + "填" * 20_000 + "-TOOBIG"
    patch_execute(monkeypatch, lambda name, args, ctx: {"ok": True, "result": {"data": big}})
    seen: list[dict] = []

    def fake_chat(messages, tools=None, tool_choice=None, **kw):
        seen.append({"messages": copy.deepcopy(messages), "tool_choice": tool_choice})
        if len(seen) == 1:
            return _call("c1", path="p1.md")
        if tool_choice == "none":
            tool_contents = [m["content"] for m in messages if m.get("role") == "tool"]
            assert tool_contents and tool_contents[0].startswith("[工具结果已老化｜"), "超限收尾必把本回合大结果也占位"
            assert "TOOBIG" not in tool_contents[0]
            return {"role": "assistant", "content": "已安全收尾"}
        raise llm_mod.LLMError(
            "LLM HTTP 400: The input token count exceeds the maximum number of tokens allowed (1048576); "
            "input token count: 1187895."
        )

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    convo: list[dict] = [{"role": "system", "content": "S"}, _user("开始")]
    out = run_tool_loop(convo, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=build_control(convo))
    assert out["stopped"] == "error" and out["wrapup"] == "ok"
    assert out["final"]["content"] == "已安全收尾"
    assert big in next(m["content"] for m in convo if m.get("role") == "tool"), "会话原始工具结果不丢失"


def test_19_manual_compact_on_single_turn_ages_tool_results_for_summarizer(
    root: Path, episode: Path, monkeypatch,
) -> None:
    """单回合海量抓取报错停住后，紧接着手动 /compact 应把当前回合已落史的大工具结果先老化再送摘要器。"""
    _compact_cfg(root, window=100_000, tail_ratio=0.05)  # 尾部预算 5k、最多 20 条
    history: list[dict] = [_user("单回合连抓 25 批")]
    for i in range(25):
        history.extend([_call(f"c{i}"), _tool(f"c{i}", _big(10_000, marker=f"M{i:02d}"))])

    script = CompactScript(summaries=[{"role": "assistant", "content": "单回合压缩摘要"}])
    host, session, messages, tracker = _compact_main(root, episode, monkeypatch, script)
    messages.extend(history)
    result = session.compact(messages, tracker=tracker, root=root, scope="creative", trigger="manual")
    assert result["ok"], result
    body = script.summarizer[0]["messages"][1]["content"]
    assert body.count("[工具结果已老化｜原 10000 字符｜") >= 5
    assert "M00" not in body and "M05" not in body, "摘要器绝不吃到 10k 全文原文"


def test_20_intra_turn_aging_ignores_trailing_unpaired_tool_call() -> None:
    """末尾悬着未配对 tool_calls 时不产生空批占位，避免多砍一批真实保留结果。"""
    b1 = _big(8_000, marker="B1")
    b2 = _big(8_000, marker="B2")
    msgs = [
        _user("本回合"),
        _call("c1"), _tool("c1", b1),
        _call("c2"), _tool("c2", b2),
        _call("c3"),
    ]
    aged, count = age_current_turn_tool_results(msgs, keep_recent_batches=1)
    assert count == 1
    assert aged[2]["content"].startswith("[工具结果已老化｜")
    assert aged[4]["content"] == b2, "真实最新批 B2 必须保留"


def test_21_proactive_guard_with_usage_anchor_overhead_and_monotone_sticky(root: Path, monkeypatch) -> None:  # noqa: F811
    """P1-1/P1-2：usage_anchor 含开销时按 75% 老化较早批；75%–95% 间保留最新批，仅 >95% 硬上限才降级 k=0。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    _compact_cfg(root, window=100_000, auto=False)  # safe_tokens = 75,000, hard_tokens = 95,000
    r1 = "R1-" + "填" * 20_000 + "-R1END"
    r2 = "R2-" + "填" * 20_000 + "-R2END"
    r3 = "R3-" + "填" * 45_000 + "-R3END"
    r4 = "R4-" + "填" * 60_000 + "-R4END"
    results = iter([
        {"ok": True, "result": {"data": r1}},
        {"ok": True, "result": {"data": r2}},
        {"ok": True, "result": {"data": r3}},
        {"ok": True, "result": {"data": r4}},
    ])
    patch_execute(monkeypatch, lambda name, args, ctx: next(results))

    call_idx = 0
    seen_reqs: list[list[dict]] = []

    def fake_chat(messages, tools=None, **kw):
        nonlocal call_idx
        call_idx += 1
        seen_reqs.append(copy.deepcopy(messages))
        if call_idx == 1:
            llm_mod._LAST_USAGE.set({"prompt_tokens": 35_000})
            return _call("c1", path="p1.md")
        if call_idx == 2:
            # 实测 60k（含 Schema/分词开销 ≈ 39.9k）远高于 20k 纯字数
            llm_mod._LAST_USAGE.set({"prompt_tokens": 60_000})
            return _call("c2", path="p2.md")
        if call_idx == 3:
            llm_mod._LAST_USAGE.set({"prompt_tokens": 60_500})
            return _call("c3", path="p3.md")
        if call_idx == 4:
            llm_mod._LAST_USAGE.set({"prompt_tokens": 86_000})
            return _call("c4", path="p4.md")
        llm_mod._LAST_USAGE.set({"prompt_tokens": 22_000})
        return {"role": "assistant", "content": "完成"}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    convo: list[dict] = [{"role": "system", "content": "S"}, _user("开工")]
    notices: list[str] = []
    control = build_control(convo)
    control.on_context_guard = notices.append

    out = run_tool_loop(convo, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=control)
    assert out["stopped"] == "done" and len(notices) == 2
    assert "较早" in notices[0] and "含最新批次" in notices[1]

    # 第 3 次请求：total_chars(~40k) < safe_tokens(75k)，但 projected(~80k) > 75k → 主动老化 r1、保留 r2
    req3_tools = [m["content"] for m in seen_reqs[2] if m.get("role") == "tool"]
    assert "-R1END" not in req3_tools[0] and req3_tools[0].startswith("[工具结果已老化｜")
    assert r2 in req3_tools[1]

    # 第 4 次请求（r3=45k + non_text ≈ 86k，处于 75%–95%）：r1/r2 不可复活，且刚取回的 r3 必须完整保留
    req4_tools = [m["content"] for m in seen_reqs[3] if m.get("role") == "tool"]
    assert "-R1END" not in req4_tools[0] and "-R2END" not in req4_tools[1]
    assert r3 in req4_tools[2]

    # 第 5 次请求（r4=60k + non_text ≈ 101k > 95k 硬上限）：触发 k=0 保护且发含「含最新批次」的独立提示
    req5_tools = [m["content"] for m in seen_reqs[4] if m.get("role") == "tool"]
    assert all("-R" + f"{i}END" not in req5_tools[i - 1] for i in (1, 2, 3, 4))


def test_21b_single_batch_between_75_and_95_percent_preserves_newest_result(root: Path, monkeypatch) -> None:  # noqa: F811
    """200k 窗口（75%=150k, 95%=190k）历史 125k + 单批新读 30k（总 ~155k < 190k）不得误砍刚读到的最新结果。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    _compact_cfg(root, window=200_000, auto=False)
    draft = "DRAFT-" + "填" * 30_000 + "-DRAFTEND"
    patch_execute(monkeypatch, lambda name, args, ctx: {"ok": True, "result": {"data": draft}})

    call_idx = 0
    seen_reqs: list[list[dict]] = []

    def fake_chat(messages, tools=None, **kw):
        nonlocal call_idx
        call_idx += 1
        seen_reqs.append(copy.deepcopy(messages))
        if call_idx == 1:
            llm_mod._LAST_USAGE.set({"prompt_tokens": 125_000})
            return _call("c1", path="02-script.md")
        llm_mod._LAST_USAGE.set({"prompt_tokens": 155_000})
        return {"role": "assistant", "content": "已读完稿件"}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    convo: list[dict] = [{"role": "system", "content": "S"}, _user("读稿件")]
    notices: list[str] = []
    control = build_control(convo)
    control.on_context_guard = notices.append

    out = run_tool_loop(convo, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=control)
    assert out["stopped"] == "done" and notices == []
    req2_tools = [m["content"] for m in seen_reqs[1] if m.get("role") == "tool"]
    assert draft in req2_tools[0], "75%-95% 区间内模型刚读取的最新批次全文必须完整送达"


def test_22_manual_compact_8_batches_150k_on_1m_window_succeeds(root: Path, episode: Path, monkeypatch) -> None:  # noqa: F811
    """P1-4：1M 窗口单回合 8 批×150k 爆仓后手动 /compact，不得误判为 nothing，也不得把百万字原文放进 tail。"""
    _compact_cfg(root, window=1_048_576, tail_ratio=0.15)  # tail_budget = 157,286
    history: list[dict] = [_user("单回合连抓 8 批大页面")]
    for i in range(8):
        history.extend([
            _call(f"c{i}", path=f"p{i}.md"),
            _tool(f"c{i}", _big(150_000, marker=f"M{i:02d}")),
        ])

    script = CompactScript(summaries=[{"role": "assistant", "content": "8批压缩摘要"}])
    host, session, messages, tracker = _compact_main(root, episode, monkeypatch, script)
    messages.extend(history)
    result = session.compact(messages, tracker=tracker, root=root, scope="creative", trigger="manual")
    assert result["ok"] is True, result
    assert result["compacted"] >= 14
    body = script.summarizer[0]["messages"][1]["content"]
    assert "[工具结果已老化｜原 150000 字符｜" in body
    assert "M00" not in body and "M06" not in body
    tail_chars = sum(cp.message_chars(m) for m in messages[2:])
    assert tail_chars <= 157_286


def test_23_real_http_400_long_body_and_overflow_classifier(root: Path, monkeypatch) -> None:  # noqa: F811
    """P1-3：真实 chat_complete 的 >200B HTTP 400 JSON 能被识别并触发循环自救；覆盖 Responses/413，排除 429 TPM。"""
    import io
    import urllib.error

    # 1) 分类器精确区分上下文超限 vs 429 TPM 限流
    assert llm_mod.is_context_overflow_error(
        llm_mod.LLMError("LLM HTTP 400: Your input exceeds the context window of this model.", status_code=400)
    ) is True
    assert llm_mod.is_context_overflow_error(
        llm_mod.LLMError('LLM HTTP 413: {"error":{"type":"request_too_large"}}', status_code=413)
    ) is True
    assert llm_mod.is_context_overflow_error(
        llm_mod.LLMError(
            "LLM HTTP 429: Request too large for gpt-4o on tokens per min (TPM): Limit 30000, Requested 45000",
            status_code=429,
        )
    ) is False
    assert llm_mod.is_context_overflow_error(
        llm_mod.LLMError("too many tokens per minute", retryable=True)
    ) is False

    # 2) 真实 chat_complete 读取 >200B 错误体并通过 run_tool_loop 降重自救
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    r1 = "F1-" + "填" * 10_000
    r2 = "F2-" + "填" * 10_000
    results = iter([{"ok": True, "result": {"data": r1}}, {"ok": True, "result": {"data": r2}}])
    patch_execute(monkeypatch, lambda name, args, ctx: next(results))

    req_count = 0

    class _OkResp:
        def __init__(self, body: dict) -> None:
            self._b = json.dumps(body).encode("utf-8")
            self.headers = {"Content-Type": "application/json"}

        def read(self) -> bytes:
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def fake_urlopen(request, timeout=None):
        nonlocal req_count
        req_count += 1
        payload = json.loads(request.data.decode("utf-8"))
        msgs = payload["messages"]
        if req_count == 1:
            return _OkResp({"choices": [{"message": _call("c1", path="p1.md")}]})
        if req_count == 2:
            return _OkResp({"choices": [{"message": _call("c2", path="p2.md")}]})
        tool_chars = sum(len(str(m.get("content") or "")) for m in msgs if m.get("role") == "tool")
        if tool_chars > 8_000:
            padding = "x" * 260
            long_json = json.dumps({
                "meta": {"request_id": "req-123", "trace": padding},
                "error": {"code": 400, "message": "The input token count exceeds the maximum number of tokens allowed (1048576)."},
            })
            raise urllib.error.HTTPError(
                request.full_url, 400, "Bad Request", {}, io.BytesIO(long_json.encode("utf-8"))
            )
        return _OkResp({"choices": [{"message": {"role": "assistant", "content": "长400自救成功"}}]})

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    convo: list[dict] = [{"role": "system", "content": "S"}, _user("开工")]
    out = run_tool_loop(
        convo,
        ctx=ToolContext(scope="creative", root=root),
        config=llm_mod.LLMConfig(base_url=LOOP_CFG.base_url, model="unlisted-model", api_key="k"),
        control=build_control(convo),
    )
    assert out["stopped"] == "done" and out["final"]["content"] == "长400自救成功"

    # 3) 可重试 500 包裹超限且已无减重空间时，不得进入 2/4/8s 徒劳重试
    sleeps: list[float] = []
    monkeypatch.setattr(llm_mod, "_sleep", sleeps.append)

    def fail_500_overflow(*_a, **_kw):
        raise llm_mod.LLMError(
            "LLM HTTP 500: maximum context length exceeded", retryable=True, status_code=500
        )

    monkeypatch.setattr(llm_mod, "chat_complete", fail_500_overflow)
    convo2: list[dict] = [{"role": "system", "content": "S"}, _user("裸请求即超限")]
    out2 = run_tool_loop(convo2, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=build_control(convo2))
    assert out2["stopped"] == "error" and sleeps == [] and out2["llm_retries"] == 0


# ---- D175：本回合老化释放对应 dedup 键 + 防无限重读死循环 ----


def test_24_d175_proactive_aging_releases_only_aged_dedup_keys(root: Path, monkeypatch) -> None:  # noqa: F811
    """D175：主动阈值老化仅释放被替换成占位的工具 dedup 键；未老化的小结果与最新批仍继续拦重。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    _compact_cfg(root, window=10_000, auto=False)  # safe_tokens = 7,500
    small_body = "SMALL-OK"
    big1 = "P1-" + "填" * 6_000 + "-P1END"
    big2 = "P2-" + "填" * 6_000 + "-P2END"

    executed_paths: list[str] = []

    def fake_exec(name: str, args: dict, ctx) -> dict:
        p = str(args.get("path", ""))
        executed_paths.append(p)
        if p == "small.md":
            return {"ok": True, "result": {"data": small_body}}
        if p == "p1.md":
            return {"ok": True, "result": {"data": big1}}
        return {"ok": True, "result": {"data": big2}}

    patch_execute(monkeypatch, fake_exec)

    batch1 = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "c_small", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"path": "small.md"})}},
            {"id": "c_p1", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"path": "p1.md"})}},
        ],
    }
    batch3_reread = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "c_p1_again", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"path": "p1.md"})}},
            {"id": "c_small_dup", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"path": "small.md"})}},
            {"id": "c_p2_dup", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"path": "p2.md"})}},
        ],
    }
    script = LoopScript([
        batch1,
        _call("c_p2", path="p2.md"),
        batch3_reread,
        {"role": "assistant", "content": "已重读 p1 并完成"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script)
    convo: list[dict] = [{"role": "system", "content": "S"}, _user("开始核对")]
    out = run_tool_loop(convo, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=build_control(convo))

    assert out["stopped"] == "done"
    # 第 3 次请求里 p1.md 已老化、small.md 与 p2.md 保持原文
    req3_tools = [m["content"] for m in script.requests[2]["messages"] if m.get("role") == "tool"]
    assert small_body in req3_tools[0]
    assert req3_tools[1].startswith("[工具结果已老化｜")
    assert big2 in req3_tools[2]

    # 仅已老化的 p1.md 获准重读；未老化的 small.md 与 p2.md 照旧判重
    assert executed_paths == ["small.md", "p1.md", "p2.md", "p1.md"]
    assert out["duplicates_rejected"] == 2
    by_cid = {m["tool_call_id"]: json.loads(m["content"]) for m in convo if m.get("role") == "tool"}
    assert by_cid["c_p1_again"]["ok"] is True
    assert by_cid["c_small_dup"]["ok"] is False and "上次结果见上文" in by_cid["c_small_dup"]["error"]
    assert by_cid["c_p2_dup"]["ok"] is False and "上次结果见上文" in by_cid["c_p2_dup"]["error"]


def test_25_d175_400_overflow_retry_releases_aged_dedup_keys(root: Path, monkeypatch) -> None:  # noqa: F811
    """D175：400 超限重试触发逐级老化（k=1 与 k=1→k=0）后，对应被老化的工具键释放重读，未老化键仍拦重。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    unknown_cfg = llm_mod.LLMConfig(base_url=LOOP_CFG.base_url, model="unlisted-model", api_key="k")
    r1 = "FIRST-" + "填" * 10_000
    r2 = "SECOND-" + "填" * 10_000

    # 1) k=1 即降至上限以下：仅 p1 被老化释放，最新批 p2 留在上下文仍判重
    executed: list[str] = []

    def fake_exec(name: str, args: dict, ctx) -> dict:
        p = str(args.get("path", ""))
        executed.append(p)
        return {"ok": True, "result": {"data": r1 if p == "p1.md" else r2}}

    patch_execute(monkeypatch, fake_exec)

    step = 0
    k1_tripped = False

    def fake_chat_k1(messages, tools=None, **kw):
        nonlocal step, k1_tripped
        tool_chars = sum(len(str(m.get("content") or "")) for m in messages if m.get("role") == "tool")
        if step == 0:
            step = 1
            return _call("c1", path="p1.md")
        if step == 1:
            step = 2
            return _call("c2", path="p2.md")
        if step == 2:
            # 12,000 卡在 k=1（~10.4k）恰好放行：p1 老化，p2 留原文
            if tool_chars > 12_000 and not k1_tripped:
                k1_tripped = True
                raise llm_mod.LLMError("LLM HTTP 400: maximum context length exceeded", status_code=400)
            step = 3
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "c1_retry", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"path": "p1.md"})}},
                    {"id": "c2_dup", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"path": "p2.md"})}},
                ],
            }
        return {"role": "assistant", "content": "完成"}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat_k1)
    convo: list[dict] = [{"role": "system", "content": "S"}, _user("开工")]
    out = run_tool_loop(convo, ctx=ToolContext(scope="creative", root=root), config=unknown_cfg, control=build_control(convo))

    assert out["stopped"] == "done" and k1_tripped is True
    assert executed == ["p1.md", "p2.md", "p1.md"]
    assert out["duplicates_rejected"] == 1
    by_cid = {m["tool_call_id"]: json.loads(m["content"]) for m in convo if m.get("role") == "tool"}
    assert by_cid["c1_retry"]["ok"] is True
    assert by_cid["c2_dup"]["ok"] is False and "重复调用" in by_cid["c2_dup"]["error"]

    # 2) k=1 仍触发 400、继续降级到 k=0：连最新批 p2 也老化释放，重读 p1 与 p2 均放行
    executed2: list[str] = []

    def fake_exec2(name: str, args: dict, ctx) -> dict:
        p = str(args.get("path", ""))
        executed2.append(p)
        return {"ok": True, "result": {"data": r1 if p == "p1.md" else r2}}

    patch_execute(monkeypatch, fake_exec2)
    step2 = 0
    overflow_hits = 0
    k0_seen_tools: list[str] = []

    def fake_chat_k0(messages, tools=None, **kw):
        nonlocal step2, overflow_hits, k0_seen_tools
        tool_contents = [str(m.get("content") or "") for m in messages if m.get("role") == "tool"]
        tool_chars = sum(len(t) for t in tool_contents)
        if step2 == 0:
            step2 = 1
            return _call("k0_c1", path="p1.md")
        if step2 == 1:
            step2 = 2
            return _call("k0_c2", path="p2.md")
        if step2 == 2:
            # 5,000 逼迫先过 k=1（~10.4k，再 400）再跌到 k=0（~900，放行）
            if tool_chars > 5_000:
                overflow_hits += 1
                raise llm_mod.LLMError("LLM HTTP 400: maximum context length exceeded", status_code=400)
            k0_seen_tools = tool_contents
            step2 = 3
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "k0_c1_retry", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"path": "p1.md"})}},
                    {"id": "k0_c2_retry", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"path": "p2.md"})}},
                ],
            }
        return {"role": "assistant", "content": "完成"}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat_k0)
    convo2: list[dict] = [{"role": "system", "content": "S"}, _user("极限超限")]
    out2 = run_tool_loop(convo2, ctx=ToolContext(scope="creative", root=root), config=unknown_cfg, control=build_control(convo2))
    assert out2["stopped"] == "done" and overflow_hits == 2
    assert len(k0_seen_tools) == 2 and all(t.startswith("[工具结果已老化｜") for t in k0_seen_tools)
    assert executed2 == ["p1.md", "p2.md", "p1.md", "p2.md"]
    assert out2["duplicates_rejected"] == 0


def test_26_d175_aged_reread_cap_stops_infinite_loop_and_resets_on_write(root: Path, monkeypatch) -> None:  # noqa: F811
    """D175：单条超大结果每次立刻触达 hard_tokens (k=0) 老化时，最多释放 MAX_AGED_DEDUP_RELEASES 次，
    第 4 次拦截并给出诚实超限文案（不谎称上次结果见上文）；写入清空 dedup 后恢复配额，且旧下标老化不误伤新读本。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    _compact_cfg(root, window=10_000, auto=False)  # hard_tokens = 9,500
    huge = "HUGE-" + "填" * 12_000 + "-END"
    executed: list[tuple[str, str]] = []

    def fake_exec(name: str, args: dict, ctx) -> dict:
        if name == "write_episode_file":
            executed.append((name, str(args.get("filename", ""))))
            return {"ok": True, "result": {"bytes": 10}}
        p = str(args.get("path", ""))
        executed.append((name, p))
        return {"ok": True, "result": {"data": huge}}

    patch_execute(monkeypatch, fake_exec)

    # MAX_AGED_DEDUP_RELEASES = 2：前 3 次 read_artifact("huge.md") 均放行，第 4 次拦截（不死循环）；
    # 随后 write_episode_file 成功清空去重状态，第 5 次 read_artifact("huge.md") 重新放行。
    assert llm_mod.MAX_AGED_DEDUP_RELEASES == 2
    script = LoopScript([
        _call("h1", path="huge.md"),
        _call("h2", path="huge.md"),
        _call("h3", path="huge.md"),
        _call("h4_blocked", path="huge.md"),
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "w1",
                    "type": "function",
                    "function": {"name": "write_episode_file", "arguments": json.dumps({"filename": "02-script.draft.md", "content": "x"})},
                }
            ],
        },
        _call("h5_after_write", path="huge.md"),
        _call("h6_after_write_reread", path="huge.md"),
        {"role": "assistant", "content": "止损并改用切片"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script)
    convo: list[dict] = [{"role": "system", "content": "S"}, _user("读超大文件")]
    out = run_tool_loop(convo, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=build_control(convo))

    assert out["stopped"] == "done"
    assert executed == [
        ("read_artifact", "huge.md"),
        ("read_artifact", "huge.md"),
        ("read_artifact", "huge.md"),
        ("write_episode_file", "02-script.draft.md"),
        ("read_artifact", "huge.md"),
        ("read_artifact", "huge.md"),
    ]
    assert out["duplicates_rejected"] == 1
    by_cid = {m["tool_call_id"]: json.loads(m["content"]) for m in convo if m.get("role") == "tool"}
    err4 = by_cid["h4_blocked"]["error"]
    assert by_cid["h4_blocked"]["ok"] is False
    assert err4.startswith(llm_mod.DUPLICATE_ERROR_PREFIX)
    assert "上次结果见上文" not in err4, "已被老化移出不得谎称上次结果见上文"
    assert "老化移出" in err4 and "segments" in err4
    assert by_cid["h5_after_write"]["ok"] is True
    assert by_cid["h6_after_write_reread"]["ok"] is True


def test_27_d175_mid_turn_compaction_reconciles_dedup_indices(root: Path, monkeypatch) -> None:  # noqa: F811
    """D175：回合内自动压缩原地截断 convo 后：
    1) 压进摘要的只读键释放，留在 tail（含浅拷贝按 tool_call_id 回落）的键随新下标继续防重且后续老化仍释放；
    2) 压缩前仅老化 1–2 次、尚未耗尽的键在压缩后配额清零（不跨压缩泄漏）；
    3) 压缩前已老化（含已入 aged_exhausted 与仅老化 1 次）但消息留在 tail 复活完整原文的键恢复 dedup 保护；
    4) 压缩前曾人拒的键（None 哨兵）即使更早读本留在 tail 也不被降级为可释放。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    _compact_cfg(root, window=10_000, auto=False)  # safe_tokens = 7,500, hard_tokens = 9,500
    r1 = "C1-" + "填" * 5_000
    r2 = "C2-" + "填" * 5_000
    r3 = "C3-" + "填" * 5_000

    # ---- 1) 基础重映射 + 浅拷贝 tool_call_id 回落 ----
    executed: list[str] = []

    def fake_exec(name: str, args: dict, ctx) -> dict:
        p = str(args.get("path", ""))
        executed.append(p)
        body = r1 if p == "p1.md" else (r2 if p == "p2.md" else r3)
        return {"ok": True, "result": {"data": body}}

    patch_execute(monkeypatch, fake_exec)

    compacted_once = False

    def fake_compact(msgs: list[dict], _hint: int | None):
        nonlocal compacted_once
        # 在拿到 p1 和 p2 后（此时 convo 含 sys, user, a1, t1, a2, t2）原地压掉 a1/t1，
        # 仅保留 a2/t2 并对 t2 做浅拷贝以覆盖 tool_call_id 回落匹配
        tool_ids = [m.get("tool_call_id") for m in msgs if m.get("role") == "tool"]
        if not compacted_once and tool_ids == ["c1", "c2"]:
            compacted_once = True
            msgs[:] = [msgs[0], {"role": "user", "content": "[对话摘要] 含 p1"}, msgs[4], dict(msgs[5])]
            return {"ok": True, "tokens_before": 9000, "tokens_after": 5200}
        return None

    script = LoopScript([
        _call("c1", path="p1.md"),
        _call("c2", path="p2.md"),
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1_after_cmp", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"path": "p1.md"})}},
                {"id": "c2_still_in_tail", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"path": "p2.md"})}},
                {"id": "c3", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"path": "p3.md"})}},
            ],
        },
        _call("c2_after_age", path="p2.md"),
        {"role": "assistant", "content": "完成"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script)
    convo: list[dict] = [{"role": "system", "content": "S"}, _user("开工")]
    control = build_control(convo)
    control.compact = fake_compact

    out = run_tool_loop(convo, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=control)
    assert out["stopped"] == "done" and compacted_once is True
    assert executed == ["p1.md", "p2.md", "p1.md", "p3.md", "p2.md"]
    assert out["duplicates_rejected"] == 1
    by_cid = {m["tool_call_id"]: json.loads(m["content"]) for m in convo if m.get("role") == "tool"}
    assert by_cid["c1_after_cmp"]["ok"] is True
    assert by_cid["c2_still_in_tail"]["ok"] is False and "上次结果见上文" in by_cid["c2_still_in_tail"]["error"]
    assert by_cid["c2_after_age"]["ok"] is True

    # ---- 2) P1-1 漏洞 1：压缩前老化 2 次（未入 aged_exhausted）→ 压缩后配额清零，获满额重读 ----
    huge = "H-" + "填" * 12_000
    ex2: list[str] = []

    def fake_exec2(name: str, args: dict, ctx) -> dict:
        p = str(args.get("path", ""))
        ex2.append(p)
        return {"ok": True, "result": {"data": "ok" if p == "s.md" else huge}}

    patch_execute(monkeypatch, fake_exec2)
    cmp2_done = False

    def fake_compact2(msgs: list[dict], _hint: int | None):
        nonlocal cmp2_done
        tool_ids = [m.get("tool_call_id") for m in msgs if m.get("role") == "tool"]
        if not cmp2_done and tool_ids == ["h1", "h2", "s1"]:
            cmp2_done = True
            msgs[:] = [msgs[0], {"role": "user", "content": "[摘要]"}, msgs[-2], msgs[-1]]
            return {"ok": True, "tokens_before": 9000, "tokens_after": 1000}
        return None

    script2 = LoopScript([
        _call("h1", path="huge.md"),  # 老化 → aged_releases=1
        _call("h2", path="huge.md"),  # 老化 → aged_releases=2（未入 aged_exhausted）
        _call("s1", path="s.md"),     # 触发压缩，把 h1/h2 压进摘要并重置 aged_releases
        _call("h3", path="huge.md"),  # 压缩后第 1 读，老化 → aged_releases=1
        _call("h4", path="huge.md"),  # 压缩后第 2 读，老化 → aged_releases=2
        _call("h5", path="huge.md"),  # 压缩后第 3 读仍放行
        {"role": "assistant", "content": "完成"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script2)
    convo2: list[dict] = [{"role": "system", "content": "S"}, _user("测配额重置")]
    ctrl2 = build_control(convo2)
    ctrl2.compact = fake_compact2
    out2 = run_tool_loop(convo2, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=ctrl2)
    assert out2["stopped"] == "done" and cmp2_done is True
    assert out2["duplicates_rejected"] == 0 and ex2.count("huge.md") == 5

    # ---- 3a) P1-1 漏洞 2（exhausted 尾部复活）：a3 入 aged_exhausted 后留在 tail，复活原文并恢复 dedup ----
    big_a = "A-" + "填" * 6_000
    big_b = "B-" + "填" * 6_000
    big_c = "C-" + "填" * 6_000
    ex3: list[str] = []

    def fake_exec3(name: str, args: dict, ctx) -> dict:
        p = str(args.get("path", ""))
        ex3.append(p)
        data = {"a.md": big_a, "b.md": big_b, "c.md": big_c, "tiny.md": "TINY"}[p]
        return {"ok": True, "result": {"data": data}}

    patch_execute(monkeypatch, fake_exec3)
    cmp3_done = False

    def fake_compact3(msgs: list[dict], _hint: int | None):
        nonlocal cmp3_done
        tool_ids = [m.get("tool_call_id") for m in msgs if m.get("role") == "tool"]
        # b3 后的请求先把 a3 老化入 aged_exhausted 并返回 t1；t1 落史后压缩，保留浅拷贝 a3 + t1 在 tail
        if not cmp3_done and tool_ids and tool_ids[-1] == "t1":
            cmp3_done = True
            idx_a3 = next(i for i, m in enumerate(msgs) if m.get("tool_call_id") == "a3")
            msgs[:] = [
                msgs[0],
                {"role": "user", "content": "[对话摘要] 含 a1/b1/a2/b2/b3"},
                msgs[idx_a3 - 1],
                dict(msgs[idx_a3]),
                msgs[-2],
                msgs[-1],
            ]
            return {"ok": True, "tokens_before": 9000, "tokens_after": 6200}
        return None

    script3 = LoopScript([
        _call("a1", path="a.md"),
        _call("b1", path="b.md"),  # 老化 a1 (rel=1)
        _call("a2", path="a.md"),  # 老化 b1 (rel=1)
        _call("b2", path="b.md"),  # 老化 a2 (rel=2)
        _call("a3", path="a.md"),  # 老化 b2 (rel=2)
        _call("b3", path="b.md"),  # 下轮请求前老化 a3 → a.md 入 aged_exhausted
        _call("t1", path="tiny.md"),
        # 压缩后 a3 原文复活在 tail：重调 a.md 须按「上次结果见上文」拦重；拉入 c1 再次把新下标的 a3 老化
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "a_dup_in_tail", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"path": "a.md"})}},
                {"id": "c1", "type": "function", "function": {"name": "read_artifact", "arguments": json.dumps({"path": "c.md"})}},
            ],
        },
        # 再次老化新下标 a3 后（配额已清零），重读 a.md 应再次放行
        _call("a_after_reage", path="a.md"),
        {"role": "assistant", "content": "完成"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script3)
    convo3: list[dict] = [{"role": "system", "content": "S"}, _user("测尾部复活")]
    ctrl3 = build_control(convo3)
    ctrl3.compact = fake_compact3
    out3 = run_tool_loop(convo3, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=ctrl3)
    assert out3["stopped"] == "done" and cmp3_done is True
    # Req 7（索引 7）是压缩后的首请求：a3 须以完整原文复活
    req_after_cmp_tools = [m["content"] for m in script3.requests[7]["messages"] if m.get("role") == "tool"]
    assert big_a in req_after_cmp_tools[0], "压缩清掉 intra_turn_aged_indices 后 tail 里的 a3 应完整原文复活"
    assert out3["duplicates_rejected"] == 1
    by_cid3 = {m["tool_call_id"]: json.loads(m["content"]) for m in convo3 if m.get("role") == "tool"}
    assert by_cid3["a_dup_in_tail"]["ok"] is False and "上次结果见上文" in by_cid3["a_dup_in_tail"]["error"]
    assert "老化移出" not in by_cid3["a_dup_in_tail"]["error"]
    assert by_cid3["a_after_reage"]["ok"] is True
    assert ex3.count("a.md") == 4

    # ---- 3b) P1-1 漏洞 2（仅老化 1 次、已从 dedup 弹出的消息留在 tail 复活）----
    ex3b: list[str] = []

    def fake_exec3b(name: str, args: dict, ctx) -> dict:
        p = str(args.get("path", ""))
        ex3b.append(p)
        return {"ok": True, "result": {"data": {"a.md": big_a, "b.md": big_b, "tiny.md": "TINY"}[p]}}

    patch_execute(monkeypatch, fake_exec3b)
    cmp3b_done = False

    def fake_compact3b(msgs: list[dict], _hint: int | None):
        nonlocal cmp3b_done
        tool_ids = [m.get("tool_call_id") for m in msgs if m.get("role") == "tool"]
        if not cmp3b_done and tool_ids == ["a1", "b1", "t1"]:
            cmp3b_done = True
            idx_a1 = next(i for i, m in enumerate(msgs) if m.get("tool_call_id") == "a1")
            msgs[:] = [msgs[0], {"role": "user", "content": "[摘要] 含 b1"}, msgs[idx_a1 - 1], msgs[idx_a1], msgs[-2], msgs[-1]]
            return {"ok": True, "tokens_before": 9000, "tokens_after": 6200}
        return None

    script3b = LoopScript([
        _call("a1", path="a.md"),
        _call("b1", path="b.md"),  # 下轮请求前老化 a1 并从 dedup 弹出
        _call("t1", path="tiny.md"),
        _call("a_dup_revived", path="a.md"),  # 压缩后 a1 复活在 tail → 必须重新拦重
        {"role": "assistant", "content": "ok"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script3b)
    convo3b: list[dict] = [{"role": "system", "content": "S"}, _user("测一次老化复活")]
    ctrl3b = build_control(convo3b)
    ctrl3b.compact = fake_compact3b
    out3b = run_tool_loop(convo3b, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=ctrl3b)
    assert out3b["stopped"] == "done" and cmp3b_done is True
    req_revived = [m["content"] for m in script3b.requests[3]["messages"] if m.get("role") == "tool"]
    assert big_a in req_revived[0]
    assert out3b["duplicates_rejected"] == 1 and ex3b == ["a.md", "b.md", "tiny.md"]

    # ---- 4) 人拒哨兵（None）在压缩后不因旧成功副本留在 tail 而被降级为可释放 ----
    review_a_count = 0

    def reject_second_a(name: str, args: dict) -> llm_mod.Decision:
        nonlocal review_a_count
        if name == "read_artifact" and args.get("path") == "a.md":
            review_a_count += 1
            if review_a_count >= 2:
                return llm_mod.Decision(ok=False, provenance="human", reason="禁止再次读取 a.md")
        return llm_mod.Decision(ok=True, provenance="card_free")

    ex4: list[str] = []

    def fake_exec4(name: str, args: dict, ctx) -> dict:
        p = str(args.get("path", ""))
        ex4.append(p)
        return {"ok": True, "result": {"data": {"a.md": big_a, "b.md": big_b, "c.md": big_c}[p]}}

    patch_execute(monkeypatch, fake_exec4)
    cmp4_done = False

    def fake_compact4(msgs: list[dict], _hint: int | None):
        nonlocal cmp4_done
        tool_ids = [m.get("tool_call_id") for m in msgs if m.get("role") == "tool"]
        if not cmp4_done and tool_ids == ["a1", "b1", "a_rej"]:
            cmp4_done = True
            idx_a1 = next(i for i, m in enumerate(msgs) if m.get("tool_call_id") == "a1")
            msgs[:] = [msgs[0], {"role": "user", "content": "[摘要] 含 b1"}, msgs[idx_a1 - 1], msgs[idx_a1], msgs[-2], msgs[-1]]
            return {"ok": True, "tokens_before": 9000, "tokens_after": 6200}
        return None

    script4 = LoopScript([
        _call("a1", path="a.md"),
        _call("b1", path="b.md"),     # 老化 a1 释放 dedup[a]
        _call("a_rej", path="a.md"),  # 第 2 次被 review 拒绝 → dedup[a] = None
        _call("c1", path="c.md"),     # 压缩把 a1 留在 tail；拉入 c1 再次把 a1 老化
        _call("a_must_stay_blocked", path="a.md"),
        {"role": "assistant", "content": "ok"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script4)
    convo4: list[dict] = [{"role": "system", "content": "S"}, _user("测人拒哨兵保底")]
    ctrl4 = build_control(convo4)
    ctrl4.review = reject_second_a
    ctrl4.compact = fake_compact4
    out4 = run_tool_loop(convo4, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=ctrl4)
    assert out4["stopped"] == "done" and cmp4_done is True
    assert review_a_count == 2, "人拒后即使旧读本留在 tail 并再被老化，也不得释放 dedup 二次触发 review"
    assert out4["duplicates_rejected"] == 1 and ex4 == ["a.md", "b.md", "c.md"]


def test_28_d175_clear_dedup_prevents_stale_index_release_and_rejection_stays_blocked(
    root: Path, monkeypatch,
) -> None:  # noqa: F811
    """D175：write_episode_file 清空 dedup 同步清理旧下标映射（旧副本老化或压缩留 tail 均不干扰新周期）；
    被拒绝调用不记入老化释放映射（即使报错正文超 4000 字被老化，仍保持防重不二次弹卡）。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    _compact_cfg(root, window=10_000, auto=False)  # safe_tokens = 7,500
    big_p1 = "P1-" + "填" * 6_000
    executed: list[tuple[str, str]] = []

    def fake_exec(name: str, args: dict, ctx) -> dict:
        if name == "write_episode_file":
            executed.append((name, str(args.get("filename", ""))))
            return {"ok": True, "result": {"bytes": 8}}
        executed.append((name, str(args.get("path", ""))))
        return {"ok": True, "result": {"data": big_p1}}

    patch_execute(monkeypatch, fake_exec)

    # 1a) 读 p1(旧 idx) → 写草稿(清 dedup 与映射) → 再读 p1(新 idx，属最新批未老化) → 老化只替换旧 idx，新 p1 仍在上下文应继续拦重
    script1 = LoopScript([
        _call("p1_old", path="p1.md"),
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "w1",
                    "type": "function",
                    "function": {"name": "write_episode_file", "arguments": json.dumps({"filename": "02-script.draft.md", "content": "v2"})},
                }
            ],
        },
        _call("p1_new", path="p1.md"),
        _call("p1_dup_should_block", path="p1.md"),
        {"role": "assistant", "content": "ok"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script1)
    convo1: list[dict] = [{"role": "system", "content": "S"}, _user("写后再读")]
    out1 = run_tool_loop(convo1, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=build_control(convo1))

    assert out1["stopped"] == "done"
    req4_tools = [m["content"] for m in script1.requests[3]["messages"] if m.get("role") == "tool"]
    assert req4_tools[0].startswith("[工具结果已老化｜")
    assert big_p1 in req4_tools[2]
    assert executed == [
        ("read_artifact", "p1.md"),
        ("write_episode_file", "02-script.draft.md"),
        ("read_artifact", "p1.md"),
    ]
    assert out1["duplicates_rejected"] == 1

    # 1b) 读 p1(写前旧本) → write_episode_file（必须同步清 dedup_index_to_entry）→ 压缩仍将 p1_old 留在 tail →
    # 压缩后重读 p1.md 必须放行（不能因残留旧映射把写前读本复活成 dedup 拦住写后重读）
    executed1b: list[tuple[str, str]] = []

    def fake_exec1b(name: str, args: dict, ctx) -> dict:
        if name == "write_episode_file":
            executed1b.append((name, str(args.get("filename", ""))))
            return {"ok": True, "result": {"bytes": 8}}
        executed1b.append((name, str(args.get("path", ""))))
        return {"ok": True, "result": {"data": "SMALL"}}

    patch_execute(monkeypatch, fake_exec1b)
    cmp1b_done = False

    def fake_compact1b(msgs: list[dict], _hint: int | None):
        nonlocal cmp1b_done
        tool_ids = [m.get("tool_call_id") for m in msgs if m.get("role") == "tool"]
        if not cmp1b_done and tool_ids == ["p1_pre_write", "w1b"]:
            cmp1b_done = True
            # 模拟压缩把写前旧 p1_pre_write 与 w1b 一并留在 tail
            msgs[:] = [msgs[0], {"role": "user", "content": "[摘要]"}, *msgs[2:]]
            return {"ok": True, "tokens_before": 5000, "tokens_after": 2000}
        return None

    script1b = LoopScript([
        _call("p1_pre_write", path="p1.md"),
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "w1b",
                    "type": "function",
                    "function": {"name": "write_episode_file", "arguments": json.dumps({"filename": "02-script.draft.md", "content": "v3"})},
                }
            ],
        },
        _call("p1_post_write_after_cmp", path="p1.md"),
        {"role": "assistant", "content": "ok"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script1b)
    convo1b: list[dict] = [{"role": "system", "content": "S"}, _user("写后压缩再读")]
    ctrl1b = build_control(convo1b)
    ctrl1b.compact = fake_compact1b
    out1b = run_tool_loop(convo1b, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=ctrl1b)
    assert out1b["stopped"] == "done" and cmp1b_done is True
    assert out1b["duplicates_rejected"] == 0
    assert executed1b == [
        ("read_artifact", "p1.md"),
        ("write_episode_file", "02-script.draft.md"),
        ("read_artifact", "p1.md"),
    ]

    # 2) 人拒调用即使拒因超过 4000 字被老化，再次同参调用仍判重、绝不二次问人
    patch_execute(monkeypatch, fake_exec)
    review_calls: list[str] = []

    def reject_big(name: str, args: dict) -> llm_mod.Decision:
        review_calls.append(name)
        if name == "write_note":
            return llm_mod.Decision(ok=False, provenance="human", reason="拒绝原因：" + "长" * 6_000)
        return llm_mod.Decision(ok=True, provenance="card_free")

    script2 = LoopScript([
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "rej1", "type": "function", "function": {"name": "write_note", "arguments": json.dumps({"anime": "A", "content": "x"})}}
            ],
        },
        _call("big_push", path="p2.md"),
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "rej2_dup", "type": "function", "function": {"name": "write_note", "arguments": json.dumps({"anime": "A", "content": "x"})}}
            ],
        },
        {"role": "assistant", "content": "明白"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script2)
    convo2: list[dict] = [{"role": "system", "content": "S"}, _user("试写笔记")]
    ctrl2 = build_control(convo2)
    ctrl2.review = reject_big
    out2 = run_tool_loop(convo2, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=ctrl2)
    assert out2["stopped"] == "done"
    req3_rej_tools = [m["content"] for m in script2.requests[2]["messages"] if m.get("role") == "tool"]
    assert req3_rej_tools[0].startswith("[工具结果已老化｜"), "前置条件：超长拒因 rej1 确实已被老化"
    assert review_calls == ["write_note", "read_artifact"], "被拒调用老化后仍判重，不得再次触发 review"
    assert out2["duplicates_rejected"] == 1


def test_29_d175_side_effect_tools_stay_dedup_blocked_after_aging_and_compaction(
    root: Path, monkeypatch,
) -> None:  # noqa: F811
    """D175（P0-1）：有副作用工具（bash / run_pipeline / fact_add）即使输出超 4000 字被老化或被压缩进摘要，
    也绝不释放 dedup（兑现 aging.py「不要重放原命令」契约），仅只读工具（side_effect=False）允许释放。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    _compact_cfg(root, window=10_000, auto=False)  # safe_tokens = 7,500
    big_out = "OUT-" + "x" * 6_000

    # 1) 本回合老化后，bash / run_pipeline / fact_add 仍保持防重拦截，绝不静默重放
    exec_names: list[str] = []

    def fake_exec(name: str, args: dict, ctx) -> dict:
        exec_names.append(name)
        return {"ok": True, "result": {"ok": True, "stdout": big_out}}

    patch_execute(monkeypatch, fake_exec)

    def tc(cid: str, name: str, args: dict) -> dict:
        return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}

    se_calls = [
        tc("b1", "bash", {"command": "echo row >> out.csv", "description": "追加记录"}),
        tc("rp1", "run_pipeline", {"module": "tts", "args": ["data/episodes/E1"]}),
        tc("fa1", "fact_add", {"anime": "A", "facts": [{"claim": "x"}]}),
    ]
    se_retries = [
        tc("b2", "bash", {"command": "echo row >> out.csv", "description": "追加记录"}),
        tc("rp2", "run_pipeline", {"module": "tts", "args": ["data/episodes/E1"]}),
        tc("fa2", "fact_add", {"anime": "A", "facts": [{"claim": "x"}]}),
    ]
    script1 = LoopScript([
        {"role": "assistant", "content": None, "tool_calls": se_calls},
        _call("r1", path="big.md"),
        {"role": "assistant", "content": None, "tool_calls": se_retries},
        {"role": "assistant", "content": "done"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script1)
    convo1: list[dict] = [{"role": "system", "content": "S"}, _user("执行副作用工具")]
    out1 = run_tool_loop(convo1, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=build_control(convo1))
    assert out1["stopped"] == "done"
    req3_tools = [m["content"] for m in script1.requests[2]["messages"] if m.get("role") == "tool"]
    assert all(req3_tools[i].startswith("[工具结果已老化｜") for i in range(3)), "前置条件：3 条副作用工具结果均已老化"
    assert exec_names == ["bash", "run_pipeline", "fact_add", "read_artifact"]
    assert out1["duplicates_rejected"] == 3

    # 2) 回合内自动压缩压掉更早批次：只读 read_artifact 释放，有副作用 bash / fact_add 仍保持拦重
    exec_names2: list[str] = []

    def fake_exec2(name: str, args: dict, ctx) -> dict:
        exec_names2.append(name)
        return {"ok": True, "result": {"ok": True, "data": "SMALL"}}

    patch_execute(monkeypatch, fake_exec2)
    cmp_done = False

    def fake_compact(msgs: list[dict], _hint: int | None):
        nonlocal cmp_done
        tool_ids = [m.get("tool_call_id") for m in msgs if m.get("role") == "tool"]
        if not cmp_done and tool_ids == ["b_c1", "fa_c1", "ro_c1", "tail_c2"]:
            cmp_done = True
            msgs[:] = [msgs[0], {"role": "user", "content": "[对话摘要]"}, msgs[-2], msgs[-1]]
            return {"ok": True, "tokens_before": 9000, "tokens_after": 1200}
        return None

    script2 = LoopScript([
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                tc("b_c1", "bash", {"command": "echo 1 >> log", "description": "写日志"}),
                tc("fa_c1", "fact_add", {"anime": "A", "facts": [{"claim": "y"}]}),
                tc("ro_c1", "read_artifact", {"path": "p1.md"}),
            ],
        },
        _call("tail_c2", path="p2.md"),
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                tc("b_c2", "bash", {"command": "echo 1 >> log", "description": "写日志"}),
                tc("fa_c2", "fact_add", {"anime": "A", "facts": [{"claim": "y"}]}),
                tc("ro_c2", "read_artifact", {"path": "p1.md"}),
            ],
        },
        {"role": "assistant", "content": "done"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script2)
    convo2: list[dict] = [{"role": "system", "content": "S"}, _user("压缩副作用隔离")]
    ctrl2 = build_control(convo2)
    ctrl2.compact = fake_compact
    out2 = run_tool_loop(convo2, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=ctrl2)
    assert out2["stopped"] == "done" and cmp_done is True
    assert exec_names2 == ["bash", "fact_add", "read_artifact", "read_artifact", "read_artifact"]
    assert out2["duplicates_rejected"] == 2
    by_cid2 = {m["tool_call_id"]: json.loads(m["content"]) for m in convo2 if m.get("role") == "tool"}
    assert by_cid2["b_c2"]["ok"] is False and by_cid2["fa_c2"]["ok"] is False
    assert by_cid2["ro_c2"]["ok"] is True


def test_30_d175_parallel_readonly_aged_exhausted_abort_and_human_tail(
    root: Path, monkeypatch,
) -> None:  # noqa: F811
    """D175（P1-2）：覆盖 PARALLEL_READONLY_TOOLS（web_fetch）全部并发路径：
    1) len(runnable)<=1 与 len(runnable)>1 的 aged_exhausted 透传及非 read_artifact 提示文案；
    2) 并发批中断走 _drain_parallel_abort 仍保留 aged_exhausted 诚实文案；
    3) human_tail 走 _clear_dedup() 同步清零 aged_releases / aged_exhausted。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    _compact_cfg(root, window=10_000, auto=False)  # hard_tokens = 9,500
    huge = "WEB-" + "填" * 12_000

    def wf(cid: str, url: str) -> dict:
        return {"id": cid, "type": "function", "function": {"name": "web_fetch", "arguments": json.dumps({"url": url})}}

    def single_wf(cid: str, url: str) -> dict:
        return {"role": "assistant", "content": None, "tool_calls": [wf(cid, url)]}

    u1 = "https://example.test/huge"

    # ---- 1) len(runnable)<=1 + len(runnable)>1 + 非 read_artifact 文案 ----
    fetched1: list[str] = []

    def fake_exec1(name: str, args: dict, ctx) -> dict:
        url = str(args.get("url", ""))
        fetched1.append(url)
        return {"ok": True, "result": {"text": huge if url == u1 else "OK"}}

    patch_execute(monkeypatch, fake_exec1)
    script1 = LoopScript([
        single_wf("f1", u1),
        single_wf("f2", u1),
        single_wf("f3", u1),  # 下轮请求前老化 → u1 入 aged_exhausted
        # 并发批 A：1 duplicate + 1 runnable（len(runnable) == 1 分支）
        {"role": "assistant", "content": None, "tool_calls": [wf("dup_le1", u1), wf("ok_u2", "https://example.test/2")]},
        # 并发批 B：1 duplicate + 2 runnable（len(runnable) == 2 分支）
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                wf("dup_gt1", u1),
                wf("ok_u3", "https://example.test/3"),
                wf("ok_u4", "https://example.test/4"),
            ],
        },
        {"role": "assistant", "content": "ok"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script1)
    convo1: list[dict] = [{"role": "system", "content": "S"}, _user("并发查网页")]
    out1 = run_tool_loop(convo1, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=build_control(convo1))
    assert out1["stopped"] == "done"
    assert out1["duplicates_rejected"] == 2
    assert fetched1.count(u1) == 3
    by_cid1 = {m["tool_call_id"]: json.loads(m["content"]) for m in convo1 if m.get("role") == "tool"}
    for cid in ("dup_le1", "dup_gt1"):
        err = by_cid1[cid]["error"]
        assert by_cid1[cid]["ok"] is False
        assert err.startswith(llm_mod.DUPLICATE_ERROR_PREFIX)
        assert "老化移出" in err and "缩小单次查询/读取范围" in err
        assert "segments" not in err and "上次结果见上文" not in err
    assert by_cid1["ok_u2"]["ok"] is True and by_cid1["ok_u3"]["ok"] is True and by_cid1["ok_u4"]["ok"] is True

    # ---- 2) _drain_parallel_abort 保留 aged_exhausted 诚实文案 ----
    patch_execute(monkeypatch, fake_exec1)
    script2 = LoopScript([
        single_wf("a_f1", u1),
        single_wf("a_f2", u1),
        single_wf("a_f3", u1),
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                wf("dup_abort", u1),
                wf("abort_r1", "https://example.test/r1"),
                wf("abort_r2", "https://example.test/r2"),
            ],
        },
        {"role": "assistant", "content": "已按中断收尾"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script2)
    convo2: list[dict] = [{"role": "system", "content": "S"}, _user("并发中途停止")]
    ctrl2 = build_control(convo2)

    def interrupt_on_r1(call_id: str, name: str) -> None:
        if call_id == "abort_r1":
            raise KeyboardInterrupt

    ctrl2.on_exec_started = interrupt_on_r1
    out2 = run_tool_loop(convo2, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=ctrl2)
    assert out2["stopped"] == "interrupted"
    by_cid2 = {m["tool_call_id"]: json.loads(m["content"]) for m in convo2 if m.get("role") == "tool"}
    err_abort = by_cid2["dup_abort"]["error"]
    assert by_cid2["dup_abort"]["ok"] is False
    assert "老化移出" in err_abort and "缩小单次查询/读取范围" in err_abort and "上次结果见上文" not in err_abort

    # ---- 3) human_tail 走 _clear_dedup() 清零 aged_releases 与 aged_exhausted ----
    fetched3: list[str] = []

    def fake_exec3(name: str, args: dict, ctx) -> dict:
        url = str(args.get("url", ""))
        fetched3.append(url)
        return {"ok": True, "result": {"text": huge if url == u1 else "OK"}}

    patch_execute(monkeypatch, fake_exec3)
    script3 = LoopScript([
        single_wf("h_f1", u1),
        single_wf("h_f2", u1),
        single_wf("h_f3", u1),  # u1 入 aged_exhausted（aged_releases[u1] == 2）
        # 并发批尾部命中人批 → human_tail 触发 _clear_dedup()
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                wf("ht_ok", "https://example.test/ok"),
                wf("ht_human", "https://example.test/human"),
            ],
        },
        # 若 line 3885 仅做 dedup.clear() 未清 aged_releases，h_after_1 老化后会立即锁死，h_after_2 被判重失败
        single_wf("h_after_1", u1),
        single_wf("h_after_2", u1),
        {"role": "assistant", "content": "完成"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script3)
    convo3: list[dict] = [{"role": "system", "content": "S"}, _user("人批清配额")]
    ctrl3 = build_control(convo3)

    def review_human_tail(name: str, args: dict) -> llm_mod.Decision:
        if args.get("url") == "https://example.test/human":
            return llm_mod.Decision(ok=True, provenance="human")
        return llm_mod.Decision(ok=True, provenance="card_free")

    ctrl3.review = review_human_tail
    out3 = run_tool_loop(convo3, ctx=ToolContext(scope="creative", root=root), config=LOOP_CFG, control=ctrl3)
    assert out3["stopped"] == "done"
    assert out3["duplicates_rejected"] == 0
    assert fetched3.count(u1) == 5
    by_cid3 = {m["tool_call_id"]: json.loads(m["content"]) for m in convo3 if m.get("role") == "tool"}
    assert by_cid3["h_after_1"]["ok"] is True and by_cid3["h_after_2"]["ok"] is True
