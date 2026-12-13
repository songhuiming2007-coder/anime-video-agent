"""镜头切分：切点 → 镜头表，以及时间点落在哪个镜头。

这个模块的风险在**过切与漏切的不对称**上，而这个不对称不是审美问题，是判据问题：

- 过切（一个镜头切成两个）：两个镜头内容几乎相同，各自都会被正确打标，
  对「这个镜头里有没有 X」这个布尔判断毫无影响。
- 漏切（两场戏并成一个镜头）：角色集合变成两场戏的并集，
  **「检测到 X」不再意味着「X 在这段时间里出现」**——整条角色过滤链的地基就是这句话。

所以 `cut` 里的合并逻辑要小心：它是唯一一处会**故意制造漏切**的代码。

期望值全部先在实现上跑过再写进断言（CLAUDE.md「写测试的两条纪律」）。
"""

import json
import sys

import pytest

from pipeline import shots


class TestCut:
    def test_没有切点就是一整个镜头(self):
        out = shots.cut([], 10.0, 100.0, 0.5)
        assert out == [{"i": 0, "start": 0.0, "end": 100.0, "rep": 50.0}]

    def test_切点把片长分成首尾相接的区间(self):
        out = shots.cut([(30.0, 20.0), (60.0, 20.0)], 10.0, 90.0, 0.5)
        assert [(s["start"], s["end"]) for s in out] == [(0.0, 30.0), (30.0, 60.0), (60.0, 90.0)]
        # 首尾相接：没有缝隙也没有重叠，否则 `at()` 会查不到或查到两个
        assert all(a["end"] == b["start"] for a, b in zip(out, out[1:]))

    def test_低于阈值的切点不算数(self):
        out = shots.cut([(30.0, 8.0), (60.0, 20.0)], 10.0, 90.0, 0.5)
        assert [(s["start"], s["end"]) for s in out] == [(0.0, 60.0), (60.0, 90.0)]

    def test_代表帧取中点(self):
        out = shots.cut([(40.0, 20.0)], 10.0, 100.0, 0.5)
        assert [s["rep"] for s in out] == [20.0, 70.0]

    def test_编号连续且从零开始(self):
        out = shots.cut([(10.0, 20.0), (20.0, 20.0), (30.0, 20.0)], 10.0, 40.0, 0.1)
        assert [s["i"] for s in out] == [0, 1, 2, 3]

    def test_过短的镜头并进前一个(self):
        # 20.0–20.3 只有 0.3 秒，短于 0.5，并进 0–20 那个
        out = shots.cut([(20.0, 20.0), (20.3, 20.0)], 10.0, 60.0, 0.5)
        assert [(s["start"], s["end"]) for s in out] == [(0.0, 20.3), (20.3, 60.0)]

    def test_首个镜头过短时并进后一个(self):
        # 0–0.2 前面没有镜头可并，只能并进后面那个
        out = shots.cut([(0.2, 20.0), (30.0, 20.0)], 10.0, 60.0, 0.5)
        assert [(s["start"], s["end"]) for s in out] == [(0.0, 30.0), (30.0, 60.0)]

    def test_连续多个过短镜头一起并掉(self):
        cuts = [(10.0, 20.0), (10.2, 20.0), (10.4, 20.0), (10.6, 20.0)]
        out = shots.cut(cuts, 10.0, 40.0, 0.5)
        assert [(s["start"], s["end"]) for s in out] == [(0.0, 10.6), (10.6, 40.0)]

    def test_越界切点被忽略(self):
        # 负数与超过片长的切点不该造出倒序或零长区间
        out = shots.cut([(-5.0, 20.0), (200.0, 20.0), (50.0, 20.0)], 10.0, 100.0, 0.5)
        assert [(s["start"], s["end"]) for s in out] == [(0.0, 50.0), (50.0, 100.0)]

    def test_切点乱序也要排好(self):
        out = shots.cut([(60.0, 20.0), (30.0, 20.0)], 10.0, 90.0, 0.5)
        assert [s["start"] for s in out] == [0.0, 30.0, 60.0]


class TestAt:
    @pytest.fixture
    def sh(self):
        return shots.cut([(30.0, 20.0), (60.0, 20.0)], 10.0, 90.0, 0.5)

    def test_落在区间内(self, sh):
        assert shots.at(sh, 45.0)["i"] == 1

    def test_左闭右开(self, sh):
        # 边界必须只属于一个镜头，否则同一时刻会被算成两个镜头都在场。
        # 每个边界都要查：**只查第一个边界时，把 `t >= end` 写成 `t > end` 照样绿**
        # （二分正好在那一步转向），而它在别的边界上是错的。
        assert shots.at(sh, 30.0)["i"] == 1
        assert shots.at(sh, 29.999)["i"] == 0
        assert shots.at(sh, 60.0)["i"] == 2
        assert shots.at(sh, 59.999)["i"] == 1

    def test_零点属于第一个(self, sh):
        assert shots.at(sh, 0.0)["i"] == 0

    def test_越界返回_None(self, sh):
        assert shots.at(sh, -1.0) is None
        assert shots.at(sh, 90.0) is None      # 片长本身是开区间端点

    def test_边界吸附_eps(self, sh):
        # eps 容忍 MM:SS.xx 舍入微小偏早误差，吸附到目标镜头
        assert shots.at(sh, 29.999, eps=0.0)["i"] == 0
        assert shots.at(sh, 29.999, eps=0.01)["i"] == 1
        assert shots.at(sh, 29.95, eps=0.01)["i"] == 0
        assert shots.at(sh, 29.95, eps=0.06)["i"] == 1
        # 远小于切点时不吸附
        assert shots.at(sh, 25.0, eps=0.05)["i"] == 0
        # 负时刻与超尾
        assert shots.at(sh, -0.01, eps=0.05) is None
        assert shots.at(sh, 90.01, eps=0.05) is None


class TestBetween:
    @pytest.fixture
    def sh(self):
        return shots.cut([(30.0, 20.0), (60.0, 20.0)], 10.0, 90.0, 0.5)

    def test_跨镜头的区间返回全部相交镜头(self, sh):
        # 一句台词横跨两三个镜头是常态，所以是列表不是单个
        assert [s["i"] for s in shots.between(sh, 25.0, 65.0)] == [0, 1, 2]

    def test_完全落在一个镜头内(self, sh):
        assert [s["i"] for s in shots.between(sh, 35.0, 40.0)] == [1]

    def test_端点相接不算相交(self, sh):
        # [30, 30) 空区间；[0,30) 只碰第一个
        assert [s["i"] for s in shots.between(sh, 0.0, 30.0)] == [0]

    def test_区间在片外返回空(self, sh):
        assert shots.between(sh, 200.0, 300.0) == []


class TestScdet:
    def test_解析日志行(self):
        s = "[scdet @ 0x1] lavfi.scd.score: 23.670, lavfi.scd.time: 5.889\n"
        assert shots.SCD.findall(s) == [("23.670", "5.889")]

    def test_进度行挤在同一行也要解析出来(self):
        # 实测 ffmpeg 会把进度写在同一行：按行切会漏掉挤在一起的那些
        s = ("frame=  346 fps=0.0 q=-0.0 size=N/A time=00:00:14.43 "
             "[scdet @ 0x1] lavfi.scd.score: 26.582, lavfi.scd.time: 17.15")
        assert shots.SCD.findall(s) == [("26.582", "17.15")]

    def test_一段输出里的多条(self):
        s = ("[scdet @ 0x1] lavfi.scd.score: 1.5, lavfi.scd.time: 1.0\n"
             "[scdet @ 0x1] lavfi.scd.score: 2.5, lavfi.scd.time: 2.0\n")
        assert len(shots.SCD.findall(s)) == 2


class TestPct:
    def test_空列表返回零(self):
        assert shots._pct([], 0.5) == 0.0

    def test_中位数(self):
        assert shots._pct([1.0, 2.0, 3.0, 4.0, 5.0], 0.5) == 3.0

    def test_不越界(self):
        assert shots._pct([1.0, 2.0], 1.0) == 2.0


class TestCalibrateCli:
    """calibrate 的 --sheet 与 --long 不互斥（2026-09-05 审计 P0 修复）。

    变异检验：任一分支改回 `return 0`，第一个用例立刻红。
    """

    def _fake(self, monkeypatch):
        calls = []
        monkeypatch.setattr(shots, "cut_sheet",
                            lambda v, t: calls.append(("sheet", t)) or "cuts.jpg")
        monkeypatch.setattr(shots, "long_sheet",
                            lambda v, t: calls.append(("long", t)) or "long.jpg")
        monkeypatch.setattr(shots.paths, "require_data", lambda: None)
        return calls

    def test_sheet与long同传两张表都出(self, monkeypatch):
        calls = self._fake(monkeypatch)
        monkeypatch.setattr(
            sys, "argv", ["shots", "calibrate", "v.mkv", "--sheet", "10", "--long", "8"])
        assert shots.main() == 0
        assert calls == [("sheet", 10.0), ("long", 8.0)]

    def test_只传sheet不碰long(self, monkeypatch):
        calls = self._fake(monkeypatch)
        monkeypatch.setattr(sys, "argv", ["shots", "calibrate", "v.mkv", "--sheet", "10"])
        assert shots.main() == 0
        assert calls == [("sheet", 10.0)]


