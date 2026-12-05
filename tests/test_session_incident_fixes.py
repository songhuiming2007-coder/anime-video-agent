"""2026-12-05 春物会话复盘暴露的 P0/P1 回归测试。

覆盖：
1. P0-1：`--from-idea` 迁移同步带走 `_agent/session-models.json`（含空设置 / 源损坏兜底）；
2. P0-3：`claim_sid` 对 `_idea` 与普通期/企划目录区分锁冲突文案；
3. P0-4：`bash_danger_tags` + `review_tool_call` 拦截移动/重命名期目录（强制逐条审批）且不误伤期目录内文件移动；
4. P0-5：`_tool_bash` 在 `cwd` 不存在导致 `Popen` 启动异常时透传 `message` 与 `error`；
5. P1-2：`search_notes`（`source=notes`）优先命中 `notes/` 主笔记，其次审查报告，最后兜底 `fetch-log/`；
6. P1-3：规程（`director.md`/`production.md`/`idea.md`）、`run_pipeline` schema 与 `status.py` 09 提示到位。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from pipeline import paths
from pipeline.agent import cli, model_switch, session as session_mod, session_log, status_card, tools as tools_mod
from pipeline.agent.tools import ToolContext
from pipeline.status import inspect_episode


def _make_min_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    (repo / "data" / "episodes").mkdir(parents=True)
    (repo / "data" / "_idea").mkdir(parents=True)
    (repo / "data" / "library" / "notes").mkdir(parents=True)
    monkeypatch.setattr(paths, "ROOT", repo)
    return repo


def _write_resumable_session(log_dir: Path, sid: str) -> None:
    lines = [
        {"k": "session_start", "sid": sid, "seq": 1, "schema": session_log.SCHEMA, "ts": "2026-12-05T07:36:48Z"},
        {"k": "msg", "sid": sid, "seq": 2, "turn_id": "t1", "origin": "user", "message": {"role": "user", "content": "聊聊选题"}, "ts": "2026-12-05T07:36:49Z"},
        {"k": "msg", "sid": sid, "seq": 3, "turn_id": "t1", "origin": "assistant", "message": {"role": "assistant", "content": "好"}, "ts": "2026-12-05T07:36:50Z"},
        {"k": "turn_end", "sid": sid, "seq": 4, "turn_id": "t1", "stopped": "done", "ts": "2026-12-05T07:36:51Z"},
    ]
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / session_log.LOG_NAME).write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in lines) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# P0-1：--from-idea 迁移 session-models.json
# ---------------------------------------------------------------------------


def test_from_idea_migrates_session_model_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_min_repo(tmp_path, monkeypatch)
    idea_dir = repo / "data" / "_idea"
    sid = "5bfc206c48c27502"
    _write_resumable_session(idea_dir, sid)
    model_switch.save(idea_dir, sid, model_switch.Override(model="google/gemini-4-argon", reasoning_effort="medium"))

    target = repo / "data" / "episodes" / "2026-12-05-春物-测试"
    target.mkdir(parents=True)
    rc, moved = cli.migrate_idea_session(target, sid)
    assert (rc, moved) == (0, True)

    override, warn = model_switch.load(target, sid)
    assert warn is None
    assert override == model_switch.Override(model="google/gemini-4-argon", reasoning_effort="medium")


def test_model_switch_copy_entry_skips_empty_and_corrupt_source(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    sid = "aaaaaaaaaaaaaaaa"

    # 空设置：不在目标建空文件
    model_switch.copy_entry(src, dst, sid)
    assert not model_switch.store_path(dst).exists()

    # 源文件损坏：不抛异常、不污染目标
    bad_path = model_switch.store_path(src)
    bad_path.parent.mkdir(parents=True, exist_ok=True)
    bad_path.write_text("{not-json", encoding="utf-8")
    model_switch.copy_entry(src, dst, sid)
    assert not model_switch.store_path(dst).exists()


# ---------------------------------------------------------------------------
# P0-3：claim_sid 区分选题会话与普通期会话文案
# ---------------------------------------------------------------------------


def test_claim_sid_lock_message_distinguishes_idea_and_episode(tmp_path: Path) -> None:
    sid = "5bfc206c48c27502"
    idea_dir = tmp_path / "data" / "_idea"
    ep_dir = tmp_path / "data" / "episodes" / "2026-12-05-春物-测试"
    idea_dir.mkdir(parents=True)
    ep_dir.mkdir(parents=True)

    # 写入当前活 Python 进程 PID 模拟另一进程持锁
    for d in (idea_dir, ep_dir):
        pid_file = d / "_agent" / "live" / f"{sid}.pid"
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(str(os.getpid()), encoding="utf-8")

    with pytest.raises(session_log.SessionLocked) as exc_idea:
        session_log.claim_sid(idea_dir, sid)
    assert "另一个选题会话进行中" in str(exc_idea.value)

    with pytest.raises(session_log.SessionLocked) as exc_ep:
        session_log.claim_sid(ep_dir, sid)
    assert "另一个会话进程进行中" in str(exc_ep.value)
    assert "选题会话" not in str(exc_ep.value)


# ---------------------------------------------------------------------------
# P0-4：bash 硬危险拦截移动/重命名期目录 + 不误伤期目录内文件移动
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        'mv "/Volumes/Samsung T7/anime-video-data/episodes/春物-一色彩羽" "/Volumes/Samsung T7/anime-video-data/episodes/2026-12-05-春物-一色彩羽" && ln -s "2026-12-05-春物-一色彩羽" "/Volumes/Samsung T7/anime-video-data/episodes/春物-一色彩羽"',
        "mv data/episodes/ep1 data/episodes/2026-12-05-ep1",
        "mv -t /tmp data/episodes/ep1",
        "mv . ../2026-12-05-ep1",
        'mv "$PWD" ../2026-12-05-ep1',
        "mv ../03-破晓淬火 ../03-新名",
        "mv data/episodes/Aimer-传奇企划志/03-破晓淬火 data/episodes/Aimer-传奇企划志/03-新名",
        'python3 -c "import os; os.rename(\'data/episodes/ep1\', \'data/episodes/ep2\')"',
    ],
)
def test_bash_danger_tags_catches_episode_dir_move(cmd: str, tmp_path: Path) -> None:
    ep_dir = tmp_path / "data" / "episodes" / "Aimer-传奇企划志" / "03-破晓淬火"
    ep_dir.mkdir(parents=True)
    tags = status_card.bash_danger_tags(cmd, episode_dir=ep_dir)
    assert "[移动/重命名期目录]" in tags


@pytest.mark.parametrize(
    "cmd",
    [
        "mv 07-cover/a.png 07-cover/b.png",
        "mv data/episodes/ep1/07-cover/a.png data/episodes/ep1/07-cover/b.png",
        "mv data/episodes/ep1/tmp.txt data/episodes/ep1/final.txt",
        "mv /tmp/cover.png .",
        "mv /tmp/cover.png ./",
        "mv /tmp/cover.png data/episodes/ep1/",
        "mv /tmp/cover.png data/episodes/Aimer-传奇企划志/03-破晓淬火",
    ],
)
def test_bash_danger_tags_allows_normal_file_moves_in_episode(cmd: str, tmp_path: Path) -> None:
    ep_dir = tmp_path / "data" / "episodes" / "Aimer-传奇企划志" / "03-破晓淬火"
    ep_dir.mkdir(parents=True)
    tags = status_card.bash_danger_tags(cmd, episode_dir=ep_dir)
    assert "[移动/重命名期目录]" not in tags


def test_review_tool_call_blocks_session_allow_for_episode_move(tmp_path: Path) -> None:
    ep_dir = tmp_path / "data" / "episodes" / "ep1"
    ep_dir.mkdir(parents=True)
    verdict = session_mod.review_tool_call(
        "bash",
        {"command": "mv data/episodes/ep1 data/episodes/2026-12-05-ep1", "description": "重命名期目录"},
        ep_dir=ep_dir,
        scope="creative",
        turn_id="t1",
        status=None,
        root=tmp_path,
    )
    assert verdict.action == "ask"
    assert verdict.allow_key is None
    assert verdict.request is not None
    assert "[移动/重命名期目录]" in verdict.request.card_text


# ---------------------------------------------------------------------------
# P0-5：_tool_bash 透传启动异常 message 与 error
# ---------------------------------------------------------------------------


def test_tool_bash_surfaces_popen_startup_error_message(tmp_path: Path) -> None:
    missing_ep = tmp_path / "data" / "episodes" / "already-renamed"
    ctx = ToolContext(scope="creative", episode_dir=missing_ep, root=tmp_path, confirmed=True)
    res = tools_mod._tool_bash({"command": "echo hi"}, ctx)
    assert res["ok"] is False
    assert res["returncode"] is None
    assert "执行器启动异常" in res.get("message", "")
    assert res.get("error") == res.get("message")


# ---------------------------------------------------------------------------
# P1-2：search_notes 按目录优先级扫描（notes 主笔记 > 审查报告 > 自定义 > fetch-log）
# ---------------------------------------------------------------------------


def test_search_notes_prioritizes_notes_over_fetch_log_and_reviews(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    lib = root / "data" / "library"
    (lib / "notes").mkdir(parents=True)
    (lib / "fetch-log" / "aaa").mkdir(parents=True)
    (lib / "timeline").mkdir(parents=True)

    # 制造超过 limit 的 fetch-log 噪音，验证不再挤掉 notes/ 主笔记
    for i in range(6):
        (lib / "fetch-log" / "aaa" / f"dump-{i}.txt").write_text(f"小花喵 抓取噪音 {i}", encoding="utf-8")
    (lib / "notes" / "化物语-对抗审查报告-2026.md").write_text("审查找到了喵", encoding="utf-8")
    (lib / "notes" / "尼古喵喵.md").write_text("尼古喵喵正片完整笔记", encoding="utf-8")
    (lib / "timeline" / "t.md").write_text("时间线里的喵", encoding="utf-8")

    ctx = ToolContext(scope="idea", root=root)
    res_small = tools_mod._tool_search_notes({"query": "喵", "limit": 3}, ctx)
    paths_small = [h["path"] for h in res_small["hits"]]
    assert paths_small[0] == "notes/尼古喵喵.md"
    assert paths_small[1] == "notes/化物语-对抗审查报告-2026.md"
    assert paths_small[2] == "timeline/t.md"
    assert all(not p.startswith("fetch-log/") for p in paths_small)

    # 放大 limit 时，fetch-log 仍作为兜底排在最后可命中
    res_large = tools_mod._tool_search_notes({"query": "喵", "limit": 10}, ctx)
    paths_large = [h["path"] for h in res_large["hits"]]
    assert paths_large[:3] == ["notes/尼古喵喵.md", "notes/化物语-对抗审查报告-2026.md", "timeline/t.md"]
    assert any(p.startswith("fetch-log/") for p in paths_large[3:])


# ---------------------------------------------------------------------------
# P1-3：规程、工具 schema 与 09 提示到位
# ---------------------------------------------------------------------------


def test_prompts_and_status_cover_p1_3_updates(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[1]
    director = (repo / "config" / "agent" / "scopes" / "director.md").read_text(encoding="utf-8")
    production = (repo / "config" / "agent" / "scopes" / "production.md").read_text(encoding="utf-8")
    idea = (repo / "config" / "agent" / "scopes" / "idea.md").read_text(encoding="utf-8")

    assert "禁改活期/企划目录名" in director
    assert "不等于未手动上传" in director
    for flag in ("--call", "--blocked", "--symptom", "--expected", "--repro", "--why"):
        assert flag in production
        assert flag in tools_mod.TOOL_SCHEMAS["run_pipeline"]["description"]
    assert "YYYY-MM-DD-" in idea
    assert "须给全名" in idea
    assert "不编精确分钟分段" in idea

    # status.py 09 阶段附带本地未填卡提示
    ep = tmp_path / "2026-12-05-测试期"
    ep.mkdir()
    (ep / "01-topic.md").write_text("---\n番: 春物\n类型: 杂谈\n模式: 立论\n张力: A vs B\n---\n", encoding="utf-8")
    (ep / "02-script.md").write_text("# 稿\n", encoding="utf-8")
    (ep / "02-diff.patch").write_text("ok\n", encoding="utf-8")
    audio_dir = ep / "03-audio"
    audio_dir.mkdir()
    (audio_dir / "manifest.json").write_text(json.dumps({"segments": [{"id": 1}]}), encoding="utf-8")
    (ep / "04-clips.json").write_text("{}", encoding="utf-8")
    (ep / "04-clips.approved.json").write_text("{}", encoding="utf-8")
    (ep / "05-final.mp4").write_bytes(b"mp4")
    (ep / "06-check.log").write_text("PASS\n", encoding="utf-8")
    (ep / "07-titles.md").write_text("# 标题\n## 简介\n内容\n## 标签\n#春物\n", encoding="utf-8")
    (ep / "08-cover.jpg").write_bytes(b"jpg")
    (ep / "08-cover-vertical.jpg").write_bytes(b"jpg")
    (ep / "08-cover-4x3.jpg").write_bytes(b"jpg")
    st = inspect_episode(ep)
    assert st.current_step == "09 人工发布"
    assert "交付物已齐备" in (st.block_reason or "")
    assert "若已在平台手动上传而未在本地填 09 卡" in (st.next_action or "")
