"""`acquire.py` 的纯函数层。

**观测值全部真跑出来过**（测试标准 2026-08-16 的观测值注入例外）：下面每个尺寸/时长/音轨
组合都能追到 T7 上一份真文件，不是编造「模型会怎么答」。跑这些测试不碰片源与外置盘，
只喂数字给纯函数——所以 clone 下来就能跑。

真观测值出处（2026-09-11 实测）：
- `SP01.mp4` 1920×1080 / 无音轨 / 359.4s / 184M 解复用通过
- `SP18.mp4` 1280×720 / aac 2ch / 7335.4s / 1707M 解复用通过
- `BK/Booklet 01.png` 5720×2837（短边 2837）
- `BK/Back C.png` 1582×2860（短边 1582，**差 18px 不过**）
- `01-借躯降生/08-cover.jpg` 2041×1357（短边 1357）
"""

from __future__ import annotations

import pytest

from pipeline import acquire as A
from pipeline import candidates as C

# ---------- 判据裁决 ----------


class TestCheckVideo:
    """视频四判据。每条的期望值都先在实现上跑过真文件再写进来。"""

    @staticmethod
    def _v(**kw):
        base = dict(kind="live", intact_ok=True, intact_detail="1707M 全片解复用通过",
                    width=1280, height=720, has_audio=True, audio_detail="有（aac 2ch）",
                    duration=7335.4, expected_dur=7200.0)
        return A.check_video(**{**base, **kw})

    def test_SP18_720p_带音轨_过(self):
        # SP18 是真文件：1280×720 正好压在地板上、aac 2ch、声明 7200s 实际 7335.4s（+1.9%）
        vs = self._v()
        assert A.overall(vs) == "PASS"
        res = next(v for v in vs if v.name == "分辨率")
        assert "needs_enhance" in res.note  # 720p 过地板，但低于 1080p 要标超分
        assert self._v(duration=7335.4, expected_dur=None)[3].level == "PASS"

    def test_池素材无音轨只报WARN不拒(self):
        # SP01（在库素材）实测无音轨。若按「必须有音轨」硬判，本池 17/18 全被拦（S3：
        # 拦了不该拦的）——池素材切片时统一 -an 丢音轨（01-assets 铁律一），不构成拒收理由。
        vs = self._v(kind="mv", width=1920, height=1080, has_audio=False,
                     audio_detail="无音轨", duration=359.4, expected_dur=None)
        aud = next(v for v in vs if v.name == "音轨")
        assert aud.level == "WARN"
        assert A.overall(vs) == "WARN"  # 不拒

    def test_访谈无音轨是硬拒(self):
        # 访谈的价值全在说话：没音轨就是死素材
        vs = self._v(kind="interview", has_audio=False, audio_detail="无音轨")
        assert next(v for v in vs if v.name == "音轨").level == "FAIL"
        assert A.overall(vs) == "FAIL"

    def test_低于720p地板是FAIL(self):
        vs = self._v(width=640, height=480)
        assert next(v for v in vs if v.name == "分辨率").level == "FAIL"
        assert A.overall(vs) == "FAIL"

    def test_时长偏差超阈值是WARN不是拒(self):
        # 真实场景：声明官方全场 7200s，下成 450.87s 的剪辑版（SP04 实测时长）→ -93.7%
        vs = self._v(duration=450.87, expected_dur=7200.0)
        d = next(v for v in vs if v.name == "时长偏差")
        assert d.level == "WARN"
        assert "剪辑版" in d.note
        assert A.overall(vs) == "WARN"

    def test_时长容差卡在5个点上(self):
        """两头夹住容差：+4.79% 过、+5.09% 不过。

        （用 SP18 实测 7335.4s 反推声明值：7000 与 6980。）
        **只测「差很多要 WARN」是捉不住 bug 的**——变异检验实测：把容差从 5% 放大到 50%，
        那一版测试照样全绿。容差本身也得有上下夹。
        """
        def lv(exp):
            return next(v for v in self._v(duration=7335.4, expected_dur=exp)
                        if v.name == "时长偏差").level
        assert lv(7000.0) == "PASS"   # +4.79%
        assert lv(6980.0) == "WARN"   # +5.09%

    def test_没声明预期时长就不判(self):
        # S4：拿不到能证伪的信息不定罪，「我不知道」不是「不合格」
        d = self._v(expected_dur=None)[3]
        assert d.level == "PASS" and "跳过不判" in d.note

    def test_完整性不过直接FAIL(self):
        vs = self._v(intact_ok=False, intact_detail="只处理到 900/7335s：moov atom not found")
        assert next(v for v in vs if v.name == "完整性").level == "FAIL"
        assert A.overall(vs) == "FAIL"

    def test_读不出时长时跳过时长判据(self):
        # 容器烂到 ffprobe 读不出 format duration：别抛异常，按 S4 跳过
        d = self._v(duration=None, expected_dur=7200.0)[3]
        assert d.level == "PASS" and "拿不到能证伪" in d.note


class TestCheckImage:
    """图片两判据。scan 是图片不是视频，别拿音轨判据去量它。"""

    def test_真扫图短边2837过(self):
        # BK/Booklet 01.png 实测 5720×2837
        vs = A.check_image(decoded=True, decode_detail="解出 PNG RGB",
                           width=5720, height=2837)
        assert A.overall(vs) == "PASS"

    def test_竖版booklet缩进安全框_不放大就过(self):
        # BK/Back C.png 实测 1582×2860：旧判据「短边 ≥1600」差 18px 拒；实际缩进 902px 高的安全框，
        # 峰值 0.36 倍，是缩小（D123：判据要量真实产物）
        vs = A.check_image(decoded=True, decode_detail="解出 PNG RGB", width=1582, height=2860)
        assert next(v for v in vs if v.name == "峰值放大").level == "PASS"
        assert A.overall(vs) == "PASS"

    def test_宽幅截图裁到证据区域也过(self):
        # 2026-10-19 卷二：3328×1646 整视口截图，裁到证据区域后的尺寸
        assert A.overall(A.check_image(decoded=True, decode_detail="解出 PNG RGB",
                                       width=2400, height=900)) == "PASS"

    def test_1080p横图铺满再缓推_峰值115倍不过(self):
        vs = A.check_image(decoded=True, decode_detail="解出 PNG RGB", width=1920, height=1080)
        v = next(v for v in vs if v.name == "峰值放大")
        assert v.level == "FAIL" and "1.15" in v.value and "2208×1242" in v.note

    def test_16比9恰好不放大的边界(self):
        assert A.still_peak_magnify((2208, 1242)) == pytest.approx(1.0, abs=0.001)
        assert A.overall(A.check_image(decoded=True, decode_detail="x", width=2209, height=1243)) == "PASS"

    def test_铺满按盖住整个画面的那一边算(self):
        # 2257×1220 宽高比 1.85，仍在铺满区间：要放大到高 1080 才盖满（0.885 倍），宽那边只需 0.851
        assert A.still_fills((2257, 1220))
        assert A.overall(A.check_image(decoded=True, decode_detail="x", width=2257, height=1220)) == "FAIL"

    def test_小图缩进安全框要放大就不过(self):
        # 2.4:1 走安全框：1200 宽放进 1604 宽要放大 1.34 倍，再推 1.15
        assert A.overall(A.check_image(decoded=True, decode_detail="x", width=1200, height=500)) == "FAIL"

    def test_峰值算式与still_argv同一套几何(self):
        assert A.still_fills((1920, 1080)) and not A.still_fills((1582, 2860))
        assert A.still_peak_magnify((1582, 2860)) == pytest.approx(A.STILL_SAFE_H / 2860 * A.STILL_ZOOM_END)
        assert A.still_peak_magnify((3840, 2160)) == pytest.approx(0.5 * A.STILL_ZOOM_END)

    def test_解不开就FAIL(self):
        vs = A.check_image(decoded=False, decode_detail="OSError: truncated",
                           width=0, height=0)
        assert A.overall(vs) == "FAIL"

    def test_网页截图与画册扫图区分_整页竖条和过宽大图只拦screenshot(self):
        # 1582×2860 画册竖图（is_screenshot=False）照旧 PASS；网页截图（is_screenshot=True）按局部构图判 FAIL
        assert A.overall(A.check_image(decoded=True, decode_detail="x", width=1582, height=2860, is_screenshot=False)) == "PASS"
        tall = A.check_image(decoded=True, decode_detail="x", width=1360, height=8000, is_screenshot=True)
        assert next(v for v in tall if v.name == "局部构图").level == "FAIL"
        assert A.overall(tall) == "FAIL"
        # 过宽过高的整屏区域：进 1080p 安全框缩小到 0.25× < 0.30× → FAIL
        oversized = A.check_image(decoded=True, decode_detail="x", width=4000, height=3600, is_screenshot=True)
        assert next(v for v in oversized if v.name == "局部构图").level == "FAIL"
        # 窄栏 scale=4 局部问答框（2200×2480，H/W=1.13≤1.35，缩放 0.36×≥0.30×）→ PASS
        narrow_ok = A.check_image(decoded=True, decode_detail="x", width=2200, height=2480, is_screenshot=True)
        assert A.overall(narrow_ok) == "PASS"


def test_cmd_gate与cmd_to_patch拦下台账里整页长竖条screenshot(tmp_path, monkeypatch):
    from PIL import Image
    from pipeline import candidates, paths

    data = tmp_path / "data"
    inc = data / "library" / "incoming"
    ep = data / "episodes" / "01-ep"
    inc.mkdir(parents=True)
    ep.mkdir(parents=True)
    shot = inc / "shot-fullpage.png"
    Image.new("RGB", (1360, 8000), "white").save(shot, "PNG")
    monkeypatch.setattr(paths, "DATA", data)
    monkeypatch.setattr(paths, "ROOT", tmp_path)
    candidates.ledger_save([{"url": "https://example.com/", "title": "t", "type": "scan", "source": "screenshot",
                             "candidate": None, "file": str(shot), "as": None, "why": "x"}])
    assert A.cmd_gate(shot) == 1
    with pytest.raises(SystemExit, match="网页截图未过门禁"):
        A.cmd_to_patch(shot, ep)
    assert shot.is_file() and not (ep / "patch_assets" / shot.name).exists()


