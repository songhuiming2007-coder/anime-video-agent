"""口播配音：`02-script.md` → 每段一个 wav + 它的真实时长。

**顺序不可交换**：本步必须先于排画面轨。画面轨的长度由这里产出的真实时长决定，
反过来做全程对不齐（见 CLAUDE.md）。

自回归 TTS 的典型失败不是报错，是**静默地念错**——漏掉半句、把一句念两遍、
或者在长句中间跑飞。所以每段生成后都用 Whisper 回读一遍，和原文比字符错误率；
不过就换种子重生成，重试用尽仍不过就整体失败退出，绝不把坏音频留在盘上。
这是 CLAUDE.md「诚实失败优于凑合交付」在本阶段的落地。

**唯一例外是 ASR 盲区豁免**：三个不同种子生成的音频 Whisper 全部严重失真
（CER 远超门槛）而时长达标时，判为 ASR 对音色的盲区而非 TTS 念错——跳过样本
不定罪（S4），保留音频并标 `qc_skip`，成片交人前必须人耳确认。
判据与 2026-08-16 段落 5.1 的实证见 `_render_one`。

用法：
    python -m pipeline.tts <每期目录>              # 读 config/voice.json
    python -m pipeline.tts <每期目录> --force      # 重跑已存在的段落
    python -m pipeline.tts probe "一句测试文本"     # 只试音，不进每期目录
"""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import copy
import hashlib
import importlib.util
import inspect
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, asdict, replace
from functools import lru_cache
from pathlib import Path

from pypinyin import Style, pinyin

from . import ffmpeg_env, paths  # 必须在任何 HF 库之前，把模型缓存钉到 SSD
from . import asr
from . import g2p
from . import tts_daemon
from .align import compute_script_vo_hash
from .align import verify_alignment   # 叶子模块，无环
from .script_fields import (
    DEFAULT_TURN_GAP,
    DEFAULT_VOICE,
    PAUSE_MAX_S,
    PAUSE_MIN_S,
    find_single_line_fields,
    iter_segment_blocks_with_music_gap,
    merge_voices_dict,
    parse_pause_value,
    parse_positive_cpm,
    validate_voice_entry,
)

_DEFAULT_CONFIG_DIR = paths.CONFIG
CONFIG = _DEFAULT_CONFIG_DIR / "voice.json"
EXAMPLE_CONFIG = _DEFAULT_CONFIG_DIR / "voice.example.json"
_ACTIVE_VOICE_TABLES: contextvars.ContextVar[tuple[dict, dict[str, str]] | None] = (
    contextvars.ContextVar("_ACTIVE_VOICE_TABLES", default=None)
)


def _active_config_path() -> Path:
    """优先尊重对 `tts.CONFIG` 的显式打桩；未单改 `tts.CONFIG` 时跟随 `paths.CONFIG`。"""
    if CONFIG != _DEFAULT_CONFIG_DIR / "voice.json":
        return CONFIG
    return paths.CONFIG / "voice.json"


@contextmanager
def _use_voice_cfg(cfg: dict):
    """在 run / probe / rerun_labels 作用域内将已加载的基配置绑定给读音表/歌名表查询。"""
    tok = _ACTIVE_VOICE_TABLES.set((cfg, g2p.load_injections(cfg)))
    try:
        yield
    finally:
        _ACTIVE_VOICE_TABLES.reset(tok)


def _current_voice_cfg() -> dict:
    active = _ACTIVE_VOICE_TABLES.get()
    if active is not None:
        return active[0]
    return _voice_cfg(_active_config_path())

CPM = paths.conf("script.cpm", 380)   # 与 check_script 同源同 fallback；真值在
                                      # config/project.json（2026-08-10 校准 315），
                                      # 注释不再声称「同源」却各写各的数
DUR_BAND = (0.5, 2.0)   # 单段实际时长 / 估算时长的允许区间，超出说明念飞了
MAX_CER = 0.20      # 回读音节错误率上限。ASR 自身的听岔约 5%，留了余量
MIN_EDITS = 3       # 与上一条同时越线才判失败，避免短段落被 ASR 的一两处听岔冤枉
ATTEMPTS = 3

# 拉丁专名（Oricon/Gaku/Ann 等）在 ASR 侧必然被转写成同音汉字，CER 里有一大块
# 是转写差不是念错（D161：读对的句子被双越线判失败，白烧 2–3 次重试）。
# 判据与重试行为不动——只在失败报文里加注，归 03.5 人耳定夺。
_LATIN = re.compile(r"[A-Za-z]+")
# 假名：readings 会把拉丁专名换成假名喂合成器（EGOIST 期做法），Whisper 必写成乱码。
_KANA = re.compile(r"[\u3040-\u30ff]")


def _ref_tokens_without_titles(text: str) -> tuple[str, str, list[str]]:
    """与 `cer()` 同口径归一化 `text` 并剔除本句命中的 `titles` 豁免歌名，返回 `(norm, cased, syls)`。"""
    cased = _unify_numbers(_DROP.sub("", text)).translate(_FOLD)
    norm = cased.lower()
    if len(cased) != len(norm):
        cased = norm
    syls = syllables(norm)
    if not norm or len(syls) != len(norm):
        return norm, cased, syls
    titles = _titles()
    if not titles:
        return norm, cased, syls
    present = [ti for ti in titles if normalize(ti) in norm]
    if not present:
        return norm, cased, syls
    title_syls = [list(normalize(t)) for t in present if normalize(t)]
    out_norm: list[str] = []
    out_cased: list[str] = []
    out_syls: list[str] = []
    i = 0
    n = len(syls)
    while i < n:
        matched = 0
        for ts in title_syls:
            if syls[i : i + len(ts)] == ts:
                matched = len(ts)
                break
        if matched:
            i += matched
        else:
            out_norm.append(norm[i])
            out_cased.append(cased[i])
            out_syls.append(syls[i])
            i += 1
    return "".join(out_norm), "".join(out_cased), out_syls


def _latin_blind_prone(text: str) -> bool:
    """剔除本句已豁免的 `titles` 歌名后，是否仍含未豁免 ASCII 拉丁字母（D177）。

    D167 曾额外要求剩余拉丁字母数独自击穿 `MIN_EDITS`/`MAX_CER`（>20%），
    导致长句里未豁免拉丁词占比 ≤20% 却叠加已豁免歌名漏挖等轻微噪音使总 CER 越线时，
    跳过了 `_non_latin_readback_passes` 复核而空烧重试、触发段内种子重排。
    D177 移除该 >20% 前置门槛：只要剔除豁免歌名后仍含 ASCII 拉丁字母，且总 CER 越线，
    即交由 `_non_latin_readback_passes` 用有界通配符严格核查中文骨架（不沿用 `MIN_EDITS` 豁免）；
    不含拉丁字母的纯中文句与仅含已豁免歌名的句子返回 False，保持零行为放宽。
    """
    norm, _cased, syls = _ref_tokens_without_titles(text)
    if not norm or not syls:
        return False
    return any("a" <= ch <= "z" for ch in norm)


def _asr_blind_prone(text: str) -> bool:
    """回读可能因跨语种转写失真的句型（D167 / D177）：含假名，或含未豁免拉丁字母。

    含假名句（Whisper 易切语言模式把整句写乱）与含未豁免拉丁字母句（ASR 常将拉丁专名
    转写成同音汉字）的 CER 越线可能来自 ASR 转写能力而非 TTS 种子；
    其中纯拉丁句型在 `_render_one` 中须经 `_non_latin_readback_passes` 证实中文骨架
    未破损且拉丁位无跑飞/重复后才提前放行，纯中文句不进入此分支。
    """
    return bool(_KANA.search(text)) or _latin_blind_prone(text)


def _unexempt_latin_runs(ref_norm: str) -> frozenset[str]:
    """提取去歌名后归一化文本中的全部连续 ASCII 拉丁段（纯函数，用于保护 hyp 侧免被歌名长度窗误挖）。"""
    return frozenset(re.findall(r"[a-z]+", ref_norm))


def _levenshtein_syls(a: list[str], b: list[str]) -> int:
    """音节序列标准 Levenshtein 编辑距离（纯函数）。"""
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _hyp_nonhan_mask(norm: str, syls: list[str]) -> list[bool]:
    """按归一化原始字符码位判定每个音节是否属于非汉字/非数字（英日字母/假名）段（D177 P1-1）。

    `pypinyin` `Style.TONE3` 对轻声汉字（「的/了/着/啊/吧/吗/呢/们」等）不附声调数字，
    仅靠 `_is_nonhan_syl()`（不含数字）会把轻声汉字误判为非汉字，与相邻未豁免拉丁词粘连
    （如 `Oricon` + `的` → `oriconde`），击穿 `protected_runs` 保护并把「的」一并误挖。
    """
    if len(syls) == len(norm):
        return [not ("\u4e00" <= ch <= "\u9fff") and not ch.isdigit() for ch in norm]
    return [_is_nonhan_syl(tok) for tok in syls]


def _latin_span_fits(run_len: int, is_acronym: bool, n_han: int, n_ascii: int) -> bool:
    """单个连续拉丁字母段在回读中可合法对应的音节数上界（防无界通配符吞噬尾段跑飞/中段重复/邻字幻觉）。

    取值依据（按音节-字母物理比例，非拍脑袋魔数）：
    - 混吃约束（`n_ascii > 0 and n_han > 0`，2026-12-09 D177 复审加固）：
      当回读已直出 `n_ascii` 个 ASCII 字母时，仅剩余 `rem = run_len - n_ascii` 个未覆盖拉丁位；
      `rem <= 0`（例如 `B`→`B乱`、`OP`→`OP乱`、`Oricon`→`Oricon乱`）严禁再吞噬紧邻汉字；
      短缩略词剩位按每字母至多 1 汉字（`n_han <= rem`），常规长词须 `rem >= 2` 且 `2 * n_han <= rem + 1`
      （保留 `CloverWorks`→`Clover沃克斯` 等半英半汉合法转写，同时单调不减，保持 DP 内 `break` 严格成立）。
    - 短全大写缩略词（`is_acronym and run_len <= 6`，如 AVA/BGM/OST/HTML/EGOIST）：可逐字母
      拼读（1 字母约 1 音节，多音节字母如 S/M/H 留 +1 余量，单字母保底 2）→ `n_han + n_ascii <= max(2, run_len + 1)`；
    - 常规/驼峰/长拉丁词（如 HuimingSong/Oricon/Gaku/CloverWorks）：英/日罗马音/拼音平均 ≥2 字母对应
      1 个汉语转写音节（每个非 ASCII 音节折算 2 字母位），而直出 ASCII 字母按 1 字母位计，留 +3 字母位余量
      （下限 4）→ `2 * n_han + n_ascii <= max(4, run_len + 3)`（例：Gaku(4)≤3 汉音节、Oricon(6)≤4、
      HuimingSong(11)≤7、CloverWorks(11)≤7，且完整直出 ASCII 字母恒通过）。
    """
    if n_ascii > 0 and n_han > 0:
        rem = run_len - n_ascii
        if rem <= 0:
            return False
        if is_acronym and run_len <= 6:
            return n_han <= rem
        return rem >= 2 and (2 * n_han) <= (rem + 1)
    if is_acronym and run_len <= 6:
        return (n_han + n_ascii) <= max(2, run_len + 1)
    return (2 * n_han + n_ascii) <= max(4, run_len + 3)


def _non_latin_readback_passes(ref: str, hyp: str) -> bool:
    """拉丁盲句型的有界通配符中文骨架复核（D167 / D177 复审加固）。

    1. 与 `cer()` 同口径先剔除本句命中的 `titles` 豁免歌名（ref 精确、hyp 模糊 ±1，且跳过与
       ref 未豁免拉丁词完全相等的连续段，防歌名长度窗误挖原样未豁免拉丁词）；
    2. 将剩余连续 ASCII 拉丁段折为**有界通配符**：
       - 下界：`run_len >= 5` 至少匹配 2 个回读音节（防长拉丁词完全漏读时仅偷吃 1 个相邻汉字过关），
         `run_len <= 4` 至少 1 个音节（保留 Key→奇 等单音节专名）；
       - 上界：按 `_latin_span_fits` 限制可吸收的汉字/ASCII 音节数，禁止原样直出后混吃邻近汉字，
         超出部分按插入计编辑距离，拦截紧邻拉丁词的尾段跑飞与中段结巴重复；
    3. 防偷吃检验（逐拉丁段窗口净吸收增益）：回溯最优对齐后，对每个拉丁段 `W_i` 取其被相邻通配符
       隔开的纯中文窗口 `(C_{i-1}, W_i, C_i)` vs `H_i`，计算移除 `W_i` 后的纯中文编辑距离 `ed_without`
       与含 `W_i` 的编辑距离 `ed_with` 之差 `gain = ed_without - ed_with`；要求 `W_i` 未漏读且
       `gain >= min_span(W_i)`，彻底阻断拉丁词完全漏读时靠删除/错移相邻汉字反吃以规避 `run_len` 罚分；
    4. 骨架判据严格按 `edits / non_latin_n <= MAX_CER`（不沿用段落级 `MIN_EDITS = 3` 豁免，
       避免 2–5 字短中文骨架漏读 40%–100% 仍被放行）；纯拉丁句（`non_latin_n == 0`）要求
       回读非空且完全落入拉丁音节预算内（`edits == 0`）。
    """
    ref_norm, ref_cased, ref_syls = _ref_tokens_without_titles(ref)
    protected_runs = _unexempt_latin_runs(ref_norm)
    hyp_norm = normalize(hyp)
    hyp_syls = syllables(hyp_norm)
    # 与 ref 侧同口径：基于 syllables() 之前的 hyp_norm 判定 ASCII 字母，
    # 避免轻声汉字「啊」(拼音 'a') 被误计为 n_ascii（权重 1 而非 2）
    if len(hyp_syls) == len(hyp_norm):
        hyp_is_ascii = ["a" <= ch <= "z" for ch in hyp_norm]
    else:
        hyp_is_ascii = [len(tok) == 1 and "a" <= tok <= "z" for tok in hyp_syls]
    titles = _titles()
    if titles:
        raw_ref_norm = normalize(ref)
        present = [ti for ti in titles if normalize(ti) in raw_ref_norm]
        if present:
            lens = sorted({len(list(normalize(t))) for t in present})
            nonhan_mask = _hyp_nonhan_mask(hyp_norm, hyp_syls)
            out_syls: list[str] = []
            out_ascii: list[bool] = []
            hi = 0
            hn = len(hyp_syls)
            while hi < hn:
                if not nonhan_mask[hi]:
                    out_syls.append(hyp_syls[hi])
                    out_ascii.append(hyp_is_ascii[hi])
                    hi += 1
                    continue
                hj = hi
                while hj < hn and nonhan_mask[hj]:
                    hj += 1
                span_str = "".join(hyp_syls[hi:hj])
                if span_str in protected_runs:
                    out_syls.extend(hyp_syls[hi:hj])
                    out_ascii.extend(hyp_is_ascii[hi:hj])
                    hi = hj
                elif any(abs((hj - hi) - tl) <= 1 for tl in lens):
                    hi = hj
                else:
                    # 整段保留并推进到 hj，绝不 hi+=1 左滑把长词后半截误切进 ±1 窗口
                    out_syls.extend(hyp_syls[hi:hj])
                    out_ascii.extend(hyp_is_ascii[hi:hj])
                    hi = hj
            hyp_syls, hyp_is_ascii = out_syls, out_ascii
    if not hyp_syls:
        return False
    if len(ref_syls) != len(ref_norm):
        return False
    units: list[tuple[str | None, int, bool]] = []
    i = 0
    n_ref = len(ref_norm)
    while i < n_ref:
        if "a" <= ref_norm[i] <= "z":
            j = i
            while j < n_ref and "a" <= ref_norm[j] <= "z":
                j += 1
            raw_run = ref_cased[i:j]
            units.append((None, j - i, raw_run.isupper()))
            i = j
        else:
            units.append((ref_syls[i], 1, False))
            i += 1
    non_latin_n = sum(1 for tok, _, _ in units if tok is not None)

    m_u = len(units)
    n = len(hyp_syls)
    dp: list[list[int]] = [[0] * (n + 1) for _ in range(m_u + 1)]
    bt: list[list[tuple[str, int]]] = [[("start", 0)] * (n + 1) for _ in range(m_u + 1)]
    for j in range(1, n + 1):
        dp[0][j] = j
        bt[0][j] = ("ins", j - 1)

    for u in range(1, m_u + 1):
        tok, run_len, is_acronym = units[u - 1]
        prev_row = dp[u - 1]
        cur_row = dp[u]
        bt_row = bt[u]
        if tok is None:
            min_span = 2 if run_len >= 5 else 1
            cur_row[0] = prev_row[0] + run_len
            bt_row[0] = ("miss", 0)
            for j in range(1, n + 1):
                best = prev_row[j] + run_len
                best_op: tuple[str, int] = ("miss", j)
                if cur_row[j - 1] + 1 < best:
                    best = cur_row[j - 1] + 1
                    best_op = ("ins", j - 1)
                n_han = 0
                n_ascii = 0
                for k in range(j - 1, -1, -1):
                    if hyp_is_ascii[k]:
                        n_ascii += 1
                    else:
                        n_han += 1
                    if not _latin_span_fits(run_len, is_acronym, n_han, n_ascii):
                        break
                    if (n_han + n_ascii) >= min_span:
                        cand = prev_row[k]
                        # 与 miss/ins 平局时优先选择消费通配符，避免把合法匹配误判为漏读
                        if cand < best or (cand == best and best_op[0] != "wild"):
                            best = cand
                            best_op = ("wild", k)
                cur_row[j] = best
                bt_row[j] = best_op
        else:
            cur_row[0] = prev_row[0] + 1
            bt_row[0] = ("del", 0)
            for j in range(1, n + 1):
                cost = 0 if tok == hyp_syls[j - 1] else 1
                best = prev_row[j - 1] + cost
                best_op = ("diag", j - 1)
                if prev_row[j] + 1 < best:
                    best = prev_row[j] + 1
                    best_op = ("del", j)
                if cur_row[j - 1] + 1 < best:
                    best = cur_row[j - 1] + 1
                    best_op = ("ins", j - 1)
                cur_row[j] = best
                bt_row[j] = best_op

    edits = dp[m_u][n]
    if non_latin_n == 0:
        if edits != 0:
            return False
    elif edits / non_latin_n > MAX_CER:
        return False

    # 回溯每个拉丁通配符实际消费的 hyp 切片 [k_i, j_i)
    wild_spans: list[tuple[int, int, int, int]] = []
    u, j = m_u, n
    while u > 0 or j > 0:
        op, prev_j = bt[u][j]
        if op == "ins":
            j = prev_j
        elif op in ("diag", "del"):
            u -= 1
            j = prev_j
        elif op == "wild":
            wild_spans.append((u - 1, units[u - 1][1], prev_j, j))
            u -= 1
            j = prev_j
        elif op == "miss":
            wild_spans.append((u - 1, units[u - 1][1], j, j))
            u -= 1
        else:
            break
    wild_spans.reverse()

    # 逐拉丁段窗口净吸收检验：每个未豁免拉丁词必须真实贡献 ≥ min_span 的额外音节，
    # 彻底阻断「拉丁词漏读却删除/错移相邻汉字反吃」的套利路径。
    # 保守取舍（P2-1）：对于 5 字母 2 汉音节词（如 Apple→艾波、Light→莱特），若紧邻同时发生
    # 1 字掉落或 Whisper 合音，净增益为 1 < min_span(2) 将拒绝首轮豁免转回重试——宁可多试一次，
    # 也不冒放走真实漏读的风险。
    for idx_w, (u_idx, run_len, k_i, j_i) in enumerate(wild_spans):
        if k_i >= j_i:
            return False
        left_u = wild_spans[idx_w - 1][0] + 1 if idx_w > 0 else 0
        right_u = wild_spans[idx_w + 1][0] if idx_w + 1 < len(wild_spans) else m_u
        left_h = wild_spans[idx_w - 1][3] if idx_w > 0 else 0
        right_h = wild_spans[idx_w + 1][2] if idx_w + 1 < len(wild_spans) else n

        left_zh = [units[x][0] for x in range(left_u, u_idx) if units[x][0] is not None]
        right_zh = [units[x][0] for x in range(u_idx + 1, right_u) if units[x][0] is not None]
        ed_with = (
            _levenshtein_syls(left_zh, hyp_syls[left_h:k_i])
            + _levenshtein_syls(right_zh, hyp_syls[j_i:right_h])
        )
        ed_without = _levenshtein_syls(left_zh + right_zh, hyp_syls[left_h:right_h])
        min_span = 2 if run_len >= 5 else 1
        if (ed_without - ed_with) < min_span:
            return False
    return True

# 归一化时丢掉的东西：标点、空白、以及口播里不发音的符号
_DROP = re.compile(r"[\s，。、；：？！…—－·\-—\"'“”‘’《》〈〉（）()\[\]【】,.;:?!~]+")

# **同音字要折叠**，否则回读质检会稳定误判。
#
# 2026-07-30 踩的：「她帮你，但她不让你欠她。」被判不合格，回读听成「他帮你，但他不让你欠他」。
# 十个字里三个「她」听成「他」，CER 30%，绝对错字数 3——两条阈值一起越线，重试三次全一样，
# 整期配音退出。**而合成出来的音频完全正确。**
#
# 道理跟去标点是同一条：回读质检要抓的是漏读、重复、跑飞，也就是「有没有念对声音」。
# 他/她/它 三个字读音完全相同，ASR 不产出任何能区分它们的信息——
# 拿这个维度比对，得到的不是证据，是纯噪声。
#
# **只折叠读音完全一致的。** 的/得/地 看着像同一档，但「得」有 dé（获得）、
# 「地」有 dì（土地），折了会掩盖真的念错，所以不碰。
# 2026-08-03 起 `syllables()` 按拼音比对，这张表在回读那条路上已被包含（都是 ta1）。
# 留着是因为 `normalize` 还供字数统计用，且它长度不变、零成本；删了反而多一处行为变更。
_FOLD = str.maketrans({"她": "他", "它": "他", "牠": "他", "妳": "你"})


@dataclass
class Segment:
    """稿件里的一段口播。label 是稿件标注的段落号，可能不连续。

    `emotion`/`speed`/`voice`/`pause` 是**可选**字段：不写时为 None，
    `emotion`/`speed` 由 `resolve_emotion`/`resolve_speed` 落到默认值（平静叙述/中），
    `voice` 为 None 时走 `config/voice.json` 顶层默认 `ref_audio`，
    `pause` 为 None 时由 `resolve_tail_pause` 按是否换人落到 `turn_gap`/`para_gap`——旧稿零迁移。
    """

    index: int      # 出现顺序，1-based，决定文件名与渲染顺序
    label: str      # 稿件里写的「段落 N」
    text: str
    emotion: str | None = None   # 受控词表内的情绪名（check_script 已拦表外值）
    speed: str | None = None     # 慢/中/快（check_script 已拦表外值）
    voice: str | None = None     # 可选：voice.json `voices` 表内的音色名（不写走默认 ref_audio）
    pause: float | None = None   # 可选：本段说完后的显式留白秒数（覆盖 para_gap / turn_gap）
    followed_by_music: bool = False  # 本段与下一段落间夹有前景音乐段（非背景铺底）时不按紧接换人加 turn_gap


@dataclass
class Take:
    """一段的最终成品。duration 由 ffprobe 复核，不信模型自报。

    `sentences` 记每一句在本段内的起点与时长。**这是字幕分卡的依据**——
    按句合成本来就是分开量的，把它记下来，字幕就能按句上屏而不必整段一张卡。
    整段一张卡的后果是长段落要折三行糊住半个画面。
    """

    index: int
    label: str
    text: str
    file: str
    duration: float
    cer: float
    attempts: int
    sentences: list[dict] | None = None
    qc_skip: str | None = None   # "asr-blind" = ASR 对音色严重失真，CER 不可用，交人前必须人耳确认
    speakable: str | None = None  # 实际喂给模型的文本（剥引号+读音替换后）：段级复用比对的依据
    # v2 新增（架构设计 3.3）：情感与语速声明必须与合成结果一起进 manifest，
    # eval 才能按情绪分组统计 f0/停顿——回答「情感声明是否真的改变了声学输出」，
    # 防止情绪字段沦为写了不生效的安慰剂。
    emotion: str | None = None
    speed: str | None = None
    # 级联仲裁通过（架构设计三.5）：主读不过、仲裁读通过。落痕是为了观察
    # 仲裁率——某段仲裁率 >30% 说明主读对该音色系统性失真，需与 ASR 盲区同源审查。
    asr_arbitrated: bool | None = None
    # 拼音直注的替换记录（架构设计三.2 要点 3）：机器做的替换与 readings 表
    # 一样需要可审计。
    g2p_injections: list[dict] | None = None
    # **产出这段音频的引擎代码版本**（见 SYNTH_LOGIC_VERSION）。段级而不是 manifest 级：
    # 分次重跑会做出「同一期里新老逻辑混着」的 manifest，顶层一个数字表达不了它。
    # 陈旧段**不拦复用**（2026-09-13 拍板：不替人花钱），但逐段标出来，运行结尾报账。
    synth_logic: int | None = None
    # 该段每个合成单元当时实际用的**钉种子**（元素 None = 那道单元走派生式）。
    # 段级复用判据的一部分：改了 segment_seeds 却不重做，就是「配置里写了不生效」。
    seed_pins: list[int | None] | None = None
    # 该段每个合成单元**实际用掉的种子**（生效值，不是「没钉」这种说法）。
    # 审计与 eval 用：manifest 里直接能读到这段音频是哪个种子产的，不必反推公式。
    seeds_used: list[int] | None = None
    # 产出这段音频时的**全局基准** seed_offset。判据用：它一变，所有没钉种子的段
    # 实际用的种子都跟着变（2026-09-13 补）。此前只比 segment_seeds，于是改基准
    # 是「改了没生效」——旧音频原地复用，没有任何一处会说话。
    # **只记不拦**：要不要重做由人点名（`--redo` / `--redo stale`），判据不替人花钱。
    seed_base: int | None = None
    # 分段多音色声明与实际生效的参考干声键（均在声明了 `音色:` 时落盘，默认音色为 None）：
    # 段级复用判据的一部分——改段内音色名或换 voices 表中该音色的 ref_audio/icl_anchor_audio，
    # 仅受影响段自动重做，其余段照常复用。
    voice: str | None = None
    voice_ref: str | None = None
    # 本段末尾实际补上的纯静音秒数（来自显式 `停顿:`、换人默认 `turn_gap` 或 `para_gap`）。
    # 落盘后若只调 `停顿:` 或 `turn_gap`，可按此值无损重垫尾静音（免重跑 TTS 模型）。
    pause_after: float | None = None
    # 默认音色下实际生效的情绪 ICL 覆盖锚点键（`<icl_anchor_audio>#<sha8(text)>`）；
    # 沿用顶层默认锚点或使用命名音色时为 None。用于段级精准增量复用：
    # 改某段 `情绪:` 或替换该情绪锚点时，只重配受影响段，不波及全篇。
    emotion_anchor: str | None = None


# ---------- 稿件解析 ----------

def parse_script(path: Path) -> list[Segment]:
    """稿件 → 口播段。**按段落块切，`配音：` 可在块内任意位置**（2026-08-16
    审计 2-19 改）：旧正则要求「配音：」紧跟段落标题，标题与配音之间夹一个
    `画面：` 块的段会被静默跳过、后续段序号全部前移，只能靠 clips 的段数
    对账兜住且报错指错方向。与 clips.parse_shots / check_script.parse 同口径。
    块边界统一截断于 `## 音乐段`/`## 章节`/`### 子节`，避免跨块误吞字段。
    """
    text = path.read_text(encoding="utf-8")
    segs: list[Segment] = []
    for label, block, has_music_gap in iter_segment_blocks_with_music_gap(text):
        vo = re.search(r"^配音[：:][ \t]*([^\r\n]*\S[^\r\n]*)$", block, re.M)
        if not vo:
            if has_music_gap and segs:
                segs[-1] = replace(segs[-1], followed_by_music=True)
            continue
        # 可选字段：不写 = None，与 check_script 同口径。
        # 全角/半角冒号都认——稿件里中英冒号混用是常态；要求含非空字符避免纯空白行误建空值。
        emo = re.search(r"^情绪[：:][ \t]*([^\r\n]*\S[^\r\n]*)$", block, re.M)
        spd = re.search(r"^语速[：:][ \t]*([^\r\n]*\S[^\r\n]*)$", block, re.M)

        voi_vals = find_single_line_fields(block, "音色")
        if len(voi_vals) > 1:
            raise SystemExit(
                f"FAIL 段落 {label} 重复声明了 {len(voi_vals)} 条 `音色:` 字段（每段只能声明一个）"
            )
        voice_val: str | None = None
        if voi_vals:
            if not voi_vals[0]:
                raise SystemExit(f"FAIL 段落 {label} 的 `音色:` 字段为空")
            voice_val = voi_vals[0]

        pau_vals = find_single_line_fields(block, "停顿")
        if len(pau_vals) > 1:
            raise SystemExit(
                f"FAIL 段落 {label} 重复声明了 {len(pau_vals)} 条 `停顿:` 字段（每段只能声明一个）"
            )
        pause_val: float | None = None
        if pau_vals:
            try:
                pause_val = parse_pause_value(pau_vals[0])
            except ValueError as ex:
                raise SystemExit(f"FAIL 段落 {label} 的 `停顿:` 字段无效：{ex}") from ex

        segs.append(Segment(
            len(segs) + 1, label, vo.group(1).strip(),
            emo.group(1).strip() if emo else None,
            spd.group(1).strip() if spd else None,
            voice_val,
            pause_val,
            followed_by_music=has_music_gap,
        ))
    if not segs:
        raise SystemExit(f"FAIL 没从 {path} 解析出任何「## 段落 N + 配音：」，检查稿件格式")
    return segs


