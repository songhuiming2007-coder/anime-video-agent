"""L2 AI 审查看门狗脚本 `scripts/l2_watchdog.py` 的全边界单元测试与反假绿检验。"""

from __future__ import annotations

import json
from pathlib import Path

from scripts import l2_watchdog as wd


def _run(
    slug: str,
    *,
    name: str = "Review",
    status: str = "completed",
    conclusion: str | None = "skipped",
    title: str = "",
    run_id: int = 1,
) -> dict:
    return {
        "id": run_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "app": {"slug": slug},
        "output": {"title": title},
    }


def _pr(
    number: int,
    *,
    state: str = "open",
    draft: bool = False,
    head_sha: str = "39c5b758c214682d4d72f6ca0846054cede8fd7f",
    head_repo: str | None = "songhuiming2007-coder/anime-video-agent",
    base_repo: str = "songhuiming2007-coder/anime-video-agent",
) -> dict:
    return {
        "number": number,
        "state": state,
        "draft": draft,
        "head": {
            "sha": head_sha,
            "repo": {"full_name": head_repo} if head_repo is not None else None,
        },
        "base": {
            "repo": {"full_name": base_repo},
        },
    }


def test_evaluate_l2_check_runs_all_decision_states() -> None:
    # 1. 仅受信任 L2 应用跳过 -> needs_l2_review（忽略 github-actions 的 success）
    d_skip = wd.evaluate_l2_check_runs([
        _run("github-actions", name="macos-latest / py3.12", conclusion="success", run_id=10),
        _run("coderabbitai", name="CodeRabbit", conclusion="skipped", title="Review skipped: Bot user detected", run_id=11),
    ])
    assert d_skip.status == "needs_l2_review"
    assert len(d_skip.skipped_runs) == 1
    assert d_skip.skipped_runs[0]["app"] == "coderabbitai"
    assert d_skip.skipped_runs[0]["title"] == "Review skipped: Bot user detected"

    # 2. 一个跳过、另一个 L2 仍在运行 -> pending（静默等待，不误贴标签）
    d_pending = wd.evaluate_l2_check_runs([
        _run("coderabbitai", name="CodeRabbit", conclusion="skipped", title="Bot user detected", run_id=11),
        _run("sourcery-ai", name="Sourcery review", status="in_progress", conclusion=None, run_id=12),
    ])
    assert d_pending.status == "pending"
    assert any("sourcery-ai" in p for p in d_pending.pending_apps)

    # 3. 任一受信任 L2 完成 success 或 failure -> reviewed（即使另一个跳过或处于 queued）
    d_ok = wd.evaluate_l2_check_runs([
        _run("coderabbitai", name="CodeRabbit", conclusion="skipped", title="Bot user detected", run_id=11),
        _run("sourcery-ai", name="Sourcery review", conclusion="success", title="Sourcery review completed", run_id=12),
    ])
    assert d_ok.status == "reviewed"
    assert d_ok.reviewed_by == ["sourcery-ai (Sourcery review: success)"]

    d_fail = wd.evaluate_l2_check_runs([
        _run("cubic-dev-ai", name="cubic", conclusion="failure", title="2 blocking issues found", run_id=13),
    ])
    assert d_fail.status == "reviewed"
    assert d_fail.reviewed_by == ["cubic-dev-ai (cubic: failure)"]

    # 4. 全部非成功结束类型（含 startup_failure）必报 needs_l2_review
    for concl in ("skipped", "neutral", "cancelled", "timed_out", "action_required", "stale", "startup_failure"):
        dec = wd.evaluate_l2_check_runs([_run("sourcery-ai", name="Sourcery review", conclusion=concl, title=f"t-{concl}")])
        assert dec.status == "needs_l2_review", f"conclusion={concl!r} 必须触发 needs_l2_review"

    # 5. 同一 (app, name) 多次运行必须按最新 id 判定：
    #    - 较旧卡死的 in_progress 不得压制较新的 skipped
    #    - 较旧的 skipped 被较新的 in_progress 替代时仍应等待 pending
    #    - 多次跳过/重跑只保留最新一条，不重复刷屏
    d_stuck_old = wd.evaluate_l2_check_runs([
        _run("coderabbitai", name="CodeRabbit", status="in_progress", conclusion=None, run_id=100),
        _run("coderabbitai", name="CodeRabbit", status="completed", conclusion="skipped", title="new skip", run_id=200),
    ])
    assert d_stuck_old.status == "needs_l2_review"
    assert len(d_stuck_old.skipped_runs) == 1 and d_stuck_old.skipped_runs[0]["title"] == "new skip"

    d_rerun_pending = wd.evaluate_l2_check_runs([
        _run("coderabbitai", name="CodeRabbit", status="completed", conclusion="skipped", title="old skip", run_id=100),
        _run("coderabbitai", name="CodeRabbit", status="in_progress", conclusion=None, run_id=200),
    ])
    assert d_rerun_pending.status == "pending"

    d_dedup = wd.evaluate_l2_check_runs([
        _run("coderabbitai", name="CodeRabbit", conclusion="skipped", title="old reason", run_id=100),
        _run("coderabbitai", name="CodeRabbit", conclusion="skipped", title="new reason", run_id=200),
    ])
    assert d_dedup.status == "needs_l2_review"
    assert len(d_dedup.skipped_runs) == 1
    assert d_dedup.skipped_runs[0]["title"] == "new reason"

    d_rev_dedup = wd.evaluate_l2_check_runs([
        _run("sourcery-ai", name="Sourcery review", conclusion="failure", run_id=100),
        _run("sourcery-ai", name="Sourcery review", conclusion="success", run_id=200),
    ])
    assert d_rev_dedup.status == "reviewed"
    assert d_rev_dedup.reviewed_by == ["sourcery-ai (Sourcery review: success)"]

    # 6. 仅有非受信任 App（如 github-actions）-> noop
    d_noop = wd.evaluate_l2_check_runs([
        _run("github-actions", name="tests", conclusion="success", run_id=1),
        _run("other-bot", name="lint", conclusion="skipped", run_id=2),
    ])
    assert d_noop.status == "noop"


