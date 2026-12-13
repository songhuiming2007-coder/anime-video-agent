"""D81 PR-5（D）：`pipeline.assemble` 企划总装。

临时仓库根（paths.ROOT 指过去），夹具企划在 tmp_path 下，不碰真实 data/。ffmpeg 是真的（AGENTS.md：不 mock
ffmpeg），小样片由 `ffmpeg -f lavfi` 现造；需要制造故障的用例给 runner 套一层记录 / 改一处的外壳，
其余调用原样交给真实 ffmpeg。qc 在外壳里改成进程内调 `qc.check`（qc 子进程要真实 data/）。
"""

from __future__ import annotations

import ast
import fcntl
import json
import os
import subprocess
from pathlib import Path

import pytest

from pipeline import assemble as asm
from pipeline import ffmpeg_env, paths

EGOIST_PROBE = [
    {"codec_name": "h264", "profile": "High", "codec_type": "video", "width": 1920, "height": 1080,
     "pix_fmt": "yuv420p", "level": 40, "r_frame_rate": "24000/1001"},
    {"codec_name": "aac", "profile": "LC", "codec_type": "audio", "sample_rate": "48000", "channels": 1,
     "channel_layout": "mono", "r_frame_rate": "0/0"},
]

# 一段旁白（1 s）+ 其后 3 s 前景试听：成片时间轴总长 4 s、旁白终点 1 s（期望值先在 music.build_timeline 上跑过）
SHORT_SCRIPT = ("## 段落 1\n\n配音：第一段。\n\n## 音乐段 M1\n\n音乐: `短曲` 完整版 00:00-00:03\n"
                "状态: 前景试听，旁白停止\n过渡: 结束后自然进入下一首\n")
SHORT_MANIFEST = {"segments": [{"index": 1, "duration": 1.0}]}

# tests/test_music.py 的三段稿：旁白终点 128 s、成片 268 s
LONG_SCRIPT = """## 音乐段 M1

音乐: `测试曲甲` 完整版 00:00-00:15
状态: 前景试听，旁白停止
过渡: 试听结束后自然降为 BGM，进入段落 1

## 段落 1

配音：第一段。

## 音乐段 M2

音乐: `测试曲甲` 完整版 04:23-04:46
状态: 前景试听，旁白停止
过渡: 结尾自然淡出

## 段落 2

配音：第二段。

## 音乐段 M3

音乐: `测试曲乙` 完整版 00:00-01:00
状态: 前景试听，旁白停止
过渡: 结束后自然进入下一首，不加解释性旁白

## 段落 3

配音：第三段。

音乐: `测试曲乙` 继续播放至完整版结束
状态: 旁白结束后不再说话，不淡出，让歌曲自然结束
"""
LONG_MANIFEST = {"segments": [{"index": i, "duration": 10.0} for i in (1, 2, 3)]}


def table(rows: list[tuple[str, str]], collection: str | None = "00-合集") -> str:
    head = "企划: 测试编年史\n" + (f"合集: {collection}\n" if collection else "")
    body = "".join(f"| {i} | {d} | 2011 | 1-2分钟 | {t} |\n" for i, (d, t) in enumerate(rows, 1))
    return head + "\n## 卷表\n\n| 卷序 | 目录 | 年份 | 时长预算 | 片尾 |\n|---|---|---|---|---|\n" + body


