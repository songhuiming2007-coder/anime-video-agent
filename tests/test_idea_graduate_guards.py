"""Batch 1 单测：bash 建期/源码出网硬危险守卫、空期补迁 `attach-idea` 与 `01-topic.md` frontmatter 模板。"""

from __future__ import annotations

from pathlib import Path

import pytest

from pipeline import paths
from pipeline.agent import cli, idea_ops, model_switch, session_log, session_titles
from pipeline.agent.bash_guards import EPISODE_CREATE_CLI_TAG, SOURCE_READ_TAG
from pipeline.agent.session import review_tool_call
from pipeline.agent.status_card import bash_danger_tags
from pipeline.status import inspect_episode
from tests.test_agent_tools import make_agent_root


def _seed_idea_session(root: Path, sid: str, *, text: str = "聊聊尼古喵喵", with_assistant: bool = True) -> None:
    lease = session_log.acquire_idea_lease(root)
    try:
        lease.begin(sid, resumed_from_seq=0)
        lease.append({"k": "session_start", "schema": 1, "episode": "", "scope_mode": "idea", "pid": 1})
        lease.append({"k": "turn_start", "turn_id": "t1", "scope": "idea", "step_key": "default"})
        lease.append({"k": "msg", "origin": "user", "turn_id": "t1", "message": {"role": "user", "content": text}})
        if with_assistant:
            lease.append({"k": "msg", "origin": "assistant", "turn_id": "t1", "message": {"role": "assistant", "content": "候选如下"}})
            lease.append({"k": "turn_end", "turn_id": "t1", "stopped": "done"})
    finally:
        lease.close()


