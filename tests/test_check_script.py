"""稿件机检：正文统计口径、片尾摘除、锚点词的番剧无关性。

这个模块的价值全在「检查项不误报」。**一个长期误报的检查项等于没有检查**——
人看两次全是红的就再也不看了，真出问题时也不会发现。所以两个坑都跟误报有关：

- 片尾套话「好了，今天就到这里」是固定收尾，不承担内容。不摘出去的话，
  每期都会把段数门槛顶穿一格、字数也虚高。
- 锚点词原先写死成春物的专有名词（文化祭、修学旅行、侍奉部……）。
  换一部番这一半一个都命中不了，「剧情锚点 ≥3」会永远判 0 处。
"""

import json
import os
import subprocess
import sys

import pytest
from pathlib import Path

from pipeline import check_script as cs
from pipeline import paths


def build(vos, queries=None, eps=None, anchors=None):
    """按稿件格式拼一篇。queries 不给就每段配一条；eps/anchors 按段给（None 段不写）。"""
    parts = []
    for i, v in enumerate(vos, 1):
        q = queries[i - 1] if queries else "某句台词"
        ep = f"\n  集: {eps[i - 1]}" if eps and eps[i - 1] else ""
        anc = f"\n  锚点: {anchors[i - 1]}" if anchors and anchors[i - 1] else ""
        parts.append(f"## 段落 {i}\n\n配音：{v}\n\n画面：\n  查询: {q}{ep}{anc}\n")
    return "\n".join(parts)


def script(tmp_path, vos, queries=None, eps=None, anchors=None):
    f = tmp_path / "02-script.md"
    f.write_text(build(vos, queries, eps, anchors), encoding="utf-8")
    return f


def get(checks, prefix):
    """按名字前缀取一条检查结果。名字里带阈值，所以只能前缀匹配。"""
    for c in checks:
        if c.name.startswith(prefix):
            return c
    raise AssertionError(f"没有名为 {prefix}… 的检查项：{[c.name for c in checks]}")


BODY = "第二季第二集里他站起来说了那句话，全场安静了三秒。"


class TestParse:
    def test_三类字段各自归位(self):
        vo, q, alt = cs.parse(
            "## 段落 1\n\n配音：正文。\n\n画面：\n  查询: 甲\n  备选: 乙\n")
        assert vo == ["正文。"] and q == ["甲"] and alt == ["乙"]

    def test_配音必须顶格查询允许缩进(self):
        # 稿件里查询/备选是缩进在「画面：」下面的，配音不是。口径要跟 skill 的模板一致。
        vo, q, _ = cs.parse("配音：正文。\n  查询: 甲\n")
        assert vo == ["正文。"] and q == ["甲"]

    def test_备选留空是允许的(self):
        _, _, alt = cs.parse("配音：正文。\n  查询: 甲\n")
        assert alt == []


class TestOutro:
    def test_片尾不计入段数(self, tmp_path):
        # 不摘的话 8 段正文 + 1 段片尾 = 9 段。
        f = script(tmp_path, [BODY] * 8 + ["好了，今天就到这里，下期见。"])
        checks = cs.run(f)
        assert get(checks, "段落数").detail == "8 段（另有片尾 1 段，不计入）"

    def test_查询按含片尾的总段数比(self, tmp_path):
        # 片尾不计内容，但它照样要出画面，所以查询数按 9 比不是按 8 比
        f = script(tmp_path, [BODY] * 8 + ["好了，今天就到这里，下期见。"])
        c = get(cs.run(f), "每段都有查询")
        assert c.ok and "9" in c.detail

    def test_太长的末段不算片尾(self, tmp_path):
        # 25 字的上限挡的是「末段恰好提到下期，但它是正文」的情况。
        # 没这个上限，一段有实质内容的收尾会被整段从统计里摘掉。
        long_tail = "他最后那句话我到现在都还记得，说完就走了，感谢观看这四个字他一次都没说过。"
        f = script(tmp_path, [BODY] * 8 + [long_tail])
        assert get(cs.run(f), "段落数").detail.startswith("9 段")

    def test_没有片尾时不显示提示(self, tmp_path):
        f = script(tmp_path, [BODY] * 8)
        assert "另有片尾" not in get(cs.run(f), "段落数").detail


class TestDuplicateQuery:
    def test_两段用同一条查询要报出来(self, tmp_path):
        # 排片是全局贪心、同一处画面整期只用一次，所以第二段拿不到那句台词的画面，
        # 会退到明显更差的命中，**而且不报 no_match**。
        # 2026-07-30 实测：合并段落时把上一段的查询整条带过来了，检查全绿。
        qs = ["某句台词"] * 2 + [f"查询{i}" for i in range(6)]
        f = script(tmp_path, [BODY] * 8, queries=qs)
        c = get(cs.run(f), "查询不重复")
        assert not c.ok and "×2" in c.detail

    def test_全不重复就放行(self, tmp_path):
        f = script(tmp_path, [BODY] * 8, queries=[f"查询{i}" for i in range(8)])
        assert get(cs.run(f), "查询不重复").ok


class TestQueryHygiene:
    def test_查询里的构图词要拦下(self, tmp_path):
        # 索引建在字幕上，「中景逆光」这类词字幕里根本没有，必然检索落空
        f = script(tmp_path, [BODY] * 8,
                   queries=["中景，逆光，樱花飘落"] + ["某句台词"] * 7)
        c = get(cs.run(f), "查询无构图词")
        assert not c.ok and "中景" in c.detail

    def test_台词语义的查询放行(self, tmp_path):
        f = script(tmp_path, [BODY] * 8, queries=["角色承认自己一直在逃避"] * 8)
        assert get(cs.run(f), "查询无构图词").ok


class TestAnchors:
    """剧情锚点 = 画面块 `集:` 字段，不是正文里的「第X集」字样。

    2026-08-12 改：正文要不要点明集数、剧情对不对，是 02.5 人审的活；
    机检逼正文写集数 = 让机器决定内容。锚点改认每段画面块的集号字段
    （ADR-0004 解析结果），所以有集号的段落越多锚点越足。
    """

    def _script(self, tmp_path, bodies, eps):
        text = "\n\n".join(
            f"## 段落 {i + 1}\n\n配音：{b}\n\n画面：\n  集: {e}" if e else f"## 段落 {i + 1}\n\n配音：{b}\n\n画面："
            for i, (b, e) in enumerate(zip(bodies, eps)))
        f = tmp_path / "02-script.md"
        f.write_text(text, encoding="utf-8")
        return f

    def test_正文集数不算锚点(self, tmp_path):
        # 正文满是「第一集」「第二十三集」，画面块一个集号都没有 → 不算锚点
        bodies = [f"第{i}集讲了那么件事" for i in range(1, 5)]
        f = self._script(tmp_path, bodies, [None] * 4)
        c = get(cs.run(f), "剧情锚点 ≥3")
        assert not c.ok and "0 段" in c.detail

    def test_画面块集号算锚点(self, tmp_path):
        f = self._script(tmp_path, ["正文不写集数"] * 4, ["S01E01"] * 4)
        c = get(cs.run(f), "剧情锚点 ≥3")
        assert c.ok and "4/4 段" in c.detail

    def test_集号太少锚点不足(self, tmp_path):
        f = self._script(tmp_path, ["正文"] * 4, ["S01E01", None, None, None])
        c = get(cs.run(f), "剧情锚点 ≥3")
        assert not c.ok and "1/4 段" in c.detail

    def test_格式错误的集号不计锚点(self, tmp_path):
        # 格式坏掉会被「集号格式」项拦下，这里确认它同时不算锚点
        f = self._script(tmp_path, ["正文"] * 4, ["第一季第七集", "S01E01", "S01E02", None])
        c = get(cs.run(f), "剧情锚点 ≥3")
        assert not c.ok and "2/4 段" in c.detail


class TestRemovedLiteraryAndLengthGates:
    """已彻底删除的文风、统计、数字与字数/时长/段数上限门禁，不报错也不出 ⚠ 警报。"""

    REMOVED_PREFIXES = (
        "字数", "时长", "无超", "气口段", "句长起伏", "超 45 字长句",
        "≤8字短句", "无论文连接词", "无括号", "无引号", "无阿拉伯数字",
        "无模糊指代", "无跨期套话", "论据不报菜名",
    )

    def test_手写长短不均与文风数字标点全部放行且无警报(self, tmp_path):
        # 同时涵盖：超 90 字长句、均匀句长（低 CV）、超过 5 处 ≤8 字短句、
        # 论文连接词、括号、引号、阿拉伯数字、模糊指代、跨期套话、并列序号、
        # 以及 1 段 / 45 段这两种过去会触发段数与字数/时长 FAIL 的情况。
        prose = (
            "二零零七年（也写作 2007 年的今天），他说了一句“好吧”，"
            "因此大家记住了 2 件事，然而这件事远不止表面那样，"
            "某些人说句公道话，我们看下去就明白了，那段日子确实改变了一切，"
            "后来他站在台上唱完了整首曲子，台下沉默了整整五秒钟，真是太好了。"
        )
        assert len(prose) > 95
        enum_and_short = "第一条，写得很清楚。第二条，也是这样。短句一。短句二。短句三。短句四。短句五。短句六。"
        f_one = tmp_path / "02-script.md"
        f_one.write_text(
            "## 段落 1\n\n配音：" + prose + enum_and_short + "\n\n画面：\n  锚点: S01E01 01:00\n",
            encoding="utf-8",
        )
        checks_one = cs.run(f_one)
        seg_chk = get(checks_one, "段落数")
        assert seg_chk.ok and seg_chk.name == "段落数" and seg_chk.detail == "1 段"
        for c in checks_one:
            assert not any(c.name.startswith(p) for p in self.REMOVED_PREFIXES), f"不应再出现检查项：{c}"
            assert not c.detail.startswith("⚠"), f"不应输出软警报：{c}"

        many_dir = tmp_path / "many"
        many_dir.mkdir()
        f_many = script(
            many_dir,
            [BODY] * 45,
            queries=[f"查询{i}" for i in range(45)],
            anchors=["S01E01 01:00"] * 45,
        )
        checks_many = cs.run(f_many)
        seg_many = get(checks_many, "段落数")
        assert seg_many.ok and seg_many.detail == "45 段"
        for c in checks_many:
            assert not any(c.name.startswith(p) for p in self.REMOVED_PREFIXES), f"不应再出现检查项：{c}"

    def test_raw模式rhythm辅助仍可用(self):
        m = cs.rhythm("第一句很短。第二句比较长一些，中间有一点停顿，慢慢说完。")
        for key in ("字数", "整句均长", "句长CV", "最长句", "超45字句占比%", "气口均长"):
            assert key in m


class TestSubjectiveHint:
    """机检末尾的主观项提示要按题材来，不能焊死杂谈的判据。

    人物志/剧情回顾/共鸣没有张力、公道话这两个字段——提示如果每期都逼人去查
    「张力立不立得住、公道话像不像反方」，等于要求人核验本期不存在的东西。
    """

    def _topic(self, tmp_path, genre_line):
        f = tmp_path / "01-topic.md"
        f.write_text(f"番:   东京喰种\n{genre_line}\n锚点: S01E07\n", encoding="utf-8")
        return tmp_path / "02-script.md"

    def test_读不到题材退回通用提示(self, tmp_path):
        s = self._topic(tmp_path, "类型: 不知道是啥")
        hint = cs.subjective_hint(*cs.episode_genre(s))
        assert "公道话" not in hint and "张力立不立得住" not in hint

    def test_人物志不逼查张力公道话判据(self, tmp_path):
        s = self._topic(tmp_path, "类型: 人物志（经历+点评，编年体）")
        genre, mode = cs.episode_genre(s)
        hint = cs.subjective_hint(genre, mode)
        assert "安论点" in hint
        assert "公道话" not in hint and "立不立得住" not in hint

    def test_杂谈带括号备注也能识别(self, tmp_path):
        s = self._topic(tmp_path, "类型: 杂谈思辨向\n模式: 驳论")
        genre, mode = cs.episode_genre(s)
        assert genre == "杂谈" and mode == "驳论"
        assert "公道话像不像反方" in cs.subjective_hint(genre, mode)

    def test_杂谈吐槽不吃张力公道话判据(self, tmp_path):
        hint = cs.subjective_hint("杂谈", "吐槽")
        assert "不吃张力/公道话判据" in hint

    def test_剧情回顾提醒因果链(self, tmp_path):
        genre, mode = "剧情回顾", ""
        assert "因果链" in cs.subjective_hint(genre, mode)

    def test_无类型文件不报错(self, tmp_path):
        assert cs.episode_genre(tmp_path / "02-script.md") == ("", "")

    def test_拉片视听识别与主观项提示(self, tmp_path):
        s = self._topic(tmp_path, "类型: 拉片视听（场面调度分析）")
        genre, mode = cs.episode_genre(s)
        assert genre == "拉片视听" and mode == ""
        hint = cs.subjective_hint(genre, mode)
        assert "视听" in hint and "锚点" in hint and "原声段" in hint and "角标" in hint
        assert "公道话" not in hint and "01-hero-shots" not in hint


