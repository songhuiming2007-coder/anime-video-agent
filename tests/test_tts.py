"""配音：稿件解析、合成单元切分、回读比对。

这三块各自踩过一个坑，都固化在下面：

- `split_sentences` 不是「按句号切」那么简单。段 4 那句 40 字的长句一口气念完 6.79 秒，
  明显比别处快还吞字——模型对整句时长有先验，单元越长压得越狠。
  所以超过 30 字要在逗号处再断。
- `cer` 必须同时返回编辑距离和比率。十个字的段落错一个同音字就是 10%，
  而那只是 ASR 自己听岔了，不是配音出了问题。
- `normalize` 决定了上面两件事的「字数」口径：标点不算字。
"""

import copy
import json
import os
from pathlib import Path
import numpy as np
import re
import struct
import sys
import wave

import pytest

from pipeline import asr
from pipeline import paths
from pipeline import tts as t


class TestNormalize:
    def test_去标点转小写(self):
        assert t.normalize("八幡，自爆！ABC") == "八幡自爆abc"

    def test_引号破折号省略号全去掉(self):
        assert t.normalize('说"是"——那 (真的) 吗…') == "说是那真的吗"

    def test_空白也去掉(self):
        # ASR 输出常带空格，比对时不能因为空格算成错字
        assert t.normalize("八幡 自爆 了") == "八幡自爆了"

    def test_他她它折叠成一个(self):
        assert t.normalize("她它牠") == "他他他"
        assert t.normalize("妳") == "你"

    def test_读音不同的不折叠(self):
        # 的/得/地 看着像同一档，但「得」有 dé、「地」有 dì，
        # 折了会掩盖真的念错。只折读音完全一致的。
        assert t.normalize("的得地") == "的得地"


class TestHomophoneFalseFailure:
    """他/她/它 同音导致的假失败。**2026-07-30 真的卡停过一期配音。**

    「她帮你，但她不让你欠她。」十个字里三个「她」被听成「他」，
    CER 30% + 绝对错字数 3，两条阈值一起越线，重试三次全一样，整期退出——
    **而合成出来的音频完全正确。**

    回读质检要抓的是漏读、重复、跑飞，也就是「有没有念对声音」。
    ASR 不产出能区分他/她的信息，拿这个维度比对得到的不是证据，是噪声。
    """

    def test_性别代词差异不算错(self):
        assert t.cer("她帮你，但她不让你欠她。", "他帮你但他不让你欠他") == (0, 0.0)

    def test_漏读仍然抓得住(self):
        edits, rate = t.cer("她帮你，但她不让你欠她。", "她帮你")
        assert edits >= t.MIN_EDITS and rate > t.MAX_CER

    def test_跑飞仍然抓得住(self):
        edits, rate = t.cer("她帮你，但她不让你欠她。", "完全不相干的一句话在这里")
        assert edits >= t.MIN_EDITS and rate > t.MAX_CER

    def test_重复仍然抓得住(self):
        edits, rate = t.cer("她帮你。", "她帮你帮你帮你帮你")
        assert edits >= t.MIN_EDITS


class TestProperNoun:
    """专有名词同音字导致的假失败。**2026-08-03 真的卡停过一期配音。**

    第 11 段那句「户冢彩加这一位你早就在等了吧。」重试三次全一样：
    回读听成「户种采家…」，14 个字里 3 个错，CER 21% + 绝对错数 3，
    两条阈值一起越线，整期退出——**而合成出来的音频完全正确。**

    这不是个例。同一次实测里每一个日文专名都被听错，长段落只是靠字数
    把错误率稀释到门槛下侥幸过关。按字形比 CER，量到的是
    「ASR 认不认识这个人名」，不是「TTS 念没念对」。
    """

    def test_户冢彩加听成户种采家不算错(self):
        assert t.cer("户冢彩加这一位你早就在等了吧。", "户种采家这一位你早就在等了吧") == (0, 0.0)

    def test_川崎沙希听成穿其沙西不算错(self):
        assert t.cer("川崎沙希", "穿其沙西") == (0, 0.0)

    def test_雪之下雪乃听成雪之下雪奶不算错(self):
        assert t.cer("雪之下雪乃", "雪之下雪奶") == (0, 0.0)

    def test_声调不同仍然算错(self):
        # 户中（zhōng）与 户冢（zhǒng）声调不同，是真的不同音，不该被折掉。
        # 它单独一处不会判失败——MIN_EDITS 那道闸放行——但必须被数出来。
        edits, _ = t.cer("户冢彩加", "户中采家")
        assert edits == 1

    def test_短句里的专名不再顶穿阈值(self):
        # 这一条就是卡停那一段。修之前 edits=3、CER=21%，两条同时越线。
        edits, rate = t.cer("户冢彩加这一位你早就在等了吧。", "户种采家这一位你早就在等了吧")
        assert not (edits >= t.MIN_EDITS and rate > t.MAX_CER)


class TestSyllables:
    def test_汉字转带声调拼音(self):
        assert t.syllables("八幡") == ["ba1", "fan1"]

    def test_声调保留所以得和地不会被误折(self):
        # `_FOLD` 当初不敢碰「的/得/地」，怕掩盖真的念错。带声调拼音自动把它们分开。
        assert t.syllables("得") != t.syllables("地")

    def test_非汉字逐字保留(self):
        # 稿子里出现过 yy、coding、2件事。它们必须原样留下且不打乱对齐，
        # 否则参考文本与回读文本的音节数会错位，CER 凭空变大。
        assert t.syllables("y2") == ["y", "2"]


class TestCer:
    def test_一个错字(self):
        # 「幡」与「番」都是 fan1，按声音比这两个没有差别——**这正是本次修改的目的**。
        # 要构造一个真的错字，得挑一个读音也不同的。
        assert t.cer("八幡自爆", "八幡自保") == (1, 0.25)

    def test_同音字不再算错(self):
        assert t.cer("八幡自爆", "八番自爆") == (0, 0.0)

    def test_只差标点算完全一致(self):
        # 这正是要先 normalize 的原因：ASR 不还原标点，不去掉的话每段都判不合格
        assert t.cer("八幡自爆", "八幡，自爆！") == (0, 0.0)

    def test_两个都空(self):
        assert t.cer("", "") == (0, 0.0)

    def test_原文为空时不除零(self):
        assert t.cer("", "啊") == (1, 1.0)

    def test_返回两个数字而不是只返回比率(self):
        # 短段落上比率极不稳。判定时比率与绝对错字数要同时越线，
        # 少返回一个数就没法这么判。
        edits, rate = t.cer("啊哦", "啊呃")
        assert edits == 1 and rate == 0.5


class TestSpeakable:
    """送进合成器前剥掉念不出来的符号。

    2026-07-30 实测 IndexTTS 把弯引号当字符各吐一个音节：
    「谁更该“赢”。」→「谁更该**非赢匪**」，「她那句“好啊”后面」→「她那句**非好啊非**」。

    **而门禁放行了它。** `normalize` 早就把引号算进 `_DROP`，所以参考文本本来就没引号，
    回读只多出两个字、算 2 处插入，CER 7% 远低于 20% 的门槛——
    要人听出来才发现。这是「门禁测的不是它自称在测的东西」的又一例。
    """

    def test_弯引号剥掉(self):
        # D180：句中弯引号边界保留逗号气口，句末邻近句号不补多余逗号
        assert t.speakable("谁更该“赢”。") == "谁更该，赢。"

    def test_各类引号括号都剥(self):
        for s in ('"a"', "'a'", "「a」", "『a』", "《a》", "（a）", "(a)", "【a】", "[a]"):
            assert t.speakable(s) == "a", s

    def test_书名号与引号边界保留停顿且不产生多余逗号(self, monkeypatch):
        """D180：中文包裹标点在句中边界转为逗号气口，不撕裂英文撇号，不改纯中文句。"""
        monkeypatch.setattr(t, "_injections", lambda: {})
        monkeypatch.setattr(t, "_readings", lambda: {})
        assert t.speakable("第六张单曲 CD《StarRingChild EP》。") == "第六张单曲 CD，StarRingChild EP。"
        assert t.speakable("《Z 高达》《ZZ 高达》") == "Z 高达，ZZ 高达"
        assert t.speakable("写下了：「你好」——接着唱。") == "写下了：你好——接着唱。"
        assert t.speakable("他唱出了「瑰丽的高音」。") == "他唱出了，瑰丽的高音。"
        assert t.speakable("Rockin'on Japan 与 Heaven's Feel") == "Rockinon Japan 与 Heavens Feel"
        assert t.speakable("不含书名号的普通句子。") == "不含书名号的普通句子。"

    def test_控制停顿的标点必须保留(self):
        # 逗号、句号、破折号决定 IndexTTS 在哪断气口。剥了语速会乱。
        # 破折号实测不会被念出音（回读里它安静地消失了），所以留着只有好处。
        s = "注意，她没说啥客套话。就在这儿——你永远不用猜。"
        assert t.speakable(s) == s

    def test_字幕那一侧不受影响(self):
        # 剥的只是喂给合成器的那份；字幕用原文，引号照常显示
        raw = "你永远不用猜她那句“好啊”后面藏着什么。"
        assert t.speakable(raw) != raw and "“" in raw

    def test_读音表替换只发生在合成侧(self, monkeypatch):
        # IndexTTS 念错多音字/生僻字只能换同音字（喰种→餐种、绚都→绚督），
        # 替换进合成文本；字幕用原文，「喰种」照常显示。
        # v2 起 readings 是链路末端的一层，单测它必须把拼音注入层清空——
        # 否则测的是「拼音表覆盖了什么」，不是「readings 还生不生效」。
        monkeypatch.setattr(t, "_injections", lambda: {})
        monkeypatch.setattr(t, "_readings",
                            lambda: {"喰种": "餐种", "绚都": "绚督"})
        assert t.speakable("东京喰种里陪着绚都") == "东京餐种里陪着绚督"

    def test_拼音直注优先于读音表(self, monkeypatch):
        """v2 链路顺序（架构设计三.2）：剥符号 → g2p.inject → readings override。

        已在拼音表里的词不再走同音字替换。**这个顺序有实质含义**：拼音对模型是
        物理阻断（无日语语义映射可借调），同音字是概率规避（换个字赌它不漂）。
        顺序反了，注音后的拼音串会让 readings 完全失效。
        """
        monkeypatch.setattr(t, "_injections", lambda: {"世界": "shi4jie4"})
        monkeypatch.setattr(t, "_readings", lambda: {"世界": "逝戒"})
        assert t.speakable("世界", "indextts2") == "SHI4JIE4"
        assert t.speakable("世界", "qwen3_tts") == "shìjiè"

    def test_读音表长键不被拼音注入打断(self, monkeypatch):
        """2026-09-12 实测的静默失效：长键含一个会被注入的子串 → 整条失配。

        现场：EGOIST 一期段落 12。拼音表会注入「台前」，而 readings 的长键
        「koeda 以活人身份走上台前」含这三个字，于是长键匹配不上，落到短键
        `koeda→こえだ`——假名把整句带去日语模式，人耳听到的是全句日语。
        断言的就是「长键先于注入生效」，否则旧行为会重回。
        """
        monkeypatch.setattr(t, "_injections", lambda: {"台前": "tai2qian4"})
        monkeypatch.setattr(t, "_readings", lambda: {
            "koeda 以活人身份走上台前": "扣诶达 以活人身份走上抬前",
            "koeda": "扣诶达",
        })
        got = t.speakable("koeda 以活人身份走上台前，摄影机拍摄着真实的脸孔", "qwen3_tts")
        assert got.startswith("扣诶达 以活人身份走上抬前"), got
        assert "táiqián" not in got, "长键命中后不该再有拼音注入：" + got

    def test_读音表兜住拼音表未覆盖的残留个例(self, monkeypatch):
        """readings 降级为「逐案 override」后仍有职责：接住非纯汉字的替换词。

        `成人→chéng人` 这类条目替换词含拉丁字母，机械转录会产垃圾，
        所以它**不在**拼音表里——正是靠 readings 这层兜住。
        """
        monkeypatch.setattr(t, "_injections", lambda: {})
        monkeypatch.setattr(t, "_readings", lambda: {"成人": "chéng人"})
        assert t.speakable("成人") == "chéng人"

    def test_读音表是词级替换_单字不全局替换(self, monkeypatch):
        # 键必须是词。若全局替换「都」，会把念 dōu 对的句子改错
        monkeypatch.setattr(t, "_readings", lambda: {"绚都": "绚督"})
        assert t.speakable("我们都能去") == "我们都能去"


class TestExpectedDuration:
    def test_按去标点后的字数算(self):
        # 标点不发音，算进去会把估算时长撑长，DUR_BAND 的上下界就跟着偏
        assert t.expected_duration("八幡，自爆！") == t.expected_duration("八幡自爆")

    def test_与_CPM_一致(self):
        assert t.expected_duration("八幡自爆了") == pytest.approx(5 / t.CPM * 60)

    def test_CPM_与_config_同源(self):
        # D14：tts.py 曾经把 CPM 写死成字面量 280，和 check_script.py 读同一个
        # config 键各写各的数——两处「同源」的注释成了谎言。这条断言测的正是
        # 分叉本身：CPM 必须来自 config，不能是任何硬编码字面量。
        from pipeline import paths as pl
        assert t.CPM == pl.conf("script.cpm", 380)

    def test_未实测长罗马音不按字母逐字高估(self, tmp_path, monkeypatch):
        p = tmp_path / "voice.json"
        p.write_text('{"titles": {}}', encoding="utf-8")
        monkeypatch.setattr(t, "CONFIG", p)
        want = t.expected_duration("叫「Nemurenai Yoru no Monogatari」。")
        # 2.9s 实测必须落在 DUR_BAND (0.5, 2.0) 内，不能像按 28 字母估成 6.5s 那样误杀
        assert 0.5 <= 2.9 / want <= 2.0
        assert want < 5.0

    def test_已实测歌名最长匹配优先且不重复扣减(self, tmp_path, monkeypatch):
        p = tmp_path / "voice.json"
        p.write_text('{"titles": {"Re:pray": 1.76, "pray": 0.72}}', encoding="utf-8")
        monkeypatch.setattr(t, "CONFIG", p)
        want = 1.76 + 2 / t.CPM * 60
        assert t.expected_duration("发行Re:pray") == pytest.approx(want)


class TestSplitSentences:
    def test_按句末标点切且保留标点(self):
        assert t.split_sentences("八幡自爆了。他不是不会说话？对！") == [
            "八幡自爆了。", "他不是不会说话？", "对！"]

    def test_短句不再拆(self):
        assert t.split_sentences("那不是牺牲。") == ["那不是牺牲。"]

    def test_普通长句不再被逗号切碎(self):
        # 2026-11-20 Qwen3-TTS 消融：40-85 字整句合成比 30 字逗号强拆更稳（F0 跳变 21.9→8.0 Hz）
        s = "在户部告白之前，当着所有人的面走过去，说我从很早以前就开始喜欢你了，请和我交往吧。"
        assert t.split_sentences(s) == [s]

    def test_超长句在逗号处再断(self):
        # 超过 MAX_SYNTH_CHARS（90 字）的极端复句仍在逗号处兜底断成两段，避免单单元过长
        s = "甲" * 50 + "，" + "乙" * 50 + "。"
        out = t.split_sentences(s)
        assert len(out) == 2
        assert all(len(t.normalize(x)) <= t.MAX_SYNTH_CHARS for x in out)
        # 断卡不能丢字——合成单元拼起来必须还是原句
        assert "".join(out) == s

    def test_没有逗号的长句只能整句合成(self):
        # 已知局限，写下来免得下次当 bug 查：没有可断点就断不了，
        # 这种句子该在写稿阶段被 check_script 的「无超 40 字长句」拦下。
        long = "啊" * 50
        assert t.split_sentences(long) == [long]

    def test_空串(self):
        assert t.split_sentences("") == []

    def test_剥MUTE后无读音的残句不进合成单元(self):
        """D162 回归：拆句器把内层引号切出 1 字残句 `」`，估算 0.2s 永远过不了
        DUR_BAND，三次重试全挂后整期配音静默退出。语音侧 _MUTE 本就剥引号，
        这类片段不含任何读音，必须在拆句层丢掉。"""
        # issue 原句（Aimer 卷一段 22 稿）
        s = "他说：「要是把这个结节治好了，这个独特的声音，也会跟着一起消失。」」"
        out = t.split_sentences(s)
        assert out, "正常句不该被整句丢掉"
        for x in out:
            assert t.normalize(t._MUTE.sub("", x)), \
                f"残句 {x!r} 剥 _MUTE 后为空，不含读音，不该成为合成单元"
        assert not any(x.strip() in {"」", "」」", "」。"} for x in out)

    def test_纯引号段切不出句子(self):
        # 边界：整段只有引号时返回空表，不造不含读音的合成单元
        assert t.split_sentences("」」") == []


class TestSplitAtCommas:
    def test_太短的尾巴并回上一段(self):
        # 否则会留下三五个字的碎片单独合成，那段音频的语调完全不对
        assert t._split_at_commas("啊" * 16 + "，" + "哦" * 3) == ["啊" * 16 + "，" + "哦" * 3]

    def test_尾巴并不回去就单独成段(self):
        # 50 + 50 超过 MAX_SYNTH_CHARS（90 字）上限，并回去等于没断
        out = t._split_at_commas("啊" * 50 + "，" + "哦" * 50)
        assert len(out) == 2

    def test_逗号太靠前不断(self):
        # 断点要求累计至少半个上限（15 字），否则会切出一串短碎片
        assert len(t._split_at_commas("啊，" + "哦" * 25)) == 1


class TestParseScript:
    def _write(self, tmp_path, text):
        f = tmp_path / "02-script.md"
        f.write_text(text, encoding="utf-8")
        return f

    def test_解析段落与编号(self, tmp_path):
        f = self._write(tmp_path,
                        "# 标题\n\n## 段落 1\n\n配音：第一段。\n\n画面：\n  查询: 甲\n\n"
                        "## 段落 2\n\n配音：第二段。\n\n画面：\n  查询: 乙\n")
        segs = t.parse_script(f)
        assert [s.index for s in segs] == [1, 2]
        assert [s.text for s in segs] == ["第一段。", "第二段。"]

    def test_只取配音行不取查询行(self, tmp_path):
        # 查询是给检索用的，混进配音会被念出来
        f = self._write(tmp_path, "## 段落 1\n\n配音：正文。\n\n画面：\n  查询: 不该被念\n")
        assert [s.text for s in t.parse_script(f)] == ["正文。"]

    def test_解析不出就报错不静默返回空(self, tmp_path):
        # 静默返回空的话，tts 会「成功」生成一个零段落的音频目录，
        # 一路跑到渲染才发现没声音
        f = self._write(tmp_path, "# 只有标题\n")
        with pytest.raises(SystemExit):
            t.parse_script(f)


class TestQcSkipExemption:
    """ASR 盲区豁免：3 次不同种子全不达标 + 时长达标 → 保留音频标 qc_skip。

    2026-08-16 段落 5.1 实测卡停：Qwen3-TTS 日语参考音色念中文，Whisper
    稳定误听，三次回读 CER 60/60/30% 且内容互不相似，而音频实际念对
    （人耳确认）。旧判据要求回读文本两两相似（_reads_agree），失真模式
    在「假名乱码」与「近音中文」间摇摆时判 False → 整期退出。
    新判据：3 次全不达标 + 时长达标即豁免（S4：跳过样本不定罪），
    qc_skip 标注后由成片前的人耳确认兜底。

    **仲裁路径不在 CI 覆盖范围内**（runner 上三个 ASR 后端都不能用，没有东西可探测）。
    这里 stub 的是 `pick_backends` 文档承诺的那条分支——「没有第二档时返回 None」；
    「主读与仲裁不同源」由 TestBackendProbe 在本机覆盖。stub 出来的一层覆盖必须
    写在这儿，不然它就是静默消失的。
    """

    # 段落 5.1 的三次真实回读（2026-08-16 实测，CER 60/60/30%）。
    _REAL_HEARD = ["EUTERPE一陣来 世界クランテイエンロ",
                   "EUTERPE一陣来世界クランテイエンラ",
                   "A.U.T.R.P.一進來世界不難太遠了"]

    def _fake_engine(self):
        """synthesize 写一个 0.17s 的有声 wav（_trim_silence 要读它）。"""
        class E:
            kind = "qwen3_tts"      # Engine 契约成员，_render_one 按它决定尾巴检测
            # Engine 契约还有 cfg：_render_one 从它取情绪/语速受控词表（架构设计 3.3）
            cfg = {"emotions": {"平静叙述": {"emo_vector": None, "emo_alpha": 1.0}},
                   "speed": {"慢": 0.92, "中": 1.0, "快": 1.08}}
            def synthesize(self, text, dest, attempt, seed=0, emo_params=None):
                with wave.open(str(dest), "wb") as w:
                    w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
                    w.writeframes(struct.pack("<4000h", *([3000] * 4000)))
        return E()

    def _render(self, monkeypatch, tmp_path, heard_seq, dur_ratio=1.0, text=None):
        """mock 掉转录与时长探测，只让回读内容与时长比可变。"""
        text = text or "エウテルペ 一进来，世界忽然退远了。"
        heard = iter(heard_seq)
        monkeypatch.setattr(t, "transcribe", lambda _p: next(heard))
        want = t.expected_duration(text)
        monkeypatch.setattr(t, "probe_duration", lambda _p: want * dur_ratio)
        # 无仲裁档：无后端的机器上真探测会直接 RuntimeError（三处都不可用），
        # 而「主读不过→落重试/豁免链」正是这四条要测的工况（见类文档）。
        monkeypatch.setattr(t, "_asr_backends", lambda: ("stub", None))
        dest = tmp_path / "seg.wav"
        take = t._render_one(self._fake_engine(), t.Segment(1, "1", text), dest)
        return take, dest

    def test_三次全不达标时长达标_豁免保留音频(self, monkeypatch, tmp_path):
        # D167 起盲句型首轮即豁免——三次重试→_best_take 的验收路径要用纯中文句覆盖
        take, dest = self._render(monkeypatch, tmp_path, self._REAL_HEARD,
                                  text="他站在那里很久没有说话了。")
        assert take.qc_skip == "asr-blind"
        assert take.attempts == t.ATTEMPTS
        assert dest.exists(), "豁免必须保留音频，人耳确认要用"

    def test_三次全不达标时长超带_硬失败不留坏音频(self, monkeypatch, tmp_path):
        # 时长是跑飞与盲区的分界：漏读/重复会改变时长，超带不豁免
        with pytest.raises(SystemExit):
            self._render(monkeypatch, tmp_path, self._REAL_HEARD, dur_ratio=3.0)
        assert not (tmp_path / "seg.wav").exists(), "硬失败必须删掉坏音频"

    def test_某次回读达标_正常返回不豁免(self, monkeypatch, tmp_path):
        good = "他站在那里很久没有说话了。"  # D167：盲句型第一次失败即豁免，测不了重试
        take, dest = self._render(monkeypatch, tmp_path,
                                  [self._REAL_HEARD[0], good, self._REAL_HEARD[1]], text=good)
        assert take.qc_skip is None
        assert take.attempts == 2

    def test_译文全对_第一次就通过(self, monkeypatch, tmp_path):
        text = "エウテルペ 一进来，世界忽然退远了。"
        take, _ = self._render(monkeypatch, tmp_path, [text])
        assert take.qc_skip is None
        assert take.attempts == 1

    def test_豁免选时长最接近估算的尝试(self, monkeypatch, tmp_path):
        # 三次尝试时长不同：attempt1 超带排除、attempt2 最接近 want（选中）、
        # attempt3 在带内但偏离。豁免应保留 attempt2，而不是最后一次。
        # 2026-08-16 段落 5.1 实测：三次尝试种子不同，最后一次把歌名念得特别长，
        # 旧实现保留最后一次，时长是盲区段唯一客观质量指标。
        # D167 起盲句型首轮即豁免——_best_take 挑选路径要用非盲句型（纯中文）覆盖
        text = "他站在那里很久没有说话了。"
        want = t.expected_duration(text)
        ratios = {1: 2.5, 2: 0.95, 3: 1.2}   # 按 attempt 区分时长
        heard = iter(["A" * 10, "B" * 10, "C" * 10])
        monkeypatch.setattr(t, "transcribe", lambda _p: next(heard))
        monkeypatch.setattr(
            t, "probe_duration",
            lambda p: want * ratios[int(re.search(r"\.(\d+)\.wav$", str(p)).group(1))])
        # 与 _render 同：无后端的机器上真探测会当场 RuntimeError（见类文档）
        monkeypatch.setattr(t, "_asr_backends", lambda: ("stub", None))
        dest = tmp_path / "seg.wav"
        take = t._render_one(self._fake_engine(), t.Segment(1, "1", text), dest)
        assert take.qc_skip == "asr-blind"
        assert take.attempts == 3, "非盲句型：时长不达标的一次照常重试，三次用完才走 _best_take"
        assert take.duration == pytest.approx(want * 0.95, abs=0.001)
        assert dest.exists()
        # 临时尝试文件必须清干净
        assert list(tmp_path.glob(".seg.*.wav")) == []

    def test_CER失败且句含拉丁专名时报文加注(self, monkeypatch, tmp_path, capsys):
        """D161：拉丁专名在 ASR 侧必然被转写成汉字（Oricon→欧瑞康），读对的
        句子被双越线判失败、白烧重试。判据不动，只在失败报文加注交 03.5 人耳。"""
        text = "单曲在 Oricon 州榜排在第44位"
        heard = ["单曲在欧瑞康州榜排在第44位"] * 3     # ASR 转写拉丁→汉字
        take, _ = self._render(monkeypatch, tmp_path, heard, text=text)
        err = capsys.readouterr().err
        assert "拉丁专名" in err and "归 03.5 人耳" in err, \
            "含拉丁专名的句子 CER 判失败时，报文必须提示参考性下降"
        assert "含 1 个拉丁专名" in err

    # ---- D167：盲句型首轮即豁免，不再空跑两次合成 ----

    def test_假名句首轮即豁免_不空跑(self, monkeypatch, tmp_path):
        """D167：含假名的句型 CER 不过时，首轮 ok_dur/ok_gap 达标即按 asr-blind 放行。
        行星生物期实录：16 段 21 次失败重试 ≈15 分钟白烧——Whisper 转写能力与种子无关。"""
        take, dest = self._render(monkeypatch, tmp_path, ["A5T路配 乱码"])
        assert take.qc_skip == "asr-blind"
        assert take.attempts == 1, "盲句型第一次失败就放行，不空跑后两次"
        assert dest.exists()

    def test_两个及以上拉丁专名首轮即豁免(self, monkeypatch, tmp_path):
        take, _ = self._render(monkeypatch, tmp_path, ["单曲在欧瑞康榜超过嘎库的版本"],
                               text="单曲在 Oricon 榜超过 Gaku 的版本")
        assert take.qc_skip == "asr-blind" and take.attempts == 1

    def test_单拉丁专名短句首轮即豁免_2026_12_08复现(self, monkeypatch, tmp_path):
        """D167 2026-12-08 复现：「大家好，我是 HuimingSong。」L=11/N=16 (68.8%)，
        Whisper 转成「灰命颂」时中文骨架 0 编辑距离，首轮即放行不空跑 2 轮。"""
        take, dest = self._render(
            monkeypatch, tmp_path, ["大家好，我是灰命颂。"],
            text="大家好，我是 HuimingSong。",
        )
        assert take.qc_skip == "asr-blind" and take.attempts == 1
        assert dest.exists()

    def test_单拉丁专名中短句D161病例首轮即豁免(self, monkeypatch, tmp_path):
        """D161 病例：「单曲在 Oricon 州榜排在第44位」L=6/N=17 (35.3% > 20%)，
        中文骨架完整时首轮放行。"""
        take, _ = self._render(
            monkeypatch, tmp_path, ["单曲在欧瑞康州榜排在第44位"],
            text="单曲在 Oricon 州榜排在第44位",
        )
        assert take.qc_skip == "asr-blind" and take.attempts == 1

    def test_拉丁盲句型中文骨架破损不首轮豁免_照常重试(self, monkeypatch, tmp_path):
        """选项 2 核心守卫：拉丁盲句型若中文骨架本身漏读/乱码，不得首轮放行，照常重试 3 次。"""
        take, _ = self._render(
            monkeypatch, tmp_path, ["明天天气不错灰命颂"] * 3,
            text="大家好，我是 HuimingSong。",
        )
        assert take.qc_skip == "asr-blind" and take.attempts == t.ATTEMPTS

    def test_拉丁盲句型主读乱码但仲裁中文骨架过关_首轮放行(self, monkeypatch, tmp_path):
        """本轮主读失败且失真、仲裁 Whisper 转成中文同音字但中文骨架完整 → 当次放行不再重跑第 2 轮，
        且 Take.cer 记录通过复核的仲裁回读 CER 而非主读乱码 CER。"""
        text = "大家好，我是 HuimingSong。"
        monkeypatch.setattr(t, "transcribe", lambda _p: "完全乱码甲乙丙丁")
        monkeypatch.setattr(t, "probe_duration", lambda _p: t.expected_duration(text))
        monkeypatch.setattr(t, "_asr_backends", lambda: ("sensevoice_cuda", "whisper_large_v3_cuda"))
        monkeypatch.setattr(t.asr, "transcribe_audio", lambda _p, backend=None: ("大家好，我是灰命颂。", None))
        dest = tmp_path / "seg.wav"
        take = t._render_one(self._fake_engine(), t.Segment(1, "1", text), dest)
        assert take.qc_skip == "asr-blind" and take.attempts == 1
        _, expected_arb_err = t.cer(text, "大家好，我是灰命颂。")
        assert take.cer == pytest.approx(round(expected_arb_err, 4))

    def test_已豁免歌名不二次触发拉丁盲区覆写cer(self, monkeypatch, tmp_path):
        """P0-3：歌名已在 cer() 中豁免时，不得再用 _latin_blind_prone 把歌名位中文乱码吞掉放行。"""
        monkeypatch.setattr(t, "_titles", lambda: ["Silence"])
        text = "这首歌叫 Silence 很好听"
        assert t._latin_blind_prone(text) is False
        assert t._non_latin_readback_passes(text, "这首歌叫乱七八糟十个字很好听") is False
        take, _ = self._render(
            monkeypatch, tmp_path, ["这首歌叫乱七八糟十个字很好听"] * 3, text=text,
        )
        assert take.qc_skip == "asr-blind" and take.attempts == t.ATTEMPTS

    def test_长句低拉丁占比与双字母短词_中文骨架破损仍走三次重试(self, monkeypatch, tmp_path):
        """D177：去掉 >20% 前置门槛后，低拉丁占比长句与双字母短词仍受中文骨架复核硬拦截——
        中文主干漏读、错读或乱码时不得首轮放行，照常重试 3 次。"""
        monkeypatch.setattr(t, "_titles", lambda: [])
        long_text = "这张单曲在当年发售首周就凭借话题度在 Oricon 榜单上冲进了前五十名的好成绩"
        # 1) 完全乱码
        take_long, _ = self._render(monkeypatch, tmp_path, self._REAL_HEARD, text=long_text)
        assert take_long.qc_skip == "asr-blind" and take_long.attempts == t.ATTEMPTS
        # 2) 拉丁词被转成同音汉字，但中文主干漏掉大段（10/29 = 34.5% > 20%）→ 必须拦截重试
        take_drop, _ = self._render(
            monkeypatch, tmp_path,
            ["这张单曲在当年发售首周在欧瑞康榜单上冲进了前五十名"] * 3,
            text=long_text,
        )
        assert take_drop.qc_skip == "asr-blind" and take_drop.attempts == t.ATTEMPTS
        # 3) 双字母短词 AI，中文骨架错字 1/4 = 25% > 20% → 必须拦截重试
        take_ai_bad, _ = self._render(
            monkeypatch, tmp_path, ["这是阿瓦做错"] * 3, text="这是 AI 做的。",
        )
        assert take_ai_bad.qc_skip == "asr-blind" and take_ai_bad.attempts == t.ATTEMPTS
        take_ai_gib, _ = self._render(monkeypatch, tmp_path, self._REAL_HEARD, text="这是 AI 做的。")
        assert take_ai_gib.qc_skip == "asr-blind" and take_ai_gib.attempts == t.ATTEMPTS

    def test_D177复审红路径_原样短词禁混吃邻字且漏读拉丁禁偷吃汉字(self, monkeypatch, tmp_path):
        """D177 复审加固（P1-1 / P2-1）：
        1. 原样听清的极短拉丁词（如 B站）不得白吞紧邻中文幻觉字；
        2. 拉丁词完全漏读时（Oricon / OP+ED / AVA），DP 不得靠删/改相邻汉字反吃来绕过罚分；
        3. 歌名与未豁免拉丁词长度差 ≤1（如 Silence(7) vs Oricon(6)）时，hyp 模糊挖除不串扰误删原样 Oricon。
        """
        monkeypatch.setattr(t, "_titles", lambda: [])

        # 1) 单字母原样 B + 紧邻中文幻觉「乱」+ 尾漏「好看」（纯中文错率 3/11=27.3%）→ 拦截
        b_text = "他在B站发的视频特别好看"
        b_bad = "他在B乱站发的视频特别"
        assert t._latin_span_fits(1, True, 1, 1) is False
        assert t._non_latin_readback_passes(b_text, b_bad) is False
        take_b, _ = self._render(monkeypatch, tmp_path, [b_bad] * 3, text=b_text)
        assert take_b.attempts == t.ATTEMPTS
        # 合法对照：B→必 且中文完整（叠加轻微 1 错字）仍正常过骨架
        assert t._non_latin_readback_passes(b_text, "他在必站发的视频特别好看") is True
        # 半英半汉长词合法转写仍保留
        assert t._non_latin_readback_passes("这部番由 CloverWorks 制作", "这部番由 Clover沃克斯 制作") is True

        # 2) Oricon 完全漏读 + 尾漏 4 字 → 拦截（防删除「度在」反吃偷渡）
        oricon_text = "这张单曲在当年发售首周就凭借话题度在 Oricon 榜单上冲进了前五十名的好成绩"
        oricon_drop = "这张单曲在当年发售首周就凭借话题度在榜单上冲进了前五十名"
        assert t._non_latin_readback_passes(oricon_text, oricon_drop) is False
        take_o, _ = self._render(monkeypatch, tmp_path, [oricon_drop] * 3, text=oricon_text)
        assert take_o.attempts == t.ATTEMPTS

        # 3) OP / ED 双双漏读 + 尾漏 6 字 → 拦截
        oped_text = "这首动画主题曲在整整一季的播出期间分别作为前半段的 OP 以及后半段高潮部分的 ED 反复出现过很多次"
        oped_drop = "这首动画主题曲在整整一季的播出期间分别作为前半段的以及后半段高潮部分的反复"
        assert t._non_latin_readback_passes(oped_text, oped_drop) is False
        # 仅漏读 ED 而 Oricon 正常读出（防止长拉丁词补贴漏读短词）→ 仍拦截
        assert t._non_latin_readback_passes(
            "前半段的 Oricon 很好听，后半段的 ED 更好听",
            "前半段的Oricon很好听，后半段的更好听",
        ) is False

        # 4) 短句 AVA 完全漏读（含原字偷吃与替换型偷吃）→ 拦截
        assert t._non_latin_readback_passes("这首歌是 AVA 写的。", "这首歌是写的。") is False
        assert t._non_latin_readback_passes("这首歌是 AVA 写的。", "这首歌思写的。") is False

        # 5) P2-1：歌名 Silence(7) 与未豁免 Oricon(6) 同句，hyp 原样直出 Oricon 不被 ±1 窗误挖
        monkeypatch.setattr(t, "_titles", lambda: ["Silence"])
        ed_same, err_same = t.cer("Silence 在 Oricon 排第一", "Silence 在 Oricon 排第一")
        assert ed_same == 0 and err_same == 0.0
        long_mix = "这首名为 Silence 的单曲在当年发售首周就凭借话题度在 Oricon 榜单上冲进了前五十名"
        assert t._non_latin_readback_passes(
            long_mix,
            "这首名为赛伦斯的单曲在当年发售首周就凭借话题度在 Oricon 榜单上冲进了前五十名",
        ) is True
        assert t._non_latin_readback_passes(
            long_mix,
            "这首名为赛伦斯的单曲在当年发售首周就凭借话题度在榜单上冲进了前五十名",
        ) is False

        # 6) Round-2 P1-1：轻声汉字（的/了/着/啊 等无声调数字）紧邻拉丁词时不粘连击穿保护，
        #    长词（如 CloverWorks）也不因左滑 i+=1 被拦腰斩断半截词尾
        assert t.cer("Silence 是 Oricon 的冠军单曲", "Silence 是 Oricon 的冠军单曲") == (0, 0.0)
        assert t.cer("Silence 是 CloverWorks 的代表作", "Silence 是 CloverWorks 的代表作") == (0, 0.0)
        long_de = "这首名为 Silence 的单曲在当年发售首周就凭借话题度拿了 Oricon 的第一名"
        assert t._non_latin_readback_passes(
            long_de,
            "这首名为赛伦斯的单曲在当年发售首周就凭借话题度拿了 Oricon 的第一名",
        ) is True

    def test_短拉丁专名低占比叠加噪音致CER越线_中文骨架完整首轮放行(self, monkeypatch, tmp_path):
        """D177：拉丁占比 ≤20%（如 Oricon 6/35=17.1%）叠加轻微噪音或已豁免歌名漏挖致总 CER 越线，
        但中文主干回读完整且时长/死寂达标时，首轮即按 asr-blind 放行，不再空烧重试。"""
        monkeypatch.setattr(t, "_titles", lambda: [])
        # 1) Oricon (6/35=17.1% ≤ 20%) + 2 处轻微中文听岔 → 总 CER 8/35=22.9% > 20%，
        #    但去拉丁后中文主干错率 2/29=6.9% ≤ 20% → 首轮放行
        long_text = "这张单曲在当年发售首周就凭借话题度在 Oricon 榜单上冲进了前五十名的好成绩"
        heard_noise = "这张单曲在当年发售首周就凭借话题度在欧瑞康榜单上冲进了前五十名滴好成积"
        edits, err = t.cer(long_text, heard_noise)
        assert not t.readback_passes(edits, err), "前置条件：总 CER 必须确实越线"
        take_long, dest = self._render(monkeypatch, tmp_path, [heard_noise], text=long_text)
        assert take_long.qc_skip == "asr-blind" and take_long.attempts == 1
        assert dest.exists()

        # 2) Oricon (6/40=15.0% ≤ 20%) + 已豁免歌名 Silence 被转写为中文「赛伦斯」漏挖 →
        #    总 CER 9/40=22.5% > 20%，但中文骨架错率 3/34=8.8% ≤ 20% → 首轮放行
        monkeypatch.setattr(t, "_titles", lambda: ["Silence"])
        title_text = "这首名为 Silence 的单曲在当年发售首周就凭借话题度在 Oricon 榜单上冲进了前五十名"
        heard_leak = "这首名为赛伦斯的单曲在当年发售首周就凭借话题度在欧瑞康榜单上冲进了前五十名"
        edits2, err2 = t.cer(title_text, heard_leak)
        assert not t.readback_passes(edits2, err2), "前置条件：歌名漏挖+低占比拉丁词叠加使总 CER 越线"
        take_leak, _ = self._render(monkeypatch, tmp_path, [heard_leak], text=title_text)
        assert take_leak.qc_skip == "asr-blind" and take_leak.attempts == 1

        # 3) 双字母短词 AI (L=2 < MIN_EDITS) 转写溢出 3 音节致总 CER 3/6=50% 越线，中文骨架 0 错 → 首轮放行
        monkeypatch.setattr(t, "_titles", lambda: [])
        ai_text = "这是 AI 做的。"
        heard_ai = "这是诶艾伊做的。"
        edits3, err3 = t.cer(ai_text, heard_ai)
        assert not t.readback_passes(edits3, err3), "前置条件：总 CER 越线"
        take_ai, _ = self._render(monkeypatch, tmp_path, [heard_ai], text=ai_text)
        assert take_ai.qc_skip == "asr-blind" and take_ai.attempts == 1

    def test_纯中文句略超CER不进拉丁盲区放行_零行为回归(self, monkeypatch, tmp_path):
        """D177 守卫：不含拉丁字母的纯中文句 CER 越线时绝不首轮豁免，仍按原逻辑重试。"""
        text = "他站在那里很久没有说话了，心里非常平静。"
        slightly_bad = "他站在那里很久没有说话了，心里全都错啦。"  # 4/16 = 25% > 20%, edits=4 >= 3
        edits, err = t.cer(text, slightly_bad)
        assert not t.readback_passes(edits, err)
        assert t._latin_blind_prone(text) is False
        assert t._asr_blind_prone(text) is False
        take, _ = self._render(monkeypatch, tmp_path, [slightly_bad, text], text=text)
        assert take.qc_skip is None and take.attempts == 2

    def test_盲句型时长不达标仍重试_下次达标即放行(self, monkeypatch, tmp_path):
        """时长是盲句上唯一客观的判据：它不达标那次是真缺陷，照旧重试；
        下一次时长达标就当次放行，不再跑第三次。"""
        text = "エウテルペ 一进来，世界忽然退远了。"
        want = t.expected_duration(text)
        ratios = {1: 3.0, 2: 1.0}
        heard = iter(["乱码", "还是乱码", "不该走到第三次"])
        monkeypatch.setattr(t, "transcribe", lambda _p: next(heard))
        monkeypatch.setattr(
            t, "probe_duration",
            lambda p: want * ratios[int(re.search(r"\.(\d+)\.wav$", str(p)).group(1))])
        monkeypatch.setattr(t, "_asr_backends", lambda: ("stub", None))
        dest = tmp_path / "seg.wav"
        take = t._render_one(self._fake_engine(), t.Segment(1, "1", text), dest)
        assert take.qc_skip == "asr-blind" and take.attempts == 2
        assert take.duration == pytest.approx(want, abs=0.001)

    def test_盲句型死寂不豁免_照旧硬失败(self, monkeypatch, tmp_path):
        """死寂不是盲区（D87 同理）：句内静音不达标时不许经首轮豁免交出去。"""
        text = "エウテルペ 一进来，世界忽然退远了。"
        monkeypatch.setattr(t, "transcribe", lambda _p: "乱码")
        monkeypatch.setattr(t, "probe_duration", lambda _p: t.expected_duration(text))
        monkeypatch.setattr(t, "_asr_backends", lambda: ("stub", None))
        monkeypatch.setattr(t, "_longest_gap", lambda _p: t.MAX_INNER_GAP + 1.0)
        with pytest.raises(SystemExit):
            t._render_one(self._fake_engine(), t.Segment(1, "1", text), tmp_path / "seg.wav")

    def test_盲句型判据函数(self, monkeypatch):
        monkeypatch.setattr(t, "_titles", lambda: [])
        assert t._asr_blind_prone("エウテルペ Silence") is True
        assert t._asr_blind_prone("大家好，我是 HuimingSong。") is True
        assert t._asr_blind_prone("单曲在 Oricon 榜超过 Gaku 的版本") is True
        assert t._asr_blind_prone("单曲在 Oricon 州榜排在第44位") is True
        assert t._asr_blind_prone("这是 AVA 做的。") is True
        assert t._asr_blind_prone("这是 AI 做的。") is True, "D177：含未豁免拉丁字母即进中文骨架复核，不设 MIN_EDITS 前置门槛"
        assert t._asr_blind_prone(
            "这张单曲在当年发售首周就凭借话题度在 Oricon 榜单上冲进了前五十名的好成绩"
        ) is True, "D177：含未豁免拉丁词即进中文骨架复核，不设 >20% 前置门槛"
        assert t._asr_blind_prone(
            "这首动画主题曲在整整一季的播出期间分别作为前半段的 OP 以及后半段高潮部分的 ED 反复出现过很多次"
        ) is True, "D177：低占比拉丁词交由 _non_latin_readback_passes 查中文骨架"
        assert t._asr_blind_prone("他站在那里很久没有说话了。") is False
        assert t._asr_blind_prone("啊呀，他站在那里啊呀啊呀。") is False, "轻声汉字「啊」拼音为单字母 a，不得误判为拉丁字母"

    def test_中文骨架通配符复核纯函数(self, monkeypatch):
        monkeypatch.setattr(t, "_titles", lambda: [])
        # 中文骨架完整 → 通过
        assert t._non_latin_readback_passes("大家好，我是 HuimingSong。", "大家好，我是灰命颂。") is True
        assert t._non_latin_readback_passes("单曲在 Oricon 州榜排在第44位", "单曲在欧瑞康州榜排在第44位") is True
        assert t._non_latin_readback_passes("单曲在 Oricon 榜超过 Gaku 的版本", "单曲在欧瑞康榜超过嘎库的版本") is True
        assert t._non_latin_readback_passes("啊，我是 HuimingSong。", "啊，我是灰命颂。") is True
        assert t._non_latin_readback_passes("这是 AVA 做的。", "这是阿瓦做的。") is True
        assert t._non_latin_readback_passes("这是 AVA 做的。", "这是诶维诶做的。") is True
        assert t._non_latin_readback_passes("我是 HuimingSong", "我是灰命颂") is True
        # 纯拉丁句：合理音节预算内通过，空回读或长段跑飞拒绝
        assert t._non_latin_readback_passes("HuimingSong", "灰命颂") is True
        assert t._non_latin_readback_passes("HuimingSong", "") is False
        assert t._non_latin_readback_passes(
            "HuimingSong", "灰命颂明天天气真好啊哈哈哈乱七八糟十几个字"
        ) is False
        # P0-3：短骨架不得被 MIN_EDITS=3 架空（2–5 字漏读 40%–100% 必拒）
        assert t._non_latin_readback_passes("我是 HuimingSong", "猫") is False
        assert t._non_latin_readback_passes("这是 AVA 做的。", "这是阿瓦") is False
        assert t._non_latin_readback_passes("大家好，我是 HuimingSong。", "大家好灰命颂") is False
        assert t._non_latin_readback_passes("大家好，我是 HuimingSong。", "大家好，我是") is False
        # P0-3：有界通配符拦截紧邻拉丁词的尾段跑飞与中段结巴重复（含轻声汉字「啊」不得按 ASCII 权重 1 误放行）
        assert t._non_latin_readback_passes(
            "大家好，我是 HuimingSong。", "大家好，我是灰命颂明天天气真好啊哈哈哈乱七八糟十几个字"
        ) is False
        assert t._non_latin_readback_passes(
            "大家好，我是 HuimingSong。", "大家好，我是灰命颂啊啊啊啊啊啊啊"
        ) is False
        assert t._non_latin_readback_passes(
            "单曲在 Oricon 榜超过 Gaku 的版本", "单曲在欧瑞康榜超过榜超过榜超过嘎库的版本"
        ) is False
        # 中文骨架漏读或乱码 → 拒绝
        assert t._non_latin_readback_passes("大家好，我是 HuimingSong。", "明天天气不错灰命颂") is False
        assert t._non_latin_readback_passes("单曲在 Oricon 州榜排在第44位", "单曲在欧瑞康") is False
        assert t._non_latin_readback_passes("单曲在 Oricon 榜超过 Gaku 的版本", "乱码乱码") is False
        assert t._non_latin_readback_passes("大家好，我是 HuimingSong。", "") is False

    def test_normalize_百分之N归一为百分号(self):
        """D167：Whisper 把「百分之 N」写成「N%」——归一两侧，CER 不再假阳性。"""
        assert t.normalize("销量涨了百分之五") == t.normalize("销量涨了5%")
        assert t.normalize("占比百分之五十") == t.normalize("占比50%")
        assert t.normalize("占比百分之5") == t.normalize("占比5%")
        edits, err = t.cer("销量涨了百分之五。", "销量涨了5%。")
        assert t.readback_passes(edits, err), "issue 里的最小复现"

    def test_CER失败但句无拉丁专名时不加注(self, monkeypatch, tmp_path, capsys):
        """对照：纯中文句子 CER 失败报文照旧，不加拉丁专名提示。"""
        heard = ["完全不相同的乱码内容甲乙丙丁戊己"] * 3
        self._render(monkeypatch, tmp_path, heard, text="世界忽然退远了")
        assert "拉丁专名" not in capsys.readouterr().err