class TestThreshold:
    """threshold 按番分键（2026-09-05 审计 P1-1：全局单一标量换番即崩）。"""

    @pytest.fixture
    def conf(self, tmp_path, monkeypatch):
        monkeypatch.setattr(shots.paths, "CONFIG", tmp_path)
        monkeypatch.setattr(shots.paths, "_CONF", None)
        (tmp_path / "project.json").write_text(json.dumps(
            {"visual": {"scene_threshold": {"春物": 10.0, "天气之子": 8.0}}}),
            encoding="utf-8")
        return tmp_path

    def test_按番取值互不干扰(self, conf):
        # 新番标定改自己的键，旧番镜头表照常 load——这是整个修复的存在理由
        assert shots.threshold("春物") == 10.0
        assert shots.threshold("天气之子") == 8.0

    def test_这部番没标定就当场失败(self, conf):
        with pytest.raises(SystemExit):
            shots.threshold("没标定的番")

    def test_旧的单标量配置拒绝沿用(self, conf):
        # 静默把单标量当全局值用 = 回到「抄默认值」，必须显式报错逼人迁移
        (conf / "project.json").write_text(
            json.dumps({"visual": {"scene_threshold": 10.0}}), encoding="utf-8")
        shots.paths._CONF = None
        with pytest.raises(SystemExit):
            shots.threshold("春物")


class TestThresholdPerKey:
    """扁平集键覆盖（2026-09-07，EGOIST 企划池）：`"<番>/<集键>"` 优先，回退 `"<番>"`。
    SP 池里 MV/Live/微动共用番名键，load() 对账不能因换键把已建表判死。"""

    @pytest.fixture
    def conf(self, tmp_path, monkeypatch):
        monkeypatch.setattr(shots.paths, "CONFIG", tmp_path)
        monkeypatch.setattr(shots.paths, "_CONF", None)
        (tmp_path / "project.json").write_text(json.dumps(
            {"visual": {"scene_threshold": {"EGOIST": 10.0, "EGOIST/SP04": 25.0,
                                            "春物": 10.0}}}),
            encoding="utf-8")
        return tmp_path

    def test_集键覆盖命中(self, conf):
        assert shots.threshold("EGOIST", "SP04") == 25.0

    def test_无覆盖回退番键(self, conf):
        assert shots.threshold("EGOIST", "SP01") == 10.0
        assert shots.threshold("EGOIST") == 10.0

    def test_番键缺失照常失败(self, conf):
        with pytest.raises(SystemExit):
            shots.threshold("甲铁城", "SP01")

    def test_老番标量配置零漂移(self, conf):
        assert shots.threshold("春物") == 10.0
        assert shots.threshold("春物", "S01E01") == 10.0   # 传了集键也回退到番键

    def test_load对账按覆盖值(self, conf, tmp_path):
        # SP04 表内记 25.0：按覆盖值放行；番键换成别的数也不许判死这张表
        d = {"meta": {"scene_threshold": 25.0, "min_shot": shots.min_shot()},
             "shots": []}
        (tmp_path / "EGOIST_SP04.json").write_text(json.dumps(d), encoding="utf-8")
        assert shots.load("EGOIST", "SP04", out_dir=tmp_path)["meta"]["scene_threshold"] == 25.0

    def test_load对账按覆盖值拦截(self, conf, tmp_path):
        # 表内值与覆盖值不一致照旧判死——覆盖只改变「拿什么对」，不放松「对不对」
        d = {"meta": {"scene_threshold": 10.0, "min_shot": shots.min_shot()},
             "shots": []}
        (tmp_path / "EGOIST_SP04.json").write_text(json.dumps(d), encoding="utf-8")
        with pytest.raises(SystemExit):
            shots.load("EGOIST", "SP04", out_dir=tmp_path)


class TestGallery:
    """镜头画廊（2026-09-07，ADR-0012）：零依赖单文件 HTML，看图选锚点。"""

    @pytest.fixture
    def lib(self, tmp_path, monkeypatch):
        monkeypatch.setattr(shots.paths, "CONFIG", tmp_path / "cfg")
        monkeypatch.setattr(shots.paths, "_CONF", None)
        (tmp_path / "cfg").mkdir()
        (tmp_path / "cfg" / "project.json").write_text(json.dumps(
            {"visual": {"scene_threshold": {"EGOIST": 10.0, "EGOIST/SP05": 8.0}}}),
            encoding="utf-8")
        shots_dir, frames_dir = tmp_path / "shots", tmp_path / "shots" / "frames"
        table = {"meta": {"scene_threshold": 8.0, "min_shot": shots.min_shot(),
                          "source": "/x/SP05.mp4"},
                 "shots": [{"i": 0, "start": 0.0, "end": 1.4, "rep": 0.7},
                           {"i": 1, "start": 1.4, "end": 63.44, "rep": 30.0}]}
        shots_dir.mkdir()
        (shots_dir / "EGOIST_SP05.json").write_text(json.dumps(table), encoding="utf-8")
        return shots_dir, frames_dir

    def test_时间格式化(self):
        assert shots._fmt_t(0.7) == "00:00.70"
        assert shots._fmt_t(1062.04) == "17:42.04"
        assert shots._fmt_t(6510.0) == "108:30.00"   # 三位分钟（剧场版/长 Live）

    def test_生成画廊(self, lib):
        shots_dir, frames_dir = lib
        fr = frames_dir / "EGOIST_SP05"
        fr.mkdir(parents=True)
        (fr / "00001.jpg").write_bytes(b"x")
        (fr / "00002.jpg").write_bytes(b"x")
        dest = shots.gallery("EGOIST", "SP05", out_dir=shots_dir, dest_dir=frames_dir)
        html = dest.read_text(encoding="utf-8")
        assert dest.name == "EGOIST_SP05_gallery.html"
        assert 'src="frames/EGOIST_SP05/00002.jpg"' in html       # 相对路径，非 base64
        assert "锚点: EGOIST SP05 00:01.40" in html                # 复制文本取 start 小数秒
        assert "00:00.00 – 00:01.40（1.4s）" in html
        assert html.count('class="card"') == 2
        assert "execCommand" in html                               # file:// 兜底在

    def test_帧缺失报错不产出裂图(self, lib):
        shots_dir, frames_dir = lib
        with pytest.raises(SystemExit):
            shots.gallery("EGOIST", "SP05", out_dir=shots_dir, dest_dir=frames_dir)
        fr = frames_dir / "EGOIST_SP05"
        fr.mkdir(parents=True)
        (fr / "00001.jpg").write_bytes(b"x")                     # 只抽了一张，对不上
        with pytest.raises(SystemExit):
            shots.gallery("EGOIST", "SP05", out_dir=shots_dir, dest_dir=frames_dir)

    def test_对账用集键覆盖值(self, lib):
        # SP05 表内记 8.0（覆盖值）——画廊经 load() 对账，覆盖机制必须兜住
        fr = lib[1] / "EGOIST_SP05"
        fr.mkdir(parents=True)
        for n in (1, 2):
            (fr / f"{n:05d}.jpg").write_bytes(b"x")
        assert shots.gallery("EGOIST", "SP05", out_dir=lib[0], dest_dir=lib[1]).exists()

    def test_按钮onclick属性转义还原(self, lib):
        from html.parser import HTMLParser

        class _BtnParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.onclicks: list[str | None] = []

            def handle_starttag(self, tag, attrs):
                if tag == "button":
                    self.onclicks.append(dict(attrs).get("onclick"))

        shots_dir, frames_dir = lib
        fr = frames_dir / "EGOIST_SP05"
        fr.mkdir(parents=True)
        (fr / "00001.jpg").write_bytes(b"x")
        (fr / "00002.jpg").write_bytes(b"x")
        dest = shots.gallery("EGOIST", "SP05", out_dir=shots_dir, dest_dir=frames_dir)
        p = _BtnParser()
        p.feed(dest.read_text(encoding="utf-8"))
        assert p.onclicks == [
            'cp(this, "锚点: EGOIST SP05 00:00.00")',
            'cp(this, "锚点: EGOIST SP05 00:01.40")',
        ]

        # 含 <、&、' 与现成实体串 &amp; 的番名夹具：HTML 属性转义后由 html.parser 还原应与原文严格一致。
        # 「&amp;」是关键：只转义双引号的写法会让它被浏览器解码成「&」，还原结果与原文不等（S23 补强）
        anime_sp = "A<B&amp;C'D"
        table = json.loads((shots_dir / "EGOIST_SP05.json").read_text(encoding="utf-8"))
        (shots_dir / f"{anime_sp}_01.json").write_text(json.dumps(table), encoding="utf-8")
        fr_sp = frames_dir / f"{anime_sp}_01"
        fr_sp.mkdir(parents=True)
        (fr_sp / "00001.jpg").write_bytes(b"x")
        (fr_sp / "00002.jpg").write_bytes(b"x")
        dest_sp = shots.gallery(anime_sp, "01", out_dir=shots_dir, dest_dir=frames_dir, check=False)
        raw_sp = dest_sp.read_text(encoding="utf-8")
        assert "&lt;" in raw_sp and "&amp;" in raw_sp and "&#x27;" in raw_sp and "&quot;" in raw_sp
        p_sp = _BtnParser()
        p_sp.feed(raw_sp)
        assert p_sp.onclicks == [
            "cp(this, \"锚点: A<B&amp;C'D 01 00:00.00\")",
            "cp(this, \"锚点: A<B&amp;C'D 01 00:01.40\")",
        ]
        assert json.loads(p_sp.onclicks[0].removeprefix("cp(this, ").removesuffix(")")) == "锚点: A<B&amp;C'D 01 00:00.00"


