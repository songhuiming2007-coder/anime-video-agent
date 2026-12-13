"""素材检索排片（流程第 04 步）。

把稿件每段的 `查询` 送进字幕索引，按该段**配音的真实时长**排出够填满的片段，
产出 `04-clips.json` 交人抽检。

    python -m pipeline.clips data/episodes/<本期>

时长一律取自 `03-audio/manifest.json`，不用字数估算——CLAUDE.md「顺序不可交换：
必须先配音拿到每段真实时长，再排画面轨」。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from . import bgm, ingest_patch, paths, shots as _shots_mod, subindex as _subindex_mod, vindex
from .ingest import load_sources, load_sources_multi, sources_get
from .keys import EP_NUM_LOOSE, SP_NUM_LOOSE, format_key, normalize_key, parse_key, sp_key
from .subindex import INDEX_DIR, load_all, search

# 单个片段的下限。比这更短会闪，观众来不及看清画面。
MIN_CLIP = 2.5

# 台词开口前留一点，避免切进上一句的尾音
PAD = 0.25

# 检索命中判为「没找到」的分数线。
#
# **不是拍脑袋的数，是拿零假设组量出来的。** 2026-07-29 用 10 条本片绝不可能有的查询
# （驾驶机甲、法庭陈词、颠勺炒菜……）打这个索引，Top-1 落在 [0.276, 0.431]；
# 而稿件里 21 条真实查询落在 [0.468, 0.741]。两组不重叠，0.45 正好在中间。
#
# 别改成「越高越严」——早先试过用绝对分数当质量阈值，实测 0.532 的
# 「角色说讨厌对方那样的做法」命中的是「我讨厌你那么做」，近乎逐字。
# 低分不代表差，这条线只用来判「压根没找到」。
NO_MATCH = 0.45

# 取够多的候选，因为滑窗索引（window=2 step=1）会让 Top-2 常常只是 Top-1 挪一行，
# 跨段去重又会再吃掉一批。
TOPK = 24

# 两处画面被认为是同一处的间隔。判定用台词的**真实跨度**（`span`），
# 不用拉长到 MIN_CLIP 之后的 `dur`——后者是排版结果，不是画面身份。
# 2026-07-29 踩过：段 10 用 15:12「别再那样自我牺牲了」，自然跨度 2.4s 被拉到
# MIN_CLIP=2.5s 再加 1.0s 间隔，把 6 秒后段 11 要的 15:18「牺牲？开什么玩笑」
# 也圈掉了，段 11 因此无片可用。这两句是同一场对话的连续两句，本来就该各用各的镜头。
OVERLAP_GAP = 0.5

# presence 参与排序的带（ADR-0004）：相邻候选台词分差 ≤ 这条带子才视为
# 「同一档」，用在场分 tie-break；差超过带子，台词分绝对优先。量纲 = bge 余弦
# 在「同一语义、不同措辞」的查询下的分数波动，2026-08-09 实测回填：本期
# 20 段查询 × 2 个同义改写变体，对同一 top-1 候选打分，40 对分差
# min 0.000 / median 0.060 / P75 0.109 / max 0.243。取中位数：台词分差
# 不超过噪声中位数 = 排序本来就不可区分，presence 才发言；超过 = 台词分是
# 可靠信号，presence 无权翻盘。0.03 是拍脑袋初值，被实测推翻（噪声是它两倍）。
PRESENCE_BAND = 0.06

# 锚点时间码（ADR-0008）：`锚点: S01E01 17:50` 或区间 `S01E01 17:50-18:20`。
# 分钟允许三位（剧场版 96:08 之类），秒固定两位、允许小数秒。
# 可选番名前缀（跨番混剪，2026-09-06）：`锚点: 罪恶王冠 S01E01 17:50`，
# 不写番名默认主番（01-topic.md 番字段第一个 / 素材番剧块第一个）。
# SP 特典集（ADR-0010 决策二，2026-09-07；支持语义后缀如 SP41-ninelie）：`锚点: EGOIST SP01 108:45`，
# 集号位写 `SP` + 1–3 位数字（D127：满 99 进三位）即指向企划池里的非番剧素材（MV/Live/物证）。
# 组号全部具名：anime/season/episode/sp/m0/s0/m1/s1——sp 与 season/episode 互斥。
_ANCHOR = re.compile(
    rf"^(?:(?P<anime>.+?)\s+)?"
    rf"(?:S(?P<season>\d{{1,2}})E(?P<episode>{EP_NUM_LOOSE})|SP(?P<sp>{SP_NUM_LOOSE})(?:[-_][^\s:]+)?)\s+"
    rf"(?P<m0>\d{{1,3}}):(?P<s0>\d{{2}}(?:\.\d+)?)"
    rf"(?:\s*[-–~～]\s*(?P<m1>\d{{1,3}}):(?P<s1>\d{{2}}(?:\.\d+)?))?$", re.I)

# 锚点字段值可续行（单段多锚点蒙太奇，2026-09-07）：`锚点:` 一行写不下时，
# 后续的缩进行都是锚点列表的一部分，直到下一个已知字段、空行或段落块尾。
# 已知字段名用否定前瞻排除，防止把下一行 `查询:` 吞进锚点里。
_ANCHOR_FIELD = re.compile(
    r"^\s*锚点[：:][ \t]*([^\n]+(?:\n[ \t]+(?!\s*(?:查询|备选|人物|场景|集|画面|画外音画面|锚点|复用|角标|头衔|来源|原声字幕|淡入出)[：:])[^\n]*)*)",
    re.M)


def _ep_key(season: int | None, episode: int) -> str:
    """(season, episode) → 片源登记键。season=None 是 SP 特典集：episode 即 SP 号。

    **不能用 season=0 占 SP 的位**：sources.json 里 S00E0x 已经是 OVA 的既有登记
    （东京喰种、伪恋），0 被占了。None 与 0 在 `_overlaps` / by_ep 的元组比较里
    自然分开，键格式化全部走这里一处，别处不许自己拼。
    """
    return format_key(season, episode)


def _anchor_items(raw_field: str) -> list[str]:
    """锚点字段原文 → 锚点条目列表：逗号（半/全角）与续行都是分隔符。

    `锚点: 无 …` 不在此列——调用方先判 `无` 再调这里（无的理由里可以有逗号）。
    """
    return [x.strip()
            for line in raw_field.splitlines()
            for x in re.split(r"[,，]", line)
            if x.strip()]


def _parse_anchor(raw: str, seg_no: int, animes: list[str] | None = None,
                  extra_pools: list[str] | None = None) -> dict | None:
    """`锚点` 字段原文 → {anime, season, episode, t0, t1, raw}；`锚点: 无 …` 返回 None。

    ADR-0008：锚点是番剧笔记里的分钟级剧情时间码，排片的一等公民——
    双塔检索只证「用词相近」，锚点是写稿阶段就锁定的 Ground Truth。
    `锚点: 无` 必须带理由（机检查），这里只认字。

    番名前缀（2026-09-06）：写了就必须在 01-topic.md 声明的番表里
    （写错番名 = 画面指到另一部番的同季同集且全程不报错）；没写默认主番。
    `animes` 为空（读不到 01-topic.md）时不校验，前缀原样保留。

    SP 特典（ADR-0010 决策二，2026-09-07）：集号位 `SP01` 指向**企划名自己的
    素材池**（MV/Live/物证，`extra_pools` 传入，通常就是 `番:` 行的企划名）。
    SP 锚点不加番名前缀时默认企划池——SP 素材不挂在素材番名下。返回值的
    season 是 None（0 已被 OVA 的 S00E0x 占用，见 `_ep_key`）。
    """
    if raw.startswith("无"):
        return None
    m = _ANCHOR.fullmatch(raw)
    if not m:
        raise SystemExit(
            f"FAIL 段落 {seg_no} 的 `锚点` 写的是「{raw}」，机器认不了。\n"
            f"     写规范形 `S01E01 17:50`、区间 `S01E01 17:50-18:20` 或特典 `SP01 12:30`，\n"
            f"     跨番加番名前缀 `罪恶王冠 S01E01 17:50`；确实无剧情锚点可写 `锚点: 无（理由）`\n"
            f"     ——锚点是排片的确定性输入，写错 = 画面直接指到错误的时间码")
    is_sp = m.group("sp") is not None
    anime = m.group("anime")
    if anime is not None:
        anime = anime.strip()
        valid = list(animes or [])
        # SP 锚点允许指向企划池（extra_pools）：SP01 登记在企划名下；
        # 普通季集锚点不认企划名——企划没有 S01E01，认了只会推迟到运行期才炸
        if is_sp:
            valid += [p for p in (extra_pools or []) if p not in valid]
        if valid and anime not in valid:
            raise SystemExit(
                f"FAIL 段落 {seg_no} 的 `锚点` 指定了《{anime}》，但可用的番表是：\n"
                f"     {'、'.join(valid)}。番名写错 = 画面指到另一部番的同季同集且全程\n"
                f"     不报错——改锚点，或在 01-topic.md 补声明")
    elif is_sp and extra_pools:
        anime = extra_pools[0]                # SP 不写番名默认企划池
    elif animes:
        anime = animes[0]                     # 不写番名默认主番

    def _sec(mm: str, ss: str) -> float:
        return int(mm) * 60 + float(ss)

    t0 = _sec(m.group("m0"), m.group("s0"))
    t1 = _sec(m.group("m1"), m.group("s1")) if m.group("m1") else None
    if t1 is not None and t1 <= t0:
        raise SystemExit(
            f"FAIL 段落 {seg_no} 的 `锚点` 区间「{raw}」终点不在起点之后。\n"
            f"     区间写 `起点-终点`，如 `S01E01 17:50-18:20`")
    if is_sp:
        return {"anime": anime, "season": None, "episode": int(m.group("sp")),
                "t0": t0, "t1": t1, "raw": raw}
    return {"anime": anime, "season": int(m.group("season")),
            "episode": int(m.group("episode")),
            "t0": t0, "t1": t1, "raw": raw}


def parse_shots(path: Path, animes: list[str] | None = None,
                extra_pools: list[str] | None = None) -> list[dict]:
    """稿件 → 每段的 配音 / 查询 / 备选 / 人物 / 场景 / 集 / 锚点。

    `tts.parse_script` 只取配音，这里要连分镜一起拿，所以按段落块重新切。
    正则口径与 tts / check_script 保持一致：`## 段落 N` + `配音：`。

    `animes` 是 01-topic.md 声明的番表（跨番混剪，2026-09-06）：锚点写了
    番名前缀就对照它校验；None 时自己从 `path.parent` 读，读不到不校验。

    `人物` 与 `场景` 是 ADR-0003 加的通道选择器，二选一，都不写就是现状：

        画面：
          人物: 雪乃                    ← 台词检索 + 角色在场过滤
          查询: 雪之下同学 你果然什么都做得很好啊
          备选: 我只是习惯了而已

        画面：
          场景: 黄昏时分空无一人的天台     ← 画面语义检索，不看台词

    **ADR 原文写的字段名是 `画面`，实现改成了 `场景`**：稿件里 `画面：` 已经是
    包着 `查询/备选` 的块名，同名会让人和正则都分不清哪个是哪个。

    `锚点` 是 ADR-0008 加的排片主通道（2026-08-27）：番剧笔记的分钟级剧情
    时间码直通分镜——写了锚点的段不走检索（起点吸附到含锚点的镜头切点）；
    `锚点: 无（理由）` 是显式声明无锚点可用，退回台词检索作氛围补位。
    锚点自带集号，写了锚点 `集` 字段可省；两个都写且不一致当场报错。

    `集` 是 ADR-0004 加的检索约束（2026-08-09）：锁死本段检索的季/集，
    防止跨季/跨集语义高分顶掉正确画面。格式 `S01E07` / `S1E7`（归一化为
    `S01E07`），中文写法当场报错——集号是机器接口，写错 = 检索范围错了。
    """
    if animes is None:
        animes = bgm.animes_of(path.parent)
    text = path.read_text(encoding="utf-8")
    blocks = [
        re.split(r"^##\s+|^###\s*子节", raw_b, maxsplit=1, flags=re.M)[0]
        for raw_b in re.split(r"^##\s*段落\s*\S+\s*$", text, flags=re.M)[1:]
    ]
    out = []
    for i, b in enumerate(blocks, 1):
        vo = re.search(r"^配音[：:]\s*(.+)$", b, re.M)
        q = re.search(r"^\s*查询[：:]\s*(.+)$", b, re.M)
        alt = re.search(r"^\s*备选[：:]\s*(.+)$", b, re.M)
        who = re.search(r"^\s*人物[：:]\s*(.+)$", b, re.M)
        scene = re.search(r"^\s*场景[：:]\s*(.+)$", b, re.M)
        ep = re.search(r"^\s*集[：:]\s*(.+)$", b, re.M)
        anc = _ANCHOR_FIELD.search(b)
        if not vo:
            continue
        if who and scene:
            raise SystemExit(
                f"FAIL 段落 {i} 同时写了 `人物` 和 `场景`。**一段只走一个通道**"
                f"（ADR-0003）：台词分数和画面分数不是同一个量，并跑之后没有任何办法"
                f"把它们放在一起排序")
        ep_norm = None
        if ep:
            raw = ep.group(1).strip()
            ep_norm = normalize_key(raw)
            if ep_norm is None:
                raise SystemExit(
                    f"FAIL 段落 {i} 的 `集` 写的是「{raw}」，机器认不了。\n"
                    f"     写规范形 `S01E07` / `S01E100` 或特典 `SP01`（可带语义后缀），"
                    f"别写中文「第一季第七集」——集号是检索约束，写错 = 检索范围错了")
        anchor = None
        anchors = None
        anchor_none = False
        if anc:
            raw_field = anc.group(1).strip()
            if raw_field.startswith("无"):
                anchor_none = True              # 理由缺失由 check_script 拦
            else:
                # 单段多锚点蒙太奇（2026-09-07）：逗号/续行分隔的有序锚点列表，
                # 排片顺序 = 书写顺序。企划池（anime_of）始终排在 extra 首位，确保
                # 企划卷启用当期补丁池（*-patch）时，裸写 `SPxx` 仍默认归企划池而非被补丁池劫持。
                main = bgm.anime_of(path.parent)
                extra = ([main] if main else []) + [
                    p for p in (extra_pools or []) if p != main
                ]
                anchors = [_parse_anchor(x, i, animes, extra)
                           for x in _anchor_items(raw_field)]
                anchor = anchors[0]             # 单锚点时产物形状与旧版逐字节一致
                if who or scene:
                    raise SystemExit(
                        f"FAIL 段落 {i} 同时写了 `锚点` 和 `{'人物' if who else '场景'}`。"
                        f"锚点段不检索（ADR-0008），人物/场景过滤器用不上，"
                        f"写了只会被静默忽略——删掉其中一个")
                akeys = {_ep_key(a["season"], a["episode"]) for a in anchors}
                if ep_norm and akeys != {ep_norm}:
                    raise SystemExit(
                        f"FAIL 段落 {i} 的 `集`（{ep_norm}）与 `锚点`（{'、'.join(sorted(akeys))}）"
                        f"不是同一集。\n"
                        f"     两个字段指同一处剧情，写叉了排片必错——以引用核对为准改成一个")
                # 锚点自带集号，`集` 字段可省；多锚点跨集时段落集号无法单值化，留 None
                ep_norm = ep_norm or (list(akeys)[0] if len(akeys) == 1 else None)
        # SP 特典（MV/Live/物证）没有字幕索引，检索通道锁不到它——写 `集: SP01`
        # 又没给同段锚点，等价于让这段永远检索落空，当场报错而不是排到 no_match
        if ep_norm and ep_norm.startswith("SP") and not anchors:
            raise SystemExit(
                f"FAIL 段落 {i} 的 `集` 锁了 {ep_norm}，但 SP 特典没有字幕索引可检索，\n"
                f"     这段只能走锚点直通：写 `锚点: [番名] {ep_norm} mm:ss`")
        out.append({
            "index": i,
            "text": vo.group(1).strip(),
            "query": q.group(1).strip() if q else "",
            "alt": alt.group(1).strip() if alt else None,
            "person": who.group(1).strip() if who else None,
            "scene": scene.group(1).strip() if scene else None,
            "episode": ep_norm,
            "anchor": anchor,
            "anchor_none": anchor_none,
            **({"anchors": anchors} if anchors and len(anchors) > 1 else {}),
        })
    if not out:
        raise SystemExit(f"FAIL 没从 {path} 解析出任何段落")
    return out


def same_footage(a: dict, b: dict) -> bool:
    """两段素材是不是同一集（同一份片源）。`_overlaps` 与 `pipeline.crosscheck` 共用这一条规则。

    键是 (anime, season, episode) 三元组（2026-09-06 跨番改造）：跨番期两部番
    各自有 S01E01，按 (season, episode) 判会把不同番的画面误判撞车。
    anime 为 None 是旧产物/手写片段的「未知番」形态——单番期语义上跟谁都同番，
    按同一处画面判；run() 产出的 clip 必带 anime，None 只来自外部输入。
    所以不能做成元组键直接比相等（会丢掉 None 通配）。SP 的 season 为 None。
    """
    if (a.get("anime") is not None and b.get("anime") is not None
            and a["anime"] != b["anime"]):
        return False
    return (a["season"], a["episode"]) == (b["season"], b["episode"])


def _is_micro(c: dict) -> bool:
    """静态微动物证（扫图/图表/公告转出的单镜头微动视频）：同一物证可在不同段重复引用。

    显式标 `still`（D84：`acquire register` / `ingest_patch` 转图时登记）优先；
    没有标的老池仍按「SP 且片长 ≤ 8 s」代理（EGOIST 池 19 条微动全是 6.006 s，零漂移）。
    """
    return bool(c.get("sp")) and (bool(c.get("still")) or c.get("limit", 999) <= 8.0)


def _overlaps(cand, chosen) -> bool:
    """候选与已选片段是否指向同一处画面（同一集判定见 same_footage）。"""
    for c in chosen:
        if not same_footage(c, cand):
            continue
        # 静态微动物证（时长 ≤ 8s 的单镜头扫图/公信榜/公告）：纪录片在不同章节
        # 客观引用同一物证是正常合法的，不进排他去重。
        #
        # **≤ 8s 是代理判据，它实际读的是片子时长。** EGOIST 池里 19 个微动素材
        # 恰好全是 6.006006s，今天等价；换番/换素材时一个 12s 循环卡或静态图混进
        # 长片源，豁免会静默失效、伪重叠原样回来。D84 起转图入库时登记显式 `still` 标
        # （微动改 12 s 后代理必然失效），判据先读标、没有标的老池才退回代理（`_is_micro`）。
        if _is_micro(cand) and _is_micro(c):
            continue
        a_span = cand.get("span", cand.get("dur", 0.0))
        b_span = c.get("span", c.get("dur", 0.0))
        # span 经 round(…,3) 落盘，`start + span` 重算的右端点会带上 IEEE 尾差
        #（51.84+0.92=52.760000000000005 > 真实尾 52.76），把「接缝」判成「撞车」
        #（D163：段37 整段失排）。锚点候选带镜头真实尾 `end`，优先用它；
        # 检索候选与旧产物没有 `end`，回退 start+span 重算。
        a0, a1 = cand["start"], cand.get("end", cand["start"] + a_span)
        b0, b1 = c["start"], c.get("end", c["start"] + b_span)
        # 两边都是锚点（无检索分）时不留 OVERLAP_GAP：锚点起点已吸附到镜头切点，
        # 一个镜头恰好接在另一个后面（b0 == a1）是**接缝**，不是撞车。留了 gap
        # 会把合法的相邻镜头拦下，交付里 SP33 的 947s 巨镜头就是这么卡住的。
        # 同构面核对（D163）：检索 vs 检索 / 锚 vs 检索仍走 OVERLAP_GAP=0.5s 分支，
        # 缝两侧的 start+span 尾差（~1e-14s）相对 0.5s 带宽是**掩盖**不是放大——
        # 分支本来就要求 0.5s 净距，接缝必然被判重叠（设计如此），尾差改变不了结论；
        # 只在「恰好贴 0.5s 边界」时理论上可能翻转，方向是保守（多判撞车），不修。
        gap = 0.0 if (cand.get("score") is None and c.get("score") is None) else OVERLAP_GAP
        if a0 < b1 + gap and b0 < a1 + gap:
            return True
    return False


def _tighten_by_episode(used: list[dict]) -> None:
    """把同一集里已分配片段的拉伸上限收紧到「下一个片段的起点」（就地改 used）。

    原先 inline 在 run() 的三轮循环里，无测试、无法单独验证。
    """
    by_ep: dict[tuple, list[dict]] = {}
    for c in used:
        by_ep.setdefault((c.get("anime"), c["season"], c["episode"]), []).append(c)
    for cs in by_ep.values():
        # 整组都是静态微动物证就不收紧：它们的 start 是各自被引用的位置，
        # 相互之间没有「同一段水流」的先后关系（SP06 被段 2/3/5 引用，段 3 的
        # 起点去卡段 2 的上限纯属误会）。
        # **判据必须看全组，不能拿 cs[0] 代表全组**（2026-09-13）：分组键是
        # (anime, season, episode)，而 sp 只在 season is None 时打标——人审手补
        # 的缺 season 片段会落进同一组，此时「是否收紧」会取决于 used 里谁先出现，
        # 是个顺序依赖的静默开关。
        if cs and all(_is_micro(c) for c in cs):
            continue
        cs.sort(key=lambda c: c["start"])
        for a, b in zip(cs, cs[1:]):
            a_span = a.get("span", a.get("dur", 0.0))
            # 右端点优先取锚点记录的镜头真实尾（D163 同类尾差：接缝处
            # start+span 重算若带正尾差，会把 b 当成不与 a 相接、进而把
            # a 的 limit 压到自身自然跨度以下）
            a_end = a.get("end", a["start"] + a_span)
            if b["start"] > a_end:
                a_limit = a.get("limit", a["start"] + a.get("dur", 0.0))
                a["limit"] = min(a_limit, b["start"] - OVERLAP_GAP)
                b["floor"] = round(a_end + OVERLAP_GAP, 3)


def candidate(score: float, u, sources: dict,
              anime: str | set[str] | None = None,
              floor: float = NO_MATCH, presence: float | None = None) -> dict | None:
    """一个检索命中 → 一个可切的片段。不可用返回 None。

    **每个片段都要过 NO_MATCH，不只是每段的第一个。** 初版只卡 `hits[0]`，
    后面凑时长的片段照单全收——段 5 因此混进一个 0.417 的一色选举片段，
    而那段配音讲的是修学旅行。凑时长不是接受画文不符的理由。

    番名再校验一次。`load_all` 已经按番过滤过，这里是第二道——代价是一次字符串比较，
    而漏掉的后果是**切出别的番的画面且全程不报错**。这类错今天踩了一整天，
    多一道显式判断换掉一次静默错，值。

    `presence` 是在场分（0.0 = 未检出）：只落盘给人看，**不参与任何排序**
    （ADR-0004 带内次级排序发生在 `_by_character`，这里已是定序后的结果）。

    `anime` 是允许集合（跨番期是多番的 set，单番期是单个 str 或 None——
    None 表示不校验，历史调用方行为不变）。
    """
    if anime is not None:
        allow = {anime} if isinstance(anime, str) else anime
        if u.anime not in allow:
            return None
    if score < floor:                   # 门槛随通道走，画面通道有自己的一条
        return None
    src = sources_get(sources, u.anime, _shots_mod.episode_key(u.season, u.episode))
    if src is None:                 # 该集没登记（没验过或没下完）——不许用
        return None
    start = max(0.0, u.start - PAD)
    dur = max(u.end - start, MIN_CLIP)
    # 截取守卫第 1 条：切之前校验，不足就放弃这个候选而不是截断
    if start + dur > src["duration"]:
        dur = src["duration"] - start
        if dur < MIN_CLIP:
            return None
    return {
        "anime": u.anime,
        "season": u.season, "episode": u.episode, "source": src["path"],
        "start": round(start, 3), "dur": round(dur, 3),
        # 台词自身的跨度，只用于判断「是不是同一处画面」，不参与排版
        "span": round(u.end - start, 3), "limit": src["duration"],
        "score": round(float(score), 4), "line": u.text[:60],
        "presence": round(float(presence), 3) if presence is not None else None,
        **({"sp": True} if u.season is None else {}),
        **({"still": True} if u.season is None and src.get("still") else {}),
    }


def _anchor_candidate(anchor: dict, sources: dict, anime: str | None,
                      shots_table: list[dict] | None = None) -> dict | None:
    """锚点 → 单个片段，起点吸附到镜头切点（ADR-0008）。不可用返回 None。

    **吸附的是起点，不是时长。** 锚点指向「那一刻」，而切进一个镜头的中间
    会让观众先看半秒上个镜头的尾巴；所以起点取「含锚点的镜头」的切点。
    时长交给 `size()` 水填——往后多放几秒是同一场戏的延续，天然成立。
    区间锚点（t1）的自然跨度 = 含起点镜头切点 → 含终点镜头的尾切点。

    与 `candidate()` 同形（anime/season/episode/source/start/dur/span/limit/
    score/line/presence），下游 `_overlaps` / `size` / render 零改动。
    score 置 None——锚点没有检索分，review 页按既有约定显示「手工」档。

    `anime` 是锚点解析后的归属番（`_parse_anchor` 已对照番表校验/默认主番）；
    镜头表按它加载（`_shots.load`），片源按它查复合键（跨番混剪 2026-09-06）。
    """
    from . import shots as _shots      # 函数内 import：run() 里有同名局部变量
    key = _ep_key(anchor["season"], anchor["episode"])
    src = sources_get(sources, anime, key)
    if src is None:                     # 该集没登记——与 candidate() 同一条规矩
        return None
    table = shots_table if shots_table is not None else _shots.load(anime, key)["shots"]    # load 自带切分参数一致性校验
    s0 = _shots.at(table, anchor["t0"], eps=0.05)
    if s0 is None:                      # 锚点超出片长
        return None
    start = s0["start"]
    if anchor["t1"] is not None:
        s1 = _shots.at(table, anchor["t1"])
        end = (s1 or table[-1])["end"]
    else:
        end = s0["end"]
    span = max(end - start, 0.0)
    dur = max(span, MIN_CLIP)
    # 截取守卫与 candidate() 同源：超出片尾就放弃，不靠 ffmpeg 静默截断
    if start + dur > src["duration"]:
        dur = src["duration"] - start
        if dur < MIN_CLIP:
            return None
    return {"anime": anime,
            "season": anchor["season"], "episode": anchor["episode"],
            "source": src["path"], "start": round(start, 3),
            "dur": round(dur, 3), "span": round(span, 3),
            # `end` = 镜头真实尾切点（未重算），供 `_overlaps`/`_tighten_by_episode`
            # 判接缝用——span 经 round 后 `start+span` 会带尾差击穿接缝规则（D163）。
            # 与 span/limit/floor 同为排版临时字段，`size()` 落产物前剥掉。
            "end": round(end, 3),
            "limit": src["duration"], "score": None,
            "line": f"锚点 {anchor['raw']}", "presence": None,
            # SP 特典片段显式打标（season=None 与人审手补的「缺 season 键」分得开）：
            # qc 的艺术暗场豁免只认这个标，不认 season 猜测
            **({"sp": True} if anchor["season"] is None else {}),
            **({"still": True} if anchor["season"] is None and src.get("still") else {})}


# 尾帧定格延展的上限。锚点段的画面不可替代（名场面/指定镜头），素材自然
# 时长不够填满口播时允许定格末帧补足（status=ok_extended，render 用 tpad 克隆
# 末帧），但定格超过上限就是「盯着静帧发呆」，不是延展——退回 short 交人处理。
# 常量本体住在 align.py（approve/render 两道闸的 verify_alignment 也要用它，
# 而 align 是不能 import 本模块的零依赖叶子），本模块从尾部那次 import 拿，
# `clips.EXTEND_MAX` 的外部引用不破。


def size(chosen: list[dict], need: float,
         allow_extend: bool = False) -> tuple[list[dict], str]:
    """把选好的片段裁到总长精确等于 need 秒。

    1. **凑不满时拉长已选片段，不要退而求其次拿弱命中填。** 同一场戏多放两秒
       仍然对题，换一个不相干的镜头就不对题了。
    2. **超出时不能等比例缩。** 初版只裁末尾，段 17 被裁到 1.8s；改等比例后
       段 6 被压到 1.72s——等比例保的是相对长短，保不住下限。
    3. **`allow_extend`（锚点段专属，2026-09-07）**：两个方向的水填都拉满仍不够时，
       不判 short 死刑——末片挂 `extend` 字段（定格延展秒数），状态 ok_extended。
       锚点是写稿阶段锁定的不可替代画面（名场面、微动静态视频），前后没有可借的
       余量时，定格末帧比换画面或整段标红更忠于原意。检索段不传这个旗标：
       检索段的 short 应该触发下一轮多分一个候选，不是定格凑合。
    """
    if not chosen:
        return [], "no_source"

    # 先定片段数上限，再水填。
    #
    # **不能用等比例缩。** 等比例保的是各片段的相对长短，保不住下限——段 6 的自然
    # 时长是 [8.0, 3.0, 2.5] 而只需要 9.3s，等比例乘 0.689 就把末尾压到 1.72s，
    # 比 MIN_CLIP 还短。先按 need // MIN_CLIP 砍掉放不下的片段，剩下的每个先垫够
    # MIN_CLIP，多出来的时长再按自然长短分，下限就成了结构保证而不是事后检查。
    cap = max(1, int(need // MIN_CLIP))
    chosen = chosen[:cap]                       # hits 已按分数降序，截断即保留最强的
    n = len(chosen)

    # 可用余量要算**两个方向**：向后到 limit，向前到 floor。
    # 初版只算向后，段 11 因此被误判 short——它向后只有 5.12s（被段 12 挡住），
    # 但向前还有 3.6s 空画面没人用，合起来足够。
    room = [c["limit"] - c["start"] for c in chosen]
    back = [c["start"] - c.get("floor", 0.0) for c in chosen]
    if sum(room) + sum(back) < need - 0.05 and not allow_extend:
        # 两头都拉满仍然不够（allow_extend 时不走这条提前判死——
        # 让水填先把真实素材拉满，剩下的缺口再定格，定格时长才最小）
        for c in chosen:
            c.pop("limit", None); c.pop("span", None); c.pop("floor", None); c.pop("end", None)
        return chosen, "short"

    base = min(MIN_CLIP, need / n)
    extra = need - base * n
    weights = [c["dur"] for c in chosen]
    wsum = sum(weights) or 1.0
    for c, w, rm in zip(chosen, weights, room):
        c["dur"] = round(min(base + extra * w / wsum, rm), 3)

    # 被上限卡住而少掉的时长，补给还有余量的片段
    drift = round(need - sum(c["dur"] for c in chosen), 3)
    for c, rm in zip(chosen, room):
        if drift <= 0.0005:
            break
        add = min(drift, rm - c["dur"])
        if add > 0:
            c["dur"] = round(c["dur"] + add, 3)
            drift = round(drift - add, 3)

    # 还不够就**往前拉**：提前一点起切，在剪辑上完全正常（先看到人物再听见台词）。
    # 只往后拉是个不必要的限制——2026-07-29 实测，段 11 向后被段 12 挡住差 0.96s，
    # 而它前面有 3.5 秒没人用的画面。往前的边界是上一个已分配片段的结尾（floor）。
    for c in chosen:
        if drift <= 0.0005:
            break
        back = min(drift, c["start"] - c.get("floor", 0.0))
        if back > 0:
            c["start"] = round(c["start"] - back, 3)
            c["dur"] = round(c["dur"] + back, 3)
            drift = round(drift - back, 3)

    for c in chosen:
        c.pop("limit", None); c.pop("span", None); c.pop("floor", None); c.pop("end", None)
    if drift > 0.05:
        if allow_extend and drift <= EXTEND_MAX:
            chosen[-1]["extend"] = round(drift, 3)
            return chosen, "ok_extended"
        return chosen, "short"
    return chosen, "ok"


# 段级不变量（SEG_TOL / verify_alignment / refit）在 `pipeline/align.py`：
# 单独叶子模块，review/render 的纯文件校验不因 import 本模块（连带
# sentence_transformers）而背上 ML 依赖。本模块的 `--refit` 与 size() 语义
# 从那里 import。
from .align import EXTEND_MAX, REFIT_MIN_CLIP, SEG_TOL, refit, verify_alignment, verify_script_vo_hash  # noqa: F401  （re-export：既有调用方 `clips.verify_alignment` / `clips.EXTEND_MAX` 不改名）


def _allocate(live, by_index, sources, anime, quota, pre=()):
    """全局贪心分配，段内按带内序尝试。返回已占用的片段列表。

    `pre`：锚点段（ADR-0008）已定死的片段——它们是一等公民，先占位，
    检索段的 `_overlaps` 判定自然绕着它们走，不会抢走锚点指向的画面。

    每段一个指针，按 `hits` 的**段内序**（`_by_character` 已做带内修正：
    presence 只在台词分差 ≤ `PRESENCE_BAND` 的同一档内决胜负，漏检垫底）
    逐个尝试；每轮从未满段的当前候选中选 (通道, 台词分) 最高的试一次。
    跨段仍按台词分贪心（S10：presence 绝不进跨段比较），段内尝试顺序
    被完整保留。失败的候选（切不了 / 与已占重叠）推进指针，下轮试下一个。

    **不能摊平成全局池**：池排序键 (通道, 台词分) 会把段内带内序抹掉——
    稳定排序只保留严格同分序，presence 端到端只剩「同分优先」，等于没实现。
    2026-08-09 实测确认：段内差 0.023 的两个候选，在场 0.973 的没能排在
    0.969 前面（ADR-0004 的带内语义在 pool 层失效）。这就是重写成指针轮转
    的原因。
    """
    used: list[dict] = list(pre)
    got = {p["index"]: 0.0 for p in live}
    pointer = {p["index"]: 0 for p in live}
    while True:
        best_key, best = None, None
        for p in live:
            i = p["index"]
            if got[i] >= quota[i] or pointer[i] >= len(p["hits"]):
                continue
            sc, u, *rest = p["hits"][pointer[i]]
            key = (0 if p["channel"] == "line" else 1, -float(sc))
            if best_key is None or key < best_key:
                best_key, best = key, (p, sc, u, rest[0] if rest else None)
        if best is None:
            return used
        p, sc, u, pr = best
        pointer[p["index"]] += 1
        cand = candidate(sc, u, sources, anime, floor=p["threshold"], presence=pr)
        if cand is None or _overlaps(cand, used):
            continue
        p["clips"].append(cand)
        got[p["index"]] += cand["dur"]
        used.append(cand)


def _parse_ep_scope(episode: str | None) -> tuple[list, int]:
    r"""段落 `集` 字段 → 作用域链 + 初始 scope。

    写了集 → `[(S,E), (S,None), (None,None)]`（集→季→全空间），初始 scope=0；
    没写 → `[(None,None)]`（全空间，与今天逐字节一致），初始 scope=2。
    scope 是降级级别的记录：0=集级命中、1=季级、2=全空间。

    **`SPxx`（特典池）没有「季」这一层**：池就是检索空间，所以直接返回全空间
    并记 scope=2（不是降级——它本来就只有这一级）。这在 v2 才成为真问题：
    池素材（Live/MV/采访）没笔记也没字幕，视觉索引是它**唯一**的排片依据，
    而 `check_script` 早就放行 `集: SP05`（`_norm_ep`）——旧代码在这里
    `re.fullmatch(r"S\d+E\d+")` 返回 None 后直接 `.group(1)`，**AttributeError 当场崩**。
    认不出的一律显式失败：集号格式本该被 02 机检拦住，走到这里说明放行了不该放行的东西。
    """
    if not episode:
        return [(None, None)], 2
    parsed = parse_key(episode, loose=True)
    if parsed is not None:
        s, e = parsed
        if s is None:
            return [(None, None)], 2
        return [(s, e), (s, None), (None, None)], 0
    raise SystemExit(
        f"FAIL 段落的 `集: {episode}` 不是 SxxEyy 或 SPxx（ADR-0010）。\n"
        f"     集号是检索约束，写错等于检索范围错——02 的「集号格式」本该拦住它")


def _ladder_steps(shot: dict) -> list[tuple[int, int | None, int | None, int, str]]:
    """阶梯的完整步序列：(scope, season, episode, rung, 查询文本)，空查询跳过。

    顺序 = 作用域链（集→季→全空间）×（查询→备选→配音）。**顺序本身就是语义**
    （只救不比，步号越小越优先）；续爬从步号接着走，已试过的步不重查。
    """
    scopes, first_scope = _parse_ep_scope(shot.get("episode"))
    return [(scope, s, e, rung, q)
            for scope, (s, e) in enumerate(scopes, start=first_scope)
            for rung, q in enumerate((shot["query"], shot["alt"], shot["text"]), 1)
            if q]


def _ladder(
    shot: dict, vecs, units, step0: int = 0,
    *, floor: float = NO_MATCH, model_name: str | None = None,
) -> tuple[list, str, int, int, int]:
    """查询阶梯：`查询` → `备选` → `配音` 原文，逐级重试直到 top-1 够格。

    返回（命中列表, 实际用的查询, 用到第几级, 最终 scope）。

    **只救不比。** 上一级够格就立刻返回，绝不因为下一级分数更高而换掉。
    这一条是硬的，2026-07-30 实测过反面：配音原文在 21 段里有 11 段分数最高，
    按分数取最优很诱人，但它会毁掉已经对的段落——

    - 段 17 的查询是逐字引语「别跟我道歉 我讨厌你的做法」，0.855；配音原文 0.559
    - 段 4 的配音全文就是「雪之下雪乃。」，0.750；可那个高分来自「有人说出她名字」，
      **镜头拍的是说话人，不是她**

    分数量的是「旁白与字幕的语义相似度」，不是「这个镜头是否呈现旁白讲的那一刻」。
    两者只在查询写成台词语义时才重合。**一个量能用来卡门槛，不代表能用来排序**——
    同一条教训第三次出现（前两次是拉普拉斯方差给封面排序、回读 CER 判轴）。

    门槛 `NO_MATCH` 不随级数放松：加大的是找的力度，不是放低的标准。

    **ADR-0004：作用域链（集→季→全空间）。** 集号是剧情知识，比语义分更强；
    「只救不比」同构延伸到检索空间——集级出及格命中就立刻返回，**即使季级/全空间
    级会有更高的分也不许换**。降级只发生在「集级没及格」时，且每次降级都记 scope
    落进 04-clips.json 给 05 看。末端全空间 = 没写集字段的今天的行为。

    **可续爬（`step0`）。** 返回值第 5 个元素是「下一步下标」：及格停梯时 =
    紧挨着的未试步；全部爬完仍不及格 = len(步序列)。停梯判据是纯检索侧的
    「top-1 够格」，不管分不分得到画面——检索及格 ≠ 可分派（2026-09-02
    须贺期段 4：及格候选全被段 3 锚点占完，备选从未被搜就 no_source）。
    分配饿死的段由 `_rescue_starved` 从 step0=下一步 续爬。
    """
    steps = _ladder_steps(shot)
    best: tuple[list, str, int] = ([], shot["query"], 1)
    best_scope = 2
    for i in range(step0, len(steps)):
        scope, s, e, rung, q = steps[i]
        if model_name is None:
            hits = search(q, vecs, units, TOPK, season=s, episode=e)
        else:
            hits = search(q, vecs, units, TOPK, season=s, episode=e, model_name=model_name)
        if hits and hits[0][0] >= floor:
            return hits, q, rung, scope, i + 1
        # 全级都不够格时报最高分那次：它最能说明「差多少」，
        # 而报最后一次只是碰巧的顺序。
        if hits and (not best[0] or hits[0][0] > best[0][0][0]):
            best = hits, q, rung
            best_scope = scope
    return best[0], best[1], best[2], best_scope, len(steps)


def scene_no_match(anime: str) -> float:
    """画面通道自己的门槛。**按番存，没有默认值，缺配置就失败。**

    ADR-0003 写死：「不许沿用台词通道的 0.45，两个空间不同」。
    台词分数量的是「旁白文本与字幕文本的语义相似度」，画面分数量的是
    「这个镜头与这句中文描述在 CLIP 空间里的相似度」——两个 0.45 长得一样纯属巧合。

    定法：拿一组本片绝不可能有的画面查询打这个索引，看 Top-1 落在哪（噪声地板），
    再看真实查询落在哪，取中间。跑 `python -m pipeline.vprobe scene <番> <集>`。

    **为什么按番存而不是放 `visual` 那个全局块**：这个数是拿该番的反例查询、
    在该番的镜头上量出来的，换一部番就不再成立。它和量它用的那两张查询表
    存在同一个地方（`config/scenes.json`），改了查询表就一眼看得出旁边这个数可疑了。
    """
    # 显式传 `vindex.SCENES` 而不是靠它的默认参数：默认参数在 def 时就绑死了，
    # 测试改不动它，于是这条失败路径**测不了**——而它正是要保证会失败的那条
    t = vindex.scene_conf(anime, vindex.SCENES).get("no_match")
    if t is None:
        raise SystemExit(
            f"FAIL 有段落声明了 `场景`，但 config/scenes.json 的《{anime}》没有 no_match。\n"
            f"     画面通道的门槛必须**按番**另测另定，不许沿用台词通道的 0.45，\n"
            f"     也不许照抄别的番量出来的数（ADR-0003）：\n"
            f"     python -m pipeline.vprobe scene {anime} <集号>")
    return float(t)


def _ladder_scene(shot: dict, svecs, sunits, thr: float) -> tuple[list, str, int, int]:
    """画面通道的查询阶梯：`场景` → `备选`。**只有两级。**

    台词通道的第 3 级是「配音原文」，画面通道没有对应物——拿一整句口播去查 CLIP
    的图像空间，问的是「哪个镜头看起来像这句话」，那不是一个有意义的问题。
    **阶梯只在通道内部升级**：不许因为画面通道两级都不及格就改走台词通道，
    那等于用换通道来降标准（ADR-0003）。

    作用域链（集→季→全空间）与台词通道的 `_ladder` 同构（ADR-0004）；
    画面通道当前虽不可用（探针没过，写 `场景` 当场报错），机制先摆好，
    免得将来启用时又要补。
    """
    best: tuple[list, str, int] = ([], shot["scene"], 1)
    best_scope = 2
    scopes, first_scope = _parse_ep_scope(shot.get("episode"))
    for scope, (s, e) in enumerate(scopes, start=first_scope):
        for rung, q in enumerate((shot["scene"], shot["alt"]), 1):
            if not q:
                continue
            hits = vindex.search_scene(q, svecs, sunits, TOPK, season=s, episode=e)
            if hits and hits[0][0] >= thr:
                return hits, q, rung, scope
            if hits and (not best[0] or hits[0][0] > best[0][0][0]):
                best = hits, q, rung
                best_scope = scope
    return best[0], best[1], best[2], best_scope


def _by_character(hits: list, pres, name: str, *, floor: float = NO_MATCH) -> tuple[list, bool]:
    """角色在场参与排序：**带内次级排序**（ADR-0004）。

    `pres` 单番期是单个 Presence；跨番期是 `{番名: Presence}` 字典
    （2026-09-06）——在场索引按番建、按命中单元的 anime 分派，
    该番没建在场索引的命中按 0.0 垫底（漏检不枪毙，同一条不对称判据）。

    旧实现是布尔硬过滤：「没检出 X」就把镜头整段枪毙。可侧脸、背影、遮挡都会
    漏——2026-08-09 段 19 的 S01E08 正确画面（0.653）就是这么被滤掉的，
    排片退回跨季 S04E05。检测的不对称（ADR-0003）决定了「没检出」不能当
    「不在场」用，所以：

    1. **不再删镜头**。每个命中都带在场分（没检出 = 0.0），排在检出者后面
       而不是枪毙——漏检的代价从「正确画面整段消失」降为「垫底」。
    2. **带内次级排序**：presence 只在台词分同桶内（差 ≤ PRESENCE_BAND）
       做 tie-break；台词分差超过带子，台词分绝对优先。结构性不可能顶掉
       清晰的台词命中，不踩 S2 判据（没有复合分，同一轴细粒度化）。
    3. **软过滤退回保留**：一个都没检出（kept 空）或第一命中低于门槛时，
       退回原 hits 原顺序（fell_back=True），一字不改。

    返回的命中是 (台词分, unit, 在场分) 三元组；退回时三元组照带，顺序不变。

    **这一条不写下来，三个月后一定会有人把它改成硬过滤。**
    """
    def _ps(u):
        p = pres.get(u.anime) if isinstance(pres, dict) else pres
        return p.presence_score(u.season, u.episode, u.start, u.end, name) if p else 0.0

    tagged = [(sc, u, _ps(u)) for sc, u in hits]
    present_hits = [h for h in tagged if h[2] > 0.0]
    absent = [h for h in tagged if h[2] == 0.0]     # 漏检者垫底，保留不枪毙
    # 全漏检，或检出者里的最高台词分仍不及格 → 退回原顺序（软过滤底线，ADR-0003）。
    # 顺序判定用检出者而非 tagged 全体：漏检的 0.8 不该替它本家 0.30 的及格背书。
    if not present_hits or present_hits[0][0] < floor:
        return tagged, True
    present_hits.sort(key=lambda h: h[0], reverse=True)   # 检出者内台词分降序
    # **相邻对修正**：相邻两个检出候选台词分差 ≤ PRESENCE_BAND 且后者在场分
    # 更高 → 交换。逐对扫描到无交换为止。候选数 ≤ TOPK=24，冒泡开销可忽略。
    #
    # 为什么不用桶化（floor(score/BAND)）？0.50 和 0.52 差 0.02 < BAND，
    # 但 0.51 是桶边界，floor 会把它们分进两个桶，presence 白带——桶化的
    # 「同桶」和「差 ≤ BAND」不是一回事。相邻对修正没有边界，语义精确：
    # presence 只对**分差小到可以算同一档的相邻候选**生效。
    changed = True
    while changed:
        changed = False
        for i in range(len(present_hits) - 1):
            a, b = present_hits[i], present_hits[i + 1]
            if a[0] - b[0] <= PRESENCE_BAND and b[2] > a[2]:
                present_hits[i], present_hits[i + 1] = b, a
                changed = True
    return present_hits + absent, False


def _rescue_starved(
    live: list[dict], vecs, units, pres, *, model_name: str | None = None
) -> bool:
    """给「检索及格却一个片段都没分到」的台词段续爬一级阶梯。有段被加深返回 True。

    **检索及格 ≠ 可分派。** 2026-09-02 须贺期段 4：查询 top-1 0.5713 及格，
    但及格的候选全在 60:56-61:03——被段 3 的锚点占完了。阶梯把「有及格
    候选」当成功即停，备选「你也该长大了 少年」从未被搜过，段 4 饿死成
    no_source，最后靠 05 人工指定 60:23。及格候选被占完 = 这一段还没找到
    能用的画面，与检索落空同级，有权继续往梯下走。

    新命中**追加在 hits 尾部**：原查询的候选仍排在前面先试，保住「只救不比」
    的段内序——续爬是「再给一个机会」，不是「换一批分更高的」。只救饿死
    （零片段）；short 段靠水填，不触发。画面通道结构上同缺一口，但只有两级、
    尚无实战案例，暂不扩（YAGNI，出了事再补）。
    """
    deepened = False
    for p in live:
        if p["clips"] or p["channel"] != "line":
            continue
        step = p["ladder_step"]
        if step >= len(_ladder_steps(p)):
            continue                        # 阶梯已爬完，不再发搜索
        if model_name is None and p["threshold"] == NO_MATCH:
            hits, q, rung, scope, step = _ladder(p, vecs, units, step0=step)
        else:
            hits, q, rung, scope, step = _ladder(
                p, vecs, units, step0=step, floor=p["threshold"], model_name=model_name
            )
        p["ladder_step"] = step
        if not hits or hits[0][0] < p["threshold"]:
            continue                        # 续爬也没及格——阶梯已尽
        if p["person"]:
            if p["threshold"] == NO_MATCH:
                hits, fell_back = _by_character(hits, pres, p["person"])
            else:
                hits, fell_back = _by_character(hits, pres, p["person"], floor=p["threshold"])
            p["filter_fell_back"] = p["filter_fell_back"] or fell_back
        p["hits"] += hits
        # rung/used_query 保持首爬语义（检索在哪一级及格）；救回信息单列，
        # 05 审查页据此显示「首选被占·第 N 级救回」。
        p["rescue"] = {"rung": rung, "query": q, "scope": scope}
        deepened = True
    return deepened


def run(episode: Path, index_dir: Path = INDEX_DIR,
        anime: str | None = None, force: bool = False) -> Path:
    script = episode / "02-script.md"
    manifest = episode / "03-audio" / "manifest.json"
    for f in (script, manifest):
        if not f.exists():
            raise SystemExit(f"FAIL 缺 {f}")

    manifest_data = json.loads(manifest.read_text(encoding="utf-8"))
    verify_script_vo_hash(script, manifest_data, force=force)

    animes = [anime] if anime else bgm.animes_of(episode)
    if not animes and paths.conf("anime.default"):
        animes = [paths.conf("anime.default")]
    if not animes:
        raise SystemExit("FAIL 没指定番名：给 --anime，或在 config/project.json 里设 anime.default")
    anime = animes[0]                       # 主番：笔记/封面/在场索引默认归属

    patch = ingest_patch.load_pool(episode)
    patch_pool = patch["pool"] if patch else None
    # 救援只在补丁池有已打标镜头时才跑（D84 PR-C）：anchor-only 登记的资产只能被锚点引用，
    # 没有向量可搜；空跑 search_scene 还要白加载一次 bge-m3。跳过时下面如实打印，不当成救过了。
    rescuable = bool(patch and patch["units"])
    if patch and patch.get("unindexed"):
        print(f"[*] 补丁池 {patch_pool} 有 {len(patch['unindexed'])} 个资产只登记未打标"
              f"（{', '.join(patch['unindexed'])}）：锚点可用，救援检索搜不到它们"
              + ("" if rescuable else "；本池没有已打标资产，救援检索不可用"), file=sys.stderr)
    extra_pools = [patch_pool] if patch_pool else []
    shots = parse_shots(script, animes, extra_pools=extra_pools)

    # 企划池按需并入（ADR-0010 决策二）：SP 特典素材登记在企划名（`番:` 行）名下，
    # 不在素材番表里。只有稿件真的锚了番表外的池（SP 锚点）才把它并进片源加载，
    # 不用就不并——没登记会在 load_sources_multi 里照常报「没有《X》」。
    # pools 组装显式跳过补丁池（Spec §4.4 R2）：补丁池在期级 pool.json，不进全局 sources.json
    pools = list(animes)
    for s in shots:
        for a in (s.get("anchors") or ([s["anchor"]] if s["anchor"] else [])):
            if a["anime"] and a["anime"] not in pools and a["anime"] != patch_pool:
                pools.append(a["anime"])
    multi = len(pools) > 1
    audio = manifest_data["segments"]
    if len(shots) != len(audio):
        raise SystemExit(
            f"FAIL 稿件 {len(shots)} 段、配音 {len(audio)} 段，对不上。"
            f"稿件改过就要重跑 `pipeline.tts`"
        )

    # 单番保持走 load_sources（既有测试的 monkeypatch 缝就在这）；多番才联合加载
    sources = load_sources_multi(pools) if multi else load_sources(anime)
    if patch:
        # 补丁池片源统一以复合键 `(patch_pool, SPxx)` 并入，绝不覆盖单企划卷
        # load_sources 返回的平面键 `SP01..SPxx`（避免企划池与补丁池撞号偷换片源）。
        for k, v in patch["sources"].items():
            sources[k if isinstance(k, tuple) else (patch["pool"], k)] = v
        allow = set(animes) | {patch["pool"]}
    else:
        allow = set(animes)
    # 全锚点期不检索台词（ADR-0008），字幕索引用不上；企划池期（supercell 全是 SP）
    # 本来就没有字幕索引，硬加载只会起步就失败（D112）。有一段要检索就照旧加载、照旧报缺。
    has_line_shots = any(s["anchor"] is None and not s["scene"] for s in shots)
    line_model: str | None = None
    line_floor = NO_MATCH
    if all(s["anchor"] is not None for s in shots):
        vecs, units = None, None
        print("[*] 全部段落都是锚点，不加载字幕索引", file=sys.stderr)
    else:
        if has_line_shots:
            resolved_model = _subindex_mod.resolve_load_model(animes, None)
            floors = {
                a: _subindex_mod.no_match_threshold(a, model_name=resolved_model)
                for a in animes
            }
            line_floor = max(floors.values())
            if resolved_model != _subindex_mod.MODEL_NAME:
                line_model = resolved_model
        vecs, units = load_all(index_dir, animes)

    # 两个视觉通道**按需加载**：没有段落声明 `人物` / `场景` 时，
    # 这一整套索引都不必存在，排片行为与从前一模一样。
    pres = None
    if any(s["person"] for s in shots):
        if multi:
            # 在场索引按番建（Phase 0 产物），跨番按命中单元的 anime 分派；
            # 若某池显式关闭通道 1（none），绝不静默伪装成漏检：全部池为 none 时当场硬失败，
            # 部分池为 none 时显式告知，其余池缺失仍按 S9 显式打印。
            disabled = [a for a in animes if vindex.presence_producer(a) == "none"]
            if len(disabled) == len(animes):
                raise SystemExit(
                    f"FAIL 素材池 {'、'.join(f'《{a}》' for a in disabled)} 均不启用通道 1（presence_producer=none）。\n"
                    f"     稿件写了 `人物:` 查询，绝不静默返回空集伪装成漏检。\n"
                    f"     请改用 `锚点:`、`查询:` 或 `场景:`"
                )
            pres = {}
            for a in animes:
                if a in disabled:
                    print(f"  注意  《{a}》未启用通道 1（presence_producer=none），该池不参与 `人物:` 过滤", flush=True)
                    continue
                try:
                    pres[a] = vindex.load_presence(a)
                except SystemExit as e:
                    print(f"  注意  《{a}》的在场索引加载失败（{e}），该番命中按漏检垫底", flush=True)
        else:
            pres = vindex.load_presence(anime)
        # **「名表里有」不等于「索引里有」。** 没有任何簇贴给他的角色，过滤永远为空、
        # 永远退回，每一段看起来都像漏检——而它其实是 Phase 0 的贴名没做完。
        # 这两种情况的修法完全不同，所以必须分开报。
        persons = {s["person"] for s in shots if s["person"]}
        if isinstance(pres, dict):
            missing = sorted(p for p in persons
                             if not any(pr.tag_of(p) in pr.indexed() for pr in pres.values()))
        else:
            missing = sorted(p for p in persons if pres.tag_of(p) not in pres.indexed())
        if missing:
            print(f"  注意  {'、'.join(missing)} 在角色名表里，但视觉索引里一个镜头都没有——"
                  f"这几段的角色过滤会全部退回。\n"
                  f"        多半是没有簇贴给他：python -m pipeline.faces sheet <番>")
    svecs = sunits = None
    if any(s["scene"] for s in shots):
        if multi:
            raise SystemExit(
                "FAIL 跨番期暂不支持 `场景` 通道：画面语义索引按番建，\n"
                "     跨番分派还没做（台词/锚点通道已支持跨番）。这段改用 `查询` 或 `锚点`")
        svecs, sunits = vindex.load_scene(anime)

    # 先把每段的候选查出来，再决定谁先挑画面。
    prep = []
    for shot, a in zip(shots, audio):
        fell_back = False
        ladder_step = None                    # 画面通道不可续爬（_ladder_scene 未改），饿死只救台词段
        if shot["anchor"] is not None:          # 锚点通道（ADR-0008）：不检索，直通镜头表
            anchor_list = shot.get("anchors") or [shot["anchor"]]

            def _get_shots_table_for_anchor(x: dict) -> list[dict] | None:
                if patch and x.get("anime") == patch_pool:
                    ep_val = x["episode"]
                    return patch["shots"].get(ep_val) or patch["shots"].get(f"SP{ep_val:02d}")
                return None

            prep.append({**shot, "duration": a["duration"], "hits": [],
                         "used_query": None, "fallback": False, "rung": 1,
                         "ep_scope": 0, "ep_fell_back": False,
                         "channel": "anchor", "threshold": NO_MATCH,
                         "filter_fell_back": False, "top_score": None,
                         # 单段多锚点（2026-09-07）：有序候选列表，排版时按
                         # 书写顺序交给 size() 按自然时长加权分配
                         "anchor_cands": [_anchor_candidate(x, sources, x["anime"],
                                                           shots_table=_get_shots_table_for_anchor(x))
                                          for x in anchor_list],
                         "anchor_conflict": False})
            continue
        if shot["scene"]:                       # 画面语义通道
            floor = scene_no_match(anime)
            hits, used_query, rung, scope = _ladder_scene(shot, svecs, sunits, floor)
            channel = "scene"
        else:                                   # 台词通道（现状）
            if line_model is None and line_floor == NO_MATCH:
                hits, used_query, rung, scope, ladder_step = _ladder(shot, vecs, units)
            else:
                hits, used_query, rung, scope, ladder_step = _ladder(
                    shot, vecs, units, floor=line_floor, model_name=line_model
                )
            channel, floor = "line", line_floor
            if shot["person"]:
                if line_floor == NO_MATCH:
                    hits, fell_back = _by_character(hits, pres, shot["person"])
                else:
                    hits, fell_back = _by_character(hits, pres, shot["person"], floor=line_floor)
        prep.append({**shot, "duration": a["duration"], "hits": hits,
                     "used_query": used_query, "fallback": rung > 1, "rung": rung,
                     "ladder_step": ladder_step,
                     "ep_scope": scope,
                     # 没写集字段的段落 scope=2 只是「本来就没锁」，不是降级；
                     # 降级只对写了集号却未在集级及格的情况成立（ADR-0004）
                     "ep_fell_back": bool(shot["episode"]) and scope > 0,
                     "channel": channel, "threshold": floor,
                     "filter_fell_back": fell_back,
                     # 段级门槛用**重排前**的最高分（hits 进来时按台词分降序，
                     # max 即首位）。取重排后的 hits[0] 会被带内交换拖下水：
                     # 0.46 与 0.42 差 ≤ PRESENCE_BAND 且后者在场分高时交换，
                     # 首位变 0.42 < 0.45 → 段被误判 no_match，而及格的 0.46
                     # 明明还在候选里（2026-08-16 审计 2-3）。带内重排只该
                     # 改变分配的尝试顺序，不许改「这段有没有找到」的答案。
                     "top_score": round(float(max(h[0] for h in hits)), 4) if hits else 0.0})

    # **按片段分配，不按段落分配。** 同一处画面整期只能用一次，所以这是个分派问题，
    # 而分派的单位是「某段对某个画面的诉求」，不是段落本身。
    #
    # 两版都错过：按段落顺序分配是先到先得，段 13 拿平冢老师那句当填充（0.508）
    # 就把它占了，而段 15 逐字引用那句话（0.601）只能捡剩的；改成按段落 top_score
    # 排序仍然错，因为冲突发生在具体画面上而不是段落上——段 1 的首选是 0.759，
    # 于是它连带把 0.547 的填充画面也优先占了，而段 11 对同一画面的诉求是 0.556，
    # 更强却排在后面，最后无片可用。
    #
    # **现行实现是指针轮转（见 `_allocate` docstring）**，不是早期版本的
    # 「三元组摊平全局贪心」——摊平池的排序键会抹掉段内带内序，ADR-0004 的
    # presence 语义在池层失效，2026-08-09 实测后重写。跨段仍按台词分贪心
    # （S10：presence 绝不进跨段比较），分配顺序与播放顺序无关。
    #
    # **两个通道分两轮，绝不把两种分数放在一起排序。** 这是 ADR-0003 最硬的一条：
    # 台词的 0.7 和画面的 0.7 不是同一个量，长得像纯属巧合。全局按分数贪心时若把
    # 两种分数混在一个序里，排出来的顺序照样存在、照样单调、照样能取 Top-K，
    # **只是它不对应任何真实的东西**——这正是本项目最难修的那类 bug 的定义。
    #
    # 冲突仍然要解（两段可能都想要同一处画面），解法是**显式的通道优先级**而不是
    # 比分数：台词段先挑。理由是它们要的是「那句话发生的那一刻」，具体且不可替换；
    # 画面段要的是氛围，可替换的余地大得多。
    # 命中形状：写了 `人物` 的台词段经 _by_character 后是 (台词分, unit, 在场分)
    # 三元组；画面段与未写人物的台词段仍是 (分, unit) 二元组。*rest 兼容两种，
    # 在场分取不出来就是 None。**presence 绝不进跨段比较**（S10 的落实点）：
    # _allocate 每轮跨段只比当前候选的台词分，presence 只决定段内候选的尝试顺序。
    # 锚点段先定死（一等公民，ADR-0008）：检索段的分配绕着它们走。
    # 锚段之间撞车不自动挪——两段锚同一处多半是写稿问题，标出来交 05 处理，
    # 不静默移花接木。
    placed: list[dict] = []
    for p in prep:
        if p.get("channel") != "anchor":
            continue
        cands = p["anchor_cands"]
        if any(c is None for c in cands):
            continue            # 有锚点解析不出（未入库/超片长）→ 终态 no_match，不参与预占
        # 撞车判定含段内：同段的两个锚点指向同一处画面，等于蒙太奇重复放同一镜头，
        # 与跨段撞车同规——不静默挪，标出来交 05 处理。
        # **2026-09-13 更正：静态微动物证是这条规矩的例外。** `_overlaps` 的 sp 放行
        # 不区分段内/段间，所以一段里放两遍同一张 ≤8s 卡片不再报 anchor_overlap
        # （用户拍板：可接受，同一物证在一段内重复出现不算排片错误）。
        seen = list(placed)
        conflict = False
        for c in cands:
            if _overlaps(c, seen):
                conflict = True
                break
            seen.append(c)
        if conflict:
            p["anchor_conflict"] = True
        else:
            placed.extend(cands)

    if rescuable:
        # rescue-A：只救检索失败段（Spec §4.4，必须在 live 计算之前）
        for p in prep:
            if p.get("channel") == "anchor":
                continue
            if p["hits"] and p["top_score"] >= p["threshold"]:
                continue
            q = p.get("scene") or p.get("query") or p["text"]
            hits = vindex.search_scene(q, patch["vecs"], patch["units"], TOPK)
            hits = sorted(hits, key=lambda h: (-h[0], h[1].episode, h[1].start))
            hits = [(s, u) for s, u in hits if s >= patch["floor"]]
            if hits:
                p.update(
                    channel="scene",
                    hits=hits,
                    top_score=round(float(hits[0][0]), 4),
                    threshold=patch["floor"],
                    via="patch-rescue",
                    rung=1,
                    used_query=q,
                    score=round(float(hits[0][0]), 4),
                    floor=round(float(patch["floor"]), 4),
                )
                p.pop("ep_scope", None)
                p.pop("ep_fell_back", None)

    by_index = {p["index"]: p for p in prep}
    live = [p for p in prep if p["hits"] and p["top_score"] >= p["threshold"]]

    # 分配和排版互为前提：排版能拉多长取决于「下一个片段占在哪」，
    # 而下一个片段占在哪又取决于分配。所以迭代——每轮给上一轮没填满的段多分一个片段。
    # 三轮足够：实测第二轮就收敛。饿死续爬进来后上限要盖住阶梯：
    # 3 轮水填 + 最多 9 步续爬（3 级 × 3 层作用域）。
    quota = {p["index"]: p["duration"] for p in live}
    for _ in range(12):
        for p in prep:
            p["clips"] = []
        # 锚点 dict 是这里唯一跨轮存活的对象（检索候选每轮新建）：by_ep 每轮把
        # limit 收紧（只紧不松）、floor 由当轮配对写入——轮间不恢复的话，上一轮的
        # 约束会残留到下一轮。恢复全量余量，让当轮 by_ep 重新约束。
        for cand in placed:
            key = _ep_key(cand["season"], cand["episode"])
            cand["limit"] = sources_get(sources, cand.get("anime"), key)["duration"]
            cand.pop("floor", None)
        used = _allocate(live, by_index, sources, allow, quota, pre=placed)

        # 拉伸上限收到「同一集里下一个已分配片段的起点」，不能只收到片尾。
        # 2026-07-29 实测：段 11 的 15:18 被拉到 5.8s 之后撞进了段 12 的 15:24。
        _tighten_by_episode(used)

        short = []
        for p in live:
            _, status = size([dict(c) for c in p["clips"]], p["duration"])
            if status == "short":
                short.append(p["index"])
        deepened = (
            _rescue_starved(live, vecs, units, pres)
            if line_model is None
            else _rescue_starved(live, vecs, units, pres, model_name=line_model)
        )
        if not short and not deepened:
            break
        for idx in short:              # 下一轮多要一点，好多分到一个片段
            quota[idx] += MIN_CLIP

    for p in prep:
        if p.get("channel") == "anchor":
            if p["anchor_conflict"]:
                p["status"], p["clips"] = "anchor_overlap", []
            elif any(c is None for c in p["anchor_cands"]):
                # 该集没登记或锚点超出片长——与检索落空同一个终态，交 05 人工指定
                p["status"], p["clips"] = "no_match", []
            else:
                # 锚点段允许尾帧定格补足（EXTEND_MAX 内）：不可替代的名场面/微动
                # 视频自然时长不够时不判 short 死刑，缺口挂末片 extend 交渲染定格
                p["clips"], p["status"] = size(p["anchor_cands"], p["duration"],
                                               allow_extend=True)
            continue
        if not p["hits"] or p["top_score"] < p["threshold"]:
            p["status"], p["clips"] = "no_match", []
            continue
        p["clips"], p["status"] = size(p["clips"], p["duration"])

    if rescuable:
        # rescue-B：救分派失败段（Spec §4.4 Y5, R1）
        # 1. no_source 段：重置无损
        starved = [p for p in prep if p.get("status") == "no_source" and p.get("channel") != "anchor"]
        for p in starved:
            q = p.get("scene") or p.get("query") or p["text"]
            hits = vindex.search_scene(q, patch["vecs"], patch["units"], TOPK)
            hits = sorted(hits, key=lambda h: (-h[0], h[1].episode, h[1].start))
            hits = [(s, u) for s, u in hits if s >= patch["floor"]]
            if hits:
                p.update(
                    channel="scene",
                    hits=hits,
                    top_score=round(float(hits[0][0]), 4),
                    threshold=patch["floor"],
                    via="patch-rescue",
                    rung=1,
                    used_query=q,
                    score=round(float(hits[0][0]), 4),
                    floor=round(float(patch["floor"]), 4),
                )
                p.pop("ep_scope", None)
                p.pop("ep_fell_back", None)
                p["clips"] = []

        rescued_starved = [p for p in starved if p.get("via") == "patch-rescue"]
        if rescued_starved:
            starved_by_index = {p["index"]: p for p in rescued_starved}
            starved_quota = {p["index"]: p["duration"] for p in rescued_starved}
            for _ in range(12):
                for p in rescued_starved:
                    p["clips"] = []
                pre_used = [dict(c) for c in used]
                starved_used = _allocate(rescued_starved, starved_by_index, sources, allow, starved_quota, pre=pre_used)
                _tighten_by_episode(starved_used)
                short_idx = []
                for p in rescued_starved:
                    _, st = size([dict(c) for c in p["clips"]], p["duration"])
                    if st == "short":
                        short_idx.append(p["index"])
                if not short_idx:
                    break
                for idx in short_idx:
                    starved_quota[idx] += MIN_CLIP
            for p in rescued_starved:
                if not p["clips"]:
                    p["status"] = "no_source"
                else:
                    p["clips"], p["status"] = size(p["clips"], p["duration"])
                    used.extend(p["clips"])

        # 2. short 段：禁止重置，走追加补尾，不调 size()，保留老 clips (R1)
        shorts = [p for p in prep if p.get("status") == "short" and p.get("channel") != "anchor"]
        for p in shorts:
            cur_dur = sum(c["dur"] for c in p["clips"])
            residual = round(p["duration"] - cur_dur, 3)
            # 早退优化：缺口比 MIN_CLIP 还小就不必花一次 search_scene。
            # 真正的闸在下面 `append_dur < MIN_CLIP`（两层都留是故意的：
            # 删任意一层行为不变，删两层闪帧才会漏进成片）。
            if residual < MIN_CLIP:
                continue
            q = p.get("scene") or p.get("query") or p["text"]
            hits = vindex.search_scene(q, patch["vecs"], patch["units"], TOPK)
            hits = sorted(hits, key=lambda h: (-h[0], h[1].episode, h[1].start))
            hits = [(s, u) for s, u in hits if s >= patch["floor"]]
            if not hits:
                continue

            for sc, u in hits:
                cand = candidate(sc, u, sources, allow, floor=patch["floor"])
                if cand is None or _overlaps(cand, used):
                    continue
                # 计算受同素材下一个已分配片段约束的 safe_limit（防画面越界复用，Spec §4.4 P1-1）
                safe_limit = cand["limit"]
                for other in used:
                    if (other.get("anime"), other.get("season"), other.get("episode")) == (cand.get("anime"), cand.get("season"), cand.get("episode")):
                        if other["start"] > cand["start"]:
                            safe_limit = min(safe_limit, other["start"] - OVERLAP_GAP)
                room = round(safe_limit - cand["start"], 3)
                if room < MIN_CLIP:
                    continue
                append_dur = round(min(room, residual), 3)
                if append_dur < MIN_CLIP:
                    continue

                cand["dur"] = append_dur
                cand.pop("limit", None)
                cand.pop("span", None)
                cand.pop("floor", None)

                p["clips"].append(cand)
                used.append(cand)

                if not p.get("via"):
                    p["via"] = "patch-rescue"
                p["patch_score"] = round(float(sc), 4)
                p["patch_floor"] = round(float(patch["floor"]), 4)

                residual = round(p["duration"] - sum(c["dur"] for c in p["clips"]), 3)
                if residual < MIN_CLIP:
                    break

            new_total = sum(c["dur"] for c in p["clips"])
            if abs(new_total - p["duration"]) <= SEG_TOL:
                p["status"] = "ok"

    out = [{k: v for k, v in p.items() if k not in ("hits", "got", "anchor_cands",
                                                    "anchor_conflict", "ladder_step")}
           for p in sorted(prep, key=lambda x: x["index"])]

    dest = episode / "04-clips.json"
    # 1. 手改检测闸 (Spec §4.2 R1-r8, B1-r9, B2-r9) 与 prepatch 备份
    if dest.exists():
        if patch:
            dest.with_name("04-clips.json.prepatch.bak").write_text(
                dest.read_text(encoding="utf-8"), encoding="utf-8"
            )
        try:
            old_data = json.loads(dest.read_text(encoding="utf-8"))
            old_segs = old_data.get("segments", [])
            old_by_idx = {s["index"]: s for s in old_segs}
            new_by_idx = {s["index"]: s for s in out}

            suspicious_segs = []
            for idx, nseg in new_by_idx.items():
                oseg = old_by_idx.get(idx)
                if not oseg:
                    continue
                if oseg != nseg:
                    is_patch_rescue = (
                        nseg.get("via") == "patch-rescue"
                        or any(c.get("anime") == patch_pool for c in nseg.get("clips", []))
                    )
                    was_failed = oseg.get("status") in ("no_match", "no_source", "short")
                    if not (was_failed and is_patch_rescue):
                        suspicious_segs.append((idx, oseg, nseg))

            if suspicious_segs and not force:
                seg_list_str = "、".join(f"段{idx}" for idx, _, _ in suspicious_segs)
                raise SystemExit(
                    f"FAIL 检测到段落产物变化（{seg_list_str}）：\n"
                    f"     这些段的产物会变且不是补丁/rescue 引起——可能来自手改 04-clips.json 或稿件改动。\n"
                    f"     请先确认：先 approve 当前版、把手改片段誉走，或传 --force 显式确认丢弃覆盖。"
                )
        except json.JSONDecodeError as e:
            print(f"WARN 旧 04-clips.json 不可读，无法 diff，手改检测跳过: {e}", file=sys.stderr)
        except SystemExit:
            raise
        except Exception as e:
            print(f"WARN 旧 04-clips.json 解析异常，手改检测跳过: {e}", file=sys.stderr)

    # 2. approved 过期大字 WARN (Spec §4.2 R6)
    appr_path = episode / "04-clips.approved.json"
    if appr_path.exists():
        try:
            appr_data = json.loads(appr_path.read_text(encoding="utf-8"))
            appr_segs = appr_data.get("segments", [])
            if appr_segs != out:
                print("=" * 60, file=sys.stderr)
                print("⚠️  警告: 04-clips.approved.json 已过期！当前生成产物与 approved 存在段级内容差异。", file=sys.stderr)
                print("    必须重新走 05 人工审片与 approve：python -m pipeline.review <期> --approve", file=sys.stderr)
                print("=" * 60, file=sys.stderr)
        except Exception:
            pass
    # 原子落盘（审计 2-27）：产物即状态，不许半份
    paths.atomic_write(dest, json.dumps({
        "anime": anime,
        "animes": pools,
        "total_duration": sum(s["duration"] for s in out),
        "segments": out,
    }, ensure_ascii=False, indent=2))
    return dest


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("episode", type=Path)
    ap.add_argument("--anime", default=None)
    ap.add_argument("--index-dir", type=Path, default=INDEX_DIR)
    ap.add_argument("--refit", action="store_true",
                     help="人审改过 start/source 之后，把每段 dur 重排到满足段级不变量。"
                          "只读写 04-clips.json，不碰检索——别跟不带 --refit 的正常调用搞混，"
                          "后者会重新检索并覆盖人改结果")
    ap.add_argument("--force", action="store_true",
                     help="跳过 02-script.md 台词哈希与 03-audio 配音的因果一致性检查")
    a = ap.parse_args()
    paths.require_data()

    if a.refit:
        src = a.episode / "04-clips.json"
        if not src.exists():
            raise SystemExit(f"FAIL 缺 {src}")
        manifest_path = a.episode / "03-audio" / "manifest.json"
        if not manifest_path.exists():
            raise SystemExit(f"FAIL 缺 {manifest_path}")
        data = json.loads(src.read_text(encoding="utf-8"))
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        script_path = a.episode / "02-script.md"
        if script_path.exists():
            verify_script_vo_hash(script_path, manifest_data, force=a.force)
        audio = manifest_data["segments"]
        # 跨番产物（2026-09-06 起带 animes 列表）按复合键加载；旧单番产物没有
        # animes 字段，退回顶层 anime 单番——旧文件不用手工迁移
        animes = data.get("animes") or [data["anime"]]
        sources = (load_sources_multi(animes) if len(animes) > 1
                   else load_sources(animes[0]))
        segments, report = refit(data["segments"], audio, sources)
        data["segments"] = segments
        # refit 改的是人审（--approve）之后的产物，先备份再原子重写（审计 2-27）：
        # 写一半崩溃连「人改过什么样」都恢复不了
        (src.with_name(src.name + ".prerefit.bak")
         ).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        paths.atomic_write(src, json.dumps(data, ensure_ascii=False, indent=2))
        print("\n".join(report) if report else "已对齐，无需调整")
        print(f"→ {src}")
        return 0

    dest = run(a.episode, a.index_dir, a.anime, force=a.force)
    data = json.loads(dest.read_text(encoding="utf-8"))
    segs = data["segments"]

    bad = 0
    multi = len(data.get("animes") or [data["anime"]]) > 1
    for s in segs:
        # 跨番期片段归属必须可见：同 S01E01 两部番各有一份，只看集号会看错
        eps = sorted({(f"{c.get('anime') or '?'}{_ep_key(c['season'], c['episode'])}"
                       if multi else _ep_key(c["season"], c["episode"]))
                      for c in s["clips"]})
        # ok_extended（锚点段尾帧定格补足）是可渲染终态，不算坏段，但状态串照打
        mark = "    " if s["status"] in ("ok", "ok_extended") else "★   "
        if s["status"] not in ("ok", "ok_extended"):
            bad += 1
        # 用到第几级要显示出来：第 2、3 级说明那条 `查询` 写得不行，
        # 是回去改稿的信号，不是可以忽略的细节。
        rung = {2: "  [第2级·备选]", 3: "  [第3级·配音原文]"}.get(s.get("rung", 1), "")
        if s.get("rescue"):
            rung += f"  [首选被占·第{s['rescue']['rung']}级救回]"
        if s.get("via") == "patch-rescue":
            rung += "  [补丁补位]"
        # 通道与过滤要显示出来：**画面分数和台词分数不可比**，不标出来看的人会拿
        # 一列数横着比。退回也要显示——它说明那一段的角色过滤没起作用。
        chan = ("锚点" if s.get("channel") == "anchor"
                else "画面" if s.get("channel") == "scene" else "台词")
        who = f"·{s['person']}" if s.get("person") else ""
        if s.get("filter_fell_back"):
            who += "(过滤为空→退回)"
        # 集号与降级要显示出来：集级没命中掉到季内/全空间，说明集号或查询
        # 写得不稳，是回去改稿的信号（ADR-0004）；没写集字段的段不显示。
        ep = f"·{s['episode']}" if s.get("episode") else ""
        if s.get("ep_fell_back"):
            ep += " (→季内)" if s.get("ep_scope") == 1 else " (→全空间)"
        # 锚点段没有检索分（ADR-0008）：分数位显示锚点原文，别让人拿
        # 一个不存在的分数横着比。
        score = (f"{s['top_score']:.3f}" if s.get("top_score") is not None
                 else (s.get("anchor") or {}).get("raw", "—"))
        print(f"{mark}段{s['index']:2d}  {s['duration']:5.1f}s  "
              f"{len(s['clips'])} 片段  {chan}{who} {score}  "
              f"{'/'.join(eps) or '—'}  {s['status']}{rung}{ep}")

    n_clips = sum(len(s["clips"]) for s in segs)
    print("-" * 66)
    print(f"{len(segs)} 段 / {n_clips} 个片段 / {data['total_duration']:.1f}s → {dest}")
    if bad:
        print(f"★ {bad} 段不是 ok，渲染前必须处理")
        try:
            from . import scout
            p_res = scout.probe(a.episode)
            if p_res.get("patchable"):
                print("  → 存在可补料缺口，REPL 内敲 /scout 生成派工单")
            elif p_res.get("unrescuable"):
                print("  → 失败段补丁池结构上无法救回，请改锚点或修改文案")
        except Exception:
            pass
    n_ext = sum(1 for s in segs if s["status"] == "ok_extended")
    if n_ext:
        print(f"◆ {n_ext} 段尾帧定格补足（ok_extended），审片时留意末段定格")
    from .review import format_motion_brief, scan_motion_candidates
    try:
        motion_brief = format_motion_brief(scan_motion_candidates(data, a.episode))
        if motion_brief:
            print(motion_brief)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"WARN 动效候选扫描失败（已跳过）：{exc}", file=sys.stderr)
    print("下一步：人抽检时间码，确认后另存为 04-clips.approved.json")
    return 1 if bad else 0


# 跨模块公开契约（供 recheck.py 使用；转发以兼容既有测试 monkeypatch）
def by_character(*args, **kwargs):
    return _by_character(*args, **kwargs)


ladder = _ladder


if __name__ == "__main__":
    raise SystemExit(main())
