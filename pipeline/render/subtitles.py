"""字幕宽度排版、断句折行、错别字映射、门禁巡检与 ASS 生成。"""

from __future__ import annotations
from collections.abc import Callable
from dataclasses import dataclass
import json
import re
from pathlib import Path
from .. import bgm, ffmpeg_env, paths
from . import probe


# 字幕样式。1080p 下 54px 约等于画面高度的 5%，是竖屏解说号的常见字号；
# MarginV 90 把字托在下方安全区内，MarginL/R 各 120 保证不顶到边——
# 这三个数直接决定质检的「字幕不超框」过不过。
#
# **字体名必须是本机 fontconfig 认得的。** libass 找不到会静默退到默认字体，
# 而默认字体多半没有中文字形——渲出来是一屏方块，不报错。换机器先确认这个名字存在：
#     fc-list :lang=zh family | head
FONT = paths.conf("subtitle.font", "Hiragino Sans GB")

FONT_SIZE = paths.conf("subtitle.size", 54)

MARGIN_V = paths.conf("subtitle.margin_v", 90)

MARGIN_LR = paths.conf("subtitle.margin_lr", 120)

# D86：试看块的原片台词样式（`SRC`）。只在有原片台词时才写进样式表，旁白期的 vo.ass 逐字节不变。
# 与旁白同款：2026-10-13 人在《伪恋》S01E07 真实帧上比过 A（同款）/ B（46px 淡黄），选 A。
SRC_STYLE_LINE = (
    f"Style: SRC,{FONT},{FONT_SIZE},&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,3,1,2,"
    f"{MARGIN_LR},{MARGIN_LR},{MARGIN_V},1\n"
)

def _ass_time(t: float) -> str:
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"

def usable_width() -> float:
    """边距之内按约定宽度算放得下多少格（一格 = 字号 FONT_SIZE 像素）。

    这是折行约定的上限，不是像素：libass 渲出来一个汉字约 46.5 px，不是 54 px（D146）。
    qc 的「字幕不超宽」按真实像素卡边距（`subtitle_metrics`），不按它。
    """
    return (probe.W - MARGIN_LR * 2) / FONT_SIZE

def per_line() -> float:
    """折行的目标宽度，比硬上限少半格。

    这半格是留给避头尾的：收尾标点即使超出目标也要留在本行，最多多占半格。
    折行目标和硬上限分开，超宽检查才不会被这个设计内的溢出误报。
    """
    return int(usable_width()) - 0.5

# 不能出现在行首的标点（避头尾）。断在这里会让标点孤零零挂在下一行开头。
_NO_LINE_START = "，。、；：？！）」』】〉》…”’·—"

_OPENING = "（「『【〈《“‘"

def char_width(ch: str) -> float:
    """折行约定里的字符宽度，以一个汉字为 1：中文标点与 ASCII 记半格。

    这是定「一行放多少字」的约定，不是像素。2026-10-25 实测（D146）中文标点在行中
    占满一个汉字宽、大写与数字比半格宽；约定宽度对汉字偏大（1 格 = 54 px，实际约 46.5 px），
    至今的稿子都还在边距内。真实像素宽见 `subtitle_metrics.text_px`，qc 按它卡边距。
    """
    if ch in _NO_LINE_START or ch in _OPENING:
        return 0.5
    return 1.0 if ord(ch) > 0x2E80 else 0.5

def line_width(s: str) -> float:
    return sum(char_width(c) for c in s)

# 连续 ASCII 单词（含数字与所有格撇号，如 Tower / Lovers / Mind's / 250），
# 折行时优先保持整词不拆；只有单词本身超过整行宽度时才退回逐字符折断。
_ASCII_WORD = re.compile(r"[A-Za-z0-9']+")