class TestRebuildAlsoCut:
    """手动补刀（ADR-0012）：scdet 对黑底缓出失明，人眼看准的切点注入为强制边界。"""

    @pytest.fixture
    def lib(self, tmp_path, monkeypatch):
        monkeypatch.setattr(shots.paths, "CONFIG", tmp_path / "cfg")
        monkeypatch.setattr(shots.paths, "_CONF", None)
        (tmp_path / "cfg").mkdir()
        (tmp_path / "cfg" / "project.json").write_text(json.dumps(
            {"visual": {"scene_threshold": {"EGOIST": 10.0}}}), encoding="utf-8")
        shots_dir = tmp_path / "shots"
        shots_dir.mkdir()
        # 600s 片子：只有两个够分的自动切点，消散区（500s 附近）对检测失明
        table = {"meta": {"scene_threshold": 10.0, "min_shot": shots.min_shot(),
                          "duration": 600.0, "source": "/x/v.mp4"},
                 "cuts": [[100.0, 12.0], [300.0, 15.0]],
                 "shots": []}
        (shots_dir / "EGOIST_SP05.json").write_text(json.dumps(table), encoding="utf-8")
        return shots_dir

    def _bounds(self, lib):
        d = json.loads((lib / "EGOIST_SP05.json").read_text(encoding="utf-8"))
        return d, [(s["start"], s["end"]) for s in d["shots"]]

    def test_注入强制切点(self, lib):
        shots.rebuild("EGOIST", "SP05", out_dir=lib, also_cut=[500.0, 520.5])
        d, bounds = self._bounds(lib)
        assert (500.0, 520.5) in bounds
        assert d["meta"]["manual_cuts"] == [500.0, 520.5]     # 留痕可审计

    def test_重放与幂等(self, lib):
        shots.rebuild("EGOIST", "SP05", out_dir=lib, also_cut=[500.0])
        shots.rebuild("EGOIST", "SP05", out_dir=lib)          # 不带参数重建
        d, bounds = self._bounds(lib)
        assert any(a == 500.0 for a, _ in bounds)             # 手动切点仍在
        assert d["meta"]["manual_cuts"] == [500.0]

    def test_越界时刻当场报(self, lib):
        with pytest.raises(SystemExit):
            shots.rebuild("EGOIST", "SP05", out_dir=lib, also_cut=[700.0])

    def test_时刻解析(self):
        assert shots._mmss("12:55,13:10.5") == [775.0, 790.5]
        for bad in ("abc", "12", "12:", "12:abc", "12:-5", "12:55,"):
            with pytest.raises(SystemExit):
                shots._mmss(bad)


class TestCaptionFrames:
    """caption 专用帧：长镜头多帧，且**帧不许与镜头错位**（ADR-0015）。

    多帧本身不危险，危险的是「哪张图是哪个镜头」——错位之后每条描述都通顺、
    检索也照常返回，只是写的不是那个镜头。所以计划是纯函数、文件名自带镜头号，
    两边从同一处取。
    """

    def test_短镜头单帧取中点(self):
        assert shots.caption_points(10.0, 16.0) == [13.0]

    def test_中帧与既有代表帧是同一个时刻(self):
        # 同一个表达式算的，不是「相近的另一个时刻」：长镜头的中帧就该是那张
        # 已经被抽出来、被 gallery 用过、被人看过的代表帧
        rep = shots.cut([(20.0, 99.0)], 10.0, 30.0, 0.5)[0]["rep"]
        assert shots.caption_points(0.0, 20.0)[1] == rep

    def test_长镜头三位点在四分之一处(self):
        assert shots.caption_points(100.0, 120.0) == [105.0, 110.0, 115.0]

    def test_阈值边界上恰好八秒仍是单帧(self):
        # 判据是「> 8s」：8.0s 本身不补帧。这条边界值写错了不会报错，
        # 只会让一批镜头白白多花两倍机器钱
        assert len(shots.caption_points(0.0, 8.0)) == 1
        assert len(shots.caption_points(0.0, 8.001)) == 3

    def test_计划按镜头与位点升序且自带镜头号(self):
        rows = [{"i": 0, "start": 0.0, "end": 3.0},
                {"i": 1, "start": 3.0, "end": 23.0}]
        assert shots.caption_plan(rows) == [(0, 0, 1.5),
                                            (1, 0, 8.0), (1, 1, 13.0), (1, 2, 18.0)]

    def test_文件名自带镜头号与位点(self):
        p = shots.caption_frame_path("罪恶王冠", "S01E01", 11, 2)
        assert p.name == "00012_2.jpg"                       # 编号从 1 开始，与 frames 同源
        assert p.parent.name == "罪恶王冠_S01E01_cap"

    def test_与既有代表帧目录分开(self):
        # 混进 frames/ 会把两条不变量撞坏：frames()/gallery() 要求「张数 == 镜头数」，
        # 而 caption 这条路长镜头是三张
        assert (shots.caption_frame_dir("罪恶王冠", "S01E01")
                != shots.frame_path("罪恶王冠", "S01E01", 0).parent)


class TestSourcePathPortability:
    """D24③：meta.source 存相对 data 根；读取侧三形态解析 + 绝对路径失效按 data 根重定位。"""

    def test_store_绝对路径在data根内存相对(self, tmp_path, monkeypatch):
        monkeypatch.setattr(shots.paths, "DATA", tmp_path / "data")
        src = tmp_path / "data" / "library" / "raw" / "番" / "ep01.mkv"
        src.parent.mkdir(parents=True)
        src.touch()
        assert shots._store_source(str(src)) == "library/raw/番/ep01.mkv"

    def test_store_仓库根相对形态改存data根相对(self, tmp_path, monkeypatch):
        monkeypatch.setattr(shots.paths, "DATA", tmp_path / "data")
        assert shots._store_source("data/library/raw/番/ep01.mkv") == "library/raw/番/ep01.mkv"
        assert shots._store_source("library/raw/番/ep01.mkv") == "library/raw/番/ep01.mkv"

    def test_resolve_data根相对与仓库根相对(self, tmp_path, monkeypatch):
        monkeypatch.setattr(shots.paths, "DATA", tmp_path / "data")
        monkeypatch.setattr(shots.paths, "ROOT", tmp_path)
        f = tmp_path / "data" / "library" / "raw" / "番" / "ep01.mkv"
        f.parent.mkdir(parents=True)
        f.touch()
        assert shots._resolve_source("library/raw/番/ep01.mkv") == f
        assert shots._resolve_source("data/library/raw/番/ep01.mkv") == f

    def test_resolve_绝对路径失效按data根重定位(self, tmp_path, monkeypatch):
        """夏隧形态：旧仓库绝对路径已失效，按 library/ 尾部拼当前 data 根能找回。"""
        monkeypatch.setattr(shots.paths, "DATA", tmp_path / "data")
        f = tmp_path / "data" / "library" / "raw" / "夏隧" / "ep01.mkv"
        f.parent.mkdir(parents=True)
        f.touch()
        stale = "/Users/someone/old-repo/data/library/raw/夏隧/ep01.mkv"
        assert shots._resolve_source(stale) == f

    def test_resolve_找不到就给可操作报错(self, tmp_path, monkeypatch):
        monkeypatch.setattr(shots.paths, "DATA", tmp_path / "data")
        monkeypatch.setattr(shots.paths, "ROOT", tmp_path)
        with pytest.raises(SystemExit, match="sources.json"):
            shots._resolve_source("library/raw/番/不存在.mkv")

    def test_meta_写入侧走store(self, tmp_path, monkeypatch):
        monkeypatch.setattr(shots.paths, "DATA", tmp_path / "data")
        monkeypatch.setattr(shots, "threshold", lambda *a, **k: 10.0)
        monkeypatch.setattr(shots, "min_shot", lambda: 0.5)
        src_file = tmp_path / "data" / "library" / "raw" / "番" / "ep01.mkv"
        src_file.parent.mkdir(parents=True)
        src_file.touch()
        m = shots.meta("番", 1, 1, {"path": str(src_file), "duration": 100.0, "fps": 23.976})
        assert m["source"] == "library/raw/番/ep01.mkv"

    def _table_with_source(self, tmp_path, monkeypatch, source: str):
        """造一张镜头表（meta.source 为给定落盘形态）+ 真实存在的片源，_extract 换成记录器。"""
        monkeypatch.setattr(shots.paths, "DATA", tmp_path / "data")
        monkeypatch.setattr(shots.paths, "ROOT", tmp_path)
        f = tmp_path / "data" / "library" / "raw" / "番" / "ep01.mkv"
        f.parent.mkdir(parents=True)
        f.touch()
        out_dir = tmp_path / "shots"
        out_dir.mkdir()
        table = {"meta": {"scene_threshold": 10.0, "min_shot": 0.5, "fps": "25/1",
                          "duration": 10.0, "source": source},
                 "shots": [{"i": 0, "start": 0.0, "end": 1.0, "rep": 0.5}]}
        (out_dir / "番_S01E01.json").write_text(json.dumps(table), encoding="utf-8")
        monkeypatch.setattr(shots, "threshold", lambda *a, **k: 10.0)
        monkeypatch.setattr(shots, "min_shot", lambda: 0.5)
        self._f = f
        return out_dir

    class _Stop(Exception):
        pass

    def test_frames_与_caption_frames_读取侧走resolve(self, tmp_path, monkeypatch):
        """D24③ 评审补：写入侧存相对 data 根后，两个抽帧入口若仍直接 Path(meta.source)，
        相对路径按 cwd 解析必然找不到片源——只测 _resolve_source 本身守不到这两处接线。"""
        seen: list = []

        def fake_extract(src, *a, **k):
            seen.append(src)
            raise self._Stop

        out_dir = self._table_with_source(tmp_path, monkeypatch, "library/raw/番/ep01.mkv")
        monkeypatch.setattr(shots, "_extract", fake_extract)
        with pytest.raises(self._Stop):
            shots.frames("番", "S01E01", out_dir, dest_dir=tmp_path / "frames")
        with pytest.raises(self._Stop):
            shots.caption_frames("番", "S01E01", out_dir, dest_dir=tmp_path / "frames")
        assert seen == [self._f, self._f]


