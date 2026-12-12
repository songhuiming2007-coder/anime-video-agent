"""试听型音乐时间轴：解析与推导是纯函数，任何带 `音乐段` 标记的期都走这里。

可复用性约束（CLAUDE.md 总纲）：
- 只依赖稿子的标准格式（`## 音乐段 Mx` / `音乐:` / `过渡:` 行）与
  config/bgm.json 的曲库结构，不绑任何一部番的曲目名。
- 测试用本期的真实稿子，但断言只谈结构（事件序列），不写死曲目时长。
"""

import json
from pathlib import Path

import pytest

from pipeline import music as m


SCRIPT = """# 测试稿

## 音乐段 M1 · 开头

音乐: `测试曲甲` 完整版 00:00-00:15
状态: 前景试听，旁白停止
过渡: 试听结束后自然降为 BGM，进入段落 1

## 段落 1

配音：第一段。

## 音乐段 M2 · 经典段落

音乐: `测试曲甲` 完整版 04:23-04:46
状态: 前景试听，旁白停止
过渡: 结尾自然淡出

## 段落 2

配音：第二段。

## 音乐段 M3 · 尾段

音乐: `测试曲乙` 完整版 00:00-01:00
状态: 前景试听，旁白停止
过渡: 结束后自然进入下一首，不加解释性旁白

## 段落 3

配音：第三段。

音乐: `测试曲乙` 继续播放至完整版结束
状态: 旁白结束后不再说话，不淡出，让歌曲自然结束
"""


MANIFEST = {"segments": [
    {"index": 1, "duration": 10.0},
    {"index": 2, "duration": 10.0},
    {"index": 3, "duration": 10.0},
]}


def _bgm() -> dict:
    return {"tracks": {
        "测试曲甲": {"path": "x.flac", "dur": 300.0, "lufs": -10.0},
        "测试曲乙": {"path": "y.flac", "dur": 200.0, "lufs": -8.0},
    }}


@pytest.fixture(autouse=True)
def _real_track_files(tmp_path: Path, monkeypatch):
    """`_track_for` 的配置前置校验（2026-08-18 复盘②）要求曲目文件真实存在。

    测试不碰 ffmpeg/真音频，空文件只是「存在」这个事实的载体；
    paths.ROOT 指到 tmp，路径解析与线上一致。
    """
    for name in ("x.flac", "y.flac", "s.flac"):
        (tmp_path / name).write_bytes(b"")
    monkeypatch.setattr(m.paths, "ROOT", tmp_path)


@pytest.fixture
def episode(tmp_path: Path) -> Path:
    (tmp_path / "02-script.md").write_text(SCRIPT, encoding="utf-8")
    return tmp_path


class TestParseScriptMusic:
    def test_块与曲目和时间(self, episode):
        blocks = m.parse_script_music(episode / "02-script.md")
        assert [b.label for b in blocks] == ["M1", "M2", "M3"]
        assert blocks[0].title == "测试曲甲"
        assert (blocks[0].t0, blocks[0].t1) == (0.0, 15.0)
        assert (blocks[1].t0, blocks[1].t1) == (263.0, 286.0)

    def test_固定起止时间(self, episode):
        # M3 现在是 00:00-01:00；t1=None 的场景由「结束」写法覆盖
        blocks = m.parse_script_music(episode / "02-script.md")
        assert blocks[2].t1 == 60.0

    def test_到结束写法_t1为None(self, tmp_path):
        (tmp_path / "02-script.md").write_text(
            "## 音乐段 M1\n\n音乐: `测试曲乙` 完整版 02:10-结束\n"
            "状态: 前景试听，旁白停止\n过渡: 结束后自然进入下一首\n",
            encoding="utf-8")
        blocks = m.parse_script_music(tmp_path / "02-script.md")
        assert blocks[0].t0 == 130.0
        assert blocks[0].t1 is None

    def test_过渡判定(self, episode):
        blocks = m.parse_script_music(episode / "02-script.md")
        assert [b.after for b in blocks] == ["bgm", "fade", "fade"]


class TestBuildTimeline:
    def test_时间轴累计(self, episode):
        plan = m.build_timeline(episode, MANIFEST, _bgm())
        # M1 15s + 段1 10s + M2 23s + 段2 10s + M3 60s + 段3 10s = 128s，
        # 段 3 后曲乙 natural 从曲目 60s 播到 200s（140s）→ 成片 268s
        assert plan["total_duration"] == pytest.approx(268.0)
        starts = {s["index"]: s["start"] for s in plan["segments"]}
        assert starts[1] == pytest.approx(15.0)
        assert starts[2] == pytest.approx(15 + 10 + 23)
        assert starts[3] == pytest.approx(15 + 10 + 23 + 10 + 60)

    def test_曲目内事件序列(self, episode):
        plan = m.build_timeline(episode, MANIFEST, _bgm())
        by_name = {t["name"]: t for t in plan["tracks"]}
        # 曲甲：前景 0-15（M1）→ BGM 15-（段1 长度）→ 跳 263 前景（M2）
        evs = by_name["测试曲甲"]["events"]
        assert [(e["vol"], e["t0"], e["t1"]) for e in evs] == [
            ("foreground", 0.0, 15.0),
            ("bgm", 15.0, 15.0 + 10.0),          # 段 1 覆盖 10s
            ("foreground", 263.0, 286.0),
        ]

    def test_bgm覆盖到下一个音乐段(self, episode):
        plan = m.build_timeline(episode, MANIFEST, _bgm())
        evs = plan["tracks"][0]["events"]
        bgm = [e for e in evs if e["vol"] == "bgm"][0]
        # BGM 从 15s 到 M2 开始（段 1 结束 = 25s）
        assert bgm["at"] == pytest.approx(15.0)
        assert bgm["t1"] == pytest.approx(25.0)

    def test_段落9自然收尾(self, episode):
        plan = m.build_timeline(episode, MANIFEST, _bgm())
        by_name = {t["name"]: t for t in plan["tracks"]}
        nat = [e for e in by_name["测试曲乙"]["events"]
               if e["vol"] == "natural"]
        assert nat, "段落块内的「继续播放至完整版结束」要产生 natural 事件"
        # M3 前景 0-60，段 3 结束后（128s 处）从曲目 60s 接续播到曲目结束
        assert nat[0]["t0"] == pytest.approx(60.0)
        assert nat[0]["t1"] == pytest.approx(200.0)
        assert nat[0]["at"] == pytest.approx(128.0)

    def test_无音乐段的稿子_返回空blocks(self, tmp_path):
        (tmp_path / "02-script.md").write_text(
            "## 段落 1\n\n配音：第一段。\n\n## 段落 2\n\n配音：第二段。\n",
            encoding="utf-8")
        plan = m.build_timeline(tmp_path, MANIFEST, _bgm())
        assert plan["blocks"] == []
        assert plan["tracks"] == []
        assert plan["total_duration"] == pytest.approx(20.0)


