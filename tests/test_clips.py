"""排片：时长水填、重叠判定、稿件解析、跨番过滤。

`size()` 是这个仓库里改得最多的函数——四版：只裁末尾 → 等比例缩 → 水填 →
再加往前拉。每一版都是靠跑真实数据才发现问题的，所以这里把每一版踩过的坑
都固化成一条断言，避免第五版重新踩。

**期望值全部先在实现上跑过再写进来。** 写这个文件时有一条我一开始想错了：
以为「起点 1395、片长上限 1400、要 20 秒」必然 short，实际它会往前拉到 1380–1400，
返回 ok——代码是对的，我的期望是错的。先探后写。
"""

import json
import sys
import numpy as np
import pytest

from pipeline import clips as c, ingest_patch, vindex


def mk(start, dur, limit, *, span=None, floor=None, season=2, episode=2,
       sp=False, score=None, anime=None, still=False):
    d = {"start": start, "dur": dur, "limit": limit, "span": span or dur,
         "season": season, "episode": episode, "score": score}
    if floor is not None:
        d["floor"] = floor
    if sp:
        d["sp"] = True
    if still:
        d["still"] = True
    if anime is not None:
        d["anime"] = anime
    return d


class TestSize:
    def test_空片段列表(self):
        assert c.size([], 10.0) == ([], "no_source")

    def test_总时长精确等于需求(self):
        out, st = c.size([mk(10, 8.0, 1400), mk(50, 3.0, 1400), mk(90, 2.5, 1400)], 9.3)
        assert st == "ok"
        assert abs(sum(x["dur"] for x in out) - 9.3) < 0.01

    def test_没有片段被压到_MIN_CLIP_以下(self):
        # 这是水填替换等比例缩的唯一理由。等比例保的是相对长短，保不住下限：
        # [8.0, 3.0, 2.5] 只需要 9.3s，乘 0.689 会把末尾压到 1.72s。
        out, st = c.size([mk(10, 8.0, 1400), mk(50, 3.0, 1400), mk(90, 2.5, 1400)], 9.3)
        assert all(x["dur"] >= c.MIN_CLIP for x in out)

    def test_需求装不下就砍片段数而不是压扁(self):
        # need=6 除以 MIN_CLIP=2.5 只放得下 2 个，第三个直接不要。
        # hits 已按分数降序，截断即保留最强的。
        out, _ = c.size([mk(10, 3, 1400), mk(50, 3, 1400), mk(90, 3, 1400)], 6.0)
        assert len(out) == 2
        assert all(x["dur"] >= c.MIN_CLIP for x in out)

    def test_单片段可以拉长填满(self):
        # 凑不满时拉长已选片段，不要退而求其次拿弱命中填——
        # 同一场戏多放两秒仍然对题，换个不相干的镜头就不对题了。
        out, st = c.size([mk(10, 3.0, 1400)], 12.0)
        assert st == "ok" and out[0]["dur"] == 12.0

    def test_向后堵死时往前拉(self):
        # 段 11 踩过：向后被段 12 挡住差 0.96s，而它前面有 3.5 秒没人用的画面。
        # 只往后拉是不必要的限制，提前起切在剪辑上完全正常。
        out, st = c.size([mk(1395, 2.6, 1400)], 20.0)
        assert st == "ok"
        assert out[0]["start"] < 1395            # 确实往前挪了
        assert out[0]["start"] + out[0]["dur"] <= 1400 + 0.01   # 没越过片尾

    def test_前后都堵死才判_short(self):
        out, st = c.size([mk(1395, 2.6, 1400, floor=1393)], 20.0)
        assert st == "short"

    def test_临时字段不进产物(self):
        # limit/span/floor 是排版中间量，落进 03-clips.json 会误导下游
        out, _ = c.size([mk(10, 8.0, 1400, floor=5.0)], 9.3)
        for k in ("limit", "span", "floor"):
            assert k not in out[0]


class TestVerifyAlignment:
    """段级不变量校验面（B4）：Σclip.dur == manifest 段时长（±SEG_TOL）。"""

    def test_对齐通过(self):
        segs = [{"index": 1, "status": "ok", "clips": [{"dur": 3.0}, {"dur": 3.0}]}]
        audio = [{"duration": 6.0}]
        assert c.verify_alignment(segs, audio) == []

    def test_漂移超容差报段号和差值(self):
        # 6.0 画面 vs 6.3 配音，差 0.3s > SEG_TOL=0.05
        segs = [{"index": 5, "status": "ok", "clips": [{"dur": 3.0}, {"dur": 3.0}]}]
        audio = [{"duration": 6.3}]
        assert c.verify_alignment(segs, audio) == [
            "段5: 画面 6.00s / 配音 6.30s 差 -0.30s"]

    def test_no_match段跳过不比对(self):
        # status != ok 的段没有 clips（render 本就拒收），不该被判违例
        segs = [{"index": 2, "status": "no_match", "clips": []}]
        audio = [{"duration": 5.0}]
        assert c.verify_alignment(segs, audio) == []

    def test_ok但clips为空算违例(self):
        segs = [{"index": 3, "status": "ok", "clips": []}]
        audio = [{"duration": 5.0}]
        assert c.verify_alignment(segs, audio) == ["段3: status=ok 但 clips 为空"]

    def test_段数不齐报而不是静默用zip截断(self):
        # zip 会静默吞掉多出来的段——判据 9：跳过不是通过，错位更不是
        segs = [{"index": 1, "status": "ok", "clips": [{"dur": 3.0}]}]
        audio = []
        assert c.verify_alignment(segs, audio) == [
            "段数不齐：04-clips.json 1 段 / manifest 0 段"]


class TestRefit:
    """人审改过 start/source 之后，把末片 dur 重排到满足段级不变量。"""

    SRC = {"S02E02": {"path": "/x/e02.mkv", "duration": 1400.0}}

    def test_已对齐输入是幂等no_op(self):
        segs = [{"index": 1, "status": "ok", "clips": [
            {"season": 2, "episode": 2, "start": 10.0, "dur": 6.0}]}]
        audio = [{"duration": 6.0}]
        out, report = c.refit(segs, audio, self.SRC)
        assert report == []
        assert out[0]["clips"][0]["dur"] == 6.0

    def test_差0_4s由末片吸收且总和等于need(self):
        segs = [{"index": 7, "status": "ok", "clips": [
            {"season": 2, "episode": 2, "start": 10.0, "dur": 3.0},
            {"season": 2, "episode": 2, "start": 20.0, "dur": 3.0}]}]  # Σ=6.0
        audio = [{"duration": 6.4}]                                    # 差 +0.4
        out, report = c.refit(segs, audio, self.SRC)
        last = out[0]["clips"][-1]
        assert last["dur"] == 3.4                       # 3.0 + 0.4，headroom 充足
        assert sum(cl["dur"] for cl in out[0]["clips"]) == pytest.approx(6.4)
        assert report == ["段7: 末片 3.00s → 3.40s（漂移 +0.40s 由末片吸收）"]

    def test_末片headroom不够就SystemExit(self):
        # 末片起点 1397，源时长 1400 → 向后只有 3.0s 余量；
        # 需要吸收的漂移 2.5s 会把 dur 顶到 5.0，clamp 到 3.0 仍不够 need
        segs = [{"index": 9, "status": "ok", "clips": [
            {"season": 2, "episode": 2, "start": 10.0, "dur": 3.0},
            {"season": 2, "episode": 2, "start": 1397.0, "dur": 2.5}]}]  # Σ=5.5
        audio = [{"duration": 8.0}]                                      # 差 +2.5
        with pytest.raises(SystemExit, match="headroom 夹不住"):
            c.refit(segs, audio, self.SRC)

    def test_absorb后低于MIN_CLIP就SystemExit(self):
        # need 比 Σdur 少 4.0s，末片 5.0 − 4.0 = 1.0 < MIN_CLIP=2.5，
        # clamp 夹到 2.5 仍比 need 多，夹不住
        segs = [{"index": 11, "status": "ok", "clips": [
            {"season": 2, "episode": 2, "start": 10.0, "dur": 3.0},
            {"season": 2, "episode": 2, "start": 20.0, "dur": 5.0}]}]  # Σ=8.0
        audio = [{"duration": 4.0}]                                    # 差 -4.0
        with pytest.raises(SystemExit, match="headroom 夹不住"):
            c.refit(segs, audio, self.SRC)


class TestLadder:
    """查询阶梯：`查询` → `备选` → `配音`，**只救不比**。

    这是本文件里最容易被后人改坏的地方，因为「三种问法取最高分」看起来明显更好：
    2026-07-30 实测 21 段，配音原文在 11 段上分数最高，查询字段只在 8 段最高。

    但分数量的是「旁白与字幕的语义相似度」，不是「这个镜头是否呈现旁白讲的那一刻」。
    取最优会毁掉写成逐字引语的段落（段 17：查询 0.855 → 配音 0.559），
    也会引入说话人偏置（段 4 配音「雪之下雪乃。」得 0.750，
    可那个镜头拍的是**说出她名字的人**）。
    """

    def _shot(self, query="查询语", alt="备选语", text="配音正文。", episode=None):
        return {"index": 1, "query": query, "alt": alt, "text": text,
                "episode": episode}

    def _fake(self, scores):
        """按查询文本返回预设分数。scores: {查询文本: top1 分数}。

        键可以是纯文本（不区分作用域）或 (文本, season, episode)。
        """
        calls = []

        def search(q, vecs, units, k, season=None, episode=None):
            calls.append((q, season, episode))
            sc = scores.get((q, season, episode), scores.get(q))
            return [(sc, object())] if sc is not None else []
        return search, calls

    def _run(self, shot, scores, monkeypatch):
        search, calls = self._fake(scores)
        monkeypatch.setattr(c, "search", search)
        hits, used, rung, scope, _step = c._ladder(shot, None, None)
        return used, rung, scope, calls

    def test_第一级够格就不往下试(self, monkeypatch):
        # 关键：**根本不去查后面两级**。查了再比就已经错了。
        used, rung, _, calls = self._run(
            self._shot(), {"查询语": 0.50, "备选语": 0.99, "配音正文。": 0.99}, monkeypatch)
        assert (used, rung) == ("查询语", 1)
        assert calls == [("查询语", None, None)]

    def test_第一级不够才用备选(self, monkeypatch):
        used, rung, _, _ = self._run(
            self._shot(), {"查询语": 0.30, "备选语": 0.50}, monkeypatch)
        assert (used, rung) == ("备选语", 2)

    def test_前两级都不够才用配音原文(self, monkeypatch):
        used, rung, _, calls = self._run(
            self._shot(), {"查询语": 0.30, "备选语": 0.20, "配音正文。": 0.60}, monkeypatch)
        assert (used, rung) == ("配音正文。", 3)
        assert calls == [("查询语", None, None), ("备选语", None, None),
                         ("配音正文。", None, None)]

    def test_备选留空就跳到配音(self, monkeypatch):
        used, rung, _, calls = self._run(
            self._shot(alt=None), {"查询语": 0.30, "配音正文。": 0.60}, monkeypatch)
        assert (used, rung) == ("配音正文。", 3)
        assert ("备选语", None, None) not in calls

    def test_门槛不随级数放松(self, monkeypatch):
        # 加大的是找的力度，不是放低的标准。三级全在门槛下 → 一级都不算成功。
        used, rung, _, _ = self._run(
            self._shot(), {"查询语": 0.30, "备选语": 0.35, "配音正文。": 0.44}, monkeypatch)
        assert rung == 3 and used == "配音正文。"   # 报最高分那次

    def test_全不够格时报最高分那次而不是最后一次(self, monkeypatch):
        # 报最后一次只是碰巧的顺序；报最高分才说明「差多少」。
        used, _, _, _ = self._run(
            self._shot(), {"查询语": 0.44, "备选语": 0.10, "配音正文。": 0.20}, monkeypatch)
        assert used == "查询语"

    def test_一条都没命中不报错(self, monkeypatch):
        used, rung, scope, _ = self._run(self._shot(), {}, monkeypatch)
        assert rung == 1 and scope == 2

    # ---- ADR-0004：作用域链（集→季→全空间），「只救不比」同构延伸 ----

    def test_写了集_集级及格就不查季级和全空间(self, monkeypatch):
        # 关键：季级/全空间即使分数更高也不许查——集号是剧情知识，比语义分更强。
        used, rung, scope, calls = self._run(
            self._shot(episode="S01E07"),
            {("查询语", 1, 7): 0.50, ("查询语", 1, None): 0.99}, monkeypatch)
        assert (used, rung, scope) == ("查询语", 1, 0)
        assert calls == [("查询语", 1, 7)]

    def test_集级不及格_季级及格_降级到季(self, monkeypatch):
        # 集级三级阶梯全跑完仍不及格，才放宽到季；季级及格就停。
        used, rung, scope, calls = self._run(
            self._shot(episode="S01E07"),
            {("查询语", 1, 7): 0.30, ("备选语", 1, 7): 0.20, ("配音正文。", 1, 7): 0.10,
             ("查询语", 1, None): 0.55}, monkeypatch)
        assert (used, rung, scope) == ("查询语", 1, 1)
        assert calls[-1] == ("查询语", 1, None)

    def test_集和季都不及格_才到全空间(self, monkeypatch):
        used, rung, scope, _ = self._run(
            self._shot(episode="S01E07"),
            {("查询语", 1, 7): 0.30, ("备选语", 1, None): 0.20,
             ("配音正文。", None, None): 0.60}, monkeypatch)
        assert scope == 2 and used == "配音正文。"

    def test_没写集_只查一次全空间(self, monkeypatch):
        # 逐字节兼容今天：没有集字段时行为完全不变。
        used, rung, scope, calls = self._run(
            self._shot(episode=None), {"查询语": 0.50}, monkeypatch)
        assert (used, rung, scope) == ("查询语", 1, 2)
        assert calls == [("查询语", None, None)]

    def test_集级该集无单元_空结果走降级链(self, monkeypatch):
        # 集号写对了但该集一个字幕单元都没有（如整集没人说话）→ search 返回 []，
        # 空结果不是「命中失败」，继续降级到季级、全空间，不硬失败。
        used, rung, scope, _ = self._run(
            self._shot(episode="S99E99"),
            {("查询语", 99, None): 0.30, ("配音正文。", None, None): 0.60}, monkeypatch)
        assert (used, rung, scope) == ("配音正文。", 3, 2)


