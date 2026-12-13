"""render.py 的纯函数测试。ffmpeg 命令本身的正确性由运行期 ffprobe 复核，
这里只测不依赖音视频的解析逻辑。"""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

from pipeline import render

from pipeline.render import (_bgm_layout, _bgm_list, _body_entry_delay, _seg_entry, _music_bed, _runs, _vol_expr, _extract_loudnorm_json)
from pipeline.render import BGM_MID_ENTRY, BGM_OUTRO_ENTRY, FOREGROUND_LUFS


def _topic(tmp_path: Path, content: str) -> Path:
    ep = tmp_path / "ep"
    ep.mkdir(parents=True, exist_ok=True)
    (ep / "01-topic.md").write_text(content, encoding="utf-8")
    return ep


def test_entry_absent_returns_zero(tmp_path: Path):
    ep = _topic(tmp_path, "番: 罪恶王冠\nBGM正文: x\n")
    assert _body_entry_delay(ep) == 0.0


def test_entry_present_parses_seconds(tmp_path: Path):
    ep = _topic(tmp_path, "BGM正文切入点: 36秒\n")
    assert _body_entry_delay(ep) == 36.0


def test_entry_decimal(tmp_path: Path):
    ep = _topic(tmp_path, "BGM正文切入点: 35.2秒\n")
    assert _body_entry_delay(ep) == 35.2


def test_entry_malformed_raises(tmp_path: Path):
    ep = _topic(tmp_path, "BGM正文切入点: 三十六秒\n")
    with pytest.raises(SystemExit):
        _body_entry_delay(ep)


def test_no_topic_file_returns_zero(tmp_path: Path):
    assert _body_entry_delay(tmp_path) == 0.0


def test_bgm_list_parses_entries_and_auto(tmp_path: Path):
    ep = _topic(tmp_path, "BGM:\n  - A @36秒\n  - B\n  - C @470秒\n")
    assert _bgm_list(ep) == [("A", 36.0, 0.0), ("B", None, 0.0), ("C", 470.0, 0.0)]


def test_bgm_list_absent_returns_none(tmp_path: Path):
    ep = _topic(tmp_path, "BGM正文: x\n")
    assert _bgm_list(ep) is None


def test_bgm_list_malformed_at_raises(tmp_path: Path):
    ep = _topic(tmp_path, "BGM:\n  - A @ 啊秒\n")
    with pytest.raises(SystemExit):
        _bgm_list(ep)


def test_bgm_list_stops_at_non_item_line(tmp_path: Path):
    ep = _topic(tmp_path, "BGM:\n  - A @36秒\n\n## 下一节\n")
    assert _bgm_list(ep) == [("A", 36.0, 0.0)]


def test_bgm_list_offset_parses(tmp_path: Path):
    """+M秒 = 曲内偏移（跳片头引子），可单独用也可跟 @起点并用（@ 在前）。"""
    ep = _topic(tmp_path, "BGM:\n  - A +9秒\n  - B @204秒 +9.5秒\n")
    assert _bgm_list(ep) == [("A", None, 9.0), ("B", 204.0, 9.5)]


def test_bgm_list_malformed_offset_raises(tmp_path: Path):
    ep = _topic(tmp_path, "BGM:\n  - A +九秒\n")
    with pytest.raises(SystemExit):
        _bgm_list(ep)


def test_seg_entry_reads_and_rejects(tmp_path: Path):
    ep = _topic(tmp_path, "BGM中段切入点: 291秒\n")
    assert _seg_entry(ep, "中段", BGM_MID_ENTRY) == 291.0
    ep2 = _topic(tmp_path / "ep2", "BGM中段切入点: 三秒\n")
    with pytest.raises(SystemExit):
        _seg_entry(ep2, "中段", BGM_MID_ENTRY)
    assert _seg_entry(tmp_path, "结尾", BGM_OUTRO_ENTRY) is None


def _rec(dur: float, start: float, offset: float = 0.0) -> tuple[dict, float, float]:
    return {"dur": dur}, start, offset


def test_layout_crossfade_gap_last():
    # 本期真实结构：Departures(255s)36 起 → 100(175s)291 起 → Planetes 470 起
    plan = [_rec(255, 36), _rec(175, 291), _rec(367, 470)]
    lens, runs = _bgm_layout(plan, 490)
    assert lens == [258, 175, 20]
    assert runs == [0, 2]


def test_layout_three_contiguous_crossfades():
    plan = [_rec(100, 0), _rec(100, 90), _rec(100, 180)]
    lens, runs = _bgm_layout(plan, 300)
    assert lens == [93, 93, 120]
    assert runs == [0]


def test_layout_gap_mid_run():
    plan = [_rec(100, 0), _rec(100, 90), _rec(200, 200)]
    lens, runs = _bgm_layout(plan, 300)
    assert lens == [93, 100, 100]
    assert runs == [0, 2]


def test_layout_seek_offset_single_last():
    # 本期真实结构：愛にできる 414.5s 从曲内 9s 放起，单首铺到片尾
    plan = [_rec(414.5, 0, 9.0)]
    lens, runs = _bgm_layout(plan, 223.7)
    assert lens == [223.7]
    assert runs == [0]


def test_layout_seek_offset_shrinks_effective_dur():
    # 偏移 9s → 有效曲长 91s < 到下一首的 95s 间隔 → 停顿而非交叉，并拆成两个 run
    plan = [_rec(100, 0, 9.0), _rec(100, 95)]
    lens, runs = _bgm_layout(plan, 300)
    assert lens == [91, 205]
    assert runs == [0, 1]


class TestMusicBedRuns:
    """F2：连续事件合并成 run（曲目内位置连续 = 同一音轨，只变音量）。

    合并后音量用表达式做斜坡，不在交界处剪出淡变断口（03-music-cues.md
    过渡原则「不重新切一份音频」）。
    """

    def test_连续事件合并成一个run(self):
        evs = [
            {"t0": 0.0, "t1": 15.0, "vol": "foreground"},
            {"t0": 15.0, "t1": 33.6, "vol": "bgm"},
            {"t0": 263.0, "t1": 286.0, "vol": "foreground"},
        ]
        runs = _runs(evs)
        assert len(runs) == 2
        assert [(e["t0"], e["t1"]) for e in runs[0]] == [(0.0, 15.0), (15.0, 33.6)]
        assert runs[1] == [evs[2]]

    def test_跳点不合并(self):
        evs = [
            {"t0": 0.0, "t1": 15.0, "vol": "foreground"},
            {"t0": 263.0, "t1": 286.0, "vol": "foreground"},
        ]
        assert len(_runs(evs)) == 2

    def test_单事件run(self):
        assert len(_runs([{"t0": 0.0, "t1": 22.0, "vol": "foreground"}])) == 1

    def test_音量表达式_单段恒定_线性域(self):
        evs = [{"t0": 0.0, "t1": 15.0, "vol": "foreground"}]
        expr = _vol_expr(evs, -10.0)
        # 前景增益 = FOREGROUND_LUFS - lufs（当前 -19-(-10) = -9dB）→ 线性值。
        # 引用常量算期望，不写死数值（常量标定变了测试自动跟随）。
        # 断言计算值而不是字符串（二轮审查 B2'：字符串断言在音量语义
        # 被改坏时照样全绿——volume 滤镜里裸数字是线性倍率不是 dB）。
        fg = FOREGROUND_LUFS - (-10.0)
        assert float(expr) == pytest.approx(10 ** (fg / 20), abs=1e-3)

    def test_音量表达式_单段bgm_线性域(self):
        # B2''：单段路径的 bgm 分支（-26 - lufs）之前没被任何测试覆盖
        evs = [{"t0": 0.0, "t1": 15.0, "vol": "bgm"}]
        expr = _vol_expr(evs, -10.0)
        assert float(expr) == pytest.approx(10 ** (-16 / 20), abs=1e-3)

    def test_音量表达式_斜坡分段_线性域(self):
        evs = [
            {"t0": 0.0, "t1": 15.0, "vol": "foreground"},
            {"t0": 15.0, "t1": 33.6, "vol": "bgm"},
        ]
        expr = _vol_expr(evs, -10.0)
        # 平台值必须出现在表达式里且是线性域：
        # 前景（FOREGROUND_LUFS-(-10) dB）与 BGM -26-(-10)=-16dB
        fg = FOREGROUND_LUFS - (-10.0)
        assert f"{10 ** (fg / 20):.4f}" in expr
        assert f"{10 ** (-16 / 20):.4f}" in expr
        assert "lt(t,15.000)," in expr
        assert "(t-15.000)/0.50" in expr
        # 斜坡两端的线性值夹在中间（斜坡在线性域插值）
        assert f"{10 ** (fg / 20):.4f}+({10 ** (-16 / 20):.4f}-{10 ** (fg / 20):.4f})" in expr


class TestLoudnormTwoPass:
    """两遍归一的 JSON 提取（纯函数部分）。

    2026-08-16：单次 loudnorm 动态模式会把音乐段后的旁白压掉（段落 8 人声
    -13.3 vs 段落 1 -8.2，TTS 原始电平相同）；改两遍测量 + 线性增益。
    """

    STDERR = """[Parsed_loudnorm_0 @ 0x123] {
        "input_i" : "-22.16",
        "input_tp" : "-8.91",
        "input_lra" : "11.70",
        "input_thresh" : "-32.60",
        "target_offset" : "0.16",
        "target_i" : "-16.00"
    }
    [out#0 @ 0x456] frame=  N/A ..."""

    def test_提取测量JSON(self):
        m = _extract_loudnorm_json(self.STDERR)
        assert m["input_i"] == "-22.16"
        assert m["target_offset"] == "0.16"
        assert m["input_lra"] == "11.70"

    def test_无JSON报错(self):
        with pytest.raises(SystemExit):
            _extract_loudnorm_json("ffmpeg 日志，没有 JSON")

    def test_前后夹杂花括号日志仍精准提取(self):
        noisy = "[warn] codec {foo}\n" + self.STDERR + "\n[info] extra {bar}"
        m = _extract_loudnorm_json(noisy)
        assert m["input_i"] == "-22.16"
        assert m["target_offset"] == "0.16"


class TestBgmPlanGuards:
    """配了 BGM 却读不到 `番:` → 报错，不静默渲无 BGM 版（2026-08-16 审计 2-11）。

    「没配曲库不拦渲染」指允许不配；配了（`BGM:` 列表或 `BGM正文` 槽位）
    却被静默丢弃是「写错了却不报」，与试听型路径同一口径。
    """

    def test_BGM列表无番字段_报错(self, tmp_path: Path):
        from pipeline.render import _bgm_plan
        ep = _topic(tmp_path, "BGM:\n  - 某曲\n")
        with pytest.raises(SystemExit, match="番"):
            _bgm_plan(ep, 100.0, [0.0])

    def test_命名槽位无番字段_同样报错(self, tmp_path: Path):
        from pipeline.render import _bgm_plan
        ep = _topic(tmp_path, "BGM正文: 某曲\n")
        with pytest.raises(SystemExit, match="番"):
            _bgm_plan(ep, 100.0, [0.0])

    def test_什么都没配_无番也不拦(self, tmp_path: Path):
        from pipeline.render import _bgm_plan
        ep = _topic(tmp_path, "类型: 杂谈\n")
        assert _bgm_plan(ep, 100.0, [0.0]) is None


class TestCutGuards:
    """负起点守卫（2026-08-16 审计 2-12）：ffmpeg 的 -ss 对负值按片尾倒数
    解释，切出错误画面且守卫 2（时长复核）照样通过。"""

    def test_负起点在碰ffmpeg之前就被拦(self, tmp_path: Path):
        from pipeline.render import cut
        with pytest.raises(SystemExit, match="负"):
            cut({"source": "/不存在的片源.mkv", "start": -5.0, "dur": 3.0},
                tmp_path / "x.mp4", frames=72)

    def test_hhmmss负数报错(self):
        from pipeline.render import _hhmmss_to_sec
        with pytest.raises(SystemExit, match="负数"):
            _hhmmss_to_sec("-5")
        with pytest.raises(SystemExit):
            _hhmmss_to_sec("-1:30")

    def test_hhmmss正常写法不受影响(self):
        from pipeline.render import _hhmmss_to_sec
        assert _hhmmss_to_sec("1:33.75") == pytest.approx(93.75)
        assert _hhmmss_to_sec("0:00") == 0.0


class TestAssEscape:
    """ASS 正文转义（2026-08-16 审计 2-24）：花括号是 override 标签块语法，
    稿件文本带着它会被 libass 当标签整段吃掉——字幕内容凭空消失且不报错。"""

    def test_花括号换成全角(self):
        from pipeline.render import _ass_escape
        # 串里的字面反斜杠随反斜杠规则一并转全角（二次审计 §6-3 起）
        assert _ass_escape("他说{\\an8}了什么") == "他说｛＼an8｝了什么"

    def test_换行压成空格(self):
        from pipeline.render import _ass_escape
        assert "\n" not in _ass_escape("第一行\n第二行\r\n第三行")

    def test_普通文本原样(self):
        from pipeline.render import _ass_escape
        s = "注意，她没说啥客套话。就在这儿——你永远不用猜。"
        assert _ass_escape(s) == s

    def test_空字幕卡报错不静默渲空卡(self, tmp_path: Path):
        from pipeline.render import build_ass
        segments = [{"index": 1, "duration": 5.0}]
        audio = [{"text": " ", "sentences": None}]     # 整段空白 → 卡内容为空
        with pytest.raises(SystemExit, match="空字幕卡"):
            build_ass(segments, audio, tmp_path / "vo.ass")

    def test_成片ASS里花括号真的被转义(self, tmp_path: Path):
        # 端到端：不转义的话 {an8} 是 override 标签块，libass 把它吃掉，
        # 字幕内容凭空消失且不报错——这正是要防的静默失败
        from pipeline.render import build_ass
        segments = [{"index": 1, "duration": 5.0}]
        audio = [{"text": "他说{an8}了什么", "sentences": None}]
        dest = build_ass(segments, audio, tmp_path / "vo.ass")
        text = dest.read_text(encoding="utf-8")
        assert "｛an8｝" in text and "{an8}" not in text


class TestAssEscapeBackslash:
    """ASS 转义补反斜杠（二次审计 §6-3）：`\\N`/`\\h` 在花括号外同样是
    标签语法（libass/VSFilter 均识别），字面反斜杠进稿件会折行/丢字。"""

    def test_反斜杠转全角(self):
        from pipeline.render import _ass_escape
        assert _ass_escape("C:\\Games") == "C:＼Games"
        assert _ass_escape("a\\Nb") == "a＼Nb"

    def test_成片ASS不含原始反斜杠(self, tmp_path: Path):
        # 单行卡：文件里唯一可能的反斜杠来源就是稿件文本（折行标记 \N
        # 只在多行卡出现），端到端断言转义真的发生了
        from pipeline.render import build_ass
        segments = [{"index": 1, "duration": 5.0}]
        audio = [{"text": "目录C:\\Games里的\\N不是换行", "sentences": None}]
        dest = build_ass(segments, audio, tmp_path / "vo.ass")
        text = dest.read_text(encoding="utf-8")
        assert "\\" not in text and "＼" in text


class TestBgmBedEntry:
    """`_bgm_bed` 的 plan 改由 run() 入口解析（配置前置校验，2026-08-18 复盘②）。
    没配 BGM（plan 为 None）直接返回 None，不碰 ffmpeg、不读 episode 目录。"""

    def test_无plan返回None(self, tmp_path: Path):
        from pipeline.render import _bgm_bed
        assert _bgm_bed(None, 100.0, tmp_path) is None


class TestRenderStaleArtifactGuard:
    """渲染终极因果防线（Stale Artifact Guard）：
    若 02-script.md 台词被修改但 03-audio 未更新，render 拒绝渲染，防盲目压制。
    """

    def test_台词不匹配拒绝渲染(self, tmp_path: Path):
        import json
        from pipeline.align import compute_script_vo_hash
        from pipeline import render

        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        script_file = ep / "02-script.md"
        script_file.write_text("## 段落 1\n\n配音：原始台词。\n", encoding="utf-8")
        h = compute_script_vo_hash(script_file)
        (ep / "03-audio" / "manifest.json").write_text(
            json.dumps({"script_vo_hash": h, "segments": [{"index": 1, "duration": 5.0}]}),
            encoding="utf-8"
        )
        (ep / "04-clips.approved.json").write_text(
            json.dumps({"segments": [{"index": 1, "status": "ok", "clips": []}]}),
            encoding="utf-8"
        )

        # 篡改台词
        script_file.write_text("## 段落 1\n\n配音：改了台词未更配音。\n", encoding="utf-8")

        with pytest.raises(SystemExit, match="配音台词已被修改.*Hash 校验不匹配"):
            render.run(ep)

    def test_传入force可跳过渲染哈希校验(self, tmp_path: Path, monkeypatch):
        import json
        from pipeline.align import compute_script_vo_hash
        from pipeline import render

        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        script_file = ep / "02-script.md"
        script_file.write_text("## 段落 1\n\n配音：原始台词。\n", encoding="utf-8")
        h = compute_script_vo_hash(script_file)
        (ep / "03-audio" / "manifest.json").write_text(
            json.dumps({"script_vo_hash": h, "segments": [{"index": 1, "duration": 5.0}]}),
            encoding="utf-8"
        )
        (ep / "04-clips.approved.json").write_text(
            json.dumps({"segments": [{"index": 1, "status": "ok", "clips": []}]}),
            encoding="utf-8"
        )

        # 篡改台词
        script_file.write_text("## 段落 1\n\n配音：改了台词未更配音。\n", encoding="utf-8")

        # 传入 force=True 会跳过哈希检查，继续走到后续段落状态或时长校验
        # 这里没有 clips 会报 status 不是 ok 或 clips 为空，证明哈希校验已被放行
        with pytest.raises(SystemExit) as exc_info:
            render.run(ep, force=True)
        assert "Hash 校验不匹配" not in str(exc_info.value)