class TestBgmContinuationBounds:
    """BGM 延续事件的曲目内终点不许超曲目全长（2026-08-16 审计 2-13）。

    渲染端 `-ss t0 -t dur` 对超界静默截短，中段音乐空缺；render 的时长校验
    只查音乐床总长（amix longest 不变），测不出中段空洞。
    """

    def test_延续事件超全长当场失败(self, tmp_path: Path):
        # 前景 90-95s（5s），after=bgm 要再铺 30s（段落 1）→ 曲目内需播到
        # 125s，超过全长 100s
        (tmp_path / "02-script.md").write_text(
            "## 音乐段 M1\n\n音乐: `短曲` 完整版 01:30-01:35\n"
            "状态: 前景试听，旁白停止\n过渡: 试听结束后降为 BGM\n\n"
            "## 段落 1\n\n配音：第一段。\n", encoding="utf-8")
        bgm = {"tracks": {"短曲": {"path": "s.flac", "dur": 100.0, "lufs": -9.0}}}
        manifest = {"segments": [{"index": 1, "duration": 30.0}]}
        with pytest.raises(SystemExit, match="曲目全长"):
            m.build_timeline(tmp_path, manifest, bgm)

    def test_延续事件在全长之内照常构建(self, tmp_path: Path):
        (tmp_path / "02-script.md").write_text(
            "## 音乐段 M1\n\n音乐: `短曲` 完整版 01:30-01:35\n"
            "状态: 前景试听，旁白停止\n过渡: 试听结束后降为 BGM\n\n"
            "## 段落 1\n\n配音：第一段。\n", encoding="utf-8")
        bgm = {"tracks": {"短曲": {"path": "s.flac", "dur": 200.0, "lufs": -9.0}}}
        manifest = {"segments": [{"index": 1, "duration": 30.0}]}
        plan = m.build_timeline(tmp_path, manifest, bgm)
        evs = plan["tracks"][0]["events"]
        assert [(e["vol"], e["t0"], e["t1"]) for e in evs] == [
            ("foreground", 90.0, 95.0), ("bgm", 95.0, 125.0)]


class TestNaturalOutroTail:
    """自然收尾估时：**只认稿子里声明的那一首**。

    2026-09-13 三期实测的旧行为：check_script 在正文里扫「第一个出现过的曲名」，
    而且 `break` 只跳出内层循环——跨番期每池各加一次。三期把 EGOIST 的《最後の花弁》
    （124s）与 罪恶王冠 的《Departures》（166s）都算成了收尾曲，而声明的其实是
    《Last Song》（真值 166s）：估时虚高 124s，白压窄了 617 字的口播带。
    一期/二期回头重算也分别虚高 76s / 244s。
    """

    def test_按声明的曲目算一次(self, episode, monkeypatch):
        monkeypatch.setattr(m, "load_tracks_multi", lambda ep: _bgm())
        blocks = m.parse_script_music(episode / "02-script.md")
        # SCRIPT 正文里出现过 测试曲甲，收尾声明是 测试曲乙（dur 200，同曲前景已播到 60s）
        assert m.natural_outro_tail(episode, blocks) == pytest.approx(140.0)

    def test_没声明收尾就是零(self, tmp_path, monkeypatch):
        monkeypatch.setattr(m, "load_tracks_multi", lambda ep: _bgm())
        (tmp_path / "02-script.md").write_text(
            "## 音乐段 M1\n\n音乐: `测试曲甲` 完整版 00:00-00:15\n"
            "状态: 前景试听，旁白停止\n过渡: 淡出\n\n## 段落 1\n\n配音：第一段。\n",
            encoding="utf-8")
        blocks = m.parse_script_music(tmp_path / "02-script.md")
        assert m.natural_outro_tail(tmp_path, blocks) == 0.0

    def test_声明的曲目不在曲库则当场报FAIL(self, episode, monkeypatch):
        """不静默估 0：那首曲子本来也渲染不出来，早报比渲染到一半才发现好。"""
        monkeypatch.setattr(m, "load_tracks_multi", lambda ep: {"tracks": {}})
        blocks = m.parse_script_music(episode / "02-script.md")
        with pytest.raises(SystemExit, match="曲库匹配"):
            m.natural_outro_tail(episode, blocks)


class TestTrackForValidation:
    """曲目记录前置校验（2026-08-18 复盘②）：缺字段 / 文件不存在在解析
    时间轴时当场报——不拦的话错会流到渲染中段的 ffmpeg（文件不存在）
    或音量算术（lufs 为 None 时 TypeError），报错离病根隔好几层。
    """

    def test_缺lufs报错(self):
        bgm = {"tracks": {"曲": {"path": "x.flac", "dur": 100.0}}}
        with pytest.raises(SystemExit, match="lufs"):
            m._track_for("曲", bgm)

    def test_文件不存在报错(self):
        bgm = {"tracks": {"曲": {"path": "不存在.flac", "dur": 100.0, "lufs": -9.0}}}
        with pytest.raises(SystemExit, match="不存在"):
            m._track_for("曲", bgm)


class TestNaturalContinuationBounds:
    """自然收尾事件边界防御（审计加固）：自然收尾若已播完当场报错，拒绝负时长。"""

    def test_自然收尾前已播完当场失败(self, tmp_path: Path):
        # 前景已播到 100s（曲目全长 100s），后续段落再请求自然收尾至结束
        (tmp_path / "02-script.md").write_text(
            "## 音乐段 M1\n\n音乐: `满曲` 完整版 00:00-01:40\n"
            "状态: 前景试听，旁白停止\n过渡: 结尾自然淡出\n\n"
            "## 段落 1\n\n配音：第一段。\n\n"
            "音乐: `满曲` 继续播放至完整版结束\n", encoding="utf-8")
        (tmp_path / "m.flac").touch()
        bgm = {"tracks": {"满曲": {"path": "m.flac", "dur": 100.0, "lufs": -9.0}}}
        manifest = {"segments": [{"index": 1, "duration": 10.0}]}
        with pytest.raises(SystemExit, match="已经播完"):
            m.build_timeline(tmp_path, manifest, bgm)


    def test_记录齐全照常返回(self):
        rec = {"path": "x.flac", "dur": 100.0, "lufs": -9.0}
        assert m._track_for("曲", {"tracks": {"曲": rec}}) is rec