class TestOverall:
    def test_只有WARN时整批不能报PASS(self):
        # 自己跑出来的 bug：首版 worst 只在 FAIL 时更新，一批全 WARN 会打出「整批结论：PASS」，
        # 于是没人去看那一行 WARN。
        vs = [A.Verdict("音轨", "无音轨", "可选", "WARN")]
        assert A.overall(vs) == "WARN"

    def test_全过才是PASS(self):
        assert A.overall([A.Verdict("a", "1", "2", "PASS")]) == "PASS"

    def test_FAIL压过WARN(self):
        vs = [A.Verdict("a", "1", "2", "WARN"), A.Verdict("b", "1", "2", "FAIL")]
        assert A.overall(vs) == "FAIL"


# ---------- candidates.json ----------


GOOD = """[
 {"title": "EGOIST LIVE 2023 横滨终场 全场", "url": "https://example.com/full.mp4",
  "type": "live", "source": "yt-dlp/B站", "expected_dur": 7200, "why": "终场全场"},
 {"title": "chelly reche 访谈", "url": "https://example.com/interview",
  "type": "interview", "source": "YouTube", "expected_dur": null, "why": "第一次用真名说话"}
]"""


class TestLoadCandidates:
    def test_合法清单原样返回(self):
        assert len(A.load_candidates(GOOD)) == 2

    def test_坏条目点名行号且一次报全(self):
        # 三处错一起报、每处带行号：这份文件是 agent 写的，只说「第 2 条错了」等于让人自己数
        raw = """[
 {"title": "缺 why", "url": "https://example.com/a.mp4", "type": "mv", "source": "x"},
 {"title": "坏类型", "url": "https://example.com/b.mp4", "type": "podcast", "source": "x", "why": "y"},
 {"title": "坏 url", "url": "magnet:?xt=urn:btih:dead", "type": "live", "source": "x", "why": "y"}
]"""
        with pytest.raises(SystemExit) as e:
            A.load_candidates(raw)
        msg = str(e.value)
        assert "第 2 行" in msg and "缺字段 why" in msg
        assert "第 3 行" in msg and "podcast" in msg
        assert "第 4 行" in msg and "magnet" in msg

    def test_顶层不是数组报错(self):
        with pytest.raises(SystemExit, match="必须是数组"):
            A.load_candidates('{"title": "单个对象"}')

    def test_不是JSON时报出解析行号(self):
        with pytest.raises(SystemExit, match="不是合法 JSON"):
            A.load_candidates("[\n {\"title\": 没引号}\n]")


# ---------- 查重 ----------


class TestDup:
    def test_URL抓过就拒(self):
        vs = A.dup_verdicts(url="https://example.com/full.mp4", slug="full",
                            seen_urls={"https://example.com/full.mp4"}, existing_names=set())
        assert A.overall(vs) == "FAIL"
        assert "别下第二遍" in vs[0].note

    def test_同名文件在就拒(self):
        vs = A.dup_verdicts(url="https://example.com/x", slug="EGOIST_LIVE",
                            seen_urls=set(), existing_names={"EGOIST_LIVE"})
        assert A.overall(vs) == "FAIL"

    def test_都没撞就放行(self):
        vs = A.dup_verdicts(url="https://example.com/x", slug="新素材",
                            seen_urls=set(), existing_names={"旧的"})
        assert A.overall(vs) == "PASS"

    def test_同一视频换个链接写法也拒(self):
        """D109：supercell 池 SP01/SP27、SP23/SP28 两对真实链接，各是同一个视频。"""
        vs = A.dup_verdicts(url="https://www.youtube.com/watch?v=jpV5jeFlt_E", slug="新",
                            seen_urls={"https://youtu.be/jpV5jeFlt_E"}, existing_names=set())
        assert A.overall(vs) == "FAIL"
        assert "youtu.be/jpV5jeFlt_E" in vs[0].note
        vs = A.dup_verdicts(url="https://youtu.be/rZZzlY8vUf8?si=AbCdEf123", slug="新",
                            seen_urls={"https://www.youtube.com/watch?v=rZZzlY8vUf8"},
                            existing_names=set())
        assert A.overall(vs) == "FAIL"


class TestCanonicalUrl:
    @pytest.mark.parametrize("a,b", [
        ("https://youtu.be/jpV5jeFlt_E", "https://www.youtube.com/watch?v=jpV5jeFlt_E"),
        ("https://youtu.be/rZZzlY8vUf8?si=x1", "https://m.youtube.com/watch?v=rZZzlY8vUf8&list=PL1&t=30"),
        ("https://www.youtube.com/shorts/jpV5jeFlt_E", "https://youtube.com/embed/jpV5jeFlt_E"),
        ("https://www.nicovideo.jp/watch/sm1715919", "https://nico.ms/sm1715919"),
        ("https://sp.nicovideo.jp/watch/sm1715919?ref=x", "https://www.nicovideo.jp/watch/sm1715919"),
        ("https://www.bilibili.com/video/BV1xx411c7mD?spm_id_from=333", "https://m.bilibili.com/video/BV1xx411c7mD/"),
        ("https://www.bilibili.com/video/BV1xx411c7mD?p=1", "https://www.bilibili.com/video/BV1xx411c7mD"),
        ("https://example.com/a.mp4?utm_source=x", "https://EXAMPLE.com/a.mp4"),
    ])
    def test_同一个(self, a, b):
        assert C.canonical_media_url(a) == C.canonical_media_url(b)

    @pytest.mark.parametrize("a,b", [
        ("https://www.bilibili.com/video/BV1xx411c7mD?p=2", "https://www.bilibili.com/video/BV1xx411c7mD"),
        ("https://www.youtube.com/watch?v=jpV5jeFlt_E", "https://www.youtube.com/watch?v=rZZzlY8vUf8"),
        ("https://example.com/f?id=1", "https://example.com/f?id=2"),
        ("https://b23.tv/abc", "https://www.bilibili.com/video/BV1xx411c7mD"),   # 短链离线解析不出，不猜
    ])
    def test_不是同一个(self, a, b):
        assert C.canonical_media_url(a) != C.canonical_media_url(b)


# ---------- 抓取命令 ----------


