"""会话内核与 CLI 接线（Spec 9 §7.1 TK-*，PR2）。

全部在 tmp 假仓库里跑：真 `data/` 与真 `session.jsonl` 一律不碰；抓取执行器全部注入替身
（autouse 夹具断言不出现真实 `subprocess.Popen`）。
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from pipeline import paths
from pipeline.agent import cli, session as session_mod
from pipeline.agent.assembly import SessionContextTracker
from pipeline.agent.session import (
    AgentSession,
    HumanAnswer,
    SessionHost,
    TurnInterrupt,
    prepare_resume,
    review_tool_call,
)
from pipeline.agent.session_log import EpisodeLease
from tests.test_agent_tools import make_agent_root

REPO = Path(__file__).resolve().parent.parent
_REAL_POPEN = subprocess.Popen


# ---------------------------------------------------------------------------
# 替身与夹具
# ---------------------------------------------------------------------------


class FakeChannel:
    name = "tty"

    def __init__(self, answers: list[str] | None = None) -> None:
        self.answers = list(answers or [])
        self.shown: list[tuple[str, dict]] = []
        self.requests: list = []

    def show(self, kind: str, payload: dict) -> None:
        self.shown.append((kind, payload))

    def ask(self, request):
        self.requests.append(request)
        decision = self.answers.pop(0) if self.answers else request.options[-1]
        return HumanAnswer(request.request_id, decision, None, "tty", 0.1)

    def text(self) -> str:
        return "\n".join(str(payload.get("text") or payload.get("echo") or "") for _k, payload in self.shown)

    def codes(self) -> list[str]:
        return [str(payload.get("code")) for kind, payload in self.shown if kind == "notice"]


@pytest.fixture(autouse=True)
def _no_real_popen(monkeypatch: pytest.MonkeyPatch):
    """抓取相关用例决不许跑真抓取（§7.1）：任何真实 Popen 当场失败。"""
    def boom(*args, **kwargs):
        raise AssertionError(f"测试里出现了真实 subprocess.Popen: {args!r}")

    monkeypatch.setattr(subprocess, "Popen", boom)


@pytest.fixture(autouse=True)
def _clean_leases():
    EpisodeLease._reset_for_testing()
    yield
    EpisodeLease._reset_for_testing()


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """假仓库根：`paths.ROOT` 与 `paths.DATA` 同时指向 tmp（TK-2 的夹具要求）。"""
    repo = make_agent_root(tmp_path / "repo", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(paths, "ROOT", repo)
    monkeypatch.setattr(paths, "DATA", repo / "data")
    (repo / "data" / "episodes").mkdir(parents=True)
    (repo / "data" / "library").mkdir(parents=True)
    return repo


def make_episode(root: Path, name: str = "01-smoke") -> Path:
    episode = root / "data" / "episodes" / name
    episode.mkdir(parents=True, exist_ok=True)
    (episode / "01-topic.md").write_text("# 选题\n", encoding="utf-8")
    return episode


@pytest.fixture
def episode(root: Path) -> Path:
    return make_episode(root)


def _write_candidates(root: Path, entries: list[dict], ledger: list[dict] | None = None) -> Path:
    incoming = root / "data" / "library" / "incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    (incoming / "candidates.json").write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    (incoming / "fetched.json").write_text(json.dumps(ledger or [], ensure_ascii=False), encoding="utf-8")
    return incoming


def _candidate(title: str, url: str) -> dict:
    return {"title": title, "url": url, "type": "live", "source": "b站", "why": "因为用得上", "found_on": url}


# ---------------------------------------------------------------------------
# TK-1 / TK-4：模型发起的 review 与 acquire fetch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", [
    "review --approve",
    "review --a",
    "review --ap",
    "review --appr",
    "review --appr=1",
    "review --confirm-patch",
    "pipeline.review --ap",
])
def test_tk1_model_initiated_review_with_options_is_rejected(command: str, episode: Path) -> None:
    """TK-1（🔴-1）：模型发起的 `review` 带任何选项一律拒收，人审回调 0 次。"""
    verdict = review_tool_call(
        "run_pipeline", {"command": command}, ep_dir=episode, scope="pipeline", root=None
    )
    assert verdict.action == "reject"
    assert verdict.request is None
    assert "只能生成审片页" in verdict.reason


def test_tk1_plain_review_still_reaches_the_card(episode: Path) -> None:
    """TK-1（另一半）：`review` 本身照常放行（ADR-0030 起免卡）；人的路径不受模型规则影响。"""
    verdict = review_tool_call(
        "run_pipeline", {"command": "review"}, ep_dir=episode, scope="pipeline", root=None
    )
    assert verdict.action == "allow"

    from pipeline.agent.tools import validate_pipeline_command

    ok, _msg, argv = validate_pipeline_command("review --approve", ep_dir=episode)
    assert ok is True and "--approve" in argv, "人经 /run 的路径不变（只拦模型）"


def test_d53_ta7_redo_with_spaces_rejected_before_card(episode: Path) -> None:
    """D53 TA-7：董香二期那条 `tts --redo 2 4 5 8 9 10` 在弹卡前就拒，并给出逗号写法。"""
    verdict = review_tool_call(
        "run_pipeline", {"command": "tts --redo 2 4 5 8 9 10"}, ep_dir=episode,
        scope="pipeline", root=None,
    )
    assert verdict.action == "reject"
    assert verdict.request is None, "不许弹卡让人白批一次"
    assert "tts --redo 2,4,5,8,9,10" in verdict.reason


_D51_SCRIPT = "## 段落 1\n\n配音：她强忍着肉体的排斥。\n\n画面：\n  查询: 便当\n"


def test_d51_tv9_bad_reading_rejected_before_card(episode: Path) -> None:
    """D51 TV-9：读音不成立的纠错（「肉惕」读 rou4 ti4）在弹卡前就拒，人不必为必然被拒的写入点卡。"""
    (episode / "02-script.md").write_text(_D51_SCRIPT, encoding="utf-8")
    verdict = review_tool_call(
        "run_pipeline",
        {"command": "corrections global --word 肉体 --homophone 肉惕 --expect rou4ti3"},
        ep_dir=episode, scope="pipeline", root=None,
    )
    assert verdict.action == "reject" and verdict.request is None
    assert "rou4 ti4" in verdict.reason


def test_d51_tv9_good_reading_card_shows_plan(episode: Path, tmp_path: Path, monkeypatch) -> None:
    """D51 TV-9：成立的全局写入照常弹卡，卡面带写入位置、全局标记、读音核对与本期受影响段。"""
    from pipeline import corrections

    voice = tmp_path / "voice.json"
    voice.write_text(json.dumps({"readings": {}, "pinyin_injections": {}}, ensure_ascii=False, indent=2),
                     encoding="utf-8")
    monkeypatch.setattr(corrections, "VOICE_CONFIG", voice)
    (episode / "02-script.md").write_text(_D51_SCRIPT, encoding="utf-8")
    verdict = review_tool_call(
        "run_pipeline", {"command": "corrections global --word 肉体 --pinyin rou4ti3"},
        ep_dir=episode, scope="pipeline", root=None,
    )
    assert verdict.action == "ask"
    card = verdict.request.card_text
    assert "[全局]" in card and "写读音表（全局 config/voice.json）" in card
    assert "「肉体」→ rou4ti3" in card and "✓ 通过" in card and "本期含该词的段：1" in card


def test_d51_check_subcommand_is_card_free(episode: Path) -> None:
    """`corrections check` 只读（不落盘），免卡；add / global 不免。"""
    verdict = review_tool_call(
        "run_pipeline", {"command": "corrections check --word 绚都 --pinyin xuan4du1"},
        ep_dir=episode, scope="pipeline", root=None,
    )
    assert verdict.action == "allow"


@pytest.mark.parametrize("command", [
    "vindex who 东京喰种 S02E07 --start 19:40 --end 20:05",
    "python -m pipeline.vindex who 东京喰种 S02E07",
])
def test_d54_vindex_who_is_allowed_and_card_free(command: str, episode: Path) -> None:
    """D54 ③（2026-10-09 TP-3/TP-4）：`vindex who` 只读在场索引，放行且免卡（任意 scope）。"""
    for scope in ("creative", "pipeline"):
        verdict = review_tool_call("run_pipeline", {"command": command}, ep_dir=episode, scope=scope, root=None)
        assert verdict.action == "allow", scope


def test_d54_other_vindex_subcommands_unchanged(episode: Path) -> None:
    """已删除的 `scene` 照旧不在放行集。`captions` 跑在云端实例上：ADR-0030 起计费关口在 `cloud up / run`，
    captions 本身免卡。（D59 起 `search` 只读放行免卡，见 tests/test_agentic_ops.py。）"""
    verdict = review_tool_call(
        "run_pipeline", {"command": "vindex captions 东京喰种 S02E07"}, ep_dir=episode, scope="pipeline", root=None
    )
    assert verdict.action == "allow"
    verdict = review_tool_call(
        "run_pipeline", {"command": "vindex scene 东京喰种 S02E07"}, ep_dir=episode, scope="pipeline", root=None
    )
    assert verdict.action == "reject" and "放行清单" in verdict.reason


def test_tk4_acquire_fetch_reachable_after_d43(episode: Path) -> None:
    """TK-4 按 D43 / Spec 17 改写：合表后任意 scope 可提议 `acquire fetch 1`；
    原「pipeline scope 拒收、asset 工具表没有 run_pipeline」语义已废除。ADR-0030 起抓取免卡。"""
    verdict = review_tool_call(
        "run_pipeline", {"command": "acquire fetch 1"}, ep_dir=episode, scope="pipeline", root=None
    )
    assert verdict.action == "allow"  # 合表后合法，不按 scope 拒；ADR-0030 决策 4 抓取免卡


def test_tk9_force_prefix_variants_are_rejected() -> None:
    """TK-9（C-R5）：`--force` 的前缀缩写一律拒；无关的开头不误伤。"""
    from pipeline.agent.tools import validate_pipeline_command

    for bad in ("tts run --force-a", "tts run --forc", "tts run --force-al=1", "cloud down --forc"):
        ok, msg, _argv = validate_pipeline_command(bad)
        assert ok is False, bad
        assert "全量覆盖" in msg or "强行销毁" in msg
    for good in ("tts run --redo 3", "vindex captions --frames-dir /tmp/x"):
        ok, _msg, _argv = validate_pipeline_command(good)
        assert ok is True, good
    # `--f...` 开头但**不是** force 的选项不误伤（前缀判定只认 force/force-all 的前缀）
    ok, msg, _argv = validate_pipeline_command(
        "vindex captions --frames-dir /tmp/x"
    )
    assert ok is True and "全量覆盖" not in msg


# ---------------------------------------------------------------------------
# TK-5：没有人审通道就拒绝运行
# ---------------------------------------------------------------------------


def test_tk5_no_channel_refuses_to_run_the_tool_loop(episode: Path, monkeypatch) -> None:
    """TK-5：不给人审通道构造会话并跑回合 → 抛错，工具零执行。"""
    executed: list[str] = []
    monkeypatch.setattr(
        "pipeline.agent.llm.execute_tool",
        lambda name, args, ctx: executed.append(name) or {"ok": True},
    )
    host = SessionHost(episode, root=None, channel=None)
    session = AgentSession(host, scope_mode="creative", persist=False)
    from pipeline.agent.assembly import SessionContextTracker

    with pytest.raises(RuntimeError, match="没有可用的通道"):
        session.run_turn(
            "看下选题", messages=[], scope="creative", status=None,
            tracker=SessionContextTracker(), root=None,
        )
    assert executed == []


# ---------------------------------------------------------------------------
# TK-2 / TK-3 / TK-3b / TK-3c：提议后核对（D100 起核对、不下载；ADR-0030 起不出卡）
# ---------------------------------------------------------------------------


def _check_scenario(root: Path, episode: Path, answers: list[str], *, write_review: bool = True):
    incoming = _write_candidates(
        root,
        [
            _candidate("新增甲", "https://a.example/1"),
            _candidate("已在台账", "https://a.example/2"),
            _candidate("以前提过未抓", "https://a.example/3"),
            _candidate("新增乙", "https://a.example/4"),
        ],
        ledger=[{"url": "https://a.example/2"}],
    )
    checked: list[list[int]] = []
    review = incoming / "review-20261015T000000Z.md"

    def executor(nos):
        checked.append(nos)
        if write_review:
            review.write_text("| 号 | 结论 |\n|---|---|\n| 1 | 可下载 |\n", encoding="utf-8")
        return {"ok": True, "returncode": 0, "message": "",
                "stdout_tail": f"表略\nREVIEW_FILE {review}\n"}

    channel = FakeChannel(answers)
    host = SessionHost(episode, root=root, channel=channel)
    host.check_executor = executor
    session = AgentSession(host, scope_mode="asset", persist=False)
    outcome = {"ok": True, "result": {"candidates": []}}
    return session, host, channel, checked, incoming, outcome


# 本次 `acquire_propose` 的入参：4 条都在输入里（「以前提过未抓」= 本次又提了、被 propose 按同 URL 跳过的那条；
# 已在台账那条也在输入里，但不核）
_ALL_FOUR = {"candidates": [_candidate("x", f"https://a.example/{n}") for n in (1, 2, 3, 4)]}


def test_tk2_check_runs_once_for_unfetched_candidates_and_never_fetches(root: Path, episode: Path) -> None:
    """TK-2（D100 改写）：清单 4 条（2 新增、1 以前未抓、1 已在台账）→ 不出卡，一次核 3 条，不下载，机器表挂进结果。"""
    session, _host, channel, checked, incoming, outcome = _check_scenario(root, episode, [])
    result = session._post_execute("acquire_propose", _ALL_FOUR, outcome)

    assert channel.requests == [], "核对不出卡"
    assert checked == [[1, 3, 4]]
    review = result["result"]["review"]
    assert review["nos"] == [1, 3, 4] and review["table"].startswith("| 号 | 结论 |")
    assert review["path"].endswith("review-20261015T000000Z.md")
    assert "fetch" not in result["result"], "提议后不再下载（D100 第五节 ①）"
    assert json.loads((incoming / "fetched.json").read_text(encoding="utf-8")) == [{"url": "https://a.example/2"}], \
        "台账不动"


def test_tk2_default_executor_runs_acquire_check_not_fetch(root: Path, episode: Path, monkeypatch) -> None:
    """不注入执行器时走 run_pipeline，命令是 `acquire check <号,号>`，不是 fetch。"""
    from pipeline.agent import tools as tools_mod

    session, host, _channel, _checked, _incoming, outcome = _check_scenario(root, episode, [])
    host.check_executor = None
    seen: list[str] = []
    monkeypatch.setattr(tools_mod, "run_pipeline", lambda cmd, **kw: seen.append(cmd) or {
        "ok": True, "returncode": 0, "message": "", "stdout_tail": ""})
    result = session._post_execute("acquire_propose", _ALL_FOUR, outcome)
    assert seen == ["acquire check 1,3,4"]
    assert result["result"]["review"]["ok"] is True and "table" not in result["result"]["review"]


def test_tk2b_only_this_calls_urls_are_checked(root: Path, episode: Path) -> None:
    """TK-2b（D34）：清单里有历史未抓候选，本轮只提案一条 → 只核这一条，序号取清单位置。"""
    session, _host, _channel, checked, _incoming, outcome = _check_scenario(root, episode, [])
    only_new = {"candidates": [_candidate("新增乙", " https://a.example/4 ")]}  # propose 会 strip
    result = session._post_execute("acquire_propose", only_new, outcome)
    assert checked == [[4]] and result["result"]["review"]["nos"] == [4]


def test_tk2c_same_url_twice_in_one_call_is_checked_once(root: Path, episode: Path) -> None:
    """TK-2c（D34）：同一 URL 在本次输入里出现两次 → 只核一次；输入顺序决定表的顺序。"""
    session, _host, _channel, checked, _incoming, outcome = _check_scenario(root, episode, [])
    twice = {"candidates": [_candidate("乙", "https://a.example/4"), _candidate("甲", "https://a.example/1"),
                            _candidate("乙again", "https://a.example/4")]}
    session._post_execute("acquire_propose", twice, outcome)
    assert checked == [[4, 1]]


@pytest.mark.parametrize("tail", [
    "REVIEW_FILE /etc/passwd\n",                 # 不在 incoming/
    "REVIEW_FILE {inc}/candidates.json\n",        # 在 incoming/ 但不是 review-*.md
    "表\nREVIEW_FILE {inc}/review-x.md\n多一行\n",  # 不是末行
])
def test_tk3_review_path_must_be_a_review_file_in_incoming(root: Path, episode: Path, tail: str) -> None:
    """钩子只认末行指向 incoming/review-*.md 的表；其余不读文件、只回原输出尾巴。"""
    session, host, _channel, _checked, incoming, outcome = _check_scenario(root, episode, [])
    host.check_executor = lambda nos: {"ok": True, "returncode": 0, "message": "m",
                                       "stdout_tail": tail.format(inc=incoming)}
    review = session._post_execute("acquire_propose", _ALL_FOUR, outcome)["result"]["review"]
    assert "table" not in review and review["stdout_tail"]


def test_tk3b_root_mismatch_disables_check(root: Path, episode: Path, monkeypatch) -> None:
    """TK-3b：会话根与素材目录不同源 → 不核对，发 `fetch_disabled_root_mismatch`。"""
    session, host, channel, checked, _incoming, outcome = _check_scenario(root, episode, [])
    other = root / "elsewhere" / "data"
    other.mkdir(parents=True)
    monkeypatch.setattr(paths, "DATA", other)
    result = session._post_execute("acquire_propose", _ALL_FOUR, outcome)

    assert channel.requests == []
    assert "fetch_disabled_root_mismatch" in channel.codes()
    assert checked == []
    assert "review" not in result["result"]


def test_tk3c_unreachable_data_dir_notices_and_continues(root: Path, episode: Path, monkeypatch) -> None:
    """TK-3c：`paths.DATA` 指向不存在的路径 → 不出卡、发 notice，提案结果照常（进程不退）。"""
    session, _host, channel, checked, _incoming, outcome = _check_scenario(root, episode, [])
    monkeypatch.setattr(paths, "DATA", root / "unmounted" / "data")
    result = session._post_execute("acquire_propose", _ALL_FOUR, outcome)

    assert "fetch_disabled_data_unreachable" in channel.codes()
    assert channel.requests == [] and checked == []
    assert result["ok"] is True
    assert "review" not in result["result"]


def _check_turn(root: Path, episode: Path, monkeypatch, channel, *, parallel: bool = True):
    """真 `run_turn` + 真 `acquire_propose`：模型一条回复里提 3 条新候选（+ 一个并行只读调用）。"""
    from pipeline.agent import llm as llm_mod

    monkeypatch.setenv("AVA_TEST_KEY", "k")
    _write_candidates(root, [])
    proposal = [_candidate(f"新{n}", f"https://b.example/{n}") for n in (1, 2, 3)]
    calls = [{"id": "c1", "type": "function", "function": {
        "name": "acquire_propose",
        "arguments": json.dumps({"candidates": proposal}, ensure_ascii=False)}}]
    if parallel:
        calls.append({"id": "c2", "type": "function", "function": {
            "name": "web_fetch", "arguments": json.dumps({"url": "https://b.example/x"})}})
    requests: list[list[dict]] = []

    def scripted(messages, tools=None, **kw):
        requests.append(messages)
        if len(requests) == 1:
            return {"role": "assistant", "content": None, "tool_calls": calls}
        if len(requests) > 5:
            raise AssertionError("模型请求超过 5 次：中断没有停下回合")
        return {"role": "assistant", "content": "收尾"}

    monkeypatch.setattr(llm_mod, "chat_complete", scripted)
    host = SessionHost(episode, root=root, channel=channel)
    lease = host.ensure_lease()
    lease.begin("sid-d35")
    session = AgentSession(host, scope_mode="asset", persist=True)
    messages = _seed_messages()
    outcome = session.run_turn("找素材", messages=messages, scope="asset", status=None,
                               tracker=SessionContextTracker(), root=root)
    return outcome, messages, requests


def test_tk3f_interrupt_during_check_job_marks_interrupted(root: Path, episode: Path, monkeypatch) -> None:
    """TK-3f（D35 / §2.2「job 中」）：核对 job 被中断 → 结果里标 interrupted，整轮停。"""
    from pipeline.agent import session as session_mod_

    def killed(self, nos):
        raise KeyboardInterrupt  # jobs.py 杀组后原样重抛

    monkeypatch.setattr(session_mod_.AgentSession, "_check_executor", killed)
    channel = FakeChannel([])
    outcome, messages, _requests = _check_turn(root, episode, monkeypatch, channel, parallel=False)
    assert outcome["stopped"] == "interrupted"
    assert channel.requests == [], "提案与核对都不出卡"
    tool = next(json.loads(m["content"]) for m in messages if m.get("role") == "tool")
    assert tool["result"]["review"] == {"nos": [1, 2, 3], "status": "interrupted",
                                        "message": "人类中断，核对 job 已被终止"}


# ---------------------------------------------------------------------------
# TK-6 / TK-7：请求号与记账
# ---------------------------------------------------------------------------


def test_tk6_request_id_never_enters_the_tool_result(episode: Path, root: Path) -> None:
    """TK-6（本 PR 能测的那一半）：请求号只出现在通道与会话记录里，从不进 messages。"""
    channel = FakeChannel(["reject"])
    host = SessionHost(episode, root=root, channel=channel, ephemeral=True)
    session = AgentSession(host, scope_mode="creative", persist=False)
    verdict = review_tool_call(  # bash 硬危险仍弹卡（ADR-0030 决策 1）
        "bash", {"command": "rm x", "description": "x"},
        ep_dir=episode, scope="creative", root=root,
    )
    decision = session._review("bash", {"command": "rm x", "description": "x"}, "t1", None, root, None)
    assert decision.ok is False
    assert verdict.request is not None
    assert channel.requests and channel.requests[0].request_id not in json.dumps(
        [decision.reason, decision.feedback], ensure_ascii=False
    )


def test_tk7_channel_accounting(root: Path, episode: Path) -> None:
    """TK-7：`channel` 正确；作废不进 `approvals.jsonl`。（D166 起无检查点卡）"""
    channel = FakeChannel(["approve"])
    host = SessionHost(episode, root=root, channel=channel, ephemeral=True)
    session = AgentSession(host, scope_mode="creative", persist=False)
    session._turn_id = "t1"

    session._review("bash", {"command": "rm x", "description": "x"}, "t1", None, root, None)

    rows = [
        json.loads(line)
        for line in (episode / "_agent" / "approvals.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [row["channel"] for row in rows] == ["tty"]

    # 作废（人审中途被打断）不进 approvals.jsonl：它不是人的决定
    channel2 = FakeChannel([])
    channel2.ask = lambda request: (_ for _ in ()).throw(KeyboardInterrupt())
    host2 = SessionHost(episode, root=root, channel=channel2, ephemeral=True)
    session2 = AgentSession(host2, scope_mode="creative", persist=False)
    with pytest.raises(KeyboardInterrupt):
        session2._review("bash", {"command": "rm x", "description": "x"}, "t1", None, root, None)
    after = (episode / "_agent" / "approvals.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(after) == len(rows)


# ---------------------------------------------------------------------------
# TK-8：期租约
# ---------------------------------------------------------------------------


def test_tk8_lease_handle_is_per_process_and_sid_presence_excludes(
    root: Path, episode: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D157（原 TK-8）：租约句柄同进程复用；整期排他锁已拆，另一进程可拿句柄；同 sid presence 互斥。"""
    # 本用例需要**真的**另一个进程来持锁：临时把 autouse 的 Popen 守卫摘掉
    monkeypatch.setattr(subprocess, "Popen", _REAL_POPEN)
    lease = EpisodeLease.acquire(episode)
    assert EpisodeLease.acquire(episode) is lease, "同进程复用同一对象"

    from pipeline.agent.session_log import claim_sid, release_sid, sid_alive

    holder = subprocess.Popen([sys.executable, "-c", (
        "import sys, time\n"
        "from pipeline.agent.session_log import claim_sid\n"
        f"claim_sid({str(episode)!r}, 'a' * 16)\n"
        "print('held', flush=True)\n"
        "time.sleep(30)\n"
    )], stdout=subprocess.PIPE)
    assert holder.stdout is not None
    try:
        assert holder.stdout.readline().strip() == b"held"
        # 别的 sid 不挡本进程 append；同一 sid 才拒
        assert sid_alive(episode, "a" * 16)
        with pytest.raises(Exception):
            claim_sid(episode, "a" * 16)
    finally:
        holder.kill()
        holder.wait(timeout=5)
    # 死进程的 presence 文件不挡（pid 判活）
    assert not sid_alive(episode, "a" * 16)

    lease.close()
    assert EpisodeLease.acquire(episode) is not None


