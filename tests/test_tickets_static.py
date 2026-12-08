"""D82 §4.6：工单目录永不进 git（仓库公开，工单含输出原文、本机路径与期名）。

静态两条跑在真实仓库里：`.gitignore` 覆盖 `tickets/`，且 `tickets/` 下没有任何已跟踪文件。
运行时那道闸（`pipeline.tickets` 写盘前 `git check-ignore`）在 tests/test_tickets.py。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from pipeline import tickets

REPO = Path(__file__).resolve().parent.parent


def test_gitignore覆盖tickets目录() -> None:
    r = subprocess.run(["git", "-C", str(REPO), "check-ignore", "-q", "tickets/T-x.md"], check=False)
    assert r.returncode == 0, "tickets/ 没被 .gitignore 覆盖（应有 /tickets/ 一行）"


def test_gitignore覆盖tickets归档目录() -> None:
    r = subprocess.run(["git", "-C", str(REPO), "check-ignore", "-q", "tickets/archive/T-x.md"], check=False)
    assert r.returncode == 0, "tickets/archive/ 没被 .gitignore 覆盖（应由 /tickets/ 整树覆盖）"


def test_tickets目录下没有已跟踪文件() -> None:
    r = subprocess.run(["git", "-C", str(REPO), "ls-files", "tickets"], capture_output=True, text=True, check=True)
    assert r.stdout == ""


def test_本机活跃工单零解析失败且零状态漂移() -> None:
    """本机存在活跃工单时，必须全部可解析且无头尾状态/复现漂移（CI 空目录 0 份自然通过）。"""
    problems: list[str] = []
    for rec in tickets.scan_tickets(REPO, include_archived=False):
        if rec.info is None:
            problems.append(f"{rec.path.name}: 解析失败（{'；'.join(rec.warnings)}）")
        elif rec.warnings:
            problems.append(f"{rec.info.id}: {'；'.join(rec.warnings)}")
    assert not problems, "发现不规范或状态漂移的活跃工单（请用 tickets close / reopen 修正）：\n" + "\n".join(problems)
