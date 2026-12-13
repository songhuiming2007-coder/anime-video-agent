"""工具调用循环的数据契约（Decision/LoopControl）、去重键、合成消息与预算辅助函数。"""

from __future__ import annotations
import contextlib
import json
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from pipeline.agent import model_switch, vision
from pipeline.agent.compact import (
    CHARS_PER_TOKEN,
    COMPACT_KEY,
    FILE_SYNC_KEY,
    MODEL_HANDOFF_KEY,
    STATUS_CARD_KEY,
    CompactConfig,
    CompactConfigError,
    WorkingBudget,
    estimate_tokens,
    load_compact_config,
    message_chars,
    messages_utf8_bytes,
)
from pipeline.agent.tools import (
    LOOKUP_KINDS,
    MAX_BATCH_TOOL_CHARS,
    TOOL_SCHEMAS,
    ToolContext,
    active_script_path,
    assert_egress_boundary,
    build_tool_schemas,
    execute_tool,
    lookup_kind,
    scrub_restricted,
    spill_tool_outcome,
)
from . import settings


# 停止原因 → 收尾指令里的中文短语。
STOP_REASON_TEXT = {
    "interrupted": "人类中断",
    "error": "出错",
    "checkpoint_stop": "检查点停止",
    "compact_failed": "上下文压缩失败",
}

# 合成工具结果（Spec 9 §2.2.4 表，逐字）。
SYNTH_HUMAN_VOIDED = "人审请求因人类中断作废，未执行"

SYNTH_HUMAN_UNEXECUTED = "未执行：人类中断"

SYNTH_UNKNOWN = "已中断：执行被打断，结果未知"

SYNTH_CHECKPOINT = "未执行：检查点停止"

SYNTH_WRAPUP = "未执行：收尾阶段禁止调用工具"

def trace_tool_args(raw: Any, parsed: dict[str, Any]) -> dict[str, Any]:
    """D176：实时 trace 侧保留无法解析为 JSON 对象的原始 arguments（与 protocol._history_calls 同口径）。"""
    if parsed or raw is None or raw == "" or isinstance(raw, dict):
        return parsed
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return parsed
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                return obj
        except (TypeError, ValueError):
            pass
    return {"_raw_arguments": str(raw)}

@dataclass(frozen=True)
class Decision:
    """结构化的人审/放行决定（Spec 9 §4.1）。

    `provenance` 是判重清空规则的唯一依据：只有 `provenance == "human"` 且真的执行了，
    才清空本轮判重表（§2.3 第 5 条）。`feedback` 是协议下自由文本拒绝的回喂内容。
    """

    ok: bool
    reason: str = ""
    provenance: Literal["human", "auto", "card_free", "precheck", "voided"] = "auto"
    feedback: str | None = None
    # D81 §4.4 卡上绑定：只在人在卡上批准时带卡面所依据的状态（如 00-project.md 的 base_sha）；其余路径一律 None
    bind: dict | None = None
    # 本会话同类放行命中的 allow_key（仅 provenance == "session_allow" 时携带，供执行层复核如 chrome origin）
    allow_key: str | None = None

@contextlib.contextmanager
def stopping(control: LoopControl) -> Iterator[None]:
    """「停止中」（§2.2 状态表）：补合成结果 / 决定收尾期间到达的中断只置标志、不抛。

    这里**只吸收、不放延迟区**：`defer()` 会把异常挡在区内，代价是中止它包住的那段语句，
    合成结果就不齐了（实测：24 个调用只写出 9 条 tool 消息）。真正的临界区是 `commit()`
    自己的延迟区（§2.2 第 3 条的延迟区闭集）——信号落在那里被接住、按吸收标志丢弃，
    循环继续跑下一个。**收尾请求不在区内**：「收尾中」到达的中断照旧要能放弃收尾（TL-9）。
    """
    interrupt = control.interrupt
    if interrupt is None:
        yield
        return
    with interrupt.absorb():  # type: ignore[union-attr]
        yield

