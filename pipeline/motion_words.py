"""动效关键词毫秒级时间轴：原文-ASR 字符级对齐、WAV 指纹缓存与查找契约（M2a）。

设计边界：
- 纯函数层（对齐、查找、载荷归一化）零重依赖，导入时不拉入 mlx_whisper / torch / numpy / playwright；
- 缓存落盘于期目录 `motion/_scratch/words-segN.json`，按 `segN.wav` 的 sha256 + size + mtime_ns
  与本段配音原文指纹双校验，音频或原文变更后自动失效，绝不静默复用脏缓存；
- 仅按需针对单个动效段落触发本地 mlx-whisper 对齐，零全期额外耗时；
- 时间偏置遵循 `pipeline/asr.py` 实测注记，保留原始观测时间戳，不硬填未标定魔数。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import zhconv
from pypinyin import Style, pinyin

CACHE_SCHEMA_VERSION = 1

# DP 整型代价（避免跨平台浮点平局漂移）：
# 精确匹配 < 同音(含多音) < 同无调拼音 < 常见平翘舌/前后鼻音近似 < 缺口(插/删) < 无关替换 < 2×缺口
_COST_EXACT = 0
_COST_HOMOPHONE = 25
_COST_BASE_PY = 50
_COST_FUZZY_PY = 85
_COST_GAP = 100
_COST_UNRELATED_SUB = 160

_ASR_TAG_RE = re.compile(r"<\|[^|>]+\|>")
_SEG_HEAD_RE = re.compile(r"^##\s*段落\s*(\d+)\s*$")
_VOICEOVER_RE = re.compile(r"^\s*配音[：:]\s*(.+?)\s*$")

# 脚本原子词元：数字/小数/百分比、拉丁/希腊词、单个 CJK/假名/谚文字
_SCRIPT_TOKEN_RE = re.compile(
    r"\d+(?:\.\d+)?%?"
    r"|[A-Za-z\u00c0-\u024f\u0370-\u03ff]+(?:['’][A-Za-z\u00c0-\u024f\u0370-\u03ff]+)?"
    r"|[\u4e00-\u9fff\u3400-\u4dbf\u3040-\u30ff\uac00-\ud7af]"
)
_ARABIC_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?%?")
_CN_DIGIT_CHARS = "零一二三四五六七八九"


# ---------------------------------------------------------------------------
# 期目录段音频与稿件辅助（与 tools/motion_render.py 共用，避免循环或私有耦合）
# ---------------------------------------------------------------------------


def read_episode_script(episode: Path) -> str:
    """读取期目录稿件原文（优先 `02-script.md`，回退 `02-script.draft.md`）。"""
    for name in ("02-script.md", "02-script.draft.md"):
        p = episode / name
        if p.is_file():
            return p.read_text(encoding="utf-8")
    return ""


def load_episode_manifest(episode: Path) -> dict[str, Any] | None:
    """读取期目录 `03-audio/manifest.json`（缺失或损坏返回 None）。"""
    mf = episode / "03-audio" / "manifest.json"
    if not mf.is_file():
        return None
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def extract_segment_timing(
    manifest_data: dict[str, Any] | None,
    seg: int,
) -> tuple[float | None, list[dict[str, Any]]]:
    """从 manifest.json 字典提取第 seg 段实测时长与分句起点列表（纯函数）。"""
    if not manifest_data:
        return None, []
    hit = next((s for s in manifest_data.get("segments") or [] if s.get("index") == seg), None)
    if hit is None:
        return None, []
    duration = float(hit["duration"])
    sentences = [
        {"text": x["text"], "start": float(x["start"]), "duration": float(x["duration"])}
        for x in hit.get("sentences") or []
    ]
    return duration, sentences


def load_segment_timing(episode: Path, seg: int) -> tuple[float, list[dict[str, Any]]]:
    """读取期目录 `03-audio/manifest.json` 中第 seg 段的总时长与逐句起点（缺失时抛 ValueError）。"""
    mf = episode / "03-audio" / "manifest.json"
    if not mf.is_file():
        raise ValueError(f"找不到 {mf}（--episode 要指向已配音的期目录）")
    dur, sentences = extract_segment_timing(json.loads(mf.read_text(encoding="utf-8")), seg)
    if dur is None:
        raise ValueError(f"{mf} 里没有段落 {seg}")
    return dur, sentences


def resolve_segment_wav(
    episode: Path,
    seg_idx: int,
    manifest_data: dict[str, Any] | None = None,
) -> Path | None:
    """定位第 seg_idx 段配音 WAV：优先用 manifest.json 的 file 字段，再按零填充与非零填充回退。"""
    audio_dir = episode / "03-audio"
    if manifest_data:
        for s in manifest_data.get("segments") or []:
            if s.get("index") == seg_idx and s.get("file"):
                cand = audio_dir / str(s["file"])
                if cand.is_file():
                    return cand
    for name in (f"seg-{seg_idx:02d}.wav", f"seg-{seg_idx}.wav"):
        cand = audio_dir / name
        if cand.is_file():
            return cand
    return None


def extract_segment_script_text(script_text: str, seg: int) -> str:
    """从稿件文本提取第 seg 段的 `配音：` 字段（纯函数）。"""
    cur_seg: int | None = None
    for raw in script_text.replace("\r\n", "\n").splitlines():
        line = raw.strip()
        if not line:
            continue
        m_seg = _SEG_HEAD_RE.match(line)
        if m_seg:
            cur_seg = int(m_seg.group(1))
            continue
        if line.startswith("## "):
            cur_seg = None
            continue
        if cur_seg == seg:
            m_vo = _VOICEOVER_RE.match(raw)
            if m_vo:
                return m_vo.group(1).strip()
    return ""


# ---------------------------------------------------------------------------
# 语音与数字归一化（供原文-ASR 确定性对齐）
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _zh_single_char_tables() -> tuple[dict[str, str], dict[str, tuple[str, ...]]]:
    """返回 `(t2s, s2trads)` 单字繁→简映射及反向表（源自 zhconv `zh-cn`，仅含字母数字单字）。"""
    t2s: dict[str, str] = {}
    rev: dict[str, list[str]] = {}
    for k, v in zhconv.zhconv.getdict("zh-cn").items():
        if len(k) == 1 and len(v) == 1 and k != v and k.isalnum() and v.isalnum():
            t2s[k] = v
            rev.setdefault(v, []).append(k)
    return t2s, {s: tuple(sorted(ts)) for s, ts in rev.items()}


def normalize_lookup_text(text: str) -> str:
    """关键词精确查找统一归一化（单字繁→简折叠、去标点空白、拉丁小写；与 JS `MOTION.findWord` 同口径）。"""
    t2s, _ = _zh_single_char_tables()
    return "".join(t2s.get(ch, ch) for ch in str(text) if ch.isalnum() or ch == "%").lower()


def build_segment_zh_map(words: list[dict[str, Any]] | None) -> dict[str, str]:
    """为当前段词表提取最小繁→简映射表（仅覆盖段内汉字及其繁体变体，供 JS 端零依赖同口径查找）。"""
    if not words:
        return {}
    t2s, s2trads = _zh_single_char_tables()
    out: dict[str, str] = {}
    for item in words:
        if not isinstance(item, dict):
            continue
        for ch in str(item.get("word", "")):
            simp = t2s.get(ch, ch)
            for trad in s2trads.get(simp, ()):
                out[trad] = simp
    return out


def tokenize_script_units(script_text: str) -> list[str]:
    """将配音原文拆分为面向 `MOTION.words` 的原子词元（保留原文字符形态）。"""
    if not script_text:
        return []
    return _SCRIPT_TOKEN_RE.findall(script_text)


def _int_to_cn_spoken(n: int) -> str:
    """非负整数 → 口语中文读法（用于把 ASR/原文数字投影到同一音节空间做对齐）。"""
    if n < 0:
        return "".join(_CN_DIGIT_CHARS[int(c)] for c in str(abs(n)))
    if n < 10:
        return _CN_DIGIT_CHARS[n]
    if n < 20:
        return "十" + (_CN_DIGIT_CHARS[n % 10] if n % 10 else "")
    if n < 100:
        return _CN_DIGIT_CHARS[n // 10] + "十" + (_CN_DIGIT_CHARS[n % 10] if n % 10 else "")
    if n < 1000:
        h, rem = divmod(n, 100)
        head = _CN_DIGIT_CHARS[h] + "百"
        if rem == 0:
            return head
        if rem < 10:
            return head + "零" + _CN_DIGIT_CHARS[rem]
        if rem < 20:
            return head + "一" + _int_to_cn_spoken(rem)
        return head + _int_to_cn_spoken(rem)
    if n < 10000:
        th, rem = divmod(n, 1000)
        head = _CN_DIGIT_CHARS[th] + "千"
        if rem == 0:
            return head
        if rem < 10:
            return head + "零" + _CN_DIGIT_CHARS[rem]
        if rem < 20:
            return head + "零一" + _int_to_cn_spoken(rem)
        if rem < 100:
            return head + "零" + _int_to_cn_spoken(rem)
        return head + _int_to_cn_spoken(rem)
    if n < 100_000_000:
        wan, rem = divmod(n, 10000)
        head = _int_to_cn_spoken(wan) + "万"
        if rem == 0:
            return head
        if rem < 10:
            return head + "零" + _CN_DIGIT_CHARS[rem]
        if rem < 20:
            return head + "零一" + _int_to_cn_spoken(rem)
        if rem < 1000:
            return head + "零" + _int_to_cn_spoken(rem)
        return head + _int_to_cn_spoken(rem)
    return "".join(_CN_DIGIT_CHARS[int(c)] for c in str(n))


def _number_token_to_cn(raw: str) -> str:
    """把单个阿拉伯数字/小数/百分比词元转为对齐用中文读法（如 `48`→`四十八`、`50%`→`百分之五十`）。"""
    is_pct = raw.endswith("%")
    body = raw[:-1] if is_pct else raw
    if "." in body:
        int_part, frac_part = body.split(".", 1)
        int_cn = (
            "".join(_CN_DIGIT_CHARS[int(c)] for c in int_part)
            if len(int_part) > 1 and int_part.startswith("0")
            else _int_to_cn_spoken(int(int_part))
        )
        frac_cn = "".join(_CN_DIGIT_CHARS[int(c)] for c in frac_part)
        spoken = f"{int_cn}点{frac_cn}"
    elif len(body) > 1 and body.startswith("0"):
        spoken = "".join(_CN_DIGIT_CHARS[int(c)] for c in body)
    else:
        val = int(body)
        # 顶层独立四位年份 1900–2099（非整千 2000 且非百分比）口播常逐位读：2011 → 二零一一
        if not is_pct and len(body) == 4 and 1900 <= val <= 2099 and val != 2000:
            spoken = "".join(_CN_DIGIT_CHARS[int(c)] for c in body)
        else:
            spoken = _int_to_cn_spoken(val)
    return f"百分之{spoken}" if is_pct else spoken


def _to_alignment_chars(text: str) -> list[str]:
    """将文本投影为用于对齐比对的字符序列（繁转简、数字口语化、去标点空白、拉丁小写）。"""
    cleaned = _ASR_TAG_RE.sub("", text)
    simp = zhconv.convert(cleaned, "zh-cn")
    expanded = _ARABIC_TOKEN_RE.sub(lambda m: _number_token_to_cn(m.group(0)), simp)
    return [ch.lower() for ch in expanded if ch.isalnum()]


def _is_hanzi(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def _fuzzy_pinyin(py: str) -> str:
    """将无调拼音折叠到常见普通话 ASR 混淆等价类（平翘舌与前后鼻音）。"""
    if py.startswith(("zh", "ch", "sh")):
        py = py[0] + py[2:]
    if py.endswith(("ing", "eng", "ang")):
        py = py[:-1]
    return py


@dataclass(frozen=True)
class _CharSig:
    char: str
    is_hanzi: bool
    tone_pys: frozenset[str]
    base_pys: frozenset[str]
    fuzzy_pys: frozenset[str]


@lru_cache(maxsize=8192)
def _char_sig(ch: str) -> _CharSig:
    if not _is_hanzi(ch):
        return _CharSig(ch, False, frozenset(), frozenset(), frozenset())
    tone_raw = pinyin(ch, style=Style.TONE3, heteronym=True, errors=lambda s: [s])
    base_raw = pinyin(ch, style=Style.NORMAL, heteronym=True, errors=lambda s: [s])
    tone_set = frozenset(tone_raw[0]) if tone_raw else frozenset()
    base_set = frozenset(base_raw[0]) if base_raw else frozenset()
    fuzzy_set = frozenset(_fuzzy_pinyin(p) for p in base_set)
    return _CharSig(ch, True, tone_set, base_set, fuzzy_set)


def _sub_cost(a: _CharSig, b: _CharSig) -> int:
    if a.char == b.char:
        return _COST_EXACT
    if a.is_hanzi and b.is_hanzi:
        if a.tone_pys & b.tone_pys:
            return _COST_HOMOPHONE
        if a.base_pys & b.base_pys:
            return _COST_BASE_PY
        if a.fuzzy_pys & b.fuzzy_pys:
            return _COST_FUZZY_PY
    return _COST_UNRELATED_SUB


@dataclass(frozen=True)
class _ScriptUnit:
    tok_idx: int
    sig: _CharSig


@dataclass(frozen=True)
class _AsrUnit:
    sig: _CharSig
    start: float
    end: float


def _finite_float(val: object) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _expand_asr_units(asr_words: list[dict[str, Any]]) -> list[_AsrUnit]:
    units: list[_AsrUnit] = []
    for item in asr_words:
        if not isinstance(item, dict):
            continue
        st = _finite_float(item.get("start"))
        ed = _finite_float(item.get("end"))
        if st is None or ed is None or st < 0.0 or ed < 0.0:
            continue
        st = max(0.0, st)
        ed = max(st, ed)
        chars = _to_alignment_chars(str(item.get("word", "")))
        if not chars:
            continue
        k = len(chars)
        span = ed - st
        for idx, ch in enumerate(chars):
            u_st = st + span * (idx / k)
            u_ed = st + span * ((idx + 1) / k)
            units.append(_AsrUnit(_char_sig(ch), u_st, u_ed))
    return units


def _expand_script_units(tokens: list[str]) -> tuple[list[_ScriptUnit], list[int]]:
    units: list[_ScriptUnit] = []
    weights: list[int] = []
    for tok_idx, tok in enumerate(tokens):
        chars = _to_alignment_chars(tok)
        if not chars:
            chars = [tok.lower()]
        weights.append(len(chars))
        for ch in chars:
            units.append(_ScriptUnit(tok_idx, _char_sig(ch)))
    return units, weights


def align_script_words_with_stats(
    script_text: str,
    asr_words: list[dict[str, Any]],
    *,
    duration: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """纯函数：将 `02-script.md` 本段原文与 Whisper 词级时间表做确定性 DP 对齐。

    返回 `(aligned_words, stats)`：
    - `aligned_words`：以原文词元为主键的时间轴 `[{"word", "start", "end", "startMs", "endMs"}]`；
    - `stats`：记录 `total_tokens` / `matched_tokens`（精确或同音/近音命中）/ `aligned_tokens` /
      `interpolated_tokens` / `coverage`。
    """
    tokens = tokenize_script_units(script_text)
    a_units = _expand_asr_units(asr_words) if (tokens and asr_words) else []
    if not tokens or not a_units:
        return [], {
            "total_tokens": len(tokens),
            "matched_tokens": 0,
            "aligned_tokens": 0,
            "interpolated_tokens": 0,
            "coverage": 0.0,
        }

    s_units, tok_weights = _expand_script_units(tokens)
    m, n = len(s_units), len(a_units)

    # Needleman-Wunsch 全局对齐（确定性平局序：diag <= up <= left）
    dp: list[list[int]] = [[0] * (n + 1) for _ in range(m + 1)]
    bt: list[list[int]] = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(1, m + 1):
        dp[i][0] = i * _COST_GAP
        bt[i][0] = 1
    for j in range(1, n + 1):
        dp[0][j] = j * _COST_GAP
        bt[0][j] = 2

    for i in range(1, m + 1):
        s_sig = s_units[i - 1].sig
        prev_row = dp[i - 1]
        cur_row = dp[i]
        bt_row = bt[i]
        for j in range(1, n + 1):
            c_diag = prev_row[j - 1] + _sub_cost(s_sig, a_units[j - 1].sig)
            c_up = prev_row[j] + _COST_GAP
            c_left = cur_row[j - 1] + _COST_GAP
            if c_diag <= c_up and c_diag <= c_left:
                cur_row[j] = c_diag
                bt_row[j] = 0
            elif c_up <= c_left:
                cur_row[j] = c_up
                bt_row[j] = 1
            else:
                cur_row[j] = c_left
                bt_row[j] = 2

    # 回溯拿到 (script_unit_idx, asr_unit_idx, pair_cost)
    pairs: list[tuple[int, int, int]] = []
    i, j = m, n
    while i > 0 or j > 0:
        op = bt[i][j]
        if i > 0 and j > 0 and op == 0:
            cost = _sub_cost(s_units[i - 1].sig, a_units[j - 1].sig)
            pairs.append((i - 1, j - 1, cost))
            i -= 1
            j -= 1
        elif i > 0 and (j == 0 or op == 1):
            i -= 1
        else:
            j -= 1
    pairs.reverse()

    num_tok = len(tokens)
    tok_pairs: list[list[tuple[int, int]]] = [[] for _ in range(num_tok)]
    for s_idx, a_idx, cost in pairs:
        tok_pairs[s_units[s_idx].tok_idx].append((a_idx, cost))

    starts: list[float | None] = [None] * num_tok
    ends: list[float | None] = [None] * num_tok
    phonetic_matched = 0
    aligned_count = 0
    first_matched_a: int | None = None
    last_matched_a: int | None = None

    for t_idx in range(num_tok):
        hits = tok_pairs[t_idx]
        if not hits:
            continue
        a_indices = [a_i for a_i, _ in hits]
        starts[t_idx] = min(a_units[a_i].start for a_i in a_indices)
        ends[t_idx] = max(a_units[a_i].end for a_i in a_indices)
        aligned_count += 1
        if any(c < _COST_UNRELATED_SUB for _, c in hits):
            phonetic_matched += 1
        if first_matched_a is None:
            first_matched_a = min(a_indices)
        last_matched_a = max(a_indices)

    cap = _finite_float(duration)
    if cap is not None and cap < 0.0:
        cap = 0.0

    # 对齐缺口线性插值（按词元权重分配相邻锚点间的真实音频窗口）
    if aligned_count == 0:
        lo_t = a_units[0].start
        hi_t = max(lo_t, a_units[-1].end)
        total_w = sum(tok_weights) or 1
        acc = 0
        for t_idx, w in enumerate(tok_weights):
            starts[t_idx] = lo_t + (hi_t - lo_t) * (acc / total_w)
            acc += w
            ends[t_idx] = lo_t + (hi_t - lo_t) * (acc / total_w)
    else:
        idx = 0
        while idx < num_tok:
            if starts[idx] is not None:
                idx += 1
                continue
            run_end = idx
            while run_end + 1 < num_tok and starts[run_end + 1] is None:
                run_end += 1

            if idx > 0:
                left_t = float(ends[idx - 1])  # type: ignore[arg-type]
            else:
                left_t = a_units[0].start if (first_matched_a is not None and first_matched_a > 0) else 0.0

            if run_end + 1 < num_tok:
                right_t = float(starts[run_end + 1])  # type: ignore[arg-type]
            elif last_matched_a is not None and last_matched_a + 1 < len(a_units):
                right_t = max(left_t, a_units[-1].end)
            elif cap is not None:
                right_t = max(left_t, cap)
            else:
                right_t = max(left_t, a_units[-1].end)

            right_t = max(left_t, right_t)
            total_w = sum(tok_weights[idx : run_end + 1]) or 1
            acc = 0
            for k in range(idx, run_end + 1):
                starts[k] = left_t + (right_t - left_t) * (acc / total_w)
                acc += tok_weights[k]
                ends[k] = left_t + (right_t - left_t) * (acc / total_w)
            idx = run_end + 1

    # 单调性与时长界钳制
    out: list[dict[str, Any]] = []
    prev_st = 0.0
    for tok, raw_st, raw_ed in zip(tokens, starts, ends):
        st = max(prev_st, max(0.0, 0.0 if raw_st is None else float(raw_st)))
        ed = max(st, st if raw_ed is None else float(raw_ed))
        if cap is not None:
            st = min(st, cap)
            ed = max(st, min(ed, cap))
        st_r = round(st, 3)
        ed_r = round(max(st_r, ed), 3)
        st_ms = int(round(st_r * 1000))
        ed_ms = max(st_ms, int(round(ed_r * 1000)))
        out.append({
            "word": tok,
            "start": st_r,
            "end": ed_r,
            "startMs": st_ms,
            "endMs": ed_ms,
        })
        prev_st = st

    stats = {
        "total_tokens": num_tok,
        "matched_tokens": phonetic_matched,
        "aligned_tokens": aligned_count,
        "interpolated_tokens": num_tok - aligned_count,
        "coverage": round(phonetic_matched / num_tok, 3) if num_tok else 0.0,
    }
    return out, stats


def align_script_words(
    script_text: str,
    asr_words: list[dict[str, Any]],
    *,
    duration: float | None = None,
) -> list[dict[str, Any]]:
    """纯函数：将本段原文与 Whisper 词级时间表对齐，返回 `MOTION.words` 列表。"""
    words, _ = align_script_words_with_stats(script_text, asr_words, duration=duration)
    return words


# ---------------------------------------------------------------------------
# 载荷归一化与关键词查找契约（Python 侧 + 浏览器端 JS 助手同口径）
# ---------------------------------------------------------------------------


def normalize_payload_words(words: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """校验并归一化 `MOTION.words` 载荷列表（纯函数）。"""
    if words is None:
        return []
    if not isinstance(words, list):
        raise ValueError(f"words 必须为列表或 None（实得 {type(words).__name__}）")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(words):
        if not isinstance(item, dict):
            raise ValueError(f"words[{idx}] 必须为字典（实得 {type(item).__name__}）")
        word = item.get("word")
        if not isinstance(word, str) or not word.strip():
            raise ValueError(f"words[{idx}].word 必须为非空字符串")
        st = _finite_float(item.get("start"))
        ed = _finite_float(item.get("end"))
        if st is None or ed is None or st < 0.0 or ed < st:
            raise ValueError(f"words[{idx}] 时间非法（start={item.get('start')!r}, end={item.get('end')!r}）")
        st_r = round(st, 3)
        ed_r = round(max(st_r, ed), 3)
        st_ms = int(round(st_r * 1000))
        ed_ms = max(st_ms, int(round(ed_r * 1000)))
        out.append({
            "word": word,
            "start": st_r,
            "end": ed_r,
            "startMs": st_ms,
            "endMs": ed_ms,
        })
    return out


_LOOKUP_GAP_SENTINEL = "\x00"


def _build_lookup_index(
    words: list[dict[str, Any]],
) -> tuple[str, list[int], list[int], list[int]]:
    chars: list[str] = []
    entry_idx: list[int] = []
    char_off: list[int] = []
    entry_len: list[int] = []

    def _push_gap() -> None:
        if chars and chars[-1] != _LOOKUP_GAP_SENTINEL:
            chars.append(_LOOKUP_GAP_SENTINEL)
            entry_idx.append(-1)
            char_off.append(0)
            entry_len.append(0)

    for idx, item in enumerate(words):
        if not isinstance(item, dict):
            _push_gap()
            continue
        st = _finite_float(item.get("start"))
        ed = _finite_float(item.get("end"))
        if st is None or ed is None or st < 0.0 or ed < 0.0:
            _push_gap()
            continue
        norm = normalize_lookup_text(str(item.get("word", "")))
        if not norm:
            continue
        n = len(norm)
        for k, ch in enumerate(norm):
            chars.append(ch)
            entry_idx.append(idx)
            char_off.append(k)
            entry_len.append(n)
    return "".join(chars), entry_idx, char_off, entry_len


def _materialize_lookup_hit(
    words: list[dict[str, Any]],
    query: str,
    occurrence: int,
    pos: int,
    match_len: int,
    entry_idx: list[int],
    char_off: list[int],
    entry_len: list[int],
    *,
    match_mode: str,
) -> dict[str, Any]:
    end_pos = pos + match_len - 1
    first_i, last_i = entry_idx[pos], entry_idx[end_pos]
    first_e, last_e = words[first_i], words[last_i]
    f_st = float(first_e["start"])
    f_ed = max(f_st, float(first_e["end"]))
    l_st = float(last_e["start"])
    l_ed = max(l_st, float(last_e["end"]))

    start = f_st if char_off[pos] == 0 else f_st + (f_ed - f_st) * (char_off[pos] / entry_len[pos])
    end = (
        l_ed
        if char_off[end_pos] == entry_len[end_pos] - 1
        else l_st + (l_ed - l_st) * ((char_off[end_pos] + 1) / entry_len[end_pos])
    )
    r_start = round(start, 3)
    r_end = round(max(start, end), 3)
    seen_i: list[int] = []
    for ei in entry_idx[pos : end_pos + 1]:
        if ei >= 0 and (not seen_i or seen_i[-1] != ei):
            seen_i.append(ei)
    raw_slice = "".join(str(words[ei].get("word", "")) for ei in seen_i)
    return {
        "word": raw_slice,
        "query": query,
        "start": r_start,
        "end": r_end,
        "startMs": int(round(r_start * 1000)),
        "endMs": int(round(r_end * 1000)),
        "index": first_i,
        "endIndex": last_i,
        "occurrence": occurrence,
        "matchMode": match_mode,
    }


def _char_base_py_set(ch: str) -> frozenset[str]:
    sig = _char_sig(ch)
    return sig.base_pys if sig.is_hanzi and sig.base_pys else frozenset({ch})


def find_word_timing(
    words: list[dict[str, Any]],
    query: str,
    occurrence: int = 0,
    *,
    fuzzy: bool = True,
) -> dict[str, Any] | None:
    """按原文子串查询第 `occurrence`（0-based）次出现的毫秒起止区间（纯函数）。

    - `fuzzy=False`：精确子串匹配（去标点/空白/英文大小写，单字繁→简归一），与浏览器端 JS
      `MOTION.findWord`（经 `build_words_helper_js` 注入段内繁简映射表后）保持 100% 同口径；
    - `fuzzy=True`：仅 Python 侧 API 支持的无调拼音序列回退（含多音字，按文档顺序单趟扫描不碰撞；
      浏览器端 JS `MOTION.findWord` 不做拼音模糊匹配）。
    """
    if isinstance(occurrence, bool) or not isinstance(occurrence, int) or occurrence < 0:
        return None
    if not words or not isinstance(query, str):
        return None
    needle = normalize_lookup_text(query)
    if not needle:
        return None

    haystack, entry_idx, char_off, entry_len = _build_lookup_index(words)
    if not haystack or len(needle) > len(haystack):
        return None

    n_len = len(needle)
    if not fuzzy:
        pos = -1
        search_from = 0
        for _ in range(occurrence + 1):
            pos = haystack.find(needle, search_from)
            if pos == -1:
                return None
            search_from = pos + n_len
        return _materialize_lookup_hit(
            words, query, occurrence, pos, n_len, entry_idx, char_off, entry_len, match_mode="exact"
        )

    needle_pys = [_char_base_py_set(ch) for ch in needle]
    hay_pys = [_char_base_py_set(ch) for ch in haystack]
    h_len = len(hay_pys)
    seen = 0
    i = 0
    while i <= h_len - n_len:
        is_exact = haystack[i : i + n_len] == needle
        is_pinyin = (not is_exact) and all(bool(hay_pys[i + k] & needle_pys[k]) for k in range(n_len))
        if is_exact or is_pinyin:
            if seen == occurrence:
                return _materialize_lookup_hit(
                    words, query, occurrence, i, n_len, entry_idx, char_off, entry_len,
                    match_mode="exact" if is_exact else "pinyin",
                )
            seen += 1
            i += n_len
        else:
            i += 1
    return None


def word_start_ms(
    words: list[dict[str, Any]],
    query: str,
    occurrence: int = 0,
    *,
    fallback: int | None = None,
    fuzzy: bool = True,
) -> int | None:
    """查询关键词第 `occurrence` 次出现的毫秒起点；未命中返回 `fallback`。"""
    hit = find_word_timing(words, query, occurrence, fuzzy=fuzzy)
    return int(hit["startMs"]) if hit is not None else fallback


def word_start_sec(
    words: list[dict[str, Any]],
    query: str,
    occurrence: int = 0,
    *,
    fallback: float | None = None,
    fuzzy: bool = True,
) -> float | None:
    """查询关键词第 `occurrence` 次出现的秒级起点；未命中返回 `fallback`。"""
    hit = find_word_timing(words, query, occurrence, fuzzy=fuzzy)
    return float(hit["start"]) if hit is not None else fallback


# ---------------------------------------------------------------------------
# 浏览器端 window.MOTION 确定性查词助手（紧随 GUARD_JS 注入）
# ---------------------------------------------------------------------------

# 渲染期间禁用的非确定性来源：调用即抛错，不静默替换成固定值——
# 替换会让「页面写错了」变成「画面不动」，后者肉眼才看得出。
GUARD_JS = """
(() => {
  const ban = (name) => () => {
    throw new Error(`motion: 渲染期间不能调用 ${name}，画面只能是 renderFrame(t) 的 t 的函数`);
  };
  Math.random = ban('Math.random');
  const RealDate = Date;
  globalThis.Date = new Proxy(RealDate, {
    construct(target, args) {
      if (!args.length) ban('new Date()')();
      return Reflect.construct(target, args);
    },
    apply() { ban('Date()')(); },
  });
  RealDate.now = ban('Date.now');
  performance.now = ban('performance.now');
  window.requestAnimationFrame = ban('requestAnimationFrame');
  window.MOTION = __MOTION__;
})();
"""

MOTION_WORDS_HELPER_JS = """
(() => {
  const M = window.MOTION;
  if (!M || typeof M !== 'object') return;
  if (!Array.isArray(M.words)) M.words = [];

  const zhMap = Object.assign(Object.create(null), /*__ZH_T2S__*/{});
  const hasZhMap = Object.keys(zhMap).length > 0;
  const norm = (s) => {
    const cleaned = String(s == null ? '' : s).replace(/[^\\p{L}\\p{N}%]+/gu, '').toLowerCase();
    return hasZhMap ? Array.from(cleaned, (c) => zhMap[c] || c).join('') : cleaned;
  };
  const isValidSec = (v) => typeof v === 'number' && Number.isFinite(v) && v >= 0;

  const buildIndex = (words) => {
    const chars = [];
    const entryIdx = [];
    const charOff = [];
    const entryLen = [];
    const pushGap = () => {
      if (chars.length && chars[chars.length - 1] !== '\\x00') {
        chars.push('\\x00');
        entryIdx.push(-1);
        charOff.push(0);
        entryLen.push(0);
      }
    };
    for (let i = 0; i < words.length; i++) {
      const e = words[i];
      if (!e || typeof e !== 'object' || !isValidSec(e.start) || !isValidSec(e.end)) {
        pushGap();
        continue;
      }
      const t = norm(e.word);
      if (!t) continue;
      for (let k = 0; k < t.length; k++) {
        chars.push(t[k]);
        entryIdx.push(i);
        charOff.push(k);
        entryLen.push(t.length);
      }
    }
    return { haystack: chars.join(''), entryIdx, charOff, entryLen };
  };

  const findWord = (query, occurrence = 0) => {
    if (!Number.isInteger(occurrence) || occurrence < 0) return null;
    if (typeof query !== 'string') return null;
    const needle = norm(query);
    if (!needle) return null;
    const words = Array.isArray(M.words) ? M.words : [];
    const idx = buildIndex(words);
    if (!idx.haystack) return null;

    let from = 0;
    let pos = -1;
    for (let seen = 0; seen <= occurrence; seen++) {
      pos = idx.haystack.indexOf(needle, from);
      if (pos === -1) return null;
      from = pos + needle.length;
    }

    const endPos = pos + needle.length - 1;
    const firstI = idx.entryIdx[pos];
    const lastI = idx.entryIdx[endPos];
    const firstE = words[firstI];
    const lastE = words[lastI];
    const fStart = Number(firstE.start);
    const fEnd = Math.max(fStart, Number(firstE.end));
    const lStart = Number(lastE.start);
    const lEnd = Math.max(lStart, Number(lastE.end));

    const start =
      idx.charOff[pos] === 0
        ? fStart
        : fStart + (fEnd - fStart) * (idx.charOff[pos] / idx.entryLen[pos]);
    const end =
      idx.charOff[endPos] === idx.entryLen[endPos] - 1
        ? lEnd
        : lStart + (lEnd - lStart) * ((idx.charOff[endPos] + 1) / idx.entryLen[endPos]);

    const rStart = Math.round(start * 1000) / 1000;
    const rEnd = Math.round(Math.max(start, end) * 1000) / 1000;
    let rawSlice = '';
    let prevEi = -1;
    for (let p = pos; p <= endPos; p++) {
      const ei = idx.entryIdx[p];
      if (ei >= 0 && ei !== prevEi) {
        const w = words[ei];
        if (w && typeof w.word === 'string') rawSlice += w.word;
        prevEi = ei;
      }
    }
    return {
      word: rawSlice, query, start: rStart, end: rEnd,
      startMs: Math.round(rStart * 1000), endMs: Math.round(rEnd * 1000),
      index: firstI, endIndex: lastI, occurrence,
    };
  };

  const wordMs = (query, occurrence = 0, fallback = null) => {
    const hit = findWord(query, occurrence);
    return hit ? hit.startMs : fallback;
  };
  const wordSec = (query, occurrence = 0, fallback = null) => {
    const hit = findWord(query, occurrence);
    return hit ? hit.start : fallback;
  };
  Object.defineProperties(M, {
    findWord: { value: findWord, enumerable: false, configurable: true },
    wordMs: { value: wordMs, enumerable: false, configurable: true },
    wordSec: { value: wordSec, enumerable: false, configurable: true },
  });
})();
"""


def build_words_helper_js(words: list[dict[str, Any]] | None = None) -> str:
    """构造注入页面的 JS 查词助手脚本（内联段内最小单字繁→简映射，精确查找与 Python `fuzzy=False` 同口径）。"""
    zh_map = build_segment_zh_map(words)
    return MOTION_WORDS_HELPER_JS.replace("/*__ZH_T2S__*/{}", json.dumps(zh_map, ensure_ascii=False), 1)


# ---------------------------------------------------------------------------
# 缓存管理与 WAV 指纹失效（motion/_scratch/words-segN.json）
# ---------------------------------------------------------------------------


def words_cache_path(
    episode: Path,
    seg: int,
    *,
    scratch_dir: Path | None = None,
) -> Path:
    """单段词级时间轴缓存路径（默认 `<episode>/motion/_scratch/words-segN.json`）。"""
    base = scratch_dir if scratch_dir is not None else (episode / "motion" / "_scratch")
    return base / f"words-seg{seg}.json"


def wav_fingerprint(wav_path: Path) -> dict[str, Any]:
    """计算 WAV 文件指纹（内容 sha256 + 字节大小 + 纳秒修改时间）。"""
    st = wav_path.stat()
    h = hashlib.sha256()
    with wav_path.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return {
        "sha256": h.hexdigest(),
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
    }


def script_fingerprint(script_text: str) -> str:
    """计算单段配音原文的 sha256 指纹（用于稿件改动时自动失效缓存）。"""
    return hashlib.sha256(script_text.strip().encode("utf-8")).hexdigest()


def fingerprint_matches(cached: object, current: dict[str, Any]) -> bool:
    """校验缓存记录的 WAV 指纹与当前磁盘 WAV 是否完全一致（sha256 + size + mtime_ns）。"""
    if not isinstance(cached, dict):
        return False
    c_sha, c_size, c_mtime = cached.get("sha256"), cached.get("size"), cached.get("mtime_ns")
    if not isinstance(c_sha, str) or isinstance(c_size, bool) or isinstance(c_mtime, bool):
        return False
    return (
        c_sha == current.get("sha256")
        and c_size == current.get("size")
        and c_mtime == current.get("mtime_ns")
    )


def load_cached_word_timings(
    cache_path: Path,
    *,
    wav_path: Path,
    seg: int,
    script_text: str | None = None,
) -> tuple[list[dict[str, Any]] | None, str]:
    """读取并校验词级时间轴缓存。返回 `(words, "hit")` 或 `(None, reason)`。"""
    if not cache_path.is_file():
        return None, "missing"
    if not wav_path.is_file():
        return None, "wav_missing"
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "corrupt"
    if not isinstance(data, dict):
        return None, "corrupt"
    schema_ver = data.get("schema_version")
    if isinstance(schema_ver, bool) or schema_ver != CACHE_SCHEMA_VERSION:
        return None, "schema_mismatch"
    cached_seg = data.get("seg")
    if isinstance(cached_seg, bool) or cached_seg != seg:
        return None, "seg_mismatch"

    cur_fp = wav_fingerprint(wav_path)
    if not fingerprint_matches(data.get("wav_fingerprint"), cur_fp):
        return None, "wav_changed"

    cached_sha = data.get("script_sha256")
    has_cached_sha = isinstance(cached_sha, str) and bool(cached_sha.strip())
    cur_script = (script_text or "").strip()
    if has_cached_sha:
        if not cur_script:
            return None, "script_missing"
        if cached_sha != script_fingerprint(cur_script):
            return None, "script_changed"
    elif cur_script or (cached_sha is not None and cached_sha != ""):
        return None, "script_changed"

    raw_words = data.get("words")
    if not isinstance(raw_words, list) or not raw_words:
        return None, "invalid_words"
    try:
        normalized = normalize_payload_words(raw_words)
    except ValueError:
        return None, "invalid_words"
    return normalized, "hit"


def save_word_timings_cache(
    cache_path: Path,
    *,
    seg: int,
    wav_path: Path,
    script_text: str,
    words: list[dict[str, Any]],
    wav_fp: dict[str, Any] | None = None,
    stats: dict[str, Any] | None = None,
    duration: float | None = None,
    backend: str = "mlx_whisper_local",
    repo: str | None = None,
    timing_bias_note: str | None = None,
) -> Path:
    """原子落盘单段词级时间轴缓存 JSON（附 WAV 指纹、原文指纹与实测偏置注记）。"""
    normalized = normalize_payload_words(words)
    if wav_fp is not None:
        if not wav_path.is_file() or not fingerprint_matches(wav_fp, wav_fingerprint(wav_path)):
            raise RuntimeError(f"音频 {wav_path.name} 在对齐期间发生变化，已拒绝写入过期词级时间轴缓存")
        fp = dict(wav_fp)
    else:
        fp = wav_fingerprint(wav_path)
    clean_script = script_text.strip()
    payload: dict[str, Any] = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "seg": seg,
        "wav_file": wav_path.name,
        "wav_fingerprint": fp,
        "script_sha256": script_fingerprint(clean_script) if clean_script else "",
        "script_text": clean_script,
        "duration": duration,
        "backend": backend,
        "repo": repo,
        "timing_bias_ms": 0,
        "timing_bias_note": timing_bias_note or "",
        "stats": dict(stats or {}),
        "words": normalized,
    }
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{cache_path.name}.", suffix=".tmp", dir=str(cache_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        tmp_path.replace(cache_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return cache_path


def resolve_episode_word_timings(
    episode: Path,
    seg: int,
    *,
    script_text: str | None = None,
    manifest_data: dict[str, Any] | None = None,
    duration: float | None = None,
    compute: bool = False,
    language: str = "zh",
    scratch_dir: Path | None = None,
) -> dict[str, Any]:
    """按需解析单段词级时间轴（优先读有效缓存；仅 `compute=True` 且缓存未命中/失效时跑本地 ASR）。

    返回值字典键：
    - `words`: `list[dict]`（未启用或缓存失效回退时为 `[]`）
    - `status`: `"cache_hit"` | `"computed"` | `"disabled"` | `"stale:<reason>"`
    - `cache_path`: 命中或新落盘缓存的路径字符串，否则 `None`
    - `warning`: 非阻塞告警字符串（例如发现脏缓存已忽略），无则为 `None`
    """
    mf = manifest_data if manifest_data is not None else load_episode_manifest(episode)
    mf_dur, mf_sentences = extract_segment_timing(mf, seg)
    eff_dur = duration if duration is not None else mf_dur

    eff_script = (script_text or "").strip()
    if not eff_script:
        eff_script = extract_segment_script_text(read_episode_script(episode), seg)
    if not eff_script and mf_sentences:
        eff_script = "".join(str(s.get("text", "")) for s in mf_sentences).strip()

    wav_path = resolve_segment_wav(episode, seg, mf)
    cache_file = words_cache_path(episode, seg, scratch_dir=scratch_dir)

    if cache_file.is_file():
        if wav_path is None:
            if not compute:
                return {
                    "words": [],
                    "status": "stale:wav_missing",
                    "cache_path": None,
                    "warning": f"词级时间轴缓存 {cache_file} 无法校验（缺少段落 {seg} 配音 WAV），已忽略",
                }
        else:
            cached, reason = load_cached_word_timings(
                cache_file,
                wav_path=wav_path,
                seg=seg,
                script_text=eff_script or None,
            )
            if cached is not None:
                return {
                    "words": cached,
                    "status": "cache_hit",
                    "cache_path": str(cache_file),
                    "warning": None,
                }
            if not compute:
                return {
                    "words": [],
                    "status": f"stale:{reason}",
                    "cache_path": None,
                    "warning": (
                        f"词级时间轴缓存 {cache_file} 已失效（{reason}），已忽略；"
                        "加 --word-timings 可按当前音频重新对齐"
                    ),
                }

    if not compute:
        return {
            "words": [],
            "status": "disabled",
            "cache_path": None,
            "warning": None,
        }

    if wav_path is None:
        raise FileNotFoundError(f"--word-timings 找不到段落 {seg} 的配音 WAV（目录：{episode / '03-audio'}）")
    if not eff_script:
        raise ValueError(f"--word-timings 找不到段落 {seg} 的配音原文（02-script.md 与 manifest.json 均为空）")

    from pipeline import asr

    pre_fp = wav_fingerprint(wav_path)
    raw_words = asr.transcribe_words(wav_path, language=language, max_duration=eff_dur)
    aligned, stats = align_script_words_with_stats(eff_script, raw_words, duration=eff_dur)
    if not aligned:
        raise RuntimeError(f"--word-timings 未能从 {wav_path.name} 提取到有效词级时间轴")

    save_word_timings_cache(
        cache_file,
        seg=seg,
        wav_path=wav_path,
        script_text=eff_script,
        words=aligned,
        wav_fp=pre_fp,
        stats=stats,
        duration=eff_dur,
        repo=asr.REPO,
        timing_bias_note=asr.WORD_TIMING_BIAS_NOTE,
    )
    return {
        "words": aligned,
        "status": "computed",
        "cache_path": str(cache_file),
        "stats": stats,
        "warning": None,
    }
