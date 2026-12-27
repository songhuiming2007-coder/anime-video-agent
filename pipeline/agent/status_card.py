"""状态卡组装器（Spec §1.3, §2.2, §6 PR5；Spec 3 §2.8 引导行）。

输入：期目录与 EpisodeStatus。
输出：每轮独立 user 消息的紧凑状态卡字符串（目标 ≤ 400 字符）。
纪律：
1. 只放元数据，不放文件正文；
2. 产物存在性只报阶段名 + ✓/✗，不写受限路径与内容；
3. 返回前对整串做一次 RESTRICTED_EGRESS_PATTERNS casefold 清洗，命中替换为 [已脱敏]；
4. next_command 剥掉期目录绝对路径前缀。
"""

from __future__ import annotations

import datetime
import difflib
import json
import re
import shlex
from pathlib import Path
from typing import Any

from pipeline import align
from pipeline.agent.bash_guards import extra_bash_danger_tags
from pipeline.agent.resolver import scope_of
from pipeline.agent.tools import DRAFT_FILENAME, SCRIPT_FILENAME, resolve_write_content, scrub_restricted
from pipeline.status import EpisodeStatus, inspect_episode


def _check_artifact_exists(d: Path, rel: str) -> bool:
    try:
        p = d / rel
        return p.exists()
    except Exception:
        return False


def _check_audio_exists(d: Path) -> bool:
    try:
        audio_dir = d / "03-audio"
        if not audio_dir.is_dir():
            return False
        if align.has_valid_audio_manifest(d):
            return True
        return any(
            not f.name.startswith(".") and f.name != "manifest.json"
            for f in audio_dir.iterdir()
        )
    except Exception:
        return False


def _read_human_time_minutes(d: Path) -> float:
    ht_path = d / "human_time.json"
    if not ht_path.exists():
        return 0.0
    try:
        records = json.loads(ht_path.read_text(encoding="utf-8"))
        if isinstance(records, list):
            return sum(r.get("minutes", 0.0) for r in records if isinstance(r, dict))
    except Exception:
        pass
    return 0.0


def _strip_episode_prefix(command: str | None, ep_dir: Path) -> str:
    if not command:
        return "无"
    ep_str = str(ep_dir.resolve())
    cleaned = command.replace(ep_str + "/", "").replace(ep_str, "")
    return re.sub(r"\s+", " ", cleaned).strip() or "无"


def build_status_card(
    ep_dir: Path | str,
    status: EpisodeStatus | None = None,
    scope: str | None = None,
    project_dir: Path | str | None = None,
) -> str:
    """构建每轮独立 user 消息的紧凑状态卡（目标 ≤ 400 字符）。

    D81 §6.3 ⑨：卷会话（`project_dir` 由宿主按树规则给出）首行加「企划 <企划> · 第 N 卷」，N 取卷表。
    """
    d = Path(ep_dir).resolve()
    if status is None:
        status = inspect_episode(d)

    effective_scope = scope or scope_of(status)
    name = status.episode_name or d.name
    step = status.current_step
    blocked_str = "是" if status.is_blocked else "否"
    if status.is_blocked and status.block_reason:
        blocked_str = f"是（{status.block_reason}）"

    next_cmd = _strip_episode_prefix(status.next_command, d)

    has_topic = _check_artifact_exists(d, "01-topic.md")
    has_hero_shots = _check_artifact_exists(d, "01-hero-shots.md")
    has_draft = _check_artifact_exists(d, "02-script.draft.md")
    has_script = _check_artifact_exists(d, "02-script.md")
    has_audio = _check_audio_exists(d)
    has_clips = _check_artifact_exists(d, "04-clips.json")
    has_approved = _check_artifact_exists(d, "04-clips.approved.json")
    has_final = _check_artifact_exists(d, "05-final.mp4")

    checklist = (
        f"选题 {'✓' if has_topic else '✗'} / "
        f"物证表 {'✓' if has_hero_shots else '✗'} / "
        f"草稿 {'✓' if has_draft else '✗'} / "
        f"定稿 {'✓' if has_script else '✗'} / "
        f"配音产物 {'✓' if has_audio else '✗'} / "
        f"排片 {'✓' if has_clips else '✗'} / "
        f"审片 {'✓' if has_approved else '✗'} / "
        f"成片 {'✓' if has_final else '✗'}"
    )

    ht_min = _read_human_time_minutes(d)
    if status.advisories:
        joined_adv = "；".join(status.advisories)
        if len(joined_adv) > 160:
            advisories_str = f"{joined_adv[:157]}…（共 {len(status.advisories)} 条）"
        else:
            advisories_str = joined_adv
    else:
        advisories_str = "无"

    volume_line = ""
    if project_dir is not None:
        from pipeline import project as project_mod

        pdir = Path(project_dir)
        doc = project_mod.load(pdir)
        pname = doc.name if isinstance(doc, project_mod.ProjectDoc) else pdir.name
        seq = project_mod.volume_seq(pdir, Path(ep_dir).name)
        volume_line = f"企划 {pname} · {f'第 {seq} 卷' if seq is not None else '不在卷表'}\n"

    card = (
        f"[状态卡]\n"
        f"{volume_line}"
        f"期名: {name} | 工序: {step} | 阻塞: {blocked_str} | scope: {effective_scope} | 人时: {ht_min:.1f}m\n"
        f"推荐命令: {next_cmd}\n"
        f"产物: {checklist}\n"
        f"提示: {advisories_str}"
    )

    # Spec 3 §2.8 / §4.3：确定性引导行（经 approvals.get_status_card_guidance 一次进锁获取）
    try:
        from pipeline import approvals

        pending_labels, has_uncovered_rejected = approvals.get_status_card_guidance(d)
        guidance_lines: list[str] = []
        full_reject_line = "驳回反馈: _agent/approval_feedback.md（read_artifact 可读）"
        short_reject_line = "驳回反馈: _agent/approval_feedback.md"
        reject_line = ""
        if has_uncovered_rejected:
            reject_line = full_reject_line
            if len(card) + 1 + len(full_reject_line) > 400 and len(card) + 1 + len(short_reject_line) <= 400:
                reject_line = short_reject_line

        if pending_labels:
            extra_len = (1 + len(reject_line)) if reject_line else 0
            full_line = f"待审批: {'、'.join(pending_labels)}（/approvals 查看详情）"
            fallback_line = f"待审批: {len(pending_labels)} 项（/approvals 查看详情）"
            if len(card) + 1 + len(full_line) + extra_len <= 400:
                guidance_lines.append(full_line)
            elif len(card) + 1 + len(fallback_line) + extra_len <= 400:
                guidance_lines.append(fallback_line)
            else:
                if reject_line == full_reject_line:
                    reject_line = short_reject_line
                guidance_lines.append(f"待审批: {len(pending_labels)} 项")

        if reject_line:
            guidance_lines.append(reject_line)

        if guidance_lines:
            card = card + "\n" + "\n".join(guidance_lines)
    except Exception:
        pass
    from pipeline import sources as sources_mod
    if src_line := sources_mod.status_card_line(project_dir if project_dir is not None else d, area="project" if project_dir is not None else "episode", max_chars=max(0, 400 - len(card) - 1)):
        card = card + "\n" + src_line
    card = scrub_restricted(card)
    return card