@contextlib.contextmanager
def deferring(control: LoopControl) -> Iterator[None]:
    """正常落史临界区的延迟包装：区内中断延后到退出后再如实抛出（不吞用户停止指令）。

    与 `commit()` 内部 `defer()` 嵌套时，内层退出不立即抛异常，确保 `commit()` 与紧随的
    状态登记（如 `committed_set.add(j)`、`live["call"] = None`）原子完成；退出外层时
    `_depth` 归 0 并按非吸收语义重新抛出 `KeyboardInterrupt`。
    """
    interrupt = control.interrupt
    if interrupt is None:
        yield
        return
    with interrupt.defer():  # type: ignore[union-attr]
        yield

@dataclass
class LoopControl:
    """工具循环的外部控制面（Spec 9 §4.1）。

    `llm.py` 不认识 `session.py`，只认这里的鸭子类型（import 方向固定 session → llm，TG-7）。
    """

    interrupt: Any
    commit: Callable[[dict[str, Any], str], None]
    """唯一提交入口：写盘 → 追加进内存 `messages`（Spec 9 §2.5）。

    实现必须把消息追加进 `run_tool_loop` 收到的**同一个**列表对象，循环直接拿它当上下文。
    """
    review: Callable[[str, dict[str, Any]], Decision]
    post_execute: Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None
    fetch_executor: Callable[[int], dict[str, Any]] | None = None
    on_trace: Callable[[dict[str, Any]], None] | None = None
    on_exec_started: Callable[[str, str], None] | None = None
    critical_tools: frozenset[str] = frozenset()
    compact: Callable[[list[dict[str, Any]], int | None], dict[str, Any] | None] | None = None
    """D62 自动压缩触发点：`(messages, token 读数提示)` → None（没压）/ `{"ok": True, ...}`（已原地压缩）/
    `{"ok": False, "abort": True, "text": …}`（失败，中止回合交人）。读数提示 = 上一次请求的服务商实测
    + 其后新增消息的字数估算；拿不到实测为 None（回调自己回落估算）。"""
    drain_steer: Callable[[], list[dict[str, str]]] | None = None
    """D79 排队消息（照 Pi 的 steering）：取走回合在途期间人发来的消息 `[{id, text}]`。
    只在一批工具结果全部写史之后、下一次请求之前调用（assistant.tool_calls 之后必须先接齐 tool 消息）；
    模型给出最终答复时再调一次，非空则不收工、继续一轮。收尾调用期间不调。None = 没有排队（终端）。"""
    on_steer: Callable[[list[str], str | None], None] | None = None
    """D79：排队消息已写史（送达模型）后的通知：(送达的 id 列表, 被续上的那条答复正文)。
    第二个参数只在「模型已给最终答复、因排队而继续」时非 None——这条答复不再是回合终稿，
    协议层要先把它推上屏，否则人看不到。"""
    on_llm_retry: Callable[[int, int, float, str], None] | None = None
    """D93：模型请求遇可重试错误、即将等待重发时的通知：(第几次重试, 上限, 等几秒, 报错原文)。"""
    on_context_guard: Callable[[str], None] | None = None
    """回合内上下文防爆仓保护生效时的通知：(说明文本)。"""
    on_text_delta: Callable[[str], None] | None = None
    """流式增量正文回调：模型输出可见正文 chunk 时实时推送，不阻塞等到整条回复结束。"""
    on_thinking_delta: Callable[[str], None] | None = None
    """D173：流式增量思考回调：模型输出思考内容 chunk 时实时推送。"""
    stale_paths: Callable[[], frozenset[str]] | None = None
    """D172：动态查询因外部大幅编辑或累计漂移超限而需标脏的规范文件路径集合。"""
    on_tool_committed: Callable[[str, dict[str, Any], dict[str, Any]], None] | None = None
    """D172：真实工具结果在主线程落史后的通知 `(name, args, outcome)`，用于同步工作文件基准快照。"""
    google_thoughts_disabled_models: set[str] | None = None
    """Google 原生协议本会话已熔断降级关闭 includeThoughts 的模型集合（遇 MALFORMED_RESPONSE / 空包自动锁存）。"""
    on_thoughts_degraded: Callable[[str], None] | None = None
    """Google 原生协议运行期自动关闭 includeThoughts 降级重试时的通知回调：(说明文本)。"""
    on_activity: Callable[[dict[str, Any]], None] | None = None
    """统一运行态事件回调（单一权威状态源）：接收含 phase / step / since_ms 及对应条件键的字典。"""

