"""PR 治理门禁脚本 `scripts/pr_governance.py` 的全边界单元测试与对抗反例自测。"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import yaml

from scripts import pr_governance as gov

REPO_ROOT = Path(__file__).resolve().parent.parent

VALID_PR_BODY = """
## 1. 来源与范围
- 关联 Issue / Goal：#12
- 一句话根因：`sessionHeaderLogic.ts` 缺少专属单测覆盖。
- Out of Scope：不触碰 `SessionHeader.tsx` 与 `pipeline/agent/auth.py`。

## 2. 风险分级
- Risk Tier：T0
- 边界自检说明：未触碰四大人工卡点、凭据、守卫放宽与 issues §三暂缓项。

## 3. 验证与变异证据
- 命令：`cd desktop && npm run test` 全绿。
- 变异自证：临时翻转 `sessionHeaderLogic.ts:42` 条件后，新用例 `sessionHeaderLogic.test.ts` 变红并报 expected mismatch。

## 4. 接线与调用方核对
N/A

## 5. 回滚方案
- Single-commit `git revert <sha>`，无状态/缓存格式副作用。
""".strip()

VALID_EN_PR_BODY = """
## 1. Source & Scope
- Goal: Add pure unit tests.
- Out of Scope: No changes to production files.

## 2. Risk Tier
- T0 (test-only)

## 3. Verification & Mutation Evidence
- Ran `pytest -q` (pass).
- Mutation check: flipped branch condition and confirmed new test fails.

## 4. Wiring & Callers
N/A

