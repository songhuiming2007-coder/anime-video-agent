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


def test_model_switch_copy_entry_effort_only_empty_and_corrupt_source(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    sid = "aaaaaaaaaaaaaaaa"

    # 空设置：返回 None 且不在目标建空文件
    assert model_switch.copy_entry(src, dst, sid) is None
    assert not model_switch.store_path(dst).exists()

    # 仅设置 reasoning_effort（model=None）也能完整迁移，并支持重映射 dst_sid
    effort_sid = "bbbbbbbbbbbbbbbb"
    model_switch.save(src, effort_sid, model_switch.Override(model=None, reasoning_effort="high"))
    assert model_switch.copy_entry(src, dst, effort_sid, dst_sid="cccccccccccccccc") is None
    loaded, warn = model_switch.load(dst, "cccccccccccccccc")
    assert warn is None
    assert loaded == model_switch.Override(model=None, reasoning_effort="high")

    # 源文件损坏：返回告警文案、不抛异常、不污染目标
    bad_src = tmp_path / "bad_src"
    bad_dst = tmp_path / "bad_dst"
    bad_src.mkdir()
    bad_dst.mkdir()
    bad_path = model_switch.store_path(bad_src)
    bad_path.parent.mkdir(parents=True, exist_ok=True)
    bad_path.write_text("{not-json", encoding="utf-8")
    warn_msg = model_switch.copy_entry(bad_src, bad_dst, sid)
    assert warn_msg is not None and "无法解析" in warn_msg
    assert not model_switch.store_path(bad_dst).exists()


def test_from_idea_warns_to_stderr_when_model_migration_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_min_repo(tmp_path, monkeypatch)
    idea_dir = repo / "data" / "_idea"
    sid1 = "1111111111111111"
    _write_resumable_session(idea_dir, sid1)
    bad_path = model_switch.store_path(idea_dir)
    bad_path.parent.mkdir(parents=True, exist_ok=True)
    bad_path.write_text("{broken", encoding="utf-8")

    target1 = repo / "data" / "episodes" / "2026-12-05-春物-告警1"
    target1.mkdir(parents=True)
    rc, moved = cli.migrate_idea_session(target1, sid1)
    assert (rc, moved) == (0, True)
    err1 = capsys.readouterr().err
    assert "[WARN]" in err1 and "会话模型设置未迁入" in err1

    # copy_entry 抛 OSError 时同样向 stderr 打 [WARN] 且不阻断建期
    sid2 = "2222222222222222"
    _write_resumable_session(idea_dir, sid2)
    target2 = repo / "data" / "episodes" / "2026-12-05-春物-告警2"
    target2.mkdir(parents=True)

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(model_switch, "copy_entry", boom)
    rc2, moved2 = cli.migrate_idea_session(target2, sid2)
    assert (rc2, moved2) == (0, True)
    err2 = capsys.readouterr().err
    assert "[WARN]" in err2 and "disk full" in err2


def test_restore_session_sid_collision_copies_model_override(tmp_path: Path) -> None:
    ep = tmp_path / "data" / "episodes" / "2026-12-05-春物-还原"
    ep.mkdir(parents=True)
    orig_sid = "5bfc206c48c27502"
    _write_resumable_session(ep, orig_sid)
    model_switch.save(ep, orig_sid, model_switch.Override(model="google/gemini-4-argon", reasoning_effort="high"))

    # 先把 orig_sid 移入回收站，再在原日志写一条同 sid 记录制造碰撞
    lease1 = session_log.EpisodeLease.acquire(ep)
    try:
        moved, trash_path = session_log.move_session_to_trash(lease1, orig_sid)
    finally:
        lease1.close()
    assert moved > 0
    _write_resumable_session(ep, orig_sid)

    lease2 = session_log.EpisodeLease.acquire(ep)
    try:
        restored_sid, count, _ = session_log.restore_trash_file(lease2, trash_path.name)
    finally:
        lease2.close()
    assert count > 0
    assert restored_sid != orig_sid
    override, warn = model_switch.load(ep, restored_sid)
    assert warn is None
    assert override == model_switch.Override(model="google/gemini-4-argon", reasoning_effort="high")


# ---------------------------------------------------------------------------
# P0-3：claim_sid 区分选题会话与普通期会话文案
# ---------------------------------------------------------------------------


def test_claim_sid_lock_message_distinguishes_idea_and_episode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_min_repo(tmp_path, monkeypatch)
    sid = "5bfc206c48c27502"
    idea_dir = repo / "data" / "_idea"
    ep_dir = repo / "data" / "episodes" / "2026-12-05-春物-测试"
    ep_named_idea = repo / "data" / "episodes" / "_idea"
    ep_dir.mkdir(parents=True)
    ep_named_idea.mkdir(parents=True)

    # 软链 data/_idea -> external/idea-store
    ext_repo = tmp_path / "repo_symlink"
    (ext_repo / "data").mkdir(parents=True)
    real_idea = tmp_path / "idea-store"
    real_idea.mkdir(parents=True)
    sym_idea = ext_repo / "data" / "_idea"
    os.symlink(real_idea, sym_idea)

    # 写入当前活 Python 进程 PID 模拟另一进程持锁
    for d in (idea_dir, ep_dir, ep_named_idea, real_idea):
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

    # data/episodes/_idea 是期目录下名为 _idea 的目录，不得误报为选题会话
    with pytest.raises(session_log.SessionLocked) as exc_ep_idea:
        session_log.claim_sid(ep_named_idea, sid)
    assert "另一个会话进程进行中" in str(exc_ep_idea.value)
    assert "选题会话" not in str(exc_ep_idea.value)

    # data/_idea 为软链指向 idea-store 时，无论传软链路径还是目标路径均应识别为选题会话
    monkeypatch.setattr(paths, "ROOT", ext_repo)
    for target in (sym_idea, real_idea):
        with pytest.raises(session_log.SessionLocked) as exc_sym:
            session_log.claim_sid(target, sid)
        assert "另一个选题会话进行中" in str(exc_sym.value)


def test_pid_alive_matches_macos_framework_uppercase_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """macOS Framework Python 的 `ps -o comm=` 路径含大写 Python，判活必须忽略大小写。"""
    import subprocess
    from pipeline.agent import session_log

    pid_file = tmp_path / "sid.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 0,
            stdout="/Library/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python\n",
            stderr="",
        ),
    )
    assert session_log._pid_alive(pid_file) is True

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="/usr/sbin/syslogd\n", stderr=""),
    )
    assert session_log._pid_alive(pid_file) is False