class TestScanDuration:
    """shots.scan(video, duration=...) 真实产物护栏：`-t` 必须位于 `-i` 之前而不撕裂 `-i <video>`。"""

    def test_scan带duration仅扫描前N秒且不报错(self, tmp_path):
        import shutil
        import subprocess as sp

        if not shutil.which("ffmpeg"):
            pytest.skip("需要 ffmpeg")
        vid = tmp_path / "cuts.mp4"
        # 6s 视频：1.5s 与 4.5s 各有一处硬切
        sp.run([
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=red:s=64x64:r=24:d=1.5",
            "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=24:d=3.0",
            "-f", "lavfi", "-i", "color=c=green:s=64x64:r=24:d=1.5",
            "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
            "-map", "[v]", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", str(vid),
        ], check=True, capture_output=True)

        full_cuts = shots.scan(vid)
        assert any(abs(t - 1.5) < 0.1 for t, _ in full_cuts)
        assert any(abs(t - 4.5) < 0.1 for t, _ in full_cuts)

        partial_cuts = shots.scan(vid, duration=3.0)
        assert any(abs(t - 1.5) < 0.1 for t, _ in partial_cuts)
        assert all(t <= 3.05 for t, _ in partial_cuts)


class TestShotsCliHelp:
    """argparse help 字符串中的 `%` 须转义为 `%%`，否则 `--help` 直接抛 ValueError/TypeError。"""

    def test_help_and_all_subcommands_render_without_error(self, monkeypatch, capsys):
        import sys

        from pipeline import ingest

        for argv in (
            ["shots", "--help"],
            ["shots", "calibrate", "--help"],
            ["shots", "build", "--help"],
            ["shots", "rebuild", "--help"],
            ["shots", "frames", "--help"],
            ["shots", "caption-frames", "--help"],
            ["shots", "gallery", "--help"],
        ):
            monkeypatch.setattr(sys, "argv", argv)
            with pytest.raises(SystemExit) as exc:
                shots.main()
            assert exc.value.code == 0, argv
        out = capsys.readouterr().out
        assert "25/50/75%" in out
        assert "SP%02d" in out

        # P1-2 同源缺陷：pipeline.ingest sources --help 的 SP%%02d
        monkeypatch.setattr(sys, "argv", ["ingest", "sources", "--help"])
        with pytest.raises(SystemExit) as exc_ing:
            ingest.main()
        assert exc_ing.value.code == 0
        assert "SP%02d" in capsys.readouterr().out


class TestVfrGuard:
    """M1：shots 检测 VFR 可变帧率片源显式报错并给转 CFR 指引，禁止静默按帧号错位抽帧。"""

    def test_CFR放行_场率2x隔行豁免_VFR显式报错含合理CFR目标帧率(self, tmp_path):
        assert shots.is_vfr_rates("24000/1001", "24000/1001") is False
        assert shots.is_vfr_rates("24000/1001", "23990/1000") is False  # <1% 舍入噪声
        # Major 4：1080i 场率 60000/1001 vs 帧率 30000/1001 不误判 VFR
        assert shots.is_vfr_rates("60000/1001", "30000/1001", field_order="tt") is False
        assert shots.is_vfr_rates("60000/1001", "30000/1001", field_order="progressive") is True
        assert shots.is_vfr_rates("30/1", "27400/1001") is True

        shots.check_cfr(tmp_path / "ok.mkv", "24000/1001", "24000/1001")
        with pytest.raises(SystemExit) as exc:
            shots.check_cfr(tmp_path / "phone.mp4", "1000/1", "29850/1000")
        msg = str(exc.value)
        assert "VFR" in msg and "-fps_mode cfr" in msg
        # Major 4 回归：r_frame_rate=1000/1 时间基绝不能拼出 -r 1000/1，应吸附至 30000/1001
        assert "-r 1000/1" not in msg and "-r 30000/1001" in msg

    def test_meta如实写入is_vfr_且build_frames_caption_frames均走真实probe_vfr拦截(self, tmp_path, monkeypatch):
        from pipeline import ingest, paths as _paths

        vid = tmp_path / "vfr.mp4"
        vid.write_bytes(b"stub")
        monkeypatch.setattr(_paths, "_CONF", {"visual": {"scene_threshold": {"电影": 10.0}}})

        # Blocker 6 回归：shots.meta() 必须落盘 is_vfr
        m_vfr = shots.meta("电影", 1, 1, {"path": str(vid), "duration": 100.0, "fps": "30/1", "is_vfr": True})
        assert m_vfr["is_vfr"] is True
        m_cfr = shots.meta("电影", 1, 1, {"path": str(vid), "duration": 100.0, "fps": "24000/1001"})
        assert m_cfr["is_vfr"] is False

        # 老 sources.json 缺 is_vfr 字段时，shots.build() 在 scan() 之前先走 _probe_vfr 拦截
        monkeypatch.setattr(ingest, "load_sources", lambda a: {"S01E01": {"path": str(vid), "duration": 100.0, "fps": "30/1"}})
        monkeypatch.setattr(shots, "_probe_vfr", lambda p: ("1000/1", "29850/1000", "progressive"))
        monkeypatch.setattr(shots, "scan", lambda *a, **k: pytest.fail("VFR 应在 scan() 解码前拦截"))
        with pytest.raises(SystemExit, match="VFR"):
            shots.build(vid, "电影", 1, 1, out_dir=tmp_path / "shots")

        # 镜头表无 is_vfr（老产物）时，frames() 与 caption_frames() 均经 _probe_vfr 拦截
        shots_dir = tmp_path / "shots"
        shots_dir.mkdir(exist_ok=True)
        (shots_dir / "电影_S01E01.json").write_text(json.dumps({
            "meta": {
                "kind": "shots", "anime": "电影", "season": 1, "episode": 1,
                "scene_threshold": 10.0, "min_shot": 0.5,
                "duration": 100.0, "fps": "30/1", "source": str(vid),
            },
            "cuts": [],
            "shots": [{"i": 0, "start": 0.0, "end": 100.0, "rep": 50.0}],
        }), encoding="utf-8")
        monkeypatch.setattr(shots, "_extract", lambda *a, **k: pytest.fail("VFR 应在抽帧前拦截"))
        with pytest.raises(SystemExit, match="VFR"):
            shots.frames("电影", "S01E01", out_dir=shots_dir, dest_dir=tmp_path / "fr", check_config=False)
        with pytest.raises(SystemExit, match="VFR"):
            shots.caption_frames("电影", "S01E01", out_dir=shots_dir, dest_dir=tmp_path / "fr", check_config=False)