class TestVoiceFingerprint:
    """增量重跑的音色指纹（2026-08-16 审计 2-6）。

    manifest 顶层从第一天就存着 engine/model/ref_audio，却从没参与比对——
    换音色后忘带 --force 会静默复用旧 wav，出一期混两种音色的成片且零警告
    （当天恰好发生 seg7→seg6 换音色）。readings 影响合成文本，一并入指纹。
    """

    CFG = {"engine": "qwen3_tts", "model": "mlx-community/M",
           "ref_audio": "data/voice/reference/seg6.wav", "readings": {"祈": "其"}}

    ROW = {"index": 1, "label": "1", "text": "正文", "file": "seg-01.wav",
           "duration": 5.0, "cer": 0.0, "attempts": 1}

    def _segs(self):
        return [t.Segment(1, "1", "正文")]

    def _old(self, cfg):
        return {**t._voice_fingerprint(cfg), "segments": [self.ROW]}

    def test_指纹一致文本一致wav在盘_可复用(self, tmp_path):
        (tmp_path / "seg-01.wav").write_bytes(b"x")
        done = t._reusable(self._old(self.CFG), self._segs(), tmp_path, self.CFG)
        assert 1 in done and done[1].file == "seg-01.wav"

    def test_换ref_audio后不可复用(self, tmp_path):
        (tmp_path / "seg-01.wav").write_bytes(b"x")
        cfg = {**self.CFG, "ref_audio": "data/voice/reference/seg7.wav"}
        assert t._reusable(self._old(self.CFG), self._segs(), tmp_path, cfg) == {}

    def test_换读音表后不可复用(self, tmp_path):
        # 2026-08-16 之前的 voice.json 注释明说「换 readings 增量重跑不会自动
        # 生效」——指纹补上之后这句不再成立，改字必须重念受影响的段
        (tmp_path / "seg-01.wav").write_bytes(b"x")
        cfg = {**self.CFG, "readings": {"祈": "其", "世界": "世介"}}
        assert t._reusable(self._old(self.CFG), self._segs(), tmp_path, cfg) == {}

    def test_换引擎或模型后不可复用(self, tmp_path):
        (tmp_path / "seg-01.wav").write_bytes(b"x")
        for k, v in (("engine", "indextts"), ("model", "mlx-community/M2")):
            cfg = {**self.CFG, k: v}
            assert t._reusable(self._old(self.CFG), self._segs(), tmp_path, cfg) == {}

    def test_文本变了不可复用(self, tmp_path):
        (tmp_path / "seg-01.wav").write_bytes(b"x")
        segs = [t.Segment(1, "1", "改过的正文")]
        assert t._reusable(self._old(self.CFG), segs, tmp_path, self.CFG) == {}

    def test_wav不在盘不可复用(self, tmp_path):
        assert t._reusable(self._old(self.CFG), self._segs(), tmp_path, self.CFG) == {}


class TestTitleDurationsFromConfig:
    """歌名实测时长进配置（2026-08-16 审计 2-7）。

    tts.py 曾把五首罪恶王冠歌名 + seg7 实测值硬编码成 _TITLE_DURS——
    换番要改代码、换音色数字过期，都违反「机制进代码、内容进配置」。
    现在值在 voice.json 的 titles 里：数字 = 实测秒数，null = 未实测。
    """

    def _cfg(self, tmp_path, monkeypatch, titles):
        p = tmp_path / "voice.json"
        p.write_text(json.dumps({"titles": titles}, ensure_ascii=False),
                     encoding="utf-8")
        monkeypatch.setattr(t, "CONFIG", p)

    def test_只取数字值_null和注释不算(self, tmp_path, monkeypatch):
        self._cfg(tmp_path, monkeypatch,
                  {"_note": "说明", "歌名甲": 1.5, "歌名乙": None})
        assert t._title_durs() == {"歌名甲": 1.5}

    def test_实测时长替代字数估算(self, tmp_path, monkeypatch):
        # 8 字句含 3 字歌名：总时长 = (8-3) 字按 cpm + 歌名实测 1.5s
        self._cfg(tmp_path, monkeypatch, {"歌名乙": 1.5})
        want = (8 - 3 + 1.5 * t.CPM / 60) / t.CPM * 60
        assert t.expected_duration("先听歌名乙再说话") == pytest.approx(want)

    def test_未实测按cpm估(self, tmp_path, monkeypatch):
        # null = 未实测 → 该歌名按普通字数走 cpm（会高估英日歌名，run() 会 WARN）
        self._cfg(tmp_path, monkeypatch, {"歌名乙": None})
        assert t.expected_duration("先听歌名乙再说话") == pytest.approx(8 / t.CPM * 60)

    def test_未实测歌名能被挑出来提醒(self, tmp_path, monkeypatch):
        self._cfg(tmp_path, monkeypatch,
                  {"_note": "说明", "歌名甲": 1.5, "歌名乙": None})
        assert t._unmeasured_titles(["先听歌名乙再说话", "没有歌名"]) == ["歌名乙"]

    def test_实测过的不再提醒(self, tmp_path, monkeypatch):
        self._cfg(tmp_path, monkeypatch, {"歌名甲": 1.5})
        assert t._unmeasured_titles(["先听歌名甲再说话"]) == []


class TestParseScriptBlocks:
    """parse_script 按块切、`配音：` 可在块内任意位置（2026-08-16 审计 2-19）。

    旧正则要求「配音：」紧跟段落标题——中间夹一个 `画面：` 块的段被静默跳过、
    后续段序号整体前移，只能靠 clips 的段数对账兜住，且报错文案
    （「稿件改过就要重跑 pipeline.tts」）指错方向。现在与 clips/check_script 同口径。
    """

    def test_画面块夹在标题与配音之间也能解析(self, tmp_path):
        # 旧实现在这份稿上只解析出 1 段（第二段），第一段被静默吞掉
        f = tmp_path / "02-script.md"
        f.write_text(
            "## 段落 1\n\n画面：\n  查询: 某台词\n  集: S01E01\n\n配音：第一段。\n\n"
            "## 段落 2\n\n配音：第二段。\n", encoding="utf-8")
        segs = t.parse_script(f)
        assert [s.index for s in segs] == [1, 2]
        assert [s.text for s in segs] == ["第一段。", "第二段。"]

    def test_块内没有配音行仍然跳过(self, tmp_path):
        # 纯画面说明块（无配音）不是口播段——与 clips.parse_shots 同语义
        f = tmp_path / "02-script.md"
        f.write_text("## 段落 1\n\n配音：第一段。\n\n## 附录\n\n画面：\n  查询: x\n",
                     encoding="utf-8")
        assert [s.text for s in t.parse_script(f)] == ["第一段。"]


class TestExciseOnlyRefTitles:
    """歌名豁免只挖 ref 侧出现的歌名（2026-08-16 审计 2-18）。

    hyp 侧按长度窗口挖变体，窗口若对准全部歌名，正文里无关的英文词
    （"coding" 长 6，落在 エウテルペ(5)±1 窗内）会被误挖——ref 保留、
    hyp 被挖，CER 凭空虚高，误杀重试。方向是误杀不是漏放。
    """

    def test_没有歌名的句子_英文词不再被误挖(self, monkeypatch):
        monkeypatch.setattr(t, "_titles", lambda: ["エウテルペ", "My Dearest"])
        ref = "他用 coding 写了脚本"
        _, err = t.cer(ref, ref)
        assert err == 0.0            # 旧实现：hyp 侧 coding 被挖、ref 保留 → 虚高

    def test_同句出现的歌名变体仍被豁免(self, monkeypatch):
        monkeypatch.setattr(t, "_titles", lambda: ["エウテルペ"])
        ref = "第一首是エウテルペ，旋律还在"
        _, err = t.cer(ref, "第一首是エウテルペ，旋律还在")
        assert err == 0.0

    def test_挖除窗口收窄后中文照常比对(self, monkeypatch):
        monkeypatch.setattr(t, "_titles", lambda: ["My Dearest"])
        edits, err = t.cer("八幡自爆", "八幡自保")   # 无歌名句，行为与从前一致
        assert (edits, err) == (1, 0.25)


class TestLoadConfig:
    """voice.json 前置校验（2026-08-18 复盘②）：坏 JSON / 缺必要键在加载处
    当场报，不许流到 Engine 构造或 _voice_fingerprint 才裸 KeyError。"""

    GOOD = {"engine": "qwen3_tts", "model": "mlx-community/M",
            "ref_audio": "data/voice/reference/seg6.wav"}

    def test_合法配置原样返回(self, tmp_path):
        p = tmp_path / "voice.json"
        p.write_text(json.dumps(self.GOOD), encoding="utf-8")
        assert t.load_config(p)["engine"] == "qwen3_tts"

    def test_缺文件(self, tmp_path):
        with pytest.raises(SystemExit, match="缺少"):
            t.load_config(tmp_path / "voice.json")

    def test_坏JSON不裸抛(self, tmp_path):
        p = tmp_path / "voice.json"
        p.write_text("{ 不是 json", encoding="utf-8")
        with pytest.raises(SystemExit, match="合法 JSON"):
            t.load_config(p)

    def test_缺必要键逐个报出(self, tmp_path):
        p = tmp_path / "voice.json"
        p.write_text(json.dumps({"engine": "qwen3_tts"}), encoding="utf-8")
        with pytest.raises(SystemExit, match="model"):
            t.load_config(p)

    def test_空串值也算缺(self, tmp_path):
        # 写成 "" 不是「填了」——Engine 会拿空串去拼路径，报错离病根更远
        p = tmp_path / "voice.json"
        p.write_text(json.dumps({**self.GOOD, "ref_audio": ""}), encoding="utf-8")
        with pytest.raises(SystemExit, match="ref_audio"):
            t.load_config(p)


class TestStaleDownstream:
    """级联校验（2026-08-18 复盘①）：局部重跑改了段时长，下游 04-clips*.json
    要在产生的这一刻被指出来，不许攒到渲染时才炸。"""

    AUDIO = [{"index": 1, "duration": 6.0}]

    def _clips(self, episode, name, clip_durs):
        (episode / name).write_text(json.dumps({"segments": [
            {"index": 1, "status": "ok",
             "clips": [{"dur": d} for d in clip_durs]}]}), encoding="utf-8")

    def test_下游不存在时安静(self, tmp_path):
        assert t._stale_downstream(tmp_path, self.AUDIO) == []

    def test_下游仍对齐时安静(self, tmp_path):
        self._clips(tmp_path, "04-clips.json", [3.0, 3.0])
        assert t._stale_downstream(tmp_path, self.AUDIO) == []

    def test_下游漂移被点名(self, tmp_path):
        self._clips(tmp_path, "04-clips.json", [3.0, 2.0])   # Σ5.0 vs 配音 6.0
        out = t._stale_downstream(tmp_path, self.AUDIO)
        assert len(out) == 1 and "04-clips.json" in out[0] and "段1" in out[0]

    def test_approved同样查(self, tmp_path):
        # approved 是渲染真正吃的那份，它脏比 04-clips.json 脏更危险
        self._clips(tmp_path, "04-clips.approved.json", [8.0])
        out = t._stale_downstream(tmp_path, self.AUDIO)
        assert len(out) == 1 and "approved" in out[0]


class TestReusable:
    """段级复用（2026-09-02 须贺期）：readings 改动只重做「合成文本变了」的段。

    此前 _reusable 按 readings 全表指纹一刀切，改一个词九段全废——WORKFLOW
    承诺的「自动重做受影响的段」从未实现。改法：合成时把每段的 speakable
    存进 manifest，复用时段级比对。段级比对还覆盖全表指纹漏检的键序变化
    （指纹 sort_keys 对顺序不敏感，而 str.replace 按插入序生效）。
    """

    def _cfg(self, readings):
        return {"engine": "eng", "model": "m", "ref_audio": "ref.wav",
                "readings": readings}

    def _mk(self, tmp_path, segs):
        """造旧 manifest + 盘上 wav。segs: [(text, speakable)]，speakable=None 表示旧 manifest 没存。

        逻辑版本与注入表指纹按现行值填——本类测的是 readings/speakable 的重做规则，
        这两项保持一致才不至于把每个用例都变成「逻辑版本不符」（那另有专门的用例）。
        """
        old = {"engine": "eng", "model": "m", "ref_audio": "ref.wav",
               "readings": "旧指纹",
               "synth_logic": t.SYNTH_LOGIC_VERSION,
               "injections": t._voice_fingerprint(self._cfg({}))["injections"],
               "segments": []}
        for i, (text, sp) in enumerate(segs, 1):
            (tmp_path / f"seg-{i:02d}.wav").write_bytes(b"x")
            d = {"index": i, "label": str(i), "text": text,
                 "file": f"seg-{i:02d}.wav", "duration": 1.0,
                 "cer": 0.0, "attempts": 1}
            if sp is not None:
                d["speakable"] = sp
            old["segments"].append(d)
        return old

    def test_改读音只重做受影响段(self, tmp_path, monkeypatch):
        # 旧表只有 私奔→丝奔；新表加了 世界→试介。段 2 合成文本变了，段 1 没变。
        monkeypatch.setattr(t, "_injections", lambda: {})
        monkeypatch.setattr(t, "_readings",
                            lambda: {"私奔": "丝奔", "世界": "试介"})
        old = self._mk(tmp_path, [("他们私奔了", "他们丝奔了"),
                                  ("一个世界本来", "一个世界本来")])
        segs = [t.Segment(1, "1", "他们私奔了"), t.Segment(2, "2", "一个世界本来")]
        done = t._reusable(old, segs, tmp_path,
                           self._cfg({"私奔": "丝奔", "世界": "试介"}))
        assert list(done) == [1]

    def test_加无关读音全部复用(self, tmp_path, monkeypatch):
        monkeypatch.setattr(t, "_injections", lambda: {})
        monkeypatch.setattr(t, "_readings", lambda: {"喰种": "餐种"})
        old = self._mk(tmp_path, [("他们私奔了", "他们私奔了")])
        segs = [t.Segment(1, "1", "他们私奔了")]
        done = t._reusable(old, segs, tmp_path, self._cfg({"喰种": "餐种"}))
        assert list(done) == [1]

    def test_键序变化能检出_指纹检不出的变异(self, tmp_path, monkeypatch):
        # 同一组词条只调插入序：全表指纹 sort_keys 不变（旧行为静默复用），
        # 但 str.replace 按序生效，合成文本实际变了——段级比对必须抓住。
        monkeypatch.setattr(t, "_readings",
                            lambda: {"私奔到": "远奔", "私奔": "丝奔"})
        old = self._mk(tmp_path, [("他们私奔到东京", "他们丝奔到东京")])  # 旧序：私奔先替
        segs = [t.Segment(1, "1", "他们私奔到东京")]
        cfg = self._cfg({"私奔到": "远奔", "私奔": "丝奔"})
        assert t._voice_fingerprint(cfg)["readings"] == t._voice_fingerprint(
            self._cfg({"私奔": "丝奔", "私奔到": "远奔"}))["readings"]  # 前提：指纹确实对序不敏感
        assert t._reusable(old, segs, tmp_path, cfg) == {}

    def test_旧manifest无speakable_指纹没变才复用(self, tmp_path, monkeypatch):
        monkeypatch.setattr(t, "_injections", lambda: {})
        monkeypatch.setattr(t, "_readings", lambda: {"私奔": "丝奔"})
        cfg = self._cfg({"私奔": "丝奔"})
        segs = [t.Segment(1, "1", "他们私奔了")]
        old = self._mk(tmp_path, [("他们私奔了", None)])                 # 无 speakable
        old["readings"] = t._voice_fingerprint(cfg)["readings"]         # 指纹一致
        assert list(t._reusable(old, segs, tmp_path, cfg)) == [1]
        old["readings"] = "别的指纹"
        assert t._reusable(old, segs, tmp_path, cfg) == {}              # 退回旧行为

    def test_音色变了仍全量重做(self, tmp_path, monkeypatch):
        monkeypatch.setattr(t, "_readings", lambda: {})
        old = self._mk(tmp_path, [("他们私奔了", "他们私奔了")])
        old["engine"] = "旧引擎"
        segs = [t.Segment(1, "1", "他们私奔了")]
        assert t._reusable(old, segs, tmp_path, self._cfg({})) == {}

    def test_逻辑版本陈旧不阻止复用_但版本原样带回来(self, tmp_path):
        """陈旧段照旧复用（不替人花钱），但版本号必须原样带回来——它去哪儿都得可见。

        2026-09-13 改判：判据管「不能复用」，重做由人点名（--redo/--force）。
        带回来的版本是运行结尾报账、也是本段该不该 `--redo` 的唯一依据。
        """
        cfg = self._cfg({})
        text = "正文"
        old = self._mk(tmp_path, [(text, t.speakable(text))])
        old["readings"] = t._voice_fingerprint(cfg)["readings"]
        segs = [t.Segment(1, "1", text)]
        # ① 旧 manifest 根本没记版本（2026-09-13 之前）→ 未知也复用，记为 None
        done = t._reusable(old, segs, tmp_path, cfg)
        assert list(done) == [1] and done[1].synth_logic is None
        # ② 记了旧版本 → 照样复用，版本原样带回来
        old["segments"][0]["synth_logic"] = t.SYNTH_LOGIC_VERSION - 1
        done = t._reusable(old, segs, tmp_path, cfg)
        assert list(done) == [1]
        assert done[1].synth_logic == t.SYNTH_LOGIC_VERSION - 1

    def test_注入表变了_无speakable的旧manifest也重做(self, tmp_path):
        """注入表是合成文本的输入之一。带 speakable 的 manifest 靠段级比对兜住，
        2026-08-16 之前的老 manifest 没有那个字段，只能靠指纹；指纹漏了这张表，
        它们会静默复用旧读音（2026-09-13 补）。
        """
        cfg = self._cfg({})
        segs = [t.Segment(1, "1", "同一次两千人海选")]
        old = self._mk(tmp_path, [("同一次两千人海选", None)])       # 无 speakable
        old["readings"] = t._voice_fingerprint(cfg)["readings"]
        assert list(t._reusable(old, segs, tmp_path, cfg)) == [1], "前提：指纹全对时可复用"
        changed = {**cfg, "pinyin_injections": {"同一次": "tong2yi1ci4"}}
        assert t._reusable(old, segs, tmp_path, changed) == {}, "只改注入表也必须重做"

    def test_合成的take带speakable(self, tmp_path, monkeypatch):
        """speakable 必须落进 Take——漏了它，段级比对静默退化成旧的全表指纹。"""
        text = "他们私奔了"
        monkeypatch.setattr(t, "_injections", lambda: {})
        monkeypatch.setattr(t, "_readings", lambda: {"私奔": "丝奔"})
        monkeypatch.setattr(t, "transcribe", lambda _p: text)
        want = t.expected_duration(text)
        monkeypatch.setattr(t, "probe_duration", lambda _p: want)

        class E:
            kind = "qwen3_tts"
            cfg = {"emotions": {"平静叙述": {"emo_vector": None, "emo_alpha": 1.0}},
                   "speed": {"慢": 0.92, "中": 1.0, "快": 1.08}}
            def synthesize(self, _text, dest, attempt, seed=0, emo_params=None):
                with wave.open(str(dest), "wb") as w:
                    w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
                    w.writeframes(struct.pack("<4000h", *([3000] * 4000)))

        take = t._render_one(E(), t.Segment(1, "1", text), tmp_path / "seg.wav")
        assert take.speakable == "他们丝奔了"

    def test_比对按产出方引擎渲染_非默认引擎不误判(self, tmp_path):
        """红队 R2：复用比对曾固定用默认 qwen3_tts 语法重渲 speakable——indextts2
        期的旧产物（拼音直注是大写数字调 SHI4JIE4）永远失配，于是每次重跑都把
        含直注的段误判「文本变了」而全量重配（WORKFLOW 红线要防的事故形态）。
        变异：把比对改回 speakable(take.text) 默认引擎 → 本用例红。"""
        text = "世界"
        cfg = {**self._cfg({}), "engine": "indextts2"}
        old = self._mk(tmp_path, [(text, t.speakable(text, "indextts2"))])
        old["engine"] = "indextts2"
        segs = [t.Segment(1, "1", text)]
        assert list(t._reusable(old, segs, tmp_path, cfg)) == [1]


class TestSegmentSeedsInReuse:
    """钉种子必须进段级复用判据（2026-09-13）。

    此前 `segment_seeds` 完全没参与比对：配置里给某段钉了/换了种子，同文本同读音
    的旧 wav 会被静默复用——「改了种子却什么也没发生」。与 `synth_logic` 当初的
    毛病同一类：配置里写了，运行时不生效。
    """

    TEXT = "第一句。第二句。"

    def _cfg(self, seeds=None):
        return {"engine": "eng", "model": "m", "ref_audio": "ref.wav",
                "readings": {}, "segment_seeds": seeds or {}}

    def _old(self, tmp_path, text="正文", label="1", pins=None, index=1):
        name = f"seg-{index:02d}.wav"
        (tmp_path / name).write_bytes(b"x")
        row = {"index": index, "label": label, "text": text, "file": name,
               "duration": 1.0, "cer": 0.0, "attempts": 1,
               "speakable": t.speakable(text), "synth_logic": t.SYNTH_LOGIC_VERSION}
        if pins is not None:
            row["seed_pins"] = pins
        return {"engine": "eng", "model": "m", "ref_audio": "ref.wav",
                "readings": t._voice_fingerprint(self._cfg())["readings"],
                "segments": [row]}

    def test_给该段钉了种子就必须重做(self, tmp_path):
        segs = [t.Segment(1, "1", "正文")]
        old = self._old(tmp_path)                       # 没钉时产的
        assert list(t._reusable(old, segs, tmp_path, self._cfg())) == [1]
        assert t._reusable(old, segs, tmp_path, self._cfg({"1": 2028})) == {}

    def test_钉的种子改了也必须重做(self, tmp_path):
        segs = [t.Segment(1, "1", "正文")]
        old = self._old(tmp_path, pins=[2028])          # 钉 2028 时产的
        assert list(t._reusable(old, segs, tmp_path, self._cfg({"1": 2028}))) == [1]
        assert t._reusable(old, segs, tmp_path, self._cfg({"1": 99})) == {}
        assert t._reusable(old, segs, tmp_path, self._cfg()) == {}, "撤了钉也要重做"

    def test_旧manifest没记seed_pins_没钉可复用_钉了则重做(self, tmp_path):
        """没记录时按「当时没钉」算——现在也没钉就照旧复用，现在钉了才重做。"""
        segs = [t.Segment(1, "1", "正文")]
        old = self._old(tmp_path, pins=None)
        assert list(t._reusable(old, segs, tmp_path, self._cfg())) == [1]
        assert t._reusable(old, segs, tmp_path, self._cfg({"1": 2028})) == {}

    def test_逐句段的句级老键也进判据(self, tmp_path):
        """兼容键 `1.2` 同样要算：它改的是第 2 句的种子。"""
        seg = t.Segment(1, "1", self.TEXT)
        old = self._old(tmp_path, text=self.TEXT, pins=[None, 37])
        assert list(t._reusable(old, [seg], tmp_path, self._cfg({"1.2": 37}))) == [1]
        assert t._reusable(old, [seg], tmp_path, self._cfg({"1.2": 38})) == {}
        assert t._reusable(old, [seg], tmp_path, self._cfg({"1": 2028})) == {}

    def test_只改其他段的种子不影响本段(self, tmp_path):
        segs = [t.Segment(1, "1", "正文"), t.Segment(2, "2", "另一段")]
        old = self._old(tmp_path)
        old["segments"].append({**old["segments"][0], "index": 2, "label": "2",
                                "text": "另一段", "file": "seg-02.wav",
                                "speakable": t.speakable("另一段")})
        (tmp_path / "seg-02.wav").write_bytes(b"x")
        done = t._reusable(old, segs, tmp_path, self._cfg({"2": 500}))
        assert list(done) == [1], "重做的只能是被改种子的那段"