def test_plan_pr_sync_actions_idempotency_and_zero_noise() -> None:
    sha = "39c5b758c214682d4d72f6ca0846054cede8fd7f"
    d_need = wd.L2Decision(
        status="needs_l2_review",
        skipped_runs=[{"app": "coderabbitai", "name": "CodeRabbit", "conclusion": "skipped", "title": "Bot user detected"}],
    )
    d_rev = wd.L2Decision(status="reviewed", reviewed_by=["sourcery-ai (Sourcery review: success)"])

    # 首次跳过 -> 建/贴标签 + POST 新评论
    p1 = wd.plan_pr_sync_actions(d_need, current_labels=["risk:T0"], existing_comment_id=None, head_sha=sha)
    assert p1["ensure_label"] is True and p1["add_label"] is True and p1["remove_label"] is None
    assert p1["comment_op"] == "post" and p1["comment_body"] is not None

    # 再次跳过且已有标签/评论 -> 不重复贴标签，只 PATCH 既有评论
    p2 = wd.plan_pr_sync_actions(d_need, current_labels=["risk:T0", "needs-l2-review"], existing_comment_id=99, head_sha=sha)
    assert p2["ensure_label"] is True and p2["add_label"] is False
    assert p2["comment_op"] == "patch" and p2["comment_id"] == 99

    # 审查完成且曾被标记 -> 移除标签 + PATCH 为绿灯（含大小写不敏感匹配）
    p3 = wd.plan_pr_sync_actions(d_rev, current_labels=["risk:T0", "Needs-L2-Review"], existing_comment_id=99, head_sha=sha)
    assert p3["remove_label"] == "Needs-L2-Review" and p3["add_label"] is False
    assert p3["comment_op"] == "patch" and p3["comment_id"] == 99 and "✅" in str(p3["comment_body"])

    # 正常首轮即通过的 PR（无标签无旧评论）-> 零噪声（既不删标签也不发评论）
    p4 = wd.plan_pr_sync_actions(d_rev, current_labels=["risk:T0"], existing_comment_id=None, head_sha=sha)
    assert p4["remove_label"] is None and p4["comment_op"] == "none" and p4["comment_body"] is None

    # pending / noop -> 全空操作
    for st in ("pending", "noop"):
        p5 = wd.plan_pr_sync_actions(wd.L2Decision(status=st), current_labels=["needs-l2-review"], existing_comment_id=99, head_sha=sha)
        assert p5["ensure_label"] is False and p5["add_label"] is False and p5["remove_label"] is None and p5["comment_op"] == "none"


