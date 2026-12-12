"""phase0 的批处理纪律（E10）与成对跳过判据。

2026-08-16 审计：① verify 分支早就是逐集 FAIL，build/register 却是裸奔——
一集字幕解析不出台词（SystemExit）或 intact 不过，后面二十几集全停；
② 跳过判据只看 .npy，写一半崩溃的孤儿残骸被当成「已索引」跳过重建。
verify/build/register 都是模型/ffmpeg 边界，按项目约定在边界注入观测值
（先例见 test_tts 的回读豁免、test_check_script 的 load_sources）。
"""

import sys
from pathlib import Path

import pytest

from pipeline import ingest


def _mk(tmp_path, name):
    v = tmp_path / name
    v.write_bytes(b"mkv")
    (tmp_path / name.replace(".mkv", ".Chs&Jap.ass")).write_text(
        "[Script Info]", encoding="utf-8")
    return v


class TestPhase0Batch:
    def _env(self, monkeypatch, results):
        calls = []
        monkeypatch.setattr(ingest, "verify", lambda v, s: (True, []))
        monkeypatch.setattr(ingest, "register",
                            lambda v, a, s, e, **_: calls.append(("reg", e)) or {})

        def build(sub, anime, season, ep, index_dir):
            calls.append(("build", ep))
            r = results[ep]
            if isinstance(r, BaseException):
                raise r
            return r
        monkeypatch.setattr(ingest, "build", build)
        return calls

    def test_一集build失败整批继续(self, tmp_path, monkeypatch):
        v1, v2 = _mk(tmp_path, "[01].mkv"), _mk(tmp_path, "[02].mkv")
        calls = self._env(monkeypatch, {1: SystemExit("FAIL 未解析出台词"), 2: 120})
        bad = ingest.phase0([v1, v2], "春物", 1, index_dir=tmp_path / "idx")
        assert bad == 1
        assert ("build", 2) in calls and ("reg", 2) in calls   # 第二集照常入库

    def test_一集register失败整批继续(self, tmp_path, monkeypatch):
        v1, v2 = _mk(tmp_path, "[01].mkv"), _mk(tmp_path, "[02].mkv")
        calls = self._env(monkeypatch, {1: 120, 2: 121})
        monkeypatch.setattr(ingest, "register",
                            lambda v, a, s, e, **_: (_ for _ in ()).throw(
                                SystemExit("FAIL 片源不完整")) if e == 1
                            else calls.append(("reg", e)) or {})
        bad = ingest.phase0([v1, v2], "春物", 1, index_dir=tmp_path / "idx")
        assert bad == 1 and ("reg", 2) in calls

    def test_孤儿npy不算已索引_不跳过(self, tmp_path, monkeypatch):
        # npy 在、json 缺（写一半崩溃的残骸）→ 必须重建，不许 SKIP
        v1, v2 = _mk(tmp_path, "[01].mkv"), _mk(tmp_path, "[02].mkv")
        idx = tmp_path / "idx"
        idx.mkdir()
        (idx / "春物_S01E01.npy").write_bytes(b"")
        calls = self._env(monkeypatch, {1: 111, 2: 222})
        ingest.phase0([v1, v2], "春物", 1, index_dir=idx)
        assert ("build", 1) in calls      # 旧判据会 SKIP 第 1 集

    def test_成对索引才跳过(self, tmp_path, monkeypatch):
        v1 = _mk(tmp_path, "[01].mkv")
        idx = tmp_path / "idx"
        idx.mkdir()
        (idx / "春物_S01E01.npy").write_bytes(b"")
        (idx / "春物_S01E01.json").write_text("{}", encoding="utf-8")
        calls = self._env(monkeypatch, {1: 111})
        bad = ingest.phase0([v1], "春物", 1, index_dir=idx)
        assert bad == 0 and calls == []   # 完整在盘 → SKIP，不重跑


class TestRequireData:
    """ingest/subindex 的 main 必须先 require_data（2026-08-16 审计 2-17）。

    register/build 都会往 data/ 里 mkdir——缺 data/ 时自动创建实体目录，
    正是 CLAUDE.md「脚本绝不自动创建 data/」要防的后果（符号链接指向
    未挂载卷时几十 G 静默写进系统盘的前半段）。
    """

    def test_ingest缺data目录当场报错(self, monkeypatch):
        from pipeline import paths
        monkeypatch.setattr(paths, "DATA", tmp := __import__("pathlib").Path("/nonexistent-ava"))
        monkeypatch.setattr("sys.argv", ["ingest", "probe", "x.mkv"])
        with pytest.raises(SystemExit, match="先建存储骨架"):
            ingest.main()

    def test_subindex缺data目录当场报错(self, monkeypatch):
        from pipeline import subindex
        from pipeline import paths
        monkeypatch.setattr(paths, "DATA", __import__("pathlib").Path("/nonexistent-ava"))
        monkeypatch.setattr("sys.argv", ["subindex", "search", "查询"])
        with pytest.raises(SystemExit, match="先建存储骨架"):
            subindex.main()


