"""调研覆盖台账：未覆盖边界留痕（未读完 / 403 / 付费墙）与连载源目录增量比对。

与 `facts.jsonl`（已证实事实主张）职责正交：
- `sources.jsonl`（权威，一行一条）记录未覆盖边界与持续更新连载源的已查篇目水位（`seen_items`），
  `sources.md` 为锁内同步渲染的阅读版（手改无效）。
- 企划会话与企划卷会话默认共用企划目录 `sources.jsonl`，独立单期落当期目录；
  当存在未关闭边界、追踪连载源或台账损坏时，由 `status_card_line` 与 `disk_anchor` 向会话状态卡和
  压缩摘要自动注入 1 行确定性提示，让后续轮次与后续卷在上下文里持续可见。
"""

from __future__ import annotations

import datetime
import fcntl
import json
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlparse

from pipeline import facts as facts_mod, paths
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
        if not isinstance(obj, dict):
            raise ValueError(f"{p} 第 {i} 行不是 JSON 对象")
        out.append(obj)
    return out


def save_sources(target: Path, entries: list[dict[str, Any]]) -> None:
    paths.atomic_write(
        sources_path(target),
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries),
    )


def _render_entries(target: Path, entries: list[dict[str, Any]]) -> Path:
    """在持有 `sources.lock` 期间把权威条目同步渲染为 `sources.md`，防并发写导致旧视图覆写新视图。"""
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


