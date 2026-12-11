"""画面语义的每番配置：探针查询（正例 / 反例）与门槛。

探针本身要模型和片源，按 CLAUDE.md「只测纯函数」不进测试。
测的是**读配置这一层**，因为它有一条机器判得了的不变量：
**正例与反例不许有交集。**

交集会静默毁掉门槛的定法。噪声地板取的是反例 Top-1 的最大值——
一条本该命中的查询混进反例，地板就被它自己的高分顶上去，
门槛跟着定高，于是真实查询大面积判 `no_match`。
**而这不会报错**，只会表现成「画面通道好像不太好用」。

「反例在题材上真的不可能出现」这一条机器判不了，只能靠人挑，
理由写在 `config/scenes.json` 的 `_negative_note` 里。
"""

import json
from pathlib import Path

import pytest

from pipeline import vindex, vprobe


class TestShotIndex:
    """时间点 → 镜头号。探针拿它给命中配代表帧，**配错了不会报错**——
    图照样贴出来，只是贴的是隔壁镜头，而人正是靠这张图判命中对不对。

    镜头表由调用方读一次传进来（原先每个命中都重读一遍 shots.json）。
    """

    SH = [{"i": 0, "start": 0.0, "end": 10.0},
          {"i": 1, "start": 10.0, "end": 20.0}]

    def test_落在镜头内(self):
        assert vprobe._shot_index(self.SH, 5.0) == 0
        assert vprobe._shot_index(self.SH, 15.0) == 1

    def test_镜头起点算它自己(self):
        # 检索返回的 `start` 就是镜头起点，这是最常走的一条路。
        # `at()` 是左闭右开，直接查起点会命中本镜头——探针加的那 1ms 偏移
        # 是为了避开浮点表示误差，不该把结果推到下一个镜头
        assert vprobe._shot_index(self.SH, 10.0) == 1

    def test_超出末尾退回_0_而不是崩(self):
        # 宁可贴错一张图也不该让整次探针挂掉；真错了人看图就发现了
        assert vprobe._shot_index(self.SH, 999.0) == 0


CONF = {
    "春物": {
        "queries": ["空无一人的教室", "樱花树"],
        "negative": ["太空中的宇宙飞船", "火山喷发"],
    }
}


@pytest.fixture
def conf(tmp_path):
    def write(obj=CONF):
        p = tmp_path / "scenes.json"
        p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return p
    return write


class TestSceneQueries:
    def test_读出正反两张表(self, conf):
        pos, neg = vindex.scene_queries("春物", conf())
        assert pos == ["空无一人的教室", "樱花树"]
        assert neg == ["太空中的宇宙飞船", "火山喷发"]

    def test_正反例有交集就失败(self, conf):
        # **这条是本文件的重点。** 交集不会让任何东西崩，只会把门槛悄悄定高。
        bad = {"春物": {"queries": ["樱花树"], "negative": ["樱花树", "火山喷发"]}}
        with pytest.raises(SystemExit, match="交集"):
            vindex.scene_queries("春物", conf(bad))

    def test_没有反例就失败(self, conf):
        # 没有反例就没有噪声地板，门槛无从定起——而拍一个数上去不会报错
        with pytest.raises(SystemExit, match="negative"):
            vindex.scene_queries("春物", conf({"春物": {"queries": ["樱花树"], "negative": []}}))

    def test_没有正例就失败(self, conf):
        with pytest.raises(SystemExit, match="queries"):
            vindex.scene_queries("春物", conf({"春物": {"queries": [], "negative": ["火山"]}}))

    def test_没有这部番就失败(self, conf):
        # **不许退回别的番的表。** 反例照搬会把噪声地板测成一个真命中的高分
        with pytest.raises(SystemExit, match="没有《紫罗兰》"):
            vindex.scene_queries("紫罗兰", conf())

    def test_没有配置文件就失败(self, tmp_path):
        with pytest.raises(SystemExit):
            vindex.scene_queries("春物", tmp_path / "缺.json")

    def test_下划线开头的键不是番(self, conf):
        # 与 characters.json 同构，`_note` 这类注释键不该被当成一部番
        with pytest.raises(SystemExit):
            vindex.scene_queries("_note", conf({**CONF, "_note": "说明"}))