# ---------- 质检 ----------

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
# 多字数字串（年份/编号/数量词）：一律转。四个数字字连排不可能是人名。
_CN_NUM_MULTI = re.compile(r"[零一二两三四五六七八九十百千]{2,}")
# 单字：**只在后接时间或量词时转**。汉字人名/地名里单个数字字很常见
# （八幡、千反田、千叶县），转了就制造假阳性；而「十月」这类必须转，
# 因为 Whisper 回读会写成「10月」。
_CN_NUM_ONE = re.compile(r"[零一二两三四五六七八九十百千](?=[年月日岁个次份人集口种条部张只篇])")
# 「百分之 N」：数字部分中文（五/十五/五十）与阿拉伯（5/5.5）都收
_CN_PERCENT = re.compile(r"百分之([零一二两三四五六七八九十百千]+|\d+(?:\.\d+)?)")


def _cn_number_to_arabic(seq: str) -> str:
    """中文数字 → 阿拉伯数字。只覆盖稿件实际出现的两类形态。

    **为什么需要**（2026-09-11 实测）：Whisper 回读把「二零一一年十月」转写成
    「2011年10月」，而稿件写的是中文数字。两者在音节层面毫无交集
    （`er4 ling2 yi1 yi1` vs `2 0 1 1`），CER 直接假阳性——v1 的
    seg01/05/11 就是这样被误判成「ASR 盲区」跳过的。

    覆盖两类，不做通用中文数字解析（那是 cn2an 的活，但为判据函数引依赖不划算）：
      - 逐位读法（年份/编号）：二零一一 → 2011
      - 数量词：十五 → 15、两千 → 2000

    混杂非数字字符的串原样返回，交回调用方。
    """
    if not seq:
        return seq
    if all(c in _CN_DIGITS for c in seq):
        return "".join(str(_CN_DIGITS[c]) for c in seq)
    if not all(c in _CN_DIGITS or c in _CN_UNITS for c in seq):
        return seq
    total, cur = 0, 0
    for ch in seq:
        if ch in _CN_DIGITS:
            cur = _CN_DIGITS[ch]
        else:
            total += (cur or 1) * _CN_UNITS[ch]
            cur = 0
    return str(total + cur)


def _unify_numbers(s: str) -> str:
    """把中文数字统一成阿拉伯数字，消除 ASR 转写形态差异造成的假阳性。

    **单向**（中文 → 阿拉伯），因为 Whisper 的输出习惯就是阿拉伯数字，
    对齐到它最省事。反过来把 "15" 写成「一五」还是「十五」是二选一，
    而两者读音不同，猜错会制造新的假阳性。
    """
    # D167：Whisper 把「百分之 N」转写成「N%」——先归一成阿拉伯+%，再走数字规则。
    # 先跑它：不然「百分之五十」里的「五十」会先被多字规则转掉，剩下「百分之50」。
    s = _CN_PERCENT.sub(
        lambda m: (m.group(1) if m.group(1)[0].isdigit() else _cn_number_to_arabic(m.group(1))) + "%",
        s,
    )
    # 顺序要紧：先多字（长匹配优先），再单字，否则单字规则会切碎多字串
    s = _CN_NUM_MULTI.sub(lambda m: _cn_number_to_arabic(m.group()), s)
    return _CN_NUM_ONE.sub(lambda m: _cn_number_to_arabic(m.group()), s)


def normalize(s: str) -> str:
    """回读比对与字数统计的统一口径：去标点、转小写、折叠同音字。

    折叠放在这里而不是只放在 `cer` 里，是因为它长度不变，字数统计不受影响，
    而放在一处能保证参考文本和回读文本走的是同一条路——两边口径不一致
    才是这类比对最容易出的错。
    """
    return _unify_numbers(_DROP.sub("", s)).lower().translate(_FOLD)


def syllables(s: str) -> list[str]:
    """归一化后的文本 → 音节序列。汉字取**带声调**拼音，其余字符按原样逐个保留。

    **回读质检要抓的是「有没有念对声音」，所以比对必须发生在声音的维度上。**
    上面 `_FOLD` 里手写的 他/她/它 就是这条规则的残缺版——它只列了三个字，
    而同一个毛病在专有名词上是系统性的，且列表永远追不上：

        户冢彩加 → 户种采家（3 处）    比企谷小町 → 比奇古小丁（4 处）
        川崎沙希 → 穿其沙西（3 处）    雪之下雪乃 → 雪之下雪奶（1 处）

    2026-08-03 实测这一整张表，**每一个日文专名都被 Whisper 听成同音或近音字**。
    合成出来的音频全是对的。长段落靠字数稀释侥幸过关（段 7 CER 20% 擦线），
    14 个字的短句 3 个错字直接 21%，重试三次全一样，整期退出。
    按字形比 CER，量到的是「ASR 认不认识这个人名」，不是「TTS 念没念对」。

    列名单那条路走不通：这次听成「户种」，下次是「户中」，穷举不完。
    转拼音是把两边都投影到 ASR 真正能提供信息的那个维度上。

    **它不会把真缺陷一起归一掉。** 漏读、重复、跑飞改变的是音节数量与顺序，
    拼音照样抓得住；引号被当字念出来（谁更该赢 → 谁更该非赢匪）多出两个音节，
    也躲不过。声调保留是关键：得 dé 与 地 dì 不同音，`_FOLD` 当初不敢碰的
    「的/得/地」在这里自动分开，不会被误折。
    """
    return [x[0] for x in pinyin(s, style=Style.TONE3,
                                 errors=lambda t: list(t), heteronym=False)]


def _titles() -> list[str]:
    """回读比对豁免表：`config/voice.json` 的 `titles` 字段（歌名列表）。

    Qwen3-TTS 能念英日歌名，但 Whisper 回读把歌名听岔（エウテルペ→EUTERPE），
    CER 虚高到 100%+，TTS 念对也被门禁误杀（2026-08-15 实测段落 5.1 三次重试全挂）。
    歌名区段不参与 CER 比对；歌名前后的中文照常比对。
    走 `_voice_cfg` 的按路径缓存，不每句读盘。
    """
    v = _current_voice_cfg().get("titles", {})
    if isinstance(v, dict):
        v = [k for k in v if not k.startswith("_")]
    return [t for t in v if t]


def _title_durs() -> dict[str, float]:
    """歌名 → 实测念白时长（秒）：`config/voice.json` 的 `titles` 值。

    这张表 2026-08-16 之前硬编码在 tts.py（`_TITLE_DURS`，五首罪恶王冠
    歌名 + seg7 实测值）——换番要改代码、换音色后数字过期，都违反
    「机制进代码、内容进配置」。值为 null 表示未实测：该歌名按 cpm 估算，
    `run()` 会 WARN（cpm 估英日歌名会高估 1.5-2 倍，见 `expected_duration`）。
    """
    v = _current_voice_cfg().get("titles", {})
    if isinstance(v, list):        # 老格式：裸列表 = 全部未实测
        return {}
    return {t: float(secs) for t, secs in v.items()
            if not t.startswith("_") and isinstance(secs, (int, float))}


def _unmeasured_titles(texts: list[str]) -> list[str]:
    """文本里出现、但 titles 没记实测时长的歌名——按 cpm 估会高估的那批。"""
    measured = {normalize(t) for t in _title_durs()}
    return sorted({t for t in _titles() for tx in texts
                   if normalize(t) in normalize(tx) and normalize(t) not in measured})


# 连续的非中文音节段（英文字母/日文假名），回读比对时按长度窗口挖掉歌名变体。
# 歌名被 Whisper 念岔后长度基本不变（EUTERPE vs エウテルペ 都是 5-7 个音节），
# 滑动窗口找与歌名长度最接近的一段挖掉；窗口限 ±2 音节防误挖中文。
#
# 注意：汉字拼音（pypinyin TONE3）形如 yi1/jin4，**带声调数字**；
# 英日字母音节（e/u/t 或 エ/ウ/テ）不带数字。区分它们靠数字——
# 只把「不含数字的音节」当作歌名变体候选，拼音天然被排除。
def _is_nonhan_syl(s: str) -> bool:
    return not any(ch.isdigit() for ch in s)


def _excise_titles(
    syls: list[str],
    titles: list[str],
    fuzzy: bool = False,
    *,
    protected_runs: frozenset[str] = frozenset(),
    nonhan_mask: list[bool] | None = None,
) -> list[str]:
    """从音节序列里挖掉歌名。

    ref 侧精确匹配（歌名原文经过 normalize 后的字符序列）；
    hyp 侧模糊挖（Whisper 念岔的变体，如 EUTERPE），按「连续非中文段」的长度
    滑动窗口找与某个歌名长度差 ≤ 1 的一段挖掉——歌名念岔后长度基本不变，
    优先使用 `nonhan_mask` 按原始码位区分汉字（避免轻声汉字「的/了/着/啊」无声调数字被误判为非汉字）。
    窗口只给 ±1：±2 实测误挖（段落 5.1 的「クランテイエンロ」8 音节
    被 Planetes 的 8±2 窗口误命中，而该句根本没有 Planetes）。
    `protected_runs` 传入 ref 去歌名后的未豁免连续拉丁词集合，防止 hyp 中原样直出且长度
    巧合落入歌名 ±1 窗内的未豁免专名（如 Silence(7) 误挖 Oricon(6)）被串扰删除。
    """
    if not titles:
        return syls
    n = len(syls)
    if not fuzzy:
        # 精确匹配：ref 侧
        title_syls = {t: list(normalize(t)) for t in titles}
        out: list[str] = []
        i = 0
        while i < n:
            matched = None
            for t, ts in title_syls.items():
                if syls[i:i + len(ts)] == ts:
                    matched = len(ts)
                    break
            if matched:
                i += matched
            else:
                out.append(syls[i])
                i += 1
        return out

    # 模糊匹配：hyp 侧。找所有连续非中文/非数字段，
    # 长度与任一歌名差 ≤ 1 就挖掉（跳过原样命中 ref 未豁免拉丁词的连续段，且未命中时整段跳过不左滑半截词尾）。
    mask = nonhan_mask if (nonhan_mask is not None and len(nonhan_mask) == n) else [_is_nonhan_syl(s) for s in syls]
    out: list[str] = []
    lens = sorted({len(list(normalize(t))) for t in titles})
    i = 0
    while i < n:
        if not mask[i]:
            out.append(syls[i])
            i += 1
            continue
        j = i
        while j < n and mask[j]:
            j += 1
        span_len = j - i
        if protected_runs and "".join(syls[i:j]) in protected_runs:
            out.extend(syls[i:j])
            i = j
        elif any(abs(span_len - tl) <= 1 for tl in lens):
            i = j  # 挖掉整段
        else:
            out.extend(syls[i:j])
            i = j
    return out


def cer(ref: str, hyp: str) -> tuple[int, float]:
    """回读比对，返回（编辑距离, 音节错误率）。段落都在百字以内，朴素 DP 足够。

    要两个数字是因为短段落上比率极不稳：十个音节的段落错一个就是 10%，
    而那只是 ASR 自己听岔了。判定时比率与绝对错数要同时越线。

    歌名豁免：比对前先把 `titles` 里的歌名从两侧挖掉（ref 精确、hyp 按长度
    窗口），歌名念岔不计入 CER。歌名前后的中文照常参与比对。
    """
    titles = _titles()
    ref_norm, hyp_norm = normalize(ref), normalize(hyp)
    a, b = syllables(ref_norm), syllables(hyp_norm)
    if titles:
        # 只豁免**这句话里真的出现**的歌名（2026-08-16 审计 2-18）：hyp 侧的
        # 模糊挖除按长度窗口找变体，窗口若对准全部歌名，正文里无关的英文/
        # 日文词（如 "coding" 长 6，落在 エウテルペ(5)±1 窗内）会被误挖——
        # ref 侧保留、hyp 侧被挖，CER 凭空虚高，误杀重试。收窄到 ref 侧
        # 出现的歌名，与歌名无关的句子不再有窗口。
        present = [ti for ti in titles if normalize(ti) in ref_norm]
        ref_no_titles, _, _ = _ref_tokens_without_titles(ref)
        protected = _unexempt_latin_runs(ref_no_titles)
        hyp_mask = _hyp_nonhan_mask(hyp_norm, b)
        a = _excise_titles(a, present, fuzzy=False)
        b = _excise_titles(b, present, fuzzy=True, protected_runs=protected, nonhan_mask=hyp_mask)
    if not a:
        return (len(b), 1.0 if b else 0.0)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return (prev[-1], prev[-1] / len(a))


def probe_duration(path: Path) -> float:
    out = subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return float(out)


_LATIN_VOWEL_GROUPS = re.compile(r"[aeiouyAEIOUY]+")


def _latin_word_chars(word: str) -> float:
    """估算单个未实测英文/罗马音词折合的汉字拍数，避免按字母数高估 2 倍。"""
    # 全大写缩略词（EP/CD/HMV/OVA）通常逐字母念出
    if word.isupper() and len(word) <= 5:
        return len(word) * 1.2
    groups = len(_LATIN_VOWEL_GROUPS.findall(word))
    if len(word) > 3 and word.lower().endswith("e") and not word.lower().endswith(("ee", "ie", "le", "ue", "oe")):
        groups = max(1, groups - 1)
    return max(1, groups) * 1.1 + 0.4


def expected_duration(text: str, cpm: float | None = None) -> float:
    """估算一段话念多久。中文按 cpm 算，已实测歌名按实测秒数算，未实测拉丁词按音节估算。

    **歌名与长罗马音/英文词不能按字母数估算。** Qwen3-TTS 念英文/日文歌名比念中文快得多，
    按 cpm 逐字母估算会高估 1.5-2.2 倍（如 2026-08-15 段落 5.1 エウテルペ 实测 1.68s vs
    估算 2.9s；2026-11-19 段落 33.2 叫「Nemurenai Yoru no Monogatari」实测 2.9s vs
    按字母估算 6.5s），导致实际/估算 < 0.5× 被时长门禁误杀。
    已实测歌名优先取 `config/voice.json` `titles` 的数值；其余未实测拉丁词按元音音节块与词边界
    折算成等效字数再走 CPM。多音色期若音色在 `voices` 中标定了专属 `cpm`，以它覆盖全局 `CPM`。
    """
    eff_cpm = CPM if cpm is None else parse_positive_cpm(cpm, owner="cpm")
    measured_secs = 0.0
    rem = _unify_numbers(text).translate(_FOLD)
    drop_opt = _DROP.pattern[:-1] + "*" if _DROP.pattern.endswith("+") else ""
    for t, secs in sorted(_title_durs().items(), key=lambda kv: len(normalize(kv[0])), reverse=True):
        nt = normalize(t)
        if not nt or nt not in normalize(rem):
            continue
        pat_str = drop_opt.join(re.escape(ch) for ch in nt)
        if nt[0].isascii() and nt[0].isalnum():
            pat_str = r"(?<![A-Za-z0-9])" + pat_str
        if nt[-1].isascii() and nt[-1].isalnum():
            pat_str = pat_str + r"(?![A-Za-z0-9])"
        rem, n = re.subn(pat_str, " ", rem, flags=re.I)
        if n:
            measured_secs += secs * n

    latin_chars = 0.0

    def _collect_latin(m: re.Match) -> str:
        nonlocal latin_chars
        latin_chars += _latin_word_chars(m.group(0))
        return ""

    # 先把斜杠/连字符拆成词边界，再剥离撇号（Mind's 保持单词）
    rem_words = re.sub(r"[/\-~—]+", " ", rem)
    rem_words = re.sub(r"['’]", "", rem_words)
    no_latin = _LATIN.sub(_collect_latin, rem_words)
    return measured_secs + (len(normalize(no_latin)) + latin_chars) / eff_cpm * 60


# ---------- 引擎 ----------

def _resolve_model(ref: str) -> str | Path:
    """本地目录（相对仓库根）优先，否则当作 HuggingFace 仓库名。"""
    local = paths.ROOT / ref
    return local if local.is_dir() else ref


def _display_model_ref(cfg: dict) -> str:
    """返回即将实际载入的模型路径/仓库名（修复 Colab 日志打印 AutoDL 残留路径的误导）。"""
    if cfg.get("engine") == "qwen3_tts_cuda":
        return str(_resolve_cloud_model(cfg["model"]))
    return str(_resolve_model(cfg["model"]))


def _resolve_cloud_model(ref: str) -> str | Path:
    """云端 CUDA 模型目录解析：AVA_REMOTE_MODELS → 给定目录 → cloud.json 当前 provider → HF 回退。"""
    repo_rel = ref.removeprefix("/root/autodl-tmp/models/").lstrip("/") if ref.startswith("/root/autodl-tmp/models/") else ref
    env_root = os.environ.get("AVA_REMOTE_MODELS", "").strip()
    if env_root:
        cand = Path(env_root) / repo_rel
        if cand.is_dir():
            return cand
    if Path(ref).is_dir():
        return ref
    resolved = asr.cloud_model_dir(repo_rel, ref)
    if Path(resolved).is_dir():
        return resolved
    if asr._hf_fallback_allowed():
        return repo_rel
    return _resolve_model(ref)


def _load_indextts(ref: str | Path):
    """IndexTTS 要手工搭一下。

    mlx-audio 的 ModelArgs 把 `tokenizer_name` 列为必填，而 mlx-community 的
    仓库 config.json 里没有这个字段——直接 `load()` 会 TypeError。
    tokenizer.model 本来就和权重同目录，补上指向自身即可。
    """
    import mlx.core as mx
    from mlx_audio.tts.models.indextts import Model
    from mlx_audio.utils import get_model_path, load_config, load_weights

    path = ref if isinstance(ref, Path) else get_model_path(str(ref))
    cfg = load_config(path)
    cfg["tokenizer_name"] = str(path)
    if "dataset" in cfg and "sample_rate" in cfg["dataset"]:
        cfg["sample_rate"] = cfg["dataset"]["sample_rate"]

    model = Model(cfg)
    model.load_weights(list(model.sanitize(load_weights(path)).items()), strict=False)
    mx.eval(model.parameters())
    model.eval()
    return model


def _load_generic(ref: str | Path):
    from mlx_audio.tts.utils import load

    return load(str(ref))


def _load_qwen3(ref: str | Path):
    from mlx_audio.tts.utils import load_model

    return load_model(str(ref))


# Qwen3-TTS PyTorch 版只认语言**全名**，不认 ISO 码（2026-09-11 云端实测抓出：
# 传 lang_code="zh" 直接 ValueError）。voice.json 的 lang_code 是给 mlx 版用的，
# 两版对同一字段的解释不同，所以这里必须做一层翻译，不能让配置原样透传。
_QWEN3_LANG_NAMES = {
    "zh": "chinese", "zh-cn": "chinese", "chinese": "chinese",
    "en": "english", "english": "english",
    "ja": "japanese", "jp": "japanese", "japanese": "japanese",
    "ko": "korean", "korean": "korean",
    "fr": "french", "french": "french",
    "de": "german", "german": "german",
    "it": "italian", "italian": "italian",
    "pt": "portuguese", "portuguese": "portuguese",
    "ru": "russian", "russian": "russian",
    "es": "spanish", "spanish": "spanish",
    "auto": "auto",
}


def qwen3_language_name(code: str | None) -> str:
    """把 voice.json 的 lang_code 翻成 Qwen3-TTS 认的语言名（纯函数）。

    未知码**报错而非猜**：猜错的语言会静默改变输出（比如把中文旁白按日语念），
    而这是听感上要整期返工的错误，必须早失败（S1）。
    """
    key = (code or "auto").strip().lower()
    if key not in _QWEN3_LANG_NAMES:
        raise SystemExit(
            f"FAIL 未知语言码 {code!r}。Qwen3-TTS 只认 "
            f"{sorted(set(_QWEN3_LANG_NAMES.values()))}，请检查 config/voice.json 的 lang_code。"
        )
    return _QWEN3_LANG_NAMES[key]


def _flash_attn_usable() -> bool:
    """检查当前环境是否实际可导入 `flash_attn`（纯探测+安全导入，不抛错）。"""
    if importlib.util.find_spec("flash_attn") is None:
        return False
    try:
        import flash_attn  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def _cuda_device_index(device_map: object) -> int:
    """从 `device_map` 解析目标 CUDA 设备编号，默认 0。"""
    if isinstance(device_map, int):
        return device_map
    if isinstance(device_map, str) and device_map.startswith("cuda:"):
        tail = device_map.split(":", 1)[1].strip()
        if tail.isdigit():
            return int(tail)
    return 0


_QWEN3_DTYPE_ALIASES = {"fp16": "float16", "bf16": "bfloat16"}


def _normalize_qwen3_dtype_name(raw: object) -> str:
    """将 Qwen3 CUDA `dtype` 配置规整为 `torch.<name>` 属性名，兼容大小写、空白与 fp16/bf16 别名。"""
    name = str(raw or "bfloat16").strip().lower() or "bfloat16"
    return _QWEN3_DTYPE_ALIASES.get(name, name)


def _resolve_qwen3_attn_impl(opts: dict, torch_mod) -> str:
    """为 Qwen3-TTS CUDA 选择高效注意力实现：显式配置优先；否则 Ampere+ 且装了 flash_attn 用 flash_attention_2，其余显式用 PyTorch sdpa。"""
    explicit = opts.get("attn_implementation")
    if explicit and str(explicit).strip().lower() != "auto":
        return str(explicit).strip()
    dtype_name = _normalize_qwen3_dtype_name(opts.get("dtype", "bfloat16"))
    if (
        _flash_attn_usable()
        and dtype_name in ("float16", "bfloat16", "half")
        and torch_mod.cuda.is_available()
    ):
        dev = _cuda_device_index(opts.get("device_map", "cuda:0"))
        try:
            major, _ = torch_mod.cuda.get_device_capability(dev)
            if major >= 8:
                return "flash_attention_2"
        except Exception:  # noqa: BLE001
            pass
    return "sdpa"


def _load_qwen3_cuda(cfg: dict, model_dir: str | Path):
    """Qwen3-TTS 的 **PyTorch/CUDA** 版 loader（云端主选，2026-09-11 实测通过）。

    与 `_load_qwen3` 是同一个模型的两条实现路径：
    - `_load_qwen3`（mlx）：本地 Apple Silicon，v1 一直在用
    - `_load_qwen3_cuda`（本函数）：云端 CUDA，`pip install qwen-tts`

    两者**权重相同**，所以音色一致——用户实听「音色相当好，很纯净」，
    这是选它作 v2 云端引擎的决定性理由。

    ## 克隆路径必须走 x-vector（ADR-0006 的教训）

    `generate_voice_clone(..., x_vector_only_mode=True)`：官方 PyTorch 版把
    x-vector 路径做成了显式开关。mlx 版的 ICL 路径（传 ref_text）有 bug——
    模型会把参考转录当正文念出来；x-vector 路径（纯说话人嵌入）实测正常。
    本 loader 固定用它，**不传 ref_text**（我们的参考干声是日文，本来也没有可靠转录）。

    ## Index 系列为何出局（2026-09-11 记录，避免以后重走）

    架构设计 3.1 原定 IndexTTS2 主选，实测否决：
    1. **不是多语种模型**（官方：仅中文+拼音；日语是 IndexTTS2.5 才加的），
       而本项目旁白含英日歌名——与 ADR-0006 换掉 IndexTTS-1.5 的理由直接冲突；
    2. 用户实听 seg6 参考下「音色浑浊、字听不清」且语速异常；
    3. 部署成本高：IndexTTS2 与 2.5 的 transformers 版本冲突。
    另 CosyVoice2 亦因 pip 卡死未能评估，留待以后。
    """
    from qwen_tts import Qwen3TTSModel

    opts = cfg.get("qwen3_cuda") or {}
    import torch

    kwargs: dict = {
        "device_map": opts.get("device_map", "cuda:0"),
        "dtype": getattr(torch, _normalize_qwen3_dtype_name(opts.get("dtype", "bfloat16"))),
    }
    attn_impl = _resolve_qwen3_attn_impl(opts, torch)
    params = inspect.signature(Qwen3TTSModel.from_pretrained).parameters
    if "attn_implementation" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        kwargs["attn_implementation"] = attn_impl

    return Qwen3TTSModel.from_pretrained(str(model_dir), **kwargs)


LOADERS = {"indextts": _load_indextts, "qwen3_tts": _load_qwen3}


def _indextts_audio(model, ref_mel, text: str, temp: float, top_k: int, max_tokens: int):
    """IndexTTS 的自回归解码。**不要改回 model.generate()。**

    mlx-audio 0.4.6 的 `Model.generate` 有两处错：
      1. 把 start_mel_token 塞进 text_embedding 查表，它属于 mel 码本；
      2. mel 位置编码从「前缀长度」起算，应当从 0 起算。
    症状不是报错而是念漏字、提前收口——2026-07-29 实测
    「这不叫牺牲，这叫止损」被念成「这不叫止损」，回读 CER 44%。
    照下面这样自己解码，同一句 CER 归 0。

    与上游对齐后可以删掉本函数，删之前先跑 probe 验证。
    """
    import mlx.core as mx
    import numpy as np
    from mlx_lm.models.cache import KVCache
    from mlx_lm.sample_utils import make_sampler
    from mlx_audio.tts.models.indextts import normalize as tts_norm

    g = model.args.gpt
    tokens = model.tokenizer.encode(
        tts_norm.tokenize_by_CJK_char(tts_norm.normalize(text))
    )
    tokens = [g.start_text_token, *tokens, g.stop_text_token]
    tok = mx.array(tokens)[None, :]

    prefix = mx.concat(
        [
            model.get_conditioning(ref_mel),
            model.text_embedding(tok) + model.text_pos_embedding(tok),
            model.mel_embedding(mx.array([[g.start_mel_token]]))
            + model.mel_pos_embedding(mx.array([[g.start_mel_token]]), 0),
        ],
        axis=1,
    )

    cache = [KVCache() for _ in range(g.layers)]
    sampler = make_sampler(temp=temp, top_k=top_k)
    inputs, latents, pos = prefix, [], 1
    for _ in range(max_tokens):
        hidden = model.final_norm(model.gpt(inputs, cache=cache))
        latents.append(hidden[:, -1:, :])
        nxt = sampler(model.mel_head(hidden[:, -1:, :]))
        if nxt.item() == g.stop_mel_token:
            break
        inputs = model.mel_embedding(nxt) + model.mel_pos_embedding(nxt, pos)
        pos += 1

    latent = mx.concat(latents, axis=-2)
    audio = model.bigvgan(latent.transpose(0, 2, 1), ref_mel.transpose(0, 2, 1))
    mx.clear_cache()
    return np.asarray(audio.squeeze(), dtype=np.float32), model.sample_rate


def _pin_cuda_speaker_embedding(icl_prompt, xvec_prompt):
    """把 ICL prompt 的说话人嵌入钉死为 `ref_audio`（如 seg6.wav）提取的原始 x-vector。

    2026-11-20 实测依据：中文黄金锚点 ICL 负责锁住响度、贴耳距离、共鸣与语速基调，
    但纯由锚点自提 x-vector 会使声纹相似度略降（0.9801→0.9760）；将 `ref_spk_embedding`
    显式钉回原始 `ref_audio` 后，声纹保持 0.9775+ 且不牺牲任何句间一致性。
    """
    pinned = copy.deepcopy(icl_prompt)
    src_items = xvec_prompt if isinstance(xvec_prompt, list) else [xvec_prompt]
    dst_items = pinned if isinstance(pinned, list) else [pinned]
    if not src_items or not dst_items:
        raise RuntimeError("voice_clone_prompt 为空，无法钉死说话人嵌入")
    src = src_items[0]
    for dst in dst_items:
        replaced = False
        for attr in ("ref_spk_embedding", "spk_embedding", "speaker_embedding"):
            if hasattr(src, attr) and hasattr(dst, attr):
                setattr(dst, attr, copy.deepcopy(getattr(src, attr)))
                replaced = True
                break
        if not replaced and isinstance(src, dict) and isinstance(dst, dict):
            for key in ("ref_spk_embedding", "spk_embedding", "speaker_embedding"):
                if key in src and key in dst:
                    dst[key] = copy.deepcopy(src[key])
                    replaced = True
                    break
        if not replaced:
            raise RuntimeError(
                f"无法在 {type(dst).__name__} 上定位说话人嵌入字段（ref_spk_embedding），"
                "请核对 qwen-tts 版本兼容性"
            )
    return pinned