def build_project_card(project_dir: Path | str) -> str:
    """企划会话的状态卡（D81 §6.3 ⑨）：企划名、卷表（每卷当前工序）、合集期是否有成片、解析错误与对表提示。"""
    from pipeline import project as project_mod

    pdir = Path(project_dir)
    doc = project_mod.load(pdir)
    members = {project_mod.name_key(m.name): m for m in project_mod.project_members(pdir)}
    lines = ["[状态卡]"]
    if doc is None:
        lines.append(f"模式: 企划会话 | 企划目录: {pdir.name} | scope: project")
        lines.append("立项文件: 00-project.md 未立项（写好机读头与卷表后人在卡上批）")
    elif isinstance(doc, project_mod.ParseError):
        lines.append(f"模式: 企划会话 | 企划目录: {pdir.name} | scope: project")
        lines.append(f"立项文件: 00-project.md 解析失败（卷表不可信）：{doc}")
    else:
        lines.append(f"模式: 企划会话 | 企划: {doc.name}（目录 {pdir.name}） | scope: project")
        vols = []
        for v in doc.volumes:
            m = members.get(project_mod.name_key(v.dir))
            if m is None:
                vols.append(f"{v.seq} {v.dir}：目录不存在")
                continue
            st = inspect_episode(m)
            vols.append(f"{v.seq} {v.dir}：{st.current_step}{'（停机点）' if st.is_blocked else ''}")
        lines.append("卷表: " + ("；".join(vols) if vols else "空（先定卷表）"))
        if doc.collection is not None:
            m = members.get(project_mod.name_key(doc.collection))
            has_final = m is not None and (m / "05-final.mp4").exists()
            lines.append(f"合集: {doc.collection}：{'成片 ✓' if has_final else ('成片 ✗' if m is not None else '目录未建')}")
        hints = project_mod.members_vs_table(pdir, doc)
        if hints:
            lines.append("提示: " + "；".join(hints))
    from pipeline import crosscheck, sources as sources_mod
    last = crosscheck.read_summary(pdir)
    if last is not None:
        lines.append(f"上次跨卷检查: {last}")
    if src_line := sources_mod.status_card_line(pdir, area="project"):
        lines.append(src_line)
    lines.append("企划会话只做规划、跨卷审查与总装；卷级工序到卷的会话里跑")
    return scrub_restricted("\n".join(lines))


def build_idea_card() -> str:
    """构建无期选题会话（idea scope）的静态状态卡（纯函数，目标 ≤ 400 字符）。"""
    return (
        "[状态卡]\n"
        "模式: 选题会话（无期） | scope: idea | 期目录: 无（写期文件前须先建期）\n"
        "读域: data/library/ 与跨期 read_status\n"
        "产出落盘: 定稿后调用 create_episode 弹人审卡建期并原地转正（禁经 bash 跑 ava new）；也可在桌面端点「＋ 新建一期」"
    )



# D59：会写 data/library/ 的 asset 侧模块（只读子命令在弹卡前已免卡，到这里的都是写）。
LIBRARY_WRITE_MODULES = frozenset({"acquire", "ingest", "shots", "vindex", "subindex", "faces", "vprobe", "timeline"})


def _matches_flag_prefix(tokens: list[str], full_flag: str) -> bool:
    """匹配完整旗标或其 argparse 缩写前缀（如 --app 匹配 --approve）。"""
    for t in tokens:
        if t.startswith("--") and len(t) > 2 and full_flag.startswith(t):
            return True
    return False


def _sanitize_card_field(val: Any) -> str:
    """单行化并剥离 ANSI / 控制字符（防模型可控字段伪造审批卡面行）。"""
    raw = str(val or "").strip()
    first = raw.splitlines()[0] if raw else ""
    no_ansi = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", first)
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", "", no_ansi).strip()


# D47：写稿卡上的 diff 上限。80 行约一屏，够看清一两段的改动；整篇重写时看头部 + 剩余行数，
# 人一眼知道「它改了全篇」，这本身就是该拒的信号。
CARD_DIFF_MAX_LINES = 80


