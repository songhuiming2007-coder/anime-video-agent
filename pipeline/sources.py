"""调研覆盖台账：未覆盖边界留痕（未读完 / 403 / 付费墙）与连载源目录增量比对。

与 `facts.jsonl`（已证实事实主张）职责正交：
- `sources.jsonl`（权威，一行一条）记录未覆盖边界与持续更新连载源的已查篇目水位（`seen_items`），
  `sources.md` 为自动渲染的阅读版（手改无效）。
- 企划会话与企划卷会话默认共用企划目录 `sources.jsonl`，独立单期落当期目录；
  当存在未关闭边界或追踪连载源时，由 `status_card_line` 与 `disk_anchor` 向会话状态卡和压缩摘要
  自动注入 1 行确定性提示，让后续轮次与后续卷在上下文里持续可见。
"""

from __future__ import annotations

import datetime
import fcntl
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pipeline import paths
from pipeline.agent import fetch_log

SOURCES_FILE = "sources.jsonl"
RENDER_FILE = "sources.md"
KINDS = ("partial", "blocked_403", "paywall", "serial")
STATUSES = ("open", "resolved", "skipped")
RESOLVE_STATUSES = ("resolved", "skipped")
KIND_LABELS = {
    "partial": "未读完",
    "blocked_403": "受阻/403",
    "paywall": "付费墙",
    "serial": "连载源",
}
STATUS_LABELS = {
    "open": "待跟进",
    "resolved": "已处理",
    "skipped": "人定略过",
}


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _validate_url(raw: Any) -> str:
    url = str(raw or "").strip()
    if not url or urlparse(url).scheme not in ("http", "https"):
        raise ValueError(f"url 必须是合法的 http(s) 地址（实际收到 {raw!r}）")
    return url


def _item_key(item: str) -> str:
    s = item.strip()
    if urlparse(s).scheme in ("http", "https"):
        return fetch_log.norm_url(s)
    return " ".join(s.split())


def _clean_items(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"篇目列表必须是字符串数组（实际收到 {type(raw).__name__}）")
    out: list[str] = []
    seen: set[str] = set()
    for x in raw:
        if not isinstance(x, str) or not x.strip():
            raise ValueError(f"篇目列表元素必须是非空字符串（实际收到 {x!r}）")
        s = x.strip()
        k = _item_key(s)
        if k not in seen:
            seen.add(k)
            out.append(s)
    return out


def _merge_items(existing: list[str], incoming: list[str]) -> tuple[list[str], int]:
    merged = list(existing)
    seen = {_item_key(x) for x in merged}
    added = 0
    for item in incoming:
        k = _item_key(item)
        if k not in seen:
            seen.add(k)
            merged.append(item)
            added += 1
    return merged, added


def sources_path(target: Path) -> Path:
    return Path(target) / SOURCES_FILE


def load(target: Path) -> list[dict[str, Any]]:
    p = sources_path(target)
    if not p.exists():
        return []
    out: list[dict[str, Any]] = []
    for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{p} 第 {i} 行不是合法 JSON：{exc.msg}") from None
        if isinstance(obj, dict):
            out.append(obj)
    return out


def save_sources(target: Path, entries: list[dict[str, Any]]) -> None:
    paths.atomic_write(
        sources_path(target),
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries),
    )