class TestVerifyWindowGuard:
    """verify 采样窗护栏（2026-08-16 审计 2-31，核实属实）。

    dur<100s 时 hi = dur*0.8-60 < lo，rng.uniform(lo, hi) 采出负起点，
    ffmpeg -ss 负值报错——离「这片太短，采不出窗」的病根很远。
    护栏放在 ASR 依赖 import 之前（短片失败不等模型加载，测试也不依赖 mlx）。
    """

    def test_短视频当场报错给出替代路径(self, monkeypatch):
        monkeypatch.setattr(ingest, "_video_duration", lambda v: 60.0)
        with pytest.raises(SystemExit, match="采不出"):
            ingest.verify(Path("短特典.mkv"), Path("外挂.ass"))

    def test_足够长的视频不受影响(self, monkeypatch):
        calls = {}

        def fake_uniform(lo, hi):
            calls.setdefault("range", []).append((lo, hi))
            return 1000.0

        import random as _random
        monkeypatch.setattr(ingest, "_video_duration", lambda v: 1500.0)
        monkeypatch.setattr(_random.Random, "uniform", fake_uniform)
        # 走到 ASR 之前只断言窗口合法：1500s 时 hi=1140 > lo=300
        try:
            ingest.verify(Path("正片.mkv"), Path("外挂.ass"))
        except Exception:
            pass    # 后续需要真模型/文件，任何异常都行——窗口计算已经过掉了
        assert all(lo < hi for lo, hi in calls.get("range", []))


class TestPhase0MovieEntry:
    """剧场版/电影单文件：--episode 显式给号，跳过 [NN] 文件名正则（N26）。

    变异检验：把 phase0 里的 episode 分支删掉，第一个用例立刻红（坏名直接 FAIL）。
    """

    def _env(self, monkeypatch):
        calls = []
        monkeypatch.setattr(ingest, "verify", lambda v, s: (True, []))
        monkeypatch.setattr(ingest, "register",
                            lambda v, a, s, e, **_: calls.append(("reg", e)) or {})
        monkeypatch.setattr(ingest, "build",
                            lambda sub, anime, season, ep, index_dir:
                            calls.append(("build", ep)) or 10)
        return calls

    def test_episode显式给号跳过文件名正则(self, tmp_path, monkeypatch):
        v = _mk(tmp_path, "你的名字。.mkv")      # 电影文件名里没有 [NN]
        calls = self._env(monkeypatch)
        bad = ingest.phase0([v], "你的名字", 1, index_dir=tmp_path / "idx", episode=1)
        assert bad == 0
        assert ("build", 1) in calls and ("reg", 1) in calls

    def test_无episode时电影名诚实失败(self, tmp_path, monkeypatch):
        v = _mk(tmp_path, "你的名字。.mkv")
        self._env(monkeypatch)
        bad = ingest.phase0([v], "你的名字", 1, index_dir=tmp_path / "idx")
        assert bad == 1          # FAIL 报出来并计入，不是静默跳过也不是崩溃

    def test_episode只许单文件(self, monkeypatch):
        monkeypatch.setattr(ingest.paths, "require_data", lambda: None)
        monkeypatch.setattr(sys, "argv", ["ingest", "phase0", "a.mkv", "b.mkv",
                                          "--anime", "x", "--season", "1", "--episode", "1"])
        with pytest.raises(SystemExit):
            ingest.main()