class TestParseEpisodes:
    """`集:` 字段（ADR-0004）：**必须按块切**，引用核对区不误抓。"""

    def test_按块抓集号(self):
        text = ("## 段落 1\n\n配音：a\n\n画面：\n  集: S01E07\n"
                "## 段落 2\n\n配音：b\n\n画面：\n  集: S1E8\n")
        assert cs.parse_episodes(text) == [("1", "S01E07"), ("2", "S1E8")]

    def test_引用核对区不误抓(self):
        # 「S01E01 21:21」是逐字引语的自查记录，不是检索约束；它在引用核对区，
        # 不在任何段落块内。全文正则一抓就把「21:21」整行当集号了。
        text = ("## 引用核对\n\n- S01E01 21:21 董香的原话\n\n"
                "## 段落 1\n\n配音：a\n\n画面：\n  集: S01E07\n")
        assert cs.parse_episodes(text) == [("1", "S01E07")]

    def test_没写集号返回空(self):
        assert cs.parse_episodes("## 段落 1\n\n配音：a\n\n画面：\n  查询: q\n") == []

    def test_SP语义后缀(self):
        # `集: SP41-ninelie` 归一化为 SP41 主键，纯数字写法不变（向下兼容）
        assert cs.parse_episodes("## 段落 1\n\n配音：a\n\n画面：\n  集: SP41-ninelie\n") \
            == [("1", "SP41-ninelie")]
        assert cs._norm_ep("SP41-ninelie") == cs._norm_ep("SP41") == "SP41"
        assert cs._norm_ep("SP41_Aimer_ninelie_MV") == "SP41"

    def test_SP锚点时间码语义后缀(self):
        m = cs.ANCHOR_TC.fullmatch("EGOIST SP41-ninelie 01:20")
        assert m and m.group("sp") == "41"


class TestEpisodeChecks:
    """机检两道新检查：集号格式（永远可跑）+ 集号在素材库（要番名+登记表）。

    无集字段不判失败（人物志有已知落空段落，强制每段写 = 逼人编集号），
    覆盖率只作信息报在 detail 里。读不到番名/登记表时显式 FAIL「跳过」——
    S9「跳过不是通过」。
    """

    def _sources(self, monkeypatch, sources):
        from pipeline import ingest
        monkeypatch.setattr(ingest, "load_sources", lambda anime: sources)

    def _fail_sources(self, monkeypatch):
        from pipeline import ingest
        def boom(anime):
            raise SystemExit("FAIL 没有片源登记表，先跑 `ingest sources`")
        monkeypatch.setattr(ingest, "load_sources", boom)

    def test_规范形过_覆盖率报在detail(self, tmp_path):
        f = script(tmp_path, [BODY] * 2, eps=["S01E07", None])
        c = get(cs.run(f), "集号格式")
        assert c.ok and "1/2 段" in c.detail

    def test_S1E7归一化_放行(self, tmp_path):
        f = script(tmp_path, [BODY], eps=["S1E7"])
        assert get(cs.run(f), "集号格式").ok

    def test_中文写法FAIL_带段落号(self, tmp_path):
        f = script(tmp_path, [BODY], eps=["第一季第七集"])
        c = get(cs.run(f), "集号格式")
        assert not c.ok and "段1" in c.detail and "S01E07" in c.detail

    def test_集号都在素材库_PASS(self, tmp_path, monkeypatch):
        f = script(tmp_path, [BODY], eps=["S01E07"])
        (tmp_path / "01-topic.md").write_text("番: 东京喰种\n", encoding="utf-8")
        self._sources(monkeypatch, {"S01E07": {"path": "/x/e07.mkv"}})
        assert get(cs.run(f), "集号在素材库").ok

    def test_不在素材库_同季有别的集_提示多半写错(self, tmp_path, monkeypatch):
        f = script(tmp_path, [BODY], eps=["S01E08"])
        (tmp_path / "01-topic.md").write_text("番: 东京喰种\n", encoding="utf-8")
        self._sources(monkeypatch, {"S01E07": {"path": "/x/e07.mkv"}})
        c = get(cs.run(f), "集号在素材库")
        assert not c.ok and "多半是集号写错" in c.detail

    def test_不在素材库_整季都没有_提示先入库(self, tmp_path, monkeypatch):
        f = script(tmp_path, [BODY], eps=["S01E08"])
        (tmp_path / "01-topic.md").write_text("番: 东京喰种\n", encoding="utf-8")
        self._sources(monkeypatch, {"S02E01": {"path": "/x/e01.mkv"}})
        c = get(cs.run(f), "集号在素材库")
        assert not c.ok and "整季没入库" in c.detail and "ingest" in c.detail

    def test_读不到番名_跳过不是通过(self, tmp_path):
        # 没有 01-topic.md → 读不到番名 → 显式 FAIL，不许静默跳过
        f = script(tmp_path, [BODY], eps=["S01E07"])
        c = get(cs.run(f), "集号在素材库")
        assert not c.ok and "跳过不可判定" in c.detail

    def test_缺素材库_跳过不是通过(self, tmp_path, monkeypatch):
        f = script(tmp_path, [BODY], eps=["S01E07"])
        (tmp_path / "01-topic.md").write_text("番: 东京喰种\n", encoding="utf-8")
        self._fail_sources(monkeypatch)
        c = get(cs.run(f), "集号在素材库")
        assert not c.ok and "跳过不可判定" in c.detail

    def test_没写集号_素材库检查不跑(self, tmp_path):
        # 零集号 = 零约束，不存在可校验的对象；不建 01-topic.md 也不该报
        f = script(tmp_path, [BODY])
        assert "集号在素材库" not in [c.name for c in cs.run(f)]

    def test_格式不合规的集号_素材库检查不再重复判(self, tmp_path, monkeypatch):
        # 格式错已由「集号格式」FAIL 报过；存在性检查只测格式合规的集号，
        # 否则同一个「第一季第七集」要被两道检查各报一遍。
        f = script(tmp_path, [BODY], eps=["第一季第七集"])
        (tmp_path / "01-topic.md").write_text("番: 东京喰种\n", encoding="utf-8")
        self._sources(monkeypatch, {})
        c = get(cs.run(f), "集号在素材库")
        assert c.ok


class TestEmptyScript:
    """空稿/无「配音：」段落：干净 FAIL，不裸抛 StatisticsError（审计 2-15）。"""

    def test_空稿返回FAIL报告不崩溃(self, tmp_path):
        f = tmp_path / "02-script.md"
        f.write_text("# 只有个大标题，没有任何段落\n", encoding="utf-8")
        checks = cs.run(f)
        assert checks and checks[0].ok is False
        assert "配音" in checks[0].detail

    def test_完全空文件同样干净失败(self, tmp_path):
        f = tmp_path / "02-script.md"
        f.write_text("", encoding="utf-8")
        checks = cs.run(f)
        assert checks[0].ok is False


class TestAnchorChecks:
    """锚点三段递进机检（ADR-0008）：字段在不在 → 格式对不对 → 指向真不真。

    锚点是排片的确定性输入，错锚点比检索错配更糟（画面直接指到错误时间码），
    所以字段缺失、格式错误、「无」无理由，全部 FAIL 不蒙混。
    """

    def _sources(self, monkeypatch, sources):
        from pipeline import ingest
        monkeypatch.setattr(ingest, "load_sources", lambda anime: sources)

    def test_缺锚点字段_FAIL(self, tmp_path):
        f = script(tmp_path, [BODY] * 2, anchors=["S01E01 17:50", None])
        chk = get(cs.run(f), "每段都有锚点字段")
        assert not chk.ok and "段2" in chk.detail

    def test_锚点字段全覆盖_PASS(self, tmp_path):
        f = script(tmp_path, [BODY] * 2, anchors=["S01E01 17:50", "无（氛围过场）"])
        assert get(cs.run(f), "每段都有锚点字段").ok

    def test_无没说理由_FAIL(self, tmp_path):
        f = script(tmp_path, [BODY], anchors=["无"])
        chk = get(cs.run(f), "锚点格式")
        assert not chk.ok and "没说理由" in chk.detail

    def test_格式坏掉_FAIL(self, tmp_path):
        f = script(tmp_path, [BODY], anchors=["第一集 17:50"])
        assert not get(cs.run(f), "锚点格式").ok

    def test_区间终点在起点前_FAIL(self, tmp_path):
        f = script(tmp_path, [BODY], anchors=["S01E01 18:20-17:50"])
        assert not get(cs.run(f), "锚点格式").ok

    def test_集号与锚点写叉_FAIL(self, tmp_path):
        f = script(tmp_path, [BODY], eps=["S01E02"], anchors=["S01E01 17:50"])
        chk = get(cs.run(f), "锚点格式")
        assert not chk.ok and "不是同一集" in chk.detail

    def test_锚点段可省查询(self, tmp_path):
        # 锚点段不检索，不强求查询（ADR-0008）；别的段照旧每段一条
        f = tmp_path / "02-script.md"
        f.write_text(
            "## 段落 1\n\n配音：x。\n\n画面：\n  锚点: S01E01 17:50\n\n"
            "## 段落 2\n\n配音：y。\n\n画面：\n  查询: 某句台词\n  锚点: 无（氛围）\n",
            encoding="utf-8")
        assert get(cs.run(f), "每段都有查询或锚点").ok

    def test_既没查询也没锚点_FAIL(self, tmp_path):
        f = tmp_path / "02-script.md"
        f.write_text("## 段落 1\n\n配音：x。\n\n画面：\n  人物: 阳菜\n", encoding="utf-8")
        assert not get(cs.run(f), "每段都有查询或锚点").ok

    def test_锚点指向已入库集_PASS(self, tmp_path, monkeypatch):
        f = script(tmp_path, [BODY], anchors=["S01E01 17:50"])
        (tmp_path / "01-topic.md").write_text("番: 天气之子\n", encoding="utf-8")
        self._sources(monkeypatch, {"S01E01": {"path": "/x/e01.mkv", "duration": 6733.0}})
        assert get(cs.run(f), "锚点指向素材").ok

    def test_锚点集未入库_FAIL(self, tmp_path, monkeypatch):
        f = script(tmp_path, [BODY], anchors=["S01E09 17:50"])
        (tmp_path / "01-topic.md").write_text("番: 天气之子\n", encoding="utf-8")
        self._sources(monkeypatch, {"S01E01": {"path": "/x/e01.mkv", "duration": 6733.0}})
        assert not get(cs.run(f), "锚点指向素材").ok

    def test_锚点超出片长_FAIL(self, tmp_path, monkeypatch):
        f = script(tmp_path, [BODY], anchors=["S01E01 199:00"])
        (tmp_path / "01-topic.md").write_text("番: 天气之子\n", encoding="utf-8")
        self._sources(monkeypatch, {"S01E01": {"path": "/x/e01.mkv", "duration": 6733.0}})
        chk = get(cs.run(f), "锚点指向素材")
        assert not chk.ok and "超出片长" in chk.detail

    def test_读不到番名_跳过不是通过(self, tmp_path):
        f = script(tmp_path, [BODY], anchors=["S01E01 17:50"])
        chk = get(cs.run(f), "锚点指向素材")
        assert not chk.ok and "跳过不可判定" in chk.detail


