"""审时间码（流程第 05 步）：把排片结果变成一页能扫的图。

    python -m pipeline.review data/episodes/<本期>            # 出 04-review.html
    python -m pipeline.review data/episodes/<本期> --approve  # 存成 approved 版

**这是画面轨唯一的人工关卡**（CLAUDE.md：人类在 02.5 / 05 / 09 出现，
05 是画面轨唯一人工关卡），而它此前从没建过——2026-07-29 检查发现本期的 `04-clips.approved.json` 与
`04-clips.json` 字节完全相同，也就是说画面是检索直出、没过人眼就渲了。

**要人看的是什么：** 语义检索最典型的错误是「台词对了但画面不对」——
索引建在字幕上，命中的是说了什么；那句话可能是画外音，镜头在拍别的东西。
这种错机器判不了，只有眼睛能抓。所以这一页要并排给出三样：
这段口播在说什么、画面长什么样、那一刻字幕原文是什么。三者一对就知道贴不贴。

**为什么不是「3 个候选点 1 个」。** WORKFLOW.md 原先这么写，但那个模型在事实上不成立：
片段 2.5–6 秒，段落 6–17 秒，一段配音要 2–3 个片段接起来才填得满，
所以 `clips` 里的片段**全部都会被用上**，不是候选。要审的是每一个将被用上的片段。
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, NamedTuple

from . import ffmpeg_env, paths
from .align import SEG_TOL, verify_alignment   # 叶子模块：approve 纯 JSON 校验，不背 clips 的 ML 依赖

THUMB_W = 400          # 够看清是谁在画面上，又不至于让一页几百张图卡住
THUMB_Q = "4"          # ffmpeg -q:v，2 最好 31 最差
EDGE = 0.4             # 首末帧往里缩一点，避开转场黑帧

# Perf v2 P2 同源合批抽帧参数（取值依据见 docs/dev/plans/2026-12-12-workflow-speed-perf-v2.md §4）
REVIEW_BATCH_GAP_S = 12.0       # 单次 ffmpeg 冷启+解封装 ~80–150ms；顺序解 ≤12s 更快且天然覆盖单片段 3 帧
REVIEW_BATCH_MAX_SPAN_S = 45.0  # 单批总跨度上限，防空解码几分钟视频与单批长尾阻塞
REVIEW_WORKERS = 6              # 沿用实测并发度，避免打爆外置盘随机读
REVIEW_DEDUP_EPS_S = 0.05       # 50ms（>24fps 单帧 41.7ms）内并入同一时间槽，防 select 吞并错位
REVIEW_BATCH_MAX_DRIFT_S = 0.25 # 批抽实得帧 pts_time 与目标槽最大容差，超差不贴帧改回退单点
REVIEW_BATCH_PAD_S = 1.0        # 批抽 -t 末点余量，确保最后一槽完整解码不被提前截断
REVIEW_BATCH_MAX_SLOTS = 48     # 单批槽数上限，防极端密集时间戳把 select 表达式拉爆

# 动效候选观测参数（不依赖文件名猜测，仅读 04-clips.json 真实静图标/静图桶与 02-asset-requests.json）：
# - STILL_LONG_S=6.5：常规动态切镜 3–5s，单张静图微动 ≥6.5s 肉眼即显呆滞；实测覆盖 Aimer 03 破晓淬火长静图高光段并滤除 3–5s 过场静图
# - MOTION_CANDIDATES_MAX=8 / MOTION_BLOCK_MAX_BYTES=2600：受 jobs.py 4096B stdout_tail 截断上限约束，
#   留足 ~1500B 给 open / --approve 行，确保动效清单绝不把审片命令挤出缓冲
STILL_LONG_S = 6.5
MOTION_CANDIDATES_MAX = 8
MOTION_BLOCK_MAX_BYTES = 2600

_MOTION_REQ_PENDING_PREFIX_RE = re.compile(
    r"^\s*(?:待造|待做|待找|待补|待定|待生成|todo\b|pending\b)", re.I
)
_MOTION_REQ_DONE_KEYWORDS = (
    "已入池", "已入企划池", "已补上", "已补", "已完成", "已落地", "已做", "已解决",
    "已取消", "取消", "放弃", "不用", "改用", "改为", "兜底",
)
_MOTION_REQ_DONE_EN_RE = re.compile(
    r"\b(?:done|completed|cancelled|canceled|skipped|resolved)\b", re.I
)
_MOTION_WORD_RE = re.compile(r"(?<![a-z0-9-])motion(?![a-z0-9])", re.I)
_MOTION_NEG_RE = re.compile(
    r"(?:不需要|不做|不用|无需|无须|免|别做)\s*动效|\b(?:no|not|without)\s+motion\b", re.I
)
_DATE_RE = re.compile(r"\b\d{4}[-/.]\d{1,2}[-/.]\d{1,2}\b")
_EXPLICIT_SEG_RE = re.compile(
    r"(?:段落?|seg(?:ment)?)\s*(\d+(?:\s*[-–—~～、,/，]\s*\d+)*)", re.I
)
_SEG_RANGE_RE = re.compile(r"(\d+)\s*[-–—~～]\s*(\d+)")
_SEG_NUM_RE = re.compile(r"\d+")

_SHOWINFO_PTS_RE = re.compile(
    r"Parsed_showinfo_\d+.*?\bpts_time:\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
)


class ThumbSlot(NamedTuple):
    """同一源片内某个时间点及其对应的全部目标缩略图路径（重合时间点共享一次抽帧）。"""
    t: float
    dests: tuple[Path, ...]


class ThumbBatch(NamedTuple):
    """同一源片内一次连续顺序解码批次。"""
    source: str
    slots: tuple[ThumbSlot, ...]


def _ep_label(s: dict) -> str:
    """段头一行里集号 + 降级标记（ADR-0004）。

    降级链（集→季→全空间）要显示出来：集级没命中掉到季内/全空间，
    说明集号或查询写得不稳，是回去改稿的信号；没写集字段的段不显示。
    """
    if not s.get("episode"):
        return ""
    ep = f'　集 <b>{html.escape(s["episode"])}</b>'
    if s.get("ep_fell_back"):
        ep += ('<span class="flag">→季内检索</span>' if s.get("ep_scope") == 1
               else '<span class="flag">→全空间检索</span>')
    return ep


def _presence_txt(pr: float | None) -> str:
    """片段一行里的在场分（ADR-0004）。

    None = 该段没走角色通道（场景段），不显示；0.0 = 未检出，这段画面里
    未必有那个人，垫底是排片时故意放的；>0 = 显示两格小数，只跟同段内
    别的候选比，别拿它跟别的段横比（判据 10）。
    """
    if pr is None:
        return ""
    return ('<span class="flag">在场 0</span>' if pr == 0.0
            else f" · 在场 {pr:.2f}")


def is_motion_clip(clip: dict) -> bool:
    """判断片段是否为程序化动效素材（`tools/motion_render.py` 强制 `-motion.mp4`，
    同时兼容 `acquire.slugify` 后的 `_motion.mp4`）。"""
    src = str(clip.get("source") or "")
    return src.endswith("-motion.mp4") or src.endswith("_motion.mp4")


def is_still_clip(clip: dict) -> bool:
    """判断片段是否为静图微动素材。

    优先级：
    1. 已是 `-motion.mp4`/`_motion.mp4` 的程序化动效必为 False；
    2. D84 写入 `04-clips.json` 的显式 `still` 标为真源（覆盖企划池与补丁池）；
    3. 兼容补丁池 `-still.mp4` 后缀、老池（如 EGOIST）`_微动.mp4` 后缀及规范静图桶 `静图-*`。
    """
    if is_motion_clip(clip):
        return False
    src = str(clip.get("source") or "")
    if bool(clip.get("still")) or src.endswith("-still.mp4") or src.endswith("_微动.mp4"):
        return True
    return bool(src) and Path(src).parent.name.startswith("静图-")


def _clip_media_badge(clip: dict) -> str:
    """片段元信息行末尾的静图/动效提示徽章（纯信息标，不进阻断/告警列表）。"""
    if is_motion_clip(clip):
        return ' <span class="badge badge--info">动效</span>'
    if is_still_clip(clip):
        return ' <span class="badge badge--info">静图</span>'
    return ""


def _parse_seg_tokens(text: str) -> set[int]:
    out: set[int] = set()
    consumed_spans: list[tuple[int, int]] = []
    for m in _SEG_RANGE_RE.finditer(text):
        lo, hi = int(m.group(1)), int(m.group(2))
        if 0 < lo <= hi <= 999 and (hi - lo) <= 50:
            out.update(range(lo, hi + 1))
            consumed_spans.append(m.span())
    for m in _SEG_NUM_RE.finditer(text):
        if any(s <= m.start() and m.end() <= e for s, e in consumed_spans):
            continue
        val = int(m.group(0))
        if 0 < val <= 999:
            out.add(val)
    return out


def _req_seg_indices(raw_seg: object) -> set[int]:
    """从 `02-asset-requests.json` 的 `段` 字段提取段落号集合（纯函数）。

    优先从显式 `段/段落/seg` 标记中提取（防止把 `第1章 · 段 10` 的章号 1 或日期误抽为段号）；
    无显式标记时再退回纯数字/区间解析（如 `10`、`"4-7"`）。
    """
    if isinstance(raw_seg, bool) or raw_seg is None:
        return set()
    if isinstance(raw_seg, int):
        return {raw_seg} if raw_seg > 0 else set()
    text = _DATE_RE.sub(" ", str(raw_seg).strip())
    if not text:
        return set()
    explicit = [m.group(1) for m in _EXPLICIT_SEG_RE.finditer(text)]
    if explicit:
        out: set[int] = set()
        for chunk in explicit:
            out.update(_parse_seg_tokens(chunk))
        return out
    return _parse_seg_tokens(text)


def _motion_seg_set(clips_data: dict | None) -> set[int]:
    """提取 `04-clips.json` 中已包含 `-motion.mp4` 片段的段号集合。"""
    if not isinstance(clips_data, dict):
        return set()
    segs = clips_data.get("segments")
    if not isinstance(segs, list):
        return set()
    out: set[int] = set()
    for s in segs:
        if not isinstance(s, dict):
            continue
        clips = s.get("clips") or []
        if any(isinstance(c, dict) and is_motion_clip(c) for c in clips):
            try:
                out.add(int(s["index"]))
            except (KeyError, TypeError, ValueError):
                pass
    return out


def _is_motion_req_done(status: str) -> bool:
    if not status:
        return False
    if _MOTION_REQ_PENDING_PREFIX_RE.match(status):
        return False
    if any(kw in status for kw in _MOTION_REQ_DONE_KEYWORDS):
        return True
    return bool(_MOTION_REQ_DONE_EN_RE.search(status))


def pending_motion_requests(
    episode: Path,
    clips_data: dict | None = None,
) -> list[dict]:
    """读取 `02-asset-requests.json` 中尚未落实的动效登记项（坏文件免疫，零重依赖）。

    产物即状态：若登记条目指向的段号已在 `clips_data` 出现 `-motion.mp4`，自动视为已落实剔除。
    """
    req_path = episode / "02-asset-requests.json"
    if not req_path.is_file():
        return []
    try:
        raw = json.loads(req_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return []
    items = raw if isinstance(raw, list) else (raw.get("requests") if isinstance(raw, dict) else None)
    if not isinstance(items, list):
        return []

    motion_segs = _motion_seg_set(clips_data)
    pending: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        status = str(item.get("状态") or item.get("status") or "").strip()
        want = str(item.get("要什么画面") or item.get("want") or item.get("description") or "").strip()
        kind = str(item.get("类型") or item.get("属性") or item.get("type") or "").strip()
        combined = f"{status} {want} {kind}"
        if "动效" not in combined and not _MOTION_WORD_RE.search(combined):
            continue
        if _MOTION_NEG_RE.search(combined):
            continue
        if _is_motion_req_done(status):
            continue
        raw_seg = item.get("段") if "段" in item else item.get("segment")
        seg_ids = _req_seg_indices(raw_seg)
        if seg_ids and (seg_ids & motion_segs):
            continue
        pending.append({
            "seg": raw_seg,
            "seg_ids": sorted(seg_ids),
            "want": want,
            "status": status,
        })
    return pending


def _clean_seg_label(raw_seg: object, *, max_len: int = 18) -> str:
    """单行清洗并截断登记段号标签，避免换行破坏输出并避免重复「段」字。"""
    if raw_seg in (None, ""):
        return "未标段"
    cleaned = re.sub(r"\s+", " ", str(raw_seg)).strip()
    if not cleaned:
        return "未标段"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len - 1] + "…"
    return cleaned if "段" in cleaned else f"段 {cleaned}"


def _short_source_label(source: str) -> str:
    """将片源路径压成紧凑可读短名（限制目录与文件名长度，防极端中文撑爆缓冲）。"""
    clean_src = re.sub(r"\s+", " ", source).strip()
    p = Path(clean_src)
    stem = p.stem
    m = re.match(r"^(SP\d+)", stem)
    parent = p.parent.name if p.parent and p.parent.name not in ("", ".", "patch_assets") else ""
    if len(parent) > 12:
        parent = parent[:11] + "…"
    short = stem[:20] + ("…" if len(stem) > 20 else "")
    if m and parent:
        return f"{parent}/{short}"
    return short


def scan_motion_candidates(
    data: dict,
    episode: Path | None = None,
    *,
    long_still_s: float = STILL_LONG_S,
) -> dict:
    """扫描 `04-clips.json`（及可选 `02-asset-requests.json`）产出结构化动效候选观测（纯函数）。

    高信号门槛（宁缺毋滥，防插播噪声）：
    1. 段内无 `-motion.mp4`（已有动效段不重复提醒）；
    2. 满足任一信号：静图片段 ≥ 2（多静图连切/密集静图）、单张静图占时 ≥ `long_still_s`、
       或静图片段出现尾帧定格延展（`extend > 0`）。
    """
    segs = data.get("segments") if isinstance(data, dict) else []
    if not isinstance(segs, list):
        segs = []
    motion_segs = _motion_seg_set(data)
    requests = pending_motion_requests(episode, data) if episode is not None else []

    still_segs = 0
    still_clips = 0
    candidates: list[dict] = []
    for s in segs:
        if not isinstance(s, dict):
            continue
        clips = [c for c in (s.get("clips") or []) if isinstance(c, dict)]
        stills = [c for c in clips if is_still_clip(c)]
        if not stills:
            continue
        still_segs += 1
        still_clips += len(stills)
        try:
            seg_idx = int(s["index"])
        except (KeyError, TypeError, ValueError):
            continue
        if seg_idx in motion_segs:
            continue

        durs = [float(c.get("dur") or 0.0) + float(c.get("extend") or 0.0) for c in stills]
        max_dur = max(durs)
        sum_dur = sum(durs)
        has_ext = any(float(c.get("extend") or 0.0) > 0.0 for c in stills)

        max_run = cur_run = 0
        for c in clips:
            if is_still_clip(c):
                cur_run += 1
                if cur_run > max_run:
                    max_run = cur_run
            else:
                cur_run = 0

        reasons: list[str] = []
        if len(stills) >= 2:
            if max_run >= 2 and max_run == len(stills):
                reasons.append(f"连切{max_run}张静图")
            elif max_run >= 2:
                reasons.append(f"含{len(stills)}张静图(连切{max_run})")
            else:
                reasons.append(f"含{len(stills)}张静图")
        if max_dur >= long_still_s:
            reasons.append(f"单静图{max_dur:.1f}s")
        if has_ext:
            reasons.append("静图定格")
        if not reasons:
            continue

        text_clean = re.sub(r"\s+", " ", str(s.get("text") or "")).strip()
        sources = [_short_source_label(str(c.get("source") or "")) for c in stills if c.get("source")]
        candidates.append({
            "seg": seg_idx,
            "still_count": len(stills),
            "clip_count": len(clips),
            "max_run": max_run,
            "max_still_dur": round(max_dur, 2),
            "sum_still_dur": round(sum_dur, 2),
            "has_extend": has_ext,
            "reasons": reasons,
            "sources": sources,
            "text": text_clean[:28],
        })

    candidates.sort(key=lambda r: (-r["sum_still_dur"], -r["still_count"], r["seg"]))
    return {
        "still_segs": still_segs,
        "still_clips": still_clips,
        "motion_segs": len(motion_segs),
        "requests": requests,
        "candidates": candidates,
    }


def format_motion_candidates(
    report: dict,
    *,
    max_items: int = MOTION_CANDIDATES_MAX,
    max_bytes: int = MOTION_BLOCK_MAX_BYTES,
) -> str:
    """将动效候选观测格式化为 `review` 末尾的紧凑清单；无信号返回空串（零噪声）。

    严格执行 `max_bytes` UTF-8 字节上限，确保整块输出绝不把前方的 `open` / `--approve`
    挤出 `jobs.py` 的 4096B `stdout_tail` 缓冲。
    """
    reqs = report.get("requests") or []
    cands = report.get("candidates") or []
    if not reqs and not cands:
        return ""

    still_segs = int(report.get("still_segs") or 0)
    still_clips = int(report.get("still_clips") or 0)
    motion_segs = int(report.get("motion_segs") or 0)
    head_parts: list[str] = []
    if still_segs > 0:
        head_parts.append(f"静图 {still_segs} 段/{still_clips} 片段")
    if cands:
        head_parts.append(f"高信号 {len(cands)} 段")
    if reqs:
        head_parts.append(f"02待造登记 {len(reqs)} 条")
    if motion_segs:
        head_parts.append(f"已含动效 {motion_segs} 段")
    header = f"◆ 动效候选（{' · '.join(head_parts)}）："
    footer = (
        "  → 移交 04-review.html 时从中挑 1–3 处最具视觉回报的顺附一句话动效提案，由人拍板（skills/make-motion-asset/SKILL.md）"
    )

    body_lines: list[str] = []
    for r in reqs[:4]:
        seg_lbl = _clean_seg_label(r.get("seg"), max_len=18)
        want = re.sub(r"\s+", " ", str(r.get("want") or "")).strip()[:36]
        body_lines.append(f"  [02登记] {seg_lbl} | {want}")
    if len(reqs) > 4:
        body_lines.append(f"  [02登记] …另有 {len(reqs) - 4} 条，见 02-asset-requests.json")

    for c in cands[:max_items]:
        reason_str = "/".join(c["reasons"])
        src_hint = f" [{c['sources'][0]}]" if c.get("sources") else ""
        txt = f"「{re.sub(r'\s+', ' ', str(c['text'])).strip()[:24]}」" if c.get("text") else ""
        body_lines.append(
            f"  段 {c['seg']:>3d} | {reason_str}（静图共{c['sum_still_dur']:.1f}s，{c['still_count']}/{c['clip_count']}片）"
            f" {txt}{src_hint}"
        )
    if len(cands) > max_items:
        body_lines.append(f"  …另有 {len(cands) - max_items} 段高信号静图")

    # 按 UTF-8 字节上限安全装配：始终保住 header + footer，超出时提前截断并注明省略行数
    kept: list[str] = [header]
    footer_bytes = len(("\n" + footer).encode("utf-8"))
    reserve_ellipsis = len("\n  …另有 999 条因输出上限省略".encode("utf-8"))
    used = len(header.encode("utf-8"))
    omitted = 0
    for idx, line in enumerate(body_lines):
        line_bytes = len(("\n" + line).encode("utf-8"))
        has_more = idx < len(body_lines) - 1
        needed = used + line_bytes + footer_bytes + (reserve_ellipsis if has_more else 0)
        if needed > max_bytes:
            omitted = len(body_lines) - idx
            break
        kept.append(line)
        used += line_bytes
    if omitted:
        ellipsis_line = f"  …另有 {omitted} 条因输出上限省略"
        if used + len(("\n" + ellipsis_line).encode("utf-8")) + footer_bytes <= max_bytes:
            kept.append(ellipsis_line)
    kept.append(footer)
    return "\n".join(kept)


def format_motion_brief(report: dict) -> str:
    """将动效候选观测压缩为 `clips` 末尾的单行早报；无信号返回空串（零噪声）。"""
    reqs = report.get("requests") or []
    cands = report.get("candidates") or []
    if not reqs and not cands:
        return ""
    parts: list[str] = []
    if cands:
        top_segs = "/".join(str(c["seg"]) for c in cands[:6])
        more = "…" if len(cands) > 6 else ""
        parts.append(
            f"{report.get('still_segs', 0)} 段含静图（{len(cands)} 段长静图/多图，含段 {top_segs}{more}）"
        )
    if reqs:
        parts.append(f"{len(reqs)} 条 02 待造动效登记")
    return f"◆ 动效候选信号：{'；'.join(parts)}（跑 review 出审看页时附详细清单）"


def _align_txt(seg: dict, audio_seg: dict | None, manifest_present: bool) -> str:
    """段头一行的「画面合计 / 配音」比对（B4 段级不变量的审图页落点）。

    manifest 缺失或该段配音记录对不上，都必须显式说明「未比对」——
    静默跳过等于让人以为这里天然比对过（判据 9：跳过不是通过）。
    """
    if not manifest_present:
        return '　<span class="flag">（缺 manifest，未比对）</span>'
    if audio_seg is None:
        return '　<span class="flag">（配音段缺失，未比对）</span>'
    got = sum(c["dur"] + c.get("extend", 0.0) for c in seg.get("clips") or [])
    need = audio_seg["duration"]
    txt = f"画面合计 {got:.1f}s / 配音 {need:.1f}s"
    if abs(got - need) > SEG_TOL:
        return f'　<span class="flag">{txt} 差 {got - need:+.1f}s</span>'
    return f"　{txt}"


def _source_key(
    source: str | Path | None,
    source_fp: tuple[int, int] | None = None,
) -> str:
    """将片源路径归一化（及可选文件指纹）压成 10 位 SHA-256 短哈希（D183，纯函数，零 I/O）。

    - 用完整归一化路径而非仅文件名/SP 号：跨番或主池 vs 补丁池可能出现同名 `SP01.mp4`，
      按路径哈希保证跨源替换必改缓存键、同源路径等价写法（如冗余斜杠）稳定命中缓存；
    - 可选 `source_fp=(size, mtime_ns)` 由 `_frames()` 顺手传入：原地覆写同一路径片源
      时也能自动失效旧缩略图，同时保持本函数与 `_thumb_path` 零 I/O 可纯测。
    """
    raw = "" if source is None else str(source)
    norm = Path(os.path.normpath(raw)).as_posix() if raw else ""
    payload = f"{norm}|{int(source_fp[0])}:{int(source_fp[1])}" if source_fp is not None else norm
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:10]


def _thumb_path(
    dest_dir: Path,
    tag: str,
    start: float,
    dur: float,
    n: int,
    source: str | Path | None,
    *,
    source_fp: tuple[int, int] | None = None,
) -> Path:
    """三帧其中一帧该落盘的路径。

    **文件名里编进片源哈希与 start/dur，不是纯序号。** 换排片时 (段号, clip 序号) 不变，
    可能是改了 start/dur，也可能是跨 SP / 跨池换源却恰好命中同一起止秒数（D183），
    甚至同一路径片源被原地重下覆写。带上片源短哈希（含可选文件指纹）与 start/dur 后，
    任一要素变化文件名即变化，旧文件成为孤儿——不需要额外的失效逻辑，孤儿本来就是
    可重生成的中间缓存（`04-thumbs/`），这里不自动删。
    """
    return dest_dir / f"{tag}-{_source_key(source, source_fp)}-{start:.2f}-{dur:.2f}-{n}.jpg"


def _norm_source(source: str | Path) -> str:
    """将片源路径规范化为分组键（保留原生分隔符供 ffmpeg 直接读取）。"""
    return os.path.normpath(str(source))


def _stat_fp(source_str: str, fp_cache: dict[str, tuple[int, int] | None] | None = None) -> tuple[int, int] | None:
    """读取片源 `(st_size, st_mtime_ns)` 文件指纹；同一批建页复用 `fp_cache` 避免重复 stat。"""
    key = _norm_source(source_str)
    if fp_cache is not None and key in fp_cache:
        return fp_cache[key]
    try:
        st = Path(source_str).stat()
        fp: tuple[int, int] | None = (st.st_size, st.st_mtime_ns)
    except OSError:
        fp = None
    if fp_cache is not None:
        fp_cache[key] = fp
    return fp


def _clip_thumb_specs(
    clip: dict,
    dest_dir: Path,
    tag: str,
    *,
    fp_cache: dict[str, tuple[int, int] | None] | None = None,
) -> tuple[str | None, list[tuple[float, Path]]]:
    """计算单个片段三帧（进点/中间/出点）的 `(source_str, [(t, dest_path), ...])`。"""
    source = clip.get("source")
    if not source:
        return None, []
    source_str = str(source)
    source_fp = _stat_fp(source_str, fp_cache)
    start, dur = clip["start"], clip["dur"]
    ts = [start + EDGE, start + dur / 2, start + max(EDGE, dur - EDGE)]
    specs = [
        (t, _thumb_path(dest_dir, tag, start, dur, n, source_str, source_fp=source_fp))
        for n, t in enumerate(ts)
    ]
    return source_str, specs


def _plan_thumb_batches(
    tasks: Iterable[tuple[str, float, Path]],
    *,
    max_gap: float = REVIEW_BATCH_GAP_S,
    max_span: float = REVIEW_BATCH_MAX_SPAN_S,
    dedup_eps: float = REVIEW_DEDUP_EPS_S,
    max_slots: int = REVIEW_BATCH_MAX_SLOTS,
    skip_existing: bool = True,
) -> list[ThumbBatch]:
    """将缺失的 `(source_str, t, dest_path)` 抽帧任务按同源近邻合批（纯函数）。

    规则：
    1. 跳过空片源、已落盘缓存（`skip_existing=True` 时 `dest.exists()`）与重复 `dest_path`；
    2. 按规范化片源路径分组（跨源不混批），组内按 `t` 升序排列（负时间戳钳到 0.0）；
    3. 同源内距当前槽首点 `<= dedup_eps` 的重合/极近时间点并入同一 `ThumbSlot`，
       共享单次抽帧后原子复制到各目标路径，消除 `select` 吞并串帧；
    4. 相邻槽间隔 `<= max_gap`、批总跨度 `<= max_span` 且槽数 `< max_slots` 合并为一批，
       超阈值自动拆批，避免空解码几分钟视频。
    """
    by_source: dict[str, list[tuple[float, Path]]] = {}
    seen_dests: set[str] = set()
    for raw_src, raw_t, dest in tasks:
        if not raw_src:
            continue
        dest_p = Path(dest)
        dest_key = os.path.normpath(str(dest_p))
        if dest_key in seen_dests:
            continue
        if skip_existing and dest_p.exists():
            seen_dests.add(dest_key)
            continue
        seen_dests.add(dest_key)
        src_norm = _norm_source(raw_src)
        t_clamped = max(0.0, float(raw_t))
        by_source.setdefault(src_norm, []).append((t_clamped, dest_p))

    batches: list[ThumbBatch] = []
    for src_norm, items in by_source.items():
        items.sort(key=lambda x: (x[0], str(x[1])))
        # 1. 重合/极近时间戳合槽（相对槽首点判断，防链式滚雪球偏移）
        slots: list[ThumbSlot] = []
        cur_t = items[0][0]
        cur_dests: list[Path] = [items[0][1]]
        for t, dest_p in items[1:]:
            if t - cur_t <= dedup_eps:
                cur_dests.append(dest_p)
            else:
                slots.append(ThumbSlot(cur_t, tuple(cur_dests)))
                cur_t = t
                cur_dests = [dest_p]
        slots.append(ThumbSlot(cur_t, tuple(cur_dests)))

        # 2. 按间隔 / 跨度 / 槽数上限切批
        cur_batch: list[ThumbSlot] = [slots[0]]
        for slot in slots[1:]:
            if (
                slot.t - cur_batch[-1].t <= max_gap
                and slot.t - cur_batch[0].t <= max_span
                and len(cur_batch) < max_slots
            ):
                cur_batch.append(slot)
            else:
                batches.append(ThumbBatch(src_norm, tuple(cur_batch)))
                cur_batch = [slot]
        batches.append(ThumbBatch(src_norm, tuple(cur_batch)))
    return batches


def _build_single_cmd(source: str, t: float, dest: Path) -> list[str]:
    """构造单点抽帧 ffmpeg 命令（纯函数）。"""
    t_clamped = max(0.0, float(t))
    return [
        # -ss 放在 -i 前面走关键帧快速定位；审图不需要帧级精确；-map 0:V:0 避开高分辨率 attached_pic 封面流
        ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-v", "error", "-y",
        "-ss", f"{t_clamped:.3f}", "-i", source,
        "-map", "0:V:0", "-frames:v", "1",
        "-vf", f"scale={THUMB_W}:-2", "-q:v", THUMB_Q,
        str(dest),
    ]


def _build_batch_cmd(batch: ThumbBatch, out_pattern: Path) -> list[str]:
    """构造同源多点顺序解码 ffmpeg 命令（纯函数）。

    用 `-ss t0 -t span -i source` 单次解封装并顺序解码，经非等距 `select` 滤镜逐槽选帧、
    `showinfo` 输出每帧真实 `pts_time` 供落盘前逐槽核验，`scale=THUMB_W:-2` 与 `-q:v THUMB_Q`
    与单点抽取画质完全一致。
    """
    if len(batch.slots) < 2:
        raise ValueError("_build_batch_cmd 仅用于多点批次（len(slots) >= 2）")
    t0 = batch.slots[0].t
    rels = [max(0.0, slot.t - t0) for slot in batch.slots]
    span = rels[-1] + REVIEW_BATCH_PAD_S
    terms = ["isnan(prev_selected_t)"] + [
        f"(gte(t,{r:.4f})*lt(prev_selected_t,{r:.4f}))" for r in rels[1:]
    ]
    vf = f"select='{'+'.join(terms)}',showinfo,scale={THUMB_W}:-2"
    return [
        ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-hide_banner", "-loglevel", "info", "-y",
        "-ss", f"{t0:.3f}", "-t", f"{span:.3f}", "-i", batch.source,
        "-map", "0:V:0", "-an", "-sn",
        "-vf", vf,
        "-fps_mode", "passthrough",
        "-frames:v", str(len(batch.slots)),
        "-q:v", THUMB_Q,
        str(out_pattern),
    ]


def _parse_showinfo_pts(stderr: str) -> list[float]:
    """从 ffmpeg `showinfo` stderr 中按序提取实得帧的 `pts_time`（纯函数）。"""
    return [float(m.group(1)) for m in _SHOWINFO_PTS_RE.finditer(stderr)]


def _match_batch_outputs(
    rels: list[float],
    pts_times: list[float],
    files: list[Path],
    *,
    max_drift: float = REVIEW_BATCH_MAX_DRIFT_S,
) -> dict[int, Path]:
    """按实际 `pts_time` 将批抽临时文件精准对齐到槽位下标（纯函数，绝不顺移错位）。"""
    if not files or len(files) != len(pts_times) or len(files) > len(rels):
        return {}
    matched: dict[int, Path] = {}
    cursor = 0
    n_slots = len(rels)
    for pts_t, fp in zip(pts_times, files):
        for i in range(cursor, n_slots):
            lo = -0.10 if i == 0 else rels[i] - 0.005
            if i + 1 < n_slots:
                hi = min(rels[i] + max_drift, rels[i + 1] - 0.005)
                hit = lo <= pts_t < hi
            else:
                hi = rels[i] + max_drift
                hit = lo <= pts_t <= hi
            if hit:
                matched[i] = fp
                cursor = i + 1
                break
            if pts_t < lo:
                break
    return matched


def _atomic_copy_jpg(src: Path, dst: Path) -> None:
    """将已落盘的完整 jpg 原子复制到另一目标路径（防中断留半截文件）。"""
    if dst.exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}.{threading.get_ident()}.jpg")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def _publish_slot_file(src_tmp: Path, dests: tuple[Path, ...]) -> None:
    """把临时目录中验真通过的 jpg 原子落盘到该槽的全部目标路径。"""
    if not dests or not src_tmp.exists() or src_tmp.stat().st_size == 0:
        return
    for extra in dests[1:]:
        _atomic_copy_jpg(src_tmp, extra)
    primary = dests[0]
    if primary.exists():
        return
    primary.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src_tmp, primary)
    except OSError:
        # 跨文件系统兜底：在目标同目录原子拷贝再改名
        _atomic_copy_jpg(src_tmp, primary)


def _grab_single(source: str, t: float, dest: Path) -> bool:
    """单点原子抽帧：先写同目录临时 `.jpg` 再 `os.replace` 落盘，防半截 jpg 污染缓存。"""
    if dest.exists():
        return True
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp.{os.getpid()}.{threading.get_ident()}.jpg")
    try:
        subprocess.run(_build_single_cmd(source, t, tmp), check=False, capture_output=True)
        if tmp.exists() and tmp.stat().st_size > 0:
            os.replace(tmp, dest)
            return True
        return False
    except OSError:
        return False
    finally:
        tmp.unlink(missing_ok=True)


def _fill_slot_single(source: str, slot: ThumbSlot) -> None:
    """单点补抽一个槽并同步同槽的全部重合目标路径。"""
    existing = next((d for d in slot.dests if d.exists()), None)
    if existing is not None:
        for d in slot.dests:
            if not d.exists():
                _atomic_copy_jpg(existing, d)
        return
    primary = slot.dests[0]
    if _grab_single(source, slot.t, primary):
        for extra in slot.dests[1:]:
            _atomic_copy_jpg(primary, extra)


def _extract_thumb_batch(batch: ThumbBatch) -> None:
    """执行一个同源抽帧批次：单点直走 `_grab_single`，多点顺序解码，异常/缺帧单点回退。"""
    pending: list[ThumbSlot] = []
    for slot in batch.slots:
        existing = next((d for d in slot.dests if d.exists()), None)
        if existing is not None:
            for d in slot.dests:
                if not d.exists():
                    _atomic_copy_jpg(existing, d)
        else:
            pending.append(slot)

    if not pending:
        return
    if len(pending) == 1:
        _fill_slot_single(batch.source, pending[0])
        return

    eff_batch = ThumbBatch(batch.source, tuple(pending))
    tmp_parent = pending[0].dests[0].parent
    tmp_parent.mkdir(parents=True, exist_ok=True)
    t0 = pending[0].t
    rels = [max(0.0, s.t - t0) for s in pending]

    with tempfile.TemporaryDirectory(prefix=".thumb_batch_", dir=tmp_parent) as tmp_dir:
        out_pat = Path(tmp_dir) / "%04d.jpg"
        try:
            res = subprocess.run(
                _build_batch_cmd(eff_batch, out_pat),
                check=False, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            )
        except (subprocess.SubprocessError, OSError):
            res = None

        if res is not None and res.returncode == 0:
            pts_times = _parse_showinfo_pts(res.stderr)
            got_files = sorted(Path(tmp_dir).glob("*.jpg"))
            matched = _match_batch_outputs(rels, pts_times, got_files)
            for slot_idx, fp in matched.items():
                if fp.exists() and fp.stat().st_size > 0:
                    _publish_slot_file(fp, pending[slot_idx].dests)

    # 任何未落盘的槽（批抽异常、近 EOF 缺帧或 pts 失配）自动回退单点补抽，绝不静默丢帧或错位贴帧
    for slot in pending:
        if not all(d.exists() for d in slot.dests):
            _fill_slot_single(batch.source, slot)


def _frames(clip: dict, dest_dir: Path, tag: str) -> list[Path]:
    """抽三帧：进点、中间、出点（复用同源合批顺序解码，保持返回顺序与缓存契约不变）。

    三帧而不是一帧，是因为一个片段里镜头可能切换——只看中间帧会漏掉
    「前半段是对的人、后半段切走了」这种情况，而那正是要抓的错。
    """
    source_str, specs = _clip_thumb_specs(clip, dest_dir, tag)
    if not source_str:
        return []
    missing = [(source_str, t, p) for t, p in specs if not p.exists()]
    if missing:
        for batch in _plan_thumb_batches(missing, skip_existing=True):
            _extract_thumb_batch(batch)
    return [p for _, p in specs if p.exists()]


def _hhmmss(t: float) -> str:
    return f"{int(t) // 60:02d}:{int(t) % 60:02d}"


def _clip_ep(c: dict) -> str:
    """片段的集号标签。人审手工补的片段可能只有 source/start/dur
    （2026-08-18 复盘③：cover.py 裸取 c['season'] 崩过一次），缺键时用
    文件名兑底——这一页是给人看的，标签降级总比整页 KeyError 强。
    """
    if isinstance(c.get("season"), int) and isinstance(c.get("episode"), int):
        return f"S{c['season']:02d}E{c['episode']:02d}"
    if c.get("sp") and isinstance(c.get("episode"), int):
        return f"SP{c['episode']:02d}"                # SP 特典：season=None（ADR-0010）
    return Path(str(c.get("source", ""))).name or "?"


def get_patch_pool(episode: Path) -> str | None:
    """获取补丁池名称（若存在）。"""
    pool_path = episode / "04-patch" / "pool.json"
    if pool_path.exists():
        try:
            pdata = json.loads(pool_path.read_text(encoding="utf-8"))
            return pdata.get("pool")
        except Exception:
            pass
    return None


def is_patch_segment(seg: dict, patch_pool: str | None = None) -> bool:
    """判定是否为补丁段（Spec §4.4 闸 3）。

    段有 via="patch-rescue" ∪ 任一 clip 的 anime == 补丁池名（或以 -patch 结尾）。
    """
    if seg.get("via") == "patch-rescue":
        return True
    for c in seg.get("clips", []):
        a = c.get("anime")
        if a:
            if patch_pool and a == patch_pool:
                return True
            if a.endswith("-patch"):
                return True
    return False


_STATUS_LABELS: dict[str, str] = {
    "no_match": "无匹配",
    "short": "时长不足",
    "error": "异常",
}

CSS = """
:root {
  color-scheme: dark light;
  --bg: #14161a; --surface: #1b1e24; --surface-2: #22262f; --surface-bad: #2a1c1c;
  --border: #262a31; --text: #e6e8eb; --text-2: #a8aeb6; --text-3: #8b929c;
  --danger: #ff8a80; --danger-bg: rgba(255,138,128,.14);
  --warn: #fbbf24; --warn-bg: rgba(251,191,36,.14);
  --info: #7dd3fc; --info-bg: rgba(125,211,252,.13);
  --accent: #60a5fa; --accent-bg: rgba(96,165,250,.18);
  --shadow: 0 4px 14px rgba(0,0,0,.24);
  --ease: cubic-bezier(.22,1,.36,1);
  --dur-press: 90ms; --dur-fast: 140ms; --dur-base: 220ms;
}
@media (prefers-color-scheme: light) {
  :root {
    --bg: #ffffff; --surface: #f5f6f8; --surface-2: #ebedf0; --surface-bad: #fff1f0;
    --border: #e3e6ea; --text: #1a1c20; --text-2: #4a515d; --text-3: #5f6672;
    --danger: #c62828; --danger-bg: rgba(198,40,40,.10);
    --warn: #9a5b00; --warn-bg: rgba(180,105,0,.11);
    --info: #0369a1; --info-bg: rgba(3,105,161,.10);
    --accent: #1d4ed8; --accent-bg: rgba(29,78,216,.11);
    --shadow: 0 4px 14px rgba(15,23,42,.08);
  }
}
html { scroll-behavior: smooth; }
body { margin:0; padding:24px; background:var(--bg); color:var(--text);
       font:15px/1.6 -apple-system,"PingFang SC",sans-serif; }
