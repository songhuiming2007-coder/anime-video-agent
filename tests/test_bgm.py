"""cue 分轨：时间码换算、instrumental 识别、轨边界、编码。

这个模块存在的理由本身就是个坑：原声碟是拆好轨的，OP/ED 单曲碟却是**整轨镜像 + cue**，
一张碟只有一个 flac。按 flac 文件数扫曲库，六张单曲碟只显示为六个文件，
整档 OP/ED 被漏掉——而每张碟都带 instrumental 轨。
"""

import sys

import pytest

from pipeline import bgm


CUE = """REM DATE 2015
PERFORMER "やなぎなぎ"
TITLE "春擬き"
FILE "disc.flac" WAVE
  TRACK 01 AUDIO
    TITLE "春擬き"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "鱗翅目標本"
    INDEX 01 04:30:39
  TRACK 03 AUDIO
    TITLE "春擬き -instrumental-"
    INDEX 00 08:16:03
    INDEX 01 08:20:03
  TRACK 04 AUDIO
    TITLE "鱗翅目標本 -instrumental-"
    INDEX 01 12:49:54
"""


@pytest.fixture
def cue(tmp_path):
    (tmp_path / "disc.flac").write_bytes(b"not really flac")
    p = tmp_path / "disc.cue"
    p.write_text(CUE, encoding="utf-8")
    return p


class TestParseCue:
    def test_轨数与曲名(self, cue):
        _, tracks = bgm.parse_cue(cue)
        assert [t.no for t in tracks] == [1, 2, 3, 4]
        assert tracks[2].title == "春擬き -instrumental-"

    def test_时间码按_CD_帧换算(self, cue):
        # MM:SS:FF，FF 是 CD 帧，一秒 75 帧（红皮书标准，不是视频帧率）。
        # 04:30:39 = 4*60 + 30 + 39/75 = 270.52
        _, tracks = bgm.parse_cue(cue)
        assert tracks[1].start == pytest.approx(270.52)

    def test_轨的终点取下一轨的前导起点(self, cue):
        # 用 INDEX 00 而不是 INDEX 01，是为了把下一首的引子切干净——
        # 否则结尾会带进半秒别的曲子。
        # 轨 2 终点 = 轨 3 的 INDEX 00 = 08:16:03 = 496.04
        _, tracks = bgm.parse_cue(cue)
        assert tracks[1].end == pytest.approx(496.04)

    def test_没有前导时退到下一轨起点(self, cue):
        # 轨 3 的下一轨没有 INDEX 00，终点取 INDEX 01 = 12:49:54 = 769.72
        _, tracks = bgm.parse_cue(cue)
        assert tracks[2].end == pytest.approx(769.72)

    def test_末轨到碟尾(self, cue):
        _, tracks = bgm.parse_cue(cue)
        assert tracks[-1].end is None
        assert tracks[-1].duration is None

    def test_碟标题不会被当成轨名(self, cue):
        # TITLE "春擬き" 在 TRACK 之前出现过一次，那条是碟标题不是轨名
        _, tracks = bgm.parse_cue(cue)
        assert tracks[0].title == "春擬き"      # 轨 1 恰好同名，但来自 TRACK 之后那行
        assert len(tracks) == 4                 # 没有因为碟标题多出一轨

    def test_音频文件不存在就报错(self, tmp_path):
        p = tmp_path / "x.cue"
        p.write_text(CUE, encoding="utf-8")     # 没建 disc.flac
        with pytest.raises(SystemExit):
            bgm.parse_cue(p)

    def test_shift_jis_编码也能读(self, tmp_path):
        (tmp_path / "disc.flac").write_bytes(b"x")
        p = tmp_path / "sj.cue"
        p.write_bytes(CUE.encode("cp932"))
        _, tracks = bgm.parse_cue(p)
        assert tracks[2].title == "春擬き -instrumental-"


class TestInstrumental:
    def test_六种写法都认(self):
        # 六张碟六种写法，没有统一标准。所以按关键词认，不按标点认。
        for title in ("春擬き -instrumental-", "エブリデイワールド （Instrumental）",
                      "ユキトキ <Instrumental>", "芽ぐみの雨 [Instrumental]",
                      "Hello Alone (Instrumental)", "某曲 カラオケ"):
            assert bgm.Track(1, title, 0.0).instrumental, title

    def test_人声版不算(self):
        for title in ("春擬き", "エブリデイワールド", "ユキトキ"):
            assert not bgm.Track(1, title, 0.0).instrumental


