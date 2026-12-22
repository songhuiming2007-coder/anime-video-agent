#!/usr/bin/env python3
"""云端 PR 全自动 Squash 合入评估与执行脚本（仅放行 T0 + T1，纯标准库实现）。

供 `.github/workflows/cloud-auto-merge.yml` 从默认分支 `main` 调用：
  python3 scripts/cloud_auto_merge.py sync --repo owner/repo --head-sha <sha> [--pr 12 ...]

安全与零绕过设计：
1. 不依赖 GitHub Ruleset Admin Bypass；T2 与 T3 由 `.github/CODEOWNERS` + `require_code_owner_review: true`
   在 GitHub 平台层原生锁死，同时本脚本二次基于 PR 真实变更文件重算风险分级（不轻信标签）；
2. 必须同时满足：同仓非 Draft 开放 PR、无阻断标签、风险 ∈ {T0, T1}、全部必检 Check Run（含三端 CI + 治理门禁
   + 变异抽检 gate）为 success、Sourcery AI 已完成且未解决行内评论为 0、无生效 CHANGES_REQUESTED；
3. 若分支落后 main（BEHIND），绝不用 GITHUB_TOKEN 调 update-branch（会卡死 Actions 触发），而是派发
   `cloud-dev-worker.yml` (`mode=sync-main`，零 LLM 消耗) 同步最新 main 并以 CLOUD_BOT_TOKEN 推送以触发正常 CI 重跑；
4. 合并前二次核验 head_sha，并以 `PUT /pulls/{n}/merge` 绑定精确 `sha` 原子执行 Squash 合并。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import cloud_dispatch as disp  # noqa: E402
from scripts import cloud_feedback_bridge as bridge  # noqa: E402
from scripts import l2_watchdog as wd  # noqa: E402
from scripts import pr_governance as gov  # noqa: E402

REQUIRED_CHECKS = bridge.REQUIRED_CHECKS
L2_APP_SLUG = bridge.L2_APP_SLUG
AUTO_MERGE_OPT_IN_LABEL = "auto-merge"
AUTO_MERGE_BLOCKING_LABELS: frozenset[str] = frozenset({
    "do-not-merge",
    "wip",
    "hold",
    "needs-l2-review",
    "stitch:escalate-local",
    "human-takeover",
})
SYNC_MAIN_MARKER_RE = re.compile(
    r"<!--\s*ava-cloud-sync-main\s+sha=([0-9a-fA-F]{7,40})\s+count=(\d+)\s*-->"
)
MAX_SYNC_MAIN_NUDGES = 5
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


@dataclass
class AutoMergeDecision:
    action: str  # skip | wait | blocked | request_branch_sync | merge_squash
    reason: str
    effective_tier: str = ""
    pending_checks: list[str] = field(default_factory=list)
    failed_checks: list[str] = field(default_factory=list)
    unresolved_threads: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "reason": self.reason,
            "effective_tier": self.effective_tier,
            "pending_checks": self.pending_checks,
            "failed_checks": self.failed_checks,
            "unresolved_threads": self.unresolved_threads,
        }


def compute_effective_tier(changed_files: Iterable[str]) -> str:
    """按 PR 真实变更文件计算有效风险等级（守卫文件纯追加降为 T2，其余 T3 保持 T3）。"""
    risk_tier, buckets = gov.classify_pr_risk(changed_files)
    hard_t3 = [p for p in buckets["T3"] if not gov.is_guard_file(p)]
    guard_t3 = [p for p in buckets["T3"] if gov.is_guard_file(p)]
    if not hard_t3 and guard_t3:
        return "T2"
    return risk_tier


def parse_sync_main_state(
    comments: Iterable[dict],
    *,
    author_login: str = bridge.BRIDGE_BOT_LOGIN,
) -> dict[str, object]:
    want = author_login.strip().lower()
    comment_id: int | None = None
    last_sha = ""
    count = 0
    for c in comments:
        if not isinstance(c, dict):
            continue
        user = c.get("user") if isinstance(c.get("user"), dict) else {}
        if str(user.get("login") or "").strip().lower() != want:
            continue
        m = SYNC_MAIN_MARKER_RE.search(str(c.get("body") or ""))
        if not m:
            continue
        cid = c.get("id")
        if isinstance(cid, int) and not isinstance(cid, bool):
            comment_id = cid
        last_sha = m.group(1)
        count = max(count, int(m.group(2)))
    return {"comment_id": comment_id, "last_sha": last_sha, "count": count}


def evaluate_auto_merge(
    *,
    pr: dict,
    repo: str,
    changed_files: Iterable[str],
    check_runs: Iterable[dict],
    review_threads: Iterable[dict],
    reviews: Iterable[dict],
    merge_state_status: str,
    allowed_tiers: Iterable[str] = gov.AUTO_MERGE_ALLOWED_TIERS,
) -> AutoMergeDecision:
    """纯函数：严格判定一个 PR 是否满足全自动 Squash 合入 main 的全部前提条件。"""
    if not isinstance(pr, dict):
        return AutoMergeDecision(action="skip", reason="invalid_pr")
    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    head_sha = str(head.get("sha") or "")
    if not wd.filter_target_prs([pr], head_sha=head_sha, repo=repo):
        return AutoMergeDecision(action="skip", reason="not_open_nondraft_same_repo")

    if str(base.get("ref") or "").strip() != "main":
        return AutoMergeDecision(action="skip", reason="base_not_main")

    user = pr.get("user") if isinstance(pr.get("user"), dict) else {}
    author = str(user.get("login") or "")
    head_ref = str(head.get("ref") or "")
    labels = [
        str(lb.get("name") or "")
        for lb in (pr.get("labels") or [])
        if isinstance(lb, dict) and str(lb.get("name") or "").strip()
    ]
    label_set = {lb.lower() for lb in labels}

    is_cloud = gov.is_cloud_agent_pr(author, head_ref, labels)
    if not is_cloud and AUTO_MERGE_OPT_IN_LABEL not in label_set:
        return AutoMergeDecision(action="skip", reason="local_pr_opt_in_required")

    blocked_labels = sorted(label_set & AUTO_MERGE_BLOCKING_LABELS)
    if blocked_labels:
        return AutoMergeDecision(action="blocked", reason=f"blocking_label:{','.join(blocked_labels)}")

    files = sorted({gov._norm(p) for p in changed_files if gov._norm(p)})
    if not files:
        return AutoMergeDecision(action="blocked", reason="no_changed_files")

    effective_tier = compute_effective_tier(files)
    if effective_tier not in set(allowed_tiers):
        return AutoMergeDecision(
            action="blocked",
            reason=f"tier_requires_human_approval:{effective_tier}",
            effective_tier=effective_tier,
        )

    by_name, by_app = bridge.latest_check_runs_by_name(check_runs)
    pending: list[str] = []
    failed: list[str] = []

    for req_name in REQUIRED_CHECKS:
        run = by_name.get(req_name)
        if run is None:
            pending.append(f"{req_name} (not_started)")
            continue
        status = str(run.get("status") or "").strip().lower()
        conclusion = str(run.get("conclusion") or "").strip().lower()
        if status != "completed":
            pending.append(f"{req_name} ({status or 'pending'})")
        elif conclusion != "success":
            failed.append(f"{req_name}:{conclusion or 'unknown'}")

    l2_run = by_app.get(L2_APP_SLUG)
    if l2_run is None:
        pending.append(f"{L2_APP_SLUG} (not_started)")
    else:
        l2_status = str(l2_run.get("status") or "").strip().lower()
        l2_concl = str(l2_run.get("conclusion") or "").strip().lower()
        if l2_status != "completed":
            pending.append(f"{L2_APP_SLUG} ({l2_status or 'pending'})")
        elif l2_concl != "success":
            failed.append(f"{L2_APP_SLUG}:{l2_concl or 'unknown'}")

    if failed:
        return AutoMergeDecision(
            action="blocked",
            reason=f"failed_checks:{','.join(failed)}",
            effective_tier=effective_tier,
            failed_checks=failed,
        )
    if pending:
        return AutoMergeDecision(
            action="wait",
            reason=f"pending_checks:{','.join(pending)}",
            effective_tier=effective_tier,
            pending_checks=pending,
        )

    unresolved = bridge.extract_unresolved_threads(review_threads)
    if unresolved:
        return AutoMergeDecision(
            action="blocked",
            reason=f"unresolved_review_threads:{len(unresolved)}",
            effective_tier=effective_tier,
            unresolved_threads=len(unresolved),
        )

    blocking_revs = bridge.extract_blocking_reviews(reviews)
    if blocking_revs:
        return AutoMergeDecision(
            action="blocked",
            reason=f"changes_requested_active:{','.join(r['author'] for r in blocking_revs)}",
            effective_tier=effective_tier,
        )

    ms = (merge_state_status or "").strip().upper()
    if ms == "BEHIND":
        return AutoMergeDecision(
            action="request_branch_sync",
            reason="branch_behind_main",
            effective_tier=effective_tier,
        )
    if ms == "DIRTY":
        return AutoMergeDecision(
            action="blocked",
            reason="merge_conflict",
            effective_tier=effective_tier,
        )
    if ms in ("UNKNOWN", ""):
        return AutoMergeDecision(
            action="wait",
            reason="mergeability_computing",
            effective_tier=effective_tier,
        )
    if ms not in ("CLEAN", "HAS_HOOKS"):
        return AutoMergeDecision(
            action="blocked",
            reason=f"github_merge_state:{ms}",
            effective_tier=effective_tier,
        )

    return AutoMergeDecision(
        action="merge_squash",
        reason="all_gates_green_and_zero_unresolved_threads",
        effective_tier=effective_tier,
    )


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


def _fetch_pr_merge_gql(
    repo: str,
    pr_number: int,
    *,
    max_unknown_retries: int = 3,
    retry_delay_seconds: float = 3.0,
) -> dict:
    """拉取 PR GraphQL 状态；遇 GitHub 惰性重算 mergeStateStatus=UNKNOWN 时做有限退避重试。"""
    gql = bridge._fetch_pr_graphql(repo, pr_number)
    for _ in range(max(0, max_unknown_retries)):
        ms = str(gql.get("mergeStateStatus") or "").strip().upper()
        if ms not in ("UNKNOWN", ""):
            break
        if retry_delay_seconds > 0:
            time.sleep(retry_delay_seconds)
        gql = bridge._fetch_pr_graphql(repo, pr_number)
    return gql


def _fetch_changed_files(repo: str, pr_number: int) -> list[str]:
    proc = _run_gh(["api", f"repos/{repo}/pulls/{pr_number}/files", "--paginate", "--slurp"])
    rows = wd.flatten_paginated_list(json.loads(proc.stdout or "[]"))
    out: set[str] = set()
    for row in rows:
        fname = str(row.get("filename") or "").strip()
        prev = str(row.get("previous_filename") or "").strip()
        if fname:
            out.add(gov._norm(fname))
        if prev:
            out.add(gov._norm(prev))
    return sorted(out)


def _request_worker_branch_sync(repo: str, pr: dict, *, head_sha: str, dispatch_token: str | None) -> str:
    pr_num = int(pr["number"])
    comments_proc = _run_gh(["api", f"repos/{repo}/issues/{pr_num}/comments", "--paginate", "--slurp"])
    pr_comments = wd.flatten_paginated_list(json.loads(comments_proc.stdout or "[]"))
    sync_state = parse_sync_main_state(pr_comments)

    if str(sync_state.get("last_sha") or "").lower() == head_sha.lower():
        return f"PR #{pr_num}: branch_sync_already_requested"
    prev_count = int(sync_state.get("count") or 0)
    if prev_count >= MAX_SYNC_MAIN_NUDGES:
        return f"PR #{pr_num}: branch_sync_limit_reached ({prev_count}/{MAX_SYNC_MAIN_NUDGES})"

    if not dispatch_token:
        return f"PR #{pr_num}: behind_main_missing_cloud_bot_token"

    payload = disp.build_worker_dispatch_payload(
        mode="sync-main",
        ref="main",
        pr_number=pr_num,
    )
    bridge._run_gh(
        [
            "api",
            "-X",
            "POST",
            f"repos/{repo}/actions/workflows/{disp.WORKER_WORKFLOW_FILE}/dispatches",
            "--input",
            "-",
        ],
        input_text=json.dumps(payload, ensure_ascii=False),
        token_override=dispatch_token,
    )
    new_count = prev_count + 1
    body = (
        f"<!-- ava-cloud-sync-main sha={head_sha} count={new_count} -->\n"
        f"### 🔄 分支落后 `main`，已派发 `{disp.WORKER_WORKFLOW_FILE}` (`mode=sync-main`) 同步最新主干（{new_count}/{MAX_SYNC_MAIN_NUDGES} · `{head_sha[:8]}`）"
    )
    cid = sync_state.get("comment_id")
    if isinstance(cid, int):
        _run_gh(
            ["api", "-X", "PATCH", f"repos/{repo}/issues/comments/{cid}", "--input", "-"],
            input_text=json.dumps({"body": body}, ensure_ascii=False),
        )
    else:
        _run_gh(
            ["api", "-X", "POST", f"repos/{repo}/issues/{pr_num}/comments", "--input", "-"],
            input_text=json.dumps({"body": body}, ensure_ascii=False),
        )
    return f"PR #{pr_num}: requested_worker_branch_sync ({new_count}/{MAX_SYNC_MAIN_NUDGES})"


def _sync_single_pr(repo: str, pr: dict, *, head_sha: str, dispatch_token: str | None) -> str:
    pr_num = int(pr["number"])
    gql = _fetch_pr_merge_gql(repo, pr_num)
    if str(gql.get("headRefOid") or "") != head_sha:
        return f"PR #{pr_num}: skipped (head moved before evaluation)"

    changed_files = _fetch_changed_files(repo, pr_num)
    runs_proc = _run_gh(["api", f"repos/{repo}/commits/{head_sha}/check-runs", "--paginate", "--slurp"])
    check_runs = wd.flatten_paginated_check_runs(json.loads(runs_proc.stdout or "[]"))

    decision = evaluate_auto_merge(
        pr=pr,
        repo=repo,
        changed_files=changed_files,
        check_runs=check_runs,
        review_threads=((gql.get("reviewThreads") or {}).get("nodes") or []),
        reviews=((gql.get("latestReviews") or {}).get("nodes") or []),
        merge_state_status=str(gql.get("mergeStateStatus") or ""),
    )

    if decision.action == "request_branch_sync":
        return _request_worker_branch_sync(repo, pr, head_sha=head_sha, dispatch_token=dispatch_token)

    if decision.action != "merge_squash":
        return f"PR #{pr_num}: {decision.action} ({decision.reason})"

    # 写前二次全量核验 HEAD、评审线程与 CHANGES_REQUESTED 状态（防竞态合入新阻断评审）
    fresh_pr = json.loads(_run_gh(["api", f"repos/{repo}/pulls/{pr_num}"]).stdout or "{}")
    if not wd.is_pr_still_target(fresh_pr, head_sha=head_sha, repo=repo):
        return f"PR #{pr_num}: skipped (PR head/state changed before merge)"
    fresh_gql = _fetch_pr_merge_gql(repo, pr_num)
    if str(fresh_gql.get("headRefOid") or "") != head_sha:
        return f"PR #{pr_num}: skipped (PR head moved before merge)"
    fresh_decision = evaluate_auto_merge(
        pr=fresh_pr,
        repo=repo,
        changed_files=changed_files,
        check_runs=check_runs,
        review_threads=((fresh_gql.get("reviewThreads") or {}).get("nodes") or []),
        reviews=((fresh_gql.get("latestReviews") or {}).get("nodes") or []),
        merge_state_status=str(fresh_gql.get("mergeStateStatus") or ""),
    )
    if fresh_decision.action != "merge_squash":
        return f"PR #{pr_num}: deferred_before_merge ({fresh_decision.reason})"

    pr_title = str(fresh_pr.get("title") or f"PR #{pr_num}").strip()
    commit_title = f"{pr_title} (#{pr_num})"
    merge_proc = subprocess.run(
        [
            "gh",
            "api",
            "-X",
            "PUT",
            f"repos/{repo}/pulls/{pr_num}/merge",
            "--input",
            "-",
        ],
        input=json.dumps(
            {
                "merge_method": "squash",
                "sha": head_sha,
                "commit_title": commit_title,
            },
            ensure_ascii=False,
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if merge_proc.returncode != 0:
        err = merge_proc.stderr.strip() or merge_proc.stdout.strip()
        return f"PR #{pr_num}: merge_deferred ({err[:240]})"

    merged_obj = json.loads(merge_proc.stdout or "{}")
    merged_sha = str(merged_obj.get("sha") or "")[:8]
    return f"PR #{pr_num}: merged_squash ({decision.effective_tier}, commit={merged_sha})"


def _cmd_sync(args: argparse.Namespace) -> int:
    head_sha = (args.head_sha or "").strip()
    pr_nums = list(args.pr or [])
    if not head_sha and pr_nums:
        pr_obj = json.loads(_run_gh(["api", f"repos/{args.repo}/pulls/{pr_nums[0]}"]).stdout or "{}")
        head_sha = str(((pr_obj.get("head") or {}).get("sha") or "")).strip()
    if not _SHA_RE.fullmatch(head_sha):
        print(f"ERROR: invalid head_sha: {head_sha!r}", file=sys.stderr)
        return 2

    target_prs = wd._resolve_target_prs_gh(args.repo, head_sha, pr_nums)
    if not target_prs:
        print(f"No open non-draft same-repo PR matches head_sha={head_sha}; skipping.")
        return 0

    dispatch_token = os.environ.get("CLOUD_BOT_TOKEN", "").strip() or None
    summary_lines = [
        "### 云端 PR 自动 Squash 合入摘要",
        f"- Commit：`{head_sha[:8]}`",
    ]
    for pr in target_prs:
        msg = _sync_single_pr(args.repo, pr, head_sha=head_sha, dispatch_token=dispatch_token)
        print(msg)
        summary_lines.append(f"- {msg}")

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as f:
            f.write("\n".join(summary_lines) + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="AVA 云端 PR 全自动 Squash 合入评估与执行")
    sub = p.add_subparsers(dest="cmd", required=True)

    sy = sub.add_parser("sync", help="校验全门禁与 Sourcery 清零状态后自动 Squash 合入 main")
    sy.add_argument("--repo", required=True, help="GitHub 仓库 owner/name")
    sy.add_argument("--head-sha", default="", help="目标提交 SHA（可省略并由 --pr 反查）")
    sy.add_argument("--pr", action="append", type=int, help="候选 PR 编号（可重复）")
    sy.set_defaults(func=_cmd_sync)

    args = p.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