class TestLadderResume:
    """阶梯续爬（2026-09-02 须贺期段 4）：检索及格 ≠ 可分派——及格候选
    全被锚点占完的段，有权从停下的下一步继续往梯下走，已试过的步不重查。"""

    def _shot(self, query="查询语", alt="备选语", text="配音正文。", episode=None):
        return {"index": 1, "query": query, "alt": alt, "text": text,
                "episode": episode}

    def _fake(self, scores):
        calls = []

        def search(q, vecs, units, k, season=None, episode=None):
            calls.append((q, season, episode))
            sc = scores.get((q, season, episode), scores.get(q))
            return [(sc, object())] if sc is not None else []
        return search, calls

    def test_及格停梯后下一步是紧挨着的未试级(self, monkeypatch):
        search, calls = self._fake({"查询语": 0.50, "备选语": 0.60})
        monkeypatch.setattr(c, "search", search)
        *_, step = c._ladder(self._shot(), None, None)        # 首爬及格停在 rung 1
        assert step == 1
        _, used, rung, _, step = c._ladder(self._shot(), None, None, step0=step)
        assert (used, rung) == ("备选语", 2)
        assert calls == [("查询语", None, None), ("备选语", None, None)]  # 不重查

    def test_续爬穷尽返回步数_便于标死(self, monkeypatch):
        search, _ = self._fake({"查询语": 0.50})              # 备选/配音都没命中
        monkeypatch.setattr(c, "search", search)
        *_, step = c._ladder(self._shot(), None, None)
        hits, _, _, _, step = c._ladder(self._shot(), None, None, step0=step)
        assert not hits and step == len(c._ladder_steps(self._shot()))

    def test_步序列顺序_集优先且空查询跳过(self):
        steps = c._ladder_steps(self._shot(alt=None, episode="S01E07"))
        assert [(scope, rung) for scope, _, _, rung, _ in steps] == [
            (0, 1), (0, 3), (1, 1), (1, 3), (2, 1), (2, 3)]


class TestRescueStarved:
    """饿死段续爬：首选候选全被占（零片段）的台词段爬下一级；新命中追加
    在 hits 尾部，段内「只救不比」的序不变。"""

    def _p(self, clips=(), hits=((0.50, object()),), step=1, **kw):
        p = {"index": 1, "query": "查询语", "alt": "备选语", "text": "配音正文。",
             "episode": None, "person": None, "channel": "line",
             "threshold": c.NO_MATCH, "hits": list(hits), "clips": list(clips),
             "filter_fell_back": False, "ladder_step": step}
        p.update(kw)
        return p

    def _fake(self, scores):
        def search(q, vecs, units, k, season=None, episode=None):
            sc = scores.get(q)
            return [(sc, object())] if sc is not None else []
        return search

    def test_饿死段续爬及格_命中追加在尾(self, monkeypatch):
        monkeypatch.setattr(c, "search", self._fake({"备选语": 0.99}))
        p = self._p()
        assert c._rescue_starved([p], None, None, None) is True
        # 备选分数更高也排尾——原查询的候选仍先试（只救不比）
        assert [sc for sc, _ in p["hits"]] == [0.50, 0.99]
        assert p["rescue"] == {"rung": 2, "query": "备选语", "scope": 2}
        assert p["ladder_step"] == 2

    def test_有片段的段不触发(self, monkeypatch):
        monkeypatch.setattr(c, "search", self._fake({"备选语": 0.99}))
        p = self._p(clips=[{"start": 1.0}])
        assert c._rescue_starved([p], None, None, None) is False
        assert "rescue" not in p and len(p["hits"]) == 1

    def test_续爬也不及格_标死不再重试(self, monkeypatch):
        monkeypatch.setattr(c, "search",
                            self._fake({"备选语": 0.30, "配音正文。": 0.20}))
        p = self._p()
        assert c._rescue_starved([p], None, None, None) is False
        assert len(p["hits"]) == 1 and "rescue" not in p
        assert p["ladder_step"] == len(c._ladder_steps(p))    # 阶梯已尽
        assert c._rescue_starved([p], None, None, None) is False   # 不再发搜索

    def test_人物过滤作用于续爬命中(self, monkeypatch):
        monkeypatch.setattr(c, "search", self._fake({"备选语": 0.60}))
        seen = {}

        def fake_bc(hits, pres, person):
            seen["person"] = person
            return hits, True

        monkeypatch.setattr(c, "_by_character", fake_bc)
        p = self._p(person="须贺圭介")
        assert c._rescue_starved([p], None, None, "pres") is True
        assert seen["person"] == "须贺圭介" and p["filter_fell_back"] is True


class TestRescueAllocation:
    """生产现场回放（2026-09-02 须贺期段 4）：首选命中被锚点占死，
    分配一轮颗粒无收，续爬备选后第二轮拿到新画面。"""

    def _unit(self, start, end):
        from types import SimpleNamespace
        return SimpleNamespace(anime="番", season=1, episode=1,
                               start=start, end=end, text="台词")

    def test_首选被锚点占死_备选救回(self, monkeypatch):
        a, b = self._unit(100.0, 104.0), self._unit(200.0, 204.0)

        def search(q, vecs, units, k, season=None, episode=None):
            return {"查询语": [(0.50, a)], "备选语": [(0.60, b)]}.get(q, [])

        monkeypatch.setattr(c, "search", search)
        p = {"index": 2, "query": "查询语", "alt": "备选语", "text": "配音正文。",
             "episode": None, "person": None, "channel": "line",
             "threshold": c.NO_MATCH, "clips": [], "filter_fell_back": False,
             "duration": 5.0}
        hits, *_, step = c._ladder(p, None, None)             # rung 1 及格即停
        p["hits"], p["ladder_step"] = hits, step
        anchor = {"season": 1, "episode": 1, "start": 99.75, "span": 4.25}
        sources = {"S01E01": {"path": "x.mp4", "duration": 1000.0}}
        for _ in range(12):
            p["clips"] = []
            c._allocate([p], {2: p}, sources, "番", {2: 5.0}, pre=[anchor])
            if not c._rescue_starved([p], None, None, None):
                break
        assert p["clips"][0]["start"] == pytest.approx(199.75)   # 备选的 200s 画面
        assert p["rescue"]["rung"] == 2


class TestOverlaps:
    def test_同集时间相近算同一处画面(self):
        assert c._overlaps(mk(101, 3, 1400), [mk(100, 3, 1400)])

    def test_不同集不算重叠(self):
        assert not c._overlaps(mk(101, 3, 1400, episode=3), [mk(100, 3, 1400, episode=2)])

    def test_同集隔得远不算重叠(self):
        assert not c._overlaps(mk(200, 3, 1400), [mk(100, 3, 1400)])

    def test_按台词真实跨度判而不是排版后的时长(self):
        # 段 10 踩过：15:12 那句自然跨度 2.4s 被拉到 MIN_CLIP 再加间隔，
        # 把 6 秒后段 11 要的 15:18 也圈掉了。两句是同一场对话的连续两句，
        # 本来该各用各的镜头。所以判定用 span，不用 dur。
        a = mk(912.0, 9.0, 1400, span=2.4)     # dur 被拉长到 9s，但 span 只有 2.4s
        b = mk(918.0, 3.0, 1400, span=2.0)
        assert not c._overlaps(b, [a])


class TestOverlapsStaticEvidenceAndSeams:
    """静态微动物证跨段复用 + 锚点接缝相邻的放行（2026-09-13）。

    交付的 04-clips.json 里 SP06 被段 2/3/5 复用、SP09 被段 13/15 复用，全靠这几行。
    删掉它们的代价不是「少一条优化」：伪重叠会让整段判 `anchor_overlap` 交 05 人工，
    SP33 的 947s 巨镜头就是这么卡住的。
    """

    def test_跨段复用同一静态物证不算冲突(self):
        """段内同理——两处调用走的是同一条分支，没有段内/段外之分（见 D2 拍板）。"""
        a = mk(0.0, 6.006, 6.006, sp=True, season=None, episode=6)
        b = mk(0.0, 6.006, 6.006, sp=True, season=None, episode=6)
        assert not c._overlaps(b, [a])

    def test_超过8s的sp物证仍算冲突(self):
        """≤8s 是「单镜头微动」的**代理判据**（今天池内 19 条恰好全是 6.006006s）。
        换番时池里混进一个 12s 循环卡，豁免就会静默失效、伪重叠原样回来：
        这条断言就是那个前提的哨兵，池子变了它应该提醒你重新核对。
        """
        a = mk(0.0, 12.0, 12.0, sp=True, season=None, episode=6)
        b = mk(0.0, 12.0, 12.0, sp=True, season=None, episode=6)
        assert c._overlaps(b, [a])

    def test_显式still标的12s微动照样豁免(self):
        """D84：转图入库登记 `still`，判据先读标。12 s 微动（新默认时长）过不了 ≤8s 代理，
        没有这个标同一张图表在两段里引用就会判 anchor_overlap。"""
        a = mk(0.0, 12.0, 12.012, sp=True, season=None, episode=6, still=True)
        b = mk(0.0, 12.0, 12.012, sp=True, season=None, episode=6, still=True)
        assert not c._overlaps(b, [a])
        # still 标只在 SP 片段上生效：普通季集带了也不豁免
        assert c._overlaps(mk(0.0, 12.0, 12.012, still=True), [mk(0.0, 12.0, 12.012, still=True)])

    def test_只有一边是sp不算豁免(self):
        a = mk(0.0, 6.006, 6.006, sp=True, season=None, episode=6)
        assert c._overlaps(mk(0.0, 6.006, 6.006, season=None, episode=6), [a])

    def test_锚点接缝相邻不算冲突(self):
        """两个锚点（无检索分）之间 gap=0：b0 == a1 是接缝，不是撞车。

        留 OVERLAP_GAP 会把合法的相邻镜头拦下——SP33 的巨镜头就是这么卡死的。
        """
        a = mk(120.0, 30.0, 947.2, span=30.0)
        assert not c._overlaps(mk(150.0, 30.0, 947.2, span=30.0), [a])
        assert not c._overlaps(mk(150.3, 30.0, 947.2, span=30.0), [a])
        assert c._overlaps(mk(149.0, 30.0, 947.2, span=30.0), [a])

    def test_检索候选之间仍保留_OVERLAP_GAP(self):
        """对照：gap=0 只给「两边都无检索分」的锚点，检索候选之间照旧留 0.5s。"""
        a = mk(120.0, 30.0, 947.2, span=30.0, score=0.7)
        assert c._overlaps(mk(150.3, 30.0, 947.2, span=30.0, score=0.7), [a])


class TestTightenByEpisode:
    """同集内「下一个已分配片段的起点」收紧拉伸上限（原 run() 内联，2026-09-13 抽出）。"""

    def test_微动组不收紧limit(self):
        """段 2 的 SP06 不该被段 3 的起点卡死：两条是同一处物证被合法引用，
        相互之间没有「同一段水流」的先后关系。"""
        a = mk(0.0, 6.006, 6.006006, sp=True, season=None, episode=6)
        b = mk(6.2, 6.006, 6.006006, sp=True, season=None, episode=6)
        c._tighten_by_episode([a, b])
        assert a["limit"] == 6.006006 and b["limit"] == 6.006006
        assert "floor" not in b

    def test_接缝处不把limit压到自然跨度以下(self):
        """b 恰好接在 a 的自然跨度末尾（接缝，见 `_overlaps` 的 gap=0 规矩）时不收紧。

        收紧会把 a 的上限压到 a.end - 0.5，比 a 自己的跨度还短——
        `size()` 的 room = limit - start 于是连自然长度都填不满。
        """
        a = mk(120.0, 30.0, 947.2, span=30.0)
        b = mk(150.0, 30.0, 947.2, span=30.0)
        c._tighten_by_episode([a, b])
        assert a["limit"] == 947.2, "接缝不该把上限压到 149.5"
        assert "floor" not in b

    def test_非微动组仍收紧limit(self):
        """收回过头就没人拦「段 11 拉到撞进段 12」了（2026-07-29 实测）。"""
        a = mk(100.0, 20.0, 1400, span=20.0, score=0.7)
        b = mk(125.0, 5.0, 1400, span=5.0, score=0.7)
        c._tighten_by_episode([a, b])
        assert a["limit"] == 124.5
        assert b["floor"] == 120.5

    def test_组内混有非微动就按非微动处理(self):
        """判据看全组，不拿 cs[0] 代表全组（T9）。

        分组键是 (anime, season, episode)，而 sp 只在 season is None 时打标——
        人审手补的缺 season 片段会落进同一个样本组。用 cs[0] 当代表的话，
        「是否收紧」取决于 used 里谁先出现，是个顺序依赖的静默开关。
        """
        cs = [mk(0.0, 6.006, 6.006006, sp=True, season=None, episode=6),
              mk(300.0, 5.0, 1400, span=5.0, score=0.7, season=None, episode=6)]
        c._tighten_by_episode(cs)
        assert cs[0]["limit"] == 6.006006
        assert cs[1]["floor"] == 6.506, "非微动片段照样要拿到 floor"

    def test_组内顺序不影响结果(self):
        """把同一组倒过来放，结论必须一样（上面那条的顺序无关性实证）。"""
        a = mk(0.0, 6.006, 6.006006, sp=True, season=None, episode=6)
        b = mk(300.0, 5.0, 1400, span=5.0, score=0.7, season=None, episode=6)
        c._tighten_by_episode([b, a])
        assert b["limit"] == 1400
        assert b["floor"] == 6.506


