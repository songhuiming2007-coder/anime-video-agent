"""调研覆盖台账（pipeline/sources.py）与 source_track 工具端到端测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from pipeline import sources
from pipeline.agent import compact
from pipeline.agent.session import review_tool_call
from pipeline.agent.session.presentation import tool_result_preview, tool_summary
from pipeline.agent.status_card import bash_danger_tags, build_project_card, build_status_card
from pipeline.agent.tools import NO_EPISODE_MESSAGE, ToolContext, _tool_source_track
from pipeline.status import inspect_episode


@pytest.fixture
def project_vol(tmp_path: Path) -> tuple[Path, Path]:
    proj = tmp_path / "data" / "episodes" / "ryo-doc"
    vol = proj / "2026-12-27-vol1"
    vol.mkdir(parents=True)
    (proj / "00-project.md").write_text(
        "企划名: ryo\n合集: 2026-12-27-all\n\n| 卷序 | 目录 | 年份 | 时长预算 | 片尾 |\n"
        "|---|---|---|---|---|\n| 1 | 2026-12-27-vol1 | 2007-2011 | 20m | 完整保留 |\n",
        encoding="utf-8",
    )
    (vol / "01-topic.md").write_text("番: ryo\n类型: 纪录片\n", encoding="utf-8")
    return proj, vol


class TestSourcesCore:
    def test_record_幂等upsert并自动渲染阅读版(self, tmp_path: Path):
        u1 = "https://example.com/interview?p=2"
        out1 = sources.record(
            [
                {"url": u1, "kind": "partial", "title": "长访谈", "note": "仅读完 p1-p2，剩余 p3-p5"},
                {"url": "https://note.com/author/n/paid", "kind": "paywall", "note": "月费 500 日元，含早期录音室日记"},
            ],
            target=tmp_path,
            sid="s1",
        )
        assert [r["id"] for r in out1["results"]] == ["S001", "S002"]
        assert (tmp_path / "sources.md").is_file()
        md = (tmp_path / "sources.md").read_text(encoding="utf-8")
        assert "S001" in md and "未读完" in md and "付费墙" in md

        # 同 URL 带 fragment 再次登记 → 原地更新保留 S001，不产生 S003
        out2 = sources.record(
            [{"url": u1 + "#top", "kind": "blocked_403", "note": "p3 起返回 403"}],
            target=tmp_path,
            sid="s2",
        )
        assert out2["results"][0]["id"] == "S001"
        assert out2["results"][0]["updated"] is True
        loaded = sources.load(tmp_path)
        assert len(loaded) == 2 and loaded[0]["kind"] == "blocked_403"

    def test_diff_serial_默认不提前推进水位_mark_seen后不重复报新增(self, tmp_path: Path):
        serial_url = "https://note.com/ryo/m/diary"
        p1 = "https://note.com/ryo/n/001"
        p2 = "https://note.com/ryo/n/002"
        p3 = "https://note.com/ryo/n/003"

        # 首次比对自动建档为 serial，且默认 mark_seen=False 不提前打勾
        d1 = sources.diff_serial(serial_url, [p1, p2], target=tmp_path, sid="s1", title="连载日记")
        assert d1["is_registered"] is False
        assert d1["new_items"] == [p1, p2]
        assert d1["seen_count"] == 0
        assert d1["marked_seen"] is False

        # 若未调用 mark_seen，再次比对仍把 p1/p2 视为未处理（防止扫完目录忘入库就丢料）
        d2 = sources.diff_serial(serial_url, [p1, p2], target=tmp_path, sid="s2")
        assert d2["is_registered"] is True
        assert d2["new_items"] == [p1, p2]

        # 处理完 p1/p2 并显式 mark_seen 推进水位（带尾斜杠/fragment 仍归一化匹配）
        ms = sources.mark_seen(serial_url, [p1 + "/", p2 + "#sec"], target=tmp_path, sid="s2")
        assert ms["added"] == 2 and ms["seen_count"] == 2

        # 目录新增 p3 后再次比对，仅返回 [p3]
        d3 = sources.diff_serial(serial_url, [p1, p2, p3], target=tmp_path, sid="s3")
        assert d3["new_items"] == [p3]
        assert d3["new_count"] == 1
        assert d3["seen_count"] == 2

    def test_resolve_闭环后从状态卡与压缩锚点消失(self, tmp_path: Path):
        u = "https://note.com/paid-column"
        sources.record([{"url": u, "kind": "paywall", "note": "月费 1000 日元"}], target=tmp_path, sid="s1")
        line = sources.status_card_line(tmp_path, area="project")
        assert line is not None and "付费墙1" in line
        anchor = sources.disk_anchor(tmp_path, area="project")
        assert anchor is not None and "sources.jsonl" in anchor and "查无可查" in anchor

        res = sources.resolve("S001", status="skipped", note="人确认暂不订阅", target=tmp_path, sid="s2")
        assert res["status"] == "skipped"
        assert sources.status_card_line(tmp_path, area="project") is None
        assert sources.disk_anchor(tmp_path, area="project") is None

    def test_非法参数诚实拒绝(self, tmp_path: Path):
        out = sources.record([{"url": "ftp://bad", "kind": "paywall"}], target=tmp_path, sid="s1")
        assert out["results"][0]["ok"] is False
        with pytest.raises(ValueError, match="resolved"):
            sources.resolve("S001", status="open", target=tmp_path, sid="s1")
        with pytest.raises(ValueError, match="未找到"):
            sources.mark_seen("https://note.com/missing", ["item1"], target=tmp_path, sid="s1")


class TestSourceTrackToolAndContext:
    def test_企划卷默认写企划目录_单期写当期目录_无期拒绝(self, tmp_path: Path, project_vol: tuple[Path, Path]):
        proj, vol = project_vol
        args = {"action": "record", "entries": [{"url": "https://example.com/403", "kind": "blocked_403", "note": "403"}]}

        # 卷会话：自动落企划目录，实现跨卷共享
        out_vol = _tool_source_track(args, ToolContext(episode_dir=vol, project_dir=proj, session_kind="volume", root=tmp_path, session_id="v1"))
        assert out_vol["scope"] == "project"
        assert len(sources.load(proj)) == 1 and len(sources.load(vol)) == 0

        # 独立单期：无 project_dir，落当期目录
        solo = tmp_path / "solo-ep"
        solo.mkdir()
        out_solo = _tool_source_track(args, ToolContext(episode_dir=solo, project_dir=None, session_kind="episode", root=tmp_path, session_id="e1"))
        assert out_solo["scope"] == "episode"
        assert len(sources.load(solo)) == 1

        # 无期会话：拒绝
        with pytest.raises(PermissionError, match=NO_EPISODE_MESSAGE[:6]):
            _tool_source_track(args, ToolContext(episode_dir=None, project_dir=None, root=tmp_path))

    def test_状态卡与压缩锚点自动注入调研覆盖行(self, project_vol: tuple[Path, Path]):
        proj, vol = project_vol
        # 无记录时零噪音
        assert "调研覆盖:" not in build_status_card(vol, inspect_episode(vol), scope="creative", project_dir=proj)
        assert "调研覆盖:" not in build_project_card(proj)

        sources.record(
            [
                {"url": "https://example.com/p2", "kind": "partial", "note": "差第 3 页"},
                {"url": "https://note.com/author/serial", "kind": "serial", "title": "连载"},
            ],
            target=proj,
            sid="s1",
        )
        vol_card = build_status_card(vol, inspect_episode(vol), scope="creative", project_dir=proj)
        proj_card = build_project_card(proj)
        assert "调研覆盖: 未覆盖边界 1（未读完1） · 追踪连载 1（企划 sources.jsonl）" in vol_card
        assert "调研覆盖: 未覆盖边界 1（未读完1） · 追踪连载 1（企划 sources.jsonl）" in proj_card

        anchor = compact.facts_disk_anchor(vol, sources_dir=proj, sources_area="project")
        assert anchor is not None and "[磁盘调研覆盖锚点]" in anchor and "area='project'" in anchor

    def test_免卡_bash绕写拦截_展示摘要(self, project_vol: tuple[Path, Path]):
        _, vol = project_vol
        v = review_tool_call(
            "source_track",
            {"action": "record", "entries": [{"url": "https://example.com/a", "kind": "paywall"}]},
            ep_dir=vol,
            scope="creative",
        )
        assert v.action == "allow"

        assert any("事实库" in t for t in bash_danger_tags("echo '{}' >> sources.jsonl"))
        assert not any("事实库" in t for t in bash_danger_tags("cat sources.jsonl"))

        s = tool_summary("source_track", {"action": "diff_serial", "url": "https://note.com/a", "current_items": ["p1", "p2"]})
        assert "diff_serial" in s and "2 篇" in s
        meta, prev = tool_result_preview(
            "source_track",
            {"action": "diff_serial", "url": "https://note.com/a", "current_items": ["p1", "p2"]},
            {"ok": True, "result": {"ok": True, "new_count": 1, "total_current": 2, "new_items": ["p2"]}},
        )
        assert meta == "新增 1 / 共 2 篇" and "p2" in prev