class TestPhase0ReindexFingerprint:
    """N5：phase0 --reindex 跳过 verify 的指纹门禁（path + size + sub_sha256）。

    旧实现只看集号 tag（如 S01E01）在不在 sources.json[anime] 里——
    同名替换 .mkv/.ass 或换路径重跑 --reindex 时，对轴校验被静默跳过，
    新片源/新字幕未经 verify 直接写进索引与 sources.json。
    """

    def _setup(self, tmp_path, monkeypatch):
        src_json = tmp_path / "sources.json"
        monkeypatch.setattr(ingest, "SOURCES", src_json)
        monkeypatch.setattr(ingest, "intact", lambda v: (True, ""))
        monkeypatch.setattr(
            ingest, "probe_video",
            lambda v: {"duration": 1440.0, "fps": "24000/1001",
                       "frame": 1001 / 24000, "width": 1920, "height": 1080},
        )
        calls = []
        monkeypatch.setattr(
            ingest, "verify",
            lambda v, s: (calls.append(("verify", v.name, s.name)) or True, []),
        )
        monkeypatch.setattr(
            ingest, "build",
            lambda sub, a, s, e, idx: calls.append(("build", e)) or 120,
        )
        return src_json, calls

    def test_指纹未变免跑verify_替换片源或字幕强制重跑(self, tmp_path, monkeypatch):
        src_json, calls = self._setup(tmp_path, monkeypatch)
        v1 = _mk(tmp_path, "[01].mkv")
        s1 = tmp_path / "[01].Chs&Jap.ass"
        idx = tmp_path / "idx"

        # ① 首次入库：跑 verify + build + register（落盘 size 与 sub_sha256）
        assert ingest.phase0([v1], "春物", 1, index_dir=idx) == 0
        assert calls == [("verify", "[01].mkv", "[01].Chs&Jap.ass"), ("build", 1)]
        entry = __import__("json").loads(src_json.read_text(encoding="utf-8"))["春物"]["S01E01"]
        assert entry["size"] == 3 and len(entry["sub_sha256"]) == 64

        # ② 未动片源与字幕，跑 --reindex → 免跑 verify，只跑 build
        calls.clear()
        assert ingest.phase0([v1], "春物", 1, index_dir=idx, reindex=True) == 0
        assert calls == [("build", 1)]

        # ③ 同文件名替换片源 .mkv（size 变）→ 强制重跑 verify
        calls.clear()
        v1.write_bytes(b"mkv-replaced-v2")
        assert ingest.phase0([v1], "春物", 1, index_dir=idx, reindex=True) == 0
        assert calls == [("verify", "[01].mkv", "[01].Chs&Jap.ass"), ("build", 1)]

        # ④ 同文件名替换外挂字幕 .ass（sub_sha256 变）→ 强制重跑 verify
        calls.clear()
        s1.write_text("[Script Info]\nreplaced-sub-v2", encoding="utf-8")
        assert ingest.phase0([v1], "春物", 1, index_dir=idx, reindex=True) == 0
        assert calls == [("verify", "[01].mkv", "[01].Chs&Jap.ass"), ("build", 1)]

        # ⑤ 换了文件路径（size 与字幕内容完全相同，仅 path 变）→ 同样强制重跑 verify
        calls.clear()
        sub_dir = tmp_path / "other_group"
        sub_dir.mkdir()
        v2 = sub_dir / "[01].mkv"
        v2.write_bytes(v1.read_bytes())
        (sub_dir / "[01].Chs&Jap.ass").write_text(s1.read_text(encoding="utf-8"), encoding="utf-8")
        assert ingest.phase0([v2], "春物", 1, index_dir=idx, reindex=True) == 0
        assert calls == [("verify", "[01].mkv", "[01].Chs&Jap.ass"), ("build", 1)]

    def test_换文件路径或旧表缺指纹强制重跑_且对轴不过则拦截(self, tmp_path, monkeypatch):
        import json as _json
        src_json, calls = self._setup(tmp_path, monkeypatch)
        v1 = _mk(tmp_path, "[01].mkv")
        idx = tmp_path / "idx"

        # 模拟旧版 sources.json（只有 path/duration，无 size/sub_sha256）
        src_json.write_text(_json.dumps({
            "春物": {"S01E01": {"path": str(v1), "duration": 1440.0,
                                "fps": "24000/1001", "frame": 0.0417,
                                "width": 1920, "height": 1080}}
        }), encoding="utf-8")
        # 且此时被替换的新片源对轴校验不过
        monkeypatch.setattr(
            ingest, "verify",
            lambda v, s: (calls.append(("verify", v.name)) and False, ["  对齐窗偏移 5.0s"]),
        )
        bad = ingest.phase0([v1], "春物", 1, index_dir=idx, reindex=True)
        assert bad == 1
        assert calls == [("verify", "[01].mkv")]  # 必须触发 verify 且拦截 build/register


class TestBitmapSubRejection:
    """M1：蓝光 PGS / DVD VobSub / DVB / XSUB 图形字幕提前识别并拒收，严禁传给 ffmpeg -c:s text。"""

    @pytest.mark.parametrize("codec", ["hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"])
    def test_位图字幕即使标简体中文也判负分拒收(self, codec):
        t = ingest.SubTrack(index=2, codec=codec, language="chi", title="简中")
        assert t.is_bitmap is True
        assert t.score() < 0

    def test_仅有位图字幕时select_sub_track报明确外挂SRT与ASR指引(self):
        tracks = [
            ingest.SubTrack(index=2, codec="hdmv_pgs_subtitle", language="chi", title="简中"),
            ingest.SubTrack(index=3, codec="dvd_subtitle", language="eng", title="English"),
        ]
        with pytest.raises(LookupError) as exc_info:
            ingest.select_sub_track(tracks)
        msg = str(exc_info.value)
        assert "hdmv_pgs_subtitle" in msg
        assert ".srt" in msg and "ASR" in msg

    def test_文本轨与位图轨共存时自动选文本轨(self):
        tracks = [
            ingest.SubTrack(index=2, codec="hdmv_pgs_subtitle", language="chi", title="简中"),
            ingest.SubTrack(index=3, codec="subrip", language="chi", title="简体"),
        ]
        picked = ingest.select_sub_track(tracks)
        assert picked.index == 3 and picked.codec == "subrip"

    def test_中文PGS与英文ASS共存时拒收英文轨并给出PGS指引(self):
        # Blocker 1 回归：蓝光 MKV 同时含中文 PGS 和英文 ASS/SRT 时绝不能静默选中英文字幕
        tracks = [
            ingest.SubTrack(index=2, codec="hdmv_pgs_subtitle", language="chi", title="简中"),
            ingest.SubTrack(index=3, codec="ass", language="eng", title="English"),
            ingest.SubTrack(index=4, codec="subrip", language="und", title="English SDH"),
        ]
        assert tracks[1].score() < 0
        assert tracks[2].score() < 0
        with pytest.raises(LookupError) as exc_info:
            ingest.select_sub_track(tracks)
        msg = str(exc_info.value)
        assert "hdmv_pgs_subtitle" in msg and ".srt" in msg and "ASR" in msg

        # 复审 Minor 1 回归：zh-tw / cmn / 中英文双语 均应放行，en-GB / English (GB) 不可借 gb 绕过非中文拒收
        assert ingest.SubTrack(2, "subrip", "zh-tw", "中文").score() > 0
        assert ingest.SubTrack(2, "subrip", "cmn", "国语").score() > 0
        assert ingest.SubTrack(2, "ass", "und", "中英文双语").score() > 0
        assert ingest.SubTrack(2, "ass", "en-GB", "English").score() < 0
        assert ingest.SubTrack(2, "ass", "eng", "English (GB)").score() < 0
        with pytest.raises(LookupError, match="hdmv_pgs_subtitle"):
            ingest.select_sub_track([
                ingest.SubTrack(2, "hdmv_pgs_subtitle", "chi", "简中"),
                ingest.SubTrack(3, "ass", "en-GB", "English (GB)"),
            ])

    def test_extract显式传入位图轨直接拒收绝不调用ffmpeg(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            ingest.subprocess, "run",
            lambda *a, **kw: pytest.fail("位图字幕禁止调用 ffmpeg -c:s text"),
        )
        pgs = ingest.SubTrack(index=2, codec="hdmv_pgs_subtitle", language="chi", title="PGS")
        with pytest.raises(LookupError, match="hdmv_pgs_subtitle"):
            ingest.extract(tmp_path / "movie.mkv", tmp_path / "out.srt", track=pgs)