class TestEpisodeChoice:
    def test_读到字段(self, tmp_path):
        (tmp_path / "01-topic.md").write_text(
            "番: 东京喰种\nBGM正文: Grau\nBGM结尾: Schöpfer\n", encoding="utf-8")
        assert bgm.episode_choice(tmp_path, "正文") == "Grau"
        assert bgm.episode_choice(tmp_path, "结尾") == "Schöpfer"

    def test_字段没填返回None(self, tmp_path):
        (tmp_path / "01-topic.md").write_text("番: 东京喰种\n", encoding="utf-8")
        assert bgm.episode_choice(tmp_path, "正文") is None

    def test_文件不存在返回None(self, tmp_path):
        assert bgm.episode_choice(tmp_path, "正文") is None

    def test_允许后补不要求首次写入就有(self, tmp_path):
        # 01-topic.md 选题阶段就建了，BGM 要等听完配音才填——
        # 这里模拟"先建文件不带BGM字段，后来才追加"这个真实时序。
        p = tmp_path / "01-topic.md"
        p.write_text("番: 东京喰种\n", encoding="utf-8")
        assert bgm.episode_choice(tmp_path, "正文") is None
        p.write_text(p.read_text(encoding="utf-8") + "BGM正文: Grau\n", encoding="utf-8")
        assert bgm.episode_choice(tmp_path, "正文") == "Grau"


class TestResolveOverride:
    """override 优先于 use；没给 override 才退回 use（2026-08-08 每期现选改动）。"""

    FAKE_TABLE = {
        "use": {"正文": "曲A"},
        "tracks": {
            "曲A": {"path": "data/library/bgm/x/曲A.flac", "lufs": -15.0},
            "曲B": {"path": "data/library/bgm/x/曲B.flac", "lufs": -12.0},
        },
    }

    def test_没给override退回use(self, monkeypatch, tmp_path):
        monkeypatch.setattr(bgm, "load", lambda anime: self.FAKE_TABLE)
        monkeypatch.setattr(bgm.paths, "ROOT", tmp_path)
        (tmp_path / "data/library/bgm/x").mkdir(parents=True)
        (tmp_path / "data/library/bgm/x/曲A.flac").write_bytes(b"x")
        got = bgm.resolve("x", "正文")
        assert got["name"] == "曲A"
        assert got["path"] == tmp_path / "data/library/bgm/x/曲A.flac", "返回绝对路径，不依赖调用方 cwd"

    def test_给了override就不看use(self, monkeypatch, tmp_path):
        monkeypatch.setattr(bgm, "load", lambda anime: self.FAKE_TABLE)
        monkeypatch.setattr(bgm.paths, "ROOT", tmp_path)
        (tmp_path / "data/library/bgm/x").mkdir(parents=True)
        (tmp_path / "data/library/bgm/x/曲B.flac").write_bytes(b"x")
        got = bgm.resolve("x", "正文", override="曲B")
        assert got["name"] == "曲B"

    def test_override指到曲库里没有的名字要报错(self, monkeypatch, tmp_path):
        monkeypatch.setattr(bgm, "load", lambda anime: self.FAKE_TABLE)
        with pytest.raises(SystemExit, match="01-topic.md 的 BGM正文 字段"):
            bgm.resolve("x", "正文", override="不存在的曲")

    def test_写成带曲序的文件名时报错指出表里的键(self, monkeypatch):
        """2026-10-11 伪恋期：01-topic.md 写「09. 恋人」，表里键是「恋人」；agent 以为没登记去重登。"""
        table = {"tracks": {"恋人": {"path": "data/library/bgm/x/09. 恋人.flac", "lufs": -12.0}}}
        monkeypatch.setattr(bgm, "load", lambda anime: table)
        with pytest.raises(SystemExit, match="表里有「恋人」.*不用重新登记"):
            bgm.resolve("x", "正文", override="09. 恋人")
        with pytest.raises(SystemExit) as e:   # 真没有的曲名不给假提示
            bgm.resolve("x", "正文", override="10. 不存在")
        assert "表里有" not in str(e.value)

    def test_use指到曲库里没有的名字报错信息不同(self, monkeypatch, tmp_path):
        bad_table = {"use": {"正文": "不存在的曲"}, "tracks": {}}
        monkeypatch.setattr(bgm, "load", lambda anime: bad_table)
        with pytest.raises(SystemExit, match="config/bgm.json 的 x.use.正文"):
            bgm.resolve("x", "正文")

    def test_两者都没给返回None(self, monkeypatch):
        monkeypatch.setattr(bgm, "load", lambda anime: {"use": {}, "tracks": {}})
        assert bgm.resolve("x", "正文") is None


class TestSafeName:
    def test_保留日文假名汉字(self):
        # 不做罗马字转写——文件名要能跟曲目表和笔记里的名字对上，
        # 转写之后人对不上号，改配置就得来回猜。
        assert bgm._safe("春擬き -instrumental-") == "春擬き -instrumental-"

    def test_清掉路径分隔符(self):
        assert "/" not in bgm._safe("a/b")
        assert ":" not in bgm._safe("a:b")

    def test_压缩连续空白(self):
        assert bgm._safe("  a   b  ") == "a b"