def dedup_key(name: str, args: dict[str, Any]) -> tuple[str, str]:
    """本轮判重键（Spec 9 §2.3 第 5 条）：工具名 + 规范化参数串。

    顶层字符串 `strip()`；**不做 URL 或语义归一**（与 Spec 6 §2.3 同口径）。参数微扰
    （URL 加 `?`、`#`）挡不住，这是裁决时已知并接受的代价（RF-15），由检查点兜底。
    """
    normalized = {
        str(key): (value.strip() if isinstance(value, str) else value)
        for key, value in (args or {}).items()
    }
    return (
        name,
        json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":")),
    )

def bare_review(
    approve: Callable[[str, dict[str, Any]], bool | tuple[bool, str]] | None,
) -> Callable[[str, dict[str, Any]], Decision]:
    """裸循环的 review：旧 `approve` 适配器（approve 为 None → 直接执行，与改造前相同）。"""

    def review(name: str, args: dict[str, Any]) -> Decision:
        if approve is None:
            return Decision(ok=True, provenance="auto")
        raw = approve(name, args)
        if isinstance(raw, bool):
            if raw:
                return Decision(ok=True, provenance="auto")
            return Decision(ok=False, provenance="human", reason="人类拒绝执行该工具调用")
        ok, reason = raw
        if ok:
            return Decision(ok=True, provenance="auto")
        return Decision(
            ok=False, provenance="human", reason=reason or "人类拒绝执行该工具调用"
        )

    return review

def tool_message(call: dict[str, Any], outcome: dict[str, Any]) -> dict[str, Any]:
    """工具结果进会话的唯一序列化点。受限字样先脱敏（D52）：作业输出常带
    `…/03-audio/manifest.json` 这类路径，不脱敏的话下一次请求整轮被出网断言拦下回滚。
    人看的工具帧走 `_trace`，是原始结果；assistant 的 tool_calls 参数不脱敏（双保险，ADR-0026）。
    D90：view_image 结果里的私有图片键不进正文，挪到消息内部键上（附图在请求时投影）。
    """
    outcome, image = vision.split_outcome(outcome)
    message: dict[str, Any] = {
        "role": "tool",
        "tool_call_id": str(call.get("id", "")),
        "content": scrub_restricted(json.dumps(outcome, ensure_ascii=False)),
    }
    if image is not None:
        message[settings.IMAGE_KEY] = {**image, "path": str((outcome.get("result") or {}).get("path", ""))}
    return message

def reject_outcome(decision: Decision) -> dict[str, Any]:
    """被拒时的合成工具结果（M15b：拒因**具体**回喂，不是一句固定文案）。

    预检拦截（`provenance == "precheck"`）额外标记 `precheck=True`，让会话层与桌面端将其归类为
    中性状态「预检拦截」，与真实运行期崩溃及人类拒绝明确区分。
    """
    if decision.feedback:
        return {"ok": False, "error": f"人类拒绝执行该工具调用：{decision.feedback}"}
    out: dict[str, Any] = {"ok": False, "error": decision.reason or "人类拒绝执行该工具调用"}
    if decision.provenance == "precheck":
        out["precheck"] = True
    return out

def duplicate_outcome(name: str, *, aged_exhausted: bool = False) -> dict[str, Any]:
    if aged_exhausted:
        hint = (
            "请改用切片/检索参数（如 segments / start_line-end_line / query）缩小单次读取体积，或换一条路基于已有信息作答。"
            if name == "read_artifact"
            else "请缩小单次查询/读取范围、换一条路，或基于已有信息作答。"
        )
        return {
            "ok": False,
            "error": (
                f"{settings.DUPLICATE_ERROR_PREFIX}本轮内相同参数的 {name} 结果多次因上下文超限被老化移出，"
                f"不再重复拉取同一份超大结果。{hint}"
            ),
        }
    return {
        "ok": False,
        "error": (
            f"{settings.DUPLICATE_ERROR_PREFIX}本轮已用完全相同的参数调用过 {name}（上次结果见上文）。"
            "换一条路，或基于已有信息作答。"
        ),
    }