class TestExtractHelpers:
    """抽帧表达式树与 ffmpeg 命令纯函数测试（不 mock ffmpeg）。"""

    @staticmethod
    def _eval_select(expr: str, n: int) -> bool:
        """最小递归求值器，验证 _select_expr 语义与目标帧号集合完全一致。"""
        expr = expr.strip()
        if expr.startswith("if(lte(n,"):
            # if(lte(n,<mid>),<left>,<right>)
            rest = expr[len("if(lte(n,"): -1]
            mid_str, tail = rest.split("),", 1)
            depth, split_at = 0, -1
            for idx, ch in enumerate(tail):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                elif ch == "," and depth == 0:
                    split_at = idx
                    break
            assert split_at != -1, f"无法拆分 if 分支：{expr}"
            left, right = tail[:split_at], tail[split_at + 1:]
            return TestExtractHelpers._eval_select(left if n <= int(mid_str) else right, n)
        return any(int(part[5:-1]) == n for part in expr.split("+"))

    def test_select_expr_小集与空集(self):
        with pytest.raises(ValueError):
            shots._select_expr([])
        assert shots._select_expr([42]) == "eq(n,42)"
        assert shots._select_expr([30, 10, 30, 20]) == "eq(n,10)+eq(n,20)+eq(n,30)"

    def test_select_expr_大集平衡树精确命中且无误命中(self):
        targets = [i * 7 + 3 for i in range(120)]
        expr = shots._select_expr(targets)
        assert expr.startswith("if(lte(n,")
        # 120 个目标按叶子上限 4 切分，最大嵌套深度 <= 6（远小于线性 120）
        depth = max_d = 0
        for ch in expr:
            if ch == "(":
                depth += 1
                max_d = max(max_d, depth)
            elif ch == ")":
                depth -= 1
        assert max_d <= 8
        target_set = set(targets)
        for n in range(0, 900):
            assert self._eval_select(expr, n) == (n in target_set)

    def test_extract_cmd_硬解与软解参数完整(self, tmp_path):
        vid = tmp_path / "movie.mkv"
        flt = tmp_path / "select.flt"
        out = tmp_path / "out"
        hw = shots._extract_cmd(vid, flt, out, "tmp-%05d.jpg", hwaccel="videotoolbox", threads=2)
        assert "-hwaccel" in hw and hw[hw.index("-hwaccel") + 1] == "videotoolbox"
        assert hw[hw.index("-threads") + 1] == "2"
        assert "-/filter:v" in hw and hw[hw.index("-/filter:v") + 1] == str(flt)
        assert "-vf" not in hw
        # -hwaccel 与 -threads 必须位于 -i 之前（输入选项）
        assert hw.index("-hwaccel") < hw.index("-i")
        assert hw.index("-threads") < hw.index("-i")

        sw = shots._extract_cmd(vid, flt, out, "%05d.jpg", hwaccel=None, threads=4)
        assert "-hwaccel" not in sw
        assert sw[sw.index("-threads") + 1] == "4"
        assert sw.index("-threads") < sw.index("-i")

        legacy = shots._extract_cmd(
            vid, flt, out, "%05d.jpg", hwaccel=None, threads=4, filter_flag="-filter_script:v"
        )
        assert "-filter_script:v" in legacy and legacy[legacy.index("-filter_script:v") + 1] == str(flt)

    def test_extract_cmd_默认委托ffmpeg_env且命令与探针同源(self, tmp_path, monkeypatch):
        """P0-4 / P2 回归：filter_flag=None 必须真实调用 ffmpeg_env.filter_script_flag，且与 cmd[0] 同源。"""
        vid = tmp_path / "movie.mkv"
        flt = tmp_path / "select.flt"
        out = tmp_path / "out"
        seen_exe: list[str | None] = []

        monkeypatch.setattr(shots.ffmpeg_env, "ffmpeg_cmd_name", lambda **_kw: "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg")

        def _fake_flag(exe=None):
            seen_exe.append(exe)
            return "-filter_script:v"

        monkeypatch.setattr(shots.ffmpeg_env, "filter_script_flag", _fake_flag)
        cmd = shots._extract_cmd(vid, flt, out, "%05d.jpg", hwaccel=None, threads=4)
        assert cmd[0] == "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"
        assert seen_exe == ["/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"]
        assert "-filter_script:v" in cmd and "-/filter:v" not in cmd

    def test_caption_frames_抽帧前清理中断残留tmp(self, tmp_path, monkeypatch):
        shots_dir = tmp_path / "shots"
        shots_dir.mkdir()
        vid = tmp_path / "movie.mkv"
        vid.write_bytes(b"stub")
        (shots_dir / "番_S01E01.json").write_text(json.dumps({
            "meta": {
                "kind": "shots", "anime": "番", "season": 1, "episode": 1,
                "scene_threshold": 5.0, "min_shot": 0.5,
                "duration": 10.0, "fps": "24/1", "source": str(vid), "is_vfr": False,
            },
            "cuts": [],
            "shots": [{"i": 0, "start": 0.0, "end": 5.0, "rep": 2.5}],
        }), encoding="utf-8")
        cap_dir = tmp_path / "frames" / "番_S01E01_cap"
        cap_dir.mkdir(parents=True)
        stale = cap_dir / "tmp-99999.jpg"
        stale.write_bytes(b"stale")

        def fake_extract(_src, nos, out_dir, pattern, width=896):
            assert not stale.exists(), "残留 tmp-*.jpg 未在抽帧前清理"
            for idx in range(1, len(nos) + 1):
                (out_dir / (pattern % idx)).write_bytes(b"ok")

        monkeypatch.setattr(shots, "_extract", fake_extract)
        shots.caption_frames("番", "S01E01", out_dir=shots_dir, dest_dir=tmp_path / "frames", check_config=False)
        assert (cap_dir / "00001_0.jpg").exists()
        assert not stale.exists()


