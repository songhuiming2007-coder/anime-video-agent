"""云端零 UI 派单脚本 `scripts/cloud_dispatch.py` 的全边界单元测试与反例自测。"""

from __future__ import annotations

import json

from scripts import cloud_dispatch as disp
from scripts import pr_governance as gov


def test_preflight_blocks_t3_unapproved_t2_cross_stack_and_file_cap() -> None:
    # 1. T0 与 T1 合法放行且允许自动合入
    t0 = disp.preflight_dispatch(
        goal="为 desktop/src/shared/repoRoot.ts 补全专属 Vitest 单元测试与变异自证",
        allowlist=["desktop/tests/shared/repoRoot.test.ts"],
    )
    assert t0.ok and t0.effective_tier == "T0" and t0.auto_merge_eligible is True

    t1 = disp.preflight_dispatch(
        goal="修复 pipeline/acquire.py 边界空串校验并补单测",
        allowlist=["pipeline/acquire.py", "tests/test_acquire.py"],
    )
    assert t1.ok and t1.effective_tier == "T1" and t1.auto_merge_eligible is True

    # 2. T3 硬禁区（含人工卡点、安全边界与云端基建自身）必须直接拦截
    for t3_path in (
        "pipeline/approvals.py",
        "pipeline/agent/auth.py",
        ".github/workflows/cloud-dev-worker.yml",
        ".github/workflows/cloud-auto-merge.yml",
        "scripts/cloud_dispatch.py",
        "scripts/cloud_worker.py",
        "scripts/cloud_feedback_bridge.py",
        "scripts/cloud_auto_merge.py",
        "pyproject.toml",
    ):
        res = disp.preflight_dispatch(goal="尝试修改高危禁区文件", allowlist=[t3_path])
        assert not res.ok and res.auto_merge_eligible is False
        assert any("T3 云端禁区" in e for e in res.errors), f"{t3_path} 应被 T3 拦截"

    # 3. T2（含只紧不松守卫文件与 .agents/ Skill）默认拦截，显式 --allow-t2 放行但禁止自动合入
    for t2_path in ("pipeline/tts/runner.py", "tests/test_repo_guards.py", ".agents/skills/cloud-dispatch/SKILL.md"):
        blocked = disp.preflight_dispatch(goal="调整核心子包或守卫文件", allowlist=[t2_path])
        assert not blocked.ok and blocked.effective_tier == "T2" and blocked.auto_merge_eligible is False
        allowed = disp.preflight_dispatch(goal="调整核心子包或守卫文件", allowlist=[t2_path], allow_t2=True)
        assert allowed.ok and allowed.effective_tier == "T2" and allowed.auto_merge_eligible is False
        assert any("不会自动合入" in w for w in allowed.warnings)

    # 4. 超文件数与跨端混改默认拦截
    too_many = disp.preflight_dispatch(
        goal="批量修改过多测试文件",
        allowlist=[f"tests/test_f{i}.py" for i in range(9)],
    )
    assert not too_many.ok and any("上限" in e for e in too_many.errors)
    assert disp.preflight_dispatch(
        goal="重构专项放宽到 15 文件",
        allowlist=[f"tests/test_f{i}.py" for i in range(9)],
        refactor=True,
    ).ok

    xstack = disp.preflight_dispatch(
        goal="同时改动 Python 和 Electron 文件",
        allowlist=["pipeline/acquire.py", "desktop/src/renderer/JobBar.tsx"],
    )
    assert not xstack.ok and any("混改" in e for e in xstack.errors)
    assert disp.preflight_dispatch(
        goal="显式跨端专项改动",
        allowlist=["pipeline/acquire.py", "desktop/src/renderer/JobBar.tsx"],
        cross_stack=True,
    ).ok

    # 5. 目标过短拦截、空白名单 fail-closed 拦截 & 刻意设计关键字提醒
    short_goal = disp.preflight_dispatch(goal="修bug", allowlist=["tests/test_acquire.py"])
    assert not short_goal.ok

    empty_allow = disp.preflight_dispatch(goal="未指定白名单文件的合法长度目标", allowlist=[])
    assert not empty_allow.ok and any("--allow" in e for e in empty_allow.errors)

    n4_warn = disp.preflight_dispatch(
        goal="评估 ONNX 能否切换到 CoreML 加速",
        allowlist=["pipeline/faces.py"],
    )
    assert any("N4" in w for w in n4_warn.warnings)


def test_task_spec_marker_slug_and_worker_dispatch_payload() -> None:
    assert disp.slugify_branch_suffix("test(desktop): add unit tests for repoRoot") == "test-desktop-add-unit-tests-for-repo"
    assert disp.slugify_branch_suffix("纯中文任务标题") == "task"

    cmds = disp.infer_verification_commands(["desktop/tests/shared/repoRoot.test.ts"])
    assert cmds == ["cd desktop && npm run typecheck && npm run test && npm run build"]

    py_cmds = disp.infer_verification_commands(["pipeline/acquire.py", "tests/test_acquire.py"])
    assert py_cmds == ["uv run pytest -q tests/test_acquire.py tests/test_static.py"]

    body = disp.build_issue_body(
        goal="为 desktop/src/shared/repoRoot.ts 补全单测（防注释注入 --> 串）",
        allowlist=["desktop/tests/shared/repoRoot.test.ts"],
        out_of_scope=["不修改 desktop/src/shared/repoRoot.ts"],
        verification_cmds=cmds,
        effective_tier="T0",
        auto_merge_eligible=True,
    )
    parsed = disp.parse_task_spec_marker(body)
    assert parsed is not None
    assert parsed["allowlist"] == ["desktop/tests/shared/repoRoot.test.ts"]
    assert parsed["effective_tier"] == "T0"
    assert "-->" in str(parsed["goal"])

    payload = disp.build_worker_dispatch_payload(mode="develop", ref="main", issue_number=42, driver="gemini")
    assert payload == {"ref": "main", "inputs": {"mode": "develop", "issue_number": "42", "driver": "gemini"}}


def test_cli_preflight_and_dry_run_json(capsys) -> None:
    rc_ok = disp.main([
        "preflight",
        "--goal",
        "补全 repoRoot.ts 单元测试覆盖所有报错分支",
        "--allow",
        "desktop/tests/shared/repoRoot.test.ts",
    ])
    assert rc_ok == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["effective_tier"] == "T0" and out["auto_merge_eligible"] is True

    rc_dry = disp.main([
        "dispatch",
        "--goal",
        "补全 repoRoot.ts 单元测试覆盖所有报错分支",
        "--allow",
        "desktop/tests/shared/repoRoot.test.ts",
        "--dry-run",
    ])
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True and dry_out["preflight"]["effective_tier"] == "T0"
    assert disp.parse_task_spec_marker(dry_out["issue_body"]) is not None

    rc_bad = disp.main([
        "preflight",
        "--goal",
        "试图触碰审批闸门",
        "--allow",
        "pipeline/approvals.py",
    ])
    assert rc_bad == 1
    assert gov.classify_path_risk("scripts/cloud_dispatch.py") == "T3"