h1 { font-size:20px; margin:0 0 4px; letter-spacing:-.01em; }
.meta { color:var(--text-3); font-size:13px; margin-bottom:16px; }
.flt-r { position:absolute; opacity:0; pointer-events:none; }
.topbar { position:sticky; top:0; z-index:10; display:flex; flex-wrap:wrap; align-items:center;
          gap:10px 14px; padding:10px 14px; margin:0 -14px 18px;
          background:color-mix(in srgb, var(--bg) 88%, transparent);
          backdrop-filter:blur(12px); -webkit-backdrop-filter:blur(12px);
          border-bottom:1px solid var(--border); }
.seg-ctl { display:inline-flex; gap:2px; padding:2px; border-radius:8px;
           background:var(--surface); border:1px solid var(--border); }
.seg-ctl label { cursor:pointer; font-size:12.5px; padding:4px 10px; border-radius:6px;
                 color:var(--text-2); user-select:none;
                 transition:background var(--dur-fast) var(--ease), color var(--dur-fast) var(--ease), transform var(--dur-press) var(--ease); }
.seg-ctl label:hover { color:var(--text); }
.seg-ctl label:active { transform:scale(.97); }
#flt-all:checked ~ .topbar label[for="flt-all"],
#flt-attn:checked ~ .topbar label[for="flt-attn"] {
  background:var(--accent-bg); color:var(--accent); font-weight:600;
}
#flt-all:focus-visible ~ .topbar label[for="flt-all"],
#flt-attn:focus-visible ~ .topbar label[for="flt-attn"] {
  outline:2px solid var(--accent); outline-offset:1px;
}
#flt-attn:checked ~ .seg:not(.attn) { display:none; }
.jump-bar { display:flex; flex-wrap:wrap; align-items:center; gap:6px; font-size:12px; color:var(--text-3); }
.jump-chip { display:inline-block; padding:2px 8px; border-radius:999px; text-decoration:none;
             font-variant-numeric:tabular-nums; font-weight:500;
             background:var(--warn-bg); color:var(--warn);
             transition:transform var(--dur-fast) var(--ease), background var(--dur-fast) var(--ease), opacity var(--dur-fast) var(--ease); }