class TestSwitchAnime:
    """换番动作验证（standard.md 第二节 R6 + 第十五节）。

    **「当前番能跑」不构成证据。** 这一组测的是「加一部番要不要改代码」——
    答案必须是不要：只在 `config/scenes.json` 里多一个键。
    """

    TWO = {
        "春物": {"queries": ["空无一人的教室"], "negative": ["太空中的宇宙飞船"],
                 "no_match": 0.30},
        "紫罗兰": {"queries": ["战场上的废墟"], "negative": ["现代都市的霓虹灯"],
                   "no_match": 0.27},
    }

    def test_加一部番不用改代码(self, conf):
        pos, neg = vindex.scene_queries("紫罗兰", conf(self.TWO))
        assert pos == ["战场上的废墟"]
        assert neg == ["现代都市的霓虹灯"]

    def test_两部番互不串味(self, conf):
        # **反例串味是最隐蔽的**：「太空中的宇宙飞船」在春物里量噪声地板，
        # 在科幻番里是正片，串过去会把地板测成一个真命中的高分
        p = conf(self.TWO)
        assert vindex.scene_queries("春物", p)[1] != vindex.scene_queries("紫罗兰", p)[1]

    def test_门槛按番各存各的(self, conf):
        # 门槛是拿该番的反例在该番的镜头上量的，不是模型常数。
        # 放全局块里换番会静默沿用——这正是本项目反复要堵的那类失败
        p = conf(self.TWO)
        assert vindex.scene_conf("春物", p)["no_match"] == 0.30
        assert vindex.scene_conf("紫罗兰", p)["no_match"] == 0.27


class TestSceneEnabled:
    """通道启用与否，判据是**门槛标定了没有**。

    这条存在的意义是不让六条数字永远红着。第 2 层是有意不建的
    （春物实测门槛立不住，见 ADR-0003），它就该被报成「未启用」，
    而不是报成「缺 40 集」——**一道永远失败的门禁，人会学会忽略它**，
    这个项目在门禁上踩过的坑全是这个形状。
    """

    def test_标定过门槛就算启用(self, conf):
        p = conf({"春物": {"queries": ["a"], "negative": ["b"], "no_match": 0.42}})
        assert vindex.scene_enabled("春物", p) is True

    def test_没标定门槛就是未启用(self, conf):
        # 判据不是「索引建了没有」：探针跑一集会留下一份索引，
        # 但门槛没定，`clips` 那边写 `场景` 照样当场失败，这一层等于不存在
        p = conf({"春物": {"queries": ["a"], "negative": ["b"]}})
        assert vindex.scene_enabled("春物", p) is False

    def test_没有这部番也是未启用而不是抛错(self, conf):
        # status 会对任意一部番调它，缺配置是常态，不该让整条状态命令崩掉
        assert vindex.scene_enabled("紫罗兰", conf()) is False

    def test_没有配置文件也是未启用(self, tmp_path):
        assert vindex.scene_enabled("春物", tmp_path / "缺.json") is False


class TestShippedConf:
    """仓库里模板 config/scenes.example.json（及本机存在时的 config/scenes.json）都要过同一套判据。"""

    def test_模板表与本机表都是合法的(self):
        ex_path = vindex.paths.CONFIG / "scenes.example.json"
        pos, neg = vindex.scene_queries("示例番", path=ex_path)
        assert len(pos) >= 8, "ADR-0003 要求手写 ≥8 条这条流水线真会用到的查询"
        assert len(neg) >= 10, "ADR-0015 待实测 #4 的零假设组要 10 条反例"
        local = vindex.paths.CONFIG / "scenes.json"
        if local.exists():
            db = json.loads(local.read_text(encoding="utf-8"))
            for anime in db:
                if anime.startswith("_"):
                    continue
                p, n = vindex.scene_queries(anime, path=local)
                assert len(p) >= 8, anime
                assert n, anime