class TestTransNetV2AndDetectorReconciliation:
    """M3：TransNetV2 候选切点过滤、滑窗计划、超集 rebuild 与 load/rebuild detector 一致性对账。"""

    def test_shot_detector默认scdet且支持按池配置并拒非法值(self, tmp_path, monkeypatch):
        monkeypatch.setattr(shots.paths, "CONFIG", tmp_path)
        monkeypatch.setattr(shots.paths, "_CONF", None)
        (tmp_path / "project.json").write_text(json.dumps({
            "visual": {
                "shot_detector": {"奥本海默": "transnetv2", "非法池": "pyscenedetect"}
            }
        }), encoding="utf-8")
        assert shots.shot_detector("春物") == "scdet"
        assert shots.shot_detector("奥本海默") == "transnetv2"
        with pytest.raises(SystemExit, match="不认识"):
            shots.shot_detector("非法池")

    def test_transnetv2峰值提取保留叠化单峰双峰与超集性质(self):
        # 24fps：硬切（帧 23，prob=0.92）+ 叠化（帧 70–74 峰在帧 72，prob=0.65）+ 低谷双峰（帧 120=0.45 / 122=0.80）
        probs = [0.01] * 160
        probs[23] = 0.92
        probs[70], probs[71], probs[72], probs[73], probs[74] = 0.18, 0.42, 0.65, 0.35, 0.14
        probs[120], probs[121], probs[122] = 0.45, 0.15, 0.80
        probs[159] = 0.99  # 末帧不构成新镜头起点，应忽略

        cuts = shots.transnetv2_probs_to_cuts(probs, fps=24.0, scan_threshold=0.1)
        assert cuts == [
            (1.0, 0.92),
            (round(73 / 24.0, 4), 0.65),
            (round(121 / 24.0, 4), 0.45),
            (round(123 / 24.0, 4), 0.8),
        ]
        # 超集不变式：在同一份 cuts 上按不同阈值 cut，高阈值严格是低阈值的子集
        sh_low = shots.cut(cuts, 0.4, duration=160 / 24.0, floor=0.5)
        sh_high = shots.cut(cuts, 0.7, duration=160 / 24.0, floor=0.5)
        assert len(sh_low) > len(sh_high) >= 2
        assert {s["start"] for s in sh_high} <= {s["start"] for s in sh_low}

    def test_transnetv2平顶平台与滑窗计划覆盖全部帧(self):
        probs = [0.0, 0.2, 0.75, 0.75, 0.2, 0.0]
        cuts = shots.transnetv2_probs_to_cuts(probs, fps=10.0)
        assert cuts == [(0.3, 0.75)]  # 平台 [2, 3] 中点 peak=2 → (2+1)/10 = 0.3s

        assert shots.transnetv2_windows(0) == []
        for n_frames in (1, 25, 50, 100, 123):
            wins = shots.transnetv2_windows(n_frames)
            covered: list[int] = []
            for idxs, cs, ce in wins:
                assert len(idxs) == shots.TRANSNET_WINDOW
                assert min(idxs) >= 0 and max(idxs) <= n_frames - 1
                covered.extend(range(cs, ce))
            assert covered == list(range(n_frames))

    def test_meta写入transnetv2且load与rebuild硬校验detector一致性(self, tmp_path, monkeypatch):
        monkeypatch.setattr(shots.paths, "CONFIG", tmp_path / "cfg")
        monkeypatch.setattr(shots.paths, "DATA", tmp_path / "data")
        monkeypatch.setattr(shots.paths, "_CONF", None)
        (tmp_path / "cfg").mkdir()
        vid = tmp_path / "data" / "library" / "raw" / "电影" / "film.mkv"
        vid.parent.mkdir(parents=True)
        vid.touch()
        (tmp_path / "cfg" / "project.json").write_text(json.dumps({
            "visual": {
                "shot_detector": {"电影": "transnetv2"},
                "scene_threshold": {"电影": 0.5},
            }
        }), encoding="utf-8")

        m = shots.meta("电影", 1, 1, {"path": str(vid), "duration": 120.0, "fps": "24000/1001"})
        assert m["detector"] == "transnetv2"
        assert m["scan_threshold"] == shots.TRANSNET_SCAN_THRESHOLD

        # 误填 scdet 量纲阈值（10.0）给 transnetv2 → 当场硬失败
        (tmp_path / "cfg" / "project.json").write_text(json.dumps({
            "visual": {"shot_detector": {"电影": "transnetv2"}, "scene_threshold": {"电影": 10.0}}
        }), encoding="utf-8")
        shots.paths._CONF = None
        with pytest.raises(SystemExit, match="概率值"):
            shots.meta("电影", 1, 1, {"path": str(vid), "duration": 120.0, "fps": "24000/1001"})

        # 落盘一份 transnetv2 镜头表并验证同后端 rebuild 可免解码调阈值
        (tmp_path / "cfg" / "project.json").write_text(json.dumps({
            "visual": {"shot_detector": {"电影": "transnetv2"}, "scene_threshold": {"电影": 0.5}}
        }), encoding="utf-8")
        shots.paths._CONF = None
        shots_dir = tmp_path / "shots"
        shots_dir.mkdir()
        table = {
            "meta": m,
            "cuts": [[20.0, 0.35], [50.0, 0.85], [90.0, 0.60]],
            "shots": shots.cut([(20.0, 0.35), (50.0, 0.85), (90.0, 0.60)], 0.5, 120.0, 0.5),
        }
        (shots_dir / "电影_S01E01.json").write_text(json.dumps(table), encoding="utf-8")
        assert len(shots.load("电影", "S01E01", out_dir=shots_dir)["shots"]) == 3

        # 调低 transnetv2 阈值到 0.3 → 免解码 rebuild 生效，切出 4 个镜头
        (tmp_path / "cfg" / "project.json").write_text(json.dumps({
            "visual": {"shot_detector": {"电影": "transnetv2"}, "scene_threshold": {"电影": 0.3}}
        }), encoding="utf-8")
        shots.paths._CONF = None
        res = shots.rebuild("电影", "S01E01", out_dir=shots_dir)
        assert res["shots"] == 4

        # 把配置切回 scdet → load() 和 rebuild() 必须同时硬拒（切镜后端不一致）
        (tmp_path / "cfg" / "project.json").write_text(json.dumps({
            "visual": {"shot_detector": {"电影": "scdet"}, "scene_threshold": {"电影": 10.0}}
        }), encoding="utf-8")
        shots.paths._CONF = None
        with pytest.raises(SystemExit, match="切镜后端"):
            shots.load("电影", "S01E01", out_dir=shots_dir)
        with pytest.raises(SystemExit, match="切镜后端"):
            shots.rebuild("电影", "S01E01", out_dir=shots_dir)

    def test_transnetv2_ONNX契约_输出形状_值域与隔行帧率守卫(self):
        from pathlib import Path
        import numpy as np

        # 1. 标准输出 [1, 100, 1] 与兼容格式正常提取，长度严格 100
        good = np.linspace(0.0, 0.99, shots.TRANSNET_WINDOW, dtype=np.float32).reshape(1, 100, 1)
        probs = shots._extract_transnetv2_single_probs([good])
        assert len(probs) == shots.TRANSNET_WINDOW and probs[-1] == pytest.approx(0.99, abs=1e-5)
        assert len(shots._extract_transnetv2_single_probs([good[0]])) == shots.TRANSNET_WINDOW
        assert len(shots._extract_transnetv2_single_probs([good.reshape(1, 100)])) == shots.TRANSNET_WINDOW

        # 2. 错误形状 [1, 1, 100] / [1, 50, 1] 必须硬拒，绝不静默折叠为 len=1
        with pytest.raises(SystemExit, match="不符合契约"):
            shots._extract_transnetv2_single_probs([np.full((1, 1, 100), 0.8, dtype=np.float32)])
        with pytest.raises(SystemExit, match="不符合契约"):
            shots._extract_transnetv2_single_probs([np.full((1, 50, 1), 0.2, dtype=np.float32)])

        # 3. 未经 sigmoid 的 logits 或 NaN 必须硬拒，不做逐窗启发式转换
        with pytest.raises(SystemExit, match="概率区间"):
            shots._extract_transnetv2_single_probs([np.full((1, 100, 1), -3.5, dtype=np.float32)])
        with pytest.raises(SystemExit, match="概率区间"):
            shots._extract_transnetv2_single_probs([np.full((1, 100, 1), 2.5, dtype=np.float32)])
        bad_nan = np.zeros((1, 100, 1), dtype=np.float32)
        bad_nan[0, 10, 0] = np.nan
        with pytest.raises(SystemExit, match="NaN"):
            shots._extract_transnetv2_single_probs([bad_nan])

        # 4. 输入张量整理：保留 [0, 255] 值域（不提前 /255）并支持 5D 轴重排，未知形状硬拒
        raw = np.full((100, 27, 48, 3), 200, dtype=np.uint8)
        x_std = shots._prepare_transnetv2_input(raw, [1, 100, 27, 48, 3], "tensor(float)")
        assert x_std.shape == (1, 100, 27, 48, 3) and x_std.dtype == np.float32 and float(x_std.max()) == 200.0
        x_bcthw = shots._prepare_transnetv2_input(raw, [1, 3, 100, 27, 48], "tensor(float)")
        assert x_bcthw.shape == (1, 3, 100, 27, 48)
        x_btchw = shots._prepare_transnetv2_input(raw, [1, 100, 3, 27, 48], "tensor(uint8)")
        assert x_btchw.shape == (1, 100, 3, 27, 48) and x_btchw.dtype == np.uint8
        with pytest.raises(SystemExit, match="输入形状"):
            shots._prepare_transnetv2_input(raw, [1, 100, 99, 99, 3], "tensor(float)")

        # 5. 1080i 隔行片源使用帧率 avg_frame_rate（30000/1001）而非场率 r_frame_rate（60000/1001），
        # 且 ffmpeg 管道必须显式带 -fps_mode passthrough（防止 rawvideo 默认 CFR 复制帧致时间码翻倍 2×）
        assert shots.effective_scan_fps("60000/1001", "30000/1001", field_order="tt") == pytest.approx(30000 / 1001)
        assert shots.effective_scan_fps("24000/1001", "24000/1001", field_order="progressive") == pytest.approx(24000 / 1001)
        cmd = shots._transnetv2_ffmpeg_cmd(Path("/tmp/interlaced.mkv"), duration=12.0)
        assert "-fps_mode" in cmd and cmd[cmd.index("-fps_mode") + 1] == "passthrough"
        assert cmd.index("-t") < cmd.index("-i")

    def test_build与rebuild_also_cut走transnetv2并拦截低于扫描下限阈值(self, tmp_path, monkeypatch):
        from pipeline import ingest

        monkeypatch.setattr(shots.paths, "CONFIG", tmp_path / "cfg")
        monkeypatch.setattr(shots.paths, "DATA", tmp_path / "data")
        monkeypatch.setattr(shots.paths, "_CONF", None)
        (tmp_path / "cfg").mkdir()
        vid = tmp_path / "data" / "library" / "raw" / "电影" / "film.mkv"
        vid.parent.mkdir(parents=True)
        vid.touch()

        # 阈值 0.05 < TRANSNET_SCAN_THRESHOLD(0.1) → meta 拒绝
        (tmp_path / "cfg" / "project.json").write_text(json.dumps({
            "visual": {"shot_detector": {"电影": "transnetv2"}, "scene_threshold": {"电影": 0.05}}
        }), encoding="utf-8")
        with pytest.raises(SystemExit, match="扫描下限"):
            shots.meta("电影", 1, 1, {"path": str(vid), "duration": 120.0, "fps": "24000/1001"})

        # 切回 scdet 但遗留 0.5 概率阈值（< SCAN_THRESHOLD=3.0）→ meta 与 rebuild 对称硬拒
        (tmp_path / "cfg" / "project.json").write_text(json.dumps({
            "visual": {"shot_detector": {"电影": "scdet"}, "scene_threshold": {"电影": 0.5}}
        }), encoding="utf-8")
        shots.paths._CONF = None
        with pytest.raises(SystemExit, match="扫描下限"):
            shots.meta("电影", 1, 1, {"path": str(vid), "duration": 120.0, "fps": "24000/1001"})
        sc_dir = tmp_path / "scdet_shots"
        sc_dir.mkdir()
        (sc_dir / "电影_S01E01.json").write_text(json.dumps({
            "meta": {"detector": "ffmpeg-scdet", "scene_threshold": 8.0, "min_shot": 0.5, "duration": 120.0},
            "cuts": [[10.0, 3.2], [50.0, 12.0]], "shots": [],
        }), encoding="utf-8")
        with pytest.raises(SystemExit, match="扫描下限"):
            shots.rebuild("电影", "S01E01", out_dir=sc_dir)

        # build() 经 scan(video, detector="transnetv2") 落盘，随后 rebuild(also_cut=...) 注入手动补刀并留痕
        (tmp_path / "cfg" / "project.json").write_text(json.dumps({
            "visual": {"shot_detector": {"电影": "transnetv2"}, "scene_threshold": {"电影": 0.5}}
        }), encoding="utf-8")
        shots.paths._CONF = None
        seen_det: list[str] = []

        def fake_scan(video, duration=None, *, detector="scdet"):
            seen_det.append(detector)
            return [(30.0, 0.85), (70.0, 0.35)]

        monkeypatch.setattr(shots, "scan", fake_scan)
        monkeypatch.setattr(ingest, "load_sources", lambda a: {
            "S01E01": {"path": str(vid), "duration": 120.0, "fps": "24000/1001", "is_vfr": False}
        })
        shots_dir = tmp_path / "shots"
        res = shots.build(vid, "电影", 1, 1, out_dir=shots_dir)
        assert seen_det == ["transnetv2"]
        assert res["shots"] == 2
        doc = shots.load("电影", "S01E01", out_dir=shots_dir)
        assert doc["meta"]["detector"] == "transnetv2"

        # rebuild --also-cut 注入 90s 手动切点并在后续降阈值时自动重放
        res2 = shots.rebuild("电影", "S01E01", out_dir=shots_dir, also_cut=[90.0])
        assert res2["shots"] == 3
        doc2 = shots.load("电影", "S01E01", out_dir=shots_dir)
        assert doc2["meta"]["manual_cuts"] == [90.0]

        (tmp_path / "cfg" / "project.json").write_text(json.dumps({
            "visual": {"shot_detector": {"电影": "transnetv2"}, "scene_threshold": {"电影": 0.3}}
        }), encoding="utf-8")
        shots.paths._CONF = None
        res3 = shots.rebuild("电影", "S01E01", out_dir=shots_dir)
        assert res3["shots"] == 4  # 30s + 70s + manual 90s → 4 镜