.jump-chip.is-bad { background:var(--danger-bg); color:var(--danger); }
.jump-chip:hover { opacity:.88; transform:translateY(-1px); }
.jump-chip:active { transform:scale(.96); transition-duration:var(--dur-press); }
.jump-chip:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
.all-ok { font-size:12.5px; color:var(--text-3); }
.seg { border-top:1px solid var(--border); padding:18px 0; scroll-margin-top:68px;
       content-visibility:auto; contain-intrinsic-size:auto 240px; }
.seg.bad { background:var(--surface-bad); border-radius:10px; padding:18px 14px; margin:8px 0; border-top-color:transparent; }
.seg:target { animation:seg-hit 1.1s var(--ease); }
@keyframes seg-hit {
  0% { box-shadow:0 0 0 2px var(--accent); background:var(--accent-bg); border-radius:10px; }
  100% { box-shadow:0 0 0 0 transparent; }
}
.seg-head { display:flex; align-items:flex-start; justify-content:space-between; gap:12px; flex-wrap:wrap; }
.say { font-size:16px; margin:0 0 4px; flex:1 1 360px; }
.no { display:inline-block; min-width:56px; color:var(--text-3); font-variant-numeric:tabular-nums; font-weight:500; }
.aud { height:30px; max-width:260px; flex:0 0 auto; border-radius:6px; }
.aud:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
.q { color:var(--text-3); font-size:13px; margin-bottom:12px; display:flex; flex-wrap:wrap; align-items:center; gap:4px 8px; }
.q b { color:var(--text); font-weight:500; }
.clip { display:flex; gap:14px; align-items:flex-start; margin:12px 0 0 56px; }
.shots { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:6px; flex:1 1 0; max-width:618px; min-width:0; }
.shots img { width:100%; height:auto; aspect-ratio:16/9; object-fit:cover; border-radius:6px;
             background:var(--surface); border:1px solid color-mix(in srgb, var(--border) 80%, transparent);
             box-sizing:border-box; display:block;
             transition:border-color var(--dur-fast) var(--ease), box-shadow var(--dur-base) var(--ease); }
