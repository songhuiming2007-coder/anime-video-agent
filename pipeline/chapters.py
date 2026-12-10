"""章节进度条（方案 C 纪实窄顶栏）解析、宽度检验、ASS 生成与 `07-chapters.txt` 导出。

纯粹标准库叶子模块：只依赖 stdlib + `pipeline.paths` / `pipeline.project`
（供 `check_script`、`render`、`assemble` 共用，严禁引入 numpy / PIL / torch）。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path

from . import paths, project
from .script_fields import find_single_line_fields, load_effective_voice_cfg, parse_voice_cpm_map

DEFAULT_MAX_CHAPTERS = 8
BAR_HEIGHT = 64.0
SIDE_PAD = 24.0
BADGE_TRACK_START = 252.0
BADGE_X = 122.0
BADGE_DIVIDER_X = 240.0
SLOT_GAP = 3.0
MIN_SLOT_WIDTH = 90.0
MIN_RENDER_SLOT_W = 80.0
MAX_BADGE_PX = 228.0
MAX_SUB_TITLE_PX = 960.0

# 方案 C 配色（ASS &HBBGGRR）
C_WHITE = "&HEEF4F7"
C_SUBTLE = "&HD8DEE4"
C_GOLD = "&H75D8FF"
C_DARK = "&H120E0B"
C_BAR_BG = "&H221C18"

_HEADING_END = re.compile(r"^##\s*章节结束(.*)$")
_HEADING_END_BAD = re.compile(r"^#{3,}\s*章节结束")
_HEADING_CHAP = re.compile(r"^##\s*章节(.*)$")
_HEADING_CHAP_BAD = re.compile(r"^#{3,}\s*章节")
_HEADING_SUB = re.compile(r"^###\s*子节(.*)$")
_HEADING_SUB_BAD = re.compile(r"^(?:##|#{4,})\s*子节")
_HEADING_TITLE_BODY = re.compile(r"^\s*[·:：]\s*(.+?)\s*$")
_HEADING_SEG = re.compile(r"^##\s*段落\s*(\S+)\s*$")
_HEADING_MUSIC = re.compile(r"^##\s*音乐段\s*([^\s·:：]+)")
_HEADING_SOUNDBITE = re.compile(r"^##\s*原声段\s*([^\s·:：]+)")
_ANY_CHAPTER_HINT = re.compile(r"^#{2,}\s*(?:章节结束|章节|子节)", re.M)
_BLOCK_BOUNDARY = re.compile(r"^(?:##\s+|#{2,}\s*(?:章节结束|章节|子节))")
_STATUS_BGM = re.compile(r"^状态[：:]\s*背景铺底", re.M)
_VO_LINE = re.compile(r"^配音[：:]\s*(.+)$", re.M)
_AVSYNC = re.compile(r"^源片原声[：:]\s*`.+?`\s*(\d+):(\d{2}(?:\.\d+)?)-(\d+):(\d{2}(?:\.\d+)?)", re.M)
_SOUNDBITE_RANGE = re.compile(r"^来源[：:]\s*`.+?`\s*(\d{1,3}):(\d{2}(?:\.\d+)?)-(\d{1,3}):(\d{2}(?:\.\d+)?)", re.M)
_TIME_RANGE = re.compile(r"`.+?`\s*.*?(\d+):(\d{2})-(?:(\d+):(\d{2})|结束)")
_BADGE_LINE = re.compile(r"^\s*进度条铭牌\s*[:：]\s*(.*?)\s*$")
_BADGE_HINT = re.compile(r"^\s*进度条铭牌\b")
_CORNER_TAG_LINE = re.compile(r"^[ \t]*角标[：:][ \t]*([^\r\n]*)$", re.M)
_LOWER_THIRD_LINE = re.compile(r"^[ \t]*头衔[：:][ \t]*([^\r\n]*)$", re.M)

# 纪实叠字 HUD 常量（方案 §4：Lower-third 默认 4.5s 按两行 10–18 字 3–4 字/秒阅读速度 + 淡入出留白，
# 超过段长时自动夹紧至段长）
LOWER_THIRD_DUR_S = 4.5
CORNER_FONT_SIZE = 22
CORNER_HEIGHT = 34.0
CORNER_MAX_PX = 680.0
LOWER_THIRD_NAME_SIZE = 32
LOWER_THIRD_ROLE_SIZE = 22
LOWER_THIRD_HEIGHT = 92.0
LOWER_THIRD_MAX_PX = 760.0
LOWER_THIRD_SUB_GAP = 24.0
LOWER_THIRD_X = 64.0

_ASS_NEWLINE = re.compile(r"[\r\n]+")


@dataclass(frozen=True)
class AnchorRef:
    """时间轴锚点：段落号 (`seg`, int)、前景音乐块 (`music`, label) 或正文收尾 (`vo_fg_end`, "")。"""

    kind: str
    key: int | str


@dataclass(frozen=True)
class SubChapterSpec:
    title: str
    anchor: AnchorRef


@dataclass(frozen=True)
class ChapterSpecItem:
    title: str
    anchor: AnchorRef
    subs: tuple[SubChapterSpec, ...] = ()


@dataclass(frozen=True)
class ChapterSpec:
    chapters: tuple[ChapterSpecItem, ...]
    end_anchor: AnchorRef | None = None
    weights_hint: tuple[float, ...] = ()


@dataclass(frozen=True)
class ResolvedSubChapter:
    title: str
    start: float
    end: float


@dataclass(frozen=True)
class ResolvedChapter:
    title: str
    start: float
    end: float
    subs: tuple[ResolvedSubChapter, ...] = ()


@dataclass(frozen=True)
class ResolvedChapters:
    chapters: tuple[ResolvedChapter, ...]
    badge: str | None
    bar_end: float
    total_duration: float
    explicit_end: bool = False


@dataclass(frozen=True)
class MusicHudSpan:
    """右上角「正在播放」歌名浮标的成片时间段。"""

    title: str
    start: float
    end: float


@dataclass(frozen=True)
class HudBox:
    """1920x1080 坐标系下的轴对齐矩形盒（用于防重叠几何计算与安全区断言）。"""

    x0: float
    y0: float
    x1: float
    y1: float


@dataclass(frozen=True)
class DocOverlaySpecItem:
    """单个段落或原声段声明的纪实叠字规格（解析期，尚未映射成片时间）。"""

    anchor: AnchorRef
    label: str
    corner: str | None = None
    lower_third: tuple[str, str] | None = None


@dataclass(frozen=True)
class ResolvedDocOverlay:
    """已映射到成片时间轴的纪实叠字事件。"""

    start: float
    end: float
    corner: str | None = None
    lower_third: tuple[str, str] | None = None


def ass_escape(text: str) -> str:
    """转义用户输入进 ASS 事件的语法字符，与 render._ass_escape 同口径。"""
    s = _ASS_NEWLINE.sub(" ", text).strip()
    return s.replace("\\", "＼").replace("{", "｛").replace("}", "｝")


def ass_time(t: float) -> str:
    """秒 → ASS 时间戳 `H:MM:SS.cc`，按厘秒取整杜绝 `:60.00`。"""
    total_cs = max(0, round(t * 100))
    h, rem = divmod(total_cs, 360000)
    m, cs = divmod(rem, 6000)
    return f"{h}:{m:02d}:{cs // 100:02d}.{cs % 100:02d}"


def _max_chapters() -> int:
    return int(paths.conf("hud.max_chapters", DEFAULT_MAX_CHAPTERS))


def _estimate_music_dur(body: str) -> float:
    if av := _AVSYNC.search(body):
        t0 = int(av.group(1)) * 60 + float(av.group(2))
        t1 = int(av.group(3)) * 60 + float(av.group(4))
        return max(1.0, t1 - t0)
    if tm := _TIME_RANGE.search(body):
        t0 = int(tm.group(1)) * 60 + int(tm.group(2))
        if tm.group(3) is None:
            return 40.0
        t1 = int(tm.group(3)) * 60 + int(tm.group(4))
        return max(1.0, t1 - t0)
    return 20.0


@dataclass
class _PendingMark:
    kind: str       # "chapter" | "sub" | "end"
    title: str | None


def _parse_heading_events(
    text: str,
    cpm: float | None = None,
    voice_cpms: dict[str, float] | None = None,
) -> tuple[list[tuple[str, object]], list[tuple[AnchorRef, float]]]:
    """扫描稿件内全部结构标题与实体时间轴节点（跳过 `状态: 背景铺底` 音乐块）。"""
    norm = text.replace("\r\n", "\n")
    lines = norm.split("\n")
    events: list[tuple[str, object]] = []
    entities: list[tuple[AnchorRef, float]] = []
    eff_cpm = float(cpm if cpm is not None else (paths.conf("script.cpm", 257) or 257))
    if voice_cpms is None:
        # 惰性加载音色专属 cpm：单音色稿件无 `音色:` 行时不额外读盘。
        voice_cpms = (
            parse_voice_cpm_map(load_effective_voice_cfg(paths.CONFIG))
            if re.search(r"^音色[：:]", norm, re.M)
            else {}
        )

    i = 0
    while i < len(lines):
        line = lines[i]
        if _HEADING_END_BAD.match(line):
            raise SystemExit(f"FAIL 章节结束层级错误，应为 `## 章节结束`：{line.strip()!r}")
        if _HEADING_CHAP_BAD.match(line):
            raise SystemExit(f"FAIL 章节标题层级错误，应为 `## 章节 · 标题`：{line.strip()!r}")
        if _HEADING_SUB_BAD.match(line):
            raise SystemExit(f"FAIL 子节标题层级错误，应为 `### 子节 · 标题`：{line.strip()!r}")

        if m_end := _HEADING_END.match(line):
            tail = m_end.group(1).strip()
            if tail and not tail.startswith("#"):
                raise SystemExit(f"FAIL `## 章节结束` 后面有多余文字：{line.strip()!r}")
            events.append(("mark", _PendingMark("end", None)))
            i += 1
            continue

        if m_ch := _HEADING_CHAP.match(line):
            m_title = _HEADING_TITLE_BODY.match(m_ch.group(1))
            if not m_title or not m_title.group(1).strip():
                raise SystemExit(f"FAIL `## 章节` 格式错误，应为 `## 章节 · 标题`：{line.strip()!r}")
            events.append(("mark", _PendingMark("chapter", m_title.group(1).strip())))
            i += 1
            continue

        if m_sub := _HEADING_SUB.match(line):
            m_title = _HEADING_TITLE_BODY.match(m_sub.group(1))
            if not m_title or not m_title.group(1).strip():
                raise SystemExit(f"FAIL `### 子节` 格式错误，应为 `### 子节 · 标题`：{line.strip()!r}")
            events.append(("mark", _PendingMark("sub", m_title.group(1).strip())))
            i += 1
            continue

        if m_seg := _HEADING_SEG.match(line):
            j = i + 1
            while j < len(lines) and not _BLOCK_BOUNDARY.match(lines[j]):
                j += 1
            body = "\n".join(lines[i + 1:j])
            try:
                seg_idx: int | str = int(m_seg.group(1))
            except ValueError:
                seg_idx = m_seg.group(1)
            vo = _VO_LINE.search(body)
            chars = len(re.sub(r"\s+", "", vo.group(1))) if vo else 0
            voi_vals = find_single_line_fields(body, "音色") if voice_cpms else []
            seg_cpm = voice_cpms.get(voi_vals[0], eff_cpm) if voi_vals else eff_cpm
            est_sec = max(2.0, chars / (seg_cpm / 60.0))
            ref = AnchorRef("seg", seg_idx)
            entities.append((ref, est_sec))
            events.append(("entity", (ref, est_sec)))
            i = j
            continue

        if m_mus := _HEADING_MUSIC.match(line):
            j = i + 1
            while j < len(lines) and not _BLOCK_BOUNDARY.match(lines[j]):
                j += 1
            body = "\n".join(lines[i + 1:j])
            if not _STATUS_BGM.search(body):
                ref = AnchorRef("music", m_mus.group(1))
                est_sec = _estimate_music_dur(body)
                entities.append((ref, est_sec))
                events.append(("entity", (ref, est_sec)))
            i = j
            continue

        if m_sb := _HEADING_SOUNDBITE.match(line):
            j = i + 1
            while j < len(lines) and not _BLOCK_BOUNDARY.match(lines[j]):
                j += 1
            body = "\n".join(lines[i + 1:j])
            ref = AnchorRef("soundbite", m_sb.group(1))
            if sr := _SOUNDBITE_RANGE.search(body):
                t0 = int(sr.group(1)) * 60 + float(sr.group(2))
                t1 = int(sr.group(3)) * 60 + float(sr.group(4))
                est_sec = max(1.0, t1 - t0)
            else:
                est_sec = 15.0
            entities.append((ref, est_sec))
            events.append(("entity", (ref, est_sec)))
            i = j
            continue

        i += 1

    return events, entities


def parse_script_chapters(
    script_path: Path,
    cpm: float | None = None,
    voice_cpms: dict[str, float] | None = None,
) -> ChapterSpec | None:
    """解析 `02-script.md` 的章节标记；未写任何章节标记返回 None。"""
    text = script_path.read_text(encoding="utf-8")
    if not _ANY_CHAPTER_HINT.search(text):
        return None

    events, entities = _parse_heading_events(text, cpm=cpm, voice_cpms=voice_cpms)
    if not entities:
        raise SystemExit("FAIL 稿件写了章节标记，但没有任何 `## 段落` 或前景 `## 音乐段`")

    # 把每个结构标记绑定到其后第一个实体节点
    pending: list[_PendingMark] = []
    anchored: list[tuple[_PendingMark, AnchorRef | None, int]] = []
    ent_idx = 0
    for kind, payload in events:
        if kind == "mark":
            pending.append(payload)  # type: ignore[arg-type]
        else:
            ref, _ = payload  # type: ignore[misc]
            for mk in pending:
                anchored.append((mk, ref, ent_idx))
            pending.clear()
            ent_idx += 1
    for mk in pending:
        anchored.append((mk, None, len(entities)))

    chapters_raw: list[dict] = []
    end_anchor: AnchorRef | None = None
    end_ent_idx: int | None = None
    seen_end = False

    for mk, ref, e_idx in anchored:
        if seen_end:
            raise SystemExit("FAIL `## 章节结束` 之后不能再出现 `## 章节` 或 `### 子节`")
        if mk.kind == "end":
            seen_end = True
            end_ent_idx = e_idx
            end_anchor = ref if ref is not None else AnchorRef("vo_fg_end", "")
            continue
        if ref is None:
            label = "子节" if mk.kind == "sub" else "章节"
            raise SystemExit(f"FAIL {label}「{mk.title}」后面没有任何段落或前景音乐段，无法定位起点")
        if mk.kind == "chapter":
            assert mk.title is not None
            if chapters_raw and chapters_raw[-1]["ent_idx"] == e_idx:
                raise SystemExit(
                    f"FAIL 章节「{chapters_raw[-1]['title']}」与「{mk.title}」起点重合"
                    "（两章之间没有口播段或前景音乐段）"
                )
            chapters_raw.append({"title": mk.title, "anchor": ref, "ent_idx": e_idx, "subs": []})
        else:
            assert mk.title is not None
            if not chapters_raw:
                raise SystemExit(f"FAIL `### 子节 · {mk.title}` 必须写在某个 `## 章节` 之后")
            subs = chapters_raw[-1]["subs"]
            if subs and subs[-1]["ent_idx"] == e_idx:
                raise SystemExit(
                    f"FAIL 章节「{chapters_raw[-1]['title']}」内的子节「{subs[-1]['title']}」"
                    f"与「{mk.title}」起点重合（中间没有口播段或前景音乐段）"
                )
            subs.append({"title": mk.title, "anchor": ref, "ent_idx": e_idx})

    if not chapters_raw:
        raise SystemExit("FAIL 写了 `## 章节结束`，但前面没有任何 `## 章节`")
    if len(chapters_raw) < 2:
        raise SystemExit("FAIL 至少需要 2 个 `## 章节` 才能组成进度条（当前仅 1 个）")
    max_ch = _max_chapters()
    if len(chapters_raw) > max_ch:
        raise SystemExit(
            f"FAIL 顶栏一级 `## 章节` 最多 {max_ch} 个（当前 {len(chapters_raw)} 个，"
            "格宽过窄会导致文字不可读）——请合并为大章并在章内用 `### 子节 · 标题` 标细分节点"
        )

    stop_idx = end_ent_idx if end_ent_idx is not None else len(entities)
    if stop_idx <= chapters_raw[-1]["ent_idx"]:
        raise SystemExit(
            f"FAIL `## 章节结束` 位于末章「{chapters_raw[-1]['title']}」之前或与之重合，导致末章零时长"
        )

    weights: list[float] = []
    chap_items: list[ChapterSpecItem] = []
    durs: list[float] = []
    for idx, ch in enumerate(chapters_raw):
        lo = ch["ent_idx"]
        hi = chapters_raw[idx + 1]["ent_idx"] if idx + 1 < len(chapters_raw) else stop_idx
        durs.append(sum(dur for _, dur in entities[lo:hi]))
        chap_items.append(ChapterSpecItem(
            title=ch["title"],
            anchor=ch["anchor"],
            subs=tuple(SubChapterSpec(s["title"], s["anchor"]) for s in ch["subs"]),
        ))
    total_est = sum(durs) or 1.0
    weights = [d / total_est for d in durs]
    return ChapterSpec(tuple(chap_items), end_anchor=end_anchor, weights_hint=tuple(weights))


def verify_hud_fonts() -> Path:
    """校验 `hud.fonts_dir` 及其下必需字体文件均存在且非空，返回目录真实路径。"""
    fonts_cfg = str(paths.conf("hud.fonts_dir", "data/fonts"))
    required = list(paths.conf("hud.required_files", ["Songti.ttc", "SourceHanSansSC-Bold.otf"]))
    fonts_dir = Path(fonts_cfg) if Path(fonts_cfg).is_absolute() else (paths.ROOT / fonts_cfg)
    if not fonts_dir.is_dir():
        raise SystemExit(f"FAIL 启用章节顶栏需要字体目录 {fonts_cfg}（缺少 {', '.join(required)}）")
    missing = [
        name for name in required
        if not ((fonts_dir / name).is_file() and (fonts_dir / name).stat().st_size > 0)
    ]
    if missing:
        raise SystemExit(f"FAIL 启用章节顶栏需要字体目录 {fonts_cfg}（缺少 {', '.join(missing)}）")
    return fonts_dir.resolve()


def resolve_badge(episode: Path) -> str | None:
    """解析顶栏左侧铭牌：`01-topic.md` 的 `进度条铭牌:` 优先，否则按企划卷序自动推断。"""
    badge: str | None = None
    topic = episode / "01-topic.md"
    matched_topic = False
    if topic.is_file():
        for raw_line in topic.read_text(encoding="utf-8").splitlines():
            m = _BADGE_LINE.match(raw_line)
            if m:
                val = re.sub(r"\s+#.*$", "", m.group(1)).strip()
                if not val:
                    raise SystemExit(
                        "FAIL `进度条铭牌` 不能为空（不需要铭牌可删去该行，或写 `进度条铭牌: 无`）"
                    )
                if val in ("无", "关"):
                    return None
                badge = val if (val.startswith("[") and val.endswith("]")) else f"[ {val} ]"
                matched_topic = True
                break
            if _BADGE_HINT.match(raw_line):
                raise SystemExit("FAIL `进度条铭牌` 缺少冒号与内容，应为 `进度条铭牌: VOL.02` 或 `进度条铭牌: 无`")

    if not matched_topic:
        parent = episode.parent
        if project.classify_dir(episode) == "volume" or (parent / project.PROJECT_FILE).is_file():
            seq = project.volume_seq(parent, episode.name)
            if seq is not None:
                badge = f"[ VOL.{seq:02d} ]"

    if badge is not None:
        px = estimate_text_px(badge, 28, fsp=1.2, bold=True)
        if px > MAX_BADGE_PX:
            raise SystemExit(
                f"FAIL 进度条铭牌「{badge}」过宽（约 {px:.0f}px > 上限 {MAX_BADGE_PX:.0f}px），会侵入章节轨"
            )
    return badge


def estimate_text_px(text: str, font_size: int, fsp: float = 0.5, *, bold: bool = False) -> float:
    """按 `subtitle_metrics.py` 实测字符比例估算单行像素宽（纯标准库）。"""
    if not text:
        return 0.0
    w = 0.0
    for ch in text:
        code = ord(ch)
        if ch == " ":
            w += 0.33
        elif code > 0x2E80:
            w += 1.0
        elif "A" <= ch <= "Z":
            w += 0.75
        elif "0" <= ch <= "9":
            w += 0.66
        elif "a" <= ch <= "z":
            w += 0.58
        else:
            w += 0.55
    scale = 1.08 if bold else 1.0
    return w * font_size * scale + max(0, len(text) - 1) * fsp


def slot_font_size(slot_w: float, title: str | None = None, *, safety_px: float = 16.0) -> int:
    """顶栏单格字号（兼顾桌面与手机可读性；提供 title 时按槽宽自适应降档防越界，下限钉死 22px）。"""
    tiers = ((31, 260.0), (28, 195.0), (25, 145.0), (22, 0.0))
    if title is None:
        for fs, min_w in tiers:
            if slot_w >= min_w:
                return fs
        return 22
    fsp = 0.5 if slot_w < 140.0 else 1.2
    for fs, min_w in tiers:
        if fs == 22 or (
            slot_w >= min_w
            and estimate_text_px(title, fs, fsp=fsp, bold=True) + safety_px <= slot_w
        ):
            return fs
    return 22


def validate_sub_titles(chapters: tuple[ChapterSpecItem, ...] | tuple[ResolvedChapter, ...]) -> list[str]:
    """检查子节左上角悬浮标签在 30px 粗体下是否过长。"""
    violations: list[str] = []
    for ch in chapters:
        for sub in ch.subs:
            px = estimate_text_px(sub.title, 30, fsp=1.0, bold=True)
            if px > MAX_SUB_TITLE_PX:
                violations.append(
                    f"子节「{sub.title}」在 30px 粗体下约宽 {px:.0f}px > 上限 {MAX_SUB_TITLE_PX:.0f}px，可能超出画面"
                )
    return violations


def validate_slot_widths(
    titles: list[str],
    weights: list[float],
    *,
    has_badge: bool,
    width: int = 1920,
    safety_px: float = 16.0,
) -> list[str]:
    """核对方案 C 顶栏各格宽是否容得下章名。返回违例列表（空 = 通过）。"""
    x_start = BADGE_TRACK_START if has_badge else SIDE_PAD
    x_end = width - SIDE_PAD
    avail = (x_end - x_start) - SLOT_GAP * max(0, len(titles) - 1)
    violations: list[str] = []
    for idx, (title, weight) in enumerate(zip(titles, weights), 1):
        sw = avail * weight
        fs = slot_font_size(sw, title, safety_px=safety_px)
        fsp = 0.5 if sw < 140.0 else 1.2
        need = estimate_text_px(title, fs, fsp=fsp, bold=True) + safety_px
        if sw < MIN_SLOT_WIDTH or need > sw:
            violations.append(
                f"第 {idx} 章「{title}」约需 {need:.0f}px（字号 {fs}px），"
                f"但按篇幅只分到 {sw:.0f}px 槽宽——请精简章名或并入大章的 `### 子节`"
            )
    return violations


def check_script_chapters(
    script_path: Path,
    cpm: float | None = None,
    voice_cpms: dict[str, float] | None = None,
) -> tuple[bool, str] | None:
    """供 `check_script` 调用的章节顶栏检查；未声明章节返回 None。"""
    try:
        spec = parse_script_chapters(script_path, cpm=cpm, voice_cpms=voice_cpms)
    except SystemExit as exc:
        return (False, str(exc).removeprefix("FAIL ").strip())
    if spec is None:
        return None
    try:
        badge = resolve_badge(script_path.parent)
    except SystemExit as exc:
        return (False, str(exc).removeprefix("FAIL ").strip())

    titles = [c.title for c in spec.chapters]
    errs = validate_slot_widths(
        titles, list(spec.weights_hint), has_badge=badge is not None, safety_px=22.0,
    )
    errs.extend(validate_sub_titles(spec.chapters))
    if errs:
        return (False, "；".join(errs[:2]))
    n_subs = sum(len(c.subs) for c in spec.chapters)
    detail = f"{len(spec.chapters)} 章" + (f"（含 {n_subs} 个子节）" if n_subs else "")
    if badge:
        detail += f"，铭牌 {badge}"
    return (True, detail)


def _anchor_time(
    ref: AnchorRef,
    seg_starts: dict[int, float],
    music_starts: dict[str, float],
    vo_fg_end: float,
) -> float:
    if ref.kind == "seg":
        try:
            idx = int(ref.key)
        except (TypeError, ValueError):
            raise SystemExit(f"FAIL 章节锚定的段落号 {ref.key!r} 不是整数") from None
        if idx not in seg_starts:
            raise SystemExit(f"FAIL 章节锚定的段落 {idx} 不在成片时间轴内")
        return seg_starts[idx]
    if ref.kind in ("music", "soundbite"):
        lbl = str(ref.key)
        if lbl not in music_starts:
            kind_name = "原声段" if ref.kind == "soundbite" else "音乐段"
            raise SystemExit(f"FAIL 章节锚定的{kind_name} {lbl} 不在成片时间轴内")
        return music_starts[lbl]
    if ref.kind == "vo_fg_end":
        return vo_fg_end
    raise SystemExit(f"FAIL 未知章节锚点类型：{ref.kind}")


def resolve_chapters(
    episode: Path,
    spec: ChapterSpec,
    seg_span: dict[int, tuple[float, float]],
    music_plan: dict | None,
    total_duration: float,
    *,
    check_widths: bool = True,
) -> ResolvedChapters:
    """将章节结构映射到真实成片时间轴（秒）。"""
    seg_starts = {idx: span[0] for idx, span in seg_span.items()}
    music_starts = {
        b["label"]: float(b["start"])
        for b in (music_plan or {}).get("blocks", [])
    }
    vo_fg_end = max(
        [*(span[1] for span in seg_span.values()),
         *(float(b["start"]) + float(b["dur"]) for b in (music_plan or {}).get("blocks", []))],
        default=total_duration,
    )

    if spec.end_anchor is not None:
        bar_end = _anchor_time(spec.end_anchor, seg_starts, music_starts, vo_fg_end)
        explicit_end = True
    else:
        bar_end = vo_fg_end
        explicit_end = bar_end < total_duration - 0.5

    if bar_end > total_duration + 1e-3:
        raise SystemExit(f"FAIL 章节顶栏终点 {bar_end:.2f}s 超过成片总长 {total_duration:.2f}s")

    ch_starts = [
        _anchor_time(ch.anchor, seg_starts, music_starts, vo_fg_end)
        for ch in spec.chapters
    ]
    resolved_list: list[ResolvedChapter] = []
    for i, ch in enumerate(spec.chapters):
        st = ch_starts[i]
        ed = ch_starts[i + 1] if i + 1 < len(spec.chapters) else bar_end
        if ed <= st + 1e-3:
            raise SystemExit(f"FAIL 章节「{ch.title}」成片时长非正（{st:.2f}–{ed:.2f}s）")
        sub_starts = [
            _anchor_time(sub.anchor, seg_starts, music_starts, vo_fg_end)
            for sub in ch.subs
        ]
        res_subs: list[ResolvedSubChapter] = []
        for j, sub in enumerate(ch.subs):
            sst = sub_starts[j]
            sed = sub_starts[j + 1] if j + 1 < len(ch.subs) else ed
            if sst < st - 1e-3 or sed > ed + 1e-3 or sed <= sst + 1e-3:
                raise SystemExit(
                    f"FAIL 子节「{sub.title}」时间区间 [{sst:.2f}, {sed:.2f}] "
                    f"未落在所属章节「{ch.title}」[{st:.2f}, {ed:.2f}] 内"
                )
            res_subs.append(ResolvedSubChapter(sub.title, sst, sed))
        resolved_list.append(ResolvedChapter(ch.title, st, ed, tuple(res_subs)))

    badge = resolve_badge(episode)
    span_total = bar_end - ch_starts[0]
    weights = [(c.end - c.start) / span_total for c in resolved_list]
    if check_widths:
        errs = validate_slot_widths(
            [c.title for c in resolved_list], weights, has_badge=badge is not None, safety_px=16.0,
        )
        errs.extend(validate_sub_titles(tuple(resolved_list)))
        if errs:
            raise SystemExit("FAIL 章节顶栏渲染越界：\n  " + "\n  ".join(errs))

    return ResolvedChapters(
        chapters=tuple(resolved_list),
        badge=badge,
        bar_end=bar_end,
        total_duration=total_duration,
        explicit_end=explicit_end,
    )


def _rect_evt(
    layer: int, t0: float, t1: float,
    x0: float, y0: float, x1: float, y1: float,
    color: str, alpha: str = "00", blur: float = 0.0, extra_tags: str = "",
) -> str:
    b = f"\\blur{blur:.1f}" if blur > 0 else ""
    coords = f"m {x0:.1f} {y0:.1f} l {x1:.1f} {y0:.1f} l {x1:.1f} {y1:.1f} l {x0:.1f} {y1:.1f}"
    return (
        f"Dialogue: {layer},{ass_time(t0)},{ass_time(t1)},HUD_DRAW,,0,0,0,,"
        f"{{\\an7\\pos(0,0)\\bord0\\shad0{b}\\1c{color}\\1a&H{alpha}&{extra_tags}\\p1}}{coords}{{\\p0}}"
    )


def _text_evt(
    layer: int, style: str, t0: float, t1: float,
    x: float, y: float, text: str, *,
    size: int, color: str = C_WHITE, alpha: str = "00",
    fsp: float = 1.0, an: int = 7, bord: float = 0.8, shad: float = 0.8,
    bold: int | None = None, extra_tags: str = "",
) -> str:
    b_tag = f"\\b{bold}" if bold is not None else ""
    return (
        f"Dialogue: {layer},{ass_time(t0)},{ass_time(t1)},{style},,0,0,0,,"
        f"{{\\an{an}\\pos({x:.1f},{y:.1f})\\fs{size}\\fsp{fsp:.1f}{b_tag}"
        f"\\1c{color}\\1a&H{alpha}&\\3c{C_DARK}\\3a&H58&"
        f"\\4c{C_DARK}\\4a&H70&\\bord{bord:.1f}\\shad{shad:.1f}{extra_tags}}}{ass_escape(text)}"
    )


def _glow_text_evts(
    layer: int, style: str, t0: float, t1: float,
    x: float, y: float, text: str, *,
    size: int, fsp: float = 1.0, fade_tags: str = "",
) -> list[str]:
    escaped = ass_escape(text)
    halo = (
        f"Dialogue: {layer},{ass_time(t0)},{ass_time(t1)},{style},,0,0,0,,"
        f"{{\\an7\\pos({x:.1f},{y:.1f})\\fs{size}\\fsp{fsp:.1f}"
        f"\\1c{C_DARK}\\1a&H70&\\3c{C_DARK}\\3a&H70&"
        f"\\bord4.6\\shad0\\blur4.5{fade_tags}}}{escaped}"
    )
    fg = _text_evt(
        layer + 1, style, t0, t1, x, y, text,
        size=size, color=C_WHITE, alpha="20", fsp=fsp, bord=1.1, shad=1.2, extra_tags=fade_tags,
    )
    return [halo, fg]


def _fit_title_to_slot(
    title: str, sw: float, fs: int, fsp: float, *, bold: bool = True,
) -> str:
    """合集大幅裁切使单格变窄时自动截断并加省略号，正常过检稿件原样返回。"""
    if estimate_text_px(title, fs, fsp=fsp, bold=bold) + 12.0 <= sw:
        return title
    budget = max(12.0, sw - 12.0)
    out = title
    while len(out) > 1 and estimate_text_px(out + "…", fs, fsp=fsp, bold=bold) > budget:
        out = out[:-1]
    return (out + "…") if out != title else title


def build_hud_ass(resolved: ResolvedChapters, width: int = 1920) -> tuple[str, list[str]]:
    """生成方案 C 纪实窄顶栏的 ASS 样式定义与事件列表。"""
    sans_font = str(paths.conf("hud.sans_font", "Source Han Sans SC"))
    serif_font = str(paths.conf("hud.serif_font", "Songti SC"))
    styles = (
        f"Style: HUD_SANS,{sans_font},28,&H00EEF4F7,&H60120E0B,&H80120E0B,-1,0,0,0,100,100,0,0,1,0.9,0.9,5,0,0,0,1\n"
        f"Style: HUD_SERIF,{serif_font},29,&H00EEF4F7,&H55120E0B,&H85120E0B,-1,0,0,0,100,100,0,0,1,0.9,0.9,5,0,0,0,1\n"
        f"Style: HUD_DRAW,{sans_font},20,&H00EEF4F7,&H00120E0B,&H00120E0B,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n"
    )

    chaps = resolved.chapters
    if not chaps:
        return styles, []
    bar_start = chaps[0].start
    bar_end = resolved.bar_end
    fade_in_ms = 400 if bar_start > 0.05 else 0
    fade_out_ms = 800 if resolved.explicit_end and bar_end < resolved.total_duration - 0.1 else 0
    base_fad = f"\\fad({fade_in_ms},{fade_out_ms})" if (fade_in_ms or fade_out_ms) else ""

    events: list[str] = [
        _rect_evt(10, bar_start, bar_end, 0, 0, width, BAR_HEIGHT, C_BAR_BG, alpha="42", extra_tags=base_fad),
        _rect_evt(11, bar_start, bar_end, 0, BAR_HEIGHT - 1.0, width, BAR_HEIGHT, C_WHITE, alpha="D0", extra_tags=base_fad),
    ]
    if resolved.badge:
        events.append(_text_evt(
            13, "HUD_SANS", bar_start, bar_end, BADGE_X, 32, resolved.badge,
            size=28, color=C_GOLD, alpha="08", fsp=1.2, an=5, bord=1.0, shad=0.8, extra_tags=base_fad,
        ))
        events.append(_rect_evt(
            12, bar_start, bar_end, BADGE_DIVIDER_X, 12, BADGE_DIVIDER_X + 2.0, BAR_HEIGHT - 12,
            C_WHITE, alpha="B8", extra_tags=base_fad,
        ))

    x_start = BADGE_TRACK_START if resolved.badge else SIDE_PAD
    x_end = width - SIDE_PAD
    n = len(chaps)
    avail = (x_end - x_start) - SLOT_GAP * (n - 1)
    span_total = max(1e-3, bar_end - bar_start)

    raw_widths = [avail * (max(1e-3, ch.end - ch.start) / span_total) for ch in chaps]
    if n > 1 and avail >= n * MIN_RENDER_SLOT_W and any(w < MIN_RENDER_SLOT_W for w in raw_widths):
        adj = [max(w, MIN_RENDER_SLOT_W) for w in raw_widths]
        overflow = sum(adj) - avail
        slack = sum(max(0.0, w - MIN_RENDER_SLOT_W) for w in adj)
        if overflow > 0.0 and slack > 1e-6:
            raw_widths = [
                MIN_RENDER_SLOT_W if w <= MIN_RENDER_SLOT_W
                else w - overflow * ((w - MIN_RENDER_SLOT_W) / slack)
                for w in adj
            ]

    slots: list[tuple[float, float]] = []
    cx = x_start
    for sw in raw_widths:
        slots.append((cx, cx + sw))
        cx += sw + SLOT_GAP

    for idx in range(n - 1):
        _, sx1 = slots[idx]
        events.append(_rect_evt(
            12, bar_start, bar_end, sx1 + 1.0, 15, sx1 + 2.5, BAR_HEIGHT - 15,
            C_WHITE, alpha="C6", extra_tags=base_fad,
        ))

    prog_h = 5.0
    clip_y0 = round(BAR_HEIGHT - prog_h - 1.0)
    clip_y1 = round(BAR_HEIGHT + 1.0)

    for cur_idx, cur_ch in enumerate(chaps):
        t0, t1 = cur_ch.start, cur_ch.end
        is_first = cur_idx == 0 and fade_in_ms > 0
        is_last = cur_idx == n - 1 and fade_out_ms > 0
        win_fad = f"\\fad({fade_in_ms if is_first else 0},{fade_out_ms if is_last else 0})" if (is_first or is_last) else ""

        for j, ch in enumerate(chaps):
            sx0, sx1 = slots[j]
            sw = sx1 - sx0
            mid = (sx0 + sx1) / 2.0
            fsp = 0.5 if sw < 140.0 else 1.2
            fs = slot_font_size(sw, ch.title, safety_px=16.0)

            if j == cur_idx:
                active_title = _fit_title_to_slot(ch.title, sw, fs, fsp, bold=True)
                events.append(_rect_evt(11, t0, t1, sx0, 1, sx1, BAR_HEIGHT - 1, C_WHITE, alpha="E8", extra_tags=win_fad))
                events.append(_text_evt(
                    14, "HUD_SERIF", t0, t1, mid, 30, active_title,
                    size=fs, color=C_WHITE, alpha="00", fsp=fsp, an=5, bord=1.0, shad=0.9, bold=900, extra_tags=win_fad,
                ))
                if not ch.subs:
                    events.append(_rect_evt(12, t0, t1, sx0, BAR_HEIGHT - prog_h, sx1, BAR_HEIGHT, C_WHITE, alpha="CA", extra_tags=win_fad))
                    dur_ms = max(1, round((t1 - t0) * 1000))
                    ix0, ix1 = round(sx0), round(sx1)
                    clip_anim = f"\\clip({ix0},{clip_y0},{ix0},{clip_y1})\\t(0,{dur_ms},\\clip({ix0},{clip_y0},{ix1},{clip_y1}))"
                    events.append(_rect_evt(13, t0, t1, sx0, BAR_HEIGHT - prog_h, sx1, BAR_HEIGHT, C_GOLD, alpha="00", extra_tags=clip_anim + win_fad))
                else:
                    sub_gap = 3.0
                    m_subs = len(ch.subs)
                    sub_avail = max(10.0, (sw - 16.0) - sub_gap * (m_subs - 1))
                    ch_dur = max(1e-3, ch.end - ch.start)
                    sub_boxes: list[tuple[float, float]] = []
                    tx = sx0 + 8.0
                    for sub in ch.subs:
                        sub_w = sub_avail * ((sub.end - sub.start) / ch_dur)
                        sub_boxes.append((tx, tx + sub_w))
                        tx += sub_w + sub_gap

                    for s_idx, sub in enumerate(ch.subs):
                        st0, st1 = sub.start, sub.end
                        s_fad_out = fade_out_ms if (is_last and s_idx == m_subs - 1) else 0
                        s_fad_in = fade_in_ms if (is_first and s_idx == 0) else 0
                        sfad = f"\\fad({s_fad_in},{s_fad_out})" if (s_fad_in or s_fad_out) else ""
                        for k_idx, (bx0, bx1) in enumerate(sub_boxes):
                            if k_idx < s_idx:
                                events.append(_rect_evt(13, st0, st1, bx0, BAR_HEIGHT - prog_h, bx1, BAR_HEIGHT, C_WHITE, alpha="55", extra_tags=sfad))
                            elif k_idx == s_idx:
                                events.append(_rect_evt(13, st0, st1, bx0, BAR_HEIGHT - prog_h, bx1, BAR_HEIGHT, C_WHITE, alpha="B8", extra_tags=sfad))
                                sdur_ms = max(1, round((st1 - st0) * 1000))
                                ibx0, ibx1 = round(bx0), round(bx1)
                                sclip = f"\\clip({ibx0},{clip_y0},{ibx0},{clip_y1})\\t(0,{sdur_ms},\\clip({ibx0},{clip_y0},{ibx1},{clip_y1}))"
                                events.append(_rect_evt(14, st0, st1, bx0, BAR_HEIGHT - prog_h, bx1, BAR_HEIGHT, C_GOLD, alpha="00", extra_tags=sclip + sfad))
                            else:
                                events.append(_rect_evt(13, st0, st1, bx0, BAR_HEIGHT - prog_h, bx1, BAR_HEIGHT, C_WHITE, alpha="C2", extra_tags=sfad))

                        sub_fade = f"\\fad({s_fad_in or 200},{s_fad_out or 200})"
                        events.extend(_glow_text_evts(
                            14, "HUD_SANS", st0, st1, 32.0, BAR_HEIGHT + 18.0, sub.title,
                            size=30, fsp=1.0, fade_tags=sub_fade,
                        ))
            elif j < cur_idx:
                dim_fs = max(20, fs - 3)
                dim_title = _fit_title_to_slot(ch.title, sw, dim_fs, 0.5, bold=False)
                events.append(_rect_evt(12, t0, t1, sx0, BAR_HEIGHT - 2.5, sx1, BAR_HEIGHT, C_WHITE, alpha="88", extra_tags=win_fad))
                events.append(_text_evt(
                    14, "HUD_SANS", t0, t1, mid, 30, dim_title,
                    size=dim_fs, color=C_SUBTLE, alpha="48", fsp=0.5, an=5, bord=0.8, shad=0.7, bold=0, extra_tags=win_fad,
                ))
            else:
                dim_fs = max(20, fs - 3)
                dim_title = _fit_title_to_slot(ch.title, sw, dim_fs, 0.5, bold=False)
                events.append(_text_evt(
                    14, "HUD_SANS", t0, t1, mid, 30, dim_title,
                    size=dim_fs, color=C_SUBTLE, alpha="7C", fsp=0.5, an=5, bord=0.8, shad=0.7, bold=0, extra_tags=win_fad,
                ))

    return styles, events


def hud_strip_height(video_height: int, *, min_height: float = 128.0) -> int:
    """计算需留存的顶部净画面条带像素高度（1080p 默认 128px，按 16 像素对齐）。"""
    base_px = max(128.0, float(min_height))
    return max(16, min(video_height, ((math.ceil(video_height * base_px / 1080) + 15) // 16) * 16))


def doc_corner_strip_height(
    overlays: tuple[ResolvedDocOverlay, ...] | list[ResolvedDocOverlay],
    video_height: int = 1080,
    *,
    has_top_bar: bool = False,
    has_music_hud: bool = False,
    has_sub_chapters: bool = False,
) -> int:
    """按该卷实际 `角标:` 最大底边 y1 计算净顶条像素高度（普通卷 128px，三顶栏共存角标 176px）。"""
    max_y1 = 128.0
    for ov in overlays:
        if not ov.corner:
            continue
        cbox, _ = compute_corner_box(
            ov.corner,
            has_top_bar=has_top_bar,
            has_music_hud=has_music_hud,
            has_sub_chapters=has_sub_chapters,
        )
        if cbox.y1 > max_y1:
            max_y1 = cbox.y1
    return hud_strip_height(video_height, min_height=max_y1)


def _clean_music_hud_title(raw: str) -> str:
    return re.sub(r"\s+", " ", raw.replace("\xa0", " ")).strip()


def _resolve_avsync_music_title(block: dict) -> str | None:
    """音画同源块仅在显式声明 `曲名: <歌名>` 时展示浮标，不从原声字幕开关或标题后缀猜测。"""
    disp = str(block.get("music_display") or "").strip()
    if not disp or disp in ("无", "关"):
        return None
    return _clean_music_hud_title(disp)


def _normalize_music_spans(raw_spans: list[tuple[float, float, str]]) -> tuple[MusicHudSpan, ...]:
    items = sorted(
        ((max(0.0, st), ed, _clean_music_hud_title(title)) for st, ed, title in raw_spans if ed > st + 0.05),
        key=lambda x: (x[0], x[1]),
    )
    out: list[list] = []
    for st, ed, title in items:
        if not title:
            continue
        if out:
            prev_st, prev_ed, prev_title = out[-1]
            if title == prev_title and st - prev_ed <= 0.15:
                out[-1][1] = max(prev_ed, ed)
                continue
            if st < prev_ed:
                out[-1][1] = st
        out.append([st, ed, title])
    return tuple(MusicHudSpan(t, st, ed) for st, ed, t in out if ed - st >= 0.2)


def _subtract_slots(
    raw_spans: list[tuple[float, float, str]],
    mute_slots: list[tuple[float, float]],
) -> list[tuple[float, float, str]]:
    """从音乐区间中扣掉原声段静音让路槽位，使右上角歌名浮标在同期声期间隐去、槽后恢复。"""
    if not mute_slots:
        return raw_spans
    slots = sorted((a, b) for a, b in mute_slots if b > a + 1e-6)
    out: list[tuple[float, float, str]] = []
    for st, ed, title in raw_spans:
        cur = st
        for a, b in slots:
            if b <= cur:
                continue
            if a >= ed:
                break
            if a > cur + 1e-6:
                out.append((cur, min(a, ed), title))
            cur = max(cur, b)
        if ed > cur + 1e-6:
            out.append((cur, ed, title))
    return out


def collect_music_hud_spans(
    music_plan: dict | None,
    bgm_plan: list[tuple[dict, float, float]] | None,
    total_duration: float,
) -> tuple[MusicHudSpan, ...]:
    """从试听时间轴或普通期 BGM 计划收集全片所有音乐播放区间的展示歌名。"""
    raw: list[tuple[float, float, str]] = []
    has_music_blocks = bool(music_plan is not None and music_plan.get("has_music_blocks", True))
    if music_plan is not None and has_music_blocks:
        for tr in music_plan.get("tracks") or []:
            track_name = str(tr.get("name") or "")
            for ev in tr.get("events") or []:
                disp = str(ev.get("music_display") or "").strip()
                if disp in ("无", "关"):
                    continue
                title = disp or track_name
                at = float(ev.get("at") or 0.0)
                t0 = float(ev.get("t0") or 0.0)
                t1 = float(ev.get("t1") if ev.get("t1") is not None else total_duration)
                dur = max(0.0, t1 - t0)
                if dur > 0.05:
                    raw.append((at, min(total_duration, at + dur), title))
        for blk in music_plan.get("blocks") or []:
            if not blk.get("avsync"):
                continue
            title = _resolve_avsync_music_title(blk)
            if title:
                st = float(blk.get("start") or 0.0)
                dur = float(blk.get("dur") or 0.0)
                raw.append((st, min(total_duration, st + dur), title))
    elif bgm_plan:
        n = len(bgm_plan)
        for i, (rec, start_s, offset_s) in enumerate(bgm_plan):
            title = str(rec.get("title") or rec.get("name") or "")
            eff_dur = max(0.0, float(rec.get("dur") or 0.0) - float(offset_s or 0.0))
            if i == n - 1:
                end_s = total_duration
            else:
                nxt_start = float(bgm_plan[i + 1][1])
                end_s = nxt_start if nxt_start <= start_s + eff_dur else start_s + eff_dur
            if end_s > start_s + 0.05:
                raw.append((start_s, min(total_duration, end_s), title))
        if music_plan is not None:
            sb_slots = [
                (float(b["start"]), float(b["start"]) + float(b["dur"]))
                for b in (music_plan.get("blocks") or [])
                if b.get("kind") == "soundbite"
            ]
            raw = _subtract_slots(raw, sb_slots)
    return _normalize_music_spans(raw)


def project_music_spans_to_kept(
    spans: tuple[MusicHudSpan, ...],
    kept: list[tuple[float, float]],
    *,
    seam: float = 0.5,
    tail_fade: float = 0.0,
) -> tuple[MusicHudSpan, ...]:
    """将卷成片的音乐播放区间映射到合集保留窗口输出时间轴。"""
    if not spans or not kept:
        return ()
    n_win = len(kept)
    raw: list[tuple[float, float, str]] = []
    for sp in spans:
        acc = 0.0
        for idx, (a, c) in enumerate(kept):
            rf = seam if idx + 1 < n_win else tail_fade
            eff_hi = max(a, c - rf)
            ov_st = max(sp.start, a)
            ov_ed = min(sp.end, eff_hi)
            if ov_ed - ov_st >= 0.2:
                raw.append((acc + (ov_st - a), acc + (ov_ed - a), sp.title))
            acc += c - a
    return _normalize_music_spans(raw)


def _estimate_music_text_px(
    text: str, font_size: int, fsp: float = 0.5, *, fallback: bool = False,
) -> float:
    """按 libass 实测像素宽估算右上角歌名浮标宽（主力字体紧凑匹配，回退字体加宽余量）。"""
    if not text:
        return 0.0
    w = 0.0
    for ch in text:
        code = ord(ch)
        if ch == " ":
            w += 0.21
        elif ch in "—…":
            w += 0.70
        elif ch in "·“”‘’–":
            w += 0.40
        elif code > 0x2E80:
            w += 0.66 if ch in "（）：「」『』～" else 0.70
        elif ch in "WM":
            w += 0.65
        elif "A" <= ch <= "Z":
            w += 0.46
        elif "0" <= ch <= "9":
            w += 0.40
        elif ch in "wm":
            w += 0.50
        elif "a" <= ch <= "z":
            w += 0.34
        else:
            w += 0.36
    scale = 1.32 if fallback else 1.0
    return w * font_size * scale + max(0, len(text) - 1) * fsp


def build_music_hud_ass(
    spans: tuple[MusicHudSpan, ...],
    width: int = 1920,
    *,
    has_top_bar: bool = False,
    font_name: str | None = None,
) -> tuple[str, list[str]]:
    """生成右上角「正在播放」歌名浮标的 ASS 样式与事件列表（显眼但不抢戏）。"""
    sans_font = font_name or str(paths.conf("hud.sans_font", "Source Han Sans SC"))
    fallback = bool(font_name and "Source Han Sans" not in font_name)
    styles = (
        f"Style: HUD_MUSIC,{sans_font},28,&H00EEF4F7,&H60120E0B,&H80120E0B,0,0,0,0,100,100,0,0,1,0.5,1.0,4,0,0,0,1\n"
        f"Style: HUD_DRAW,{sans_font},20,&H00EEF4F7,&H00120E0B,&H00120E0B,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n"
    )
    if not spans:
        return styles, []

    x_right = float(width) - (SIDE_PAD if has_top_bar else 36.0)
    y0 = BAR_HEIGHT + 12.0 if has_top_bar else 30.0
    pill_h = 44.0
    y1 = y0 + pill_h
    mid_y = (y0 + y1) / 2.0
    pad_l = 16.0
    note_gap = 34.0
    pad_r = 18.0
    max_pill_w = min(760.0, float(width) * 0.40)
    max_text_w = max(80.0, max_pill_w - pad_l - note_gap - pad_r)

    events: list[str] = []
    for sp in spans:
        dur_ms = max(1, round((sp.end - sp.start) * 1000))
        fad_ms = min(350, max(60, dur_ms // 4))
        fad_tag = f"\\fad({fad_ms},{fad_ms})"
        display_title = sp.title
        while (
            len(display_title) > 1
            and _estimate_music_text_px(display_title + "…", 28, 0.6, fallback=fallback) > max_text_w
        ):
            display_title = display_title[:-1]
        if display_title != sp.title:
            display_title += "…"
        text_w = _estimate_music_text_px(display_title, 28, 0.6, fallback=fallback)
        pill_w = min(max_pill_w, pad_l + note_gap + text_w + pad_r)
        x0 = x_right - pill_w

        # 磨砂深色底卡 + 左侧细金线点缀（与方案 C 顶栏同一色板）
        events.append(_rect_evt(
            11, sp.start, sp.end, x0, y0, x_right, y1,
            C_BAR_BG, alpha="4E", extra_tags=fad_tag,
        ))
        events.append(_rect_evt(
            12, sp.start, sp.end, x0, y0, x0 + 4.0, y1,
            C_GOLD, alpha="10", extra_tags=fad_tag,
        ))
        events.append(_text_evt(
            13, "HUD_MUSIC", sp.start, sp.end, x0 + pad_l + 6.0, mid_y + 1.0, "♪",
            size=25, color=C_GOLD, alpha="0E", fsp=0.0, an=5, bord=0.0, shad=0.6,
            bold=0, extra_tags=fad_tag,
        ))
        events.append(_text_evt(
            14, "HUD_MUSIC", sp.start, sp.end, x_right - pad_r, mid_y, display_title,
            size=28, color=C_WHITE, alpha="0C", fsp=0.6, an=6, bord=0.5, shad=1.0,
            bold=0, extra_tags=fad_tag,
        ))
    return styles, events


def boxes_intersect(a: HudBox, b: HudBox, *, eps: float = 1e-6) -> bool:
    """两矩形盒是否严格相交（纯函数）。"""
    return (
        a.x0 < b.x1 - eps
        and b.x0 < a.x1 - eps
        and a.y0 < b.y1 - eps
        and b.y0 < a.y1 - eps
    )


def subtitle_safe_zone(
    width: int = 1920,
    height: int = 1080,
    *,
    margin_v: int = 90,
    font_size: int = 54,
    bg_box: bool = False,
) -> HudBox:
    """底部字幕安全区（VO / SRC 占位带），Lower-third 必须严格位于其上方且不相交。纯函数。"""
    band_h = float(margin_v) + float(font_size) * 2.0 + (16.0 if bg_box else 8.0)
    return HudBox(0.0, max(0.0, float(height) - band_h), float(width), float(height))


def top_hud_occupied_boxes(
    width: int = 1920,
    *,
    has_top_bar: bool = False,
    has_music_hud: bool = False,
    has_sub_chapters: bool = False,
) -> dict[str, HudBox]:
    """返回当前启用的顶部既有 HUD 占位盒集合（章节顶栏、曲名浮标、子节左浮标）。纯函数。"""
    boxes: dict[str, HudBox] = {}
    if has_top_bar:
        boxes["top_bar"] = HudBox(0.0, 0.0, float(width), BAR_HEIGHT)
    if has_music_hud:
        x_right = float(width) - (SIDE_PAD if has_top_bar else 36.0)
        y0 = BAR_HEIGHT + 12.0 if has_top_bar else 30.0
        max_pill_w = min(760.0, float(width) * 0.40)
        boxes["music_hud"] = HudBox(x_right - max_pill_w, y0, x_right, y0 + 44.0)
    if has_top_bar and has_sub_chapters:
        boxes["sub_chapter"] = HudBox(32.0, BAR_HEIGHT + 18.0, 32.0 + MAX_SUB_TITLE_PX, BAR_HEIGHT + 54.0)
    return boxes


def compute_corner_box(
    text: str,
    *,
    width: int = 1920,
    has_top_bar: bool = False,
    has_music_hud: bool = False,
    has_sub_chapters: bool = False,
) -> tuple[HudBox, str]:
    """计算 `角标:` 出处标注的矩形盒与停靠侧（`right` / `left`），自动避开章节顶栏、曲名浮标与子节浮标。"""
    pad_x = 14.0
    text_w = estimate_text_px(text, CORNER_FONT_SIZE, fsp=0.6, bold=False)
    pill_w = min(CORNER_MAX_PX + pad_x * 2.0, max(72.0, text_w + pad_x * 2.0))
    margin_x = SIDE_PAD if has_top_bar else 36.0
    y_base = BAR_HEIGHT + 12.0 if has_top_bar else 30.0

    if not has_music_hud:
        x1 = float(width) - margin_x
        return HudBox(x1 - pill_w, y_base, x1, y_base + CORNER_HEIGHT), "right"
    if not (has_top_bar and has_sub_chapters):
        x0 = margin_x
        return HudBox(x0, y_base, x0 + pill_w, y_base + CORNER_HEIGHT), "left"
    # 顶栏 + 子节左浮标 + 曲名右浮标三者同时在位时，落在右上角曲名浮标正下方
    x1 = float(width) - margin_x
    y0 = y_base + 44.0 + 10.0
    return HudBox(x1 - pill_w, y0, x1, y0 + CORNER_HEIGHT), "right"


def compute_lower_third_box(
    name: str,
    role: str,
    *,
    width: int = 1920,
    height: int = 1080,
    margin_v: int = 90,
    font_size: int = 54,
    bg_box: bool = False,
) -> HudBox:
    """计算 `头衔:` Lower-third 两行受访人名条矩形盒，严格置于底部字幕安全区上方。"""
    name_w = estimate_text_px(name, LOWER_THIRD_NAME_SIZE, fsp=0.8, bold=True)
    role_w = estimate_text_px(role, LOWER_THIRD_ROLE_SIZE, fsp=0.5, bold=False)
    pad_l, pad_r = 22.0, 26.0
    card_w = min(
        LOWER_THIRD_MAX_PX + pad_l + pad_r,
        max(220.0, max(name_w, role_w) + pad_l + pad_r),
    )
    sub_zone = subtitle_safe_zone(width, height, margin_v=margin_v, font_size=font_size, bg_box=bg_box)
    y1 = sub_zone.y0 - LOWER_THIRD_SUB_GAP
    y0 = y1 - LOWER_THIRD_HEIGHT
    return HudBox(LOWER_THIRD_X, y0, LOWER_THIRD_X + card_w, y1)


def validate_doc_hud_geometry(
    corner_box: HudBox | None,
    lower_third_box: HudBox | None,
    *,
    width: int = 1920,
    height: int = 1080,
    has_top_bar: bool = False,
    has_music_hud: bool = False,
    has_sub_chapters: bool = False,
    margin_v: int = 90,
    font_size: int = 54,
    bg_box: bool = False,
) -> list[str]:
    """校验纪实 HUD 与顶部既定 HUD、底部字幕安全区及画面边界两两不相交。返回违例列表。"""
    errs: list[str] = []
    sub_zone = subtitle_safe_zone(width, height, margin_v=margin_v, font_size=font_size, bg_box=bg_box)
    top_boxes = top_hud_occupied_boxes(
        width,
        has_top_bar=has_top_bar,
        has_music_hud=has_music_hud,
        has_sub_chapters=has_sub_chapters,
    )

    if corner_box is not None:
        if corner_box.x0 < 0 or corner_box.x1 > width or corner_box.y0 < 0 or corner_box.y1 > height:
            errs.append(f"角标超出画面边界（{corner_box}）")
        for name, tb in top_boxes.items():
            if boxes_intersect(corner_box, tb):
                errs.append(f"角标与顶部 HUD({name}) 相交")
        if boxes_intersect(corner_box, sub_zone):
            errs.append("角标与底部字幕安全区相交")

    if lower_third_box is not None:
        if (
            lower_third_box.x0 < 0
            or lower_third_box.x1 > width
            or lower_third_box.y0 < 0
            or lower_third_box.y1 > height
        ):
            errs.append(f"头衔条超出画面边界（{lower_third_box}）")
        if boxes_intersect(lower_third_box, sub_zone):
            errs.append(
                f"头衔条底边 y={lower_third_box.y1:.1f} 侵入底部字幕安全区 y≥{sub_zone.y0:.1f}"
            )
        for name, tb in top_boxes.items():
            if boxes_intersect(lower_third_box, tb):
                errs.append(f"头衔条与顶部 HUD({name}) 相交")

    if corner_box is not None and lower_third_box is not None and boxes_intersect(corner_box, lower_third_box):
        errs.append("角标与头衔条相交")
    return errs


def _parse_lower_third_value(raw: str, owner: str) -> tuple[str, str]:
    cleaned = raw.strip()
    if not cleaned:
        raise SystemExit(f"FAIL {owner} 的 `头衔:` 不能为空（应为 `头衔: <姓名> | <身份>`）")
    sep = "|" if "|" in cleaned else ("｜" if "｜" in cleaned else None)
    if sep is None:
        raise SystemExit(f"FAIL {owner} 的 `头衔:` 缺少 `|` 分隔符（当前：{cleaned!r}，应为 `头衔: <姓名> | <身份>`）")
    parts = [p.strip() for p in cleaned.split(sep)]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise SystemExit(f"FAIL {owner} 的 `头衔:` 格式不对（当前：{cleaned!r}，应为 `头衔: <姓名> | <身份>`）")
    name, role = parts
    if estimate_text_px(name, LOWER_THIRD_NAME_SIZE, fsp=0.8, bold=True) > LOWER_THIRD_MAX_PX:
        raise SystemExit(f"FAIL {owner} 的 `头衔:` 姓名过宽（>{LOWER_THIRD_MAX_PX:.0f}px）：{name!r}")
    if estimate_text_px(role, LOWER_THIRD_ROLE_SIZE, fsp=0.5, bold=False) > LOWER_THIRD_MAX_PX:
        raise SystemExit(f"FAIL {owner} 的 `头衔:` 身份过宽（>{LOWER_THIRD_MAX_PX:.0f}px）：{role!r}")
    return name, role


def parse_script_doc_overlays(script_path: Path) -> tuple[DocOverlaySpecItem, ...]:
    """解析稿件中 `## 段落` 与 `## 原声段` 块的可选 `角标:` / `头衔:` 字段；均未写返回空元组。

    落在 `## 段落` / `## 原声段` 之外（如 `## 音乐段` 或段外）的 `角标:`/`头衔:` 显式报 FAIL，不静默丢弃。
    """
    text = script_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    lines = text.split("\n")
    items: list[DocOverlaySpecItem] = []
    ctx = "段外"
    i = 0
    while i < len(lines):
        line = lines[i]
        m_seg = _HEADING_SEG.match(line)
        m_sb = None if m_seg else _HEADING_SOUNDBITE.match(line)
        if not (m_seg or m_sb):
            if _BLOCK_BOUNDARY.match(line):
                ctx = line.strip()
            elif _CORNER_TAG_LINE.match(line) or _LOWER_THIRD_LINE.match(line):
                raise SystemExit(
                    f"FAIL `角标:`/`头衔:` 只能写在 `## 段落` 或 `## 原声段` 块内（当前位于「{ctx}」）"
                )
            i += 1
            continue
        j = i + 1
        while j < len(lines) and not _BLOCK_BOUNDARY.match(lines[j]):
            j += 1
        body = "\n".join(lines[i + 1:j])
        if m_seg:
            raw_lbl = m_seg.group(1)
            try:
                seg_key: int | str = int(raw_lbl)
            except ValueError:
                seg_key = raw_lbl
            anchor = AnchorRef("seg", seg_key)
            owner = f"段落 {raw_lbl}"
        else:
            assert m_sb is not None
            raw_lbl = m_sb.group(1)
            anchor = AnchorRef("soundbite", raw_lbl)
            owner = f"原声段 {raw_lbl}"

        corners = [m.group(1).strip() for m in _CORNER_TAG_LINE.finditer(body)]
        lts = [m.group(1).strip() for m in _LOWER_THIRD_LINE.finditer(body)]
        if len(corners) > 1:
            raise SystemExit(f"FAIL {owner} 重复声明了 {len(corners)} 条 `角标:`（每块至多一条）")
        if len(lts) > 1:
            raise SystemExit(f"FAIL {owner} 重复声明了 {len(lts)} 条 `头衔:`（每块至多一条）")

        corner_val: str | None = None
        if corners:
            if not corners[0]:
                raise SystemExit(f"FAIL {owner} 的 `角标:` 不能为空")
            if estimate_text_px(corners[0], CORNER_FONT_SIZE, fsp=0.6, bold=False) > CORNER_MAX_PX:
                raise SystemExit(f"FAIL {owner} 的 `角标:` 文字过宽（>{CORNER_MAX_PX:.0f}px）：{corners[0]!r}")
            corner_val = corners[0]

        lt_val: tuple[str, str] | None = None
        if lts:
            lt_val = _parse_lower_third_value(lts[0], owner)

        if corner_val is not None or lt_val is not None:
            items.append(DocOverlaySpecItem(anchor=anchor, label=owner, corner=corner_val, lower_third=lt_val))
        i = j
    return tuple(items)


def resolve_doc_overlays(
    specs: tuple[DocOverlaySpecItem, ...],
    seg_span: dict[int, tuple[float, float]],
    music_plan: dict | None,
) -> tuple[ResolvedDocOverlay, ...]:
    """将纪实叠字规格映射到真实成片时间轴。"""
    sb_spans = {
        str(b["label"]): (float(b["start"]), float(b["start"]) + float(b["dur"]))
        for b in (music_plan or {}).get("blocks", [])
        if b.get("kind") == "soundbite"
    }
    out: list[ResolvedDocOverlay] = []
    for sp in specs:
        if sp.anchor.kind == "seg":
            try:
                idx = int(sp.anchor.key)
            except (TypeError, ValueError):
                raise SystemExit(f"FAIL {sp.label} 的段落号不是整数：{sp.anchor.key!r}") from None
            if idx not in seg_span:
                raise SystemExit(f"FAIL {sp.label} 不在成片时间轴内，无法放置纪实 HUD")
            st, ed = seg_span[idx]
        else:
            lbl = str(sp.anchor.key)
            if lbl not in sb_spans:
                raise SystemExit(f"FAIL {sp.label} 不在成片时间轴内，无法放置纪实 HUD")
            st, ed = sb_spans[lbl]
        if ed > st + 1e-3:
            out.append(ResolvedDocOverlay(start=st, end=ed, corner=sp.corner, lower_third=sp.lower_third))
    return tuple(out)


def build_doc_hud_ass(
    overlays: tuple[ResolvedDocOverlay, ...],
    width: int = 1920,
    height: int = 1080,
    *,
    has_top_bar: bool = False,
    has_music_hud: bool = False,
    has_sub_chapters: bool = False,
    margin_v: int = 90,
    font_size: int = 54,
    bg_box: bool = False,
) -> tuple[str, list[str]] | None:
    """生成纪实叠字（`角标:` 与 `头衔:` Lower-third）的 ASS 样式与事件列表；空输入返回 None。"""
    if not overlays:
        return None
    sans_font = str(paths.conf("hud.sans_font", "Source Han Sans SC"))
    serif_font = str(paths.conf("hud.serif_font", "Songti SC"))
    styles = (
        f"Style: HUD_DOC_CORNER,{sans_font},{CORNER_FONT_SIZE},&H00EEF4F7,&H60120E0B,&H80120E0B,0,0,0,0,100,100,0,0,1,0.6,0.8,4,0,0,0,1\n"
        f"Style: HUD_DOC_NAME,{serif_font},{LOWER_THIRD_NAME_SIZE},&H00EEF4F7,&H55120E0B,&H85120E0B,-1,0,0,0,100,100,0,0,1,0.9,0.9,7,0,0,0,1\n"
        f"Style: HUD_DOC_ROLE,{sans_font},{LOWER_THIRD_ROLE_SIZE},&H00D8DEE4,&H55120E0B,&H85120E0B,0,0,0,0,100,100,0,0,1,0.7,0.8,7,0,0,0,1\n"
        f"Style: HUD_DRAW,{sans_font},20,&H00EEF4F7,&H00120E0B,&H00120E0B,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n"
    )
    events: list[str] = []
    for ov in overlays:
        seg_dur = max(0.0, ov.end - ov.start)
        if seg_dur <= 1e-3:
            continue
        c_box: HudBox | None = None
        c_side = "right"
        if ov.corner:
            c_box, c_side = compute_corner_box(
                ov.corner,
                width=width,
                has_top_bar=has_top_bar,
                has_music_hud=has_music_hud,
                has_sub_chapters=has_sub_chapters,
            )
        lt_box: HudBox | None = None
        if ov.lower_third:
            lt_box = compute_lower_third_box(
                ov.lower_third[0],
                ov.lower_third[1],
                width=width,
                height=height,
                margin_v=margin_v,
                font_size=font_size,
                bg_box=bg_box,
            )
        errs = validate_doc_hud_geometry(
            c_box,
            lt_box,
            width=width,
            height=height,
            has_top_bar=has_top_bar,
            has_music_hud=has_music_hud,
            has_sub_chapters=has_sub_chapters,
            margin_v=margin_v,
            font_size=font_size,
            bg_box=bg_box,
        )
        if errs:
            raise SystemExit("FAIL 纪实 HUD 布局安全区校验失败：" + "；".join(errs))

        if ov.corner and c_box is not None:
            c_fad = min(250, max(0, round(seg_dur * 1000) // 5))
            fad_tag = f"\\fad({c_fad},{c_fad})" if c_fad > 0 else ""
            mid_y = (c_box.y0 + c_box.y1) / 2.0
            events.append(_rect_evt(
                11, ov.start, ov.end, c_box.x0, c_box.y0, c_box.x1, c_box.y1,
                C_BAR_BG, alpha="5A", extra_tags=fad_tag,
            ))
            if c_side == "right":
                events.append(_rect_evt(
                    12, ov.start, ov.end, c_box.x1 - 3.0, c_box.y0, c_box.x1, c_box.y1,
                    C_GOLD, alpha="24", extra_tags=fad_tag,
                ))
                events.append(_text_evt(
                    14, "HUD_DOC_CORNER", ov.start, ov.end, c_box.x1 - 14.0, mid_y, ov.corner,
                    size=CORNER_FONT_SIZE, color=C_WHITE, alpha="18", fsp=0.6, an=6,
                    bord=0.5, shad=0.8, bold=0, extra_tags=fad_tag,
                ))
            else:
                events.append(_rect_evt(
                    12, ov.start, ov.end, c_box.x0, c_box.y0, c_box.x0 + 3.0, c_box.y1,
                    C_GOLD, alpha="24", extra_tags=fad_tag,
                ))
                events.append(_text_evt(
                    14, "HUD_DOC_CORNER", ov.start, ov.end, c_box.x0 + 14.0, mid_y, ov.corner,
                    size=CORNER_FONT_SIZE, color=C_WHITE, alpha="18", fsp=0.6, an=4,
                    bord=0.5, shad=0.8, bold=0, extra_tags=fad_tag,
                ))

        if ov.lower_third and lt_box is not None:
            name, role = ov.lower_third
            lt_dur = min(LOWER_THIRD_DUR_S, seg_dur)
            lt_end = ov.start + lt_dur
            lt_fad = min(350, max(0, round(lt_dur * 1000) // 4))
            fad_tag = f"\\fad({lt_fad},{lt_fad})" if lt_fad > 0 else ""
            events.append(_rect_evt(
                11, ov.start, lt_end, lt_box.x0, lt_box.y0, lt_box.x1, lt_box.y1,
                C_BAR_BG, alpha="38", extra_tags=fad_tag,
            ))
            events.append(_rect_evt(
                12, ov.start, lt_end, lt_box.x0, lt_box.y0, lt_box.x0 + 4.0, lt_box.y1,
                C_GOLD, alpha="08", extra_tags=fad_tag,
            ))
            events.append(_text_evt(
                14, "HUD_DOC_NAME", ov.start, lt_end, lt_box.x0 + 22.0, lt_box.y0 + 14.0, name,
                size=LOWER_THIRD_NAME_SIZE, color=C_WHITE, alpha="00", fsp=0.8, an=7,
                bord=0.9, shad=0.9, bold=900, extra_tags=fad_tag,
            ))
            events.append(_text_evt(
                14, "HUD_DOC_ROLE", ov.start, lt_end, lt_box.x0 + 22.0, lt_box.y0 + 56.0, role,
                size=LOWER_THIRD_ROLE_SIZE, color=C_SUBTLE, alpha="10", fsp=0.5, an=7,
                bord=0.7, shad=0.8, bold=0, extra_tags=fad_tag,
            ))
    return styles, events


def _infer_top_hud_flags(script_path: Path) -> tuple[bool, bool, bool]:
    """根据稿件与同目录 `01-topic.md` 推断 `(has_top_bar, has_music_hud, has_sub_chapters)`。"""
    text = script_path.read_text(encoding="utf-8")
    has_top_bar = False
    has_sub_chapters = False
    try:
        cspec = parse_script_chapters(script_path)
        if cspec is not None:
            has_top_bar = True
            has_sub_chapters = any(bool(c.subs) for c in cspec.chapters)
    except SystemExit:
        has_top_bar = bool(re.search(r"^##\s*章节\s*[·:：]", text, re.M))
        has_sub_chapters = bool(re.search(r"^###\s*子节\s*[·:：]", text, re.M))

    has_music_hud = bool(re.search(r"^##\s*音乐段(?:\s|$|[A-Za-z0-9_·:：])", text, re.M))
    if not has_music_hud:
        topic = script_path.parent / "01-topic.md"
        if topic.is_file():
            ttext = topic.read_text(encoding="utf-8")
            has_music_hud = bool(re.search(r"^\s*(?:BGM\s*[:：]|BGM正文\s*[:：])", ttext, re.M))
    return has_top_bar, has_music_hud, has_sub_chapters


def check_script_doc_overlays(
    script_path: Path,
    *,
    has_top_bar: bool | None = None,
    has_music_hud: bool | None = None,
    has_sub_chapters: bool | None = None,
    margin_v: int = 90,
    font_size: int = 54,
    bg_box: bool = False,
) -> tuple[bool, str] | None:
    """供 `check_script` 调用的纪实叠字 HUD 检查；未声明 `角标:`/`头衔:` 返回 None。

    默认自动结合稿件章节/子节与 BGM 配置计算顶部 HUD 占位，与 `render.run` 保持同一判据。
    """
    try:
        specs = parse_script_doc_overlays(script_path)
    except SystemExit as exc:
        return (False, str(exc).removeprefix("FAIL ").strip())
    if not specs:
        return None
    inf_bar, inf_mus, inf_sub = _infer_top_hud_flags(script_path)
    eff_bar = inf_bar if has_top_bar is None else has_top_bar
    eff_mus = inf_mus if has_music_hud is None else has_music_hud
    eff_sub = inf_sub if has_sub_chapters is None else has_sub_chapters

    n_corner = sum(1 for s in specs if s.corner)
    n_lt = sum(1 for s in specs if s.lower_third)
    for sp in specs:
        c_box = (
            compute_corner_box(
                sp.corner,
                has_top_bar=eff_bar,
                has_music_hud=eff_mus,
                has_sub_chapters=eff_sub,
            )[0]
            if sp.corner else None
        )
        lt_box = (
            compute_lower_third_box(
                sp.lower_third[0], sp.lower_third[1], margin_v=margin_v, font_size=font_size, bg_box=bg_box,
            )
            if sp.lower_third else None
        )
        errs = validate_doc_hud_geometry(
            c_box, lt_box,
            has_top_bar=eff_bar,
            has_music_hud=eff_mus,
            has_sub_chapters=eff_sub,
            margin_v=margin_v,
            font_size=font_size,
            bg_box=bg_box,
        )
        if errs:
            return (False, f"{sp.label}：" + "；".join(errs))
    parts = []
    if n_corner:
        parts.append(f"{n_corner} 处角标")
    if n_lt:
        parts.append(f"{n_lt} 处头衔条")
    return (True, "、".join(parts) + "，格式与安全区合法")


def project_doc_overlays_to_kept(
    overlays: tuple[ResolvedDocOverlay, ...],
    kept: list[tuple[float, float]],
    *,
    seam: float = 0.5,
    tail_fade: float = 0.0,
) -> tuple[ResolvedDocOverlay, ...]:
    """将卷成片的纪实叠字（通常用于顶部 `角标:` 重烧）映射到合集保留窗口输出时间轴。"""
    if not overlays or not kept:
        return ()
    n_win = len(kept)
    out: list[ResolvedDocOverlay] = []
    for ov in overlays:
        acc = 0.0
        for idx, (a, c) in enumerate(kept):
            rf = seam if idx + 1 < n_win else tail_fade
            eff_hi = max(a, c - rf)
            ov_st = max(ov.start, a)
            ov_ed = min(ov.end, eff_hi)
            if ov_ed - ov_st >= 0.2:
                out.append(ResolvedDocOverlay(
                    start=acc + (ov_st - a),
                    end=acc + (ov_ed - a),
                    corner=ov.corner,
                    lower_third=ov.lower_third,
                ))
            acc += c - a
    return tuple(out)


def merge_hud_parts(*parts: tuple[str, list[str]] | None) -> tuple[str, list[str]] | None:
    """合并多个 ASS HUD 片段（按 Style 名去重，事件顺次拼接）。"""
    style_lines: list[str] = []
    seen_styles: set[str] = set()
    events: list[str] = []
    for part in parts:
        if part is None:
            continue
        styles_raw, evs = part
        for ln in styles_raw.splitlines():
            s = ln.strip()
            if not s:
                continue
            name = s.split(":", 1)[1].split(",", 1)[0].strip() if ":" in s else s
            if name not in seen_styles:
                seen_styles.add(name)
                style_lines.append(s)
        events.extend(evs)
    if not style_lines and not events:
        return None
    return ("\n".join(style_lines) + ("\n" if style_lines else "")), events


def write_standalone_hud_ass(
    resolved: ResolvedChapters | None,
    dest: Path,
    *,
    music_spans: tuple[MusicHudSpan, ...] = (),
    doc_overlays: tuple[ResolvedDocOverlay, ...] = (),
) -> Path:
    """写出仅含方案 C 顶栏（及/或右上角歌名浮标、顶部 `角标:`）的独立 ASS 文件。"""
    chap_part = build_hud_ass(resolved, 1920) if resolved is not None else None
    music_part = build_music_hud_ass(music_spans, 1920, has_top_bar=resolved is not None) if music_spans else None
    has_sub_chaps = bool(resolved and any(c.subs for c in resolved.chapters))
    doc_part = (
        build_doc_hud_ass(
            doc_overlays, 1920, 1080,
            has_top_bar=resolved is not None,
            has_music_hud=bool(music_spans),
            has_sub_chapters=has_sub_chaps,
        )
        if doc_overlays else None
    )
    merged = merge_hud_parts(chap_part, music_part, doc_part)
    styles, events = merged if merged is not None else ("", [])
    content = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1920\n"
        "PlayResY: 1080\n"
        "WrapStyle: 0\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name,Fontname,Fontsize,PrimaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,"
        "ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
        f"{styles}\n"
        "[Events]\n"
        "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
        + "\n".join(events)
        + ("\n" if events else "")
    )
    dest.write_text(content, encoding="utf-8")
    return dest


def episode_chapter_spans(resolved: ResolvedChapters) -> list[tuple[float, float, str]]:
    """从已解析章节提取平铺 `(起点秒, 终点秒, 标题)` 列表，供跨切口映射使用。"""
    spans: list[tuple[float, float, str]] = []
    for ch in resolved.chapters:
        if not ch.subs:
            spans.append((ch.start, ch.end, ch.title))
            continue
        if ch.subs[0].start - ch.start >= 5.0:
            spans.append((ch.start, ch.subs[0].start, ch.title))
            for sub in ch.subs:
                spans.append((sub.start, sub.end, sub.title))
        else:
            for idx, sub in enumerate(ch.subs):
                title = sub.title if idx > 0 or ch.title in sub.title else f"{ch.title} · {sub.title}"
                spans.append((sub.start, sub.end, title))
    return spans


def episode_chapter_entries(resolved: ResolvedChapters) -> list[tuple[float, str]]:
    """从已解析章节提取平铺 `(起点秒, 标题)` 列表供 `07-chapters.txt` 使用。"""
    return [(st, title) for st, _ed, title in episode_chapter_spans(resolved)]


def _cum_kept(t: float, kept: list[tuple[float, float]]) -> float:
    acc = 0.0
    for a, c in kept:
        if t <= a:
            break
        if t >= c:
            acc += c - a
        else:
            acc += t - a
            break
    return acc


def map_chapter_to_kept(
    st: float,
    ed: float,
    kept: list[tuple[float, float]],
    *,
    seam: float = 0.5,
    tail_fade: float = 0.0,
) -> tuple[float, float] | None:
    """将章节/子节区间 `[st, ed)` 投影到保留窗口输出时间轴；被彻底切除返回 None。"""
    if ed <= st:
        return None
    n_win = len(kept)
    usable = 0.0
    for idx, (a, c) in enumerate(kept):
        rf = seam if idx + 1 < n_win else tail_fade
        eff_hi = max(a, c - rf)
        ov = min(ed, eff_hi) - max(st, a)
        if ov > 0.0:
            usable += ov
    if usable < 0.3:
        return None

    m_st = _cum_kept(st, kept)
    acc = 0.0
    for idx, (a, c) in enumerate(kept):
        if idx + 1 < n_win and seam > 0.0 and max(a, c - seam) - 1e-3 <= st < c:
            later_usable = sum(
                max(0.0, min(ed, max(a2, c2 - (seam if j + 1 < n_win else tail_fade))) - max(st, a2))
                for j, (a2, c2) in enumerate(kept[idx + 1:], idx + 1)
            )
            if later_usable >= 0.3:
                m_st = acc + (c - a)
            break
        acc += c - a

    m_ed = _cum_kept(ed, kept)
    if m_ed - m_st < 0.3:
        return None
    return m_st, m_ed


def map_source_time_to_kept(
    t: float, kept: list[tuple[float, float]], *, seam: float = 0.5,
) -> float | None:
    """将卷成片时间 `t` 映射到保留窗口拼接后的偏移秒数；落入切除区间返回 None。"""
    acc = 0.0
    for a, c in kept:
        if a - 1e-3 <= t < c - seam:
            return acc + max(0.0, t - a)
        acc += c - a
    return None


def project_chapters_to_kept(
    resolved: ResolvedChapters,
    kept: list[tuple[float, float]],
    *,
    seam: float = 0.5,
    tail_fade: float = 0.0,
) -> ResolvedChapters | None:
    """按人定保留窗口重算本卷顶栏章节与子节；全被切空返回 None。"""
    kept_total = sum(c - a for a, c in kept)
    if kept_total <= 0.3:
        return None

    proj_items: list[tuple[str, float, float, list[list]]] = []
    for ch in resolved.chapters:
        mapped = map_chapter_to_kept(ch.start, ch.end, kept, seam=seam, tail_fade=tail_fade)
        if mapped is None:
            continue
        pst, ped = mapped
        sub_list: list[list] = []
        for sub in ch.subs:
            sm = map_chapter_to_kept(sub.start, sub.end, kept, seam=seam, tail_fade=tail_fade)
            if sm is None:
                continue
            sst = max(pst, min(ped, sm[0]))
            sed = max(sst, min(ped, sm[1]))
            if sed - sst >= 0.3:
                sub_list.append([sub.title, sst, sed])
        if sub_list:
            sub_list[0][1] = pst
            for k in range(len(sub_list) - 1):
                sub_list[k][2] = sub_list[k + 1][1]
            sub_list[-1][2] = ped
        proj_items.append((ch.title, pst, ped, sub_list))

    if not proj_items:
        return None

    items = [list(x) for x in proj_items]
    for k in range(len(items) - 1):
        nxt_st = items[k + 1][1]
        items[k][2] = nxt_st
        if items[k][3]:
            items[k][3][-1][2] = nxt_st

    res_chaps: list[ResolvedChapter] = []
    for title, st, ed, sub_list in items:
        if ed <= st + 1e-3:
            continue
        subs_tuple = tuple(ResolvedSubChapter(stitle, sst, sed) for stitle, sst, sed in sub_list if sed > sst + 1e-3)
        res_chaps.append(ResolvedChapter(title, st, ed, subs_tuple))
    if not res_chaps:
        return None

    bar_end = res_chaps[-1].end
    explicit_end = (bar_end < kept_total - 0.5) or (tail_fade > 0.0 and bar_end >= kept_total - 0.5)
    return ResolvedChapters(
        chapters=tuple(res_chaps),
        badge=resolved.badge,
        bar_end=bar_end,
        total_duration=kept_total,
        explicit_end=explicit_end,
    )


def _fmt_stamp(sec: int, use_hours: bool) -> str:
    if use_hours:
        h, rem = divmod(sec, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}"
    m, s = divmod(sec, 60)
    return f"{m:02d}:{s:02d}"


def format_chapters_txt(entries: list[tuple[float, str]], total_duration: float) -> str:
    """格式化 `07-chapters.txt`（B站看点 / YouTube Chapters 通用）：首条 0 起、同秒去重递增。"""
    if not entries:
        return ""
    use_hours = total_duration >= 3600.0
    normalized: list[tuple[int, str]] = []
    for raw_t, raw_title in sorted(entries, key=lambda x: x[0]):
        sec = 0 if raw_t < 1.0 else int(raw_t)
        title = raw_title.strip()
        if not title:
            continue
        if normalized and normalized[-1][0] == sec:
            prev_t, prev_title = normalized[-1]
            if title in prev_title:
                merged = prev_title
            elif prev_title in title:
                merged = title
            else:
                merged = f"{prev_title} · {title}"
            normalized[-1] = (prev_t, merged)
        else:
            normalized.append((sec, title))
    if not normalized:
        return ""
    if normalized[0][0] > 0:
        normalized.insert(0, (0, "序幕"))
    return "\n".join(f"{_fmt_stamp(sec, use_hours)} {title}" for sec, title in normalized) + "\n"