class TestAvsyncBlock:
    """形态 2 音画同源块（ADR-0013）：源片原声与画面切自同一源片同一时间码。

    每条断言对应一个声明不完整/自相矛盾的写法——同源块的崩法不是报错，
    是「被当成形态 1 CD 试听静默跑掉」（查曲库失败离病根很远，或更糟：
    画面切源片、声音放 CD 的两张皮没人拦）。
    """

    _HEAD = "## 段落 1\n\n配音：第一段。\n\n"
    _TAIL = "\n## 段落 2\n\n配音：第二段。\n"

    def _write(self, tmp_path: Path, body: str) -> Path:
        script = tmp_path / "02-script.md"
        script.write_text(self._HEAD + body + self._TAIL, encoding="utf-8")
        return script

    def test_解析同源块(self, tmp_path: Path):
        script = self._write(tmp_path,
            "## 音乐段 M5 · 现场海啸\n\n"
            "源片原声: `测试企划 SP04` 00:21.60-00:41.60\n"
            "状态: 前景试听，旁白停止\n音画同源: 是\n过渡: 淡出\n画面: 同源\n")
        (blk,) = [b for b in m.parse_script_music(script) if b.label == "M5"]
        assert blk.avsync == "测试企划 SP04"
        assert blk.t0 == 21.6 and blk.t1 == 41.6
        assert blk.after == "fade" and blk.visual is None

    def test_原声字幕_默认开_可关_只认开关(self, tmp_path: Path):
        """D86：番剧集试看默认配原片字幕；`原声字幕: 关` 关掉；别的值与非同源块里写都当场报。"""
        base = ("## 音乐段 M5\n\n源片原声: `测试企划 SP04` 00:21.60-00:41.60\n"
                "状态: 前景试听，旁白停止\n音画同源: 是\n过渡: 淡出\n画面: 同源\n")
        (blk,) = [b for b in m.parse_script_music(self._write(tmp_path, base)) if b.label == "M5"]
        assert blk.src_subs is True
        (blk,) = [b for b in m.parse_script_music(self._write(tmp_path, base + "原声字幕: 关\n")) if b.label == "M5"]
        assert blk.src_subs is False
        with pytest.raises(SystemExit, match="开 / 关"):
            m.parse_script_music(self._write(tmp_path, base + "原声字幕: 不要\n"))
        with pytest.raises(SystemExit, match="不是音画同源块"):
            m.parse_script_music(self._write(tmp_path,
                "## 音乐段 M1\n\n音乐: `曲` 0:00-0:20\n过渡: 淡出\n原声字幕: 关\n"))

    def test_缺音画同源声明当场失败(self, tmp_path: Path):
        script = self._write(tmp_path,
            "## 音乐段 M5\n\n源片原声: `测试企划 SP04` 00:21.60-00:41.60\n"
            "状态: 前景试听，旁白停止\n过渡: 淡出\n画面: 同源\n")
        with pytest.raises(SystemExit, match="音画同源"):
            m.parse_script_music(script)

    def test_画面必须是同源(self, tmp_path: Path):
        script = self._write(tmp_path,
            "## 音乐段 M5\n\n源片原声: `测试企划 SP04` 00:21.60-00:41.60\n"
            "状态: 前景试听，旁白停止\n音画同源: 是\n过渡: 淡出\n"
            "画面: 测试企划 SP05 00:01\n")
        with pytest.raises(SystemExit, match="同源"):
            m.parse_script_music(script)

    def test_过渡只认淡出(self, tmp_path: Path):
        script = self._write(tmp_path,
            "## 音乐段 M5\n\n源片原声: `测试企划 SP04` 00:21.60-00:41.60\n"
            "状态: 前景试听，旁白停止\n音画同源: 是\n过渡: 降为 BGM\n画面: 同源\n")
        with pytest.raises(SystemExit, match="淡出"):
            m.parse_script_music(script)

    def test_时间区间为空当场失败(self, tmp_path: Path):
        script = self._write(tmp_path,
            "## 音乐段 M5\n\n源片原声: `测试企划 SP04` 00:41.60-00:21.60\n"
            "状态: 前景试听，旁白停止\n音画同源: 是\n过渡: 淡出\n画面: 同源\n")
        with pytest.raises(SystemExit, match="区间为空"):
            m.parse_script_music(script)

    def test_同源块占时间槽但不产曲目事件(self, tmp_path: Path):
        """同源块占 20s 成片槽位、进 blocks（渲染切画面用），
        但 tracks 为空——进曲目事件序列 = 音乐床在该槽位不再静音（两张皮）。"""
        self._write(tmp_path,
            "## 音乐段 M5\n\n源片原声: `测试企划 SP04` 00:21.60-00:41.60\n"
            "状态: 前景试听，旁白停止\n音画同源: 是\n过渡: 淡出\n画面: 同源\n")
        manifest = {"segments": [{"index": 1, "duration": 10.0},
                                 {"index": 2, "duration": 10.0}]}
        plan = m.build_timeline(tmp_path, manifest, {"tracks": {}})
        assert plan["tracks"] == []
        (blk,) = plan["blocks"]
        assert blk["avsync"] == "测试企划 SP04"
        assert blk["dur"] == 20.0 and blk["t0"] == 21.6
        # 时间轴：段 1（10s）→ M5（20s）→ 段 2（10s），总长 40s
        assert plan["total_duration"] == 40.0
        assert [s["start"] for s in plan["segments"]] == [0.0, 30.0]

    def test_自然收尾画面声明(self, tmp_path: Path):
        """`收尾画面:` 显式指定长源：收尾默认继承同曲前景块画面源（短 MV 必越界），
        声明后事件直接带该画面——没写时 visual 为 None（继承行为不变）。"""
        (tmp_path / "02-script.md").write_text(
            "## 音乐段 M1\n\n音乐: `测试曲甲` 完整版 00:00-00:15\n"
            "状态: 前景试听，旁白停止\n过渡: 结尾自然淡出\n\n"
            "## 段落 1\n\n配音：第一段。\n\n"
            "音乐: `测试曲甲` 继续播放至完整版结束\n"
            "收尾画面: 测试番 SP05 13:26.00\n", encoding="utf-8")
        manifest = {"segments": [{"index": 1, "duration": 10.0}]}
        plan = m.build_timeline(tmp_path, manifest, _bgm())
        nat = [e for tr in plan["tracks"] for e in tr["events"] if e["vol"] == "natural"]
        assert len(nat) == 1 and nat[0]["visual"] == "测试番 SP05 13:26.00"