class TestCleanTrackTitle:
    def test_常见前缀清洗(self):
        assert bgm.clean_track_title("01. 回想") == "回想"
        assert bgm.clean_track_title("04.恋人") == "恋人"
        assert bgm.clean_track_title("05 - 战斗") == "战斗"
        assert bgm.clean_track_title("12、日常") == "日常"
        assert bgm.clean_track_title("03_日常風景") == "日常風景"

    def test_无序号前缀保留原样(self):
        assert bgm.clean_track_title("K&A 初訪問") == "K&A 初訪問"
        assert bgm.clean_track_title("春擬き -instrumental-") == "春擬き -instrumental-"


class TestInferSlot:
    def test_含关键词识别为结尾(self):
        assert bgm.infer_slot("Heart Pattern -instrumental-") == "结尾"
        assert bgm.infer_slot("芽ぐみの雨 [Instrumental]") == "结尾"
        assert bgm.infer_slot("某曲 (Off Vocal)") == "结尾"
        assert bgm.infer_slot("某曲 カラオケ") == "结尾"
        assert bgm.infer_slot("某曲 inst.") == "结尾"

    def test_普通曲名识别为正文(self):
        assert bgm.infer_slot("04. 回想") == "正文"
        assert bgm.infer_slot("繋ぎとめた世界") == "正文"


class TestInferVocal:
    """D113：register 曾把每首都写成 vocal=false，带人声的也一样。"""

    def test_曲名带伴奏关键词记false_登记人说有人声也不改(self):
        assert bgm.infer_vocal("#Love (Instrumental)", given=True) is False
        assert bgm.infer_vocal("某曲 (Off Vocal)") is False

    def test_登记人给的值照写(self):
        assert bgm.infer_vocal("#Love (feat. Ann & Gaku)", given=True) is True
        assert bgm.infer_vocal("回想", given=False) is False

    def test_都没有记未知不编false(self):
        assert bgm.infer_vocal("ワールドイズマイン") is None

    @pytest.mark.parametrize("argv, want", [
        (["--vocal", "yes"], True), (["--vocal", "no"], False), ([], None)])
    def test_命令行vocal传到register(self, monkeypatch, tmp_path, argv, want):
        got = {}
        (tmp_path / "library").mkdir()
        monkeypatch.setattr(bgm.paths, "DATA", tmp_path)
        monkeypatch.setattr(bgm, "register", lambda files, **kw: got.update(kw))
        monkeypatch.setattr(sys, "argv", ["bgm", "register", "a.flac", "--anime", "番", *argv])
        bgm.main()
        assert got["vocal"] is want


class TestRegister:
    def test_外置盘绝对路径折回data相对路径(self, monkeypatch, tmp_path):
        """data 是指向外置盘的符号链接时，传入卷上的绝对路径也必须登记成 data/…（2026-10-11 伪恋期实录）。"""
        import json
        repo, ext = tmp_path / "repo", tmp_path / "Volumes" / "T7" / "anime-video-data"
        (repo / "config").mkdir(parents=True)
        (repo / "config" / "bgm.json").write_text("{}", encoding="utf-8")
        song = ext / "library/bgm/伪恋/09. 恋人.flac"
        song.parent.mkdir(parents=True)
        song.write_bytes(b"x")
        (repo / "data").symlink_to(ext)
        monkeypatch.setattr(bgm.paths, "CONFIG", repo / "config")
        monkeypatch.setattr(bgm.paths, "ROOT", repo)
        monkeypatch.setattr(bgm, "measure", lambda p: {"duration": 94.9, "lufs": -9.46, "onset": 0.1})
        assert bgm.register([song], anime="伪恋") == 1
        rec = json.loads((repo / "config" / "bgm.json").read_text(encoding="utf-8"))["伪恋"]["tracks"]["恋人"]
        assert rec["path"] == "data/library/bgm/伪恋/09. 恋人.flac"
        assert (repo / rec["path"]).exists(), "登记的相对路径要能从仓库根解析回文件"

    def test_批量登记与增量合并(self, monkeypatch, tmp_path):
        import json
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        bgm_json = config_dir / "bgm.json"
        bgm_json.write_text(json.dumps({
            "测试番": {
                "_note": "原有说明",
                "tracks": {
                    "旧曲": {"path": "data/library/bgm/测试番/01. 旧曲.flac", "dur": 100.0, "lufs": -14.0}
                }
            }
        }, ensure_ascii=False), encoding="utf-8")

        monkeypatch.setattr(bgm.paths, "CONFIG", config_dir)
        monkeypatch.setattr(bgm.paths, "ROOT", tmp_path)

        # 创建两首假音频文件
        audio_dir = tmp_path / "data/library/bgm/测试番"
        audio_dir.mkdir(parents=True)
        f1 = audio_dir / "02. 新曲A.flac"
        f2 = audio_dir / "03. 主题曲 -instrumental-.flac"
        f1.write_bytes(b"dummy")
        f2.write_bytes(b"dummy")

        # mock measure
        monkeypatch.setattr(bgm, "measure", lambda p: {
            "duration": 120.5,
            "lufs": -15.345,
            "onset": 1.234,
            "vocal": None if "instrumental" in p.stem.lower() else "?"
        })

        # 1. 增量登记
        count = bgm.register([f1, f2], anime="测试番")
        assert count == 2

        db = json.loads(bgm_json.read_text(encoding="utf-8"))
        tracks = db["测试番"]["tracks"]
        assert "旧曲" in tracks  # 原有曲目得到保留
        assert "新曲A" in tracks
        assert "主题曲 -instrumental-" in tracks
        assert tracks["新曲A"]["slot"] == "正文"
        assert tracks["新曲A"]["dur"] == 120.5
        assert tracks["新曲A"]["lufs"] == -15.35
        assert tracks["主题曲 -instrumental-"]["slot"] == "结尾"
        assert tracks["新曲A"]["vocal"] is None                 # 没给 --vocal：未知
        assert tracks["主题曲 -instrumental-"]["vocal"] is False

        count = bgm.register([f1], anime="测试番", vocal=True)
        assert json.loads(bgm_json.read_text(encoding="utf-8"))["测试番"]["tracks"]["新曲A"]["vocal"] is True

        # 2. 覆盖登记
        count = bgm.register([f1], anime="测试番", note="全新备注", overwrite=True)
        assert count == 1
        db = json.loads(bgm_json.read_text(encoding="utf-8"))
        assert db["测试番"]["_note"] == "全新备注"
        assert "旧曲" not in db["测试番"]["tracks"]
        assert len(db["测试番"]["tracks"]) == 1



