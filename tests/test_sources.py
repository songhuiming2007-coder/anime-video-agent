"""调研覆盖台账（pipeline/sources.py）与 source_track 工具端到端测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pipeline import facts, sources
from pipeline.agent import compact, fetch_log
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


def _seed_verified_fact(root: Path, target_dir: Path, url: str, text: str) -> None:
    (root / "data").mkdir(parents=True, exist_ok=True)
    fetch_log.record(kind="fetch", url=url, final_url=url, text=text, sid="s-seed", root=root)
    out = facts.add(
        [{"claim": f"来自 {url} 的核实事实", "url": url, "excerpts": [text], "proposed_level": "一手"}],
        target=target_dir,
        sid="s-seed",
        root=root,
    )
    assert out["results"][0]["match"] == "exact"


class TestSourcesCore:
    def test_record_幂等upsert_不覆写已关闭状态_且禁止绕过resolve关单(self, tmp_path: Path):
        u1 = "https://example.com/interview?p=2"
        out1 = sources.record(
            [
                {"url": u1, "kind": "partial", "title": "长访谈", "note": "仅读完 p1-p2，剩余 p3-p5"},
                {"url": "https://note.com/author/n/paid", "kind": "paywall", "note": "月费 500 日元"},
            ],
            target=tmp_path,
            sid="s1",
        )
        assert [r["id"] for r in out1["results"]] == ["S001", "S002"]
        md = (tmp_path / "sources.md").read_text(encoding="utf-8")
        assert "S001" in md and "未读完" in md and "付费墙" in md

        # 禁止经 record 直接写 status=resolved/skipped 绕过 resolve
        bad_close = sources.record(
            [{"url": "https://note.com/author/n/paid", "kind": "paywall", "status": "skipped"}],
            target=tmp_path,
            sid="s2",
        )
        assert bad_close["results"][0]["ok"] is False and "resolve" in bad_close["results"][0]["error"]

        # 经 resolve 闭环 S002 后，再次 record 更新备注且省略 status → 必须保留 skipped，不得意外重开
        sources.resolve("S002", status="skipped", note="人确认暂不订阅", target=tmp_path, sid="s2")
        upd = sources.record(
            [{"url": "https://note.com/author/n/paid", "kind": "paywall", "note": "补充目录摘要"}],
            target=tmp_path,
            sid="s3",
        )
        assert upd["results"][0]["ok"] is True and upd["results"][0]["status"] == "skipped"
        assert sources.load(tmp_path)[1]["status"] == "skipped"

        # 同 URL 带 fragment 再次登记 → 原地更新保留 S001，不产生 S003
        out2 = sources.record(
            [{"url": u1 + "#top", "kind": "blocked_403", "note": "p3 起返回 403"}],
            target=tmp_path,
            sid="s4",
        )
        assert out2["results"][0]["id"] == "S001" and out2["results"][0]["updated"] is True
        loaded = sources.load(tmp_path)
        assert len(loaded) == 2 and loaded[0]["kind"] == "blocked_403"

    def test_diff_serial_无捷径_未核实拒推水位_核实后放行_且发现新篇重开非serial源(self, tmp_path: Path):
        serial_url = "https://note.com/ryo/m/diary"
        p1 = "https://note.com/ryo/n/001"
        p2 = "https://note.com/ryo/n/002"
        p3 = "https://note.com/ryo/n/003"

        # 先把同一个 URL 登记为 paywall 并关闭，测试 diff_serial 发现新篇目时自动升 serial + 重开 open
        sources.record([{"url": serial_url, "kind": "paywall", "title": "旧专栏"}], target=tmp_path, sid="s0")
        sources.resolve("S001", status="resolved", note="已订阅", target=tmp_path, sid="s0")

        # diff_serial 绝不提前推进水位，且发现新篇目自动升级为 serial + open
        d1 = sources.diff_serial(serial_url, [p1, p2], target=tmp_path, sid="s1", title="连载日记")
        assert d1["is_registered"] is True
        assert d1["kind"] == "serial" and d1["status"] == "open"
        assert d1["new_items"] == [p1, p2]
        assert d1["seen_count"] == 0
        assert "mark_seen" not in sources.SOURCE_TRACK_SCHEMA["parameters"]["properties"]

        # 未做 fact_add 也未给 skip_reason → mark_seen 必须拒绝空推水位
        with pytest.raises(ValueError, match="尚未在 facts.jsonl 中完成有效 fact_add"):
            sources.mark_seen(serial_url, [p1, p2], target=tmp_path, sid="s2")

        # 为 p1 写入有效 fact_add，p2 显式说明无新事实可摘录
        _seed_verified_fact(tmp_path, tmp_path, p1, "这是第一篇连载里的关键录音室回忆。")
        ms1 = sources.mark_seen(serial_url, [p1 + "/"], target=tmp_path, sid="s2")
        assert ms1["added"] == 1 and ms1["seen_count"] == 1
        ms2 = sources.mark_seen(serial_url, [p2 + "#sec"], target=tmp_path, sid="s2", skip_reason="纯演出日程通知无新事实")
        assert ms2["added"] == 1 and ms2["seen_count"] == 2

        # 目录新增 p3 后再次比对，仅返回 [p3]
        d3 = sources.diff_serial(serial_url, [p1, p2, p3], target=tmp_path, sid="s3")
        assert d3["new_items"] == [p3] and d3["new_count"] == 1 and d3["seen_count"] == 2

    def test_resolve_闭环与台账损坏显式告警绝不静默吞错(self, tmp_path: Path):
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

        # 人为写入损坏 JSON 行：状态卡、压缩锚点、summarize_open 都必须显式暴露故障，绝不假装正常
        with (tmp_path / "sources.jsonl").open("a", encoding="utf-8") as f:
            f.write("{broken json\n")
        bad_line = sources.status_card_line(tmp_path, area="project")
        assert bad_line is not None and "损坏 1 行" in bad_line
        bad_anchor = sources.disk_anchor(tmp_path, area="project")
        assert bad_anchor is not None and "损坏" in bad_anchor
        with pytest.raises(ValueError, match="损坏"):
            sources.summarize_open(tmp_path)

    def test_非法参数诚实拒绝(self, tmp_path: Path):
        out = sources.record([{"url": "ftp://bad", "kind": "paywall"}], target=tmp_path, sid="s1")
        assert out["results"][0]["ok"] is False
        with pytest.raises(ValueError, match="resolved"):
            sources.resolve("S001", status="open", target=tmp_path, sid="s1")
        with pytest.raises(ValueError, match="未找到"):
            sources.mark_seen("https://note.com/missing", ["item1"], target=tmp_path, sid="s1", skip_reason="测试")


class TestSourceTrackToolAndContext:
    def test_企划卷默认写企划目录_单期写当期目录_无期拒绝_且mark_seen跨本卷与企划核验(
        self, tmp_path: Path, project_vol: tuple[Path, Path]
    ):
        proj, vol = project_vol
        args = {"action": "record", "entries": [{"url": "https://example.com/403", "kind": "blocked_403", "note": "403"}]}

        out_vol = _tool_source_track(args, ToolContext(episode_dir=vol, project_dir=proj, session_kind="volume", root=tmp_path, session_id="v1"))
        assert out_vol["scope"] == "project"
        assert len(sources.load(proj)) == 1 and len(sources.load(vol)) == 0

        # 连载文章事实写入本卷 facts.jsonl，在卷会话里 mark_seen 企划 sources.jsonl 也能核验通过
        s_url = "https://note.com/ryo/serial"
        art_url = "https://note.com/ryo/n/new1"
        _tool_source_track(
            {"action": "diff_serial", "url": s_url, "current_items": [art_url]},
            ToolContext(episode_dir=vol, project_dir=proj, session_kind="volume", root=tmp_path, session_id="v1"),
        )
        _seed_verified_fact(tmp_path, vol, art_url, "新连载文章里的本卷一手史料。")
        ms = _tool_source_track(
            {"action": "mark_seen", "url": s_url, "items": [art_url]},
            ToolContext(episode_dir=vol, project_dir=proj, session_kind="volume", root=tmp_path, session_id="v1"),
        )
        assert ms["added"] == 1 and ms["scope"] == "project"

        # 独立单期：无 project_dir，落当期目录
        solo = tmp_path / "solo-ep"
        solo.mkdir()
        out_solo = _tool_source_track(args, ToolContext(episode_dir=solo, project_dir=None, session_kind="episode", root=tmp_path, session_id="e1"))
        assert out_solo["scope"] == "episode" and len(sources.load(solo)) == 1

        # 无期会话：拒绝
        with pytest.raises(PermissionError, match=NO_EPISODE_MESSAGE[:6]):
            _tool_source_track(args, ToolContext(episode_dir=None, project_dir=None, root=tmp_path))

    def test_状态卡400字预算与企划事实压缩锚点(self, tmp_path: Path, project_vol: tuple[Path, Path]):
        proj, vol = project_vol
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
        assert "调研覆盖:" in vol_card and len(vol_card) <= 400
        assert "调研覆盖: 未覆盖边界 1（未读完1） · 追踪连载 1（企划 sources.jsonl）" in proj_card

        # 预算紧张时自动降级短行而不超上限
        tight = sources.status_card_line(proj, area="project", max_chars=24)
        assert tight is not None and len(tight) <= 24 and tight.startswith("调研覆盖:")

        # 卷会话跨卷写入企划 facts.jsonl 后，压缩锚点必须同时携带企划事实库计数与 sources 锚点
        (proj / "facts.jsonl").write_text(
            json.dumps({"id": "F001", "level": "一手", "claim": "跨卷事实"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        anchor = compact.facts_disk_anchor(vol, project_facts_dir=proj, sources_dir=proj, sources_area="project")
        assert anchor is not None
        assert "[磁盘企划事实库锚点]" in anchor and "area='project'" in anchor
        assert "[磁盘调研覆盖锚点]" in anchor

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