# ---------------------------------------------------------------------------
# TK-10 ~ TK-13：包装与落盘契约
# ---------------------------------------------------------------------------


def test_tk10_unregistered_direct_call_keeps_legacy_contract(root: Path, episode: Path, monkeypatch) -> None:
    """TK-10：未登记时直接调用包装 → 原地修改传入的 messages 与 tracker、不写 session.jsonl、不取租约。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    from pipeline.agent.assembly import SessionContextTracker

    calls: list[str] = []
    monkeypatch.setattr(
        "pipeline.agent.llm.chat_complete",
        lambda messages, tools=None, **kw: (calls.append("x"),
                                            {"role": "assistant", "content": "好"})[1],
    )
    messages: list[dict] = []
    tracker = SessionContextTracker()
    status = cli.inspect_episode(episode)
    cli._dispatch_agent_turn("甲", messages, episode, "creative", status, root=root, tracker=tracker)

    assert calls, "包装真的跑了"
    assert any(m.get("content") == "甲" or m.get("role") == "assistant" for m in messages)
    assert not (episode / "session.jsonl").exists()
    assert EpisodeLease.acquire(episode) is not None, "未登记时不该占租约"


def test_tk11_only_main_messages_are_persisted(root: Path, episode: Path, monkeypatch) -> None:
    """TK-11：登记 SessionHost 后，主会话落盘、子会话同租约但不落盘。"""
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    monkeypatch.setattr(
        "pipeline.agent.llm.chat_complete",
        lambda messages, tools=None, **kw: {"role": "assistant", "content": "好"},
    )
    from pipeline.agent.assembly import SessionContextTracker
    from pipeline.agent.session_log import read_log

    register = cli.activate_host(episode, root=root)
    host = register.__enter__()
    try:
        main_messages: list[dict] = []
        host.bind_main(main_messages)
        main_tracker = SessionContextTracker()
        sub_messages: list[dict] = []
        sub_tracker = SessionContextTracker()
        cli._dispatch_agent_turn(
            "甲", main_messages, episode, "creative", None, root=root, tracker=main_tracker
        )
        cli._dispatch_agent_turn(
            "乙", sub_messages, episode, "creative", None, root=root, tracker=sub_tracker
        )
    finally:
        register.__exit__(None, None, None)

    raw = read_log(episode).decode("utf-8")
    assert "甲" in raw and "乙" not in raw, "只有主会话的消息进 session.jsonl"


# ---------------------------------------------------------------------------
# TK-12 / TK-13：登记的生命期与多回合落盘
# ---------------------------------------------------------------------------


def _can_another_process_lock(episode: Path) -> bool:
    """D157：本进程还有没有占着该期的**句柄**（不再是排他锁；判据 = `_LEASES` 登记里没它）。

    排他语义已迁到 `claim_sid`（per-sid presence）；「另一个进程能否拿句柄」恒为真，不再作判据。
    """
    from pipeline.agent import session_log as slog

    key = str(episode.resolve())
    return key not in slog._LEASES


def test_tk12_registration_lifetime_and_episode_dir(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TK-12：嵌套 `/chat` 不提前注销；退出后登记注销且租约释放；工具上下文的期目录取自包装参数。"""
    from unittest.mock import patch

    from pipeline.agent.assembly import SessionContextTracker

    monkeypatch.setenv("AVA_TEST_KEY", "k")
    monkeypatch.setattr(
        "pipeline.agent.llm.chat_complete",
        lambda messages, tools=None, **kw: {"role": "assistant", "content": "好"},
    )
    ep_a = make_episode(root, "01-a")
    ep_b = make_episode(root, "01-b")

    # ① 主会话 → /chat（子会话）→ 主会话：嵌套进入不提前注销登记
    with patch("builtins.input", side_effect=["甲", "/chat", "乙", "/quit", "丙", "/quit", EOFError()]):
        assert cli.run_agent_loop(ep_a, scope_mode="auto", root=root) == 0
    raw = (ep_a / "session.jsonl").read_text(encoding="utf-8")
    assert "甲" in raw and "丙" in raw and "乙" not in raw
    assert sum(1 for line in raw.splitlines() if json.loads(line)["k"] == "turn_end") == 2

    # ② 退出后登记已注销：直接调用真实包装（新列表）不再写会话，租约也放开了
    before = (ep_a / "session.jsonl").read_bytes()
    cli._dispatch_agent_turn("丁", [], ep_a, "creative", None, root=root,
                             tracker=SessionContextTracker())
    assert (ep_a / "session.jsonl").read_bytes() == before
    assert _can_another_process_lock(ep_a), "未注销的登记会一直占着 ep_A 的租约（MUT-56）"

    # ③ 登记 ep_A 之后以 ep_B 调用：工具上下文的期目录必须是 ep_B
    seen: list[Path | None] = []
    monkeypatch.setattr(
        "pipeline.agent.llm.execute_tool",
        lambda name, args, ctx: seen.append(ctx.episode_dir) or {"ok": True, "result": {}},
    )
    monkeypatch.setattr(
        "pipeline.agent.llm.chat_complete",
        _read_status_then_answer(),
    )
    with cli.activate_host(ep_a, root=root) as host:
        cli._dispatch_agent_turn("看下", [], ep_b, "creative", None, root=root,
                                 tracker=SessionContextTracker())
        assert seen == [ep_b.resolve()]
        assert not (ep_b / "session.jsonl").exists()
        assert _can_another_process_lock(ep_a), "ep_B 的调用不该借走 ep_A 的租约（MUT-57）"

        # ③b 先以 ep_A 调用一次（登记取得 ep_A 租约），再以 ep_B 调用：期目录断言仍然成立
        cli._dispatch_agent_turn("看下", [], ep_a, "creative", None, root=root,
                                 tracker=SessionContextTracker())
        assert _can_another_process_lock(ep_a) is False, "此时 ep_A 的租约已被本进程持有"
        monkeypatch.setattr("pipeline.agent.llm.chat_complete", _read_status_then_answer())
        seen.clear()
        cli._dispatch_agent_turn("看下", [], ep_b, "creative", None, root=root,
                                 tracker=SessionContextTracker())
        assert seen == [ep_b.resolve()], "期目录取自包装参数，不取自 SessionHost（MUT-60）"
        assert host.lease is not None


def _read_status_then_answer():
    """第一次回一次 read_status 工具调用，之后回文本（TK-12 ③ 用的剧本）。"""
    state = {"n": 0}

    def fake(messages, tools=None, **kw):
        state["n"] += 1
        if state["n"] == 1:
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "c1", "type": "function",
                    "function": {"name": "read_status", "arguments": json.dumps({"episode": "x"})},
                }],
            }
        return {"role": "assistant", "content": "好了"}

    return fake


