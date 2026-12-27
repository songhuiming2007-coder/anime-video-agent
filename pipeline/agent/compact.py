"""上下文压缩的纯函数层（D62 PR1，spec `docs/dev/plans/2026-10-09-context-compaction-spec.md`）。

本模块只做「算」：窗口表、读数回落、闭环切片、落史标记、双侧脱敏、膨胀判定。
不发请求、不写盘、不碰会话对象——摘要器调用与落史在 PR2，自动触发在 PR3。

三条不变量（违反即缺陷）：

1. **切口只落在完整闭环边界**（§4.2）：切口之前的每个 tool_call 都已有结果、切口处不是
   tool 消息。否则尾部以孤儿 tool 消息开头，或摘要区吞掉一半配对——服务商直接 400。
2. **原地改写**（§4.3）：`apply_compaction` 用 `messages[:] = …`，绝不重绑列表对象。
   `persist = messages is main_messages`、commit 的 append、rollback 的 `del` 都认对象同一性。
3. **标记走宿主内部字段**（§4.4）：`_ava_compact` 进会话史、进 session.jsonl，进请求体前由
   `llm._wire_messages` 删除。模型看不见、也就仿写不出；不用文本前缀当机器标记。
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pipeline import paths
from pipeline.agent.tools import RESTRICTED_EGRESS_PATTERNS

# 宿主内部标记（对齐 llm._TIER_KEY 先例）：值是标记种类，不是布尔——
# 摘要与一次性重注入卡都要在下一次压缩时被滤掉，但得分得清谁是谁。
COMPACT_KEY = "_ava_compact"
MARK_SUMMARY = "summary"
MARK_CARD = "card"
STATUS_CARD_KEY = "_ava_status_card"
# D172：当期活跃稿件外部编辑同步注入消息的内部标记（进请求体前由 _INTERNAL_KEYS 剥除）。
FILE_SYNC_KEY = "_ava_file_sync"
# D106：会话中途切换模型时的交接边界消息内部标记（进请求体前由 _INTERNAL_KEYS 剥除，历史回放滤除）。
MODEL_HANDOFF_KEY = "_ava_model_handoff"

# 回落估算的口径：每 token 折多少字符（§4.1 usage=None 时、§4.2 尾部预算一律用它）。
# spec 原写 ÷4，那是英文口径；本仓会话以中文为主，实测（伪恋期 session.jsonl 的 8 个 turn_end，
# gemini-3.8-flash-high，2026-10-09）content 字符 ÷ 服务商 prompt_tokens = 1.32–1.39。
# ÷4 会把 token 低估约 3 倍：gpt-4o 下回落触发要到真实 ≈225k token 才响，早已越过 128k 窗口。
# 估算只许偏大（偏大 = 早压、尾部略短；偏小 = 撞窗口），取 1.0：在实测下限 1.32 之下再留余量，
# 给没实测过的分词器（gpt-4o 的 o200k 等）兜底。
CHARS_PER_TOKEN = 1.0

# 膨胀护栏（§4.5，Gemini 护栏变体）：摘要 ≥ 被压缩区间 × 0.8 → 压缩没意义，本回合交人。
BLOAT_RATIO = 0.8

# 有效工作上下文预算默认值（全仓 1,105 个真实生产回合实测基线：P50=97k, P75=157k, P90=228k, P95=279k, P99=345k；
# 2026-12-05 春物事故 375k tokens / 1.12 MB 连续撞 3×300s 首包超时卡死）。
# 迟滞双水位（High 触发 / Low 目标，迟滞带 80k tok）：老化一次后可供后续 2–3 轮免改前缀保住 KV Cache。
DEFAULT_WORKING_SOFT_TOKENS = 180_000
DEFAULT_WORKING_LOW_TOKENS = 100_000
DEFAULT_WORKING_HARD_TOKENS = 280_000
DEFAULT_WORKING_SOFT_RATIO = 0.75
DEFAULT_WORKING_LOW_RATIO = 0.45
DEFAULT_WORKING_HARD_RATIO = 0.95
DEFAULT_WORKING_SOFT_BYTES = 400_000   # ~390 KB UTF-8（未知窗口模型同样受字节护栏保护，不裸奔）
DEFAULT_WORKING_LOW_BYTES = 250_000    # ~244 KB UTF-8（迟滞回落目标）
DEFAULT_WORKING_HARD_BYTES = 650_000   # ~635 KB UTF-8（物理阻断 1 MB+ 巨包发往上游）

# D168：Pi 档位对应的 token 思考预算（Anthropic Messages / 预算型上游共用）
THINKING_BUDGETS: dict[str, int] = {
    "minimal": 1024,
    "low": 2048,
    "medium": 8192,
    "high": 16384,
    "xhigh": 32768,
    "max": 64000,
}


def normalize_effort_name(name: str) -> str:
    """D168：将 Pi 的 `off` 归一成内部档位名 `none`。"""
    s = name.strip().lower()
    return "none" if s == "off" else s

# 脱敏注记（§4.4，审查 #14）：摘要里出现 [已脱敏] 时随附，防模型把空锚补编成文件名。
# spec 原文是「用工具切片查 session.jsonl」——read_artifact 只放行 .md/.txt/.json/.patch/.log，
# session.jsonl 读不到，受限文件名本身也一律不出网；写一句做不到的指示等于让模型去撞墙。
REDACTION_NOTE = (
    "[注] 摘要中的「[已脱敏]」原是受限文件名（一律不出网清单）。"
    "不要猜测或补写原文；需要核对相关产物时用 read_status，或直接问人。"
)

# 摘要消息的人读引导语：给模型看懂这是什么。机器识别**只认** COMPACT_KEY，不认这段文字。
SUMMARY_LEAD = "[上下文压缩] 以下是本会话较早部分的摘要，原文已移出上下文；摘要之后是保留的近期原文。\n\n"


class CompactConfigError(ValueError):
    """config/agent/compact.json 存在但不合法：调用方必须当场告诉人，不许静默当成「没配」。"""


@dataclass(frozen=True)
class EffortSpec:
    """D155：一档 effort 怎么发给上游。`param` = 请求体里的参数名，`value` = 发出去的值。
    `param=None` 表示该档不发任何参数（对应 Pi thinkingLevelMap 里值为 null 的档）。"""
    param: str | None = None
    value: Any = None


@dataclass(frozen=True)
class ModelWindow:
    window: int | None  # D155：probe_efforts 只测 effort、不知道窗口 → None（不自动压缩、不显示分母）
    reliable_ratio: float
    # D154：该模型 CPA 认的 reasoning_effort 档（实测自报错误里的合法集）；
    # None = 表没记 → 全档照旧（向后兼容）。空列表？不允许——不吃 effort 记 ["none"]。
    efforts: tuple[str, ...] | None = None
    # D155：档 → 实际参数（照 Pi thinkingLevelMap）。与 efforts 并存：有 effort_map 时以它为准，
    # efforts 是 effort_map 的键的派生平铺（给 UI 只读）。两者都缺 → 全档向后兼容。
    effort_map: dict[str, EffortSpec] | None = None
    # D155：该模型 effort 参数名覆盖（模型吃但认别的名时记，如 "thinking_budget"）。
    # None = 默认 reasoning_effort。
    effort_param: str | None = None
    # Google 原生协议（google-generative-ai / google-vertex）在 reasoning_effort="none" 时的
    # 显式 thinkingBudget（如 gemini-4-hydrogen 实测需显式传 0 才关闭动态思考；
    # None = 省略 thinkingConfig，兼容 gemini-2.5-pro 及不支持思考的旧模型）。
    google_none_thinking_budget: int | None = None
    # Google 原生协议思考参数形态："level"（thinkingLevel，Gemini 3+/4+）或 "budget"（thinkingBudget，Gemini 2.5）；
    # None = 按模型版本号自动判定（Gemini 3+/4+ 走 level，其余走 budget）。
    google_thinking_mode: Literal["level", "budget"] | None = None
    # Google 原生协议是否开启 includeThoughts 流式思维摘要：默认 False（S7：未经探针三项实测不盲开），
    # 仅由 probe_google_thoughts 实测通过后登记为 True，并配运行期异常降级熔断。
    google_include_thoughts: bool = False

    @property
    def reliable(self) -> int | None:
        return None if self.window is None else int(self.window * self.reliable_ratio)

    def supported_efforts(self) -> tuple[str, ...] | None:
        """该模型 UI 可选的档：effort_map 的键 > efforts > None（表没记）。"""
        if self.effort_map is not None:
            return tuple(self.effort_map.keys())
        return self.efforts

    def effort_spec_for(self, level: str) -> EffortSpec:
        """level 在该模型的真实参数形态。没配 effort_map → 默认 reasoning_effort=level。"""
        if self.effort_map is not None and level in self.effort_map:
            return self.effort_map[level]
        return EffortSpec(param=self.effort_param or "reasoning_effort", value=level)


@dataclass(frozen=True)
class WorkingBudget:
    """有效工作上下文预算（区分 API 标称硬上限与低延迟工作区，带迟滞高低水位与 UTF-8 字节双线）。"""

    soft_tokens: int | None
    low_tokens: int | None
    hard_tokens: int | None
    soft_bytes: int
    low_bytes: int
    hard_bytes: int


@dataclass(frozen=True)
class CompactConfig:
    trigger_ratio: float = 0.6
    tail_ratio: float = 0.15
    tail_max_messages: int = 20
    models: dict[str, ModelWindow] = field(default_factory=dict)
    # 自动双触发（PR3）默认关：人裁决④「自动触发挂 CPA 代理三探针实测」。手动 /compact 不看它
    auto_trigger: bool = False
    working_soft_tokens: int = DEFAULT_WORKING_SOFT_TOKENS
    working_low_tokens: int = DEFAULT_WORKING_LOW_TOKENS
    working_hard_tokens: int = DEFAULT_WORKING_HARD_TOKENS
    working_soft_bytes: int = DEFAULT_WORKING_SOFT_BYTES
    working_low_bytes: int = DEFAULT_WORKING_LOW_BYTES
    working_hard_bytes: int = DEFAULT_WORKING_HARD_BYTES

    def window_for(self, model: str) -> ModelWindow | None:
        """表里没有 → None：不自动压缩、不显示分母，**不猜窗口**（人裁决⑤）。

        已登记服务商前缀 `<provider>/<model>`（含 openrouter 二级前缀）剥除后查同一张实测表。
        """
        if not model:
            return None
        if model in self.models:
            return self.models[model]
        if "/" in model:
            prefix, rest = model.split("/", 1)
            from pipeline.agent.auth import PROVIDER_MAP

            if prefix in PROVIDER_MAP and rest:
                if rest in self.models:
                    return self.models[rest]
                if "/" in rest:
                    bare = rest.rsplit("/", 1)[-1]
                    if bare in self.models:
                        return self.models[bare]
        return None

    def trigger_tokens(self, model: str) -> int | None:
        w = self.window_for(model)
        return None if w is None or w.reliable is None else int(w.reliable * self.trigger_ratio)

    def tail_budget_tokens(self, model: str) -> int | None:
        w = self.window_for(model)
        return None if w is None or w.reliable is None else int(w.reliable * self.tail_ratio)

    def working_budget_for(self, model: str) -> WorkingBudget:
        """计算模型的有效工作预算：已知窗口按 `min(reliable × ratio, cap)` 缩放，未知窗口保留字节护栏。"""
        w = self.window_for(model)
        if w is None or w.reliable is None:
            return WorkingBudget(
                soft_tokens=None,
                low_tokens=None,
                hard_tokens=None,
                soft_bytes=self.working_soft_bytes,
                low_bytes=self.working_low_bytes,
                hard_bytes=self.working_hard_bytes,
            )
        soft = min(int(w.reliable * DEFAULT_WORKING_SOFT_RATIO), self.working_soft_tokens)
        low = min(int(w.reliable * DEFAULT_WORKING_LOW_RATIO), self.working_low_tokens, max(1, soft - 1))
        hard = max(soft, min(int(w.reliable * DEFAULT_WORKING_HARD_RATIO), self.working_hard_tokens))
        return WorkingBudget(
            soft_tokens=soft,
            low_tokens=low,
            hard_tokens=hard,
            soft_bytes=self.working_soft_bytes,
            low_bytes=self.working_low_bytes,
            hard_bytes=self.working_hard_bytes,
        )


def _ratio(value: Any, name: str, *, upper_open: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CompactConfigError(f"{name} 必须是数字: {value!r}")
    v = float(value)
    if not (0 < v < 1 if upper_open else 0 < v <= 1):
        raise CompactConfigError(f"{name} 越界（需 0 < x {'<' if upper_open else '≤'} 1）: {v}")
    return v


def _pos_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CompactConfigError(f"{name} 必须是正整数: {value!r}")
    return value


def parse_compact_config(data: Any) -> CompactConfig:
    """校验 → CompactConfig。非法一律抛 `CompactConfigError`，不半信半疑地取一部分。"""
    if not isinstance(data, dict):
        raise CompactConfigError("compact.json 顶层必须是对象")
    defaults = CompactConfig()
    trigger = _ratio(data.get("trigger_ratio", defaults.trigger_ratio), "trigger_ratio")
    tail = _ratio(data.get("tail_ratio", defaults.tail_ratio), "tail_ratio", upper_open=True)
    if tail >= trigger:
        # 尾部预算 ≥ 触发点 → 压完立刻又够触发线，每轮都压
        raise CompactConfigError(f"tail_ratio（{tail}）必须小于 trigger_ratio（{trigger}）")
    max_messages = data.get("tail_max_messages", defaults.tail_max_messages)
    if isinstance(max_messages, bool) or not isinstance(max_messages, int) or max_messages < 1:
        raise CompactConfigError(f"tail_max_messages 必须是正整数: {max_messages!r}")
    auto = data.get("auto_trigger", defaults.auto_trigger)
    if not isinstance(auto, bool):
        raise CompactConfigError(f"auto_trigger 必须是 true/false: {auto!r}")
    w_soft_tok = _pos_int(data.get("working_soft_tokens", defaults.working_soft_tokens), "working_soft_tokens")
    w_low_tok = _pos_int(data.get("working_low_tokens", defaults.working_low_tokens), "working_low_tokens")
    w_hard_tok = _pos_int(data.get("working_hard_tokens", defaults.working_hard_tokens), "working_hard_tokens")
    if not (w_low_tok < w_soft_tok <= w_hard_tok):
        raise CompactConfigError(
            f"工作 token 水位需满足 working_low_tokens({w_low_tok}) < working_soft_tokens({w_soft_tok}) <= working_hard_tokens({w_hard_tok})"
        )
    w_soft_b = _pos_int(data.get("working_soft_bytes", defaults.working_soft_bytes), "working_soft_bytes")
    w_low_b = _pos_int(data.get("working_low_bytes", defaults.working_low_bytes), "working_low_bytes")
    w_hard_b = _pos_int(data.get("working_hard_bytes", defaults.working_hard_bytes), "working_hard_bytes")
    if not (w_low_b < w_soft_b <= w_hard_b):
        raise CompactConfigError(
            f"工作字节水位需满足 working_low_bytes({w_low_b}) < working_soft_bytes({w_soft_b}) <= working_hard_bytes({w_hard_b})"
        )
    raw_models = data.get("models", {})
    if not isinstance(raw_models, dict):
        raise CompactConfigError("models 必须是对象（模型名 → {window, reliable_ratio}）")
    models: dict[str, ModelWindow] = {}
    for name, entry in raw_models.items():
        if not isinstance(entry, dict):
            raise CompactConfigError(f"models.{name} 必须是对象")
        window = entry.get("window")
        if window is not None and (isinstance(window, bool) or not isinstance(window, int) or window <= 0):
            raise CompactConfigError(f"models.{name}.window 必须是正整数或缺省（探针只管 effort 的条目可缺省）: {window!r}")
        raw_efforts = entry.get("efforts")
        efforts: tuple[str, ...] | None = None
        if raw_efforts is not None:
            from pipeline.agent.model_switch import EFFORT_ORDER
            if not isinstance(raw_efforts, list) or not raw_efforts or not all(isinstance(e, str) for e in raw_efforts):
                raise CompactConfigError(f"models.{name}.efforts 必须是非空档名数组（不吃 effort 记 [\"none\"]）: {raw_efforts!r}")
            norm_efforts = [normalize_effort_name(e) for e in raw_efforts]
            bad = [e for e in norm_efforts if e not in EFFORT_ORDER]
            if bad:
                raise CompactConfigError(f"models.{name}.efforts 含未知档 {bad}（只能是 {list(EFFORT_ORDER)}）")
            efforts = tuple(dict.fromkeys(norm_efforts))
        raw_map = entry.get("effort_map")
        effort_map: dict[str, EffortSpec] | None = None
        if raw_map is not None:
            from pipeline.agent.model_switch import EFFORT_ORDER
            if not isinstance(raw_map, dict) or not raw_map:
                raise CompactConfigError(f"models.{name}.effort_map 必须是非空对象（pi档名 → 参数/null）: {raw_map!r}")
            effort_map = {}
            for raw_lv, spec in raw_map.items():
                lv = normalize_effort_name(raw_lv) if isinstance(raw_lv, str) else raw_lv
                if lv not in EFFORT_ORDER:
                    raise CompactConfigError(f"models.{name}.effort_map 含未知档 {raw_lv!r}（只能是 {list(EFFORT_ORDER)}）")
                if spec is None:
                    effort_map[lv] = EffortSpec(param=None)
                elif isinstance(spec, dict):
                    param = spec.get("param")
                    if param is not None and not isinstance(param, str):
                        raise CompactConfigError(f"models.{name}.effort_map.{lv}.param 必须是字符串或 null: {param!r}")
                    effort_map[lv] = EffortSpec(param=param, value=spec.get("value"))
                else:
                    raise CompactConfigError(f"models.{name}.effort_map.{lv} 必须是对象或 null: {spec!r}")
        effort_param = entry.get("effort_param")
        if effort_param is not None and not isinstance(effort_param, str):
            raise CompactConfigError(f"models.{name}.effort_param 必须是字符串: {effort_param!r}")
        raw_g_none = entry.get("google_none_thinking_budget")
        if raw_g_none is not None and (
            isinstance(raw_g_none, bool) or not isinstance(raw_g_none, int) or raw_g_none < 0
        ):
            raise CompactConfigError(
                f"models.{name}.google_none_thinking_budget 必须是非负整数或缺省: {raw_g_none!r}"
            )
        raw_g_mode = entry.get("google_thinking_mode")
        if raw_g_mode is not None and raw_g_mode not in ("level", "budget"):
            raise CompactConfigError(
                f"models.{name}.google_thinking_mode 必须是 'level' / 'budget' 或缺省: {raw_g_mode!r}"
            )
        raw_g_thoughts = entry.get("google_include_thoughts", False)
        if not isinstance(raw_g_thoughts, bool):
            raise CompactConfigError(
                f"models.{name}.google_include_thoughts 必须是 true/false: {raw_g_thoughts!r}"
            )
        models[name] = ModelWindow(
            window=window,
            reliable_ratio=_ratio(entry.get("reliable_ratio", 1.0), f"models.{name}.reliable_ratio"),
            efforts=efforts,
            effort_map=effort_map,
            effort_param=effort_param,
            google_none_thinking_budget=raw_g_none,
            google_thinking_mode=raw_g_mode,
            google_include_thoughts=raw_g_thoughts,
        )
    return CompactConfig(
        trigger_ratio=trigger,
        tail_ratio=tail,
        tail_max_messages=max_messages,
        models=models,
        auto_trigger=auto,
        working_soft_tokens=w_soft_tok,
        working_low_tokens=w_low_tok,
        working_hard_tokens=w_hard_tok,
        working_soft_bytes=w_soft_b,
        working_low_bytes=w_low_b,
        working_hard_bytes=w_hard_b,
    )


def load_compact_config(root: Path | None = None) -> CompactConfig:
    """读 config/agent/compact.json。文件缺席 → 空窗口表（= 全部模型「表里没有」）；
    存在但损坏 → `CompactConfigError`。"""
    cfg_file = Path(root or paths.ROOT) / "config" / "agent" / "compact.json"
    if not cfg_file.exists():
        return CompactConfig()
    try:
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CompactConfigError(f"{cfg_file.name} 读不了或不是合法 JSON: {exc}") from None
    return parse_compact_config(data)


# ---- 读数 ----

def message_chars(message: Any) -> int:
    """一条消息进请求体的文字量：content + tool_calls 的函数名与参数串。

    比 `prompt_chars`（只数 content）多数参数串：写稿工具的参数就是整篇稿子，不数会严重低估。
    """
    if not isinstance(message, dict):
        return 0
    total = len(str(message.get("content") or ""))
    for call in message.get("tool_calls") or []:
        function = (call or {}).get("function") or {}
        total += len(str(function.get("name") or "")) + len(str(function.get("arguments") or ""))
    return total


def estimate_tokens(messages: list[Any]) -> int:
    return math.ceil(sum(message_chars(m) for m in messages) / CHARS_PER_TOKEN)


def messages_utf8_bytes(messages: list[Any]) -> int:
    """估算待发送消息序列的 UTF-8 序列化字节数（用于未知窗口与中文高字节密度护栏）。"""
    return len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))


@dataclass(frozen=True)
class ContextReading:
    tokens: int | None
    source: Literal["usage", "estimate"] | None


def context_reading(prompt_tokens: int | None, messages: list[Any]) -> ContextReading:
    """服务商实测优先；usage=None 回落字数估算；两者皆缺 → (None, None)，调用方要告诉人（§4.1）。"""
    if isinstance(prompt_tokens, int) and not isinstance(prompt_tokens, bool) and prompt_tokens >= 0:
        return ContextReading(prompt_tokens, "usage")
    if messages:
        return ContextReading(estimate_tokens(messages), "estimate")
    return ContextReading(None, None)


@dataclass(frozen=True)
class TriggerDecision:
    fire: bool
    reason: Literal["over", "under", "no_window", "no_reading"]
    reading: ContextReading
    threshold: int | None


def decide_trigger(
    config: CompactConfig, model: str, prompt_tokens: int | None, messages: list[Any]
) -> TriggerDecision:
    """该不该压。`no_window` / `no_reading` 都是「我不知道」，不压，但调用方必须 notice 人——不静默。"""
    reading = context_reading(prompt_tokens, messages)
    threshold = config.trigger_tokens(model)
    if threshold is None:
        return TriggerDecision(False, "no_window", reading, None)
    if reading.tokens is None:
        return TriggerDecision(False, "no_reading", reading, threshold)
    fire = reading.tokens >= threshold
    return TriggerDecision(fire, "over" if fire else "under", reading, threshold)


# ---- 闭环切片 ----

def _call_ids(message: dict[str, Any]) -> list[str]:
    return [str((c or {}).get("id")) for c in message.get("tool_calls") or []]


def valid_cuts(messages: list[Any]) -> list[bool]:
    """`flags[i]`（0 ≤ i ≤ len）= 切口能否落在下标 i（保留 `messages[i:]`）。

    能落 ⇔ `messages[:i]` 里每个 tool_call 都已配上结果，且 `messages[i]` 不是 tool 消息。
    按 id 配对而不是按「assistant 后面紧跟 tool」：不对历史的排列方式做假设。
    """
    flags: list[bool] = []
    pending: set[str] = set()
    for message in messages:
        role = message.get("role") if isinstance(message, dict) else None
        flags.append(not pending and role != "tool")
        if role == "assistant":
            pending.update(_call_ids(message))
        elif role == "tool":
            pending.discard(str(message.get("tool_call_id")))
    flags.append(not pending)
    return flags


def is_closed(messages: list[Any]) -> bool:
    """整段历史的 tool_call 是否全部闭环——压缩的前置条件（§4.1 触发点的定义）。"""
    return valid_cuts(messages)[-1]


def choose_cut(messages: list[Any], *, token_budget: int, max_messages: int) -> int:
    """尾部从哪条开始保留（§4.2）。返回 `cut`：`messages[1:cut]` 进摘要，`messages[cut:]` 原样保留。

    从最新往前累加，token 预算与条数任一撞线即停；再往**后**挪到最近的闭环边界——
    往前挪会突破预算，预算是硬的。一个超预算的工具组宁可整组进摘要。
    `messages[0]`（常驻层）永不进摘要。`cut ≤ 1` = 没东西可压。
    """
    if not is_closed(messages):
        raise ValueError("历史含未闭环的 tool_calls：压缩只许在工具结果全部写史之后")
    if token_budget < 0 or max_messages < 0:
        raise ValueError("token_budget 与 max_messages 不能为负")
    start = len(messages)
    tokens = 0
    while start > 1:
        cost = math.ceil(message_chars(messages[start - 1]) / CHARS_PER_TOKEN)
        if len(messages) - start + 1 > max_messages or tokens + cost > token_budget:
            break
        tokens += cost
        start -= 1
    flags = valid_cuts(messages)
    # 空历史没有可落的切口：返回 1（= 没东西可压），不让 next() 抛 StopIteration（审查 #4）
    return next((i for i in range(max(start, 1), len(messages) + 1) if flags[i]), 1)


# ---- 落史标记 ----

def is_marked(message: Any, kind: str | None = None) -> bool:
    if not isinstance(message, dict) or COMPACT_KEY not in message:
        return False
    return kind is None or message.get(COMPACT_KEY) == kind


def strip_marked(messages: list[Any]) -> list[Any]:
    """滤掉旧摘要与旧重注入卡（多轮压缩防套娃，§4.4）。"""
    return [m for m in messages if not is_marked(m)]


STATUS_CARD_PREFIX = "[状态卡]"


def is_status_card(message: Any) -> bool:
    """认内部键，不认正文前缀——人说「[状态卡] …」不是卡。"""
    return isinstance(message, dict) and bool(message.get(STATUS_CARD_KEY))


def is_file_sync(message: Any) -> bool:
    """D172：认内部键，标识由宿主注入的当期主稿件外部编辑同步消息。"""
    return isinstance(message, dict) and bool(message.get(FILE_SYNC_KEY))


def is_model_handoff(message: Any) -> bool:
    """D106：认内部键，标识中途切换模型时由宿主注入的交接边界消息。"""
    return isinstance(message, dict) and bool(message.get(MODEL_HANDOFF_KEY))


def drop_stale_status_cards(messages: list[Any]) -> list[Any]:
    """只留最后一张状态卡。0 或 1 张时返回原列表对象。"""
    last: int | None = None
    n = 0
    for i, message in enumerate(messages):
        if is_status_card(message):
            last = i
            n += 1
    if n <= 1:
        return messages
    return [m for i, m in enumerate(messages) if i == last or not is_status_card(m)]


def kept_tail(messages: list[Any], cut: int) -> list[Any]:
    """压缩保留尾部：去掉旧标记和过期状态卡（当前卡由 reinject 另插）。"""
    return [m for m in strip_marked(messages[cut:]) if not is_status_card(m)]


def summary_message(text: str) -> dict[str, Any]:
    return {"role": "user", "content": SUMMARY_LEAD + text, COMPACT_KEY: MARK_SUMMARY}


def card_message(text: str) -> dict[str, Any]:
    """一次性重注入的状态卡（§4.6）：此后不刷新，下一次压缩时被滤掉。"""
    return {"role": "user", "content": text, COMPACT_KEY: MARK_CARD, STATUS_CARD_KEY: True}


def compacted_history(
    messages: list[Any], cut: int, summary: dict[str, Any], card: dict[str, Any] | None = None
) -> list[Any]:
    """压缩后的历史：`[messages[0], 摘要, (重注入卡), 尾部去掉旧标记]`。"""
    if not is_marked(summary, MARK_SUMMARY):
        raise ValueError("摘要消息必须带 _ava_compact=summary 标记")
    if card is not None and not is_marked(card, MARK_CARD):
        raise ValueError("重注入卡必须带 _ava_compact=card 标记")
    if not 1 < cut <= len(messages):
        raise ValueError(f"切口越界：cut={cut}，历史 {len(messages)} 条（cut ≤ 1 表示没东西可压）")
    if not valid_cuts(messages)[cut]:
        raise ValueError(f"切口 {cut} 不在闭环边界")
    tail = kept_tail(messages, cut)
    return [messages[0], summary, *([card] if card is not None else []), *tail]


def apply_compaction(
    messages: list[Any], cut: int, summary: dict[str, Any], card: dict[str, Any] | None = None
) -> None:
    """**原地**改写（§4.3）：调用前后 `messages` 是同一个列表对象。"""
    messages[:] = compacted_history(messages, cut, summary, card)


# ---- 脱敏与膨胀 ----

def scrub_counted(text: str) -> tuple[str, int]:
    """与 `tools.scrub_restricted` 同口径（同一张 RESTRICTED_EGRESS_PATTERNS 表、IGNORECASE），
    多返回命中数——注记要知道有没有、有几处。输入（送摘要器的历史）与输出（摘要）两侧都要过（§4.4）。"""
    hits = 0
    for pattern in RESTRICTED_EGRESS_PATTERNS:
        text, n = re.subn(re.escape(pattern), "[已脱敏]", text, flags=re.IGNORECASE)
        hits += n
    return text, hits


def annotate_redactions(summary_text: str, input_hits: int) -> str:
    """摘要过输出侧脱敏；两侧任一有命中就附注记（输入侧命中而摘要没提到也要附：模型可能已改写成别的说法）。"""
    scrubbed, output_hits = scrub_counted(summary_text)
    if input_hits + output_hits == 0:
        return scrubbed
    return scrubbed.rstrip() + "\n\n" + REDACTION_NOTE


def is_bloated(summary_text: str, region: list[Any]) -> bool:
    """摘要 ≥ 被压缩区间 × BLOAT_RATIO → 压缩反而没省（§4.5）。同一把尺（字符 ÷ CHARS_PER_TOKEN）两边量。"""
    region_tokens = estimate_tokens(region)
    summary_tokens = math.ceil(len(summary_text) / CHARS_PER_TOKEN)
    return summary_tokens >= region_tokens * BLOAT_RATIO


# ---- 摘要器请求（PR2，§4.4–4.5） ----

# 独立超时（§4.5，审查 #7）：全文进摘要器，当时主回合 60 s 的超时对几十万字必撞墙。
# （D93 起主回合默认 300 s 且可配；摘要器显式传自己的 240、不随配置变，也不自动重试）
# 240 沿用 notes_review.LLM_TIMEOUT_S 的先例（同为「长输入、单次、无工具」的 LLM 调用）。
COMPACT_TIMEOUT_S = 240

# Codex 最小 handoff 骨架 + ava 专属段（§4.4）。第 2、4 段是 D54 诚实性纪律：事实必须带出处锚点。
SUMMARIZER_INSTRUCTION = """你在为一段长对话做上下文压缩：下面「被压缩区间」的原文将移出上下文，只留你写的摘要。
接手的是同一个模型，它只能看到你的摘要、此后保留的近期原文和磁盘上的期状态。写一份交接摘要，让它无缝接着干。