def _script_diff(target: Path, new: str) -> list[str]:
    """写稿卡的改动预览：与磁盘现版的 unified diff（上下文 2 行：稿件里段落标题与配音行隔一个空行，2 行才看得到改的是哪一段），剥控制字符，超出上限截断并注明。"""
    try:
        old = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ["改动: 新建文件，无现版可比"]
    except (OSError, UnicodeDecodeError) as exc:
        return [f"改动: 读不了磁盘现版（{type(exc).__name__}），无法给出 diff"]
    diff = list(difflib.unified_diff(old.splitlines(), new.splitlines(), "磁盘现版", "写入后", lineterm="", n=2))
    if not diff:
        return ["改动: 与磁盘现版逐字相同"]
    added = sum(1 for d in diff if d.startswith("+") and not d.startswith("+++"))
    removed = sum(1 for d in diff if d.startswith("-") and not d.startswith("---"))
    body = [re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", d) for d in diff[2:]]
    out = [f"改动: +{added} / -{removed} 行"]
    out.extend(body[:CARD_DIFF_MAX_LINES])
    if len(body) > CARD_DIFF_MAX_LINES:
        out.append(f"……另有 {len(body) - CARD_DIFF_MAX_LINES} 行 diff 未显示")
    return out


# ADR-0030（D78）+ 安全审计加固：bash 的「硬危险」——命中即弹卡，未命中免卡。
# 除不可逆或越过人工关卡的操作外，恢复外部网络命令（curl/wget/nc 等）及一切敏感凭据路径访问（无论读写）
# 强制弹卡，阻断间接提示词注入经由 bash 零弹窗窃取并外传本机凭据的攻击链。
_BASH_DANGER_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(^|[\s;&|(])(rm|rmdir|unlink)(\s|$)|\s-delete\b"), "[删除]"),
    (re.compile(r"\bgit\s+(push|reset|rebase|clean)\b"), "[git 改历史/推远端]"),
    (re.compile(r"(^|[\s;&|(])(sudo|su)\s"), "[提权]"),
    (
        re.compile(
            r"\bbrew\s+(install|reinstall|upgrade|uninstall)\b|\bnpm\s+(\S+\s+)*(-g|--global)\b"
            r"|\buv\s+tool\s+install\b|\bpipx\s+install\b"
        ),
        "[全局装依赖]",
    ),
    (
        re.compile(
            r"(?:^|[;&|(`{\n])\s*(?:(?:then|do|else|elif|!)\s+)*(?:env\s+)?(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:(?:nohup|exec|xargs|command|time)\s+)*"
            r"(?:/[^\s;&|()'\"]+/)?"
            r"(?:curl|wget|yt-dlp|youtube-dl|aria2c|gallery-dl|nc|ncat|netcat|socat|scp|sftp|ssh|ftp|telnet|colab)(?=$|[\s;&|)`}])"
            r"|\bcolab_cli(?:\.cli)?\b|\bgoogle-colab-cli\b"
            r"|\b(?:urllib\.request|from\s+urllib\s+import\s+request|http\.client|from\s+http\s+import\s+client"
            r"|socket\.create_connection|requests\.(?:get|post|put|patch|delete|request)"
            r"|httpx\.(?:get|post|put|request|Client)|aiohttp\.ClientSession)\b"
            r"|\bsocket\.socket\s*\("
            r"|\bnode\b[^\n]*\b(?:fetch\s*\(|https?\.(?:request|get)\s*\()"
        ),
        "[网络外传/下载]",
    ),
)
# 敏感凭据与浏览器会话库：无论读或写均强制弹卡（且不开放 session_allow）
_SECRET_ACCESS_PAT = re.compile(
    r"(?i)(?:auth|cloud|agent)\.local\.json"
    r"|\.local\.json\b"
    r"|config/[^\s;&|'\"()]*local"
    r"|config/(?![^\s;&|'\"()]*\.example\.json(?=$|[\s;&|'\"()]))[^\s;&|'\"()]*[*?\[]"
    r"|\b(?:grep\b[^\n]*-(?:[A-Za-z]*[rR]|-recursive)|rg\b|tar\b|zip\b|find\b)[^\n]*(?:^|[\s'\"=/])config/?(?=$|[\s'\"&;|)])"
    r"|cookies\.sqlite\b"
    r"|browser-profile-firefox"
    r"|DevToolsActivePort\b"
    r"|Application(?:\\\s+|\s+)Support/Google/Chrome"
    r"|Login(?:\\\s+|\s+)Data\b"
    r"|Library/Keychains"
    r"|(?:^|[\s'\"=/~])\.ssh(?:/|\b)"
    r"|(?:^|[\s'\"=/~])\.aws(?:/|\b)"
    r"|application_default_credentials\.json\b"
    r"|(?:^|[\s'\"=/~])\.netrc\b"
    r"|(?:^|[\s'\"=/])\.env(?:\.local)?(?=$|[\s'\"&;|)])"
    r"|\bsecurity\b[^\n]*\b(?:find-(?:generic|internet)-password|dump-keychain|export|unlock-keychain)\b"
    r"|\b(?:pipeline\.agent\.auth|collect_stored_secret_values|_load_master_key)\b"
)
_SECRET_ACCESS_TAG = "[访问敏感凭据]"
# Code Freeze 写守卫（读 pipeline/ 源码另由 bash_guards.SOURCE_READ_TAG 拦截；只读非敏感 config/ 不拦）。写法 = 重定向、tee、原地编辑、
# 拷贝 / 移动 / 链接 / 新建；先剥掉 `2>&1`、`>/dev/null` 这类不写文件的重定向
_FREEZE_PATH = re.compile(r"(^|[\s'\"/=])(pipeline|config)/")
_HARMLESS_REDIRECT = re.compile(r"\d?>&\d|&?\d?>{1,2}\s*/dev/null")
_WRITE_FORM = re.compile(
    r">|\btee\b|\bsed\s+(\S+\s+)*-i|\bperl\s+(\S+\s+)*-i|(^|[\s;&|(])(cp|mv|ln|touch|truncate|install|rsync|dd)\s"
)
_FREEZE_TAG = "[写源码/配置] Code Freeze 范围"
# D119：停机点解封物只拦写入，`ls -la 02-diff.patch` 这类只读不弹卡。写法在 _WRITE_FORM 之外再收解释器、
# 下载落盘、解包、git 还原——原规则「字面出现即弹卡」顺带挡住了 `python -c "open('02-diff.patch','w')"`，
# 放开只读不能把这些一起放掉
_UNSEAL_PATH = re.compile(r"02-diff\.patch|04-clips\.approved\.json|07-cover/selected")
_UNSEAL_WRITE = re.compile(
    _WRITE_FORM.pattern
    + r"|(^|[\s;&|(])(python3?|node|ruby|perl|bash|sh|zsh|eval|xargs|tar|unzip)(\s|$)"
    + r"|\b(curl|wget)\b.*\s(-o|-O|--output)\b|\bgit\s+(checkout|restore|mv)\b"
)
_UNSEAL_TAG = "[停机点解封物] 批准只能由人做"
_FORCE_TAG = "[禁用 --force] 增量操作请用 --redo / --apply-patch"
_PIPELINE_REVIEW_RE = re.compile(r"pipeline(?:\.review\b|/review\.py\b)")
_PIPELINE_ANY_RE = re.compile(r"pipeline(?:\.[a-z0-9_]+\b|/[a-z0-9_]+\.py\b)")
_CLI_LONG_FLAG_RE = re.compile(r"(?:^|[\s'\"])(--[a-z][a-z0-9-]*)(?==|$|[\s'\"])")

# D82 §4.4（ADR-0030 危险清单扩充，人裁决 Q3 / Q4，2026-10-12）
_GATED_TAG = "[须人审的流水线命令]"
_TICKETS_PATH = re.compile(r"(^|[\s'\"/=])tickets/")
_TICKETS_TAG = "[写工单目录]"
# 命令词（行首或 ; & | ( 之后，允许前置 env X=1 / X=1 / nohup / exec）。名单 = 本机已装（claude、pi，2026-10-12
# `command -v` 实测）+ 常见 coding agent CLI；静态名单绕得过（python -c 一类），ADR-0030 已接受这一类
CODING_AGENT_COMMANDS: tuple[str, ...] = ("claude", "codex", "opencode", "pi", "aider", "gemini", "cursor-agent")
_CODING_AGENT = re.compile(
    r"(?:^|[;&|(])\s*(?:env\s+)?(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:(?:nohup|exec)\s+)?"
    r"(" + "|".join(re.escape(c) for c in CODING_AGENT_COMMANDS) + r")(?=$|[\s;&|)])"
)
_AGENT_TAG = "[拉起 coding agent]"
# D99：事实库与抓取留档只许经 fact_add / 抓取工具写——事件起因正是 ava 用 bash heredoc 写事实文件
_FACTS_PATH = re.compile(r"facts\.jsonl|fetch-log/")
_FACTS_TAG = "[事实库] 绕过 fact_add / 抓取留档写入"
# 活会话里移动/重命名期目录（或企划目录）会撕裂进程绑定的 episode_dir / cwd 与锁路径，强制弹卡且不开放 session_allow
_EPISODE_MOVE_TAG = "[移动/重命名期目录]"
_EPISODE_TOP_DIR = re.compile(r"(?:^|/)episodes/(?!\.\.?$)[^/]+$")
_EPISODE_VOL_DIR = re.compile(r"(?:^|/)episodes/([^/]+)/([^/]+)$")
_PY_RENAME_OP = re.compile(
    r"\b(?:os\.rename|os\.replace|shutil\.move)\s*\("
    r"|\.\s*rename\s*\("
    r"|\.\s*replace\s*\(\s*(?:[^,()\s]|\([^()]*\))(?:[^,()]|\([^()]*\))*\)"
    r"|\bfrom\s+(?:os|shutil)\s+import\s+[^;\n]*\b(?:rename|replace|move)\b"
)
_PY_EPISODE_TOP_LITERAL = re.compile(
    r"(?:^|[\s'\"=/(,])episodes/+[^/\s'\"&;|)]+(?:/\.?)?(?=$|[\s'\"&;|),])"
)
_PY_EPISODE_VOL_LITERAL = re.compile(
    r"['\"]([^'\"]*episodes/+[^/\s'\"]+/+[^/\s'\"]+)(?:/\.?)?['\"]"
)
_PY_CWD_LITERAL = re.compile(
    r"(?:rename|replace|move)\s*\(\s*['\"]\./?['\"]"
    r"|\bPath\s*\(\s*['\"]\./?['\"]\s*\)(?!\s*/)"
    r"|\bos\.getcwd\s*\(\s*\)(?!\s*/)|\bPath\.cwd\s*\(\s*\)(?!\s*/)"
)
_PY_PARENT_LITERAL = re.compile(
    r"(?:rename|replace|move)\s*\(\s*['\"]\.\./?['\"]"
    r"|\bPath\s*\(\s*['\"]\.\./?['\"]\s*\)(?!\s*/)"
)
_SHELL_SEP_TOKENS = frozenset({";", "&&", "||", "|", "&", "\n"})
_SHELL_WRAPPER_CMDS = frozenset(
    {"env", "command", "nohup", "exec", "time", "sudo", "then", "do", "else", "elif", "!", "{"}
)
_WRAPPER_VALUE_OPTS: dict[str, frozenset[str]] = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "sudo": frozenset({"-u", "-g", "-C", "-p", "-h", "-r", "-t"}),
    "exec": frozenset({"-a"}),
}
_SHELL_SUBSHELL_CMDS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_AMP_REDIR_PAT = re.compile(r"(?:(?<=^)|(?<=[\s;&|()]))(?:[0-9]*[<>]&[0-9-]+|&>>?\s*[^\s;&|()]+)")
_REDIR_OP_ONLY = re.compile(r"^(?:[0-9]*|&)(?:>>|<<-?|<<<|<&|>&|<>|>\|?|<)$")
_REDIR_WITH_TARGET = re.compile(r"^(?:[0-9]*|&)(?:>>|<<-?|<<<|<&|>&|<>|>\|?|<).+")


def _norm_posix(path_str: str) -> str:
    import posixpath

    stripped = path_str.strip()
    if not stripped:
        return ""
    return posixpath.normpath(stripped)


def _episodes_root_from_ep(ep_dir: Path | None) -> Path | None:
    if ep_dir is None:
        return None
    for candidate in (ep_dir, ep_dir.resolve()):
        parts = candidate.parts
        for idx in range(len(parts) - 1, -1, -1):
            if parts[idx] == "episodes":
                return Path(*parts[: idx + 1])
    return None


def _is_volume_ep_dir(ep_dir: Path) -> bool:
    for p in (ep_dir, ep_dir.resolve()):
        parts = p.parts
        if len(parts) >= 3 and parts[-3] == "episodes":
            return True
    return False


def _episode_rel_tails(ep_dir: Path) -> set[str]:
    tails: set[str] = set()
    for p in (ep_dir, ep_dir.resolve()):
        parts = p.parts
        for idx, part in enumerate(parts):
            if part == "episodes" and idx + 1 < len(parts):
                tails.add("/".join(parts[idx:]))
                if idx + 2 < len(parts):
                    tails.add("/".join(parts[idx : idx + 2]))
    return tails