class TestRedoScope:
    """`--redo` 的语义（2026-09-13）：点名段必做，其余段原样保留。

    这是「重跑只做人类点名的段落」的入口；判据负责管「不能复用」，花钱重做
    由人点名。`stale` 关键字展开成会被复用且版本陈旧的段。
    """

    def _segs(self, n=3):
        return [t.Segment(i, str(i), "正文") for i in range(1, n + 1)]

    def _done(self, *rows):
        return {i: t.Take(i, str(i), "正文", f"seg-{i:02d}.wav", 1.0, 0.0, 1, synth_logic=v)
                for i, v in rows}

    def test_点名段从可复用里剔除_其余保留(self):
        done = self._done((1, t.SYNTH_LOGIC_VERSION), (2, t.SYNTH_LOGIC_VERSION),
                          (3, t.SYNTH_LOGIC_VERSION))
        named = t._apply_redo(done, self._segs(), ["2"])
        assert [s.label for s in named] == ["2"]
        assert sorted(done) == [1, 3], "没点名的段必须原样留着"

    def test_stale展开成全部陈旧段(self):
        done = self._done((1, t.SYNTH_LOGIC_VERSION), (2, 2), (3, None))
        named = t._apply_redo(done, self._segs(), ["stale"])
        assert [s.label for s in named] == ["2", "3"], "None（无记录）也算陈旧"
        assert sorted(done) == [1]

    def test_stale空集不静默空转(self):
        done = self._done((1, t.SYNTH_LOGIC_VERSION))
        with pytest.raises(SystemExit):
            t._apply_redo(done, self._segs(1), ["stale"])

    def test_打错的段号直接报错(self):
        with pytest.raises(SystemExit) as e:
            t._apply_redo({}, self._segs(3), ["4"])
        assert "4" in str(e.value), "打错段号不能变成静默漏做"

    def test_force与redo互斥(self, tmp_path):
        """一个全量、一个只做点名的：同时给就是两个意思，不能默默选一个。

        （这条拦在任何 I/O 之前，所以不必真箧一期。）
        """
        with pytest.raises(SystemExit) as e:
            t.run(tmp_path / "nope", force=True, redo=["1"])
        assert "互斥" in str(e.value)


class TestStaleCensusReport:
    """混血报账必须**逐段点名**（2026-09-13）：陈旧不拦复用，可见性就是全部防护。"""

    def _take(self, label, version):
        return t.Take(int(label), label, "正文", f"seg-{label}.wav", 1.0, 0.0, 1,
                      synth_logic=version)

    def test_旧逻辑段必须逐段点名打出来(self, capsys):
        n = t._report_stale([self._take("1", t.SYNTH_LOGIC_VERSION),
                             self._take("11", t.SYNTH_LOGIC_VERSION - 1),
                             self._take("12", None)])
        err = capsys.readouterr().err
        assert n == 2, "无记录的（None）也算陈旧"
        assert "11" in err and "12" in err
        assert "2/3" in err and "--redo" in err and "--force" in err

    def test_全部新版就不则声(self, capsys):
        assert t._report_stale([self._take("1", t.SYNTH_LOGIC_VERSION)]) == 0
        assert capsys.readouterr().err == ""


class TestSeedBaseDrift:
    """全局 seed_offset 变了：旧音频仍可用，但必须看得见、且只由人点名重做。

    2026-09-13：此前复用判据只比 `segment_seeds`，于是把基准从 7 改成别的
    是「改了没生效」——旧音频原地复用，没有任何一处会说话。现在每段记下
    产出时的基准（`Take.seed_base`），对不上就报账；**报账不等于重做**：
    判据不替人花钱，重做走 `--redo` / `--redo stale`（后者现在也收漂移段）。
    """

    def _take(self, label, base):
        return t.Take(int(label), label, "正文", f"seg-{label}.wav", 1.0, 0.0, 1,
                      synth_logic=t.SYNTH_LOGIC_VERSION, seed_base=base)

    def test_基准变了逐段报账但本次不重做(self, capsys):
        n = t._report_seed_drift([self._take("1", 7), self._take("2", 9)],
                                 {"seed_offset": 9, "segment_seeds": {}})
        err = capsys.readouterr().err
        assert n == 1 and "1/2" in err
        assert "seed_offset=7" in err and "--redo stale" in err and "--force" in err

    def test_旧manifest没记基准就不报(self, capsys):
        """不知道就不说：拿 None 当真值会把所有旧段刷成漂移，告警立刻没人看。"""
        assert t._report_seed_drift([self._take("1", None)], {"seed_offset": 9}) == 0
        assert capsys.readouterr().err == ""

    def test_钉了种子的段与基准无关(self, capsys):
        """钉值是人给这一段的指定，产出与全局基准无关，别拿基准报它。"""
        n = t._report_seed_drift([self._take("1", 7)],
                                 {"seed_offset": 9, "segment_seeds": {"1": 2028}})
        assert n == 0 and capsys.readouterr().err == ""

    def test_redo_stale也收基准漂移段(self):
        """点名通道要认这笔账，否则「看得见」之后还是只能靠手打段号。"""
        segs = [t.Segment(i, str(i), "正文") for i in range(1, 4)]
        done = {1: self._take("1", 7), 2: self._take("2", 9), 3: self._take("3", 7)}
        named = t._apply_redo(done, segs, ["stale"],
                              {"seed_offset": 9, "segment_seeds": {}})
        assert [s.label for s in named] == ["1", "3"], "漂移段要一并收进来"
        assert sorted(done) == [2], "没漂移的段必须原样留着"


class TestReuseLedgerWiring:
    """两笔报账要**接在 run() 上**，不是写完函数等人调。

    2026-09-13 变异检验实录：把 `_report_stale(takes)` 从 run() 里删掉，
    全套一条都不红——「判据写了没接线」在本项目已经复发过一次（synth_logic
    当初就是这样：写进 manifest 但从来没人读），所以这里走**真 run()**：
    全段可复用 → 不载模型、不出声，只验证结尾真的把两笔账打出来。
    """

    def _cfg(self, tmp_path, seed_offset):
        p = tmp_path / "voice.json"
        p.write_text(json.dumps({
            "engine": "qwen3_tts", "model": "m", "ref_audio": "r.wav",
            "seed_offset": seed_offset, "segment_seeds": {},
        }), encoding="utf-8")
        return p

    def _episode(self, tmp_path, cfg, *, synth_logic, seed_base):
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        text = "第一段。"
        (ep / "02-script.md").write_text(f"## 段落 1\n\n配音：{text}\n", encoding="utf-8")
        (ep / "03-audio" / "seg-01.wav").write_bytes(b"RIFF fake")
        (ep / "03-audio" / "manifest.json").write_text(json.dumps({
            **t._voice_fingerprint(cfg),
            "segments": [{
                "index": 1, "label": "1", "text": text, "file": "seg-01.wav",
                "duration": 2.0, "cer": 0.0, "attempts": 1,
                "speakable": t.speakable(text),
                "synth_logic": synth_logic, "seed_base": seed_base,
            }],
        }, ensure_ascii=False), encoding="utf-8")
        return ep

    def _run(self, tmp_path, monkeypatch, **kw):
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        cfgp = self._cfg(tmp_path, kw.pop("seed_offset"))
        cfg = json.loads(cfgp.read_text(encoding="utf-8"))
        ep = self._episode(tmp_path, cfg, **kw)
        monkeypatch.setattr(t, "Engine", lambda *a, **k: pytest.fail(
            "全段可复用时不该载入模型"))
        t.run(ep, cfg_path=cfgp)

    def test_基准漂移在run结尾报账(self, tmp_path, monkeypatch, capsys):
        self._run(tmp_path, monkeypatch, seed_offset=9,
                  synth_logic=t.SYNTH_LOGIC_VERSION, seed_base=7)
        err = capsys.readouterr().err
        assert "seed_offset=7" in err and "--redo stale" in err

    def test_旧合成逻辑在run结尾报账(self, tmp_path, monkeypatch, capsys):
        self._run(tmp_path, monkeypatch, seed_offset=9,
                  synth_logic=t.SYNTH_LOGIC_VERSION - 1, seed_base=9)
        assert "旧合成逻辑" in capsys.readouterr().err