# ---------------------------------------------------------------------------
# P0-4：bash 硬危险拦截移动/重命名期目录 + 不误伤期目录内文件移动
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        'mv "/Volumes/Samsung T7/anime-video-data/episodes/春物-一色彩羽" "/Volumes/Samsung T7/anime-video-data/episodes/2026-12-05-春物-一色彩羽" && ln -s "2026-12-05-春物-一色彩羽" "/Volumes/Samsung T7/anime-video-data/episodes/春物-一色彩羽"',
        "mv data/episodes/ep1 data/episodes/2026-12-05-ep1",
        "mv -t /tmp data/episodes/ep1",
        "mv -t/tmp a.txt data/episodes/ep1",
        "mv -ft /tmp data/episodes/ep1",
        "mv -ft/tmp a.txt data/episodes/ep1",
        "mv . ../2026-12-05-ep1",
        "mv ./. ../2026-12-05-ep1",
        'mv "$PWD" ../2026-12-05-ep1',
        "mv ../03-破晓淬火 ../03-新名",
        "mv .. ../企划新名",
        "cd .. && mv 03-破晓淬火 03-新名",
        "pushd .. && mv 03-破晓淬火 03-新名",
        "(cd .. && mv 03-破晓淬火 03-新名)",
        "set -e\nmv data/episodes/ep1 data/episodes/ep2",
        "# rename episode\nmv data/episodes/ep1 data/episodes/ep2",
        "mv 2>&1 data/episodes/ep1 data/episodes/ep2",
        "mv &>/dev/null data/episodes/ep1 data/episodes/ep2",
        "{ mv data/episodes/ep1 data/episodes/ep2; }",
        "mv data/episodes/ep1/. data/episodes/ep2",
        "mv data/episodes/ep1/../ep1 data/episodes/ep2",
        "mv data/episodes//ep1 data/episodes/ep2",
        "env -i mv data/episodes/ep1 data/episodes/ep2",
        "command -p mv data/episodes/ep1 data/episodes/ep2",
        "exec -a fake_mv mv data/episodes/ep1 data/episodes/ep2",
        'bash -c "mv data/episodes/ep1 data/episodes/ep2"',
        'bash -c -- "mv data/episodes/ep1 data/episodes/ep2"',
        'eval "mv data/episodes/ep1 data/episodes/ep2"',
        "eval mv data/episodes/ep1 data/episodes/ep2",
        "mv data/episodes/Aimer-传奇企划志/03-破晓淬火 data/episodes/Aimer-传奇企划志/03-新名",
        'python3 -c "import os; os.rename(\'data/episodes/ep1\', \'data/episodes/ep2\')"',
        'python3 -c "from pathlib import Path; Path(\'data/episodes/ep1\').replace(\'data/episodes/ep2\')"',
        'python3 -c "from pathlib import Path; Path(\'data/episodes/ep1\').replace(Path(\'data/episodes/ep2\'))"',
        'python3 -c "from os import rename; rename(\'.\', \'../ep2\')"',
        'python3 -c "import os; os.rename(os.getcwd(), \'../ep2\')"',
    ],
)
def test_bash_danger_tags_catches_episode_dir_move(cmd: str, tmp_path: Path) -> None:
    ep_dir = tmp_path / "data" / "episodes" / "Aimer-传奇企划志" / "03-破晓淬火"
    ep_dir.mkdir(parents=True)
    tags = status_card.bash_danger_tags(cmd, episode_dir=ep_dir)
    assert "[移动/重命名期目录]" in tags