def render(target: Path) -> Path:
    """`sources.jsonl` → `sources.md`（阅读版）。"""
    entries = load(target)
    lines = [
        "# 调研覆盖台账（阅读版）",
        "",
        f"> 本文件由 `{SOURCES_FILE}` 生成，手改无效。写入与比对走 AVA 的 `source_track`。",
        "",
    ]
    open_bounds = [e for e in entries if e.get("status") == "open" and e.get("kind") != "serial"]
    open_serials = [e for e in entries if e.get("status") == "open" and e.get("kind") == "serial"]
    closed = [e for e in entries if e.get("status") != "open"]

    def _emit_section(heading: str, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        lines.extend([f"## {heading}", ""])
        for e in items:
            k_lbl = KIND_LABELS.get(str(e.get("kind") or ""), str(e.get("kind") or ""))
            s_lbl = STATUS_LABELS.get(str(e.get("status") or ""), str(e.get("status") or ""))
            title = str(e.get("title") or "").strip()
            head = f"- **{e.get('id', '?')}**［{k_lbl} · {s_lbl}］" + (f"{title} — " if title else "") + str(e.get("url") or "")
            lines.append(head)
            note = str(e.get("note") or "").strip()
            if note:
                lines.append(f"  - 说明：{note}")
            seen = e.get("seen_items") or []
            if seen:
                tail = "；".join(str(x) for x in seen[-5:])
                lines.append(f"  - 已查篇目水位：共 {len(seen)} 篇（最近：{tail}）")
            if e.get("last_checked_ts"):
                lines.append(f"  - 最近比对：{e['last_checked_ts']}")
        lines.append("")

    _emit_section("待补未覆盖边界", open_bounds)
    _emit_section("持续追踪连载源", open_serials)
    _emit_section("已闭环来源", closed)
    out = Path(target) / RENDER_FILE
    paths.atomic_write(out, "\n".join(lines))
    return out


def _next_id(entries: list[dict[str, Any]]) -> str:
    n = max(
        (int(str(e.get("id", "S0"))[1:]) for e in entries if str(e.get("id", "")).startswith("S") and str(e.get("id", ""))[1:].isdigit()),
        default=0,
    )
    return f"S{n + 1:03d}"


def _find_entry(entries: list[dict[str, Any]], ref: str) -> dict[str, Any] | None:
    s = ref.strip()
    if not s:
        return None
    for e in entries:
        if str(e.get("id") or "").strip() == s:
            return e
    if urlparse(s).scheme in ("http", "https"):
        want = fetch_log.norm_url(s)
        for e in entries:
            u = str(e.get("url") or "").strip()
            if u and fetch_log.norm_url(u) == want:
                return e
    return None


def _validate_record(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("每条来源记录必须是对象")
    url = _validate_url(raw.get("url"))
    kind = str(raw.get("kind") or "").strip()
    if kind not in KINDS:
        raise ValueError(f"kind 必须是 {KINDS} 之一（实际收到 {kind!r}）")
    status = str(raw.get("status") or "open").strip()
    if status not in STATUSES:
        raise ValueError(f"status 必须是 {STATUSES} 之一（实际收到 {status!r}）")
    title = str(raw.get("title") or "").strip()
    note = str(raw.get("note") or "").strip()
    seen_items = _clean_items(raw.get("seen_items"))
    return {
        "url": url,
        "kind": kind,
        "status": status,
        "title": title,
        "note": note,
        "seen_items": seen_items,
    }


def record(raw_entries: list[Any], *, target: Path, sid: str | None) -> dict[str, Any]:
    """登记或按归一化 URL 更新未覆盖边界 / 连载源（锁内幂等 upsert）。"""
    target = Path(target)
    if not target.is_dir():
        raise ValueError(f"调研覆盖台账目录不存在：{target}")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise ValueError("entries 必须是非空数组")
    results: list[dict[str, Any]] = []
    lock = target / "sources.lock"
    with lock.open("a", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            entries = load(target)
            for raw in raw_entries:
                try:
                    item = _validate_record(raw)
                except ValueError as exc:
                    results.append({"ok": False, "error": str(exc)})
                    continue
                existing = _find_entry(entries, item["url"])
                ts = _now_iso()
                if existing is not None:
                    merged_seen, _ = _merge_items(list(existing.get("seen_items") or []), item["seen_items"])
                    existing["url"] = item["url"]
                    existing["kind"] = item["kind"]
                    existing["status"] = item["status"]
                    if item["title"]:
                        existing["title"] = item["title"]
                    if item["note"]:
                        existing["note"] = item["note"]
                    existing["seen_items"] = merged_seen
                    existing["ts"] = ts
                    existing["sid"] = sid
                    results.append({
                        "ok": True,
                        "id": existing["id"],
                        "url": existing["url"],
                        "kind": existing["kind"],
                        "status": existing["status"],
                        "updated": True,
                        "seen_count": len(merged_seen),
                    })
                else:
                    entry = {
                        "id": _next_id(entries),
                        **item,
                        "ts": ts,
                        "sid": sid,
                    }
                    entries.append(entry)
                    results.append({
                        "ok": True,
                        "id": entry["id"],
                        "url": entry["url"],
                        "kind": entry["kind"],
                        "status": entry["status"],
                        "updated": False,
                        "seen_count": len(entry["seen_items"]),
                    })
            save_sources(target, entries)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    render(target)
    return {"results": results, "file": SOURCES_FILE, "view": RENDER_FILE}


def diff_serial(
    url: str,
    current_items: list[str],
    *,
    target: Path,
    sid: str | None,
    title: str = "",
    note: str = "",
    mark_seen: bool = False,
) -> dict[str, Any]:
    """将当前抓到的连载目录篇目与持久化水位做确定性差集；默认不提前打勾，防漏处理。"""
    target = Path(target)
    if not target.is_dir():
        raise ValueError(f"调研覆盖台账目录不存在：{target}")
    clean_url = _validate_url(url)
    clean_current = _clean_items(current_items)
    lock = target / "sources.lock"
    with lock.open("a", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            entries = load(target)
            existing = _find_entry(entries, clean_url)
            ts = _now_iso()
            is_registered = existing is not None
            if existing is None:
                existing = {
                    "id": _next_id(entries),
                    "url": clean_url,
                    "kind": "serial",
                    "status": "open",
                    "title": title.strip(),
                    "note": note.strip(),
                    "seen_items": [],
                    "ts": ts,
                    "sid": sid,
                }
                entries.append(existing)
            else:
                if title.strip():
                    existing["title"] = title.strip()
                if note.strip():
                    existing["note"] = note.strip()
                existing["ts"] = ts
                existing["sid"] = sid

            seen_list = list(existing.get("seen_items") or [])
            seen_keys = {_item_key(x) for x in seen_list}
            new_items = [x for x in clean_current if _item_key(x) not in seen_keys]
            if mark_seen and new_items:
                seen_list, _ = _merge_items(seen_list, new_items)
                existing["seen_items"] = seen_list
            existing["last_checked_ts"] = ts
            save_sources(target, entries)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    render(target)
    hint = (
        f"发现 {len(new_items)} 篇未处理新增篇目；核实并 fact_add 入库后再调 source_track(action='mark_seen') 推进水位。"
        if new_items and not mark_seen
        else ("已推进水位并记录全部新增篇目。" if new_items and mark_seen else "目录无新增篇目。")
    )
    return {
        "ok": True,
        "id": existing["id"],
        "url": existing["url"],
        "is_registered": is_registered,
        "total_current": len(clean_current),
        "seen_count": len(existing["seen_items"]),
        "new_count": len(new_items),
        "new_items": new_items,
        "marked_seen": bool(mark_seen),
        "hint": hint,
        "file": SOURCES_FILE,
        "view": RENDER_FILE,
    }


def mark_seen(ref: str, items: list[str], *, target: Path, sid: str | None) -> dict[str, Any]:
    """将已读完并完成 fact_add 的连载篇目记入水位，避免下次检查重复处理。"""
    target = Path(target)
    if not target.is_dir():
        raise ValueError(f"调研覆盖台账目录不存在：{target}")
    clean_items = _clean_items(items)
    if not clean_items:
        raise ValueError("items 必须是非空字符串数组")
    lock = target / "sources.lock"
    with lock.open("a", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            entries = load(target)
            existing = _find_entry(entries, ref)
            if existing is None:
                raise ValueError(f"未找到来源记录：{ref!r}（请先 record 或 diff_serial 登记）")
            merged, added = _merge_items(list(existing.get("seen_items") or []), clean_items)
            existing["seen_items"] = merged
            existing["last_checked_ts"] = _now_iso()
            existing["ts"] = existing["last_checked_ts"]
            existing["sid"] = sid
            save_sources(target, entries)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    render(target)
    return {
        "ok": True,
        "id": existing["id"],
        "url": existing["url"],
        "added": added,
        "seen_count": len(existing["seen_items"]),
        "file": SOURCES_FILE,
        "view": RENDER_FILE,
    }


def resolve(ref: str, *, status: str = "resolved", note: str = "", target: Path, sid: str | None) -> dict[str, Any]:
    """将已补齐或人拍板不订的未覆盖来源标记为 resolved / skipped。"""
    target = Path(target)
    if not target.is_dir():
        raise ValueError(f"调研覆盖台账目录不存在：{target}")
    if status not in RESOLVE_STATUSES:
        raise ValueError(f"resolve 的 status 必须是 {RESOLVE_STATUSES} 之一（实际收到 {status!r}）")
    lock = target / "sources.lock"
    with lock.open("a", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            entries = load(target)
            existing = _find_entry(entries, ref)
            if existing is None:
                raise ValueError(f"未找到来源记录：{ref!r}")
            existing["status"] = status
            if note.strip():
                existing["note"] = note.strip()
            existing["ts"] = _now_iso()
            existing["sid"] = sid
            save_sources(target, entries)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    render(target)
    return {
        "ok": True,
        "id": existing["id"],
        "url": existing["url"],
        "status": existing["status"],
        "file": SOURCES_FILE,
        "view": RENDER_FILE,
    }


def summarize_open(target_dir: Path | str | None) -> dict[str, int] | None:
    """统计 `sources.jsonl` 中未关闭（open）的边界与连载源数量；无文件或全为 0 返回 None。"""
    if target_dir is None:
        return None
    fp = sources_path(Path(target_dir))
    if not fp.is_file():
        return None
    counts = {k: 0 for k in KINDS}
    try:
        lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or obj.get("status") != "open":
            continue
        k = str(obj.get("kind") or "")
        if k in counts:
            counts[k] += 1
    if sum(counts.values()) == 0:
        return None
    return counts


def status_card_line(target_dir: Path | str | None, *, area: str = "project") -> str | None:
    """状态卡单行确定性提醒（无待补边界与追踪连载时返回 None，零上下文噪音）。"""
    counts = summarize_open(target_dir)
    if counts is None:
        return None
    bound_total = counts["partial"] + counts["blocked_403"] + counts["paywall"]
    serial_total = counts["serial"]
    parts: list[str] = []
    if bound_total:
        sub = "/".join(
            f"{KIND_LABELS[k]}{counts[k]}"
            for k in ("partial", "blocked_403", "paywall")
            if counts[k] > 0
        )
        parts.append(f"未覆盖边界 {bound_total}（{sub}）")
    if serial_total:
        parts.append(f"追踪连载 {serial_total}")
    loc = "企划 sources.jsonl" if area == "project" else "sources.jsonl"
    return f"调研覆盖: {' · '.join(parts)}（{loc}）"


def disk_anchor(target_dir: Path | str | None, *, area: str = "episode") -> str | None:
    """压缩摘要时的确定性调研覆盖锚点，防长对话压缩后遗忘未覆盖边界与连载源。"""
    counts = summarize_open(target_dir)
    if counts is None:
        return None
    bound_total = counts["partial"] + counts["blocked_403"] + counts["paywall"]
    serial_total = counts["serial"]
    parts: list[str] = []
    if bound_total:
        sub = " / ".join(
            f"{KIND_LABELS[k]} {counts[k]}"
            for k in ("partial", "blocked_403", "paywall")
            if counts[k] > 0
        )
        parts.append(f"待复查未覆盖边界 {bound_total} 源（{sub}）")
    if serial_total:
        parts.append(f"追踪连载 {serial_total} 源")
    return (
        f"[磁盘调研覆盖锚点] sources.jsonl 现存{'、'.join(parts)}；"
        f"复核请调 read_artifact(path='sources.jsonl', area='{area}')，勿将未覆盖源说成查无可查。"
    )


SOURCE_TRACK_SCHEMA: dict[str, Any] = {
    "name": "source_track",
    "side_effect": True,
    "adr": "plans/2026-10-15-fact-gate-spec.md",
    "description": (
        "调研覆盖台账 sources.jsonl 唯一写入口（企划卷/企划会话自动共享企划目录，独立期落当期目录）。"
        "用于：(1) record 登记/更新未读完、403受阻、付费墙（含价格与目录）或持续更新连载源（不要求摘录，不污染 facts.jsonl）；"
        "(2) diff_serial 传入连载源当前目录篇目，与已持久化水位做确定性差集返回新增篇目（默认不提前打勾）；"
        "(3) mark_seen 在完成 fact_add 后把已处理篇目推进水位防重复；"
        "(4) resolve 将已补齐或人拍板不订的条目闭环。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["record", "diff_serial", "mark_seen", "resolve"],
                "description": "操作类型：record（登记/更新）、diff_serial（连载目录差集）、mark_seen（推进已处理水位）、resolve（闭环）",
            },
            "entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "http(s) 来源 URL"},
                        "kind": {"type": "string", "enum": list(KINDS), "description": "partial / blocked_403 / paywall / serial"},
                        "title": {"type": "string", "description": "来源标题或连载名"},
                        "note": {"type": "string", "description": "未读页码、403 现象、付费价格与目录、涉及卷次等说明"},
                        "status": {"type": "string", "enum": list(STATUSES)},
                        "seen_items": {"type": "array", "items": {"type": "string"}, "description": "连载源已查篇目 URL 或标题水位"},
                    },
                    "required": ["url", "kind"],
                    "additionalProperties": False,
                },
                "description": "action=record 必填：待登记/更新的来源条目列表",
            },
            "url": {"type": "string", "description": "action=diff_serial / mark_seen / resolve 时的来源 URL（mark_seen/resolve 也可填条目 ID 如 S001）"},
            "current_items": {"type": "array", "items": {"type": "string"}, "description": "action=diff_serial 必填：本次抓到的连载目录篇目列表（URL 或标题）"},
            "items": {"type": "array", "items": {"type": "string"}, "description": "action=mark_seen 必填：已处理并入库的篇目列表"},
            "title": {"type": "string", "description": "action=diff_serial 可选：来源名称"},
            "note": {"type": "string", "description": "action=diff_serial / resolve 可选：说明"},
            "mark_seen": {"type": "boolean", "description": "action=diff_serial 可选：是否同时把新增篇目标记已处理（默认 false）"},
            "status": {"type": "string", "enum": list(RESOLVE_STATUSES), "description": "action=resolve 可选：resolved（默认）或 skipped"},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}


def tool_source_track(args: dict[str, Any], ctx: Any, *, no_episode_message: str = "当前没有期目录") -> dict[str, Any]:
    """`source_track` 工具执行体：企划卷与企划会话共用企划目录，独立单期落当期目录。"""
    use_project = ctx.project_dir is not None
    target = ctx.project_dir if use_project else ctx.episode_dir
    if target is None:
        raise PermissionError(no_episode_message)
    scope_tag = "project" if use_project else "episode"
    action = str(args.get("action") or "").strip()
    if action == "record":
        out = record(args.get("entries") or [], target=Path(target), sid=ctx.session_id)
    elif action == "diff_serial":
        if "current_items" not in args or not isinstance(args.get("current_items"), list):
            raise ValueError("action=diff_serial 必须提供 current_items 字符串数组")
        out = diff_serial(
            str(args.get("url") or ""),
            args["current_items"],
            target=Path(target),
            sid=ctx.session_id,
            title=str(args.get("title") or ""),
            note=str(args.get("note") or ""),
            mark_seen=bool(args.get("mark_seen", False)),
        )
    elif action == "mark_seen":
        out = mark_seen(
            str(args.get("url") or ""),
            args.get("items") or [],
            target=Path(target),
            sid=ctx.session_id,
        )
    elif action == "resolve":
        out = resolve(
            str(args.get("url") or ""),
            status=str(args.get("status") or "resolved"),
            note=str(args.get("note") or ""),
            target=Path(target),
            sid=ctx.session_id,
        )
    else:
        raise ValueError(f"不支持的 action：{action!r}（仅允许 record / diff_serial / mark_seen / resolve）")
    return {**out, "scope": scope_tag}