class TestBgmOnlyBlock:
    """背景铺底块（对齐 cue 乐章设计）：零时长、只做 BGM 边界与铺底事件。

    缺口实录：「段 1–4 片头前奏铺底」「段 17–20 英雄前奏铺底」这类**没有前景试听**
    的段落，「前景试听后降为 BGM」一条路表达不了——不是内容不要，是机制没有。
    """

    def _write(self, tmp_path: Path, body: str) -> Path:
        script = tmp_path / "02-script.md"
        script.write_text(body, encoding="utf-8")
        return script

    def _join(self, tmp_path, start="00:12", mode="", duration=30.495, slot=""):
        self._write(tmp_path,
            f"## 音乐段 B1\n音乐: `测试曲甲` 完整版 {start}\n状态: 背景铺底\n{mode}\n"
            f"## 段落 1\n配音：甲。\n{slot}\n## 段落 2\n配音：乙。\n"
            "## 音乐段 M1\n音乐: `测试曲甲` 完整版 00:43-01:32\n过渡: 降为 BGM\n"
            "## 段落 3\n配音：丙。\n")
        mf = {"segments": [{"index": i, "duration": d}
                           for i, d in enumerate((10, duration - 10, 5), 1)]}
        return m.build_timeline(tmp_path, mf, _bgm())["tracks"][0]["events"]

    @pytest.mark.parametrize("duration", [30.495, 31.455])
    def test_同曲反推只动铺底且降音量不累加斜坡(self, tmp_path, duration):
        from pipeline.render import _runs, _vol_expr
        events = self._join(tmp_path, duration=duration)
        bed, fg, tail = events
        assert bed["t0"] == pytest.approx(43 - duration)
        assert bed["join"] == "M1" and bed["t1"] == pytest.approx(fg["t0"])
        assert (fg["t0"], fg["t1"], fg["at"]) == (43, 92, duration)
        assert tail["at"] == pytest.approx(duration + 49)
        assert len(_runs(events)) == 1
        assert f"lt(t,{duration + 49:.3f})," in _vol_expr(events, -10)

    def test_连续跨原声冻结且跳转保留(self, tmp_path):
        from pipeline.render import _runs
        slot = "## 原声段 C1\n来源: `SP01` 00:03-00:13\n"
        events = self._join(tmp_path, "00:00", "同曲衔接: 连续", slot=slot)
        assert events[0]["t0"] == pytest.approx(12.505)
        assert events[1]["t0"] == pytest.approx(22.505)
        assert events[2]["at"] == pytest.approx(40.495)
        assert list(map(len, _runs(events))) == [1, 3]
        for start, mode, want in [("00:12.125", "同曲衔接: 跳转", 12.125),
                                  ("00:12-00:43", "", 12), ("00:01", "", 1)]:
            bed = self._join(tmp_path, start, mode)[0]
            assert bed["t0"] == want and "join" not in bed

    def test_连续不能越过曲首或忽略显式范围(self, tmp_path):
        with pytest.raises(SystemExit, match="曲首"):
            self._join(tmp_path, "00:00", "同曲衔接: 连续", duration=43.2)
        for start, mode in [("00:12-00:42", "连续"), ("00:12-结束", "连续"), ("00:10", "乱填")]:
            with pytest.raises(SystemExit, match="同曲衔接"):
                self._join(tmp_path, start, "同曲衔接: " + mode)

        # 同曲衔接不能写在前景块
        sc = self._write(tmp_path,
            "## 音乐段 M1\n音乐: `测试曲甲` 完整版 00:00-00:10\n"
            "状态: 前景试听，旁白停止\n过渡: 淡出\n同曲衔接: 连续\n")
        with pytest.raises(SystemExit, match="同曲衔接仅限铺底"):
            m.parse_script_music(sc)

        # 同曲衔接: 连续 后方没有紧随的同曲前景块 → FAIL
        self._write(tmp_path,
            "## 音乐段 B1\n音乐: `测试曲甲` 完整版 00:00\n状态: 背景铺底\n同曲衔接: 连续\n"
            "## 段落 1\n配音：甲。\n"
            "## 音乐段 M1\n音乐: `测试曲乙` 完整版 00:00-00:10\n过渡: 淡出\n")
        with pytest.raises(SystemExit, match="紧随的同曲前景"):
            m.build_timeline(tmp_path, {"segments": [{"index": 1, "duration": 5.0}]}, _bgm())

    def test_mv_sync正常产出与四条拒绝守卫(self, tmp_path):
        self._write(tmp_path,
            "## 音乐段 M1\n音乐: `测试曲甲` 完整版 00:43-01:32\n"
            "状态: 前景试听，旁白停止\n过渡: 淡出\n画面: SP02 0:44\nMV同步: 是\n"
            "## 段落 1\n配音：甲。\n")
        (blk,) = m.parse_script_music(tmp_path / "02-script.md")
        assert blk.mv_sync is True
        plan = m.build_timeline(tmp_path, {"segments": [{"index": 1, "duration": 5.0}]}, _bgm())
        assert plan["blocks"][0]["mv_sync"] is True
        assert plan["blocks"][0]["t0"] == pytest.approx(43.0)

        bad_cases = [
            # 1) 写在铺底块
            "## 音乐段 B1\n音乐: `测试曲甲` 完整版 00:00\n状态: 背景铺底\nMV同步: 是\n",
            # 2) 写在音画同源块
            "## 音乐段 M1\n源片原声: `SP01` 00:00.00-00:10.00\n音画同源: 是\n过渡: 淡出\n画面: 同源\nMV同步: 是\n",
            # 3) 非法值或重复声明
            "## 音乐段 M1\n音乐: `测试曲甲` 完整版 00:00-00:10\n过渡: 淡出\n画面: SP01 0:00\nMV同步: 否\n",
            "## 音乐段 M1\n音乐: `测试曲甲` 完整版 00:00-00:10\n过渡: 淡出\n画面: SP01 0:00\nMV同步: 是\nMV同步: 是\n",
            # 4) 缺合规带时间码的画面行
            "## 音乐段 M1\n音乐: `测试曲甲` 完整版 00:00-00:10\n过渡: 淡出\nMV同步: 是\n",
            "## 音乐段 M1\n音乐: `测试曲甲` 完整版 00:00-00:10\n过渡: 淡出\n画面: SP01\nMV同步: 是\n",
        ]
        for body in bad_cases:
            sc = self._write(tmp_path, body)
            with pytest.raises(SystemExit, match="MV同步"):
                m.parse_script_music(sc)

    def test_解析铺底块(self, tmp_path: Path):
        script = self._write(tmp_path,
            "## 音乐段 B1 · 前奏铺底\n\n"
            "音乐: `测试曲甲` 完整版 00:00\n"
            "状态: 背景铺底\n")
        (blk,) = m.parse_script_music(script)
        assert blk.bgm_only and blk.title == "测试曲甲"
        assert blk.t0 == 0.0 and blk.t1 is None

    def test_铺底块禁止画面与源片原声(self, tmp_path: Path):
        script = self._write(tmp_path,
            "## 音乐段 B1\n\n音乐: `测试曲甲` 完整版 00:00\n"
            "状态: 背景铺底\n画面: 测试番 SP01 00:01\n")
        with pytest.raises(SystemExit, match="不许写"):
            m.parse_script_music(script)

    def test_铺底块缺时间行报错(self, tmp_path: Path):
        script = self._write(tmp_path,
            "## 音乐段 B1\n\n音乐: `测试曲甲` 完整版\n状态: 背景铺底\n")
        with pytest.raises(SystemExit, match="时间解析失败"):
            m.parse_script_music(script)

    def test_铺底块零时长占位且产BGM事件(self, tmp_path: Path):
        """铺底块不占成片时长、不进 blocks（无画面槽）、铺底事件覆盖到下一个音乐段；
        前序「降为 BGM」的覆盖在铺底块处收束（边界语义）。"""
        self._write(tmp_path,
            "## 音乐段 B1 · 片头铺底\n\n音乐: `测试曲甲` 完整版 00:00\n状态: 背景铺底\n\n"
            "## 段落 1\n\n配音：第一段。\n\n"
            "## 音乐段 B2 · 换曲铺底\n\n音乐: `测试曲乙` 完整版 00:30\n状态: 背景铺底\n\n"
            "## 段落 2\n\n配音：第二段。\n\n"
            "## 音乐段 M1 · 前景\n\n音乐: `测试曲甲` 完整版 01:00-01:15\n"
            "状态: 前景试听，旁白停止\n过渡: 结尾自然淡出\n")
        manifest = {"segments": [{"index": 1, "duration": 10.0},
                                 {"index": 2, "duration": 10.0}]}
        plan = m.build_timeline(tmp_path, manifest, _bgm())
        # 零时长：段 1 起点 0、段 2 起点 10、总长 10+15+10=35
        assert [s["start"] for s in plan["segments"]] == [0.0, 10.0]
        assert plan["total_duration"] == 35.0
        # blocks 只含前景 M1（铺底块无画面槽）
        assert [b["label"] for b in plan["blocks"]] == ["M1"]
        evs = {tr["name"]: tr["events"] for tr in plan["tracks"]}
        # B1：曲甲 00:00 起铺 10s（到 B2 边界）；B2：曲乙 00:30 起铺 10s（到 M1）
        assert evs["测试曲甲"] == [
            {"t0": 0.0, "t1": 10.0, "vol": "bgm", "at": 0.0, "underlay": True},
            {"t0": 60.0, "t1": 75.0, "vol": "foreground", "at": 20.0}]
        assert evs["测试曲乙"] == [{"t0": 30.0, "t1": 40.0, "vol": "bgm", "at": 10.0,
                                    "underlay": True}]

    def test_前序降为BGM在铺底块处收束(self, tmp_path: Path):
        self._write(tmp_path,
            "## 音乐段 M1 · 前景\n\n音乐: `测试曲甲` 完整版 00:00-00:10\n"
            "状态: 前景试听，旁白停止\n过渡: 降为 BGM\n\n"
            "## 段落 1\n\n配音：第一段。\n\n"
            "## 音乐段 B1 · 换曲\n\n音乐: `测试曲乙` 完整版 00:00\n状态: 背景铺底\n\n"
            "## 段落 2\n\n配音：第二段。\n")
        manifest = {"segments": [{"index": 1, "duration": 10.0},
                                 {"index": 2, "duration": 10.0}]}
        plan = m.build_timeline(tmp_path, manifest, _bgm())
        evs = {tr["name"]: tr["events"] for tr in plan["tracks"]}
        # M1 的 BGM 延续覆盖 段1（10s）到 B1 边界：曲甲 10.0→20.0
        assert evs["测试曲甲"][1] == {"t0": 10.0, "t1": 20.0, "vol": "bgm", "at": 10.0}
        assert evs["测试曲乙"] == [{"t0": 0.0, "t1": 10.0, "vol": "bgm", "at": 20.0,
                                    "underlay": True}]