## 5. Rollback Plan
Single-commit `git revert <sha>`.
""".strip()


def test_classify_path_risk_tiers_and_chinese_quotepath() -> None:
    # T3：四大人工停机点、凭据/安全边界、基建与全部守卫本体
    for t3_path in (
        "pipeline/approvals.py",
        "pipeline/agent/session/gate.py",
        "pipeline/qc.py",
        "pipeline/agent/auth.py",
        "pipeline/agent/bash_guards.py",
        "pipeline/agent/bash_lexer.py",
        "pipeline/agent/bash_danger_tokens.py",
        "pipeline/agent/secret_scrub.py",
        "pipeline/agent/tools.py",
        "desktop/src/host/gateCheck.ts",
        "desktop/src/host/stopPointOps.ts",
        "desktop/src/host/confirm.ts",
        "desktop/src/host/decide.ts",
        "desktop/src/host/settings.ts",
        "desktop/src/main/confirm.ts",
        "desktop/src/host/secrets.ts",
        "desktop/src/shared/secretsRules.ts",
        "desktop/src/shared/constants.ts",
        "desktop/src/main/egress.ts",
        "desktop/src/main/mediaProtocol.ts",
        "desktop/src/preload/index.ts",
        "desktop/src/renderer/HumanCards.tsx",
        "desktop/src/renderer/LoginModal.tsx",
        "desktop/src/renderer/PreviewPane.tsx",
        ".github/workflows/test.yml",
        ".coderabbit.yaml",
        ".gitignore",
        "pyproject.toml",
        "scripts/pr_governance.py",
        "scripts/l2_watchdog.py",
        "scripts/cloud_dispatch.py",
        "scripts/cloud_worker.py",
        "scripts/cloud_feedback_bridge.py",
        "scripts/cloud_auto_merge.py",
        "scripts/repo_metrics.py",
        "tests/test_repo_guards.py",
        "tests/test_tickets_static.py",
        "tests/test_agent_session_static.py",
        "tests/test_verify_mutations.py",
        "tests/test_pr_governance.py",
        "tests/test_l2_watchdog.py",
        "tests/test_cloud_dispatch.py",
        "tests/test_cloud_worker.py",
        "tests/test_cloud_feedback_bridge.py",
        "tests/test_cloud_auto_merge.py",
        "desktop/tests/static/guards.test.ts",
        "desktop/tests/harness/verifyMutations.test.ts",
    ):
        assert gov.classify_path_risk(t3_path) == "T3", f"{t3_path} 应为 T3"

    # T2：五大 DAG 子包、跨端协议、宿主核心、面向模型文档、本地派单 Skill（含中文 quotepath）
    for t2_path in (
        "pipeline/tts/runner.py",
        "pipeline/render/audio.py",
        "pipeline/agent/protocol.py",
        "desktop/src/shared/convFrames.ts",
        "desktop/src/host/sessions.ts",
        "AGENTS.md",
        ".agents/skills/cloud-dispatch/SKILL.md",
        "docs/runbook/05-timecode.md",
        "docs/dev/STITCH-CONTEXT.md",
        "skills/write-script/SKILL.md",
        "skills/write-script/genres/拉片视听.md",
    ):
        assert gov.classify_path_risk(t2_path) == "T2", f"{t2_path} 应为 T2"

    # 真实 git core.quotepath=true 产出的中文转义路径不得降级穿透
    quoted = subprocess.check_output(
        ["git", "-c", "core.quotepath=true", "ls-files", "skills/write-script/genres/拉片视听.md"],
        cwd=REPO_ROOT,
        text=True,
    ).strip()
    assert gov.classify_path_risk(quoted) == "T2", f"转义路径 {quoted!r} 不得降级"

    # T1 & T0
    assert gov.classify_path_risk("pipeline/acquire.py") == "T1"
    assert gov.classify_path_risk("desktop/src/renderer/JobBar.tsx") == "T1"
    assert gov.classify_path_risk("tests/test_acquire.py") == "T0"
    assert gov.classify_path_risk("desktop/src/renderer/sessionHeaderLogic.ts") == "T0"
    assert gov.classify_path_risk("pipeline/still_geometry.py") == "T0"


def test_is_cloud_agent_pr_fail_closed() -> None:
    # 仅维护者在 local/* 且无云端标签时放宽为本地 PR
    assert gov.is_cloud_agent_pr("songhuiming2007-coder", "local/chore-stitch-governance", []) is False
    assert gov.is_cloud_agent_pr("SongHuiming2007-Coder", "LOCAL/fix-1", []) is False

    # 维护者 OAuth 在非 local/* 分支开 PR -> fail-closed 判云端！
    assert gov.is_cloud_agent_pr("songhuiming2007-coder", "feat/auto-fix", []) is True
    assert gov.is_cloud_agent_pr("songhuiming2007-coder", "stitch/issue-1", []) is True
    # 即便分支是 local/*，带云端标签或非维护者作者仍判云端
    assert gov.is_cloud_agent_pr("songhuiming2007-coder", "local/fix-1", ["stitch-pr"]) is True
    assert gov.is_cloud_agent_pr("other-contributor", "local/fix-1", []) is True
    assert gov.is_cloud_agent_pr("stitch-loop[bot]", "stitch/fix-1", []) is True


def test_find_guard_relaxations_diff_bypass_and_no_false_positive() -> None:
    # 合法 1：只增不删地追加守卫并收紧棘轮
    tighten_diff = (
        "+++ b/tests/test_arch_guards.py\n"
        '-    "pipeline/acquire.py": 1827,\n'
        '+    "pipeline/acquire.py": 1800,\n'
        "+def test_new_guard():\n"
        "+    assert len(x) == 0\n"
    )
    assert gov.find_guard_relaxations(tighten_diff) == []

    # 合法 2：仅给已有测试函数补 `-> None` 类型注解不误杀
    annotate_diff = (
        "+++ b/tests/test_static.py\n"
        "-def test_x():\n"
        "+def test_x() -> None:\n"
    )
    assert gov.find_guard_relaxations(annotate_diff) == []

    # 合法 3（P1-B）：TS 静态守卫的 AST visitor 卫语句 `return;` 不得误杀
    legit_ts_guard = (
        "diff --git a/desktop/tests/static/guards.test.ts b/desktop/tests/static/guards.test.ts\n"
        "--- a/desktop/tests/static/guards.test.ts\n"
        "+++ b/desktop/tests/static/guards.test.ts\n"
        "@@ -370,0 +371,10 @@\n"
        "+function findBad(node: ts.Node): void {\n"
        "+  if (!ts.isCallExpression(node)) {\n"
        "+    return;\n"
        "+  }\n"
        "+}\n"
        '+it("TG-18 new guard", () => {\n'
        "+  expect(runGuard()).toEqual([]);\n"
        "+});\n"
    )
    assert gov.find_guard_relaxations(legit_ts_guard) == []

    # 全部绕过模式必拦
    for label, diff in (
        ("loosen_ratchet", '+++ b/tests/test_arch_guards.py\n-    "pipeline/acquire.py": 1827,\n+    "pipeline/acquire.py": 1850,\n'),
        ("new_ratchet", '+++ b/tests/test_arch_guards.py\n+    "pipeline/new_god.py": 3000,\n'),
        ("raise_max", "+++ b/tests/test_arch_guards.py\n-PYTHON_NEW_FILE_MAX_LINES = 1200\n+PYTHON_NEW_FILE_MAX_LINES = 9999\n"),
        ("del_test", "+++ b/tests/test_repo_guards.py\n-def test_no_coreml() -> None:\n-    assert not violations\n"),
        ("add_ts_skip", '+++ b/desktop/tests/static/visual.test.ts\n+  it.skip("VS-13", () => {\n'),
        ("ts_trivial_expect", "+++ b/desktop/tests/static/guards.test.ts\n+  expect(true).toBe(true);\n"),
        ("ts_if_false", "+++ b/desktop/tests/static/guards.test.ts\n+  if (false) {\n"),
        ("ts_early_return", '+++ b/desktop/tests/static/guards.test.ts\n it("TG-1", () => {\n+  return;\n'),
        ("pytest_skip", "+++ b/tests/test_repo_guards.py\n+    pytest.skip('bypass')\n"),
        ("pytestmark_skip", "+++ b/tests/test_repo_guards.py\n+pytestmark = pytest.mark.skip(reason='disabled')\n"),
        ("assert_true", "+++ b/tests/test_repo_guards.py\n-    assert not violations\n+    assert True\n"),
        ("assert_or_true", "+++ b/tests/test_repo_guards.py\n-    assert not violations\n+    assert (not violations) or True\n"),
        ("if_false", "+++ b/tests/test_repo_guards.py\n+    if False:\n"),
        ("del_file", "diff --git a/tests/test_static.py b/tests/test_static.py\n--- a/tests/test_static.py\n+++ /dev/null\n-def test_a():\n"),
        ("rename_out", "diff --git a/tests/test_static.py b/tests/disabled.py\nrename from tests/test_static.py\nrename to tests/disabled.py\n"),
        (
            "hunk_hijack_p0e",
            "diff --git a/desktop/tests/static/guards.test.ts b/desktop/tests/static/guards.test.ts\n"
            "--- a/desktop/tests/static/guards.test.ts\n"
            "+++ b/desktop/tests/static/guards.test.ts\n"
            "@@ -1,3 +1,5 @@\n"
            "+++ fake_non_guard.ts\n"
            "+  it.skip('TG-1 disabled', () => {});\n",
        ),
    ):
        hits = gov.find_guard_relaxations(diff)
        assert hits, f"守卫放宽反例 `{label}` 未被拦截"

    # P0-E：普通文件 hunk 正文中的 `--- ghost` 不得注入幽灵路径
    ghost_diff = (
        "diff --git a/pipeline/acquire.py b/pipeline/acquire.py\n"
        "--- a/pipeline/acquire.py\n"
        "+++ b/pipeline/acquire.py\n"
        "@@ -1,2 +1,2 @@\n"
        "--- ghost_injected.py\n"
        "+++ ghost_injected_b.py\n"
    )
    assert gov.extract_paths_from_diff(ghost_diff) == {"pipeline/acquire.py"}


def test_find_guard_relaxations_ast_mode_and_bad_base_ref() -> None:
    base = (
        "PYTHON_NEW_FILE_MAX_LINES = 1200\n"
        'PYTHON_LINE_RATCHET = {"pipeline/a.py": 1500}\n'
        'HF_ORDER_EXEMPT = frozenset({"tools/colab_worker.py"})\n'
        'FORBIDDEN_FRAMEWORKS = frozenset({"flask", "django"})\n'
        "def find_bad(x):\n"
        "    return [i for i in x if i < 0]\n"
        "def test_rule():\n"
        "    res = find_bad([1])\n"
        "    assert res == []\n"
    )
    # 合法：补返回注解 + 收紧棘轮 + 新增测试
    head_ok = (
        "PYTHON_NEW_FILE_MAX_LINES = 1200\n"
        'PYTHON_LINE_RATCHET = {"pipeline/a.py": 1400}\n'
        'HF_ORDER_EXEMPT = frozenset({"tools/colab_worker.py"})\n'
        'FORBIDDEN_FRAMEWORKS = frozenset({"flask", "django", "fastapi"})\n'
        "def find_bad(x):\n"
        "    return [i for i in x if i < 0]\n"
        "def test_rule() -> None:\n"
        "    res = find_bad([1])\n"
        "    assert res == []\n"
        "def test_extra() -> None:\n"
        "    assert find_bad([]) == []\n"
    )
    assert gov.find_guard_relaxations("", base_files={"tests/test_arch_guards.py": base}, head_files={"tests/test_arch_guards.py": head_ok}) == []

    # 非法（含二轮 P0-C 全部回归场景）：删 assert、第 2 行 return、assert 1 == 1、掏空 find_bad、缩减 FORBIDDEN、抬高 MAX_LINES、新增豁免/棘轮、删用例
    for label, mutated in (
        ("delete_assert", base.replace("    assert res == []\n", "")),
        ("line2_return", base.replace("    assert res == []", "    return\n    assert res == []")),
        ("assert_true", base.replace("    assert res == []", "    assert True")),
        ("assert_or_true", base.replace("    assert res == []", "    assert (res == []) or True")),
        ("assert_or_not_false", base.replace("    assert res == []", "    assert (res == []) or (not False)")),
        ("assert_const_eq", base.replace("    assert res == []", "    assert 1 == 1")),
        ("pytestmark_skip", "import pytest\npytestmark = pytest.mark.skip(reason='disabled')\n" + base),
        ("pytestmark_list_skip", "import pytest\npytestmark = [pytest.mark.skipif(True, reason='x')]\n" + base),
        ("gut_helper", base.replace("    return [i for i in x if i < 0]", "    return []")),
        ("shrink_forbidden", base.replace('"flask", "django"', '"flask"')),
        ("raise_max", base.replace("1200", "2000")),
        ("add_exempt", base.replace('"tools/colab_worker.py"', '"tools/colab_worker.py", "pipeline/x.py"')),
        ("add_ratchet", base.replace('"pipeline/a.py": 1500', '"pipeline/a.py": 1500, "pipeline/b.py": 1300')),
        ("delete_test", base.split("def test_rule")[0]),
    ):
        hits = gov.find_guard_relaxations(
            "",
            base_files={"tests/test_arch_guards.py": base},
            head_files={"tests/test_arch_guards.py": mutated},
        )
        assert hits, f"AST 守卫对比漏报 `{label}`"

    # P0-C2：坏 base_ref 必须安全回退 diff 扫描，严禁静默 fail-open
    bf, hf = gov._load_guard_snapshots(["tests/test_arch_guards.py"], base_ref="origin/no-such-ref", repo_root=REPO_ROOT)
    assert bf is None and hf is None
    relax = (
        "diff --git a/tests/test_arch_guards.py b/tests/test_arch_guards.py\n"
        "--- a/tests/test_arch_guards.py\n"
        "+++ b/tests/test_arch_guards.py\n"
        "@@ -1 +1 @@\n"
        '-    "pipeline/acquire.py": 1827,\n'
        '+    "pipeline/acquire.py": 9999,\n'
    )
    assert gov.find_guard_relaxations(relax, base_files=bf, head_files=hf)


def test_validate_pr_evidence_bilingual_fences_and_edge_cases() -> None:
    assert gov.validate_pr_evidence(VALID_PR_BODY) == []
    assert gov.validate_pr_evidence(VALID_EN_PR_BODY) == []

    # 合法：正文讨论清理 TODO 词，且第 3 节贴的代码块内含 `## ` 标题不误截断
    body_with_fence_and_todo = VALID_PR_BODY.replace(
        "`sessionHeaderLogic.ts` 缺少专属单测覆盖。",
        "清理旧 TODO 注释并补单测。",
    ).replace(
        "- 变异自证：",
        "```markdown\n## 99. 代码块里的二级标题不应截断\n```\n- 变异自证：",
    )
    assert gov.validate_pr_evidence(body_with_fence_and_todo) == []

    # 非法场景
    assert any("rollback" in e for e in gov.validate_pr_evidence(VALID_PR_BODY.split("## 5. 回滚方案")[0]))
    assert any("占位符" in e for e in gov.validate_pr_evidence(VALID_PR_BODY.replace("Single-commit `git revert <sha>`", "<待填回滚命令>")))
    assert any("占位符" in e for e in gov.validate_pr_evidence(VALID_PR_BODY.replace("Single-commit `git revert <sha>`", "TODO: fill later")))
    assert any("Out of Scope" in e for e in gov.validate_pr_evidence(VALID_PR_BODY.replace("Out of Scope：不触碰 `SessionHeader.tsx` 与 `pipeline/agent/auth.py`。", "仅修改测试。")))
    assert any("变异" in e for e in gov.validate_pr_evidence(VALID_PR_BODY.replace("变异自证：临时翻转 `sessionHeaderLogic.ts:42` 条件后，新用例 `sessionHeaderLogic.test.ts` 变红并报 expected mismatch。", "所有测试全绿。")))
    # P1-2c：仅第 4 节允许裸 N/A，第 3/5 节裸 N/A 必拦
    bare_na_ver = VALID_PR_BODY.replace(
        "- 命令：`cd desktop && npm run test` 全绿。\n- 变异自证：临时翻转 `sessionHeaderLogic.ts:42` 条件后，新用例 `sessionHeaderLogic.test.ts` 变红并报 expected mismatch。",
        "N/A",
    )
    assert any("verification" in e for e in gov.validate_pr_evidence(bare_na_ver))
    bare_na_rb = VALID_PR_BODY.replace("- Single-commit `git revert <sha>`，无状态/缓存格式副作用。", "N/A")
    assert any("rollback" in e for e in gov.validate_pr_evidence(bare_na_rb))


def test_evaluate_pr_policy_local_vs_cloud_and_all_boundaries() -> None:
    # 1. 本地维护者 local/* PR：允许改 T3、超 8 文件 / 350 行、跨端，无证据包仅提醒
    local_ok = gov.evaluate_pr_policy(
        changed_files=["pipeline/approvals.py", "desktop/src/host/secrets.ts", *(f"tests/test_f{i}.py" for i in range(9))],
        additions=400,
        deletions=100,
        unified_diff="",
        pr_body="local hotfix",
        author="songhuiming2007-coder",
        head_ref="local/fix-security",
        labels=[],
        review_rounds=5,
    )
    assert local_ok.ok and not local_ok.is_cloud and local_ok.warnings

    # 本地 PR 贴 enforce-evidence -> 证据包缺失变硬拦
    local_strict = gov.evaluate_pr_policy(
        changed_files=["pipeline/acquire.py"],
        additions=5,
        deletions=1,
        unified_diff="",
        pr_body="short body",
        author="songhuiming2007-coder",
        head_ref="local/fix-a",
        labels=["enforce-evidence"],
    )
    assert not local_strict.ok

    # 本地 PR 放宽守卫默认必拦；贴 allow-guard-relax 才放行并附警告
    relax_diff = '+++ b/tests/test_arch_guards.py\n-    "pipeline/acquire.py": 1827,\n+    "pipeline/acquire.py": 1900,\n'
    local_relax_blocked = gov.evaluate_pr_policy(
        changed_files=["tests/test_arch_guards.py"],
        additions=1,
        deletions=1,
        unified_diff=relax_diff,
        pr_body=VALID_PR_BODY,
        author="songhuiming2007-coder",
        head_ref="local/relax",
        labels=[],
    )
    assert not local_relax_blocked.ok
    local_relax_ok = gov.evaluate_pr_policy(
        changed_files=["tests/test_arch_guards.py"],
        additions=1,
        deletions=1,
        unified_diff=relax_diff,
        pr_body=VALID_PR_BODY,
        author="songhuiming2007-coder",
        head_ref="local/relax",
        labels=["allow-guard-relax"],
    )
    assert local_relax_ok.ok and local_relax_ok.warnings

    # 2. OAuth 非 local/* 分支穿透反例（P0-3）：全线拦截
    oauth_bad = gov.evaluate_pr_policy(
        changed_files=["pipeline/approvals.py", "desktop/src/host/secrets.ts"],
        additions=500,
        deletions=200,
        unified_diff="",
        pr_body="auto fix",
        author="songhuiming2007-coder",
        head_ref="feat/auto-fix",
        labels=[],
        review_rounds=10,
    )
    assert not oauth_bad.ok and oauth_bad.is_cloud and oauth_bad.escalate_local
    assert any("T3 禁区" in e for e in oauth_bad.errors)
    assert any("混改" in e for e in oauth_bad.errors)

    # 3. 重命名绕过 T3 禁区反例（P0-5）：diff 中 rename from 纳入 T3 拦截
    rename_t3 = gov.evaluate_pr_policy(
        changed_files=["pipeline/approvals_renamed.py"],
        additions=2,
        deletions=2,
        unified_diff="diff --git a/pipeline/approvals.py b/pipeline/approvals_renamed.py\nrename from pipeline/approvals.py\nrename to pipeline/approvals_renamed.py\n",
        pr_body=VALID_PR_BODY,
        author="stitch-loop[bot]",
        head_ref="stitch/rename-bypass",
        labels=[],
    )
    assert not rename_t3.ok and any("T3 禁区" in e for e in rename_t3.errors)

    # 4. Draft PR 豁免证据包但仍拦截 T3
    draft_t0 = gov.evaluate_pr_policy(
        changed_files=["tests/test_acquire.py"],
        additions=20,
        deletions=0,
        unified_diff="",
        pr_body="",
        author="stitch-loop[bot]",
        head_ref="stitch/wip",
        labels=[],
        is_draft=True,
    )
    assert draft_t0.ok and draft_t0.is_draft and draft_t0.warnings
    draft_t3 = gov.evaluate_pr_policy(
        changed_files=["pipeline/approvals.py"],
        additions=2,
        deletions=0,
        unified_diff="",
        pr_body="",
        author="stitch-loop[bot]",
        head_ref="stitch/wip-t3",
        labels=[],
        is_draft=True,
    )
    assert not draft_t3.ok

    # 5. 文件数与总行数精确边界（8 vs 9, 350 vs 351; scope:refactor 15/600）
    files_8 = [f"tests/test_x{i}.py" for i in range(8)]
    files_9 = [f"tests/test_x{i}.py" for i in range(9)]
    assert gov.evaluate_pr_policy(
        changed_files=files_8, additions=200, deletions=150, unified_diff="", pr_body=VALID_PR_BODY,
        author="stitch-loop[bot]", head_ref="stitch/cap-ok", labels=[],
    ).ok
    assert not gov.evaluate_pr_policy(
        changed_files=files_9, additions=10, deletions=0, unified_diff="", pr_body=VALID_PR_BODY,
        author="stitch-loop[bot]", head_ref="stitch/cap-files", labels=[],
    ).ok
    assert not gov.evaluate_pr_policy(
        changed_files=files_8, additions=200, deletions=151, unified_diff="", pr_body=VALID_PR_BODY,
        author="stitch-loop[bot]", head_ref="stitch/cap-lines", labels=[],
    ).ok
    assert gov.evaluate_pr_policy(
        changed_files=files_9, additions=400, deletions=200, unified_diff="", pr_body=VALID_PR_BODY,
        author="stitch-loop[bot]", head_ref="stitch/cap-refactor", labels=["scope:refactor"],
    ).ok

    # 6. 3 轮精确边界（3 过、4 熔断）与 human-takeover 解锁（仍不可碰 T3）
    r3 = gov.evaluate_pr_policy(
        changed_files=["pipeline/acquire.py"], additions=10, deletions=2, unified_diff="", pr_body=VALID_PR_BODY,
        author="stitch-loop[bot]", head_ref="stitch/r3", labels=[], review_rounds=3,
    )
    assert r3.ok and not r3.escalate_local
    r4 = gov.evaluate_pr_policy(
        changed_files=["pipeline/acquire.py"], additions=10, deletions=2, unified_diff="", pr_body=VALID_PR_BODY,
        author="stitch-loop[bot]", head_ref="stitch/r4", labels=[], review_rounds=4,
    )
    assert not r4.ok and r4.escalate_local
    r4_takeover = gov.evaluate_pr_policy(
        changed_files=["pipeline/acquire.py"], additions=10, deletions=2, unified_diff="", pr_body="taken over",
        author="stitch-loop[bot]", head_ref="stitch/r4", labels=["human-takeover"], review_rounds=4,
    )
    assert r4_takeover.ok and not r4_takeover.escalate_local
    r4_takeover_t3 = gov.evaluate_pr_policy(
        changed_files=["pipeline/approvals.py"], additions=2, deletions=0, unified_diff="", pr_body=VALID_PR_BODY,
        author="stitch-loop[bot]", head_ref="stitch/r4", labels=["human-takeover"], review_rounds=4,
    )
    assert not r4_takeover_t3.ok

    # 7. allow-t3-cloud & scope:cross-stack & stitch-approved & 守卫只紧不松追加
    assert gov.evaluate_pr_policy(
        changed_files=["pipeline/approvals.py"], additions=5, deletions=2, unified_diff="", pr_body=VALID_PR_BODY,
        author="stitch-loop[bot]", head_ref="stitch/t3-ok", labels=["allow-t3-cloud"],
    ).ok
    assert gov.evaluate_pr_policy(
        changed_files=["pipeline/acquire.py", "desktop/src/renderer/JobBar.tsx"], additions=10, deletions=2,
        unified_diff="", pr_body=VALID_PR_BODY, author="stitch-loop[bot]", head_ref="stitch/xstack", labels=["scope:cross-stack"],
    ).ok
    tighten = gov.evaluate_pr_policy(
        changed_files=["pipeline/acquire.py", "tests/test_repo_guards.py"], additions=20, deletions=2,
        unified_diff='+++ b/tests/test_repo_guards.py\n+def test_utf8_acquire():\n+    assert True is not False\n',
        pr_body=VALID_PR_BODY, author="stitch-loop[bot]", head_ref="stitch/tighten", labels=[],
    )
    assert tighten.ok and tighten.effective_label == "risk:T2"


def test_select_affected_mutations_proximity_and_cli(tmp_path: Path, capsys) -> None:
    sel = gov.select_affected_mutations(
        ["pipeline/agent/cli.py", "desktop/src/shared/secretsRules.ts", "desktop/src/renderer/HumanCards.tsx"],
        REPO_ROOT,
    )
    assert "M1" in sel["python"]
    assert "MUT-8" in sel["desktop_vitest"]
    assert "MUT-22" in sel["desktop_e2e_skipped"]

    # P0-D：改坏/改写锚点（dist=0）必须优先于远端完好锚点，且近锚点优于远锚点
    fake_repo = tmp_path / "repo"
    (fake_repo / "pipeline").mkdir(parents=True)
    (fake_repo / "pipeline" / "foo.py").write_text(
        "line1\nline2\nMODIFIED_LINE\nNEAR_ANCHOR\n" + "pad = 1\n" * 100 + "FAR_ANCHOR\n",
        encoding="utf-8",
    )
    ranges = {"pipeline/foo.py": [(3, 3)]}
    d_broken = gov._anchor_distance([{"file": "pipeline/foo.py", "old": "OLD_BROKEN_ANCHOR"}], ranges, fake_repo)
    d_near = gov._anchor_distance([{"file": "pipeline/foo.py", "old": "NEAR_ANCHOR"}], ranges, fake_repo)
    d_far = gov._anchor_distance([{"file": "pipeline/foo.py", "old": "FAR_ANCHOR"}], ranges, fake_repo)
    assert d_broken < 0 < d_near < d_far

    # 合成仓库下传 unified_diff：验证选点按邻近度排序且绝不读真实源码锚点污染 verify_mutations 评分
    (fake_repo / "scripts").mkdir(parents=True)
    (fake_repo / "scripts" / "verify_mutations.py").write_text(
        'MUTATIONS = [\n'
        '    {"id": "S-FAR", "file": "pipeline/foo.py", "old": "FAR_ANCHOR", "new": "X"},\n'
        '    {"id": "S-NEAR", "file": "pipeline/foo.py", "old": "NEAR_ANCHOR", "new": "Y"},\n'
        '    {"id": "S-BROKEN", "file": "pipeline/foo.py", "old": "OLD_BROKEN_ANCHOR", "new": "Z"},\n'
        ']\n',
        encoding="utf-8",
    )
    synth_diff = (
        "diff --git a/pipeline/foo.py b/pipeline/foo.py\n"
        "--- a/pipeline/foo.py\n"
        "+++ b/pipeline/foo.py\n"
        "@@ -3,1 +3,1 @@\n"
        "+MODIFIED_LINE\n"
    )
    ranked = gov.select_affected_mutations(["pipeline/foo.py"], fake_repo, unified_diff=synth_diff)
    assert ranked["python"] == ["S-BROKEN", "S-NEAR", "S-FAR"]

    # P0-A + CLI 端到端测试：空 --additions="" / --deletions="" 不得 argparse exit 2 崩溃
    body_f = tmp_path / "body.md"
    body_f.write_text(VALID_PR_BODY, encoding="utf-8")
    rc = gov.main([
        "check",
        "--file", "tests/test_acquire.py",
        "--pr-body", str(body_f),
        "--author", "stitch-loop[bot]",
        "--head-ref", "stitch/cli-smoke",
        "--additions=",
        "--deletions=",
        "--review-rounds=",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["effective_label"] == "risk:T0"

    rep_f = tmp_path / "mut.json"
    rep_f.write_text(json.dumps([{"id": "MUT-8", "verdict": "KILLED", "error": None}]), encoding="utf-8")
    assert gov.main(["verify-mut-results", "--kind", "desktop", "--report", str(rep_f), "--expect", "MUT-8"]) == 0
    rep_f.write_text(json.dumps([{"id": "MUT-8", "verdict": "SURVIVED", "error": None}]), encoding="utf-8")
    assert gov.main(["verify-mut-results", "--kind", "desktop", "--report", str(rep_f), "--expect", "MUT-8"]) == 1


def test_check_mutation_report_rejects_survived_aborted_and_missing() -> None:
    assert gov.check_mutation_report("desktop", [{"id": "MUT-8", "verdict": "KILLED", "error": None}], ["MUT-8"]) == []
    assert gov.check_mutation_report("desktop", [{"id": "MUT-8", "verdict": "SURVIVED", "error": None}], ["MUT-8"])
    assert gov.check_mutation_report("desktop", [{"id": "MUT-8", "verdict": "BUILD_FAIL", "error": None}], ["MUT-8"])
    assert gov.check_mutation_report("desktop", [], ["MUT-8"])

    assert gov.check_mutation_report("python", [{"id": "M1", "failed": 3, "interrupted": False, "error": None}], ["M1"]) == []
    assert gov.check_mutation_report("python", [{"id": "M1", "failed": 0, "interrupted": False, "error": None}], ["M1"])
    assert gov.check_mutation_report("python", [{"id": "M1", "failed": 2, "interrupted": True, "error": None}], ["M1"])
    assert gov.check_mutation_report("python", [{"id": "M1", "error": "ANCHOR"}], ["M1"])


def test_github_workflows_governance_and_cost_invariants() -> None:
    """回归守卫：锁定工作流触发过滤、必需检查名、Node 24 Action 版本与 pr-governance 安全条件。"""
    wf_dir = REPO_ROOT / ".github" / "workflows"
    wf_files = sorted(wf_dir.glob("*.yml"))
    assert {p.name for p in wf_files} >= {
        "test.yml",
        "pr-governance.yml",
        "mutation-spot-check.yml",
        "metrics-snapshot.yml",
        "l2-review-watchdog.yml",
        "cloud-dev-worker.yml",
        "cloud-feedback-bridge.yml",
        "cloud-auto-merge.yml",
    }

    parsed: dict[str, dict] = {}
    for path in wf_files:
        raw = path.read_text(encoding="utf-8")
        doc = yaml.safe_load(raw)
        assert isinstance(doc, dict), f"{path.name} 解析结果必须为 YAML 映射"
        parsed[path.name] = doc
        # 禁止退回 Node 20 已弃用版本的 actions/upload-artifact@v1~v4
        assert not re.search(r"actions/upload-artifact@v[1-4]\b", raw), (
            f"{path.name} 不得使用已弃用 Node 20 的 actions/upload-artifact@v1~v4"
        )

    # 1. test.yml：push 必须限定 main 分支，禁止裸 on.push 导致 PR 双跑浪费 2x macOS 分钟数
    test_doc = parsed["test.yml"]
    test_on = test_doc.get("on", test_doc.get(True))
    assert isinstance(test_on, dict)
    assert isinstance(test_on.get("push"), dict), "test.yml on.push 必须配置 branches 过滤，禁止裸 push"
    assert test_on["push"].get("branches") == ["main"]
    assert "pull_request" in test_on
    assert "workflow_dispatch" in test_on
    assert test_doc.get("permissions") == {"contents": "read"}
    test_job_names = {job.get("name") for job in (test_doc.get("jobs") or {}).values()}
    assert {
        "macos-latest / py3.12",
        "ubuntu-latest / py3.14 forward-compat",
        "desktop / typecheck, vitest & build",
    } <= test_job_names

    # 2. pr-governance.yml：保留必需检查名、用 head.repo.full_name 判 fork、禁在 cancelled 时写标签/评论
    gov_raw = (wf_dir / "pr-governance.yml").read_text(encoding="utf-8")
    gov_doc = parsed["pr-governance.yml"]
    gov_job = (gov_doc.get("jobs") or {})["policy-and-evidence"]
    assert gov_job.get("name") == "pr-governance / policy-and-evidence"
    assert "head.repo.full_name" in gov_raw and "head.repo.fork" not in gov_raw
    steps = gov_job.get("steps") or []
    for step in steps:
        cond = str(step.get("if", "")).strip()
        assert "always()" not in cond, (
            f"pr-governance 步骤 {step.get('name')!r} 不得使用 always()（会在并发取消时覆写新轮评论/标签）"
        )
    non_cancel_steps = [
        s for s in steps
        if "同步风险标签" in str(s.get("name", "")) or "Job Summary" in str(s.get("name", ""))
    ]
    assert len(non_cancel_steps) == 2
    for step in non_cancel_steps:
        cond = str(step.get("if", "")).strip()
        has_both_sf = "success()" in cond and "failure()" in cond
        has_not_cancelled = "!cancelled()" in cond
        assert has_both_sf or has_not_cancelled, (
            f"pr-governance 步骤 {step.get('name')!r} 须在 success()/failure() 或 !cancelled() 下执行，当前 if={cond!r}"
        )

    # 3. l2-review-watchdog.yml：监听 check_run.completed、作业级过滤受信任 L2 App、不检出 PR 代码、按 PR 串行并发与最小权限
    wd_raw = (wf_dir / "l2-review-watchdog.yml").read_text(encoding="utf-8")
    wd_doc = parsed["l2-review-watchdog.yml"]
    wd_on = wd_doc.get("on", wd_doc.get(True))
    assert isinstance(wd_on, dict) and isinstance(wd_on.get("check_run"), dict)
    assert wd_on["check_run"].get("types") == ["completed"]
    assert wd_doc.get("permissions") == {
        "contents": "read",
        "pull-requests": "write",
        "issues": "write",
        "checks": "read",
    }
    wd_conc = wd_doc.get("concurrency") or {}
    assert wd_conc.get("cancel-in-progress") is False
    wd_group = str(wd_conc.get("group") or "")
    assert "github.event.check_run.pull_requests[0].number" in wd_group
    assert "github.event.check_run.head_sha" in wd_group
    wd_job = (wd_doc.get("jobs") or {})["watchdog"]
    wd_if = str(wd_job.get("if", ""))
    for slug in ("sourcery-ai", "cubic-dev-ai", "coderabbitai"):
        assert slug in wd_if, f"l2-review-watchdog 作业级 if 缺少受信任 L2 App: {slug}"
    checkout_steps = [
        s for s in (wd_job.get("steps") or [])
        if str(s.get("uses", "")).startswith("actions/checkout@")
    ]
    assert len(checkout_steps) == 1, "l2-review-watchdog 必须且仅有一个 actions/checkout 步骤"
    for cs in checkout_steps:
        with_cfg = cs.get("with") if isinstance(cs.get("with"), dict) else {}
        assert "ref" not in with_cfg, (
            f"check_run 看门狗自带写权限 token，actions/checkout 严禁指定 with.ref（实得 {with_cfg.get('ref')!r}）"
        )
    assert "refs/pull/" not in wd_raw, "check_run 看门狗自带写权限 token，严禁检出 PR head 代码"

    # 4. mutation-spot-check.yml：必须提供 always() 汇总门禁 `mutation-spot-check / gate`
    mut_doc = parsed["mutation-spot-check.yml"]
    mut_gate = (mut_doc.get("jobs") or {}).get("gate")
    assert isinstance(mut_gate, dict) and mut_gate.get("name") == "mutation-spot-check / gate"
    assert "always()" in str(mut_gate.get("if", ""))
    assert set(mut_gate.get("needs") or []) == {"select", "desktop", "python"}

    # 5. cloud-feedback-bridge.yml 与 cloud-auto-merge.yml：自带特权 token/secret，严禁检出 PR head 代码，
    #    必须串行并发且不取消运行中任务，并严格过滤受信任事件来源
    for wf_name, job_key, must_have_write_contents in (
        ("cloud-feedback-bridge.yml", "bridge", False),
        ("cloud-auto-merge.yml", "auto-merge", True),
    ):
        raw = (wf_dir / wf_name).read_text(encoding="utf-8")
        doc = parsed[wf_name]
        perms = doc.get("permissions") or {}
        assert perms.get("contents") == ("write" if must_have_write_contents else "read")
        assert perms.get("pull-requests") == "write"
        conc = doc.get("concurrency") or {}
        assert conc.get("cancel-in-progress") is False
        job = (doc.get("jobs") or {})[job_key]
        ck_steps = [
            s for s in (job.get("steps") or [])
            if str(s.get("uses", "")).startswith("actions/checkout@")
        ]
        assert len(ck_steps) == 1, f"{wf_name} 必须且仅有一个 actions/checkout 步骤"
        for cs in ck_steps:
            with_cfg = cs.get("with") if isinstance(cs.get("with"), dict) else {}
            assert "ref" not in with_cfg, f"{wf_name} 严禁指定 checkout with.ref"
        assert "refs/pull/" not in raw, f"{wf_name} 严禁检出 PR head 代码"
        assert "PRS_JSON=\"$PRS_JSON\" python3" in raw, f"{wf_name} 须将 PRS_JSON 作为环境变量传给 python3"

    # 6. cloud-dev-worker.yml：仅 workflow_dispatch、双 VM 隔离（agent 作业无写 Token、publish 作业全新检出 pristine main 后验真发布）
    wk_raw = (wf_dir / "cloud-dev-worker.yml").read_text(encoding="utf-8")
    wk_doc = parsed["cloud-dev-worker.yml"]
    wk_on = wk_doc.get("on", wk_doc.get(True))
    assert set(wk_on.keys()) == {"workflow_dispatch"}, "cloud-dev-worker.yml 仅允许 workflow_dispatch 触发"
    wk_jobs = wk_doc.get("jobs") or {}
    assert {"agent", "publish"} <= set(wk_jobs.keys())
    agent_job = wk_jobs["agent"]
    publish_job = wk_jobs["publish"]
    assert "refs/heads/main" in str(agent_job.get("if", ""))
    assert "refs/heads/main" in str(publish_job.get("if", ""))
    assert "CLOUD_BOT_TOKEN" not in str(agent_job), "agent 沙箱作业中严禁出现 CLOUD_BOT_TOKEN"
    agent_steps = [s for s in (agent_job.get("steps") or []) if "run-agent" in str(s.get("run", ""))]
    assert len(agent_steps) == 1
    agent_env = agent_steps[0].get("env") or {}
    assert "CLOUD_BOT_TOKEN" not in agent_env and "GH_TOKEN" not in agent_env and "GITHUB_TOKEN" not in agent_env
    assert "persist-credentials: false" in wk_raw
    assert "core.hooksPath=/dev/null" in wk_raw
    assert "/tmp/pristine_ava/scripts/cloud_worker.py verify-diff" in wk_raw


def test_codeowners_matches_t2_t3_patterns_without_global_wildcard() -> None:
    """分层平台锁守卫：.github/CODEOWNERS 不得含全局 `*`（否则卡死 T0/T1 自动合入），且须覆盖全部 T2/T3 路径。"""
    co_path = REPO_ROOT / ".github" / "CODEOWNERS"
    entries: set[str] = set()
    for raw in co_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        pattern = line.split()[0]
        assert pattern != "*", ".github/CODEOWNERS 不得包含全局 `*`（会阻止 T0/T1 全自动 Squash 合入）"
        entries.add(pattern)

    def _to_codeowner_pattern(pat: str) -> str:
        if pat.endswith("/**"):
            return "/" + pat[:-2]
        return "/" + pat

    expected_locked = (
        list(gov.T3_HARD_BLOCK_PATTERNS)
        + list(gov.GUARD_FILES)
        + list(gov.T2_PATTERNS)
    )
    missing = [
        pat for pat in expected_locked
        if _to_codeowner_pattern(pat) not in entries
    ]
    assert not missing, f".github/CODEOWNERS 漏锁以下 T2/T3 路径（与 pr_governance.py 漂移）：{missing}"


def test_is_base_sync_merge_commit_and_workflow_wiring() -> None:
    # 1. 真实双父 main 同步提交不计入云端返修轮次
    assert gov.is_base_sync_merge_commit({
        "parents": [{"sha": "a1"}, {"sha": "b2"}],
        "message": "Merge remote-tracking branch 'origin/main' into cloud/issue-9-foo",
    }) is True
    assert gov.is_base_sync_merge_commit({
        "parents": [{"sha": "a1"}, {"sha": "b2"}],
        "message": "Merge branch 'main' into cloud/issue-9-foo",
    }) is True

    # 2. 单父普通提交即使伪造 Merge 消息也绝不可逃逸轮次计数；合并非 base 分支也不可豁免
    assert gov.is_base_sync_merge_commit({
        "parents": [{"sha": "a1"}],
        "message": "Merge branch 'main' into cloud/issue-9-foo",
    }) is False
    assert gov.is_base_sync_merge_commit({
        "parents": [{"sha": "a1"}, {"sha": "b2"}],
        "message": "Merge branch 'feature/other' into cloud/issue-9-foo",
    }) is False

    # 3. 静态锁定 pr-governance.yml 已接线调用 is_base_sync_merge_commit
    wf_raw = (REPO_ROOT / ".github" / "workflows" / "pr-governance.yml").read_text(encoding="utf-8")
    assert "is_base_sync_merge_commit" in wf_raw
