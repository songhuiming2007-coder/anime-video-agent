"""试听型乐评的音乐时间轴：`02-script.md` 的 `音乐段` 标记 → 成片时间轴与音量事件。

本期（2026-08-15 罪恶王冠·音乐乐评）是试听型乐评：音乐本身是评论证据，
旁白必须让出空间。与普通 BGM 铺底不同，本期音乐轨要回答三个问题：

1. **哪些时刻是前景**（音乐大音量、旁白停）——`## 音乐段 Mx` 块
2. **前景之后音轨怎么走**——`过渡:` 行（降为 BGM / 淡出 / 自然播放至结束）
3. **每首曲目在成片里的事件序列**——由 1+2 推导

「机制进代码、内容进配置」：本模块只解析与推导，曲目信息（路径/lufs）在
`config/bgm.json`，每期的前景区间写在当期 `02-script.md` 的 `音乐段` 块里。
换一期只改稿子，不动代码。

音量策略（2026-08-16 用户拍板）：
- 前景：曲目实测 LUFS 归一到 `FOREGROUND_LUFS = -14`
- BGM：归一到 -26（render 的 BGM_TARGET_LUFS），再经侧链闪避
- 自然播放（结尾）：同前景音量，让歌曲完整收尾
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path

from . import paths
from .keys import EP_NUM_LOOSE, SP_NUM_LOOSE

# 前景目标响度。2026-08-16 两版成片实测：-14 时前景音乐窗口电平（-10~-15
# dBFS）与说话中的人声（-13~-16）几乎同响，解说被音乐「顶平」——音乐间隙
# 与旁白段落只有 1-2dB 差，听感上解说明显小于普通期（普通期 BGM 低人声
# 10dB+）。-19 是估算值：前景比 BGM(-26) 仍高 7dB（保留「试听大音量」语义），
# 但整片音乐能量降 ~3.5dB 后 loudnorm 增益回升，人声回到普通期水平、
# 音乐低于人声 3-5dB。待 2026-08-16 版试听后按听感微调（-16 温和/-19 当前）。
FOREGROUND_LUFS = -19.0
# 同期声 / 原声段目标响度：与旁白口播平齐（取 audio.lufs，默认 -16.0 dB），区别于音乐前景 -19.0，
# 避免电影对白与纪录片采访声量偏小听不清。
SOUNDBITE_LUFS = float(paths.conf("audio.lufs", -16.0))
# 同期声短斜坡淡入淡出（60ms）：远大于抗阶跃爆音下限（12ms），又远短于中英文单音节时长（150-250ms），
# 避免沿用音乐前景 VOL_RAMP=0.5s 吃掉对白首尾音节。
SOUNDBITE_FADE_S = 0.06

_HEAD = re.compile(r"^##\s*(段落|音乐段|原声段)\s*([^\s·:：]+)", re.M)
_TITLE_ONLY = re.compile(r"^音乐[：:]\s*`(.+?)`", re.M)
_TIME_RANGE = re.compile(r"`(.+?)`.+?(\d+):(\d{2})-(?:(\d+):(\d{2})|结束)")
_TRANSITION = re.compile(r"^过渡[：:]\s*(.+)$", re.M)
# 音乐段块的可选 `画面:` 行：指定画面来源（如 `S01E01 0:00` = 从该集该秒切；
# 跨番期可加番名前缀 `罪恶王冠 S01E01 0:00`，render._source_path 解析）。
# 不写 = 上一段最后一帧定格。这是内容声明，换期照写即可。
_VISUAL = re.compile(r"^画面[：:]\s*(.+)$", re.M)
# 段落 9 那种「音乐: `Planetes` 继续播放至完整版结束」——自然收尾标记
_NATURAL = re.compile(r"^音乐[：:]\s*`(.+?)`.+?(?:自然|完整版结束|继续播放)", re.M)
# 自然收尾的画面声明（2026-09-08 皮套囚徒期）：收尾事件默认继承同曲最后一个
# 前景块的画面源并向后续播——前景块挂 4 分钟 MV 时，230s 收尾必然越界。
# `收尾画面: <番> SxxEyy/SPxx mm:ss` 显式指定长源，不写维持继承行为不变。
_OUTRO_VISUAL = re.compile(r"^收尾画面[：:]\s*(.+)$", re.M)
# ADR-0013 形态 2（音画同源）：`源片原声: `EGOIST SP04` 00:21.60-00:41.60`。
# 该块不查 CD 曲库、不产音乐床事件——声音与画面切自同一源片同一时间码，
# 音乐床在这个槽位天然静音（无事件），人声轨也静音（非段落槽），原声独占。
_AVSYNC = re.compile(
    r"^源片原声[：:]\s*`(.+?)`\s*(\d+):(\d{2}(?:\.\d+)?)-(\d+):(\d{2}(?:\.\d+)?)", re.M)
_AVSYNC_FLAG = re.compile(r"^音画同源[：:]\s*是\s*$", re.M)
# D86：同源块切自番剧集（SxxEyy）时，渲染默认把该集字幕索引里落在窗口内的中文台词烧进去；
# `原声字幕: 关` 关掉（例如截一段 OP 原曲不想要歌词字幕）。只认「开 / 关」，只许出现在同源块里。
_SRC_SUBS = re.compile(r"^原声字幕[：:]\s*(.*?)\s*$", re.M)
# 背景铺底块（2026-09-08 皮套囚徒期，对齐 archive/03-music-cues.md 的乐章设计）：
# 「无前景试听、纯 BGM 铺底」的声明——既有的「前景试听后降为 BGM」表达不了
# 「段 1–4 片头前奏铺底」「段 17–20 英雄前奏铺底」这类没有前景的段落，
# 只能新开一类零时长块：不占成片时间轴、只做 BGM 边界与铺底事件。
_STATUS_BGM = re.compile(r"^状态[：:]\s*背景铺底", re.M)
# 铺底块的时间行：`音乐: `曲名` 完整版 MM:SS`（只写起点，覆盖到下一个音乐段）；
# 也允许 `MM:SS-MM:SS` 显式封顶（封顶是明示意图，截断留空隙不算静默失败）。
_BGM_TIME = re.compile(r"`(.+?)`.+?(\d+):(\d{2}(?:\.\d+)?)(?:-(?:(\d+):(\d{2}(?:\.\d+)?)|结束))?\s*$", re.M)
_JOIN = re.compile(r"^同曲衔接[：:][ \t]*(.*)$", re.M)
_MV_SYNC = re.compile(r"^MV同步[：:][ \t]*(.*)$", re.M | re.I)
# 可选展示歌名覆盖（主要用于音画同源试看块：`曲名: 六等星の夜` 或 `曲名: 无`）
_MUSIC_DISPLAY = re.compile(r"^曲名[：:][ \t]*(.*?)[ \t]*$", re.M)
_HEADING_WITH_TITLE = re.compile(
    r"^##\s*音乐段\s*([^\s·:：]+)(?:[ \t]*(?:[·:：][ \t]*|[ \t]+)(.*?))?[ \t]*$",
    re.M,
)
_SOUNDBITE_ANY_HEAD = re.compile(r"^##\s*原声段(.*)$", re.M)
_SOUNDBITE_HEAD = re.compile(
    r"^##\s*原声段[ \t]*([^\s·:：]+)(?:[ \t]*(?:[·:：][ \t]*|[ \t]+)(.*?))?[ \t]*$",
    re.M,
)
_SOUNDBITE_SRC = re.compile(
    r"^来源[：:]\s*`(.+?)`\s*(\d{1,3}):(\d{2}(?:\.\d+)?)-(\d{1,3}):(\d{2}(?:\.\d+)?)[ \t]*$",
    re.M,
)
_SOUNDBITE_SRC_KEY = re.compile(r"^来源[：:]", re.M)
_SOUNDBITE_VISUAL = re.compile(r"^(画外音画面|画面)[：:][ \t]*(.*?)[ \t]*$", re.M)
_SOUNDBITE_FADE = re.compile(r"^淡入出[：:][ \t]*(.*?)[ \t]*$", re.M)
_SOURCE_TAG_RE = re.compile(
    rf"^(?:.+?\s+)?(?:S\d{{1,2}}E{EP_NUM_LOOSE}|SP{SP_NUM_LOOSE}(?:[-_][^\s:]+)?)$",
    re.I,
)
_VISUAL_TC_RE = re.compile(
    rf"^(?:.+?\s+)?(?:S\d{{1,2}}E{EP_NUM_LOOSE}|SP{SP_NUM_LOOSE}(?:[-_][^\s:]+)?)\s+"
    rf"(?:\d{{1,3}}:\d{{2}}(?:\.\d+)?|\d+(?:\.\d+)?)$",
    re.I,
)


@dataclass
class MusicBlock:
    """`## 音乐段 Mx` 块解析结果。"""

    label: str
    title: str
    t0: float
    t1: float | None        # None = 到曲目结束
    after: str              # 'bgm' 降为 BGM / 'fade' 淡出 / 'end' 自然播放至结束
    visual: str | None      # `画面:` 行（如 "S01E01 0:00"）；None = 上一段定格
    avsync: str | None = None  # 形态 2 源片标签（如 "EGOIST SP04"）；None = 形态 1 CD 试听
    bgm_only: bool = False     # True = 背景铺底块（零时长，只产 BGM 事件与边界）
    src_subs: bool = True      # D86：同源块是否配原片字幕（`原声字幕: 关` → False）
    heading_title: str | None = None   # 标题 `·` 后的副题（供未写 `曲名:` 的同源音乐块兜底）
    music_display: str | None = None   # 显式 `曲名:` 覆盖（「无/关」表示隐藏右上角浮标）
    src_subs_explicit: bool = False    # 是否显式写了 `原声字幕: 开`（用于 SPxx 缺索引硬报错）
    join: str = ""  # 空值只吸收整秒误差；连续 / 跳转明确指定意图
    mv_sync: bool = False


@dataclass
class SoundbiteBlock:
    """`## 原声段 Cx` 块解析结果（同期声 / 采访片段一等公民）。"""

    label: str
    source: str                 # 源片标签（如 "奥本海默 SP01" 或 "S01E01"）
    t0: float
    t1: float
    src_subs: bool = True       # 默认开；`原声字幕: 关` → False
    src_subs_explicit: bool = False  # True = 显式写了 `原声字幕: 开`
    visual: str | None = None   # 可选压画面 B-roll（如 "奥本海默 SP02 00:05.00"）；None = 音画同源
    fade_s: float = SOUNDBITE_FADE_S
    heading_title: str | None = None


def _to_sec(m: int, s: str) -> float:
    return m * 60 + float(s)


def _bed_boundary(timeline: list[dict], i: int) -> tuple[float, dict | None]:
    """下一个「真正的音乐段」开始的成片位置（铺底/降为 BGM 的覆盖终点）。

    **音画同源槽不算边界**——它是「让路」不是「交接」：槽前槽后是同一首床，
    中间静音 19 秒（_lets_way 切段）。旧实现把槽当边界，于是铺底事件在槽口
    提前结束、槽后再无人接管（第二期实测：段落 38-43 整段无音乐）。
    没有下一个音乐段就铺到时间轴末尾。
    """
    nxt = next((x for x in timeline[i + 1:]
                if x["kind"] == "music" and not x.get("avsync")), None)
    end = nxt["start"] if nxt else timeline[-1]["start"] + timeline[-1]["dur"]
    return end, nxt


def _lets_way(film0: float, film1: float, t0: float,
              slots: list[tuple[float, float]]) -> list[tuple[float, float, float]]:
    """BGM 成片区间 [film0, film1) 按音画同源槽切段 → [(成片起点, 曲内起点, 时长)]。

    **同源槽只让路，不终止床。** ADR-0013 只要求「槽内底层 BGM 完全静音」
    为源片原声让路，没说槽后不再出声——旧实现把槽当成「下一个音乐段」的
    边界，于是槽后所有段落永久失去床（2026-09-13 第二期实测：同源槽插进
    段落 37-38 后，段落 38-43 整段无音乐）。这里把槽按**暂停**处理：槽内
    曲内位置冻结（听众听到的是一首不被打断的歌，不是静掉 19 秒），槽后从
    槽前的位置接续。

    返回的段在成片上互不相邻（中间隔着槽），渲染端 `_runs` 的合并条件要求
    成片位置也连续，因此不会把它们粘回一个 run——槽位保持静音。
    """
    out: list[tuple[float, float, float]] = []
    f, pos = film0, t0
    # 槽位只要与 [film0, film1) 有交集（含紧接 film0 起点）就必须让路，禁止严格 < 漏切导致 BGM 压原声播
    for a, b in sorted(s for s in slots if s[1] > film0 + 1e-6 and s[0] < film1 - 1e-6):
        a, b = max(a, film0), min(b, film1)
        if a - f > 1e-6:
            out.append((f, pos, a - f))
            pos += a - f
        f = max(f, b)
    if film1 - f > 1e-6:
        out.append((f, pos, film1 - f))
    return out


def parse_script_music(path: Path) -> list[MusicBlock]:
    """解析 02-script.md 里全部 `音乐段` 块。

    `过渡:` 行决定 after（缺行/不认识的值直接报错——审查 B3：静默兜底
    fade 会让「自然播放下一首」被误判成 end）：
    - 「降为 BGM」→ bgm（同一音轨降音量继续覆盖其后段落）
    - 「自然播放/自然结束」→ end（播到曲目结束）
    - 其余 → fade（淡出 / 自然进入下一首）
    """
    text = path.read_text(encoding="utf-8")
    blocks: list[MusicBlock] = []
    for m in _HEADING_WITH_TITLE.finditer(text):
        nxt_m = re.search(r"\n(?:##\s+|###\s*子节)", text[m.end():])
        nxt = m.end() + nxt_m.start() if nxt_m else -1
        body = text[m.end():nxt] if nxt != -1 else text[m.end():]
        heading_title = (m.group(2) or "").strip() or None
        disp_m = _MUSIC_DISPLAY.search(body)
        if disp_m:
            music_display = disp_m.group(1).strip()
            if not music_display:
                raise SystemExit(
                    f"FAIL 音乐段 {m.group(1)} 的 `曲名:` 不能为空（隐藏请写 `曲名: 无`）"
                )
        else:
            music_display = None

        bed = _STATUS_BGM.search(body)
        joins = [s.strip() for s in _JOIN.findall(body)]
        if joins and (not bed or joins not in (["连续"], ["跳转"])):
            raise SystemExit(f"FAIL 音乐段 {m.group(1)} 同曲衔接仅限铺底，写一次「连续」或「跳转」")
        sync = [s.strip() for s in _MV_SYNC.findall(body)]
        if sync and (bed or sync != ["是"] or _AVSYNC.search(body)):
            raise SystemExit(f"FAIL 音乐段 {m.group(1)} MV同步仅限曲库前景，写一次「MV同步: 是」")
        if bed:
            # 背景铺底块：无前景、零时长，只声明「从这里起铺哪首到哪」。
            # 不需要 `过渡:`（语义钉死：铺底到下一个音乐段）；
            # 不许带 `画面:`/`源片原声:`（不占画面槽，写了就是笔误）。
            tm = _BGM_TIME.search(body)
            if not tm:
                raise SystemExit(
                    f"FAIL 音乐段 {m.group(1)}（背景铺底）的 `音乐: `行时间解析失败"
                    f"（应为 `音乐: `曲名` 完整版 MM:SS` 或 `MM:SS-MM:SS`）")
            if _VISUAL.search(body) or _AVSYNC.search(body):
                raise SystemExit(
                    f"FAIL 音乐段 {m.group(1)}（背景铺底）不许写 `画面:` 或 `源片原声:`——"
                    f"铺底块不占画面槽，写了就是把它当成了前景块")
            t0 = _to_sec(int(tm.group(2)), tm.group(3))
            t1 = None if tm.group(4) is None else (
                _to_sec(int(tm.group(4)), tm.group(5)))
            if t1 is not None and t1 <= t0:
                raise SystemExit(
                    f"FAIL 音乐段 {m.group(1)}（背景铺底）时间区间为空：{t0:.2f}-{t1:.2f}s")
            capped = t1 is not None or tm.group().rstrip().endswith("-结束")
            if joins == ["连续"] and capped:
                raise SystemExit(f"FAIL 音乐段 {m.group(1)} 同曲衔接: 连续 不允许指定铺底终点")
            join = joins[0] if joins else ("跳转" if capped else "")
            blocks.append(MusicBlock(m.group(1), tm.group(1), t0, t1, "bgm",
                                     None, bgm_only=True, join=join,
                                     heading_title=heading_title,
                                     music_display=music_display))
            continue

        trans = _TRANSITION.search(body)
        if not trans:
            raise SystemExit(f"FAIL 音乐段 {m.group(1)} 缺 `过渡: `行")
        trans_text = trans.group(1)
        if "降为 BGM" in trans_text:
            after = "bgm"
        elif "自然播放" in trans_text or "自然结束" in trans_text:
            after = "end"
        elif "淡出" in trans_text or "自然进入下一首" in trans_text:
            after = "fade"
        else:
            raise SystemExit(
                f"FAIL 音乐段 {m.group(1)} 的 `过渡: `行不认识"
                f"（{trans_text}）——只认「降为 BGM / 自然播放(至结束) / 淡出」")
        vis = _VISUAL.search(body)
        visual = vis.group(1).strip() if vis else None

        av = _AVSYNC.search(body)
        subs_m = _SRC_SUBS.search(body)
        if subs_m and not av:
            raise SystemExit(
                f"FAIL 音乐段 {m.group(1)} 写了 `原声字幕:`，但它不是音画同源块——"
                f"这一行只对 `源片原声:` + `音画同源: 是` 的试看块有意义（D86）")
        if av:
            # 形态 2（音画同源，ADR-0013）：源片原声与画面切自同一源片同一时间码。
            # 三条硬校验全是「声明不完整/自相矛盾就当场报」，不许静默当形态 1 跑：
            if not _AVSYNC_FLAG.search(body):
                raise SystemExit(
                    f"FAIL 音乐段 {m.group(1)} 写了 `源片原声:` 但缺 `音画同源: 是`——"
                    f"两个声明必须成对出现（ADR-0013），单写一个视为笔误")
            if visual is not None and visual != "同源":
                raise SystemExit(
                    f"FAIL 音乐段 {m.group(1)} 音画同源块的 `画面:` 必须是「同源」"
                    f"（当前：{visual}）——画面切别处就不是同源，是笔误")
            if after != "fade":
                raise SystemExit(
                    f"FAIL 音乐段 {m.group(1)} 音画同源块的 `过渡:` 只认「淡出」——"
                    f"现场原声没有「同一音轨降为 BGM / 自然播放至结束」的语义")
            t0 = _to_sec(int(av.group(2)), av.group(3))
            t1 = _to_sec(int(av.group(4)), av.group(5))
            if t1 <= t0:
                raise SystemExit(
                    f"FAIL 音乐段 {m.group(1)} 源片原声时间区间为空："
                    f"{t0:.2f}-{t1:.2f}s")
            src_subs = True
            src_subs_explicit = False
            if subs_m:
                val = subs_m.group(1)
                if val not in ("开", "关"):
                    raise SystemExit(
                        f"FAIL 音乐段 {m.group(1)} 的 `原声字幕:` 只认「开 / 关」（当前：{val or '空'}）")
                src_subs = val == "开"
                src_subs_explicit = val == "开"
            blocks.append(MusicBlock(m.group(1), av.group(1).strip(),
                                     t0, t1, after, None,
                                     avsync=av.group(1).strip(), src_subs=src_subs,
                                     heading_title=heading_title,
                                     music_display=music_display,
                                     src_subs_explicit=src_subs_explicit))
            continue

        if sync and not _VISUAL_TC_RE.fullmatch(visual or ""):
            raise SystemExit(f"FAIL 音乐段 {m.group(1)} MV同步需要带源片和时间码的画面行")
        title_m = _TITLE_ONLY.search(body)
        if not title_m:
            raise SystemExit(f"FAIL 音乐段 {m.group(1)} 缺 `音乐: `行")
        tm = _TIME_RANGE.search(body)
        if not tm:
            # 审查 B2：时间解析失败静默回退 t0=0/t1=None（整曲从 0 播）——
            # 这正是本项目最恨的静默失败，直接报错指明块
            raise SystemExit(
                f"FAIL 音乐段 {m.group(1)} 的 `音乐: `行时间解析失败"
                f"（应为 `音乐: `曲名` 完整版 MM:SS-MM:SS` 或 `MM:SS-结束`）")
        t0 = _to_sec(int(tm.group(2)), tm.group(3))
        t1 = None if tm.group(4) is None else (
            _to_sec(int(tm.group(4)), tm.group(5)))
        blocks.append(MusicBlock(m.group(1), title_m.group(1), t0, t1, after,
                                 visual, heading_title=heading_title, mv_sync=bool(sync),
                                 music_display=music_display))
    return blocks


def _parse_soundbite_fade(raw: str, label: str, dur: float) -> float:
    cleaned = raw.strip()
    if cleaned.endswith(("秒", "s", "S")):
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        raise SystemExit(f"FAIL 原声段 {label} 的 `淡入出:` 不能为空（默认 {SOUNDBITE_FADE_S:g}s）")
    try:
        val = float(cleaned)
    except ValueError:
        raise SystemExit(f"FAIL 原声段 {label} 的 `淡入出:` 必须是秒数（当前：{raw!r}）") from None
    if not math.isfinite(val) or val < 0.0 or val > 5.0:
        raise SystemExit(f"FAIL 原声段 {label} 的 `淡入出:` 超出合法范围 [0, 5]s（当前：{val}）")
    if val * 2.0 > dur + 1e-6:
        raise SystemExit(
            f"FAIL 原声段 {label} 的 `淡入出:`（{val:g}s × 2）超过片段时长 {dur:.2f}s"
        )
    return round(val, 4)


def parse_script_soundbites(path: Path) -> list[SoundbiteBlock]:
    """解析 02-script.md 里全部 `## 原声段 <编号>` 块（同期声 / 采访片段一等公民）。"""
    text = path.read_text(encoding="utf-8")
    for raw_m in _SOUNDBITE_ANY_HEAD.finditer(text):
        line = raw_m.group(0).strip()
        if not _SOUNDBITE_HEAD.fullmatch(line):
            raise SystemExit(f"FAIL 原声段缺少编号（应为 `## 原声段 C1`）：{line!r}")

    blocks: list[SoundbiteBlock] = []
    seen_labels: set[str] = set()
    for m in _SOUNDBITE_HEAD.finditer(text):
        label = m.group(1)
        if label in seen_labels:
            raise SystemExit(f"FAIL 原声段编号重复：{label}")
        seen_labels.add(label)
        nxt_m = re.search(r"\n(?:##\s+|###\s*子节)", text[m.end():])
        nxt = m.end() + nxt_m.start() if nxt_m else -1
        body = text[m.end():nxt] if nxt != -1 else text[m.end():]
        heading_title = (m.group(2) or "").strip() or None

        src_m = _SOUNDBITE_SRC.search(body)
        if not src_m:
            if _SOUNDBITE_SRC_KEY.search(body):
                raise SystemExit(
                    f"FAIL 原声段 {label} 的 `来源:` 格式不对"
                    "（应为 `来源: `[池名] SxxEyy|SPxx` MM:SS.xx-MM:SS.xx`）"
                )
            raise SystemExit(
                f"FAIL 原声段 {label} 缺 `来源:` 行"
                "（应为 `来源: `[池名] SxxEyy|SPxx` MM:SS.xx-MM:SS.xx`）"
            )
        source_tag = src_m.group(1).strip()
        if not _SOURCE_TAG_RE.fullmatch(source_tag):
            raise SystemExit(
                f"FAIL 原声段 {label} 的 `来源:` 源片键格式不对（{source_tag!r}），"
                "应为 `[池名] SxxEyy` 或 `[池名] SPxx`"
            )
        t0 = _to_sec(int(src_m.group(2)), src_m.group(3))
        t1 = _to_sec(int(src_m.group(4)), src_m.group(5))
        if t1 <= t0:
            raise SystemExit(f"FAIL 原声段 {label} 来源时间区间为空：{t0:.2f}-{t1:.2f}s")
        dur = t1 - t0

        src_subs = True
        src_subs_explicit = False
        if subs_m := _SRC_SUBS.search(body):
            val = subs_m.group(1)
            if val not in ("开", "关"):
                raise SystemExit(
                    f"FAIL 原声段 {label} 的 `原声字幕:` 只认「开 / 关」（当前：{val or '空'}）"
                )
            src_subs = val == "开"
            src_subs_explicit = val == "开"

        visual: str | None = None
        vis_matches = list(_SOUNDBITE_VISUAL.finditer(body))
        if len(vis_matches) > 1:
            raise SystemExit(
                f"FAIL 原声段 {label} 重复声明了 `画面:`/`画外音画面:`（每块至多一条）"
            )
        if vis_matches:
            vis_field = vis_matches[0].group(1)
            raw_vis = vis_matches[0].group(2).strip()
            if not raw_vis:
                raise SystemExit(f"FAIL 原声段 {label} 的 `{vis_field}:` 不能为空（不写即默认音画同源）")
            if raw_vis != "同源":
                cleaned_vis = re.sub(r"`([^`]+)`", r"\1", raw_vis).strip()
                if not _VISUAL_TC_RE.fullmatch(cleaned_vis):
                    raise SystemExit(
                        f"FAIL 原声段 {label} 的 `{vis_field}:` 格式不对（{raw_vis!r}），"
                        "应为 `[池名] SxxEyy|SPxx MM:SS.xx` 或 `同源`"
                    )
                visual = cleaned_vis

        fade_s = SOUNDBITE_FADE_S
        if fade_m := _SOUNDBITE_FADE.search(body):
            fade_s = _parse_soundbite_fade(fade_m.group(1), label, dur)

        blocks.append(SoundbiteBlock(
            label=label,
            source=source_tag,
            t0=t0,
            t1=t1,
            src_subs=src_subs,
            src_subs_explicit=src_subs_explicit,
            visual=visual,
            fade_s=fade_s,
            heading_title=heading_title,
        ))
    return blocks


def has_timeline_blocks(path: Path) -> bool:
    """稿件是否包含任何独立时间轴块（`## 音乐段` 或 `## 原声段`）。"""
    return bool(parse_script_music(path) or parse_script_soundbites(path))


def _track_for(title: str, bgm: dict) -> dict:
    """稿子曲名 → bgm.json 的曲目记录。

    稿子写的是歌名（My Dearest），曲库键名可能带版本后缀
    （My Dearest (Album Mix)）。按前缀匹配，严格到只有一个命中。
    """
    tracks_map = bgm.get("tracks", {})
    if title in tracks_map:
        hits = [tracks_map[title]]
    else:
        hits = [rec for key, rec in tracks_map.items()
                if key.startswith(title) or title.startswith(key)]
    if len(hits) != 1:
        raise SystemExit(
            f"FAIL 曲库匹配「{title}」得到 {len(hits)} 个（必须恰好 1 个）")
    rec = hits[0]
    # 配置前置校验（2026-08-18 复盘②）：记录缺字段、文件不存在，在解析
    # 时间轴时当场报——本函数是所有曲目记录的唯一入口，不拦的话错会流到
    # 渲染中段的 ffmpeg（文件不存在）或音量算术（lufs 为 None 时 TypeError）
    for k in ("path", "dur", "lufs"):
        if rec.get(k) is None:
            raise SystemExit(
                f"FAIL 「{title}」在 config/bgm.json 的记录缺 `{k}`。"
                f"量法：python -m pipeline.bgm measure <文件>，结果补进曲目表")
    if not (paths.ROOT / rec["path"]).exists():
        raise SystemExit(
            f"FAIL BGM 文件不存在：{paths.ROOT / rec['path']}（「{title}」）\n"
            f"     检查 config/bgm.json 的 path，或重跑 `python -m pipeline.bgm extract` 分轨")
    return rec


def load_tracks_multi(episode: Path) -> dict:
    """跨番/企划池加载曲目表（同名排前面的池赢）。

    单番期只加载主番池；多番或企划志按池序合并，排前面的池优先。
    """
    from . import bgm
    anime = bgm.anime_of(episode)
    if anime is None:
        raise SystemExit("FAIL 试听型稿子需要 01-topic.md 的 `番: `字段")
    tracks: dict = {}
    pools = list(dict.fromkeys([anime] + bgm.animes_of(episode)))
    for pool in reversed(pools):
        tracks.update(bgm.load(pool).get("tracks", {}))
    if not tracks:
        raise SystemExit(f"FAIL 试听型稿子需要「{anime}」的曲库（config/bgm.json 的 tracks）")
    return {"tracks": tracks}


def build_timeline(episode: Path, manifest: dict, bgm: dict, script: Path | None = None) -> dict:
    """唯一入口：稿子标题顺序 → 成片时间轴 + 每曲事件序列。

    返回：
      {
        "total_duration": float,   # 成片总长（段落 + 音乐段占位 + 自然收尾）
        "segments": [              # 段落成片起点（字幕/人声/画面轨都要用它）
          {index, start, dur},
        ],
        "blocks": [                # 音乐段在成片里的占位（前景段）
          {label, title, start, dur, vol: "foreground", visual},
        ],
        "tracks": [                # 每首曲目的事件序列（曲目内位置）
          {name, path, lufs, events: [{t0, t1, vol, at}]},
        ],
      }

    事件语义：
      - vol=foreground：前景大音量，旁白停
      - vol=bgm：同音轨低音量 + 侧链闪避，覆盖其后段落（音画同源槽只让路，
        不终止床：槽内静音、槽后接续）
      - vol=natural：结尾自然播放（同前景音量），播到曲目结束
      - 事件之间曲目内位置不连续 = 跳点（渲染时事件边界淡入淡出衔接）
    """
    script = script or episode / "02-script.md"   # check_script 也拿草稿来算（D133）
    text = script.read_text(encoding="utf-8")
    music_list = parse_script_music(script)
    sb_list = parse_script_soundbites(script)
    blocks = {b.label: b for b in music_list}
    sb_blocks = {b.label: b for b in sb_list}
    dup_labels = set(blocks) & set(sb_blocks)
    if dup_labels:
        raise SystemExit(f"FAIL 音乐段与原声段编号冲突：{', '.join(sorted(dup_labels))}")
    segs = {int(m.group(2)): m.group(2)
            for m in _HEAD.finditer(text) if m.group(1) == "段落"}

    # 稿子里段落/音乐段/原声段的出现顺序 → 成片占位
    timeline: list[dict] = []
    t = 0.0
    for m in _HEAD.finditer(text):
        kind, label = m.group(1), m.group(2)
        if kind == "段落":
            n = int(label)
            seg = next((s for s in manifest["segments"] if s["index"] == n), None)
            if seg is None:
                raise SystemExit(f"FAIL manifest 里没有段落 {n}")
            timeline.append({"kind": "seg", "n": n, "start": t,
                             "dur": seg["duration"]})
            t += seg["duration"]
        elif kind == "原声段":
            sb = sb_blocks[label]
            dur = sb.t1 - sb.t0
            timeline.append({
                "kind": "soundbite",
                "label": label,
                "title": sb.source,
                "t0": sb.t0,
                "t1": sb.t1,
                "dur": dur,
                "visual": sb.visual,
                "avsync": sb.source,
                "src_subs": sb.src_subs,
                "src_subs_explicit": sb.src_subs_explicit,
                "fade_s": sb.fade_s,
                "heading_title": sb.heading_title,
                "start": t,
            })
            t += dur
        else:
            b = blocks[label]
            if b.bgm_only:
                # 背景铺底块：零时长占位——不占成片时间轴，只做 BGM 边界与铺底事件
                timeline.append({"kind": "music", "bgm_only": True,
                                 "label": label, "title": b.title,
                                 "t0": b.t0, "t1": b.t1,
                                 "dur": 0.0, "start": t,
                                 "music_display": b.music_display})
                continue
            if b.avsync:
                # 形态 2：不查 CD 曲库（源片不在 bgm.json），越界由 render 切片的
                # 截取守卫与音轨抽取校验当场报（E11）。
                timeline.append({"kind": "music", "label": label,
                                 "title": b.title, "t0": b.t0, "t1": b.t1,
                                 "dur": b.t1 - b.t0,
                                 "after": b.after, "visual": b.visual,
                                 "avsync": b.avsync, "src_subs": b.src_subs,
                                 "src_subs_explicit": b.src_subs_explicit,
                                 "heading_title": b.heading_title,
                                 "music_display": b.music_display,
                                 "start": t})
                t += b.t1 - b.t0
                continue
            t1 = b.t1 if b.t1 is not None else _track_for(b.title, bgm)["dur"]
            if not (0.0 <= b.t0 < t1 <= _track_for(b.title, bgm)["dur"] + 1e-6):
                # 审查 B5：t0/t1 越界不拦的话，ffmpeg -ss 出空流，报错离病根很远
                raise SystemExit(
                    f"FAIL 音乐段 {label} 时间越界：{b.t0:.1f}-{t1:.1f}s"
                    f"（曲目《{b.title}》全长"
                    f" {_track_for(b.title, bgm)['dur']:.1f}s）")
            timeline.append({"kind": "music", "label": label,
                             "title": b.title, "t0": b.t0, "t1": t1,
                             "dur": t1 - b.t0,
                             "after": b.after, "visual": b.visual,
                             "music_display": b.music_display,
                             "start": t})
            t += t1 - b.t0

    # 音画同源槽的成片区间：BGM 在这几段里静音让路（但不终止，见 _lets_way）
    slots = [(x["start"], x["start"] + x["dur"])
             for x in timeline if x.get("avsync")]

    # 段落块内的「音乐: `X` 继续播放至完整版结束」→ 自然收尾事件
    # （审查 B6：循环只迭代段落块，body 里不可能有 `音乐段` 标题——死条件已删；
    #  段落找不到时给干净 FAIL，不 TypeError 崩溃）
    naturals: list[tuple[str, float]] = []
    for label, body in _segment_bodies(text):
        nat = _NATURAL.search(body)
        if nat:
            seg_end = next((it for it in timeline if it["kind"] == "seg"
                            and it["n"] == int(label)), None)
            if seg_end is None:
                raise SystemExit(f"FAIL 段落 {label} 不在时间轴里")
            ovis = _OUTRO_VISUAL.search(body)
            naturals.append((nat.group(1),
                             seg_end["start"] + seg_end["dur"],
                             ovis.group(1).strip() if ovis else None))

    # 每曲事件序列
    track_evs: dict[str, list[dict]] = {}
    order: list[str] = []
    for i, it in enumerate(timeline):
        if it["kind"] != "music":
            continue
        if it.get("bgm_only"):
            # 铺底块 → BGM 事件：覆盖到下一个音乐段（含前景/同源/铺底块），
            # 没有下一个就铺到时间轴末尾。声明了上限（t1）的按上限截——
            # 封顶是明示意图，与「不许静默截短」不冲突。
            # 同源槽不是铺底边界：槽内静音、槽后接续（_lets_way）
            title = it["title"]
            if title not in order:
                order.append(title)
            evs = track_evs.setdefault(title, [])
            nxt_start, nxt = _bed_boundary(timeline, i)
            spans = _lets_way(it["start"], nxt_start, it["t0"], slots)
            mode = blocks[it["label"]].join
            same = nxt and not nxt.get("bgm_only") and nxt["title"] == title
            if mode == "连续" and (not same or not spans):
                raise SystemExit(f"FAIL {it['label']} 同曲衔接需要有效铺底和紧随的同曲前景")
            join = None
            if same and spans and mode != "跳转":
                # 旧稿只支持整秒，截断误差 <1s；更大的跳转不猜意图。
                start = nxt["t0"] - sum(d for _, _, d in spans)
                if mode == "连续" or abs(start - it["t0"]) < 1 - 1e-6:
                    if start < -1e-6:
                        raise SystemExit(f"FAIL {it['label']} 接 {nxt['label']} 反推到曲首之前，"
                                         "请缩短铺底或明确写 同曲衔接: 跳转")
                    spans = _lets_way(it["start"], nxt_start, max(0, start), slots)
                    join = nxt["label"]
            for at_, pos_, dur_ in spans:
                if it["t1"] is not None:
                    dur_ = min(dur_, it["t1"] - pos_)
                if dur_ <= 1e-6:
                    continue
                ev_item: dict = {"t0": pos_, "t1": pos_ + dur_, "vol": "bgm",
                                 "at": at_, "underlay": True}
                if it.get("music_display"):
                    ev_item["music_display"] = it["music_display"]
                if join and abs(at_ + dur_ - nxt_start) < 1e-6:
                    ev_item["join"] = join
                evs.append(ev_item)
            continue
        if it.get("avsync"):
            # 形态 2 只占时间槽，不进曲目事件序列——它的声音来自源片原声切片，
            # 音乐床在该槽位保持静音（ADR-0013：BGM 完全静音让路）。
            continue
        title = it["title"]
        if title not in order:
            order.append(title)
        evs = track_evs.setdefault(title, [])
        t0, t1 = it["t0"], it["t1"]
        disp_extra = {"music_display": it["music_display"]} if it.get("music_display") else {}
        evs.append({"t0": t0, "t1": t1, "vol": "foreground", "at": it["start"], **disp_extra})
        if it["after"] == "bgm":
            # BGM 从前景结束点继续，覆盖到**下一个真正的音乐段开始**
            # （BGM 是给旁白让路的铺底，旁白段落之间由下一个音乐段接管）。
            # 同源槽只让路不终止：按槽切段，槽内静音、槽后从原位接续。
            nxt_start, _ = _bed_boundary(timeline, i)
            for at_, pos_, dur_ in _lets_way(it["start"] + (t1 - t0), nxt_start,
                                             t1, slots):
                evs.append({"t0": pos_, "t1": pos_ + dur_, "vol": "bgm",
                            "at": at_, **disp_extra})
        elif it["after"] == "end":
            evs.append({"t0": t1, "t1": None, "vol": "natural",
                        "at": it["start"] + (t1 - t0), **disp_extra})

    for title, at, ovis in naturals:
        if title not in order:
            order.append(title)
        evs = track_evs.setdefault(title, [])
        # natural 从当前曲目播放位置接续：查同曲最后一个事件的曲目内终点
        # 防御：若前序事件 t1 为 None（如前序也是 natural）或已超出全长，安全判定已播完
        rec = _track_for(title, bgm)
        dur_all = rec["dur"]
        # 续播起点取**前景链**最后一个事件的 t1：铺底事件（underlay）是另起的
        # 背景音乐用，不是「这首歌播到了哪」——拿它的 t1 续播会把自然收尾
        # 从 94s 错挪到 26.4s，总长随贴炸出目标带（2026-09-08 实测 733.7→801.2s）。
        chain = [e for e in evs if not e.get("underlay")]
        if chain:
            last_t1 = chain[-1]["t1"]
            tail_t = dur_all if last_t1 is None else float(last_t1)
        else:
            tail_t = 0.0
        if tail_t >= dur_all - 1e-6:
            raise SystemExit(
                f"FAIL 《{title}》在自然收尾前已经播完（已播至 {tail_t:.1f}s，"
                f"曲目全长 {dur_all:.1f}s），无法继续播放至完整版结束")
        # 收尾段是一整段连续音乐：中途切不出静音（同曲第二段 natural 的曲内终点
        # 会被下面的 t1=None→全长 改写），所以同源槽落进来就是现场原声被音乐床
        # 压着播（ADR-0013 禁止的两张皮），且没有任何报错。当期结构要改，不静默。
        nat_dur = dur_all - tail_t
        hit = next(((a, b) for a, b in slots
                    if a < at + nat_dur - 1e-6 and b > at + 1e-6), None)
        if hit:
            raise SystemExit(
                f"FAIL 音画同源槽落在《{title}》的自然收尾区间内："
                f"槽 {hit[0]:.1f}-{hit[1]:.1f}s，收尾 {at:.1f}-{at + nat_dur:.1f}s。\n"
                f"     收尾段无法中途静音，槽位落进去等于现场原声被音乐床压着播。\n"
                f"     把同源槽挪到最后一段落之前，或删掉这段自然收尾。")
        prev_disp = chain[-1].get("music_display") if chain else (evs[-1].get("music_display") if evs else None)
        disp_extra = {"music_display": prev_disp} if prev_disp else {}
        evs.append({"t0": tail_t, "t1": None, "vol": "natural", "at": at,
                    "visual": ovis, **disp_extra})

    # 解析曲目信息 + 修正 t1=None（曲目结束）
    tracks = []
    for title in order:
        rec = _track_for(title, bgm)
        dur_all = rec["dur"]
        evs = []
        for ev in track_evs[title]:
            e = dict(ev)
            if e["t1"] is None:
                e["t1"] = dur_all
            # natural 段的曲目内终点 = 曲目结束
            if e["vol"] == "natural":
                e["t1"] = dur_all
            if e["t0"] >= e["t1"]:
                raise SystemExit(
                    f"FAIL 《{title}》的事件时间倒错或负时长：{e['t0']:.1f}s - {e['t1']:.1f}s")
            # BGM 延续事件的终点 = 曲目内起点 + 成片 BGM 段时长，**可能超出
            # 曲目全长**（2026-08-16 审计 2-13）：渲染端 `-ss t0 -t dur` 对超界
            # 静默截短，中段音乐空缺，而 render 的时长校验只查音乐床总长
            # （amix longest 不变），测不出中段空洞。前景块自带越界校验
            # （上方 B5），这条延续路径漏了同类检查。
            if e["t1"] > dur_all + 1e-6:
                raise SystemExit(
                    f"FAIL 《{title}》的 BGM 延续段要播到曲目内 {e['t1']:.1f}s，"
                    f"但曲目全长只有 {dur_all:.1f}s。\n"
                    f"     超界部分会被 ffmpeg 静默截短，中段音乐空缺。"
                    f"把这一段的 `过渡: 降为 BGM` 改成 `淡出`，或缩短前景区间")
            evs.append(e)
        tracks.append({"name": title, "path": rec["path"],
                       "lufs": rec["lufs"], "events": evs})

    if not timeline:
        raise SystemExit("FAIL 稿子没有找到任何「## 段落」或「## 音乐段」")

    # 成片总长：稿子时间轴末尾 + 自然收尾段（natural 在最后一个段落之后，不在 timeline 里）
    natural_end = max(
        (e["at"] + e["t1"] - e["t0"]
         for tr in tracks for e in tr["events"] if e["vol"] == "natural"),
        default=0.0)

    return {
        "total_duration": max(
            timeline[-1]["start"] + timeline[-1]["dur"], natural_end),
        "segments": [{"index": it["n"], "start": it["start"],
                      "dur": it["dur"]}
                     for it in timeline if it["kind"] == "seg"],
        "blocks": [
            (
                {
                    "kind": "soundbite",
                    "label": it["label"],
                    "title": it["title"],
                    "start": it["start"],
                    "dur": it["dur"],
                    "vol": "soundbite",
                    "visual": it["visual"],
                    "avsync": it["avsync"],
                    "t0": it["t0"],
                    "fade_s": it["fade_s"],
                    **({"src_subs": False} if not it.get("src_subs", True) else {}),
                    **({"src_subs_explicit": True} if it.get("src_subs_explicit") else {}),
                    **({"heading_title": it["heading_title"]} if it.get("heading_title") else {}),
                }
                if it["kind"] == "soundbite"
                else {
                    "label": it["label"],
                    "title": it["title"],
                    "start": it["start"],
                    "dur": it["dur"],
                    "vol": "foreground",
                    "visual": it["visual"],
                    **({"mv_sync": True, "t0": it["t0"]} if blocks[it["label"]].mv_sync else {}),
                    **({"avsync": it["avsync"], "t0": it["t0"]}
                       if it.get("avsync") else {}),
                    # D86：只在关掉时带键——默认开，旧期的计划字典逐键不变
                    **({"src_subs": False}
                       if it.get("avsync") and not it.get("src_subs", True) else {}),
                    **({"src_subs_explicit": True}
                       if it.get("avsync") and it.get("src_subs_explicit") else {}),
                    **({"heading_title": it["heading_title"]}
                       if it.get("avsync") and it.get("heading_title") else {}),
                    **({"music_display": it["music_display"]}
                       if it.get("music_display") else {}),
                }
            )
            for it in timeline
            if (it["kind"] == "music" and not it.get("bgm_only"))
            or it["kind"] == "soundbite"
        ],
        "tracks": tracks,
        "has_music_blocks": bool(music_list),
    }

def _segment_bodies(text: str):
    """按文档顺序产出每个 `## 段落 N` 块的 (标签, 块体)。

    块体 = 该标题与下一个 `## ` 之间的正文。段落块里的
    `音乐: `X` … 继续播放至完整版结束` 与 `收尾画面:` 都住在这里，所以
    `build_timeline` 与本模块的 `natural_outro_tail` 共用这一套切块——
    免得两处对「哪一行算收尾声明」各有一套理解。
    """
    for m in re.finditer(r"^##\s*段落\s*(\S+)", text, re.M):
        nxt_m = re.search(r"\n(?:##\s+|###\s*子节)", text[m.end():])
        nxt = m.end() + nxt_m.start() if nxt_m else -1
        yield m.group(1), (text[m.end():nxt] if nxt != -1 else text[m.end():])


def natural_outro_tail(episode: Path, blocks: list[MusicBlock]) -> float:
    """自然收尾还要播多久（秒）＝ 曲目全长 − 同曲前景链已播到的曲内位置。

    **只认稿子里声明的那一首**（`音乐: `X` … 播放至完整版结束`）。旧实现在正文里
    扫「第一个出现过的曲名」，而 `break` 只跳出内层循环——跨番期每个池各加一次：
    2026-09-13 三期实测，EGOIST 的《最後の花弁》与 罪恶王冠 的《Departures》各被算
    一遍（124s + 166s），而稿子声明的收尾曲其实是《Last Song》（真值 166s），虚高 124s。
    虚高的代价不是数字难看：它把时长门禁的字符带两端各压窄 ~617 字（音乐算得越多，
    留给口播的时间越少），而那个带子是「还能删多少字」的唯一依据。

    没有声明返回 0.0；声明的曲目不在曲库里则 `_track_for` 当场报 FAIL——**不静默估 0**，
    那种曲子本来也渲染不出来，早点报比渲染到一半才发现好。
    """
    script = episode / "02-script.md"
    if not script.exists():
        return 0.0
    title = None
    for _, body in _segment_bodies(script.read_text(encoding="utf-8")):
        if nat := _NATURAL.search(body):
            title = nat.group(1)
            break
    if title is None:
        return 0.0
    rec = _track_for(title, load_tracks_multi(episode))
    played = max((b.t1 for b in blocks if b.title == title and b.t1 is not None),
                 default=0.0)
    return max(0.0, float(rec["dur"]) - played)


def bgm_source_issue(blocks: list[MusicBlock],
                     topic_list: list[tuple[str, float | None, float]] | None) -> tuple[str, str] | None:
    """BGM 出处对不对得上（D89）。返回 `("FAIL"|"WARN", 说明)`，没问题返回 None。纯函数。

    稿件一旦有 `## 音乐段`，渲染就走试听型时间轴（`render._maybe_music_plan`），BGM 只认稿件里
    「背景铺底」与「降为 BGM」的块，01-topic.md 的 `BGM:` 列表**整个不生效**。此前这件事是静默的：
    《束胸力学》只插了一个更衣室试看段，全片 BGM 就没了，直到渲染最后一步才报「音乐床时长
    91.8s != 应达 296.4s——有轨没接时间轴」，AVA 试了 29 次工具才查到原因。

    - 没有音乐段：普通期，01 的列表照常生效 → None
    - 有音乐段、没有任何块产 BGM、01 写了列表 → FAIL，并给出照抄即可的铺底块
    - 有铺底 / 降为 BGM 块、01 还留着列表 → WARN（两处说法打架，改错地方的概率很高）
    """
    if not blocks:
        return None
    beds = [b for b in blocks if b.after == "bgm" and not b.avsync]   # 铺底块的 after 也是 bgm
    if beds:
        if topic_list:
            return ("WARN", "01-topic.md 的 `BGM:` 列表在本期不生效：稿件有音乐段，BGM 以稿件里的"
                            f"铺底 / 降为 BGM 块为准（{'、'.join(b.label for b in beds)}）。"
                            "建议删掉 01 里的列表，免得以后改错地方")
        return None
    if not topic_list:
        return None
    lines = []
    for i, (title, at, offset) in enumerate(topic_list, 1):
        where = ("放在 `## 段落 1` 之前" if i == 1 and at in (None, 0)
                 else f"放在原定 @{at:g} 秒处对应的段落之前" if at is not None
                 else "放在要换曲的那一段之前")
        mm, ss = divmod(int(offset), 60)
        lines.append(f"     ## 音乐段 B{i} · 背景铺底      ← {where}\n"
                     f"     音乐: `{title}` 完整版 {mm:02d}:{ss:02d}\n"
                     f"     状态: 背景铺底")
    return ("FAIL",
            "稿件有音乐段（试听型时间轴），01-topic.md 的 `BGM:` 列表不会被拿来铺底——"
            "照现在的写法全片没有 BGM，渲染到最后一步才会报「音乐床时长不对」。\n"
            "     把 BGM 写成稿件里的背景铺底块（试看 / 音画同源段期间 BGM 自动暂停，结束后接着放）：\n"
            + "\n\n".join(lines))


#: 无音乐空档的容差（2026-10-24 人定 1 s，D133）：人定「不留空档、严格算时」，留 1 s 给事件边界的淡入淡出
#: 交接与 ffprobe 取时长的误差。超过它的未覆盖区间就是成片里的一段干口播。
MUSIC_GAP_MAX_S = 1.0


def music_gaps(plan: dict) -> list[dict]:
    """`build_timeline` 的结果 → 成片里没有任何音乐的区间（D133）。

    覆盖 = 每首曲目的全部事件（前景 / 降为 BGM / 铺底 / 自然收尾，成片区间 `at`…`at + t1 − t0`）
    并上音画同源槽（槽内是源片原声，BGM 按设计让路，不算空档）。返回
    `[{start, end, dur, segments: [段号, …]}]`，按成片时间排序，不做阈值筛选——阈值由调用方用
    MUSIC_GAP_MAX_S 判，配音前的结构判定（每段极短时长）另有口径。
    """
    covered = [(e["at"], e["at"] + (e["t1"] - e["t0"])) for tr in plan["tracks"] for e in tr["events"]]
    covered += [(b["start"], b["start"] + b["dur"]) for b in plan["blocks"] if b.get("avsync")]
    covered.sort()
    gaps: list[tuple[float, float]] = []
    t = 0.0
    for a, b in covered:
        if a > t + 1e-6:
            gaps.append((t, a))
        t = max(t, b)
    if plan["total_duration"] > t + 1e-6:
        gaps.append((t, plan["total_duration"]))
    return [{"start": a, "end": b, "dur": b - a,
             "segments": [s["index"] for s in plan["segments"]
                          if s["start"] < b - 1e-6 and s["start"] + s["dur"] > a + 1e-6]}
            for a, b in gaps]


def describe_gaps(gaps: list[dict]) -> str:
    """空档 → 「段3–7（42.0 s）；段12（8.3 s）」，段号连续的写成区间。"""
    def span(segs: list[int]) -> str:
        if not segs:
            return "段落之间"
        return f"段{segs[0]}" if len(segs) == 1 else f"段{segs[0]}–{segs[-1]}"
    return "；".join(f"{span(g['segments'])}（{g['dur']:.1f} s）" for g in gaps)


# 跨模块公开契约（供 check_script.py 使用；转发以兼容既有测试 monkeypatch）
HEAD = _HEAD


def track_for(*args, **kwargs):
    return _track_for(*args, **kwargs)