def test_filter_target_prs_blocks_draft_closed_stale_and_forks() -> None:
    repo = "songhuiming2007-coder/anime-video-agent"
    sha = "39c5b758c214682d4d72f6ca0846054cede8fd7f"
    prs = [
        _pr(2, state="open", draft=False, head_sha=sha, head_repo=repo),                     # valid
        _pr(3, state="open", draft=True, head_sha=sha, head_repo=repo),                      # draft -> skip
        _pr(4, state="closed", draft=False, head_sha=sha, head_repo=repo),                   # closed -> skip
        _pr(5, state="open", draft=False, head_sha="0000000000000000000000000000000000000000", head_repo=repo),  # stale -> skip
        _pr(6, state="open", draft=False, head_sha=sha, head_repo="attacker/anime-video-agent"),  # fork -> skip
        _pr(7, state="open", draft=False, head_sha=sha, head_repo=None),                     # deleted fork -> skip
        _pr(2, state="open", draft=False, head_sha=sha, head_repo=repo),                     # duplicate -> dedup
    ]
    got = wd.filter_target_prs(prs, head_sha=sha, repo=repo)
    assert [p["number"] for p in got] == [2]

    # 写前二次核验：PR HEAD 前移或转 Draft/关闭后必须返回 False 拒写
    assert wd.is_pr_still_target(_pr(2, state="open", draft=False, head_sha=sha, head_repo=repo), head_sha=sha, repo=repo) is True
    assert wd.is_pr_still_target(_pr(2, state="open", draft=False, head_sha="1111111111111111111111111111111111111111", head_repo=repo), head_sha=sha, repo=repo) is False
    assert wd.is_pr_still_target(_pr(2, state="open", draft=True, head_sha=sha, head_repo=repo), head_sha=sha, repo=repo) is False
    assert wd.is_pr_still_target(_pr(2, state="closed", draft=False, head_sha=sha, head_repo=repo), head_sha=sha, repo=repo) is False
    assert wd.is_pr_still_target(None, head_sha=sha, repo=repo) is False