class TestStillSpCap:
    """图片微动 SP 在整个企划里至多出现 2 次（2026-10-17 人定），按片段数：同段写两遍记两次。"""

    SRC = {"SP01": {"path": "/x/sp01.mp4", "duration": 12.0, "still": True},
           "SP02": {"path": "/x/sp02.mp4", "duration": 180.0},              # 视频 SP，不受限
           "SP03": {"path": "/x/sp03.mp4", "duration": 6.006}}              # 老池没标 still 的微动图
    NAME = "图片微动 SP"

    def _vol(self, root, name, anchors):
        ep = root / "data" / "episodes" / "企划" / name
        ep.mkdir(parents=True)
        (ep / "01-topic.md").write_text("番: 企划\n", encoding="utf-8")
        return script(ep, [BODY] * len(anchors), anchors=anchors)

    @pytest.fixture
    def root(self, tmp_path, monkeypatch):
        from pipeline import ingest
        monkeypatch.setattr(ingest, "load_sources", lambda a: self.SRC)
        monkeypatch.setattr(paths, "ROOT", tmp_path)
        return tmp_path

    def test_单卷段内两遍加别段一次_FAIL(self, root):
        f = self._vol(root, "01-卷一", ["SP01 0:00, SP01 0:05", "SP01 0:00"])
        chk = get(cs.run(f), self.NAME)
        assert not chk.ok and "SP01 共 3 次" in chk.detail and "段1、段1、段2" in chk.detail

    def test_两次_PASS(self, root):
        f = self._vol(root, "01-卷一", ["SP01 0:00", "SP01 0:00"])
        assert get(cs.run(f), self.NAME).ok

    def test_跨卷合计超限_报出别卷段号(self, root):
        self._vol(root, "01-卷一", ["SP01 0:00", "SP01 0:00"])
        f = self._vol(root, "02-卷二", ["SP01 0:00"])
        chk = get(cs.run(f), self.NAME)
        assert not chk.ok and "02-卷二 段1" in chk.detail and "01-卷一 段1、段2" in chk.detail

    def test_别卷用的其他图不算进本卷(self, root):
        self._vol(root, "01-卷一", ["SP03 0:00"] * 3)
        f = self._vol(root, "02-卷二", ["SP01 0:00"])
        assert get(cs.run(f), self.NAME).ok

    def test_没标still的8秒内SP照样计数(self, root):
        f = self._vol(root, "01-卷一", ["SP03 0:00"] * 3)
        chk = get(cs.run(f), self.NAME)
        assert not chk.ok and "SP03 共 3 次" in chk.detail

    def test_视频SP不受限_不出这一项(self, root):
        f = self._vol(root, "01-卷一", ["SP02 0:00", "SP02 1:00", "SP02 2:00"])
        assert not [c for c in cs.run(f) if c.name.startswith(self.NAME)]

    def test_不属于企划的期只数本期(self, tmp_path, monkeypatch):
        from pipeline import ingest
        monkeypatch.setattr(ingest, "load_sources", lambda a: self.SRC)
        (tmp_path / "01-topic.md").write_text("番: 企划\n", encoding="utf-8")
        f = script(tmp_path, [BODY] * 2, anchors=["SP01 0:00", "SP01 0:00"])
        assert get(cs.run(f), self.NAME).ok

    def test_超出的那次带复用声明_PASS并列出(self, root):
        self._vol(root, "01-卷一", ["SP01 0:00", "SP01 0:00"])
        f = self._vol(root, "02-卷二", ["SP01 0:00\n  复用: SP01（人定：唯一物证）"])
        checks = cs.run(f)
        chk = get(checks, self.NAME)
        assert chk.ok and "人定复用声明" in chk.detail and "02-卷二 段1〔复用〕" in chk.detail
        assert get(checks, "锚点格式").ok  # 复用行不被当成锚点续行

    def test_复用只放行声明的段_未声明的超出仍FAIL(self, root):
        self._vol(root, "01-卷一", ["SP01 0:00", "SP01 0:00"])
        f = self._vol(root, "02-卷二", ["SP01 0:00\n  复用: 企划 SP01", "SP01 0:00"])
        chk = get(cs.run(f), self.NAME)
        assert not chk.ok and "SP01 共 4 次" in chk.detail and "复用: <池> SPxx" in chk.detail

    def test_别卷的复用声明也算(self, root):
        self._vol(root, "01-卷一", ["SP01 0:00", "SP01 0:00\n  复用: SP01"])
        f = self._vol(root, "02-卷二", ["SP01 0:00"])
        assert get(cs.run(f), self.NAME).ok

    def test_复用写了本段没锚的图_FAIL(self, root):
        f = self._vol(root, "01-卷一", ["SP02 0:00\n  复用: SP01"])
        chk = get(cs.run(f), self.NAME)
        assert not chk.ok and "段1 复用 企划 SP01，但本段锚点里没有" in chk.detail

    def test_复用条目格式不对_FAIL(self, root):
        f = self._vol(root, "01-卷一", ["SP01 0:00\n  复用: 那张钢琴图"])
        chk = get(cs.run(f), self.NAME)
        assert not chk.ok and "格式不对" in chk.detail

    def test_池读不到_跳过不是通过(self, root, monkeypatch):
        from pipeline import ingest

        def boom(a):
            raise SystemExit("FAIL sources.json 读不到")
        f = self._vol(root, "01-卷一", ["SP01 0:00"])
        monkeypatch.setattr(ingest, "load_sources", boom)
        chk = get(cs.run(f), self.NAME)
        assert not chk.ok and "跳过不可判定" in chk.detail


class TestVideoSpWindow(TestStillSpCap):
    """D137：视频 SP 以每个锚点起点为中心前后 10 s 内，同一 SP 的锚点在企划里合计至多 2 个（2026-10-24 人定）。

    继承图片微动那组的夹具（SP01 图片微动、SP02 视频 180 s），父类用例照跑一遍，证明两项互不干扰。"""

    VNAME = "视频 SP 同一处"

    def test_0_9_18三处_以9为中心算超(self, root):
        f = self._vol(root, "01-卷一", ["SP02 0:00", "SP02 0:09", "SP02 0:18"])
        chk = get(cs.run(f), self.VNAME)
        assert not chk.ok and "SP02 共 3 处" in chk.detail and "段1 0:00、段2 0:09、段3 0:18" in chk.detail

    def test_0_11_22三处_任一中心前后都只有两处_PASS(self, root):
        f = self._vol(root, "01-卷一", ["SP02 0:00", "SP02 0:11", "SP02 0:22"])
        chk = get(cs.run(f), self.VNAME)
        assert chk.ok and "本期 3 处视频 SP 锚点，同一处都不超过 2 次" in chk.detail

    def test_恰好两处_PASS(self, root):
        f = self._vol(root, "01-卷一", ["SP02 0:00", "SP02 0:05"])
        chk = get(cs.run(f), self.VNAME)
        assert chk.ok and "同一处都不超过 2 次" in chk.detail

    def test_前后10秒含边界(self, root):
        f = self._vol(root, "01-卷一", ["SP02 0:00", "SP02 0:10", "SP02 0:20"])
        assert not get(cs.run(f), self.VNAME).ok
        f = self._vol(root, "02-卷二", ["SP02 1:00", "SP02 1:10.5", "SP02 1:21"])
        assert get(cs.run(f), self.VNAME).ok

    def test_同段写两遍记两次_区间锚点按起点(self, root):
        f = self._vol(root, "01-卷一", ["SP02 0:20-0:40, SP02 0:25", "SP02 0:29"])
        assert not get(cs.run(f), self.VNAME).ok

    def test_跨卷合计_报出别卷段号(self, root):
        self._vol(root, "01-卷一", ["SP02 0:20"])
        f = self._vol(root, "02-卷二", ["SP02 0:20", "SP02 0:27"])
        chk = get(cs.run(f), self.VNAME)
        assert not chk.ok and "01-卷一 段1 0:20" in chk.detail and "02-卷二 段1 0:20、段2 0:27" in chk.detail

    def test_别卷内部超限不由本卷报(self, root):
        self._vol(root, "01-卷一", ["SP02 0:00", "SP02 0:05", "SP02 0:08"])
        f = self._vol(root, "02-卷二", ["SP02 2:00"])
        assert get(cs.run(f), self.VNAME).ok

    def test_图片微动SP不进这一项(self, root):
        f = self._vol(root, "01-卷一", ["SP01 0:00"])
        assert not [c for c in cs.run(f) if c.name.startswith(self.VNAME)]

    def test_带时间码的复用声明放行并列出(self, root):
        f = self._vol(root, "01-卷一", ["SP02 0:00", "SP02 0:09", "SP02 0:18\n  复用: SP02 0:18（人定：唯一现场）"])
        chk = get(cs.run(f), self.VNAME)
        assert chk.ok and "人定复用声明" in chk.detail and "段3 0:18〔复用〕" in chk.detail
        assert get(cs.run(f), "锚点格式").ok  # 复用行不被当成锚点续行

    def test_声明时间码对不上本段锚点_FAIL(self, root):
        f = self._vol(root, "01-卷一", ["SP02 0:00", "SP02 0:09", "SP02 0:18\n  复用: SP02 0:19"])
        chk = get(cs.run(f), self.VNAME)
        assert not chk.ok and "段3 复用 企划 SP02 0:19，但本段锚点里没有从这个时间起的片段" in chk.detail

    def test_视频SP声明不带时间码_FAIL(self, root):
        f = self._vol(root, "01-卷一", ["SP02 0:00", "SP02 0:09", "SP02 0:18\n  复用: SP02"])
        chk = get(cs.run(f), self.VNAME)
        assert not chk.ok and "没写时间码" in chk.detail and "企划 SP02 0:18（理由）" in chk.detail

    def test_一处声明只放行一处_另两处未声明仍超(self, root):
        f = self._vol(root, "01-卷一", ["SP02 0:00\n  复用: SP02 0:00", "SP02 0:05", "SP02 0:08", "SP02 0:09"])
        assert not get(cs.run(f), self.VNAME).ok

    def test_图片微动SP的声明带时间码也认(self, root):
        f = self._vol(root, "01-卷一", ["SP01 0:00", "SP01 0:00", "SP01 0:00\n  复用: SP01 0:00"])
        assert get(cs.run(f), self.NAME).ok