class TestTrimSilence:
    """结尾机械声检测只对 IndexTTS 开（2026-09-05 审计 P2-5）：

    _tail_artifact 认的是 BigVGAN 对停止符的渲染产物；Qwen3-TTS 无此成因
    （Qwen3 时代 80 句产物零触发），check_tail=False 时尾部必须原样保留。
    """

    def _wav(self, tmp_path):
        """0.5s 有声 + 0.1s 谷 + 0.1s 复起——正是 _tail_artifact 要认的形状。"""
        sr = 16000
        a = ([10000] * int(sr * 0.5) + [0] * int(sr * 0.1)
             + [5000] * int(sr * 0.1))
        p = tmp_path / "x.wav"
        with wave.open(str(p), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(struct.pack(f"<{len(a)}h", *a))
        return p, sr, len(a)

    def test_indextts尾巴会被裁掉(self, tmp_path):
        p, sr, n = self._wav(tmp_path)
        t._trim_silence(p, check_tail=True)
        with wave.open(str(p)) as w:
            assert w.getnframes() < int(sr * 0.6)      # 谷后的复起被裁

    def test_qwen3路径不跑尾巴检测(self, tmp_path):
        p, sr, n = self._wav(tmp_path)
        t._trim_silence(p, check_tail=False)
        with wave.open(str(p)) as w:
            assert w.getnframes() == n                 # 尾部原样保留

    def test_帧rms裁掉icl首尾近静音与单点微毛刺(self, tmp_path):
        """回归测试（2026-11-23）：ICL 首尾常见 0.7–0.9s 的 -64 dB 近静音，
        夹杂 -53 dB（> 1e-3）单点微毛刺会骗过旧版单采样阈值；25ms 帧 RMS 必须裁干净并留 30ms 气口。
        """
        sr = 24000
        lead = [18] * int(sr * 0.80)          # ~-65 dB 底噪
        lead[int(sr * 0.02)] = 75             # -53 dB 单点毛刺（旧版 abs(x)>32 会被骗）
        speech = [6000] * int(sr * 1.00)      # ~-15 dB 正常人声
        trail = [18] * int(sr * 0.60)
        trail[-int(sr * 0.02)] = -75          # 尾部同样放一颗 -53 dB 毛刺
        a = lead + speech + trail
        p = tmp_path / "icl_dead_air.wav"
        with wave.open(str(p), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(struct.pack(f"<{len(a)}h", *a))

        t._trim_silence(p, check_tail=False)
        with wave.open(str(p)) as w:
            dur = w.getnframes() / sr
        # 1.00s 人声 + 首尾各 0.03s 气口（±一个 hop 0.01s + 窗宽余量），绝不能保留 2.40s 原长
        assert 1.04 <= dur <= 1.12, f"期望裁至 ~1.06s，实际 {dur:.3f}s"

    def test_全静音文件不崩不裁空(self, tmp_path):
        sr = 24000
        a = [10] * int(sr * 0.5)
        p = tmp_path / "quiet.wav"
        with wave.open(str(p), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(struct.pack(f"<{len(a)}h", *a))
        t._trim_silence(p, check_tail=False)
        with wave.open(str(p)) as w:
            assert w.getnframes() == len(a)

    def test_停顿标定与总呼吸一致(self):
        """demo_B 盲听拍板口径：首尾 30ms×2 + SENT_GAP 0.46 = 0.52s；段间 +0.72 = 0.78s。"""
        assert t.SENT_GAP == pytest.approx(0.46)
        assert t.TRIM_PAD_S == pytest.approx(0.030)
        assert t.TRIM_RMS_DB == pytest.approx(-45.0)
        assert t.SENT_GAP + 2 * t.TRIM_PAD_S == pytest.approx(0.52)
        assert t._para_gap() + 2 * t.TRIM_PAD_S == pytest.approx(0.78)


# ---------------------------------------------------------------------------
# v2 情绪/语速协议、拼音注入留痕、评审打点（架构设计三.2/三.3，2026-09-11）
# ---------------------------------------------------------------------------


class _FakeEngine:
    """满足 Engine 契约的最小替身：kind + cfg + synthesize。"""

    kind = "qwen3_tts"
    cfg = {
        "emotions": {
            "平静叙述": {"emo_vector": None, "emo_alpha": 1.0},
            "低沉克制": {"emo_text": "低沉克制", "emo_alpha": 0.8},
        },
        "speed": {"慢": 0.92, "中": 1.0, "快": 1.08},
    }

    def __init__(self):
        self.seen: list[tuple] = []

    def synthesize(self, text, dest, attempt, seed=0, emo_params=None):
        self.seen.append((text, emo_params))
        with wave.open(str(dest), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
            w.writeframes(struct.pack("<4000h", *([3000] * 4000)))


V2_SCRIPT = """## 段落 1

配音：第一段口播。

情绪: 低沉克制
语速: 慢

画面：
  查询: x

## 段落 2

配音：第二段口播。

画面：
  查询: y
"""


class TestV2EmotionSpeedProtocol:
    def test_解析可选字段(self, tmp_path):
        """情绪/语速是可选的：写了就读出来，没写就是 None。"""
        f = tmp_path / "02-script.md"
        f.write_text(V2_SCRIPT, encoding="utf-8")
        assert [(s.label, s.emotion, s.speed) for s in t.parse_script(f)] == [
            ("1", "低沉克制", "慢"),
            ("2", None, None),
        ]

    def test_v1稿件零迁移(self, tmp_path):
        """不带新字段的 v1 稿件必须解析成功且两字段为 None（落默认值，行为不变）。"""
        body = "\n".join(
            f"## 段落 {i}\n\n配音：第{i}段。\n\n画面：\n  查询: q{i}\n" for i in range(1, 4)
        )
        f = tmp_path / "02-script.md"
        f.write_text(body, encoding="utf-8")
        segs = t.parse_script(f)
        assert len(segs) == 3
        assert all(s.emotion is None and s.speed is None for s in segs)

    def test_情绪默认落平静叙述(self):
        cfg = {"emotions": {"平静叙述": {"emo_alpha": 1.0}}}
        assert t.resolve_emotion(cfg, None) == ("平静叙述", {"emo_alpha": 1.0})

    def test_表外情绪报错不静默回退(self):
        """静默回退会造出「写了但没生效」的安慰剂——而防这个正是它进 manifest 的目的。"""
        cfg = {"emotions": {"平静叙述": {}}}
        with pytest.raises(SystemExit, match="受控词表"):
            t.resolve_emotion(cfg, "悲愤交加")

    def test_语速系数映射(self):
        cfg = {"speed": {"慢": 0.92, "中": 1.0, "快": 1.08}}
        assert t.resolve_speed(cfg, None) == ("中", 1.0)
        assert t.resolve_speed(cfg, "快") == ("快", 1.08)
        with pytest.raises(SystemExit, match="受控词表"):
            t.resolve_speed(cfg, "极快")

    def test_情绪参数下传引擎并落manifest字段(self, tmp_path, monkeypatch):
        """情绪声明必须抵达引擎、并落进 Take——否则 eval 无法回答「声明是否真的改变了声学输出」。"""
        text = "第一段口播。"
        monkeypatch.setattr(t, "transcribe", lambda _p: text)
        monkeypatch.setattr(t, "probe_duration", lambda _p: t.expected_duration(text))
        eng = _FakeEngine()
        take = t._render_one(eng, t.Segment(1, "1", text, "低沉克制", "慢"), tmp_path / "s.wav")
        assert eng.seen[0][1] == {"emo_text": "低沉克制", "emo_alpha": 0.8}, "参数必须下传引擎"
        assert take.emotion == "低沉克制" and take.speed == "慢"

    def test_拼音注入记录落Take(self, tmp_path, monkeypatch):
        """机器做的替换与 readings 表一样需要可审计（架构设计三.2 要点 3）。"""
        text = "世界忽然退远了"
        monkeypatch.setattr(t, "transcribe", lambda _p: text)
        monkeypatch.setattr(t, "probe_duration", lambda _p: t.expected_duration(text))
        monkeypatch.setattr(t, "_injections", lambda: {"世界": "shi4jie4"})
        eng = _FakeEngine()
        take = t._render_one(eng, t.Segment(1, "1", text), tmp_path / "s.wav")
        assert take.g2p_injections == [
            {"from": "世界", "to": "shìjiè", "tone3": "shi4jie4", "hits": 1}
        ]
        assert eng.seen[0][0].startswith("shìjiè"), "喂给引擎的必须是注入后文本"


class TestReviewArg:
    def test_全名与别名(self):
        assert t.parse_review_arg("voice_stability=4,prosody=3") == {
            "voice_stability": 4, "prosody": 3
        }
        assert t.parse_review_arg("voice=4,misread=5") == {
            "voice_stability": 4, "misread": 5
        }

    @pytest.mark.parametrize("raw", [
        "voice=0",      # 低于下界
        "voice=6",      # 高于上界
        "voice=abc",    # 非数字
        "voice",        # 缺 =
        "nope=3",       # 未知维度
        "",             # 空
    ])
    def test_非法输入当场报错(self, raw):
        """打点是人工评审的唯一入口：写错还继续跑，会得到一份「看起来打过点」的空 manifest。"""
        with pytest.raises(SystemExit):
            t.parse_review_arg(raw)

    def test_写入是合并而非覆盖(self, tmp_path):
        """一次只打 03.5 的三项、下次补 05 的两项是正常流程。"""
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        mf = ep / "03-audio" / "manifest.json"
        mf.write_text(json.dumps({"human_review": {"voice_stability": 3}, "segments": []}),
                      encoding="utf-8")
        t.write_review(ep, {"prosody": 4})
        assert json.loads(mf.read_text(encoding="utf-8"))["human_review"] == {
            "voice_stability": 3, "prosody": 4
        }

    def test_没有manifest时报错(self, tmp_path):
        with pytest.raises(SystemExit, match="先跑配音"):
            t.write_review(tmp_path, {"prosody": 4})

    def test_review短路不触发合成(self, tmp_path, monkeypatch):
        """打点发生在听完音频之后，不该重跑合成。"""
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "02-script.md").write_text("## 段落 1\n\n配音：甲。\n", encoding="utf-8")
        (ep / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": []}), encoding="utf-8")

        def _boom(*a, **k):
            raise AssertionError("--review 不该触发合成")

        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        monkeypatch.setattr(t, "Engine", _boom)
        t.run(ep, review={"prosody": 4})
        assert json.loads((ep / "03-audio" / "manifest.json").read_text(encoding="utf-8"))[
            "human_review"
        ] == {"prosody": 4}


class TestConfigOverlay:
    """`_extends` 覆盖层：本地 mlx 与云端 CUDA 各用一份差异配置，共同继承 voice.json。"""

    def test_覆盖层只写差异_其余继承(self, tmp_path):
        base = tmp_path / "base.json"
        base.write_text(json.dumps({
            "engine": "qwen3_tts", "model": "mlx-x", "ref_audio": "a.wav",
            "readings": {"世界": "逝戒"}, "emotions": {"平静叙述": {}},
        }), encoding="utf-8")
        over = tmp_path / "over.json"
        over.write_text(json.dumps({
            "_extends": str(base), "engine": "indextts2", "model": "IndexTeam/IndexTTS-2",
        }), encoding="utf-8")

        cfg = t.load_config(over)
        assert cfg["engine"] == "indextts2" and cfg["model"] == "IndexTeam/IndexTTS-2"
        assert cfg["readings"] == {"世界": "逝戒"}, "未覆盖的字段必须继承，否则两份配置会分叉"
        assert cfg["ref_audio"] == "a.wav"

    def test_extends指向不存在时当场报错(self, tmp_path):
        over = tmp_path / "over.json"
        over.write_text(json.dumps({"_extends": "nope.json", "engine": "x",
                                    "model": "y", "ref_audio": "z"}), encoding="utf-8")
        with pytest.raises(SystemExit, match="_extends"):
            t.load_config(over)

    def test_云端覆盖层切到cuda引擎并继承全部共享表(self, tmp_path, monkeypatch):
        """真实文件检查：云端配置必须切到 qwen3_tts_cuda，且共享表一条不少。

        防的错误：覆盖层写错字段名（比如漏了 readings 就该继承却手写了个空表），
        会让云端用一份残缺的词表跑完整期。

        引擎选型（2026-09-11 定稿）：Qwen3-TTS 的 PyTorch/CUDA 版。
        与本地 mlx 版同版权重 → 音色一致（用户实听确认「相当好，很纯净」）。
        Index 系列已否决：IndexTTS2 非多语种，与本项目英日歌名需求直接冲突。
        """
        import shutil

        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir()
        ex = json.loads((paths.CONFIG / "voice.example.json").read_text(encoding="utf-8"))
        ex["readings"]["M2U"] = "M two U"
        ex["pinyin_injections"]["世界"] = "shi4jie4"
        ex["titles"]["My Dearest"] = 1.44
        (cfg_dir / "voice.json").write_text(json.dumps(ex, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        shutil.copy2(paths.CONFIG / "voice.cloud.json", cfg_dir / "voice.cloud.json")
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)

        base = t.load_config(cfg_dir / "voice.json")
        cloud = t.load_config(cfg_dir / "voice.cloud.json")
        assert cloud["engine"] == "qwen3_tts_cuda"
        # 云端模型在数据盘、不在仓库内，所以用绝对路径；本地配置仍用 HF 仓库名
        assert cloud["model"] == "/root/autodl-tmp/models/Qwen/Qwen3-TTS-12Hz-1.7B-Base"
        assert cloud["readings"] == base["readings"] and cloud["readings"]["M2U"] == "M two U"
        assert cloud["pinyin_injections"] == base["pinyin_injections"]
        assert cloud["emotions"] == base["emotions"]
        assert cloud["speed"] == base["speed"]
        assert cloud["titles"] == base["titles"] and cloud["titles"]["My Dearest"] == 1.44


class TestCascadeArbitration:
    """级联仲裁（架构设计三.5）：主读不过才请仲裁，不是分数融合。

    为什么必须是级联：两个 ASR 的 CER 不可比（S10 同构——不同模型的错误率
    不是同一个量），混合分数等于把两把不同的尺子接起来量。
    """

    def test_同一把尺_判据纯函数(self):
        assert t.readback_passes(0, 0.0) is True
        assert t.readback_passes(2, 0.9) is True, "错字数少于 MIN_EDITS 时放行（短段落保护）"
        assert t.readback_passes(5, 0.9) is False
        assert t.readback_passes(99, 0.1) is True, "CER 达标即放行"

    def test_主读通过时不触发仲裁(self, monkeypatch, tmp_path):
        """主读过了就没有理由再花一次 ASR——仲裁是补漏，不是例行双跑。"""
        text = "他站在那里"
        calls: list = []
        monkeypatch.setattr(t, "transcribe", lambda _p: text)
        monkeypatch.setattr(t, "_asr_backends", lambda: ("primary", "arbiter"))
        monkeypatch.setattr(t.asr, "transcribe_audio",
                            lambda _p, backend=None: (calls.append(backend) or (text, backend)))
        monkeypatch.setattr(t, "probe_duration", lambda _p: t.expected_duration(text))
        take = t._render_one(_FakeEngine(), t.Segment(1, "1", text), tmp_path / "s.wav")
        assert take.asr_arbitrated is False
        assert calls == [], "主读已过就不该请仲裁"

    def test_主读不过_仲裁通过_落痕(self, monkeypatch, tmp_path):
        """这正是升级 ASR 通道的全部意义：主读念飞、仲裁读对。"""
        text = "他站在那里很久没有说话"
        monkeypatch.setattr(t, "transcribe", lambda _p: "完全不同的内容乱码乱码乱码")
        monkeypatch.setattr(t, "_asr_backends", lambda: ("primary", "arbiter"))
        monkeypatch.setattr(t.asr, "transcribe_audio", lambda _p, backend=None: (text, backend))
        monkeypatch.setattr(t, "probe_duration", lambda _p: t.expected_duration(text))
        take = t._render_one(_FakeEngine(), t.Segment(1, "1", text), tmp_path / "s.wav")
        assert take.asr_arbitrated is True
        assert take.cer <= t.MAX_CER

    def test_没有仲裁后端时不假装仲裁(self, monkeypatch, tmp_path):
        """单档可用时，主读不过就直落既有重试/豁免链——不拿同一份裁决再判一次充数。"""
        text = "他站在那里很久没有说话"
        monkeypatch.setattr(t, "transcribe", lambda _p: "乱码乱码乱码乱码乱码")
        monkeypatch.setattr(t, "_asr_backends", lambda: ("primary", None))
        monkeypatch.setattr(t, "probe_duration", lambda _p: t.expected_duration(text))
        take = t._render_one(_FakeEngine(), t.Segment(1, "1", text), tmp_path / "s.wav")
        assert take.qc_skip == "asr-blind", "走既有豁免链，不是新造一条"
        assert take.asr_arbitrated is None

    def test_仲裁后端故障不静默(self, monkeypatch, tmp_path, capsys):
        """仲裁后端挂掉会让「主读不过」直接掉进重试链，不说清楚现象就是「质检莫名变严」。"""
        text = "他站在那里很久没有说话"
        monkeypatch.setattr(t, "transcribe", lambda _p: "乱码乱码乱码乱码乱码")
        monkeypatch.setattr(t, "_asr_backends", lambda: ("primary", "arbiter"))

        def _boom(_p, backend=None):
            raise RuntimeError("funasr 未安装")

        monkeypatch.setattr(t.asr, "transcribe_audio", _boom)
        monkeypatch.setattr(t, "probe_duration", lambda _p: t.expected_duration(text))
        t._render_one(_FakeEngine(), t.Segment(1, "1", text), tmp_path / "s.wav")
        assert "仲裁后端 arbiter 执行失败" in capsys.readouterr().err


    def test_仲裁也不过_继续走重试链(self, monkeypatch, tmp_path):
        """仲裁是补漏，不是免罪符：两档都不过就照旧重试，最终落既有豁免链。

        防的错误：把「请过仲裁」当成通过条件——那会让质检在升级 ASR 通道后
        静默放宽，而放宽的证据（仲裁读对了）根本不存在。
        """
        text = "他站在那里很久没有说话"
        monkeypatch.setattr(t, "transcribe", lambda _p: "乱码乱码乱码乱码乱码")
        monkeypatch.setattr(t, "_asr_backends", lambda: ("primary", "arbiter"))
        monkeypatch.setattr(t.asr, "transcribe_audio",
                            lambda _p, backend=None: ("还是乱码乱码乱码乱码", backend))
        monkeypatch.setattr(t, "probe_duration", lambda _p: t.expected_duration(text))
        take = t._render_one(_FakeEngine(), t.Segment(1, "1", text), tmp_path / "s.wav")
        assert take.qc_skip == "asr-blind", "仲裁也不过 → 走既有豁免链"
        assert take.asr_arbitrated is not True, "没过就不能记成仲裁通过"


class TestQwen3CudaLoader:
    """云端引擎接缝：Qwen3-TTS 的 PyTorch/CUDA 版（2026-09-11 实测通过、定为 v2 引擎）。

    与本地 `qwen3_tts`（mlx）是**同一个模型的两条实现路径**，权重相同所以音色一致。
    """

    def test_必须走x_vector路径(self, monkeypatch, tmp_path):
        """**ADR-0006 的教训**：ICL 路径（传 ref_text）会把参考转录当正文念出来。

        官方 PyTorch 版把 x-vector 做成了显式开关 `x_vector_only_mode`，
        本 loader 必须固定用它、且不传 ref_text（我们的参考干声是日文，也没有可靠转录）。
        """
        captured: dict = {}

        class FakeModel:
            def generate_voice_clone(self, **kw):
                captured.update(kw)
                # 非零数据：synthesize 有「全静音即报错」的守卫，返回 zeros 会撞它
                return ([np.full(2400, 0.1, dtype=np.float32)], 24000)

        class FakeEngine:
            kind = "qwen3_tts_cuda"
            cfg = {"emotions": {"平静叙述": {}}, "speed": {"中": 1.0}}
            model = FakeModel()
            ref_audio = "/nonexistent-ref.wav"
            lang_code = "zh"
            voice_prompt = {"fake": "prompt"}  # 真实现里在 __init__ 预算好
            # 借用真实现：本用例验证的是 Engine.synthesize 的分派与传参，
            # 不是重写一遍 cuda 分支（那测的就是测试自己了）
            _synthesize_cuda = t.Engine._synthesize_cuda

        eng = FakeEngine()
        t.Engine.synthesize(
            eng, "世界忽然退远了", tmp_path / "o.wav", attempt=1, seed=0,
        )
        assert captured["x_vector_only_mode"] is True, "必须是 x-vector 路径"
        assert "ref_text" not in captured, "x-vector 路径不该传 ref_text"
        # 采样率必须由模型返回并被采用，不能写死（不同模型输出率不同）
        import wave as _wave

        with _wave.open(str(tmp_path / "o.wav")) as w:
            assert w.getframerate() == 24000, "写盘的采样率应来自模型返回值"

    def test_loader_读取cuda配置(self, monkeypatch):
        """配置从 voice.cloud.json 的 qwen3_cuda 段读，不在代码里写死。"""
        seen: dict = {}

        class FakeModel:
            @staticmethod
            def from_pretrained(path, **kw):
                seen["path"] = path
                seen.update(kw)
                return object()

        import sys as _sys
        import types as _types

        fake_mod = _types.ModuleType("qwen_tts")
        fake_mod.Qwen3TTSModel = FakeModel
        monkeypatch.setitem(_sys.modules, "qwen_tts", fake_mod)

        monkeypatch.setattr(t, "_flash_attn_usable", lambda: False)
        t._load_qwen3_cuda(
            {"qwen3_cuda": {"device_map": "cuda:0", "dtype": "bfloat16"}}, "/models/x"
        )
        assert seen["path"] == "/models/x"
        assert seen["device_map"] == "cuda:0"
        assert seen["attn_implementation"] == "sdpa"

    def test_loader_高效注意力按硬件与配置选择(self, monkeypatch):
        """无 flash-attn 或 T4 (SM 7.5) 回退 sdpa；L4/A100 (SM >= 8.0) 且可用 flash-attn 用 flash_attention_2；显式配置优先。"""
        import sys as _sys
        import types as _types
        import torch

        seen: list[dict] = []

        class FakeModel:
            @staticmethod
            def from_pretrained(path, **kw):
                seen.append({"path": path, **kw})
                return object()

        fake_mod = _types.ModuleType("qwen_tts")
        fake_mod.Qwen3TTSModel = FakeModel
        monkeypatch.setitem(_sys.modules, "qwen_tts", fake_mod)

        # 1. L4 (SM 8.9) + flash_attn 可用 → flash_attention_2
        monkeypatch.setattr(t, "_flash_attn_usable", lambda: True)
        monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
        monkeypatch.setattr(torch.cuda, "get_device_capability", lambda dev=0: (8, 9))
        t._load_qwen3_cuda({"qwen3_cuda": {"device_map": "cuda:0", "dtype": "bfloat16"}}, "/models/x")

        # 2. T4 (SM 7.5) + flash_attn 可用 → 回退 sdpa（防止 Turing 架构运行崩溃）
        monkeypatch.setattr(torch.cuda, "get_device_capability", lambda dev=0: (7, 5))
        t._load_qwen3_cuda({"qwen3_cuda": {"device_map": "cuda:0", "dtype": "bfloat16"}}, "/models/x")

        # 3. 显式配置 attn_implementation 原样透传（含去空白与 half dtype 别名兼容）
        t._load_qwen3_cuda(
            {"qwen3_cuda": {"device_map": "cuda:0", "dtype": "bfloat16", "attn_implementation": " eager "}},
            "/models/x",
        )
        assert [c["attn_implementation"] for c in seen] == ["flash_attention_2", "sdpa", "eager"]

        monkeypatch.setattr(torch.cuda, "get_device_capability", lambda dev=0: (8, 9))
        t._load_qwen3_cuda(
            {"qwen3_cuda": {"device_map": "cuda:0", "dtype": " fp16 ", "attn_implementation": "auto"}},
            "/models/x",
        )
        t._load_qwen3_cuda(
            {"qwen3_cuda": {"device_map": "cuda:0", "dtype": " half ", "attn_implementation": "auto"}},
            "/models/x",
        )
        assert seen[-2]["dtype"] == torch.float16 and seen[-2]["attn_implementation"] == "flash_attention_2"
        assert seen[-1]["dtype"] == torch.float16 and seen[-1]["attn_implementation"] == "flash_attention_2"

    def test_语言码必须翻成全名(self):
        """云端实测（2026-09-11）：PyTorch 版传 `zh` 直接 ValueError。

        这是单测漏掉、只有真实链路才能抓到的 bug——FakeModel 不校验参数值。
        映射存在的意义：voice.json 的 lang_code 是给 mlx 版用的，两版对同一字段
        的解释不同，不能让配置原样透传。
        """
        assert t.qwen3_language_name("zh") == "chinese"
        assert t.qwen3_language_name("ja") == "japanese"
        assert t.qwen3_language_name("EN") == "english"
        assert t.qwen3_language_name(None) == "auto"

    def test_未知语言码报错不猜(self):
        """猜错语言会静默改变输出（中文旁白按日语念），听感上要整期返工 → 早失败。"""
        with pytest.raises(SystemExit, match="未知语言码"):
            t.qwen3_language_name("xx")

    def test_真实链路传的是全名而非zh(self, monkeypatch, tmp_path):
        """端到端防回退：Engine.synthesize 传给模型的 language 必须是全名。"""
        captured: dict = {}

        class FakeModel:
            def generate_voice_clone(self, **kw):
                captured.update(kw)
                return ([np.full(2400, 0.1, dtype=np.float32)], 24000)

            def create_voice_clone_prompt(self, **kw):
                captured["_prompt_args"] = kw
                return {"fake": "prompt"}

        class FakeEngine:
            kind = "qwen3_tts_cuda"
            cfg = {"emotions": {"平静叙述": {}}, "speed": {"中": 1.0}}
            model = FakeModel()
            ref_audio = "/nonexistent.wav"
            lang_code = "zh"  # ← 配置里就是这个值
            voice_prompt = {"fake": "prompt"}
            _synthesize_cuda = t.Engine._synthesize_cuda

        t.Engine.synthesize(FakeEngine(), "世界", tmp_path / "o.wav", attempt=1, seed=0)
        assert captured["language"] == "chinese", "不能把 zh 原样传给 Qwen3"

    def test_cuda必须设种子(self, monkeypatch, tmp_path):
        """**段内突变事故的防回退测试**（2026-09-11 人耳验收）。

        用户原话：「同一个片段内，不同句子有的时候语气、语速甚至音色都会突变，
        之前本地的 Qwen3 tts 也有这个问题，但是很轻微，这次更加明显了」。

        本地轻微、云端明显的差异就来自这里：mlx 版一直有 `mx.random.seed`，
        云端版最初漏了，默认采样每句随机起步。同一次合成里每句必须用**同一个**
        种子，否则段内韵律逐句漂移。
        """
        import torch

        seen_seeds: list[int] = []
        real_seed = torch.manual_seed

        def spy_seed(s):
            seen_seeds.append(s)
            return real_seed(s)

        monkeypatch.setattr(torch, "manual_seed", spy_seed)

        class FakeModel:
            def generate_voice_clone(self, **kw):
                return ([np.full(2400, 0.1, dtype=np.float32)], 24000)

        class FakeEngine:
            kind = "qwen3_tts_cuda"
            model = FakeModel()
            voice_prompt = {"fake": "prompt"}
            lang_code = "zh"
            _synthesize_cuda = t.Engine._synthesize_cuda

        eng = FakeEngine()
        for text in ("第一句。", "第二句。", "第三句。"):
            eng._synthesize_cuda(text, attempt=1, seed=7)
        assert seen_seeds == [7, 7, 7], f"每句都要用同一 seed，实际 {seen_seeds}"

    def test_cuda必须复用同一个voice_prompt(self, tmp_path):
        """音色一致的根本保证：说话人嵌入只提一次，每句传同一个 prompt。

        每句各自提特征会让段内音色漂移（听感是「同一段里像换了好几个人」）。
        这里断言 prompt 被真的传进 generate_voice_clone，而不是传 ref_audio
        让它每句重算。
        """
        captured: dict = {}

        class FakeModel:
            def generate_voice_clone(self, **kw):
                captured.update(kw)
                return ([np.full(2400, 0.1, dtype=np.float32)], 24000)

        class FakeEngine:
            kind = "qwen3_tts_cuda"
            model = FakeModel()
            voice_prompt = {"cached": True}
            lang_code = "zh"
            _synthesize_cuda = t.Engine._synthesize_cuda

        t.Engine._synthesize_cuda(FakeEngine(), "世界", attempt=1, seed=1)
        assert captured["voice_clone_prompt"] == {"cached": True}, "必须传缓存的 prompt"

    def test_cuda采样参数与mlx同一阶梯(self):
        """D68 + 2026-12-06 黄金三锚与采样甜点盲测（S1 胜出）：云端与本地共用主/子解码阶梯。

        期望值先在实现上核过：
          主解码 SAMPLING     = [(0.82, 35), (0.72, 28), (0.60, 20)]
          主解码 TOP_P        = [0.93, 0.90, 0.88]
          子解码 SUB_SAMPLING = [(0.65, 28), (0.55, 22), (0.45, 16)]
          子解码 SUB_TOP_P    = [0.90, 0.88, 0.85]
        第 4 次停在最冷档，且子解码下限 ≥0.40（0.1 实测触发无 EOS 死循环）。
        """
        calls: list[dict] = []

        class FakeModel:
            def generate_voice_clone(self, **kw):
                calls.append(kw)
                return ([np.full(2400, 0.1, dtype=np.float32)], 24000)

        class FakeEngine:
            kind = "qwen3_tts_cuda"
            model = FakeModel()
            voice_prompt = {"fake": "prompt"}
            lang_code = "zh"
            _synthesize_cuda = t.Engine._synthesize_cuda

        for attempt in (1, 2, 3, 4):
            t.Engine._synthesize_cuda(FakeEngine(), "世界", attempt=attempt, seed=1)
        got = [
            (
                c["temperature"],
                c["top_k"],
                c["top_p"],
                c["subtalker_temperature"],
                c["subtalker_top_k"],
                c["subtalker_top_p"],
            )
            for c in calls
        ]
        assert got == [
            (0.82, 35, 0.93, 0.65, 28, 0.90),
            (0.72, 28, 0.90, 0.55, 22, 0.88),
            (0.60, 20, 0.88, 0.45, 16, 0.85),
            (0.60, 20, 0.88, 0.45, 16, 0.85),
        ]
        assert t.sampling_for(1) == (0.82, 35), "云端首试必须与本地 mlx 首试同档"
        assert t.top_p_for(1) == 0.93
        assert t.sub_sampling_for(1) == (0.65, 28, 0.90)
        assert all(st >= 0.40 for st, _ in t.Engine.SUB_SAMPLING), "子解码下限必须 >=0.40 防死循环"

    def test_sampling_for拒绝attempt0(self):
        """attempt 从 1 起；0 若静默取 SAMPLING[-1] 会拿到最冷档，属于静默错。"""
        with pytest.raises(ValueError):
            t.sampling_for(0)
        with pytest.raises(ValueError):
            t.top_p_for(0)
        with pytest.raises(ValueError):
            t.sub_sampling_for(0)

    def test_pin_cuda_speaker_embedding替换嵌入且不改原对象(self):
        from dataclasses import dataclass

        @dataclass
        class _Item:
            ref_code: list
            ref_spk_embedding: list

        xvec = [_Item(ref_code=[], ref_spk_embedding=[1.0, 2.0])]
        icl = [_Item(ref_code=[9, 8], ref_spk_embedding=[0.0, 0.0])]
        pinned = t._pin_cuda_speaker_embedding(icl, xvec)
        assert pinned[0].ref_code == [9, 8]
        assert pinned[0].ref_spk_embedding == [1.0, 2.0]
        assert icl[0].ref_spk_embedding == [0.0, 0.0], "不能原地污染入参"

        with pytest.raises(RuntimeError, match="ref_spk_embedding"):
            t._pin_cuda_speaker_embedding([{"unknown": 1}], [{"unknown": 2}])

    def test_cuda配置icl锚点时关闭x_vector_only并钉死原ref嵌入(self, monkeypatch, tmp_path):
        ref_wav = tmp_path / "seg6.wav"
        anc_wav = tmp_path / "anchor.wav"
        ref_wav.write_bytes(b"RIFF")
        anc_wav.write_bytes(b"RIFF")
        monkeypatch.setattr(paths, "ROOT", tmp_path)

        prompt_calls: list[dict] = []
        gen_calls: list[dict] = []

        class FakeModel:
            def create_voice_clone_prompt(self, **kw):
                prompt_calls.append(kw)
                if kw.get("x_vector_only_mode"):
                    return [{"ref_code": None, "ref_spk_embedding": "SEG6_XVEC"}]
                return [{"ref_code": "ANCHOR_CODES", "ref_spk_embedding": "ANCHOR_XVEC"}]

            def generate_voice_clone(self, **kw):
                gen_calls.append(kw)
                return ([np.full(2400, 0.1, dtype=np.float32)], 24000)

        monkeypatch.setattr(t, "_load_qwen3_cuda", lambda cfg, mdir: FakeModel())
        cfg = {
            "engine": "qwen3_tts_cuda",
            "model": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
            "ref_audio": "seg6.wav",
            "icl_anchor_audio": "anchor.wav",
            "icl_anchor_text": "中性中文锚点。",
            "lang_code": "zh",
        }
        eng = t.Engine(cfg)
        assert eng.use_icl is True
        assert len(prompt_calls) == 2
        assert eng.voice_prompt[0]["ref_code"] == "ANCHOR_CODES"
        assert eng.voice_prompt[0]["ref_spk_embedding"] == "SEG6_XVEC"

        eng._synthesize_cuda("测试句子。", attempt=1, seed=7)
        assert gen_calls[0]["x_vector_only_mode"] is False
        assert gen_calls[0]["voice_clone_prompt"] is eng.voice_prompt

    def test_icl锚点只配一半或文件不存在直接报错(self, monkeypatch, tmp_path):
        (tmp_path / "seg6.wav").write_bytes(b"RIFF")
        monkeypatch.setattr(paths, "ROOT", tmp_path)
        base = {
            "engine": "qwen3_tts_cuda",
            "model": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
            "ref_audio": "seg6.wav",
            "lang_code": "zh",
        }
        with pytest.raises(SystemExit, match="成对配置"):
            t.Engine({**base, "icl_anchor_audio": "anchor.wav"})
        with pytest.raises(SystemExit, match="锚点干声不存在"):
            t.Engine({**base, "icl_anchor_audio": "missing.wav", "icl_anchor_text": "锚点。"})

    def test_v6旧manifest不因新增icl锚点被强废而v7换锚点必须重做(self, tmp_path):
        seg = t.Segment(1, "1", "你好。")
        (tmp_path / "seg-01.wav").write_bytes(b"RIFF")
        base_cfg = {
            "engine": "qwen3_tts_cuda",
            "model": "m",
            "ref_audio": "seg6.wav",
            "icl_anchor_audio": "a1.wav",
            "readings": {},
            "pinyin_injections": {},
        }
        row = {
            "index": 1, "label": "1", "text": "你好。", "file": "seg-01.wav",
            "duration": 1.0, "cer": 0.0, "attempts": 1,
            "speakable": "你好。", "synth_logic": 6,
        }
        # v6 manifest 没有 icl_anchor_audio：不强制废掉，只由 synth_logic 报账
        old_v6 = {**t._voice_fingerprint({**base_cfg, "icl_anchor_audio": None}), "segments": [row]}
        assert 1 in t._reusable(old_v6, [seg], tmp_path, base_cfg)
        # v7 manifest 换了另一条锚点（a1.wav -> a2.wav）：必须重做
        old_v7 = {**t._voice_fingerprint(base_cfg), "segments": [{**row, "synth_logic": 7}]}
        assert t._reusable(old_v7, [seg], tmp_path, {**base_cfg, "icl_anchor_audio": "a2.wav"}) == {}

    def test_云端配置的模型路径是数据盘绝对路径(self, tmp_path, monkeypatch):
        """云端模型在数据盘、不在仓库内，必须是绝对路径（否则 _resolve_model 会拼到仓库根）。"""
        import shutil

        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir()
        shutil.copy2(paths.CONFIG / "voice.example.json", cfg_dir / "voice.json")
        shutil.copy2(paths.CONFIG / "voice.cloud.json", cfg_dir / "voice.cloud.json")
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)

        cloud = t.load_config(cfg_dir / "voice.cloud.json")
        assert cloud["model"].startswith("/root/autodl-tmp/models/")


class TestBackendProbe:
    """后端可用性探测（2026-09-11 事故防回退）。

    事故经过：funasr 装上了，但依赖的 torch_complex 缺失，`pick_backends` 靠
    `find_spec` 判定「可用」于是选中它当仲裁；真正调用时整期已跑到第一段才炸，
    白烧了 7 段的算力。**故障晚发现比一开始不可用贵得多。**

    **本组不依赖跑测试的机器装没装 ASR 后端。** 曾直接调 `pick_backends()`：在
    无后端的 runner（CI 四条腿全部如此）上它抛 RuntimeError，于是这个文件从
    2026-09-11 起一直是红的——门禁红着就等于不存在。现在两条都 monkeypatch
    `backend_unavailable_reason` 变成确定性用例，两端都真跑。
    """

    def test_包装了但导入会炸的后端必须被判不可用(self, monkeypatch, tmp_path):
        import importlib.util
        import sys as _sys
        import types as _types

        monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
        monkeypatch.setattr(asr, "CLOUD_SENSEVOICE_DIR", str(tmp_path))
        # 模拟「funasr 在 sys.modules 里，但取 AutoModel 会抛」
        broken = _types.ModuleType("funasr")

        def _boom(name):
            raise ImportError("No module named 'torch_complex'")

        broken.__getattr__ = _boom
        monkeypatch.setitem(_sys.modules, "funasr", broken)
        monkeypatch.delitem(_sys.modules, "funasr.auto", raising=False)
        monkeypatch.delitem(_sys.modules, "funasr.auto.auto_model", raising=False)

        reason = asr.backend_unavailable_reason("sensevoice_cuda")
        assert reason is not None, "探测必须深入，不能只看包在不在"
        assert "AutoModel" in reason or "funasr" in reason

    def test_未知后端给出理由(self):
        assert asr.backend_unavailable_reason("nope") is not None

    def test_主读与仲裁不得同源(self, monkeypatch):
        """S10：两个 ASR 的 CER 不是同一个量，仲裁必须换模型。

        假装三个后端都可用（不依赖本机装了什么）：usable = PRIMARY_ORDER，
        于是这条断言在 CI 与本机都是活的。
        """
        monkeypatch.setattr(asr, "backend_unavailable_reason", lambda _n: None)
        prim, arb = asr.pick_backends()
        assert arb != prim, f"仲裁不能与主读同后端（都是 {prim}）"
        assert arb is None or arb in asr.BACKENDS

    def test_无可用后端时显式报错并列出全部理由(self, monkeypatch):
        """一个都用不了时不许安安静静地返回个假的——每个后端为什么不行都要说清楚。"""
        monkeypatch.setattr(asr, "backend_unavailable_reason", lambda _n: "假不可用")
        with pytest.raises(RuntimeError) as e:
            asr.pick_backends()
        msg = str(e.value)
        for n in asr.PRIMARY_ORDER:
            assert n in msg, f"错误信息里没提 {n}"
        assert msg.count("假不可用") == len(asr.PRIMARY_ORDER), "只列了后端名，没把理由带上"


class TestSynthLogicFingerprint:
    """引擎代码版本必须留下痕迹（2026-09-11 事故防回退）。

    事故：修完 seed 与 voice_clone_prompt 缓存后跑增量重跑，`_reusable` 只看
    文本/音色/合成文本，看不出引擎代码变了 → 27 段被静默复用为修复前的产物，
    只有因注入表变动而 speakable 变化的 7 段重跑，产出一期「新旧混血」音频，
    而 manifest 已是新的，表面看起来一切正常。

    2026-09-13 拍板改了它的作用方式：**陈旧段不再被拦**（自动全量重做会把
    WORKFLOW 03.5 的「单段增量重跑」直接废掉），但每段自带版本号、运行结尾
    汇总报账、`--redo` 可以只重做点名的段。防护从「强制」变成「可见」。
    """

    def test_指纹含合成逻辑版本(self):
        cfg = {"engine": "qwen3_tts_cuda", "model": "m", "ref_audio": "r", "readings": {}}
        fp = t._voice_fingerprint(cfg)
        assert "synth_logic" in fp, "没有这个字段，引擎代码改动就不会触发重跑"
        assert fp["synth_logic"] == t.SYNTH_LOGIC_VERSION

    def test_逻辑版本不同则指纹不同(self, monkeypatch):
        cfg = {"engine": "e", "model": "m", "ref_audio": "r", "readings": {}}
        before = t._voice_fingerprint(cfg)
        monkeypatch.setattr(t, "SYNTH_LOGIC_VERSION", t.SYNTH_LOGIC_VERSION + 1)
        after = t._voice_fingerprint(cfg)
        assert before != after, "bump 版本号必须让指纹变化，否则等于没加"

    def test_陈旧段仍复用但版本必须带出来(self, tmp_path):
        """端到端：逻辑版本陈旧的段照旧复用，但 `synth_logic` 不能丢。

        旧版这条用例断言「不可复用」；2026-09-13 改判后它的职责变成「必须可追溯」：
        陈旧可以（不替人花钱），**看不见不行**。fixture 的 speakable 用
        `t.speakable(...)` 而不是稿件原文，否则这条用例会因为读音表失配而红，
        测不到逻辑版本这一项（旧版就是这种假阳性）。
        """
        cfg = {"engine": "qwen3_tts_cuda", "model": "m", "ref_audio": "r", "readings": {}}
        text = "世界退远了。"
        seg = t.Segment(1, "1", text)
        (tmp_path / "seg-01.wav").write_bytes(b"RIFF fake")
        old = {
            **t._voice_fingerprint(cfg),
            "segments": [{
                "index": 1, "label": "1", "text": text, "file": "seg-01.wav",
                "duration": 2.0, "cer": 0.0, "attempts": 1,
                "speakable": t.speakable(text),
                "synth_logic": t.SYNTH_LOGIC_VERSION - 1,
            }],
        }
        done = t._reusable(old, [seg], tmp_path, cfg)
        assert list(done) == [1], "陈旧不拦复用"
        assert done[1].synth_logic == t.SYNTH_LOGIC_VERSION - 1, "版本必须原样带出来"
        # 而「点名把它重做」要真的生效（这就是 --redo 的整条链）
        assert [s.label for s in t._apply_redo(done, [seg], ["stale"])] == ["1"]
        assert done == {}


class TestQwen3MlxPath:
    """本地 mlx 通道的返回值与分块拼接（2026-09-11 拆分事故防回退）。

    把 `synthesize` 拆成 `_synthesize_cuda` / `_synthesize_mlx` 时，mlx 那条
    少了两样东西：`import numpy as np` 和末尾的 `return audio, rate`。
    M2a 全程只跑云端 CUDA 路径，于是本地通道静默变成死路——先 `NameError: np`，
    补完 import 又 `cannot unpack non-iterable NoneType`。
    v1 全系列（含 EGOIST 一期）都是这条通道配的音，它坏掉没有任何测试报警。

    这里不加载真模型：`self.model` 换成一个按块 yield 的假模型，
    测的是**接缝的契约**（还回 (audio, rate)、分块全拼），不是声学质量。
    """

    @pytest.fixture(autouse=True)
    def _fake_mlx(self, monkeypatch):
        """**非 Apple 平台也要能真跑这两条。**

        `_synthesize_mlx` 函数体内 `import mlx.core as mx`，而 CI 四条腿
        （ubuntu×2 / windows / macos）都装不了 mlx（`.github/workflows/test.yml`
        明写「测试用不到它」）——不塞壳的话这两条在 CI 上是 ModuleNotFoundError，
        四条腿全红。塞最小壳而不是 `importorskip`：那会让本机仍真跑、CI 静默变
        skip，而这里要测的是函数自己的返回值与分块拼接，与 mlx 无关。
        """
        import sys
        import types

        core = types.ModuleType("mlx.core")
        core.random = types.SimpleNamespace(seed=lambda s: None)
        mlx = types.ModuleType("mlx")
        mlx.core = core
        monkeypatch.setitem(sys.modules, "mlx", mlx)
        monkeypatch.setitem(sys.modules, "mlx.core", core)

    def _engine(self, chunks):
        class _R:
            def __init__(self, audio, sr):
                self.audio, self.sample_rate = audio, sr

        class FakeModel:
            def generate(self, **kw):
                for n, v in chunks:
                    yield _R(np.full(n, v, dtype=np.float32), 24000)

        class FakeEngine:
            kind = "qwen3_tts"
            model = FakeModel()
            ref_audio = "x.wav"
            ref_text = None
            lang_code = "zh"
            SAMPLING = t.Engine.SAMPLING
            MAX_MEL_TOKENS = t.Engine.MAX_MEL_TOKENS

        FakeEngine._synthesize_mlx = t.Engine._synthesize_mlx
        return FakeEngine()

    def test_mlx分块拼接并返回_audio_rate(self):
        audio, rate = self._engine([(2400, 0.1), (1200, 0.2)])._synthesize_mlx(
            "你好。", attempt=1, seed=0)
        assert rate == 24000
        assert audio.shape == (3600,), "generate 是生成器，分块必须全拼"

    def test_mlx没有产出时报错不静默(self):
        try:
            self._engine([])._synthesize_mlx("你好。", attempt=1, seed=0)
        except RuntimeError as e:
            assert "没有产出" in str(e)
        else:
            raise AssertionError("空产出必须报错，不能返回 None 当成功")

    def test_mlx通道必须把zh翻译成chinese且透传top_p(self):
        """2026-11-20 回归：mlx-audio 的 codec_language_id 只认全名 chinese，
        传 ISO 码 zh 会静默退回 language_id=None（nothink），CER 翻倍。"""
        seen: dict = {}

        class _R:
            audio = np.full(2400, 0.1, dtype=np.float32)
            sample_rate = 24000

        class FakeModel:
            def generate(self, **kw):
                seen.update(kw)
                yield _R()

        eng = self._engine([])
        eng.model = FakeModel()
        eng.lang_code = "zh"
        eng._synthesize_mlx("你好。", attempt=1, seed=7)
        assert seen["lang_code"] == "chinese", "绝不能把 zh 原样传给 mlx-audio"
        assert seen["temperature"] == 0.82
        assert seen["top_k"] == 35
        assert seen["top_p"] == 0.93


class _SeedEngine(_FakeEngine):
    """记下每次 synthesize 收到的 seed。用真 `_render_one`，不抄一份它的查表逻辑。"""

    seed_offset = 7
    segment_seeds: dict = {}

    def __init__(self, **kw):
        super().__init__()
        self.seeds: list[int] = []
        for k, v in kw.items():
            setattr(self, k, v)

    def synthesize(self, text, dest, attempt, seed=0, emo_params=None):
        self.seeds.append(seed)
        super().synthesize(text, dest, attempt, seed=seed, emo_params=emo_params)


def _stub_qc(monkeypatch, text):
    """让第一轮就过：时长拿估值（比例 1.0）、回读拿原文（CER 0）。"""
    monkeypatch.setattr(t, "probe_duration", lambda _p: t.expected_duration(text))
    monkeypatch.setattr(t, "transcribe", lambda _p: text)


def _stub_render_env(monkeypatch):
    """把 render_segment 的外围（时长探测/回读/拼接/补尾）换成确定值——合成本身真跑。"""
    monkeypatch.setattr(t, "probe_duration", lambda _p: 1.0)
    monkeypatch.setattr(t, "expected_duration", lambda _s: 1.0)
    monkeypatch.setattr(t, "cer", lambda a, b: (0, 0.0))
    monkeypatch.setattr(t, "transcribe", lambda _p: "")
    monkeypatch.setattr(t, "_concat_with_gap",
                        lambda parts, dest, gap: dest.write_bytes(b"x"))
    monkeypatch.setattr(t, "_pad_tail", lambda p, s: None)


class TestSegmentSeedsReachSentenceUnits:
    """段级钉种子必须传到每个句级合成单元（2026-09-12 实测事故）。

    逐句合成时每句的 label 是 `21.1`/`21.2`/`21.3`，而 `segment_seeds` 的键是
    稿件里的段号 `21`。`_render_one` 自己查表永远查不到 → 钉的种子静默失效，
    重渲染出来的时长与派生种子那版**一模一样**（19.71s，与 A/B 里同一版本字不差）。
    配置里写了一条永远读不到的规则，而跑完什么也不报。

    旧版这一组用 `monkeypatch.setattr(t, "_render_one", ...)` 的桩，而桩里把被测的
    查表逻辑又抄了一遍——回退 `tts.py` 的 seed_override 分支时零用例变红。
    现在全部走**真** `_render_one`（`_SeedEngine` 只负责把 seed 记下来）。
    """

    def test_段级override直接采用(self, monkeypatch, tmp_path):
        """`render_segment` 查好传下来的段级种子必须原样用，不许被句级标签盖掉。"""
        eng = _SeedEngine(segment_seeds={"21": 2028})
        _stub_qc(monkeypatch, "第一句。")
        t._render_one(eng, t.Segment(2101, "21.1", "第一句。"),
                      tmp_path / "s.wav", seed_override=2028)
        assert eng.seeds == [2028]

    def test_无override时兜句级老键(self, monkeypatch, tmp_path):
        """老表的 13.1 式句级键仍然有效（单句路径与手工 probe 靠的就是它）。"""
        eng = _SeedEngine(segment_seeds={"21.1": 37})
        _stub_qc(monkeypatch, "第一句。")
        t._render_one(eng, t.Segment(2101, "21.1", "第一句。"), tmp_path / "s.wav")
        assert eng.seeds == [37]

    def test_没钉种子时首次用全局基准重试才派生(self):
        """没钉种子时，首次与重试的种子是**两个用途**，不能共用一只。

        首次（attempt=1）必须是全局基准 `seed_offset`：拆句后各句共用它，段内
        才不会有音色与语速断层（2026-09-13 c869b1f 的初衷）；重试则换派生式
        `attempt*1000 + 段号 + seed_offset`：三次若采到同一份音频，「重试」
        就是摆设。c869b1f 把基准当 override 往下传，静默把它关掉了
        （而拆句段恰恰是最需要重试的长段）。纯函数，四条分支一次说清。
        """
        seg, off = t.Segment(21, "21", "第一句。"), 7
        assert t._seed_for(_SeedEngine(), seg, None, 1) == off
        assert t._seed_for(_SeedEngine(), seg, None, 2) == 2000 + 21 + off
        assert t._seed_for(_SeedEngine(segment_seeds={"21": 2028}), seg, None, 2) == 2028
        assert t._seed_for(_SeedEngine(), seg, 37, 3) == 37

    def test_判据用的钉种子与引擎实际用的种子一致(self, monkeypatch, tmp_path):
        """`_seed_pins` 是**复用判据**、`render_segment` 是**执行路径**——两边必须同源。

        判据指着一个引擎从不使用的种子，就会变成「同一个种子却被判重做」；反过来
        则是「改了种子却静默复用旧音频」——两头都是判据与执行分家的老毛病。
        这条用例同时钉住 Take 的两个新字段（synth_logic / seed_pins）。
        """
        text = "第一句。第二句。"
        seg = t.Segment(21, "21", text)
        _stub_render_env(monkeypatch)
        for seeds, want in (({"21": 2028}, (2028, 2028)),
                            ({"21.2": 37}, (None, 37)),
                            ({}, (None, None))):
            assert t._seed_pins(seg, seeds) == want, seeds
            eng = _SeedEngine(segment_seeds=seeds)
            take = t.render_segment(eng, seg, tmp_path / f"seg-{len(seeds)}.wav")
            actual = [p if p is not None else 7 for p in want]
            assert eng.seeds == actual, f"引擎实际用的种子与判据不一致：{seeds}"
            assert take.seed_pins == list(want)
            # 落进 manifest 的两样东西都要对：
            #   seeds_used —— 实际用掉的种子（人看的：这段到底是拿哪个种子做的）
            #   seed_base  —— 当时的全局基准（判据看的：基准漂移报账靠它）
            # 没钉种子的那行（{}）里两句都是 7：同段各句共用一只种子，段内无断层。
            assert take.seeds_used == actual
            assert take.seed_base == 7
            assert take.synth_logic == t.SYNTH_LOGIC_VERSION

    def test_单句段的钉种子也要落进Take(self, monkeypatch, tmp_path):
        """单句段走 render_segment 的短路分支：Take 由 `_render_one` 交出、`seed_pins`
        由 render_segment 补。漏了那一行，复用判据会把「钉了种子」的段当成没钉——
        改了种子却静默复用旧音频（而 T5 那组只测种子到了引擎，测不到记没记）。
        """
        _stub_render_env(monkeypatch)
        eng = _SeedEngine(segment_seeds={"7": 4242})
        take = t.render_segment(eng, t.Segment(7, "7", "就一句。"), tmp_path / "seg-07.wav")
        assert eng.seeds == [4242], "前提：钉的单句种子确实传到了引擎"
        assert take.seed_pins == [4242]
        assert take.synth_logic == t.SYNTH_LOGIC_VERSION

    def test_render_segment把段级种子传给每个句级单元(self, monkeypatch, tmp_path):
        """段级键（21）→ 三个句级单元（21.1/21.2/21.3）全拿 2028。"""
        eng = _SeedEngine(segment_seeds={"21": 2028})
        _stub_render_env(monkeypatch)
        t.render_segment(eng, t.Segment(21, "21", "第一句。第二句。第三句。"),
                         tmp_path / "seg-21.wav")
        assert eng.seeds == [2028, 2028, 2028]

    def test_某句靠重试才过时整段回基准种子重排(self, monkeypatch, tmp_path):
        """拆句段里某句换了种子才过质检 → 整段回**基准种子**重排，不让两种采样拼在一段里。

        2026-09-13 三期实测：段 22 的第一句用了 4208、其余四句 7，人耳听出来的就是
        「段内音色语速偏移」。质检判据是段级的（CER 取全段最差、过的是**整段**），
        执行却是句级的——某一句重试就会单独换采样，同一段里就叠了两次采样。
        修法不是让重试别换种子（那样重试就没意义了），而是**整段回到基准种子**重排：
        基准 7 是人耳盲评选定的，那段过不了质检就按盲区豁免交人耳，不自作主张换采样。
        """
        TEXTS = {1: "第一句。", 2: "第二句。", 3: "第三句。"}
        monkeypatch.setattr(t, "probe_duration", lambda _p: 1.0)
        monkeypatch.setattr(t, "expected_duration", lambda _s: 1.0)
        monkeypatch.setattr(t, "_concat_with_gap",
                            lambda parts, dest, gap: dest.write_bytes(b"x"))
        monkeypatch.setattr(t, "_pad_tail", lambda p, s: None)

        def fake_transcribe(p):
            idx, att = int(p.name[1:3]), int(p.name.split(".")[-2])
            # 第二句的第一次尝试故意不过：逼它换种子重试，看整段跟不跟着换
            return "风马牛不相及" if (idx == 2 and att == 1) else TEXTS[idx]

        monkeypatch.setattr(t, "transcribe", fake_transcribe)
        monkeypatch.setattr(t, "_asr_backends", lambda: ("stub", None))
        eng = _SeedEngine()
        take = t.render_segment(eng, t.Segment(21, "21", "第一句。第二句。第三句。"),
                                tmp_path / "seg-21.wav")
        retry = t._seed_for(eng, t.Segment(2102, "21.2", "第二句。"), None, 2)
        assert eng.seeds[:4] == [7, 7, retry, 7], "前提：第一轮三句用基准种子，第二句换种子重试"
        assert take.seeds_used == [7] * 3, f"整段没回到基准种子 7：{take.seeds_used}"
        assert set(eng.seeds[4:]) == {7}, "整段重排必须逐句重合成，且全部用基准种子"


class TestFullRerunGuard:
    """全量重配必须有摩擦：`--force` 报错、换引擎拦住（2026-09-13 事故）。

    规范一直在（WORKFLOW §03 红线、`SYNTH_LOGIC_VERSION` 注释、用户反复口头交代），
    而 `--force` 零摩擦，于是「顺手全量」真的发生了：本地 40 段 + 云端 40 段，
    用户逐段审听过的音频全部作废、必须重听。**规范落在代码里才算数**，这一组
    用例就是那条规范的可执行部分——它该在有人手滑时把他拦在花钱之前。
    """

    def _cfg(self, tmp_path, engine):
        p = tmp_path / f"voice-{engine}.json"
        p.write_text(json.dumps({
            "engine": engine, "model": "m", "ref_audio": "r.wav",
            "seed_offset": 7, "segment_seeds": {},
        }), encoding="utf-8")
        return p

    def _episode(self, tmp_path, cfg, *, text="第一段。", with_manifest=True):
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "02-script.md").write_text(
            f"## 段落 1\n\n配音：{text}\n" if text else "", encoding="utf-8")
        (ep / "03-audio" / "seg-01.wav").write_bytes(b"RIFF fake")
        if with_manifest:
            (ep / "03-audio" / "manifest.json").write_text(json.dumps({
                **t._voice_fingerprint(cfg),
                "segments": [{
                    "index": 1, "label": "1", "text": text, "file": "seg-01.wav",
                    "duration": 2.0, "cer": 0.0, "attempts": 1,
                    "speakable": t.speakable(text),
                    "synth_logic": t.SYNTH_LOGIC_VERSION, "seed_base": 7,
                }],
            }, ensure_ascii=False), encoding="utf-8")
        return ep

    def test_旧名字_force_要报错并指向_force_all(self, tmp_path, monkeypatch):
        """`--force` 是零摩擦的那个开关，就是它让事故一路滑过去的。"""
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        cfgp = self._cfg(tmp_path, "qwen3_tts")
        ep = self._episode(tmp_path, json.loads(cfgp.read_text(encoding="utf-8")))
        with pytest.raises(SystemExit) as ex:
            t.run(ep, force=True, cfg_path=cfgp)
        msg = str(ex.value)
        assert "--force-all" in msg and "--redo" in msg, msg

    def test_换引擎会被拦下并说清后果(self, tmp_path, monkeypatch):
        """engine 在复用指纹里 → 任何跑法都会整期重配（`--redo` 也救不了）。

        调用方以为自己在「只补几段」，实际会把整期的音频换掉——这句话必须在花钱前
        说出来，而不是跑完由人发现。
        """
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        old_cfg = self._cfg(tmp_path, "qwen3_tts")
        ep = self._episode(tmp_path, json.loads(old_cfg.read_text(encoding="utf-8")))
        new_cfg = self._cfg(tmp_path, "qwen3_tts_cuda")
        for kw in ({}, {"redo": ["1"]}):
            with pytest.raises(SystemExit) as ex:
                t.run(ep, cfg_path=new_cfg, **kw)
            msg = str(ex.value)
            assert "qwen3_tts" in msg and "qwen3_tts_cuda" in msg, msg
            assert "--force-all" in msg and "--redo 3,7" in msg, msg

    def test_显式_force_all_才放行(self, tmp_path, monkeypatch):
        """写全了那个名字很长的开关就放行——护栏是摩擦，不是封死。"""
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        old_cfg = self._cfg(tmp_path, "qwen3_tts")
        ep = self._episode(tmp_path, json.loads(old_cfg.read_text(encoding="utf-8")))
        new_cfg = self._cfg(tmp_path, "qwen3_tts_cuda")
        # 只验「护栏放行」：把引擎与合成都换成假的，不载模型
        class _E:
            kind = "qwen3_tts"
            seed_offset = 7
            segment_seeds: dict = {}
        monkeypatch.setattr(t, "Engine", lambda *a, **k: _E())
        monkeypatch.setattr(t, "render_segment", lambda eng, seg, dest: t.Take(
            seg.index, seg.label, seg.text, dest.name, 2.0, 0.0, 1))
        monkeypatch.setattr(t, "_pad_tail", lambda *a, **k: None)
        t.run(ep, cfg_path=new_cfg, force_all=True)
        mf = json.loads((ep / "03-audio" / "manifest.json").read_text(encoding="utf-8"))
        assert mf["engine"] == "qwen3_tts_cuda"

    def test_同配置_force_all_是真全量(self, tmp_path, monkeypatch):
        """审计 F1（2026-09-16）：`--force-all` 单独使用时 force=False，复用闸
        `not force` 照常走 _reusable——「全量重配」静默退化成增量，一段都不重配。
        上面那条用例拦不住它：换了引擎，voice_changed 天然清空复用集。
        本条不换任何配置，唯一该发生的行为就是每段都重合成。
        变异：删掉 run() 顶部的 `force = force or force_all` → 本条立刻红（calls 为空）。"""
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        cfgp = self._cfg(tmp_path, "qwen3_tts")
        ep = self._episode(tmp_path, json.loads(cfgp.read_text(encoding="utf-8")))
        calls = []

        class _E:
            kind = "qwen3_tts"
            seed_offset = 7
            segment_seeds: dict = {}
        monkeypatch.setattr(t, "Engine", lambda *a, **k: _E())
        monkeypatch.setattr(t, "render_segment", lambda eng, seg, dest: (
            calls.append(seg.index),
            t.Take(seg.index, seg.label, seg.text, dest.name, 2.0, 0.0, 1))[1])
        monkeypatch.setattr(t, "_pad_tail", lambda *a, **k: None)
        t.run(ep, cfg_path=cfgp, force_all=True)     # 配置、引擎、文本什么都没变
        assert calls == [1], f"--force-all 必须每段都重合成，实际只合成了 {calls}"

    def test_有纠错条目时合成一段_记账不崩且收口(self, tmp_path, monkeypatch):
        """2026-10-13《束胸力学》现场：本期 03-audio/corrections.json 有条目时，
        `--redo` 每合成完一段写回 done_segments，tts.py 用了没导入的 datetime → NameError，
        任何一段都写不完。之前没有测试同时走「run() 合成一段 + 存在纠错条目」这条路。
        变异：把记账逻辑放回 tts.run 且不导入 datetime → 本条红。"""
        from pipeline import corrections
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        cfgp = self._cfg(tmp_path, "qwen3_tts")
        ep = self._episode(tmp_path, json.loads(cfgp.read_text(encoding="utf-8")))
        corrections.save_corrections_raw(ep, [{
            "id": 1, "segment": "1", "kind": "pronunciation", "scope": "segment",
            "word": "第一", "target_tone3": "di4yi1", "action": "inject",
            "applied": False, "applied_at": None, "affected": ["1"], "done_segments": [],
        }])

        class _E:
            kind = "qwen3_tts"
            seed_offset = 7
            segment_seeds: dict = {}
        monkeypatch.setattr(t, "Engine", lambda *a, **k: _E())
        monkeypatch.setattr(t, "render_segment", lambda eng, seg, dest: t.Take(
            seg.index, seg.label, seg.text, dest.name, 2.0, 0.0, 1))
        monkeypatch.setattr(t, "_pad_tail", lambda *a, **k: None)
        t.run(ep, cfg_path=cfgp, redo=["1"])
        (c,), _ = corrections.load_corrections_raw(ep)
        assert c["done_segments"] == ["1"] and c["applied"] is True, c
        assert c["applied_at"], c

    def _fake_synth(self, monkeypatch, render):
        class _E:
            kind = "qwen3_tts"
            seed_offset = 7
            segment_seeds: dict = {}
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        monkeypatch.setattr(t, "Engine", lambda *a, **k: _E())
        monkeypatch.setattr(t, "render_segment", render)
        monkeypatch.setattr(t, "_pad_tail", lambda *a, **k: None)

    def _progress(self, ep):
        return json.loads((ep / "03-audio" / t.PROGRESS_FILE).read_text(encoding="utf-8"))

    def test_进度落盘_合成中可见_完成后记ok(self, tmp_path, monkeypatch):
        """D87：面板只能从盘上读进度（重配可能是 AVA 在 bash 里跑的）。
        合成那一刻 current 指向在合的段、重试原因写进 note；结束后 state=ok、done 带完成时刻。"""
        cfgp = self._cfg(tmp_path, "qwen3_tts")
        ep = self._episode(tmp_path, json.loads(cfgp.read_text(encoding="utf-8")))
        seen = {}

        def render(eng, seg, dest):
            t._progress_note("第 2 句第 1 次不过：句内静音 5.8s")
            seen.update(self._progress(ep))
            return t.Take(seg.index, seg.label, seg.text, dest.name, 2.0, 0.0, 1)
        self._fake_synth(monkeypatch, render)
        t.run(ep, cfg_path=cfgp, redo=["1"])
        assert seen["state"] == "running" and seen["current"] == "1" and seen["queue"] == ["1"]
        assert "句内静音" in seen["note"] and seen["pid"] == os.getpid()
        pr = self._progress(ep)
        assert pr["state"] == "ok" and list(pr["done"]) == ["1"] and pr["current"] is None
        assert pr["finished_at"] and pr["error"] is None
        assert t._ACTIVE_PROGRESS is None, "跑完要摘掉钩子，别让后续调用往旧文件里写"

    def test_进度落盘_失败记failed与原因并照常抛出(self, tmp_path, monkeypatch):
        """变异：去掉 except 分支里的 prog.end(ex) → state 停在 running，面板会一直显示合成中。"""
        cfgp = self._cfg(tmp_path, "qwen3_tts")
        ep = self._episode(tmp_path, json.loads(cfgp.read_text(encoding="utf-8")))

        def render(eng, seg, dest):
            raise SystemExit("FAIL 段落 1 重试 3 次仍不达标（句内静音 5.8s）")
        self._fake_synth(monkeypatch, render)
        with pytest.raises(SystemExit):
            t.run(ep, cfg_path=cfgp, redo=["1"])
        pr = self._progress(ep)
        assert pr["state"] == "failed" and pr["current"] == "1" and "句内静音" in pr["error"]
        assert t._ACTIVE_PROGRESS is None

    def test_中途被中断_manifest不截断_没点名的段仍可复用(self, tmp_path, monkeypatch):
        """2026-10-13《束胸力学》：每段合成完写一次 manifest，只写已处理的段——在第 k 段被中断，
        k 之后完好的段丢了记录，下一轮全被当缺席重配（面板排队里冒出没点名的 13–17）。
        变异：_save_manifest 改回只写 takes → 段 3 从 manifest 消失、本条红。"""
        cfgp = self._cfg(tmp_path, "qwen3_tts")
        cfg = json.loads(cfgp.read_text(encoding="utf-8"))
        ep = tmp_path / "ep3"
        (ep / "03-audio").mkdir(parents=True)
        texts = ["第一段。", "第二段。", "第三段。"]
        (ep / "02-script.md").write_text(
            "".join(f"## 段落 {i}\n\n配音：{x}\n\n" for i, x in enumerate(texts, 1)), encoding="utf-8")
        segs = []
        for i, x in enumerate(texts, 1):
            (ep / "03-audio" / f"seg-{i:02d}.wav").write_bytes(b"RIFF fake")
            segs.append({"index": i, "label": str(i), "text": x, "file": f"seg-{i:02d}.wav",
                         "duration": 2.0, "cer": 0.0, "attempts": 1, "speakable": t.speakable(x),
                         "synth_logic": t.SYNTH_LOGIC_VERSION, "seed_base": 7})
        (ep / "03-audio" / "manifest.json").write_text(json.dumps(
            {**t._voice_fingerprint(cfg), "segments": segs}, ensure_ascii=False), encoding="utf-8")

        def render(eng, seg, dest):
            if seg.label == "2":
                raise KeyboardInterrupt
            return t.Take(seg.index, seg.label, seg.text, dest.name, 3.0, 0.0, 1)
        self._fake_synth(monkeypatch, render)
        with pytest.raises(KeyboardInterrupt):
            t.run(ep, cfg_path=cfgp, redo=["1", "2"])
        mf = json.loads((ep / "03-audio" / "manifest.json").read_text(encoding="utf-8"))
        assert [s["label"] for s in mf["segments"]] == ["1", "3"], "段 3 没被点名、wav 完好，记录不能丢"
        assert mf["segments"][0]["duration"] == 3.0, "段 1 是这一轮新配的"
        # 下一轮：没点名时段 3 照常复用，不会被当缺席重配
        old = json.loads((ep / "03-audio" / "manifest.json").read_text(encoding="utf-8"))
        assert 3 in t._reusable(old, t.parse_script(ep / "02-script.md"), ep / "03-audio", cfg)

    def test_同一期已有配音进程在跑_第二个拒绝且一段不合成(self, tmp_path, monkeypatch):
        """2026-10-13：面板 apply-patch 与 AVA 的 --redo 两度同时配同一期，交替重写同一份 manifest。
        变异：run() 不拿 _synth_lock → 第二个照常合成，本条红。"""
        cfgp = self._cfg(tmp_path, "qwen3_tts")
        ep = self._episode(tmp_path, json.loads(cfgp.read_text(encoding="utf-8")))
        self._fake_synth(monkeypatch, lambda *a: pytest.fail("锁被占时不该合成"))
        (ep / "03-audio" / t.SYNTH_LOCK).write_text(str(os.getppid()), encoding="utf-8")   # 活着的进程
        with pytest.raises(SystemExit, match="已有一个配音进程在跑"):
            t.run(ep, cfg_path=cfgp, redo=["1"])
        assert (ep / "03-audio" / t.SYNTH_LOCK).read_text(encoding="utf-8") == str(os.getppid()), "别人的锁不许动"

    def test_残留配音锁_持锁进程已不在_接管并跑完释放(self, tmp_path, monkeypatch, capsys):
        """AVA 的作业被停时整组 SIGKILL，锁来不及删——不接管的话下一次重配就被一把死锁挡住。"""
        cfgp = self._cfg(tmp_path, "qwen3_tts")
        ep = self._episode(tmp_path, json.loads(cfgp.read_text(encoding="utf-8")))
        calls = []
        self._fake_synth(monkeypatch, lambda eng, seg, dest: (
            calls.append(seg.label), t.Take(seg.index, seg.label, seg.text, dest.name, 2.0, 0.0, 1))[1])
        (ep / "03-audio" / t.SYNTH_LOCK).write_text("999999999", encoding="utf-8")
        t.run(ep, cfg_path=cfgp, redo=["1"])
        assert calls == ["1"] and "接管残留的配音锁" in capsys.readouterr().err
        assert not (ep / "03-audio" / t.SYNTH_LOCK).exists(), "跑完要释放"

    def test_一段都不合成时不写进度_不冲掉上一轮(self, tmp_path, monkeypatch):
        cfgp = self._cfg(tmp_path, "qwen3_tts")
        ep = self._episode(tmp_path, json.loads(cfgp.read_text(encoding="utf-8")))
        self._fake_synth(monkeypatch, lambda *a: pytest.fail("全部复用时不该合成"))
        t.run(ep, cfg_path=cfgp)
        assert not (ep / "03-audio" / t.PROGRESS_FILE).exists()

    def test_force_all_与_redo_互斥(self, tmp_path):
        """全量与点名是两个意思，同给必须报错而不是默默选一个（F1 归一后覆盖）。"""
        with pytest.raises(SystemExit) as e:
            t.run(tmp_path / "nope", force_all=True, redo=["1"])
        assert "互斥" in str(e.value)

    # ---- 第三条路：只把点名的段换引擎（2026-09-13 三期实例）----

    def _load(self, ep):
        return json.loads((ep / "03-audio" / "manifest.json").read_text(encoding="utf-8"))

    def _multi_episode(self, tmp_path, cfg, n=3, changed=()):
        """n 段，全部已配音；changed 里的段在稿件里改成新文本（模拟「只改了一段」）。"""
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        script, segs = [], []
        for i in range(1, n + 1):
            old_text = f"第{i}段。"
            script.append(f"## 段落 {i}\n\n配音：{old_text if i not in changed else f'第{i}段（改）。'}\n")
            (ep / "03-audio" / f"seg-{i:02d}.wav").write_bytes(b"RIFF fake")
            segs.append({"index": i, "label": str(i), "text": old_text,
                         "file": f"seg-{i:02d}.wav", "duration": 2.0, "cer": 0.0,
                         "attempts": 1, "speakable": t.speakable(old_text),
                         "synth_logic": t.SYNTH_LOGIC_VERSION, "seed_base": 7})
        (ep / "02-script.md").write_text("\n".join(script), encoding="utf-8")
        (ep / "03-audio" / "manifest.json").write_text(json.dumps(
            {**t._voice_fingerprint(cfg), "segments": segs}, ensure_ascii=False),
            encoding="utf-8")
        return ep

    def _fake_render(self, monkeypatch):
        calls = []

        class _E:
            kind = "qwen3_tts_cuda"
            seed_offset = 7
            segment_seeds: dict = {}

        def fake(eng, seg, dest):
            calls.append(seg.index)
            return t.Take(seg.index, seg.label, seg.text, dest.name, 2.0, 0.0, 1)

        monkeypatch.setattr(t, "Engine", lambda *a, **k: _E())
        monkeypatch.setattr(t, "render_segment", fake)
        monkeypatch.setattr(t, "_pad_tail", lambda *a, **k: None)
        return calls

    def test_混引擎只重做点名的段_其余不动(self, tmp_path, monkeypatch):
        """没这条路时，改一段稿子要么开云端 GPU、要么把 39 段已审听的音频全废。"""
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        old_cfg = self._cfg(tmp_path, "qwen3_tts")
        ep = self._multi_episode(tmp_path, json.loads(old_cfg.read_text(encoding="utf-8")),
                                n=3, changed={2})
        calls = self._fake_render(monkeypatch)
        t.run(ep, cfg_path=self._cfg(tmp_path, "qwen3_tts_cuda"),
              redo=["2"], allow_engine_mix=True)
        # 段 2 文本变了 → 本来就要重做；段 1/3 文本没变、只是引擎变了 → 必须复用
        assert calls == [2], f"只有段 2 该被合成，实际合成了 {calls}"
        mf = self._load(ep)
        assert mf["_mixed_engine"] == {"qwen3_tts": [1, 3], "qwen3_tts_cuda": [2]}
        assert mf["segments"][0]["file"] == "seg-01.wav"      # 旧产物还在盘上

    def test_不给_allow_engine_mix_就还是拦住(self, tmp_path, monkeypatch):
        """开关是显式的：没写它，换引擎一律回到「整期作废」那条报警。"""
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        old_cfg = self._cfg(tmp_path, "qwen3_tts")
        ep = self._multi_episode(tmp_path, json.loads(old_cfg.read_text(encoding="utf-8")),
                                n=3, changed={2})
        monkeypatch.setattr(t, "Engine", lambda *a, **k: pytest.fail("不该载模型"))
        with pytest.raises(SystemExit, match="allow-engine-mix"):
            t.run(ep, cfg_path=self._cfg(tmp_path, "qwen3_tts_cuda"), redo=["2"])

    def test_allow_engine_mix_不带_redo_无效(self, tmp_path, monkeypatch):
        """没有点名段就不是「只换一部分」——那是全量重配，不许从这条门进来。"""
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        old_cfg = self._cfg(tmp_path, "qwen3_tts")
        ep = self._multi_episode(tmp_path, json.loads(old_cfg.read_text(encoding="utf-8")), n=3)
        with pytest.raises(SystemExit, match="allow-engine-mix"):
            t.run(ep, cfg_path=self._cfg(tmp_path, "qwen3_tts_cuda"), allow_engine_mix=True)



class TestSeedPinsConfigNotes:
    """`segment_seeds` 里的 `_note` 注释键（全项目配置纪律：_ 前缀是注释不是数据）
    不许让 int() 裸崩（红队 R3）。Engine.__init__ 的同名字典推导同款过滤。
    变异：删掉 startswith("_") 过滤 → ValueError 红。"""

    def test_note键被忽略(self):
        seg = t.Segment(1, "1", "正文")
        assert t._seed_pins(seg, {"_note": "说明", "1": 42}) == (42,)
        assert t._seed_pins(seg, {"_note": "说明"}) == (None,)


class TestVoiceCfgCache:
    """voice.json 按路径缓存（红队 F12 复核后的修法）：同路径一个进程只读一次，
    换路径（测试 monkeypatch CONFIG 指到临时文件）必须读到新内容——
    零参缓存会让后来的用例吃到上一个用例的脏缓存，这是当初核实的假红陷阱。
    变异：改回零参缓存 / 每次读盘 → 两个用例各红一条。"""

    def test_同路径改写后仍用缓存(self, tmp_path, monkeypatch):
        p = tmp_path / "voice.json"
        p.write_text(json.dumps({"titles": {"甲": 1.5}}), encoding="utf-8")
        monkeypatch.setattr(t, "CONFIG", p)
        assert t._title_durs() == {"甲": 1.5}
        p.write_text(json.dumps({"titles": {"乙": 2.0}}), encoding="utf-8")
        assert t._title_durs() == {"甲": 1.5}, "同一路径一个进程只读一次"

    def test_换路径读到新内容(self, tmp_path, monkeypatch):
        p1, p2 = tmp_path / "a.json", tmp_path / "b.json"
        p1.write_text(json.dumps({"titles": {"甲": 1.5}}), encoding="utf-8")
        p2.write_text(json.dumps({"titles": {"乙": 2.0}}), encoding="utf-8")
        monkeypatch.setattr(t, "CONFIG", p1)
        assert t._title_durs() == {"甲": 1.5}
        monkeypatch.setattr(t, "CONFIG", p2)
        assert t._title_durs() == {"乙": 2.0}


class TestProbeSpeakable:
    """probe 试音的合成文本必须按试音引擎的语法渲染拼音直注（审计 F13）——
    否则比音色/比引擎时喂进去的文本和真实 run 不是同一份，试音结论失效。
    变异：probe 改回 speakable(text) 默认引擎 → 本用例红。"""

    def test_probe按引擎kind渲染(self, tmp_path, monkeypatch):
        captured = {}

        class _Eng:
            kind = "indextts2"

            def __init__(self, cfg):
                pass

            def synthesize(self, text, dest, attempt, seed, emo_params=None):
                captured["text"] = text
                dest.write_bytes(b"x")

        empty_cfg_dir = tmp_path / "empty_cfg"
        empty_cfg_dir.mkdir()
        monkeypatch.setattr(paths, "CONFIG", empty_cfg_dir)

        cfg = tmp_path / "custom.json"
        cfg.write_text(
            json.dumps(
                {
                    "engine": "indextts2",
                    "model": "m",
                    "ref_audio": "r.wav",
                    "pinyin_injections": {"世界": "shi4jie4"},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(t, "Engine", _Eng)
        monkeypatch.setattr(t, "probe_duration", lambda p: 1.0)
        monkeypatch.setattr(t, "transcribe", lambda p: "世界")
        t.probe("世界", cfg, tmp_path / "out.wav")
        assert captured["text"] == "SHI4JIE4"


class TestCustomConfigTables:
    """传 `--config custom.json` 时（尤其无本机 voice.json 的环境），读音表/注入表/歌名表必须随传入配置生效。"""

    def test_无voice_json时run与probe与rerun_labels使用自定义config各表(self, tmp_path, monkeypatch, capsys):
        import shutil
        from pipeline import corrections, g2p

        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        shutil.copy2(paths.CONFIG / "voice.example.json", cfg_dir / "voice.example.json")
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)

        # 验证 paths.CONFIG 动态跟随（tts / corrections / g2p）
        assert t._active_config_path() == cfg_dir / "voice.json"
        assert corrections._voice_config_path() == cfg_dir / "voice.json"
        assert g2p._config_path() == cfg_dir / "voice.json"

        custom_cfg = tmp_path / "custom.json"
        base_tpl = json.loads((cfg_dir / "voice.example.json").read_text(encoding="utf-8"))
        base_tpl["engine"] = "qwen3_tts"
        base_tpl["model"] = "m"
        base_tpl["ref_audio"] = "r.wav"
        base_tpl["readings"] = {"私奔": "丝奔"}
        base_tpl["pinyin_injections"] = {"世界": "shi4jie4"}
        base_tpl["titles"] = {"LongCustomTitleAB": 0.5}
        custom_cfg.write_text(json.dumps(base_tpl, ensure_ascii=False, indent=2), encoding="utf-8")

        # 1. probe() 使用 custom.json 的 readings / injections / titles（LongCustomTitleAB 按 custom titles 豁免后 CER 归零）
        probed: list[str] = []

        class _ProbeEng:
            kind = "qwen3_tts"

            def __init__(self, cfg):
                self.cfg = cfg

            def synthesize(self, text, dest, attempt, seed, emo_params=None):
                probed.append(text)
                dest.write_bytes(b"RIFF")

        monkeypatch.setattr(t, "Engine", _ProbeEng)
        monkeypatch.setattr(t, "probe_duration", lambda p: 0.9)
        monkeypatch.setattr(t, "transcribe", lambda p: "丝奔世界 WrongCustomTitlXY")
        t.probe("私奔世界 LongCustomTitleAB", custom_cfg, tmp_path / "probe.wav")
        assert probed == ["丝奔shìjiè LongCustomTitleAB"]
        probe_out = capsys.readouterr().out
        assert "CER 0%" in probe_out or "回读差 0 音节" in probe_out

        # 2. run() + 期级 overlay 隔离：第 1 段走 custom 表与 title_durs（若未读到 titles，0.9s 会被判过短失败），
        #    第 2 段额外有期级注入且不串入第 1 段
        ep = tmp_path / "ep"
        (ep / "02-script.md").parent.mkdir(parents=True, exist_ok=True)
        (ep / "02-script.md").write_text(
            "## 段落 1\n\n配音：私奔看世界 LongCustomTitleAB。\n\n## 段落 2\n\n配音：另一段测试文本。\n",
            encoding="utf-8",
        )
        corrections.save_corrections_raw(
            ep,
            [
                {
                    "id": 1,
                    "segment": "2",
                    "word": "测试",
                    "action": "inject",
                    "target_tone3": "ce4shi4",
                    "applied": True,
                }
            ],
        )

        synthesized: list[str] = []

        class _RunEng:
            kind = "qwen3_tts"
            seed_offset = 0
            segment_seeds: dict = {}

            def __init__(self, cfg):
                self.cfg = cfg

            def synthesize(self, text, dest, attempt, seed, emo_params=None):
                synthesized.append(text)
                _write_wav(dest, [(1.0, 3000)])

        monkeypatch.setattr(t, "Engine", _RunEng)
        monkeypatch.setattr(t, "probe_duration", lambda p: 0.9 if len(synthesized) == 1 else t.expected_duration("另一段测试文本。"))
        monkeypatch.setattr(
            t,
            "transcribe",
            lambda p: "丝奔看世界 WrongCustomTitlXY" if len(synthesized) == 1 else "另一段测试文本",
        )
        monkeypatch.setattr(t, "_longest_gap", lambda p: 0.0)

        mf_path = t.run(ep, cfg_path=custom_cfg)
        err = capsys.readouterr().err
        assert "LongCustomTitleAB" not in err  # 已在 custom titles 实测，不虚报未实测 WARN
        mf = json.loads(mf_path.read_text(encoding="utf-8"))
        assert mf["segments"][0]["speakable"] == "丝奔看shìjiè LongCustomTitleAB。"
        assert mf["segments"][1]["speakable"] == "另一段cèshì文本。"

        # 3. rerun_labels() 同样认 custom_cfg；只改 custom_cfg 的 readings 后精确报受影响的段 1
        assert t.rerun_labels(ep, cfg_path=custom_cfg) == []
        base_tpl["readings"]["私奔"] = "思奔"
        custom_cfg.write_text(json.dumps(base_tpl, ensure_ascii=False, indent=2), encoding="utf-8")
        assert t.rerun_labels(ep, cfg_path=custom_cfg) == ["1"]

        # 退出作用域后全局表不受 custom_cfg 污染
        assert t._titles() == []

    def test_extends缺少voice_json时提示本机模板与云端同步命令(self, tmp_path, monkeypatch):
        import shutil

        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        shutil.copy2(paths.CONFIG / "voice.cloud.json", cfg_dir / "voice.cloud.json")
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)

        with pytest.raises(SystemExit) as exc:
            t.load_config(cfg_dir / "voice.cloud.json")
        msg = str(exc.value)
        assert "voice.example.json" in msg and "cloud push" in msg


class TestVoiceConfigGitIsolation:
    """config/voice.json 个人资产隔离与 voice.example.json 模板契约。"""

    def test_voice_json已忽略且不进git跟踪_example已跟踪且格式往返一致(self):
        import subprocess
        from pipeline import calibration, corrections

        ig = subprocess.run(["git", "-C", str(paths.ROOT), "check-ignore", "-q", "config/voice.json"], check=False)
        assert ig.returncode == 0, "config/voice.json 必须被 .gitignore 覆盖"
        ls_voice = subprocess.run(
            ["git", "-C", str(paths.ROOT), "ls-files", "config/voice.json"],
            capture_output=True, text=True, check=True,
        )
        assert ls_voice.stdout.strip() == "", "config/voice.json 不得被 git 跟踪"

        ex_path = paths.CONFIG / "voice.example.json"
        assert ex_path.is_file()
        ig_ex = subprocess.run(
            ["git", "-C", str(paths.ROOT), "check-ignore", "-q", "config/voice.example.json"], check=False
        )
        assert ig_ex.returncode != 0, "config/voice.example.json 不能被 .gitignore 忽略"
        ls_ex = subprocess.run(
            ["git", "-C", str(paths.ROOT), "ls-files", "config/voice.example.json"],
            capture_output=True, text=True, check=True,
        )
        assert ls_ex.stdout.strip() == "config/voice.example.json"

        raw = ex_path.read_bytes()
        cfg = json.loads(raw.decode("utf-8"))
        assert corrections._dump_voice_config(cfg, raw).encode("utf-8") == raw
        assert calibration._dump(cfg, raw).encode("utf-8") == raw

    def test_fresh_clone仅有example时纯函数可用而load_config显式引导创建(self, tmp_path, monkeypatch):
        import shutil

        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir()
        shutil.copy2(paths.CONFIG / "voice.example.json", cfg_dir / "voice.example.json")
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)
        monkeypatch.setattr(t, "CONFIG", cfg_dir / "voice.json")

        assert t.cer("八幡自爆", "八番自爆") == (0, 0.0)
        assert t.expected_duration("八幡自爆了") == pytest.approx(5 / t.CPM * 60)
        assert t.speakable("他站在那里。") == "他站在那里。"
        with pytest.raises(SystemExit, match="voice.example.json"):
            t.load_config()


# ---------------------------------------------------------------------------
# D87：句内死寂门禁 + 重配进度落盘
# ---------------------------------------------------------------------------


def _write_wav(path, parts, sr=24000):
    """parts = [(秒, 振幅)]；振幅 0 是静音段，3000 约 -20 dB 当「有声」。"""
    frames = []
    for secs, amp in parts:
        frames += [amp] * int(sr * secs)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes(struct.pack(f"<{len(frames)}h", *frames))


GAP = [(0.5, 3000), (3.0, 0), (0.2, 3000)]      # 念完 → 3 s 死寂 → 一声杂音（段 6 的形状）
CLEAN = [(1.2, 3000)]


class _GapEngine:
    """按 (文本, 种子) 决定出不出死寂：bad(text, seed) 为真就产出 GAP 形状。"""

    kind = "qwen3_tts"
    cfg = _FakeEngine.cfg
    seed_offset = 7
    segment_seeds: dict = {}

    def __init__(self, bad):
        self.bad = bad
        self.calls: list[tuple[str, int]] = []

    def synthesize(self, text, dest, attempt, seed=0, emo_params=None):
        self.calls.append((text, seed))
        _write_wav(dest, GAP if self.bad(text, seed) else CLEAN)


class TestInnerGapGate:
    def test_longest_gap_量句内最长静音(self, tmp_path):
        p = tmp_path / "a.wav"
        _write_wav(p, [(1.0, 3000), (2.5, 0), (1.0, 3000)])
        assert t._longest_gap(p) == pytest.approx(2.5, abs=0.06)
        _write_wav(p, [(2.0, 3000)])
        assert t._longest_gap(p) == 0.0
        # -55 dB 左右的底噪也算静音：段 6 那条尾巴正是这种「不是零」的静音
        _write_wav(p, [(0.5, 3000), (2.5, 50), (0.5, 3000)])
        assert t._longest_gap(p) >= 2.4

    def _quiet_qc(self, monkeypatch, text):
        monkeypatch.setattr(t, "transcribe", lambda _p: text)
        monkeypatch.setattr(t, "probe_duration", lambda _p: t.expected_duration(text))

    def test_死寂判不过并重试(self, tmp_path, monkeypatch):
        """回读、时长都过，只有句内死寂——必须判不过、换种子重试。
        变异：去掉 ok_gap → 第 1 次就收下，attempts == 1。"""
        text = "第一句话。"
        self._quiet_qc(monkeypatch, text)
        eng = _GapEngine(lambda _t, seed: seed == 7)
        take = t._render_one(eng, t.Segment(1, "1", text), tmp_path / "s.wav")
        assert take.attempts == 2 and eng.calls[1][1] != 7
        assert t._longest_gap(tmp_path / "s.wav") < t.MAX_INNER_GAP

    def test_三次都死寂不许经盲区豁免交出(self, tmp_path, monkeypatch):
        """时长达标会让 _best_take 当 ASR 盲区豁免挑一次交出去——死寂不是盲区。
        变异：去掉 _best_take 里的死寂排除 → 不抛错、交出 qc_skip 段。"""
        text = "第一句话。"
        monkeypatch.setattr(t, "transcribe", lambda _p: "完全不对的回读")
        monkeypatch.setattr(t, "_asr_backends", lambda: ("stub", None))
        monkeypatch.setattr(t, "probe_duration", lambda _p: t.expected_duration(text))
        with pytest.raises(SystemExit, match="句内静音"):
            t._render_one(_GapEngine(lambda *_: True), t.Segment(1, "1", text), tmp_path / "s.wav")

    def test_基准种子必出死寂时整段统一改用替代种子(self, tmp_path, monkeypatch):
        """第 2 句在基准种子 7 下死寂、换种子才过 → 回基准整段重排必然复现 →
        退到第一遍撞出来的替代种子，整段统一。变异：去掉兜底 → SystemExit。"""
        text = "第一句话。第二句话。"
        eng = _GapEngine(lambda txt, seed: "二" in txt and seed == 7)
        # 两句等长 → 同一估算时长；回读 = 引擎刚念的那句（只让死寂这一个判据起作用）
        monkeypatch.setattr(t, "transcribe", lambda _p: eng.calls[-1][0])
        monkeypatch.setattr(t, "probe_duration", lambda _p: t.expected_duration("第一句话。"))
        monkeypatch.setattr(t, "_pad_tail", lambda *a, **k: None)
        notes: list[str] = []
        monkeypatch.setattr(t, "_progress_note", notes.append)
        take = t.render_segment(eng, t.Segment(1, "1", text), tmp_path / "seg-01.wav")
        alt = take.seeds_used[0]
        # 进度备注不带段号（读取方给），拆句段标出第几句
        assert notes[0].startswith("第 2 句第 1 次不过：句内静音"), notes
        assert notes[-1] == f"基准种子 7 不达标，整段改用种子 {alt}", notes
        assert alt != 7 and take.seeds_used == [alt, alt], take.seeds_used
        assert [seed for _, seed in eng.calls[-2:]] == [alt, alt], "最后一遍整段都用替代种子"


class TestMultiVoiceSupport:
    """分段多音色机制：稿件 `音色:` 解析、配置继承与隔离、引擎档案缓存、拆句透传与段级增量复用。"""

    def _cfg(self, tmp_path) -> dict:
        ref_default = tmp_path / "default.wav"
        ref_a = tmp_path / "caocao.wav"
        ref_b = tmp_path / "liubei.wav"
        anc_default = tmp_path / "default_anchor.wav"
        for p in (ref_default, ref_a, ref_b, anc_default):
            p.write_bytes(b"RIFF fake")
        return {
            "engine": "qwen3_tts",
            "model": "fake-model",
            "ref_audio": str(ref_default),
            "icl_anchor_audio": str(anc_default),
            "icl_anchor_text": "默认中文锚点。",
            "lang_code": "zh",
            "seed_offset": 7,
            "emotions": {"平静叙述": {}},
            "speed": {"中": 1.0},
            "voices": {
                "_note": "双人测试",
                "caocao": {"ref_audio": str(ref_a)},
                "liubei": {"ref_audio": str(ref_b), "lang_code": "zh"},
            },
        }

    def test_解析音色字段支持全角半角与缺省(self, tmp_path):
        script = tmp_path / "02-script.md"
        script.write_text(
            "## 段落 1\n\n配音：第一句。\n音色: caocao\n\n"
            "## 段落 2\n\n配音：第二句。\n音色：liubei\n\n"
            "## 段落 3\n\n配音：第三句。\n",
            encoding="utf-8",
        )
        segs = t.parse_script(script)
        assert [s.voice for s in segs] == ["caocao", "liubei", None]

    def test_resolve_voice不继承顶层ICL锚点且表外报错(self, tmp_path):
        cfg = self._cfg(tmp_path)
        default_spec = t.resolve_voice(cfg, None)
        assert default_spec["icl_anchor_audio"] == cfg["icl_anchor_audio"]
        assert t.resolve_voice(cfg, "default") == default_spec
        assert t._voice_ref_key(cfg, "default") is None

        named_spec = t.resolve_voice(cfg, "caocao")
        assert named_spec["ref_audio"] == cfg["voices"]["caocao"]["ref_audio"]
        assert named_spec["icl_anchor_audio"] is None, "命名音色绝不能串入默认音色的 ICL 锚点"
        assert named_spec["icl_anchor_text"] is None
        assert named_spec["lang_code"] == "zh"

        with pytest.raises(SystemExit, match="不在 voice.json 的 voices 表内"):
            t.resolve_voice(cfg, "sunquan")

        bad_cfg = {**cfg, "voices": {"bad": {"ref_audio": "a.wav", "icl_anchor_audio": "b.wav"}}}
        with pytest.raises(SystemExit, match="成对配置"):
            t.resolve_voice(bad_cfg, "bad")

    def test_load_config跨_extends合并voices表(self, tmp_path, monkeypatch):
        monkeypatch.setattr(t.paths, "CONFIG", tmp_path)
        (tmp_path / "voice.json").write_text(json.dumps({
            "engine": "qwen3_tts",
            "model": "m1",
            "ref_audio": "data/default.wav",
            "voices": {"caocao": {"ref_audio": "data/caocao.wav"}},
        }), encoding="utf-8")
        (tmp_path / "voice.cloud.json").write_text(json.dumps({
            "_extends": "voice.json",
            "engine": "qwen3_tts_cuda",
            "voices": {"liubei": {"ref_audio": "data/liubei.wav"}},
        }), encoding="utf-8")
        merged = t.load_config(tmp_path / "voice.cloud.json")
        assert merged["engine"] == "qwen3_tts_cuda"
        assert set(merged["voices"]) == {"caocao", "liubei"}

    def test_cuda多音色按名缓存且不串默认ICL(self, tmp_path, monkeypatch):
        from pathlib import Path
        cfg = self._cfg(tmp_path)
        cfg["engine"] = "qwen3_tts_cuda"
        monkeypatch.setattr(t.paths, "ROOT", tmp_path)

        prompt_calls: list[tuple[str, bool]] = []
        gen_calls: list[dict] = []

        class FakeCudaModel:
            def create_voice_clone_prompt(self, *, ref_audio, ref_text=None, x_vector_only_mode=True):
                prompt_calls.append((Path(ref_audio).name, x_vector_only_mode))
                return {"ref_spk_embedding": f"emb:{Path(ref_audio).name}", "mode": x_vector_only_mode}

            def generate_voice_clone(self, **kw):
                gen_calls.append(kw)
                return ([np.full(2400, 0.1, dtype=np.float32)], 24000)

        monkeypatch.setattr(t, "_load_qwen3_cuda", lambda *_a, **_k: FakeCudaModel())
        monkeypatch.setattr(t, "_resolve_cloud_model", lambda m: m)
        eng = t.Engine(cfg)
        assert len(prompt_calls) == 2  # 默认音色：xvec + icl

        eng.synthesize("甲一。", tmp_path / "1.wav", attempt=1, seed=7, voice="caocao")
        eng.synthesize("甲二。", tmp_path / "2.wav", attempt=1, seed=7, voice="caocao")
        eng.synthesize("乙一。", tmp_path / "3.wav", attempt=1, seed=7, voice="liubei")
        eng.synthesize("默认。", tmp_path / "4.wav", attempt=1, seed=7)

        # caocao 连续用两次只提一次 prompt；liubei 提一次
        assert prompt_calls[2:] == [("caocao.wav", True), ("liubei.wav", True)]
        assert gen_calls[0]["voice_clone_prompt"]["ref_spk_embedding"] == "emb:caocao.wav"
        assert gen_calls[0]["x_vector_only_mode"] is True
        assert gen_calls[1]["voice_clone_prompt"] is gen_calls[0]["voice_clone_prompt"]
        assert gen_calls[2]["voice_clone_prompt"]["ref_spk_embedding"] == "emb:liubei.wav"
        assert gen_calls[3]["x_vector_only_mode"] is False

    def test_mlx多音色切换参考干声且不串默认ICL(self, tmp_path, monkeypatch):
        import types
        from pathlib import Path
        if "mlx.core" not in sys.modules:
            mlx_core = types.ModuleType("mlx.core")
            mlx_core.random = types.SimpleNamespace(seed=lambda _s: None)
            mlx_pkg = types.ModuleType("mlx")
            mlx_pkg.core = mlx_core
            monkeypatch.setitem(sys.modules, "mlx", mlx_pkg)
            monkeypatch.setitem(sys.modules, "mlx.core", mlx_core)
        cfg = self._cfg(tmp_path)
        monkeypatch.setattr(t.paths, "ROOT", tmp_path)
        seen: list[dict] = []

        class _R:
            audio = np.full(2400, 0.1, dtype=np.float32)
            sample_rate = 24000

        class FakeMlxModel:
            sample_rate = 24000

            def generate(self, **kw):
                seen.append(kw)
                yield _R()

        eng = t.Engine.__new__(t.Engine)
        eng.cfg = cfg
        eng.kind = "qwen3_tts"
        eng.model = FakeMlxModel()
        eng.lang_code = "zh"
        eng.ref_audio = cfg["ref_audio"]
        eng.use_icl = True
        eng._mlx_anchor_codes = object()
        eng._voice_profiles = {}

        eng._synthesize_mlx("吾观凡矢理高校。", attempt=1, seed=7, voice="caocao")
        eng._synthesize_mlx("吾乃凡夫。", attempt=1, seed=7, voice="liubei")
        assert [Path(c["ref_audio"]).name for c in seen] == ["caocao.wav", "liubei.wav"]
        assert all(c["lang_code"] == "chinese" for c in seen)

    def test_拆句段落透传voice到每一句并写入Take(self, tmp_path, monkeypatch):
        cfg = self._cfg(tmp_path)
        seen_voices: list[str | None] = []
        last_texts: list[str] = []

        class FakeEngine:
            kind = "qwen3_tts"
            seed_offset = 7
            segment_seeds: dict = {}

            def __init__(self, c):
                self.cfg = c

            def synthesize(self, text, dest, attempt, seed, emo_params=None, voice=None):
                seen_voices.append(voice)
                last_texts.append(text)
                _write_wav(dest, [(t.expected_duration(text), 4000)])
                return 24000

        monkeypatch.setattr(t, "transcribe", lambda _p: last_texts[-1])
        monkeypatch.setattr(t, "probe_duration", lambda _p: t.expected_duration(last_texts[-1]))
        monkeypatch.setattr(t, "_pad_tail", lambda *a, **k: None)

        seg = t.Segment(1, "1", "第一句话。第二句话。", voice="caocao")
        take = t.render_segment(FakeEngine(cfg), seg, tmp_path / "seg-01.wav")
        assert seen_voices == ["caocao", "caocao"]
        assert take.voice == "caocao"
        assert take.voice_ref == t._voice_ref_key(cfg, "caocao")

    def test_段级复用仅重做音色或参考变动的段(self, tmp_path):
        cfg = self._cfg(tmp_path)
        out = tmp_path / "03-audio"
        out.mkdir()
        for i in (1, 2, 3):
            (out / f"seg-0{i}.wav").write_bytes(b"RIFF fake")

        segs = [
            t.Segment(1, "1", "甲句。", voice="caocao"),
            t.Segment(2, "2", "乙句。", voice="liubei"),
            t.Segment(3, "3", "默句。", voice=None),
        ]
        old_mf = {
            **t._voice_fingerprint(cfg),
            "segments": [
                {
                    "index": 1, "label": "1", "text": "甲句。", "file": "seg-01.wav",
                    "duration": 1.0, "cer": 0.0, "attempts": 1,
                    "speakable": t.speakable("甲句。"), "synth_logic": t.SYNTH_LOGIC_VERSION,
                    "voice": "caocao", "voice_ref": t._voice_ref_key(cfg, "caocao"),
                    "pause_after": 1.08,
                },
                {
                    "index": 2, "label": "2", "text": "乙句。", "file": "seg-02.wav",
                    "duration": 1.0, "cer": 0.0, "attempts": 1,
                    "speakable": t.speakable("乙句。"), "synth_logic": t.SYNTH_LOGIC_VERSION,
                    "voice": "liubei", "voice_ref": t._voice_ref_key(cfg, "liubei"),
                    "pause_after": 1.08,
                },
                {
                    "index": 3, "label": "3", "text": "默句。", "file": "seg-03.wav",
                    "duration": 1.0, "cer": 0.0, "attempts": 1,
                    "speakable": t.speakable("默句。"), "synth_logic": t.SYNTH_LOGIC_VERSION,
                    "voice": None, "voice_ref": None,
                    "pause_after": 0.72,
                },
            ],
        }
        # 1. 全部未变 → 全部复用
        assert set(t._reusable(old_mf, segs, out, cfg)) == {1, 2, 3}

        # 2. 只换段 1 音色 caocao → liubei → 仅段 1 失效
        segs_swap = [t.Segment(1, "1", "甲句。", voice="liubei"), segs[1], segs[2]]
        assert set(t._reusable(old_mf, segs_swap, out, cfg)) == {2, 3}

        # 3. 只换配置里 caocao 的 ref_audio → 仅用 caocao 的段 1 失效
        cfg_caocao_v2 = {
            **cfg,
            "voices": {**cfg["voices"], "caocao": {"ref_audio": str(tmp_path / "caocao_v2.wav")}},
        }
        assert set(t._reusable(old_mf, segs, out, cfg_caocao_v2)) == {2, 3}

        # 4. 段 3 在 None ↔ "default" 间切换仍等价复用
        segs_default_equiv = [segs[0], segs[1], t.Segment(3, "3", "默句。", voice="default")]
        assert set(t._reusable(old_mf, segs_default_equiv, out, cfg)) == {1, 2, 3}

        # 4. 只换顶层默认 ref_audio → 仅默认音色段 3 失效，命名音色段 1/2 照常复用
        cfg_def_v2 = {**cfg, "ref_audio": str(tmp_path / "default_v2.wav")}
        assert set(t._reusable(old_mf, segs, out, cfg_def_v2)) == {1, 2}

    def test_probe_voice与ref互斥(self, tmp_path):
        from pathlib import Path
        with pytest.raises(SystemExit, match="互斥"):
            t.probe("你好。", None, tmp_path / "out.wav", ref=Path("a.wav"), voice="caocao")

    def test_每音色专属cpm生效于时长门禁(self, tmp_path, monkeypatch):
        """慢腔音色（如 155 CPM）念 7 字需 ~3.3s，用全局 257 CPM 会被 2.0× 上限误杀，
        配置该音色 cpm 后估算为 2.71s（1.22×）正常通过；非法 cpm 直接报错。"""
        cfg = self._cfg(tmp_path)
        cfg["voices"]["caocao"]["cpm"] = 155
        assert t.resolve_voice(cfg, "caocao")["cpm"] == 155.0
        assert t.resolve_voice(cfg, "liubei")["cpm"] is None

        bad_cfg = {**cfg, "voices": {"bad": {"ref_audio": "a.wav", "cpm": 0}}}
        with pytest.raises(SystemExit, match="必须大于 0"):
            t.resolve_voice(bad_cfg, "bad")

        text = "吾心有所属，久矣。"  # 7 个汉字
        assert t.expected_duration(text, cpm=155) == pytest.approx(7 / 155 * 60, abs=1e-3)

        class FakeSlowEngine:
            kind = "qwen3_tts"
            seed_offset = 7
            segment_seeds: dict = {}

            def __init__(self, c):
                self.cfg = c

            def synthesize(self, txt, dest, attempt, seed, emo_params=None, voice=None):
                _write_wav(dest, [(3.3, 4000)])
                return 24000

        monkeypatch.setattr(t, "transcribe", lambda _p: text)
        monkeypatch.setattr(t, "probe_duration", lambda _p: 3.3)
        monkeypatch.setattr(t, "CPM", 257)

        # 未配音色 cpm 时 3.3s / 1.63s = 2.02× 超限；配了 155 CPM 后 3.3s / 2.71s = 1.22× 一次过
        take = t._render_one(
            FakeSlowEngine(cfg), t.Segment(1, "1", text, voice="caocao"), tmp_path / "s.wav"
        )
        assert take.attempts == 1 and take.voice == "caocao"

        with pytest.raises(SystemExit, match="时长"):
            t._render_one(
                FakeSlowEngine(cfg), t.Segment(2, "2", text, voice="liubei"), tmp_path / "s2.wav"
            )


class TestTurnGapAndPause:
    """多音色对话换人停顿（turn_gap）与段级显式 `停顿:` 字段 + 原地无损重垫。"""

    def test_parse_pause_value_格式与边界(self):
        assert t.parse_pause_value("0") == 0.0
        assert t.parse_pause_value("0.35") == 0.35
        assert t.parse_pause_value("1.5s") == 1.5
        assert t.parse_pause_value("1.5S") == 1.5
        assert t.parse_pause_value(" 1.25 秒 ") == 1.25
        assert t.parse_pause_value("3.0") == 3.0

        for bad in ("-0.1", "3.01", "abc", "", "nan", "inf"):
            with pytest.raises(ValueError):
                t.parse_pause_value(bad)

    def test_parse_script_解析停顿与非法拒止(self, tmp_path):
        md = tmp_path / "02-script.md"
        md.write_text(
            "## 段落 1\n\n音色: caocao\n停顿: 1.5\n配音：第一段。\n\n"
            "## 段落 2\n\n音色：liubei\n停顿：0.35秒\n配音：第二段。\n\n"
            "## 段落 3\n\n音色: caocao\n配音：第三段。\n",
            encoding="utf-8",
        )
        segs = t.parse_script(md)
        assert [s.pause for s in segs] == [1.5, 0.35, None]

        bad = tmp_path / "bad.md"
        bad.write_text("## 段落 1\n\n停顿: 9.9\n配音：越界。\n", encoding="utf-8")
        with pytest.raises(SystemExit, match="停顿"):
            t.parse_script(bad)

    def test_resolve_tail_pause_优先级与配置覆盖(self, monkeypatch):
        monkeypatch.setattr(t, "_para_gap", lambda: 0.72)
        monkeypatch.setattr(t, "_turn_gap", lambda: 1.08)

        s_def1 = t.Segment(1, "1", "甲")
        s_def2 = t.Segment(2, "2", "乙", voice="default")
        s_cao = t.Segment(3, "3", "丙", voice="caocao")
        s_liu = t.Segment(4, "4", "丁", voice="liubei")
        s_cao_explicit = t.Segment(5, "5", "戊", voice="caocao", pause=0.35)
        s_last_explicit = t.Segment(6, "6", "己", voice="liubei", pause=1.6)

        # 同人（含 None vs default 等价）→ para_gap
        assert t.resolve_tail_pause(s_def1, s_def2) == 0.72
        assert t.resolve_tail_pause(s_cao, s_cao) == 0.72
        # 换人 → turn_gap
        assert t.resolve_tail_pause(s_cao, s_liu) == 1.08
        assert t.resolve_tail_pause(s_cao, s_def1) == 1.08
        # 全片末段 → para_gap
        assert t.resolve_tail_pause(s_cao, None) == 0.72
        # 显式 `停顿:` 覆盖换人停顿与末段默认
        assert t.resolve_tail_pause(s_cao_explicit, s_liu) == 0.35
        assert t.resolve_tail_pause(s_last_explicit, None) == 1.6

    def test_repad_tail_无损重垫尾静音_语音本体逐采样不变(self, tmp_path):
        import struct
        import wave

        p = tmp_path / "seg.wav"
        sr = 24000
        _write_wav(p, [(0.5, 4000)], sr=sr)
        with wave.open(str(p)) as w:
            body_raw = w.readframes(w.getnframes())
            body_samples = list(struct.unpack(f"<{len(body_raw)//2}h", body_raw))

        t._pad_tail(p, 0.72)
        t._repad_tail(p, 0.72, 1.50)
        with wave.open(str(p)) as w:
            n = w.getnframes()
            got = list(struct.unpack(f"<{n}h", w.readframes(n)))
        assert len(got) == len(body_samples) + int(round(sr * 1.50))
        assert got[: len(body_samples)] == body_samples
        assert all(x == 0 for x in got[len(body_samples) :])

        t._repad_tail(p, 1.50, 0.30)
        with wave.open(str(p)) as w:
            n = w.getnframes()
            got2 = list(struct.unpack(f"<{n}h", w.readframes(n)))
        assert len(got2) == len(body_samples) + int(round(sr * 0.30))
        assert got2[: len(body_samples)] == body_samples

        t._repad_tail(p, 0.30, 0.0)
        with wave.open(str(p)) as w:
            n = w.getnframes()
            got3 = list(struct.unpack(f"<{n}h", w.readframes(n)))
        assert got3 == body_samples

    def test_render_segment_单句与多句均按指定pause补尾并落盘pause_after(self, tmp_path, monkeypatch):
        import wave

        class FakeEng:
            kind = "qwen3_tts"
            seed_offset = 0
            segment_seeds: dict = {}
            cfg = {
                "engine": "qwen3_tts",
                "model": "m",
                "emotions": {"平静叙述": {}},
                "speed": {"中": 1.0},
            }

            def synthesize(self, txt, dest, attempt, seed, emo_params=None, voice=None):
                _write_wav(dest, [(1.0, 4000)], sr=24000)
                return 24000

        monkeypatch.setattr(t, "transcribe", lambda _p: "第一句。")
        monkeypatch.setattr(
            t, "probe_duration",
            lambda p: wave.open(str(p)).getnframes() / 24000.0,
        )
        monkeypatch.setattr(t, "expected_duration", lambda _txt, cpm=None: 1.0)

        p1 = tmp_path / "seg-01.wav"
        tk1 = t.render_segment(FakeEng(), t.Segment(1, "1", "第一句。", pause=1.45), p1)
        assert tk1.pause_after == 1.45
        assert tk1.duration == pytest.approx(2.45, abs=0.01)

        monkeypatch.setattr(t, "transcribe", lambda _p: "第一句。")
        p2 = tmp_path / "seg-02.wav"
        tk2 = t.render_segment(
            FakeEng(), t.Segment(2, "2", "第一句。第一句。", pause=1.20), p2
        )
        assert tk2.pause_after == 1.20
        assert tk2.duration == pytest.approx(1.0 + t.SENT_GAP + 1.0 + 1.20, abs=0.02)

    def test_run_换人自动turn_gap_改停顿原地repad不启引擎(self, tmp_path, monkeypatch):
        import wave

        ep = tmp_path / "ep"
        ep.mkdir()
        script = ep / "02-script.md"
        script.write_text(
            "## 段落 1\n\n音色: caocao\n配音：吾观凡矢理高校。\n\n"
            "## 段落 2\n\n音色: liubei\n停顿: 1.6\n配音：吾乃凡夫。\n\n"
            "## 段落 3\n\n音色: caocao\n配音：非英雄也。\n",
            encoding="utf-8",
        )
        ref_a = tmp_path / "caocao.wav"
        ref_b = tmp_path / "liubei.wav"
        _write_wav(ref_a, [(0.2, 1000)])
        _write_wav(ref_b, [(0.2, 1000)])
        cfg_file = tmp_path / "voice.json"
        cfg_file.write_text(json.dumps({
            "engine": "qwen3_tts",
            "model": "fake-model",
            "ref_audio": str(ref_a),
            "voices": {
                "caocao": {"ref_audio": str(ref_a)},
                "liubei": {"ref_audio": str(ref_b)},
            },
            "emotions": {"平静叙述": {}},
            "speed": {"中": 1.0},
        }), encoding="utf-8")

        monkeypatch.setattr(t.paths, "require_data", lambda: None)
        monkeypatch.setattr(t, "_para_gap", lambda: 0.72)
        monkeypatch.setattr(t, "_turn_gap", lambda: 1.08)
        monkeypatch.setattr(
            t, "probe_duration",
            lambda p: wave.open(str(p)).getnframes() / 24000.0,
        )

        class DummyEng:
            def __init__(self, cfg):
                self.cfg = cfg

        seen_pauses: list[tuple[str, float | None]] = []

        def fake_render(eng, seg, dest):
            seen_pauses.append((seg.label, seg.pause))
            p = seg.pause if seg.pause is not None else 0.72
            _write_wav(dest, [(1.0, 4000)], sr=24000)
            t._pad_tail(dest, p)
            return t.Take(
                seg.index, seg.label, seg.text, dest.name,
                round(1.0 + p, 3), 0.0, 1,
                speakable=t.speakable(seg.text, "qwen3_tts"),
                synth_logic=t.SYNTH_LOGIC_VERSION,
                seed_pins=[None],
                voice=seg.voice,
                voice_ref=t._voice_ref_key(eng.cfg, seg.voice),
                pause_after=p,
            )

        monkeypatch.setattr(t, "Engine", DummyEng)
        monkeypatch.setattr(t, "render_segment", fake_render)

        mf_path = t.run(ep, cfg_path=cfg_file)
        assert seen_pauses == [("1", 1.08), ("2", 1.6), ("3", 0.72)]
        mf1 = json.loads(mf_path.read_text(encoding="utf-8"))
        assert [s["pause_after"] for s in mf1["segments"]] == [1.08, 1.6, 0.72]
        assert [s["duration"] for s in mf1["segments"]] == [2.08, 2.6, 1.72]

        # 仅改段落 2 的 `停顿: 1.6` → `0.4`，二次运行绝不能实例化 Engine 或调用 render_segment
        script.write_text(
            "## 段落 1\n\n音色: caocao\n配音：吾观凡矢理高校。\n\n"
            "## 段落 2\n\n音色: liubei\n停顿: 0.4\n配音：吾乃凡夫。\n\n"
            "## 段落 3\n\n音色: caocao\n配音：非英雄也。\n",
            encoding="utf-8",
        )

        def boom(*_a, **_kw):
            raise AssertionError("仅调整停顿时不应重跑 TTS 引擎")

        monkeypatch.setattr(t, "Engine", boom)
        monkeypatch.setattr(t, "render_segment", boom)

        t.run(ep, cfg_path=cfg_file)
        mf2 = json.loads(mf_path.read_text(encoding="utf-8"))
        assert [s["pause_after"] for s in mf2["segments"]] == [1.08, 0.4, 0.72]
        assert [s["duration"] for s in mf2["segments"]] == [2.08, 1.4, 1.72]
        assert mf2["total_duration"] == pytest.approx(5.2, abs=1e-3)

    def test_reusable_旧manifest缺pause_after时加停顿触发重做_不加照常复用(self, tmp_path):
        out_dir = tmp_path / "03-audio"
        out_dir.mkdir()
        _write_wav(out_dir / "seg-01.wav", [(1.0, 2000)])
        _write_wav(out_dir / "seg-02.wav", [(1.0, 2000)])
        cfg = {"engine": "qwen3_tts", "model": "m", "ref_audio": "r.wav"}
        old = {
            **t._voice_fingerprint(cfg),
            "segments": [
                {"index": 1, "label": "1", "text": "一", "file": "seg-01.wav",
                 "duration": 1.72, "cer": 0.0, "attempts": 1, "speakable": "一"},
                {"index": 2, "label": "2", "text": "二", "file": "seg-02.wav",
                 "duration": 1.72, "cer": 0.0, "attempts": 1, "speakable": "二"},
            ],
        }
        # 旧稿不带停顿 → 全复用
        done_plain = t._reusable(
            old, [t.Segment(1, "1", "一"), t.Segment(2, "2", "二")], out_dir, cfg
        )
        assert set(done_plain) == {1, 2}
        # 给段落 1 显式加上停顿 → 仅段落 1 失效重做，段落 2 照常复用
        done_paused = t._reusable(
            old,
            [t.Segment(1, "1", "一", pause=1.5), t.Segment(2, "2", "二")],
            out_dir,
            cfg,
        )
        assert set(done_paused) == {2}

    def test_P0_1_旧多音色manifest无pause_after时换人段不静默跳过(self, tmp_path):
        """P0-1：旧多音色 manifest 缺 pause_after 时，换人段需要 turn_gap != para_gap，
        不可静默复用留在旧 0.72s；末段 target_pause == para_gap 照常复用。"""
        out_dir = tmp_path / "03-audio"
        out_dir.mkdir()
        _write_wav(out_dir / "seg-01.wav", [(1.0, 2000)])
        _write_wav(out_dir / "seg-02.wav", [(1.0, 2000)])
        cfg = {
            "engine": "qwen3_tts",
            "model": "m",
            "ref_audio": "r.wav",
            "lang_code": "zh",
            "voices": {"a": {"ref_audio": "a.wav"}, "b": {"ref_audio": "b.wav"}},
        }
        old = {
            **t._voice_fingerprint(cfg),
            "segments": [
                {
                    "index": 1, "label": "1", "text": "甲", "file": "seg-01.wav",
                    "duration": 1.72, "cer": 0.0, "attempts": 1, "speakable": "甲",
                    "voice": "a", "voice_ref": t._voice_ref_key(cfg, "a"),
                },
                {
                    "index": 2, "label": "2", "text": "乙", "file": "seg-02.wav",
                    "duration": 1.72, "cer": 0.0, "attempts": 1, "speakable": "乙",
                    "voice": "b", "voice_ref": t._voice_ref_key(cfg, "b"),
                },
            ],
        }
        done = t._reusable(
            old,
            [t.Segment(1, "1", "甲", voice="a"), t.Segment(2, "2", "乙", voice="b")],
            out_dir,
            cfg,
        )
        assert 1 not in done, "换人段缺 pause_after 不应静默复用"
        assert 2 in done, "末段目标停顿等于 para_gap，可安全复用"

    def test_P0_2_redo严守只动点名段契约不顺手repad其他段(self, tmp_path, monkeypatch, capsys):
        """P0-2：--redo 2 时，即使段 1 改了 `停顿: 2.0`，也不能原地覆写 seg-01.wav（绕过 attic）。"""
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        ep = tmp_path / "ep"
        out_dir = ep / "03-audio"
        out_dir.mkdir(parents=True)
        cfg = {
            "engine": "qwen3_tts",
            "model": "m",
            "ref_audio": "r.wav",
            "lang_code": "zh",
            "emotions": {"平静叙述": {}},
            "speed": {"中": 1.0},
        }
        cfg_file = tmp_path / "voice.json"
        cfg_file.write_text(json.dumps(cfg), encoding="utf-8")

        wav1 = out_dir / "seg-01.wav"
        wav2 = out_dir / "seg-02.wav"
        _write_wav(wav1, [(1.0, 3000), (0.72, 0)])
        _write_wav(wav2, [(1.0, 3000), (0.72, 0)])
        orig_wav1_bytes = wav1.read_bytes()

        (ep / "02-script.md").write_text(
            "## 段落 1\n\n停顿: 2.0\n配音：第一段。\n\n"
            "## 段落 2\n\n配音：第二段。\n",
            encoding="utf-8",
        )
        orig_vo_hash = "old_hash_1234567"
        (out_dir / "manifest.json").write_text(
            json.dumps({
                "script_vo_hash": orig_vo_hash,
                **t._voice_fingerprint(cfg),
                "segments": [
                    {"index": 1, "label": "1", "text": "第一段。", "file": "seg-01.wav",
                     "duration": 1.72, "cer": 0.0, "attempts": 1,
                     "speakable": t.speakable("第一段。"), "pause_after": 0.72},
                    {"index": 2, "label": "2", "text": "第二段。", "file": "seg-02.wav",
                     "duration": 1.72, "cer": 0.0, "attempts": 1,
                     "speakable": t.speakable("第二段。"), "pause_after": 0.72},
                ],
            }),
            encoding="utf-8",
        )

        class FakeEng:
            kind = "qwen3_tts"
            def __init__(self, c): self.cfg = c

        def fake_render(eng, seg, dest):
            _write_wav(dest, [(1.0, 3000), (seg.pause or 0.72, 0)])
            return t.Take(seg.index, seg.label, seg.text, dest.name, 1.72, 0.0, 1,
                          speakable=t.speakable(seg.text), pause_after=seg.pause)

        monkeypatch.setattr(t, "Engine", FakeEng)
        monkeypatch.setattr(t, "render_segment", fake_render)

        t.run(ep, cfg_path=cfg_file, redo=["2"])
        assert wav1.read_bytes() == orig_wav1_bytes, "--redo 2 不许改动未点名的 seg-01.wav"
        mf = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        assert mf["segments"][0]["pause_after"] == 0.72
        assert mf["script_vo_hash"] == orig_vo_hash, "R2-P2-1：存在被跳过重垫的段时不能提前刷新 script_vo_hash"
        assert "未原地重垫" in capsys.readouterr().err

    def test_P0_3_云端期本地仅调停顿原地repad放行并保留原引擎指纹(self, tmp_path, monkeypatch):
        """P0-3：云端 qwen3_tts_cuda 产出的 manifest 在本地默认 qwen3_tts 配置下仅改停顿，
        放行零合成原地重垫且保留顶层 engine/model 与 _mixed_engine；若同时改了台词则仍拦住。"""
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        ep = tmp_path / "ep"
        out_dir = ep / "03-audio"
        out_dir.mkdir(parents=True)
        cloud_cfg = {
            "engine": "qwen3_tts_cuda",
            "model": "/remote/Qwen3",
            "ref_audio": "r.wav",
            "lang_code": "zh",
            "emotions": {"平静叙述": {}},
            "speed": {"中": 1.0},
        }
        local_cfg = {**cloud_cfg, "engine": "qwen3_tts", "model": "mlx/Qwen3"}
        local_cfg_file = tmp_path / "voice.json"
        local_cfg_file.write_text(json.dumps(local_cfg), encoding="utf-8")

        wav1 = out_dir / "seg-01.wav"
        _write_wav(wav1, [(1.0, 3500), (0.72, 0)])
        (ep / "02-script.md").write_text("## 段落 1\n\n停顿: 1.5\n配音：云端段。\n", encoding="utf-8")
        (out_dir / "manifest.json").write_text(
            json.dumps({
                **t._voice_fingerprint(cloud_cfg),
                "_mixed_engine": {"qwen3_tts_cuda": [1]},
                "segments": [
                    {"index": 1, "label": "1", "text": "云端段。", "file": "seg-01.wav",
                     "duration": 1.72, "cer": 0.0, "attempts": 1,
                     "speakable": t.speakable("云端段。", "qwen3_tts_cuda"),
                     "pause_after": 0.72},
                ],
            }),
            encoding="utf-8",
        )
        monkeypatch.setattr(t, "Engine", lambda *a, **k: pytest.fail("纯 repad 不应启动本地模型"))
        monkeypatch.setattr(t, "probe_duration", lambda p: round(len(p.read_bytes()[:-44]) / (2 * 24000), 3))

        t.run(ep, cfg_path=local_cfg_file)
        mf = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        assert mf["engine"] == "qwen3_tts_cuda"
        assert mf["model"] == "/remote/Qwen3"
        assert mf["_mixed_engine"] == {"qwen3_tts_cuda": [1]}
        assert mf["segments"][0]["pause_after"] == 1.5
        assert mf["segments"][0]["duration"] == pytest.approx(2.5, abs=0.01)

        # 同时改动文本（需要真合成）时，引擎守卫必须照旧拦住
        (ep / "02-script.md").write_text("## 段落 1\n\n停顿: 1.8\n配音：改了正文。\n", encoding="utf-8")
        with pytest.raises(SystemExit, match="引擎/模型变了"):
            t.run(ep, cfg_path=local_cfg_file)

    def test_P0_5与P2_2与P2_3_块截断_空值重复拦截_跨前景音乐不加turn_gap与负零归一(self, tmp_path):
        # 1. 块边界在 ## 音乐段 截断，且前景音乐段隔开的两段不同音色不触发 turn_gap
        p = tmp_path / "music_gap.md"
        p.write_text(
            "## 段落 1\n\n音色: caocao\n配音：甲。\n\n"
            "## 音乐段 M1\n停顿: 2.5\n音色: liubei\n音乐: `曲` 00:00-00:20\n\n"
            "## 段落 2\n\n音色: liubei\n配音：乙。\n\n"
            "## 音乐段 B1\n状态: 背景铺底\n音乐: `曲` 00:20\n\n"
            "## 段落 3\n\n音色: caocao\n停顿: -0.0\n配音：丙。\n",
            encoding="utf-8",
        )
        segs = t.parse_script(p)
        assert [(s.label, s.voice, s.pause, s.followed_by_music) for s in segs] == [
            ("1", "caocao", None, True),
            ("2", "liubei", None, False),
            ("3", "caocao", 0.0, False),
        ]
        import math as _m
        assert _m.copysign(1.0, segs[2].pause) > 0, "-0.0 必须归一为正 0.0"
        assert t.resolve_tail_pause(segs[0], segs[1]) == 0.72, "隔着前景音乐段不应按紧接换人补 turn_gap"
        assert t.resolve_tail_pause(segs[1], segs[2]) == 1.08, "背景铺底块不阻断换人 turn_gap"

        # 2. 空值不跨行吞噬、重复字段报错
        for bad_md, pat in [
            ("## 段落 1\n\n音色:\n配音：甲。\n", "为空"),
            ("## 段落 1\n\n停顿:\n配音：甲。\n", "停顿"),
            ("## 段落 1\n\n音色: a\n音色: b\n配音：甲。\n", "重复声明"),
            ("## 段落 1\n\n停顿: 1.0\n停顿: 1.5\n配音：甲。\n", "重复声明"),
        ]:
            bp = tmp_path / "bad.md"
            bp.write_text(bad_md, encoding="utf-8")
            with pytest.raises(SystemExit, match=pat):
                t.parse_script(bp)

    def test_P1_1与P1_2与P1_4_指纹覆盖锚点文本语种_extends字段级合并与非法cpm锚点拦截(self, tmp_path, monkeypatch):
        monkeypatch.setattr(t.paths, "CONFIG", tmp_path)
        # P1-2: _extends 字段级合并 voices（子配置只覆盖 cpm 时保留基配置 ref_audio 与锚点）
        base_f = tmp_path / "voice.json"
        cloud_f = tmp_path / "voice.cloud.json"
        base_f.write_text(json.dumps({
            "engine": "qwen3_tts", "model": "m1", "ref_audio": "base.wav", "lang_code": "zh",
            "voices": {
                "caocao": {
                    "ref_audio": "caocao.wav",
                    "icl_anchor_audio": "caocao_anc.wav",
                    "icl_anchor_text": "锚点原文",
                    "cpm": 155,
                }
            },
        }, ensure_ascii=False), encoding="utf-8")
        cloud_f.write_text(json.dumps({
            "_extends": "voice.json",
            "engine": "qwen3_tts_cuda",
            "voices": {"caocao": {"cpm": 175}},
        }, ensure_ascii=False), encoding="utf-8")
        merged = t.load_config(cloud_f)
        assert merged["voices"]["caocao"]["ref_audio"] == "caocao.wav"
        assert merged["voices"]["caocao"]["icl_anchor_audio"] == "caocao_anc.wav"
        assert merged["voices"]["caocao"]["cpm"] == 175

        # P1-1: _voice_ref_key 随 icl_anchor_text / lang_code / ref_text 变化而变
        k0 = t._voice_ref_key(merged, "caocao")
        m_text = copy.deepcopy(merged); m_text["voices"]["caocao"]["icl_anchor_text"] = "改了锚点字"
        m_lang = copy.deepcopy(merged); m_lang["voices"]["caocao"]["lang_code"] = "ja"
        m_rt = copy.deepcopy(merged); m_rt["voices"]["caocao"]["ref_text"] = "参考转录"
        assert len({k0, t._voice_ref_key(m_text, "caocao"), t._voice_ref_key(m_lang, "caocao"), t._voice_ref_key(m_rt, "caocao")}) == 4

        # P1-4: bool / NaN / Inf cpm 与纯空白锚点与保留键 default 均被拒绝
        for bad_cpm in (True, False, float("nan"), float("inf"), float("-inf"), 0, -5):
            with pytest.raises(ValueError):
                t.expected_duration("测试文本", cpm=bad_cpm)
            bad_cfg = {**merged, "voices": {"v": {"ref_audio": "v.wav", "cpm": bad_cpm}}}
            with pytest.raises(SystemExit):
                t.resolve_voice(bad_cfg, "v")

        ws_anc = {**merged, "voices": {"v": {"ref_audio": "v.wav", "icl_anchor_audio": "   ", "icl_anchor_text": "有字"}}}
        with pytest.raises(SystemExit, match="成对配置"):
            t.resolve_voice(ws_anc, "v")

        reserved_cfg = {**merged, "voices": {"default": {"ref_audio": "x.wav"}}}
        with pytest.raises(SystemExit, match="保留键"):
            t.resolve_voice(reserved_cfg, "default")
        bad_default_file = tmp_path / "bad_default.json"
        bad_default_file.write_text(json.dumps(reserved_cfg), encoding="utf-8")
        with pytest.raises(SystemExit, match="保留键"):
            t.load_config(bad_default_file)

    def test_P1_5_probe透传voice与命名音色自带ICL档案构建(self, tmp_path, monkeypatch):
        ref_def = tmp_path / "def.wav"; ref_def.write_bytes(b"0")
        ref_cc = tmp_path / "cc.wav"; ref_cc.write_bytes(b"0")
        anc_cc = tmp_path / "cc_anc.wav"; anc_cc.write_bytes(b"0")
        cfg = {
            "engine": "qwen3_tts_cuda",
            "model": "m",
            "ref_audio": str(ref_def),
            "lang_code": "zh",
            "voices": {
                "caocao": {
                    "ref_audio": str(ref_cc),
                    "icl_anchor_audio": str(anc_cc),
                    "icl_anchor_text": "曹操锚点句",
                }
            },
        }
        cfg_file = tmp_path / "voice.json"
        cfg_file.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        # 1. probe --voice 透传 voice 到 Engine.synthesize，且拦截未知音色
        seen: list[tuple[str, str | None]] = []

        class FakeProbeEng:
            kind = "qwen3_tts_cuda"
            def __init__(self, c): self.cfg = c
            def synthesize(self, text, dest, attempt, seed, emo_params=None, voice=None):
                seen.append((text, voice))
                _write_wav(dest, [(1.0, 2000)])
                return 24000

        with monkeypatch.context() as mp:
            mp.setattr(t, "Engine", FakeProbeEng)
            mp.setattr(t, "probe_duration", lambda _p: 1.0)
            mp.setattr(t, "transcribe", lambda _p: "试音测试")
            t.probe("试音测试", cfg_file, tmp_path / "out.wav", voice="caocao")
            assert seen == [("试音测试", "caocao")]

            with pytest.raises(SystemExit, match="不在 voice.json 的 voices 表内"):
                t.probe("试音测试", cfg_file, tmp_path / "out.wav", voice="ghost")

        # 2. CUDA 命名音色自带 ICL：xvec 用 ref_cc，icl 用 anc_cc + 锚点文本，且按名缓存
        prompt_calls: list[dict] = []

        class FakeCudaModel:
            def create_voice_clone_prompt(self, **kw):
                prompt_calls.append(kw)
                return [{"ref_spk_embedding": f"emb:{kw['ref_audio']}", "x_vector_only_mode": kw["x_vector_only_mode"]}]

        eng = t.Engine.__new__(t.Engine)
        eng.kind = "qwen3_tts_cuda"
        eng.cfg = cfg
        eng.model = FakeCudaModel()
        eng._voice_profiles = {}
        prof1 = eng._get_voice_profile("caocao")
        prof2 = eng._get_voice_profile("caocao")
        assert prof1 is prof2 and prof1["use_icl"] is True
        assert len(prompt_calls) == 2
        assert prompt_calls[0]["x_vector_only_mode"] is True and prompt_calls[0]["ref_audio"] == str(ref_cc.resolve())
        assert prompt_calls[1]["x_vector_only_mode"] is False and prompt_calls[1]["ref_audio"] == str(anc_cc.resolve())
        assert prompt_calls[1]["ref_text"] == "曹操锚点句"
        assert prof1["voice_prompt"][0]["ref_spk_embedding"] == f"emb:{ref_cc.resolve()}"

        # 3. CLI `main()` 透传 --voice 到 probe
        cli_calls: list[dict] = []
        monkeypatch.setattr(t, "probe", lambda text, cfg_p, out, ref, seed, voice=None: cli_calls.append(
            {"text": text, "voice": voice}
        ))
        monkeypatch.setattr(t.sys, "argv", ["tts", "probe", "测试", "--voice", "caocao"])
        assert t.main() == 0
        assert cli_calls == [{"text": "测试", "voice": "caocao"}]

        # 4. MLX 命名音色自带 ICL：加载 ref_cc 提 spk_embed，加载 anc_cc 编 anchor_codes
        import sys
        import types

        loaded_audio: list[str] = []

        class _FakeArr:
            ndim = 1
            def __getitem__(self, _idx):
                return self

        fake_mx = types.ModuleType("mlx.core")
        fake_mx.array = lambda v: _FakeArr()
        fake_mx.eval = lambda *a: None
        fake_mlx = types.ModuleType("mlx")
        fake_mlx.core = fake_mx
        fake_utils = types.ModuleType("mlx_audio.utils")
        fake_utils.load_audio = lambda path, sample_rate=24000: (loaded_audio.append(path), _FakeArr())[1]
        fake_mlx_audio = types.ModuleType("mlx_audio")
        fake_mlx_audio.utils = fake_utils
        monkeypatch.setitem(sys.modules, "mlx", fake_mlx)
        monkeypatch.setitem(sys.modules, "mlx.core", fake_mx)
        monkeypatch.setitem(sys.modules, "mlx_audio", fake_mlx_audio)
        monkeypatch.setitem(sys.modules, "mlx_audio.utils", fake_utils)

        class FakeMlxModel:
            sample_rate = 24000
            def extract_speaker_embedding(self, _wav):
                return "spk_cc"
            class speech_tokenizer:
                @staticmethod
                def encode(_wav):
                    return "codes_cc"
            class tokenizer:
                @staticmethod
                def encode(s):
                    return list(range(len(s)))

        eng_mlx = t.Engine.__new__(t.Engine)
        eng_mlx.kind = "qwen3_tts"
        eng_mlx.cfg = {**cfg, "engine": "qwen3_tts"}
        eng_mlx.model = FakeMlxModel()
        eng_mlx._voice_profiles = {}
        prof_mlx = eng_mlx._get_voice_profile("caocao")
        assert prof_mlx["use_icl"] is True
        assert prof_mlx["_mlx_spk_embed"] == "spk_cc"
        assert prof_mlx["_mlx_anchor_codes"] == "codes_cc"
        assert loaded_audio == [str(ref_cc.resolve()), str(anc_cc.resolve())]

    def test_P2_1与P2_4_repad_tail真实淡出与不同采样率_隐藏临时文件清理与rerun_labels停顿感知(self, tmp_path, monkeypatch):
        import struct
        import wave

        # 1. 含末尾零采样淡出体 + 非 24kHz 采样率（16kHz）：无损重垫且正文逐采样保留
        sr = 16000
        body = [3000] * 8000 + [1000, 0]   # 末采样经淡出恰好为 0
        old_pad = [0] * int(round(sr * 0.72))
        wav = tmp_path / "seg-01.wav"
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
            w.writeframes(struct.pack(f"<{len(body) + len(old_pad)}h", *(body + old_pad)))

        t._repad_tail(wav, 0.72, 1.25)
        with wave.open(str(wav)) as w:
            assert w.getframerate() == sr
            got = list(struct.unpack(f"<{w.getnframes()}h", w.readframes(w.getnframes())))
        assert len(got) == len(body) + int(round(sr * 1.25))
        assert got[: len(body)] == body
        assert all(x == 0 for x in got[len(body):])

        # 2. 写盘失败时清理隐藏临时文件，不遗留 seg-*.wav 可匹配残件
        def fail_replace(_src, _dst):
            raise OSError("disk full")

        monkeypatch.setattr(t.os, "replace", fail_replace)
        with pytest.raises(OSError, match="disk full"):
            t._repad_tail(wav, 1.25, 0.5)
        assert not (tmp_path / ".seg-01.repad.tmp.wav").exists()
        assert list(tmp_path.glob("seg-*.wav")) == [wav]

        # 3. 非单声道 WAV 报错
        stereo = tmp_path / "stereo.wav"
        with wave.open(str(stereo), "wb") as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(24000)
            w.writeframes(struct.pack("<4h", 0, 0, 0, 0))
        with pytest.raises(ValueError, match="单声道 16-bit"):
            t._repad_tail(stereo, 0.5, 1.0)

        # 4. rerun_labels 感知仅调停顿的段
        ep = tmp_path / "ep_rr"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "03-audio" / "seg-01.wav").write_bytes(b"RIFF")
        cfg = {"engine": "qwen3_tts", "model": "m", "ref_audio": "r.wav"}
        cfg_file = tmp_path / "voice_rr.json"
        cfg_file.write_text(json.dumps(cfg), encoding="utf-8")
        (ep / "02-script.md").write_text("## 段落 1\n\n停顿: 1.5\n配音：甲。\n", encoding="utf-8")
        (ep / "03-audio" / "manifest.json").write_text(json.dumps({
            **t._voice_fingerprint(cfg),
            "segments": [{
                "index": 1, "label": "1", "text": "甲。", "file": "seg-01.wav",
                "duration": 1.72, "cer": 0.0, "attempts": 1,
                "speakable": t.speakable("甲。"), "pause_after": 0.72,
            }],
        }), encoding="utf-8")
        assert t.rerun_labels(ep, cfg_path=cfg_file) == ["1"]

    def test_P2_4_拆句段叠音色独立cpm(self, tmp_path, monkeypatch):
        """慢腔音色（155 CPM）拆成两句时，每句的时长门禁都走该音色独立 cpm。"""
        cfg = {
            "engine": "qwen3_tts",
            "model": "m",
            "ref_audio": "r.wav",
            "lang_code": "zh",
            "emotions": {"平静叙述": {}},
            "speed": {"中": 1.0},
            "voices": {"slow": {"ref_audio": "s.wav", "cpm": 150}},
        }
        monkeypatch.setattr(t, "CPM", 300)
        sents: list[str] = []

        class FakeEng:
            kind = "qwen3_tts"
            seed_offset = 7
            segment_seeds: dict = {}
            def __init__(self, c): self.cfg = c
            def synthesize(self, text, dest, attempt, seed, emo_params=None, voice=None):
                sents.append(text)
                # 每句 7 字：全局 300 CPM 估算 1.4s（实测 3.3s = 2.36× 超 2.0× 上限会被杀），
                # 但音色专属 150 CPM 估算 2.8s（实测 3.3s = 1.18× 正常通过）
                _write_wav(dest, [(3.3, 4000)])
                return 24000

        monkeypatch.setattr(t, "transcribe", lambda _p: sents[-1])
        monkeypatch.setattr(t, "probe_duration", lambda _p: 3.3)
        monkeypatch.setattr(t, "_pad_tail", lambda *a, **k: None)

        seg = t.Segment(1, "1", "这是第一句七字。这是第二句七字。", voice="slow")
        take = t.render_segment(FakeEng(cfg), seg, tmp_path / "seg-01.wav")
        assert take.attempts == 1 and len(sents) == 2

    def test_R2_P0_2_force_all清除mixed_engine与同引擎redo迁段并自动归并(self, tmp_path, monkeypatch):
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        ep = tmp_path / "ep_mix"
        out_dir = ep / "03-audio"
        out_dir.mkdir(parents=True)
        cfg = {
            "engine": "qwen3_tts_cuda",
            "model": "/remote/Qwen3",
            "ref_audio": "r.wav",
            "lang_code": "zh",
            "emotions": {"平静叙述": {}},
            "speed": {"中": 1.0},
        }
        cfg_file = tmp_path / "voice.json"
        cfg_file.write_text(json.dumps(cfg), encoding="utf-8")
        (ep / "02-script.md").write_text(
            "## 段落 1\n\n配音：甲。\n\n## 段落 2\n\n配音：乙。\n\n## 段落 3\n\n配音：丙。\n",
            encoding="utf-8",
        )
        for i in (1, 2, 3):
            _write_wav(out_dir / f"seg-0{i}.wav", [(1.0, 2000), (0.72, 0)])

        def _seed_mixed_manifest():
            (out_dir / "manifest.json").write_text(json.dumps({
                **t._voice_fingerprint(cfg),
                "_mixed_engine": {"qwen3_tts": [1, 3], "qwen3_tts_cuda": [2]},
                "segments": [
                    {"index": i, "label": str(i), "text": txt, "file": f"seg-0{i}.wav",
                     "duration": 1.72, "cer": 0.0, "attempts": 1,
                     "speakable": t.speakable(txt, "qwen3_tts_cuda"), "pause_after": 0.72}
                    for i, txt in ((1, "甲。"), (2, "乙。"), (3, "丙。"))
                ],
            }), encoding="utf-8")

        class FakeEng:
            kind = "qwen3_tts_cuda"
            def __init__(self, c): self.cfg = c

        def fake_render(eng, seg, dest):
            _write_wav(dest, [(1.0, 2000), (0.72, 0)])
            return t.Take(seg.index, seg.label, seg.text, dest.name, 1.72, 0.0, 1,
                          speakable=t.speakable(seg.text, "qwen3_tts_cuda"), pause_after=0.72)

        monkeypatch.setattr(t, "Engine", FakeEng)
        monkeypatch.setattr(t, "render_segment", fake_render)

        # 1. --force-all 全量洗成单一引擎后，绝不残留旧 _mixed_engine
        _seed_mixed_manifest()
        t.run(ep, cfg_path=cfg_file, force_all=True)
        mf_full = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        assert "_mixed_engine" not in mf_full

        # 2. 同引擎局部 --redo 1 把段 1 迁入 qwen3_tts_cuda；再 --redo 3 归并为单引擎后自动删除 _mixed_engine
        _seed_mixed_manifest()
        t.run(ep, cfg_path=cfg_file, redo=["1"])
        mf_p1 = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        assert mf_p1["_mixed_engine"] == {"qwen3_tts": [3], "qwen3_tts_cuda": [1, 2]}

        t.run(ep, cfg_path=cfg_file, redo=["3"])
        mf_p2 = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        assert "_mixed_engine" not in mf_p2

    def test_R2_P0_3_repad_only保留原指纹_支持cloud独有音色与旧版voice_ref兼容(self, tmp_path, monkeypatch):
        monkeypatch.setattr(t.paths, "require_data", lambda *a, **k: None)
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        monkeypatch.setattr(t.paths, "CONFIG", cfg_dir)

        local_cfg_file = cfg_dir / "voice.json"
        cloud_cfg_file = cfg_dir / "voice.cloud.json"
        local_cfg = {
            "engine": "qwen3_tts",
            "model": "mlx/Qwen3",
            "ref_audio": "data/NEW_LOCAL_DEFAULT.wav",
            "icl_anchor_audio": "data/NEW_LOCAL_ANCHOR.wav",
            "icl_anchor_text": "新锚点",
            "lang_code": "zh",
            "readings": {"无关词": "替代"},
            "emotions": {"平静叙述": {}},
            "speed": {"中": 1.0},
            "voices": {
                "caocao": {
                    "ref_audio": "data/caocao.wav",
                    "icl_anchor_audio": "data/caocao_anc.wav",
                    "icl_anchor_text": "锚点句",
                }
            },
        }
        cloud_cfg = {
            "_extends": "voice.json",
            "engine": "qwen3_tts_cuda",
            "model": "/remote/Qwen3",
            "voices": {
                "cloud_only": {"ref_audio": "data/cloud_only.wav"},
            },
        }
        local_cfg_file.write_text(json.dumps(local_cfg, ensure_ascii=False), encoding="utf-8")
        cloud_cfg_file.write_text(json.dumps(cloud_cfg, ensure_ascii=False), encoding="utf-8")

        ep = tmp_path / "ep_cloud_repad"
        out_dir = ep / "03-audio"
        out_dir.mkdir(parents=True)
        _write_wav(out_dir / "seg-01.wav", [(1.0, 3000), (1.08, 0)])
        _write_wav(out_dir / "seg-02.wav", [(1.0, 3000), (0.72, 0)])

        # 旧云端 manifest：既有旧顶层 ref_audio/icl_anchor_audio=None，又含 v1 旧格式 voice_ref（无 |lang:）与 cloud_only 音色
        orig_fp = {
            "engine": "qwen3_tts_cuda",
            "model": "/remote/Qwen3",
            "ref_audio": "data/OLD_CLOUD_DEFAULT.wav",
            "icl_anchor_audio": None,
            "readings": "0000000000000000",
            "injections": "1111111111111111",
            "synth_logic": 7,
        }
        (ep / "02-script.md").write_text(
            "## 段落 1\n\n音色: caocao\n停顿: 1.6\n配音：甲。\n\n"
            "## 段落 2\n\n音色: cloud_only\n配音：乙。\n",
            encoding="utf-8",
        )
        (out_dir / "manifest.json").write_text(json.dumps({
            **orig_fp,
            "segments": [
                {
                    "index": 1, "label": "1", "text": "甲。", "file": "seg-01.wav",
                    "duration": 2.08, "cer": 0.0, "attempts": 1,
                    "speakable": t.speakable("甲。", "qwen3_tts_cuda"),
                    "voice": "caocao",
                    "voice_ref": "data/caocao.wav@data/caocao_anc.wav",   # v1 旧格式
                    "pause_after": 1.08,
                },
                {
                    "index": 2, "label": "2", "text": "乙。", "file": "seg-02.wav",
                    "duration": 1.72, "cer": 0.0, "attempts": 1,
                    "speakable": t.speakable("乙。", "qwen3_tts_cuda"),
                    "voice": "cloud_only",
                    "voice_ref": "data/cloud_only.wav",                   # v1 旧格式 + 仅云端音色
                    "pause_after": 0.72,
                },
            ],
        }), encoding="utf-8")

        monkeypatch.setattr(t, "Engine", lambda *a, **k: pytest.fail("repad_only 不应启动模型"))
        monkeypatch.setattr(t, "probe_duration", lambda p: round(len(p.read_bytes()[:-44]) / (2 * 24000), 3))

        t.run(ep, cfg_path=local_cfg_file)
        mf = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        # 1. 停顿成功原地重垫
        assert mf["segments"][0]["pause_after"] == 1.6
        # 2. 原云端顶层指纹一字不改，绝不被本地 voice.json 污染
        for k, v in orig_fp.items():
            assert mf[k] == v, f"repad_only 污染了顶层指纹字段 {k}: {mf[k]!r} != {v!r}"

    def test_R2_P1_3与P1_4_纯空白配音情绪跳过与末尾二级标题截断(self, tmp_path):
        p = tmp_path / "ws_and_tail.md"
        p.write_text(
            "## 段落 1\n\n配音：   \n\n"
            "## 段落 2\n\n情绪:   \n语速:   \n音色: a\n配音：有效正文。\n\n"
            "## 角色对照表\n音色: b\n停顿: 9.9\n",
            encoding="utf-8",
        )
        segs = t.parse_script(p)
        assert len(segs) == 1
        assert (segs[0].label, segs[0].text, segs[0].emotion, segs[0].speed, segs[0].voice, segs[0].pause) == (
            "2", "有效正文。", None, None, "a", None
        )


class TestEmotionMultiAnchor:
    """2026-12-06 黄金多锚点 ICL 情绪驱动 + S1 甜点 + 段级情绪复用契约（SYNTH_LOGIC_VERSION = 9）。"""

    def test_情绪锚点成对校验与指纹键(self):
        cfg = {
            "emotions": {
                "平静叙述": {},
                "轻快吐槽": {
                    "icl_anchor_audio": "data/voice/reference/seg6_zh_lively.wav",
                    "icl_anchor_text": "她以为手心里握着名字，摊开一看，写的居然是喜欢你。",
                },
                "递进强调": {
                    "icl_anchor_audio": "data/voice/reference/seg6_zh_emphatic.wav",
                    "icl_anchor_text": "可浦岛隧道最大的残酷就在于——传说是假的。",
                },
                "半配情绪": {
                    "icl_anchor_audio": "data/voice/reference/half.wav",
                },
                "空白锚点": {
                    "icl_anchor_audio": "   ",
                    "icl_anchor_text": "有字",
                },
                "错类型": {
                    "icl_anchor_audio": 123,
                    "icl_anchor_text": "有字",
                },
            }
        }
        assert t._emotion_anchor_key(cfg, None) is None
        assert t._emotion_anchor_key(cfg, "平静叙述") is None
        k_lively = t._emotion_anchor_key(cfg, "轻快吐槽")
        k_emph = t._emotion_anchor_key(cfg, "递进强调")
        assert k_lively is not None and k_lively.startswith("data/voice/reference/seg6_zh_lively.wav#")
        assert k_emph is not None and k_emph != k_lively
        # 命名音色绝不继承默认音色的情绪锚点
        assert t._emotion_anchor_key(cfg, "轻快吐槽", voice="caocao") is None
        assert t._emotion_anchor_key(cfg, "轻快吐槽", voice="default") == k_lively

        # 修改锚点文本必须改变指纹键
        cfg_text_changed = copy.deepcopy(cfg)
        cfg_text_changed["emotions"]["轻快吐槽"]["icl_anchor_text"] = "改了锚点文本。"
        assert t._emotion_anchor_key(cfg_text_changed, "轻快吐槽") != k_lively

        # 半配 / 空白 / 非字符串立即失败
        for bad in ("半配情绪", "空白锚点", "错类型"):
            with pytest.raises(SystemExit):
                t.resolve_emotion(cfg, bad)

    def test_cuda按情绪切换icl锚点并始终钉死seg6原声纹且命名音色隔离(self, monkeypatch, tmp_path):
        from pathlib import Path

        ref_seg6 = tmp_path / "seg6.wav"
        anc_d0 = tmp_path / "d0.wav"
        anc_l1 = tmp_path / "l1.wav"
        ref_cc = tmp_path / "cc.wav"
        for p in (ref_seg6, anc_d0, anc_l1, ref_cc):
            p.write_bytes(b"RIFF")
        monkeypatch.setattr(paths, "ROOT", tmp_path)

        prompt_calls: list[dict] = []
        gen_calls: list[dict] = []

        class FakeModel:
            def create_voice_clone_prompt(self, **kw):
                prompt_calls.append(kw)
                if kw.get("x_vector_only_mode"):
                    return [{"ref_code": None, "ref_spk_embedding": f"XVEC:{Path(kw['ref_audio']).name}"}]
                return [{
                    "ref_code": f"CODE:{Path(kw['ref_audio']).name}:{kw.get('ref_text')}",
                    "ref_spk_embedding": f"ANC_XVEC:{Path(kw['ref_audio']).name}",
                }]

            def generate_voice_clone(self, **kw):
                gen_calls.append(kw)
                return ([np.full(2400, 0.1, dtype=np.float32)], 24000)

        monkeypatch.setattr(t, "_load_qwen3_cuda", lambda cfg, mdir: FakeModel())
        cfg = {
            "engine": "qwen3_tts_cuda",
            "model": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
            "ref_audio": "seg6.wav",
            "icl_anchor_audio": "d0.wav",
            "icl_anchor_text": "平静基调锚点。",
            "lang_code": "zh",
            "voices": {
                "caocao": {"ref_audio": "cc.wav", "lang_code": "zh"},
            },
            "emotions": {
                "平静叙述": {},
                "显式同默认": {"icl_anchor_audio": "d0.wav", "icl_anchor_text": "平静基调锚点。"},
                "轻快吐槽": {"icl_anchor_audio": "l1.wav", "icl_anchor_text": "轻快吐槽锚点。"},
                "缺失锚点": {"icl_anchor_audio": "no_such.wav", "icl_anchor_text": "不存在。"},
            },
        }
        eng = t.Engine(cfg)
        assert len(prompt_calls) == 2  # 初始化：seg6 xvec + d0 icl

        # 1. 平静叙述与显式同默认直接复用默认档案，不重提
        eng._synthesize_cuda("句一。", attempt=1, seed=7, emo_params=cfg["emotions"]["平静叙述"])
        eng._synthesize_cuda("句二。", attempt=1, seed=7, emo_params=cfg["emotions"]["显式同默认"])
        assert len(prompt_calls) == 2
        assert gen_calls[0]["voice_clone_prompt"] is eng.voice_prompt
        assert gen_calls[1]["voice_clone_prompt"] is eng.voice_prompt

        # 2. 轻快吐槽懒建一次并缓存，且复用 seg6 原始 x-vector（不再额外抽 xvec）
        eng._synthesize_cuda("句三。", attempt=1, seed=7, emo_params=cfg["emotions"]["轻快吐槽"])
        eng._synthesize_cuda("句四。", attempt=1, seed=7, emo_params=cfg["emotions"]["轻快吐槽"])
        assert len(prompt_calls) == 3, "只需为 l1 调一次 ICL prompt，二次命中缓存且复用 seg6 xvec"
        l1_prompt = gen_calls[2]["voice_clone_prompt"]
        assert l1_prompt is gen_calls[3]["voice_clone_prompt"]
        assert l1_prompt[0]["ref_code"] == "CODE:l1.wav:轻快吐槽锚点。"
        assert l1_prompt[0]["ref_spk_embedding"] == "XVEC:seg6.wav", "情绪锚点必须钉死 seg6 原始声纹"
        assert gen_calls[2]["x_vector_only_mode"] is False

        # 3. 命名音色 caocao 传入轻快吐槽 emo_params 绝不串入 seg6 情绪锚点
        eng._synthesize_cuda(
            "句五。", attempt=1, seed=7, voice="caocao", emo_params=cfg["emotions"]["轻快吐槽"]
        )
        cc_prompt = gen_calls[4]["voice_clone_prompt"]
        assert cc_prompt[0]["ref_spk_embedding"] == "XVEC:cc.wav"
        assert gen_calls[4]["x_vector_only_mode"] is True

        # 4. 缺失情绪锚点文件立即失败
        with pytest.raises(SystemExit, match="情绪 ICL 锚点干声不存在"):
            eng._synthesize_cuda("句六。", attempt=1, seed=7, emo_params=cfg["emotions"]["缺失锚点"])

    def test_mlx通道按情绪切换icl锚点并透传S1主子top_p(self, monkeypatch, tmp_path):
        import types
        if "mlx.core" not in sys.modules:
            mlx_core = types.ModuleType("mlx.core")
            mlx_core.random = types.SimpleNamespace(seed=lambda _s: None)
            mlx_pkg = types.ModuleType("mlx")
            mlx_pkg.core = mlx_core
            monkeypatch.setitem(sys.modules, "mlx", mlx_pkg)
            monkeypatch.setitem(sys.modules, "mlx.core", mlx_core)
        ref_seg6 = tmp_path / "seg6.wav"
        anc_l1 = tmp_path / "l1.wav"
        ref_seg6.write_bytes(b"RIFF")
        anc_l1.write_bytes(b"RIFF")
        monkeypatch.setattr(paths, "ROOT", tmp_path)

        captured: dict = {}

        def fake_mlx_icl(model, text, **kw):
            captured["text"] = text
            captured.update(kw)
            return np.full(2400, 0.1, dtype=np.float32), 24000

        monkeypatch.setattr(t, "_qwen3_mlx_icl_audio", fake_mlx_icl)

        class FakeEng:
            kind = "qwen3_tts"
            MAX_MEL_TOKENS = t.Engine.MAX_MEL_TOKENS
            model = object()
            ref_audio = str(ref_seg6)
            ref_text = None
            lang_code = "zh"
            use_icl = False
            icl_anchor_audio = None
            icl_anchor_text = None
            _mlx_spk_embed = "SEG6_MLX_SPK"
            _emotion_profiles = {
                (str(anc_l1.resolve()), "轻快锚点。"): {
                    "ref_audio": str(ref_seg6),
                    "ref_text": None,
                    "lang_code": "zh",
                    "use_icl": True,
                    "voice_prompt": None,
                    "_mlx_spk_embed": "SEG6_MLX_SPK",
                    "_mlx_anchor_codes": "L1_CODES",
                    "_mlx_anchor_text_ids": "L1_TEXT_IDS",
                    "ref_mel": None,
                }
            }

        emo_params = {"icl_anchor_audio": "l1.wav", "icl_anchor_text": "轻快锚点。"}
        audio, sr = t.Engine._synthesize_mlx(FakeEng(), "吐槽一句。", attempt=1, seed=7, emo_params=emo_params)
        assert sr == 24000 and audio.size == 2400
        assert captured["ref_codes"] == "L1_CODES"
        assert captured["ref_text_ids"] == "L1_TEXT_IDS"
        assert captured["speaker_embed"] == "SEG6_MLX_SPK"
        assert (captured["temp"], captured["top_k"], captured["top_p"]) == (0.82, 35, 0.93)
        assert (captured["sub_temp"], captured["sub_top_k"], captured["sub_top_p"]) == (0.65, 28, 0.90)

    def test_情绪锚点变更只精准重配受影响段并兼容v8旧manifest(self, tmp_path):
        for i in (1, 2, 3):
            (tmp_path / f"seg-0{i}.wav").write_bytes(b"RIFF")
        cfg = {
            "engine": "qwen3_tts_cuda",
            "model": "m",
            "ref_audio": "seg6.wav",
            "icl_anchor_audio": "d0.wav",
            "icl_anchor_text": "平静。",
            "readings": {},
            "pinyin_injections": {},
            "voices": {"caocao": {"ref_audio": "cc.wav", "lang_code": "zh"}},
            "emotions": {
                "平静叙述": {},
                "轻快吐槽": {"icl_anchor_audio": "l1.wav", "icl_anchor_text": "轻快。"},
                "递进强调": {"icl_anchor_audio": "e3.wav", "icl_anchor_text": "强调。"},
                "激越陈词": {"icl_anchor_audio": "e3.wav", "icl_anchor_text": "强调。"},
            },
        }
        k_l1 = t._emotion_anchor_key(cfg, "轻快吐槽")
        vref_cc = t._voice_ref_key(cfg, "caocao")

        # 构造 v9 manifest：段1平静，段2轻快吐槽，段3命名音色caocao+轻快吐槽
        seg1 = t.Segment(1, "1", "甲。", emotion="平静叙述")
        seg2 = t.Segment(2, "2", "乙。", emotion="轻快吐槽")
        seg3 = t.Segment(3, "3", "丙。", emotion="轻快吐槽", voice="caocao")
        old_v9 = {
            **t._voice_fingerprint(cfg),
            "segments": [
                {
                    "index": 1, "label": "1", "text": "甲。", "file": "seg-01.wav",
                    "duration": 1.0, "cer": 0.0, "attempts": 1, "speakable": "甲。",
                    "emotion": "平静叙述", "emotion_anchor": None, "pause_after": 0.72, "synth_logic": 9,
                },
                {
                    "index": 2, "label": "2", "text": "乙。", "file": "seg-02.wav",
                    "duration": 1.0, "cer": 0.0, "attempts": 1, "speakable": "乙。",
                    "emotion": "轻快吐槽", "emotion_anchor": k_l1, "pause_after": 1.08, "synth_logic": 9,
                },
                {
                    "index": 3, "label": "3", "text": "丙。", "file": "seg-03.wav",
                    "duration": 1.0, "cer": 0.0, "attempts": 1, "speakable": "丙。",
                    "emotion": "轻快吐槽", "voice": "caocao", "voice_ref": vref_cc,
                    "emotion_anchor": None, "pause_after": 0.72, "synth_logic": 9,
                },
            ],
        }
        # 1. 无变化全复用
        assert set(t._reusable(old_v9, [seg1, seg2, seg3], tmp_path, cfg)) == {1, 2, 3}

        # 2. 稿件把段1改为递进强调 → 只废段1
        seg1_emph = t.Segment(1, "1", "甲。", emotion="递进强调")
        assert set(t._reusable(old_v9, [seg1_emph, seg2, seg3], tmp_path, cfg)) == {2, 3}

        # 3. 稿件把段2改回平静叙述 → 只废段2
        seg2_calm = t.Segment(2, "2", "乙。", emotion="平静叙述")
        assert set(t._reusable(old_v9, [seg1, seg2_calm, seg3], tmp_path, cfg)) == {1, 3}

        # 4. 配置更换轻快吐槽锚点文本 → 只废段2，段1与命名音色段3不受波及
        cfg_l1_v2 = copy.deepcopy(cfg)
        cfg_l1_v2["emotions"]["轻快吐槽"]["icl_anchor_text"] = "新版轻快锚点。"
        assert set(t._reusable(old_v9, [seg1, seg2, seg3], tmp_path, cfg_l1_v2)) == {1, 3}

        # 5. 旧 v8 manifest：未改 `情绪:` 时保留复用（不替人花钱），改了段2 `情绪:` 才重配段2
        old_v8 = {
            **t._voice_fingerprint(cfg),
            "synth_logic": 8,
            "segments": [
                {
                    "index": 1, "label": "1", "text": "甲。", "file": "seg-01.wav",
                    "duration": 1.0, "cer": 0.0, "attempts": 1, "speakable": "甲。",
                    "emotion": "激越陈词", "synth_logic": 8,
                },
                {
                    "index": 2, "label": "2", "text": "乙。", "file": "seg-02.wav",
                    "duration": 1.0, "cer": 0.0, "attempts": 1, "speakable": "乙。",
                    "emotion": "平静叙述", "synth_logic": 8,
                },
            ],
        }
        s1_v8 = t.Segment(1, "1", "甲。", emotion="激越陈词")
        s2_v8_same = t.Segment(2, "2", "乙。", emotion="平静叙述")
        s2_v8_edited = t.Segment(2, "2", "乙。", emotion="轻快吐槽")
        assert set(t._reusable(old_v8, [s1_v8, s2_v8_same], tmp_path, cfg)) == {1, 2}
        assert set(t._reusable(old_v8, [s1_v8, s2_v8_edited], tmp_path, cfg)) == {1}

    def test_extends字段级合并emotions与probe透传emotion(self, tmp_path, monkeypatch):
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir()
        (cfg_dir / "voice.json").write_text(json.dumps({
            "engine": "qwen3_tts",
            "model": "m",
            "ref_audio": "seg6.wav",
            "emotions": {
                "平静叙述": {},
                "轻快吐槽": {"icl_anchor_audio": "l1.wav", "icl_anchor_text": "轻快。"},
            },
        }, ensure_ascii=False), encoding="utf-8")
        (cfg_dir / "voice.cloud.json").write_text(json.dumps({
            "_extends": "voice.json",
            "engine": "qwen3_tts_cuda",
            "emotions": {
                "递进强调": {"icl_anchor_audio": "e3.wav", "icl_anchor_text": "强调。"},
            },
        }, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)
        merged = t.load_config(cfg_dir / "voice.cloud.json")
        assert "轻快吐槽" in merged["emotions"] and "递进强调" in merged["emotions"]

        # probe --emotion 与 --ref 互斥
        with pytest.raises(SystemExit, match="互斥"):
            t.probe("试音", cfg_dir / "voice.json", tmp_path / "o.wav", ref=tmp_path / "r.wav", emotion="轻快吐槽")

        # CLI `main()` 透传 --emotion 到 probe
        cli_calls: list[dict] = []
        monkeypatch.setattr(
            t, "probe",
            lambda text, cfg_p, out, ref, seed, voice=None, emotion=None: cli_calls.append(
                {"text": text, "voice": voice, "emotion": emotion}
            ),
        )
        monkeypatch.setattr(t.sys, "argv", ["tts", "probe", "吐槽", "--emotion", "轻快吐槽"])
        assert t.main() == 0
        assert cli_calls == [{"text": "吐槽", "voice": None, "emotion": "轻快吐槽"}]


class TestTtsShardingD178:
    """D178：多卡分片 `--shard k/N` 切分、逐段种子/指纹/文件名等价性与无损 `merge-shards` 校验。"""

    def test_parse_shard_spec_合法与非法边界(self):
        assert t.parse_shard_spec("1/1") == (1, 1)
        assert t.parse_shard_spec("1/3") == (1, 3)
        assert t.parse_shard_spec(" 3/3 ") == (3, 3)
        assert t.parse_shard_spec("2/10") == (2, 10)
        for bad in ("", "0/2", "3/2", "1/0", "-1/2", "01/2", "1/02", "abc", "1/2/3", "1"):
            with pytest.raises(ValueError):
                t.parse_shard_spec(bad)

    def test_shard_segments_均衡切片含N1与N大于段数与200段长卷(self):
        segs10 = [t.Segment(i, str(i), f"第{i}段。") for i in range(1, 11)]
        # N=1 全量一致
        assert t.shard_segments(segs10, 1, 1) == segs10
        # 10 段分 3 片：4 + 3 + 3，保序不丢不重且保留原 index
        s1 = t.shard_segments(segs10, 1, 3)
        s2 = t.shard_segments(segs10, 2, 3)
        s3 = t.shard_segments(segs10, 3, 3)
        assert [s.index for s in s1] == [1, 2, 3, 4]
        assert [s.index for s in s2] == [5, 6, 7]
        assert [s.index for s in s3] == [8, 9, 10]
        assert s1 + s2 + s3 == segs10

        # N > 段数：2 段分 4 片 → [1], [2], [], []
        segs2 = segs10[:2]
        parts = [t.shard_segments(segs2, k, 4) for k in range(1, 5)]
        assert [[s.index for s in p] for p in parts] == [[1], [2], [], []]

        # 205 段超长企划卷分 4 张小卡：52 + 51 + 51 + 51，原段号 1..205 零漂移
        segs205 = [t.Segment(i, str(i), f"长卷第{i}段。") for i in range(1, 206)]
        long_parts = [t.shard_segments(segs205, k, 4) for k in range(1, 5)]
        assert [len(p) for p in long_parts] == [52, 51, 51, 51]
        assert [s.index for p in long_parts for s in p] == list(range(1, 206))

        # 非法 k/N 拒收
        with pytest.raises(ValueError):
            t.shard_segments(segs10, 0, 3)
        with pytest.raises(ValueError):
            t.shard_segments(segs10, 4, 3)

    @staticmethod
    def _write_pcm_wav(dest: Path, secs: float = 0.25, sr: int = 24000) -> None:
        n = max(1, int(sr * secs))
        with wave.open(str(dest), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(struct.pack(f"<{n}h", *([2500] * n)))

    def test_分片与不分片全量跑_逐段种子指纹文件名停顿100pct等价(self, tmp_path, monkeypatch):
        """核心不变量：3 分片分别执行 + merge_shards 产出的 manifest.json 与单次全量跑逐字段一致，
        含：① 重试派生种子（含原 index）、② 钉种子、③ 跨分片边界的换人 turn_gap 停顿、④ N>段数空分片。"""
        data = tmp_path / "data"
        (data / "library").mkdir(parents=True)
        ep_full = data / "episodes" / "01-full"
        ep_shard = data / "episodes" / "02-sharded"
        ep_empty_sh = data / "episodes" / "03-overshard"
        for ep in (ep_full, ep_shard, ep_empty_sh):
            ep.mkdir(parents=True)
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir()
        (cfg_dir / "ref_a.wav").write_bytes(b"a")
        (cfg_dir / "ref_b.wav").write_bytes(b"b")
        cfg_path = cfg_dir / "voice.json"
        cfg_obj = {
            "engine": "qwen3_tts",
            "model": "mlx-community/M-test",
            "ref_audio": str(cfg_dir / "ref_a.wav"),
            "seed_offset": 7,
            "segment_seeds": {"4": 999},
            "voices": {"旁白B": {"ref_audio": str(cfg_dir / "ref_b.wav")}},
            "emotions": {"平静叙述": {"emo_vector": None, "emo_alpha": 1.0}},
            "speed": {"慢": 0.92, "中": 1.0, "快": 1.08},
        }
        cfg_path.write_text(json.dumps(cfg_obj, ensure_ascii=False), encoding="utf-8")

        # 5 段稿件：第 2 段（分片 1 末段）与第 3 段（分片 2 首段）之间换说话人 → 检验跨分片边界的 turn_gap 等价
        script_md = (
            "## 段落 1\n配音：第一段开场说明。\n\n"
            "## 段落 2\n配音：第二段在第一分片末尾。\n\n"
            "## 段落 3\n音色：旁白B\n配音：第三段换人开讲了。\n\n"
            "## 段落 4\n配音：第四段钉了固定种子。\n\n"
            "## 段落 5\n配音：第五段收尾总结。\n"
        )
        (ep_full / "02-script.md").write_text(script_md, encoding="utf-8")
        (ep_shard / "02-script.md").write_text(script_md, encoding="utf-8")
        (ep_empty_sh / "02-script.md").write_text(
            "## 段落 1\n配音：短卷第一段。\n\n## 段落 2\n配音：短卷第二段。\n", encoding="utf-8"
        )

        monkeypatch.setattr(paths, "DATA", data)
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)
        monkeypatch.setattr(t, "_asr_backends", lambda: ("stub", None))
        # 按文本稳定映射确定性“实测时长”，避免依赖 ffprobe 且保证全量与分片同输入同观测
        wav_text_map: dict[Path, str] = {}
        attempt_counter: dict[str, int] = {}
        engine_inits: list[int] = []

        class StubEngine:
            def __init__(self, cfg):
                engine_inits.append(1)
                self.kind = cfg["engine"]
                self.cfg = cfg
                self.seed_offset = int(cfg.get("seed_offset", 0))
                self.segment_seeds = {str(k): int(v) for k, v in (cfg.get("segment_seeds") or {}).items()}

            def synthesize(self, text, dest, attempt, seed=0, emo_params=None, voice=None):
                wav_text_map[dest] = text
                # 按估算时长写入真实 PCM WAV 帧数，确保实测 WAV 时长与 manifest 严格吻合（S1）
                TestTtsShardingD178._write_pcm_wav(dest, secs=max(0.25, round(t.expected_duration(text), 3)))

        def fake_transcribe(p: Path) -> str:
            txt = wav_text_map[p]
            # 让「第三段」第 1 次故意回读失败、第 2 次通过 → 验证派生重试种子 2000 + seg.index(3) + 7 = 2010 完全一致
            if "第三段" in txt and p.name.endswith(".1.wav"):
                attempt_counter[txt] = attempt_counter.get(txt, 0) + 1
                return "完全错误的乱码内容甲乙丙丁"
            return txt

        def fake_probe_duration(p: Path) -> float:
            with wave.open(str(p), "rb") as w:
                return round(w.getnframes() / w.getframerate(), 3)

        monkeypatch.setattr(t, "Engine", StubEngine)
        monkeypatch.setattr(t, "transcribe", fake_transcribe)
        monkeypatch.setattr(t, "probe_duration", fake_probe_duration)
        monkeypatch.setattr(t, "_trim_silence", lambda _p, check_tail=False: None)
        monkeypatch.setattr(t, "_longest_gap", lambda _p: 0.0)

        # 1) 不分片全量跑
        full_mf_path = t.run(ep_full, cfg_path=cfg_path)
        full_mf = json.loads(full_mf_path.read_text(encoding="utf-8"))

        # 2) 分 3 片依次跑（每片不写主 manifest.json）
        for k in (1, 2, 3):
            sh_path = t.run(ep_shard, cfg_path=cfg_path, shard=f"{k}/3")
            assert sh_path.name == f"manifest.shard-{k}-of-3.json"
            assert not (ep_shard / "03-audio" / "manifest.json").exists(), "分片跑不得触碰主 manifest.json"

        # 3) 合并分片
        merged_path = t.merge_shards(ep_shard, expected_total=3)
        merged_mf = json.loads(merged_path.read_text(encoding="utf-8"))

        assert merged_mf == full_mf
        # 显式核对关键不变量：第 3 段重试派生种子 2010、第 4 段钉种子 999、第 2 段跨片边界换人停顿 1.08s
        by_idx = {r["index"]: r for r in merged_mf["segments"]}
        assert by_idx[3]["seeds_used"] == [2010] and by_idx[3]["file"] == "seg-03.wav"
        assert by_idx[4]["seeds_used"] == [999] and by_idx[4]["file"] == "seg-04.wav"
        assert by_idx[2]["pause_after"] == pytest.approx(t._turn_gap(), abs=1e-3)
        assert by_idx[1]["pause_after"] == pytest.approx(t._para_gap(), abs=1e-3)

        # 4) N > 段数（2 段分 4 片）：第 3/4 片空分片不加载模型且能正常合并
        for k in (1, 2):
            t.run(ep_empty_sh, cfg_path=cfg_path, shard=f"{k}/4")
        before_inits = len(engine_inits)
        for k in (3, 4):
            p = t.run(ep_empty_sh, cfg_path=cfg_path, shard=f"{k}/4")
            doc = json.loads(p.read_text(encoding="utf-8"))
            assert doc["segments"] == [] and doc["shard"]["index"] == k
        assert len(engine_inits) == before_inits, "空分片不应加载 TTS 模型"
        merged_over = json.loads(t.merge_shards(ep_empty_sh, expected_total=4).read_text(encoding="utf-8"))
        assert [r["index"] for r in merged_over["segments"]] == [1, 2]

    def test_merge_shard_manifests_全类异常诚实拒合(self):
        segs = [t.Segment(i, str(i), f"第{i}段。") for i in range(1, 5)]
        fp = {
            "engine": "qwen3_tts_cuda",
            "model": "Qwen3-TTS",
            "ref_audio": "ref.wav",
            "icl_anchor_audio": None,
            "readings": "r1",
            "injections": "i1",
            "synth_logic": t.SYNTH_LOGIC_VERSION,
        }

        def row(idx: int, **ov) -> dict:
            base = {
                "index": idx,
                "label": str(idx),
                "text": f"第{idx}段。",
                "file": f"seg-{idx:02d}.wav",
                "duration": 2.0,
                "cer": 0.0,
                "attempts": 1,
                "sentences": [{"text": f"第{idx}段。", "start": 0.0, "duration": 1.3}],
                "seeds_used": [7],
                "synth_logic": t.SYNTH_LOGIC_VERSION,
            }
            base.update(ov)
            return base

        def shard_doc(k: int, n: int, rows: list[dict], **ov) -> dict:
            d = {
                "script_vo_hash": "hash-ok",
                **fp,
                "shard": {"index": k, "total": n, "expected_total_segments": 4},
                "total_duration": round(sum(r["duration"] for r in rows), 3),
                "human_review": None,
                "segments": rows,
            }
            d.update(ov)
            return d

        files = {f"seg-{i:02d}.wav": 1024 for i in range(1, 5)}
        d1 = shard_doc(1, 2, [row(1), row(2)])
        d2 = shard_doc(2, 2, [row(3), row(4)])

        # 正常合并 + 保留 human_review
        ok = t.merge_shard_manifests(
            [(1, 2, d1), (2, 2, d2)],
            segs,
            expected_vo_hash="hash-ok",
            existing_files=files,
            existing_review={"voice_stability": 5},
        )
        assert [r["index"] for r in ok["segments"]] == [1, 2, 3, 4]
        assert ok["total_duration"] == 8.0
        assert ok["human_review"] == {"voice_stability": 5}
        assert "shard" not in ok

        # 1) 缺分片
        with pytest.raises(ValueError, match="缺少分片：2/2"):
            t.merge_shard_manifests([(1, 2, d1)], segs, expected_vo_hash="hash-ok", existing_files=files)

        # 2) 重复分片编号
        with pytest.raises(ValueError, match="分片编号重复"):
            t.merge_shard_manifests([(1, 2, d1), (1, 2, d1)], segs, expected_vo_hash="hash-ok", existing_files=files)

        # 3) 混入不同 N 的残留分片
        with pytest.raises(ValueError, match="多种分片总数"):
            t.merge_shard_manifests([(1, 2, d1), (2, 3, shard_doc(2, 3, [row(3)]))], segs,
                                    expected_vo_hash="hash-ok", existing_files=files)

        # 4) 段号重复冲突（片 2 塞进了 index=2）
        d2_dup = shard_doc(2, 2, [row(2), row(3), row(4)])
        with pytest.raises(ValueError, match="段号重复冲突"):
            t.merge_shard_manifests([(1, 2, d1), (2, 2, d2_dup)], segs,
                                    expected_vo_hash="hash-ok", existing_files=files)

        # 5) 片内缺段
        d2_miss = shard_doc(2, 2, [row(3)])
        with pytest.raises(ValueError, match="缺少 1 段"):
            t.merge_shard_manifests([(1, 2, d1), (2, 2, d2_miss)], segs,
                                    expected_vo_hash="hash-ok", existing_files=files)

        # 6) 指纹漂移（model / readings / synth_logic 任一不符）
        for key, bad_val in (("model", "OtherModel"), ("readings", "r2"), ("synth_logic", 8)):
            d2_drift = shard_doc(2, 2, [row(3), row(4)], **{key: bad_val})
            with pytest.raises(ValueError, match="指纹不一致"):
                t.merge_shard_manifests([(1, 2, d1), (2, 2, d2_drift)], segs,
                                        expected_vo_hash="hash-ok", existing_files=files)

        # 7) 稿件指纹漂移
        d2_vo = shard_doc(2, 2, [row(3), row(4)], script_vo_hash="hash-old")
        with pytest.raises(ValueError, match="script_vo_hash 漂移"):
            t.merge_shard_manifests([(1, 2, d1), (2, 2, d2_vo)], segs,
                                    expected_vo_hash="hash-ok", existing_files=files)

        # 8) 缺少音频文件或空文件
        with pytest.raises(ValueError, match="缺少有效音频文件"):
            t.merge_shard_manifests([(1, 2, d1), (2, 2, d2)], segs,
                                    expected_vo_hash="hash-ok",
                                    existing_files={**files, "seg-03.wav": 0})

        # 9) 元数据残缺（缺少 sentences / seeds_used）
        d2_bad_meta = shard_doc(2, 2, [row(3, sentences=[]), row(4)])
        with pytest.raises(ValueError, match="sentences"):
            t.merge_shard_manifests([(1, 2, d1), (2, 2, d2_bad_meta)], segs,
                                    expected_vo_hash="hash-ok", existing_files=files)

        # 10) P2-3：NaN / Inf 非有限数拦截
        for bad_num in (float("nan"), float("inf")):
            with pytest.raises(ValueError, match="duration"):
                t.merge_shard_manifests(
                    [(1, 2, d1), (2, 2, shard_doc(2, 2, [row(3, duration=bad_num), row(4)]))],
                    segs, expected_vo_hash="hash-ok", existing_files=files,
                )
            with pytest.raises(ValueError, match="cer"):
                t.merge_shard_manifests(
                    [(1, 2, d1), (2, 2, shard_doc(2, 2, [row(3, cer=bad_num), row(4)]))],
                    segs, expected_vo_hash="hash-ok", existing_files=files,
                )

        # 11) P2-3：跨槽位 seed_base 不一致拦截（防止不同 voice.cloud.json seed_offset 混血）
        d1_sb = shard_doc(1, 2, [row(1, seed_base=7), row(2, seed_base=7)])
        d2_sb_diff = shard_doc(2, 2, [row(3, seed_base=99), row(4, seed_base=99)])
        with pytest.raises(ValueError, match="seed_base 不一致"):
            t.merge_shard_manifests(
                [(1, 2, d1_sb), (2, 2, d2_sb_diff)], segs,
                expected_vo_hash="hash-ok", existing_files=files,
            )

        # 12) P1-8：实测 WAV 时长与清单声明偏差 > 0.15s 拒合（拦截兄弟槽位覆盖或截断）
        wav_durs = {f"seg-{i:02d}.wav": 2.0 for i in range(1, 5)}
        ok_dur = t.merge_shard_manifests(
            [(1, 2, d1), (2, 2, d2)], segs,
            expected_vo_hash="hash-ok", existing_files=files, existing_wav_durations=wav_durs,
        )
        assert len(ok_dur["segments"]) == 4
        with pytest.raises(ValueError, match="实测时长"):
            t.merge_shard_manifests(
                [(1, 2, d1), (2, 2, d2)], segs,
                expected_vo_hash="hash-ok", existing_files=files,
                existing_wav_durations={**wav_durs, "seg-03.wav": 0.05},
            )

    def test_merge_shards_损坏wav与时长失配拒合_定向合并旧残留与cleanup_互斥锁校验(
        self, tmp_path, monkeypatch, capsys
    ):
        data = tmp_path / "data"
        (data / "library").mkdir(parents=True)
        ep = data / "episodes" / "01-badwav"
        audio = ep / "03-audio"
        audio.mkdir(parents=True)
        (ep / "02-script.md").write_text(
            "## 段落 1\n配音：一段。\n\n## 段落 2\n配音：二段。\n", encoding="utf-8"
        )
        monkeypatch.setattr(paths, "DATA", data)
        vo_hash = t.compute_script_vo_hash(ep / "02-script.md")
        fp = {
            "engine": "qwen3_tts", "model": "m", "ref_audio": "r.wav", "icl_anchor_audio": None,
            "readings": "r1", "injections": "i1", "synth_logic": t.SYNTH_LOGIC_VERSION,
        }
        for k in (1, 2):
            row = {
                "index": k, "label": str(k), "text": f"{'一' if k == 1 else '二'}段。",
                "file": f"seg-{k:02d}.wav", "duration": 1.0, "cer": 0.0, "attempts": 1,
                "sentences": [{"text": f"{'一' if k == 1 else '二'}段。", "start": 0.0, "duration": 0.6}],
                "seeds_used": [7], "seed_base": 7, "synth_logic": t.SYNTH_LOGIC_VERSION,
            }
            (audio / f"manifest.shard-{k}-of-2.json").write_text(json.dumps({
                "script_vo_hash": vo_hash, **fp,
                "shard": {"index": k, "total": 2, "expected_total_segments": 2},
                "total_duration": 1.0, "human_review": None, "segments": [row],
            }, ensure_ascii=False), encoding="utf-8")

        # 1) 损坏 WAV 拒合
        self._write_pcm_wav(audio / "seg-01.wav", secs=1.0)
        (audio / "seg-02.wav").write_bytes(b"NOT_A_WAV_HEADER")
        with pytest.raises(SystemExit, match="缺少有效音频文件 seg-02.wav"):
            t.merge_shards(ep, expected_total=2)
        assert not (audio / "manifest.json").exists(), "校验失败绝不能写出残缺 manifest.json"

        # 2) P1-8：合法 WAV 头但实测时长 0.2s 与声明 1.0s 失配 → 拒合
        self._write_pcm_wav(audio / "seg-02.wav", secs=0.2)
        with pytest.raises(SystemExit, match="实测时长"):
            t.merge_shards(ep, expected_total=2)
        assert not (audio / "manifest.json").exists()

        # 3) P1-8：补齐正确 1.0s WAV，同时放一份旧拆法残留 manifest.shard-1-of-3.json：
        #    不传 expected_total 时仍拒合；显式传 expected_total=2 时 WARN 旧残留并成功合并，cleanup=True 清理本次分片
        self._write_pcm_wav(audio / "seg-02.wav", secs=1.0)
        (audio / "manifest.shard-1-of-3.json").write_text("{}", encoding="utf-8")
        with pytest.raises(SystemExit, match="多种分片总数"):
            t.merge_shards(ep)
        capsys.readouterr()
        t.merge_shards(ep, expected_total=2, cleanup=True)
        err_msg = capsys.readouterr().err
        assert "旧拆法残留分片清单" in err_msg
        assert (audio / "manifest.json").is_file()
        assert not (audio / "manifest.shard-1-of-2.json").exists()
        assert not (audio / "manifest.shard-2-of-2.json").exists()
        assert (audio / "manifest.shard-1-of-3.json").is_file(), "cleanup 只清本次合并的 *-of-2.json"

        # 4) P0-6：分片锁与主锁 / 异 N 分片锁交叉互斥；同 N 不同 k 允许并存
        with t._synth_lock(audio):
            with pytest.raises(SystemExit, match="主配音/合并进程"):
                with t._synth_lock(audio, lock_name=".tts.shard-1-of-3.lock"):
                    pass
        with t._synth_lock(audio, lock_name=".tts.shard-1-of-3.lock"):
            with pytest.raises(SystemExit, match="分片配音进程"):
                with t._synth_lock(audio):
                    pass
            with pytest.raises(SystemExit, match="不同拆法"):
                with t._synth_lock(audio, lock_name=".tts.shard-1-of-2.lock"):
                    pass
            # 同 N=3 不同 k=2 允许并发
            with t._synth_lock(audio, lock_name=".tts.shard-2-of-3.lock"):
                assert (audio / ".tts.shard-1-of-3.lock").is_file()
                assert (audio / ".tts.shard-2-of-3.lock").is_file()

        # 5) --shard 与互斥参数
        for kw in ({"redo": ["1"]}, {"apply_patch": True}, {"review": {"voice_stability": 4}}, {"allow_engine_mix": True}):
            with pytest.raises(SystemExit, match="互斥"):
                t.run(ep, shard="1/2", **kw)

    def test_分片中断续跑复用_含百段seg100与多句拆句段全量等价(self, tmp_path, monkeypatch):
        """P2-5 补盲：覆盖 index>=100（seg-100.wav）、多句拆句段（seg.index*100+i 子句序）
        的分片与全量 100% 等价，以及分片中途中断后的增量复用不重复合成已完成段。"""
        import wave

        data = tmp_path / "data"
        (data / "library").mkdir(parents=True)
        ep_full = data / "episodes" / "03-full-100"
        ep_sh = data / "episodes" / "03-shard-100"
        ep_full.mkdir(parents=True)
        ep_sh.mkdir(parents=True)
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir()
        (cfg_dir / "ref.wav").write_bytes(b"a")
        cfg_path = cfg_dir / "voice.json"
        cfg_path.write_text(json.dumps({
            "engine": "qwen3_tts", "model": "mlx-community/M-test",
            "ref_audio": str(cfg_dir / "ref.wav"), "seed_offset": 11,
            "emotions": {"平静叙述": {"emo_vector": None, "emo_alpha": 1.0}},
            "speed": {"慢": 0.92, "中": 1.0, "快": 1.08},
        }, ensure_ascii=False), encoding="utf-8")

        # 构造 100 段稿件，其中第 100 段为需要按句拆分的多句长段（触发 seg.index*100+i 子句重试派生）
        long_100 = (
            "这是一段超过九十字用来触发按句拆分逻辑的收尾总评段落。"
            "第二句用来验证第一百段拆句之后每句都按原段号一百来派生重试种子与拼接句级时间戳。"
            "第三句继续补足字数确保拆句逻辑在分片模式与全量模式下得到逐毫秒一致的产物结果。"
        )
        blocks = [f"## 段落 {i}\n配音：第{i}段短句。\n" for i in range(1, 100)]
        blocks.append(f"## 段落 100\n配音：{long_100}\n")
        script_md = "\n".join(blocks)
        (ep_full / "02-script.md").write_text(script_md, encoding="utf-8")
        (ep_sh / "02-script.md").write_text(script_md, encoding="utf-8")

        monkeypatch.setattr(paths, "DATA", data)
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)
        monkeypatch.setattr(t, "_asr_backends", lambda: ("stub", None))
        wav_text_map: dict[Path, str] = {}
        synth_calls: list[tuple[str, int]] = []

        class StubEngine:
            def __init__(self, cfg):
                self.kind = cfg["engine"]
                self.cfg = cfg
                self.seed_offset = int(cfg.get("seed_offset", 0))
                self.segment_seeds = {}

            def synthesize(self, text, dest, attempt, seed=0, emo_params=None, voice=None):
                wav_text_map[dest] = text
                synth_calls.append((text, seed))
                TestTtsShardingD178._write_pcm_wav(dest, secs=max(0.25, round(t.expected_duration(text), 3)))

        def fake_transcribe(p: Path) -> str:
            txt = wav_text_map[p]
            # 让第 100 段第 2 子句首轮故意失真 → 触发重试种子 2000 + 100*100 + 2 + 11 = 12013
            if "第二句用来验证第一百段" in txt and p.name.endswith(".1.wav"):
                return "完全错误的乱码内容甲乙丙丁"
            return txt

        def fake_probe_duration(p: Path) -> float:
            with wave.open(str(p), "rb") as w:
                return round(w.getnframes() / w.getframerate(), 3)

        def fake_concat(parts: list[Path], out: Path, gap: float = 0.0) -> None:
            total_frames = 0
            sr = 24000
            for idx_p, pp in enumerate(parts):
                with wave.open(str(pp), "rb") as w:
                    total_frames += w.getnframes()
                    sr = w.getframerate()
                if idx_p + 1 < len(parts) and gap > 0:
                    total_frames += int(round(sr * gap))
            TestTtsShardingD178._write_pcm_wav(out, secs=total_frames / sr, sr=sr)

        monkeypatch.setattr(t, "Engine", StubEngine)
        monkeypatch.setattr(t, "transcribe", fake_transcribe)
        monkeypatch.setattr(t, "probe_duration", fake_probe_duration)
        monkeypatch.setattr(t, "_concat_with_gap", fake_concat)
        monkeypatch.setattr(t, "_trim_silence", lambda _p, check_tail=False: None)
        monkeypatch.setattr(t, "_longest_gap", lambda _p: 0.0)

        # 全量跑 100 段 vs 4 分片跑（第 4 片含 seg-100.wav）
        full_mf = json.loads(t.run(ep_full, cfg_path=cfg_path).read_text(encoding="utf-8"))
        for k in (1, 2, 3, 4):
            t.run(ep_sh, cfg_path=cfg_path, shard=f"{k}/4")

        # 模拟分片 4 中途中断后重跑：已落盘 25 段应全量复用（0 次新合成），删掉 seg-100.wav 后只补配第 100 段
        synth_calls.clear()
        t.run(ep_sh, cfg_path=cfg_path, shard="4/4")
        assert synth_calls == [], "分片重跑未变段应 100% 增量复用"
        (ep_sh / "03-audio" / "seg-100.wav").unlink()
        t.run(ep_sh, cfg_path=cfg_path, shard="4/4")
        assert len(synth_calls) == 8 and all(txt in long_100 for txt, _ in synth_calls), (
            "仅重配第 100 段（首轮 4 次触发段内种子不一致重排再跑 4 次 = 8 次，76..99 段 0 次重配）"
        )
        # 实证首轮第 2 子句确实使用了 2000 + seg.index(100)*100 + 子句序(2) + seed_offset(11) = 12013
        assert any("第二句用来验证第一百段" in txt and sd == 12013 for txt, sd in synth_calls)

        merged_mf = json.loads(t.merge_shards(ep_sh, expected_total=4).read_text(encoding="utf-8"))
        assert merged_mf == full_mf
        seg100 = merged_mf["segments"][-1]
        assert seg100["index"] == 100 and seg100["file"] == "seg-100.wav"
        assert len(seg100["sentences"]) == 3
        assert seg100["seeds_used"] == [11, 11, 11]

    def test_分片增量复用_回退主manifest且处理残留与断续与切引擎守卫_D181(self, tmp_path, monkeypatch):
        """D181：已有主 manifest.json 的期次切到 `--shard k/N` 时必须复用未改段，
        绝不因 manifest.shard-k-of-N.json 尚不存在而把已审听的未改段全部重配；
        同时覆盖过期残留分片清单、同轮分片断续回填、及切引擎硬拦。"""
        import os
        import time

        data = tmp_path / "data"
        (data / "library").mkdir(parents=True)
        ep = data / "episodes" / "04-d181-reuse"
        ep.mkdir(parents=True)
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir()
        (cfg_dir / "ref.wav").write_bytes(b"r")
        cfg_path = cfg_dir / "voice.json"
        cfg_obj = {
            "engine": "qwen3_tts",
            "model": "mlx-community/M-d181",
            "ref_audio": str(cfg_dir / "ref.wav"),
            "seed_offset": 7,
            "emotions": {"平静叙述": {"emo_vector": None, "emo_alpha": 1.0}},
            "speed": {"慢": 0.92, "中": 1.0, "快": 1.08},
        }
        cfg_path.write_text(json.dumps(cfg_obj, ensure_ascii=False), encoding="utf-8")

        script_v1 = (
            "## 段落 1\n配音：第一段纯中文保持不动。\n\n"
            "## 段落 2\n配音：第二段旧文案待修改。\n\n"
            "## 段落 3\n配音：第三段纯中文保持不动。\n\n"
            "## 段落 4\n配音：第四段旧文案待修改。\n"
        )
        (ep / "02-script.md").write_text(script_v1, encoding="utf-8")

        monkeypatch.setattr(paths, "DATA", data)
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)
        monkeypatch.setattr(t, "_asr_backends", lambda: ("stub", None))

        wav_text_map: dict[Path, str] = {}
        synth_calls: list[str] = []

        class StubEngine:
            def __init__(self, cfg):
                self.kind = cfg["engine"]
                self.cfg = cfg
                self.seed_offset = int(cfg.get("seed_offset", 0))
                self.segment_seeds = {str(k): int(v) for k, v in (cfg.get("segment_seeds") or {}).items()}

            def synthesize(self, text, dest, attempt, seed=0, emo_params=None, voice=None):
                wav_text_map[dest] = text
                synth_calls.append(text)
                TestTtsShardingD178._write_pcm_wav(dest, secs=max(0.25, round(t.expected_duration(text), 3)))

        def fake_transcribe(p: Path) -> str:
            return wav_text_map[p]

        def fake_probe_duration(p: Path) -> float:
            with wave.open(str(p), "rb") as w:
                return round(w.getnframes() / w.getframerate(), 3)

        monkeypatch.setattr(t, "Engine", StubEngine)
        monkeypatch.setattr(t, "transcribe", fake_transcribe)
        monkeypatch.setattr(t, "probe_duration", fake_probe_duration)
        monkeypatch.setattr(t, "_trim_silence", lambda _p, check_tail=False: None)
        monkeypatch.setattr(t, "_longest_gap", lambda _p: 0.0)

        # 1) 首次单卡跑出主 manifest.json，模拟旧合成逻辑 v9 与已有人工打点
        main_mf_path = t.run(ep, cfg_path=cfg_path)
        main_doc = json.loads(main_mf_path.read_text(encoding="utf-8"))
        for row in main_doc["segments"]:
            row["synth_logic"] = 9
        main_doc["synth_logic"] = 9
        main_doc["human_review"] = {"overall": 5, "note": "v1 已审听"}
        main_mf_path.write_text(json.dumps(main_doc, ensure_ascii=False, indent=2), encoding="utf-8")

        # 2) 仅改第 2、4 段文案，第 1、3 段一字不动 → 双卡分片增量重配
        script_v2 = (
            "## 段落 1\n配音：第一段纯中文保持不动。\n\n"
            "## 段落 2\n配音：第二段改成带《书名号》的新文案。\n\n"
            "## 段落 3\n配音：第三段纯中文保持不动。\n\n"
            "## 段落 4\n配音：第四段改成带「引号」的新文案。\n"
        )
        (ep / "02-script.md").write_text(script_v2, encoding="utf-8")
        synth_calls.clear()

        sh1_path = t.run(ep, cfg_path=cfg_path, shard="1/2")
        sh2_path = t.run(ep, cfg_path=cfg_path, shard="2/2")
        assert len(synth_calls) == 2, f"仅应重配改动的 P2/P4，实际合成：{synth_calls}"
        assert any("第二段" in s for s in synth_calls) and any("第四段" in s for s in synth_calls)
        assert not any("第一段" in s or "第三段" in s for s in synth_calls)

        sh1_doc = json.loads(sh1_path.read_text(encoding="utf-8"))
        sh2_doc = json.loads(sh2_path.read_text(encoding="utf-8"))
        assert {r["index"]: r["synth_logic"] for r in sh1_doc["segments"]} == {1: 9, 2: t.SYNTH_LOGIC_VERSION}
        assert {r["index"]: r["synth_logic"] for r in sh2_doc["segments"]} == {3: 9, 4: t.SYNTH_LOGIC_VERSION}

        merged_path = t.merge_shards(ep, expected_total=2, cleanup=True)
        merged_doc = json.loads(merged_path.read_text(encoding="utf-8"))
        assert merged_doc["human_review"] == {"overall": 5, "note": "v1 已审听"}
        assert {r["index"]: r["synth_logic"] for r in merged_doc["segments"]} == {
            1: 9,
            2: t.SYNTH_LOGIC_VERSION,
            3: 9,
            4: t.SYNTH_LOGIC_VERSION,
        }

        # 3) 场景 3a：盘上残留旧 manifest.shard-1-of-2.json（mtime 严格早于主 manifest.json，且段 2 文本过时）
        #    → 应忽略过期分片清单、直接复用较新的主 manifest.json，零合成
        stale_sh1 = copy.deepcopy(sh1_doc)
        stale_sh1["segments"][1]["text"] = "过时旧文本"
        stale_sh1["segments"][1]["speakable"] = "过时旧文本"
        sh1_path.write_text(json.dumps(stale_sh1, ensure_ascii=False, indent=2), encoding="utf-8")
        now_ts = time.time()
        os.utime(sh1_path, (now_ts - 600, now_ts - 600))
        os.utime(merged_path, (now_ts, now_ts))

        synth_calls.clear()
        t.run(ep, cfg_path=cfg_path, shard="1/2")
        assert synth_calls == [], "主清单更新时应忽略过时残留分片清单，零重配"

        # 4) 场景 3b：同轮分片中途中断续跑（shard 清单 mtime 更新于主清单，仅写入了段 2，段 1 尚未写入）
        #    → 段 2 采信分片清单，段 1 回退复用主清单，零重配；若段 2 在分片清单里显式失配则不得回退主清单
        partial_sh1 = json.loads(sh1_path.read_text(encoding="utf-8"))
        partial_sh1["segments"] = [r for r in partial_sh1["segments"] if r["index"] == 2]
        sh1_path.write_text(json.dumps(partial_sh1, ensure_ascii=False, indent=2), encoding="utf-8")
        os.utime(merged_path, (now_ts - 60, now_ts - 60))
        os.utime(sh1_path, (now_ts + 60, now_ts + 60))

        synth_calls.clear()
        t.run(ep, cfg_path=cfg_path, shard="1/2")
        assert synth_calls == [], "进行中分片缺段应从主清单回填复用，零重配"
        resumed_sh1 = json.loads(sh1_path.read_text(encoding="utf-8"))
        assert [r["index"] for r in resumed_sh1["segments"]] == [1, 2]

        # 若段 2 在更新的分片清单里记录了不同文本（说明 wav 已被本片覆写且与现稿不符），不得回退主清单蒙混复用
        diverged_sh1 = copy.deepcopy(resumed_sh1)
        diverged_sh1["segments"][1]["text"] = "已被本片覆写的另一版本"
        sh1_path.write_text(json.dumps(diverged_sh1, ensure_ascii=False, indent=2), encoding="utf-8")
        os.utime(sh1_path, (now_ts + 120, now_ts + 120))
        synth_calls.clear()
        t.run(ep, cfg_path=cfg_path, shard="1/2")
        assert len(synth_calls) == 1 and "第二段" in synth_calls[0], "分片清单已记录的失配段不得回退主清单复用"

        # 5) 切引擎守卫：删掉分片清单后仅剩主 manifest.json（engine=qwen3_tts），用另一引擎跑分片必须硬拦
        sh1_path.unlink()
        other_cfg_path = cfg_dir / "voice_other.json"
        other_cfg_path.write_text(
            json.dumps({**cfg_obj, "engine": "qwen3_tts_cuda"}, ensure_ascii=False), encoding="utf-8"
        )
        with pytest.raises(SystemExit, match="引擎/模型变了"):
            t.run(ep, cfg_path=other_cfg_path, shard="1/2")


class TestNormalizeAdverbialDi:
    """状语助词「地」→「的」合成侧自动归一：保护名词/成语「地」，与回读质检同口径。"""

    def test_状语地转的且保护名词成语地(self):
        # 典型状语 + 碰撞后缀状语（心地/本地/当地/落地/荒地/地表/地道/地上/地摊）
        adv_cases = [
            ("真切地需要着她的歌", "真切的需要着她的歌"),
            ("不停地拍手", "不停的拍手"),
            ("毫不保留地唱出来", "毫不保留的唱出来"),
            ("认真细致地完成吧", "认真细致的完成吧"),
            ("前段耐心地铺垫压低", "前段耐心的铺垫压低"),
            ("漫不经心地揭开了真相", "漫不经心的揭开了真相"),
            ("原原本本地吐露了出来", "原原本本的吐露了出来"),
            ("直截了当地说", "直截了当的说"),
            ("干脆利落地把他解约", "干脆利落的把他解约"),
            ("一件不落地珍藏了十年", "一件不落的珍藏了十年"),
            ("破天荒地登出了专访", "破天荒的登出了专访"),
            ("激动地表示这首歌很强", "激动的表示这首歌很强"),
            ("冷静地道出了真相", "冷静的道出了真相"),
            ("不可思议地上下各扩宽", "不可思议的上下各扩宽"),
            ("一点滤镜不留地摊在桌面", "一点滤镜不留的摊在桌面"),
            ("她缓缓地走来", "她缓缓的走来"),
            ("悄悄地产生变化", "悄悄的产生变化"),
            ("她轻轻地面对镜头", "她轻轻的面对镜头"),
            ("她缓缓地下降", "她缓缓的下降"),
            ("她猛烈地震动", "她猛烈的震动"),
            ("积极地参与演出", "积极的参与演出"),
            ("她静静地旁观", "她静静的旁观"),
            ("让人悲伤地，只因是告别", "让人悲伤的，只因是告别"),
        ]
        for src, want in adv_cases:
            assert t.normalize_adverbial_di(src) == want, f"状语未正确转换: {src}"

        # 名词、处所、四字成语、日文姓氏、动宾叠词与读 dì 的「特地」绝不误改
        noun_cases = [
            "在当地的录音棚里",
            "去一个陌生地方",
            "按倒在地上",
            "站在落地窗前",
            "清唱落地，底下掌声雷动",
            "把金钱和土地分完",
            "平息天地怒火",
            "东日本大地震",
            "铺天盖地的恶评",
            "惊天动地的换声",
            "天经地义的事情",
            "扫地出门",
            "原地不动",
            "发源地与目的地",
            "立足之地被抹掉",
            "对特地来送行的少女",
            "被业界称为地狱吉他手",
            "他心地善良。",
            "这首歌很接地气。",
            "菊地创负责作曲。",
            "房地产公司",
            "在海地的演出",
            "随地吐痰",
            "小心地雷。",
            "小心地面结冰。",
            "这里是伤心地带。",
            "发生猛烈地震",
            "先扫扫地面再看看地下",
            "自然地理学研究地形。",
            "这里拥有天然地貌和天然地热。",
            "他们在秘密地点录制。",
            "两座城市同样地处北方",
            "日本常常地震",
            "这里家家地暖",
            "爸爸地下室里",
            "他把完整地砖撬开",
            "突然地动山摇",
            "的得地",
        ]
        for src in noun_cases:
            assert t.normalize_adverbial_di(src) == src, f"名词/成语地被误伤: {src}"

    def test_speakable与回读cer联动零误报且名词误读仍拦住(self, monkeypatch):
        monkeypatch.setattr(t.settings, "_readings", lambda: {})
        monkeypatch.setattr(t.settings, "_injections", lambda: {})
        # 1. 合成侧转「的」，字幕侧由外部保留原稿「地」
        assert t.speakable("他静静地唱完了这首歌。", "qwen3_tts_cuda") == "他静静的唱完了这首歌。"
        assert t.speakable("在当地举办了专场演出。", "qwen3_tts_cuda") == "在当地举办了专场演出。"
        # 2. 回读质检：稿件写「地」、TTS 念成「的」被 Whisper 转写为「的」→ 0 编辑距离
        assert t.cer("不停地拍手", "不停的拍手") == (0, 0.0)
        assert t.cer("真切地需要", "真切的需要") == (0, 0.0)
        # 3. 含未豁免拉丁词的回退路径（_ref_tokens_without_titles / non_latin_readback_passes）同口径一致
        assert t._non_latin_readback_passes("Aimer 静静地唱完了这首歌", "Aimer 静静的唱完了这首歌")
        # 4. expected_duration 对含状语「地」的已标定歌名保持命中
        monkeypatch.setattr(t.qc_readback, "_title_durs", lambda: {"轻轻地告诉你": 4.0})
        assert t.expected_duration("轻轻地告诉你", cpm=240) == pytest.approx(4.0)
        # 5. 名词「地」若真被念成「的」（dì→de），cer 必须抓出 1 处音节错误
        edits, _ = t.cer("当地录音棚", "当的录音棚")
        assert edits == 1

    def test_显式readings与pinyin_injections与overlay优先于状语地归一(self, monkeypatch):
        # 1. pinyin_injections 含「地」的键必须按原文命中，不能先被改成「的」导致失配
        monkeypatch.setattr(t.settings, "_readings", lambda: {"心地": "心弟", "深情地": "同键应跳过"})
        monkeypatch.setattr(t.settings, "_injections", lambda: {"深情地": "shen1 qing2 de5"})
        out, applied = t.speakable_traced("他心地善良，深情地唱着，又静静地退场。", "indextts")
        assert "心弟善良" in out, "readings 键必须按原文命中且产出不被后续改写"
        assert any(a["from"] == "深情地" for a in applied), "同键交拼音注入，原文含地键不可失配"
        assert "静静的退场" in out, "未被覆写的其他状语地仍正常归一"

        # 2. readings 替换产物含「地」时受保护；段级 overlay 含「地」键同样受保护
        monkeypatch.setattr(t.settings, "_readings", lambda: {"缓缓地": "慢慢地"})
        monkeypatch.setattr(t.settings, "_injections", lambda: {})
        overlay = {"injections": {"3": {"认真地": "ren4 zhen1 de5"}}}
        out2, applied2 = t.speakable_traced(
            "他缓缓地走来，认真地唱完，又轻声地告别。", "indextts", overlay=overlay, label="3"
        )
        assert "慢慢地走来" in out2, "readings 替换结果里的地不可被再次覆写"
        assert any(a["from"] == "认真地" for a in applied2), "段级 overlay 含地键必须命中"
        assert "轻声的告别" in out2, "其余状语地照常归一"