def test_runs_成片不连续不合并():
    """自然收尾：曲目内连续（94→324.5s）但成片位置隔几百秒时必须拆成两个 run——
    合并会把 230s 收尾错摆到前景块后面，音乐床比成片短一半（皮套囚徒期实测）。"""
    from pipeline.render import _runs
    fg = {"t0": 61.0, "t1": 94.0, "vol": "foreground", "at": 95.9}
    nat = {"t0": 94.0, "t1": 324.52, "vol": "natural", "at": 503.13}
    runs = _runs([fg, nat])
    assert len(runs) == 2
    # 两处都连续时仍合并（第一期 M6 前景→收尾形态，行为不变）
    fg2 = {"t0": 0.0, "t1": 10.0, "vol": "foreground", "at": 494.0}
    nat2 = {"t0": 10.0, "t1": 272.16, "vol": "natural", "at": 504.0}
    assert len(_runs([fg2, nat2])) == 1


class TestRenderApprovedDiffHardGate:
    """Spec §4.2 R6 & R3：render approved 过期硬闸。"""

    def _setup(self, ep: Path, clips_data: dict | None, approved_data: dict):
        if clips_data is not None:
            (ep / "04-clips.json").write_text(
                json.dumps(clips_data, ensure_ascii=False), encoding="utf-8"
            )
        (ep / "04-clips.approved.json").write_text(
            json.dumps(approved_data, ensure_ascii=False), encoding="utf-8"
        )
        audio_dir = ep / "03-audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        (audio_dir / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "duration": 5.0}]}, ensure_ascii=False),
            encoding="utf-8"
        )

    def test_diff非空时抛出SystemExit指向重走05(self, tmp_path):
        ep = tmp_path / "ep"
        ep.mkdir()
        clips_data = {"segments": [{"index": 1, "status": "ok", "clips": [{"dur": 5.0, "start": 10.0}]}]}
        appr_data = {"segments": [{"index": 1, "status": "ok", "clips": [{"dur": 5.0, "start": 0.0}]}]}
        self._setup(ep, clips_data, appr_data)

        with pytest.raises(SystemExit) as exc:
            render.run(ep)
        assert "04-clips.approved.json 已过期" in str(exc.value)
        assert "python -m pipeline.review" in str(exc.value)

    def test_diff非空但传force时放行硬闸(self, tmp_path):
        ep = tmp_path / "ep"
        ep.mkdir()
        clips_data = {"segments": [{"index": 1, "status": "bad", "clips": []}]}
        appr_data = {"segments": [{"index": 1, "status": "bad", "clips": []}]}
        # 让 clips.json 存在 diff
        clips_data_diff = {"segments": [{"index": 1, "status": "bad", "clips": [], "diff": True}]}
        self._setup(ep, clips_data_diff, appr_data)

        with pytest.raises(SystemExit) as exc:
            render.run(ep, force=True)
        assert "04-clips.approved.json 已过期" not in str(exc.value)
        assert "状态不是 ok" in str(exc.value)

    def test_clips_json缺失时不比且放行硬闸(self, tmp_path):
        ep = tmp_path / "ep"
        ep.mkdir()
        appr_data = {"segments": [{"index": 1, "status": "bad", "clips": []}]}
        self._setup(ep, None, appr_data)  # 无 04-clips.json

        with pytest.raises(SystemExit) as exc:
            render.run(ep)
        assert "04-clips.approved.json 已过期" not in str(exc.value)
        assert "状态不是 ok" in str(exc.value)

    def test_内容相同放行硬闸(self, tmp_path):
        ep = tmp_path / "ep"
        ep.mkdir()
        appr_data = {"segments": [{"index": 1, "status": "bad", "clips": []}]}
        self._setup(ep, appr_data, appr_data)  # 逐字节一致

        with pytest.raises(SystemExit) as exc:
            render.run(ep)
        assert "04-clips.approved.json 已过期" not in str(exc.value)
        assert "状态不是 ok" in str(exc.value)



class TestAvsyncSubs:
    """D86：试看块（音画同源）切自番剧集时，窗口内的原片中文台词按成片时间上屏。"""

    CUES = [(100.0, 102.0, "窗口前"), (110.0, 112.5, "第一句"), (113.0, 115.0, "第二句"), (139.9, 141.0, "压线")]

    def _plan(self, *blocks):
        return {"blocks": list(blocks)}

    def _setup(self, monkeypatch, cues):
        from pipeline import subcues
        monkeypatch.setattr(render.bgm, "anime_of", lambda ep: "伪恋")
        monkeypatch.setattr(render.bgm, "animes_of", lambda ep: ["伪恋"])
        monkeypatch.setattr(subcues, "load_cues", lambda anime, key: cues.get((anime, key)))

    def test_番剧集窗口内台词映射到成片时间(self, tmp_path, monkeypatch):
        self._setup(monkeypatch, {("伪恋", "S01E07"): self.CUES})
        blk = {"label": "M3", "avsync": "伪恋 S01E07", "t0": 109.0, "dur": 31.0, "start": 60.0}
        # 第一句：60 + (110-109) = 61 起；压线那句只剩 0.1 s（< 0.3）丢掉；窗口前的不进
        assert render._avsync_cues(tmp_path, self._plan(blk)) == [
            (61.0, 63.5, "第一句"), (64.0, 66.0, "第二句")]

    def test_SP素材与关掉的块不配字幕(self, tmp_path, monkeypatch):
        self._setup(monkeypatch, {})
        sp = {"label": "M5", "avsync": "伪恋 SP04", "t0": 0.0, "dur": 20.0, "start": 0.0}
        off = {"label": "M6", "avsync": "S01E07", "t0": 0.0, "dur": 20.0, "start": 30.0, "src_subs": False}
        assert render._avsync_cues(tmp_path, self._plan(sp, off, {"label": "M1", "start": 0, "dur": 9})) == []

    def test_番剧集缺字幕索引当场报错(self, tmp_path, monkeypatch):
        self._setup(monkeypatch, {})
        blk = {"label": "M3", "avsync": "S01E07", "t0": 0.0, "dur": 20.0, "start": 0.0}
        with pytest.raises(SystemExit, match="原声字幕: 关"):
            render._avsync_cues(tmp_path, self._plan(blk))

    def test_build_ass_extra出SRC行_不给extra逐字节不变(self, tmp_path):
        from pipeline.render import build_ass
        segments = [{"index": 1, "duration": 5.0}]
        audio = [{"text": "旁白一句。", "sentences": None}]
        plain = build_ass(segments, audio, tmp_path / "a.ass").read_text(encoding="utf-8")
        again = build_ass(segments, audio, tmp_path / "b.ass", extra=[]).read_text(encoding="utf-8")
        assert again == plain and "SRC" not in plain
        text = build_ass(segments, audio, tmp_path / "c.ass",
                         extra=[(61.0, 63.5, "第一句{x}")]).read_text(encoding="utf-8")
        assert "\nStyle: SRC," in text
        assert "Dialogue: 0,0:01:01.00,0:01:03.50,SRC,,0,0,0,,第一句｛x｝" in text
        assert text.replace(render.SRC_STYLE_LINE, "").startswith(plain.split("[Events]")[0])


class TestWriteFinalAtomic:
    """最终合成先写临时文件再原子替换（2026-10-13 中断审计）。此前 ffmpeg 直写 05-final.mp4：
    中途被打断，上一版成片已被覆盖成半截，而 status 只看文件在不在，报「渲染完成，待质检」。
    变异：_write_final 改回直写 05-final.mp4 → 第一条红（旧成片被半截覆盖后又被删）。"""

    def _fake_ffmpeg(self, monkeypatch, fail):
        def run(cmd, **kw):
            Path(cmd[-1]).write_bytes(b"half-written")       # ffmpeg 已经写了一半
            if fail is not None:
                raise fail
        monkeypatch.setattr(render.subprocess, "run", run)

    def test_被打断_旧成片原样_临时文件清掉(self, tmp_path, monkeypatch):
        (tmp_path / render.FINAL).write_bytes(b"previous good render")
        self._fake_ffmpeg(monkeypatch, KeyboardInterrupt())
        with pytest.raises(KeyboardInterrupt):
            render._write_final(tmp_path, tmp_path, ["ffmpeg"])
        assert (tmp_path / render.FINAL).read_bytes() == b"previous good render"
        assert not (tmp_path / render.FINAL_PART).exists()

    def test_ffmpeg失败_首次渲染不留下冒充成片的文件(self, tmp_path, monkeypatch):
        import subprocess
        self._fake_ffmpeg(monkeypatch, subprocess.CalledProcessError(1, "ffmpeg"))
        with pytest.raises(subprocess.CalledProcessError):
            render._write_final(tmp_path, tmp_path, ["ffmpeg"])
        assert not (tmp_path / render.FINAL).exists(), "status 靠它判渲染完成"
        assert not (tmp_path / render.FINAL_PART).exists()

    def test_成功_替换成新成片(self, tmp_path, monkeypatch):
        (tmp_path / render.FINAL).write_bytes(b"previous good render")
        self._fake_ffmpeg(monkeypatch, None)
        out = render._write_final(tmp_path, tmp_path, ["ffmpeg"])
        assert out == tmp_path / render.FINAL and out.read_bytes() == b"half-written"
        assert not (tmp_path / render.FINAL_PART).exists()


# ---------------------------------------------------------------------------
# N31：duration() 拒收静态图片（ffprobe 对 jpg 报单帧 0.04 s，不拦会静默切出 0.04 s 的片段）
# ---------------------------------------------------------------------------


needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                                  reason="需要 ffmpeg / ffprobe")


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


@needs_ffmpeg
@pytest.mark.parametrize("ext", ["jpg", "png", "webp"])
def test_duration_静态图片报错(tmp_path: Path, ext: str) -> None:
    img = tmp_path / f"still.{ext}"
    _ff("-f", "lavfi", "-i", "color=c=red:s=64x64", "-frames:v", "1", str(img))
    with pytest.raises(SystemExit, match="静态图片"):
        render.duration(img)


@needs_ffmpeg
def test_duration_大图jpg走image2也拦(tmp_path: Path) -> None:
    """大尺寸 jpg 被 ffprobe 认成 image2、报 0.040000——就是 N31 说的静默 0.04 s；小图认成 jpeg_pipe。"""
    from PIL import Image

    img = tmp_path / "scan.jpg"
    Image.new("RGB", (4000, 3000), "red").save(img)
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=format_name",
                            "-of", "csv=p=0", str(img)], capture_output=True, text=True, check=True)
    assert probe.stdout.strip() == "image2", "夹具真走到了 image2 这一支"
    with pytest.raises(SystemExit, match="静态图片"):
        render.duration(img)


@needs_ffmpeg
def test_duration_视频与音频照常(tmp_path: Path) -> None:
    mp4 = tmp_path / "v.mp4"
    _ff("-f", "lavfi", "-i", "color=c=blue:s=64x64:r=25:d=1.2", "-pix_fmt", "yuv420p", str(mp4))
    wav = tmp_path / "a.wav"
    _ff("-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", "0.5", str(wav))
    assert render.duration(mp4) == pytest.approx(1.2, abs=0.05)
    assert render.duration(wav) == pytest.approx(0.5, abs=0.01)


@needs_ffmpeg
def test_duration_图片改成视频扩展名也拦(tmp_path: Path) -> None:
    """按 ffprobe 认出的格式判，不看扩展名。"""
    fake = tmp_path / "still.mp4"
    _ff("-f", "lavfi", "-i", "color=c=red:s=64x64", "-frames:v", "1", "-f", "image2", str(fake))
    with pytest.raises(SystemExit, match="静态图片"):
        render.duration(fake)


class TestSubtitleMap:
    """D132 字幕显示替换表：只换上屏文本，配音与 manifest 不动；没命中的键当场报。"""

    def _audio(self):
        return [{"text": "二零零九年八月十二日，单曲《Kimi no Shiranai Monogatari》发售。",
                 "sentences": [{"text": "二零零九年八月十二日，单曲《Kimi no Shiranai Monogatari》发售。",
                                "start": 0.0, "duration": 4.0}]},
                {"text": "第十一首。", "sentences": None}]

    def test_没有文件是空表_原样返回(self, tmp_path: Path):
        from pipeline.render import apply_subtitle_map, load_subtitle_map
        audio = self._audio()
        assert load_subtitle_map(tmp_path) == {}
        assert apply_subtitle_map(audio, {}) is audio

    def test_替换句子与整段_原manifest不动(self, tmp_path: Path):
        from pipeline.render import apply_subtitle_map, load_subtitle_map
        (tmp_path / "02-subtitles.json").write_text(json.dumps({
            "_note": "注释键忽略",
            "二零零九年八月十二日": "2009年8月12日",
            "Kimi no Shiranai Monogatari": "君の知らない物語",
            "十一": "11"}, ensure_ascii=False), encoding="utf-8")
        audio = self._audio()
        shown = apply_subtitle_map(audio, load_subtitle_map(tmp_path))
        assert shown[0]["sentences"][0]["text"] == "2009年8月12日，单曲《君の知らない物語》发售。"
        assert shown[0]["text"] == shown[0]["sentences"][0]["text"]
        assert shown[1]["text"] == "第11首。"
        assert audio[0]["sentences"][0]["text"].startswith("二零零九年")   # 副本，不改原件

    def test_长键优先且结果不再参与匹配(self):
        from pipeline.render import apply_subtitle_map
        audio = [{"text": "三月十一日，第十一首，11人", "sentences": None}]
        shown = apply_subtitle_map(audio, {"三月十一日": "3月11日", "十一": "11", "11": "壹壹"})
        # 连锁替换会把刚换出的 11 再换成 壹壹
        assert shown[0]["text"] == "3月11日，第11首，壹壹人"

    def test_未命中的键报错(self):
        from pipeline.render import apply_subtitle_map
        with pytest.raises(SystemExit, match="找不到"):
            apply_subtitle_map(self._audio(), {"二零一零年": "2010年"})

    def test_跨句的键算未命中(self):
        from pipeline.render import apply_subtitle_map
        audio = [{"text": "甲。乙", "sentences": [{"text": "甲。", "start": 0, "duration": 1},
                                                 {"text": "乙", "start": 1, "duration": 1}]}]
        with pytest.raises(SystemExit, match="跨了句"):
            apply_subtitle_map(audio, {"甲。乙": "丙"})

    def test_成片ASS用的是替换后文本(self, tmp_path: Path):
        from pipeline.render import apply_subtitle_map, build_ass
        segments = [{"index": 1, "duration": 4.0}, {"index": 2, "duration": 1.0}]
        shown = apply_subtitle_map(self._audio(), {"十一": "11"})
        text = build_ass(segments, shown, tmp_path / "vo.ass").read_text(encoding="utf-8")
        assert "第11首" in text and "第十一首" not in text