class TestAvsyncLetsWayNotBoundary:
    """音画同源槽只让路，不是 BGM 的终点（2026-09-13 第二期实测缺口）。

    旧行为把槽当成「下一个音乐段」的边界：槽后所有段落永久失去床——第二期
    同源槽插进段落 37-38 后，段落 38-43 整整 94 秒无音乐（片头三处空窗刚
    修好，槽又开一个）。ADR-0013 只要求「槽内 BGM 完全静音」为源片原声让路，
    没说槽后不再出声。所以槽按**暂停**处理：槽内曲内位置冻结，槽后从槽前的
    位置接续（听众听到的是一首不被打断的歌）。
    """

    SLOT = ("## 音乐段 M5 · 现场海啸\n\n"
            "源片原声: `测试企划 SP04` 00:21.60-00:31.60\n"
            "状态: 前景试听，旁白停止\n音画同源: 是\n过渡: 淡出\n画面: 同源\n")

    def _write(self, tmp_path: Path, body: str) -> Path:
        script = tmp_path / "02-script.md"
        script.write_text(body, encoding="utf-8")
        return script

    @staticmethod
    def _manifest(*durs: float) -> dict:
        return {"segments": [{"index": i + 1, "duration": d}
                             for i, d in enumerate(durs)]}

    def test_降为BGM的床跨槽接回(self, tmp_path: Path):
        """M1 前景（降为 BGM）→ 段落1 → 同源槽 → 段落2 → 下一首：床必须
        覆盖段落 1 与段落 2（槽前一段、槽后一段），终点仍是下一个音乐段。"""
        self._write(tmp_path,
            "## 音乐段 M1 · 前景\n\n音乐: `测试曲甲` 完整版 00:00-00:10\n"
            "状态: 前景试听，旁白停止\n过渡: 降为 BGM\n\n"
            "## 段落 1\n\n配音：第一段。\n\n" + self.SLOT +
            "\n## 段落 2\n\n配音：第二段。\n\n"
            "## 音乐段 M2 · 下一首\n\n音乐: `测试曲乙` 完整版 00:00-00:10\n"
            "状态: 前景试听，旁白停止\n过渡: 结尾自然淡出\n")
        plan = m.build_timeline(tmp_path, self._manifest(10.0, 10.0), _bgm())
        # 时间轴：M1 0-10 / 段1 10-20 / 槽 20-30 / 段2 30-40 / M2 40-50
        assert [(s["index"], s["start"]) for s in plan["segments"]] == [(1, 10.0), (2, 30.0)]
        evs = {tr["name"]: tr["events"] for tr in plan["tracks"]}["测试曲甲"]
        assert evs == [
            {"t0": 0.0, "t1": 10.0, "vol": "foreground", "at": 0.0},
            {"t0": 10.0, "t1": 20.0, "vol": "bgm", "at": 10.0},   # 段落 1，止于槽口
            {"t0": 20.0, "t1": 30.0, "vol": "bgm", "at": 30.0},   # 段落 2，槽后续播
        ]

    def test_槽后床不越过下一个音乐段(self, tmp_path: Path):
        """接回的床仍以「下一个音乐段开始」为终点——不能因为跨槽就铺过头，
        否则下一首前景起来时两条床叠在一起。"""
        self._write(tmp_path,
            "## 音乐段 M1 · 前景\n\n音乐: `测试曲甲` 完整版 00:00-00:10\n"
            "状态：前景试听，旁白停止\n过渡: 降为 BGM\n\n"
            "## 段落 1\n\n配音：第一段。\n\n" + self.SLOT +
            "\n## 段落 2\n\n配音：第二段。\n\n"
            "## 音乐段 M2 · 下一首\n\n音乐: `测试曲乙` 完整版 00:00-00:10\n"
            "状态: 前景试听，旁白停止\n过渡: 结尾自然淡出\n")
        plan = m.build_timeline(tmp_path, self._manifest(10.0, 10.0), _bgm())
        evs = {tr["name"]: tr["events"] for tr in plan["tracks"]}["测试曲甲"]
        last = [e for e in evs if e["vol"] == "bgm"][-1]
        assert last["at"] + (last["t1"] - last["t0"]) == pytest.approx(40.0)

    def test_铺底块跨槽也接回(self, tmp_path: Path):
        """铺底块（underlay）同规矩：槽不是铺底边界。"""
        self._write(tmp_path,
            "## 音乐段 B1 · 铺底\n\n音乐: `测试曲甲` 完整版 00:00\n状态: 背景铺底\n\n"
            "## 段落 1\n\n配音：第一段。\n\n" + self.SLOT +
            "\n## 段落 2\n\n配音：第二段。\n\n"
            "## 音乐段 M2 · 前景\n\n音乐: `测试曲乙` 完整版 00:00-00:10\n"
            "状态: 前景试听，旁白停止\n过渡: 结尾自然淡出\n")
        plan = m.build_timeline(tmp_path, self._manifest(10.0, 10.0), _bgm())
        evs = {tr["name"]: tr["events"] for tr in plan["tracks"]}["测试曲甲"]
        assert evs == [
            {"t0": 0.0, "t1": 10.0, "vol": "bgm", "at": 0.0, "underlay": True},
            {"t0": 10.0, "t1": 20.0, "vol": "bgm", "at": 20.0, "underlay": True},
        ]

    def test_铺底块封顶在槽后按曲内上限截(self, tmp_path: Path):
        """`MM:SS-MM:SS` 封顶是**曲内**上限：槽内冻结因此不吃掉封顶额度，
        槽后按剩余额度截短（写死了 `t0 + 成片时长` 就会多播 10s）。"""
        self._write(tmp_path,
            "## 音乐段 B1 · 铺底\n\n音乐: `测试曲甲` 完整版 00:00-00:15\n"
            "状态: 背景铺底\n\n"
            "## 段落 1\n\n配音：第一段。\n\n" + self.SLOT +
            "\n## 段落 2\n\n配音：第二段。\n\n"
            "## 音乐段 M2 · 前景\n\n音乐: `测试曲乙` 完整版 00:00-00:10\n"
            "状态: 前景试听，旁白停止\n过渡: 结尾自然淡出\n")
        plan = m.build_timeline(tmp_path, self._manifest(10.0, 10.0), _bgm())
        evs = {tr["name"]: tr["events"] for tr in plan["tracks"]}["测试曲甲"]
        assert evs[0]["t1"] == pytest.approx(10.0)
        assert evs[1]["t0"] == pytest.approx(10.0)
        assert evs[1]["t1"] == pytest.approx(15.0), "封顶 15s，槽后只剩 5s"
        assert evs[1]["at"] == pytest.approx(20.0)

    def test_槽落在自然收尾区间内当场失败(self, tmp_path: Path):
        """收尾段是一整段连续音乐，中途切不出静音：槽落进去 = 现场原声被音乐床
        压着播（ADR-0013 禁止的两张皮），而且是静默发生。当期结构要改，当场报。"""
        self._write(tmp_path,
            "## 音乐段 M1 · 前景\n\n音乐: `测试曲甲` 完整版 00:00-00:10\n"
            "状态: 前景试听，旁白停止\n过渡: 结尾自然淡出\n\n"
            "## 段落 1\n\n配音：第一段。\n"
            "音乐: `测试曲甲` 继续播放至完整版结束\n\n" + self.SLOT +
            "\n## 段落 2\n\n配音：第二段。\n")
        with pytest.raises(SystemExit, match="自然收尾区间"):
            m.build_timeline(tmp_path, self._manifest(10.0, 10.0), _bgm())