class TestParseShots:
    def test_解析段落(self, tmp_path):
        f = tmp_path / "s.md"
        f.write_text(
            "# 标题\n\n## 段落 1\n\n配音：第一段。\n\n画面：\n  查询: 角色说了什么\n"
            "  备选: 退而求其次\n\n## 段落 2\n\n配音：第二段。\n\n画面：\n  查询: 另一句\n",
            encoding="utf-8")
        out = c.parse_shots(f)
        assert [s["index"] for s in out] == [1, 2]
        assert out[0]["text"] == "第一段。"
        assert out[0]["query"] == "角色说了什么"
        assert out[0]["alt"] == "退而求其次"
        assert out[1]["alt"] is None      # 备选留空是允许的

    def test_解析不出段落就报错不静默返回空(self, tmp_path):
        f = tmp_path / "s.md"
        f.write_text("# 只有标题没有段落\n", encoding="utf-8")
        with pytest.raises(SystemExit):
            c.parse_shots(f)


class TestCandidate:
    class U:
        def __init__(self, anime="春物", season=2, episode=2, start=100.0, end=104.0):
            self.anime, self.season, self.episode = anime, season, episode
            self.start, self.end, self.text = start, end, "某句台词"

    SRC = {"S02E02": {"path": "/x/e02.mkv", "duration": 1400.0}}

    def test_低于_NO_MATCH_不采用(self):
        assert c.candidate(0.30, self.U(), self.SRC) is None

    def test_每个片段都要过线不只是第一个(self):
        # 初版只卡 hits[0]，后面凑时长的片段照单全收——
        # 段 5 因此混进一个 0.417 的选举片段，而那段配音讲的是修学旅行。
        assert c.candidate(0.417, self.U(), self.SRC) is None

    def test_该集没登记就不许用(self):
        assert c.candidate(0.8, self.U(episode=99), self.SRC) is None

    def test_跨番命中必须挡住(self):
        # 索引目录是全局的。不挡的话，命中别的番的台词会被解析成
        # **本番的同季同集文件**，切出完全不相干的画面且不报错。
        assert c.candidate(0.9, self.U(anime="别的番"), self.SRC, anime="春物") is None
        assert c.candidate(0.9, self.U(anime="春物"), self.SRC, anime="春物") is not None

    def test_不给_anime_时不做番过滤(self):
        # 向后兼容：老调用点不传就不管，行为与从前一致
        assert c.candidate(0.9, self.U(anime="别的番"), self.SRC) is not None

    def test_截取守卫_超出片尾就放弃而不是截断(self):
        # ffmpeg 在片段超出源片末尾时静默截断且不报错，踩到就整条音画错位。
        assert c.candidate(0.9, self.U(start=1399.0, end=1400.0), self.SRC) is None


class TestParseShots:
    """分镜标注的两个新字段：`人物` 走台词通道加角色过滤，`场景` 走画面通道。

    **ADR-0003 原文写的是 `画面`，实现改成了 `场景`**——稿件里 `画面：` 已经是
    包着 `查询/备选` 的块名，同名会让人和正则都分不清哪个是哪个。
    """

    HEAD = "# 02 全稿\n\n"

    def write(self, tmp_path, body):
        p = tmp_path / "02-script.md"
        p.write_text(self.HEAD + body, encoding="utf-8")
        return p

    def test_都不写就是现状(self, tmp_path):
        f = self.write(tmp_path, "## 段落 1\n\n配音：随便一句\n\n画面：\n  查询: 找这个\n")
        s = c.parse_shots(f)[0]
        assert s["person"] is None and s["scene"] is None
        assert s["query"] == "找这个"

    def test_人物字段(self, tmp_path):
        f = self.write(tmp_path,
                       "## 段落 1\n\n配音：随便一句\n\n画面：\n  人物: 雪乃\n  查询: 找这个\n")
        s = c.parse_shots(f)[0]
        assert s["person"] == "雪乃" and s["scene"] is None

    def test_场景字段(self, tmp_path):
        f = self.write(tmp_path, "## 段落 1\n\n配音：随便一句\n\n画面：\n  场景: 夜晚的天台\n")
        s = c.parse_shots(f)[0]
        assert s["scene"] == "夜晚的天台" and s["person"] is None

    def test_两个都写当场报错(self, tmp_path):
        # **一段只走一个通道。** 台词分数和画面分数不是同一个量，
        # 并跑之后没有任何办法把它们放在一起排序——所以在入口就拦住。
        f = self.write(tmp_path,
                       "## 段落 1\n\n配音：随便一句\n\n画面：\n  人物: 雪乃\n  场景: 天台\n")
        with pytest.raises(SystemExit):
            c.parse_shots(f)

    def test_全角冒号与缩进都认(self, tmp_path):
        f = self.write(tmp_path, "## 段落 1\n\n配音：随便一句\n\n画面：\n    人物：雪乃\n")
        assert c.parse_shots(f)[0]["person"] == "雪乃"

    def test_集字段_规范形与归一化(self, tmp_path):
        f = self.write(
            tmp_path,
            "## 段落 1\n\n配音：随便一句\n\n画面：\n  查询: 找这个\n  集: S01E07\n")
        s = c.parse_shots(f)[0]
        assert s["episode"] == "S01E07"
        f = self.write(
            tmp_path,
            "## 段落 2\n\n配音：随便一句\n\n画面：\n  查询: 找这个\n  集: S1E7\n")
        s = c.parse_shots(f)[0]
        assert s["episode"] == "S01E07"          # 归一化为全库唯一规范形

    def test_集字段_不写就是现状(self, tmp_path):
        f = self.write(tmp_path, "## 段落 1\n\n配音：随便一句\n\n画面：\n  查询: 找这个\n")
        assert c.parse_shots(f)[0]["episode"] is None

    def test_集字段_中文写法当场报错(self, tmp_path):
        f = self.write(
            tmp_path,
            "## 段落 1\n\n配音：随便一句\n\n画面：\n  查询: 找这个\n  集: 第一季第七集\n")
        with pytest.raises(SystemExit, match="段落 1"):
            c.parse_shots(f)

    def test_集字段_引用核对区不误抓(self, tmp_path):
        # 引用核对区里写「S01E01 21:21」是逐字引语的自查记录，不是检索约束。
        # 按块切分后它不在任何段落块内，不能被当成该段的集号。
        f = self.write(
            tmp_path,
            "## 段落 1\n\n配音：随便一句\n\n画面：\n  查询: 找这个\n\n"
            "---\n\n引用核对：S01E01 21:21 台词逐字\n")
        assert c.parse_shots(f)[0]["episode"] is None


class TestByCharacter:
    """角色在场参与排序：**带内次级排序**（ADR-0004）。

    旧实现是布尔硬过滤，「没检出」就把镜头整段枪毙——2026-08-09 段 19 的
    S01E08 正确画面就是这么被滤掉、退回跨季的。检测的不对称（ADR-0003）
    决定了「没检出」不能当「不在场」用，所以现在：不删镜头、检出者排前、
    漏检者（在场 0）垫底；presence 只在台词分同桶内（差 ≤ PRESENCE_BAND）
    做 tie-break，差超过带子台词分绝对优先；全漏检或全不及格仍退回原顺序。
    """

    class U:
        def __init__(self, ep, start):
            self.anime, self.season, self.episode = "春物", 1, ep
            self.start, self.end, self.text = start, start + 3.0, "台词"

    class P:
        """S01E01 的 0–10 秒有雪乃（0.98），10–30 秒有雪乃（0.90）。"""

        def presence_score(self, season, episode, start, end, name):
            if episode != 1 or name != "雪乃":
                return 0.0
            if start < 10.0:
                return 0.98
            if start < 30.0:
                return 0.90
            return 0.0

    def test_检出者排前_漏检者垫底但不删(self):
        # 漏检镜头（在场 0.0）不再被枪毙——它可能是侧脸/背身，画面对题照样能用，
        # 只是排到检出者后面。这正是段 19 那种「正确画面被滤掉」的修法。
        hits = [(0.8, self.U(1, 2.0)), (0.7, self.U(1, 50.0))]
        kept, fell_back = c._by_character(hits, self.P(), "雪乃")
        assert [h[0] for h in kept] == [0.8, 0.7]   # 两个都在，顺序台词分降序
        assert [h[2] for h in kept] == [0.98, 0.0]  # 各带在场分
        assert fell_back is False

    def test_带内_在场分高者排前(self):
        # 台词分差 0.02 ≤ PRESENCE_BAND → 同一档，0.90 在场那段排到 0.98 前面
        hits = [(0.52, self.U(1, 12.0)), (0.50, self.U(1, 2.0))]
        kept, _ = c._by_character(hits, self.P(), "雪乃")
        assert [h[0] for h in kept] == [0.50, 0.52]

    def test_带外_台词分绝对优先_presence无效(self):
        # 台词分差 0.10 > PRESENCE_BAND → 分高的在前，在场分再低也拦不住。
        # presence 结构性不可能顶掉清晰的台词命中（S2：一个量能卡门槛不代表能排序）。
        hits = [(0.60, self.U(1, 12.0)), (0.50, self.U(1, 2.0))]
        kept, _ = c._by_character(hits, self.P(), "雪乃")
        assert [h[0] for h in kept] == [0.60, 0.50]

    def test_全漏检就退回全部_顺序不变(self):
        hits = [(0.8, self.U(2, 2.0)), (0.7, self.U(3, 5.0))]
        kept, fell_back = c._by_character(hits, self.P(), "雪乃")
        assert fell_back is True
        assert [h[0] for h in kept] == [0.8, 0.7]   # 原顺序，一字不改
        assert [h[2] for h in kept] == [0.0, 0.0]

    def test_留下的都不及格也退回(self):
        # 过滤后只剩不及格的命中，等于没找到——退回去看不过滤的结果里有没有能用的。
        # 不退回的话，一次漏检会让这一段直接判死。
        hits = [(0.8, self.U(2, 2.0)), (0.30, self.U(1, 2.0))]
        kept, fell_back = c._by_character(hits, self.P(), "雪乃")
        assert [h[0] for h in kept] == [0.8, 0.30] and fell_back is True

    def test_空命中不报错(self):
        kept, fell_back = c._by_character([], self.P(), "雪乃")
        assert kept == [] and fell_back is True