class TestBashGuards:
    @pytest.mark.parametrize("cmd", [
        'ava new "2026-12-20-尼古喵喵-作死合集"',
        "ava new 2026-12-20-test --from-idea",
        'ava "new" 2026-12-20-x',
        '"ava" new 2026-12-20-x',
        ".venv/bin/ava new 2026-12-20-x",
        "$AVA_ROOT/.venv/bin/ava new 2026-12-20-x",
        "/Users/x/.venv/bin/ava new 2026-12-20-test",
        "uv run ava new 2026-12-20-test",
        "uv run --frozen ava new 2026-12-20-x",
        "uv run --no-sync ava new 2026-12-20-x",
        "uv -q run ava new 2026-12-20-x",
        "uv --project . run ava new 2026-12-20-x",
        "ava new-project 测试企划",
        "ava attach-idea 2026-12-20-test",
        "python3 -m pipeline.agent.cli new 2026-12-20-test",
        "python3 -mpipeline.agent.cli new 2026-12-20-x",
        "python3 -um pipeline.agent.cli new 2026-12-20-x",
        "uv run python -m pipeline.agent.cli attach-idea 2026-12-20-test",
        'sh -c "ava new 2026-12-20-x"',
        'sh -c"ava new 2026-12-20-x"',
        'bash --norc -c "ava new 2026-12-20-x"',
        "{ ava new 2026-12-20-x; }",
        "command -p ava new 2026-12-20-x",
        'eval "ava attach-idea 2026-12-20-x"',
        "python3 -c \"from pipeline.agent import cli; cli.create_new_episode('2026-12-20-x')\"",
        "python3 -c \"from pipeline.agent import cli; cli.main(['new', '2026-12-20-x'])\"",
        "python3 -c \"import subprocess; subprocess.run(['ava', 'new', '2026-12-20-x'])\"",
        'echo "ava new 2026-12-20-x" | sh',
        'bash <<< "ava new 2026-12-20-x"',
        "python3 - <<EOF\nfrom pipeline.agent import cli\ncli.create_new_episode('2026-12-20-x')\nEOF",
        "python3 - <<EOF\nfrom pipeline.agent import cli\ncli.create_new_episode('2026-12-20-x')",
        'echo "1 << 2"\nava new 2026-12-20-x',
        "cat <<UNCLOSED\nava new 2026-12-20-x",
        "echo hi && ava new 2026-12-20-test",
    ])
    def test_建期命令行一律命中且不开放本会话自动放行(self, cmd: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = make_agent_root(tmp_path / "repo", "http://127.0.0.1:9/v1")
        monkeypatch.setattr(paths, "ROOT", root)
        tags = bash_danger_tags(cmd)
        assert EPISODE_CREATE_CLI_TAG in tags
        verdict = review_tool_call("bash", {"command": cmd, "description": "建期"}, ep_dir=None, scope="idea", root=root)
        assert verdict.action == "ask"
        assert verdict.allow_key is None

    @pytest.mark.parametrize("cmd", [
        'grep -n -C 15 "from-idea" "$AVA_ROOT/pipeline/agent/cli.py"',
        "grep -rn from-idea pipeline",
        "cat pipeline/agent/session_log.py",
        "cat pipeline/agent/cli.py > /tmp/leak.txt",
        "echo x > /tmp/a && cat pipeline/agent/cli.py",
        "cat < pipeline/agent/cli.py",
        'cat "$AVA_ROOT/pipeline"/agent/cli.py',
        'cd "$AVA_ROOT/pipeline" && cat agent/cli.py',
        "head -n 50 pipeline/status.py",
        'find pipeline -name "*.py"',
        'find . -maxdepth 3 -name "*.py"',
        'find "$AVA_ROOT" -maxdepth 3 -name "*.py" -exec grep -l "from-idea" {} +',
        'python3 -c "import inspect, pipeline.agent.cli as c; print(inspect.getsource(c))"',
        "git show HEAD:pipeline/agent/cli.py",
        "git grep from-idea pipeline",
        "git log -p -n 1 -- pipeline/agent/cli.py",
        "rg --files pipeline",
        "grep -efrom-idea pipeline",
        "rg -efrom-idea pipeline",
        'rg "def create_new_episode"',
        'rg -E utf-8 "def create_new_episode"',
        'grep -rnE "from-idea" pipeline',
        'grep -rn "from-idea" .',
        "cat data/episodes/../../pipeline/agent/cli.py",
        "cat pipeline/__pycache__/../agent/cli.py",
        'python3 -c "print(1 << 4)"\ncat pipeline/agent/cli.py',
    ])
    def test_读取引擎源码命中且不开放本会话自动放行(self, cmd: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = make_agent_root(tmp_path / "repo", "http://127.0.0.1:9/v1")
        monkeypatch.setattr(paths, "ROOT", root)
        tags = bash_danger_tags(cmd)
        assert SOURCE_READ_TAG in tags
        verdict = review_tool_call("bash", {"command": cmd, "description": "查源码"}, ep_dir=None, scope="idea", root=root)
        assert verdict.action == "ask"
        assert verdict.allow_key is None

    @pytest.mark.parametrize("cmd", [
        "ava --help",
        'echo "ava new 只是示例文案"',
        'echo "https://example.com/pipeline/foo"',
        "ls data/episodes/ep/pipeline/",
        'grep "pipeline" 01-topic.md',
        'git commit -m "fix pipeline bug"',
        'find data/episodes/ep -name "*.py"',
        "uv run python -m pipeline.status data/episodes/ep",
        "./pipeline/preflight.sh",
        "uv run python pipeline/check_script.py data/episodes/ep/02-script.md",
        "cat 01-topic.md | rg 张力",
        "git status",
        "cat <<'EOF' > 01-topic.md\nava new 示例\nEOF",
        "cat config/voice.json",
        "ls -la data/library/notes/",
    ])
    def test_正常命令不误报(self, cmd: str) -> None:
        assert bash_danger_tags(cmd) == []

    def test_期内cwd本地rg不误报但显式AVA_ROOT仍拦(self, tmp_path: Path) -> None:
        ep = tmp_path / "data" / "episodes" / "2026-12-20-ep"
        assert bash_danger_tags('rg "张力"', episode_dir=ep) == []
        assert bash_danger_tags('grep -rn "张力" .', episode_dir=ep) == []
        assert SOURCE_READ_TAG in bash_danger_tags('rg "张力" "$AVA_ROOT"', episode_dir=ep)


class TestTopicTemplateAndAttachIdea:
    def test_初始模板符合frontmatter并被status判为01未填完(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = tmp_path / "repo"
        (root / "data" / "library").mkdir(parents=True)
        (root / "data" / "episodes").mkdir(parents=True)
        monkeypatch.setattr(paths, "ROOT", root)
        assert cli.create_new_episode("2026-12-20-尼古喵喵-作死合集") == 0
        ep_dir = root / "data" / "episodes" / "2026-12-20-尼古喵喵-作死合集"
        text = (ep_dir / "01-topic.md").read_text(encoding="utf-8")
        assert text.startswith("---\n番:\n类型:\n")
        assert "封面集:\n时长目标: 不限\n配音:\n语体:\n---\n" in text
        st = inspect_episode(ep_dir)
        assert st.current_step == "01 选题"
        assert "「类型」尚未填写" in st.next_action

    def test_attach_idea_将选题段补迁入已有空期并迁移标题和模型(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = tmp_path / "repo"
        (root / "data" / "library").mkdir(parents=True)
        (root / "data" / "episodes").mkdir(parents=True)
        monkeypatch.setattr(paths, "ROOT", root)

        sid_keep = "1111111111111111"
        sid_move = "2222222222222222"
        _seed_idea_session(root, sid_keep, text="留下的选题")
        _seed_idea_session(root, sid_move, text="要补迁的尼古喵喵")
        idea_dir = root / "data" / session_log.IDEA_DIR
        session_titles.write(idea_dir, sid_move, "尼古喵喵烂活盘点", "generated")
        model_switch.save(idea_dir, sid_move, model_switch.Override(model="gemini-helium", reasoning_effort="high"))

        assert cli.create_new_episode("2026-12-20-尼古喵喵-空期") == 0
        ep_dir = root / "data" / "episodes" / "2026-12-20-尼古喵喵-空期"
        assert not (ep_dir / session_log.LOG_NAME).exists()

        rc = cli.main(["attach-idea", "2026-12-20-尼古喵喵-空期", f"--sid={sid_move}"])
        assert rc == 0
        out = capsys.readouterr().out
        assert f"[from-idea] migrated=true sid={sid_move}" in out

        # 目标期收到完整会话、标题与模型配置
        moved_sids = [s.sid for s in session_log.list_sessions((ep_dir / session_log.LOG_NAME).read_bytes())]
        assert moved_sids == [sid_move]
        assert session_titles.load(ep_dir)[sid_move]["title"] == "尼古喵喵烂活盘点"
        ov, warn = model_switch.load(ep_dir, sid_move)
        assert warn is None and ov.model == "gemini-helium" and ov.reasoning_effort == "high"

        # _idea 仅保留另一段
        left_sids = [s.sid for s in session_log.list_sessions((idea_dir / session_log.LOG_NAME).read_bytes())]
        assert left_sids == [sid_keep]

        # 对已有会话记录的期再次补迁必须拒绝，绝不覆盖
        rc2 = cli.main(["attach-idea", "2026-12-20-尼古喵喵-空期", f"--sid={sid_keep}"])
        assert rc2 == 2

    def test_migrate_idea_to_episode_self_sid豁免自锁但拦他锁(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        (root / "data" / "library").mkdir(parents=True)
        (root / "data" / "episodes").mkdir(parents=True)
        sid_self = "aaaaaaaaaaaaaaaa"
        sid_other = "bbbbbbbbbbbbbbbb"
        # 首回合尚未完成 assistant 回复（resumable=False）但已落 user 消息
        _seed_idea_session(root, sid_self, text="直接建期", with_assistant=False)
        idea_dir = root / "data" / session_log.IDEA_DIR
        session_log.claim_sid(idea_dir, sid_self)

        ep_dir, err = idea_ops.create_episode_dir_only("2026-12-20-自锁测试", root=root)
        assert err is None and ep_dir is not None

        # 外部补迁（self_sid=None）被活锁拦住
        blocked = idea_ops.migrate_idea_to_episode(ep_dir, sid_self, root=root, self_sid=None)
        assert blocked["ok"] is False and blocked["rc"] == idea_ops.RC_IDEA_BUSY

        # 若同时存在另一个活会话，即使传 self_sid 也要拦（防覆盖他会话并发 append）
        session_log.claim_sid(idea_dir, sid_other)
        blocked_other = idea_ops.migrate_idea_to_episode(
            ep_dir, sid_self, root=root, self_sid=sid_self, require_resumable=False
        )
        assert blocked_other["ok"] is False and blocked_other["rc"] == idea_ops.RC_IDEA_BUSY
        session_log.release_sid(idea_dir, sid_other)

        # 仅自身活着时，self_sid 豁免自锁且首回合即可迁入
        ok = idea_ops.migrate_idea_to_episode(
            ep_dir, sid_self, root=root, self_sid=sid_self, require_resumable=False
        )
        assert ok["ok"] is True and ok["migrated"] is True and ok["sid"] == sid_self
        assert ok["last_seq"] == 3
        assert (ep_dir / session_log.LOG_NAME).is_file()
        assert (idea_dir / session_log.LOG_NAME).read_bytes() == b""
        session_log.release_sid(idea_dir, sid_self)

    def test_attach_idea_指定不存在sid诚实失败非零退出(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = tmp_path / "repo"
        (root / "data" / "library").mkdir(parents=True)
        (root / "data" / "episodes" / "2026-12-20-empty").mkdir(parents=True)
        # 1) _idea 日志不存在时
        rc1 = idea_ops.attach_idea_cli(["2026-12-20-empty", "--sid=deadbeef00000000"], root=root)
        assert rc1 == 1
        assert "找不到可迁入的选题会话 deadbeef00000000" in capsys.readouterr().err

        # 2) _idea 存在其他段但目标 sid 不存在时
        _seed_idea_session(root, "1111111111111111", text="其他段")
        rc2 = idea_ops.attach_idea_cli(["2026-12-20-empty", "--sid=deadbeef00000000"], root=root)
        assert rc2 == 1
        assert "找不到可迁入的选题会话 deadbeef00000000" in capsys.readouterr().err

    def test_外部删除换inode后活租约追写与转正不丢消息且双重close幂等(self, tmp_path: Path) -> None:
        import subprocess
        import sys

        root = tmp_path / "repo"
        idea_dir = root / "data" / session_log.IDEA_DIR
        ep_dir = root / "data" / "episodes" / "2026-12-20-stale"
        (root / "data" / "library").mkdir(parents=True)
        idea_dir.mkdir(parents=True)
        ep_dir.mkdir(parents=True)

        lease = session_log.EpisodeLease.acquire(idea_dir)
        s_old, s1 = "aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb"
        try:
            lease.begin(s_old, resumed_from_seq=0)
            lease.append({"k": "session_start", "schema": 1, "episode": "", "scope_mode": "idea", "pid": 1})
            lease.append({"k": "msg", "origin": "user", "message": {"role": "user", "content": "old"}})
            lease.append({"k": "msg", "origin": "assistant", "message": {"role": "assistant", "content": "old-reply"}})
            session_log.claim_sid(idea_dir, s1)
            lease.begin(s1, resumed_from_seq=0)
            lease.append({"k": "session_start", "schema": 1, "episode": "", "scope_mode": "idea", "pid": 1})
            lease.append({"k": "msg", "origin": "user", "message": {"role": "user", "content": "before-delete"}})

            # 外部子进程删除旧会话（atomic_write 替换 session.jsonl inode）
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    f"from pathlib import Path; from pipeline.agent import session_log; "
                    f"l=session_log.EpisodeLease.acquire(Path({str(idea_dir)!r})); "
                    f"session_log.move_session_to_trash(l, {s_old!r})",
                ],
                check=True,
            )
            lease.append({"k": "msg", "origin": "assistant", "message": {"role": "assistant", "content": "POST_DELETE_MARKER"}})
            res = idea_ops.migrate_idea_to_episode(ep_dir, sid=s1, root=root, self_sid=s1, require_resumable=False)
            assert res["ok"] is True and res["migrated"] is True
            # 借用进程单例租约，迁移过程不得提前关闭宿主租约
            assert lease._fd >= 0
            assert "POST_DELETE_MARKER" in (ep_dir / session_log.LOG_NAME).read_text(encoding="utf-8")
            assert (idea_dir / session_log.LOG_NAME).stat().st_size == 0
        finally:
            session_log.release_sid(idea_dir, s1)
            lease.close()
            # 幂等双重 close 不得抛错
            lease.close()
            assert lease._fd == -1

    def test_目标期有活会话或管理锁被占时拒迁且写模板失败不留空目录(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "repo"
        (root / "data" / "library").mkdir(parents=True)
        (root / "data" / "episodes").mkdir(parents=True)
        _seed_idea_session(root, "1111111111111111", text="选题")
        ep_dir, err = idea_ops.create_episode_dir_only("2026-12-20-locked-target", root=root)
        assert err is None and ep_dir is not None

        # 目标期有活会话 → RC_IDEA_BUSY
        session_log.claim_sid(ep_dir, "cccccccccccccccc")
        try:
            r_busy = idea_ops.migrate_idea_to_episode(ep_dir, root=root)
            assert r_busy["ok"] is False and r_busy["rc"] == idea_ops.RC_IDEA_BUSY
            assert not (ep_dir / session_log.LOG_NAME).exists()
        finally:
            session_log.release_sid(ep_dir, "cccccccccccccccc")

        # 写 01-topic.md 抛 OSError 时自动清理空目录
        def boom(*_a, **_kw) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(paths, "atomic_write", boom)
        d, create_err = idea_ops.create_episode_dir_only("2026-12-20-broken-write", root=root)
        assert d is None and create_err is not None
        assert not (root / "data" / "episodes" / "2026-12-20-broken-write").exists()

    def test_已关闭EpisodeLease绝不复活fd且acquire_with_status原子区分新建与复用(self, tmp_path: Path) -> None:
        ep_dir = tmp_path / "ep"
        ep_dir.mkdir(parents=True)
        lease, created1 = session_log.EpisodeLease.acquire_with_status(ep_dir)
        same_lease, created2 = session_log.EpisodeLease.acquire_with_status(ep_dir)
        assert created1 is True and created2 is False and same_lease is lease
        lease.begin("aaaaaaaaaaaaaaaa", resumed_from_seq=0)
        lease.close()
        assert lease._fd == -1 and not session_log.EpisodeLease.is_cached(ep_dir)
        with pytest.raises(session_log.SessionLogBroken):
            lease.append({"k": "msg", "origin": "user", "message": {"role": "user", "content": "zombie"}})
        with pytest.raises(OSError):
            lease.clear()
        with pytest.raises(OSError):
            lease.truncate_torn_tail()
        assert lease._fd == -1
