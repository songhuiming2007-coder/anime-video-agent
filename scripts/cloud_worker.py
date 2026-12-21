#!/usr/bin/env python3
"""GitHub Actions 自托管云端开发 Worker 核心驱动与推前门禁（纯标准库实现）。

供 `.github/workflows/cloud-dev-worker.yml` 两阶段隔离作业调用（Job 1 零写 Token 沙箱执行，Job 2 全新干净 VM 验真并发布）：
  1. `prepare`    （Job 1，只读 GITHUB_TOKEN）：验明受信任维护者 Issue/云端 PR，生成 `/tmp/worker_meta.json` + `/tmp/worker_prompt.md`；
  2. `run-agent`  （Job 1，仅注入单一所选模型 Key，物理剥离全部 GitHub Token 与其余未用模型 Key）：无头运行 `gemini` / `claude` / `codex` / `pi`；
  3. `verify-diff`（Job 2 全新干净 main 检出，无写 Token）：用 pristine `main` 脚本校验 allowlist、T3 红线、守卫 AST 与诚实证据包；
  4. `publish`    （Job 2 全新干净 main 检出，仅此步注入 CLOUD_BOT_TOKEN，禁用 git hooks）：提交并推送 `cloud/*` 分支、同步 scope 标签并开/更新 PR。

所有驱动选择、鉴权判定、环境隔离、推前红线与证据校验均为无副作用纯函数，单测见 `tests/test_cloud_worker.py`。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

SCRIPT_ROOT = Path(__file__).resolve().parent.parent
if str(SCRIPT_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPT_ROOT))

from scripts import cloud_dispatch as disp  # noqa: E402
from scripts import cloud_feedback_bridge as bridge  # noqa: E402
from scripts import l2_watchdog as wd  # noqa: E402
from scripts import pr_governance as gov  # noqa: E402

SUPPORTED_DRIVERS: tuple[str, ...] = ("gemini", "claude", "codex", "pi")
DEFAULT_PR_BODY_PATH = "/tmp/ava-pr-evidence/ava_pr_body.md"
ALL_MODEL_KEY_ENVS: tuple[str, ...] = (
    "GEMINI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "PI_API_KEY",
)
GITHUB_TOKEN_ENV_KEYS: tuple[str, ...] = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "CLOUD_BOT_TOKEN",
    "ACTIONS_RUNTIME_TOKEN",
)
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")
_SAFE_BASE_URL_RE = re.compile(r"^https://[A-Za-z0-9._:/-]+$")


@dataclass(frozen=True)
class AgentDriverSpec:
    driver: str
    npm_package: str
    npx_args: list[str]
    auth_env_name: str

    @property
    def argv(self) -> list[str]:
        return ["npx", "--yes", *self.npx_args]


def _validate_safe_cli_value(label: str, raw: str) -> str:
    val = (raw or "").strip()
    if val and not _SAFE_IDENT_RE.fullmatch(val):
        raise ValueError(f"非法的 {label} 参数格式：{val!r}")
    return val


def select_agent_driver(
    *,
    explicit_driver: str,
    env_presence: dict[str, bool],
    prompt_text: str,
    model: str = "",
    provider: str = "",
    include_dirs: Iterable[str] = (),
) -> AgentDriverSpec:
    """按显式指定或可用 Secret 优先级选择云端无头 Coding Agent CLI 驱动。"""
    has_gemini = bool(env_presence.get("GEMINI_API_KEY"))
    has_anthropic = bool(env_presence.get("ANTHROPIC_API_KEY"))
    has_openai = bool(env_presence.get("OPENAI_API_KEY"))
    has_openrouter = bool(env_presence.get("OPENROUTER_API_KEY"))
    has_pi_any = bool(env_presence.get("PI_API_KEY")) or has_openrouter or has_openai or has_anthropic or has_gemini

    want = (explicit_driver or "").strip().lower()
    if want in ("", "auto"):
        if has_gemini:
            chosen = "gemini"
        elif has_anthropic:
            chosen = "claude"
        elif has_openai:
            chosen = "codex"
        elif has_pi_any:
            chosen = "pi"
        else:
            raise ValueError(
                "未检测到可用模型 API Key Secret（请至少配置 GEMINI_API_KEY / ANTHROPIC_API_KEY / "
                "OPENAI_API_KEY / OPENROUTER_API_KEY 之一）"
            )
    else:
        if want not in SUPPORTED_DRIVERS:
            raise ValueError(f"不支持的云端驱动 {want!r}，可选：{', '.join(SUPPORTED_DRIVERS)}")
        chosen = want

    clean_model = _validate_safe_cli_value("model", model)
    clean_provider = _validate_safe_cli_value("provider", provider)
    clean_include_dirs = [_validate_safe_cli_value("include_dir", d) for d in include_dirs if (d or "").strip()]

    if chosen == "gemini":
        if not has_gemini:
            raise ValueError("驱动 gemini 需要配置 GitHub Secret `GEMINI_API_KEY`")
        npx_args = ["@google/gemini-cli", "--yolo", "--skip-trust", "--output-format", "stream-json"]
        for inc in clean_include_dirs:
            npx_args.extend(["--include-directories", inc])
        npx_args.extend(["-p", prompt_text])
        if clean_model:
            npx_args.extend(["--model", clean_model])
        return AgentDriverSpec(driver="gemini", npm_package="@google/gemini-cli", npx_args=npx_args, auth_env_name="GEMINI_API_KEY")

    if chosen == "claude":
        if not has_anthropic:
            raise ValueError("驱动 claude 需要配置 GitHub Secret `ANTHROPIC_API_KEY`")
        npx_args = ["@anthropic-ai/claude-code", "-p", prompt_text, "--dangerously-skip-permissions", "--bare"]
        if clean_model:
            npx_args.extend(["--model", clean_model])
        return AgentDriverSpec(driver="claude", npm_package="@anthropic-ai/claude-code", npx_args=npx_args, auth_env_name="ANTHROPIC_API_KEY")

    if chosen == "codex":
        if not has_openai:
            raise ValueError("驱动 codex 需要配置 GitHub Secret `OPENAI_API_KEY`")
        npx_args = ["@openai/codex", "exec", "--full-auto", prompt_text]
        if clean_model:
            npx_args.extend(["-m", clean_model])
        return AgentDriverSpec(driver="codex", npm_package="@openai/codex", npx_args=npx_args, auth_env_name="OPENAI_API_KEY")

    if not has_pi_any:
        raise ValueError("驱动 pi 需要至少配置 PI_API_KEY / OPENROUTER_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY / GEMINI_API_KEY 之一")
    npx_args = ["@mariozechner/pi-coding-agent", "-p", "--approve", "--no-session", "--no-extensions", "--no-mcp"]
    if clean_provider:
        npx_args.extend(["--provider", clean_provider])
    if clean_model:
        npx_args.extend(["--model", clean_model])
    npx_args.append(prompt_text)
    auth_name = (
        "PI_API_KEY"
        if env_presence.get("PI_API_KEY")
        else "OPENROUTER_API_KEY"
        if has_openrouter
        else "OPENAI_API_KEY"
        if has_openai
        else "ANTHROPIC_API_KEY"
        if has_anthropic
        else "GEMINI_API_KEY"
    )
    return AgentDriverSpec(driver="pi", npm_package="@mariozechner/pi-coding-agent", npx_args=npx_args, auth_env_name=auth_name)


def sanitize_agent_subprocess_env(
    base_env: dict[str, str],
    *,
    allowed_auth_env: str | None = None,
) -> dict[str, str]:
    """剥离全部 GitHub 写 Token 及未被选中驱动的其余模型 API Key，落实最小凭据暴露。"""
    drop = set(GITHUB_TOKEN_ENV_KEYS)
    if allowed_auth_env is not None:
        drop.update(k for k in ALL_MODEL_KEY_ENVS if k != allowed_auth_env)
    return {k: v for k, v in base_env.items() if k not in drop}


def validate_trusted_issue(issue: dict) -> tuple[bool, str]:
    """公仓零信任守卫：仅允许仓库维护者本人创建的开放 Issue 触发云端开发。"""
    if not isinstance(issue, dict):
        return (False, "invalid_issue_payload")
    if str(issue.get("state") or "").lower() != "open":
        return (False, "issue_not_open")
    if "pull_request" in issue:
        return (False, "target_is_pr_not_issue")
    user = issue.get("user") if isinstance(issue.get("user"), dict) else {}
    login = str(user.get("login") or "").strip().lower()
    if login not in gov.LOCAL_MAINTAINERS:
        return (False, f"untrusted_issue_author:{login or 'unknown'}")
    return (True, "ok")


def build_cloud_branch_name(issue_number: int, title: str) -> str:
    slug = disp.slugify_branch_suffix(title)
    return f"cloud/issue-{issue_number}-{slug}"


def is_safe_cloud_push_branch(branch: str) -> bool:
    """严禁云端 Worker 推送到 main / master 或 local/* 维护者特权分支。"""
    b = (branch or "").strip()
    low = b.lower()
    if not b or low in ("main", "master") or low.startswith("local/"):
        return False
    return "/" in b or low.startswith("cloud-")


def build_develop_prompt(
    *,
    repo: str,
    issue_number: int,
    issue_title: str,
    spec: dict[str, object],
    pr_body_out_path: str = DEFAULT_PR_BODY_PATH,
) -> str:
    goal = str(spec.get("goal") or issue_title).strip()
    allowlist = [str(p) for p in (spec.get("allowlist") or []) if str(p).strip()]
    out_of_scope = [str(x) for x in (spec.get("out_of_scope") or []) if str(x).strip()]
    verify_cmds = [str(x) for x in (spec.get("verification_cmds") or []) if str(x).strip()]
    effective_tier = str(spec.get("effective_tier") or "T1")
    extra_notes = str(spec.get("extra_notes") or "").strip()

    allow_block = "\n".join(f"- `{p}`" for p in allowlist)
    oos_block = "\n".join(
        f"- {item}"
        for item in (
            out_of_scope
            + [
                "Do NOT touch T3 forbidden files (`pipeline/approvals.py`, `pipeline/qc.py`, auth/bash/secret guards, `.github/**`, `pyproject.toml`, `uv.lock`, `desktop/package*.json`, `scripts/pr_governance.py`, `scripts/cloud_*.py`, etc.).",
                "Do NOT relax any existing static/arch/repo guard or line-count ratchet.",
                "Do NOT touch deliberate design items in `docs/dev/issues/README.md` §三 (N1/N4/N6/N22/N11/D26).",
            ]
        )
    )
    verify_block = "\n".join(f"- `{cmd}`" for cmd in verify_cmds)
    extra_block = f"\nAdditional context:\n{extra_notes}\n" if extra_notes else ""

    return f"""You are running inside an isolated GitHub Actions sandbox for `{repo}` (Issue #{issue_number}: {issue_title}).
First read `AGENTS.md` and `docs/dev/STITCH-CONTEXT.md`. Stay tightly scoped: read only the target/reference files mentioned below and the allowlist files; avoid broad repo scans.

## Task Goal
{goal}
{extra_block}
## Strict Allowlist (ONLY create or modify files listed below)
{allow_block}

## Strict Out of Scope
{oos_block}

## Mandatory Verification & Mutation Self-Check
1. Run all verification commands below and confirm 100% pass:
{verify_block}
2. Perform ONE real mutation self-check: temporarily break one branch/condition of the tested logic, run the test to verify it turns RED, immediately revert the temporary mutation, and re-run to confirm GREEN.
3. Do NOT mock ffmpeg or ML models.
4. Do NOT run `git commit`, `git push`, or `gh pr create` — a separate clean publish job verifies and publishes your diff.

## Mandatory Pull Request Evidence File
Write a complete, truthful PR description to `{pr_body_out_path}` (OUTSIDE the git repo) using ALL FIVE exact `##` headings below (no placeholders like `<...>`, no `TODO`/`TBD`, no bare `N/A` outside Section 4):

```markdown
## 1. Source & Scope
- Issue / Goal: Closes #{issue_number} — <one-line summary>
- Out of Scope: <untouched modules & T3 boundaries>

## 2. Risk Tier
- Risk Tier: {effective_tier}
- Boundary self-check: Confirmed no T3/security/CI/locks touched, no guard relaxations, no deliberate-design items altered.

## 3. Verification & Mutation Evidence
- Commands & results: <exact commands and pass counts>
- Mutation self-check: Mutated `<file:line>` -> `<test name>` turned RED (`<short error>`), then reverted and verified GREEN.

## 4. Wiring & Callers
- <declaration -> consumer / callers checked, or N/A if pure test addition>

## 5. Rollback Plan
- Single-commit `git revert <sha>`; no state/schema/cache side effects.
```
"""


def build_fix_prompt(
    *,
    repo: str,
    pr_number: int,
    head_ref: str,
    round_num: int,
    repair_brief: str,
    allowlist: list[str],
    pr_body_out_path: str = DEFAULT_PR_BODY_PATH,
) -> str:
    allow_note = (
        "Strict task allowlist (ONLY modify files in this allowlist):\n"
        + "\n".join(f"- `{p}`" for p in allowlist)
        if allowlist
        else "Keep fixes minimal and strictly within cloud PR limits (<= 8 files, <= 350 lines)."
    )
    return f"""You are running inside an isolated GitHub Actions sandbox for `{repo}`, fixing PR #{pr_number} on branch `{head_ref}` (auto-fix round {round_num}/{bridge.MAX_AUTO_FIX_ROUNDS}).
First read `AGENTS.md` and `docs/dev/STITCH-CONTEXT.md`.

## Scope Reminder
{allow_note}
- NEVER touch T3 forbidden files, NEVER relax any existing guard/assertion/ratchet, and NEVER touch deliberate design items (N1/N4/N6/N22/N11/D26).
- Do NOT run `git commit` or `git push` — a separate clean publish job verifies and pushes your diff.

## Trusted CI & Code Review Feedback to Fix (Address EVERY item, including Low-severity Sourcery comments)
{repair_brief}

## Verification & PR Description Update
1. After fixing all items, run the relevant test/typecheck/build suite (`cd desktop && npm run typecheck && npm run test && npm run build` and/or `uv run pytest -q ...`) until 100% GREEN.
2. If `pr-governance / policy-and-evidence` reported missing/incomplete PR description sections, write the corrected full 5-section PR description to `{pr_body_out_path}`.
"""


def resolve_candidate_pr_body(file_body: str, fallback_body: str) -> str:
    """证据文件非空时优先采用新正文，否则回退既有 PR 正文（避免 fix 模式的空占位文件清空原正文）。"""
    clean_file = (file_body or "").strip()
    if clean_file:
        return clean_file
    return (fallback_body or "").strip()


def normalize_pr_body(
    *,
    candidate_body: str,
    issue_number: int | None,
) -> str:
    """诚实保留代理撰写的 PR 证据正文（不伪造未执行的验证/变异声明），仅补充缺失的 Closes #N 关联。"""
    clean = (candidate_body or "").strip()
    if not clean:
        return ""
    if issue_number and f"#{issue_number}" not in clean:
        clean = clean + f"\n\nCloses #{issue_number}\n"
    return clean


def evaluate_pre_push_diff(
    *,
    changed_files: Iterable[str],
    additions: int,
    deletions: int,
    unified_diff: str,
    pr_body: str,
    head_ref: str,
    labels: Iterable[str],
    allowlist: Iterable[str],
    enforce_allowlist: bool = True,
    base_guard_files: dict[str, str] | None = None,
    head_guard_files: dict[str, str] | None = None,
) -> tuple[bool, list[str], dict[str, object]]:
    """推前确定性门禁：在接触 CLOUD_BOT_TOKEN 前用 `pr_governance.py` + 非空白名单拦截越权变更。"""
    files = sorted({gov._norm(p) for p in changed_files if gov._norm(p)} | gov.extract_paths_from_diff(unified_diff))
    errors: list[str] = []

    if not is_safe_cloud_push_branch(head_ref):
        errors.append(f"禁止云端 Worker 推送受保护或特权分支：{head_ref!r}")

    if not files:
        errors.append("工作区无任何代码变更（空 diff），中止推送")
        return (False, errors, {"ok": False, "errors": errors, "changed_files": []})

    norm_allow = {gov._norm(p) for p in allowlist if gov._norm(p)}
    if enforce_allowlist:
        if not norm_allow:
            errors.append("缺少任务允许文件白名单（fail-closed，禁止无白名单推送）")
        else:
            outside = sorted(f for f in files if f not in norm_allow)
            if outside:
                errors.append("云端改动超出任务允许白名单：" + ", ".join(outside))

    policy = gov.evaluate_pr_policy(
        changed_files=files,
        additions=additions,
        deletions=deletions,
        unified_diff=unified_diff,
        pr_body=pr_body,
        author="ava-cloud-worker[bot]",
        head_ref=head_ref,
        labels=list(labels) + ["cloud-agent"],
        review_rounds=0,
        is_draft=False,
        base_guard_files=base_guard_files,
        head_guard_files=head_guard_files,
    )
    errors.extend(policy.errors)
    return (len(errors) == 0, errors, policy.to_dict())


def _safe_git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
        env=_safe_git_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])} exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:800]}")
    return proc


def _run_gh(args: list[str], *, input_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["gh", *args],
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])} exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:800]}")
    return proc


def _cmd_prepare(args: argparse.Namespace) -> int:
    repo = args.repo
    mode = args.mode

    if mode == "develop":
        if not args.issue_number:
            raise SystemExit("ERROR: mode=develop requires --issue-number")
        issue = json.loads(_run_gh(["api", f"repos/{repo}/issues/{args.issue_number}"]).stdout or "{}")
        ok_issue, reason = validate_trusted_issue(issue)
        if not ok_issue:
            print(f"ERROR: untrusted/invalid issue #{args.issue_number}: {reason}", file=sys.stderr)
            return 2

        title = str(issue.get("title") or f"cloud task #{args.issue_number}").strip()
        body = str(issue.get("body") or "")
        spec = disp.parse_task_spec_marker(body)
        if not spec:
            print(f"ERROR: issue #{args.issue_number} missing trusted ava-cloud-task-spec marker", file=sys.stderr)
            return 2
        pf = disp.preflight_dispatch(
            goal=str(spec.get("goal") or title),
            allowlist=spec.get("allowlist") or [],  # type: ignore[arg-type]
            out_of_scope=spec.get("out_of_scope") or [],  # type: ignore[arg-type]
            allow_t2=bool(spec.get("allow_t2")),
            refactor=bool(spec.get("refactor")),
            cross_stack=bool(spec.get("cross_stack")),
        )
        if not pf.ok:
            print("ERROR: issue spec failed cloud preflight:\n" + "\n".join(pf.errors), file=sys.stderr)
            return 2

        branch = build_cloud_branch_name(args.issue_number, title)
        prompt = build_develop_prompt(
            repo=repo,
            issue_number=args.issue_number,
            issue_title=title,
            spec=spec,
            pr_body_out_path=args.pr_body_out,
        )
        labels = ["cloud-agent", f"risk:{pf.effective_tier}"]
        if spec.get("allow_t2") and pf.effective_tier == "T2":
            labels.append("stitch-approved")
        if spec.get("refactor"):
            labels.append("scope:refactor")
        if spec.get("cross_stack"):
            labels.append("scope:cross-stack")
        meta = {
            "mode": "develop",
            "repo": repo,
            "issue_number": args.issue_number,
            "pr_number": None,
            "title": title,
            "branch": branch,
            "base_ref": "main",
            "spec": spec,
            "labels": labels,
            "round": 0,
        }
    elif mode in ("fix", "sync-main"):
        if not args.pr_number:
            raise SystemExit(f"ERROR: mode={mode} requires --pr-number")
        pr = json.loads(_run_gh(["api", f"repos/{repo}/pulls/{args.pr_number}"]).stdout or "{}")
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        head_sha = str(head.get("sha") or "")
        head_ref = str(head.get("ref") or "")
        if not wd.filter_target_prs([pr], head_sha=head_sha, repo=repo):
            print(f"ERROR: PR #{args.pr_number} is not open/non-draft/same-repo", file=sys.stderr)
            return 2
        if not is_safe_cloud_push_branch(head_ref):
            print(f"ERROR: refusing to operate on protected/local branch {head_ref!r}", file=sys.stderr)
            return 2

        pr_labels = [str(lb.get("name") or "") for lb in (pr.get("labels") or []) if isinstance(lb, dict)]
        user_login = str(((pr.get("user") or {}).get("login") or ""))
        if not gov.is_cloud_agent_pr(user_login, head_ref, pr_labels):
            print(f"ERROR: PR #{args.pr_number} is a local maintainer PR, refusing cloud worker edit", file=sys.stderr)
            return 2

        allowlist: list[str] = []
        linked_issues = bridge.extract_linked_issue_numbers(str(pr.get("body") or ""))
        issue_num = linked_issues[0] if linked_issues else None
        spec: dict[str, object] = {}
        if issue_num:
            iproc = _run_gh(["api", f"repos/{repo}/issues/{issue_num}"], check=False)
            if iproc.returncode == 0 and iproc.stdout.strip():
                iobj = json.loads(iproc.stdout)
                ok_i, _ = validate_trusted_issue(iobj)
                if ok_i:
                    parsed_spec = disp.parse_task_spec_marker(str(iobj.get("body") or ""))
                    if parsed_spec:
                        spec = parsed_spec
                        allowlist = [str(p) for p in (parsed_spec.get("allowlist") or []) if str(p).strip()]

        prompt = ""
        if mode == "fix":
            gql = bridge._fetch_pr_graphql(repo, args.pr_number)
            runs_raw = json.loads(_run_gh(["api", f"repos/{repo}/commits/{head_sha}/check-runs", "--paginate", "--slurp"]).stdout or "[]")
            check_runs = wd.flatten_paginated_check_runs(runs_raw)
            _, failed_checks, _ = bridge.evaluate_checks_settle_state(check_runs)
            comments_raw = json.loads(_run_gh(["api", f"repos/{repo}/issues/{args.pr_number}/comments", "--paginate", "--slurp"]).stdout or "[]")
            pr_comments = wd.flatten_paginated_list(comments_raw)
            gov_comment = bridge.extract_governance_comment_text(pr_comments)
            job_logs = bridge._fetch_failed_job_logs(repo, failed_checks)
            # 仅向 LLM 转发受信任审查者（Sourcery / CodeRabbit / 维护者）的意见，防公仓路人评论提示注入
            unresolved = bridge.extract_unresolved_threads(
                ((gql.get("reviewThreads") or {}).get("nodes") or []),
                trusted_authors_only=True,
            )
            blocking_revs = bridge.extract_blocking_reviews(
                ((gql.get("latestReviews") or {}).get("nodes") or []),
                trusted_authors_only=True,
            )
            repair_brief = bridge.build_repair_message(
                pr_number=args.pr_number,
                head_sha=head_sha,
                round_num=args.round or 1,
                max_rounds=bridge.MAX_AUTO_FIX_ROUNDS,
                failed_checks=failed_checks,
                governance_comment=gov_comment,
                job_log_excerpts=job_logs,
                unresolved_threads=unresolved,
                blocking_reviews=blocking_revs,
            )
            prompt = build_fix_prompt(
                repo=repo,
                pr_number=args.pr_number,
                head_ref=head_ref,
                round_num=args.round or 1,
                repair_brief=repair_brief,
                allowlist=allowlist,
                pr_body_out_path=args.pr_body_out,
            )

        meta = {
            "mode": mode,
            "repo": repo,
            "issue_number": issue_num,
            "pr_number": args.pr_number,
            "title": str(pr.get("title") or f"PR #{args.pr_number}"),
            "branch": head_ref,
            "base_ref": str(base.get("ref") or "main"),
            "head_sha": head_sha,
            "pr_body": str(pr.get("body") or ""),
            "spec": spec,
            "labels": pr_labels,
            "round": args.round or 1,
        }
    else:
        raise SystemExit(f"ERROR: unsupported mode {mode!r}")

    Path(args.pr_body_out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.meta_out).write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    Path(args.prompt_out).write_text(prompt, encoding="utf-8")
    print(json.dumps({"ok": True, "mode": mode, "branch": meta["branch"], "pr_number": meta["pr_number"], "issue_number": meta["issue_number"]}, ensure_ascii=False))
    return 0


def _cmd_run_agent(args: argparse.Namespace) -> int:
    prompt_text = Path(args.prompt_file).read_text(encoding="utf-8").strip()
    if not prompt_text:
        print("ERROR: prompt file is empty", file=sys.stderr)
        return 2

    pr_body_dir_path = Path(args.pr_body_out).resolve().parent
    pr_body_dir_path.mkdir(parents=True, exist_ok=True)
    raw_env = dict(os.environ)
    presence = {k: bool(raw_env.get(k, "").strip()) for k in ALL_MODEL_KEY_ENVS}
    try:
        spec = select_agent_driver(
            explicit_driver=args.driver or raw_env.get("CLOUD_AGENT_DRIVER", ""),
            env_presence=presence,
            prompt_text=prompt_text,
            model=args.model or raw_env.get("CLOUD_AGENT_MODEL", ""),
            provider=args.provider or raw_env.get("CLOUD_AGENT_PROVIDER", ""),
            include_dirs=[str(pr_body_dir_path)],
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    clean_env = sanitize_agent_subprocess_env(raw_env, allowed_auth_env=spec.auth_env_name)
    if spec.driver == "gemini":
        clean_env["GEMINI_CLI_TRUST_WORKSPACE"] = "true"
    base_url = (args.base_url or raw_env.get("CLOUD_AGENT_BASE_URL", "")).strip()
    if base_url:
        if not _SAFE_BASE_URL_RE.fullmatch(base_url):
            print(f"ERROR: invalid CLOUD_AGENT_BASE_URL: {base_url!r}", file=sys.stderr)
            return 2
        if spec.driver == "claude":
            clean_env["ANTHROPIC_BASE_URL"] = base_url
        elif spec.driver in ("codex", "pi"):
            clean_env["OPENAI_BASE_URL"] = base_url

    print(f"Running cloud agent driver={spec.driver} package={spec.npm_package} auth={spec.auth_env_name}")
    proc = subprocess.run(
        ["npx", "--yes", *spec.npx_args],
        env=clean_env,
        cwd=Path.cwd(),
        stdin=subprocess.DEVNULL,
    )
    return int(proc.returncode)


def _cmd_export_patch(args: argparse.Namespace) -> int:
    """在 Job 1 末尾仅导出纯文本 diff patch（丢弃工作区 .git 状态与一切潜在钩子修改）。"""
    meta = json.loads(Path(args.meta_file).read_text(encoding="utf-8"))
    base_ref = str(meta.get("base_ref") or "main")
    compare_ref = f"origin/{base_ref}" if meta.get("mode") == "develop" else f"origin/{meta['branch']}"
    _run_git(["add", "-N", "."])
    patch = _run_git(["-c", "core.quotepath=false", "diff", "--binary", compare_ref]).stdout
    Path(args.patch_out).write_text(patch, encoding="utf-8")
    print(f"Exported patch ({len(patch)} bytes) against {compare_ref}")
    return 0


def _cmd_verify_diff(args: argparse.Namespace) -> int:
    meta = json.loads(Path(args.meta_file).read_text(encoding="utf-8"))
    base_ref = str(meta.get("base_ref") or "main")
    branch = str(meta.get("branch") or "")
    mode = str(meta.get("mode") or "develop")
    spec = meta.get("spec") if isinstance(meta.get("spec"), dict) else {}

    _run_git(["add", "-N", "."])
    changed = [
        ln.strip()
        for ln in _run_git(["-c", "core.quotepath=false", "diff", "--no-renames", "--name-only", f"origin/{base_ref}"]).stdout.splitlines()
        if ln.strip()
    ]
    unified_diff = _run_git(["-c", "core.quotepath=false", "diff", f"origin/{base_ref}"]).stdout
    numstat = _run_git(["-c", "core.quotepath=false", "diff", "--numstat", f"origin/{base_ref}"]).stdout
    add = dele = 0
    for ln in numstat.splitlines():
        parts = ln.split("\t")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            add += int(parts[0])
            dele += int(parts[1])

    pr_body_path = Path(args.pr_body_file)
    file_body = pr_body_path.read_text(encoding="utf-8") if pr_body_path.is_file() else ""
    candidate_body = resolve_candidate_pr_body(file_body, str(meta.get("pr_body") or ""))
    final_body = normalize_pr_body(candidate_body=candidate_body, issue_number=meta.get("issue_number"))
    pr_body_path.write_text(final_body, encoding="utf-8")

    merge_base = _run_git(["merge-base", f"origin/{base_ref}", "HEAD"]).stdout.strip()
    base_guards, head_guards = gov._load_guard_snapshots(changed, base_ref=merge_base, repo_root=Path.cwd())

    allowlist = [str(p) for p in (spec.get("allowlist") or []) if str(p).strip()]
    enforce_allow = (mode == "develop") or bool(allowlist)
    ok, errors, policy = evaluate_pre_push_diff(
        changed_files=changed,
        additions=add,
        deletions=dele,
        unified_diff=unified_diff,
        pr_body=final_body,
        head_ref=branch,
        labels=meta.get("labels") or [],
        allowlist=allowlist,
        enforce_allowlist=enforce_allow,
        base_guard_files=base_guards,
        head_guard_files=head_guards,
    )
    print(json.dumps({"ok": ok, "changed_files": changed, "additions": add, "deletions": dele, "errors": errors, "policy": policy}, ensure_ascii=False, indent=2))
    if not ok:
        print("PRE-PUSH GOVERNANCE BLOCKED:\n" + "\n".join(f"  - {e}" for e in errors), file=sys.stderr)
        return 1
    return 0


def _ensure_and_apply_labels(repo: str, pr_num: int, labels: Iterable[str]) -> None:
    colors = {
        "cloud-agent": "0052cc",
        "risk:T0": "0e8a16",
        "risk:T1": "fbca04",
        "risk:T2": "d93f0b",
        "stitch-approved": "1d76db",
        "scope:refactor": "c5def5",
        "scope:cross-stack": "bfd4f2",
    }
    clean = sorted({str(lb).strip() for lb in labels if str(lb).strip()})
    for lb in clean:
        _run_gh(["label", "create", lb, "--repo", repo, "--color", colors.get(lb, "ededed"), "--force"])
    if clean:
        args = ["pr", "edit", str(pr_num), "--repo", repo]
        for lb in clean:
            args.extend(["--add-label", lb])
        _run_gh(args)


def _cmd_publish(args: argparse.Namespace) -> int:
    meta = json.loads(Path(args.meta_file).read_text(encoding="utf-8"))
    repo = str(meta["repo"])
    mode = str(meta["mode"])
    branch = str(meta["branch"])
    if not is_safe_cloud_push_branch(branch):
        print(f"ERROR: refusing to push unsafe branch {branch!r}", file=sys.stderr)
        return 2

    status = _run_git(["status", "--porcelain"]).stdout.strip()
    compare_ref = f"origin/{meta.get('base_ref') or 'main'}" if mode == "develop" else f"origin/{branch}"
    ahead_proc = _run_git(["rev-list", "--count", f"{compare_ref}..HEAD"], check=False)
    ahead = int(ahead_proc.stdout.strip()) if ahead_proc.returncode == 0 and ahead_proc.stdout.strip().isdigit() else 0
    if not status and ahead == 0 and mode != "sync-main":
        print("No file changes or new commits to publish; skipping push.")
        return 0

    _run_git(["config", "user.name", "ava-cloud-worker[bot]"])
    _run_git(["config", "user.email", "ava-cloud-worker[bot]@users.noreply.github.com"])

    if status:
        _run_git(["add", "-A"])
        if mode == "develop":
            commit_msg = f"{meta.get('title', 'cloud: implement task')}\n\nCloses #{meta['issue_number']}"
        else:
            commit_msg = f"fix: address CI & code review feedback (round {meta.get('round', 1)})"
        _run_git(["commit", "-m", commit_msg])

    _run_git(["push", "-u", "origin", branch])

    pr_body_path = Path(args.pr_body_file)
    pr_body = pr_body_path.read_text(encoding="utf-8") if pr_body_path.is_file() else ""
    meta_labels = [str(x) for x in (meta.get("labels") or []) if str(x).strip()] or ["cloud-agent"]

    if mode == "develop":
        existing = json.loads(
            _run_gh(["api", f"repos/{repo}/pulls?state=open&head={repo.split('/')[0]}:{branch}"]).stdout or "[]"
        )
        if existing and isinstance(existing, list):
            pr_num = int(existing[0]["number"])
            pr_url = str(existing[0].get("html_url") or "")
            if pr_body:
                _run_gh(
                    ["api", "-X", "PATCH", f"repos/{repo}/pulls/{pr_num}", "--input", "-"],
                    input_text=json.dumps({"body": pr_body}, ensure_ascii=False),
                )
        else:
            created = json.loads(
                _run_gh(
                    ["api", "-X", "POST", f"repos/{repo}/pulls", "--input", "-"],
                    input_text=json.dumps(
                        {
                            "title": str(meta.get("title") or f"cloud: issue #{meta['issue_number']}"),
                            "head": branch,
                            "base": str(meta.get("base_ref") or "main"),
                            "body": pr_body,
                            "draft": False,
                        },
                        ensure_ascii=False,
                    ),
                ).stdout or "{}"
            )
            pr_num = int(created["number"])
            pr_url = str(created.get("html_url") or "")

        _ensure_and_apply_labels(repo, pr_num, meta_labels)
        if meta.get("issue_number"):
            _run_gh(
                ["api", "-X", "POST", f"repos/{repo}/issues/{meta['issue_number']}/comments", "--input", "-"],
                input_text=json.dumps({"body": f"🤖 云端 Worker 已完成开发、自测与推前治理核验，已开 PR：{pr_url}"}, ensure_ascii=False),
            )
        print(json.dumps({"ok": True, "mode": mode, "pr_number": pr_num, "pr_url": pr_url}, ensure_ascii=False))
    elif mode == "fix":
        pr_num = int(meta["pr_number"])
        if pr_body and pr_body.strip() != str(meta.get("pr_body") or "").strip():
            _run_gh(
                ["api", "-X", "PATCH", f"repos/{repo}/pulls/{pr_num}", "--input", "-"],
                input_text=json.dumps({"body": pr_body}, ensure_ascii=False),
            )
        head_short = _run_git(["rev-parse", "--short", "HEAD"]).stdout.strip()
        _run_gh(
            ["api", "-X", "POST", f"repos/{repo}/issues/{pr_num}/comments", "--input", "-"],
            input_text=json.dumps(
                {"body": f"🤖 云端 Worker 已完成第 {meta.get('round', 1)} 轮自动返修并推送提交 `{head_short}`，等待 CI 与 Sourcery 复审。"},
                ensure_ascii=False,
            ),
        )
        print(json.dumps({"ok": True, "mode": mode, "pr_number": pr_num, "commit": head_short}, ensure_ascii=False))
    else:
        print(json.dumps({"ok": True, "mode": mode, "branch": branch}, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="AVA GitHub Actions 云端开发 Worker 驱动")
    sub = p.add_subparsers(dest="cmd", required=True)

    prp = sub.add_parser("prepare", help="校验 Issue/PR 授权并生成工作区元信息与 Prompt")
    prp.add_argument("--repo", required=True)
    prp.add_argument("--mode", choices=("develop", "fix", "sync-main"), required=True)
    prp.add_argument("--issue-number", type=int, default=0)
    prp.add_argument("--pr-number", type=int, default=0)
    prp.add_argument("--round", type=int, default=0)
    prp.add_argument("--meta-out", default="/tmp/worker_meta.json")
    prp.add_argument("--prompt-out", default="/tmp/worker_prompt.md")
    prp.add_argument("--pr-body-out", default=DEFAULT_PR_BODY_PATH)
    prp.set_defaults(func=_cmd_prepare)

    ra = sub.add_parser("run-agent", help="以最小凭据隔离环境运行无头 Coding Agent CLI")
    ra.add_argument("--prompt-file", default="/tmp/worker_prompt.md")
    ra.add_argument("--pr-body-out", default=DEFAULT_PR_BODY_PATH)
    ra.add_argument("--driver", default="")
    ra.add_argument("--model", default="")
    ra.add_argument("--provider", default="")
    ra.add_argument("--base-url", default="")
    ra.set_defaults(func=_cmd_run_agent)

    ep = sub.add_parser("export-patch", help="导出纯文本 diff patch 供隔离 publish 作业消费")
    ep.add_argument("--meta-file", default="/tmp/worker_meta.json")
    ep.add_argument("--patch-out", default="/tmp/worker_changes.patch")
    ep.set_defaults(func=_cmd_export_patch)

    vd = sub.add_parser("verify-diff", help="推前执行白名单、pr_governance 红线与五段证据校验")
    vd.add_argument("--meta-file", default="/tmp/worker_meta.json")
    vd.add_argument("--pr-body-file", default=DEFAULT_PR_BODY_PATH)
    vd.set_defaults(func=_cmd_verify_diff)

    pb = sub.add_parser("publish", help="提交并推送 cloud/* 分支、开 PR 或更新 PR")
    pb.add_argument("--meta-file", default="/tmp/worker_meta.json")
    pb.add_argument("--pr-body-file", default=DEFAULT_PR_BODY_PATH)
    pb.set_defaults(func=_cmd_publish)

    args = p.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