class TestRenderSubtitleFailFast:
    """D171：render.run() 入口在切片与 ffmpeg 编码前 fail-fast 拦截字幕版式违规。"""

    def _setup_ep(self, tmp_path: Path, segs: list[tuple[int, list[str]]], sub_map: dict | None = None) -> Path:
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        man_segs, plan_segs = [], []
        for idx, sent_texts in segs:
            full = "".join(sent_texts)
            dur = float(len(sent_texts) * 2)
            sents = [{"text": t, "start": float(k * 2), "duration": 2.0} for k, t in enumerate(sent_texts)]
            man_segs.append({"index": idx, "file": f"{idx:02d}.wav", "duration": dur, "text": full, "sentences": sents})
            plan_segs.append({
                "index": idx, "status": "ok", "duration": dur, "text": full,
                "clips": [{"source": "/nonexistent.mkv", "start": 0.0, "dur": dur}],
            })
        (ep / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": man_segs}, ensure_ascii=False), encoding="utf-8",
        )
        (ep / "04-clips.approved.json").write_text(
            json.dumps({"segments": plan_segs}, ensure_ascii=False), encoding="utf-8",
        )
        if sub_map is not None:
            (ep / "02-subtitles.json").write_text(json.dumps(sub_map, ensure_ascii=False), encoding="utf-8")
        return ep

    def _forbid_work(self, monkeypatch):
        import tempfile as _tf

        orig_mkdtemp = _tf.mkdtemp

        def guarded_mkdtemp(*a, **kw):
            if kw.get("prefix") == "render-":
                pytest.fail("字幕违规必须在建 render 临时目录前拦截")
            return orig_mkdtemp(*a, **kw)

        monkeypatch.setattr(render, "cut", lambda *a, **kw: pytest.fail("字幕违规必须在 cut 之前拦截"))
        monkeypatch.setattr(render, "ThreadPoolExecutor", lambda *a, **kw: pytest.fail("字幕违规必须在起切片线程池前拦截"))
        monkeypatch.setattr(render.tempfile, "mkdtemp", guarded_mkdtemp)

    def test_D171_书名号长句_23_82_83_经二次断卡通过verify_subtitles(self, tmp_path: Path):
        ep = self._setup_ep(
            tmp_path,
            [
                (23, ["8月15日。", "Aimer 第4张双主打单曲 CD《Anata ni Deawanakereba ~Kasetsutouka~ / Hoshikuzu Venus》正式发售。"]),
                (82, ["紧接着4月7日。", "Aimer 在 Tower Records 涩谷店地下一层办起第一场《Tower of Lovers》——"]),
                (83, ["最特别的一站。", "是四月十一日与十八日分别在东京品川基督教会和大阪举办的教会专场《Premier Live in church》。"]),
            ],
            sub_map={
                "第一": "第1",
                "四月十一日与十八日": "4月11日与18日",
                "Anata ni Deawanakereba ~Kasetsutouka~ / Hoshikuzu Venus": "あなたに出会わなければ 〜夏雪冬花〜 / 星屑ビーナス",
            },
        )
        man = json.loads((ep / "03-audio" / "manifest.json").read_text(encoding="utf-8"))
        plan = json.loads((ep / "04-clips.approved.json").read_text(encoding="utf-8"))
        mapped = render.apply_subtitle_map(man["segments"], render.load_subtitle_map(ep))
        rep = render.verify_subtitles(plan["segments"], mapped)
        assert not rep.empty and not rep.too_wide and not rep.multi and not rep.too_tall

    def test_D171_真实超格卡在切片前fail_fast并列卡号(self, tmp_path: Path, monkeypatch):
        from pipeline import subtitle_metrics as sm

        self._forbid_work(monkeypatch)
        monkeypatch.setattr(sm, "text_px", lambda s: render.line_width(s) * 46.5)

        ep = self._setup_ep(
            tmp_path,
            [
                (23, ["二零一二年。", "东京台场的 Joypolis 馆里架起了初音未来演唱会同款的 Dilad 透射屏。"]),
                (82, ["同年五月。", "之前提到过的乐评频道 Music Synopsis 对这首歌的赞美几乎没有留余地。"]),
                (83, ["紧接着。", "在 supercell 做了第三年主唱之后单飞的 Koeda 迎来了个人第一张迷你专辑。"]),
            ],
            sub_map={
                "第三": "第3",
                "第一": "第1",
            },
        )
        with pytest.raises(SystemExit) as exc_info:
            render.run(ep)
        msg = str(exc_info.value)
        assert "字幕每卡一行" in msg
        for cid in ("23-2", "82-2", "83-2"):
            assert cid in msg
        assert "Dilad" in msg
        assert "Music Synopsis" in msg
        assert "第3年主唱" in msg

    def test_空字幕段在切片前fail_fast(self, tmp_path: Path, monkeypatch):
        from pipeline import subtitle_metrics as sm

        self._forbid_work(monkeypatch)
        monkeypatch.setattr(sm, "text_px", lambda s: render.line_width(s) * 46.5)
        ep = self._setup_ep(tmp_path, [(1, ["   "])])
        with pytest.raises(SystemExit) as exc_info:
            render.run(ep)
        msg = str(exc_info.value)
        assert "字幕无空段" in msg and "1" in msg

    def test_单行像素超宽在切片前fail_fast(self, tmp_path: Path, monkeypatch):
        from pipeline import subtitle_metrics as sm

        self._forbid_work(monkeypatch)
        # 中文标点在 libass 里实际占满格（约 46.5 px）：30 格约定宽度下真实像素达 1860 > 1680
        monkeypatch.setattr(sm, "text_px", lambda s: len(s) * 46.5)
        ep = self._setup_ep(tmp_path, [(4, ["一、" * 20])])
        with pytest.raises(SystemExit) as exc_info:
            render.run(ep)
        msg = str(exc_info.value)
        assert "字幕不超宽" in msg and "字幕每卡一行" in msg and "4-1" in msg and "px" in msg

    @needs_ffmpeg
    @pytest.mark.skipif(not shutil.which("fc-match"), reason="需要 fontconfig (fc-match)")
    def test_D171_真实像素度量在切片前fail_fast(self, tmp_path: Path, monkeypatch):
        self._forbid_work(monkeypatch)
        ep = self._setup_ep(
            tmp_path,
            [
                (1, ["一、" * 20]),
                (82, ["同年五月。", "之前提到过的乐评频道 Music Synopsis 对这首歌的赞美几乎没有留余地。"]),
            ],
        )
        with pytest.raises(SystemExit) as exc_info:
            render.run(ep)
        msg = str(exc_info.value)
        assert "字幕不超宽" in msg and "1-1" in msg
        assert "字幕每卡一行" in msg and "82-2" in msg and "Music Synopsis" in msg


class TestEncoderAndProbes:
    """2026-11 渲染性能优化护栏：硬件编码安全回退、单次 JSON ffprobe 与单遍 HUD 净顶条。"""

    def test_auto模式随硬件探测结果切换且保留限幅色彩(self, monkeypatch):
        monkeypatch.setattr(render, "VT_QUALITY", "75")
        monkeypatch.setattr(render, "PRESET", "faster")
        monkeypatch.setattr(render, "CRF", "18")

        monkeypatch.setattr(render, "_videotoolbox_available", lambda: True)
        vt = render.final_video_encoder_args("auto")
        assert vt[:2] == ["-c:v", "h264_videotoolbox"]
        assert "-color_range" in vt and vt[vt.index("-color_range") + 1] == "tv"
        assert "-pix_fmt" in vt and vt[vt.index("-pix_fmt") + 1] == "yuv420p"
        assert "-spatial_aq" in vt and vt[vt.index("-spatial_aq") + 1] == "1"

        monkeypatch.setattr(render, "_videotoolbox_available", lambda: False)
        sw = render.final_video_encoder_args("auto")
        assert sw == ["-c:v", "libx264", "-preset", "faster", "-crf", "18", "-pix_fmt", "yuv420p"]

    def test_显式libx264不触发vt探测(self, monkeypatch):
        monkeypatch.setattr(render, "_videotoolbox_available",
                            lambda: pytest.fail("libx264 模式不应探测 VideoToolbox"))
        sw = render.final_video_encoder_args("libx264")
        assert sw[:2] == ["-c:v", "libx264"]

    def test_显式videotoolbox不可用报错且非法值报错(self, monkeypatch):
        monkeypatch.setattr(render, "_videotoolbox_available", lambda: False)
        with pytest.raises(SystemExit, match="h264_videotoolbox"):
            render.final_video_encoder_args("videotoolbox")
        with pytest.raises(SystemExit, match="不支持"):
            render.final_video_encoder_args("nvenc")

    def test_vt_quality非法值直接报配置错且不干扰硬件探测(self, monkeypatch):
        render._videotoolbox_available.cache_clear()
        seen_cmds: list[list[str]] = []

        def fake_run(cmd, **kw):
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(render.sys, "platform", "darwin")
        monkeypatch.setattr(render.subprocess, "run", fake_run)
        monkeypatch.setattr(render, "VT_QUALITY", "999")
        try:
            assert render._videotoolbox_available() is True
            assert seen_cmds and seen_cmds[0][seen_cmds[0].index("-q:v") + 1] == render._VT_PROBE_QUALITY
            with pytest.raises(SystemExit, match="vt_quality"):
                render.final_video_encoder_args("videotoolbox")
            with pytest.raises(SystemExit, match="vt_quality"):
                render.final_video_encoder_args("auto")
            monkeypatch.setattr(render, "VT_QUALITY", "bad")
            with pytest.raises(SystemExit, match="vt_quality"):
                render.final_video_encoder_args("videotoolbox")
            # 显式 libx264 不受 vt_quality 影响
            assert render.final_video_encoder_args("libx264")[:2] == ["-c:v", "libx264"]
        finally:
            render._videotoolbox_available.cache_clear()

    def test_脏流帧率与时长防护(self, tmp_path, monkeypatch):
        for bad_fps in ("0/0", "0", "-24", "24/0", "N/A", "1/2/3"):
            with pytest.raises(ValueError):
                render._fps_to_frame_time(bad_fps)

        monkeypatch.setattr(
            render.subprocess, "run",
            lambda *a, **kw: subprocess.CompletedProcess(
                a[0], 0,
                stdout=json.dumps({"format": {"format_name": "mp4", "duration": "N/A"}, "streams": []}),
                stderr="",
            ),
        )
        with pytest.raises(SystemExit, match="时长非法"):
            render._probe_source(tmp_path / "bad.mp4")

        monkeypatch.setattr(
            render.subprocess, "run",
            lambda *a, **kw: subprocess.CompletedProcess(
                a[0], 0,
                stdout=json.dumps({
                    "format": {"format_name": "mp4", "duration": "5.0"},
                    "streams": [{"r_frame_rate": "0/0"}],
                }),
                stderr="",
            ),
        )
        with pytest.raises(SystemExit, match="帧率非法"):
            render._probe_source(tmp_path / "badfps.mp4")

    def test_still_frames相对路径src_cache规范化命中(self, tmp_path: Path, monkeypatch):
        sub = tmp_path / "sub"
        sub.mkdir()
        fake_src = sub / "clip.mp4"
        fake_src.write_bytes(b"stub")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(render, "_source_path", lambda ep, tag: fake_src.resolve())
        monkeypatch.setattr(
            render, "_probe_source",
            lambda p: pytest.fail("规范化后应命中 src_cache，不应重复 ffprobe"),
        )
        cut_infos: list[tuple[float, float, float] | None] = []
        monkeypatch.setattr(
            render, "cut",
            lambda clip, dest, slow=1.0, frames=None, src_info=None: cut_infos.append(src_info),
        )
        plan = {
            "segments": [{"index": 1, "start": 0.0, "dur": 5.0}],
            "blocks": [{"kind": "fg", "start": 5.0, "dur": 4.0, "visual": "S01E01 0:00"}],
        }
        monkeypatch.setattr(render, "music_visual_slots", lambda p: [(5.0, 4.0, "S01E01 0:00")])
        cache = {"sub/clip.mp4": (20.0, 1.0 / 24.0, 0.0)}
        out = render._still_frames(tmp_path, plan, {}, tmp_path, workers=2, src_cache=cache)
        assert len(out) == 1
        assert cut_infos == [(20.0, 1.0 / 24.0, 0.0)]

    def test_音乐期视频前置失败立即触发cancel且不阻塞异常传播(self, tmp_path: Path, monkeypatch):
        import time as _time
        from pipeline import chapters as chapters_mod, music as music_mod

        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "01-topic.md").write_text("类型: 试听\n", encoding="utf-8")
        (ep / "02-script.md").write_text("# test\n", encoding="utf-8")
        wav = ep / "03-audio" / "01.wav"
        wav.write_bytes(b"stub")
        src = tmp_path / "src.mp4"
        src.write_bytes(b"stub")
        man = {"segments": [{"index": 1, "file": "01.wav", "duration": 2.0, "text": "一句", "sentences": None}]}
        plan = {"segments": [{"index": 1, "status": "ok", "duration": 2.0, "text": "一句",
                              "clips": [{"source": str(src), "start": 0.0, "dur": 2.0}]}]}
        (ep / "03-audio" / "manifest.json").write_text(json.dumps(man), encoding="utf-8")
        (ep / "04-clips.approved.json").write_text(json.dumps(plan), encoding="utf-8")
        mplan = {"segments": [{"index": 1, "start": 0.0, "dur": 2.0}], "blocks": [], "total_duration": 2.0}

        monkeypatch.setattr(render, "verify_script_vo_hash", lambda *a, **kw: None)
        monkeypatch.setattr(render, "verify_alignment", lambda *a, **kw: [])
        monkeypatch.setattr(render, "verify_subtitles", lambda *a, **kw: None)
        monkeypatch.setattr(render, "_maybe_music_plan", lambda *a, **kw: mplan)
        monkeypatch.setattr(render, "music_visual_slots", lambda *a, **kw: [])
        monkeypatch.setattr(render, "check_tiling", lambda *a, **kw: None)
        monkeypatch.setattr(render, "_probe_source", lambda *a, **kw: (10.0, 1.0 / 24.0, 0.0))
        monkeypatch.setattr(render, "cut", lambda clip, dest, **kw: dest.write_bytes(b"c"))
        monkeypatch.setattr(music_mod, "parse_script_music", lambda *a, **kw: [])
        monkeypatch.setattr(music_mod, "bgm_source_issue", lambda *a, **kw: None)
        monkeypatch.setattr(music_mod, "music_gaps", lambda *a, **kw: [])
        monkeypatch.setattr(chapters_mod, "parse_script_chapters", lambda *a, **kw: None)
        monkeypatch.setattr(chapters_mod, "collect_music_hud_spans", lambda *a, **kw: ())

        cancel_seen = []

        def slow_audio(*a, cancel=None, **kw):
            cancel_seen.append(cancel)
            if cancel is not None:
                cancel.wait(timeout=5.0)
            return tmp_path / "voice.wav", {}

        monkeypatch.setattr(render, "_prepare_audio", slow_audio)
        monkeypatch.setattr(render, "_still_frames", lambda *a, **kw: (_ for _ in ()).throw(SystemExit("FAIL still boom")))

        t0 = _time.monotonic()
        with pytest.raises(SystemExit, match="still boom"):
            render.run(ep)
        elapsed = _time.monotonic() - t0
        assert elapsed < 1.0, f"视频失败后不应等待后台音频线程：{elapsed:.2f}s"
        assert cancel_seen and cancel_seen[0] is not None and cancel_seen[0].is_set()

    def test_非darwin平台vt探测直接返回False(self, monkeypatch):
        render._videotoolbox_available.cache_clear()
        monkeypatch.setattr(render.sys, "platform", "linux")
        monkeypatch.setattr(render.subprocess, "run",
                            lambda *a, **kw: pytest.fail("非 macOS 不应拉起 ffmpeg 探测 VT"))
        try:
            assert render._videotoolbox_available() is False
        finally:
            render._videotoolbox_available.cache_clear()

    def test_音频编码参数随aac_at探测切换(self, monkeypatch):
        monkeypatch.setattr(render, "_aac_at_available", lambda: True)
        assert render.final_audio_encoder_args() == ["-c:a", "aac_at", "-b:a", "192k", "-ar", "48000"]

        monkeypatch.setattr(render, "_aac_at_available", lambda: False)
        assert render.final_audio_encoder_args() == ["-c:a", "aac", "-b:a", "256k", "-ar", "48000"]

    def test_aac_at探测区分平台与ffmpeg返回码(self, monkeypatch):
        render._aac_at_available.cache_clear()
        monkeypatch.setattr(render.sys, "platform", "linux")
        monkeypatch.setattr(render.subprocess, "run",
                            lambda *a, **kw: pytest.fail("非 macOS 不应拉起 ffmpeg 探测 aac_at"))
        try:
            assert render._aac_at_available() is False
        finally:
            render._aac_at_available.cache_clear()

        seen_cmds: list[list[str]] = []

        def fake_ok(cmd, **kw):
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(render.sys, "platform", "darwin")
        monkeypatch.setattr(render.subprocess, "run", fake_ok)
        try:
            assert render._aac_at_available() is True
            assert seen_cmds and "aac_at" in seen_cmds[0] and "-f" in seen_cmds[0]
        finally:
            render._aac_at_available.cache_clear()

        monkeypatch.setattr(render.subprocess, "run",
                            lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "err"))
        try:
            assert render._aac_at_available() is False
        finally:
            render._aac_at_available.cache_clear()

        def boom(*a, **kw):
            raise OSError("no ffmpeg")

        monkeypatch.setattr(render.subprocess, "run", boom)
        try:
            assert render._aac_at_available() is False
        finally:
            render._aac_at_available.cache_clear()

    @pytest.mark.parametrize("with_hud", [False, True])
    def test_run两条合成路径都接线final_audio_encoder_args(self, tmp_path: Path, monkeypatch, with_hud: bool):
        from pipeline import chapters as chapters_mod

        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "01-topic.md").write_text("类型: 杂谈\n", encoding="utf-8")
        (ep / "03-audio" / "01.wav").write_bytes(b"")
        (ep / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "file": "01.wav", "duration": 2.0, "text": "甲。", "sentences": None}]}),
            encoding="utf-8",
        )
        (ep / "04-clips.approved.json").write_text(
            json.dumps({"segments": [{"index": 1, "status": "ok", "duration": 2.0, "text": "甲。",
                                      "clips": [{"source": str(tmp_path / "src.mp4"), "start": 0.0, "dur": 2.0}]}]}),
            encoding="utf-8",
        )

        sentinel_audio = ["-c:a", "aac_at", "-b:a", "192k", "-ar", "48000"]
        monkeypatch.setattr(render, "final_video_encoder_args", lambda: ["-c:v", "libx264"])
        monkeypatch.setattr(render, "final_audio_encoder_args", lambda: list(sentinel_audio))
        monkeypatch.setattr(render, "verify_subtitles", lambda *a, **kw: None)
        monkeypatch.setattr(render, "cut", lambda *a, **kw: None)
        monkeypatch.setattr(render, "check_video_track", lambda *a, **kw: None)
        monkeypatch.setattr(render, "_prepare_audio", lambda *a, **kw: (
            tmp_path / "voice.wav",
            {"input_i": "-16", "input_tp": "-2", "input_lra": "3", "input_thresh": "-26", "target_offset": "0"},
        ))
        monkeypatch.setattr(render, "_maybe_music_plan", lambda *a, **kw: None)
        monkeypatch.setattr(render, "_bgm_plan", lambda *a, **kw: None)
        monkeypatch.setattr(chapters_mod, "collect_music_hud_spans", lambda *a, **kw: (
            (chapters_mod.MusicHudSpan(title="T", start=0.0, end=2.0),) if with_hud else ()
        ))
        monkeypatch.setattr(render.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""))

        captured: list[list[str]] = []

        def fake_write_final(episode, work, cmd, *, extra_args=None):
            captured.append(cmd)
            out = episode / render.FINAL
            out.write_bytes(b"ok")
            return out

        monkeypatch.setattr(render, "_write_final", fake_write_final)
        render.run(ep)
        assert len(captured) == 1
        cmd = captured[0]
        i = cmd.index("-c:a")
        assert cmd[i:i + len(sentinel_audio)] == sentinel_audio

    def test_write_final带extra_args失败清partial保留旧成片(self, tmp_path, monkeypatch):
        (tmp_path / render.FINAL).write_bytes(b"old")
        seen = []

        def fake_run(cmd, **kw):
            seen.append(cmd)
            (tmp_path / render.FINAL_PART).write_bytes(b"half")
            raise subprocess.CalledProcessError(1, cmd)

        monkeypatch.setattr(render.subprocess, "run", fake_run)
        with pytest.raises(subprocess.CalledProcessError):
            render._write_final(tmp_path, tmp_path, ["ffmpeg"], extra_args=["-map", "[hout]", "top.mp4"])
        assert seen and seen[0][-3:] == ["-map", "[hout]", "top.mp4"]
        assert (tmp_path / render.FINAL).read_bytes() == b"old"
        assert not (tmp_path / render.FINAL_PART).exists()

    @needs_ffmpeg
    def test_probe_source与probe_cut_result等价旧函数且拒收静态图(self, tmp_path: Path):
        mp4 = tmp_path / "v.mp4"
        _ff("-f", "lavfi", "-i", "testsrc2=size=64x64:rate=30000/1001:duration=1.5",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.8",
            "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(mp4))
        dur, ft, gap = render._probe_source(mp4)
        ref_dur = render.duration(mp4)
        assert dur == pytest.approx(ref_dur, abs=1e-6)
        assert ft == pytest.approx(render.frame_time(mp4), abs=1e-6)
        assert gap == pytest.approx(render._video_tail_gap(mp4, ref_dur), abs=1e-6)
        assert gap > 0.1

        n_pkt, cut_dur = render._probe_cut_result(mp4)
        assert n_pkt == render.frame_count(mp4)
        assert cut_dur == pytest.approx(ref_dur, abs=1e-6)

        img = tmp_path / "still.png"
        _ff("-f", "lavfi", "-i", "color=c=red:s=64x64", "-frames:v", "1", str(img))
        with pytest.raises(SystemExit, match="静态图片"):
            render._probe_source(img)
        with pytest.raises(SystemExit, match="静态图片"):
            render._probe_cut_result(img)

    @needs_ffmpeg
    def test_单遍合成同时落盘05_final与hud_clean_top_异源拼接零丢包(self, tmp_path: Path, monkeypatch):
        """端到端真实产物护栏（B1）：异源 concat（tv/yuv420p 与 pc/yuvj420p 切换）+ HUD 单遍 split=2
        必须把 loudnorm 放在独立 -af 链；若错塞进视频 -filter_complex，libavfilter 触发 reinit_filters
        会静默丢弃 ~3s/次音频包，本测试直接核查真实产物 AAC 包数与包时长连续性。"""
        from pipeline import chapters as chapters_mod, qc

        monkeypatch.setattr(render, "W", 160)
        monkeypatch.setattr(render, "H", 90)
        monkeypatch.setattr(render, "MARGIN_LR", 10)
        monkeypatch.setattr(render, "MARGIN_V", 10)
        monkeypatch.setattr(render, "FONT_SIZE", 12)
        monkeypatch.setattr(render, "ENCODER", "libx264")
        monkeypatch.setattr(render, "PRESET", "ultrafast")
        monkeypatch.setattr(
            chapters_mod, "collect_music_hud_spans",
            lambda mplan, bplan, total: (chapters_mod.MusicHudSpan(title="Test Track", start=0.0, end=total),),
        )

        # 构造两种不同 color_range/pix_fmt 的真实源片（tv/yuv420p 与 pc/yuvj420p），
        # 复现多源番剧/实拍/定格拼接时触发 libavfilter reinit_filters 的真实边界。
        src_tv = tmp_path / "src_tv.mp4"
        src_pc = tmp_path / "src_pc.mp4"
        _ff("-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24000/1001:duration=6.0",
            "-vf", "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709,format=yuv420p",
            "-c:v", "libx264", "-preset", "ultrafast", str(src_tv))
        _ff("-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24000/1001:duration=6.0",
            "-vf", "setparams=range=pc:color_primaries=smpte170m:color_trc=smpte170m:colorspace=smpte170m,format=yuvj420p",
            "-c:v", "libx264", "-preset", "ultrafast", str(src_pc))
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "01-topic.md").write_text("类型: 杂谈\n", encoding="utf-8")
        man, segs = [], []
        # 3 段 × 4.5s = 13.5s（每段 > 3s 以便 loudnorm 缓冲写满并暴露 reinit 丢包）
        for i, (src, d) in enumerate(((src_tv, 4.5), (src_pc, 4.5), (src_tv, 4.5)), 1):
            wav = ep / "03-audio" / f"{i:02d}.wav"
            _ff("-f", "lavfi", "-i", f"sine=frequency={260 + 40 * i}:sample_rate=48000", "-t", str(d),
                "-ac", "1", str(wav))
            real_d = render.duration(wav)
            man.append({"index": i, "file": wav.name, "duration": real_d, "text": f"第{i}段。",
                        "sentences": None})
            segs.append({"index": i, "status": "ok", "duration": real_d, "text": f"第{i}段。",
                         "clips": [{"source": str(src), "start": 0.0, "dur": real_d}]})
        (ep / "03-audio" / "manifest.json").write_text(json.dumps({"segments": man}), encoding="utf-8")
        (ep / "04-clips.approved.json").write_text(json.dumps({"segments": segs}), encoding="utf-8")

        out = render.run(ep)
        clean_top = ep / "_agent" / "hud_clean_top.mp4"
        assert out.is_file() and clean_top.is_file()
        total = sum(m["duration"] for m in man)
        want_frames = render.span_frames(0.0, total)
        assert render.frame_count(clean_top) == want_frames
        dims = render._ffprobe(clean_top, "stream=width,height", "v:0")
        assert dims == f"160,{chapters_mod.hud_strip_height(90)}"

        # 真实产物音频包完整性断言：0 处 PTS 断洞，AAC 包覆盖时长与容器时长一致
        a_info = json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=sample_rate,nb_frames,duration", "-of", "json", str(out)],
            capture_output=True, text=True, check=True,
        ).stdout)["streams"][0]
        adur = float(a_info["duration"])
        pkt_dur = int(a_info["nb_frames"]) * 1024 / int(a_info["sample_rate"])
        assert adur - pkt_dur < 0.2, f"疑似 loudnorm 重建丢包：容器 {adur:.3f}s，包覆盖仅 {pkt_dur:.3f}s"
        pkt_chk = qc._audio_packet_check(out, adur)
        assert pkt_chk is not None and pkt_chk.ok is True


