#!/usr/bin/env python3
"""云端 PR 自动返修桥接脚本（CI 红灯 / 治理阻断 / Sourcery 全部未解评论 → cloud-dev-worker.yml）。

供 `.github/workflows/cloud-feedback-bridge.yml` 从默认分支 `main` 调用：
  python3 scripts/cloud_feedback_bridge.py sync --repo owner/repo --head-sha <sha> [--pr 12 ...]

核心设计约束：
1. 仅处理同仓（非 fork）、open、非 Draft、且属云端代理红线的 PR；
2. 必须等当前 `head_sha` 上全部必检 CI + Sourcery 均 settled 后再一次性汇总派发，避免碎片化刷屏；
3. 同一 `(head_sha, fingerprint)` 幂等去重，绝不重复派发同一轮缺陷；
4. 严格执行 3 轮返修熔断（满 3 轮仍未清零则停派 Worker，贴 `stitch:escalate-local` 转本地）；
5. 所有判定、解析、日志脱敏与修复提示词构建均为无副作用纯函数，单测见 `tests/test_cloud_feedback_bridge.py`。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import cloud_dispatch as disp  # noqa: E402
from scripts import l2_watchdog as wd  # noqa: E402
from scripts import pr_governance as gov  # noqa: E402

REQUIRED_CHECKS: tuple[str, ...] = (
    "macos-latest / py3.12",
    "ubuntu-latest / py3.14 forward-compat",
    "desktop / typecheck, vitest & build",
    "pr-governance / policy-and-evidence",
    "mutation-spot-check / gate",
)
MUTATION_DETAIL_CHECKS: frozenset[str] = frozenset({
    "mutation-spot-check / select",
    "mutation-spot-check / desktop",
    "mutation-spot-check / python",
})
L2_APP_SLUG = "sourcery-ai"
L2_GRACE_SECONDS = 180.0

MAX_AUTO_FIX_ROUNDS = gov.MAX_CLOUD_REVIEW_ROUNDS
ESCALATE_LABEL = "stitch:escalate-local"
STOP_LABELS: frozenset[str] = frozenset({
    "stitch:escalate-local",
    "human-takeover",
    "do-not-merge",
    "wip",
    "hold",
})

BRIDGE_BOT_LOGIN = "github-actions[bot]"
AUTO_MERGE_WORKFLOW_FILE = "cloud-auto-merge.yml"
AUTO_RESOLVABLE_BOT_AUTHORS: frozenset[str] = frozenset({
    "sourcery-ai",
    "sourcery-ai[bot]",
})
AUTO_RESOLVABLE_REPLY_AUTHORS: frozenset[str] = AUTO_RESOLVABLE_BOT_AUTHORS | frozenset({
    "github-actions",
    "github-actions[bot]",
})
TRUSTED_REVIEW_AUTHORS: frozenset[str] = frozenset({
    "sourcery-ai",
    "sourcery-ai[bot]",
    "coderabbitai",
    "coderabbitai[bot]",
    "cubic-dev-ai",
    "cubic-dev-ai[bot]",
}) | gov.LOCAL_MAINTAINERS
GOV_COMMENT_MARKER = "<!-- ava-pr-governance -->"
FEEDBACK_MARKER_RE = re.compile(
    r"<!--\s*ava-cloud-feedback\s+sha=([0-9a-fA-F]{7,40})\s+fp=([0-9a-fA-F]{8,16})\s+round=(\d+)"
    r"(?:\s+worker=([^\s>]+))?\s*-->"
)
CLOSES_ISSUE_RE = re.compile(r"(?:closes|fixes|resolves|issue)\s*#(\d+)", re.IGNORECASE)
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_GHA_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s*")
_SECRET_RE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_\-]{20,}|"
    r"sk-[A-Za-z0-9_\-]{16,}|Bearer\s+[A-Za-z0-9._\-]{16,})"
)

_SOURCERY_AGENT_PROMPT_RE = re.compile(
    r"<summary>\s*(?:Prompt for AI agents|供\s*AI\s*代理使用的提示)\s*</summary>\s*(?:~~~|```)[^\n]*\n(.*?)\n(?:~~~|```)",
    re.DOTALL | re.IGNORECASE,
)
_EN_BLOCK_RE = re.compile(
    r"<summary>\s*Original comment in English\s*</summary>(.*?)</details>",
    re.DOTALL | re.IGNORECASE,
)


@dataclass
class FeedbackDecision:
    action: str  # skip_not_target | wait_pending | clean | skip_already_sent | escalate_circuit_breaker | dispatch_worker | missing_dispatch_token
    reason: str
    round_num: int = 0
    fingerprint: str = ""
    failed_checks: list[dict[str, str]] = field(default_factory=list)
    unresolved_threads: list[dict[str, object]] = field(default_factory=list)
    blocking_reviews: list[dict[str, str]] = field(default_factory=list)
    pending_checks: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "reason": self.reason,
            "round_num": self.round_num,
            "fingerprint": self.fingerprint,
            "failed_checks": self.failed_checks,
            "unresolved_threads_count": len(self.unresolved_threads),
            "blocking_reviews_count": len(self.blocking_reviews),
            "pending_checks": self.pending_checks,
        }


def latest_check_runs_by_name(check_runs: Iterable[dict]) -> tuple[dict[str, dict], dict[str, dict]]:
    """按最新 id 归并同一 commit 上的 check runs，分别返回按 name 与按 app_slug 索引的最新记录。"""
    by_name: dict[str, tuple[int, dict]] = {}
    by_app: dict[str, tuple[int, dict]] = {}
    for idx, run in enumerate(check_runs):
        if not isinstance(run, dict):
            continue
        name = str(run.get("name") or "").strip()
        app = run.get("app") if isinstance(run.get("app"), dict) else {}
        slug = str(app.get("slug") or "").strip().lower()
        raw_id = run.get("id")
        order_key = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else idx

        if name:
            prev = by_name.get(name)
            if prev is None or order_key >= prev[0]:
                by_name[name] = (order_key, run)
        if slug:
            prev_app = by_app.get(slug)
            if prev_app is None or order_key >= prev_app[0]:
                by_app[slug] = (order_key, run)

    return ({k: v[1] for k, v in by_name.items()}, {k: v[1] for k, v in by_app.items()})


def evaluate_checks_settle_state(
    check_runs: Iterable[dict],
    *,
    required_checks: Iterable[str] = REQUIRED_CHECKS,
    l2_app: str = L2_APP_SLUG,
    commit_age_seconds: float | None = None,
) -> tuple[str, list[dict[str, str]], list[str]]:
    """判断当前 head_sha 的必检 CI 与 Sourcery 是否全部 settled。"""
    by_name, by_app = latest_check_runs_by_name(check_runs)
    pending: list[str] = []
    failed: list[dict[str, str]] = []

    for req_name in required_checks:
        run = by_name.get(req_name)
        if run is None:
            pending.append(f"{req_name} (not_started)")
            continue
        status = str(run.get("status") or "").strip().lower()
        conclusion = str(run.get("conclusion") or "").strip().lower()
        if status != "completed":
            pending.append(f"{req_name} ({status or 'pending'})")
        elif conclusion != "success":
            app_obj = run.get("app") if isinstance(run.get("app"), dict) else {}
            failed.append({
                "name": req_name,
                "app": str(app_obj.get("slug") or "").strip().lower(),
                "conclusion": conclusion or "unknown",
                "id": str(run.get("id") or ""),
                "html_url": str(run.get("html_url") or ""),
            })

    l2_run = by_app.get(l2_app.lower())
    if l2_run is None:
        if commit_age_seconds is not None and commit_age_seconds < L2_GRACE_SECONDS:
            pending.append(f"{l2_app} (awaiting_start)")
    else:
        l2_status = str(l2_run.get("status") or "").strip().lower()
        l2_concl = str(l2_run.get("conclusion") or "").strip().lower()
        if l2_status != "completed":
            pending.append(f"{l2_app} ({l2_status or 'pending'})")
        elif l2_concl != "success":
            failed.append({
                "name": str(l2_run.get("name") or l2_app),
                "app": l2_app.lower(),
                "conclusion": l2_concl or "unknown",
                "id": str(l2_run.get("id") or ""),
                "html_url": str(l2_run.get("html_url") or ""),
            })

    if pending:
        return ("pending", [], sorted(pending))

    for detail_name in sorted(MUTATION_DETAIL_CHECKS):
        drun = by_name.get(detail_name)
        if drun is None:
            continue
        status = str(drun.get("status") or "").strip().lower()
        conclusion = str(drun.get("conclusion") or "").strip().lower()
        if status == "completed" and conclusion not in ("success", "skipped", "neutral"):
            app_obj = drun.get("app") if isinstance(drun.get("app"), dict) else {}
            failed.append({
                "name": detail_name,
                "app": str(app_obj.get("slug") or "").strip().lower(),
                "conclusion": conclusion or "unknown",
                "id": str(drun.get("id") or ""),
                "html_url": str(drun.get("html_url") or ""),
            })

    return ("settled", failed, [])


def extract_sourcery_agent_prompt(comment_body: str, *, max_chars: int = 900) -> str:
    """从 Sourcery 行内评论提取面向 AI 代理的精准修复提示（优先英文 Prompt for AI agents）。"""
    body = (comment_body or "").strip()
    if not body:
        return ""

    en_sec = _EN_BLOCK_RE.search(body)
    if en_sec:
        m_en = _SOURCERY_AGENT_PROMPT_RE.search(en_sec.group(1))
        if m_en and m_en.group(1).strip():
            return m_en.group(1).strip()[:max_chars]

    m_any = _SOURCERY_AGENT_PROMPT_RE.search(body)
    if m_any and m_any.group(1).strip():
        return m_any.group(1).strip()[:max_chars]

    cleaned = re.sub(r"<details>.*?</details>", "", body, flags=re.DOTALL | re.IGNORECASE).strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return (cleaned or body)[:max_chars]


def extract_unresolved_threads(
    review_threads: Iterable[dict],
    *,
    trusted_authors_only: bool = False,
) -> list[dict[str, object]]:
    """提取未解决（isResolved=False）的行内评审线程；转发给 LLM 时须设 `trusted_authors_only=True` 防公仓提示注入。"""
    out: list[dict[str, object]] = []
    for th in review_threads:
        if not isinstance(th, dict):
            continue
        if bool(th.get("isResolved")):
            continue
        comments_conn = th.get("comments") if isinstance(th.get("comments"), dict) else {}
        nodes = comments_conn.get("nodes") if isinstance(comments_conn.get("nodes"), list) else []
        first = nodes[0] if nodes and isinstance(nodes[0], dict) else {}
        author_obj = first.get("author") if isinstance(first.get("author"), dict) else {}
        author = str(author_obj.get("login") or "unknown").strip()
        if trusted_authors_only and author.lower() not in TRUSTED_REVIEW_AUTHORS:
            continue
        path = str(th.get("path") or first.get("path") or "").strip()
        line = th.get("line") or th.get("originalLine") or first.get("line") or first.get("originalLine")
        body = str(first.get("body") or "").strip()
        tid = str(th.get("id") or f"{path}:{line}:{hashlib.sha256(body.encode('utf-8')).hexdigest()[:8]}")
        out.append({
            "id": tid,
            "author": author,
            "path": path,
            "line": line,
            "is_outdated": bool(th.get("isOutdated")),
            "prompt": extract_sourcery_agent_prompt(body),
        })
    return out


def find_auto_resolvable_outdated_bot_threads(
    review_threads: Iterable[dict],
    *,
    head_sha: str,
    check_runs: Iterable[dict],
    l2_app: str = L2_APP_SLUG,
) -> list[dict[str, str]]:
    """找出在当前 commit 已过时且经 Sourcery 复审绿灯未再检出的纯 Bot 线程（绝不自动关闭人工评论）。

    六重 fail-closed 约束必须同时满足：
      1. 当前 head_sha 非空且 Sourcery check-run 已 completed + success；
      2. 线程 isResolved=False 且 isOutdated=True（GitHub 确认对应行在后续提交中已被修改）；
      3. 线程评论列表未截断（hasNextPage=False）且非空；
      4. 线程内所有评论作者均属 AUTO_RESOLVABLE_BOT_AUTHORS（一旦有人类参与讨论，绝不自动关闭）；
      5. 根评论 originalCommit.oid（回退 commit.oid）非空且严格不等于当前 head_sha（必为旧提交遗留）；
      6. 线程拥有合法 GraphQL Node ID。
    """
    clean_sha = (head_sha or "").strip().lower()
    if not clean_sha:
        return []
    _, by_app = latest_check_runs_by_name(check_runs)
    l2_run = by_app.get(l2_app.lower())
    if not isinstance(l2_run, dict):
        return []
    if str(l2_run.get("status") or "").strip().lower() != "completed":
        return []
    if str(l2_run.get("conclusion") or "").strip().lower() != "success":
        return []

    out: list[dict[str, str]] = []
    for th in review_threads:
        if not isinstance(th, dict):
            continue
        if bool(th.get("isResolved")) or not bool(th.get("isOutdated")):
            continue
        tid = str(th.get("id") or "").strip()
        if not tid:
            continue
        comments_conn = th.get("comments") if isinstance(th.get("comments"), dict) else {}
        page_info = comments_conn.get("pageInfo") if isinstance(comments_conn.get("pageInfo"), dict) else {}
        if bool(page_info.get("hasNextPage")):
            continue
        nodes = comments_conn.get("nodes") if isinstance(comments_conn.get("nodes"), list) else []
        if not nodes or not all(isinstance(n, dict) for n in nodes):
            continue
        authors = [
            str(((n.get("author") or {}).get("login") or "")).strip().lower()
            if isinstance(n.get("author"), dict)
            else ""
            for n in nodes
        ]
        if not authors or authors[0] not in AUTO_RESOLVABLE_BOT_AUTHORS:
            continue
        if not all(a in AUTO_RESOLVABLE_REPLY_AUTHORS for a in authors[1:]):
            continue
        first = nodes[0]
        orig_commit = first.get("originalCommit") if isinstance(first.get("originalCommit"), dict) else {}
        curr_commit = first.get("commit") if isinstance(first.get("commit"), dict) else {}
        orig_sha = str(orig_commit.get("oid") or curr_commit.get("oid") or "").strip().lower()
        if not orig_sha or orig_sha == clean_sha:
            continue
        short_sha_tag = f"`{clean_sha[:8]}`"
        has_audit_note = any(
            short_sha_tag in str(n.get("body") or "")
            for n in nodes[1:]
        )
        out.append({
            "id": tid,
            "path": str(th.get("path") or first.get("path") or "").strip(),
            "author": authors[0],
            "original_sha": orig_sha,
            "has_audit_note": "1" if has_audit_note else "",
        })
    return out


def extract_blocking_reviews(
    reviews: Iterable[dict],
    *,
    trusted_authors_only: bool = False,
) -> list[dict[str, str]]:
    """按提交者归并最新实质 Review，提取当前仍生效的 CHANGES_REQUESTED 意见。"""
    latest_by_user: dict[str, dict] = {}
    for rev in reviews:
        if not isinstance(rev, dict):
            continue
        state = str(rev.get("state") or "").strip().upper()
        if state not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            continue
        user = rev.get("user") or rev.get("author") or {}
        login = str(user.get("login") or "").strip().lower() if isinstance(user, dict) else ""
        if not login:
            continue
        latest_by_user[login] = rev

    blocking: list[dict[str, str]] = []
    for login in sorted(latest_by_user):
        if trusted_authors_only and login not in TRUSTED_REVIEW_AUTHORS:
            continue
        rev = latest_by_user[login]
        if str(rev.get("state") or "").strip().upper() == "CHANGES_REQUESTED":
            body = str(rev.get("body") or "").strip()
            blocking.append({
                "id": str(rev.get("id") or login),
                "author": login,
                "body": body[:1000],
            })
    return blocking


def compute_feedback_fingerprint(
    *,
    head_sha: str,
    failed_checks: Iterable[dict[str, str]],
    unresolved_threads: Iterable[dict[str, object]],
    blocking_reviews: Iterable[dict[str, str]],
) -> str:
    payload = {
        "sha": head_sha.lower(),
        "failed": sorted(f"{c.get('name')}:{c.get('conclusion')}" for c in failed_checks),
        "threads": sorted(str(t.get("id") or "") for t in unresolved_threads),
        "reviews": sorted(f"{r.get('author')}:{r.get('id')}" for r in blocking_reviews),
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
    return digest[:12]


def parse_bridge_state(
    comments: Iterable[dict],
    *,
    author_login: str = BRIDGE_BOT_LOGIN,
) -> dict[str, object]:
    """解析 PR 上由桥接机器人维护的固定状态评论，获取 comment_id、已派发轮次及最近 (sha, fp)。"""
    want = author_login.strip().lower()
    comment_id: int | None = None
    last_sha = ""
    last_fp = ""
    last_round = 0

    for c in comments:
        if not isinstance(c, dict):
            continue
        user = c.get("user") if isinstance(c.get("user"), dict) else {}
        if str(user.get("login") or "").strip().lower() != want:
            continue
        body = str(c.get("body") or "")
        m = FEEDBACK_MARKER_RE.search(body)
        if not m:
            continue
        cid = c.get("id")
        if isinstance(cid, int) and not isinstance(cid, bool):
            comment_id = cid
        last_sha = m.group(1)
        last_fp = m.group(2)
        last_round = max(last_round, int(m.group(3)))

    return {
        "comment_id": comment_id,
        "last_sha": last_sha,
        "last_fp": last_fp,
        "last_round": last_round,
    }


def extract_governance_comment_text(
    comments: Iterable[dict],
    *,
    author_login: str = BRIDGE_BOT_LOGIN,
) -> str:
    want = author_login.strip().lower()
    found = ""
    for c in comments:
        if not isinstance(c, dict):
            continue
        user = c.get("user") if isinstance(c.get("user"), dict) else {}
        if str(user.get("login") or "").strip().lower() != want:
            continue
        body = str(c.get("body") or "")
        if GOV_COMMENT_MARKER in body:
            found = body.replace(GOV_COMMENT_MARKER, "").strip()
    return found


def extract_linked_issue_numbers(pr_body: str) -> list[int]:
    return sorted({int(m.group(1)) for m in CLOSES_ISSUE_RE.finditer(pr_body or "")})


def scrub_log_excerpt(raw_log: str, *, max_lines: int = 55, max_chars: int = 2600) -> str:
    """清洗并截断失败 CI Job 日志：去 ANSI 与时间戳、脱敏潜在凭据、取尾部关键报错行。"""
    lines: list[str] = []
    for raw in (raw_log or "").splitlines():
        clean = _ANSI_RE.sub("", raw)
        clean = _GHA_TS_RE.sub("", clean)
        clean = _SECRET_RE.sub("[REDACTED]", clean)
        if clean.strip():
            lines.append(clean)
    tail = "\n".join(lines[-max_lines:])
    if len(tail) > max_chars:
        tail = "…(truncated)\n" + tail[-max_chars:]
    return tail


def evaluate_feedback_action(
    *,
    pr: dict,
    repo: str,
    check_runs: Iterable[dict],
    review_threads: Iterable[dict],
    reviews: Iterable[dict],
    bridge_state: dict[str, object],
    has_dispatch_token: bool,
    commit_age_seconds: float | None = None,
    max_rounds: int = MAX_AUTO_FIX_ROUNDS,
) -> FeedbackDecision:
    """纯函数状态机：决定是否等待、放行、幂等跳过、熔断升级或触发 cloud-dev-worker 返修。"""
    if not isinstance(pr, dict):
        return FeedbackDecision(action="skip_not_target", reason="invalid_pr")
    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    head_sha = str(head.get("sha") or "")
    if not wd.filter_target_prs([pr], head_sha=head_sha, repo=repo):
        return FeedbackDecision(action="skip_not_target", reason="not_open_nondraft_same_repo")

    user = pr.get("user") if isinstance(pr.get("user"), dict) else {}
    author = str(user.get("login") or "")
    head_ref = str(head.get("ref") or "")
    labels = [
        str(lb.get("name") or "")
        for lb in (pr.get("labels") or [])
        if isinstance(lb, dict) and str(lb.get("name") or "").strip()
    ]
    label_set = {lb.lower() for lb in labels}

    if not gov.is_cloud_agent_pr(author, head_ref, labels):
        return FeedbackDecision(action="skip_not_target", reason="local_maintainer_pr")

    stopped = sorted(label_set & STOP_LABELS)
    if stopped:
        return FeedbackDecision(action="skip_not_target", reason=f"stop_label:{','.join(stopped)}")

    settle_state, failed_checks, pending_checks = evaluate_checks_settle_state(
        check_runs,
        commit_age_seconds=commit_age_seconds,
    )
    if settle_state != "settled":
        return FeedbackDecision(
            action="wait_pending",
            reason="checks_or_l2_still_running",
            pending_checks=pending_checks,
        )

    unresolved = extract_unresolved_threads(review_threads, trusted_authors_only=True)
    blocking_revs = extract_blocking_reviews(reviews, trusted_authors_only=True)
    if not failed_checks and not unresolved and not blocking_revs:
        return FeedbackDecision(action="clean", reason="all_checks_green_and_zero_unresolved_feedback")

    fp = compute_feedback_fingerprint(
        head_sha=head_sha,
        failed_checks=failed_checks,
        unresolved_threads=unresolved,
        blocking_reviews=blocking_revs,
    )
    prev_sha = str(bridge_state.get("last_sha") or "")
    prev_fp = str(bridge_state.get("last_fp") or "")
    prev_round = int(bridge_state.get("last_round") or 0)

    if prev_sha.lower() == head_sha.lower() and prev_fp == fp and (prev_round > 0 or not has_dispatch_token):
        return FeedbackDecision(
            action="skip_already_sent",
            reason="same_sha_and_fingerprint_already_dispatched",
            round_num=prev_round,
            fingerprint=fp,
            failed_checks=failed_checks,
            unresolved_threads=unresolved,
            blocking_reviews=blocking_revs,
        )

    if prev_round >= max_rounds:
        return FeedbackDecision(
            action="escalate_circuit_breaker",
            reason=f"auto_fix_rounds_exhausted:{prev_round}/{max_rounds}",
            round_num=prev_round,
            fingerprint=fp,
            failed_checks=failed_checks,
            unresolved_threads=unresolved,
            blocking_reviews=blocking_revs,
        )

    if not has_dispatch_token:
        return FeedbackDecision(
            action="missing_dispatch_token",
            reason="missing_cloud_bot_token",
            round_num=prev_round,
            fingerprint=fp,
            failed_checks=failed_checks,
            unresolved_threads=unresolved,
            blocking_reviews=blocking_revs,
        )

    return FeedbackDecision(
        action="dispatch_worker",
        reason="actionable_failures_or_review_threads_found",
        round_num=prev_round + 1,
        fingerprint=fp,
        failed_checks=failed_checks,
        unresolved_threads=unresolved,
        blocking_reviews=blocking_revs,
    )


def build_repair_message(
    *,
    pr_number: int,
    head_sha: str,
    round_num: int,
    max_rounds: int,
    failed_checks: list[dict[str, str]],
    governance_comment: str,
    job_log_excerpts: dict[str, str],
    unresolved_threads: list[dict[str, object]],
    blocking_reviews: list[dict[str, str]],
) -> str:
    """生成交给 cloud-dev-worker 的精简高信噪比修复清单。"""
    lines: list[str] = [
        f"Automated CI & Code Review Feedback for PR #{pr_number} (commit `{head_sha[:8]}`, auto-fix round {round_num}/{max_rounds}).",
        "Please fix ALL blocking items below on this existing PR branch, re-run verification commands, and keep diff within cloud limits.",
    ]

    if failed_checks:
        lines.extend(["", "## 1. Failing CI / Governance / Mutation Checks"])
        for chk in failed_checks:
            name = chk.get("name", "unknown")
            concl = chk.get("conclusion", "failure")
            lines.append(f"- **{name}**: `{concl}`")
            if name == "pr-governance / policy-and-evidence" and governance_comment:
                lines.append("```markdown")
                lines.append(governance_comment[:2200])
                lines.append("```")
            elif name in job_log_excerpts and job_log_excerpts[name]:
                lines.append("```text")
                lines.append(job_log_excerpts[name])
                lines.append("```")

    if unresolved_threads:
        lines.extend(["", f"## 2. Unresolved Inline Code Review Comments ({len(unresolved_threads)})"])
        lines.append("Address EVERY comment below (including Low severity) so Sourcery auto-resolves all review threads on re-review:")
        for idx, th in enumerate(unresolved_threads, 1):
            loc = f"`{th.get('path')}`" + (f":{th.get('line')}" if th.get("line") else "")
            outdated = " (outdated)" if th.get("is_outdated") else ""
            lines.append(f"\n### Item {idx} — {loc}{outdated} (by `{th.get('author')}`)")
            lines.append(str(th.get("prompt") or "").strip())

    if blocking_reviews:
        lines.extend(["", "## 3. Active CHANGES_REQUESTED Reviews"])
        for rev in blocking_reviews:
            lines.append(f"- `{rev.get('author')}`: {rev.get('body')}")

    return "\n".join(lines).strip()[:12000]


def render_bridge_audit_comment(
    decision: FeedbackDecision,
    *,
    head_sha: str,
    max_rounds: int = MAX_AUTO_FIX_ROUNDS,
) -> str:
    marker = f"<!-- ava-cloud-feedback sha={head_sha} fp={decision.fingerprint} round={decision.round_num} worker={disp.WORKER_WORKFLOW_FILE} -->"
    short_sha = head_sha[:8]

    if decision.action == "dispatch_worker":
        items: list[str] = []
        if decision.failed_checks:
            items.append("失败检查：" + "、".join(f"`{c['name']}` ({c['conclusion']})" for c in decision.failed_checks))
        if decision.unresolved_threads:
            items.append(f"未解决行内评审意见：{len(decision.unresolved_threads)} 条（含 Sourcery 全部级别）")
        if decision.blocking_reviews:
            items.append(f"生效中的 `CHANGES_REQUESTED`：{len(decision.blocking_reviews)} 条")
        bullet_block = "\n".join(f"- {x}" for x in items)
        return (
            f"{marker}\n"
            f"### 🔁 已自动派发云端 Worker 返修（第 {decision.round_num}/{max_rounds} 轮 · `{short_sha}`）\n\n"
            f"- 触发工作流：`{disp.WORKER_WORKFLOW_FILE}` (`mode=fix`)\n"
            f"{bullet_block}\n\n"
            f"等待云端 Worker 推送修复 commit 并重新触发 CI 与 Sourcery 复审。"
        )

    if decision.action == "escalate_circuit_breaker":
        return (
            f"{marker}\n"
            f"### 🛑 云端自动返修已达上限（{decision.round_num}/{max_rounds} 轮 · `{short_sha}`），已触发熔断\n\n"
            f"不再继续派发 `{disp.WORKER_WORKFLOW_FILE}`，已贴 `{ESCALATE_LABEL}` 标签交由本地维护者接管。"
        )

    return (
        f"{marker}\n"
        f"### ⚠️ 云端自动返修未触发：缺少 `CLOUD_BOT_TOKEN` Secret（`{short_sha}`）\n\n"
        f"- 失败检查数：{len(decision.failed_checks)} | 未解行内意见数：{len(decision.unresolved_threads)}\n"
        f"请在仓库 Secrets 配置单仓 Fine-grained PAT `CLOUD_BOT_TOKEN`（Actions/Contents/Pull requests/Issues 读写），"
        f"然后重新运行本工作流。"
    )


def _run_gh(args: list[str], *, input_text: str | None = None, token_override: str | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if token_override:
        env["GH_TOKEN"] = token_override
    proc = subprocess.run(
        ["gh", *args],
        input=input_text,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} exited {proc.returncode}: {proc.stderr.strip()}")
    return proc


def _fetch_pr_graphql(repo: str, pr_number: int) -> dict:
    """分页拉取 PR 全部 reviewThreads 与 latestReviews（防超 100 线程/20 评审漏判）。"""
    owner, name = repo.split("/", 1)
    head_oid = ""
    merge_state = ""
    commits_nodes: list[dict] = []
    all_threads: list[dict] = []
    all_reviews: list[dict] = []

    thread_cursor: str | None = None
    for _ in range(10):
        q_threads = """
        query($owner: String!, $name: String!, $number: Int!, $after: String) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              headRefOid
              mergeStateStatus
              commits(last: 1) { nodes { commit { committedDate } } }
              reviewThreads(first: 100, after: $after) {
                pageInfo { hasNextPage endCursor }
                nodes {
                  id
                  isResolved
                  isOutdated
                  path
                  line
                  originalLine
                  comments(first: 20) {
                    pageInfo { hasNextPage }
                    nodes {
                      author { login }
                      path
                      line
                      originalLine
                      body
                      originalCommit { oid }
                      commit { oid }
                    }
                  }
                }
              }
            }
          }
        }
        """
        args = ["api", "graphql", "-f", f"query={q_threads}", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={pr_number}"]
        if thread_cursor:
            args.extend(["-f", f"after={thread_cursor}"])
        pr_data = ((json.loads(_run_gh(args).stdout or "{}").get("data") or {}).get("repository") or {}).get("pullRequest") or {}
        if not head_oid:
            head_oid = str(pr_data.get("headRefOid") or "")
            merge_state = str(pr_data.get("mergeStateStatus") or "")
            commits_nodes = ((pr_data.get("commits") or {}).get("nodes") or [])
        conn = pr_data.get("reviewThreads") or {}
        all_threads.extend(n for n in (conn.get("nodes") or []) if isinstance(n, dict))
        pi = conn.get("pageInfo") or {}
        if not pi.get("hasNextPage") or not pi.get("endCursor"):
            break
        thread_cursor = str(pi["endCursor"])

    rev_cursor: str | None = None
    for _ in range(10):
        q_revs = """
        query($owner: String!, $name: String!, $number: Int!, $after: String) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              latestReviews(first: 100, after: $after) {
                pageInfo { hasNextPage endCursor }
                nodes {
                  id
                  state
                  body
                  author { login }
                }
              }
            }
          }
        }
        """
        args = ["api", "graphql", "-f", f"query={q_revs}", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={pr_number}"]
        if rev_cursor:
            args.extend(["-f", f"after={rev_cursor}"])
        pr_data = ((json.loads(_run_gh(args).stdout or "{}").get("data") or {}).get("repository") or {}).get("pullRequest") or {}
        conn = pr_data.get("latestReviews") or {}
        all_reviews.extend(n for n in (conn.get("nodes") or []) if isinstance(n, dict))
        pi = conn.get("pageInfo") or {}
        if not pi.get("hasNextPage") or not pi.get("endCursor"):
            break
        rev_cursor = str(pi["endCursor"])

    return {
        "headRefOid": head_oid,
        "mergeStateStatus": merge_state,
        "commits": {"nodes": commits_nodes},
        "reviewThreads": {"nodes": all_threads},
        "latestReviews": {"nodes": all_reviews},
    }


def _fetch_failed_job_logs(repo: str, failed_checks: list[dict[str, str]]) -> dict[str, str]:
    excerpts: dict[str, str] = {}
    for chk in failed_checks:
        name = chk.get("name", "")
        jid = chk.get("id", "")
        app_slug = chk.get("app", "")
        if not jid.isdigit() or name in ("pr-governance / policy-and-evidence", "mutation-spot-check / gate"):
            continue
        if app_slug and app_slug != "github-actions":
            continue
        proc = subprocess.run(
            ["gh", "api", f"repos/{repo}/actions/jobs/{jid}/logs"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == 0 and proc.stdout:
            excerpts[name] = scrub_log_excerpt(proc.stdout)
        else:
            err = (proc.stderr or proc.stdout or "empty output").strip()[:200]
            excerpts[name] = f"[job log fetch failed (job_id={jid}, exit={proc.returncode}): {err}]"
    return excerpts


def _commit_age_seconds(gql_pr: dict) -> float | None:
    commits = ((gql_pr.get("commits") or {}).get("nodes") or [])
    if not commits or not isinstance(commits[0], dict):
        return None
    raw = str(((commits[0].get("commit") or {}).get("committedDate") or "")).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
    except ValueError:
        return None


def _resolve_outdated_bot_threads(
    head_sha: str,
    threads_to_resolve: Iterable[dict[str, str]],
    *,
    token_override: str | None = None,
) -> list[str]:
    """先用用户级 token 调 GraphQL resolveReviewThread 关闭已过时纯 Bot 线程，成功后再补审计说明。"""
    reply_mutation = """
    mutation($threadId: ID!, $body: String!) {
      addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: $threadId, body: $body}) {
        comment { id }
      }
    }
    """
    resolve_mutation = """
    mutation($threadId: ID!) {
      resolveReviewThread(input: {threadId: $threadId}) {
        thread { id isResolved }
      }
    }
    """
    note = (
        f"✅ 后续提交 `{head_sha[:8]}` 已修改对应代码并通过 Sourcery 复审未再检出，"
        "自动关闭该已过时 Bot 评审线程。"
    )
    resolved_ids: list[str] = []
    for item in threads_to_resolve:
        tid = str(item.get("id") or "").strip()
        if not tid:
            continue
        res = json.loads(
            _run_gh(
                [
                    "api",
                    "graphql",
                    "-f",
                    f"query={resolve_mutation}",
                    "-f",
                    f"threadId={tid}",
                ],
                token_override=token_override,
            ).stdout
            or "{}"
        )
        is_resolved = bool((((res.get("data") or {}).get("resolveReviewThread") or {}).get("thread") or {}).get("isResolved"))
        if not is_resolved:
            continue
        resolved_ids.append(tid)
        if not item.get("has_audit_note"):
            try:
                _run_gh([
                    "api",
                    "graphql",
                    "-f",
                    f"query={reply_mutation}",
                    "-f",
                    f"threadId={tid}",
                    "-f",
                    f"body={note}",
                ])
            except RuntimeError as exc:
                print(f"WARN: failed to reply to outdated thread {tid}: {exc}", file=sys.stderr)
    return resolved_ids


def _sync_single_pr(repo: str, pr: dict, *, head_sha: str, dispatch_token: str | None) -> str:
    pr_num = int(pr["number"])
    gql_pr = _fetch_pr_graphql(repo, pr_num)
    if str(gql_pr.get("headRefOid") or "") != head_sha:
        return f"PR #{pr_num}: skipped (head moved before evaluation)"

    runs_proc = _run_gh(["api", f"repos/{repo}/commits/{head_sha}/check-runs", "--paginate", "--slurp"])
    check_runs = wd.flatten_paginated_check_runs(json.loads(runs_proc.stdout or "[]"))

    comments_proc = _run_gh(["api", f"repos/{repo}/issues/{pr_num}/comments", "--paginate", "--slurp"])
    pr_comments = wd.flatten_paginated_list(json.loads(comments_proc.stdout or "[]"))
    bridge_state = parse_bridge_state(pr_comments)

    threads = ((gql_pr.get("reviewThreads") or {}).get("nodes") or [])
    reviews = ((gql_pr.get("latestReviews") or {}).get("nodes") or [])

    decision = evaluate_feedback_action(
        pr=pr,
        repo=repo,
        check_runs=check_runs,
        review_threads=threads,
        reviews=reviews,
        bridge_state=bridge_state,
        has_dispatch_token=bool(dispatch_token),
        commit_age_seconds=_commit_age_seconds(gql_pr),
    )
    if decision.action in ("skip_not_target", "wait_pending", "clean"):
        return f"PR #{pr_num}: {decision.action} ({decision.reason})"

    # 若存在旧提交遗留的已过时 Sourcery 纯 Bot 线程且当前 head_sha 复审绿灯，先用 CLOUD_BOT_TOKEN 自动关闭再重评
    outdated_bot = find_auto_resolvable_outdated_bot_threads(
        threads,
        head_sha=head_sha,
        check_runs=check_runs,
    )
    resolved_ids: list[str] = []
    if outdated_bot and dispatch_token:
        fresh_pr_pre = json.loads(_run_gh(["api", f"repos/{repo}/pulls/{pr_num}"]).stdout or "{}")
        if not wd.is_pr_still_target(fresh_pr_pre, head_sha=head_sha, repo=repo):
            return f"PR #{pr_num}: skipped (PR head/state changed before resolving outdated threads)"
        fresh_labels = {
            str(lb.get("name") or "").strip().lower()
            for lb in (fresh_pr_pre.get("labels") or [])
            if isinstance(lb, dict)
        }
        if fresh_labels & STOP_LABELS:
            return f"PR #{pr_num}: skip_not_target (stop_label_added_before_resolve)"
        fresh_gql_pre = _fetch_pr_graphql(repo, pr_num)
        if str(fresh_gql_pre.get("headRefOid") or "") != head_sha:
            return f"PR #{pr_num}: skipped (head moved before resolving outdated threads)"
        fresh_threads_pre = ((fresh_gql_pre.get("reviewThreads") or {}).get("nodes") or [])
        outdated_bot = find_auto_resolvable_outdated_bot_threads(
            fresh_threads_pre,
            head_sha=head_sha,
            check_runs=check_runs,
        )
        if outdated_bot:
            resolved_ids = _resolve_outdated_bot_threads(
                head_sha,
                outdated_bot,
                token_override=dispatch_token,
            )
        if resolved_ids:
            gql_pr = _fetch_pr_graphql(repo, pr_num)
            if str(gql_pr.get("headRefOid") or "") != head_sha:
                return f"PR #{pr_num}: skipped (head moved after resolving outdated threads)"
            threads = ((gql_pr.get("reviewThreads") or {}).get("nodes") or [])
            reviews = ((gql_pr.get("latestReviews") or {}).get("nodes") or [])
            decision = evaluate_feedback_action(
                pr=fresh_pr_pre,
                repo=repo,
                check_runs=check_runs,
                review_threads=threads,
                reviews=reviews,
                bridge_state=bridge_state,
                has_dispatch_token=bool(dispatch_token),
                commit_age_seconds=_commit_age_seconds(gql_pr),
            )
            if decision.action == "clean":
                _run_gh(
                    [
                        "api",
                        "-X",
                        "POST",
                        f"repos/{repo}/actions/workflows/{AUTO_MERGE_WORKFLOW_FILE}/dispatches",
                        "--input",
                        "-",
                    ],
                    input_text=json.dumps({"ref": "main", "inputs": {"pr_number": str(pr_num)}}, ensure_ascii=False),
                    token_override=dispatch_token,
                )
                return f"PR #{pr_num}: resolved_outdated_bot_threads ({len(resolved_ids)}) -> dispatched_auto_merge"

    if decision.action in ("skip_not_target", "wait_pending", "clean", "skip_already_sent"):
        return f"PR #{pr_num}: {decision.action} ({decision.reason})"

    # 写前二次核验 HEAD 未前移
    fresh_pr = json.loads(_run_gh(["api", f"repos/{repo}/pulls/{pr_num}"]).stdout or "{}")
    if not wd.is_pr_still_target(fresh_pr, head_sha=head_sha, repo=repo):
        return f"PR #{pr_num}: skipped (PR head/state changed before dispatch)"

    if decision.action == "dispatch_worker":
        assert dispatch_token
        payload = disp.build_worker_dispatch_payload(
            mode="fix",
            ref="main",
            pr_number=pr_num,
            round_num=decision.round_num,
        )
        _run_gh(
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
    elif decision.action == "escalate_circuit_breaker":
        _run_gh(["label", "create", ESCALATE_LABEL, "--repo", repo, "--color", "5319e7", "--force"])
        _run_gh(["pr", "edit", str(pr_num), "--repo", repo, "--add-label", ESCALATE_LABEL])

    if decision.action in ("dispatch_worker", "escalate_circuit_breaker", "missing_dispatch_token"):
        body = render_bridge_audit_comment(decision, head_sha=head_sha)
        cid = bridge_state.get("comment_id")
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

    return f"PR #{pr_num}: {decision.action} (round={decision.round_num}, reason={decision.reason})"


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
        "### 云端自动返修桥接摘要",
        f"- Commit：`{head_sha[:8]}` | CLOUD_BOT_TOKEN：`{'configured' if dispatch_token else 'missing'}`",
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
    p = argparse.ArgumentParser(description="AVA 云端 PR 自动返修桥接（CI + Sourcery → cloud-dev-worker）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sy = sub.add_parser("sync", help="汇总检查与评审意见并按需派发 cloud-dev-worker 返修")
    sy.add_argument("--repo", required=True, help="GitHub 仓库 owner/name")
    sy.add_argument("--head-sha", default="", help="目标提交 SHA（可省略并由 --pr 反查）")
    sy.add_argument("--pr", action="append", type=int, help="候选 PR 编号（可重复）")
    sy.set_defaults(func=_cmd_sync)

    args = p.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
