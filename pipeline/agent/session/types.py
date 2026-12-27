"""会话人审请求/应答、中断原语与工具裁决等零依赖数据结构。"""

from __future__ import annotations
import contextlib
import secrets
import signal
import threading
from dataclasses import dataclass
from typing import Any, Iterator, Literal, Protocol


REQUEST_ID_BYTES = 16

# 临界区工具（§2.2 第 3 条）：显式字面量，TG-5 比对它与「side_effect 为真的工具 − run_pipeline」。
# Spec 12：cover_edit 不标 side_effect（fail-closed 弹卡）→ 必须同步进临界区。ADR-0028：write_note 同理。
CRITICAL_TOOLS = frozenset(
    {
        "write_episode_file",
        "acquire_propose",
        "write_memory",
        "browser",
        "chrome",
        "cover_edit",
        "write_note",
        "fact_add",
        "source_track",
        "create_episode",
    }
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

# run_turn 的 ep_dir 缺省哨兵：None 是合法的期目录（idea 无期），不能拿来表示「未传」
HOST_EP = object()

@contextlib.contextmanager
def sigint_blocked() -> Iterator[None]:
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

def k(tokens: int | None) -> str:
    """notice 用的 token 读数：12345 → 12.3k；None → ?。"""
    return "?" if tokens is None else f"{tokens / 1000:.1f}k"