class TestSceneNoMatch:
    """画面通道的门槛：**按番存，缺了就当场失败。**

    这个数不是模型常数——它拿该番的反例查询在该番的镜头上量出来。
    原先放在 `config/project.json` 的全局 `visual` 块里，换一部番会静默沿用，
    而沿用不会报错，只会让整条画面通道用一个错门槛跑起来（standard.md R2）。
    """

    import json as _json

    def conf(self, tmp_path, monkeypatch, obj):
        p = tmp_path / "scenes.json"
        p.write_text(self._json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr("pipeline.vindex.SCENES", p)

    def test_读该番自己的门槛(self, tmp_path, monkeypatch):
        self.conf(tmp_path, monkeypatch,
                  {"春物": {"queries": ["a"], "negative": ["b"], "no_match": 0.31}})
        assert c.scene_no_match("春物") == 0.31

    def test_没量过就失败而不是拿默认值(self, tmp_path, monkeypatch):
        # **故意不给默认值。** 抄一个数过来不会报错，只会静默用错门槛
        self.conf(tmp_path, monkeypatch, {"春物": {"queries": ["a"], "negative": ["b"]}})
        with pytest.raises(SystemExit, match="no_match"):
            c.scene_no_match("春物")

    def test_换番时不会沿用上一部番的数(self, tmp_path, monkeypatch):
        # 这是把它从全局块挪成按番存要堵的那个洞
        self.conf(tmp_path, monkeypatch,
                  {"春物": {"queries": ["a"], "negative": ["b"], "no_match": 0.31}})
        with pytest.raises(SystemExit):
            c.scene_no_match("紫罗兰")


class TestAllocate:
    """分配主循环：段内按带内序尝试，跨段仍按台词分贪心。

    **为什么单独测这一层**：带内排序的测试在 `TestByCharacter`（函数级），
    但 2026-08-09 实测发现 pool 摊平后按台词分重新全局排序，把段内带内序
    抹掉了——端到端只有「漏检不剔除」生效，「带内决胜负」和「漏检垫底」
    都落空（稳定排序只保留严格同分序）。`_allocate` 是指针轮转，段内尝试
    顺序 = `hits` 序（已带内修正），跨段每轮只比当前候选的台词分。
    """

    class U:
        def __init__(self, start=100.0, end=104.0):
            self.anime = "春物"
            self.season, self.episode = 1, 1
            self.start, self.end, self.text = start, end, "某句台词"

    SRC = {"S01E01": {"path": "/x/e01.mkv", "duration": 1400.0}}

    def prep(self, index, hits, duration=12.0, *, channel="line"):
        return {"index": index, "hits": hits, "duration": duration,
                "channel": channel, "threshold": 0.45, "clips": []}

    def alloc(self, *preps):
        live = list(preps)
        return c._allocate(live, {p["index"]: p for p in live}, self.SRC, "春物",
                           {p["index"]: p["duration"] for p in live})

    def test_带内_presence_高者优先(self):
        # 差 0.02 ≤ PRESENCE_BAND：presence 0.98 的候选在 hits 里排前（带内修正后）。
        # 两个候选时间重叠，先试的占位、后试的被拒——所以「谁被选中」=「谁先被尝试」。
        u_hi = self.U(101.0, 103.5)          # presence 0.98
        u_lo = self.U(100.0, 102.5)          # 台词分高 0.02 但 presence 只有 0.10
        # hits 序 = 带内修正后的序：u_hi 在前（presence 决胜负），即使它台词分低 0.02
        p1 = self.prep(1, [(0.50, u_hi, 0.98), (0.52, u_lo, 0.10)], duration=6.0)
        self.alloc(p1)
        # u_hi 先被尝试 → 它占位 → u_lo 因重叠被拒
        assert len(p1["clips"]) == 1
        assert p1["clips"][0]["start"] == 100.75   # u_hi 的候选起点 (101.0 - PAD)

    def test_带外_台词分绝对优先(self):
        # 差 0.10 > PRESENCE_BAND：presence 不发言，hits 序 = 台词分序。
        u_hi = self.U(101.0, 103.5)          # presence 0.98 但分低
        u_lo = self.U(100.0, 102.5)          # 台词分高，presence 0.10
        p1 = self.prep(1, [(0.60, u_lo, 0.10), (0.50, u_hi, 0.98)], duration=6.0)
        self.alloc(p1)
        assert p1["clips"][0]["start"] == 99.75     # u_lo 的候选起点 (100.0 - PAD)

    def test_漏检候选不剔除_只是排在后面试(self):
        # 漏检（presence 0.0）不枪毙：quota 够时它也进成片，只是尝试顺序靠后。
        u1 = self.U(100.0, 102.5)
        u2 = self.U(300.0, 302.5)            # 与 u1 不重叠
        p1 = self.prep(1, [(0.52, u1, 0.98), (0.50, u2, 0.0)], duration=12.0)
        self.alloc(p1)
        assert len(p1["clips"]) == 2
        assert p1["clips"][1]["start"] == 299.75   # u2 也被分配，只是排在后面

    def test_跨段仍按台词分_presence_不进跨段比较(self):
        # 段 2 台词分 0.52 > 段 1 的 0.50，即使段 1 的 presence 高得多。
        # 两个候选同集时间重叠，互相竞争。
        uA = self.U(100.0, 104.0)
        uB = self.U(100.0, 104.0)
        p1 = self.prep(1, [(0.50, uA, 0.98)], duration=6.0)
        p2 = self.prep(2, [(0.52, uB, 0.10)], duration=6.0)
        self.alloc(p1, p2)
        assert p2["clips"] and not p1["clips"]   # 段 2 先得画面，段 1 空

    def test_尝试失败推进指针_试下一个带内候选(self):
        # u1 被别的段占了 → 指针推进，试 u2（不重叠，成功）。
        uB = self.U(100.0, 104.0)
        u1 = self.U(101.0, 103.0)
        u2 = self.U(300.0, 302.5)
        p1 = self.prep(1, [(0.50, u1, 0.98), (0.48, u2, 0.0)], duration=12.0)
        p2 = self.prep(2, [(0.55, uB, 0.10)], duration=6.0)
        self.alloc(p1, p2)
        assert p2["clips"]                       # 段 2 先得（分高）
        assert len(p1["clips"]) == 1
        assert p1["clips"][0]["start"] == 299.75 # 段 1 拿到的是 u2 不是 u1


class TestSegmentGate:
    """段级门槛用**重排前**的检出者最高分（2026-08-16 审计 2-3）。

    带内交换可以把台词分低于 NO_MATCH 的候选换到首位（0.46 与 0.42 差
    ≤ PRESENCE_BAND 且后者在场分高时交换）。旧实现 top_score 取重排后的
    hits[0]，段被误判 no_match——而及格的 0.46 明明还在候选里，分配时
    本可以用它。带内重排只许改变尝试顺序，不许改「这段找到没有」的答案。
    """

    class U:
        def __init__(self, start):
            self.anime, self.season, self.episode = "春物", 1, 1
            self.start, self.end, self.text = start, start + 3.0, "台词"

    class P:
        def indexed(self):
            return {"yukinoshita_yukino"}

        def tag_of(self, name):
            return {"雪乃": "yukinoshita_yukino"}[name]

        def presence_score(self, season, episode, start, end, name):
            # 两个候选都检出（都 >0），低分的那个在场分更高——这才是带内交换
            # 的触发条件；若高分者漏检（0.0），走的会是「检出者最高分不过线
            # → 整体退回」分支，考不到段级门槛
            return 0.9 if start > 10.0 else 0.6

    def _episode(self, tmp_path):
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "02-script.md").write_text(
            "## 段落 1\n\n配音：正文。\n\n画面：\n  查询: 查询语\n  人物: 雪乃\n",
            encoding="utf-8")
        (ep / "03-audio" / "manifest.json").write_text(
            '{"segments": [{"duration": 6.0}]}', encoding="utf-8")
        return ep

    def test_带内交换不改变段级及格判定(self, tmp_path, monkeypatch):
        import json as _json
        ep = self._episode(tmp_path)
        monkeypatch.setattr(c, "load_sources",
                            lambda a: {"S01E01": {"path": "/x.mkv", "duration": 600.0}})
        monkeypatch.setattr(c, "load_all", lambda idx, a: (None, None))
        monkeypatch.setattr(c.vindex, "load_presence", lambda a: self.P())
        monkeypatch.setattr(c, "search",
                            lambda q, vecs, units, k, season=None, episode=None: [
                                (0.46, self.U(2.0)),      # 台词分过线，在场 0.6
                                (0.42, self.U(12.0))])    # 分差 0.04 ≤ BAND、在场 0.9 → 换到首位
        dest = c.run(ep, tmp_path, "春物")
        seg = _json.loads(dest.read_text(encoding="utf-8"))["segments"][0]
        assert seg["top_score"] == 0.46       # 重排前最高分，不是交换后的 0.42
        assert seg["status"] == "ok"          # 及格候选在，不许判 no_match

    def test_检出者最高分不过线仍是no_match(self, tmp_path, monkeypatch):
        # 反向护栏：门槛用检出者最高分≠放松门槛——没人过线照样 no_match
        import json as _json
        ep = self._episode(tmp_path)
        monkeypatch.setattr(c, "load_sources",
                            lambda a: {"S01E01": {"path": "/x.mkv", "duration": 600.0}})
        monkeypatch.setattr(c, "load_all", lambda idx, a: (None, None))
        monkeypatch.setattr(c.vindex, "load_presence", lambda a: self.P())
        monkeypatch.setattr(c, "search",
                            lambda q, vecs, units, k, season=None, episode=None: [
                                (0.44, self.U(2.0)), (0.40, self.U(12.0))])
        dest = c.run(ep, tmp_path, "春物")
        seg = _json.loads(dest.read_text(encoding="utf-8"))["segments"][0]
        assert seg["status"] == "no_match"


class TestAnimeFallback:
    """config 删掉 anime.default → 显式报错，不静默跳回另一部番（审计 2-16）。"""

    def test_主入口无番名配置显式报错(self, tmp_path, monkeypatch):
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "02-script.md").write_text("## 段落 1\n\n配音：x。\n", encoding="utf-8")
        (ep / "03-audio" / "manifest.json").write_text(
            '{"segments": [{"duration": 5.0}]}', encoding="utf-8")
        monkeypatch.setattr(c.paths, "require_data", lambda *a, **k: None)
        monkeypatch.setattr(c.paths, "conf", lambda d, default=None: default)
        monkeypatch.setattr("sys.argv", ["clips", str(ep)])
        with pytest.raises(SystemExit, match="番名"):
            c.main()


class TestRefitAtomic:
    """`--refit` 先备份人审产物再原子重写（2026-08-16 审计 2-27）。

    refit 改的是 --approve 之后的文件，写一半崩溃连「人改过什么样」
    都恢复不了；备份落在 .prerefit.bak，中间态 .tmp 不许残留。
    """

    def test_refit备份且不留tmp(self, tmp_path, monkeypatch):
        import json as _json
        ep = tmp_path / "ep"
        ep.mkdir()
        (ep / "04-clips.json").write_text(_json.dumps({
            "anime": "春物", "total_duration": 6.0,
            "segments": [{"index": 1, "text": "x", "duration": 6.0, "status": "ok",
                          "clips": [{"season": 1, "episode": 1, "source": "/x.mkv",
                                     "start": 10.0, "dur": 6.0, "span": 3.0,
                                     "limit": 600.0}]}]}, ensure_ascii=False),
            encoding="utf-8")
        (ep / "03-audio").mkdir()
        (ep / "03-audio" / "manifest.json").write_text(
            '{"segments": [{"duration": 6.0}]}', encoding="utf-8")
        monkeypatch.setattr(c.paths, "require_data", lambda *a, **k: None)
        monkeypatch.setattr(c, "load_sources",
                            lambda a: {"S01E01": {"path": "/x.mkv", "duration": 600.0}})
        monkeypatch.setattr("sys.argv", ["clips", str(ep), "--refit"])
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            c.main()
        assert (ep / "04-clips.json.prerefit.bak").exists()
        assert not (ep / "04-clips.json.tmp").exists()
        data = _json.loads((ep / "04-clips.json").read_text(encoding="utf-8"))
        assert data["segments"][0]["clips"]   # 重写后的文件仍是合法 plan


class TestAnchorParse:
    """`锚点:` 字段解析（ADR-0008）。锚点是排片的确定性输入，
    写错 = 画面直接指到错误的时间码，所以格式错误一律当场报错。"""

    def test_点时间码(self):
        a = c._parse_anchor("S01E01 17:50", 1)
        assert (a["season"], a["episode"], a["t0"], a["t1"]) == (1, 1, 1070.0, None)

    def test_区间时间码(self):
        a = c._parse_anchor("S01E01 17:50-18:20", 1)
        assert (a["t0"], a["t1"]) == (1070.0, 1100.0)

    def test_剧场版三位分钟(self):
        assert c._parse_anchor("S01E01 96:08", 1)["t0"] == 5768.0

    def test_无返回None(self):
        assert c._parse_anchor("无（纯氛围过场）", 1) is None
        assert c._parse_anchor("无", 1) is None     # 理由缺失由 check_script 拦

    def test_格式坏掉当场报错(self):
        with pytest.raises(SystemExit):
            c._parse_anchor("第一集 17:50", 3)

    def test_区间终点不在起点之后报错(self):
        with pytest.raises(SystemExit):
            c._parse_anchor("S01E01 18:20-17:50", 1)

    def test_parse_shots_锚点自带集号(self, tmp_path):
        f = tmp_path / "s.md"
        f.write_text("## 段落 1\n\n配音：x。\n\n画面：\n  锚点: S01E01 17:50\n",
                     encoding="utf-8")
        out = c.parse_shots(f)
        assert out[0]["episode"] == "S01E01" and out[0]["anchor"]["t0"] == 1070.0

    def test_parse_shots_集与锚点写叉报错(self, tmp_path):
        f = tmp_path / "s.md"
        f.write_text("## 段落 1\n\n配音：x。\n\n画面：\n  集: S01E02\n  锚点: S01E01 17:50\n",
                     encoding="utf-8")
        with pytest.raises(SystemExit):
            c.parse_shots(f)

    def test_parse_shots_锚点与人物冲突报错(self, tmp_path):
        # 锚点段不检索，人物过滤器用不上——写了只会被静默忽略，宁可当场报错
        f = tmp_path / "s.md"
        f.write_text("## 段落 1\n\n配音：x。\n\n画面：\n  人物: 阳菜\n  锚点: S01E01 17:50\n",
                     encoding="utf-8")
        with pytest.raises(SystemExit):
            c.parse_shots(f)