class TestMusicVisualSpCap(TestStillSpCap):
    """D142：试听块的 `画面: <池> SPxx mm:ss` 从起点连放整段音乐，计进图片微动 / 视频 SP 同一处两项上限。

    视频 SP 记为区间 [起点, 起点 + 音乐长度]（放慢铺满截到源片末尾），区间前后 10 s 内的锚点、
    与它相交的别的区间都算同一处；图片微动 SP 记一次。SP02 是 180 s 的视频 SP，SP01 是图片微动。"""

    VNAME = "视频 SP 同一处"

    @staticmethod
    def _block(label, visual, music="`曲` 完整版 00:00-01:00"):
        return (f"## 音乐段 {label} · 试听\n\n音乐: {music}\n状态: 前景试听，旁白停止\n"
                f"过渡: 淡出\n画面: {visual}\n")

    def _vol_music(self, root, name, anchors, blocks):
        f = self._vol(root, name, anchors)
        f.write_text(f.read_text(encoding="utf-8") + "\n" + "\n".join(blocks), encoding="utf-8")
        return f

    def test_试听块盖住两个锚点_算三处(self, root):
        # 试听块 0:30 起连放 60 s（0:30–1:30）：0:50、1:35（终点后 5 s）都在它的「同一处」里
        f = self._vol_music(root, "01-卷一", ["SP02 0:50", "SP02 1:35", "SP02 2:30"],
                            [self._block("M1", "SP02 0:30")])
        chk = get(cs.run(f), self.VNAME)
        assert not chk.ok and "SP02 共 3 处" in chk.detail
        assert "段1 0:50、段2 1:35" in chk.detail and "音乐段 M1 0:30–1:30" in chk.detail
        assert "段3" not in chk.detail

    def test_试听块加一个锚点_两处不超(self, root):
        f = self._vol_music(root, "01-卷一", ["SP02 0:50", "SP02 2:30"], [self._block("M1", "SP02 0:30")])
        chk = get(cs.run(f), self.VNAME)
        assert chk.ok and "本期 2 处视频 SP 锚点、1 个试听块画面" in chk.detail

    def test_没有锚点只有试听块也出这一项(self, root):
        f = self._vol_music(root, "01-卷一", ["SP01 0:00"],
                            [self._block("M1", "SP02 0:30"), self._block("M2", "SP02 1:00"),
                             self._block("M3", "SP02 1:20")])
        chk = get(cs.run(f), self.VNAME)
        assert not chk.ok and "音乐段 M1 0:30–1:30、音乐段 M2 1:00–2:00、音乐段 M3 1:20–2:20" in chk.detail

    def test_放慢铺满截到源片末尾(self, root):
        # SP02 只有 180 s：2:50 起连放 60 s 只用得到 170–180 s
        ep = self._vol_music(root, "01-卷一", ["SP01 0:00"], [self._block("M1", "SP02 2:50")]).parent
        assert cs.still_sp_uses(ep).video_spans == {("企划", "SP02"): [("音乐段 M1", 170.0, 180.0)]}

    def test_音乐没写终点按曲库全长(self, root, monkeypatch):
        from pipeline import music
        monkeypatch.setattr(music, "load_tracks_multi", lambda ep: {"tracks": {}})
        monkeypatch.setattr(music, "_track_for", lambda title, tracks: {"dur": 95.0})
        ep = self._vol_music(root, "01-卷一", ["SP01 0:00"],
                             [self._block("M1", "SP02 0:10", music="`曲` 完整版 00:15-结束")]).parent
        # 曲子 0:15 到 95 s 共 80 s，画面从 SP02 0:10 起
        assert cs.still_sp_uses(ep).video_spans == {("企划", "SP02"): [("音乐段 M1", 10.0, 90.0)]}

    def test_曲库查不到时长_跳过不是通过(self, root, monkeypatch):
        from pipeline import music

        def boom(ep):
            raise SystemExit("FAIL 试听型稿子需要「企划」的曲库")
        monkeypatch.setattr(music, "load_tracks_multi", boom)
        f = self._vol_music(root, "01-卷一", ["SP02 0:00"],
                            [self._block("M1", "SP02 0:10", music="`曲` 完整版 00:15-结束")])
        chk = get(cs.run(f), self.VNAME)
        assert not chk.ok and "跳过不可判定" in chk.detail and "音乐段 M1" in chk.detail

    def test_音画同源块按源片区间计(self, root):
        f = self._vol_music(root, "01-卷一", ["SP02 0:25", "SP02 0:45"], [
            "## 音乐段 M2 · 同源\n\n源片原声: `企划 SP02` 00:20-00:40\n状态: 前景试听，旁白停止\n"
            "音画同源: 是\n过渡: 淡出\n画面: 同源\n"])
        chk = get(cs.run(f), self.VNAME)
        assert not chk.ok and "音乐段 M2 0:20–0:40" in chk.detail

    def test_别卷的试听块也算(self, root):
        # 窗口仍以本卷用法为中心（D137）：本卷 0:40 的前后 10 s 里有本卷 0:45 与卷一 M1
        self._vol_music(root, "01-卷一", ["SP01 0:00"], [self._block("M1", "SP02 0:30")])
        f = self._vol(root, "02-卷二", ["SP02 0:40", "SP02 0:45"])
        chk = get(cs.run(f), self.VNAME)
        assert not chk.ok and "01-卷一 音乐段 M1 0:30–1:30" in chk.detail

    def test_番剧集画面与定格不计(self, root):
        f = self._vol_music(root, "01-卷一", ["SP02 0:50", "SP02 1:00"],
                            [self._block("M1", "S01E01 0:30"),
                             "## 音乐段 M2 · 定格\n\n音乐: `曲` 完整版 00:00-01:00\n状态: 前景试听，旁白停止\n过渡: 淡出\n"])
        assert get(cs.run(f), self.VNAME).ok

    def test_图片微动SP的试听块记一次(self, root):
        f = self._vol_music(root, "01-卷一", ["SP01 0:00", "SP01 0:00"], [self._block("M1", "SP01 0:00")])
        chk = get(cs.run(f), self.NAME)
        assert not chk.ok and "SP01 共 3 次" in chk.detail and "段1、段2、音乐段 M1" in chk.detail

    # D137 补充（2026-11-04 人定）：试听块可写 `复用: <池> SPxx mm:ss（理由）`，mm:ss 对它源片起点；
    # 声明放行它连放区间（含前后 10 s 窗）内的同一 SP 全部用法——「人定保留这段画面」。
    def test_试听块复用放行盖住的所有用法(self, root):
        # M1 画面 SP02 0:30 连放 60 s 盖住段1 0:50；本卷另两处锚点也在同一簇
        blk = self._block("M1", "SP02 0:30") + "复用: 企划 SP02 0:30（人定：这段画面保留）\n"
        f = self._vol_music(root, "01-卷一", ["SP02 0:50", "SP02 1:35"], [blk])
        chk = get(cs.run(f), self.VNAME)
        assert chk.ok and "音乐段 M1 0:30–1:30〔复用〕" in chk.detail and "段1 0:50〔复用〕" in chk.detail

    def test_音画同源块复用放行(self, root):
        blk = ("## 音乐段 M2 · 同源\n\n源片原声: `企划 SP02` 00:20-00:40\n状态: 前景试听，旁白停止\n"
               "音画同源: 是\n过渡: 淡出\n画面: 同源\n"
               "复用: 企划 SP02 0:20（人定：同源试听保留）\n")
        f = self._vol_music(root, "01-卷一", ["SP02 0:25", "SP02 0:45"], [blk])
        assert get(cs.run(f), self.VNAME).ok

    def test_试听块复用对不上源片起点_FAIL(self, root):
        blk = self._block("M1", "SP02 0:30") + "复用: 企划 SP02 0:31（写错了）\n"
        f = self._vol_music(root, "01-卷一", ["SP02 0:50"], [blk])
        chk = get(cs.run(f), self.VNAME)
        assert not chk.ok and "音乐段 M1 复用 企划 SP02 0:31，但本试听块的源片起点不是这个时间" in chk.detail

    def test_试听块复用不写时间码_FAIL(self, root):
        blk = self._block("M1", "SP02 0:30") + "复用: 企划 SP02\n"
        f = self._vol_music(root, "01-卷一", ["SP02 0:50"], [blk])
        chk = get(cs.run(f), self.VNAME)
        assert not chk.ok and "没写时间码" in chk.detail and "企划 SP02 0:30" in chk.detail

    def test_试听块复用本块没占用这段_FAIL(self, root):
        # 声明指向本块没占用的另一支视频 SP（SP04 不在素材表，但声明格式对、块没占用它）
        blk = self._block("M1", "SP02 0:30") + "复用: 企划 SP04（无关声明）\n"
        f = self._vol_music(root, "01-卷一", ["SP02 0:50"], [blk])
        chk = get(cs.run(f), self.VNAME)
        assert not chk.ok and "本试听块没有占用这段视频 SP" in chk.detail

    def test_试听块复用盖住别卷锚点也放行(self, root):
        # 本卷 M1 声明覆盖 0:30-1:30+10s；卷一段1 0:50 与卷二段2 1:35（尾后 5 s）都落在窗内，一并放行
        self._vol(root, "01-卷一", ["SP02 0:50"])
        blk = self._block("M1", "SP02 0:30") + "复用: 企划 SP02 0:30\n"
        f = self._vol_music(root, "02-卷二", ["SP02 0:50", "SP02 1:35"], [blk])
        chk = get(cs.run(f), self.VNAME)
        assert chk.ok and "01-卷一 段1 0:50〔复用〕" in chk.detail and "段2 1:35〔复用〕" in chk.detail

    def test_试听块复用覆盖窗前后10秒(self, root):
        # 0:22 在 M1 区间起点前 8 s、1:38 在终点后 8 s：都在覆盖窗内，没有声明窗仍会 FAIL
        blk = self._block("M1", "SP02 0:30") + "复用: 企划 SP02 0:30\n"
        f = self._vol_music(root, "01-卷一", ["SP02 0:22", "SP02 1:38", "SP02 2:30"], [blk])
        chk = get(cs.run(f), self.VNAME)
        assert chk.ok and "段1 0:22〔复用〕" in chk.detail and "段2 1:38〔复用〕" in chk.detail

    def test_试听块复用不泄到前一段(self, root):
        # M1 写在段2 后：它的 `复用:` 不能被并进段2 的块。M1 声明 0:30 若被算成段2 的，
        # 段2 就会报「本段锚点里没有 0:30 起的片段」（段2 只有 1:00 的 SP02）。
        # 声明正确生效时 M1 盖住段1 0:50，两处一起被放行。
        f = self._vol_music(root, "01-卷一", ["SP02 0:50", "SP02 1:00"],
                            [self._block("M1", "SP02 0:30") + "复用: 企划 SP02 0:30\n"])
        chk = get(cs.run(f), self.VNAME)
        assert chk.ok and "段2 复用" not in chk.detail and "音乐段 M1 0:30–1:30〔复用〕" in chk.detail


def make_patch_pool(ep, pool="ep-patch", key="SP01", duration=12.0, indexed=True):
    """最小期内补丁池：pool.json + 镜头表（+ indexed 时的 scene 索引），形状照 ingest_patch 的产物。"""
    import numpy as np
    from pipeline import vindex
    patch = ep / "04-patch"
    (patch / "shots").mkdir(parents=True)
    (patch / "vindex").mkdir()
    asset = ep / "patch_assets" / "chart-still.mp4"
    asset.parent.mkdir()
    asset.write_bytes(b"x")
    entry = {"path": str(asset), "duration": duration, "size": 1,
             "mtime": asset.stat().st_mtime, "fps": 23.976}
    if not indexed:
        entry["indexed"] = False
    (patch / "pool.json").write_text(json.dumps(
        {"pool": pool, "floor": 0.6, "no_match": 0.6, "assets": {key: entry}}), encoding="utf-8")
    sh = [{"i": 0, "start": 0.0, "end": duration, "rep": duration / 2}]
    (patch / "shots" / f"{pool}_{key}.json").write_text(json.dumps({"shots": sh}), encoding="utf-8")
    if indexed:
        (patch / "vindex" / f"{pool}_{key}.scene.json").write_text(json.dumps({"shots": sh}), encoding="utf-8")
        np.save(patch / "vindex" / f"{pool}_{key}.scene.npy", np.ones((1, vindex.EMBED_DIM), dtype=np.float32))


class TestPatchPoolAnchors:
    """锚点指向期内补丁池（D84 PR-B）：`<池名> SPxx mm:ss`，与 clips 的 extra_pools 同口径。

    原先前缀只认番表与企划名，补丁池锚点在 check_script 必报「不在番表」，
    而 clips 那边是认的——runbook 04「05 人审改稿写补丁锚点」那一步机检永远过不去。
    """

    def _ep(self, tmp_path, monkeypatch, anchor, **pool_kw):
        from pipeline import ingest

        def only_main(anime):
            assert anime == "天气之子", f"补丁池不该去全局 sources.json 查：{anime}"
            return {"S01E01": {"path": "/x/e01.mkv", "duration": 6733.0}}
        monkeypatch.setattr(ingest, "load_sources", only_main)
        (tmp_path / "01-topic.md").write_text("番: 天气之子\n", encoding="utf-8")
        if pool_kw is not None:
            make_patch_pool(tmp_path, **pool_kw)
        return cs.run(script(tmp_path, [BODY] * 2, anchors=[anchor, "S01E01 17:50"]))

    def test_补丁池锚点格式与指向都过(self, tmp_path, monkeypatch):
        checks = self._ep(tmp_path, monkeypatch, "ep-patch SP01 0:00")
        assert get(checks, "锚点格式").ok
        chk = get(checks, "锚点指向素材")
        assert chk.ok, chk.detail

    def test_只登记未打标的补丁资产也能锚(self, tmp_path, monkeypatch):
        # ingest_patch --anchor-only 的产物：只有镜头表、没有 scene 索引（D84 PR-C）
        chk = get(self._ep(tmp_path, monkeypatch, "ep-patch SP01 0:00", indexed=False), "锚点指向素材")
        assert chk.ok, chk.detail

    def test_补丁池里没有这个号_FAIL(self, tmp_path, monkeypatch):
        chk = get(self._ep(tmp_path, monkeypatch, "ep-patch SP02 0:00"), "锚点指向素材")
        assert not chk.ok and "集未入库" in chk.detail

    def test_超出补丁资产片长_FAIL(self, tmp_path, monkeypatch):
        chk = get(self._ep(tmp_path, monkeypatch, "ep-patch SP01 0:13"), "锚点指向素材")
        assert not chk.ok and "超出片长" in chk.detail

    def test_补丁池不许写季集(self, tmp_path, monkeypatch):
        chk = get(self._ep(tmp_path, monkeypatch, "ep-patch S01E01 0:00"), "锚点格式")
        assert not chk.ok and "只有 SPxx" in chk.detail

    def test_没建补丁池时报错指路(self, tmp_path, monkeypatch):
        from pipeline import ingest
        monkeypatch.setattr(ingest, "load_sources", lambda a: {})
        (tmp_path / "01-topic.md").write_text("番: 天气之子\n", encoding="utf-8")
        chk = get(cs.run(script(tmp_path, [BODY], anchors=["ep-patch SP01 0:00"])), "锚点格式")
        assert not chk.ok and "--anchor-only" in chk.detail

    def test_补丁池名写错时给出真名(self, tmp_path, monkeypatch):
        chk = get(self._ep(tmp_path, monkeypatch, "old-patch SP01 0:00"), "锚点格式")
        assert not chk.ok and "本期补丁池是 ep-patch" in chk.detail

    def test_集号字段指向补丁池(self, tmp_path, monkeypatch):
        from pipeline import ingest
        monkeypatch.setattr(ingest, "load_sources", lambda a: {})
        (tmp_path / "01-topic.md").write_text("番: 天气之子\n", encoding="utf-8")
        make_patch_pool(tmp_path)
        f = script(tmp_path, [BODY], eps=["SP01"], anchors=["ep-patch SP01 0:00"])
        assert get(cs.run(f), "集号在素材库").ok


# ---------------------------------------------------------------------------
# 情绪/语速受控词表（架构设计 3.3，2026-09-11 加）
#
# 这两个字段是**可选**的：不写 = 平静叙述/中，行为与 v1 一致（旧稿零迁移）。
# 一旦写了，值必须落在 config/voice.json 的受控词表内——自由文本情绪 = 每期发挥
# 不稳定，且无法进 manifest 审计（情感参数要与合成结果一起进 manifest，
# eval 才能按情绪分组统计，回答「情感声明是否真的改变了声学输出」）。
# ---------------------------------------------------------------------------


def script_with_emotion(tmp_path, vos, emotions=None, speeds=None):
    parts = []
    for i, v in enumerate(vos, 1):
        lines = [f"## 段落 {i}", "", f"配音：{v}"]
        if emotions and emotions[i - 1]:
            lines.append(f"情绪: {emotions[i - 1]}")
        if speeds and speeds[i - 1]:
            lines.append(f"语速: {speeds[i - 1]}")
        lines += ["", "画面：", "  查询: 某句台词", ""]
        parts.append("\n".join(lines))
    f = tmp_path / "02-script.md"
    f.write_text("\n".join(parts), encoding="utf-8")
    return f