def wrap(text: str, width: float) -> list[str]:
    """按视觉宽度折行。

    **必须自己折，不能指望 libass。** ASS 的 WrapStyle 依赖空格找断点，
    中文整句没有空格，libass 就不折——2026-07-29 实测，91 字的段落被渲成一整行
    横贯画面，两端各被切掉十几个字，而质检的「字幕不超框」还判了通过
    （它算的是「应该折成几行」，没验「实际折没折」）。
    """
    lines: list[str] = []
    cur, w = "", 0.0

    def _push_char(ch: str) -> None:
        nonlocal cur, w
        cw = char_width(ch)
        # 避头尾：收尾标点即使超宽也留在本行，不许挂到下一行开头
        if w + cw > width and ch not in _NO_LINE_START and cur:
            lines.append(cur)
            cur, w = "", 0.0
        cur += ch
        w += cw

    i, n = 0, len(text)
    while i < n:
        m = _ASCII_WORD.match(text, i)
        if m:
            tok = m.group(0)
            i = m.end()
            tw = line_width(tok)
            if w + tw <= width:
                cur += tok
                w += tw
                continue
            if tw <= width and cur:
                lines.append(cur)
                cur, w = tok, tw
                continue
            # 单个词本身超过整行宽度或当前行为空：退回逐字符折断
            for ch in tok:
                _push_char(ch)
            continue
        _push_char(text[i])
        i += 1
    if cur:
        lines.append(cur)
    return lines

# 句内可以断卡的地方，按优先级。只在单句一行放不下时才用。
_SUB_BREAK = "，、；：？！"

# 破折号也是断卡点。它在这个稿子的声音里**本来就是一个停顿**（见 skills/write-script/VOICE.md
# 「破折号做转折与补充，念的时候正好是一个停顿」），所以在这儿断卡与配音天然合拍。
#
# 2026-07-30 加的：「跟这种人相处最省心的就在这儿——你永远不用猜她那句"好啊"后面藏着什么。」
# 33.5 格，一行放不下，而句中一个逗号都没有，`_SUB_BREAK` 找不到断点只能让它折两行。
# 唯一的天然停顿就是那个破折号。
#
# **中文破折号是两个字符，必须等一对补全再断**，否则会留下孤零零一个「—」在行尾。
_DASH = "——"

_OPEN_BRACKET_BREAK = "《「『"

_CLOSE_BRACKET_BREAK = "》」』"

_ATTACH_AFTER_CLOSE = "的里上中之与和"

def _split_by_brackets(piece: str, limit: float) -> list[str]:
    """片段仍超单行上限时，兜底在书名号/引号外边界断卡，避免因缺逗号折成两行。"""
    if line_width(piece) <= limit:
        return [piece]

    # 只允许在边界外侧切：开括前（前面须有实质内容且非连续左括），闭括后（后面须有实质内容且非避行首标点或黏连虚词）
    bbreaks = [
        b for b in range(1, len(piece))
        if (
            piece[b] in _OPEN_BRACKET_BREAK
            and piece[:b].strip()
            and piece[b - 1] not in _OPENING
        ) or (
            piece[b - 1] in _CLOSE_BRACKET_BREAK
            and piece[b:].strip()
            and piece[b] not in _NO_LINE_START
            and piece[b] not in _ATTACH_AFTER_CLOSE
        )
    ]
    if not bbreaks:
        return [piece]

    out, start = [], 0
    while start < len(piece):
        if line_width(piece[start:]) <= limit:
            out.append(piece[start:])
            break
        fits = [b for b in bbreaks if b > start and line_width(piece[start:b]) <= limit]
        if fits:
            # 剩余一段就能两卡收尾时选两侧长度最均衡的断点，避免首片只剩一两个字或尾片失衡
            two_way = [b for b in fits if line_width(piece[b:]) <= limit]
            if two_way:
                b = min(two_way, key=lambda x: abs(line_width(piece[start:x]) - line_width(piece[x:])))
            else:
                b = fits[-1]
        else:
            nxt = [b for b in bbreaks if b > start]
            if not nxt:
                out.append(piece[start:])
                break
            b = nxt[0]
        out.append(piece[start:b])
        start = b
    return out