# ---------------------------------------------------------------------------
# D89：BGM 出处——稿件有音乐段时 01 的 `BGM:` 列表不生效，此前静默、渲到最后一步才报
# ---------------------------------------------------------------------------

from pipeline.music import MusicBlock, bgm_source_issue  # noqa: E402

_AVSYNC = MusicBlock("M1", "更衣室试看", 883.0, 908.0, "fade", None, avsync="伪恋 S01E07")
_BED = MusicBlock("M0", "Heart Pattern", 0.0, None, "bgm", None, bgm_only=True)
_TOPIC = [("Heart Pattern -instrumental-", None, 0.0), ("STEP -Instrumental-", None, 9.0)]


class TestBgmSourceIssue:
    def test_普通期不管(self):
        assert bgm_source_issue([], _TOPIC) is None

    def test_只有试看段_01有列表_FAIL并给出照抄的铺底块(self):
        """《束胸力学》原样：一个更衣室试看段 + 01 两首 BGM → 全片无 BGM。
        变异：让「没有产 BGM 的块」也返回 None → 本条红。"""
        level, text = bgm_source_issue([_AVSYNC], _TOPIC)
        assert level == "FAIL"
        assert "音乐: `Heart Pattern -instrumental-` 完整版 00:00" in text
        assert "音乐: `STEP -Instrumental-` 完整版 00:09" in text          # +9秒 曲内偏移照搬
        assert text.count("状态: 背景铺底") == 2 and "`## 段落 1` 之前" in text

    def test_有铺底块_01还留着列表_WARN(self):
        level, text = bgm_source_issue([_BED, _AVSYNC], _TOPIC)
        assert level == "WARN" and "M0" in text

    def test_写法一致不出声(self):
        assert bgm_source_issue([_BED, _AVSYNC], None) is None
        assert bgm_source_issue([_AVSYNC], None) is None           # 有意不配 BGM 的试听期

    def test_同源块的降为BGM不算铺底(self):
        weird = MusicBlock("M1", "x", 0.0, 10.0, "bgm", None, avsync="伪恋 S01E07")
        assert bgm_source_issue([weird], _TOPIC)[0] == "FAIL"


def test_render入口就拦_不等到最后一步(tmp_path, monkeypatch):
    """变异：去掉 render.run 入口的 BGM 出处检查 → 走到 _ffprobe / 切片才炸，本条红。"""
    import json
    from pipeline import music, render
    ep = tmp_path
    (ep / "03-audio").mkdir()
    (ep / "03-audio" / "manifest.json").write_text(json.dumps({"segments": [{"index": 1, "duration": 4.0}]}), encoding="utf-8")
    (ep / "04-clips.approved.json").write_text(json.dumps({"segments": [
        {"index": 1, "status": "ok", "duration": 4.0, "clips": [{"season": 1, "episode": 1, "start": 0.0, "dur": 4.0}]}]}), encoding="utf-8")
    monkeypatch.setattr(render, "_maybe_music_plan", lambda e, m: {"segments": [], "total_duration": 4.0})
    monkeypatch.setattr(music, "parse_script_music", lambda p: [_AVSYNC])
    monkeypatch.setattr(render, "_bgm_list", lambda e: _TOPIC)
    monkeypatch.setattr(render, "_bgm_plan", lambda *a: pytest.fail("应在入口就拦下"))
    with pytest.raises(SystemExit, match="背景铺底"):
        render.run(ep, force=True)


class TestMusicGaps:
    """D133：成片时间轴上没有任何音乐的口播区间（2026-10-23 supercell 卷二：9 处空档共 954.3 s 无一关报）。"""

    def test_淡出之后到下一个音乐段之间是空档(self, episode):
        # SCRIPT：M2 淡出 → 段 2（48–58）无人铺底；M3 淡出 → 段 3（118–128）也没有，曲乙要到段 3 之后才自然收尾
        gaps = m.music_gaps(m.build_timeline(episode, MANIFEST, _bgm()))
        assert [(g["start"], g["end"], g["segments"]) for g in gaps] == [
            (pytest.approx(48.0), pytest.approx(58.0), [2]),
            (pytest.approx(118.0), pytest.approx(128.0), [3])]

    def test_降为BGM与铺底覆盖到下一个音乐段_无空档(self, tmp_path):
        (tmp_path / "02-script.md").write_text(
            "## 音乐段 B1\n\n音乐: `测试曲甲` 完整版 00:00\n状态: 背景铺底\n\n"
            "## 段落 1\n\n配音：一。\n\n"
            "## 音乐段 M1\n\n音乐: `测试曲乙` 完整版 00:00-00:10\n状态: 前景试听，旁白停止\n过渡: 降为 BGM\n\n"
            "## 段落 2\n\n配音：二。\n", encoding="utf-8")
        manifest = {"segments": [{"index": 1, "duration": 10.0}, {"index": 2, "duration": 10.0}]}
        assert m.music_gaps(m.build_timeline(tmp_path, manifest, _bgm())) == []

    def test_同源槽是原声_不算空档_片头片尾没铺也算(self):
        plan = {"total_duration": 50.0,
                "segments": [{"index": 1, "start": 0.0, "dur": 10.0}, {"index": 2, "start": 30.0, "dur": 20.0}],
                "blocks": [{"start": 10.0, "dur": 20.0, "avsync": "番 S01E01"}],
                "tracks": [{"events": [{"at": 30.0, "t0": 0.0, "t1": 15.0}]}]}
        gaps = m.music_gaps(plan)
        assert [(g["start"], g["end"], g["segments"]) for g in gaps] == [(0.0, 10.0, [1]), (45.0, 50.0, [2])]

    def test_重叠事件合并_不报假空档(self):
        plan = {"total_duration": 20.0, "segments": [{"index": 1, "start": 0.0, "dur": 20.0}], "blocks": [],
                "tracks": [{"events": [{"at": 0.0, "t0": 0.0, "t1": 12.0}]},
                           {"events": [{"at": 5.0, "t0": 0.0, "t1": 4.0}, {"at": 12.0, "t0": 0.0, "t1": 8.0}]}]}
        assert m.music_gaps(plan) == []

    def test_描述按段号区间(self):
        gaps = [{"dur": 42.0, "segments": [3, 4, 5]}, {"dur": 8.3, "segments": [12]}]
        assert m.describe_gaps(gaps) == "段3–5（42.0 s）；段12（8.3 s）"