class TestEmotionSpeedFields:
    def test_解析可选字段_未写为None(self):
        text = (
            "## 段落 1\n\n配音：甲\n情绪: 低沉克制\n语速: 慢\n\n"
            "## 段落 2\n\n配音：乙\n"
        )
        assert cs.parse_emotion_fields(text) == [
            ("1", "低沉克制", "慢"),
            ("2", None, None),
        ]

    def test_全角冒号也认(self):
        """稿件里中英冒号混用是常态，解析必须两个都收（与配音/查询字段同口径）。"""
        text = "## 段落 1\n\n配音：甲\n情绪：激越陈词\n语速：快\n"
        assert cs.parse_emotion_fields(text) == [("1", "激越陈词", "快")]

    def test_表外值被抓(self):
        fields = [("1", "肃杀", "慢"), ("2", "平静叙述", "极快"), ("3", None, None)]
        bad = cs.validate_emotion_speed(fields, {"平静叙述"}, {"慢", "中", "快"})
        assert ("1", "情绪", "肃杀") in bad
        assert ("2", "语速", "极快") in bad
        assert len(bad) == 2, "未写的段落不该产生违规"

    def test_未声明任何字段不算违规(self):
        """**v1 零迁移**的可证伪判据：不写这两个字段的稿件必须全部通过。"""
        assert cs.validate_emotion_speed(
            [("1", None, None), ("2", None, None)], {"平静叙述"}, {"慢", "中", "快"}
        ) == []

    def test_端到端_合法词通过(self, tmp_path):
        f = script_with_emotion(
            tmp_path, [BODY] * 8, emotions=["低沉克制"] + [None] * 7, speeds=["慢"] + [None] * 7
        )
        chk = get(cs.run(f), "情绪/语速在受控词表内")
        assert chk.ok, chk.detail
        assert "1/8 段声明" in chk.detail

    def test_端到端_表外情绪当场报错(self, tmp_path):
        f = script_with_emotion(tmp_path, [BODY] * 8, emotions=["悲愤交加"] + [None] * 7)
        chk = get(cs.run(f), "情绪/语速在受控词表内")
        assert not chk.ok
        assert "悲愤交加" in chk.detail

    def test_端到端_v1稿件零迁移(self, tmp_path):
        """不带这两个字段的 v1 稿件跑完整检查，该项必须通过。"""
        f = script(tmp_path, [BODY] * 8)
        chk = get(cs.run(f), "情绪/语速在受控词表内")
        assert chk.ok and "0/8 段声明" in chk.detail

    def test_仅有voice_example时情绪语速校验正常通过(self, tmp_path, monkeypatch):
        """fresh clone / CI 无 config/voice.json 时，自动回退 config/voice.example.json 的受控词表。"""
        import shutil

        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        shutil.copy2(paths.CONFIG / "voice.example.json", cfg_dir / "voice.example.json")
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)

        ep_dir = tmp_path / "ep"
        ep_dir.mkdir()
        f = script_with_emotion(
            ep_dir, [BODY] * 8, emotions=["激越陈词"] + [None] * 7, speeds=["快"] + [None] * 7
        )
        chk = get(cs.run(f), "情绪/语速在受控词表内")
        assert chk.ok, chk.detail
        assert "1/8 段声明" in chk.detail

    def test_配置目录全空时情绪词表回退模板不裸崩(self, tmp_path, monkeypatch):
        """即使测试把 paths.CONFIG 指到空目录（无 voice.json 也无 example），也不得裸抛 FileNotFoundError。"""
        empty_cfg = tmp_path / "empty_cfg"
        empty_cfg.mkdir()
        monkeypatch.setattr(paths, "CONFIG", empty_cfg)

        ep_dir = tmp_path / "ep_empty"
        ep_dir.mkdir()
        f = script_with_emotion(
            ep_dir, [BODY] * 8, emotions=["激越陈词"] + [None] * 7, speeds=["快"] + [None] * 7
        )
        chk = get(cs.run(f), "情绪/语速在受控词表内")
        assert chk.ok, chk.detail
        assert "1/8 段声明" in chk.detail


class TestDocumentaryGenre:
    """纪录片题材专检（2026-09-11 视听在场与四步螺旋法）：
    1. 必须存在 01-hero-shots.md 物证表
    2. 全篇必须有 ≥3 处 SP 物理物证锚点
    """

    def test_非纪录片题材不触发物证表与SP锚点检查(self, tmp_path):
        topic = tmp_path / "01-topic.md"
        topic.write_text("类型: 人物志\n番: 《测试番》\n", encoding="utf-8")
        f = script(tmp_path, [BODY] * 8, anchors=["S01E01 01:23"] * 8)
        checks = cs.run(f)
        names = [c.name for c in checks]
        assert not any("纪录片物证表" in n for n in names)
        assert not any("纪录片实证物证锚点" in n for n in names)

    def test_纪录片缺物证表_FAIL(self, tmp_path):
        topic = tmp_path / "01-topic.md"
        topic.write_text("类型: 纪录片（音乐企划史）\n番: 《EGOIST》\n", encoding="utf-8")
        f = script(tmp_path, [BODY] * 8, anchors=["SP01 01:23", "SP02 02:34", "SP03 03:45"] + [None] * 5)
        checks = cs.run(f)
        chk = get(checks, "纪录片物证表")
        assert not chk.ok
        assert "缺失" in chk.detail

    def test_纪录片物证表在位且SP锚点达标_PASS(self, tmp_path, monkeypatch):
        topic = tmp_path / "01-topic.md"
        topic.write_text("类型: 纪录片\n番: 《EGOIST》\n", encoding="utf-8")
        hero = tmp_path / "01-hero-shots.md"
        hero.write_text("# 物证卡片表\n| H1 | SP01 | 画面 |\n", encoding="utf-8")
        from pipeline import ingest
        monkeypatch.setattr(ingest, "load_sources", lambda pool: {
            "SP01": {"duration": 300.0},
            "SP02": {"duration": 300.0},
            "SP03": {"duration": 300.0},
        })

        f = script(tmp_path, [BODY] * 8, anchors=["SP01 01:23", "SP02 02:34", "SP03 03:45"] + [None] * 5)
        checks = cs.run(f)
        chk_hero = get(checks, "纪录片物证表")
        assert chk_hero.ok and "存在" in chk_hero.detail
        chk_anc = get(checks, "纪录片实证物证锚点")
        assert chk_anc.ok and "3 处" in chk_anc.detail

    def test_纪录片SP锚点不足_FAIL(self, tmp_path):
        topic = tmp_path / "01-topic.md"
        topic.write_text("类型: 纪录片\n番: 《EGOIST》\n", encoding="utf-8")
        hero = tmp_path / "01-hero-shots.md"
        hero.write_text("# 物证卡片表\n", encoding="utf-8")
        # 只有 2 处 SP 锚点（需 ≥3）
        f = script(tmp_path, [BODY] * 8, anchors=["SP01 01:23", "SP02 02:34"] + [None] * 6)
        checks = cs.run(f)
        chk_anc = get(checks, "纪录片实证物证锚点")
        assert not chk_anc.ok
        assert "仅 2 处" in chk_anc.detail

    def test_纪录片主观项提示包含四步闭环与反哺(self, tmp_path):
        hint = cs.subjective_hint("纪录片", "")
        assert "01-hero-shots" in hint
        assert "acquire" in hint


# ---------- Spec 11 §2.5：INFO 级人物提示（D18 收口落点 ①） ----------

# 真实期（外置盘；不在则用下面同一套嵌套规则的等价夹具期）
REAL_HINT_EPISODE = paths.ROOT / "data" / "episodes" / "2026-07-30-春物-雪乃适合大老师"

# §2.5 冻结的期望值：21 段全未写 `人物:`，按「最长优先、位置升序、去重」输出恰 9 行
REAL_HINT_LINES = [
    "INFO 段1 提到已登记角色但未写 `人物:`：雪乃、团子",
    "INFO 段2 提到已登记角色但未写 `人物:`：大老师",
    "INFO 段4 提到已登记角色但未写 `人物:`：雪之下雪乃",
    "INFO 段9 提到已登记角色但未写 `人物:`：由比滨、雪乃",
    "INFO 段13 提到已登记角色但未写 `人物:`：大老师",
    "INFO 段14 提到已登记角色但未写 `人物:`：大老师",
    "INFO 段17 提到已登记角色但未写 `人物:`：大老师",
    "INFO 段18 提到已登记角色但未写 `人物:`：大老师",
    "INFO 段20 提到已登记角色但未写 `人物:`：雪之下雪乃、大老师",
]

# 等价夹具期：同一批嵌套案例（大老师/老师、雪之下雪乃/雪乃/雪之下）+ 跳过与场景段
FIXTURE_BLOCKS = """## 段落 1

配音：雪乃和团子都没想到。

画面：
  查询: 甲

## 段落 2

配音：大老师在里面亲口给过一条标准。

画面：
  查询: 乙

## 段落 3

配音：雪之下雪乃是最适合大老师的。

画面：
  查询: 丙

## 段落 4

配音：大老师，大老师说得对。

画面：
  查询: 丁

## 段落 5

配音：一色说得对。

画面：
  人物: 一色彩羽
  查询: 戊

## 段落 6

配音：结衣说得对。

画面：
  锚点: S01E01 01:00
  查询: 己

## 段落 7

配音：由比滨说得对。

画面：
  场景: 黄昏时分空无一人的天台
  查询: 庚

## 段落 8

配音：雪乃、团子、大老师、结衣、一色、小町都在。

画面：
  查询: 辛
"""

FIXTURE_HINT_LINES = [
    "INFO 段1 提到已登记角色但未写 `人物:`：雪乃、团子",
    "INFO 段2 提到已登记角色但未写 `人物:`：大老师",
    "INFO 段3 提到已登记角色但未写 `人物:`：雪之下雪乃、大老师",
    "INFO 段4 提到已登记角色但未写 `人物:`：大老师",
    "INFO 段7 提到已登记角色但未写 `人物:`：由比滨",
    "INFO 段8 提到已登记角色但未写 `人物:`：雪乃、团子、大老师、结衣、一色、小町",
]


FIXTURE_CHARS = {
    "春物": {
        "hikigaya_hachiman": ["八幡", "比企谷八幡", "大老师", "老师"],
        "yukinoshita_yukino": ["雪乃", "雪之下雪乃", "雪之下"],
        "yuigahama_yui": ["结衣", "由比滨结衣", "由比滨", "团子"],
        "isshiki_iroha": ["一色", "一色彩羽", "彩羽"],
        "hikigaya_komachi": ["小町", "比企谷小町"],
        "yukinoshita_haruno": ["陽乃", "雪之下阳乃", "阳乃"],
    }
}


@pytest.fixture
def chars_cfg(tmp_path, monkeypatch):
    import shutil

    cfg = tmp_path / "_chars_cfg"
    cfg.mkdir(exist_ok=True)
    (cfg / "characters.json").write_text(json.dumps(FIXTURE_CHARS, ensure_ascii=False), encoding="utf-8")
    shutil.copy2(paths.CONFIG / "voice.example.json", cfg / "voice.example.json")
    monkeypatch.setattr(cs.paths, "CONFIG", cfg)
    return cfg


def hint_episode(tmp_path, blocks: str, topic: str | None = "番: 春物\n"):
    """造一个夹具期目录：01-topic.md（番表）+ 02-script.md。topic=None 表示无番表。"""
    if topic is not None:
        (tmp_path / "01-topic.md").write_text(topic, encoding="utf-8")
    f = tmp_path / "02-script.md"
    f.write_text(blocks, encoding="utf-8")
    return f


class TestCharacterHints:
    def test_等价夹具期期望值(self, tmp_path, chars_cfg):
        """TC-1（外置盘不在时的等价夹具）：嵌套别名、去重、跳过规则一次覆盖。"""
        f = hint_episode(tmp_path, FIXTURE_BLOCKS)
        assert cs.character_hints(f) == FIXTURE_HINT_LINES

    @pytest.mark.skipif(
        not REAL_HINT_EPISODE.exists() or not (paths.CONFIG / "characters.json").exists(),
        reason="外置盘未挂载或本机 characters.json 不在，真实期对拍跳过",
    )
    def test_真实期期望值(self, tmp_path):
        """TC-1：真实期 `2026-07-30-春物-雪乃适合大老师` 恰 9 行（§2.5 冻结值）。

        期望值先跑：改动前用只读脚本在同一期上跑出，v0.2 按冻结顺序规则重跑。
        21 段全部未写 `人物:`，对照实验里朴素子串匹配会多报「老师/雪乃/雪之下」。
        """
        lines = cs.character_hints(REAL_HINT_EPISODE / "02-script.md")
        assert lines == REAL_HINT_LINES

    def test_别名嵌套不双报(self, tmp_path, chars_cfg):
        """TC-3：文本含「大老师」时命中「大老师」不含「老师」。"""
        f = hint_episode(tmp_path, "## 段落 1\n\n配音：大老师说得对。\n")
        assert cs.character_hints(f) == [
            "INFO 段1 提到已登记角色但未写 `人物:`：大老师"
        ]

    def test_写了人物或锚点的段不报_场景段照报(self, tmp_path, chars_cfg):
        """TC-4 前半：`人物:`/`锚点:` 段跳过（人已显式选择），`场景:` 段照列。"""
        lines = cs.character_hints(hint_episode(tmp_path, FIXTURE_BLOCKS))
        assert not any("段5" in l for l in lines), "写了 `人物:` 的段不该报"
        assert not any("段6" in l for l in lines), "写了 `锚点:` 的段不该报（锚点与人物互斥）"
        assert any("段7" in l and "由比滨" in l for l in lines), "写了 `场景:` 的段照样列"

    def test_拿不到别名表就安静返回空(self, tmp_path, monkeypatch, chars_cfg):
        """TC-4 后半：无番表 / characters.json 缺席 / 番不在表 → []，不抛不报。"""
        blocks = "## 段落 1\n\n配音：大老师说得对。\n"
        assert cs.character_hints(hint_episode(tmp_path, blocks, topic=None)) == []
        assert cs.character_hints(hint_episode(tmp_path, blocks, topic="模式: 立论\n")) == []
        assert cs.character_hints(hint_episode(tmp_path, blocks, topic="番: 不存在的番\n")) == []
        empty = tmp_path / "cfg"
        empty.mkdir()
        monkeypatch.setattr(paths, "CONFIG", empty)
        assert cs.character_hints(hint_episode(tmp_path, blocks)) == []

    def test_INFO_不改变退出码且排在判定块之后(self, tmp_path, monkeypatch, capsys, chars_cfg):
        """TC-2：INFO 行不进 failed、不影响退出码，且打印在 PASS/FAIL 块之后、总结行之前。"""
        f = hint_episode(tmp_path, "## 段落 1\n\n配音：大老师说得对。\n")
        argv = ["check_script", str(f)]
        monkeypatch.setattr(sys, "argv", argv)
        monkeypatch.setattr(cs, "run", lambda p: [cs.Check("段落数 8–20", True, "8 段")])
        assert cs.main() == 0
        out = capsys.readouterr().out.splitlines()
        pass_i = next(i for i, l in enumerate(out) if l.startswith("PASS"))
        info_i = next(i for i, l in enumerate(out) if l.startswith("INFO 段1"))
        sum_i = next(i for i, l in enumerate(out) if "机检全过" in l)
        assert pass_i < info_i < sum_i
        assert cs.main() == 0 and "0 项" not in capsys.readouterr().out  # INFO 不当 FAIL 计数

        monkeypatch.setattr(
            cs, "run",
            lambda p: [cs.Check("段落数 8–20", False, "0 段"), cs.Check("字数 870–1300", True, "900 字")],
        )
        assert cs.main() == 1
        assert "1 项未过" in capsys.readouterr().out