class TestCalibrateThreshold:
    """零假设组法标定门槛（ADR-0015 决定 3）：`(噪声地板 + 命中带下沿) / 2`。

    **这是本里程碑的科学核心。** 第 2 层当年不是死于命中率，是死于「门槛立不住」
    （ADR-0003 待实测 #4：CLIP 的噪声地板无上界、反例 z 分高过正例、三种定法全败）。
    这组测试锁的是同一件事：**两组分数重叠时，它必须拒绝给出门槛。**
    给一个看似能用的数，比报错更糟——那正是画文不符且不报错的成因。
    """

    def test_不重叠取中间值(self):
        cal = vprobe.calibrate_threshold([0.31, 0.44, 0.52], [0.66, 0.71, 0.80])
        assert cal == {"floor": 0.52, "floor_second": 0.44,
                       "hit_low": 0.66, "hit_high": 0.8,
                       "threshold": 0.59, "overlap": False,
                       "n_neg": 3, "n_pos": 3}

    def test_地板被单独一条撑着也能看出来(self):
        # 地板是 n 条反例的 max，是个只随 n 上升的顺序统计量。次高离它多远
        # 说明它被单独一条撑着多少——报出来是为了让人判「再加几条会不会翻车」
        cal = vprobe.calibrate_threshold([0.9, 0.30, 0.31], [0.95])
        assert cal["floor"] == 0.9 and cal["floor_second"] == 0.31

    def test_重叠时标记出来而不是硬给个数(self):
        # floor ≥ 命中带下沿 = 不存在能同时挡住反例、留下真命中的门槛
        cal = vprobe.calibrate_threshold([0.62], [0.60, 0.70])
        assert cal["overlap"] is True

    def test_相等也算重叠(self):
        # 边界：门槛取中间值会落在两组的分界线上，等于把反例放进来
        assert vprobe.calibrate_threshold([0.5], [0.5])["overlap"] is True

    def test_两组都得给(self):
        with pytest.raises(SystemExit):
            vprobe.calibrate_threshold([], [0.5])
        with pytest.raises(SystemExit):
            vprobe.calibrate_threshold([0.5], [])


class TestWriteNoMatch:
    """写 config 就是解封（`clips.scene_no_match` 按番读它，缺了就当场报错）。

    所以这一步必须是显式动作，且**重叠时拒绝写**（ADR-0015 推翻条件②）。
    """

    def _conf(self, tmp_path):
        p = tmp_path / "scenes.json"
        p.write_text(json.dumps({
            "_note": "注释键不许丢",
            "罪恶王冠": {"queries": ["a"], "negative": ["b"]},
            "春物": {"queries": ["c"], "negative": ["d"], "no_match": 0.45},
        }, ensure_ascii=False), encoding="utf-8")
        return p

    def test_写入门槛且不动别的番(self, tmp_path):
        p = self._conf(tmp_path)
        cal = vprobe.calibrate_threshold([0.4], [0.6])
        vprobe.write_no_match("罪恶王冠", cal, "S01E01", path=p)
        db = json.loads(p.read_text(encoding="utf-8"))
        assert db["罪恶王冠"]["no_match"] == 0.5
        assert "S01E01" in db["罪恶王冠"]["_no_match_note"]
        assert db["春物"]["no_match"] == 0.45 and db["_note"] == "注释键不许丢"
        assert vindex.scene_enabled("罪恶王冠", p) is True     # 写即解封

    def test_重叠拒绝写(self, tmp_path):
        p = self._conf(tmp_path)
        before = p.read_text(encoding="utf-8")
        cal = vprobe.calibrate_threshold([0.7], [0.6])
        with pytest.raises(SystemExit, match="推翻条件"):
            vprobe.write_no_match("罪恶王冠", cal, "S01E01", path=p)
        assert p.read_text(encoding="utf-8") == before          # 一个字都没动