def _qwen3_mlx_icl_audio(
    model,
    text: str,
    *,
    ref_codes,
    ref_text_ids,
    speaker_embed,
    lang_code: str,
    temp: float,
    top_k: int,
    top_p: float,
    sub_temp: float,
    sub_top_k: int,
    sub_top_p: float,
    repetition_penalty: float = 1.05,
    max_tokens: int = 1200,
):
    """本地 MLX 通道的固定中文锚点 ICL 解码（与 PyTorch CUDA 路径对齐）。

    不用 `mlx_audio` 默认 `generate(..., ref_text=...)` 的三点原因：
    1. `generate()` 内部从 `ref_audio` 重提说话人嵌入，无法钉死 `ref_audio`（seg6）原始 x-vector；
    2. `generate()` 强制把 ICL 的 `repetition_penalty` 拉高到 1.5（官方 PyTorch 为 1.05）；
    3. `generate()` 让主解码与子解码共用同一套 temperature/top_k，无法与云端解耦子解码对齐。
    """
    import mlx.core as mx
    import numpy as np

    config = model.config.talker_config
    target_chat = f"<|im_start|>assistant\n{text}<|im_end|>\n<|im_start|>assistant\n"
    target_ids = mx.array(model.tokenizer.encode(target_chat))[None, :]
    text_ids = target_ids[:, 3:-5]

    tts_tokens = mx.array([[
        model.config.tts_bos_token_id,
        model.config.tts_eos_token_id,
        model.config.tts_pad_token_id,
    ]])
    tts_embeds = model.talker.text_projection(model.talker.get_text_embeddings()(tts_tokens))
    tts_bos_embed = tts_embeds[:, 0:1, :]
    tts_eos_embed = tts_embeds[:, 1:2, :]
    tts_pad_embed = tts_embeds[:, 2:3, :]

    combined_text_ids = mx.concatenate([ref_text_ids, text_ids], axis=1)
    text_embed = model.talker.text_projection(model.talker.get_text_embeddings()(combined_text_ids))
    text_embed = mx.concatenate([text_embed, tts_eos_embed], axis=1)
    text_lens = text_embed.shape[1]

    first_cb = ref_codes[:, 0, :]
    ref_codec_embed = model.talker.get_input_embeddings()(first_cb)
    for i in range(config.num_code_groups - 1):
        ref_codec_embed = ref_codec_embed + model.talker.code_predictor.codec_embedding[i](
            ref_codes[:, i + 1, :]
        )
    codec_bos_embed = model.talker.get_input_embeddings()(mx.array([[config.codec_bos_id]]))
    codec_embed_icl = mx.concatenate([codec_bos_embed, ref_codec_embed], axis=1)
    codec_lens = codec_embed_icl.shape[1]

    codec_pad_embed = model.talker.get_input_embeddings()(mx.array([[config.codec_pad_id]]))
    text_with_codec_pad = text_embed + mx.broadcast_to(
        codec_pad_embed, (1, text_lens, codec_pad_embed.shape[-1])
    )
    codec_with_text_pad = codec_embed_icl + mx.broadcast_to(
        tts_pad_embed, (1, codec_lens, tts_pad_embed.shape[-1])
    )
    icl_input_embed = mx.concatenate([text_with_codec_pad, codec_with_text_pad], axis=1)

    language_id = None
    if lang_code.lower() != "auto" and config.codec_language_id:
        language_id = config.codec_language_id.get(lang_code.lower())
    if language_id is None:
        codec_prefill = [config.codec_nothink_id, config.codec_think_bos_id, config.codec_think_eos_id]
    else:
        codec_prefill = [config.codec_think_id, config.codec_think_bos_id, language_id, config.codec_think_eos_id]

    codec_prefix = model.talker.get_input_embeddings()(mx.array([codec_prefill]))
    codec_suffix = model.talker.get_input_embeddings()(mx.array([[config.codec_pad_id, config.codec_bos_id]]))
    codec_prefix = mx.concatenate(
        [codec_prefix, speaker_embed.reshape(1, 1, -1), codec_suffix], axis=1
    )

    role_embed = model.talker.text_projection(model.talker.get_text_embeddings()(target_ids[:, :3]))
    pad_count = codec_prefix.shape[1] - 2
    pad_embeds = mx.broadcast_to(tts_pad_embed, (1, pad_count, tts_pad_embed.shape[-1]))
    combined_prefix = mx.concatenate([pad_embeds, tts_bos_embed], axis=1) + codec_prefix[:, :-1, :]
    input_embeds = mx.concatenate([role_embed, combined_prefix, icl_input_embed], axis=1)

    cache = model.talker.make_cache()
    code_cache = model.talker.code_predictor.make_cache()
    generated_codes = []
    generated_token_ids: list[int] = []
    eos_token_id = config.codec_eos_token_id
    suppress_tokens = [
        i for i in range(config.vocab_size - 1024, config.vocab_size) if i != eos_token_id
    ]

    for _ in range(max_tokens):
        logits, hidden = model.talker(input_embeds, cache=cache)
        next_token = model._sample_token(
            logits,
            temperature=temp,
            top_k=top_k,
            top_p=top_p,
            repetition_penalty=repetition_penalty,
            generated_tokens=generated_token_ids or None,
            suppress_tokens=suppress_tokens,
            eos_token_id=eos_token_id,
        )
        is_eos = next_token[0, 0] == eos_token_id
        code_tokens = [next_token]
        code_hidden = hidden[:, -1:, :]
        for c in code_cache:
            c.keys = None
            c.values = None
            c.offset = 0

        for code_idx in range(config.num_code_groups - 1):
            if code_idx == 0:
                code_0_embed = model.talker.get_input_embeddings()(next_token)
                code_input = mx.concatenate([code_hidden, code_0_embed], axis=1)
            else:
                code_input = model.talker.code_predictor.codec_embedding[code_idx - 1](code_tokens[-1])
            code_logits, code_cache, _ = model.talker.code_predictor(
                code_input, cache=code_cache, generation_step=code_idx
            )
            next_code = model._sample_token(
                code_logits,
                temperature=sub_temp,
                top_k=sub_top_k,
                top_p=sub_top_p,
                repetition_penalty=1.0,
            )
            code_tokens.append(next_code)

        all_codes = mx.concatenate(code_tokens, axis=1)
        codec_embed = model.talker.get_input_embeddings()(next_token)
        for i, code in enumerate(code_tokens[1:]):
            codec_embed = codec_embed + model.talker.code_predictor.codec_embedding[i](code)
        input_embeds = tts_pad_embed + codec_embed
        mx.eval(input_embeds, is_eos)
        if is_eos.item():
            break
        generated_token_ids.append(int(next_token[0, 0]))
        generated_codes.append(all_codes)

    if not generated_codes:
        mx.clear_cache()
        raise RuntimeError("模型没有产出任何音频")

    gen_codes = mx.stack(generated_codes, axis=1)
    ref_codes_t = mx.transpose(ref_codes, (0, 2, 1))
    full_codes = mx.concatenate([ref_codes_t, gen_codes], axis=1)
    ref_len = ref_codes.shape[2]
    total_len = full_codes.shape[1]
    audio, audio_lengths = model.speech_tokenizer.decode(full_codes)
    audio = audio[0]
    valid_len = int(audio_lengths[0])
    if 0 < valid_len < audio.shape[0]:
        audio = audio[:valid_len]
    cut = int(ref_len / max(total_len, 1) * audio.shape[0])
    if 0 < cut < audio.shape[0]:
        audio = audio[cut:]
    mx.eval(audio)
    out = np.asarray(audio, dtype=np.float32).reshape(-1)
    mx.clear_cache()
    return out, model.sample_rate


class Engine:
    """TTS 引擎的接缝。换引擎只改 config/voice.json，别处不动。"""

    # 重试时逐次降温：2026-12-06 黄金三锚 + 采样甜点盲测定稿（S1 胜出）——
    # 首试主解码 0.82/35/top_p=0.93、子解码 0.65/28/top_p=0.90 兼顾低方差统一性与情绪起伏
    # （S2 0.88/45/p0.95 触发断词失稳与跨段响度差放大；S0 0.70/25 在反转句偏平）；
    # 子解码下限严守 >=0.40（0.1 实测触发无 EOS 死循环）。
    SAMPLING = [(0.82, 35), (0.72, 28), (0.60, 20)]
    SUB_SAMPLING = [(0.65, 28), (0.55, 22), (0.45, 16)]
    TOP_P = [0.93, 0.90, 0.88]
    SUB_TOP_P = [0.90, 0.88, 0.85]
    MAX_MEL_TOKENS = 1200   # ≈ 51s，远超单段上限，纯粹兜底防死循环

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.kind = cfg["engine"]
        self.ref_audio = str((paths.ROOT / cfg["ref_audio"]).resolve())
        self.ref_text = cfg.get("ref_text")
        self.lang_code = cfg.get("lang_code", "auto")
        self.seed_offset = int(cfg.get("seed_offset", 0))
        self.segment_seeds = {str(k): int(v) for k, v in cfg.get("segment_seeds", {}).items()
                              if not str(k).startswith("_")}   # 配置纪律：_note 注释键不入表
        if not Path(self.ref_audio).exists():
            raise SystemExit(f"FAIL 参考干声不存在：{self.ref_audio}")

        raw_anchor_audio = cfg.get("icl_anchor_audio")
        raw_anchor_text = cfg.get("icl_anchor_text")
        if bool(raw_anchor_audio) != bool(raw_anchor_text):
            raise SystemExit("FAIL icl_anchor_audio 与 icl_anchor_text 必须成对配置")
        self.icl_anchor_audio: str | None = None
        self.icl_anchor_text: str | None = None
        self.use_icl = False
        if raw_anchor_audio and raw_anchor_text:
            anchor_path = (paths.ROOT / str(raw_anchor_audio)).resolve()
            if not anchor_path.exists():
                raise SystemExit(f"FAIL ICL 锚点干声不存在：{anchor_path}")
            self.icl_anchor_audio = str(anchor_path)
            self.icl_anchor_text = str(raw_anchor_text)
            self.use_icl = True

        self.voice_prompt = None
        self._mlx_spk_embed = None
        self._mlx_anchor_codes = None
        self._mlx_anchor_text_ids = None
        self.ref_mel = None
        if self.kind == "qwen3_tts_cuda":
            self.model = _load_qwen3_cuda(cfg, _resolve_cloud_model(cfg["model"]))
        else:
            loader = LOADERS.get(self.kind, _load_generic)
            self.model = loader(_resolve_model(cfg["model"]))

        default_profile = self._build_voice_profile(
            ref_audio=self.ref_audio,
            ref_text=self.ref_text,
            lang_code=self.lang_code,
            icl_anchor_audio=self.icl_anchor_audio,
            icl_anchor_text=self.icl_anchor_text,
        )
        self.voice_prompt = default_profile["voice_prompt"]
        self._default_xvec_prompt = default_profile["_cuda_xvec_prompt"]
        self._mlx_spk_embed = default_profile["_mlx_spk_embed"]
        self._mlx_anchor_codes = default_profile["_mlx_anchor_codes"]
        self._mlx_anchor_text_ids = default_profile["_mlx_anchor_text_ids"]
        self.ref_mel = default_profile["ref_mel"]
        # 命名音色与默认音色情绪锚点档案缓存：按需首次合成时提取说话人嵌入 / ICL 前缀并复用，
        # 模型权重全程只加载一次，避免每句重提导致段内漂移。
        self._voice_profiles: dict[str, dict] = {}
        self._emotion_profiles: dict[tuple[str, str], dict] = {}

    def _build_voice_profile(
        self,
        *,
        ref_audio: str,
        ref_text: str | None,
        lang_code: str,
        icl_anchor_audio: str | None,
        icl_anchor_text: str | None,
        xvec_prompt=None,
        mlx_spk_embed=None,
    ) -> dict:
        """为单一音色（或默认音色的某档情绪锚点）预提说话人嵌入 / ICL 前缀 / 梅尔谱。"""
        use_icl = bool(icl_anchor_audio and icl_anchor_text)
        profile: dict = {
            "ref_audio": ref_audio,
            "ref_text": ref_text,
            "lang_code": lang_code,
            "icl_anchor_audio": icl_anchor_audio,
            "icl_anchor_text": icl_anchor_text,
            "use_icl": use_icl,
            "voice_prompt": None,
            "_cuda_xvec_prompt": None,
            "_mlx_spk_embed": None,
            "_mlx_anchor_codes": None,
            "_mlx_anchor_text_ids": None,
            "ref_mel": None,
        }
        if self.kind == "qwen3_tts_cuda":
            # **说话人嵌入只提一次，全程复用。** 2026-09-11 人耳验收抓出：
            # 每句各自提特征会让段内音色漂移（听感是「同一段里像换了好几个人」）。
            # 2026-11-20 升级：配置了同语种中文黄金锚点（icl_anchor_audio/text）时，
            # 走 ICL 声学前缀锁定响度/贴耳度/语速，同时把 ref_spk_embedding 显式钉回 ref_audio。
            if xvec_prompt is None:
                xvec_prompt = self.model.create_voice_clone_prompt(
                    ref_audio=ref_audio, x_vector_only_mode=True
                )
            profile["_cuda_xvec_prompt"] = xvec_prompt
            if use_icl:
                icl_prompt = self.model.create_voice_clone_prompt(
                    ref_audio=icl_anchor_audio,
                    ref_text=icl_anchor_text,
                    x_vector_only_mode=False,
                )
                profile["voice_prompt"] = _pin_cuda_speaker_embedding(icl_prompt, xvec_prompt)
            else:
                profile["voice_prompt"] = xvec_prompt
        elif self.kind == "qwen3_tts" and use_icl:
            import mlx.core as mx
            from mlx_audio.utils import load_audio

            if mlx_spk_embed is None:
                ref_wav = load_audio(ref_audio, sample_rate=self.model.sample_rate)
                spk_embed = self.model.extract_speaker_embedding(ref_wav)
            else:
                spk_embed = mlx_spk_embed
            anc_wav = load_audio(icl_anchor_audio, sample_rate=self.model.sample_rate)
            if anc_wav.ndim == 1:
                anc_wav = anc_wav[None, None, :]
            elif anc_wav.ndim == 2:
                anc_wav = anc_wav[None, :]
            anchor_codes = self.model.speech_tokenizer.encode(anc_wav)
            ref_chat = f"<|im_start|>assistant\n{icl_anchor_text}<|im_end|>\n"
            anchor_text_ids = mx.array(self.model.tokenizer.encode(ref_chat))[None, 3:-2]
            mx.eval(spk_embed, anchor_codes, anchor_text_ids)
            profile["_mlx_spk_embed"] = spk_embed
            profile["_mlx_anchor_codes"] = anchor_codes
            profile["_mlx_anchor_text_ids"] = anchor_text_ids
        elif self.kind == "indextts":
            from mlx_audio.utils import load_audio
            from mlx_audio.tts.models.indextts.mel import log_mel_spectrogram

            # 参考梅尔谱每段都一样，算一次就够
            profile["ref_mel"] = log_mel_spectrogram(
                load_audio(ref_audio, sample_rate=self.model.sample_rate)
            )
        return profile

    def _get_voice_profile(
        self, voice: str | None, emo_params: dict | None = None
    ) -> dict:
        """取默认或命名音色的声学档案。

        - `voice=None` 或 `'default'`：若 `emo_params` 配有成对的 `icl_anchor_audio`/`icl_anchor_text`
          且当前引擎为 Qwen3（CUDA/MLX），按 `(anchor_audio, anchor_text)` 懒加载并缓存情绪 ICL
          档案（始终把 `ref_spk_embedding` 钉死在 `self.ref_audio`）；否则直接读实例默认字段
          （兼容裸测桩）。
        - 命名音色（如 `caocao`/`liubei`）：从 `cfg["voices"]` 取专属档案，**绝不继承默认音色的
          情绪 ICL 锚点**。
        """
        if voice is None or voice == DEFAULT_VOICE:
            if (
                isinstance(emo_params, dict)
                and getattr(self, "kind", None) in ("qwen3_tts_cuda", "qwen3_tts")
            ):
                emo_anc_audio, emo_anc_text = _emotion_anchor_pair("情绪", emo_params)
                if emo_anc_audio and emo_anc_text:
                    anc_path = (paths.ROOT / emo_anc_audio).resolve()
                    if not anc_path.exists():
                        raise SystemExit(f"FAIL 情绪 ICL 锚点干声不存在：{anc_path}")
                    anc_str = str(anc_path)
                    if (
                        anc_str != getattr(self, "icl_anchor_audio", None)
                        or emo_anc_text != getattr(self, "icl_anchor_text", None)
                    ):
                        emo_cache = getattr(self, "_emotion_profiles", None)
                        if emo_cache is None:
                            emo_cache = {}
                            self._emotion_profiles = emo_cache
                        cache_key = (anc_str, emo_anc_text)
                        if cache_key in emo_cache:
                            return emo_cache[cache_key]
                        profile = Engine._build_voice_profile(
                            self,
                            ref_audio=self.ref_audio,
                            ref_text=getattr(self, "ref_text", None),
                            lang_code=getattr(self, "lang_code", "auto"),
                            icl_anchor_audio=anc_str,
                            icl_anchor_text=emo_anc_text,
                            xvec_prompt=getattr(self, "_default_xvec_prompt", None),
                            mlx_spk_embed=getattr(self, "_mlx_spk_embed", None),
                        )
                        emo_cache[cache_key] = profile
                        return profile
            return {
                "ref_audio": getattr(self, "ref_audio", None),
                "ref_text": getattr(self, "ref_text", None),
                "lang_code": getattr(self, "lang_code", "auto"),
                "use_icl": bool(getattr(self, "use_icl", False)),
                "voice_prompt": getattr(self, "voice_prompt", None),
                "_mlx_spk_embed": getattr(self, "_mlx_spk_embed", None),
                "_mlx_anchor_codes": getattr(self, "_mlx_anchor_codes", None),
                "_mlx_anchor_text_ids": getattr(self, "_mlx_anchor_text_ids", None),
                "ref_mel": getattr(self, "ref_mel", None),
            }
        cache = getattr(self, "_voice_profiles", None)
        if cache is None:
            cache = {}
            self._voice_profiles = cache
        if voice in cache:
            return cache[voice]

        spec = resolve_voice(self.cfg, voice)
        ref_path = (paths.ROOT / spec["ref_audio"]).resolve()
        if not ref_path.exists():
            raise SystemExit(f"FAIL 音色 '{voice}' 的参考干声不存在：{ref_path}")
        anc_audio = None
        anc_text = None
        if spec["icl_anchor_audio"] and spec["icl_anchor_text"]:
            anc_path = (paths.ROOT / spec["icl_anchor_audio"]).resolve()
            if not anc_path.exists():
                raise SystemExit(f"FAIL 音色 '{voice}' 的 ICL 锚点干声不存在：{anc_path}")
            anc_audio = str(anc_path)
            anc_text = spec["icl_anchor_text"]

        profile = Engine._build_voice_profile(
            self,
            ref_audio=str(ref_path),
            ref_text=spec["ref_text"],
            lang_code=spec["lang_code"],
            icl_anchor_audio=anc_audio,
            icl_anchor_text=anc_text,
        )
        cache[voice] = profile
        return profile

    def synthesize(
        self, text: str, dest: Path, attempt: int, seed: int,
        emo_params: dict | None = None,
        voice: str | None = None,
    ) -> int:
        """生成一段并落盘，返回采样率。attempt 从 1 起，决定采样温度。

        `emo_params` 来自 voice.json 的情绪词表（架构设计 3.3）：
        - qwen3_tts / qwen3_tts_cuda（2026-12-06 接入）：默认音色下消费成对的
          `icl_anchor_audio`/`icl_anchor_text` 切换同语种黄金 ICL 声学前缀，并钉死 `ref_audio`
          原始 x-vector；缺省时沿用顶层默认锚点。非默认命名音色不继承默认情绪锚点。
        `voice` 为 None 时走默认 `ref_audio`；传命名音色名时从 `cfg["voices"]` 取对应档案。
        """
        import numpy as np
        from scipy.io import wavfile

        # **云端路径与 mlx 路径必须彻底分开**：云端没有 mlx（Apple Silicon 专有），
        # 任何无条件 import 都会让 qwen3_tts_cuda 直接 ImportError——而它正是云端
        # 唯一的引擎。2026-09-11 由 TestQwen3CudaLoader 抓出，故拆成两条独立分支。
        if self.kind == "qwen3_tts_cuda":
            audio, rate = self._synthesize_cuda(
                text, attempt, seed, voice=voice, emo_params=emo_params
            )
        else:
            audio, rate = self._synthesize_mlx(
                text, attempt, seed, voice=voice, emo_params=emo_params
            )

        audio = audio.reshape(-1)
        if not audio.size or float(np.max(np.abs(audio))) == 0.0:
            raise RuntimeError("模型产出全静音")

        dest.parent.mkdir(parents=True, exist_ok=True)
        wavfile.write(dest, rate, (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16))
        return rate

    def _synthesize_cuda(
        self,
        text: str,
        attempt: int,
        seed: int,
        voice: str | None = None,
        emo_params: dict | None = None,
    ):
        """云端 CUDA 通道（Qwen3-TTS PyTorch 版）。**不碰 mlx。**

        关键不变量：
        1. `use_icl=True`（配置了同语种中文黄金锚点或情绪覆盖锚点）走 `x_vector_only_mode=False`
           + 钉死 `ref_audio` 原始 `ref_spk_embedding`；未配置锚点时退回 `x_vector_only_mode=True`
           （绝不对日文原参考直接开中文 ICL，2026-11-20 实测 CER 40.1%）。
        2. `voice_clone_prompt`（按音色与情绪锚点预算并缓存）：同组复用同一份，避免声学漂移。
        3. `torch.manual_seed`：固定每句随机源。
        4. 主解码与子解码按 `sampling_for` / `top_p_for` / `sub_sampling_for` 显式传参，端云对齐。
        """
        import numpy as np
        import torch

        torch.manual_seed(seed)
        if torch.cuda.is_available():
            torch.cuda.manual_seed_all(seed)

        temp, top_k = sampling_for(attempt)
        top_p = top_p_for(attempt)
        sub_temp, sub_top_k, sub_top_p = sub_sampling_for(attempt)
        profile = Engine._get_voice_profile(self, voice, emo_params=emo_params)
        use_icl = bool(profile["use_icl"])
        wavs, rate = self.model.generate_voice_clone(
            text=text,
            language=qwen3_language_name(profile["lang_code"]),
            voice_clone_prompt=profile["voice_prompt"],
            x_vector_only_mode=not use_icl,
            temperature=temp,
            top_k=top_k,
            top_p=top_p,
            subtalker_temperature=sub_temp,
            subtalker_top_k=sub_top_k,
            subtalker_top_p=sub_top_p,
        )
        return np.asarray(wavs[0]).reshape(-1), rate

    def _synthesize_mlx(
        self,
        text: str,
        attempt: int,
        seed: int,
        voice: str | None = None,
        emo_params: dict | None = None,
    ):
        """本地 mlx 通道（Apple Silicon，v1 一直在用）。返回 (audio, rate)。"""
        import numpy as np
        import mlx.core as mx

        mx.random.seed(seed)
        temp, top_k = sampling_for(attempt)
        top_p = top_p_for(attempt)
        sub_temp, sub_top_k, sub_top_p = sub_sampling_for(attempt)
        profile = Engine._get_voice_profile(self, voice, emo_params=emo_params)

        if self.kind == "indextts":
            audio, rate = _indextts_audio(
                self.model, profile["ref_mel"], text, temp, top_k, self.MAX_MEL_TOKENS
            )
        elif self.kind == "qwen3_tts":
            # 2026-11-20 修隐藏 bug：mlx-audio 的 codec_language_id 只认全名（"chinese"），
            # 传 ISO 码 "zh" 会静默回退到 language_id=None（nothink/auto），导致 CER 翻倍。
            lang_name = qwen3_language_name(profile["lang_code"])
            if (
                profile["use_icl"]
                and profile["_mlx_anchor_codes"] is not None
            ):
                audio, rate = _qwen3_mlx_icl_audio(
                    self.model,
                    text,
                    ref_codes=profile["_mlx_anchor_codes"],
                    ref_text_ids=profile["_mlx_anchor_text_ids"],
                    speaker_embed=profile["_mlx_spk_embed"],
                    lang_code=lang_name,
                    temp=temp,
                    top_k=top_k,
                    top_p=top_p,
                    sub_temp=sub_temp,
                    sub_top_k=sub_top_k,
                    sub_top_p=sub_top_p,
                    max_tokens=self.MAX_MEL_TOKENS,
                )
            else:
                kwargs: dict = {
                    "text": text,
                    "ref_audio": profile["ref_audio"],
                    "lang_code": lang_name,
                    "temperature": temp,
                    "top_k": top_k,
                    "top_p": top_p,
                }
                chunks, rate = [], None
                for r in self.model.generate(**kwargs):
                    chunks.append(np.asarray(r.audio, dtype=np.float32).reshape(-1))
                    rate = r.sample_rate
                if not chunks:
                    raise RuntimeError("模型没有产出任何音频")
                audio = np.concatenate(chunks)
        else:
            kwargs: dict = {"text": text, "ref_audio": profile["ref_audio"]}
            if profile["ref_text"] is not None:
                kwargs["ref_text"] = profile["ref_text"]
            # generate 是生成器：长文本会分块 yield，只取最后一块会丢音频
            chunks, rate = [], None
            for r in self.model.generate(**kwargs):
                chunks.append(np.asarray(r.audio, dtype=np.float32).reshape(-1))
                rate = r.sample_rate
            if not chunks:
                raise RuntimeError("模型没有产出任何音频")
            audio = np.concatenate(chunks)

        return audio, rate


TTS_DAEMON_IDLE_S = tts_daemon.TTS_DAEMON_IDLE_S
_REAL_ENGINE_CLS = Engine


def _create_engine(cfg: dict):
    """创建推理引擎：本地 MLX 路径且未禁用守护时优先走短保活守护代理，失败自动回退本地直跑。

    若调用方（如单元测试）已 monkeypatch `tts.Engine`，直接尊重测试桩、不拉起外部守护进程。
    """
    if Engine is not _REAL_ENGINE_CLS:
        return Engine(cfg)
    return tts_daemon.create_engine_or_proxy(cfg, direct_factory=Engine)


def sampling_for(attempt: int) -> tuple[float, int]:
    """第 attempt 次（从 1 起）合成的主解码 (temperature, top_k)。本地 mlx 与云端 CUDA 共用。

    超出阶梯长度的重试停在最冷一档，不越界。
    """
    if attempt < 1:
        raise ValueError(f"attempt 从 1 起，收到 {attempt}")
    return Engine.SAMPLING[min(attempt, len(Engine.SAMPLING)) - 1]


def top_p_for(attempt: int) -> float:
    """第 attempt 次（从 1 起）合成的主解码 top_p。本地 mlx 与云端 CUDA 共用。"""
    if attempt < 1:
        raise ValueError(f"attempt 从 1 起，收到 {attempt}")
    return Engine.TOP_P[min(attempt, len(Engine.TOP_P)) - 1]


def sub_sampling_for(attempt: int) -> tuple[float, int, float]:
    """第 attempt 次（从 1 起）合成的子解码 (sub_temperature, sub_top_k, sub_top_p)。

    2026-12-06 S1 甜点实测：子解码温和降温（0.65/28/p0.90 → 0.55/22/p0.88 → 0.45/16/p0.85）
    锁住音色与响度纹理，同时严守 >=0.40 下限（0.1 会导致码本塌缩、主解码丢 EOS 死循环）。
    """
    if attempt < 1:
        raise ValueError(f"attempt 从 1 起，收到 {attempt}")
    idx = min(attempt, len(Engine.SUB_SAMPLING)) - 1
    sub_t, sub_k = Engine.SUB_SAMPLING[idx]
    sub_top_p = Engine.SUB_TOP_P[min(attempt, len(Engine.SUB_TOP_P)) - 1]
    return sub_t, sub_k, sub_top_p


@lru_cache(maxsize=1)
def _asr_backends() -> tuple[str, str | None]:
    """选定 (主读, 仲裁) 后端，进程内复用。

    探测有成本，且选定结果不会中途变化；每段都重探是白费。
    """
    return asr.pick_backends()


def readback_passes(edits: int, err: float) -> bool:
    """回读判据（纯函数）。

    仲裁必须与主读用**同一判据**——否则「仲裁通过」与「主读通过」不是同一件事，
    级联就失去了可比性（S10：不同模型的 CER 不是同一个量，所以判据要同一把尺）。
    """
    return err <= MAX_CER or edits < MIN_EDITS


def transcribe(path: Path) -> str:
    """回读：音频 → 文本，用来抓漏读 / 重复 / 跑飞。

    v2 起走 `asr` 的后端表：本地 Mac 无 CUDA 自动落 mlx-whisper，
    云端落 SenseVoice/Whisper-CUDA——**同一份裁决代码，两处算力**（ADR-0014 的代码层落地）。
    """
    primary, _ = _asr_backends()
    return asr.transcribe_audio(path, backend=primary)[0]


# ---------- 主流程 ----------

def _ref_text_for(ref: Path) -> str | None:
    """参考干声的文本。VoxCPM 这类引擎要 ref_text，IndexTTS 用不上。"""
    book = (paths.ROOT / ref).resolve().parent / "transcripts.json"
    if not book.exists():
        return None
    return json.loads(book.read_text(encoding="utf-8")).get(Path(ref).name)