def _is_volume_dir_candidate(norm: str, ep_dir: Path | None) -> bool:
    """判定两段路径 `episodes/<proj>/<seg>` 是否指向企划下的成员卷目录（不误伤普通期子文件或企划内非卷工作子目录）。"""
    m = _EPISODE_VOL_DIR.search(norm)
    if not m:
        return False
    proj, seg = m.group(1), m.group(2)
    if seg in (".", "..") or seg.startswith((".", "_")):
        return False
    disk_candidates: list[Path] = []
    if norm.startswith("/"):
        disk_candidates.append(Path(norm))
    else:
        ep_root = _episodes_root_from_ep(ep_dir)
        if ep_root is not None:
            disk_candidates.append(ep_root / proj / seg)
        from pipeline import paths as pipeline_paths

        disk_candidates.append(pipeline_paths.ROOT / "data" / "episodes" / proj / seg)
    saw_existing = False
    for p in disk_candidates:
        try:
            if (p / "01-topic.md").exists() or (p / "session.jsonl").exists() or (p / "_agent").is_dir():
                return True
            if p.exists():
                # 盘上已存在但不含任何卷标志（01-topic.md / session.jsonl / _agent）：按普通工作子目录或文件放行
                saw_existing = True
                continue
            if (p.parent / "00-project.md").is_file() and not Path(seg).suffix:
                return True
        except OSError:
            continue
    if not saw_existing and ep_dir is not None and _is_volume_ep_dir(ep_dir):
        if ep_dir.parent.name == proj or ep_dir.resolve().parent.name == proj:
            if not Path(seg).suffix:
                return True
    return False


def _expand_pwd(token: str, base_cwd: str | None) -> str:
    if base_cwd is None:
        return token
    for prefix in ("${PWD}", "$PWD"):
        if token == prefix:
            return base_cwd
        if token.startswith(prefix + "/"):
            return base_cwd.rstrip("/") + token[len(prefix) :]
    return token


def _is_episode_dir_operand(
    token: str,
    episode_dir: Path | str | None,
    *,
    virtual_cwd: str | None = None,
) -> bool:
    import posixpath

    raw = token.strip()
    if not raw:
        return False
    ep = Path(episode_dir) if episode_dir is not None else None
    base_cwd = virtual_cwd if virtual_cwd is not None else (str(ep) if ep is not None else None)
    expanded = _expand_pwd(raw, base_cwd)
    norm = _norm_posix(expanded)
    if not norm:
        return False

    candidates: list[str] = [norm]
    if base_cwd is not None and not norm.startswith("/"):
        joined = posixpath.normpath(posixpath.join(base_cwd, norm))
        if joined not in candidates:
            candidates.append(joined)

    protected_exact: set[str] = set()
    protected_tails: set[str] = set()
    if ep is not None:
        ep_res = ep.resolve()
        protected_exact.update({_norm_posix(str(ep)), _norm_posix(str(ep_res))})
        if _is_volume_ep_dir(ep):
            protected_exact.update({_norm_posix(str(ep.parent)), _norm_posix(str(ep_res.parent))})
        protected_tails = _episode_rel_tails(ep)

    for cand in candidates:
        if _EPISODE_TOP_DIR.search(cand):
            return True
        if cand in protected_exact:
            return True
        for tail in protected_tails:
            if cand == tail or cand.endswith("/" + tail):
                return True
        if _is_volume_dir_candidate(cand, ep):
            return True
    return False


def _split_shell_segments(command: str) -> list[list[str]]:
    """按 shell 控制分隔符（含换行）拆分子命令词列表；保留 `(` / `)` 为独立标记以支持子 shell `cd` 栈。"""
    normalized = _AMP_REDIR_PAT.sub(" ", re.sub(r"\\\r?\n", "", command))
    try:
        lex = shlex.shlex(normalized, posix=True, punctuation_chars=";&|()\n")
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        lex.commenters = ""
        tokens = list(lex)
    except ValueError:
        tokens = []
        for line in normalized.splitlines():
            for part in re.split(r"(&&|\|\||[;&|()])", line):
                part = part.strip()
                if not part:
                    continue
                if part in _SHELL_SEP_TOKENS or part in ("(", ")"):
                    tokens.append(part)
                else:
                    tokens.extend(part.split())
            tokens.append("\n")
    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok in ("(", ")"):
            if cur:
                segments.append(cur)
                cur = []
            segments.append([tok])
            continue
        if tok in _SHELL_SEP_TOKENS or (tok and set(tok) <= {";", "&", "|", "\n"}):
            if cur:
                segments.append(cur)
                cur = []
            continue
        cur.append(tok)
    if cur:
        segments.append(cur)
    return segments


def _strip_redirections(tokens: list[str]) -> list[str]:
    """剥离 shell 重定向词（如 `2>/dev/null`、`2>` + target、`>/tmp/x`），避免把目标目录挤进 mv 源列表。"""
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if _REDIR_WITH_TARGET.match(tok):
            i += 1
            continue
        if _REDIR_OP_ONLY.match(tok):
            i += 2
            continue
        out.append(tok)
        i += 1
    return out


def _mv_sources(args: list[str]) -> list[str]:
    """提取 mv 命令的源操作数（忽略选项与重定向；支持 `-t/dir`、`-ft /dir`、`--target-directory`）。"""
    cleaned = _strip_redirections(args)
    pos: list[str] = []
    has_target_dir = False
    after_ddash = False
    i = 0
    while i < len(cleaned):
        a = cleaned[i]
        if after_ddash:
            pos.append(a)
            i += 1
            continue
        if a == "--":
            after_ddash = True
            i += 1
            continue
        if a in ("-t", "--target-directory"):
            has_target_dir = True
            i += 2
            continue
        if a.startswith("--target-directory="):
            has_target_dir = True
            i += 1
            continue
        if a in ("-S", "--suffix"):
            i += 2
            continue
        if a.startswith("--suffix="):
            i += 1
            continue
        if a.startswith("-") and not a.startswith("--") and len(a) > 1:
            flags = a[1:]
            consumed = False
            for j, ch in enumerate(flags):
                if ch == "t":
                    has_target_dir = True
                    i += 2 if j == len(flags) - 1 else 1
                    consumed = True
                    break
                if ch == "S":
                    i += 2 if j == len(flags) - 1 else 1
                    consumed = True
                    break
            if not consumed:
                i += 1
            continue
        if a.startswith("--"):
            i += 1
            continue
        pos.append(a)
        i += 1
    if has_target_dir:
        return pos
    return pos[:-1] if len(pos) >= 2 else pos


def _advance_virtual_cwd(cur_cwd: str | None, target: str) -> str | None:
    import posixpath

    raw = target.strip()
    if not raw or raw == "-" or raw.startswith("~"):
        return None
    expanded = _expand_pwd(raw, cur_cwd)
    if expanded.startswith("/"):
        return posixpath.normpath(expanded)
    if cur_cwd is None:
        return posixpath.normpath(expanded)
    return posixpath.normpath(posixpath.join(cur_cwd, expanded))


def _py_boundary_hit(command: str, needle: str) -> bool:
    if not needle:
        return False
    pat = re.compile(rf"(?:^|[\s'\"=/(,]){re.escape(needle)}(?:/\.?)?(?=$|[\s'\"&;|),])")
    return pat.search(command) is not None