class TestMultilingualVerifyAndProbe:
    """M1：解除 KANA / language='ja' 硬编码；解析色彩/扫描/VFR/首选音轨；电影剧集命名预设。"""

    def test_extract_window_line按语言拆解双语单事件合并行(self):
        bilingual_en_zh = "我们必须立刻离开这里\\NWe have to leave right now"
        assert ingest.extract_window_line(bilingual_en_zh, "zh") == "我们必须立刻离开这里"
        assert ingest.extract_window_line(bilingual_en_zh, "en") == "We have to leave right now"
        assert ingest.extract_window_line(bilingual_en_zh, "ja") is None

        # Major 1 回归：中文行里夹带 FBI/MIT 缩写时，en 模式只取纯英文行，不重复拼接
        bilingual_abbr = "我们在FBI和MIT工作\\NWe work at the FBI and MIT."
        assert ingest.extract_window_line(bilingual_abbr, "en") == "We work at the FBI and MIT."

        bilingual_ja_zh = "青春は嘘で悪だ\\N青春是谎言 亦是罪恶"
        assert ingest.extract_window_line(bilingual_ja_zh, "ja") == "青春は嘘で悪だ"
        assert ingest.extract_window_line(bilingual_ja_zh, "zh") == "青春是谎言 亦是罪恶"

    def test_subs_in_window真实读取SRT按lang抽取并清洗听障标签(self, tmp_path):
        srt = tmp_path / "film.srt"
        srt.write_text(
            "1\n00:00:10,000 --> 00:00:13,000\n[music] 你好世界\n(sighs) Hello world\n\n"
            "2\n00:00:20,000 --> 00:00:23,000\n时间不多了\nWe are running out of time\n\n"
            "3\n00:02:00,000 --> 00:02:03,000\n窗外台词\nOutside window\n",
            encoding="utf-8",
        )
        assert ingest._subs_in_window(srt, 0.0, 60.0, lang="zh") == "你好世界时间不多了"
        assert ingest._subs_in_window(srt, 0.0, 60.0, lang="en") == "Hello world We are running out of time"
        assert ingest._subs_in_window(srt, 0.0, 60.0, lang="ja") == ""

    def test_resolve_verify_target支持默认ja与auto探测与显式音轨校验(self):
        assert ingest.resolve_verify_target("ja") == ("ja", 0)
        assert ingest.resolve_verify_target("en", {"audio_stream": 1, "audio_lang": "eng"}) == ("en", 1)
        assert ingest.resolve_verify_target("auto", {"audio_stream": 2, "audio_lang": "chi"}, audio_stream=2) == ("zh", 2)
        # Major 2 回归：--lang auto 传入 --audio-stream 2 时，绝不能错配第 0 轨的 eng 语言
        with pytest.raises(SystemExit, match="错配"):
            ingest.resolve_verify_target("auto", {"audio_stream": 0, "audio_lang": "eng"}, audio_stream=2)
        with pytest.raises(SystemExit, match="显式传"):
            ingest.resolve_verify_target("auto", {"audio_stream": 0, "audio_lang": "und"})

    def test_parse_video_probe真实ffprobe_JSON提取HDR隔行VFR与显式音轨(self):
        hdr_json = {
            "format": {"duration": "7200.5"},
            "streams": [
                {
                    "index": 0, "codec_type": "video",
                    "r_frame_rate": "24000/1001", "avg_frame_rate": "24000/1001",
                    "width": 3840, "height": 2160,
                    "color_transfer": "smpte2084", "color_primaries": "bt2020",
                    "color_space": "bt2020nc",
                    "field_order": "progressive",
                },
                {
                    "index": 1, "codec_type": "audio", "channels": 2,
                    "tags": {"language": "eng", "title": "Director's Commentary"},
                    "disposition": {"default": 0},
                },
                {
                    "index": 2, "codec_type": "audio", "channels": 6,
                    "tags": {"language": "eng", "title": "Main 5.1"},
                    "disposition": {"default": 1},
                },
                {
                    "index": 3, "codec_type": "audio", "channels": 2,
                    "tags": {"language": "chi", "title": "国语配音"},
                    "disposition": {"default": 0},
                },
            ],
        }
        spec = ingest.parse_video_probe(hdr_json)
        assert spec["color_transfer"] == "smpte2084"
        assert spec["color_primaries"] == "bt2020"
        assert spec["color_space"] == "bt2020nc"
        assert spec["field_order"] == "progressive"
        assert spec["is_vfr"] is False
        assert spec["audio_stream"] == 1        # 跳过第 0 条导演评论轨，选中第 1 条主 5.1 轨
        assert spec["audio_lang"] == "eng"
        assert spec["audio_channels"] == 6

        # Major 2：显式指定 audio_stream=2 时按该轨读取 chi / 2ch，并供 --lang auto 正确识别 zh
        spec_track2 = ingest.parse_video_probe(hdr_json, audio_stream=2)
        assert spec_track2["audio_stream"] == 2 and spec_track2["audio_lang"] == "chi"
        assert ingest.resolve_verify_target("auto", spec_track2, audio_stream=2) == ("zh", 2)

        # Major 4：1080i 场率 r=60000/1001 vs 帧率 avg=30000/1001 不误判 VFR；非 2x 偏离才判 VFR
        interlaced_cfr = {
            "format": {"duration": "3000.0"},
            "streams": [{
                "index": 0, "codec_type": "video",
                "r_frame_rate": "60000/1001", "avg_frame_rate": "30000/1001",
                "width": 1920, "height": 1080, "field_order": "tt",
            }],
        }
        assert ingest.parse_video_probe(interlaced_cfr)["is_vfr"] is False

        vfr_interlaced_json = {
            "format": {"duration": "3000.0"},
            "streams": [{
                "index": 0, "codec_type": "video",
                "r_frame_rate": "30000/1001", "avg_frame_rate": "27400/1001",
                "width": 1920, "height": 1080, "field_order": "tt",
            }],
        }
        spec2 = ingest.parse_video_probe(vfr_interlaced_json)
        assert spec2["field_order"] == "tt"
        assert spec2["is_vfr"] is True
        assert "audio_stream" not in spec2

    def test_series与movie命名预设与多后缀字幕查找与音轨透传(self, tmp_path, monkeypatch):
        pat, sglob, ep = ingest.resolve_phase0_preset("series", None, None, None)
        assert pat == ingest.EP_PATTERN_SERIES and sglob == ingest.SUB_GLOB_TEXT and ep is None
        # Minor 2：4 位集号 S01E1000 不得被截断为 S01E100
        assert __import__("re").search(pat, "Show.S01E1000.mkv", __import__("re").I) is None

        # Major 5：实测 movie 预设（单文件默认 episode=1 + *.srt,*.ass）
        mpat, msglob, mep = ingest.resolve_phase0_preset("movie", None, None, None)
        assert mpat == ingest.EP_PATTERN and msglob == ingest.SUB_GLOB_TEXT and mep == 1
        assert ingest.resolve_phase0_preset("movie", None, None, 2)[2] == 2

        v = tmp_path / "Show.S01E105.mkv"
        v.write_bytes(b"mkv")
        (tmp_path / "Show.S01E105.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\n你好\n", encoding="utf-8")
        assert ingest._find_sub(v, sglob) == tmp_path / "Show.S01E105.srt"

        calls = []
        monkeypatch.setattr(ingest, "verify", lambda _v, _s, **kw: (calls.append(("verify", kw)) or True, []))
        monkeypatch.setattr(ingest, "build", lambda sub, a, s, e, idx: calls.append(("build", e)) or 5)
        monkeypatch.setattr(ingest, "register", lambda v_, a, s, e, **kw: calls.append(("reg", e, kw.get("prefer_lang"), kw.get("audio_stream"))) or {})
        bad = ingest.phase0(
            [v], "长篇剧", 1, pattern=pat, glob=sglob, index_dir=tmp_path / "idx",
            lang="en", audio_stream=1,
        )
        assert bad == 0
        assert ("build", 105) in calls
        assert ("verify", {"lang": "en", "audio_stream": 1}) in calls
        assert ("reg", 105, "en", 1) in calls


