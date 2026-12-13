"""工具结果老化（D65，spec `docs/dev/plans/2026-10-10-tool-result-aging-spec.md`）。

**请求时纯函数投影**：发给模型前，把「上一用户回合及更早」且超过阈值的 tool 消息正文
替换为占位摘要；`session.jsonl` 与内存中的 `convo` 一字不动（日志即事实，全文可重读）。
compact.py 同款的「纯函数层只管算」纪律：本模块不碰会话对象、不写盘、不发请求。
"""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pipeline.agent.compact import (
    COMPACT_KEY,
    FILE_SYNC_KEY,
    MODEL_HANDOFF_KEY,
    STATUS_CARD_KEY,
    message_chars,
)

# 阈值（spec §3.3）：2026-10-10 全量 session.jsonl 实测（含全部 sid、排除回滚消息）——
# 91 条 tool 消息，中位数 319 字符、P90 = 2,666；>4000 的恰 5 条（5.5%）占 67.8% 字符体量。
# 4000 落在 P90 与 P99 之间，恰好只切顶部 5%，常规检索/状态结果（≤3k）一律不碰。
AGED_TOOL_MAX_CHARS = 4_000

# 占位保留的原文头部（spec §3.2）：现存 7 类工具结果全是 `{"ok":…, "result":{…}}` JSON，
# `path`/`query`/`argv` 都在前 ~120 字符内，300 盖住身份区；再大就失去瘦身意义。
AGE_HEAD_CHARS = 300

# D172：跨回合保鲜的活跃主稿件单文件字符上限（80,000 字符）。
# 2026-12-04 实测超长企划卷 03-破晓淬火（214 段）的 02-script.md 序列化后约 27,300 字符；
# 80,000 字符可覆盖至 400+ 段长篇稿件，同时阻止 127K–200K 的 facts.jsonl 等巨型参考库常驻。
PINNED_TOOL_MAX_CHARS = 80_000

# D172：已知模型窗口时，跨回合保鲜主稿件最多占用窗口的 25%（如 128k → 32k 字符，1M → 80k 封顶）。
PINNED_WINDOW_RATIO = 0.25

_SLICE_ARG_KEYS = ("segments", "start_line", "end_line", "query")


def pinned_budget_chars(model_window: int | None) -> int:
    """D172：当前模型允许跨回合保鲜的活跃主稿件单文件字符上限（纯函数）。"""
    if model_window is None or model_window <= 0:
        return PINNED_TOOL_MAX_CHARS
    return min(PINNED_TOOL_MAX_CHARS, int(model_window * PINNED_WINDOW_RATIO))


def _wrapup_key() -> str:
    """收尾指令的内部标记，权威定义在 llm.py（§3.4：与 `_TIER_KEY`/`COMPACT_KEY` 同一先例）。

    llm 反向依赖本模块（`age_tool_results`），只能在函数内取（同 compact.py 取 llm 的先例）。
    """
    from pipeline.agent import llm

    return llm.WRAPUP_KEY


def _steer_key() -> str:
    """D79 排队消息的内部标记（同上，权威定义在 llm.py）。"""
    from pipeline.agent import llm

    return llm.STEER_KEY


