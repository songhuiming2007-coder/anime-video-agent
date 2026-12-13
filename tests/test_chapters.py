"""章节进度条（方案 C 纪实窄顶栏）解析、门禁、libass 真实进度动画与 `07-chapters.txt` 导出。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from pipeline import chapters as ch
from pipeline import check_script as cs
from pipeline import ffmpeg_env, paths, render

needs_ffmpeg = pytest.mark.skipif(
    not (ffmpeg_env.resolve_ffmpeg(require_libass=True) and ffmpeg_env.resolve_ffprobe()),
    reason="需要带 libass 的 ffmpeg / ffprobe",
)


def _write_script(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "02-script.md"
    p.write_text(body, encoding="utf-8")
    return p


class TestParseAndGuards:
    def test_无章节标记返回None_且check_script不多出检查项(self, tmp_path: Path):
        p = _write_script(
            tmp_path,
            "## 段落 1\n\n配音：第一段话很短，第二季第二集里他站起来说了那句话。\n\n画面：\n  查询: 某台词\n",
        )
        assert ch.parse_script_chapters(p) is None
        names = [c.name for c in cs.run(p)]
        assert "章节顶栏" not in names

    def test_单层章节与穿透背景铺底音乐段(self, tmp_path: Path):
        p = _write_script(
            tmp_path,
            """## 章节 · 01 开篇
## 音乐段 B1 · 铺底
音乐: `曲甲` 完整版 00:00
状态: 背景铺底

## 段落 1
配音：第一段。

## 章节 · 02 试听
## 音乐段 M1 · 高潮
音乐: `曲甲` 完整版 00:10-00:30
状态: 前景试听，旁白停止
过渡: 淡出

## 章节结束
## 段落 2
配音：下期再见。
""",
        )
        spec = ch.parse_script_chapters(p)
        assert spec is not None
        assert len(spec.chapters) == 2
        assert spec.chapters[0].title == "01 开篇"
        assert spec.chapters[0].anchor == ch.AnchorRef("seg", 1)
        assert spec.chapters[1].title == "02 试听"
        assert spec.chapters[1].anchor == ch.AnchorRef("music", "M1")
        assert spec.end_anchor == ch.AnchorRef("seg", 2)

    def test_双层聚合与文末章节结束排除尾曲(self, tmp_path: Path):
        p = _write_script(
            tmp_path,
            """## 章节 · 序章
## 段落 1
配音：序幕文本。

## 章节 · 十二曲全解析
### 子节 · [ TRACK 01 / 12 ] 原罪の灯
## 段落 2
配音：第一首。

### 子节 · [ TRACK 02 / 12 ] 战歌
## 段落 3
配音：第二首。