class TestPhase0ConcurrencyAndSafety:
    """Perf v2 P6：phase0 按集限流并发、sources.json 写安全与确定性顺序、asr_sem 单槽限流。"""

    def _make_season(self, base: Path, count: int) -> list[Path]:
        base.mkdir(parents=True, exist_ok=True)
        vids = []
        for ep in range(1, count + 1):
            v = base / f"Show [{ep:02d}].mkv"
            v.write_bytes(f"mkv-ep-{ep:02d}".encode("utf-8"))
            (base / f"Show [{ep:02d}].Chs&Jap.ass").write_text(
                f"[Script Info]\n; ep {ep}\n", encoding="utf-8"
            )
            vids.append(v)
        return vids

    def test_多集并发写入sources零丢项_顺序与字节与workers1严格一致(self, tmp_path, monkeypatch):
        import json as _json
        import time

        vids = self._make_season(tmp_path / "raw", 8)
        monkeypatch.setattr(ingest, "intact", lambda v: (True, "ok"))
        monkeypatch.setattr(
            ingest, "probe_video",
            lambda v: {
                "duration": 1440.0, "fps": "24000/1001",
                "frame": 1001 / 24000, "width": 1920, "height": 1080,
            },
        )
        monkeypatch.setattr(ingest, "verify", lambda v, s: (True, []))

        # 让靠后的集故意先完成，反向打乱完成顺序以检验最终落盘顺序确定性
        def slow_build(sub, anime, season, ep, index_dir):
            time.sleep((9 - ep) * 0.005)
            return ep * 10

        monkeypatch.setattr(ingest, "build", slow_build)

        # 预置一条既有记录，验证预置键位与新键位在 workers=1 与 workers=4 下完全等价
        seed_db = {"测试番": {"S01E00": {"path": "/seed/ova.mkv", "size": 1}}}

        src_serial = tmp_path / "sources_serial.json"
        src_serial.write_text(_json.dumps(seed_db, ensure_ascii=False, indent=2), encoding="utf-8")
        monkeypatch.setattr(ingest, "SOURCES", src_serial)
        rows1, bad1 = ingest._phase0_run(
            vids, "测试番", 1, index_dir=tmp_path / "idx1", workers=1
        )

        src_par = tmp_path / "sources_parallel.json"
        src_par.write_text(_json.dumps(seed_db, ensure_ascii=False, indent=2), encoding="utf-8")
        monkeypatch.setattr(ingest, "SOURCES", src_par)
        rows4, bad4 = ingest._phase0_run(
            vids, "测试番", 1, index_dir=tmp_path / "idx4", workers=4
        )

        assert bad1 == 0 and bad4 == 0
        assert rows4 == rows1
        raw1 = src_serial.read_text(encoding="utf-8")
        raw4 = src_par.read_text(encoding="utf-8")
        assert raw4 == raw1
        parsed = _json.loads(raw4)
        assert list(parsed["测试番"].keys()) == [f"S01E{i:02d}" for i in range(0, 9)]
        assert list(tmp_path.glob("*.tmp")) == []

    def test_多线程直接并发register受锁保护零丢项且原子无残留(self, tmp_path, monkeypatch):
        from concurrent.futures import ThreadPoolExecutor
        import json as _json
        import time

        src_json = tmp_path / "sources.json"
        monkeypatch.setattr(ingest, "SOURCES", src_json)
        monkeypatch.setattr(ingest, "intact", lambda v: (True, "ok"))
        monkeypatch.setattr(
            ingest, "probe_video",
            lambda v: {"duration": 100.0, "fps": "24/1", "frame": 1 / 24, "width": 1920, "height": 1080},
        )
        # 在真实 atomic_write 前加微小延迟以放大无锁时的 read-modify-write 竞态（供变异检验击穿）
        real_atomic = ingest.paths.atomic_write

        def delayed_atomic(dest, data):
            time.sleep(0.005)
            return real_atomic(dest, data)

        monkeypatch.setattr(ingest.paths, "atomic_write", delayed_atomic)

        vids = []
        for ep in range(1, 13):
            v = tmp_path / f"ep{ep:02d}.mkv"
            v.write_bytes(b"v")
            vids.append((ep, v))

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(ingest.register, v, "并发番", 1, ep) for ep, v in vids]
            for f in futs:
                f.result()

        db = _json.loads(src_json.read_text(encoding="utf-8"))
        assert set(db["并发番"].keys()) == {f"S01E{ep:02d}" for ep in range(1, 13)}
        assert list(tmp_path.glob(".*.tmp")) == []

    def test_并发单集失败不中断其余集_bad计数与结果行顺序精确(self, tmp_path, monkeypatch):
        import json as _json

        vids = self._make_season(tmp_path / "raw", 6)
        idx = tmp_path / "idx"
        idx.mkdir()
        # E01 已有完整成对索引 → SKIP
        (idx / "故障番_S01E01.npy").write_bytes(b"n")
        (idx / "故障番_S01E01.json").write_text("{}", encoding="utf-8")

        src_json = tmp_path / "sources.json"
        monkeypatch.setattr(ingest, "SOURCES", src_json)
        monkeypatch.setattr(
            ingest, "verify",
            lambda v, s: (False, ["  对齐窗偏离"]) if "[02]" in v.name else (True, []),
        )

        def flaky_build(sub, anime, season, ep, index_dir):
            if ep == 4:
                raise SystemExit("FAIL E04 字幕为空")
            return ep * 100

        monkeypatch.setattr(ingest, "build", flaky_build)
        monkeypatch.setattr(
            ingest, "intact",
            lambda v: (False, "空洞截断") if "[05]" in v.name else (True, "ok"),
        )
        monkeypatch.setattr(
            ingest, "probe_video",
            lambda v: {"duration": 100.0, "fps": "24/1", "frame": 1 / 24, "width": 1920, "height": 1080},
        )

        rows, bad = ingest._phase0_run(vids, "故障番", 1, index_dir=idx, workers=4)
        assert bad == 3
        assert [(st, tag) for st, tag, _ in rows] == [
            ("SKIP", "S01E01"),
            ("FAIL", "S01E02"),
            ("OK", "S01E03"),
            ("FAIL", "S01E04"),
            ("FAIL", "S01E05"),
            ("OK", "S01E06"),
        ]
        db = _json.loads(src_json.read_text(encoding="utf-8"))
        assert list(db["故障番"].keys()) == ["S01E03", "S01E06"]

    def test_asr_sem限制Whisper推理最大并发度为1且不阻塞非ASR路径(self, tmp_path, monkeypatch):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        import time

        active = 0
        max_active = 0
        done = 0
        lock = threading.Lock()

        class _StubWhisper:
            def transcribe(self, path, **kwargs):
                nonlocal active, max_active, done
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.03)
                with lock:
                    active -= 1
                    done += 1
                return {"text": "ok", "segments": [{"end": 1.0, "text": "ok"}]}

        stub = _StubWhisper()
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(ingest._hear, tmp_path / f"c{i}.wav", stub, "ja") for i in range(4)]
            assert [f.result() for f in futs] == ["ok"] * 4
        assert done == 4
        assert max_active == 1

        # 同样校验 transcribe() 入口受 asr_sem 串行化
        import pipeline.asr as _asr
        t_active = 0
        t_max = 0

        def fake_asr_run(video, dest, language="zh", audio_stream=None):
            nonlocal t_active, t_max
            with lock:
                t_active += 1
                t_max = max(t_max, t_active)
            time.sleep(0.025)
            with lock:
                t_active -= 1
            return dest

        monkeypatch.setattr(_asr, "run", fake_asr_run)
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = [
                pool.submit(ingest.transcribe, tmp_path / f"v{i}.mkv", tmp_path / f"o{i}.srt")
                for i in range(3)
            ]
            for f in futs:
                f.result()
        assert t_max == 1

    def test_phase0_workers参数校验与CLI透传(self, tmp_path, monkeypatch):
        v = _mk(tmp_path, "[01].mkv")
        with pytest.raises(SystemExit, match="workers"):
            ingest.phase0([v], "春物", 1, index_dir=tmp_path / "idx", workers=0)
        with pytest.raises(SystemExit, match="workers"):
            ingest.phase0([v], "春物", 1, index_dir=tmp_path / "idx", workers=True)

        seen: list[int] = []
        monkeypatch.setattr(ingest.paths, "require_data", lambda: None)
        monkeypatch.setattr(
            ingest, "phase0",
            lambda *a, **kw: seen.append(kw["workers"]) or 0,
        )
        monkeypatch.setattr(
            sys, "argv",
            ["ingest", "phase0", str(v), "--anime", "春物", "--season", "1", "--workers", "1"],
        )
        with pytest.raises(SystemExit) as exc:
            ingest.main()
        assert exc.value.code == 0 and seen == [1]

    def test_workers超大值夹紧至安全上限且实际并发不超上限(self, tmp_path, monkeypatch, capsys):
        import threading
        import time

        assert ingest.resolve_ingest_workers(99) == ingest.INGEST_MAX_WORKERS
        assert ingest.resolve_ingest_workers(ingest.INGEST_MAX_WORKERS) == ingest.INGEST_MAX_WORKERS

        vids = self._make_season(tmp_path / "raw", 12)
        src_json = tmp_path / "sources.json"
        monkeypatch.setattr(ingest, "SOURCES", src_json)
        monkeypatch.setattr(ingest, "verify", lambda v, s: (True, []))
        monkeypatch.setattr(ingest, "intact", lambda v: (True, "ok"))
        monkeypatch.setattr(
            ingest, "probe_video",
            lambda v: {"duration": 100.0, "fps": "24/1", "frame": 1 / 24, "width": 1920, "height": 1080},
        )
        lock = threading.Lock()
        active = 0
        max_active = 0

        def slow_build(sub, anime, season, ep, index_dir):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.03)
                return ep
            finally:
                with lock:
                    active -= 1

        monkeypatch.setattr(ingest, "build", slow_build)
        rows, bad = ingest._phase0_run(vids, "长番", 1, index_dir=tmp_path / "idx", workers=99)
        assert bad == 0 and len(rows) == 12
        assert max_active <= ingest.INGEST_MAX_WORKERS
        assert "超出安全上限" in capsys.readouterr().out

    def test_KeyboardInterrupt取消排队任务且不在index留下孤儿文件(self, tmp_path, monkeypatch):
        from concurrent.futures import ThreadPoolExecutor as _RealPool
        import threading
        import time

        vids = self._make_season(tmp_path / "raw", 8)
        idx_dir = tmp_path / "idx"
        idx_dir.mkdir()
        src_json = tmp_path / "sources.json"
        monkeypatch.setattr(ingest, "SOURCES", src_json)
        monkeypatch.setattr(ingest, "verify", lambda v, s: (True, []))
        monkeypatch.setattr(ingest, "intact", lambda v: (True, "ok"))
        monkeypatch.setattr(
            ingest, "probe_video",
            lambda v: {"duration": 100.0, "fps": "24/1", "frame": 1 / 24, "width": 1920, "height": 1080},
        )

        lock = threading.Lock()
        dispatched = 0
        built_eps: list[int] = []

        class _CountingPool(_RealPool):
            def submit(self, fn, /, *args, **kwargs):
                def _wrapped(*a, **kw):
                    nonlocal dispatched
                    with lock:
                        dispatched += 1
                    return fn(*a, **kw)
                return super().submit(_wrapped, *args, **kwargs)

        # 第 1 集立刻完成触发主线程中断，其余集在 verify 阶段耗时；
        # 既验证 cancel_futures=True 取消排队任务，又验证 cancel_event 阻止在飞任务进入 build 落孤儿索引。
        def slow_verify(v, s):
            if "[01]" not in v.name:
                time.sleep(0.15)
            return True, []

        def tracked_build(sub, anime, season, ep, index_dir):
            with lock:
                built_eps.append(ep)
            (index_dir / f"{anime}_S01E{ep:02d}.json").write_text("{}", encoding="utf-8")
            (index_dir / f"{anime}_S01E{ep:02d}.npy").write_bytes(b"x")
            return 10

        real_commit = ingest._commit_source_entry
        committed = 0

        def interrupt_on_first(*a, **kw):
            nonlocal committed
            committed += 1
            res = real_commit(*a, **kw)
            if committed == 1:
                raise KeyboardInterrupt("user ctrl-c")
            return res

        monkeypatch.setattr(ingest, "ThreadPoolExecutor", _CountingPool)
        monkeypatch.setattr(ingest, "verify", slow_verify)
        monkeypatch.setattr(ingest, "build", tracked_build)
        monkeypatch.setattr(ingest, "_commit_source_entry", interrupt_on_first)

        with pytest.raises(KeyboardInterrupt):
            ingest._phase0_run(vids, "中断番", 1, index_dir=idx_dir, workers=2)

        # cancel_futures=True 必须阻止排队中的后续集启动；若退回 cancel_futures=False 则 8 集全启动
        assert dispatched < 8
        # 已取消与未入 build 的在飞集都不应在 index/ 留下孤儿文件
        assert built_eps == [1]
        assert sorted(p.name for p in idx_dir.glob("*.json")) == ["中断番_S01E01.json"]

    def test_并发模式下reindex与force与workers1语义完全一致(self, tmp_path, monkeypatch):
        import json as _json
        import time

        vids = self._make_season(tmp_path / "raw", 4)
        monkeypatch.setattr(ingest, "intact", lambda v: (True, "ok"))
        monkeypatch.setattr(
            ingest, "probe_video",
            lambda v: {"duration": 100.0, "fps": "24/1", "frame": 1 / 24, "width": 1920, "height": 1080},
        )
        verified: list[str] = []

        def fake_verify(v, s):
            time.sleep(0.01)
            verified.append(v.name)
            return True, []

        monkeypatch.setattr(ingest, "verify", fake_verify)
        monkeypatch.setattr(ingest, "build", lambda sub, a, s, e, idx: e * 10)

        # 先建两份等价基线 sources.json
        src1 = tmp_path / "s1.json"
        src4 = tmp_path / "s4.json"
        monkeypatch.setattr(ingest, "SOURCES", src1)
        assert ingest.phase0(vids, "等价番", 1, index_dir=tmp_path / "idx1", workers=1) == 0
        src4.write_text(src1.read_text(encoding="utf-8"), encoding="utf-8")

        # 修改第 2 集字幕，触发单集指纹失效；其余 3 集指纹不变
        (tmp_path / "raw" / "Show [02].Chs&Jap.ass").write_text("[Script Info]\n; updated ep2\n", encoding="utf-8")

        # 1. --reindex：workers=1 vs workers=4
        verified.clear()
        monkeypatch.setattr(ingest, "SOURCES", src1)
        rows_r1, bad_r1 = ingest._phase0_run(vids, "等价番", 1, index_dir=tmp_path / "idx1", reindex=True, workers=1)
        ver_r1 = sorted(verified)

        verified.clear()
        monkeypatch.setattr(ingest, "SOURCES", src4)
        rows_r4, bad_r4 = ingest._phase0_run(vids, "等价番", 1, index_dir=tmp_path / "idx4", reindex=True, workers=4)
        ver_r4 = sorted(verified)

        assert bad_r1 == 0 and bad_r4 == 0
        assert ver_r1 == ver_r4 == ["Show [02].mkv"]
        assert rows_r4 == rows_r1
        assert src4.read_text(encoding="utf-8") == src1.read_text(encoding="utf-8")

        # 2. --force：workers=1 vs workers=4
        verified.clear()
        monkeypatch.setattr(ingest, "SOURCES", src1)
        rows_f1, bad_f1 = ingest._phase0_run(vids, "等价番", 1, index_dir=tmp_path / "idx1", force=True, workers=1)
        ver_f1 = sorted(verified)

        verified.clear()
        monkeypatch.setattr(ingest, "SOURCES", src4)
        rows_f4, bad_f4 = ingest._phase0_run(vids, "等价番", 1, index_dir=tmp_path / "idx4", force=True, workers=4)
        ver_f4 = sorted(verified)

        assert bad_f1 == 0 and bad_f4 == 0
        assert ver_f1 == ver_f4 == [v.name for v in sorted(vids)]
        assert rows_f4 == rows_f1
        assert _json.loads(src4.read_text(encoding="utf-8")) == _json.loads(src1.read_text(encoding="utf-8"))
        assert src4.read_text(encoding="utf-8") == src1.read_text(encoding="utf-8")