def _split_long(sent: dict) -> list[dict]:
    """单句一行放不下时，在逗号处再切，时长按字数比例分。

    合成的单位是句子，字幕的单位是「一行放得下的一段」——两者不必相同。
    2026-07-29 实测 46 张卡里有 2 张是单句就有 40 字（「在户部告白之前，当着所有人的
    面走过去，说我从很早以前就开始喜欢你了，请和我交往吧。」），一行塞不下。
    在句中断卡不影响配音，因为音频是连续的，只是字幕换一张。
    按字数比例分时长是近似，但同一句内语速本来就基本恒定，误差在几十毫秒量级。
    """
    text = sent["text"]
    limit = per_line()
    if line_width(text) <= limit:
        return [sent]

    # 断点候选：标点之后，或破折号**成对**之后。
    # 中文破折号是两个字符，断在第一个后面会在行尾留下孤零零一个「—」。
    breaks = [i + 1 for i, ch in enumerate(text)
              if ch in _SUB_BREAK or text[max(0, i - 1):i + 1] == _DASH]
    if not breaks:
        pieces = [text]
    else:
        # **贪心断行：在放得下的断点里取最远的。**
        #
        # 原先的写法是「攒够半行且遇到标点就断」，那个 0.5 的系数是个魔法数，
        # 而且它的失败方式是错的：断点不达标就整句放弃、折成两行——
        # **而折行比稍短的卡更糟**，正是这个检查项要防的东西。
        # 2026-07-30 踩的：「跟这种人相处最省心的就在这儿——你永远不用猜…」
        # 破折号处正好 15.0 格，半行门槛 15.25，差 0.25 格，于是折了两行。
        #
        # 换成贪心之后没有可调参数：能放下就继续往后，放不下就在上一个断点收。
        pieces, start = [], 0
        while start < len(text):
            fits = [b for b in breaks
                    if b > start and line_width(text[start:b]) <= limit]
            if fits:
                start, piece = fits[-1], text[start:fits[-1]]
            else:
                # 一个断点都放不下（两个标点之间就超宽），取最近的那个：
                # 宁可这一片超宽，也别把整句退回去折行
                nxt = [b for b in breaks if b > start]
                if not nxt:
                    break
                start, piece = nxt[0], text[start:nxt[0]]
            pieces.append(piece)
        if start < len(text):              # 末尾没有标点收尾时的残余
            pieces.append(text[start:])

    # 对仍超单行上限的片段（句内缺少逗号但含书名号/引号），再按括界兜底拆分
    pieces = [sub for p in pieces for sub in _split_by_brackets(p, limit)]

    if len(pieces) > 1 and line_width(pieces[-1]) < limit * 0.25 \
            and line_width(pieces[-2] + pieces[-1]) <= limit:
        pieces[-2:] = [pieces[-2] + pieces[-1]]   # 尾巴太短就并回上一片
    if len(pieces) <= 1:
        return [sent]

    total = sum(line_width(p) for p in pieces) or 1.0
    out, at = [], sent["start"]
    for p in pieces:
        d = sent["duration"] * line_width(p) / total
        out.append({"text": p, "start": round(at, 3), "duration": round(d, 3)})
        at += d
    return out

def cards(take: dict, seg_dur: float) -> list[tuple[str, float, float]]:
    """把一段拆成若干张字幕卡：(文本, 段内起点, 时长)。

    **一张卡放一行，不许折行。** 整段一张卡的时候，91 字的段落要折三行糊住半个画面。
    分卡的天然单位是句子——按句合成本来就把每句的时长单独量出来了（`sentences`），
    时间轴直接拿来用，与配音严丝合缝，不需要估算。

    短句合并：连着的短句只要合起来还能塞进一行就并成一张卡，
    否则「对。」「你没听错。」这种四五个字的句子会一闪一张，反而更花。
    """
    sents = take.get("sentences")
    if not sents:                      # 旧 manifest 没这个字段，退回整段一张卡
        return [(take["text"], 0.0, seg_dur)]

    sents = [x for s in sents for x in _split_long(s)]
    out: list[tuple[str, float, float]] = []
    buf, buf_start, buf_end = "", None, None
    for s in sents:
        merged = buf + s["text"]
        if buf and line_width(merged) > per_line():
            out.append((buf, buf_start, buf_end - buf_start))
            buf, buf_start = "", None
        if buf_start is None:
            buf_start = s["start"]
        buf += s["text"]
        buf_end = s["start"] + s["duration"]
    if buf:
        # 最后一张卡挂到段末，别在段尾留一小段没字幕的空档
        out.append((buf, buf_start, max(buf_end, seg_dur) - buf_start))
    return out