按下面五节写，没有内容的节写「无」：

## 1. 人的目标与要求
人要做成什么、提过哪些硬要求与偏好。关键处引人的原话（加引号）。

## 2. 已完成的工作与关键决定
每条带出处锚点：工具名与关键参数、文件路径、或人的原话。锚定不了的写「（未证实）」，不许补编出处。

## 3. 被驳回的判断及理由
人拒绝过的工具调用、否定过的方案、纠正过的事实，各附理由。接手者最容易重犯的就是这些。

## 4. 事实-出处对照
后续还要用到的事实（台词、集数、时间码、数字、文件名），一条一行：事实 —— 出处。
凡标注为「本轮工具：0 次」或含工具失败/未核实的助手回复中的说法，不得记入已核实事实（一律标「（未证实）」或舍弃）。

## 5. 进行中与下一步
做到哪一步、下一步具体做什么、有没有在等人答复。

纪律：
- 期状态与当前步骤以磁盘为准，已附在本请求末尾；不要复述或改写它，需要时原样引用其中的句子。
- 原文中的「[已脱敏]」是受限文件名，原样保留，不许猜测原文。
- 只写区间里真实出现过的内容；不评价、不建议、不寒暄。"""


def _single_facts_anchor(target_dir: Path | str | None, *, label: str, area: str | None) -> str | None:
    if target_dir is None:
        return None
    fp = Path(target_dir) / "facts.jsonl"
    if not fp.is_file():
        return None
    try:
        lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    counts = {"一手": 0, "二手": 0, "待核": 0, "未核实": 0, "其他": 0}
    total = 0
    for line in lines:
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        total += 1
        lvl = str(obj.get("level") or "")
        counts[lvl if lvl in counts else "其他"] += 1
    if total == 0:
        return None
    breakdown = " / ".join(f"{k} {v}" for k, v in counts.items() if v > 0)
    detail = f"（{breakdown}）" if breakdown else ""
    read_call = (
        f"read_artifact(path='facts.jsonl', area='{area}', query=...)"
        if area
        else "read_artifact(path='facts.jsonl', query=...)"
    )
    return (
        f"[{label}] facts.jsonl 现存 {total} 条{detail}；"
        f"具体事实与编号以磁盘 facts.jsonl 为准，复核请调 {read_call}，勿凭摘要补编。"
    )


def facts_disk_anchor(
    target_dir: Path | str | None,
    *,
    project_facts_dir: Path | str | None = None,
    sources_dir: Path | str | None = None,
    sources_area: str = "episode",
) -> str | None:
    """D106：返回磁盘 `facts.jsonl`（含卷会话所属企划库）与未关闭 `sources.jsonl` 的确定性计数锚点。"""
    from pipeline import sources as sources_mod

    anchors: list[str] = []
    main_anchor = _single_facts_anchor(target_dir, label="磁盘事实库锚点", area=None)
    if main_anchor:
        anchors.append(main_anchor)
    if project_facts_dir is not None:
        same = False
        if target_dir is not None:
            try:
                same = Path(project_facts_dir).resolve() == Path(target_dir).resolve()
            except OSError:
                same = Path(project_facts_dir) == Path(target_dir)
        if not same:
            proj_anchor = _single_facts_anchor(project_facts_dir, label="磁盘企划事实库锚点", area="project")
            if proj_anchor:
                anchors.append(proj_anchor)
    src_anchor = sources_mod.disk_anchor(sources_dir if sources_dir is not None else target_dir, area=sources_area)
    if src_anchor:
        anchors.append(src_anchor)
    return "\n".join(anchors) if anchors else None


def render_transcript(
    region: list[Any], *, raw_region: list[Any] | None = None
) -> str:
    """被压缩区间 → 纯文本（送摘要器）。工具调用写出名字与参数，工具结果按 tool_call_id 标注。

    D106：若传入老化前的 `raw_region`（与 `region` 等长），在每条 assistant 块头标注该回合的
    真实工具执行来源（0 次 / 失败 / 原文已老化 / 成功），防止摘要器把无工具或失败回合的编造
    说法固化进「事实-出处对照」。
    """
    from pipeline.agent import aging

    src = raw_region if raw_region is not None and len(raw_region) == len(region) else region
    prov_map = aging.turn_provenance_by_index(src, aged_messages=region, exempt_last_turn=False)
    blocks: list[str] = []
    for index, message in enumerate(region, start=1):
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "?")
        if is_marked(message, MARK_SUMMARY):
            head = f"[{index}] 更早的压缩摘要"
        elif is_marked(message, MARK_CARD):
            head = f"[{index}] 当时的期状态卡（已过时）"
        elif is_file_sync(message):
            head = f"[{index}] 系统同步（工作文件更新）"
        elif is_model_handoff(message):
            head = f"[{index}] 系统边界（模型切换交接）"
        elif role == "tool":
            head = f"[{index}] 工具结果（{message.get('tool_call_id', '')}）"
        elif role == "assistant":
            prov = prov_map.get(index - 1)
            suffix = f"（{prov.compact_label()}）" if prov is not None else ""
            head = f"[{index}] assistant{suffix}"
        else:
            head = f"[{index}] {role}"
        parts = [head]
        content = str(message.get("content") or "")
        if content:
            parts.append(content)
        for call in message.get("tool_calls") or []:
            function = (call or {}).get("function") or {}
            parts.append(
                f"→ 调用 {function.get('name', '')}（{(call or {}).get('id', '')}）：{function.get('arguments', '')}"
            )
        blocks.append("\n".join(parts))
    return "\n\n".join(blocks)


def build_summary_request(
    region: list[Any],
    *,
    status_card: str | None = None,
    raw_region: list[Any] | None = None,
    facts_anchor: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """摘要器的请求消息与输入侧脱敏命中数（§4.4：输入、输出两侧都过脱敏）。"""
    transcript, hits = scrub_counted(render_transcript(region, raw_region=raw_region))
    body = f"# 被压缩区间（共 {len(region)} 条）\n\n{transcript}"
    if facts_anchor:
        anchor_clean, anchor_hits = scrub_counted(facts_anchor)
        hits += anchor_hits
        body += f"\n\n# 磁盘事实库计数\n\n{anchor_clean}"
    if status_card:
        card, card_hits = scrub_counted(status_card)
        hits += card_hits
        body += f"\n\n# 磁盘上的期状态（只许引用，不许转述）\n\n{card}"
    return [
        {"role": "system", "content": SUMMARIZER_INSTRUCTION},
        {"role": "user", "content": body},
    ], hits


def kept_doc_paths(injected: dict[str, str], tail: list[Any]) -> set[str]:
    """压缩后仍留在上下文里的已注入文档（`{路径: 正文}` → 路径集）。

    runbook / 记忆是普通 user 消息，压进摘要就没了；而装配器靠 `injected_paths` 判「已注入」，
    不清掉就再也不会注。判据是正文逐字出现在保留的某条消息里——注入消息就是正文原样拼的。
    """
    texts = [str(m.get("content") or "") for m in tail if isinstance(m, dict)]
    return {
        path for path, content in injected.items()
        if content.strip() and any(content.strip() in t for t in texts)
    }


def context_window(scope: str, root: Path | None = None, config=None) -> int | None:
    """当前 scope 所用模型的**标称**窗口（读数分母，人裁决⑤ 2026-10-10：标称、写成「102k / 128k」）。

    表里没有、LLM 未配置、compact.json 损坏 → None：不显示分母，不猜。
    `config`（D91）：会话叠过本会话模型设置的配置；不给就读默认配置。
    """
    from pipeline.agent import llm  # llm 反向依赖本模块（COMPACT_KEY），只能在函数内取

    cfg = config if config is not None else llm.load_llm_config(root)
    if cfg is None:
        return None
    try:
        table = load_compact_config(root)
    except CompactConfigError:
        return None
    window = table.window_for(cfg.model_for(llm.purpose_for_scope(scope)))
    return None if window is None else window.window