class TestFetcher:
    def test_直链后缀走curl(self):
        assert A.pick_fetcher("https://example.com/a.mp4") == "curl"
        assert A.pick_fetcher("https://cdn.example.com/scan.jpg") == "curl"
        assert A.pick_fetcher("https://example.com/场刊.pdf") == "curl"

    def test_页面走yt_dlp(self):
        # 视频页 URL 不带媒体后缀，交给 yt-dlp 解析页面
        assert A.pick_fetcher("https://www.youtube.com/watch?v=xxxx") == "yt-dlp"
        assert A.pick_fetcher("https://www.bilibili.com/video/BV1xx") == "yt-dlp"

    def test_curl必须带断点续传(self):
        # 吃过亏：HF 权重断在中途，没有 -C - 就得从头再来（2026-09-11）
        from pathlib import Path
        cmd = A.fetch_argv("https://example.com/a.mp4", Path("/tmp/in"), "a")
        assert cmd[0] == "curl" and "-C" in cmd and cmd[cmd.index("-C") + 1] == "-"
        assert cmd[-1] == "https://example.com/a.mp4"
        assert "/tmp/in/a.mp4" in cmd

    def test_yt_dlp命令形态(self):
        from pathlib import Path
        cmd = A.fetch_argv("https://www.youtube.com/watch?v=x", Path("/tmp/in"), "LIVE",
                           yt_dlp=["/opt/yt-dlp"])
        assert cmd[0] == "/opt/yt-dlp"
        assert "--continue" in cmd and "--no-playlist" in cmd
        assert cmd[cmd.index("-o") + 1] == "/tmp/in/LIVE.%(ext)s"

    def test_标题折成安全文件名(self):
        assert A.slugify("EGOIST LIVE 2023 横滨终场") == "EGOIST_LIVE_2023_横滨终场"
        assert A.slugify("///") == "asset"

    def test_D97_假名不丢(self):
        # 2026-10-14 supercell 实抓的两条：旧规则落成「supercell_Official_MV_Playback_版」和「supercell_僕_…」
        assert (A.slugify("supercell「さよならメモリーズ」Official MV（Playback 版）")
                == "supercell_さよならメモリーズ_Official_MV_Playback_版")
        assert (A.slugify("supercell「僕らのあしあと」Official MV（Playback 版）")
                == "supercell_僕らのあしあと_Official_MV_Playback_版")

    def test_D97_两首纯假名标题不再撞名(self):
        assert A.slugify("「さよならメモリーズ」MV") != A.slugify("「うたかた花火」MV")

    def test_D97_别的文字系统也保留(self):
        assert A.slugify("아이유 좋은 날 MV") == "아이유_좋은_날_MV"
        assert A.slugify("Ария — Штиль") == "Ария_Штиль"
        # 组合附标（天城文元音符号）不是字母也不能折掉，否则一个词断成几截
        assert A.slugify("नमस्ते") == "नमस्ते"

    def test_D97_全角半角归一(self):
        assert A.slugify("Ｐｌａｙｂａｃｋ ｶﾀｶﾅ") == "Playback_カタカナ"

    def test_D97_按字节截不按字符截(self):
        from pipeline.candidates import SLUG_MAX_BYTES
        s = A.slugify("あ" * 100)
        assert len(s.encode("utf-8")) <= SLUG_MAX_BYTES
        assert s == "あ" * (SLUG_MAX_BYTES // 3)       # 截在字边界上，不留半个字
        assert A.slugify("a" * 100) == "a" * 80           # 纯 ASCII 行为不变

    def test_认不出类型不猜(self):
        assert A.kind_of("x.zip") == "unknown"
        assert A.kind_of("场刊.jpg") == "scan"



def _mark_checked(inc, cands, verdict="可下载"):
    """D100：fetch 只抓核对结论为「可下载」的；fetch 本身的用例先给每条记一笔核对。"""
    import json as J

    with (inc / "checks.jsonl").open("a", encoding="utf-8") as f:
        for i, c in enumerate(cands, 1):
            f.write(J.dumps({"no": i, "url": c["url"], "verdict": verdict, "reasons": []}, ensure_ascii=False) + "\n")


class TestCmdFetchWithoutYtDlp:
    """N35：本机 yt-dlp 既不在 PATH 也不在虚拟环境时，直链照样走 curl，页面仍报原错。

    2026-09-27 M9 门禁 12 实测：`.mp4` 直链的 `acquire fetch 7` 以「FAIL 找不到 yt-dlp」退 1——
    `yt_dlp_argv()` 在选工具之前就被求值。
    """

    DIRECT = "https://example.com/probe.mp4"
    PAGE = "https://www.youtube.com/watch?v=x"

    @pytest.fixture
    def repo(self, tmp_path, monkeypatch):
        import importlib.util
        import json
        import shutil

        from pipeline import paths

        data = tmp_path / "data"
        (data / "episodes").mkdir(parents=True)
        inc = data / "library" / "incoming"
        inc.mkdir(parents=True)
        cands = [{"title": "直链探针", "url": self.DIRECT, "type": "live", "source": "测试", "why": "N35"},
                 {"title": "页面候选", "url": self.PAGE, "type": "live", "source": "测试", "why": "N35"}]
        (inc / "candidates.json").write_text(json.dumps(cands, ensure_ascii=False), encoding="utf-8")
        (inc / "fetched.json").write_text("[]", encoding="utf-8")
        _mark_checked(inc, cands)
        monkeypatch.setattr(paths, "DATA", data)
        # yt-dlp 两条找法都落空（命令不在 PATH、模块不可导入）
        real_which, real_find = shutil.which, importlib.util.find_spec
        monkeypatch.setattr(A.shutil, "which", lambda n, *a, **k: None if n == "yt-dlp" else real_which(n, *a, **k))
        monkeypatch.setattr(A.importlib.util, "find_spec",
                            lambda n, *a, **k: None if n == "yt_dlp" else real_find(n, *a, **k))
        with pytest.raises(SystemExit, match="找不到 yt-dlp"):
            A.yt_dlp_argv()  # 夹具自检：环境里确实没有 yt-dlp
        return inc

    def test_直链dry_run打印curl命令(self, repo, capsys):
        assert A.cmd_fetch(1, dry_run=True) == 0
        line = next(ln for ln in capsys.readouterr().out.splitlines() if "执行：" in ln)
        assert line.split("执行：", 1)[1].split()[0] == "curl"
        assert line.endswith(self.DIRECT)

    def test_直链真跑用curl且台账加一(self, repo, monkeypatch):
        import json
        import subprocess

        ran: list[list[str]] = []

        def fake_run(argv, *a, **k):
            ran.append(list(argv))
            (repo / "直链探针.mp4").write_bytes(b"\0")
            return subprocess.CompletedProcess(argv, 0)

        monkeypatch.setattr(A.subprocess, "run", fake_run)
        assert A.cmd_fetch(1) == 0
        assert [a[0] for a in ran] == ["curl"]
        ledger = json.loads((repo / "fetched.json").read_text(encoding="utf-8"))
        assert [e["url"] for e in ledger] == [self.DIRECT]

    def test_页面URL仍报原错且文案逐字(self, repo, capsys):
        # 批量语义（2026-10-10 B3）：单条失败不再抛 SystemExit，打印原文、退 1；文案逐字不变
        assert A.cmd_fetch(2, dry_run=True) == 1
        out = capsys.readouterr().out
        # D96：yt-dlp 已是项目依赖，修法改为 uv sync（旧文案「uv add yt-dlp」已不成立）
        assert "FAIL 找不到 yt-dlp。项目依赖里有它，先 `uv sync`；或系统级 `brew install yt-dlp`" in out

# ---------- 集键 ----------


class TestRegisterKey:
    def test_正常集键(self):
        assert A.register_key("SP19") == 19
        assert A.register_key(" SP01 ") == 1
        assert A.register_key("SP100") == 100 and A.register_key("SP999") == 999   # D127 满 99 进三位

    @pytest.mark.parametrize("bad", ["SP9", "S01E01", "19", "sp19", "SP1900", "SP001", "SP099"])
    def test_坏集键报错(self, bad):
        # 只收规范形（ADR-0010 决策二）：让手输自由发挥，迟早出现 SP9 与 SP09、SP99 与 SP099 两份
        with pytest.raises(SystemExit, match="SP19"):
            A.register_key(bad)


# ---------- 候选号解析 / 探针 / cookies 桥（2026-10-10，B2+B1） ----------


class TestParseNos:
    def test_单号与逗号列表保序去重(self):
        assert A.parse_nos("3", 5) == [3]
        assert A.parse_nos(" 1, 3,3,5 ", 5) == [1, 3, 5]

    def test_all展开(self):
        assert A.parse_nos("ALL", 3) == [1, 2, 3]

    def test_越界空串垃圾都拒(self):
        for bad in ("6", "0", "x", "", "1,,2"):
            with pytest.raises(SystemExit):
                A.parse_nos(bad, 5)


class TestProbeArgv:
    PAGE = "https://www.youtube.com/watch?v=x"

    def test_直链走HEAD且带超时(self):
        argv = A.probe_argv("https://example.com/a.mp4")
        assert argv[:3] == ["curl", "-sSIL", "--max-time"] and argv[-1].endswith("a.mp4")

    def test_页面只解析不落盘(self):
        argv = A.probe_argv(self.PAGE, yt_dlp=["yt-dlp"])
        assert "-s" in argv and "-J" in argv and "--no-cache-dir" in argv
        assert "--cookies-from-browser" not in argv

    def test_cookies旗只在该挂时挂(self):
        from pathlib import Path
        argv = A.probe_argv(self.PAGE, yt_dlp=["yt-dlp"], cookies="chromium:/p")
        assert argv[1:3] == ["--cookies-from-browser", "chromium:/p"]
        fargv = A.fetch_argv(self.PAGE, Path("/tmp/in"), "s", yt_dlp=["yt-dlp"], cookies="chromium:/p")
        assert fargv[1:3] == ["--cookies-from-browser", "chromium:/p"]
        fargv0 = A.fetch_argv(self.PAGE, Path("/tmp/in"), "s", yt_dlp=["yt-dlp"])
        assert "--cookies-from-browser" not in fargv0


class TestCmdProbe:
    @pytest.fixture
    def repo(self, tmp_path, monkeypatch):
        import json as J
        from pipeline import paths
        data = tmp_path / "data"
        inc = data / "library" / "incoming"
        inc.mkdir(parents=True)
        cands = [
            {"title": "直链素材", "url": "https://cdn.example.com/a.mp4", "type": "live",
             "source": "测试", "why": "直链支路"},
            {"title": "页面素材", "url": "https://www.youtube.com/watch?v=x", "type": "mv",
             "source": "测试", "why": "页面支路", "expected_dur": 360},
        ]
        (inc / "candidates.json").write_text(J.dumps(cands, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(paths, "DATA", data)
        monkeypatch.setattr(A, "yt_dlp_argv", lambda: ["yt-dlp"])
        monkeypatch.setattr("pipeline.agent.web_browser.cookies_spec_for", lambda *a, **k: None)
        return inc

    def _fake_run(self, ytdlp_rc=0, ytdlp_out="{}", ytdlp_err=""):
        import subprocess

        def fake(argv, *a, **k):
            if argv[0] == "curl":
                return subprocess.CompletedProcess(argv, 0,
                    stdout="HTTP/1.1 200 OK\r\nContent-Type: video/mp4\r\nContent-Length: 1048576\r\n",
                    stderr="")
            return subprocess.CompletedProcess(argv, ytdlp_rc, stdout=ytdlp_out, stderr=ytdlp_err)
        return fake

    def test_直链可解析(self, repo, monkeypatch, capsys):
        monkeypatch.setattr(A.subprocess, "run", self._fake_run())
        assert A.cmd_probe("1") == 0
        assert "HTTP 200" in capsys.readouterr().out

    def test_页面可解析且时长对上(self, repo, monkeypatch, capsys):
        import json as J
        doc = {"title": "某MV", "duration": 360,
               "formats": [{"height": 1080}, {"height": 720}, {"vcodec": "none"}]}
        monkeypatch.setattr(A.subprocess, "run", self._fake_run(ytdlp_out=J.dumps(doc)))
        assert A.cmd_probe("2") == 0
        out = capsys.readouterr().out
        assert "某MV" in out and "偏差 0.0%" in out and "最高 1080p" in out
        assert "⚠" not in out

    def test_时长偏差超5给警告但不判死(self, repo, monkeypatch, capsys):
        import json as J
        doc = {"title": "剪辑版", "duration": 300, "formats": []}
        monkeypatch.setattr(A.subprocess, "run", self._fake_run(ytdlp_out=J.dumps(doc)))
        assert A.cmd_probe("2") == 0          # WARN 不判死：探针是报告，判决在 gate
        assert "⚠" in capsys.readouterr().out

    def test_要登录的给提示且整批退1(self, repo, monkeypatch, capsys):
        monkeypatch.setattr(A.subprocess, "run",
                            self._fake_run(ytdlp_rc=1, ytdlp_err="ERROR: Sign in to confirm"))
        assert A.cmd_probe("2") == 1
        assert "登录态" in capsys.readouterr().out

    def test_all一批全探失败不遮成功(self, repo, monkeypatch, capsys):
        monkeypatch.setattr(A.subprocess, "run",
                            self._fake_run(ytdlp_rc=1, ytdlp_err="boom"))
        assert A.cmd_probe("all") == 1        # 1 成 1 败 → 退 1
        out = capsys.readouterr().out
        assert "HTTP 200" in out and "1/2 可解析" in out


# ---------- 批量抓取 + also 备选源（2026-10-10，B3+B4） ----------


class TestFetchBatch:
    @pytest.fixture
    def repo(self, tmp_path, monkeypatch):
        import json as J
        from pipeline import paths
        data = tmp_path / "data"
        inc = data / "library" / "incoming"
        inc.mkdir(parents=True)
        cands = [
            {"title": "直链甲", "url": "https://cdn.example.com/a.mp4", "type": "live",
             "source": "测试", "why": "批量支路甲"},
            {"title": "直链乙", "url": "https://cdn.example.com/b.mp4", "type": "live",
             "source": "测试", "why": "批量支路乙"},
            {"title": "带备选", "url": "https://dead.example.com/c.mp4",
             "also": ["https://cdn.example.com/c-backup.mp4"], "type": "mv",
             "source": "测试", "why": "备选源支路"},
        ]
        (inc / "candidates.json").write_text(J.dumps(cands, ensure_ascii=False), encoding="utf-8")
        (inc / "fetched.json").write_text("[]", encoding="utf-8")
        _mark_checked(inc, cands)
        monkeypatch.setattr(paths, "DATA", data)
        return inc

    def _fake_run(self, fail_hosts=()):
        import subprocess
        from pathlib import Path

        def fake(argv, *a, **k):
            url = argv[-1]
            if any(h in url for h in fail_hosts):
                return subprocess.CompletedProcess(argv, 1)
            # curl 支路：-o 后就是完整落盘路径（dest/slug.mp4），照写
            Path(argv[argv.index("-o") + 1]).write_bytes(b"\0")
            return subprocess.CompletedProcess(argv, 0)
        return fake

    def test_批量单条失败不阻塞整批(self, repo, monkeypatch, capsys):
        monkeypatch.setattr(A.subprocess, "run", self._fake_run(fail_hosts=("b.mp4",)))
        assert A.cmd_fetch("1,2") == 1
        import json as J
        ledger = J.loads((repo / "fetched.json").read_text(encoding="utf-8"))
        assert [e["url"] for e in ledger] == ["https://cdn.example.com/a.mp4"]
        assert "1/2 成功" in capsys.readouterr().out

    def test_all全成功(self, repo, monkeypatch, capsys):
        monkeypatch.setattr(A.subprocess, "run", self._fake_run())
        assert A.cmd_fetch("all") == 0
        assert "3/3 成功" in capsys.readouterr().out

    def test_dry_run打印全部命令不抓(self, repo, monkeypatch, capsys):
        import subprocess
        monkeypatch.setattr(A.subprocess, "run",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("不许真跑")))
        assert A.cmd_fetch("1,3", dry_run=True) == 0
        out = capsys.readouterr().out
        assert out.count("  执行：") == 2 and out.count("换备选源执行：") == 1

    def test_主源死了自动换备选且台账记实际源(self, repo, monkeypatch, capsys):
        monkeypatch.setattr(A.subprocess, "run", self._fake_run(fail_hosts=("dead.example.com",)))
        assert A.cmd_fetch("3") == 0
        import json as J
        ledger = J.loads((repo / "fetched.json").read_text(encoding="utf-8"))
        assert ledger[0]["url"] == "https://cdn.example.com/c-backup.mp4"
        assert "换备选源执行" in capsys.readouterr().out

    def test_备选源也抓过照样查重拒(self, repo, capsys):
        import json as J
        (repo / "fetched.json").write_text(J.dumps(
            [{"url": "https://cdn.example.com/c-backup.mp4"}]), encoding="utf-8")
        assert A.cmd_fetch("3") == 1
        assert "查重没过" in capsys.readouterr().out

    def test_D97_链接没抓过只撞名不指向forget(self, repo, capsys):
        # 另一条素材已占了「直链甲」这个文件名；本条链接没抓过。旧提示让人 forget，会移走别人的台账
        import json as J
        (repo / "直链甲.mp4").write_bytes(b"\0")
        (repo / "fetched.json").write_text(J.dumps(
            [{"url": "https://other.example.com/z.mp4", "title": "别的歌", "candidate": 9,
              "file": str(repo / "直链甲.mp4")}], ensure_ascii=False), encoding="utf-8")
        assert A.cmd_fetch("1") == 1
        out = capsys.readouterr().out
        assert "撞名" in out and "候选 #9「别的歌」" in out
        assert "forget <候选号>" not in out

    def test_D97_链接抓过仍指向forget(self, repo, capsys):
        import json as J
        (repo / "直链甲.mp4").write_bytes(b"\0")
        (repo / "fetched.json").write_text(J.dumps(
            [{"url": "https://cdn.example.com/a.mp4", "candidate": 1,
              "file": str(repo / "直链甲.mp4")}]), encoding="utf-8")
        assert A.cmd_fetch("1") == 1
        assert "acquire forget <候选号>" in capsys.readouterr().out


class TestFetchProductD140:
    """D140：`.ogv` 直链认作视频；下载工具退出 0 却认不出产物时按该源失败，不把 incoming/ 目录写进台账。"""

    @pytest.fixture
    def repo(self, tmp_path, monkeypatch):
        import json as J

        from pipeline import paths

        data = tmp_path / "data"
        (data / "episodes").mkdir(parents=True)
        inc = data / "library" / "incoming"
        inc.mkdir(parents=True)
        cands = [
            {"title": "夕阳", "url": "https://upload.example.org/Sunset-nuages.ogv", "type": "live",
             "source": "测试", "why": "D140"},
            {"title": "怪产物", "url": "https://cdn.example.com/x.mp4", "type": "live",
             "source": "测试", "why": "D140", "also": ["https://cdn2.example.com/y.mp4"]},
            {"title": "只有怪产物", "url": "https://cdn.example.com/z.mp4", "type": "live",
             "source": "测试", "why": "D140"},
        ]
        (inc / "candidates.json").write_text(J.dumps(cands, ensure_ascii=False), encoding="utf-8")
        (inc / "fetched.json").write_text("[]", encoding="utf-8")
        _mark_checked(inc, cands)
        monkeypatch.setattr(paths, "DATA", data)
        return inc

    @staticmethod
    def _fake_run(odd_hosts=()):
        """curl 支路：-o 后是完整落盘路径；odd_hosts 命中时退出 0 但落一个认不出的后缀。"""
        import subprocess
        from pathlib import Path

        def fake(argv, *a, **k):
            out = Path(argv[argv.index("-o") + 1])
            if any(h in argv[-1] for h in odd_hosts):
                out = out.with_suffix(".part")
            out.write_bytes(b"\0")
            return subprocess.CompletedProcess(argv, 0)
        return fake

    def _ledger(self, repo):
        import json as J

        return J.loads((repo / "fetched.json").read_text(encoding="utf-8"))

    def test_ogv直链走curl_台账记的是文件(self, repo, monkeypatch):
        from pathlib import Path

        ran: list[list[str]] = []
        fake = self._fake_run()
        monkeypatch.setattr(A.subprocess, "run", lambda argv, *a, **k: (ran.append(list(argv)), fake(argv))[1])
        assert A.cmd_fetch(1) == 0
        assert ran[0][0] == "curl"
        f = Path(self._ledger(repo)[0]["file"])
        assert f.is_file() and f.name == "夕阳.ogv"
        assert A.kind_of(f.name) == "video"

    def test_退出0但认不出产物_换备选源(self, repo, monkeypatch, capsys):
        from pathlib import Path

        monkeypatch.setattr(A.subprocess, "run", self._fake_run(odd_hosts=("cdn.example.com/x",)))
        assert A.cmd_fetch(2) == 0
        led = self._ledger(repo)
        assert len(led) == 1 and led[0]["url"] == "https://cdn2.example.com/y.mp4"
        assert Path(led[0]["file"]).is_file()
        assert "没有以「怪产物」开头的视频或图片文件" in capsys.readouterr().out

    def test_退出0但认不出产物_全部源如此就算没抓成_台账不加(self, repo, monkeypatch, capsys):
        monkeypatch.setattr(A.subprocess, "run", self._fake_run(odd_hosts=("cdn.example.com/z",)))
        assert A.cmd_fetch(3) == 1
        assert self._ledger(repo) == []
        assert "全部 1 个源都没抓成" in capsys.readouterr().out


class TestAlsoSchema:
    def test_合法备选源收进清单(self):
        raw = """[{"title": "t", "url": "https://a.com/x", "type": "mv", "source": "s",
                   "why": "w", "also": ["https://b.com/y"]}]"""
        assert A.load_candidates(raw)[0]["also"] == ["https://b.com/y"]

    def test_坏备选源一次报全(self):
        raw = """[{"title": "t", "url": "https://a.com/x", "type": "mv", "source": "s",
                   "why": "w", "also": ["magnet:?xt=bad"]}]"""
        with pytest.raises(SystemExit, match="also"):
            A.load_candidates(raw)


class TestYtDlpFromProjectEnv:
    """D96（2026-10-15）：yt-dlp[default] 进项目依赖，`yt_dlp_argv()` 先用项目环境、再退 PATH。

    病根：先找 PATH 拿到的是全局 Python 3.14 pip 装的 yt-dlp（没有签名求解器 yt-dlp-ejs），
    探针带 --no-cache-dir 就解析不了 YouTube。
    """

    def test_PATH里也有时仍用项目环境(self, monkeypatch):
        import sys

        monkeypatch.setattr(A.shutil, "which", lambda n, *a, **k: "/Library/Frameworks/x/bin/yt-dlp")
        assert A.yt_dlp_argv() == [sys.executable, "-m", "yt_dlp"]

    def test_项目环境没有才退PATH(self, monkeypatch):
        import importlib.util

        real_find = importlib.util.find_spec
        monkeypatch.setattr(A.importlib.util, "find_spec",
                            lambda n, *a, **k: None if n == "yt_dlp" else real_find(n, *a, **k))
        monkeypatch.setattr(A.shutil, "which", lambda n, *a, **k: "/opt/homebrew/bin/yt-dlp" if n == "yt-dlp" else None)
        assert A.yt_dlp_argv() == ["/opt/homebrew/bin/yt-dlp"]

    def test_项目环境里有签名求解器且版本对得上钉的版本(self):
        """依赖真的装上了：yt-dlp-ejs 能导入（[default] 带来的），版本与 pyproject 钉的一致。"""
        import importlib.util
        import re

        import yt_dlp.version

        from pipeline import paths

        assert importlib.util.find_spec("yt_dlp_ejs") is not None, "缺 yt-dlp-ejs：pyproject 要写 yt-dlp[default]"
        pin = re.search(r'"yt-dlp\[default\]==([\d.]+)"', (paths.ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        assert pin, "pyproject 里要钉 yt-dlp[default]==<版本>"
        # yt-dlp 自报 2026.08.19，pyproject 写 2026.8.19（PEP 440 规范化后相同）
        assert tuple(int(x) for x in yt_dlp.version.__version__.split(".")) == tuple(int(x) for x in pin.group(1).split("."))

    def test_探针仍带no_cache_dir(self):
        """人定保留 --no-cache-dir：探针零落盘，也借它证明不靠缓存里的旧求解脚本。"""
        import sys

        argv = A.probe_argv("https://www.youtube.com/watch?v=x", yt_dlp=[sys.executable, "-m", "yt_dlp"])
        assert argv[:3] == [sys.executable, "-m", "yt_dlp"] and "--no-cache-dir" in argv

    def test_ytdlp错误分类区分EJS求解故障与登录缺失(self):
        ejs_err = "WARNING: [youtube] n challenge solving failed: TypeError: a.addOnDisposeCallback is not a function"
        hint_ejs = A._ytdlp_error_hint(ejs_err)
        assert "EJS" in hint_ejs and "deno" in hint_ejs and "DEPENDENCY-SOP" in hint_ejs

        no_rt_err = "WARNING: [youtube] No supported JavaScript runtime could be found"
        assert "deno" in A._ytdlp_error_hint(no_rt_err)

        login_err = "ERROR: [youtube] Sign in to confirm you're not a bot"
        assert "登录态" in A._ytdlp_error_hint(login_err)

        # P1-7 回归：WARNING 缺 JS runtime 或正常 yt-dlp-ejs 信息行绝不得压过真实 ERROR 登录报错
        mixed_warn_ejs_and_error_login = (
            "[jsc:deno] Solving JS challenges using deno (yt-dlp-ejs 0.9.0)\n"
            "WARNING: [youtube] No supported JavaScript runtime could be found\n"
            "ERROR: [youtube] Sign in to confirm you're not a bot\n"
        )
        mixed_hint = A._ytdlp_error_hint(mixed_warn_ejs_and_error_login)
        assert "登录态" in mixed_hint and "EJS" not in mixed_hint

        # 正常 yt-dlp-ejs 信息行 + 无关 404 错误不得误报 EJS 故障
        normal_ejs_with_404 = (
            "[jsc:deno] Solving JS challenges using deno (yt-dlp-ejs 0.9.0)\n"
            "ERROR: HTTP Error 404: Not Found\n"
        )
        assert A._ytdlp_error_hint(normal_ejs_with_404) == ""
        assert A._ytdlp_error_hint("ERROR: HTTP Error 404: Not Found") == ""

    def test_yt_dlp_runtime_status_结构与注入探测(self):
        st = A.yt_dlp_runtime_status()
        assert st["yt_dlp_in_venv"] is True
        assert st["yt_dlp_ejs"] is True
        assert bool(st["yt_dlp_version"])

        stub = A.yt_dlp_runtime_status(
            find_spec=lambda name: None,
            which=lambda name: f"/fake/{name}" if name == "deno" else None,
        )
        assert stub["yt_dlp_in_venv"] is False
        assert stub["yt_dlp_ejs"] is False
        assert stub["deno"] == "/fake/deno"
        assert stub["aria2c"] is None


def test_番池入库全链写全且写稿侧有指路():
    """D103：写稿会话（creative / project scope、runbook 02）只加载自己那几份说明，入库全链只写在
    acquire-assets SKILL 里的话，写稿侧就只知道 `--anchor-only` 那半条。"""
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    skill = (repo / "skills" / "acquire-assets" / "SKILL.md").read_text(encoding="utf-8")
    step4 = skill[skill.index("4. **番池 SP 入库全链**"):skill.index("5. **要重抓**")]
    chain = ["shots calibrate", "calibration set", "shots build", "--also-cut", "shots caption-frames",
             "cloud lib-push", "cloud lib-captions", "cloud lib-pull",
             "vindex embed", "vindex status"]
    pos = [step4.index(c) for c in chain]
    assert pos == sorted(pos), "全链顺序写乱了"
    for rel in ("config/agent/scopes/creative.md", "config/agent/scopes/project.md", "docs/runbook/02-script.md"):
        assert "acquire-assets/SKILL.md` 第二节第 4 步" in (repo / rel).read_text(encoding="utf-8"), rel


# ---------- D179：aria2c 自动分段提速 + YouTube 批量两阶段下载 ----------


class TestAria2cSingleFetchD179:
    """D179：YouTube 域在检测到 aria2c 时自动挂分段提速；未装/B 站/直链 curl 零副作用。"""

    YT_URLS = (
        "https://www.youtube.com/watch?v=jpV5jeFlt_E",
        "https://youtu.be/jpV5jeFlt_E",
        "https://music.youtube.com/watch?v=jpV5jeFlt_E",
        "https://m.youtube.com/watch?v=jpV5jeFlt_E",
        "https://www.youtube-nocookie.com/embed/jpV5jeFlt_E",
    )

    def test_youtube域名判定精确不误伤仿冒与他站(self):
        for u in self.YT_URLS:
            assert A.is_youtube_url(u) is True, u
        for non_yt in (
            "https://www.bilibili.com/video/BV1xx411c7mD",
            "https://www.nicovideo.jp/watch/sm1715919",
            "https://evil-youtube.com/watch?v=jpV5jeFlt_E",
            "https://youtube.com.evil.com/watch?v=jpV5jeFlt_E",
            "https://cdn.example.com/a.mp4",
            "",
        ):
            assert A.is_youtube_url(non_yt) is False, non_yt

    def test_YouTube有aria2c时自动附加分段参数(self):
        from pathlib import Path

        for u in self.YT_URLS[:2]:
            argv = A.fetch_argv(u, Path("/tmp/in"), "mv", yt_dlp=["yt-dlp"], has_aria2c=True)
            assert "--downloader" in argv
            assert argv[argv.index("--downloader") + 1] == "aria2c"
            assert "--downloader-args" in argv
            assert argv[argv.index("--downloader-args") + 1] == "aria2c:-x 16 -s 16 -k 1M"
            assert argv[-1] == u

    def test_YouTube有aria2c且带cookies时参数顺序稳定(self):
        from pathlib import Path

        argv = A.fetch_argv(
            self.YT_URLS[0], Path("/tmp/in"), "mv",
            yt_dlp=["yt-dlp"], cookies="firefox:/p", has_aria2c=True,
        )
        assert argv[1:3] == ["--cookies-from-browser", "firefox:/p"]
        assert "--downloader" in argv and argv[argv.index("--downloader") + 1] == "aria2c"

    def test_未装aria2c时静默回落原生yt_dlp(self):
        from pathlib import Path

        argv = A.fetch_argv(self.YT_URLS[0], Path("/tmp/in"), "mv", yt_dlp=["yt-dlp"], has_aria2c=False)
        assert "--downloader" not in argv
        assert "--downloader-args" not in argv
        assert argv[0] == "yt-dlp" and argv[-1] == self.YT_URLS[0]

    def test_has_aria2c省略时动态探测PATH(self, monkeypatch):
        from pathlib import Path

        monkeypatch.setattr(A.shutil, "which", lambda n, *a, **k: "/opt/bin/aria2c" if n == "aria2c" else None)
        argv_on = A.fetch_argv(self.YT_URLS[0], Path("/tmp/in"), "mv", yt_dlp=["yt-dlp"])
        assert "--downloader" in argv_on

        monkeypatch.setattr(A.shutil, "which", lambda n, *a, **k: None)
        argv_off = A.fetch_argv(self.YT_URLS[0], Path("/tmp/in"), "mv", yt_dlp=["yt-dlp"])
        assert "--downloader" not in argv_off

    def test_B站与直链curl均不挂载aria2c(self):
        from pathlib import Path

        bili = A.fetch_argv(
            "https://www.bilibili.com/video/BV1xx411c7mD", Path("/tmp/in"), "bili",
            yt_dlp=["yt-dlp"], has_aria2c=True,
        )
        assert bili[0] == "yt-dlp"
        assert "--downloader" not in bili and "--downloader-args" not in bili

        direct = A.fetch_argv("https://cdn.example.com/a.mp4", Path("/tmp/in"), "a", has_aria2c=True)
        assert direct[0] == "curl"
        assert "--downloader" not in direct

        # 非 HTTP 协议不得误判为 YouTube
        assert A.is_youtube_url("ftp://youtube.com/watch?v=aaaaaaaaaaa") is False
        assert A.is_youtube_url("file://youtu.be/aaaaaaaaaaa") is False

    def test_parse_nos兼容空格多参形式与拒收非法all混写(self):
        assert A.parse_nos(["1", "3", "2"], 5) == [1, 3, 2]
        assert A.parse_nos(["1,2", "2", "4"], 5) == [1, 2, 4]
        assert A.parse_nos(["all"], 3) == [1, 2, 3]
        with pytest.raises(SystemExit):
            A.parse_nos(["all", "1"], 5)


class TestTwoStageBatchPureD179:
    """D179 两阶段批抓纯函数：规划、命令构造、info.json 抽取、协议回落与 aria2c 清单序列化。"""

    @staticmethod
    def _item(no: int, url: str, slug: str, cookies: str | None = None) -> A.FetchItem:
        return A.FetchItem(
            no=no,
            candidate={"title": slug, "url": url, "type": "mv", "source": "YouTube", "why": "测试"},
            slug=slug, url=url, cookies=cookies,
        )

    def test_批量规划_按aria2c可用性与站域及cookies分组(self):
        yt1 = self._item(1, "https://www.youtube.com/watch?v=aaaaaaaaaaa", "yt1", cookies="firefox:/p")
        yt2 = self._item(2, "https://youtu.be/bbbbbbbbbbb", "yt2", cookies="firefox:/p")
        yt_other_ck = self._item(3, "https://www.youtube.com/watch?v=ccccccccccc", "yt3", cookies=None)
        bili = self._item(4, "https://www.bilibili.com/video/BV1xx411c7mD", "bili")
        direct = self._item(5, "https://cdn.example.com/x.mp4", "x")

        # has_aria2c=False → 全部回落逐条
        plan_off = A.plan_fetch_batch([yt1, yt2, bili, direct], has_aria2c=False)
        assert plan_off.yt_groups == ()
        assert [it.no for it in plan_off.single_items] == [1, 2, 4, 5]

        # has_aria2c=True → 同 cookies ≥2 条 YouTube 进批抓组；单条不同 cookies、B 站、直链进逐条
        plan_on = A.plan_fetch_batch([yt1, yt2, yt_other_ck, bili, direct], has_aria2c=True)
        assert len(plan_on.yt_groups) == 1
        ck, grp = plan_on.yt_groups[0]
        assert ck == "firefox:/p"
        assert [it.no for it in grp] == [1, 2]
        assert [it.no for it in plan_on.single_items] == [3, 4, 5]

    def test_单条YouTube不拆两阶段(self):
        yt1 = self._item(1, "https://www.youtube.com/watch?v=aaaaaaaaaaa", "yt1")
        plan = A.plan_fetch_batch([yt1], has_aria2c=True)
        assert plan.yt_groups == ()
        assert [it.no for it in plan.single_items] == [1]

    def test_两阶段命令参数构造与真实yt_dlp契约(self, tmp_path):
        import yt_dlp

        urls = tmp_path / "urls.txt"
        urls.write_text("https://youtu.be/aaaaaaaaaaa\n", encoding="utf-8")
        info_dir = tmp_path / "info"
        s1 = A.batch_resolve_argv(urls, info_dir, yt_dlp=["/opt/yt-dlp"], cookies="firefox:/p")
        assert s1[:3] == ["/opt/yt-dlp", "--cookies-from-browser", "firefox:/p"]
        assert "--skip-download" in s1 and "--write-info-json" in s1
        assert "--no-clean-info-json" in s1 and "--ignore-errors" in s1
        assert s1[s1.index("-a") + 1] == str(urls)

        # 用真实 yt_dlp.parse_options 验证 clean_infojson=False，且 sanitize_info 保留 requested_formats/original_url
        s1_no_ck = A.batch_resolve_argv(urls, info_dir, yt_dlp=["yt-dlp"])
        ydl_opts = yt_dlp.parse_options(s1_no_ck[1:]).ydl_opts
        assert ydl_opts.get("clean_infojson") is False
        sample = {
            "id": "aaaaaaaaaaa",
            "original_url": "https://youtu.be/aaaaaaaaaaa",
            "requested_formats": [
                {"url": "https://rr1.googlevideo.com/v", "ext": "mp4", "vcodec": "avc1", "protocol": "https"},
                {"url": "https://rr1.googlevideo.com/a", "ext": "m4a", "vcodec": "none", "protocol": "https"},
            ],
        }
        san = yt_dlp.YoutubeDL.sanitize_info(sample, remove_private_keys=bool(ydl_opts.get("clean_infojson", True)))
        assert "requested_formats" in san and "original_url" in san

        inp = tmp_path / "aria2c.txt"
        s2 = A.aria2c_batch_argv(inp)
        assert s2[0] == "aria2c"
        assert "--no-conf=true" in s2
        assert s2[s2.index("-j") + 1] == str(A.ARIA2C_BATCH_JOBS)
        assert s2[s2.index("-x") + 1] == "16"
        assert s2[s2.index("-s") + 1] == "16"
        assert s2[s2.index("-k") + 1] == "1M"
        assert s2[s2.index("-i") + 1] == str(inp)

        mux = A.batch_mux_argv(tmp_path / "v.mp4", tmp_path / "a.m4a", tmp_path / "out.mp4")
        assert ["-map", "0:v:0", "-map", "1:a:0"] == mux[mux.index("-map") : mux.index("-map") + 4]
        assert "-movflags" in mux and "+faststart" in mux

    def test_extract_aria2c_plan_双流DASH与Set_Cookie清洗与注入拦截(self, tmp_path):
        work = tmp_path / "work"
        dest = tmp_path / "incoming"

        # 1) 双流 DASH (mp4 + m4a，故意反序 [audio, video]) →
        #    LenientSimpleCookie 引号/八进制解码 + 按目标域过滤防 root .youtube.com 凭据跨站泄漏给 googlevideo.com
        raw_fmt_cookies = (
            "GV=ok123; Domain=.googlevideo.com; Path=/; Secure; "
            "PREF=\"f1=50000000&tz=Asia.Shanghai\"; Domain=.googlevideo.com; Path=/; "
            "WEIRD=\"a\\073b=1\\054c\"; Domain=.googlevideo.com; Path=/; "
            "SID=secret_yt; Domain=.youtube.com; Path=/; Secure; HttpOnly; "
            "__Secure-3PSID=g.a000==; Domain=.youtube.com; Path=/; Secure"
        )
        info_dash = {
            "id": "aaaaaaaaaaa",
            "http_headers": {"User-Agent": "RootUA/1"},
            "cookies": "ROOT_SID=leak_me; Domain=.youtube.com; Path=/; Secure; BARE_ROOT=leak2",
            "requested_formats": [
                {"url": "https://rr1.googlevideo.com/a", "ext": "m4a", "vcodec": "none", "acodec": "mp4a",
                 "protocol": "https", "http_headers": {"User-Agent": "UA/1", "Bad": "x\r\ninject"}},
                {"url": "https://rr1.googlevideo.com/v", "ext": "mp4", "vcodec": "avc1", "acodec": "none",
                 "protocol": "https", "http_headers": {}, "cookies": raw_fmt_cookies},
            ],
        }
        p_dash = A.extract_aria2c_plan(info_dash, slug="song1", work_dir=work, dest_dir=dest)
        assert p_dash.fallback_reason is None
        assert p_dash.final_path == dest / "song1.mp4"
        assert p_dash.merge_inputs == (work / "song1.video.mp4", work / "song1.audio.m4a")
        assert len(p_dash.streams) == 2
        assert ("User-Agent", "RootUA/1") in p_dash.streams[0].headers
        # 视频轨只带匹配 .googlevideo.com 且已解码的 Cookie，绝不带 .youtube.com 凭据
        assert ("Cookie", "GV=ok123; PREF=f1=50000000&tz=Asia.Shanghai; WEIRD=a;b=1,c") in p_dash.streams[0].headers
        assert all("secret_yt" not in v and "Domain=" not in v and "Secure" not in v for _, v in p_dash.streams[0].headers)
        # 音频轨未自带 fmt["cookies"]，不得把 root["cookies"] 的 .youtube.com 或无域凭据泄漏给 googlevideo.com
        assert all(k.lower() != "cookie" for k, _ in p_dash.streams[1].headers)
        assert all(k != "Bad" for k, _ in p_dash.streams[1].headers)
        # Secure cookie 不得发往明文 http://
        assert A._sanitize_cookie_header(
            "GV=ok; Domain=.googlevideo.com; Secure", target_url="http://rr1.googlevideo.com/v"
        ) == ""

        txt = A.format_aria2c_input(p_dash.streams)
        assert "https://rr1.googlevideo.com/v\n" in txt
        assert "  out=song1.video.mp4\n" in txt
        assert "  header=Cookie: GV=ok123; PREF=f1=50000000&tz=Asia.Shanghai; WEIRD=a;b=1,c\n" in txt

        # 2) 混合编码 webm + m4a → .mkv 无损混流
        info_mixed = {
            "requested_formats": [
                {"url": "https://rr1.googlevideo.com/v", "ext": "webm", "vcodec": "vp9", "protocol": "https"},
                {"url": "https://rr1.googlevideo.com/a", "ext": "m4a", "vcodec": "none", "protocol": "https"},
            ],
        }
        p_mix = A.extract_aria2c_plan(info_mixed, slug="song2", work_dir=work, dest_dir=dest)
        assert p_mix.final_path == dest / "song2.mkv"

        # 3) 单流直出 mp4 → 无需混流
        info_prog = {"url": "https://rr1.googlevideo.com/full", "ext": "mp4", "protocol": "https"}
        p_prog = A.extract_aria2c_plan(info_prog, slug="song3", work_dir=work, dest_dir=dest)
        assert p_prog.fallback_reason is None
        assert p_prog.merge_inputs is None
        assert p_prog.final_path == dest / "song3.mp4"

        # 4) HLS m3u8_native → 明确回落原生 yt-dlp，不强喂 aria2c
        info_hls = {
            "requested_formats": [
                {"url": "https://manifest.googlevideo.com/v.m3u8", "ext": "mp4", "protocol": "m3u8_native"},
                {"url": "https://manifest.googlevideo.com/a.m3u8", "ext": "m4a", "protocol": "m3u8_native"},
            ],
        }
        p_hls = A.extract_aria2c_plan(info_hls, slug="live", work_dir=work, dest_dir=dest)
        assert p_hls.fallback_reason is not None and "m3u8_native" in p_hls.fallback_reason
        assert p_hls.streams == ()

        # 5) P1-3 红路径：DASH 恶意 ext 注入 / 路径穿越、fragments 分段流、URL 含 \t → 全部拒绝回落
        for bad_ext in ("mp4\n  dir=/tmp/evil", "../../x", "mp4/evil"):
            p_bad_ext = A.extract_aria2c_plan({
                "requested_formats": [
                    {"url": "https://rr1.googlevideo.com/v", "ext": bad_ext, "vcodec": "avc1", "protocol": "https"},
                    {"url": "https://rr1.googlevideo.com/a", "ext": "m4a", "vcodec": "none", "protocol": "https"},
                ],
            }, slug="badext", work_dir=work, dest_dir=dest)
            assert p_bad_ext.fallback_reason is not None and p_bad_ext.streams == ()

        p_frags = A.extract_aria2c_plan({
            "requested_formats": [
                {"url": "https://rr1.googlevideo.com/v", "ext": "mp4", "vcodec": "avc1", "protocol": "https",
                 "fragments": [{"path": "seg1"}]},
                {"url": "https://rr1.googlevideo.com/a", "ext": "m4a", "vcodec": "none", "protocol": "https"},
            ],
        }, slug="frag", work_dir=work, dest_dir=dest)
        assert p_frags.fallback_reason is not None and p_frags.streams == ()

        p_tab = A.extract_aria2c_plan({
            "url": "https://rr1.googlevideo.com/v\thttps://evil.example/mirror",
            "ext": "mp4", "protocol": "https",
        }, slug="tab", work_dir=work, dest_dir=dest)
        assert p_tab.fallback_reason is not None and p_tab.streams == ()

        # format_aria2c_input 底层断言防注入
        with pytest.raises(ValueError):
            A.format_aria2c_input([A.Aria2Stream("https://a.com/x\thttps://b.com", work, "a.mp4")])
        with pytest.raises(ValueError):
            A.format_aria2c_input([A.Aria2Stream("https://a.com/x", work, "../evil.mp4")])
        with pytest.raises(ValueError):
            A.format_aria2c_input([A.Aria2Stream("https://a.com/x", work, "a.mp4", headers=(("X", "a\nb"),))])

    def test_match_info_for_item_兼容短链与标准链归一(self):
        docs = [{"id": "jpV5jeFlt_E", "webpage_url": "https://www.youtube.com/watch?v=jpV5jeFlt_E"}]
        assert A.match_info_for_item("https://youtu.be/jpV5jeFlt_E?si=abc", docs) is docs[0]
        assert A.match_info_for_item("https://youtu.be/other123456", docs) is None


class TestCmdFetchTwoStageD179:
    """D179 两阶段批抓集成边界测试（纯观测值桩，不调真网/真 ffmpeg/真 aria2c）。"""

    YT1 = "https://www.youtube.com/watch?v=aaaaaaaaaaa"
    YT2 = "https://youtu.be/bbbbbbbbbbb"
    YT3 = "https://www.youtube.com/watch?v=ccccccccccc"
    DIRECT = "https://cdn.example.com/clip.mp4"

    @pytest.fixture
    def repo(self, tmp_path, monkeypatch):
        import json as J
        from pipeline import paths
        from pipeline.agent import web_browser

        data = tmp_path / "data"
        inc = data / "library" / "incoming"
        inc.mkdir(parents=True)
        cands = [
            {"title": "曲目甲", "url": self.YT1, "type": "mv", "source": "YouTube", "why": "测试甲"},
            {"title": "曲目乙", "url": self.YT2, "type": "mv", "source": "YouTube", "why": "测试乙"},
            {"title": "曲目丙", "url": self.YT3, "type": "mv", "source": "YouTube", "why": "测试丙"},
            {"title": "直链丁", "url": self.DIRECT, "type": "live", "source": "官网", "why": "测试丁"},
        ]
        (inc / "candidates.json").write_text(J.dumps(cands, ensure_ascii=False), encoding="utf-8")
        (inc / "fetched.json").write_text("[]", encoding="utf-8")
        _mark_checked(inc, cands)
        monkeypatch.setattr(paths, "DATA", data)
        monkeypatch.setattr(A, "yt_dlp_argv", lambda: ["yt-dlp"])
        monkeypatch.setattr(A, "aria2c_available", lambda: True)
        monkeypatch.setattr(web_browser, "cookies_spec_for", lambda url: None)
        return inc

    def test_dry_run打印两阶段命令且不执行子进程(self, repo, monkeypatch, capsys):
        monkeypatch.setattr(A.subprocess, "run", lambda *a, **k: pytest.fail("dry_run 不得执行子进程"))
        assert A.cmd_fetch("1,2", dry_run=True) == 0
        out = capsys.readouterr().out
        assert "阶段 1（解析直链）" in out and "--write-info-json" in out
        assert "阶段 2（并发拉取）" in out and "aria2c" in out

    def test_两阶段批抓成功_真实yt_dlp清洗契约与同卷临时目录落盘(self, repo, monkeypatch):
        import json as J
        import subprocess
        from pathlib import Path
        import yt_dlp

        calls: list[list[str]] = []
        seen_tmp_parents: list[Path] = []

        def fake_run(argv, *a, **k):
            calls.append(list(argv))
            if argv[0] == "yt-dlp" and "--write-info-json" in argv:
                # 经真实 yt_dlp.parse_options + sanitize_info 校验，绝不造假放过缺 --no-clean-info-json
                ydl_opts = yt_dlp.parse_options(argv[1:]).ydl_opts
                rm_priv = bool(ydl_opts.get("clean_infojson", True))
                info_dir = Path(argv[argv.index("-o") + 1]).parent
                seen_tmp_parents.append(info_dir.parent.parent)
                doc1 = yt_dlp.YoutubeDL.sanitize_info({
                    "id": "aaaaaaaaaaa",
                    "original_url": self.YT1,
                    "requested_formats": [
                        {"url": "https://rr1.googlevideo.com/v1", "ext": "mp4", "vcodec": "avc1", "protocol": "https"},
                        {"url": "https://rr1.googlevideo.com/a1", "ext": "m4a", "vcodec": "none", "protocol": "https"},
                    ],
                }, remove_private_keys=rm_priv)
                (info_dir / "aaaaaaaaaaa.info.json").write_text(J.dumps(doc1), encoding="utf-8")
                doc2 = yt_dlp.YoutubeDL.sanitize_info({
                    "id": "bbbbbbbbbbb",
                    "webpage_url": "https://www.youtube.com/watch?v=bbbbbbbbbbb",
                    "url": "https://rr1.googlevideo.com/full2",
                    "ext": "mp4",
                    "protocol": "https",
                }, remove_private_keys=rm_priv)
                (info_dir / "bbbbbbbbbbb.info.json").write_text(J.dumps(doc2), encoding="utf-8")
                return subprocess.CompletedProcess(argv, 0)
            if argv[0] == "aria2c":
                inp = Path(argv[argv.index("-i") + 1]).read_text(encoding="utf-8")
                cur_dir: Path | None = None
                for ln in inp.splitlines():
                    if ln.startswith("  dir="):
                        cur_dir = Path(ln.split("=", 1)[1])
                    elif ln.startswith("  out=") and cur_dir is not None:
                        (cur_dir / ln.split("=", 1)[1]).write_bytes(b"DATA")
                return subprocess.CompletedProcess(argv, 0)
            if Path(argv[0]).name == "ffmpeg":
                Path(argv[-1]).write_bytes(b"MUXED")
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            if argv[0] == "curl":
                Path(argv[argv.index("-o") + 1]).write_bytes(b"DIRECT")
                return subprocess.CompletedProcess(argv, 0)
            raise AssertionError(f"意外命令: {argv}")

        monkeypatch.setattr(A.subprocess, "run", fake_run)
        assert A.cmd_fetch(["1", "2", "4"]) == 0
        # Stage 1 只启 1 次 yt-dlp，Stage 2 只启 1 次 aria2c，ffmpeg 混流 1 次，curl 1 次
        assert [Path(c[0]).name for c in calls] == ["yt-dlp", "aria2c", "ffmpeg", "curl"]
        # P1-4：临时目录必须在 incoming/ 同卷下，不落系统内置盘
        assert seen_tmp_parents == [repo]
        assert not list(repo.glob(".ava-yt-batch-*"))
        assert (repo / "曲目甲.mp4").read_bytes() == b"MUXED"
        assert (repo / "曲目乙.mp4").read_bytes() == b"DATA"
        assert (repo / "直链丁.mp4").read_bytes() == b"DIRECT"
        ledger = J.loads((repo / "fetched.json").read_text(encoding="utf-8"))
        assert [e["candidate"] for e in ledger] == [1, 2, 4]

    def test_部分失败与HLS回落原生yt_dlp_保留已成功条目且如实报错(self, repo, monkeypatch, capsys):
        import json as J
        import subprocess
        from pathlib import Path

        fallback_argvs: list[list[str]] = []

        def fake_run(argv, *a, **k):
            if argv[0] == "yt-dlp" and "--write-info-json" in argv:
                info_dir = Path(argv[argv.index("-o") + 1]).parent
                # 曲目甲：正常单流
                (info_dir / "aaaaaaaaaaa.info.json").write_text(J.dumps({
                    "id": "aaaaaaaaaaa", "original_url": self.YT1,
                    "url": "https://rr1.googlevideo.com/ok1", "ext": "mp4", "protocol": "https",
                }), encoding="utf-8")
                # 曲目乙：故意不写 info.json（模拟死链解析失败）
                # 曲目丙：HLS 流 → 触发回落单条原生 yt-dlp（不带 --downloader aria2c）
                (info_dir / "ccccccccccc.info.json").write_text(J.dumps({
                    "id": "ccccccccccc", "original_url": self.YT3,
                    "url": "https://manifest.googlevideo.com/c.m3u8", "ext": "mp4", "protocol": "m3u8_native",
                }), encoding="utf-8")
                return subprocess.CompletedProcess(argv, 1)
            if argv[0] == "aria2c":
                inp = Path(argv[argv.index("-i") + 1]).read_text(encoding="utf-8")
                cur_dir: Path | None = None
                for ln in inp.splitlines():
                    if ln.startswith("  dir="):
                        cur_dir = Path(ln.split("=", 1)[1])
                    elif ln.startswith("  out=") and cur_dir is not None:
                        (cur_dir / ln.split("=", 1)[1]).write_bytes(b"OK1")
                return subprocess.CompletedProcess(argv, 0)
            if argv[0] == "yt-dlp":
                fallback_argvs.append(list(argv))
                (repo / "曲目丙.mp4").write_bytes(b"FALLBACK3")
                return subprocess.CompletedProcess(argv, 0)
            raise AssertionError(f"意外命令: {argv}")

        monkeypatch.setattr(A.subprocess, "run", fake_run)
        assert A.cmd_fetch("1,2,3") == 1
        out = capsys.readouterr().out
        assert "候选 #2 未抓成" in out
        assert "2/3 成功，1 失败" in out
        # 回落原生 yt-dlp 不得再挂 --downloader aria2c
        assert len(fallback_argvs) == 1
        assert "--downloader" not in fallback_argvs[0]
        assert (repo / "曲目甲.mp4").is_file() and (repo / "曲目丙.mp4").is_file()
        ledger = J.loads((repo / "fetched.json").read_text(encoding="utf-8"))
        assert [e["candidate"] for e in ledger] == [1, 3]

    def test_红路径_aria2c控制文件残留与0字节与混流失败回落及also顺延(self, repo, monkeypatch):
        import json as J
        import subprocess
        from pathlib import Path

        # 给候选 3 加一个直链 also 备选源（模拟 Stage 1 失配后顺延）
        cands = J.loads((repo / "candidates.json").read_text(encoding="utf-8"))
        cands[2]["also"] = ["https://cdn.example.com/backup3.mp4"]
        (repo / "candidates.json").write_text(J.dumps(cands, ensure_ascii=False), encoding="utf-8")

        fallback_urls: list[str] = []

        def fake_run(argv, *a, **k):
            if argv[0] == "yt-dlp" and "--write-info-json" in argv:
                info_dir = Path(argv[argv.index("-o") + 1]).parent
                # #1：DASH 双流，aria2c 拉完但 ffmpeg 混流失败 → 回落原生 yt-dlp
                (info_dir / "aaaaaaaaaaa.info.json").write_text(J.dumps({
                    "id": "aaaaaaaaaaa", "original_url": self.YT1,
                    "requested_formats": [
                        {"url": "https://rr1.googlevideo.com/v1", "ext": "mp4", "vcodec": "avc1", "protocol": "https"},
                        {"url": "https://rr1.googlevideo.com/a1", "ext": "m4a", "vcodec": "none", "protocol": "https"},
                    ],
                }), encoding="utf-8")
                # #2：单流，aria2c 留下 .aria2 续传控制文件（未完整完成）→ 回落原生 yt-dlp
                (info_dir / "bbbbbbbbbbb.info.json").write_text(J.dumps({
                    "id": "bbbbbbbbbbb", "original_url": self.YT2,
                    "url": "https://rr1.googlevideo.com/full2", "ext": "mp4", "protocol": "https",
                }), encoding="utf-8")
                # #3：故意不写 info.json → 顺延 also 直链 curl
                return subprocess.CompletedProcess(argv, 1)
            if argv[0] == "aria2c":
                inp = Path(argv[argv.index("-i") + 1]).read_text(encoding="utf-8")
                cur_dir: Path | None = None
                for ln in inp.splitlines():
                    if ln.startswith("  dir="):
                        cur_dir = Path(ln.split("=", 1)[1])
                    elif ln.startswith("  out=") and cur_dir is not None:
                        name = ln.split("=", 1)[1]
                        (cur_dir / name).write_bytes(b"PARTIAL")
                        if name.startswith("曲目乙"):
                            (cur_dir / f"{name}.aria2").write_bytes(b"CTRL")
                return subprocess.CompletedProcess(argv, 3)  # aria2c 非零部分失败
            if Path(argv[0]).name == "ffmpeg":
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="mux boom")
            if argv[0] == "yt-dlp":
                fallback_urls.append(argv[-1])
                slug = Path(argv[argv.index("-o") + 1]).name.split(".")[0]
                (repo / f"{slug}.mp4").write_bytes(b"YTDLP_FB")
                return subprocess.CompletedProcess(argv, 0)
            if argv[0] == "curl":
                fallback_urls.append(argv[-1])
                Path(argv[argv.index("-o") + 1]).write_bytes(b"CURL_ALSO")
                return subprocess.CompletedProcess(argv, 0)
            raise AssertionError(f"意外命令: {argv}")

        monkeypatch.setattr(A.subprocess, "run", fake_run)
        assert A.cmd_fetch("1,2,3") == 0
        # 0 字节文件与残留 .aria2 控制文件均判定为未就绪
        zero_p = repo / "zero.mp4"
        zero_p.write_bytes(b"")
        assert A._stream_ready(A.Aria2Stream("https://a.com/z", repo, "zero.mp4")) is False
        zero_p.unlink()
        assert (repo / "曲目甲.mp4").read_bytes() == b"YTDLP_FB"
        assert (repo / "曲目乙.mp4").read_bytes() == b"YTDLP_FB"
        assert (repo / "曲目丙.mp4").read_bytes() == b"CURL_ALSO"
        ledger = J.loads((repo / "fetched.json").read_text(encoding="utf-8"))
        assert {e["candidate"]: e["url"] for e in ledger} == {
            1: self.YT1, 2: self.YT2, 3: "https://cdn.example.com/backup3.mp4",
        }

    def test_红路径_PermissionError与缺yt_dlp不击穿整批且顺延also与保住直链(self, repo, monkeypatch):
        import json as J
        import subprocess
        from pathlib import Path
        from pipeline.agent import web_browser

        # 1) 混合批中 #1/#2 缺 cookie（#2 有直链 also），#4 是直链 curl → #1 失败，#2/#4 均成功，绝不抛未捕获 PermissionError
        cands = J.loads((repo / "candidates.json").read_text(encoding="utf-8"))
        cands[1]["also"] = ["https://cdn.example.com/yt2-backup.mp4"]
        (repo / "candidates.json").write_text(J.dumps(cands, ensure_ascii=False), encoding="utf-8")

        def raise_perm(url):
            if "youtube" in url or "youtu.be" in url:
                raise PermissionError("缺 Firefox cookies.sqlite")
            return None

        monkeypatch.setattr(web_browser, "cookies_spec_for", raise_perm)

        def fake_curl(argv, *a, **k):
            assert argv[0] == "curl"
            Path(argv[argv.index("-o") + 1]).write_bytes(b"OK_CURL")
            return subprocess.CompletedProcess(argv, 0)

        monkeypatch.setattr(A.subprocess, "run", fake_curl)
        assert A.cmd_fetch("1,2,4") == 1
        assert not (repo / "曲目甲.mp4").exists()
        assert (repo / "曲目乙.mp4").is_file()
        assert (repo / "直链丁.mp4").is_file()

        # 2) 本机缺 yt-dlp：重置台账，#1 无备选失败、#2 顺延直链 also 成功、#4 直链 curl 成功（不连累）
        (repo / "fetched.json").write_text("[]", encoding="utf-8")
        (repo / "曲目乙.mp4").unlink()
        (repo / "直链丁.mp4").unlink()
        monkeypatch.setattr(A, "yt_dlp_argv", lambda: (_ for _ in ()).throw(SystemExit("FAIL 找不到 yt-dlp")))
        assert A.cmd_fetch("1,2,4") == 1
        assert (repo / "曲目乙.mp4").is_file() and (repo / "直链丁.mp4").is_file()

    def test_单条路径_fetch_ready_item捕获PermissionError顺延also及dry_run_planned_any(self, repo, monkeypatch):
        """Round-2 P1-6：直接走 _fetch_ready_item 单条路径，验证 PermissionError/SystemExit 与 planned_any。"""
        import json as J
        import subprocess
        from pathlib import Path
        from pipeline.agent import web_browser

        cands = J.loads((repo / "candidates.json").read_text(encoding="utf-8"))
        # #2 带一个直链 also；#3 带一个同样缺 cookie 的页面 also（全源皆败）
        cands[1]["also"] = ["https://cdn.example.com/single-backup2.mp4"]
        cands[2]["also"] = ["https://www.youtube.com/watch?v=ddddddddddd"]
        (repo / "candidates.json").write_text(J.dumps(cands, ensure_ascii=False), encoding="utf-8")

        def raise_perm(url):
            if "youtube" in url or "youtu.be" in url:
                raise PermissionError("缺 Firefox cookies.sqlite")
            return None

        monkeypatch.setattr(web_browser, "cookies_spec_for", raise_perm)

        # 1) 单条无 also 遇 PermissionError → 不漏未捕获异常，正常收口返回 1
        assert A.cmd_fetch("1") == 1
        assert not (repo / "曲目甲.mp4").exists()

        # 2) 单条有 also 遇 PermissionError → dry_run=True 主源跳过、also 成功规划 → planned_any=True 返回 0
        monkeypatch.setattr(A.subprocess, "run", lambda *a, **k: pytest.fail("dry_run 不得执行子进程"))
        assert A.cmd_fetch("2", dry_run=True) == 0

        # 3) 多源全败（主源与 also 均抛 PermissionError）+ dry_run=True → planned_any=False 必须返回 1
        assert A.cmd_fetch("3", dry_run=True) == 1

        # 4) 实际执行单条 #2 → 主源捕获 PermissionError 并顺延直链 also 成功落盘
        def fake_curl(argv, *a, **k):
            assert argv[0] == "curl"
            Path(argv[argv.index("-o") + 1]).write_bytes(b"SINGLE_ALSO")
            return subprocess.CompletedProcess(argv, 0)

        monkeypatch.setattr(A.subprocess, "run", fake_curl)
        assert A.cmd_fetch("2") == 0
        assert (repo / "曲目乙.mp4").read_bytes() == b"SINGLE_ALSO"
        ledger = J.loads((repo / "fetched.json").read_text(encoding="utf-8"))
        assert len(ledger) == 1 and ledger[0]["url"] == "https://cdn.example.com/single-backup2.mp4"

    def test_fetch单条与批抓失败时输出ytdlp归因提示(self, repo, monkeypatch, capsys):
        """P1-7 回归：单条 cmd_fetch 与两阶段批抓 Stage 1 遇到 yt-dlp 失败时均输出归因提示。"""
        import subprocess
        from pipeline.agent import web_browser

        monkeypatch.setattr(web_browser, "cookies_spec_for", lambda _u: None)

        # 1) 单条抓取失败且 stderr 含登录报错 + WARNING EJS → 打印登录态归因提示
        def _fail_single(argv, *a, **k):
            return subprocess.CompletedProcess(
                argv,
                1,
                stdout="",
                stderr=(
                    "WARNING: [youtube] No supported JavaScript runtime could be found\n"
                    "ERROR: [youtube] Sign in to confirm you're not a bot\n"
                ),
            )

        monkeypatch.setattr(A.subprocess, "run", _fail_single)
        assert A.cmd_fetch("1") == 1
        out_single = capsys.readouterr().out
        assert "登录态" in out_single and "EJS" not in out_single

        # 2) 两阶段批抓（#1/#2 两条 YouTube 触发 Stage 1）失败 → 输出 EJS 归因提示
        def _fail_stage1(argv, *a, **k):
            return subprocess.CompletedProcess(
                argv,
                1,
                stdout="",
                stderr="ERROR: [youtube] aaaaaaaaaaa: a.addOnDisposeCallback is not a function\n",
            )

        monkeypatch.setattr(A.subprocess, "run", _fail_stage1)
        assert A.cmd_fetch("1,2") == 1
        out_batch = capsys.readouterr().out
        assert "阶段 1 归因提示" in out_batch and "EJS" in out_batch

        # 3) P1-R2-2 回归：Stage 1 stdout 含 Members/会员视频标题，stderr 为 WARNING EJS 失败 + 通用 ERROR，
        #    不得因无条件拼接 stdout 把 EJS 故障误归因为登录态缺失
        def _fail_stage1_members_title(argv, *a, **k):
            return subprocess.CompletedProcess(
                argv,
                1,
                stdout="[youtube] Downloading webpage: Members Only 会员限定 live\n",
                stderr=(
                    "WARNING: [youtube] aaaaaaaaaaa: n challenge solving failed\n"
                    "ERROR: [youtube] aaaaaaaaaaa: Requested format is not available\n"
                ),
            )

        monkeypatch.setattr(A.subprocess, "run", _fail_stage1_members_title)
        assert A.cmd_fetch("1,2") == 1
        out_members = capsys.readouterr().out
        assert "阶段 1 归因提示" in out_members and "EJS" in out_members
        assert "登录态" not in out_members