def _ass_escape(text: str) -> str:
    r"""ASS 正文转义（2026-08-16 审计 2-24；二次审计 §6-3 补反斜杠）：
    `{...}` 是 override 标签块的语法，稿件文本带着花括号会被 libass 当标签
    整段吃掉——字幕内容凭空消失且不报错；换行会拆坏 Dialogue 行结构；
    `\N`/`\h` 在花括号**外**同样是标签（折行/硬空格），字面反斜杠进稿件
    会被吃成折行或丢字。花括号与反斜杠都换成全角同形字符，换行压成空格——
    全角替换在中文语境里视觉几乎无差，且和花括号同一条取舍。"""
    return (text.replace("\\", "＼")
                .replace("{", "｛").replace("}", "｝")
                .replace("\r", " ").replace("\n", " "))

# D132 字幕显示替换表（2026-10-23 supercell 二期）：配音要中文数字与罗马字（TTS 读得准），
# 字幕要阿拉伯数字与日文原名（观众看得快）。字幕取自 manifest 的句子原文，改稿件会让 tts
# 判「文本变了」整段重配——所以只在上屏这一层换，配音与台词哈希都不动。
# 键必须原样出现在某张字幕的句子里：一个都没命中的键当场报——拼错的键静默不生效，
# 观众看到的还是旧写法，正是要防的。
SUBTITLE_MAP = "02-subtitles.json"

def load_subtitle_map(episode: Path) -> dict[str, str]:
    """读本期 `02-subtitles.json`（{原文: 上屏写法}，`_` 开头的键是注释）。没有文件 = 空表。"""
    p = episode / SUBTITLE_MAP
    if not p.exists():
        return {}
    raw = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SystemExit(f"FAIL {SUBTITLE_MAP} 必须是 {{原文: 上屏写法}} 对象")
    table = {k: v for k, v in raw.items() if not k.startswith("_")}
    bad = [k for k, v in table.items() if not k or not isinstance(v, str) or not v.strip()]
    if bad:
        raise SystemExit(f"FAIL {SUBTITLE_MAP} 有空键或空值：{bad[:8]}")
    return table

def apply_subtitle_map(audio: list[dict], table: dict[str, str]) -> list[dict]:
    """返回替换过上屏文本的 manifest 段副本（原 manifest 不动）。

    一遍扫描、长键优先：替换结果不再参与匹配，`十一` 不会把已换好的值再换一次。
    命中按真正上屏的单位算（有 `sentences` 就按句）——跨句的键整段文本里找得到、
    上屏时却换不到，必须算没命中。
    """
    if not table:
        return audio
    pat = re.compile("|".join(re.escape(k) for k in sorted(table, key=len, reverse=True)))
    hit: set[str] = set()

    def sub(text: str) -> str:
        def one(m: re.Match) -> str:
            hit.add(m.group(0))
            return table[m.group(0)]
        return pat.sub(one, text)

    out = []
    for a in audio:
        b = dict(a)
        if a.get("sentences"):
            b["sentences"] = [dict(s, text=sub(s["text"])) for s in a["sentences"]]
            b["text"] = pat.sub(lambda m: table[m.group(0)], a["text"])
        else:
            b["text"] = sub(a["text"])
        out.append(b)
    miss = [k for k in table if k not in hit]
    if miss:
        raise SystemExit(
            f"FAIL {SUBTITLE_MAP} 有 {len(miss)} 个键在字幕句子里找不到（拼错，或跨了句）：{miss[:8]}")
    return out

@dataclass(frozen=True)
class SubtitleCardInfo:
    """单张上屏字幕卡的折行与宽度实测快照（供 render / qc / check_script 共用）。"""

    card_id: str
    text: str
    lines: list[str]
    grid_width: float
    line_px: list[float]