def test_render入口拦无音乐空档(tmp_path, monkeypatch):
    """D133：render 入口按同一判据硬失败。变异：去掉入口检查 → 走到 _bgm_plan / 切片，本条红。"""
    import json
    from pipeline import render
    ep = tmp_path
    (ep / "03-audio").mkdir()
    (ep / "03-audio" / "manifest.json").write_text(json.dumps({"segments": [{"index": 1, "duration": 4.0}]}), encoding="utf-8")
    (ep / "04-clips.approved.json").write_text(json.dumps({"segments": [
        {"index": 1, "status": "ok", "duration": 4.0, "clips": [{"season": 1, "episode": 1, "start": 0.0, "dur": 4.0}]}]}), encoding="utf-8")
    plan = {"total_duration": 14.0, "segments": [{"index": 1, "start": 10.0, "dur": 4.0}], "blocks": [],
            "tracks": [{"events": [{"at": 0.0, "t0": 0.0, "t1": 10.0}]}]}
    monkeypatch.setattr(render, "_maybe_music_plan", lambda e, mf: plan)
    monkeypatch.setattr(m, "parse_script_music", lambda p: [])
    monkeypatch.setattr(render, "_bgm_list", lambda e: None)
    monkeypatch.setattr(render, "_bgm_plan", lambda *a: pytest.fail("应在入口就拦下"))
    with pytest.raises(SystemExit, match=r"1 处没有音乐的口播、共 4\.0 s：段1（4\.0 s）"):
        render.run(ep, force=True)