class TestM1LiveActionRender:
    """M1：隔行去拉丝、HDR10/HLG BT.709 色调映射、4:3 模糊背景、硬字幕底框与池级 vt_quality。"""

    def test_SDR逐行默认滤镜串逐字节不变(self):
        vf, is_cx = render.build_video_filter(None, width=1920, height=1080)
        assert is_cx is False
        assert vf == (
            "scale=1920:1080:force_original_aspect_ratio=decrease,"
            "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p"
        )

    @pytest.mark.parametrize("transfer", ["smpte2084", "arib-std-b67"])
    def test_HDR10与HLG注入线性化与Hable色调映射回BT709(self, transfer):
        vf, is_cx = render.build_video_filter({"color_transfer": transfer}, width=1920, height=1080)
        assert is_cx is False
        assert "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p" in vf
        assert "bwdif" not in vf

    @pytest.mark.parametrize("field_order", ["tt", "bb", "tb", "bt"])
    def test_隔行片源前置bwdif_与HDR同时存在时bwdif在色调映射之前(self, field_order):
        vf, is_cx = render.build_video_filter(
            {"field_order": field_order, "color_transfer": "smpte2084"},
            width=1920, height=1080,
        )
        assert is_cx is False
        assert vf.startswith("bwdif=mode=send_frame:parity=auto:deint=interlaced,")
        assert vf.index("bwdif") < vf.index("tonemap=tonemap=hable")

    def test_pillarbox_blur构造复合滤镜链与优先级解析(self, tmp_path, monkeypatch):
        from pipeline import paths as _paths

        fc, is_cx = render.build_video_filter(
            {"field_order": "tt"}, width=1920, height=1080, pillarbox_mode="blur"
        )
        assert is_cx is True
        assert "bwdif=mode=send_frame:parity=auto:deint=interlaced,split=2[bg][fg];" in fc
        assert "gblur=sigma=24" in fc and "overlay=(W-w)/2:(H-h)/2" in fc and fc.endswith("[vout]")

        with pytest.raises(SystemExit, match="pillarbox_mode"):
            render.build_video_filter(pillarbox_mode="stretch")

        monkeypatch.setattr(_paths, "_CONF", {"video": {"pillarbox_by_pool": {"档案池": "blur"}}})
        ep = _topic(tmp_path, "番: 档案池\n")
        assert render.resolve_pillarbox_mode(ep, "档案池") == "blur"
        assert render.resolve_pillarbox_mode(ep, "普通番") == "black"
        ep_override = _topic(tmp_path / "ov", "番: 普通番\n画幅填充: blur\n")
        assert render.resolve_pillarbox_mode(ep_override, "普通番") == "blur"

    def test_硬字幕底框bg_box默认关闭_开启后写BorderStyle3并支持池级期级覆盖(self, tmp_path, monkeypatch):
        from pipeline import paths as _paths

        segments = [{"index": 1, "duration": 2.0}]
        audio = [{"index": 1, "text": "这是一句测试字幕。", "duration": 2.0,
                  "sentences": [{"text": "这是一句测试字幕。", "start": 0.0, "duration": 2.0}]}]

        plain = render.build_ass(segments, audio, tmp_path / "plain.ass").read_text(encoding="utf-8")
        boxed = render.build_ass(
            segments, audio, tmp_path / "boxed.ass", bg_box=True, margin_v=110
        ).read_text(encoding="utf-8")
        assert ",1,3,1,2," in plain and ",3,8,0,2," not in plain
        assert ",3,8,0,2," in boxed and "&H66000000" in boxed and ",110,1\n" in boxed

        monkeypatch.setattr(_paths, "_CONF", {"subtitle": {"bg_box_by_pool": {"纪录片": True}}})
        assert render.resolve_subtitle_style(None, "普通番")["bg_box"] is False
        assert render.resolve_subtitle_style(None, "纪录片")["bg_box"] is True
        ep = _topic(tmp_path / "ep_box", "番: 普通番\n字幕底框: 开\n字幕下边距: 105\n")
        st = render.resolve_subtitle_style(ep, "普通番")
        assert st == {"bg_box": True, "margin_v": 105}

    def test_vt_quality_by_pool按素材池覆盖并保留默认75(self, monkeypatch):
        from pipeline import paths as _paths

        monkeypatch.setattr(render, "VT_QUALITY", "75")
        monkeypatch.setattr(render, "_videotoolbox_available", lambda: True)
        monkeypatch.setattr(_paths, "_CONF", {"video": {"vt_quality_by_pool": {"奥本海默": 66}}})

        default_args = render.final_video_encoder_args("auto", pool="春物")
        film_args = render.final_video_encoder_args("auto", pool="奥本海默")
        assert default_args[default_args.index("-q:v") + 1] == "75"
        assert film_args[film_args.index("-q:v") + 1] == "66"

    def test_margin_v覆盖同步影响inspect_subtitles最大行数(self):
        items = [("", {"index": 1, "duration": 2.0, "text": "测试。"}, {"index": 1, "duration": 2.0, "text": "测试。"})]
        rep_default = render.inspect_subtitles(items, check_px=False)
        rep_raised = render.inspect_subtitles(items, check_px=False, margin_v=300)
        assert rep_raised.max_lines < rep_default.max_lines

    def test_真实ffmpeg_缺失VUI的HDR10与HLG及blur加slow加tpad全部通过(self, tmp_path):
        """Blocker 2 & Major 5 回归：真实合成缺失 colormatrix/colorprim 的 HDR10/HLG 样本与 4:3 blur+slow 样本，
        实跑 ffmpeg 验证 zscale 色调映射与复合滤镜链 0 报错且产出 yuv420p。"""
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            pytest.skip("需要 ffmpeg/ffprobe")

        # 1. 三组缺失 VUI 的 HDR10 / HLG 样本（libx265 省略 colormatrix 或 colorprim）
        hdr_cases = [
            ("hdr10_nomatrix.mkv", "transfer=smpte2084:colorprim=bt2020"),
            ("hdr10_noprim.mkv", "transfer=smpte2084:colormatrix=bt2020nc"),
            ("hlg_nomatrix.mkv", "transfer=arib-std-b67:colorprim=bt2020"),
        ]
        for fname, x265_vui in hdr_cases:
            src = tmp_path / fname
            r_gen = subprocess.run([
                "ffmpeg", "-nostdin", "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc2=s=160x90:r=24:d=0.5",
                "-pix_fmt", "yuv420p10le",
                "-c:v", "libx265", "-preset", "ultrafast",
                "-x265-params", f"log-level=error:{x265_vui}",
                str(src),
            ], capture_output=True, text=True)
            if r_gen.returncode != 0:
                pytest.skip(f"当前 ffmpeg 无法用 libx265 合成 HDR 样本：{r_gen.stderr}")

            spec = render._probe_source_spec(src)
            assert render.is_hdr_spec(spec) is True, (fname, spec)
            vf, is_cx = render.build_video_filter(spec, width=160, height=90)
            assert is_cx is False and "setparams=" in vf
            out = tmp_path / f"out_{fname}.mp4"
            r_run = subprocess.run([
                "ffmpeg", "-nostdin", "-y", "-v", "error",
                "-i", str(src), "-frames:v", "4", "-an", "-sn",
                "-vf", vf, "-c:v", "libx264", "-preset", "ultrafast", str(out),
            ], capture_output=True, text=True)
            assert r_run.returncode == 0, f"{fname} 渲染失败：{r_run.stderr}"
            pix = render._ffprobe(out, "stream=pix_fmt", "v:0")
            assert pix == "yuv420p"

        # 复审 Minor 2 回归：受损 VUI（reserved / unspecified）须白名单兜底至 bt2020/bt2020nc，避免 setparams exit 234
        vf_bad_vui, _ = render.build_video_filter(
            {"color_transfer": "smpte2084", "color_primaries": "reserved", "color_space": "unspecified"},
            width=160, height=90,
        )
        assert "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc" in vf_bad_vui

        # 2. 真实 4:3 样本走 blur + slow + tpad 复合滤镜链
        src_43 = tmp_path / "archive_43.mp4"
        subprocess.run([
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=s=120x90:r=24:d=1.0",
            "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", str(src_43),
        ], check=True, capture_output=True)
        out_blur = tmp_path / "blur_out.mp4"
        fc, is_cx = render.build_video_filter(
            None, width=160, height=90, slow=1.5, pad=0.25, pillarbox_mode="blur"
        )
        assert is_cx is True
        r_blur = subprocess.run([
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-ss", "0.000", "-t", "0.500", "-i", str(src_43),
            "-frames:v", "18", "-an", "-sn",
            "-filter_complex", fc, "-map", "[vout]",
            "-r", "24", "-c:v", "libx264", "-preset", "ultrafast", str(out_blur),
        ], capture_output=True, text=True)
        assert r_blur.returncode == 0, r_blur.stderr
        assert render.frame_count(out_blur) == 18
        assert render._ffprobe(out_blur, "stream=width,height", "v:0") == "160,90"