def test_人物提示跨进程确定性(tmp_path, chars_cfg):
    """TC-1b：同一实现跨进程（不同 PYTHONHASHSEED）输出逐字节一致。

    set 收集之类的非确定实现在此变红：段 8 一行里 6 个别名，set 迭代序的翻转
    概率极高（单次运行可能侥绿）。"""
    f = hint_episode(tmp_path, FIXTURE_BLOCKS)
    code = (
        "import pathlib; from pipeline import check_script as cs, paths;"
        f"paths.CONFIG = pathlib.Path({str(chars_cfg)!r});"
        f"print(chr(10).join(cs.character_hints(pathlib.Path({str(f)!r}))))"
    )
    outs = set()
    for seed in ("0", "1", "42", "12345", "random"):
        r = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, cwd=paths.ROOT,
            env={**os.environ, "PYTHONHASHSEED": seed},
        )
        assert r.returncode == 0, r.stderr
        outs.add(r.stdout)
    assert outs == {"\n".join(FIXTURE_HINT_LINES) + "\n"}, outs


class TestCharacterAliasMergeFirstWins:
    """N47 评审补：拆 `_character_alias_tables` 时合并语义不许变——键冲突先到先得
    （旧版 `setdefault`，与 vindex.alias_map 同口径）。"""

    def _chars(self, tmp_path, monkeypatch, db: dict):
        conf = tmp_path / "cfg"
        conf.mkdir()
        (conf / "characters.json").write_text(json.dumps(db, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(cs.paths, "CONFIG", conf)
        ep = tmp_path / "ep"
        ep.mkdir()
        (ep / "01-topic.md").write_text("番: 甲番, 乙番\n", encoding="utf-8")
        return ep

    def test_跨番同别名_先到先得(self, tmp_path, monkeypatch):
        ep = self._chars(tmp_path, monkeypatch, {
            "甲番": {"a_first": ["小明"]},
            "乙番": {"b_second": ["小明"]},
        })
        assert cs._character_aliases(ep)["小明"] == "a_first"

    def test_单番内同别名_先到先得(self, tmp_path, monkeypatch):
        ep = self._chars(tmp_path, monkeypatch, {
            "甲番": {"x1": ["阿"], "x2": ["阿"]},
            "乙番": {},
        })
        assert cs._character_aliases(ep)["阿"] == "x1"


class TestFacelessCharacterHints:
    """N47：写了 `人物:` 但该角色在该番 clusters 里零个已贴名簇 → INFO（只报不拦）。"""

    def _vindex(self, tmp_path, clusters: "dict | None") -> "Path":
        """造一个假 vindex 目录：clusters=None 表示文件缺席。"""
        vdir = tmp_path / "vindex"
        vdir.mkdir()
        if clusters is not None:
            (vdir / "春物.clusters.json").write_text(
                json.dumps({"clusters": clusters}, ensure_ascii=False), encoding="utf-8"
            )
        return vdir

    def test_零贴名簇出_INFO(self, tmp_path, chars_cfg):
        """「阳乃」→ yukinoshita_haruno，簇里没人贴这个键 → INFO 一行。"""
        vdir = self._vindex(tmp_path, {"3": {"name": "yukinoshita_yukino", "n": 9},
                                       "7": {"name": None, "n": 4}})
        f = hint_episode(tmp_path, "## 段落 2\n\n配音：阳乃出场了。\n\n画面：\n  人物: 阳乃\n")
        assert cs.faceless_character_hints(f, vindex_dir=vdir) == [
            "INFO 段2 `人物:` 的「阳乃」在《春物》索引里无代表脸，"
            "在场过滤对本段无效（贴名：python -m pipeline.faces sheet 春物）"
        ]

    def test_有贴名簇不报(self, tmp_path, chars_cfg):
        """「雪乃」→ yukinoshita_yukino 已有簇贴名 → 不报。"""
        vdir = self._vindex(tmp_path, {"3": {"name": "yukinoshita_yukino", "n": 9}})
        f = hint_episode(tmp_path, "## 段落 1\n\n配音：雪乃说得对。\n\n画面：\n  人物: 雪乃\n")
        assert cs.faceless_character_hints(f, vindex_dir=vdir) == []

    def test_clusters_缺席安静跳过(self, tmp_path, chars_cfg):
        """判据 4：clusters 文件缺席/坏 json → 不定罪、安静返回空。"""
        f = hint_episode(tmp_path, "## 段落 1\n\n配音：阳乃出场。\n\n画面：\n  人物: 阳乃\n")
        assert cs.faceless_character_hints(f, vindex_dir=self._vindex(tmp_path, None)) == []
        bad = tmp_path / "v2"
        bad.mkdir()
        (bad / "春物.clusters.json").write_text("{bad json", encoding="utf-8")
        assert cs.faceless_character_hints(f, vindex_dir=bad) == []

    def test_main_接线_INFO_进输出且不改退出码(self, tmp_path, monkeypatch, capsys, chars_cfg):
        """N47 评审补：函数对了但 main() 没调用 = 无效代码。假 DATA 根 + 假 clusters，
        走 main()，INFO 行必须出现在输出里、退出码仍 0。"""
        data = tmp_path / "data"
        vdir = data / "library" / "vindex"
        vdir.mkdir(parents=True)
        (vdir / "春物.clusters.json").write_text(
            json.dumps({"clusters": {"3": {"name": "yukinoshita_yukino", "n": 9}}}),
            encoding="utf-8")
        monkeypatch.setattr(cs.paths, "DATA", data)
        f = hint_episode(tmp_path, "## 段落 2\n\n配音：阳乃出场了。\n\n画面：\n  人物: 阳乃\n")
        monkeypatch.setattr(sys, "argv", ["check_script", str(f)])
        monkeypatch.setattr(cs, "run", lambda p: [cs.Check("段落数 8–20", True, "8 段")])
        assert cs.main() == 0
        out = capsys.readouterr().out
        assert "INFO 段2 `人物:` 的「阳乃」在《春物》索引里无代表脸" in out

    def test_未写人物的段不报(self, tmp_path, chars_cfg):
        """没写 `人物:` 的段与本提示无关（那是 D18 的地盘）。"""
        vdir = self._vindex(tmp_path, {"3": {"name": "yukinoshita_yukino", "n": 9}})
        f = hint_episode(tmp_path, "## 段落 1\n\n配音：阳乃出场。\n")
        assert cs.faceless_character_hints(f, vindex_dir=vdir) == []


class TestAvsyncSubsCheck:
    """D86「试看字幕」：写稿时就看到番剧集试看窗口里有几句原片台词会上屏。"""

    def _run(self, tmp_path, monkeypatch, block_extra="", tag="S01E07", cues=None):
        from pipeline import subcues
        monkeypatch.setattr(subcues, "load_cues", lambda anime, key: (cues or {}).get((anime, key)))
        (tmp_path / "01-topic.md").write_text("番: 伪恋\n", encoding="utf-8")
        f = tmp_path / "02-script.md"
        f.write_text(
            build([BODY] * 8)
            + f"\n## 音乐段 M3 · 试看\n\n源片原声: `{tag}` 17:11.00-17:41.50\n"
              f"状态: 前景试听，旁白停止\n音画同源: 是\n过渡: 淡出\n画面: 同源\n{block_extra}",
            encoding="utf-8")
        return [c for c in cs.run(f) if c.name == "试看字幕"]

    def test_窗口里有几句(self, tmp_path, monkeypatch):
        (c,) = self._run(tmp_path, monkeypatch, cues={("伪恋", "S01E07"): [(1035.0, 1037.0, "一"), (1040.0, 1042.0, "二")]})
        assert c.ok and c.detail == "M3：2 句"

    def test_一句都没有要人确认(self, tmp_path, monkeypatch):
        (c,) = self._run(tmp_path, monkeypatch, cues={("伪恋", "S01E07"): [(10.0, 12.0, "远处")]})
        assert not c.ok and "一句台词都没有" in c.detail

    def test_缺索引给出两条出路(self, tmp_path, monkeypatch):
        (c,) = self._run(tmp_path, monkeypatch, cues={})
        assert not c.ok and "没有字幕索引" in c.detail and "原声字幕: 关" in c.detail

    def test_关掉的照列不拦(self, tmp_path, monkeypatch):
        (c,) = self._run(tmp_path, monkeypatch, block_extra="原声字幕: 关\n", cues={})
        assert c.ok and "已关" in c.detail

    def test_SP素材不出这一项(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch, tag="伪恋 SP04") == []


def test_bgm出处_真实解析_铺底块与01列表并存给警告不拦(tmp_path):
    """D89：判据在 music.bgm_source_issue（纯函数另测），这里只验 check_script 真的把它接上了。
    变异：去掉 run() 里的 _check_bgm_source 调用 → 本条红。"""
    from pipeline import check_script as cs
    (tmp_path / "01-topic.md").write_text("番: 伪恋\nBGM:\n  - Heart Pattern\n---\n", encoding="utf-8")
    body = "".join(f"## 段落 {i}\n\n配音：第{i}段的口播，写得足够长一些好让句长统计有分母。\n\n画面：\n  查询: 查询{i}\n\n" for i in range(1, 4))
    (tmp_path / "02-script.md").write_text(
        "## 音乐段 M0 · 片头铺底\n\n音乐: `Heart Pattern` 完整版 00:00\n状态: 背景铺底\n\n" + body, encoding="utf-8")
    item = next(c for c in cs.run(tmp_path / "02-script.md") if c.name == "BGM 出处")
    assert item.ok and item.detail.startswith("⚠") and "M0" in item.detail


def test_pending_marks_located_by_segment() -> None:
    """D104：【待核】【待你定】按段定位；段外的也报；### 小标题不出段。"""
    from pipeline.check_script import pending_marks

    text = (
        "# 标题【待你定：标题二选一】\n\n## 段落 3\n配音：甲。【待核：找不到出处，没有就删】\n"
        "### 备注\n查询：乙【待核】\n\n## 段落 4\n配音：干净。\n\n## 引用核对区\n- 【待你定：x】\n"
    )
    got = pending_marks(text)
    assert [lbl for lbl, _ in got] == ["段外", "3", "3", "段外"]
    assert got[1][1].startswith("【待核：找不到出处")
    assert pending_marks("## 段落 1\n配音：待核这个词本身不是标记。\n") == []


def test_纪录片SP100锚点计入物证_D127(tmp_path, monkeypatch):
    (tmp_path / "01-topic.md").write_text("类型: 纪录片\n番: 《supercell》\n", encoding="utf-8")
    (tmp_path / "01-hero-shots.md").write_text("# 物证卡片表\n| H1 | SP100 | 画面 |\n", encoding="utf-8")
    from pipeline import ingest
    monkeypatch.setattr(ingest, "load_sources", lambda pool: {k: {"duration": 300.0} for k in ("SP99", "SP100", "SP101")})
    f = script(tmp_path, [BODY] * 8, anchors=["SP99 01:23", "SP100 02:34", "SP101 03:45"] + [None] * 5)
    chk = get(cs.run(f), "纪录片实证物证锚点")
    assert chk.ok and "3 处" in chk.detail


class TestMusicGaps:
    """D133「无音乐空档」：试听型稿件每段口播都要有音乐垫着（2026-10-23 人定）。"""

    SCRIPT = ("## 音乐段 M1\n\n音乐: `甲` 完整版 00:00-00:10\n状态: 前景试听，旁白停止\n过渡: {after}\n\n"
              "## 段落 1\n\n配音：" + BODY + "\n\n"
              "## 音乐段 M2\n\n音乐: `甲` 完整版 01:00-01:10\n状态: 前景试听，旁白停止\n过渡: 淡出\n\n"
              "## 段落 2\n\n配音：" + BODY + "\n\n"
              "## 音乐段 M3\n\n音乐: `甲` 完整版 02:00-02:10\n状态: 前景试听，旁白停止\n过渡: 淡出\n")
    NAME = "无音乐空档"

    @pytest.fixture
    def ep(self, tmp_path, monkeypatch):
        from pipeline import music
        (tmp_path / "x.flac").write_bytes(b"")
        monkeypatch.setattr(music.paths, "ROOT", tmp_path)
        monkeypatch.setattr(music, "load_tracks_multi",
                            lambda e: {"tracks": {"甲": {"path": "x.flac", "dur": 300.0, "lufs": -10.0}}})
        return tmp_path

    def _write(self, ep, after="降为 BGM", durs=None, name="02-script.md"):
        f = ep / name
        f.write_text(self.SCRIPT.format(after=after), encoding="utf-8")
        if durs is not None:
            (ep / "03-audio").mkdir(exist_ok=True)
            (ep / "03-audio" / "manifest.json").write_text(json.dumps(
                {"segments": [{"index": i, "duration": d} for i, d in enumerate(durs, 1)]}), encoding="utf-8")
        return f

    def test_配音后按真实段长_超过1秒FAIL并报段号(self, ep):
        chk = get(cs.run(self._write(ep, durs=[5.0, 1.5])), self.NAME)
        assert not chk.ok and "1 处空档、共 1.5 s：段2（1.5 s）" in chk.detail

    def test_配音后1秒以内是交接容差_PASS(self, ep):
        chk = get(cs.run(self._write(ep, durs=[5.0, 1.0])), self.NAME)
        assert chk.ok and "按配音时长复算" in chk.detail

    def test_配音前按结构判_淡出后无人接管的段照样FAIL(self, ep):
        chk = get(cs.run(self._write(ep)), self.NAME)
        assert not chk.ok and "按稿件结构" in chk.detail and "段2" in chk.detail and "段1" not in chk.detail

    def test_配音前结构上没空档_通过但写明要配音后复核(self, ep):
        f = self._write(ep)
        f.write_text(f.read_text(encoding="utf-8").replace(
            "01:00-01:10\n状态: 前景试听，旁白停止\n过渡: 淡出", "01:00-01:10\n状态: 前景试听，旁白停止\n过渡: 降为 BGM"),
            encoding="utf-8")
        chk = get(cs.run(f), self.NAME)
        assert chk.ok and chk.detail.startswith("⚠") and "配音后再跑一次" in chk.detail

    def test_查草稿不拿定稿的manifest算(self, ep):
        self._write(ep, durs=[5.0, 0.5])                          # 定稿配过音，段 2 只有 0.5 s
        chk = get(cs.run(self._write(ep, name="02-script.draft.md")), self.NAME)
        assert not chk.ok and "按稿件结构" in chk.detail

    def test_查草稿算的是草稿本身(self, ep):
        self._write(ep, after="淡出")                            # 定稿段 1 也没人接管
        draft = self._write(ep, name="02-script.draft.md")       # 草稿段 1 降为 BGM，只剩段 2
        chk = get(cs.run(draft), self.NAME)
        assert not chk.ok and "：段2" in chk.detail and "段1" not in chk.detail

    def test_时间轴建不起来_FAIL(self, ep):
        chk = get(cs.run(self._write(ep, durs=[5.0])), self.NAME)  # manifest 少了段 2
        assert not chk.ok and "音乐时间轴建不起来" in chk.detail and "重配音" in chk.detail

    def test_普通期不出这一项(self, tmp_path):
        f = script(tmp_path, [BODY])
        assert not [c for c in cs.run(f) if c.name.startswith(self.NAME)]


class TestSubtitleSingleLineCheck:
    """D171「字幕每卡一行」写稿前置检查：无断点超格长子句（含 02-subtitles.json 试跑与缺表降级）。"""

    NAME = "字幕每卡一行"

    def test_纯中文无断点超格长子句_FAIL(self, tmp_path):
        long_cn = "他站在那座没有任何人愿意提起的旧校舍走廊尽头沉默了整整三十分钟直到天色暗透。"
        f = script(tmp_path, [long_cn] + [BODY] * 7)
        chk = get(cs.run(f), self.NAME)
        assert not chk.ok
        assert "1-1" in chk.detail and long_cn in chk.detail

    def test_无替换表时含拉丁超格长句_给警告不阻断(self, tmp_path):
        lat = "她唱过 Anata ni Deawanakereba ~Kasetsutouka~ 与 Yuki no Furu Machi，后面是短话。"
        f = script(tmp_path, [lat] + [BODY] * 7)
        chk = get(cs.run(f), self.NAME)
        assert chk.ok and chk.detail.startswith("⚠")
        assert "1-1" in chk.detail and "02-subtitles.json" in chk.detail

    def test_配了替换表后缩回单行_PASS(self, tmp_path):
        lat = "她唱过 Anata ni Deawanakereba ~Kasetsutouka~ 与 Yuki no Furu Machi，后面是短话。"
        (tmp_path / "02-subtitles.json").write_text(
            json.dumps({
                "Anata ni Deawanakereba ~Kasetsutouka~": "あなたに出会わなければ",
                "Yuki no Furu Machi": "雪の降る街",
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        f = script(tmp_path, [lat] + [BODY] * 7)
        chk = get(cs.run(f), self.NAME)
        assert chk.ok and not chk.detail.startswith("⚠") and "02-subtitles.json" in chk.detail

    def test_带书名号超格长句自动二次断卡_PASS(self, tmp_path):
        vos = [
            "二零一二年七月。Aimer 第四张双主打单曲 CD《Anata ni Deawanakereba ~Kasetsutouka~ / Hoshikuzu Venus》正式发售。",
            "同年五月。Aimer 在 Tower Records 涩谷店地下一层办起第一场《Tower of Lovers》——",
            "紧接着。是四月十一日与十八日分别在东京品川基督教会和大阪举办的教会专场《Premier Live in church》。",
        ] + [BODY] * 5
        (tmp_path / "02-subtitles.json").write_text(
            json.dumps({
                "第四": "第4",
                "第一": "第1",
                "四月十一日与十八日": "4月11日与18日",
                "Anata ni Deawanakereba ~Kasetsutouka~ / Hoshikuzu Venus": "あなたに出会わなければ 〜夏雪冬花〜 / 星屑ビーナス",
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        f = script(tmp_path, vos)
        chk = get(cs.run(f), self.NAME)
        assert chk.ok and not chk.detail.startswith("⚠") and "02-subtitles.json" in chk.detail

    def test_配了替换表后无书名号仍超格_FAIL(self, tmp_path):
        vos = [
            "二零一二年。东京台场的 Joypolis 馆里架起了初音未来演唱会同款的 Dilad 透射屏。",
            "同年五月。之前提到过的乐评频道 Music Synopsis 对这首歌的赞美几乎没有留余地。",
            "紧接着。在 supercell 做了第三年主唱之后单飞的 Koeda 迎来了个人第一张迷你专辑。",
        ] + [BODY] * 5
        (tmp_path / "02-subtitles.json").write_text(
            json.dumps({
                "第三": "第3",
                "第一": "第1",
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        f = script(tmp_path, vos)
        chk = get(cs.run(f), self.NAME)
        assert not chk.ok
        for cid in ("1-2", "2-2", "3-2"):
            assert cid in chk.detail
        assert "Dilad" in chk.detail and "Music Synopsis" in chk.detail and "第3年主唱" in chk.detail

    def test_替换表缺失键或损坏时退回原文不崩溃(self, tmp_path):
        # 1. 损坏 JSON：不崩溃，按原文检出纯中文超格卡
        (tmp_path / "02-subtitles.json").write_text("{broken json", encoding="utf-8")
        long_cn = "他站在那座没有任何人愿意提起的旧校舍走廊尽头沉默了整整三十分钟直到天色暗透。"
        chk_bad = get(cs.run(script(tmp_path, [long_cn] + [BODY] * 7)), self.NAME)
        assert not chk_bad.ok and "退回原文" in chk_bad.detail and "1-1" in chk_bad.detail

        # 2. 替换键不命中（如草稿阶段）：不崩溃，退回原文对短句放行
        (tmp_path / "02-subtitles.json").write_text(json.dumps({"不存在的键": "x"}), encoding="utf-8")
        chk_miss = get(cs.run(script(tmp_path, [BODY] * 8)), self.NAME)
        assert chk_miss.ok and "退回原文" in chk_miss.detail

    def test_合规短句脚本_PASS(self, tmp_path):
        chk = get(cs.run(script(tmp_path, [BODY] * 8)), self.NAME)
        assert chk.ok and not chk.detail.startswith("⚠")


class TestVoiceField:
    """分段多音色字段机检：未声明时不添噪音；声明了就必须存在于 voice.json 的 voices 表内。"""

    def test_解析全角半角与未声明(self):
        text = (
            "## 段落 1\n\n配音：甲。\n音色: caocao\n\n"
            "## 段落 2\n\n配音：乙。\n音色：liubei\n\n"
            "## 段落 3\n\n配音：丙。\n"
        )
        assert cs.parse_voice_fields(text) == [("1", "caocao"), ("2", "liubei"), ("3", None)]

    def test_未声明音色的常规稿不触发该项检查(self, tmp_path):
        checks = cs.run(script(tmp_path, [BODY] * 8))
        assert not any(c.name == "音色在 voices 表内" for c in checks)

    def test_端到端_已登记音色PASS_未登记FAIL(self, tmp_path, monkeypatch):
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "voice.json").write_text(json.dumps({
            "emotions": {"平静叙述": {}},
            "speed": {"中": 1.0},
            "voices": {
                "_note": "双人",
                "caocao": {"ref_audio": "data/voice/reference/caocao.wav"},
                "liubei": {"ref_audio": "data/voice/reference/liubei.wav"},
            },
        }), encoding="utf-8")
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)

        ok_md = tmp_path / "ok.md"
        ok_md.write_text(
            "## 段落 1\n\n配音：吾观凡矢理高校。\n音色: caocao\n\n画面：\n  查询: 校门\n\n"
            "## 段落 2\n\n配音：吾乃凡夫。\n音色：liubei\n\n画面：\n  查询: 教室\n",
            encoding="utf-8",
        )
        chk_ok = get(cs.run(ok_md), "音色在 voices 表内")
        assert chk_ok.ok and "2/2 段声明" in chk_ok.detail

        bad_md = tmp_path / "bad.md"
        bad_md.write_text(
            "## 段落 1\n\n配音：吾观凡矢理高校。\n音色: sunquan\n\n画面：\n  查询: 校门\n",
            encoding="utf-8",
        )
        chk_bad = get(cs.run(bad_md), "音色在 voices 表内")
        assert not chk_bad.ok and "sunquan" in chk_bad.detail

    def test_端到端_多音色漏标FAIL_显式default放行(self, tmp_path, monkeypatch):
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "voice.json").write_text(json.dumps({
            "emotions": {"平静叙述": {}},
            "speed": {"中": 1.0},
            "voices": {"caocao": {"ref_audio": "data/voice/reference/caocao.wav"}},
        }), encoding="utf-8")
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)

        partial_md = tmp_path / "partial.md"
        partial_md.write_text(
            "## 段落 1\n\n音色: caocao\n配音：吾观凡矢理高校。\n\n画面：\n  查询: 校门\n\n"
            "## 段落 2\n\n配音：这一段手滑漏标音色。\n\n画面：\n  查询: 教室\n",
            encoding="utf-8",
        )
        chk_miss = get(cs.run(partial_md), "多音色全段显式标注")
        assert not chk_miss.ok and "2" in chk_miss.detail and "default" in chk_miss.detail

        mixed_md = tmp_path / "mixed.md"
        mixed_md.write_text(
            "## 段落 1\n\n音色: caocao\n配音：吾观凡矢理高校。\n\n画面：\n  查询: 校门\n\n"
            "## 段落 2\n\n音色: default\n配音：这一段有意使用默认旁白音色。\n\n画面：\n  查询: 教室\n",
            encoding="utf-8",
        )
        checks_mixed = cs.run(mixed_md)
        assert get(checks_mixed, "音色在 voices 表内").ok
        assert get(checks_mixed, "多音色全段显式标注").ok


class TestPauseCheck:
    """段尾显式 `停顿:` 字段机检。"""

    def test_parse_and_validate_pauses(self):
        md = (
            "## 段落 1\n\n停顿: 1.5\n配音：甲。\n\n"
            "## 段落 2\n\n停顿：0.35秒\n配音：乙。\n\n"
            "## 段落 3\n\n配音：丙。\n\n"
            "## 段落 4\n\n停顿: 5.0\n配音：丁。\n\n"
            "## 段落 5\n\n停顿: 很久\n配音：戊。\n"
        )
        fields = cs.parse_pause_fields(md)
        assert fields == [("1", "1.5"), ("2", "0.35秒"), ("3", None), ("4", "5.0"), ("5", "很久")]
        bad = cs.validate_pauses(fields)
        assert [lbl for lbl, _, _ in bad] == ["4", "5"]

    def test_端到端_无停顿静默跳过_合法PASS_非法FAIL(self, tmp_path):
        plain = tmp_path / "plain.md"
        plain.write_text("## 段落 1\n\n配音：普通单音色段落。\n\n画面：\n  查询: 校门\n", encoding="utf-8")
        assert all(c.name != "停顿字段合法" for c in cs.run(plain))

        ok = tmp_path / "ok.md"
        ok.write_text(
            "## 段落 1\n\n停顿: 1.5\n配音：悬念留白。\n\n画面：\n  查询: 校门\n\n"
            "## 段落 2\n\n停顿：0.35s\n配音：紧接抢话。\n\n画面：\n  查询: 教室\n",
            encoding="utf-8",
        )
        chk_ok = get(cs.run(ok), "停顿字段合法")
        assert chk_ok.ok and "2/2 段声明" in chk_ok.detail

        bad = tmp_path / "bad.md"
        bad.write_text(
            "## 段落 1\n\n停顿: 9.0\n配音：停太久。\n\n画面：\n  查询: 校门\n",
            encoding="utf-8",
        )
        chk_bad = get(cs.run(bad), "停顿字段合法")
        assert not chk_bad.ok and "段1" in chk_bad.detail and "9.0" in chk_bad.detail

    def test_P0_5与P1_3与P2_3_空值不跨行_重复字段与voice_cloud合并_条目校验与纯stdlib隔离(
        self, tmp_path, monkeypatch
    ):
        import subprocess
        import sys

        # 1. 空值不跨行吞噬，显式判非法
        empty_md = "## 段落 1\n\n音色:\n停顿:\n配音：测试。\n\n画面：\n  查询: 校门\n"
        assert cs.parse_voice_fields(empty_md) == [("1", "")]
        assert cs.parse_pause_fields(empty_md) == [("1", "")]
        assert cs.validate_voices(cs.parse_voice_fields(empty_md), {"a"}) == [("1", "")]
        assert [lbl for lbl, _, _ in cs.validate_pauses(cs.parse_pause_fields(empty_md))] == ["1"]

        # 2. voice.cloud.json 合并（含仅云端音色 + 字段级覆盖 cpm）与条目完整性/保留键/重复字段校验
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "voice.json").write_text(json.dumps({
            "emotions": {"平静叙述": {}},
            "speed": {"中": 1.0},
            "voices": {
                "caocao": {"ref_audio": "data/voice/reference/caocao.wav", "cpm": 155},
                "broken": {"ref_audio": "data/voice/reference/b.wav", "icl_anchor_audio": "   ", "icl_anchor_text": "孤立"},
            },
        }, ensure_ascii=False), encoding="utf-8")
        (cfg_dir / "voice.cloud.json").write_text(json.dumps({
            "_extends": "voice.json",
            "voices": {
                "caocao": {"cpm": 175},
                "cloud_only": {"ref_audio": "data/voice/reference/c.wav"},
            },
        }, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(cs.paths, "CONFIG", cfg_dir)

        cloud_ok = tmp_path / "cloud_ok.md"
        cloud_ok.write_text(
            "## 段落 1\n\n音色: caocao\n配音：甲。\n\n画面：\n  查询: 校门\n\n"
            "## 段落 2\n\n音色: cloud_only\n配音：乙。\n\n画面：\n  查询: 教室\n",
            encoding="utf-8",
        )
        assert get(cs.run(cloud_ok), "音色在 voices 表内").ok

        broken_md = tmp_path / "broken.md"
        broken_md.write_text(
            "## 段落 1\n\n音色: broken\n停顿: 1.0\n停顿: 2.0\n配音：甲。\n\n画面：\n  查询: 校门\n",
            encoding="utf-8",
        )
        checks_broken = cs.run(broken_md)
        chk_v = get(checks_broken, "音色在 voices 表内")
        chk_p = get(checks_broken, "停顿字段合法")
        assert not chk_v.ok and "成对配置" in chk_v.detail
        assert not chk_p.ok and "重复声明" in chk_p.detail

        dup_v = tmp_path / "dup_v.md"
        dup_v.write_text(
            "## 段落 1\n\n音色: caocao\n音色: cloud_only\n配音：甲。\n\n画面：\n  查询: 校门\n",
            encoding="utf-8",
        )
        chk_dv = get(cs.run(dup_v), "音色在 voices 表内")
        assert not chk_dv.ok and "重复声明" in chk_dv.detail

        # voices 表含保留键 default → 拒绝
        (cfg_dir / "voice.json").write_text(json.dumps({
            "emotions": {"平静叙述": {}},
            "speed": {"中": 1.0},
            "voices": {"default": {"ref_audio": "x.wav"}, "caocao": {"ref_audio": "c.wav"}},
        }), encoding="utf-8")
        chk_def = get(cs.run(cloud_ok), "音色在 voices 表内")
        assert not chk_def.ok and "保留键" in chk_def.detail

        # 3. 纯 stdlib 隔离：导入 pipeline.check_script 不得拉入 tts / pypinyin / g2p / asr
        proc = subprocess.run(
            [
                sys.executable, "-c",
                "import sys, pipeline.check_script; "
                "bad = [m for m in ('pipeline.tts','pypinyin','pipeline.g2p','pipeline.asr') if m in sys.modules]; "
                "assert not bad, f'check_script 破坏了纯 stdlib 边界: {bad}'",
            ],
            capture_output=True, text=True, check=False,
        )
        assert proc.returncode == 0, proc.stderr

    def test_R2_CRLF全检兼容_末尾二级标题不越界_损坏voice配置不静默吞错(self, tmp_path, monkeypatch):
        # R2-P0-1: CRLF 稿件不打残既有 parse_anchors / parse_episodes / parse_emotion_fields / run
        crlf_md = (
            "## 段落 1\r\n\r\n"
            "情绪: 平静叙述\r\n"
            "音色: caocao\r\n"
            "停顿: 1.2\r\n"
            "配音：甲。\r\n"
            "画面：\r\n"
            "  集: S01E01\r\n"
            "  锚点: S01E01 01:00\r\n\r\n"
            "## 角色对照表\r\n"
            "音色: ghost\r\n"
            "停顿: 9.9\r\n"
        )
        assert cs.parse_anchors(crlf_md) == [("1", "S01E01 01:00")]
        assert cs.parse_episodes(crlf_md) == [("1", "S01E01")]
        assert cs.parse_emotion_fields(crlf_md) == [("1", "平静叙述", None)]
        # R2-P1-4: 末尾 `## 角色对照表` 不得被段 1 越界吞入
        assert cs.parse_voice_fields(crlf_md) == [("1", "caocao")]
        assert cs.parse_pause_fields(crlf_md) == [("1", "1.2")]
        assert cs.find_duplicate_fields(crlf_md, "音色") == []
        assert cs.find_duplicate_fields(crlf_md, "停顿") == []

        # R2-P1-2: 损坏的 voice.json / voice.cloud.json 显式抛 JSONDecodeError，不静默回退为空表
        bad_cfg = tmp_path / "bad_cfg"
        bad_cfg.mkdir()
        (bad_cfg / "voice.json").write_text("{broken json", encoding="utf-8")
        monkeypatch.setattr(cs.paths, "CONFIG", bad_cfg)
        md_file = tmp_path / "s.md"
        md_file.write_text("## 段落 1\n\n配音：甲。\n\n画面：\n  查询: 校门\n", encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            cs.run(md_file)

        (bad_cfg / "voice.json").write_text(json.dumps({"emotions": {"平静叙述": {}}, "speed": {"中": 1.0}}), encoding="utf-8")
        (bad_cfg / "voice.cloud.json").write_text("{broken cloud", encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            cs.run(md_file)


class TestM2SoundbiteAndDocHudChecks:
    """M2：`check_script` 校验 `## 原声段`（语法/区间/源片/字幕）、与 BGM 解耦、及纪实叠字 HUD。"""

    def test_仅有原声段且配了01_BGM_不报D89和D133_且全检通过(self, tmp_path: Path, monkeypatch):
        from pipeline import ingest, subcues

        (tmp_path / "01-topic.md").write_text(
            "番: 奥本海默\n类型: 杂谈\nBGM:\n  - 主题曲\n", encoding="utf-8",
        )
        sc = tmp_path / "02-script.md"
        sc.write_text(
            "## 段落 1\n\n配音：开场介绍这段采访的背景。\n\n画面：\n  锚点: S01E01 01:00\n"
            "  角标: 资料画面：NBC 1965\n\n"
            "## 原声段 C1 · 采访原声\n\n"
            "来源: `奥本海默 SP01` 00:10.00-00:20.00\n"
            "原声字幕: 开\n"
            "画面: 奥本海默 SP02 00:05.00\n"
            "头衔: 罗伯特·奥本海默 | 理论物理学家\n\n"
            "## 段落 2\n\n配音：第二段锚点句。\n\n画面：\n  锚点: S01E01 02:00\n\n"
            "## 段落 3\n\n配音：第三段锚点句。\n\n画面：\n  锚点: S01E01 03:00\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(ingest, "load_sources", lambda pool: {
            "S01E01": {"duration": 500.0},
            "SP01": {"duration": 120.0},
            "SP02": {"duration": 60.0},
        })
        monkeypatch.setattr(
            subcues, "load_cues",
            lambda anime, key: [(11.0, 14.0, "我成了死神。")] if (anime, key) == ("奥本海默", "SP01") else None,
        )
        checks = cs.run(sc)
        by_name = {c.name: c for c in checks}
        assert by_name["原声段语法"].ok is True
        assert by_name["原声段源片存在"].ok is True
        assert by_name["原声段字幕"].ok is True and "1 句" in by_name["原声段字幕"].detail
        assert by_name["纪实叠字 HUD"].ok is True
        # 关键解耦：没有 `## 音乐段`，不出现 BGM 出处（D89）也不出现 无音乐空档（D133）
        assert "BGM 出处" not in by_name
        assert not any("无音乐空档" in k for k in by_name)

    def test_原声段源片越界_与显式开字幕SP缺索引均FAIL(self, tmp_path: Path, monkeypatch):
        from pipeline import ingest, subcues

        (tmp_path / "01-topic.md").write_text("番: 奥本海默\n", encoding="utf-8")
        sc = tmp_path / "02-script.md"
        sc.write_text(
            "## 段落 1\n\n配音：介绍。\n\n画面：\n  锚点: S01E01 01:00\n\n"
            "## 原声段 C1\n\n来源: `奥本海默 SP01` 00:50.00-01:20.00\n原声字幕: 开\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(ingest, "load_sources", lambda pool: {
            "S01E01": {"duration": 500.0},
            "SP01": {"duration": 60.0},  # 80s > 60s 越界
        })
        monkeypatch.setattr(subcues, "load_cues", lambda anime, key: None)
        checks = cs.run(sc)
        by_name = {c.name: c for c in checks}
        assert by_name["原声段源片存在"].ok is False and "超出片长" in by_name["原声段源片存在"].detail
        assert by_name["原声段字幕"].ok is False and "没有字幕索引" in by_name["原声段字幕"].detail

    def test_纪实叠字格式错与安全区冲突在check_script阶段即拦截(self, tmp_path: Path):
        (tmp_path / "01-topic.md").write_text("番: 奥本海默\n字幕下边距: 880\n", encoding="utf-8")
        sc = tmp_path / "02-script.md"
        sc.write_text(
            "## 段落 1\n\n配音：介绍。\n头衔: 甲 | 物理学家\n\n画面：\n  查询: 画面\n",
            encoding="utf-8",
        )
        checks = cs.run(sc)
        by_name = {c.name: c for c in checks}
        assert by_name["纪实叠字 HUD"].ok is False

    def test_B5_M4_m1_无空格原声段不漏检_SP池名拼错不吞错_多空格画面正常解析(self, tmp_path: Path, monkeypatch):
        from pipeline import ingest, subcues

        # B5：无空格 `## 原声段C1` 不能因 \b 被跳过
        sc_nospace = tmp_path / "no_space.md"
        sc_nospace.write_text(
            "## 段落 1\n配音：甲。\n画面：\n  查询: 场景\n\n"
            "## 原声段C1\n来源: `BAD` 00:20-00:10\n",
            encoding="utf-8",
        )
        names = [c.name for c in cs.run(sc_nospace)]
        assert "原声段语法" in names

        # M4：音乐段同源 SP 池名拼错不得被 _check_avsync_subs 静默吞掉
        (tmp_path / "01-topic.md").write_text("番: EGOIST\n", encoding="utf-8")
        sc_typo = tmp_path / "typo.md"
        sc_typo.write_text(
            "## 音乐段 M1\n源片原声: `拼错池 SP04` 00:10-00:20\n"
            "音画同源: 是\n过渡: 淡出\n画面: 同源\n",
            encoding="utf-8",
        )
        out: list[tuple[str, bool, str]] = []
        cs._check_avsync_subs(sc_typo, lambda n, ok, d: out.append((n, ok, d)))
        assert any(not ok and "拼错池" in d for _, ok, d in out), out

        # m1：`画外音画面:` 时间码前含多空格/Tab 时正常解析，不破坏 _resolve_tag
        (tmp_path / "01-topic.md").write_text("番: 奥本海默\n", encoding="utf-8")
        sc_sp = tmp_path / "multi_space.md"
        sc_sp.write_text(
            "## 段落 1\n配音：甲。\n画面：\n  锚点: S01E01 01:00\n\n"
            "## 原声段 C1\n来源: `奥本海默 SP01` 00:10.00-00:20.00\n"
            "画外音画面: 奥本海默 SP02   \t00:05.00\n原声字幕: 关\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(ingest, "load_sources", lambda pool: {
            "S01E01": {"duration": 300.0},
            "SP01": {"duration": 100.0},
            "SP02": {"duration": 100.0},
        })
        monkeypatch.setattr(subcues, "load_cues", lambda a, k: None)
        checks = cs.run(sc_sp)
        by_name = {c.name: c for c in checks}
        assert by_name["原声段语法"].ok is True
        assert by_name["原声段源片存在"].ok is True