class TestAnchorCandidate:
    """锚点 → 片段：起点吸附镜头切点，时长交给 size() 水填。"""

    TBL = {"shots": [{"i": 0, "start": 0.0, "end": 10.0, "rep": 5.0},
                     {"i": 1, "start": 10.0, "end": 25.0, "rep": 17.5},
                     {"i": 2, "start": 25.0, "end": 40.0, "rep": 32.5}]}
    SRC = {"S01E01": {"path": "/x/e01.mkv", "duration": 100.0}}

    def _run(self, raw, monkeypatch, sources=None):
        from pipeline import shots
        monkeypatch.setattr(shots, "load", lambda a, k: self.TBL)
        return c._anchor_candidate(c._parse_anchor(raw, 1),
                                   sources or self.SRC, "番")

    def test_起点吸附到含锚点的镜头切点(self, monkeypatch):
        # 00:12 落在镜头 [10,25)，起点取 10.0——不切半镜
        cand = self._run("S01E01 00:12", monkeypatch)
        assert cand["start"] == 10.0 and cand["span"] == 15.0

    def test_锚点起点舍入微小偏早时吸附到目标镜头(self, monkeypatch):
        # 00:24.98 距镜头 2 切点 25.0 仅差 0.02s，应吸附到镜头 2（25.0）而非上一镜头（10.0）
        cand = self._run("S01E01 00:24.98", monkeypatch)
        assert cand["start"] == 25.0 and cand["span"] == 15.0

    def test_区间跨镜头取到终点镜头的尾切点(self, monkeypatch):
        cand = self._run("S01E01 00:05-00:30", monkeypatch)
        assert cand["start"] == 0.0 and cand["span"] == 40.0

    def test_该集没登记返回None(self, monkeypatch):
        assert self._run("S01E09 00:12", monkeypatch) is None

    def test_锚点超出片长返回None(self, monkeypatch):
        assert self._run("S01E01 99:00", monkeypatch) is None

    def test_字段形状与_candidate_一致(self, monkeypatch):
        # 下游 _overlaps/size/render 依赖同一组字段，缺一个就是静默错
        cand = self._run("S01E01 00:12", monkeypatch)
        for k in ("season", "episode", "source", "start", "dur", "span",
                  "limit", "score", "line", "presence"):
            assert k in cand

    def test_首尾相接两镜头的锚点不算撞车(self):
        """D163 回归：锚点起点吸附切点后，相接两镜头共享的切点在
        `start+span` 重算下出 IEEE 尾差（51.84+0.92=52.760000000000005>52.76），
        锚-锚 gap=0 的「接缝不是撞车」规则被击穿——段30/段37 就是这么误判的。
        修法：锚点 cand 记录镜头真实尾 `end`，_overlaps 优先取它而不是重算。"""
        tbl = [{"i": 0, "start": 51.84, "end": 52.76, "rep": 52.0},
               {"i": 1, "start": 52.76, "end": 69.103, "rep": 60.0}]
        sources = {"S01E01": {"path": "/x/e01.mkv", "duration": 100.0}}
        cand = lambda raw: c._anchor_candidate(
            c._parse_anchor(raw, 1), sources, "番", shots_table=tbl)
        a, b = cand("S01E01 0:52"), cand("S01E01 1:05")
        assert a["start"] == 51.84 and a["end"] == 52.76, "锚点必须记录镜头真实尾"
        assert b["start"] == 52.76 and b["end"] == 69.103
        assert not c._overlaps(b, [a]), "相接两镜头共享切点是接缝，不是撞车"
        assert not c._overlaps(a, [b]), "判定与谁先谁后无关"

    def test_同一镜头里的两个锚点仍算撞车(self):
        """D163 的反面不能放歪：两锚落在同一个镜头内还是同一处画面。"""
        tbl = [{"i": 0, "start": 51.84, "end": 52.76, "rep": 52.0},
               {"i": 1, "start": 52.76, "end": 69.103, "rep": 60.0}]
        sources = {"S01E01": {"path": "/x/e01.mkv", "duration": 100.0}}
        cand = lambda raw: c._anchor_candidate(
            c._parse_anchor(raw, 1), sources, "番", shots_table=tbl)
        assert c._overlaps(cand("S01E01 0:52"), [cand("S01E01 0:52.4")])


class TestAnchorIntegration:
    """run() 级集成：预占位 → 3 轮 quota 循环 → final size → 序列化。

    mock 掉检索与镜头表，只留真实 run() 链路——审查列出的交互疑点
    （clips 重置循环、锚点跨轮存活、检索撞锚点、双锚撞车）都在这条链上。
    """

    TBL = {"shots": [{"i": 0, "start": 0.0, "end": 10.0, "rep": 5.0},
                     {"i": 1, "start": 10.0, "end": 25.0, "rep": 17.5},
                     {"i": 2, "start": 25.0, "end": 200.0, "rep": 112.5}]}
    SRC = {"S01E01": {"path": "/x/e01.mkv", "duration": 200.0}}

    class U:
        def __init__(self, start, end, text="台词"):
            self.anime, self.season, self.episode = "番", 1, 1
            self.start, self.end, self.text = start, end, text

    def _run(self, tmp_path, monkeypatch, script_text, durations, hits=()):
        import json as _json
        monkeypatch.setattr(c, "load_sources", lambda a: self.SRC)
        monkeypatch.setattr(c, "load_all", lambda d, a: (None, None))
        monkeypatch.setattr(c, "search",
                            lambda *a, **k: [(0.9, u) for u in hits])
        from pipeline import shots as sh
        monkeypatch.setattr(sh, "load", lambda a, k: self.TBL)
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "02-script.md").write_text(script_text, encoding="utf-8")
        (ep / "03-audio" / "manifest.json").write_text(_json.dumps({"segments": [
            {"index": i, "label": str(i), "text": "x", "file": f"s{i}.wav",
             "duration": d, "cer": 0.0, "attempts": 1}
            for i, d in enumerate(durations, 1)]}), encoding="utf-8")
        return _json.loads(c.run(ep, anime="番").read_text(encoding="utf-8"))

    def test_锚点段水填到配音时长且不泄漏临时字段(self, tmp_path, monkeypatch):
        data = self._run(tmp_path, monkeypatch,
                         "## 段落 1\n\n配音：一。\n\n画面：\n  锚点: S01E01 00:12\n",
                         [8.0])
        seg = data["segments"][0]
        assert seg["channel"] == "anchor" and seg["status"] == "ok"
        clip = seg["clips"][0]
        assert (clip["start"], clip["dur"]) == (10.0, 8.0)
        for k in ("limit", "span", "floor", "end"):
            assert k not in clip          # 排版临时字段不进产物（end 是 D163 加的镜头真实尾）

    def test_检索候选撞锚点被拒退到次优(self, tmp_path, monkeypatch):
        # 锚点占 [10,25)；检索首选 (11,13) 落在里面必须被拒，退到 (60,63)
        script = ("## 段落 1\n\n配音：一。\n\n画面：\n  锚点: S01E01 00:12\n\n"
                  "## 段落 2\n\n配音：二。\n\n画面：\n  查询: q\n  锚点: 无（测试）\n")
        data = self._run(tmp_path, monkeypatch, script, [8.0, 4.0],
                         hits=[self.U(11.0, 13.0), self.U(60.0, 63.0)])
        seg2 = data["segments"][1]
        assert seg2["status"] == "ok" and seg2["clips"][0]["start"] == 59.75

    def test_双锚撞车标_anchor_overlap_不静默挪(self, tmp_path, monkeypatch):
        script = ("## 段落 1\n\n配音：一。\n\n画面：\n  锚点: S01E01 00:12\n\n"
                  "## 段落 2\n\n配音：二。\n\n画面：\n  锚点: S01E01 00:14\n")
        data = self._run(tmp_path, monkeypatch, script, [8.0, 4.0])
        seg2 = data["segments"][1]
        assert seg2["status"] == "anchor_overlap" and seg2["clips"] == []

    def _run_without_index(self, tmp_path, monkeypatch, script_text, durations):
        """不替换 load_all，给一个空索引目录：企划池期（D112）的真实形态。"""
        import json as _json
        monkeypatch.setattr(c, "load_sources", lambda a: self.SRC)
        from pipeline import shots as sh
        monkeypatch.setattr(sh, "load", lambda a, k: self.TBL)
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "02-script.md").write_text(script_text, encoding="utf-8")
        (ep / "03-audio" / "manifest.json").write_text(_json.dumps({"segments": [
            {"index": i, "label": str(i), "text": "x", "file": f"s{i}.wav",
             "duration": d, "cer": 0.0, "attempts": 1}
            for i, d in enumerate(durations, 1)]}), encoding="utf-8")
        empty = tmp_path / "index"
        empty.mkdir()
        return c.run(ep, empty, anime="番")

    def test_全锚点期没有字幕索引照样排片(self, tmp_path, monkeypatch):
        script = ("## 段落 1\n\n配音：一。\n\n画面：\n  锚点: S01E01 00:12\n\n"
                  "## 段落 2\n\n配音：二。\n\n画面：\n  锚点: S01E01 01:00\n")
        import json as _json
        data = _json.loads(self._run_without_index(
            tmp_path, monkeypatch, script, [8.0, 4.0]).read_text(encoding="utf-8"))
        assert [s["status"] for s in data["segments"]] == ["ok", "ok"]

    def test_有一段要检索时没有字幕索引照旧报缺(self, tmp_path, monkeypatch):
        script = ("## 段落 1\n\n配音：一。\n\n画面：\n  锚点: S01E01 00:12\n\n"
                  "## 段落 2\n\n配音：二。\n\n画面：\n  查询: q\n  锚点: 无（测试）\n")
        with pytest.raises(SystemExit, match="没有《番》的索引"):
            self._run_without_index(tmp_path, monkeypatch, script, [8.0, 4.0])

    def test_全角波浪号当区间分隔符(self):
        a = c._parse_anchor("S01E01 17:50～18:20", 1)
        assert (a["t0"], a["t1"]) == (1070.0, 1100.0)


class TestStaleArtifactGuard:
    """台词哈希因果防线（Stale Artifact Guard）：
    修改 02-script.md 的配音台词后必须重跑 tts，否则 clips 拒绝排片，防音画错位。
    改画面锚点或注释不改台词时，哈希不变，不误伤。
    """

    def _setup_episode(self, tmp_path, script_text, with_hash=True):
        from pipeline.align import compute_script_vo_hash
        import json
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True, exist_ok=True)
        script_file = ep / "02-script.md"
        script_file.write_text(script_text, encoding="utf-8")
        manifest_data = {
            "segments": [{"index": 1, "duration": 8.0}],
        }
        if with_hash:
            manifest_data["script_vo_hash"] = compute_script_vo_hash(script_file)
        (ep / "03-audio" / "manifest.json").write_text(
            json.dumps(manifest_data), encoding="utf-8")
        return ep

    def _mock_pipeline(self, monkeypatch):
        from pipeline import shots as sh
        monkeypatch.setattr(c, "load_sources", lambda a: {"S01E01": {"path": "/x/e01.mkv", "duration": 100.0}})
        monkeypatch.setattr(c, "load_all", lambda d, a: (None, None))
        monkeypatch.setattr(sh, "load", lambda a, k: {
            "meta": {"scene_threshold": 10.0, "min_shot": 0.5},
            "shots": [{"start": 0.0, "end": 50.0, "dur": 50.0, "rep": 25.0}]})

    def test_台词哈希匹配正常排片(self, tmp_path, monkeypatch):
        script = "## 段落 1\n\n配音：这是原始台词。\n\n画面：\n  锚点: S01E01 00:12\n"
        ep = self._setup_episode(tmp_path, script, with_hash=True)
        self._mock_pipeline(monkeypatch)
        dest = c.run(ep, anime="番")
        assert dest.exists()

    def test_篡改台词未更配音抛异常拒绝执行(self, tmp_path, monkeypatch):
        script_orig = "## 段落 1\n\n配音：这是原始台词。\n\n画面：\n  锚点: S01E01 00:12\n"
        ep = self._setup_episode(tmp_path, script_orig, with_hash=True)
        # 模拟人类改了台词但没重跑 tts
        (ep / "02-script.md").write_text(
            "## 段落 1\n\n配音：这是篡改后的新台词。\n\n画面：\n  锚点: S01E01 00:12\n",
            encoding="utf-8")
        with pytest.raises(SystemExit, match="配音台词已被修改.*Hash 校验不匹配"):
            c.run(ep, anime="番")

    def test_仅修改锚点时间码哈希不变不误伤(self, tmp_path, monkeypatch):
        script_orig = "## 段落 1\n\n配音：这是原始台词。\n\n画面：\n  锚点: S01E01 00:12\n"
        ep = self._setup_episode(tmp_path, script_orig, with_hash=True)
        # 仅改锚点时间码，台词未动
        (ep / "02-script.md").write_text(
            "## 段落 1\n\n配音：这是原始台词。\n\n画面：\n  锚点: S01E01 00:20\n",
            encoding="utf-8")
        self._mock_pipeline(monkeypatch)
        dest = c.run(ep, anime="番")
        assert dest.exists()

    def test_传入force参数可跳过因果校验(self, tmp_path, monkeypatch):
        script_orig = "## 段落 1\n\n配音：这是原始台词。\n\n画面：\n  锚点: S01E01 00:12\n"
        ep = self._setup_episode(tmp_path, script_orig, with_hash=True)
        (ep / "02-script.md").write_text(
            "## 段落 1\n\n配音：篡改了台词。\n\n画面：\n  锚点: S01E01 00:12\n",
            encoding="utf-8")
        self._mock_pipeline(monkeypatch)
        dest = c.run(ep, anime="番", force=True)
        assert dest.exists()



