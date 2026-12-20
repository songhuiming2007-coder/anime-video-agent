"""ava 统一 CLI 宿主、REPL 交互与工序调度器（Spec §2.3, §2.4, §2.6）。

注意（2026-10-10）：本模块不止是人的终端入口——desktop 的 spawner 直接 spawn 裸形态
子命令（`python -m pipeline.agent.cli <期> /approvals` 等），protocol/tools/session 也从这里
import 共享函数（resolve_episode_target / get_episodes_list / check_code_freeze 等）。
删除前先查 import 面；整洁方向是把共享函数下移进零依赖叶子模块（先例：candidates.py），
挪完本模块自然只剩 CLI 壳、名字就对了。
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator

if TYPE_CHECKING:   # 只给类型注解用；运行时仍在用到处局部 import，行为不变
    from pipeline.agent.assembly import SessionContextTracker

from pipeline import paths
from pipeline import project as project_mod
from pipeline.agent.resolver import scope_of
from pipeline.agent.scopes import get_scopes_dir, load_scope
from pipeline.agent.session import (
    CRITICAL_TOOLS,
    AgentSession,
    HumanAnswer,
    SESSION_ALLOW_DECISION,
    HumanRequest,
    SessionHost,
    prepare_resume,
    prompt_for,
    resume_idea,
    review_tool_call,
)
from pipeline.agent.session_log import (
    IDEA_DIR,
    LOG_NAME,
    DataUnreachable,
    EpisodeLease,
    SessionLocked,
    SessionLogBroken,
    acquire_idea_lease,
    list_sessions,
    move_session_to_trash,
    parse_lines,
    purge_trash_file,
    read_log,
    restore_trash_file,
    resume_target,
    session_admin_lock,
    split_by_sid,
)
from pipeline.agent.status_card import (
    build_status_card,
    log_approval_decision,
    render_approval_card,
)
from pipeline.agent.tools import resolve_episode_dir, resolve_project_dir, run_pipeline
from pipeline.approvals import HUMAN_STOPS, human_stop_of
from pipeline.project import EpisodeTree, ProjectEntry, classify_dir, get_episode_tree  # noqa: F401  （D81：以原名再导出）
from pipeline.status import EpisodeStatus, format_status, inspect_episode

# 选期与子命令共用的关键词唯一真源（Spec §2.4）
IDEA_KEYWORD = "idea"


def check_code_freeze() -> bool:
    """检查 pipeline/ 源码是否存在未提交改动（Spec §2.4 Code Freeze 护栏）。

    git 命令失败或有修改时打印 WARN 横幅，绝不静默放行（B4-r6）。
    """
    try:
        res = subprocess.run(
            ["git", "status", "--porcelain", "--", "pipeline/"],
            cwd=paths.ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0 or res.stdout.strip():
            print("\n" + "=" * 68, file=sys.stderr)
            print("⚠️  [CODE FREEZE WARN] pipeline/ 源码存在未提交改动或 git 检查异常！", file=sys.stderr)
            print("   制片流水线应处于代码冻结保护状态，严禁私自修改 pipeline 源码。", file=sys.stderr)
            if res.stdout.strip():
                print("   改动文件清单:\n" + res.stdout.strip(), file=sys.stderr)
            print("=" * 68 + "\n", file=sys.stderr)
            return False
        return True
    except Exception as exc:
        print(f"\n⚠️  [CODE FREEZE WARN] 无法检查 git 状态: {exc}\n", file=sys.stderr)
        return False


def record_human_time(ep_dir: Path, stop: str, entered_at: float, left_at: float,
                      *, source: str | None = None) -> float:
    """记录人类停机点墙钟时间（Spec §2.6 追加式写入 human_time.json），返回本段分钟数。

    `source`（Spec 11 §3.2）：桌面端条目传 `"desktop"`，终端条目不传——下游消费
    只读 `minutes`/`stop`，形状兼容；不传时落盘字节与从前完全一致。
    """
    # Spec §7.4 / §4: scout 条目小于 0.1 分钟（6 秒）噪音过滤不落盘（连敲等噪音）
    if stop == "scout" and (left_at - entered_at) / 60.0 < 0.1:
        return 0.0

    minutes = round((left_at - entered_at) / 60.0, 2)
    ht_path = ep_dir / "human_time.json"
    records: list[dict] = []
    if ht_path.exists():
        try:
            records = json.loads(ht_path.read_text(encoding="utf-8"))
            if not isinstance(records, list):
                records = []
        except Exception:
            records = []

    entry = {
        "stop": stop,
        "entered_at": datetime.fromtimestamp(entered_at).isoformat(),
        "left_at": datetime.fromtimestamp(left_at).isoformat(),
        "minutes": max(0.0, minutes),
    }
    if source:
        entry["source"] = source
    records.append(entry)
    paths.atomic_write(ht_path, json.dumps(records, ensure_ascii=False, indent=2) + "\n")
    return max(0.0, minutes)


def park_stop_of(current_step: str) -> str | None:
    """REPL 停留记账用的停机点：03.5 的墙钟由 /voice 自己记，此处排除以免双记。"""
    stop = human_stop_of(current_step)
    return None if stop == "03.5" else stop


def _print_pending_approvals(
    ep_dir: Path,
    displayed_ids: dict[str, str] | None = None,
) -> None:
    """打印当期挂起的停机点审批对象（REPL 与裸形态 /approvals 共用）。"""
    from pipeline import approvals

    pendings = approvals.list_pending(ep_dir)
    if not pendings:
        print("[approvals] 当前无挂起的停机点审批对象。")
        return
    for item in pendings:
        if displayed_ids is not None:
            displayed_ids[item.type] = item.approval_id
        arts = ", ".join(a.path for a in item.artifacts) or "无"
        opts = "/".join(item.options)
        note_suffix = f" | {item.note}" if item.note else ""
        print(
            f"[pending] {item.approval_id} | 停机点: {item.type} | "
            f"创建: {item.created_at} | 产物: {arts} | 可选项: {opts}{note_suffix}"
        )


def _sync_repl_displayed_approval(
    ep_dir: Path,
    status: EpisodeStatus,
    displayed_ids: dict[str, str],
) -> None:
    """REPL 每轮比对 ensure_pending 返回值与本会话已展示 id，打印更新提示（Spec 3 §4.2 R-1）。"""
    from pipeline import approvals

    ensured = approvals.ensure_pending(ep_dir, status)
    if ensured is None:
        return
    old_id = displayed_ids.get(ensured.type)
    if old_id is None:
        print(f"[approvals] {ensured.type} 待审批已更新：{ensured.approval_id}")
        displayed_ids[ensured.type] = ensured.approval_id
    elif old_id != ensured.approval_id:
        print(
            f"[approvals] {ensured.type} 待审批已更新：{ensured.approval_id}"
            f"（产物已变更，旧 {old_id} 作废）"
        )
        displayed_ids[ensured.type] = ensured.approval_id


def _resolve_repl_approval_id(
    stop: str,
    explicit_id: str | None,
    displayed_ids: dict[str, str],
) -> str:
    """REPL 不带 --id 时只做 stop -> 本会话最近展示过 id 的映射，不判断对象状态（Spec 3 §4.2 R-1 / R7-1）。"""
    from pipeline.approvals import ApprovalError

    if explicit_id is not None:
        return explicit_id
    resolved = displayed_ids.get(stop)
    if resolved is None:
        raise ApprovalError(f"停机点 {stop} 尚未在本会话展示，请先 /approvals")
    return resolved


def _consume_one_shlex_token(text: str) -> tuple[str, str]:
    """从 text 开头按 POSIX shlex 规则取一个 token，并返回 (token, 剩余整行原文)。"""
    s = text.lstrip(" \t")
    if not s:
        raise ValueError("missing token")
    i = 0
    n = len(s)
    in_single = False
    in_double = False
    escaped = False
    while i < n:
        ch = s[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if ch in (" ", "\t") and not in_single and not in_double:
            break
        i += 1
    if in_single or in_double or escaped:
        raise ValueError("unclosed quote or escape")
    raw_token = s[:i]
    parsed = shlex.split(raw_token)
    if len(parsed) != 1:
        raise ValueError("invalid token")
    rest = s[i:].lstrip(" \t")
    return (parsed[0], rest)


def _parse_repl_approve(line: str) -> tuple[str, str | None, dict[str, str] | None]:
    """解析 REPL `/approve <stop> [--id <approval_id>] [--cover <路径> --title <标题原文>]`。

    `--cover` / `--title` 仅 09 接受、两个都要给（S3-R12）；`--cover` 后取 shlex 单 token
    （含空格的路径用引号包住），`--title` 之后取整行原文（同 C.3 的 problem 口径）。
    """
    cmd, rest = _consume_one_shlex_token(line)
    if cmd != "/approve":
        raise ValueError("invalid command")
    stop, rest = _consume_one_shlex_token(rest)
    if stop not in HUMAN_STOPS:
        raise ValueError("invalid stop")

    approval_id: str | None = None
    if rest:
        token, after = _consume_one_shlex_token(rest)
        if token == "--id":
            approval_id, rest = _consume_one_shlex_token(after)
            if not approval_id.strip():
                raise ValueError("empty approval_id")

    finalize: dict[str, str] | None = None
    if rest:
        if stop != "09":
            raise ValueError("invalid /approve syntax")
        token, after = _consume_one_shlex_token(rest)
        if token == "--cover":
            cover, rest2 = _consume_one_shlex_token(after)
            if not cover.strip():
                raise ValueError("empty cover")
            token2, title = _consume_one_shlex_token(rest2)
            if token2 != "--title" or not title.strip():
                raise ValueError("missing --title")
            finalize = {"cover": cover, "title": title}
        elif token == "--title":
            # 也兼容 `--title <标题…> --cover <路径>` 顺序，标题按原文保留（与 `--cover ... --title ...` 语义对称）
            m_cov = re.search(r"(?:^|\s)--cover(?:\s+|$)", after)
            if not m_cov:
                raise ValueError("missing --cover")
            title = after[: m_cov.start()].strip()
            if not title:
                raise ValueError("empty title")
            cover, leftover = _consume_one_shlex_token(after[m_cov.end() :])
            if not cover.strip() or leftover.strip():
                raise ValueError("invalid --cover")
            finalize = {"cover": cover, "title": title}
        else:
            raise ValueError("invalid /approve syntax")
    return (stop, approval_id, finalize)


def _parse_repl_reject(line: str) -> tuple[str, str | None, str, str]:
    """解析 REPL `/reject <stop> [--id <approval_id>] <哪段> <问题…>`（Spec 3 §4.2 C.3）。

    --id 仅在 stop 之后的固定位置识别；target 用 shlex 取一个 token，
    problem 取 target 之后的整行原文（不压缩空格、不剥引号）。
    """
    shlex.split(line)
    cmd, rest = _consume_one_shlex_token(line)
    if cmd != "/reject":
        raise ValueError("invalid command")
    stop, rest = _consume_one_shlex_token(rest)
    if stop not in HUMAN_STOPS:
        raise ValueError("invalid stop")
    approval_id: str | None = None
    next_tok, after_next = _consume_one_shlex_token(rest)
    if next_tok == "--id":
        approval_id, rest = _consume_one_shlex_token(after_next)
        if not approval_id.strip():
            raise ValueError("empty approval_id")
        target, problem = _consume_one_shlex_token(rest)
    else:
        target, problem = next_tok, after_next
    if not target.strip() or not problem.strip():
        raise ValueError("empty target or problem")
    return (stop, approval_id, target, problem)


def _handle_repl_approve(
    ep_dir: Path,
    line: str,
    displayed_ids: dict[str, str],
) -> int:
    """执行 REPL `/approve` 命令，返回契约状态码（0=成功，1=ApprovalError，2=用法错误）。"""
    from pipeline import approvals
    from pipeline.approvals import ApprovalError

    try:
        stop, explicit_id, finalize = _parse_repl_approve(line)
    except ValueError:
        print(
            "[ERROR] 用法: /approve <02.5|03.5|05|09> [--id <approval_id>] "
            "[--cover <07-cover 相对路径> --title <标题>]（cover/title 仅 09，两个都要给）",
            file=sys.stderr,
        )
        return 2

    try:
        target_id = _resolve_repl_approval_id(stop, explicit_id, displayed_ids)
        # 交互终端下批准 05：若对象仍处于待批准且尚未生成解封物，自动补跑 review --approve（与桌面端一步批准一致）
        if stop == "05" and sys.stdin.isatty():
            obj = approvals.get(target_id, ep_dir)
            if obj is not None and obj.status == approvals.ApprovalStatus.PENDING and not approvals.gate_valid(ep_dir, "05"):
                from pipeline import review as review_mod

                try:
                    review_mod.approve(ep_dir)
                except SystemExit as exc:
                    if exc.code not in (0, None):
                        print(f"[ERROR] 自动批准排片失败：{exc}", file=sys.stderr)
                        return 1
        res = approvals.approve(
            ep_dir,
            stop,  # type: ignore[arg-type]
            approval_id=target_id,
            source="repl",
            finalize=finalize,
            before_gate=_make_025_before_gate(stop),
        )
        print(f"[OK] 已批准 {res.type} ({res.approval_id})")
        return 0
    except ApprovalError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


def _handle_repl_reject(
    ep_dir: Path,
    line: str,
    displayed_ids: dict[str, str],
) -> int:
    """执行 REPL `/reject` 命令，返回契约状态码（0=成功，1=ApprovalError，2=用法错误）。"""
    from pipeline import approvals
    from pipeline.approvals import ApprovalError

    try:
        stop, explicit_id, target, problem = _parse_repl_reject(line)
    except ValueError:
        print(
            "[ERROR] 用法: /reject <02.5|03.5|05|09> [--id <approval_id>] <哪段> <问题...>",
            file=sys.stderr,
        )
        return 2

    try:
        target_id = _resolve_repl_approval_id(stop, explicit_id, displayed_ids)
        res = approvals.reject(
            ep_dir,
            stop,  # type: ignore[arg-type]
            {"target": target, "problem": problem},
            approval_id=target_id,
            source="repl",
        )
        print(f"[OK] 已驳回 {res.type} ({res.approval_id}) → _agent/approval_feedback.md")
        return 0
    except ApprovalError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


def run_voice_session(ep_dir: Path) -> int:
    """03.5 停机点墙钟记账包装（Spec §2.6）。

    顺听正常走完才记账：起不来（没稿）或中途异常退出的默认不写，避免留下假读数。
    """
    if not (ep_dir / "02-script.md").exists():
        return run_voice_loop(ep_dir)
    started = time.time()
    code = run_voice_loop(ep_dir)
    minutes = record_human_time(ep_dir, "03.5", started, time.time())
    print(f"[人时] 停机点 03.5 墙钟 {minutes:.1f} 分钟 → human_time.json")
    return code


def get_episodes_list(root: Path | None = None) -> tuple[list[Path], int]:
    """获取所有期目录（企划成员平铺），排除 '.' 与 '_' 前缀，按 mtime 降序排列（Spec §2.3）。

    D81：由 `get_episode_tree`（`pipeline.project`，单一规则源）推导，返回值形状不变——
    普通期与各企划的成员（卷 / 合集期）平铺，供 `print_board`、交互选期等既有调用。
    root 可注入，便于测试与 LLM 工具（list_episodes）复用同一份扫描逻辑。
    """
    tree = get_episode_tree(root)
    visible = [*tree.plain, *(m for proj in tree.projects for m in proj.members)]
    visible.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return visible, tree.hidden_underscore


def _episode_display_key(ep: Path) -> str:
    """期展示键：企划卷显示 `<企划>/<卷>`，普通期显示目录名，避免不同企划同名卷混淆。"""
    try:
        rel = ep.resolve().relative_to((paths.ROOT / "data" / "episodes").resolve())
        return rel.as_posix()
    except ValueError:
        return ep.name


def _display_width(text: str) -> int:
    """估算终端等宽显示列宽（CJK 宽字符占 2 列，其余占 1 列）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _pad_cjk(text: str, width: int) -> str:
    pad = max(0, width - _display_width(text))
    return text + (" " * pad)


def print_board(episodes: list[Path], hidden_count: int = 0) -> None:
    """打印根目录看板（Spec §2.3 看板与人时读数）。"""
    from pipeline.status import publish_gaps

    print("\n" + "=" * 70)
    print("  anime-video-agent-ava 统一制片工作台 · 期看板")
    print("=" * 70)
    if not episodes:
        print("  [INFO] 暂无期目录。可用 'ava new <期号>' 创建新期，或输入 'idea' 开始选题讨论。")
        print("=" * 70)
        return

    name_col = max(24, min(36, max(_display_width(_episode_display_key(ep)) for ep in episodes) + 2))
    for i, ep in enumerate(episodes, 1):
        status = inspect_episode(ep)
        ep_label = _episode_display_key(ep)
        line = f" [{i:2d}] {_pad_cjk(ep_label, name_col)} | {status.current_step}"
        if status.is_blocked:
            if status.current_step.startswith("09") and not publish_gaps(ep):
                line += " [✅ 待发布]"
            else:
                line += " [🛑 停机点]"

        # 人时读数
        ht_file = ep / "human_time.json"
        ht_info = ""
        if ht_file.exists():
            try:
                ht_data = json.loads(ht_file.read_text(encoding="utf-8"))
                if isinstance(ht_data, list):
                    tot_m = sum(r.get("minutes", 0.0) for r in ht_data if isinstance(r, dict))
                    ht_info = f" | 人时: {tot_m:.1f}m"
            except Exception:
                pass
        line += ht_info
        print(line)

        # 打印告警
        for adv in status.advisories:
            print(f"      ⚠️  {adv}")

    if hidden_count > 0:
        print(f"\n  (已隐藏 {hidden_count} 个下划线验证/临时目录)")

    print("=" * 70)


