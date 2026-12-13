"""pipeline.tickets：生产中撞到流水线真 bug → 经人卡开一张带现场的工单（D82），并与公开 issues 总表协同闭环。

    python -m pipeline.tickets open    <期目录> --call <tool_call_id> --blocked <工序>
            --symptom <现象> --expected <预期> --repro <最小复现> --why <为什么是代码 bug 而不是用法错误>
    python -m pipeline.tickets list    [<期目录>] [--status <状态>] [--all] [--json]   # 只读：只打系统解析出的字段
    python -m pipeline.tickets show    <工单号>                                        # 只读：同上（兼容归档单）
    python -m pipeline.tickets close   <工单号> --status 已修|不是bug|不修 [--commit <sha|HEAD>] [--resume <命令>] [--issue <Dxx,...>] [--note <说明>]
    python -m pipeline.tickets reopen  <工单号> --note <复现现场/原因> [--episode <期>] [--blocked <工序>]
    python -m pipeline.tickets archive [<工单号>...] [--auto]
    python -m pipeline.tickets inbox   [--all] [--json] [--strict]                     # 开发侧单一只读入口（本地工单 + docs/dev/issues/README.md）

纪律（D82 spec §4 + 2026-12-08 缺陷闭环整合）：
1. 现场由系统按 `tool_call_id` 从**会话日志**取（只认 `k == "msg"`、`origin == "tool"`、退出码非 0 的真跑结果），
   模型只能填现象 / 预期 / 复现 / 为何不是用法错误四个文本字段；
2. 全部文本写入前过 scrub_secrets + scrub_restricted，去重键在脱敏之后算；
3. 工单落在仓库根的 `tickets/`（归档落在 `tickets/archive/`；`.gitignore` 的 `/tickets/` 覆盖整树，写盘前运行时 `git check-ignore` 再查一次）；
4. 所有写盘操作（open / close / reopen / archive）都在 `tickets/.lock`（fcntl）内完成；新单目标已存在不覆盖、加 `-2`、`-3`；
5. stdout 只打工单号、路径、一行摘要与末行 `TICKET_JSON {…}`；list / show 也不出正文（工单原文不进模型上下文）；
6. 唯一的外部调用是 `git`（静态测试守住）；不拉起任何 coding agent；AVA 做片期仅放行 open / list / show。
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from pipeline import paths

# 取值理由见 D82 spec §6.4 与 2026-12-08 整合方案
TICKETS_DIR = "tickets"                 # 人裁决 Q1：仓库内、gitignore
ARCHIVE_SUBDIR = "archive"              # 已结案且无需续跑提醒的旧工单归档子目录，同在 /tickets/ gitignore 覆盖内
ISSUES_DOC_REL = Path("docs/dev/issues/README.md")
TICKET_DIRTY_LIST_MAX = 20              # 现场有哪些未提交改动；超过 20 个本身就说明现场不干净，写「另有 N 个」
TICKET_FIELD_MAX_CHARS = 4000           # 单个模型字段上限：已超过一个作业尾部（4096 字节）的量级，更长多半是又贴了一遍输出
TICKET_WHY_MIN_CHARS = 20               # 只拦「因为是 bug」这类空话；判断真伪的是人
TICKET_RESUME_MAX_CHARS = 200           # 提醒是一行 notice，续跑命令通常是一条 run_pipeline 命令
# WORKFLOW 九步加人工环节编号，再加 D81 企划会话的总装；先后按此表比（§4.8）
BLOCKED_STEPS: tuple[str, ...] = ("01", "02", "02.5", "02.8", "03", "03.5", "04", "05", "06", "07", "08", "09", "总装")
STATUSES = ("待修", "已修", "不是bug", "不修")
STATUS_PLACEHOLDER = "已修 | 不是bug | 不修"
_CALL_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_COMMIT = re.compile(r"[0-9a-f]{7,40}")
_TICKET_ID = re.compile(r"T-\d{8}T\d{6}Z-[0-9a-f]{6}(-\d+)?")
_ISSUE_ID = re.compile(r"[BDN]\d+[a-z]?")
_ISO_TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
# 公开 issues 总表三节固定结构与受控状态前缀（2026-12-08 拍板；供 inbox 与 test_docs_invariants 共用真源）
ISSUE_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("一、待处理 / 复现中", ("待处理", "复现中", "待人审", "待验证")),
    ("二、已施工·待人验收", ("待人验收", "待观察")),
    ("三、暂缓与长期备忘", ("暂缓", "备忘", "观察", "设计边界")),
)
ISSUE_RULES_SECTION = "维护规则"
ISSUE_STATUS_MAX_CHARS = 60             # 受控状态词 + 日期 + 短提交号，禁止在状态列堆测试日志
ISSUE_ROW_MAX_CHARS = 800               # 单行只留核心一句话 + 锚点 + 现行结论/下一步（约 2–3 句），防总表再膨胀回百 KB
# 按正则匹配本机私有路径前缀（兼避 test_repo_guards 对字面外置盘路径的静态守卫）
_PRIVATE_PATH_RE = re.compile(r"(?:^|[\s`'\"(])/(?:Users|Volumes)/")
TOOL_NAMES = ("bash", "run_pipeline")
JSON_MARK = "TICKET_JSON "
FIELDS = (("symptom", "现象"), ("expected", "预期"), ("repro", "最小复现"), ("why", "为什么是代码 bug 而不是用法错误"))


class TicketError(Exception):
    """开单不成立（现场取不到、参数不合规、目录没被 gitignore）。消息直接给人看。"""


# ---------------------------------------------------------------------------
# 脱敏（与 bash / run_pipeline 结果同一套：密钥值 + 受限字样）
# ---------------------------------------------------------------------------


def scrub(text: str, root: Path | None = None) -> str:
    from pipeline.agent.tools import scrub_restricted, scrub_secrets

    return scrub_restricted(scrub_secrets(str(text), root))


# ---------------------------------------------------------------------------
# 现场（§4.2）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Scene:
    tool: str
    command: str
    returncode: int
    stdout_tail: str
    stderr_tail: str
    message: str
    sid: str
    argv: tuple[str, ...]


def collect(ep_dir: Path, call_id: str) -> Scene:
    """按 tool_call_id 从 `<期>/session.jsonl` 取现场；五条规则任一不满足 → TicketError（拒因说明是哪条）。"""
    from pipeline.agent.session_log import find_tool_exchange, parse_lines as _parse_lines, read_log

    if not _CALL_ID.fullmatch(call_id or ""):
        raise TicketError(f"--call 形状不对（[A-Za-z0-9_.:-]，1–128 位）：{call_id!r}")
    records = [r for _line, r in _parse_lines(read_log(ep_dir))[0] if r is not None]
    found = find_tool_exchange(records, call_id)
    if isinstance(found, str):
        raise TicketError(found)
    name, args, result_record = found
    if name not in TOOL_NAMES:
        raise TicketError(f"只能对 bash / run_pipeline 的失败开单，这条是 {name}")
    if result_record.get("origin") != "tool":
        raise TicketError("这条调用没有真正执行（被白名单 / 预检 / 人拒了）：那是用法问题，不是代码 bug")
    try:
        content = json.loads(str((result_record.get("message") or {}).get("content") or ""))
    except (TypeError, ValueError):
        raise TicketError("工具结果不是 JSON 对象，取不到现场") from None
    if not isinstance(content, dict):
        raise TicketError("工具结果不是 JSON 对象，取不到现场")
    result = content.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("returncode"), int) or isinstance(result.get("returncode"), bool):
        raise TicketError("这条调用没有退出码（实现层异常或只校验未执行），不是可开单的失败")
    if result["returncode"] == 0:
        raise TicketError("这条调用退出码为 0，没有失败")
    if name == "run_pipeline":
        argv = tuple(str(a) for a in (result.get("argv") or []))
        command = shlex.join(argv)
    else:
        argv = ()
        command = str((args or {}).get("command", ""))
    return Scene(
        tool=name, command=command, returncode=int(result["returncode"]),
        stdout_tail=str(result.get("stdout_tail") or ""), stderr_tail=str(result.get("stderr_tail") or ""),
        message=str(result.get("message") or result.get("error") or ""),
        sid=str(result_record.get("sid") or ""), argv=argv,
    )


def normalized_command(scene: Scene, ep_dir: Path) -> str:
    """去重用的规范化命令：run_pipeline 取模块名之后的部分、期目录换成 `<期>`；bash 折叠空白。"""
    if scene.tool == "run_pipeline" and "-m" in scene.argv:
        at = scene.argv.index("-m") + 1
        module = scene.argv[at].removeprefix("pipeline.") if at < len(scene.argv) else ""
        eps = {str(ep_dir), str(Path(ep_dir).resolve())}
        rest = ["<期>" if tok in eps else tok for tok in scene.argv[at + 1:]]
        return " ".join([module, *rest])
    return " ".join(scene.command.split())


def error_line(scene: Scene) -> str:
    """报错行 = stderr 尾部最后一个非空行；空则 stdout 的；再空取 message（输出只有尾部，首行不稳定，§三 #4）。"""
    for text in (scene.stderr_tail, scene.stdout_tail, scene.message):
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if lines:
            return lines[-1]
    return ""