def ffmpeg(*args: str) -> None:
    subprocess.run([ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error", *args], check=True)


def _ensure_test_hud_fonts(root: Path) -> None:
    """复用仓库 data/fonts；无本地 data/ 时（如 CI）用系统自带字体补齐必需文件名。"""
    dst = root / "data" / "fonts"
    if dst.exists() or dst.is_symlink():
        return
    required = list(paths.conf("hud.required_files", ["Songti.ttc", "SourceHanSansSC-Bold.otf"]))
    real_fonts = Path(__file__).resolve().parents[1] / "data" / "fonts"
    if real_fonts.is_dir() and all((real_fonts / f).is_file() for f in required):
        dst.symlink_to(real_fonts.resolve())
        return
    dst.mkdir(parents=True, exist_ok=True)
    fallback = next(
        (p for p in (
            Path("/System/Library/Fonts/Supplemental/Songti.ttc"),
            Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
            Path("/System/Library/Fonts/STHeiti Medium.ttc"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        ) if p.is_file()),
        None,
    )
    for name in required:
        target = dst / name
        if fallback is not None:
            target.symlink_to(fallback)
        else:
            target.write_bytes(b"stub-font")


_CACHE: dict[tuple, bytes] = {}


def make_video(dest: Path, seconds: float, channels: int = 1) -> None:
    key = (seconds, channels)
    if key not in _CACHE:
        tmp = dest.with_name(".gen.mp4")
        ffmpeg("-f", "lavfi", "-i", "testsrc=size=320x180:rate=24000/1001",
               "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", str(seconds),
               *asm.TRIM_VIDEO_ARGS, "-pix_fmt", "yuv420p", "-color_range", "tv",
               "-c:a", "aac", "-b:a", "192k", "-ac", str(channels), "-ar", "48000", "-movflags", "+faststart",
               "-shortest", str(tmp))
        _CACHE[key] = tmp.read_bytes()
        tmp.unlink()
    dest.write_bytes(_CACHE[key])


def make_cover(dest: Path) -> None:
    if "cover" not in _CACHE:
        tmp = dest.with_name(".cover.jpg")
        ffmpeg("-f", "lavfi", "-i", "color=c=red:s=320x180", "-frames:v", "1", str(tmp))
        _CACHE["cover"] = tmp.read_bytes()  # type: ignore[index]
        tmp.unlink()
    dest.write_bytes(_CACHE["cover"])  # type: ignore[index]


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    r = tmp_path / "repo"
    (r / "data" / "episodes").mkdir(parents=True)
    (r / "config").mkdir()
    (r / "data" / "library" / "bgm").mkdir(parents=True)
    for n in ("s.flac", "x.flac", "y.flac"):
        (r / "data" / "library" / "bgm" / n).write_bytes(b"")
    (r / "config" / "bgm.json").write_text(json.dumps({"测试番": {"tracks": {
        "短曲": {"path": "data/library/bgm/s.flac", "dur": 10.0, "lufs": -10.0},
        "测试曲甲": {"path": "data/library/bgm/x.flac", "dur": 300.0, "lufs": -10.0},
        "测试曲乙": {"path": "data/library/bgm/y.flac", "dur": 200.0, "lufs": -8.0},
    }}}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(paths, "ROOT", r)
    monkeypatch.setattr(paths, "DATA", r / "data")
    monkeypatch.setattr(paths, "CONFIG", r / "config")
    return r


def make_volume(p: Path, name: str, *, seconds: float = 4.0, channels: int = 1, script: str = SHORT_SCRIPT,
                manifest: dict = SHORT_MANIFEST) -> Path:
    v = p / name
    (v / "03-audio").mkdir(parents=True)
    (v / "01-topic.md").write_text("# 选题\n番: 测试番\n", encoding="utf-8")
    (v / "02-script.md").write_text(script, encoding="utf-8")
    (v / "03-audio" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    make_video(v / "05-final.mp4", seconds, channels)
    make_cover(v / "08-cover.jpg")
    return v


def make_project(root: Path, *, name: str = "P", vol2: str = "02-b", channels: int = 1) -> Path:
    """两卷 + 合集：01-a 余韵1秒（4 s 片，截到 2.00 s），第 2 卷完整保留（3 s 片）。"""
    p = root / "data" / "episodes" / name
    make_volume(p, "01-a", channels=channels)
    make_volume(p, vol2, seconds=3.0, channels=channels)
    c = p / "00-合集"
    c.mkdir()
    (c / "01-topic.md").write_text("# 选题\n时长目标: 1-2分钟\n", encoding="utf-8")
    (p / "00-project.md").write_text(table([("01-a", "余韵1秒"), (vol2, "完整保留")]), encoding="utf-8")
    return p


class Rec:
    """记录每次调用，其余原样交给真实 ffmpeg；`hook(argv)` 返回非 None 时用它代替真实调用。"""

    def __init__(self, hook=None) -> None:
        self.calls: list[list[str]] = []
        self.hook = hook
        self.qc_checks: list = []

    def __call__(self, argv: list[str], *, capture: bool = True) -> subprocess.CompletedProcess:
        argv = list(argv)
        self.calls.append(argv)
        if "pipeline.qc" in argv:
            from pipeline import qc

            self.qc_checks = qc.check(Path(argv[-1]) / "05-final.mp4")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if self.hook is not None:
            out = self.hook(argv)
            if out is not None:
                return out
        return asm.default_runner(argv, capture=capture)

    def ffmpeg_calls(self) -> list[list[str]]:
        return [c for c in self.calls if c and Path(c[0]).name == "ffmpeg"]


def tree(d: Path) -> dict[str, tuple[int, int]]:
    return {str(p.relative_to(d)): (p.lstat().st_size, p.lstat().st_mtime_ns) for p in d.rglob("*")}


def run_main(argv: list[str], rec: Rec) -> int:
    return asm.main(argv, runner=rec)


# ---------------------------------------------------------------- 黄金测试：与 assemble.sh 逐 token 相同


def test_黄金_三条ffmpeg命令与assemble_sh逐token相同() -> None:
    """期望 argv 由 assemble.sh 的 gen_card / trim_tail 原文把 ffmpeg 换成打印桩跑出（施工记录有据），路径换成占位。"""
    b = asm.base_from(EGOIST_PROBE)
    card = asm.card_argv(Path("COVER"), Path("CARDOUT"), b)
    assert Path(card[0]).name == "ffmpeg" and card[1:] == [
        "-y", "-loglevel", "error", "-loop", "1", "-t", "3", "-i", "COVER", "-f", "lavfi", "-t", "3",
        "-i", "anullsrc=r=48000:cl=mono", "-map", "0:v", "-map", "1:a", "-vf",
        "scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,fps=24000/1001,format=yuv420p,"
        "fade=t=in:st=0:d=0.5,fade=t=out:st=2.50:d=0.5",
        "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-color_range", "tv",
        "-c:a", "aac", "-b:a", "192k", "-ac", "1", "-ar", "48000", "-shortest", "CARDOUT"]
    for cut, st in (("889.53", "888.53"), ("866.74", "865.74")):
        trim = asm.trim_argv(Path("SRC"), Path("TRIMOUT"), cut, b)
        assert Path(trim[0]).name == "ffmpeg" and trim[1:] == [
            "-y", "-loglevel", "error", "-ss", "0", "-to", cut, "-i", "SRC",
            "-vf", f"fade=t=out:st={st}:d=1.0", "-af", f"afade=t=out:st={st}:d=1.0",
            "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-color_range", "tv",
            "-r", "24000/1001", "-c:a", "aac", "-b:a", "192k", "-ac", "1", "-ar", "48000", "TRIMOUT"]
    cat = asm.concat_argv(Path("LIST"), Path("OUT"))
    assert Path(cat[0]).name == "ffmpeg" and cat[1:] == [
        "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", "LIST", "-c", "copy", "OUT"]


def test_rec_ffmpeg_calls_识别keg_only绝对路径不漏筛() -> None:
    """P1-R2-1 回归：混装 FFmpeg 9 + keg-only ffmpeg-full 时绝对路径调用不得被 Rec.ffmpeg_calls 漏筛。"""
    rec = Rec()
    rec.calls = [
        ["/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg", "-y", "part1_trimmed.mp4"],
        ["/opt/homebrew/opt/ffmpeg-full/bin/ffprobe", "-v", "error", "in.mp4"],
        ["ffmpeg", "-y", "card_part1.mp4"],
    ]
    assert rec.ffmpeg_calls() == [
        ["/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg", "-y", "part1_trimmed.mp4"],
        ["ffmpeg", "-y", "card_part1.mp4"],
    ]


def test_末卷也可余韵N秒() -> None:
    from pipeline.project import parse

    doc = parse(table([("01-a", "余韵18秒"), ("02-b", "余韵18秒")]))
    assert [v.tail_s for v in doc.volumes] == [18, 18]


# ---------------------------------------------------------------- 截断点 / 流参数


def test_截断点_旁白终点加余韵_不看时长预算(root: Path) -> None:
    p = root / "data" / "episodes" / "P"
    make_volume(p, "01-a", script=LONG_SCRIPT, manifest=LONG_MANIFEST)
    make_volume(p, "02-b", seconds=3.0)
    (p / "00-project.md").write_text(table([("01-a", "余韵18秒"), ("02-b", "完整保留")], None), encoding="utf-8")
    out = root / "data" / "episodes" / "out"
    out.mkdir()
    (out / "01-topic.md").write_text("# 选题\n", encoding="utf-8")
    pl = asm.plan(p, out, False)
    # build_timeline：M1 15 + 段1 10 + M2 23 + 段2 10 + M3 60 + 段3 10 → 旁白终点 128；+ 18 = 146（时长预算写的是 1-2 分钟）
    assert [(x.name, x.vo_end, x.cut) for x in pl.parts] == [("01-a", 128.0, "146.00"), ("02-b", None, None)]
    assert "part1_trimmed ← 01-a/05-final.mp4 截到 146.00s（旁白终点 128.00s + 余韵 18 秒，末 1s 淡出）" in "\n".join(asm.preview_lines(pl))


def test_截断点超过成片总长退2(root: Path, capsys: pytest.CaptureFixture) -> None:
    p = make_project(root)
    (p / "01-a" / "02-script.md").write_text("## 段落 1\n\n配音：只有一段。\n", encoding="utf-8")
    rec = Rec()
    assert run_main([str(p)], rec) == 2
    assert "超过成片总长" in capsys.readouterr().err and rec.ffmpeg_calls() == []


def test_流参数跟随基准_立体声企划(root: Path) -> None:
    p = make_project(root, channels=2)
    rec = Rec()
    assert run_main([str(p)], rec) == 0
    cards = [c for c in rec.ffmpeg_calls() if "-loop" in c]
    assert all("anullsrc=r=48000:cl=stereo" in c and c[c.index("-ac") + 1] == "2" for c in cards)
    sig = asm.signature(asm.probe_streams(p / "00-合集" / "05-final.mp4", asm.default_runner))
    assert [s[SIG_I["channels"]] for s in sig if s[0] == "audio"] == [2]


SIG_I = {k: i for i, k in enumerate(asm.SIG_FIELDS)}


# ---------------------------------------------------------------- 端到端小样


def test_端到端_账本连续_命名_qc读到账本(root: Path) -> None:
    p = make_project(root)
    rec = Rec()
    assert run_main([str(p)], rec) == 0
    out = p / "00-合集"
    led = json.loads((out / "04-assembly.json").read_text(encoding="utf-8"))
    assert [x["name"] for x in led["parts"]] == ["card_part1", "part1_trimmed", "card_part2", "02-b"]
    assert [x["kind"] for x in led["parts"]] == ["card", "part", "card", "part"]
    assert [x.get("src") for x in led["parts"]] == [None, str((p / "01-a").resolve()), None,
                                                   str((p / "02-b").resolve())]
    t = 0.0
    for x in led["parts"]:
        assert x["offset"] == pytest.approx(t, abs=1e-3)
        t += x["duration"]
    got = asm.probe_duration(out / "05-final.mp4", asm.default_runner)
    assert abs(got - t) < asm.DURATION_TOLERANCE_S and led["total_duration"] == got
    same = next(c for c in rec.qc_checks if c.name == "与排片一致")
    assert "总装账本 4 部件之和" in same.detail
    assert not (out / asm.TMP_FINAL).exists()


def test_concat清单转义_目录名带单引号(root: Path) -> None:
    p = make_project(root, vol2="02-it's")
    rec = Rec()
    assert run_main([str(p)], rec) == 0
    listing = (p / "00-合集" / "work" / "concat.txt").read_text(encoding="utf-8")
    assert "02-it'\\''s/05-final.mp4'" in listing
    led = json.loads((p / "00-合集" / "04-assembly.json").read_text(encoding="utf-8"))
    assert len(led["parts"]) == 4 and led["parts"][-1]["name"] == "02-it's"
    assert asm.concat_line(Path("/a/b'c")) == "file '/a/b'\\''c'\n"
    with pytest.raises(asm.AssembleError):
        asm.concat_line(Path("/a/b\nfile '/etc/passwd'"))


# ---------------------------------------------------------------- 前置检查：任何 ffmpeg 与文件创建之前


@pytest.mark.parametrize("bad", ["../x", "/abs", "a/b"])
def test_卷表目录越界_解析期拒(root: Path, bad: str, capsys: pytest.CaptureFixture) -> None:
    p = make_project(root)
    (p / "00-project.md").write_text(table([(bad, "余韵1秒"), ("02-b", "完整保留")]), encoding="utf-8")
    before = tree(p / "00-合集")
    rec = Rec()
    assert run_main([str(p)], rec) == 2
    assert "解析失败" in capsys.readouterr().err
    assert rec.calls == [] and tree(p / "00-合集") == before


@pytest.mark.parametrize("breakage", ["非成员", "缺成片", "缺封面", "缺manifest", "缺稿件"])
def test_缺件或非成员_退2_零ffmpeg_零创建(root: Path, breakage: str) -> None:
    p = make_project(root)
    v = p / "01-a"
    {
        "非成员": lambda: (v / "01-topic.md").unlink(),
        "缺成片": lambda: (v / "05-final.mp4").unlink(),
        "缺封面": lambda: (v / "08-cover.jpg").unlink(),
        "缺manifest": lambda: (v / "03-audio" / "manifest.json").unlink(),
        "缺稿件": lambda: (v / "02-script.md").unlink(),
    }[breakage]()
    before = tree(p / "00-合集")
    rec = Rec()
    assert run_main([str(p)], rec) == 2
    assert rec.calls == [] and tree(p / "00-合集") == before


def test_部件软链指出成员目录_退2_零ffmpeg(root: Path, tmp_path: Path) -> None:
    p = make_project(root)
    elsewhere = tmp_path / "elsewhere.mp4"
    (p / "01-a" / "05-final.mp4").rename(elsewhere)
    os.symlink(elsewhere, p / "01-a" / "05-final.mp4")
    rec = Rec()
    assert run_main([str(p)], rec) == 2
    assert rec.ffmpeg_calls() == [] and not (p / "00-合集" / "cards").exists()


def test_软链卷照用_部件在软链卷的真实目录内(root: Path, tmp_path: Path) -> None:
    """镜像企划的形状：卷本身是软链（指向别的企划的卷），部件按卷的 resolve() 判包含，放行。"""
    p = make_project(root)
    m = root / "data" / "episodes" / "_mirror"
    m.mkdir()
    (m / "00-project.md").write_text(table([("01-a", "余韵1秒"), ("02-b", "完整保留")], None), encoding="utf-8")
    for v in ("01-a", "02-b"):
        os.symlink(p / v, m / v)
    out = root / "data" / "episodes" / "_out"
    out.mkdir()
    (out / "01-topic.md").write_text("# 选题\n", encoding="utf-8")
    before = tree(p)
    assert run_main([str(m), "--out", str(out)], Rec()) == 0
    assert tree(p) == before and (out / "05-final.mp4").exists()


@pytest.mark.parametrize("where", ["卷内", "企划目录", "不存在", "无选题"])
def test_out目录不合规_退2(root: Path, where: str) -> None:
    p = make_project(root)
    target = {"卷内": p / "01-a" / "sub", "企划目录": p, "不存在": root / "nope", "无选题": root / "bare"}[where]
    if where == "卷内":
        target.mkdir()
        (target / "01-topic.md").write_text("x", encoding="utf-8")
    if where == "无选题":
        target.mkdir()
    rec = Rec()
    assert run_main([str(p), "--out", str(target)], rec) == 2 and rec.calls == []


# ---------------------------------------------------------------- 覆盖、自证、指纹、签名、并发


def _final(p: Path) -> Path:
    return p / "00-合集" / "05-final.mp4"


def test_已有成片不带replace_退2_字节不变(root: Path) -> None:
    p = make_project(root)
    _final(p).write_bytes(b"OLD")
    rec = Rec()
    assert run_main([str(p)], rec) == 2
    assert _final(p).read_bytes() == b"OLD" and rec.calls == []


def test_replace_自证失败_旧成片不变(root: Path) -> None:
    p = make_project(root)
    _final(p).write_bytes(b"OLD")

    def longer(argv):   # 临时成片的时长比部件之和多 0.2 s
        if Path(argv[0]).name == "ffprobe" and argv[-1].endswith(asm.TMP_FINAL):
            real = asm.default_runner(argv)
            return subprocess.CompletedProcess(argv, 0, f"{float(real.stdout) + 0.2}\n", "")
        return None

    assert run_main([str(p), "--replace"], Rec(longer)) == 1
    assert _final(p).read_bytes() == b"OLD"
    assert not (p / "00-合集" / "04-assembly.json").exists() and not (p / "00-合集" / asm.TMP_FINAL).exists()


def test_replace_通过_新成片到位(root: Path) -> None:
    p = make_project(root)
    _final(p).write_bytes(b"OLD")
    assert run_main([str(p), "--replace"], Rec()) == 0
    assert _final(p).read_bytes()[:3] != b"OLD" and (p / "00-合集" / "04-assembly.json").exists()


def test_解码自证_部件尾部截掉若干字节_退1(root: Path) -> None:
    """流拷贝拼错不报错、只在解码时炸：末卷（-c copy 原样进拼接）截掉 300 字节，时长差 < 0.1 s 但解码报错。"""
    p = make_project(root)
    f = p / "02-b" / "05-final.mp4"
    os.truncate(f, f.stat().st_size - 300)
    _final(p).write_bytes(b"OLD")
    assert run_main([str(p), "--replace"], Rec()) == 1
    assert _final(p).read_bytes() == b"OLD" and not (p / "00-合集" / "04-assembly.json").exists()


def test_输入指纹_总装途中某卷被改_退1(root: Path) -> None:
    p = make_project(root)

    def touch_during_concat(argv):
        if Path(argv[0]).name == "ffmpeg" and "concat" in argv:
            src = p / "02-b" / "05-final.mp4"
            st = src.stat()
            os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        return None

    assert run_main([str(p)], Rec(touch_during_concat)) == 1
    assert not _final(p).exists() and not (p / "00-合集" / "04-assembly.json").exists()


def test_签名不一致_退1_不拼接(root: Path, capsys: pytest.CaptureFixture) -> None:
    p = make_project(root)

    def bad_card(argv):
        if Path(argv[0]).name == "ffprobe" and "stream=" + ",".join(asm.SIG_FIELDS) in argv and argv[-1].endswith("card_part2.mp4"):
            streams = [dict(s, pix_fmt="yuvj420p") if s["codec_type"] == "video" else dict(s, channels=2)
                       for s in json.loads(asm.default_runner(argv).stdout)["streams"]]
            return subprocess.CompletedProcess(argv, 0, json.dumps({"streams": streams}), "")
        return None

    rec = Rec(bad_card)
    assert run_main([str(p)], rec) == 1
    err = capsys.readouterr().err
    assert "编码参数不一致" in err and "card_part2" in err and "yuvj420p" in err
    assert not any("concat" in c for c in rec.ffmpeg_calls()) and not _final(p).exists()


def test_并发_锁被占_退3_先到者产物不变(root: Path) -> None:
    p = make_project(root)
    out = p / "00-合集"
    (out / "_agent").mkdir()
    (out / "cards").mkdir()
    (out / "cards" / "card_part1.mp4").write_bytes(b"FIRST")
    fd = os.open(str(out / "_agent" / "assemble.lock"), os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        rec = Rec()
        assert run_main([str(p)], rec) == 3
        assert rec.ffmpeg_calls() == [] and (out / "cards" / "card_part1.mp4").read_bytes() == b"FIRST"
    finally:
        os.close(fd)


def test_缩写不被认作replace(root: Path) -> None:
    p = make_project(root)
    _final(p).write_bytes(b"OLD")
    with pytest.raises(SystemExit) as exc:
        asm.main([str(p), "--rep"], runner=Rec())
    assert exc.value.code == 2 and _final(p).read_bytes() == b"OLD"


def test_静态_不经shell() -> None:
    tree_ = ast.parse(Path(asm.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree_):
        if isinstance(node, ast.keyword):
            assert node.arg != "shell", "assemble 一律 argv，不许 shell="
        if isinstance(node, ast.Attribute):
            assert (getattr(node.value, "id", None), node.attr) not in {
                ("os", "system"), ("os", "popen"), ("subprocess", "getoutput"), ("subprocess", "getstatusoutput")}


# ---------------------------------------------------------------- 审查层（卡、分流、bash）


def test_审查层_企划会话弹卡无allow_key_卡面是预览(root: Path) -> None:
    from pipeline.agent.session import review_tool_call

    p = make_project(root)

    def review(cmd: str, kind: str = "project", ep: Path = p):
        return review_tool_call("run_pipeline", {"command": cmd}, ep_dir=ep, scope="project", root=root,
                                session_kind=kind, project_dir=p)

    v = review("assemble")
    assert v.action == "ask" and v.allow_key is None
    assert "approve_session" not in v.request.options
    assert "part1_trimmed ← 01-a/05-final.mp4 截到 2.00s" in v.request.card_text
    _final(p).write_bytes(b"OLD")
    v = review("assemble")
    assert v.action == "reject" and "--replace" in v.reason
    v = review("assemble --replace")
    assert v.action == "ask" and v.allow_key is None and "⚠ 将覆盖已有 05-final.mp4（不留底）" in v.request.card_text
    v = review("assemble --rep")
    assert v.action == "reject" and "unrecognized arguments: --rep" in v.reason
    v = review("assemble", kind="volume", ep=p / "01-a")
    assert v.action == "reject" and "企划会话" in v.reason
    assert _final(p).read_bytes() == b"OLD" and not (p / "00-合集" / "cards").exists()


def test_bash跑总装也弹卡() -> None:
    from pipeline.agent.status_card import bash_danger_tags

    for cmd in ("python -m pipeline.assemble data/episodes/P", "uv run python pipeline/assemble.py P --replace"):
        assert "[须人审的流水线命令]" in bash_danger_tags(cmd), cmd


# ---------------------------------------------------------------- 删减清单 cuts.json（中段切除 / 定点截尾）


def write_cuts(p: Path, doc: dict | str) -> None:
    c = p / "00-合集"
    if isinstance(doc, str):
        (c / "cuts.json").write_text(doc, encoding="utf-8")
    else:
        (c / "cuts.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def test_形状错一律退2_零ffmpeg(root: Path, capsys: pytest.CaptureFixture) -> None:
    bads = {
        "非JSON": "{",
        "顶层非对象": "[1]",
        "未知顶层键": {"volumes": {}, "remove": []},
        "volumes非对象": {"volumes": []},
        "条目非对象": {"volumes": {"01-a": 3}},
        "条目未知键": {"volumes": {"01-a": {"trim": [[1, 2]]}}},
        "remove非列表": {"volumes": {"01-a": {"remove": {"a": 1}}}},
        "窗口非两元素": {"volumes": {"01-a": {"remove": [[1, 2, 3]]}}},
        "窗口倒序": {"volumes": {"01-a": {"remove": [[2, 1]]}}},
        "起点为负": {"volumes": {"01-a": {"remove": [[-1, 2]]}}},
        "空条目": {"volumes": {"01-a": {}}},
        "tail_at非正": {"volumes": {"01-a": {"tail_at": 0}}},
        "seam越界": {"volumes": {"01-a": {"remove": [[1, 2]], "seam_fade_s": 0}}},
        "重复卷": '{"volumes": {"01-a": {"tail_at": 1}, "01-A": {"tail_at": 2}}}',
    }
    for name, doc in bads.items():
        p = make_project(root, name=f"P-{name}")
        write_cuts(p, doc)
        rec = Rec()
        assert run_main([str(p)], rec) == 2, name
        assert "cuts.json" in capsys.readouterr().err and rec.calls == [], name


def test_删减清单指向卷表外的卷_退2(root: Path, capsys: pytest.CaptureFixture) -> None:
    p = make_project(root)
    write_cuts(p, {"volumes": {"09-查无此卷": {"tail_at": 1}}})
    rec = Rec()
    assert run_main([str(p)], rec) == 2
    assert "不在卷表" in capsys.readouterr().err and rec.calls == []


def test_窗口越界_退2(root: Path, capsys: pytest.CaptureFixture) -> None:
    p = make_project(root)   # 01-a 成片时间轴总长 4s
    write_cuts(p, {"volumes": {"01-a": {"remove": [[1, 5]]}}})
    rec = Rec()
    assert run_main([str(p)], rec) == 2
    assert "越过成片总长" in capsys.readouterr().err and rec.calls == []
    write_cuts(p, {"volumes": {"01-a": {"tail_at": 4}}})
    assert run_main([str(p)], Rec()) == 2
    assert "不在成片" in capsys.readouterr().err


def test_窗口重叠_退2(root: Path, capsys: pytest.CaptureFixture) -> None:
    p = make_project(root)
    write_cuts(p, {"volumes": {"01-a": {"remove": [[0.5, 1.5], [1.2, 2.0]]}}})
    rec = Rec()
    assert run_main([str(p)], rec) == 2
    assert "重叠" in capsys.readouterr().err and rec.calls == []


def test_定点截尾_取严者胜出(root: Path) -> None:
    """01-a：旁白终点 1s + 余韵1秒 → 余韵截尾 2.00s；定点 1.5s 更严 → 截到 1.50s，走单段截尾路径。"""
    p = make_project(root)
    write_cuts(p, {"volumes": {"01-a": {"tail_at": 1.5}}})
    pl = asm.plan(p, None, False)
    assert pl.parts[0].cut == "1.50" and pl.parts[0].kept is None
    text = "\n".join(asm.preview_lines(pl))
    assert "定点截到 1.50s（余韵截尾 2.00s 更宽，取定点）" in text


def test_定点截尾晚于余韵截尾_不生效_警告(root: Path) -> None:
    p = make_project(root)
    write_cuts(p, {"volumes": {"01-a": {"tail_at": 3.0}}})
    pl = asm.plan(p, None, False)
    assert pl.parts[0].cut == "2.00"          # 仍是余韵截尾
    assert any("不生效" in w and "定点截尾" in w for w in pl.warnings)


def test_中段切除_端到端(root: Path) -> None:
    """01-a：成片 4s、余韵截尾 2.00s 叠加中段切除 [0.5,1.0) → 保留 [0,0.5)∪[1.0,2.0)，实测 1.5s。"""
    p = make_project(root)
    write_cuts(p, {"volumes": {"01-a": {"remove": [[0.5, 1.0]]}}})
    pl = asm.plan(p, None, False)
    assert pl.parts[0].kept == [(0.0, 0.5), (1.0, 2.0)] and pl.parts[0].tail_cut
    rec = Rec()
    assert run_main([str(p)], rec) == 0
    led = json.loads((p / "00-合集" / "04-assembly.json").read_text(encoding="utf-8"))
    assert [x["name"] for x in led["parts"]] == ["card_part1", "part1_cut", "card_part2", "02-b"]
    assert led["parts"][1]["duration"] == pytest.approx(1.5, abs=0.15)
    assert led["total_duration"] == pytest.approx(3 + 1.5 + 3 + 3.0, abs=0.3)


def test_中段切除_argv_缝口淡入淡出(root: Path) -> None:
    p = make_project(root)
    write_cuts(p, {"seam_fade_s": 0.25, "volumes": {"01-a": {"remove": [[0.5, 1.0]]}}})
    pl = asm.plan(p, None, False)
    assert pl.parts[0].seam == 0.25
    rec = Rec()
    assert run_main([str(p)], rec) == 0
    fc = next(c[c.index("-filter_complex") + 1] for c in rec.ffmpeg_calls() if "-filter_complex" in c)
    assert "trim=start=0.00:end=0.50" in fc and "trim=start=1.00:end=2.00" in fc
    assert "fade=t=out:st=0.25:d=0.25" in fc and "fade=t=in:st=0:d=0.25" in fc
    assert "afade=t=out:st=0.25:d=0.25" in fc and "concat=n=2:v=1:a=0" in fc and "concat=n=2:v=0:a=1" in fc


def test_完整保留卷_中段切除_末段自然收尾(root: Path) -> None:
    """02-b 完整保留（3s 片）切 [1,2) → 末保留段到片尾、无截尾淡出；部件重编码非 -c copy。"""
    p = make_project(root)
    write_cuts(p, {"volumes": {"02-b": {"remove": [[1.0, 2.0]]}}})
    pl = asm.plan(p, None, False)
    part = pl.parts[1]
    assert part.kept is not None and not part.tail_cut
    assert part.kept[0] == (0.0, 1.0) and part.kept[-1][0] == 2.0
    rec = Rec()
    assert run_main([str(p)], rec) == 0
    fc = next(c[c.index("-filter_complex") + 1] for c in rec.ffmpeg_calls() if "-filter_complex" in c)
    assert "fade=t=in:st=0:d=0.5" in fc and "fade=t=out" not in fc.split("concat=n")[0].split("[a0]")[-1]
    led = json.loads((p / "00-合集" / "04-assembly.json").read_text(encoding="utf-8"))
    assert led["parts"][-1]["name"] == "part2_cut"
    assert led["parts"][-1]["duration"] == pytest.approx(2.0, abs=0.2)


def test_死窗口与剩余过短_警告(root: Path) -> None:
    p = make_project(root)
    write_cuts(p, {"volumes": {"01-a": {"remove": [[0.2, 0.4], [3.0, 3.5]]}}})   # [3,3.5) 在截尾 2s 后 → 死窗口
    pl = asm.plan(p, None, False)
    assert pl.parts[0].kept == [(0.0, 0.2), (0.4, 2.0)]
    assert any("不生效" in w for w in pl.warnings)
    assert any("过短" in w for w in pl.warnings)   # 剩 1.8s < 30s


def test_窗口把全片切空_退2(root: Path, capsys: pytest.CaptureFixture) -> None:
    p = make_project(root)
    write_cuts(p, {"volumes": {"02-b": {"remove": [[0.0, 4.0]]}}})   # 02-b 时间轴总长 4s
    rec = Rec()
    assert run_main([str(p)], rec) == 2
    assert "切空" in capsys.readouterr().err and rec.calls == []


def test_删减清单在合集目录_不在out目录(root: Path, tmp_path: Path) -> None:
    """--out 别处时仍读 `合集:` 指向期目录的 cuts.json。"""
    p = make_project(root)
    write_cuts(p, {"volumes": {"01-a": {"tail_at": 1.5}}})
    out = root / "data" / "episodes" / "scratch-out"
    out.mkdir()
    (out / "01-topic.md").write_text("# 选题\n", encoding="utf-8")
    pl = asm.plan(p, out, False)
    assert pl.parts[0].cut == "1.50"


def test_切除窗口吃到截尾点后_截点取保留段终点(root: Path) -> None:
    """01-a：余韵截尾 2.00s，remove [1.5,3.0) 越过截尾点 → 裁为 [1.5,2.0)，净保留 [0,1.5) → 截到 1.50s 而非 2.00s。"""
    p = make_project(root)
    write_cuts(p, {"volumes": {"01-a": {"remove": [[1.5, 3.0]]}}})
    pl = asm.plan(p, None, False)
    part = pl.parts[0]
    assert part.cut == "1.50" and part.kept is None
    assert any("越过截尾点" in w for w in pl.warnings)


def test_完整保留卷_切除吃到片尾_末段淡出(root: Path) -> None:
    """02-b：remove [2,4) 一直吃到片尾 → 净保留 [0,2) 前缀截尾，desc 说「末段随切除止于」而不是余韵。"""
    p = make_project(root)
    write_cuts(p, {"volumes": {"02-b": {"remove": [[2.0, 4.0]]}}})
    pl = asm.plan(p, None, False)
    part = pl.parts[1]
    assert part.cut == "2.00" and part.kept is None and part.tail_cut
    assert "末段随切除止于 2.00s" in (part.note or "")


# ---------------------------------------------------------------- Smart Splice + 合集章节导出


def _make_gop_video(dest: Path, seconds: float, *, b_frames: int = 0, src_expr: str = "testsrc=size=320x180:rate=24000/1001") -> None:
    key = ("gop24", seconds, b_frames, src_expr)
    if key not in _CACHE:
        tmp = dest.with_name(".gen_gop.mp4")
        extra = ["-bf", str(b_frames)] if b_frames > 0 else []
        ffmpeg("-f", "lavfi", "-i", src_expr,
               "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", str(seconds),
               *asm.TRIM_VIDEO_ARGS, "-g", "24", *extra, "-pix_fmt", "yuv420p", "-color_range", "tv",
               "-c:a", "aac", "-b:a", "192k", "-ac", "1", "-ar", "48000", "-movflags", "+faststart",
               "-shortest", str(tmp))
        _CACHE[key] = tmp.read_bytes()
        tmp.unlink()
    dest.write_bytes(_CACHE[key])


def _probe_pkt_total(path: Path) -> int:
    out = subprocess.check_output(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-count_packets", "-select_streams", "v:0",
         "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)],
        text=True,
    )
    return int(out.strip().splitlines()[0].split(",")[0])


class TestSmartSplice:
    def test_单段截尾走关键帧拷贝_流签名一致_零解码报错(self, root: Path) -> None:
        p = root / "data" / "episodes" / "P-splice-trim"
        v1 = p / "01-a"
        (v1 / "03-audio").mkdir(parents=True)
        (v1 / "01-topic.md").write_text("# 选题\n番: 测试番\n", encoding="utf-8")
        (v1 / "02-script.md").write_text(
            "## 段落 1\n\n配音：甲。\n\n## 段落 2\n\n配音：乙。\n\n"
            "## 音乐段 M1\n\n音乐: `短曲` 完整版 00:00-00:05\n状态: 前景试听，旁白停止\n过渡: 淡出\n",
            encoding="utf-8",
        )
        (v1 / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "duration": 10.5}, {"index": 2, "duration": 10.5}]}),
            encoding="utf-8",
        )
        _make_gop_video(v1 / "05-final.mp4", 26.0)
        make_cover(v1 / "08-cover.jpg")

        make_volume(p, "02-b", seconds=3.0)
        c = p / "00-合集"
        c.mkdir()
        (c / "01-topic.md").write_text("# 选题\n时长目标: 0.4-2分钟\n", encoding="utf-8")
        (p / "00-project.md").write_text(table([("01-a", "余韵1秒"), ("02-b", "完整保留")]), encoding="utf-8")

        rec = Rec()
        assert run_main([str(p)], rec) == 0
        assert any("-c:v" in cmd and "copy" in cmd and any("w0_head.mp4" in a for a in cmd) for cmd in rec.ffmpeg_calls())
        led = json.loads((c / "04-assembly.json").read_text(encoding="utf-8"))
        assert led["parts"][1]["duration"] == pytest.approx(22.0, abs=0.15)
        assert not (c / asm.CHAPTERS_TXT).exists()

    def test_中段切除走关键帧拷贝_且合集chapters精准前移并剔除被切章节(self, root: Path, capsys) -> None:
        p = root / "data" / "episodes" / "P-splice-cut"
        v1 = p / "01-a"
        (v1 / "03-audio").mkdir(parents=True)
        (v1 / "01-topic.md").write_text("# 选题\n番: 测试番\n", encoding="utf-8")
        (v1 / "02-script.md").write_text(
            "## 章节 · 01 开端\n## 段落 1\n配音：一。\n\n"
            "## 章节 · 02 被切中段\n## 段落 2\n配音：二。\n\n"
            "## 章节 · 03 中后高潮\n## 段落 3\n配音：三。\n\n"
            "## 章节 · 04 被截尾声\n## 段落 4\n配音：四。\n",
            encoding="utf-8",
        )
        (v1 / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": [
                {"index": 1, "duration": 12.0},
                {"index": 2, "duration": 3.0},
                {"index": 3, "duration": 10.0},
                {"index": 4, "duration": 3.0},
            ]}),
            encoding="utf-8",
        )
        _make_gop_video(v1 / "05-final.mp4", 28.0)
        make_cover(v1 / "08-cover.jpg")

        v2 = p / "02-b"
        (v2 / "03-audio").mkdir(parents=True)
        (v2 / "01-topic.md").write_text("# 选题\n番: 测试番\n", encoding="utf-8")
        (v2 / "02-script.md").write_text(
            "## 章节 · 01 续章\n## 段落 1\n配音：甲。\n\n"
            "## 章节 · 02 终章\n## 段落 2\n配音：乙。\n",
            encoding="utf-8",
        )
        (v2 / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "duration": 15.0}, {"index": 2, "duration": 11.0}]}),
            encoding="utf-8",
        )
        _make_gop_video(v2 / "05-final.mp4", 26.0)
        make_cover(v2 / "08-cover.jpg")

        c = p / "00-合集"
        c.mkdir()
        (c / "01-topic.md").write_text("# 选题\n时长目标: 0.5-2分钟\n", encoding="utf-8")
        (c / "cuts.json").write_text(
            json.dumps({"volumes": {"01-a": {"remove": [[12.0, 15.0]], "tail_at": 25.0}}}),
            encoding="utf-8",
        )
        (p / "00-project.md").write_text(table([("01-a", "完整保留"), ("02-b", "完整保留")]), encoding="utf-8")

        rec = Rec()
        assert run_main([str(p)], rec) == 0
        out_txt = capsys.readouterr().out
        assert "⚠ 01-a 刀口触及章节顶栏区间，但缺少 _agent/hud_clean_top.mp4" in out_txt
        # 卷一：先头段 [0,12) 走 head 拷贝，后段 [15,25) 是 10s 保留窗（a>0 且 kf_out - kf_in >= 5s）也走主体拷贝
        assert any("-noaccurate_seek" in cmd and "-c:v" in cmd and "copy" in cmd for cmd in rec.ffmpeg_calls())
        led = json.loads((c / "04-assembly.json").read_text(encoding="utf-8"))
        assert led["parts"][1]["duration"] == pytest.approx(22.0, abs=0.2)
        assert led["total_duration"] == pytest.approx(54.0, abs=0.35)

        txt = (c / asm.CHAPTERS_TXT).read_text(encoding="utf-8")
        assert "00:00 第1卷 · a" in txt
        assert "00:03 01 开端" in txt
        assert "00:15 03 中后高潮" in txt
        assert "02 被切中段" not in txt
        assert "04 被截尾声" not in txt
        assert "00:28 01 续章" in txt
        assert "00:43 02 终章" in txt

    def test_B帧非网格起点与无尾裁保留末帧_包数精确且无重复帧(self, root: Path) -> None:
        import math
        import numpy as np
        from fractions import Fraction
        from PIL import Image

        p = root / "data" / "episodes" / "P-splice-bf"
        v1 = p / "01-a"
        (v1 / "03-audio").mkdir(parents=True)
        (v1 / "01-topic.md").write_text("# 选题\n番: 测试番\n", encoding="utf-8")
        (v1 / "02-script.md").write_text("## 段落 1\n配音：甲。\n", encoding="utf-8")
        (v1 / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "duration": 55.0}]}), encoding="utf-8"
        )
        src_mp4 = v1 / "05-final.mp4"
        _make_gop_video(src_mp4, 55.0, b_frames=2, src_expr="testsrc2=size=320x180:rate=24000/1001")
        src_pkts = _probe_pkt_total(src_mp4)
        make_cover(v1 / "08-cover.jpg")

        c = p / "00-合集"
        c.mkdir()
        (c / "01-topic.md").write_text("# 选题\n时长目标: 0.5-2分钟\n", encoding="utf-8")
        (c / "cuts.json").write_text(json.dumps({"volumes": {"01-a": {"remove": [[25.0, 32.0]]}}}), encoding="utf-8")
        (p / "00-project.md").write_text(table([("01-a", "完整保留")]), encoding="utf-8")

        rec = Rec()
        assert run_main([str(p)], rec) == 0
        # splice_* 中间目录完成后即时清理；末窗直通片尾无淡出，不生成 w1_tseam.mp4
        assert not (c / "work" / "splice_part1").exists()
        assert not any("w1_tseam.mp4" in a for cmd in rec.ffmpeg_calls() for a in cmd)

        part_cut = c / "work" / "part1_cut.mp4"
        fps = float(Fraction("24000/1001"))
        win0_want = math.ceil(25.0 * fps - 1e-4)
        win1_start_idx = math.ceil(32.0 * fps - 1e-4)
        want_pkts = win0_want + (src_pkts - win1_start_idx)
        assert _probe_pkt_total(part_cut) == want_pkts

        # 核对 w1_hseam 末尾与 w1_mid 首帧（第 win0_want+47 vs win0_want+48 帧）不是重复关键帧
        kf_frame_idx = win0_want + (round(34.034 * fps) - win1_start_idx)
        f_prev = c / "work" / "f_prev.png"
        f_kf = c / "work" / "f_kf.png"
        ffmpeg("-i", str(part_cut), "-vf", f"select=eq(n\\,{kf_frame_idx - 1})", "-fps_mode", "passthrough", "-frames:v", "1", str(f_prev))
        ffmpeg("-i", str(part_cut), "-vf", f"select=eq(n\\,{kf_frame_idx})", "-fps_mode", "passthrough", "-frames:v", "1", str(f_kf))
        diff = float(np.abs(np.asarray(Image.open(f_prev), float) - np.asarray(Image.open(f_kf), float)).mean())
        assert diff > 2.0

    def test_smart_splice子段失败时自动回退全重编(self, root: Path) -> None:
        p = root / "data" / "episodes" / "P-splice-fb"
        v1 = p / "01-a"
        (v1 / "03-audio").mkdir(parents=True)
        (v1 / "01-topic.md").write_text("# 选题\n番: 测试番\n", encoding="utf-8")
        (v1 / "02-script.md").write_text(
            "## 段落 1\n配音：甲。\n\n## 段落 2\n配音：乙。\n\n"
            "## 音乐段 M1\n音乐: `短曲` 完整版 00:00-00:05\n状态: 前景试听，旁白停止\n过渡: 淡出\n",
            encoding="utf-8",
        )
        (v1 / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "duration": 10.5}, {"index": 2, "duration": 10.5}]}),
            encoding="utf-8",
        )
        _make_gop_video(v1 / "05-final.mp4", 26.0)
        make_cover(v1 / "08-cover.jpg")
        c = p / "00-合集"
        c.mkdir()
        (c / "01-topic.md").write_text("# 选题\n时长目标: 0.2-2分钟\n", encoding="utf-8")
        (p / "00-project.md").write_text(table([("01-a", "余韵1秒")]), encoding="utf-8")

        def fail_head_copy(argv: list[str]):
            if Path(argv[0]).name == "ffmpeg" and any("w0_head.mp4" in a for a in argv):
                return subprocess.CompletedProcess(argv, 1, "", "simulated head copy failure")
            return None

        rec = Rec(hook=fail_head_copy)
        assert run_main([str(p)], rec) == 0
        # 回退到了全段 trim_argv 路径
        assert any("-to" in cmd and "22.00" in cmd for cmd in rec.ffmpeg_calls())
        assert (c / "05-final.mp4").is_file()

    def test_收尾chapters生成异常不阻断成片与qc(self, root: Path, capsys) -> None:
        p = make_project(root, name="P-chap-err")
        (p / "01-a" / "02-script.md").write_text(
            "## 章节 · 甲\n## 段落 1\n配音：一。\n\n## 章节 · 乙\n## 音乐段 M1\n"
            "音乐: `短曲` 完整版 00:00-00:03\n状态: 前景试听，旁白停止\n过渡: 淡出\n",
            encoding="utf-8",
        )
        # 完整保留卷 plan() 阶段不读稿；写坏语法在收尾阶段触发 SystemExit
        (p / "02-b" / "02-script.md").write_text("## 章节结束\n## 段落 1\n配音：坏。\n", encoding="utf-8")
        rec = Rec()
        assert run_main([str(p)], rec) == 0
        out_txt = capsys.readouterr().out
        assert "跳过 07-chapters.txt 生成" in out_txt
        assert (p / "00-合集" / "05-final.mp4").is_file()
        assert (p / "00-合集" / "04-assembly.json").is_file()
        assert len(rec.qc_checks) > 0

    def test_日期前缀剥离_章首被切保留章尾_与净顶条自动重算重烧顶栏(self, root: Path) -> None:
        import numpy as np
        from PIL import Image

        _ensure_test_hud_fonts(root)

        p = root / "data" / "episodes" / "P-reburn"
        v1_name = "2026-08-12-初音编年"
        v1 = p / v1_name
        (v1 / "03-audio").mkdir(parents=True)
        (v1 / "_agent").mkdir(parents=True)
        (v1 / "01-topic.md").write_text("# 选题\n番: 测试番\n", encoding="utf-8")
        (v1 / "02-script.md").write_text(
            "## 章节 · 01 开篇\n## 段落 1\n配音：一。\n\n"
            "## 章节 · 02 章首被切\n## 段落 2\n配音：二。\n\n"
            "## 章节 · 03 中段\n## 段落 3\n配音：三。\n\n"
            "## 章节 · 04 尾声\n## 段落 4\n配音：四。\n",
            encoding="utf-8",
        )
        (v1 / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": [
                {"index": 1, "duration": 8.0},
                {"index": 2, "duration": 8.0},
                {"index": 3, "duration": 8.0},
                {"index": 4, "duration": 4.0},
            ]}),
            encoding="utf-8",
        )
        # 构造 640x360：蓝色净底（存入 _agent/hud_clean_top.mp4）+ 旧红色顶栏 + 底部绿色字幕块（存入 05-final.mp4）
        raw_v1 = v1 / ".raw.mp4"
        ffmpeg("-f", "lavfi", "-i", "color=c=0x1030A0:s=640x360:r=24000/1001:d=28.0",
               "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=28.0",
               "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p", "-color_range", "tv",
               "-c:a", "aac", "-b:a", "192k", "-ac", "1", "-ar", "48000", str(raw_v1))
        ffmpeg("-i", str(raw_v1), "-vf", "crop=640:48:0:0", "-an",
               "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p", "-color_range", "tv",
               "-r", "24000/1001", str(v1 / "_agent" / "hud_clean_top.mp4"))
        ffmpeg("-i", str(raw_v1),
               "-vf", "drawbox=x=0:y=0:w=640:h=24:color=red@1.0:t=fill,drawbox=x=100:y=300:w=440:h=30:color=green@1.0:t=fill",
               "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p", "-color_range", "tv",
               "-r", "24000/1001", "-c:a", "copy", str(v1 / "05-final.mp4"))
        raw_v1.unlink()
        make_cover(v1 / "08-cover.jpg")

        # 卷二仅删 bar_end 之后片段（多窗口但全部切口在顶栏结束之后）：应跳过重烧、走 _smart_splice_part 快速通道
        v2 = p / "02-余韵卷"
        (v2 / "03-audio").mkdir(parents=True)
        (v2 / "_agent").mkdir(parents=True)
        (v2 / "01-topic.md").write_text("# 选题\n番: 测试番\n", encoding="utf-8")
        (v2 / "02-script.md").write_text(
            "## 章节 · 开场\n## 段落 1\n配音：一。\n\n"
            "## 章节 · 终幕\n## 段落 2\n配音：二。\n\n"
            "## 章节结束\n## 音乐段 M1\n音乐: `短曲` 完整版 00:00-00:05\n状态: 前景试听，旁白停止\n过渡: 淡出\n曲名: 无\n",
            encoding="utf-8",
        )
        (v2 / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "duration": 10.5}, {"index": 2, "duration": 10.5}]}),
            encoding="utf-8",
        )
        ffmpeg("-f", "lavfi", "-i", "color=c=0x1030A0:s=640x360:r=24000/1001:d=26.0",
               "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=26.0",
               "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-g", "24", "-pix_fmt", "yuv420p", "-color_range", "tv",
               "-c:a", "aac", "-b:a", "192k", "-ac", "1", "-ar", "48000", "-shortest", str(v2 / "05-final.mp4"))
        ffmpeg("-i", str(v2 / "05-final.mp4"), "-vf", "crop=640:48:0:0", "-an",
               "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p", "-color_range", "tv",
               "-r", "24000/1001", str(v2 / "_agent" / "hud_clean_top.mp4"))
        make_cover(v2 / "08-cover.jpg")

        c = p / "00-合集"
        c.mkdir()
        (c / "01-topic.md").write_text("# 选题\n时长目标: 0.5-2分钟\n", encoding="utf-8")
        (c / "cuts.json").write_text(
            json.dumps({"volumes": {
                v1_name: {"remove": [[8.0, 12.0]], "tail_at": 24.0},
                "02-余韵卷": {"remove": [[22.0, 24.0]]},
            }}),
            encoding="utf-8",
        )
        (p / "00-project.md").write_text(
            table([(v1_name, "完整保留"), ("02-余韵卷", "完整保留")]), encoding="utf-8"
        )

        rec = Rec()
        assert run_main([str(p)], rec) == 0
        # 卷一触发了重烧（part1_hud.ass），卷二虽为多窗口但切口在 bar_end 后故跳过重烧（无 part2_hud.ass）并走关键帧直拷
        assert (c / "work" / "part1_hud.ass").is_file()
        assert not (c / "work" / "part2_hud.ass").exists()
        assert any("-c:v" in cmd and "copy" in cmd and any("w0_head.mp4" in a for a in cmd) for cmd in rec.ffmpeg_calls())

        # 检查卷一重烧后成片（约在总长 3s + 6s = 9s，即仍在 01 开篇结尾附近）：旧红块被擦除、暖金条与底部绿字幕同时存在
        chk = c / "work" / "reburn_check.png"
        ffmpeg("-ss", "9.0", "-i", str(c / "05-final.mp4"), "-frames:v", "1", str(chk))
        arr = np.asarray(Image.open(chk).convert("RGB"))
        top_band = arr[0:24, :, :]
        # 原先纯红旧顶栏 (R>200, G<40, B<40) 应已完全清除
        red_mask = (top_band[:, :, 0] > 200) & (top_band[:, :, 1] < 40) & (top_band[:, :, 2] < 40)
        assert not red_mask.any()
        # 底部绿色字幕块完好保留，且净条带下半（y=36）还原为原蓝底
        sub_px = arr[315, 320]
        assert int(sub_px[1]) > 100 and int(sub_px[0]) < 40
        assert int(arr[36, 320][2]) > 120 and int(arr[36, 320][0]) < 40
        # 新暖金条像素存在（640x360 1/3 缩放 + yuv420p 色度亚采样下仍呈显著 R>B 暖金色）
        gold_band = arr[19:22, :, :]
        gold_mask = (gold_band[:, :, 0].astype(int) > 150) & (gold_band[:, :, 0].astype(int) - gold_band[:, :, 2].astype(int) > 15)
        assert gold_mask.any()

        # 日期前缀已剥除，被切去开头的 `02 章首被切` 在切口 8s + 卡3s = 00:11 处标出
        txt = (c / asm.CHAPTERS_TXT).read_text(encoding="utf-8")
        assert "00:00 第1卷 · 初音编年" in txt
        assert "00:11 02 章首被切" in txt
        assert "04 尾声" not in txt

    def test_旧96px净顶条拦截_与章节切空或无章节但有音乐浮标照常重烧(self, root: Path) -> None:
        """[M2] 高度不足的旧 hud_clean_top.mp4 不静默残留鬼影；章节全切空或无章节但音乐仍在时照常重烧音乐浮标。"""
        p = root / "data" / "episodes" / "P-hud-music-reburn"
        v1 = p / "01-a"
        (v1 / "03-audio").mkdir(parents=True)
        (v1 / "_agent").mkdir(parents=True)
        (v1 / "01-topic.md").write_text("# 选题\n番: 测试番\n", encoding="utf-8")
        (v1 / "02-script.md").write_text(
            "## 章节 · 01 短开场\n## 段落 1\n配音：一。\n\n"
            "## 章节 · 02 前奏\n## 段落 2\n配音：二。\n\n"
            "## 章节结束\n"
            "## 音乐段 M1 · 尾曲试听\n"
            "源片原声: `Aimer SP02` 00:00-00:12.00\n"
            "状态: 前景试听，旁白停止\n音画同源: 是\n过渡: 淡出\n画面: 同源\n曲名: 六等星の夜\n\n"
            "## 段落 3\n配音：三。\n",
            encoding="utf-8",
        )
        (v1 / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": [
                {"index": 1, "duration": 4.0},
                {"index": 2, "duration": 4.0},
                {"index": 3, "duration": 6.0},
            ]}),
            encoding="utf-8",
        )
        _make_gop_video(v1 / "05-final.mp4", 26.0)
        make_cover(v1 / "08-cover.jpg")
        # 写入旧版 96px（在 640x360 为 32px < 现行 48px）的 hud_clean_top.mp4，应被拦截并打清晰提示
        ffmpeg("-f", "lavfi", "-i", "color=c=#183070:s=640x32:r=24000/1001:d=26.0",
               "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-r", "24000/1001", str(v1 / "_agent" / "hud_clean_top.mp4"))

        _ensure_test_hud_fonts(root)

        base = asm.Base(640, 360, "24000/1001", "yuv420p", 2, "stereo", "48000")
        part = asm.Part(1, "01-a", v1, v1 / "05-final.mp4", v1 / "08-cover.jpg", None, kept=[(8.0, 22.0)], seam=0.5, tail_cut=True)
        work = p / "_work"
        work.mkdir()
        logs: list[str] = []
        assert asm._prepare_hud_reburn(part, part.kept, True, work, 1, logs.append, base=base) is None
        assert any("小于现行净顶条 640x48" in line for line in logs), f"actual logs={logs}"

        # 替换为正确高度 48px 的 clean_top：保留窗口 [8, 22) 把 0-8s 两章全切空，但音乐浮标仍在 [8, 20) 内 → 照常产出 hud_ass
        ffmpeg("-f", "lavfi", "-i", "color=c=#183070:s=640x48:r=24000/1001:d=26.0",
               "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-r", "24000/1001", str(v1 / "_agent" / "hud_clean_top.mp4"))
        reburn = asm._prepare_hud_reburn(part, part.kept, True, work, 1, logs.append, base=base)
        assert reburn is not None
        _, hud_ass, _ = reburn
        assert hud_ass is not None
        ass_txt = hud_ass.read_text(encoding="utf-8")
        assert "六等星の夜" in ass_txt and "HUD_MUSIC" in ass_txt
        # 章节已被全切空，音乐浮标应使用无顶栏纵坐标 y0=30（即 x_right-18=1866, mid_y=52）
        assert "pos(1866.0,52.0)" in ass_txt

        # 切口仅落在 bar_end (8.0s) 之后的片尾音乐区间 [12, 16) 内：也必须触发重烧（带顶栏 pos x_right-18=1878, mid_y=98）
        part_after_bar = asm.Part(1, "01-a", v1, v1 / "05-final.mp4", v1 / "08-cover.jpg", None, kept=[(0.0, 12.0), (16.0, 22.0)], seam=0.5, tail_cut=True)
        reburn2 = asm._prepare_hud_reburn(part_after_bar, part_after_bar.kept, True, work, 2, logs.append, base=base)
        assert reburn2 is not None and reburn2[1] is not None
        ass_txt2 = reburn2[1].read_text(encoding="utf-8")
        assert "pos(1878.0,98.0)" in ass_txt2 and "六等星の夜" in ass_txt2


