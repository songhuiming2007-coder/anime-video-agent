"""会话内核（Spec 9 §2、§4.3）：人机 I/O 与回合编排的分界线。

内核**不做 I/O**——打印走 `HumanChannel.show`，问人走 `HumanChannel.ask`。终端接
`TtyChannel`（cli.py），桌面端接 `ProtocolChannel`（protocol.py，PR3）。人的答复只从这两条线
进来，模型碰不到（§2.4.2）。

## 与 spec 措辞的一处实现选择（如实记账）

§2.2 把中断写成「回合内安装信号处理器」。这里**不装处理器**：Python 默认的 SIGINT →
主线程 `KeyboardInterrupt` 已经是「0.5 s 内浮出」的那条路径（E2 实测），而延迟区靠
`TurnInterrupt.defer()` 捕获 `KeyboardInterrupt` 并在退出时重抛实现。语义与 §2.2 的状态表
逐条对应（执行中 / 停止中 / 收尾中 / 收尾后），代码更少，行为对终端 Ctrl-C 与
`pthread_kill` 两种入口一致。

## 子会话

`AgentSession` 由 `SessionHost` 持有：主会话 `persist=True`（落 `session.jsonl`），
子会话 `persist=False`（独立 messages、退出即丢），但共享进程级的期租约与中断控制。
idea 会话也是主会话（Spec 18 §3.1）：落库级 `data/_idea/session.jsonl`——`SessionHost` 的
「日志目录」与「期目录」解耦，idea 的 `ep_dir` 恒为 `None`（工具语义照旧无期），日志目录是 `_idea`。
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import re
import secrets
import signal
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, Protocol, Sequence

from pipeline import paths
from pipeline.agent import llm as llm_module  # 晚绑定：测试打桩 pipeline.agent.llm.run_tool_loop 要生效
from pipeline.agent import model_switch
from pipeline.agent.llm import Decision, LoopControl
from pipeline.agent.session_log import (
    SCHEMA as SCHEMA_NAME,
    EpisodeLease,
    SessionLocked,
    SessionLogBroken,
    list_sessions,
    last_context_reading,
    last_model,
    last_script_sync_meta,
    load_session,
    plan_repairs,
    rebuild_messages,
    resume_target,
)

REQUEST_ID_BYTES = 16

# 临界区工具（§2.2 第 3 条）：显式字面量，TG-5 比对它与「side_effect 为真的工具 − run_pipeline」。
# Spec 12：cover_edit 不标 side_effect（fail-closed 弹卡）→ 必须同步进临界区。ADR-0028：write_note 同理。
CRITICAL_TOOLS = frozenset(
    {"write_episode_file", "acquire_propose", "write_memory", "browser", "chrome", "cover_edit", "write_note", "fact_add"}
)

# ADR-0030 决策 5：卡片答复「本会话都批准」——批准本次，并让本会话进程内同类（同 allow_key）此后免卡
SESSION_ALLOW_DECISION = "approve_session"

# 终端卡片的末行提示（§3.2 的两种文案 + 工具卡的既有文案）
_PROMPTS = {
    "tool_call": "└─ 执行? [y/N]: ",
    "memory_ack": "└─ 执行? [y/N]: ",
    "fetch": "└─ 抓取? [y/N]: ",
}


def prompt_for(kind: str) -> str:
    return _PROMPTS.get(kind, _PROMPTS["tool_call"])


@dataclass(frozen=True)
class HumanRequest:
    """人审请求（§3.2）。`request_id` 是答复的唯一凭据，`secrets.token_hex(16)`，不进 messages。"""

    request_id: str
    kind: Literal["tool_call", "fetch", "memory_ack"]
    turn_id: str | None
    title: str
    card_text: str
    fields: dict[str, Any]
    options: tuple[str, ...]
    feedback_allowed: bool
    # D82 Q5（人选 K1）：卡面摘要。给了的话渲染端卡面显示它、card_text 收进「工单全文」折叠；终端通道照旧显示 card_text
    card_summary: str | None = None


@dataclass(frozen=True)
class HumanAnswer:
    request_id: str
    decision: str
    feedback: str | None
    channel: Literal["tty", "protocol"]
    latency_s: float


class HumanChannel(Protocol):
    name: Literal["tty", "protocol"]

    def show(self, kind: str, payload: dict[str, Any]) -> None: ...

    def ask(self, request: HumanRequest) -> HumanAnswer: ...


def new_request_id() -> str:
    return secrets.token_hex(REQUEST_ID_BYTES)


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# D173：多行结果预览先剥除 ANSI CSI/OSC 转义序列，再剥除除换行/制表外的控制字符，防终端色码碎片与 NUL 污染 UI
_ANSI_ESC = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_PREVIEW_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

# D173（3A）：工具结果受控提炼上限（严守 S9-R1：大文件不整份入帧，桌面端不解析工具 JSON）
# - RESULT_META_MAX_CHARS = 80：与 bash 摘要 80 字同尺度，单行行尾不挤占主文本与状态词；
# - RESULT_PREVIEW_MAX_LINES = 12：对齐 Pi 5–15 行预览上限，防止结果块刷屏；
# - RESULT_PREVIEW_MAX_CHARS = 1500：单条结果预览字数硬上限，避免撑爆 host 环形缓冲。
RESULT_META_MAX_CHARS = 80
RESULT_PREVIEW_MAX_LINES = 12
RESULT_PREVIEW_MAX_CHARS = 1500

# D176：工具入参透传视图上限（实时 tool 帧与历史 history{tool} 帧共用同一纯函数 tool_args_view）：
# - TOOL_ARG_STR_MAX_CHARS = 600：足够原样保留全部常规短参/URL/查询词/选择器/路径，仅对整篇稿件等超大正文截断；
# - TOOL_ARG_LIST_MAX_ITEMS = 20：保留常规候选/编辑项列表，避免超大数组撑爆帧；
# - TOOL_ARGS_MAX_JSON_BYTES = 4096：单条工具帧 args 序列化硬上限（远低于 8 MiB 帧上限），超限时逐级压缩长值、永不丢顶层键。
TOOL_ARG_STR_MAX_CHARS = 600
TOOL_ARG_LIST_MAX_ITEMS = 20
TOOL_ARGS_MAX_JSON_BYTES = 4096


def _clean(text: Any) -> str:
    return _CONTROL_CHARS.sub("", str(text if text is not None else ""))


def _clean_preview(text: Any) -> str:
    raw = _ANSI_ESC.sub("", str(text if text is not None else ""))
    return _PREVIEW_CONTROL_CHARS.sub("", raw.replace("\r\n", "\n").replace("\r", "\n"))


def extract_thinking_text(message: dict[str, Any] | None) -> str | None:
    """D173：从助手消息提取可展示的思考文本（实时 _commit 与历史 _send_history 共用同一口径）。"""
    if not isinstance(message, dict):
        return None
    rc = message.get("reasoning_content")
    if isinstance(rc, str) and rc.strip():
        return _clean_preview(rc).strip()
    raw_blocks = message.get("thinking_blocks")
    if isinstance(raw_blocks, list) and raw_blocks:
        parts: list[str] = []
        has_redacted = False
        for blk in raw_blocks:
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "thinking":
                t = str(blk.get("thinking") or "").strip()
                if t:
                    parts.append(_clean_preview(t))
            elif btype == "redacted_thinking" and blk.get("data"):
                has_redacted = True
        if parts:
            return "\n\n".join(parts)
        if has_redacted:
            return "[已加密思考块]"
    return None


class TurnInterrupt:
    """回合级中断控制（§2.2）。深度与待处理中断**只属于主线程**（🟡-C）。"""

    def __init__(self) -> None:
        self.wrapup_started = False
        # SIGTERM 语义（§2.2 第 5 条）：中断 + **跳过收尾** + turn_end{wrapup:"skipped"}
        self.skip_wrapup = False
        self._main = threading.get_ident()
        self._depth = 0
        self._pending = 0
        self._absorb = 0
        self._dropped = 0
        self._handling = False

    # ---- 回合状态 ----

    @contextlib.contextmanager
    def installed(self) -> Iterator[None]:
        """回合边界：复位状态。空闲态不装任何东西，Ctrl-C 行为与现状一致。"""
        self.wrapup_started = False
        self.skip_wrapup = False
        self._depth = self._pending = self._absorb = self._dropped = 0
        self._handling = False
        try:
            yield
        finally:
            self._depth = self._pending = self._absorb = 0

    @contextlib.contextmanager
    def absorb(self) -> Iterator[None]:
        """「停止中」/「收尾后」：此后到达的中断只置标志，不抛（回合结束时丢弃）。"""
        self._absorb += 1
        try:
            yield
        finally:
            self._absorb -= 1

    @property
    def dropped(self) -> int:
        return self._dropped

    def clear_dropped(self) -> int:
        count, self._dropped = self._dropped, 0
        return count

    # ---- 延迟区 ----

    def _is_main(self) -> bool:
        return threading.get_ident() == self._main

    @contextlib.contextmanager
    def defer(self) -> Iterator[None]:
        """延迟区（§2.2 第 3 条）：区内到达的中断等退出后再抛；非主线程调用是空操作。"""
        if not self._is_main():
            yield
            return
        self._depth += 1
        try:
            yield
        except KeyboardInterrupt:
            self._pending += 1
        finally:
            self._depth -= 1
            if self._depth == 0 and self._pending:
                pending, self._pending = self._pending, 0
                if self._absorb:
                    self._dropped += pending
                else:
                    raise KeyboardInterrupt

    @contextlib.contextmanager
    def absorbed(self) -> Iterator[None]:
        """「收尾后」区（§2.2 状态表）：区内到达的中断只置标志、不抛，回合结束时丢弃并发 notice。

        顺序不能颠倒：`defer()` 退出时才查 `_absorb`，外层的 `absorb()` 必须先于它退出。
        """
        with self.absorb():
            with self.defer():
                yield

    def request(self) -> None:
        """协议读者线程调用：把中断打到主线程（`pthread_kill`，E2 实测 0.5 s 内浮出）。"""
        signal.pthread_kill(self._main, signal.SIGINT)


class FetchHookInterrupted(KeyboardInterrupt):
    """提议后钩子里浮出的中断（§2.2 落点表「job 中」一行；D100 起钩子做核对、不下载）：整轮停，
    但 `acquire_propose` 的结果照常，带上核对状态（`outcome`）。

    是 KeyboardInterrupt 的子类：不认识它的上层照旧按中断处理。
    """

    def __init__(self, outcome: dict[str, Any]) -> None:
        super().__init__()
        self.outcome = outcome


def _proposed_urls(args: dict[str, Any]) -> list[str]:
    """`acquire_propose` 入参里的 URL：按输入顺序去重，与 `propose_candidates` 同样 strip。"""
    urls: list[str] = []
    for item in args.get("candidates") or []:
        url = item.get("url") if isinstance(item, dict) else None
        if isinstance(url, str) and url.strip() and url.strip() not in urls:
            urls.append(url.strip())
    return urls


@dataclass(frozen=True)
class ToolVerdict:
    """确定性工具审查结果（§4.3）：不打印、不提问，只给判断。"""

    action: Literal["reject", "allow", "ask"]
    reason: str = ""
    echo: str | None = None
    request: HumanRequest | None = None
    # ADR-0030 决策 5：「本会话都批准」的同类键（工具 + 危险标记组合）；None = 该卡不开放此选项
    allow_key: str | None = None
    # D81 §4.4 卡上绑定：弹卡时写入卡面所依据的状态（00-project.md 的 base_sha）；只在人批那一支带进 Decision
    bind: dict | None = None
    # ADR-0030 修订：云端会话一次授权作用域 `(subcmd, effective_provider, norm_slot)`（单槽位）
    cloud_scope: tuple[str, str, str] | None = None
    # D178：多槽位 `--slots` 调用的逐槽位授权作用域集合（不退化为单槽位 `default`）
    cloud_scopes: tuple[tuple[str, str, str], ...] = ()
    # 本次调用属于白名单常规 `cloud run`（无 --force），若对应 `(provider, slot)`（或多槽位全部槽位）已在本次会话获批开机则自动放行
    cloud_run_auto_eligible: bool = False


# ADR-0030 决策 3/4（D78）：可回退的写入与抓取类工具免卡。回退靠写前留底（草稿 / 定稿 / 笔记 /
# 其余期文件）与记忆日志的 before/after；browser 用独立 profile。未登记的新工具照旧按 side_effect fail-closed
AUTO_APPROVED_TOOLS = frozenset(
    {"write_episode_file", "write_note", "write_memory", "cover_edit", "acquire_propose", "browser",
     "fact_add"}  # D99：写的是本卷事实库（锁内追加、可人工核查），拒写由校验本身完成
)
# ADR-0030 决策 2（修订）：run_pipeline 只有这些 cloud 子命令弹卡——开机 / 跑任务花钱，down / 清理销毁云端东西；
# sync-code 为非破坏性代码对齐，已移出审批清单；已获批开机的活跃 `(provider, slot)` 内常规 `cloud run` 由会话授权自动放行
CLOUD_CARD_SUBCOMMANDS = frozenset({"up", "run", "down", "clean-frames", "relocate-data", "lib-captions"})
# AGENTS.md Code Freeze 的四条例外（读音表 / 标定值 / 曲库登记 / 云端连接）写 config/，规定「人审卡批准后」才写：
# 与 bash「写 config/ 算硬危险」同一口径，逐条弹卡。D82：它是 tools.HUMAN_GATED_COMMANDS 的子集（审查走后者）
CONFIG_WRITE_COMMANDS = frozenset({("corrections", "global"), ("calibration", "set"), ("bgm", "register"),
                                   ("cloud", "connect"), ("cloud", "use")})


def _has_help_flag(tokens: Sequence[str]) -> bool:
    """检查命令行参数（`--` 之前）是否包含 `-h` / `--help`，防止帮助退出套取会话授权。"""
    for tok in tokens:
        s = str(tok)
        if s == "--":
            break
        if s in ("-h", "--help"):
            return True
    return False


def _resolve_cloud_norm_slot(slot_flag: str | None, *, sub: str | None = None) -> str:
    """与 `pipeline.cloud._cloud_context` 同口径解析有效槽位（涵盖 strip 与 `AVA_CLOUD_SLOT`）。"""
    from pipeline import cloud

    try:
        resolved, _ = cloud.resolve_slot(slot_flag, allow_auto=(sub in ("up", "connect", None)))
        return resolved
    except ValueError:
        return (slot_flag or "").strip() or cloud.DEFAULT_SLOT


def _cloud_scope_from_argv(
    argv: Sequence[str], *, root: Path | None = None
) -> tuple[str, str, str, list[str], str | None, str | None] | None:
    """从规范化 `pipeline.cloud` argv 提取 `(subcmd, effective_provider, norm_slot, rest, prov_flag, slot_flag)`。"""
    argv_list = [str(a) for a in argv]
    if _pipeline_module_of(argv_list) != "cloud" or "-m" not in argv_list:
        return None
    from pipeline import cloud
    from pipeline.agent.tools import strip_cloud_flags

    raw_rest = argv_list[argv_list.index("-m") + 2:]
    prov_flag, slot_flag, rest = strip_cloud_flags(raw_rest)
    if not rest:
        return None
    sub = rest[0]
    norm_slot = _resolve_cloud_norm_slot(slot_flag, sub=sub)
    eff_prov = cloud.resolve_effective_cloud_provider_for_agent(prov_flag, norm_slot, sub, root=root)
    return sub, eff_prov, norm_slot, rest, prov_flag, slot_flag


def _extract_cloud_slots_for_review(raw_rest: Sequence[str]) -> list[str] | None:
    """从规范化 `pipeline.cloud` 参数中提取 `--slots` 多槽位列表（纯函数，P0-3 防越权绕过）。"""
    from pipeline import cloud

    tokens = [str(t) for t in raw_rest]
    found: str | None = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--slots" and i + 1 < len(tokens):
            found = tokens[i + 1]
            i += 2
        elif tok.startswith("--slots="):
            found = tok.split("=", 1)[1]
            i += 1
        else:
            i += 1
    if found is None:
        return None
    try:
        return cloud.parse_slots_arg(found)
    except ValueError:
        return None


def _is_auto_allowable_cloud_run(raw_rest: Sequence[str]) -> bool:
    """判断 `cloud run` 是否属于白名单常规任务（无 `--force` / `--force-all`），满足开机后免重复弹卡条件。"""
    tokens = [str(t) for t in raw_rest]
    for tok in tokens:
        bare = tok.split("=", 1)[0]
        if bare.startswith("--") and len(bare) >= 3:
            body = bare[2:]
            if any(f.startswith(body) for f in ("force", "force-all")):
                return False
    from pipeline import cloud

    parser = cloud.build_parser(parser_cls=cloud.SilentArgumentParser)
    try:
        ns = parser.parse_args(tokens)
    except (ValueError, cloud.ParserHelpExit):
        return False
    if ns.cmd != "run":
        return False
    return str(getattr(ns, "task", "")).strip().lower() in cloud.ALLOWED_TASKS


def review_tool_call(
    name: str,
    args: dict[str, Any],
    *,
    ep_dir: Path | None,
    scope: str,
    status: Any = None,
    root: Path | None = None,
    origin: str = "model",
    turn_id: str | None = None,
    draft_writes_this_turn: int = 0,
    session_kind: str = "episode",
    project_dir: Path | None = None,
) -> ToolVerdict:
    """工具审查（原 `cli._default_approve` 的确定性部分，Spec 9 §2.4.2/§2.6）。

    顺序（D43 / Spec 17 §3.2/§3.4）：未注册 → 无期会话的需期工具「先建期」→
    run_pipeline dry-run → write_memory dry-run → 参数级免卡（只读 pipeline 模块、
    限次的草稿写入，2026-10-08 spec）→ fail-closed `side_effect` 分流 → 弹卡。
    「越 scope」拒绝已随 D43 删除（所有模式开放全部工具）。

    `draft_writes_this_turn`：本轮已放行的 02-script.draft.md 写入次数，由 Session 计数传入。
    `session_kind` / `project_dir`（D81）：宿主绑定的会话类型与所属企划；企划会话的需期工具逐个定口径（§4.2）。
    """
    from pipeline.agent.tools import (
        DRAFT_FILENAME,
        DRAFT_FREE_WRITES_PER_TURN,
        NEEDS_EPISODE_TOOLS,
        NO_EPISODE_MESSAGE,
        PROJECT_FILE,
        PROJECT_VOLUME_ONLY_MESSAGE,
        PROJECT_VOLUME_ONLY_TOOLS,
        READONLY_PIPELINE_MODULES,
        TOOL_SCHEMAS,
        crosscheck_writes,
        memory_store_for,
        plan_project_write,
        project_module_refusal,
        project_write_preview,
        resolve_write_content,
        run_pipeline,
        script_write_refusal,
        topic_bgm_write_refusal,
    )

    if name not in TOOL_SCHEMAS:
        return ToolVerdict("reject", reason=f"未注册的工具 '{name}'（工具清单不现场发明）")

    # D43 / Spec 17 §3.4：无期会话（idea）调需期工具，在弹卡之前统一报「先建期」。
    # 位置写死（D43-R2 🔵 R2-6）：排在未注册检查之后、一切 dry-run 之前——否则一条本身
    # 非法的命令（如 faces unknown）拿到的是白名单拒因，不是统一文案。
    if ep_dir is None and name in NEEDS_EPISODE_TOOLS:
        return ToolVerdict("reject", reason=NO_EPISODE_MESSAGE)
    # D81 §4.2（红队 R-3）：企划会话的期目录绑定是企划目录，卷级操作不落到默认分支（封面 / 抓取提案不写进母目录）
    if session_kind == "project" and name in PROJECT_VOLUME_ONLY_TOOLS:
        return ToolVerdict("reject", reason=PROJECT_VOLUME_ONLY_MESSAGE.format(tool=name))

    argv: list[str] | None = None
    if name == "run_pipeline":
        cmd_str = str(args.get("command", ""))
        outcome = run_pipeline(
            cmd_str, episode_dir=ep_dir, scope=scope, confirmed=False, project_dir=project_dir, root=root
        )
        if not outcome["ok"]:
            # 先走既有的白名单/dry-run 拒因（--force 全量覆盖等），文案不许被下面的模型规则截走
            return ToolVerdict("reject", reason=outcome["message"])
        argv = list(outcome["argv"])
        # D81 §4.2（Q2）：企划会话只跑企划级模块；企划级专属模块只在企划会话里跑
        refusal = project_module_refusal(argv, session_kind, project_dir)
        if refusal:
            return ToolVerdict("reject", reason=refusal)
        if origin == "model" and _model_argv_has_options(argv, ep_dir):
            # §2.4.3（🔴-1）：模型发起的 review 只能生成审片页，任何以 `-` 开头的 token 一律拒。
            # 前缀缩写（--a/--ap/--appr）与 `pipeline.review` 写法一并在规范化 argv 上拦。
            return ToolVerdict(
                "reject",
                reason=(
                    f"模型只能生成审片页（review <期>），不得携带任何选项：{cmd_str}。"
                    "停机点 05 的批准只能由人经 /approve 或桌面端决策条完成（ADR-0020 §3）"
                ),
            )

    memory_plan = None
    if name == "write_memory":
        from pipeline.agent import memory

        try:
            # D81 §4.5：target=project 写企划记忆（企划目录取自宿主绑定）；去掉 target 再交给记忆层
            store, mem_args = memory_store_for(args, session_kind, project_dir, root)
            memory_plan = memory.plan_op(
                str(mem_args.get("op", "")), mem_args, root=root, episode_dir=ep_dir, store=store
            )
        except (ValueError, PermissionError, OSError) as exc:
            return ToolVerdict("reject", reason=f"{type(exc).__name__}: {exc}")
        if not memory_plan.requires_card:
            return ToolVerdict("allow", echo=f"[memory] {memory_plan.summary}")

    # 参数级免卡（2026-10-08 spec §A）。只认规范化 argv 里的模块名，不认模型写的原始串。
    if argv is not None and _pipeline_module_of(argv) in READONLY_PIPELINE_MODULES:
        return ToolVerdict("allow", echo=_echo_line(name, args))
    if argv is not None and _readonly_asset_subcommand(argv):
        return ToolVerdict("allow", echo=_echo_line(name, args))
    # D81 §4.8：crosscheck 不带 --write 才算只读（整模块不进只读集合：--write 会落盘）
    if argv is not None and _pipeline_module_of(argv) == "crosscheck" and not crosscheck_writes(argv):
        return ToolVerdict("allow", echo=_echo_line(name, args))

    # D51：读音纠错录入。check 只读、免卡；add / global 在弹卡前跑同一组校验，不成立不弹卡，
    # 成立则把「写什么、读音核对、本期受影响段」放上卡面
    command_preview: list[str] | None = None
    card_summary: list[str] | None = None
    if argv is not None and _pipeline_module_of(argv) == "corrections":
        from pipeline import corrections

        rest = argv[argv.index("-m") + 2:]
        if rest[:1] == ["check"]:
            return ToolVerdict("allow", echo=_echo_line(name, args))
        ok, command_preview = corrections.preview(rest)
        if not ok:
            return ToolVerdict("reject", reason="\n".join(command_preview))

    # D60：标定值写入。键不在白名单 / 越界 / 实录太短在弹卡前拒；成立则把旧值 → 新值、实录与影响面放上卡面
    if argv is not None and _pipeline_module_of(argv) == "calibration":
        from pipeline import calibration

        ok, calib_preview = calibration.preview(argv[argv.index("-m") + 2:])
        if not ok:
            return ToolVerdict("reject", reason="\n".join(calib_preview))
        command_preview = calib_preview

    # D82：开工单。现场取不到 / 参数不合规 / 期目录不是本会话绑定的目录 → 弹卡前拒；成立则卡面是工单全文
    if argv is not None and _pipeline_module_of(argv) == "tickets":
        from pipeline import tickets

        rest = argv[argv.index("-m") + 2:]
        if rest[:1] == ["open"]:
            ok, ticket_preview = tickets.preview(rest, bound_dir=ep_dir, root=root)
            if not ok:
                return ToolVerdict("reject", reason="\n".join(ticket_preview))
            command_preview = ticket_preview
            card_summary = tickets.preview_summary(rest, bound_dir=ep_dir, root=root)

    # D81 §10.3 ⑭：总装。卷表错、缺部件、已有成片未带 --replace、参数不成立 → 弹卡前拒；成立则卡面是部件与截断点
    if argv is not None and _pipeline_module_of(argv) == "assemble":
        from pipeline import assemble

        ok, assemble_preview = assemble.preview(argv[argv.index("-m") + 2:])
        if not ok:
            return ToolVerdict("reject", reason="\n".join(assemble_preview))
        command_preview = assemble_preview

    # D61 / ADR-0028：write_note 的番名 / 目标 / 新建前提与 edits 成立性，在弹卡前拒
    if name == "write_note":
        from pipeline.agent.tools import note_write_refusal, resolve_note_content

        refusal = note_write_refusal(args, root)
        if refusal:
            return ToolVerdict("reject", reason=refusal)
        try:
            resolve_note_content(args, root)
        except (ValueError, PermissionError) as exc:
            return ToolVerdict("reject", reason=f"{type(exc).__name__}: {exc}")

    loop_label = None
    if name == "write_episode_file" and session_kind == "project":
        # D81 §4.4（Q4）：企划会话只写 00-project.md。写后解析不了 → 弹卡前拒；机读字段（企划名 / 合集 / 卷表）
        # 有变 → 弹卡带 diff、不开放「本会话都批准」，卡上绑定盘上 base_sha；只改散文 → 免卡（写前留底）
        try:
            plan = plan_project_write(project_dir or ep_dir, args, root)  # type: ignore[arg-type]
        except (ValueError, PermissionError, OSError) as exc:
            return ToolVerdict("reject", reason=f"{type(exc).__name__}: {exc}")
        if not plan.machine_diff:
            return ToolVerdict("allow", echo=_echo_line(name, args))
        return ToolVerdict(
            "ask",
            request=_tool_request(
                name, args, None, ep_dir, status, None, turn_id, command_preview=project_write_preview(plan),
            ),
            bind={"base_sha": plan.base_sha},
        )
    if name == "write_episode_file" and str(args.get("filename", "")).strip() == PROJECT_FILE:
        return ToolVerdict(
            "reject", reason=f"{PROJECT_FILE} 只在企划会话里写（卷会话的写域是本卷目录，企划级改动回企划会话做）",
        )
    if name == "write_episode_file":
        # D47：定稿只能改不能新建；定稿存在后草稿冻结。在弹卡之前拒，人不必为必然失败的写入点卡
        refusal = script_write_refusal(ep_dir, str(args.get("filename", "")))
        if refusal:
            return ToolVerdict("reject", reason=refusal)
        # D48：content / edits 不成立（edits 找不到或不唯一）在弹卡前拒，人不必为必然失败的写入点卡
        try:
            planned_content = resolve_write_content(ep_dir, args)
        except (ValueError, PermissionError) as exc:
            return ToolVerdict("reject", reason=f"{type(exc).__name__}: {exc}")
        bgm_refusal = topic_bgm_write_refusal(
            ep_dir,
            str(args.get("filename", "")),
            planned_content,
            session_kind=session_kind,
            project_dir=project_dir,
        )
        if bgm_refusal:
            return ToolVerdict("reject", reason=bgm_refusal)
    if name == "write_episode_file" and str(args.get("filename", "")) == DRAFT_FILENAME:
        if draft_writes_this_turn < DRAFT_FREE_WRITES_PER_TURN:
            return ToolVerdict("allow", echo=_echo_line(name, args))
        # 超限恢复弹卡：这是防打转的刹车，卡上写明第几次，人一眼看出它在原地转（ADR-0030 保留）
        loop_label = f"本轮第 {draft_writes_this_turn + 1} 次重写草稿"
        return ToolVerdict(
            "ask",
            request=_tool_request(
                name, args, argv, ep_dir, status, memory_plan, turn_id, loop_label=loop_label,
                command_preview=command_preview,
            ),
        )

    # ADR-0030 决策 1（取代 ADR-0029 决策 4）：bash 只在命中硬危险时弹卡，其余免卡
    allow_key: str | None = None
    verdict_bind: dict[str, Any] | None = None
    cloud_scope: tuple[str, str, str] | None = None
    cloud_scopes: tuple[tuple[str, str, str], ...] = ()
    cloud_run_auto_eligible = False
    if name == "bash":
        from pipeline.agent.status_card import bash_danger_tags

        tags = bash_danger_tags(str(args.get("command", "")), episode_dir=ep_dir)
        if not tags:
            return ToolVerdict("allow", echo=_echo_line(name, args))
        # 访问敏感凭据、网络外传/下载、移动/重命名期目录、停机点解封与禁用 --force 固定逐条审批，绝不开放「本会话都批准」
        if (
            "[访问敏感凭据]" not in tags
            and "[网络外传/下载]" not in tags
            and "[移动/重命名期目录]" not in tags
            and not any(t.startswith("[停机点解封物]") or t.startswith("[禁用 --force]") for t in tags)
        ):
            allow_key = "bash:" + "".join(sorted(set(tags)))
    elif name == "chrome":
        from pipeline.agent.status_card import chrome_danger_tags
        from pipeline.agent.web_chrome import (
            coerce_page_id,
            is_owned_page,
            is_sensitive_host,
            url_host as _url_host,
            known_page_url,
            load_chrome_section,
            page_origin,
            precheck_chrome_access,
        )

        act = str(args.get("action") or "").strip()
        precheck_err = precheck_chrome_access(act, args, root=root)
        if precheck_err:
            return ToolVerdict("reject", reason=precheck_err)
        danger_tags = chrome_danger_tags(args, root=root)
        if not danger_tags:
            return ToolVerdict("allow", echo=_echo_line(name, args))
        pid = coerce_page_id(args.get("page_id"))
        known_url = known_page_url(pid)
        origin = page_origin(known_url)
        # 仅涉及同个既有标签页同 origin 的常规操作允许本会话放行；
        # navigate（会改变页面 origin）、JS 执行与高敏站点固定逐次审批
        if danger_tags == ["[用户既有标签页]"] and act != "navigate":
            if pid is not None and origin:
                allow_key = f"chrome:existing:{pid}:{origin}"
        # 卡面绑定：执行层仅对卡面明确展示并经人批过的高敏主机与既有页 origin 放行（防 TOCTOU 与跨标记绕过）
        approved_sensitive: list[str] = []
        if "[高敏站点交互]" in danger_tags:
            try:
                sensitive_hosts = load_chrome_section(root).sensitive_hosts
            except Exception:
                sensitive_hosts = None
            seen_hosts: set[str] = set()
            for cand in (known_url, str(args.get("url") or "").strip()):
                if cand and is_sensitive_host(cand, sensitive_hosts):
                    h = _url_host(cand)
                    if h and h not in seen_hosts:
                        seen_hosts.add(h)
                        approved_sensitive.append(h)
        verdict_bind = {"chrome_approved_sensitive_hosts": approved_sensitive}
        if pid is not None and not is_owned_page(pid) and act not in {"list_pages", "open", "close", "navigate"} and origin:
            verdict_bind["chrome_approved_origin"] = origin
    elif name == "run_pipeline":
        from pipeline.agent.tools import strip_cloud_flags

        # ADR-0030 决策 2：白名单内全部免卡，只有 cloud 花钱 / 销毁子命令弹卡
        raw_rest = argv[argv.index("-m") + 2:] if argv and "-m" in argv else []
        module = _pipeline_module_of(argv or [])
        if module == "cloud":
            prov_flag, slot_flag, rest = strip_cloud_flags(raw_rest)
        else:
            prov_flag, slot_flag, rest = None, None, raw_rest
        multi_slots = _extract_cloud_slots_for_review(raw_rest) if module == "cloud" else None
        if module == "cloud" and rest[:1] and rest[0] in CLOUD_CARD_SUBCOMMANDS and multi_slots:
            from pipeline import cloud

            sub = rest[0]
            is_help = _has_help_flag(raw_rest)
            # D178 P0-3：多槽位 `--slots` 逐槽位绑定真实 (provider, slot)，绝不退化为 default 越权放行
            slot_pairs = [
                (s, cloud.resolve_effective_cloud_provider_for_agent(prov_flag, s, sub, root=root))
                for s in multi_slots
            ]
            if not is_help:
                cloud_scopes = tuple((sub, ep, s) for s, ep in slot_pairs)
            if sub == "run" and not is_help:
                cloud_run_auto_eligible = _is_auto_allowable_cloud_run(raw_rest)
            if is_help:
                allow_key = None
            else:
                norm_pairs = ",".join(f"{ep}:{s}" for ep, s in sorted({(ep, s) for s, ep in slot_pairs}))
                allow_key = f"run_pipeline:cloud {sub}:slots:{norm_pairs}"
        elif module == "cloud" and rest[:1] and rest[0] in CLOUD_CARD_SUBCOMMANDS:
            from pipeline import cloud

            sub = rest[0]
            norm_slot = _resolve_cloud_norm_slot(slot_flag, sub=sub)
            eff_prov = cloud.resolve_effective_cloud_provider_for_agent(
                prov_flag, norm_slot, sub, root=root
            )
            is_help = _has_help_flag(raw_rest)
            recreate_or_auto = sub == "up" and (
                norm_slot == "auto"
                or any(t == "--recreate" or t.startswith("--recreate=") for t in rest[1:])
            )
            if not is_help and not (sub == "up" and norm_slot == "auto"):
                cloud_scope = (sub, eff_prov, norm_slot)
            if sub == "run" and not is_help:
                cloud_run_auto_eligible = _is_auto_allowable_cloud_run(raw_rest)
            if recreate_or_auto or is_help:
                allow_key = None
            else:
                # 始终绑定实际生效的 (provider, slot)，防止 cloud use 切换后端后跨后端越权放行
                allow_key = f"run_pipeline:cloud {sub}:{eff_prov}:{norm_slot}"
        elif _human_gated(module, rest):
            # D82 §4.4：逐条人审的模块命令（Code Freeze 四条例外写 config/ + tickets open）：每次弹卡，不开放「本会话都批准」
            pass
        elif _skips_human_gate(raw_rest):
            # 越过人工关卡（ADR-0030 决策 7 同一口径）：--confirm-patch 跳过 03.5 补丁段二次确认、
            # --waive 豁免素材门禁。逐条弹卡，不开放「本会话都批准」
            pass
        else:
            return ToolVerdict("allow", echo=_echo_line(name, args))
    elif name in AUTO_APPROVED_TOOLS:
        if memory_plan is not None:  # 与 cite 免卡同一回显：写了什么一眼可见，不是截断的参数 JSON
            return ToolVerdict("allow", echo=f"[memory] {memory_plan.summary}")
        return ToolVerdict("allow", echo=_echo_line(name, args))
    elif not TOOL_SCHEMAS[name].get("side_effect", True):
        return ToolVerdict("allow", echo=_echo_line(name, args))

    return ToolVerdict(
        "ask",
        request=_tool_request(
            name, args, argv, ep_dir, status, memory_plan, turn_id, loop_label=loop_label,
            command_preview=command_preview, session_allow=allow_key is not None, card_summary=card_summary,
            root=root,
        ),
        allow_key=allow_key,
        bind=verdict_bind,
        cloud_scope=cloud_scope,
        cloud_scopes=cloud_scopes,
        cloud_run_auto_eligible=cloud_run_auto_eligible,
    )


def _human_gated(module: str | None, rest: list[str]) -> bool:
    from pipeline.agent.tools import HUMAN_GATED_COMMANDS

    sub = rest[0] if rest else None
    return (module, sub) in HUMAN_GATED_COMMANDS or (module, None) in HUMAN_GATED_COMMANDS


def _skips_human_gate(tokens: list[str]) -> bool:
    """规范化 argv 里是否带越过人工关卡的旗标（含 argparse 前缀缩写与 `=` 写法）。"""
    for tok in tokens:
        flag = tok.split("=", 1)[0]
        if len(flag) > 2 and flag.startswith("--") and (
            "--confirm-patch".startswith(flag) or "--waive".startswith(flag)
        ):
            return True
    return False


def _pipeline_module_of(argv: list[str]) -> str | None:
    """规范化 argv（`python -m pipeline.<模块> ...`）里的模块短名；形状不符返回 None。"""
    if "-m" not in argv:
        return None
    module_at = argv.index("-m") + 1
    if module_at >= len(argv) or not argv[module_at].startswith("pipeline."):
        return None
    return argv[module_at].removeprefix("pipeline.")


def _readonly_asset_subcommand(argv: list[str]) -> bool:
    """规范化 argv 是否 asset 侧的只读子命令（D54 ③：`vindex who`）。子命令取模块名后第一个参数。"""
    from pipeline.agent.tools import READONLY_ASSET_SUBCOMMANDS

    module = _pipeline_module_of(argv)
    if module not in READONLY_ASSET_SUBCOMMANDS:
        return False
    rest = argv[argv.index("-m") + 2:]
    return bool(rest) and rest[0] in READONLY_ASSET_SUBCOMMANDS[module]


def _model_argv_has_options(argv: list[str], ep_dir: Path | None) -> bool:
    """模型发起的 `run_pipeline`：模块是 pipeline.review 时，除注入的期目录外不许有任何选项。"""
    if "-m" not in argv:
        return False
    module_at = argv.index("-m") + 1
    if argv[module_at] != "pipeline.review":
        return False
    ep_str = str(Path(ep_dir).resolve()) if ep_dir else None
    for token in argv[module_at + 1:]:
        if ep_str is not None and str(Path(token).resolve()) == ep_str:
            continue
        if token.startswith("-"):
            return True
    return False


def _scrub_raw(text: str, root: Path | None, secrets: list[str] | None = None) -> str:
    """清理孤立 UTF-16 代理并按已知密钥列表脱敏（保留换行/制表符供调用方决定后续压缩策略）。"""
    safe = text.encode("utf-8", errors="replace").decode("utf-8")
    if secrets is None:
        from pipeline.agent.tools import scrub_secrets

        return scrub_secrets(safe, root=root)
    for v in secrets:
        if v:
            safe = safe.replace(v, "[已脱敏]")
    return safe


def _scrub_str(text: str, root: Path | None, secrets: list[str] | None = None) -> str:
    return _clean_preview(_scrub_raw(text, root, secrets))


def _scrub_obj_strings(
    value: Any, root: Path | None, secrets: list[str], *, depth: int = 0
) -> Any:
    """递归对结构内字符串字段做密钥脱敏与孤立代理清理（不截断、不改结构），保证摘要与预览先脱敏再截断。"""
    if not secrets or depth > 6:
        return value
    if isinstance(value, str):
        return _scrub_raw(value, root, secrets)
    if isinstance(value, dict):
        return {
            (_scrub_raw(k, root, secrets) if isinstance(k, str) else k): _scrub_obj_strings(
                v, root, secrets, depth=depth + 1
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_obj_strings(x, root, secrets, depth=depth + 1) for x in value]
    if isinstance(value, tuple):
        return tuple(_scrub_obj_strings(x, root, secrets, depth=depth + 1) for x in value)
    return value


def _sanitize_arg_value(
    value: Any,
    *,
    root: Path | None,
    secrets: list[str],
    str_cap: int | None,
    list_cap: int | None,
    max_depth: int,
    depth: int = 0,
) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        # 超过 JS 安全整数（2^53-1）转受控字符串并服从 str_cap（保住键名与 4KB 上限）；
        # 超大整数（>14000 bits）避免触发 Python 4300 位十进制转换限制
        if value.bit_length() > 53:
            if value.bit_length() > 14_000:
                return f"<int ~{value.bit_length()} bits>"
            s = str(value)
            if str_cap is not None and len(s) > str_cap:
                return f"{s[: max(1, str_cap - 1)]}…（共 {len(s)} 位）"
            return s
        return value
    if isinstance(value, float):
        return value if value == value and value not in (float("inf"), float("-inf")) else str(value)
    if isinstance(value, str):
        cleaned = _scrub_str(value, root, secrets)
        if str_cap is not None and len(cleaned) > str_cap:
            return f"{cleaned[: max(1, str_cap - 1)]}…（共 {len(cleaned)} 字）"
        return cleaned
    if isinstance(value, (list, tuple)):
        if depth >= max_depth:
            return f"…（共 {len(value)} 项）"
        cap = len(value) if list_cap is None else min(len(value), list_cap)
        items = [
            _sanitize_arg_value(
                x, root=root, secrets=secrets, str_cap=str_cap, list_cap=list_cap, max_depth=max_depth, depth=depth + 1
            )
            for x in value[:cap]
        ]
        if len(value) > cap:
            items.append(f"…（共 {len(value)} 项）")
        return items
    if isinstance(value, dict):
        if depth >= max_depth:
            return f"{{…共 {len(value)} 键}}"
        return {
            _scrub_str(str(k), root, secrets): _sanitize_arg_value(
                v, root=root, secrets=secrets, str_cap=str_cap, list_cap=list_cap, max_depth=max_depth, depth=depth + 1
            )
            for k, v in value.items()
        }
    return _sanitize_arg_value(
        str(value), root=root, secrets=secrets, str_cap=str_cap, list_cap=list_cap, max_depth=max_depth, depth=depth
    )


def _scrub_arg_tree(
    args: dict[str, Any], root: Path | None = None, *, secret_values: list[str] | None = None
) -> dict[str, Any]:
    """审批卡 fields['args'] 专用：递归脱敏但不截断，避免破坏 bash 完整命令等字段。"""
    if not isinstance(args, dict):
        return {}
    if secret_values is None:
        from pipeline.agent.tools import secret_values as _get_secret_values

        secrets = _get_secret_values(root)
    else:
        secrets = secret_values
    out = _sanitize_arg_value(args, root=root, secrets=secrets, str_cap=None, list_cap=None, max_depth=8)
    return out if isinstance(out, dict) else {}


def tool_args_view(
    name: str,
    args: Any,
    *,
    root: Path | None = None,
    secret_values: list[str] | None = None,
) -> dict[str, Any] | None:
    """D176：为实时 `tool` 帧与历史 `history{tool}` 帧构造受控、脱敏的结构化入参视图。

    核心不变量：
    1. 常规调用永不丢弃模型实际传入的任何顶层键（含冲突键、空串、null、未知键、`_raw_arguments`）；
    2. 全值递归经过 `scrub_secrets`、孤立代理清理、超大整数转串与控制字符清理，凭据绝不外泄且永不抛异常；
    3. 整体 UTF-8 JSON 字节严格 <= TOOL_ARGS_MAX_JSON_BYTES（极端宽对象截断超长键并按字节预算保留前 N 键，
       附 `_truncated_keys` 计数）；
    4. 空 dict 或非 dict 返回 None（无参调用不发冗余 `args` 条件键）。
    """
    _ = name
    if not isinstance(args, dict) or not args:
        return None
    if secret_values is None:
        from pipeline.agent.tools import secret_values as _get_secret_values

        secrets = _get_secret_values(root)
    else:
        secrets = secret_values
    for str_cap, list_cap, max_depth in (
        (TOOL_ARG_STR_MAX_CHARS, TOOL_ARG_LIST_MAX_ITEMS, 4),
        (160, 8, 3),
        (60, 4, 2),
    ):
        cand = _sanitize_arg_value(
            args, root=root, secrets=secrets, str_cap=str_cap, list_cap=list_cap, max_depth=max_depth
        )
        if isinstance(cand, dict) and len(json.dumps(cand, ensure_ascii=False).encode("utf-8")) <= TOOL_ARGS_MAX_JSON_BYTES:
            return cand
    # 极端宽对象兜底：截断超长键并按字节预算保留前 N 顶层键，严格守住 TOOL_ARGS_MAX_JSON_BYTES
    compact: dict[str, Any] = {}
    items = list(args.items())
    for idx_k, (k, v) in enumerate(items):
        ck = _scrub_str(str(k), root, secrets)
        if len(ck) > 120:
            ck = f"{ck[:100]}…（键长 {len(ck)}）"
        if ck in compact:
            suffix_i = 2
            while f"{ck}#{suffix_i}" in compact:
                suffix_i += 1
            ck = f"{ck}#{suffix_i}"
        if isinstance(v, (bool, int, float)) or v is None:
            cv = _sanitize_arg_value(v, root=root, secrets=secrets, str_cap=32, list_cap=0, max_depth=1)
        elif isinstance(v, str):
            cv = _sanitize_arg_value(v, root=root, secrets=secrets, str_cap=32, list_cap=0, max_depth=1)
        elif isinstance(v, (list, tuple)):
            cv = f"[…共 {len(v)} 项]"
        elif isinstance(v, dict):
            cv = f"{{…共 {len(v)} 键}}"
        else:
            cv = _sanitize_arg_value(str(v), root=root, secrets=secrets, str_cap=32, list_cap=0, max_depth=1)
        remaining = len(items) - idx_k - 1
        trial = {**compact, ck: cv}
        if remaining > 0:
            trial["_truncated_keys"] = remaining
        if len(json.dumps(trial, ensure_ascii=False).encode("utf-8")) > TOOL_ARGS_MAX_JSON_BYTES:
            compact["_truncated_keys"] = len(items) - idx_k
            break
        compact[ck] = cv
    return compact


def _short_piece(text: str, limit: int = 40) -> str:
    s = _clean(text).strip()
    return f"{s[:limit]}…" if len(s) > limit else s


def _edits_content_parts(args: dict[str, Any]) -> list[str]:
    """同时收集 edits 与 content（不互斥），避免双传冲突时吞掉其中一个参数。"""
    parts: list[str] = []
    edits = args.get("edits")
    content = args.get("content")
    if edits is not None:
        if isinstance(edits, list):
            parts.append(f"局部 {len(edits)} 处")
        else:
            parts.append(f"edits={type(edits).__name__}")
    if content is not None:
        if isinstance(content, str):
            parts.append(f"整篇 {len(content.encode('utf-8')) / 1024:.1f} KB")
        else:
            parts.append(f"content={type(content).__name__}")
    return parts


def tool_summary(
    name: str,
    args: dict[str, Any],
    *,
    root: Path | None = None,
    secret_values: list[str] | None = None,
) -> str:
    """`tool{phase:"start"}.summary` 与终端 `[tool]` 回显共用同一规则（§3.1，剥控制字符并脱敏密钥）。

    D176：取消所有会吞掉冲突/关键参数的互斥 `if/elif` 与不存在的 schema 键读取；
    单模式合法调用维持既有简洁文案，冲突或异常传参时如实全部暴露；
    所有分支先对入参字符串脱敏再截断，杜绝密钥横跨截断边界时前缀明文泄漏。
    """
    if secret_values is None:
        from pipeline.agent.tools import secret_values as _get_secret_values

        secrets = _get_secret_values(root)
    else:
        secrets = secret_values
    if secrets and isinstance(args, dict):
        args = _scrub_obj_strings(args, root, secrets)
    listed = {
        "view_image": "path",
        "read_status": "episode",
        "web_search": "query",
        "web_fetch": "url",
        "list_episodes": None,
    }
    if name == "read_artifact":
        parts: list[str] = []
        area = args.get("area")
        if area is not None and str(area).strip():
            parts.append(f"[{str(area).strip()}]")
        p = str(args.get("path", "")).strip()
        if p:
            parts.append(p)
        segs = args.get("segments")
        if segs is not None:
            ss = segs.strip() if isinstance(segs, str) else repr(segs)
            parts.append(f"段 {ss}" if ss else "段 <空>")
        q = args.get("query")
        if q is not None:
            qs = q.strip() if isinstance(q, str) else repr(q)
            parts.append(f"查 {_short_piece(qs, 40)}" if qs else "查 <空>")
        sl, el = args.get("start_line"), args.get("end_line")
        if sl is not None or el is not None:
            parts.append(f"L{sl if sl is not None else 1}-{el if el is not None else '…'}")
        summary = " · ".join(parts)
    elif name == "write_episode_file":
        # D48 + D176：同时暴露 edits/content（不互斥）及显式传入的 confirmed
        fn = str(args.get("filename", "")).strip()
        parts = [fn] if fn else []
        parts.extend(_edits_content_parts(args))
        if "confirmed" in args and args.get("confirmed") is not None:
            cval = args["confirmed"]
            parts.append(f"confirmed={str(cval).lower() if isinstance(cval, bool) else repr(cval)}")
        summary = " · ".join(p for p in parts if p)
    elif name == "write_note":
        anime = str(args.get("anime", "")).strip()
        raw_target = args.get("target")
        if raw_target is None or str(raw_target).strip() == "notes":
            target = "笔记"
        elif str(raw_target).strip() == "review":
            target = "终审表"
        else:
            target = f"target={raw_target!r}"
        report = str(args.get("report", "")).strip()
        parts = [p for p in (anime, target, report) if p]
        parts.extend(_edits_content_parts(args))
        summary = " · ".join(parts)
    elif name == "write_memory":
        # 真实 schema 键：op / target / ids / pattern / evidence / boundary / reason
        op = str(args.get("op") or "").strip()
        target = str(args.get("target") or "").strip()
        ids = args.get("ids")
        ids_part = ""
        if isinstance(ids, list) and ids:
            shown = ",".join(str(x) for x in ids[:3])
            ids_part = f"{shown}…" if len(ids) > 3 else shown
        elif ids is not None:
            ids_part = f"ids={repr(ids)[:24]}"
        pat = _short_piece(str(args.get("pattern") or ""), 40)
        summary = " · ".join(p for p in (op, target, ids_part, pat) if p)
    elif name == "cover_edit":
        # 真实 schema 键：source / output / lines
        src = str(args.get("source") or "").strip()
        out = str(args.get("output") or "").strip()
        lines = args.get("lines")
        line_part = ""
        if isinstance(lines, list):
            first_txt = ""
            for item in lines:
                if isinstance(item, dict) and str(item.get("text") or "").strip():
                    first_txt = _short_piece(str(item.get("text")), 24)
                    break
            line_part = f"{len(lines)} 行" + (f"「{first_txt}」" if first_txt else "")
        elif lines is not None:
            line_part = f"lines={type(lines).__name__}"
        path_part = f"{src} → {out}" if src and out else (src or (f"→ {out}" if out else ""))
        summary = " · ".join(p for p in (path_part, line_part) if p)
    elif name == "fact_add":
        # 真实 schema 键：entries（对象数组）
        entries = args.get("entries")
        if isinstance(entries, list):
            first_claim = ""
            for item in entries:
                if isinstance(item, dict) and str(item.get("claim") or "").strip():
                    first_claim = _short_piece(str(item.get("claim")), 48)
                    break
            summary = f"{len(entries)} 条" + (f" · {first_claim}" if first_claim else "")
        elif entries is not None:
            summary = f"entries={type(entries).__name__}"
        else:
            summary = json.dumps(args, ensure_ascii=False)[:60] if args else ""
    elif name == "acquire_propose":
        raw_cands = args.get("candidates")
        items = [c for c in raw_cands if isinstance(c, dict)] if isinstance(raw_cands, list) else []
        titles = "、".join(str(c.get("title") or "").strip() for c in items[:3] if c.get("title"))
        summary = f"{len(items)} 条候选" + (f" · {titles[:50]}" if titles else "")
    elif name == "browser":
        parts = []
        act = str(args.get("action", "")).strip()
        if act:
            parts.append(act)
        if str(args.get("url") or "").strip():
            parts.append(_short_piece(str(args.get("url")), 60))
        if str(args.get("selector") or "").strip():
            parts.append(f"selector={_short_piece(str(args.get('selector')), 32)}")
        if str(args.get("text") or "").strip():
            parts.append(f"text={_short_piece(str(args.get('text')), 32)}")
        if str(args.get("expect_text") or "").strip():
            parts.append(f"expect={_short_piece(str(args.get('expect_text')), 24)}")
        if str(args.get("name") or "").strip():
            parts.append(f"name={_short_piece(str(args.get('name')), 24)}")
        if args.get("scale") is not None:
            parts.append(f"scale={args.get('scale')}")
        summary = " · ".join(parts)
    elif name == "run_pipeline":
        summary = str(args.get("command", "")).strip()
    elif name == "bash":
        lines = str(args.get("command", "")).strip().splitlines()
        first = lines[0] if lines else ""
        summary = (first[:80] + "…") if len(first) > 80 or len(lines) > 1 else first
    elif name == "chrome":
        parts = []
        act = str(args.get("action", "")).strip()
        if act:
            parts.append(act)
        if args.get("page_id") is not None:
            parts.append(f"tab#{args.get('page_id')}")
        nav_t = str(args.get("nav_type") or "").strip()
        if nav_t and nav_t != "url":
            parts.append(f"nav={nav_t}")
        if str(args.get("url") or "").strip():
            parts.append(_short_piece(str(args.get("url")), 60))
        if str(args.get("uid") or "").strip():
            parts.append(f"uid={str(args.get('uid')).strip()}")
        if args.get("reqid") is not None:
            parts.append(f"req#{args.get('reqid')}")
        raw_text = args.get("text")
        if raw_text is not None:
            t_str = ", ".join(str(x) for x in raw_text[:3]) if isinstance(raw_text, list) else str(raw_text)
            if t_str.strip():
                parts.append(f"text={_short_piece(t_str, 32)}")
        if args.get("save_evidence"):
            parts.append("save_evidence")
        if args.get("full_page"):
            parts.append("full_page")
        if args.get("allow_existing"):
            parts.append("allow_existing")
        summary = " · ".join(parts)
    elif name == "search_notes":
        src = args.get("source")
        anime = str(args.get("anime", "") or "").strip()
        ep = str(args.get("episode", "") or "").strip()
        q = str(args.get("query", "") or "").strip()
        if src == "subs":
            parts = ["[字幕]", anime, ep, q]
            summary = " ".join(p for p in parts if p)
        elif src is not None and str(src).strip() not in ("", "notes"):
            parts = [f"[source={src!r}]", anime, ep, q]
            summary = " ".join(p for p in parts if p)
        else:
            parts = [q]
            if anime:
                parts.append(f"anime={anime}")
            if ep:
                parts.append(f"episode={ep}")
            summary = " · ".join(p for p in parts if p)
    elif name == "crawl":
        parts = [str(args.get("url", "")).strip()]
        if args.get("stealth"):
            parts.append("stealth")
        if args.get("include_refs"):
            parts.append("含引用")
        summary = " · ".join(p for p in parts if p)
    elif name in listed:
        key = listed[name]
        summary = "" if key is None else str(args.get(key, "")).strip()
    else:
        summary = json.dumps(args, ensure_ascii=False)[:60] if args else ""
    return _clean(_scrub_raw(summary, root, secrets))


def tool_flags(content: Any) -> tuple[bool | None, str | None]:
    """§3.1 的 ok/observation 判定（只在 core 做一次，host/TS 不解析工具内容）。

    明确成功 = tool 消息 content 能解析为 JSON 对象、顶层 `ok is True`，且 `result`
    不是 `ok is False` 的对象（run_pipeline 失败时顶层仍为 `ok: True`，失败在 result 里）。
    """
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    try:
        parsed = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return False, text
    if not isinstance(parsed, dict) or "ok" not in parsed:
        return False, text
    ok = parsed.get("ok") is True
    result = parsed.get("result")
    if ok and isinstance(result, dict) and result.get("ok") is False:
        ok = False
    return ok, (None if ok else text)


def is_duplicate_tool_result(origin: str, content: Any) -> bool:
    """D174：识别历史记录里由防重拦截生成的 synthetic_tool 占位结果（只在 core 侧判定，严守 S9-R1）。

    只认 `origin == "synthetic_tool"` 且 JSON 顶层 `ok is False`、`error` 以 `DUPLICATE_ERROR_PREFIX`
    开头的记录；真实工具（`origin == "tool"`）返回同名文本或其余合成错误（人拒 / 中断）均返回 False。
    """
    if origin != "synthetic_tool":
        return False
    try:
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return False
    if not isinstance(parsed, dict) or parsed.get("ok") is not False:
        return False
    err = parsed.get("error")
    return isinstance(err, str) and err.startswith(llm_module.DUPLICATE_ERROR_PREFIX)


def is_human_rejected_tool_result(origin: str, content: Any) -> bool:
    """D176：识别历史记录里由人类审批卡拒绝生成的 synthetic_tool 占位结果（与 D174 同源守住 S9-R1）。

    只认 `origin == "synthetic_tool"`、顶层 `ok is False`、`precheck is not True` 且 `error` 以
    `HUMAN_REJECT_ERROR_PREFIX` 开头的记录；真实工具返回同名文本或其他合成错误均返回 False。
    """
    if origin != "synthetic_tool":
        return False
    try:
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return False
    if not isinstance(parsed, dict) or parsed.get("ok") is not False or parsed.get("precheck") is True:
        return False
    err = parsed.get("error")
    return isinstance(err, str) and err.startswith(llm_module.HUMAN_REJECT_ERROR_PREFIX)


# D118（人选 A）：退出码 1 在这几个命令里是正常结果，不是执行出错——diff / cmp 有差异、grep 没匹配、机检有 FAIL 项。
# 只改人看的状态口径（工具帧的 `verdict` 键，桌面端显示成中性词、不计回合失败）；模型看到的结果原样不动。
# 只认「单条简单命令」：带 ; && || | 换行、反引号、$( 的复合命令，退出码不知道是谁给的，照旧算失败。
# `2>/dev/null`、`2>&1` 这类重定向不改命令语义，也不含上面这些记号，不用特殊处理。
_VERDICT_HEADS: dict[str, str] = {"diff": "有差异", "cmp": "有差异", "grep": "无匹配", "egrep": "无匹配",
                                  "fgrep": "无匹配", "rg": "无匹配"}
_CHECK_NOT_PASSED = "机检未通过"
_PRECHECK_BLOCKED = "预检拦截"
_HUMAN_REJECTED = "已拒绝"
_COMPOUND = re.compile(r";|&&|\|\||\||\n|`|\$\(")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_CHECK_SCRIPT = re.compile(r"(?:^|\s)-m\s+pipeline\.check_script(?:\s|$)")
_ERROR_SIGNAL_LINE_RE = re.compile(
    r"(?:^|\b)(?:FAIL\b|Traceback\b|Error:|Exception:|usage:|拒绝执行)",
    re.IGNORECASE,
)


def _bash_verdict(command: str) -> str | None:
    cmd = command.strip()
    if not cmd or _COMPOUND.search(cmd):
        return None
    if _CHECK_SCRIPT.search(cmd):
        return _CHECK_NOT_PASSED
    words = [w for w in cmd.split() if not _ENV_ASSIGN.match(w)]
    head = words[0].rsplit("/", 1)[-1] if words else ""
    return _VERDICT_HEADS.get(head)


def tool_verdict(
    name: str, command: str, content: Any, *, human_rejected: bool = False
) -> str | None:
    """D118 + 预检分级 + D176 人拒对齐：预检拦截、人类拒绝或退出码 1 属正常结果时返回状态词；其余返回 None。"""
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    try:
        parsed = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return None
    if isinstance(parsed, dict) and parsed.get("ok") is False:
        if parsed.get("precheck") is True:
            return _PRECHECK_BLOCKED
        if human_rejected:
            return _HUMAN_REJECTED
    if name not in ("bash", "run_pipeline"):
        return None
    result = parsed.get("result") if isinstance(parsed, dict) else None
    if not isinstance(result, dict) or result.get("ok") is not False or result.get("returncode") != 1:
        return None
    if name == "bash":
        return _bash_verdict(command)
    argv = result.get("argv")
    if isinstance(argv, list) and "pipeline.check_script" in [str(a) for a in argv]:
        return _CHECK_NOT_PASSED
    return None


def _fmt_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _clip_preview(text: str, *, keep: Literal["start", "end"] = "start") -> str | None:
    cleaned = _clean_preview(text).strip("\n")
    if not cleaned.strip():
        return None
    lines = cleaned.splitlines()
    if len(lines) > RESULT_PREVIEW_MAX_LINES:
        # 保留 1 行给省略提示，使最终输出严格不超过 RESULT_PREVIEW_MAX_LINES 行
        keep_lines = max(1, RESULT_PREVIEW_MAX_LINES - 1)
        hidden = len(lines) - keep_lines
        if keep == "end":
            kept = lines[-keep_lines:]
            out = f"…（省略前 {hidden} 行）\n" + "\n".join(kept)
        else:
            kept = lines[:keep_lines]
            out = "\n".join(kept) + f"\n…（余 {hidden} 行）"
    else:
        out = "\n".join(lines)
    if len(out) > RESULT_PREVIEW_MAX_CHARS:
        if keep == "end":
            out = "…" + out[-(RESULT_PREVIEW_MAX_CHARS - 1) :]
        else:
            out = out[: RESULT_PREVIEW_MAX_CHARS - 1] + "…"
    return out


def _edits_preview(edits: list[Any]) -> str | None:
    lines: list[str] = []
    for idx, item in enumerate(edits, 1):
        if not isinstance(item, dict):
            continue
        old_s = _clean_preview(item.get("old") or "").strip()
        new_s = _clean_preview(item.get("new") or "").strip()
        old_first = old_s.splitlines()[0] if old_s else ""
        new_first = new_s.splitlines()[0] if new_s else ""
        if len(edits) > 1:
            lines.append(f"#{idx}")
        if old_first:
            lines.append(f"- {old_first[:120]}{'…' if len(old_first) > 120 else ''}")
        if new_first:
            lines.append(f"+ {new_first[:120]}{'…' if len(new_first) > 120 else ''}")
    return _clip_preview("\n".join(lines), keep="start") if lines else None


def _error_meta_label(err_txt: str) -> str:
    """D176：把工具失败 error 归类为简短中文元信息，避免紧凑态露出裸 JSON。"""
    head = err_txt.split(":", 1)[0].strip()
    return {
        "ValueError": "参数无效",
        "TypeError": "参数类型错",
        "FileNotFoundError": "文件不存在",
        "PermissionError": "权限拦截",
        "TimeoutError": "执行超时",
    }.get(head, "执行出错")


def tool_result_preview(
    name: str,
    args: dict[str, Any] | None,
    content: Any,
    *,
    human_rejected: bool = False,
    root: Path | None = None,
    secret_values: list[str] | None = None,
) -> tuple[str | None, str | None]:
    """D173（3A）+ D176：在 core 侧为工具结果提炼受控的 `(result_meta, result_preview)`。

    实时 `_on_trace` 与历史 `_send_history` 共用本函数；桌面端不解析工具 JSON，
    先对已解析字段全量脱敏再按硬限截断（80 字元信息 / 12 行 1500 字预览），防密钥横跨截断边界泄漏。
    """
    raw = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None, None
    if not isinstance(parsed, dict):
        return None, None
    if secret_values is None:
        from pipeline.agent.tools import secret_values as _get_secret_values

        secrets = _get_secret_values(root)
    else:
        secrets = secret_values
    if secrets:
        parsed = _scrub_obj_strings(parsed, root, secrets)
    if parsed.get("ok") is False:
        err_txt = _clean_preview(str(parsed.get("error") or "")).strip("\n")
        if parsed.get("precheck") is True:
            return _PRECHECK_BLOCKED, (_clip_preview(err_txt, keep="start") if err_txt else None)
        if err_txt.startswith(llm_module.DUPLICATE_ERROR_PREFIX):
            return None, None
        if human_rejected:
            return _HUMAN_REJECTED, (_clip_preview(err_txt, keep="start") if err_txt else None)
        if not isinstance(parsed.get("result"), dict) and err_txt:
            return _error_meta_label(err_txt), _clip_preview(err_txt, keep="start")
    res = parsed.get("result")
    if not isinstance(res, dict):
        return None, None
    safe_args = args if isinstance(args, dict) else {}
    if secrets and safe_args:
        safe_args = _scrub_obj_strings(safe_args, root, secrets)

    meta: str | None = None
    preview: str | None = None

    if res.get("spilled") is True:
        orig_c = res.get("orig_chars")
        size_part = f"原 {orig_c} 字" if isinstance(orig_c, int) and not isinstance(orig_c, bool) else "已超限"
        suffix = "已落盘" if res.get("spill_path") else "已精简"
        meta = f"{size_part} · {suffix}"
        head = str(res.get("preview_head") or "")
        preview = _clip_preview(head, keep="start") if head.strip() else None
        return meta[:RESULT_META_MAX_CHARS], preview

    if name == "read_artifact":
        txt = str(res.get("text") or "")
        n_bytes = len(txt.encode("utf-8"))
        n_lines = txt.count("\n") + (1 if txt else 0)
        trunc = " · 已截断" if res.get("truncated") else ""
        if res.get("sliced"):
            if isinstance(res.get("matched_segments"), list):
                m_cnt = len(res["matched_segments"])
                tot = res.get("total_segments")
                seg_part = f"命中 {m_cnt}/{tot} 段" if isinstance(tot, int) else f"命中 {m_cnt} 段"
                meta = f"{seg_part} · {_fmt_bytes(n_bytes)}{trunc}"
            elif isinstance(res.get("matched_count"), int):
                tot = res.get("total_records")
                meta = f"命中 {res['matched_count']}/{tot} 条{trunc}" if isinstance(tot, int) else f"命中 {res['matched_count']} 条{trunc}"
            elif isinstance(res.get("matched_lines"), int):
                blks = res.get("returned_blocks")
                meta = f"命中 {res['matched_lines']} 行 · {blks} 块{trunc}" if isinstance(blks, int) else f"命中 {res['matched_lines']} 行{trunc}"
            elif isinstance(res.get("start_line"), int):
                el = res.get("end_line")
                tot = res.get("total_lines")
                rng = f"L{res['start_line']}-{el}" if isinstance(el, int) else f"L{res['start_line']}-"
                meta = f"{rng}/{tot} · {_fmt_bytes(n_bytes)}{trunc}" if isinstance(tot, int) else f"{rng} · {_fmt_bytes(n_bytes)}{trunc}"
            else:
                meta = f"切片 · {_fmt_bytes(n_bytes)}{trunc}"
        else:
            meta = f"{_fmt_bytes(n_bytes)} · {n_lines} 行{trunc}"
        preview = _clip_preview(txt, keep="start")
    elif name in ("write_episode_file", "write_note"):
        n_bytes = res.get("bytes")
        size_s = _fmt_bytes(n_bytes) if isinstance(n_bytes, int) and not isinstance(n_bytes, bool) else ""
        edits = safe_args.get("edits")
        if isinstance(edits, list) and edits:
            meta = f"局部 {len(edits)} 处" + (f" · {size_s}" if size_s else "")
            preview = _edits_preview(edits)
        else:
            meta = f"已写入 {size_s}".strip() if size_s else "已写入"
            body = safe_args.get("content")
            if isinstance(body, str) and body.strip():
                preview = _clip_preview(body, keep="start")
    elif name in ("bash", "run_pipeline"):
        rc = res.get("returncode")
        stdout = _clean_preview(res.get("stdout_tail") or "").strip("\n")
        stderr = _clean_preview(res.get("stderr_tail") or "").strip("\n")
        combined = f"{stdout}\n{stderr}" if (stdout and stderr) else (stdout or stderr)
        err_msg = _clean_preview(str(res.get("error") or res.get("message") or "")).strip("\n")
        out_lines = len(combined.splitlines()) if combined.strip() else 0
        parts: list[str] = []
        if isinstance(rc, int) and not isinstance(rc, bool):
            parts.append(f"退出码 {rc}")
            parts.append(f"{out_lines} 行输出" if out_lines else "无输出")
            if rc == 0 and stdout.strip() and stderr.strip():
                parts.append("含提示")
        elif combined.strip():
            parts.append(f"{out_lines} 行输出")
        elif err_msg:
            parts.append("未执行" if "需人类确认" in err_msg else "执行失败")
        else:
            parts.append("无输出")
        if res.get("truncated"):
            parts.append("已截断")
        meta = " · ".join(parts)
        if rc == 0 and stdout.strip():
            # 信号分层：命令成功时优先展示 stdout 结尾（紧凑态露出 [OK]），
            # 若同时有 stderr 提示则在前置紧凑区块保留告警摘要，展开态与历史回放不丢 WARN。
            if stderr.strip():
                stderr_lines = [ln for ln in stderr.splitlines() if ln.strip()]
                stderr_tail = "\n".join(f"[stderr] {ln}" for ln in stderr_lines[-3:])
                stdout_tail = "\n".join(stdout.splitlines()[-9:])
                preview = _clip_preview(f"{stderr_tail}\n{stdout_tail}", keep="end")
            else:
                preview = _clip_preview(stdout, keep="end")
        elif isinstance(rc, int) and not isinstance(rc, bool) and rc != 0 and combined.strip():
            # 失败时先在 stderr 定位高信号错误行（不把 stdout 拼到 stderr Traceback 尾部，
            # 避免 keep="end" 被正常进度行淹没）；仅当 stderr 无高信号行时再查 stdout。
            stderr_lines = [ln for ln in stderr.splitlines() if ln.strip()]
            stdout_lines = [ln for ln in stdout.splitlines() if ln.strip()]
            sig_stream: list[str] | None = None
            first_sig: int | None = None
            for stream in (stderr_lines, stdout_lines):
                idx = next((i for i, ln in enumerate(stream) if _ERROR_SIGNAL_LINE_RE.search(ln)), None)
                if idx is not None:
                    sig_stream = stream
                    first_sig = idx
                    break
            if sig_stream is not None and first_sig is not None:
                focused = "\n".join(sig_stream[first_sig:])
                is_tb = bool(re.match(r"^\s*Traceback\b", sig_stream[first_sig]))
                preview = _clip_preview(focused, keep="end" if is_tb else "start")
            else:
                preview = _clip_preview(combined, keep="end")
        elif combined.strip():
            preview = _clip_preview(combined, keep="end")
        elif err_msg and (rc is None or res.get("ok") is False):
            preview = _clip_preview(err_msg, keep="start")
        else:
            preview = None
    elif name == "read_status":
        step = str(res.get("current_step") or "").strip()
        blocked = bool(res.get("is_blocked"))
        if step:
            meta = f"{step} · 待审批" if blocked else step
        card = str(res.get("card") or "")
        if card.strip():
            preview = _clip_preview(card, keep="start")
    elif name == "list_episodes":
        eps = res.get("episodes") if isinstance(res.get("episodes"), list) else []
        projs = res.get("projects") if isinstance(res.get("projects"), list) else []
        parts = [f"{len(eps)} 期"]
        if projs:
            parts.append(f"{len(projs)} 个企划")
        meta = " · ".join(parts)
        if eps:
            preview = _clip_preview("\n".join(str(x) for x in eps), keep="start")
    elif name == "search_notes":
        hits = res.get("hits") if isinstance(res.get("hits"), list) else None
        if hits is not None:
            meta = f"命中 {len(hits)} 条"
            lines: list[str] = []
            for h in hits:
                if isinstance(h, dict):
                    # 真实返回键：notes 用 path/snippet，subs 用 ep/time/text，兼顾旧键 episode/file/start/source
                    head = " ".join(
                        str(h.get(k) or "").strip()
                        for k in ("ep", "episode", "path", "file", "time", "start", "source")
                        if h.get(k)
                    )
                    snip = _clean(h.get("text") or h.get("snippet") or h.get("line") or "").strip()
                    lines.append(f"[{head}] {snip}" if head and snip else (snip or head))
                elif isinstance(h, str):
                    lines.append(_clean(h))
            preview = _clip_preview("\n".join(x for x in lines if x), keep="start")
        elif isinstance(res.get("transcript"), str) or isinstance(res.get("text"), str):
            txt = str(res["transcript"] if isinstance(res.get("transcript"), str) else res["text"])
            ep_code = str(res.get("episode") or "").strip()
            prefix = f"整集字幕 {ep_code}" if ep_code else "整集字幕"
            meta = f"{prefix} · {_fmt_bytes(len(txt.encode('utf-8')))}"
            preview = _clip_preview(txt, keep="start")
    elif name == "web_search":
        items = res.get("results") if isinstance(res.get("results"), list) else []
        prov = str(res.get("provider") or "").strip()
        meta = f"{len(items)} 条结果" + (f" · {prov}" if prov else "")
        lines = []
        for it in items:
            if isinstance(it, dict):
                t = _clean(it.get("title") or "").strip()
                u = _clean(it.get("url") or "").strip()
                lines.append(f"{t} — {u}" if t and u else (t or u))
        preview = _clip_preview("\n".join(x for x in lines if x), keep="start")
    elif name in ("web_fetch", "crawl", "browser", "chrome"):
        pages = res.get("pages") if isinstance(res.get("pages"), list) else None
        if pages is not None:
            meta = f"{len(pages)} 个标签页"
            lines = []
            for pg in pages:
                if isinstance(pg, dict):
                    pid = pg.get("id") or pg.get("page_id")
                    t = _clean(pg.get("title") or "").strip()
                    u = _clean(pg.get("url") or "").strip()
                    prefix = f"#{pid} " if pid is not None else ""
                    lines.append(f"{prefix}{t} — {u}" if t and u else f"{prefix}{t or u}")
            preview = _clip_preview("\n".join(x for x in lines if x), keep="start")
        else:
            txt = str(res.get("text") or res.get("markdown") or res.get("content") or res.get("snapshot") or "")
            # browser/chrome 截图真实返回键为 file（带可选 size=[w,h]），兼顾历史键 saved/screenshot_path/path
            saved = res.get("file") or res.get("saved") or res.get("screenshot_path") or res.get("path")
            title = _clean(res.get("title") or "").strip()
            if saved and not txt.strip():
                size = res.get("size")
                size_s = (
                    f" · {size[0]}×{size[1]}"
                    if isinstance(size, list)
                    and len(size) == 2
                    and all(isinstance(v, int) and not isinstance(v, bool) for v in size)
                    else ""
                )
                meta = f"已保存 {Path(str(saved)).name}{size_s}"
            elif txt.strip():
                n_bytes = len(txt.encode("utf-8"))
                meta = f"{_fmt_bytes(n_bytes)}" + (f" · {title[:40]}" if title else "")
                preview = _clip_preview(txt, keep="start")
            elif title:
                meta = title[:RESULT_META_MAX_CHARS]
            elif res.get("final_url") or res.get("url"):
                u = _clean(res.get("final_url") or res.get("url") or "").strip()
                pid = res.get("page_id")
                act_s = _clean(res.get("action") or "").strip()
                prefix = f"tab#{pid}" if pid is not None else act_s
                meta = f"{prefix} · {u}" if prefix and u else (u or prefix)
            elif res.get("closed") is True or res.get("action") == "close":
                pid = res.get("page_id")
                meta = f"已关闭 tab#{pid}" if pid is not None else "已关闭标签页"
    elif name == "write_memory":
        summary = str(res.get("summary") or "").strip()
        after_len = res.get("after_len")
        meta = summary or (f"{after_len} 字" if isinstance(after_len, int) else "已更新")
        preview = _clip_preview(str(res.get("text") or ""), keep="start")
    elif name == "fact_add":
        # 真实返回结构见 pipeline/facts.py::add：results 每项为 {ok:True, id, level, match, hint} 或 {ok:False, error}
        items = res.get("results") if isinstance(res.get("results"), list) else []
        raw_entries = safe_args.get("entries") if isinstance(safe_args.get("entries"), list) else []
        if items:
            ok_items = [x for x in items if isinstance(x, dict) and x.get("ok") is True]
            fail_items = [x for x in items if isinstance(x, dict) and x.get("ok") is False]
            exact_cnt = sum(1 for x in ok_items if x.get("match") == "exact")
            meta_parts: list[str] = []
            if ok_items:
                meta_parts.append(f"写入 {len(ok_items)} 条" + (f"（逐字命中 {exact_cnt}）" if exact_cnt else ""))
            if fail_items:
                meta_parts.append(f"失败 {len(fail_items)} 条")
            meta = " · ".join(meta_parts) if meta_parts else None
            match_labels = {"exact": "逐字命中", "approx": "标点偏差", "none": "未命中"}
            lines = []
            for idx, x in enumerate(items):
                if not isinstance(x, dict):
                    continue
                if x.get("ok") is False:
                    err = _clean(x.get("error") or "校验失败").strip()
                    lines.append(f"✗ {err[:80]}")
                    continue
                fid = _clean(x.get("id") or "").strip()
                lvl = _clean(x.get("level") or "").strip()
                m_tag = match_labels.get(str(x.get("match") or "").strip(), "")
                entry_arg = raw_entries[idx] if idx < len(raw_entries) and isinstance(raw_entries[idx], dict) else {}
                cl = _clean(entry_arg.get("claim") or x.get("claim") or "").strip()
                lines.append(" · ".join(p for p in (fid, lvl, m_tag, cl[:80]) if p))
            preview = _clip_preview("\n".join(x for x in lines if x), keep="start")
    elif name == "acquire_propose":
        added = res.get("added")
        skipped = res.get("skipped")
        a_n = len(added) if isinstance(added, list) else (added if isinstance(added, int) else 0)
        s_n = len(skipped) if isinstance(skipped, list) else (skipped if isinstance(skipped, int) else 0)
        meta = f"登记 {a_n} 条" + (f" · 跳过 {s_n}" if s_n else "")
    elif name == "cover_edit":
        out = res.get("output") or res.get("path")
        meta = f"已生成 {Path(str(out)).name}" if out else "已完成"
    elif name == "view_image":
        w, h = res.get("width"), res.get("height")
        if isinstance(w, int) and isinstance(h, int):
            meta = f"{w}×{h}"
        else:
            meta = "已载入图片"
    else:
        for key in ("summary", "message", "text"):
            val = res.get(key)
            if isinstance(val, str) and val.strip():
                preview = _clip_preview(val, keep="start")
                break

    if meta is not None:
        meta = _clean(meta).strip()
        if len(meta) > RESULT_META_MAX_CHARS:
            meta = meta[: RESULT_META_MAX_CHARS - 1] + "…"
        if not meta:
            meta = None
    return meta, preview


def _echo_line(name: str, args: dict[str, Any]) -> str:
    """终端 `[tool]` 回显（与 Spec 1 cli.py:803-819 同一规则，扩展到全部工具）。"""
    return _clean(f"[tool] {name} {tool_summary(name, args)}".strip())


def _target_of(memory_plan: Any, argv: list[str] | None, args: dict[str, Any]) -> str:
    if memory_plan is not None:
        return str(memory_plan.summary)
    if argv:
        return " ".join(argv)
    from pipeline.agent.cli import candidates_brief as _candidates_brief

    return str(
        args.get("filename", "")
        or args.get("command", "")
        or args.get("url", "")
        or _candidates_brief(args.get("candidates"))
    )


def _tool_request(
    name: str,
    args: dict[str, Any],
    argv: list[str] | None,
    ep_dir: Path | None,
    status: Any,
    memory_plan: Any,
    turn_id: str | None = None,
    *,
    loop_label: str | None = None,
    command_preview: list[str] | None = None,
    session_allow: bool = False,
    card_summary: list[str] | None = None,
    root: Path | None = None,
) -> HumanRequest:
    from pipeline.agent.memory import render_plan_preview
    from pipeline.agent.status_card import render_approval_card
    from pipeline.approvals import human_stop_of

    stop_label = None
    if status is not None:
        stop = human_stop_of(status.current_step)
        if stop is not None and argv and any(
            m in argv or f"pipeline.{m}" in argv for m in ("tts", "clips", "render")
        ):
            stop_label = f"[{stop}] 当前处于停机点 {status.current_step}"
    if loop_label:
        stop_label = loop_label if stop_label is None else f"{stop_label}；{loop_label}"

    from pipeline.agent.tools import secret_values as _get_secret_values

    secrets = _get_secret_values(root)
    card_args = (
        _scrub_obj_strings(args, root, secrets)
        if secrets and isinstance(args, dict) and name not in ("write_episode_file", "write_note")
        else args
    )
    mem_preview = (
        [_scrub_raw(str(ln), root, secrets) for ln in render_plan_preview(memory_plan)]
        if memory_plan
        else None
    )
    cmd_preview = (
        [_scrub_raw(str(ln), root, secrets) for ln in command_preview]
        if command_preview is not None
        else None
    )
    card = render_approval_card(
        name,
        card_args,
        argv=argv,
        stop_label=stop_label,
        episode_dir=ep_dir,
        memory_preview=mem_preview,
        command_preview=cmd_preview,
        root=root,
    )
    body = card.split("\n")
    if body and body[-1].strip().startswith("└─"):
        body.pop()  # 终端提示符行：协议下由 options 承担
    # §3.2 的 danger = 卡片「危险标记」那一行的值（M9 实测此前取的是末行的终端提示符）。
    # 取第一行：真标记行总在正文之前，其后的记忆全文、写稿 diff（D47）可能含模型写的「危险标记:」字样
    marks = [ln.split("危险标记:", 1)[1].strip() for ln in body if "危险标记:" in ln]
    fields = {
        "tool": name,
        "args": (
            _scrub_arg_tree(args, root=root, secret_values=secrets)
            if isinstance(args, dict)
            else _scrub_str(str(args), root, secrets)
        ),
        "argv": [_scrub_raw(str(x), root, secrets) for x in (argv or [])],
        "target": _scrub_raw(_target_of(memory_plan, argv, args), root, secrets),
        "stop_label": stop_label,
        "danger": _clean(_scrub_raw(marks[0] if marks else "无", root, secrets)),
        "memory_preview": list(mem_preview) if mem_preview else [],
    }
    return HumanRequest(
        request_id=new_request_id(),
        kind="tool_call",
        # §3.1：回合内的请求带本回合 turn_id（M9 实测此前写死 None，review_tool_call 收到的 turn_id 白传）
        turn_id=turn_id,
        title=f"工具审查: {name}",
        card_text=_scrub_raw("\n".join(body), root, secrets),
        fields=fields,
        # ADR-0030 决策 5：bash 硬危险 / cloud 卡多一个「本会话都批准」（排在中间：终端 y 取首项、其余取末项）
        options=("approve", SESSION_ALLOW_DECISION, "reject") if session_allow else ("approve", "reject"),
        feedback_allowed=True,
        card_summary=(
            _scrub_raw("\n".join(_clean(ln) for ln in card_summary), root, secrets)
            if card_summary
            else None
        ),
    )


class SessionHost:
    """进程内每期一个：持有租约、中断控制、主会话对象与其 messages 列表对象（§2.6）。

    `log_dir`（Spec 18 §3.1）：会话记录所在目录，缺省即期目录；idea 会话传 `data/_idea`，
    `ep_dir` 保持 `None`——日志的家不是期目录，需期工具照报「先建期」。
    """

    def __init__(
        self,
        ep_dir: Path | str | None,
        *,
        root: Path | None = None,
        channel: HumanChannel,
        ephemeral: bool = False,
        log_dir: Path | str | None = None,
    ) -> None:
        self.ep_dir = Path(ep_dir).resolve() if ep_dir is not None else None
        self.log_dir = Path(log_dir).resolve() if log_dir is not None else self.ep_dir
        # D81 §4.2：会话类型由树规则在**字面路径**上得出（软链卷的企划归属按字面，红队 R-5）；
        # 企划目录本身作期目录绑定时是企划会话。project_dir 保持字面路径（注入、读域、记忆都从它取）
        from pipeline import project as project_mod

        self.session_kind = "idea"
        self.project_dir: Path | None = None
        if ep_dir is not None:
            literal = project_mod.literal_episode_path(ep_dir, root)
            kind = project_mod.classify_dir(literal, root) if literal is not None else None
            if kind == "project":
                self.session_kind, self.project_dir = "project", literal
            elif kind == "volume":
                self.session_kind, self.project_dir = "volume", project_mod.project_of(literal, root)
            else:
                self.session_kind = "episode"
        self.root = root
        self.channel = channel
        self.ephemeral = ephemeral
        self.interrupt = TurnInterrupt()
        self.lease: EpisodeLease | None = None
        self.lease_error: str | None = None
        self.main_messages: list[dict[str, Any]] | None = None
        # D91：本会话的模型 / 推理强度设置（按 sid 落盘，见 sid 的 setter）。先于 sid 赋值初始化
        self.model_override = model_switch.Override()
        self.model_override_warning: str | None = None
        self._sid: str | None = None
        self.sid = None
        # 抓取执行器注入点（§2.4.4 第 4 条）：生产默认走 run_pipeline，测试注入替身
        # D100：提议后核对钩子的执行器注入点（测试用）；None = 经 run_pipeline 跑 `acquire check`
        self.check_executor: Callable[[list[int]], dict[str, Any]] | None = None
        self._main: AgentSession | None = None
        self._scope_override: str | None = None
        self.resume_state: dict[str, Any] | None = None
        # ADR-0030 决策 5：「本会话都批准」过的同类键。只在进程内存，换会话 / 重启即失效
        self.session_allow: set[str] = set()
        # ADR-0030 修订：本会话已批准开机的活跃云端 `(provider, slot)`；`cloud down` 成功后自动撤销
        self.cloud_session_authorized: set[tuple[str, str]] = set()
        # D79 排队消息（照 Pi 的 steering）：协议进程注入取队列函数，返回 [{id, text}]；
        # 终端没有排队，保持 None。送达通知同理（协议下发 steer_delivered 帧）
        self.steer_source: Callable[[], list[dict[str, str]]] | None = None
        self.on_steer_delivered: Callable[[list[str]], None] | None = None

    # ---- D91：会话级模型设置 ----

    @property
    def sid(self) -> str | None:
        return self._sid

    @sid.setter
    def sid(self, value: str | None) -> None:
        """sid 一确定就对齐本会话的模型设置：盘上有 → 读回（重开旧会话）；盘上没有而内存里有
        （新会话发第一条消息之前就 /model 过）→ 写下去。sid 只在会话开头赋一次。"""
        self._sid = value
        if value is None or self._persist_dir() is None:
            return
        stored, warning = model_switch.load(self._persist_dir(), value)
        self.model_override_warning = warning
        if not stored.empty:
            self.model_override = stored
        elif not self.model_override.empty and warning is None:
            self._save_override()

    def _persist_dir(self) -> Path | None:
        return None if self.ephemeral else self.log_dir

    def _save_override(self) -> None:
        d = self._persist_dir()
        if d is None or self._sid is None:
            return
        try:
            model_switch.save(d, self._sid, self.model_override)
        except (OSError, model_switch.ModelSwitchError) as exc:
            self.model_override_warning = f"本会话模型设置没能落盘（{exc}），重开会话后会回到默认"

    def set_model_override(self, override: "model_switch.Override") -> None:
        """改本会话设置：内存立即生效（下一轮起），有 sid 就落盘；没有 sid 等 sid 确定时再写。"""
        self.model_override = override
        self._save_override()

    def effective_llm_config(self, root: Path | None = None) -> Any:
        """默认配置叠本会话设置——回合、压缩、起标题、读数分母都取这一份（D91）。"""
        eff_root = root or self.root
        return model_switch.effective_config(
            llm_module.load_llm_config(eff_root), self.model_override, root=eff_root  # 晚绑定：测试可打桩
        )

    # ---- 登记 ----

    def matches(self, ep_dir: Path | str | None) -> bool:
        """期目录一致性（resolve 后比较）：不一致即按「没有登记」处理（§2.6）。"""
        if ep_dir is None or self.ep_dir is None:
            return ep_dir is None and self.ep_dir is None
        try:
            return Path(ep_dir).resolve() == self.ep_dir
        except OSError:
            return False

    def bind_main(self, messages: list[dict[str, Any]]) -> None:
        self.main_messages = messages

    def ensure_lease(self) -> EpisodeLease | None:
        """懒取租约（§2.5）：首个 agent 回合取，进程生命期持有。失败只记原因，不抛。

        只服务期会话。idea 会话的租约在启动时由 `acquire_idea_lease` 当场取、取不到就退出
        （Spec 18 §3.1：不许走这里的静默路径退回非持久）。
        """
        if self.ephemeral or self.log_dir is None:
            return None
        if self.lease is not None or self.lease_error is not None:
            return self.lease
        try:
            self.lease = EpisodeLease.acquire(self.log_dir)
        except (SessionLocked, SessionLogBroken) as exc:
            self.lease_error = str(exc)
        return self.lease

    def session(self, *, persist: bool, scope_mode: str, extra_prompt: str = "") -> "AgentSession":
        if persist and self._main is not None:
            self._main.extra_prompt = extra_prompt
            return self._main
        session = AgentSession(
            self, scope_mode=scope_mode, persist=persist, extra_prompt=extra_prompt
        )
        if persist:
            self._main = session
        return session

    def set_scope_override(self, value: str | None) -> None:
        self._scope_override = value
        if self._main is not None:
            self._main.set_scope_override(value)

    # ---- 分派 ----

    def dispatch(
        self,
        line: str,
        messages: list[dict[str, Any]],
        ep_dir: Path | str | None,
        scope: str,
        status: Any = None,
        extra_prompt: str = "",
        root: Path | None = None,
        approve_cb: Callable[[str, dict], Any] | None = None,
        tracker: Any = None,
    ) -> dict[str, Any]:
        """一轮对话（`cli._dispatch_agent_turn` 的全部语义）。"""
        persist = messages is self.main_messages
        self.ensure_lease()
        session = self.session(
            persist=persist, scope_mode=scope, extra_prompt=extra_prompt
        )
        return session.run_turn(
            line,
            messages=messages,
            scope=scope,
            status=status,
            tracker=tracker,
            root=root if root is not None else self.root,
            approve_cb=approve_cb,
            ep_dir=ep_dir,
        )


# run_turn 的 ep_dir 缺省哨兵：None 是合法的期目录（idea 无期），不能拿来表示「未传」
_HOST_EP = object()


@contextlib.contextmanager
def _sigint_blocked() -> Iterator[None]:
    """临界区内把 SIGINT 推迟到区段结束（D62 压缩落盘 + 原地改写）。

    不用 `pthread_sigmask`：它只屏蔽主线程，终端 Ctrl-C 发给整个进程，内核会交给任何没屏蔽的
    线程（REPL 里常驻着事件发布守护线程），CPython 照样在主线程下一条字节码抛出（复核 A 实测）。
    Python 层处理器**总在主线程**执行、与哪个线程收到信号无关——区内换成「只记一笔」，
    退出时恢复原处理器，记过就交给原处理器补一次（缺省处理器 = 抛 KeyboardInterrupt）。
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    hits: list[int] = []
    previous = signal.signal(signal.SIGINT, lambda signum, frame: hits.append(signum))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
        if hits and callable(previous):
            previous(signal.SIGINT, None)