# ---------------------------------------------------------------------------
# 仓库状态与工单文件
# ---------------------------------------------------------------------------


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)


def code_version(root: Path) -> str:
    try:
        head = _git(root, "rev-parse", "HEAD").stdout.strip() or "未知"
        dirty = [ln[3:] for ln in _git(root, "status", "--porcelain=v1", "--untracked-files=no").stdout.splitlines() if ln.strip()]
    except OSError:
        return "未知（git 不可用）"
    if not dirty:
        return head
    shown = dirty[:TICKET_DIRTY_LIST_MAX]
    more = f" 另有 {len(dirty) - len(shown)} 个" if len(dirty) > len(shown) else ""
    return f"{head}（有未提交改动：{' '.join(shown)}{more}）"


def require_ignored(root: Path, target: Path) -> None:
    """运行时第二道闸：目标路径必须被 .gitignore 覆盖（公开仓库，工单含输出原文与本机路径）。"""
    try:
        rc = _git(root, "check-ignore", "-q", str(target)).returncode
    except OSError:
        rc = -1
    if rc != 0:
        raise TicketError("tickets/ 没被 gitignore 覆盖（或 git 不可用），拒绝写入（公开仓库）")


def tickets_dir(root: Path | None = None) -> Path:
    return Path(root or paths.ROOT) / TICKETS_DIR


def archive_dir(root: Path | None = None) -> Path:
    return tickets_dir(root) / ARCHIVE_SUBDIR


