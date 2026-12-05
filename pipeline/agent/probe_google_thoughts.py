"""`python -m pipeline.agent.probe_google_thoughts`：实测 Google 原生模型 `includeThoughts` 与思考签名稳定性。

对每个候选模型执行三项真实流式用例（均携带 `includeThoughts: true`）：
1. **Case 1（短推理流式）**：验证 `thinking_delta` 实时到达、`thoughts_tokens > 0`、正文非空；
2. **Case 2（多轮并发工具调用 + 签名回放）**：验证 `functionCall.id`、`thoughtSignature`、
   `text_thought_signature` 跨轮回放无 `MALFORMED_RESPONSE` / 空 `STOP`；
3. **Case 3（~100k 字符长上下文压测）**：以 `reasoning_effort="high"` 压测长上下文下的
   思维流保活首包时间、召回准确度与完整结束。

默认仅打印实测报告（dry-run）；传 `--write` 时把三项全过的模型写入 `config/agent/compact.json`
的 `google_include_thoughts: true` 与 `google_thinking_mode`，并在 `_source` 留存实测数据。
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from pipeline import paths
from pipeline.agent import auth, llm

DEFAULT_MODELS: tuple[str, ...] = (
    "gemini-4-neon",
    "gemini-4-argon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
)

_PROBE_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "lookup_episode",
            "description": "查询指定集数的剧情要点。",
            "parameters": {
                "type": "object",
                "properties": {"episode": {"type": "integer"}},
                "required": ["episode"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "lookup_character",
            "description": "查询指定角色的性格关键词。",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
]


def _build_long_context(target_chars: int = 100_000) -> str:
    anchor = "【第07集 14:22 关键道具记录】社团活动室桌角抽屉里藏着一支蓝色玻璃钢笔，笔帽刻有缩写 Y.I.。"
    unit = (
        "【场景记录】午后教室窗边光线斜落，侍奉部成员围绕活动委托展开讨论，对话在克制与试探之间来回推进。"
        "背景细节包含黑板值日表、旧笔记本、红茶杯与走廊远处社团部员的脚步声，节奏平稳且无剧烈冲突。\n"
    )
    chunks: list[str] = []
    total = 0
    inserted = False
    idx = 1
    while total < target_chars:
        if not inserted and total >= target_chars // 2:
            chunks.append(anchor + "\n")
            total += len(anchor) + 1
            inserted = True
        line = f"段落 {idx:04d}：{unit}"
        chunks.append(line)
        total += len(line)
        idx += 1
    return "".join(chunks)


def _call_with_metrics(
    cfg: llm.LLMConfig,
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | None = None,
    timeout: float = 180.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    think_chunks: list[str] = []
    text_chunks: list[str] = []
    t0 = time.monotonic()
    first_think_s: float | None = None
    first_text_s: float | None = None

    def _on_think(s: str) -> None:
        nonlocal first_think_s
        if first_think_s is None:
            first_think_s = round(time.monotonic() - t0, 2)
        think_chunks.append(s)

    def _on_text(s: str) -> None:
        nonlocal first_text_s
        if first_text_s is None:
            first_text_s = round(time.monotonic() - t0, 2)
        text_chunks.append(s)

    t_usage = llm._LAST_USAGE.set(None)
    t_inc = llm._GOOGLE_THOUGHTS_OVERRIDE.set(True)
    t_thk = llm._ON_THINKING_DELTA.set(_on_think)
    t_txt = llm._ON_TEXT_DELTA.set(_on_text)
    try:
        msg = llm.chat_complete(
            messages,
            tools=tools,
            config=cfg,
            timeout=timeout,
            tool_choice=tool_choice,
        )
        usage = llm._LAST_USAGE.get() or {}
    finally:
        llm._ON_TEXT_DELTA.reset(t_txt)
        llm._ON_THINKING_DELTA.reset(t_thk)
        llm._GOOGLE_THOUGHTS_OVERRIDE.reset(t_inc)
        llm._LAST_USAGE.reset(t_usage)

    metrics = {
        "total_s": round(time.monotonic() - t0, 2),
        "first_think_s": first_think_s,
        "first_text_s": first_text_s,
        "think_chunks": len(think_chunks),
        "think_chars": sum(len(x) for x in think_chunks),
        "text_chunks": len(text_chunks),
        "text_chars": sum(len(x) for x in text_chunks),
        "prompt_tokens": usage.get("prompt_tokens"),
        "thoughts_tokens": usage.get("thoughts_tokens"),
        "thinking_blocks": len(msg.get("thinking_blocks") or []),
        "has_text_sig": bool(msg.get("text_thought_signature")),
    }
    return msg, metrics


def _make_google_cfg(cred: dict[str, Any], model: str, effort: str) -> llm.LLMConfig:
    return llm.LLMConfig(
        base_url=str(cred["base_url"]),
        model=model,
        api_key=str(cred.get("api_key") or ""),
        api_protocol=str(cred.get("api_protocol") or "google-generative-ai"),
        extra_headers=dict(cred.get("extra_headers") or {}),
        extra_config=dict(cred.get("extra_config") or {}),
        reasoning_effort=effort,
        auth_type=cred.get("auth_type"),
        provider="google",
    )


_CASE1_FINAL_RE = re.compile(
    r"FINAL\s*[:：]\s*1\D{0,3}丁\D{0,3}2\D{0,3}甲\D{0,3}3\D{0,3}乙\D{0,3}4\D{0,3}丙",
    re.IGNORECASE,
)
_CASE1_COMPACT_RE = re.compile(
    r"1\s*[号.、:：]?\s*丁[\s,，、→-]{0,4}2\s*[号.、:：]?\s*甲[\s,，、→-]{0,4}3\s*[号.、:：]?\s*乙[\s,，、→-]{0,4}4\s*[号.、:：]?\s*丙"
)


def _is_case1_solved(reply: str) -> bool:
    """严格校验 Case 1 唯一合法排列（1丁 2甲 3乙 4丙），拒绝复述条件触发跨篇假阳性。"""
    return bool(_CASE1_FINAL_RE.search(reply) or _CASE1_COMPACT_RE.search(reply))


def probe_model(cred: dict[str, Any], model: str, *, timeout: float = 180.0) -> dict[str, Any]:
    out: dict[str, Any] = {
        "model": model,
        "thinking_mode": "level" if llm._uses_google_thinking_level(model) else "budget",
        "cases": {},
        "passed": False,
    }

    # Case 1: 短推理流式（唯一合法排列：1丁 2甲 3乙 4丙，要求固定末行 FINAL 格式防跨篇复述条件假阳性）
    try:
        cfg1 = _make_google_cfg(cred, model, "high")
        msg1, m1 = _call_with_metrics(
            cfg1,
            [{
                "role": "user",
                "content": (
                    "四人排成一排（1到4号）：甲不在1号位且不在4号位；乙紧挨着丙的左边；"
                    "丁不在4号位；甲和丁相邻。请简述关键排除步骤，并在最后一行严格按格式"
                    " `FINAL: 1X 2X 3X 4X` 输出唯一合法排列（将 X 替换为对应人名）。"
                ),
            }],
            timeout=timeout,
        )
        reply1 = str(msg1.get("content") or "")
        solved1 = _is_case1_solved(reply1)
        has_think1 = (m1.get("think_chars") or 0) > 0 or (m1.get("thoughts_tokens") or 0) > 0
        ok1 = bool(reply1.strip() and solved1 and has_think1)
        out["cases"]["case1_short_stream"] = {
            "ok": ok1,
            "solved": solved1,
            **m1,
            "reply_head": reply1[:80],
        }
    except Exception as exc:  # noqa: BLE001 - 探针必须如实记录单用例失败
        out["cases"]["case1_short_stream"] = {
            "ok": False,
            "error": str(exc),
            "error_kind": getattr(exc, "error_kind", None),
            "transient": _is_transient_probe_error(exc),
        }

    # Case 2: 多轮并发工具调用 + thoughtSignature 回放
    try:
        cfg2 = _make_google_cfg(cred, model, "medium")
        convo2: list[dict[str, Any]] = [
            {
                "role": "user",
                "content": "请同时调用 lookup_episode(episode=7) 和 lookup_character(name='一色彩羽') 两个工具，不要直接回答。",
            }
        ]
        msg2a, m2a = _call_with_metrics(
            cfg2, convo2, tools=_PROBE_TOOLS, tool_choice="required", timeout=timeout
        )
        calls = msg2a.get("tool_calls") or []
        if not calls:
            raise llm.LLMError("Case 2 首轮未返回 tool_calls", error_kind="empty_response")
        convo2.append(msg2a)
        for c in calls:
            cid = str(c.get("id") or "")
            cname = str((c.get("function") or {}).get("name") or "")
            res = (
                {"ok": True, "episode": 7, "summary": "第7集文化祭筹备与咖啡厅试营业"}
                if cname == "lookup_episode"
                else {"ok": True, "name": "一色彩羽", "traits": ["后辈感", "社交推进"]}
            )
            convo2.append({
                "role": "tool",
                "tool_call_id": cid,
                "name": cname,
                "content": json.dumps(res, ensure_ascii=False),
            })
        msg2b, m2b = _call_with_metrics(
            cfg2, convo2, tools=_PROBE_TOOLS, tool_choice="none", timeout=timeout
        )
        call_sigs = sum(1 for c in calls if c.get("thoughtSignature"))
        needs_sig = llm._uses_google_thinking_level(model)
        ok2 = bool(
            (msg2b.get("content") or "").strip()
            and len(calls) >= 2
            and (call_sigs > 0 or not needs_sig)
        )
        out["cases"]["case2_tool_signature_replay"] = {
            "ok": ok2,
            "turn1_calls": len(calls),
            "turn1_call_sigs": call_sigs,
            "turn1": m2a,
            "turn2": m2b,
            "reply_head": str(msg2b.get("content") or "")[:80],
        }
    except Exception as exc:  # noqa: BLE001
        out["cases"]["case2_tool_signature_replay"] = {
            "ok": False,
            "error": str(exc),
            "error_kind": getattr(exc, "error_kind", None),
            "transient": _is_transient_probe_error(exc),
        }

    # Case 3: ~100k 字符长上下文压测（high effort）
    try:
        cfg3 = _make_google_cfg(cred, model, "high")
        long_doc = _build_long_context(100_000)
        msg3, m3 = _call_with_metrics(
            cfg3,
            [
                {
                    "role": "user",
                    "content": (
                        f"{long_doc}\n\n请根据上面资料完成两件事："
                        "1) 找到第07集 14:22 的关键道具及笔帽缩写；"
                        "2) 对比前文其他常规段落，用两句话推理为什么这条记录的叙事密度明显异于周围段落。"
                    ),
                }
            ],
            timeout=timeout,
        )
        reply3 = str(msg3.get("content") or "")
        recalled = ("蓝色玻璃钢笔" in reply3) and ("Y.I." in reply3 or "Y.I" in reply3)
        ok3 = bool(reply3.strip() and recalled)
        out["cases"]["case3_long_context_100k"] = {
            "ok": ok3,
            "recalled": recalled,
            **m3,
            "reply_head": reply3[:100],
        }
    except Exception as exc:  # noqa: BLE001
        out["cases"]["case3_long_context_100k"] = {
            "ok": False,
            "error": str(exc),
            "error_kind": getattr(exc, "error_kind", None),
            "transient": _is_transient_probe_error(exc),
        }

    # 准入硬门：三项用例全部零异常完成，且至少在一项用例实测收到流式 thinking_delta（证明该模型开启 includeThoughts 确有思维流产出）
    any_thought_stream = any(
        (c.get("think_chars") or 0) > 0
        or ((c.get("turn1") or {}).get("think_chars") or 0) > 0
        or ((c.get("turn2") or {}).get("think_chars") or 0) > 0
        for c in out["cases"].values()
    )
    all_ok = all(bool(c.get("ok")) for c in out["cases"].values())
    failed_cases = [c for c in out["cases"].values() if not c.get("ok")]
    # 若失败用例全部是瞬时 429/网络/5xx，标为 inconclusive，避免把已准入模型误降级写死为 false
    out["inconclusive"] = bool(failed_cases) and all(bool(c.get("transient")) for c in failed_cases)
    out["saw_thought_stream"] = any_thought_stream
    out["passed"] = any_thought_stream and all_ok
    return out


_PROBE_SOURCE_TAG_RE = re.compile(r"probe_google_thoughts \d{4}-\d{2}-\d{2}:.*$")


def _is_transient_probe_error(exc: Exception) -> bool:
    if isinstance(exc, llm.LLMError):
        if exc.error_kind in ("network", "ttfb_timeout", "stream_idle_timeout", "timeout"):
            return True
        if exc.status_code is not None and (exc.status_code == 429 or exc.status_code >= 500):
            return True
    return False


def _replace_probe_note(existing: str, note: str) -> str:
    base = _PROBE_SOURCE_TAG_RE.sub("", existing).rstrip(" 。")
    return f"{base}。{note}" if base else note


def _apply_to_compact_json(results: list[dict[str, Any]], root: Path) -> None:
    cfg_path = root / "config" / "agent" / "compact.json"
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    models_map = data.setdefault("models", {})
    today = datetime.date.today().isoformat()
    for res in results:
        model = res["model"]
        # S7 / compact.json 约定：绝不为未登记模型猜测 window，跳过并提醒人工先补窗口记录
        if model not in models_map or not isinstance(models_map[model], dict):
            print(
                f"probe_google_thoughts: 跳过写入 {model}（compact.json 未登记其窗口，按 S7 不猜测 window）",
                file=sys.stderr,
            )
            continue
        if res.get("inconclusive"):
            print(
                f"probe_google_thoughts: 跳过写入 {model}（本次仅遇瞬时网络/限流故障，保留原有准入状态）",
                file=sys.stderr,
            )
            continue
        entry = models_map[model]
        entry["google_thinking_mode"] = res["thinking_mode"]
        entry["google_include_thoughts"] = bool(res["passed"])
        c1 = res["cases"].get("case1_short_stream", {})
        c2 = res["cases"].get("case2_tool_signature_replay", {})
        c3 = res["cases"].get("case3_long_context_100k", {})
        if res["passed"]:
            note = (
                f"probe_google_thoughts {today}: 三项实测全通过（mode={res['thinking_mode']}；"
                f"短推理首思 {c1.get('first_think_s')}s/{c1.get('think_chars')}字；"
                f"2轮工具签名回放 ok；100k长文high首思 {c3.get('first_think_s')}s/总计 {c3.get('total_s')}s 召回准确）→ 启用 includeThoughts。"
            )
        else:
            failed = [k for k, v in res["cases"].items() if not v.get("ok")]
            note = (
                f"probe_google_thoughts {today}: 未全通过（失败项 {failed}；"
                f"c1={c1.get('error') or c1.get('ok')} c2={c2.get('error') or c2.get('ok')} "
                f"c3={c3.get('error') or c3.get('ok')}）→ 保持 includeThoughts=false。"
            )
        src = str(entry.get("_source") or "")
        entry["_source"] = _replace_probe_note(src, note)
    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="实测 Google 原生模型 includeThoughts 稳定性")
    parser.add_argument("--models", nargs="+", default=list(DEFAULT_MODELS), help="待测模型列表")
    parser.add_argument("--timeout", type=float, default=180.0, help="单用例超时秒数")
    parser.add_argument("--write", action="store_true", help="将实测结果写回 config/agent/compact.json")
    args = parser.parse_args(argv)

    cred = auth.resolve_provider_credential("google", root=paths.ROOT)
    if cred is None:
        print("probe_google_thoughts: 未找到已登录的 google 凭据，请先 /login google", file=sys.stderr)
        return 2

    results: list[dict[str, Any]] = []
    for model in args.models:
        print(f"=== Probing {model} ===", file=sys.stderr, flush=True)
        res = probe_model(cred, model, timeout=args.timeout)
        results.append(res)
        status = "PASS" if res["passed"] else ("INCONCLUSIVE" if res.get("inconclusive") else "FAIL")
        print(f"  -> {model}: {status} ({json.dumps(res['cases'], ensure_ascii=False)})", file=sys.stderr, flush=True)

    print(json.dumps(results, ensure_ascii=False, indent=2))
    if args.write:
        _apply_to_compact_json(results, paths.ROOT)
        print("probe_google_thoughts: 已写入 config/agent/compact.json", file=sys.stderr)
    return 0 if all(bool(r.get("passed")) for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