def _tool_calls_meta_by_tool_index(
    messages: list[Any], limit: int | None = None
) -> dict[int, tuple[str, dict[str, Any]]]:
    """按消息顺向扫描，为每条 `tool` 消息绑定紧邻此前最近一次同名 `tool_call_id` 的 `(工具名, 参数)`。

    Google Gemini 等协议每步都从 `call_gemini_1` 起分配 ID；全局字典覆盖会让后续步骤或回合的
    `call_gemini_1` 回溯篡改早期回合的工具名、参数与出处标签，击穿 KV Cache 前缀。
    顺向按消息下标绑定保证 `by_idx[i]` 仅依赖 `messages[:i]`，绝不受后续消息影响。
    """
    end = len(messages) if limit is None else min(len(messages), max(0, limit))
    seen: dict[str, tuple[str, dict[str, Any]]] = {}
    by_idx: dict[int, tuple[str, dict[str, Any]]] = {}
    for i in range(end):
        message = messages[i]
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls") or []:
            call_id = str((call or {}).get("id") or "")
            fn = (call or {}).get("function") or {}
            name = fn.get("name")
            if not (call_id and name):
                continue
            raw_args = fn.get("arguments")
            parsed: dict[str, Any] = {}
            if isinstance(raw_args, dict):
                parsed = raw_args
            elif isinstance(raw_args, str) and raw_args.strip():
                try:
                    loaded = json.loads(raw_args)
                    if isinstance(loaded, dict):
                        parsed = loaded
                except json.JSONDecodeError:
                    pass
            seen[call_id] = (str(name), parsed)
        if message.get("role") == "tool":
            call_id = str(message.get("tool_call_id") or "")
            if call_id and call_id in seen:
                by_idx[i] = seen[call_id]
    return by_idx


def _tool_calls_meta(messages: list[Any]) -> dict[str, tuple[str, dict[str, Any]]]:
    """`tool_call_id → (工具名, 解析后的参数字典)`：扫描 assistant 消息的 tool_calls 建映射。"""
    meta: dict[str, tuple[str, dict[str, Any]]] = {}
    for message in messages:
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls") or []:
            call_id = str((call or {}).get("id") or "")
            fn = (call or {}).get("function") or {}
            name = fn.get("name")
            if not (call_id and name):
                continue
            raw_args = fn.get("arguments")
            parsed: dict[str, Any] = {}
            if isinstance(raw_args, dict):
                parsed = raw_args
            elif isinstance(raw_args, str) and raw_args.strip():
                try:
                    loaded = json.loads(raw_args)
                    if isinstance(loaded, dict):
                        parsed = loaded
                except json.JSONDecodeError:
                    pass
            meta[call_id] = (str(name), parsed)
    return meta


def _is_sliced_read_args(args: dict[str, Any]) -> bool:
    return any(args.get(k) is not None for k in _SLICE_ARG_KEYS)


def _read_artifact_full_path(content: str, args: dict[str, Any]) -> str | None:
    """解析全量 `read_artifact` 成功结果中的规范文件路径；切片/截断/失败/非 JSON 一律返回 None。"""
    if _is_sliced_read_args(args):
        return None
    try:
        obj = json.loads(content)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict) or obj.get("ok") is not True:
        return None
    result = obj.get("result")
    if not isinstance(result, dict):
        return None
    if result.get("sliced") or result.get("truncated") or result.get("spilled"):
        return None
    path = result.get("path")
    return path if isinstance(path, str) and path else None


def _stale_placeholder(path: str, content: str) -> str:
    """D172：磁盘文件已被外部大幅修改/累计漂移超限时的过期占位串。"""
    head = content[:AGE_HEAD_CHARS]
    n = len(content)
    basename = Path(path).name or path
    return (
        f"[文件已过期｜原 {n} 字符｜磁盘上的 {basename} 已被大幅修改，旧版正文已移出上下文；"
        f"引用原文前请调用 read_artifact（支持 segments / start_line-end_line / query）重新读取]\n{head}"
    )