## 章节结束
""",
        )
        spec = ch.parse_script_chapters(p)
        assert spec is not None
        assert [c.title for c in spec.chapters] == ["序章", "十二曲全解析"]
        assert [s.title for s in spec.chapters[1].subs] == [
            "[ TRACK 01 / 12 ] 原罪の灯",
            "[ TRACK 02 / 12 ] 战歌",
        ]
        assert spec.end_anchor == ch.AnchorRef("vo_fg_end", "")

    @pytest.mark.parametrize(
        "bad_body,msg",
        [
            ("## 章节 没有分隔符\n## 段落 1\n配音：甲。\n", "格式错误"),
            ("## 章节 ·   \n## 段落 1\n配音：甲。\n", "格式错误"),
            ("### 子节 · 孤儿\n## 段落 1\n配音：甲。\n", "必须写在某个"),
            ("## 章节 · 只有一章\n## 段落 1\n配音：甲。\n", "至少需要 2 个"),
            ("## 章节结束\n## 段落 1\n配音：甲。\n", "没有任何 `## 章节`"),
            (
                "## 章节 · 甲\n## 章节 · 乙\n## 段落 1\n配音：甲。\n",
                "起点重合",
            ),
            (
                "## 章节 · 甲\n## 段落 1\n配音：甲。\n"
                "## 章节 · 乙\n## 段落 2\n配音：乙。\n## 章节结束\n## 章节 · 丙\n## 段落 3\n配音：丙。\n",
                "之后不能再出现",
            ),
            (
                "## 子节 · 错层级\n## 段落 1\n配音：甲。\n",
                "子节标题层级错误",
            ),
            (
                "### 章节 · 错层级\n## 段落 1\n配音：甲。\n",
                "章节标题层级错误",
            ),
            (
                "## 章节 · 甲\n## 段落 1\n配音：甲。\n### 章节结束\n",
                "章节结束层级错误",
            ),
            (
                "### 章节粘连无分隔符\n## 段落 1\n配音：甲。\n",
                "章节标题层级错误",
            ),
        ],
    )
    def test_语法与结构错误报错且check_script标FAIL(self, tmp_path: Path, bad_body: str, msg: str):
        p = _write_script(tmp_path, bad_body)
        with pytest.raises(SystemExit, match=msg):
            ch.parse_script_chapters(p)
        res = ch.check_script_chapters(p)
        assert res is not None and res[0] is False and msg.replace("`", "") in res[1].replace("`", "")

    def test_超过8个一级章节被拦(self, tmp_path: Path):
        blocks = [f"## 章节 · 第{i}章\n## 段落 {i}\n配音：内容。\n" for i in range(1, 10)]
        p = _write_script(tmp_path, "\n".join(blocks))
        with pytest.raises(SystemExit, match="最多 8 个"):
            ch.parse_script_chapters(p)

    def test_窄格长标题被机检拦下(self, tmp_path: Path):
        blocks = [
            "## 章节 · 极短开场\n## 段落 1\n配音：一句话。\n",
            "## 章节 · 这是一个在极窄格子里绝对装不下的超长章节标题名称示例\n## 段落 2\n配音：一。\n",
        ]
        blocks.extend(f"## 章节 · 章{i}\n## 段落 {i}\n配音：{'字' * 200}。\n" for i in range(3, 8))
        p = _write_script(tmp_path, "\n".join(blocks))
        res = ch.check_script_chapters(p)
        assert res is not None and res[0] is False and "槽宽" in res[1]

    def test_segment_block不吞入章节标题后面的内容(self):
        text = "## 段落 1\n\n配音：测试。\n\n### 备注\n\n音乐: `曲` 继续播放至完整版结束\n\n## 章节 · 第二章\n"
        matches = cs._SEGMENT_BLOCK.findall(text)
        assert len(matches) == 1 and "## 章节" not in matches[0][1]
        assert "继续播放至完整版结束" in matches[0][1]

        from pipeline import music

        bodies = list(music._segment_bodies(text))
        assert len(bodies) == 1 and bodies[0][1] == matches[0][1].strip() or "继续播放至完整版结束" in bodies[0][1]

        sub_text = "## 段落 1\n\n配音：测试。\n\n### 子节 · 新小节\n\n## 段落 2\n\n配音：续。\n"
        sub_matches = cs._SEGMENT_BLOCK.findall(sub_text)
        sub_bodies = list(music._segment_bodies(sub_text))
        assert "### 子节" not in sub_matches[0][1]
        assert "### 子节" not in sub_bodies[0][1]

    def test_超长子节标题与非数字段号报错而非裸崩溃(self, tmp_path: Path):
        long_sub = "长" * 60
        p = _write_script(
            tmp_path,
            f"## 章节 · 甲\n### 子节 · {long_sub}\n## 段落 1\n配音：一段。\n"
            "## 章节 · 乙\n## 段落 2\n配音：二段。\n",
        )
        res = ch.check_script_chapters(p)
        assert res is not None and res[0] is False and "过宽" in res[1] or "超出画面" in res[1]

        bad_spec = ch.ChapterSpec(chapters=(
            ch.ChapterSpecItem("甲", ch.AnchorRef("seg", "三")),
            ch.ChapterSpecItem("乙", ch.AnchorRef("seg", 2)),
        ))
        with pytest.raises(SystemExit, match="不是整数"):
            ch.resolve_chapters(tmp_path, bad_spec, {1: (0.0, 5.0), 2: (5.0, 10.0)}, None, 10.0)

    def test_P2_3_多音色章节顶栏预估按音色专属cpm算权重(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """两章字数相同但分别由慢腔（150 CPM）与快腔（300 CPM）主导时，预估权重应为 2:1 而非 1:1。"""
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "voice.json").write_text(json.dumps({
            "voices": {
                "slow": {"ref_audio": "s.wav", "cpm": 150},
                "fast": {"ref_audio": "f.wav", "cpm": 300},
            },
        }), encoding="utf-8")
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)
        text_60 = "一" * 60
        p = _write_script(
            tmp_path,
            f"## 章节 · 慢腔章\n## 段落 1\n音色: slow\n配音：{text_60}\n\n"
            f"## 章节 · 快腔章\n## 段落 2\n音色: fast\n配音：{text_60}\n",
        )
        spec = ch.parse_script_chapters(p, cpm=257)
        assert spec is not None
        assert spec.weights_hint[0] == pytest.approx(2.0 / 3.0, abs=1e-3)
        assert spec.weights_hint[1] == pytest.approx(1.0 / 3.0, abs=1e-3)


class TestBadgeResolution:
    def test_显式铭牌与关闭(self, tmp_path: Path):
        ep = tmp_path / "ep"
        ep.mkdir()
        (ep / "01-topic.md").write_text("进度条铭牌: VOL.02 # 备注\n", encoding="utf-8")
        assert ch.resolve_badge(ep) == "[ VOL.02 ]"
        (ep / "01-topic.md").write_text("进度条铭牌: [ EBE · 12 ]\n", encoding="utf-8")
        assert ch.resolve_badge(ep) == "[ EBE · 12 ]"
        (ep / "01-topic.md").write_text("进度条铭牌: 无\n", encoding="utf-8")
        assert ch.resolve_badge(ep) is None
        (ep / "01-topic.md").write_text("进度条铭牌: [ SUPERCELL CHRONICLE EXTRA ]\n", encoding="utf-8")
        with pytest.raises(SystemExit, match="过宽"):
            ch.resolve_badge(ep)

    def test_企划卷自动推断卷序铭牌_独立期返回None(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(paths, "ROOT", tmp_path)
        monkeypatch.setattr(paths, "DATA", tmp_path / "data")
        proj = tmp_path / "data" / "episodes" / "某企划"
        v2 = proj / "02-第二卷"
        v2.mkdir(parents=True)
        (v2 / "01-topic.md").write_text("番: 某番\n", encoding="utf-8")
        (proj / "00-project.md").write_text(
            "企划: 测试企划\n\n## 卷表\n\n| 卷序 | 目录 | 年份 | 时长预算 | 片尾 |\n|---|---|---|---|---|\n"
            "| 1 | 01-第一卷 | 2011 | 10-12分钟 | 完整保留 |\n"
            "| 2 | 02-第二卷 | 2012 | 10-12分钟 | 完整保留 |\n",
            encoding="utf-8",
        )
        assert ch.resolve_badge(v2) == "[ VOL.02 ]"

        plain = tmp_path / "data" / "episodes" / "2026-11-11-独立期"
        plain.mkdir(parents=True)
        (plain / "01-topic.md").write_text("番: 某番\n", encoding="utf-8")
        assert ch.resolve_badge(plain) is None


class TestChaptersTxtAndMapping:
    def test_格式与自动补零及同秒合并(self):
        txt = ch.format_chapters_txt([(0.2, "序章"), (0.8, "第一幕"), (65.9, "尾声")], 120.0)
        assert txt == "00:00 序章 · 第一幕\n01:05 尾声\n"

        txt_hour = ch.format_chapters_txt([(12.0, "正片开始"), (3665.0, "终章")], 4000.0)
        assert txt_hour == "00:00:00 序幕\n00:00:12 正片开始\n01:01:05 终章\n"

    def test_中段切除与截尾映射(self):
        kept = [(0.0, 100.0), (120.0, 200.0)]
        assert ch.map_source_time_to_kept(10.0, kept) == pytest.approx(10.0)
        assert ch.map_source_time_to_kept(110.0, kept) is None
        assert ch.map_source_time_to_kept(150.0, kept) == pytest.approx(130.0)
        assert ch.map_source_time_to_kept(210.0, kept) is None

    def test_章节跨越切除口保留章尾并剔除仅落入淡出带的残章(self):
        # 章2 [10, 20) 开头 [10, 14) 被切走，后半截 [14, 20) 保留，应从缝口 10s 处标起
        kept = [(0.0, 10.0), (14.0, 24.0)]
        assert ch.map_chapter_to_kept(10.0, 20.0, kept, seam=0.5) == pytest.approx((10.0, 16.0))
        # seam=1.0 时 [9.2, 14.0) 的可读区全部落入左窗 1s 淡出带内，应整体剔除
        assert ch.map_chapter_to_kept(9.2, 14.0, kept, seam=1.0) is None

    def test_含前景音乐与尾曲默认停在vo_fg_end_且支持kept投影(self, tmp_path: Path):
        (tmp_path / "01-topic.md").write_text("番: 测试番\n", encoding="utf-8")
        sp = _write_script(
            tmp_path,
            "## 章节 · 01 叙事\n## 段落 1\n配音：甲。\n\n"
            "## 章节 · 02 试听\n### 子节 · 小节一\n## 音乐段 M1 · 高潮\n"
            "音乐: `曲` 完整版 00:00-00:20\n状态: 前景试听，旁白停止\n过渡: 淡出\n\n"
            "### 子节 · 小节二\n## 段落 2\n配音：乙。\n",
        )
        spec = ch.parse_script_chapters(sp)
        assert spec is not None and spec.end_anchor is None
        seg_span = {1: (0.0, 30.0), 2: (50.0, 80.0)}
        music_plan = {"blocks": [{"label": "M1", "start": 30.0, "dur": 20.0}]}
        # total_duration 120s 含 40s 纯享尾曲，未写章节结束也应停在 vo_fg_end=80s 并淡出
        res = ch.resolve_chapters(tmp_path, spec, seg_span, music_plan, 120.0)
        assert res.bar_end == pytest.approx(80.0)
        assert res.explicit_end is True

        # 裁掉 02 前半 [30, 52) 后，第 2 章与子节二合并保留并同步前移
        proj = ch.project_chapters_to_kept(res, [(0.0, 30.0), (52.0, 75.0)], seam=0.5, tail_fade=1.0)
        assert proj is not None
        assert [c.title for c in proj.chapters] == ["01 叙事", "02 试听"]
        assert proj.chapters[1].start == pytest.approx(30.0)
        assert proj.chapters[1].end == pytest.approx(53.0)
        assert [s.title for s in proj.chapters[1].subs] == ["小节二"]
        assert proj.chapters[1].subs[0].start == pytest.approx(30.0)


class TestRealFfmpegHudRender:
    def test_缺字体目录时render在切片前报错(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(paths, "ROOT", tmp_path)
        monkeypatch.setattr(paths, "DATA", tmp_path / "data")
        monkeypatch.setattr(paths, "CONFIG", tmp_path / "config")
        monkeypatch.setattr(paths, "_CONF", None)
        ep = tmp_path / "ep"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "01-topic.md").write_text("类型: 杂谈\n", encoding="utf-8")
        script = (
            "## 章节 · 第一章\n## 段落 1\n配音：一段话。\n\n"
            "## 章节 · 第二章\n## 段落 2\n配音：二段话。\n"
        )
        (ep / "02-script.md").write_text(script, encoding="utf-8")
        from pipeline.align import compute_script_vo_hash
        (ep / "03-audio" / "manifest.json").write_text(
            json.dumps({
                "script_vo_hash": compute_script_vo_hash(ep / "02-script.md"),
                "segments": [{"index": 1, "duration": 2.0}, {"index": 2, "duration": 2.0}],
            }),
            encoding="utf-8",
        )
        (ep / "04-clips.approved.json").write_text(
            json.dumps({
                "total_duration": 4.0,
                "segments": [
                    {"index": 1, "status": "ok", "clips": [{"source": "x.mp4", "start": 0.0, "dur": 2.0}]},
                    {"index": 2, "status": "ok", "clips": [{"source": "x.mp4", "start": 0.0, "dur": 2.0}]},
                ],
            }),
            encoding="utf-8",
        )
        with pytest.raises(SystemExit, match="字体目录"):
            render.run(ep)

        # 只有假字体文件（缺少 Songti.ttc）同样拦截
        fake_fonts = tmp_path / "data" / "fonts"
        fake_fonts.mkdir(parents=True)
        (fake_fonts / "dummy.ttf").write_bytes(b"fake")
        with pytest.raises(SystemExit, match="Songti.ttc"):
            render.run(ep)

    def test_无章节时vo_ass逐字节不变_无HUD样式(self, tmp_path: Path):
        segs = [{"index": 1, "duration": 2.5}]
        audio = [{"text": "一句普通字幕。", "sentences": None}]
        a = render.build_ass(segs, audio, tmp_path / "a.ass").read_text(encoding="utf-8")
        b = render.build_ass(segs, audio, tmp_path / "b.ass", hud=None).read_text(encoding="utf-8")
        assert a == b
        assert "HUD_" not in a

    @needs_ffmpeg
    def test_libass进度条像素逐帧推进与章节结束淡出(self, tmp_path: Path):
        resolved = ch.ResolvedChapters(
            chapters=(
                ch.ResolvedChapter("第一章", 0.0, 2.0),
                ch.ResolvedChapter("第二章", 2.0, 2.2),
            ),
            badge="[ VOL.01 ]",
            bar_end=2.2,
            total_duration=3.2,
            explicit_end=True,
        )
        hud = ch.build_hud_ass(resolved, width=1920)
        ass_path = render.build_ass(
            [{"index": 1, "duration": 3.2}],
            [{"text": "测试。", "sentences": None}],
            tmp_path / "vo.ass",
            hud=hud,
        )
        fonts_dir = paths.ROOT / "data" / "fonts"
        vf = f"ass={ass_path.name}"
        if fonts_dir.is_dir():
            (tmp_path / "_fonts").symlink_to(fonts_dir.resolve())
            vf = f"ass={ass_path.name}:fontsdir=_fonts"

        out_mp4 = tmp_path / "out.mp4"
        subprocess.run(
            [
                ffmpeg_env.ffmpeg_cmd_name(require_libass=True), "-nostdin", "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=1920x1080:r=24:d=3.2",
                "-vf", vf, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(out_mp4),
            ],
            check=True, cwd=tmp_path,
        )

        def gold_right_x(ts: float) -> tuple[int, int]:
            png = tmp_path / f"f_{ts:.2f}.png"
            subprocess.run(
                [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
                 "-ss", f"{ts:.2f}", "-i", str(out_mp4), "-frames:v", "1", str(png)],
                check=True,
            )
            arr = np.asarray(Image.open(png).convert("RGB"))
            band = arr[59:64, :, :]
            # 暖金色进度像素：R 很高且显著大于 B
            gold_mask = (band[:, :, 0].astype(int) > 180) & (
                band[:, :, 0].astype(int) - band[:, :, 2].astype(int) > 80
            )
            cols = np.where(gold_mask.any(axis=0))[0]
            top_max = int(arr[0:65, :, :].max())
            return (int(cols[-1]) if len(cols) else -1), top_max

        x_early, max_early = gold_right_x(0.30)
        x_late, _ = gold_right_x(1.70)
        x_after, max_after = gold_right_x(3.05)

        assert ch.hud_strip_height(1080) == 128
        assert max_early > 150
        assert x_early > 252
        assert x_late - x_early > 350
        assert x_after == -1 and max_after < 15

    @needs_ffmpeg
    def test_子节两级聚合真实渲染不报错(self, tmp_path: Path):
        resolved = ch.ResolvedChapters(
            chapters=(
                ch.ResolvedChapter("序章", 0.0, 1.0),
                ch.ResolvedChapter(
                    "专辑全解析",
                    1.0,
                    3.0,
                    subs=(
                        ch.ResolvedSubChapter("[ 01 / 02 ] 原罪", 1.0, 2.0),
                        ch.ResolvedSubChapter("[ 02 / 02 ] 告别", 2.0, 3.0),
                    ),
                ),
            ),
            badge=None,
            bar_end=3.0,
            total_duration=3.0,
            explicit_end=False,
        )
        hud = ch.build_hud_ass(resolved, width=1920)
        ass_path = render.build_ass(
            [{"index": 1, "duration": 3.0}],
            [{"text": "测试。", "sentences": None}],
            tmp_path / "vo.ass",
            hud=hud,
        )
        out_png = tmp_path / "frame.png"
        subprocess.run(
            [
                ffmpeg_env.ffmpeg_cmd_name(require_libass=True), "-nostdin", "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=1920x1080:d=2.0",
                "-ss", "1.6", "-vf", f"ass={ass_path.name}", "-frames:v", "1", str(out_png),
            ],
            check=True, cwd=tmp_path,
        )
        arr = np.asarray(Image.open(out_png).convert("RGB"))
        band = arr[59:64, :, :]
        gold_mask = (band[:, :, 0].astype(int) > 180) & (band[:, :, 0].astype(int) - band[:, :, 2].astype(int) > 80)
        assert gold_mask.any()

    def test_slot_font_size_monotonic_across_tier_thresholds(self):
        """[B2] 草稿占比过检后，配音略微变长跨过 145/195/260 阶跃线不得引发假越界。"""
        titles = ["第二幕的转折", "发展与伏笔收束篇", "高潮阶段与完整复盘总结", "尾声收口篇"]
        draft_w = [0.104, 0.25, 0.346, 0.30]
        assert ch.validate_slot_widths(titles, draft_w, has_badge=False, safety_px=22.0) == []
        # 实测配音微涨让首格跨过 195px 阈值
        tts_w = [0.106, 0.248, 0.346, 0.30]
        assert ch.validate_slot_widths(titles, tts_w, has_badge=False, safety_px=16.0) == []


class TestMusicHud:
    def test_collect_music_hud_spans_for_music_plan_and_bgm_plan(self):
        # 1. 试听型：同曲连续 foreground→bgm→natural 合并；avsync 仅显式写 `曲名:` 时上屏
        music_plan = {
            "total_duration": 100.0,
            "tracks": [
                {
                    "name": "Poker Face",
                    "events": [
                        {"at": 20.0, "t0": 10.0, "t1": 30.0, "vol": "foreground"},
                        {"at": 40.0, "t0": 30.0, "t1": 55.0, "vol": "bgm"},
                    ],
                },
                {
                    "name": "Planetes",
                    "events": [
                        {"at": 75.0, "t0": 0.0, "t1": 25.0, "vol": "natural"},
                    ],
                },
            ],
            "blocks": [
                # 无 `曲名:` 时即便是 src_subs=False 也不应猜成歌名（避免番剧无对白试看误标）
                {"label": "M0", "start": 0.0, "dur": 15.0, "avsync": "罪恶王冠 S01E01",
                 "src_subs": False, "heading_title": "《罪恶王冠》第一集开场试看"},
                # SP Live/MV（src_subs 默认 True）只要显式写 `曲名:` 即可展示
                {"label": "M1", "start": 15.0, "dur": 5.0, "avsync": "EGOIST SP04",
                 "src_subs": True, "heading_title": "Live现场", "music_display": "Departures"},
                {"label": "M2", "start": 65.0, "dur": 10.0, "avsync": "伪恋 S01E07"},
            ],
        }
        spans = ch.collect_music_hud_spans(music_plan, None, 100.0)
        assert [(s.title, s.start, s.end) for s in spans] == [
            ("Departures", 15.0, 20.0),
            ("Poker Face", 20.0, 65.0),
            ("Planetes", 75.0, 100.0),
        ]

        # 2. 普通期 BGM：按衔接/自然结束推算展示窗口
        bgm_plan = [
            ({"name": "繋ぎとめた世界", "dur": 50.0}, 1.0, 0.0),
            ({"name": "春擬き", "dur": 60.0}, 60.0, 10.0),
        ]
        bgm_spans = ch.collect_music_hud_spans(None, bgm_plan, 120.0)
        assert [(s.title, s.start, s.end) for s in bgm_spans] == [
            ("繋ぎとめた世界", 1.0, 51.0),
            ("春擬き", 60.0, 120.0),
        ]

    def test_music_block_optional_title_override_and_suppression(self, tmp_path: Path):
        from pipeline import music as music_mod

        sc = tmp_path / "02-script.md"
        sc.write_text(
            "## 音乐段 M1 · 六等星の夜原声\n\n"
            "源片原声: `Aimer SP02` 00:00-00:10.00\n"
            "状态: 前景试听，旁白停止\n"
            "音画同源: 是\n"
            "过渡: 淡出\n"
            "画面: 同源\n"
            "原声字幕: 关\n"
            "曲名: 六等星の夜\n\n"
            "## 音乐段 M2 · 访谈片段\n\n"
            "源片原声: `Aimer SP05` 00:00-00:05.00\n"
            "状态: 前景试听，旁白停止\n"
            "音画同源: 是\n"
            "过渡: 淡出\n"
            "画面: 同源\n"
            "原声字幕: 关\n"
            "曲名: 无\n\n"
            "## 段落 1\n\n配音：测试。\n",
            encoding="utf-8",
        )
        blocks = music_mod.parse_script_music(sc)
        assert blocks[0].music_display == "六等星の夜"
        assert blocks[1].music_display == "无"

        plan = music_mod.build_timeline(tmp_path, {"segments": [{"index": 1, "duration": 2.0}]}, {"tracks": {}}, script=sc)
        spans = ch.collect_music_hud_spans(plan, None, plan["total_duration"])
        assert [(s.title, s.start, s.end) for s in spans] == [("六等星の夜", 0.0, 10.0)]

    def test_project_music_spans_and_merge_hud_dedup(self, tmp_path: Path):
        spans = (
            ch.MusicHudSpan("Song A", 0.0, 20.0),
            ch.MusicHudSpan("Song B", 25.0, 40.0),
        )
        projected = ch.project_music_spans_to_kept(spans, [(5.0, 15.0), (22.0, 35.0)], seam=0.5, tail_fade=0.5)
        # [5, 14.5) 映到 [0, 9.5)；[22, 34.5) 与 [25, 40) 交集 [25, 34.5) 映到 [13.0, 22.5)
        assert len(projected) == 2
        assert projected[0] == ch.MusicHudSpan("Song A", 0.0, 9.5)
        assert projected[1] == ch.MusicHudSpan("Song B", 13.0, 22.5)

        resolved = ch.ResolvedChapters(
            chapters=(ch.ResolvedChapter("序幕", 0.0, 10.0),),
            badge=None,
            bar_end=10.0,
            total_duration=10.0,
        )
        out = ch.write_standalone_hud_ass(resolved, tmp_path / "hud.ass", music_spans=(ch.MusicHudSpan("Song A", 0.0, 10.0),))
        text = out.read_text(encoding="utf-8")
        assert text.count("Style: HUD_DRAW,") == 1
        assert "Style: HUD_MUSIC," in text and "Song A" in text

    @needs_ffmpeg
    def test_libass_music_hud_renders_top_right_and_clears_after_end(self, tmp_path: Path):
        merged = ch.merge_hud_parts(
            ch.build_music_hud_ass((ch.MusicHudSpan("六等星の夜", 0.0, 1.5),), 1920, has_top_bar=True),
        )
        ass_path = render.build_ass(
            [{"index": 1, "duration": 3.0}],
            [{"text": "测试。", "sentences": None}],
            tmp_path / "vo.ass",
            hud=merged,
        )
        fonts_dir = paths.ROOT / "data" / "fonts"
        vf = f"ass={ass_path.name}"
        if fonts_dir.is_dir():
            (tmp_path / "_fonts").symlink_to(fonts_dir.resolve())
            vf = f"ass={ass_path.name}:fontsdir=_fonts"
        out_mp4 = tmp_path / "out.mp4"
        subprocess.run(
            [
                ffmpeg_env.ffmpeg_cmd_name(require_libass=True), "-nostdin", "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=1920x1080:r=24:d=3.0",
                "-vf", vf, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(out_mp4),
            ],
            check=True, cwd=tmp_path,
        )

        def top_right_gold_and_max(ts: float) -> tuple[bool, int]:
            png = tmp_path / f"m_{ts:.2f}.png"
            subprocess.run(
                [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
                 "-ss", f"{ts:.2f}", "-i", str(out_mp4), "-frames:v", "1", str(png)],
                check=True,
            )
            arr = np.asarray(Image.open(png).convert("RGB"))
            roi = arr[74:124, 1500:1910, :]
            gold = ((roi[:, :, 0].astype(int) > 160) & (roi[:, :, 0].astype(int) - roi[:, :, 2].astype(int) > 60)).any()
            return bool(gold), int(roi.max())

        has_gold_on, max_on = top_right_gold_and_max(0.8)
        has_gold_off, max_off = top_right_gold_and_max(2.5)
        assert has_gold_on is True and max_on > 180
        assert has_gold_off is False and max_off < 15

    @needs_ffmpeg
    def test_music_hud_no_overlap_with_subchapter_and_no_right_overflow(self, tmp_path: Path):
        """[M3] 宽拉丁字母/破折号在右对齐后绝不冲出底卡右沿；左上子节与右上浮标保持横向隔离；[M2] 无章节独立写出走 y0=30。"""
        assert 32.0 + ch.MAX_SUB_TITLE_PX < 1896.0 - min(760.0, 1920.0 * 0.40)
        no_bar_ass = ch.write_standalone_hud_ass(
            None, tmp_path / "music_only.ass", music_spans=(ch.MusicHudSpan("Song B", 0.0, 2.0),),
        )
        assert "pos(1866.0,52.0)" in no_bar_ass.read_text(encoding="utf-8")

        merged = ch.merge_hud_parts(
            ch.build_music_hud_ass(
                (
                    ch.MusicHudSpan("WWWWWWWWWWWWWWWW", 0.0, 1.5),
                    ch.MusicHudSpan("My Dearest — Album Mix…", 1.5, 3.0),
                ),
                1920,
                has_top_bar=True,
            ),
        )
        ass_path = render.build_ass(
            [{"index": 1, "duration": 3.5}],
            [{"text": "测试。", "sentences": None}],
            tmp_path / "vo_wide.ass",
            hud=merged,
        )
        fonts_dir = paths.ROOT / "data" / "fonts"
        vf = f"ass={ass_path.name}"
        if fonts_dir.is_dir():
            (tmp_path / "_fonts").symlink_to(fonts_dir.resolve())
            vf = f"ass={ass_path.name}:fontsdir=_fonts"
        out_mp4 = tmp_path / "wide.mp4"
        subprocess.run(
            [
                ffmpeg_env.ffmpeg_cmd_name(require_libass=True), "-nostdin", "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=1920x1080:r=24:d=3.5",
                "-vf", vf, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(out_mp4),
            ],
            check=True, cwd=tmp_path,
        )
        for ts in (0.7, 2.2):
            png = tmp_path / f"w_{ts:.1f}.png"
            subprocess.run(
                [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
                 "-ss", f"{ts:.1f}", "-i", str(out_mp4), "-frames:v", "1", str(png)],
                check=True,
            )
            arr = np.asarray(Image.open(png).convert("RGB"))
            assert arr[72:124, 1898:, :].max() < 15, f"t={ts} 文字冲出了浮标右沿 x=1896"
            assert arr[76:120, 1850:1895, :].max() > 160, f"t={ts} 浮标右内侧未渲染出文字"


class TestDocumentaryHud:
    """M2：纪实叠字 HUD（`角标:` 与 `头衔:` Lower-third）、安全区防重叠校验与零漂移兼容。"""

    def test_解析角标与头衔_无声明返回空_非法报错(self, tmp_path: Path):
        plain = _write_script(tmp_path, "## 段落 1\n\n配音：普通句。\n")
        assert ch.parse_script_doc_overlays(plain) == ()
        assert ch.check_script_doc_overlays(plain) is None

        ok_sc = _write_script(
            tmp_path,
            "## 段落 1\n\n配音：介绍背景。\n角标: 资料画面：BBC 1969\n\n"
            "## 原声段 C1 · 采访\n\n来源: `奥本海默 SP01` 00:10.00-00:25.00\n"
            "角标: 《奥本海默》(2023)\n"
            "头衔: 罗伯特·奥本海默 | 理论物理学家\n",
        )
        specs = ch.parse_script_doc_overlays(ok_sc)
        assert len(specs) == 2
        assert specs[0].anchor == ch.AnchorRef("seg", 1)
        assert specs[0].corner == "资料画面：BBC 1969" and specs[0].lower_third is None
        assert specs[1].anchor == ch.AnchorRef("soundbite", "C1")
        assert specs[1].corner == "《奥本海默》(2023)"
        assert specs[1].lower_third == ("罗伯特·奥本海默", "理论物理学家")

        # 非法头衔（缺少 | / 空姓名 / 空角标）
        for bad_line, match in (
            ("头衔: 只有姓名没身份\n", "分隔符"),
            ("头衔: 姓名 | \n", "格式不对"),
            ("角标:   \n", "不能为空"),
        ):
            p_bad = _write_script(tmp_path, "## 段落 1\n\n配音：甲。\n" + bad_line)
            with pytest.raises(SystemExit, match=match):
                ch.parse_script_doc_overlays(p_bad)

    def test_角标四种HUD组合自动避让_且全部通过几何不相交校验(self):
        combos = [
            (False, False, False, "right"),
            (True, False, False, "right"),
            (False, True, False, "left"),
            (True, True, False, "left"),
            (True, True, True, "right"),
        ]
        for has_bar, has_mus, has_sub, want_side in combos:
            c_box, side = ch.compute_corner_box(
                "资料画面：BBC 1969",
                has_top_bar=has_bar,
                has_music_hud=has_mus,
                has_sub_chapters=has_sub,
            )
            assert side == want_side
            lt_box = ch.compute_lower_third_box("罗伯特·奥本海默", "理论物理学家")
            errs = ch.validate_doc_hud_geometry(
                c_box, lt_box,
                has_top_bar=has_bar,
                has_music_hud=has_mus,
                has_sub_chapters=has_sub,
            )
            assert errs == [], (combos, errs)
            if has_bar:
                assert c_box.y0 >= ch.BAR_HEIGHT

    def test_头衔条位于底部字幕安全区上方_侵入安全区被硬拦截(self):
        # 正常 margin_v=90 与避让硬字幕的 margin_v=160 均严格位于安全区上方
        for mv, bg in ((90, False), (160, True)):
            sub_zone = ch.subtitle_safe_zone(margin_v=mv, bg_box=bg)
            lt_box = ch.compute_lower_third_box("受访人", "纪录片导演", margin_v=mv, bg_box=bg)
            assert lt_box.y1 < sub_zone.y0
            assert ch.validate_doc_hud_geometry(None, lt_box, margin_v=mv, bg_box=bg) == []

        # 刻意构造侵入底部字幕安全区的盒 → validate_doc_hud_geometry 必报违例
        bad_lt = ch.HudBox(64.0, 820.0, 460.0, 912.0)
        errs = ch.validate_doc_hud_geometry(None, bad_lt, margin_v=90, font_size=54)
        assert any("底部字幕安全区" in e for e in errs)

        # 极端 margin_v 把头衔条顶出画面或撞顶栏 → build_doc_hud_ass 当场拦截
        ov = (ch.ResolvedDocOverlay(start=0.0, end=6.0, lower_third=("甲", "乙")),)
        with pytest.raises(SystemExit, match="安全区校验失败"):
            ch.build_doc_hud_ass(ov, has_top_bar=True, margin_v=880)

    def test_头衔条默认4_5秒并夹紧至段长_无叠字稿件vo_ass逐字节一致(self, tmp_path: Path):
        # 1. 段长 10s → 头衔条显示 4.5s（0:00:02.00 → 0:00:06.50）；段长 2.2s → 夹紧至 2.2s（0:00:12.00 → 0:00:14.20）
        ovs = (
            ch.ResolvedDocOverlay(start=2.0, end=12.0, lower_third=("甲", "物理学家")),
            ch.ResolvedDocOverlay(start=12.0, end=14.2, lower_third=("乙", "历史学家")),
        )
        res = ch.build_doc_hud_ass(ovs)
        assert res is not None
        styles, events = res
        assert "Style: HUD_DOC_NAME," in styles
        name_evts = [e for e in events if ",HUD_DOC_NAME," in e]
        assert len(name_evts) == 2
        assert "0:00:02.00,0:00:06.50" in name_evts[0]
        assert "0:00:12.00,0:00:14.20" in name_evts[1]

        # 2. 不写角标/头衔时 build_doc_hud_ass 返回 None，merge_hud_parts 结果不变，vo.ass 逐字节一致
        assert ch.build_doc_hud_ass(()) is None
        segs = [{"index": 1, "duration": 3.0}]
        audio = [{"text": "一句旁白。", "sentences": None}]
        old_ass = render.build_ass(segs, audio, tmp_path / "old.ass").read_text(encoding="utf-8")
        new_ass = render.build_ass(
            segs, audio, tmp_path / "new.ass",
            hud=ch.merge_hud_parts(None, None, ch.build_doc_hud_ass(())),
        ).read_text(encoding="utf-8")
        assert old_ass == new_ass

    def test_原声段可作为章节锚点_且普通期BGM曲名浮标在原声段槽位隐去(self, tmp_path: Path):
        sc = _write_script(
            tmp_path,
            "## 章节 · 01 背景\n## 段落 1\n配音：背景介绍。\n\n"
            "## 章节 · 02 采访\n## 原声段 C1 · 证言\n来源: `奥本海默 SP01` 00:10.00-00:25.00\n",
        )
        spec = ch.parse_script_chapters(sc)
        assert spec is not None
        assert spec.chapters[1].anchor == ch.AnchorRef("soundbite", "C1")

        mplan = {
            "has_music_blocks": False,
            "blocks": [{"kind": "soundbite", "label": "C1", "start": 10.0, "dur": 15.0}],
            "tracks": [],
        }
        bgm_plan = [({"name": "主旋律", "dur": 100.0}, 0.0, 0.0)]
        res = ch.resolve_chapters(tmp_path, spec, {1: (0.0, 10.0)}, mplan, 25.0)
        assert res.chapters[1].start == pytest.approx(10.0) and res.chapters[1].end == pytest.approx(25.0)

        spans = ch.collect_music_hud_spans(mplan, bgm_plan, 35.0)
        assert [(s.title, s.start, s.end) for s in spans] == [
            ("主旋律", 0.0, 10.0),
            ("主旋律", 25.0, 35.0),
        ]

    @needs_ffmpeg
    def test_libass真实渲染角标与头衔条且与底部字幕分层不相交(self, tmp_path: Path):
        doc_hud = ch.build_doc_hud_ass(
            (ch.ResolvedDocOverlay(start=0.0, end=3.0, corner="资料画面：BBC 1969", lower_third=("奥本海默", "物理学家")),),
            1920, 1080,
            has_top_bar=False, has_music_hud=False,
        )
        ass_path = render.build_ass(
            [{"index": 1, "duration": 3.0}],
            [{"text": "底部字幕测试内容。", "sentences": None}],
            tmp_path / "doc.ass",
            hud=doc_hud,
        )
        out_png = tmp_path / "doc_frame.png"
        subprocess.run([
            ffmpeg_env.ffmpeg_cmd_name(require_libass=True), "-nostdin", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=black:s=1920x1080:d=3.0",
            "-ss", "1.0", "-vf", f"ass={ass_path.name}", "-frames:v", "1", str(out_png),
        ], check=True, cwd=tmp_path)
        arr = np.asarray(Image.open(out_png).convert("RGB"))
        # 右上角标区域（y=30..64, x=1500..1890）有渲染像素
        assert arr[28:68, 1500:1890, :].max() > 120
        # Lower-third 区域（y=758..850, x=64..420）有暖金竖条与文字像素
        assert arr[756:852, 62:420, :].max() > 140
        # 安全区隔离带（y=854..874, x=64..500）保持黑底无碰撞
        assert arr[854:874, 64:500, :].max() < 20

    def test_M3_check_script_doc_overlays结合顶部HUD判据_且非目标块角标头衔报FAIL(self, tmp_path: Path):
        # 1. 含章节 + 子节 + margin_v=740 时头衔条撞上 sub_chapter，check_script 与 render 同判 FAIL
        sc = _write_script(
            tmp_path,
            "## 章节 · 01\n### 子节 · A\n## 段落 1\n配音：甲。\n角标: 资料\n头衔: 甲 | 乙\n\n"
            "## 章节 · 02\n## 段落 2\n配音：乙。\n",
        )
        res = ch.check_script_doc_overlays(sc, margin_v=740, font_size=54, bg_box=False)
        assert res is not None and res[0] is False and "sub_chapter" in res[1]

        # 2. 落在 `## 音乐段` 或段外的 `角标:`/`头衔:` 显式报 FAIL，不静默丢弃
        sc_bad = _write_script(
            tmp_path,
            "## 音乐段 M1\n音乐: `曲` 00:00-00:10\n过渡: 淡出\n角标: 错放的角标\n\n## 段落 1\n配音：甲。\n",
        )
        with pytest.raises(SystemExit, match="只能写在"):
            ch.parse_script_doc_overlays(sc_bad)
        res_bad = ch.check_script_doc_overlays(sc_bad)
        assert res_bad is not None and res_bad[0] is False and "只能写在" in res_bad[1]

        # 3. 复审 #4：无空格 `## 音乐段M1` 不得因中文后 \b 漏判 has_music_hud
        sc_m_nospace = _write_script(
            tmp_path,
            "## 音乐段M1\n音乐: `曲` 00:00-00:10\n过渡: 淡出\n\n## 段落 1\n配音：甲。\n角标: 资料\n",
        )
        _, has_music, _ = ch._infer_top_hud_flags(sc_m_nospace)
        assert has_music is True

        # 4. 复审 #2：三顶栏共存下移角标（y1=164）时 doc_corner_strip_height 抬高至 176，普通卷维持 128
        ov = ch.ResolvedDocOverlay(start=0.0, end=5.0, corner="《片名》2020", lower_third=None)
        box, _ = ch.compute_corner_box(ov.corner, has_top_bar=True, has_music_hud=True, has_sub_chapters=True)
        h_triple = ch.doc_corner_strip_height(
            (ov,), 1080, has_top_bar=True, has_music_hud=True, has_sub_chapters=True,
        )
        assert h_triple == 176 and box.y1 <= h_triple
        assert ch.doc_corner_strip_height((ov,), 1080, has_top_bar=True) == 128
        assert ch.hud_strip_height(1080) == 128



