#!/usr/bin/env python3
"""云端异步开发零 UI 派单工具（GitHub Issue + GitHub Actions `cloud-dev-worker.yml`，纯标准库实现）。

供本地 Coding Agent（通过 `.agents/skills/cloud-dispatch/SKILL.md`）或开发者 CLI 调用：
  uv run python scripts/cloud_dispatch.py preflight --goal "..." --allow desktop/tests/shared/repoRoot.test.ts
  uv run python scripts/cloud_dispatch.py dispatch --repo songhuiming2007-coder/anime-video-agent \
      --title "test(desktop): add unit tests for repoRoot" \
      --goal "为 desktop/src/shared/repoRoot.ts 补全专属 Vitest 单元测试与变异自证" \
      --allow desktop/tests/shared/repoRoot.test.ts
  uv run python scripts/cloud_dispatch.py status --issue 12

零第三方 SaaS 绑定、零本机模型 Key：仅通过已登录的 `gh` CLI 建留痕 Issue 并触发仓库自带的
`.github/workflows/cloud-dev-worker.yml`；核心预检与任务载荷构造均为无副作用纯函数，单测见
`tests/test_cloud_dispatch.py`。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import pr_governance as gov  # noqa: E402

DEFAULT_REPO = "songhuiming2007-coder/anime-video-agent"
WORKER_WORKFLOW_FILE = "cloud-dev-worker.yml"
TASK_SPEC_MARKER_PREFIX = "<!-- ava-cloud-task-spec "
TASK_SPEC_MARKER_RE = re.compile(r"<!--\s*ava-cloud-task-spec\s+(\{.*?\})\s*-->", re.DOTALL)
_SLUG_BAD_RE = re.compile(r"[^a-z0-9]+")

# docs/dev/issues/README.md §三 刻意设计保护关键词（派单前提醒，防止云端误当缺陷修改）
DELIBERATE_DESIGN_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("N1", re.compile(r"\bwd\s*tagger\b|\bTAGGERS\b", re.IGNORECASE), "N1：pipeline/vindex.py::TAGGERS 中 WD tagger 占位按 ADR-0015 刻意保留"),
    ("N4", re.compile(r"coreml", re.IGNORECASE), "N4：ONNX 固定走 CPUExecutionProvider，严禁引入 CoreML"),
    ("N6/N22", re.compile(r"同音字|回读漏报|asr.*读音", re.IGNORECASE), "N6/N22：ASR 同音字与回读局限归 03.5 人耳 + g2p，非代码缺陷"),
    ("N11", re.compile(r"numpy\s*2\.5|crawl4ai|TG-1|package\.json", re.IGNORECASE), "N11：依赖上界（numpy<2.5 / crawl4ai<0.9.6）与 desktop/package.json 白名单为实证锁定"),
    ("D26", re.compile(r"\bspeed\b.*(?:合成|tts|语速)|语速系数", re.IGNORECASE), "D26：speed 语速系数刻意未接合成链，严禁做无真实需求的假接入"),
)


@dataclass
class DispatchPreflight:
    ok: bool
    risk_tier: str
    effective_tier: str
    auto_merge_eligible: bool
    buckets: dict[str, list[str]]
    allowlist: list[str]
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "risk_tier": self.risk_tier,
            "effective_tier": self.effective_tier,
            "auto_merge_eligible": self.auto_merge_eligible,
            "buckets": self.buckets,
            "allowlist": self.allowlist,
            "errors": self.errors,
            "warnings": self.warnings,
        }


def slugify_branch_suffix(title: str, *, max_len: int = 36) -> str:
    """将任务标题转换为安全 ASCII 分支后缀（纯中文或空串回退 `task`）。"""
    cleaned = _SLUG_BAD_RE.sub("-", (title or "").lower()).strip("-")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("-")
    return cleaned or "task"


def render_task_spec_marker(spec: dict[str, object]) -> str:
    encoded = json.dumps(spec, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    # 防止任务说明中意外出现 `-->` 截断 HTML 注释
    safe = encoded.replace("-->", "--\\u003e")
    return f"<!-- ava-cloud-task-spec {safe} -->"


def parse_task_spec_marker(text: str) -> dict[str, object] | None:
    m = TASK_SPEC_MARKER_RE.search(text or "")
    if not m:
        return None
    try:
        obj = json.loads(m.group(1))
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def preflight_dispatch(
    *,
    goal: str,
    allowlist: Iterable[str],
    out_of_scope: Iterable[str] = (),
    allow_t2: bool = False,
    refactor: bool = False,
    cross_stack: bool = False,
) -> DispatchPreflight:
    """派单前风险与范围预检：在触发云端 Worker 前先拦死 T3 禁区、越界规模与未授权 T2。"""
    clean_goal = (goal or "").strip()
    norm_allow = sorted({gov._norm(p) for p in allowlist if gov._norm(p)})
    risk_tier, buckets = gov.classify_pr_risk(norm_allow)

    hard_t3 = [p for p in buckets["T3"] if not gov.is_guard_file(p)]
    guard_t3 = [p for p in buckets["T3"] if gov.is_guard_file(p)]
    effective_tier = risk_tier
    if not hard_t3 and guard_t3:
        effective_tier = "T2"

    errors: list[str] = []
    warnings: list[str] = []

    if len(clean_goal) < 6:
        errors.append("任务目标（--goal）过短或为空，请写清根因与预期行为变化")

    if not norm_allow:
        errors.append("必须通过 --allow 指定至少一个允许修改的仓内相对路径（fail-closed，禁止无边界派单）")

    if hard_t3:
        errors.append(
            "目标包含 T3 云端禁区文件，禁止派发云端代理（须留本地处理）：" + ", ".join(hard_t3)
        )

    if effective_tier == "T2":
        t2_targets = sorted(set(buckets["T2"]) | set(guard_t3))
        if not allow_t2:
            errors.append(
                "目标触及 T2 高危路径或守卫文件，须显式传 --allow-t2 确认"
                "（PR 不会自动合入，须人工贴 stitch-approved 并审批）：" + ", ".join(t2_targets)
            )
        else:
            warnings.append(
                "已显式授权派发 T2 任务；该 PR 受 CODEOWNERS 与治理门禁保护，不会自动合入 main，须人工审批"
            )

    max_files = gov.REFACTOR_CLOUD_MAX_FILES if refactor else gov.DEFAULT_CLOUD_MAX_FILES
    if len(norm_allow) > max_files:
        errors.append(f"允许修改文件数超云端上限：{len(norm_allow)} > {max_files}（重构专项需 --refactor）")

    touches_py = any(p.startswith("pipeline/") for p in norm_allow)
    touches_desktop = any(p.startswith("desktop/") for p in norm_allow)
    if touches_py and touches_desktop and not cross_stack:
        errors.append("云端单次任务禁止混改 pipeline/ 与 desktop/（跨端专项需 --cross-stack）")

    combined_text = clean_goal + "\n" + "\n".join(str(x) for x in out_of_scope)
    for code, pat, hint in DELIBERATE_DESIGN_PATTERNS:
        if pat.search(combined_text):
            warnings.append(f"命中刻意设计关键字 {code}，请确认不是误改暂缓项：{hint}")

    auto_merge_eligible = (not errors) and (effective_tier in gov.AUTO_MERGE_ALLOWED_TIERS)
    return DispatchPreflight(
        ok=len(errors) == 0,
        risk_tier=risk_tier,
        effective_tier=effective_tier,
        auto_merge_eligible=auto_merge_eligible,
        buckets=buckets,
        allowlist=norm_allow,
        errors=errors,
        warnings=warnings,
    )


def infer_verification_commands(
    allowlist: Iterable[str],
    explicit_cmds: Iterable[str] = (),
) -> list[str]:
    """根据允许修改路径自动推导云端必跑验证命令（保留显式覆盖项并去重）。"""
    cmds: list[str] = []
    seen: set[str] = set()

    def _add(cmd: str) -> None:
        c = cmd.strip()
        if c and c not in seen:
            seen.add(c)
            cmds.append(c)

    for c in explicit_cmds:
        _add(c)

    paths = [gov._norm(p) for p in allowlist if gov._norm(p)]
    touches_desktop = any(p.startswith("desktop/") for p in paths)
    touches_py = any(p.startswith(("pipeline/", "tests/", "scripts/", "tools/")) for p in paths)

    if touches_desktop:
        _add("cd desktop && npm run typecheck && npm run test && npm run build")

    if touches_py:
        py_tests = [p for p in paths if p.startswith("tests/test_") and p.endswith(".py")]
        if py_tests:
            _add("uv run pytest -q " + " ".join(sorted(set(py_tests))) + " tests/test_static.py")
        else:
            _add("uv run pytest -q tests/test_static.py tests/test_repo_guards.py")

    if not cmds:
        _add("uv run pytest -q tests/test_static.py")
        _add("cd desktop && npm run typecheck && npm run test && npm run build")

    return cmds


def build_task_spec(
    *,
    goal: str,
    allowlist: list[str],
    out_of_scope: list[str],
    verification_cmds: list[str],
    effective_tier: str,
    allow_t2: bool = False,
    refactor: bool = False,
    cross_stack: bool = False,
    extra_notes: str = "",
) -> dict[str, object]:
    return {
        "goal": goal.strip(),
        "allowlist": list(allowlist),
        "out_of_scope": list(out_of_scope),
        "verification_cmds": list(verification_cmds),
        "effective_tier": effective_tier,
        "allow_t2": bool(allow_t2),
        "refactor": bool(refactor),
        "cross_stack": bool(cross_stack),
        "extra_notes": extra_notes.strip(),
    }


def build_issue_body(
    *,
    goal: str,
    allowlist: list[str],
    out_of_scope: list[str],
    verification_cmds: list[str],
    effective_tier: str,
    auto_merge_eligible: bool,
    allow_t2: bool = False,
    refactor: bool = False,
    cross_stack: bool = False,
    extra_notes: str = "",
) -> str:
    spec = build_task_spec(
        goal=goal,
        allowlist=allowlist,
        out_of_scope=out_of_scope,
        verification_cmds=verification_cmds,
        effective_tier=effective_tier,
        allow_t2=allow_t2,
        refactor=refactor,
        cross_stack=cross_stack,
        extra_notes=extra_notes,
    )
    allow_md = "\n".join(f"- `{p}`" for p in allowlist) if allowlist else "- （未限定具体路径，严格控制在 ≤ 8 文件 / ≤ 350 行）"
    oos_items = list(out_of_scope) or [
        "禁止修改任何 T3 禁区文件（四大人工停机点、凭据/安全边界、CI/治理脚本与依赖锁）",
        "禁止放宽既有静态守卫、测试断言或行数棘轮上限",
        "禁止触碰 docs/dev/issues/README.md §三刻意设计项（N1/N4/N6/N22/N11/D26）",
    ]
    oos_md = "\n".join(f"- {item}" for item in oos_items)
    verify_md = "\n".join(f"- `{cmd}`" for cmd in verification_cmds)
    merge_note = (
        "是（CI + 治理门禁 + 变异门禁 + Sourcery 0 未解评论后自动 Squash 合并）"
        if auto_merge_eligible
        else "否（需维护者人工审批）"
    )

    sections = [
        render_task_spec_marker(spec),
        "### 目标与根因",
        goal.strip(),
        "",
        "### 风险分级与自动合入",
        f"- Risk Tier：`{effective_tier}`",
        f"- 允许自动 Squash 合入：`{merge_note}`",
        "",
        "### 允许修改目录 / 文件白名单",
        allow_md,
        "",
        "### Out of Scope（禁止触碰边界）",
        oos_md,
        "",
        "### 必跑验收命令与变异自证",
        verify_md,
        "- 至少完成 1 次真实变异检验（临时改坏被测逻辑，确认对应测试变红后再还原）。",
    ]
    if extra_notes.strip():
        sections.extend(["", "### 补充说明", extra_notes.strip()])
    return "\n".join(sections) + "\n"


def build_worker_dispatch_payload(
    *,
    mode: str,
    ref: str = "main",
    issue_number: int | None = None,
    pr_number: int | None = None,
    round_num: int = 0,
    driver: str = "",
) -> dict[str, object]:
    inputs: dict[str, str] = {"mode": mode}
    if issue_number is not None:
        inputs["issue_number"] = str(issue_number)
    if pr_number is not None:
        inputs["pr_number"] = str(pr_number)
    if round_num > 0:
        inputs["round"] = str(round_num)
    if driver.strip():
        inputs["driver"] = driver.strip()
    return {"ref": ref, "inputs": inputs}


def _run_gh(args: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["gh", *args],
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} exited {proc.returncode}: {proc.stderr.strip()}")
    return proc


def dispatch_worker_workflow(
    repo: str,
    *,
    mode: str,
    ref: str = "main",
    issue_number: int | None = None,
    pr_number: int | None = None,
    round_num: int = 0,
    driver: str = "",
) -> None:
    payload = build_worker_dispatch_payload(
        mode=mode,
        ref=ref,
        issue_number=issue_number,
        pr_number=pr_number,
        round_num=round_num,
        driver=driver,
    )
    _run_gh(
        [
            "api",
            "-X",
            "POST",
            f"repos/{repo}/actions/workflows/{WORKER_WORKFLOW_FILE}/dispatches",
            "--input",
            "-",
        ],
        input_text=json.dumps(payload, ensure_ascii=False),
    )


def _create_tracking_issue(
    *,
    repo: str,
    title: str,
    body: str,
    effective_tier: str,
) -> tuple[int, str]:
    risk_label = f"risk:{effective_tier}"
    risk_colors = {"risk:T0": "0e8a16", "risk:T1": "fbca04", "risk:T2": "d93f0b", "risk:T3": "b60205"}
    _run_gh([
        "label", "create", "cloud-dispatch",
        "--repo", repo,
        "--color", "1d76db",
        "--description", "Dispatched to GitHub Actions cloud dev worker",
        "--force",
    ])
    _run_gh([
        "label", "create", risk_label,
        "--repo", repo,
        "--color", risk_colors.get(risk_label, "ededed"),
        "--force",
    ])
    proc = _run_gh(
        ["api", "-X", "POST", f"repos/{repo}/issues", "--input", "-"],
        input_text=json.dumps(
            {
                "title": title,
                "body": body,
                "labels": ["cloud-dispatch", risk_label],
            },
            ensure_ascii=False,
        ),
    )
    obj = json.loads(proc.stdout or "{}")
    return int(obj["number"]), str(obj.get("html_url") or "")


def _cmd_preflight(args: argparse.Namespace) -> int:
    pf = preflight_dispatch(
        goal=args.goal,
        allowlist=args.allow or [],
        out_of_scope=args.out_of_scope or [],
        allow_t2=args.allow_t2,
        refactor=args.refactor,
        cross_stack=args.cross_stack,
    )
    cmds = infer_verification_commands(pf.allowlist, args.verify or [])
    out = pf.to_dict()
    out["verification_cmds"] = cmds
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if pf.ok else 1


def _cmd_dispatch(args: argparse.Namespace) -> int:
    pf = preflight_dispatch(
        goal=args.goal,
        allowlist=args.allow or [],
        out_of_scope=args.out_of_scope or [],
        allow_t2=args.allow_t2,
        refactor=args.refactor,
        cross_stack=args.cross_stack,
    )
    if not pf.ok:
        print(json.dumps(pf.to_dict(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    cmds = infer_verification_commands(pf.allowlist, args.verify or [])
    issue_title = (args.title or args.goal.strip().splitlines()[0])[:100]
    issue_body = build_issue_body(
        goal=args.goal,
        allowlist=pf.allowlist,
        out_of_scope=args.out_of_scope or [],
        verification_cmds=cmds,
        effective_tier=pf.effective_tier,
        auto_merge_eligible=pf.auto_merge_eligible,
        allow_t2=args.allow_t2,
        refactor=args.refactor,
        cross_stack=args.cross_stack,
        extra_notes=args.notes or "",
    )

    if args.dry_run:
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "preflight": pf.to_dict(),
                    "title": issue_title,
                    "verification_cmds": cmds,
                    "issue_body": issue_body,
                    "dispatch_payload": build_worker_dispatch_payload(
                        mode="develop",
                        ref=args.starting_branch,
                        issue_number=0,
                        driver=args.driver or "",
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    issue_number, issue_url = _create_tracking_issue(
        repo=args.repo,
        title=issue_title,
        body=issue_body,
        effective_tier=pf.effective_tier,
    )
    dispatch_worker_workflow(
        args.repo,
        mode="develop",
        ref="main",
        issue_number=issue_number,
        driver=args.driver or "",
    )
    actions_url = f"https://github.com/{args.repo}/actions/workflows/{WORKER_WORKFLOW_FILE}"
    result = {
        "ok": True,
        "repo": args.repo,
        "workflow": WORKER_WORKFLOW_FILE,
        "actions_url": actions_url,
        "issue_number": issue_number,
        "issue_url": issue_url,
        "effective_tier": pf.effective_tier,
        "auto_merge_eligible": pf.auto_merge_eligible,
        "warnings": pf.warnings,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    proc = _run_gh([
        "api",
        f"repos/{args.repo}/actions/workflows/{WORKER_WORKFLOW_FILE}/runs?per_page=8",
    ])
    runs = (json.loads(proc.stdout or "{}").get("workflow_runs") or [])
    summary = [
        {
            "id": r.get("id"),
            "status": r.get("status"),
            "conclusion": r.get("conclusion"),
            "event": r.get("event"),
            "display_title": r.get("display_title"),
            "created_at": r.get("created_at"),
            "html_url": r.get("html_url"),
        }
        for r in runs
        if isinstance(r, dict)
    ]
    print(json.dumps({"workflow": WORKER_WORKFLOW_FILE, "runs": summary}, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="AVA 云端异步任务零 UI 派单工具（GitHub Actions Cloud Worker）")
    sub = p.add_subparsers(dest="cmd", required=True)

    pf = sub.add_parser("preflight", help="派单前风险预检（不触发远端写入）")
    pf.add_argument("--repo", default=DEFAULT_REPO)
    pf.add_argument("--goal", required=True, help="一句话描述任务目标与根因")
    pf.add_argument("--allow", action="append", help="允许修改的仓内相对路径（可重复）")
    pf.add_argument("--out-of-scope", action="append", help="额外禁止触碰边界（可重复）")
    pf.add_argument("--verify", action="append", help="显式验收命令（可重复）")
    pf.add_argument("--allow-t2", action="store_true", help="显式确认派发 T2 高危任务（仍需人工审批合入）")
    pf.add_argument("--refactor", action="store_true", help="声明重构专项（上限 15 文件）")
    pf.add_argument("--cross-stack", action="store_true", help="声明跨端专项（允许同时触及 pipeline/ 与 desktop/）")
    pf.set_defaults(func=_cmd_preflight)

    dp = sub.add_parser("dispatch", help="风险预检 + 建留痕 Issue + 触发 cloud-dev-worker.yml")
    dp.add_argument("--repo", default=DEFAULT_REPO)
    dp.add_argument("--title", default="", help="任务标题（默认取 goal 首行）")
    dp.add_argument("--goal", required=True, help="任务目标与根因说明")
    dp.add_argument("--allow", action="append", help="允许修改的仓内相对路径（可重复）")
    dp.add_argument("--out-of-scope", action="append", help="额外禁止触碰边界（可重复）")
    dp.add_argument("--verify", action="append", help="显式验收命令（可重复）")
    dp.add_argument("--notes", default="", help="补充上下文说明")
    dp.add_argument("--driver", default="", help="可选覆盖云端模型驱动（gemini / claude / codex / pi）")
    dp.add_argument("--starting-branch", default="main", help="基准分支，默认 main")
    dp.add_argument("--allow-t2", action="store_true", help="显式确认派发 T2 高危任务")
    dp.add_argument("--refactor", action="store_true", help="声明重构专项")
    dp.add_argument("--cross-stack", action="store_true", help="声明跨端专项")
    dp.add_argument("--dry-run", action="store_true", help="仅预检并输出渲染载荷，不写 GitHub")
    dp.set_defaults(func=_cmd_dispatch)

    st = sub.add_parser("status", help="查看最近 cloud-dev-worker 运行状态")
    st.add_argument("--repo", default=DEFAULT_REPO)
    st.set_defaults(func=_cmd_status)

    args = p.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
