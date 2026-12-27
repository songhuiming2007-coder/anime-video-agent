"""文本清洗、凭据脱敏、工具参数视图、摘要/裁决与结果预览格式化。"""

from __future__ import annotations
import json
import re
from pathlib import Path
from typing import Any, Literal
from pipeline.agent import llm as llm_module  # 晚绑定：测试打桩 pipeline.agent.llm.run_tool_loop 要生效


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

def clean(text: Any) -> str:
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

def scrub_raw(text: str, root: Path | None, secrets: list[str] | None = None) -> str:
    """清理孤立 UTF-16 代理并按已知密钥列表脱敏（保留换行/制表符供调用方决定后续压缩策略）。"""
    safe = text.encode("utf-8", errors="replace").decode("utf-8")
    if secrets is None:
        from pipeline.agent.tools import scrub_secrets

        return scrub_secrets(safe, root=root)
    for v in secrets:
        if v:
            safe = safe.replace(v, "[已脱敏]")
    return safe

def scrub_str(text: str, root: Path | None, secrets: list[str] | None = None) -> str:
    return _clean_preview(scrub_raw(text, root, secrets))

def scrub_obj_strings(
    value: Any, root: Path | None, secrets: list[str], *, depth: int = 0
) -> Any:
    """递归对结构内字符串字段做密钥脱敏与孤立代理清理（不截断、不改结构），保证摘要与预览先脱敏再截断。"""
    if not secrets or depth > 6:
        return value
    if isinstance(value, str):
        return scrub_raw(value, root, secrets)
    if isinstance(value, dict):
        return {
            (scrub_raw(k, root, secrets) if isinstance(k, str) else k): scrub_obj_strings(
                v, root, secrets, depth=depth + 1
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub_obj_strings(x, root, secrets, depth=depth + 1) for x in value]
    if isinstance(value, tuple):
        return tuple(scrub_obj_strings(x, root, secrets, depth=depth + 1) for x in value)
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
        cleaned = scrub_str(value, root, secrets)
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
            scrub_str(str(k), root, secrets): _sanitize_arg_value(
                v, root=root, secrets=secrets, str_cap=str_cap, list_cap=list_cap, max_depth=max_depth, depth=depth + 1
            )
            for k, v in value.items()
        }
    return _sanitize_arg_value(
        str(value), root=root, secrets=secrets, str_cap=str_cap, list_cap=list_cap, max_depth=max_depth, depth=depth
    )

