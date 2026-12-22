"""云端 PR 全自动 Squash 合入脚本 `scripts/cloud_auto_merge.py` 的全边界单元测试与反例自测。"""

from __future__ import annotations

from scripts import cloud_auto_merge as am
from scripts import cloud_feedback_bridge as bridge

REPO = "songhuiming2007-coder/anime-video-agent"
SHA = "b2c3d4e5f60718293a4b5c6d7e8f90123456789a"


def _pr(
    *,
    number: int = 15,
    author: str = "google-labs-jules[bot]",
    head_ref: str = "jules/add-reporoot-tests",
    base_ref: str = "main",
    head_sha: str = SHA,
    state: str = "open",
    draft: bool = False,
    head_repo: str = REPO,
    labels: list[str] | None = None,
) -> dict:
    return {
        "number": number,
        "state": state,
        "draft": draft,
        "user": {"login": author},
        "labels": [{"name": lb} for lb in (labels or [])],
        "head": {
            "sha": head_sha,
            "ref": head_ref,
            "repo": {"full_name": head_repo},
        },
        "base": {
            "ref": base_ref,
            "repo": {"full_name": REPO},
        },
    }


EXPECTED_REQUIRED_CHECKS = (
    "macos-latest / py3.12",
    "ubuntu-latest / py3.14 forward-compat",
    "desktop / typecheck, vitest & build",
    "pr-governance / policy-and-evidence",
    "mutation-spot-check / gate",
)


def _all_green_checks(*, sourcery_concl: str = "success") -> list[dict]:
    assert am.REQUIRED_CHECKS == EXPECTED_REQUIRED_CHECKS
    runs = [
        {"id": idx + 1, "name": name, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}
        for idx, name in enumerate(EXPECTED_REQUIRED_CHECKS)
    ]
    runs.append({
        "id": 99,
        "name": "Sourcery review",
        "status": "completed",
        "conclusion": sourcery_concl,
        "app": {"slug": "sourcery-ai"},
    })
    return runs


def test_evaluate_auto_merge_allows_clean_t0_and_t1_cloud_prs() -> None:
    for files, want_tier in (
        (["desktop/tests/shared/repoRoot.test.ts"], "T0"),
        (["pipeline/acquire.py", "tests/test_acquire.py"], "T1"),
    ):
        dec = am.evaluate_auto_merge(
            pr=_pr(),
            repo=REPO,
            changed_files=files,
            check_runs=_all_green_checks(),
            review_threads=[{"id": "T1", "isResolved": True, "comments": {"nodes": []}}],
            reviews=[],
            merge_state_status="CLEAN",
        )
        assert dec.action == "merge_squash" and dec.effective_tier == want_tier


def test_evaluate_auto_merge_blocks_t2_t3_guards_and_untrusted_labels() -> None:
    # 即使 PR 误贴了 risk:T0 标签，本脚本按真实 changed_files 重算分级，仍硬拦截 T2/T3/守卫文件！
    for files, expected_tier in (
        (["pipeline/tts/runner.py"], "T2"),
        (["AGENTS.md"], "T2"),
        ([".agents/skills/cloud-dispatch/SKILL.md"], "T2"),
        (["tests/test_repo_guards.py"], "T2"),  # 守卫只紧不松降为 T2，仍需人工审
        (["pipeline/approvals.py"], "T3"),
        (["scripts/cloud_auto_merge.py"], "T3"),
        ([".github/CODEOWNERS"], "T3"),
    ):
        dec = am.evaluate_auto_merge(
            pr=_pr(labels=["risk:T0"]),
            repo=REPO,
            changed_files=files,
            check_runs=_all_green_checks(),
            review_threads=[],
            reviews=[],
            merge_state_status="CLEAN",
        )
        assert dec.action == "blocked", f"{files} 绝不可自动合入"
        assert dec.effective_tier == expected_tier
        assert "tier_requires_human_approval" in dec.reason