def select_episode_interactive(episodes: list[Path]) -> Path | str | None:
    """交互选择期目录（Spec §2.3 输入语义：回车=1，数字=序号，字符串=期名或 `<企划>/<卷>`，idea=选题会话）。"""
    if not episodes:
        try:
            choice = input(f"暂无期目录 [{IDEA_KEYWORD}=选题会话]（直接回车或 q 退出）: ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        return IDEA_KEYWORD if choice == IDEA_KEYWORD else None

    while True:
        first_label = _episode_display_key(episodes[0])
        prompt = f"请选择期目录 [回车默认选 1: {first_label}, {IDEA_KEYWORD}=选题会话]（q 退出）: "
        try:
            choice = input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            return None

        if not choice:
            return episodes[0]

        if choice.lower() in ("q", "/quit", "quit", "exit"):
            return None

        if choice == IDEA_KEYWORD:
            return IDEA_KEYWORD

        if choice.isdigit():
            idx = int(choice)
            if 1 <= idx <= len(episodes):
                return episodes[idx - 1]
            print(f"[ERROR] 输入序号超限 (1..{len(episodes)})，请重新输入。")
            continue

        # 优先精确匹配展示键 `<企划>/<卷>` 或目录名，再做包含匹配
        exact = [ep for ep in episodes if _episode_display_key(ep) == choice or ep.name == choice]
        matched = exact if exact else [ep for ep in episodes if choice in _episode_display_key(ep) or choice in ep.name]
        if len(matched) == 1:
            return matched[0]
        elif len(matched) > 1:
            print(f"[ERROR] 存在多个包含 '{choice}' 的期，请输入对应序号或完整名称：")
            for ep in matched:
                idx = episodes.index(ep) + 1
                print(f"  [{idx:2d}] {_episode_display_key(ep)}")
            continue

        print(f"[ERROR] 未找到匹配 '{choice}' 的期，请重新输入。")


# 期名合规：规则搬到叶子模块 pipeline.project（企划卷表的「目录 / 合集」列用同一条），这里保留原名
_EP_NAME_TRAILING_PUNCT = project_mod.EP_NAME_TRAILING_PUNCT
_episode_name_problem = project_mod.episode_name_problem


def create_new_episode(ep_name: str, project: str | None = None) -> int:
    """创建新期目录与 01-topic.md 模板（Spec 10 C10-R1 §3.7；Spec §5 PR0/PR1 B3-r9）。

    **检查与写入同源**：`data` 在调用时取 `paths.ROOT / "data"`，所以检查落在
    即将写入的那个 `data/` 上（曾用 import 时算好的 `paths.DATA`，测试替换
    `paths.ROOT` 后检查跑到真实盘、写入落在临时根，甚至建到期根之外）。
    `data/` 不可达或 `data/episodes/` 缺席一律退 2、**绝不创建**
    （AGENTS.md 五：脚本绝不自动创建 `data/`）。退出码：0 成功 / 1 已存在 / 2 不合规。

    D81：`project` 给定时在该企划下建卷（`ava new --project <企划> <卷名>`）——企划必须已存在且
    `classify_dir` 判为企划（对普通期拒：否则会把一个期悄悄变成「自己也有 01-topic.md 的企划」，红队 R-13）。
    若企划下同名普通目录已预先存在（如先出封面产物而尚未建 `01-topic.md`），则在确认目录名精确一致且
    不含 `01-topic.md` / `00-project.md` 后保留原有文件并补写 `01-topic.md`（已含 `01-topic.md` 则仍退 1 拒建）。
    """
    data = paths.ROOT / "data"
    try:
        paths.require_data_at(data)
    except SystemExit as e:
        print(e.code if isinstance(e.code, str) else str(e), file=sys.stderr)
        return 2
    ep_root = data / "episodes"
    if not ep_root.is_dir():
        print(f"FAIL {ep_root} 不存在：先跑 ./pipeline/preflight.sh --init", file=sys.stderr)
        return 2

    problem = _episode_name_problem(ep_name)
    if problem is not None:
        print(f"[ERROR] 期名不合规：{problem}", file=sys.stderr)
        return 2

    parent = ep_root
    if project is not None:
        pproblem = _episode_name_problem(project) if not project.startswith("_") else _episode_name_problem(project[1:])
        if pproblem is not None:
            print(f"[ERROR] 企划名不合规：{pproblem}", file=sys.stderr)
            return 2
        parent = ep_root / project
        if classify_dir(parent) != "project":
            print(f"[ERROR] 不是企划目录：{parent}（先 `ava new-project <企划名>`；普通期不能在下面建卷）", file=sys.stderr)
            return 2

    target_dir = parent / ep_name
    adopted = False
    if target_dir.exists() or target_dir.is_symlink():
        if project is None:
            print(f"[ERROR] 期目录已存在：{target_dir}，拒绝覆盖！", file=sys.stderr)
            return 1
        if target_dir.is_symlink() or not target_dir.is_dir():
            print(f"[ERROR] 同名路径已存在且不是普通目录：{target_dir}，拒绝覆盖！", file=sys.stderr)
            return 1
        actual_names = {p.name for p in parent.iterdir()}
        if ep_name not in actual_names:
            print(f"[ERROR] 卷目录已存在但目录名大小写不一致：{target_dir}，拒绝覆盖！", file=sys.stderr)
            return 1
        if target_dir.resolve().parent != parent.resolve():
            print(f"[ERROR] 期目录会落在 {parent} 之外，拒绝写入：{target_dir}", file=sys.stderr)
            return 2
        topic_path = target_dir / project_mod.TOPIC_FILE
        if topic_path.exists() or topic_path.is_symlink():
            print(f"[ERROR] 卷已存在：{target_dir}，拒绝覆盖！", file=sys.stderr)
            return 1
        project_path = target_dir / project_mod.PROJECT_FILE
        if project_path.exists() or project_path.is_symlink():
            print(f"[ERROR] 目录含 {project_mod.PROJECT_FILE}，拒绝作为卷覆盖：{target_dir}", file=sys.stderr)
            return 1
        adopted = True
    else:
        target_dir.mkdir(parents=False, exist_ok=False)
        if target_dir.resolve().parent != parent.resolve():
            # 纵深防御：名字规则已挡住分隔符与符号链接，正常不可达
            target_dir.rmdir()
            print(f"[ERROR] 期目录会落在 {parent} 之外，已删除：{target_dir}", file=sys.stderr)
            return 2

    from pipeline.agent.idea_ops import render_initial_topic_template

    topic_content = render_initial_topic_template(ep_name)
    topic_file = target_dir / project_mod.TOPIC_FILE
    paths.atomic_write(topic_file, topic_content)
    if adopted:
        print(f"[OK] 已在既有目录补立项新卷：{target_dir}（保留已有文件）")
    elif project is not None:
        print(f"[OK] 已立项新卷：{target_dir}")
    else:
        print(f"[OK] 已立项新期：{target_dir}")
    print(f"     已生成初始选题模板：{topic_file}")
    return 0


PROJECT_SKELETON = (
    "# 00 企划\n\n"
    "企划: {name}\n\n"
    "## 卷表\n\n"
    "| 卷序 | 目录 | 年份 | 时长预算 | 片尾 |\n"
    "|---|---|---|---|---|\n\n"
    "## 总纲\n\n"
)


def create_new_project(name: str) -> int:
    """`ava new-project <企划名>`（D81 §6.3 ⑱）：建 `data/episodes/<企划>/` + 骨架 `00-project.md`。

    机读头只有 `企划:`，卷表只有表头（空卷表合法；总装拒）。与 `create_new_episode` 同纪律：
    名字过 `_episode_name_problem`、`data/` 不可达退 2 且绝不创建、已存在退 1。
    """
    data = paths.ROOT / "data"
    try:
        paths.require_data_at(data)
    except SystemExit as exc:
        print(exc.code if isinstance(exc.code, str) else str(exc), file=sys.stderr)
        return 2
    ep_root = data / "episodes"
    if not ep_root.is_dir():
        print(f"FAIL {ep_root} 不存在：先跑 ./pipeline/preflight.sh --init", file=sys.stderr)
        return 2
    problem = _episode_name_problem(name)
    if problem is not None:
        print(f"[ERROR] 企划名不合规：{problem}", file=sys.stderr)
        return 2
    skeleton = PROJECT_SKELETON.format(name=name)
    try:
        project_mod.parse(skeleton)
    except project_mod.ParseError as exc:   # 企划名超长 / 带控制字符：写进去就是一份不可解析的立项文件
        print(f"[ERROR] 企划名不合规：{exc}", file=sys.stderr)
        return 2
    target = ep_root / name
    if target.exists():
        print(f"[ERROR] 目录已存在：{target}，拒绝覆盖！", file=sys.stderr)
        return 1
    target.mkdir(parents=False, exist_ok=False)
    if target.resolve().parent != ep_root.resolve():
        target.rmdir()
        print(f"[ERROR] 企划目录会落在 {ep_root} 之外，已删除：{target}", file=sys.stderr)
        return 2
    paths.atomic_write(target / project_mod.PROJECT_FILE, skeleton)
    print(f"[OK] 已立项新企划：{target}")
    return 0


def project_meta_payload(project_dir: Path) -> dict[str, Any]:
    """`/project-meta --dir=<企划>`：宿主取 `00-project.md` 的解析结果（TS 不另写解析器，§4.7）。"""
    doc = project_mod.load(project_dir)
    if doc is None:
        return {"ok": True, "has_project_file": False, "name": None, "collection": None,
                "volumes": [], "error": None, "hints": []}
    if isinstance(doc, project_mod.ParseError):
        return {"ok": False, "has_project_file": True, "name": None, "collection": None,
                "volumes": [], "error": str(doc), "hints": []}
    return {
        "ok": True, "has_project_file": True, "name": doc.name, "collection": doc.collection,
        "volumes": [{"seq": v.seq, "dir": v.dir, "years": v.years, "budget": v.budget, "tail": v.tail}
                    for v in doc.volumes],
        "error": None, "hints": project_mod.members_vs_table(project_dir, doc),
    }


#: `ava new --from-idea` 的机器可读标注（Spec 18 §3.2，🔵-2）：stdout **恰好一行**，stderr 不掺；
#: host 只认这一行（缺失或不合式按 migrated=false 处理）。
FROM_IDEA_MARKER = "[from-idea] migrated={migrated} sid={sid} messages={messages}"

# migrate_idea_session 的退出码（0 = 成功，含「无记录可迁」）
RC_IDEA_BUSY = 3
RC_MIGRATE_FAILED = 4
RC_CLEAR_FAILED = 5


def _print_from_idea_marker(migrated: bool, sid: str = "-", messages: int = 0) -> None:
    print(FROM_IDEA_MARKER.format(
        migrated="true" if migrated else "false", sid=sid if migrated else "-",
        messages=messages if migrated else 0,
    ))


def _write_new_log(dest: Path, raw: bytes) -> None:
    """整段落盘到新期的 `session.jsonl`：先写同目录临时文件、fsync，再 `os.replace` 到位——
    任何时刻 `dest` 要么不存在、要么是完整副本，不出现半份（Spec 18 §3.2 原子性约定）。
    `dest` 已存在一律拒绝：新期刚建好，那里本不该有任何会话记录。"""
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(f"{dest} 已存在，拒绝覆盖")
    tmp = dest.with_name(f".{dest.name}.from-idea.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        try:
            view = memoryview(raw)
            written = 0
            while written < len(raw):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)  # 只清本函数自己建的临时文件
        raise


def migrate_idea_session(target_dir: Path, sid: str | None = None) -> tuple[int, bool]:
    """建期成功之后把**一段**选题会话带进新期（Spec 18 §3.2；D58 改为只带一段）。返回 (退出码, 是否带入)。

    D58（人裁决「只带当前这段」）：给了 `sid` 只迁这一段——它不可恢复（还没有回复）或已不在就不带，
    **不退回**带最近的别的段（那会把另一个选题的讨论带进来）；没给 `sid` 迁最近可恢复段。新期只写这段的行，
    `_idea` 持租约原子写回其余各段（不再整份清空）。

    顺序写死：先建期（调用方已完成）、后迁移——任何失败都留下一个合法空期，**不回滚建期**。
    a 取 `_idea` 租约（拿不到 = 选题会话进行中）→ b 先截掉末尾残行（租约既有的截断点；按行拆分
    会丢它，不如显式截）再读全部字节 → c 该段的行落进新期（sid/seq/ts 一字不改）→ d 持租约把其余
    各段原子写回 `_idea`（没有其余段则清空）。退出码：0 / 3 选题会话进行中 / 4 迁移失败 / 5 移出失败。
    """
    source = paths.ROOT / "data" / IDEA_DIR / LOG_NAME
    if not source.is_file():
        _print_from_idea_marker(False)
        return 0, False
    # D157：迁入整文件重写走 `_idea` 的管理锁（不阻塞会话 append，但任一选题会话在跑
    # 都要挡——它随时可能往日志里写，迁移把「其余段」原子重写会把并发写的行丢掉）
    try:
        lease = acquire_idea_lease(paths.ROOT)
    except (DataUnreachable, SessionLogBroken) as exc:
        print(f"[ERROR] 建期成功、迁移失败：{exc}", file=sys.stderr)
        return RC_MIGRATE_FAILED, False
    try:
        live_dir = lease.ep_dir / "_agent" / "live"
        if live_dir.is_dir():
            from pipeline.agent.session_log import sid_alive

            busy = [p.stem for p in live_dir.glob("*.pid") if sid_alive(lease.ep_dir, p.stem)]
            if busy:
                lease.close()
                print(f"[ERROR] 选题会话进行中（会话号 {busy[0][:8]}…），请先退出它再建期带入"
                      f"（新期 {target_dir.name} 已建为空期，选题记录未动）", file=sys.stderr)
                return RC_IDEA_BUSY, False
    except OSError:
        pass
    try:
        with session_admin_lock(lease.ep_dir):
            pass  # 锁在 try 内进：拿不到 → SessionLocked → RC_IDEA_BUSY（another admin op in flight）
    except SessionLocked:
        lease.close()
        print(f"[ERROR] 选题会话管理操作进行中，请稍后再试"
              f"（新期 {target_dir.name} 已建为空期，选题记录未动）", file=sys.stderr)
        return RC_IDEA_BUSY, False
    try:
        try:
            lease.truncate_torn_tail()
            with open(lease.path, "rb") as handle:
                raw = handle.read()
        except OSError as exc:
            print(f"[ERROR] 建期成功、迁移失败：读取选题会话记录出错：{exc}"
                  f"（新期 {target_dir.name} 为空期，选题记录未动）", file=sys.stderr)
            return RC_MIGRATE_FAILED, False
        summaries = list_sessions(raw)
        if sid is None:
            target, _candidates = resume_target(summaries)
        else:
            target = next((s for s in summaries if s.sid == sid and s.resumable), None)
        if target is None:
            _print_from_idea_marker(False)
            return 0, False
        moved, kept = split_by_sid(raw, target.sid)
        try:
            _write_new_log(target_dir / LOG_NAME, b"".join(moved))
        except OSError as exc:
            print(f"[ERROR] 建期成功、迁移失败：写入新期会话记录出错：{exc}"
                  f"（新期 {target_dir.name} 为空期，选题记录未动）", file=sys.stderr)
            return RC_MIGRATE_FAILED, False
        try:
            if kept:
                paths.atomic_write(lease.path, b"".join(kept))
            else:
                lease.clear()
        except OSError as exc:
            if kept:
                print("[ERROR] 建期成功、迁移成功、移出失败：该段仍留在 _idea，下次 --from-idea 会重复带入，"
                      f"请在桌面端选题会话列表里删掉它（会话号 {target.sid}；{exc}）", file=sys.stderr)
            else:
                print("[ERROR] 建期成功、迁移成功、清空失败：_idea 记录未清，下次 --from-idea 会重复带入，"
                      f"请手动清空 data/{IDEA_DIR}/{LOG_NAME}（{exc}）", file=sys.stderr)
            return RC_CLEAR_FAILED, False
        # D80：这段的标题跟着进新期（尽力而为：失败只是新期里显示首条消息兜底名，不算迁移失败）
        idea_dir = paths.ROOT / "data" / IDEA_DIR
        try:
            from pipeline.agent import session_titles

            session_titles.copy_entry(idea_dir, target_dir, target.sid)
        except (OSError, ValueError, RuntimeError):
            pass
        # 会话模型 / 推理档设置一并迁入新期（尽力而为：失败只回落默认模型并告警，不阻断建期）
        try:
            from pipeline.agent import model_switch

            warn = model_switch.copy_entry(idea_dir, target_dir, target.sid)
            if warn:
                print(f"[WARN] 会话模型设置未迁入（将回落默认模型）：{warn}", file=sys.stderr)
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"[WARN] 会话模型设置迁移失败（将回落默认模型）：{exc}", file=sys.stderr)
        _print_from_idea_marker(True, target.sid, target.messages)
        return 0, True
    finally:
        lease.close()


# /voice 顺听指令表（全部 fullmatch，认小数段号，Spec §3.1）
RE_PLAY_SEG = re.compile(r"^听\s*(\d+(?:\.\d+)?)$")
RE_STOP = re.compile(r"^停$")
RE_PLAY_ALL = re.compile(r"^听$")
RE_REVERT = re.compile(r"^回滚\s*(\d+(?:\.\d+)?)$")
RE_RETRACT = re.compile(r"^撤回\s*(\d+)$")
RE_DONE = re.compile(r"^/?done$")


