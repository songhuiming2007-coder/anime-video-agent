"""review.py 渲染逻辑（ADR-0004 新字段展示）。

不碰 build()（会真的抽帧）——只测被提取出来的纯函数：
集号 + 降级链标记、在场分标签、缩略图文件名。前两个是人审界面上唯一能
看到的「集号有没有锁对」「在场分是检出还是漏检」的地方，展示错了等于
人审没看到关键信息（又是静默失败）。第三个测的是缓存键对不对——
2026-08-10 踩过：文件名只按 (段号, clip 序号) 编号，换排片只改 start
不改序号时，`_frames()` 的 `if not p.exists()` 会把旧图当成最新的直接
复用，人审看到的是上一版画面且没有任何报错。
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from pipeline import align, ffmpeg_env, review
from pipeline.review import (
    REVIEW_BATCH_GAP_S,
    REVIEW_BATCH_MAX_SPAN_S,
    THUMB_Q,
    THUMB_W,
    ThumbBatch,
    ThumbSlot,
    _build_batch_cmd,
    _build_single_cmd,
    _clip_ep,
    _ep_label,
    _extract_thumb_batch,
    _grab_single,
    _match_batch_outputs,
    _parse_showinfo_pts,
    _plan_thumb_batches,
    _presence_txt,
    _thumb_path,
    approve,
)


class TestEpLabel:
    def test_no_episode_blank(self):
        assert _ep_label({}) == ""
        assert _ep_label({"episode": None}) == ""

    def test_episode_only(self):
        out = _ep_label({"episode": "S01E08"})
        assert "S01E08" in out and "集" in out
        assert "→" not in out

    def test_fell_back_season(self):
        out = _ep_label({"episode": "S01E08", "ep_fell_back": True, "ep_scope": 1})
        assert "→季内检索" in out and "→全空间检索" not in out

    def test_fell_back_global(self):
        out = _ep_label({"episode": "S01E08", "ep_fell_back": True, "ep_scope": 2})
        assert "→全空间检索" in out and "→季内检索" not in out

    def test_escapes_episode(self):
        # 集号来自稿件解析，含 < > 只会来自写错的稿件；不转义会注入 HTML
        out = _ep_label({"episode": "S01E<1>"})
        assert "<b>S01E<1></b>" not in out


class TestPresenceTxt:
    def test_none_blank(self):
        # 场景段没有在场分，显示空白而不是「在场 0」（0 = 有语义的未检出）
        assert _presence_txt(None) == ""

    def test_zero_flag(self):
        # 未检出：垫底是排片时故意放的，但必须让人看到「这段未必有那个人」。
        # 精确匹配不是 in——漏检显示成「在场 0.00」也含「在场 0」子串，
        # in 会把变异后的错误展示放过去（变异检验抓到的）
        assert _presence_txt(0.0) == '<span class="flag">在场 0</span>'

    def test_positive_two_decimals(self):
        # 0.976 → 0.98 是向上舍入；0.995 不测——它在二进制浮点里是
        # 0.99499…，格式化只会给 0.99，是浮点表示问题不是展示问题
        assert _presence_txt(0.973) == " · 在场 0.97"
        assert _presence_txt(0.976) == " · 在场 0.98"


class TestApprove:
    """approve() 是段级不变量的第一道闸（B4）：违例不许拷成 approved 版。"""

    def _write(self, episode: Path, *, seg_dur: float, clip_durs: list[float]):
        clips = {"segments": [{
            "index": 1, "status": "ok",
            "clips": [{"dur": d} for d in clip_durs],
        }]}
        (episode / "04-clips.json").write_text(
            json.dumps(clips, ensure_ascii=False), encoding="utf-8")
        audio_dir = episode / "03-audio"
        audio_dir.mkdir()
        manifest = {"segments": [{"index": 1, "duration": seg_dur}]}
        (audio_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        (episode / "04-review.html").write_text("<html></html>", encoding="utf-8")   # D74④

    def test_对齐则拷贝成功(self, tmp_path):
        self._write(tmp_path, seg_dur=6.0, clip_durs=[3.0, 3.0])
        dest = approve(tmp_path)
        assert dest == tmp_path / "04-clips.approved.json"
        assert json.loads(dest.read_text(encoding="utf-8")) == \
            json.loads((tmp_path / "04-clips.json").read_text(encoding="utf-8"))

    def test_违例则拒绝且不拷贝(self, tmp_path):
        # 6.0 画面 vs 6.4 配音，差 0.4s > SEG_TOL——不许先拷再报
        self._write(tmp_path, seg_dur=6.4, clip_durs=[3.0, 3.0])
        with pytest.raises(SystemExit, match="段级时长不对齐"):
            approve(tmp_path)
        assert not (tmp_path / "04-clips.approved.json").exists()


class TestThumbPath:
    SRC_A = "data/library/raw/anime/SP01.mp4"
    SRC_B = "data/library/raw/anime/SP02.mp4"
    SRC_PATCH_SAME_NAME = "data/episodes/ep1/04-patch/SP01.mp4"

    def test_same_content_same_name(self):
        # 同一片源同起止秒数，重跑要能稳定命中旧图缓存——这就是缓存存在的意义，不能测没了
        a = _thumb_path(Path("/x"), "s04c1", 525.61, 7.479, 0, self.SRC_A)
        b = _thumb_path(Path("/x"), "s04c1", 525.61, 7.479, 0, Path(self.SRC_A))
        c = _thumb_path(Path("/x"), "s04c1", 525.61, 7.479, 0, "data/library//raw/anime/./SP01.mp4")
        assert a == b == c

    def test_start_change_changes_name(self):
        # 换排片最常改的就是 start——文件名必须跟着变，
        # 否则旧缩略图会被 `if not p.exists()` 当成最新的直接复用
        a = _thumb_path(Path("/x"), "s04c1", 625.0, 7.479, 0, self.SRC_A)
        b = _thumb_path(Path("/x"), "s04c1", 525.61, 7.479, 0, self.SRC_A)
        assert a != b

    def test_dur_change_changes_name(self):
        # dur 决定中点/出点帧落在哪一秒，同样得反映进文件名，
        # 不然只改 dur 也会撞上同一个陈旧缓存问题
        a = _thumb_path(Path("/x"), "s04c1", 525.61, 7.479, 1, self.SRC_A)
        b = _thumb_path(Path("/x"), "s04c1", 525.61, 5.0, 1, self.SRC_A)
        assert a != b

    def test_cross_sp_source_change_same_start_dur_changes_name(self):
        """D183：跨 SP 换源（即使 tag/start/dur/n 完全相同）必须产出不同缓存路径，绝不撞缓存。"""
        a = _thumb_path(Path("/x"), "s04c1", 12.50, 4.00, 0, self.SRC_A)
        b = _thumb_path(Path("/x"), "s04c1", 12.50, 4.00, 0, self.SRC_B)
        assert a != b

    def test_cross_pool_same_basename_changes_name(self):
        """D183：主库与补丁池含同名 SP01.mp4 时，按完整归一化路径哈希仍必区分。"""
        a = _thumb_path(Path("/x"), "s04c1", 12.50, 4.00, 0, self.SRC_A)
        b = _thumb_path(Path("/x"), "s04c1", 12.50, 4.00, 0, self.SRC_PATCH_SAME_NAME)
        assert a != b

    def test_inplace_overwrite_source_fp_changes_name(self):
        """P2-3：同一路径片源被原地覆写（size/mtime_ns 变化）时，缓存路径随之变化；指纹未变则稳定命中。"""
        a = _thumb_path(Path("/x"), "s04c1", 12.50, 4.00, 0, self.SRC_A, source_fp=(1000, 100))
        b = _thumb_path(Path("/x"), "s04c1", 12.50, 4.00, 0, self.SRC_A, source_fp=(1000, 100))
        c = _thumb_path(Path("/x"), "s04c1", 12.50, 4.00, 0, self.SRC_A, source_fp=(2048, 200))
        assert a == b
        assert a != c

    def test_none_source_matches_empty_source(self):
        """P2-3：source=None 与 source='' 归一化一致，不把字面量 'None' 当片源路径。"""
        assert _thumb_path(Path("/x"), "s04c1", 1.0, 2.0, 0, None) == _thumb_path(Path("/x"), "s04c1", 1.0, 2.0, 0, "")

    def test_frames_wires_source_and_fp_cache_and_handles_missing_source(self, tmp_path):
        """P2-3 / P2-4：零 mock 验证 `_frames` 确实向 `_thumb_path` 传入 `source` 与 `source_fp`，且缺 `source` 不抛 KeyError。"""
        # 1. 缺 source 键 → 返回空列表而不裸抛 KeyError
        assert review.extract_frames({"start": 1.0, "dur": 4.0}, tmp_path, "s01c0") == []

        # 2. 真实片源文件预置缓存：命中精确 (source, source_fp) 路径即零 ffmpeg 直接返回 3 张图
        src = tmp_path / "SP01.mp4"
        src.write_bytes(b"fake-v1")
        st = src.stat()
        fp = (st.st_size, st.st_mtime_ns)
        thumbs_dir = tmp_path / "thumbs"
        thumbs_dir.mkdir()
        expected = []
        for n in range(3):
            p = _thumb_path(thumbs_dir, "s01c0", 10.0, 4.0, n, src, source_fp=fp)
            p.write_bytes(b"jpg")
            expected.append(p)
        got = review.extract_frames({"source": str(src), "start": 10.0, "dur": 4.0}, thumbs_dir, "s01c0")
        assert got == expected


class TestClipEp:
    """抽检页片段的集号标签兜底（2026-08-18 复盘③）：手工补的片段只有
    source/start/dur，裸取 season/episode 会让整页 KeyError。"""

    def test_机器产物照常(self):
        assert _clip_ep({"season": 1, "episode": 8}) == "S01E08"

    def test_缺键退文件名(self):
        assert _clip_ep({"source": "data/library/raw/某番/[08].mkv"}) == "[08].mkv"

    def test_连source都没有不崩(self):
        assert _clip_ep({}) == "?"


class TestApproveNeedsReviewPage:
    """D74④：没审看页不许批；页比排片旧只警告。"""

    def _write(self, episode: Path) -> None:
        (episode / "04-clips.json").write_text(json.dumps({"segments": [
            {"index": 1, "status": "ok", "clips": [{"dur": 6.0}]}]}), encoding="utf-8")
        (episode / "03-audio").mkdir()
        (episode / "03-audio" / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "duration": 6.0}]}), encoding="utf-8")

    def test_没有审看页拒批且不写批准文件(self, tmp_path):
        self._write(tmp_path)
        with pytest.raises(SystemExit, match="还没有审看页 04-review.html"):
            approve(tmp_path)
        assert not (tmp_path / "04-clips.approved.json").exists()

    def test_审看页过期只警告照批(self, tmp_path, capsys):
        self._write(tmp_path)
        page = tmp_path / "04-review.html"
        page.write_text("<html></html>", encoding="utf-8")
        old = (tmp_path / "04-clips.json").stat().st_mtime_ns - 10_000_000_000
        os.utime(page, ns=(old, old))
        assert approve(tmp_path).exists()
        assert "比 04-clips.json 旧" in capsys.readouterr().err

    def test_审看页新于排片不警告(self, tmp_path, capsys):
        self._write(tmp_path)
        (tmp_path / "04-review.html").write_text("<html></html>", encoding="utf-8")
        assert approve(tmp_path).exists()
        assert "WARN" not in capsys.readouterr().err


class TestPatchApproveGate:
    """Spec §4.4 闸 3 & §5：补丁段标记与 approve 二次确认。"""

    def _write_patch_episode(self, episode: Path, is_anchor: bool = False):
        if is_anchor:
            # 锚点补丁段：无 via="patch-rescue"，但 clip 的 anime 指向补丁池
            clip = {"dur": 6.0, "anime": "my-patch"}
            seg = {"index": 1, "status": "ok", "channel": "anchor", "clips": [clip]}
        else:
            clip = {"dur": 6.0, "anime": "test"}
            seg = {"index": 1, "status": "ok", "via": "patch-rescue", "clips": [clip]}

        (episode / "04-clips.json").write_text(
            json.dumps({"segments": [seg]}, ensure_ascii=False), encoding="utf-8"
        )
        audio_dir = episode / "03-audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        (audio_dir / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "duration": 6.0}]}, ensure_ascii=False),
            encoding="utf-8"
        )
        (episode / "04-review.html").write_text("<html></html>", encoding="utf-8")   # D74④
        patch_dir = episode / "04-patch"
        patch_dir.mkdir(parents=True, exist_ok=True)
        (patch_dir / "pool.json").write_text(
            json.dumps({"pool": "my-patch", "assets": {}}), encoding="utf-8"
        )

    def test_存在补丁段且未确认时提示并可拒绝(self, tmp_path, monkeypatch):
        self._write_patch_episode(tmp_path, is_anchor=False)
        monkeypatch.setattr(review, "_interactive", lambda: True)
        monkeypatch.setattr("builtins.input", lambda prompt: "n")
        with pytest.raises(SystemExit, match="存在未人工核对的补丁段"):
            approve(tmp_path)

    def test_存在补丁段且确认后批准(self, tmp_path, monkeypatch):
        self._write_patch_episode(tmp_path, is_anchor=False)
        monkeypatch.setattr(review, "_interactive", lambda: True)
        monkeypatch.setattr("builtins.input", lambda prompt: "y")
        dest = approve(tmp_path)
        assert dest.exists()

    def test_锚点补丁段无via也触发二次确认(self, tmp_path, monkeypatch):
        # 闸 3 核心用例：锚点补丁段无 via，必须由 anime == 补丁池名 捕获
        self._write_patch_episode(tmp_path, is_anchor=True)
        monkeypatch.setattr(review, "_interactive", lambda: True)
        monkeypatch.setattr("builtins.input", lambda prompt: "n")
        with pytest.raises(SystemExit, match="存在未人工核对的补丁段"):
            approve(tmp_path)

    def test_没有终端可作答时说清楚怎么过_不再EOFError(self, tmp_path, monkeypatch):
        """2026-10-13 桌面端批准 05 崩在 input() 的 EOFError：按钮没带 --confirm-patch、也没有终端。
        变异：去掉 _interactive 分支 → input() 在 pytest 的 stdin 上抛 OSError/EOFError，本条红。"""
        self._write_patch_episode(tmp_path, is_anchor=False)
        monkeypatch.setattr(review, "_interactive", lambda: False)
        with pytest.raises(SystemExit, match=r"(?s)补丁段（段号：1）.*--confirm-patch") as e:
            approve(tmp_path)
        assert "桌面端" in str(e.value)
        assert not (tmp_path / "04-clips.approved.json").exists()

    def test_patch_segments只读查询(self, tmp_path):
        self._write_patch_episode(tmp_path, is_anchor=True)
        before = (tmp_path / "04-clips.json").read_bytes()
        assert review.patch_segment_indices(tmp_path) == [1]
        assert (tmp_path / "04-clips.json").read_bytes() == before
        assert not (tmp_path / "04-clips.approved.json").exists()

    def test_confirm_patch参数可免确认(self, tmp_path):
        self._write_patch_episode(tmp_path, is_anchor=True)
        dest = approve(tmp_path, confirm_patch=True)
        assert dest.exists()


class TestApproveExpectFingerprint:
    """T20（Spec 3 §4.5 S3-R9 / S3-R9a / C.2）：解封物原子核验。

    变体覆盖 MUT-20 / MUT-21 / MUT-24 / MUT-28。
    """

    def _make_clips_episode(self, ep: Path, *, start: float = 10.0) -> Path:
        ep.mkdir(parents=True, exist_ok=True)
        clips = {
            "anime": "TestAnime",
            "segments": [
                {
                    "index": 1,
                    "status": "ok",
                    "clips": [{"season": 1, "episode": 1, "start": start, "dur": 6.0}],
                }
            ],
        }
        (ep / "04-clips.json").write_text(
            json.dumps(clips, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        audio_dir = ep / "03-audio"
        audio_dir.mkdir(exist_ok=True)
        (audio_dir / "manifest.json").write_text(
            json.dumps({"segments": [{"index": 1, "duration": 6.0}]}), encoding="utf-8"
        )
        (ep / "04-review.html").write_text("<html></html>", encoding="utf-8")   # D74④
        return ep / "04-clips.json"

    def _fingerprint(self, src: Path) -> tuple[int, int, int]:
        st = src.stat()
        return (st.st_size, st.st_mtime_ns, st.st_atime_ns)

    def test_expect_不符则不写批准文件(self, tmp_path):
        """①（MUT-20）：expect 与当前 04-clips.json 不符 → 退出 1，approved 不存在。"""
        src = self._make_clips_episode(tmp_path)
        size, mtime_ns, atime_ns = self._fingerprint(src)
        dest = tmp_path / "04-clips.approved.json"

        with pytest.raises(SystemExit) as exc_size:
            approve(tmp_path, expect=(size + 1, mtime_ns))
        assert "已不是审阅时的版本" in str(exc_size.value)
        assert not dest.exists()

        with pytest.raises(SystemExit) as exc_mtime:
            approve(tmp_path, expect=(size, mtime_ns + 1))
        assert "已不是审阅时的版本" in str(exc_mtime.value)
        assert not dest.exists()

    def test_expect_相符则字节与_mtime_一致(self, tmp_path):
        """②：相符 → 解封物与源字节相等、st_mtime_ns 相等。"""
        src = self._make_clips_episode(tmp_path)
        size, mtime_ns, _ = self._fingerprint(src)
        dest = approve(tmp_path, expect=(size, mtime_ns))
        assert dest == tmp_path / "04-clips.approved.json"
        assert dest.read_bytes() == src.read_bytes()
        assert dest.stat().st_mtime_ns == mtime_ns

    def test_读取期间改写成_F2_仍写_F1(self, tmp_path, monkeypatch):
        """③（MUT-21 / C.7）：段级校验时源文件已被改成段级对齐的 F2 → 解封物仍是 F1。"""
        src = self._make_clips_episode(tmp_path, start=10.0)
        f1_bytes = src.read_bytes()
        size, mtime_ns, _ = self._fingerprint(src)
        orig_verify = review.verify_alignment

        def _verify_after_rewrite(segments, audio):
            # F2：段级内容与 F1 不同（start 变了），但仍段级对齐；字节数不变
            data = json.loads(src.read_text(encoding="utf-8"))
            data["segments"][0]["clips"][0]["start"] = 20.0
            src.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            assert len(src.read_bytes()) == size
            return orig_verify(segments, audio)

        monkeypatch.setattr(review, "verify_alignment", _verify_after_rewrite)
        dest = approve(tmp_path, expect=(size, mtime_ns))
        assert dest.read_bytes() == f1_bytes
        assert align.has_clips_approved_diff(tmp_path) is True

    def test_不给_expect_时行为与现状一致(self, tmp_path):
        """④：不给 expect → 与 copy2 逐字节、逐 mtime 一致。"""
        src = self._make_clips_episode(tmp_path)
        before = self._fingerprint(src)
        dest = approve(tmp_path)
        assert dest.read_bytes() == src.read_bytes()
        assert dest.stat().st_mtime_ns == before[1]

    def test_expect_经等号形式可注入期目录(self, tmp_path):
        """⑤：`--expect-*` 必须用等号形式，否则 validate_pipeline_command 不再注入期目录。"""
        from pipeline.agent.tools import sys_python, validate_pipeline_command

        self._make_clips_episode(tmp_path)
        ok, msg, argv = validate_pipeline_command(
            ["review", "--approve", "--expect-size=100", "--expect-mtime-ns=200"],
            ep_dir=tmp_path,
        )
        assert ok, msg
        assert argv == [
            sys_python(), "-m", "pipeline.review", str(tmp_path.resolve()),
            "--approve", "--expect-size=100", "--expect-mtime-ns=200",
        ]

        # 空格形式：D53 起 --expect-size 已登记为带值旗标（PIPELINE_VALUED_FLAGS），值不再被当成
        # 位置参数，期目录照样注入。改前这里断言「不注入」，记录的正是那笔漏登记的旧债
        ok2, _msg2, argv2 = validate_pipeline_command(
            ["review", "--approve", "--expect-size", "100"],
            ep_dir=tmp_path,
        )
        assert ok2
        assert argv2 == [
            sys_python(), "-m", "pipeline.review", str(tmp_path.resolve()),
            "--approve", "--expect-size", "100",
        ]

    def test_同长度原地覆写被二次_fstat_拦下(self, tmp_path, monkeypatch):
        """⑥（MUT-24）：同长度原地覆写为段级对齐的 F2 → 退出 1、不写文件。"""
        src = self._make_clips_episode(tmp_path, start=10.0)
        dest = tmp_path / "04-clips.approved.json"
        size, mtime_ns, _ = self._fingerprint(src)
        orig_read_all = review._read_all

        def _read_after_inplace_rewrite(f):
            time.sleep(0.01)
            data = json.loads(src.read_text(encoding="utf-8"))
            data["segments"][0]["clips"][0]["start"] = 20.0
            src.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            assert src.stat().st_size == size
            return orig_read_all(f)

        monkeypatch.setattr(review, "_read_all", _read_after_inplace_rewrite)
        with pytest.raises(SystemExit) as exc:
            approve(tmp_path, expect=(size, mtime_ns))
        assert "在读取期间被改写" in str(exc.value)
        assert not dest.exists()

    def test_同长度原地覆写_字节数变化也拦下(self, tmp_path, monkeypatch):
        """⑥ 变体：F2 字节数不同 → 同样退出 1、不写文件。"""
        src = self._make_clips_episode(tmp_path, start=10.0)
        dest = tmp_path / "04-clips.approved.json"
        size, mtime_ns, _ = self._fingerprint(src)
        orig_read_all = review._read_all

        def _read_after_longer_rewrite(f):
            data = json.loads(src.read_text(encoding="utf-8"))
            data["extra_note"] = "a much longer note to change the byte count"
            src.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            assert src.stat().st_size != size
            return orig_read_all(f)

        monkeypatch.setattr(review, "_read_all", _read_after_longer_rewrite)
        with pytest.raises(SystemExit) as exc:
            approve(tmp_path, expect=(size, mtime_ns))
        assert "在读取期间被改写" in str(exc.value)
        assert not dest.exists()

    def test_mtime_回拨也被_ctime_拦下(self, tmp_path, monkeypatch):
        """⑦（MUT-28 / C.2）：同长度原地覆写后 os.utime 回拨 mtime → 退出 1、不写文件。"""
        src = self._make_clips_episode(tmp_path, start=10.0)
        dest = tmp_path / "04-clips.approved.json"
        st_before = src.stat()
        orig_read_all = review._read_all

        def _read_after_utime_rollback(f):
            time.sleep(0.01)
            data = json.loads(src.read_text(encoding="utf-8"))
            data["segments"][0]["clips"][0]["start"] = 20.0
            src.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.utime(src, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
            st_after = src.stat()
            assert st_after.st_size == st_before.st_size
            assert st_after.st_mtime_ns == st_before.st_mtime_ns
            assert st_after.st_ctime_ns != st_before.st_ctime_ns
            return orig_read_all(f)

        monkeypatch.setattr(review, "_read_all", _read_after_utime_rollback)
        with pytest.raises(SystemExit) as exc:
            approve(tmp_path, expect=(st_before.st_size, st_before.st_mtime_ns))
        assert "在读取期间被改写" in str(exc.value)
        assert not dest.exists()


def _make_lavfi_video(dest: Path, duration: float = 6.0, *, fps: str = "24000/1001", size: str = "640x360") -> Path:
    """生成带帧号与时间码/色彩变化的微型真实视频（不 mock ffmpeg）。"""
    if not shutil.which("ffmpeg"):
        pytest.skip("需要 ffmpeg")
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={fps}:duration={duration:.2f}",
            "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast",
            "-bf", "2", "-g", "48", str(dest),
        ],
        check=True, capture_output=True,
    )
    return dest


class TestPlanThumbBatches:
    """Perf v2 P2：`_plan_thumb_batches` 纯函数分批规划边界与去重。"""

    def test_same_source_nearby_merged_and_sorted(self, tmp_path):
        """同源近邻（含等价路径写法、乱序输入）合为同一批并按时间升序排列。"""
        tasks = [
            ("/vid/ep01.mkv", 14.0, tmp_path / "c.jpg"),
            ("/vid//./ep01.mkv", 10.4, tmp_path / "a.jpg"),
            ("/vid/ep01.mkv", 12.2, tmp_path / "b.jpg"),
        ]
        batches = _plan_thumb_batches(tasks)
        assert len(batches) == 1
        assert batches[0].source == "/vid/ep01.mkv"
        assert [(s.t, s.dests) for s in batches[0].slots] == [
            (10.4, (tmp_path / "a.jpg",)),
            (12.2, (tmp_path / "b.jpg",)),
            (14.0, (tmp_path / "c.jpg",)),
        ]

    def test_split_when_exceeds_max_gap(self, tmp_path):
        """相邻间隔 == REVIEW_BATCH_GAP_S 合并，超出 REVIEW_BATCH_GAP_S 自动拆批。"""
        gap = REVIEW_BATCH_GAP_S
        tasks = [
            ("/vid/ep01.mkv", 10.0, tmp_path / "a.jpg"),
            ("/vid/ep01.mkv", 10.0 + gap, tmp_path / "b.jpg"),          # 刚好等于上限：合并
            ("/vid/ep01.mkv", 10.0 + 2 * gap + 0.01, tmp_path / "c.jpg"),  # 超出 0.01s：拆批
        ]
        batches = _plan_thumb_batches(tasks)
        assert [[s.t for s in b.slots] for b in batches] == [
            [10.0, 10.0 + gap],
            [10.0 + 2 * gap + 0.01],
        ]

    def test_split_when_exceeds_max_span(self, tmp_path):
        """相邻间隔都 <= REVIEW_BATCH_GAP_S，但总跨度超过 REVIEW_BATCH_MAX_SPAN_S 必须拆批。"""
        # 每步 +10s（<=12s）：0, 10, 20, 30, 40 共跨度 40s（<=45s）合一批；50s 跨度 50s>45s 拆新批
        assert REVIEW_BATCH_MAX_SPAN_S == 45.0
        tasks = [("/vid/ep01.mkv", float(t), tmp_path / f"f{t}.jpg") for t in (0, 10, 20, 30, 40, 50, 60)]
        batches = _plan_thumb_batches(tasks)
        assert [[s.t for s in b.slots] for b in batches] == [
            [0.0, 10.0, 20.0, 30.0, 40.0],
            [50.0, 60.0],
        ]

    def test_cross_source_never_mixed(self, tmp_path):
        """不同片源即使时间戳完全相同，也绝不混入同一批。"""
        tasks = [
            ("/vid/ep01.mkv", 10.0, tmp_path / "a1.jpg"),
            ("/vid/ep02.mkv", 10.0, tmp_path / "b1.jpg"),
            ("/vid/ep01.mkv", 12.0, tmp_path / "a2.jpg"),
            ("/vid/ep02.mkv", 12.0, tmp_path / "b2.jpg"),
        ]
        batches = _plan_thumb_batches(tasks)
        assert len(batches) == 2
        assert batches[0].source == "/vid/ep01.mkv"
        assert [s.t for s in batches[0].slots] == [10.0, 12.0]
        assert batches[1].source == "/vid/ep02.mkv"
        assert [s.t for s in batches[1].slots] == [10.0, 12.0]

    def test_existing_cache_skipped(self, tmp_path):
        """已落盘缩略图 0 开销跳过，仅规划缺失点；全命中返回空列表。"""
        cached = tmp_path / "cached.jpg"
        cached.write_bytes(b"already-there")
        missing = tmp_path / "missing.jpg"
        batches = _plan_thumb_batches([
            ("/vid/ep01.mkv", 5.0, cached),
            ("/vid/ep01.mkv", 7.0, missing),
        ])
        assert len(batches) == 1
        assert batches[0].slots == (ThumbSlot(7.0, (missing,)),)
        assert _plan_thumb_batches([("/vid/ep01.mkv", 5.0, cached)]) == []

    def test_duplicate_dest_and_coincident_timestamps_and_boundaries(self, tmp_path):
        """重复 dest 去重；不同 dest 但重合/极近时间点合并同槽不串帧；负时间钳 0；空源跳过。"""
        d1, d2, d3, d4 = (tmp_path / f"d{i}.jpg" for i in range(1, 5))
        tasks = [
            ("", 5.0, tmp_path / "empty_src.jpg"),      # 空源跳过
            ("/vid/ep01.mkv", -0.5, d1),                # 负时间钳到 0.0
            ("/vid/ep01.mkv", 10.00, d2),
            ("/vid/ep01.mkv", 10.00, d2),               # 完全重复 dest 去重
            ("/vid/ep01.mkv", 10.03, d3),               # 距 10.00 仅 30ms <= dedup_eps：合槽共享抽帧
            ("/vid/ep01.mkv", 10.07, d4),               # 距槽首 10.00 为 70ms > 50ms：不滚雪球，独立成槽
        ]
        batches = _plan_thumb_batches(tasks)
        assert len(batches) == 1
        assert batches[0].slots == (
            ThumbSlot(0.0, (d1,)),
            ThumbSlot(10.0, (d2, d3)),
            ThumbSlot(10.07, (d4,)),
        )

    def test_split_when_exceeds_max_slots(self, tmp_path):
        """同源近邻但超过 max_slots 上限时自动拆批，防止 select 表达式无限增长。"""
        tasks = [("/vid/ep01.mkv", float(t), tmp_path / f"s{t}.jpg") for t in (1, 2, 3)]
        batches = _plan_thumb_batches(tasks, max_slots=2)
        assert [[s.t for s in b.slots] for b in batches] == [[1.0, 2.0], [3.0]]


class TestBatchCmdAndMatching:
    """批抽命令构造与 `showinfo` 实得时间戳对齐纯函数校验。"""

    def test_build_single_cmd_keeps_scale_and_quality(self, tmp_path):
        out = tmp_path / "one.jpg"
        cmd = _build_single_cmd("/vid/ep01.mkv", 12.3456, out)
        assert Path(cmd[0]).name == "ffmpeg" and cmd[1:4] == ["-nostdin", "-v", "error"]
        assert cmd[cmd.index("-ss") + 1] == "12.346"
        assert cmd[cmd.index("-i") + 1] == "/vid/ep01.mkv"
        assert cmd[cmd.index("-map") + 1] == "0:V:0"
        assert cmd[cmd.index("-frames:v") + 1] == "1"
        assert cmd[cmd.index("-vf") + 1] == f"scale={THUMB_W}:-2"
        assert cmd[cmd.index("-q:v") + 1] == THUMB_Q
        assert cmd[-1] == str(out)
        # 负时间钳到 0.000
        cmd_neg = _build_single_cmd("/vid/ep01.mkv", -2.0, out)
        assert cmd_neg[cmd_neg.index("-ss") + 1] == "0.000"

    def test_build_batch_cmd_structure_and_single_slot_rejected(self, tmp_path):
        batch = ThumbBatch(
            "/vid/ep01.mkv",
            (
                ThumbSlot(10.0, (tmp_path / "a.jpg",)),
                ThumbSlot(12.5, (tmp_path / "b.jpg",)),
                ThumbSlot(15.0, (tmp_path / "c.jpg",)),
            ),
        )
        pat = tmp_path / "%04d.jpg"
        cmd = _build_batch_cmd(batch, pat)
        assert cmd[cmd.index("-ss") + 1] == "10.000"
        assert float(cmd[cmd.index("-t") + 1]) == pytest.approx(5.0 + review.REVIEW_BATCH_PAD_S)
        assert cmd[cmd.index("-i") + 1] == "/vid/ep01.mkv"
        assert cmd[cmd.index("-map") + 1] == "0:V:0"
        assert "-an" in cmd and "-sn" in cmd
        assert cmd[cmd.index("-fps_mode") + 1] == "passthrough"
        assert cmd[cmd.index("-frames:v") + 1] == "3"
        assert cmd[cmd.index("-q:v") + 1] == THUMB_Q
        vf = cmd[cmd.index("-vf") + 1]
        assert "isnan(prev_selected_t)" in vf
        assert "(gte(t,2.5000)*lt(prev_selected_t,2.5000))" in vf
        assert "(gte(t,5.0000)*lt(prev_selected_t,5.0000))" in vf
        assert f",showinfo,scale={THUMB_W}:-2" in vf
        assert cmd[-1] == str(pat)

        single = ThumbBatch("/vid/ep01.mkv", (ThumbSlot(10.0, (tmp_path / "a.jpg",)),))
        with pytest.raises(ValueError):
            _build_batch_cmd(single, pat)

    def test_parse_showinfo_and_match_outputs_prevents_shift(self, tmp_path):
        stderr = (
            "[Parsed_showinfo_1 @ 0x1] n:   0 pts:  500 pts_time:0.02100 fmt:yuv420p\n"
            "[Parsed_showinfo_1 @ 0x1] malformed pts_time:+ pts_time:. fmt:yuv420p\n"
            "[Parsed_showinfo_1 @ 0x1] n:   1 pts: 4000 pts_time:4.16000 fmt:yuv420p\n"
        )
        pts = _parse_showinfo_pts(stderr)
        assert pts == pytest.approx([0.021, 4.16])
        f0, f1 = tmp_path / "0001.jpg", tmp_path / "0002.jpg"
        # 3 个槽 [0.0, 2.0, 4.15] 中间槽 2.0 缺失：绝不能把 4.16 错位贴到槽 1，必须精准落到槽 2
        matched = _match_batch_outputs([0.0, 2.0, 4.15], pts, [f0, f1])
        assert matched == {0: f0, 2: f1}
        # 偏移过大拒贴
        assert _match_batch_outputs([0.0, 2.0], [0.01, 2.9], [f0, f1]) == {0: f0}
        # 文件数与 pts 数不匹配直接放弃（交由单点回退）
        assert _match_batch_outputs([0.0, 2.0], [0.01], [f0, f1]) == {}


class TestBatchExtractionEndToEnd:
    """真实 lavfi 合成视频端到端核对（零 mock ffmpeg）：画质、顺序、真实进程数与单点回退。"""

    def test_batch_matches_single_grab_and_leaves_no_temp_files(self, tmp_path, monkeypatch):
        """真实视频批抽仅启 1 次 ffmpeg、0 次单点回退，产出数量/尺寸/像素与单点一致且无残留。"""
        vid = _make_lavfi_video(tmp_path / "src.mp4", duration=7.0)
        ts = [0.6, 1.8, 3.1, 4.4, 5.7]

        ref_dir = tmp_path / "ref"
        batch_dir = tmp_path / "batch"
        ref_dir.mkdir()
        batch_dir.mkdir()

        ref_paths = [ref_dir / f"r{i}.jpg" for i in range(len(ts))]
        for t, p in zip(ts, ref_paths):
            assert _grab_single(str(vid), t, p)

        # 同时测试重合时间戳（t=1.8 对应两个不同目标文件）1 对 1 准确不串帧
        dup_dest = batch_dir / "b1_dup.jpg"
        batch_paths = [batch_dir / f"b{i}.jpg" for i in range(len(ts))]
        tasks = [(str(vid), t, p) for t, p in zip(ts, batch_paths)]
        tasks.append((str(vid), ts[1], dup_dest))

        batches = _plan_thumb_batches(tasks)
        assert len(batches) == 1
        assert len(batches[0].slots) == len(ts)

        # 透传 spy 真实子进程与单点回退次数，防止批抽静默失效退化为 1+N 次单点抽帧
        run_cmds: list[list[str]] = []
        single_calls: list[Path] = []
        orig_run = review.subprocess.run
        orig_single = review._grab_single

        def spy_run(cmd, *a, **kw):
            run_cmds.append(list(cmd))
            return orig_run(cmd, *a, **kw)

        def spy_single(source, t, dest):
            single_calls.append(dest)
            return orig_single(source, t, dest)

        monkeypatch.setattr(review.subprocess, "run", spy_run)
        monkeypatch.setattr(review, "_grab_single", spy_single)

        _extract_thumb_batch(batches[0])
        assert len(run_cmds) == 1, f"5 槽同源近邻应仅启 1 次 ffmpeg，实际 {len(run_cmds)} 次"
        assert single_calls == [], f"正常批抽不应触发任何单点回退，实际回退 {single_calls}"

        # 无临时目录或 .tmp 文件残留
        assert sorted(p.name for p in batch_dir.iterdir()) == sorted(
            [p.name for p in batch_paths] + [dup_dest.name]
        )

        for i, (rp, bp) in enumerate(zip(ref_paths, batch_paths)):
            assert bp.exists() and bp.stat().st_size > 0
            im_r = Image.open(rp).convert("RGB")
            im_b = Image.open(bp).convert("RGB")
            assert im_b.size == im_r.size
            assert im_b.width == THUMB_W
            mad = float(np.abs(np.asarray(im_r, dtype=np.float32) - np.asarray(im_b, dtype=np.float32)).mean())
            assert mad == 0.0, f"第 {i} 帧与单点抽取不一致：MAD={mad:.2f}"

        # 重合时间戳的第二个目标路径与对应单点帧像素一致
        assert dup_dest.exists() and dup_dest.read_bytes() == batch_paths[1].read_bytes()

    def test_frames_and_build_reuse_batch_and_cache_on_rerun(self, tmp_path, monkeypatch):
        """`review._frames` 与 `review.build` 均真实仅启 1 次 ffmpeg、0 次单点回退，重跑 0 开销跳过。"""
        vid = _make_lavfi_video(tmp_path / "ep01.mp4", duration=6.0)
        run_cmds: list[list[str]] = []
        single_calls: list[Path] = []
        orig_run = review.subprocess.run
        orig_single = review._grab_single

        def spy_run(cmd, *a, **kw):
            run_cmds.append(list(cmd))
            return orig_run(cmd, *a, **kw)

        def spy_single(source, t, dest):
            single_calls.append(dest)
            return orig_single(source, t, dest)

        monkeypatch.setattr(review.subprocess, "run", spy_run)
        monkeypatch.setattr(review, "_grab_single", spy_single)

        # 1. 直接测 review._frames：单片段 3 帧真实仅启 1 次 ffmpeg、0 次单点回退
        fdir = tmp_path / "direct_frames"
        fdir.mkdir()
        clip = {"source": str(vid), "start": 0.5, "dur": 4.0}
        got = review.extract_frames(clip, fdir, "01-1")
        assert len(run_cmds) == 1
        assert single_calls == []
        assert len(got) == 3
        assert [p.name.endswith(f"-{n}.jpg") for n, p in enumerate(got)] == [True, True, True]
        assert all(Image.open(p).width == THUMB_W for p in got)
        # 极短片段（dur=0.5 < 2*EDGE=0.8）：start+EDGE == start+max(EDGE, dur-EDGE)，合为 2 槽仍仅 1 次 ffmpeg
        run_cmds.clear()
        short_got = review.extract_frames({"source": str(vid), "start": 1.0, "dur": 0.5}, fdir, "01-2")
        assert len(run_cmds) == 1
        assert single_calls == []
        assert len(short_got) == 3
        assert all(p.exists() and p.stat().st_size > 0 for p in short_got)

        # 2. 端到端 review.build：两段同源近邻共 6 帧仅启 1 次 ffmpeg、0 次单点回退；二次重跑 0 次进程调用
        ep = tmp_path / "ep_run"
        ep.mkdir()
        clips_doc = {
            "total_duration": 8.0,
            "segments": [
                {
                    "index": 1, "text": "第一段", "duration": 4.0, "status": "ok",
                    "clips": [{"source": str(vid), "season": 1, "episode": 1, "start": 0.2, "dur": 2.4}],
                },
                {
                    "index": 2, "text": "第二段", "duration": 4.0, "status": "ok",
                    "clips": [{"source": str(vid), "season": 1, "episode": 1, "start": 3.0, "dur": 2.4}],
                },
            ],
        }
        (ep / "04-clips.json").write_text(json.dumps(clips_doc, ensure_ascii=False), encoding="utf-8")
        run_cmds.clear()
        html_path = review.build(ep)
        assert len(run_cmds) == 1
        assert single_calls == []
        thumbs_dir = ep / "04-thumbs"
        jpgs = sorted(thumbs_dir.glob("*.jpg"))
        assert len(jpgs) == 6
        assert html_path.read_text(encoding="utf-8").count('src="04-thumbs/') == 6
        # 无任何临时残留
        assert not [p for p in thumbs_dir.iterdir() if p.name.startswith(".")]

        mtimes_before = {p.name: p.stat().st_mtime_ns for p in jpgs}
        run_cmds.clear()
        monkeypatch.setattr(
            review, "_extract_thumb_batch",
            lambda b: pytest.fail("缓存已全命中，不应再触发抽帧"),
        )
        review.build(ep)
        assert run_cmds == []
        mtimes_after = {p.name: p.stat().st_mtime_ns for p in sorted(thumbs_dir.glob("*.jpg"))}
        assert mtimes_after == mtimes_before

    def test_batch_failure_and_partial_missing_fallback_to_single(self, tmp_path, monkeypatch):
        """批抽命令失败或部分缺帧时，仅对缺失槽回退真实单点 `_grab_single`，绝不重抽已落盘槽或串帧。"""
        vid = _make_lavfi_video(tmp_path / "fb.mp4", duration=5.0)
        ts = [0.5, 2.0, 3.8]
        ref_dir = tmp_path / "ref"
        ref_dir.mkdir()
        refs = [ref_dir / f"r{i}.jpg" for i in range(len(ts))]
        for t, p in zip(ts, refs):
            assert _grab_single(str(vid), t, p)

        single_calls: list[Path] = []
        orig_single = review._grab_single

        def spy_single(source, t, dest):
            single_calls.append(dest)
            return orig_single(source, t, dest)

        monkeypatch.setattr(review, "_grab_single", spy_single)

        # 场景 A：批抽 ffmpeg 返回非 0（强制失败命令）→ 全部 3 槽回退真实单点补齐
        dir_a = tmp_path / "fail_all"
        dir_a.mkdir()
        outs_a = [dir_a / f"a{i}.jpg" for i in range(len(ts))]
        batch_a = _plan_thumb_batches([(str(vid), t, p) for t, p in zip(ts, outs_a)])[0]
        orig_build = review._build_batch_cmd
        monkeypatch.setattr(
            review, "_build_batch_cmd",
            lambda b, pat: [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-v", "error", "-invalid_option_force_fail"],
        )
        _extract_thumb_batch(batch_a)
        monkeypatch.setattr(review, "_build_batch_cmd", orig_build)
        assert single_calls == outs_a
        assert sorted(p.name for p in dir_a.iterdir()) == sorted(p.name for p in outs_a)
        for rp, ap in zip(refs, outs_a):
            assert ap.exists() and ap.stat().st_size > 0
            mad = float(np.abs(
                np.asarray(Image.open(rp).convert("RGB"), dtype=np.float32)
                - np.asarray(Image.open(ap).convert("RGB"), dtype=np.float32)
            ).mean())
            assert mad == 0.0

        # 场景 B：批抽仅对齐了第 0 槽（模拟中间/尾部缺帧）→ 仅缺失的第 1、2 槽回退单点，槽 0 绝不重抽
        single_calls.clear()
        dir_b = tmp_path / "partial"
        dir_b.mkdir()
        outs_b = [dir_b / f"b{i}.jpg" for i in range(len(ts))]
        batch_b = _plan_thumb_batches([(str(vid), t, p) for t, p in zip(ts, outs_b)])[0]
        orig_match = review._match_batch_outputs
        monkeypatch.setattr(
            review, "_match_batch_outputs",
            lambda rels, pts, files, **kw: {0: files[0]} if files else {},
        )
        _extract_thumb_batch(batch_b)
        monkeypatch.setattr(review, "_match_batch_outputs", orig_match)
        assert single_calls == [outs_b[1], outs_b[2]]
        assert sorted(p.name for p in dir_b.iterdir()) == sorted(p.name for p in outs_b)
        for rp, bp in zip(refs, outs_b):
            assert bp.exists() and bp.stat().st_size > 0
            mad = float(np.abs(
                np.asarray(Image.open(rp).convert("RGB"), dtype=np.float32)
                - np.asarray(Image.open(bp).convert("RGB"), dtype=np.float32)
            ).mean())
            assert mad == 0.0

    def test_near_eof_out_of_range_slot_no_shift_no_empty_file(self, tmp_path, monkeypatch):
        """真视频近 EOF：前 2 槽由批抽直接落盘（不触发单点重抽且 MAD==0），仅越界槽尝试回退且不留空文件。"""
        vid = _make_lavfi_video(tmp_path / "short.mp4", duration=1.5)
        ref_dir = tmp_path / "ref"
        ref_dir.mkdir()
        ref0, ref1 = ref_dir / "r0.jpg", ref_dir / "r1.jpg"
        assert _grab_single(str(vid), 0.3, ref0)
        assert _grab_single(str(vid), 1.0, ref1)

        single_calls: list[Path] = []
        orig_single = review._grab_single

        def spy_single(source, t, dest):
            single_calls.append(dest)
            return orig_single(source, t, dest)

        monkeypatch.setattr(review, "_grab_single", spy_single)

        out_dir = tmp_path / "eof"
        out_dir.mkdir()
        p0, p1, p2 = out_dir / "0.jpg", out_dir / "1.jpg", out_dir / "2.jpg"
        batch = _plan_thumb_batches([
            (str(vid), 0.3, p0),
            (str(vid), 1.0, p1),
            (str(vid), 4.0, p2),   # 远超 1.5s EOF
        ])[0]
        _extract_thumb_batch(batch)
        assert single_calls == [p2], f"前 2 槽已由批抽命中不应单点重抽，实际单点调用：{single_calls}"
        for rp, gp in ((ref0, p0), (ref1, p1)):
            assert gp.exists() and gp.stat().st_size > 0
            mad = float(np.abs(
                np.asarray(Image.open(rp).convert("RGB"), dtype=np.float32)
                - np.asarray(Image.open(gp).convert("RGB"), dtype=np.float32)
            ).mean())
            assert mad == 0.0
        assert not p2.exists()
        assert not [p for p in out_dir.iterdir() if p.name.startswith(".")]

    def test_non_utf8_metadata_mkv_does_not_crash_batch(self, tmp_path, monkeypatch):
        """P1 回归：含 Shift-JIS 非 UTF-8 元数据的日番 MKV 在 -loglevel info 下不抛 UnicodeDecodeError。"""
        if not shutil.which("ffmpeg"):
            pytest.skip("需要 ffmpeg")
        meta = tmp_path / "meta.txt"
        # "アニメ" Shift-JIS 字节串，strict UTF-8 解码必抛 UnicodeDecodeError
        meta.write_bytes(b";FFMETADATA1\ntitle=\x83A\x83j\x83\x81\n")
        vid = tmp_path / "sjis.mkv"
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=4.0",
                "-i", str(meta), "-map_metadata", "1", "-map", "0:v:0",
                "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", str(vid),
            ],
            check=True, capture_output=True,
        )
        ts = [0.5, 1.8, 3.1]
        ref_dir, out_dir = tmp_path / "ref", tmp_path / "out"
        ref_dir.mkdir()
        out_dir.mkdir()
        refs = [ref_dir / f"r{i}.jpg" for i in range(len(ts))]
        for t, p in zip(ts, refs):
            assert _grab_single(str(vid), t, p)

        run_cmds: list[list[str]] = []
        single_calls: list[Path] = []
        orig_run = review.subprocess.run
        orig_single = review._grab_single
        monkeypatch.setattr(review.subprocess, "run", lambda cmd, *a, **kw: (run_cmds.append(list(cmd)), orig_run(cmd, *a, **kw))[1])
        monkeypatch.setattr(review, "_grab_single", lambda s, t, d: (single_calls.append(d), orig_single(s, t, d))[1])

        outs = [out_dir / f"o{i}.jpg" for i in range(len(ts))]
        batch = _plan_thumb_batches([(str(vid), t, p) for t, p in zip(ts, outs)])[0]
        _extract_thumb_batch(batch)
        assert len(run_cmds) == 1
        assert single_calls == []
        for rp, op in zip(refs, outs):
            assert op.exists() and op.stat().st_size > 0
            mad = float(np.abs(
                np.asarray(Image.open(rp).convert("RGB"), dtype=np.float32)
                - np.asarray(Image.open(op).convert("RGB"), dtype=np.float32)
            ).mean())
            assert mad == 0.0

    def test_high_res_attached_pic_mkv_selects_real_video_stream(self, tmp_path, monkeypatch):
        """P2 回归：含 1080p attached_pic 封面流的 360p 正片 MKV，经 -map 0:V:0 稳定抽正片而非封面图。"""
        if not shutil.which("ffmpeg"):
            pytest.skip("需要 ffmpeg")
        cover_jpg = tmp_path / "cover.jpg"
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "color=c=red:s=1920x1080:d=1",
                "-frames:v", "1", str(cover_jpg),
            ],
            check=True, capture_output=True,
        )
        vid = tmp_path / "with_cover.mkv"
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=4.0",
                "-i", str(cover_jpg),
                "-map", "0:v:0", "-map", "1:v:0",
                "-c:v:0", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:v:1", "copy", "-disposition:v:1", "attached_pic",
                str(vid),
            ],
            check=True, capture_output=True,
        )
        ts = [0.4, 1.6, 2.8]
        ref_dir, out_dir = tmp_path / "ref", tmp_path / "out"
        ref_dir.mkdir()
        out_dir.mkdir()
        refs = [ref_dir / f"r{i}.jpg" for i in range(len(ts))]
        for t, p in zip(ts, refs):
            assert _grab_single(str(vid), t, p)

        run_cmds: list[list[str]] = []
        orig_run = review.subprocess.run
        monkeypatch.setattr(review.subprocess, "run", lambda cmd, *a, **kw: (run_cmds.append(list(cmd)), orig_run(cmd, *a, **kw))[1])

        outs = [out_dir / f"o{i}.jpg" for i in range(len(ts))]
        batch = _plan_thumb_batches([(str(vid), t, p) for t, p in zip(ts, outs)])[0]
        _extract_thumb_batch(batch)
        assert len(run_cmds) == 1
        for rp, op in zip(refs, outs):
            im = Image.open(op).convert("RGB")
            assert im.width == THUMB_W
            arr = np.asarray(im, dtype=np.float32)
            # testsrc2 画面含多色块，标准差远大于纯红封面图
            assert float(arr.std()) > 20.0
            mad = float(np.abs(np.asarray(Image.open(rp).convert("RGB"), dtype=np.float32) - arr).mean())
            assert mad == 0.0


class TestMotionCandidates:
    """动效候选机器观测纯函数与端到端接线：覆盖企划池 `still: true`、老池静图桶与 `_微动.mp4`、
    补丁池 `-still.mp4`、`02-asset-requests.json` 跨阶段接棒、`build()` 徽章与 `main()` stdout。"""

    def test_still_and_motion_clip_predicates_and_badges(self):
        # 企划池入库剥除 -still.mp4 后缀，靠显式 still: true 识别
        pool_still = {"source": "data/library/raw/Aimer/静图-盘面扫图/SP245-cover.mp4", "still": True}
        # 老池（如 EGOIST）既无 still 标也无 -still.mp4，靠规范静图桶或 _微动.mp4 兜底
        legacy_bucket_still = {
            "source": "data/library/raw/EGOIST/静图-盘面扫图/SP25-redjuice_立绘超清扫图.mp4",
            "sp": True,
        }
        legacy_suffix_still = {"source": "data/library/raw/EGOIST/SP10-poster_微动.mp4"}
        patch_still = {"source": "patch_assets/chart-still.mp4"}
        motion_clip = {"source": "patch_assets/pool-motion.mp4"}
        slug_motion_clip = {"source": "data/library/raw/Aimer/静图-盘面扫图/SP99-pool_motion.mp4"}
        video_clip = {"source": "data/library/raw/Aimer/MV/SP215-mv.mp4"}

        assert review.is_still_clip(pool_still) is True
        assert review.is_still_clip(legacy_bucket_still) is True
        assert review.is_still_clip(legacy_suffix_still) is True
        assert review.is_still_clip(patch_still) is True
        assert review.is_still_clip(motion_clip) is False
        # 即使动效落在静图-桶下也绝不误判为静图
        assert review.is_still_clip(slug_motion_clip) is False
        assert review.is_still_clip(video_clip) is False

        assert review.is_motion_clip(motion_clip) is True
        assert review.is_motion_clip(slug_motion_clip) is True
        assert review.is_motion_clip(pool_still) is False

        assert "静图" in review._clip_media_badge(pool_still)
        assert "静图" in review._clip_media_badge(legacy_bucket_still)
        assert "动效" in review._clip_media_badge(motion_clip)
        assert review._clip_media_badge(video_clip) == ""

    def test_scan_high_signal_thresholds_sorting_and_motion_dedup(self):
        data = {
            "segments": [
                {
                    "index": 1,
                    "text": "短静图过场不应触发噪声",
                    "clips": [
                        {"source": "raw/Aimer/静图-盘面扫图/SP01-a.mp4", "dur": 6.49, "still": True},
                        {"source": "raw/Aimer/MV/SP02-mv.mp4", "dur": 4.0},
                    ],
                },
                {
                    "index": 2,
                    "text": "恰好触达 6.5s 长静图边界",
                    "clips": [
                        {"source": "raw/Aimer/静图-盘面扫图/SP03-long.mp4", "dur": 6.5, "still": True},
                    ],
                },
                {
                    "index": 3,
                    "text": "同段 3 张静图穿插 1 段视频（最大连切 2）",
                    "clips": [
                        {"source": "raw/Aimer/静图-史料截图/SP10-c1.mp4", "dur": 4.0, "still": True},
                        {"source": "raw/Aimer/静图-史料截图/SP11-c2.mp4", "dur": 4.0, "still": True},
                        {"source": "raw/Aimer/MV/SP12-mv.mp4", "dur": 3.0},
                        {"source": "raw/Aimer/静图-史料截图/SP13-c3.mp4", "dur": 4.0, "still": True},
                    ],
                },
                {
                    "index": 4,
                    "text": "静图尾帧定格延展",
                    "clips": [
                        {"source": "patch_assets/poster-still.mp4", "dur": 4.0, "extend": 1.5},
                    ],
                },
                {
                    "index": 5,
                    "text": "已落地动效的段不重复催促",
                    "clips": [
                        {"source": "raw/Aimer/静图-盘面扫图/SP20-old.mp4", "dur": 9.0, "still": True},
                        {"source": "patch_assets/seg5-motion.mp4", "dur": 5.0},
                    ],
                },
            ]
        }
        rep = review.scan_motion_candidates(data)
        assert rep["still_segs"] == 5
        assert rep["still_clips"] == 7
        assert rep["motion_segs"] == 1
        assert [c["seg"] for c in rep["candidates"]] == [3, 2, 4]
        assert rep["candidates"][0]["reasons"] == ["含3张静图(连切2)"]
        assert rep["candidates"][1]["reasons"] == ["单静图6.5s"]
        assert rep["candidates"][2]["reasons"] == ["静图定格"]

    def test_pending_motion_requests_accuracy_and_anti_false_positive(self, tmp_path: Path):
        req_file = tmp_path / "02-asset-requests.json"
        req_file.write_text(
            json.dumps([
                # 误报陷阱：普通静图 / 英文子串 promotion & emotion & slow-motion / 否定句
                {"段": 2, "要什么画面": "official promotion PV & emotion slow-motion still", "状态": "待找"},
                {"段": 3, "要什么画面": "不需要动效，保留静态封面即可", "状态": "待找"},
                {"段": 4, "要什么画面": "no motion needed", "状态": "pending"},
                # 真实完结态：已入企划池 / 已补上 / 兜底 / 英文 done / 已取消
                {"段": 5, "要什么画面": "标志排版动效", "状态": "已入企划池 supercell SP107"},
                {"段": 6, "要什么画面": "数据跨度动效", "状态": "已补上：段6 用 SP222"},
                {"段": 7, "要什么画面": "结构图动效", "状态": "找不到（已用意象视频兜底）"},
                {"段": 8, "要什么画面": "timeline motion graphic", "状态": "done"},
                {"段": 9, "要什么画面": "已取消动效", "状态": "已取消"},
                # 已落地：段 15 已有 -motion.mp4
                {"段": 15, "要什么画面": "已落地动效", "状态": "待造动效"},
                # 正向保留 1：待办前缀不被括号内「取消」误杀 + 章节号 1 落地不误消段 10
                {"段": "第1章 · 段 10", "要什么画面": "发卡防线滑坡动效", "状态": "待造动效（原方案取消，改做新版）"},
                # 正向保留 2：纯英文 motion 未落地（防删掉英文正则后测试假绿）+ 日期不误抽为段号
                {"段": "2011-05-25 段落 18-19", "要什么画面": "timeline motion graphic", "状态": "待找"},
                # 正向保留 3：supercell 风格的「属性」字段 + 显式列举段号「段 55/56」+ 解释现状「静态图无动效，需程序化动效」不被误杀
                {"段": "第2章 · 段 55/56", "属性": "动效", "要什么画面": "静态图无动效，需程序化动效声波可视化", "状态": "待找"},
            ], ensure_ascii=False),
            encoding="utf-8",
        )
        clips_data = {
            "segments": [
                {"index": 1, "clips": [{"source": "patch_assets/op-motion.mp4", "dur": 5.0}]},
                {"index": 15, "clips": [{"source": "patch_assets/seg15-motion.mp4", "dur": 6.0}]},
            ]
        }
        pending = review.pending_motion_requests(tmp_path, clips_data)
        assert [(r["seg"], r["seg_ids"]) for r in pending] == [
            ("第1章 · 段 10", [10]),
            ("2011-05-25 段落 18-19", [18, 19]),
            ("第2章 · 段 55/56", [55, 56]),
        ]

        # 坏 JSON / 非列表结构安全返回空
        req_file.write_text("{broken json", encoding="utf-8")
        assert review.pending_motion_requests(tmp_path, clips_data) == []
        req_file.write_text('{"other": 1}', encoding="utf-8")
        assert review.pending_motion_requests(tmp_path, clips_data) == []

    def test_format_silent_requests_only_and_hard_byte_cap(self):
        empty_rep = review.scan_motion_candidates({
            "segments": [{"index": 1, "text": "普通番剧", "clips": [{"source": "S01E01.mkv", "dur": 5.0}]}]
        })
        assert review.format_motion_candidates(empty_rep) == ""
        assert review.format_motion_brief(empty_rep) == ""

        # 仅 02 登记（静图 0 段）：表头不得出现冗余「静图 0 段」
        req_only_rep = {
            "still_segs": 0, "still_clips": 0, "motion_segs": 0,
            "requests": [{"seg": 10, "seg_ids": [10], "want": "发卡防线滑坡动效", "status": "待造动效"}],
            "candidates": [],
        }
        req_block = review.format_motion_candidates(req_only_rep)
        req_brief = review.format_motion_brief(req_only_rep)
        assert "静图 0 段" not in req_block
        assert "[02登记] 段 10" in req_block
        assert "1 条 02 待造动效登记" in req_brief

        # 极端中文输入：5 条多行超长登记 + 10 条超长中文目录/文件名/复合原因候选，严守硬字节上限
        reqs = [
            {"seg": "序章\n段落 10-15（含详细备注说明超长段号）", "seg_ids": [10], "want": "一" * 44, "status": "待造动效"}
            for _ in range(5)
        ]
        cands = [{
            "seg": 100 + i, "still_count": 3, "clip_count": 4, "max_run": 2,
            "max_still_dur": 12.0, "sum_still_dur": 30.0, "has_extend": True,
            "reasons": ["含3张静图(连切2)", "单静图12.0s", "静图定格"],
            "sources": [review._short_source_label(
                "data/library/raw/Aimer/静图-超长自定义中文分类目录名用于测试截断边界/SP999-" + "字" * 30 + ".mp4"
            )],
            "text": "口" * 28,
        } for i in range(10)]
        block = review.format_motion_candidates({
            "still_segs": 20, "still_clips": 40, "motion_segs": 1, "requests": reqs, "candidates": cands,
        })
        assert len(block.encode("utf-8")) <= review.MOTION_BLOCK_MAX_BYTES
        assert "段 段" not in block
        assert "skills/make-motion-asset/SKILL.md" in block
        # 登记行内不保留原始换行
        for line in block.splitlines():
            if "[02登记]" in line:
                assert "序章 段落" in line or "另有" in line

    def test_build_and_main_end_to_end_wiring(self, tmp_path: Path, monkeypatch, capsys):
        """端到端接线：覆盖 review.build() 徽章渲染、review.main() stdout 输出、纯动态期静默与异常隔离。"""
        # 1. 含静图 + 动效期（source 留空或预先落盘空缓存文件 → 零 ffmpeg 调用）
        ep = tmp_path / "ep-still"
        ep.mkdir()
        (ep / "04-clips.json").write_text(json.dumps({
            "anime": "Aimer", "total_duration": 20.0,
            "segments": [
                {
                    "index": 1, "text": "长静图段", "duration": 9.0, "status": "ok",
                    "channel": "anchor", "anchor": {"raw": "SP245 0:00"},
                    "clips": [
                        {"anime": "Aimer", "season": None, "episode": 245,
                         "source": "data/library/raw/Aimer/静图-盘面扫图/SP245-cover.mp4",
                         "start": 0.0, "dur": 9.0, "score": None, "still": True},
                    ],
                },
                {
                    "index": 2, "text": "已做动效段", "duration": 6.0, "status": "ok",
                    "channel": "anchor", "anchor": {"raw": "ep-patch SP01 0:00"},
                    "clips": [
                        {"anime": "ep-patch", "season": None, "episode": 1,
                         "source": "patch_assets/pool-motion.mp4",
                         "start": 0.0, "dur": 6.0, "score": None},
                    ],
                },
                {
                    "index": 3, "text": "普通动态段", "duration": 5.0, "status": "ok",
                    "channel": "anchor", "anchor": {"raw": "SP01 0:10"},
                    "clips": [
                        {"anime": "Aimer", "season": None, "episode": 1,
                         "source": "data/library/raw/Aimer/MV/SP01-mv.mp4",
                         "start": 10.0, "dur": 5.0, "score": None},
                    ],
                },
            ],
        }, ensure_ascii=False), encoding="utf-8")
        # 预填 04-thumbs 缓存跳过 ffmpeg 抽帧
        thumbs = ep / "04-thumbs"
        thumbs.mkdir()
        for seg_idx, src, dur in (
            (1, "data/library/raw/Aimer/静图-盘面扫图/SP245-cover.mp4", 9.0),
            (2, "patch_assets/pool-motion.mp4", 6.0),
            (3, "data/library/raw/Aimer/MV/SP01-mv.mp4", 5.0),
        ):
            st = 10.0 if seg_idx == 3 else 0.0
            for n in range(3):
                _thumb_path(thumbs, f"s{seg_idx:02d}c0", st, dur, n, src).write_bytes(b"jpg")

        monkeypatch.setattr(review.paths, "require_data", lambda: None)
        monkeypatch.setattr(sys, "argv", ["review", str(ep)])
        assert review.main() == 0
        out = capsys.readouterr().out
        assert "open '" in out and "--approve" in out
        assert "◆ 动效候选" in out and "段   1" in out
        assert len(out.encode("utf-8")) < 4096

        html_text = (ep / "04-review.html").read_text(encoding="utf-8")
        assert "静图 1 段" in html_text
        assert "动效 1 段" in html_text
        assert '<span class="badge badge--info">静图</span>' in html_text
        assert '<span class="badge badge--info">动效</span>' in html_text

        # 2. 纯动态番剧期：HTML 不出静图/动效徽章，stdout 零额外输出
        ep_vid = tmp_path / "ep-video"
        ep_vid.mkdir()
        (ep_vid / "04-clips.json").write_text(json.dumps({
            "anime": "春物", "total_duration": 5.0,
            "segments": [{
                "index": 1, "text": "纯动态番剧", "duration": 5.0, "status": "ok",
                "channel": "line", "used_query": "台词",
                "clips": [{"anime": "春物", "season": 1, "episode": 1,
                           "source": "data/library/raw/春物/S01E01.mkv",
                           "start": 10.0, "dur": 5.0, "score": 0.8}],
            }],
        }, ensure_ascii=False), encoding="utf-8")
        t2 = ep_vid / "04-thumbs"
        t2.mkdir()
        for n in range(3):
            _thumb_path(t2, "s01c0", 10.0, 5.0, n, "data/library/raw/春物/S01E01.mkv").write_bytes(b"jpg")
        monkeypatch.setattr(sys, "argv", ["review", str(ep_vid)])
        assert review.main() == 0
        out_vid = capsys.readouterr().out
        assert "open '" in out_vid and "◆ 动效候选" not in out_vid
        html_vid = (ep_vid / "04-review.html").read_text(encoding="utf-8")
        assert "静图 " not in html_vid and "动效 " not in html_vid

        # 3. 异常隔离：扫描抛 ValueError 时 review.main() 仍返回 0 且 stderr 打 WARN
        monkeypatch.setattr(review, "scan_motion_candidates", lambda *a, **k: (_ for _ in ()).throw(ValueError("bad dur")))
        monkeypatch.setattr(sys, "argv", ["review", str(ep)])
        assert review.main() == 0
        assert "WARN 动效候选扫描失败" in capsys.readouterr().err



