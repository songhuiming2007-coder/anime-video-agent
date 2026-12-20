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
        "/Users/x/.venv/bin/ava new 2026-12-20-test",
        "uv run ava new 2026-12-20-test",
        "ava new-project 测试企划",
        "ava attach-idea 2026-12-20-test",
        "python3 -m pipeline.agent.cli new 2026-12-20-test",
        "uv run python -m pipeline.agent.cli attach-idea 2026-12-20-test",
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
        "cat pipeline/agent/session_log.py",
        "head -n 50 pipeline/status.py",
        'find "$AVA_ROOT" -maxdepth 3 -name "*.py" -exec grep -l "from-idea" {} +',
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
        "uv run python -m pipeline.status data/episodes/ep",
        "cat config/voice.json",
        "ls -la data/library/notes/",
    ])
    def test_正常命令不误报(self, cmd: str) -> None:
        assert bash_danger_tags(cmd) == []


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
