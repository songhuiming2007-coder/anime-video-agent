"""自托管云端开发 Worker 脚本 `scripts/cloud_worker.py` 的全边界单测与零信任对抗自测。"""

from __future__ import annotations

import pytest

from scripts import cloud_worker as wk
from scripts import pr_governance as gov

VALID_PR_BODY = (
    "## 1. Source & Scope\n"
    "- Issue / Goal: Closes #18 — Add unit tests for repoRoot.ts.\n"
    "- Out of Scope: No production source files or T3 paths touched.\n\n"
    "## 2. Risk Tier\n"
    "- Risk Tier: T0\n"
    "- Boundary self-check: Confirmed no T3/security/CI/locks touched.\n\n"
    "## 3. Verification & Mutation Evidence\n"
    "- Commands & results: `cd desktop && npm run typecheck && npm run test && npm run build` all green.\n"
    "- Mutation self-check: Mutated `repoRoot.ts:16` -> `repoRoot.test.ts` turned RED, then reverted.\n\n"
    "## 4. Wiring & Callers\n"
    "N/A\n\n"
    "## 5. Rollback Plan\n"
    "- Single-commit `git revert <sha>`.\n"
)


def _flag_value(argv: list[str], flag: str) -> str:
    idx = argv.index(flag)
    return argv[idx + 1]


def test_select_agent_driver_priority_explicit_and_missing_secret() -> None:
    # 1. 自动按优先级选择：gemini > claude > codex > pi，且精确断言传入的模型与 provider 值
    g = wk.select_agent_driver(
        explicit_driver="auto",
        env_presence={"GEMINI_API_KEY": True, "ANTHROPIC_API_KEY": True},
        prompt_text="hello",
        model="gemini-3.8-flash",
        include_dirs=["/tmp/ava-pr-evidence"],
    )
    assert g.driver == "gemini" and "@google/gemini-cli" in g.argv and "--skip-trust" in g.argv
    assert _flag_value(g.argv, "--output-format") == "stream-json"
    assert _flag_value(g.argv, "--include-directories") == "/tmp/ava-pr-evidence"
    assert _flag_value(g.argv, "--model") == "gemini-3.8-flash"

    c = wk.select_agent_driver(
        explicit_driver="",
        env_presence={"ANTHROPIC_API_KEY": True, "OPENAI_API_KEY": True},
        prompt_text="hello",
        model="claude-sonnet-4-5",
    )
    assert c.driver == "claude" and "--dangerously-skip-permissions" in c.argv and "--bare" in c.argv
    assert _flag_value(c.argv, "--model") == "claude-sonnet-4-5"

    o = wk.select_agent_driver(
        explicit_driver="auto",
        env_presence={"OPENAI_API_KEY": True},
        prompt_text="hello",
        model="gpt-5-codex",
    )
    assert o.driver == "codex" and "exec" in o.argv and "--full-auto" in o.argv
    assert _flag_value(o.argv, "-m") == "gpt-5-codex"

    p = wk.select_agent_driver(
        explicit_driver="auto",
        env_presence={"OPENROUTER_API_KEY": True},
        prompt_text="hello",
        provider="openrouter",
        model="anthropic/claude-sonnet-4.5",
    )
    assert p.driver == "pi" and "@mariozechner/pi-coding-agent" in p.argv and "--approve" in p.argv
    assert _flag_value(p.argv, "--provider") == "openrouter"
    assert _flag_value(p.argv, "--model") == "anthropic/claude-sonnet-4.5"

    # 2. 显式指定驱动缺 Key、非法模型注入或未知驱动 -> 必须 fail-closed 报错
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        wk.select_agent_driver(explicit_driver="gemini", env_presence={"OPENAI_API_KEY": True}, prompt_text="x")

    with pytest.raises(ValueError, match="未检测到可用模型 API Key"):
        wk.select_agent_driver(explicit_driver="auto", env_presence={}, prompt_text="x")

    with pytest.raises(ValueError, match="不支持的云端驱动"):
        wk.select_agent_driver(explicit_driver="jules", env_presence={"GEMINI_API_KEY": True}, prompt_text="x")

    with pytest.raises(ValueError, match="非法的 model"):
        wk.select_agent_driver(
            explicit_driver="gemini",
            env_presence={"GEMINI_API_KEY": True},
            prompt_text="x",
            model="bad;rm -rf /",
        )

    with pytest.raises(ValueError, match="非法的 include_dir"):
        wk.select_agent_driver(
            explicit_driver="gemini",
            env_presence={"GEMINI_API_KEY": True},
            prompt_text="x",
            include_dirs=["/tmp/bad;rm -rf /"],
        )


def test_sanitize_env_trusted_issue_and_safe_push_branch_guards() -> None:
    # 1. LLM 子进程环境必须剥离所有 GitHub 写 Token 及未被选中驱动的其余模型 Key
    dirty = {
        "PATH": "/usr/bin",
        "GEMINI_API_KEY": "secret-gemini",
        "ANTHROPIC_API_KEY": "secret-claude",
        "OPENAI_API_KEY": "secret-openai",
        "GH_TOKEN": "secret-gh",
        "GITHUB_TOKEN": "secret-gha",
        "CLOUD_BOT_TOKEN": "secret-pat",
        "ACTIONS_RUNTIME_TOKEN": "secret-rt",
    }
    clean = wk.sanitize_agent_subprocess_env(dirty, allowed_auth_env="GEMINI_API_KEY")
    assert clean["GEMINI_API_KEY"] == "secret-gemini"
    assert "ANTHROPIC_API_KEY" not in clean and "OPENAI_API_KEY" not in clean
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