def test_bash_danger_tags_catches_non_active_volume_move_from_project_and_idea(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_min_repo(tmp_path, monkeypatch)
    proj = repo / "data" / "episodes" / "Aimer-传奇企划志"
    vol = proj / "03-破晓淬火"
    vol.mkdir(parents=True)
    (proj / "00-project.md").write_text("企划: Aimer\n", encoding="utf-8")
    (vol / "01-topic.md").write_text("# t\n", encoding="utf-8")

    # 企划会话下相对移动成员卷目录
    assert "[移动/重命名期目录]" in status_card.bash_danger_tags("mv 03-破晓淬火 03-新名", episode_dir=proj)
    # 选题会话（episode_dir=None）移动企划成员卷目录
    assert "[移动/重命名期目录]" in status_card.bash_danger_tags(
        "mv data/episodes/Aimer-传奇企划志/03-破晓淬火 data/episodes/Aimer-传奇企划志/03-新名",
        episode_dir=None,
    )
    # Python 移动企划成员卷目录
    assert "[移动/重命名期目录]" in status_card.bash_danger_tags(
        'python3 -c "import os; os.rename(\'data/episodes/Aimer-传奇企划志/03-破晓淬火\', \'data/episodes/Aimer-传奇企划志/03-新名\')"',
        episode_dir=None,
    )
    # 企划内非卷普通工作子目录（无 01-topic.md / session.jsonl / _agent）改名不误伤
    assets_dir = proj / "assets"
    assets_dir.mkdir()
    assert "[移动/重命名期目录]" not in status_card.bash_danger_tags("mv assets assets-bak", episode_dir=proj)
    assert "[移动/重命名期目录]" not in status_card.bash_danger_tags(
        "mv data/episodes/Aimer-传奇企划志/assets data/episodes/Aimer-传奇企划志/assets-bak",
        episode_dir=None,
    )
    # 但企划会话里移动普通文件（如非目录且带后缀）或其它普通期下 tmp.txt 不误伤
    plain = repo / "data" / "episodes" / "ep1"
    plain.mkdir(parents=True)
    (plain / "tmp.txt").write_text("x", encoding="utf-8")
    assert "[移动/重命名期目录]" not in status_card.bash_danger_tags(
        "mv data/episodes/ep1/tmp.txt data/episodes/ep1/final.txt",
        episode_dir=None,
    )


@pytest.mark.parametrize(
    "cmd",
    [
        "mv 07-cover/a.png 07-cover/b.png",
        "mv data/episodes/ep1/07-cover/a.png data/episodes/ep1/07-cover/b.png",
        "mv data/episodes/ep1/tmp.txt data/episodes/ep1/final.txt",
        "mv /tmp/cover.png .",
        "mv /tmp/cover.png ./",
        "mv /tmp/cover.png . 2>&1",
        "mv /tmp/cover.png . 2>/dev/null",
        "mv /tmp/cover.png data/episodes/ep1/",
        "mv /tmp/cover.png data/episodes/ep1/ 2>/dev/null",
        "mv /tmp/cover.png data/episodes/Aimer-传奇企划志/03-破晓淬火",
        'python3 -c "import os; os.rename(\'data/episodes/Aimer-传奇企划志/03-破晓淬火/07-cover/a.png\', \'data/episodes/Aimer-传奇企划志/03-破晓淬火/07-cover/b.png\')"',
        'python3 -c "import shutil; shutil.move(\'/tmp/cover.png\', \'.\')"',
        'python3 -c "import pandas as pd; p=\'data/episodes/ep1/data.csv\'; df.rename(columns={\'a\':\'b\'})"',
        'python3 -c "from pathlib import Path; t=(Path(\'.\')/\'02-script.md\').read_text().replace(\'a\',\'b\'); print(t)"',
        'python3 -c "from pathlib import Path; print([f.name.replace(\'.png\',\'.jpg\') for f in Path.cwd().glob(\'*.png\')])"',
        'python3 -c "import os; print(os.getcwd().replace(\'/\',\'_\'))"',
        'python3 -c "from pathlib import Path; ep=Path(\'data/episodes/ep1\'); print((ep/\'01-topic.md\').read_text().replace(\'a\',\'b\'))"',
        'python3 -c "from pathlib import Path; (Path(\'.\')/\'07-cover\'/\'a.png\').rename(\'07-cover/b.png\')"',
    ],
)
def test_bash_danger_tags_allows_normal_file_moves_in_episode(cmd: str, tmp_path: Path) -> None:
    ep_dir = tmp_path / "data" / "episodes" / "Aimer-传奇企划志" / "03-破晓淬火"
    ep_dir.mkdir(parents=True)
    tags = status_card.bash_danger_tags(cmd, episode_dir=ep_dir)
    assert "[移动/重命名期目录]" not in tags


def test_bash_danger_tags_str_replace_no_catastrophic_backtracking(tmp_path: Path) -> None:
    import time

    ep_dir = tmp_path / "data" / "episodes" / "ep1"
    ep_dir.mkdir(parents=True)
    long_arg = "a" * 2000
    cmd = f'python3 -c "print(s.replace(\'{long_arg}\', \'b\'))"'
    t0 = time.perf_counter()
    tags = status_card.bash_danger_tags(cmd, episode_dir=ep_dir)
    elapsed = time.perf_counter() - t0
    assert tags == []
    assert elapsed < 0.05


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


def test_tool_bash_surfaces_popen_startup_error_message_scrubbed_and_previewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_val = "sk-supersecret-startup-123456"
    monkeypatch.setenv("AVA_TEST_SECRET_KEY", secret_val)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "agent.local.json").write_text(
        json.dumps({"api_key_env": "AVA_TEST_SECRET_KEY"}), encoding="utf-8"
    )
    missing_ep = tmp_path / "data" / "episodes" / f"renamed-{secret_val}"
    ctx = ToolContext(scope="creative", episode_dir=missing_ep, root=tmp_path, confirmed=True)
    res = tools_mod._tool_bash({"command": "echo hi"}, ctx)
    assert res["ok"] is False
    assert res["returncode"] is None
    assert "执行器启动异常" in res.get("message", "")
    assert res.get("error") == res.get("message")
    assert secret_val not in res["message"]
    assert "[已脱敏]" in res["message"]

    meta, preview = session_mod.tool_result_preview("bash", {"command": "echo hi"}, {"ok": True, "result": res})
    assert meta == "执行失败"
    assert preview is not None and "执行器启动异常" in preview


