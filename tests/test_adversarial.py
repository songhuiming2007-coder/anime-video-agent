"""02.8 零上下文对抗审查（D48 ②，spec 2026-10-09-adversarial-review-spec.md）。临时夹具，不碰真实 data/。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from pipeline import adversarial as adv
from pipeline.agent import llm as llm_mod

# 段 1 有锚点 S02E07 19:48；配音 36 字 → 窗口 [19:33, 19:48 + 5 s + 15 s = 20:08]
SCRIPT = (
    "## 段落 1\n\n配音：回到房间的董香闭上双眼，喃喃自语：刚见面就动手，他肯定会不好意思回来的吧。\n\n"
    "画面：\n  锚点: S02E07 19:48\n  查询: 刚见面就动手\n\n"
    "## 段落 2\n\n配音：随后她抹掉眼泪，咬牙挤出一句，学习吧。\n\n"
    "画面：\n  锚点: 无（氛围段）\n  查询: 书桌前的董香\n"
)
SUB_LINES = [
    (1170.0, "早一点的台词"),
    (1189.5, "好不容易见面就突然揍人还说那种话"),
    (1194.0, "他会不好意思回来的吧"),
    (1500.0, "很久以后的台词"),
]
NOTES = "# 东京喰种\n\n## 雾岛董香\n\n第二季第七集，董香在房间里对雏实说起金木。\n"
PRESENCE = ["  19:49.06-19:54.07  董香",
            "本集 315 个镜头，115 个有已识别角色；只列已贴名、脸被检出的角色——没列出不等于不在场。"]


def _units(lines: list[tuple[float, str]]) -> list[dict]:
    """subindex 的 WINDOW=2 滑窗：unit_i = line_i + " " + line_{i+1}，末单元只有一句。"""
    out = []
    for i, (start, text) in enumerate(lines):
        nxt = lines[i + 1][1] if i + 1 < len(lines) else None
        out.append({"start": start, "end": start + 2, "text": f"{text} {nxt}" if nxt else text})
    return out


@pytest.fixture
def presence_calls() -> list[tuple]:
    return []


@pytest.fixture
def ep(tmp_path: Path, monkeypatch, presence_calls: list[tuple]) -> Path:
    d = tmp_path / "data" / "episodes" / "T1"
    d.mkdir(parents=True)
    (d / "01-topic.md").write_text("# 选题\n番: 东京喰种\n", encoding="utf-8")
    (d / "02-script.draft.md").write_text(SCRIPT, encoding="utf-8")
    index = tmp_path / "index"
    index.mkdir()
    (index / "东京喰种_S02E07.json").write_text(json.dumps({"units": _units(SUB_LINES)}, ensure_ascii=False),
                                              encoding="utf-8")
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "东京喰种.md").write_text(NOTES, encoding="utf-8")
    monkeypatch.setattr(adv, "INDEX_DIR", index)
    monkeypatch.setattr(adv, "NOTES_DIR", notes)
    def fake_presence(anime, key, start, end, cache):
        presence_calls.append((anime, key, round(start, 2), round(end, 2)))
        return list(PRESENCE)

    monkeypatch.setattr(adv, "presence_lines", fake_presence)
    return d


# ---- 证据预取 ----


def test_evidence_window_and_sources(ep: Path, presence_calls: list[tuple]):
    ev = adv.gather_evidence(ep, "02-script.draft.md")
    s1, s2 = ev.segments
    assert s1.anchors == ["东京喰种 S02E07 19:48"]
    # 窗口外的 19:30 与 25:00 不给；窗口内两句给
    assert [(k, t, ln) for k, t, ln in s1.subs] == [
        ("S02E07", 1189.5, "好不容易见面就突然揍人还说那种话"), ("S02E07", 1194.0, "他会不好意思回来的吧")]
    voice_len = len("回到房间的董香闭上双眼，喃喃自语：刚见面就动手，他肯定会不好意思回来的吧。")
    assert presence_calls == [("东京喰种", "S02E07", 1173.0, round(1188 + voice_len / 7.2 + 15, 2))]
    assert s1.presence == PRESENCE
    assert s2.anchors == [] and s2.subs == [] and s2.presence == []
    assert ev.notes == {"东京喰种": NOTES}
    assert ev.gaps == []


# D81 PR-3 / M4：无前卷、无 facts.jsonl 的普通期审查输入（system + user 提示）保持确定性基准（不注入前卷或事实库区块）。
# M4 更新：中性化「番剧笔记」→「作品/资料笔记」并在 SYSTEM_PROMPT 补充「事实库」引用规范。
PLAIN_PROMPT_SHA256 = "10f03ed7d751ca3d316570fa40ffec43649612653a952fb05910869d046af1f2"


def test_plain_episode_prompt_unchanged_by_project_layer(ep: Path):
    import hashlib

    ev = adv.gather_evidence(ep, "02-script.draft.md")
    assert ev.prior == [] and ev.facts == [] and ev.unverified_facts == []
    user = adv.build_user_prompt(ev)
    assert "已核验事实库" not in user and "前卷定稿" not in user
    blob = json.dumps([adv.SYSTEM_PROMPT, user], ensure_ascii=False)
    assert hashlib.sha256(blob.encode()).hexdigest() == PLAIN_PROMPT_SHA256


def test_evidence_gaps_are_reported(ep: Path, monkeypatch):
    (adv.INDEX_DIR / "东京喰种_S02E07.json").unlink()
    (adv.NOTES_DIR / "东京喰种.md").unlink()

    def no_presence(anime, key, start, end, cache):
        raise adv.AdversarialError("FAIL 没有《东京喰种》的角色在场索引")

    monkeypatch.setattr(adv, "presence_lines", no_presence)
    ev = adv.gather_evidence(ep, "02-script.draft.md")
    assert ev.gaps == ["没有《东京喰种》的作品/资料笔记", "在场索引不可用：FAIL 没有《东京喰种》的角色在场索引"]
    assert ev.segments[0].gaps == ["没有《东京喰种》S02E07 的字幕索引"]


def test_anime_presence_gap_reported_once_across_many_segments(ep: Path, monkeypatch):
    """片级在场索引缺失在多锚点段下只进 ev.gaps 一次，输入提示词与报告各出现一次；段级字幕缺口照常单列。"""
    multi = (
        "## 段落 1\n\n配音：第一段旁白。\n\n画面：\n  锚点: S02E07 19:48, S02E07 19:54\n\n"
        "## 段落 2\n\n配音：第二段旁白。\n\n画面：\n  锚点: S02E07 19:54\n\n"
        "## 段落 3\n\n配音：第三段旁白。\n\n画面：\n  锚点: S02E08 01:00, S02E08 02:00\n"
    )
    (ep / "02-script.draft.md").write_text(multi, encoding="utf-8")
    err = "FAIL 没有《东京喰种》的角色在场索引"

    def no_presence(anime, key, start, end, cache):
        raise adv.AdversarialError(err)

    monkeypatch.setattr(adv, "presence_lines", no_presence)
    ev = adv.gather_evidence(ep, "02-script.draft.md")
    assert ev.gaps == [f"在场索引不可用：{err}"]
    assert [s.gaps for s in ev.segments] == [[], [], ["没有《东京喰种》S02E08 的字幕索引"]]

    user = adv.build_user_prompt(ev)
    assert user.count(f"在场索引不可用：{err}") == 1
    assert f"全局证据缺口：在场索引不可用：{err}" in user
    assert "证据缺口：没有《东京喰种》S02E08 的字幕索引" in user

    report = adv.render_report(ev, [], "m-test", datetime(2026, 11, 30, 19, 0))
    assert report.count(f"在场索引不可用：{err}") == 1
    assert f"- 在场索引不可用：{err}" in report
    assert "- 段 3：没有《东京喰种》S02E08 的字幕索引" in report


def test_prompt_carries_script_notes_and_per_segment_evidence(ep: Path):
    user = adv.build_user_prompt(adv.gather_evidence(ep, "02-script.draft.md"))
    assert "## 稿件（02-script.draft.md）" in user and "刚见面就动手" in user
    assert "## 作品/资料笔记《东京喰种》" in user and "董香在房间里对雏实说起金木" in user
    assert "### 段 1（锚点：东京喰种 S02E07 19:48）" in user
    assert "S02E07 19:54 他会不好意思回来的吧" in user
    assert "  19:49.06-19:54.07  董香" in user and "没列出不等于不在场" in user
    assert "### 段 2（无锚点）\n（只有稿件与笔记）" in user


# ---- 引用自校：审查者也会编 ----


def _fact(**kw) -> dict:
    base = {"段": "1", "类": "事实", "原文": "刚见面就动手", "问题": "说话人存疑", "判定": "与证据矛盾",
            "出处": {"类型": "字幕", "引用": "S02E07 19:54"}}
    return {**base, **kw}


@pytest.mark.parametrize("item, problem", [
    (_fact(), ""),
    (_fact(出处={"类型": "字幕", "引用": "S02E07 19:49"}), ""),                       # 19:49.5 取整到秒
    (_fact(出处={"类型": "字幕", "引用": "S02E07 20:30"}), "证据里没有 S02E07 20:30 这句字幕"),
    (_fact(出处={"类型": "字幕", "引用": "S02E08 19:54"}), "证据里没有 S02E08 19:54 这句字幕"),
    (_fact(出处={"类型": "字幕", "引用": "19:54"}), "字幕引用「19:54」不是「集号 mm:ss」"),
    (_fact(出处={"类型": "在场索引", "引用": "19:49"}), ""),
    (_fact(出处={"类型": "在场索引", "引用": "19:30"}), "证据里没有 19:30 起的在场镜头"),
    (_fact(出处={"类型": "笔记", "引用": "董香在房间里对雏实说起金木"}), ""),
    (_fact(出处={"类型": "笔记", "引用": "董香在天桥上对西尾锦说"}), "笔记摘句不在笔记里"),
    (_fact(出处={"类型": "无", "引用": ""}), "「与证据矛盾」必须给出处"),
    (_fact(判定="无出处", 出处={"类型": "无", "引用": ""}), ""),
    (_fact(判定="大概错了"), "判定「大概错了」不在 与证据矛盾/无出处/表述模糊 之内"),
    (_fact(原文="西尾锦走上天桥"), "原文不在稿件里"),
    (_fact(段="9"), "稿件里没有段 9"),
])
def test_verify_fact_citations(ep: Path, item: dict, problem: str):
    ev = adv.gather_evidence(ep, "02-script.draft.md")
    assert adv.verify_item(item, ev)["核对"] == problem


def test_flow_and_language_items_are_diagnosis_only(ep: Path):
    ev = adv.gather_evidence(ep, "02-script.draft.md")
    out = adv.verify_item({"段": "2", "类": "语言", "原文": "咬牙挤出一句", "问题": "动作堆叠",
                           "判定": "与证据矛盾", "出处": {"类型": "字幕", "引用": "S02E07 99:99"}}, ev)
    assert out["判定"] == "请人看" and out["出处"] == {} and out["核对"] == ""


# ---- 回复解析 ----


def test_parse_reply_accepts_fenced_json_and_rejects_garbage():
    assert adv.parse_reply('```json\n{"items": [{"段": "1"}, 3]}\n```') == [{"段": "1"}]
    assert adv.parse_reply('好的，结果如下：{"items": []}') == []
    for bad in ("没有问题", '{"items": "x"}', "{坏"):
        with pytest.raises(adv.AdversarialError):
            adv.parse_reply(bad)


# ---- 端到端（替身模型）----


def _fake_llm(monkeypatch, content: str) -> list[list[dict]]:
    sent: list[list[dict]] = []

    def fake_chat(messages, tools=None, **kwargs):
        sent.append(messages)
        assert kwargs.get("purpose") == "adversarial" and kwargs.get("timeout") == adv.LLM_TIMEOUT_S
        return {"role": "assistant", "content": content}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    monkeypatch.setattr(llm_mod, "load_llm_config",
                        lambda root=None: llm_mod.LLMConfig(base_url="http://x", model="m-test", api_key="k"))
    return sent


REPLY = json.dumps({"items": [
    _fact(),
    _fact(原文="喃喃自语", 判定="无出处", 出处={"类型": "笔记", "引用": "董香在天桥上对西尾锦说"}),
    {"段": "1", "类": "衔接", "原文": "随后她抹掉眼泪", "问题": "上段没交代她为什么哭"},
    {"段": "2", "类": "语言", "原文": "咬牙挤出一句", "问题": "动作堆叠，像翻译腔"},
]}, ensure_ascii=False)


def test_main_writes_report_with_flags_and_verdict_table(ep: Path, monkeypatch, capsys):
    sent = _fake_llm(monkeypatch, REPLY)
    assert adv.main([str(ep)]) == 0
    assert len(sent) == 1 and sent[0][0]["content"] == adv.SYSTEM_PROMPT
    report = (ep / adv.REPORT).read_text(encoding="utf-8")
    assert "审查对象：`02-script.draft.md`" in report and "模型 m-test" in report
    assert "结果：事实 2 条、衔接 1 条、语言 1 条；**审查者引用核不上 1 条**（标 ⚠，先别信）。" in report
    assert "| F1 | 1 | 刚见面就动手 | 说话人存疑 | 与证据矛盾 | 字幕 S02E07 19:54 |" in report
    assert "无出处<br>⚠ 审查者引用不存在（笔记摘句不在笔记里）" in report
    assert "| C1 | 1 | 随后她抹掉眼泪 | 上段没交代她为什么哭 |" in report
    assert "| L1 | 2 | 咬牙挤出一句 | 动作堆叠，像翻译腔 |" in report
    assert report.endswith("| F1 |  |  |\n| F2 |  |  |\n| C1 | 人定 |  |\n| L1 | 人定 |  |\n")
    out = capsys.readouterr().out
    assert "[OK] 已写 02-adversarial.md（审 02-script.draft.md）：事实 2 条（与证据矛盾 1、无出处 1）、衔接 1 条、语言 1 条" in out
    assert "审查者引用核不上 1 条" in out


def test_rerun_keeps_previous_report(ep: Path, monkeypatch):
    _fake_llm(monkeypatch, REPLY)
    (ep / adv.REPORT).write_text("旧报告，终审已填\n", encoding="utf-8")
    assert adv.main([str(ep)]) == 0
    hist = list((ep / "_agent" / "adversarial-history").glob("*.md"))
    assert [p.read_text(encoding="utf-8") for p in hist] == ["旧报告，终审已填\n"]


def test_prefers_final_script_when_present(ep: Path, monkeypatch, capsys):
    _fake_llm(monkeypatch, '{"items": []}')
    (ep / "02-script.md").write_text(SCRIPT, encoding="utf-8")
    assert adv.main([str(ep)]) == 0
    assert "（审 02-script.md）" in capsys.readouterr().out


def test_bad_reply_saves_raw_and_writes_no_report(ep: Path, monkeypatch, capsys):
    _fake_llm(monkeypatch, "我觉得稿子挺好")
    assert adv.main([str(ep)]) == 1
    assert not (ep / adv.REPORT).exists()
    assert (ep / "_agent" / "adversarial-raw.txt").read_text(encoding="utf-8") == "我觉得稿子挺好"
    assert "FAIL 审查者没有返回 JSON 对象" in capsys.readouterr().err


def test_oversized_input_never_calls_model(ep: Path, monkeypatch, capsys):
    sent = _fake_llm(monkeypatch, '{"items": []}')
    monkeypatch.setattr(adv, "MAX_INPUT_CHARS", 100)
    assert adv.main([str(ep)]) == 1
    assert sent == [] and "超过上限 100" in capsys.readouterr().err


def test_egress_block_is_reported(ep: Path, monkeypatch, capsys):
    _fake_llm(monkeypatch, '{"items": []}')

    def blocked(messages, tools=None, **kwargs):
        raise PermissionError("出网断言：命中受限模式 03-audio/manifest.json")

    monkeypatch.setattr(llm_mod, "chat_complete", blocked)
    assert adv.main([str(ep)]) == 1
    assert "出网断言拦下了这次审查" in capsys.readouterr().err


# ---- agent 接入与状态提示 ----


def test_run_pipeline_adversarial_card_free_and_autofills_episode(ep: Path):
    from pipeline.agent.session import review_tool_call
    from pipeline.agent.tools import validate_pipeline_command

    ok, _msg, argv = validate_pipeline_command("adversarial --script 02-script.draft.md", ep_dir=ep)
    assert ok and argv[-3:] == [str(ep.resolve()), "--script", "02-script.draft.md"]
    verdict = review_tool_call("run_pipeline", {"command": "adversarial"}, ep_dir=ep, scope="creative", root=None)
    assert verdict.action == "allow"  # ADR-0030 决策 2：白名单内免卡


def test_status_hints_until_report_exists(ep: Path):
    from pipeline import status

    hint = "02.8 对抗审查还没跑：`adversarial`（审事实、衔接、语言；只提示不拦）"
    assert hint in status._detect_advisories(ep)
    (ep / adv.REPORT).write_text("x", encoding="utf-8")
    assert hint not in status._detect_advisories(ep)
    (ep / adv.REPORT).unlink()
    (ep / "03-audio").mkdir()
    (ep / "03-audio" / "manifest.json").write_text("{}", encoding="utf-8")
    assert hint not in status._detect_advisories(ep), "已经配音的期不再提示"


# ---- M4：facts.jsonl 已核验条目注入、未核实隔离与事实库引用机械回查 ----


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _sample_facts() -> list[dict]:
    return [
        {
            "id": "F001",
            "claim": "影片于1969年7月在伦敦首映",
            "url": "https://example.org/bbc-1969",
            "excerpts": ["Premiered in London in July 1969."],
            "level": "一手",
            "level_by": "human",
            "topic": "首映记录",
        },
        {
            "id": "F002",
            "claim": "影评人称该片拍摄周期历时十四周",
            "url": "https://example.org/review",
            "excerpts": ["The shoot lasted fourteen weeks on location."],
            "level": "二手",
            "level_by": "human",
            "topic": "制作背景",
        },
        {
            "id": "F003",
            "claim": "待核条目的未确认预算数字一千万美元",
            "url": "https://example.org/pending",
            "excerpts": ["Unpromoted pending excerpt ten million."],
            "level": "待核",
            "level_by": "system",
            "topic": "预算",
        },
        {
            "id": "F004",
            "claim": "未核实条目的网传编造轶事",
            "url": "https://example.org/unverified",
            "excerpts": ["Unverified rumor excerpt."],
            "level": "未核实",
            "level_by": "system",
            "topic": "轶事",
        },
        {
            "id": "F005",
            "claim": "手改伪造的一手条目绝不能入库",
            "url": "https://example.org/tampered",
            "excerpts": ["Tampered non-human promoted excerpt."],
            "level": "一手",
            "level_by": "system",
            "topic": "越权",
        },
    ]


def test_facts_jsonl_only_injects_human_verified_entries(ep: Path):
    _write_jsonl(ep / "facts.jsonl", _sample_facts())
    ev = adv.gather_evidence(ep, "02-script.draft.md")

    assert [(f.source, f.id, f.level) for f in ev.facts] == [
        ("本期", "F001", "一手"),
        ("本期", "F002", "二手"),
    ]
    assert ev.unverified_facts == [
        ("本期", "F003", "待核"),
        ("本期", "F004", "未核实"),
        ("本期", "F005", "非人定级"),
    ]
    assert any("本期事实库有 3 条未核验条目" in g for g in ev.gaps)

    user = adv.build_user_prompt(ev)
    assert "## 已核验事实库（本期，仅含一手/二手，可作事实比对依据）" in user
    assert "**F001**［一手］" in user and "影片于1969年7月在伦敦首映" in user
    assert "**F002**［二手］" in user and "The shoot lasted fourteen weeks on location." in user
    # 未核实 / 待核 / 非人定级条目绝不能进入已核验上下文
    for forbidden in (
        "F003", "待核条目的未确认预算数字", "Unpromoted pending excerpt",
        "F004", "未核实条目的网传编造轶事", "Unverified rumor excerpt",
        "F005", "手改伪造的一手条目", "Tampered non-human promoted excerpt",
    ):
        assert forbidden not in user
    assert "另有 3 条待核/未核实条目未列在此处" in user


def test_facts_jsonl_only_unverified_entries_never_pollute_prompt(ep: Path):
    _write_jsonl(ep / "facts.jsonl", _sample_facts()[2:])
    ev = adv.gather_evidence(ep, "02-script.draft.md")
    assert ev.facts == []
    assert len(ev.unverified_facts) == 3
    user = adv.build_user_prompt(ev)
    assert "## 已核验事实库" not in user
    assert "## 事实库说明" in user
    assert "待核条目的未确认预算数字" not in user
    assert "未核实条目的网传编造轶事" not in user


def test_facts_jsonl_corrupted_file_recorded_as_gap(ep: Path):
    (ep / "facts.jsonl").write_text('{"id": "F001"}\n{坏json\n', encoding="utf-8")
    ev = adv.gather_evidence(ep, "02-script.draft.md")
    assert ev.facts == []
    assert any("本期事实库（facts.jsonl）读取失败" in g for g in ev.gaps)


def test_facts_jsonl_merges_episode_and_project_with_source_disambiguation(tmp_path: Path, monkeypatch):
    from pipeline import paths

    repo = tmp_path / "repo"
    proj = repo / "data" / "episodes" / "阿波罗纪录片"
    vol = proj / "01-登月前夜"
    vol.mkdir(parents=True)
    monkeypatch.setattr(paths, "ROOT", repo)
    monkeypatch.setattr(paths, "DATA", repo / "data")
    (proj / "00-project.md").write_text(
        "企划: 阿波罗纪录片\n\n## 卷表\n\n| 卷序 | 目录 | 年份 | 时长预算 | 片尾 |\n|---|---|---|---|---|\n"
        "| 1 | 01-登月前夜 | 1969 | 12-15分钟 | 完整保留 |\n",
        encoding="utf-8",
    )
    (vol / "01-topic.md").write_text("# 选题\n类型: 纪录片\n", encoding="utf-8")
    (vol / "02-script.draft.md").write_text(SCRIPT, encoding="utf-8")
    _write_jsonl(vol / "facts.jsonl", [
        {"id": "F001", "claim": "本卷核验：发射窗口在上午九点三十二分", "excerpts": ["Launch at 09:32 EDT."],
         "level": "一手", "level_by": "human"},
    ])
    _write_jsonl(proj / "facts.jsonl", [
        {"id": "F001", "claim": "企划核验：土星五号总高一百一十米", "excerpts": ["Saturn V stood 110.6 meters tall."],
         "level": "二手", "level_by": "human"},
        {"id": "F002", "claim": "企划待核：未确认的备用着陆点", "excerpts": ["Unverified backup site."],
         "level": "待核", "level_by": "system"},
    ])

    ev = adv.gather_evidence(vol, "02-script.draft.md")
    assert [(f.source, f.id, f.level) for f in ev.facts] == [
        ("本期", "F001", "一手"),
        ("企划", "F001", "二手"),
    ]
    assert ev.unverified_facts == [("企划", "F002", "待核")]

    user = adv.build_user_prompt(ev)
    assert "### 本期事实库" in user and "**本期/F001**" in user
    assert "### 企划事实库" in user and "**企划/F001**" in user
    assert "Unverified backup site." not in user

    # 跨来源同名 F001 精确区分
    ok_proj = adv.verify_item(_fact(出处={"类型": "事实库", "引用": "企划/F001 Saturn V stood 110.6 meters tall."}), ev)
    assert ok_proj["核对"] == ""
    ok_vol = adv.verify_item(_fact(出处={"类型": "事实库", "引用": "本期/F001 发射窗口在上午九点三十二分"}), ev)
    assert ok_vol["核对"] == ""
    ok_bare = adv.verify_item(_fact(出处={"类型": "事实库", "引用": "F001 土星五号总高一百一十米"}), ev)
    assert ok_bare["核对"] == ""
    wrong_src = adv.verify_item(_fact(出处={"类型": "事实库", "引用": "企划/F001 发射窗口在上午九点三十二分"}), ev)
    assert "企划/F001 中没有摘录" in wrong_src["核对"]
    unv_proj = adv.verify_item(_fact(出处={"类型": "事实库", "引用": "企划/F002 未确认的备用着陆点"}), ev)
    assert "属于未核验条目" in unv_proj["核对"]


@pytest.mark.parametrize("ref, expected", [
    ("F001 影片于1969年7月在伦敦首映", ""),
    ("F001 Premiered in London in July 1969.", ""),
    ("F001 伦敦", ""),                                       # 边界：恰为 FACTS_EXCERPT_MIN=2 字应通过
    ("F001 1969", ""),
    ("F002：The shoot lasted fourteen weeks", ""),
    ("本期/F001 **Premiered in London**", ""),
    ("F001 影片于1970年在巴黎首映", "事实条目 F001 中没有摘录"),
    ("F001", "缺少摘录"),
    ("F001 一", "摘录过短"),
    ("F003 待核条目的未确认预算数字", "事实条目 F003 属于未核验条目（待核）"),
    ("F004 未核实条目的网传编造轶事", "事实条目 F004 属于未核验条目（未核实）"),
    ("F005 手改伪造的一手条目", "事实条目 F005 属于未核验条目（非人定级）"),
    ("F999 编造的编号与摘录", "证据里没有已核验事实条目 F999"),
    ("随便乱写的出处", "不是「F编号 摘录」"),
])
def test_verify_fact_bank_citations(ep: Path, ref: str, expected: str):
    _write_jsonl(ep / "facts.jsonl", _sample_facts())
    ev = adv.gather_evidence(ep, "02-script.draft.md")
    got = adv.verify_item(_fact(出处={"类型": "事实库", "引用": ref}), ev)["核对"]
    if expected == "":
        assert got == ""
    else:
        assert expected in got


def test_facts_jsonl_counted_in_max_input_chars_budget(ep: Path, monkeypatch, capsys):
    _write_jsonl(ep / "facts.jsonl", [
        {
            "id": "F001",
            "claim": "超长已核验条目" + ("甲" * 2000),
            "excerpts": ["乙" * 2000],
            "level": "一手",
            "level_by": "human",
        }
    ])
    sent = _fake_llm(monkeypatch, '{"items": []}')
    # 上限设在不含事实库时可过、含 4000+ 字事实库时必超的区间
    monkeypatch.setattr(adv, "MAX_INPUT_CHARS", 3500)
    assert adv.main([str(ep)]) == 1
    assert sent == [] and "超过上限 3500" in capsys.readouterr().err


def test_end_to_end_report_with_facts_and_hallucinated_fact_citation(ep: Path, monkeypatch):
    _write_jsonl(ep / "facts.jsonl", _sample_facts())
    reply = json.dumps({"items": [
        _fact(出处={"类型": "事实库", "引用": "F001 影片于1969年7月在伦敦首映"}),
        _fact(原文="喃喃自语", 出处={"类型": "事实库", "引用": "F003 待核条目的未确认预算数字"}),
        _fact(原文="刚见面就动手", 出处={"类型": "事实库", "引用": "F001 捏造的错误摘录"}),
    ]}, ensure_ascii=False)
    _fake_llm(monkeypatch, reply)
    assert adv.main([str(ep)]) == 0
    report = (ep / adv.REPORT).read_text(encoding="utf-8")
    assert "作品/资料笔记《东京喰种》、已核验事实库 2 条、" in report
    assert "审查者引用核不上 2 条" in report
    assert "| F1 | 1 | 刚见面就动手 | 说话人存疑 | 与证据矛盾 | 事实库 F001 影片于1969年7月在伦敦首映 |" in report
    assert "⚠ 审查者引用不存在（事实条目 F003 属于未核验条目（待核），不在已核验事实库里）" in report
    assert "⚠ 审查者引用不存在（事实条目 F001 中没有摘录「捏造的错误摘录」）" in report
    assert "本期事实库有 3 条未核验条目" in report


def test_is_verified_fact_enforces_human_level_by_exact_check_and_clean_review():
    # 正例：人工定级一手/二手，且无异常 check/review 或明确 exact + 支持
    assert adv._is_verified_fact({"id": "F001", "level": "一手", "level_by": "human", "claim": "x"})
    assert adv._is_verified_fact({
        "id": "F002", "level": "二手", "level_by": "human",
        "check": {"match": "exact"}, "review": {"verdict": "支持", "reason": "ok"}, "claim": "x",
    })
    # 负例：缺省/null/非 human 的 level_by 一律拒收
    assert adv._fact_reject_reason({"id": "F001", "level": "一手", "claim": "x"}) == "非人定级"
    assert adv._fact_reject_reason({"id": "F002", "level": "二手", "level_by": None, "claim": "x"}) == "非人定级"
    assert adv._fact_reject_reason({"id": "F003", "level": "一手", "level_by": "", "claim": "x"}) == "非人定级"
    assert not adv._is_verified_fact({"id": "F001", "level": "一手", "claim": "x"})
    assert not adv._is_verified_fact({"id": "F002", "level": "二手", "level_by": None, "claim": "x"})
    # 负例：check.match 非 exact 拒收
    assert adv._fact_reject_reason({
        "id": "F004", "level": "一手", "level_by": "human", "check": {"match": "none"}, "claim": "x",
    }) == "摘录未逐字命中（none）"
    assert adv._fact_reject_reason({
        "id": "F005", "level": "一手", "level_by": "human", "check": {"match": "approx"}, "claim": "x",
    }) == "摘录未逐字命中（approx）"
    assert adv._fact_reject_reason({
        "id": "F006", "level": "一手", "level_by": "human", "check": {}, "claim": "x",
    }) == "摘录未逐字命中（空）"
    # 负例：fact_review 判「不支持」「部分」均不作已证实真值
    assert adv._fact_reject_reason({
        "id": "F007", "level": "一手", "level_by": "human",
        "review": {"verdict": "不支持", "reason": "动机改写"}, "claim": "x",
    }) == "独立核对不支持"
    assert adv._fact_reject_reason({
        "id": "F008", "level": "二手", "level_by": "human",
        "review": {"verdict": "部分", "reason": "有一处说过头"}, "claim": "x",
    }) == "独立核对部分"
    # 负例：缺编号给出精确拒因，不误标非人定级
    assert adv._fact_reject_reason({"id": "", "level": "一手", "level_by": "human", "claim": "x"}) == "缺少编号"


def test_gather_facts_reports_non_dict_missing_id_and_review_or_check_rejects(ep: Path):
    rows = [
        {"id": "F001", "claim": "合格已核验条目", "excerpts": ["Verified line."],
         "level": "一手", "level_by": "human", "check": {"match": "exact"}, "review": {"verdict": "支持"}},
        {"id": "F002", "claim": "省略level_by的伪造一手", "excerpts": ["No level_by."], "level": "一手"},
        {"id": "F003", "claim": "null level_by伪造二手", "excerpts": ["Null level_by."], "level": "二手", "level_by": None},
        {"id": "F004", "claim": "近似命中被手升的条目", "excerpts": ["Approx excerpt."],
         "level": "一手", "level_by": "human", "check": {"match": "approx"}},
        {"id": "F005", "claim": "独立核对部分支持的夸大说法", "excerpts": ["Partial review."],
         "level": "一手", "level_by": "human", "check": {"match": "exact"}, "review": {"verdict": "部分", "reason": "说过头"}},
        {"id": "F006", "claim": "独立核对不支持的条目", "excerpts": ["Rejected review."],
         "level": "一手", "level_by": "human", "check": {"match": "exact"}, "review": {"verdict": "不支持", "reason": "矛盾"}},
        {"id": "", "claim": "缺编号但人定级条目", "excerpts": ["No id."], "level": "一手", "level_by": "human"},
        ["not-a-dict-row"],
    ]
    (ep / "facts.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")

    ev = adv.gather_evidence(ep, "02-script.draft.md")
    assert [f.id for f in ev.facts] == ["F001"]
    assert ev.unverified_facts == [
        ("本期", "F002", "非人定级"),
        ("本期", "F003", "非人定级"),
        ("本期", "F004", "摘录未逐字命中（approx）"),
        ("本期", "F005", "独立核对部分"),
        ("本期", "F006", "独立核对不支持"),
        ("本期", "第7行", "缺少编号"),
        ("本期", "第8行", "格式异常"),
    ]
    user = adv.build_user_prompt(ev)
    assert "合格已核验条目" in user
    for leaked in (
        "省略level_by", "null level_by", "近似命中被手升", "独立核对部分支持", "独立核对不支持", "缺编号但人定级",
    ):
        assert leaked not in user
    gap_line = next(g for g in ev.gaps if "本期事实库有 7 条未核验条目" in g)
    for tag in ("非人定级 2 条", "摘录未逐字命中（approx） 1 条", "独立核对部分 1 条", "独立核对不支持 1 条", "缺少编号 1 条", "格式异常 1 条"):
        assert tag in gap_line
    assert "独立核对部分" in adv.verify_item(_fact(出处={"类型": "事实库", "引用": "F005 独立核对部分支持"}), ev)["核对"]
    assert "摘录未逐字命中（approx）" in adv.verify_item(_fact(出处={"类型": "事实库", "引用": "F004 近似命中被手升"}), ev)["核对"]