def test_pre_push_diff_enforces_allowlist_t3_guards_and_honest_evidence() -> None:
    # 诚实证据规范化：空白正文不得伪造验证/变异声明；空占位文件在 fix 模式下回退既有正文
    assert wk.normalize_pr_body(candidate_body="", issue_number=18) == ""
    assert wk.resolve_candidate_pr_body("   \n", VALID_PR_BODY) == VALID_PR_BODY.strip()
    assert wk.resolve_candidate_pr_body("updated body", VALID_PR_BODY) == "updated body"
    assert wk.resolve_candidate_pr_body("", "") == ""
    assert "Closes #18" in wk.normalize_pr_body(candidate_body=VALID_PR_BODY.replace("Closes #18", "Goal"), issue_number=18)
    assert gov.validate_pr_evidence(VALID_PR_BODY) == []

    # 1. 白名单内干净 T0 改动 -> 放行
    ok, errs, _ = wk.evaluate_pre_push_diff(
        changed_files=["desktop/tests/shared/repoRoot.test.ts"],
        additions=80,
        deletions=0,
        unified_diff="diff --git a/desktop/tests/shared/repoRoot.test.ts b/desktop/tests/shared/repoRoot.test.ts\n",
        pr_body=VALID_PR_BODY,
        head_ref="cloud/issue-18-reporoot",
        labels=[],
        allowlist=["desktop/tests/shared/repoRoot.test.ts"],
    )
    assert ok and errs == []

    # 2. 超出白名单或空白名单（fail-closed）-> 推前必拦
    ok_oos, errs_oos, _ = wk.evaluate_pre_push_diff(
        changed_files=["desktop/tests/shared/repoRoot.test.ts", "desktop/src/shared/repoRoot.ts"],
        additions=85,
        deletions=2,
        unified_diff="",
        pr_body=VALID_PR_BODY,
        head_ref="cloud/issue-18-reporoot",
        labels=[],
        allowlist=["desktop/tests/shared/repoRoot.test.ts"],
    )
    assert not ok_oos and any("超出任务允许白名单" in e for e in errs_oos)

    ok_no_allow, errs_no_allow, _ = wk.evaluate_pre_push_diff(
        changed_files=["desktop/tests/shared/repoRoot.test.ts"],
        additions=10,
        deletions=0,
        unified_diff="",
        pr_body=VALID_PR_BODY,
        head_ref="cloud/issue-18-reporoot",
        labels=[],
        allowlist=[],
        enforce_allowlist=True,
    )
    assert not ok_no_allow and any("白名单" in e for e in errs_no_allow)

    # 3. 缺失 PR 证据正文 -> 推前必拦（不靠伪造兜底蒙混过关）
    ok_nobody, errs_nobody, _ = wk.evaluate_pre_push_diff(
        changed_files=["desktop/tests/shared/repoRoot.test.ts"],
        additions=10,
        deletions=0,
        unified_diff="",
        pr_body="",
        head_ref="cloud/issue-18-reporoot",
        labels=[],
        allowlist=["desktop/tests/shared/repoRoot.test.ts"],
    )
    assert not ok_nobody and any("缺少必填章节" in e for e in errs_nobody)

    # 4. 触碰 T3（含 worker 脚本自身）-> 推前必拦
    ok_t3, errs_t3, _ = wk.evaluate_pre_push_diff(
        changed_files=["scripts/cloud_worker.py"],
        additions=5,
        deletions=1,
        unified_diff="",
        pr_body=VALID_PR_BODY,
        head_ref="cloud/issue-18-reporoot",
        labels=[],
        allowlist=["scripts/cloud_worker.py"],
    )
    assert not ok_t3 and any("T3 禁区" in e for e in errs_t3)

    # 5. 试图推送 local/* 特权分支或空 diff -> 推前必拦
    ok_local, errs_local, _ = wk.evaluate_pre_push_diff(
        changed_files=["desktop/tests/shared/repoRoot.test.ts"],
        additions=10,
        deletions=0,
        unified_diff="",
        pr_body=VALID_PR_BODY,
        head_ref="local/bypass",
        labels=[],
        allowlist=["desktop/tests/shared/repoRoot.test.ts"],
    )
    assert not ok_local and any("禁止云端 Worker 推送" in e for e in errs_local)

    ok_empty, errs_empty, _ = wk.evaluate_pre_push_diff(
        changed_files=[],
        additions=0,
        deletions=0,
        unified_diff="",
        pr_body=VALID_PR_BODY,
        head_ref="cloud/issue-18-reporoot",
        labels=[],
        allowlist=["desktop/tests/shared/repoRoot.test.ts"],
    )
    assert not ok_empty and any("空 diff" in e for e in errs_empty)