def _k(tokens: int | None) -> str:
    """notice 用的 token 读数：12345 → 12.3k；None → ?。"""
    return "?" if tokens is None else f"{tokens / 1000:.1f}k"


class AgentSession:
    """一条会话线（主会话或子会话）。"""

    def __init__(
        self,
        host: SessionHost,
        *,
        scope_mode: str,
        persist: bool,
        extra_prompt: str = "",
    ) -> None:
        self.host = host
        self.scope_mode = scope_mode
        self.persist = persist
        self.extra_prompt = extra_prompt
        self.interrupt = host.interrupt
        self.channel = host.channel
        self._scope_override = host._scope_override
        self.messages: list[dict[str, Any]] = []
        self._turn_id = ""
        self._draft_writes = 0  # 本轮已放行的草稿写入次数（2026-10-08 spec §A：免卡限次）
        self._scope = scope_mode
        self._log_broken = False
        self._last_records: list[dict[str, Any]] = []
        self._injected_docs: dict[str, str] = {}
        self._tool_summaries: dict[int, str] = {}  # 本条回复内 index → start 帧的 summary（end 帧复用）
        self._tool_args: dict[int, dict[str, Any]] = {}  # D173：本条回复内 index → start 帧的 args（end 帧提炼结果预览用）
        self._tool_commands: dict[int, str] = {}   # D76：bash 调用 index → 完整命令（摘要只有 80 字，复制要原文）
        self._tool_descriptions: dict[int, str] = {}  # D80：bash 调用 index → 模型给的用途（工具行主文本）
        self._turn_secrets: list[str] | None = None  # D176：单回合内缓存已知密钥列表，避免每条工具重复扫盘
        # D62 上下文压缩：摘要器失败 / 膨胀 / 压不了之后本会话不再自动压缩（spec §4.5）
        self.auto_compact_disabled = False
        self._compact_warned: set[str] = set()   # 「自动压缩不可用」只提示一次
        # 本回合最近一次压缩点：(压缩后长度, tracker 快照)。回合要回滚时只回到这里（spec §九 偏离 10）
        self._rollback_mark: tuple[int, Any] | None = None
        self._turn_compaction: dict[str, Any] | None = None  # 本回合压缩记账：首次压缩前、末次压缩后
        self._tracker: Any = None
        self._egress_trusted: list[str] = []
        self._egress_skip_turn = ""   # 本回合已提示过「预检不过、这次不压」
        self._root: Path | None = None
        self._ep_dir: Path | None = host.ep_dir
        # 流式正文增量聚合缓冲（避免逐 token 发海量 IPC 帧：满 48 字、遇换行或距上次推送 >=50 ms 即刷出）
        self._stream_buf: list[str] = []
        self._stream_buf_chars = 0
        self._stream_last_flush = 0.0
        # D173：流式思考增量聚合缓冲（与正文增量同策略批攒刷出）
        self._think_buf: list[str] = []
        self._think_buf_chars = 0
        self._think_last_flush = 0.0
        # Google 原生协议本会话已触发 MALFORMED_RESPONSE / 空包熔断关闭 includeThoughts 的模型集合
        self._google_thoughts_disabled_models: set[str] = set()
        # 当前回合内第几次模型调用（1-based，由 llm.py 经 on_activity 推进；供流式/定型内容块精确按 (turn_id, step) 对齐）
        self._current_step = 0
        # D106：本回合实际生效的模型名（写入 turn_end.model，供中途换模型检测）
        self._turn_model: str | None = None

    # ---- 会话记录 ----

    def set_scope_override(self, value: str | None) -> None:
        self._scope_override = value

    def _record(self, record: dict[str, Any], origin: str | None = None) -> None:
        if not self.persist or self._log_broken:
            return
        lease = self.host.lease
        if lease is None:
            return
        try:
            if origin is not None:
                record = {**record, "origin": origin}
            lease.append({**record, "turn_id": record.get("turn_id") or self._turn_id})
        except SessionLogBroken as exc:
            # 会话记录丢了就无法恢复：标记损坏，此后不再写盘，绝不静默继续（§2.5）
            self._log_broken = True
            self.channel.show("stderr", {"text": f"[会话] 记录写盘失败，本会话此后不再落盘：{exc}"})

    def _commit(self, message: dict[str, Any], origin: str, docs: list[dict[str, str]] | None = None) -> None:
        """唯一提交入口：写盘 → 追加进内存（§2.5）。中断不可能落在两步之间。"""
        if origin == "assistant":
            self._discard_thinking_delta()
            thinking_text = extract_thinking_text(message)
            if thinking_text and self.channel is not None:
                self.channel.show(
                    "thinking",
                    {"turn_id": self._turn_id, "step": getattr(self, "_current_step", 0), "text": thinking_text},
                )
            self._flush_text_delta()
        record: dict[str, Any] = {"k": "msg", "message": message}
        if docs:
            record["docs"] = docs
        # 延迟区闭集（§2.2 第 3 条）：区内到达的中断在退出时才抛，所以下面这两步
        # 不会被**撕开**（MUT-37）。注意 `defer()` 只是在 yield 处接住异常——落在
        # `_record` 里的信号照旧会丢掉后面的 `append`（盘上有、内存里没有 → 配对照
        # 不上 → 下次请求 400），所以这里显式把两步做完再抛。
        with self.interrupt.defer():
            try:
                self._record(record, origin)
            except KeyboardInterrupt:
                self.messages.append(message)
                raise
            self.messages.append(message)

    def _open_session(self, scope: str, tracker: Any, root: Path | None) -> None:
        """首个落盘回合写 `session_start`；带 `--continue` 时写 `segment_start`（§2.5）。"""
        if not self.persist or self.host.lease is None or self.host.sid is not None:
            return
        import hashlib

        resident = tracker.resident_prompt or ""
        resident_sha = hashlib.sha256(resident.encode("utf-8")).hexdigest()
        resume = self.host.resume_state
        if resume is None:
            sid = secrets.token_hex(8)
            # D157：新 sid 的 presence 在首个落盘回合登记（此前协议层还没有 sid 可 claim）
            from pipeline.agent.session_log import claim_sid

            try:
                claim_sid(self.host.lease.ep_dir, sid)
            except Exception:
                pass  # presence 写不进不挡会话：并发 append 的短锁仍保证行不撕裂
            self.host.lease.begin(sid, resumed_from_seq=0)
            self.host.sid = sid
            self._record({
                "k": "session_start", "schema": SCHEMA_NAME, "episode": self._episode_name(),
                "scope_mode": self.scope_mode, "resident_sha256": resident_sha,
                "pid": os.getpid(),
            })
            return
        sid = str(resume["sid"])
        self.host.lease.begin(sid, resumed_from_seq=int(resume.get("last_seq", 0)))
        self.host.sid = sid
        self._record({
            "k": "segment_start", "resident_sha256": resident_sha, "pid": os.getpid(),
            "resumed_from_seq": int(resume.get("last_seq", 0)),
        })
        self._injected_docs = dict(resume.get("docs") or {})
        if resume.get("resident_sha256") and resume["resident_sha256"] != resident_sha:
            self.channel.show("notice", {
                "level": "info", "code": "resident_changed",
                "text": "系统提示常驻层已按当前文件重建（规程/spec 有改动）。",
            })

    def _episode_name(self) -> str:
        return self.host.ep_dir.name if self.host.ep_dir is not None else ""

    # ---- 回合 ----

    def run_turn(
        self,
        line: str,
        *,
        messages: list[dict[str, Any]],
        scope: str,
        status: Any = None,
        tracker: Any = None,
        root: Path | None = None,
        approve_cb: Callable[[str, dict], Any] | None = None,
        turn_id: str | None = None,
        ep_dir: Path | str | None | object = _HOST_EP,
        annotations: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """跑一轮（§4.7 的处理顺序）。

        `turn_id` 可由调用方给定：协议要先发 `turn_started{turn_id}` 出去，host 才可能
        发回 `interrupt{turn_id}`（§3.1）；终端路径不传，自行生成。
        `ep_dir` 由包装传入（§4.3）：工具上下文的期目录取它；不传（协议进程、测试直调）即登记本身的期。
        """
        from pipeline.agent.assembly import step_key_of
        from pipeline.agent.llm import LLMError, local_directive_message  # noqa: F401

        if tracker is None:
            raise ValueError(
                "tracker 必须由 run_agent_loop 创建并作为会话级单例传入，"
                "严禁在 _dispatch_agent_turn 轮内懒创建（Spec 1 M4 铁律）"
            )
        if self.channel is None:
            # 内核不变量（§2.4.2 第 5 条 / TK-5）：没有可问人的通道，工具循环一步都不许跑。
            # 模型自答的通道不存在，这条断言就是「答复只能来自人」的最后一道机制保证。
            raise RuntimeError("没有可用的通道：拒绝运行工具循环（Spec 9 §2.4.2）")

        self.messages = messages
        self._turn_id = turn_id or secrets.token_hex(8)
        self._current_step = 0
        self._draft_writes = 0
        self._tracker = tracker
        self._root = root
        self._rollback_mark = None
        self._turn_compaction = None
        self._discard_text_delta()
        self._discard_thinking_delta()
        self._tool_summaries.clear()
        self._tool_commands.clear()
        self._tool_descriptions.clear()
        self._tool_args.clear()
        self._turn_secrets = None
        self._ep_dir = self.host.ep_dir if ep_dir is _HOST_EP else (
            Path(ep_dir).resolve() if ep_dir is not None else None  # type: ignore[arg-type]
        )
        effective_scope = self._scope_override or scope
        # 本轮的工具审查一律用调用方给的 scope（终端每轮热推导，M11 锚点不动）；
        # 绝不在这里从 status 重新推一份——那会把 pipeline scope 的回合按产物阶段错配成 creative。
        self._scope = effective_scope
        with self.interrupt.installed():
            snapshot = (len(messages), copy.deepcopy(tracker))
            outcome: dict[str, Any] | None = None
            try:
                # 回合起点的写盘临界区（§2.2 第 3 条）：区内到达的中断等退出后再抛，
                # 写盘与进内存不会被撕开。浮出后由本函数的 except 接住 → interrupted + 回滚。
                with self.interrupt.defer():
                    self._open_session(effective_scope, tracker, root)
                    self._record({
                        "k": "turn_start",
                        "scope": effective_scope,
                        "step_key": step_key_of(status.current_step if status else None),
                    })
                degraded = self._assemble(
                    messages, tracker, status, effective_scope, line, root=root, annotations=annotations,
                )
                if degraded is not None:
                    self.channel.show("stdout", {"text": f"\n{degraded['content']}"})
                    self._finish_turn(snapshot, tracker, {"stopped": "degraded"}, messages)
                    return {"stopped": "degraded", "messages": messages, "final": degraded}

                from pipeline.agent.assembly import route_trusted_texts

                # 出网断言可信集 = (a) 本进程已提交的规程正文 ∪ (b) 路由表当前正文（Spec 16 §5.2.4）
                egress_trusted = [
                    *tracker.trusted_doc_texts, *route_trusted_texts(effective_scope, root=root)
                ]
                self._egress_trusted = egress_trusted  # D62：自动压缩改写前用同一可信集预检
                outcome = llm_module.run_tool_loop(
                    messages,
                    ctx=self._tool_context(effective_scope, root),
                    # D91：本会话的模型 / 推理强度（没设过就是默认配置；缺配置时为 None → 循环自己降级）
                    config=self.host.effective_llm_config(root),
                    egress_trusted=egress_trusted,
                    # approve 显式传 None（裸循环适配器不用），control 才是生产路径。
                    # 现有多处打桩的签名带位置参数 approve，不传就当场 TypeError。
                    approve=None,
                    control=self._control(
                        turn_id=self._turn_id, status=status, root=root, approve_cb=approve_cb
                    ),
                )
            except KeyboardInterrupt:
                # 首个模型请求之前浮出（回合起点/装配期）：本轮 0 条回复 → 回滚（§2.3 第 3 条）
                outcome = {
                    "stopped": "interrupted", "rollback": True,
                    "llm_calls": 0, "tool_calls_made": 0, "tool_executions": 0,
                    "duplicates_rejected": 0, "checkpoints": 0,
                    "wrapup": "skipped" if self.interrupt.skip_wrapup else "none",
                }
            except LLMError as exc:
                self._discard_text_delta()
                self._discard_thinking_delta()
                self.channel.show("stdout", {"text": f"[FAIL] {exc}"})
                self._rollback(messages, snapshot, tracker)
                return {"stopped": "error", "messages": messages, "final": {}}
            except PermissionError as exc:
                self._discard_text_delta()
                self._discard_thinking_delta()
                self.channel.show("stdout", {"text": f"[BLOCKED] 出网被拦截：{exc}"})
                self.channel.show("stdout", {
                    "text": "          本次请求未发出。请改问不含受限内容（密钥/音频清单/补片素材）的问题。"
                })
                self._rollback(messages, snapshot, tracker)
                return {"stopped": "error", "messages": messages, "final": {}}
            self._finish_turn(snapshot, tracker, outcome, messages)
            if outcome.get("stopped") == "interrupted":
                # I-8：非正常停止要看得见（“不知为何停了”比多一行更难查）
                self.channel.show("stdout", {
                    "text": "[中断] 本轮已停止，已执行的工具结果保留在会话中。"
                })
            if self.interrupt.clear_dropped():
                self.channel.show("notice", {
                    "level": "info", "code": "interrupt_dropped",
                    "text": "回合并已结束，这次中断被丢弃（未带进空闲态）。",
                })
            return outcome

    def _finish_turn(
        self, snapshot: tuple, tracker: Any, outcome: dict[str, Any], messages: list[dict[str, Any]]
    ) -> None:
        if outcome.get("stopped") == "degraded":
            return
        if outcome.get("rollback"):
            self._rollback(messages, snapshot, tracker)
        # 压缩记账以会话层为准：压缩落完后才浮出的中断，工具循环那边记不上（审查 #3）
        compaction = self._turn_compaction or {}
        outcome["compacted"] = bool(compaction)
        outcome["tokens_before"] = compaction.get("tokens_before")
        outcome["tokens_after"] = compaction.get("tokens_after")
        from pipeline.agent.tools import turn_error_text  # 延迟 import：与本文件其余 tools 引用同口径（避循环）

        if outcome.get("rollback") or not outcome.get("final"):
            self._discard_thinking_delta()
            self._discard_text_delta()
        else:
            self._discard_thinking_delta()
            self._flush_text_delta()
        sync_state = getattr(tracker, "script_sync", None) or {}
        sync_meta = None if outcome.get("rollback") else _script_sync_meta(sync_state)
        recorded_model = None if outcome.get("rollback") else self._turn_model
        with self.interrupt.absorbed():
            self._record({
                "k": "turn_end",
                "stopped": outcome.get("stopped", "error"),
                "llm_calls": outcome.get("llm_calls", 0),
                "tool_calls": outcome.get("tool_calls_made", 0),
                "tool_executions": outcome.get("tool_executions", 0),
                "duplicates_rejected": outcome.get("duplicates_rejected", 0),
                "checkpoints": outcome.get("checkpoints", 0),
                "wrapup": outcome.get("wrapup", "none"),
                "duration_s": round(float(outcome.get("elapsed_s", 0.0)), 3),
                "prompt_chars": outcome.get("prompt_chars", 0),
                "prompt_tokens": outcome.get("prompt_tokens"),  # D56：服务商给的输入 token；拿不到为 None
                "cached_tokens": outcome.get("cached_tokens"),  # 服务商缓存命中 token（Google cachedContentTokenCount 等）
                "thoughts_tokens": outcome.get("thoughts_tokens"),  # 服务商思考 token（Google thoughtsTokenCount 等）
                "lookups": outcome.get("lookups"),  # D48 ①：本回合查证调用按类计数；本地指令等无模型回合为 None
                # 报错原文（脱敏、截断）：0 次模型调用就失败的回合，事后只能靠这一行知道是哪一类错（2026-10-13）
                "error": turn_error_text(outcome.get("error"), self._root),
                "recovered": False,
                # D62 人裁决②：压缩改写了工作前提，turn_end 如实带出（desktop 读数「压缩后（压缩前峰值）」用）
                "compacted": outcome["compacted"],
                "tokens_before": outcome["tokens_before"],
                "tokens_after": outcome["tokens_after"],
                "llm_retries": outcome.get("llm_retries", 0),  # D93：本回合模型请求自动重试次数
                **({"model": recorded_model} if recorded_model else {}),
                **({"script_sync_meta": sync_meta} if sync_meta is not None else {}),
            })
            if (
                sync_meta is not None
                and self.persist
                and not self._log_broken
                and self._ep_dir is not None
                and self.host.sid
            ):
                _persist_script_sync_snapshot(self._ep_dir, self.host.sid, sync_state)
            if isinstance(self.host.resume_state, dict):
                if sync_meta is not None:
                    self.host.resume_state["script_sync"] = copy.deepcopy(sync_state)
                    self.host.resume_state["script_sync_meta"] = copy.deepcopy(sync_meta)
                if recorded_model:
                    self.host.resume_state["last_model"] = recorded_model
            if self._log_broken:
                self.channel.show("notice", {
                    "level": "error", "code": "session_log_broken",
                    "text": "会话记录已损坏，本轮不再落盘。请开新会话（不加 --continue）。",
                })

    def _rollback(self, messages: list[dict[str, Any]], snapshot: tuple, tracker: Any) -> None:
        """回滚 = 恢复到回合开始时的快照（§2.3 第 3 条）。

        D62：本回合压缩过 → 回合起点的快照水位已失效（压缩把历史缩到它之下，`del` 成空操作 = 假回滚），
        改为回到**最近一次压缩点**。这与日志投影一致：压缩事件自带保留尾部，`turn_rollback` 只滤掉
        本回合在压缩点之后提交的消息。压缩本身不撤销（spec §九 偏离 10）。
        """
        mark = self._rollback_mark
        length, saved_tracker = mark if mark is not None else snapshot
        if mark is not None:
            self.channel.show("notice", {
                "level": "warn", "code": "rollback_to_compaction",
                "text": (
                    "本回合压缩过上下文：只回滚到压缩点，压缩本身保留（较早的对话已是摘要）；"
                    "压缩点之前本轮已提交的内容（含本轮的提问）仍在上下文里。"
                ),
            })
        del messages[length:]
        # §2.3 第 3 条 / 🔵-1 / 🟡-6：**只有**显示锁存不回退（`memory_warn_printed`，
        # 免得终端重复打印同一条告警）；告警消息本身随回滚出历史，下一轮重新注入。
        for name in (
            "injected_paths", "active_step_key", "resident_prompt", "active_scope",
            "memory_warn_injected",
            "script_sync",
            "active_model",
        ):
            value = getattr(saved_tracker, name)
            if isinstance(value, set):
                setattr(tracker, name, set(value))
            elif isinstance(value, dict):
                setattr(tracker, name, copy.deepcopy(value))
            else:
                setattr(tracker, name, value)
        self._record({"k": "turn_rollback"})

    # ---- 装配（原 cli.py:887-976 整段搬入，逻辑不改） ----

    def _assemble(
        self,
        messages: list[dict[str, Any]],
        tracker: Any,
        status: Any,
        scope: str,
        line: str,
        *,
        root: Path | None,
        annotations: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        from pipeline.agent.assembly import (
            assemble_resident_prompt,
            load_injected_doc,
            render_step_injection,
            resolve_step_docs,
            step_key_of,
            trusted_texts_of_docs,
            trusted_texts_of_resident,
        )
        from pipeline.agent.compact import STATUS_CARD_KEY
        from pipeline.agent.llm import last_llm_config_error, local_directive_message
        from pipeline.agent.status_card import build_idea_card

        if tracker.active_scope != scope or not tracker.resident_prompt:
            resident = assemble_resident_prompt(scope, root=root, extra_prompt=self.extra_prompt)
            tracker.resident_prompt = resident.content
            tracker.active_scope = scope
            # 可信集 (a) 常驻层：三份文件各自的原文，**不取** resident_prompt（它含 extra_prompt）
            tracker.trust(trusted_texts_of_resident(resident, root))
            if messages:
                messages[0] = {
                    "role": "system",
                    "content": tracker.get_initial_system_prompt(),
                }

        step_key = step_key_of(status.current_step if status else None)
        step_docs = [
            doc
            for doc in (
                load_injected_doc(p.as_posix(), root=root)
                for p in resolve_step_docs(scope, step_key, root=root, ep_dir=self.host.ep_dir)
            )
            if doc is not None
        ]
        status_card = (
            build_idea_card()
            if self.host.ep_dir is None
            else self._status_card(scope, status)
        )

        if not messages:
            self._commit(
                {"role": "system", "content": tracker.get_initial_system_prompt()},
                "injection",
            )
            if step_docs:
                injection = render_step_injection(
                    step_docs, step_name=status.current_step if status else None
                )
                self._commit({"role": "user", "content": injection}, "injection", docs=_doc_shas(step_docs))
                tracker.injected_paths.update(d.rel_path for d in step_docs)
                tracker.trust(trusted_texts_of_docs(step_docs, root))  # 可信集 (a) 工序层
            tracker.active_step_key = step_key
        else:
            # 工序切换或同工序条件文档新解锁（如 03.5 批准后解锁 04-clips、01 写完类型后解锁对应题材）均按已注入集去重追加；
            # 稳态回合 new_docs 为空，零追加、保持 KV Cache 前缀稳定
            new_docs = [d for d in step_docs if d.rel_path not in tracker.injected_paths]
            if new_docs:
                injection = render_step_injection(
                    new_docs, step_name=status.current_step if status else None
                )
                self._commit({"role": "user", "content": injection}, "injection", docs=_doc_shas(new_docs))
                tracker.injected_paths.update(d.rel_path for d in new_docs)
                tracker.trust(trusted_texts_of_docs(new_docs, root))  # 可信集 (a) 工序层
            if step_key != tracker.active_step_key:
                tracker.active_step_key = step_key

        self._inject_memory(messages, tracker, scope, root=root)
        self._reinject_changed(messages, tracker, scope, status, root=root)
        self._inject_project(tracker, root=root)
        if status_card and status_card.strip():
            # 若最近一张状态卡与本轮完全逐字相同，不再重复追加（保持前缀稳定以命中 Implicit KV Cache，
            # 实测 02-长夜盲行连续 70+ 轮处于同一工序时状态卡字节级不变）。
            last_card_text: str | None = None
            for existing in reversed(messages):
                if isinstance(existing, dict) and existing.get(STATUS_CARD_KEY):
                    last_card_text = str(existing.get("content") or "")
                    break
            if last_card_text != status_card:
                self._commit(
                    {"role": "user", "content": status_card, STATUS_CARD_KEY: True},
                    "injection",
                )

        eff_cfg = self.host.effective_llm_config(root)
        if eff_cfg is None:
            return local_directive_message(scope, last_llm_config_error() or "缺少 config/agent.json 或环境变量密钥")
        # P1-5：仅在确定进入正常回合（非 degraded）后才同步外部改稿与模型交接边界，避免降级时落盘孤立注入
        self._sync_active_script(messages, tracker)
        current_model = eff_cfg.model_for(llm_module.purpose_for_scope(scope))
        self._turn_model = current_model or None
        self._sync_model_handoff(messages, tracker, current_model)
        if annotations:
            from pipeline.agent import vision

            user_msg: dict[str, Any] = {
                "role": "user",
                "content": vision.format_annotations_text(annotations, line),
                vision.ANNOTATIONS_KEY: vision.make_annotations_meta(annotations, line),
            }
            self._commit(user_msg, "user")
        else:
            self._commit({"role": "user", "content": line}, "user")
        return None

    def _sync_model_handoff(
        self, messages: list[dict[str, Any]], tracker: Any, current_model: str | None
    ) -> None:
        """D106：会话中途切换模型且历史已有助手回复时，注入交接边界阻止新模型把旧模型未核实说法当自己核实过的事实沿用。"""
        if not current_model:
            return
        prev_model = getattr(tracker, "active_model", None)
        if not prev_model and isinstance(self.host.resume_state, dict):
            prev_model = self.host.resume_state.get("last_model")
        from pipeline.agent.compact import MARK_SUMMARY, MODEL_HANDOFF_KEY, is_marked

        has_prior_assistant = any(
            isinstance(m, dict)
            and (m.get("role") == "assistant" or is_marked(m, MARK_SUMMARY))
            for m in messages
        )
        if prev_model and prev_model != current_model and has_prior_assistant:

            handoff_text = (
                f"[模型切换交接] 此前的助手回复由 {prev_model} 生成，现在起切换为 {current_model}。"
                "前任模型未落盘至磁盘产物（facts.jsonl、02-script.md、番剧笔记、fetch-log）的事实、引语或数据说法"
                "不得直接当作已核实事实沿用；涉及核查或引用前须重新调用工具或核对磁盘产物。"
            )
            self._commit(
                {"role": "user", "content": handoff_text, MODEL_HANDOFF_KEY: True},
                "injection",
            )
            self.channel.show(
                "notice",
                {
                    "level": "info",
                    "code": "model_handoff",
                    "text": f"模型已由 {prev_model} 切换为 {current_model}（已注入交接边界；严谨事实核查建议另开新会话）。",
                },
            )
        tracker.active_model = current_model

    def _status_card(self, scope: str, status: Any) -> str:
        from pipeline.agent.status_card import build_project_card, build_status_card

        if self.host.session_kind == "project" and self.host.project_dir is not None:
            return build_project_card(self.host.project_dir)
        return build_status_card(
            self.host.ep_dir, status, scope=scope,
            project_dir=self.host.project_dir if self.host.session_kind == "volume" else None,
        )

    def _inject_memory(
        self, messages: list[dict[str, Any]], tracker: Any, scope: str, *, root: Path | None
    ) -> None:
        from pipeline.agent.assembly import resolve_memory_injection
        from pipeline.agent.memory import MEMORY_REL_PATH

        if MEMORY_REL_PATH in tracker.injected_paths:
            return
        resolved = resolve_memory_injection(scope, root=root)
        if resolved is None:
            return
        doc, is_warning = resolved
        if not is_warning:
            # 告警正文不记 sha：记了会让恢复后把真正的记忆当成「已注入」而不再注入（N56）
            self._commit({"role": "user", "content": doc.content}, "memory", docs=_doc_shas([doc]))
            tracker.injected_paths.add(doc.rel_path)
        elif not tracker.memory_warn_injected:
            self._commit({"role": "user", "content": doc.content}, "memory")
            tracker.memory_warn_injected = True
            if not tracker.memory_warn_printed:
                self.channel.show("stderr", {"text": f"[WARN] {doc.content}"})
                tracker.memory_warn_printed = True

    def _inject_project(self, tracker: Any, *, root: Path | None) -> None:
        """D81 §4.6：卷 / 企划会话注入「企划文件」与「企划记忆」各一条，每轮比 sha、变了再注「（已更新）」。

        企划记忆不看 `memory.scopes`（人裁决 Q6）：卷 / 企划会话一律注入。注入文本过 scrub_restricted。
        """
        if self.host.session_kind not in ("volume", "project") or self.host.project_dir is None:
            return
        for path, text, warning in project_injections(self.host.project_dir, root):
            sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if tracker.project_injected.get(path) == sha:
                continue
            updated = path in tracker.project_injected
            content = text.replace("]", "]（已更新）", 1) if updated else text
            self._commit({"role": "user", "content": content}, "injection",
                         docs=[{"path": path, "sha256": sha}])
            tracker.project_injected[path] = sha
            tracker.project_texts[path] = content
            if warning == "unconfirmed" and not tracker.project_memory_notice_sent:
                tracker.project_memory_notice_sent = True
                self.channel.show("notice", {
                    "level": "warn", "code": "project_memory_unconfirmed",
                    "text": "企划记忆 00-memory.md 有 ava 之外的改动，本会话未注入；请人运行 /memory --project ack 看 diff 后对账。",
                })

    def _reinject_changed(
        self, messages: list[dict[str, Any]], tracker: Any, scope: str, status: Any, *, root: Path | None
    ) -> None:
        """恢复后的第一轮：已注入文档的当前 sha 变了就追加新正文（§2.7 第 3 条）。"""
        if not self._injected_docs:
            return
        import hashlib

        from pipeline.agent.assembly import (
            load_injected_doc,
            resolve_memory_injection,
            resolve_step_docs,
            step_key_of,
            trusted_texts_of_docs,
        )

        # (文档, 能否进出网可信集)：只有 resolve_step_docs 的候选可以；记忆永不可信（Spec 16 §5.2.3）
        candidates: list[tuple[Any, bool]] = []
        step_key = step_key_of(status.current_step if status else None)
        for path in resolve_step_docs(scope, step_key, root=root, ep_dir=self.host.ep_dir):
            doc = load_injected_doc(path.as_posix(), root=root)
            if doc is not None:
                candidates.append((doc, True))
        memory_doc = resolve_memory_injection(scope, root=root)
        if memory_doc is not None and not memory_doc[1]:  # 记忆此刻只剩告警：不当作「已修订」重注入
            candidates.append((memory_doc[0], False))
        for doc, trustable in candidates:
            recorded = self._injected_docs.get(doc.rel_path)
            if not recorded:
                continue
            current = hashlib.sha256(doc.content.encode("utf-8")).hexdigest()
            if current == recorded:
                continue
            self._commit(
                {
                    "role": "user",
                    "content": f"[系统提示更新] 规程已修订：{doc.rel_path}\n\n{doc.content}",
                },
                "injection",
                docs=[{"path": doc.rel_path, "sha256": current}],
            )
            tracker.injected_paths.add(doc.rel_path)
            if trustable:
                tracker.trust(trusted_texts_of_docs([doc], root))  # 可信集 (a) 修订重注入
        self._injected_docs = {}

    def _stale_script_paths(self) -> frozenset[str]:
        """D172：当前因大幅外部修改或累计漂移超限而需标脏的规范稿件路径集合。"""
        tracker = self._tracker
        if tracker is None:
            return frozenset()
        state = getattr(tracker, "script_sync", None) or {}
        if state.get("stale") and isinstance(state.get("path"), str) and state["path"]:
            return frozenset({state["path"]})
        return frozenset()

    def _has_full_script_read(self, messages: list[dict[str, Any]], target_str: str) -> bool:
        """检查消息序列中是否仍留存对 `target_str` 的成功全量 `read_artifact` 读本。"""
        from pipeline.agent import aging

        meta_by_idx = aging.tool_calls_meta_by_tool_index(messages)
        for i in range(len(messages) - 1, -1, -1):
            msg = messages[i]
            if not (isinstance(msg, dict) and msg.get("role") == "tool" and isinstance(msg.get("content"), str)):
                continue
            tool_name, call_args = meta_by_idx.get(i, ("", {}))
            if tool_name == "read_artifact" and aging.read_artifact_full_path(msg["content"], call_args) == target_str:
                return True
        return False

    def _resume_sync_pair(self) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """D172（R2-P0-1）：统一从 host.resume_state 取恢复态稿件同步快照与元数据。

        桌面端 protocol.py 在启动阶段即设置 host.sid，导致 _open_session 提前返回且每轮新建 AgentSession，
        因此不依赖实例属性缓存，直接按只读深拷贝读取 host.resume_state（首轮回滚时天然保留基准）。
        """
        resume = self.host.resume_state
        if not isinstance(resume, dict):
            return None, None
        raw_sync = resume.get("script_sync")
        raw_meta = resume.get("script_sync_meta")
        sync = copy.deepcopy(raw_sync) if isinstance(raw_sync, dict) and raw_sync.get("path") else None
        meta = dict(raw_meta) if isinstance(raw_meta, dict) and raw_meta.get("path") else None
        return sync, meta

    def _compact_script_sync_source(
        self, messages: list[dict[str, Any]], tracker: Any, ep_dir: Path | None
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """D172（R2-P1-1）：压缩时统一取回活跃稿件同步状态（含 --continue 后未发新消息直接 /compact）。"""
        existing = getattr(tracker, "script_sync", None)
        if isinstance(existing, dict) and existing.get("path"):
            return copy.deepcopy(existing), None
        rs_sync, rs_meta = self._resume_sync_pair()
        if rs_sync is not None:
            return rs_sync, None
        seeded = self._seed_script_sync_from_history(messages, ep_dir)
        if rs_meta is not None:
            if (
                seeded is not None
                and seeded.get("path") == rs_meta["path"]
                and seeded.get("last_sync_sha") == rs_meta["last_sync_sha"]
            ):
                seeded["stale"] = bool(rs_meta.get("stale"))
                return seeded, None
            return {}, dict(rs_meta)
        if seeded is not None:
            return seeded, None
        return {}, None

    def _seed_script_sync_from_history(
        self, messages: list[dict[str, Any]], ep_dir: Path | None
    ) -> dict[str, Any] | None:
        """无持久化快照时的兜底还原（P0-2）：按时间正序回放主稿件（定稿与草稿）的读/写与同步记录。"""
        return _replay_script_sync_messages(messages, ep_dir)

    def _sync_active_script(self, messages: list[dict[str, Any]], tracker: Any) -> None:
        """D172：检测当期活跃主稿件是否被人类在编辑器中修改，并在本轮 user 前同步增量原文或标脏重读。"""
        import hashlib

        from pipeline.agent.artifact_slice import (
            SCRIPT_SYNC_MAX_DRIFT_SEGMENTS,
            count_script_drift,
            diff_script_for_sync,
        )
        from pipeline.agent.compact import FILE_SYNC_KEY
        from pipeline.agent.tools import (
            MAX_SLICE_SOURCE_BYTES,
            active_script_path,
            read_bounded_bytes,
            scrub_restricted,
        )

        target = active_script_path(self._ep_dir)
        if target is None:
            return
        try:
            blob = read_bounded_bytes(target, MAX_SLICE_SOURCE_BYTES)
        except OSError:
            return
        if blob is None:
            return
        disk_text = blob.decode("utf-8", errors="replace")
        disk_sha = hashlib.sha256(disk_text.encode("utf-8")).hexdigest()
        target_str = str(target)
        filename = target.name

        state: dict[str, Any] = getattr(tracker, "script_sync", None) or {}
        if not state:
            rs_sync, rmeta = self._resume_sync_pair()
            if rs_sync is not None:
                tracker.script_sync = rs_sync
                state = tracker.script_sync
            else:
                seeded = self._seed_script_sync_from_history(messages, self._ep_dir)
                if isinstance(rmeta, dict) and rmeta.get("path"):
                    if seeded is not None and seeded.get("path") == rmeta["path"] and seeded.get("last_sync_sha") == rmeta["last_sync_sha"]:
                        seeded["stale"] = bool(rmeta.get("stale"))
                        tracker.script_sync = seeded
                        state = tracker.script_sync
                    elif rmeta["path"] == target_str and rmeta["last_sync_sha"] == disk_sha:
                        # 缓存文件丢失但 sha 一致：离线零改动，直接用当前磁盘版无声重建基准（零误报）
                        tracker.script_sync = {
                            "path": target_str,
                            "filename": filename,
                            "last_sync_sha": disk_sha,
                            "last_sync_text": disk_text,
                            "full_read_sha": str(rmeta.get("full_read_sha") or ""),
                            "full_read_text": (
                                seeded["full_read_text"]
                                if seeded and seeded.get("full_read_sha") == rmeta.get("full_read_sha")
                                else ""
                            ),
                            "stale": bool(rmeta.get("stale")),
                        }
                        return
                    else:
                        # 缓存文件丢失且磁盘离线变更：无旧原文可算增量，发摘要提示并标脏旧全文
                        stale_flag = bool(rmeta.get("full_read_sha")) and rmeta["path"] == target_str
                        notice = (
                            f"[工作文件更新] 会话恢复期间，{filename} 已有变动。"
                            f'此前对话中的旧版已过期，引用或核对稿件原文前请先调用 read_artifact(path="{filename}", segments="...") 读取最新内容。'
                        )
                        self._commit(
                            {"role": "user", "content": scrub_restricted(notice), FILE_SYNC_KEY: True},
                            "injection",
                        )
                        tracker.script_sync = {
                            "path": target_str,
                            "filename": filename,
                            "last_sync_sha": disk_sha,
                            "last_sync_text": disk_text,
                            "full_read_sha": str(rmeta.get("full_read_sha") or "") if rmeta["path"] == target_str else "",
                            "full_read_text": "",
                            "stale": stale_flag,
                        }
                        return
                elif seeded is not None:
                    tracker.script_sync = seeded
                    state = tracker.script_sync
                else:
                    return

        if state.get("path") != target_str:
            old_filename = str(state.get("filename") or Path(str(state.get("path") or "")).name)
            old_text = str(state.get("last_sync_text") or "")
            if disk_sha == state.get("last_sync_sha"):
                notice = (
                    f"[工作文件更新] 人类已由 {old_filename} 切换为 {filename}（内容暂一致），"
                    f"后续核对与修改请以 {filename} 为准。"
                )
                self._commit(
                    {"role": "user", "content": scrub_restricted(notice), FILE_SYNC_KEY: True},
                    "injection",
                )
            else:
                diff = diff_script_for_sync(old_text, disk_text, filename=filename)
                if diff is not None:
                    self._commit(
                        {"role": "user", "content": scrub_restricted(diff.message), FILE_SYNC_KEY: True},
                        "injection",
                    )
            tracker.script_sync = {
                "path": target_str,
                "filename": filename,
                "last_sync_sha": disk_sha,
                "last_sync_text": disk_text,
                "full_read_sha": "",
                "full_read_text": "",
                "stale": False,
            }
            return

        if disk_sha == state.get("last_sync_sha"):
            return

        full_read_text = str(state.get("full_read_text") or "")
        cum_changed: list[str] | None = None
        cum_stale = bool(state.get("stale"))
        if full_read_text:
            cum_changed, _ = count_script_drift(full_read_text, disk_text)
            if len(cum_changed) > SCRIPT_SYNC_MAX_DRIFT_SEGMENTS:
                cum_stale = True

        diff = diff_script_for_sync(
            str(state.get("last_sync_text") or ""),
            disk_text,
            filename=filename,
            cumulative_changed=cum_changed,
            stale_full_read=cum_stale,
        )
        if diff is not None:
            self._commit(
                {"role": "user", "content": scrub_restricted(diff.message), FILE_SYNC_KEY: True},
                "injection",
            )
            if cum_stale or diff.mode == "summary":
                state["stale"] = True
        state["last_sync_sha"] = disk_sha
        state["last_sync_text"] = disk_text

    def _on_tool_committed(
        self, name: str, args: dict[str, Any], outcome: dict[str, Any]
    ) -> None:
        """D172 + 云端会话授权同步：主线程落史后更新云端槽位授权与主稿件基准。"""
        import hashlib

        if name == "run_pipeline":
            res = outcome.get("result") if isinstance(outcome, dict) else None
            if isinstance(res, dict):
                argv_done = [str(a) for a in (res.get("argv") or [])]
                raw_rest_done = argv_done[argv_done.index("-m") + 2:] if "-m" in argv_done else []
                eff_root = self._root or self.host.root
                scope_info = _cloud_scope_from_argv(argv_done, root=eff_root)
                if scope_info is not None:
                    sub_done, eff_prov, norm_slot, _, _, _ = scope_info
                    rc_done = res.get("returncode")
                    cmd_ok = outcome.get("ok") is True and res.get("ok") is True and rc_done == 0
                    if sub_done == "up":
                        if cmd_ok and norm_slot != "auto" and not _has_help_flag(raw_rest_done):
                            self.host.cloud_session_authorized.add((eff_prov, norm_slot))
                        elif not cmd_ok:
                            # 开机未成功（或重建失败）立即撤销本次槽位授权，不留失效授权
                            self.host.cloud_session_authorized.discard((eff_prov, norm_slot))
                    elif sub_done == "down" and cmd_ok:
                        self.host.cloud_session_authorized.discard((eff_prov, norm_slot))
            return

        if not outcome.get("ok") or self._tracker is None or self._ep_dir is None:
            return
        if name not in ("read_artifact", "write_episode_file"):
            return

        from pipeline.agent.artifact_slice import (
            SCRIPT_SYNC_MAX_DRIFT_SEGMENTS,
            count_script_drift,
        )
        from pipeline.agent.tools import (
            MAX_SLICE_SOURCE_BYTES,
            active_script_path,
            read_bounded_bytes,
        )

        target = active_script_path(self._ep_dir)
        if target is None:
            return
        target_str = str(target)
        filename = target.name

        if name == "read_artifact":
            res = outcome.get("result")
            if not isinstance(res, dict) or res.get("path") != target_str:
                return
            if not res.get("sliced") and not res.get("truncated") and not res.get("spilled"):
                text = res.get("text")
                if not isinstance(text, str):
                    return
                sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                self._tracker.script_sync = {
                    "path": target_str,
                    "filename": filename,
                    "last_sync_sha": sha,
                    "last_sync_text": text,
                    "full_read_sha": sha,
                    "full_read_text": text,
                    "stale": False,
                }
                return
            # 首次直接切片读当期主稿件时建立同步基准，便于后续检测人类外部编辑
            if (self._tracker.script_sync or {}).get("path") != target_str:
                try:
                    blob = read_bounded_bytes(target, MAX_SLICE_SOURCE_BYTES)
                except OSError:
                    blob = None
                if blob is not None:
                    disk_text = blob.decode("utf-8", errors="replace")
                    disk_sha = hashlib.sha256(disk_text.encode("utf-8")).hexdigest()
                    self._tracker.script_sync = {
                        "path": target_str,
                        "filename": filename,
                        "last_sync_sha": disk_sha,
                        "last_sync_text": disk_text,
                        "full_read_sha": "",
                        "full_read_text": "",
                        "stale": False,
                    }
            return

        # write_episode_file（P0-3）：更新 last_sync 防止误报人工编辑；
        # 绝不清零 stale 或覆盖 full_read_text（整篇覆写不复活早先的 read_artifact 旧本；edits 漂移超限同样标脏）。
        written_name = Path(str(args.get("filename", ""))).name
        if written_name != filename:
            return
        try:
            blob = read_bounded_bytes(target, MAX_SLICE_SOURCE_BYTES)
        except OSError:
            return
        if blob is None:
            return
        disk_text = blob.decode("utf-8", errors="replace")
        disk_sha = hashlib.sha256(disk_text.encode("utf-8")).hexdigest()
        state = self._tracker.script_sync
        if not state or state.get("path") != target_str:
            self._tracker.script_sync = {
                "path": target_str,
                "filename": filename,
                "last_sync_sha": disk_sha,
                "last_sync_text": disk_text,
                "full_read_sha": "",
                "full_read_text": "",
                "stale": False,
            }
            return
        state["last_sync_sha"] = disk_sha
        state["last_sync_text"] = disk_text
        if args.get("content") is not None:
            if state.get("full_read_sha") and disk_sha != state["full_read_sha"]:
                state["stale"] = True
        elif state.get("full_read_text"):
            cum_changed, _ = count_script_drift(str(state["full_read_text"]), disk_text)
            if len(cum_changed) > SCRIPT_SYNC_MAX_DRIFT_SEGMENTS:
                state["stale"] = True

    # ---- 上下文压缩（D62） ----

    def compact(
        self,
        messages: list[dict[str, Any]],
        *,
        tracker: Any,
        root: Path | None = None,
        scope: str | None = None,
        trigger: str = "manual",
        status_card: str | None = None,
        reinject_card: str | None = None,
        reading: Any = None,
    ) -> dict[str, Any]:
        """把 `messages[1:cut]` 换成一条摘要（spec §4.2–4.8）。手动 `/compact` 与自动触发共用。

        失败一律历史不动、如实返回原因；摘要器失败 / 膨胀 / 配置坏 → 本会话禁用自动压缩。
        成功时**先写盘再原地改写**（与 `_commit` 同一纪律），并清掉被压掉的已注入文档登记，
        让下一轮装配器重注当前工序的规程（压缩发现 #1，spec §九）。
        中断：手动时吞掉并报「历史未改动」；自动（回合内）时照抛，交给工具循环的落点表。
        """
        import hashlib

        from pipeline.agent import compact as cp

        manual = trigger == "manual"

        def fail(reason: str, text: str, *, disable: bool = False) -> dict[str, Any]:
            if disable:
                self.auto_compact_disabled = True
            return {"ok": False, "reason": reason, "text": text}

        if not self.persist or messages is not self.host.main_messages:
            return fail("not_main", "只有主会话可以压缩（子会话短且单次，不压）")
        if len(messages) < 2:
            return fail("nothing", "没有可压缩的内容：会话还没有对话")
        self.host.ensure_lease()
        effective_scope = scope or self._scope
        cfg = self.host.effective_llm_config(root)   # D91：摘要器与本会话用同一个模型
        if cfg is None:
            return fail("no_llm", "LLM 不可用（缺配置或密钥），无法生成摘要")
        try:
            ccfg = cp.load_compact_config(root)
        except cp.CompactConfigError as exc:
            return fail("bad_config", f"config/agent/compact.json 不合法：{exc}", disable=True)
        purpose = llm_module.purpose_for_scope(effective_scope)
        model = cfg.model_for(purpose)
        budget = ccfg.tail_budget_tokens(model)
        if budget is None:
            return fail(
                "no_window",
                f"窗口表里没有当前模型 {model}：先在 config/agent/compact.json 登记它的窗口（不猜）",
            )
        if not cp.is_closed(messages):
            return fail("open_calls", "历史里有还没配上结果的工具调用，现在压缩会切坏配对")
        # D65（红队 F2，人拍板 2026-10-10）：压缩三处口径全按老化后（= 实际发送口径）——
        # 投影保序保长，切口下标回原列表取 tail / 写史；落盘与出网断言对象不变。
        # 手动 /compact 在单回合海量抓取后也会执行（无下一条真 user 划界）：先用 `exempt_last_turn=True`
        # 按实际发送体积划切口（防止 8 批×150k 先全老化被误判成 `nothing`，也防 >10 批把百万字原文放进 tail），
        # 再对切出的待压区间 `region` 无条件按 `exempt_last_turn=False` 老化送摘要器。
        from pipeline.agent import aging
        from pipeline.agent.tools import active_script_path

        win = ccfg.window_for(model)
        max_pinned = aging.pinned_budget_chars(win.reliable if win is not None else None)
        ep_for_pin = getattr(self, "_ep_dir", None) or self.host.ep_dir
        active_sp = active_script_path(ep_for_pin)
        pin_paths = frozenset({str(active_sp)}) if active_sp is not None else frozenset()
        sync_state, fallback_sync_meta = self._compact_script_sync_source(messages, tracker, ep_for_pin)
        stale_source = sync_state or fallback_sync_meta or {}
        stale_paths = (
            frozenset({str(stale_source["path"])})
            if stale_source.get("stale") and stale_source.get("path")
            else frozenset()
        )

        aged = aging.age_tool_results(
            messages,
            exempt_last_turn=True,
            pin_latest_paths=pin_paths,
            stale_paths=stale_paths,
            max_pinned_chars=max_pinned,
        )
        cut = cp.choose_cut(aged, token_budget=budget, max_messages=ccfg.tail_max_messages)
        raw_region = aged[1:cut] if cut > 1 else []
        sent_region = [m for m in raw_region if not cp.is_status_card(m)]
        unaged_region = [m for m in (messages[1:cut] if cut > 1 else []) if not cp.is_status_card(m)]
        if not sent_region or not cp.strip_marked(sent_region):
            return fail("nothing", "没有可压缩的内容：较早的历史已经全在保留的近期原文里")
        # P1-2：摘要器吃全老化后的 summary_region（不吃 27KB 全文）；膨胀尺用实际发送口径 sent_region
        summary_region = aging.age_tool_results(sent_region, exempt_last_turn=False)

        # 读数连同口径一起传进来（审查 #5）：自动触发的读数可能是估算，不许记成实测
        before = reading if reading is not None else cp.context_reading(None, aged)
        card = cp.card_message(reinject_card) if reinject_card else None
        tail = cp.kept_tail(messages, cut)
        if not manual:
            # 自动压缩后回合还要接着发请求：先用本回合的可信集把「压缩后会留下的原文」过一遍出网断言，
            # 过不了就不压——否则压缩后撞断言只能回到压缩点，脏串仍在尾部里，一轮轮卡死（审查 #2）。
            # 摘要不用查：它是输出侧脱敏后的文本。查在调摘要器之前，省一次注定白费的长调用
            from pipeline.agent.tools import assert_egress_boundary

            kept_wire = llm_module.wire_messages([messages[0], *([card] if card else []), *tail], purpose)
            try:
                assert_egress_boundary(cfg.endpoint, {"messages": kept_wire}, trusted_texts=self._egress_trusted)
            except PermissionError as exc:
                return fail("egress", f"压缩后留下的原文过不了出网断言（{exc}），不压")
        facts_dir = self.host.project_dir if self.host.session_kind == "project" else ep_for_pin
        facts_anchor = cp.facts_disk_anchor(facts_dir)
        # D106（P0-2 修复）：传从未老化 messages[1:cut] 切出的 unaged_region（与 sent_region / summary_region 等长），
        # 防止早于末轮且 >4KB 的失败工具或未核实 fact_add 在 render_transcript 中被误标为「成功 1 次，原文已老化」
        request, input_hits = cp.build_summary_request(
            summary_region,
            status_card=status_card,
            raw_region=unaged_region,
            facts_anchor=facts_anchor,
        )
        if self.channel is not None:
            self.channel.show(
                "activity",
                {
                    "turn_id": self._turn_id,
                    "phase": "compacting",
                    "step": self._current_step,
                    "since_ms": int(time.time() * 1000),
                    "reason": "manual" if manual else "auto",
                },
            )
        try:
            reply = llm_module.chat_complete(
                request, None, config=cfg, root=root, timeout=cp.COMPACT_TIMEOUT_S,
                scope=effective_scope, purpose=purpose,
            )
        except KeyboardInterrupt:
            if not manual:
                raise
            return fail("interrupted", "压缩被中断，历史未改动")
        except (llm_module.LLMError, PermissionError) as exc:
            return fail("error", f"摘要器调用失败，历史未改动：{exc}", disable=True)
        text = str(reply.get("content") or "").strip()
        if reply.get("degraded") or not text:
            return fail("empty", "摘要器没有返回可用摘要，历史未改动", disable=True)
        if cp.is_bloated(text, sent_region):
            return fail(
                "bloated",
                f"按实际发送口径（大体积工具结果已老化占位），摘要省不出更多"
                f"（≥ 发送口径原文的 {cp.BLOAT_RATIO:.0%}），历史未改动",
                disable=True,
            )

        summary_body = cp.annotate_redactions(text, input_hits)
        if facts_anchor and facts_anchor not in summary_body:
            summary_body = summary_body.rstrip() + "\n\n" + facts_anchor
        summary = cp.summary_message(summary_body)
        after = cp.compacted_history(messages, cut, summary, card)
        aged_after = aging.age_tool_results(
            after,
            exempt_last_turn=True,
            pin_latest_paths=pin_paths,
            stale_paths=stale_paths,
            max_pinned_chars=max_pinned,
        )
        chars_before = sum(cp.message_chars(m) for m in aged)
        chars_after = sum(cp.message_chars(m) for m in aged_after)
        if before.source == "usage" and before.tokens is not None and chars_before:
            # 同一把尺：压缩前是服务商实测，压缩后按字数比例折算，不拿实测去比估算
            tokens_after, after_source = round(before.tokens * chars_after / chars_before), "scaled"
        else:
            tokens_after, after_source = cp.estimate_tokens(aged_after), "estimate"
        kept_docs = self._kept_injected(tracker, tail, effective_scope, root)
        # D81：企划注入的正文没留在尾部 → 下一轮重注（与规程同一判据）
        kept_project = cp.kept_doc_paths(tracker.project_texts, tail)
        post_sync = copy.deepcopy(sync_state) if sync_state else {}
        if post_sync:
            if active_sp is not None and post_sync.get("path") == str(active_sp):
                if not self._has_full_script_read(tail, str(active_sp)):
                    post_sync["full_read_sha"] = ""
                    post_sync["full_read_text"] = ""
                    post_sync["stale"] = False
            post_sync_meta = _script_sync_meta(post_sync)
        elif fallback_sync_meta is not None:
            post_sync_meta = dict(fallback_sync_meta)
            if active_sp is not None and post_sync_meta.get("path") == str(active_sp):
                if not self._has_full_script_read(tail, str(active_sp)):
                    post_sync_meta["full_read_sha"] = ""
                    post_sync_meta["stale"] = False
        else:
            post_sync_meta = None
        info = {
            "ok": True,
            "trigger": trigger,
            "compacted": len(sent_region),
            "kept": len(tail),
            "tokens_before": before.tokens,
            "tokens_before_source": before.source,
            "tokens_after": tokens_after,
            "tokens_after_source": after_source,
        }
        record: dict[str, Any] = {
            "k": "compaction",
            **{k: v for k, v in info.items() if k != "ok"},
            "summary": summary,
            "card": card,
            "tail": tail,
            # 压缩后仍在上下文里的已注入文档：--continue 据此重置「已注入」登记（审查 #1）
            "docs_kept": sorted(kept_docs | kept_project),
            "summary_sha256": hashlib.sha256(summary["content"].encode("utf-8")).hexdigest(),
            # 手动压缩不属于任何回合：给自己的 id，免得挂在上一回合名下、跟着它的回滚记录走
            "turn_id": f"compact-{secrets.token_hex(4)}" if manual or not self._turn_id else self._turn_id,
        }
        if post_sync_meta is not None:
            record["script_sync_meta"] = post_sync_meta
        try:
            # 写盘、原地改写、登记与记账必须一起成立（审查 #3）。`defer()` 只在 yield 处接住异常，
            # 挡不住信号打断区内语句（见 _commit 注释）；所以这段在主线程上**屏蔽 SIGINT**，
            # 信号挂起到区段做完才浮出，再由 defer 接住、退出时抛出
            with self.interrupt.defer(), _sigint_blocked():
                self._open_session(effective_scope, tracker, root)  # 恢复后还没跑过回合：先写 segment_start
                self._record(record)
                cp.apply_compaction(messages, cut, summary, card)
                tracker.injected_paths = kept_docs
                tracker.project_injected = {k: v for k, v in tracker.project_injected.items() if k in kept_project}
                tracker.project_texts = {k: v for k, v in tracker.project_texts.items() if k in kept_project}
                tracker.active_step_key = None  # 下一轮装配按当前工序重注被压掉的规程
                # D172：同步更新压缩后的 script_sync 并持久化，确保 --continue 后不失明
                if post_sync:
                    tracker.script_sync = post_sync
                    if self.persist and not self._log_broken and ep_for_pin is not None and self.host.sid:
                        _persist_script_sync_snapshot(ep_for_pin, self.host.sid, post_sync)
                    if isinstance(self.host.resume_state, dict):
                        self.host.resume_state["script_sync"] = copy.deepcopy(post_sync)
                        self.host.resume_state["script_sync_meta"] = copy.deepcopy(post_sync_meta)
                elif post_sync_meta is not None and isinstance(self.host.resume_state, dict):
                    self.host.resume_state["script_sync"] = None
                    self.host.resume_state["script_sync_meta"] = copy.deepcopy(post_sync_meta)
                tracker.memory_warn_injected = False
                if not manual:
                    self._rollback_mark = (len(messages), copy.deepcopy(tracker))
                    first = self._turn_compaction or {"tokens_before": before.tokens}
                    self._turn_compaction = {**first, "tokens_after": tokens_after}
                self.channel.show("notice", {
                    "level": "info", "code": "compacted",
                    "text": (
                        f"上下文已压缩（{'手动' if manual else '自动'}）：{len(sent_region)} 条较早消息并成一条摘要，"
                        f"保留近期 {len(tail)} 条；约 {_k(before.tokens)} → 约 {_k(tokens_after)} token。"
                    ),
                })
        except KeyboardInterrupt:
            if not manual:
                raise
        return info

    def _kept_injected(self, tracker: Any, tail: list[dict[str, Any]], scope: str, root: Path | None) -> set[str]:
        """已注入文档里正文仍逐字留在保留尾部的那些；其余的压缩后要让装配器重注。"""
        from pipeline.agent import compact as cp
        from pipeline.agent.assembly import load_injected_doc, resolve_memory_injection
        from pipeline.agent.memory import MEMORY_REL_PATH

        contents: dict[str, str] = {}
        for path in tracker.injected_paths:
            if path == MEMORY_REL_PATH:
                resolved = resolve_memory_injection(scope, root=root)
                doc = resolved[0] if resolved is not None and not resolved[1] else None
            else:
                doc = load_injected_doc(path, root=root)
            if doc is not None:
                contents[path] = doc.content
        return cp.kept_doc_paths(contents, tail)

    def _auto_compact(self, convo: list[dict[str, Any]], tokens_hint: int | None) -> dict[str, Any] | None:
        """工具循环的自动触发点（PR3，spec §4.1 双触发）。返回 None = 没压；`{"ok": False, "abort": True}` = 中止回合交人。"""
        from pipeline.agent import compact as cp

        if not self.persist or self.auto_compact_disabled or convo is not self.host.main_messages:
            return None
        try:
            ccfg = cp.load_compact_config(self._root)
        except cp.CompactConfigError as exc:
            self.auto_compact_disabled = True
            self.channel.show("notice", {"level": "error", "code": "compact_config",
                                         "text": f"config/agent/compact.json 不合法，本会话不自动压缩：{exc}"})
            return None
        if not ccfg.auto_trigger:
            return None
        cfg = self.host.effective_llm_config(self._root)   # D91：触发判据按本会话实际模型的窗口
        if cfg is None:
            return None
        model = cfg.model_for(llm_module.purpose_for_scope(self._scope))
        decision = cp.decide_trigger(ccfg, model, tokens_hint, convo)
        if decision.reason in ("no_window", "no_reading"):
            if decision.reason not in self._compact_warned:
                self._compact_warned.add(decision.reason)
                why = (f"窗口表里没有当前模型 {model}" if decision.reason == "no_window"
                       else "服务商没给 token 读数、字数也估不出")
                self.channel.show("notice", {"level": "warn", "code": "compact_unavailable",
                                             "text": f"自动压缩不可用：{why}。上下文会一直涨，必要时手动 /compact。"})
            return None
        if not decision.fire:
            return None
        if self.host.ep_dir is None:
            from pipeline.agent.status_card import build_idea_card

            card = build_idea_card()
        else:
            from pipeline.status import inspect_episode

            card = self._status_card(self._scope, inspect_episode(self.host.ep_dir))
        result = self.compact(
            convo, tracker=self._tracker, root=self._root, scope=self._scope, trigger="auto",
            status_card=card, reinject_card=card, reading=decision.reading,
        )
        if result["ok"]:
            return result
        if result["reason"] == "egress":
            # 只跳过这一次（复核 B）：脏消息会随本回合撞断言后的整回合回滚出历史，没理由连带关掉自动压缩。
            # 同一回合只提示一次——预检在摘要器之前、代价小，循环每轮重试也不白花长调用
            if self._egress_skip_turn != self._turn_id:
                self._egress_skip_turn = self._turn_id
                self.channel.show("notice", {"level": "warn", "code": "compact_skipped",
                                             "text": f"已到压缩线，这次不压：{result['text']}。"})
            return None
        if result["reason"] in ("nothing", "no_window", "open_calls", "not_main", "no_llm"):
            # 不是摘要器失败：压不了就照常跑（撞窗口时服务商报错如实交人），本会话不再反复尝试
            self.auto_compact_disabled = True
            self.channel.show("notice", {"level": "warn", "code": "compact_skipped",
                                         "text": f"已到压缩线但压不了：{result['text']}。本会话不再自动压缩。"})
            return None
        self.channel.show("notice", {"level": "error", "code": "compact_failed",
                                     "text": f"自动压缩失败：{result['text']}。本回合停止，本会话不再自动压缩。"})
        return {"ok": False, "abort": True, "text": result["text"]}

    def _tool_context(self, scope: str, root: Path | None):
        from pipeline.agent.tools import ToolContext

        # 期目录一律取自**包装收到的参数**，从不取自 SessionHost（五轮自查 / MUT-60）
        # D81：会话类型与所属企划取自宿主绑定（树规则得出），不取模型参数
        return ToolContext(
            scope=scope, episode_dir=self._ep_dir, root=root,
            session_kind=self.host.session_kind, project_dir=self.host.project_dir,
            session_id=self.host.sid,
        )

    # ---- 控制面 ----

    def _control(
        self,
        *,
        turn_id: str,
        status: Any,
        root: Path | None,
        approve_cb: Callable[[str, dict], Any] | None,
    ) -> LoopControl:
        return LoopControl(
            interrupt=self.interrupt,
            commit=self._commit,
            review=lambda name, args: self._review(name, args, turn_id, status, root, approve_cb),
            post_execute=self._post_execute,
            on_trace=self._on_trace,
            on_exec_started=lambda call_id, name: self._record({
                "k": "tool_exec_started", "tool_call_id": call_id, "name": name, "turn_id": turn_id,
            }),
            critical_tools=CRITICAL_TOOLS,
            # D62：子会话（persist=False）不自动压缩（spec §4.8，审查 #15）
            compact=self._auto_compact if self.persist else None,
            # D79：排队消息只属于主会话（子会话没有人在对面打字）
            drain_steer=self.host.steer_source if self.persist else None,
            on_steer=self._on_steer,
            on_llm_retry=self._on_llm_retry,
            on_context_guard=self._on_context_guard,
            on_text_delta=self._on_text_delta,
            on_thinking_delta=self._on_thinking_delta,
            stale_paths=self._stale_script_paths,
            on_tool_committed=self._on_tool_committed,
            google_thoughts_disabled_models=self._google_thoughts_disabled_models,
            on_thoughts_degraded=self._on_thoughts_degraded,
            on_activity=self._on_activity,
        )

    def _on_activity(self, payload: dict[str, Any]) -> None:
        """统一运行态转发：同步当前 step、重试时丢弃未定型流式缓冲，并对重试错误做脱敏截断。"""
        step = payload.get("step")
        if isinstance(step, int) and not isinstance(step, bool) and step >= 0:
            self._current_step = step
        phase = str(payload.get("phase") or "")
        out = {"turn_id": self._turn_id, **payload}
        if phase in ("retrying", "wrapup"):
            self._discard_thinking_delta()
            self._discard_text_delta()
        if phase == "retrying":
            from pipeline.agent.tools import turn_error_text

            out["reason"] = turn_error_text(str(payload.get("reason") or ""), self._root)
        if self.channel is not None:
            self.channel.show("activity", out)

    def _on_thinking_delta(self, text: str) -> None:
        if not text:
            return
        now = time.monotonic()
        self._think_buf.append(text)
        self._think_buf_chars += len(text)
        if self._think_last_flush == 0.0 or self._think_buf_chars >= 48 or "\n" in text or (now - self._think_last_flush) >= 0.05:
            self._flush_thinking_delta(now)

    def _flush_thinking_delta(self, now: float | None = None) -> None:
        if not self._think_buf:
            return
        chunk = "".join(self._think_buf)
        self._think_buf.clear()
        self._think_buf_chars = 0
        self._think_last_flush = time.monotonic() if now is None else now
        if self.channel is not None:
            self.channel.show(
                "thinking_delta",
                {"turn_id": self._turn_id, "step": getattr(self, "_current_step", 0), "text": chunk},
            )

    def _discard_thinking_delta(self) -> None:
        self._think_buf.clear()
        self._think_buf_chars = 0
        self._think_last_flush = 0.0

    def _on_text_delta(self, text: str) -> None:
        if not text:
            return
        now = time.monotonic()
        if self._think_buf:
            self._flush_thinking_delta(now)
        self._stream_buf.append(text)
        self._stream_buf_chars += len(text)
        if self._stream_last_flush == 0.0 or self._stream_buf_chars >= 48 or "\n" in text or (now - self._stream_last_flush) >= 0.05:
            self._flush_text_delta(now)

    def _flush_text_delta(self, now: float | None = None) -> None:
        if not self._stream_buf:
            return
        chunk = "".join(self._stream_buf)
        self._stream_buf.clear()
        self._stream_buf_chars = 0
        self._stream_last_flush = time.monotonic() if now is None else now
        if self.channel is not None:
            self.channel.show(
                "assistant_delta",
                {"turn_id": self._turn_id, "step": getattr(self, "_current_step", 0), "text": chunk},
            )

    def _discard_text_delta(self) -> None:
        self._stream_buf.clear()
        self._stream_buf_chars = 0
        self._stream_last_flush = 0.0

    def _on_context_guard(self, text: str) -> None:
        """回合内防爆仓老化或超限重试生效时的前端提示。"""
        self._discard_thinking_delta()
        self._discard_text_delta()
        if self.channel is not None:
            self.channel.show("notice", {"level": "warn", "code": "context_guard", "text": text})

    def _on_thoughts_degraded(self, text: str) -> None:
        """Google 思维流运行期熔断降级重试时的一次性前端提示。"""
        self._discard_thinking_delta()
        self._discard_text_delta()
        if self.channel is not None:
            self.channel.show("notice", {"level": "warn", "code": "thoughts_degraded", "text": text})

    def _on_llm_retry(self, attempt: int, limit: int, delay: float, error: str) -> None:
        """D93：模型请求遇可重试错误、即将自动重发——上屏一行，人看得到「在重试」而不是干等。"""
        from pipeline.agent.tools import turn_error_text  # 延迟 import：与 turn_end 同口径（脱敏、截断）

        self._discard_thinking_delta()
        self._discard_text_delta()
        if self.channel is not None:
            self.channel.show("notice", {
                "level": "warn", "code": "llm_retry",
                "text": f"模型请求失败（{turn_error_text(error, self._root)}），{delay:g} 秒后自动重试"
                        f"（{attempt}/{limit}），点停止可放弃",
            })

    def _on_steer(self, ids: list[str], answered: str | None) -> None:
        """D79：排队消息已送达。被续上的答复先上屏，再报送达（协议下发 steer_delivered）。"""
        if answered:
            self.channel.show(
                "interim_answer",
                {"turn_id": self._turn_id, "step": getattr(self, "_current_step", 0), "text": answered},
            )
        if self.host.on_steer_delivered is not None:
            self.host.on_steer_delivered(ids)

    def _on_trace(self, payload: dict[str, Any]) -> None:
        """工具帧（§3.1 的 `tool`）：判定在这里做一次，terminal 忽略，协议通道转成帧。

        帧的键**恰为** §3.1 的 8 个（S9-R1）：原始 `args` 与工具结果 `content` 只是判定材料，
        不出进程（host 不解析工具内容；整份稿件也不该塞进帧里）。未在该阶段定义的键取中性值：
        start 的 ok/observation 为 null；end 的 summary 复用同一调用 start 时算出的值。
        M9 真实联调实测：此前只「添加」判定结果，start 缺 ok/observation、end 缺 summary，
        host 按 §3.2 整帧判 malformed 丢弃——界面上一条工具行都没有。
        唯一的条件键（D76）：`name == "bash"` 的两个阶段都多一个 `command`（完整命令原文，工具行「复制命令」用；
        摘要截在 80 字）。它是模型发出的参数、不是工具结果，TS 侧 `convFrames.CONDITIONAL` 同步登记。
        D80（R2 ①）：同一条件下再多一个 `description`（模型给的用途，剥控制字符，可为空串），工具行拿它当主文本。
        """
        name = str(payload.get("name", ""))
        index = int(payload.get("index", 0))
        is_start = payload.get("phase") == "start"
        if self._turn_secrets is None:
            from pipeline.agent.tools import secret_values as _get_secret_values

            self._turn_secrets = _get_secret_values(self._root or self.host.root)
        secrets = self._turn_secrets
        if is_start:
            args_dict = payload.get("args") if isinstance(payload.get("args"), dict) else {}
            summary = tool_summary(name, args_dict, root=self.host.root, secret_values=secrets)
            self._tool_summaries[index] = summary
            self._tool_args[index] = dict(args_dict)
            if name == "bash":
                raw_cmd = args_dict.get("command")
                raw_desc = args_dict.get("description")
                self._tool_commands[index] = (
                    _scrub_raw(raw_cmd, self.host.root, secrets) if isinstance(raw_cmd, str) else ""
                )
                self._tool_descriptions[index] = (
                    _clean(_scrub_raw(raw_desc, self.host.root, secrets)).strip()
                    if isinstance(raw_desc, str)
                    else ""
                )
            ok, observation = None, None
            raw_args_for_view: Any = args_dict
        else:
            summary = self._tool_summaries.get(index, "")
            ok, observation = tool_flags(payload.get("content"))
            if observation is not None:
                observation = _scrub_raw(observation, self.host.root, secrets)
            popped_args = self._tool_args.pop(index, None)
            raw_args_for_view = popped_args if popped_args is not None else payload.get("args")
        frame = {
            "turn_id": self._turn_id,
            "phase": payload.get("phase"),
            "index": index,
            "name": name,
            "summary": summary,
            "ok": ok,
            "observation": observation,
            "duplicate": bool(payload.get("duplicate", False)),
        }
        # D176：实时 start 与 end 帧均透传脱敏后的结构化入参视图（条件键，TS 侧 CONDITIONAL 登记），
        # 保障非命令行工具展开区及孤立 end 帧均能核对模型真实入参。
        args_view = tool_args_view(name, raw_args_for_view, root=self.host.root, secret_values=secrets)
        if args_view is not None:
            frame["args"] = args_view
        if name == "bash":
            frame["command"] = self._tool_commands.get(index, "")
            frame["description"] = self._tool_descriptions.get(index, "")
        human_rejected = bool(payload.get("human_rejected"))
        if not is_start:
            # D173（3A）+ D176：core 侧受控提炼结果元信息与截断预览（先脱敏再截断；条件键，TS 侧 CONDITIONAL 登记）
            r_meta, r_preview = tool_result_preview(
                name,
                raw_args_for_view if isinstance(raw_args_for_view, dict) else None,
                payload.get("content"),
                human_rejected=human_rejected,
                root=self.host.root,
                secret_values=secrets,
            )
            if r_meta is not None:
                frame["result_meta"] = _clean(_scrub_raw(r_meta, self.host.root, secrets))
            if r_preview is not None:
                frame["result_preview"] = _scrub_str(r_preview, self.host.root, secrets)
        if name == "run_pipeline" and not is_start:
            # D82 §4.7：成功的 tickets open 带交接文本（core 模板生成；条件键，TS 侧 CONDITIONAL 登记）
            from pipeline.agent.tools import ticket_handoff

            handoff = ticket_handoff(payload.get("content"), self.host.root)
            if handoff is not None:
                frame["handoff"] = handoff
        if not is_start and ok is False:
            # D118 + D176：条件键，TS 侧 CONDITIONAL 登记
            verdict = tool_verdict(
                name,
                self._tool_commands.get(index, ""),
                payload.get("content"),
                human_rejected=human_rejected,
            )
            if verdict is not None:
                frame["verdict"] = verdict
        self.channel.show("tool", frame)

    def _review(
        self,
        name: str,
        args: dict[str, Any],
        turn_id: str,
        status: Any,
        root: Path | None,
        approve_cb: Callable[[str, dict], Any] | None,
    ) -> Decision:
        from pipeline.agent.status_card import log_approval_decision

        if approve_cb is not None:
            raw = approve_cb(name, args)
            if isinstance(raw, bool):
                return Decision(ok=raw, provenance="auto")
            ok, reason = raw
            return Decision(
                ok=bool(ok), reason="" if ok else str(reason), provenance="auto" if ok else "human"
            )

        from pipeline.agent.tools import DRAFT_FILENAME

        verdict = review_tool_call(
            name, args, ep_dir=self.host.ep_dir, scope=self._scope,
            status=status, root=root, origin="model", turn_id=turn_id,
            draft_writes_this_turn=self._draft_writes,
            session_kind=self.host.session_kind, project_dir=self.host.project_dir,
        )
        is_draft_write = (
            name == "write_episode_file" and str(args.get("filename", "")) == DRAFT_FILENAME
        )
        if verdict.action == "reject":
            self.channel.show("stdout", {"text": f"[REJECT] {verdict.reason}"})
            return Decision(ok=False, reason=verdict.reason, provenance="precheck")
        if verdict.action == "allow":
            if is_draft_write:
                self._draft_writes += 1
            if verdict.echo:
                # 终端回显走 kind="echo"（协议下由 tool 帧的 summary 承担，不再重复一份）
                self.channel.show("echo", {"text": verdict.echo})
            return Decision(ok=True, provenance="card_free")

        request = verdict.request
        assert request is not None
        if (
            verdict.cloud_run_auto_eligible
            and verdict.cloud_scope is not None
            and (verdict.cloud_scope[1], verdict.cloud_scope[2]) in self.host.cloud_session_authorized
        ):
            # ADR-0030 修订：同一活跃 `(provider, slot)` 在本会话已批准开机，常规白名单 `cloud run` 自动放行并留审计记录
            _, eff_prov, norm_slot = verdict.cloud_scope
            log_approval_decision(
                self.host.ep_dir, name, str(request.fields.get("target", "")), "y",
                latency_s=None, channel="cloud_session",
            )
            self.channel.show("echo", {"text": f"[云端已授权] run_pipeline:cloud run:{eff_prov}:{norm_slot}"})
            return Decision(ok=True, provenance="session_allow", allow_key=f"cloud_session:{eff_prov}:{norm_slot}")
        if (
            verdict.cloud_run_auto_eligible
            and verdict.cloud_scopes
            and all((p, s) in self.host.cloud_session_authorized for _, p, s in verdict.cloud_scopes)
        ):
            # D178 P0-3：多槽位 `--slots` 仅当涉及的全部 `(provider, slot)` 均已获批开机时才自动放行
            scope_tag = ",".join(f"{p}:{s}" for _, p, s in verdict.cloud_scopes)
            log_approval_decision(
                self.host.ep_dir, name, str(request.fields.get("target", "")), "y",
                latency_s=None, channel="cloud_session",
            )
            self.channel.show("echo", {"text": f"[云端已授权] run_pipeline:cloud run:slots:{scope_tag}"})
            return Decision(ok=True, provenance="session_allow", allow_key=f"cloud_session:slots:{scope_tag}")
        if verdict.allow_key is not None and verdict.allow_key in self.host.session_allow:
            # ADR-0030 决策 5：本会话已「都批准」过同类：不出卡，审批日志照记一行（可追溯谁放的行）
            log_approval_decision(
                self.host.ep_dir, name, str(request.fields.get("target", "")), "y",
                latency_s=None, channel="session_allow",
            )
            self.channel.show("echo", {"text": f"[本会话已批准同类] {verdict.allow_key}"})
            return Decision(ok=True, provenance="session_allow", allow_key=verdict.allow_key)
        self._record({
            "k": "request_opened", "request_id": request.request_id,
            "kind": request.kind, "title": request.title, "turn_id": turn_id,
        })
        try:
            answer = self.channel.ask(request)
        except KeyboardInterrupt:
            self._close_request(request, reason="voided", decision=None, latency_s=None,
                                cause="interrupted")
            raise
        approved = answer.decision in ("approve", SESSION_ALLOW_DECISION)
        if answer.decision == SESSION_ALLOW_DECISION and verdict.allow_key is not None:
            self.host.session_allow.add(verdict.allow_key)
        log_approval_decision(
            self.host.ep_dir, name, str(request.fields.get("target", "")),
            "y" if approved else "n", latency_s=answer.latency_s, channel=answer.channel,
        )
        self._close_request(request, reason="answered", decision=answer.decision,
                            latency_s=answer.latency_s, cause=None)
        if approved:
            if is_draft_write:
                self._draft_writes = 0  # 人看过超限卡并放行：再给一个免卡额度
            # D81 §4.4：卡上绑定只走人在卡上批准的这一支（session_allow / card_free / approve_cb 一律不带）
            return Decision(ok=True, provenance="human", bind=verdict.bind)
        self.channel.show("stdout", {"text": "[CANCEL] 已取消执行"})
        return Decision(
            ok=False, provenance="human",
            reason="人类拒绝执行该工具调用",
            feedback=answer.feedback,
        )

    def _close_request(
        self, request: HumanRequest, *, reason: str, decision: str | None,
        latency_s: float | None, cause: str | None,
    ) -> None:
        self._record({
            "k": "request_closed", "request_id": request.request_id, "reason": reason,
            "decision": decision, "channel": getattr(self.channel, "name", None),
            "latency_s": latency_s, "cause": cause,
        })

    # ---- 提议后核对钩子（S6-R1 / §2.4.4；D100 起核对、不下载） ----

    def _post_execute(self, name: str, args: dict[str, Any], outcome: dict[str, Any]) -> dict[str, Any]:
        if name != "acquire_propose" or not outcome.get("ok"):
            return outcome
        try:
            review = self._check_batch(_proposed_urls(args))
        except FetchHookInterrupted as stop:
            # D35：中断即整轮停——提案结果照常交回（带核对状态），中断继续往上浮给工具循环
            stop.outcome = {**outcome, "result": {**(outcome.get("result") or {}),
                                                  "review": stop.outcome["review"]}}
            raise
        except SystemExit as exc:  # 纵深防御：钩子里的任何 SystemExit 都转成 notice
            self.channel.show("notice", {"level": "error", "code": "fetch_hook_error",
                                         "text": str(exc)})
            return outcome
        if review:
            outcome = {**outcome, "result": {**(outcome.get("result") or {}), "review": review}}
        return outcome

    def _check_batch(self, urls: list[str]) -> dict[str, Any] | None:
        """D100：对**本次输入**里、在清单中且不在台账的候选跑一次 `acquire check`，把机器表挂进工具结果。

        不下载（人 10-15 定第五节 ①）：人看过机器表点名后，由模型另发 `acquire fetch <号>`。
        候选清单只追加，号不会漂；核对按 URL 记账。
        """
        data_root = Path(paths.DATA)
        base_data = Path(self.host.root or paths.ROOT) / "data"
        if not data_root.exists():
            self.channel.show("notice", {
                "level": "warn", "code": "fetch_disabled_data_unreachable",
                "text": f"素材目录不可达（{data_root}），本轮不核对；提案结果照常。",
            })
            return None
        if os.path.realpath(data_root) != os.path.realpath(base_data):
            self.channel.show("notice", {
                "level": "warn", "code": "fetch_disabled_root_mismatch",
                "text": "会话根目录与素材目录不同源，本轮不核对（避免记错账）。",
            })
            return None

        incoming = data_root / "library" / "incoming"
        candidates = _read_json_list(incoming / "candidates.json")
        fetched_urls = {str(entry.get("url")) for entry in _read_json_list(incoming / "fetched.json")
                        if entry.get("url")}
        # D34（M9 实测）：只核本次输入的 URL，不把整份清单的历史候选一起翻出来
        position: dict[str, int] = {}
        for index, candidate in enumerate(candidates, 1):
            position.setdefault(str(candidate.get("url") or ""), index)
        nos = [position[u] for u in urls if u in position and u not in fetched_urls]
        if not nos:
            return None
        try:
            result = self._check_executor(nos)
        except KeyboardInterrupt:
            # §2.2「job 中」：job 进程组已被杀（jobs.py），核对结果不完整
            raise FetchHookInterrupted({"review": {"nos": nos, "status": "interrupted",
                                                   "message": "人类中断，核对 job 已被终止"}}) from None
        review: dict[str, Any] = {"nos": nos, "ok": bool(result.get("ok")),
                                  "returncode": result.get("returncode")}
        table = _read_review_table(str(result.get("stdout_tail", "")), incoming)
        if table is None:
            review["message"] = str(result.get("message", ""))
            review["stdout_tail"] = str(result.get("stdout_tail", ""))[-2000:]
        else:
            review["path"], review["table"] = table
        return review

    def _check_executor(self, nos: list[int]) -> dict[str, Any]:
        if self.host.check_executor is not None:
            return self.host.check_executor(nos)
        from pipeline.agent.tools import run_pipeline

        return run_pipeline(
            f"acquire check {','.join(str(n) for n in nos)}", episode_dir=self.host.ep_dir, scope="asset",
            confirmed=True,
        )

    # ---- 恢复 ----

    def memory_ack(self, target: str = "global") -> tuple[bool, str]:
        """`/memory ack` 与协议 `command{memory_ack}` 共用（Spec 7 §6.6 / S7-R1）。

        D81：`target="project"` 对账本企划的企划记忆（企划目录取自宿主绑定）。
        """
        from pipeline.agent import memory

        store = None
        if target == "project":
            if self.host.session_kind not in ("volume", "project") or self.host.project_dir is None:
                return False, "当前会话不属于任何企划，没有企划记忆可对账"
            store = memory.project_store(self.host.project_dir, self.host.root)

        captured: list[str] = []
        state: dict[str, float] = {"latency": 0.0}

        def confirm(text: str) -> tuple[bool, float]:
            captured.append(text)
            request = HumanRequest(
                request_id=new_request_id(), kind="memory_ack", turn_id=self._turn_id,
                title="记忆对账", card_text=text,
                fields={"text": text}, options=("approve", "reject"), feedback_allowed=False,
            )
            started = time.time()
            answer = self.channel.ask(request)
            state["latency"] = answer.latency_s or (time.time() - started)
            return answer.decision == "approve", state["latency"]

        ok = memory.ack_external(
            root=self.host.root,
            store=store,
            confirm=confirm,
            # 终端如实报 isatty；协议通道是 S7-R1 明确承认的部分反转（只能由人点击触发）
            is_tty=lambda: bool(getattr(self.channel, "is_tty", lambda: True)()),
        )
        if ok:
            from pipeline.agent.status_card import log_approval_decision

            log_approval_decision(
                self.host.ep_dir, "memory_ack", store.body if store is not None else "memory.md", "y",
                latency_s=state["latency"], emit_event=False, channel=self.channel.name,
            )
        return ok, (captured[0] if captured else "")


def _read_review_table(stdout_tail: str, incoming: Path) -> tuple[str, str] | None:
    """`acquire check` 末行 `REVIEW_FILE <路径>` → (路径, 表)。路径须在 incoming/ 内、名为 review-*.md，否则 None。"""
    lines = [ln for ln in stdout_tail.splitlines() if ln.strip()]
    if not lines or not lines[-1].startswith("REVIEW_FILE "):
        return None
    target = Path(lines[-1][len("REVIEW_FILE "):].strip())
    try:
        resolved = target.resolve()
        if resolved.parent != incoming.resolve() or not (resolved.name.startswith("review-")
                                                         and resolved.suffix == ".md"):
            return None
        return str(target), resolved.read_text(encoding="utf-8")
    except OSError:
        return None


def _read_json_list(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def resume_idea(host: "SessionHost") -> dict[str, Any] | None:
    """idea 会话启动即恒恢复（Spec 18 §3.1）：取 `_idea` 里最近的可恢复段。

    无需 `--continue` 与 sid——逻辑上只有一个选题会话。没有可恢复段返回 `None`（全新会话）；
    段损坏等返回非 `resumed` 的状态，调用方照期会话的口径开新会话。`host.sid` 由调用方按
    各自入口的既有口径处理（协议置 sid、终端留空写 `segment_start`），与期会话 `--continue` 一致。
    D157：同 sid 的活进程用 `claim_sid` 挡；这里不再靠整期租约挡第二个选题会话进程。
    """
    if host.lease is None:
        return None
    target, _candidates = resume_target(list_sessions(host.lease.read()))
    if target is None:
        return None
    # D157：同一选题段至多一个活进程（多选题会话在框架上允许，但不许同段双写）
    from pipeline.agent.session_log import claim_sid

    claim_sid(host.lease.ep_dir, target.sid)
    state = prepare_resume(host, target.sid)
    if state["status"] != "resumed":
        host.resume_state = None
    return state


# D81 §6.4：企划文件全文注入上限。依据同 memory.DIGEST_MAX_CHARS = 8000（不大于仓库里最重的单篇注入文档）；
# EGOIST 总纲原稿 5455 字走全文分支，踩坑全录 10075 字若并进来就走「机读部分 + 章节目录」分支
PROJECT_DOC_INJECT_MAX_CHARS = 8000


def render_project_doc(project_dir: Path, text: str) -> str:
    """`00-project.md` 的注入正文（§4.6）：≤ 上限注全文；超了注机读头 + 卷表 + 章节标题 + 读全文的指路，
    **不从中间截断**；解析失败注前 N 字原文 + 一行解析错误（人要看到问题，模型也要知道卷表不可信）。"""
    from pipeline import project as project_mod

    try:
        doc = project_mod.parse(text)
    except project_mod.ParseError as exc:
        return (f"[企划 · {project_dir.name}] 00-project.md 解析失败，卷表不可信：{exc}\n\n"
                f"{text[:PROJECT_DOC_INJECT_MAX_CHARS]}")
    head = f"[企划 · {doc.name}] 本企划的立项文件 00-project.md（卷表即分卷边界）"
    if len(text) <= PROJECT_DOC_INJECT_MAX_CHARS:
        return f"{head}\n\n{text}"
    lines = text.split("\n")
    first_h2 = next((i for i, ln in enumerate(lines) if ln.startswith("## ")), len(lines))
    at = next(i for i, ln in enumerate(lines) if ln.startswith("## ") and ln[3:].strip() == project_mod.VOLUME_TABLE_HEADING)
    end = next((i for i in range(at + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    parts = [*lines[:first_h2], *lines[at:end], "章节: " + " / ".join(doc.sections),
             '全文：read_artifact(path="00-project.md", area="project")']
    return f"{head}（全文超 {PROJECT_DOC_INJECT_MAX_CHARS} 字，只注机读部分与章节目录）\n\n" + "\n".join(parts)


def project_injections(project_dir: Path, root: Path | None) -> list[tuple[str, str, str | None]]:
    """[(相对仓库根的路径, 注入正文, 告警类别)]：企划文件、企划记忆（告警类别 unconfirmed / invalid / None）。"""
    from pipeline import project as project_mod
    from pipeline.agent import memory
    from pipeline.agent.tools import scrub_restricted

    key = project_mod.episode_key(project_dir, root)
    if key is None or len(key) != 1:
        return []
    rel = f"data/episodes/{key[0]}"
    out: list[tuple[str, str, str | None]] = []
    try:
        text = (Path(project_dir) / project_mod.PROJECT_FILE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        text = None
    if text is not None:
        out.append((f"{rel}/{project_mod.PROJECT_FILE}", scrub_restricted(render_project_doc(Path(project_dir), text)), None))
    try:
        store = memory.project_store(project_dir, root)
    except PermissionError:
        return out
    mem = memory.render_injection(root, store=store)
    if mem is not None:
        warning = None
        if mem.startswith(memory.PROJECT_WARNING_PREFIX):
            warning = "unconfirmed" if "之外的改动" in mem else "invalid"
        out.append((f"{rel}/{memory.PROJECT_MEMORY_FILE}", scrub_restricted(mem), warning))
    return out


def _replay_script_sync_messages(
    messages: list[dict[str, Any]],
    ep_dir: Path | str | None,
    *,
    initial_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """D172：按时间正序回放主稿件（定稿与草稿）的读/写与同步记录，支持从快照增量续演（崩溃恢复）。"""
    import hashlib

    from pipeline.agent import aging
    from pipeline.agent import compact as cp
    from pipeline.agent.artifact_slice import (
        SCRIPT_SYNC_MAX_DRIFT_SEGMENTS,
        count_script_drift,
    )
    from pipeline.agent.tools import DRAFT_FILENAME, SCRIPT_FILENAME

    if ep_dir is None:
        return copy.deepcopy(initial_state) if isinstance(initial_state, dict) else None
    try:
        base = Path(ep_dir).resolve()
    except OSError:
        return copy.deepcopy(initial_state) if isinstance(initial_state, dict) else None
    script_targets = {
        str(base / SCRIPT_FILENAME): SCRIPT_FILENAME,
        str(base / DRAFT_FILENAME): DRAFT_FILENAME,
    }
    name_to_path = {fn: p for p, fn in script_targets.items()}

    meta_by_idx = aging.tool_calls_meta_by_tool_index(messages)
    state: dict[str, Any] | None = copy.deepcopy(initial_state) if isinstance(initial_state, dict) else None

    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user" and cp.is_file_sync(msg):
            content = str(msg.get("content") or "")
            if state is not None and ("已有较大变动" in content or "累计大幅漂移" in content):
                state["stale"] = True
            continue
        if role != "tool" or not isinstance(msg.get("content"), str):
            continue
        tool_name, call_args = meta_by_idx.get(i, ("", {}))
        if tool_name == "read_artifact":
            res_path = aging.read_artifact_full_path(msg["content"], call_args)
            if res_path not in script_targets:
                continue
            try:
                obj = json.loads(msg["content"])
                text = obj.get("result", {}).get("text")
            except (json.JSONDecodeError, AttributeError):
                continue
            if not isinstance(text, str):
                continue
            sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            state = {
                "path": res_path,
                "filename": script_targets[res_path],
                "last_sync_sha": sha,
                "last_sync_text": text,
                "full_read_sha": sha,
                "full_read_text": text,
                "stale": False,
            }
        elif tool_name == "write_episode_file":
            try:
                obj = json.loads(msg["content"])
            except json.JSONDecodeError:
                continue
            if not (isinstance(obj, dict) and obj.get("ok") is True):
                continue
            written_name = Path(str(call_args.get("filename", ""))).name
            if written_name not in name_to_path:
                continue
            w_path = name_to_path[written_name]
            content_arg = call_args.get("content")
            edits_arg = call_args.get("edits")
            if isinstance(content_arg, str):
                new_sha = hashlib.sha256(content_arg.encode("utf-8")).hexdigest()
                if state is None or state.get("path") != w_path:
                    state = {
                        "path": w_path,
                        "filename": written_name,
                        "last_sync_sha": new_sha,
                        "last_sync_text": content_arg,
                        "full_read_sha": "",
                        "full_read_text": "",
                        "stale": False,
                    }
                else:
                    state["last_sync_sha"] = new_sha
                    state["last_sync_text"] = content_arg
                    if state.get("full_read_sha") and new_sha != state["full_read_sha"]:
                        state["stale"] = True
            elif isinstance(edits_arg, list) and state is not None and state.get("path") == w_path:
                cur = str(state.get("last_sync_text") or "")
                applied = True
                for item in edits_arg:
                    if not isinstance(item, dict):
                        applied = False
                        break
                    old_s, new_s = item.get("old"), item.get("new")
                    if not (isinstance(old_s, str) and isinstance(new_s, str)) or cur.count(old_s) != 1:
                        applied = False
                        break
                    cur = cur.replace(old_s, new_s, 1)
                if applied:
                    new_sha = hashlib.sha256(cur.encode("utf-8")).hexdigest()
                    state["last_sync_sha"] = new_sha
                    state["last_sync_text"] = cur
                    if state.get("full_read_text"):
                        cum, _ = count_script_drift(str(state["full_read_text"]), cur)
                        if len(cum) > SCRIPT_SYNC_MAX_DRIFT_SEGMENTS:
                            state["stale"] = True
    return state


def _messages_after_last_sync_meta(loaded: Any) -> list[dict[str, Any]]:
    """D172（P2-2）：提取末条有效 `script_sync_meta` 之后未回滚的 `msg` 列表，用于回合中途 SIGKILL 崩溃续演。"""
    rolled_back = {str(r.get("turn_id")) for r in loaded.records if r.get("k") == "turn_rollback"}
    meta_idx = -1
    last_compaction_idx = -1
    for idx, record in enumerate(loaded.records):
        kind = record.get("k")
        if kind == "compaction":
            last_compaction_idx = idx
        if kind == "turn_end":
            if str(record.get("turn_id")) in rolled_back:
                continue
        elif kind != "compaction":
            continue
        meta = record.get("script_sync_meta")
        if isinstance(meta, dict) and isinstance(meta.get("path"), str) and isinstance(meta.get("last_sync_sha"), str):
            meta_idx = idx
    if meta_idx < 0 or last_compaction_idx > meta_idx:
        return []
    out: list[dict[str, Any]] = []
    for record in loaded.records[meta_idx + 1:]:
        if record.get("k") != "msg":
            continue
        if str(record.get("turn_id")) in rolled_back:
            continue
        msg = record.get("message")
        if isinstance(msg, dict):
            out.append(msg)
    return out


def _script_sync_meta(state: dict[str, Any] | None) -> dict[str, Any] | None:
    """D172：从 tracker.script_sync 提取可写进 session.jsonl 的轻量校验元数据（不含全文）。"""
    if not isinstance(state, dict):
        return None
    path = state.get("path")
    last_sha = state.get("last_sync_sha")
    if not (isinstance(path, str) and path and isinstance(last_sha, str) and last_sha):
        return None
    return {
        "path": path,
        "filename": str(state.get("filename") or Path(path).name),
        "last_sync_sha": last_sha,
        "full_read_sha": str(state.get("full_read_sha") or ""),
        "stale": bool(state.get("stale")),
    }


def _script_sync_cache_file(ep_dir: Path | str, sid: str) -> Path:
    safe_sid = Path(sid).name
    return Path(ep_dir) / "_agent" / "script-sync" / f"{safe_sid}.json"


def _persist_script_sync_snapshot(ep_dir: Path | str, sid: str, state: dict[str, Any]) -> None:
    """D172：原子落盘当前 sid 的最新稿件同步快照（单文件覆盖不膨胀；写失败不阻断回合）。"""
    from pipeline import paths as paths_mod

    meta = _script_sync_meta(state)
    if meta is None:
        return
    payload = {
        **meta,
        "last_sync_text": str(state.get("last_sync_text") or ""),
        "full_read_text": str(state.get("full_read_text") or ""),
    }
    try:
        target = _script_sync_cache_file(ep_dir, sid)
        target.parent.mkdir(parents=True, exist_ok=True)
        paths_mod.atomic_write(target, json.dumps(payload, ensure_ascii=False))
    except OSError:
        pass


def _load_script_sync_snapshot(
    ep_dir: Path | str | None, sid: str, expected_meta: dict[str, Any] | None
) -> dict[str, Any] | None:
    """D172：加载并严格校验持久化的稿件同步快照（必须与 session.jsonl 末条非回滚 meta 逐项吻合）。"""
    if ep_dir is None or not sid or not isinstance(expected_meta, dict):
        return None
    cache_file = _script_sync_cache_file(ep_dir, sid)
    try:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    for key in ("path", "filename", "last_sync_sha", "full_read_sha", "stale"):
        if raw.get(key) != expected_meta.get(key):
            return None
    if not isinstance(raw.get("last_sync_text"), str) or not isinstance(raw.get("full_read_text"), str):
        return None
    return {
        "path": raw["path"],
        "filename": raw["filename"],
        "last_sync_sha": raw["last_sync_sha"],
        "last_sync_text": raw["last_sync_text"],
        "full_read_sha": raw["full_read_sha"],
        "full_read_text": raw["full_read_text"],
        "stale": bool(raw["stale"]),
    }


def _doc_shas(docs: list[Any]) -> list[dict[str, str]]:
    """注入时记下每份文档的路径与正文 sha（N56）：恢复后 `_reinject_changed` 据此比对、重注入改过的。

    sha 的算法必须与 `_reinject_changed` 比对时一致（`doc.content` 的 UTF-8 sha256）。
    """
    import hashlib

    return [{"path": d.rel_path, "sha256": hashlib.sha256(d.content.encode("utf-8")).hexdigest()} for d in docs]


def prepare_resume(host: "SessionHost", sid: str) -> dict[str, Any]:
    """`--continue` 启动时（**持锁之后**）读日志、跑修复、重建历史（§2.8）。

    返回 `{status, sid, messages, docs, step_key, resident_sha256, last_seq, last_reading}`；状态非
    `resumed` 时历史为空，调用方按 `corrupt` / `schema_unknown` 开新会话。
    已提交的整行一字不改：截断只发生在末尾残行，修复全是追加。
    """
    lease = host.lease
    if lease is None:
        return {"status": "no_session", "sid": sid, "messages": [], "docs": {},
                "step_key": None, "resident_sha256": None, "last_seq": 0}
    loaded = load_session(lease.read(), sid)
    if loaded.status != "ok":
        return {"status": loaded.status, "sid": sid, "messages": [], "docs": {},
                "step_key": None, "resident_sha256": None, "last_seq": loaded.last_seq}
    if loaded.torn_tail_bytes:
        lease.truncate_torn_tail()
        loaded = load_session(lease.read(), sid)
    # 修复行也必须是**本会话**的记录：先登记 sid 与续号。否则 append 写成 sid=null、seq 从 1
    # 重来，`load_session` 一按 sid 过滤，这批修复等于没写（TP-8 实测：恢复后仍发配对不全的历史）。
    lease.begin(sid, resumed_from_seq=int(loaded.last_seq))
    repairs = plan_repairs(loaded)
    if repairs:
        for record in repairs:
            lease.append(record)
        loaded = load_session(lease.read(), sid)

    docs: dict[str, str] = {}
    step_key: str | None = None
    resident_sha: str | None = None
    for record in loaded.records:
        if record.get("k") in ("session_start", "segment_start") and record.get("resident_sha256"):
            resident_sha = str(record["resident_sha256"])
        elif record.get("k") == "turn_start" and record.get("step_key"):
            step_key = str(record["step_key"])
        elif record.get("k") == "compaction":
            # 压掉的规程不再算「已注入」（审查 #1）：只留事件记下的、正文仍在保留尾部里的那些
            kept = set(record.get("docs_kept") or [])
            docs = {path: sha for path, sha in docs.items() if path in kept}
            step_key = None
        elif record.get("k") == "msg":
            for item in record.get("docs") or []:
                if item.get("path"):
                    docs[str(item["path"])] = str(item.get("sha256", ""))
    # D67：存量日志（D52 之前写入）里受限字面量未脱敏，恢复即撞出网断言回滚（董香二期实证：
    # tool 正文与两条 user 规程注入都有，只 scrub tool 是假修复）。恢复时全 role 过一道投影，
    # **不动盘**（append-only 不破）；对干净文本幂等。scrub 就在构造 state["messages"] 这一步
    # 发生、下游不再复制——_auto_compact 认 `convo is main_messages` 的对象同一性。
    from pipeline.agent.tools import scrub_restricted

    messages = [
        ({**m, "content": scrubbed} if scrubbed != m["content"] else m)
        if isinstance(m, dict) and isinstance(m.get("content"), str)
        and (scrubbed := scrub_restricted(m["content"])) != m["content"]
        else m
        for m in rebuild_messages(loaded)
    ]
    sync_meta = last_script_sync_meta(loaded)
    sync_snapshot = _load_script_sync_snapshot(host.ep_dir, sid, sync_meta)
    trailing_msgs = _messages_after_last_sync_meta(loaded)
    if trailing_msgs:
        replayed = _replay_script_sync_messages(
            trailing_msgs, host.ep_dir, initial_state=sync_snapshot
        )
        if replayed is not None and replayed != sync_snapshot:
            sync_snapshot = replayed
            sync_meta = _script_sync_meta(replayed)
    state = {
        "status": "resumed",
        "sid": sid,
        "records": loaded.records,
        "messages": messages,
        "docs": docs,
        "step_key": step_key,
        "resident_sha256": resident_sha,
        "last_seq": loaded.last_seq,
        "last_reading": last_context_reading(loaded),  # D64：(prompt_tokens, prompt_chars)，随 ready 帧下发
        "last_model": last_model(loaded),  # D106：末条有效 turn_end 的模型名，续聊换模型时触发交接边界
        "script_sync_meta": sync_meta,
        "script_sync": sync_snapshot,
    }
    host.resume_state = state
    return state


# 跨模块公开契约（供 protocol.py 等使用）
clean_text = _clean
scrub_raw = _scrub_raw
scrub_str = _scrub_str