def trace(
    control: LoopControl,
    index: int,
    name: str,
    args: dict[str, Any],
    *,
    content: Any = None,
    duplicate: bool = False,
    human_rejected: bool = False,
) -> None:
    """工具帧轨迹（§3.1 的 `tool`）：start 在每次调用之前，end 在结果提交之前。

    `summary`/`ok`/`observation` 的判定在 session 侧做一次（core 只做一次），这里只给原始材料。
    """
    if control.on_trace is None:
        return
    frame: dict[str, Any] = {"index": index, "name": name, "duplicate": duplicate}
    if human_rejected:
        frame["human_rejected"] = True
    if content is None:
        frame["phase"] = "start"
        frame["args"] = args
    else:
        frame["phase"] = "end"
        frame["content"] = content
    control.on_trace(frame)

def loop_result(
    convo: list[dict[str, Any]],
    *,
    final: dict[str, Any] | None = None,
    local_note: str | None = None,
    stopped: str,
    rollback: bool = False,
    llm_calls: int = 0,
    tool_calls_made: int = 0,
    tool_executions: int = 0,
    duplicates_rejected: int = 0,
    checkpoints: int = 0,
    wrapup: str = "none",
    error: str | None = None,
    prompt_chars: int = 0,
    elapsed_s: float = 0.0,
    lookups: dict[str, int] | None = None,
    prompt_tokens: int | None = None,
    cached_tokens: int | None = None,
    thoughts_tokens: int | None = None,
    compaction: dict[str, Any] | None = None,
    llm_retries: int = 0,
    final_step: int | None = None,
) -> dict[str, Any]:
    """返回契约（Spec 9 §3.4）。`iterations` 保留旧键名 = `llm_calls`。

    D62：本回合压缩过时 `rollback` 照报——回滚到哪由会话层决定（最近一次压缩点，spec §九 偏离 10）。
    """
    comp = compaction or {}
    return {
        "messages": convo,
        "final": final,
        "local_note": local_note,
        "stopped": stopped,
        "rollback": rollback,
        "iterations": llm_calls,
        "llm_calls": llm_calls,
        "final_step": llm_calls if final_step is None else final_step,
        "tool_calls_made": tool_calls_made,
        "tool_executions": tool_executions,
        "duplicates_rejected": duplicates_rejected,
        "checkpoints": checkpoints,
        "wrapup": wrapup,
        "error": error,
        "prompt_chars": prompt_chars,
        "elapsed_s": elapsed_s,
        "lookups": dict(lookups) if lookups else zero_lookups(),
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "thoughts_tokens": thoughts_tokens,
        "compacted": bool(comp.get("compacted")),
        "tokens_before": comp.get("tokens_before"),   # 本回合第一次压缩前（峰值）
        "tokens_after": comp.get("tokens_after"),     # 本回合最后一次压缩后
        "llm_retries": llm_retries,                   # D93：本回合模型请求自动重试的次数
    }

def usage_int(usage: dict[str, Any] | None, key: str) -> int | None:
    """`usage[key]` 是非负整数才收（bool 不算整数）；其余一律 None。"""
    v = usage.get(key) if usage else None
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None

def prompt_tokens_of(usage: dict[str, Any] | None) -> int | None:
    """`usage.prompt_tokens` 是非负整数才收（bool 不算整数）；其余一律 None。"""
    return usage_int(usage, "prompt_tokens")

def zero_lookups() -> dict[str, int]:
    return {k: 0 for k in LOOKUP_KINDS}

def is_context_overflow_error(exc: BaseException) -> bool:
    """判断服务商错误是否属于输入上下文超出模型上限（排除 HTTP 429 / TPM 限流）。"""
    if isinstance(exc, settings.LLMError) and exc.status_code == 429:
        return False
    text = (
        f"{exc}\n{exc.raw_detail}"
        if isinstance(exc, settings.LLMError) and exc.raw_detail
        else str(exc)
    )
    if settings.RATE_LIMIT_RE.search(text):
        return False
    return bool(settings.CONTEXT_OVERFLOW_RE.search(text))

def working_budget_for_loop(cfg: settings.LLMConfig, purpose: str, root: Path | None) -> tuple[int | None, WorkingBudget]:
    """同时取模型可靠窗口与有效工作预算（未知窗口或配置异常时仍启用默认 UTF-8 字节护栏）。"""
    try:
        table = load_compact_config(root)
    except CompactConfigError:
        table = CompactConfig()
    model_name = cfg.model_for(purpose)
    w = table.window_for(model_name)
    return (w.reliable if w is not None else None), table.working_budget_for(model_name)