def load_config(path: Path | None = None) -> dict:
    """读配音配置，支持 `_extends` 覆盖层。

    **为什么要覆盖层**（2026-09-11）：本地 Mac 只装得了 mlx（qwen3_tts），
    云端只装得了 CUDA（indextts2），同一个 `engine` 字段喂不了两边。
    若让云端配置整份复制，两份必然分叉——加一条 readings 词条要改两处，
    漏一处就是静默不一致（而读音分叉的代价是某一期突然念错）。
    覆盖层只写差异，其余字段从基配置继承。
    """
    if path is None:
        path = _active_config_path()
    if not path.exists():
        hint = (
            "若首次拉取仓库，先 `cp config/voice.example.json config/voice.json` "
            "并填入本机 `ref_audio`。"
            if path.name == "voice.json"
            else "先跑 `python -m pipeline.tts probe` 选定音色，再把结论写进这个文件。"
        )
        raise SystemExit(f"FAIL 缺少 {path}。{hint}")
    # 前置校验（2026-08-18 复盘②）：坏 JSON / 缺必要键在加载处当场报——
    # 不拦的话，流到 Engine 构造或 _voice_fingerprint 才是裸 KeyError，
    # 报错离病根隔了好几层
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit(f"FAIL {path} 不是合法 JSON：{e}")

    base_name = cfg.get("_extends")
    if base_name:
        base_path = Path(base_name)
        if not base_path.is_absolute():
            base_path = paths.CONFIG / base_name
        if not base_path.exists():
            extra = (
                "（请先在本机 cp config/voice.example.json config/voice.json 填好 ref_audio；"
                "若在云端运行，请先在本机执行 python -m pipeline.cloud push 或 cloud sync-code 同步配置）"
                if base_path.name == "voice.json"
                else ""
            )
            raise SystemExit(f"FAIL {path} 的 _extends 指向不存在的 {base_path}{extra}")
        base = load_config(base_path)
        base_voices = base.get("voices")
        child_voices = cfg.get("voices")
        base_emotions = base.get("emotions")
        child_emotions = cfg.get("emotions")
        base.update({k: v for k, v in cfg.items() if k != "_extends"})
        if isinstance(base_voices, dict) and isinstance(child_voices, dict):
            base["voices"] = merge_voices_dict(base_voices, child_voices)
        if isinstance(base_emotions, dict) and isinstance(child_emotions, dict):
            base["emotions"] = merge_voices_dict(base_emotions, child_emotions)
        cfg = base

    raw_voices = cfg.get("voices")
    if isinstance(raw_voices, dict) and DEFAULT_VOICE in raw_voices:
        raise SystemExit(
            f"FAIL {path} 的 voices 表不能包含保留键 '{DEFAULT_VOICE}'"
            f"（默认音色由顶层 ref_audio 定义）"
        )

    missing = [k for k in ("engine", "model", "ref_audio") if not cfg.get(k)]
    if missing:
        raise SystemExit(
            f"FAIL {path} 缺必要字段：{'、'.join(missing)}。"
            f"engine/model/ref_audio 缺一不可，对照 config/voice.json 的 _note 补齐"
        )
    return cfg


# 按句合成，不按段合成。
#
# **IndexTTS 对整句时长有先验，文本一长就压着念。** 2026-07-29 实测段 17：
#     整段 82 字一次合成  →  14.46s = 5.67 字/秒
#     拆 4 句分别合成      →  20.22s = 4.05 字/秒，句间 3.55–4.51
# 全篇按段合成时语速落在 3.66–5.67（极差 1.55×），且与字数正相关 r=+0.613——
# 也就是说长段落必然念得快，这是系统性的，不是随机波动。听感上就是「语速不统一」。
#
# 按句合成还有个附带好处：单句更短，回读质检的粒度也更细，出问题时能定位到句。
SENT_END = re.compile(r"(?<=[。？！])")
# 单个合成单元的字数上限。超过就在逗号处再断。
#
# 历史演进：
# - 2026-07-29（IndexTTS-1.5）：模型有整句时长压缩先验，超过 30 字会压语速吞字，故定 30。
# - 2026-11-20（Qwen3-TTS 1.7B Base 消融）：Qwen3 无时长压缩先验，反而是按 30 字在逗号处
#   强拆冷启动会把句内 F0/RMS 跳变放大 2–3 倍（C0→C1：21.9 Hz → 8.0 Hz，CER 3.1% → 1.9%）。
#   升至 90 字后正常整句一次合成（下游 render._split_long 照常按显示行宽拆字幕卡），
#   仅极端超长复句（>90 字）仍保留逗号兜底。
MAX_SYNTH_CHARS = 90
_COMMA = "，、；："
# 句间停顿。2026-11-23 改用 25ms 帧 RMS（-45 dBFS）裁净首尾死静音并保留 30ms 气口后，
# 句间总停顿 = 0.03 + 0.46 + 0.03 = 0.52s（复刻旧版真实成片 B0_prod_actual 节奏，
# 消除 ICL 首尾 0.7–0.9s 近静音漏裁造成的 1.55–1.83s 冷场，又不致过紧）。
SENT_GAP = 0.46
# 裁静音门限：主口径走 25ms 窗 RMS > TRIM_RMS_DB（与 _longest_gap 的 GAP_DB 同口径），
# 防止 -64 dB 死静音里零星 -53 dB 单点微底噪骗过单采样点阈值；极短片段（< 1 窗）退回 TRIM_DB。
TRIM_DB = 1e-3
TRIM_RMS_DB = -45.0
TRIM_WIN_S = 0.025
TRIM_HOP_S = 0.010
TRIM_PAD_S = 0.030

# **送进合成器之前剥掉的符号：纯书面标记，念不出来。**
#
# 2026-07-30 实测：「谁更该“赢”。」念成「谁更该**非赢匪**」，
# 「她那句“好啊”后面」念成「她那句**非好啊非**」——IndexTTS 把弯引号
# 当成字符各吐了一个音节出来。回读 CER 只有 7%，**没到 20% 的门槛，门禁放行了**，
# 要人听出来才发现。
#
# 与 write-script 里那条同源：「补充信息写成短句，不塞括号——括号念不出来」。
# 引号当时漏了，而它比括号更常用。
#
# **只剥没有读音的符号。** 逗号、句号、破折号一律保留：它们控制停顿，
# IndexTTS 靠它们断气口，剥了语速会乱。破折号实测不会被念出音（回读里它安静地消失了）。
#
# 字幕那一侧不受影响——引号照常显示，剥的只是喂给合成器的那份文本。
_MUTE = re.compile(r"[“”‘’\"'「」『』《》〈〉（）()\[\]【】]")
# D180（2026-12-09）：中文包裹类引号/书名号不再一律删空导致专名与正文黏连（`CD《StarRingChild》`→`CDStarRingChild`），
# 改为在两侧均邻近发音正文且无既有停顿标点时转成逗号 `，` 给出气口（本地 MLX Qwen3-TTS 实测：
# 删空在《Kowairo》与「比弦乐器……」处均 0ms 停顿；转 `，` 后两处分别产出 260–280ms 与 580ms 自然停顿，
# 书名号连排场景产出 380–560ms 停顿，Whisper 回读零额外音节）。ASCII 引号/撇号与括号仍静默剥除，
# 避免撕裂英文缩写/所有格（`we'll`、`Rockin'on`、`Heaven's Feel`）。
_PAUSE_MARKS = re.compile(r"[“”‘’「」『』《》〈〉【】]+")
_SILENT_MUTE = re.compile(r"[\"'（）()\[\]]")
_BOUNDARY_PUNCT = frozenset("，。！？；：、—…,.!?;: \t\n")


def _mute_for_speech(s: str) -> str:
    """剥除纯书面符号，同时在中文书名号/引号边界保留逗号气口（D180）。纯函数。"""
    s = _SILENT_MUTE.sub("", s)

    def _repl(m: re.Match[str]) -> str:
        left = s[:m.start()].rstrip()
        right = s[m.end():].lstrip()
        if not left or not right:
            return ""
        if left[-1] in _BOUNDARY_PUNCT or right[0] in _BOUNDARY_PUNCT:
            return ""
        return "，"

    s = _PAUSE_MARKS.sub(_repl, s)
    return re.sub(r"[ \t]+，", "，", s)


@lru_cache(maxsize=8)
def _voice_cfg(path: Path) -> dict:
    """voice.json 按路径缓存：同一份配置一个进程只读一次。

    `speakable` 每句都要调，绝不能每句读一次盘（下面 `_readings` 的注释
    早就写明了这条约束）。**按路径做缓存键**而不是零参缓存：测试会
    monkeypatch `CONFIG` 指到临时文件，零参缓存会让后来的用例吃到上一个
    用例的脏缓存（红队核实的假红陷阱）；路径变了自然 miss。

    `config/voice.json` 本机未创建（如 CI / fresh clone）时，回退读同目录
    `voice.example.json`（或返回空字典），确保纯函数测验与受控词表查询可用。
    """
    p = Path(path)
    if not p.exists() and p.name == "voice.json":
        example = p.with_name("voice.example.json")
        if example.is_file():
            p = example
        elif EXAMPLE_CONFIG.is_file():
            p = EXAMPLE_CONFIG
        else:
            return {}
    elif not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


@lru_cache(maxsize=8)
def _injections_for(path: Path) -> dict[str, str]:
    """按路径缓存 `pinyin_injections`（TONE3 统一表示，引擎语法由 g2p 分派）。"""
    return g2p.load_injections(_voice_cfg(path))


def _readings() -> dict[str, str]:
    """`config/voice.json` 的读音替换表（键 = 原文词，值 = 合成侧同音替换词）。

    **IndexTTS 念错多音字/生僻字没有参数能修**——读音由模型内部判断。
    只能在合成文本上换成模型不会念错的同音字（2026-08-09 实测：
    喰种→餐种、绚都→绚督 有效）。字幕用稿子原文，替换只发生在合成侧。
    每次合成句都调 speakable，表必须只读一次，不能每句读文件。

    **v2 起降级为「逐案 override」**：音读泄漏改由 `g2p` 的拼音直注层治理，
    本表只保留自动注音仍读错的残余个例。
    """
    return _current_voice_cfg().get("readings", {})


def _injections() -> dict[str, str]:
    """voice.json 的 `pinyin_injections`（TONE3 统一表示，引擎语法由 g2p 分派）。"""
    active = _ACTIVE_VOICE_TABLES.get()
    if active is not None:
        return active[1]
    return _injections_for(_active_config_path())


def speakable_traced(
    s: str, engine_kind: str, overlay: dict | None = None, label: str | None = None
) -> tuple[str, list[dict]]:
    """念得出来的那份文本 + 注入记录（v2 链路，架构设计三.2）。

    链路：剥不发音符号 → readings 逐案 override → 拼音直注。

    **两层分工（2026-09-12 修正）：**
      · 与拼音表**同键**的 readings 条目跳过：同键一律交拼音——拼音对模型是
        物理阻断（无日语语义映射可借调），同音字只是概率规避（换个字赌它不漂）。
      · 其余 readings 条目必须**抢在直注之前**跑。旧顺序（先直注、后 readings）
        有一个静默失效：readings 的长键只要含一个会被注入的子串就整条失配，
        于是落到更短的键上。2026-09-12 EGOIST 一期顺听实录：长键「koeda 以活人
        身份走上台前」含 g2p 会注入的「台前」→ 失配 → 落到短键 `koeda→こえだ`
        → **整句被 Qwen3 当日语念**（人耳确认，Whisper 三次回读全是乱码）。
        旧顺序下 60 余条同键条目也一直在静默死着（拼音先吃掉了原文）。

    顺序反过来（readings 全覆盖在前）也不行：那会把 60 余个已在拼音表里的词
    从「拼音直注」降级成「同音字替换」，是拿强手段换弱手段。
    """
    s = _mute_for_speech(s)
    inj = _injections()
    if overlay:
        from . import corrections

        eff = corrections.effective_injections(overlay, label)
        inj = {**inj, **eff}
    for src, rep in _readings().items():
        if src in inj:
            continue           # 同键：交拼音直注，见上
        s = s.replace(src, rep)
    s, applied = g2p.inject(s, inj, engine_kind)
    return s, applied


def speakable(
    s: str, engine_kind: str = "qwen3_tts", overlay: dict | None = None, label: str | None = None
) -> str:
    """念得出来的那份文本。字幕用原文，合成用这个。"""
    return speakable_traced(s, engine_kind, overlay=overlay, label=label)[0]


# 默认情绪/语速/音色：不写字段的段落落到这些默认值，行为与单音色期一致。
DEFAULT_EMOTION = "平静叙述"
DEFAULT_SPEED = "中"


def _emotion_anchor_pair(emo_name: str, emo_params: dict | None) -> tuple[str | None, str | None]:
    """解析并校验情绪条目中的可选成对 ICL 锚点 `(icl_anchor_audio, icl_anchor_text)`。纯函数。"""
    if not isinstance(emo_params, dict):
        return None, None
    raw_audio = emo_params.get("icl_anchor_audio")
    raw_text = emo_params.get("icl_anchor_text")
    if raw_audio is not None and not isinstance(raw_audio, str):
        raise SystemExit(f"FAIL 情绪 '{emo_name}' 的 icl_anchor_audio 必须是字符串或 null")
    if raw_text is not None and not isinstance(raw_text, str):
        raise SystemExit(f"FAIL 情绪 '{emo_name}' 的 icl_anchor_text 必须是字符串或 null")
    anc_audio = raw_audio.strip() if isinstance(raw_audio, str) and raw_audio.strip() else None
    anc_text = raw_text.strip() if isinstance(raw_text, str) and raw_text.strip() else None
    if bool(anc_audio) != bool(anc_text):
        raise SystemExit(
            f"FAIL 情绪 '{emo_name}' 的 icl_anchor_audio 与 icl_anchor_text 必须成对配置（且非空）"
        )
    return anc_audio, anc_text


def _emotion_anchor_key(cfg: dict, emotion: str | None, voice: str | None = None) -> str | None:
    """计算默认音色情绪覆写锚点的指纹键 `<icl_anchor_audio>#<sha8(text)>`；
    未覆写或使用非默认命名音色时返回 None。纯函数。
    """
    if _norm_voice(voice) is not None:
        return None
    emo_name, emo_params = resolve_emotion(cfg, emotion)
    anc_audio, anc_text = _emotion_anchor_pair(emo_name, emo_params)
    if not anc_audio or not anc_text:
        return None
    anc_h = hashlib.sha256(anc_text.encode("utf-8")).hexdigest()[:8]
    return f"{anc_audio}#{anc_h}"


def _emotion_anchor_key_for_reuse(
    cfg: dict, emotion: str | None, voice: str | None = None
) -> str | None:
    """复用比对专用版本：配置未提供 emotions 表（如极简单测桩）或未命中时返回 None，
    命中表内条目时严格校验并返回与 `_emotion_anchor_key` 一致的指纹键。
    """
    if _norm_voice(voice) is not None:
        return None
    table = {
        k: v
        for k, v in (cfg.get("emotions") or {}).items()
        if not str(k).startswith("_") and isinstance(v, dict)
    }
    name = emotion or DEFAULT_EMOTION
    if name not in table:
        return None
    anc_audio, anc_text = _emotion_anchor_pair(name, table[name])
    if not anc_audio or not anc_text:
        return None
    anc_h = hashlib.sha256(anc_text.encode("utf-8")).hexdigest()[:8]
    return f"{anc_audio}#{anc_h}"


def resolve_emotion(cfg: dict, emotion: str | None) -> tuple[str, dict]:
    """情绪名 → (实际生效的情绪名, 引擎参数字典)。纯函数。

    表外词在 check_script 已拦下；这里若再遇一次（比如绕过 check 直接调 run）
    就报错而不静默回退——静默回退会造出「写了但没生效」的安慰剂，
    而防止这种安慰剂正是这两个字段进 manifest 的目的。
    """
    table = {k: v for k, v in (cfg.get("emotions") or {}).items() if not k.startswith("_")}
    name = emotion or DEFAULT_EMOTION
    if name not in table:
        raise SystemExit(
            f"FAIL 情绪 '{name}' 不在 voice.json 的受控词表内（{sorted(table)}）。"
            f"表外词无法映射到引擎参数，也不会进 manifest——不静默回退。"
        )
    params = dict(table[name])
    _emotion_anchor_pair(name, params)
    return name, params


def resolve_speed(cfg: dict, speed: str | None) -> tuple[str, float]:
    """语速名 → (实际生效的语速名, 时长系数)。纯函数。"""
    table = {k: v for k, v in (cfg.get("speed") or {}).items() if not k.startswith("_")}
    name = speed or DEFAULT_SPEED
    if name not in table:
        raise SystemExit(
            f"FAIL 语速 '{name}' 不在 voice.json 的受控词表内（{sorted(table)}）。"
        )
    return name, float(table[name])


def resolve_voice(cfg: dict, voice: str | None) -> dict:
    """音色名 → 归一化音色规格字典。纯函数。

    `voice=None` 或保留字 `'default'` 走顶层默认 `ref_audio` 与顶层 ICL 锚点；
    传命名音色名时从 `cfg["voices"]` 查表，**不继承顶层 `icl_anchor_*`**
    （避免默认音色的黄金锚点串进别的说话人，与 `probe --ref` 清掉顶层锚点同源）。
    表外音色直接报错，绝不静默回退到默认音色。
    """
    raw_table = cfg.get("voices")
    if isinstance(raw_table, dict) and DEFAULT_VOICE in raw_table:
        raise SystemExit(
            f"FAIL voice.json 的 voices 表不能包含保留键 '{DEFAULT_VOICE}'"
            f"（默认音色由顶层 ref_audio 定义）"
        )
    if voice is None or voice == DEFAULT_VOICE:
        return {
            "name": None,
            "ref_audio": cfg["ref_audio"],
            "ref_text": cfg.get("ref_text"),
            "icl_anchor_audio": cfg.get("icl_anchor_audio"),
            "icl_anchor_text": cfg.get("icl_anchor_text"),
            "lang_code": cfg.get("lang_code", "auto"),
            "cpm": None,
        }
    table = {
        str(k): v
        for k, v in (raw_table or {}).items()
        if not str(k).startswith("_") and isinstance(v, dict)
    }
    if voice not in table:
        raise SystemExit(
            f"FAIL 音色 '{voice}' 不在 voice.json 的 voices 表内（{sorted(table)}）。"
            f"请先在 config/voice.json 的 voices 中登记该音色，不静默回退到默认音色。"
        )
    entry = table[voice]
    err = validate_voice_entry(voice, entry)
    if err:
        raise SystemExit(f"FAIL {err}")
    ref_audio = entry["ref_audio"].strip()
    raw_anc_audio = entry.get("icl_anchor_audio")
    raw_anc_text = entry.get("icl_anchor_text")
    anc_audio = raw_anc_audio.strip() if isinstance(raw_anc_audio, str) and raw_anc_audio.strip() else None
    anc_text = raw_anc_text.strip() if isinstance(raw_anc_text, str) and raw_anc_text.strip() else None
    raw_cpm = entry.get("cpm")
    voice_cpm = parse_positive_cpm(raw_cpm, owner=f"音色 '{voice}' 的 cpm") if raw_cpm is not None else None
    return {
        "name": voice,
        "ref_audio": ref_audio,
        "ref_text": entry.get("ref_text"),
        "icl_anchor_audio": anc_audio,
        "icl_anchor_text": anc_text,
        "lang_code": str(entry.get("lang_code") or cfg.get("lang_code", "auto")),
        "cpm": voice_cpm,
    }


def _voice_ref_legacy_key(cfg: dict, voice: str | None) -> str | None:
    """兼容 ef461a8..26ab78c 旧 manifest 的 v1 参考干声键（仅 `ref_audio[@icl_anchor_audio]`）。"""
    if voice is None or voice == DEFAULT_VOICE:
        return None
    spec = resolve_voice(cfg, voice)
    if spec["icl_anchor_audio"]:
        return f"{spec['ref_audio']}@{spec['icl_anchor_audio']}"
    return spec["ref_audio"]


def _voice_ref_key(cfg: dict, voice: str | None) -> str | None:
    """命名音色进 manifest 与增量复用比对的参考干声键；默认音色（None / 'default'）返回 None。

    包含 ref_audio、icl_anchor_audio + icl_anchor_text 短哈希、ref_text 短哈希与 lang_code，
    确保修改锚点文本、参考文本或语种时自动触发受影响段重配，绝不静默复用旧音频。
    """
    if voice is None or voice == DEFAULT_VOICE:
        return None
    spec = resolve_voice(cfg, voice)
    parts = [spec["ref_audio"]]
    if spec["icl_anchor_audio"]:
        anc_h = hashlib.sha256((spec["icl_anchor_text"] or "").encode("utf-8")).hexdigest()[:8]
        parts.append(f"@{spec['icl_anchor_audio']}#{anc_h}")
    if spec["ref_text"]:
        rt_h = hashlib.sha256(str(spec["ref_text"]).encode("utf-8")).hexdigest()[:8]
        parts.append(f"|rt:{rt_h}")
    parts.append(f"|lang:{spec['lang_code']}")
    return "".join(parts)


def _voice_ref_matches(take_vref: str | None, cfg: dict, cur_voice: str | None) -> bool:
    """比对旧 Take 的 voice_ref 与当前配置是否一致，兼容不含 `|lang:` 的 v1 旧多音色 manifest。"""
    if cur_voice is None:
        return take_vref is None
    if take_vref is None:
        return False
    if take_vref == _voice_ref_key(cfg, cur_voice):
        return True
    if "|lang:" not in take_vref:
        return take_vref == _voice_ref_legacy_key(cfg, cur_voice)
    return False


def _norm_voice(voice: str | None) -> str | None:
    """归一化音色名：保留字 `'default'` 与 None 统一归为 None（走顶层默认音色）。"""
    return None if voice is None or voice == DEFAULT_VOICE else voice


def split_sentences(text: str) -> list[str]:
    out = []
    for s in (x.strip() for x in SENT_END.split(text) if x.strip()):
        out.extend(_split_at_commas(s) if len(normalize(s)) > MAX_SYNTH_CHARS else [s])
    # 剥 _MUTE 后什么都不剩（空/纯标点）的片段没有任何读音——引号喂合成器前
    # 本就剥掉——却被当成独立句子送进时长门禁：D162 的内层引号残句 `」`
    # 估算 0.2s 永远过不了 DUR_BAND，三次重试全挂后整期配音静默退出。
    return [s for s in out if normalize(_MUTE.sub("", s))]


def _split_at_commas(s: str) -> list[str]:
    """长句在逗号处断成若干合成单元，尽量均匀。"""
    pieces, cur = [], ""
    for ch in s:
        cur += ch
        if ch in _COMMA and len(normalize(cur)) >= MAX_SYNTH_CHARS * 0.5:
            pieces.append(cur)
            cur = ""
    if cur:
        # 尾巴太短就并回上一段，别留下三五个字的碎片
        if pieces and len(normalize(pieces[-1] + cur)) <= MAX_SYNTH_CHARS:
            pieces[-1] += cur
        else:
            pieces.append(cur)
    return pieces or [s]