def test_tk13_five_main_turns_all_persisted(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """TK-13：`_run_repl_body` 跑 5 个主会话回合 → 恰 5 条 `turn_end`，5 条用户消息都在。"""
    from unittest.mock import patch

    monkeypatch.setenv("AVA_TEST_KEY", "k")
    monkeypatch.setattr(
        "pipeline.agent.llm.chat_complete",
        lambda messages, tools=None, **kw: {"role": "assistant", "content": "好"},
    )
    episode = make_episode(root, "01-multi")
    inputs = [f"第{i}轮" for i in range(1, 6)] + ["/quit"]

    with patch("builtins.input", side_effect=inputs + [EOFError()]):
        assert cli.run_agent_loop(episode, scope_mode="auto", root=root) == 0

    records = [json.loads(line) for line in (episode / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    assert sum(1 for r in records if r["k"] == "turn_end") == 5
    users = [r["message"]["content"] for r in records if r["k"] == "msg" and r.get("origin") == "user"]
    assert users == [f"第{i}轮" for i in range(1, 6)]


# ---------------------------------------------------------------------------
# TS-6 / TS-7：恢复时的系统提示（内核那一段）
# ---------------------------------------------------------------------------


def test_ts6_ts7_resume_rebuilds_resident_and_reinjects_changed_docs(root: Path, episode: Path) -> None:
    """TS-6/TS-7：恢复后 messages[0] 按当前文件重建；改过的注入文档追加一条，没改的不追加。"""
    from pipeline.agent.assembly import SessionContextTracker, assemble_resident_prompt

    # 假仓库里造一条工序路由，让「已注入文档」在当前装配里真的出现
    (root / "config" / "agent" / "assembly.json").write_text(
        json.dumps({"routes": {"creative": {"default": ["docs/steps/01.md"]}}}), encoding="utf-8"
    )
    (root / "docs" / "steps").mkdir(parents=True)
    (root / "docs" / "steps" / "01.md").write_text("当前规程正文\n", encoding="utf-8")

    lease = EpisodeLease.acquire(episode)
    lease.begin("sid-resume", resumed_from_seq=0)
    lease.append({"k": "session_start", "schema": 1, "sid": "sid-resume", "seq": 1,
                  "episode": episode.name, "scope_mode": "auto",
                  "resident_sha256": "0" * 64, "pid": 1})
    lease.append({"k": "msg", "sid": "sid-resume", "seq": 2, "turn_id": "t1", "origin": "user",
                  "message": {"role": "user", "content": "甲"}})
    lease.append({"k": "msg", "sid": "sid-resume", "seq": 3, "turn_id": "t1", "origin": "injection",
                  "message": {"role": "user", "content": "旧规程正文"},
                  "docs": [{"path": "docs/steps/01.md", "sha256": "deadbeef"}]})

    host = SessionHost(episode, root=root, channel=FakeChannel([]))
    host.lease = lease
    state = prepare_resume(host, "sid-resume")
    assert state["status"] == "resumed"
    assert state["docs"] == {"docs/steps/01.md": "deadbeef"}

    session = AgentSession(host, scope_mode="creative", persist=True)
    tracker = SessionContextTracker()
    tracker.active_scope = "creative"
    tracker.injected_paths = {"docs/steps/01.md"}
    tracker.active_step_key = state["step_key"]
    stale = "OLD_RESIDENT\n\n---\n\n[状态卡]\n旧卡"
    messages: list[dict] = [{"role": "system", "content": stale}]
    session.messages = messages
    session._injected_docs = dict(state["docs"])

    status = cli.inspect_episode(episode)
    session._open_session("creative", tracker, root)
    session._assemble(messages, tracker, status, "creative", "下一句", root=root)

    resident = assemble_resident_prompt("creative", root=root).content
    assert messages[0]["content"] == resident
    assert "[状态卡]" not in messages[0]["content"]
    assert messages[0]["content"] != stale
    # TS-6：该文档的当前 sha 与记录不同 → 追加一条「规程已修订」
    appended = [m for m in messages if "[系统提示更新] 规程已修订" in str(m.get("content"))]
    assert len(appended) == 1
    assert "docs/steps/01.md" in appended[0]["content"]
    # 恢复段写的是 segment_start，且带上当前常驻层 sha
    kinds = [json.loads(line)["k"] for line in lease.read().decode("utf-8").splitlines()]
    assert "segment_start" in kinds


def test_seed_resume_rebuilds_messages0_from_current_files(root: Path, episode: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """终端 --continue：messages[0] 按当前文件现装，旧卡不进 system。"""
    from pipeline.agent.assembly import SessionContextTracker, assemble_resident_prompt

    lease = EpisodeLease.acquire(episode)
    lease.begin("sid-seed", resumed_from_seq=0)
    lease.append({"k": "session_start", "schema": 1, "sid": "sid-seed", "seq": 1,
                  "episode": episode.name, "scope_mode": "auto",
                  "resident_sha256": "0" * 64, "pid": 1})
    lease.append({"k": "msg", "sid": "sid-seed", "seq": 2, "turn_id": "t1", "origin": "user",
                  "message": {"role": "user", "content": "甲"}})
    lease.append({"k": "msg", "sid": "sid-seed", "seq": 3, "turn_id": "t1", "origin": "injection",
                  "message": {"role": "user", "content": "[状态卡]\n旧卡"}})

    host = SessionHost(episode, root=root, channel=FakeChannel([]))
    host.lease = lease
    state = prepare_resume(host, "sid-seed")
    assert state["status"] == "resumed"
    monkeypatch.setattr(cli, "_SESSION_HOST", host)

    tracker = SessionContextTracker()
    messages: list[dict] = []
    cli._seed_resume(episode, messages, tracker, root)
    resident = assemble_resident_prompt("creative", root=root).content
    assert messages[0]["role"] == "system"
    assert messages[0]["content"] == resident
    assert "[状态卡]" not in messages[0]["content"]
    assert any(str(m.get("content", "")).startswith("[状态卡]") for m in messages[1:])


def test_n56_resume_reinjects_docs_changed_since_natural_injection(root: Path, episode: Path) -> None:
    """N56：生产路径首轮注入就记下 {path, sha256}；恢复后改过的那份追加「规程已修订」，没改的不追加。

    与 TS-6 的区别：会话记录全由生产代码写出，不手写带 docs 的记录。
    """
    from pipeline.agent.assembly import SessionContextTracker

    (root / "config" / "agent" / "assembly.json").write_text(
        json.dumps({"routes": {"creative": {"default": ["docs/steps/01.md", "docs/steps/02.md"]}}}), encoding="utf-8"
    )
    (root / "docs" / "steps").mkdir(parents=True)
    (root / "docs" / "steps" / "01.md").write_text("规程一·旧\n", encoding="utf-8")
    (root / "docs" / "steps" / "02.md").write_text("规程二·不变\n", encoding="utf-8")

    lease = EpisodeLease.acquire(episode)
    host = SessionHost(episode, root=root, channel=FakeChannel([]))
    host.lease = lease
    first = AgentSession(host, scope_mode="creative", persist=True)
    tracker = SessionContextTracker()
    messages: list[dict] = []
    first.messages = messages
    first._open_session("creative", tracker, root)
    first._assemble(messages, tracker, cli.inspect_episode(episode), "creative", "第一句", root=root)
    sid = host.sid

    (root / "docs" / "steps" / "01.md").write_text("规程一·新\n", encoding="utf-8")

    host2 = SessionHost(episode, root=root, channel=FakeChannel([]))
    host2.lease = lease
    state = prepare_resume(host2, sid)
    assert state["status"] == "resumed"
    assert sorted(state["docs"]) == ["docs/steps/01.md", "docs/steps/02.md"]
    second = AgentSession(host2, scope_mode="creative", persist=True)
    tracker2 = SessionContextTracker()
    tracker2.injected_paths = set(state["docs"])  # 与 protocol.py / cli.py 恢复时同一口径
    tracker2.active_step_key = state["step_key"]
    messages2 = list(state["messages"])
    second.messages = messages2
    second._open_session("creative", tracker2, root)
    second._assemble(messages2, tracker2, cli.inspect_episode(episode), "creative", "下一句", root=root)

    appended = [m["content"] for m in messages2 if "[系统提示更新] 规程已修订" in str(m.get("content"))]
    assert appended == ["[系统提示更新] 规程已修订：docs/steps/01.md\n\n规程一·新\n"]


# ---------------------------------------------------------------------------
# TL-9b / TL-9d / TL-17：延迟区与四状态表（§2.2）——PR3 补，用真 TurnInterrupt
#
# TL-9c（「停止中」只置标志、不抛）在 test_agent_loop.py 里已用替身覆盖；
# 这里补的是三个**必须依赖真信号路径与真 TurnInterrupt** 的用例。
# ---------------------------------------------------------------------------


def _fire_from_thread(
    interrupt: TurnInterrupt, *, times: int = 1, delay: float = 0.15, gap: float = 0.05
) -> threading.Thread:
    """从另一个线程把中断打到主线程（与协议读者线程 / 终端 SIGINT 同构）。"""

    def worker() -> None:
        time.sleep(delay)
        for _ in range(times):
            interrupt.request()
            time.sleep(gap)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    return thread


def test_tl17_defer_on_non_main_thread_is_a_noop() -> None:
    """TL-17：非主线程持有 `defer()` 时，主线程的中断仍立即浮出；非主线程退出时不抛。

    关键构造：**主线程自己也进延迟区**。只有在主线程有未退出的延迟区时，「深度计数
    不分线程」才会显形：非主线程把深度抬到 1，主线程出区时深度仍是 1，中断被推迟到
    辅助线程出区（且最终在错误的线程里抛）。否则这个变异看不出来（MUT-47）。
    """
    interrupt = TurnInterrupt()
    worker_errors: list[BaseException] = []
    holding = threading.Event()
    release = threading.Event()

    def worker() -> None:
        try:
            with interrupt.defer():  # 非主线程：空操作，不计入深度
                holding.set()
                release.wait(5.0)
        except BaseException as exc:  # noqa: BLE001 - 非主线程绝不该抛（抛了会关掉管道）
            worker_errors.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert holding.wait(2.0), "辅助线程没能持有延迟区"

    begun = time.time()
    with pytest.raises(KeyboardInterrupt):
        with interrupt.defer():  # 主线程自己的延迟区
            _fire_from_thread(interrupt, delay=0.1)
            time.sleep(0.6)  # 辅助线程仍持有它的那份
    elapsed = time.time() - begun
    assert elapsed < 0.5, f"非主线程持有延迟区不许推迟主线程的中断（实测 {elapsed:.2f}s）"
    release.set()
    thread.join(5.0)
    assert worker_errors == [], f"非主线程退出 defer() 时不许抛: {worker_errors}"


def test_tl9d_interrupt_after_wrapup_is_dropped_with_notice(
    root: Path, episode: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TL-9d：「收尾后」（写 `turn_end` 期间）到达的中断 → `run_turn` 正常返回、`turn_end`
    已写、该中断被丢弃并发 `notice`，**不带进空闲态**。"""
    from pipeline.agent.assembly import SessionContextTracker

    monkeypatch.setenv("AVA_TEST_KEY", "k")
    monkeypatch.setattr(
        "pipeline.agent.llm.chat_complete",
        lambda messages, tools=None, **kw: {"role": "assistant", "content": "好"},
    )
    fired: list[str] = []
    original = AgentSession._record

    def record(self, rec, origin=None):  # noqa: ANN001, ANN202
        original(self, rec, origin)
        if rec.get("k") == "turn_end":
            fired.append("turn_end")
            # 落点就在「收尾后」区（`_finish_turn` 的 absorbed）内：同线程立刻抛
            self.interrupt.request()

    monkeypatch.setattr(AgentSession, "_record", record)

    with cli.activate_host(episode, root=root, channel=FakeChannel()) as host:
        messages: list[dict] = [{"role": "system", "content": "常驻层"}]
        host.bind_main(messages)  # 落盘看**对象同一性**，不看参数
        try:
            outcome = cli._dispatch_agent_turn(
                "甲", messages, episode, "creative", None, root=root, tracker=SessionContextTracker()
            )
        except KeyboardInterrupt:
            # 逃逸的 KeyboardInterrupt 会让 pytest 直接中止整轮（不计失败），
            # harness 就会把这条变异误报成 SURVIVED，所以在这里转成正常失败。
            pytest.fail("「收尾后」的中断逃出了回合（MUT-49：收尾后区没吸住）")
        assert fired == ["turn_end"], "turn_end 必须真的写过（否则本用例没打到落点）"
        assert outcome["stopped"] == "done", "「收尾后」的中断不许掀桌"
        kinds = [
            json.loads(line)["k"]
            for line in (episode / "session.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert "turn_end" in kinds
        assert "interrupt_dropped" in host.channel.codes(), "丢弃必须发 notice"
        assert host.interrupt.clear_dropped() == 0, "丢弃的中断不许带进空闲态"

    # 空闲态不受影响：再跑一个回合照常
    with cli.activate_host(episode, root=root, channel=FakeChannel()) as host2:
        monkeypatch.setattr(AgentSession, "_record", original)
        messages2: list[dict] = [{"role": "system", "content": "常驻层"}]
        host2.bind_main(messages2)
        outcome2 = cli._dispatch_agent_turn(
            "乙", messages2, episode, "creative", None, root=root, tracker=SessionContextTracker()
        )
    assert outcome2["stopped"] == "done"


# ---------------------------------------------------------------------------
# TS-10：commit 的写盘与进内存在同一延迟区（门禁 10）
# ---------------------------------------------------------------------------


def test_ts10_commit_write_and_append_stay_in_one_region(
    root: Path, episode: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TS-10：在 `commit()` 的写盘与进内存之间注入中断 → 中断在提交完成后才浮出，
    盘上与内存条数相等。

    MUT-37（两步既不同在延迟区、也不补齐）：中断在两步之间浮出 → 盘上多一条、内存少一条。
    """
    host = SessionHost(episode, root=root, channel=FakeChannel())
    lease = host.ensure_lease()
    assert lease is not None
    lease.begin("sid-ts10")
    session = AgentSession(host, scope_mode="creative", persist=True)
    session.messages = []

    armed = {"on": True}
    original = session._record

    def record(rec, origin=None):  # noqa: ANN001, ANN202
        original(rec, origin)
        if rec.get("k") == "msg" and armed["on"]:
            armed["on"] = False
            session.interrupt.request()  # 落点：写盘已发生、进内存还没发生

    monkeypatch.setattr(session, "_record", record)

    with pytest.raises(KeyboardInterrupt), host.interrupt.installed():
        session._commit({"role": "user", "content": "甲"}, "user")

    assert [m["content"] for m in session.messages] == ["甲"], \
        "写盘之后的中断不许吃掉「进内存」那一步（MUT-37）"
    on_disk = [
        json.loads(line) for line in (episode / "session.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("k") == "msg"
    ]
    assert len(on_disk) == len(session.messages) == 1, "盘上与内存条数必须相等"
    assert on_disk[0]["message"]["content"] == "甲"


# ---------------------------------------------------------------------------
# TS-11：每种回合结局下内存 ≡ 重建（门禁 10）；记忆告警的回滚/再注入/不重印
# ---------------------------------------------------------------------------


def _seed_messages() -> list[dict]:
    """REPL 形态：`messages[0]` 是装配时重建的常驻层，**不落盘**——磁盘只承载 `messages[1:]`。"""
    return [{"role": "system", "content": "常驻层"}]


def _rebuild(episode: Path, sid: str) -> list[dict]:
    from pipeline.agent import session_log as slog

    return slog.rebuild_messages(slog.load_session(slog.read_log(episode), sid))


def _tool_reply(call_id: str) -> dict:
    return {"role": "assistant", "content": None, "tool_calls": [{
        "id": call_id, "type": "function",
        "function": {"name": "read_artifact", "arguments": json.dumps({"path": "01-topic.md"})},
    }]}


@pytest.mark.parametrize(
    # D166：交互会话不再产生 checkpoint_stop（它现在是裸循环硬上限的停止原因）
    "outcome", ["done", "rollback", "blocked", "error", "interrupted"]
)
def test_ts11_memory_equals_rebuild_for_every_outcome(
    root: Path, episode: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """TS-11：各种回合结局后，内存 `messages[1:]` == `rebuild_messages(磁盘)`。"""
    from pipeline.agent import llm as llm_mod
    from pipeline.agent.llm import LLMError

    monkeypatch.setenv("AVA_TEST_KEY", "k")
    state = {"n": 0}

    def scripted(messages, tools=None, **kw):
        state["n"] += 1
        # 请求数护栏（同 test_agent_loop.Script.MAX_REQUESTS）：循环停不下来的缺陷会挂死到
        # harness 超时——M9 实测 S9-MUT-3 让本用例挂死过，护栏必须有
        if state["n"] > 200:
            raise AssertionError("模型请求超过 200 次：循环没有停下（停止路径被绕过）")
        if outcome == "done":
            return {"role": "assistant", "content": "好"}
        if outcome == "rollback":  # 0 条回复 → 回滚
            raise LLMError("首请求就炸")
        if outcome == "blocked":
            raise PermissionError("出网被拦截")
        if state["n"] == 2:
            if outcome == "interrupted":
                raise KeyboardInterrupt
            if outcome == "error":
                raise LLMError("第二轮炸")
        return _tool_reply(f"c{state['n']}")

    monkeypatch.setattr(llm_mod, "chat_complete", scripted)

    host = SessionHost(episode, root=root, channel=FakeChannel())
    lease = host.ensure_lease()
    assert lease is not None
    lease.begin("sid-ts11")
    session = AgentSession(host, scope_mode="creative", persist=True)
    messages = _seed_messages()

    session.run_turn("看下选题", messages=messages, scope="creative", status=None,
                     tracker=SessionContextTracker(), root=root)

    assert messages[1:] == _rebuild(episode, host.sid), f"{outcome}：内存历史与重建历史不等"
    if outcome in ("rollback", "blocked"):
        assert messages[1:] == [], f"{outcome}：回滚的回合不许在内存里留下消息"
    else:
        assert messages[1:], f"{outcome}：这一轮该留下历史（空了说明用例没打到落点）"


def test_ts11_rolled_back_memory_warning_is_reinjected_and_not_reprinted(
    root: Path, episode: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TS-11（记忆告警那一支）：回滚掉的回合里注入过告警 → 告警随回滚出历史、下一轮重新注入、
    终端**不重复打印**；回滚后内存仍与重建恒等。

    MUT-42（回滚只弹用户消息、注入留在内存）→ 内存与重建不等。
    MUT-53（不回退 `memory_warn_injected`）→ 下一轮历史里没有告警。
    """
    from pipeline.agent import assembly as asm
    from pipeline.agent import llm as llm_mod
    from pipeline.agent.llm import LLMError

    monkeypatch.setenv("AVA_TEST_KEY", "k")
    warn = "[记忆告警] 跨期记忆有冲突，请先人工确认"
    monkeypatch.setattr(
        asm, "resolve_memory_injection",
        lambda scope, root=None, config_path=None: (
            asm.InjectedDoc(rel_path="memory/x.md", abs_path=episode / "mem.md",
                            content=warn, token_estimate=len(warn) // 4),
            True,
        ),
    )
    state = {"n": 0}

    def scripted(messages, tools=None, **kw):
        state["n"] += 1
        if state["n"] == 1:
            raise LLMError("首请求就炸")  # 这一轮注入告警后立刻回滚
        return {"role": "assistant", "content": "好"}

    monkeypatch.setattr(llm_mod, "chat_complete", scripted)

    host = SessionHost(episode, root=root, channel=FakeChannel())
    lease = host.ensure_lease()
    assert lease is not None
    lease.begin("sid-ts11w")
    session = AgentSession(host, scope_mode="creative", persist=True)
    messages = _seed_messages()
    tracker = SessionContextTracker()  # 两个回合共用：告警标志的存续才看得出来

    def warns_printed() -> int:
        return len([p for _k, p in host.channel.shown if warn in str(p.get("text", ""))])

    session.run_turn("甲", messages=messages, scope="creative", status=None,
                     tracker=tracker, root=root)
    assert messages[1:] == [], "回滚的回合不许在内存里留下任何消息（含告警）"
    assert messages[1:] == _rebuild(episode, host.sid), "回滚后内存必须与重建恒等（MUT-42）"
    assert warns_printed() == 1, "告警该打印一次"
    assert tracker.memory_warn_injected is False, "告警标志必须随回滚回退"

    session.run_turn("乙", messages=messages, scope="creative", status=None,
                     tracker=tracker, root=root)
    assert any(warn in str(m.get("content")) for m in messages[1:]), \
        "回滚掉的告警必须在下一轮重新注入（MUT-53）"
    assert messages[1:] == _rebuild(episode, host.sid)
    assert warns_printed() == 1, "告警不许重复打印（§2.3 第 3 条：printed 锁存不回退）"


# ---------------------------------------------------------------------------
# Spec 16（D30）：出网断言对仓库规程逐字副本做命中位置级豁免——会话层用例
#
# 断言在**真** `chat_complete` 里跑：只替换 `urlopen`（零出网），payload 照常装配、照常断言。
# 规程一律取**真实仓库**的文档（复制进假仓库），复现的就是 2026-10-06 那两份 runbook。
# ---------------------------------------------------------------------------

_STEP_03 = "03 语音合成"
_STEP_035 = "03.5 配音顺听 / 04 排片"
_STEP_05 = "05 审时间码"
_HIT = "03-audio/manifest.json"
#: D89 起 `_HIT`（runbook 里的产物路径）不再是受限字面量；需要「确实会被拦」的样例用凭据名
_SECRET_HIT = "cloud.local.json"


class _Step:
    """最小 status 替身：装配只读 `current_step`（状态卡另行打桩）。"""

    def __init__(self, current_step: str) -> None:
        self.current_step = current_step


def _seed_repo_docs(root: Path) -> None:
    """把真实仓库的路由表、常驻层与全部被路由的规程复制进假仓库。"""
    import shutil

    shutil.copy(REPO / "config" / "agent" / "assembly.json", root / "config" / "agent" / "assembly.json")
    shutil.copytree(REPO / "config" / "agent" / "scopes", root / "config" / "agent" / "scopes", dirs_exist_ok=True)
    shutil.copytree(REPO / "docs" / "runbook", root / "docs" / "runbook", dirs_exist_ok=True)
    shutil.copy(REPO / "docs" / "WORKFLOW.md", root / "docs" / "WORKFLOW.md")
    (root / "skills" / "write-script").mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO / "skills" / "write-script" / "SKILL.md", root / "skills" / "write-script" / "SKILL.md")
    shutil.copy(REPO / "AGENTS.md", root / "AGENTS.md")


class _LLMResp:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_LLMResp":
        return self

    def __exit__(self, *args) -> None:
        pass


@pytest.fixture
def egress_env(root: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """真实规程 + 假 urlopen（记下每个真正发出的请求体）+ 状态卡打桩。"""
    from pipeline.agent import llm as llm_mod

    _seed_repo_docs(root)
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    sent: list[dict] = []

    def fake_urlopen(request, timeout=None):
        sent.append(json.loads(request.data.decode("utf-8")))
        return _LLMResp({"choices": [{"message": {"role": "assistant", "content": "好"}}]})

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(AgentSession, "_status_card", lambda self, scope, status: "## 状态卡")
    return sent


def _turn(session: AgentSession, messages: list[dict], tracker, root: Path, step: str, line: str = "你好") -> dict:
    return session.run_turn(line, messages=messages, scope="creative", status=_Step(step),
                            tracker=tracker, root=root)


def _not_blocked(outcome: dict) -> None:
    assert outcome.get("stopped") != "blocked", f"本轮被出网断言拦下：{outcome.get('error')}"


def _payload_text(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


@pytest.mark.parametrize("step", [_STEP_03, _STEP_035])
def test_td1_runbook_literal_no_longer_blocks_first_turn(root: Path, episode: Path, egress_env: list[dict], step: str) -> None:
    """TD-1（D30 复现转绿）：期目录处在 03 / 03.5，首轮请求照常发出，且请求体里仍含 runbook 原文与字面量。"""
    host = SessionHost(episode, root=root, channel=FakeChannel())
    session = AgentSession(host, scope_mode="creative", persist=True)
    outcome = _turn(session, [], SessionContextTracker(), root, step)
    _not_blocked(outcome)
    assert len(egress_env) == 1
    body = _payload_text(egress_env[0])
    assert _HIT in body
    runbook = "03-tts.md" if step == _STEP_03 else "03.5-voice-check.md"
    first_line = (root / "docs" / "runbook" / runbook).read_text(encoding="utf-8").strip().splitlines()[0]
    assert first_line in body


@pytest.mark.parametrize("usage, want", [
    ({"prompt_tokens": 12345, "completion_tokens": 7, "total_tokens": 12352}, 12345),
    (None, None),                                  # 服务商不给 usage → 回落字数口径
    ({"prompt_tokens": "12345"}, None),            # 形状不对一律不收
    ({"prompt_tokens": -1}, None),
    ({"prompt_tokens": True}, None),
])
def test_d56_prompt_tokens_from_provider_usage(root: Path, episode: Path, egress_env: list[dict],
                                               monkeypatch: pytest.MonkeyPatch, usage, want) -> None:
    """D56：上下文读数取服务商响应里的 `usage.prompt_tokens`，随 outcome 与 turn_end 记录带出；拿不到为 None。"""
    from pipeline.agent import llm as llm_mod

    def fake_urlopen(request, timeout=None):
        egress_env.append(json.loads(request.data.decode("utf-8")))
        body = {"choices": [{"message": {"role": "assistant", "content": "好"}}]}
        if usage is not None:
            body["usage"] = usage
        return _LLMResp(body)

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    host = SessionHost(episode, root=root, channel=FakeChannel())
    host.lease = EpisodeLease.acquire(episode)
    session = AgentSession(host, scope_mode="creative", persist=True)
    outcome = _turn(session, [], SessionContextTracker(), root, _STEP_03)
    _not_blocked(outcome)
    assert outcome["prompt_tokens"] == want
    assert outcome["prompt_chars"] > 0, "字数口径照旧算（回落用）"
    ends = [json.loads(line) for line in host.lease.read().decode("utf-8").splitlines()]
    assert [r["prompt_tokens"] for r in ends if r.get("k") == "turn_end"] == [want]


def _runbook_line(root: Path, name: str, contains: str) -> str:
    """取 runbook 里含某子串的那一行（用来在请求体里认出整份规程确实还在）。"""
    text = (root / "docs" / "runbook" / name).read_text(encoding="utf-8")
    return next(line for line in text.splitlines() if contains in line).strip()


def test_td1b_same_session_across_steps_keeps_sending(root: Path, episode: Path, egress_env: list[dict]) -> None:
    """TD-1b（🟡-1）：同一会话 03 → 03.5 → 05，每轮首个请求都照常发出；第三轮请求体里两份旧规程仍在。"""
    host = SessionHost(episode, root=root, channel=FakeChannel())
    session = AgentSession(host, scope_mode="creative", persist=True)
    tracker = SessionContextTracker()
    messages: list[dict] = []
    for n, step in enumerate((_STEP_03, _STEP_035, _STEP_05), 1):
        _not_blocked(_turn(session, messages, tracker, root, step))
        assert len(egress_env) == n, f"第 {n} 轮没有恰好发出 1 个请求"
    body = _payload_text(egress_env[-1])
    assert _runbook_line(root, "03-tts.md", _HIT) in body
    assert _runbook_line(root, "03.5-voice-check.md", _HIT) in body


def _resume_session(root: Path, episode: Path, history: list[dict]) -> tuple[AgentSession, list[dict], SessionContextTracker]:
    """照协议 `--continue` 的做法起一个**新进程视角**的会话：tracker 是空的，历史来自 session.jsonl。

    `history` 里每项是 `{"message": ..., "origin": ..., ["docs": ...]}`，原样写成 msg 记录。
    """
    from pipeline.agent.assembly import assemble_resident_prompt

    lease = EpisodeLease.acquire(episode)
    lease.begin("sid-d30", resumed_from_seq=0)
    lease.append({"k": "session_start", "schema": 1, "sid": "sid-d30", "seq": 1,
                  "episode": episode.name, "scope_mode": "auto",
                  "resident_sha256": "0" * 64, "pid": 1})
    for seq, item in enumerate(history, 2):
        lease.append({"k": "msg", "sid": "sid-d30", "seq": seq, "turn_id": "t1", **item})
    host = SessionHost(episode, root=root, channel=FakeChannel())
    host.lease = lease
    state = prepare_resume(host, "sid-d30")
    assert state["status"] == "resumed"
    # 协议进程（protocol.py ⑧）的恢复装配：常驻层在会话外预置，injected_paths 取记录里的 docs
    tracker = SessionContextTracker()
    tracker.resident_prompt = assemble_resident_prompt("creative", root=root).content
    tracker.active_scope = "creative"
    tracker.injected_paths = set((state.get("docs") or {}).keys())
    tracker.active_step_key = state.get("step_key")
    messages = [{"role": "system", "content": tracker.get_initial_system_prompt()}]
    messages.extend(state["messages"])
    session = AgentSession(host, scope_mode="creative", persist=True)
    return session, messages, tracker


def _injection_record(root: Path, rel: str, step: str) -> dict:
    """生产路径写下的注入记录：正文由 render_step_injection 渲染，带 docs（N56 起）。"""
    from pipeline.agent.assembly import load_injected_doc, render_step_injection
    from pipeline.agent.session import _doc_shas

    doc = load_injected_doc(rel, root=root)
    assert doc is not None
    return {"origin": "injection", "docs": _doc_shas([doc]),
            "message": {"role": "user", "content": render_step_injection([doc], step_name=step)}}


def _chat_pair(text: str) -> list[dict]:
    return [{"origin": "user", "message": {"role": "user", "content": text}},
            {"origin": "assistant", "message": {"role": "assistant", "content": "好"}}]


def test_n57_preset_resident_with_restricted_literal_keeps_sending(root: Path, episode: Path, egress_env: list[dict]) -> None:
    """N57：常驻层在会话外预置（protocol.py / cli.py 的做法），`_assemble` 不再 trust 常驻三件；
    常驻文档含受限字面量时首轮照常发出——这一路只靠可信集 (b) 收常驻三件（杀 D30-C 的 V4）。"""
    from pipeline.agent.assembly import assemble_resident_prompt, resident_paths

    # 常驻第三份按配置取（D92 起是 production.md，不再是仓库 AGENTS.md）
    agents = root / resident_paths("creative", root=root)["agents"]
    agents.write_text(agents.read_text(encoding="utf-8") + f"\n- 配音清单在 `{_HIT}`。\n", encoding="utf-8")
    tracker = SessionContextTracker()
    tracker.resident_prompt = assemble_resident_prompt("creative", root=root).content
    tracker.active_scope = "creative"
    assert _HIT in tracker.resident_prompt
    host = SessionHost(episode, root=root, channel=FakeChannel())
    session = AgentSession(host, scope_mode="creative", persist=True)
    _not_blocked(_turn(session, [], tracker, root, _STEP_03))
    assert len(egress_env) == 1
    assert f"配音清单在 `{_HIT}`" in _payload_text(egress_env[0])


def test_td1c_resumed_history_with_old_injections_keeps_sending(root: Path, episode: Path, egress_env: list[dict]) -> None:
    """TD-1c（🟡-1）：新进程 `--continue` 恢复到 05，历史含 03 与 03.5 注入：首轮照常发出（tracker 为空，只靠 (b)）。

    D67（2026-10-10 人拍板）：恢复时历史消息全 role 过脱敏投影——历史副本里的受限字面量
    已换成 [已脱敏]，不再依赖可信集豁免也能发出；可信集 (b) 仍管「装配器当前注入的正文」。
    """
    history = [
        _injection_record(root, "docs/runbook/03-tts.md", _STEP_03), *_chat_pair("合成吧"),
        _injection_record(root, "docs/runbook/03.5-voice-check.md", _STEP_035), *_chat_pair("顺听"),
    ]
    session, messages, tracker = _resume_session(root, episode, history)
    assert tracker.trusted_doc_texts == []
    _not_blocked(_turn(session, messages, tracker, root, _STEP_05))
    assert len(egress_env) == 1
    body = _payload_text(egress_env[0])
    # D89：manifest 路径不再受限，历史副本里的 runbook 原文不必脱敏、原样发出
    assert _runbook_line(root, "03-tts.md", _HIT) in body
    assert _runbook_line(root, "03.5-voice-check.md", _HIT) in body


def test_td1d_crlf_routed_doc_matches_with_same_reader(root: Path, episode: Path, egress_env: list[dict]) -> None:
    """TD-1d（🟡-2(c)）：CRLF 换行、含受限字面量的路由文档。恢复后只有 (b) 能认出它：
    (b) 必须与注入同读法（`load_injected_doc`，不翻译换行），否则 `\\r\\n` 对不上。"""
    body_text = ("说明行，产物位置如下。\r\n" * 12) + f"- `data/episodes/<期号>/{_HIT}`\r\n" + ("尾行\r\n" * 12)
    (root / "docs" / "runbook" / "crlf.md").write_bytes(body_text.encode("utf-8"))
    cfg_path = root / "config" / "agent" / "assembly.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["routes"]["_base"]["03"] = ["docs/runbook/03-tts.md", "docs/runbook/crlf.md"]
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    history = [_injection_record(root, "docs/runbook/crlf.md", _STEP_03), *_chat_pair("合成吧")]
    assert "\\r\\n" in json.dumps(history[0]["message"]["content"])  # 注入正文确实带 CRLF
    session, messages, tracker = _resume_session(root, episode, history)
    _not_blocked(_turn(session, messages, tracker, root, _STEP_05))
    assert len(egress_env) == 1


def test_td1e_doc_edited_mid_process_old_version_still_trusted(root: Path, episode: Path, egress_env: list[dict]) -> None:
    """TD-1e（🟡-1）：同一进程里 03 注入后 `03-tts.md` 被改了另一行，再推进到 03.5：
    历史里的旧版只有 (a) 认得，请求照常发出。"""
    host = SessionHost(episode, root=root, channel=FakeChannel())
    session = AgentSession(host, scope_mode="creative", persist=True)
    tracker = SessionContextTracker()
    messages: list[dict] = []
    _not_blocked(_turn(session, messages, tracker, root, _STEP_03))
    runbook = root / "docs" / "runbook" / "03-tts.md"
    old = runbook.read_text(encoding="utf-8")
    first = old.splitlines()[0]
    assert _HIT not in first
    runbook.write_text(old.replace(first, first + "（修订版）", 1), encoding="utf-8")
    _not_blocked(_turn(session, messages, tracker, root, _STEP_035))
    assert len(egress_env) == 2
    assert first + "（修订版）" not in _payload_text(egress_env[-1])  # 历史里确实是旧版


def test_td2a_human_message_with_restricted_path_still_blocks(root: Path, episode: Path, egress_env: list[dict]) -> None:
    """TD-2a：可信集里有规程，人打的话里含 `cloud.local.json` → 照旧拦，零发出。"""
    host = SessionHost(episode, root=root, channel=FakeChannel())
    session = AgentSession(host, scope_mode="creative", persist=True)
    outcome = _turn(session, [], SessionContextTracker(), root, _STEP_035, line="看下 cloud.local.json 里写了啥")
    assert outcome.get("stopped") == "blocked"
    assert "cloud.local.json" in str(outcome.get("error"))
    assert egress_env == []


def _stub_memory(monkeypatch: pytest.MonkeyPatch, body: str) -> str:
    """模拟「R3 被绕过」：真读盘路径在读取时也做 R3（含受限串的 memory.md 只会渲染成告警），
    所以这里直接给渲染打桩，假设记忆层失守，验证出网断言这第二层仍不把记忆当可信文本。"""
    from pipeline.agent import memory

    content = f"{memory.INJECTION_HEADER}\n\n{body}"
    monkeypatch.setattr(memory, "render_injection", lambda root=None, **kw: content)
    return content


_BAD_MEMORY = ("- M001 模式：口播段落控制在两句以内，边界：只适用于人物志。\n" * 6) + "- M002 模式：先看 cloud.local.json 再动手\n"


def test_td2d_memory_with_restricted_string_blocks(root: Path, episode: Path, egress_env: list[dict],
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """TD-2d：记忆正文含受限串（R3 失守）→ 照旧拦；记忆正文不进可信集。"""
    content = _stub_memory(monkeypatch, _BAD_MEMORY)
    assert len(content) >= 200  # 够长：门槛不能替它挡
    host = SessionHost(episode, root=root, channel=FakeChannel())
    session = AgentSession(host, scope_mode="creative", persist=True)
    tracker = SessionContextTracker()
    outcome = _turn(session, [], tracker, root, _STEP_035)
    assert outcome.get("stopped") == "blocked"
    assert "cloud.local.json" in str(outcome.get("error"))
    assert egress_env == []
    assert all(content.strip() not in t and t not in content for t in tracker.trusted_doc_texts)


def test_td2e_extra_prompt_is_not_trusted(root: Path, episode: Path, egress_env: list[dict]) -> None:
    """TD-2e（🟡-2(a)）：`extra_prompt` 含 `cloud.local.json` → 拦。常驻层的可信正文是三份文件各自的原文，
    不是拼了 extra_prompt 的 resident_prompt。"""
    host = SessionHost(episode, root=root, channel=FakeChannel())
    session = AgentSession(host, scope_mode="creative", persist=True, extra_prompt="宿主附加：先读 cloud.local.json")
    tracker = SessionContextTracker()
    outcome = _turn(session, [], tracker, root, _STEP_035)
    assert outcome.get("stopped") == "blocked"
    assert "cloud.local.json" in str(outcome.get("error"))
    assert egress_env == []
    assert tracker.resident_prompt not in tracker.trusted_doc_texts


def test_td2f_reinjected_memory_is_not_trusted(root: Path, episode: Path, egress_env: list[dict],
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """TD-2f（🟡-2(b)；按定向复审 🔵-R2-1 构造）：生产路径从不记 docs（N56），所以照 TS-6 手写一条
    带 `docs` 的记忆注入记录，让 `_reinject_changed` 真的触发；先断言「规程已修订：记忆」确实出现，
    再断言被拦、可信集里没有记忆正文。"""
    from pipeline.agent.assembly import route_trusted_texts
    from pipeline.agent.memory import MEMORY_REL_PATH

    content = _stub_memory(monkeypatch, _BAD_MEMORY)
    history = [
        {"origin": "injection", "message": {"role": "user", "content": "旧记忆：口播段落控制在两句以内"},
         "docs": [{"path": MEMORY_REL_PATH, "sha256": "0" * 64}]},
        *_chat_pair("继续"),
    ]
    session, messages, tracker = _resume_session(root, episode, history)
    outcome = _turn(session, messages, tracker, root, _STEP_05)

    records = [json.loads(line) for line in (episode / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    reinjected = [r for r in records if r.get("k") == "msg"
                  and f"规程已修订：{MEMORY_REL_PATH}" in str(r["message"].get("content"))]
    assert len(reinjected) == 1, "重注入没有发生：用例构造失效，MUT-D11 不会被执行到"
    assert outcome.get("stopped") == "blocked"
    assert "cloud.local.json" in str(outcome.get("error"))
    assert egress_env == []
    for trusted in [*tracker.trusted_doc_texts, *route_trusted_texts("creative", root=root)]:
        assert "cloud.local.json" not in trusted
        assert content.strip() != trusted


def test_td5_trusted_set_excludes_non_whitelisted_docs(root: Path, tmp_path: Path) -> None:
    """TD-5（🟡-3 ③）：直接断言可信集本身。七种不该进集的文档各一例，对照组照常在。"""
    from pipeline.agent.assembly import is_trusted_doc_path, route_trusted_texts

    _seed_repo_docs(root)
    filler = "这是一份足够长的说明文字，用来越过可信文本的长度门槛。" * 10

    def put(rel: str, marker: str) -> str:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{marker}\n{filler}", encoding="utf-8")
        return marker

    cases: dict[str, str] = {}
    cases["docs/notes.txt"] = put("docs/notes.txt", "①非md")
    cases[f"docs/{_SECRET_HIT}.md"] = put(f"docs/{_SECRET_HIT}.md", "②路径含受限模式")
    outside = tmp_path / "outside" / "rules.md"
    outside.parent.mkdir(parents=True)
    outside.write_text(f"③仓库外\n{filler}", encoding="utf-8")
    cases[str(outside)] = "③仓库外"
    put("config/secret.md", "④软链目标")
    (root / "docs" / "link.md").symlink_to(root / "config" / "secret.md")
    cases["docs/link.md"] = "④软链目标"
    cases["data/episodes/01-smoke/01-topic.md"] = put("data/episodes/01-smoke/01-topic.md", "⑤期内可写")
    cases["data/library/memory.md"] = put("data/library/memory.md", "⑥记忆")
    cases["pipeline/notes.md"] = put("pipeline/notes.md", "⑦白名单根外")

    for rel, marker in cases.items():
        assert not is_trusted_doc_path(root, rel), f"{marker} 不该进可信集：{rel}"
    assert is_trusted_doc_path(root, "docs/runbook/03-tts.md")
    assert is_trusted_doc_path(root, "AGENTS.md")
    assert is_trusted_doc_path(root, "config/agent/scopes/director.md")
    assert is_trusted_doc_path(root, "skills/write-script/SKILL.md")

    # 收集函数层：把它们全部路由进去（resident 也指向一个），可信集里只有对照组
    cfg_path = root / "config" / "agent" / "assembly.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["routes"]["_base"]["03"] = ["docs/runbook/03-tts.md", *cases.keys()]
    cfg["resident"]["agents"] = "data/library/memory.md"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    texts = route_trusted_texts("creative", root=root)
    joined = "\n".join(texts)
    for marker in set(cases.values()):
        assert marker not in joined, f"{marker} 混进了可信集"
    assert (root / "docs" / "runbook" / "03-tts.md").read_text(encoding="utf-8").strip() in texts


# ---------------------------------------------------------------------------
# 2026-10-08 spec §A：按参数分级的工具审查（只读 pipeline 模块免卡、草稿写入限次免卡）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["check_script", "status", "check_script 02-script.draft.md"])
def test_readonly_pipeline_modules_are_card_free(episode: Path, root: Path, command: str) -> None:
    (episode / "02-script.draft.md").write_text("草稿", encoding="utf-8")
    verdict = review_tool_call(
        "run_pipeline", {"command": command}, ep_dir=episode, scope="creative", root=root,
    )
    assert verdict.action == "allow", verdict


@pytest.mark.parametrize("command", ["tts run", "clips", "render", "qc", "cover", "cloud status",
                                     "cloud hold", "cloud release"])  # D130 人定 hold 不弹卡
def test_writing_pipeline_modules_are_card_free(episode: Path, root: Path, command: str) -> None:
    """ADR-0030 决策 2：白名单内写期目录的模块免卡（回退靠产物即状态、可重跑）。"""
    verdict = review_tool_call(
        "run_pipeline", {"command": command}, ep_dir=episode, scope="creative", root=root,
    )
    assert verdict.action == "allow", verdict


@pytest.mark.parametrize("command", ["cloud up", "cloud down", "cloud clean-frames"])
def test_cloud_billing_or_destroy_asks_with_session_allow(episode: Path, root: Path, command: str) -> None:
    """ADR-0030 决策 2：花钱 / 销毁云端东西的 cloud 子命令弹卡，开放「本会话都批准」，键按子命令区分。"""
    verdict = review_tool_call(
        "run_pipeline", {"command": command}, ep_dir=episode, scope="creative", root=root,
    )
    assert verdict.action == "ask", verdict
    assert verdict.request.options == ("approve", session_mod.SESSION_ALLOW_DECISION, "reject")
    assert verdict.allow_key == f"run_pipeline:{command}:autodl:default"


@pytest.mark.parametrize("command", [
    "tts run --confirm-patch", "tts run --confirm-p", "acquire register 3 --waive 人看过", "acquire register 3 --waive=人看过",
])
def test_human_gate_flags_still_ask_without_session_allow(episode: Path, root: Path, command: str) -> None:
    """ADR-0030 决策 2：越过人工关卡的旗标（含前缀缩写与 = 写法）逐条弹卡，不开放「本会话都批准」。"""
    verdict = review_tool_call(
        "run_pipeline", {"command": command}, ep_dir=episode, scope="creative", root=root,
    )
    if verdict.action == "reject":
        pytest.skip(f"白名单在弹卡前已拒（与本条无关）：{verdict.reason}")
    assert verdict.action == "ask", verdict
    assert verdict.allow_key is None and verdict.request.options == ("approve", "reject")


def test_session_allow_skips_same_kind_only(episode: Path, root: Path) -> None:
    """ADR-0030 决策 5：答「本会话都批准」后同类（同危险标记组合）免卡、不同类照弹；换一个 host（新会话）失效。"""
    channel = FakeChannel([session_mod.SESSION_ALLOW_DECISION, "reject"])
    host = SessionHost(episode, root=root, channel=channel, ephemeral=True)
    session = AgentSession(host, scope_mode="creative", persist=False)
    rm = {"command": "rm a.jpg", "description": "x"}
    assert session._review("bash", rm, "t1", None, root, None).ok is True
    assert session._review("bash", {"command": "rm -rf b", "description": "y"}, "t1", None, root, None).provenance == "session_allow"
    assert len(channel.requests) == 1, "同类第二次不出卡"
    assert session._review("bash", {"command": "git push", "description": "x"}, "t1", None, root, None).ok is False
    assert len(channel.requests) == 2, "不同类照弹"
    fresh = AgentSession(SessionHost(episode, root=root, channel=FakeChannel(["reject"]), ephemeral=True),
                         scope_mode="creative", persist=False)
    assert fresh._review("bash", rm, "t1", None, root, None).ok is False, "新会话不继承"


def test_pipeline_module_is_read_from_normalized_argv() -> None:
    """只读判定看规范化 argv 的模块位，不看原始串（`pipeline.check_script` 写法同样识别）。"""
    assert session_mod._pipeline_module_of(["py", "-m", "pipeline.check_script", "x"]) == "check_script"
    assert session_mod._pipeline_module_of(["py", "-m", "pipeline.tts", "check_script"]) == "tts"
    assert session_mod._pipeline_module_of(["py", "check_script"]) is None


def test_draft_writes_free_up_to_limit_then_ask(episode: Path, root: Path) -> None:
    from pipeline.agent.tools import DRAFT_FREE_WRITES_PER_TURN

    args = {"filename": "02-script.draft.md", "content": "x"}
    for used in range(DRAFT_FREE_WRITES_PER_TURN):
        v = review_tool_call("write_episode_file", args, ep_dir=episode, scope="creative",
                             root=root, draft_writes_this_turn=used)
        assert v.action == "allow", used
    v = review_tool_call("write_episode_file", args, ep_dir=episode, scope="creative",
                         root=root, draft_writes_this_turn=DRAFT_FREE_WRITES_PER_TURN)
    assert v.action == "ask"
    assert f"本轮第 {DRAFT_FREE_WRITES_PER_TURN + 1} 次重写草稿" in str(v.request.fields["stop_label"])


@pytest.mark.parametrize("filename", ["01-topic.md", "07-titles.md"])
def test_other_episode_files_card_free_with_history(episode: Path, root: Path, filename: str) -> None:
    """ADR-0030 决策 3：其余期文件免卡；覆盖前留底到 _agent/file-history/（内容为旧版）。"""
    from pipeline.agent.tools import write_episode_file

    v = review_tool_call("write_episode_file", {"filename": filename, "content": "x", "confirmed": True},
                         ep_dir=episode, scope="creative", root=root)
    assert v.action == "allow"
    (episode / filename).write_text("旧版", encoding="utf-8")
    write_episode_file(episode, filename, "新版", confirmed=True, root=root)
    hist = list((episode / "_agent" / "file-history").glob(f"*-{filename}"))
    assert [h.read_text(encoding="utf-8") for h in hist] == ["旧版"]
    assert (episode / filename).read_text(encoding="utf-8") == "新版"


def test_draft_write_counter_through_real_turns(
    episode: Path, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端：一轮里连写 5 次草稿 → 第 4 次弹卡（人批准后清零）→ 第 5 次免卡；下一轮重新计数。"""
    from pipeline.agent import llm as llm_mod

    monkeypatch.setenv("AVA_TEST_KEY", "k")
    state = {"n": 0, "writes": 0}
    per_turn = {1: 5, 2: 3}

    def scripted(messages, tools=None, **kw):
        state["n"] += 1
        if state["n"] > 30:
            raise AssertionError("模型请求超过 30 次：脚本没有停下")
        turn = 1 if state["n"] <= per_turn[1] + 1 else 2
        done = state["writes"] - (0 if turn == 1 else per_turn[1])
        if done < per_turn[turn]:
            state["writes"] += 1
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"c{state['n']}", "type": "function", "function": {
                    "name": "write_episode_file",
                    "arguments": json.dumps({"filename": "02-script.draft.md",
                                             "content": f"第 {state['writes']} 版"}, ensure_ascii=False)}}]}
        return {"role": "assistant", "content": "写完了"}

    monkeypatch.setattr(llm_mod, "chat_complete", scripted)
    channel = FakeChannel(["approve"])
    host = SessionHost(episode, root=root, channel=channel)
    host.ensure_lease().begin("sid-draft-limit")
    session = AgentSession(host, scope_mode="creative", persist=True)
    messages = _seed_messages()
    tracker = SessionContextTracker()

    session.run_turn("改段落三", messages=messages, scope="creative", status=None, tracker=tracker, root=root)
    cards = [r for r in channel.requests if r.kind == "tool_call"]
    assert len(cards) == 1, "一轮 5 次写草稿只该在第 4 次弹一张卡"
    assert "本轮第 4 次重写草稿" in str(cards[0].fields["stop_label"])
    assert (episode / "02-script.draft.md").read_text(encoding="utf-8") == "第 5 版"

    session.run_turn("再改一下", messages=messages, scope="creative", status=None, tracker=tracker, root=root)
    assert len([r for r in channel.requests if r.kind == "tool_call"]) == 1, "新一轮计数应归零"
    assert (episode / "02-script.draft.md").read_text(encoding="utf-8") == "第 8 版"


# ---------------------------------------------------------------------------
# D47：02-script.md 的审查——前提不满足时弹卡前就拒（ADR-0030 起成立的写入免卡）
# ---------------------------------------------------------------------------


def test_d47_script_write_card_free_and_kept_in_history(episode: Path, root: Path) -> None:
    """ADR-0030 决策 3（取代 D47 的「每次弹卡带 diff」）：定稿写入免卡，回退靠 script-history 全量留底。"""
    from pipeline.agent.tools import write_episode_file

    (episode / "02-script.md").write_text("配音：旧\n", encoding="utf-8")
    args = {"filename": "02-script.md", "edits": [{"old": "旧", "new": "新"}]}
    v = review_tool_call("write_episode_file", args, ep_dir=episode, scope="creative", root=root,
                         draft_writes_this_turn=0)
    assert v.action == "allow"
    write_episode_file(episode, "02-script.md", "配音：新\n", confirmed=True, root=root)
    hist = list((episode / "_agent" / "script-history").glob("*-02-script.md"))
    assert [h.read_text(encoding="utf-8") for h in hist] == ["配音：旧\n"]


def test_d135_existing_script_rejects_content_both_layers(episode: Path, root: Path) -> None:
    """D135：定稿存在后只收 edits。审卡层在弹卡前拒，执行层（绕过审卡的直接调用）同样拒，磁盘一字不动。"""
    from pipeline.agent.tools import ToolContext, execute_tool

    (episode / "02-script.md").write_text("配音：人手改过\n", encoding="utf-8")
    args = {"filename": "02-script.md", "content": "配音：模型上下文里的旧版\n"}
    v = review_tool_call("write_episode_file", args, ep_dir=episode, scope="creative", root=root,
                         draft_writes_this_turn=0)
    assert v.action == "reject" and "只能用 edits" in v.reason
    out = execute_tool("write_episode_file", args,
                       ToolContext(root=root, episode_dir=episode, scope="creative", confirmed=True))
    assert out["ok"] is False and "只能用 edits" in out["error"]
    assert (episode / "02-script.md").read_text(encoding="utf-8") == "配音：人手改过\n"
    assert not (episode / "_agent" / "script-history").exists()


def test_d135_content_still_allowed_for_draft_and_other_files(episode: Path, root: Path) -> None:
    """D135 只管人会手改的定稿：草稿（模型自己的工作稿）与其他白名单文件已存在时照收 content。"""
    (episode / "02-script.draft.md").write_text("旧草稿\n", encoding="utf-8")
    (episode / "07-titles.md").write_text("旧标题\n", encoding="utf-8")
    for name in ("02-script.draft.md", "07-titles.md"):
        v = review_tool_call("write_episode_file", {"filename": name, "content": "新\n"}, ep_dir=episode,
                             scope="creative", root=root, draft_writes_this_turn=0)
        assert v.action == "allow", (name, v.reason)


def test_d47_review_rejects_before_card(episode: Path, root: Path) -> None:
    v = review_tool_call("write_episode_file", {"filename": "02-script.md", "content": "x"},
                         ep_dir=episode, scope="creative", root=root)
    assert v.action == "reject" and "还不存在" in v.reason
    (episode / "02-script.md").write_text("定稿", encoding="utf-8")
    v = review_tool_call("write_episode_file", {"filename": "02-script.draft.md", "content": "x"},
                         ep_dir=episode, scope="creative", root=root, draft_writes_this_turn=0)
    assert v.action == "reject" and "基线" in v.reason


# ---------------------------------------------------------------------------
# D48：edits 不成立在弹卡前拒；工具行摘要不再是截断的 JSON
# ---------------------------------------------------------------------------


def test_d48_bad_edits_rejected_before_card(episode: Path, root: Path) -> None:
    (episode / "02-script.md").write_text("配音：甲。\n配音：甲。\n", encoding="utf-8")
    v = review_tool_call("write_episode_file",
                         {"filename": "02-script.md", "edits": [{"old": "配音：甲。", "new": "x"}]},
                         ep_dir=episode, scope="creative", root=root)
    assert v.action == "reject" and "出现了 2 次" in v.reason
    v = review_tool_call("write_episode_file",
                         {"filename": "02-script.md", "edits": [{"old": "配音：甲。\n配音：甲。", "new": "x"}]},
                         ep_dir=episode, scope="creative", root=root)
    assert v.action == "allow"  # 成立的 edits 照常放行（ADR-0030 起免卡）


def test_d48_tool_summary_for_writes_and_pipeline() -> None:
    from pipeline.agent.session import tool_summary

    assert tool_summary("write_episode_file", {"filename": "02-script.md", "edits": [{}, {}]}) == "02-script.md · 局部 2 处"
    assert tool_summary("write_episode_file", {"filename": "02-script.draft.md", "content": "字" * 2600}) == (
        "02-script.draft.md · 整篇 7.6 KB"  # 2600 × 3 字节 = 7800 B ÷ 1024 = 7.62
    )
    assert tool_summary("run_pipeline", {"command": "check_script 02-script.draft.md"}) == "check_script 02-script.draft.md"


# ---------------------------------------------------------------------------
# D67：恢复时对历史消息做全 role 脱敏投影（spec archive/2026-10-10-resume-scrub-spec.md）
# ---------------------------------------------------------------------------

_D67_DIRTY = "config/cloud.local.json"   # D89 前是 03-audio/manifest.json（已不受限）


def _d67_log(episode: Path, sid: str, messages: list[dict]) -> "EpisodeLease":
    """把给定消息逐条写进日志（user/assistant/tool 混合），返回租约。"""
    lease = EpisodeLease.acquire(episode)
    lease.begin(sid, resumed_from_seq=0)
    lease.append({"k": "session_start", "schema": 1, "sid": sid, "seq": 1,
                  "episode": episode.name, "scope_mode": "auto",
                  "resident_sha256": "0" * 64, "pid": 1})
    for seq, message in enumerate(messages, start=2):
        lease.append({"k": "msg", "sid": sid, "seq": seq, "turn_id": "t1",
                      "origin": "user" if message["role"] == "user" else message["role"],
                      "message": message})
    return lease


def test_d67_resume_scrubs_all_roles(root: Path, episode: Path) -> None:
    """用例 1：user / assistant / tool 三 role 的受限字面量恢复后全部为 [已脱敏]；
    assistant 的 tool_calls 参数不动（ADR-0026 双保险）。（锁「只 scrub tool 是假修复」）"""
    sid = "sid-d67"
    dirty_args = json.dumps({"path": _D67_DIRTY}, ensure_ascii=False)
    lease = _d67_log(episode, sid, [
        {"role": "user", "content": f"规程旧版提到了 {_D67_DIRTY} 这个文件"},
        {"role": "assistant", "content": f"我去读 {_D67_DIRTY}"},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "read_artifact", "arguments": dirty_args}}]},
        {"role": "tool", "tool_call_id": "c1", "content": f'{{"ok":true,"path":"{_D67_DIRTY}"}}'},
    ])
    host = SessionHost(episode, root=root, channel=FakeChannel([]))
    host.lease = lease
    state = prepare_resume(host, sid)
    assert state["status"] == "resumed"
    for m in state["messages"]:
        if isinstance(m.get("content"), str):
            assert _D67_DIRTY not in m["content"], f"{m['role']} 角色的受限字面量没脱敏"
            assert "[已脱敏]" in m["content"]
    call = next(m for m in state["messages"] if m.get("tool_calls"))
    assert call["tool_calls"][0]["function"]["arguments"] == dirty_args, "tool_calls 参数不脱敏（双保险）"


def test_d67_resume_does_not_touch_log(root: Path, episode: Path) -> None:
    """用例 2：投影不动盘——恢复前后 session.jsonl 逐字节一致。"""
    import hashlib

    sid = "sid-d67-clean-log"
    lease = _d67_log(episode, sid, [
        {"role": "user", "content": f"历史里的 {_D67_DIRTY}"},
        {"role": "assistant", "content": "好的"},
    ])
    before = hashlib.sha256((episode / "session.jsonl").read_bytes()).hexdigest()
    host = SessionHost(episode, root=root, channel=FakeChannel([]))
    host.lease = lease
    state = prepare_resume(host, sid)
    assert state["status"] == "resumed"
    after = hashlib.sha256((episode / "session.jsonl").read_bytes()).hexdigest()
    assert before == after, "prepare_resume 对日志零写入"


def test_d67_scrub_is_idempotent_on_clean_history(root: Path, episode: Path) -> None:
    """用例 3：无受限字面量的消息重建后逐字节不变（幂等）。"""
    sid = "sid-d67-clean"
    original = [
        {"role": "user", "content": "干净的问题"},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "c1", "type": "function",
            "function": {"name": "read_artifact", "arguments": '{"path":"01-topic.md"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": '{"ok":true}'},
        {"role": "assistant", "content": "干净的回答"},
    ]
    lease = _d67_log(episode, sid, original)
    host = SessionHost(episode, root=root, channel=FakeChannel([]))
    host.lease = lease
    state = prepare_resume(host, sid)
    assert [m.get("content") for m in state["messages"]] == [m.get("content") for m in original]
    assert state["messages"][1]["content"] is None, "非字符串 content 不动、不报错"


@pytest.mark.skipif(
    not (REPO / "data/episodes/2026-09-21-东京喰种-雾岛董香人物志-二/session.jsonl").exists(),
    reason="数据盘未挂载（真实回放需要董香二期日志）",
)
def test_d67_real_toukai2_log_passes_egress_after_resume() -> None:
    """用例 4（真实回放）：董香二期日志走 prepare_resume → 过生产口径出网断言 → 不抛。

    复现人实验（2026-10-10）的「全 role scrub → 通过」行。只读：该日志 plan_repairs=0、
    无残行（施工时已核），假租约的 append/truncate 挂上AssertionError，写入即炸。
    """
    from pipeline.agent.assembly import route_trusted_texts
    from pipeline.agent.tools import assert_egress_boundary

    ep = REPO / "data/episodes/2026-09-21-东京喰种-雾岛董香人物志-二"
    raw = (ep / "session.jsonl").read_bytes()
    sid = "294d0a7ea4b3a71e"  # 该日志唯一 sid（施工时实测）

    class ReadOnlyLease:
        def __init__(self) -> None:
            self.sid: str | None = None
            self.seq = 0

        def read(self) -> bytes:
            return raw

        def begin(self, sid_: str, *, resumed_from_seq: int = 0) -> None:
            self.sid, self.seq = sid_, resumed_from_seq

        def truncate_torn_tail(self) -> None:
            raise AssertionError("真实日志出现残行，不许在测试里截断它")

        def append(self, record: dict) -> None:
            raise AssertionError(f"真实回放不许写盘: {record!r}")

    host = SessionHost(ep, root=None, channel=FakeChannel([]))
    host.lease = ReadOnlyLease()  # type: ignore[assignment]
    state = prepare_resume(host, sid)
    assert state["status"] == "resumed"
    # D89：这份日志里的受限字面量全是 03-audio/manifest.json（作业打印的产物路径），现在它不受限，
    # 不靠投影也能发出——这正是 D89 要的：旧日志续跑不会再被路径字面量拦下
    assert "03-audio/manifest.json" in raw.decode("utf-8"), "日志里确实还留着当年的触发字面量"
    trusted = route_trusted_texts("creative")   # 生产装配口径（真仓库根）
    assert_egress_boundary(
        "https://api.openai.com/v1/chat/completions",
        {"messages": [{"role": "system", "content": "常驻层"}, *state["messages"]]},
        trusted_texts=trusted,
    )


def test_future_tool_without_side_effect_is_fail_closed(episode: Path, root: Path, monkeypatch) -> None:
    """ADR-0030 决策 5：未登记进免卡表、也没声明 side_effect 的新工具一律弹卡；声明 side_effect=False 才免卡。"""
    from pipeline.agent import tools as tools_mod

    monkeypatch.setitem(tools_mod.TOOL_SCHEMAS, "future_tool", {"name": "future_tool", "parameters": {}})
    v = review_tool_call("future_tool", {}, ep_dir=episode, scope="creative", root=root)
    assert v.action == "ask"
    monkeypatch.setitem(tools_mod.TOOL_SCHEMAS, "future_tool", {"name": "future_tool", "parameters": {}, "side_effect": False})
    assert review_tool_call("future_tool", {}, ep_dir=episode, scope="creative", root=root).action == "allow"


# ---------------------------------------------------------------------------
# D80（R2 ①）：bash 的 tool 帧带 description（工具行主文本）
# ---------------------------------------------------------------------------


def test_d80_bash工具帧两阶段都带用途_剥控制字符_非bash不带(episode: Path) -> None:
    channel = FakeChannel()
    host = SessionHost(episode, root=None, channel=channel)
    session = AgentSession(host, scope_mode="creative", persist=False)
    ok = json.dumps({"ok": True, "result": {"ok": True}})
    session._on_trace({"phase": "start", "index": 0, "name": "bash", "args": {"command": "ls -la", "description": " 列出\x07期目录\n"}})
    session._on_trace({"phase": "end", "index": 0, "name": "bash", "content": ok})
    session._on_trace({"phase": "start", "index": 1, "name": "bash", "args": {"command": "pwd"}})
    session._on_trace({"phase": "start", "index": 2, "name": "read_artifact", "args": {"path": "01-topic.md", "description": "x"}})
    frames = [payload for kind, payload in channel.shown if kind == "tool"]
    assert [(f["index"], f["phase"], f.get("description")) for f in frames] == [
        (0, "start", "列出期目录"),   # 控制字符剥掉、首尾空白去掉
        (0, "end", "列出期目录"),     # end 复用 start 时的值
        (1, "start", ""),             # 模型没给：键照样在（TS 侧 bash 帧必带），空串
        (2, "start", None),           # 非 bash 不带
    ]
    assert "description" not in frames[3]


# ---------------------------------------------------------------------------
# D118（人选 A）：退出码 1 属正常结果的失败调用带 verdict，人看的状态不再是「执行失败」
# ---------------------------------------------------------------------------


def _rc(rc: int, ok: bool = False, argv: list[str] | None = None) -> str:
    return json.dumps({"ok": True, "result": {"ok": ok, "returncode": rc, **({"argv": argv} if argv else {})}})


@pytest.mark.parametrize("command,verdict", [
    # 2026-10-19 supercell 卷二那一轮的原命令
    ("diff -u _agent/script-history/20261018T023044986498000-02-script.md 02-script.md", "有差异"),
    ("python3 -m pipeline.check_script 02-script.draft.md", "机检未通过"),
    ("find /Volumes -name '*x*' 2>/dev/null", None),              # 遇无权限目录返回 1：不在表里，照旧失败
    ("git diff HEAD 02-script.md", None),                           # 真失败
    ("cat ../../config/voice.json", None),                          # 真失败
    ("ls -la 02-diff.patch 2>/dev/null || echo \"no patch\"", None),  # 复合命令：退出码不知道是谁给的
    ("grep -rn 但是 02-script.md", "无匹配"),
    ("diff a b 2>&1", "有差异"),                                     # 无害重定向不算复合
    ("diff a b | head", None),
    ("LC_ALL=C /usr/bin/rg x .", "无匹配"),
    ("uv run python -m pipeline.check_script 02-script.md", "机检未通过"),
])
def test_d118_bash语义表(command: str, verdict: str | None) -> None:
    from pipeline.agent.session import tool_verdict

    assert tool_verdict("bash", command, _rc(1)) == verdict


def test_d118_只认退出码1的失败_run_pipeline只认check_script() -> None:
    from pipeline.agent.session import tool_verdict

    assert tool_verdict("bash", "diff a b", _rc(2)) is None          # 用法错 / 文件不存在
    assert tool_verdict("bash", "grep x f", _rc(0, ok=True)) is None
    assert tool_verdict("run_pipeline", "", _rc(1, argv=["py", "-m", "pipeline.check_script", "ep"])) == "机检未通过"
    assert tool_verdict("run_pipeline", "", _rc(1, argv=["py", "-m", "pipeline.tts", "ep"])) is None
    assert tool_verdict("read_artifact", "diff a b", _rc(1)) is None
    assert tool_verdict("bash", "diff a b", "不是 JSON") is None


def test_d118_工具帧end阶段带verdict_成功与真失败不带(episode: Path) -> None:
    channel = FakeChannel()
    session = AgentSession(SessionHost(episode, root=None, channel=channel), scope_mode="creative", persist=False)
    session._on_trace({"phase": "start", "index": 0, "name": "bash", "args": {"command": "diff -u a b"}})
    session._on_trace({"phase": "end", "index": 0, "name": "bash", "content": _rc(1)})
    session._on_trace({"phase": "start", "index": 1, "name": "bash", "args": {"command": "cat ../../x"}})
    session._on_trace({"phase": "end", "index": 1, "name": "bash", "content": _rc(1)})
    session._on_trace({"phase": "start", "index": 2, "name": "bash", "args": {"command": "diff a a"}})
    session._on_trace({"phase": "end", "index": 2, "name": "bash", "content": _rc(0, ok=True)})
    ends = [p for k, p in channel.shown if k == "tool" and p["phase"] == "end"]
    assert [(f["ok"], f.get("verdict")) for f in ends] == [(False, "有差异"), (False, None), (True, None)]
    assert "verdict" not in ends[1] and "verdict" not in ends[2]
    starts = [p for k, p in channel.shown if k == "tool" and p["phase"] == "start"]
    assert all("verdict" not in f for f in starts)


def test_d118_历史帧同样带verdict() -> None:
    from pipeline.agent.protocol import _send_history

    def call(cid: str, name: str, args: dict) -> dict:
        return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}

    records = [
        {"k": "msg", "origin": "assistant", "message": {"role": "assistant", "content": None, "tool_calls": [
            call("c1", "bash", {"command": "grep 但是 02-script.md"}), call("c2", "bash", {"command": "cat x"}),
            call("c3", "run_pipeline", {"command": "check_script"})]}},
        {"k": "msg", "origin": "tool", "message": {"role": "tool", "tool_call_id": "c1", "content": _rc(1)}},
        {"k": "msg", "origin": "tool", "message": {"role": "tool", "tool_call_id": "c2", "content": _rc(1)}},
        {"k": "msg", "origin": "tool", "message": {"role": "tool", "tool_call_id": "c3",
                                                   "content": _rc(1, argv=["py", "-m", "pipeline.check_script", "ep"])}},
    ]

    class W:
        frames: list[dict] = []

        def send(self, f: dict) -> None:
            self.frames.append(f)

    w = W()
    _send_history(w, records)  # type: ignore[arg-type]
    assert [f.get("verdict") for f in w.frames if f["role"] == "tool"] == ["无匹配", None, "机检未通过"]


def test_send_history_skips_rolled_back_status_card() -> None:
    from pipeline.agent.compact import STATUS_CARD_KEY
    from pipeline.agent.protocol import _send_history

    def card(text: str) -> dict:
        return {"role": "user", "content": text, STATUS_CARD_KEY: True}

    records = [
        {"k": "msg", "seq": 1, "turn_id": "t1", "origin": "injection",
         "message": card("[状态卡]\n当前")},
        {"k": "msg", "seq": 2, "turn_id": "t2", "origin": "injection",
         "message": card("[状态卡]\n已回滚")},
        {"k": "turn_rollback", "turn_id": "t2"},
    ]

    class W:
        def __init__(self) -> None:
            self.frames: list[dict] = []

        def send(self, f: dict) -> None:
            self.frames.append(f)

    w = W()
    _send_history(w, records)  # type: ignore[arg-type]
    texts = [f["text"] for f in w.frames]
    assert texts == ["[状态卡]\n当前"]


def test_send_history_legacy_injection_card_without_key() -> None:
    """旧日志没有 _ava_status_card：只认 origin=injection 的卡，人的话原样上屏。"""
    from pipeline.agent.protocol import _send_history

    question = "[状态卡] 这行是什么意思？"
    records = [
        {"k": "msg", "seq": 1, "turn_id": "t1", "origin": "user",
         "message": {"role": "user", "content": question}},
        {"k": "msg", "seq": 2, "turn_id": "t1", "origin": "injection",
         "message": {"role": "user", "content": "[状态卡]\n旧1"}},
        {"k": "msg", "seq": 3, "turn_id": "t2", "origin": "injection",
         "message": {"role": "user", "content": "[状态卡]\n旧2"}},
    ]

    class W:
        def __init__(self) -> None:
            self.frames: list[dict] = []

        def send(self, f: dict) -> None:
            self.frames.append(f)

    w = W()
    _send_history(w, records)  # type: ignore[arg-type]
    assert [f["text"] for f in w.frames] == [question, "[状态卡]\n旧2"]


def test_assemble_skips_empty_status_card(root: Path, episode: Path) -> None:
    from pipeline.agent.assembly import SessionContextTracker

    host = SessionHost(episode, root=root, channel=FakeChannel([]))
    session = AgentSession(host, scope_mode="creative", persist=True)
    host.ensure_lease()
    tracker = SessionContextTracker()
    tracker.resident_prompt = "R"
    tracker.active_scope = "creative"
    messages: list[dict] = [{"role": "system", "content": "R"}]
    session.messages = messages
    session._status_card = lambda *a, **k: "  \n"  # type: ignore[method-assign]
    session._open_session("creative", tracker, root)
    session._assemble(messages, tracker, None, "creative", "下一句", root=root)
    assert all(str(m.get("content") or "").strip() for m in messages)
    assert not any(str(m.get("content", "")).startswith("[状态卡]") for m in messages)


def test_d174_is_duplicate_tool_result_distinguishes_origin_and_payload() -> None:
    from pipeline.agent.llm import _duplicate_outcome
    from pipeline.agent.session import is_duplicate_tool_result

    dup_normal = json.dumps(_duplicate_outcome("read_artifact"), ensure_ascii=False)
    dup_aged = json.dumps(_duplicate_outcome("read_artifact", aged_exhausted=True), ensure_ascii=False)
    human_rej = json.dumps({"ok": False, "error": "人类拒绝执行该工具调用：重复调用：用户写了这句话"}, ensure_ascii=False)

    assert is_duplicate_tool_result("synthetic_tool", dup_normal) is True
    assert is_duplicate_tool_result("synthetic_tool", dup_aged) is True
    # 真实工具（origin="tool"）哪怕自己返回同文案，也属于真失败而非防重拦截
    assert is_duplicate_tool_result("tool", dup_normal) is False
    assert is_duplicate_tool_result("synthetic_tool", human_rej) is False
    assert is_duplicate_tool_result("synthetic_tool", json.dumps({"ok": True, "error": "重复调用：x"})) is False
    assert is_duplicate_tool_result("synthetic_tool", "not json") is False
    # P2-3：传入不可 JSON 序列化对象时返回 False 而非抛 TypeError
    assert is_duplicate_tool_result("synthetic_tool", object()) is False
    assert is_duplicate_tool_result("synthetic_tool", {"ok": False, "error": object()}) is False


def test_d174_send_history_emits_duplicate_key_only_for_synthetic_duplicates() -> None:
    from pipeline.agent.llm import _duplicate_outcome
    from pipeline.agent.protocol import _send_history

    def call(cid: str, name: str, args: dict) -> dict:
        return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}

    dup_read = json.dumps(_duplicate_outcome("read_artifact"), ensure_ascii=False)
    dup_bash = json.dumps(_duplicate_outcome("bash"), ensure_ascii=False)
    human_rej = json.dumps({"ok": False, "error": "人类拒绝执行该工具调用：不用重跑"}, ensure_ascii=False)

    records = [
        {
            "k": "msg",
            "origin": "assistant",
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    call("c1", "read_artifact", {"path": "facts.jsonl", "query": "Galileo"}),
                    call("c2", "read_artifact", {"path": "facts.jsonl", "query": "Galileo"}),
                    call("c3", "read_artifact", {"path": "missing.md"}),
                    call("c4", "bash", {"command": "ls -la", "description": "列目录"}),
                    call("c5", "bash", {"command": "rm x.tmp", "description": "删除"}),
                ],
            },
        },
        {"k": "msg", "origin": "tool", "message": {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"ok": True, "result": {"text": "ok"}})}},
        {"k": "msg", "origin": "synthetic_tool", "message": {"role": "tool", "tool_call_id": "c2", "content": dup_read}},
        # origin="tool" 的真实报错即使报文碰巧以「重复调用：」开头也不标 duplicate
        {"k": "msg", "origin": "tool", "message": {"role": "tool", "tool_call_id": "c3", "content": dup_read}},
        {"k": "msg", "origin": "synthetic_tool", "message": {"role": "tool", "tool_call_id": "c4", "content": dup_bash}},
        {"k": "msg", "origin": "synthetic_tool", "message": {"role": "tool", "tool_call_id": "c5", "content": human_rej}},
    ]

    class W:
        def __init__(self) -> None:
            self.frames: list[dict] = []

        def send(self, f: dict) -> None:
            self.frames.append(f)

    w = W()
    _send_history(w, records)  # type: ignore[arg-type]
    tool_frames = [f for f in w.frames if f["role"] == "tool"]
    assert len(tool_frames) == 5
    # 仅 c2 / c4 带条件键 duplicate=True；其余省略该键以保 TX-0 双向精确键对拍
    assert "duplicate" not in tool_frames[0] and tool_frames[0]["ok"] is True
    assert tool_frames[1]["duplicate"] is True and tool_frames[1]["ok"] is False and tool_frames[1]["text"] == dup_read
    assert "duplicate" not in tool_frames[2] and tool_frames[2]["ok"] is False
    assert tool_frames[3]["duplicate"] is True and tool_frames[3]["command"] == "ls -la" and tool_frames[3]["description"] == "列目录"
    assert "duplicate" not in tool_frames[4] and tool_frames[4]["ok"] is False