class TestM2SoundbiteStereoAndSpSubs:
    """M2：原声段响度与短淡入、audio_stream 选轨、5.1 对白保护下混、立体声混音链与 SPxx 字幕放开。"""

    def test_audio_slice_params区分原声段与音乐前景(self):
        # 原声段：语音级 -16.0 LUFS + 默认 0.06s 短斜坡（可自定义）
        sb_lufs, sb_fade = render.audio_slice_params({"kind": "soundbite", "label": "C1"})
        assert sb_lufs == pytest.approx(render.SOUNDBITE_LUFS)
        assert sb_fade == pytest.approx(0.06)
        assert sb_lufs != pytest.approx(render.FOREGROUND_LUFS)
        assert sb_fade < render.VOL_RAMP

        sb_custom = render.audio_slice_params({"kind": "soundbite", "label": "C2", "fade_s": 0.12})
        assert sb_custom == (pytest.approx(render.SOUNDBITE_LUFS), pytest.approx(0.12))

        # 既有音乐段音画同源块行为保持不变（-19.0 LUFS + 0.5s）
        mus_lufs, mus_fade = render.audio_slice_params({"label": "M1", "avsync": "EGOIST SP04"})
        assert mus_lufs == pytest.approx(render.FOREGROUND_LUFS)
        assert mus_fade == pytest.approx(render.VOL_RAMP)

    def test_resolve_audio_stream_spec与5_1下混滤镜生成(self):
        assert render.resolve_audio_stream_spec(None) == "a:0"
        assert render.resolve_audio_stream_spec({}) == "a:0"
        assert render.resolve_audio_stream_spec({"audio_stream": 2}) == "a:2"
        with pytest.raises(SystemExit, match="audio_stream"):
            render.resolve_audio_stream_spec({"audio_stream": -1})

        assert render.surround_downmix_filter(None) is None
        assert render.surround_downmix_filter(1) is None
        assert render.surround_downmix_filter(2) is None
        pan6 = render.surround_downmix_filter(6)
        pan8 = render.surround_downmix_filter(8)
        assert pan6 == render.SURROUND_DOWNMIX_FILTER == pan8
        assert "0.707*FC" in pan6 and "0.35*BL" in pan6 and "0.35*SL" in pan6

        cmd_51 = render.build_source_audio_extract_cmd(
            Path("/tmp/film.mkv"), Path("/tmp/out.wav"), 12.5, 8.0,
            audio_stream="a:1", channels=6,
        )
        assert "-map" in cmd_51 and cmd_51[cmd_51.index("-map") + 1] == "0:a:1"
        assert "-af" in cmd_51 and cmd_51[cmd_51.index("-af") + 1] == render.SURROUND_DOWNMIX_FILTER
        assert cmd_51[cmd_51.index("-ac") + 1] == "2"
        assert cmd_51[cmd_51.index("-c:a") + 1] == "pcm_f32le"

        cmd_20 = render.build_source_audio_extract_cmd(
            Path("/tmp/film.mkv"), Path("/tmp/out.wav"), 12.5, 8.0,
            audio_stream="a:0", channels=2,
        )
        assert "-af" not in cmd_20 and cmd_20[cmd_20.index("-ac") + 1] == "2"
        assert cmd_20[cmd_20.index("-c:a") + 1] == "pcm_f32le"

    def test_build_bgm_mute_expr与build_stereo_mix_filter纯函数(self):
        assert render.build_bgm_mute_expr([]) is None
        expr = render.build_bgm_mute_expr([(10.0, 20.0), (30.0, 35.0)], ramp_s=0.3)
        assert expr is not None
        assert "/0.000" not in expr
        assert "lt(t,9.700)" in expr and "lt(t,20.000)" in expr and "lt(t,35.000)" in expr

        # B1：极小起点 / 极小斜坡不得产生 /0.000 除零
        expr_tiny = render.build_bgm_mute_expr([(0.0002, 5.0)], ramp_s=0.3)
        assert expr_tiny is not None and "/0.000" not in expr_tiny
        expr_tiny_r = render.build_bgm_mute_expr([(10.0, 15.0)], ramp_s=0.0001)
        assert expr_tiny_r is not None and "/0.000" not in expr_tiny_r

        # M1：立体声侧链必须带 level_sc=1.4142 补偿单声道恒功率上混 -3.01 dB
        fg_bgm_sb = render.build_stereo_mix_filter(40.0, has_bgm=True, has_soundbite=True)
        assert "aformat=channel_layouts=stereo[bed]" in fg_bgm_sb
        assert "sidechaincompress" in fg_bgm_sb and "level_sc=1.4142" in fg_bgm_sb
        assert "[duck][vo][sb]amix=inputs=3" in fg_bgm_sb

        fg_sb_only = render.build_stereo_mix_filter(40.0, has_bgm=False, has_soundbite=True)
        assert "sidechaincompress" not in fg_sb_only
        assert "[vo][sb]amix=inputs=2" in fg_sb_only

    def test_music_visual_slots支持原声段音画同源与压画面Broll(self):
        plan = {
            "segments": [{"index": 1, "start": 0.0, "dur": 10.0}],
            "blocks": [
                {"kind": "soundbite", "label": "C1", "start": 10.0, "dur": 8.0,
                 "avsync": "奥本海默 SP01", "t0": 12.5, "visual": None},
                {"kind": "soundbite", "label": "C2", "start": 18.0, "dur": 6.0,
                 "avsync": "奥本海默 SP01", "t0": 30.0, "visual": "奥本海默 SP02 01:05.00"},
            ],
            "tracks": [],
        }
        assert render.music_visual_slots(plan) == [
            (10.0, 8.0, "奥本海默 SP01 12.50"),
            (18.0, 6.0, "奥本海默 SP02 01:05.00"),
        ]

    def test_SPxx原声字幕放开_有索引烧录_显式开无索引报错_未显式开无索引兼容跳过(self, tmp_path, monkeypatch):
        from pipeline import subcues

        monkeypatch.setattr(render.bgm, "anime_of", lambda ep: "奥本海默")
        monkeypatch.setattr(render.bgm, "animes_of", lambda ep: ["奥本海默"])
        cues_db = {
            ("奥本海默", "SP01"): [(10.0, 13.0, "我成了死神。"), (14.0, 17.0, "世界的毁灭者。")],
        }
        monkeypatch.setattr(subcues, "load_cues", lambda anime, key: cues_db.get((anime, key)))

        # 1. SP01 有索引且未设关 → 正常烧录同步中文字幕
        sb_ok = {"kind": "soundbite", "label": "C1", "avsync": "奥本海默 SP01", "t0": 9.0, "dur": 10.0, "start": 20.0}
        assert render._avsync_cues(tmp_path, {"blocks": [sb_ok]}) == [
            (21.0, 24.0, "我成了死神。"),
            (25.0, 28.0, "世界的毁灭者。"),
        ]

        # 2. SP01 设原声字幕: 关 → 跳过
        sb_off = {**sb_ok, "src_subs": False}
        assert render._avsync_cues(tmp_path, {"blocks": [sb_off]}) == []

        # 3. SP02 无索引、未显式写开 → 静默跳过（兼容老 SP Live/MV）
        sb_sp_default = {"kind": "soundbite", "label": "C2", "avsync": "奥本海默 SP02", "t0": 0.0, "dur": 5.0, "start": 0.0}
        assert render._avsync_cues(tmp_path, {"blocks": [sb_sp_default]}) == []

        # 4. SP02 无索引、显式写原声字幕: 开 → 硬报错
        sb_sp_explicit = {**sb_sp_default, "src_subs_explicit": True}
        with pytest.raises(SystemExit, match="原声字幕: 关"):
            render._avsync_cues(tmp_path, {"blocks": [sb_sp_explicit]})

    def test_仅有原声段时run不触发D89和D133并沿用01_BGM配置(self, tmp_path: Path, monkeypatch):
        """解耦验证：只有 `## 原声段` 没有 `## 音乐段` 时，render.run 沿用 _bgm_plan 且不报 D89/D133。"""
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "01-topic.md").write_text("番: 奥本海默\nBGM:\n  - 主题曲\n", encoding="utf-8")
        (ep / "02-script.md").write_text(
            "## 段落 1\n\n配音：第一段。\n\n"
            "## 原声段 C1\n\n来源: `奥本海默 SP01` 00:00.00-00:03.00\n原声字幕: 关\n",
            encoding="utf-8",
        )
        from pipeline.align import compute_script_vo_hash
        (ep / "03-audio" / "01.wav").write_bytes(b"")
        (ep / "03-audio" / "manifest.json").write_text(
            json.dumps({
                "script_vo_hash": compute_script_vo_hash(ep / "02-script.md"),
                "segments": [{"index": 1, "file": "01.wav", "duration": 2.0, "text": "第一段。", "sentences": None}],
            }),
            encoding="utf-8",
        )
        (ep / "04-clips.approved.json").write_text(
            json.dumps({
                "total_duration": 2.0,
                "segments": [{"index": 1, "status": "ok", "duration": 2.0, "text": "第一段。",
                              "clips": [{"source": str(tmp_path / "src.mp4"), "start": 0.0, "dur": 2.0}]}],
            }),
            encoding="utf-8",
        )

        seen_bgm_args: list[tuple] = []
        fake_bgm_plan = [({"name": "主题曲", "path": "x.wav", "dur": 100.0, "lufs": -14.0}, 0.0, 0.0)]
        monkeypatch.setattr(render, "_bgm_plan", lambda e, tot, sts: (seen_bgm_args.append((tot, sts)), fake_bgm_plan)[1])
        monkeypatch.setattr(render, "verify_subtitles", lambda *a, **kw: None)
        monkeypatch.setattr(render, "cut", lambda *a, **kw: None)
        monkeypatch.setattr(render, "_still_frames", lambda *a, **kw: [(tmp_path / "sb.mp4", 3.0, 2.0, 72)])
        monkeypatch.setattr(render, "check_video_track", lambda *a, **kw: None)
        seen_prepare: list[tuple] = []
        monkeypatch.setattr(
            render, "_prepare_audio",
            lambda e, ad, mf, mp, bp, w, **kw: (
                seen_prepare.append((mp["has_music_blocks"], bp)),
                (tmp_path / "voice.wav", {"input_i": "-16", "input_tp": "-2", "input_lra": "3", "input_thresh": "-26", "target_offset": "0"}),
            )[1],
        )
        monkeypatch.setattr(render, "final_video_encoder_args", lambda: ["-c:v", "libx264"])
        monkeypatch.setattr(render, "final_audio_encoder_args", lambda: ["-c:a", "aac", "-b:a", "256k", "-ar", "48000"])
        monkeypatch.setattr(render.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""))

        captured_cmds: list[list[str]] = []
        monkeypatch.setattr(
            render, "_write_final",
            lambda e, w, cmd, *, extra_args=None: (captured_cmds.append(cmd), (e / render.FINAL).write_bytes(b"ok"), e / render.FINAL)[2],
        )
        render.run(ep)
        assert seen_bgm_args == [(5.0, [0.0])]
        assert seen_prepare == [(False, fake_bgm_plan)]
        assert captured_cmds and "-ac" in captured_cmds[0]
        assert captured_cmds[0][captured_cmds[0].index("-ac") + 1] == "2"

    @needs_ffmpeg
    def test_真实ffmpeg_5_1对白保护下混与BGM原声段静音让路(self, tmp_path: Path):
        """实跑 ffmpeg 验证：5.1 中置 FC 对白被保住且输出 2ch；BGM 在原声段槽位实测能量静默、槽后恢复。"""
        # 1. 构造 5.1 源片：中置 FC = 1000Hz（对白），环绕 BL/BR = 250Hz（环境声），其余静音
        src_51 = tmp_path / "film_51.mkv"
        subprocess.run([
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=1.0",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=1.0",
            "-f", "lavfi", "-i", "sine=f=1000:r=48000:d=1.0",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=1.0",
            "-f", "lavfi", "-i", "sine=f=250:r=48000:d=1.0",
            "-f", "lavfi", "-i", "sine=f=250:r=48000:d=1.0",
            "-filter_complex",
            "[0:a][1:a][2:a][3:a][4:a][5:a]join=inputs=6:channel_layout=5.1"
            ":map=0.0-FL|1.0-FR|2.0-FC|3.0-LFE|4.0-BL|5.0-BR[a]",
            "-map", "[a]", "-c:a", "flac", str(src_51),
        ], check=True, capture_output=True)

        out_wav = tmp_path / "downmix.wav"
        cmd = render.build_source_audio_extract_cmd(src_51, out_wav, 0.0, 1.0, audio_stream="a:0", channels=6)
        subprocess.run(cmd, check=True, capture_output=True)
        assert render._ffprobe(out_wav, "stream=channels", "a:0") == "2"
        # 5.1 对白保护下混：FC (0.707) 比环绕 BL/BR (0.35) 实测高 ~6 dB（20*log10(0.707/0.35)=6.1 dB）
        import re as _re

        def _band_db(freq: int) -> float:
            r = subprocess.run([
                "ffmpeg", "-nostdin", "-loglevel", "info", "-i", str(out_wav),
                "-af", f"bandpass=f={freq}:width_type=h:w=80,volumedetect", "-f", "null", "-",
            ], capture_output=True, text=True, check=True)
            m = _re.search(r"mean_volume:\s*([-\d.]+)\s*dB", r.stderr)
            assert m is not None
            return float(m.group(1))

        fc_db = _band_db(1000)
        sur_db = _band_db(250)
        assert fc_db - sur_db >= 5.0, f"中置对白({fc_db}dB)应明显高于环绕声({sur_db}dB)"

        # 2. 真实立体声 BGM 经过 build_bgm_mute_expr 在 [2.0, 4.0] 槽位完全静音、槽前与槽后正常发声
        bgm_src = tmp_path / "bgm_stereo.wav"
        subprocess.run([
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=f=440:r=48000:d=6.0",
            "-f", "lavfi", "-i", "sine=f=660:r=48000:d=6.0",
            "-filter_complex", "[0:a][1:a]join=inputs=2:channel_layout=stereo[a]",
            "-map", "[a]", "-c:a", "pcm_s16le", str(bgm_src),
        ], check=True, capture_output=True)
        plan = [({"name": "测试BGM", "path": str(bgm_src), "dur": 6.0, "lufs": -16.0}, 0.0, 0.0)]
        bed = render._bgm_bed(plan, 6.0, tmp_path, mute_slots=[(2.0, 4.0)])
        assert bed is not None
        assert render._ffprobe(bed, "stream=channels", "a:0") == "2"

        def _window_mean_db(st: float, dur: float) -> float:
            r = subprocess.run([
                "ffmpeg", "-nostdin", "-loglevel", "info",
                "-ss", f"{st:.2f}", "-t", f"{dur:.2f}", "-i", str(bed),
                "-af", "volumedetect", "-f", "null", "-",
            ], capture_output=True, text=True, check=True)
            mm = _re.search(r"mean_volume:\s*([-\d.]+)\s*dB", r.stderr)
            assert mm is not None
            return float(mm.group(1))

        assert _window_mean_db(0.8, 0.7) > -45.0, "槽前 BGM 应正常发声"
        assert _window_mean_db(2.2, 1.6) < -80.0, "原声段槽内 BGM 必须静音让路"
        assert _window_mean_db(4.5, 0.8) > -45.0, "槽后 BGM 必须恢复"

    @needs_ffmpeg
    def test_B1_M1_M2_M4_真实ffmpeg_30原声段不炸_立体声侧链深度_7_1无削波_prepare_audio端到端(
        self, tmp_path: Path, monkeypatch
    ):
        import re as _re

        # 1. B1：30 个原声段槽位（平衡二叉树深度 ≤8）在真实 ffmpeg 中 0 报错
        expr_30 = render.build_bgm_mute_expr([(i * 4.0 + 1.0, i * 4.0 + 2.5) for i in range(30)])
        assert expr_30 is not None
        r30 = subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=1",
            "-af", f"volume='{expr_30}':eval=frame", "-f", "null", "-",
        ], capture_output=True, text=True)
        assert r30.returncode == 0, r30.stderr

        # 2. M1：单声道人声（2000Hz，振幅 0.25 落在侧链工作区）触发真实 6s 立体声 build_stereo_mix_filter，
        #    避开尾 2s BGM_TAIL_FADE 淡出窗口，与同电平单声道基线直比：若删掉 level_sc=1.4142，
        #    闪避深度跌落 ~1.9 dB（4.6→2.7 dB），本断言立刻转红。
        bgm_st = tmp_path / "bgm_st.wav"
        vo_mono = tmp_path / "vo_mono.wav"
        subprocess.run([
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=f=300:r=48000:d=6.0",
            "-f", "lavfi", "-i", "sine=f=300:r=48000:d=6.0",
            "-filter_complex", "[0:a][1:a]join=inputs=2:channel_layout=stereo[a]",
            "-map", "[a]", "-c:a", "pcm_s16le", str(bgm_st),
        ], check=True, capture_output=True)
        # 单声道人声代理信号（前 1.5s 静音，后 4.5s 2000Hz 振幅 0.25 发声）
        subprocess.run([
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=1.5",
            "-f", "lavfi", "-i", "sine=f=2000:r=48000:d=4.5",
            "-filter_complex", "[1:a]volume=2.0[s];[0:a][s]concat=n=2:v=0:a=1[a]",
            "-map", "[a]", "-c:a", "pcm_s16le", str(vo_mono),
        ], check=True, capture_output=True)
        sc_mixed = tmp_path / "ducked_mixed.wav"
        fg = render.build_stereo_mix_filter(6.0, has_bgm=True, has_soundbite=False)
        subprocess.run([
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-i", str(bgm_st), "-i", str(vo_mono),
            "-filter_complex", fg, "-map", "[out]", "-ac", "2", "-ar", "48000",
            "-c:a", "pcm_s16le", str(sc_mixed),
        ], check=True, capture_output=True)
        # 旧单声道侧链基线（无 level_sc 补偿）
        sc_mono_ref = tmp_path / "ducked_mono_ref.wav"
        subprocess.run([
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=f=300:r=48000:d=6.0",
            "-i", str(vo_mono),
            "-filter_complex",
            "[0:a]anull[bed];[1:a]asplit=2[sc][vo];"
            f"[bed][sc]sidechaincompress=threshold={render.BGM_THRESHOLD}:ratio={render.BGM_RATIO}"
            f":attack={render.BGM_ATTACK}:release={render.BGM_RELEASE}:makeup=1[duck];"
            "[duck][vo]amix=inputs=2:duration=longest:normalize=0[out]",
            "-map", "[out]", "-ac", "1", "-ar", "48000",
            "-c:a", "pcm_s16le", str(sc_mono_ref),
        ], check=True, capture_output=True)

        def _bgm_300_db(path: Path, st: float, d: float) -> float:
            r = subprocess.run([
                "ffmpeg", "-nostdin", "-loglevel", "info",
                "-ss", f"{st:.2f}", "-t", f"{d:.2f}", "-i", str(path),
                "-af", "bandpass=f=300:width_type=h:w=80,volumedetect", "-f", "null", "-",
            ], capture_output=True, text=True, check=True)
            return float(_re.search(r"mean_volume:\s*([-\d.]+)\s*dB", r.stderr).group(1))

        delta_stereo = _bgm_300_db(sc_mixed, 0.4, 0.6) - _bgm_300_db(sc_mixed, 2.2, 0.6)
        delta_mono = _bgm_300_db(sc_mono_ref, 0.4, 0.6) - _bgm_300_db(sc_mono_ref, 2.2, 0.6)
        assert delta_stereo >= 3.5, f"立体声闪避深度过浅：{delta_stereo:.2f} dB"
        assert abs(delta_stereo - delta_mono) <= 0.4, (
            f"立体声侧链闪避深度({delta_stereo:.2f} dB)偏离单声道基线({delta_mono:.2f} dB)"
        )

        # 3. M2：7.1 整型无损 FLAC 大动态满幅源片经 aformat=fltp + pan + pcm_f32le 下混不硬削波，
        #    直接解包 float32 WAV 采样断言峰值 > 1.05（>0 dBFS 完整保留，删掉 aformat=fltp 必被削死在 1.0）。
        import struct as _struct

        src_71 = tmp_path / "film_71.mkv"
        subprocess.run([
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=f=440:r=48000:d=1.0",
            "-filter_complex",
            "[0:a]volume=6.0,pan=7.1|FL=c0|FR=c0|FC=c0|LFE=0*c0|BL=c0|BR=c0|SL=c0|SR=c0[a]",
            "-map", "[a]", "-c:a", "flac", str(src_71),
        ], check=True, capture_output=True)
        out_71 = tmp_path / "out_71.wav"
        subprocess.run(
            render.build_source_audio_extract_cmd(src_71, out_71, 0.0, 1.0, channels=8),
            check=True, capture_output=True,
        )
        assert render._ffprobe(out_71, "stream=codec_name", "a:0") == "pcm_f32le"
        assert render._ffprobe(out_71, "stream=channels", "a:0") == "2"
        raw_71 = out_71.read_bytes()
        data_pos = raw_71.index(b"data")
        data_sz = _struct.unpack_from("<I", raw_71, data_pos + 4)[0]
        peak_71 = max(abs(x) for x in _struct.unpack_from(f"<{data_sz // 4}f", raw_71, data_pos + 8))
        assert peak_71 > 1.05, f"7.1 FLAC 下混在 pan 内部硬削波：peak={peak_71:.6f}"

        # 4. M4：端到端实跑 _prepare_audio（有 BGM + 原声段 与 无 BGM + 原声段），覆盖 _soundbite_bed / _extract_source_audio_slices / _probe_audio_stream
        ep = tmp_path / "ep_real"
        aud_dir = ep / "03-audio"
        aud_dir.mkdir(parents=True)
        seg1_wav = aud_dir / "01.wav"
        seg2_wav = aud_dir / "02.wav"
        for p in (seg1_wav, seg2_wav):
            subprocess.run([
                "ffmpeg", "-nostdin", "-y", "-v", "error",
                "-f", "lavfi", "-i", "sine=f=600:r=48000:d=2.0",
                "-c:a", "pcm_s16le", str(p),
            ], check=True, capture_output=True)
        sb_src = tmp_path / "sb_51side.mkv"
        subprocess.run([
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=black:s=64x64:r=24:d=4.0",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=4.0",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=4.0",
            "-f", "lavfi", "-i", "sine=f=880:r=48000:d=4.0",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=4.0",
            "-f", "lavfi", "-i", "sine=f=220:r=48000:d=4.0",
            "-f", "lavfi", "-i", "sine=f=220:r=48000:d=4.0",
            "-filter_complex",
            "[1:a][2:a][3:a][4:a][5:a][6:a]join=inputs=6:channel_layout=5.1(side)"
            ":map=0.0-FL|1.0-FR|2.0-FC|3.0-LFE|4.0-SL|5.0-SR[a]",
            "-map", "0:v", "-map", "[a]",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "flac", str(sb_src),
        ], check=True, capture_output=True)
        bgm_6s = tmp_path / "bgm_6s.wav"
        subprocess.run([
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=f=330:r=48000:d=6.0",
            "-f", "lavfi", "-i", "sine=f=440:r=48000:d=6.0",
            "-filter_complex", "[0:a][1:a]join=inputs=2:channel_layout=stereo[a]",
            "-map", "[a]", "-c:a", "pcm_s16le", str(bgm_6s),
        ], check=True, capture_output=True)

        mf = {"segments": [
            {"index": 1, "file": "01.wav", "duration": 2.0},
            {"index": 2, "file": "02.wav", "duration": 2.0},
        ]}
        mplan = {
            "has_music_blocks": False,
            "total_duration": 6.0,
            "segments": [{"index": 1, "start": 0.0, "dur": 2.0}, {"index": 2, "start": 4.0, "dur": 2.0}],
            "blocks": [{"kind": "soundbite", "label": "C1", "start": 2.0, "dur": 2.0,
                        "avsync": "奥本海默 SP01", "t0": 0.5, "fade_s": 0.06}],
            "tracks": [],
        }
        monkeypatch.setattr(render, "_source_path", lambda e, tag: sb_src)
        bplan = [({"name": "主题曲", "path": str(bgm_6s), "dur": 6.0, "lufs": -16.0}, 0.0, 0.0)]

        # 4a. 有 BGM + 原声段
        w1 = tmp_path / "w_bgm"
        w1.mkdir()
        voice1, loud1 = render._prepare_audio(ep, aud_dir, mf, mplan, bplan, w1)
        assert render._ffprobe(voice1, "stream=channels", "a:0") == "2"
        assert abs(render.duration(voice1) - 6.0) < 0.05
        assert "input_i" in loud1

        # 4b. 无 BGM + 原声段
        w2 = tmp_path / "w_nobgm"
        w2.mkdir()
        voice2, loud2 = render._prepare_audio(ep, aud_dir, mf, mplan, None, w2)
        assert render._ffprobe(voice2, "stream=channels", "a:0") == "2"
        assert abs(render.duration(voice2) - 6.0) < 0.05
        assert "input_i" in loud2

        # 5. M2：纯静音原声段切片（bgm.measure 返回 -inf）必须被响度守卫拦截
        silent_src = tmp_path / "silent.mkv"
        subprocess.run([
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=black:s=64x64:r=24:d=3.0",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=3.0",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "flac", str(silent_src),
        ], check=True, capture_output=True)
        monkeypatch.setattr(render, "_source_path", lambda e, tag: silent_src)
        w3 = tmp_path / "w_sil"
        w3.mkdir()
        with pytest.raises(SystemExit, match="响度测量无效"):
            render._soundbite_bed(mplan, w3, ep)

    def test_M3_render入口在切片前即fail_fast拦截纪实HUD安全区冲突(self, tmp_path: Path, monkeypatch):
        """M3 回归：HUD 碰撞必须在切片（cut）之前 0 秒拦截，绝不跑完切片与混音才在第 5 步炸。"""
        from pipeline.align import compute_script_vo_hash
        from pipeline import chapters as chapters_mod

        ep = tmp_path / "ep_hud_fail"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "01-topic.md").write_text("番: 奥本海默\n字幕下边距: 740\n", encoding="utf-8")
        (ep / "02-script.md").write_text(
            "## 章节 · 第一章\n### 子节 · 小节A\n## 段落 1\n配音：甲。\n头衔: 甲 | 乙\n\n"
            "## 章节 · 第二章\n## 段落 2\n配音：乙。\n",
            encoding="utf-8",
        )
        (ep / "03-audio" / "manifest.json").write_text(
            json.dumps({
                "script_vo_hash": compute_script_vo_hash(ep / "02-script.md"),
                "segments": [
                    {"index": 1, "file": "01.wav", "duration": 3.0, "text": "甲。", "sentences": None},
                    {"index": 2, "file": "02.wav", "duration": 3.0, "text": "乙。", "sentences": None},
                ],
            }),
            encoding="utf-8",
        )
        (ep / "04-clips.approved.json").write_text(
            json.dumps({
                "total_duration": 6.0,
                "segments": [
                    {"index": 1, "status": "ok", "duration": 3.0, "text": "甲。",
                     "clips": [{"source": "x.mp4", "start": 0.0, "dur": 3.0}]},
                    {"index": 2, "status": "ok", "duration": 3.0, "text": "乙。",
                     "clips": [{"source": "x.mp4", "start": 0.0, "dur": 3.0}]},
                ],
            }),
            encoding="utf-8",
        )
        monkeypatch.setattr(chapters_mod, "verify_hud_fonts", lambda: tmp_path)
        monkeypatch.setattr(render, "cut", lambda *a, **kw: pytest.fail("HUD 冲突应在切片前 0 秒拦截"))
        with pytest.raises(SystemExit, match="安全区校验失败"):
            render.run(ep)