def _episode_move_hit(
    command: str,
    episode_dir: Path | str | None = None,
    *,
    _cwd: str | None = None,
    _depth: int = 0,
) -> bool:
    """判定命令是否试图移动/重命名顶层期/企划目录、企划成员卷目录或当前活期目录（放行期内子文件改名及往期目录移入文件）。"""
    ep = Path(episode_dir) if episode_dir is not None else None
    virtual_cwd: str | None = _cwd if _cwd is not None else (_norm_posix(str(ep)) if ep is not None else None)
    cwd_stack: list[str | None] = []
    dir_stack: list[str | None] = []

    for raw_seg in _split_shell_segments(command):
        if raw_seg == ["("]:
            cwd_stack.append(virtual_cwd)
            continue
        if raw_seg == [")"]:
            if cwd_stack:
                virtual_cwd = cwd_stack.pop()
            continue
        seg = _strip_redirections(raw_seg)
        if not seg or seg[0].startswith("#"):
            continue
        seg_cwd = virtual_cwd
        idx = 0
        while idx < len(seg):
            w = seg[idx]
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
                idx += 1
                continue
            w_base = w.rsplit("/", 1)[-1]
            if w_base in _SHELL_WRAPPER_CMDS:
                val_opts = _WRAPPER_VALUE_OPTS.get(w_base, frozenset())
                idx += 1
                while idx < len(seg) and seg[idx].startswith("-") and seg[idx] != "-":
                    opt = seg[idx]
                    if opt == "--":
                        idx += 1
                        break
                    if w_base == "env" and opt.startswith("--chdir="):
                        seg_cwd = _advance_virtual_cwd(seg_cwd, opt.split("=", 1)[1])
                        idx += 1
                        continue
                    if opt in val_opts:
                        if w_base == "env" and opt in ("-C", "--chdir") and idx + 1 < len(seg):
                            seg_cwd = _advance_virtual_cwd(seg_cwd, seg[idx + 1])
                        idx += 2
                        continue
                    idx += 1
                continue
            break
        if idx >= len(seg):
            continue
        head = seg[idx]
        head_base = head.rsplit("/", 1)[-1]
        if head_base in ("cd", "pushd"):
            cd_target: str | None = None
            j = idx + 1
            while j < len(seg):
                a = seg[j]
                if a == "--":
                    if j + 1 < len(seg):
                        cd_target = seg[j + 1]
                    break
                if a.startswith("-") and a != "-":
                    j += 1
                    continue
                cd_target = a
                break
            if head_base == "pushd" and cd_target is not None:
                dir_stack.append(virtual_cwd)
            virtual_cwd = _advance_virtual_cwd(seg_cwd, cd_target or "") if cd_target is not None else None
            continue
        if head_base == "popd":
            if dir_stack:
                virtual_cwd = dir_stack.pop()
            continue
        if head_base == "eval" and _depth < 3:
            eval_args = seg[idx + 1 :]
            if eval_args and eval_args[0] == "--":
                eval_args = eval_args[1:]
            if eval_args and _episode_move_hit(
                " ".join(eval_args), episode_dir=ep, _cwd=seg_cwd, _depth=_depth + 1
            ):
                return True
            continue
        if head_base in _SHELL_SUBSHELL_CMDS and _depth < 3:
            j = idx + 1
            while j < len(seg):
                a = seg[j]
                if a == "--":
                    break
                if a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
                    script_idx = j + 1
                    if script_idx < len(seg) and seg[script_idx] == "--":
                        script_idx += 1
                    if script_idx < len(seg) and _episode_move_hit(
                        seg[script_idx], episode_dir=ep, _cwd=seg_cwd, _depth=_depth + 1
                    ):
                        return True
                    break
                j += 1
            continue
        if head_base == "mv":
            for src in _mv_sources(seg[idx + 1 :]):
                if _is_episode_dir_operand(src, ep, virtual_cwd=seg_cwd):
                    return True

    if _PY_RENAME_OP.search(command):
        if _PY_EPISODE_TOP_LITERAL.search(command):
            return True
        for m in _PY_EPISODE_VOL_LITERAL.finditer(command):
            if _is_volume_dir_candidate(_norm_posix(m.group(1)), ep):
                return True
        if ep is not None:
            if _PY_CWD_LITERAL.search(command):
                return True
            if _is_volume_ep_dir(ep) and _PY_PARENT_LITERAL.search(command):
                return True
            needles = {
                _norm_posix(str(ep)),
                _norm_posix(str(ep.resolve())),
                f"../{ep.name}",
                *_episode_rel_tails(ep),
            }
            if _is_volume_ep_dir(ep):
                needles.add(_norm_posix(str(ep.parent)))
                needles.add(_norm_posix(str(ep.resolve().parent)))
            for needle in needles:
                if _py_boundary_hit(command, needle):
                    return True
    return False


def _gated_pipeline_hit(command: str) -> bool:
    """命令里出现 `pipeline.<模块>` / `pipeline/<模块>.py` / `ava-<模块>`，且其后**任意位置**出现该模块须人审的子命令词。

    不要求紧挨着（红队 R-6）：`python -m pipeline.corrections -- global …`、`-m 'pipeline.corrections'`、`ava-tickets close` 都能拦。
    规则从 tools.HUMAN_GATED_COMMANDS 生成，不另写清单。
    """
    from pipeline.agent.tools import HUMAN_GATED_COMMANDS

    for module, sub in HUMAN_GATED_COMMANDS:
        pat = rf"(?:pipeline(?:\.{re.escape(module)}\b|/{re.escape(module)}\.py\b)|(?<![\w-])ava-{re.escape(module)}\b)"
        for m in re.finditer(pat, command):
            if sub is None or re.search(rf"(^|[\s'\"=]){re.escape(sub)}($|[\s'\"])", command[m.end():]):
                return True
    return False


def _pipeline_unseal_hit(command: str) -> bool:
    """bash 直调 `pipeline.review --approve` / `--confirm-patch`（含 argparse 前缀缩写），按停机点解封物拦。"""
    for m in _PIPELINE_REVIEW_RE.finditer(command):
        tail = command[m.end():]
        for fm in _CLI_LONG_FLAG_RE.finditer(tail):
            flag = fm.group(1)
            if len(flag) >= 3 and ("--approve".startswith(flag) or "--confirm-patch".startswith(flag)):
                return True
    return False


def _pipeline_force_hit(command: str) -> bool:
    """bash 直调 `pipeline.<模块> --force` / `--force-all`（含 argparse 前缀缩写），按禁用 --force 拦。"""
    for m in _PIPELINE_ANY_RE.finditer(command):
        tail = command[m.end():]
        for fm in _CLI_LONG_FLAG_RE.finditer(tail):
            flag = fm.group(1)
            if len(flag) >= 3 and ("--force".startswith(flag) or "--force-all".startswith(flag)):
                return True
    return False


def bash_danger_tags(command: str, *, episode_dir: Path | str | None = None) -> list[str]:
    """bash 命令命中的硬危险标记（按规则表顺序，去重）。非空即弹卡（ADR-0030 决策 1）。"""
    tags = [tag for pat, tag in _BASH_DANGER_RULES if pat.search(command)]
    if _SECRET_ACCESS_PAT.search(command):
        tags.append(_SECRET_ACCESS_TAG)
    stripped = _HARMLESS_REDIRECT.sub(" ", command)
    if (_UNSEAL_PATH.search(stripped) and _UNSEAL_WRITE.search(stripped)) or _pipeline_unseal_hit(command):
        tags.append(_UNSEAL_TAG)
    if _pipeline_force_hit(command):
        tags.append(_FORCE_TAG)
    is_freeze_write = bool(_FREEZE_PATH.search(stripped) and _WRITE_FORM.search(stripped))
    if is_freeze_write:
        tags.append(_FREEZE_TAG)
    if _gated_pipeline_hit(command):
        tags.append(_GATED_TAG)
    if _TICKETS_PATH.search(stripped) and _WRITE_FORM.search(stripped):
        tags.append(_TICKETS_TAG)
    if _CODING_AGENT.search(command):
        tags.append(_AGENT_TAG)
    if _FACTS_PATH.search(stripped) and _WRITE_FORM.search(stripped):
        tags.append(_FACTS_TAG)
    if _episode_move_hit(command, episode_dir=episode_dir):
        tags.append(_EPISODE_MOVE_TAG)
    tags.extend(extra_bash_danger_tags(command, stripped=stripped, is_freeze_write=is_freeze_write, episode_dir=episode_dir))
    return list(dict.fromkeys(tags))


def chrome_danger_tags(args: dict[str, Any], *, root: Path | None = None) -> list[str]:
    """chrome 工具命中的硬危险标记：默认日常公开浏览与非高敏自有后台页免卡，硬危险全部弹卡。"""
    from pipeline.agent.web_chrome import (
        coerce_bool_flag,
        coerce_page_id,
        is_owned_page,
        is_sensitive_host,
        known_page_url,
        load_chrome_section,
    )

    action = str(args.get("action") or "").strip()
    pid = coerce_page_id(args.get("page_id"))
    tags: list[str] = []

    if action == "evaluate":
        tags.append("[JS 执行]")

    if (pid is not None and not is_owned_page(pid)) or coerce_bool_flag(args.get("allow_existing"), False):
        if action != "list_pages" and action != "open":
            tags.append("[用户既有标签页]")

    # 高敏站点防护覆盖全部读写/打开/导航/截图/抓包动作（仅 list_pages 与 close 除外），
    # 防止在主力 Chrome 后台静默打开并读取邮件、开发控制台或账密页面。
    if action not in {"list_pages", "close"}:
        try:
            sensitive_hosts = load_chrome_section(root).sensitive_hosts
        except Exception:
            sensitive_hosts = None
        # 同时检查页表登记的真实 URL 与参数 url：防止模型传无关 args.url 遮蔽高敏页判定
        candidate_urls = (known_page_url(pid), str(args.get("url") or "").strip())
        if any(u and is_sensitive_host(u, sensitive_hosts) for u in candidate_urls):
            tags.append("[高敏站点交互]")

    return tags