class TestAssembleSoundbiteOnlyVolume:
    """B2 + M3 回归：仅有 `## 原声段`（无 `## 音乐段`、无曲库）的卷在 assemble 中时间轴与角标重烧正确。"""

    def test_纯原声段卷_hud时间轴与apply_cuts及顶部角标重烧(self, tmp_path: Path):
        from pipeline import chapters

        vol = tmp_path / "01-doc"
        (vol / "03-audio").mkdir(parents=True)
        (vol / "01-topic.md").write_text("番: 测试纪录片\n", encoding="utf-8")
        (vol / "02-script.md").write_text(
            "## 章节 · A 背景\n"
            "## 段落 1\n配音：甲。\n角标: 资料画面：BBC 1969\n\n"
            "## 章节 · B 采访\n"
            "## 原声段 C1 · 证言\n来源: `测试纪录片 SP01` 00:00.00-00:10.00\n"
            "头衔: 受访人 | 物理学家\n",
            encoding="utf-8",
        )
        (vol / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "duration": 5.0}]}), encoding="utf-8",
        )

        # 1. _resolve_member_hud_info 正确计入原声段时长（5 + 10 = 15s）与章节锚点
        res, _ = asm._resolve_member_hud_info(vol)
        assert res is not None
        assert res.total_duration == pytest.approx(15.0)
        assert res.chapters[1].start == pytest.approx(5.0) and res.chapters[1].end == pytest.approx(15.0)

        # 2. _apply_cuts 无 config/bgm.json 曲库时不报 AssembleError，且总长含原声段
        part = asm.Part(1, "01-doc", vol, vol / "05-final.mp4", vol / "08-cover.jpg", None)
        warns: list[str] = []
        asm._apply_cuts(part, {"remove": [(6.0, 9.0)], "tail_at": None}, warns)
        assert part.kept == [(0.0, 6.0), (9.0, 15.0)]

        # 3. 净顶条重烧保留顶部 `角标:` 但不重复烧录底部 `头衔:`
        _, _, corners = asm._resolve_member_hud_full(vol)
        assert len(corners) == 1 and corners[0].corner == "资料画面：BBC 1969" and corners[0].lower_third is None
        proj_c = chapters.project_doc_overlays_to_kept(corners, [(0.0, 6.0), (9.0, 15.0)], seam=0.5)
        ass_p = chapters.write_standalone_hud_ass(res, tmp_path / "hud.ass", doc_overlays=proj_c)
        ass_txt = ass_p.read_text(encoding="utf-8")
        assert "资料画面：BBC 1969" in ass_txt and ",HUD_DOC_CORNER," in ass_txt
        assert ",HUD_DOC_NAME," not in ass_txt and "受访人" not in ass_txt

    def test_复审2_三顶栏共存角标_旧128px净顶条跳角标防双烧_新176px净顶条完整重烧(
        self, tmp_path: Path, monkeypatch
    ):
        from pipeline import chapters, render as _render

        vol = tmp_path / "01-triple"
        (vol / "03-audio").mkdir(parents=True)
        (vol / "_agent").mkdir(parents=True)
        (vol / "01-topic.md").write_text("番: 测试纪录片\nBGM: 主题曲\n", encoding="utf-8")
        (vol / "02-script.md").write_text(
            "## 章节 · A 背景\n### 子节 · A1 开场\n"
            "## 段落 1\n配音：甲。\n角标: 《片名》2020\n\n"
            "## 章节 · B 采访\n"
            "## 原声段 C1 · 证言\n来源: `测试纪录片 SP01` 00:00.00-00:10.00\n",
            encoding="utf-8",
        )
        (vol / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "duration": 8.0}]}), encoding="utf-8",
        )
        (vol / "_agent" / "hud_clean_top.mp4").write_bytes(b"stub")
        monkeypatch.setattr(
            _render, "_bgm_plan",
            lambda *a, **kw: [({"name": "主题曲", "path": "x.wav", "dur": 30.0, "lufs": -16.0}, 0.0, 0.0)],
        )
        monkeypatch.setattr(chapters, "verify_hud_fonts", lambda: tmp_path)

        part = asm.Part(1, "01-triple", vol, vol / "05-final.mp4", vol / "08-cover.jpg", None)
        base = asm.Base(width=1920, height=1080, fps="24/1", pix_fmt="yuv420p", channels=2, layout="stereo", sample_rate=48000)

        # 情况 A：老卷 1920x128 净顶条未覆盖 y=[130..164] → 跳过角标重烧并告警，绝不双烧或上下双份
        w128 = tmp_path / "w128"
        w128.mkdir()
        logs_128: list[str] = []
        monkeypatch.setattr(asm, "probe_streams", lambda p, r: [{"codec_type": "video", "width": 1920, "height": 128}])
        r128 = asm._prepare_hud_reburn(
            part, [(0.0, 4.0), (10.0, 18.0)], False, w128, 1,
            logs_128.append, base=base,
        )
        assert r128 is not None and r128[1] is not None, logs_128
        assert any("未覆盖三顶栏下移角标区" in m for m in logs_128)
        assert ",HUD_DOC_CORNER," not in r128[1].read_text(encoding="utf-8")

        # 情况 B：新卷 1920x176 净顶条完整覆盖 y=[130..164] → 安全重烧角标
        w176 = tmp_path / "w176"
        w176.mkdir()
        logs_176: list[str] = []
        monkeypatch.setattr(asm, "probe_streams", lambda p, r: [{"codec_type": "video", "width": 1920, "height": 176}])
        r176 = asm._prepare_hud_reburn(
            part, [(0.0, 4.0), (10.0, 18.0)], False, w176, 1,
            logs_176.append, base=base,
        )
        assert r176 is not None and r176[1] is not None, logs_176
        assert not any("未覆盖三顶栏下移角标区" in m for m in logs_176)
        ass_176 = r176[1].read_text(encoding="utf-8")
        assert ",HUD_DOC_CORNER," in ass_176 and "《片名》2020" in ass_176