class TestAdaptiveCaptionSampling:
    """M3：>20s 超长实拍镜头自适应等距采样（每 10s 采 1 帧，上限 8 帧）与 v1 回退。"""

    def test_20秒边界仍是三帧_超过20秒切入自适应等距采样(self):
        assert len(shots.caption_points(0.0, 20.0)) == 3
        assert len(shots.caption_points(0.0, 20.001)) == 4
        assert shots.caption_points(0.0, 40.0) == [8.0, 16.0, 24.0, 32.0]
        # 50s → 5 帧，奇数帧的中帧严格等于 rep=(start+end)/2
        pts50 = shots.caption_points(10.0, 60.0)
        assert len(pts50) == 5
        assert pts50[2] == 35.0
        # 严格等距（千分之一秒舍入误差内）且全落在开区间 (start, end) 内
        gaps = [round(b - a, 3) for a, b in zip(pts50, pts50[1:])]
        assert max(gaps) - min(gaps) <= 0.002
        assert pts50[0] > 10.0 and pts50[-1] < 60.0

    def test_超长镜头严格封顶8帧(self):
        assert len(shots.caption_points(0.0, 60.0)) == 6
        assert len(shots.caption_points(0.0, 70.0)) == 7
        assert len(shots.caption_points(0.0, 80.0)) == 8
        assert len(shots.caption_points(0.0, 120.0)) == 8
        assert len(shots.caption_points(0.0, 600.0)) == 8

    def test_v1兼容关闭自适应时保持三帧(self):
        assert shots.caption_points(0.0, 120.0, adaptive=False) == [30.0, 60.0, 90.0]


