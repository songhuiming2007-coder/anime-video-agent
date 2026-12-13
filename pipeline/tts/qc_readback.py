"""音节归一化、歌名豁免挖除、拉丁骨架通配符复核、CER 与时长门禁。"""

from __future__ import annotations
import json
import re
import subprocess
from functools import lru_cache
from pathlib import Path
from pypinyin import Style, pinyin
from .. import ffmpeg_env, paths  # 必须在任何 HF 库之前，把模型缓存钉到 SSD
from .. import asr
from ..script_fields import (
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
from . import settings


MIN_EDITS = 3       # 与上一条同时越线才判失败，避免短段落被 ASR 的一两处听岔冤枉

# 拉丁专名（Oricon/Gaku/Ann 等）在 ASR 侧必然被转写成同音汉字，CER 里有一大块
# 是转写差不是念错（D161：读对的句子被双越线判失败，白烧 2–3 次重试）。
# 判据与重试行为不动——只在失败报文里加注，归 03.5 人耳定夺。
LATIN = re.compile(r"[A-Za-z]+")

# 假名：readings 会把拉丁专名换成假名喂合成器（EGOIST 期做法），Whisper 必写成乱码。
KANA = re.compile(r"[\u3040-\u30ff]")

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

def asr_blind_prone(text: str) -> bool:
    """回读可能因跨语种转写失真的句型（D167 / D177）：含假名，或含未豁免拉丁字母。

    含假名句（Whisper 易切语言模式把整句写乱）与含未豁免拉丁字母句（ASR 常将拉丁专名
    转写成同音汉字）的 CER 越线可能来自 ASR 转写能力而非 TTS 种子；
    其中纯拉丁句型在 `_render_one` 中须经 `_non_latin_readback_passes` 证实中文骨架
    未破损且拉丁位无跑飞/重复后才提前放行，纯中文句不进入此分支。
    """
    return bool(KANA.search(text)) or _latin_blind_prone(text)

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

def non_latin_readback_passes(ref: str, hyp: str) -> bool:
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
    elif edits / non_latin_n > settings.MAX_CER:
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
    v = settings.current_voice_cfg().get("titles", {})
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
    v = settings.current_voice_cfg().get("titles", {})
    if isinstance(v, list):        # 老格式：裸列表 = 全部未实测
        return {}
    return {t: float(secs) for t, secs in v.items()
            if not t.startswith("_") and isinstance(secs, (int, float))}

def unmeasured_titles(texts: list[str]) -> list[str]:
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
    eff_cpm = settings.CPM if cpm is None else parse_positive_cpm(cpm, owner="cpm")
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
    no_latin = LATIN.sub(_collect_latin, rem_words)
    return measured_secs + (len(normalize(no_latin)) + latin_chars) / eff_cpm * 60

@lru_cache(maxsize=1)
def asr_backends() -> tuple[str, str | None]:
    """选定 (主读, 仲裁) 后端，进程内复用。

    探测有成本，且选定结果不会中途变化；每段都重探是白费。
    """
    return asr.pick_backends()

def readback_passes(edits: int, err: float) -> bool:
    """回读判据（纯函数）。

    仲裁必须与主读用**同一判据**——否则「仲裁通过」与「主读通过」不是同一件事，
    级联就失去了可比性（S10：不同模型的 CER 不是同一个量，所以判据要同一把尺）。
    """
    return err <= settings.MAX_CER or edits < MIN_EDITS

def transcribe(path: Path) -> str:
    """回读：音频 → 文本，用来抓漏读 / 重复 / 跑飞。

    v2 起走 `asr` 的后端表：本地 Mac 无 CUDA 自动落 mlx-whisper，
    云端落 SenseVoice/Whisper-CUDA——**同一份裁决代码，两处算力**（ADR-0014 的代码层落地）。
    """
    primary, _ = asr_backends()
    return asr.transcribe_audio(path, backend=primary)[0]

GAP_DB = -45.0