def test_空曲名不吞下一行_各种音乐段标题与自然收尾透传曲名(tmp_path: Path):
    """[M1] 空 `曲名:` 直接报错；`## 音乐段 Mx 副题` / `Mx· 副题` 标题解析与时间轴一致；自然收尾继承曲名覆写。"""
    bad_sc = tmp_path / "bad.md"
    bad_sc.write_text(
        "## 音乐段 M1 · 试听\n\n音乐: `测试曲甲` 完整版 00:00-00:10\n"
        "曲名:\n状态: 前景试听，旁白停止\n过渡: 淡出\n\n## 段落 1\n\n配音：甲。\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="曲名:.*不能为空"):
        m.parse_script_music(bad_sc)

    ok_sc = tmp_path / "02-script.md"
    ok_sc.write_text(
        "## 音乐段 M1 副歌试听\n\n音乐: `测试曲甲` 完整版 00:00-00:10\n"
        "状态: 前景试听，旁白停止\n过渡: 淡出\n曲名: 自定义甲名\n\n"
        "## 音乐段 M2· 尾曲\n\n音乐: `测试曲乙` 完整版 00:00-00:10\n"
        "状态: 前景试听，旁白停止\n过渡: 淡出\n曲名: 无\n\n"
        "## 段落 1\n\n配音：收尾。\n音乐: `测试曲甲` 继续播放至完整版结束\n\n"
        "## 段落 2\n\n配音：完。\n音乐: `测试曲乙` 继续播放至完整版结束\n",
        encoding="utf-8",
    )
    (tmp_path / "01-topic.md").write_text("# 选题\n番: 测试\n", encoding="utf-8")
    blocks = m.parse_script_music(ok_sc)
    assert [(b.label, b.heading_title, b.music_display) for b in blocks] == [
        ("M1", "副歌试听", "自定义甲名"),
        ("M2", "尾曲", "无"),
    ]
    manifest = {"segments": [{"index": 1, "duration": 5.0}, {"index": 2, "duration": 5.0}]}
    plan = m.build_timeline(tmp_path, manifest, _bgm(), script=ok_sc)
    evs_a = {tr["name"]: tr["events"] for tr in plan["tracks"]}["测试曲甲"]
    evs_b = {tr["name"]: tr["events"] for tr in plan["tracks"]}["测试曲乙"]
    assert evs_a[-1]["vol"] == "natural" and evs_a[-1]["music_display"] == "自定义甲名"
    assert evs_b[-1]["vol"] == "natural" and evs_b[-1]["music_display"] == "无"


class TestSoundbiteProtocol:
    """M2：独立 `## 原声段` 协议、与普通 BGM 解耦、以及与 `## 音乐段` 统一时间轴编排。"""

    def test_解析原声段默认与完整字段(self, tmp_path: Path):
        sc = tmp_path / "02-script.md"
        sc.write_text(
            "## 段落 1\n\n配音：第一段。\n\n"
            "## 原声段 C1 · 采访原声\n\n"
            "来源: `奥本海默 SP01` 01:12.50-01:28.00\n\n"
            "## 原声段 C2 · 压画面同期声\n\n"
            "来源: `奥本海默 S01E01` 120:05.00-120:15.00\n"
            "原声字幕: 关\n"
            "画面: 奥本海默 SP02 00:05.00\n"
            "淡入出: 0.12\n\n"
            "## 原声段 C3 · 显式开字幕SP\n\n"
            "来源: `奥本海默 SP03` 00:10.00-00:20.00\n"
            "原声字幕: 开\n",
            encoding="utf-8",
        )
        sbs = m.parse_script_soundbites(sc)
        assert [b.label for b in sbs] == ["C1", "C2", "C3"]
        assert sbs[0].source == "奥本海默 SP01"
        assert (sbs[0].t0, sbs[0].t1) == (72.5, 88.0)
        assert sbs[0].src_subs is True and sbs[0].src_subs_explicit is False
        assert sbs[0].visual is None and sbs[0].fade_s == pytest.approx(m.SOUNDBITE_FADE_S)
        assert sbs[1].source == "奥本海默 S01E01"
        assert (sbs[1].t0, sbs[1].t1) == (7205.0, 7215.0)
        assert sbs[1].src_subs is False and sbs[1].visual == "奥本海默 SP02 00:05.00"
        assert sbs[1].fade_s == pytest.approx(0.12)
        assert sbs[2].src_subs is True and sbs[2].src_subs_explicit is True
        # parse_script_music 不混入原声段
        assert m.parse_script_music(sc) == []
        assert m.has_timeline_blocks(sc) is True

    @pytest.mark.parametrize(
        "body,match",
        [
            ("## 原声段 C1\n\n原声字幕: 开\n", "缺 `来源:`"),
            ("## 原声段 C1\n\n来源: 奥本海默 SP01 00:10-00:20\n", "格式不对"),
            ("## 原声段 C1\n\n来源: `奥本海默 BADKEY` 00:10-00:20\n", "源片键格式不对"),
            ("## 原声段 C1\n\n来源: `奥本海默 SP01` 00:20-00:10\n", "区间为空"),
            ("## 原声段 C1\n\n来源: `奥本海默 SP01` 00:10-00:20\n原声字幕: 随便\n", "开 / 关"),
            ("## 原声段 C1\n\n来源: `奥本海默 SP01` 00:10-00:20\n淡入出: -0.1\n", "超出合法范围"),
            ("## 原声段 C1\n\n来源: `奥本海默 SP01` 00:10-00:12\n淡入出: 1.5\n", "超过片段时长"),
            ("## 原声段 C1\n\n来源: `奥本海默 SP01` 00:10-00:20\n画面: 无时间码\n", "画面:.*格式不对"),
        ],
    )
    def test_原声段语法错误当场拦截(self, tmp_path: Path, body: str, match: str):
        sc = tmp_path / "02-script.md"
        sc.write_text(body, encoding="utf-8")
        with pytest.raises(SystemExit, match=match):
            m.parse_script_soundbites(sc)

    def test_仅有原声段_不强绑音乐铺底_不触发D89和D133(self, tmp_path: Path):
        sc = tmp_path / "02-script.md"
        sc.write_text(
            "## 段落 1\n\n配音：第一段。\n\n"
            "## 原声段 C1\n\n来源: `奥本海默 SP01` 00:10.00-00:25.00\n\n"
            "## 段落 2\n\n配音：第二段。\n",
            encoding="utf-8",
        )
        manifest = {"segments": [{"index": 1, "duration": 10.0}, {"index": 2, "duration": 12.0}]}
        plan = m.build_timeline(tmp_path, manifest, {"tracks": {}})
        assert plan["has_music_blocks"] is False
        assert plan["tracks"] == []
        assert plan["total_duration"] == pytest.approx(37.0)
        assert [(s["index"], s["start"], s["dur"]) for s in plan["segments"]] == [
            (1, 0.0, 10.0),
            (2, 25.0, 12.0),
        ]
        (blk,) = plan["blocks"]
        assert blk["kind"] == "soundbite" and blk["label"] == "C1"
        assert blk["start"] == pytest.approx(10.0) and blk["dur"] == pytest.approx(15.0)
        assert blk["fade_s"] == pytest.approx(0.06)
        # D89：没有 `## 音乐段`，01-topic.md 的 BGM 列表继续有效，bgm_source_issue 返回 None
        assert bgm_source_issue(m.parse_script_music(sc), _TOPIC) is None

    def test_音乐段与原声段共存_铺底跨原声段让路接续且严密铺满全轴(self, tmp_path: Path):
        sc = tmp_path / "02-script.md"
        sc.write_text(
            "## 音乐段 B1 · 铺底\n\n音乐: `测试曲甲` 完整版 00:00\n状态: 背景铺底\n\n"
            "## 段落 1\n\n配音：第一段。\n\n"
            "## 原声段 C1 · 对白\n\n来源: `奥本海默 S01E01` 00:10.00-00:20.00\n\n"
            "## 段落 2\n\n配音：第二段。\n\n"
            "## 音乐段 M1 · 试听\n\n音乐: `测试曲乙` 完整版 00:00-00:15\n"
            "状态: 前景试听，旁白停止\n过渡: 淡出\n",
            encoding="utf-8",
        )
        manifest = {"segments": [{"index": 1, "duration": 8.0}, {"index": 2, "duration": 12.0}]}
        plan = m.build_timeline(tmp_path, manifest, _bgm())
        assert plan["has_music_blocks"] is True
        # 段1 [0,8) + C1 [8,18) + 段2 [18,30) + M1 [30,45) = 45s
        assert plan["total_duration"] == pytest.approx(45.0)
        assert [(s["index"], s["start"]) for s in plan["segments"]] == [(1, 0.0), (2, 18.0)]
        evs_a = {tr["name"]: tr["events"] for tr in plan["tracks"]}["测试曲甲"]
        # 曲甲在 C1 [8, 18) 槽位暂停静音让路，槽后从曲内 8.0s 续播 12s 到 M1 边界 30.0s
        assert evs_a == [
            {"t0": 0.0, "t1": 8.0, "vol": "bgm", "at": 0.0, "underlay": True},
            {"t0": 8.0, "t1": 20.0, "vol": "bgm", "at": 18.0, "underlay": True},
        ]
        # 原声段计入覆盖，全轴无音乐空档
        assert m.music_gaps(plan) == []

    def test_B3_铺底或降为BGM紧接原声段起点_BGM必须让路不叠播(self, tmp_path: Path):
        """B3 回归：film0 == s[0]（铺底/降为 BGM 紧接原声段）时 `_lets_way` 不得用严格 `<` 漏切。"""
        assert m._lets_way(0.0, 25.0, 0.0, [(0.0, 15.0)]) == [(15.0, 0.0, 10.0)]
        sc = tmp_path / "02-script.md"
        sc.write_text(
            "## 音乐段 B1 · 片头铺底\n\n音乐: `测试曲甲` 完整版 00:00\n状态: 背景铺底\n\n"
            "## 原声段 C1 · 冷开场采访\n\n来源: `奥本海默 SP01` 00:10.00-00:25.00\n\n"
            "## 段落 1\n\n配音：开场旁白。\n",
            encoding="utf-8",
        )
        manifest = {"segments": [{"index": 1, "duration": 10.0}]}
        plan = m.build_timeline(tmp_path, manifest, _bgm())
        evs_a = {tr["name"]: tr["events"] for tr in plan["tracks"]}["测试曲甲"]
        # C1 占 [0, 15)，曲甲必须从 15.0s 才开始铺段 1（10s），绝不在 [0, 15) 叠播
        assert evs_a == [{"t0": 0.0, "t1": 10.0, "vol": "bgm", "at": 15.0, "underlay": True}]

    def test_B5和m2_画外音画面别名与缺编号原声段拦截(self, tmp_path: Path):
        sc = tmp_path / "02-script.md"
        sc.write_text(
            "## 原声段 C1\n\n"
            "来源: `奥本海默 SP01` 00:10.00-00:20.00\n"
            "画外音画面: 奥本海默 SP02   00:05.00\n",
            encoding="utf-8",
        )
        (blk,) = m.parse_script_soundbites(sc)
        assert blk.visual == "奥本海默 SP02   00:05.00"

        # 重复写 画面: 与 画外音画面: 报 FAIL
        sc.write_text(
            "## 原声段 C1\n\n来源: `奥本海默 SP01` 00:10-00:20\n"
            "画面: 奥本海默 SP02 00:05\n画外音画面: 奥本海默 SP03 00:05\n",
            encoding="utf-8",
        )
        with pytest.raises(SystemExit, match="重复声明"):
            m.parse_script_soundbites(sc)

        # m2：已有合法 C1 时若另有一处缺编号 `## 原声段 · 采访`，必须显式报错不静默丢弃
        sc.write_text(
            "## 原声段 C1\n\n来源: `奥本海默 SP01` 00:10-00:20\n\n"
            "## 原声段 · 缺编号\n\n来源: `奥本海默 SP02` 00:10-00:20\n",
            encoding="utf-8",
        )
        with pytest.raises(SystemExit, match="缺少编号"):
            m.parse_script_soundbites(sc)