class TestBatchScanConcurrencyAndThrottling:
    """Perf v2 P6：shots 批量按集限流并发、scdet -threads 2、transnetv2 自动收窄为 1 与原子写无残留。"""

    def test_scdet命令纯函数_单集无threads_并发带threads2且位于i之前(self, tmp_path):
        vid = tmp_path / "ep01.mkv"
        single = shots._scdet_ffmpeg_cmd(vid)
        assert "-threads" not in single
        assert single[single.index("-i") + 1] == str(vid)

        batch = shots._scdet_ffmpeg_cmd(vid, threads=shots.SHOTS_SCAN_THREADS)
        assert "-threads" in batch
        assert batch[batch.index("-threads") + 1] == "2"
        assert batch.index("-threads") < batch.index("-i")

        both = shots._scdet_ffmpeg_cmd(vid, duration=30.0, threads=2)
        assert both.index("-threads") < both.index("-i")
        assert both.index("-t") < both.index("-i")

        with pytest.raises(ValueError):
            shots._scdet_ffmpeg_cmd(vid, threads=0)
        with pytest.raises(ValueError):
            shots._scdet_ffmpeg_cmd(vid, threads=True)

    def test_resolve_batch_workers与resolve_scan_threads纯函数(self):
        assert shots.SHOTS_SCAN_WORKERS == 3
        assert shots.SHOTS_SCAN_THREADS == 2
        assert shots.resolve_batch_workers(3, ["scdet", "scdet"]) == 3
        assert shots.resolve_batch_workers(3, ["transnetv2", "transnetv2"]) == 1
        assert shots.resolve_batch_workers(3, ["scdet", "transnetv2"]) == 1
        assert shots.resolve_batch_workers(1, ["scdet"]) == 1
        with pytest.raises(SystemExit, match="workers"):
            shots.resolve_batch_workers(0, ["scdet"])
        with pytest.raises(SystemExit, match="workers"):
            shots.resolve_batch_workers(True, ["scdet"])

        assert shots.resolve_scan_threads(3, 4) == 2
        assert shots.resolve_scan_threads(1, 4) is None
        assert shots.resolve_scan_threads(3, 1) is None

    def _setup_batch_pool(self, tmp_path, monkeypatch, *, detector: str, thr: float, count: int = 4):
        from pipeline import ingest

        monkeypatch.setattr(shots.paths, "CONFIG", tmp_path / "cfg")
        monkeypatch.setattr(shots.paths, "DATA", tmp_path / "data")
        monkeypatch.setattr(shots.paths, "_CONF", None)
        (tmp_path / "cfg").mkdir()
        (tmp_path / "cfg" / "project.json").write_text(json.dumps({
            "visual": {
                "shot_detector": {"测试番": detector},
                "scene_threshold": {"测试番": thr},
            }
        }), encoding="utf-8")

        sources = {}
        raw_dir = tmp_path / "data" / "library" / "raw" / "测试番"
        raw_dir.mkdir(parents=True)
        for ep in range(1, count + 1):
            v = raw_dir / f"ep{ep:02d}.mkv"
            v.write_bytes(b"mkv")
            sources[f"S01E{ep:02d}"] = {
                "path": str(v), "duration": 100.0, "fps": "24000/1001", "is_vfr": False,
            }
        monkeypatch.setattr(ingest, "load_sources", lambda a: sources)
        return sources

    def test_build_batch并发scdet透传threads2_单集失败不中断且原子写无残留(self, tmp_path, monkeypatch):
        import threading
        import time

        self._setup_batch_pool(tmp_path, monkeypatch, detector="scdet", thr=10.0, count=5)
        out_dir = tmp_path / "shots"
        out_dir.mkdir()
        # 预置 E01 已有镜头表 → SKIP
        (out_dir / "测试番_S01E01.json").write_text(json.dumps({"meta": {}, "cuts": [], "shots": []}), encoding="utf-8")

        lock = threading.Lock()
        seen_threads: list[int | None] = []
        active = 0
        max_active = 0

        def fake_scan(video, duration=None, *, detector="scdet", threads=None):
            nonlocal active, max_active
            with lock:
                seen_threads.append(threads)
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.03)
                if "ep03" in video.name:
                    raise SystemExit("FAIL ep03 解码损坏")
                return [(25.0, 20.0), (60.0, 18.0)]
            finally:
                with lock:
                    active -= 1

        monkeypatch.setattr(shots, "scan", fake_scan)
        rows, bad = shots.build_batch("测试番", out_dir=out_dir, workers=3)
        assert bad == 1
        assert [(r["key"], r["status"]) for r in rows] == [
            ("S01E01", "SKIP"),
            ("S01E02", "OK"),
            ("S01E03", "FAIL"),
            ("S01E04", "OK"),
            ("S01E05", "OK"),
        ]
        # 并发批量扫描时每路 scdet 显式收到 threads=2，且确实并发运行
        assert seen_threads == [2, 2, 2, 2]
        assert max_active >= 2
        # 产物 JSON 合法且无临时文件残留
        for k in ("S01E02", "S01E04", "S01E05"):
            doc = json.loads((out_dir / f"测试番_{k}.json").read_text(encoding="utf-8"))
            assert len(doc["shots"]) == 3
        assert not (out_dir / "测试番_S01E03.json").exists()
        assert list(out_dir.glob("*.tmp")) == [] and list(out_dir.glob(".*.tmp")) == []

        # workers=1 显式退回串行时不传 threads（保持单集默认行为）
        seen_threads.clear()
        rows_serial, bad_serial = shots.build_batch(
            "测试番", keys=["S01E02", "S01E04"], out_dir=out_dir, workers=1, force=True
        )
        assert bad_serial == 0 and len(rows_serial) == 2
        assert seen_threads == [None, None]

    def test_build_batch_transnetv2自动收窄并发度至1且不静默降级(self, tmp_path, monkeypatch):
        import threading
        import time

        self._setup_batch_pool(tmp_path, monkeypatch, detector="transnetv2", thr=0.5, count=4)
        out_dir = tmp_path / "shots"
        lock = threading.Lock()
        active = 0
        max_active = 0
        seen_detectors: list[str] = []

        def fake_scan(video, duration=None, *, detector="scdet", threads=None):
            nonlocal active, max_active
            with lock:
                seen_detectors.append(detector)
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.025)
                return [(30.0, 0.85), (70.0, 0.72)]
            finally:
                with lock:
                    active -= 1

        monkeypatch.setattr(shots, "scan", fake_scan)
        rows, bad = shots.build_batch("测试番", out_dir=out_dir, workers=3)
        assert bad == 0
        assert [r["key"] for r in rows] == ["S01E01", "S01E02", "S01E03", "S01E04"]
        assert max_active == 1
        assert seen_detectors == ["transnetv2"] * 4
        for k in ("S01E01", "S01E02", "S01E03", "S01E04"):
            doc = json.loads((out_dir / f"测试番_{k}.json").read_text(encoding="utf-8"))
            assert doc["meta"]["detector"] == "transnetv2"
        assert list(out_dir.glob(".*.tmp")) == []

    def test_frames_batch并发保序且单集失败不中断_并保留CLI兼容(self, tmp_path, monkeypatch):
        out_dir = tmp_path / "shots"
        out_dir.mkdir()
        for k in ("S01E01", "S01E02", "S01E03"):
            (out_dir / f"测试番_{k}.json").write_text("{}", encoding="utf-8")

        def fake_frames(anime, key, out_dir=shots.SHOTS_DIR, dest_dir=shots.FRAMES_DIR, check_config=True):
            if key == "S01E02":
                raise SystemExit("FAIL E02 VFR")
            return dest_dir / f"{anime}_{key}"

        monkeypatch.setattr(shots, "frames", fake_frames)
        rows, bad = shots.frames_batch("测试番", out_dir=out_dir, dest_dir=tmp_path / "fr", workers=3)
        assert bad == 1
        assert [(r["key"], r["status"]) for r in rows] == [
            ("S01E01", "OK"),
            ("S01E02", "FAIL"),
            ("S01E03", "OK"),
        ]

        # CLI：build --all --workers 2 正确路由；--all 与 --episodes 互斥；单集 build 保持兼容
        seen_cli: list[tuple] = []
        monkeypatch.setattr(shots.paths, "require_data", lambda: None)
        monkeypatch.setattr(
            shots, "build_batch",
            lambda anime, keys=None, workers=3, force=False: (
                seen_cli.append(("batch", anime, keys, workers, force)) or ([], 0)
            ),
        )
        monkeypatch.setattr(
            shots, "build",
            lambda v, anime, season, ep: (
                seen_cli.append(("single", v.name, anime, season, ep))
                or {"path": v, "shots": 1, "cuts": 0, "sec": 0.1}
            ),
        )
        monkeypatch.setattr(sys, "argv", ["shots", "build", "--anime", "测试番", "--all", "--workers", "2"])
        assert shots.main() == 0
        monkeypatch.setattr(sys, "argv", ["shots", "build", "ep01.mkv", "--anime", "测试番", "--season", "1", "--episode", "1"])
        assert shots.main() == 0
        assert seen_cli == [
            ("batch", "测试番", None, 2, False),
            ("single", "ep01.mkv", "测试番", 1, 1),
        ]
        monkeypatch.setattr(sys, "argv", ["shots", "build", "--anime", "测试番", "--all", "--episodes", "S01E01"])
        with pytest.raises(SystemExit, match="二选一"):
            shots.main()

    def test_workers超大值夹紧至安全上限且实际并发不超上限(self, tmp_path, monkeypatch, capsys):
        import threading
        import time

        assert shots.resolve_batch_workers(99, ["scdet"]) == shots.SHOTS_MAX_WORKERS
        assert shots.resolve_batch_workers(99, ["transnetv2"]) == 1

        self._setup_batch_pool(tmp_path, monkeypatch, detector="scdet", thr=10.0, count=10)
        out_dir = tmp_path / "shots"
        lock = threading.Lock()
        active = 0
        max_active = 0

        def slow_scan(video, duration=None, *, detector="scdet", threads=None):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.03)
                return [(30.0, 20.0)]
            finally:
                with lock:
                    active -= 1

        monkeypatch.setattr(shots, "scan", slow_scan)
        rows, bad = shots.build_batch("测试番", out_dir=out_dir, workers=99)
        assert bad == 0 and len(rows) == 10
        assert max_active <= shots.SHOTS_MAX_WORKERS
        assert "超出安全上限" in capsys.readouterr().out

    def test_build_batch与frames_batch中断取消排队任务(self, tmp_path, monkeypatch):
        from concurrent.futures import ThreadPoolExecutor as _RealPool
        import threading
        import time

        self._setup_batch_pool(tmp_path, monkeypatch, detector="scdet", thr=10.0, count=8)
        out_dir = tmp_path / "shots"
        lock = threading.Lock()
        dispatched = 0

        class _CountingPool(_RealPool):
            def submit(self, fn, /, *args, **kwargs):
                def _wrapped(*a, **kw):
                    nonlocal dispatched
                    with lock:
                        dispatched += 1
                    return fn(*a, **kw)
                return super().submit(_wrapped, *args, **kwargs)

        def slow_scan(video, duration=None, *, detector="scdet", threads=None):
            if "ep01" not in video.name:
                time.sleep(0.15)
            return [(20.0, 20.0)]

        real_as_completed = shots.as_completed

        def interrupt_after_first(futs):
            it = real_as_completed(futs)
            yield next(it)
            raise KeyboardInterrupt("user ctrl-c")

        monkeypatch.setattr(shots, "ThreadPoolExecutor", _CountingPool)
        monkeypatch.setattr(shots, "scan", slow_scan)
        monkeypatch.setattr(shots, "as_completed", interrupt_after_first)

        with pytest.raises(KeyboardInterrupt):
            shots.build_batch("测试番", out_dir=out_dir, workers=2)
        assert dispatched < 8
        assert len(list(out_dir.glob("*.json"))) < 8

        # 同样验证 frames_batch 中断时取消排队任务
        fr_shots = tmp_path / "fr_shots"
        fr_shots.mkdir()
        for ep in range(1, 9):
            (fr_shots / f"测试番_S01E{ep:02d}.json").write_text("{}", encoding="utf-8")
        dispatched = 0

        def slow_frames(anime, key, out_dir=shots.SHOTS_DIR, dest_dir=shots.FRAMES_DIR, check_config=True):
            if key != "S01E01":
                time.sleep(0.15)
            return dest_dir / f"{anime}_{key}"

        monkeypatch.setattr(shots, "frames", slow_frames)
        with pytest.raises(KeyboardInterrupt):
            shots.frames_batch("测试番", out_dir=fr_shots, dest_dir=tmp_path / "fr_out", workers=2)
        assert dispatched < 8

    def test_build_batch提前校验workers且单集CLI不静默放行workers0(self, tmp_path, monkeypatch, capsys):
        self._setup_batch_pool(tmp_path, monkeypatch, detector="scdet", thr=10.0, count=2)
        out_dir = tmp_path / "shots"
        out_dir.mkdir()
        (out_dir / "测试番_S01E01.json").write_text("{}", encoding="utf-8")

        # 校验必须在打印任何 SKIP 行之前触发
        with pytest.raises(SystemExit, match="workers"):
            shots.build_batch("测试番", out_dir=out_dir, workers=0)
        assert capsys.readouterr().out == ""

        # 单集 CLI 入口同样拒绝 --workers 0，不静默短路放行
        monkeypatch.setattr(shots.paths, "require_data", lambda: None)
        for argv in (
            ["shots", "frames", "测试番", "S01E01", "--workers", "0"],
            ["shots", "caption-frames", "测试番", "S01E01", "--workers", "0"],
            ["shots", "build", "ep01.mkv", "--anime", "测试番", "--season", "1", "--episode", "1", "--workers", "0"],
        ):
            monkeypatch.setattr(sys, "argv", argv)
            with pytest.raises(SystemExit, match="workers"):
                shots.main()