class TestShippedConfV2:
    """模板 config/scenes.example.json（及本机存在时的 config/scenes.json）：v2 零假设组要求 10 条反例（ADR-0015）。"""

    def test_模板与本机v2表反例足额(self):
        ex_path = vindex.paths.CONFIG / "scenes.example.json"
        pos, neg = vindex.scene_queries("示例番", path=ex_path)
        assert len(pos) >= 8
        assert len(neg) >= 10
        local = vindex.paths.CONFIG / "scenes.json"
        if local.exists():
            db = json.loads(local.read_text(encoding="utf-8"))
            for anime in db:
                if anime.startswith("_") or anime == "春物":
                    continue
                p, n = vindex.scene_queries(anime, path=local)
                assert len(p) >= 8, anime
                assert len(n) >= 10, anime


class TestCaptionsProbePool:
    """30 镜头抽验的**池级抽样**：验收对象是素材池，不是某一集（2026-09-11 裁决）。

    抽样单位错了会静默地让抽验失去代表性：只看 SP01（159 镜头、官方 MV）就宣布
    「整池 30/30 准确」，而 SP04/SP05 是 Live 实拍、分布完全不同。
    """

    def _env(self, monkeypatch, tmp_path):
        meta = {"prompt_version": "v1"}
        rows = {k: [{"shot": i, "start": float(i), "end": float(i) + 1.0,
                     "caption": f"{k} 的第 {i} 个镜头", "status": "ok", "frames": 1}
                    for i in range(10)] for k in ("SP01", "SP02")}
        monkeypatch.setattr(vindex, "caption_keys", lambda a: ["SP01", "SP02"])
        monkeypatch.setattr(vindex, "load_captions", lambda a, k: (meta, rows[k]))
        monkeypatch.setattr(vprobe.shots, "caption_frame_path",
                            lambda a, k, i, kk, d: tmp_path / f"{k}_{i}_{kk}.jpg")
        return tmp_path

    def test_整池抽样会跨集取(self, tmp_path, monkeypatch):
        out = self._env(monkeypatch, tmp_path)
        page, summary = vprobe.captions_probe("EGOIST", None, 4, out_dir=out)
        assert summary["范围"] == "整池" and summary["池内集数"] == 2
        assert summary["抽验"] == 4
        keys = [r["集键"] for r in summary["抽验镜头"]]
        assert keys[0] != keys[-1] and {"SP01", "SP02"} <= set(keys)
        assert page.exists() and "SP01" in page.read_text(encoding="utf-8")
        md = Path(summary["抽查表"]).read_text(encoding="utf-8")
        assert "人判" in md and "SP02" in md

    def test_指定某一集时就只抽那一集(self, tmp_path, monkeypatch):
        out = self._env(monkeypatch, tmp_path)
        _, summary = vprobe.captions_probe("EGOIST", "SP02", 3, out_dir=out)
        assert {r["集键"] for r in summary["抽验镜头"]} == {"SP02"}


