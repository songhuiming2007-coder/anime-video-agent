#!/usr/bin/env python3
"""L2 AI 代码审查静默跳过看门狗（零 API Key / 纯标准库实现）。

供 `.github/workflows/l2-review-watchdog.yml` 调用，防止云端/Bot PR 因 L2 审查应用
（Sourcery / Cubic / CodeRabbit）跳过或配额耗尽而静默以绿色状态逃逸审查：
  python3 scripts/l2_watchdog.py evaluate --check-runs /tmp/runs.json --head-sha <sha>
  python3 scripts/l2_watchdog.py sync --repo owner/repo --head-sha <sha> [--pr 2 ...]

核心判定与渲染均为无副作用纯函数，单测与反假绿检验见 `tests/test_l2_watchdog.py`。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

TRUSTED_L2_APPS: tuple[str, ...] = ("sourcery-ai", "cubic-dev-ai", "coderabbitai")
COMPLETED_REVIEW_CONCLUSIONS: frozenset[str] = frozenset({"success", "failure"})
SKIP_OR_INCOMPLETE_CONCLUSIONS: frozenset[str] = frozenset({
    "skipped",
    "neutral",
    "cancelled",
    "timed_out",
    "action_required",
    "stale",
    "startup_failure",
})

NEEDS_L2_LABEL = "needs-l2-review"
NEEDS_L2_LABEL_COLOR = "d93f0b"
NEEDS_L2_LABEL_DESC = "L2 AI code review skipped or incomplete; manual review trigger required"
WATCHDOG_COMMENT_MARKER = "<!-- ava-l2-watchdog -->"
WATCHDOG_BOT_LOGIN = "github-actions[bot]"

_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass
class L2Decision:
    status: str  # "reviewed" | "pending" | "needs_l2_review" | "noop"
    reviewed_by: list[str] = field(default_factory=list)
    pending_apps: list[str] = field(default_factory=list)
    skipped_runs: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "reviewed_by": self.reviewed_by,
            "pending_apps": self.pending_apps,
            "skipped_runs": self.skipped_runs,
        }


def flatten_paginated_list(payload: object) -> list[dict]:
    """展平 GitHub API 单页列表或 `gh api --paginate --slurp` 二维列表响应。"""
    if not isinstance(payload, list):
        return []
    out: list[dict] = []
    for item in payload:
        if isinstance(item, dict):
            out.append(item)
        elif isinstance(item, list):
            for sub in item:
                if isinstance(sub, dict):
                    out.append(sub)
    return out


def flatten_paginated_check_runs(payload: object) -> list[dict]:
    """展平 `commits/{sha}/check-runs` 的单页对象或 `--paginate --slurp` 页数组。"""
    pages: list[object] = payload if isinstance(payload, list) else [payload]
    out: list[dict] = []
    for page in pages:
        if isinstance(page, dict):
            runs = page.get("check_runs")
            if isinstance(runs, list):
                out.extend(r for r in runs if isinstance(r, dict))
        elif isinstance(page, list):
            out.extend(r for r in page if isinstance(r, dict))
    return out


def _sanitize_inline(raw: object, *, max_len: int = 160) -> str:
    """清洗外部 App 的 output.title，防止换行、反引号、HTML 标签、Markdown 链接或 @mention 污染评论。"""
    text = str(raw or "")
    text = _HTML_COMMENT_RE.sub("", text)
    text = text.replace("<!--", "").replace("-->", "").replace("`", "'").replace("@", "")
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("[", r"\[")
        .replace("]", r"\]")
    )


def filter_target_prs(
    prs: Iterable[dict],
    *,
    head_sha: str,
    repo: str,
) -> list[dict]:
    """仅保留与 head_sha 精确匹配、状态为 open、非 Draft 且属于同仓（非 fork）的 PR。"""
    want_repo = repo.strip().lower()
    seen: dict[int, dict] = {}
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        num = pr.get("number")
        if not isinstance(num, int) or isinstance(num, bool) or num <= 0:
            continue
        if str(pr.get("state") or "").lower() != "open":
            continue
        if bool(pr.get("draft")):
            continue
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        if str(head.get("sha") or "") != head_sha:
            continue
        head_repo = head.get("repo") if isinstance(head.get("repo"), dict) else {}
        base_repo = base.get("repo") if isinstance(base.get("repo"), dict) else {}
        if str(head_repo.get("full_name") or "").strip().lower() != want_repo:
            continue
        if str(base_repo.get("full_name") or "").strip().lower() != want_repo:
            continue
        seen[num] = pr
    return [seen[k] for k in sorted(seen)]


def evaluate_l2_check_runs(
    check_runs: Iterable[dict],
    *,
    trusted_apps: Iterable[str] = TRUSTED_L2_APPS,
) -> L2Decision:
    """评估同一 head_sha 上全部受信任 L2 审查应用的 check runs 状态。

    优先级：
    1. 任一受信任 L2 应用已以 `success` 或 `failure` 完成 -> `reviewed`（清除提醒/标签）；
    2. 否则若有任一受信任 L2 应用仍处于 `queued`/`in_progress`（未 completed）-> `pending`（静默等待）；
    3. 否则若至少一条受信任 L2 应用以 `skipped`/`neutral`/`cancelled`/`timed_out`/`action_required`/`stale` 结束
       -> `needs_l2_review`（贴标签并回写固定提醒评论）；
    4. 其余情况（无受信任 L2 记录）-> `noop`。
    """
    allowed = {a.strip().lower() for a in trusted_apps if a.strip()}
    reviewed_latest: dict[tuple[str, str], tuple[int, str]] = {}
    # 先按 (app_slug, check_name) 选出最新一条运行（最高 id/order_key），防止卡死的旧 in_progress 压制更新的 skipped
    latest_by_key: dict[tuple[str, str], tuple[int, dict[str, str]]] = {}

    for idx, run in enumerate(check_runs):
        if not isinstance(run, dict):
            continue
        app = run.get("app") if isinstance(run.get("app"), dict) else {}
        slug = str(app.get("slug") or "").strip().lower()
        if slug not in allowed:
            continue

        name = _sanitize_inline(run.get("name") or slug, max_len=80) or slug
        status = str(run.get("status") or "").strip().lower()
        conclusion = str(run.get("conclusion") or "").strip().lower()
        raw_id = run.get("id")
        order_key = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else idx
        key = (slug, name)

        if status == "completed" and conclusion in COMPLETED_REVIEW_CONCLUSIONS:
            label = f"{slug} ({name}: {conclusion})"
            prev_rev = reviewed_latest.get(key)
            if prev_rev is None or order_key >= prev_rev[0]:
                reviewed_latest[key] = (order_key, label)

        output = run.get("output") if isinstance(run.get("output"), dict) else {}
        title = _sanitize_inline(output.get("title") or "")
        snapshot = {
            "app": slug,
            "name": name,
            "status": status,
            "conclusion": conclusion,
            "title": title,
        }
        prev_latest = latest_by_key.get(key)
        if prev_latest is None or order_key >= prev_latest[0]:
            latest_by_key[key] = (order_key, snapshot)

    if reviewed_latest:
        return L2Decision(status="reviewed", reviewed_by=sorted(v for _, v in reviewed_latest.values()))

    pending: list[str] = []
    skipped_list: list[dict[str, str]] = []
    for key in sorted(latest_by_key):
        snap = latest_by_key[key][1]
        if snap["status"] != "completed":
            pending.append(f"{snap['app']} ({snap['name']}: {snap['status'] or 'pending'})")
        elif snap["conclusion"] in SKIP_OR_INCOMPLETE_CONCLUSIONS or not snap["conclusion"]:
            skipped_list.append({
                "app": snap["app"],
                "name": snap["name"],
                "conclusion": snap["conclusion"] or "unknown",
                "title": snap["title"],
            })

    if pending:
        return L2Decision(status="pending", pending_apps=sorted(pending))
    if skipped_list:
        return L2Decision(status="needs_l2_review", skipped_runs=skipped_list)
    return L2Decision(status="noop")


def render_watchdog_comment(decision: L2Decision, *, head_sha: str) -> str | None:
    """根据判定结果渲染单条固定 PR 评论（`pending`/`noop` 返回 None）。"""
    short_sha = head_sha[:8]
    if decision.status == "needs_l2_review":
        lines = [
            WATCHDOG_COMMENT_MARKER,
            f"### ⚠️ L2 AI 代码审查被跳过或未完成（`{short_sha}`）",
            "",
            "当前提交尚无受信任 L2 审查应用完成有效审查（`success` / `failure`），已检出以下跳过/未完成记录：",
        ]
        for item in decision.skipped_runs:
            suffix = f" — {item['title']}" if item.get("title") else ""
            lines.append(f"- `{item['app']}` / `{item['name']}`：`{item['conclusion']}`{suffix}")
        lines.extend([
            "",
            "请维护者在 PR 下评论 `@coderabbitai review` 或 `@sourcery-ai review` 手动触发审查；"
            f"任一 L2 审查完成后，本提醒与 `{NEEDS_L2_LABEL}` 标签将自动清除。",
        ])
        return "\n".join(lines)
    if decision.status == "reviewed":
        done_list = "、".join(f"`{x}`" for x in decision.reviewed_by)
        return (
            f"{WATCHDOG_COMMENT_MARKER}\n"
            f"### ✅ L2 AI 代码审查已完成（`{short_sha}`）\n\n"
            f"已完成审查：{done_list}"
        )
    return None


def find_watchdog_comment_id(
    comments: Iterable[dict],
    *,
    author_login: str = WATCHDOG_BOT_LOGIN,
) -> int | None:
    """查找由看门狗机器人发布的 `<!-- ava-l2-watchdog -->` 固定评论 ID（忽略普通用户引用，防 403/覆写）。"""
    want_author = author_login.strip().lower()
    found: int | None = None
    for c in comments:
        if not isinstance(c, dict):
            continue
        user = c.get("user") if isinstance(c.get("user"), dict) else {}
        login = str(user.get("login") or "").strip().lower()
        if login != want_author:
            continue
        if WATCHDOG_COMMENT_MARKER in str(c.get("body") or ""):
            cid = c.get("id")
            if isinstance(cid, int) and not isinstance(cid, bool):
                found = cid
    return found


def is_pr_still_target(fresh_pr: object, *, head_sha: str, repo: str) -> bool:
    """写前二次核验：确认 PR 仍处于 open、非 Draft、同仓且 head.sha 未前移。"""
    if not isinstance(fresh_pr, dict):
        return False
    return bool(filter_target_prs([fresh_pr], head_sha=head_sha, repo=repo))


def plan_pr_sync_actions(
    decision: L2Decision,
    *,
    current_labels: Iterable[str],
    existing_comment_id: int | None,
    head_sha: str,
) -> dict[str, object]:
    """纯函数：根据判定结果与 PR 当前标签/已有看门狗评论，生成幂等同步动作计划。"""
    matched_label = next(
        (lb for lb in current_labels if lb.strip().lower() == NEEDS_L2_LABEL.lower()),
        None,
    )
    if decision.status in ("pending", "noop"):
        return {
            "ensure_label": False,
            "add_label": False,
            "remove_label": None,
            "comment_op": "none",
            "comment_id": None,
            "comment_body": None,
        }
    if decision.status == "reviewed":
        body = render_watchdog_comment(decision, head_sha=head_sha) if existing_comment_id is not None else None
        return {
            "ensure_label": False,
            "add_label": False,
            "remove_label": matched_label,
            "comment_op": "patch" if existing_comment_id is not None else "none",
            "comment_id": existing_comment_id,
            "comment_body": body,
        }
    # needs_l2_review
    body = render_watchdog_comment(decision, head_sha=head_sha)
    return {
        "ensure_label": True,
        "add_label": matched_label is None,
        "remove_label": None,
        "comment_op": "patch" if existing_comment_id is not None else "post",
        "comment_id": existing_comment_id,
        "comment_body": body,
    }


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


def _resolve_target_prs_gh(repo: str, head_sha: str, pr_numbers: list[int]) -> list[dict]:
    candidates: list[dict] = []
    for num in sorted(set(pr_numbers)):
        proc = subprocess.run(
            ["gh", "api", f"repos/{repo}/pulls/{num}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == 0 and proc.stdout.strip():
            obj = json.loads(proc.stdout)
            if isinstance(obj, dict):
                candidates.append(obj)
        elif "404" not in proc.stderr:
            raise RuntimeError(f"gh api repos/{repo}/pulls/{num} exited {proc.returncode}: {proc.stderr.strip()}")

    targets = filter_target_prs(candidates, head_sha=head_sha, repo=repo)
    if targets:
        return targets

    # check_run.pull_requests 在第三方 App 或部分场景下可能为空/陈旧，回退到 commits/{sha}/pulls
    proc = _run_gh(["api", f"repos/{repo}/commits/{head_sha}/pulls", "--paginate", "--slurp"])
    fallback_prs = flatten_paginated_list(json.loads(proc.stdout or "[]"))
    return filter_target_prs(fallback_prs, head_sha=head_sha, repo=repo)


def _sync_single_pr_gh(repo: str, pr: dict, decision: L2Decision, *, head_sha: str) -> str:
    pr_num = str(pr["number"])
    if decision.status in ("pending", "noop"):
        return f"PR #{pr_num}: {decision.status} (no action)"

    # 写前二次核验权威 PR 状态与最新标签，防止旧提交事件覆盖已前移 HEAD 的新状态
    fresh_proc = _run_gh(["api", f"repos/{repo}/pulls/{pr_num}"])
    fresh_pr = json.loads(fresh_proc.stdout or "{}")
    if not is_pr_still_target(fresh_pr, head_sha=head_sha, repo=repo):
        return f"PR #{pr_num}: skipped (PR head/state changed before write)"

    cur_labels = [
        str(lb.get("name") or "")
        for lb in (fresh_pr.get("labels") or [])
        if isinstance(lb, dict) and str(lb.get("name") or "").strip()
    ]

    comments_proc = _run_gh(["api", f"repos/{repo}/issues/{pr_num}/comments", "--paginate", "--slurp"])
    existing_id = find_watchdog_comment_id(flatten_paginated_list(json.loads(comments_proc.stdout or "[]")))
    plan = plan_pr_sync_actions(
        decision,
        current_labels=cur_labels,
        existing_comment_id=existing_id,
        head_sha=head_sha,
    )

    actions: list[str] = []
    if plan["ensure_label"]:
        _run_gh([
            "label", "create", NEEDS_L2_LABEL,
            "--repo", repo,
            "--color", NEEDS_L2_LABEL_COLOR,
            "--description", NEEDS_L2_LABEL_DESC,
            "--force",
        ])
    if plan["add_label"]:
        _run_gh(["pr", "edit", pr_num, "--repo", repo, "--add-label", NEEDS_L2_LABEL])
        actions.append(f"added {NEEDS_L2_LABEL}")
    if plan["remove_label"]:
        _run_gh(["pr", "edit", pr_num, "--repo", repo, "--remove-label", str(plan["remove_label"])])
        actions.append(f"removed {plan['remove_label']}")

    comment_op = plan["comment_op"]
    if comment_op == "patch":
        cid = plan["comment_id"]
        _run_gh(
            ["api", "-X", "PATCH", f"repos/{repo}/issues/comments/{cid}", "--input", "-"],
            input_text=json.dumps({"body": plan["comment_body"]}, ensure_ascii=False),
        )
        actions.append(f"patched comment {cid}")
    elif comment_op == "post":
        _run_gh(
            ["api", "-X", "POST", f"repos/{repo}/issues/{pr_num}/comments", "--input", "-"],
            input_text=json.dumps({"body": plan["comment_body"]}, ensure_ascii=False),
        )
        actions.append("posted watchdog comment")

    return f"PR #{pr_num}: {decision.status} ({', '.join(actions) if actions else 'already clean'})"


def _cmd_evaluate(args: argparse.Namespace) -> int:
    raw = json.loads(Path(args.check_runs).read_text(encoding="utf-8"))
    runs = flatten_paginated_check_runs(raw)
    decision = evaluate_l2_check_runs(runs)
    out = decision.to_dict()
    if args.head_sha:
        out["comment"] = render_watchdog_comment(decision, head_sha=args.head_sha)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    head_sha = args.head_sha.strip()
    if not _SHA_RE.fullmatch(head_sha):
        print(f"ERROR: invalid head_sha: {head_sha!r}", file=sys.stderr)
        return 2

    target_prs = _resolve_target_prs_gh(args.repo, head_sha, list(args.pr or []))
    if not target_prs:
        print(f"No open non-draft same-repo PR matches head_sha={head_sha}; skipping.")
        return 0

    runs_proc = _run_gh(["api", f"repos/{args.repo}/commits/{head_sha}/check-runs", "--paginate", "--slurp"])
    runs = flatten_paginated_check_runs(json.loads(runs_proc.stdout or "[]"))
    decision = evaluate_l2_check_runs(runs)
    print(json.dumps(decision.to_dict(), ensure_ascii=False, indent=2))

    summary_lines = [
        "### L2 AI 审查看门狗摘要",
        f"- Commit：`{head_sha[:8]}` | 状态：**`{decision.status}`**",
    ]
    for pr in target_prs:
        msg = _sync_single_pr_gh(args.repo, pr, decision, head_sha=head_sha)
        print(msg)
        summary_lines.append(f"- {msg}")

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as f:
            f.write("\n".join(summary_lines) + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="AVA L2 AI 代码审查静默跳过看门狗")
    sub = p.add_subparsers(dest="cmd", required=True)

    ev = sub.add_parser("evaluate", help="离线评估 check-runs JSON 并输出决策")
    ev.add_argument("--check-runs", required=True, help="GitHub check-runs JSON 文件路径")
    ev.add_argument("--head-sha", default="", help="可选：提交 SHA，附带渲染评论正文")
    ev.set_defaults(func=_cmd_evaluate)

    sy = sub.add_parser("sync", help="读取 GitHub check-runs 并同步同仓开放 PR 的标签与固定提醒评论")
    sy.add_argument("--repo", required=True, help="GitHub 仓库 owner/name")
    sy.add_argument("--head-sha", required=True, help="check_run 对应的提交 SHA")
    sy.add_argument("--pr", action="append", type=int, help="候选 PR 编号（可重复；为空或无匹配时回退 commits/sha/pulls）")
    sy.set_defaults(func=_cmd_sync)

    args = p.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
