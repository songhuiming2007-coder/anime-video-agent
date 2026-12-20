"""字幕 → 检索单元：该滤掉什么，以及滑窗怎么合并。

这个模块的全部风险都在**过滤**上。滤漏了不会报错——垃圾照样建成向量、照样被检索到、
分数照样落在阈值以上，只是切出来的画面是 OP 花瓣特效。

已经踩过两次，两次都是同一类东西：

- 2026-07-29 S3E02 建出 1010 个单元，619 个是 ASS 绘图坐标串。加了「必须含汉字」兜住。
- 2026-07-30 S1 每一集有 234 个漏网的。OP 特效每片花瓣带一个标题汉字，
  剥完标签正好是「坐标串 + 一个汉字」，汉字判据于是放行。
  **根因是 `_clean` 先剥 `{...}` 标签，把用来识别绘图的 `\\p1` 连同标签一起扔了**——
  判据依赖的信息在判据执行之前就没了。
"""

import json
from pathlib import Path

import numpy as np
import pytest

from pipeline import subindex


HEAD = """[Script Info]
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize
Style: Default,Arial,20
Style: OP-JP,Arial,20

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def ass(tmp_path, *events):
    p = tmp_path / "t.ass"
    p.write_text(HEAD + "\n".join(events) + "\n", encoding="utf-8")
    return p


def line(start, end, text, style="Default"):
    return (f"Dialogue: 0,0:00:{start:02d}.00,0:00:{end:02d}.00,"
            f"{style},,0,0,0,,{text}")


# OP 卡拉OK 的一片花瓣：绘图标签 + 坐标串 + 一个标题汉字
PETAL = r"{\move(470,-47,419,121)\p1\fad(100,200)}m 0 0 b -1 0 -3 -3 -4 -1 陽"


class TestDrawingFilter:
    def test_绘图事件被滤掉(self, tmp_path):
        f = ass(tmp_path,
                line(1, 4, "青春是谎言 亦是罪恶"),
                line(5, 8, PETAL, style="OP-JP"),
                line(9, 12, "盲目地肯定周遭的所有事物"))
        assert all("b -1 0" not in u.text for u in subindex.parse(f, "X", 1, 1))

    def test_带汉字的绘图串也要滤掉(self, tmp_path):
        # 这条就是 2026-07-30 那个 bug。花瓣尾巴上挂着「陽」，
        # 「必须含汉字」的判据放行了它，S1 每集因此漏进 234 个。
        f = ass(tmp_path, line(1, 4, PETAL, style="OP-JP"))
        assert subindex.parse(f, "X", 1, 1) == []

    def test_判据看原文不看清洗后的文本(self, tmp_path):
        # 守的是修复的**方式**：\p1 藏在 {...} 里，_clean 会把整段剥掉。
        # 如果哪天有人把过滤挪到 _clean 之后，这条会红。
        assert subindex.DRAW.search(PETAL)
        assert not subindex.DRAW.search(subindex.clean_text(PETAL))

    def test_p0_是关闭绘图不该误杀(self, tmp_path):
        # \p0 表示「绘图模式到此结束」，后面跟的是真台词
        f = ass(tmp_path, line(1, 4, r"{\p0}这是一句真台词"))
        assert len(subindex.parse(f, "X", 1, 1)) == 1

    def test_普通覆盖标签不受影响(self, tmp_path):
        f = ass(tmp_path,
                line(1, 4, r"{\an8}青春是谎言 亦是罪恶"),
                line(5, 8, "盲目地肯定周遭的所有事物"))
        out = subindex.parse(f, "X", 1, 1)
        assert out and out[0].text.startswith("青春是谎言")


class TestStyleFilter:
    """OP/ED/插曲歌词按 style 滤掉。

    2026-07-30 踩的：段落「过日子最怕的是有话不说、攒着」检索到 S01E10 与 S01E11
    的 **22:43.63——两集同一个时间码，因为那是片尾 ED**。

    最坏的一种陷阱：**语义最贴、画面完全不能用。** ED 歌词就是全剧主题的浓缩，
    对「说不出口」这类主题式查询命中率极高，分数正常，切出来是滚字幕的片尾。

    判据用 style 而不是时间窗：style 是字幕组自己声明的分类，
    最接近「这一行是不是台词」这个事实；时间窗每集不同（有的集没 OP）。
    """

    KEEP = ["Sub-CN", "Text-cn", "Sub-JP", "Sub-CN-BZ", "Text-cnup",
            "Sub-CNUP", "Default", "Inner"]
    DROP = ["OP-CN", "ED-CN", "EDCN", "EDCN-b", "EDCN-yui", "EDCN-yui-2",
            "In-CN", "bgm-cn", "Title", "title", "Title-Yokoku", "STAFF", "Gamen"]

    def test_对话样式全部放行(self):
        for s in self.KEEP:
            assert not subindex.non_dialogue_re().match(s), s

    def test_歌词与标题样式全部滤掉(self):
        # 这 13 个是春物三季实际用到的命名，逐季不同（OP-CN / EDCN / EDCN-yui…）
        for s in self.DROP:
            assert subindex.non_dialogue_re().match(s), s

    def test_Inner_不会被当成_In_误杀(self):
        # `^in` 要求后面接分隔符或语言码，否则「Inner」这类内心独白样式会被连带滤掉
        assert not subindex.non_dialogue_re().match("Inner")
        assert subindex.non_dialogue_re().match("In-CN")

    def test_裸JP样式被滤掉_但SubJP不受牵连(self):
        # 2026-08-09 罪恶王冠（诸神字幕组）：日文轨样式就叫裸 "JP"，不落进任何前缀规则，
        # 全靠 KANA 兜底——但纯汉字的日文词/人名零假名，会被当中文台词漏进索引
        # （实测漏了 183 条：「桜満集」「了解」「作戦開始」…）。精确匹配，不是前缀匹配，
        # 就是为了不牵连 Sub-JP 这类已有样式。
        assert subindex.non_dialogue_re().match("JP")
        assert subindex.non_dialogue_re().match("jp")
        assert not subindex.non_dialogue_re().match("Sub-JP")
        assert not subindex.non_dialogue_re().match("JPSC")

    def test_纯汉字日文人名不会当中文台词进索引(self, tmp_path):
        # test_裸JP样式被滤掉 保证的是「style 判据挡住了它」；这条守的是端到端结果——
        # 光有 style 判据、`parse()` 没接上就是白测。角色本名「桜満集」零假名，
        # 光靠 KANA 判据会放行，必须靠 style="JP" 才能挡住。
        f = ass(tmp_path,
                line(1, 4, "青春是谎言 亦是罪恶"),
                line(5, 8, "桜満集", style="JP"),
                line(9, 12, "盲目地肯定周遭的所有事物"))
        assert all("桜満集" not in u.text for u in subindex.parse(f, "X", 1, 1))

    def test_反序命名的插曲歌词样式也被滤掉(self):
        # 2026-08-09 罪恶王冠：插曲歌词样式叫 CN_song/JP_song/Eng.song——跟已有的
        # song_CN_ed 是同一个陷阱（语义贴题、画面是别的），只是复合顺序反了，
        # 前缀规则抓不到，实测漏了 16+22 条，用后缀匹配补上。
        for s in ("CN_song", "JP_song", "Eng.song", "cn_song"):
            assert subindex.non_dialogue_re().match(s), s
        # 不能因为加了后缀匹配就误伤真台词样式——它们都不以 song 结尾
        for s in self.KEEP:
            assert "song" not in s.lower()

    def test_NOTE样式被滤掉(self):
        # 2026-08-09 罪恶王冠：NOTE 混标译注（多数，如「Daath：希伯来语…」）与极少数
        # 唯一承载某个画面文字的真台词。两难之下选「宁可漏，不可错」，整个 style 滤掉——
        # 详细取舍见 subindex.py 里 NON_DIALOGUE_STYLE 上方的注释。
        assert subindex.non_dialogue_re().match("NOTE")
        assert subindex.non_dialogue_re().match("note")

    def test_Designer样式被滤掉(self):
        # 2026-12-15 花束般的恋爱（猪猪字幕组）：片头制作人员表（海报/翻译/校对/时间，5 层 \clip 叠字）
        # 标在 Designer 样式下，必须滤除以免在原声段 SRC 字幕中竖排刷屏。
        assert subindex.non_dialogue_re().match("Designer")
        assert subindex.non_dialogue_re().match("designer-staff")

    def test_次回预告独立样式前缀与后缀全部滤掉_且不误伤N25对白轨(self):
        # D7：独立预告 style（前缀 Yokoku/Preview/预告/予告，或后缀 -Yokoku/_preview/-预告）
        # 一律滤除；原本 Title-Yokoku 只靠 ^title 命中，Sub-Yokoku / Yokoku-CN 会漏网。
        for s in ("Yokoku", "yokoku", "Yokoku-CN", "Preview", "Preview-CN",
                  "次回予告", "下集预告", "预告", "予告",
                  "Sub-Yokoku", "CN_yokoku", "Sub-Preview", "CN-预告", "Text.yokoku"):
            assert subindex.non_dialogue_re().match(s), s
        # 三番正片主对白轨（Sub-CN/Text-cn/CN/Default/DefaultUP）与 N25 君名 JPN 对白轨绝不误伤
        for s in ("Sub-CN", "Text-cn", "CN", "Default", "DefaultUP", "JPN"):
            assert not subindex.non_dialogue_re().match(s), s

    def test_机制读表_新命名只改config不改代码(self):
        # N46：表是 config 内容。机制（四类匹配）对任意表生效——新字幕组命名
        # 只改 project.json 即可生效，不需要动 pipeline/。
        custom = dict(subindex._DEFAULT_NON_DIALOGUE_STYLES)
        custom["prefix"] = custom["prefix"] + ["pv"]
        re_custom = subindex.build_non_dialogue_re(custom)
        assert re_custom.match("PV-CN")
        assert not re_custom.match("Sub-CN")
        # 默认表不认识 PV（证明上一条断言不是机制无条件放行）
        assert not subindex.build_non_dialogue_re(
            subindex._DEFAULT_NON_DIALOGUE_STYLES).match("PV-CN")

    def test_坏表诚实报错_不编出匹配一切的正则(self):
        # N46 评审补：表是人改的 config。空表 / 空串条目 / 字符串代替列表 / 过宽前缀
        # 都会让 match 对一切 style 为真，整部番对白被静默丢光——必须在加载时报错。
        import pytest
        bad_tables = [
            {},                                                  # 空表
            {"prefix": []},                                      # 全空列表
            {"prefix": [""]},                                    # 空串条目
            {"prefix": "title"},                                 # 字符串代替列表
            {"prefix": ["title", "s"]},                          # 过宽前缀吞掉 Sub-CN
            {"prefix": ["title"], "exact": ["cn"]},              # 精确命中主对白 CN
            {"prefix": ["title"], "exact": [""]},                # 空串但不吞主对白：只有形状校验能抓
        ]
        for table in bad_tables:
            with pytest.raises(ValueError):
                subindex.build_non_dialogue_re(table)
        with pytest.raises(ValueError):
            subindex.build_non_dialogue_re(["title"])  # type: ignore[arg-type]

    def test_accessor真的读config_而不是固定用默认表(self, monkeypatch):
        # N46 评审补：config 表与默认表同值时，「accessor 忽略 config」是等价行为，
        # 其它用例都看不出来；这里把 config 换成带 pv 的表，accessor 必须跟着变。
        from pipeline import paths as _paths
        custom = dict(subindex._DEFAULT_NON_DIALOGUE_STYLES)
        custom["prefix"] = custom["prefix"] + ["pv"]
        monkeypatch.setattr(_paths, "_CONF", {"subtitle": {"non_dialogue_styles": custom}})
        monkeypatch.setattr(subindex, "_NON_DIALOGUE_RE", None)
        assert subindex.non_dialogue_re().match("PV-CN")
        assert not subindex.non_dialogue_re().match("Sub-CN")

    def test_config表与代码默认值行为一致(self):
        # N46：project.json 里的表与代码默认表同值（paths.conf 纪律：default 等于原硬编码值），
        # 两者对 KEEP/DROP 全表行为一致——配置漂移会在这一步现形。
        from pipeline import paths as _paths
        cfg_table = _paths.conf("subtitle.non_dialogue_styles", None)
        assert cfg_table == subindex._DEFAULT_NON_DIALOGUE_STYLES
        for s in self.KEEP:
            assert not subindex.build_non_dialogue_re(cfg_table).match(s), s
        for s in self.DROP:
            assert subindex.build_non_dialogue_re(cfg_table).match(s), s

    def test_project_example_模板与代码默认非对白表严格一致(self):
        # 防本机 gitignored config/project.json 掩盖 project.example.json 漂移（无本地配置时 paths.conf 回退读模板）
        import json
        from pipeline import paths as _paths

        example = json.loads((_paths.CONFIG / "project.example.json").read_text(encoding="utf-8"))
        assert example["subtitle"]["non_dialogue_styles"] == subindex._DEFAULT_NON_DIALOGUE_STYLES

    def test_次回预告台词不进索引_而主对白轨与N25不受误伤(self, tmp_path):
        f = ass(tmp_path,
                line(1, 4, "青春是谎言 亦是罪恶", style="Sub-CN"),
                line(5, 8, "京都啊 八幡有想去的地方吗", style="Yokoku-CN"),
                line(9, 12, "我想守护这睡颜", style="Sub-Yokoku"),
                line(13, 16, "从你的前前前世开始我就一直在找你", style="JPN"),
                line(17, 20, "盲目地肯定周遭的所有事物", style="Sub-CN"))
        out = subindex.parse(f, "春物", 1, 1)
        assert [(u.start, u.end, u.text) for u in out] == [
            (1.0, 16.0, "青春是谎言 亦是罪恶 从你的前前前世开始我就一直在找你"),
            (13.0, 20.0, "从你的前前前世开始我就一直在找你 盲目地肯定周遭的所有事物"),
            (17.0, 20.0, "盲目地肯定周遭的所有事物"),
        ]

    def test_ED_歌词不进索引(self, tmp_path):
        f = ass(tmp_path,
                line(1, 4, "青春是谎言 亦是罪恶"),
                line(5, 8, "直到最后 我还是无法坦率起来", style="ED-CN"),
                line(9, 12, "盲目地肯定周遭的所有事物"))
        assert all("坦率" not in u.text for u in subindex.parse(f, "X", 1, 1))

    def test_滤掉歌词不会把相邻台词并到一起(self, tmp_path):
        # 滤是在滑窗**之前**做的，所以歌词行不会在窗口里占位。
        # 反过来（先滑窗再滤）会留下一个只剩半句的单元。
        f = ass(tmp_path,
                line(1, 4, "青春是谎言 亦是罪恶"),
                line(5, 8, "歌词歌词歌词", style="OP-CN"),
                line(9, 12, "盲目地肯定周遭的所有事物"))
        out = subindex.parse(f, "X", 1, 1)
        assert out[0].text == "青春是谎言 亦是罪恶 盲目地肯定周遭的所有事物"


class TestOtherFilters:
    def test_日文行滤掉(self, tmp_path):
        # 双语字幕中日同文件。检索查询是中文，混进日文既翻倍单元数，
        # 又会让滑窗把中日两句并成一个单元。
        f = ass(tmp_path,
                line(1, 4, "我是雪之下雪乃"),
                line(5, 8, "私は雪ノ下雪乃"),
                line(9, 12, "盲目地肯定周遭的所有事物"))
        assert all("私" not in u.text for u in subindex.parse(f, "X", 1, 1))

    def test_字幕组信息滤掉(self, tmp_path):
        f = ass(tmp_path,
                line(1, 4, "青春是谎言 亦是罪恶"),
                line(5, 8, "本字幕由诸神字幕组制作 仅供交流学习"),
                line(9, 12, "盲目地肯定周遭的所有事物"))
        assert all("字幕组" not in u.text for u in subindex.parse(f, "X", 1, 1))

    def test_单字不进索引(self, tmp_path):
        # 纯语气词对检索无价值，而且卡拉OK 逐字特效会产生大量单字事件
        f = ass(tmp_path,
                line(1, 4, "啊"),
                line(5, 8, "青春是谎言 亦是罪恶"),
                line(9, 12, "盲目地肯定周遭的所有事物"))
        assert all(u.text != "啊" for u in subindex.parse(f, "X", 1, 1))


class TestWindow:
    def test_滑窗合并相邻两句(self, tmp_path):
        # WINDOW=2：窗口=1 语义信号不足，窗口=3 混入无关台词。
        f = ass(tmp_path,
                line(1, 4, "青春是谎言 亦是罪恶"),
                line(5, 8, "讴歌青春之辈往往欺人欺己"),
                line(9, 12, "盲目地肯定周遭的所有事物"))
        out = subindex.parse(f, "X", 1, 1)
        assert out[0].text == "青春是谎言 亦是罪恶 讴歌青春之辈往往欺人欺己"

    def test_时间区间覆盖窗内全部台词(self, tmp_path):
        # 单元的时间区间是要拿去切视频的。取不全就会切掉半句话。
        f = ass(tmp_path,
                line(1, 4, "青春是谎言 亦是罪恶"),
                line(5, 8, "讴歌青春之辈往往欺人欺己"))
        u = subindex.parse(f, "X", 1, 1)[0]
        assert u.start == pytest.approx(1.0) and u.end == pytest.approx(8.0)

    def test_末句自己成一个单元(self, tmp_path):
        # 滑窗到末尾时只剩一句，仍然要建——否则最后一句检索不到
        f = ass(tmp_path,
                line(1, 4, "青春是谎言 亦是罪恶"),
                line(5, 8, "讴歌青春之辈往往欺人欺己"))
        assert subindex.parse(f, "X", 1, 1)[-1].text == "讴歌青春之辈往往欺人欺己"

    def test_番名季集原样带上(self, tmp_path):
        # 索引目录是全局的，跨番过滤全靠这三个字段
        f = ass(tmp_path,
                line(1, 4, "青春是谎言 亦是罪恶"),
                line(5, 8, "讴歌青春之辈往往欺人欺己"))
        u = subindex.parse(f, "春物", 2, 4)[0]
        assert (u.anime, u.season, u.episode) == ("春物", 2, 4)


class TestMeta:
    """索引必须自描述模型身份（ADR-0003）。

    **理由是这类不一致不会自己暴露。** 维度不同会崩（`np.vstack` 或 `vecs @ q` 抛异常），
    那算运气好；**同维度换模型不会崩**——余弦照样算得出来，分数照样落在看起来正常的
    区间，照样过阈值、照样返回 Top-K、照样渲染出片。

    2026-08-03 之前这个文件里只有台词和时间码，靠「只有一个人、只有一台机器、
    没改过模型」侥幸没出事。
    """

    def test_旧格式当场失败并给出重建命令(self):
        # 旧格式是裸列表。它建的时候用的什么模型无从得知，
        # 而拿 bge-base 的查询去打一份 bge-small 建的索引不会报错，只会静默变差。
        with pytest.raises(SystemExit, match="reindex"):
            subindex._check([{"anime": "春物"}], Path("春物_S01E01.json"))

    def test_换了模型就失败(self):
        d = {"meta": {"model_id": "BAAI/bge-small-zh-v1.5"}, "units": []}
        with pytest.raises(SystemExit, match="不可比"):
            subindex._check(d, Path("x.json"))

    def test_模型一致就放行(self):
        d = {"meta": {"model_id": subindex.MODEL_NAME, "revision": None},
             "units": [{"anime": "春物"}]}
        assert subindex._check(d, Path("x.json")) == [{"anime": "春物"}]

    def test_元信息带上检索约定(self):
        # 窗口和查询前缀变了，向量空间的含义就变了，但维度不变、不会崩
        m = subindex.meta(768)
        assert m["window"] == subindex.WINDOW
        assert m["query_prefix"] == subindex.QUERY_PREFIX
        assert m["dim"] == 768


class TestSearchEpisode:
    """ADR-0004 集掩码：给了集号就**只在该集内打分**。

    集号是剧情知识，比语义分更强——跨季/跨集的高分顶掉正确画面是本期
    （2026-08-09）踩的真 bug（段 19 正确的 S01E08 0.653 输给跨季 S04E05 0.506）。
    所以过滤进打分这一步，不是检索之后过滤；打分本身和掩码前完全一样。
    """

    def _units(self):
        return [
            subindex.Unit("东京喰种", 1, 7, 100.0, 103.0, "甲"),
            subindex.Unit("东京喰种", 1, 7, 200.0, 203.0, "乙"),
            subindex.Unit("东京喰种", 1, 8, 300.0, 303.0, "丙"),
            subindex.Unit("东京喰种", 2, 7, 400.0, 403.0, "丁"),
        ]

    def _embed(self, units):
        """把文本映射到二维向量，让点积可算：查询 = e0，各单元分数可指定。"""
        v = {"甲": [0.9, 0.1], "乙": [0.8, 0.2],
             "丙": [0.7, 0.3], "丁": [0.6, 0.4]}

        def embed(texts, is_query=False):
            rows = [[1.0, 0.0]] if is_query else [v[t] for t in texts]
            return np.array(rows, dtype=np.float32)
        return embed

    def test_不给集号_全量打分_与掩码前行为一致(self, monkeypatch):
        units = self._units()
        monkeypatch.setattr(subindex, "embed", self._embed(units))
        hits = subindex.search("q", np.array([[.9, .1], [.8, .2], [.7, .3], [.6, .4]]),
                               units, k=4)
        assert [(round(sc, 3), (u.season, u.episode, u.text)) for sc, u in hits] == [
            (0.9, (1, 7, "甲")), (0.8, (1, 7, "乙")),
            (0.7, (1, 8, "丙")), (0.6, (2, 7, "丁"))]

    def test_给集号_只在该集内打分(self, monkeypatch):
        units = self._units()
        monkeypatch.setattr(subindex, "embed", self._embed(units))
        hits = subindex.search("q", np.array([[.9, .1], [.8, .2], [.7, .3], [.6, .4]]),
                               units, k=4, season=1, episode=7)
        assert [(u.season, u.episode) for _, u in hits] == [(1, 7), (1, 7)]

    def test_该集在索引里没有单元_返回空(self, monkeypatch):
        units = self._units()
        monkeypatch.setattr(subindex, "embed", self._embed(units))
        hits = subindex.search("q", np.array([[.9, .1], [.8, .2], [.7, .3], [.6, .4]]),
                               units, season=3, episode=1)
        assert hits == []                # 空结果走降级链，不是硬失败

    def test_集号只给一个_当场报错(self, monkeypatch):
        units = self._units()
        monkeypatch.setattr(subindex, "embed", self._embed(units))
        with pytest.raises(SystemExit):
            subindex.search("q", np.array([[.9, .1]]), units, season=1)


class TestEncoding:
    """字幕编码探测（2026-08-09，罪恶王冠 ep09-22 外挂字幕触发）。

    ASS 没有强制编码，`pysubs2.load` 不传 `encoding` 时按 UTF-8 硬解。
    之前所有番的外挂字幕恰好都是 UTF-8，这条分支从没被走到过；罪恶王冠的
    `.GB.ass`/`.BIG5.ass` 是 Windows 工具存出来的 UTF-16 LE 带 BOM，
    不探测直接送进 pysubs2.load 会当场 UnicodeDecodeError，phase0 在 ep09 就地崩溃。
    """

    def test_utf16le_bom_识别为utf16(self, tmp_path):
        f = tmp_path / "t.ass"
        f.write_bytes(b"\xff\xfe")
        assert subindex.sniff_encoding(f) == "utf-16"

    def test_utf16be_bom_识别为utf16(self, tmp_path):
        f = tmp_path / "t.ass"
        f.write_bytes(b"\xfe\xff")
        assert subindex.sniff_encoding(f) == "utf-16"

    def test_无bom时退回utf8sig(self, tmp_path):
        # utf-8-sig 对没有 BOM 的普通 UTF-8 同样安全：找不到 BOM 就按普通 UTF-8 解，
        # 不会影响任何现有素材（其余全部番的外挂字幕都是这种情况）。
        f = tmp_path / "t.ass"
        f.write_text("普通 UTF-8 文件", encoding="utf-8")
        assert subindex.sniff_encoding(f) == "utf-8-sig"

    def test_utf16文件能被parse正确解析(self, tmp_path):
        # 这条就是 2026-08-09 那个 bug 的复现：不传 encoding 时这里会 UnicodeDecodeError
        f = tmp_path / "t.ass"
        f.write_text(HEAD + line(1, 4, "青春是谎言 亦是罪恶") + "\n", encoding="utf-16")
        out = subindex.parse(f, "X", 1, 1)
        assert out and out[0].text == "青春是谎言 亦是罪恶"


class TestPairCriterion:
    """索引成对判据（2026-08-16 审计 2-1）：.json 与 .npy 都在才算「已索引」。

    索引是两段写、没有事务。崩溃残骸（npy 在、json 缺）此前被 phase0 的
    跳过判据当成「已索引」、被 status 的 *.npy glob 数进六条数字——检索池
    实际少一集而对账全绿，正是「六条数字」要防的那种假绿。
    """

    def test_只有npy不算已索引(self, tmp_path):
        (tmp_path / "春物_S01E01.npy").write_bytes(b"")
        assert subindex.has_index(tmp_path, "春物", 1, 1) is False

    def test_只有json不算已索引(self, tmp_path):
        (tmp_path / "春物_S01E01.json").write_text("{}", encoding="utf-8")
        assert subindex.has_index(tmp_path, "春物", 1, 1) is False

    def test_成对才算已索引(self, tmp_path):
        (tmp_path / "春物_S01E01.npy").write_bytes(b"")
        (tmp_path / "春物_S01E01.json").write_text("{}", encoding="utf-8")
        assert subindex.has_index(tmp_path, "春物", 1, 1) is True

    def test_别的集不算(self, tmp_path):
        (tmp_path / "春物_S01E02.npy").write_bytes(b"")
        (tmp_path / "春物_S01E02.json").write_text("{}", encoding="utf-8")
        assert subindex.has_index(tmp_path, "春物", 1, 1) is False


class TestLoadAllFilterBeforeCheck:
    """load_all 先按番过滤、再做元信息校验（2026-08-16 审计 2-8）。

    _check 对旧格式/换模型的文件直接 SystemExit，而索引目录是全局的——
    别的番有一个坏文件，当前番的检索就被拦死，报错还指向别人的文件。
    """

    def _ep_file(self, tmp_path, name, ep, anime):
        import numpy as np
        d = {"meta": {"model_id": subindex.MODEL_NAME, "revision": None},
             "units": [{"anime": anime, "season": 1, "episode": ep,
                        "start": 0.0, "end": 2.0, "text": "台词"}]}
        (tmp_path / f"{name}.json").write_text(
            json.dumps(d, ensure_ascii=False), encoding="utf-8")
        np.save(tmp_path / f"{name}.npy", np.zeros((1, 768), dtype=np.float32))

    def test_他番的旧格式索引不拦当前番(self, tmp_path):
        import numpy as np
        # 他番：旧格式（裸列表）——_check 会当场 SystemExit 要求重建
        (tmp_path / "他番_S01E01.json").write_text(
            json.dumps([{"anime": "他番"}]), encoding="utf-8")
        np.save(tmp_path / "他番_S01E01.npy", np.zeros((1, 768), dtype=np.float32))
        # 当前番：正常索引
        self._ep_file(tmp_path, "春物_S01E02", 2, "春物")
        vecs, units = subindex.load_all(tmp_path, "春物")
        assert len(units) == 1 and units[0].anime == "春物"

    def test_向量与台词条数对不上当场失败(self, tmp_path):
        """重建一集时在 .npy 与 .json 两步写之间被打断：新向量配旧台词，两份文件都在，
        成对判据放行，而从这一集起 vecs 与 units 下标整体错位、命中静默指向别的台词。
        变异：去掉 load_all 的条数核对 → 照常加载，本条红。"""
        import numpy as np
        self._ep_file(tmp_path, "春物_S01E01", 1, "春物")
        np.save(tmp_path / "春物_S01E01.npy", np.zeros((2, 768), dtype=np.float32))   # 新向量 2 条，旧台词 1 条
        with pytest.raises(SystemExit, match="对不上"):
            subindex.load_all(tmp_path, "春物")

    def test_当前番自己的坏索引仍然拦(self, tmp_path):
        # 反向护栏：先过滤≠不校验——当前番的旧格式文件照样当场失败
        (tmp_path / "春物_S01E01.json").write_text(
            json.dumps([{"anime": "春物"}]), encoding="utf-8")
        import numpy as np
        np.save(tmp_path / "春物_S01E01.npy", np.zeros((1, 768), dtype=np.float32))
        with pytest.raises(SystemExit, match="reindex"):
            subindex.load_all(tmp_path, "春物")


class TestSubindexPerfGuards:
    """2026-11 子索引性能护栏：延迟导入 ML 栈、离线优先加载、按番前缀预筛与回退。"""

    def test_导入subindex不拉起torch和sentence_transformers(self):
        import subprocess
        import sys

        r = subprocess.run(
            [sys.executable, "-c",
             "import sys, pipeline.subindex; "
             "assert 'sentence_transformers' not in sys.modules; "
             "assert 'torch' not in sys.modules"],
            capture_output=True, text=True, check=False,
        )
        assert r.returncode == 0, r.stderr

    def test_离线优先加载缓存_缺缓存再回退联网(self, monkeypatch):
        import sys
        import types

        calls: list[tuple[str, dict]] = []

        class _Hit:
            def __init__(self, name, **kw):
                calls.append((name, kw))

        fake_st = types.SimpleNamespace(SentenceTransformer=_Hit)
        snap_calls: list[tuple[str, dict]] = []

        def fake_snap(repo_id, **kw):
            snap_calls.append((repo_id, kw))
            return "/fake/cache/snapshots/rev1"

        monkeypatch.setitem(sys.modules, "sentence_transformers", fake_st)
        monkeypatch.setitem(sys.modules, "huggingface_hub", types.SimpleNamespace(snapshot_download=fake_snap))
        obj = subindex._load_sentence_transformer("BAAI/bge-base-zh-v1.5")
        assert isinstance(obj, _Hit)
        assert snap_calls == [("BAAI/bge-base-zh-v1.5", {"local_files_only": True})]
        assert calls == [("/fake/cache/snapshots/rev1", {"local_files_only": True})]

        calls.clear()

        def fake_snap_miss(repo_id, **kw):
            raise OSError("local cache miss")

        monkeypatch.setitem(sys.modules, "huggingface_hub", types.SimpleNamespace(snapshot_download=fake_snap_miss))
        obj2 = subindex._load_sentence_transformer("BAAI/bge-base-zh-v1.5")
        assert isinstance(obj2, _Hit)
        assert calls == [("BAAI/bge-base-zh-v1.5", {})]

    def test_前缀预筛不读他番文件_元字符与跨番混剪均不静默丢番(self, tmp_path):
        # 他番放损坏 JSON：单番正常命中时若预筛失效全目录扫描会 JSONDecodeError 崩掉
        (tmp_path / "他番_S01E01.json").write_text("{corrupt", encoding="utf-8")
        (tmp_path / "他番_S01E01.npy").write_bytes(b"")

        def _write(fname: str, anime_name: str, text: str) -> None:
            doc = {"meta": {"model_id": subindex.MODEL_NAME, "revision": None},
                   "units": [{"anime": anime_name, "season": 1, "episode": 1,
                              "start": 0.0, "end": 2.0, "text": text}]}
            (tmp_path / f"{fname}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            np.save(tmp_path / f"{fname}.npy", np.zeros((1, 768), dtype=np.float32))

        _write("春物_S01E01", "春物", "春物台词")
        _write("Fate [UBW]_S01E01", "Fate [UBW]", "圣杯台词")

        vecs, units = subindex.load_all(tmp_path, "春物")
        assert vecs.shape == (1, 768) and [u.anime for u in units] == ["春物"]

        # H3a：番名含 glob 元字符 [ ] 时必须经 glob.escape 命中，不静默漏载也不触发全目录读坏文件
        vecs_meta, units_meta = subindex.load_all(tmp_path, ["春物", "Fate [UBW]"])
        assert vecs_meta.shape == (2, 768)
        assert {u.anime for u in units_meta} == {"春物", "Fate [UBW]"}

        # H3b：跨番混剪中有一部番为非规范文件名（不含 `<番>_` 前缀）时，必须回退全目录加载两部番，
        # 不许因第一部番命中前缀而把第二部番静默丢弃
        sub = tmp_path / "mixed"
        sub.mkdir()
        for fname, aname in (("春物_S01E01", "春物"), ("custom_legacy", "旧番")):
            doc = {"meta": {"model_id": subindex.MODEL_NAME, "revision": None},
                   "units": [{"anime": aname, "season": 1, "episode": 1,
                              "start": 0.0, "end": 2.0, "text": aname}]}
            (sub / f"{fname}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            np.save(sub / f"{fname}.npy", np.zeros((1, 768), dtype=np.float32))
        vecs2, units2 = subindex.load_all(sub, ["春物", "旧番"])
        assert vecs2.shape == (2, 768) and {u.anime for u in units2} == {"春物", "旧番"}


class TestM1MultilingualAndSRT:
    """M1：多语种 bge-m3 模型/维度严格校验、NO_MATCH 隔离、SRT 听障清洗、双语拆行与纯外语放行。"""

    def test_srt听障标签清洗且不误伤正常括号台词与内心独白(self, tmp_path):
        # Blocker 4 回归：正常括号注释/内心独白必须完整保留，不能被 SDH 正则盲删
        assert subindex.clean_text("(我真的能做到吗)") == "(我真的能做到吗)"
        assert subindex.clean_text("他在1945年(广岛核爆前)辞职了") == "他在1945年(广岛核爆前)辞职了"
        assert subindex.clean_text("I told him (and everyone else) to leave.") == "I told him (and everyone else) to leave."

        srt = tmp_path / "sdh.srt"
        srt.write_text(
            "1\n00:00:01,000 --> 00:00:03,000\n[dramatic music] 我们走吧 (sighs)\n\n"
            "2\n00:00:04,000 --> 00:00:06,000\n♪ Soft violin playing ♪\n\n"
            "3\n00:00:07,000 --> 00:00:09,000\n<i>别回头看</i> [door slams]\n",
            encoding="utf-8",
        )
        units = subindex.parse(srt, "电影", 1, 1)
        assert units[0].text == "我们走吧 别回头看"
        assert all("music" not in u.text and "sighs" not in u.text and "♪" not in u.text for u in units)

    def test_中英双语单事件合并行优先取中文不混英文(self, tmp_path):
        srt = tmp_path / "bilingual.srt"
        srt.write_text(
            "1\n00:00:01,000 --> 00:00:04,000\n理论只能带你走这么远\nTheory will take you only so far.\n\n"
            "2\n00:00:05,000 --> 00:00:08,000\n我们没有退路了\nWe have no way back.\n",
            encoding="utf-8",
        )
        units = subindex.parse(srt, "奥本海默", 1, 1)
        assert units[0].text == "理论只能带你走这么远 我们没有退路了"
        assert all("Theory" not in u.text and "way back" not in u.text for u in units)

    def test_纯英文字幕整份无汉字或混入少量汉字时仍保留全部英文台词(self, tmp_path):
        srt = tmp_path / "en_only.srt"
        srt.write_text(
            "1\n00:00:01,000 --> 00:00:03,000\n[orchestra swells]\n\n"
            "2\n00:00:04,000 --> 00:00:07,000\nTheory will take you only so far.\n\n"
            "3\n00:00:08,000 --> 00:00:11,000\n(whispering) Now I am become Death.\n",
            encoding="utf-8",
        )
        units = subindex.parse(srt, "Oppenheimer", 1, 1)
        assert len(units) == 2
        assert units[0].text == "Theory will take you only so far. Now I am become Death."
        assert all("orchestra" not in u.text and "whispering" not in u.text for u in units)

        # Blocker 3 回归：英语片混入 1 行汉字（如牌匾/一句中文）不得丢光全片英文台词
        srt_mixed = tmp_path / "en_with_one_zh.srt"
        srt_mixed.write_text(
            "1\n00:00:01,000 --> 00:00:03,000\n谢谢你们\n\n"
            "2\n00:00:04,000 --> 00:00:06,000\nTheory will take you only so far.\n\n"
            "3\n00:00:07,000 --> 00:00:09,000\nNow I am become Death.\n\n"
            "4\n00:00:10,000 --> 00:00:12,000\nThe destroyer of worlds.\n\n"
            "5\n00:00:13,000 --> 00:00:15,000\nCan you hear the music?\n",
            encoding="utf-8",
        )
        units2 = subindex.parse(srt_mixed, "Oppenheimer", 1, 1)
        assert len(units2) == 5
        assert any("Theory will take you only so far." in u.text for u in units2)
        assert any("Can you hear the music?" in u.text for u in units2)

    def test_bge_m3元信息与严格模型维度校验及跨池混载拦截(self, tmp_path, monkeypatch):
        from pipeline import paths as _paths

        m = subindex.meta(1024, model_name=subindex.MULTILINGUAL_MODEL)
        assert m["model_id"] == "BAAI/bge-m3"
        assert m["dim"] == 1024
        assert m["query_prefix"] == ""

        # 模型声明 bge-m3 但维度写成 768 → 硬失败
        bad_spec = {"meta": {**m, "dim": 768}, "units": []}
        with pytest.raises(SystemExit, match="维度"):
            subindex._check(bad_spec, Path("bad.json"), rev=None, expected_model="BAAI/bge-m3")

        # 元信息写 1024 但 .npy 实际列数 768 → 硬失败
        with pytest.raises(SystemExit, match="实际维度"):
            subindex._check({"meta": m, "units": []}, Path("bad.json"), rev=None,
                            expected_model="BAAI/bge-m3", actual_dim=768)

        # Minor 1 回归：meta 缺 dim 字段但 .npy 实际维度与模型标准维度不符 → 仍硬失败
        no_dim = {"meta": {"model_id": "BAAI/bge-m3", "revision": None, "query_prefix": ""}, "units": []}
        with pytest.raises(SystemExit, match="实际维度"):
            subindex._check(no_dim, Path("nodim.json"), rev=None, expected_model="BAAI/bge-m3", actual_dim=768)

        # 按池配置切换 bge-m3 正常加载 1024 维；若磁盘 .npy 是 768 维则拦截
        monkeypatch.setattr(
            _paths, "_CONF",
            {"subtitle": {"embed_model_by_pool": {"奥本海默": "BAAI/bge-m3"}}},
        )
        doc = {
            "meta": {"model_id": "BAAI/bge-m3", "revision": None, "dim": 1024, "query_prefix": ""},
            "units": [{"anime": "奥本海默", "season": 1, "episode": 1, "start": 0.0, "end": 3.0, "text": "台词"}],
        }
        (tmp_path / "奥本海默_S01E01.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        np.save(tmp_path / "奥本海默_S01E01.npy", np.zeros((1, 1024), dtype=np.float32))
        vecs, units = subindex.load_all(tmp_path, "奥本海默")
        assert vecs.shape == (1, 1024) and len(units) == 1

        # 跨池联合加载混用 bge-base-zh-v1.5 与 bge-m3 → 硬失败
        with pytest.raises(SystemExit, match="混用了不同字幕向量模型"):
            subindex.load_all(tmp_path, ["春物", "奥本海默"])

        # anime=None 扫描目录同时遇到 bge-m3 文件（当前默认 bge-base）→ 拦截
        with pytest.raises(SystemExit, match="不可比"):
            subindex.load_all(tmp_path, None)

        # 同池跨集维度不一致（未知自定义模型走 seen_dim 守卫）→ 拦截
        custom_dir = tmp_path / "custom"
        custom_dir.mkdir()
        for ep_n, dim_n in ((1, 32), (2, 64)):
            cdoc = {
                "meta": {"model_id": "custom/embed-v1", "revision": None, "dim": dim_n, "query_prefix": ""},
                "units": [{"anime": "测试", "season": 1, "episode": ep_n, "start": 0.0, "end": 2.0, "text": "词"}],
            }
            (custom_dir / f"测试_S01E{ep_n:02d}.json").write_text(json.dumps(cdoc), encoding="utf-8")
            np.save(custom_dir / f"测试_S01E{ep_n:02d}.npy", np.zeros((1, dim_n), dtype=np.float32))
        with pytest.raises(SystemExit, match="前序索引维度"):
            subindex.load_all(custom_dir, "测试", model_name="custom/embed-v1")

        np.save(tmp_path / "奥本海默_S01E01.npy", np.zeros((1, 768), dtype=np.float32))
        with pytest.raises(SystemExit, match="维度"):
            subindex.load_all(tmp_path, "奥本海默")

    def test_bge_m3未标定NO_MATCH拒绝静默沿用0_45_标定后透传clips与recheck(self, monkeypatch):
        from pipeline import clips, paths as _paths, recheck

        monkeypatch.setattr(_paths, "_CONF", {})
        assert subindex.no_match_threshold("春物") == pytest.approx(0.45)

        monkeypatch.setattr(
            _paths, "_CONF",
            {"subtitle": {"embed_model_by_pool": {"奥本海默": "BAAI/bge-m3"}}},
        )
        with pytest.raises(SystemExit, match="尚未标定 NO_MATCH"):
            subindex.no_match_threshold("奥本海默")

        monkeypatch.setattr(
            _paths, "_CONF",
            {"subtitle": {
                "embed_model_by_pool": {"奥本海默": "BAAI/bge-m3"},
                "no_match_by_pool": {"奥本海默": 0.52},
            }},
        )
        assert subindex.no_match_threshold("奥本海默") == pytest.approx(0.52)

        # Blocker 5 / Major 5 回归：recheck._rerun_candidates 与 clips._ladder 正确透传 bge-m3 model_name 与 floor
        seen = []

        def fake_search(q, vecs, units, k, season=None, episode=None, model_name=None):
            seen.append((q, model_name))
            return [(0.55, subindex.Unit("奥本海默", 1, 1, 10.0, 14.0, "台词"))]

        monkeypatch.setattr(clips, "search", fake_search)
        shot = {"query": "引爆", "alt": None, "text": "引爆", "episode": None, "person": None}
        hits, _ = recheck._rerun_candidates(
            shot, None, None, None, floor=0.52, model_name="BAAI/bge-m3"
        )
        assert len(hits) == 1 and seen == [("引爆", "BAAI/bge-m3")]


class TestSpCueIndexBuild:
    """B4 回归：`subindex.build(..., sp=N)` 生成 `<pool>_SPxx.json` 供原声段字幕闭环，不污染主池检索。"""

    def test_建SP字幕索引可被subcues读取且不污染load_all(self, tmp_path: Path, monkeypatch):
        from pipeline import paths as _paths, subcues

        srt = tmp_path / "interview.srt"
        srt.write_text(
            "1\n00:00:10,000 --> 00:00:12,500\n现在我成了死神。\n\n"
            "2\n00:00:13,000 --> 00:00:15,500\n世界的毁灭者。\n\n"
            "3\n00:00:16,000 --> 00:00:18,500\n我们都知道世界不一样了。\n",
            encoding="utf-8",
        )
        idx_dir = tmp_path / "library" / "index"
        n = subindex.build(srt, "奥本海默", None, 1, idx_dir, sp=1)
        assert n == 3
        assert subindex.has_index(idx_dir, "奥本海默", None, 1, sp=1) is True
        assert (idx_dir / "奥本海默_SP01.json").is_file()
        assert not (idx_dir / "奥本海默_SP01.npy").exists()

        monkeypatch.setattr(_paths, "DATA", tmp_path)
        cues = subcues.load_cues("奥本海默", "SP01")
        assert cues == [
            (10.0, 13.0, "现在我成了死神。"),
            (13.0, 15.5, "世界的毁灭者。"),
            (16.0, 18.5, "我们都知道世界不一样了。"),
        ]
        # 仅有 SP 字幕索引时 load_all 不会误加载（报无索引而非崩在缺 .npy 或混维）
        with pytest.raises(SystemExit, match="先跑 build"):
            subindex.load_all(idx_dir, "奥本海默")

        # 非法 sp<=0 或 sp>999 均统一以 SystemExit 拒绝（不泄裸 ValueError）
        with pytest.raises(SystemExit, match="--sp"):
            subindex.build(srt, "奥本海默", None, 0, idx_dir, sp=0)
        with pytest.raises(SystemExit, match="--sp"):
            subindex.build(srt, "奥本海默", None, 0, idx_dir, sp=1000)


class TestThreadSafetyAndAtomicSave:
    """Perf v2 P6 审查修复：subindex.model()/embed() 源头线程安全与 _atomic_save 异常清理。"""

    def test_多线程并发model仅加载一次且返回同一实例(self, monkeypatch):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        import time

        monkeypatch.setattr(subindex, "_model", None)
        monkeypatch.setattr(subindex, "_models", {})
        lock = threading.Lock()
        load_calls = 0

        def slow_loader(mid):
            nonlocal load_calls
            time.sleep(0.03)
            with lock:
                load_calls += 1
            return object()

        monkeypatch.setattr(subindex, "_load_sentence_transformer", slow_loader)
        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(subindex.model) for _ in range(6)]
            objs = [f.result() for f in futs]
        assert load_calls == 1
        assert len({id(o) for o in objs}) == 1

    def test_多线程并发embed编码最大并发度为1(self, monkeypatch):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        import time

        lock = threading.Lock()
        active = 0
        max_active = 0

        class _StubEncoder:
            def encode(self, texts, **kwargs):
                nonlocal active, max_active
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                try:
                    time.sleep(0.03)
                    return np.ones((len(texts), 4), dtype=np.float32)
                finally:
                    with lock:
                        active -= 1

        stub = _StubEncoder()
        monkeypatch.setattr(subindex, "_model", stub)
        monkeypatch.setattr(subindex, "_models", {subindex.MODEL_NAME: stub})

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(subindex.embed, [f"句{i}"]) for i in range(4)]
            arrs = [f.result() for f in futs]
        assert max_active == 1
        assert all(a.shape == (1, 4) and a.dtype == np.float32 for a in arrs)

    def test_atomic_save失败清理残留tmp且正常落盘无tmp(self, tmp_path, monkeypatch):
        dest = tmp_path / "ep.npy"
        subindex._atomic_save(dest, np.zeros((2, 4), dtype=np.float32))
        assert dest.is_file()
        assert list(tmp_path.glob(".*.tmp")) == []

        dest_fail = tmp_path / "fail.npy"
        monkeypatch.setattr(
            subindex.np, "save",
            lambda f, v: (_ for _ in ()).throw(OSError("disk full")),
        )
        with pytest.raises(OSError, match="disk full"):
            subindex._atomic_save(dest_fail, np.zeros((2, 4), dtype=np.float32))
        assert not dest_fail.exists()
        assert list(tmp_path.glob(".*.tmp")) == []