class TestEpScopePool:
    """`集: SPxx`（特典池）的作用域：池就是检索空间，没有「季」这一层。

    v2 之前这条路径根本走不到（SP 素材严禁写查询/场景，只许锚点直通），
    所以旧代码 `re.fullmatch(r"S\\d+E\\d+")` 返回 None 后直接 `.group(1)` 的
    AttributeError 一直没被人踩到——而 `check_script._norm_ep` 早就放行 SP 集号。
    2026-09-11 裁决把池升为 M2b 的主服务对象，这条路就成了主路。
    """

    def test_池集键返回全空间与_scope_2(self):
        assert c._parse_ep_scope("SP05") == ([(None, None)], 2)
        assert c._parse_ep_scope("SP17") == ([(None, None)], 2)

    def test_番剧集键仍是三级作用域(self):
        assert c._parse_ep_scope("S01E05") == ([(1, 5), (1, None), (None, None)], 0)

    def test_没写集字段与写池集键等价(self):
        # 池只有一级，所以「写了 SP05」与「不写」的检索空间相同
        assert c._parse_ep_scope("SP05") == c._parse_ep_scope(None)

    def test_认不出的集号显式失败而不是_AttributeError(self):
        for bad in ("OVA", "第五集", "S1", "SP", "01", "sp05x"):
            with pytest.raises(SystemExit, match="SxxEyy"):
                c._parse_ep_scope(bad)


def _setup_episode_with_patch(tmp_path, script, seg_durations, patch_units=None, patch_floor=0.60):
    ep = tmp_path / "ep"
    ep.mkdir(parents=True, exist_ok=True)
    (ep / "02-script.md").write_text(script, encoding="utf-8")
    audio_dir = ep / "03-audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    (audio_dir / "manifest.json").write_text(
        json.dumps({"segments": [{"index": i + 1, "duration": d} for i, d in enumerate(seg_durations)]}),
        encoding="utf-8"
    )
    if patch_units is not None:
        patch_dir = ep / "04-patch"
        shots_dir = patch_dir / "shots"
        vindex_dir = patch_dir / "vindex"
        for d in (shots_dir, vindex_dir):
            d.mkdir(parents=True, exist_ok=True)
        pool_name = "test-patch"
        assets = {}
        for u in patch_units:
            key = f"SP{u.episode:02d}"
            assets[key] = {"path": f"/tmp/{key}.mp4", "duration": 100.0, "size": 100, "mtime": 100.0, "fps": 24.0}
            sh = [{"i": 0, "start": u.start, "end": u.end, "rep": (u.start + u.end) / 2}]
            (shots_dir / f"{pool_name}_{key}.json").write_text(
                json.dumps({"meta": {"duration": 100.0}, "shots": sh}), encoding="utf-8"
            )
            (vindex_dir / f"{pool_name}_{key}.scene.json").write_text(
                json.dumps({"shots": sh}), encoding="utf-8"
            )
            np.save(vindex_dir / f"{pool_name}_{key}.scene.npy", np.ones((len(sh), vindex.EMBED_DIM), dtype=np.float32))

        (patch_dir / "pool.json").write_text(json.dumps({
            "pool": pool_name,
            "floor": patch_floor,
            "no_match": patch_floor,
            "calibrated": False,
            "assets": assets
        }), encoding="utf-8")
    return ep


class TestRescueA:
    """Spec §4.4：rescue-A 真实端到端测试（驱动 c.run）。"""

    def test_检索失败段被补丁池命中救起(self, tmp_path, monkeypatch):
        class DummyUnit:
            def __init__(self, anime, ep, start):
                self.anime = anime
                self.season = None if anime == "test-patch" else 1
                self.episode = ep
                self.start = start
                self.end = start + 5.0
                self.text = f"镜头 {ep} {start}"

        u_main = DummyUnit("主番", 1, 0.0)
        u_patch_1 = DummyUnit("test-patch", 1, 5.0)   # start 5.0
        u_patch_2 = DummyUnit("test-patch", 1, 10.0)  # start 10.0 (同分比 start 较小先出)

        script = (
            "## 段落 1\n\n配音：难命中的查询。\n\n画面：\n  查询: 失败词\n\n"
            "## 段落 2\n\n配音：及格的台词段。\n\n画面：\n  查询: 成功词\n"
        )
        ep = _setup_episode_with_patch(tmp_path, script, [5.0, 5.0], patch_units=[u_patch_1, u_patch_2])

        monkeypatch.setattr(c, "load_sources", lambda a: {"S01E01": {"path": "/main.mp4", "duration": 100.0}})
        monkeypatch.setattr(c, "load_all", lambda idx, a: (None, None))
        monkeypatch.setattr(c, "search", lambda q, vecs, units, k, **kw: [(0.75, u_main)] if "成功词" in q else [])
        monkeypatch.setattr(vindex, "search_scene", lambda q, vecs, units, k: [
            (0.80, u_patch_2), (0.80, u_patch_1)
        ])

        dest = c.run(ep, anime="主番")
        assert dest.exists()

        data = json.loads(dest.read_text(encoding="utf-8"))
        segs = data["segments"]

        # 段 1 被 rescue-A 救起
        assert segs[0]["channel"] == "scene"
        assert segs[0]["via"] == "patch-rescue"
        assert segs[0]["status"] == "ok"
        assert segs[0]["threshold"] == 0.60
        assert segs[0]["top_score"] == 0.80
        assert segs[0]["used_query"] == "失败词"
        # 验证 tiebreak：start 较小的 u_patch_1 (5.0, 减去 PAD 0.25 后为 4.75) 成为首选
        assert segs[0]["clips"][0]["anime"] == "test-patch"
        assert segs[0]["clips"][0]["start"] == 4.75

        # 段 2 是主池成功段，逐字节未变且不带 via="patch-rescue"
        assert segs[1]["channel"] == "line"
        assert "via" not in segs[1]
        assert segs[1]["clips"][0]["anime"] == "主番"


class TestCandidateSP:
    """Spec §4.4：candidate() 支持 SP 特典集键（shots._key 处理 season=None）。"""

    def test_sp_key_formatted_with_shots_key(self):
        class DummyUnit:
            anime = "patch-pool"
            season = None
            episode = 3
            start = 1.0
            end = 6.0
            text = "特典画面"

        u = DummyUnit()
        sources = {("patch-pool", "SP03"): {"path": "/path/sp03.mp4", "duration": 30.0}}
        cand = c.candidate(0.85, u, sources, anime="patch-pool", floor=0.60)
        assert cand is not None
        assert cand["anime"] == "patch-pool"
        assert cand["season"] is None
        assert cand["episode"] == 3
        assert cand["start"] == 0.75  # 1.0 - PAD(0.25)
        assert cand["dur"] == 5.25


class TestRescueBShort:
    """Spec §4.4 & R1 定案：rescue-B short 段真实端到端测试（驱动 c.run）。"""

    def test_short段老clips逐字节保留且补丁片段接在尾部且同形(self, tmp_path, monkeypatch):
        class DummyUnit:
            def __init__(self, anime, ep, start, end):
                self.anime = anime
                self.season = None if anime == "test-patch" else 1
                self.episode = ep
                self.start = start
                self.end = end
                self.text = f"镜头 {ep}"

        # 主池只能提供 3s 片段 (start=0.0, end=3.0, source=3.0) 无法向前后拉伸
        u_main = DummyUnit("主番", 1, 0.0, 3.0)
        # 补丁池提供足量片段
        u_patch = DummyUnit("test-patch", 1, 0.0, 10.0)

        script = "## 段落 1\n\n配音：需要八秒的段落。\n\n画面：\n  查询: 主池短查询\n"
        ep = _setup_episode_with_patch(tmp_path, script, [8.0], patch_units=[u_patch])

        monkeypatch.setattr(c, "load_sources", lambda a: {"S01E01": {"path": "/main.mp4", "duration": 3.0}})
        monkeypatch.setattr(c, "load_all", lambda idx, a: (None, None))
        monkeypatch.setattr(c, "search", lambda q, vecs, units, k, **kw: [(0.75, u_main)])
        monkeypatch.setattr(vindex, "search_scene", lambda q, vecs, units, k: [(0.85, u_patch)])

        dest = c.run(ep, anime="主番")
        assert dest.exists()

        data = json.loads(dest.read_text(encoding="utf-8"))
        seg = data["segments"][0]
        assert seg["status"] == "ok"
        assert seg["via"] == "patch-rescue"
        assert len(seg["clips"]) == 2

        # 断言老 clip 仍然是主池生成的片段，逐字节未变
        old_clip = seg["clips"][0]
        assert old_clip["anime"] == "主番"
        assert old_clip["start"] == 0.0
        assert old_clip["dur"] == 3.0

        # 断言新补丁 clip 接在尾部
        new_clip = seg["clips"][1]
        assert new_clip["anime"] == "test-patch"
        assert new_clip["dur"] == 5.0    # 补足 8.0 - 3.0 = 5.0
        assert old_clip["dur"] + new_clip["dur"] == 8.0

        # 断言新 clip 的 limit/span/floor 必须已 pop，与老 clip 保持同形契约！
        assert "limit" not in new_clip
        assert "span" not in new_clip
        assert "floor" not in new_clip

    def test_锚点short段不被补丁补尾(self, tmp_path, monkeypatch):
        class DummyUnit:
            def __init__(self, anime, ep, start, end):
                self.anime = anime
                self.season = None if anime == "test-patch" else 1
                self.episode = ep
                self.start = start
                self.end = end
                self.text = "镜头"

        u_patch = DummyUnit("test-patch", 1, 0.0, 10.0)
        # 锚点段要求 20s，但素材只有 5s（差 15s 超出 EXTEND_MAX 8s，无法定格）
        script = "## 段落 1\n\n配音：锚点段落。\n\n画面：\n  锚点: S01E01 00:00\n"
        ep = _setup_episode_with_patch(tmp_path, script, [20.0], patch_units=[u_patch])

        monkeypatch.setattr(c, "load_sources", lambda a: {"S01E01": {"path": "/main.mp4", "duration": 5.0}})
        monkeypatch.setattr(c, "load_all", lambda idx, a: (None, None))
        monkeypatch.setattr(c._shots_mod, "load", lambda a, k, **kw: {
            "shots": [{"i": 0, "start": 0.0, "end": 5.0}]
        })
        monkeypatch.setattr(vindex, "search_scene", lambda q, vecs, units, k: [(0.85, u_patch)])

        dest = c.run(ep, anime="主番")
        data = json.loads(dest.read_text(encoding="utf-8"))
        seg = data["segments"][0]
        # 锚点 short 保持 short，绝不自动接补丁
        assert seg["status"] == "short"
        assert len(seg["clips"]) == 1
        assert seg["clips"][0]["anime"] == "主番"

    def test_residual小于MIN_CLIP时不追加保持short(self, tmp_path, monkeypatch):
        class DummyUnit:
            def __init__(self, anime, ep, start, end):
                self.anime = anime
                self.season = None if anime == "test-patch" else 1
                self.episode = ep
                self.start = start
                self.end = end
                self.text = "镜头"

        # 主池能提供 4.5s (start=0.0, end=4.5, dur=4.5)，总需求 6.0s，residual = 1.5s < MIN_CLIP(2.5s)
        u_main = DummyUnit("主番", 1, 0.0, 4.5)
        u_patch = DummyUnit("test-patch", 1, 0.0, 10.0)

        script = "## 段落 1\n\n配音：微缺口段落。\n\n画面：\n  查询: 主池微缺查询\n"
        ep = _setup_episode_with_patch(tmp_path, script, [6.0], patch_units=[u_patch])

        monkeypatch.setattr(c, "load_sources", lambda a: {"S01E01": {"path": "/main.mp4", "duration": 4.5}})
        monkeypatch.setattr(c, "load_all", lambda idx, a: (None, None))
        monkeypatch.setattr(c, "search", lambda q, vecs, units, k, **kw: [(0.75, u_main)])
        monkeypatch.setattr(vindex, "search_scene", lambda q, vecs, units, k: [(0.85, u_patch)])

        dest = c.run(ep, anime="主番")
        data = json.loads(dest.read_text(encoding="utf-8"))
        seg = data["segments"][0]
        # 缺口小于 2.5s，闪帧不如保持 short 交人
        assert seg["status"] == "short"
        assert len(seg["clips"]) == 1