def scrub_arg_tree(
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
        ck = scrub_str(str(k), root, secrets)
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
    s = clean(text).strip()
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
        args = scrub_obj_strings(args, root, secrets)
    listed = {
        "view_image": "path",
        "read_status": "episode",
        "web_search": "query",
        "web_fetch": "url",
        "create_episode": "name",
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
    elif name == "source_track":
        act = str(args.get("action") or "").strip()
        if act == "record" and isinstance(args.get("entries"), list):
            summary = f"record · {len(args['entries'])} 源"
        elif act == "diff_serial":
            cur = args.get("current_items")
            n_cur = len(cur) if isinstance(cur, list) else 0
            u = _short_piece(str(args.get("url") or ""), 48)
            summary = f"diff_serial · {n_cur} 篇" + (f" · {u}" if u else "")
        else:
            u = _short_piece(str(args.get("url") or ""), 48)
            summary = " · ".join(p for p in (act, u) if p)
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
    elif name == "inspect_media":
        parts = []
        area = str(args.get("area") or "").strip()
        if area and area != "episode":
            parts.append(f"[{area}]")
        p = str(args.get("path") or "").strip()
        if p:
            parts.append(p)
        st = args.get("start")
        dur = args.get("duration")
        if st is not None or dur is not None:
            st_s = f"{st}s" if st is not None else "0s"
            dur_s = f"+{dur}s" if dur is not None else ""
            parts.append(f"{st_s}{dur_s}")
        summary = " · ".join(parts)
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
    return clean(scrub_raw(summary, root, secrets))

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
        parsed = scrub_obj_strings(parsed, root, secrets)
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
        safe_args = scrub_obj_strings(safe_args, root, secrets)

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
    elif name == "create_episode":
        ep = str(res.get("episode") or "").strip()
        if ep:
            meta = f"{ep} · 已迁入对话" if res.get("migrated") else ep
        preview = _clip_preview(str(res.get("topic_path") or ""), keep="start") or None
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
                    snip = clean(h.get("text") or h.get("snippet") or h.get("line") or "").strip()
                    lines.append(f"[{head}] {snip}" if head and snip else (snip or head))
                elif isinstance(h, str):
                    lines.append(clean(h))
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
                t = clean(it.get("title") or "").strip()
                u = clean(it.get("url") or "").strip()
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
                    t = clean(pg.get("title") or "").strip()
                    u = clean(pg.get("url") or "").strip()
                    prefix = f"#{pid} " if pid is not None else ""
                    lines.append(f"{prefix}{t} — {u}" if t and u else f"{prefix}{t or u}")
            preview = _clip_preview("\n".join(x for x in lines if x), keep="start")
        else:
            txt = str(res.get("text") or res.get("markdown") or res.get("content") or res.get("snapshot") or "")
            # browser/chrome 截图真实返回键为 file（带可选 size=[w,h]），兼顾历史键 saved/screenshot_path/path
            saved = res.get("file") or res.get("saved") or res.get("screenshot_path") or res.get("path")
            title = clean(res.get("title") or "").strip()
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
                u = clean(res.get("final_url") or res.get("url") or "").strip()
                pid = res.get("page_id")
                act_s = clean(res.get("action") or "").strip()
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
            dup_items = [x for x in ok_items if x.get("duplicate") is True]
            new_items = [x for x in ok_items if x.get("duplicate") is not True]
            fail_items = [x for x in items if isinstance(x, dict) and x.get("ok") is False]
            exact_cnt = sum(1 for x in new_items if x.get("match") == "exact")
            meta_parts: list[str] = []
            if new_items:
                meta_parts.append(f"写入 {len(new_items)} 条" + (f"（逐字命中 {exact_cnt}）" if exact_cnt else ""))
            if dup_items:
                meta_parts.append(f"去重跳过 {len(dup_items)} 条")
            if fail_items:
                meta_parts.append(f"失败 {len(fail_items)} 条")
            meta = " · ".join(meta_parts) if meta_parts else None
            match_labels = {"exact": "逐字命中", "approx": "标点偏差", "none": "未命中"}
            lines = []
            for idx, x in enumerate(items):
                if not isinstance(x, dict):
                    continue
                if x.get("ok") is False:
                    err = clean(x.get("error") or "校验失败").strip()
                    lines.append(f"✗ {err[:80]}")
                    continue
                fid = clean(x.get("id") or "").strip()
                lvl = clean(x.get("level") or "").strip()
                m_tag = match_labels.get(str(x.get("match") or "").strip(), "")
                entry_arg = raw_entries[idx] if idx < len(raw_entries) and isinstance(raw_entries[idx], dict) else {}
                cl = clean(entry_arg.get("claim") or x.get("claim") or "").strip()
                lines.append(" · ".join(p for p in (fid, lvl, m_tag, cl[:80]) if p))
            preview = _clip_preview("\n".join(x for x in lines if x), keep="start")
    elif name == "source_track":
        act = str(safe_args.get("action") or "").strip()
        if act == "record" and isinstance(res.get("results"), list):
            items = [x for x in res["results"] if isinstance(x, dict)]
            ok_n = sum(1 for x in items if x.get("ok") is True)
            fail_n = sum(1 for x in items if x.get("ok") is False)
            meta = f"登记 {ok_n} 源" + (f" · 失败 {fail_n}" if fail_n else "")
            preview = _clip_preview(
                "\n".join(
                    f"{x.get('id', '?')} · {x.get('kind', '')} · {x.get('url', '')}"
                    if x.get("ok") else f"✗ {clean(x.get('error') or '失败')[:80]}"
                    for x in items
                ),
                keep="start",
            )
        elif act == "diff_serial":
            nc = res.get("new_count")
            tc = res.get("total_current")
            meta = f"新增 {nc} / 共 {tc} 篇" if isinstance(nc, int) and isinstance(tc, int) else "已比对"
            ni = res.get("new_items") if isinstance(res.get("new_items"), list) else []
            preview = _clip_preview("\n".join(str(x) for x in ni[:20]), keep="start")
        elif act == "mark_seen":
            meta = f"推进水位 +{res.get('added', 0)}（累计 {res.get('seen_count', 0)} 篇）"
        elif act == "resolve":
            meta = f"{res.get('id', '')} → {res.get('status', '')}".strip()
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
    elif name == "inspect_media":
        kind_s = "视频" if res.get("kind") == "video" else ("音频" if res.get("kind") == "audio" else "媒体")
        clip_dur = res.get("duration_s")
        start_s = res.get("start_s")
        meta_parts = [kind_s]
        if isinstance(clip_dur, (int, float)) and not isinstance(clip_dur, bool):
            if isinstance(start_s, (int, float)) and not isinstance(start_s, bool) and start_s > 0:
                meta_parts.append(f"{start_s:.1f}–{start_s + clip_dur:.1f}s")
            else:
                meta_parts.append(f"{clip_dur:.1f}s")
        w, h = res.get("width"), res.get("height")
        if isinstance(w, int) and isinstance(h, int) and not isinstance(w, bool) and not isinstance(h, bool):
            meta_parts.append(f"{w}×{h}")
        meta = " · ".join(meta_parts)
    else:
        for key in ("summary", "message", "text"):
            val = res.get(key)
            if isinstance(val, str) and val.strip():
                preview = _clip_preview(val, keep="start")
                break

    if meta is not None:
        meta = clean(meta).strip()
        if len(meta) > RESULT_META_MAX_CHARS:
            meta = meta[: RESULT_META_MAX_CHARS - 1] + "…"
        if not meta:
            meta = None
    return meta, preview

def echo_line(name: str, args: dict[str, Any]) -> str:
    """终端 `[tool]` 回显（与 Spec 1 cli.py:803-819 同一规则，扩展到全部工具）。"""
    return clean(f"[tool] {name} {tool_summary(name, args)}".strip())
