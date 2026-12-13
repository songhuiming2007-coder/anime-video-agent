"""字幕语义索引：把台词连同时间码变成可检索的向量。

检索在文本上做，不需要视频在手——只有确定用哪些片段之后才需要对应集数的视频文件。

用法：
    python -m pipeline.subindex build <字幕文件> --anime 春物 --season 1 --episode 3
    python -m pipeline.subindex search "角色置身人群却格格不入" -k 5
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import threading
from dataclasses import dataclass, asdict
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from . import paths  # 必须在 sentence_transformers 之前：把模型缓存钉到 SSD
from .keys import SP_MAX, ep_key, sp_key

import numpy as np
import pysubs2

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer

# 2026-07-28 矩阵评测结论：small→base 是命中率的主要变量，切分方式次要。
# bge-small 窗口2 = 75% / bge-base 窗口2 = 100%（Top-1，8 条查询）。不要为省 300MB 退回 small。
MODEL_NAME = "BAAI/bge-base-zh-v1.5"
# 多语种真人电影/剧集/外语纪录片可选模型（与 vindex 复用同一权重，零新增下载）。
MULTILINGUAL_MODEL = "BAAI/bge-m3"
# bge 中文模型的检索约定：查询侧加指令前缀，被检索文本不加
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："

# 已知字幕向量模型规格：维度、查询前缀与默认 NO_MATCH 门槛。
# bge-m3 的 NO_MATCH 为 None：跨模型余弦不可比，必须按零假设组实测标定后写入配置，
# 严禁静默沿用 bge-base-zh-v1.5 的 0.45。
MODEL_SPECS: dict[str, dict[str, object]] = {
    MODEL_NAME: {
        "dim": 768,
        "query_prefix": QUERY_PREFIX,
        "no_match_default": 0.45,
    },
    MULTILINGUAL_MODEL: {
        "dim": 1024,
        "query_prefix": "",
        "no_match_default": None,
    },
}

INDEX_DIR = paths.DATA / "library" / "index"

# 字幕里的非台词行：字幕组信息、OP/ED 制作名单、纯符号
NOISE = re.compile(
    r"(字幕组|翻译|校对|时轴|压制|后期|片源|特效|招募|微博|QQ群|"
    r"作词|作曲|编曲|歌:|唄:|歌唱|OP\d|ED\d|www\.|https?://)"
)

# 窗口=1 语义信号不足（88%），窗口=3 混入无关台词、干扰污染翻倍。2 是实测最优。
WINDOW = 2

# 双语字幕（Chs&Jap / JPSC）把中日两条轨放在同一个文件里。日文行必须滤掉：
# 检索查询是中文，索引里混进日文既翻倍了单元数，又会让滑窗把中日两句并成一个单元。
# 判据用假名——汉字中日都有，假名只有日文有。ASR 产出的字幕是纯中文，不受影响。
KANA = re.compile(r"[ぁ-んァ-ヴー]")

# **绘图事件按标签认，不按内容认。** ASS 的绘图模式由 `\p1`（及以上）开启、`\p0` 关闭，
# 标签之后的「文本」是矢量路径坐标，长这样：
#     m 13 44 b 17 49 23 57 25 64 42 74 54 42 14 43 m 91 68 b 95 71 ...
# 这是 OP 卡拉OK 标题图形，不是台词。
#
# **这条必须在 `_clean` 之前判。** 2026-07-30 踩的就是这个：原先只靠下方的 CJK 判据
# 兜底，而 `_clean` 会先把 `{...}` 整段剥掉——**用来识别绘图的那个信号，在过滤之前
# 就被自己扔了**。S1 的 OP 特效每片花瓣带一个标题汉字，剥完标签正好是「坐标串 + 一个汉字」，
# CJK 判据于是放行：S01E01 建出的 682 个单元里 234 个（34%）是这种垃圾。
#
# 后果不只是浪费空间——它们会被检索到。查「歌词」类语义时返回的是 OP 画面，
# 而且分数看着完全正常，没有任何地方报错。
DRAW = re.compile(r"\\p[1-9]")

# 兜底判据：**必须含汉字才算台词。** 2026-07-29 实测 S3E02 的 1010 个单元里有 619 个
# （61%）是纯坐标串——只滤假名和噪声词拦不住，因为它们两样都不沾。
# 上面的 DRAW 是正解，这条留着兜「没有标签但同样不是台词」的情况（罗马音、纯符号）。
CJK = re.compile(r"[一-鿿]")

# **OP/ED/插曲的歌词、标题、画面字，一律按 style 滤掉。**
#
# 2026-07-30 踩的：段落「过日子最怕的是有话不说、攒着」检索到 S01E10 与 S01E11 的
# 22:43.63——**两集同一个时间码，因为那是片尾 ED**。片尾曲每集都在同一位置。
#
# 这是最坏的一种陷阱：**语义最贴、画面完全不能用。** ED 歌词就是全剧主题的浓缩，
# 所以对「说不出口」「无法坦率」这类主题式查询命中率极高，分数还很正常，
# 而切出来的是滚字幕的片尾。全程不报错。
#
# 判据用 style 而不是时间窗或文风：**style 是字幕组自己声明的分类**，
# 最接近「这一行是不是台词」这个事实。时间窗每集不同（有的集没 OP），文风判不了。
#
# 命名逐组不同（OP-CN / EDCN / EDCN-yui / In-CN…），所以按前缀匹配。
# 「留」的一侧是 Sub-CN / Text-cn 这类，前缀不沾，不会误杀。
# 遇到新发布时若怀疑有歌词 style 漏滤：拿 `parse()` 的单元数对字幕行数，
# 或临时打印各 style 的行数分布核对（旧的 styles() 帮手 2026-08-16 已删，
# 它与 parse() 双份维护且从未被调用）。
#
# 2026-08-09 罪恶王冠（诸神字幕组）实测出三个前两部番没见过的命名，逐个核实后加：
#
# 1. **裸 `JP`**：日文轨被单独命名成不带任何前缀/分隔符的纯 "JP"，不落进上面任何一条
#    前缀规则。之前全靠下面 `KANA` 兜底过滤日文行，但纯汉字的日文词/人名（如角色本名
#    「桜満集」、短台词「了解」「作戦開始」「敵襲」）一个假名都没有，会连同中文台词
#    一起被判定为「含汉字的正常台词」漏进索引——实测漏了 183 条。加成精确匹配（`^jp$`），
#    不做前缀匹配，是为了不牵连 `Sub-JP` 这类已经在下面 `KEEP` 测试里验证过要保留的样式。
# 2. **`CN_song` / `JP_song` / `Eng.song`**：插曲歌词，跟 `song_CN_ed` 是同一个陷阱
#    （语义贴题、画面是别的），但复合顺序反了（`song` 在后不在前），現有前缀规则抓不到，
#    实测漏了 16+22 条。用后缀匹配补上，不影响任何已有前缀命中。
# 3. **`NOTE`**：译注与真台词混标在同一个 style 里——绝大多数是「专有名词：解释」形式的
#    现实知识注解（希腊神话、希伯来语、军事缩写），但极少数（ep10 两条）是唯一承载某个
#    画面文字/台词的行、没有其他 style 重复。两难之下按「宁可漏，不可错」处理：滤掉整个
#    style——留着的坏处是把译注当台词检索、送进只认中文的 embedding 模型且不报错，
#    滤掉的坏处只是那几条查不到、退回下一个候选，后者的代价明显更小。
# 4. **次回预告独立样式（D7）**：`Yokoku` / `Preview` / `预告` / `予告`（前缀或 `[-_.]` 后缀，
#    如 `Yokoku-CN`、`Sub-Yokoku`、`Preview-CN`、`CN-预告`）。注意：春物 S2 的 `Title-Yokoku`
#    原先仅靠 `^title` 侥幸命中，若字幕组将预告台词标为 `Yokoku-CN` 或 `Sub-Yokoku` 则会漏网；
#    而三番实测中，春物（`Sub-CN`/`Text-cn`）与东京喰种（`CN`/`Default`）的预告对白直接混在
#    正片主对白 style 中（与 N25 君名歌词混入 `JPN`/`CN` 对白轨同构），罪恶王冠 BD 无预告段——
#    因此这里严守独立预告 style 前后缀边界，绝不触碰 `Sub-CN`/`Text-cn`/`CN`/`Default`/`JPN`
#    等主对白轨，避免误伤正片台词。
#
# N46（2026-09-28）：样式命名表迁 config（`subtitle.non_dialogue_styles`，
# 换番/换字幕组只改配置不改代码），机制（四类匹配）留在代码：
_DEFAULT_NON_DIALOGUE_STYLES = {
    # 有界前缀：后随分隔符/语言码/数字/结尾才滤（`op`/`ed`/`in` 单独成词或带后缀，
    # 但绝不碰 `Inner` 这类内心独白样式）
    "prefix_bounded": ["op", "ed", "in"],
    # 裸前缀：title/staff/bgm/… 开头即滤（`Title-Yokoku` 靠 title 命中）
    "prefix": ["title", "staff", "bgm", "gamen", "logo", "sign", "song",
               "lyric", "kara", "yokoku", "preview", "次回予告", "下集预告", "予告", "预告"],
    # 精确匹配：裸 `JP`（纯汉字日文人名零假名会漏过 KANA 兜底）、`NOTE`（译注混标）
    "exact": ["jp", "note"],
    # `[-_.]` 后缀：反序复合名（`CN_song`/`JP_song`/`Eng.song`/`Sub-Yokoku`/`CN-预告`）
    "suffix": ["song", "yokoku", "preview", "予告", "预告"],
}


# 主对白轨的常见 style 名：任何命名表都不许把它们判成非对白（表是人改的 config，
# 空表 / 空串条目 / 把列表写成字符串都会编出「匹配一切」的正则，整部番对白被静默丢光）。
_MAIN_DIALOGUE_CANARIES = ("Sub-CN", "Text-cn", "CN", "Default", "JPN")


def build_non_dialogue_re(table: dict) -> re.Pattern:
    """把 style 命名表编成单条正则。表是 config 内容（N46），匹配机制在代码。

    表形状不合法、或编出的正则会吞掉主对白 style 时，诚实报错（不静默）。
    """
    if not isinstance(table, dict):
        raise ValueError(f"subtitle.non_dialogue_styles 必须是对象，实得 {type(table).__name__}")
    for kind, items in table.items():
        if not isinstance(items, list) or not all(isinstance(x, str) and x for x in items):
            raise ValueError(
                f"subtitle.non_dialogue_styles.{kind} 必须是非空字符串组成的列表（空串会匹配一切）")
    compiled = _compile_non_dialogue(table)
    swallowed = [s for s in _MAIN_DIALOGUE_CANARIES if compiled.match(s)]
    if swallowed:
        raise ValueError(
            f"subtitle.non_dialogue_styles 会把主对白 style {swallowed} 判成非对白"
            "（空表或过宽的前缀？）：拒绝加载，避免整部番对白被静默丢光")
    return compiled


def _compile_non_dialogue(table: dict) -> re.Pattern:
    parts = []
    bounded = [re.escape(x) for x in table.get("prefix_bounded", [])]
    if bounded:
        parts.append(r"^(?:" + "|".join(bounded) + r")(?:[-_ ]|cn|jp|\d|$)")
    prefix = [re.escape(x) for x in table.get("prefix", [])]
    if prefix:
        parts.append(r"^(?:" + "|".join(prefix) + r")")
    exact = [re.escape(x) for x in table.get("exact", [])]
    if exact:
        parts.append(r"^(?:" + "|".join(exact) + r")$")
    suffix = [re.escape(x) for x in table.get("suffix", [])]
    if suffix:
        parts.append(r"^.*[-_.](?:" + "|".join(suffix) + r")$")
    return re.compile("|".join(parts), re.I)


_NON_DIALOGUE_RE: re.Pattern | None = None
_NON_DIALOGUE_LOCK = threading.Lock()


def non_dialogue_re() -> re.Pattern:
    """当前生效的非对白 style 正则：表从 config/project.json 读，缓存编译一次。"""
    global _NON_DIALOGUE_RE
    if _NON_DIALOGUE_RE is None:
        with _NON_DIALOGUE_LOCK:
            if _NON_DIALOGUE_RE is None:
                _NON_DIALOGUE_RE = build_non_dialogue_re(
                    paths.conf("subtitle.non_dialogue_styles", _DEFAULT_NON_DIALOGUE_STYLES))
    return _NON_DIALOGUE_RE


@dataclass
class Unit:
    """一个可检索单元：连续几句台词 + 它们在源片中的时间区间。"""

    anime: str
    season: int | None
    episode: int
    start: float  # 秒
    end: float
    text: str

    @property
    def duration(self) -> float:
        return self.end - self.start


# SRT 听障（SDH/CC）标签与 HTML 样式标签：只清洗明确音效/音乐/副语言舞台提示，
# 绝不通配删除普通圆括号注释或内心独白（如 "(我真的能做到吗)"、"他在1945年(广岛核爆前)辞职了"）。
SDH_MUSIC = re.compile(r"[♪♫][^♪♫\n]*[♪♫]|[♪♫]+")
SDH_BRACKET = re.compile(r"\[[^\]\n。！？?!]{1,60}\]")
SDH_PAREN = re.compile(
    r"\(\s*(?:"
    r"(?:[\w'-]+\s+){0,2}"
    r"(?:music|song|singing|sighs?|sighing|laughs?|laughing|laughter|chuckles?|chuckling|"
    r"giggles?|giggling|coughs?|coughing|groans?|groaning|gasps?|gasping|whispers?|whispering|"
    r"shouts?|shouting|screams?|screaming|cries|crying|sobs?|sobbing|sniffs?|sniffing|snorts?|"
    r"applause|cheering|cheers|clapping|throat|panting|breathing|footsteps|knocking|"
    r"ringing|beeping|buzzing|clicking|slams?|creaks?|opens?|closes?|gunshots?|explosion|"
    r"thunder|rain|wind|sirens?|alarms?|inaudible|indistinct|chatter|sfx|v\.o\.|o\.s\.|"
    r"voiceover|narrator|orchestra\s+\w+|music\s+\w+)"
    r"|(?:speaking|in)\s+[A-Za-z-]{2,20}"
    r"|on\s+(?:phone|radio|tv|pa|intercom)"
    r"|(?:音乐|背景音|笑声|掌声|叹气|哭声|脚步声|敲门声|电话铃声|枪声|雷声|欢呼|低语|咳嗽|尖叫|喘息|画外音)"
    r")\s*\)",
    re.I,
)
HTML_TAG = re.compile(r"</?(?:i|b|u|font)[^>]*>", re.I)
_SPLIT_EVENT_LINES = re.compile(r"(?:\\N|\\n|\r?\n)")
_LATIN_WORD = re.compile(r"[A-Za-z]{2,}")
_ASS_DRAW_COORD = re.compile(
    r"^\s*m\s+-?\d+(?:\.\d+)?\s+-?\d+(?:\.\d+)?(?:\s+[lbcsp]\s+.*)?$", re.I
)
#: 汉字行占全片非空对白行的比例达到此门槛时，判定为中文/双语主轨（用 CJK 规则滤掉罗马音/坐标串等非中文杂行）；
#: 低于此门槛则判定为外语/多语种主轨（即使夹杂零星汉字牌匾或单句中文，仍放行有效拉丁外语台词，避免全片英文被清空）。
CJK_DOMINANT_RATIO = 0.30


def _clean(raw: str) -> str:
    """去掉 ASS 覆盖标签、HTML 样式标签、明确 SDH 听障音效标签、换行符与首尾空白。"""
    s = re.sub(r"\{[^}]*\}", "", raw)  # {\an8} 之类
    s = HTML_TAG.sub("", s)
    s = s.replace(r"\N", " ").replace(r"\n", " ").replace("\\h", " ")
    s = SDH_MUSIC.sub(" ", s)
    s = SDH_BRACKET.sub(" ", s)
    s = SDH_PAREN.sub(" ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def _extract_dialogue_text(raw: str) -> tuple[str | None, bool]:
    """从单条字幕事件原文清洗并拆解双语合并行，返回 `(文本或 None, 是否含汉字)`（纯函数）。

    - 多行双语事件（如中英 SRT 的 `中文行\\NEnglish line`）：优先保留中文子行（含汉字且无假名），
      避免英译混进中文检索单元；若多行里没有中文子行，则去掉日文假名行后保留外语行。
    - 单行事件：含假名（中日双语日文轨）直接丢弃，其余原样标记是否含汉字交 `parse()` 裁决。
    """
    raw_parts = _SPLIT_EVENT_LINES.split(raw)
    cleaned_parts = []
    for part in raw_parts:
        c = _clean(part)
        if c and not NOISE.search(c):
            cleaned_parts.append(c)
    if not cleaned_parts:
        return None, False

    if len(cleaned_parts) > 1:
        zh_parts = [p for p in cleaned_parts if CJK.search(p) and not KANA.search(p)]
        if zh_parts:
            return " ".join(zh_parts), True
        non_ja = [p for p in cleaned_parts if not KANA.search(p)]
        if not non_ja:
            return None, False
        joined = " ".join(non_ja)
        return joined, bool(CJK.search(joined))

    only = cleaned_parts[0]
    if KANA.search(only):
        return None, False
    return only, bool(CJK.search(only))


def sniff_encoding(path: Path) -> str:
    """按 BOM 探测字幕文件编码。

    ASS 没有强制编码；`pysubs2.load` 不传 `encoding` 时按 UTF-8 硬解，撞上
    Windows 工具（Aegisub 等）常存的 UTF-16 LE/BE 文件直接 `UnicodeDecodeError`
    ——2026-08-09 罪恶王冠 ep09-22 的外挂 `.GB.ass`/`.BIG5.ass` 就是 UTF-16 LE
    带 BOM，之前所有番的外挂字幕都恰好是 UTF-8，这条分支从没被走到过。
    `utf-8-sig` 对没有 BOM 的普通 UTF-8 文件同样安全（找不到 BOM 就按普通
    UTF-8 解），不会影响任何现有素材。
    """
    with path.open("rb") as f:
        head = f.read(2)
    return "utf-16" if head in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"


def parse(path: Path, anime: str, season: int | None, episode: int) -> list[Unit]:
    """字幕文件 → 检索单元列表（滑窗合并，步长 1，窗口间重叠）。"""
    subs = pysubs2.load(str(path), encoding=sniff_encoding(path))

    raw_lines: list[tuple[float, float, str, bool]] = []
    for ev in subs:
        if ev.is_comment:
            continue
        if non_dialogue_re().match(ev.style):  # OP/ED 歌词、标题、画面字
            continue
        if DRAW.search(ev.text):  # 绘图事件，必须在 _clean 剥掉标签之前判
            continue
        text, is_cjk = _extract_dialogue_text(ev.text)
        if not text:
            continue
        raw_lines.append((ev.start / 1000.0, ev.end / 1000.0, text, is_cjk))

    # 按汉字行占比区分中文主轨 vs 外语/多语种主轨：
    # - 中文/双语主轨（汉字行占比 >= CJK_DOMINANT_RATIO）：沿用严格 CJK 规则挡掉绘图坐标/罗马音/纯符号；
    # - 外语/多语种主轨（即使夹杂少量汉字台词或片头署名）：同时放行有效拉丁外语台词与汉字台词，
    #   避免 1500 行英文 SRT 因混入 1 个汉字而静默丢光全片台词。
    cjk_count = sum(1 for _, _, _, is_cjk in raw_lines if is_cjk)
    cjk_dominant = bool(raw_lines) and (cjk_count / len(raw_lines) >= CJK_DOMINANT_RATIO)
    lines: list[tuple[float, float, str]] = []
    for t0, t1, text, is_cjk in raw_lines:
        if cjk_dominant:
            if not is_cjk or len(text) < 2:
                continue
        else:
            if len(text) < 2 or _ASS_DRAW_COORD.match(text):
                continue
            if not is_cjk and not _LATIN_WORD.search(text):
                continue
        lines.append((t0, t1, text))

    lines.sort(key=lambda x: x[0])

    units: list[Unit] = []
    for i in range(len(lines)):
        chunk = lines[i : i + WINDOW]
        if not chunk:
            continue
        units.append(
            Unit(
                anime=anime,
                season=season,
                episode=episode,
                start=chunk[0][0],
                end=chunk[-1][1],
                text=" ".join(c[2] for c in chunk),
            )
        )
    return units


_model: SentenceTransformer | None = None
_models: dict[str, SentenceTransformer] = {}
# 保护嵌入模型懒加载单例与 .encode() 推理（Rust tokenizer 非线程安全、MPS GPU 不支持并发前向）；
# 用可重入锁避免 embed() 持锁调用 model() 时自锁，同时允许 parse() 与磁盘 I/O 在外层并发推进。
_MODEL_LOCK = threading.RLock()


def model_query_prefix(model_id: str) -> str:
    """给定模型 ID 对应的查询侧指令前缀（bge-m3 为空串，bge-base-zh-v1.5 带检索前缀）。"""
    spec = MODEL_SPECS.get(model_id)
    if spec is not None:
        return str(spec["query_prefix"])
    return QUERY_PREFIX if model_id == MODEL_NAME else ""


def model_expected_dim(model_id: str) -> int | None:
    """已知模型的标准向量维度；未知自定义模型返回 None。"""
    spec = MODEL_SPECS.get(model_id)
    if spec is None or spec.get("dim") is None:
        return None
    return int(spec["dim"])


def resolve_model(
    anime: str | None = None, model_name: str | None = None
) -> tuple[str, str]:
    """解析生效的 `(model_id, query_prefix)`（纯函数）。

    优先级：显式 `model_name` > `subtitle.embed_model_by_pool.<anime>` >
    `subtitle.embed_model` > 默认 `MODEL_NAME`（保持存量动漫索引零破坏）。
    """
    mid = model_name
    if not mid and anime:
        by_pool = paths.conf("subtitle.embed_model_by_pool", {})
        if isinstance(by_pool, dict) and anime in by_pool:
            mid = str(by_pool[anime]).strip()
    if not mid:
        mid = str(paths.conf("subtitle.embed_model", MODEL_NAME)).strip() or MODEL_NAME
    return mid, model_query_prefix(mid)


def no_match_threshold(
    anime: str | None = None, model_name: str | None = None
) -> float:
    """按模型与素材池解析字幕检索 `NO_MATCH` 门槛（纯函数）。

    - `BAAI/bge-base-zh-v1.5` 默认 0.45（2026-07-29 零假设组实测标定）；
    - `BAAI/bge-m3` 等未标定模型没有代码默认值，必须先按零假设组实测标定并写入
      `config/project.json`（`subtitle.no_match_by_pool.<池>` 或 `subtitle.no_match_by_model.<模型>`），
      绝不静默沿用 0.45 混用不同向量空间的门槛。
    """
    mid, _ = resolve_model(anime, model_name)
    by_pool = paths.conf("subtitle.no_match_by_pool", {})
    if anime and isinstance(by_pool, dict) and anime in by_pool:
        return float(by_pool[anime])
    by_model = paths.conf("subtitle.no_match_by_model", {})
    if isinstance(by_model, dict) and mid in by_model:
        return float(by_model[mid])
    spec = MODEL_SPECS.get(mid)
    if spec is not None and spec.get("no_match_default") is not None:
        return float(spec["no_match_default"])
    target = f"subtitle.no_match_by_pool.{anime}" if anime else f"subtitle.no_match_by_model.{mid}"
    raise SystemExit(
        f"FAIL 字幕向量模型 {mid} 尚未标定 NO_MATCH 门槛（严禁静默复用 bge-base-zh-v1.5 的 0.45）。\n"
        f"     请用 10 条本片绝不可能出现的零假设查询跑 `python -m pipeline.subindex search` 测出噪声地板与真实查询下界，\n"
        f"     再将标定值写入 config/project.json 的 `{target}`"
    )


def _load_sentence_transformer(model_name: str) -> SentenceTransformer:
    """延迟导入并优先走本地 snapshot 目录离线加载，彻底避免向 HF Hub 发起在线校验。

    sentence-transformers v5 仅传 `local_files_only=True` 给 repo id 时仍会调一次 `model_info()`；
    先用 `snapshot_download(..., local_files_only=True)` 解析出本地快照目录再加载，实测 0 次 HTTP 请求。
    仅在本地缓存缺失时回退联网下载（新机器 / 首次运行）。
    """
    from sentence_transformers import SentenceTransformer

    local_ref: str | None = None
    if Path(model_name).is_dir():
        local_ref = model_name
    else:
        try:
            from huggingface_hub import snapshot_download
            local_ref = snapshot_download(model_name, local_files_only=True)
        except (OSError, ValueError):
            local_ref = None
    if local_ref is not None:
        try:
            return SentenceTransformer(local_ref, local_files_only=True)
        except (OSError, ValueError):
            pass
    return SentenceTransformer(model_name)


def model(model_name: str | None = None) -> SentenceTransformer:
    global _model
    mid = model_name or MODEL_NAME
    with _MODEL_LOCK:
        if mid == MODEL_NAME and _model is not None:
            return _model
        if mid not in _models:
            _models[mid] = _load_sentence_transformer(mid)
            if mid == MODEL_NAME:
                _model = _models[mid]
        return _models[mid]


def embed(
    texts: list[str], is_query: bool = False, model_name: str | None = None
) -> np.ndarray:
    mid = model_name or MODEL_NAME
    prefix = model_query_prefix(mid)
    payload = [prefix + t for t in texts] if (is_query and prefix) else texts
    with _MODEL_LOCK:
        return model(mid).encode(
            payload, normalize_embeddings=True, show_progress_bar=False
        ).astype(np.float32)


def meta(dim: int, model_name: str | None = None) -> dict:
    """索引的自描述元信息。**换模型必须能被发现。**

    2026-08-03 补（ADR-0003 要求「两个索引一起补」）。在此之前这个文件里只有台词和
    时间码，没有模型身份，靠「只有一个人、只有一台机器、没改过模型」侥幸没出事。

    **理由是这类不一致不会自己暴露。** 维度不同会崩（`np.vstack` 或 `vecs @ q` 抛异常），
    那算运气好；**同维度换模型不会崩**——余弦照样算得出来，分数照样落在看起来正常的
    区间，照样过阈值、照样返回 Top-K、照样渲染出片。
    """
    mid = model_name or MODEL_NAME
    return {
        "kind": "subtitle",
        "model_id": mid,
        "revision": paths.model_revision(mid),
        "dim": dim,
        "window": WINDOW,
        "query_prefix": model_query_prefix(mid),
        "built_at": date.today().isoformat(),
    }


def _atomic_write(dest: Path, data: str) -> None:
    """统一走 paths.atomic_write。索引是 .npy + .json 两段写，没有事务——
    崩在中间会留半份。原子替换把窗口压到一次 rename；配合 `has_index` 的
    成对判据，半份索引只会显式变红（phase0 重建、status 不计数），
    不会冒充完整。"""
    paths.atomic_write(dest, data)


def _atomic_save(dest: Path, vecs: np.ndarray) -> None:
    # np.save 对不以 .npy 结尾的路径会自作主张补 .npy，给它文件句柄才老实；
    # 临时名带 pid + tid 并在 finally 清理未替换残留（与 paths.atomic_write 同口径）。
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}_{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as f:
            np.save(f, vecs)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def has_index(
    index_dir: Path,
    anime: str,
    season: int | None,
    episode: int,
    *,
    sp: int | None = None,
) -> bool:
    """一集的索引是否**完整在盘**：普通集需 .json 与 .npy 成对存在；SP 原声字幕索引只需 .json。

    崩溃可能把两段写拆开（npy 在、json 缺）。只看 npy 会把半份索引当
    「已索引」跳过重建，而加载层按 .json glob 会静默少这一集——六条数字
    照样全绿、检索池缩水，全程不报错（2026-08-16 审计 2-1）。
    phase0 的跳过判据必须走这里，不许直连 `.npy` 存在性。
    """
    if sp is not None:
        return (index_dir / f"{anime}_{sp_key(sp)}.json").exists()
    assert season is not None
    stem = f"{anime}_{ep_key(season, episode)}"
    return (index_dir / f"{stem}.json").exists() and (index_dir / f"{stem}.npy").exists()


def build(
    sub_path: Path,
    anime: str,
    season: int | None,
    episode: int,
    out_dir: Path,
    model_name: str | None = None,
    *,
    sp: int | None = None,
) -> int:
    """建字幕索引：普通番剧/电影集生成 `.json` + `.npy`；`sp` 路径生成 `<番>_SPxx.json` 供原声段烧录字幕。"""
    if sp is not None:
        if isinstance(sp, bool) or not isinstance(sp, int) or sp < 1 or sp > SP_MAX:
            raise SystemExit(f"FAIL --sp 必须是 1–{SP_MAX} 的正整数，实得 {sp!r}")
        units = parse(sub_path, anime, None, sp)
        if not units:
            raise SystemExit(f"FAIL 未从 {sub_path} 解析出任何台词，检查文件格式")
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = f"{anime}_{sp_key(sp)}"
        _atomic_write(
            out_dir / f"{stem}.json",
            json.dumps(
                {
                    "meta": {
                        "kind": "sp_cues",
                        "window": WINDOW,
                        "built_at": date.today().isoformat(),
                    },
                    "units": [asdict(u) for u in units],
                },
                ensure_ascii=False,
            ),
        )
        return len(units)

    if season is None:
        raise SystemExit("FAIL 普通集建索引必须提供 season 与 episode")
    units = parse(sub_path, anime, season, episode)
    if not units:
        raise SystemExit(f"FAIL 未从 {sub_path} 解析出任何台词，检查文件格式")

    mid, _ = resolve_model(anime, model_name)
    vecs = embed([u.text for u in units], model_name=mid)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{anime}_{ep_key(season, episode)}"
    _atomic_save(out_dir / f"{stem}.npy", vecs)
    _atomic_write(
        out_dir / f"{stem}.json",
        json.dumps(
            {"meta": meta(int(vecs.shape[1]), model_name=mid),
             "units": [asdict(u) for u in units]},
            ensure_ascii=False,
        ),
    )
    return len(units)


def _candidate_index_files(index_dir: Path, allow: set[str] | None) -> list[Path]:
    """按番名前缀 `<番>_*.json` 预筛索引文件，避免全目录遍历解析他番 JSON。

    实测 189 个索引文件（10.9 MB）加载单番由 346 ms 降至 10 ms。对番名做 `glob.escape`
    避免含 `[ ] * ?` 的番名漏匹配；`allow` 中只要任意一部番前缀命中为空（如非规范命名的
    历史/测试夹具），立即回退全目录 `*.json` 扫描，防止跨番混剪时静默丢弃整部番；
    下游仍按 `units[0]["anime"]` 二次核验。
    """
    if allow is None:
        return sorted(index_dir.glob("*.json"))
    matched: set[Path] = set()
    for a in allow:
        hits = list(index_dir.glob(f"{glob.escape(a)}_*.json"))
        if not hits:
            return sorted(index_dir.glob("*.json"))
        matched.update(hits)
    return sorted(matched)


def _resolve_load_model(
    anime: str | list[str] | None, model_name: str | None
) -> str:
    if model_name:
        return model_name
    if isinstance(anime, str):
        return resolve_model(anime)[0]
    if isinstance(anime, list):
        models = {a: resolve_model(a)[0] for a in anime}
        uniq = set(models.values())
        if len(uniq) > 1:
            detail = "、".join(f"{a}={m}" for a, m in models.items())
            raise SystemExit(
                f"FAIL 跨池联合加载混用了不同字幕向量模型（{detail}）。\n"
                f"     不同模型的向量空间不可比，禁止混检——统一各池模型并重建索引"
            )
        return next(iter(uniq)) if uniq else resolve_model(None)[0]
    return resolve_model(None)[0]


def load_all(
    index_dir: Path,
    anime: str | list[str] | None = None,
    model_name: str | None = None,
) -> tuple[np.ndarray, list[Unit]]:
    """加载分集索引。这个量级（万级）暴力余弦即可，无需向量库。

    **给了 `anime` 就只加载那一部（或列表里的那几部）。** 索引目录是全局的，一台机器上做几部番时
    所有 `.npy` 都堆在一起；不过滤就会跨番命中——而下游 `clips.candidate` 拿
    `S02E02` 这样的键去当前番的片源表里查文件，**命中别的番会解析成本番的同季同集，
    切出完全不相干的画面且不报错**。2026-07-29 审计时发现，当时只有一部番所以没暴露。

    `anime` 传列表是跨番混剪（2026-09-06）：联合加载多部番的索引，Unit 自带
    anime 字段，下游按它归属到各自的片源表——跨番命中在这里是**显式要的功能**，
    归属正确性由 candidate 的 anime 字段校验与片源复合键保证。

    过滤放在加载这一层，不放在检索之后：同一个 `.npy` 里的单元同属一部番，
    整个文件跳过比逐条筛便宜，也不会让 `vecs` 和 `units` 的下标错位。

    **先按番过滤、再做元信息校验**（2026-08-16 审计 2-8）：`_check` 对旧格式/
    换模型的文件直接 SystemExit，而索引目录是全局的——别的番有一个坏文件，
    当前番的检索就被拦死，报错还指向别人的文件。番归属从文件名前缀和
    units[0] 都能看出来，不值得为它跑整套校验。
    """
    allow = None if anime is None else ({anime} if isinstance(anime, str) else set(anime))
    target_model = _resolve_load_model(anime, model_name)
    rev = paths.model_revision(target_model)
    vecs, units = [], []
    seen_dim: int | None = None
    for meta_path in _candidate_index_files(index_dir, allow):
        vec_path = meta_path.with_suffix(".npy")
        if not vec_path.exists():
            continue
        d = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(d, dict) and d.get("meta", {}).get("kind") == "sp_cues":
            continue
        rows_peek = d if isinstance(d, list) else d.get("units", [])
        if allow is not None and (not rows_peek or rows_peek[0].get("anime") not in allow):
            continue
        v = np.load(vec_path)
        if v.ndim != 2:
            raise SystemExit(
                f"FAIL {vec_path.name} 向量形状异常：{v.shape}（应为二维矩阵），重建该集索引"
            )
        rows = _check(
            d, meta_path, rev=rev, expected_model=target_model, actual_dim=int(v.shape[1])
        )
        if v.shape[0] != len(rows):
            # 多半是重建时在 .npy 与 .json 两步写之间被打断：两份文件都在、成对判据放行，而下标从这一集起整体错位，检索命中会静默指向别的台词 / 镜头
            raise SystemExit(
                f"FAIL {vec_path.name} 有 {v.shape[0]} 条向量，{meta_path.name} 有 {len(rows)} 条台词，对不上。\n"
                f"     多半是重建这一集时在两步写之间被打断。重建这一集：\n"
                f"     python -m pipeline.ingest phase0 <该集 mkv> --anime <番> --season <N> --reindex")
        if seen_dim is not None and int(v.shape[1]) != seen_dim:
            raise SystemExit(
                f"FAIL {vec_path.name} 向量维度为 {v.shape[1]}，与同池前序索引维度 {seen_dim} 不一致，禁止混空间"
            )
        seen_dim = int(v.shape[1])
        vecs.append(v)
        units.extend(Unit(**r) for r in rows)
    if not vecs:
        if isinstance(anime, list):
            where = f"{index_dir} 下没有《{'、'.join(anime)}》的"
        else:
            where = f"{index_dir} 下" + (f"没有《{anime}》的" if anime else "没有")
        raise SystemExit(f"FAIL {where}索引，先跑 build")
    return np.vstack(vecs), units


_UNSET = object()


def _check(
    d,
    path: Path,
    rev: str | None | object = _UNSET,
    *,
    expected_model: str | None = None,
    actual_dim: int | None = None,
) -> list[dict]:
    """校验元信息并取出台词单元。**对不上直接失败，不许继续。**

    旧格式（裸列表，没有模型身份）也在这里拦下：它建的时候用的什么模型无从得知，
    而拿 bge-base 的查询去打一份 bge-small 建的索引不会报错，只会静默地变差。
    """
    if isinstance(d, list):
        raise SystemExit(
            f"FAIL {path.name} 是旧格式索引（没有模型身份）。\n"
            f"     2026-08-03 起索引必须自描述模型身份，否则同维度换模型不会崩、只会静默出错。\n"
            f"     重建（已登记的集免跑 verify，只重算向量）：\n"
            f"     python -m pipeline.ingest phase0 <该季所有 mkv> --anime <番> --season <N> --reindex")
    m = d.get("meta", {})
    target_model = expected_model or MODEL_NAME
    if m.get("model_id") != target_model:
        raise SystemExit(
            f"FAIL {path.name} 建索引时用的是 {m.get('model_id')}，当前是 {target_model}。\n"
            f"     两个模型的向量空间不可比，重建索引再用")
    meta_dim = m.get("dim")
    spec_dim = model_expected_dim(target_model)
    if meta_dim is not None:
        if spec_dim is not None and int(meta_dim) != spec_dim:
            raise SystemExit(
                f"FAIL {path.name} 声明模型 {target_model} 但维度为 {meta_dim}（应为 {spec_dim}），\n"
                f"     向量维度与模型规格不符，禁止混空间，请重建索引")
        if actual_dim is not None and int(meta_dim) != int(actual_dim):
            raise SystemExit(
                f"FAIL {path.name} 元信息声明维度 {meta_dim}，但 .npy 实际维度为 {actual_dim}，\n"
                f"     向量与元信息不一致，禁止混空间，请重建索引")
    elif actual_dim is not None and spec_dim is not None and int(actual_dim) != spec_dim:
        raise SystemExit(
            f"FAIL {path.name} 缺 dim 元信息且 .npy 实际维度为 {actual_dim}"
            f"（模型 {target_model} 应为 {spec_dim}），禁止混空间，请重建索引")
    if "query_prefix" in m and m.get("query_prefix") != model_query_prefix(target_model):
        raise SystemExit(
            f"FAIL {path.name} 的查询前缀 {m.get('query_prefix')!r} 与当前模型 {target_model} "
            f"约定 {model_query_prefix(target_model)!r} 不一致，禁止混空间，请重建索引")
    cur_rev = paths.model_revision(target_model) if rev is _UNSET else rev
    if cur_rev and m.get("revision") and m["revision"] != cur_rev:
        raise SystemExit(
            f"FAIL {path.name} 的模型版本是 {m['revision'][:12]}，本机缓存的是 {cur_rev[:12]}。\n"
            f"     换 backbone 常常不改维度，分数照样算得出来，所以这里必须硬失败。重建索引")
    return d["units"]


def load_units(index_dir: Path, anime: str) -> list[Unit]:
    """只加载单元（不读 .npy 向量）。时间网格这类纯时间分析不需要嵌入。

    与 load_all 同一份文件、同一个番过滤规矩，但不跑 _check——
    那套校验管的是「向量与当前模型兼不兼容」，这里根本不碰向量。
    """
    units: list[Unit] = []
    for meta_path in _candidate_index_files(index_dir, {anime}):
        if not meta_path.with_suffix(".npy").exists():
            continue
        d = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(d, dict) and d.get("meta", {}).get("kind") == "sp_cues":
            continue
        rows = d if isinstance(d, list) else d.get("units", [])
        if not rows or rows[0].get("anime") != anime:
            continue
        units.extend(Unit(**r) for r in rows)
    if not units:
        raise SystemExit(f"FAIL {index_dir} 下没有《{anime}》的索引，先跑 build")
    return units


def search(
    query: str, vecs: np.ndarray, units: list[Unit], k: int = 5,
    season: int | None = None, episode: int | None = None,
    model_name: str | None = None,
) -> list[tuple[float, Unit]]:
    """检索台词单元。`season`/`episode` 给任一就**只在该集内打分**（ADR-0004）。

    集号是剧情知识（「先根据剧情锁定季和集」），比语义分更强——跨季/跨集的高分
    会顶掉正确画面（2026-08-09 实证：段 19 正确的 S01E08 0.653 输给跨季 S04E05
    0.506）。所以集约束必须进打分这一步，不是检索之后过滤。

    season/episode 必须成对给（S2E07 和 S1E07 同时存在，只给一个没有意义）。
    返回的是 (分, unit) 对，掩码下标不泄露，天然安全。
    """
    if (season is None) != (episode is None):
        raise SystemExit("FAIL search 的 season/episode 必须成对给（或都不给）")
    if model_name is None:
        q = embed([query], is_query=True)[0]
    else:
        q = embed([query], is_query=True, model_name=model_name)[0]
    if season is not None:
        mask = [u.season == season and u.episode == episode for u in units]
        vecs = vecs[mask]
        units = [u for u, m in zip(units, mask) if m]
        if not units:
            return []                     # 该集一个单元都没有，空结果走降级链
    scores = vecs @ q  # 已归一化，点积即余弦
    top = np.argsort(-scores)[:k]
    return [(float(scores[i]), units[i]) for i in top]


def _fmt(t: float) -> str:
    m, s = divmod(t, 60)
    return f"{int(m):02d}:{s:05.2f}"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="索引一个字幕文件（普通集需 --episode，SP 原声字幕用 --sp）")
    b.add_argument("subtitle", type=Path)
    b.add_argument("--anime", required=True)
    b.add_argument("--season", type=int, default=1)
    b.add_argument("--episode", type=int, default=None)
    b.add_argument(
        "--sp", type=int, default=None,
        help="SP 特典/采访编号（落盘 <番>_SPxx.json 供原声段字幕使用，不进入主池向量检索）",
    )
    b.add_argument("--index-dir", type=Path, default=INDEX_DIR)
    b.add_argument("--model", default=None, help="向量模型 ID（如 BAAI/bge-m3；默认按配置或 bge-base-zh-v1.5）")

    s = sub.add_parser("search", help="语义检索")
    s.add_argument("query")
    s.add_argument("-k", type=int, default=5)
    s.add_argument("--anime", help="只搜这一部；不给则搜索引目录里的全部")
    s.add_argument("--index-dir", type=Path, default=INDEX_DIR)
    s.add_argument("--model", default=None, help="向量模型 ID（须与该池建索引时所用模型一致）")

    a = ap.parse_args()
    paths.require_data()      # build 会 mkdir 索引目录，缺 data/ 必须当场报错（审计 2-17）
    if a.cmd == "build":
        if (a.sp is None) == (a.episode is None):
            raise SystemExit("FAIL build 必须指定 --episode 或 --sp 之一（二选一互斥）")
        if a.sp is not None:
            n = build(a.subtitle, a.anime, None, a.sp, a.index_dir, sp=a.sp)
            print(f"OK 索引 {n} 个 SP 字幕单元 → {a.index_dir / f'{a.anime}_{sp_key(a.sp)}.json'}")
        else:
            n = build(a.subtitle, a.anime, a.season, a.episode, a.index_dir, model_name=a.model)
            print(f"OK 索引 {n} 个单元 → {a.index_dir}")
    else:
        mid = _resolve_load_model(a.anime, a.model)
        vecs, units = load_all(a.index_dir, a.anime, model_name=mid)
        for score, u in search(a.query, vecs, units, a.k, model_name=mid):
            print(
                f"{score:.3f}  {u.anime} {ep_key(u.season, u.episode)} "
                f"{_fmt(u.start)}-{_fmt(u.end)}  {u.text}"
            )


# 跨模块公开契约（供 ingest / timeline / clips 复用；转发以兼容既有测试 monkeypatch）
clean_text = _clean
fmt_timestamp = _fmt


def resolve_load_model(*args, **kwargs):
    return _resolve_load_model(*args, **kwargs)


if __name__ == "__main__":
    main()