def render(target: Path) -> Path:
    """锁内读取 `sources.jsonl` 并渲染 `sources.md`（阅读版）。"""
    target = Path(target)
    lock = target / "sources.lock"
    with lock.open("a", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            return _render_entries(target, load(target))
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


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
    """校验 `record` 入参：禁止借 `record` 绕过 `resolve` 关单或无意重开已关闭条目。"""
    if not isinstance(raw, dict):
        raise ValueError("每条来源记录必须是对象")
    url = _validate_url(raw.get("url"))
    kind = str(raw.get("kind") or "").strip()
    if kind not in KINDS:
        raise ValueError(f"kind 必须是 {KINDS} 之一（实际收到 {kind!r}）")
    raw_status = raw.get("status")
    if raw_status is not None:
        st = str(raw_status).strip()
        if st != "open":
            raise ValueError("record 仅用于登记/更新开放条目；关闭或略过来源必须显式调用 action='resolve'")
        explicit_status: str | None = "open"
    else:
        explicit_status = None
    title = str(raw.get("title") or "").strip()
    note = str(raw.get("note") or "").strip()
    seen_items = _clean_items(raw.get("seen_items"))
    return {
        "url": url,
        "kind": kind,
        "explicit_status": explicit_status,
        "title": title,
        "note": note,
        "seen_items": seen_items,
    }


def record(raw_entries: list[Any], *, target: Path, sid: str | None) -> dict[str, Any]:
    """登记或按归一化 URL 更新未覆盖边界 / 连载源（锁内幂等 upsert + 锁内同步渲染）。

    更新既有条目时若未显式传入 `status='open'`，保留原有 `status`（防止已闭环条目被意外重开）；
    关闭/略过必须走 `resolve`。
    """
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
                    if item["explicit_status"] is not None:
                        existing["status"] = item["explicit_status"]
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
                        "url": item["url"],
                        "kind": item["kind"],
                        "status": item["explicit_status"] or "open",
                        "title": item["title"],
                        "note": item["note"],
                        "seen_items": item["seen_items"],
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
            _render_entries(target, entries)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    return {"results": results, "file": SOURCES_FILE, "view": RENDER_FILE}


def diff_serial(
    url: str,
    current_items: list[str],
    *,
    target: Path,
    sid: str | None,
    title: str = "",
    note: str = "",
) -> dict[str, Any]:
    """将当前抓到的连载目录篇目与持久化水位做确定性差集。

    绝不提供提前推进水位的捷径：新篇目必须经核实并 `fact_add` 后再调用 `mark_seen`。
    若对已有非 serial 或已闭环条目发现新增篇目，自动升级为 `kind='serial'` 并重开为 `status='open'`。
    """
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
            if new_items:
                existing["kind"] = "serial"
                existing["status"] = "open"
            existing["last_checked_ts"] = ts
            save_sources(target, entries)
            _render_entries(target, entries)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    hint = (
        f"发现 {len(new_items)} 篇未处理新增篇目；请先逐篇核实并 fact_add 入库（若确无新事实可摘录须在 mark_seen 填 skip_reason 说明），"
        "再调 source_track(action='mark_seen') 推进水位。"
        if new_items
        else "目录无新增篇目。"
    )
    return {
        "ok": True,
        "id": existing["id"],
        "url": existing["url"],
        "kind": existing["kind"],
        "status": existing["status"],
        "is_registered": is_registered,
        "total_current": len(clean_current),
        "seen_count": len(existing["seen_items"]),
        "new_count": len(new_items),
        "new_items": new_items,
        "hint": hint,
        "file": SOURCES_FILE,
        "view": RENDER_FILE,
    }


def _collect_fact_urls(facts_dirs: Sequence[Path]) -> set[str]:
    """收集关联事实库中已通过校验（match != 'none'）的出处归一化 URL 集合。"""
    urls: set[str] = set()
    seen_dirs: set[Path] = set()
    for d in facts_dirs:
        rd = Path(d).resolve()
        if rd in seen_dirs:
            continue
        seen_dirs.add(rd)
        if not facts_mod.facts_path(rd).is_file():
            continue
        for entry in facts_mod.load(rd):
            u = str(entry.get("url") or "").strip()
            match = str((entry.get("check") or {}).get("match") or "none")
            if u and urlparse(u).scheme in ("http", "https") and match != "none":
                urls.add(fetch_log.norm_url(u))
    return urls


def mark_seen(
    ref: str,
    items: list[str],
    *,
    target: Path,
    sid: str | None,
    facts_dirs: Sequence[Path] | None = None,
    skip_reason: str = "",
) -> dict[str, Any]:
    """将已核实入库的连载篇目推进水位，防重复处理；同时拦截未做 `fact_add` 的空推水位。

    规则：
    - 若未提供 `skip_reason`，每个 http(s) 篇目 URL 必须在关联 `facts.jsonl` 中存在已命中原文摘录
      （`check.match != 'none'`）的事实条目，否则拒绝推进并返回缺失 URL 清单；
    - 若新增篇目确为无关通知/水文、无新事实可入库，须显式填写非空 `skip_reason` 说明原因并记入台账。
    """
    target = Path(target)
    if not target.is_dir():
        raise ValueError(f"调研覆盖台账目录不存在：{target}")
    clean_items = _clean_items(items)
    if not clean_items:
        raise ValueError("items 必须是非空字符串数组")
    reason = skip_reason.strip()
    if not reason:
        check_dirs = list(facts_dirs) if facts_dirs is not None else [target]
        verified_urls = _collect_fact_urls(check_dirs)
        url_items = [x for x in clean_items if urlparse(x).scheme in ("http", "https")]
        missing = [x for x in url_items if fetch_log.norm_url(x) not in verified_urls]
        if missing:
            raise ValueError(
                "以下篇目尚未在 facts.jsonl 中完成有效 fact_add（原文摘录命中），拒绝推进水位："
                f"{missing[:5]}（请先 fact_add 入库，或若确无新事实可摘录请显式传入 skip_reason 说明理由）"
            )
        if not url_items and not verified_urls:
            raise ValueError(
                "当前事实库尚无已命中摘录的条目，无法确认非 URL 篇目已完成核实"
                "（请传篇目完整 URL 并先 fact_add，或显式提供 skip_reason 说明为何无需入库）"
            )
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
            if reason:
                prev_note = str(existing.get("note") or "").strip()
                tag = f"无新事实推进水位：{reason}"
                existing["note"] = f"{prev_note}；{tag}" if prev_note and tag not in prev_note else (prev_note or tag)
            existing["last_checked_ts"] = _now_iso()
            existing["ts"] = existing["last_checked_ts"]
            existing["sid"] = sid
            save_sources(target, entries)
            _render_entries(target, entries)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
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
    """将已补齐或人拍板不订的未覆盖来源显式闭环为 `resolved` / `skipped`（锁内同步渲染）。"""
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
            _render_entries(target, entries)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    return {
        "ok": True,
        "id": existing["id"],
        "url": existing["url"],
        "status": existing["status"],
        "file": SOURCES_FILE,
        "view": RENDER_FILE,
    }


def inspect_open(target_dir: Path | str | None) -> tuple[dict[str, int], int, str | None] | None:
    """检查 `sources.jsonl` 的未关闭统计与健康状态，绝不静默吞掉读取错误或坏 JSON 行。

    返回 `(counts, bad_lines, read_error)`；仅当文件不存在时返回 `None`。
    """
    if target_dir is None:
        return None
    fp = sources_path(Path(target_dir))
    if not fp.exists():
        return None
    counts = {k: 0 for k in KINDS}
    try:
        lines = fp.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        return counts, 0, f"{type(exc).__name__}: {exc}"
    bad_lines = 0
    for line in lines:
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            bad_lines += 1
            continue
        if not isinstance(obj, dict):
            bad_lines += 1
            continue
        if obj.get("status") != "open":
            continue
        k = str(obj.get("kind") or "")
        if k in counts:
            counts[k] += 1
        else:
            bad_lines += 1
    return counts, bad_lines, None


def summarize_open(target_dir: Path | str | None) -> dict[str, int] | None:
    """统计 `sources.jsonl` 中未关闭（open）的边界与连载源数量；无文件或无开放条目且无错误返回 None。"""
    inspected = inspect_open(target_dir)
    if inspected is None:
        return None
    counts, bad_lines, read_error = inspected
    if read_error is not None:
        raise OSError(f"读取 {SOURCES_FILE} 失败：{read_error}")
    if bad_lines > 0:
        raise ValueError(f"{SOURCES_FILE} 含 {bad_lines} 行损坏记录")
    if sum(counts.values()) == 0:
        return None
    return counts


def status_card_line(
    target_dir: Path | str | None,
    *,
    area: str = "project",
    max_chars: int | None = None,
) -> str | None:
    """状态卡单行确定性提醒（服从 `max_chars` 预算；损坏/读失败时显式告警，绝不静默假装正常）。"""
    inspected = inspect_open(target_dir)
    if inspected is None:
        return None
    counts, bad_lines, read_error = inspected
    loc = "企划 sources.jsonl" if area == "project" else "sources.jsonl"
    if read_error is not None:
        candidates = [
            f"调研覆盖: {loc} 读取失败（请核查）",
            "调研覆盖: 台账读取失败",
        ]
    else:
        bound_total = counts["partial"] + counts["blocked_403"] + counts["paywall"]
        serial_total = counts["serial"]
        if bound_total == 0 and serial_total == 0 and bad_lines == 0:
            return None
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
        if bad_lines:
            parts.append(f"损坏 {bad_lines} 行")
        full = f"调研覆盖: {' · '.join(parts)}（{loc}）"
        short_parts: list[str] = []
        if bound_total:
            short_parts.append(f"边界{bound_total}")
        if serial_total:
            short_parts.append(f"连载{serial_total}")
        if bad_lines:
            short_parts.append(f"坏行{bad_lines}")
        compact_line = f"调研覆盖: {'/'.join(short_parts)}（sources.jsonl）"
        tiny_line = f"调研覆盖: {'/'.join(short_parts)}"
        candidates = [full, compact_line, tiny_line]

    if max_chars is None:
        return candidates[0]
    for cand in candidates:
        if len(cand) <= max_chars:
            return cand
    return candidates[-1][:max_chars] if max_chars > 0 else None


def disk_anchor(target_dir: Path | str | None, *, area: str = "episode") -> str | None:
    """压缩摘要时的确定性调研覆盖锚点（含台账损坏告警，防长对话压缩后遗忘或掩盖故障）。"""
    inspected = inspect_open(target_dir)
    if inspected is None:
        return None
    counts, bad_lines, read_error = inspected
    if read_error is not None:
        return (
            f"[磁盘调研覆盖锚点] sources.jsonl 读取失败（{read_error}）；"
            f"请检查磁盘文件（read_artifact(path='sources.jsonl', area='{area}')），勿假设无未覆盖边界。"
        )
    bound_total = counts["partial"] + counts["blocked_403"] + counts["paywall"]
    serial_total = counts["serial"]
    if bound_total == 0 and serial_total == 0 and bad_lines == 0:
        return None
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
    if bad_lines:
        parts.append(f"含 {bad_lines} 行损坏记录需修复")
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
        "用于：(1) record 登记/更新未读完、403受阻、付费墙（含价格与目录）或持续更新连载源（不要求摘录，不污染 facts.jsonl；不可借此关单）；"
        "(2) diff_serial 传入连载源当前目录篇目，与已持久化水位做确定性差集返回新增篇目（绝不提前打勾）；"
        "(3) mark_seen 在逐篇完成 fact_add 后推进水位（自动校验篇目 URL 已在 facts.jsonl 命中摘录，确无新事实可摘录须填 skip_reason）；"
        "(4) resolve 显式闭环已补齐或人拍板不订的条目。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["record", "diff_serial", "mark_seen", "resolve"],
                "description": "操作类型：record（登记/更新）、diff_serial（连载目录差集）、mark_seen（核实入库后推进水位）、resolve（显式闭环）",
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
                        "status": {"type": "string", "enum": ["open"], "description": "可选；仅显式重开时填 open，省略时更新保留原状态、新建默认 open"},
                        "seen_items": {"type": "array", "items": {"type": "string"}, "description": "连载源已查篇目 URL 或标题水位"},
                    },
                    "required": ["url", "kind"],
                    "additionalProperties": False,
                },
                "description": "action=record 必填：待登记/更新的来源条目列表",
            },
            "url": {"type": "string", "description": "action=diff_serial / mark_seen / resolve 时的来源 URL（mark_seen/resolve 也可填条目 ID 如 S001）"},
            "current_items": {"type": "array", "items": {"type": "string"}, "description": "action=diff_serial 必填：本次抓到的连载目录篇目列表（URL 或标题）"},
            "items": {"type": "array", "items": {"type": "string"}, "description": "action=mark_seen 必填：已处理并入库的篇目 URL 列表"},
            "skip_reason": {"type": "string", "description": "action=mark_seen 可选：仅当新增篇目确无新事实可 fact_add（如纯通知水文）时填写理由"},
            "title": {"type": "string", "description": "action=diff_serial 可选：来源名称"},
            "note": {"type": "string", "description": "action=diff_serial / resolve 可选：说明"},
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
        )
    elif action == "mark_seen":
        f_dirs = [Path(d) for d in (ctx.project_dir, ctx.episode_dir) if d is not None]
        out = mark_seen(
            str(args.get("url") or ""),
            args.get("items") or [],
            target=Path(target),
            sid=ctx.session_id,
            facts_dirs=f_dirs,
            skip_reason=str(args.get("skip_reason") or ""),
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