.shots img:hover { border-color:color-mix(in srgb, var(--accent) 55%, var(--border)); box-shadow:var(--shadow); }
.shot-empty { grid-column:1 / -1; padding:18px 14px; border-radius:6px; font-size:12.5px;
              background:var(--surface); border:1px dashed var(--border); color:var(--text-3); text-align:center; }
.side { font-size:13px; color:var(--text-2); flex:0 1 280px; min-width:180px; }
.side .line { color:var(--text); margin-bottom:4px; }
.side .n { color:var(--text-3); font-variant-numeric:tabular-nums; }
.flag { color:var(--danger); font-weight:600; }
.badge { display:inline-block; padding:1px 7px; border-radius:999px; font-size:12px; font-weight:600; line-height:1.5; }
.badge--danger { background:var(--danger-bg); color:var(--danger); }
.badge--warn { background:var(--warn-bg); color:var(--warn); }
.badge--info { background:var(--info-bg); color:var(--info); }
@media (max-width:1100px) {
  .clip { flex-direction:column; margin-left:0; }
  .shots { max-width:none; width:100%; }
  .side { flex-basis:auto; width:100%; }
}
@media (max-width:600px) {
  body { padding:14px; }
  .shots { gap:4px; }
}
@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior:auto; }
  .seg:target { animation:none; outline:2px solid var(--accent); outline-offset:2px; border-radius:10px; }
  .seg-ctl label, .jump-chip, .shots img { transition:none; }
  .seg-ctl label:active, .jump-chip:hover, .jump-chip:active { transform:none; }
}
"""


def _needs_attention(
    s: dict,
    audio_seg: dict | None,
    manifest_present: bool,
    patch_pool: str | None,
) -> tuple[bool, bool]:
    """返回 (是否需注意, 是否阻断级)。供顶部筛选与跳转条使用。"""
    is_bad = s["status"] not in ("ok", "ok_extended")
    if is_bad:
        return True, True
    align_bad = False
    if not manifest_present or audio_seg is None:
        align_bad = True
    else:
        got = sum(c["dur"] + c.get("extend", 0.0) for c in s.get("clips") or [])
        if abs(got - audio_seg["duration"]) > SEG_TOL:
            align_bad = True
    if align_bad:
        return True, True
    if (
        s["status"] == "ok_extended"
        or is_patch_segment(s, patch_pool)
        or s.get("ep_fell_back")
        or s.get("filter_fell_back")
        or any(c.get("presence") == 0.0 for c in s.get("clips") or [])
    ):
        return True, False
    return False, False


def build(episode: Path) -> Path:
    src = episode / "04-clips.json"
    if not src.exists():
        raise SystemExit(f"FAIL 缺 {src}，先跑 `python -m pipeline.clips {episode}`")
    data = json.loads(src.read_text(encoding="utf-8"))
    segs = data["segments"]

    manifest_path = episode / "03-audio" / "manifest.json"
    manifest_present = manifest_path.exists()
    audio_by_index = {}
    if manifest_present:
        audio = json.loads(manifest_path.read_text(encoding="utf-8"))["segments"]
        audio_by_index = {a["index"]: a for a in audio}

    shots_dir = episode / "04-thumbs"
    shots_dir.mkdir(exist_ok=True)

    jobs = [(s, c, n) for s in segs for n, c in enumerate(s["clips"])]
    fp_cache: dict[str, tuple[int, int] | None] = {}
    job_specs: dict[tuple[int, int], list[Path]] = {}
    missing_tasks: list[tuple[str, float, Path]] = []
    for s, c, n in jobs:
        tag = f"s{s['index']:02d}c{n}"
        source_str, specs = _clip_thumb_specs(c, shots_dir, tag, fp_cache=fp_cache)
        job_specs[(s["index"], n)] = [p for _, p in specs]
        if source_str:
            for t, p in specs:
                if not p.exists():
                    missing_tasks.append((source_str, t, p))

    batches = _plan_thumb_batches(missing_tasks, skip_existing=True)
    if batches:
        with ThreadPoolExecutor(max_workers=REVIEW_WORKERS) as pool:
            list(pool.map(_extract_thumb_batch, batches))

    fmap = {
        key: [p for p in paths_list if p.exists()]
        for key, paths_list in job_specs.items()
    }

    patch_pool = get_patch_pool(episode)
    attn_map = {
        s["index"]: _needs_attention(s, audio_by_index.get(s["index"]), manifest_present, patch_pool)
        for s in segs
    }
    attn_segs = [s for s in segs if attn_map[s["index"]][0]]
    bad = [s for s in segs if s["status"] not in ("ok", "ok_extended")]
    still_seg_cnt = sum(1 for s in segs if any(is_still_clip(c) for c in (s.get("clips") or [])))
    motion_seg_cnt = len(_motion_seg_set(data))
    gen_at = datetime.now().strftime("%Y-%m-%d %H:%M")

    body = [
        f"<h1>{html.escape(episode.name)}　审片页</h1>",
        f'<div class="meta">{len(segs)} 段 · '
        f'{sum(len(s["clips"]) for s in segs)} 片段 · '
        f'{data["total_duration"]:.1f}s · 生成于 {gen_at}'
        + (f' · <span class="badge badge--danger">{len(bad)} 段阻断</span>' if bad else "")
        + (f' · <span class="badge badge--warn">{len(attn_segs)} 段需注意</span>' if attn_segs and len(attn_segs) != len(bad) else "")
        + (f' · <span class="badge badge--info">静图 {still_seg_cnt} 段</span>' if still_seg_cnt else "")
        + (f' · <span class="badge badge--info">动效 {motion_seg_cnt} 段</span>' if motion_seg_cnt else "")
        + "<br>看画面对不对得上上方这句口播。不对就报段号，别的不用管。</div>",
    ]

    if attn_segs:
        chips = "".join(
            f'<a class="jump-chip{" is-bad" if attn_map[s["index"]][1] else ""}" '
            f'href="#seg-{s["index"]}">段 {s["index"]}</a>'
            for s in attn_segs
        )
        body.append(
            '<input type="radio" name="flt" id="flt-all" class="flt-r" checked>'
            '<input type="radio" name="flt" id="flt-attn" class="flt-r">'
            '<div class="topbar">'
            f'<div class="seg-ctl" role="group" aria-label="段落筛选">'
            f'<label for="flt-all">全部 ({len(segs)})</label>'
            f'<label for="flt-attn">仅需注意 ({len(attn_segs)})</label>'
            f'</div>'
            f'<div class="jump-bar"><span>快速跳转</span>{chips}</div>'
            '</div>'
        )
    else:
        body.append(
            f'<div class="topbar"><span class="all-ok">全部 {len(segs)} 段无机器告警，请按顺序抽检画面与口播。</span></div>'
        )

    for s in segs:
        # ok_extended（锚点段尾帧定格补足）不是阻断项，但要显眼地标出来：
        # 定格的几秒人必须亲眼看一眼
        is_attn, _is_blocking = attn_map[s["index"]]
        cls_parts = ["seg"]
        if s["status"] not in ("ok", "ok_extended"):
            cls_parts.append("bad")
        if is_attn:
            cls_parts.append("attn")
        body.append(f'<div id="seg-{s["index"]}" class="{" ".join(cls_parts)}">')
        audio_seg = audio_by_index.get(s["index"])
        audio_html = ""
        if audio_seg and audio_seg.get("file"):
            audio_html = (
                f'<audio class="aud" controls preload="none" '
                f'src="03-audio/{html.escape(str(audio_seg["file"]))}"></audio>'
            )
        body.append(
            f'<div class="seg-head">'
            f'<div class="say"><span class="no">段 {s["index"]}</span>'
            f'{html.escape(s["text"])}</div>{audio_html}</div>'
        )
        if s["status"] == "ok_extended":
            ext = sum(c.get("extend", 0.0) for c in s["clips"])
            note = f'<span class="badge badge--warn">尾帧定格 +{ext:.1f}s</span>'
        elif s["status"] == "ok":
            note = ""
        else:
            st_raw = str(s["status"])
            st_lbl = _STATUS_LABELS.get(st_raw, st_raw)
            note = f'<span class="badge badge--danger">{html.escape(st_lbl)}</span>'

        patch_tag = ""
        if is_patch_segment(s, patch_pool):
            patch_tag = '<span class="badge badge--warn">补丁·必审</span>'

        # **通道要标出来。** 画面通道的分数和台词通道的不是一个量，
        # 人扫这一页时若不知道某段走的是哪条，会拿一列数横着比。
        # 角色过滤退回也要标：它说明那一段的过滤没起作用，画面里未必有那个人。
        chan = ""
        if s.get("channel") == "anchor":
            # 多锚点蒙太奇（2026-09-07）把整列锚点都亮出来
            raws = ([a["raw"] for a in s["anchors"] if a] if s.get("anchors")
                    else [(s.get("anchor") or {}).get("raw", "")])
            chan = f'<span class="badge badge--info">锚点 {html.escape(" / ".join(raws))}</span>'
        elif s.get("channel") == "scene":
            chan = '<span class="badge badge--info">画面通道</span>'
        elif s.get("person"):
            chan = f'<span>人物 <b>{html.escape(s["person"])}</b></span>'
            if s.get("filter_fell_back"):
                chan += '<span class="badge badge--warn">过滤为空→退回，画面里未必有他</span>'
        # 集号与降级链要显示出来：集级没命中掉到季内/全空间 = 集号或查询
        # 写得不稳，是回去改稿的信号（ADR-0004）；没写集字段的段不显示。
        align_txt = _align_txt(s, audio_seg, manifest_present)
        body.append(
            f'<div class="q"><span class="no"></span>'
            f'<span>查询 <b>{html.escape(s.get("used_query") or "—")}</b></span>'
            f'<span>{s["duration"]:.1f}s</span>{note}{patch_tag}{chan}{_ep_label(s)}{align_txt}</div>'
        )
        if not s["clips"]:
            # render 对非 ok 段直接 SystemExit 拒渲（没有降级方案，S6：文案必须
            # 反映实际行为）——看到这条就该去补锚点或改稿，不是放过
            body.append('<div class="clip"><div class="side flag">'
                        '无匹配，渲染会拒绝启动（先补锚点或改稿）</div></div>')
        for n, c in enumerate(s["clips"]):
            frame_list = fmap.get((s["index"], n), [])
            if frame_list:
                imgs = "".join(
                    f'<img src="04-thumbs/{html.escape(p.name)}" width="{THUMB_W}" height="225" '
                    f'decoding="async" loading="lazy" alt="段 {s["index"]} 片段 {n + 1} 帧 {fi + 1}">'
                    for fi, p in enumerate(frame_list)
                )
            else:
                imgs = '<div class="shot-empty">未能抽出缩略图（请核对片源路径与时间码）</div>'
            # 在场分显示出来（ADR-0004）：0.000 = 未检出，这段画面里未必有那个人，
            # 垫底是排片时故意放的；它只在同段落内跟别的候选比过，别拿它跟别的段横比。
            # score 为 None = 人手工指定/覆盖的片段（05 人审改画面），标「手工」，不做分数横比。
            score_txt = f"{c['score']:.3f}" if c.get("score") is not None else "手工"
            body.append(
                f'<div class="clip"><div class="shots">{imgs}</div>'
                f'<div class="side"><div class="line">'
                f'{html.escape(c.get("line") or "（无台词）")}</div>'
                f'<div class="n">{html.escape(_clip_ep(c))} '
                f'{_hhmmss(c["start"])} · {c["dur"]:.1f}s · {score_txt}'
                f'{_presence_txt(c.get("presence"))}{_clip_media_badge(c)}</div>'
                f'</div></div>')
        body.append("</div>")

    dest = episode / "04-review.html"
    dest.write_text(
        f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{html.escape(episode.name)} 审片页</title>"
        f"<style>{CSS}</style></head><body>" + "".join(body) + "</body></html>",
        encoding="utf-8")
    return dest


def _read_all(f: BinaryIO) -> bytes:
    """从已打开的二进制文件描述符读取全部字节（Spec 3 §4.5 S3-R9a 测试缝）。"""
    return f.read()


def approve(
    episode: Path,
    confirm_patch: bool = False,
    expect: tuple[int, int] | None = None,
) -> Path:
    """人看过了，存成 approved 版。渲染只吃这个文件。

    **必须是显式动作。** 让 clips.py 自动写 approved 是最省事的做法，
    也正是这一关形同虚设的原因——本期就是这么跳过去的。

    **也是段级不变量的第一道闸（B4）。** 人审在这一步之前可能直接改过
    `04-clips.json` 的 start/dur，机器生成时保证的「Σclip.dur == 配音时长」
    不会自动重新成立——这里补验，不通过就不许拷成 approved 版。
    """
    src, dest = episode / "04-clips.json", episode / "04-clips.approved.json"
    if not src.exists():
        raise SystemExit(f"FAIL 缺 {src}")
    manifest_path = episode / "03-audio" / "manifest.json"
    if not manifest_path.exists():
        raise SystemExit(f"FAIL 缺 {manifest_path}，approve 前必须能校验段级时长不变量")
    # D74④：没有审看页就批准 = 排片没过人眼（2026-07-29 检索直出那次的复发）。三次复现都是 agent
    # 只跑 clips、跳过 review。只拦「不存在」；页面比排片旧只警告——人在 05 原地改完排片直接批是常态，
    # 为此重抽帧不值得。闸放在批准动作上、不进 approvals._gate_valid：已批过的老期不翻案
    page = episode / "04-review.html"
    if not page.exists():
        raise SystemExit(f"FAIL 还没有审看页 {page.name}，不许 approve：先跑 python -m pipeline.review {episode} "
                         "出页、人看过再批")
    if page.stat().st_mtime_ns < src.stat().st_mtime_ns:
        print(f"WARN {page.name} 比 04-clips.json 旧：排片在出页之后改过，页上看到的不是最新画面", file=sys.stderr)

    raw_bytes: bytes | None = None
    st1: os.stat_result | None = None
    if expect is None:
        data = json.loads(src.read_text(encoding="utf-8"))
    else:
        if len(expect) != 2 or expect[0] is None or expect[1] is None:
            raise SystemExit(2)
        exp_size, exp_mtime_ns = int(expect[0]), int(expect[1])
        with open(src, "rb") as f:
            st1 = os.fstat(f.fileno())
            if (st1.st_size, st1.st_mtime_ns) != (exp_size, exp_mtime_ns):
                raise SystemExit(
                    f"FAIL 04-clips.json 已不是审阅时的版本"
                    f"（期望 size={exp_size}, mtime_ns={exp_mtime_ns}；"
                    f"实际 size={st1.st_size}, mtime_ns={st1.st_mtime_ns}），未写批准文件"
                )
            raw_bytes = _read_all(f)
            st2 = os.fstat(f.fileno())
            if (
                (st2.st_size, st2.st_mtime_ns, st2.st_ctime_ns)
                != (st1.st_size, st1.st_mtime_ns, st1.st_ctime_ns)
                or len(raw_bytes) != st1.st_size
            ):
                raise SystemExit("FAIL 04-clips.json 在读取期间被改写，未写批准文件")
        data = json.loads(raw_bytes.decode("utf-8"))

    audio = json.loads(manifest_path.read_text(encoding="utf-8"))["segments"]
    violations = verify_alignment(data["segments"], audio)
    if violations:
        raise SystemExit(
            "FAIL 段级时长不对齐，不许 approve：\n  " + "\n  ".join(violations) +
            f"\n     人审改过画面（start/source）？先跑 "
            f"python -m pipeline.clips {episode} --refit 重排版再 approve")

    # 补丁段二次确认闸（Spec §4.4 闸 3 & §5）：
    # 仅当存在补丁段（via="patch-rescue" ∪ 任一 clip 的 anime == 补丁池名）才触发
    patch_segs = patch_segment_indices(episode, data)
    if patch_segs and not confirm_patch:
        seg_nums = ", ".join(str(i) for i in patch_segs)
        if not _interactive():
            # 没有终端可作答（桌面端按钮、agent 作业）：此前照样调 input()，读到 EOF 裸抛 EOFError
            #（2026-10-13《束胸力学》桌面端批准 05 时崩）。说清楚这一关怎么过，不替人确认。
            raise SystemExit(
                f"FAIL 本期有 {len(patch_segs)} 个补丁段（段号：{seg_nums}），批准前需人逐段核对后确认。\n"
                f"     桌面端点「批准」时会弹确认框；终端里核对完加 --confirm-patch 再批准")
        prompt = (
            f"[*] 本期包含 {len(patch_segs)} 个补丁段（段号：{seg_nums}），"
            f"确认已人工核对完毕并批准？[y/N]: "
        )
        print(prompt, end="", flush=True)
        try:
            ans = input("")
        except (EOFError, KeyboardInterrupt):
            raise SystemExit("\nFAIL 已取消 approve：存在未人工核对的补丁段")
        if ans.strip().lower() not in ("y", "yes"):
            raise SystemExit("FAIL 已取消 approve：存在未人工核对的补丁段")

    if expect is None:
        shutil.copy2(src, dest)
    else:
        assert raw_bytes is not None and st1 is not None
        tmp = dest.with_name(f".{dest.name}.tmp.{os.getpid()}")
        try:
            tmp.write_bytes(raw_bytes)
            os.utime(tmp, ns=(st1.st_atime_ns, st1.st_mtime_ns))
            os.replace(tmp, dest)
        except Exception:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
            raise
    return dest


def _interactive() -> bool:
    """有没有人在终端前可以回答 y/N（测试缝）。"""
    return sys.stdin.isatty()


def patch_segment_indices(episode: Path, data: dict | None = None) -> list[int]:
    """本期排片里的补丁段段号（Spec §4.4 闸 3 的判据）。`data` 不给就读 04-clips.json（纯读）。"""
    if data is None:
        src = episode / "04-clips.json"
        if not src.exists():
            raise SystemExit(f"FAIL 缺 {src}")
        data = json.loads(src.read_text(encoding="utf-8"))
    pool = get_patch_pool(episode)
    return [int(s["index"]) for s in data["segments"] if is_patch_segment(s, pool)]


def main() -> int:
    ap = argparse.ArgumentParser(description="第 05 步：出抽检页 / 批准排片")
    ap.add_argument("episode", type=Path)
    ap.add_argument("--approve", action="store_true", help="批准当前排片，渲染才能开始")
    ap.add_argument("--confirm-patch", action="store_true", help="显式确认并跳过补丁段人工二次确认提示")
    ap.add_argument("--expect-size", type=int, default=None, help="期望的 04-clips.json 字节数（须与 --expect-mtime-ns 同时给）")
    ap.add_argument("--expect-mtime-ns", type=int, default=None, help="期望的 04-clips.json mtime_ns（须与 --expect-size 同时给）")
    ap.add_argument("--patch-segments", action="store_true",
                    help="只读：打印本期补丁段段号 JSON（桌面端批准前据此弹确认框），不写任何文件")
    a = ap.parse_args()
    if (a.expect_size is None) != (a.expect_mtime_ns is None):
        ap.error("--expect-size 与 --expect-mtime-ns 必须同时提供或同时省略")
    paths.require_data()

    if a.patch_segments:
        if a.approve:
            ap.error("--patch-segments 是只读查询，不能与 --approve 同用")
        print(json.dumps({"patch_segments": patch_segment_indices(a.episode)}))
        return 0

    if a.approve:
        expect_pair = (
            (a.expect_size, a.expect_mtime_ns)
            if a.expect_size is not None and a.expect_mtime_ns is not None
            else None
        )
        print(f"已批准 → {approve(a.episode, confirm_patch=a.confirm_patch, expect=expect_pair)}")
        return 0

    dest = build(a.episode)
    n = dest.read_text(encoding="utf-8").count('src="04-thumbs/')
    print(f"{n} 张缩略图 → {dest}\n"
          f"  open '{dest}'\n"
          f"  看完没问题：python -m pipeline.review {a.episode} --approve")
    try:
        clips_data = json.loads((a.episode / "04-clips.json").read_text(encoding="utf-8"))
        motion_block = format_motion_candidates(scan_motion_candidates(clips_data, a.episode))
        if motion_block:
            print(motion_block)
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        print(f"WARN 动效候选扫描失败（已跳过）：{exc}", file=sys.stderr)
    return 0


# 跨模块公开契约（供 status.py / recheck.py 复用）
clean_seg_label = _clean_seg_label
extract_frames = _frames


if __name__ == "__main__":
    raise SystemExit(main())