class VoicePlayer:
    """后台顺序播放器，支持随时终止整个播放序列（Spec §3.1）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._stop_requested = False
        self._thread: threading.Thread | None = None

    def play_all(self, items: list[Path] | list[tuple[str, Path]]) -> None:
        self.stop()
        with self._lock:
            self._stop_requested = False

        def _run() -> None:
            for item in items:
                with self._lock:
                    if self._stop_requested:
                        break
                if isinstance(item, tuple):
                    lbl, wav = item
                else:
                    lbl, wav = None, item
                if not wav.exists():
                    continue
                if lbl is not None:
                    print(f"\n[播放] 段 {lbl} ({wav.name})", flush=True)
                cmd = ["afplay", str(wav)] if sys.platform == "darwin" else ["aplay", str(wav)]
                proc: subprocess.Popen | None = None
                try:
                    with self._lock:
                        if self._stop_requested:
                            break
                        proc = subprocess.Popen(cmd)
                        self._proc = proc
                    proc.wait()
                except Exception:
                    break
                finally:
                    with self._lock:
                        if self._proc is proc:
                            self._proc = None

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop_requested = True
            proc = self._proc
            self._proc = None
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.2)
        self._thread = None


def _print_voice_help() -> None:
    print("顺听指令:")
    print("  听            顺序播放全量音频（输入 '停' 可随时终止）")
    print("  听 <段号>     播放该段音频（例如：听 5，输入 '停' 终止）")
    print("  停            停止当前播放")
    print("  列表 / list   查看段落清单与待应用纠错")
    print("  回滚 <段号>   恢复该段上一版音频（例如：回滚 5）")
    print("  撤回 <id>     删除指定纠错条目（例如：撤回 2）")
    print("  done          退出纠错并应用补丁 (--apply-patch)")
    print("  /help         查看指令说明")
    print("  /quit         退出纠错模式\n")


def run_voice_loop(ep_dir: Path) -> int:
    """顺听极简纠错交互闭环（Spec §3.1）。"""
    from pipeline import corrections, g2p, tts

    script_path = ep_dir / "02-script.md"
    if not script_path.exists():
        print(f"[ERROR] 找不到稿件：{script_path}", file=sys.stderr)
        return 1

    segs = tts.parse_script(script_path)
    audio_dir = ep_dir / "03-audio"

    label_to_file: dict[str, Path] = {}
    total_duration = 0.0
    seg_rows: list[str] = []
    for s in segs:
        wav_file = audio_dir / f"seg-{s.index:02d}.wav"
        label_to_file[str(s.label)] = wav_file
        snippet = s.text.replace("\n", " ").strip()
        if len(snippet) > 28:
            snippet = snippet[:28] + "…"
        if wav_file.exists():
            dur_str = ""
            try:
                dur = tts.probe_duration(wav_file)
                total_duration += dur
                dur_str = f" ({dur:.1f}s)"
            except Exception:
                pass
            seg_rows.append(f"  段 {s.label:<4} -> {wav_file.name}{dur_str}  {snippet}")
        else:
            seg_rows.append(f"  段 {s.label:<4} -> {wav_file.name} (缺失)  {snippet}")

    def _print_overview() -> None:
        print("--------------------------------------------------")
        print("段落与音频映射表：")
        for row in seg_rows:
            print(row)
        try:
            cur_entries, _ = corrections.load_corrections_raw(ep_dir)
            pending_items = [c for c in cur_entries if not c.get("applied", False)]
            if pending_items:
                print("--------------------------------------------------")
                print(f"当前待应用纠错（{len(pending_items)} 条）：")
                for c in pending_items:
                    detail = (
                        f"「{c.get('word')}」→ {c.get('target_tone3')}"
                        if c.get("action") == "inject"
                        else f"{c.get('issue') or '换种子'}"
                    )
                    scope_tag = " [全局]" if c.get("scope") == "global" else ""
                    print(f"  #{c.get('id')} 段 {c.get('segment')}{scope_tag}：{detail}")
        except Exception:
            pass
        print("--------------------------------------------------")

    # 1. 打印段号清单与待应用纠错
    print(f"\n[*] 顺听纠错模式已就绪：{ep_dir.name}")
    _print_overview()

    # 2. 打印 g2p.scan_heteronyms 预检清单
    full_text = "\n".join(s.text for s in segs)
    hetero = g2p.scan_heteronyms(full_text)
    if hetero:
        print(f"多音字预检提示（共 {len(hetero)} 处，仅供关注，非错误）：")
        for h in hetero[:10]:
            print(f"  · 字 '{h['char']}' 候选: {', '.join(h.get('readings', [])[:3])}")
        if len(hetero) > 10:
            print(f"  · ... 另有 {len(hetero) - 10} 处多音字")
        print("--------------------------------------------------")

    _print_voice_help()

    player = VoicePlayer()

    try:
        while True:
            try:
                line = input(f"ava [{ep_dir.name}] (/voice) > ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n[退出 /voice 模式]")
                player.stop()
                return 0

            if not line:
                continue

            if line in ("/quit", "/exit", "quit", "exit"):
                player.stop()
                print("[退出 /voice 模式]")
                return 0

            if line in ("/help", "help", "?"):
                _print_voice_help()
                continue

            if line in ("列表", "list", "/list"):
                _print_overview()
                continue

            # 路由优先级（写死）：先全串匹配内建指令表，不中才进纠错解析器（Spec §3.1）
            if RE_STOP.fullmatch(line):
                player.stop()
                print("[*] 已停止顺听播放序列。")
                continue

            m_play_seg = RE_PLAY_SEG.fullmatch(line)
            if m_play_seg:
                target_label = m_play_seg.group(1)
                wav_path = label_to_file.get(target_label)
                if not wav_path or not wav_path.exists():
                    print(f"[ERROR] 段 {target_label} 的音频文件不存在 ({wav_path})")
                    continue
                print(f"[*] 正在播放段 {target_label} ({wav_path.name})，输入 '停' 可随时终止。")
                player.play_all([(target_label, wav_path)])
                continue

            if RE_PLAY_ALL.fullmatch(line):
                wav_list = [(str(s.label), label_to_file[str(s.label)]) for s in segs if label_to_file[str(s.label)].exists()]
                if not wav_list:
                    print("[ERROR] 当前没有任何已生成的音频文件可播放。")
                    continue
                print(f"[*] 开始顺序播放全量音频（共 {len(wav_list)} 段，预计总时长: {total_duration:.1f}s / {total_duration/60:.1f}分钟）。")
                print("    输入 '停' 可随时终止播放。")
                player.play_all(wav_list)
                continue

            m_rev = RE_REVERT.fullmatch(line)
            if m_rev:
                player.stop()
                target_label = m_rev.group(1)
                try:
                    corrections.revert_segment(ep_dir, target_label)
                except SystemExit as ex:
                    print(f"{ex}")
                continue

            m_ret = RE_RETRACT.fullmatch(line)
            if m_ret:
                player.stop()
                target_id = int(m_ret.group(1))
                try:
                    corrections.retract_correction(ep_dir, target_id)
                except SystemExit as ex:
                    print(f"{ex}")
                continue

            if RE_DONE.fullmatch(line):
                player.stop()
                print("[*] 退出纠错录入，准备应用补丁...")
                entries, _ = corrections.load_corrections_raw(ep_dir)
                pending = [c for c in entries if not c.get("applied", False)]
                if not pending:
                    print("[*] 当前没有待应用的纠错条目。")
                    return 0

                mf_path = audio_dir / "manifest.json"
                if mf_path.exists():
                    try:
                        mf = json.loads(mf_path.read_text(encoding="utf-8"))
                        eng = mf.get("engine", "")
                        if "cuda" in eng:
                            ep_rel = _episode_display_key(ep_dir)
                            ep_cmd = shlex.quote(f"data/episodes/{ep_rel}") if " " in ep_rel else f"data/episodes/{ep_rel}"
                            print(
                                f"[*] 本期配音引擎为云端引擎 ({eng})，已跳过本地重配；请在云端执行：\n"
                                f"    python -m pipeline.cloud push {ep_cmd} --with-audio\n"
                                f"    python -m pipeline.cloud run {ep_cmd} tts -- --apply-patch\n"
                                f"    python -m pipeline.cloud pull {ep_cmd}"
                            )
                            return 0
                    except Exception:
                        pass

                if not sys.stdin.isatty():
                    print("[*] 非交互终端未获确认，未执行增量重配。")
                    return 0

                tts.run(ep_dir, apply_patch=True)
                return 0

            # 未命中内建指令表，送入纠错文法解析器
            try:
                patch = corrections.parse_correction(line, segs)
            except corrections.PatchError as pe:
                print(f"[ERROR] {pe}")
                continue

            reading_check = None
            if patch.kind == "pronunciation" and patch.word and patch.target_tone3:
                reading_check = corrections.check_reading(patch.word, patch.target_tone3)
                if not reading_check.ok:
                    print("[ERROR] 读音校验未通过：")
                    for chk_line in reading_check.lines():
                        print(f"  {chk_line}")
                    continue

            print("\n--------------------------------------------------")
            if patch.action == "inject":
                scope_lbl = "本期所有段" if patch.scope == "global" else "本段"
                print(f"[纠错补丁] 段落: {patch.segment}  范围: {scope_lbl}")
                print(f"  目标词:   {patch.word}")
                print(f"  听成:     {patch.heard or '（未指定）'}")
                print(f"  目标读音: {patch.target_tone3}")
                if reading_check and reading_check.warnings:
                    for w in reading_check.warnings:
                        print(f"  ! {w}")
            else:
                print(f"[听感补丁] 段落: {patch.segment}  范围: 本段")
                print(f"  听感现象: {patch.issue}")
                print(f"  调整动作: 钉新种子 (pin_seed)")
            if patch.scope == "global":
                print("  ⚠️  【全局生效】该拼音注入将影响全期所有包含该词的段落！")
            print("--------------------------------------------------")

            try:
                confirm = input("确认落盘? [y/N]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                confirm = "n"

            if confirm in ("y", "yes"):
                try:
                    entry = corrections.append_correction(ep_dir, patch)
                    act_desc = f"pin_seed ({entry.get('seed_pin')})" if entry['action'] == 'pin_seed' else f"inject ({entry.get('target_tone3')})"
                    print(f"[OK] 已落盘 #{entry['id']} 段{entry['segment']} {act_desc}")
                    print(f"     提示: 回滚按段号（如: 回滚 {entry['segment']}），撤回按条目 id（如: 撤回 {entry['id']}）\n")
                except SystemExit as ex:
                    print(f"{ex}")
            else:
                print("[CANCEL] 已放弃本次纠错落盘。\n")

    finally:
        player.stop()

    return 0


# ---------------------------------------------------------------------------
# 停机点深度组件（Spec 11 §3.1）：core 裸形态子命令全集
#
# 八个确定性人令：桌面端按钮点击 → host spawn → 这里。分派与 `/approve`、`/reject`
# 同级（按 argv 位置无损取参、不过 `validate_pipeline_command`），终端 REPL 与裸形态
# 共用同一份分派。**不进 LLM 工具表、不扩 `write_episode_file` 白名单**：模型写草稿、
# 人写正稿，两条通道分开（ADR-0024 决策 1）。
# 退出码：0 成 / 1 败 / 2 用法错；落盘一律经 `paths.atomic_write`。
# ---------------------------------------------------------------------------

STOP_POINT_COMMANDS = (
    "/save-script", "/seal-script", "/voice-info", "/voice-parse", "/voice-add",
    "/voice-revert", "/voice-retract", "/record-time",
)
SAVE_SCRIPT_MAX_BYTES = 1024 * 1024      # 真实稿件是 KB 级，余量两个数量级
VOICE_PARSE_MAX_BYTES = 64 * 1024        # 纠错原文是一行文法
RECORD_TIME_CLOCK_TOLERANCE_S = 60.0     # host 与 core 同机同时钟，只防取整边界


class _UsageError(Exception):
    """本族子命令的用法错（CLI 退 2，与未识别子命令同码）。"""


def _valued_flags(rest: list[str], names: tuple[str, ...]) -> dict[str, str]:
    """`--name=value` 等号旗标 → {name: value}；缺项/多项/裸名一律 _UsageError。

    等号形式是本族命令的约定（Spec 11 §3.1）：无分词歧义，也不需要 POSIX 引号。
    """
    out: dict[str, str] = {}
    for token in rest:
        name, sep, value = token.partition("=")
        if not sep or name not in names or name in out or not value:
            raise _UsageError(f"无法识别的参数 {token!r}（本族命令用 --name=value 等号形式）")
        out[name] = value
    missing = [n for n in names if n not in out]
    if missing:
        raise _UsageError(f"缺少参数：{'、'.join(missing)}")
    return out


def _flag_number(raw: str, flag: str, cast: Callable[[str], Any]) -> Any:
    try:
        return cast(raw)
    except ValueError:
        raise _UsageError(f"{flag} 需要数字，收到 {raw!r}")


def _read_stdin_text(limit: int) -> str | None:
    """读 stdin 全文；超 limit（UTF-8 字节）返回 None，调用方退 2（Spec 11 §3.1）。"""
    text = sys.stdin.read(limit)
    if sys.stdin.read(1) or len(text.encode("utf-8")) > limit:
        return None
    return text


# 图片导入（Spec 12 §3.1）：与 Spec 11 八命令同级（argv 位置取参、不过
# validate_pipeline_command、不进 LLM 工具表），但**不进 Spec 11 的八命令表**。
IMPORT_COVER_MAX_BYTES = 32 * 1024 * 1024


def _read_stdin_bytes(limit: int) -> bytes | None:
    """读 stdin 二进制全文；超 limit 返回 None，调用方退 2。

    限流冻结在分派层（Spec 12 🔵-10）：`_cmd_import_cover` 收到的是已限流的 bytes。
    """
    data = sys.stdin.buffer.read(limit + 1)
    return None if len(data) > limit else data


def _cmd_import_cover(ep_dir: Path | str, name: str | None, data: bytes) -> int:
    """校验并原子落盘导入图，stdout 单行 JSON（Spec 12 §3.1，data 已限流）。"""
    from pipeline import cover_edit

    try:
        resolved = resolve_episode_dir(ep_dir)
        out = cover_edit.import_cover(resolved, name, data)
    except (cover_edit.CoverEditError, PermissionError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _dispatch_import_cover(ep_dir: Path, argv: list[str], *, from_stdin: bool) -> int | None:
    """`/import-cover` 的统一分派（裸形态 / REPL 共用）。非本命令返回 None。

    裸形态（from_stdin=True）：`ava <期> /import-cover --name=<原始文件名>`，图片字节走 stdin；
    REPL（from_stdin=False）：`/import-cover <源图片路径>`，由 core 读文件——REPL 内没有
    stdin 管道，这是两种形态唯一的行为差异，校验与落盘同一函数。
    """
    if not argv or argv[0] != "/import-cover":
        return None
    rest = argv[1:]
    try:
        if from_stdin:
            name: str | None = None
            if rest:
                if len(rest) != 1 or not rest[0].startswith("--name="):
                    raise _UsageError(
                        "用法: ava <期> /import-cover --name=<原始文件名>（图片字节走 stdin）"
                    )
                name = rest[0][len("--name="):]
            data = _read_stdin_bytes(IMPORT_COVER_MAX_BYTES)
            if data is None:
                raise _UsageError(f"图片超过 {IMPORT_COVER_MAX_BYTES // (1024 * 1024)} MB 上限，无法导入。")
            return _cmd_import_cover(ep_dir, name, data)

        if len(rest) != 1:
            raise _UsageError("用法: /import-cover <源图片路径>")
        src = Path(rest[0]).expanduser()
        try:
            if src.stat().st_size > IMPORT_COVER_MAX_BYTES:
                raise _UsageError(f"图片超过 {IMPORT_COVER_MAX_BYTES // (1024 * 1024)} MB 上限，无法导入。")
            data = src.read_bytes()
        except OSError as exc:
            print(f"[ERROR] 读不到源图片：{src}（{exc}）", file=sys.stderr)
            return 1
        return _cmd_import_cover(ep_dir, src.name, data)
    except _UsageError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2


# 会话管理（D45）：桌面端会话列表的两个裸形态人令。同族于 /import-cover：argv 按位置取参、
# 不进 LLM 工具表、不进 Spec 11 的八命令表。删除 = 移进 `_agent/session-trash/`（人选的语义）。
SESSION_ID = re.compile(r"^[0-9a-f]{16}$")


def _session_rows(raw: bytes, log_dir: Path) -> list[dict[str, Any]]:
    """`/list-sessions` 的行（期会话与选题会话同一形状）。

    D80 R1：每行带 `title` / `title_source`——标题文件里有记录取记录（generated / custom），
    没有则 `title = first_user`、`title_source = "first_input"`（兜底，不落盘）。
    """
    from pipeline.agent import session_titles

    titles = session_titles.load(log_dir)
    rows: list[dict[str, Any]] = []
    for s in list_sessions(raw):
        entry = titles.get(s.sid)
        rows.append({
            "sid": s.sid, "messages": s.messages, "assistants": s.assistants,
            "last_activity": s.last_activity, "first_user": s.first_user,
            "resumable": s.resumable,
            "title": str(entry["title"]) if entry else s.first_user,
            "title_source": str(entry["source"]) if entry else "first_input",
        })
    return rows


def _rename_session(log_dir: Path, rest: list[str]) -> int:
    """`/rename-session --sid=<sid> --title=<标题>`（D80 R1.3，期会话与选题会话共用）：写 `custom` 标题。

    **不取期租约**：标题文件有自己的锁，会话在跑时也能改名；迟到的 generated 不会覆盖它（CAS）。
    退出码：0 成（stdout 回 {"title","source"}）；1 败（会话不存在、标题文件损坏、写盘失败）；2 用法错 / 标题不合格。
    """
    from pipeline.agent import session_titles

    try:
        flags = _valued_flags(rest, ("--sid", "--title"))
    except _UsageError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    sid = flags["--sid"]
    if not SESSION_ID.match(sid):
        print(f"[ERROR] 会话号应为 16 位小写十六进制，收到 {sid!r}", file=sys.stderr)
        return 2
    title = session_titles.validate(flags["--title"])
    if title is None:
        print(f"[ERROR] 标题需为 1–{session_titles.TITLE_MAX_CHARS} 字的单行文本", file=sys.stderr)
        return 2
    if not any(x.sid == sid for x in list_sessions(read_log(log_dir))):
        print(f"[ERROR] 会话 {sid} 不存在", file=sys.stderr)
        return 1
    try:
        session_titles.write(log_dir, sid, title, "custom")
    except (OSError, session_titles.TitlesBroken) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"title": title, "source": "custom"}, ensure_ascii=False))
    return 0


def _dispatch_session_admin(ep_dir: Path, argv: list[str]) -> int | None:
    """`/list-sessions` 与 `/delete-session --sid=<sid>`。非本族命令返回 None。

    退出码：0 成；1 败（sid 不存在、写盘失败）；2 用法错；3 该期有活会话（租约被占）。
    D66：同区块加 `/list-trash`（只读）与 `/purge-trash --file=`（彻底删除，不可恢复）。
    D80：同区块加 `/rename-session --sid= --title=`（改会话标题，不取租约）。
    2026-11-24：加 `/restore-trash --file=`（从回收站一键还原回会话列表）。
    """
    if not argv or argv[0] not in (
        "/list-sessions", "/delete-session", "/list-trash", "/purge-trash", "/restore-trash", "/rename-session",
    ):
        return None
    rest = argv[1:]
    try:
        # D81：企划会话的会话记录在企划目录里；resolve_episode_dir 对企划目录一律拒（红队 R-3），企划走自己的校验
        resolved = resolve_project_dir(ep_dir) if classify_dir(ep_dir) == "project" else resolve_episode_dir(ep_dir)
    except PermissionError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    if argv[0] == "/list-sessions":
        if rest:
            print("[ERROR] 用法: ava <期> /list-sessions", file=sys.stderr)
            return 2
        print(json.dumps(_session_rows(read_log(resolved), resolved), ensure_ascii=False))
        return 0
    if argv[0] == "/rename-session":
        return _rename_session(resolved, rest)
    if argv[0] == "/list-trash":
        if rest:
            print("[ERROR] 用法: ava <期> /list-trash", file=sys.stderr)
            return 2
        print(json.dumps(_trash_rows(resolved / "_agent" / "session-trash"), ensure_ascii=False))
        return 0
    if argv[0] == "/purge-trash":
        return _purge_trash(resolved / "_agent" / "session-trash", rest)
    if argv[0] == "/restore-trash":
        return _restore_trash(resolved, lambda: EpisodeLease.acquire(resolved), rest)
    return _delete_session(lambda: EpisodeLease.acquire(resolved), rest, "先结束该期的会话再删除")


def _trash_rows(trash_dir: Path) -> list[dict[str, Any]]:
    """`/list-trash` 的行（D66 §三）：回收站一段一文件，逐文件摘要。目录不存在或为空 → `[]`。

    逐文件状态判据（解析器对任何字节都不抛错，判据必须写明）：`st_size == 0` → `empty`；
    `st_size > 0` 且 `list_sessions` 为空 → `parse_error`；`_parse_lines` 的残行计数 > 0
    或存在无法解析的完整行（条目里的 None）→ 附加 `partial`（末尾残行与中间坏行两种半残都盖）。
    """
    if not trash_dir.is_dir():
        return []
    from pipeline.agent import session_titles

    # D80：删会话不动标题文件（sid 不复用、手工找回时名字跟着回来），回收站行按 sid 查回标题显示
    titles = session_titles.load(trash_dir.parent.parent)
    rows: list[dict[str, Any]] = []
    for file in sorted(p for p in trash_dir.glob("*.jsonl") if not p.is_dir()):
        size = file.stat().st_size
        row: dict[str, Any] = {"file": file.name, "sid": None, "last_ts": "", "message_count": 0, "bytes": size, "title": None}
        if size == 0:
            row["empty"] = True
        else:
            raw = file.read_bytes()
            entries, torn = parse_lines(raw)
            summaries = list_sessions(raw)
            if not summaries:
                row["parse_error"] = True
            else:
                sids = {s.sid for s in summaries}
                row["sid"] = sids.pop() if len(sids) == 1 else None
                entry = titles.get(row["sid"]) if row["sid"] else None
                row["title"] = str(entry["title"]) if entry else None
                row["last_ts"] = max(s.last_activity for s in summaries)
                row["message_count"] = sum(s.messages for s in summaries)
            if torn > 0 or any(record is None for _index, record in entries):
                row["partial"] = True
        rows.append(row)
    return rows


def _purge_trash(trash_dir: Path, rest: list[str]) -> int:
    """`/purge-trash --file=<回收站文件名>`：彻底删除（不可恢复）。终端直跑也过全量校验（§五.5）。"""
    try:
        name = _valued_flags(rest, ("--file",))["--file"]
    except _UsageError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    try:
        dest = purge_trash_file(trash_dir, name)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    except SessionLocked as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 3
    print(json.dumps({"purged": dest.name}, ensure_ascii=False))
    return 0


def _restore_trash(
    log_dir: Path,
    acquire: Callable[[], EpisodeLease],
    rest: list[str],
    *,
    check_data_root: Path | None = None,
) -> int:
    """`/restore-trash --file=<回收站文件名>`：把已删除会话从回收站一键还原回会话列表。

    先校验目录存在再持 `session_admin_lock(log_dir)`，并在管理锁内部 `acquire()` 打开日志 fd，
    防止与并发 `/delete-session` 原子换 inode 产生 TOCTOU（也绝不在 data/ 不可达时建目录）。
    """
    try:
        name = _valued_flags(rest, ("--file",))["--file"]
    except _UsageError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    if check_data_root is not None and not (check_data_root / "data").is_dir():
        print(f"[ERROR] data/ 不可达：{check_data_root / 'data'}", file=sys.stderr)
        return 1
    if not log_dir.is_dir():
        print(f"[ERROR] 回收站里没有这个文件: {name}", file=sys.stderr)
        return 1
    lease: EpisodeLease | None = None
    try:
        with session_admin_lock(log_dir):
            lease = acquire()
            sid, lines, dest = restore_trash_file(lease, name)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    except SessionLocked as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 3
    except (OSError, SessionLogBroken, DataUnreachable) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    finally:
        if lease is not None:
            lease.close()
    print(json.dumps({"restored": dest.name, "sid": sid, "lines": lines}, ensure_ascii=False))
    return 0


def _delete_session(acquire: Callable[[], EpisodeLease], rest: list[str], busy_hint: str) -> int:
    """`/delete-session --sid=<sid>` 的公共部分（期会话与选题会话共用，D58）：管理锁内移进回收站。

    D157：不再靠整期排他租约挡并发——`session_admin_lock` 串行化删除，目标 sid 仍有活进程
    （`sid_alive`）→ 退出码 3，别的段可继续 append。
    """
    try:
        sid = _valued_flags(rest, ("--sid",))["--sid"]
    except _UsageError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    if not SESSION_ID.match(sid):
        print(f"[ERROR] 会话号应为 16 位小写十六进制，收到 {sid!r}", file=sys.stderr)
        return 2
    lease: EpisodeLease | None = None
    try:
        lease = acquire()
    except (SessionLogBroken, DataUnreachable) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    try:
        with session_admin_lock(lease.ep_dir):
            moved, dest = move_session_to_trash(lease, sid)
    except SessionLocked as exc:
        if lease is not None:
            lease.close()
        print(f"[ERROR] {exc}（{busy_hint}）", file=sys.stderr)
        return 3
    except (ValueError, OSError) as exc:
        if lease is not None:
            lease.close()
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"moved": moved, "trash": str(dest)}, ensure_ascii=False))
    return 0


def _episode_file(ep_dir: Path | str, name: str, root: Path | None = None) -> Path:
    """期目录内的固定文件名 → 绝对路径（越界抛 PermissionError）。

    期目录解析复用 `tools.resolve_episode_dir`（与 LLM 写工具同一条纪律）；这里只多
    一层「文件名不得是逃出期目录的符号链接」。
    """
    resolved_ep = resolve_episode_dir(ep_dir, root=root)
    target = (resolved_ep / name).resolve()
    if target.parent != resolved_ep:
        raise PermissionError(f"目标路径越界：{target} 不在当期根目录 {resolved_ep} 下")
    return target


_pid_alive = paths.pid_alive


def _cmd_save_script(ep_dir: Path | str, expect_size: int, expect_mtime_ns: int,
                     stdin_text: str) -> int:
    """`/save-script`：指纹相符才写 `02-script.md`，stdout 回新指纹 JSON（Spec 11 §2.2）。

    指纹不符退 1 且**一字不写**：并发编辑没有安全出路，拒存让人看见冲突后自己决定。
    `--expect-size=-1 --expect-mtime-ns=-1` 表示断言文件**不存在**（「从草稿新建」）。
    """
    from pipeline.agent.tools import SCRIPT_HISTORY_DIR, keep_history
    from pipeline.jobs import EventType, get_publisher

    target = _episode_file(ep_dir, "02-script.md")
    ep = target.parent
    expect = {"size": expect_size, "mtime_ns": expect_mtime_ns}
    old = {"size": target.stat().st_size, "mtime_ns": target.stat().st_mtime_ns} if target.exists() else None

    def reject(msg: str) -> int:
        # D116：被拒也落事件——人怀疑改动丢了时，能查到「那次保存其实没写进去」
        get_publisher().emit(EventType.SCRIPT_SAVE_REJECTED, {"expect": expect, "actual": old}, episode_dir=ep)
        print(msg, file=sys.stderr)
        return 1

    want_missing = (expect_size, expect_mtime_ns) == (-1, -1)
    if want_missing and old is not None:
        return reject("[ERROR] 磁盘版本已变：02-script.md 已存在，未保存。")
    if not want_missing:
        if old is None:
            return reject("[ERROR] 磁盘版本已变：02-script.md 不存在，未保存。")
        if (old["size"], old["mtime_ns"]) != (expect_size, expect_mtime_ns):
            return reject(
                f"[ERROR] 磁盘版本已变（实际 size={old['size']} mtime_ns={old['mtime_ns']}，"
                f"期望 size={expect_size} mtime_ns={expect_mtime_ns}），未保存。"
            )

    # D116：与 agent 写 02-script.md 同口径，覆盖前留底到 _agent/script-history/
    history = keep_history(ep, target, SCRIPT_HISTORY_DIR, None) if old is not None else None
    paths.atomic_write(target, stdin_text)
    st = target.stat()
    new = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
    get_publisher().emit(
        EventType.SCRIPT_SAVED,
        {"source": "desktop", "old": old, "new": new, "history": history.name if history else None},
        episode_dir=ep,
    )
    print(json.dumps(new))
    return 0


def _build_seal_record(
    reason: str,
    script_name: str,
    raw_bytes: bytes,
    draft_name: str | None = None,
) -> str:
    """D182：缺草稿直接定稿或人审确认免改时的显式封板留痕文本（纯函数，零 I/O）。

    以 `#` 注释头落入 `02-diff.patch`，与真实 `git diff --no-index` 清晰区分，同时记录
    定稿此刻的字节数与 SHA-256 供审计，满足 02.5 物理闸门非空且新于 `02-script.md` 要求。
    """
    digest = hashlib.sha256(raw_bytes).hexdigest()
    title = (
        "# 02.5 显式封板留痕（无草稿直接定稿）"
        if reason == "no_draft"
        else "# 02.5 显式封板留痕（人审确认免改，与草稿一致）"
    )
    lines = [
        title,
        f"# reason: {reason}",
    ]
    if draft_name:
        lines.append(f"# draft: {draft_name}")
    lines.extend([
        f"# script: {script_name}",
        f"# sha256: {digest}",
        f"# bytes: {len(raw_bytes)}",
    ])
    return "\n".join(lines) + "\n"


def _cmd_seal_script(ep_dir: Path | str) -> int:
    """`/seal-script`：02.5 显式封板写 `02-diff.patch`（Spec 11 §2.2 + D104 + D182）。

    - 要求 `02-script.md` 为可读、非空 UTF-8 常规文件且不含 `【待核】/【待你定】` 标记；
    - 有草稿且有改动：走 `git diff --no-index`，产物与终端手工封板逐字节一致；
    - 缺草稿（人直接定稿）或草稿与终稿一致（人确认免改）：写入清晰可识别的显式封板留痕。
    """
    script = _episode_file(ep_dir, "02-script.md")
    draft = _episode_file(ep_dir, "02-script.draft.md")
    if not script.is_file():
        print("[ERROR] 找不到 02-script.md，无法封板。", file=sys.stderr)
        return 1
    try:
        raw_bytes = script.read_bytes()
        script_text = raw_bytes.decode("utf-8")
    except OSError as exc:
        print(f"[ERROR] 无法读取 02-script.md：{exc}", file=sys.stderr)
        return 1
    except UnicodeDecodeError as exc:
        print(f"[ERROR] 02-script.md 不是有效的 UTF-8 文本：{exc}", file=sys.stderr)
        return 1
    if not script_text.strip():
        print("[ERROR] 02-script.md 内容为空，无法封板。", file=sys.stderr)
        return 1

    # D104：封板即过 02.5（status 凭 02-diff.patch 进 03），无论有无草稿，稿里还有待办标记一律拒封
    from pipeline.approvals import pending_marks_error

    marks_err = pending_marks_error(script.parent, "02.5")
    if marks_err:
        print(f"[ERROR] {marks_err}", file=sys.stderr)
        return 1

    if not draft.exists():
        patch_text = _build_seal_record("no_draft", script.name, raw_bytes)
        paths.atomic_write(script.parent / "02-diff.patch", patch_text)
        print(len(patch_text.encode("utf-8")))
        return 0
    if not draft.is_file():
        print("[ERROR] 02-script.draft.md 不是常规文件，无法封板。", file=sys.stderr)
        return 1

    proc = subprocess.run(
        ["git", "diff", "--no-index", draft.name, script.name],
        cwd=script.parent,
        capture_output=True,
    )
    if proc.returncode == 0:
        patch_text = _build_seal_record("no_diff", script.name, raw_bytes, draft_name=draft.name)
        paths.atomic_write(script.parent / "02-diff.patch", patch_text)
        print(len(patch_text.encode("utf-8")))
        return 0
    if proc.returncode != 1:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        print(f"[ERROR] git diff 失败（退出码 {proc.returncode}）：{err}", file=sys.stderr)
        return 1

    try:
        diff_text = proc.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        print(f"[ERROR] git diff 输出包含非法 UTF-8 字节（请检查草稿编码）：{exc}", file=sys.stderr)
        return 1
    paths.atomic_write(script.parent / "02-diff.patch", diff_text)
    print(len(proc.stdout))
    return 0


def _make_025_before_gate(stop: str) -> Callable[[Path], None] | None:
    """D48 / D182：返回传给 `approvals.approve(..., before_gate=...)` 的 02.5 锁内封板钩子。

    仅在 `approvals.approve()` 锁内定位并确认目标对象为 PENDING、指纹一致且无待办标记之后才调用，
    杜绝非法/终态/过期 `/approve 02.5` 抢先写盘击穿 02.5 物理闸门（P0-1）。
    """
    if stop != "02.5":
        return None

    def _seal(ep: Path) -> None:
        from pipeline.approvals import ApprovalError

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = _cmd_seal_script(ep)
        if rc != 0:
            err_msg = err_buf.getvalue().strip()
            if err_msg.startswith("[ERROR]"):
                err_msg = err_msg[len("[ERROR]"):].strip()
            raise ApprovalError(err_msg or "02.5 自动封板失败")
        print(f"[OK] 已封板 02-diff.patch（{out_buf.getvalue().strip()} 字节）")

    return _seal


def voice_info_payload(ep_dir: Path | str) -> dict:
    """`/voice-info` 的 payload（Spec 11 §3.3 v1 schema，冻结）。纯读。

    `segments` 由 core 单源供给（TS 不解析稿件、不拼 wav 文件名，RF-1）；`has_attic`
    是「回滚」按钮可用性的确定性依据；`apply_patch_lock` 区分「应用进行中」与
    「锁残留」（SIGKILL/断电后残余）。**不含时长**：由 renderer 的 `<audio>` 自读 metadata。
    """
    from pipeline import corrections, g2p, tts

    from_ep = resolve_episode_dir(ep_dir)
    segs = tts.parse_script(from_ep / "02-script.md")
    audio_dir = from_ep / "03-audio"

    engine = ""
    mf_path = audio_dir / "manifest.json"
    if mf_path.exists():
        try:
            engine = str(json.loads(mf_path.read_text(encoding="utf-8")).get("engine", ""))
        except Exception:
            engine = ""          # 清单损坏不归本命令管，空串即可

    entries, _ = corrections.load_corrections_raw(from_ep)

    segments = []
    for s in segs:
        wav = f"seg-{s.index:02d}.wav"
        wav_path = audio_dir / wav
        segments.append({
            "label": str(s.label),
            "index": s.index,
            "wav": wav,
            "wav_exists": wav_path.exists(),
            # D87：重配后同名 wav 换了内容，面板拿它给 <audio> 换源（不然可能播到旧音频）
            "mtime": wav_path.stat().st_mtime if wav_path.exists() else None,
            "text": s.text,
            "has_attic": corrections.find_attic_snapshot(from_ep, str(s.label)) is not None,
        })

    hetero = g2p.scan_heteronyms("\n".join(s.text for s in segs))
    # D72：普通重跑会重配的已配段（全局读音表/注入表改过、文本改过、钉种子改过）。
    # 从盘上现算，不靠桌面端内存记「改过哪些」；判不了是 null，面板据此不显示重配入口。
    try:
        rerun = tts.rerun_labels(from_ep)
    except (Exception, SystemExit):     # 配置坏不归本命令管：面板照常装载，只是不给这项判断
        rerun = None
    pid: int | None = None
    pid_alive: bool | None = None
    lock = audio_dir / ".apply_patch.lock"
    if lock.exists():
        try:
            pid = int(lock.read_text(encoding="utf-8").strip())
            pid_alive = _pid_alive(pid)
        except (OSError, ValueError):
            pid = pid_alive = None

    return {
        "v": 1,
        "engine": engine,
        "engine_cloud": "cuda" in engine,
        "segments": segments,
        "heteronyms": [
            {"char": h["char"], "readings": list(h.get("readings", []))[:3]}
            for h in hetero[:10]        # 条数与 readings 截断同终端（cli.py 异读预检）
        ],
        "pending_corrections": [c for c in entries if not c.get("applied", False)],
        "rerun_segments": rerun,
        "synth": _synth_progress(audio_dir / tts.PROGRESS_FILE),
        "apply_patch_lock": {
            "exists": lock.exists(),
            "pid": pid,
            "pid_alive": pid_alive,
        },
    }


def _synth_progress(path: Path) -> dict | None:
    """D87：`03-audio/.tts_progress.json`（tts.run 落盘的本轮进度）→ 面板用的状态。

    缺席/损坏 → None（面板照常装载，只是没有进度可显示）。`running` 但 pid 已死
    （SIGKILL、断电、整机重启）→ `interrupted`，口径同 `.apply_patch.lock` 的残留判定。
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("v") != 1 or raw.get("state") not in ("running", "ok", "failed"):
        return None
    state = raw["state"]
    pid = raw.get("pid")
    if state == "running" and not (isinstance(pid, int) and _pid_alive(pid)):
        state = "interrupted"
    return {
        "state": state,
        "started_at": raw.get("started_at"),
        "finished_at": raw.get("finished_at"),
        "queue": [str(x) for x in raw.get("queue") or []],
        "done": {str(k): str(v) for k, v in (raw.get("done") or {}).items()},
        "current": None if raw.get("current") is None else str(raw["current"]),
        "note": raw.get("note"),
        "error": raw.get("error"),
    }