def _extract_result_dict(content: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(content)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    result = obj.get("result")
    return result if isinstance(result, dict) else None


def _placeholder(tool_name: str | None, content: str) -> str:
    """占位串（spec §3.2 + D172 + 结构化路径指针，按工具分文案）。head = 原文前 300 字符，盖住结果的身份区。"""
    head = content[:AGE_HEAD_CHARS]
    n = len(content)
    res = _extract_result_dict(content)
    if tool_name == "run_pipeline":
        # 执行型：重调 = 重新执行命令（tts run 实测单次可达 1500s，回合级判重挡不住跨回合重放），
        # 故不指引重调，指向 read_status 拿最新状态
        return (
            f"[工具结果已老化｜原 {n} 字符｜该结果来自 run_pipeline，需要最新状态请调 read_status]\n{head}"
        )
    if tool_name == "bash":
        # 同为执行型（D77 / ADR-0029）：原命令可能是 cp / rm / sips 改盘，重放 = 再改一遍。
        # 只指向「用只读命令重新查看」（ls / cat / ffprobe 免卡），不指引重调原命令
        rc_tag = f"｜rc={res['returncode']}" if (res and "returncode" in res) else ""
        return (
            f"[工具结果已老化｜原 {n} 字符{rc_tag}｜该结果来自 bash，不要重放原命令；"
            f"需要现状请用只读命令（ls / cat / ffprobe 等）重新查看]\n{head}"
        )
    if tool_name in ("web_fetch", "crawl") and res:
        meta_bits: list[str] = []
        url = str(res.get("final_url") or res.get("url") or "").strip()
        if url:
            meta_bits.append(f"url={url[:160]}")
        fetch_file = str(res.get("fetch_file") or "").strip()
        if fetch_file:
            meta_bits.append(f"fetch_file={fetch_file}")
        refs_file = str(res.get("refs_file") or "").strip()
        if refs_file:
            meta_bits.append(f"refs_file={refs_file}")
        meta_s = ("｜" + "｜".join(meta_bits)) if meta_bits else ""
        if fetch_file:
            return (
                f"[工具结果已老化｜原 {n} 字符{meta_s}｜已移出，勿凭印象；"
                f"复查原文请调 read_artifact(path={fetch_file!r}, area='library', query=...) 或重新调用 {tool_name}]\n{head}"
            )
        return (
            f"[工具结果已老化｜原 {n} 字符{meta_s}｜已移出，勿凭印象；需要全文请重新调用 {tool_name}]\n{head}"
        )
    if tool_name == "read_artifact":
        meta_bits = []
        if res:
            p = str(res.get("path") or "").strip()
            if p:
                meta_bits.append(f"path={p}")
            if res.get("start_line") is not None and res.get("end_line") is not None:
                meta_bits.append(f"lines={res['start_line']}-{res['end_line']}")
        meta_s = ("｜" + "｜".join(meta_bits)) if meta_bits else ""
        return (
            f"[工具结果已老化｜原 {n} 字符{meta_s}｜已移出，勿凭印象；需要全文请重新调用 read_artifact（可切片/检索）]\n{head}"
        )
    if tool_name == "search_notes" and res:
        meta_bits = []
        if res.get("source"):
            meta_bits.append(f"source={res['source']}")
        if res.get("episode"):
            meta_bits.append(f"ep={res['episode']}")
        if res.get("query"):
            meta_bits.append(f"query={str(res['query'])[:60]}")
        if isinstance(res.get("hits"), list):
            meta_bits.append(f"hits={len(res['hits'])}")
        meta_s = ("｜" + "｜".join(meta_bits)) if meta_bits else ""
        return (
            f"[工具结果已老化｜原 {n} 字符{meta_s}｜已移出，勿凭印象；需要全文请重新调用 search_notes]\n{head}"
        )
    if tool_name:
        return (
            f"[工具结果已老化｜原 {n} 字符｜已移出，勿凭印象；需要全文请重新调用 {tool_name}]\n{head}"
        )
    # 查不到名字（修复插入的合成结果等）→ 通用文案
    return (
        f"[工具结果已老化｜原 {n} 字符｜已移出，勿凭印象；需要全文请重新调用同一工具]\n{head}"
    )


def _last_turn_boundary(messages: list[Any]) -> int | None:
    """最后一条不带 wrapup / steer（D79）/ file_sync（D172）/ model_handoff（D106）标记的 user 消息下标（兼容 summary / card 作为起点）。"""
    wrapup_key = _wrapup_key()
    steer_key = _steer_key()
    for i in range(len(messages) - 1, -1, -1):
        message = messages[i]
        if (
            isinstance(message, dict)
            and message.get("role") == "user"
            and wrapup_key not in message
            and steer_key not in message
            and FILE_SYNC_KEY not in message
            and MODEL_HANDOFF_KEY not in message
        ):
            return i
    return None


def age_tool_results(
    messages: list[Any],
    *,
    exempt_last_turn: bool = True,
    pin_latest_paths: Collection[str] = (),
    stale_paths: Collection[str] = (),
    max_pinned_chars: int = PINNED_TOOL_MAX_CHARS,
) -> list[Any]:
    """老化投影（spec §3.1 + D172 工作文件保鲜）：纯函数，返回新列表，只复制被替换的消息，不 mutate 入参。

    边界 = 最后一条不带 wrapup / steer（D79 回合中途送达的排队消息）标记的 user 消息；边界之后的全部原样（当前回合的工具结果
    模型正在用）；边界之前的 tool 消息超过 `AGED_TOOL_MAX_CHARS` 就换占位串。
    没有 user 消息 → 整条列表视为「当前回合之前」，全部按规则处理（防御分支）。
    `exempt_last_turn=False`（摘要器路径）：被压缩的 region 全是旧历史，没有当前回合可豁免。

    D172 活跃工作文件保鲜（仅 `exempt_last_turn=True` 生效）：
    - `pin_latest_paths` 中的规范路径，在边界之前**最后一次**成功的全量 `read_artifact` 读本（且长度 ≤ `max_pinned_chars`、
      未在当前回合重读、未落入 `stale_paths`）原样保留以保前缀缓存并避免模型跨 1 轮失明；同路径更早的副本照常老化。
    - `stale_paths` 中的规范路径（磁盘被外部大幅编辑或累计漂移超限），边界之前的全量读本换为明确的 `[文件已过期]` 占位。
    """
    boundary = _last_turn_boundary(messages) if exempt_last_turn else None
    meta_by_idx = _tool_calls_meta_by_tool_index(messages)
    pin_set = frozenset(p for p in pin_latest_paths if p) if exempt_last_turn else frozenset()
    stale_set = frozenset(p for p in stale_paths if p) if exempt_last_turn else frozenset()

    pinned_indices: set[int] = set()
    stale_indices: dict[int, str] = {}
    if pin_set or stale_set:
        latest_before: dict[str, tuple[int, int]] = {}
        reread_in_current: set[str] = set()
        watch = pin_set | stale_set
        for i, message in enumerate(messages):
            if not (
                isinstance(message, dict)
                and message.get("role") == "tool"
                and isinstance(message.get("content"), str)
            ):
                continue
            tool_name, call_args = meta_by_idx.get(i, ("", {}))
            if tool_name != "read_artifact":
                continue
            res_path = _read_artifact_full_path(message["content"], call_args)
            if res_path not in watch:
                continue
            if boundary is not None and i >= boundary:
                reread_in_current.add(res_path)
            else:
                if res_path in stale_set:
                    # P1-4：短稿件（≤4000 字）标脏后同样须替换为 `[文件已过期]`，避免旧全文留在上下文与通知矛盾；
                    # 替换后正文不再是 JSON，二次调用 `_read_artifact_full_path` 返回 None，天然幂等。
                    stale_indices[i] = res_path
                if res_path in pin_set:
                    # 无条件记录同路径最后一次读本，绝不让更早的短旧版顶替较新的长版本复活
                    latest_before[res_path] = (i, len(message["content"]))
        for p, (idx, length) in latest_before.items():
            if (
                p not in stale_set
                and p not in reread_in_current
                and AGED_TOOL_MAX_CHARS < length <= max_pinned_chars
            ):
                pinned_indices.add(idx)

    aged: list[Any] = []
    for i, message in enumerate(messages):
        if (
            (boundary is None or i < boundary)
            and isinstance(message, dict)
            and message.get("role") == "tool"
            and isinstance(message.get("content"), str)
        ):
            if i in stale_indices:
                aged.append({**message, "content": _stale_placeholder(stale_indices[i], message["content"])})
            elif len(message["content"]) > AGED_TOOL_MAX_CHARS:
                if i in pinned_indices:
                    aged.append(message)
                else:
                    tool_name = meta_by_idx[i][0] if i in meta_by_idx else None
                    aged.append({**message, "content": _placeholder(tool_name, message["content"])})
            else:
                aged.append(message)
        else:
            aged.append(message)
    return aged


def age_tool_results_at_indices(
    messages: list[Any], indices: set[int] | frozenset[int]
) -> list[Any]:
    """将指定下标处的大体积 tool 消息投影为占位串（纯函数，不改入参）。

    供回合内单调老化水位使用：已老化的下标不会复活，且在未再次越过阈值前不再改写新批次，
    从而在后续同回合调用中保持前缀字节稳定以命中 KV Cache。
    """
    if not indices:
        return messages
    meta_by_idx = _tool_calls_meta_by_tool_index(messages)
    out = list(messages)
    for i in indices:
        if not (0 <= i < len(out)):
            continue
        msg = out[i]
        if not isinstance(msg, dict) or msg.get("role") != "tool":
            continue
        content = msg.get("content")
        if not (isinstance(content, str) and len(content) > AGED_TOOL_MAX_CHARS):
            continue
        tool_name = meta_by_idx[i][0] if i in meta_by_idx else None
        out[i] = {**msg, "content": _placeholder(tool_name, content)}
    return out


def age_current_turn_tool_results(
    messages: list[Any],
    *,
    keep_recent_batches: int = 1,
    target_chars: int | None = None,
    target_bytes: int | None = None,
    pin_latest_paths: Collection[str] = (),
    stale_paths: Collection[str] = (),
    max_pinned_chars: int = PINNED_TOOL_MAX_CHARS,
) -> tuple[list[Any], int]:
    """回合内防爆仓老化投影：在跨回合老化基础上，按「本回合工具批」从早到晚老化大体积 tool 结果。

    - 优先保留最近 `keep_recent_batches` 批工具调用的完整结果（默认保留最新 1 批，免得模型看不见刚取回的页）。
    - `keep_recent_batches <= 0`（紧急兜底 / 超限收尾）时，允许老化本回合全部大体积工具结果。
    - 给了 `target_chars` / `target_bytes` 时，总字符与 UTF-8 字节均降到目标以下即停（迟滞低水位），尽量少动还能用得上的近期结果。
    - 纯函数：不改 `messages` 与其中的消息字典。返回 `(projected_messages, newly_aged_count)`。
    """
    aged = age_tool_results(
        messages,
        exempt_last_turn=True,
        pin_latest_paths=pin_latest_paths,
        stale_paths=stale_paths,
        max_pinned_chars=max_pinned_chars,
    )
    boundary = _last_turn_boundary(aged)
    if boundary is None:
        return aged, 0
    total_chars = sum(message_chars(m) for m in aged)
    total_bytes = (
        len(json.dumps(aged, ensure_ascii=False).encode("utf-8"))
        if target_bytes is not None
        else 0
    )

    def _reached_targets() -> bool:
        if target_chars is None and target_bytes is None:
            return False
        chars_ok = target_chars is None or total_chars <= target_chars
        bytes_ok = target_bytes is None or total_bytes <= target_bytes
        return chars_ok and bytes_ok

    if _reached_targets():
        return aged, 0

    batches: list[list[int]] = []
    for i in range(boundary + 1, len(aged)):
        msg = aged[i]
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "assistant" and (msg.get("tool_calls") or []):
            batches.append([])
        elif role == "tool":
            if not batches:
                batches.append([])
            batches[-1].append(i)
    batches = [b for b in batches if b]

    if keep_recent_batches <= 0:
        candidate_batches = batches
    elif len(batches) > keep_recent_batches:
        candidate_batches = batches[:-keep_recent_batches]
    else:
        candidate_batches = []

    if not candidate_batches:
        return aged, 0

    meta_by_idx = _tool_calls_meta_by_tool_index(aged)
    aged_count = 0
    for batch in candidate_batches:
        for i in batch:
            msg = aged[i]
            content = msg.get("content")
            if not (isinstance(content, str) and len(content) > AGED_TOOL_MAX_CHARS):
                continue
            tool_name = meta_by_idx[i][0] if i in meta_by_idx else None
            placeholder = _placeholder(tool_name, content)
            aged[i] = {**msg, "content": placeholder}
            total_chars -= len(content) - len(placeholder)
            if target_bytes is not None:
                total_bytes -= (
                    len(json.dumps(content, ensure_ascii=False).encode("utf-8"))
                    - len(json.dumps(placeholder, ensure_ascii=False).encode("utf-8"))
                )
            aged_count += 1
            if _reached_targets():
                return aged, aged_count
    return aged, aged_count


# ---------------------------------------------------------------------------
# D106：早期助手回复确定性出处加签（请求期纯函数投影，绝不改 session.jsonl / UI）
# ---------------------------------------------------------------------------

ASSISTANT_PROVENANCE_PREFIX = "[前轮助手回复｜"
_NEUTRAL_EXIT1_VERDICTS = frozenset({"有差异", "无匹配", "机检未通过"})


@dataclass(frozen=True)
class TurnProvenance:
    """单个历史回合的确定性工具执行来源摘要（D106）。"""

    kind: str  # "failed_or_unverified" | "no_tools" | "aged_sources" | "verified_in_context"
    tool_total: int
    aged_count: int
    failed_tools: tuple[tuple[str, int], ...] = ()
    unverified_facts: int = 0

    def detail_text(self) -> str:
        parts = [f"{name}×{cnt}" for name, cnt in self.failed_tools]
        if self.unverified_facts > 0:
            parts.append(f"fact_add未核实×{self.unverified_facts}")
        return "、".join(parts)

    def prefix_tag(self) -> str | None:
        """发往模型时加在早期 assistant 文本前的来源标签；原文仍完整在上下文且无失败时返回 None（零开销）。"""
        if self.kind == "failed_or_unverified":
            return (
                f"{ASSISTANT_PROVENANCE_PREFIX}本轮有工具失败/未核实（{self.detail_text()}），"
                "未获工具证实的说法勿当既定事实沿用]\n"
            )
        if self.kind == "no_tools":
            return (
                f"{ASSISTANT_PROVENANCE_PREFIX}本轮未调用工具，涉及事实/台词/数据须查工具或核对磁盘产物]\n"
            )
        if self.kind == "aged_sources":
            return (
                f"{ASSISTANT_PROVENANCE_PREFIX}本轮原始工具返回已老化移出上下文，以下仅为当时转述；"
                "复核细节请重调工具或查 facts.jsonl/fetch-log]\n"
            )
        return None

    def compact_label(self) -> str:
        """压缩送摘要器时写在 `[i] assistant（…）` 块头的确定性工具来源标签。"""
        if self.kind == "failed_or_unverified":
            return f"本轮工具：{self.detail_text()} 失败/未核实"
        if self.kind == "no_tools":
            return "本轮工具：0 次"
        if self.kind == "aged_sources":
            return f"本轮工具：成功 {self.tool_total} 次，原文已老化"
        return f"本轮工具：成功 {self.tool_total} 次"


def _is_real_user_turn_start(message: Any, wrapup_key: str, steer_key: str) -> bool:
    return (
        isinstance(message, dict)
        and message.get("role") == "user"
        and wrapup_key not in message
        and steer_key not in message
        and FILE_SYNC_KEY not in message
        and MODEL_HANDOFF_KEY not in message
        and COMPACT_KEY not in message
        and STATUS_CARD_KEY not in message
    )


def _is_aged_tool_text(text: str) -> bool:
    return text.startswith("[工具结果已老化｜") or text.startswith("[文件已过期｜")


def _has_assistant_text(content: Any) -> bool:
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(
            isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
            and bool(part["text"].strip())
            for part in content
        )
    return False


def _prepend_assistant_provenance(content: Any, tag: str) -> Any | None:
    if isinstance(content, str):
        if not content.strip() or content.startswith(ASSISTANT_PROVENANCE_PREFIX):
            return None
        return tag + content
    if isinstance(content, list):
        for i, part in enumerate(content):
            if (
                isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
                and part["text"].strip()
            ):
                if part["text"].startswith(ASSISTANT_PROVENANCE_PREFIX):
                    return None
                new_parts = list(content)
                new_parts[i] = {**part, "text": tag + part["text"]}
                return new_parts
    return None


def _classify_turn_tools(
    indices: list[int],
    raw_messages: list[Any],
    aged_messages: list[Any],
    call_meta_by_idx: dict[int, tuple[str, dict[str, Any]]],
) -> TurnProvenance:
    from pipeline.agent import llm as llm_mod
    from pipeline.agent.session import tool_verdict

    tool_total = 0
    aged_count = 0
    failed_counts: dict[str, int] = {}
    unverified_facts = 0

    for idx in indices:
        raw_msg = raw_messages[idx]
        if not isinstance(raw_msg, dict) or raw_msg.get("role") != "tool":
            continue
        tool_total += 1
        tool_name, call_args = call_meta_by_idx.get(idx, ("", {}))
        aged_msg = aged_messages[idx] if idx < len(aged_messages) else raw_msg
        aged_content = aged_msg.get("content") if isinstance(aged_msg, dict) else ""
        if isinstance(aged_content, str) and _is_aged_tool_text(aged_content):
            aged_count += 1

        raw_content = raw_msg.get("content")
        if not isinstance(raw_content, str):
            continue
        if _is_aged_tool_text(raw_content):
            # 已提前老化且无原始 JSON 时，只按老化计数，不误判失败
            continue
        try:
            parsed = json.loads(raw_content)
        except json.JSONDecodeError:
            failed_counts[tool_name or "tool"] = failed_counts.get(tool_name or "tool", 0) + 1
            continue
        if not isinstance(parsed, dict):
            failed_counts[tool_name or "tool"] = failed_counts.get(tool_name or "tool", 0) + 1
            continue

        top_ok = parsed.get("ok")
        res = parsed.get("result")
        if top_ok is False:
            err = str(parsed.get("error") or "")
            # D174 重复调用防重拦截：数据已在上下文中，不算工具失败
            if err.startswith(llm_mod.DUPLICATE_ERROR_PREFIX):
                continue
            failed_counts[tool_name or "tool"] = failed_counts.get(tool_name or "tool", 0) + 1
            continue
        if isinstance(res, dict) and res.get("ok") is False:
            # D118 退出码 1 属正常结果（diff 有差异 / grep 无匹配 / check_script 机检未通过）不算工具失败
            cmd = str(call_args.get("command") or "") if isinstance(call_args, dict) else ""
            verdict = tool_verdict(tool_name, cmd, raw_content)
            if verdict in _NEUTRAL_EXIT1_VERDICTS:
                continue
            failed_counts[tool_name or "tool"] = failed_counts.get(tool_name or "tool", 0) + 1
            continue
        if tool_name == "fact_add" and isinstance(res, dict) and isinstance(res.get("results"), list):
            for item in res["results"]:
                if not isinstance(item, dict):
                    continue
                if (
                    item.get("ok") is False
                    or item.get("level") == "未核实"
                    or item.get("match") == "none"
                ):
                    unverified_facts += 1

    if failed_counts or unverified_facts > 0:
        kind = "failed_or_unverified"
    elif tool_total == 0:
        kind = "no_tools"
    elif aged_count > 0:
        kind = "aged_sources"
    else:
        kind = "verified_in_context"
    return TurnProvenance(
        kind=kind,
        tool_total=tool_total,
        aged_count=aged_count,
        failed_tools=tuple(failed_counts.items()),
        unverified_facts=unverified_facts,
    )


def turn_provenance_by_index(
    messages: list[Any],
    *,
    aged_messages: list[Any] | None = None,
    exempt_last_turn: bool = True,
    final_replies_only: bool = False,
) -> dict[int, TurnProvenance]:
    """计算历史消息中每条可见 `assistant` 消息所属回合的确定性工具来源（D106）。

    - `exempt_last_turn=True`：只覆盖严格早于 `_last_turn_boundary(messages)` 的已结束回合，
      保证当前回合零改写、历史前缀跨后续回合单调稳定（保 KV Cache）。
    - `exempt_last_turn=False`：覆盖全区间（供 `compact.render_transcript` 使用）。
    """
    aged_view = (
        aged_messages
        if aged_messages is not None and len(aged_messages) == len(messages)
        else messages
    )
    boundary = _last_turn_boundary(messages) if exempt_last_turn else None
    limit = boundary if boundary is not None else len(messages)
    if limit <= 0:
        return {}

    wrapup_key = _wrapup_key()
    steer_key = _steer_key()
    call_meta_by_idx = _tool_calls_meta_by_tool_index(messages, limit=limit)

    turns: list[list[int]] = []
    cur: list[int] = []
    cur_has_reply = False

    def _flush() -> None:
        nonlocal cur, cur_has_reply
        if cur:
            turns.append(cur)
        cur = []
        cur_has_reply = False

    for i in range(limit):
        msg = messages[i]
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "system":
            continue
        if COMPACT_KEY in msg or MODEL_HANDOFF_KEY in msg:
            _flush()
            continue
        if _is_real_user_turn_start(msg, wrapup_key, steer_key):
            if cur_has_reply:
                _flush()
            cur.append(i)
            continue
        cur.append(i)
        if role in ("assistant", "tool"):
            cur_has_reply = True
    _flush()

    out: dict[int, TurnProvenance] = {}
    for idxs in turns:
        assistant_idxs = [
            idx
            for idx in idxs
            if isinstance(messages[idx], dict)
            and messages[idx].get("role") == "assistant"
            and _has_assistant_text(messages[idx].get("content"))
        ]
        if not assistant_idxs:
            continue
        if final_replies_only:
            finals = [idx for idx in assistant_idxs if not messages[idx].get("tool_calls")]
            if finals:
                assistant_idxs = finals
        prov = _classify_turn_tools(idxs, messages, aged_view, call_meta_by_idx)
        for a_idx in assistant_idxs:
            out[a_idx] = prov
    return out


def annotate_assistant_provenance(
    messages: list[Any],
    *,
    aged_messages: list[Any] | None = None,
    exempt_last_turn: bool = True,
) -> list[Any]:
    """D106 请求期纯函数投影：给有证据缺口的早期 `assistant` 回复前置确定性来源标签。

    - 原列表与其中字典一字不动；无需加签的消息复用原对象（零拷贝）；
    - 对已带 `ASSISTANT_PROVENANCE_PREFIX` 的消息幂等跳过；
    - 仅作用于 `i < boundary` 的已结束早期回合，不触碰当前回合，保持 KV Cache 前缀稳定。
    """
    base = (
        aged_messages
        if aged_messages is not None and len(aged_messages) == len(messages)
        else messages
    )
    prov_map = turn_provenance_by_index(
        messages,
        aged_messages=base,
        exempt_last_turn=exempt_last_turn,
        final_replies_only=True,
    )
    if not prov_map:
        return base
    out: list[Any] = list(base)
    changed = False
    for idx, prov in prov_map.items():
        tag = prov.prefix_tag()
        if tag is None:
            continue
        msg = out[idx]
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        updated = _prepend_assistant_provenance(msg.get("content"), tag)
        if updated is None:
            continue
        out[idx] = {**msg, "content": updated}
        changed = True
    return out if changed else base


# 跨模块公开契约（供 llm / session 使用）
last_turn_boundary = _last_turn_boundary
read_artifact_full_path = _read_artifact_full_path
tool_calls_meta_by_tool_index = _tool_calls_meta_by_tool_index