@contextlib.contextmanager
def _locked(directory: Path) -> Iterator[None]:
    fd = os.open(str(directory / ".lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@dataclass(frozen=True)
class TicketInfo:
    id: str
    path: Path
    status: str
    episode: str
    blocked: str
    key: str
    commit: str
    resume: str
    repros: int
    issues: tuple[str, ...] = ()
    archived: bool = False


@dataclass(frozen=True)
class TicketRecord:
    path: Path
    info: TicketInfo | None
    warnings: tuple[str, ...] = ()


def _section(text: str, title: str) -> str:
    m = re.search(rf"^## {re.escape(title)}[^\n]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return m.group(1) if m else ""


def _field(block: str, key: str) -> str | None:
    m = re.search(rf"^{re.escape(key)}:[ \t]*(.*)$", block, re.M)
    return m.group(1).strip() if m else None


def _parse_issue_tokens(raw: str) -> tuple[tuple[str, ...], bool]:
    """解析 `关联:` / `--issue` 中的编号列表，返回 (合法去重保序编号, 是否存在非法 token)。"""
    cleaned = raw.strip()
    if not cleaned or cleaned in ("—", "-", "无"):
        return (), False
    out: list[str] = []
    seen: set[str] = set()
    bad = False
    for tok in re.split(r"[,，、\s]+", cleaned):
        if not tok:
            continue
        if _ISSUE_ID.fullmatch(tok):
            if tok not in seen:
                seen.add(tok)
                out.append(tok)
        else:
            bad = True
    return tuple(out), bad


def _repro_diagnostics(repro_text: str) -> tuple[int, list[str], bool]:
    """返回 (规范 `### 复现 N` 数量, 复现时间戳列表, 是否含非规范自由正文)。"""
    repros = 0
    times: list[str] = []
    has_freeform = False
    in_repro = False
    for ln in repro_text.splitlines():
        if ln.startswith("### 复现 "):
            repros += 1
            in_repro = True
            continue
        if ln.startswith("### "):
            in_repro = False
            has_freeform = True
            continue
        if in_repro:
            m = re.match(r"^- 时间:[ \t]*(.+)$", ln)
            if m and _ISO_TS.fullmatch(m.group(1).strip()):
                times.append(m.group(1).strip())
        elif ln.strip():
            has_freeform = True
    return repros, times, has_freeform


def inspect_ticket(path: Path, *, archived: bool | None = None) -> TicketRecord:
    """解析系统字段并返回漂移/格式告警（告警文本不含工单正文，防止泄漏进只读输出）。"""
    is_archived = (path.parent.name == ARCHIVE_SUBDIR) if archived is None else archived
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return TicketRecord(path=path, info=None, warnings=("无法读取工单文件",))
    head = text.split("\n## ", 1)[0]
    head_status = _field(head, "状态")
    episode = _field(head, "期")
    blocked = _field(head, "阻塞")
    key = _field(head, "去重键")
    if head_status not in STATUSES or not episode or blocked not in BLOCKED_STEPS or key is None:
        return TicketRecord(path=path, info=None, warnings=("缺少有效头部系统字段（状态/期/阻塞/去重键）",))

    warnings: list[str] = []
    issues, bad_issues = _parse_issue_tokens(_field(head, "关联") or "")
    if bad_issues:
        warnings.append("头部「关联」含非 B/D/N 编号")

    result = _section(text, "处理结果")
    done_raw = _field(result, "状态")
    is_placeholder = done_raw is None or done_raw == "" or done_raw == STATUS_PLACEHOLDER
    status = done_raw if done_raw in STATUSES[1:] else head_status

    if not is_placeholder and done_raw not in STATUSES:
        warnings.append("「处理结果」状态格式不规范，请用 tickets close 规范化")
    elif done_raw in STATUSES and done_raw != head_status:
        warnings.append(f"头尾状态不一致（头部 {head_status} ≠ 处理结果 {done_raw}），请用 tickets close/reopen 同步")
    elif head_status in STATUSES[1:] and is_placeholder:
        warnings.append(f"头部已标 {head_status}，但「处理结果」未填状态，请用 tickets close 补齐")

    commit_raw = _field(result, "提交") or ""
    if commit_raw and not _COMMIT.fullmatch(commit_raw):
        warnings.append("「处理结果」提交不是合法 git hash，请用 tickets close 修正")
    commit = commit_raw if _COMMIT.fullmatch(commit_raw) else ""

    resume_raw = _field(result, "续跑")
    resume = resume_raw.splitlines()[0] if resume_raw else ""

    repros, repro_times, has_freeform_repro = _repro_diagnostics(_section(text, "复现记录"))
    closed_at = _field(result, "时间") or ""
    if status == "已修":
        if has_freeform_repro:
            warnings.append("已修工单的「复现记录」含非规范条目，请确认是否需 tickets reopen")
        if _ISO_TS.fullmatch(closed_at) and any(ts > closed_at for ts in repro_times):
            warnings.append("存在晚于结单时间的复现记录，请用 tickets reopen 重开或重新 close")

    info = TicketInfo(
        id=path.stem, path=path, status=status, episode=episode, blocked=blocked, key=key,
        commit=commit, resume=resume, repros=repros, issues=issues, archived=is_archived,
    )
    return TicketRecord(path=path, info=info, warnings=tuple(warnings))


def parse_ticket(path: Path) -> TicketInfo | None:
    """只解析系统字段：头部 `状态 / 期 / 阻塞 / 去重键 / 关联`、处理结果段的 `状态 / 提交 / 续跑`。解析不了返回 None。"""
    return inspect_ticket(path).info


def _ticket_order(path: Path) -> tuple[str, int, str]:
    """开单先后：工单号里的 UTC 时间，同秒再按 `-2`、`-3` 后缀。文件名字典序不行：`…-2.md` 排在 `….md` 前（'-' < '.'）。"""
    m = _TICKET_ID.fullmatch(path.stem)
    return (path.stem[2:18], int(m.group(1)[1:]) if m and m.group(1) else 1, path.stem)


def scan_tickets(root: Path | None = None, *, include_archived: bool = False) -> list[TicketRecord]:
    """扫描工单（默认仅活跃目录；include_archived=True 时一并扫描 tickets/archive/），按开单先后排。"""
    d = tickets_dir(root)
    if not d.is_dir():
        return []
    paths_list: list[tuple[Path, bool]] = [(p, False) for p in d.glob("T-*.md")]
    if include_archived:
        ad = archive_dir(root)
        if ad.is_dir():
            paths_list.extend((p, True) for p in ad.glob("T-*.md"))
    paths_list.sort(key=lambda pair: _ticket_order(pair[0]))
    return [inspect_ticket(p, archived=arch) for p, arch in paths_list]


def all_tickets(root: Path | None = None, *, include_archived: bool = False) -> tuple[list[TicketInfo], int]:
    """(可解析的工单, 解析失败份数)，按开单先后排（同签名取「上一次」的结论要用最后一张）。"""
    out: list[TicketInfo] = []
    bad = 0
    for rec in scan_tickets(root, include_archived=include_archived):
        if rec.info is None:
            bad += 1
        else:
            out.append(rec.info)
    return out, bad


def _find_ticket_path(ticket_id: str, root: Path, *, include_archived: bool = True) -> Path | None:
    active = tickets_dir(root) / f"{ticket_id}.md"
    if active.is_file():
        return active
    if include_archived:
        archived = archive_dir(root) / f"{ticket_id}.md"
        if archived.is_file():
            return archived
    return None


def _scene_block(scene: Scene, *, when: str, sid: str, version: str, episode: str, root: Path) -> list[str]:
    s = lambda t: scrub(t, root)  # noqa: E731
    fence = lambda body: ["  ```", *[f"  {ln}" for ln in (s(body).splitlines() or [""])], "  ```"]  # noqa: E731
    return [
        f"- 时间: {when}", f"- 会话: {sid}", f"- 代码版本: {s(version)}", f"- 期: {episode}",
        "- 命令:", *fence(scene.command), f"- 退出码: {scene.returncode}",
        "- stderr 尾部:", *fence(scene.stderr_tail), "- stdout 尾部:", *fence(scene.stdout_tail),
        *([f"- 消息: {s(scene.message)}"] if scene.message else []),
    ]


def render(ticket_id: str, *, episode: str, blocked: str, key: str, scene: Scene, fields: dict[str, str],
           when: str, version: str, first_line: str | None, root: Path) -> str:
    lines = [f"# 工单 {ticket_id}", ""]
    if first_line:
        lines += [f"> {first_line}", ""]
    lines += ["状态: 待修", f"期: {episode}", f"阻塞: {blocked}", f"去重键: {key}", "",
              "## 现场（系统采集，勿改）",
              *_scene_block(scene, when=when, sid=scene.sid, version=version, episode=episode, root=root), "",
              "## 模型填写"]
    for name, title in FIELDS:
        lines += [f"### {title}", scrub(fields[name], root), ""]
    lines += ["## 复现记录", "", "## 处理结果（coding agent 填）", f"状态: {STATUS_PLACEHOLDER}", "提交:", "续跑:", ""]
    return "\n".join(lines)


def _repro_block(scene: Scene, *, when: str, version: str, episode: str, root: Path, n: int) -> str:
    return "\n".join([f"### 复现 {n}", *_scene_block(scene, when=when, sid=scene.sid, version=version, episode=episode, root=root), ""])


def _manual_repro_block(*, when: str, version: str, episode: str, note: str, root: Path, n: int) -> str:
    s = lambda t: scrub(t, root)  # noqa: E731
    note_lines = s(note).splitlines() or [""]
    body = [f"### 复现 {n}", f"- 时间: {when}", f"- 代码版本: {s(version)}", f"- 期: {episode}",
            f"- 说明: {note_lines[0]}", *[f"  {ln}" for ln in note_lines[1:]], ""]
    return "\n".join(body)


def _insert_into_repro_section(text: str, block: str) -> str:
    """将复现块追加到 `## 复现记录` 末尾（在 `## 历史处理记录` 或 `## 处理结果` 之前）。"""
    m = re.search(r"^## (?:历史处理记录|处理结果)", text, re.M)
    if m:
        at = m.start()
        prefix = text[:at].rstrip("\n") + "\n\n" if text[:at].strip() else ""
        return prefix + block.rstrip("\n") + "\n\n" + text[at:]
    if "## 复现记录" not in text:
        return text.rstrip("\n") + "\n\n## 复现记录\n\n" + block.rstrip("\n") + "\n"
    return text.rstrip("\n") + "\n\n" + block.rstrip("\n") + "\n"


def _set_header_field(text: str, key: str, value: str, *, after: str | None = None) -> str:
    """更新或插入工单头部单行系统字段，绝不触碰 `## ` 之后的正文。"""
    head, sep, rest = text.partition("\n## ")
    pat = re.compile(rf"^{re.escape(key)}:[ \t]*.*$", re.M)
    new_line = f"{key}: {value}"
    if pat.search(head):
        head = pat.sub(lambda _m: new_line, head, count=1)
    elif after is not None:
        after_pat = re.compile(rf"(^{re.escape(after)}:[ \t]*.*$)", re.M)
        if after_pat.search(head):
            head = after_pat.sub(lambda m: m.group(1) + "\n" + new_line, head, count=1)
        else:
            head = head.rstrip("\n") + "\n" + new_line + "\n"
    else:
        head = head.rstrip("\n") + "\n" + new_line + "\n"
    return head + (sep + rest if sep else "")


def _replace_section(text: str, title: str, new_block: str) -> str:
    """替换整个 `## <title>...` 节；若原文档缺该节则追加到文末。"""
    pat = re.compile(rf"^## {re.escape(title)}[^\n]*\n.*?(?=^## |\Z)", re.M | re.S)
    block = new_block.rstrip("\n") + "\n"
    if pat.search(text):
        return pat.sub(lambda _m: block, text, count=1)
    return text.rstrip("\n") + "\n\n" + block


def _extract_subsections(section_body: str) -> str:
    """保留旧 `## 处理结果` 中手写的 `### ` 子节（如验证记录），避免 `tickets close` 误删历史验证证据。"""
    m = re.search(r"^### ", section_body, re.M)
    return section_body[m.start():].strip() if m else ""


def _resolve_commit(raw_commit: str | None, root: Path, *, required: bool) -> str:
    val = (raw_commit or "").strip()
    if not val:
        if required:
            raise TicketError("状态为「已修」时必须提供 --commit（可传 HEAD 自动解析）")
        return ""
    if val.upper() == "HEAD":
        try:
            res = _git(root, "rev-parse", "--short", "HEAD")
        except OSError:
            raise TicketError("git 不可用，无法解析 --commit HEAD") from None
        sha = res.stdout.strip()
        if res.returncode != 0 or not _COMMIT.fullmatch(sha):
            raise TicketError("当前仓库无法解析 HEAD 提交号，请显式传入 7–40 位 commit sha")
        return sha
    if not _COMMIT.fullmatch(val):
        raise TicketError(f"--commit 不是合法 git hash（需 7–40 位小写十六进制，或传 HEAD）：{val!r}")
    return val


# ---------------------------------------------------------------------------
# 开单规划（审查层的卡面与执行层共用）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OpenPlan:
    episode: str
    blocked: str
    key: str
    scene: Scene
    fields: dict[str, str]
    append_to: TicketInfo | None
    first_line: str | None
    warn: str | None


def episode_key_of(ep_dir: Path, root: Path | None = None) -> str:
    from pipeline.project import episode_key

    parts = episode_key(ep_dir, root)
    if parts is None:
        raise TicketError(f"不在 data/episodes 下：{ep_dir}")
    return "/".join(parts)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m pipeline.tickets", allow_abbrev=False)
    sub = ap.add_subparsers(dest="cmd", required=True)
    op = sub.add_parser("open", allow_abbrev=False)
    op.add_argument("ep")
    op.add_argument("--call", required=True)
    op.add_argument("--blocked", required=True)
    for name, _title in FIELDS:
        op.add_argument(f"--{name}", required=True)
    ls = sub.add_parser("list", allow_abbrev=False)
    ls.add_argument("ep", nargs="?")
    ls.add_argument("--status", choices=STATUSES)
    ls.add_argument("--all", action="store_true")
    ls.add_argument("--json", action="store_true")
    sh = sub.add_parser("show", allow_abbrev=False)
    sh.add_argument("ticket")
    cl = sub.add_parser("close", allow_abbrev=False)
    cl.add_argument("ticket")
    cl.add_argument("--status", required=True, choices=STATUSES[1:])
    cl.add_argument("--commit")
    cl.add_argument("--resume", default=None)
    cl.add_argument("--issue", dest="issues", default=None)
    cl.add_argument("--note", default=None)
    ro = sub.add_parser("reopen", allow_abbrev=False)
    ro.add_argument("ticket")
    ro.add_argument("--note", required=True)
    ro.add_argument("--episode")
    ro.add_argument("--blocked")
    ar = sub.add_parser("archive", allow_abbrev=False)
    ar.add_argument("tickets", nargs="*")
    ar.add_argument("--auto", action="store_true")
    ar.add_argument("--json", action="store_true")
    ib = sub.add_parser("inbox", allow_abbrev=False)
    ib.add_argument("--all", action="store_true")
    ib.add_argument("--json", action="store_true")
    ib.add_argument("--strict", action="store_true")
    return ap


class _ParseFail(Exception):
    pass


def _parse(argv: list[str]) -> argparse.Namespace:
    ap = _parser()
    ap.exit = lambda status=0, message=None: (_ for _ in ()).throw(_ParseFail(message or "参数不合规"))  # type: ignore[method-assign]
    ap.error = lambda message: (_ for _ in ()).throw(_ParseFail(message))  # type: ignore[method-assign]
    for sp in ap._subparsers._group_actions[0].choices.values():  # type: ignore[union-attr]
        sp.exit = ap.exit  # type: ignore[method-assign]
        sp.error = ap.error  # type: ignore[method-assign]
    return ap.parse_args(argv)


def plan_open(ns: argparse.Namespace, root: Path, *, bound_dir: Path | None = None) -> OpenPlan:
    from pipeline.project import classify_dir

    ep_dir = Path(ns.ep)
    if bound_dir is not None and Path(ns.ep).resolve() != Path(bound_dir).resolve():
        raise TicketError("开单的期目录必须是本会话绑定的目录（模型不能指定别的期）")
    kind = classify_dir(ep_dir, root)
    if kind is None:
        raise TicketError(f"不是期 / 卷 / 企划目录：{ep_dir}")
    if ns.blocked not in BLOCKED_STEPS:
        raise TicketError(f"--blocked 只能是 {' '.join(BLOCKED_STEPS)}")
    if (ns.blocked == "总装") != (kind == "project"):
        raise TicketError("--blocked 总装 只在企划会话里有效；企划会话只能报总装")
    fields = {name: str(getattr(ns, name)) for name, _t in FIELDS}
    for name, title in FIELDS:
        if not fields[name].strip():
            raise TicketError(f"--{name}（{title}）不能为空")
        if len(fields[name]) > TICKET_FIELD_MAX_CHARS:
            raise TicketError(f"--{name}（{title}）超过 {TICKET_FIELD_MAX_CHARS} 字：输出原文系统已采集，不用再贴")
    if len(fields["why"].strip()) < TICKET_WHY_MIN_CHARS:
        raise TicketError(f"--why 至少 {TICKET_WHY_MIN_CHARS} 字：写清依据（同一参数在别处能跑、这里报什么、输入格式已核对）")
    scene = collect(ep_dir, ns.call)
    # 去重键在脱敏之后算（红队 R-13）：它原样写进头部与卡面
    key = scrub(f"{normalized_command(scene, ep_dir)} ⟂ {error_line(scene)}", root)
    tickets, _bad = all_tickets(root, include_archived=True)
    same = [t for t in tickets if t.key == key]
    pending = next((t for t in same if not t.archived and t.status == "待修"), None)
    first = None
    if pending is None and same:
        last = same[-1]
        first = (f"与已修工单 {last.id} 同签名，可能是回归" if last.status == "已修"
                 else f"与 {last.id}（结论：{last.status}）同签名，先看上次的结论")
    warn = None
    if scene.returncode == 2 and "usage:" in (scene.stderr_tail + scene.stdout_tail):
        warn = "⚠ 退出码 2 且输出含 usage：多半是参数用法错误，请看清『为什么不是用法错误』再批"
    return OpenPlan(episode=episode_key_of(ep_dir, root), blocked=ns.blocked, key=key, scene=scene, fields=fields,
                    append_to=pending, first_line=first, warn=warn)


def preview(argv: list[str], *, bound_dir: Path | None = None, root: Path | None = None) -> tuple[bool, list[str]]:
    """审查层用（D51 / D60 的 command_preview 先例）：`open` 成立 → (True, 卡面行)；不成立 → (False, 拒因)。"""
    base = Path(root or paths.ROOT)
    try:
        ns = _parse(argv)
    except _ParseFail as exc:
        return False, [f"tickets 参数不合规：{exc}"]
    if ns.cmd != "open":
        return True, []
    try:
        plan = plan_open(ns, base, bound_dir=bound_dir)
    except TicketError as exc:
        return False, [f"开不了单：{exc}"]
    now = _now()
    lines: list[str] = []
    if plan.warn:
        lines.append(plan.warn)
    if plan.append_to is not None:
        lines.append(f"将追加到 {plan.append_to.id}（同命令同报错末行、仍待修）——两次的报错尾部并排：")
        old = plan.append_to.path.read_text(encoding="utf-8")
        old_err = _section(old, "现场（系统采集，勿改）")
        lines += ["── 原单现场 ──", *old_err.strip().splitlines(), "── 这一次 ──",
                  *_scene_block(plan.scene, when=now, sid=plan.scene.sid, version=code_version(base),
                                episode=plan.episode, root=base)]
    else:
        lines.append("将新开一张工单：")
        lines += render("T-（批准后生成）", episode=plan.episode, blocked=plan.blocked, key=plan.key, scene=plan.scene,
                        fields=plan.fields, when=now, version=code_version(base), first_line=plan.first_line,
                        root=base).splitlines()
    return True, lines


def summary_lines(plan: OpenPlan, root: Path) -> list[str]:
    """开单卡的卡面摘要（人选 K1，2026-10-13）：不点开就看到 新开 / 追加、命令、退出码、报错末行与「为什么不是用法错误」。

    工单全文（含通用的执行审批头与完整 argv）仍是卡的 card_text，渲染端收进「工单全文」折叠；终端通道照旧显示全文。
    全部文本过同一套脱敏。
    """
    s = lambda t: scrub(t, root)  # noqa: E731
    head = (f"将追加到 {plan.append_to.id}（同命令同报错末行、仍待修）" if plan.append_to is not None
            else "将新开一张工单（批准后生成工单号）")
    lines = [head]
    if plan.warn:
        lines.append(plan.warn)
    if plan.first_line:
        lines.append(f"> {plan.first_line}")
    lines += [f"命令: {s(plan.scene.command)}", f"退出码: {plan.scene.returncode}", f"报错末行: {s(error_line(plan.scene))}",
              "为什么是代码 bug 而不是用法错误:", *[f"  {ln}" for ln in s(plan.fields['why']).splitlines()]]
    return lines


def preview_summary(argv: list[str], *, bound_dir: Path | None = None, root: Path | None = None) -> list[str] | None:
    """`open` 成立时的卡面摘要；其余（不是 open、不成立）→ None。与 preview 同一份规划（同一会话日志）。"""
    base = Path(root or paths.ROOT)
    try:
        ns = _parse(argv)
        if ns.cmd != "open":
            return None
        return summary_lines(plan_open(ns, base, bound_dir=bound_dir), base)
    except (_ParseFail, TicketError):
        return None


def _stamp() -> str:
    """工单号里的 UTC 秒级时间（文件名不含期名：期名可能带任意字符）。"""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def do_open(ns: argparse.Namespace, root: Path) -> dict[str, Any]:
    plan = plan_open(ns, root)
    d = tickets_dir(root)
    ad = archive_dir(root)
    require_ignored(root, d / "T-x.md")
    d.mkdir(exist_ok=True)   # 只建这一层，且在 check-ignore 通过之后
    when = _now()
    version = code_version(root)
    with _locked(d):
        # 锁内重新查重（两个进程同时开同签名：只有一个新文件）
        tickets, _bad = all_tickets(root, include_archived=True)
        same = [t for t in tickets if t.key == plan.key]
        pending = next((t for t in same if not t.archived and t.status == "待修"), None)
        if pending is not None:
            n = pending.repros + 1
            text = pending.path.read_text(encoding="utf-8")
            block = _repro_block(plan.scene, when=when, version=version, episode=plan.episode, root=root, n=n)
            paths.atomic_write(pending.path, _insert_into_repro_section(text, block))
            return {"id": pending.id, "path": str(pending.path), "appended": True}
        base_id = f"T-{_stamp()}-{hashlib.sha256(plan.key.encode('utf-8')).hexdigest()[:6]}"
        ticket_id, n = base_id, 1
        while (d / f"{ticket_id}.md").exists() or (ad / f"{ticket_id}.md").exists():
            n += 1
            ticket_id = f"{base_id}-{n}"
        target = d / f"{ticket_id}.md"
        require_ignored(root, target)
        paths.atomic_write(target, render(ticket_id, episode=plan.episode, blocked=plan.blocked, key=plan.key,
                                          scene=plan.scene, fields=plan.fields, when=when, version=version,
                                          first_line=plan.first_line, root=root))
        return {"id": ticket_id, "path": str(target), "appended": False}


# ---------------------------------------------------------------------------
# 结构化状态流转：close / reopen / archive（开发侧 CLI，锁内原子写入）
# ---------------------------------------------------------------------------


def do_close(
    ticket_id: str,
    *,
    status: str,
    commit: str | None = None,
    resume: str | None = None,
    issues: str | None = None,
    note: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """原子结单：同步头部 `状态:`/`关联:` 与 `## 处理结果`，防止头尾漂移与非法提交号。"""
    base = Path(root or paths.ROOT)
    if not _TICKET_ID.fullmatch(ticket_id or ""):
        raise TicketError(f"工单号形状不对：{ticket_id!r}")
    if status not in STATUSES[1:]:
        raise TicketError(f"--status 只能是 {' / '.join(STATUSES[1:])}：{status!r}")
    resolved_commit = _resolve_commit(commit, base, required=(status == "已修"))
    parsed_issues: tuple[str, ...] | None = None
    if issues is not None:
        parsed_issues, bad_issues = _parse_issue_tokens(issues)
        if bad_issues:
            raise TicketError(f"--issue 含非法编号（仅收 B/D/N 编号，逗号分隔）：{issues!r}")
    if note is not None and len(note) > TICKET_FIELD_MAX_CHARS:
        raise TicketError(f"--note 超过 {TICKET_FIELD_MAX_CHARS} 字")

    d = tickets_dir(base)
    target = _find_ticket_path(ticket_id, base, include_archived=True)
    if target is None:
        raise TicketError(f"找不到工单：{ticket_id}")
    require_ignored(base, target)
    when = _now()

    with _locked(d):
        target = _find_ticket_path(ticket_id, base, include_archived=True)
        if target is None:
            raise TicketError(f"找不到工单：{ticket_id}")
        rec = inspect_ticket(target)
        if rec.info is None:
            raise TicketError(f"工单头部字段损坏，无法结单：{ticket_id}")
        text = target.read_text(encoding="utf-8")
        old_result = _section(text, "处理结果")

        # 标题与工单文件名对齐（修复历史手工改名遗留）
        text = re.sub(r"^# 工单 [^\n]+$", f"# 工单 {ticket_id}", text, count=1, flags=re.M)
        text = _set_header_field(text, "状态", status)
        final_issues = rec.info.issues if parsed_issues is None else parsed_issues
        if parsed_issues is not None:
            text = _set_header_field(text, "关联", ", ".join(final_issues) if final_issues else "—", after="去重键")

        final_resume = rec.info.resume if resume is None else " ".join(scrub(resume, base).splitlines()).strip()
        if note is None:
            old_note = _field(old_result, "说明") or ""
            final_note = old_note
        else:
            final_note = scrub(note, base).strip()

        res_lines = [
            "## 处理结果（coding agent 填）",
            f"状态: {status}",
            f"时间: {when}",
            f"提交: {resolved_commit}",
            f"续跑: {final_resume}",
        ]
        if final_note:
            note_lines = final_note.splitlines()
            res_lines.append(f"说明: {note_lines[0]}")
            res_lines.extend(f"  {ln}" for ln in note_lines[1:])
        extra_subs = _extract_subsections(old_result)
        if extra_subs:
            res_lines += ["", extra_subs]
        text = _replace_section(text, "处理结果", "\n".join(res_lines))
        paths.atomic_write(target, text)
        return {
            "id": ticket_id,
            "path": str(target),
            "status": status,
            "commit": resolved_commit,
            "resume": final_resume,
            "issues": list(final_issues),
            "archived": target.parent.name == ARCHIVE_SUBDIR,
        }


def do_reopen(
    ticket_id: str,
    *,
    note: str,
    episode: str | None = None,
    blocked: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """重开工单：把旧处理结果归入 `## 历史处理记录`，重置 `待修` 并规范追加 `### 复现 N`；若在归档目录则迁回活跃目录。"""
    base = Path(root or paths.ROOT)
    if not _TICKET_ID.fullmatch(ticket_id or ""):
        raise TicketError(f"工单号形状不对：{ticket_id!r}")
    if not (note or "").strip():
        raise TicketError("--note 不能为空：请说明新复现现象或重开原因")
    if len(note) > TICKET_FIELD_MAX_CHARS:
        raise TicketError(f"--note 超过 {TICKET_FIELD_MAX_CHARS} 字")
    if blocked is not None and blocked not in BLOCKED_STEPS:
        raise TicketError(f"--blocked 只能是 {' '.join(BLOCKED_STEPS)}")

    d = tickets_dir(base)
    active_target = d / f"{ticket_id}.md"
    require_ignored(base, active_target)
    src = _find_ticket_path(ticket_id, base, include_archived=True)
    if src is None:
        raise TicketError(f"找不到工单：{ticket_id}")
    when = _now()
    version = code_version(base)

    with _locked(d):
        src = _find_ticket_path(ticket_id, base, include_archived=True)
        if src is None:
            raise TicketError(f"找不到工单：{ticket_id}")
        was_archived = src.parent.name == ARCHIVE_SUBDIR
        if was_archived and active_target.exists():
            raise TicketError(f"活跃目录已存在同名工单，拒绝覆盖：{active_target.name}")
        rec = inspect_ticket(src)
        if rec.info is None:
            raise TicketError(f"工单头部字段损坏，无法重开：{ticket_id}")

        text = src.read_text(encoding="utf-8")
        old_result = _section(text, "处理结果").strip()
        old_done = _field(old_result, "状态")
        has_old_conclusion = bool(old_result) and (
            old_done not in (None, "", STATUS_PLACEHOLDER) or bool(_field(old_result, "提交")) or bool(_field(old_result, "续跑"))
        )
        if has_old_conclusion:
            hist_entry = f"### 归档处理 {when}\n" + old_result
            if re.search(r"^## 历史处理记录", text, re.M):
                old_hist = _section(text, "历史处理记录").strip()
                merged_hist = f"## 历史处理记录\n\n{old_hist}\n\n{hist_entry}" if old_hist else f"## 历史处理记录\n\n{hist_entry}"
                text = _replace_section(text, "历史处理记录", merged_hist)
            else:
                m_res = re.search(r"^## 处理结果", text, re.M)
                if m_res:
                    prefix = text[:m_res.start()].rstrip("\n") + "\n\n"
                    text = prefix + f"## 历史处理记录\n\n{hist_entry}\n\n" + text[m_res.start():]
                else:
                    text = text.rstrip("\n") + f"\n\n## 历史处理记录\n\n{hist_entry}\n"

        repro_ep = scrub(episode, base).strip() if episode else rec.info.episode
        n = rec.info.repros + 1
        repro = _manual_repro_block(when=when, version=version, episode=repro_ep, note=note, root=base, n=n)
        text = _insert_into_repro_section(text, repro)
        text = _set_header_field(text, "状态", "待修")
        if blocked is not None:
            text = _set_header_field(text, "阻塞", blocked)
        reset_result = "\n".join([
            "## 处理结果（coding agent 填）",
            f"状态: {STATUS_PLACEHOLDER}",
            "提交:",
            "续跑:",
        ])
        text = _replace_section(text, "处理结果", reset_result)
        paths.atomic_write(active_target, text)
        if was_archived:
            src.unlink()
        return {
            "id": ticket_id,
            "path": str(active_target),
            "status": "待修",
            "repros": n,
            "unarchived": was_archived,
        }


def _can_auto_archive(t: TicketInfo, base: Path, *, ep_root: Path, mounted: bool) -> tuple[bool, str]:
    """判定已结单工单是否可自动归档：外置盘未挂载时绝不误归档「已修」单。"""
    if t.status == "待修":
        return False, "待修"
    if t.status in ("不是bug", "不修"):
        return True, t.status
    if not mounted:
        return False, "外置盘未挂载（跳过已修单）"
    ep_path = ep_root / t.episode
    if not ep_path.exists():
        return True, "期目录已不存在"
    fixed, _bad = find_fixed(ep_path, base)
    if any(ft.id == t.id for ft in fixed):
        return False, "尚未过被阻塞工序（保留续跑提醒）"
    return True, "已过被阻塞工序"


def do_archive(
    ticket_ids: list[str] | tuple[str, ...] = (),
    *,
    auto: bool = False,
    root: Path | None = None,
) -> dict[str, Any]:
    """将已结单工单迁入 `tickets/archive/`（永不归档 `待修` 单，且断盘时不误归档 `已修` 单）。"""
    from pipeline import project as project_mod

    base = Path(root or paths.ROOT)
    ids = list(ticket_ids)
    if not ids and not auto:
        raise TicketError("请指定至少一个工单号，或使用 --auto")
    for tid in ids:
        if not _TICKET_ID.fullmatch(tid):
            raise TicketError(f"工单号形状不对：{tid!r}")

    d = tickets_dir(base)
    ad = archive_dir(base)
    require_ignored(base, ad / "T-x.md")
    if not d.is_dir():
        if ids:
            raise TicketError(f"找不到工单：{ids[0]}")
        return {"archived": [], "skipped": [], "unmounted": False}

    with _locked(d):
        targets: list[TicketInfo] = []
        seen: set[str] = set()
        skipped: list[dict[str, str]] = []
        unmounted = False

        # 1) 显式指定的工单：任一不合法或仍待修则整批报错
        for tid in ids:
            if tid in seen:
                continue
            src = d / f"{tid}.md"
            if not src.is_file():
                raise TicketError(f"活跃目录找不到工单：{tid}")
            rec = inspect_ticket(src, archived=False)
            if rec.info is None:
                raise TicketError(f"工单解析失败，无法归档：{tid}")
            if rec.info.status == "待修":
                raise TicketError(f"工单 {tid} 仍为「待修」，不能归档（请先 tickets close）")
            if (ad / src.name).exists():
                raise TicketError(f"归档目录已存在同名工单，拒绝覆盖：{src.name}")
            seen.add(tid)
            targets.append(rec.info)

        # 2) --auto：自动筛选满足条件的已结单活跃工单
        if auto:
            ep_root = project_mod.episodes_root(base)
            mounted = ep_root.is_dir()
            for rec in scan_tickets(base, include_archived=False):
                if rec.info is None:
                    skipped.append({"id": rec.path.stem, "reason": "解析失败"})
                    continue
                t = rec.info
                if t.id in seen:
                    continue
                ok, reason = _can_auto_archive(t, base, ep_root=ep_root, mounted=mounted)
                if not ok:
                    if not mounted and t.status == "已修":
                        unmounted = True
                    skipped.append({"id": t.id, "reason": reason})
                    continue
                if (ad / t.path.name).exists():
                    skipped.append({"id": t.id, "reason": "归档目录已存在同名文件"})
                    continue
                seen.add(t.id)
                targets.append(t)

        archived_ids: list[str] = []
        if targets:
            ad.mkdir(exist_ok=True)
            for t in targets:
                dst = ad / t.path.name
                require_ignored(base, dst)
                os.replace(t.path, dst)
                archived_ids.append(t.id)
        return {"archived": archived_ids, "skipped": skipped, "unmounted": unmounted}


# ---------------------------------------------------------------------------
# 公开 issues 总表解析与统一开发看板（inbox）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IssueRow:
    id: str
    section: str
    status: str
    summary: str
    location: str
    related: str
    next_step: str
    lineno: int
    raw_len: int


@dataclass(frozen=True)
class IssuesReport:
    sections: dict[str, tuple[IssueRow, ...]]
    rows: tuple[IssueRow, ...]
    errors: tuple[str, ...]


def _status_matches_section(status: str, allowed_prefixes: tuple[str, ...]) -> bool:
    for prefix in allowed_prefixes:
        if status == prefix or status.startswith((f"{prefix}（", f"{prefix}(", f"{prefix} ")):
            return True
    return False


def parse_issues_md(text: str) -> IssuesReport:
    """解析并校验 `docs/dev/issues/README.md`（与 tests/test_docs_invariants.py 共用唯一真源）。"""
    allowed_map = {title: prefixes for title, prefixes in ISSUE_SECTIONS}
    expected_headings = {*allowed_map, ISSUE_RULES_SECTION}
    sec_rows: dict[str, list[IssueRow]] = {title: [] for title, _ in ISSUE_SECTIONS}
    all_rows: list[IssueRow] = []
    errors: list[str] = []
    seen_headings: set[str] = set()
    seen_ids: dict[str, int] = {}

    cur_section: str | None = None
    in_fence = False
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue

        # 公开隐私检查：规则说明节允许行内反引号举例，其余所有位置严禁本机绝对路径
        check_line = re.sub(r"`[^`]*`", "", line) if cur_section == ISSUE_RULES_SECTION else line
        if _PRIVATE_PATH_RE.search(check_line):
            errors.append(f"L{lineno}: 公开总表不得含本机绝对路径")

        if line.startswith("## "):
            heading = line[3:].strip()
            cur_section = heading
            if heading in seen_headings:
                errors.append(f"L{lineno}: 重复的二级标题 ## {heading}")
            seen_headings.add(heading)
            if heading not in expected_headings:
                errors.append(f"L{lineno}: 未注册的二级标题 ## {heading}")
            continue

        if cur_section not in allowed_map or not stripped.startswith("|"):
            continue

        raw_cells = [c.strip() for c in re.split(r"(?<!\\)\|", stripped.strip("|"))]
        if not raw_cells:
            continue
        if raw_cells[0] == "编号":
            continue
        if all(re.fullmatch(r":?-{3,}:?", c or "") for c in raw_cells):
            continue

        if len(raw_cells) != 6:
            errors.append(f"L{lineno}: 表格行应为 6 列，实际 {len(raw_cells)} 列")
            continue

        issue_id, status, summary, loc, related, next_step = raw_cells
        if not _ISSUE_ID.fullmatch(issue_id):
            errors.append(f"L{lineno}: 非法编号 {issue_id!r}（仅收 B/D/N 编号）")
        elif issue_id in seen_ids:
            errors.append(f"L{lineno}: 编号 {issue_id} 与 L{seen_ids[issue_id]} 重复")
        else:
            seen_ids[issue_id] = lineno

        if not _status_matches_section(status, allowed_map[cur_section]):
            allowed_str = " / ".join(allowed_map[cur_section])
            errors.append(f"L{lineno} ({issue_id}): 状态 {status!r} 不符合「{cur_section}」允许前缀（{allowed_str}）")
        if len(status) > ISSUE_STATUS_MAX_CHARS:
            errors.append(f"L{lineno} ({issue_id}): 状态列 {len(status)} 字，超过 {ISSUE_STATUS_MAX_CHARS} 字上限")
        if len(line) > ISSUE_ROW_MAX_CHARS:
            errors.append(f"L{lineno} ({issue_id}): 单行 {len(line)} 字，超过 {ISSUE_ROW_MAX_CHARS} 字上限")

        row = IssueRow(
            id=issue_id, section=cur_section, status=status, summary=summary,
            location=loc, related=related, next_step=next_step, lineno=lineno, raw_len=len(line),
        )
        sec_rows[cur_section].append(row)
        all_rows.append(row)

    for req in (*[t for t, _ in ISSUE_SECTIONS], ISSUE_RULES_SECTION):
        if req not in seen_headings:
            errors.append(f"缺少必需二级标题：## {req}")

    return IssuesReport(
        sections={title: tuple(rows) for title, rows in sec_rows.items()},
        rows=tuple(all_rows),
        errors=tuple(errors),
    )


def collect_inbox(root: Path | None = None) -> dict[str, Any]:
    """统一只读采集本地工单（tickets/）与公开问题总表（docs/dev/issues/README.md）。"""
    from pipeline import project as project_mod

    base = Path(root or paths.ROOT)
    active_recs = scan_tickets(base, include_archived=False)
    ad = archive_dir(base)
    archived_count = len(list(ad.glob("T-*.md"))) if ad.is_dir() else 0

    ep_root = project_mod.episodes_root(base)
    mounted = ep_root.is_dir()

    issues_path = base / ISSUES_DOC_REL
    if issues_path.is_file():
        irep = parse_issues_md(issues_path.read_text(encoding="utf-8"))
        issues_errors = list(irep.errors)
        sec_open = irep.sections[ISSUE_SECTIONS[0][0]]
        sec_verify = irep.sections[ISSUE_SECTIONS[1][0]]
        sec_deferred = irep.sections[ISSUE_SECTIONS[2][0]]
    else:
        issues_errors = [f"找不到公开总表：{ISSUES_DOC_REL.as_posix()}"]
        sec_open = sec_verify = sec_deferred = ()

    active_issue_map = {r.id: r.section for r in (*sec_open, *sec_verify, *sec_deferred)}

    pending: list[dict[str, Any]] = []
    fixed_need_resume: list[dict[str, Any]] = []
    archivable: list[dict[str, Any]] = []
    unparsed: list[str] = []
    drifted: list[dict[str, Any]] = []

    for rec in active_recs:
        if rec.info is None:
            unparsed.append(rec.path.name)
            continue
        t = rec.info
        item = _summary(t, base)
        item["issue_links"] = {iid: active_issue_map.get(iid, "已移出/未在总表") for iid in t.issues}
        if rec.warnings:
            drifted.append({"id": t.id, "warnings": list(rec.warnings)})
        if t.status == "待修":
            pending.append(item)
        else:
            ok, reason = _can_auto_archive(t, base, ep_root=ep_root, mounted=mounted)
            if ok:
                archivable.append({**item, "archive_reason": reason})
            else:
                fixed_need_resume.append({**item, "keep_reason": reason})

    def _row_dict(r: IssueRow) -> dict[str, Any]:
        return {"id": r.id, "status": r.status, "summary": r.summary, "location": r.location,
                "related": r.related, "next_step": r.next_step}

    return {
        "tickets": {
            "pending": pending,
            "fixed_active": fixed_need_resume,
            "archivable": archivable,
            "unparsed": unparsed,
            "drifted": drifted,
            "archived_count": archived_count,
            "episodes_mounted": mounted,
        },
        "issues": {
            "open": [_row_dict(r) for r in sec_open],
            "verify": [_row_dict(r) for r in sec_verify],
            "deferred": [_row_dict(r) for r in sec_deferred],
            "errors": issues_errors,
        },
        "has_problems": bool(unparsed or drifted or issues_errors),
    }


def format_inbox(data: dict[str, Any], *, show_all: bool = False) -> str:
    """格式化统一开发待办看板（人读与 coding agent 一眼扫清）。"""
    tk = data["tickets"]
    iss = data["issues"]
    lines: list[str] = ["=== AVA 缺陷统一看板（tickets + docs/dev/issues/README.md） ==="]

    # 1. 本地工单
    lines.append(
        f"\n[本地工单 tickets/] 待修 {len(tk['pending'])} | 待续跑/待判 {len(tk['fixed_active'])} | "
        f"可归档 {len(tk['archivable'])} | 已归档 {tk['archived_count']}"
    )
    if tk["pending"]:
        for t in tk["pending"]:
            link = f"关联 {', '.join(t['issues'])}" if t["issues"] else "未关联公开 issue"
            lines.append(f"  - [待修] {t['id']} | {t['episode']} | 阻塞 {t['blocked']} | 复现 {t['repros']} | {link}")
    if tk["fixed_active"]:
        for t in tk["fixed_active"]:
            lines.append(f"  - [已修] {t['id']} | {t['episode']} | 阻塞 {t['blocked']} | 提交 {t['commit']} | {t['keep_reason']}")
    if tk["archivable"]:
        ids = ", ".join(t["id"] for t in tk["archivable"])
        lines.append(f"  * 可归档（运行 tickets archive --auto）：{ids}")
    if tk["unparsed"]:
        lines.append(f"  ! 解析失败（{len(tk['unparsed'])} 份）：{', '.join(tk['unparsed'])}")
    if tk["drifted"]:
        for d in tk["drifted"]:
            lines.append(f"  ! 状态漂移 {d['id']}：{'；'.join(d['warnings'])}")

    # 2. 公开总表
    lines.append(
        f"\n[公开总表 docs/dev/issues/README.md] 待处理/复现中 {len(iss['open'])} | "
        f"已施工·待人验收 {len(iss['verify'])} | 暂缓与长期备忘 {len(iss['deferred'])}"
    )
    if iss["open"]:
        lines.append("  -- 一、待处理 / 复现中 --")
        for r in iss["open"]:
            lines.append(f"  - {r['id']} | {r['status']} | {r['summary']}")
    if iss["verify"]:
        lines.append("  -- 二、已施工·待人验收 --")
        for r in iss["verify"]:
            lines.append(f"  - {r['id']} | {r['status']} | {r['summary']}")
    if show_all and iss["deferred"]:
        lines.append("  -- 三、暂缓与长期备忘 --")
        for r in iss["deferred"]:
            lines.append(f"  - {r['id']} | {r['status']} | {r['summary']}")
    if iss["errors"]:
        lines.append(f"  ! 总表规范违例（{len(iss['errors'])} 条）：")
        for err in iss["errors"]:
            lines.append(f"    - {err}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 闭环提醒（§4.8）
# ---------------------------------------------------------------------------


def _step_index(step: str) -> int:
    return BLOCKED_STEPS.index(step) if step in BLOCKED_STEPS else -1


def current_step_key(current_step: str) -> str | None:
    """inspect_episode 的 current_step → 工序键（assembly.STEP_KEY_MAP 同一套；03.5 与 04 合成 03.5）。"""
    from pipeline.agent.assembly import step_key_of

    key = step_key_of(current_step)
    return key if key in BLOCKED_STEPS else None


def find_fixed(ep_dir: Path, root: Path | None = None) -> tuple[list[TicketInfo], int]:
    """本期 / 本企划「已修」且还没走过被阻塞工序的工单 (工单, 解析失败份数)。只扫活跃目录，不扫归档。"""
    from pipeline import project as project_mod

    base = Path(root or paths.ROOT)
    tickets, bad = all_tickets(base, include_archived=False)
    try:
        key = episode_key_of(ep_dir, base)
    except TicketError:
        return [], bad
    out: list[TicketInfo] = []
    kind = project_mod.classify_dir(ep_dir, base)
    for t in tickets:
        if t.episode != key or t.status != "已修":
            continue
        if t.blocked == "总装":
            if kind != "project":
                continue
            doc = project_mod.load(Path(ep_dir))
            coll = doc.collection if isinstance(doc, project_mod.ProjectDoc) else None
            ledger = Path(ep_dir) / coll / "04-assembly.json" if coll else None
            if ledger is not None and ledger.exists() and ledger.stat().st_mtime >= t.path.stat().st_mtime:
                continue
            out.append(t)
            continue
        from pipeline.status import inspect_episode

        cur = current_step_key(inspect_episode(Path(ep_dir)).current_step)
        if cur is None or _step_index(cur) <= _step_index(t.blocked):
            out.append(t)
    return out, bad


def resume_line(t: TicketInfo, root: Path | None = None) -> str:
    """`续跑:` 行（coding agent 写的）：单行、过脱敏、超 TICKET_RESUME_MAX_CHARS 截断并标「…」（提醒与 list / show 同一规则）。"""
    resume = scrub(t.resume, root)
    return resume[:TICKET_RESUME_MAX_CHARS] + "…" if len(resume) > TICKET_RESUME_MAX_CHARS else resume


def notice_text(t: TicketInfo, root: Path | None = None) -> str:
    resume = resume_line(t, root)
    return (f"工单 {t.id} 已修（提交 {t.commit or '未填'}），从 {t.blocked} 重跑"
            f"{f'：{resume}' if resume else '（续跑：未填）'}")


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------


def _summary(t: TicketInfo, root: Path | None = None, *, warnings: tuple[str, ...] = ()) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": t.id, "status": t.status, "episode": t.episode, "blocked": t.blocked, "key": t.key,
        "commit": t.commit or "未填", "resume": resume_line(t, root) or "未填", "repros": t.repros,
        "issues": list(t.issues), "archived": t.archived,
    }
    if warnings:
        out["warnings"] = list(warnings)
    return out


def main(argv: list[str] | None = None, *, root: Path | None = None) -> int:
    base = Path(root or paths.ROOT)
    try:
        ns = _parse(list(sys.argv[1:] if argv is None else argv))
    except _ParseFail as exc:
        print(f"[tickets] 参数不合规：{exc}", file=sys.stderr)
        return 2
    try:
        if ns.cmd == "open":
            res = do_open(ns, base)
            t = parse_ticket(Path(res["path"]))
            what = f"追加到 {res['id']}" if res["appended"] else f"已开工单 {res['id']}"
            print(f"[OK] {what} → {TICKETS_DIR}/{Path(res['path']).name}")
            if t is not None:
                print(f"     去重键: {t.key}")
            print(JSON_MARK + json.dumps(res, ensure_ascii=False))
            return 0
        if ns.cmd == "list":
            recs = scan_tickets(base, include_archived=ns.all)
            ep_filter = episode_key_of(Path(ns.ep), base) if ns.ep else None
            rows: list[dict[str, Any]] = []
            bad = 0
            for rec in recs:
                if rec.info is None:
                    bad += 1
                    continue
                t = rec.info
                if ep_filter and t.episode != ep_filter:
                    continue
                if ns.status and t.status != ns.status:
                    continue
                rows.append(_summary(t, base, warnings=rec.warnings))
            if ns.json:
                print(json.dumps({"tickets": rows, "unparsed": bad}, ensure_ascii=False))
            else:
                for r in rows:
                    arch = " [归档]" if r["archived"] else ""
                    iss_part = f" | 关联 {','.join(r['issues'])}" if r["issues"] else ""
                    warn_part = f" | ⚠ {len(r['warnings'])} 项漂移" if r.get("warnings") else ""
                    print(f"{r['id']}{arch} | {r['status']} | {r['episode']} | 阻塞 {r['blocked']} | 复现 {r['repros']} | "
                          f"提交 {r['commit']} | 续跑 {r['resume']}{iss_part}{warn_part}")
                if bad:
                    print(f"另有 {bad} 份工单解析失败")
            return 0
        if ns.cmd == "show":
            if not _TICKET_ID.fullmatch(ns.ticket):
                print(f"[tickets] 工单号形状不对：{ns.ticket}", file=sys.stderr)
                return 2
            path = _find_ticket_path(ns.ticket, base, include_archived=True)
            rec = inspect_ticket(path) if path is not None else None
            if rec is None or rec.info is None:
                print(f"[tickets] 没有这张工单或解析失败：{ns.ticket}", file=sys.stderr)
                return 1
            print(json.dumps(_summary(rec.info, base, warnings=rec.warnings), ensure_ascii=False))
            return 0
        if ns.cmd == "close":
            res = do_close(
                ns.ticket, status=ns.status, commit=ns.commit, resume=ns.resume,
                issues=ns.issues, note=ns.note, root=base,
            )
            print(f"[OK] 已结单 {res['id']} → {res['status']}（提交 {res['commit'] or '未填'}）")
            print(JSON_MARK + json.dumps(res, ensure_ascii=False))
            return 0
        if ns.cmd == "reopen":
            res = do_reopen(ns.ticket, note=ns.note, episode=ns.episode, blocked=ns.blocked, root=base)
            extra = "（已从归档迁回）" if res["unarchived"] else ""
            print(f"[OK] 已重开 {res['id']} → 待修（第 {res['repros']} 次复现）{extra}")
            print(JSON_MARK + json.dumps(res, ensure_ascii=False))
            return 0
        if ns.cmd == "archive":
            res = do_archive(ns.tickets, auto=ns.auto, root=base)
            if ns.json:
                print(json.dumps(res, ensure_ascii=False))
            else:
                if res["archived"]:
                    print(f"[OK] 已归档 {len(res['archived'])} 份：{', '.join(res['archived'])}")
                else:
                    print("[OK] 无可归档工单")
                if res["unmounted"]:
                    print("[WARN] 外置盘未挂载，已跳过依赖期进度的「已修」工单")
                for s in res["skipped"]:
                    print(f"  - 跳过 {s['id']}：{s['reason']}")
            return 0
        if ns.cmd == "inbox":
            data = collect_inbox(base)
            if ns.json:
                print(json.dumps(data, ensure_ascii=False))
            else:
                print(format_inbox(data, show_all=ns.all))
            return 1 if (ns.strict and data["has_problems"]) else 0
        return 2
    except TicketError as exc:
        print(f"[tickets] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