def _tail_artifact(a: list[int], sr: int, hi: int) -> int:
    """找出结尾那段「机械声」的起点；没有就返回 hi。

    **IndexTTS 在停止符附近会吐出一段条件不良的帧，BigVGAN 把它渲成一声低频闷响。**
    2026-07-29 实测「那不是牺牲。」：话音结束后先安静 100ms，最后 100ms 又冒出能量，
    0–1.5kHz 回到接近正常语音的强度，而 4–12kHz 比正常语音低 15–20dB——
    低频足、高频缺，听感就是「登」。58 句里 39 句有这个尾巴，中位 100ms。

    按响度裁不掉它（它够响，不算静音），得按形状认：
    **主体语音 → 一段明显的谷 → 又冒起来 → 结束**。认这个谷，从谷处切。
    没有谷就说明结尾是正常收音，不动。
    """
    win = int(sr * 0.02)                        # 20ms 一格
    look = min(hi, int(sr * 0.6))
    seg = a[hi - look:hi]
    env = [max((abs(x) for x in seg[i * win:(i + 1) * win]), default=0)
           for i in range(look // win)]
    if len(env) < 6:
        return hi
    peak = max(env) or 1

    # 找最后一段**连续的谷**（≥40ms 低于峰值 12%），谷之后只要还有东西就是尾巴。
    #
    # 判据的关键是「谷」，不是「谷后面有多响」。初版要求谷后冒到峰值 50% 以上，
    # 结果段 2 的两句只冒到 45% 和 29%，全漏了——而人耳照样听得见。
    # 谷后面那截**是长是短**才是可靠的区分：机械声是 60–140ms 的一小截，
    # 真语音接着说下去会长得多，所以用 TAIL_MAX 卡住，不用响度卡。
    QUIET, MIN_RUN, TAIL_MAX = 0.12, 2, 0.25
    runs, rs = [], None
    for i, v in enumerate(env + [peak]):        # 末尾补一格，让最后一段谷也能收口
        if v < peak * QUIET:
            if rs is None:
                rs = i
        else:
            if rs is not None and i - rs >= MIN_RUN:
                runs.append((rs, i))
            rs = None
    if not runs:
        return hi
    start, end = runs[-1]                       # 最后一段谷
    if end >= len(env):
        return hi                               # 谷一直到结尾，本来就是正常收尾
    burst = env[end:]                           # **只量谷之后那一小截**，不含谷本身。
    # 初版把谷也算进长度，而那两句的谷有 460ms，一量就超限，反倒把本来能裁的漏掉了。
    if max(burst) < peak * 0.15:
        return hi                               # 谷之后没东西
    if len(burst) * win > sr * TAIL_MAX:
        return hi                               # 谷之后还很长，那是真语音，不敢动
    return hi - look + start * win              # 从谷的起点切


def _trim_silence(path: Path, check_tail: bool = True) -> None:
    """裁掉首尾静音与结尾的机械声，就地重写。

    每句自带的首尾静音长短不一（ICL 模式下首部常见 0.7–0.9s、尾部 0.2–0.6s 的 -64 dB
    近静音），旧版按单采样 > -60 dBFS 判有声会被 -53 dB 零星微毛刺骗过导致一刀未裁，
    叠加 SENT_GAP / para_gap 后把停顿撑成 1.55–1.83s。2026-11-23 改按 25ms 帧 RMS
    > TRIM_RMS_DB（-45 dBFS，与 _longest_gap 同口径）定位起止并首尾各留 TRIM_PAD_S
    （30ms）保护气口，再由 SENT_GAP / para_gap 精准控制节奏。

    `check_tail`：结尾机械声检测只对 IndexTTS 开——那是 BigVGAN 对停止符附近
    条件不良帧的渲染产物；Qwen3-TTS 没有这个成因（2026-09-05 审计复核：
    Qwen3 时代 80 句产物零触发），白跑一道启发式只会增加误裁句尾真音的机会。
    """
    import wave
    import struct
    import numpy as np

    with wave.open(str(path)) as w:
        sr, n = w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if n == 0:
        return
    a_np = np.frombuffer(raw, dtype=np.int16)
    win = max(1, int(sr * TRIM_WIN_S))
    hop = max(1, int(sr * TRIM_HOP_S))
    if n >= win:
        x = a_np.astype(np.float64) / 32768.0
        n_frames = 1 + (n - win) // hop
        frames = np.lib.stride_tricks.sliding_window_view(x, win)[::hop][:n_frames]
        rms_db = 20.0 * np.log10(np.sqrt(np.mean(frames ** 2, axis=1) + 1e-12) + 1e-12)
        active = np.flatnonzero(rms_db > TRIM_RMS_DB)
        if len(active) == 0:
            lo, hi = 0, n
        else:
            lo = int(active[0]) * hop
            hi = min(n, int(active[-1]) * hop + win)
    else:
        thr = 32768 * TRIM_DB
        a_list = a_np.tolist()
        lo = next((i for i, v in enumerate(a_list) if abs(v) > thr), 0)
        hi = next((i for i in range(n - 1, -1, -1) if abs(a_list[i]) > thr), n - 1) + 1
    if check_tail:
        hi = _tail_artifact(a_np.tolist(), sr, hi)   # 先砍掉结尾的机械声
    pad = int(sr * TRIM_PAD_S)                # 前后各留 30ms，保护柔辅音与气口
    lo = max(0, lo - pad)
    hi = min(n, hi + pad)
    if hi - lo < int(sr * 0.05):              # 兜底：别把整句裁没了
        lo, hi = 0, n
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes(struct.pack(f"<{hi - lo}h", *a_np[lo:hi].tolist()))


# **句内死寂门禁（D87）。** 2026-10-13《束胸力学》段 6 第 2 句：语音 4.6 s 就念完，引擎又吐出
# 5.8 s 近静音尾巴（-55~-72 dB，中间夹一声 -34 dB 杂音），成片里就是「念到一半愣住」。
# `_trim_silence` 按单个采样 > -60 dBFS 算有声，底噪和那声杂音都够得着，一点没裁；
# 回读 CER 与时长带也都放行了——这类坏样本只能直接量静音。
#
# 门槛取实测：全库 296 段的句内最长静音（50 ms 窗 RMS < -45 dB），正常段 ≤1.75 s
# （多数 ≤1.25 s，逗号气口），段 6 是 4.35 s + 1.75 s 的孤立异常。2.0 s 离正常段有余量。
MAX_INNER_GAP = 2.0
GAP_DB = -45.0
_GAP_WIN = 0.05


def _longest_gap(path: Path) -> float:
    """一个合成单元里最长连续静音的秒数（50 ms 窗 RMS 低于 GAP_DB 记为静音）。

    在 `_trim_silence` 之后量，首尾静音已经裁掉，量到的就是句内停顿。
    """
    import wave
    import numpy as np

    with wave.open(str(path)) as w:
        sr = w.getframerate()
        a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float64) / 32768
    win = max(1, int(sr * _GAP_WIN))
    n = len(a) // win
    if n == 0:
        return 0.0
    rms = np.sqrt((a[: n * win].reshape(n, win) ** 2).mean(axis=1))
    quiet = 20 * np.log10(rms + 1e-12) < GAP_DB
    best = run = 0
    for q in quiet:
        run = run + 1 if q else 0
        best = max(best, run)
    return round(best * _GAP_WIN, 2)


def _seed_pins(seg: Segment, seeds: dict | None) -> tuple[int | None, ...]:
    """该段每个合成单元会用的**钉种子**（None = 没钉，走派生式 attempt*1000+index+offset）。

    `seeds` 是 `segment_seeds` 的**原始映射**（不是整个 cfg）：调用方一律传
    `engine.segment_seeds` 或 `cfg["segment_seeds"]`，两者同源。键规则与
    `Engine.segment_seeds` 一致：单句段的单元就是这一段（键 = 段号 label）；
    逐句段的单元是每一句，段级键 label 优先，其次句级老键 `21.1`（兼容旧表）。

    **它是段级复用判据的一部分**（2026-09-13）：此前 `segment_seeds` 完全没进复用
    比对，于是配置里给某段钉了/换了种子，同文本同读音的旧 wav 会被静默复用——
    「改了种子却什么也没发生」，与 `synth_logic` 当初的毛病同一类。
    """
    table = {str(k): int(v) for k, v in (seeds or {}).items()
             if not str(k).startswith("_")}   # _note 注释键：全项目配置纪律，漏了 int(v) 当场崩
    n = len(split_sentences(seg.text))
    if n <= 1:
        return (table.get(str(seg.label)),)
    pin = table.get(str(seg.label))
    return tuple(pin if pin is not None else table.get(f"{seg.label}.{i}")
                 for i in range(1, n + 1))


def render_segment(
    engine: Engine, seg: Segment, dest: Path, tail_pause: float | None = None
) -> Take:
    """生成一段：逐句合成、裁静音、按固定停顿拼起来。

    段尾静音优先级：`tail_pause` 显式参数 > `seg.pause`（稿件 `停顿:` 或 `run()` 解析出的换人停顿）
    > `_para_gap()` 默认值。
    """
    overlay = getattr(engine, "cfg", {}).get("overlay")
    pause = round(
        float(tail_pause) if tail_pause is not None
        else (float(seg.pause) if seg.pause is not None else _para_gap()),
        3,
    )
    sents = split_sentences(seg.text)
    if len(sents) <= 1:
        take = _render_one(engine, seg, dest, overlay_label=seg.label)
        speak = take.duration
        _pad_tail(dest, pause)
        take.duration = round(probe_duration(dest), 3)
        take.sentences = [{"text": seg.text, "start": 0.0, "duration": round(speak, 3)}]
        take.seed_pins = list(_seed_pins(seg, getattr(engine, "segment_seeds", {})))
        take.pause_after = pause
        return take

    tmp_dir = dest.parent / f".{dest.stem}-sents"
    tmp_dir.mkdir(exist_ok=True)
    try:
        # 段级钉种子在此查一次，逐句往下传（句级键 `21.1` 只可能以句级键存在，
        # 让 _render_one 自己查表会把它静默丢掉——见 _render_one 文档）。
        # **只传真正的钉值**：没钉的句子交给 `_seed_for` 走统一基准（同段各句一致，
        # 段内无音色断层），而把基准当 override 传下去会顺手把重试也钉死。
        pinned = getattr(engine, "segment_seeds", {}).get(str(seg.label))

        def render_pass(seed_pin: int | None):
            """把整段的句子排一遍 → (parts, meta, seeds, worst_cer, tries, skipped)。

            `seeds` 是每句实际用掉的种子连同它的 attempt 次数（选统一种子要用）。
            """
            parts: list[Path] = []
            meta: list[dict] = []
            seeds: list[tuple[int | None, int]] = []
            worst_cer, tries, skipped, at = 0.0, 1, False, 0.0
            for i, s in enumerate(sents, 1):
                p = tmp_dir / f"{i:02d}.wav"
                sub_pin = getattr(engine, "segment_seeds", {}).get(f"{seg.label}.{i}")
                take = _render_one(
                    engine,
                    Segment(
                        seg.index * 100 + i,
                        f"{seg.label}.{i}",
                        s,
                        seg.emotion,
                        seg.speed,
                        seg.voice,
                    ),
                    p,
                    seed_override=seed_pin if seed_pin is not None else sub_pin,
                    overlay_label=seg.label,
                )
                seeds.append(((take.seeds_used or [None])[0], take.attempts))
                parts.append(p)
                d = probe_duration(p)
                meta.append({"text": s, "start": round(at, 3), "duration": round(d, 3)})
                at += d + SENT_GAP
                worst_cer = max(worst_cer, take.cer)
                tries = max(tries, take.attempts)
                skipped = skipped or take.qc_skip is not None
            return parts, meta, seeds, worst_cer, tries, skipped

        # 有人钉过种子就不动：句级钉值（`21.2`）本身就是**有意的**段内不一致，
        # 统一重排会把人的指定盖掉。要统一的是「靠重试换种子才过」那种意外分歧。
        has_pin = pinned is not None or any(
            getattr(engine, "segment_seeds", {}).get(f"{seg.label}.{i}") is not None
            for i in range(1, len(sents) + 1))
        parts, meta, seeds, worst_cer, tries, skipped = render_pass(pinned)
        if not has_pin and len({s for s, _ in seeds}) > 1:
            # **段内种子必须一致。** 某一句靠换种子才过质检时，它会落在与邻居不同的
            # 采样上，成片里就是这一句的音色/语速与上下文断层（2026-09-13 三期实测：
            # 段22 第一句 4208、其余四句 7，人耳听出来的正是「段内音色偏移」）。
            # 质检判据本来就是段级的（过不过看整段），执行也得段级：整段**回基准种子**
            # 重排（不是用那句撞出来的派生种子——7 是人耳盲评选定的基准，整段认它），
            # 那一声过不了质检就按 ASR 盲区豁免交人耳。基准种子整段都过不了（豁免也救不了，
            # 如句内死寂）时才退到第一遍撞出来的那个替代种子，仍是整段统一（D87）。
            base = _seed_for(engine, seg, None, 1)
            print(f"  段内种子不一致 {[s for s, _ in seeds]} → 整段回基准种子 {base} 重排",
                  file=sys.stderr)
            alts = sorted({s for s, _ in seeds if s is not None and s != base})
            fail: SystemExit | None = None
            try:
                parts, meta, seeds, worst_cer, tries, skipped = render_pass(base)
            except SystemExit as ex:
                fail = ex
            if fail is not None and len(alts) == 1:
                # 基准种子在某句上就是坏的（D87：句内死寂这类坏样本，换回同一种子必然原样复现）。
                # 第一遍撞出来的替代种子只有一个时，整段统一换它重排——段内仍然一致。
                print(f"  WARN 段落 {seg.label} 按基准种子 {base} 整段重排不达标（{fail}），"
                      f"整段改用种子 {alts[0]} 重排", file=sys.stderr)
                _progress_note(f"基准种子 {base} 不达标，整段改用种子 {alts[0]}")
                try:
                    parts, meta, seeds, worst_cer, tries, skipped = render_pass(alts[0])
                    fail = None
                except SystemExit as ex:
                    fail = ex
            if fail is not None:
                # 不回退到第一遍：那会拼出「一半基准种子、一半派生种子」的音频，
                # 比两种都差。诚实失败 + 给出退路（单段钉种子是既有机制）。
                raise SystemExit(
                    f"{fail}\n"
                    f"     ↑ 这段是「某句靠重试换种子才过」的段，按基准种子 {base}"
                    f"{'、替代种子 ' + str(alts[0]) if len(alts) == 1 else ''} 整段重排后"
                    f"仍不达标。\n"
                    f"       退路：给这一段钉另一个种子"
                    f"（config/voice.json 的 segment_seeds，键 \"{seg.label}\"）。")
        seeds_used: list[int] = [s for s, _ in seeds if s is not None]
        _concat_with_gap(parts, dest, SENT_GAP)
        _pad_tail(dest, pause)
        # 段级 Take 的情绪/语速/音色按段落声明记录（与上面逐句渲染无关：
        # 一个段落的声明对它内部每个句子都成立）；注入记录按段汇总去重。
        emo_name, _ = resolve_emotion(engine.cfg, seg.emotion)
        spd_name, _ = resolve_speed(engine.cfg, seg.speed)
        eff_voice = _norm_voice(seg.voice)
        voice_ref = _voice_ref_key(engine.cfg, eff_voice) if eff_voice is not None else None
        emo_anchor = _emotion_anchor_key(engine.cfg, seg.emotion, eff_voice)
        seg_injections = speakable_traced(
            seg.text, getattr(engine, "kind", "qwen3_tts"), overlay=overlay, label=seg.label
        )[1]
        return Take(seg.index, seg.label, seg.text, dest.name,
                    round(probe_duration(dest), 3), round(worst_cer, 4), tries, meta,
                    qc_skip="asr-blind" if skipped else None,
                    speakable=speakable(
                        seg.text, getattr(engine, "kind", "qwen3_tts"), overlay=overlay, label=seg.label
                    ),
                    emotion=emo_name, speed=spd_name,
                    g2p_injections=seg_injections or None,
                    synth_logic=SYNTH_LOGIC_VERSION,
                    seed_pins=list(_seed_pins(seg, getattr(engine, "segment_seeds", {}))),
                    seeds_used=seeds_used or None,
                    seed_base=getattr(engine, "seed_offset", 0),
                    voice=eff_voice, voice_ref=voice_ref, pause_after=pause,
                    emotion_anchor=emo_anchor)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# 每句首尾的淡入淡出长度。
#
# **句子边界必须淡，不能硬拼。** IndexTTS 的 mel 解码遇到停止符就收，尾音是被硬切的，
# `_trim_silence` 也救不了——它按阈值裁，而最后一个「有声样本」本来就在文件末尾，裁无可裁。
# 2026-07-29 实测：37 个句子边界的句尾峰值中位 1513、最高 3022，硬拼上数字静音就是
# 一次包络阶跃，听感是「登」的一声。改成按句合成之后爆点从 20 个涨到 57 个，比改之前更吵。
# 20ms 对语音来说听不出（一个音素通常 50–200ms），但足以把阶跃磨掉。
SENT_FADE = 0.020


def _fade_edges(samples: list[int], sr: int) -> list[int]:
    """余弦淡入淡出。

    **不要用线性。** 线性淡出在淡出的起点留下一个折角——包络连续但导数不连续，
    那个折角本身就会响。2026-07-29 实测 10ms 线性淡出后仍有 6/37 个句边界
    超过 -29 dBFS，最响 -23 dBFS。余弦曲线两端导数都为零，没有折角。
    """
    k = min(int(sr * SENT_FADE), len(samples) // 2)
    if k <= 0:
        return samples
    out = list(samples)
    for i in range(k):
        g = 0.5 * (1.0 - math.cos(math.pi * i / k))
        out[i] = int(out[i] * g)
        out[-1 - i] = int(out[-1 - i] * g)
    return out


def _concat_with_gap(parts: list[Path], dest: Path, gap: float) -> None:
    import wave
    import struct

    with wave.open(str(parts[0])) as w:
        sr = w.getframerate()
    silence = [0] * int(sr * gap)
    out: list[int] = []
    for i, p in enumerate(parts):
        with wave.open(str(p)) as w:
            n = w.getnframes()
            out.extend(_fade_edges(list(struct.unpack(f"<{n}h", w.readframes(n))), sr))
        if i < len(parts) - 1:
            out.extend(silence)
    with wave.open(str(dest), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes(struct.pack(f"<{len(out)}h", *out))


def _para_gap() -> float:
    """段与段之间的停顿秒数（段落呼吸），`config/project.json` 的 `script.para_gap`。

    2026-08-10 初定 0.4s（彼时单采样裁静音漏留了 ~0.38s 句首静音，实际听感 ~0.78s）；
    2026-11-23 `_trim_silence` 改 25ms 帧 RMS 裁净首尾死静音（仅留 30ms×2 气口）后，
    默认标定为 0.72s（总段间呼吸 0.78s，精准复刻既定成片节奏，经三档人耳盲听拍板）。
    """
    return float(paths.conf("script.para_gap", 0.72))


def _turn_gap() -> float:
    """相邻两段切换说话人时的默认段尾停顿秒数，`config/project.json` 的 `script.turn_gap`。"""
    return float(paths.conf("script.turn_gap", DEFAULT_TURN_GAP))


def resolve_tail_pause(seg: Segment, next_seg: Segment | None = None) -> float:
    """计算本段末尾应补的纯静音秒数（纯函数）。

    优先级：
    1. 稿件显式 `停顿: <秒>` → 按声明值（用于抢话紧接或悬念留白）；
    2. 相邻下一段切换了说话人且中间未隔前景音乐段
       （`not seg.followed_by_music and _norm_voice(seg.voice) != _norm_voice(next_seg.voice)`）
       → `_turn_gap()`（默认 1.08s）；
    3. 同人续说、单音色独白、紧接前景音乐段或全片末段 → `_para_gap()`（默认 0.72s）。
    """
    if seg.pause is not None:
        rounded = round(float(seg.pause), 3)
        return 0.0 if rounded == 0.0 else rounded
    if (
        next_seg is not None
        and not seg.followed_by_music
        and _norm_voice(seg.voice) != _norm_voice(next_seg.voice)
    ):
        return round(_turn_gap(), 3)
    return round(_para_gap(), 3)


def _pad_tail(path: Path, secs: float) -> None:
    """段尾追加 `secs` 秒纯静音。必须在 `_trim_silence` / `_concat_with_gap` 之后调用，
    否则会被裁掉。纯数字零不会产生包络阶跃（见 SENT_FADE 注释）。
    """
    if secs <= 0:
        return
    import wave
    import struct
    with wave.open(str(path)) as w:
        sr = w.getframerate()
        data = w.readframes(w.getnframes())
    extra = int(round(sr * secs))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes(data + struct.pack(f"<{extra}h", *([0] * extra)))


def _repad_tail(path: Path, old_pause: float, new_pause: float) -> None:
    """无损重垫段尾纯静音：只剥离尾部至多 `old_pause` 秒的精确零值采样，再追加 `new_pause` 秒纯静音。

    用于调 `停顿:` 或 `script.turn_gap` 时原地生效，无需重跑 TTS 模型，语音本体逐采样不变。
    临时文件采用点前缀隐藏命名并在异常时清理，避免残留文件被 `seg-*.wav` 误匹配。
    """
    import struct
    import wave

    with wave.open(str(path)) as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError(
                f"_repad_tail 仅支持单声道 16-bit PCM WAV（收到 {w.getnchannels()}ch / {w.getsampwidth()*8}bit）：{path}"
            )
        sr = w.getframerate()
        n = w.getnframes()
        samples = list(struct.unpack(f"<{n}h", w.readframes(n)))
    trim_max = min(len(samples), int(round(sr * max(0.0, float(old_pause)))))
    trimmed = 0
    while trimmed < trim_max and samples[-1 - trimmed] == 0:
        trimmed += 1
    body = samples[: len(samples) - trimmed] if trimmed else samples
    new_extra = int(round(sr * max(0.0, float(new_pause))))
    out = body + ([0] * new_extra)
    tmp = path.parent / f".{path.stem}.repad.tmp.wav"
    try:
        with wave.open(str(tmp), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
            w.writeframes(struct.pack(f"<{len(out)}h", *out))
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _take_path(dest: Path, attempt: int) -> Path:
    """第 attempt 次尝试的临时音频文件。"""
    return dest.parent / f".{dest.stem}.{attempt}.wav"


def _cleanup_takes(dest: Path, attempts: int) -> None:
    """删掉全部尝试的临时文件。"""
    for i in range(1, attempts + 1):
        _take_path(dest, i).unlink(missing_ok=True)


def _best_take(dest: Path, want: float) -> tuple[int, float] | None:
    """豁免路径：从几次尝试里挑「时长达标且最接近估算时长」的一次。

    ASR 盲区段的回读内容不可信，时长是唯一客观质量指标——漏读/重复会改变
    时长（超带被排除），同一句不同种子之间「哪个念得稳」只有时长能比。
    """
    best = None
    for i in range(1, ATTEMPTS + 1):
        p = _take_path(dest, i)
        if not p.exists():
            continue
        d = probe_duration(p)
        ratio = d / want if want else 0.0
        if not (DUR_BAND[0] <= ratio <= DUR_BAND[1]):
            continue
        # 句内死寂不是 ASR 盲区，人耳一听就是坏的——不许经豁免交出去（D87）
        if _longest_gap(p) >= MAX_INNER_GAP:
            continue
        if best is None or abs(d - want) < abs(best[1] - want):
            best = (i, d)
    return best


def _seed_for(engine: Engine, seg: Segment, seed_override: int | None,
              attempt: int) -> int:
    """这一次 attempt 用哪个种子（纯函数）。

    三种情形，判据不一样：

    | 情形 | 种子 | 为什么 |
    |---|---|---|
    | 钉了种子（段级/句级） | 恒为钉值 | 钉值是人对这一段的指定，重试不能偷偷换掉 |
    | 没钉，首次（attempt=1） | `seed_offset` | **同段各句一个种子**：拆句后逐句合成，
      若每句派生不同种子，段内会出现音色与语速断层（2026-09-13 c869b1f 的初衷） |
    | 没钉，重试 | `attempt*1000 + 段号 + seed_offset` | 重试若还用首次那只种子，三次采到的是同一份
      音频，「重试」就是摆设——而重试的用途正是换一次采样看能不能过质检 |

    最后一条是 2026-09-13 补回来的回退：c869b1f 把基准当 override 往下传，
    于是逐句段的三次重试都用了同一个种子，重试机制被静默地关掉了（拆句段恰恰
    是最需要重试的长段）。
    """
    pinned = seed_override if seed_override is not None else \
        getattr(engine, "segment_seeds", {}).get(str(seg.label))
    if pinned is not None:
        return pinned
    off = getattr(engine, "seed_offset", 0)
    return off if attempt == 1 else attempt * 1000 + seg.index + off


def _render_one(
    engine: Engine,
    seg: Segment,
    dest: Path,
    seed_override: int | None = None,
    overlay_label: str | None = None,
) -> Take:
    """生成一句，直到它通过质检；用尽重试仍不过则抛错。

    `seed_override` 是 `render_segment` 传下来的**段级固定种子**：逐句合成时
    每句的 Segment.label 是 `21.1`/`21.2`，而 `segment_seeds` 的键是稿件里的
    段号（`21`）——`_render_one` 自己查表永远查不到，钉的种子会静默失效
    （2026-09-12 实测：钉了 21 的种子，重渲染时长与派生种子那版一模一样）。
    所以查表发生在本函数：先看段级 override，再看句级标签（兼容老表的 13.1 式键）。
    段级 override 由 `render_segment` 查好后传入（它的键跟稿件的段号走），本函数
    自己的查表只兜**句级老键**与**单句路径**（单句段的 label 就是段号，两者同键）。
    
    **ASR 盲区豁免（2026-08-15 加，2026-08-16 改判据）：** Qwen3-TTS 用日语参考
    音色念中文时，Whisper 会把整句听成假名/近音字（「世界忽然退远了」→
    「ク兰テイエンロ」），CER 30-100%，而音频实际念对了（人耳确认）。
    这是 ASR 对音色的失真，不是 TTS 随机念错（S4：门禁拿不到能证伪的信息时，
    跳过样本，不定罪）。

    **豁免判据就是「3 次不同种子全部不达标 + 时长达标」。**
    旧判据还要求回读文本两两相似（_reads_agree），2026-08-16 段落 5.1 实测
    证明它是错的：三次回读在「假名乱码」与「近音中文」两种失真模式间摇摆，
    CER 60/60/30%、内容互不相似，而音频是对的——「转录内容稳定」只是盲区的
    充分条件，不是必要条件。到这一步时，三个不同种子生成的音频 Whisper
    全部听不出正常内容，「无论 TTS 怎么生成 ASR 都严重失真」本身就是盲区证据。
    跑飞风险由两道闸兜住：漏读/重复会改变时长（被 ok_dur 拦下）；豁免只保留
    音频并标 `qc_skip`，成片交人前必须人耳确认——跳过不是通过。
    """
    last = ""
    heard_all: list[str] = []
    # 情绪/语速/音色在循环外解析一次。表外词在这里报错而不是静默回退：
    # 静默回退会造出「写了但没生效」的安慰剂，而防这种安慰剂正是它们进 manifest 的目的。
    emo_name, emo_params = resolve_emotion(engine.cfg, seg.emotion)
    spd_name, _spd_coef = resolve_speed(engine.cfg, seg.speed)
    eff_voice = _norm_voice(seg.voice)
    voice_spec = resolve_voice(engine.cfg, eff_voice) if eff_voice is not None else None
    voice_ref = _voice_ref_key(engine.cfg, eff_voice) if eff_voice is not None else None
    emo_anchor = _emotion_anchor_key(engine.cfg, seg.emotion, eff_voice)
    voice_cpm = voice_spec["cpm"] if voice_spec else None
    want = (
        expected_duration(seg.text, cpm=voice_cpm)
        if voice_cpm is not None
        else expected_duration(seg.text)
    )
    engine_kind = getattr(engine, "kind", "qwen3_tts")
    overlay = getattr(engine, "cfg", {}).get("overlay")
    eff_label = overlay_label if overlay_label is not None else seg.label
    # 每次尝试写独立临时文件（最后 os.replace 到 dest），豁免时要挑 3 次里最好的。
    # 旧实现每次覆盖同一 dest：豁免路径保留的是**最后一次**尝试，而三次是不同种子，
    # 最后一次可能最差（2026-08-16 段落 5.1：attempt 3 把エウテルペ 念成 3s，
    # 前两次歌名时长正常——对 ASR 盲区段，时长是唯一客观质量指标）。
    for attempt in range(1, ATTEMPTS + 1):
        # 只有喂给模型的这份要剥引号。**回读比对那边不用管**——
        # `normalize` 早就把引号算进 `_DROP` 里了，这也正是这个 bug 藏得住的原因：
        # 参考文本没引号，回读多出「非」「匪」两个字，只算 2 处插入，
        # CER 7% 远在 20% 门槛之下，门禁照常放行，要人听出来才发现。
        tmp = dest.parent / f".{dest.stem}.{attempt}.wav"
        seed = _seed_for(engine, seg, seed_override, attempt)
        # v2 链路（架构设计三.2）：剥符号 → readings 逐案 override → 拼音直注
        #（顺序与理由见 speakable_traced：同键交拼音，其余 readings 必须抢在直注前）。
        # 注入记录进 Take.g2p_injections：机器做的替换与 readings 表一样要可审计。
        spk_text, injections = speakable_traced(
            seg.text, engine_kind, overlay=overlay, label=eff_label
        )
        # 仅在段落显式声明了命名音色时传 `voice=`，保持对只收 5 参的历史单音色测桩兼容。
        if eff_voice is not None:
            engine.synthesize(
                spk_text, tmp, attempt, seed=seed, emo_params=emo_params, voice=eff_voice
            )
        else:
            engine.synthesize(spk_text, tmp, attempt, seed=seed, emo_params=emo_params)
        # **裁剪要排在回读之前。** 裁掉的是首尾静音与结尾的机械声，但判据是启发式的，
        # 万一切进了句尾真实的字，只有回读能发现。放在回读之后裁就没人管了。
        # 机械声检测只对 IndexTTS 有意义（Qwen3 无此成因，80 句零触发——见 _trim_silence）。
        _trim_silence(tmp, check_tail=(engine.kind == "indextts"))
        dur = probe_duration(tmp)
        ratio = dur / want if want else 0.0
        gap = _longest_gap(tmp)
        heard = transcribe(tmp)
        edits, err = cer(seg.text, heard)
        heard_all.append(heard)

        ok_dur = DUR_BAND[0] <= ratio <= DUR_BAND[1]
        ok_cer = readback_passes(edits, err)
        ok_gap = gap < MAX_INNER_GAP

        # 级联仲裁（架构设计三.5）：**主读不过才请仲裁**，不是分数融合——
        # 两个 ASR 的 CER 不可比，混合分数等于把两把不同的尺子接起来量。
        attempt_heards: list[tuple[str, float]] = [(heard, err)]
        arbitrated = False
        if not ok_cer:
            _, arbiter = _asr_backends()
            if arbiter:
                try:
                    alt = asr.transcribe_audio(tmp, backend=arbiter)[0]
                    a_edits, a_err = cer(seg.text, alt)
                    attempt_heards.append((alt, a_err))
                    if readback_passes(a_edits, a_err):
                        heard, edits, err = alt, a_edits, a_err
                        ok_cer = True
                        arbitrated = True
                        heard_all.append(f"[仲裁/{arbiter} 通过] {alt}")
                    else:
                        heard_all.append(f"[仲裁/{arbiter} 也未过] {alt}")
                except Exception as ex:
                    # 不静默：仲裁后端故障会让「主读不过」直接掉进重试链，
                    # 若不说清楚，人看到的现象是「质检莫名变严」
                    print(f"    WARN 仲裁后端 {arbiter} 执行失败: {type(ex).__name__}: {ex}",
                          file=sys.stderr)
        if ok_dur and ok_cer and ok_gap:
            os.replace(tmp, dest)
            _cleanup_takes(dest, ATTEMPTS)
            return Take(seg.index, seg.label, seg.text, dest.name,
                        round(dur, 3), round(err, 4), attempt,
                        speakable=spk_text, emotion=emo_name, speed=spd_name,
                        g2p_injections=injections or None, asr_arbitrated=arbitrated,
                        synth_logic=SYNTH_LOGIC_VERSION,
                        seeds_used=[seed], seed_base=getattr(engine, "seed_offset", 0),
                        voice=eff_voice, voice_ref=voice_ref,
                        emotion_anchor=emo_anchor)

        why = []
        if not ok_gap:
            why.append(f"句内静音 {gap:.1f}s（门槛 {MAX_INNER_GAP:.1f}s）")
        if not ok_dur:
            why.append(f"时长 {dur:.1f}s / 估算 {want:.1f}s = {ratio:.2f}×")
        if not ok_cer:
            why.append(f"回读差 {edits} 音节（CER {err:.0%}）「{heard[:40]}」")
            if _LATIN.search(seg.text):
                why.append(f"本句含 {len(_LATIN.findall(seg.text))} 个拉丁专名，"
                           f"CER 判定参考性下降，归 03.5 人耳")
        last = "；".join(why)
        print(f"  第 {attempt} 次不过：{last}", file=sys.stderr)
        # 段号由读取方给（摘要「段 X 合成中」、该段徽标），这里只说句与次：拆句段的单元 label 是「段号.句号」
        sent = (f"第 {seg.label[len(overlay_label) + 1:]} 句" if overlay_label and seg.label != overlay_label else "")
        _progress_note(f"{sent}第 {attempt} 次不过：{last}")

        # D167 / D177：
        # - 含假名句：Whisper 易切语言模式把整句写乱，ok_dur/ok_gap 达标即按 asr-blind 放行；
        # - 含未豁免拉丁字母句（_latin_blind_prone，已与 cer() 同口径剔除豁免歌名，不设 >20% 前置门槛）：
        #   总 CER 越线时经有界通配符中文骨架复核 `_non_latin_readback_passes`（本轮主读或仲裁任一过关），
        #   证实仅拉丁专名被同音转写、中文主干无漏读/跑飞/重复后当次放行；否则照常重试。
        # 纯中文句不进本分支；时长与句内死寂照常拦，不设首轮限制（某次时长不达标重试后，下次达标当次放行）。
        blind_exempt = False
        blind_err = err
        if not ok_cer and ok_dur and ok_gap and _asr_blind_prone(seg.text):
            if _KANA.search(seg.text):
                blind_exempt = True
            else:
                for h_text, h_err in attempt_heards:
                    if _non_latin_readback_passes(seg.text, h_text):
                        blind_exempt = True
                        blind_err = h_err
                        break
        if blind_exempt:
            os.replace(tmp, dest)
            _cleanup_takes(dest, ATTEMPTS)
            print(
                f"  ASR 盲区即放行（句含假名/拉丁专名，回读不可信，交 03.5 人耳）：{seg.text[:30]}…",
                file=sys.stderr,
            )
            _progress_note(f"{sent}按 ASR 盲区放行（含假名/拉丁专名，未验证，人耳兜底）")
            return Take(seg.index, seg.label, seg.text, dest.name,
                        round(dur, 3), round(blind_err, 4), attempt,
                        sentences=None, qc_skip="asr-blind",
                        speakable=spk_text, emotion=emo_name, speed=spd_name,
                        g2p_injections=injections or None,
                        synth_logic=SYNTH_LOGIC_VERSION,
                        seeds_used=[seed], seed_base=getattr(engine, "seed_offset", 0),
                        voice=eff_voice, voice_ref=voice_ref,
                        emotion_anchor=emo_anchor)

    # 3 次重试都用尽且全不达标。判是否 ASR 盲区：时长达标即豁免，不要求
    # 回读文本两两相似（2026-08-16 段落 5.1：三次回读 CER 60/60/30%、
    # 失真模式在假名乱码与近音中文间摇摆，内容互不相似而音频实际念对）。
    best = _best_take(dest, want)
    if best is not None:
        attempt, dur = best
        os.replace(dest.parent / f".{dest.stem}.{attempt}.wav", dest)
        _cleanup_takes(dest, ATTEMPTS)
        print(f"  ASR 盲区豁免（3 次回读均严重失真，人耳确认）：{seg.text[:30]}…",
              file=sys.stderr)
        print(f"    回读：{['「' + h[:30] + '」' for h in heard_all]}", file=sys.stderr)
        return Take(seg.index, seg.label, seg.text, dest.name,
                    round(dur, 3), round(err, 4), ATTEMPTS,
                    sentences=None, qc_skip="asr-blind",
                    speakable=spk_text, emotion=emo_name, speed=spd_name,
                    g2p_injections=injections or None,
                    synth_logic=SYNTH_LOGIC_VERSION,
                    # 豁免段交的是**被选中那一次** attempt 的音频，所以要按它重算种子，
                    # 不能沿用循环里最后一次的值（选中的未必是最后一次）。
                    seeds_used=[_seed_for(engine, seg, seed_override, attempt)],
                    seed_base=getattr(engine, "seed_offset", 0),
                    voice=eff_voice, voice_ref=voice_ref,
                    emotion_anchor=emo_anchor)

    _cleanup_takes(dest, ATTEMPTS)
    raise SystemExit(
        f"FAIL 段落 {seg.label} 重试 {ATTEMPTS} 次仍不达标（{last}）。\n"
        f"     原文：{seg.text}\n"
        f"     不降标准硬交。可能是这段太长或有生僻表达，改稿或换参考干声后重跑。"
    )


# **合成逻辑版本。任何改变合成输出的代码改动都必须 bump 它。**
#
# 为什么需要这个号：增量复用的判据是「文本没变 + 音色没变 + 合成文本没变」，
# 它看不出**引擎代码**变了。2026-09-11 实测栽在这里——修完 seed 与
# voice_clone_prompt 缓存后跑增量重跑，27 段被静默复用为修复前的随机采样产物，
# 只有因注入表变动而 speakable 变化的 7 段重跑，产出一期「新旧混血」音频，
# 而 manifest 已经是新的，看起来一切正常。
#
# 这是 S1「判据测错了对象」在复用维度上的翻版：判据测的是「配置有没有变」，
# 实际需要的是「合成逻辑有没有变」。配置比对覆盖不了代码。
#
# **2026-09-13 拍板改了它的作用方式（不再是「bump 就全量重做」）：**
# 版本号逐段记进 `Take.synth_logic`，陈旧段**不拦复用**，但每段都会被标出来、
# 运行结尾汇总报账（`--redo` 可以只重做你听出来的那几段，`--force` 才全量）。
# 为什么不再自动全量重做：那会直接废掉 WORKFLOW 03.5 的「单段增量重跑」纪律
# （`rm seg-NN.wav` 当时会把全 49 段一起重做），而且自动花掉的钱不归人管。
# 防护从**强制**降为**可见**：谁要拿混血音频交片，manifest 里一行段级记录就是证据。
#
# 版本历史：
#   1 —— Qwen3 CUDA 通道初始（每句重新提取说话人嵌入、无种子控制）
#   2 —— 加 torch.manual_seed + voice_clone_prompt 预计算缓存（2026-09-11）
#   3 —— 首次真正接入复用判据（2026-09-13）：2 只是写进 manifest 从没被读过
#   4 —— 种子口径定案（2026-09-13）：首次 attempt 用全局基准（同段各句一个种子，
#        无段内音色断层）、重试换派生种子（否则重试无意义）；Take 增
#        `seeds_used`（实际用掉的）与 `seed_base`（当时的基准），后者用于基准漂移报账
#   5 —— 段级种子闭环（2026-09-13）：拆句段里某句靠换种子才过质检时，整段**回基准
#        种子**重排一次（不回退、不换采样；过不了就按盲区豁免交人耳）。4 只保证
#        「没钉种子时首次 attempt 同种子」，管不住重试——三期实测段13/22/40 就是
#        「一句 3308/4208/6008 + 邻居 7」的混合采样
#   6 —— 顺听纠错与期级 overlay 接管（2026-09-19，PR2 / r17）：引入 corrections overlay
#        （段级/全局拼音注入与钉种子）接管合成链、speakable 段级比对与 Take 审计；
#        bump 版本以杜绝新老混血与静默复用旧产物。
#   7 —— 句间声学一致性根治（2026-11-20）：固定同语种中文黄金锚点 ICL + 钉死 ref_audio
#        原始 x-vector（端云对齐）、MAX_SYNTH_CHARS 30→90 整句合成、主/子解码采样解耦
#        （0.70/25/p0.90 + 子解码 0.60/25）、修复本地 MLX 透传 lang_code="zh" 静默退化 bug。
#   8 —— 句首尾死静音帧 RMS 精准裁切与停顿重标（2026-11-23）：`_trim_silence` 由单采样
#        -60 dBFS 升级为 25ms 帧 RMS > -45 dBFS + 30ms 气口，根治 ICL 首尾 0.7–0.9s
#        近静音漏裁造成的 1.55–1.83s 冷场；`SENT_GAP` 0.18→0.46s、`para_gap` 0.40→0.72s
#        （总听感 0.52s / 0.78s，精准对齐历史成片呼吸节奏）。
#   9 —— 黄金多锚点 ICL 情绪驱动 + S1 温和采样甜点（2026-12-06）：emotions 词表接入可选
#        `icl_anchor_audio`/`icl_anchor_text`（默认音色替换 ICL 声学前缀并钉死 ref_audio
#        原始 x-vector，命名音色不继承）；主/子解码采样升至 S1 甜点
#        （0.82/35/p0.93，子 0.65/28/p0.90）；Take 记录 `emotion_anchor` 实现段级精准增量复用。
#  10 —— 书名号/引号边界气口停顿（2026-12-09，D180）：`speakable_traced` 改用 `_mute_for_speech`，
#        中文包裹标点（《》「」『』“”〈〉【】）在两侧均有正文且不邻近既有标点时转成逗号 `，`，
#        不再删成空串导致歌名与引语和正文黏连；不含此类标点的纯中文段 speakable 不变，零额外重配。
SYNTH_LOGIC_VERSION = 10


def _voice_fingerprint(cfg: dict) -> dict:
    """增量重跑的音色指纹：决定旧 wav 能不能复用。

    manifest 顶层从第一天就存了 engine/model/ref_audio，却从没参与比对——
    换音色后忘带 `--force` 会静默复用旧 wav，出一期混两种音色的成片且零警告
    （2026-08-16 审计 2-6；当天恰好发生 seg7→seg6 换音色）。readings 影响
    合成文本，一并入指纹（换读音表现在自动重做受影响的段）；拼音注入表同理
    （2026-09-13 补：它是合成文本的另一个输入，进 manifest 的早期产物没有
    speakable 字段时只靠指纹能兜住）。
    此外还含 `synth_logic`：**配置指纹拦不住引擎代码变化**，2026-09-11 因此
    产出过一期「新旧混血」音频（见 SYNTH_LOGIC_VERSION 注释）。
    顶层这个值是「最后一次写入这份 manifest 的代码版本」——**一期里新老混着时
    看它没用**，混血看每段自己的 `Take.synth_logic`（run() 结尾会汇总报账）。
    """
    return {
        "engine": cfg["engine"],
        "model": cfg["model"],
        "ref_audio": cfg["ref_audio"],
        "icl_anchor_audio": cfg.get("icl_anchor_audio"),
        "readings": hashlib.sha256(json.dumps(
            cfg.get("readings", {}), sort_keys=True, ensure_ascii=False
        ).encode("utf-8")).hexdigest()[:16],
        # 拼音注入表同样是合成文本的输入之一，与 readings 平等。sort_keys 对
        # 「只调插入序」不敏感——那是正常的：注入按词长降序处理，序变化由
        # speakable 的段级比对兜住（与 readings 同一套分工）。
        "injections": hashlib.sha256(json.dumps(
            g2p.load_injections(cfg), sort_keys=True, ensure_ascii=False
        ).encode("utf-8")).hexdigest()[:16],
        # 引擎代码行为版本（见 SYNTH_LOGIC_VERSION 的注释）
        "synth_logic": SYNTH_LOGIC_VERSION,
    }


def _reusable(
    old: dict,
    segs: list[Segment],
    out_dir: Path,
    cfg: dict,
    overlay: dict | None = None,
    only_indices: set[int] | None = None,
) -> dict[int, Take]:
    """从旧 manifest 里挑可复用的段：文本没变 + 钉种子没变 + 音色没变 + 合成文本没变 + wav 在盘。

    读音表的比对是**段级**的：readings 影响的是每段实际喂给模型的文本，
    改一个词只该重做「念出来不一样」的段（WORKFLOW 承诺的「自动重做受影响
    的段」）。此前按全表指纹一刀切，改一个词九段全废（2026-09-02 须贺期
    实录：修段 2/8/9 的读音，指纹一变所有段都不能复用）。段级比对还顺带
    覆盖全表指纹漏检的**键序变化**——指纹 sort_keys 对顺序不敏感，而
    str.replace 按插入序生效，只调键序不改词条时旧行为会静默复用旧音频。

    **判据只管「不能复用」，不管「该不该花钱」**：引擎代码版本（`synth_logic`）
    陈旧不拦复用，由 `run()` 结尾报账 + 人工点名（`--redo`/`--force`）——见
    `SYNTH_LOGIC_VERSION` 的注释（2026-09-13 拍板）。
    """
    if only_indices is not None and not only_indices:
        return {}
    if overlay is None:
        overlay = cfg.get("overlay")
    fp = _voice_fingerprint(cfg)
    texts = {s.index: s.text for s in segs}
    by_index = {s.index: s for s in segs}
    next_by_index = {
        segs[i].index: (segs[i + 1] if i + 1 < len(segs) else None)
        for i in range(len(segs))
    }
    para_gap = round(_para_gap(), 3)
    engine_changed = [k for k in ("engine", "model") if old.get(k) != fp[k]]
    default_voice_changed = [k for k in ("ref_audio",) if old.get(k) != fp[k]]
    # v7 起若旧 manifest 已记录过 icl_anchor_audio 且换成了另一条锚点，视同默认音色配置变化；
    # v6 及更早 manifest 无此键（None），交由 synth_logic 报账而不强制废掉已验收旧期。
    if old.get("icl_anchor_audio") is not None and old.get("icl_anchor_audio") != fp["icl_anchor_audio"]:
        default_voice_changed.append("icl_anchor_audio")
    voice_changed = [*engine_changed, *default_voice_changed]
    all_voice_invalidated = bool(engine_changed) or (
        bool(default_voice_changed) and all(_norm_voice(s.voice) is None for s in segs)
    )
    if all_voice_invalidated:
        print(f"     音色配置变了（{'、'.join(voice_changed)}），旧配音全部重做")
    elif default_voice_changed:
        print(f"     默认音色配置变了（{'、'.join(default_voice_changed)}），未指定段级音色的旧配音重做")
    # 配置指纹拦不住引擎代码变化，那是 `Take.synth_logic` 逐段管的；但读音表/注入表
    # 变了就是文本输入变了，仍然是一道硬拦。
    readings_changed = old.get("readings") != fp["readings"]
    injections_changed = old.get("injections") != fp["injections"]
    inputs_changed = readings_changed or injections_changed
    done: dict[int, Take] = {}
    affected: list[int] = []
    seed_changed: list[int] = []
    seg_voice_changed: list[int] = []
    emo_changed: list[int] = []
    pause_changed: list[int] = []
    checked_rows: list[dict] = []
    for t in old.get("segments", []):
        if only_indices is not None and t.get("index") not in only_indices:
            continue
        checked_rows.append(t)
        take = Take(**{**t, "qc_skip": t.get("qc_skip")})
        if texts.get(take.index) != take.text:
            continue
        seg = by_index[take.index]
        if engine_changed:
            continue
        cur_voice = _norm_voice(seg.voice)
        if default_voice_changed and cur_voice is None:
            continue
        if _norm_voice(take.voice) != cur_voice or not _voice_ref_matches(take.voice_ref, cfg, cur_voice):
            seg_voice_changed.append(take.index)
            continue
        # 情绪 ICL 锚点段级复用判据（v9 起）：
        # - v9+ 产物：直接比对生效的 emotion_anchor（换段内 `情绪:` 或替换该情绪锚点文件/文本只重配受影响段）；
        # - v8 及更早产物：稿件未改 `情绪:` 时不强制废掉已验收旧期（交由 synth_logic 报账），
        #   仅当人主动修改了该段 `情绪:` 且新旧情绪对应不同有效锚点时自动重配。
        cur_emo = seg.emotion or DEFAULT_EMOTION
        old_emo = take.emotion or DEFAULT_EMOTION
        cur_emo_anc = _emotion_anchor_key_for_reuse(cfg, seg.emotion, cur_voice)
        if take.synth_logic is not None and take.synth_logic >= 9:
            if take.emotion_anchor != cur_emo_anc:
                emo_changed.append(take.index)
                continue
        elif old_emo != cur_emo:
            old_emo_anc = _emotion_anchor_key_for_reuse(cfg, old_emo, cur_voice)
            if cur_emo_anc != old_emo_anc:
                emo_changed.append(take.index)
                continue
        if not (out_dir / take.file).exists():
            continue
        if take.speakable is not None:
            # 比对必须按**产出方的引擎**重渲（cfg 在混引擎点名时是旧引擎指纹，
            # 见 run() 的 reuse_cfg）：各引擎拼音直注语法不同（SHI4JIE4 vs shìjiè），
            # 用默认引擎比会把含直注的段永远判失配 → 每次重跑都全量重配（红队 R2）
            if take.speakable != speakable(
                take.text, cfg.get("engine") or "qwen3_tts", overlay=overlay, label=take.label
            ):
                affected.append(take.index)
                continue
        elif inputs_changed:
            # 旧 manifest 没存 speakable：退回全表指纹比对，行为与从前一致
            continue
        # **钉种子变了必须重做**：那一段音频不可能是这个种子产的，而复用就变成了
        # 「配置里改了种子却什么也没发生」。旧 manifest 没记 seed_pins（None）时
        # 按「当时没钉」处理——现在也没钉就照样可复用，现在钉了才判重做。
        cur = _seed_pins(seg, cfg.get("segment_seeds"))
        old_pins = tuple(take.seed_pins) if take.seed_pins is not None else (None,) * len(cur)
        if cur != old_pins:
            seed_changed.append(take.index)
            continue
        # 停顿变更判定：新 manifest（带 pause_after）留在 done，由 run() 原地无损重垫尾静音；
        # 旧 manifest（无 pause_after）不知道原来补了多长尾静音：当本段需要非默认 para_gap 停顿
        # （包括稿件显式写了 `停顿:` 或多音色换人触发 `turn_gap != para_gap`）时不能静默复用，
        # 避免换人段永远停留在旧 0.72s；常规单音色旧期（target_pause == para_gap）照常 100% 复用。
        target_pause = resolve_tail_pause(seg, next_by_index.get(take.index))
        if take.pause_after is None and (
            seg.pause is not None or abs(target_pause - para_gap) > 1e-3
        ):
            pause_changed.append(take.index)
            continue
        done[take.index] = take
    if inputs_changed and not all_voice_invalidated and checked_rows:
        if affected:
            print(f"     读音表/注入表变了，重做受影响段：{'、'.join(map(str, sorted(affected)))}")
        elif any(t.get("speakable") is not None for t in checked_rows):
            print("     读音表/注入表变了，但各段合成文本不变，全部复用")
    if seed_changed:
        print(f"     钉种子变了，重做这些段：{'、'.join(map(str, sorted(seed_changed)))}")
    if seg_voice_changed:
        print(f"     段级音色变了，重做这些段：{'、'.join(map(str, sorted(seg_voice_changed)))}")
    if emo_changed:
        print(f"     情绪锚点变了，重做这些段：{'、'.join(map(str, sorted(emo_changed)))}")
    if pause_changed:
        print(f"     旧产物未记 pause_after 且需非默认停顿，重做这些段：{'、'.join(map(str, sorted(pause_changed)))}")
    return done


def _load_old_manifests_for_run(
    out_dir: Path,
    manifest_path: Path,
    shard: tuple[int, int] | None,
) -> tuple[dict | None, dict | None, str | None]:
    """读取本轮引擎守卫与增量复用所依据的旧清单（D181）。

    返回 `(primary_mf, backfill_mf, source_note)`：
    - 非分片模式（`shard is None`）：只读 `manifest_path`（即 `manifest.json`）。
    - 分片模式（`shard is not None`）：除本片 `manifest.shard-k-of-N.json` 外，还检查主清单
      `out_dir / "manifest.json"`：
      1. 只有分片清单 → 以分片清单为准（同轮分片断后续跑）；
      2. 只有主清单 → 回退读取主清单（从单卡或已合并多卡期切分片增量重配，绝不废掉未改段审听）；
      3. 两者并存：
         - 主清单严格更新（`main_mtime > shard_mtime`，如合并后跑过 `--apply-patch` 或单卡重跑，
           残留分片清单已过时）→ 仅采信主清单，忽略过时分片清单；
         - 分片清单更新（同轮分片中途断后续跑）→ 以分片清单为主，并把主清单作为 `backfill_mf`，
           仅在同引擎/模型前提下补齐**分片清单中尚未出现过的段号**（已在分片清单中的段绝不回退主清单）。
    """
    def _try_load(path: Path, label: str) -> tuple[dict | None, float | None]:
        if not path.exists():
            return None, None
        try:
            mtime = path.stat().st_mtime
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"WARN 旧 {label} 不可读，human_review 与复用记录可能丢失: {e}", file=sys.stderr)
            return None, None
        if not isinstance(data, dict):
            print(f"WARN 旧 {label} 顶层不是 JSON 对象，已忽略", file=sys.stderr)
            return None, None
        return data, mtime

    if shard is None:
        mf, _ = _try_load(manifest_path, manifest_path.name)
        return mf, None, None

    main_path = out_dir / "manifest.json"
    shard_mf, shard_mtime = _try_load(manifest_path, manifest_path.name)
    main_mf, main_mtime = _try_load(main_path, main_path.name)
    shard_lbl = f"{shard[0]}/{shard[1]}"

    if shard_mf is not None and main_mf is not None:
        assert shard_mtime is not None and main_mtime is not None
        if main_mtime > shard_mtime:
            return (
                main_mf,
                None,
                f"分片 {shard_lbl} 检测到主清单 {main_path.name} 比残留分片清单 {manifest_path.name} 更新，按主清单判定增量复用",
            )
        return (
            shard_mf,
            main_mf,
            f"分片 {shard_lbl} 沿用进行中的 {manifest_path.name}（未写入段回退复用主清单 {main_path.name}）",
        )
    if shard_mf is not None:
        return shard_mf, None, None
    if main_mf is not None:
        return (
            main_mf,
            None,
            f"分片 {shard_lbl} 复用主清单 {main_path.name} 判定增量重配（未改动段跳过）",
        )
    return None, None, None


def _cfg_with_overlay(cfg: dict, overlay: dict) -> dict:
    """把期级纠错 overlay（钉种子、拼音注入）并进配置。run() 与 rerun_labels() 共用一份。"""
    if overlay.get("segment_seeds"):
        cfg = {
            **cfg,
            "segment_seeds": {**cfg.get("segment_seeds", {}), **overlay["segment_seeds"]},
        }
    # 只把整期级("*")的期级注入并入全局 pinyin_injections；具体段号（如 "83"）必须交由
    # speakable_traced(..., overlay=overlay, label=label) 按段分派，不能污染其他段。
    global_ov_inj = (overlay.get("injections") or {}).get("*")
    if global_ov_inj:
        all_inj = dict(cfg.get("pinyin_injections") or g2p.load_injections(cfg))
        all_inj.update(global_ov_inj)
        cfg = {**cfg, "pinyin_injections": all_inj}
    return {**cfg, "overlay": overlay}


def rerun_labels(episode: Path, cfg_path: Path | None = None) -> list[str] | None:
    """普通重跑 `tts`（不带 --force/--redo）会重配哪些**已配过**的段。纯读，零写入。

    D72（2026-10-10 伪恋期）：全局读音表改了之后，「哪些段要重配」只记在桌面端组件内存里，
    切走即丢、重配入口随之消失。这里从盘上算：判据就是 run() 自己的 `_reusable`
    （speakable 段级比对 + 钉种子 + 文本 + wav 在盘），不另写一份会漂移的判断。

    只报 manifest 里已有 take 的段：配音进行中还没轮到的段是「未配」，不是「待重配」。
    返回 None = 判不了（无 manifest / 清单不可读 / 本期引擎与当前配置不是同一个，
    例如云端配的期拿本地配置比）——拿不到可证伪信息就不定罪（判据 4）。
    """
    from . import corrections

    if cfg_path is None:
        cfg_path = _active_config_path()
    mf_path = episode / "03-audio" / "manifest.json"
    try:
        old = json.loads(mf_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    base_cfg = load_config(cfg_path)
    if (old.get("engine"), old.get("model")) != (base_cfg["engine"], base_cfg["model"]):
        return None
    with _use_voice_cfg(base_cfg):
        segs = parse_script(episode / "02-script.md")
        cfg = _cfg_with_overlay(base_cfg, corrections.load_overlay(episode, include_pending=False))
        with contextlib.redirect_stdout(io.StringIO()):   # _reusable 的进度行是给终端看的
            done = _reusable(old, segs, episode / "03-audio", cfg)
        had_take = {int(t["index"]) for t in old.get("segments", []) if "index" in t}
        out: list[str] = []
        for idx, s in enumerate(segs):
            if s.index not in had_take:
                continue
            if s.index not in done:
                out.append(str(s.label))
                continue
            t = done[s.index]
            next_s = segs[idx + 1] if idx + 1 < len(segs) else None
            target_pause = resolve_tail_pause(s, next_s)
            if t.pause_after is not None and abs(t.pause_after - target_pause) > 1e-3:
                out.append(str(s.label))
        return out


def _stale_downstream(episode: Path, audio: list[dict]) -> list[str]:
    """级联校验（2026-08-18 复盘①）：本次重跑改了段时长后，下游 04-clips*.json
    里哪些段级时长已经不对齐。

    局部重跑只重写 manifest，`04-clips.json` / `04-clips.approved.json` 存的还是
    旧时长——approve 与 render 的闸当然会拦，但那是几小时后要渲染时才发现，
    排查还得倒推「哪一步改了什么」。脏数据在产生的这一刻就指出来。
    返回告警行列表，空 = 下游干净或还不存在（还没排片，正常）。
    """
    out: list[str] = []
    for name in ("04-clips.json", "04-clips.approved.json"):
        p = episode / name
        if not p.exists():
            continue
        segs = json.loads(p.read_text(encoding="utf-8"))["segments"]
        violations = verify_alignment(segs, audio)
        if violations:
            out.append(f"{name} 与新配音不对齐（{len(violations)} 段）："
                       + "；".join(violations[:3])
                       + ("…" if len(violations) > 3 else ""))
    return out


# 03.5 打点的允许维度复用 eval 的五键约束（架构设计 2.3）。
# 抄一份到这里必然分叉——评审口径只该有一个真源。
_REVIEW_ALIASES = {"voice": "voice_stability"}


def parse_review_arg(raw: str) -> dict[str, int]:
    """解析 --review 参数（纯函数）：`voice=4,prosody=3` → {"voice_stability": 4, ...}。

    越界/未知键/格式错**当场报错**（E10）：打点是人工评审的唯一入口，
    写错维度名还继续跑，会得到一份「看起来打过点」的空 manifest。
    """
    from .eval import ALLOWED_HUMAN_REVIEW_KEYS

    out: dict[str, int] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            raise SystemExit(
                f"FAIL --review 项 '{item}' 缺 '='（格式：voice_stability=4,prosody=3,misread=4）"
            )
        k, v = item.split("=", 1)
        key = _REVIEW_ALIASES.get(k.strip(), k.strip())
        if key not in ALLOWED_HUMAN_REVIEW_KEYS:
            raise SystemExit(
                f"FAIL 未知评审维度 '{k.strip()}'。允许：{sorted(ALLOWED_HUMAN_REVIEW_KEYS)}"
                f"（另有别名：{sorted(_REVIEW_ALIASES)}）"
            )
        try:
            score = int(v.strip())
        except ValueError:
            raise SystemExit(f"FAIL 评审分 '{v.strip()}' 不是整数")
        if not 1 <= score <= 5:
            raise SystemExit(f"FAIL 评审分 {score} 越界（合法范围 1-5）")
        out[key] = score
    if not out:
        raise SystemExit("FAIL --review 没解析出任何维度")
    return out


def write_review(episode: Path, review: dict[str, int]) -> Path:
    """把 03.5 打点写进已有 manifest 的 human_review 槽位。

    独立于合成：打点发生在听完音频之后，不该触发重合成。
    **合并而不是覆盖**——一次只打 03.5 的三项、下次再补 05 的两项是正常流程。
    """
    manifest_path = episode / "03-audio" / "manifest.json"
    if not manifest_path.exists():
        raise SystemExit(f"FAIL 找不到 {manifest_path}，先跑配音再打点")
    mf = json.loads(manifest_path.read_text(encoding="utf-8"))
    merged = dict(mf.get("human_review") or {})
    merged.update(review)
    mf["human_review"] = merged
    paths.atomic_write(manifest_path, json.dumps(mf, ensure_ascii=False, indent=2))
    print(f"[OK] 打点已写入 {manifest_path}")
    for k, v in sorted(review.items()):
        print(f"     {k} = {v}")
    return manifest_path


def _seed_drifted(take: Take, cfg: dict) -> bool:
    """这段音频是用**当时的全局基准**产的，而当前配置的基准已经不同。

    只回答「标注」这个问题，不回答「要不要重做」（判据不替人花钱，2026-09-13 拍板）。
    钉了种子的段由 `_reusable` 的硬判据管（钉值变了直接重做），产出与基准无关，跳过。

    旧 manifest 没记 `seed_base`（None）时返回 False——**不知道就不报**：
    拿 None 当真值会把所有旧段刷成漂移，报账就没人看了（没人看的告警等于没有）。
    """
    if take.seed_base is None:
        return False
    if (cfg.get("segment_seeds") or {}).get(str(take.label)) is not None:
        return False
    return take.seed_base != cfg.get("seed_offset", 0)


def _report_seed_drift(takes: list[Take], cfg: dict) -> int:
    """基准漂移报账：全局 seed_offset 变了、旧音频还在用旧基准（本次未重做）。

    与 `_report_stale` 同源（陈旧不拦复用、不替人花钱），也同属地报出「名单 + 怎么点名」。
    两笔账分开报是因为病因不同：一个是引擎代码变了，一个是种子基准变了——
    前者该去看代码改了啥，后者该决定到底要不要换基准。
    """
    drifted = [t for t in takes if _seed_drifted(t, cfg)]
    if not drifted:
        return 0
    names = "、".join(t.label for t in drifted)
    # 基准可能改过多次，漂移段身上的值不一定唯一，报全（不能只拿第一段的值代表全部）
    bases = "/".join(str(b) for b in sorted({t.seed_base for t in drifted}))
    print(f"WARN {len(drifted)}/{len(takes)} 段是 seed_offset={bases} 时的产物，"
          f"当前基准是 {cfg.get('seed_offset', 0)}，本次未重做：{names}\n"
          f"     带着旧基准的段与新段音色不会完全一致（同一个人、不同采样）。"
          f"要重做就点名：`--redo {names}`（只做这些）/ `--redo stale`；全量用 `--force`。",
          file=sys.stderr)
    return len(drifted)


def _report_stale(takes: list[Take], has_overlay: bool = False) -> int:
    """混血报账：把「旧合成逻辑产物」逐段列出来，返回陈旧段数。

    陈旧段不拦复用、也不替人花钱重做（2026-09-13 拍板），所以**这次报账就是
    整套设计的可见性本体**：2026-09-11 事故的现场日志是一堆毫无区别的
    「skip 段落 N（已有 x.xs）」。抽成函数是为了它能被 capsys 直接测。
    """
    stale = [t for t in takes if t.synth_logic != SYNTH_LOGIC_VERSION]
    if not stale:
        return 0
    names = "、".join(t.label for t in stale)
    overlay_note = "     （注：本期存在 overlay 纠错段，其音频由 v6 之后的代码产出）\n" if has_overlay else ""
    print(f"WARN {len(stale)}/{len(takes)} 段是旧合成逻辑的产物（段级 synth_logic != "
          f"{SYNTH_LOGIC_VERSION}，无记录的也算），本次未重做：{names}\n"
          f"{overlay_note}"
          f"     要重做就点名：`--redo {names}`（只做这些）/ `--redo stale`；全量用 `--force`。\n"
          f"     每段自己的版本在 manifest 的段级字段里（不是顶层那一份），"
          f"交片前请看这一项——旧逻辑产物与当前代码的效果不一致是可能的。",
          file=sys.stderr)
    return len(stale)


def _apply_redo(done: dict[int, Take], segs: list[Segment], spec: list[str],
                cfg: dict | None = None) -> list[Segment]:
    """`--redo` 的语义：点名段必须重做，其余段**原样保留**（即使判据说它陈旧）。

    这是「重跑只做人类点名的段落」的唯一通道（2026-09-13 拍板）：判据负责管
    「不能复用」，花钱重做由人点名。`stale` 是关键字，展开成**会被复用且版本陈旧**
    的段（= run() 结尾会报账的那一批：旧合成逻辑产物，或种子基准漂移），
    所以 `--redo stale` 就等于「把陈旧的都重做」，但仍精确到段、不牵连别的。

    未知标签直接报错：打错一个段号会变成「静默漏做」，比多打一个字贵得多。
    """
    labels = {s.label for s in segs}
    want: set[str] = set()
    # 报错时列可用段号：按数字排（1、2、…、10），不按字典序（1、10、2）
    avail = "、".join(sorted(labels, key=lambda s: [int(p) if p.isdigit() else 0
                                                   for p in s.split(".")]))
    for tok in spec:
        if tok == "stale":
            want |= {s.label for s in segs
                     if s.index in done and (
                         done[s.index].synth_logic != SYNTH_LOGIC_VERSION
                         or (cfg is not None and _seed_drifted(done[s.index], cfg)))}
        elif tok in labels:
            want.add(tok)
        else:
            raise SystemExit(f"FAIL --redo 里的 {tok!r} 不是本期的段落标签。"
                             f"可用：{avail}（或 stale = 所有陈旧段）")
    if not want:
        raise SystemExit("FAIL --redo 没点名任何段（stale 展开为空 = 没有陈旧段）")
    targets = [s for s in segs if s.label in want]
    for s in targets:
        done.pop(s.index, None)          # 点名 = 无视已有产物
    return targets


SYNTH_LOCK = ".tts.lock"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True              # 进程在、属于别的用户：同样算活着
    return True


_SHARD_LOCK_RE = re.compile(r"^\.tts\.shard-([1-9]\d*)-of-([1-9]\d*)\.lock$")


def _check_conflicting_synth_locks(out_dir: Path, lock_name: str) -> None:
    """检查配音主锁 `.tts.lock` 与分片锁 `.tts.shard-k-of-N.lock` 的交叉互斥（P0-6）。

    互斥矩阵：
    - 拿主锁（全量 run / merge-shards）时，拒绝任何存活 PID 的分片锁；
    - 拿分片锁（k/N）时，拒绝存活 PID 的主锁，并拒绝存活 PID 的异 N 分片锁（M != N）；
    - 同 N 不同 k 的分片锁允许并发（各自只写本片 seg-XX.wav 与 manifest.shard-k-of-N.json）。
    """
    m_cur = _SHARD_LOCK_RE.fullmatch(lock_name)
    cur_total = int(m_cur.group(2)) if m_cur else None

    if cur_total is None:
        # 拿主锁：扫描全部存活分片锁
        for p in sorted(out_dir.iterdir()):
            if p.name == lock_name or not _SHARD_LOCK_RE.fullmatch(p.name) or not p.is_file():
                continue
            try:
                raw = p.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if raw.isdigit() and _pid_alive(int(raw)):
                raise SystemExit(
                    f"FAIL 本期正有分片配音进程在跑（pid {raw}，{p.name}）。"
                    "等全部分片结束再执行全量配音或合并，避免读写竞态破坏音频与 manifest"
                )
        return

    # 拿分片锁 k/N：先检主锁，再检异 N 分片锁
    main_lock = out_dir / SYNTH_LOCK
    if main_lock.is_file():
        try:
            raw = main_lock.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            raw = ""
        if raw.isdigit() and _pid_alive(int(raw)):
            raise SystemExit(
                f"FAIL 本期正有主配音/合并进程在跑（pid {raw}，{SYNTH_LOCK}）。"
                "等它结束再启动分片配音，避免互相覆盖音频与 manifest"
            )
    for p in sorted(out_dir.iterdir()):
        if p.name == lock_name or not p.is_file():
            continue
        m_other = _SHARD_LOCK_RE.fullmatch(p.name)
        if not m_other or int(m_other.group(2)) == cur_total:
            continue
        try:
            raw = p.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if raw.isdigit() and _pid_alive(int(raw)):
            raise SystemExit(
                f"FAIL 本期正有不同拆法的分片配音进程在跑（pid {raw}，{p.name}，"
                f"当前拆法总片数 N={cur_total}）。不同拆法的段归属重叠，禁止并发运行"
            )


@contextmanager
def _synth_lock(out_dir: Path, lock_name: str = SYNTH_LOCK):
    """同一期同时只许一个 tts 在合成（2026-10-13《束胸力学》实测补；D178 补交叉互斥）。

    此前只有 `--apply-patch` 拿锁（`.apply_patch.lock`），普通 `tts` / `--redo` 不拿：面板的 apply-patch
    与 AVA 在 bash 里跑的 `--redo` 两度同时配同一期，两个进程交替整份重写同一份 manifest、同一批 wav。
    这把锁与 `.apply_patch.lock` 分开：后者还管「应用期间不许录新纠错」，普通重配时人照样可以边听边标；
    apply-patch 外层持纠错锁、内层递归的 run 持这把，两把不嵌套同一文件。

    锁里写持锁 pid。pid 已不在（AVA 的作业被停时整组 SIGKILL，锁来不及删）就接管并说一句——
    判据与 `corrections clear-stale-lock` 相同；pid 还活着就拒。
    D178 交叉互斥：拿锁前后各做一次冲突锁复检（双检消除 TOCTOU 竞态窗口），若复检命中冲突锁则立即释放自锁退出。
    """
    _check_conflicting_synth_locks(out_dir, lock_name)
    lock = out_dir / lock_name
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            break
        except FileExistsError:
            raw = lock.read_text(encoding="utf-8", errors="replace").strip()
            if raw.isdigit() and _pid_alive(int(raw)):
                raise SystemExit(
                    f"FAIL 本期已有一个配音进程在跑（pid {raw}，{lock.name}）。等它结束再重配——"
                    f"进度看 03.5 预览栏；两个进程同时配同一期会互相覆盖 manifest 与音频")
            print(f"WARN 接管残留的配音锁（持锁进程 {raw or '?'} 已不在，多半是被强停的作业）",
                  file=sys.stderr)
            lock.unlink(missing_ok=True)
    else:
        raise SystemExit(f"FAIL 拿不到配音锁 {lock}（反复被占），稍后再试")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    try:
        # 持锁后二次复检：阻断主锁与分片锁（或异 N 分片锁）同时抢锁的 TOCTOU 窗口
        _check_conflicting_synth_locks(out_dir, lock_name)
        yield
    finally:
        try:
            if lock.read_text(encoding="utf-8").strip() == str(os.getpid()):
                lock.unlink()
        except OSError:
            pass


PROGRESS_FILE = ".tts_progress.json"


class _Progress:
    """`03-audio/.tts_progress.json`：这一轮配音合成到哪了（D87）。

    重配有三个入口——顺听面板按钮、AVA 在 bash 里跑 `--redo`、终端——面板只能从盘上读状态。
    每次状态变化整份原子重写（文件很小）。SIGKILL/断电会让 state 停在 running，
    由读取方用 pid 判成「中断」（同 `.apply_patch.lock` 的口径）。
    """

    def __init__(self, path: Path, queue: list[str]):
        self.path = path
        self.data: dict = {
            "v": 1, "pid": os.getpid(), "started_at": _now_iso(), "state": "running",
            "queue": queue, "done": {}, "current": None, "note": None,
            "finished_at": None, "error": None,
        }
        self._write()

    def _write(self) -> None:
        paths.atomic_write(self.path, json.dumps(self.data, ensure_ascii=False, indent=2))

    def begin(self, label: str) -> None:
        self.data.update(current=label, note=None)
        self._write()

    def note(self, msg: str) -> None:
        self.data["note"] = msg
        self._write()

    def finish(self, label: str) -> None:
        self.data["done"][label] = _now_iso()
        self.data.update(current=None, note=None)
        self._write()

    def end(self, error: BaseException | None = None) -> None:
        self.data["finished_at"] = _now_iso()
        if error is None:
            self.data["state"] = "ok"
        else:
            self.data["state"] = "failed"
            text = str(error) if not isinstance(error, KeyboardInterrupt) else "被中断（Ctrl-C / SIGINT）"
            self.data["error"] = (text or type(error).__name__)[:300]
        self._write()


#: 正在跑的那一轮（`_render_one` 的「第 k 次不过」经 `_progress_note` 写进去）；非 run 调用时为 None
_ACTIVE_PROGRESS: _Progress | None = None


def _progress_note(msg: str) -> None:
    if _ACTIVE_PROGRESS is not None:
        _ACTIVE_PROGRESS.note(msg)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


# ---------- 多卡分片（D178：--shard k/N + merge-shards） ----------

_SHARD_SPEC_RE = re.compile(r"^([1-9]\d*)/([1-9]\d*)$")
SHARD_MANIFEST_RE = re.compile(r"^manifest\.shard-([1-9]\d*)-of-([1-9]\d*)\.json$")
_MERGE_FP_KEYS: tuple[str, ...] = (
    "engine",
    "model",
    "ref_audio",
    "icl_anchor_audio",
    "readings",
    "injections",
    "synth_logic",
)


def parse_shard_spec(raw: str) -> tuple[int, int]:
    """解析 1-based 分片规格 `k/N`（纯函数）：要求 `1 <= k <= N`，非法输入抛 ValueError。"""
    s = str(raw or "").strip()
    m = _SHARD_SPEC_RE.fullmatch(s)
    if not m:
        raise ValueError(f"非法分片规格 {raw!r}（须为 1-based 的 k/N，例如 1/3，且 k、N 为正整数）")
    k, n = int(m.group(1)), int(m.group(2))
    if k > n:
        raise ValueError(f"非法分片规格 {raw!r}：分片序号 {k} 大于总片数 {n}（须满足 1 <= k <= N）")
    return k, n


def shard_manifest_name(shard_index: int, shard_total: int) -> str:
    """分片独立清单文件名（纯函数）：`manifest.shard-k-of-N.json`，绝不与主 `manifest.json` 冲突。"""
    if (
        not isinstance(shard_index, int)
        or not isinstance(shard_total, int)
        or isinstance(shard_index, bool)
        or isinstance(shard_total, bool)
        or shard_index < 1
        or shard_total < 1
        or shard_index > shard_total
    ):
        raise ValueError(f"非法分片参数 ({shard_index}, {shard_total})，须满足 1 <= k <= N")
    return f"manifest.shard-{shard_index}-of-{shard_total}.json"


def shard_segments(segs: list[Segment] | tuple[Segment, ...], shard_index: int, shard_total: int) -> list[Segment]:
    """将全量段落按均衡连续块切出第 `shard_index/shard_total` 片（纯函数）。

    保持每段原始 `index` / `label` / `text` / `pause` / `voice` 完整不变：
    - `N=1` 返回全量段落；
    - `N > len(segs)` 时前 `len(segs)` 片各 1 段、后续片返回空列表；
    - `1..N` 顺次拼接严格等于原 `segs`，无缺失、无重复。
    """
    shard_manifest_name(shard_index, shard_total)  # 复用边界校验
    base, rem = divmod(len(segs), shard_total)
    start = (shard_index - 1) * base + min(shard_index - 1, rem)
    size = base + (1 if shard_index <= rem else 0)
    return list(segs[start : start + size])


#: 分片合并实测 WAV 时长与清单 duration 的允许容差（秒）：覆盖 3 位小数取整与 PCM 帧界差，拦截截断/错配音频（S1/N1）
SHARD_WAV_DURATION_TOL_S = 0.15


def _validate_merged_segment_row(row: object, seg: Segment, shard_label: str) -> None:
    """校验单条分片段落元数据完整性（纯函数），缺字段、非有限数（NaN/Inf）或失配即抛 ValueError。"""
    if not isinstance(row, dict):
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 元数据不是对象")
    if str(row.get("label")) != str(seg.label):
        raise ValueError(
            f"分片 {shard_label} index={seg.index} 标签不匹配（清单 {row.get('label')!r} vs 稿件 {seg.label!r}）"
        )
    if row.get("text") != seg.text:
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 文本与当前 02-script.md 不一致")
    expected_file = f"seg-{seg.index:02d}.wav"
    if row.get("file") != expected_file:
        raise ValueError(
            f"分片 {shard_label} 段落 {seg.label} 音频文件名异常（清单 {row.get('file')!r} vs 期望 {expected_file!r}）"
        )
    dur = row.get("duration")
    if isinstance(dur, bool) or not isinstance(dur, (int, float)) or not math.isfinite(float(dur)) or float(dur) <= 0:
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 缺少有效 duration（{dur!r}）")
    cer_val = row.get("cer")
    if (
        isinstance(cer_val, bool)
        or not isinstance(cer_val, (int, float))
        or not math.isfinite(float(cer_val))
        or float(cer_val) < 0
    ):
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 缺少有效 cer（{cer_val!r}）")
    attempts = row.get("attempts")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 1:
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 缺少有效 attempts（{attempts!r}）")
    sents = row.get("sentences")
    if not isinstance(sents, list) or not sents:
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 缺少非空 sentences 句级元数据")
    for s_idx, s_item in enumerate(sents, 1):
        if not isinstance(s_item, dict):
            raise ValueError(f"分片 {shard_label} 段落 {seg.label} 第 {s_idx} 句元数据不是对象")
        s_txt = s_item.get("text")
        s_start = s_item.get("start")
        s_dur = s_item.get("duration")
        if not isinstance(s_txt, str) or not s_txt:
            raise ValueError(f"分片 {shard_label} 段落 {seg.label} 第 {s_idx} 句缺少文本")
        if (
            isinstance(s_start, bool)
            or not isinstance(s_start, (int, float))
            or not math.isfinite(float(s_start))
            or float(s_start) < 0
        ):
            raise ValueError(f"分片 {shard_label} 段落 {seg.label} 第 {s_idx} 句 start 非法（{s_start!r}）")
        if (
            isinstance(s_dur, bool)
            or not isinstance(s_dur, (int, float))
            or not math.isfinite(float(s_dur))
            or float(s_dur) <= 0
        ):
            raise ValueError(f"分片 {shard_label} 段落 {seg.label} 第 {s_idx} 句 duration 非法（{s_dur!r}）")
    seeds_used = row.get("seeds_used")
    if (
        not isinstance(seeds_used, list)
        or not seeds_used
        or any(isinstance(x, bool) or not isinstance(x, int) for x in seeds_used)
    ):
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 缺少有效 seeds_used（{seeds_used!r}）")
    sl = row.get("synth_logic")
    if isinstance(sl, bool) or not isinstance(sl, int):
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 缺少有效 synth_logic（{sl!r}）")
    if "seed_base" in row and row["seed_base"] is not None:
        sb = row["seed_base"]
        if isinstance(sb, bool) or not isinstance(sb, int):
            raise ValueError(f"分片 {shard_label} 段落 {seg.label} 的 seed_base 非法（{sb!r}）")


def merge_shard_manifests(
    shard_docs: list[tuple[int, int, dict]] | tuple[tuple[int, int, dict], ...],
    segs: list[Segment] | tuple[Segment, ...],
    *,
    expected_vo_hash: str,
    existing_files: dict[str, int],
    existing_wav_durations: dict[str, float] | None = None,
    existing_review: dict | None = None,
    expected_total_shards: int | None = None,
) -> dict:
    """确定性无损合并全部分片清单（纯函数）。

    严守以下校验（任一项不过即抛 ValueError，绝不产出残缺 manifest）：
    1. 分片覆盖完整 `1..N`、总数一致、无重复分片号；
    2. 全部分片 `script_vo_hash` 与当前稿件一致，7 项音色/配置/逻辑指纹与 `seed_base` 完全一致（零混血）；
    3. 全部分片段落无重复冲突、无越界段号、完整覆盖 `segs` 无缺失；
    4. 每段元数据完整且对应 `seg-XX.wav` 真实存在、非空，且当提供 `existing_wav_durations` 时实测
       WAV 时长与清单 `duration` 偏差 ≤ `SHARD_WAV_DURATION_TOL_S`（0.15s，S1/N1）。
    """
    if not shard_docs:
        raise ValueError("未找到任何分片清单 manifest.shard-*-of-*.json")

    totals: set[int] = set()
    for k, n, _doc in shard_docs:
        shard_manifest_name(k, n)
        totals.add(n)
    if len(totals) != 1:
        raise ValueError(
            f"检测到多种分片总数（{sorted(totals)}），目录中混有不同拆法残留分片；请清理旧分片清单或指定 --shards N 后重试"
        )
    total = next(iter(totals))
    if expected_total_shards is not None and total != expected_total_shards:
        raise ValueError(f"期望合并 {expected_total_shards} 份分片，实际目录中为 {total} 份分片")

    by_shard: dict[int, dict] = {}
    for k, n, doc in shard_docs:
        if k in by_shard:
            raise ValueError(f"分片编号重复：{k}/{n}")
        if not isinstance(doc, dict):
            raise ValueError(f"分片 {k}/{n} 清单顶层不是 JSON 对象")
        by_shard[k] = doc

    missing_shards = [k for k in range(1, total + 1) if k not in by_shard]
    if missing_shards:
        miss_str = "、".join(f"{k}/{total}" for k in missing_shards)
        raise ValueError(f"缺少分片：{miss_str}（共需 {total} 份），拒绝产出残缺 manifest.json")

    seg_by_index = {s.index: s for s in segs}
    base_doc = by_shard[1]
    base_fp: dict = {}
    for fp_k in _MERGE_FP_KEYS:
        if fp_k != "icl_anchor_audio" and base_doc.get(fp_k) is None:
            raise ValueError(f"分片 1/{total} 缺少必要指纹字段 {fp_k}")
        base_fp[fp_k] = base_doc.get(fp_k)

    merged_by_index: dict[int, dict] = {}
    seen_from: dict[int, int] = {}
    seed_bases: set[int] = set()
    rows_without_seed_base = 0

    for k in range(1, total + 1):
        doc = by_shard[k]
        s_lbl = f"{k}/{total}"
        if doc.get("script_vo_hash") != expected_vo_hash:
            raise ValueError(
                f"分片 {s_lbl} 的稿件指纹 script_vo_hash 漂移"
                f"（分片 {doc.get('script_vo_hash')!r} vs 当前稿件 {expected_vo_hash!r}），拒绝合并"
            )
        if doc.get("_mixed_engine"):
            raise ValueError(f"分片 {s_lbl} 包含混引擎标记 _mixed_engine，拒绝合并")
        for fp_k in _MERGE_FP_KEYS:
            if doc.get(fp_k) != base_fp[fp_k]:
                raise ValueError(
                    f"分片 {s_lbl} 与 1/{total} 指纹不一致"
                    f"（{fp_k}: {doc.get(fp_k)!r} vs {base_fp[fp_k]!r}），拒绝混血合并"
                )
        shard_meta = doc.get("shard")
        if shard_meta is not None:
            if not isinstance(shard_meta, dict):
                raise ValueError(f"分片 {s_lbl} 的 shard 元数据非法")
            if shard_meta.get("index") != k or shard_meta.get("total") != total:
                raise ValueError(
                    f"分片 {s_lbl} 内部 shard 声明不符（{shard_meta.get('index')}/{shard_meta.get('total')}）"
                )
            exp_n = shard_meta.get("expected_total_segments")
            if exp_n is not None and exp_n != len(segs):
                raise ValueError(
                    f"分片 {s_lbl} 记录的总段数（{exp_n}）与当前稿件段数（{len(segs)}）不一致"
                )

        rows = doc.get("segments")
        if not isinstance(rows, list):
            raise ValueError(f"分片 {s_lbl} 缺少 segments 列表")
        expected_shard_indices = {s.index for s in shard_segments(segs, k, total)}
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError(f"分片 {s_lbl} 存在非对象段落记录")
            raw_idx = row.get("index")
            if isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
                raise ValueError(f"分片 {s_lbl} 存在非法段号 index={raw_idx!r}")
            if raw_idx in seen_from:
                raise ValueError(
                    f"段号重复冲突：index={raw_idx} 同时出现在分片 {seen_from[raw_idx]}/{total} 与 {s_lbl}"
                )
            if raw_idx not in seg_by_index or raw_idx not in expected_shard_indices:
                raise ValueError(f"分片 {s_lbl} 包含不属于本片的段号 index={raw_idx}")
            seg = seg_by_index[raw_idx]
            _validate_merged_segment_row(row, seg, s_lbl)
            fname = f"seg-{seg.index:02d}.wav"
            fsize = existing_files.get(fname)
            if fsize is None or fsize <= 0:
                raise ValueError(f"分片 {s_lbl} 段落 {seg.label} 缺少有效音频文件 {fname}")
            if existing_wav_durations is not None:
                wav_dur = existing_wav_durations.get(fname)
                if wav_dur is None or not math.isfinite(wav_dur) or wav_dur <= 0:
                    raise ValueError(f"分片 {s_lbl} 段落 {seg.label} 音频文件 {fname} 实测时长无效（{wav_dur!r}）")
                declared = float(row["duration"])
                if abs(wav_dur - declared) > SHARD_WAV_DURATION_TOL_S:
                    raise ValueError(
                        f"分片 {s_lbl} 段落 {seg.label} 音频文件 {fname} 实测时长 {wav_dur:.3f}s "
                        f"与清单声明 {declared:.3f}s 偏差超过 {SHARD_WAV_DURATION_TOL_S:.2f}s，"
                        "疑似音频被旧槽位覆盖或截断，拒绝合并"
                    )
            if "seed_base" in row and row["seed_base"] is not None:
                seed_bases.add(int(row["seed_base"]))
            else:
                rows_without_seed_base += 1
            seen_from[raw_idx] = k
            merged_by_index[raw_idx] = copy.deepcopy(row)

    missing_idxs = sorted(set(seg_by_index) - set(merged_by_index))
    if missing_idxs:
        miss_labels = "、".join(seg_by_index[i].label for i in missing_idxs[:10])
        more = "…" if len(missing_idxs) > 10 else ""
        raise ValueError(
            f"分片合并校验失败，缺少 {len(missing_idxs)} 段（段落 {miss_labels}{more}），拒绝产出残缺 manifest.json"
        )

    if len(seed_bases) > 1 or (seed_bases and rows_without_seed_base > 0):
        raise ValueError(
            f"分片间 seed_base 不一致（检测到 {sorted(seed_bases)}"
            + (f" 与 {rows_without_seed_base} 段缺省" if rows_without_seed_base else "")
            + "），请对齐各槽位 config/voice.cloud.json 的 seed_offset 后重试"
        )

    ordered_rows = [merged_by_index[s.index] for s in segs]
    total_dur = round(sum(float(r["duration"]) for r in ordered_rows), 3)
    return {
        "script_vo_hash": expected_vo_hash,
        **base_fp,
        "total_duration": total_dur,
        "human_review": existing_review,
        "segments": ordered_rows,
    }


def _probe_wav_duration(path: Path) -> float | None:
    """实测 PCM WAV 真实秒数 `nframes / framerate`（不依赖 ffmpeg/ffprobe）；损坏或空文件返回 None。"""
    import wave

    if not path.is_file() or path.stat().st_size <= 0:
        return None
    try:
        with wave.open(str(path), "rb") as w:
            nframes = w.getnframes()
            framerate = w.getframerate()
            if nframes <= 0 or framerate <= 0:
                return None
            dur = nframes / framerate
            return dur if math.isfinite(dur) and dur > 0 else None
    except (OSError, wave.Error, EOFError):
        return None


def _valid_wav_file(path: Path) -> bool:
    """校验音频文件真实存在、非空且为可读 PCM WAV（不依赖 ffmpeg/ffprobe）。"""
    return _probe_wav_duration(path) is not None


def merge_shards(
    episode: Path,
    *,
    expected_total: int | None = None,
    cleanup: bool = False,
) -> Path:
    """将 `03-audio/manifest.shard-*-of-*.json` 无损合并为正式 `03-audio/manifest.json`。

    任一项校验（缺分片、缺段、重复冲突、指纹/seed_base 漂移、音频缺失/损坏/实测时长失配）
    不通过即诚实失败退出，绝不写入或覆写主 `manifest.json`。
    当显式传入 `expected_total` 时，仅合并 `*-of-{expected_total}.json` 并 WARN 提示旧拆法残留。
    """
    paths.require_data()
    script = episode / "02-script.md"
    if not script.exists():
        raise SystemExit(f"FAIL 找不到 {script}")
    out_dir = episode / "03-audio"
    if not out_dir.is_dir():
        raise SystemExit(f"FAIL 找不到音频目录 {out_dir}")

    segs = parse_script(script)
    vo_hash = compute_script_vo_hash(script)
    manifest_path = out_dir / "manifest.json"

    with _synth_lock(out_dir):
        all_shard_files: list[tuple[int, int, Path]] = []
        for p in sorted(out_dir.iterdir()):
            m = SHARD_MANIFEST_RE.fullmatch(p.name)
            if m and p.is_file():
                all_shard_files.append((int(m.group(1)), int(m.group(2)), p))
        if not all_shard_files:
            raise SystemExit(f"FAIL {out_dir} 下未找到任何分片清单 manifest.shard-*-of-*.json")

        if expected_total is not None:
            matched_files = [item for item in all_shard_files if item[1] == expected_total]
            stale_files = [item for item in all_shard_files if item[1] != expected_total]
            if matched_files:
                if stale_files:
                    stale_names = "、".join(p.name for _, _, p in stale_files[:6])
                    more = "…" if len(stale_files) > 6 else ""
                    print(
                        f"WARN 检测到旧拆法残留分片清单（{stale_names}{more}），"
                        f"本次按 --shards {expected_total} 仅合并 *-of-{expected_total}.json",
                        file=sys.stderr,
                    )
                shard_files = matched_files
            else:
                shard_files = all_shard_files
        else:
            shard_files = all_shard_files

        shard_docs: list[tuple[int, int, dict]] = []
        for k, n, p in shard_files:
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as ex:
                raise SystemExit(f"FAIL 分片清单 {p.name} 不可读或不是合法 JSON：{ex}") from ex
            shard_docs.append((k, n, doc))

        existing_files: dict[str, int] = {}
        existing_wav_durations: dict[str, float] = {}
        for p in out_dir.iterdir():
            if not p.is_file():
                continue
            if p.suffix.lower() == ".wav":
                wav_dur = _probe_wav_duration(p)
                if wav_dur is not None:
                    existing_files[p.name] = p.stat().st_size
                    existing_wav_durations[p.name] = wav_dur
            else:
                existing_files[p.name] = p.stat().st_size

        existing_review = None
        if manifest_path.exists():
            try:
                existing_review = json.loads(manifest_path.read_text(encoding="utf-8")).get("human_review")
            except Exception as ex:
                print(f"WARN 旧 manifest.json 不可读，无法继承 human_review: {ex}", file=sys.stderr)

        try:
            merged = merge_shard_manifests(
                shard_docs,
                segs,
                expected_vo_hash=vo_hash,
                existing_files=existing_files,
                existing_wav_durations=existing_wav_durations,
                existing_review=existing_review,
                expected_total_shards=expected_total,
            )
        except ValueError as ex:
            raise SystemExit(f"FAIL {ex}") from ex

        paths.atomic_write(manifest_path, json.dumps(merged, ensure_ascii=False, indent=2))
        if cleanup:
            for _, _, p in shard_files:
                p.unlink(missing_ok=True)

        total_shards = shard_files[0][1]
        total_dur = float(merged["total_duration"])
        print(
            f"[OK] 已无损合并 {total_shards} 份分片（共 {len(merged['segments'])} 段，"
            f"总时长 {total_dur / 60:.1f} 分钟）→ {manifest_path}"
        )
        stale = _stale_downstream(episode, merged["segments"])
        if stale:
            print(
                "WARN 本次合并改了段时长，下游排片已脏：\n"
                + "".join(f"     {s}\n" for s in stale)
                + f"     渲染前必须清算：跑 `python -m pipeline.clips {episode} --refit`。",
                file=sys.stderr,
            )
        skipped = [r for r in merged["segments"] if r.get("qc_skip")]
        if skipped:
            print(
                f"WARN {len(skipped)} 段 ASR 盲区豁免（回读稳定失真，CER 不可用）："
                f"{', '.join(str(r.get('label')) for r in skipped)}。成片交人前必须人耳听一遍这些段。",
                file=sys.stderr,
            )
        return manifest_path


def run(episode: Path, force: bool = False, cfg_path: Path | None = None,
        review: dict[str, int] | None = None, redo: list[str] | None = None,
        force_all: bool = False, allow_engine_mix: bool = False,
        apply_patch: bool = False, _overlay: dict | None = None,
        shard: tuple[int, int] | str | None = None) -> Path:
    # force_all 归一进 force（2026-09-16 审计 F1：接线修复）。两个形参各自独立时，
    # CLI 的 `--force-all` 只置 force_all、force 仍是 False——下方复用闸
    # `if manifest_path.exists() and not force:` 照常走 _reusable，「全量重配」
    # 静默退化成增量（一段都不重配），而摩擦报错指引的正是这个开关。
    # 归一之后 `--force-all --redo` 也进互斥：全量与点名本就是两个意思。
    shard_pair: tuple[int, int] | None = None
    if shard is not None:
        if isinstance(shard, str):
            try:
                shard_pair = parse_shard_spec(shard)
            except ValueError as ex:
                raise SystemExit(f"FAIL {ex}") from ex
        elif isinstance(shard, tuple) and len(shard) == 2:
            try:
                shard_manifest_name(shard[0], shard[1])
            except ValueError as ex:
                raise SystemExit(f"FAIL {ex}") from ex
            shard_pair = (shard[0], shard[1])
        else:
            raise SystemExit(f"FAIL 非法 shard 参数：{shard!r}")

    force = force or force_all
    if force and redo:
        raise SystemExit("FAIL --force/--force-all 与 --redo 互斥：前者全量重做，后者只做点名的段")
    if apply_patch and (force or redo or review is not None):
        raise SystemExit("FAIL --apply-patch 与 --redo/--force/--force-all/--review 互斥")
    if shard_pair is not None and (review is not None or apply_patch or redo or allow_engine_mix):
        raise SystemExit("FAIL --shard 与 --review/--apply-patch/--redo/--allow-engine-mix 互斥")
    paths.require_data()
    script = episode / "02-script.md"
    if not script.exists():
        raise SystemExit(f"FAIL 找不到 {script}")

    # --review 是独立动作：听完音频后打点，不该触发重合成
    if review is not None:
        return write_review(episode, review)

    if cfg_path is None:
        cfg_path = _active_config_path()
    base_cfg = load_config(cfg_path)
    with _use_voice_cfg(base_cfg):
        return _run_loaded(
            episode,
            base_cfg,
            script=script,
            cfg_path=cfg_path,
            force=force,
            redo=redo,
            force_all=force_all,
            allow_engine_mix=allow_engine_mix,
            apply_patch=apply_patch,
            _overlay=_overlay,
            shard=shard_pair,
        )


def _run_loaded(
    episode: Path,
    cfg: dict,
    *,
    script: Path,
    cfg_path: Path,
    force: bool = False,
    redo: list[str] | None = None,
    force_all: bool = False,
    allow_engine_mix: bool = False,
    apply_patch: bool = False,
    _overlay: dict | None = None,
    shard: tuple[int, int] | None = None,
) -> Path:
    segs = parse_script(script)
    out_dir = episode / "03-audio"
    out_dir.mkdir(parents=True, exist_ok=True)
    if shard is not None:
        shard_k, shard_n = shard
        target_segs = shard_segments(segs, shard_k, shard_n)
        shard_idx_set: set[int] | None = {s.index for s in target_segs}
        manifest_path = out_dir / shard_manifest_name(shard_k, shard_n)
        lock_name = f".tts.shard-{shard_k}-of-{shard_n}.lock"
        progress_name = f".tts_progress.shard-{shard_k}-of-{shard_n}.json"
    else:
        target_segs = segs
        shard_idx_set = None
        manifest_path = out_dir / "manifest.json"
        lock_name = SYNTH_LOCK
        progress_name = PROGRESS_FILE

    # --apply-patch 流程（Spec §3.5）
    if apply_patch:
        from . import corrections

        with corrections.apply_patch_lock(episode):
            plan = corrections.plan_apply(episode, segs, cfg)
            if not plan["pending"]:
                print("[*] 没有待应用的纠错。")
                return manifest_path
            if not plan["redo"]:
                print("[*] 待应用纠错中所有受影响段落已全部合成完成。")
                return manifest_path

            # D143：apply-patch 只重配点名的段，其余段要从已配好的音频复用。manifest 在（缺了 plan_apply 已拒）
            # 而别的段的 wav 不在时，下面的 run(redo=…) 会把它们当成未合成一起重配，拉回来就换掉人已顺听认可的音频。
            redo_labels = set(plan["redo"])
            gone = [t.get("label", str(t.get("index"))) for t in
                    json.loads(manifest_path.read_text(encoding="utf-8")).get("segments", [])
                    if t.get("label") not in redo_labels and not (out_dir / t["file"]).exists()]
            if gone:
                raise SystemExit(
                    f"FAIL --apply-patch 只该重配 {len(redo_labels)} 段，但 manifest 里另有 {len(gone)} 段的音频文件不在"
                    f"（段 {'、'.join(gone[:8])}{' …' if len(gone) > 8 else ''}）：照跑会把它们一起重配。\n"
                    "     云端换了实例：先 `python -m pipeline.cloud push <期> --with-audio` 把本地配音带上去再跑")

            # 引擎前置检查：若旧 manifest 存在且引擎不符，直接报错，避免在注定失败前烧掉 attic 快照槽位
            if manifest_path.exists():
                try:
                    cur_mf = json.loads(manifest_path.read_text(encoding="utf-8"))
                    old_pair = (cur_mf.get("engine"), cur_mf.get("model"))
                    new_pair = (cfg["engine"], cfg["model"])
                    if old_pair != new_pair:
                        raise SystemExit(
                            f"FAIL 引擎/模型变了：{old_pair[0]} → {new_pair[0]}\n"
                            f"     当前处于纠错 apply-patch 流程，但本期旧配音由 {old_pair[0]} 产出。\n"
                            f"     同一期音频的 apply 与产出该期的引擎必须同侧（Spec §3.6 侧别纪律）。\n"
                            f"     若本期为云端配音，请在云端执行：\n"
                            f"       python -m pipeline.cloud push\n"
                            f"       python -m pipeline.cloud run <期号> tts -- --apply-patch\n"
                            f"       python -m pipeline.cloud pull"
                        )
                except json.JSONDecodeError:
                    pass

            print(f"[*] 纠错计划：待重配 {len(plan['redo'])} 段（{', '.join(plan['redo'])}）")
            corrections.backup_segments(episode, plan["affected_labels"])
            patch_overlay = corrections.load_overlay(episode, include_pending=True)
            return run(
                episode,
                redo=plan["redo"],
                cfg_path=cfg_path,
                allow_engine_mix=allow_engine_mix,
                _overlay=patch_overlay,
            )

    from . import corrections

    # 读 manifest → 合成 → 整份重写 manifest 是一次读改写：同一期同时只许一个进程做（_synth_lock）
    with _synth_lock(out_dir, lock_name=lock_name):
        if _overlay is not None:
            overlay = _overlay
        else:
            overlay = corrections.load_overlay(episode, include_pending=False)
        cfg = _cfg_with_overlay(cfg, overlay)

        # 重跑合成必须保住已有打点：manifest 是整份重写的，不先取出就会把
        # 人工评审结果抹掉（而打点是有人时成本的动作）。
        # 分片模式下除本片 manifest.shard-k-of-N.json 外，还会回退读取主 manifest.json（D181），
        # 防止从单卡/已合并多卡切到 --shard k/N 时把已审听的未改段全部重配。
        old_mf, backfill_mf, reuse_note = _load_old_manifests_for_run(out_dir, manifest_path, shard)
        if reuse_note and not force:
            print(f"[*] {reuse_note}")
        existing_review = old_mf.get("human_review") if old_mf is not None else None
        if existing_review is None and backfill_mf is not None:
            existing_review = backfill_mf.get("human_review")

        # **全量重配的摩擦**（2026-09-13 事故沉淀）。`--force` 顺手一敲就把用户已逐段
        # 审听的 40 段全部重配（本地 36 分钟 + 云端 ¥0.847），32 段「确认无问题」作废。
        # 规则早就写在 WORKFLOW §03 与 SYNTH_LOGIC_VERSION 注释里，而工具零摩擦——
        # 所以把摩擦补在工具里：全量重配得另写一个名字很长的开关。
        if force and not force_all:
            raise SystemExit(
                "FAIL `--force` 不再直接全量重配，全量请用 `--force-all`。\n"
                "     为什么加这道摩擦：全量重配 = 本期每一段都重合成 = 人耳逐段审听全部作废\n"
                "     （2026-09-13 事故：一个顺手的 --force 废掉 40 段审听）。\n"
                "     只想补点名的段：`--redo 3,7`；旧逻辑产物：`--redo stale`。")

        # 换引擎比 --force 更险：engine/model 在复用指纹里，所以**任何**跑法（连 `--redo 3,7`
        # 也一样）都会把本期旧产物全部重配——工具层没有「只换一部分引擎」的路。
        # 不能让调用方在不知情下走进去：报清楚后果，给出两条正路。
        #
        # 2026-09-13 补第三条路（三期实例）：稿子只改了一段，而改它的那天本地只有 mlx——
        # 前两条路一条要求开云端 GPU、一条要求把已审听的 39 段全部重配（人耳是最贵的资源）。
        # 缺的不是答案而是这条路本身，所以把它修成显式开关：点名段用新引擎、其余段按
        # **产出它们的那份引擎**判复用，并把混引擎事实按段序号写在 manifest 里（不静默）。
        mixing = False
        repad_only = False
        repad_done: dict[int, Take] | None = None
        if old_mf is not None and not force_all:
            old_pair = (old_mf.get("engine"), old_mf.get("model"))
            new_pair = (cfg["engine"], cfg["model"])
            if old_pair != new_pair:
                if _overlay is not None:
                    raise SystemExit(
                        f"FAIL 引擎/模型变了：{old_pair[0]} → {new_pair[0]}\n"
                        f"     当前处于纠错 apply-patch 流程，但本期旧配音由 {old_pair[0]} 产出。\n"
                        f"     同一期音频的 apply 与产出该期的引擎必须同侧（Spec §3.6 侧别纪律）。\n"
                        f"     若本期为云端配音，请在云端执行：\n"
                        f"       python -m pipeline.cloud push\n"
                        f"       python -m pipeline.cloud run <期号> tts -- --apply-patch\n"
                        f"       python -m pipeline.cloud pull")
                # P0-3 / R2-P0-3：云端配音期在本地仅调整 `停顿:` / `turn_gap` 时，若按原引擎配置
                # （优先读取同目录 `voice.cloud.json` 以拿到云端独有音色）判定全段可复用且确实存在
                # 停顿变更，放行原地无损重垫，写盘时完整保留原 manifest 顶层指纹字段，不引入本地漂移。
                if shard is None and not allow_engine_mix and not redo and not force and old_pair[0] and old_pair[1]:
                    probe_cfg = {**cfg, "engine": old_pair[0], "model": old_pair[1]}
                    cloud_cand = cfg_path.with_name("voice.cloud.json")
                    if not cloud_cand.is_file():
                        alt_cloud = paths.CONFIG / "voice.cloud.json"
                        if alt_cloud.is_file():
                            cloud_cand = alt_cloud
                    if cloud_cand.is_file() and cloud_cand.resolve() != cfg_path.resolve():
                        try:
                            cloud_raw = load_config(cloud_cand)
                        except (SystemExit, OSError, ValueError):
                            cloud_raw = None
                        if isinstance(cloud_raw, dict):
                            if (cloud_raw.get("engine"), cloud_raw.get("model")) == old_pair:
                                probe_cfg = _cfg_with_overlay(cloud_raw, overlay)
                            elif isinstance(cloud_raw.get("voices"), dict):
                                probe_cfg = {
                                    **probe_cfg,
                                    "voices": merge_voices_dict(cfg.get("voices"), cloud_raw["voices"]),
                                }
                    try:
                        with _use_voice_cfg(probe_cfg), contextlib.redirect_stdout(io.StringIO()):
                            probe_done = _reusable(old_mf, segs, out_dir, probe_cfg, overlay=overlay)
                    except SystemExit:
                        probe_done = {}
                    has_repad = len(probe_done) == len(segs) and any(
                        probe_done[s.index].pause_after is not None
                        and abs(
                            probe_done[s.index].pause_after
                            - resolve_tail_pause(s, segs[i + 1] if i + 1 < len(segs) else None)
                        )
                        > 1e-3
                        for i, s in enumerate(segs)
                    )
                    if has_repad:
                        repad_only = True
                        repad_done = probe_done
                        print(
                            f"原地停顿重垫模式（全段复用、零合成，不启动 {new_pair[0]} 模型；"
                            f"保留原 manifest 顶层指纹 {old_pair[0]}）"
                        )
                if not repad_only and not (allow_engine_mix and redo):
                    raise SystemExit(
                        f"FAIL 引擎/模型变了：{old_pair[0]} → {new_pair[0]}\n"
                        f"     engine/model 在复用指纹里 → 本期旧产物会**全部**重配\n"
                        f"     （连 `--redo 3,7` 也一样，只换一部分引擎在本工具里没有路）。\n"
                        f"     这意味着人耳审听整期作废。三条正路，由人定：\n"
                        f"       ① 换回产出本期音频的那份 config → 只补点名的段：`--redo 3,7`\n"
                        f"       ② 确认全量重配、接受全部重听 → `--force-all`\n"
                        f"       ③ 只把点名的段换引擎，接受混引擎成片（其余段原样复用、不废审听）\n"
                        f"          → `--redo 3,7 --allow-engine-mix`")
                if not repad_only:
                    mixing = True
                    print(f"WARN 混引擎点名重做：{old_pair[0]} → {new_pair[0]}，"
                          f"只重做点名的段，其余段按 {old_pair[0]} 的指纹复用", file=sys.stderr)

        done: dict[int, Take] = {}
        if repad_done is not None:
            done = repad_done
        elif old_mf is not None and not force:
            # 混引擎时复用判据要退回**旧引擎**的指纹，否则新引擎把整期判成陈旧，
            # 点名重做就变成全量重做（那正是这道开关要避的）。只回退配置指纹这一层，
            # 段级的文本/读音表/钉种子比对一字不动。
            reuse_cfg = ({**cfg, "engine": old_mf.get("engine"), "model": old_mf.get("model")}
                         if mixing else cfg)
            done = _reusable(
                old_mf, segs, out_dir, reuse_cfg, overlay=overlay, only_indices=shard_idx_set
            )
            if backfill_mf is not None and shard_idx_set is not None:
                same_engine = (
                    backfill_mf.get("engine"), backfill_mf.get("model")
                ) == (old_mf.get("engine"), old_mf.get("model"))
                if same_engine:
                    primary_indices = {
                        row.get("index")
                        for row in old_mf.get("segments", [])
                        if isinstance(row, dict)
                    }
                    missing_in_primary = shard_idx_set - primary_indices
                    if missing_in_primary:
                        backfill_done = _reusable(
                            backfill_mf, segs, out_dir, reuse_cfg, overlay=overlay,
                            only_indices=missing_in_primary,
                        )
                        done.update(backfill_done)
        if redo:
            named = _apply_redo(done, segs, redo, cfg)
            print(f"点名重做 {len(named)} 段：{'、'.join(s.label for s in named)}")
        mixed_from = sorted(set(range(1, len(segs) + 1)) - set(done)) if mixing else []

        miss = _unmeasured_titles([s.text for s in segs])
        if miss:
            print(f"WARN 歌名 {'、'.join(miss)} 在 voice.json 的 titles 里没有实测时长"
                  f"（值为 null），按 cpm 估算——cpm 估英日歌名会高估 1.5-2 倍，"
                  f"可能触发时长门禁误杀。试音补测："
                  f"python -m pipeline.tts probe \"{' '.join(miss)}\"", file=sys.stderr)

        engine: Engine | None = None
        takes: list[Take] = []
        t0 = time.perf_counter()
        # R2-P2-1：--redo / --apply-patch 跳过非点名段的停顿重垫时，不提前刷新 script_vo_hash，
        # 避免下游 verify_script_vo_hash 误以为全部停顿已同步到位。
        deferred_repad = bool(redo or _overlay is not None) and any(
            s.index in done
            and done[s.index].pause_after is not None
            and abs(
                done[s.index].pause_after
                - resolve_tail_pause(s, segs[i + 1] if i + 1 < len(segs) else None)
            )
            > 1e-3
            for i, s in enumerate(segs)
        )
        vo_hash = (
            old_mf["script_vo_hash"]
            if deferred_repad and old_mf is not None and old_mf.get("script_vo_hash")
            else compute_script_vo_hash(script)
        )

        # 这一轮要真合成的段（D87 进度落盘）。一段都不合成就不写——别把上一轮的「已重配」冲掉
        global _ACTIVE_PROGRESS
        queue = [str(s.label) for s in target_segs if s.index not in done]

        _FP_KEYS = ("engine", "model", "ref_audio", "icl_anchor_audio", "readings", "injections", "synth_logic")

        def _mixed_note(rows: list[Take]) -> dict:
            """混引擎成片的按段报账（不静默）。

            两边都要写：没有它，顶层 engine 就变成一个会把读者骗到的数字——它只代表
            「最后一次写入这份 manifest 的引擎」，而那一期里其实混着两个引擎。
            R2-P0-2：`--force-all` 全量洗成单一引擎时必须清空；同引擎局部重配时把新合成
            段号迁入当前引擎，归并为单一引擎时自动移除 `_mixed_engine`。
            """
            if force_all:
                return {}
            if mixing:
                return {"_mixed_engine": {
                    old_mf.get("engine"): sorted(set(done)),
                    cfg["engine"]: mixed_from,
                }}
            old_mixed = old_mf.get("_mixed_engine") if old_mf is not None else None
            if not isinstance(old_mixed, dict) or not old_mixed:
                return {}
            if repad_only or not queue:
                return {"_mixed_engine": old_mixed}
            valid_idx = {r.index for r in rows}
            synthesized_now = {t.index for t in takes if t.index not in done}
            updated: dict[str, list[int]] = {}
            for eng_name, idxs in old_mixed.items():
                kept = sorted({int(i) for i in (idxs or ()) if int(i) in valid_idx and int(i) not in synthesized_now})
                if kept:
                    updated[str(eng_name)] = kept
            cur_eng = str(cfg["engine"])
            merged_cur = sorted(set(updated.get(cur_eng, ())) | (synthesized_now & valid_idx))
            if merged_cur:
                updated[cur_eng] = merged_cur
            return {"_mixed_engine": updated} if len(updated) > 1 else {}

        def _save_manifest():
            # **中途写盘也要带上还没走到的可复用段**（2026-10-13《束胸力学》实测）。此前只写已处理的
            # `takes`：每段合成完都写一次，进程在第 k 段被中断（SIGINT/SIGKILL）时 manifest 就截断在 k-1，
            # k 之后完好的段丢了记录，下一轮全当缺席重配——一期里连续三次中断，没点名的段 8/9/10/12
            # 被白配（同文本同种子，产出逐毫秒一致，只是白花时间），面板排队里冒出 13–17。
            # `done` 只装「可复用」的段（点名重做的已被 _apply_redo 摘掉），所以补进来的都是对得上现稿的。
            seen = {t.index for t in takes}
            rows = sorted([*takes, *(t for i, t in done.items() if i not in seen)], key=lambda t: t.index)
            total = sum(t.duration for t in rows)
            fp_block = (
                {k: old_mf[k] for k in _FP_KEYS if k in old_mf}
                if repad_only and old_mf is not None
                else _voice_fingerprint(cfg)
            )
            shard_block = (
                {
                    "shard": {
                        "index": shard[0],
                        "total": shard[1],
                        "expected_total_segments": len(segs),
                        "segment_indices": [s.index for s in target_segs],
                    }
                }
                if shard is not None
                else {}
            )
            # 原子写（2026-08-16 审计 2-27）：写一半崩溃的 manifest 会让下次重跑在
            # json.loads 上裸抛，比「没有 manifest」更难办
            paths.atomic_write(
                manifest_path,
                json.dumps(
                    {
                        "script_vo_hash": vo_hash,
                        **fp_block,
                        **shard_block,
                        "total_duration": round(total, 3),
                        # 03.5/05 人工打点槽位（架构设计 2.3）：eval 从这里取主观分。
                        # 无打点时为 null——**不是 0 分**，缺失与低分必须可区分（E10）。
                        "human_review": existing_review,
                        **_mixed_note(rows),
                        # 每段自带 synth_logic（段级）。顶层这个值只是「最后一次写入者的版本」，
                        # **混血一期里新老交替时它一定是新的**，别拿它判混血（见 run() 结尾报账）。
                        "segments": [asdict(t) for t in rows],
                    },
                    ensure_ascii=False, indent=2,
                ),
            )

        prog = _Progress(out_dir / progress_name, queue) if queue else None
        _ACTIVE_PROGRESS = prog
        skipped_repad: list[str] = []
        try:
            for idx, seg in enumerate(segs):
                if shard_idx_set is not None and seg.index not in shard_idx_set:
                    continue
                next_seg = segs[idx + 1] if idx + 1 < len(segs) else None
                target_pause = resolve_tail_pause(seg, next_seg)
                if seg.index in done:
                    t = done[seg.index]
                    needs_repad = t.pause_after is not None and abs(t.pause_after - target_pause) > 1e-3
                    if needs_repad and not redo and _overlay is None:
                        old_p = t.pause_after
                        wav_path = out_dir / t.file
                        _repad_tail(wav_path, old_p, target_pause)
                        t.pause_after = target_pause
                        t.duration = round(probe_duration(wav_path), 3)
                        takes.append(t)
                        _save_manifest()
                        print(
                            f"repad 段落 {seg.label}（停顿 {old_p:.2f}s → {target_pause:.2f}s，"
                            f"免重配，{t.duration:.1f}s）"
                        )
                        continue
                    if needs_repad:
                        # P0-2：--redo / --apply-patch 严格遵守「只动点名段」契约，
                        # 不顺手覆写未点名段的 wav（它们不在 attic 备份范围内）。
                        skipped_repad.append(str(seg.label))
                    # 陈旧段也照旧复用，但跳过这一行必须把「这是旧逻辑产物」写在脸上——
                    # 2026-09-11 那次事故的现场日志就是一堆毫无区别的「skip 段落 N（已有 x 秒）」。
                    tag = ("，**旧合成逻辑产物 v%s**" % t.synth_logic
                           if t.synth_logic != SYNTH_LOGIC_VERSION else "")
                    takes.append(t)
                    print(f"skip 段落 {seg.label}（已有 {t.duration:.1f}s{tag}）")
                    continue
                if engine is None:
                    print(f"载入 {_display_model_ref(cfg)} …")
                    engine = _create_engine(cfg)
                dest = out_dir / f"seg-{seg.index:02d}.wav"
                prog.begin(str(seg.label))
                seg_to_render = (
                    seg if seg.pause == target_pause else replace(seg, pause=target_pause)
                )
                take = render_segment(engine, seg_to_render, dest)
                takes.append(take)
                _save_manifest()
                if shard is None:
                    corrections.mark_segment_done(episode, str(seg.label))
                prog.finish(str(seg.label))
                vtag = f" [{take.voice}]" if take.voice else ""
                print(f"OK   段落 {seg.label}{vtag}  {take.duration:5.1f}s  CER {take.cer:4.0%}  "
                      f"{take.attempts} 次  {seg.text[:20]}…")
        except BaseException as ex:
            if prog is not None:
                prog.end(ex)
            raise
        finally:
            _ACTIVE_PROGRESS = None
        if prog is not None:
            prog.end()
        if skipped_repad:
            print(
                f"WARN --redo/--apply-patch 仅改动点名段，以下非点名段的停顿变更未原地重垫："
                f"{'、'.join(skipped_repad)}；稍后普通重跑 `python -m pipeline.tts {episode}` 即可无损同步停顿。",
                file=sys.stderr,
            )

        total = sum(t.duration for t in takes)
        _save_manifest()
        print("-" * 60)
        shard_tag = f"（分片 {shard[0]}/{shard[1]}）" if shard is not None else ""
        print(f"OK {len(takes)} 段{shard_tag}，总时长 {total / 60:.1f} 分钟，"
              f"耗时 {time.perf_counter() - t0:.0f}s → {manifest_path}")
        stale = [] if shard is not None else _stale_downstream(episode, [asdict(t) for t in takes])
        if stale:
            print("WARN 本次配音改了段时长，下游排片已脏：\n"
                  + "".join(f"     {s}\n" for s in stale)
                  + f"     渲染前必须清算：跑 `python -m pipeline.clips {episode} --refit`"
                    f" 把差额吸进末片（人改过的 start/source 不动）；差额过大 refit 会拒绝，"
                    f"那就整条重跑 `python -m pipeline.clips {episode}` 并重走 05。",
                  file=sys.stderr)
        skipped = [t for t in takes if t.qc_skip]
        if skipped:
            print(f"WARN {len(skipped)} 段 ASR 盲区豁免（回读稳定失真，CER 不可用）："
                  f"{', '.join(t.label for t in skipped)}。"
                  f"成片交人前必须人耳听一遍这些段。", file=sys.stderr)
        # 混血报账（2026-09-13）：陈旧段不拦复用、也不替人花钱重做，但绝不允许静静留下。
        has_ov = bool(overlay.get("injections") or overlay.get("segment_seeds"))
        _report_stale(takes, has_overlay=has_ov)
        _report_seed_drift(takes, cfg)
        return manifest_path


def probe(text: str, cfg_path: Path | None, dest: Path, ref: Path | None = None,
          seed: int = 0, voice: str | None = None, emotion: str | None = None) -> None:
    """试音：单句生成 + 回读，用来比较引擎、参考干声与情绪锚点。

    选音色是 Phase 0 的一次性动作，不进每期循环。

    `seed` 默认 0：比参考音色时固定住随机源，两次试音只差参考干声这一个变量。
    要比种子（同一段在首次 attempt 用的 `seed_offset`、重试用的
    `attempt*1000 + 段号 + seed_offset` 下的表现）就显式传——
    传 `seed_offset` 得到的就是那一期该段首次真正会用的种子。
    """
    if ref is not None and voice is not None:
        raise SystemExit("FAIL --voice 与 --ref 互斥：前者按 voices 表取音色，后者临时指定干声文件")
    if ref is not None and emotion is not None:
        raise SystemExit("FAIL --emotion 与 --ref 互斥：临时干声试音不套用默认音色的情绪锚点")
    cfg = load_config(_active_config_path() if cfg_path is None else cfg_path)
    if voice is not None:
        resolve_voice(cfg, voice)
    emo_params: dict | None = None
    if emotion is not None:
        emo_name, emo_params = resolve_emotion(cfg, emotion)
        if _norm_voice(voice) is not None and _emotion_anchor_pair(emo_name, emo_params)[0]:
            print(
                f"WARN 命名音色 '{voice}' 不继承默认音色的情绪锚点（--emotion {emo_name} 仅作用于默认音色）",
                file=sys.stderr,
            )
    if ref is not None:
        # 显式 --ref 试别的参考音时，清掉原音色的 ICL 锚点，避免把 seg6 锚点混进新音色试音
        cfg = {
            **cfg,
            "ref_audio": str(ref),
            "ref_text": _ref_text_for(ref),
            "icl_anchor_audio": None,
            "icl_anchor_text": None,
        }
    with _use_voice_cfg(cfg):
        engine = _create_engine(cfg)
        t0 = time.perf_counter()
        # speakable 要按试音引擎自己的语法渲染拼音直注（SHI4JIE4 vs shìjiè），
        # 否则试音喂的文本与真实 run 不一致，比音色就比错了对象（审计 F13）
        synth_kw: dict = {}
        if emo_params is not None:
            synth_kw["emo_params"] = emo_params
        if voice is not None:
            synth_kw["voice"] = voice
        engine.synthesize(speakable(text, engine.kind), dest, attempt=1, seed=seed, **synth_kw)
        dur = probe_duration(dest)
        heard = transcribe(dest)
        edits, err = cer(text, heard)
        print(f"{dest}  {dur:.2f}s  {dur / (time.perf_counter() - t0):.2f}× 实时")
        print(f"  回读差 {edits} 音节（CER {err:.0%}）：{heard}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--daemon-status", action="store_true",
                    help="查询本地 MLX 配音短保活守护进程状态（存活/加载模型/剩余保活）")
    ap.add_argument("--daemon-stop", action="store_true",
                    help="立即停止本地 MLX 配音短保活守护进程并释放模型内存")
    sub = ap.add_subparsers(dest="cmd")

    r = sub.add_parser("run", help="给一期稿件配音（默认命令）")
    r.add_argument("episode", type=Path)
    r.add_argument("--force", action="store_true",
                   help="已改名：全量重配必须写 --force-all（这条仍然报错，见 run()）")
    r.add_argument("--force-all", action="store_true",
                   help="全量重配（本期每一段都重合成；人耳逐段审听会全部作废，动手前先问人）")
    r.add_argument("--config", type=Path, default=None)
    r.add_argument("--review", type=str, default=None,
                   help="写入 03.5 结构化打点（如 voice=4,prosody=3,misread=4），不触发重合成")
    r.add_argument("--redo", type=str, default=None,
                   help="只重做点名段（逗号分隔的段号，如 11,12.3）；其余段原样保留。"
                        "传 stale = 重做所有旧合成逻辑的段")
    r.add_argument("--apply-patch", action="store_true",
                   help="增量应用 03-audio/corrections.json 中的待处理纠错（与 --redo/--force/--force-all/--review 互斥）")
    r.add_argument("--allow-engine-mix", action="store_true",
                   help="只把 --redo 点名的段换成当前 config 的引擎，其余段按产出它们的"
                        "旧引擎复用（接受一期里混两个引擎的成片；否则换引擎只能全量重配）。"
                        "混的段号会写进 manifest 的 _mixed_engine")

    r.add_argument("--shard", type=str, default=None,
                   help="多卡分片模式（1-based k/N，如 1/3）：按原段号切片，输出独立 manifest.shard-k-of-N.json，"
                        "与 --review/--apply-patch/--redo/--allow-engine-mix 互斥")
    r.add_argument("--clear-stale-lock", action="store_true",
                   help="只清 03-audio/.apply_patch.lock：锁里的 pid 已不存在才清，还活着就拒（不配音）")

    m = sub.add_parser("merge-shards", help="无损合并多卡分片清单 manifest.shard-*-of-*.json 为主 manifest.json")
    m.add_argument("episode", type=Path)
    m.add_argument("--shards", type=int, default=None,
                   help="期望的分片总数 N（可选额外校验；存在旧拆法残留时定向合并 *-of-N.json）")
    m.add_argument("--cleanup", action="store_true",
                   help="合并成功写盘后清理本次合并的分片清单 manifest.shard-*-of-N.json")

    p = sub.add_parser("probe", help="单句试音")
    p.add_argument("text")
    p.add_argument("--config", type=Path, default=None)
    p.add_argument("--out", type=Path, default=paths.VOICE / "probe" / "probe.wav")
    p.add_argument("--ref", type=Path, help="临时换参考干声（相对仓库根），用于比音色")
    p.add_argument("--voice", type=str, default=None,
                   help="按 config/voice.json 的 voices 表指定命名音色试音（与 --ref 互斥）")
    p.add_argument("--emotion", type=str, default=None,
                   help="按 config/voice.json 的 emotions 表指定情绪锚点试音（与 --ref 互斥）")
    p.add_argument("--seed", type=int, default=0,
                   help="合成种子（默认 0）。比种子时：单句段传 1000+段号+seed_offset；"
                        "逐句段传 1000+段号*100+句序+seed_offset（段号、句序与稿件一致）")

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] not in {
        "run", "probe", "merge-shards", "-h", "--help", "--daemon-status", "--daemon-stop"
    }:
        raw_argv = ["run", *raw_argv]
    a = ap.parse_args(raw_argv)

    if a.daemon_status or a.daemon_stop:
        if a.daemon_status and a.daemon_stop:
            raise SystemExit("FAIL --daemon-status 与 --daemon-stop 互斥")
        if a.cmd is not None:
            raise SystemExit("FAIL --daemon-status/--daemon-stop 不能与配音子命令同用")
        if a.daemon_status:
            print(tts_daemon.format_daemon_status(tts_daemon.daemon_status()))
        else:
            print(tts_daemon.format_daemon_stop(tts_daemon.daemon_stop()))
        return 0

    if a.cmd == "probe":
        if a.emotion is not None:
            probe(a.text, a.config, a.out, a.ref, a.seed, voice=a.voice, emotion=a.emotion)
        else:
            probe(a.text, a.config, a.out, a.ref, a.seed, voice=a.voice)
    elif a.cmd == "merge-shards":
        merge_shards(a.episode, expected_total=a.shards, cleanup=bool(a.cleanup))
    elif a.cmd is None:
        ap.print_help()
        return 2
    elif a.clear_stale_lock:
        if a.force or a.force_all or a.review or a.redo or a.apply_patch or a.shard:
            raise SystemExit("FAIL --clear-stale-lock 只清锁，不与 --redo / --apply-patch / --review / --shard 等同用")
        from . import corrections

        return corrections.clear_stale_apply_lock(a.episode)
    else:
        run(a.episode, a.force, a.config,
            parse_review_arg(a.review) if a.review else None,
            redo=[t for t in re.split(r"[,\s]+", a.redo) if t] if a.redo else None,
            force_all=a.force_all, allow_engine_mix=a.allow_engine_mix,
            apply_patch=a.apply_patch,
            shard=a.shard)
    return 0


if __name__ == "__main__":
    sys.exit(main())
