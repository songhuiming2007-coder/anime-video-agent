"""口播稿机检。

write-script 的自检清单里可判定的那部分，交稿前跑，不靠 agent 自觉。
主观项（张力立不立得住、公道话像不像反方）机器判不了，仍需人看。

    python -m pipeline.check_script <稿件.md>
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import statistics
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import bgm, paths
from .keys import EP_NUM_LOOSE, SP_NUM_LOOSE, key_sort, normalize_key, sp_key
from .script_fields import (
    DEFAULT_VOICE,
    SEGMENT_BLOCK_RE,
    find_single_line_fields,
    load_effective_voice_cfg,
    parse_pause_value,
    parse_voice_cpm_map,
    validate_voice_entry,
)

# 中文口播字/分钟，供章节顶栏预估宽度等粗算用。**真实时长一律以 03-audio/manifest.json 为准。**
CPM = paths.conf("script.cpm", 380)
MIN_ANCHOR = paths.conf("script.min_anchors", 3)   # 剧情锚点下限：带画面集号字段的段落数

# 七种题材（见 skills/write-script §0）。`类型` 行允许带括号备注
# （「人物志（经历+点评，编年体）」），按关键词匹配主词，不在七种里就返回空串。
GENRES = ("人物志", "剧情回顾", "杂谈", "盘点", "共鸣", "纪录片", "拉片视听")
TOPIC_FIELDS = re.compile(r"^[ \t]*(类型|模式)[ \t]*[:：][ \t]*(.+)", re.M)


def episode_genre(script_path: Path) -> tuple[str, str]:
    """这一期的（类型，模式），从 `01-topic.md` 读。

    类型只对杂谈有区分意义（驳论/立论/吐槽各自判据不同），其余题材不区分模式。
    读不到文件或字段，返回 ("", "")——软失败，不报错，调用方退回通用提示。
    2026-08-09 改：主观项提示原先焊死「张力、公道话」，人物志/剧情回顾/共鸣
    根本没有这两个字段，提示每期都念错题——机检在证伪，提示却在逼人去查
    本期不存在的东西。
    """
    topic = script_path.parent / "01-topic.md"
    if not topic.exists():
        return "", ""
    genre = mode = ""
    for key, value in TOPIC_FIELDS.findall(topic.read_text(encoding="utf-8")):
        value = value.strip()
        if key == "类型":
            genre = next((g for g in GENRES if g in value), "")
        elif key == "模式":
            mode = value
    return genre, mode


def subjective_hint(genre: str, mode: str) -> str:
    """机检末尾的主观项提示。判据按题材来，见 write-script 第 4、9 节——机检只证伪，
    主观项立不立得住留给人看，所以提示必须对得上这一期的题材，否则就成了逼人去查
    本期不存在的东西。"""
    common = "骨架是否与上一期不同"
    if genre == "杂谈":
        if mode == "吐槽":
            return f"吐槽不吃张力/公道话判据；{common}。"
        if mode == "立论":
            return f"疑点真说不通、每段有具体剧情+原台词当证据、标了推测和真缺点；{common}。"
        return f"靶子是真听过的说法、论据回答不这样会怎样/为什么不是别的原因、公道话像不像反方；{common}。"
    if genre == "人物志":
        return f"有没有给角色安论点（刻意找张力=哗众取宠）、点评是否贴着当下这一幕；{common}。"
    if genre == "剧情回顾":
        return f"因果链讲没讲清、是不是时间线流水账、结尾是否回环/一句判断/悬念；{common}。"
    if genre == "盘点":
        return f"标准立没立住、每段落点是不是观众、篇幅是否不平均；{common}。"
    if genre == "共鸣":
        return f"有没有归纳道理、情感是否靠形容词堆、结尾落没落具体东西；{common}。"
    if genre == "纪录片":
        return f"实证段是否死死咬住 01-hero-shots 物证、思辨段是否留出意象留白、是否有为了凑镜头而强行错配画面的妥协段落（无物证必须停下来调 acquire 补料）；{common}。"
    if genre == "拉片视听":
        return f"视听与调度术语是否落回具体镜头与叙事功能（而非剧情复述或术语堆砌）、分析段是否落准时间码锚点、声画/对白拆解是否恰当使用原声段与跨片角标；{common}。"
    return f"{common}、篇幅有没有平均分配。"

LONG_SENT_LEN = 45
BREATH_SPLIT = re.compile(r"[，,、；;：:。！？…—\s]+")

#: `## 段落 N` 块的正文区间：到下一个 `## 段落`/`## 音乐段`/`## 章节`/`### 子节` 标题或文尾。
#: 音乐段嵌在段落之间，不把 `## 音乐段` 当边界的话，试听块里的字段（`画面:`/未来的 `复用:` 等）
#: 会被并进前一段落的块里——那块的 `复用:` 就变成「本段锚点里找不到」的错配（D137 试听块放行口）。
_SEGMENT_BLOCK = SEGMENT_BLOCK_RE


_REPO_VOICE_EXAMPLE = paths.CONFIG / "voice.example.json"


def _voice_cfg_path() -> Path:
    """优先读本机 `config/voice.json`；fresh clone / CI 未建时回退受控词表模板 `voice.example.json`。"""
    cfg = paths.CONFIG / "voice.json"
    if cfg.is_file():
        return cfg
    example = paths.CONFIG / "voice.example.json"
    if example.is_file():
        return example
    return cfg


def _load_voice_cfg() -> dict:
    """读取 voice 配置（自动合并可选 `voice.cloud.json` 的 `voices`；配置文件损坏显式报错不静默吞错）。"""
    return load_effective_voice_cfg(paths.CONFIG, fallback_example=_REPO_VOICE_EXAMPLE, strict=True)


VISUAL = re.compile(r"(中景|近景|远景|全景|特写|逆光|镜头|构图|俯拍|仰拍|机位)")
# 片尾套话。它是固定收尾、不承担内容，不占正文段数——
# 留着供 `段落数` 统计口径一致（另计片尾 1 段）。
OUTRO = re.compile(r"(下期再见|下期见|就到这里|我们下期|感谢观看|拜拜)")
@dataclass
class Check:
    name: str
    ok: bool
    detail: str


# D104：写稿模型给拿不准的地方加的待办标记。标记加得对，但 02.5 照样能批准封板——
# supercell 卷一第一期批准时稿里还有 5 处【待核】、1 处【待你定】，其中一处是错的。
# 机检与 02.5 批准用同一个扫描，口径一致。
PENDING_MARK = re.compile(r"【(?:待核|待你定)[^】\n]*】?")


def pending_marks(text: str) -> list[tuple[str, str]]:
    """稿里没处理完的【待核】【待你定】→ [(段落号或「段外」, 标记原文前 30 字)]。"""
    out: list[tuple[str, str]] = []
    label = "段外"
    for line in text.splitlines():
        h = re.match(r"^##\s*段落\s*(\S+)", line)
        if h:
            label = h.group(1)
            continue
        if re.match(r"^#{1,2}\s", line):   # 其他一二级标题（引用核对区等）出了段落；### 仍算段内
            label = "段外"
        out.extend((label, m.group(0)[:30]) for m in PENDING_MARK.finditer(line))
    return out


def pending_marks_summary(marks: list[tuple[str, str]], limit: int = 5) -> str:
    shown = "；".join(f"{'段外' if l == '段外' else '段' + l}：{s}" for l, s in marks[:limit])
    return f"{len(marks)} 处：{shown}" + ("……" if len(marks) > limit else "")


def parse(text: str) -> tuple[list[str], list[str], list[str]]:
    vo = re.findall(r"^配音[：:]\s*(.+)$", text, re.M)
    q = re.findall(r"^\s*查询[：:]\s*(.+)$", text, re.M)
    alt = re.findall(r"^\s*备选[：:]\s*(.+)$", text, re.M)
    return vo, q, alt


def parse_episodes(text: str) -> list[tuple[str, str]]:
    """段落块内的 `集:` 字段 → [(段落号, 原文)]（ADR-0004）。

    **必须按块切。** 引用核对区里写「S01E01 21:21」是逐字引语的自查记录，
    不是检索约束，全文抓会把「21:21」之类整行当集号。切块口径与
    `clips.parse_shots` 一致：`## 段落 N` 到下一个标题之间。
    """
    out = []
    for m in _SEGMENT_BLOCK.finditer(text):
        ep = re.search(r"^\s*集[：:]\s*(.+)$", m.group(2), re.M)
        if ep:
            out.append((m.group(1), ep.group(1).strip()))
    return out


def _norm_ep(raw: str) -> str | None:
    """集号归一化为 `SxxEyy` / `SxxEyyy` / `SPxx`（特典）规范形。允许带语义后缀如 `SP41-ninelie`。"""
    return normalize_key(raw)


# 锚点时间码（ADR-0008，2026-08-27 加；2026-09-06 加可选番名前缀支持跨番；
# 2026-09-07 加 SP 特典集号，ADR-0010 决策二；支持 SP 带语义后缀如 SP41-ninelie）。
# 与 clips._ANCHOR 同口径：`S01E01 17:50` 或区间 `S01E01 17:50-18:20`，跨番
# `罪恶王冠 S01E01 17:50`，特典 `EGOIST SP01 108:45`；分钟允许三位（剧场版 96:08），
# 秒两位、允许小数秒。两处各自维护（与 配音/查询 字段的三处同口径先例一致），
# 改一处必须同步另一处。组号全部具名：anime/season/episode/sp/m0/s0/m1/s1。
ANCHOR_TC = re.compile(
    rf"^(?:(?P<anime>.+?)\s+)?"
    rf"(?:S(?P<season>\d{{1,2}})E(?P<episode>{EP_NUM_LOOSE})|SP(?P<sp>{SP_NUM_LOOSE})(?:[-_][^\s:]+)?)\s+"
    rf"(?P<m0>\d{{1,3}}):(?P<s0>\d{{2}}(?:\.\d+)?)"
    rf"(?:\s*[-–~～]\s*(?P<m1>\d{{1,3}}):(?P<s1>\d{{2}}(?:\.\d+)?))?$", re.I)

# 与 clips._ANCHOR_FIELD 同口径（2026-09-07 单段多锚点）：`锚点:` 行后续的
# 缩进行都是锚点列表的一部分，直到下一个已知字段、空行或段落块尾。
_ANCHOR_FIELD = re.compile(
    r"^\s*锚点[：:][ \t]*([^\n]+(?:\n[ \t]+(?!\s*(?:查询|备选|人物|场景|集|画面|画外音画面|锚点|复用|角标|头衔|来源|原声字幕|淡入出)[：:])[^\n]*)*)",
    re.M)


def _anchor_items(raw_field: str) -> list[str]:
    """锚点字段原文 → 条目列表：逗号（半/全角）与续行都是分隔符（同 clips）。"""
    return [x.strip()
            for line in raw_field.splitlines()
            for x in re.split(r"[,，]", line)
            if x.strip()]


def _patch_pool_name(episode: Path) -> str | None:
    """本期补丁池名（`04-patch/pool.json` 的 `pool` 字段），没有补丁池返回 None（D84 PR-B）。

    只读名字、不做完整性自校验：前缀校验只需要知道「这个名字是不是本期补丁池」，
    池子坏没坏由「锚点指向素材」那一项经 `ingest_patch.load_pool` 判（坏了就报跳过不可判定）。
    """
    try:
        return json.loads((episode / "04-patch" / "pool.json").read_text(encoding="utf-8")).get("pool")
    except (OSError, ValueError, AttributeError):
        return None


def _patch_sources(episode: Path) -> dict:
    """补丁池的 `{SPxx: {path, duration, …}}`；池坏了照 `load_pool` 原样 SystemExit。

    与 clips 同一入口（`ingest_patch.load_pool`），两边对「补丁池里有什么」口径一致。
    """
    from . import ingest_patch  # 延迟 import：只在锚点真指向补丁池时才需要（它拖 numpy）
    pool = ingest_patch.load_pool(episode)
    if pool is None:
        raise SystemExit(f"FAIL {episode.name} 没有补丁池（缺 04-patch/）")
    return {k: v for k, v in pool["sources"].items() if isinstance(k, str)}


#: 同一张图片微动 SP 在一个企划（不属于企划的期就是本期）全部成片里最多出现几次（2026-10-17 人定）。
STILL_SP_MAX = 2

#: 人定超限复用（2026-10-20 人定，D126）：段落画面块的 `复用:` 列出本段超出 STILL_SP_MAX 仍要用的
#: 图片微动 SP，逗号分隔，括号里写理由，如 `复用: supercell SP70（人定：唯一物证）`。
#: 用途是唯一物证在后续卷回扣时不必降级成更弱的画面；由人决定写，机检照样计数，只放行带声明的超出次数，
#: 并把每处声明列在结果里给 02.5 的人看。
#: 视频 SP 的声明带起点时间码（D137），如 `复用: supercell SP12 00:20（理由）`，只放行本段从这个时间起的那个锚点。
_REUSE_FIELD = re.compile(r"^\s*复用[：:][ \t]*(.+)$", re.M)
_REUSE_ITEM = re.compile(
    rf"(?:(?P<anime>.+?)\s+)?SP(?P<sp>{SP_NUM_LOOSE})(?:\s+(?P<m>\d{{1,3}}):(?P<s>\d{{2}}(?:\.\d+)?))?", re.I)

#: 视频 SP（MV、Live，`_is_still` 为假）同一处画面的上限（2026-10-24 人定，D137）：以每个锚点的起点为中心、
#: 前后各 VIDEO_SP_WINDOW_S 秒之内（含边界），同一 SP 的锚点（含它自己）在企划所有卷合计至多 VIDEO_SP_MAX 个。
#: 人在「任意 10 秒窗口」与「每个锚点前后 ±10 秒」两种算法里选了后者，所以 0 s、9 s、18 s 三处也算超。
#: 按片段数计，同段写两遍记两次；区间锚点按起点算。超出的次数落在带时间码 `复用:` 声明的段才放行。
VIDEO_SP_MAX = 2
VIDEO_SP_WINDOW_S = 10.0


def _reuse_items(block: str) -> list[str]:
    """一个块内 `复用:` 行的条目原文列表；括号里的理由去掉。供段落块与音乐段块共用。"""
    out: list[str] = []
    for f in _REUSE_FIELD.finditer(block):
        raw = re.sub(r"[（(][^）)]*[）)]", "", f.group(1))
        out.extend(x.strip() for x in re.split(r"[,，、]", raw) if x.strip())
    return out


def parse_reuse(text: str) -> dict[str, list[str]]:
    """每个段落块的 `复用:` 条目 → {段落号: [条目原文, …]}。切块口径同 parse_anchors。"""
    out: dict[str, list[str]] = {}
    for m in _SEGMENT_BLOCK.finditer(text):
        items = _reuse_items(m.group(2))
        if items:
            out.setdefault(m.group(1), []).extend(items)
    return out


def parse_music_reuse(text: str) -> dict[str, list[str]]:
    """每个音乐段块的 `复用:` 条目 → {「音乐段 Mx」: [条目原文, …]}（D137 补的人定放行口）。

    切块口径同 parse_script_music：`## 音乐段 Mx`（标题行，label 只取首个词）到下一个
    `## 段落`/`## 音乐段` 标题或文尾。试听块 `画面: 同源` 没有自己的 `锚点:`，
    人定复用声明改挂在试听块上，以它的 `源片原声:`/`画面:` 起点作「本处」锚点等价物。
    """
    out: dict[str, list[str]] = {}
    heads = list(re.finditer(r"^##\s*音乐段\s*([^\s·:：]+)", text, re.M))
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        nxt = re.search(r"^##\s*段落", text[m.end():end], re.M)
        body = text[m.end():m.end() + nxt.start()] if nxt else text[m.end():end]
        items = _reuse_items(body)
        if items:
            out.setdefault(f"音乐段 {m.group(1)}", []).extend(items)
    return out


def _is_still(src: dict) -> bool:
    """图片微动素材。与 `clips._is_micro` 同口径：显式 `still` 标（D84 起转图登记），
    或没标的老池按片长 ≤ 8 s 认（EGOIST 池的微动图都没有标）。"""
    return bool(src.get("still")) or src.get("duration", 999) <= 8.0


@dataclass
class StillUses:
    """一期稿件里图片微动 SP 的用法。`uses`：{(池, SPxx): [段号, …]}；`reuse`：{(池, SPxx): {段号}}，
    人定超限复用的声明；`bad_reuse`：本期声明写错的（格式不对，或本段没锚这张图片微动 SP）；
    `unavailable`：读不到的池（报错原文）。"""
    uses: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    reuse: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    bad_reuse: list[str] = field(default_factory=list)
    unavailable: list[str] = field(default_factory=list)
    #: D137：视频 SP 的锚点 {(池, SPxx): [(段号, 起点秒), …]}、带时间码的声明 {(池, SPxx): {(段号, 起点秒)}}、
    #: 写错的视频 SP 声明（没带时间码，或本段没有从这个时间起的锚点）
    video: dict[tuple[str, str], list[tuple[str, float]]] = field(default_factory=dict)
    video_reuse: dict[tuple[str, str], set[tuple[str, float]]] = field(default_factory=dict)
    bad_video_reuse: list[str] = field(default_factory=list)
    #: D142：试听块 `画面:`（及音画同源块的源片）占用的视频 SP 区间 {(池, SPxx): [(「音乐段 Mx」, 起, 止), …]}
    video_spans: dict[tuple[str, str], list[tuple[str, float, float]]] = field(default_factory=dict)
    #: D137 补充：试听块自身写的人定复用声明 {(池, SPxx): {(「音乐段 Mx」, 源片起点秒)}}。
    #: 与 video_reuse 分开存是因为它的覆盖范围是「本块连放的整个区间」，判定在簇那侧按区间放行。
    video_span_reuse: dict[tuple[str, str], set[tuple[str, float]]] = field(default_factory=dict)


def still_sp_uses(episode: Path) -> StillUses:
    """本期 `02-script.md` 引用图片微动 SP 的锚点条目与 `复用:` 声明。

    一个锚点条目排出一个片段，所以条目数就是片段数；同一段写两遍记两次。
    格式不对、池名不在番表、未入库的条目不在这里计，它们由「锚点格式」「锚点指向素材」两项报。
    池的归属与「锚点指向素材」一致：SP 锚点没写池名归企划池；`复用:` 条目同一口径。
    试听块的 `画面: <池> SPxx mm:ss` 从起点连放整段音乐（D142）：指向图片微动 SP 记一次，
    指向视频 SP 记为区间 [起点, 起点 + 音乐长度]，素材不够长放慢铺满时截到源片末尾。
    """
    out = StillUses()
    f = episode / "02-script.md"
    if not f.exists():
        return out
    animes = bgm.animes_of(episode)
    if not animes:
        return out
    anime_main, main_plan = animes[0], bgm.anime_of(episode)
    patch_name = _patch_pool_name(episode)
    allowed = set(animes) | {x for x in (main_plan, patch_name) if x}
    uses = out.uses
    unavailable = out.unavailable
    cache: dict[str, dict | None] = {}
    text = f.read_text(encoding="utf-8")

    def source(m: re.Match) -> tuple[tuple[str, str], dict | None]:
        pool = (m.group("anime") or "").strip() or main_plan or anime_main
        key = (pool, f"SP{int(m.group('sp')):02d}")
        if pool not in allowed:
            return key, None
        if pool not in cache:
            try:
                if patch_name and pool == patch_name:
                    cache[pool] = _patch_sources(episode)
                else:
                    from . import ingest  # 延迟 import：与「锚点指向素材」同规矩
                    cache[pool] = ingest.load_sources(pool)
            except SystemExit as e:
                cache[pool] = None
                unavailable.append(f"{episode.name}：{e}")
        return key, (cache[pool] or {}).get(key[1])

    for label, raw in parse_anchors(text):
        if not raw or raw.startswith("无"):
            continue
        for item in _anchor_items(raw):
            m = ANCHOR_TC.fullmatch(item)
            if not m or m.group("sp") is None:
                continue
            key, src = source(m)
            if src and _is_still(src):
                uses.setdefault(key, []).append(label)
            elif src:
                start = int(m.group("m0")) * 60 + float(m.group("s0"))
                out.video.setdefault(key, []).append((label, start))
    for label, m, start, dur in _music_sp_visuals(episode, f, unavailable):
        key, src = source(m)
        if src and _is_still(src):
            uses.setdefault(key, []).append(label)
        elif src:
            end = min(start + dur, float(src.get("duration") or start + dur))
            out.video_spans.setdefault(key, []).append((label, start, end))
    for label, items in parse_reuse(text).items():
        for item in items:
            m = _REUSE_ITEM.fullmatch(item)
            if not m:
                out.bad_reuse.append(f"段{label} 复用条目「{item}」格式不对"
                                     "（写 `<池> SPxx`，视频 SP 带起点 `<池> SPxx mm:ss`）")
                continue
            key = ((m.group("anime") or "").strip() or main_plan or anime_main, f"SP{int(m.group('sp')):02d}")
            in_video = [s for l, s in out.video.get(key, []) if l == label]
            if m.group("m") is not None:
                start = int(m.group("m")) * 60 + float(m.group("s"))
                hit = [s for s in in_video if abs(s - start) < 0.01]
                if hit:
                    out.video_reuse.setdefault(key, set()).add((label, hit[0]))
                    continue
                if not in_video and label in uses.get(key, []):
                    out.reuse.setdefault(key, set()).add(label)   # 图片微动 SP 带了时间码：时间码不参与
                    continue
                out.bad_video_reuse.append(f"段{label} 复用 {key[0]} {key[1]} {_mmss(start)}，"
                                           "但本段锚点里没有从这个时间起的片段")
                continue
            if label in uses.get(key, []):
                out.reuse.setdefault(key, set()).add(label)
                continue
            if in_video:
                out.bad_video_reuse.append(f"段{label} 复用 {key[0]} {key[1]} 没写时间码：视频 SP 的复用要指明"
                                           f"哪一处，写 `{key[0]} {key[1]} {_mmss(in_video[0])}（理由）`")
                continue
            out.bad_reuse.append(f"段{label} 复用 {key[0]} {key[1]}，但本段锚点里没有这张图片微动 SP")
    for label, items in parse_music_reuse(text).items():
        spans = {k: [s for l, s, _ in v if l == label] for k, v in out.video_spans.items()}
        for item in items:
            m = _REUSE_ITEM.fullmatch(item)
            if not m:
                out.bad_reuse.append(f"{label} 复用条目「{item}」格式不对"
                                     "（写 `<池> SPxx mm:ss`，mm:ss 是本块源片起点）")
                continue
            key = ((m.group("anime") or "").strip() or main_plan or anime_main, f"SP{int(m.group('sp')):02d}")
            starts = spans.get(key, [])
            if m.group("m") is None:
                if starts:
                    out.bad_video_reuse.append(f"{label} 复用 {key[0]} {key[1]} 没写时间码：试听块的复用要指明"
                                               f"本处源片起点，写 `{key[0]} {key[1]} {_mmss(starts[0])}（理由）`")
                else:
                    out.bad_video_reuse.append(f"{label} 复用 {key[0]} {key[1]}，但本试听块没有占用这段视频 SP")
                continue
            start = int(m.group("m")) * 60 + float(m.group("s"))
            hit = [s for s in starts if abs(s - start) < 0.01]
            if hit:
                out.video_span_reuse.setdefault(key, set()).add((label, hit[0]))
            else:
                out.bad_video_reuse.append(f"{label} 复用 {key[0]} {key[1]} {_mmss(start)}，"
                                           "但本试听块的源片起点不是这个时间")
    return out


def _music_sp_visuals(episode: Path, script: Path, unavailable: list[str]
                      ) -> list[tuple[str, re.Match, float, float]]:
    """试听块里指向 SP 的画面：[(「音乐段 Mx」, `<池> SPxx` 匹配, 源片起点, 连放秒数)]（D142）。

    前景块取 `画面:` 的起点与音乐长度（`音乐:` 没写终点时按曲库全长）；音画同源块取 `源片原声:` 的区间。
    `画面:` 指向番剧集、写「同源」以外的非 SP 来源、没写画面（定格）的不计。音乐段本身写错由
    「音乐段解析」那一项报，这里不重复；曲库查不到时长记进 unavailable（S9 跳过不是通过）。
    """
    from . import music
    try:
        blocks = music.parse_script_music(script)
    except SystemExit:
        return []
    out, tracks = [], None
    for b in blocks:
        if b.bgm_only:
            continue
        label = f"音乐段 {b.label}"
        if b.avsync:
            m = _REUSE_ITEM.fullmatch(b.avsync)
            if m and m.group("m") is None:
                out.append((label, m, b.t0, b.t1 - b.t0))
            continue
        m = _REUSE_ITEM.fullmatch(b.visual or "")
        if not m or m.group("m") is None:
            continue
        t1 = b.t1
        if t1 is None:
            try:
                tracks = tracks or music.load_tracks_multi(episode)
                t1 = music._track_for(b.title, tracks)["dur"]
            except SystemExit as e:
                unavailable.append(f"{episode.name} {label}：{str(e).removeprefix('FAIL ')}")
                continue
        out.append((label, m, int(m.group("m")) * 60 + float(m.group("s")), t1 - b.t0))
    return out


def _where(label: str) -> str:
    """结果里的位置：段落号写「段N」，试听块原样（「音乐段 M1」）。"""
    return label if label.startswith("音乐段") else f"段{label}"


def _mmss(sec: float) -> str:
    m, s = divmod(sec, 60)
    return f"{int(m)}:{s:05.2f}".rstrip("0").rstrip(".") if s % 1 else f"{int(m)}:{int(s):02d}"


def _check_sp_caps(path: Path, add) -> None:
    """企划池 SP 的两项次数上限（图片微动 D126、视频 SP 同一处 D137）：本期与企划其他卷的用法只读一遍。"""
    from . import project
    ep = path.parent
    own = still_sp_uses(ep)
    if not (own.uses or own.video or own.video_spans or own.unavailable or own.bad_reuse
            or own.bad_video_reuse or own.video_span_reuse):
        return
    proj = project.project_of(ep)
    others = [(m.name, still_sp_uses(m)) for m in (project.project_members(proj) if proj else [])
              if m.name != ep.name]
    if own.uses or own.unavailable or own.bad_reuse:
        _check_still_sp_cap(ep, own, others, add)
    if own.video or own.video_spans or own.unavailable or own.bad_video_reuse:
        _check_video_sp_window(ep, own, others, add)


def _check_still_sp_cap(ep: Path, own: StillUses, others: list[tuple[str, StillUses]], add) -> None:
    """图片微动 SP 次数上限：本期用到的每张，连同企划内其他卷的用法合计不超过 STILL_SP_MAX。

    只报本期用到的那几张：别的卷自己超了，由那一卷的机检报。本期没引用图片微动 SP 就不出这一项。
    超出的次数落在带 `复用:` 声明的段（任何一卷）里时放行，声明逐处列在结果里（D126）。
    """
    total = {k: [(ep.name, l) for l in v] for k, v in own.uses.items()}
    declared = {k: {(ep.name, l) for l in v} for k, v in own.reuse.items()}
    unavailable = list(own.unavailable)
    for vol, other in others:
        unavailable += other.unavailable
        for k, v in other.uses.items():
            if k in total:
                total[k].extend((vol, l) for l in v)
        for k, v in other.reuse.items():
            if k in total:
                declared.setdefault(k, set()).update((vol, l) for l in v)
    name = f"图片微动 SP 全企划至多 {STILL_SP_MAX} 次"
    if unavailable:
        add(name, False, f"跳过不可判定：{'；'.join(unavailable[:2])}（S9 跳过不是通过）")
        return
    if own.bad_reuse:
        add(name, False, "；".join(own.bad_reuse[:4])
            + "　`复用:` 只写本段锚点里用到、由人决定超限复用的图片微动 SP")
        return

    def where_text(key: tuple[str, str], where: list[tuple[str, str]]) -> str:
        by_vol: dict[str, list[str]] = {}
        for vol, label in where:
            mark = "〔复用〕" if (vol, label) in declared.get(key, set()) else ""
            by_vol.setdefault(vol, []).append(f"{_where(label)}{mark}")
        return (f"{key[0]} {key[1]} 共 {len(where)} 次（"
                + "；".join(f"{v} {'、'.join(ls)}" for v, ls in by_vol.items()) + "）")

    over = {k: v for k, v in total.items() if len(v) > STILL_SP_MAX}
    failing = {k: v for k, v in over.items()
               if sum(w not in declared.get(k, set()) for w in v) > STILL_SP_MAX}
    if not failing:
        if over:
            add(name, True, f"本期 {len(own.uses)} 张图片微动 SP；超出 {STILL_SP_MAX} 次的都有人定复用声明："
                + "；".join(where_text(k, v) for k, v in sorted(over.items())))
        else:
            add(name, True, f"本期 {len(own.uses)} 张图片微动 SP，合计都不超过 {STILL_SP_MAX} 次")
        return
    msgs = [where_text(k, v) for k, v in sorted(failing.items())]
    add(name, False, "；".join(msgs[:4])
        + f"　同一张图片微动素材在整个企划里最多用 {STILL_SP_MAX} 次（2026-10-17 人定），"
          "多出来的段换别的素材，或由人决定后在该段画面块写 `复用: <池> SPxx（理由）`")


def _check_video_sp_window(ep: Path, own: StillUses, others: list[tuple[str, StillUses]], add) -> None:
    """视频 SP 同一处画面上限（D137）：以本期每个视频 SP 锚点的起点为中心、前后 VIDEO_SP_WINDOW_S 秒内，
    同一 SP 的锚点（含它自己、含企划其他卷）合计不超过 VIDEO_SP_MAX。

    试听块的画面是一段区间（D142）：它的「前后 10 s」从区间起点前 10 s 到终点后 10 s，
    锚点落进去、或别的区间与它相交都算同一处；锚点之间仍按起点相距 ≤ 10 s 算，与 D137 一致。
    只报以本期用法为中心的窗口：别的卷内部超了，由那一卷的机检报。不带声明的用法超过上限才 FAIL，
    带时间码 `复用:` 声明的锚点（任何一卷）放行，逐处列在结果里给 02.5 看。试听块也可写
    `复用: <池> SPxx mm:ss（理由）`（mm:ss 对它源片起点）；它的声明覆盖它连放的整段区间
    （含前后 10 s 窗），落在窗内的同素材用法视为同一处一并放行——「人定保留这段画面」
    而不是某个计数槽位（2026-11-04 人定，T-20261104T085726Z-b95a56）。
    """
    name = f"视频 SP 同一处（前后 {VIDEO_SP_WINDOW_S:g} s）全企划至多 {VIDEO_SP_MAX} 次"
    unavailable = list(own.unavailable) + [u for _, o in others for u in o.unavailable]
    if unavailable:
        add(name, False, f"跳过不可判定：{'；'.join(unavailable[:2])}（S9 跳过不是通过）")
        return
    if own.bad_video_reuse:
        add(name, False, "；".join(own.bad_video_reuse[:4])
            + "　视频 SP 的 `复用:` 写本段锚点里那一处的起点，如 `<池> SPxx 0:20（理由）`")
        return

    def spans(o: StillUses, key: tuple[str, str]) -> list[tuple[str, float, float]]:
        return [(l, s, s) for l, s in o.video.get(key, [])] + o.video_spans.get(key, [])

    # 判定按窗口，报告按簇：同一 SP 相互重叠的超限窗口并成一簇报一次（0/5/15/20 s 是两个窗口、一处画面）
    keep: list[tuple[tuple[str, str], list[tuple[str, str, float, float, bool]]]] = []
    failing: list[tuple[tuple[str, str], list[tuple[str, str, float, float, bool]]]] = []
    for key in sorted(set(own.video) | set(own.video_spans)):
        mine = spans(own, key)
        entries = [(ep.name, l, a, b) for l, a, b in mine]
        entries += [(vol, l, a, b) for vol, o in others for l, a, b in spans(o, key)]
        declared = {(ep.name, l, s, s) for l, s in own.video_reuse.get(key, set())}
        declared |= {(vol, l, s, s) for vol, o in others for l, s in o.video_reuse.get(key, set())}
        # 试听块的人定复用：它声明的源片起点对应一段连放区间，把落在该区间前后 10 s 窗内的
        # 同素材用法（含它自己、含别的锚点/别的试听块、任何一卷）都标为已声明——放行的是
        # 「这段画面」的复用，不是单个计数槽。
        span_decl = ([(ep.name, l, s, e) for k in (key,) for l, s, e in own.video_spans.get(k, [])
                      if (l, s) in own.video_span_reuse.get(k, set())]
                     + [(vol, l, s, e) for vol, o in others
                        for l, s, e in o.video_spans.get(key, [])
                        if (l, s) in o.video_span_reuse.get(key, set())])
        for i, e in enumerate(entries):
            for _, _, s_lo, s_hi in span_decl:
                if e[2] <= s_hi + VIDEO_SP_WINDOW_S + 1e-9 and e[3] >= s_lo - VIDEO_SP_WINDOW_S - 1e-9:
                    declared.add(e)
                    break
        clusters: list[tuple[set[int], bool]] = []
        for _, _, lo, hi in entries[:len(mine)]:
            idx = {i for i, e in enumerate(entries)
                   if e[2] <= hi + VIDEO_SP_WINDOW_S + 1e-9 and e[3] >= lo - VIDEO_SP_WINDOW_S - 1e-9}
            if len(idx) <= VIDEO_SP_MAX:
                continue
            bad = sum(entries[i] not in declared for i in idx) > VIDEO_SP_MAX
            for c in [c for c in clusters if c[0] & idx]:
                clusters.remove(c)
                idx, bad = idx | c[0], bad or c[1]
            clusters.append((idx, bad))
        for idx, bad in clusters:
            win = [(*entries[i], entries[i] in declared) for i in sorted(idx)]
            (failing if bad else keep).append((key, win))

    def where_text(key: tuple[str, str], win: list[tuple[str, str, float, float, bool]]) -> str:
        by_vol: dict[str, list[str]] = {}
        for vol, label, lo, hi, dec in sorted(win, key=lambda e: e[2]):
            at = _mmss(lo) if hi == lo else f"{_mmss(lo)}–{_mmss(hi)}"
            by_vol.setdefault(vol, []).append(f"{_where(label)} {at}{'〔复用〕' if dec else ''}")
        return (f"{key[0]} {key[1]} 共 {len(win)} 处（"
                + "；".join(f"{v} {'、'.join(ls)}" for v, ls in by_vol.items()) + "）")

    n_own = sum(len(v) for v in own.video.values())
    n_spans = sum(len(v) for v in own.video_spans.values())
    what = f"本期 {n_own} 处视频 SP 锚点" + (f"、{n_spans} 个试听块画面" if n_spans else "")
    if not failing:
        if keep:
            add(name, True, f"{what}；超出 {VIDEO_SP_MAX} 处的都有人定复用声明："
                + "；".join(where_text(k, v) for k, v in keep))
        else:
            add(name, True, f"{what}，同一处都不超过 {VIDEO_SP_MAX} 次")
        return
    add(name, False, "；".join(where_text(k, v) for k, v in failing[:4])
        + f"　同一支视频 SP 的同一处画面（起点前后 {VIDEO_SP_WINDOW_S:g} s；试听块按它连放的整段）"
          f"在整个企划里最多用 {VIDEO_SP_MAX} 次（2026-10-24 人定），多出来的段换一处画面，"
          "或由人决定后在该段画面块写 `复用: <池> SPxx mm:ss（理由）`")


#: 补丁池名的后缀（`ingest_patch.sanitize_pool_name`：`<净化期名>-patch`，撞名再加 `-N`）。
#: 前缀长这样、却不是本期补丁池时，报错指路。
PATCH_NAME = re.compile(r"-patch(?:-\d+)?$")


def _has_visual_source(block: str) -> bool:
    """段落块有没有画面来源：`查询`（检索通道）或可解析的时间码 `锚点`（ADR-0008）。

    多锚点段（2026-09-07）：任一锚点条目可解析就算有画面来源；
    个别条目坏掉由「锚点格式」专项报，不在这里双报。
    """
    if re.search(r"^\s*查询[：:]\s*(.+)$", block, re.M):
        return True
    anc = _ANCHOR_FIELD.search(block)
    return bool(anc and any(ANCHOR_TC.fullmatch(x)
                            for x in _anchor_items(anc.group(1).strip())))


def parse_emotion_fields(text: str) -> list[tuple[str, str | None, str | None]]:
    """每个段落块的 情绪/语速 字段 → [(段落号, 情绪, 语速)]（未写为 None）。纯函数。

    与 parse_anchors / tts.parse_script 同口径：`## 段落 N` 到下一个段落标题之间。
    **两个字段都是可选的**（不写 = 平静叙述/中，行为与 v1 一致，旧稿零迁移）。
    """
    out: list[tuple[str, str | None, str | None]] = []
    for m in _SEGMENT_BLOCK.finditer(text):
        label, block = m.group(1), m.group(2)
        emo = re.search(r"^情绪[：:]\s*(.+)$", block, re.M)
        spd = re.search(r"^语速[：:]\s*(.+)$", block, re.M)
        out.append((
            label,
            emo.group(1).strip() if emo else None,
            spd.group(1).strip() if spd else None,
        ))
    return out


def validate_emotion_speed(
    fields: list[tuple[str, str | None, str | None]],
    allowed_emotions: set[str],
    allowed_speed: set[str],
) -> list[tuple[str, str, str]]:
    """返回受控词表外的 [(段落号, 字段名, 值)]（空列表 = 全部合法）。纯函数。

    **为什么必须是受控词表**（架构设计 3.3）：自由文本情绪 = 每期发挥不稳定，
    且无法进 manifest 审计（情感参数要与合成结果一起进 manifest，
    eval 才能按情绪分组统计 f0/停顿，回答「情感声明是否真的改变了声学输出」）。
    只校验**写了**的段落——不写就是默认值，不算违规。
    """
    bad: list[tuple[str, str, str]] = []
    for label, emo, spd in fields:
        if emo is not None and emo not in allowed_emotions:
            bad.append((label, "情绪", emo))
        if spd is not None and spd not in allowed_speed:
            bad.append((label, "语速", spd))
    return bad


def parse_voice_fields(text: str) -> list[tuple[str, str | None]]:
    """每个段落块的 `音色:` 字段 → [(段落号, 音色名或 None)]（未写为 None，写了空值为 ""）。纯函数。

    与 parse_emotion_fields / tts.parse_script 同口径：不写时走 voice.json 顶层默认 `ref_audio`。
    """
    out: list[tuple[str, str | None]] = []
    norm = text.replace("\r\n", "\n")
    for m in _SEGMENT_BLOCK.finditer(norm):
        label, block = m.group(1), m.group(2)
        vals = find_single_line_fields(block, "音色")
        out.append((label, vals[0] if vals else None))
    return out


def validate_voices(
    fields: list[tuple[str, str | None]],
    allowed_voices: set[str],
) -> list[tuple[str, str]]:
    """返回不在 voice.json `voices` 表内的 [(段落号, 音色名)]（空列表 = 全部合法）。纯函数。

    保留字 `'default'` 显式表示使用顶层默认 `ref_audio`，始终放行；空值 `""` 显式判非法。
    """
    bad: list[tuple[str, str]] = []
    for label, voice in fields:
        if voice is not None and voice != DEFAULT_VOICE and (not voice or voice not in allowed_voices):
            bad.append((label, voice))
    return bad


def parse_pause_fields(text: str) -> list[tuple[str, str | None]]:
    """每个段落块的 `停顿:` 字段 → [(段落号, 原文或 None)]（未写为 None，写了空值为 ""）。纯函数。

    与 parse_voice_fields / tts.parse_script 同口径。
    """
    out: list[tuple[str, str | None]] = []
    norm = text.replace("\r\n", "\n")
    for m in _SEGMENT_BLOCK.finditer(norm):
        label, block = m.group(1), m.group(2)
        vals = find_single_line_fields(block, "停顿")
        out.append((label, vals[0] if vals else None))
    return out


def find_duplicate_fields(text: str, field_name: str) -> list[tuple[str, int]]:
    """检查是否存在同一段落块重复声明多条同类字段，返回 [(段落号, 出现次数)]。纯函数。"""
    dups: list[tuple[str, int]] = []
    norm = text.replace("\r\n", "\n")
    for m in _SEGMENT_BLOCK.finditer(norm):
        vals = find_single_line_fields(m.group(2), field_name)
        if len(vals) > 1:
            dups.append((m.group(1), len(vals)))
    return dups


def validate_pauses(
    fields: list[tuple[str, str | None]],
) -> list[tuple[str, str, str]]:
    """返回格式或范围非法的 [(段落号, 原文, 原因)]（空列表 = 全部合法）。纯函数。"""
    bad: list[tuple[str, str, str]] = []
    for label, raw in fields:
        if raw is None:
            continue
        try:
            parse_pause_value(raw)
        except ValueError as ex:
            bad.append((label, raw, str(ex)))
    return bad


def parse_anchors(text: str) -> list[tuple[str, str | None]]:
    """每个段落块的 `锚点:` 字段 → [(段落号, 原文或 None)]。None = 没写这个字段。

    切块口径与 parse_episodes 一致。锚点是排片的确定性输入（ADR-0008），
    缺失本身就是要拦的事，所以这里连「没写」也一并报出来。
    多锚点段（2026-09-07）：原文含续行与逗号分隔，这里原样带回，拆分在校验侧。
    """
    out = []
    for m in _SEGMENT_BLOCK.finditer(text):
        anc = _ANCHOR_FIELD.search(m.group(2))
        out.append((m.group(1), anc.group(1).strip() if anc else None))
    return out


def run(path: Path) -> list[Check]:
    text = path.read_text(encoding="utf-8")
    vo, queries, alts = parse(text)

    # 末段若是片尾套话，从正文统计里摘出去（仍然会被配音，只是不参与内容判定）
    outro = vo[-1] if vo and len(vo[-1]) <= 25 and OUTRO.search(vo[-1]) else None
    if outro:
        vo = vo[:-1]

    checks: list[Check] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append(Check(name, ok, detail))

    if not vo:
        # 空稿/没解析出任何「配音：」段落：其余检查全部依赖段落、无从谈起——非零退出，干净失败（E10）。
        add("段落数", False,
            "0 段——稿件里没有任何「配音：」段落。检查是不是选错文件、"
            "写空了，或段落标题不是 `## 段落 N` 格式")
        return checks

    tail = "（另有片尾 1 段，不计入）" if outro else ""
    add("段落数", True, f"{len(vo)} 段{tail}")
    # 每段都要有画面来源：`查询`（检索通道）或时间码 `锚点`（ADR-0008 直通通道）。
    # 锚点段不检索，不强求查询；其余段照旧每段一条。
    block_list = [(m.group(1), m.group(2)) for m in _SEGMENT_BLOCK.finditer(text)]
    no_visual = [label for label, b in block_list if not _has_visual_source(b)]
    add("每段都有查询或锚点", not no_visual,
        f"{len(block_list) - len(no_visual)}/{len(block_list)} 段有画面来源"
        + ("，缺：" + "、".join(f"段{l}" for l in no_visual[:5]) if no_visual else ""))

    marks = pending_marks(text)
    add("无【待核】【待你定】标记", not marks,
        pending_marks_summary(marks) + "　核掉后改正文或删掉这句，交人定的等人回话再改；标记留着不能批准 02.5"
        if marks else "没有待办标记")

    # 情绪/语速字段机检（架构设计 3.3，2026-09-11 加）：表外值当场报错。
    # 受控词表的真源在 config/voice.json（模板 voice.example.json），不在这里硬编码——
    # 词表会随引擎实测调整，抄一份到代码里必然分叉。
    voice_cfg = _load_voice_cfg()
    allowed_emo = {k for k in (voice_cfg.get("emotions") or {}) if not k.startswith("_")}
    allowed_spd = {k for k in (voice_cfg.get("speed") or {}) if not k.startswith("_")}
    emo_fields = parse_emotion_fields(text)
    bad_es = validate_emotion_speed(emo_fields, allowed_emo, allowed_spd)
    declared = sum(1 for _, e, s in emo_fields if e or s)
    add("情绪/语速在受控词表内", not bad_es,
        f"{declared}/{len(emo_fields)} 段声明了情绪/语速"
        + ("；表外：" + "、".join(f"段{l}的{f}={v!r}" for l, f, v in bad_es[:3]) if bad_es else ""))

    # 分段多音色机检：仅当稿件中实际声明了 `音色:` 时校验，未声明的常规单音色期零干扰。
    # 一旦进入多音色稿件，顺带校验是否每段都显式标注音色，防手滑漏写某一段导致静默退回默认音色
    # （有意混用默认音色时写 `音色: default`）。
    voice_fields = parse_voice_fields(text)
    declared_voices = sum(1 for _, v in voice_fields if v is not None)
    if declared_voices:
        raw_voices = voice_cfg.get("voices") if isinstance(voice_cfg.get("voices"), dict) else {}
        allowed_voices = {
            str(k) for k, v in raw_voices.items()
            if not str(k).startswith("_") and str(k) != DEFAULT_VOICE and isinstance(v, dict)
        }
        bad_voices = validate_voices(voice_fields, allowed_voices)
        dup_voices = find_duplicate_fields(text, "音色")
        cfg_issues: list[str] = []
        if DEFAULT_VOICE in raw_voices:
            cfg_issues.append(f"voices 表不能包含保留键 '{DEFAULT_VOICE}'")
        seen_checked: set[str] = set()
        for _, v in voice_fields:
            if v and v != DEFAULT_VOICE and v in allowed_voices and v not in seen_checked:
                seen_checked.add(v)
                err = validate_voice_entry(v, raw_voices[v])
                if err:
                    cfg_issues.append(err)
        voice_probs: list[str] = []
        if bad_voices:
            voice_probs.append("未登记：" + "、".join(f"段{l}={v!r}" for l, v in bad_voices[:3]))
        if dup_voices:
            voice_probs.append("重复声明：" + "、".join(f"段{l}({n}条)" for l, n in dup_voices[:3]))
        if cfg_issues:
            voice_probs.append("配置无效：" + "；".join(cfg_issues[:2]))
        add("音色在 voices 表内", not voice_probs,
            f"{declared_voices}/{len(voice_fields)} 段声明了音色"
            + ("；" + "；".join(voice_probs) if voice_probs else ""))
        missing_voices = [label for label, v in voice_fields if v is None]
        add("多音色全段显式标注", not missing_voices,
            f"{len(voice_fields)}/{len(voice_fields)} 段均已标明音色"
            if not missing_voices else
            f"段 {'、'.join(missing_voices[:5])} 漏标音色——多音色稿件漏标会静默退回顶层默认音色；"
            f"若有意使用默认音色，请显式写 `音色: default`")

    # 段尾显式停顿机检：仅当稿件声明了 `停顿:` 时校验（常规不写时零干扰）。
    pause_fields = parse_pause_fields(text)
    declared_pauses = sum(1 for _, p in pause_fields if p is not None)
    if declared_pauses:
        bad_pauses = validate_pauses(pause_fields)
        dup_pauses = find_duplicate_fields(text, "停顿")
        pause_probs: list[str] = []
        if bad_pauses:
            pause_probs.append("非法：" + "、".join(f"段{l}({r!r}：{why})" for l, r, why in bad_pauses[:3]))
        if dup_pauses:
            pause_probs.append("重复声明：" + "、".join(f"段{l}({n}条)" for l, n in dup_pauses[:3]))
        add("停顿字段合法", not pause_probs,
            f"{declared_pauses}/{len(pause_fields)} 段声明了显式停顿"
            + ("；" + "；".join(pause_probs) if pause_probs else ""))

    # 集号（ADR-0004，2026-08-09 加）：格式校验不依赖外部文件、永远可跑；
    # 存在性校验要番名 + 素材库，读不到就显式 FAIL「跳过不可判定」——
    # S9「跳过不是通过」。**无集字段不判失败**：人物志这类选题有已知落空的
    # 段落，强制每段写 = 逼人编集号。覆盖率只作信息报在 detail 里。
    eps = parse_episodes(text)
    covered = f"{len(eps)}/{len(vo)} 段写了集号，没写的段全空间检索"
    bad_ep = [(p, r) for p, r in eps if not _norm_ep(r)]
    if bad_ep:
        add("集号格式", False,
            "、".join(f"段{p}「{r}」" for p, r in bad_ep[:3])
            + "　写规范形 S01E07（季两位、集两位都补齐），别写中文「第一季第七集」"
              "——集号是检索约束，写错 = 排片检索范围错了。"
            + covered)
    else:
        add("集号格式", True, covered)

    # 跨番（2026-09-06）：段 → 素材番的分派规则是「锚点写了番名跟锚点，没写归主番」。
    # 集号本身不带番名，它的检索范围由同段锚点决定（锚点自带集号时 `集` 字段可省）。
    # SP 特典（ADR-0010）：锚点/集号指向企划名自己的素材池，不在素材番池里。
    animes = bgm.animes_of(path.parent)
    anime_main = animes[0] if animes else None
    main_plan = bgm.anime_of(path.parent)      # 企划名（番: 行第一个）；单番期 = anime_main
    # 期内补丁池（D84 PR-B）：只收 SP 键，锚点写 `<池名> SPxx mm:ss`，与 clips 的 extra_pools 同口径
    patch_name = _patch_pool_name(path.parent)
    # 多锚点（2026-09-07）：段的锚点字段可写逗号/续行列表，逐条校验
    anc_match = {label: [(x, ANCHOR_TC.fullmatch(x)) for x in _anchor_items(raw)]
                 for label, raw in parse_anchors(text)
                 if raw and not raw.startswith("无")}

    def _seg_anime(label: str) -> str | None:
        for _x, m in anc_match.get(label, []):
            if m:
                return (m.group("anime").strip() if m.group("anime") else None) or anime_main
        return anime_main

    if eps:
        if not animes:
            add("集号在素材库", False,
                "跳过不可判定：01-topic.md 没写「番:」字段，读不到番名（S9 跳过不是通过）")
        else:
            from . import ingest  # 延迟 import：只在写了集号时才需要素材库
            cache: dict[str, dict] = {}

            def _sources(a: str) -> dict:
                if a not in cache:
                    cache[a] = (_patch_sources(path.parent) if patch_name and a == patch_name
                                else ingest.load_sources(a))
                return cache[a]

            unavailable = []
            missing = []
            for p, r in eps:
                norm = _norm_ep(r)
                if not norm:
                    continue
                a = _seg_anime(p)
                # SP 特典登记在企划池（番: 行第一个），不在素材番池
                if norm.startswith("SP") and a == anime_main and main_plan:
                    a = main_plan
                try:
                    sources = _sources(a)
                except SystemExit as e:
                    unavailable.append(str(e))
                    continue
                if norm not in sources:
                    missing.append((p, r, a, sources))
            if unavailable:
                add("集号在素材库", False,
                    f"跳过不可判定：{'；'.join(unavailable[:2])}（S9 跳过不是通过）")
            elif missing:
                msgs = []
                for p, r, a, sources in missing:
                    norm = _norm_ep(r)
                    if norm.startswith("SP"):
                        same = sorted((k for k in sources if k.startswith("SP")), key=key_sort)
                        msgs.append(
                            f"段{p}「{r}」：《{a}》池里没有 {norm}"
                            + (f"（现有特典：{'、'.join(same[:4])}）" if same
                               else "（该池一条 SP 特典都没有）")
                            + "——SP 素材先登记再引用")
                        continue
                    season = norm[1:3]
                    same = sorted(k for k in sources
                                  if k.startswith(f"S{season}"))
                    if same:
                        msgs.append(
                            f"段{p}「{r}」：《{a}》S{season} 季有 "
                            f"{len(same)} 集入库（如 {same[0]}），唯独没有 {norm}"
                            f"——多半是集号写错；确定没写错就是这集没入库，"
                            f"补 `python -m pipeline.ingest phase0`")
                    else:
                        msgs.append(
                            f"段{p}「{r}」：《{a}》S{season} 季在素材库里一集都没有"
                            f"——不是集号写错，是整季没入库，"
                            f"先跑 `python -m pipeline.ingest phase0`")
                add("集号在素材库", False, "；".join(msgs[:3]))
            else:
                add("集号在素材库", True, f"{len(eps)} 段集号都在素材库里")

    # 锚点（ADR-0008，2026-08-27 加）：排片主通道的剧情时间码，三段递进——
    # 字段在不在 → 格式对不对 → 指向的集与时间码真不真（素材库）。
    anc_fields = parse_anchors(text)
    missing_anc = [label for label, raw in anc_fields if raw is None]
    add("每段都有锚点字段", not missing_anc,
        ("缺：" + "、".join(f"段{l}" for l in missing_anc[:6])
         + "　没有锚点的段写 `锚点: 无（理由）`，不许留空——锚点是排片的确定性输入"
         if missing_anc else f"{len(anc_fields)}/{len(anc_fields)} 段已声明"))

    ep_by_label = dict(parse_episodes(text))
    bad_fmt, no_reason, anchors_tc = [], [], []
    for label, raw in anc_fields:
        if raw is None:
            continue
        if raw.startswith("无"):
            if not raw[1:].strip(" 　（）()"):
                no_reason.append(label)     # ADR-0008：「无」必须附理由，不许留空蒙混
            continue
        for item, m in anc_match.get(label, []):   # 上面已按同一条正则解析过，口径一致
            if not m:
                bad_fmt.append((label, item))
                continue
            # 番名前缀（2026-09-06）：写了就必须在 01-topic.md 的番表里——
            # 番名写错 = 画面指到另一部番的同季同集，全程不报错。
            # SP 锚点（2026-09-07）额外允许指向企划名：特典素材登记在企划池
            prefix = m.group("anime")
            is_sp = m.group("sp") is not None
            if prefix and animes and prefix.strip() not in animes:
                pre = prefix.strip()
                if patch_name and pre == patch_name:
                    if not is_sp:
                        bad_fmt.append((label, f"{item}（补丁池 {pre} 只有 SPxx 键，没有季集）"))
                        continue
                elif not (is_sp and main_plan and pre == main_plan):
                    hint = ""
                    if PATCH_NAME.search(pre):
                        hint = (f"；本期补丁池是 {patch_name}" if patch_name else
                                "；本期还没有补丁池：先 `acquire register <图> --to-patch`，"
                                "再 `ingest_patch --anchor-only`")
                    bad_fmt.append((label, f"{item}（《{pre}》不在 01-topic.md 番表："
                                           f"{'、'.join(animes)}{hint}）"))
                    continue
            t0 = int(m.group("m0")) * 60 + float(m.group("s0"))
            t1 = (int(m.group("m1")) * 60 + float(m.group("s1"))) if m.group("m1") else None
            if t1 is not None and t1 <= t0:
                bad_fmt.append((label, f"{item}（终点不在起点之后）"))
                continue
            akey = (f"SP{int(m.group('sp')):02d}" if is_sp
                    else f"S{int(m.group('season')):02d}E{int(m.group('episode')):02d}")
            ep_raw = ep_by_label.get(label)
            if ep_raw and _norm_ep(ep_raw) not in (None, akey):
                bad_fmt.append((label, f"{item}（与集号 {ep_raw} 不是同一集）"))
                continue
            anchors_tc.append((label, prefix.strip() if prefix else None, akey, t0, t1, is_sp))
    problems = [f"段{l}「{r}」" for l, r in bad_fmt] + \
               [f"段{l} 写「无」没说理由" for l in no_reason]
    add("锚点格式", not problems,
        "；".join(problems[:4]) if problems
        else f"{len(anchors_tc)} 段时间码锚点，格式全对")

    if anchors_tc:
        if not animes:
            add("锚点指向素材", False,
                "跳过不可判定：01-topic.md 没写「番:」字段，读不到番名（S9 跳过不是通过）")
        else:
            from . import ingest  # 延迟 import：与上方「集号在素材库」同规矩
            bad_src, unavailable = [], []
            cache: dict[str, dict] = {}
            for l, a, k, t0, t1, sp in anchors_tc:
                # SP 锚点未写番名时归企划池（与 clips._parse_anchor 的默认一致）；
                # 单番期企划名即主番，行为不变
                pool = a or ((main_plan or anime_main) if sp else anime_main)
                try:
                    if pool not in cache:
                        cache[pool] = (_patch_sources(path.parent) if patch_name and pool == patch_name
                                       else ingest.load_sources(pool))
                    sources = cache[pool]
                except SystemExit as e:
                    unavailable.append(str(e))
                    continue
                if k not in sources:
                    bad_src.append(f"段{l}「{pool} {k}」集未入库")
                elif t0 >= sources[k]["duration"]:
                    bad_src.append(f"段{l}「{pool} {k} {int(t0 // 60)}:{int(t0 % 60):02d}」"
                                   f"超出片长（{sources[k]['duration']:.0f}s）")
            if unavailable:
                add("锚点指向素材", False,
                    f"跳过不可判定：{'；'.join(unavailable[:2])}（S9 跳过不是通过）")
            else:
                add("锚点指向素材", not bad_src,
                    "；".join(bad_src[:4]) if bad_src
                    else f"{len(anchors_tc)} 段锚点都落在已入库集的片长内")

    _check_sp_caps(path, add)

    _check_subtitle_layout(path, text, add)

    # 剧情锚点：带 `集:` 字段或时间码 `锚点:` 的段落数（集号格式由上方
    # 「集号格式/集号在素材库」把关，锚点格式由「锚点格式」把关）。ADR-0008 后
    # 锚点自带集号、`集` 字段可省——只数集号会逼写稿人加冗余字段，
    # 检查项长期误报 = 没有检查（S3）。
    # **不再从正文找「第X集」字样**——正文要不要点明集数、剧情对不对、
    # 文字像不像人，是 02.5 人审的活，机检逼正文写集数 = 让机器决定内容（2026-08-12 改）。
    anchor_segs = ({l for l, r in parse_episodes(text) if _norm_ep(r)}
                   | {l for l, *_ in anchors_tc})
    add(f"剧情锚点 ≥{MIN_ANCHOR}", len(anchor_segs) >= MIN_ANCHOR,
        f"{len(anchor_segs)}/{len(vo)} 段带集号或时间码锚点"
        if anchor_segs else "0 段，全篇没有画面集号/锚点")

    # 纪录片题材专门门禁（2026-09-11 增补）：
    # 1. 强制存在 01-hero-shots.md 物证表（写稿前必须有物证卡片，严禁无物证空想写稿）
    # 2. 实证锚点覆盖率：全篇必须有 ≥3 处 SP 物理物证锚点；实证段必须死死咬住物理物证，严禁架空硬凑
    genre, mode = episode_genre(path)
    if genre == "纪录片":
        hero_shots_path = path.parent / "01-hero-shots.md"
        add("纪录片物证表 01-hero-shots.md 在位", hero_shots_path.exists(),
            f"{hero_shots_path.name} 存在" if hero_shots_path.exists()
            else "缺失！纪录片题材必须先有物证卡片表（01-hero-shots.md），严禁无物证空想写稿")

        sp_anchors = [
            l for l, prefix, akey, t0, t1, is_sp in anchors_tc
            if is_sp or (akey and akey.startswith("SP"))
        ]
        add("纪录片实证物证锚点 ≥3 处", len(sp_anchors) >= 3,
            f"全篇共 {len(sp_anchors)} 处引用了 SP 物证锚点"
            if len(sp_anchors) >= 3
            else f"仅 {len(sp_anchors)} 处引用了 SP 物证锚点（需≥3），实证段必须死死咬住物理物证，缺素材须触发 acquire 动态补料")

    visual = VISUAL.findall(" ".join(queries))
    add("查询无构图词", not visual, "、".join(sorted(set(visual))) or "无")

    # 两段用同一条查询是**静默失败**：排片是全局贪心分派、同一处画面整期只用一次，
    # 所以第二段拿不到那句台词的画面，会退到明显更差的命中，而且不报 no_match。
    # 2026-07-30 实测：改稿合并段落时把上一段的查询整条带了过来，检查全绿。
    dup = sorted({q for q in queries if queries.count(q) > 1})
    add("查询不重复", not dup,
        "、".join(f"「{q[:14]}…」×{queries.count(q)}" for q in dup[:3]) or "无")

    add("备选覆盖（允许留空）", True, f"{len(alts)}/{len(vo)}")

    _check_soundbites(path, add)
    _check_avsync_subs(path, add)
    _check_bgm_source(path, add)
    _check_music_gaps(path, add)
    from . import chapters
    if (chap_res := chapters.check_script_chapters(path, CPM, voice_cpms=parse_voice_cpm_map(voice_cfg))) is not None:
        add("章节顶栏", chap_res[0], chap_res[1])
    if re.search(r"^[ \t]*(?:角标|头衔)[：:]", text, re.M):
        from . import render as render_mod
        sub_style = render_mod.resolve_subtitle_style(path.parent, main_plan)
        if (doc_res := chapters.check_script_doc_overlays(
            path,
            margin_v=int(sub_style["margin_v"]),
            font_size=int(render_mod.FONT_SIZE),
            bg_box=bool(sub_style["bg_box"]),
        )) is not None:
            add("纪实叠字 HUD", doc_res[0], doc_res[1])

    return checks


_LATIN_CHAR = re.compile(r"[A-Za-z]")


def _subtitle_px_fn():
    """可用时返回真实 libass 像素测量函数；缺带 libass 的 ffmpeg 或 fc-match 时返回 None。"""
    from . import ffmpeg_env

    if not (ffmpeg_env.resolve_ffmpeg(require_libass=True) and shutil.which("fc-match")):
        return None
    from . import subtitle_metrics as sm

    try:
        sm.font_file()
        sm.cjk_px()
    except (SystemExit, OSError, subprocess.SubprocessError):
        return None
    return sm.text_px


def _parse_vo_segments(text: str) -> list[tuple[str, str]]:
    """提取所有含 `配音：` 的段落 `(段落号, 配音原文)`（含片尾，因为片尾也会上屏）。"""
    out: list[tuple[str, str]] = []
    for m in _SEGMENT_BLOCK.finditer(text):
        vo = re.search(r"^配音[：:]\s*(.+)$", m.group(2), re.M)
        if vo:
            out.append((m.group(1), vo.group(1).strip()))
    if out:
        return out
    return [(str(i), v.strip()) for i, v in enumerate(parse(text)[0], 1)]


def _check_subtitle_layout(path: Path, text: str, add) -> None:
    """D171「字幕每卡一行」写稿前置检查：按语音拆句 + 分卡 + 折行口径提前拦截无断点超格长子句。"""
    from . import render
    from .tts import split_sentences

    vo_segs = _parse_vo_segments(text)
    if not vo_segs:
        return

    raw_audio: list[dict] = []
    raw_items_meta: list[dict] = []
    for label, vo_text in vo_segs:
        sents = split_sentences(vo_text)
        sent_list = (
            [{"text": vo_text, "start": 0.0, "duration": 1.0}]
            if len(sents) <= 1
            else [{"text": s, "start": float(k), "duration": 1.0} for k, s in enumerate(sents)]
        )
        dur = float(len(sent_list))
        raw_audio.append({"index": label, "text": vo_text, "duration": dur, "sentences": sent_list})
        raw_items_meta.append({"index": label, "text": vo_text, "duration": dur})

    sub_map_applied = False
    map_note = ""
    audio = raw_audio
    sub_path = path.parent / render.SUBTITLE_MAP
    if sub_path.exists():
        try:
            table = render.load_subtitle_map(path.parent)
            if table:
                audio = render.apply_subtitle_map(raw_audio, table)
                sub_map_applied = True
        except (SystemExit, ValueError, OSError):
            map_note = "02-subtitles.json 试跑未生效，已退回原文"

    px_fn = _subtitle_px_fn()
    rep = render.inspect_subtitles(
        [("", meta, aud) for meta, aud in zip(raw_items_meta, audio)],
        check_px=px_fn is not None,
        measure_px=px_fn,
    )
    target = render.per_line()

    def _fmt(c) -> str:
        if len(c.lines) > 1:
            return f"{c.card_id}（{c.grid_width:g}格>{target:g}格「{c.text}」）"
        return f"{c.card_id}（{round(max(c.line_px))}px>{rep.cap_px}px「{c.text}」）"

    def _join(cs: list, limit: int = 15) -> str:
        body = "；".join(_fmt(c) for c in cs[:limit])
        return body + (f"……（共 {len(cs)} 张）" if len(cs) > limit else "")

    fix_hint = "　在超格长子句内加逗号/破折号断卡，或调整 02-subtitles.json 上屏写法"
    note_prefix = f"{map_note}；" if map_note else ""

    if sub_map_applied:
        if rep.empty or rep.multi:
            parts = []
            if rep.empty:
                parts.append(f"空卡 {'、'.join(rep.empty[:5])}")
            if rep.multi:
                parts.append(f"{len(rep.multi)} 张卡超格折行或超宽（已按 02-subtitles.json 校验）：{_join(rep.multi)}")
            add("字幕每卡一行", False, "；".join(parts) + fix_hint)
        else:
            add("字幕每卡一行", True, f"共 {len(rep.cards)} 张卡，均单行放得下（已按 02-subtitles.json 校验）")
        return

    hard_bad = [c for c in rep.multi if not _LATIN_CHAR.search(c.text)]
    latin_warn = [c for c in rep.multi if _LATIN_CHAR.search(c.text)]
    if rep.empty or hard_bad:
        parts = []
        if rep.empty:
            parts.append(f"空卡 {'、'.join(rep.empty[:5])}")
        if hard_bad:
            parts.append(f"{note_prefix}{len(hard_bad)} 张卡单句无断点超格：{_join(hard_bad)}")
        if latin_warn:
            parts.append(f"另有 {len(latin_warn)} 张含拉丁/罗马字卡按原文超格：{_join(latin_warn, limit=5)}")
        add("字幕每卡一行", False, "；".join(parts) + fix_hint)
    elif latin_warn:
        add(
            "字幕每卡一行",
            True,
            f"⚠ {note_prefix}{len(latin_warn)} 张含拉丁/罗马字卡按原文超格"
            f"（若为英文原名不替换将在渲染前被拦截，若为罗马字请配 02-subtitles.json 后复检）："
            + _join(latin_warn),
        )
    else:
        suffix = f"（{map_note}）" if map_note else ""
        add("字幕每卡一行", True, f"共 {len(rep.cards)} 张卡，均单行放得下{suffix}")


def _check_soundbites(path: Path, add) -> None:
    """M2 独立 `## 原声段` 机检：语法与时间区间、源片存在与越界、原声字幕索引存在性。"""
    text = path.read_text(encoding="utf-8")
    # 不用 \b：Python 3 中汉字与英文字母同属 \w，`## 原声段C1` 无空格时 \b 不匹配会静默漏检
    if not re.search(r"^##\s*原声段", text, re.M):
        return
    from . import music, subcues
    from .render import MAX_SLOW, _hhmmss_to_sec, _resolve_tag

    try:
        sbs = music.parse_script_soundbites(path)
    except SystemExit as e:
        add("原声段语法", False, str(e).removeprefix("FAIL ").strip())
        return
    if not sbs:
        add("原声段语法", False, "发现了 `## 原声段` 标题但缺少编号（应为 `## 原声段 C1`）")
        return
    add("原声段语法", True, f"{len(sbs)} 个原声段，语法与时间区间合法")

    ep = path.parent
    animes = bgm.animes_of(ep)
    if not animes and not bgm.anime_of(ep):
        add("原声段源片存在", False,
            "跳过不可判定：01-topic.md 没写「番:」字段，读不到池名（S9 跳过不是通过）")
    else:
        from . import ingest
        cache: dict[str, dict] = {}
        bad_src: list[str] = []
        unavailable: list[str] = []

        def _get_pool_sources(pool: str) -> dict | None:
            if pool not in cache:
                try:
                    cache[pool] = ingest.load_sources(pool)
                except SystemExit as e:
                    unavailable.append(str(e))
                    return None
            return cache[pool]

        for sb in sbs:
            try:
                pool, key = _resolve_tag(ep, sb.source)
            except SystemExit as e:
                bad_src.append(f"{sb.label}：{str(e).removeprefix('FAIL ')}")
                continue
            sources = _get_pool_sources(pool)
            if sources is not None:
                if key not in sources:
                    bad_src.append(f"{sb.label}「{pool} {key}」未入库")
                elif sb.t1 > float(sources[key]["duration"]) + 0.1:
                    bad_src.append(
                        f"{sb.label}「{pool} {key} {sb.t0:.1f}-{sb.t1:.1f}s」"
                        f"超出片长（{float(sources[key]['duration']):.1f}s）"
                    )
            if sb.visual:
                ep_tag, start_s = sb.visual.rsplit(None, 1)
                try:
                    vpool, vkey = _resolve_tag(ep, ep_tag)
                    vstart = _hhmmss_to_sec(start_s)
                except SystemExit as e:
                    bad_src.append(f"{sb.label} 画面：{str(e).removeprefix('FAIL ')}")
                    continue
                vsources = _get_pool_sources(vpool)
                if vsources is not None:
                    if vkey not in vsources:
                        bad_src.append(f"{sb.label} 画面「{vpool} {vkey}」未入库")
                    else:
                        vdur = float(vsources[vkey]["duration"])
                        avail = vdur - vstart
                        need = sb.t1 - sb.t0
                        if avail <= 0:
                            bad_src.append(
                                f"{sb.label} 画面起点 {vstart:.1f}s 超出片长（{vdur:.1f}s）"
                            )
                        elif vstart + need > vdur + 1e-6 and need / avail > MAX_SLOW:
                            bad_src.append(
                                f"{sb.label} 画面放慢 {need / avail:.2f}× 超过上限 {MAX_SLOW:g}×"
                            )
        if unavailable:
            add("原声段源片存在", False,
                f"跳过不可判定：{'；'.join(unavailable[:2])}（S9 跳过不是通过）")
        else:
            add("原声段源片存在", not bad_src,
                "；".join(bad_src[:4]) if bad_src else f"{len(sbs)} 个原声段源片与区间全部在库内")

    rows: list[str] = []
    bad_sub: list[str] = []
    for sb in sbs:
        if not sb.src_subs:
            rows.append(f"{sb.label}：已关（原声字幕: 关）")
            continue
        try:
            anime, key = _resolve_tag(ep, sb.source)
        except SystemExit as e:
            bad_sub.append(f"{sb.label}：{str(e).removeprefix('FAIL ')}")
            continue
        all_cues = subcues.load_cues(anime, key)
        if all_cues is None:
            if key.startswith("SP") and not sb.src_subs_explicit:
                rows.append(f"{sb.label}：SP 无字幕索引，不烧字幕")
            else:
                bad_sub.append(
                    f"{sb.label}：《{anime}》{key} 没有字幕索引——先建该片源索引"
                    f"（`python -m pipeline.subindex build <字幕> --anime {anime} --sp <编号>`），或写 `原声字幕: 关`"
                )
            continue
        n = len(subcues.window(all_cues, sb.t0, sb.t1))
        if n == 0:
            bad_sub.append(
                f"{sb.label}：窗口 {sb.t0:.1f}-{sb.t1:.1f}s 里一句台词都没有——"
                "纯画面/纯环境音请写 `原声字幕: 关`，否则多半是窗口写错了"
            )
        else:
            rows.append(f"{sb.label}：{n} 句")
    if rows or bad_sub:
        add("原声段字幕", not bad_sub, "；".join(bad_sub + rows))


def _check_avsync_subs(path: Path, add) -> None:
    """D86 + M2「试看字幕」：音画同源音乐段窗口内的原片台词校验（放开有索引或显式开的 SPxx）。"""
    from . import music, subcues
    from .render import _resolve_tag

    rows, bad = [], []
    for b in music.parse_script_music(path):
        if not b.avsync:
            continue
        try:
            anime, key = _resolve_tag(path.parent, b.avsync)
        except SystemExit as e:
            msg = str(e).removeprefix("FAIL ").strip()
            # 仅在未建 01-topic.md 的 `番:` 字段且为未显式开字幕的老 SP 夹具时跳过；
            # 绝不吞掉「池名拼错 / 不在番表」错误
            if (
                re.search(r"(?:^|\s)SP\d", b.avsync, re.I)
                and not b.src_subs_explicit
                and "需要 01-topic.md 的" in msg
            ):
                continue
            bad.append(f"{b.label}：{msg}")
            continue
        if not b.src_subs:
            if not key.startswith("SP"):
                rows.append(f"{b.label}：已关（原声字幕: 关）")
            continue
        all_cues = subcues.load_cues(anime, key)
        if all_cues is None:
            if key.startswith("SP") and not b.src_subs_explicit:
                continue
            bad.append(f"{b.label}：《{anime}》{key} 没有字幕索引——先建这一集的索引，或写 `原声字幕: 关`")
            continue
        n = len(subcues.window(all_cues, b.t0, b.t1))
        if n == 0:
            # 未显式写 `原声字幕: 开` 的老 SP Live/MV 若将来另段建了索引，歌唱纯乐窗口 0 句不误杀老期
            if key.startswith("SP") and not b.src_subs_explicit:
                continue
            bad.append(f"{b.label}：窗口 {b.t0:.1f}-{b.t1:.1f}s 里一句台词都没有——"
                       f"纯画面就写 `原声字幕: 关`，否则多半是窗口写错了")
        else:
            rows.append(f"{b.label}：{n} 句")
    if rows or bad:
        add("试看字幕", not bad, "；".join(bad + rows))


#: 配音前的结构判定给每段的时长（秒，D133）：短到任何铺底封顶、曲目长度都盖得住，剩下的空档就与时长无关——
#: 前景块淡出之后、下一个音乐段之前的段落，配多长都是干口播，写稿时就能报。
_STRUCTURAL_SEG_S = 0.01


def _check_music_gaps(path: Path, add) -> None:
    """D133「无音乐空档」：试听型稿件（有 `## 音乐段`）的成片时间轴上，不许有没有任何音乐的口播区间。

    配音后（有 manifest、查的是 02-script.md）按真实段长复算，空档超过 MUSIC_GAP_MAX_S 判 FAIL；
    配音前（或查草稿）按结构判：每段取极短时长跑同一条时间轴，报淡出后无人接管的段落，
    与时长有关的那部分（铺底封顶、曲目播完）照实写明要配音后复核。普通期不出这一项。
    """
    from . import music

    if not music.parse_script_music(path):
        return
    name = f"无音乐空档（>{music.MUSIC_GAP_MAX_S:g} s）"
    ep = path.parent
    mf = ep / "03-audio" / "manifest.json"
    exact = path.name == "02-script.md" and mf.exists()
    try:
        if exact:
            manifest = json.loads(mf.read_text(encoding="utf-8"))
        else:
            labels = [int(m.group(2)) for m in music._HEAD.finditer(path.read_text(encoding="utf-8"))
                      if m.group(1) == "段落"]
            manifest = {"segments": [{"index": n, "duration": _STRUCTURAL_SEG_S} for n in labels]}
        plan = music.build_timeline(ep, manifest, music.load_tracks_multi(ep), script=path)
    except SystemExit as e:
        add(name, False, f"音乐时间轴建不起来：{str(e).removeprefix('FAIL ').strip()}"
            + ("" if not exact else "（稿件改过段落就先重配音，manifest 要与稿件对得上）"))
        return
    gaps = music.music_gaps(plan)
    fix = ("　每段口播都要有音乐垫着（2026-10-23 人定）：在空档前加背景铺底块，"
           "或把前一个前景块的 `过渡:` 改成 `降为 BGM`")
    if exact:
        bad = [g for g in gaps if g["dur"] > music.MUSIC_GAP_MAX_S]
        if bad:
            add(name, False, f"按配音时长复算有 {len(bad)} 处空档、共 {sum(g['dur'] for g in bad):.1f} s："
                + music.describe_gaps(bad) + fix)
        else:
            add(name, True, f"按配音时长复算，没有超过 {music.MUSIC_GAP_MAX_S:g} s 的空档")
        return
    bad = [g for g in gaps if g["segments"]]
    if bad:
        segs = "；".join(f"段{g['segments'][0]}" if len(g["segments"]) == 1
                        else f"段{g['segments'][0]}–{g['segments'][-1]}" for g in bad)
        add(name, False, f"按稿件结构，这些段落没有任何音乐（配多长都是干口播）：{segs}" + fix)
    else:
        add(name, True, "⚠ 还没按配音时长复算（缺 03-audio/manifest.json 或查的是草稿）：结构上每段都有音乐接管；"
            "铺底封顶、曲目播完这类与时长有关的空档，配音后再跑一次本检查")


def _check_bgm_source(path: Path, add) -> None:
    """D89「BGM 出处」：稿件有音乐段时 BGM 只认稿件里的铺底块，01 的 `BGM:` 列表不生效。

    判据在 `music.bgm_source_issue`（渲染入口同一份）。普通期、写法一致时这一项不出现；
    WARN 记成通过并在说明里带 ⚠（两处说法打架，不拦）。
    """
    from . import music

    issue = music.bgm_source_issue(music.parse_script_music(path), bgm.topic_bgm_list(path.parent))
    if issue is not None:
        level, text = issue
        add("BGM 出处", level != "FAIL", text if level == "FAIL" else f"⚠ {text}")


# ---------- D18 人物提示（INFO，只报不拦）----------

# 切块口径与 run/parse_episodes/parse_emotion_fields（本文件）及
# tts.parse_script/clips.parse_shots 一致：`## 段落 N` 到下一个段落标题之间。
# 与 clips 同款的多处同口径先例，改一处必须同步另一处。
_HINT_BLOCK = _SEGMENT_BLOCK
_HINT_VO = re.compile(r"^配音[：:]\s*(.+)$", re.M)
_HINT_WHO = re.compile(r"^\s*人物[：:]\s*(.+)$", re.M)


def _character_alias_tables(episode: Path) -> dict[str, dict[str, str]]:
    """本期每部番 → {别名: 规范键}。任一步拿不到就安静返回空表（判据 4：跳过不定罪）。

    与 `vindex.alias_map` 同口径（规范键自身也算别名、`_` 前缀是注释键），但
    **不能直接调它**：vindex 顶层 `import numpy`，而 check_script 是纯 stdlib
    机检，必须零重依赖可跑（Spec 11 §5.2 的纯洁性断言就建在这条上）。
    """
    chars = paths.CONFIG / "characters.json"
    if not chars.exists():
        return {}
    db = json.loads(chars.read_text(encoding="utf-8"))
    tables: dict[str, dict[str, str]] = {}
    for anime in bgm.animes_of(episode):
        table = db.get(anime)
        if not isinstance(table, dict):      # 番不在表：这一番不报，其余番照常
            continue
        out: dict[str, str] = {}
        for tag, names in table.items():
            if tag.startswith("_"):
                continue
            out.setdefault(tag, tag)         # 规范键自己也当别名（同 vindex）
            for n in names:
                out.setdefault(str(n).strip(), tag)   # 先到先得，同 vindex.alias_map
        tables[anime] = out
    return tables


def _character_aliases(episode: Path) -> dict[str, str]:
    """本期全部番的别名表合并：键冲突一律先到先得（番序、表内序），与旧版及 vindex.alias_map 同。"""
    merged: dict[str, str] = {}
    for table in _character_alias_tables(episode).values():
        for alias, tag in table.items():
            merged.setdefault(alias, tag)
    return merged


def _alias_hits(text: str, aliases: dict[str, str]) -> list[str]:
    """最长优先、位置不重叠地匹配别名；返回按首现位置升序、已去重的别名列表。

    朴素子串匹配会双报嵌套别名（「大老师」里的「老师」、真实期命中别名总数
    12 → 22）。顺序必须由位置决定，命中收集**禁用 set**——set 迭代序随
    PYTHONHASHSEED 变，期望值不可复现（Spec 11 红队 🔴-1 的教训）。
    """
    spans: list[tuple[int, int, int, str]] = []
    for alias in aliases:
        if not alias:
            continue
        i = text.find(alias)
        while i >= 0:
            spans.append((-len(alias), i, i + len(alias), alias))
            i = text.find(alias, i + 1)
    spans.sort()                             # (取负长度, 起点, 终点, 别名)：长匹配先占位
    taken: list[tuple[int, int]] = []
    hits: list[tuple[int, str]] = []
    for _, s, e, alias in spans:
        if any(s < te and ts < e for ts, te in taken):
            continue                         # 与已占位的长匹配重叠，丢弃
        taken.append((s, e))
        hits.append((s, alias))
    out: list[str] = []
    seen: set[str] = set()
    for _, alias in sorted(hits):
        if alias not in seen:
            seen.add(alias)
            out.append(alias)
    return out


def character_hints(path: Path) -> list[str]:
    """D18 收口（Spec 11 §2.5）：口播段提到已登记角色却没写 `人物:` 的 INFO 提示行。

    **只报 INFO、永不进 FAIL、永不影响退出码。** 依据（issues archive D18，
    2026-09-25 拍板）：「该写没写」不可证伪（提到名字 ≠ 画面需求是该角色，
    强制每段写 = 逼人编字段），所以不立判据，`人物` 保持「写了就走过滤、
    不写不勉强」的纯可选通道。

    跳过规则：写了 `人物:`（人已显式选择）或 `锚点:`（锚点与人物/场景互斥，
    锚点段写人物本来就是 FAIL，提示它去写是教犯错）的段不报；写了 `场景:`
    的段照样列出——人选了场景通道，提示只是给人扫一眼。
    """
    aliases = _character_aliases(path.parent)
    if not aliases:
        return []
    out: list[str] = []
    for m in _HINT_BLOCK.finditer(path.read_text(encoding="utf-8")):
        label, block = m.group(1), m.group(2)
        vo = _HINT_VO.search(block)
        if not vo or _HINT_WHO.search(block) or _ANCHOR_FIELD.search(block):
            continue
        names = _alias_hits(vo.group(1).strip(), aliases)
        if names:
            out.append(f"INFO 段{label} 提到已登记角色但未写 `人物:`：{'、'.join(names)}")
    return out


# ---------- N47 人物贴名缺口提示（INFO，只报不拦）----------


def _named_cluster_tags(anime: str, vindex_dir: Path) -> set[str] | None:
    """该番 clusters 里已贴名的规范键集合；文件缺席/不可读 → None（判据 4：跳过不定罪）。

    簇的 `name` 是规范键（`faces.py` 贴名时过 alias 映射写入）。纯 json 读取，
    不碰 vindex/faces（numpy 依赖，check_script 必须零重依赖）。
    """
    p = vindex_dir / f"{anime}.clusters.json"
    if not p.exists():
        return None
    try:
        db = json.loads(p.read_text(encoding="utf-8"))
        clusters = db["clusters"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return {str(c["name"]) for c in clusters.values()
            if isinstance(c, dict) and c.get("name")}


def faceless_character_hints(path: Path, *, vindex_dir: Path | None = None) -> list[str]:
    """N47：段里写了 `人物:`，但该角色在该番 clusters 里零个已贴名簇 → INFO。

    **只 INFO、永不 FAIL**（与 D18 同口径「写了就走过滤、不写不勉强」——这条报的是
    「写了也白写」：没有任何簇贴名时在场过滤恒为空并静默退回，人会把 Phase 0
    贴名缺口当成检索漏检）。clusters 文件缺席/不可读的番安静跳过（判据 4）。
    """
    tables = _character_alias_tables(path.parent)
    if not tables:
        return []
    vdir = vindex_dir if vindex_dir is not None else paths.DATA / "library" / "vindex"
    named = {a: tags for a in tables if (tags := _named_cluster_tags(a, vdir)) is not None}
    out: list[str] = []
    for m in _HINT_BLOCK.finditer(path.read_text(encoding="utf-8")):
        label, block = m.group(1), m.group(2)
        who = _HINT_WHO.search(block)
        if not who:
            continue
        name = who.group(1).strip()
        for anime, table in tables.items():
            tag = table.get(name)
            if tag is None:
                continue
            if anime in named and tag not in named[anime]:
                out.append(
                    f"INFO 段{label} `人物:` 的「{name}」在《{anime}》索引里无代表脸，"
                    f"在场过滤对本段无效（贴名：python -m pipeline.faces sheet {anime}）"
                )
            break
    return out


def rhythm(text: str) -> dict[str, float]:
    """只量节奏，不判定。给 `--raw` 用：拿任意一篇文章当参照样本重算基线。

    存在的理由是**基线必须可复核**。`skills/write-script/BASELINE.md` 里那几个数
    （人类样本 CV 0.45–0.81 等）如果只能靠一次性脚本算出来，下次想推翻它的人
    就没有对等的工具，只能选择相信——而这个项目里每一条阈值都是被实测推翻过一次的。
    """
    sents = [s.strip() for s in re.split(r"[。？！\n]+", text) if len(s.strip()) >= 2]
    breaths = [b for b in BREATH_SPLIT.split(text) if b]
    lens = [len(s) for s in sents] or [0]
    return {
        "字数": len(re.findall(r"[一-鿿]", text)),
        "整句均长": round(statistics.mean(lens), 1),
        "句长CV": round(statistics.pstdev(lens) / statistics.mean(lens), 2) if len(lens) > 1 else 0.0,
        "最长句": max(lens),
        f"超{LONG_SENT_LEN}字句占比%": round(100 * sum(1 for x in lens if x > LONG_SENT_LEN) / len(lens), 1),
        "气口均长": round(statistics.mean([len(b) for b in breaths]), 1) if breaths else 0.0,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("script", type=Path, nargs="+")
    ap.add_argument("--raw", action="store_true",
                    help="把整个文件当正文，只打印节奏指标不做判定。用来量参照样本。")
    a = ap.parse_args()

    if a.raw:
        for p in a.script:
            m = rhythm(p.read_text(encoding="utf-8"))
            print(f"{p.stem:<28}" + "  ".join(f"{k} {v}" for k, v in m.items()))
        return 0

    if len(a.script) > 1:
        print("FAIL 判定模式一次只收一篇稿件", file=sys.stderr)
        return 2
    if not a.script[0].exists():
        print(f"FAIL 找不到 {a.script[0]}", file=sys.stderr)
        return 2

    checks = run(a.script[0])
    width = max(len(c.name) for c in checks) + 2
    failed = 0
    for c in checks:
        mark = "PASS" if c.ok else "FAIL"
        if not c.ok:
            failed += 1
        print(f"{mark}  {c.name:<{width}}{c.detail}")

    for line in character_hints(a.script[0]):
        print(line)
    for line in faceless_character_hints(a.script[0]):
        print(line)

    print("-" * 60)
    genre, mode = episode_genre(a.script[0])
    subjective = f"主观项仍需人看：{subjective_hint(genre, mode)}"
    print(f"{failed} 项未过。{subjective}" if failed else f"机检全过。{subjective}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