# ---------------------------------------------------------------- Perf v2 P5：编码提速 + 多卷并发 + 自证硬解回退


def _make_640_video(
    dest: Path,
    seconds: float,
    channels: int = 1,
    *,
    use_vt: bool = False,
    b_frames: int = 0,
    gop: int = 0,
) -> None:
    """生成 640x360 High@L3.0 yuv420p 微型夹具（支持 VT 无 B 帧新卷或 libx264 老卷）。"""
    from pipeline import render as _render

    actual_vt = use_vt and _render._videotoolbox_available()
    key = ("640x360", seconds, channels, actual_vt, b_frames, gop)
    if key not in _CACHE:
        tmp = dest.with_name(".gen640.mp4")
        if actual_vt:
            v_args = ["-c:v", "h264_videotoolbox", "-q:v", "75", "-profile:v", "high", "-level", "3.0", "-spatial_aq", "1"]
        else:
            v_args = ["-c:v", "libx264", "-preset", "faster", "-crf", "18"]
            if gop > 0:
                v_args.extend(["-g", str(gop)])
            if b_frames >= 0:
                v_args.extend(["-bf", str(b_frames)])
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24000/1001",
               "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", str(seconds),
               *v_args, "-pix_fmt", "yuv420p", "-color_range", "tv",
               "-c:a", "aac", "-b:a", "192k", "-ac", str(channels), "-ar", "48000", "-movflags", "+faststart",
               "-shortest", str(tmp))
        _CACHE[key] = tmp.read_bytes()
        tmp.unlink()
    dest.write_bytes(_CACHE[key])