def render_approval_card(
    name: str,
    args: dict[str, Any],
    argv: list[str] | None = None,
    stop_label: str | None = None,
    *,
    target_exists: bool | None = None,
    episode_dir: Path | str | None = None,
    memory_preview: list[str] | None = None,
    command_preview: list[str] | None = None,
    root: Path | None = None,
) -> str:
    """标准化人机审批卡片渲染纯函数（Spec §3.2, §6 PR6）。

    版式：
    1. 执行审批（run_pipeline 普通命令 / render 长任务）
    2. 计费审批（run_pipeline cloud up/run/push/pull）
    3. 写入审批（write_episode_file）
    4. 记忆写入审批（write_memory；全文由 memory.render_plan_preview 给出）
    危险标记由宿主静态规则打，不依赖模型自报。
    """
    args = dict(args or {})
    argv_list = list(argv) if argv is not None else []

    if name == "create_episode":
        from pipeline.agent.idea_ops import render_create_episode_card
        return render_create_episode_card(args)
    if name == "write_memory":
        lines = [
            "┌─ 记忆写入审批 ──────────────────────────────────",
            f"│ 工具: {name}",
            "│ 危险标记: [跨期记忆] 批准后写入跨期记忆，影响后续会话——请确认下方全文",
        ]
        for raw in memory_preview or []:
            lines.extend(f"│ {piece}" for piece in str(raw).split("\n"))
        lines.append("└─ 执行? [y/N]: ")
        return "\n".join(lines)

    if name == "write_episode_file":
        raw_filename = str(args.get("filename", "")).strip()
        first_line = raw_filename.splitlines()[0] if raw_filename else ""
        filename = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", first_line).strip()
        ep = episode_dir or args.get("episode_dir")
        # D48：edits 写法在磁盘现版上算出全文，卡上的 diff 就是将要落盘的内容；算不出时 review 已在弹卡前拒
        try:
            content = resolve_write_content(ep, args)
        except (ValueError, PermissionError):
            content = args.get("content", "")
        content_bytes = len(content.encode("utf-8")) if isinstance(content, str) else 0
        size_kb = content_bytes / 1024
        size_str = f"{size_kb:.1f} KB" if size_kb >= 0.1 else f"{content_bytes} B"

        is_overwrite = target_exists
        if is_overwrite is None:
            ep = episode_dir or args.get("episode_dir")
            if ep and filename:
                try:
                    is_overwrite = (Path(ep) / filename).exists()
                except Exception:
                    is_overwrite = False
            else:
                is_overwrite = False

        danger_parts: list[str] = []
        if is_overwrite:
            status_str = "覆盖现有文件"
            if "draft" in filename:
                danger_parts.append("[覆盖] 现有草稿将被替换")
            else:
                danger_parts.append("[覆盖] 现有文件将被替换")
        else:
            status_str = "新建文件"

        if filename == SCRIPT_FILENAME and ep:
            # D47：定稿被改之后，已有的封板与配音都可能过期——只提示，不拒
            if (Path(ep) / "02-diff.patch").exists():
                danger_parts.append("改后封板失效，需重新封板")
            if align.has_valid_audio_manifest(Path(ep)):
                danger_parts.append("已配音，改动段落需 tts --redo")

        danger_str = "；".join(danger_parts) if danger_parts else "无"

        target_str = f"{filename}（{size_str}，{status_str}）" if filename else size_str
        lines = [
            "┌─ 写入审批 ──────────────────────────────────────────",
            f"│ 工具: {name}",
            f"│ 目标: {target_str}",
            f"│ 危险标记: {danger_str}",
        ]
        if filename in (SCRIPT_FILENAME, DRAFT_FILENAME) and ep and isinstance(content, str):
            lines.extend(f"│ {ln}" for ln in _script_diff(Path(ep) / filename, content))
        if command_preview:
            # D81 §4.4：企划立项文件——机读字段逐行 diff + 全文 diff（审查层算好，人看到的就是将要落盘的）
            lines.extend(f"│ {_sanitize_card_field(ln)}" for ln in command_preview)
        lines.append("└─ 执行? [y/N]: ")
        return "\n".join(lines)

    if name == "write_note":
        # D61 / ADR-0028：笔记是所有期共用的事实源——卡上给目标、理由与 diff（新建给开头若干行）
        from pipeline.agent.tools import note_target, resolve_note_content

        try:
            dest = note_target(args)
            content = resolve_note_content(args)
        except (ValueError, PermissionError, OSError):
            dest, content = None, args.get("content") if isinstance(args.get("content"), str) else ""
        content_bytes = len(content.encode("utf-8"))
        size_str = f"{content_bytes / 1024:.1f} KB" if content_bytes >= 100 else f"{content_bytes} B"
        exists = bool(dest and dest.exists())
        kind = "终审表" if str(args.get("target")) == "review" else "笔记"
        lines = [
            "┌─ 笔记写入审批 ──────────────────────────────────────",
            f"│ 工具: {name}",
            f"│ 目标: data/library/notes/{dest.name if dest else '?'}（{kind}，{size_str}，"
            f"{'覆盖现有文件，旧版留底 notes/_history/' if exists else '新建文件'}）",
            "│ 危险标记: [素材库·所有期共用] 写稿 agent 照着笔记写，笔记错会传给之后每一期",
            f"│ 理由: {_sanitize_card_field(args.get('reason', '')) or '（未给）'}",
        ]
        if exists:
            lines.extend(f"│ {ln}" for ln in _script_diff(dest, content))
        else:
            head = content.splitlines()
            lines.append(f"│ 新建 {len(head)} 行，开头：")
            lines.extend(f"│ + {_sanitize_card_field(ln)}" for ln in head[:CARD_DIFF_MAX_LINES // 2])
        lines.append("└─ 执行? [y/N]: ")
        return "\n".join(lines)

    if name == "bash":
        command = str(args.get("command", ""))
        purpose = _sanitize_card_field(args.get("description")) or "（未说明）"
        tags = bash_danger_tags(command, episode_dir=episode_dir)
        lines = [
            "┌─ 命令审批 ──────────────────────────────────────",
            f"│ 工具: {name}",
            # 危险标记行必须排在一切模型可控字段（用途、命令原文）之前：session 取卡面第一处
            # 「危险标记:」，用途或命令里夹带的同样字样骗不过
            f"│ 危险标记: {' '.join(tags) if tags else '无'}",
            f"│ 用途: {purpose}",
            f"│ 目录: {episode_dir or '仓库根'}",
            "│ 命令:",
        ]
        cmd_lines = command.splitlines() or [""]
        for raw in cmd_lines[:CARD_DIFF_MAX_LINES]:
            lines.append("│   " + re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", raw))
        if len(cmd_lines) > CARD_DIFF_MAX_LINES:
            lines.append(f"│   ……另有 {len(cmd_lines) - CARD_DIFF_MAX_LINES} 行未显示")
        lines.append("└─ 执行? [y/N]: ")
        return "\n".join(lines)

    if name == "acquire_propose":
        raw_cands = args.get("candidates")
        items = [c for c in raw_cands if isinstance(c, dict)] if isinstance(raw_cands, list) else []
        lines = [
            "┌─ 提案审批 ──────────────────────────────────────────",
            f"│ 工具: {name}",
            "│ 危险标记: 无",
            "│ 目标: data/library/incoming/candidates.json（追加候选，不触发抓取）",
            f"│ 候选 ({len(items)} 条):",
        ]
        for idx, c in enumerate(items[:10], 1):
            t = _sanitize_card_field(c.get("title", "")) or "无标题"
            k = _sanitize_card_field(c.get("type", "")) or "?"
            u = _sanitize_card_field(c.get("url", ""))
            lines.append(f"│   {idx}. {t}（{k}）{u}")
        if len(items) > 10:
            lines.append(f"│   …共 {len(items)} 条")
        lines.append("└─ 执行? [y/N]: ")
        return "\n".join(lines)

    if name == "chrome":
        from pipeline.agent.web_chrome import coerce_page_id, known_page_url, page_origin

        action = _sanitize_card_field(args.get("action")) or "?"
        pid = coerce_page_id(args.get("page_id"))
        tags = chrome_danger_tags(args, root=root)
        raw_known_url = known_page_url(pid)
        actual_url = _sanitize_card_field(raw_known_url)
        arg_url = _sanitize_card_field(args.get("url"))
        lines = [
            "┌─ Chrome 浏览器审批 ─────────────────────────────────",
            f"│ 工具: {name}",
            f"│ 危险标记: {' '.join(tags) if tags else '无'}",
            f"│ 动作: {action}" + (f" (page_id={pid})" if pid is not None else ""),
        ]
        if actual_url:
            lines.append(f"│ 目标页: {actual_url}")
        if arg_url and arg_url != actual_url:
            label = "附带 url" if actual_url else "目标页"
            lines.append(f"│ {label}: {arg_url}")
        if tags == ["[用户既有标签页]"] and action != "navigate" and page_origin(raw_known_url):
            lines.append("│ 提示: 若选「本会话都批准」，仅放行本会话内此标签页当前站点的常规操作（切站导航/JS 执行/高敏站点仍逐次审批）")
        if args.get("uid"):
            lines.append(f"│ 元素 uid: {_sanitize_card_field(args.get('uid'))}")
        if args.get("value") is not None:
            val_lines = str(args.get("value")).splitlines() or [""]
            if len(val_lines) == 1 and len(val_lines[0]) <= 120:
                lines.append(f"│ 输入内容: {_sanitize_card_field(val_lines[0])}")
            else:
                lines.append("│ 输入内容:")
                for raw_ln in val_lines[:CARD_DIFF_MAX_LINES]:
                    clean_ln = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw_ln)
                    lines.append("│   " + re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", clean_ln))
                if len(val_lines) > CARD_DIFF_MAX_LINES:
                    lines.append(f"│   ……另有 {len(val_lines) - CARD_DIFF_MAX_LINES} 行未显示")
        if args.get("function"):
            fn_lines = str(args.get("function")).splitlines() or [""]
            lines.append("│ 脚本:")
            for raw_ln in fn_lines[:CARD_DIFF_MAX_LINES]:
                clean_ln = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw_ln)
                lines.append("│   " + re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", clean_ln))
            if len(fn_lines) > CARD_DIFF_MAX_LINES:
                lines.append(f"│   ……另有 {len(fn_lines) - CARD_DIFF_MAX_LINES} 行未显示（请勿批准截断脚本）")
        if args.get("reason"):
            lines.append(f"│ 理由: {_sanitize_card_field(args.get('reason'))}")
        lines.append("└─ 执行? [y/N]: ")
        return "\n".join(lines)

    # run_pipeline 或通用执行类工具
    cmd_str = " ".join(argv_list) if argv_list else str(args.get("command", "")).strip()

    # 分析模块与子命令
    from pipeline.agent.tools import strip_cloud_flags

    cloud_sub = None
    cloud_provider = None
    cloud_slot = None
    cloud_slots: list[str] = []
    cloud_slot_providers: list[str] = []
    cloud_raw_tokens: list[str] = []
    is_cloud = False
    is_render = False

    if "pipeline.cloud" in argv_list or "cloud" in argv_list:
        is_cloud = True
        idx = argv_list.index("pipeline.cloud") if "pipeline.cloud" in argv_list else argv_list.index("cloud")
        cloud_raw_tokens = list(argv_list[idx + 1:])
        cloud_provider, cloud_slot, cloud_tokens = strip_cloud_flags(cloud_raw_tokens)
        if cloud_tokens:
            cloud_sub = cloud_tokens[0]
    elif "pipeline.render" in argv_list or "render" in argv_list:
        is_render = True
    else:
        # 从 cmd_str 或 args["command"] 分析
        raw_cmd = str(args.get("command", "")).strip()
        tokens = raw_cmd.split()
        if tokens:
            if tokens[0] == "cloud":
                is_cloud = True
                cloud_raw_tokens = list(tokens[1:])
                cloud_provider, cloud_slot, cloud_tokens = strip_cloud_flags(cloud_raw_tokens)
                if cloud_tokens:
                    cloud_sub = cloud_tokens[0]
            elif tokens[0] == "render":
                is_render = True

    if is_cloud:
        try:
            from pipeline import cloud

            # Round-2 P1-4：解析多槽位 --slots 并按各槽位实际绑定后端判定计费口径（与 session.py 同口径）
            raw_slots_val: str | None = None
            ti = 0
            while ti < len(cloud_raw_tokens):
                tk = cloud_raw_tokens[ti]
                if tk == "--slots" and ti + 1 < len(cloud_raw_tokens):
                    raw_slots_val = cloud_raw_tokens[ti + 1]
                    ti += 2
                elif tk.startswith("--slots="):
                    raw_slots_val = tk.split("=", 1)[1]
                    ti += 1
                else:
                    ti += 1
            if raw_slots_val is not None:
                try:
                    cloud_slots = cloud.parse_slots_arg(raw_slots_val)
                except ValueError:
                    cloud_slots = []
            if cloud_slots:
                cloud_slot_providers = [
                    cloud.resolve_effective_cloud_provider_for_agent(cloud_provider, s, cloud_sub, root=root)
                    for s in cloud_slots
                ]
                uniq_provs = list(dict.fromkeys(cloud_slot_providers))
                if len(uniq_provs) == 1:
                    cloud_provider = uniq_provs[0]
                else:
                    cloud_provider = "+".join(uniq_provs)
            else:
                try:
                    cloud_slot, _ = cloud.resolve_slot(
                        cloud_slot, allow_auto=(cloud_sub in ("up", "connect", None))
                    )
                except ValueError:
                    cloud_slot = (cloud_slot or "").strip() or cloud.DEFAULT_SLOT
                if not cloud_provider:
                    cloud_provider = cloud.resolve_effective_cloud_provider_for_agent(
                        None, cloud_slot, cloud_sub, root=root
                    )
        except Exception:
            cloud_slot = (cloud_slot or "").strip() or "default"
            if not cloud_provider:
                cloud_provider = "autodl"

    if "pipeline.render" in cmd_str:
        is_render = True

    is_billing = is_cloud and (cloud_sub in {"up", "run", "lib-captions", "push", "pull"})
    is_cloud_destructive = is_cloud and (cloud_sub in {"clean-frames", "relocate-data"})
    is_cloud_local_cfg = is_cloud and (cloud_sub in {"connect", "use"})

    eff_providers = set(cloud_slot_providers) if cloud_slot_providers else ({cloud_provider} if cloud_provider else set())
    has_colab_prov = bool(eff_providers & {"colab", "colab-drive"})
    has_non_colab_prov = bool(eff_providers - {"colab", "colab-drive"})

    danger_tags: list[str] = []
    if is_billing:
        if has_colab_prov and has_non_colab_prov:
            danger_tags.append(
                "[计费] 混合云端多槽位：Colab 槽位将消耗 Compute Units（CU），AutoDL 槽位将按时计费，关机才停止"
            )
        elif has_colab_prov:
            danger_tags.append("[计费] ☁Colab 运行时将消耗 Compute Units（CU），down 或空闲超时自动释放")
        else:
            danger_tags.append("[计费] 实例开机将产生费用，关机才停止")
    elif is_cloud_destructive:
        danger_tags.append("[删除/销毁] 将清理或迁移云端文件，不可撤销")
    elif is_cloud_local_cfg:
        danger_tags.append("[本地配置] 修改当前云端连接配置（config/cloud.local.json）")
    if is_render:
        danger_tags.append("[长任务] 渲染耗时较长（分钟级）")

    all_tokens = argv_list + cmd_str.split()

    # [停机点] 判定：argv 含 --approve（或其缩写如 --app），或调用方传入 stop_label
    if _matches_flag_prefix(all_tokens, "--approve"):
        if stop_label:
            tag = stop_label if "[停机点]" in stop_label else f"[停机点] {stop_label}"
            danger_tags.append(tag)
        else:
            danger_tags.append("[停机点] 批准操作将产生解封物并推进工序")
    elif stop_label:
        tag = stop_label if "[停机点]" in stop_label else f"[停机点] {stop_label}"
        danger_tags.append(tag)

    # [跳过人工闸] 判定：argv 含 --confirm-patch（或其缩写如 --conf）
    if _matches_flag_prefix(all_tokens, "--confirm-patch"):
        danger_tags.append("[跳过人工闸] 补丁段二次确认将被跳过")

    # D59：素材登记的门禁豁免（`acquire register --waive 理由`，含 argparse 前缀缩写与 `=` 写法）
    module = next((tok.removeprefix("pipeline.") for tok in argv_list if tok.startswith("pipeline.")), None)
    if module == "acquire" and any(
        tok.startswith("--w") and "--waive".startswith(tok.split("=", 1)[0]) for tok in all_tokens
    ):
        danger_tags.append("[门禁豁免] 素材门禁没过，按命令里的理由照样登记")

    if module == "calibration":
        danger_tags.append("[全局配置] 改 config 里的标定值，所有期生效")
    elif module == "bgm":
        danger_tags.append("[全局配置] 改 config/bgm.json 曲库表，所有期生效")
    elif module == "facts":
        danger_tags.append("[全局] 写入跨期共享事实库 data/library/facts/")
    elif module == "assemble":
        danger_tags.append("[长任务] 多卷合集拼接耗时较长")

    danger_str = " ".join(danger_tags) if danger_tags else "无"

    # 解封物判定（🔵 终审：review --approve 产出 04-clips.approved.json，非「只读产物」）
    is_review_approve = _matches_flag_prefix(all_tokens, "--approve") and (
        "review" in cmd_str or any("review" in t for t in argv_list)
    )

    is_corrections = "pipeline.corrections" in argv_list
    is_global_voice = is_corrections and "global" in argv_list
    if is_global_voice:
        danger_tags.append("[全局] 改 config/voice.json 的读音表，影响所有番、所有期")
        danger_str = " ".join(danger_tags)

    if is_cloud:
        if cloud_slots:
            slot_desc = f"槽位: {','.join(cloud_slots)}，"
        elif cloud_slot and cloud_slot != "default":
            slot_desc = f"槽位: {cloud_slot}，"
        else:
            slot_desc = ""
        if cloud_sub == "down":
            if has_colab_prov and not has_non_colab_prov:
                nature = f"☁ Colab ({cloud_provider}) {slot_desc}云端关机（释放运行时并停止消耗 CU）"
            else:
                nature = f"☁ {slot_desc}云端关机（停止计费）"
        elif is_cloud_destructive:
            nature = f"☁ {slot_desc}云端数据清理/迁移（不可逆）"
        elif is_cloud_local_cfg:
            nature = f"写本地云端连接配置（{slot_desc}config/cloud.local.json）"
        elif has_colab_prov and has_non_colab_prov:
            nature = f"☁ 混合云端 ({cloud_provider}) {slot_desc}多槽位动作（CU / 计费审批）"
        elif has_colab_prov:
            nature = f"☁ Colab ({cloud_provider}) {slot_desc}云端动作（CU 审批）"
        else:
            nature = f"☁ {slot_desc}云端计费动作（计费审批）"
    elif is_corrections:
        nature = "写读音表（" + ("全局 config/voice.json" if is_global_voice else "本期 03-audio/corrections.json") + "）"
    elif is_render:
        nature = "本地成片渲染 | 预计耗时较长（分钟级）"
    elif is_review_approve:
        nature = "产生解封物（推进工序，不可回退）"
    elif module == "acquire" and _matches_flag_prefix(all_tokens, "--to-patch"):
        nature = "把 incoming/ 里的文件挪进本期 patch_assets/（期内补料）"
    elif module == "calibration":
        nature = "写全局标定配置（影响所有期）"
    elif module == "bgm":
        nature = "登记曲库配置（config/bgm.json）"
    elif module == "tickets":
        nature = "记录系统缺陷工单（tickets/）"
    elif module == "facts":
        nature = "写入跨期共享事实库（data/library/facts/）"
    elif module == "assemble":
        nature = "企划多卷合集总装（输出成片）"
    elif module == "notes_review":
        nature = "番剧笔记对抗审查（每集一次模型调用，出网；写新报告，不覆盖旧报告）"
    elif module in LIBRARY_WRITE_MODULES:
        nature = "写素材库 data/library/（所有期共用）"
    else:
        nature = "本地命令执行"

    lines = [
        "┌─ 执行审批 ──────────────────────────────────────────",
        f"│ 工具: {name}",
        f"│ 命令: {cmd_str}",
        f"│ 性质: {nature}",
        f"│ 危险标记: {danger_str}",
    ]
    if is_cloud and cloud_sub == "up":
        gpu_val: str | None = None
        for i, tok in enumerate(all_tokens):
            if tok == "--gpu" and i + 1 < len(all_tokens):
                gpu_val = all_tokens[i + 1]
                break
            if tok.startswith("--gpu="):
                gpu_val = tok.split("=", 1)[1]
                break
        if cloud_provider == "colab":
            default_gpu = "T4"
            try:
                from pipeline import cloud, cloud_colab_cli

                cfg_dir = (Path(root) / "config") if root is not None else None
                cfg_g, _ = cloud.load_cloud_config(config_dir=cfg_dir) if cfg_dir is not None else cloud.load_cloud_config()
                default_gpu = str(
                    cloud.provider_settings(cfg_g, "colab").get("default_gpu")
                    or cloud_colab_cli.DEFAULT_COLAB_GPU
                ).upper()
            except Exception:
                default_gpu = "T4"
            lines.append(f"│ 目标显卡: {gpu_val.upper() if gpu_val else f'{default_gpu}（默认）'}")
        if cloud_slot != "auto":
            lines.append("│ 授权范围: 批准本次开机后，本会话同一槽位的常规 cloud run 自动放行；down 与破坏性维护仍独立审批")
    lines += [f"│ {piece}" for raw in command_preview or [] for piece in str(raw).split("\n")]
    lines.append("└─ 执行? [y/N]: ")
    return "\n".join(lines)


def log_approval_decision(
    ep_dir: Path | str | None,
    tool_name: str,
    target: str,
    decision: str,
    latency_s: float | None = None,
    *,
    emit_event: bool = True,
    channel: str | None = None,
) -> None:
    """追加一行审批记录到期目录 _agent/approvals.jsonl（Spec §3.2-6, §5 M17）。

    `latency_s` = 卡片弹出→人类按键的决策耗时（秒）。它是 §7-1「秒按 y」
    审批疲劳判据的唯一可读量：只有卡片时间戳无法区分「秒敲」与「读完后敲」。

    `channel`（Spec 9 C-R4）= 答复从哪条线进来（`tty` / `protocol`）。**默认为 None 时
    记录逐字节不变**——历史记录与只关心旧字段的读者都不受影响。

    .jsonl 后缀天然在读域白名单外，不进读域。
    """
    norm_y = decision.strip().lower() in ("y", "yes")
    resolved_decision = "approved" if norm_y else "rejected"
    if emit_event:
        try:
            from pipeline.jobs import EventType, get_publisher

            get_publisher().emit(
                EventType.APPROVAL_RESOLVED,
                {
                    "command": target,
                    "decision": resolved_decision,
                    "source": tool_name,
                },
                episode_dir=ep_dir,
            )
        except Exception:
            pass

    if not ep_dir:
        return
    d = Path(ep_dir)
    agent_dir = d / "_agent"
    try:
        agent_dir.mkdir(parents=True, exist_ok=True)
        log_file = agent_dir / "approvals.jsonl"
        norm_decision = "y" if norm_y else "n"
        record = {
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "tool": tool_name,
            "target": target,
            "command": target,
            "decision": norm_decision,
            "decision_latency_s": round(latency_s, 3) if latency_s is not None else None,
        }
        if channel is not None:
            record["channel"] = channel
        with log_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as exc:
        print(f"[WARN] 审批记账失败: {exc}")


