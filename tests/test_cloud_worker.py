"""自托管云端开发 Worker 脚本 `scripts/cloud_worker.py` 的全边界单测与零信任对抗自测。"""

from __future__ import annotations

import pytest

from scripts import cloud_worker as wk
from scripts import pr_governance as gov


def test_select_agent_driver_priority_explicit_and_missing_secret() -> None:
    # 1. 自动按优先级选择：gemini > claude > codex > pi
    g = wk.select_agent_driver(
        explicit_driver="auto",
        env_presence={"GEMINI_API_KEY": True, "ANTHROPIC_API_KEY": True},
        prompt_text="hello",
        model="gemini-2.5-pro",
    )
    assert g.driver == "gemini" and "@google/gemini-cli" in g.argv and "--model" in g.argv

    c = wk.select_agent_driver(
        explicit_driver="",
        env_presence={"ANTHROPIC_API_KEY": True, "OPENAI_API_KEY": True},
        prompt_text="hello",
    )
    assert c.driver == "claude" and "--dangerously-skip-permissions" in c.argv and "--bare" in c.argv

    o = wk.select_agent_driver(
        explicit_driver="auto",
        env_presence={"OPENAI_API_KEY": True},
        prompt_text="hello",
        model="gpt-5-codex",
    )
    assert o.driver == "codex" and "exec" in o.argv and "--full-auto" in o.argv and "-m" in o.argv

    p = wk.select_agent_driver(
        explicit_driver="auto",
        env_presence={"OPENROUTER_API_KEY": True},
        prompt_text="hello",
        provider="openrouter",
        model="anthropic/claude-sonnet-4.5",
    )
    assert p.driver == "pi" and "@mariozechner/pi-coding-agent" in p.argv and "--provider" in p.argv

    # 2. 显式指定驱动但缺对应 Key -> 必须 fail-closed 报错
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        wk.select_agent_driver(explicit_driver="gemini", env_presence={"OPENAI_API_KEY": True}, prompt_text="x")

    with pytest.raises(ValueError, match="未检测到可用模型 API Key"):
        wk.select_agent_driver(explicit_driver="auto", env_presence={}, prompt_text="x")

    with pytest.raises(ValueError, match="不支持的云端驱动"):
        wk.select_agent_driver(explicit_driver="jules", env_presence={"GEMINI_API_KEY": True}, prompt_text="x")


def test_sanitize_env_trusted_issue_and_safe_push_branch_guards() -> None:
    # 1. LLM 子进程环境必须剥离所有 GitHub 写 Token，但保留模型 Key
    dirty = {
        "PATH": "/usr/bin",
        "GEMINI_API_KEY": "secret-llm",
        "GH_TOKEN": "secret-gh",
        "GITHUB_TOKEN": "secret-gha",
        "CLOUD_BOT_TOKEN": "secret-pat",
        "ACTIONS_RUNTIME_TOKEN": "secret-rt",
    }
    clean = wk.sanitize_agent_subprocess_env(dirty)
    assert clean["GEMINI_API_KEY"] == "secret-llm"
    for forbidden in wk.GITHUB_TOKEN_ENV_KEYS:
        assert forbidden not in clean

    # 2. 公仓零信任：仅维护者本人创建的开放 Issue 合法；路人 Issue / 已关闭 / PR 均拒
    assert wk.validate_trusted_issue({"state": "open", "user": {"login": "songhuiming2007-coder"}}) == (True, "ok")
    assert wk.validate_trusted_issue({"state": "open", "user": {"login": "random-attacker"}})[0] is False
    assert wk.validate_trusted_issue({"state": "closed", "user": {"login": "songhuiming2007-coder"}})[0] is False
    assert wk.validate_trusted_issue({"state": "open", "pull_request": {}, "user": {"login": "songhuiming2007-coder"}})[0] is False

    # 3. 禁止推送 main / master / local/* 特权分支
    assert wk.is_safe_cloud_push_branch("cloud/issue-12-reporoot-tests") is True
    assert wk.is_safe_cloud_push_branch(wk.build_cloud_branch_name(9, "test(desktop): repoRoot")) is True
    for bad_branch in ("main", "MAIN", "master", "local/fix-1", "LOCAL/hack", "", "barename"):
        assert wk.is_safe_cloud_push_branch(bad_branch) is False, f"{bad_branch!r} 不可推送"


def test_pre_push_diff_enforces_allowlist_t3_guards_and_valid_evidence() -> None:
    valid_body = wk.ensure_valid_pr_body(
        candidate_body="",
        issue_number=18,
        goal="为 desktop/src/shared/repoRoot.ts 补全专属 Vitest 单测",
        effective_tier="T0",
        changed_files=["desktop/tests/shared/repoRoot.test.ts"],
        out_of_scope=["不修改 desktop/src/shared/repoRoot.ts 源码"],
        verification_cmds=["cd desktop && npm run typecheck && npm run test && npm run build"],
    )
    assert gov.validate_pr_evidence(valid_body) == []
    assert "Closes #18" in valid_body

    # 1. 白名单内干净 T0 改动 -> 放行
    ok, errs, _ = wk.evaluate_pre_push_diff(
        changed_files=["desktop/tests/shared/repoRoot.test.ts"],
        additions=80,
        deletions=0,
        unified_diff="diff --git a/desktop/tests/shared/repoRoot.test.ts b/desktop/tests/shared/repoRoot.test.ts\n",
        pr_body=valid_body,
        head_ref="cloud/issue-18-reporoot",
        labels=[],
        allowlist=["desktop/tests/shared/repoRoot.test.ts"],
    )
    assert ok and errs == []

    # 2. 超出白名单的文件 -> 推前必拦
    ok_oos, errs_oos, _ = wk.evaluate_pre_push_diff(
        changed_files=["desktop/tests/shared/repoRoot.test.ts", "desktop/src/shared/repoRoot.ts"],
        additions=85,
        deletions=2,
        unified_diff="",
        pr_body=valid_body,
        head_ref="cloud/issue-18-reporoot",
        labels=[],
        allowlist=["desktop/tests/shared/repoRoot.test.ts"],
    )
    assert not ok_oos and any("超出任务允许白名单" in e for e in errs_oos)

    # 3. 即使未设白名单，触碰 T3（含工作流或 worker 脚本自身）推前必拦！
    ok_t3, errs_t3, _ = wk.evaluate_pre_push_diff(
        changed_files=["scripts/cloud_worker.py"],
        additions=5,
        deletions=1,
        unified_diff="",
        pr_body=valid_body,
        head_ref="cloud/issue-18-reporoot",
        labels=[],
        allowlist=[],
    )
    assert not ok_t3 and any("T3 禁区" in e for e in errs_t3)

    # 4. 试图推送 local/* 特权分支或空 diff -> 推前必拦
    ok_local, errs_local, _ = wk.evaluate_pre_push_diff(
        changed_files=["desktop/tests/shared/repoRoot.test.ts"],
        additions=10,
        deletions=0,
        unified_diff="",
        pr_body=valid_body,
        head_ref="local/bypass",
        labels=[],
    )
    assert not ok_local and any("禁止云端 Worker 推送" in e for e in errs_local)

    ok_empty, errs_empty, _ = wk.evaluate_pre_push_diff(
        changed_files=[],
        additions=0,
        deletions=0,
        unified_diff="",
        pr_body=valid_body,
        head_ref="cloud/issue-18-reporoot",
        labels=[],
    )
    assert not ok_empty and any("空 diff" in e for e in errs_empty)