def _astats(rows: list[tuple[float, str]]) -> str:
    """按 ffmpeg ametadata=print 的真实格式拼输出：每帧一行时间戳 + 一行 RMS。"""
    return "".join(f"frame:{i}    pts:{int(t * 44100)}       pts_time:{t}\n"
                   f"lavfi.astats.Overall.RMS_level={v}\n"
                   for i, (t, v) in enumerate(rows))


class TestOnset:
    def test_取首个超门帧的时间戳而不是行号乘窗长(self):
        # 2026-10-17 恋は戦争 实测：第 206 帧（AAC 每帧 1024 样本，44.1k）首次超 -30 dB。
        # 旧算法 206 × 12 × 1024 / 44100 = 57.4s，真实是 4.78s
        step = 1024 / 44100
        rows = [(round(i * step, 6), "-inf") for i in range(206)] + [(round(206 * step, 6), "-29.23")]
        assert bgm.onset_from_astats(_astats(rows)) == pytest.approx(4.783, abs=0.001)

    def test_帧长不是1024也对(self):
        # flac 解出来常见每帧 4096 样本：第 3 帧在 0.279s
        step = 4096 / 44100
        rows = [(round(i * step, 6), v) for i, v in enumerate(["-inf", "-60.1", "-45", "-12.5"])]
        assert bgm.onset_from_astats(_astats(rows)) == pytest.approx(0.279, abs=0.001)

    def test_全程静音返回None(self):
        assert bgm.onset_from_astats(_astats([(0.0, "-inf"), (0.1, "-80.2")])) is None

    def test_解析不了的值跳过(self):
        assert bgm.onset_from_astats(_astats([(0.0, "nan?"), (0.5, "-10")])) == 0.5


class TestParseLoudnormLufs:
    def test_前后夹杂花括号日志仍准确提取响度(self):
        stderr = (
            "[info] comment: {title: 'demo'}\n"
            "[Parsed_loudnorm_0 @ 0xabc] {\n"
            '  "input_i" : "-14.82",\n'
            '  "input_tp" : "-1.20",\n'
            '  "input_lra" : "5.40",\n'
            '  "input_thresh" : "-25.10",\n'
            '  "target_offset" : "-0.18"\n'
            "}\n"
            "[info] trailing summary {frames: 1200}\n"
        )
        assert bgm._parse_loudnorm_lufs(stderr) == pytest.approx(-14.82)

    def test_非法或缺失loudnorm输出返回None(self):
        assert bgm._parse_loudnorm_lufs("") is None
        assert bgm._parse_loudnorm_lufs("[info] {not json}\n") is None
        assert bgm._parse_loudnorm_lufs('{"input_i": "-inf", "input_tp": "-inf", "input_lra": "0", "input_thresh": "-70"}') == float("-inf")
        assert bgm._parse_loudnorm_lufs('{"input_i": "bad", "input_tp": "-1", "input_lra": "5", "input_thresh": "-20"}') is None
