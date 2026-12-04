"""受控文档切片、检索与稿件外部变更 diff 纯函数层（D172）。

纯 stdlib 叶子模块（不碰会话对象、不读盘、不发请求），职责两项：
1. 支撑 `read_artifact` 的可选切片与定点检索（`segments` / `start_line`+`end_line` / `query`），
   避免每次核对局部段落或查单条事实都要吞吐整篇 27KB 稿件或被 200KB 截断的 328KB `facts.jsonl`；
2. 支撑 02.5 协同改稿的外部变更检测（`diff_script_for_sync` / `count_script_drift`）：
   按 `## 段落 N` 精确识别人类在编辑器中的改动，小改动内联增量原文保前缀缓存，大幅改动标脏重读。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

# 只传 start_line、未传 end_line 时的默认窗口行数：
# 一段口播稿件通常 5–12 行，200 行约覆盖 15–25 段（~3–5k 字符），既够看清上下文又不致一次吐满上下文。
DEFAULT_LINE_WINDOW = 200

# 单次 segments 区间上限（如 "1-500"），防止笔误（如 "1-999999"）制造无意义展开。
MAX_SEGMENT_RANGE_SPAN = 500

# 普通文本 query 命中时，每条命中行前后附带的上下文行数（合并重叠区间）。
QUERY_CONTEXT_LINES = 2

# 外部改稿同步时，允许把最新改动段落原文直接内联注入上下文的字符上限：
# 3,000 字符约等于 5–8 段完整口播稿（且低于 D65 的 4,000 字老化门槛），覆盖 99% 逐段微调场景；
# 超过此值视为大幅重构，改发摘要并标脏旧全量读本。
SCRIPT_SYNC_MAX_INLINE_CHARS = 3_000

# 单次外部同步内联允许的最大变动段数，及相对上次全量读取允许累计漂移的最大段数：
# 02.5 协同改稿常规每轮改 1–3 段；累计超 6 段后，历史中的全量旧本已有过多过时段，应标脏促重读。
SCRIPT_SYNC_MAX_DRIFT_SEGMENTS = 6

# 标题匹配（对齐 pipeline/script_fields.py 的段落与结构块口径，不用 \b 以免漏匹配中文紧接的 `## 章节一`/`### 子节一`）
_SEG_HEAD_RE = re.compile(r"^##\s*段落\s*(\S+)[ \t]*$")
_MUS_HEAD_RE = re.compile(r"^##\s*音乐段\s*([^\s·:：]+).*$")
_CHAP_HEAD_RE = re.compile(r"^##\s*章节.*$")
_SUB_HEAD_RE = re.compile(r"^###\s*子节.*$")
_H2_HEAD_RE = re.compile(r"^##\s+\S.*$")

_RANGE_TOKEN_RE = re.compile(r"^(\d+)\s*[-–~～]\s*(\d+)$")
_LEADING_DIGITS_SUFFIX_RE = re.compile(r"^([0-9]+)[A-Za-z]$")
_ID_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
_EXPLICIT_SEP_RE = re.compile(r"[,，、;；]")


def _strip_bom(text: str) -> str:
    return text[1:] if text.startswith("\ufeff") else text


def _is_ascii_digits(text: str) -> bool:
    """只认 ASCII 0-9，避免 `①`/`²` 等 Unicode 数字触发 `int()` ValueError。"""
    return bool(text) and text.isascii() and text.isdigit()


@dataclass(frozen=True)
class ScriptSection:
    """稿件的一个连续结构块（覆盖全部行，1-based 闭区间）。"""

    kind: str  # "preamble" | "chapter" | "subsection" | "segment" | "music" | "other"
    label: str
    start_line: int
    end_line: int
    text: str
    chapter: str = ""
    subsection: str = ""


def parse_script_sections(text: str) -> list[ScriptSection]:
    """将稿件按标题边界拆成完整覆盖原文的 `ScriptSection` 序列。纯函数。"""
    norm = _strip_bom(text).replace("\r\n", "\n")
    if not norm:
        return []
    raw_lines = norm.splitlines(keepends=True)
    heads: list[tuple[int, str, str]] = []
    for idx, raw in enumerate(raw_lines):
        line = raw.rstrip("\n")
        m = _SEG_HEAD_RE.match(line)
        if m:
            heads.append((idx, "segment", m.group(1)))
            continue
        m = _MUS_HEAD_RE.match(line)
        if m:
            heads.append((idx, "music", m.group(1)))
            continue
        if _CHAP_HEAD_RE.match(line):
            heads.append((idx, "chapter", line.strip()))
            continue
        if _SUB_HEAD_RE.match(line):
            heads.append((idx, "subsection", line.strip()))
            continue
        if _H2_HEAD_RE.match(line):
            heads.append((idx, "other", line.strip()))

    sections: list[ScriptSection] = []
    if not heads:
        sections.append(ScriptSection("preamble", "", 1, len(raw_lines), norm))
        return sections

    if heads[0][0] > 0:
        end0 = heads[0][0]
        sections.append(
            ScriptSection("preamble", "", 1, end0, "".join(raw_lines[:end0]))
        )

    cur_chapter = ""
    cur_sub = ""
    for pos, (start_idx, kind, label) in enumerate(heads):
        end_idx = heads[pos + 1][0] if pos + 1 < len(heads) else len(raw_lines)
        block_text = "".join(raw_lines[start_idx:end_idx])
        if kind == "chapter":
            cur_chapter = raw_lines[start_idx].strip()
            cur_sub = ""
        elif kind == "subsection":
            cur_sub = raw_lines[start_idx].strip()
        sections.append(
            ScriptSection(
                kind=kind,
                label=label,
                start_line=start_idx + 1,
                end_line=end_idx,
                text=block_text,
                chapter=cur_chapter,
                subsection=cur_sub,
            )
        )
    return sections


def parse_segment_spec(spec: str) -> tuple[set[str], list[tuple[int, int]], list[str]]:
    """解析 `segments` 参数（如 `"147-153"` / `"136,142-146"` / `"151"`）。

    返回 `(exact_labels, numeric_ranges, requested_order)`；非法语法抛 ValueError。
    """
    cleaned = spec.strip()
    if not cleaned:
        raise ValueError("segments 不能为空（示例：'147-153' 或 '136,142-146'）")
    tokens = [t.strip() for t in re.split(r"[,，、;；]+", cleaned) if t.strip()]
    if not tokens:
        raise ValueError(f"segments 格式非法：{spec!r}（示例：'147-153' 或 '136,142-146'）")

    exact_labels: set[str] = set()
    numeric_ranges: list[tuple[int, int]] = []
    requested_order: list[str] = []
    for tok in tokens:
        # 兼容模型写成 "段落 147" / "段147"
        tok_norm = re.sub(r"^(?:段落|段)\s*", "", tok)
        if not tok_norm:
            raise ValueError(f"segments 含空段号：{tok!r}")
        rm = _RANGE_TOKEN_RE.match(tok_norm)
        if rm:
            lo, hi = int(rm.group(1)), int(rm.group(2))
            if lo < 1 or hi < lo:
                raise ValueError(f"segments 区间非法：{tok!r}（要求 1 <= 起点 <= 终点）")
            if hi - lo > MAX_SEGMENT_RANGE_SPAN:
                raise ValueError(
                    f"segments 区间跨度过大：{tok!r}（单段区间最多 {MAX_SEGMENT_RANGE_SPAN} 段）"
                )
            numeric_ranges.append((lo, hi))
            for n in range(lo, hi + 1):
                s = str(n)
                if s not in requested_order:
                    requested_order.append(s)
            continue
        if re.search(r"\s", tok_norm):
            raise ValueError(f"segments 含非法段号：{tok!r}（请用逗号分隔多段，如 '136,142-146'）")
        exact_labels.add(tok_norm)
        if tok_norm not in requested_order:
            requested_order.append(tok_norm)
    return exact_labels, numeric_ranges, requested_order


def _label_matches(label: str, exact: set[str], ranges: list[tuple[int, int]]) -> bool:
    if label in exact:
        return True
    if _is_ascii_digits(label):
        num = int(label)
        if any(_is_ascii_digits(e) and int(e) == num for e in exact):
            return True
        return any(lo <= num <= hi for lo, hi in ranges)
    # 兼容插入子段（如 `148a`）落入数字区间 `147-150`
    m = _LEADING_DIGITS_SUFFIX_RE.match(label)
    if m and ranges:
        num = int(m.group(1))
        return any(lo <= num <= hi for lo, hi in ranges)
    return False


def slice_segments(text: str, spec: str, *, max_bytes: int) -> dict[str, Any]:
    """按 `## 段落 N` 精确切片读取稿件，自动附带所属章节/子节标题。"""
    exact, ranges, requested = parse_segment_spec(spec)
    sections = parse_script_sections(text)
    seg_sections = [s for s in sections if s.kind == "segment"]
    if not seg_sections:
        raise ValueError(
            "该文件不含 `## 段落 N` 结构，无法按 segments 切片；请改用 start_line/end_line 或 query"
        )

    matched = [s for s in seg_sections if _label_matches(s.label, exact, ranges)]
    matched_set = {s.label for s in matched}
    matched_nums = {int(s.label) for s in matched if _is_ascii_digits(s.label)}
    missing = [
        lbl for lbl in requested
        if lbl not in matched_set and not (_is_ascii_digits(lbl) and int(lbl) in matched_nums)
    ]

    out_parts: list[str] = []
    used_bytes = 0
    truncated = False
    last_chap = ""
    last_sub = ""
    returned_labels: list[str] = []

    for sec in matched:
        prefix_lines: list[str] = []
        if sec.chapter and sec.chapter != last_chap:
            prefix_lines.append(sec.chapter)
            last_chap = sec.chapter
            last_sub = ""
        if sec.subsection and sec.subsection != last_sub:
            prefix_lines.append(sec.subsection)
            last_sub = sec.subsection
        chunk = (("\n".join(prefix_lines) + "\n\n") if prefix_lines else "") + sec.text.rstrip() + "\n\n"
        chunk_bytes = len(chunk.encode("utf-8"))
        if out_parts and used_bytes + chunk_bytes > max_bytes:
            truncated = True
            break
        if not out_parts and chunk_bytes > max_bytes:
            # 单段超上限时仍截断返回前 max_bytes 字节，不返回空
            chunk = chunk.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
            out_parts.append(chunk)
            returned_labels.append(sec.label)
            truncated = True
            break
        out_parts.append(chunk)
        used_bytes += chunk_bytes
        returned_labels.append(sec.label)

    seg_range = f"{seg_sections[0].label}-{seg_sections[-1].label}"
    return {
        "text": "".join(out_parts).rstrip("\n"),
        "matched_segments": returned_labels,
        "missing_segments": missing,
        "total_segments": len(seg_sections),
        "segment_range": seg_range,
        "truncated": truncated,
    }


def slice_lines(
    text: str,
    start_line: int | None,
    end_line: int | None,
    *,
    max_bytes: int,
) -> dict[str, Any]:
    """按 1-based 闭区间行号切片，保留原文纯净（不加行号前缀，方便直接用于 edits 替换）。"""
    for name, val in (("start_line", start_line), ("end_line", end_line)):
        if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val < 1):
            raise ValueError(f"{name} 必须是 >= 1 的整数，收到 {val!r}")
    s = start_line if start_line is not None else 1
    e = end_line if end_line is not None else (s + DEFAULT_LINE_WINDOW - 1)
    if s > e:
        raise ValueError(f"start_line({s}) 不能大于 end_line({e})")

    norm = _strip_bom(text).replace("\r\n", "\n")
    lines = norm.splitlines(keepends=True)
    total = len(lines)
    if total == 0 or s > total:
        return {
            "text": "",
            "start_line": s,
            "end_line": min(e, total),
            "total_lines": total,
            "truncated": False,
        }

    actual_end = min(e, total)
    out: list[str] = []
    used_bytes = 0
    truncated = False
    last_line = s - 1
    for line_no in range(s, actual_end + 1):
        raw = lines[line_no - 1]
        b = len(raw.encode("utf-8"))
        if out and used_bytes + b > max_bytes:
            truncated = True
            break
        if not out and b > max_bytes:
            out.append(raw.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore"))
            last_line = line_no
            truncated = True
            break
        out.append(raw)
        used_bytes += b
        last_line = line_no

    return {
        "text": "".join(out),
        "start_line": s,
        "end_line": last_line,
        "total_lines": total,
        "truncated": truncated,
    }


def _query_jsonl(text: str, query: str, *, max_bytes: int) -> dict[str, Any]:
    """在 JSONL 文件（如 facts.jsonl）中按 ID 精确匹配或关键词检索完整条目。"""
    raw_lines = [ln for ln in _strip_bom(text).replace("\r\n", "\n").splitlines() if ln.strip()]
    total = len(raw_lines)
    parsed: list[tuple[str, str | None]] = []
    all_ids: set[str] = set()
    for ln in raw_lines:
        rec_id: str | None = None
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict) and isinstance(obj.get("id"), str):
                rec_id = obj["id"].strip()
                if rec_id:
                    all_ids.add(rec_id.casefold())
        except json.JSONDecodeError:
            pass
        parsed.append((ln, rec_id))

    # 1. 判定是否为 ID 精确查询：
    #    - 单个词（"F078"）：直接属于已知 ID 即走 id_mode；
    #    - 显式逗号/顿号/分号分隔的多项（"F001, F155"）：每项为合法短标识符且至少一项命中已知 ID；
    #    - 纯空白分隔的多词（如 "S1 ending"）：要求**全部**词都属于已知 ID 才走 id_mode，避免劫持自然短语关键词查询。
    q_stripped = query.strip()
    id_tokens = [t.strip() for t in re.split(r"[,，、;；\s]+", q_stripped) if t.strip()]
    has_explicit_sep = bool(_EXPLICIT_SEP_RE.search(q_stripped))
    if len(id_tokens) == 1:
        id_mode = bool(_ID_TOKEN_RE.match(id_tokens[0]) and id_tokens[0].casefold() in all_ids)
    elif len(id_tokens) > 1 and all(_ID_TOKEN_RE.match(t) for t in id_tokens):
        id_mode = (
            any(t.casefold() in all_ids for t in id_tokens)
            if has_explicit_sep
            else all(t.casefold() in all_ids for t in id_tokens)
        )
    else:
        id_mode = False

    matched_lines: list[str] = []
    if id_mode:
        want = {t.casefold() for t in id_tokens}
        matched_lines = [ln for ln, rid in parsed if rid is not None and rid.casefold() in want]
    else:
        q_low = query.strip().casefold()
        matched_lines = [ln for ln, _ in parsed if q_low in ln.casefold()]
        if not matched_lines:
            terms = [t.casefold() for t in query.strip().split() if t.strip()]
            if len(terms) >= 2:
                matched_lines = [
                    ln for ln, _ in parsed if all(term in ln.casefold() for term in terms)
                ]

    out: list[str] = []
    used_bytes = 0
    truncated = False
    for ln in matched_lines:
        piece = ln + "\n"
        b = len(piece.encode("utf-8"))
        if out and used_bytes + b > max_bytes:
            truncated = True
            break
        if not out and b > max_bytes:
            out.append(piece.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore"))
            truncated = True
            break
        out.append(piece)
        used_bytes += b

    return {
        "text": "".join(out).rstrip("\n"),
        "query": query.strip(),
        "match_mode": "id" if id_mode else "keyword",
        "matched_count": len(matched_lines),
        "returned_count": len(out),
        "total_records": total,
        "truncated": truncated,
    }


def _query_plain_text(text: str, query: str, *, max_bytes: int) -> dict[str, Any]:
    """在普通文本中按子串/多词检索，返回合并重叠后的 ±2 行上下文区块。"""
    norm = _strip_bom(text).replace("\r\n", "\n")
    lines = norm.splitlines()
    total = len(lines)
    q_low = query.strip().casefold()

    hits = [i for i, ln in enumerate(lines) if q_low in ln.casefold()]
    if not hits:
        terms = [t.casefold() for t in query.strip().split() if t.strip()]
        if len(terms) >= 2:
            hits = [i for i, ln in enumerate(lines) if all(t in ln.casefold() for t in terms)]

    # 合并 [i - ctx, i + ctx] 重叠/紧邻区间（0-based）
    windows: list[tuple[int, int]] = []
    for idx in hits:
        lo = max(0, idx - QUERY_CONTEXT_LINES)
        hi = min(total - 1, idx + QUERY_CONTEXT_LINES)
        if windows and lo <= windows[-1][1] + 1:
            windows[-1] = (windows[-1][0], max(windows[-1][1], hi))
        else:
            windows.append((lo, hi))

    out: list[str] = []
    used_bytes = 0
    truncated = False
    for lo, hi in windows:
        block = f"--- L{lo + 1}-L{hi + 1} ---\n" + "\n".join(lines[lo : hi + 1]) + "\n\n"
        b = len(block.encode("utf-8"))
        if out and used_bytes + b > max_bytes:
            truncated = True
            break
        if not out and b > max_bytes:
            out.append(block.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore"))
            truncated = True
            break
        out.append(block)
        used_bytes += b

    return {
        "text": "".join(out).rstrip("\n"),
        "query": query.strip(),
        "matched_lines": len(hits),
        "returned_blocks": len(out),
        "total_lines": total,
        "truncated": truncated,
    }


def query_artifact(
    text: str, query: str, *, is_jsonl: bool, max_bytes: int
) -> dict[str, Any]:
    """定点检索目标文件（`.jsonl` 按 ID/关键词返回整条记录，其他文本返回合并上下文块）。"""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query 不能为空")
    if is_jsonl:
        return _query_jsonl(text, query, max_bytes=max_bytes)
    return _query_plain_text(text, query, max_bytes=max_bytes)


# ---- 外部人工改稿同步（D172 支柱二） ----


def _segment_map(sections: list[ScriptSection]) -> tuple[list[str], dict[str, list[ScriptSection]]]:
    """保留出现顺序，兼容异常重复段号（同一标签挂列表，不丢块）。"""
    order: list[str] = []
    mapping: dict[str, list[ScriptSection]] = {}
    for sec in sections:
        if sec.kind != "segment":
            continue
        if sec.label not in mapping:
            order.append(sec.label)
            mapping[sec.label] = []
        mapping[sec.label].append(sec)
    return order, mapping


def _non_segment_blocks(sections: list[ScriptSection]) -> list[ScriptSection]:
    # 过滤纯空白块（如稿件首行空行产生的 preamble），防止删除空行误报变更或触发 splitlines()[0] 越界（R2-P0-2）
    return [s for s in sections if s.kind != "segment" and s.text.strip()]


def count_script_drift(base_text: str, current_text: str) -> tuple[list[str], bool]:
    """统计 `current_text` 相对 `base_text` 变动了哪些段落，以及非段落区是否有改动。

    用于判断会话早期保留的全量读本是否累计漂移过多（超 `SCRIPT_SYNC_MAX_DRIFT_SEGMENTS` 则标脏）。
    """
    b_norm = _strip_bom(base_text).replace("\r\n", "\n")
    c_norm = _strip_bom(current_text).replace("\r\n", "\n")
    if b_norm == c_norm:
        return [], False

    b_secs = parse_script_sections(b_norm)
    c_secs = parse_script_sections(c_norm)
    b_order, b_map = _segment_map(b_secs)
    c_order, c_map = _segment_map(c_secs)

    changed: list[str] = []
    seen: set[str] = set()
    for lbl in c_order:
        old_list = b_map.get(lbl)
        new_list = c_map[lbl]
        if old_list is None or [s.text.rstrip() for s in old_list] != [s.text.rstrip() for s in new_list]:
            changed.append(lbl)
            seen.add(lbl)
    for lbl in b_order:
        if lbl not in seen and lbl not in c_map:
            changed.append(lbl)
            seen.add(lbl)

    b_non = [s.text.rstrip() for s in _non_segment_blocks(b_secs)]
    c_non = [s.text.rstrip() for s in _non_segment_blocks(c_secs)]
    return changed, b_non != c_non


def format_segment_list(labels: list[str], *, limit: int = 16) -> str:
    """将段号列表压成紧凑可读表示（连续数字折叠为 `147-151`）。"""
    if not labels:
        return "无"
    groups: list[str] = []
    i = 0
    while i < len(labels):
        if _is_ascii_digits(labels[i]):
            start_n = int(labels[i])
            end_n = start_n
            j = i + 1
            while j < len(labels) and _is_ascii_digits(labels[j]) and int(labels[j]) == end_n + 1:
                end_n += 1
                j += 1
            if end_n - start_n >= 2:
                groups.append(f"{start_n}-{end_n}")
            elif end_n == start_n + 1:
                groups.extend([str(start_n), str(end_n)])
            else:
                groups.append(str(start_n))
            i = j
        else:
            groups.append(labels[i])
            i += 1
    if len(groups) > limit:
        return "、".join(groups[:limit]) + f" 等共 {len(labels)} 段"
    return "、".join(groups)


@dataclass(frozen=True)
class ScriptSyncDiff:
    """外部改稿同步结果：`mode="inline"` 内联最新原文，`mode="summary"` 提示重读并标脏旧全文。"""

    mode: str  # "inline" | "summary"
    changed_segments: tuple[str, ...]
    deleted_segments: tuple[str, ...]
    non_segment_changed: bool
    message: str


def diff_script_for_sync(
    old_text: str,
    new_text: str,
    *,
    filename: str,
    cumulative_changed: list[str] | None = None,
    stale_full_read: bool = False,
    max_inline_chars: int = SCRIPT_SYNC_MAX_INLINE_CHARS,
    max_drift_segments: int = SCRIPT_SYNC_MAX_DRIFT_SEGMENTS,
) -> ScriptSyncDiff | None:
    """计算外部改稿相对模型上次所见版本的同步注入消息。无实质变更返回 None。纯函数。"""
    o_norm = _strip_bom(old_text).replace("\r\n", "\n")
    n_norm = _strip_bom(new_text).replace("\r\n", "\n")
    if o_norm == n_norm:
        return None

    o_secs = parse_script_sections(o_norm)
    n_secs = parse_script_sections(n_norm)
    o_order, o_map = _segment_map(o_secs)
    n_order, n_map = _segment_map(n_secs)

    updated_blocks: list[ScriptSection] = []
    modified_or_added_labels: list[str] = []
    deleted_labels: list[str] = []
    for lbl in n_order:
        old_list = o_map.get(lbl)
        new_list = n_map[lbl]
        if old_list is None or [s.text.rstrip() for s in old_list] != [s.text.rstrip() for s in new_list]:
            modified_or_added_labels.append(lbl)
            updated_blocks.extend(new_list)
    for lbl in o_order:
        if lbl not in n_map:
            deleted_labels.append(lbl)
    changed_labels = [*modified_or_added_labels, *deleted_labels]

    o_non = _non_segment_blocks(o_secs)
    n_non = _non_segment_blocks(n_secs)
    o_non_set = {s.text.rstrip() for s in o_non}
    n_non_set = {s.text.rstrip() for s in n_non}
    n_non_changed_blocks = [s for s in n_non if s.text.rstrip() not in o_non_set]
    o_non_deleted_blocks = [s for s in o_non if s.text.rstrip() not in n_non_set]
    non_seg_changed = [s.text.rstrip() for s in o_non] != [s.text.rstrip() for s in n_non]

    o_struct = [(s.kind, s.label) for s in o_secs if s.text.strip()]
    n_struct = [(s.kind, s.label) for s in n_secs if s.text.strip()]
    o_counts = Counter(o_struct)
    n_counts = Counter(n_struct)
    unique_common = {k for k, v in o_counts.items() if v == 1 and n_counts.get(k) == 1}
    reordered = (
        [x for x in o_struct if x in unique_common]
        != [x for x in n_struct if x in unique_common]
    ) or (not changed_labels and not non_seg_changed and o_struct != n_struct)

    # 仅空行/尾空格差异（所有段落、非段落块与结构顺序完全一致）不构成实质改动，避免误标脏驱逐稿件
    if not changed_labels and not non_seg_changed and not reordered:
        return None

    # 拼装候选内联正文（按新文原序，变动段落 + 变动非段落块）
    inline_parts: list[str] = []
    for sec in updated_blocks:
        inline_parts.append(sec.text.rstrip())
    for sec in n_non_changed_blocks:
        inline_parts.append(sec.text.rstrip())
    inline_body = "\n\n".join(p for p in inline_parts if p)

    has_pure_delete = bool(deleted_labels or o_non_deleted_blocks or non_seg_changed)
    # 纯顺序重排或跨章节挪段（reordered=True）会使上下文中旧全量读本的章节/段落次序整体失真，强制走 summary 标脏重读
    can_inline = (
        not reordered
        and len(changed_labels) <= max_drift_segments
        and len(deleted_labels) <= 3
        and len(o_non_deleted_blocks) <= 3
        and len(inline_body) <= max_inline_chars
        and (bool(inline_body) or has_pure_delete)
    )

    def _non_seg_head(sec: ScriptSection) -> str:
        if sec.label:
            return sec.label[:30]
        lines = sec.text.strip().splitlines()
        return (lines[0] if lines else "空白块")[:30]

    change_desc_items: list[str] = []
    if modified_or_added_labels:
        change_desc_items.append(f"变动段落：{format_segment_list(modified_or_added_labels)}")
    if deleted_labels:
        change_desc_items.append(f"已删段落：{format_segment_list(deleted_labels)}")
    if o_non_deleted_blocks and not n_non_changed_blocks:
        del_heads = "、".join(_non_seg_head(b) for b in o_non_deleted_blocks[:3])
        change_desc_items.append(f"已删非段落块：{del_heads}")
    elif non_seg_changed:
        change_desc_items.append("含章节/音乐段或非段落区修改")
    if reordered:
        change_desc_items.append("结构顺序重排")
    change_desc = "；".join(change_desc_items) or "结构顺序微调"

    cum_note = ""
    if cumulative_changed and len(cumulative_changed) > len(changed_labels):
        cum_note = f"（自上次全量读取累计变动：{format_segment_list(cumulative_changed)}）"

    read_hint = (
        f'read_artifact(path="{filename}", segments="...")'
        if n_order
        else f'read_artifact(path="{filename}")'
    )

    if can_inline:
        if inline_body:
            stale_tail = (
                f"此前全量版本已累计大幅漂移并移出上下文，核对其他段落请先用 {read_hint} 读取；"
                if stale_full_read
                else "此前对话中的对应旧版已过期，"
            )
            header = (
                f"[工作文件更新] 自上次读取后，{filename} 已被人工编辑（{change_desc}）{cum_note}。"
                f"{stale_tail}以下为本次变动后的最新原文："
            )
            msg = f"{header}\n\n{inline_body}"
        else:
            stale_tail = (
                f"此前全量版本已累计大幅漂移并移出上下文，核对其他段落请先用 {read_hint} 读取。"
                if stale_full_read
                else "此前对话中对应的已删内容已过期。"
            )
            msg = (
                f"[工作文件更新] 自上次读取后，{filename} 已被人工编辑（{change_desc}）{cum_note}。"
                f"{stale_tail}"
            )
        return ScriptSyncDiff(
            mode="inline",
            changed_segments=tuple(changed_labels),
            deleted_segments=tuple(deleted_labels),
            non_segment_changed=non_seg_changed,
            message=msg,
        )

    msg = (
        f"[工作文件更新] 自上次读取后，{filename} 已有较大变动（{change_desc}）{cum_note}。"
        f"此前对话中的旧版全文已过期，引用或核对稿件原文前请先调用 {read_hint} 读取最新内容。"
    )
    return ScriptSyncDiff(
        mode="summary",
        changed_segments=tuple(changed_labels),
        deleted_segments=tuple(deleted_labels),
        non_segment_changed=non_seg_changed,
        message=msg,
    )