class TestArcFaceLooProbe:
    """M3：ArcFace 留一法（LOO）阈值评估纯函数与探针报告输出。"""

    def test_可分分布输出完整统计且不重叠(self):
        import numpy as np

        # 两个清晰可分的角色（各 3 张代表脸）：同人距离 [0.10, 0.25]，异人距离 [0.55, 0.70]
        dist = np.array([
            [0.00, 0.12, 0.20, 0.60, 0.65, 0.70],
            [0.12, 0.00, 0.18, 0.58, 0.62, 0.68],
            [0.20, 0.18, 0.00, 0.55, 0.64, 0.66],
            [0.60, 0.58, 0.55, 0.00, 0.15, 0.25],
            [0.65, 0.62, 0.64, 0.15, 0.00, 0.22],
            [0.70, 0.68, 0.66, 0.25, 0.22, 0.00],
        ], dtype=np.float64)
        labels = ["opp", "opp", "opp", "strauss", "strauss", "strauss"]
        ev = vprobe.evaluate_face_loo(dist, labels)
        assert ev["n_faces"] == 6 and ev["n_characters"] == 2
        assert ev["top1_acc"] == 1.0 and ev["overlap"] is False
        assert ev["same_max"] == 0.22
        assert ev["other_min"] == 0.55
        assert ev["midpoint_same"] == pytest.approx((0.22 + 0.55) / 2, abs=1e-4)
        assert ev["hardest_pair"] == {"a": "opp", "b": "strauss", "distance": 0.55}
        assert ev["margin_min"] == pytest.approx(0.37, abs=1e-4)

    def test_重叠分布标记overlap并不给推荐中点(self):
        import numpy as np

        dist = np.array([
            [0.00, 0.50, 0.40, 0.45],
            [0.50, 0.00, 0.42, 0.48],
            [0.40, 0.42, 0.00, 0.20],
            [0.45, 0.48, 0.20, 0.00],
        ], dtype=np.float64)
        ev = vprobe.evaluate_face_loo(dist, ["A", "A", "B", "B"])
        assert ev["overlap"] is True
        assert ev["midpoint_same"] is None
        assert ev["top1_acc"] < 1.0

    def test_单角色拒绝伪造标定_单代表脸角色显式跳过计数(self):
        import numpy as np

        with pytest.raises(SystemExit, match="至少需要 2 个"):
            vprobe.evaluate_face_loo(np.zeros((3, 3)), ["A", "A", "A"])

        # 3 角色中 C 只有 1 张代表脸：跳过 C 的同人留一，计数 skipped_singletons=1
        dist = np.array([
            [0.0, 0.1, 0.7, 0.8, 0.9],
            [0.1, 0.0, 0.7, 0.8, 0.9],
            [0.7, 0.7, 0.0, 0.15, 0.85],
            [0.8, 0.8, 0.15, 0.0, 0.85],
            [0.9, 0.9, 0.85, 0.85, 0.0],
        ], dtype=np.float64)
        ev = vprobe.evaluate_face_loo(dist, ["A", "A", "B", "B", "C"])
        assert ev["skipped_singletons"] == 1
        assert ev["n_faces"] == 4
        assert ev["per_character"]["C"]["skipped_singleton"] is True

    def test_arcface_probe拒绝非arcface池防止误填阈值(self, tmp_path, monkeypatch):
        from pipeline import faces

        monkeypatch.setattr(faces.paths, "CONFIG", tmp_path)
        monkeypatch.setattr(faces.paths, "_CONF", None)
        (tmp_path / "project.json").write_text(json.dumps({
            "visual": {"presence_producer": "ccip"}
        }), encoding="utf-8")
        with pytest.raises(SystemExit, match="不是 arcface"):
            vprobe.arcface_probe("春物", out_dir=tmp_path)


class TestCaptionsProbeV2LiveAction:
    """M3：v2 live_action caption 抽验输出包含模板、60 字上限、实拍核查点与多帧网格。"""

    def test_v2实拍抽验输出含模板字数上限与多帧标记(self, tmp_path, monkeypatch):
        meta = {"prompt_version": "v2", "prompt_profile": "live_action", "max_chars": 60}
        rows = [
            {"shot": 0, "start": 0.0, "end": 50.0,
             "caption": "中景手持跟拍，黑白胶片颗粒质感，讲台后科学家发言，背景字幕条显示1945年",
             "status": "ok", "frames": 5},
        ]
        monkeypatch.setattr(vindex, "caption_keys", lambda a: ["S01E01"])
        monkeypatch.setattr(vindex, "load_captions", lambda a, k: (meta, rows))
        monkeypatch.setattr(vprobe.shots, "caption_frame_path",
                            lambda a, k, i, kk, d: tmp_path / f"{k}_{i}_{kk}.jpg")

        page, summary = vprobe.captions_probe("奥本海默", "S01E01", 10, out_dir=tmp_path)
        assert summary["prompt 版本"] == "v2"
        assert summary["prompt 模板"] == "live_action"
        assert summary["字数上限"] == 60
        assert summary["抽验镜头"][0]["frames"] == 5

        html_text = page.read_text(encoding="utf-8")
        assert "live_action" in html_text and "上限 60 字" in html_text
        assert "实拍 v2 核查点" in html_text and "frames-multi" in html_text and "5帧" in html_text

        md_text = Path(summary["抽查表"]).read_text(encoding="utf-8")
        assert "prompt：`v2`" in md_text and "模板：`live_action`" in md_text
        assert "/60" in md_text and "实拍 v2 核查点" in md_text