def test_evaluate_auto_merge_checks_l2_threads_reviews_labels_and_branch_state() -> None:
    # 1. 本地维护者 PR 未显式贴 auto-merge 标签 -> skip（防误合本地在审 PR）
    assert am.evaluate_auto_merge(
        pr=_pr(author="songhuiming2007-coder", head_ref="local/my-fix"),
        repo=REPO,
        changed_files=["tests/test_acquire.py"],
        check_runs=_all_green_checks(),
        review_threads=[],
        reviews=[],
        merge_state_status="CLEAN",
    ).action == "skip"

    # 本地维护者 PR 显式贴 auto-merge 且属 T0 -> 放行
    assert am.evaluate_auto_merge(
        pr=_pr(author="songhuiming2007-coder", head_ref="local/my-fix", labels=["auto-merge"]),
        repo=REPO,
        changed_files=["tests/test_acquire.py"],
        check_runs=_all_green_checks(),
        review_threads=[],
        reviews=[],
        merge_state_status="CLEAN",
    ).action == "merge_squash"

    # 2. fork PR / Draft PR / 非 main 目标分支 -> skip
    for bad_pr in (
        _pr(head_repo="fork-user/anime-video-agent"),
        _pr(draft=True),
        _pr(base_ref="dev"),
    ):
        assert am.evaluate_auto_merge(
            pr=bad_pr,
            repo=REPO,
            changed_files=["tests/test_acquire.py"],
            check_runs=_all_green_checks(),
            review_threads=[],
            reviews=[],
            merge_state_status="CLEAN",
        ).action == "skip"

    # 3. 阻断标签（needs-l2-review / stitch:escalate-local / do-not-merge / human-takeover）-> blocked
    for lb in ("needs-l2-review", "stitch:escalate-local", "do-not-merge", "human-takeover"):
        dec = am.evaluate_auto_merge(
            pr=_pr(labels=[lb]),
            repo=REPO,
            changed_files=["tests/test_acquire.py"],
            check_runs=_all_green_checks(),
            review_threads=[],
            reviews=[],
            merge_state_status="CLEAN",
        )
        assert dec.action == "blocked" and lb in dec.reason

    # 4. 缺任一必检或 Sourcery 未完成 -> wait；Sourcery 被跳过 -> blocked
    assert am.evaluate_auto_merge(
        pr=_pr(),
        repo=REPO,
        changed_files=["tests/test_acquire.py"],
        check_runs=_all_green_checks()[:-1],
        review_threads=[],
        reviews=[],
        merge_state_status="CLEAN",
    ).action == "wait"

    assert am.evaluate_auto_merge(
        pr=_pr(),
        repo=REPO,
        changed_files=["tests/test_acquire.py"],
        check_runs=_all_green_checks(sourcery_concl="skipped"),
        review_threads=[],
        reviews=[],
        merge_state_status="CLEAN",
    ).action == "blocked"

    # 5. 存在任意未解行内评审线程（哪怕仅 1 条 Low 级）或生效 CHANGES_REQUESTED -> blocked
    dec_thread = am.evaluate_auto_merge(
        pr=_pr(),
        repo=REPO,
        changed_files=["tests/test_acquire.py"],
        check_runs=_all_green_checks(),
        review_threads=[{"id": "T-low", "isResolved": False, "comments": {"nodes": []}}],
        reviews=[],
        merge_state_status="CLEAN",
    )
    assert dec_thread.action == "blocked" and dec_thread.unresolved_threads == 1

    dec_cr = am.evaluate_auto_merge(
        pr=_pr(),
        repo=REPO,
        changed_files=["tests/test_acquire.py"],
        check_runs=_all_green_checks(),
        review_threads=[],
        reviews=[{"id": "r1", "state": "CHANGES_REQUESTED", "body": "fix", "author": {"login": "songhuiming2007-coder"}}],
        merge_state_status="CLEAN",
    )
    assert dec_cr.action == "blocked" and "changes_requested_active" in dec_cr.reason

    # 6. 分支状态 BEHIND -> request_branch_sync；DIRTY -> blocked；UNKNOWN -> wait
    assert am.evaluate_auto_merge(
        pr=_pr(),
        repo=REPO,
        changed_files=["tests/test_acquire.py"],
        check_runs=_all_green_checks(),
        review_threads=[],
        reviews=[],
        merge_state_status="BEHIND",
    ).action == "request_branch_sync"

    assert am.evaluate_auto_merge(
        pr=_pr(),
        repo=REPO,
        changed_files=["tests/test_acquire.py"],
        check_runs=_all_green_checks(),
        review_threads=[],
        reviews=[],
        merge_state_status="DIRTY",
    ).action == "blocked"

    assert am.evaluate_auto_merge(
        pr=_pr(),
        repo=REPO,
        changed_files=["tests/test_acquire.py"],
        check_runs=_all_green_checks(),
        review_threads=[],
        reviews=[],
        merge_state_status="UNKNOWN",
    ).action == "wait"


def test_parse_sync_main_state_ignores_non_bot_comments() -> None:
    st = am.parse_sync_main_state([
        {"id": 10, "user": {"login": "random-user"}, "body": f"<!-- ava-cloud-sync-main sha={SHA} count=9 -->"},
        {"id": 20, "user": {"login": bridge.BRIDGE_BOT_LOGIN}, "body": f"<!-- ava-cloud-sync-main sha={SHA} count=1 -->"},
    ])
    assert st == {"comment_id": 20, "last_sha": SHA, "count": 1}


def test_fetch_pr_merge_gql_retries_unknown_merge_state(monkeypatch) -> None:
    states = iter(["UNKNOWN", "UNKNOWN", "BEHIND"])
    sleeps: list[float] = []

    monkeypatch.setattr(
        bridge,
        "_fetch_pr_graphql",
        lambda _repo, _num: {"headRefOid": SHA, "mergeStateStatus": next(states)},
    )
    monkeypatch.setattr(am.time, "sleep", lambda sec: sleeps.append(sec))

    res = am._fetch_pr_merge_gql(REPO, 15, max_unknown_retries=3, retry_delay_seconds=1.5)
    assert res["mergeStateStatus"] == "BEHIND"
    assert sleeps == [1.5, 1.5]