# ---------------------------------------------------------------------------
# P1-2：search_notes 按目录优先级扫描（notes 主笔记 > 审查报告 > notes/_research & timeline > fetch-log > _history）
# ---------------------------------------------------------------------------


def test_search_notes_prioritizes_notes_over_history_and_fetch_log_and_accurate_truncated(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    lib = root / "data" / "library"
    (lib / "notes" / "_history").mkdir(parents=True)
    (lib / "notes" / "_research").mkdir(parents=True)
    (lib / "notes" / "series").mkdir(parents=True)
    (lib / "fetch-log" / "aaa").mkdir(parents=True)
    (lib / "timeline").mkdir(parents=True)

    # 制造超过 limit 的 fetch-log 与 notes/_history 噪音，验证不再挤掉主笔记、子目录研究与 timeline
    for i in range(6):
        (lib / "fetch-log" / "aaa" / f"dump-{i}.txt").write_text(f"小花喵 抓取噪音 {i}", encoding="utf-8")
        (lib / "notes" / "_history" / f"old-{i}.md").write_text(f"废弃覆盖快照喵 {i}", encoding="utf-8")
    (lib / "notes" / "化物语-对抗审查报告-2026.md").write_text("审查找到了喵", encoding="utf-8")
    (lib / "notes" / "尼古喵喵.md").write_text("尼古喵喵正片完整笔记", encoding="utf-8")
    (lib / "notes" / "series" / "arc.md").write_text("常规子目录里的喵", encoding="utf-8")
    (lib / "notes" / "_research" / "deep.md").write_text("研究目录里的喵", encoding="utf-8")
    (lib / "timeline" / "t.md").write_text("时间线里的喵", encoding="utf-8")
    (lib / "loose.md").write_text("根目录散落的喵", encoding="utf-8")

    ctx = ToolContext(scope="idea", root=root)
    res_top = tools_mod._tool_search_notes({"query": "喵", "limit": 5}, ctx)
    paths_top = [h["path"] for h in res_top["hits"]]
    assert paths_top == [
        "notes/尼古喵喵.md",
        "notes/化物语-对抗审查报告-2026.md",
        "notes/series/arc.md",
        "notes/_research/deep.md",
        "timeline/t.md",
    ]
    assert res_top["truncated"] is True

    # 放大 limit 时，根散文件 → fetch-log → notes/_history 依序兜底排在最后
    res_all = tools_mod._tool_search_notes({"query": "喵", "limit": 20}, ctx)
    paths_all = [h["path"] for h in res_all["hits"]]
    assert paths_all[:6] == [
        "notes/尼古喵喵.md",
        "notes/化物语-对抗审查报告-2026.md",
        "notes/series/arc.md",
        "notes/_research/deep.md",
        "timeline/t.md",
        "loose.md",
    ]
    first_fetch = next(i for i, p in enumerate(paths_all) if p.startswith("fetch-log/"))
    first_hist = next(i for i, p in enumerate(paths_all) if p.startswith("notes/_history/"))
    assert first_fetch < first_hist
    assert res_all["truncated"] is False

    # 精确等于 limit 时 truncated 必须为 False，多出 1 条才为 True
    exact_root = tmp_path / "exact_repo"
    exact_notes = exact_root / "data" / "library" / "notes"
    exact_notes.mkdir(parents=True)
    (exact_notes / "a.md").write_text("独一无二词", encoding="utf-8")
    (exact_notes / "b.md").write_text("独一无二词", encoding="utf-8")
    exact_ctx = ToolContext(scope="idea", root=exact_root)
    res_exact = tools_mod._tool_search_notes({"query": "独一无二词", "limit": 2}, exact_ctx)
    assert len(res_exact["hits"]) == 2
    assert res_exact["truncated"] is False
    res_trunc = tools_mod._tool_search_notes({"query": "独一无二词", "limit": 1}, exact_ctx)
    assert len(res_trunc["hits"]) == 1
    assert res_trunc["truncated"] is True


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