def test_pagination_comment_rendering_sanitization_and_cli(tmp_path: Path, capsys) -> None:
    # 分页展平：check-runs 对象数组 + 列表嵌套数组 + HTML/Markdown 链接转义
    paginated_runs = [
        {
            "total_count": 2,
            "check_runs": [
                _run(
                    "coderabbitai",
                    name="CodeRabbit",
                    conclusion="skipped",
                    title="Bot `user` [click](https://evil.example) <a href='x'>x</a>\n@everyone <!-- fake -->",
                    run_id=1,
                )
            ],
        },
        {"total_count": 2, "check_runs": [_run("sourcery-ai", name="Sourcery review", conclusion="timed_out", title="Quota", run_id=2)]},
    ]
    flat_runs = wd.flatten_paginated_check_runs(paginated_runs)
    assert len(flat_runs) == 2

    dec = wd.evaluate_l2_check_runs(flat_runs)
    assert dec.status == "needs_l2_review"
    comment = wd.render_watchdog_comment(dec, head_sha="39c5b758c214682d4d72f6ca0846054cede8fd7f")
    assert comment is not None
    assert comment.startswith(wd.WATCHDOG_COMMENT_MARKER)
    assert "`39c5b758`" in comment
    assert "@coderabbitai review" in comment and "@sourcery-ai review" in comment
    assert "@everyone" not in comment and "<!-- fake -->" not in comment
    assert "[click](" not in comment and r"\[click\]" in comment
    assert "<a " not in comment and "&lt;a " in comment
    assert wd.NEEDS_L2_LABEL in comment

    # resolved 评论渲染 + pending/noop 返回 None
    ok_comment = wd.render_watchdog_comment(
        wd.L2Decision(status="reviewed", reviewed_by=["sourcery-ai (Sourcery review: success)"]),
        head_sha="39c5b758c214682d4d72f6ca0846054cede8fd7f",
    )
    assert ok_comment is not None and ok_comment.startswith(wd.WATCHDOG_COMMENT_MARKER) and "sourcery-ai" in ok_comment
    assert wd.render_watchdog_comment(wd.L2Decision(status="pending"), head_sha="39c5b758") is None
    assert wd.render_watchdog_comment(wd.L2Decision(status="noop"), head_sha="39c5b758") is None

    # 评论查找仅认 github-actions[bot]，忽略普通参与者引用 watchdog marker（防 403 / 覆写用户评论）
    bot = {"login": "github-actions[bot]"}
    human = {"login": "songhuiming2007-coder"}
    comments = wd.flatten_paginated_list([
        [{"id": 10, "user": human, "body": "normal"}, {"id": 20, "user": bot, "body": f"{wd.WATCHDOG_COMMENT_MARKER}\nold"}],
        [
            {"id": 30, "user": bot, "body": f"{wd.WATCHDOG_COMMENT_MARKER}\nlatest"},
            {"id": 40, "user": human, "body": f"quoting {wd.WATCHDOG_COMMENT_MARKER}"},
        ],
    ])
    assert wd.find_watchdog_comment_id(comments) == 30
    assert wd.find_watchdog_comment_id([{"id": 41, "user": human, "body": f"{wd.WATCHDOG_COMMENT_MARKER}\nspoof"}]) is None
    assert wd.find_watchdog_comment_id([{"id": 42, "body": f"{wd.WATCHDOG_COMMENT_MARKER}\nno-user"}]) is None
    assert wd.find_watchdog_comment_id([{"id": 1, "user": bot, "body": "<!-- ava-pr-governance -->"}]) is None

    # CLI evaluate 端到端冒烟 + 非法 SHA 拦截
    runs_file = tmp_path / "runs.json"
    runs_file.write_text(json.dumps(paginated_runs), encoding="utf-8")
    assert wd.main(["evaluate", "--check-runs", str(runs_file), "--head-sha", "39c5b758"]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["status"] == "needs_l2_review"
    assert wd.WATCHDOG_COMMENT_MARKER in cli_out["comment"]

    assert wd.main(["sync", "--repo", "owner/repo", "--head-sha", "not-a-sha;rm"]) == 2


def test_sync_single_pr_gh_aborts_on_stale_head_and_reads_fresh_labels(monkeypatch) -> None:
    repo = "songhuiming2007-coder/anime-video-agent"
    old_sha = "39c5b758c214682d4d72f6ca0846054cede8fd7f"
    new_sha = "1111111111111111111111111111111111111111"
    stale_pr = {**_pr(2, head_sha=old_sha, head_repo=repo), "labels": []}
    dec = wd.L2Decision(
        status="needs_l2_review",
        skipped_runs=[{"app": "coderabbitai", "name": "CodeRabbit", "conclusion": "skipped", "title": "skip"}],
    )

    # 1. 写前重查发现 HEAD 已前移 -> 立即中止，不发任何 label/comment 写请求
    calls: list[list[str]] = []

    class _FakeProc:
        def __init__(self, stdout: str) -> None:
            self.stdout = stdout

    def fake_gh_stale(args: list[str], *, input_text: str | None = None):
        calls.append(args)
        assert args == ["api", f"repos/{repo}/pulls/2"]
        return _FakeProc(json.dumps({**_pr(2, head_sha=new_sha, head_repo=repo), "labels": []}))

    monkeypatch.setattr(wd, "_run_gh", fake_gh_stale)
    msg = wd._sync_single_pr_gh(repo, stale_pr, dec, head_sha=old_sha)
    assert "skipped" in msg and len(calls) == 1

    # 2. 写前重查 HEAD 一致且已有 needs-l2-review 标签 + 既有 bot 评论 -> 不重复 add-label，只 PATCH bot 评论
    calls2: list[list[str]] = []

    def fake_gh_fresh(args: list[str], *, input_text: str | None = None):
        calls2.append(args)
        if args == ["api", f"repos/{repo}/pulls/2"]:
            return _FakeProc(json.dumps({**_pr(2, head_sha=old_sha, head_repo=repo), "labels": [{"name": "needs-l2-review"}]}))
        if args[:2] == ["api", f"repos/{repo}/issues/2/comments"]:
            return _FakeProc(json.dumps([[
                {"id": 77, "user": {"login": "github-actions[bot]"}, "body": f"{wd.WATCHDOG_COMMENT_MARKER}\nprev"},
                {"id": 88, "user": {"login": "someone"}, "body": f"{wd.WATCHDOG_COMMENT_MARKER}\nquote"},
            ]]))
        return _FakeProc("{}")

    monkeypatch.setattr(wd, "_run_gh", fake_gh_fresh)
    msg2 = wd._sync_single_pr_gh(repo, stale_pr, dec, head_sha=old_sha)
    assert "patched comment 77" in msg2
    assert not any("--add-label" in c for c in calls2)
    assert any(c[:4] == ["api", "-X", "PATCH", f"repos/{repo}/issues/comments/77"] for c in calls2)