class TestRescueBStarved:
    """Spec §4.4 & P0-1 修复：rescue-B starved 段重分配与 _tighten_by_episode 键前提。"""

    def test_starved段救起且同集多片段不抛KeyError(self, tmp_path, monkeypatch):
        class DummyUnit:
            def __init__(self, anime, ep, start, end):
                self.anime = anime
                self.season = None if anime == "test-patch" else 1
                self.episode = ep
                self.start = start
                self.end = end
                self.text = f"镜头 {ep} {start}"

        # 段 1 与段 2 都看得见同一批候选，但段 1 分更高 → 段 1 把它们全占完
        # 段 1 拿到 2 个片段并过 size()（复现 P0-1 的前置：used 里是同集、已 size 过的片段）
        u_m1 = DummyUnit("主番", 1, 0.0, 5.0)
        u_m2 = DummyUnit("主番", 1, 10.0, 15.0)
        # 补丁池提供救援
        u_patch = DummyUnit("test-patch", 1, 0.0, 5.0)

        script = (
            "## 段落 1\n\n配音：段落一多片段。\n\n画面：\n  查询: 主池强查询\n\n"
            "## 段落 2\n\n配音：段落二饿死。\n\n画面：\n  查询: 主池弱查询\n"
        )
        ep = _setup_episode_with_patch(tmp_path, script, [10.0, 5.0], patch_units=[u_patch])

        monkeypatch.setattr(c, "load_sources", lambda a: {"S01E01": {"path": "/main.mp4", "duration": 100.0}})
        monkeypatch.setattr(c, "load_all", lambda idx, a: (None, None))
        # 段 1 高分抢走两个；段 2 也及格（0.50/0.49 > 0.45）但抢不到任何片段 → no_source
        monkeypatch.setattr(c, "search", lambda q, vecs, units, k, **kw: (
            [(0.80, u_m1), (0.75, u_m2)] if "强查询" in q
            else [(0.50, u_m1), (0.49, u_m2)]
        ))
        monkeypatch.setattr(vindex, "search_scene", lambda q, vecs, units, k: [(0.85, u_patch)])

        # 验证 c.run 绝不崩 KeyError: 'limit'
        dest = c.run(ep, anime="主番")
        assert dest.exists()

        data = json.loads(dest.read_text(encoding="utf-8"))
        segs = data["segments"]
        assert segs[0]["status"] == "ok"
        assert len(segs[0]["clips"]) == 2

        # 段 2 原本是真 no_source（hit 及格但全被占），由 rescue-B 救起
        assert segs[1]["status"] == "ok"
        assert segs[1]["via"] == "patch-rescue"
        assert segs[1]["clips"][0]["anime"] == "test-patch"


class TestShortSafeLimitNextClip:
    """Spec §4.4 P1-1 修复：short 补尾 room 必须受同素材下一个已分配片段约束。"""

    def test_short补尾不越过同素材下一个已占片段(self, tmp_path, monkeypatch):
        class DummyUnit:
            def __init__(self, anime, ep, start, end):
                self.anime = anime
                self.season = None if anime == "test-patch" else 1
                self.episode = ep
                self.start = start
                self.end = end
                self.text = "镜头"

        # 补丁池有 SP01 素材，总长 100s
        # 镜头 A: [9.8, 12.8) (span=3.0)
        # 镜头 B: [30.0, 38.0) (span=8.0)
        u_patch_a = DummyUnit("test-patch", 1, 9.8, 12.8)
        u_patch_b = DummyUnit("test-patch", 1, 30.0, 38.0)

        # 段 1 先锁定了镜头 B [30.0, 38.0)
        # 段 2 需要 25.0s，主池只有 3s (short)，命中镜头 A [9.8, 12.8)
        script = (
            "## 段落 1\n\n配音：占用后半段。\n\n画面：\n  锚点: test-patch SP01 00:30\n\n"
            "## 段落 2\n\n配音：长段落补尾。\n\n画面：\n  查询: 段落二\n"
        )
        ep = _setup_episode_with_patch(tmp_path, script, [8.0, 25.0], patch_units=[u_patch_a, u_patch_b])

        # 主池短片段
        u_main = DummyUnit("主番", 1, 0.0, 3.0)
        monkeypatch.setattr(c, "load_sources", lambda a: {"S01E01": {"path": "/main.mp4", "duration": 3.0}})
        monkeypatch.setattr(c, "load_all", lambda idx, a: (None, None))
        monkeypatch.setattr(c, "search", lambda q, vecs, units, k, **kw: [(0.70, u_main)])
        monkeypatch.setattr(vindex, "search_scene", lambda q, vecs, units, k: [(0.85, u_patch_a)])

        dest = c.run(ep, anime="主番")
        assert dest.exists()

        data = json.loads(dest.read_text(encoding="utf-8"))
        segs = data["segments"]

        clip_seg1 = segs[0]["clips"][0]
        assert clip_seg1["start"] == 30.0
        assert clip_seg1["dur"] == 8.0

        # 段 2 补尾片段：起点 9.8 - 0.25 = 9.55。
        # 下一片段起点是 30.0，safe_limit 为 30.0 - 0.05 = 29.95。
        # append_dur 必须被夹在 29.95 - 9.55 = 20.4s 之内，绝不可放到 25s 导致进入 [30.0, 38.0)！
        patch_clip = segs[1]["clips"][1]
        assert patch_clip["start"] + patch_clip["dur"] <= 30.0 - c.OVERLAP_GAP


class TestHandEditedDiffGuard:
    """Spec §4.2 R1-r8 & B1-r9：手改时间码保护闸端到端测试（驱动 c.run）。"""

    def test_手改非补丁段被拦截且报错归因双成因(self, tmp_path, monkeypatch):
        class DummyUnit:
            def __init__(self, anime, ep, start, end):
                self.anime = anime
                self.season = 1
                self.episode = ep
                self.start = start
                self.end = end
                self.text = "镜头"

        u = DummyUnit("主番", 1, 0.0, 10.0)
        script = "## 段落 1\n\n配音：正常台词。\n\n画面：\n  查询: 正常查询\n"
        ep = _setup_episode_with_patch(tmp_path, script, [5.0])

        monkeypatch.setattr(c, "load_sources", lambda a: {"S01E01": {"path": "/main.mp4", "duration": 100.0}})
        monkeypatch.setattr(c, "load_all", lambda idx, a: (None, None))
        monkeypatch.setattr(c, "search", lambda q, vecs, units, k, **kw: [(0.75, u)])

        # 第一次运行：产出合法的 04-clips.json
        dest = c.run(ep, anime="主番")
        assert dest.exists()

        # 人手改 04-clips.json（改动 start 码）
        clips_data = json.loads(dest.read_text(encoding="utf-8"))
        clips_data["segments"][0]["clips"][0]["start"] = 20.0
        dest.write_text(json.dumps(clips_data, ensure_ascii=False), encoding="utf-8")

        # 第二次运行：未传 force，必须被手改检测闸拦截！
        with pytest.raises(SystemExit) as exc:
            c.run(ep, anime="主番")
        msg = str(exc.value)
        assert "FAIL 检测到段落产物变化（段1）" in msg
        assert "可能来自手改 04-clips.json 或稿件改动" in msg

        # 传 force=True，跳过拦截
        dest_forced = c.run(ep, anime="主番", force=True)
        assert dest_forced.exists()

    def test_旧文件损坏时WARN且不裸崩(self, tmp_path, monkeypatch, capsys):
        script = "## 段落 1\n\n配音：正常台词。\n\n画面：\n  查询: 正常查询\n"
        ep = _setup_episode_with_patch(tmp_path, script, [5.0])
        # 预置损坏的 JSON
        (ep / "04-clips.json").write_text("{corrupted json", encoding="utf-8")

        class DummyUnit:
            anime = "主番"
            season = 1
            episode = 1
            start = 0.0
            end = 10.0
            text = "镜头"

        monkeypatch.setattr(c, "load_sources", lambda a: {"S01E01": {"path": "/main.mp4", "duration": 100.0}})
        monkeypatch.setattr(c, "load_all", lambda idx, a: (None, None))
        monkeypatch.setattr(c, "search", lambda q, vecs, units, k, **kw: [(0.75, DummyUnit())])

        dest = c.run(ep, anime="主番")
        assert dest.exists()
        err = capsys.readouterr().err
        assert "旧 04-clips.json 不可读，无法 diff，手改检测跳过" in err


class TestPoolsAssemblySkipsPatch:
    """Spec §4.4 R2 & N4：pools 组装跳过补丁池，杜绝 load_sources_multi 崩溃。"""

    def test_锚点指向补丁池不进入pools列表(self, tmp_path, monkeypatch):
        ep = tmp_path / "ep"
        ep.mkdir()
        script = ep / "02-script.md"
        script.write_text(
            "## 段落 1\n\n配音：补丁测试。\n\n画面：\n  锚点: my-ep-patch SP01 00:05\n",
            encoding="utf-8"
        )
        manifest_dir = ep / "03-audio"
        manifest_dir.mkdir()
        (manifest_dir / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "duration": 5.0}]}),
            encoding="utf-8"
        )

        patch_dir = ep / "04-patch"
        patch_dir.mkdir()
        (patch_dir / "pool.json").write_text(
            json.dumps({
                "pool": "my-ep-patch",
                "floor": 0.60,
                "assets": {"SP01": {"path": "/tmp/a.mp4", "duration": 10.0}}
            }),
            encoding="utf-8"
        )

        mock_patch = {
            "pool": "my-ep-patch",
            "floor": 0.60,
            "sources": {("my-ep-patch", "SP01"): {"path": "/tmp/a.mp4", "duration": 10.0}},
            "shots": {1: [{"i": 0, "start": 0.0, "end": 10.0}]},
            "vecs": np.zeros((1, vindex.EMBED_DIM), dtype=np.float32),
            "units": [vindex.Shot("my-ep-patch", None, 1, 0.0, 10.0, "text")],
            "pool_meta": {}
        }
        monkeypatch.setattr(ingest_patch, "load_pool", lambda p: mock_patch)

        pools_called = []
        def fake_load_multi(pools):
            pools_called.extend(pools)
            return {"S01E01": {"path": "main.mp4", "duration": 100.0}}

        monkeypatch.setattr(c, "load_sources_multi", fake_load_multi)
        monkeypatch.setattr(c, "load_sources", lambda anime: {"S01E01": {"path": "main.mp4", "duration": 100.0}})
        monkeypatch.setattr(c, "load_all", lambda d, a: (np.zeros((0, 1024)), []))

        dest = c.run(ep, anime="主番")
        assert dest.exists()
        assert "my-ep-patch" not in pools_called, "补丁池绝不可进入 load_sources_multi 的 pools 参数"
        data = json.loads(dest.read_text(encoding="utf-8"))
        assert len(data["segments"]) == 1
        seg = data["segments"][0]
        assert seg["status"] == "ok"
        assert seg["clips"][0]["anime"] == "my-ep-patch"



class TestAnchorOnlyPatchPool:
    """D84 PR-C：只登记未打标的补丁资产（`ingest_patch --anchor-only`）能被锚点引用，救援检索如实跳过。"""

    def test_未打标补丁资产走锚点_并提示救援不可用(self, tmp_path, monkeypatch, capsys):
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "02-script.md").write_text(
            "## 段落 1\n\n配音：一公斤矿泉水压在胸口。\n\n画面：\n  锚点: ep-patch SP01 00:00\n\n"
            "## 段落 2\n\n配音：难命中的查询。\n\n画面：\n  查询: 失败词\n",
            encoding="utf-8")
        (ep / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "duration": 9.0}, {"index": 2, "duration": 5.0}]}),
            encoding="utf-8")
        patch = ep / "04-patch"
        (patch / "shots").mkdir(parents=True)
        (patch / "vindex").mkdir()
        asset = ep / "patch_assets" / "chart-still.mp4"
        asset.parent.mkdir()
        asset.write_bytes(b"x")
        (patch / "pool.json").write_text(json.dumps({"pool": "ep-patch", "no_match_source": "anchor-only",
            "assets": {"SP01": {"path": str(asset), "duration": 12.0, "size": 1,
                                "mtime": asset.stat().st_mtime, "fps": 23.976, "indexed": False}}}),
            encoding="utf-8")
        (patch / "shots" / "ep-patch_SP01.json").write_text(
            json.dumps({"shots": [{"i": 0, "start": 0.0, "end": 12.0, "rep": 6.0}]}), encoding="utf-8")

        def no_search(*a, **kw):
            raise AssertionError("补丁池没有已打标镜头时不该跑救援检索")
        monkeypatch.setattr(c.vindex, "search_scene", no_search)
        monkeypatch.setattr(c, "load_sources", lambda anime: {"S01E01": {"path": "main.mp4", "duration": 100.0}})
        monkeypatch.setattr(c, "load_all", lambda d, a: (None, None))
        monkeypatch.setattr(c, "search", lambda q, vecs, units, k, **kw: [])

        data = json.loads(c.run(ep, anime="主番").read_text(encoding="utf-8"))
        assert data["segments"][1]["status"] == "no_match"   # 检索段照旧落空交人，不当成救过了
        seg = data["segments"][0]
        assert seg["status"] == "ok" and seg["clips"][0]["anime"] == "ep-patch"
        assert round(sum(x["dur"] for x in seg["clips"]), 3) == 9.0
        err = capsys.readouterr().err
        assert "1 个资产只登记未打标" in err and "救援检索不可用" in err


def test_main_坏段时把期目录交给_scout_probe(tmp_path, monkeypatch, capsys):
    """clips.main 摘要里的 scout 提示写成了 `scout.probe(episode)`，main 里没有这个名字，
    NameError 被外面的 `except Exception: pass` 吞掉——有坏段时「/scout 派工单」提示一次都没打出来过。
    变异：改回 `scout.probe(episode)` → 本条红。"""
    from pipeline import scout
    ep = tmp_path / "ep"
    ep.mkdir()
    dest = ep / "04-clips.json"
    dest.write_text(json.dumps({
        "anime": "番", "total_duration": 5.0,
        "segments": [{"index": 1, "duration": 5.0, "status": "no_match", "channel": "scene",
                      "top_score": 0.1, "clips": [{"season": 1, "episode": 1}]}],
    }), encoding="utf-8")
    seen = []
    monkeypatch.setattr(sys, "argv", ["clips", str(ep)])
    monkeypatch.setattr(c.paths, "require_data", lambda *a, **k: None)
    monkeypatch.setattr(c, "run", lambda *a, **k: dest)
    monkeypatch.setattr(scout, "probe", lambda p: (seen.append(p), {"patchable": True})[1])
    c.main()
    assert seen == [ep]
    assert "/scout" in capsys.readouterr().out