@dataclass(frozen=True)
class SubtitleReport:
    """字幕四项检查的共享结果。"""

    cards: list[SubtitleCardInfo]
    empty: list[str]
    too_wide: list[tuple[str, int]]
    multi: list[SubtitleCardInfo]
    too_tall: list[tuple[str, int]]
    cap_px: int
    max_lines: int
    widest_px: float
    tallest: int

def inspect_subtitles(
    items: list[tuple[str, dict, dict]],
    *,
    check_px: bool = True,
    measure_px: Callable[[str], float] | None = None,
    margin_v: int | None = None,
) -> SubtitleReport:
    """对即将上屏的字幕卡执行统一版式检查：空段 / 像素超宽 / 折行 / 超高。

    `items` = [(前缀, 段落, manifest 段)]，由 `render.verify_subtitles`、`qc._subtitle_checks`
    与 `check_script` 共用同一份分卡、折行与超宽判据，避免三处各写各的而漂移。
    """
    from .. import subtitle_metrics as sm

    cap = sm.max_px()
    eff_margin_v = int(MARGIN_V) if margin_v is None else int(margin_v)
    max_lines = max(1, int((probe.H - eff_margin_v * 2) // (FONT_SIZE * 1.2)))
    px_fn = measure_px if measure_px is not None else (sm.text_px if check_px else None)
    target_w = per_line()

    empty: list[str] = []
    card_infos: list[SubtitleCardInfo] = []
    too_wide: list[tuple[str, int]] = []
    multi: list[SubtitleCardInfo] = []
    too_tall: list[tuple[str, int]] = []
    widest = 0.0
    tallest = 0

    for pre, s, a in items:
        seg_id = f"{pre}{s['index']}"
        seg_text = s["text"] if s.get("text") is not None else (a.get("text") or "")
        if not str(seg_text).strip():
            empty.append(seg_id)
        raw_dur = s.get("duration") if s.get("duration") is not None else a.get("duration")
        dur = float(1.0 if raw_dur is None else raw_dur)
        for j, (card, _, _) in enumerate(cards(a, dur)):
            cid = f"{seg_id}-{j + 1}"
            stripped = card.strip()
            if not stripped:
                if seg_id not in empty:
                    empty.append(cid)
                continue
            ls = wrap(stripped, target_w)
            ws = [px_fn(x) for x in ls] if px_fn is not None else []
            info = SubtitleCardInfo(
                card_id=cid,
                text=stripped,
                lines=ls,
                grid_width=line_width(stripped),
                line_px=ws,
            )
            card_infos.append(info)
            if ws:
                mx = max(ws)
                widest = max(widest, mx)
                if mx > cap:
                    too_wide.append((cid, round(mx)))
            tallest = max(tallest, len(ls))
            if len(ls) > max_lines:
                too_tall.append((cid, len(ls)))
            if len(ls) > 1 or any(w > cap for w in ws):
                multi.append(info)

    return SubtitleReport(
        cards=card_infos,
        empty=empty,
        too_wide=too_wide,
        multi=multi,
        too_tall=too_tall,
        cap_px=cap,
        max_lines=max_lines,
        widest_px=widest,
        tallest=tallest,
    )

def verify_subtitles(
    segments: list[dict],
    audio: list[dict],
    *,
    measure_px: Callable[[str], float] | None = None,
    margin_v: int | None = None,
) -> SubtitleReport:
    """渲染入口的 0 秒 fail-fast 字幕门禁（D171）：切片与 ffmpeg 编码前拦截空段/超宽/折行。"""
    rep = inspect_subtitles(
        [("", s, a) for s, a in zip(segments, audio)],
        check_px=True,
        measure_px=measure_px,
        margin_v=margin_v,
    )
    if not (rep.empty or rep.too_wide or rep.multi or rep.too_tall):
        return rep

    lines = ["FAIL 字幕预检未通过（切片前拦截，避免空跑渲染）："]
    if rep.empty:
        lines.append(f"  [字幕无空段] 空段/空卡：{'、'.join(rep.empty[:10])}")
    if rep.too_wide:
        lines.append(
            f"  [字幕不超宽] {len(rep.too_wide)} 张卡单行超出 {rep.cap_px} px："
            + "、".join(f"{cid}({px}px)" for cid, px in rep.too_wide[:8])
        )
    if rep.too_tall:
        lines.append(f"  [字幕不超高] 最多 {rep.tallest} 行 > 上限 {rep.max_lines}：{rep.too_tall[:8]}")
    if rep.multi:
        lines.append(
            f"  [字幕每卡一行] {len(rep.multi)} 张卡折行或超宽"
            f"（折行目标 {per_line():g} 格，像素上限 {rep.cap_px} px）："
        )
        for c in rep.multi[:20]:
            if len(c.lines) > 1:
                px_note = f"，最宽行 {round(max(c.line_px))} px / 上限 {rep.cap_px} px" if c.line_px else ""
                lines.append(
                    f"    - {c.card_id}：折成 {len(c.lines)} 行"
                    f"（宽 {c.grid_width:g} 格 > {per_line():g} 格{px_note}）：「{c.text}」"
                )
            else:
                lines.append(
                    f"    - {c.card_id}：单行超宽"
                    f"（实测 {round(max(c.line_px))} px > 上限 {rep.cap_px} px，约定宽 {c.grid_width:g} 格）：「{c.text}」"
                )
        if len(rep.multi) > 20:
            lines.append(f"    ... 另有 {len(rep.multi) - 20} 张未展开")
    lines.append("     修法：在超格长子句内加逗号/破折号断卡，或调整 02-subtitles.json 上屏写法后再渲染。")
    raise SystemExit("\n".join(lines))

_BG_BOX_TOPIC_RE = re.compile(r"^\s*(?:字幕底框|subtitle_bg_box)\s*[:：]\s*(\S+)", re.M | re.I)

_MARGIN_V_TOPIC_RE = re.compile(r"^\s*(?:字幕下边距|subtitle_margin_v)\s*[:：]\s*(\S+)", re.M | re.I)

def _parse_bool_flag(raw: object, field: str) -> bool:
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in ("true", "1", "yes", "on", "开", "开启"):
        return True
    if s in ("false", "0", "no", "off", "关", "关闭"):
        return False
    raise SystemExit(f"FAIL {field} 不支持 {raw!r}（仅允许 开/关 或 true/false）")

def resolve_subtitle_style(
    episode: Path | None = None, pool: str | None = None
) -> dict[str, object]:
    """解析硬字幕避让样式（期级 01-topic.md > 池级配置 > 全局配置 > 默认关闭）。

    默认 `bg_box=False`、`margin_v=MARGIN_V`，保证存量动漫成片 vo.ass 逐字节不变。
    """
    bg_box_raw: object = None
    margin_v_raw: object = None
    if episode is not None:
        topic = episode / "01-topic.md"
        if topic.is_file():
            text = topic.read_text(encoding="utf-8")
            if m := _BG_BOX_TOPIC_RE.search(text):
                bg_box_raw = m.group(1)
            if m := _MARGIN_V_TOPIC_RE.search(text):
                margin_v_raw = m.group(1)

    if bg_box_raw is None and pool:
        by_pool = paths.conf("subtitle.bg_box_by_pool", {})
        if isinstance(by_pool, dict) and pool in by_pool:
            bg_box_raw = by_pool[pool]
    if bg_box_raw is None:
        bg_box_raw = paths.conf("subtitle.bg_box", False)
    bg_box = _parse_bool_flag(bg_box_raw, "subtitle.bg_box")

    if margin_v_raw is None and pool:
        mv_by_pool = paths.conf("subtitle.margin_v_by_pool", {})
        if isinstance(mv_by_pool, dict) and pool in mv_by_pool:
            margin_v_raw = mv_by_pool[pool]
    if margin_v_raw is None:
        margin_v = int(MARGIN_V)
    else:
        try:
            margin_v = int(str(margin_v_raw).strip())
        except (TypeError, ValueError) as exc:
            raise SystemExit(f"FAIL subtitle.margin_v 必须是正整数，收到 {margin_v_raw!r}") from exc
        if margin_v < 0:
            raise SystemExit(f"FAIL subtitle.margin_v 必须为非负整数，收到 {margin_v_raw!r}")
    return {"bg_box": bg_box, "margin_v": margin_v}

def subtitle_style_line(
    name: str = "VO", *, bg_box: bool = False, margin_v: int | None = None
) -> str:
    """生成单行 ASS Style 定义（纯函数）。

    - `bg_box=False`（默认）：`BorderStyle=1,Outline=3,Shadow=1`，与既有 `VO`/`SRC` 样式逐字节一致；
    - `bg_box=True`：`BorderStyle=3,Outline=8,Shadow=0` + 半透明黑底框 `&H66000000`，遮挡源片自带硬字幕。
    """
    mv = int(MARGIN_V) if margin_v is None else int(margin_v)
    if bg_box:
        return (
            f"Style: {name},{FONT},{FONT_SIZE},&H00FFFFFF,&H66000000,&H66000000,"
            f"0,0,0,0,100,100,0,0,3,8,0,2,{MARGIN_LR},{MARGIN_LR},{mv},1"
        )
    return (
        f"Style: {name},{FONT},{FONT_SIZE},&H00FFFFFF,&H00000000,&H80000000,"
        f"0,0,0,0,100,100,0,0,1,3,1,2,{MARGIN_LR},{MARGIN_LR},{mv},1"
    )

def build_ass(segments: list[dict], audio: list[dict], dest: Path,
              starts: dict[int, float] | None = None,
              extra: list[tuple[float, float, str]] | None = None,
              hud: tuple[str, list[str]] | None = None,
              *,
              bg_box: bool = False,
              margin_v: int | None = None) -> Path:
    """口播原文按句上屏。时间轴取自配音每句的真实时长，天然严丝合缝。

    试听型的段落起点带音乐段偏移（`starts`：段落号 → 成片起点）；
    `starts` 为 None 时段落连续累计（普通期，行为不变）。
    `extra`（D86）：试看块的原片台词（成片起、止、文本），用 `SRC` 样式上屏；
    `hud`：方案 C 章节顶栏 `(样式行, 事件行)`；None = 不加，vo.ass 逐字节不变。
    `bg_box` / `margin_v`：硬字幕避让底框（ASS `BorderStyle=3`）与下边距覆盖；默认关闭，vo.ass 逐字节不变。

    用 ASS 而不是 SRT：SRT 没有样式，字号边距要在滤镜里另外传，
    而 `force_style` 对中文字体名的转义在不同 ffmpeg 构建上表现不一致。
    """
    vo_style = subtitle_style_line("VO", bg_box=bg_box, margin_v=margin_v)
    src_style = (subtitle_style_line("SRC", bg_box=bg_box, margin_v=margin_v) + "\n") if extra else ""
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {probe.W}
PlayResY: {probe.H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
{vo_style}
{src_style}{hud[0] if hud else ""}
[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""
    lines, t = [], 0.0
    for s, a in zip(segments, audio):
        if starts is not None:
            t = starts.get(s["index"], t)
        for card, start, dur in cards(a, s["duration"]):
            if not card.strip():
                raise SystemExit(
                    f"FAIL 段落 {s['index']} 有一张空字幕卡——空内容报错，"
                    f"不静默渲一张空卡（qc 的「字幕无空段」查的是段落文本，"
                    f"这里的守卫兜分卡后的空片）")
            body = r"\N".join(wrap(_ass_escape(card.strip()), per_line()))
            lines.append(
                f"Dialogue: 0,{_ass_time(t + start)},{_ass_time(t + start + dur)},"
                f"VO,,0,0,0,,{body}"
            )
        t += s["duration"]
    for start, end, text in extra or []:
        if not text.strip():
            continue
        body = r"\N".join(wrap(_ass_escape(text.strip()), per_line()))
        lines.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},SRC,,0,0,0,,{body}")
    if hud:
        lines.extend(hud[1])
    dest.write_text(head + "\n".join(lines) + "\n", encoding="utf-8")
    return dest