def _cmd_voice_info(ep_dir: Path | str) -> int:
    """`/voice-info`：纯读（零写入），stdout 单行 JSON。"""
    if not _episode_file(ep_dir, "02-script.md").exists():
        print("[ERROR] 找不到 02-script.md（同 /voice 前置）。", file=sys.stderr)
        return 1
    print(json.dumps(voice_info_payload(ep_dir), ensure_ascii=False))
    return 0


def _cmd_voice_parse(ep_dir: Path | str, stdin_text: str) -> int:
    """`/voice-parse`：纯算（零写入）——终端同一个 `parse_correction`，stdout 单行 JSON。

    输出是 Patch 的 8 个字段：**不含 `raw`**（原文就在输入框，回传只增帧面），
    **不含 `seed_pin`**（它在 `append_correction` 落盘时才生成）。
    """
    from pipeline import corrections, tts

    script = _episode_file(ep_dir, "02-script.md")
    if not script.exists():
        print("[ERROR] 找不到 02-script.md（同 /voice 前置）。", file=sys.stderr)
        return 1
    try:
        patch = corrections.parse_correction(stdin_text, tts.parse_script(script))
    except corrections.PatchError as exc:
        print(f"{exc}", file=sys.stderr)      # 终端同款错误原文
        return 1
    print(json.dumps({
        "v": 1,
        "segment": patch.segment,
        "kind": patch.kind,
        "word": patch.word,
        "heard": patch.heard,
        "target_tone3": patch.target_tone3,
        "issue": patch.issue,
        "action": patch.action,
        "scope": patch.scope,
    }, ensure_ascii=False))
    return 0