class TestP1ClipCacheAndParallelAudio:
    """Perf v2 P1：切片内容寻址缓存、原子落盘与命中复核、整轨 video.mp4 复用、孤儿裁剪与普通期音频并行。"""

    def test_clip_cache_key对全部输入维度逐维敏感(self, tmp_path: Path, monkeypatch):
        src_a = tmp_path / "dir" / "ep01.mkv"
        src_a.parent.mkdir(parents=True)
        src_a.write_bytes(b"a")
        src_b = tmp_path / "dir" / "ep02.mkv"
        src_b.write_bytes(b"b")
        base_spec = {
            "width": 1920,
            "height": 1080,
            "color_transfer": "bt709",
            "color_primaries": "bt709",
            "color_space": "bt709",
            "field_order": "progressive",
        }
        base_kwargs = dict(
            start=12.5,
            frames=72,
            want=3.0,
            ext=0.0,
            slow=1.0,
            video_spec=base_spec,
            pillarbox_mode="black",
            fps="24000/1001",
            width=1920,
            height=1080,
            cut_crf="12",
            cut_preset="ultrafast",
            version="1",
        )
        base = render._clip_cache_key(src_a, (1000, 111_000), **base_kwargs)

        # 等价相对路径归一化后必须命中同一键
        monkeypatch.chdir(tmp_path)
        same_rel = render._clip_cache_key(Path("dir/../dir/ep01.mkv"), (1000, 111_000), **base_kwargs)
        assert same_rel == base
        # 大小写/空白差异在 video_spec 规范化后等价
        same_norm = render._clip_cache_key(
            src_a, (1000, 111_000),
            **{**base_kwargs, "video_spec": {**base_spec, "color_transfer": " BT709 ", "field_order": "PROGRESSIVE"}},
        )
        assert same_norm == base

        # 逐维改动：每一维改变都必须产出不同键
        mutations: list[tuple[str, str]] = [
            ("source", render._clip_cache_key(src_b, (1000, 111_000), **base_kwargs)),
            ("size", render._clip_cache_key(src_a, (1001, 111_000), **base_kwargs)),
            ("mtime_ns", render._clip_cache_key(src_a, (1000, 111_001), **base_kwargs)),
            ("start", render._clip_cache_key(src_a, (1000, 111_000), **{**base_kwargs, "start": 12.6})),
            ("frames", render._clip_cache_key(src_a, (1000, 111_000), **{**base_kwargs, "frames": 73})),
            ("want", render._clip_cache_key(src_a, (1000, 111_000), **{**base_kwargs, "want": 3.1})),
            ("ext", render._clip_cache_key(src_a, (1000, 111_000), **{**base_kwargs, "ext": 0.5})),
            ("slow", render._clip_cache_key(src_a, (1000, 111_000), **{**base_kwargs, "slow": 1.5})),
            ("spec.width", render._clip_cache_key(
                src_a, (1000, 111_000), **{**base_kwargs, "video_spec": {**base_spec, "width": 1280}},
            )),
            ("spec.height", render._clip_cache_key(
                src_a, (1000, 111_000), **{**base_kwargs, "video_spec": {**base_spec, "height": 720}},
            )),
            ("spec.color_transfer(HDR)", render._clip_cache_key(
                src_a, (1000, 111_000), **{**base_kwargs, "video_spec": {**base_spec, "color_transfer": "smpte2084"}},
            )),
            ("spec.color_primaries", render._clip_cache_key(
                src_a, (1000, 111_000), **{**base_kwargs, "video_spec": {**base_spec, "color_primaries": "bt2020"}},
            )),
            ("spec.color_space", render._clip_cache_key(
                src_a, (1000, 111_000), **{**base_kwargs, "video_spec": {**base_spec, "color_space": "bt2020nc"}},
            )),
            ("spec.field_order", render._clip_cache_key(
                src_a, (1000, 111_000), **{**base_kwargs, "video_spec": {**base_spec, "field_order": "tt"}},
            )),
            ("pillarbox_mode", render._clip_cache_key(
                src_a, (1000, 111_000), **{**base_kwargs, "pillarbox_mode": "blur"},
            )),
            ("fps", render._clip_cache_key(src_a, (1000, 111_000), **{**base_kwargs, "fps": "30"})),
            ("width", render._clip_cache_key(src_a, (1000, 111_000), **{**base_kwargs, "width": 1280})),
            ("height", render._clip_cache_key(src_a, (1000, 111_000), **{**base_kwargs, "height": 720})),
            ("cut_crf", render._clip_cache_key(src_a, (1000, 111_000), **{**base_kwargs, "cut_crf": "15"})),
            ("cut_preset", render._clip_cache_key(src_a, (1000, 111_000), **{**base_kwargs, "cut_preset": "fast"})),
            ("version", render._clip_cache_key(src_a, (1000, 111_000), **{**base_kwargs, "version": "2"})),
        ]
        for dim, key in mutations:
            assert key != base, f"维度 {dim} 变更后缓存键未变化"

        # 默认读取模块全局常量：改模块常量同样换键
        k_mod = render._clip_cache_key(src_a, (1000, 111_000), start=1.0, frames=24, want=1.0)
        monkeypatch.setattr(render, "CLIP_CACHE_VERSION", "99")
        assert render._clip_cache_key(src_a, (1000, 111_000), start=1.0, frames=24, want=1.0) != k_mod

        # 定格段缓存键对来源键、size、sseof、帧数与版本敏感
        sk0 = render._still_cache_key(src_a, (500, 111), sseof=True, frames=24, src_key="k1")
        assert render._still_cache_key(src_a, (500, 999), sseof=True, frames=24, src_key="k1") == sk0
        assert render._still_cache_key(src_a, (501, 111), sseof=True, frames=24, src_key="k1") != sk0
        assert render._still_cache_key(src_a, (500, 111), sseof=True, frames=24, src_key="k2") != sk0
        assert render._still_cache_key(src_a, (500, 111), sseof=False, frames=24, src_key="k1") != sk0
        assert render._still_cache_key(src_a, (500, 111), sseof=True, frames=25, src_key="k1") != sk0
        assert render._still_cache_key(src_a, (500, 111), sseof=True, frames=24, src_key="k1", version="2") != sk0

        # 拼接清单指纹对顺序、帧数、总时长与版本敏感
        ck0 = render._concat_manifest_key(["k1", "k2"], 48, 2.0)
        assert render._concat_manifest_key(["k2", "k1"], 48, 2.0) != ck0
        assert render._concat_manifest_key(["k1", "k2"], 49, 2.0) != ck0
        assert render._concat_manifest_key(["k1", "k2"], 48, 2.1) != ck0
        assert render._concat_manifest_key(["k1", "k2"], 48, 2.0, version="2") != ck0

        # 普通期并行阈值纯函数边界
        assert render._should_parallel_audio(None, render.AUDIO_PARALLEL_MIN_CUTS - 1) is False
        assert render._should_parallel_audio(None, render.AUDIO_PARALLEL_MIN_CUTS) is True
        assert render._should_parallel_audio({"total_duration": 10.0}, 10) is False

    def test_原子落盘失败清tmp且不毁旧缓存(self, tmp_path: Path):
        cache_dir = tmp_path / "clip_cache"
        cache_dir.mkdir()
        key = "abc123"
        target = cache_dir / f"{key}.mp4"
        target.write_bytes(b"old-good")

        def fail_halfway(tmp: Path) -> None:
            assert tmp.name.endswith(".tmp.mp4")
            tmp.write_bytes(b"half-written")
            raise KeyboardInterrupt("aborted")

        with pytest.raises(KeyboardInterrupt):
            render._atomic_cache_produce(cache_dir, key, 1, tmp_path / "fb.mp4", fail_halfway)
        assert target.read_bytes() == b"old-good"
        assert not list(cache_dir.glob("*.tmp.mp4"))

        # 成功路径原子替换且无 .tmp.mp4 残留
        out = render._atomic_cache_produce(
            cache_dir, key, 2, tmp_path / "fb.mp4", lambda tmp: tmp.write_bytes(b"new-good"),
        )
        assert out == target and target.read_bytes() == b"new-good"
        assert not list(cache_dir.glob("*.tmp.mp4"))

    def test_孤儿缓存按mtime上限裁剪且绝不误删本期在用切片(self, tmp_path: Path):
        import os as _os

        cache_dir = tmp_path / "clip_cache"
        cache_dir.mkdir()
        used_a = cache_dir / "used_a.mp4"
        used_b = cache_dir / "used_b.mp4"
        orphans = [cache_dir / f"orphan_{i}.mp4" for i in range(5)]
        tmp_active = cache_dir / ".in_progress.tmp.mp4"
        for p in (used_a, used_b, *orphans, tmp_active):
            p.write_bytes(b"x")
        # 故意把在用切片设为最旧 mtime，证明在用保护优先于 mtime 排序
        _os.utime(used_a, ns=(100, 100))
        _os.utime(used_b, ns=(200, 200))
        for i, p in enumerate(orphans):
            t_ns = (i + 10) * 1_000_000_000
            _os.utime(p, ns=(t_ns, t_ns))

        # 上限 4：2 个在用 + 保留最新 2 个孤儿（orphan_3, orphan_4），删除最旧 3 个（orphan_0..2）
        removed = render._prune_clip_cache(cache_dir, {"used_a.mp4", "used_b.mp4"}, max_files=4)
        assert {p.name for p in removed} == {"orphan_0.mp4", "orphan_1.mp4", "orphan_2.mp4"}
        assert used_a.exists() and used_b.exists()
        assert (cache_dir / "orphan_3.mp4").exists() and (cache_dir / "orphan_4.mp4").exists()
        assert tmp_active.exists()  # 进行中的 .tmp.mp4 不被误删

        # 在用数本身超过上限时：全部在用保留，剩余孤儿全部清理
        removed2 = render._prune_clip_cache(cache_dir, {"used_a.mp4", "used_b.mp4"}, max_files=1)
        assert {p.name for p in removed2} == {"orphan_3.mp4", "orphan_4.mp4"}
        assert used_a.exists() and used_b.exists()

    @needs_ffmpeg
    def test_真实ffmpeg_缓存命中与整轨复用_坏缓存拦截重切_force旁路_keep契约(self, tmp_path: Path, monkeypatch):
        """端到端真实 ffmpeg（零 mock）：验证冷渲落盘、热渲 0 次重切 + 跳过拼接、
        0 字节与错帧数坏缓存拦截自动重切、force=True 强制旁路刷新，以及 keep=False/True 契约。"""
        monkeypatch.setattr(render, "W", 160)
        monkeypatch.setattr(render, "H", 90)
        monkeypatch.setattr(render, "MARGIN_LR", 10)
        monkeypatch.setattr(render, "MARGIN_V", 10)
        monkeypatch.setattr(render, "FONT_SIZE", 12)
        monkeypatch.setattr(render, "ENCODER", "libx264")
        monkeypatch.setattr(render, "PRESET", "ultrafast")

        src = tmp_path / "src.mp4"
        _ff("-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24000/1001:duration=6.0",
            "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", str(src))
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "01-topic.md").write_text("类型: 杂谈\n", encoding="utf-8")
        man, segs = [], []
        for i, st in enumerate((0.0, 2.0), 1):
            wav = ep / "03-audio" / f"{i:02d}.wav"
            _ff("-f", "lavfi", "-i", f"sine=frequency={300 + i * 50}:sample_rate=48000",
                "-t", "1.5", "-ac", "1", str(wav))
            d = render.duration(wav)
            man.append({"index": i, "file": wav.name, "duration": d, "text": f"第{i}段。", "sentences": None})
            segs.append({"index": i, "status": "ok", "duration": d, "text": f"第{i}段。",
                         "clips": [{"source": str(src), "start": st, "dur": d}]})
        (ep / "03-audio" / "manifest.json").write_text(json.dumps({"segments": man}), encoding="utf-8")
        (ep / "04-clips.approved.json").write_text(json.dumps({"segments": segs}), encoding="utf-8")

        real_cut = render.cut
        real_sub_run = render.subprocess.run
        real_check_vt = render.check_video_track

        cut_calls: list[Path] = []
        concat_calls: list[list[str]] = []
        check_vt_calls: list[int] = []

        def spy_cut(clip, dest, *a, **kw):
            cut_calls.append(dest)
            return real_cut(clip, dest, *a, **kw)

        def spy_sub_run(cmd, *a, **kw):
            if isinstance(cmd, (list, tuple)) and "-f" in cmd and "concat" in cmd and any("concat.txt" in str(x) for x in cmd):
                concat_calls.append(list(cmd))
            return real_sub_run(cmd, *a, **kw)

        def spy_check_vt(v, f, total):
            check_vt_calls.append(f)
            return real_check_vt(v, f, total)

        monkeypatch.setattr(render, "cut", spy_cut)
        monkeypatch.setattr(render.subprocess, "run", spy_sub_run)
        monkeypatch.setattr(render, "check_video_track", spy_check_vt)

        # 1. 冷渲：切 2 片、拼 1 次、写入 05-work/clip_cache 与 05-work/video.mp4；keep=False 清 render-*
        out1 = render.run(ep, keep=False)
        assert out1.is_file()
        assert len(cut_calls) == 2
        assert len(concat_calls) == 1
        assert len(check_vt_calls) == 1
        cache_dir = ep / "05-work" / "clip_cache"
        cached_files = sorted(p for p in cache_dir.glob("*.mp4") if not p.name.endswith(".tmp.mp4"))
        assert len(cached_files) == 2
        assert (ep / "05-work" / "video.mp4").is_file()
        assert (ep / "05-work" / "video.sig").is_file()
        assert not list(ep.glob("render-*"))

        # 2. 热渲：100% 命中，0 次重切、跳过拼接，仍跑 check_video_track 与最终合成
        cut_calls.clear()
        concat_calls.clear()
        check_vt_calls.clear()
        out2 = render.run(ep, keep=False)
        assert out2.is_file()
        assert len(cut_calls) == 0, "全命中二次渲染不应重切任何片段"
        assert len(concat_calls) == 0, "整轨 video.mp4 清单指纹一致且校验通过时应跳过拼接"
        assert len(check_vt_calls) == 1, "复用 video.mp4 仍必须运行 check_video_track 守卫"

        # 2.5 整轨 video.mp4 损坏但单片全命中：跳过重切，自动复核拦截并重拼 video.mp4
        (ep / "05-work" / "video.mp4").write_bytes(b"")
        cut_calls.clear()
        concat_calls.clear()
        out2b = render.run(ep, keep=False)
        assert out2b.is_file()
        assert len(cut_calls) == 0, "单片缓存完好时不应重切"
        assert len(concat_calls) == 1, "损坏的 video.mp4 必须被复核拦截并重新拼接"
        assert (ep / "05-work" / "video.mp4").stat().st_size > 0

        # 3. 损坏缓存拦截：切片 1 置 0 字节，切片 2 替换为帧数不符（仅 5 帧）的真实 mp4
        wrong_frames_mp4 = tmp_path / "wrong5.mp4"
        _ff("-f", "lavfi", "-i", "color=c=black:s=160x90:r=24000/1001", "-frames:v", "5",
            "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", str(wrong_frames_mp4))
        cached_files[0].write_bytes(b"")
        shutil.copyfile(wrong_frames_mp4, cached_files[1])
        cut_calls.clear()
        concat_calls.clear()
        out3 = render.run(ep, keep=False)
        assert out3.is_file()
        assert len(cut_calls) == 2, "0 字节与错帧数缓存必须被复核拦截并自动重切"
        assert len(concat_calls) == 1
        for cf in cached_files:
            assert cf.stat().st_size > 0
            assert render.frame_count(cf) > 5

        # 4. force=True 强制旁路缓存并刷新；同时验证 keep=True 保留 render-* 目录
        cut_calls.clear()
        concat_calls.clear()
        out4 = render.run(ep, keep=True, force=True)
        assert out4.is_file()
        assert len(cut_calls) == 2, "force=True 必须强制重切并绕过缓存复用"
        assert len(concat_calls) == 1, "force=True 必须重拼并刷新 video.mp4"
        kept_dirs = list(ep.glob("render-*"))
        assert len(kept_dirs) == 1 and cache_dir.is_dir()

    def test_普通期大于等于4新切片走音频并行且切错立即取消传播原异常(self, tmp_path: Path, monkeypatch):
        import threading as _threading
        import time as _time
        from pipeline import chapters as chapters_mod

        def _make_ep(ep_dir: Path, n_clips: int) -> Path:
            (ep_dir / "03-audio").mkdir(parents=True)
            (ep_dir / "01-topic.md").write_text("类型: 杂谈\n", encoding="utf-8")
            (ep_dir / "03-audio" / "01.wav").write_bytes(b"stub")
            dur = float(n_clips)
            man = {"segments": [{"index": 1, "file": "01.wav", "duration": dur, "text": "一句。", "sentences": None}]}
            clips = [{"source": str(tmp_path / f"s{i}.mp4"), "start": 0.0, "dur": 1.0} for i in range(n_clips)]
            plan = {"segments": [{"index": 1, "status": "ok", "duration": dur, "text": "一句。", "clips": clips}]}
            (ep_dir / "03-audio" / "manifest.json").write_text(json.dumps(man), encoding="utf-8")
            (ep_dir / "04-clips.approved.json").write_text(json.dumps(plan), encoding="utf-8")
            return ep_dir

        monkeypatch.setattr(render, "verify_subtitles", lambda *a, **kw: None)
        monkeypatch.setattr(render, "_maybe_music_plan", lambda *a, **kw: None)
        monkeypatch.setattr(render, "_bgm_plan", lambda *a, **kw: None)
        monkeypatch.setattr(render, "check_video_track", lambda *a, **kw: None)
        monkeypatch.setattr(render, "final_video_encoder_args", lambda: ["-c:v", "libx264"])
        monkeypatch.setattr(render, "final_audio_encoder_args", lambda: ["-c:a", "aac", "-b:a", "256k", "-ar", "48000"])
        monkeypatch.setattr(chapters_mod, "collect_music_hud_spans", lambda *a, **kw: ())
        monkeypatch.setattr(render.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""))
        monkeypatch.setattr(
            render, "_write_final",
            lambda e, w, cmd, *, extra_args=None: ((e / render.FINAL).write_bytes(b"ok"), e / render.FINAL)[1],
        )

        # Case 1: 4 个新切片（>= AUDIO_PARALLEL_MIN_CUTS）→ 音频线程与 cut 真实并发重叠
        ep4 = _make_ep(tmp_path / "ep4", 4)
        audio_started = _threading.Event()
        overlap_observed = _threading.Event()
        seen_cancels: list[object] = []

        def parallel_audio(*a, cancel=None, **kw):
            seen_cancels.append(cancel)
            audio_started.set()
            return tmp_path / "voice.wav", {
                "input_i": "-16", "input_tp": "-2", "input_lra": "3", "input_thresh": "-26", "target_offset": "0",
            }

        def waiting_cut(clip, dest, **kw):
            if audio_started.wait(timeout=2.0):
                overlap_observed.set()
            dest.write_bytes(b"c")

        monkeypatch.setattr(render, "_prepare_audio", parallel_audio)
        monkeypatch.setattr(render, "cut", waiting_cut)
        render.run(ep4)
        assert overlap_observed.is_set(), "普通期 >=4 新切片应与 _prepare_audio 并行重叠执行"
        assert seen_cancels and isinstance(seen_cancels[0], _threading.Event)

        # Case 2: 3 个新切片（< AUDIO_PARALLEL_MIN_CUTS）→ 不启后台音频线，主线程顺序执行（cancel is None）
        ep3 = _make_ep(tmp_path / "ep3", 3)
        seq_order: list[str] = []
        seq_cancels: list[object] = []

        def seq_cut(clip, dest, **kw):
            seq_order.append("cut")
            dest.write_bytes(b"c")

        def seq_audio(*a, cancel=None, **kw):
            seq_order.append("audio")
            seq_cancels.append(cancel)
            return tmp_path / "voice.wav", {
                "input_i": "-16", "input_tp": "-2", "input_lra": "3", "input_thresh": "-26", "target_offset": "0",
            }

        monkeypatch.setattr(render, "cut", seq_cut)
        monkeypatch.setattr(render, "_prepare_audio", seq_audio)
        render.run(ep3)
        assert seq_order == ["cut", "cut", "cut", "audio"]
        assert seq_cancels == [None]

        # Case 3: 4 个新切片中视频切错 → 立即设 audio_cancel 取消音频线程并传播原异常（不阻塞、不掩盖）
        ep_err = _make_ep(tmp_path / "ep_err", 4)
        err_cancel_seen: list[_threading.Event | None] = []
        err_audio_started = _threading.Event()

        def slow_audio(*a, cancel=None, **kw):
            err_cancel_seen.append(cancel)
            err_audio_started.set()
            if cancel is not None:
                cancel.wait(timeout=5.0)
                if cancel.is_set():
                    raise RuntimeError("audio preparation cancelled after video track error")
            return tmp_path / "voice.wav", {}

        def failing_cut(clip, dest, **kw):
            err_audio_started.wait(timeout=1.0)
            raise SystemExit("FAIL cut boom P1")

        monkeypatch.setattr(render, "_prepare_audio", slow_audio)
        monkeypatch.setattr(render, "cut", failing_cut)
        t0 = _time.monotonic()
        with pytest.raises(SystemExit, match="FAIL cut boom P1"):
            render.run(ep_err)
        elapsed = _time.monotonic() - t0
        assert elapsed < 1.5, f"视频切错后不应阻塞等待后台音频线程：{elapsed:.2f}s"
        assert err_cancel_seen and err_cancel_seen[0] is not None and err_cancel_seen[0].is_set()

        # Case 4: 12 个新切片中第 1 片切错 → 剩余排队切片被取消且视频异常不被后台音频异常吞掉
        ep_q = _make_ep(tmp_path / "ep_q", 12)
        started_cuts: list[str] = []
        cut_lock = _threading.Lock()

        def audio_also_fails(*a, cancel=None, **kw):
            if cancel is not None:
                cancel.wait(timeout=2.0)
            raise RuntimeError("audio secondary error must not mask video")

        def fail_first_cut(clip, dest, **kw):
            with cut_lock:
                started_cuts.append(clip["source"])
            if clip["source"].endswith("s0.mp4"):
                raise SystemExit("FAIL first clip boom")
            _time.sleep(0.05)
            dest.write_bytes(b"c")

        monkeypatch.setattr(render, "_prepare_audio", audio_also_fails)
        monkeypatch.setattr(render, "cut", fail_first_cut)
        with pytest.raises(SystemExit, match="FAIL first clip boom"):
            render.run(ep_q)
        assert len(started_cuts) < 12, f"第 1 片失败后不应继续切完全部排队切片（实跑 {len(started_cuts)}/12）"

        # Case 4b（关键竞态）：非首片（futs[1]）先切错置 audio_cancel，后台音频按真实 _check_cancel 抛
        # RuntimeError 并先于 futs[0] 完成；主线程收完 futs[0] 后进入 _check_audio_failed()，
        # 绝不可被音频取消异常吞没 futs[1] 中的真实视频异常。
        ep_q2 = _make_ep(tmp_path / "ep_q2", 8)
        audio_cancel_raised = _threading.Event()
        audio_ready = _threading.Event()

        def cancelling_audio(*a, cancel=None, **kw):
            audio_ready.set()
            if cancel is not None:
                cancel.wait(timeout=2.0)
            audio_cancel_raised.set()
            raise RuntimeError("audio preparation cancelled after video track error")

        def fail_second_cut(clip, dest, **kw):
            audio_ready.wait(timeout=1.0)
            if clip["source"].endswith("s1.mp4"):
                raise SystemExit("FAIL second clip boom")
            if clip["source"].endswith("s0.mp4"):
                # 确保 audio_fut 已进入 done+exception 状态后 futs[0] 才返回，精准命中 _check_audio_failed 竞态窗
                audio_cancel_raised.wait(timeout=2.0)
                _time.sleep(0.02)
            dest.write_bytes(b"c")

        monkeypatch.setattr(render, "_prepare_audio", cancelling_audio)
        monkeypatch.setattr(render, "cut", fail_second_cut)
        # 3 核 CI runner 上 cut_workers = max(1, 3-2) = 1 会退回串行切片，无法触发多 worker 并发竞态
        monkeypatch.setattr(render.os, "cpu_count", lambda: 6)
        with pytest.raises(SystemExit, match="FAIL second clip boom"):
            render.run(ep_q2)

        # Case 5: 并行模式下后台音频自身报错（如缺配音/loudnorm 失败）→ 原异常完整浮出并中止剩余切片
        ep_aerr = _make_ep(tmp_path / "ep_aerr", 12)
        audio_failed_ev = _threading.Event()
        cuts_on_aerr: list[str] = []

        def failing_audio(*a, cancel=None, **kw):
            audio_failed_ev.set()
            raise SystemExit("FAIL missing wav / loudnorm boom")

        def slow_ok_cut(clip, dest, **kw):
            audio_failed_ev.wait(timeout=1.0)
            with cut_lock:
                cuts_on_aerr.append(clip["source"])
            _time.sleep(0.05)
            dest.write_bytes(b"c")

        monkeypatch.setattr(render, "_prepare_audio", failing_audio)
        monkeypatch.setattr(render, "cut", slow_ok_cut)
        with pytest.raises(SystemExit, match="FAIL missing wav / loudnorm boom"):
            render.run(ep_aerr)
        assert len(cuts_on_aerr) < 12, f"音频提前报错后不应继续切完全部排队切片（实跑 {len(cuts_on_aerr)}/12）"

    def test_video_sig校验与死进程残留tmp清理(self, tmp_path: Path):
        import os as _os

        raw = render._format_video_sig("sigA", (4096, 123456789))
        assert render._match_video_sig(raw, "sigA", (4096, 123456789)) is True
        # 任一维变化或旧格式单段签名均拒收
        assert render._match_video_sig(raw, "sigB", (4096, 123456789)) is False
        assert render._match_video_sig(raw, "sigA", (4097, 123456789)) is False
        assert render._match_video_sig(raw, "sigA", (4096, 123456790)) is False
        assert render._match_video_sig(raw, "sigA", (0, 123456789)) is False
        assert render._match_video_sig(raw, "sigA", None) is False
        assert render._match_video_sig("sigA\n", "sigA", (4096, 123456789)) is False

        # 死进程 .tmp.mp4 清理：只删确认已退出的 PID，不碰当前进程或无 PID 临时文件
        d = tmp_path / "05-work"
        d.mkdir()
        dead_pid = 99999999
        stale_clip = d / f".abc123.{dead_pid}.1234.1.tmp.mp4"
        stale_vid = d / f".video.{dead_pid}.1234.tmp.mp4"
        live_clip = d / f".abc123.{_os.getpid()}.1234.1.tmp.mp4"
        no_pid_tmp = d / ".in_progress.tmp.mp4"
        normal_mp4 = d / "abc123.mp4"
        for p in (stale_clip, stale_vid, live_clip, no_pid_tmp, normal_mp4):
            p.write_bytes(b"x")
        removed = render._cleanup_stale_tmps(d)
        assert {p.name for p in removed} == {stale_clip.name, stale_vid.name}
        assert not stale_clip.exists() and not stale_vid.exists()
        assert live_clip.exists() and no_pid_tmp.exists() and normal_mp4.exists()

    @needs_ffmpeg
    def test_真实ffmpeg_相对路径_同键单飞_调序与原地覆写mtime失效_复用保留hud顶条(
        self, tmp_path: Path, monkeypatch,
    ):
        """红队对抗回归（零 mock）：
        1) 相对路径 episode 传入 run() 时 05-work/concat 与最终合成均正常（不因 cwd=work 报 ENOENT）；
        2) 同键重复切片单飞只切 1 次；
        3) 调换片段顺序、外部覆写 video.mp4 改 mtime、原地覆写源片改 mtime 均必然令缓存/整轨失效；
        4) 复用 video.mp4 时仍正常生成 _agent/hud_clean_top.mp4。"""
        import os as _os
        from pipeline import chapters as chapters_mod

        monkeypatch.setattr(render, "W", 160)
        monkeypatch.setattr(render, "H", 90)
        monkeypatch.setattr(render, "MARGIN_LR", 10)
        monkeypatch.setattr(render, "MARGIN_V", 10)
        monkeypatch.setattr(render, "FONT_SIZE", 12)
        monkeypatch.setattr(render, "ENCODER", "libx264")
        monkeypatch.setattr(render, "PRESET", "ultrafast")

        src = tmp_path / "src.mp4"
        _ff("-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24000/1001:duration=6.0",
            "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", str(src))
        ep_abs = tmp_path / "ep_rel"
        (ep_abs / "03-audio").mkdir(parents=True)
        (ep_abs / "01-topic.md").write_text("类型: 杂谈\n", encoding="utf-8")
        man = []
        for i in (1, 2):
            wav = ep_abs / "03-audio" / f"{i:02d}.wav"
            _ff("-f", "lavfi", "-i", f"sine=frequency={320 + i * 40}:sample_rate=48000",
                "-t", "1.5", "-ac", "1", str(wav))
            d = render.duration(wav)
            man.append({"index": i, "file": wav.name, "duration": d, "text": f"第{i}段。", "sentences": None})
        d1, d2 = man[0]["duration"], man[1]["duration"]
        (ep_abs / "03-audio" / "manifest.json").write_text(json.dumps({"segments": man}), encoding="utf-8")

        def _write_plan(starts_pair: tuple[float, float]) -> None:
            segs = [
                {"index": 1, "status": "ok", "duration": d1, "text": "第1段。",
                 "clips": [{"source": str(src), "start": starts_pair[0], "dur": d1}]},
                {"index": 2, "status": "ok", "duration": d2, "text": "第2段。",
                 "clips": [{"source": str(src), "start": starts_pair[1], "dur": d2}]},
            ]
            (ep_abs / "04-clips.approved.json").write_text(json.dumps({"segments": segs}), encoding="utf-8")

        # 注入 1 条音乐顶栏 HUD，以验证复用 video.mp4 时仍落盘 _agent/hud_clean_top.mp4
        monkeypatch.setattr(
            chapters_mod, "collect_music_hud_spans",
            lambda *a, **kw: (chapters_mod.MusicHudSpan(title="Test Track", start=0.0, end=d1 + d2),),
        )

        real_cut = render.cut
        real_sub_run = render.subprocess.run
        cut_calls: list[Path] = []
        concat_calls: list[list[str]] = []

        def spy_cut(clip, dest, *a, **kw):
            cut_calls.append(dest)
            return real_cut(clip, dest, *a, **kw)

        def spy_sub_run(cmd, *a, **kw):
            if isinstance(cmd, (list, tuple)) and "-f" in cmd and "concat" in cmd and any("concat.txt" in str(x) for x in cmd):
                concat_calls.append(list(cmd))
            return real_sub_run(cmd, *a, **kw)

        monkeypatch.setattr(render, "cut", spy_cut)
        monkeypatch.setattr(render.subprocess, "run", spy_sub_run)

        # 用相对路径运行（还原真实 CLI `python -m pipeline.render data/episodes/<期>`）
        monkeypatch.chdir(tmp_path)
        ep_rel = Path("ep_rel")

        # 1) 同键重复切片（两段用完全相同的 source/start/dur）：单飞只切 1 次，仍正确拼出 2 段
        _write_plan((0.5, 0.5))
        out1 = render.run(ep_rel, keep=False)
        assert out1.is_file()
        assert len(cut_calls) == 1, f"同键重复切片应单飞只切 1 次，实切 {len(cut_calls)} 次"
        assert len(concat_calls) == 1
        assert (ep_abs / "_agent" / "hud_clean_top.mp4").is_file()

        # 2) 改为两段不同时间点 (0.5, 2.5)，冷切第 2 片，再热渲复用整轨且重新产出 hud_clean_top.mp4
        _write_plan((0.5, 2.5))
        cut_calls.clear()
        concat_calls.clear()
        render.run(ep_rel, keep=False)
        assert len(cut_calls) == 1 and len(concat_calls) == 1

        (ep_abs / "_agent" / "hud_clean_top.mp4").unlink()
        cut_calls.clear()
        concat_calls.clear()
        render.run(ep_rel, keep=False)
        assert len(cut_calls) == 0 and len(concat_calls) == 0
        assert (ep_abs / "_agent" / "hud_clean_top.mp4").is_file(), "复用 video.mp4 不可绕过 hud_clean_top.mp4 生成"

        # 3) 调换两段顺序 (2.5, 0.5)：总帧数/总时长不变且单片全命中，整轨指纹必失效重拼
        _write_plan((2.5, 0.5))
        cut_calls.clear()
        concat_calls.clear()
        render.run(ep_rel, keep=False)
        assert len(cut_calls) == 0, "两段均在缓存内不应重切"
        assert len(concat_calls) == 1, "调换片段顺序必须使整轨 video.mp4 指纹失效并重拼"

        # 4) 外部原地修改 05-work/video.mp4 的 mtime_ns（同大小同帧数）：video.sig 校验必须拦截并重拼
        cached_vid = ep_abs / "05-work" / "video.mp4"
        st_old = cached_vid.stat()
        _os.utime(cached_vid, ns=(st_old.st_atime_ns, st_old.st_mtime_ns + 5_000_000_000))
        cut_calls.clear()
        concat_calls.clear()
        render.run(ep_rel, keep=False)
        assert len(cut_calls) == 0
        assert len(concat_calls) == 1, "外部改动 video.mp4 mtime_ns 必须拦截复用并重拼"

        # 5) 源片原地覆写（同大小但 mtime_ns 变了）：两片缓存键均必须失效并重切 + 重拼
        st_src = src.stat()
        _os.utime(src, ns=(st_src.st_atime_ns, st_src.st_mtime_ns + 5_000_000_000))
        cut_calls.clear()
        concat_calls.clear()
        render.run(ep_rel, keep=False)
        assert len(cut_calls) == 2, "源片 mtime_ns 变更必须使全部切片缓存失效重切"
        assert len(concat_calls) == 1

    @needs_ffmpeg
    def test_真实ffmpeg_still_frames视觉单飞与定格段缓存命中及变更失效(self, tmp_path: Path, monkeypatch):
        """端到端真实 ffmpeg（零 mock）覆盖 _still_frames() 缓存接线：
        1) 两个相同 `画面:` 视觉槽单飞只切 1 次，同时定格段（visual=None）写入 clip_cache；
        2) 二次运行全命中（all_hits=True，0 次 cut、0 次定格 ffmpeg 重编）；
        3) 修改定格段时长后 all_hits=False，仅定格段重编且拼接清单指纹必然变化。"""
        monkeypatch.setattr(render, "W", 160)
        monkeypatch.setattr(render, "H", 90)
        monkeypatch.setattr(render, "CUT_PRESET", "ultrafast")

        src = tmp_path / "src.mp4"
        _ff("-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24000/1001:duration=6.0",
            "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", str(src))
        ep = tmp_path / "ep_still"
        work = ep / "work"
        cache_dir = ep / "05-work" / "clip_cache"
        work.mkdir(parents=True)
        (ep / "01-topic.md").write_text("类型: 试听\n", encoding="utf-8")

        seg_clip = cache_dir / "seg_key_1.mp4"
        cache_dir.mkdir(parents=True, exist_ok=True)
        seg_frames = render.span_frames(0.0, 1.0)
        render.cut({"source": str(src), "start": 0.0, "dur": 1.0}, seg_clip, frames=seg_frames)

        monkeypatch.setattr(render, "_source_path", lambda _ep, _tag: src)
        monkeypatch.setattr(render.bgm, "anime_of", lambda _ep: None)

        real_cut = render.cut
        real_sub_run = render.subprocess.run
        cut_calls: list[Path] = []
        still_enc_calls: list[list[str]] = []

        def spy_cut(clip, dest, *a, **kw):
            cut_calls.append(dest)
            return real_cut(clip, dest, *a, **kw)

        def spy_sub_run(cmd, *a, **kw):
            if isinstance(cmd, (list, tuple)) and "-loop" in cmd and "1" in cmd:
                still_enc_calls.append(list(cmd))
            return real_sub_run(cmd, *a, **kw)

        monkeypatch.setattr(render, "cut", spy_cut)
        monkeypatch.setattr(render.subprocess, "run", spy_sub_run)

        def _make_plan(still_dur: float) -> dict:
            # 两个相同 `画面:` 槽位（起止跨度帧数完全相同）+ 1 个无 `画面:` 定格槽
            t0 = 1.0
            t1 = t0 + still_dur
            t2 = t1 + 1.0
            return {
                "segments": [{"index": 1, "start": 0.0, "dur": 1.0}],
                "blocks": [
                    {"title": "s", "start": t0, "dur": still_dur, "visual": None},
                    {"title": "v1", "start": t1, "dur": 1.0, "visual": "S01E01 0:02"},
                    {"title": "v2", "start": t2, "dur": 1.0, "visual": "S01E01 0:02"},
                ],
                "tracks": [],
            }

        # 1) 冷跑：2 个相同视觉槽单飞只切 1 次，定格段编码 1 次，均落盘 clip_cache
        tracker1: dict[str, object] = {
            "part_keys": {seg_clip: "seg_key_1"},
            "keys": {},
            "used": set(),
            "all_hits": True,
        }
        slots1 = render._still_frames(
            ep, _make_plan(0.5), {1: [seg_clip]}, work,
            workers=2, clip_cache_dir=cache_dir, force=False, cache_tracker=tracker1,
        )
        assert len(slots1) == 3
        assert tracker1["all_hits"] is False
        assert len(cut_calls) == 1, f"相同视觉槽应单飞只切 1 次，实切 {len(cut_calls)} 次"
        assert len(still_enc_calls) == 1
        assert slots1[1][0] == slots1[2][0] and slots1[1][0].parent == cache_dir
        assert slots1[0][0].parent == cache_dir
        assert render.frame_count(slots1[0][0]) == slots1[0][3]
        keys1 = [tracker1["keys"][p] for p, *_ in slots1]  # type: ignore[index]

        # 2) 热跑：全命中（all_hits=True），0 次 cut、0 次定格编码
        cut_calls.clear()
        still_enc_calls.clear()
        tracker2: dict[str, object] = {
            "part_keys": {seg_clip: "seg_key_1"},
            "keys": {},
            "used": set(),
            "all_hits": True,
        }
        slots2 = render._still_frames(
            ep, _make_plan(0.5), {1: [seg_clip]}, work,
            workers=2, clip_cache_dir=cache_dir, force=False, cache_tracker=tracker2,
        )
        assert tracker2["all_hits"] is True
        assert len(cut_calls) == 0
        assert len(still_enc_calls) == 0
        assert [p for p, *_ in slots2] == [p for p, *_ in slots1]

        # 3) 定格段时长变更（0.5s → 1.0s）：仅定格段重编，视觉槽仍 0 次重切，all_hits=False 且整轨指纹必变
        cut_calls.clear()
        still_enc_calls.clear()
        tracker3: dict[str, object] = {
            "part_keys": {seg_clip: "seg_key_1"},
            "keys": {},
            "used": set(),
            "all_hits": True,
        }
        slots3 = render._still_frames(
            ep, _make_plan(1.0), {1: [seg_clip]}, work,
            workers=2, clip_cache_dir=cache_dir, force=False, cache_tracker=tracker3,
        )
        assert tracker3["all_hits"] is False
        assert len(cut_calls) == 0, "未改动的视觉槽仍应命中缓存"
        assert len(still_enc_calls) == 1, "定格段时长变更必须重编"
        assert slots3[0][0] != slots1[0][0]
        assert render.frame_count(slots3[0][0]) == slots3[0][3]
        keys3 = [tracker3["keys"][p] for p, *_ in slots3]  # type: ignore[index]
        assert render._concat_manifest_key(["seg_key_1", *keys3], 100, 4.0) != render._concat_manifest_key(
            ["seg_key_1", *keys1], 88, 3.5,
        )