def test_cloud_session_once_authorization_down_revocation_and_signal_preview(tmp_path: Path, monkeypatch):
    """2026-12-05 审批重构核心回归：开机批一次 → 同槽位常规 run 免重复弹卡 → down 成功/up 失败即撤销；
    保留 bash ssh 防外泄拦截；precheck 中性分级与信号优先预览。"""
    from pipeline import paths as p_mod
    from pipeline.agent.session import (
        AgentSession,
        HumanAnswer,
        HumanChannel,
        SessionHost,
        review_tool_call,
        tool_result_preview,
        tool_verdict,
    )

    repo = tmp_path / "repo"
    ep = repo / "data" / "episodes" / "2026-12-05-demo"
    ep.mkdir(parents=True)
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "cloud.json").write_text(
        json.dumps({"provider": "colab", "providers": {"colab": {"ssh_host": "ava-colab", "billing_unit": "cu"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(p_mod, "ROOT", repo)
    monkeypatch.setattr(p_mod, "DATA", repo / "data")
    monkeypatch.setattr(p_mod, "CONFIG", repo / "config")

    asked: list[str] = []

    class RecordingChannel(HumanChannel):
        name = "test"

        def show(self, kind: str, payload: dict) -> None:
            pass

        def ask(self, request) -> HumanAnswer:
            asked.append(str(request.fields.get("target", "")))
            return HumanAnswer(
                request_id=request.request_id, decision="approve", feedback=None, latency_s=0.5, channel="test"
            )

    ch = RecordingChannel()
    host = SessionHost(ep, root=repo, channel=ch, ephemeral=True)
    sess = AgentSession(host, scope_mode="pipeline", persist=False)
    sess._scope = "pipeline"

    # 1. cloud up --provider colab 弹卡一次（含 GPU 与授权范围说明）；
    #    P0-5：审批通过后、命令真正执行完成前，绝不提前写入 cloud_session_authorized
    v_up = review_tool_call(
        "run_pipeline", {"command": "cloud up --provider colab --gpu T4"}, ep_dir=ep, scope="pipeline", root=repo
    )
    assert v_up.action == "ask"
    assert "目标显卡: T4" in v_up.request.card_text
    assert "自动放行" in v_up.request.card_text

    d_up = sess._review("run_pipeline", {"command": "cloud up --provider colab"}, "t1", None, repo, None)
    assert d_up.ok is True and d_up.provenance == "human"
    assert len(asked) == 1
    assert ("colab", "default") not in host.cloud_session_authorized, "up 尚未成功执行完成前不得抢先授予授权"

    # 1b. 若 up 执行被中断或异常失败（无 ok=True / rc=0），不授予任何授权
    sess._on_tool_committed("run_pipeline", {"command": "cloud up --provider colab"}, {"ok": False, "error": "interrupted"})
    assert ("colab", "default") not in host.cloud_session_authorized
    sess._on_tool_committed(
        "run_pipeline",
        {"command": "cloud up --provider colab"},
        {"ok": True, "result": {"ok": False, "returncode": 1, "argv": ["py", "-m", "pipeline.cloud", "up", "--provider", "colab"]}},
    )
    assert ("colab", "default") not in host.cloud_session_authorized

    # 1c. up 成功落史（含经过 _commit_tool / spill 裁剪前的原始 outcome）后才授予 (colab, default)
    sess._on_tool_committed(
        "run_pipeline",
        {"command": "cloud up --provider colab"},
        {"ok": True, "result": {"ok": True, "returncode": 0, "argv": ["py", "-m", "pipeline.cloud", "up", "--provider", "colab"]}},
    )
    assert ("colab", "default") in host.cloud_session_authorized

    # 2. 同槽位常规 cloud run tts 自动放行，不再弹卡，且审批日志记 channel="cloud_session"
    d_run = sess._review("run_pipeline", {"command": "cloud run tts --wait --provider colab"}, "t1", None, repo, None)
    assert d_run.ok is True and d_run.provenance == "session_allow"
    assert len(asked) == 1, "已开机同槽位常规 cloud run 不得再次弹卡"
    approvals = [
        json.loads(line)
        for line in (ep / "_agent" / "approvals.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert approvals[-1]["channel"] == "cloud_session" and approvals[-1]["decision"] == "y"

    # 3. 跨槽位 / 跨后端 / 独立保护操作（down / lib-captions / clean-frames）仍然弹卡
    d_other_slot = sess._review(
        "run_pipeline", {"command": "cloud run tts --provider colab --slot captions"}, "t1", None, repo, None
    )
    assert d_other_slot.ok is True and len(asked) == 2
    d_other_prov = sess._review(
        "run_pipeline", {"command": "cloud run tts --provider autodl"}, "t1", None, repo, None
    )
    assert d_other_prov.ok is True and len(asked) == 3
    d_lib_cap = sess._review(
        "run_pipeline", {"command": "cloud lib-captions DemoPool SP01 --provider colab"}, "t1", None, repo, None
    )
    assert d_lib_cap.ok is True and len(asked) == 4
    d_clean = sess._review(
        "run_pipeline", {"command": "cloud clean-frames --provider colab"}, "t1", None, repo, None
    )
    assert d_clean.ok is True and len(asked) == 5
    d_down = sess._review("run_pipeline", {"command": "cloud down --provider colab"}, "t1", None, repo, None)
    assert d_down.ok is True and len(asked) == 6

    # 4a. cloud down 执行失败（returncode != 0）时保持现状不误撤销
    sess._on_tool_committed(
        "run_pipeline",
        {"command": "cloud down --provider colab"},
        {"ok": True, "result": {"ok": False, "returncode": 1, "argv": ["py", "-m", "pipeline.cloud", "down", "--provider", "colab"]}},
    )
    assert ("colab", "default") in host.cloud_session_authorized

    # 4b. cloud down 执行成功后立即撤销 (colab, default) 授权
    sess._on_tool_committed(
        "run_pipeline",
        {"command": "cloud down --provider colab"},
        {"ok": True, "result": {"ok": True, "returncode": 0, "argv": ["py", "-m", "pipeline.cloud", "down", "--provider", "colab"]}},
    )
    assert ("colab", "default") not in host.cloud_session_authorized
    d_run_after_down = sess._review("run_pipeline", {"command": "cloud run tts --provider colab"}, "t1", None, repo, None)
    assert d_run_after_down.ok is True and len(asked) == 7, "cloud down 成功后下次 cloud run 必须重新弹卡"

    # 5. P0-4 四条审批绕过全部封死：
    # 5a. --slot " auto " 空白填充禁 allow_key 与 cloud_scope，不写授权
    v_auto = review_tool_call(
        "run_pipeline", {"command": 'cloud up --slot " auto "'}, ep_dir=ep, scope="pipeline", root=repo
    )
    assert v_auto.action == "ask" and v_auto.allow_key is None and v_auto.cloud_scope is None
    assert "自动放行" not in v_auto.request.card_text
    sess._on_tool_committed(
        "run_pipeline",
        {"command": 'cloud up --slot " auto "'},
        {"ok": True, "result": {"ok": True, "returncode": 0, "argv": ["py", "-m", "pipeline.cloud", "up", "--slot", " auto "]}},
    )
    assert ("colab", "auto") not in host.cloud_session_authorized

    # 5b. cloud up --help 绝不赋予 cloud_scope / allow_key，也不写入授权
    v_help = review_tool_call(
        "run_pipeline", {"command": "cloud up --help"}, ep_dir=ep, scope="pipeline", root=repo
    )
    assert v_help.action == "ask" and v_help.allow_key is None and v_help.cloud_scope is None
    sess._on_tool_committed(
        "run_pipeline",
        {"command": "cloud up --help"},
        {"ok": True, "result": {"ok": True, "returncode": 0, "argv": ["py", "-m", "pipeline.cloud", "up", "--help"]}},
    )
    assert ("colab", "default") not in host.cloud_session_authorized

    # 5c. 跨后端 session_allow 隔离：active_provider=colab 时批准 cloud up，切到 autodl 后绝不命中旧 allow_key
    (repo / "config" / "cloud.local.json").write_text('{"active_provider": "colab"}', encoding="utf-8")
    v_colab_bare = review_tool_call("run_pipeline", {"command": "cloud up"}, ep_dir=ep, scope="pipeline", root=repo)
    assert v_colab_bare.allow_key == "run_pipeline:cloud up:colab:default"
    host.session_allow.add(v_colab_bare.allow_key)
    (repo / "config" / "cloud.local.json").write_text('{"active_provider": "autodl"}', encoding="utf-8")
    v_autodl_bare = review_tool_call("run_pipeline", {"command": "cloud up"}, ep_dir=ep, scope="pipeline", root=repo)
    assert v_autodl_bare.allow_key == "run_pipeline:cloud up:autodl:default"
    assert v_autodl_bare.allow_key not in host.session_allow

    # 5d. AVA_CLOUD_SLOT 环境变量对齐：审批与执行解析同一槽位
    monkeypatch.setenv("AVA_CLOUD_SLOT", "gpu2")
    v_env_slot = review_tool_call(
        "run_pipeline", {"command": "cloud run tts --provider colab"}, ep_dir=ep, scope="pipeline", root=repo
    )
    assert v_env_slot.cloud_scope == ("run", "colab", "gpu2")
    assert v_env_slot.allow_key == "run_pipeline:cloud run:colab:gpu2"
    monkeypatch.delenv("AVA_CLOUD_SLOT", raising=False)

    # 6. bash ssh 与 bash colab / colab_cli / google-colab-cli 均命中防外泄硬危险且不开放本会话都批准
    for bad_bash in (
        "ssh ava-colab tail -n 20 /content/logs/ava-tts.log",
        "colab new --gpu H100 -s sneaky",
        "python -m colab_cli.cli new --gpu H100",
        "uv tool run google-colab-cli new --gpu A100",
        "uvx google-colab-cli ssh -s ava-default",
    ):
        v_bad_bash = review_tool_call("bash", {"command": bad_bash}, ep_dir=ep, scope="pipeline", root=repo)
        assert v_bad_bash.action == "ask" and v_bad_bash.allow_key is None, f"{bad_bash} 必须弹卡且禁 session_allow"

    # 7. 端到端验证 llm._reject_outcome 生产 precheck=True -> tool_verdict / tool_result_preview 消费
    from pipeline.agent import llm as llm_mod

    precheck_out = llm_mod._reject_outcome(llm_mod.Decision(ok=False, reason="cloud 参数语法错误：bad flag", provenance="precheck"))
    assert precheck_out.get("precheck") is True
    precheck_payload = json.dumps(precheck_out, ensure_ascii=False)
    assert tool_verdict("run_pipeline", "", precheck_payload) == "预检拦截"
    p_meta, p_prev = tool_result_preview("run_pipeline", {}, precheck_payload)
    assert p_meta == "预检拦截" and "bad flag" in (p_prev or "")
    human_reject_out = llm_mod._reject_outcome(llm_mod.Decision(ok=False, reason="人类拒绝", provenance="human"))
    assert "precheck" not in human_reject_out

    # 8. 成功同时有 stdout/stderr：末尾保留 stdout（紧凑态露 [OK]），前置保留 [stderr] 告警（展开/历史回放不丢 WARN）
    ok_meta, ok_prev = tool_result_preview(
        "run_pipeline",
        {},
        {"ok": True, "result": {"returncode": 0, "stdout_tail": "[OK] pull 完成。", "stderr_tail": "WARN minor\nWARN noise"}},
    )
    assert ok_meta is not None and "含提示" in ok_meta
    assert ok_prev is not None
    assert ok_prev.splitlines()[-1] == "[OK] pull 完成。"
    assert any("[stderr] WARN noise" in ln for ln in ok_prev.splitlines())

    # 9. 失败时 FAIL 置顶；Python 长 Traceback 保尾部根因异常（不把底部 CUDA out of memory 裁掉）
    fail_meta, fail_prev = tool_result_preview(
        "run_pipeline",
        {},
        {
            "ok": False,
            "result": {
                "returncode": 1,
                "stdout_tail": "noise line 1\nnoise line 2",
                "stderr_tail": "some preamble\nFAIL 远端启动失败：缺少 data/library\nmore detail\ntail line",
            },
        },
    )
    assert fail_meta is not None and "退出码 1" in fail_meta
    assert fail_prev is not None and fail_prev.splitlines()[0].startswith("FAIL 远端启动失败")

    long_tb = "\n".join(
        ["Traceback (most recent call last):"]
        + [f'  File "m{i}.py", line {i}, in fn{i}\n    call_{i}()' for i in range(1, 12)]
        + ["RuntimeError: CUDA out of memory"]
    )
    # R2-P1-1：stdout 有 15 行正常进度 + stderr 抛 Python Traceback 时，不得把 stdout 拼到尾部裁光 CUDA out of memory
    stdout_15 = "\n".join(f"OK   段落 {i}  5.0s  CER 0%" for i in range(1, 16))
    _, tb_prev = tool_result_preview(
        "run_pipeline",
        {},
        {"ok": False, "result": {"returncode": 1, "stdout_tail": stdout_15, "stderr_tail": long_tb}},
    )
    assert tb_prev is not None and "RuntimeError: CUDA out of memory" in tb_prev
    assert "OK   段落 15" not in tb_prev


def test_cloud_session_authorization_survives_large_output_spill(monkeypatch, tmp_path: Path):
    """P0-5 端到端回归：cloud up / cloud down 输出 >60KB 被 _maybe_spill_single_outcome 裁剪后，
    _commit_tool 仍将未 spill 原结果交给 _on_tool_committed，正确授予与撤销会话授权。"""
    from pipeline import paths as p_mod
    from pipeline.agent import llm as llm_mod
    from pipeline.agent.session import AgentSession, HumanAnswer, HumanChannel, SessionHost

    repo = make_agent_root(tmp_path / "repo", "http://127.0.0.1:9/v1")
    ep = repo / "data" / "episodes" / "ep1"
    ep.mkdir(parents=True)
    (repo / "config" / "cloud.json").write_text(
        json.dumps({"provider": "colab", "providers": {"colab": {"ssh_host": "ava-colab", "billing_unit": "cu"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(p_mod, "ROOT", repo)
    monkeypatch.setattr(p_mod, "DATA", repo / "data")
    monkeypatch.setattr(p_mod, "CONFIG", repo / "config")

    asked_count = {"n": 0}

    class AutoApproveChannel(HumanChannel):
        name = "test"

        def show(self, kind: str, payload: dict) -> None:
            pass

        def ask(self, request) -> HumanAnswer:
            asked_count["n"] += 1
            return HumanAnswer(
                request_id=request.request_id, decision="approve", feedback=None, latency_s=0.1, channel="test"
            )

    host = SessionHost(ep, root=repo, channel=AutoApproveChannel(), ephemeral=True)
    sess = AgentSession(host, scope_mode="pipeline", persist=False)
    sess._scope = "pipeline"
    sess._root = repo

    big_stdout = "x" * 70_000
    step_idx = {"i": 0}

    def fake_complete(*a, **k):
        i = step_idx["i"]
        step_idx["i"] += 1
        if i == 0:
            # 同批 [up, run]（total_calls_in_step == 2）触发 Layer 2 spill，验证 up 授予后同批 run 自动免卡
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "run_pipeline", "arguments": json.dumps({"command": "cloud up --provider colab"})},
                    },
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {"name": "run_pipeline", "arguments": json.dumps({"command": "cloud run tts --provider colab"})},
                    },
                ],
            }
        if i == 1:
            assert ("colab", "default") in host.cloud_session_authorized, "大输出 spill 后 up 仍须完成授权"
            assert asked_count["n"] == 1, "同批 cloud run 必须吃上 up 刚授予的会话授权，不弹第二张卡"
            # 同批 [down, status]（total_calls_in_step == 2）触发 Layer 2 spill，验证 down 仍正确撤销授权
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c3",
                        "type": "function",
                        "function": {"name": "run_pipeline", "arguments": json.dumps({"command": "cloud down --provider colab"})},
                    },
                    {
                        "id": "c4",
                        "type": "function",
                        "function": {"name": "run_pipeline", "arguments": json.dumps({"command": "cloud status --provider colab"})},
                    },
                ],
            }
        assert ("colab", "default") not in host.cloud_session_authorized, "大输出 spill 后 down 仍须完成撤销"
        return {"role": "assistant", "content": "完成"}

    def fake_exec(name, args, ctx):
        cmd = args["command"]
        if "up" in cmd:
            argv = ["py", "-m", "pipeline.cloud", "up", "--provider", "colab"]
        elif "down" in cmd:
            argv = ["py", "-m", "pipeline.cloud", "down", "--provider", "colab"]
        elif "run" in cmd:
            argv = ["py", "-m", "pipeline.cloud", "run", "data/episodes/ep1", "tts", "--provider", "colab"]
        else:
            argv = ["py", "-m", "pipeline.cloud", "status", "--provider", "colab"]
        return {
            "ok": True,
            "result": {
                "ok": True,
                "returncode": 0,
                "argv": argv,
                "stdout_tail": big_stdout,
                "stderr_tail": "",
            },
        }

    monkeypatch.setattr(llm_mod, "execute_tool", fake_exec)
    monkeypatch.setattr(llm_mod, "chat_complete", fake_complete)
    msgs: list[dict] = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    control = llm_mod.LoopControl(
        interrupt=None,
        review=lambda name, args: sess._review(name, args, "t1", None, repo, None),
        commit=lambda msg, kind: msgs.append(msg),
        on_tool_committed=sess._on_tool_committed,
    )
    from pipeline.agent.tools import ToolContext

    llm_mod.run_tool_loop(
        msgs,
        ctx=ToolContext(scope="pipeline", episode_dir=ep, root=repo, confirmed=True),
        scope="pipeline",
        config=llm_mod.LLMConfig(
            base_url="http://127.0.0.1:9/v1",
            api_key="test",
            model="test-model",
        ),
        root=repo,
        control=control,
    )
    assert step_idx["i"] == 3
    assert asked_count["n"] == 2  # up 1 次 + down 1 次；run 与 status 均免卡
    # 确认落史的 up 与 down 确实被 spill 裁剪（剥离了 argv），从而实证 _commit_tool 透传未 spill 原结果生效
    tool_msgs = [json.loads(m["content"]) for m in msgs if m.get("role") == "tool"]
    assert len(tool_msgs) == 4
    assert (tool_msgs[0].get("result") or {}).get("spilled") is True
    assert "argv" not in (tool_msgs[0].get("result") or {})
    assert (tool_msgs[2].get("result") or {}).get("spilled") is True
    assert "argv" not in (tool_msgs[2].get("result") or {})


def test_d178_cloud_slots审批绑定多槽位集合_禁止default越权放行(tmp_path):
    """D178 P0-3：cloud run --slots t1,t2,t3 不得退化为 default 槽位；仅授权 default 或部分槽位时必须弹卡。"""
    from pipeline.agent.session import (
        AgentSession,
        HumanAnswer,
        SessionHost,
        review_tool_call,
    )

    repo = tmp_path / "repo"
    ep = repo / "data" / "episodes" / "01-slots"
    ep.mkdir(parents=True)
    (repo / "config").mkdir()

    v = review_tool_call(
        "run_pipeline",
        {"command": "cloud run tts --slots t1,t2,t3"},
        ep_dir=ep,
        root=repo,
        scope="pipeline",
        session_kind="episode",
    )
    assert v.action == "ask"
    assert v.cloud_scope is None, "多槽位不得退化为单槽位 cloud_scope=(..., default)"
    assert v.cloud_scopes == (("run", "autodl", "t1"), ("run", "autodl", "t2"), ("run", "autodl", "t3"))
    assert v.allow_key == "run_pipeline:cloud run:slots:autodl:t1,autodl:t2,autodl:t3"
    assert v.cloud_run_auto_eligible is True

    # 验证 AgentSession._review：仅批准过 default 或仅批准过 t1,t2 时，必须弹卡不可免卡；全部 t1,t2,t3 获批后才免卡
    asked = {"n": 0}

    class _StubChannel:
        def show(self, *_a, **_k):
            pass

        def ask(self, req):
            asked["n"] += 1
            return HumanAnswer(request_id=req.request_id, decision="reject", feedback="", latency_s=0.0, channel="test")

    host = SessionHost(ep, root=repo, channel=_StubChannel(), ephemeral=True)
    sess = AgentSession(host, scope_mode="pipeline", persist=False)

    # 1) 仅授权 default → 必须弹卡，绝不越权放行 t1,t2,t3
    host.cloud_session_authorized = {("autodl", "default")}
    dec1 = sess._review("run_pipeline", {"command": "cloud run tts --slots t1,t2,t3"}, "t1", None, repo, None)
    assert dec1.ok is False and asked["n"] == 1

    # 2) 仅授权 t1,t2（缺 t3）→ 仍必须弹卡
    host.cloud_session_authorized = {("autodl", "t1"), ("autodl", "t2")}
    dec2 = sess._review("run_pipeline", {"command": "cloud run tts --slots t1,t2,t3"}, "t2", None, repo, None)
    assert dec2.ok is False and asked["n"] == 2

    # 3) 全部 t1,t2,t3 均已在本会话获批开机 → 允许免卡自动放行
    host.cloud_session_authorized = {("autodl", "t1"), ("autodl", "t2"), ("autodl", "t3")}
    dec3 = sess._review("run_pipeline", {"command": "cloud run tts --slots t1,t2,t3"}, "t3", None, repo, None)
    assert dec3.ok is True and asked["n"] == 2

    # 4) Round-2 P1-4：active_provider=autodl 而槽位 t1,t2 绑定 colab 时，审批卡必须准确展示多槽位与 Colab CU 口径
    (repo / "config" / "cloud.json").write_text(json.dumps({"provider": "autodl"}), encoding="utf-8")
    (repo / "config" / "cloud.local.json").write_text(json.dumps({
        "active_provider": "autodl",
        "profiles": {
            "autodl": {"slots": {"a1": {"ssh_host": "ava-a1"}}},
            "colab": {"slots": {"t1": {"ssh_host": "ava-c1"}, "t2": {"ssh_host": "ava-c2"}}},
        },
    }), encoding="utf-8")
    v_colab = review_tool_call(
        "run_pipeline",
        {"command": "cloud run tts --slots t1,t2"},
        ep_dir=ep, root=repo, scope="pipeline", session_kind="episode",
    )
    assert v_colab.request is not None
    card_text = v_colab.request.card_text
    card_danger = str(v_colab.request.fields.get("danger", ""))
    assert "槽位: t1,t2" in card_text
    assert "Colab" in card_text and "CU" in card_danger

    # 混合后端（t1=colab, a1=autodl）→ 同时明确标注混合云端与两类计费提示
    v_mix = review_tool_call(
        "run_pipeline",
        {"command": "cloud run tts --slots t1,a1"},
        ep_dir=ep, root=repo, scope="pipeline", session_kind="episode",
    )
    assert v_mix.request is not None
    mix_text = v_mix.request.card_text
    mix_danger = str(v_mix.request.fields.get("danger", ""))
    assert "槽位: t1,a1" in mix_text and "混合云端" in mix_text
    assert "CU" in mix_danger and "AutoDL" in mix_danger