def test_SP100锚点端到端排出_D127(tmp_path, monkeypatch, capsys):
    """D127：池里第 100 件素材（SP100）写进锚点能排出来，不被当成 SP10 + 多余字符。"""
    ep = tmp_path / "ep"
    (ep / "03-audio").mkdir(parents=True)
    (ep / "02-script.md").write_text(
        "## 段落 1\n\n配音：第一百件素材。\n\n画面：\n  锚点: ep-patch SP100 00:02-00:08\n", encoding="utf-8")
    (ep / "03-audio" / "manifest.json").write_text(
        json.dumps({"segments": [{"index": 1, "duration": 6.0}]}), encoding="utf-8")
    patch = ep / "04-patch"
    (patch / "shots").mkdir(parents=True)
    (patch / "vindex").mkdir()
    assets = {}
    for key in ("SP10", "SP100"):
        f = ep / "patch_assets" / f"{key}.mp4"
        f.parent.mkdir(exist_ok=True)
        f.write_bytes(b"x")
        assets[key] = {"path": str(f), "duration": 12.0, "size": 1, "mtime": f.stat().st_mtime,
                       "fps": 23.976, "indexed": False}
        (patch / "shots" / f"ep-patch_{key}.json").write_text(
            json.dumps({"shots": [{"i": 0, "start": 0.0, "end": 12.0, "rep": 6.0}]}), encoding="utf-8")
    (patch / "pool.json").write_text(json.dumps({"pool": "ep-patch", "no_match_source": "anchor-only",
                                                 "assets": assets}), encoding="utf-8")
    monkeypatch.setattr(c, "load_sources", lambda anime: {"S01E01": {"path": "main.mp4", "duration": 100.0}})
    monkeypatch.setattr(c, "load_all", lambda d, a: (None, None))

    seg = json.loads(c.run(ep, anime="主番").read_text(encoding="utf-8"))["segments"][0]
    assert seg["status"] == "ok"
    assert {x["anime"] for x in seg["clips"]} == {"ep-patch"}
    assert {x["episode"] for x in seg["clips"]} == {100}, "指到 SP10 就是前缀被吃了"


def test_parse_shots_原声段与缩进角标头衔不串进段落(tmp_path):
    """M2：段落后的 `## 原声段` 截断在块边界外，且 `锚点:` 下的缩进 `角标:`/`头衔:` 不被续行吞噬。"""
    sc = tmp_path / "02-script.md"
    sc.write_text(
        "## 段落 1\n\n"
        "配音：第一段。\n\n"
        "画面：\n"
        "  锚点: S01E01 01:00\n"
        "  角标: 资料画面：BBC 1969\n"
        "  头衔: 罗伯特·奥本海默 | 理论物理学家\n\n"
        "## 原声段 C1 · 采访\n\n"
        "来源: `S01E01` 02:00.00-02:12.00\n"
        "画面: S01E01 03:00.00\n"
        "角标: 资料画面：NBC 1965\n\n"
        "## 段落 2\n\n"
        "配音：第二段。\n\n"
        "画面：\n"
        "  查询: 关键对白\n",
        encoding="utf-8",
    )
    shots = c.parse_shots(sc, animes=["奥本海默"])
    assert len(shots) == 2
    assert shots[0]["anchor"]["raw"] == "S01E01 01:00"
    assert shots[1]["query"] == "关键对白"


def test_clips_单池与多池配置producer为none时写人物查询当场硬失败(tmp_path, monkeypatch):
    """M3：池配置 presence_producer=none 时，稿件写 `人物:` 绝不静默返回空集伪装成漏检。"""
    monkeypatch.setattr(c.paths, "CONFIG", tmp_path / "cfg")
    monkeypatch.setattr(c.paths, "_CONF", None)
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "project.json").write_text(json.dumps({
        "visual": {"presence_producer_by_pool": {"纪录片A": "none", "纪录片B": "none"}}
    }), encoding="utf-8")

    # 1. 单池
    ep1 = tmp_path / "ep1"
    (ep1 / "03-audio").mkdir(parents=True)
    (ep1 / "02-script.md").write_text(
        "## 段落 1\n\n配音：测试。\n\n画面：\n  查询: 关键对白\n  人物: 某人\n", encoding="utf-8"
    )
    (ep1 / "03-audio" / "manifest.json").write_text('{"segments": [{"duration": 5.0}]}', encoding="utf-8")
    monkeypatch.setattr(c, "load_sources", lambda a: {"S01E01": {"path": "/x.mkv", "duration": 100.0}})
    monkeypatch.setattr(c, "load_all", lambda idx, a: (None, None))
    monkeypatch.setattr(c._subindex_mod, "_resolve_load_model", lambda a, m: c._subindex_mod.MODEL_NAME)
    monkeypatch.setattr(c._subindex_mod, "no_match_threshold", lambda a, model_name=None: 0.45)

    with pytest.raises(SystemExit) as exc1:
        c.run(ep1, tmp_path, "纪录片A")
    msg1 = str(exc1.value)
    assert "不启用通道 1" in msg1 and "锚点:" in msg1 and "查询:" in msg1 and "场景:" in msg1

    # 2. 多池全为 none：不得被 except SystemExit 吞掉退回漏检
    ep2 = tmp_path / "ep2"
    (ep2 / "03-audio").mkdir(parents=True)
    (ep2 / "01-topic.md").write_text("番: 纪录片A、纪录片B\n", encoding="utf-8")
    (ep2 / "02-script.md").write_text(
        "## 段落 1\n\n配音：测试。\n\n画面：\n  查询: 关键对白\n  人物: 某人\n", encoding="utf-8"
    )
    (ep2 / "03-audio" / "manifest.json").write_text('{"segments": [{"duration": 5.0}]}', encoding="utf-8")
    monkeypatch.setattr(c, "load_sources_multi", lambda ps: {("纪录片A", "S01E01"): {"path": "/x.mkv", "duration": 100.0}})
    with pytest.raises(SystemExit) as exc2:
        c.run(ep2, tmp_path)
    msg2 = str(exc2.value)
    assert "不启用通道 1" in msg2 and "锚点:" in msg2 and "查询:" in msg2 and "场景:" in msg2


def test_candidate_propagates_sp_and_still_for_scene_channel():
    """场景通道命中企划池静图 SP（season=None 且 sources 带 still: true）时必须透传 sp 与 still。"""
    from types import SimpleNamespace

    sources = {
        ("Aimer", "SP245"): {"path": "raw/Aimer/静图-盘面扫图/SP245-cover.mp4", "duration": 12.0, "still": True},
        ("Aimer", "SP215"): {"path": "raw/Aimer/MV/SP215-mv.mp4", "duration": 240.0},
        ("Aimer", "S01E01"): {"path": "raw/Aimer/S01E01.mkv", "duration": 1440.0, "still": True},
    }
    u_still = SimpleNamespace(anime="Aimer", season=None, episode=245, start=1.0, end=8.0, text="封面")
    u_mv = SimpleNamespace(anime="Aimer", season=None, episode=215, start=10.0, end=16.0, text="MV")
    u_ep = SimpleNamespace(anime="Aimer", season=1, episode=1, start=10.0, end=16.0, text="正片")

    cand_still = c.candidate(0.8, u_still, sources, floor=0.4)
    assert cand_still is not None
    assert cand_still.get("sp") is True
    assert cand_still.get("still") is True

    cand_mv = c.candidate(0.8, u_mv, sources, floor=0.4)
    assert cand_mv is not None
    assert cand_mv.get("sp") is True
    assert "still" not in cand_mv

    cand_ep = c.candidate(0.8, u_ep, sources, floor=0.4)
    assert cand_ep is not None
    assert "sp" not in cand_ep and "still" not in cand_ep


def test_main_prints_motion_brief_when_present_and_silent_otherwise(tmp_path, monkeypatch, capsys):
    """clips.main() 端到端接线：有高信号静图时打单行早报，纯动态期严格静默。"""
    ep = tmp_path / "ep"
    ep.mkdir()
    dest = ep / "04-clips.json"
    monkeypatch.setattr(sys, "argv", ["clips", str(ep)])
    monkeypatch.setattr(c.paths, "require_data", lambda *a, **k: None)
    monkeypatch.setattr(c, "run", lambda *a, **k: dest)

    dest.write_text(json.dumps({
        "anime": "Aimer", "total_duration": 9.0,
        "segments": [{
            "index": 7, "duration": 9.0, "status": "ok", "channel": "anchor",
            "anchor": {"raw": "SP243 0:00"}, "top_score": None,
            "clips": [{"season": None, "episode": 243, "source": "raw/Aimer/静图-盘面扫图/SP243.mp4",
                       "dur": 9.0, "still": True}],
        }],
    }), encoding="utf-8")
    assert c.main() == 0
    out_still = capsys.readouterr().out
    assert "◆ 动效候选信号：" in out_still and "段 7" in out_still

    dest.write_text(json.dumps({
        "anime": "春物", "total_duration": 5.0,
        "segments": [{
            "index": 1, "duration": 5.0, "status": "ok", "channel": "line", "top_score": 0.8,
            "clips": [{"season": 1, "episode": 1, "source": "raw/春物/S01E01.mkv", "dur": 5.0}],
        }],
    }), encoding="utf-8")
    assert c.main() == 0
    out_vid = capsys.readouterr().out
    assert "◆ 动效候选信号" not in out_vid


def test_parse_shots_project_volume_bare_sp_not_hijacked_by_patch_pool(tmp_path):
    """企划卷（番: Aimer，无素材番剧）启用当期补丁池（03-patch）时，
    裸写 SP228 必须继续归属企划池 Aimer，显式 03-patch SP01 归属补丁池，不得被补丁池劫持。"""
    ep = tmp_path / "03-vol"
    ep.mkdir()
    (ep / "01-topic.md").write_text("番: Aimer\n类型: 纪录片\n", encoding="utf-8")
    sc = ep / "02-script.md"
    sc.write_text(
        "## 段落 1\n\n配音：动效段。\n\n画面：\n  锚点: 03-patch SP01 0:00, SP228 1:00\n\n"
        "## 段落 2\n\n配音：企划池原片。\n\n画面：\n  锚点: SP228 2:00\n",
        encoding="utf-8",
    )
    shots = c.parse_shots(sc, animes=["Aimer"], extra_pools=["03-patch"])
    assert [a["anime"] for a in shots[0]["anchors"]] == ["03-patch", "Aimer"]
    assert shots[1]["anchor"]["anime"] == "Aimer"


def test_run_patch_pool_sp01_does_not_overwrite_main_pool_sp01(tmp_path, monkeypatch):
    """企划卷主池与当期补丁池同时存在 SP01 时，补丁池平面键不得覆盖主池 SP01 片源。"""
    ep = tmp_path / "03-vol"
    (ep / "03-audio").mkdir(parents=True)
    (ep / "01-topic.md").write_text("番: Aimer\n类型: 纪录片\n", encoding="utf-8")
    (ep / "02-script.md").write_text(
        "## 段落 1\n\n配音：补丁动效段。\n\n画面：\n  锚点: 03-patch SP01 0:00\n\n"
        "## 段落 2\n\n配音：企划池原片。\n\n画面：\n  锚点: SP01 0:00\n",
        encoding="utf-8",
    )
    (ep / "03-audio" / "manifest.json").write_text(
        json.dumps({"segments": [{"index": 1, "duration": 6.0}, {"index": 2, "duration": 6.0}]}),
        encoding="utf-8",
    )
    patch = ep / "04-patch"
    (patch / "shots").mkdir(parents=True)
    (patch / "vindex").mkdir()
    patch_file = ep / "patch_assets" / "seg1-motion.mp4"
    patch_file.parent.mkdir(exist_ok=True)
    patch_file.write_bytes(b"p")
    (patch / "shots" / "03-patch_SP01.json").write_text(
        json.dumps({"shots": [{"i": 0, "start": 0.0, "end": 6.0, "rep": 3.0}]}), encoding="utf-8"
    )
    (patch / "pool.json").write_text(
        json.dumps({
            "pool": "03-patch", "no_match_source": "anchor-only",
            "assets": {"SP01": {"path": str(patch_file), "duration": 6.0, "size": 1,
                                "mtime": patch_file.stat().st_mtime, "fps": 24.0, "indexed": False}},
        }),
        encoding="utf-8",
    )
    main_file = tmp_path / "aimer_sp01_live.mp4"
    main_file.write_bytes(b"m")
    monkeypatch.setattr(c, "load_sources", lambda anime: {"SP01": {"path": str(main_file), "duration": 100.0}})
    monkeypatch.setattr(c, "load_all", lambda d, a: (None, None))
    from pipeline import shots as shots_mod
    monkeypatch.setattr(shots_mod, "load", lambda anime, key: {"shots": [{"i": 0, "start": 0.0, "end": 100.0}]})

    out = json.loads(c.run(ep, anime="Aimer").read_text(encoding="utf-8"))
    seg1, seg2 = out["segments"]
    assert seg1["clips"][0]["anime"] == "03-patch"
    assert seg1["clips"][0]["source"] == str(patch_file)
    assert seg2["clips"][0]["anime"] == "Aimer"
    assert seg2["clips"][0]["source"] == str(main_file), "补丁池平面键覆盖了企划池同名 SP01"