class TestPerfV2P5:
    def test_编码参数选择_auto_videotoolbox_libx264与签名及B帧同源回退(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base_1080 = asm.base_from(EGOIST_PROBE)
        assert base_1080.codec_name == "h264"
        assert base_1080.profile == "High"
        assert base_1080.level == 40
        assert base_1080.audio_codec == "aac"
        assert base_1080.audio_profile == "LC"
        assert base_1080.has_b_frames == 0

        # auto + VT 可用（无 B 帧非 libx264 首卷）→ 对齐 High@4.0 硬件编码
        vt_args = asm._part_video_enc_args(base_1080, encoder="auto", vt_available=True, vt_quality="75")
        assert vt_args == ["-c:v", "h264_videotoolbox", "-q:v", "75", "-profile:v", "high", "-level", "4.0", "-spatial_aq", "1"]

        # P2-1：video.vt_quality 动态读取 paths.conf，不冻结于模块导入时常量
        (root / "config" / "project.json").write_text(json.dumps({"video": {"vt_quality": 68}}), encoding="utf-8")
        monkeypatch.setattr(paths, "_CONF", None)
        dyn_vt = asm._part_video_enc_args(base_1080, encoder="auto", vt_available=True)
        assert dyn_vt == ["-c:v", "h264_videotoolbox", "-q:v", "68", "-profile:v", "high", "-level", "4.0", "-spatial_aq", "1"]
        monkeypatch.setattr(paths, "_CONF", None)

        # auto + VT 不可用 → 回退 libx264 faster 并精确对齐 profile/level
        sw_args = asm._part_video_enc_args(base_1080, encoder="auto", vt_available=False, preset="faster", crf="18")
        assert sw_args == ["-c:v", "libx264", "-preset", "faster", "-crf", "18", "-profile:v", "high", "-level", "4.0"]

        # 显式 libx264：即使本机有 VT 也强制软编
        forced_sw = asm._part_video_enc_args(base_1080, encoder="libx264", vt_available=True, preset="faster", crf="18")
        assert forced_sw == ["-c:v", "libx264", "-preset", "faster", "-crf", "18", "-profile:v", "high", "-level", "4.0"]

        # 显式 videotoolbox + 本机不可用 → 诚实报错（code=1）
        with pytest.raises(asm.AssembleError) as exc_vt:
            asm._part_video_enc_args(base_1080, encoder="videotoolbox", vt_available=False)
        assert exc_vt.value.code == 1

        # 非法 video.encoder → 参数错误（code=2）
        with pytest.raises(asm.AssembleError) as exc_bad:
            asm._part_video_enc_args(base_1080, encoder="nvenc", vt_available=True)
        assert exc_bad.value.code == 2

        # P0-1：首卷带 B 帧（has_b_frames > 0）或由 libx264 编码 → 禁止混用无 B 帧 VT，强制同源 libx264
        bframe_src = asm.base_from(EGOIST_PROBE, has_b_frames=2)
        x264_tagged = asm.base_from(EGOIST_PROBE, has_b_frames=0, video_encoder_tag="Lavc62.11.100 libx264")
        for x264_base in (bframe_src, x264_tagged):
            got = asm._part_video_enc_args(x264_base, encoder="auto", vt_available=True, preset="faster", crf="18")
            assert got[:4] == ["-c:v", "libx264", "-preset", "faster"], (x264_base, got)

        # P1-2：Extended / Constrained High / Level 1.2 & 1.3 / 非 yuv420p / 非 h264 → 自动回退 libx264
        incompats = (
            asm.Base(320, 180, "24000/1001", "yuv420p", 1, "mono", "48000", "h264", "High", 12),
            asm.Base(320, 180, "24000/1001", "yuv420p", 1, "mono", "48000", "h264", "Baseline", 13),
            asm.Base(320, 180, "24000/1001", "yuv420p", 1, "mono", "48000", "h264", "High", 13),
            asm.Base(1920, 1080, "24000/1001", "yuv420p", 2, "stereo", "48000", "h264", "Extended", 40),
            asm.Base(1920, 1080, "24000/1001", "yuv420p", 2, "stereo", "48000", "h264", "Constrained High", 40),
            asm.Base(1920, 1080, "24000/1001", "yuv420p10le", 2, "stereo", "48000", "h264", "High 10", 40),
            asm.Base(1920, 1080, "24000/1001", "yuv420p", 2, "stereo", "48000", "hevc", "Main", 120),
        )
        for incompat in incompats:
            for mode in ("auto", "videotoolbox"):
                got = asm._part_video_enc_args(incompat, encoder=mode, vt_available=True, preset="faster", crf="18")
                assert got[:4] == ["-c:v", "libx264", "-preset", "faster"], (incompat, mode, got)

        # 实测 100% 对齐的 4 个 VT profile（Main / Constrained Baseline / High / Baseline @ level>=30）
        main_30 = asm.Base(640, 360, "24000/1001", "yuv420p", 1, "mono", "48000", "h264", "Main", 30)
        assert asm._part_video_enc_args(main_30, encoder="auto", vt_available=True, vt_quality="75") == [
            "-c:v", "h264_videotoolbox", "-q:v", "75", "-profile:v", "main", "-level", "3.0", "-spatial_aq", "1",
        ]
        cb_30 = asm.Base(640, 360, "24000/1001", "yuv420p", 1, "mono", "48000", "h264", "Constrained Baseline", 30)
        assert asm._part_video_enc_args(cb_30, encoder="auto", vt_available=True, vt_quality="75") == [
            "-c:v", "h264_videotoolbox", "-q:v", "75", "-profile:v", "constrained_baseline", "-level", "3.0", "-spatial_aq", "1",
        ]
        assert asm._part_video_enc_args(cb_30, encoder="libx264", vt_available=True, preset="faster", crf="18") == [
            "-c:v", "libx264", "-preset", "faster", "-crf", "18", "-profile:v", "baseline", "-level", "3.0",
        ]
        # preset=ultrafast 对齐 High / Main 不降级为 Constrained Baseline
        uf_high = asm._part_video_enc_args(base_1080, encoder="libx264", preset="ultrafast", crf="18")
        assert "-x264-params" in uf_high and "cabac=1:8x8dct=1" in uf_high and "-level" in uf_high

        # P0-2：合集总装所有部件统一使用内置 aac 192k，绝不切 aac_at（避免 2112-sample priming 放大漂移）
        assert asm._part_audio_enc_args(base_1080, aac_at_available=True) == ["-c:a", "aac", "-b:a", "192k"]
        assert asm._part_audio_enc_args(base_1080, aac_at_available=False) == ["-c:a", "aac", "-b:a", "192k"]

    def test_P1_2_libx264_High41与ultrafast真实编码签名对齐(self, tmp_path: Path) -> None:
        # 1. 首卷为 High@4.1，libx264 回退必须精确产出 level=41
        src41 = tmp_path / "src41.mp4"
        ffmpeg("-f", "lavfi", "-i", "testsrc=size=640x360:rate=24000/1001:d=2",
               "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=2",
               "-c:v", "libx264", "-preset", "faster", "-crf", "18", "-profile:v", "high", "-level", "4.1",
               "-pix_fmt", "yuv420p", "-color_range", "tv",
               "-c:a", "aac", "-b:a", "192k", "-ac", "1", "-ar", "48000", str(src41))
        s41 = asm.probe_streams(src41, asm.default_runner)
        b41 = asm.base_from(s41, has_b_frames=2, video_encoder_tag="Lavc libx264")
        out41 = tmp_path / "out41.mp4"
        v41 = asm._part_video_enc_args(b41, encoder="libx264", preset="faster", crf="18")
        subprocess.run(asm.trim_argv(src41, out41, "1.50", b41, video_enc=v41), check=True)
        assert asm.signature(asm.probe_streams(out41, asm.default_runner)) == asm.signature(s41)

        # 2. 用户配置 video.preset=ultrafast 时，High 首卷仍必须产出 High@4.1 而非 Constrained Baseline
        out_uf = tmp_path / "out_uf.mp4"
        v_uf = asm._part_video_enc_args(b41, encoder="libx264", preset="ultrafast", crf="18")
        subprocess.run(asm.trim_argv(src41, out_uf, "1.50", b41, video_enc=v_uf), check=True)
        assert asm.signature(asm.probe_streams(out_uf, asm.default_runner)) == asm.signature(s41)

    def test_并发度选择_VT固定2路_SW按半核封顶4路(self) -> None:
        vt_enc = ["-c:v", "h264_videotoolbox", "-q:v", "75"]
        sw_enc = ["-c:v", "libx264", "-preset", "faster", "-crf", "18"]
        assert asm._assemble_workers(vt_enc, cpu_count=16) == asm.ASSEMBLE_VT_WORKERS == 2
        assert asm._assemble_workers(vt_enc, cpu_count=2) == 2
        assert asm._assemble_workers(sw_enc, cpu_count=1) == 1
        assert asm._assemble_workers(sw_enc, cpu_count=2) == 1
        assert asm._assemble_workers(sw_enc, cpu_count=4) == 2
        assert asm._assemble_workers(sw_enc, cpu_count=8) == 4
        assert asm._assemble_workers(sw_enc, cpu_count=16) == 4

    def test_P0_1与P0_2_带B帧libx264首卷走smart_splice多窗口切除_零视频DTS警告且全程内置aac(
        self, root: Path
    ) -> None:
        p = root / "data" / "episodes" / "P-p5-bf2-splice"
        v1 = p / "01-a"
        (v1 / "03-audio").mkdir(parents=True)
        (v1 / "01-topic.md").write_text("# 选题\n番: 测试番\n", encoding="utf-8")
        (v1 / "02-script.md").write_text("## 段落 1\n配音：甲。\n", encoding="utf-8")
        (v1 / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "duration": 26.0}]}), encoding="utf-8",
        )
        _make_640_video(v1 / "05-final.mp4", 26.0, use_vt=False, b_frames=2, gop=24)
        make_cover(v1 / "08-cover.jpg")

        v2 = p / "02-b"
        (v2 / "03-audio").mkdir(parents=True)
        (v2 / "01-topic.md").write_text("# 选题\n番: 测试番\n", encoding="utf-8")
        (v2 / "02-script.md").write_text(SHORT_SCRIPT, encoding="utf-8")
        (v2 / "03-audio" / "manifest.json").write_text(json.dumps(SHORT_MANIFEST), encoding="utf-8")
        _make_640_video(v2 / "05-final.mp4", 4.0, use_vt=False, b_frames=2, gop=24)
        make_cover(v2 / "08-cover.jpg")

        c = p / "00-合集"
        c.mkdir()
        (c / "01-topic.md").write_text("# 选题\n时长目标: 0.3-2分钟\n", encoding="utf-8")
        (c / "cuts.json").write_text(
            json.dumps({"volumes": {"01-a": {"remove": [[8.0, 11.0]], "tail_at": 24.0}}}),
            encoding="utf-8",
        )
        (p / "00-project.md").write_text(
            table([("01-a", "完整保留"), ("02-b", "完整保留")]),
            encoding="utf-8",
        )

        # 将 ffmpeg 日志级别抬升为 warning，捕获全部 [vost# Non-monotonic DTS 警告
        vost_dts_warnings: list[str] = []

        def capture_warnings(argv: list[str]):
            if Path(argv[0]).name == "ffmpeg" and "-loglevel" in argv:
                a = list(argv)
                a[a.index("-loglevel") + 1] = "warning"
                res = asm.default_runner(a)
                for line in (res.stderr or "").splitlines():
                    if "[vost#" in line and "Non-monotonic DTS" in line:
                        vost_dts_warnings.append(line)
                return res
            return None

        rec = Rec(hook=capture_warnings)
        assert run_main([str(p)], rec) == 0

        # 确认真正走了 smart_splice 多窗口主体拷贝，且 0 视频 DTS 警告、同源 libx264 + 内置 aac
        ff_calls = rec.ffmpeg_calls()
        assert any("-noaccurate_seek" in cmd and "-c:v" in cmd and "copy" in cmd for cmd in ff_calls)
        assert vost_dts_warnings == [], f"不应出现视频 DTS 非单调警告：{vost_dts_warnings}"
        assert not any("h264_videotoolbox" in cmd for cmd in ff_calls)
        assert not any("aac_at" in cmd for cmd in ff_calls)

    def test_微型三卷真实夹具并发合成_真并发重叠_严格保序_签名全匹配_零报错(self, root: Path) -> None:
        import threading
        from pipeline import render as _render

        p = root / "data" / "episodes" / "P-p5-parallel"
        for name, sec in (("01-a", 4.0), ("02-b", 4.0), ("03-c", 3.0)):
            v = p / name
            (v / "03-audio").mkdir(parents=True)
            (v / "01-topic.md").write_text("# 选题\n番: 测试番\n", encoding="utf-8")
            (v / "02-script.md").write_text(SHORT_SCRIPT, encoding="utf-8")
            (v / "03-audio" / "manifest.json").write_text(json.dumps(SHORT_MANIFEST), encoding="utf-8")
            _make_640_video(v / "05-final.mp4", sec, use_vt=True)
            make_cover(v / "08-cover.jpg")

        c = p / "00-合集"
        c.mkdir()
        (c / "01-topic.md").write_text("# 选题\n时长目标: 0.2-2分钟\n", encoding="utf-8")
        (c / "cuts.json").write_text(
            json.dumps({"volumes": {"02-b": {"remove": [[0.5, 1.0]], "tail_at": 2.5}}}),
            encoding="utf-8",
        )
        (p / "00-project.md").write_text(
            table([("01-a", "余韵1秒"), ("02-b", "完整保留"), ("03-c", "完整保留")]),
            encoding="utf-8",
        )

        # 用事件握手真实验证卷 1 与卷 2 并发重叠（若退化为 max_workers=1 串行，wait 必超时变红）
        part2_started = threading.Event()
        part2_done = threading.Event()
        overlapped = False

        def verify_overlap(argv: list[str]):
            nonlocal overlapped
            if Path(argv[0]).name == "ffmpeg" and argv[-1].endswith("card_part1.mp4"):
                overlapped = part2_started.wait(timeout=2.0)
                part2_done.wait(timeout=4.0)
            elif Path(argv[0]).name == "ffmpeg" and argv[-1].endswith("card_part2.mp4"):
                part2_started.set()
                res = asm.default_runner(argv)
                part2_done.set()
                return res
            return None

        rec = Rec(hook=verify_overlap)
        assert run_main([str(p)], rec) == 0
        assert overlapped, "卷 2 未在卷 1 card_part1 结束前并发启动（并发退化为串行）"

        led = json.loads((c / "04-assembly.json").read_text(encoding="utf-8"))
        assert [x["name"] for x in led["parts"]] == [
            "card_part1", "part1_trimmed", "card_part2", "part2_cut", "card_part3", "03-c",
        ]
        listing_lines = (c / "work" / "concat.txt").read_text(encoding="utf-8").splitlines()
        assert len(listing_lines) == 6
        expected_suffixes = ("card_part1.mp4'", "part1_trimmed.mp4'", "card_part2.mp4'",
                             "part2_cut.mp4'", "card_part3.mp4'", "03-c/05-final.mp4'")
        for line, suf in zip(listing_lines, expected_suffixes):
            assert line.endswith(suf), (line, suf)

        # 所有参与拼接的生成件与原卷流签名均与首卷 100% 一致
        want_sig = asm.signature(asm.probe_streams(p / "01-a" / "05-final.mp4", asm.default_runner))
        for rec_part in led["parts"]:
            got_sig = asm.signature(asm.probe_streams(Path(rec_part["path"]), asm.default_runner))
            assert got_sig == want_sig, (rec_part["name"], got_sig, want_sig)
        got_total = asm.probe_duration(c / "05-final.mp4", asm.default_runner)
        assert abs(got_total - sum(x["duration"] for x in led["parts"])) < asm.DURATION_TOLERANCE_S

        # 纯 VT 新卷在 macOS 下启用 h264_videotoolbox；所有部件统一内置 aac（零 aac_at）
        ff_calls = rec.ffmpeg_calls()
        if _render._videotoolbox_available():
            assert any("h264_videotoolbox" in cmd and "-level" in cmd and "3.0" in cmd for cmd in ff_calls)
        assert not any("aac_at" in cmd for cmd in ff_calls)

    def test_单卷失败取消兄弟卷并清理临时文件_含hud_ass与splice目录_不毁旧成片(
        self, root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        import threading

        _ensure_test_hud_fonts(root)

        p = root / "data" / "episodes" / "P-p5-fail-cancel"
        # 卷 1 带章节与净顶条（产出 part1_hud.ass），卷 2 在 card_part2 失败，卷 3 排队等待启动
        v1 = p / "01-a"
        (v1 / "03-audio").mkdir(parents=True)
        (v1 / "_agent").mkdir(parents=True)
        (v1 / "01-topic.md").write_text("# 选题\n番: 测试番\n", encoding="utf-8")
        (v1 / "02-script.md").write_text(
            "## 章节 · 01 开端\n## 段落 1\n配音：甲。\n\n"
            "## 章节 · 02 尾声\n## 音乐段 M1\n音乐: `短曲` 完整版 00:00-00:03\n状态: 前景试听，旁白停止\n过渡: 淡出\n",
            encoding="utf-8",
        )
        (v1 / "03-audio" / "manifest.json").write_text(json.dumps(SHORT_MANIFEST), encoding="utf-8")
        _make_640_video(v1 / "05-final.mp4", 4.0, use_vt=False)
        ffmpeg("-i", str(v1 / "05-final.mp4"), "-vf", "crop=640:48:0:0", "-an",
               "-c:v", "libx264", "-preset", "faster", "-crf", "18", "-pix_fmt", "yuv420p",
               "-r", "24000/1001", str(v1 / "_agent" / "hud_clean_top.mp4"))
        make_cover(v1 / "08-cover.jpg")

        for name in ("02-b", "03-c"):
            v = p / name
            (v / "03-audio").mkdir(parents=True)
            (v / "01-topic.md").write_text("# 选题\n番: 测试番\n", encoding="utf-8")
            (v / "02-script.md").write_text(SHORT_SCRIPT, encoding="utf-8")
            (v / "03-audio" / "manifest.json").write_text(json.dumps(SHORT_MANIFEST), encoding="utf-8")
            _make_640_video(v / "05-final.mp4", 4.0, use_vt=False)
            make_cover(v / "08-cover.jpg")

        c = p / "00-合集"
        c.mkdir()
        (c / "01-topic.md").write_text("# 选题\n时长目标: 0.2-2分钟\n", encoding="utf-8")
        (p / "00-project.md").write_text(
            table([("01-a", "余韵1秒"), ("02-b", "余韵1秒"), ("03-c", "余韵1秒")]),
            encoding="utf-8",
        )
        _final(p).write_bytes(b"OLD_FINAL")
        # 固定 2 路并发：确保卷 1 和卷 2 占满槽位，卷 3 排在队列后方检验 cancel()
        monkeypatch.setattr(asm, "_assemble_workers", lambda *_a, **_kw: 2)

        part2_failed = threading.Event()
        part1_hud_checked = threading.Event()

        def fail_part2_and_sync(argv: list[str]):
            if Path(argv[0]).name == "ffmpeg" and argv[-1].endswith("card_part2.mp4"):
                # 等卷 1 走到 _prepare_hud_reburn 探测净顶条后再触发卷 2 失败，测试取消拦截卷 1 重绘 + 卷 3
                part1_hud_checked.wait(timeout=3.0)
                part2_failed.set()
                return subprocess.CompletedProcess(argv, 1, "", "simulated part2 card failure")
            if Path(argv[0]).name == "ffprobe" and argv[-1].endswith("hud_clean_top.mp4"):
                res = asm.default_runner(argv)
                part1_hud_checked.set()
                part2_failed.wait(timeout=3.0)
                # 给主线程 as_completed 一点时间收到卷 2 异常并置位 cancel_ev
                import time
                time.sleep(0.15)
                return res
            return None

        # 预先造一个模拟残留 splice_part2 目录验证清理覆盖
        (c / "work" / "splice_part2").mkdir(parents=True)
        (c / "work" / "splice_part2" / "stale.mp4").write_bytes(b"x")

        rec = Rec(hook=fail_part2_and_sync)
        assert run_main([str(p), "--replace"], rec) == 1
        err = capsys.readouterr().err
        assert "card_part2" in err and "simulated part2 card failure" in err

        # 反假绿：卷 1 的后续重绘（part1_trimmed.mp4）与卷 3（card_part3.mp4）均被 cancel_ev 拦截未执行
        ff_outputs = [cmd[-1] for cmd in rec.ffmpeg_calls()]
        assert not any(out.endswith("part1_trimmed.mp4") for out in ff_outputs), ff_outputs
        assert not any(out.endswith("card_part3.mp4") for out in ff_outputs), ff_outputs

        # 本轮新建的卡、截尾、part1_hud.ass 与 splice_part* 目录均已清理，旧成片原样保留
        assert list((c / "cards").glob("card_part*.mp4")) == []
        assert list((c / "work").glob("part*_*.mp4")) == []
        assert list((c / "work").glob("part*_hud.ass")) == []
        assert not (c / "work" / "splice_part2").exists()
        assert not (c / "04-assembly.json").exists()
        assert not (c / asm.TMP_FINAL).exists()
        assert _final(p).read_bytes() == b"OLD_FINAL"

    def test_P1_1_CancelableRunner主动终止在跑兄弟子进程(self) -> None:
        import threading
        import time

        cancel_ev = threading.Event()
        runner = asm._CancelableRunner(cancel_ev)
        box: list[subprocess.CompletedProcess] = []

        def run_slow() -> None:
            # 真实慢速 ffmpeg 进程（模拟兄弟卷正在重编），应被 abort() 立即 terminate
            box.append(runner([
                ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-v", "error", "-re",
                "-f", "lavfi", "-i", "testsrc=size=160x90:rate=24:d=10", "-f", "null", "-",
            ]))

        t0 = time.monotonic()
        th = threading.Thread(target=run_slow)
        th.start()
        time.sleep(0.15)
        runner.abort()
        th.join(timeout=3.0)
        elapsed = time.monotonic() - t0
        assert not th.is_alive()
        assert elapsed < 2.0, f"兄弟 ffmpeg 未被及时终止，耗时 {elapsed:.2f}s"
        assert box and box[0].returncode != 0
        # 取消后再次提交不会再启动新子进程
        after = runner([ffmpeg_env.ffmpeg_cmd_name(), "-version"])
        assert after.returncode != 0 and "cancelled" in after.stderr

    def test_自证硬解失败回退软解复核_假硬解故障放行_真坏片定罪(self, root: Path) -> None:
        p = make_project(root, name="P-p5-hwdec")
        valid_mp4 = p / "01-a" / "05-final.mp4"

        # Case A：正常片，但硬解返回驱动 quirk 报错 → 自动回退纯软解复跑并通过
        logs_a: list[str] = []

        def quirk_hwdec(argv: list[str]):
            if Path(argv[0]).name == "ffmpeg" and "-hwaccel" in argv and "videotoolbox" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "VTDecompressionSession quirk error")
            return None

        rec_a = Rec(hook=quirk_hwdec)
        asm._verify_decode(valid_mp4, rec_a, use_hwaccel=True, log=logs_a.append)
        dec_calls_a = rec_a.ffmpeg_calls()
        assert len(dec_calls_a) == 2
        assert "-hwaccel" in dec_calls_a[0] and "videotoolbox" in dec_calls_a[0]
        assert "-hwaccel" not in dec_calls_a[1]
        assert any("回退软件解码复核" in m for m in logs_a)

        # Case B：真损坏成片（尾部截断 300 字节）→ 硬解报错 → 回退软解同样报错 → 诚实抛 AssembleError(1)
        broken_mp4 = p / "broken.mp4"
        broken_mp4.write_bytes(valid_mp4.read_bytes()[:-300])
        logs_b: list[str] = []
        rec_b = Rec()
        with pytest.raises(asm.AssembleError) as exc_b:
            asm._verify_decode(broken_mp4, rec_b, use_hwaccel=True, log=logs_b.append)
        assert exc_b.value.code == 1 and "全片解码有报错" in str(exc_b.value)
        dec_calls_b = rec_b.ffmpeg_calls()
        assert len(dec_calls_b) == 2
        assert "-hwaccel" in dec_calls_b[0] and "-hwaccel" not in dec_calls_b[1]

        # Case C：无硬解环境（use_hwaccel=False）→ 仅跑 1 次纯软解
        rec_c = Rec()
        asm._verify_decode(valid_mp4, rec_c, use_hwaccel=False)
        assert len(rec_c.ffmpeg_calls()) == 1 and "-hwaccel" not in rec_c.ffmpeg_calls()[0]