def _cmd_voice_add(ep_dir: Path | str, stdin_text: str) -> int:
    """`/voice-add`：**重新解析** stdin 原文再落盘（§2.3）：不信任跨进程往返的解析结果。

    解析与落盘都对同一文法函数求值，等价且防篡改；stdout 为 `append_correction`
    返回的条目 dict 原样（含 `id`，pin_seed 条目含 `seed_pin`）。
    """
    from pipeline import corrections, tts

    script = _episode_file(ep_dir, "02-script.md")
    if not script.exists():
        print("[ERROR] 找不到 02-script.md（同 /voice 前置）。", file=sys.stderr)
        return 1
    try:
        patch = corrections.parse_correction(stdin_text, tts.parse_script(script))
        entry = corrections.append_correction(script.parent, patch)
    except corrections.PatchError as exc:
        print(f"{exc}", file=sys.stderr)
        return 1
    except SystemExit as exc:                  # 单写者锁 / corrections.json 损坏 / 回读失败
        print(f"{exc}", file=sys.stderr)
        return 1
    print(json.dumps(entry, ensure_ascii=False))
    return 0


def _cmd_voice_revert(ep_dir: Path | str, label: str) -> int:
    """`/voice-revert <段号>`：`corrections.revert_segment`（终端「回滚」同函数）。"""
    from pipeline import corrections

    try:
        corrections.revert_segment(resolve_episode_dir(ep_dir), label)
    except SystemExit as exc:
        print(f"{exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_voice_retract(ep_dir: Path | str, item_id: int) -> int:
    """`/voice-retract <id>`：`corrections.retract_correction`（终端「撤回」同函数）。"""
    from pipeline import corrections

    try:
        corrections.retract_correction(resolve_episode_dir(ep_dir), item_id)
    except SystemExit as exc:
        print(f"{exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_record_time(ep_dir: Path | str, stop: str, entered: float, left: float) -> int:
    """`/record-time`：墙钟人时条目落 `human_time.json`（复用 `record_human_time`，§2.4）。

    审阅面可见即计时、失焦照算、**不设时长下限**（与终端停机点停留口径一致，两端可比）。
    """
    if stop not in HUMAN_STOPS:
        print(
            f"[ERROR] 停机点必须是 {'|'.join(sorted(HUMAN_STOPS))} 之一，收到 {stop!r}",
            file=sys.stderr,
        )
        return 2
    if not entered < left:
        print("[ERROR] --entered 必须早于 --left。", file=sys.stderr)
        return 2
    if left > time.time() + RECORD_TIME_CLOCK_TOLERANCE_S:
        print(
            f"[ERROR] --left 晚于当前时刻（超过 {RECORD_TIME_CLOCK_TOLERANCE_S:g} s 钟差容差）。",
            file=sys.stderr,
        )
        return 2

    ep_resolved = resolve_episode_dir(ep_dir)
    try:
        minutes = record_human_time(ep_resolved, stop, entered, left, source="desktop")
    except OSError as exc:
        print(f"[ERROR] 人时落盘失败：{exc}", file=sys.stderr)
        return 1

    from pipeline.jobs import EventType, get_publisher
    get_publisher().emit(
        EventType.HUMAN_TIME_RECORDED,
        {"stop": stop, "minutes": minutes},
        episode_dir=ep_resolved,
    )
    print(f"[OK] 停机点 {stop} 墙钟 {minutes:.1f} 分钟 → human_time.json")
    return 0


def _dispatch_stop_point(ep_dir: Path, argv: list[str]) -> int | None:
    """Spec 11 §3.1 八个子命令的统一分派（裸形态与 REPL 共用）。非本族命令返回 None。

    只路由，不做业务：每个子命令一个 `_cmd_*` 私有函数。"""
    if not argv or argv[0] not in STOP_POINT_COMMANDS:
        return None
    cmd, rest = argv[0], argv[1:]

    try:
        if cmd == "/save-script":
            flags = _valued_flags(rest, ("--expect-size", "--expect-mtime-ns"))
            text = _read_stdin_text(SAVE_SCRIPT_MAX_BYTES)
            if text is None:
                raise _UsageError(f"正文超过 {SAVE_SCRIPT_MAX_BYTES // (1024 * 1024)} MB 上限，无法保存。")
            return _cmd_save_script(
                ep_dir,
                _flag_number(flags["--expect-size"], "--expect-size", int),
                _flag_number(flags["--expect-mtime-ns"], "--expect-mtime-ns", int),
                text,
            )
        if cmd == "/seal-script":
            if rest:
                raise _UsageError("用法: ava <期> /seal-script")
            return _cmd_seal_script(ep_dir)
        if cmd == "/voice-info":
            if rest:
                raise _UsageError("用法: ava <期> /voice-info")
            return _cmd_voice_info(ep_dir)
        if cmd == "/voice-parse":
            if rest:
                raise _UsageError("用法: ava <期> /voice-parse（纠错原文走 stdin）")
            text = _read_stdin_text(VOICE_PARSE_MAX_BYTES)
            if text is None:
                raise _UsageError(f"纠错内容超过 {VOICE_PARSE_MAX_BYTES // 1024} KB 上限，无法解析。")
            return _cmd_voice_parse(ep_dir, text)
        if cmd == "/voice-add":
            if rest:
                raise _UsageError("用法: ava <期> /voice-add（纠错原文走 stdin）")
            text = _read_stdin_text(VOICE_PARSE_MAX_BYTES)
            if text is None:
                raise _UsageError(f"纠错内容超过 {VOICE_PARSE_MAX_BYTES // 1024} KB 上限，无法落盘。")
            return _cmd_voice_add(ep_dir, text)
        if cmd == "/voice-revert":
            if len(rest) != 1:
                raise _UsageError("用法: ava <期> /voice-revert <段号>")
            return _cmd_voice_revert(ep_dir, rest[0])
        if cmd == "/voice-retract":
            if len(rest) != 1:
                raise _UsageError("用法: ava <期> /voice-retract <id>")
            return _cmd_voice_retract(ep_dir, _flag_number(rest[0], "<id>", int))
        if cmd == "/record-time":
            if not rest:
                raise _UsageError(
                    "用法: ava <期> /record-time <02.5|03.5|05|09> "
                    "--entered=<epoch_s> --left=<epoch_s>"
                )
            flags = _valued_flags(rest[1:], ("--entered", "--left"))
            return _cmd_record_time(
                ep_dir, rest[0],
                _flag_number(flags["--entered"], "--entered", float),
                _flag_number(flags["--left"], "--left", float),
            )
    except _UsageError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    except PermissionError as exc:              # 期目录越界 / 外置盘未挂载
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    return None


def classify_input(line: str) -> str:
    """判断输入类型（Spec §1.1）：以 '/' 开头走快捷键路由，其余进 Director 对话。"""
    return "shortcut" if line.startswith("/") else "chat"


def assemble_system_prompt(
    ep_dir: Path | None,
    scope: str,
    status: EpisodeStatus | None = None,
    extra_prompt: str = "",
    root: Path | None = None,
) -> str:
    """重组装 messages[0]：仅常驻层。状态卡由 _assemble 每轮注入独立 user 消息。"""
    from pipeline.agent.assembly import assemble_resident_prompt

    return assemble_resident_prompt(scope, root=root, extra_prompt=extra_prompt).content


def candidates_brief(raw: Any) -> str:
    """提取 candidates 数组中的 title 摘要（以「、」拼接，截断 120 字符，不含 URL）。"""
    if not isinstance(raw, list):
        return ""
    titles: list[str] = []
    for c in raw:
        if not isinstance(c, dict):
            continue
        raw_t = str(c.get("title", "")).strip()
        first = raw_t.splitlines()[0] if raw_t else ""
        clean = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", first).strip()
        if clean:
            titles.append(clean)
    return "、".join(titles)[:120]


class TtyChannel:
    """终端通道（Spec 9 §2.6）：打印 + `input()`，EOF 视为否。

    内核不打印、不提问；所有面向人的文本都从这里出去。文案与改造前逐字一致——
    金样本（TT-1）就是尺子，改文案得单独提出来（RF-13）。
    """

    name = "tty"

    def is_tty(self) -> bool:
        return sys.stdin.isatty()

    def show(self, kind: str, payload: dict[str, Any]) -> None:
        if kind == "activity":
            return
        if kind == "stderr":
            print(payload.get("text", ""), file=sys.stderr)
            return
        if kind in ("echo", "tool"):
            # `tool` 只在协议下承载帧；终端只认 `echo`（回显原文）
            if kind == "echo" or payload.get("echo"):
                print(payload.get("echo") or payload.get("text", ""))
            return
        if kind == "card":
            print(f"\n{payload.get('text', '')}", end="")
            return
        print(payload.get("text", ""))

    def ask(self, request: HumanRequest) -> HumanAnswer:
        if request.kind == "memory_ack":
            print(request.card_text)
            print("\n以上是「上次确认版本 → 当前文件」的改动与当前全文。按 y 确认，其它任意键取消（默认 N）：")
        else:
            prompt = prompt_for(request.kind)
            if SESSION_ALLOW_DECISION in request.options:
                prompt = "└─ 执行? [y=批准 / a=本会话同类都批准 / N]: "
            self.show("card", {"text": f"{request.card_text}\n{prompt}"})
        started = time.time()
        try:
            raw_answer = input().strip()
        except (EOFError, KeyboardInterrupt):
            raw_answer = "n"
        latency = time.time() - started
        low = raw_answer.lower()
        feedback: str | None = None
        if low in ("y", "yes"):
            decision = request.options[0]
        elif low == "a" and SESSION_ALLOW_DECISION in request.options:
            decision = SESSION_ALLOW_DECISION  # ADR-0030 决策 5：本会话同类都批准
        else:
            decision = request.options[-1]
            if request.feedback_allowed and raw_answer:
                m_fb = re.match(r"^(?:n|no)\s+(.+)$", raw_answer, re.IGNORECASE)
                if m_fb:
                    feedback = m_fb.group(1).strip() or None
        return HumanAnswer(request.request_id, decision, feedback, "tty", latency)


# 进程内唯一登记（Spec 9 §2.6）：只经 activate_host 设置，finally 里注销并释放租约。
_SESSION_HOST: SessionHost | None = None
_HOST_DEPTH = 0
_HOST_LOCK = threading.Lock()


@contextlib.contextmanager
def activate_host(
    ep_dir: Path | str | None,
    *,
    root: Path | None = None,
    channel: Any = None,
) -> Iterator[SessionHost]:
    """登记一个 SessionHost（可重入）。

    范围正好覆盖 `run_repl` / `_run_repl_body` / `run_agent_loop` 的执行期：`finally` 里
    注销并释放租约，任何异常路径都不会把登记留在进程里。已有同一个 `ep_dir` 的活动登记
    只计数、不替换（`/chat`、`/script` 在 REPL 循环内再进一次）；`ep_dir` 不同的嵌套进入
    视为错误（现有代码中不存在）。
    """
    global _SESSION_HOST, _HOST_DEPTH
    resolved = Path(ep_dir).resolve() if ep_dir is not None else None
    with _HOST_LOCK:
        current = _SESSION_HOST
        if current is not None and current.ep_dir == resolved:
            _HOST_DEPTH += 1
            reentrant = True
        else:
            if current is not None:
                raise RuntimeError(f"activate_host 的期目录不同的嵌套进入: {resolved} vs {current.ep_dir}")
            _SESSION_HOST = SessionHost(resolved, root=root, channel=channel or TtyChannel())
            _HOST_DEPTH = 1
            reentrant = False
    if reentrant:
        try:
            yield _SESSION_HOST  # type: ignore[misc]
        finally:
            with _HOST_LOCK:
                _HOST_DEPTH -= 1
        return
    host = _SESSION_HOST
    assert host is not None
    try:
        yield host
    finally:
        with _HOST_LOCK:
            _HOST_DEPTH -= 1
            if _HOST_DEPTH <= 0:
                _SESSION_HOST = None
        if host.lease is not None:
            host.lease.close()


def _default_approve(
    name: str,
    args: dict[str, Any],
    *,
    ep_dir: Path | None = None,
    scope: str = "creative",
    status: EpisodeStatus | None = None,
    root: Path | None = None,
) -> tuple[bool, str]:
    """薄包装（Spec 9 §2.6）：签名与返回类型不变，内部改走内核的工具审查。

    真正的审查逻辑在 `session.review_tool_call`（M15a/M16-1/M16-2/M20 的锚点）。
    """
    channel = TtyChannel()
    verdict = review_tool_call(
        name, args, ep_dir=ep_dir, scope=scope, status=status, root=root
    )
    if verdict.action == "reject":
        print(f"[REJECT] {verdict.reason}")
        return (False, verdict.reason)
    if verdict.action == "allow":
        if verdict.echo:
            print(verdict.echo)
        return (True, "")
    request = verdict.request
    assert request is not None
    answer = channel.ask(request)
    target = str(request.fields.get("target", ""))
    if answer.decision != "approve":
        log_approval_decision(ep_dir, name, target, "n", latency_s=answer.latency_s, channel="tty")
        print("[CANCEL] 已取消执行")
        return (False, "人类拒绝执行该工具调用")
    log_approval_decision(ep_dir, name, target, "y", latency_s=answer.latency_s, channel="tty")
    return (True, "")


def _dispatch_agent_turn(
    line: str,
    messages: list[dict[str, Any]],
    ep_dir: Path | None,
    scope: str,
    status: EpisodeStatus | None = None,
    extra_prompt: str = "",
    root: Path | None = None,
    approve_cb: Callable[[str, dict], bool] | None = None,
    tracker: SessionContextTracker | None = None,
) -> dict[str, Any]:
    """执行单轮 Director 对话（Spec 9 §2.6 的薄包装，签名不变）。

    四个调用点（idea / `/chat` / `/script` / `/memory digest` / 主 REPL）一律经模块属性调用
    这里，参数与签名不变；是否落盘不看参数，看**对象同一性**：`messages is host.main_messages`。
    进程里没有登记（或登记的是别的期）时，走「没有登记」的契约：原地修改调用方传入的
    `messages` 与 `tracker`，`persist=False`，不取租约、不写 `session.jsonl`。
    """
    host = _SESSION_HOST
    if host is None or not host.matches(ep_dir):
        host = SessionHost(ep_dir, root=root, channel=TtyChannel(), ephemeral=True)
    outcome = host.dispatch(
        line, messages, ep_dir, scope, status, extra_prompt, root, approve_cb, tracker
    )
    channel = host.channel
    if outcome.get("rollback"):
        if outcome.get("messages") is not messages:
            messages.pop()
    elif outcome.get("messages") is not messages:
        messages.clear()
        messages.extend(outcome["messages"])

    stopped = outcome.get("stopped")
    if stopped == "degraded":
        # 降级消息已经在装配里打过（与改造前一样只打一次）
        return outcome
    if stopped == "blocked":
        channel.show("stdout", {"text": f"[BLOCKED] 出网被拦截：{outcome.get('error', '')}"})
        channel.show("stdout", {
            "text": "          本次请求未发出。请改问不含受限内容（密钥/音频清单/补片素材）的问题。"
        })
    elif stopped == "error" and outcome.get("error"):
        channel.show("stdout", {"text": f"[FAIL] {outcome['error']}"})
    else:
        content = (outcome.get("final") or {}).get("content") or ""
        if content:
            channel.show("stdout", {"text": f"\n{content}"})
    if outcome.get("local_note"):
        # 本地确定性说明（Spec 9 §2.3 第 4 条）：只呈现，不进 messages
        channel.show("stdout", {"text": f"\n{outcome['local_note']}"})
    return outcome


def run_agent_loop(
    ep_dir: Path | None,
    scope_mode: str = "auto",
    extra_prompt: str = "",
    *,
    root: Path | None = None,
    on_step: Callable[[str], None] | None = None,
) -> int:
    """登记 SessionHost 后进真正的循环（Spec 9 §2.6：范围覆盖整个执行期）。"""
    with activate_host(ep_dir, root=root):
        return _run_agent_loop_body(
            ep_dir, scope_mode, extra_prompt, root=root, on_step=on_step
        )


def _handle_repl_auth(line: str, *, root: Path | None = None) -> None:
    """REPL 内处理 `/login` 与 `/logout`：隐藏输入密钥，并在退出登录时同步重置本会话的模型覆盖。"""
    from dataclasses import replace as dc_replace
    from pipeline.agent import auth as auth_mod

    ok, reply, logged_out = auth_mod.run_auth_command(line, root=root, interactive=True)
    if ok and logged_out and _SESSION_HOST is not None:
        cur_model = _SESSION_HOST.model_override.model
        if cur_model and cur_model.startswith(f"{logged_out}/"):
            _SESSION_HOST.set_model_override(dc_replace(_SESSION_HOST.model_override, model=None))
            reply += "\n本会话已切回默认模型"
    if ok:
        print(reply)
    elif reply.startswith(("等待用户", "已暂停等待")):
        print(f"[*] {reply}")
    else:
        print(f"[ERROR] {reply}")


_SUBMODE_COMMANDS = ("/help", "/model", "/thinking", "/login", "/logout", "/compact", "/done", "/quit", "/exit")
_REPL_COMMANDS = (
    "/help", "/status", "/approvals", "/approve", "/reject", "/board", "/voice",
    "/import-cover", "/memory", "/compact", "/model", "/thinking", "/login", "/logout",
    "/scout", "/patch", "/asset", "/pipeline", "/chat", "/script", "/run", "/quit", "/exit",
    *STOP_POINT_COMMANDS,
)


def _split_repl_tokens(line: str) -> list[str] | None:
    """用 shlex 拆行保留含空格的引号路径；引号未闭合时打印报错并返回 None。"""
    try:
        return shlex.split(line)
    except ValueError as exc:
        print(f"[ERROR] 参数引号未闭合或格式有误：{exc}", file=sys.stderr)
        return None


def _suggest_command(cmd: str, candidates: tuple[str, ...]) -> str:
    close = difflib.get_close_matches(cmd, candidates, n=2, cutoff=0.5)
    return f"（你是不是想输入 {' 或 '.join(close)}？）" if close else ""


def _handle_submode_slash(
    line: str,
    messages: list[dict[str, Any]],
    tracker: Any,
    ep_dir: Path | None,
    scope: str,
    *,
    root: Path | None = None,
) -> bool:
    """子模式（idea / creative / script）共用斜杠命令，避免与主 REPL 割裂。命中返回 True。"""
    head = line.split(maxsplit=1)[0]
    if head == "/help":
        print("\n当前模式可用命令:")
        print("  /model       查看或切换本会话模型（/model、/model <名>、/model default）")
        print("  /thinking    查看或切换推理强度（/thinking、/thinking <档位|default>）")
        print("  /login       查看或登录模型服务商（/login [<服务商ID>]）")
        print("  /logout      退出服务商登录（/logout <服务商ID>）")
        if scope == "idea":
            print("  /compact     压缩较早的对话以释放上下文")
        print("  /quit /done  退出当前模式\n")
        return True
    if head == "/compact":
        if scope == "idea":
            run_compact_command(messages, tracker, ep_dir, scope, root=root)
        else:
            print("[提示] /compact 仅在主会话与选题会话可用；输入 /done 返回主会话后可执行。")
        return True
    if head in ("/model", "/thinking"):
        run_model_command(line, scope, root=root)
        return True
    if head in ("/login", "/logout"):
        _handle_repl_auth(line, root=root)
        return True
    hint = _suggest_command(head, _SUBMODE_COMMANDS)
    print(f"[ERROR] 当前模式不支持命令 '{head}'{hint}。输入 /help 查看可用命令，或输入 /done 返回主会话。")
    return True


def _run_agent_loop_body(
    ep_dir: Path | None,
    scope_mode: str = "auto",
    extra_prompt: str = "",
    *,
    root: Path | None = None,
    on_step: Callable[[str], None] | None = None,
) -> int:
    """统一 Agent 对话循环（Spec §1.1, §1.2, §2.1, §6 PR5）。

    - scope_mode="auto": 主会话 REPL，每轮 scope_of(inspect_episode(ep_dir)) 热推导；
    - scope_mode="creative": /chat /script 聚焦模式，拥有独立 messages，退出后主会话不受污染；
    - scope_mode="idea": 无期选题会话，独立 messages，无期目录（写期文件前须先建期）。
    全仓库只保留这一份聊天循环实现。
    """
    if scope_mode == "auto":
        if ep_dir is None:
            raise ValueError("auto 模式必须提供 ep_dir")
        return _run_repl_body(ep_dir, on_step=on_step, root=root)

    if scope_mode == "idea":
        from pipeline.agent.llm import last_llm_config_error, load_llm_config, local_directive_message

        if load_llm_config(root) is None:
            print(local_directive_message("idea", last_llm_config_error() or "缺少 config/agent.json 或环境变量密钥")["content"])
            return 0

        # Spec 18 §3.1：落库级 data/_idea/session.jsonl；data/ 不可达或租约拿不到一律报错退出，
        # 不许静默退回「退出即丢」
        try:
            lease = acquire_idea_lease(root or paths.ROOT)
        except DataUnreachable as exc:
            print(f"[ERROR] {exc}（选题会话记录要落在 data/{IDEA_DIR}/；请挂载硬盘或先跑 "
                  "./pipeline/preflight.sh --init）", file=sys.stderr)
            return 2
        except (SessionLocked, SessionLogBroken) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 3
        host = _SESSION_HOST
        if host is None:
            # 只有绕开 run_agent_loop 直调本函数才会到这里；没有登记就没人负责释放租约
            lease.close()
            raise RuntimeError("idea 会话必须经 run_agent_loop 登记 SessionHost")
        host.lease = lease
        host.log_dir = lease.ep_dir

        from pipeline.agent.idea_ops import idea_repl_banner

        print(idea_repl_banner())

        from pipeline.agent.assembly import SessionContextTracker, assemble_resident_prompt

        tracker = SessionContextTracker()
        tracker.resident_prompt = assemble_resident_prompt("idea", root=root).content

        sub_messages: list[dict[str, Any]] = []
        host.bind_main(sub_messages)
        state = resume_idea(host)
        if state is not None and state["status"] == "resumed":
            sub_messages.append({"role": "system", "content": tracker.get_initial_system_prompt()})
            sub_messages.extend(state.get("messages") or [])
            print(f"[会话] 已恢复选题会话 {str(state.get('sid', ''))[:8]}，重放 {len(state.get('messages') or [])} 条消息。")
        elif state is not None:
            print(f"[会话] 选题会话记录无法恢复（{state['status']}），本次开新会话。")
        while True:
            cur_ep = host.ep_dir
            cur_scope = "creative" if cur_ep is not None else "idea"
            prompt_str = f"\nava [{cur_ep.name}] ({cur_scope}) > " if cur_ep is not None else "\nava [选题] (idea) > "
            try:
                line = input(prompt_str).strip()
            except (EOFError, KeyboardInterrupt):
                print(f"\n[退出 {cur_scope} 模式]")
                return 0
            if not line:
                continue
            if line in ("/quit", "/exit", "quit", "exit", "/done"):
                print(f"[退出 {cur_scope} 模式]")
                return 0
            if line.startswith("/") and _handle_submode_slash(line, sub_messages, tracker, cur_ep, cur_scope, root=root):
                continue

            if cur_ep is None:
                outcome = _dispatch_agent_turn(
                    line,
                    sub_messages,
                    None,
                    "idea",
                    None,
                    extra_prompt=extra_prompt,
                    root=root,
                    tracker=tracker,
                )
            else:
                outcome = _dispatch_agent_turn(
                    line, sub_messages, cur_ep, cur_scope, inspect_episode(cur_ep),
                    extra_prompt=extra_prompt, root=root, tracker=tracker,
                )
            if outcome.get("stopped") == "degraded":
                return 0

    # 聚焦子模式（如 creative scope 独立子循环）
    from pipeline.agent.assembly import SessionContextTracker, assemble_resident_prompt
    from pipeline.agent.llm import last_llm_config_error, load_llm_config, local_directive_message

    if load_llm_config(root) is None:
        print(local_directive_message(scope_mode, last_llm_config_error() or "缺少 config/agent.json 或环境变量密钥")["content"])
        return 0

    tracker = SessionContextTracker()
    tracker.resident_prompt = assemble_resident_prompt(
        scope_mode, root=root, extra_prompt=extra_prompt
    ).content

    sub_messages: list[dict[str, Any]] = []
    while True:
        status = inspect_episode(ep_dir)
        current_scope = scope_mode
        if on_step:
            on_step(status.current_step)

        try:
            line = input(f"\nava [{ep_dir.name}] ({current_scope}) > ").strip()
        except (EOFError, KeyboardInterrupt):
            print(f"\n[退出 {current_scope} 模式]")
            return 0
        if not line:
            continue
        if line in ("/quit", "/exit", "quit", "exit", "/done"):
            print(f"[退出 {current_scope} 模式]")
            return 0
        if line.startswith("/") and _handle_submode_slash(line, sub_messages, tracker, ep_dir, current_scope, root=root):
            continue

        outcome = _dispatch_agent_turn(
            line,
            sub_messages,
            ep_dir,
            current_scope,
            status,
            extra_prompt=extra_prompt,
            root=root,
            tracker=tracker,
        )
        if outcome.get("stopped") == "degraded":
            return 0


def run_creative_loop(ep_dir: Path, mode: str = "chat", root: Path | None = None) -> int:
    """向后兼容别名：调用泛化后的 run_agent_loop（Spec §1.1）。"""
    extra = "" if mode == "chat" else (
        "\n\n本轮聚焦写稿：产出只许写 02-script.draft.md；写完提示跑 check_script。"
    )
    return run_agent_loop(ep_dir, scope_mode="creative", extra_prompt=extra, root=root)


def run_repl(ep_dir: Path) -> int:
    """REPL 入口：包一层停机点墙钟记账（Spec §2.6），机身在 _run_repl_body。

    §2.6 的读数只在**人类停机点**计：进入某停机点 scope 到离开为止的墙钟。
    没有这一层，human_time.json 永远是空的，status 的人时观测行就成了死数据（终审 P0-2）。
    """
    span: dict[str, object] = {"stop": None, "at": time.time()}

    def close_stop(target_dir: Path | None = None) -> None:
        d = target_dir or ep_dir
        stop = span["stop"]
        if stop:
            minutes = record_human_time(d, str(stop), float(span["at"]), time.time())
            print(f"\n[人时] 停机点 {stop} 墙钟 {minutes:.1f} 分钟 → human_time.json")
        span["stop"] = None

    def on_step(current_step: str) -> None:
        """工序变化 = 停机点切换：先结算上一段，再开新的一段。"""
        new_stop = park_stop_of(current_step)
        if new_stop == span["stop"]:
            return
        close_stop()
        span["stop"], span["at"] = new_stop, time.time()

    with activate_host(ep_dir):
        try:
            return _run_repl_body(ep_dir, on_step, close_stop=close_stop)
        finally:
            close_stop()


def _exec_scout(ep_dir: Path, args: list[str]) -> int:
    """进程内直调 pipeline.scout（包含 render_ticket）生成并打印工单。"""
    from pipeline import scout
    try:
        return scout.main([str(ep_dir)] + args)
    except SystemExit as exc:
        msg = str(exc)
        if msg and msg != "0":
            print(f"[ERROR] {msg}", file=sys.stderr)
        return exc.code if isinstance(exc.code, int) else 1
    except Exception as exc:
        print(f"[ERROR] scout 生成异常: {exc}", file=sys.stderr)
        return 1


MEMORY_DIGEST_PROMPT = (
    "以下是各期人工驳回的结构化反馈（哪一段、什么问题）。请归纳出可复用的经验候选，"
    "每条只写模式 + 证据期 + 适用边界，不要写成规则，不要臆断频度。"
    "需要落盘时用 write_memory（add / revise / merge）。\n\n"
)


def run_memory_ack(ep_dir: Path | None, *, root: Path | None = None, store: Any = None) -> bool:
    """REPL /memory ack：展示「上次确认版本 → 当前文件」的 diff 与全文，按 y 才对账（Spec 7 §2.4）。"""
    from pipeline.agent import memory

    state: dict[str, float] = {"latency": 0.0}

    def confirm(text: str) -> tuple[bool, float]:
        print(text)
        print("\n以上是「上次确认版本 → 当前文件」的改动与当前全文。按 y 确认，其它任意键取消（默认 N）：")
        started = time.time()
        try:
            answer = input().strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"
        state["latency"] = time.time() - started
        return (answer in ("y", "yes"), state["latency"])

    ok = memory.ack_external(root=root, confirm=confirm, store=store)
    if ok:
        # 记账只为审批疲劳观测；记忆 ack 不是 approval 对象，不发 APPROVAL_RESOLVED（Spec 7 §6.2）
        log_approval_decision(
            ep_dir, "memory_ack", store.body if store is not None else "memory.md", "y",
            latency_s=state["latency"], emit_event=False,
        )
    return ok


def run_memory_digest(ep_dir: Path | None, *, root: Path | None = None) -> None:
    """REPL /memory digest：独立子会话聚合驳回反馈（Spec 7 §2.10）。"""
    from pipeline.agent import memory
    from pipeline.agent.assembly import SessionContextTracker, assemble_resident_prompt
    from pipeline.agent.llm import load_llm_config, local_directive_message

    try:
        digest = memory.feedback_digest(root=root)
    except RuntimeError as exc:
        print(f"[memory digest] {exc}")
        return
    print(
        f"[memory digest] {len(digest.included)} 期有驳回反馈"
        f"（可见 {digest.visible_episodes} / 归档 {digest.archived_episodes}）"
    )
    if digest.omitted:
        print(f"[memory digest] 超出 {memory.DIGEST_MAX_CHARS} 字符未纳入：{list(digest.omitted)}")
    if not digest.included:
        return
    if load_llm_config(root) is None:
        from pipeline.agent.llm import last_llm_config_error

        print(local_directive_message("creative", last_llm_config_error() or "缺少 config/agent.json 或环境变量密钥")["content"])
        return

    # 独立子会话：自建 messages 与 tracker，结束即丢（主 REPL 的 messages 长度不变）
    messages: list[dict[str, Any]] = []
    tracker = SessionContextTracker()
    tracker.resident_prompt = assemble_resident_prompt("creative", root=root).content
    tracker.active_scope = "creative"
    status = inspect_episode(ep_dir) if ep_dir else None
    _dispatch_agent_turn(
        MEMORY_DIGEST_PROMPT + digest.text, messages, ep_dir, "creative", status,
        root=root, tracker=tracker,
    )


def run_compact_command(
    messages: list[dict[str, Any]],
    tracker: SessionContextTracker,
    ep_dir: Path | None,
    scope: str,
    *,
    root: Path | None = None,
) -> dict[str, Any] | None:
    """REPL /compact（D62 PR2）：回合之间手动压缩。人就是触发判据，不看 auto_trigger 与阈值。"""
    host = _SESSION_HOST
    if host is None or messages is not host.main_messages:
        print("[ERROR] /compact 只对本期主会话可用。")
        return None
    host.ensure_lease()
    session = host.session(persist=True, scope_mode=scope)
    card = build_status_card(ep_dir, inspect_episode(ep_dir), scope=scope) if ep_dir is not None else None
    print("[*] 正在生成摘要（可能要一两分钟，Ctrl-C 取消）...")
    result = session.compact(messages, tracker=tracker, root=root, scope=scope, status_card=card)
    if not result.get("ok"):
        print(f"[压缩未执行] {result.get('text', '')}")
    return result


def run_model_command(line: str, scope: str, *, root: Path | None = None) -> None:
    """REPL /model、/thinking（D91）：只改本会话，默认配置（agent.local.json）不动。"""
    from pipeline.agent import model_switch
    from pipeline.agent.llm import load_llm_config, purpose_for_scope

    host = _SESSION_HOST
    if host is None:
        print("[ERROR] /model、/thinking 只在会话里可用。")
        return
    try:
        new, text = model_switch.run_command(
            line, load_llm_config(root), host.model_override, purpose_for_scope(scope), root=root
        )
    except model_switch.ModelSwitchError as exc:
        print(f"[ERROR] {exc}")
        return
    if new != host.model_override:
        host.set_model_override(new)
    print(text)
    if host.model_override_warning:
        print(f"[WARN] {host.model_override_warning}")
        host.model_override_warning = None


def run_memory_command(line: str, ep_dir: Path | None, *, root: Path | None = None) -> None:
    """`/memory` 四个子命令的路由（Spec 7 §4.4）。"""
    from pipeline.agent import memory

    sub = line[len("/memory"):].strip()
    if sub == "--project" or sub.startswith("--project "):
        # D81 §4.5：企划记忆的 show / check / ack（企划目录取自当前卷 / 企划会话所属企划，不取参数）
        from pipeline import project as project_mod

        literal = project_mod.literal_episode_path(ep_dir, root) if ep_dir is not None else None
        kind = project_mod.classify_dir(literal, root) if literal is not None else None
        pdir = literal if kind == "project" else (project_mod.project_of(literal, root) if kind == "volume" else None)
        if pdir is None:
            print("[ERROR] /memory --project 只在卷会话与企划会话里可用", file=sys.stderr)
            return
        store = memory.project_store(pdir, root)
        psub = sub[len("--project"):].strip() or "show"
        if psub == "show":
            memory.cmd_show(root, store)
        elif psub == "check":
            memory.cmd_check(root, store)
        elif psub == "ack":
            run_memory_ack(ep_dir, root=root, store=store)
        else:
            print(f"[ERROR] 未知的 /memory --project 子命令: '{psub}'。可用: show|check|ack", file=sys.stderr)
        return
    if sub in ("", "show"):
        memory.main(["show"], root=root)
        return
    if sub == "check":
        memory.main(["check"], root=root)
        return
    if sub == "ack":
        run_memory_ack(ep_dir, root=root)
        return
    if sub == "digest":
        run_memory_digest(ep_dir, root=root)
        return
    print(
        f"[ERROR] 未知的 /memory 子命令: '{sub}'。可用: /memory [show|check|ack|digest]",
        file=sys.stderr,
    )


def _seed_resume(
    ep_dir: Path, messages: list[dict[str, Any]], tracker: SessionContextTracker, root: Path | None
) -> None:
    """`--continue`：把历史填回主会话（`messages[0]` 按**当前**文件重建，§2.7）。"""
    host = _SESSION_HOST
    state = host.resume_state if host is not None else None
    if not state or state.get("status") != "resumed":
        # 普通启动开新会话：存在更早可恢复的会话时打印一行提示，**不提问**（§2.5 用户裁决）
        if host is not None and host.ep_dir is not None:
            target, _candidates = resume_target(list_sessions(read_log(host.ep_dir)))
            if target is not None:
                print(
                    f"[会话] 上次会话 {target.sid[:8]} · {target.messages} 条消息 · "
                    f"{target.last_activity}，可用 ava {ep_dir.name} --continue 恢复"
                )
        return
    from pipeline.agent.assembly import assemble_resident_prompt

    status = inspect_episode(ep_dir)
    scope = scope_of(status)
    tracker.resident_prompt = assemble_resident_prompt(scope, root=root).content
    tracker.active_scope = scope  # §2.7 第 3 条：active_scope 从空开始
    tracker.injected_paths = set((state.get("docs") or {}).keys())
    tracker.active_step_key = state.get("step_key")
    messages.append({
        "role": "system",
        "content": tracker.get_initial_system_prompt(),
    })
    messages.extend(state.get("messages") or [])
    count = len(state.get("messages") or [])
    print(f"[会话] 已恢复 {str(state.get('sid', ''))[:8]}，重放 {count} 条消息。")


def _run_repl_body(
    ep_dir: Path,
    on_step: Callable[[str], None] | None = None,
    root: Path | None = None,
    *,
    close_stop: Callable[..., None] | None = None,
) -> int:
    """REPL 交互循环（Spec §1.1, §1.2, §2.4）。on_step 用于停机点墙钟记账（§2.6）。"""
    check_code_freeze()
    print(f"\n已就绪：{ep_dir.name}")
    print("输入 /help 查看命令，输入 /status 查看状态，输入 /quit 退出。")

    _close_stop = close_stop or (lambda *a, **kw: None)
    scout_entered_at: float | None = None

    def _settle_scout() -> None:
        nonlocal scout_entered_at
        if scout_entered_at is None:
            return
        minutes = record_human_time(ep_dir, "scout", scout_entered_at, time.time())
        if minutes > 0:
            print(f"\n[人时] 停机点 scout 墙钟 {minutes:.1f} 分钟 → human_time.json")
        scout_entered_at = None

    from pipeline.agent.assembly import SessionContextTracker

    tracker = SessionContextTracker()
    displayed_approvals: dict[str, str] = {}
    session_ready = False
    scope_override: str | None = None
    messages: list[dict[str, Any]] = []

    while True:
        status = inspect_episode(ep_dir)
        scope = scope_override or scope_of(status)
        if not session_ready:
            # 主会话的 messages **就在这一层**（M11 锚点不动）；登记这个列表对象之后，
            # 是否落盘只看 `messages is host.main_messages`，与参数无关。
            session_ready = True
            if _SESSION_HOST is not None:
                _SESSION_HOST.bind_main(messages)
                _seed_resume(ep_dir, messages, tracker, root)
        try:
            _sync_repl_displayed_approval(ep_dir, status, displayed_approvals)
        except Exception:
            pass
        if on_step and scout_entered_at is None:
            on_step(status.current_step)

        try:
            line = input(f"\nava [{ep_dir.name}] ({scope}) > ").strip()
        except (EOFError, KeyboardInterrupt):
            _settle_scout()
            print("\n[退出]")
            return 0

        # 🟡-1: 裸回车结算 scout span 并恢复停机点（用户肌肉记忆「我回来了」）
        if not line:
            if scout_entered_at is not None:
                _settle_scout()
            continue

        # 检查是否离开 scout 计时 span：下一条非 /scout 命令结算工时并恢复停机点
        if scout_entered_at is not None:
            is_scout_cmd = (
                line == "/scout"
                or line.startswith("/scout ")
                or ((line == "/patch" or line.startswith("/patch ")) and "--type" not in line)
            )
            if not is_scout_cmd:
                _settle_scout()
            else:
                # 连敲 /scout 噪音过滤：结算上一段（噪音由 record_human_time 过滤），重新开始新计时
                _settle_scout()
                scout_entered_at = time.time()

        if line in ("/quit", "/exit", "exit", "quit"):
            print("[退出]")
            return 0

        kind = classify_input(line)
        if kind == "shortcut":
            if line == "/help":
                print("\n常用命令:")
                print("  /status      查看当期阶段状态与下一步建议")
                print("  /approvals   查看当前待你审批的停机点")
                print("  /approve     批准停机点: /approve <02.5|03.5|05|09> [--id <id>] [--cover <图> --title <标题>]")
                print("  /reject      打回停机点: /reject <stop> [--id <id>] <哪段> <问题>")
                print("  /board       查看全部期看板")
                print("  /run <cmd>   执行流水线命令（先预览并确认）")
                print("  /voice       进入顺听与读音纠错模式")
                print("  /import-cover 导入封面图: /import-cover <图片路径>")
                print("  /memory      跨期记忆（/memory show / check / ack / digest）")
                print("  /compact     压缩较早的对话以释放上下文")
                print("  /model       查看或切换本会话模型（/model、/model <名>、/model default）")
                print("  /thinking    查看或切换推理强度（/thinking、/thinking <档位|default>）")
                print("  /login       查看或登录模型服务商（/login [<服务商ID>]，/logout <服务商ID>）")
                print("  /scout       生成素材/笔记侦察任务单（/patch 为临时补料别名）")
                print("  /asset       进入素材与云端模式（/pipeline 切回工序模式）")
                print("  /chat        进入自由讨论模式（/script 聚焦写稿）")
                print("  /quit        退出 ava\n")
                print("  Ctrl-C       回复进行中按一次停止本轮；提示符处按一次退出")
                print("  提示: 含空格的路径参数请用引号包裹（如 '/Volumes/Samsung T7/...'）。\n")
                continue

            if line == "/status":
                print(format_status(inspect_episode(ep_dir)))
                continue

            if line == "/approvals":
                try:
                    _print_pending_approvals(ep_dir, displayed_approvals)
                except Exception as exc:
                    print(f"[WARN] 读取审批队列失败: {exc}")
                continue

            if line == "/approve" or line.startswith("/approve "):
                _handle_repl_approve(ep_dir, line, displayed_approvals)
                continue

            if line == "/reject" or line.startswith("/reject "):
                _handle_repl_reject(ep_dir, line, displayed_approvals)
                continue

            if line == "/board":
                eps, hidden = get_episodes_list(root=root)
                print_board(eps, hidden)
                continue

            if line == "/voice":
                run_voice_session(ep_dir)
                continue

            if line == "/memory" or line.startswith("/memory "):
                run_memory_command(line, ep_dir, root=root)
                continue

            if line == "/compact":
                run_compact_command(messages, tracker, ep_dir, scope, root=root)
                continue

            if line.split(maxsplit=1)[0] in ("/model", "/thinking"):
                run_model_command(line, scope, root=root)
                continue

            if line.split(maxsplit=1)[0] in ("/login", "/logout"):
                _handle_repl_auth(line, root=root)
                continue

            if line == "/patch" or line.startswith("/patch "):
                print("[*] 进入临时补料模式...")
                tokens = _split_repl_tokens(line)
                if tokens is None:
                    continue
                extra = tokens[1:]
                if any(arg == "--type" or arg.startswith("--type=") for arg in extra):
                    print("[ERROR] /patch 别名已固定为 --type patch，如需指定其他类型请使用 /scout。", file=sys.stderr)
                    continue
                _close_stop(ep_dir)
                scout_entered_at = time.time()
                rc = _exec_scout(ep_dir, ["--type", "patch"] + extra)
                if rc != 0:
                    _settle_scout()
                continue

            if line == "/scout" or line.startswith("/scout "):
                tokens = _split_repl_tokens(line)
                if tokens is None:
                    continue
                _close_stop(ep_dir)
                scout_entered_at = time.time()
                rc = _exec_scout(ep_dir, tokens[1:])
                if rc != 0:
                    _settle_scout()
                continue

            if line == "/asset":
                scope_override = "asset"
                print("[*] 已进入 asset scope（放行 Phase 0 资产与云端调度命令，输入 /pipeline 可切回）")
                continue

            if line == "/pipeline":
                scope_override = None
                print("[*] 已切回自动推导工序模式")
                continue

            if line == "/chat":
                run_agent_loop(ep_dir, scope_mode="creative", extra_prompt="", root=root)
                continue

            if line == "/script":
                run_agent_loop(
                    ep_dir,
                    scope_mode="creative",
                    extra_prompt="本轮聚焦写稿：产出只许写 02-script.draft.md；写完提示跑 check_script。",
                    root=root,
                )
                continue

            if line.startswith("/run"):
                cmd_part = line[4:].strip()
                if not cmd_part:
                    print("[ERROR] /run 需要指定命令，例如: /run tts --redo 3")
                    continue

                # 校验命令并自动补齐当前期目录参数（🔴 1 修复；/run 与 LLM 工具表共用
                # run_pipeline 这一个入口，防止校验器两处实现分叉）
                outcome = run_pipeline(cmd_part, episode_dir=ep_dir, scope=scope, root=root)
                if not outcome["ok"]:
                    print(f"[REJECT] {outcome['message']}")
                    continue

                # 停机点标签判定
                stop = human_stop_of(status.current_step)
                stop_label = None
                if stop is not None:
                    module_hit = any(
                        m in outcome["argv"] or f"pipeline.{m}" in outcome["argv"]
                        for m in ("tts", "clips", "render")
                    )
                    if module_hit:
                        stop_label = f"[{stop}] 当前处于停机点 {status.current_step}"

                # 命令回显与二次确认（Spec §2.4, §3.2 统一审批卡片）
                card = render_approval_card(
                    "run_pipeline",
                    {"command": cmd_part},
                    argv=outcome["argv"],
                    stop_label=stop_label,
                    episode_dir=ep_dir,
                    root=root,
                )
                cmd_str = " ".join(outcome["argv"])
                print("\n" + card, end="")
                t_card = time.time()
                try:
                    confirm = input().strip().lower()
                except (EOFError, KeyboardInterrupt):
                    print("\n[CANCEL] 已取消执行")
                    log_approval_decision(ep_dir, "run_pipeline", cmd_str, "n", latency_s=time.time() - t_card)
                    continue

                latency_s = time.time() - t_card
                norm_confirm = "y" if confirm in ("y", "yes") else "n"
                log_approval_decision(ep_dir, "run_pipeline", cmd_str, norm_confirm, latency_s=latency_s)
                if norm_confirm != "y":
                    print("[CANCEL] 已取消执行")
                    continue

                check_code_freeze()
                cmd_str = " ".join(outcome["argv"])
                print(f"[*] 正在执行: {cmd_str} ...")
                result = run_pipeline(
                    cmd_part, episode_dir=ep_dir, scope=scope, confirmed=True, human_card=True, root=root
                )
                if result["ok"]:
                    print(f"[OK] 执行完成（耗时: {result['duration_s']:.1f}s）")
                else:
                    print(f"[FAIL] 执行失败，退出码: {result['returncode']}")
                continue

            # Spec 11 §3.1：停机点组件子命令与裸形态共用同一份分派
            tokens = _split_repl_tokens(line)
            if tokens is None:
                continue
            rc = _dispatch_stop_point(ep_dir, tokens)
            if rc is not None:
                continue

            # Spec 12 §3.1：图片导入（REPL 形态：源路径由 core 读文件）
            rc = _dispatch_import_cover(ep_dir, tokens, from_stdin=False)
            if rc is not None:
                continue

            head = tokens[0] if tokens else line
            hint = _suggest_command(head, _REPL_COMMANDS)
            print(f"[ERROR] 未知命令: '{line}'{hint}。输入 /help 查看命令列表。")
            continue

        # classify_input == "chat" -> Director 回合
        _dispatch_agent_turn(
            line,
            messages,
            ep_dir,
            scope,
            status,
            extra_prompt="",
            root=root,
            tracker=tracker,
        )


def _print_sessions(ep_dir: Path) -> None:
    """`ava <期> --sessions`：列出全部会话（含不可恢复的，如实标注）。"""
    summaries = list_sessions(read_log(ep_dir))
    if not summaries:
        print(f"[会话] {ep_dir.name} 没有任何会话记录。")
        return
    print(f"[会话] {ep_dir.name} 共 {len(summaries)} 个会话：")
    for summary in summaries:
        mark = "" if summary.resumable else "（无 assistant 消息，不能作 --continue 默认目标）"
        print(f"  {summary.sid[:8]} · {summary.messages} 条消息 · 最后活动 {summary.last_activity} {mark}")


def _latest_episode_with_log() -> Path | None:
    """`ava --continue`（不带期）：选 session.jsonl 最近写入的可见期。"""
    episodes, _hidden = get_episodes_list()
    best: tuple[float, Path] | None = None
    for episode in episodes:
        log = episode / LOG_NAME
        try:
            mtime = log.stat().st_mtime
        except OSError:
            continue
        if best is None or mtime > best[0]:
            best = (mtime, episode)
    return best[1] if best else None


def _continue_repl(ep_dir: Path, prefix: str | None) -> int:
    """`--continue [<前缀>]`：**读文件之前**先取租约（§2.5），拿不到就退出 3。"""
    summaries = list_sessions(read_log(ep_dir))
    target, candidates = resume_target(summaries, prefix)
    if candidates:
        print("[会话] 前缀不唯一，候选：", file=sys.stderr)
        for summary in candidates:
            print(f"  {summary.sid[:8]} · {summary.messages} 条消息 · {summary.last_activity}",
                  file=sys.stderr)
        return 2
    if target is None:
        print("[会话] 该期没有可恢复的会话，本次开新会话。")
    with activate_host(ep_dir) as host:
        try:
            host.lease = EpisodeLease.acquire(ep_dir)
        except (SessionLocked, SessionLogBroken) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 3
        if target is not None:
            state = prepare_resume(host, target.sid)
            if state["status"] != "resumed":
                print(f"[会话] 无法恢复（{state['status']}），本次开新会话。")
                host.resume_state = None
        return _run_repl_body(ep_dir)


def resolve_episode_candidates(target: str, *, project: Path | None = None) -> list[Path]:
    """期名 → 候选期 / 卷目录（字面路径，D81 §4.1）。0 个 = 不存在或不合形状，>1 个 = 裸卷名歧义。

    只接受两种形状：`data/episodes/<名>`、`data/episodes/<企划>/<卷>`（可省略 `data/episodes/` 前缀），
    以及落在这两种位置上的绝对路径（字面或期根 resolve 后的形态）。删掉了旧的 `rglob` 回退
    （给 `03-audio` 曾解析到某期的 `03-audio/`）与「工作目录下任何目录」（`pipeline` 曾被当成期）。
    企划目录本身不是期。裸卷名：先在 `project`（卷 / 企划会话所属企划）内解析，再看顶层，
    最后在各企划下找；多个企划下同名 → 全部返回，调用方不取第一个（V1 / V2 三卷同名）。
    """
    ep_root = paths.ROOT / "data" / "episodes"
    raw = str(target).strip()
    if not raw:
        return []
    if Path(raw).is_absolute():
        lit = project_mod.literal_episode_path(raw)
        return [lit] if lit is not None and classify_dir(lit) in ("episode", "volume") else []
    rel = raw.removeprefix("data/episodes/")
    parts = Path(rel).parts
    if not parts or len(parts) > 2 or any(p in (".", "..") for p in parts) or "\\" in rel:
        return []
    if len(parts) == 2:
        cand = ep_root.joinpath(*parts)
        return [cand] if classify_dir(cand) == "volume" else []
    name = parts[0]
    if project is not None:
        proj_lit = project_mod.literal_episode_path(project)
        if proj_lit is not None and classify_dir(proj_lit / name) == "volume":
            return [proj_lit / name]
    top = ep_root / name
    if classify_dir(top) == "episode":
        return [top]
    if not ep_root.is_dir():
        return []
    found = []
    for d in sorted(ep_root.iterdir(), key=lambda p: p.name):
        if d.name.startswith(".") or not d.is_dir():
            continue
        if classify_dir(d / name) == "volume":
            found.append(d / name)
    return found


def explain_episode_target(target: str, *, project: Path | None = None) -> tuple[Path | None, str]:
    """(期目录或 None, 拒因)。拒因区分「企划目录」「歧义」「不存在」三种，供 CLI / 协议 / 工具报错。"""
    cands = resolve_episode_candidates(target, project=project)
    if len(cands) == 1:
        return cands[0], ""
    if len(cands) > 1:
        keys = ", ".join(c.relative_to(paths.ROOT / "data" / "episodes").as_posix() for c in cands)
        return None, f"「{target}」在多个企划下同名，请带企划前缀：{keys}"
    raw = str(target).strip()
    lit = project_mod.literal_episode_path(raw) if Path(raw).is_absolute() else (
        paths.ROOT / "data" / "episodes" / raw.removeprefix("data/episodes/") if raw else None)
    if lit is not None and ".." not in Path(raw).parts and classify_dir(lit) == "project":
        return None, f"「{target}」是企划目录，不是单期：请在桌面端打开该企划会话，或指定具体卷（如 {lit.name}/<卷名>）"
    return None, f"期目录不存在：{target}"


def resolve_episode_target(target: str, *, project: Path | None = None) -> Path | None:
    """将参数解析为期 / 卷目录（字面路径；歧义、企划目录、不合形状一律 None）。"""
    return explain_episode_target(target, project=project)[0]


def _print_idea_non_tty_help() -> None:
    """非 TTY 环境下打印 idea 会话说明（Spec §3.3）。"""
    print(
        "ava idea: 无期选题会话（idea scope）\n"
        "说明: 该模式为交互式选题与立项讨论，无期目录（写期文件前须先建期），需在交互终端（TTY）中运行。\n"
        "会话记录保存在库级 data/_idea/，建期时可用 'ava new <期名> --from-idea' 带入新期。\n"
        "等价手动路径: 人工阅读 data/library/notes/ 中的番剧笔记，确定选题与张力后，运行 'ava new <期名>' 创建新期。"
    )


def _print_cli_help() -> None:
    print(
        "用法: ava [子命令 | <期目录或期名> [指令]]\n\n"
        "常用入口:\n"
        "  ava                                打开期看板并交互选期\n"
        "  ava idea                           进入无期选题讨论会话\n"
        "  ava new <期名> [--from-idea]       新建一期（可带入最近选题讨论）\n"
        "  ava attach-idea <期名> [--sid=...] 把选题讨论补迁进已有空期\n"
        "  ava new-project <企划名>           新建多卷企划\n"
        "  ava new --project <企划> <卷名>    在企划下新建一卷\n"
        "  ava --continue [<会话号前缀>]      恢复最近写入期的上次会话\n"
        "  ava <期名>                         进入该期交互工作台（REPL）\n"
        "  ava <期名> --continue [<前缀>]     恢复该期的指定会话\n"
        "  ava <期名> --sessions              列出该期的历史会话\n"
        "  ava <期名> /status | /voice | /approvals | /run <命令>\n"
    )


def main(argv: list[str] | None = None) -> int:
    """ava 统一入口。"""
    args = argv if argv is not None else sys.argv[1:]

    if args and args[0] in ("-h", "--help"):
        _print_cli_help()
        return 0

    if sys.stdin.isatty():
        with contextlib.suppress(Exception):
            import termios

            if termios.tcgetattr(sys.stdin.fileno())[3] & termios.ECHO:
                import readline  # noqa: F401  # 仅在正常回显终端启用方向键与命令历史编辑

    # D170：--auth-status / --auth-start / --auth-complete / --auth-logout（桌面端与 CLI 共用 JSON 通道）
    if args and args[0].startswith("--auth-"):
        from pipeline.agent.auth import dispatch_auth_cli

        rc = dispatch_auth_cli(args)
        if rc is not None:
            return rc

    # 子命令 0: ava --continue [<会话号前缀>] / ava --sessions（不带期）
    if args and args[0] in ("--continue", "--sessions"):
        if args[0] == "--sessions":
            print("[ERROR] 用法: ava <期名> --sessions（列出该期的历史会话）", file=sys.stderr)
            return 2
        if not sys.stdin.isatty():
            print(f"[ERROR] {args[0]} 只在交互终端可用（非 TTY 不进入 REPL）", file=sys.stderr)
            return 2
        if len(args) > 2:
            print("[ERROR] 用法: ava --continue [<会话号前缀>]", file=sys.stderr)
            return 2
        ep_dir = _latest_episode_with_log()
        if ep_dir is None:
            print("[会话] 没有任何期存在会话记录。")
            return 0
        print(f"[会话] 最近写入的期：{_episode_display_key(ep_dir)}")
        return _continue_repl(ep_dir, args[1] if len(args) > 1 else None)

    # D81：ava new-project <企划名>
    if args and args[0] == "attach-idea":
        from pipeline.agent.idea_ops import attach_idea_cli
        return attach_idea_cli(args[1:])
    if args and args[0] == "new-project":
        if len(args) != 2:
            print("[ERROR] 用法: ava new-project <企划名>", file=sys.stderr)
            return 2
        return create_new_project(args[1])

    # D81：ava new --project <企划> <卷名>
    if args and args[0] == "new" and len(args) >= 2 and args[1] == "--project":
        if len(args) != 4:
            print("[ERROR] 用法: ava new --project <企划> <卷名>", file=sys.stderr)
            return 2
        rc = create_new_episode(args[3], project=args[2])
        if rc != 0 or not sys.stdin.isatty():
            return rc
        return run_repl(paths.ROOT / "data" / "episodes" / args[2] / args[3])

    # D81：/project-meta --dir=<企划目录>（宿主取 00-project.md 解析结果；只读）
    if args and args[0] == "/project-meta":
        flags = [a for a in args[1:] if a.startswith("--dir=")]
        if len(args) != 2 or len(flags) != 1:
            print("[ERROR] 用法: ava /project-meta --dir=<企划目录>", file=sys.stderr)
            return 2
        pdir = project_mod.literal_episode_path(flags[0].split("=", 1)[1])
        if pdir is None or classify_dir(pdir) != "project":
            print(f"[ERROR] 不是企划目录：{flags[0].split('=', 1)[1]}", file=sys.stderr)
            return 2
        print(json.dumps(project_meta_payload(pdir), ensure_ascii=False))
        return 0

    # 子命令 1: ava new <期名> [--from-idea[=<会话号>]]
    if args and args[0] == "new":
        # D58：`--from-idea=<会话号>` 只带这一段选题对话；不带会话号带最近可恢复段
        flag = args[2] if len(args) == 3 else None
        from_idea = flag == "--from-idea" or (flag is not None and flag.startswith("--from-idea="))
        idea_sid = flag.split("=", 1)[1] if from_idea and flag is not None and "=" in flag else None
        if (len(args) != 2 and not from_idea) or (idea_sid is not None and not SESSION_ID.match(idea_sid)):
            print("[ERROR] 用法: ava new <期名> [--from-idea[=<16 位会话号>]]（期名恰好一个）", file=sys.stderr)
            return 2
        rc = create_new_episode(args[1])
        if rc != 0:
            return rc
        new_ep_dir = paths.ROOT / "data" / "episodes" / args[1]
        migrated = False
        if from_idea:
            # Spec 18 §3.2：先建期、后迁移；迁移失败不回滚建期
            rc, migrated = migrate_idea_session(new_ep_dir, idea_sid)
            if rc != 0:
                return rc
        if not sys.stdin.isatty():
            return 0
        if migrated:
            # 迁入段是新期里唯一的会话段：直接接着它聊（§3.4「建期后直接进对话即带着选题记录」）
            return _continue_repl(new_ep_dir, None)
        return run_repl(new_ep_dir)

    # 无参数：看板模式
    if not args:
        ep_root = paths.ROOT / "data" / "episodes"
        if not ep_root.exists():
            print(
                f"[ERROR] data 目录不可达：{ep_root}\n"
                "可能外置硬盘未挂载或尚未初始化。请挂载硬盘或显式指定期目录路径：\n"
                "  ava <期目录路径>",
                file=sys.stderr,
            )
            return 2

        episodes, hidden_count = get_episodes_list()
        print_board(episodes, hidden_count)

        # 非 tty 降级（Spec §2.3 B2-r5）
        if not sys.stdin.isatty():
            return 0

        target = select_episode_interactive(episodes)
        if target == IDEA_KEYWORD:
            return run_agent_loop(None, scope_mode="idea")
        if not target:
            return 0
        return run_repl(target)

    # D57：选题会话的只读列表（桌面端据此显示「继续上次的选题对话」；红线 3：桌面端不自己读会话记录）。
    # 放在 idea 分派块之前：那一块对多余参数一律报错，且它的原文被变异矩阵 M22b / M27a3 钉住
    if args == [IDEA_KEYWORD, "/list-sessions"]:
        idea_dir = paths.ROOT / "data" / IDEA_DIR
        print(json.dumps(_session_rows(read_log(idea_dir), idea_dir), ensure_ascii=False))
        return 0
    # D80：选题对话改名（同期会话版，不取租约）
    if args[:2] == [IDEA_KEYWORD, "/rename-session"]:
        return _rename_session(paths.ROOT / "data" / IDEA_DIR, args[2:])
    # D58：删除一段选题对话 → data/_idea/_agent/session-trash/（同期会话版的退出码）
    if args[:2] == [IDEA_KEYWORD, "/delete-session"]:
        return _delete_session(lambda: acquire_idea_lease(paths.ROOT), args[2:], "先结束选题会话再删除")
    # D66：选题回收站的查看与彻底清空（与期会话同一形状；插在「多余参数报错」之前）
    if args == [IDEA_KEYWORD, "/list-trash"]:
        print(json.dumps(_trash_rows(paths.ROOT / "data" / IDEA_DIR / "_agent" / "session-trash"),
                         ensure_ascii=False))
        return 0
    if args[:2] == [IDEA_KEYWORD, "/purge-trash"]:
        return _purge_trash(paths.ROOT / "data" / IDEA_DIR / "_agent" / "session-trash", args[2:])
    if args[:2] == [IDEA_KEYWORD, "/restore-trash"]:
        return _restore_trash(
            paths.ROOT / "data" / IDEA_DIR,
            lambda: acquire_idea_lease(paths.ROOT),
            args[2:],
            check_data_root=paths.ROOT,
        )

    # 子命令 2: ava idea (无期选题会话)
    if args[0] == IDEA_KEYWORD:
        if len(args) > 1:
            print(f"[ERROR] '{IDEA_KEYWORD}' 不接受多余参数: {' '.join(args[1:])}", file=sys.stderr)
            return 1
        if not sys.stdin.isatty():
            _print_idea_non_tty_help()
            return 0
        return run_agent_loop(None, scope_mode="idea")

    # 传了期目录或期号
    target_arg = args[0]
    ep_dir, why = explain_episode_target(target_arg)
    if not ep_dir:
        # D81：企划会话的会话管理（列表 / 改名 / 删除 / 回收站）认企划目录；其余期级命令照拒
        proj = project_mod.literal_episode_path(target_arg) if Path(target_arg).is_absolute() else None
        if proj is not None and classify_dir(proj) == "project" and len(args) > 1:
            rc = _dispatch_session_admin(proj, args[1:])
            if rc is not None:
                return rc
        print(f"[ERROR] {why}", file=sys.stderr)
        return 1

    # 带子命令，例如 `ava <期> /voice` 或 `ava <期> /run tts`
    if len(args) > 1:
        # Spec 11 §3.1：停机点深度组件的八个子命令按 argv 位置无损取参（等号形式），
        # 与 /approve、/reject 同级，不经 validate_pipeline_command、不进 LLM 工具表。
        rc = _dispatch_stop_point(ep_dir, args[1:])
        if rc is not None:
            return rc

        # Spec 12 §3.1：图片导入（裸形态：图片字节走 stdin；不进 Spec 11 的八命令表）
        rc = _dispatch_import_cover(ep_dir, args[1:], from_stdin=True)
        if rc is not None:
            return rc

        # D45：桌面端会话列表的两个人令
        rc = _dispatch_session_admin(ep_dir, args[1:])
        if rc is not None:
            return rc

        # Spec 9 §2.5：`ava <期> --sessions` 与 `ava <期> --continue [前缀]`
        if args[1] == "--sessions":
            if len(args) != 2:
                print("[ERROR] 用法: ava <期> --sessions", file=sys.stderr)
                return 2
            _print_sessions(ep_dir)
            return 0
        if args[1] == "--continue":
            if len(args) > 3:
                print("[ERROR] 用法: ava <期> --continue [<会话号前缀>]", file=sys.stderr)
                return 2
            if not sys.stdin.isatty():
                print("[ERROR] --continue 只在交互终端可用（非 TTY 不进入 REPL）", file=sys.stderr)
                return 2
            return _continue_repl(ep_dir, args[2] if len(args) > 2 else None)

        # Spec 3 §4.2 (S3-R1/R2/R6)：裸形态 /approvals、/approve、/reject 必须在
        # `sub_cmd = " ".join(args[1:])` 之前按 argv 位置无损取参
        if args[1] == "/approvals":
            if len(args) != 2:
                print("[ERROR] 用法: ava <期> /approvals", file=sys.stderr)
                return 2
            _print_pending_approvals(ep_dir)
            return 0

        if args[1] == "/approve":
            ok_bare = (
                len(args) == 5
                and args[2] in HUMAN_STOPS
                and args[3] == "--id"
                and bool(args[4].strip())
            )
            # S3-R12：09 定稿形态——空格固定位置（与 REPL 同一套语法；shell:false 下
            # argv 元素天然逐字节无损）。args[5:9] = --cover / <路径> / --title / <标题整元素>
            ok_09 = (
                len(args) == 9
                and args[2] == "09"
                and args[3] == "--id"
                and bool(args[4].strip())
                and args[5] == "--cover"
                and args[7] == "--title"
            )
            if not (ok_bare or ok_09):
                print(
                    "[ERROR] 用法: ava <期> /approve <02.5|03.5|05|09> --id <approval_id>"
                    " [--cover <07-cover 相对路径> --title <标题>]（cover/title 仅 09，两个都要给）",
                    file=sys.stderr,
                )
                return 2
            # 结构由 argv 位置定死，语义（封面是否存在、标题长度）一律交领域层拒
            cli_finalize = {"cover": args[6], "title": args[8]} if ok_09 else None
            from pipeline import approvals
            from pipeline.approvals import ApprovalError

            try:
                res = approvals.approve(
                    ep_dir,
                    args[2],  # type: ignore[arg-type]
                    approval_id=args[4],
                    source="cli",
                    finalize=cli_finalize,
                    before_gate=_make_025_before_gate(args[2]),
                )
                print(f"[OK] 已批准 {res.type} ({res.approval_id})")
                return 0
            except ApprovalError as exc:
                print(f"[ERROR] {exc}", file=sys.stderr)
                return 1

        if args[1] == "/reject":
            if (
                len(args) < 7
                or args[2] not in HUMAN_STOPS
                or args[3] != "--id"
                or not args[4].strip()
                or not args[5].strip()
            ):
                print(
                    "[ERROR] 用法: ava <期> /reject <02.5|03.5|05|09> --id <approval_id> <哪段> <问题...>",
                    file=sys.stderr,
                )
                return 2
            problem_str = " ".join(args[6:])
            if not problem_str.strip():
                print(
                    "[ERROR] 用法: ava <期> /reject <02.5|03.5|05|09> --id <approval_id> <哪段> <问题...>",
                    file=sys.stderr,
                )
                return 2
            from pipeline import approvals
            from pipeline.approvals import ApprovalError

            try:
                res = approvals.reject(
                    ep_dir,
                    args[2],  # type: ignore[arg-type]
                    {"target": args[5], "problem": problem_str},
                    approval_id=args[4],
                    source="cli",
                )
                print(f"[OK] 已驳回 {res.type} ({res.approval_id}) → _agent/approval_feedback.md")
                return 0
            except ApprovalError as exc:
                print(f"[ERROR] {exc}", file=sys.stderr)
                return 1

        if args[1] == "/status" and len(args) == 2:
            print(format_status(inspect_episode(ep_dir)))
            return 0
        if args[1] == "/run":
            status = inspect_episode(ep_dir)
            scope = scope_of(status)
            check_code_freeze()
            cmd_line = shlex.join(args[2:]) if len(args) > 2 else ""
            outcome = run_pipeline(
                cmd_line, episode_dir=ep_dir, scope=scope, confirmed=True
            )
            if not outcome["ok"] and outcome["returncode"] is None:
                print(f"[REJECT] {outcome['message']}", file=sys.stderr)
                return 1
            if not outcome["ok"]:
                print(f"[FAIL] {outcome['message']}", file=sys.stderr)
            return outcome["returncode"] or 0
        if args[1] == "/voice" and len(args) == 2:
            return run_voice_session(ep_dir)
        if args[1] == "/patch":
            extra = args[2:]
            if any(arg == "--type" or arg.startswith("--type=") for arg in extra):
                print("[ERROR] /patch 别名已固定为 --type patch，如需指定其他类型请使用 /scout。", file=sys.stderr)
                return 1
            return _exec_scout(ep_dir, ["--type", "patch"] + extra)
        if args[1] == "/scout":
            return _exec_scout(ep_dir, args[2:])

        # Spec 3 §4.2 S3-R5：stdin 非 TTY 且带了未分派的子命令时，报错退出 2，不落入 REPL
        if not sys.stdin.isatty():
            print(
                f"[ERROR] 未识别的子命令：{args[1:]}（非交互环境不进入 REPL）",
                file=sys.stderr,
            )
            return 2

    return run_repl(ep_dir)




if __name__ == "__main__":
    raise SystemExit(main())
