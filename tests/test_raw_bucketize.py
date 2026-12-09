"""企划视频素材库分桶工具（tools/raw_bucketize.py）与分桶校验单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pipeline import acquire as A
from pipeline.agent.tools import acquire_targets_volume, validate_pipeline_command
from tools import raw_bucketize as RB


class TestValidateBucket:
    @pytest.mark.parametrize("name", ["MV", "现场-Live", "动画-OPED", "空镜-BRoll", "静图-盘面扫图", "静图-史料截图", "_未归类"])
    def test_标准与合法桶名通过(self, name):
        assert A.validate_bucket(f"  {name}  ") == name

    @pytest.mark.parametrize("bad", ["", "   ", ".", "..", ".hidden", "MV/sub", r"MV\sub", "../escape", "bad:name", "a?b"])
    def test_非法与越界桶名拒收(self, bad):
        with pytest.raises(SystemExit, match="分桶名不合法"):
            A.validate_bucket(bad)


def test_agent_命令校验放行_bucket_且不误判为_to_patch():
    cmd = "acquire register data/library/incoming/x.mp4 --pool Aimer --bucket MV"
    ok, msg, argv = validate_pipeline_command(cmd)
    assert ok, msg
    assert not acquire_targets_volume(argv)


def _mk_tree(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path
    data = root / "data"
    (data / "library" / "raw" / "Demo").mkdir(parents=True)
    (data / "library" / "shots").mkdir(parents=True)
    (data / "library" / "incoming").mkdir(parents=True)
    (data / "episodes" / "Demo-企划" / "01-卷一").mkdir(parents=True)
    return root, data


def test_rewrite_clips_data_只改命中池路径():
    clips = {
        "anime": "Demo",
        "segments": [
            {
                "index": 1,
                "clips": [
                    {"source": "data/library/raw/Demo/SP01-a.mp4", "start": 0.0, "dur": 5.0},
                    {"source": "data/library/raw/Other/SP01-b.mp4", "start": 0.0, "dur": 5.0},
                ],
            }
        ],
    }
    updated, count = RB.rewrite_clips_data(
        clips,
        {"data/library/raw/Demo/SP01-a.mp4": "data/library/raw/Demo/MV/SP01-a.mp4"},
    )
    assert count == 1
    assert updated["segments"][0]["clips"][0]["source"] == "data/library/raw/Demo/MV/SP01-a.mp4"
    assert updated["segments"][0]["clips"][1]["source"] == "data/library/raw/Other/SP01-b.mp4"
    # 纯函数不改原对象
    assert clips["segments"][0]["clips"][0]["source"] == "data/library/raw/Demo/SP01-a.mp4"


def test_rewrite_ledger_兼容历史绝对路径与相对路径():
    plans = [
        RB.MovePlan(
            key="SP01",
            bucket="MV",
            src=Path("/tmp/data/library/raw/Demo/SP01-mv.mp4"),
            dest=Path("/tmp/data/library/raw/Demo/MV/SP01-mv.mp4"),
            old_rel="data/library/raw/Demo/SP01-mv.mp4",
            new_rel="data/library/raw/Demo/MV/SP01-mv.mp4",
            shots_source="library/raw/Demo/MV/SP01-mv.mp4",
        )
    ]
    ledger = [
        {"file": "/Users/someone/old-repo/data/library/raw/Demo/SP01-mv.mp4", "as": "SP01"},
        {"file": "data/library/raw/Other/SP01-mv.mp4", "as": "SP01"},
    ]
    out, changed = RB.rewrite_ledger_entries(ledger, plans, "Demo")
    assert changed == 1
    assert out[0]["file"] == "data/library/raw/Demo/MV/SP01-mv.mp4"
    assert out[1]["file"] == "data/library/raw/Other/SP01-mv.mp4"


def test_render_readme_按标准桶序与数字集键排序():
    entries = {
        "SP100": {"path": "data/library/raw/Demo/MV/SP100-c.mp4", "bucket": "MV", "duration": 65.0, "width": 1920, "height": 1080, "title": "第三首"},
        "SP02": {"path": "data/library/raw/Demo/MV/SP02-a.mp4", "bucket": "MV", "duration": 200.0, "width": 1920, "height": 1080, "title": "第一首"},
        "SP10": {"path": "data/library/raw/Demo/静图-盘面扫图/SP10-cover.mp4", "bucket": "静图-盘面扫图", "duration": 12.0, "width": 1920, "height": 1080, "still": True, "title": "封面|扫图"},
        "SP09": {"path": "data/library/raw/Demo/_未归类/SP09-x.mp4", "bucket": "_未归类", "duration": 30.0, "width": 1280, "height": 720},
    }
    md = RB.render_readme("Demo", entries)
    assert "共 4 条：动态视频 3 条，静图微动 1 条" in md
    assert md.index("## MV（2）") < md.index("## 静图-盘面扫图（1）") < md.index("## _未归类（1）")
    assert md.index("| SP02 |") < md.index("| SP100 |")
    assert "封面\\|扫图" in md


def test_apply_bucketize_预览不落盘_apply全链路同步且幂等(tmp_path: Path):
    root, data = _mk_tree(tmp_path)
    f1 = data / "library" / "raw" / "Demo" / "SP01-mv.mp4"
    f2 = data / "library" / "raw" / "Demo" / "SP02-cover.mp4"
    f1.write_bytes(b"video-1")
    f2.write_bytes(b"still-2")

    sources_p = data / "library" / "sources.json"
    sources_p.write_text(
        json.dumps(
            {
                "Demo": {
                    "SP01": {"path": "data/library/raw/Demo/SP01-mv.mp4", "duration": 180.0, "width": 1920, "height": 1080, "title": "测试MV"},
                    "SP02": {"path": "data/library/raw/Demo/SP02-cover.mp4", "duration": 12.0, "width": 1920, "height": 1080, "still": True, "title": "封面扫图"},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    shot1 = data / "library" / "shots" / "Demo_SP01.json"
    shot1.write_text(json.dumps({"meta": {"source": "library/raw/Demo/SP01-mv.mp4"}, "shots": []}), encoding="utf-8")

    ledger_p = data / "library" / "incoming" / "fetched.json"
    ledger_p.write_text(
        json.dumps([{"file": str(f1), "as": "SP01"}, {"file": "data/library/raw/Demo/SP02-cover.mp4", "as": "SP02"}]),
        encoding="utf-8",
    )

    ep_dir = data / "episodes" / "Demo-企划" / "01-卷一"
    clips_p = ep_dir / "04-clips.approved.json"
    clips_p.write_text(
        json.dumps({"segments": [{"clips": [{"source": "data/library/raw/Demo/SP01-mv.mp4"}]}]}),
        encoding="utf-8",
    )

    mapping = {"SP01": "MV"}  # SP02 故意不填，验证落入 _未归类

    # 1. 预览模式：不移动任何文件、不改任何 JSON
    dry = RB.apply_bucketize("Demo", mapping, apply=False, root=root, data_dir=data)
    assert dry["moved"] == 2
    assert f1.exists() and f2.exists()
    assert not (data / "library" / "raw" / "Demo" / "README.md").exists()

    # 2. 落盘模式：全链路同步
    res = RB.apply_bucketize("Demo", mapping, apply=True, root=root, data_dir=data)
    assert res == {"total": 2, "moved": 2, "shots": 1, "ledger": 2, "clips_files": 1, "clips_refs": 1}
    assert not f1.exists() and (data / "library" / "raw" / "Demo" / "MV" / "SP01-mv.mp4").read_bytes() == b"video-1"
    assert not f2.exists() and (data / "library" / "raw" / "Demo" / "_未归类" / "SP02-cover.mp4").read_bytes() == b"still-2"

    db = json.loads(sources_p.read_text(encoding="utf-8"))
    assert db["Demo"]["SP01"]["path"] == "data/library/raw/Demo/MV/SP01-mv.mp4"
    assert db["Demo"]["SP01"]["bucket"] == "MV"
    assert db["Demo"]["SP02"]["bucket"] == "_未归类"

    assert json.loads(shot1.read_text(encoding="utf-8"))["meta"]["source"] == "library/raw/Demo/MV/SP01-mv.mp4"
    led = json.loads(ledger_p.read_text(encoding="utf-8"))
    assert led[0]["file"] == "data/library/raw/Demo/MV/SP01-mv.mp4"
    assert led[1]["file"] == "data/library/raw/Demo/_未归类/SP02-cover.mp4"
    assert json.loads(clips_p.read_text(encoding="utf-8"))["segments"][0]["clips"][0]["source"] == "data/library/raw/Demo/MV/SP01-mv.mp4"
    assert (data / "library" / "raw" / "Demo" / "README.md").is_file()

    # 3. 二次执行幂等，且保留既有 bucket（传入空 map 不把 MV 冲进 _未归类）
    res2 = RB.apply_bucketize("Demo", {}, apply=True, root=root, data_dir=data)
    assert res2["moved"] == 0
    assert json.loads(sources_p.read_text(encoding="utf-8"))["Demo"]["SP01"]["bucket"] == "MV"


def test_目标撞车前中止_不移动任何文件(tmp_path: Path):
    root, data = _mk_tree(tmp_path)
    src = data / "library" / "raw" / "Demo" / "SP01-mv.mp4"
    src.write_bytes(b"real")
    conflict = data / "library" / "raw" / "Demo" / "MV" / "SP01-mv.mp4"
    conflict.parent.mkdir(parents=True)
    conflict.write_bytes(b"existing")

    (data / "library" / "sources.json").write_text(
        json.dumps({"Demo": {"SP01": {"path": "data/library/raw/Demo/SP01-mv.mp4"}}}),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="目标路径冲突"):
        RB.apply_bucketize("Demo", {"SP01": "MV"}, apply=True, root=root, data_dir=data)
    assert src.read_bytes() == b"real"
    assert conflict.read_bytes() == b"existing"
