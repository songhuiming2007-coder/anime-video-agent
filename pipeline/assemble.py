"""企划总装：各卷成片 → 合集成片（D81 D，`docs/dev/plans/2026-10-12-project-layer-spec.md` §10）。

把 EGOIST 典藏版的 `assemble.sh` 泛化成工序：部件清单从卷表读，流参数跟随第一卷，不再写死。
步骤与 `assemble.sh` 一一对应：前置检查 → 删减清单/截断点 → 过场卡 → 截尾/中段切除 → 参数自检 → concat → 自证 → 账本 → qc。

卷表「片尾」之外的人定刀口（中段切除 [t0,t1)、定点截尾）写在合集期目录的 `cuts.json`，形状与语义见
`_load_cuts` docstring；定点截尾与 `余韵N秒` 取严（小者），中段切除在截尾后剩余区间内生效、
缝口淡出淡入可配（默认 0.5s，常用 0.5–1s）。多段保留窗口重编码拼接（流拷贝跨不过切口）；
仍是单段前缀的走原 trim_argv 路径，`完整保留` 且无删减的卷照原样 `-c copy`。

带着 EGOIST 的三条教训（`assemble.sh` 文件头原则 1–4）：
1. 绝不重配 TTS、绝不重渲分期主体：`余韵N秒` 的卷只截尾 + 淡出（必须重编码），`完整保留` 的卷原样 `-c copy`；
2. 截断点 = `music.build_timeline` 的旁白终点 + 卷表余韵秒数，不写预测值（二期预测值差 44 秒）；
3. 每个部件的流签名必须与基准逐项相等，否则 `concat -c copy` 会静默损坏音频；
4. 总装后自证：总长 = 部件之和、全片解码零报错（流拷贝拼错不报错，只在播放时炸）。

用法：python -m pipeline.assemble <企划目录> [--out <目录>] [--replace]
  默认输出到卷表 `合集:` 指向的成员；已有 05-final.mp4 必须带 --replace 才覆盖（不留底）。
退出码：0 = 完成且 qc 通过（qc 的退出码透传）；1 = 签名不一致 / 自证失败 / 输入在总装期间变了 / ffmpeg 失败；
2 = 前置检查不过（在任何 ffmpeg 与任何文件创建之前）；3 = 另一个总装正持有输出目录的锁。
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
import fcntl
import functools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Callable

from . import ffmpeg_env, paths
from . import project as project_mod

# 取值全部来自 EGOIST 典藏版已交付的 assemble.sh（验收要求与典藏版逐项一致，改了就对不上）
CARD_SECONDS = 3                    # `CARD_DUR=3`
CARD_FADE_S = 0.5                   # 过场卡 `fade=t=in:st=0:d=0.5` / `fade=t=out:…:d=0.5`
TRIM_FADE_S = 1.0                   # `FADE=1.0`：截断点前音画淡出
CUTS_FILE = "cuts.json"             # 合集期目录的人定删减清单（_load_cuts 的形状与语义）
SEAM_FADE_S = 0.5                   # 切口淡出/淡入默认秒数（删减清单可用 seam_fade_s 覆盖，常用 0.5–1）
SEAM_FADE_MAX_S = 10.0              # 形状检查上限：更长的「淡入淡出」多半不是缝口参数
SHORT_REMAIN_WARN_S = 30.0          # 切后剩余短于此值给警告（多半是人定刀口写错位数）
TRIM_VIDEO_ARGS = ("-c:v", "libx264", "-preset", "medium", "-crf", "18")
TRIM_AUDIO_BITRATE = "192k"
TRIM_AUDIO_ARGS = ("-c:a", "aac", "-b:a", TRIM_AUDIO_BITRATE)
# 多卷并发限流（Perf v2 P5）：render.py 实测（3d4ddff）表明 Apple Silicon 并发多路 VT 争抢单媒体引擎会反降速，
# 限 2 路 VT 兼顾双编码通道与稳态吞吐；纯软件编码按 CPU 半核封顶 4 路，留足系统核余量。
ASSEMBLE_VT_WORKERS = 2
ASSEMBLE_SW_WORKERS = min(4, max(1, (os.cpu_count() or 4) // 2))
# h264_videotoolbox 实测可 100% 对齐 signature() 的 profile / level 集合：
# Apple Silicon 实测 Extended 直接报 Invalid Profile/Level，Constrained High 产出 High 必炸自检，
# Level 1.3 在 Baseline 下报 -12902、Constrained Baseline 下静默升至 30，均排除在外由 libx264 承接。
_VT_PROFILE_MAP = {
    "High": "high",
    "Main": "main",
    "Baseline": "baseline",
    "Constrained Baseline": "constrained_baseline",
}
_VT_LEVELS = frozenset({30, 31, 32, 40, 41, 42, 50, 51, 52})
_X264_PROFILE_MAP = {
    "High": "high",
    "Main": "main",
    "Baseline": "baseline",
    "Constrained Baseline": "baseline",
}
COLOR_RANGE = "tv"                  # `-color_range tv`（不在签名字段里，照脚本原值）
DURATION_TOLERANCE_S = 0.1          # 自证「总长 = 部件之和」的容差（`$GOT-$SUM<0.1`），也是验收的时长差上限
ASSEMBLE_FREE_FACTOR = 2.0          # 输出 ≈ 部件之和，截尾件 ≤ 部件之和：两者相加 ≤ 2 倍（EGOIST 实测 1.66 / 1.82 GB）
SMART_SPLICE_MIN_S = 20.0           # 保留时长 ≥ 此阈值时走关键帧局部重编（短于它或短夹具仍走全重编）
CHAPTERS_TXT = "07-chapters.txt"

# 流签名字段：与 assemble.sh 的 stream_sig() 同一组
SIG_FIELDS = ("codec_type", "codec_name", "profile", "level", "pix_fmt", "width", "height", "r_frame_rate",
              "channels", "channel_layout", "sample_rate")

FINAL = "05-final.mp4"
COVER = "08-cover.jpg"
SCRIPT = "02-script.md"
MANIFEST = ("03-audio", "manifest.json")
LEDGER = "04-assembly.json"
LOCK = ("_agent", "assemble.lock")
TMP_FINAL = ".05-final.assembling.mp4"

Runner = Callable[..., subprocess.CompletedProcess]


def default_runner(argv: list[str], *, capture: bool = True) -> subprocess.CompletedProcess:
    """一律 argv、不经 shell（spec §10.3 ⑦）。"""
    return subprocess.run(argv, capture_output=capture, text=True, check=False)


class _CancelableRunner:
    """默认运行路径的进程追踪包装器：cancel_ev 置位时主动 terminate 兄弟 ffmpeg 子进程。"""

    def __init__(self, cancel_ev: threading.Event) -> None:
        self.cancel_ev = cancel_ev
        self._lock = threading.Lock()
        self._procs: set[subprocess.Popen] = set()

    def __call__(self, argv: list[str], *, capture: bool = True) -> subprocess.CompletedProcess:
        with self._lock:
            if self.cancel_ev.is_set():
                return subprocess.CompletedProcess(argv, -15, "", "cancelled")
            pipe = subprocess.PIPE if capture else None
            proc = subprocess.Popen(argv, stdout=pipe, stderr=pipe, text=True)
            self._procs.add(proc)
        try:
            stdout, stderr = proc.communicate()
            return subprocess.CompletedProcess(argv, proc.returncode, stdout or "", stderr or "")
        finally:
            with self._lock:
                self._procs.discard(proc)

    def abort(self) -> None:
        self.cancel_ev.set()
        with self._lock:
            procs = list(self._procs)
        for proc in procs:
            try:
                proc.terminate()
            except OSError:
                pass


class AssembleError(Exception):
    def __init__(self, code: int, msg: str) -> None:
        super().__init__(msg)
        self.code = code


@dataclass
class Part:
    seq: int
    name: str                 # 卷目录名
    member: Path              # 成员目录（字面路径）
    final: Path               # resolve 后的 05-final.mp4
    cover: Path               # resolve 后的 08-cover.jpg
    tail_s: int | None        # None = 完整保留
    vo_end: float | None = None
    cut: str | None = None    # 截断点（两位小数的字符串，与 assemble.sh 的 printf "%.2f" 同形）
    kept: list[tuple[float, float]] | None = None   # 多段保留窗口（成片时间轴）：None=非中段切除路径
    tail_cut: bool = False    # 片尾被截（余韵 / 定点）：kept 末段收尾要补 TRIM_FADE_S 淡出
    seam: float = SEAM_FADE_S
    note: str | None = None   # 人定刀口描述（卡面与日志展示；纯余韵截尾为 None，走既有文案）


@dataclass
class Plan:
    project_dir: Path
    project_name: str
    out_dir: Path             # resolve 后
    target: Path              # out_dir / 05-final.mp4
    replace: bool
    target_exists: bool
    parts: list[Part] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- 前置检查（不跑 ffmpeg、不建任何文件）


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _member_file(member: Path, *rel: str) -> Path:
    """成员目录里的部件文件：必须存在，且 resolve 后落在成员目录的 resolve() 之内（成员可以是软链卷）。"""
    p = member.joinpath(*rel)
    if not p.is_file():
        raise AssembleError(2, f"缺 {member.name}/{'/'.join(rel)}")
    real, root = p.resolve(), member.resolve()
    if not _inside(real, root):
        raise AssembleError(2, f"{member.name}/{'/'.join(rel)} 指向成员目录之外（{real}），拒绝")
    return real


def _load_cuts(path: Path) -> dict[str, dict]:
    """删减清单（合集期目录 `cuts.json`）：按卷目录名给人定刀口，形状错一律退 2。

    ```
    {"seam_fade_s": 0.5,                          # 可选：缝口淡出/淡入秒数，默认 SEAM_FADE_S
     "volumes": {"02-…": {"tail_at": 1902.0},     #   定点截尾（成片时间轴绝对秒数）
                 "03-…": {"remove": [[t0, t1],  #   中段切除 [t0,t1)，可多段
                                       …], "seam_fade_s": 0.5}}}
    ```

    返回以 name_key(卷目录名) 为键的 spec 表；`_` 前缀键当注释忽略，其余未知键报错（防笔误）。
    窗口重叠 / 倒序 / 非数字在这里拦；越界、与余韵截尾的关系依赖成片时间轴，在 _apply_cuts 里查。
    """
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AssembleError(2, f"{CUTS_FILE} 读不了或不是合法 JSON：{exc}") from None
    if not isinstance(doc, dict):
        raise AssembleError(2, f"{CUTS_FILE} 顶层须为对象")

    def num(v: object, what: str) -> float:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise AssembleError(2, f"{CUTS_FILE}：{what} 须为数字，实为 {v!r}")
        return float(v)

    def seam_of(v: object, what: str) -> float:
        s = num(v, what)
        if not 0 < s <= SEAM_FADE_MAX_S:
            raise AssembleError(2, f"{CUTS_FILE}：{what} 须在 (0, {SEAM_FADE_MAX_S:g}] 秒，实为 {s:g}")
        return s

    bad_top = set(doc) - {"seam_fade_s", "volumes"} - {k for k in doc if k.startswith("_")}
    if bad_top:
        raise AssembleError(2, f"{CUTS_FILE}：未知顶层键 {sorted(bad_top)}（注释请用 `_` 前缀键）")
    default_seam = seam_of(doc["seam_fade_s"], "seam_fade_s") if "seam_fade_s" in doc else SEAM_FADE_S
    vols = doc.get("volumes", {})
    if not isinstance(vols, dict):
        raise AssembleError(2, f"{CUTS_FILE}：`volumes` 须为对象（键 = 卷目录名）")
    specs: dict[str, dict] = {}
    for name, spec in vols.items():
        key = project_mod.name_key(name)
        if key in specs:
            raise AssembleError(2, f"{CUTS_FILE}：卷 {name!r} 出现两次（大小写 / Unicode 规范化后相同）")
        if not isinstance(spec, dict):
            raise AssembleError(2, f"{CUTS_FILE}：{name!r} 的条目须为对象")
        bad = set(spec) - {"remove", "tail_at", "seam_fade_s"} - {k for k in spec if k.startswith("_")}
        if bad:
            raise AssembleError(2, f"{CUTS_FILE}：{name!r} 的条目有未知键 {sorted(bad)}")
        out = {"dir": name, "remove": [], "tail_at": None,
               "seam": seam_of(spec["seam_fade_s"], f"{name!r}.seam_fade_s") if "seam_fade_s" in spec else default_seam}
        removes = spec.get("remove", [])
        if not isinstance(removes, list):
            raise AssembleError(2, f"{CUTS_FILE}：{name!r} 的 remove 须为窗口列表 [[t0, t1], …]")
        for w in removes:
            if not isinstance(w, list) or len(w) != 2:
                raise AssembleError(2, f"{CUTS_FILE}：{name!r} 的 remove 窗口须为 [t0, t1] 两元素，实为 {w!r}")
            t0, t1 = num(w[0], f"{name!r}.remove t0"), num(w[1], f"{name!r}.remove t1")
            if t0 < 0:
                raise AssembleError(2, f"{CUTS_FILE}：{name!r} 的 remove 起点 {t0:g}s 为负")
            if t0 >= t1:
                raise AssembleError(2, f"{CUTS_FILE}：{name!r} 的 remove 窗口倒序或零长：[{t0:g}, {t1:g})")
            out["remove"].append((t0, t1))
        if "tail_at" in spec:
            t = num(spec["tail_at"], f"{name!r}.tail_at")
            if t <= 0:
                raise AssembleError(2, f"{CUTS_FILE}：{name!r} 的 tail_at 须为正数秒，实为 {t:g}")
            out["tail_at"] = t
        if not out["remove"] and out["tail_at"] is None:
            raise AssembleError(2, f"{CUTS_FILE}：{name!r} 的条目没有 remove / tail_at，无删减内容")
        specs[key] = out
    return specs


def _apply_cuts(part: Part, spec: dict | None, warns: list[str]) -> None:
    """在卷成片时间轴上算保留窗口：定点截尾与 `余韵N秒` 截尾取严（小者），中段切除窗口一律生效。

    结果三态：净保留 = 全片 → cut/kept 都不设（-c copy）；净保留 = 前缀 [0, cut) → part.cut
    （走既有 trim_argv 单段截尾路径）；多段 → part.kept（filter_complex 重编码拼接）。
    截断点 = build_timeline 的旁白终点 + 余韵秒数（assemble.sh 第 1/5 步原样），不写预测值。
    """
    from . import music

    manifest = json.loads(part.member.joinpath(*MANIFEST).read_text(encoding="utf-8"))
    sp = part.member / SCRIPT
    try:
        has_music = sp.is_file() and bool(music.parse_script_music(sp))
        tracks = music.load_tracks_multi(part.member) if has_music else {"tracks": {}}
        tl = music.build_timeline(part.member, manifest, tracks)
    except SystemExit as exc:
        raise AssembleError(2, f"{part.name} 的成片时间轴算不出来：{exc}") from None
    total = tl["total_duration"]
    part.vo_end = max(s["start"] + s["dur"] for s in tl["segments"])

    rel = part.vo_end + float(part.tail_s) if part.tail_s is not None else None
    if rel is not None and rel >= total:
        raise AssembleError(2, f"{part.name}：截断点 {rel:.2f}s 超过成片总长 {total:.2f}s")
    tail_at = spec["tail_at"] if spec else None
    if tail_at is not None and tail_at >= total:
        raise AssembleError(2, f"{part.name}：定点截尾 {tail_at:g}s 不在成片（总长 {total:.2f}s）内")
    if rel is not None and tail_at is not None and tail_at >= rel:
        warns.append(f"{part.name}：定点截尾 {tail_at:g}s 晚于余韵截尾 {rel:.2f}s，不生效（取小者）")
    cands = [x for x in (rel, tail_at) if x is not None]
    end = min(cands) if cands else total

    removes = sorted(spec["remove"]) if spec else []
    for i in range(1, len(removes)):
        if removes[i][0] < removes[i - 1][1]:
            raise AssembleError(2, f"{part.name}：remove 窗口 [{removes[i - 1][0]:g},{removes[i - 1][1]:g})"
                                   f" 与 [{removes[i][0]:g},{removes[i][1]:g}) 重叠")
    active: list[tuple[float, float]] = []
    for t0, t1 in removes:
        if t1 > total:
            raise AssembleError(2, f"{part.name}：remove 窗口 [{t0:g},{t1:g}) 越过成片总长 {total:.2f}s")
        if t0 >= end:
            warns.append(f"{part.name}：remove 窗口 [{t0:g},{t1:g}) 完全在截尾点 {end:.2f}s 之后，不生效")
            continue
        if t1 > end:
            warns.append(f"{part.name}：remove 窗口 [{t0:g},{t1:g}) 越过截尾点，按 [{t0:g},{end:.2f}) 生效")
            t1 = end
        active.append((t0, t1))

    kept, cur = [], 0.0
    for t0, t1 in active:
        if t0 > cur:
            kept.append((cur, t0))
        cur = t1
    if cur < end:
        kept.append((cur, end))
    if not kept:
        raise AssembleError(2, f"{part.name}：中段切除窗口把全片切空，没有剩余内容")

    # 末保留段终点才是实际截尾点：remove 窗口可以吃掉截尾点前的尾部，使成片比 end 更短
    eff_end = kept[-1][1]
    part.tail_cut = eff_end < total - 1e-9
    remain = sum(c - a for a, c in kept)
    if remain < SHORT_REMAIN_WARN_S:
        warns.append(f"{part.name}：切后剩余 {remain:.2f}s 过短（<{SHORT_REMAIN_WARN_S:g}s），确认刀口没写错")
    for a, c in kept[1:-1]:
        if c - a < 2 * part.seam:
            warns.append(f"{part.name}：保留段 [{a:g},{c:g}) 长 {c - a:.2f}s，短于缝口淡入淡出之和 {2 * part.seam:g}s")

    desc: list[str] = []
    if active:
        desc.append("中段切除 " + "、".join(f"{a:g}–{c:g}s" for a, c in active)
                    + f"（缝口 {part.seam:g}s 淡出淡入）")
    if part.tail_cut:
        if tail_at is not None and end == tail_at:
            t = f"定点截到 {eff_end:.2f}s"
            if rel is not None:
                t += f"（余韵截尾 {rel:.2f}s 更宽，取定点）"
        elif rel is not None:
            t = f"截到 {eff_end:.2f}s（旁白终点 {part.vo_end:.2f}s + 余韵 {part.tail_s} 秒）"
        else:
            t = f"末段随切除止于 {eff_end:.2f}s"   # 完整保留卷被 remove 窗口吃到片尾
        if eff_end < end - 1e-9:
            t += f"（末段切除至 {eff_end:.2f}s，先于截尾点 {end:.2f}s）"
        desc.append(t + f"；末 {TRIM_FADE_S:g}s 淡出")

    if len(kept) == 1 and kept[0][0] == 0.0:
        if part.tail_cut:
            part.cut = f"{eff_end:.2f}"
        # 净保留 = 全片：cut/kept 都不设，照原样 -c copy
    else:
        part.kept = kept
    if spec is not None:
        part.note = "；".join(desc) if desc else "删减清单各项均不生效，原样保留"


def plan(project_dir: Path, out: Path | None, replace: bool) -> Plan:
    pdir = Path(project_dir)
    if project_mod.classify_dir(pdir) != "project":
        raise AssembleError(2, f"不是企划目录：{pdir}")
    doc = project_mod.load(pdir)
    if doc is None:
        raise AssembleError(2, f"企划 {pdir.name} 没有 {project_mod.PROJECT_FILE}（部件清单从卷表读）")
    if isinstance(doc, project_mod.ParseError):
        raise AssembleError(2, f"企划 {pdir.name} 的 {project_mod.PROJECT_FILE} 解析失败：{doc}")
    if not doc.volumes:
        raise AssembleError(2, f"企划 {pdir.name} 的卷表为空")

    parts: list[Part] = []
    for v in sorted(doc.volumes, key=lambda v: v.seq):
        member = pdir / v.dir
        if project_mod.classify_dir(member) != "volume":
            raise AssembleError(2, f"卷表第 {v.seq} 卷 `{v.dir}` 不是本企划的成员（目录不存在或没有 01-topic.md）")
        part = Part(v.seq, v.dir, member, _member_file(member, FINAL), _member_file(member, COVER), v.tail_s)
        parts.append(part)

    members_real = [p.member.resolve() for p in parts]
    if out is None:
        if doc.collection is None:
            raise AssembleError(2, "卷表没写 `合集:`，又没给 --out：不知道输出到哪")
        coll = pdir / doc.collection
        if project_mod.classify_dir(coll) != "volume":
            raise AssembleError(2, f"合集 `{doc.collection}` 不存在或没有 01-topic.md（成员期立项文件）")
        out_dir = coll.resolve()
    else:
        if not Path(out).is_dir():
            raise AssembleError(2, f"--out 目录不存在（不自动建）：{out}")
        out_dir = Path(out).resolve()
        if out_dir == pdir.resolve():
            raise AssembleError(2, "--out 不能是企划目录本身")
        if not (out_dir / project_mod.TOPIC_FILE).is_file():
            raise AssembleError(2, "--out 目录没有 01-topic.md（成员期立项文件）")
    if any(_inside(out_dir, m) for m in members_real):
        raise AssembleError(2, f"输出目录落在卷目录里（{out_dir}）：总装不往任何一卷里写")
    target = out_dir / FINAL
    if target.is_symlink() or (target.exists() and not _inside(target.resolve(), out_dir)):
        raise AssembleError(2, f"{FINAL} 是软链，拒绝覆盖（输出必须落在输出目录内）")
    exists = target.exists()
    if exists and not replace:
        raise AssembleError(2, f"输出目录已有 {FINAL}：要覆盖须带 --replace（不留底）")

    # 人定删减清单：住在卷表 `合集:` 指向的期目录；--out 别处时仍以合集期目录为准（规格属于合集）。
    cuts_dir = (pdir / doc.collection) if doc.collection and (pdir / doc.collection).is_dir() else out_dir
    specs = _load_cuts(cuts_dir / CUTS_FILE)
    listed = {project_mod.name_key(v.dir) for v in doc.volumes}
    for spec in specs.values():
        if project_mod.name_key(spec["dir"]) not in listed:
            raise AssembleError(2, f"{CUTS_FILE}：{spec['dir']!r} 不在卷表里（删减清单只写成员卷目录名）")

    warns: list[str] = []
    for part in parts:
        spec = specs.get(project_mod.name_key(part.name))
        if spec is not None:
            part.seam = spec["seam"]
        if part.tail_s is None and spec is None:
            continue
        _member_file(part.member, SCRIPT)      # 时间轴依赖稿件 + manifest：余韵截尾与删减清单同需
        _member_file(part.member, *MANIFEST)
        _apply_cuts(part, spec, warns)
    return Plan(pdir, doc.name, out_dir, target, replace, exists, parts, warns)


def _check_space(pl: Plan) -> None:
    need = ASSEMBLE_FREE_FACTOR * sum(p.final.stat().st_size for p in pl.parts)
    free = shutil.disk_usage(pl.out_dir).free
    if free < need:
        raise AssembleError(2, f"输出目录所在卷空闲 {free / 1e9:.2f} GB < 需要 {need / 1e9:.2f} GB"
                               f"（{ASSEMBLE_FREE_FACTOR:g} × 部件源文件之和）")


def _rel(p: Path) -> str:
    for base in (paths.ROOT, paths.ROOT.resolve()):
        try:
            return str(p.relative_to(base))
        except ValueError:
            continue
    return str(p)


def preview_lines(pl: Plan) -> list[str]:
    lines = []
    if pl.replace and pl.target_exists:
        lines.append(f"⚠ 将覆盖已有 {FINAL}（不留底）")
    lines.append(f"总装 企划「{pl.project_name}」（{pl.project_dir.name}）→ {_rel(pl.target)}")
    for i, p in enumerate(pl.parts, 1):
        lines.append(f"  card_part{i} ← {p.name}/{COVER}（{CARD_SECONDS} 秒过场卡）")
        if p.kept is not None:
            lines.append(f"  part{i}_cut ← {p.name}/{FINAL}：{p.note}")
        elif p.cut is not None:
            desc = p.note or (f"截到 {p.cut}s（旁白终点 {p.vo_end:.2f}s + 余韵 {p.tail_s} 秒，"
                              f"末 {TRIM_FADE_S:g}s 淡出）")
            lines.append(f"  part{i}_trimmed ← {p.name}/{FINAL} {desc}")
        else:
            lines.append(f"  {p.name} ← {p.name}/{FINAL}（完整保留，-c copy）")
    lines.extend(f"  ⚠ {w}" for w in pl.warnings)
    return lines


class _ParseFail(Exception):
    pass


class _QuietParser(argparse.ArgumentParser):
    """卡面预检用：参数错不打印、不退出，交给审查层当拒因。"""

    def error(self, message: str):  # type: ignore[override]
        raise _ParseFail(message)


def _parser(cls: type[argparse.ArgumentParser] = argparse.ArgumentParser) -> argparse.ArgumentParser:
    ap = cls(prog="python -m pipeline.assemble", description=__doc__.splitlines()[0],
             allow_abbrev=False)   # `--rep` 不被认作 --replace
    ap.add_argument("project", type=Path, help="企划目录")
    ap.add_argument("--out", type=Path, default=None, help="输出目录（默认卷表 `合集:` 指向的成员；必须已存在）")
    ap.add_argument("--replace", action="store_true", help=f"覆盖已有 {FINAL}（不留底）")
    return ap


def preview(rest: list[str]) -> tuple[bool, list[str]]:
    """审批卡卡面（spec §10.3 ⑭）：部件、截断点、输出位置、是否覆盖。不成立 → (False, [拒因])，弹卡前拒。"""
    try:
        a = _parser(_QuietParser).parse_args(rest)
    except _ParseFail as exc:
        return False, [f"assemble 参数不成立：{exc}"]
    try:
        return True, preview_lines(plan(a.project, a.out, a.replace))
    except AssembleError as exc:
        return False, [f"assemble 前置检查不过：{exc}"]


# ---------------------------------------------------------------- ffprobe / ffmpeg（一律 argv）


def probe_streams(path: Path, runner: Runner) -> list[dict]:
    p = runner([ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-show_entries", "stream=" + ",".join(SIG_FIELDS), "-of", "json", str(path)])
    if p.returncode != 0:
        raise AssembleError(1, f"ffprobe 读不了 {path}：{p.stderr.strip()}")
    return json.loads(p.stdout).get("streams", [])


def signature(streams: list[dict]) -> list[tuple]:
    return [tuple(s.get(k) for k in SIG_FIELDS) for s in streams]


def probe_duration(path: Path, runner: Runner) -> float:
    p = runner([ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)])
    if p.returncode != 0:
        raise AssembleError(1, f"ffprobe 读不了 {path}：{p.stderr.strip()}")
    return float(p.stdout.strip())


@dataclass(frozen=True)
class Base:
    """基准流参数（第一卷 05-final.mp4 探出来的），过场卡与截尾件按它生成。"""
    width: int
    height: int
    fps: str
    pix_fmt: str
    channels: int
    layout: str
    sample_rate: str
    codec_name: str = "h264"
    profile: str | None = None
    level: int | None = None
    audio_codec: str = "aac"
    audio_profile: str | None = None
    has_b_frames: int = 0
    video_encoder_tag: str = ""


def _probe_video_codec_hints(path: Path, runner: Runner) -> tuple[int, str]:
    """读取视频流 `(has_b_frames, tags.encoder)`，防无 B 帧 VT 与带 B 帧 libx264 流拷贝混拼。"""
    p = runner([
        ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=has_b_frames:stream_tags=encoder", "-of", "json", str(path),
    ])
    if p.returncode != 0:
        return 0, ""
    try:
        streams = json.loads(p.stdout).get("streams", [])
        if not streams:
            return 0, ""
        s = streams[0]
        b_frames = int(s.get("has_b_frames") or 0)
        enc_tag = str((s.get("tags") or {}).get("encoder") or "")
        return b_frames, enc_tag
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return 0, ""


def base_from(
    streams: list[dict],
    *,
    has_b_frames: int = 0,
    video_encoder_tag: str = "",
) -> Base:
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v is None or a is None:
        raise AssembleError(1, "第一卷成片缺视频流或音频流，定不了基准")
    ch = int(a["channels"])
    layout = a.get("channel_layout") or {1: "mono", 2: "stereo"}.get(ch)
    if not layout:
        raise AssembleError(1, f"第一卷音频 {ch} 声道且没有声道布局，过场卡的静音轨定不了")
    raw_lvl = v.get("level")
    try:
        level = int(raw_lvl) if raw_lvl is not None else None
    except (ValueError, TypeError):
        level = None
    raw_bf = v.get("has_b_frames")
    try:
        bf = int(raw_bf) if raw_bf is not None else int(has_b_frames)
    except (ValueError, TypeError):
        bf = int(has_b_frames)
    v_tag = str((v.get("tags") or {}).get("encoder") or video_encoder_tag or "")
    return Base(
        int(v["width"]), int(v["height"]), v["r_frame_rate"], v["pix_fmt"], ch, layout,
        str(a["sample_rate"]),
        codec_name=str(v.get("codec_name") or "h264"),
        profile=v.get("profile"),
        level=level,
        audio_codec=str(a.get("codec_name") or "aac"),
        audio_profile=a.get("profile"),
        has_b_frames=bf,
        video_encoder_tag=v_tag,
    )


def _vt_profile_level_args(b: Base) -> list[str] | None:
    """判断基准流是否能由 h264_videotoolbox 同源对齐 signature() 与 B 帧结构；不可对齐返回 None。"""
    if b.codec_name != "h264" or b.pix_fmt != "yuv420p":
        return None
    # 无 B 帧 VT 与带 B 帧/libx264 裸流 -c copy 混拼会触发 [vost#0:0/copy] Non-monotonic DTS 与 avc1 SPS 异构
    if b.has_b_frames > 0 or "libx264" in b.video_encoder_tag.lower():
        return None
    vt_profile = _VT_PROFILE_MAP.get(b.profile or "")
    if vt_profile is None or b.level is None or b.level not in _VT_LEVELS:
        return None
    lvl_str = f"{b.level // 10}.{b.level % 10}"
    return ["-profile:v", vt_profile, "-level", lvl_str]


def _part_video_enc_args(
    b: Base,
    *,
    encoder: str | None = None,
    vt_available: bool | None = None,
    preset: str | None = None,
    crf: str | None = None,
    vt_quality: str | None = None,
) -> list[str]:
    """按基准流与 video.encoder 选择部件视频编码参数（纯函数，保证与首卷 signature() 与 B 帧同源）。"""
    from . import render

    mode = str(encoder if encoder is not None else paths.conf("video.encoder", "auto")).strip().lower()
    if mode not in ("auto", "videotoolbox", "libx264"):
        raise AssembleError(2, f"video.encoder 不支持 {mode!r}（仅允许 auto / videotoolbox / libx264）")

    sw_preset = str(preset if preset is not None else paths.conf("video.preset", "faster")).strip()
    sw_crf = str(crf if crf is not None else paths.conf("video.crf", "18")).strip()
    sw_args = ["-c:v", "libx264", "-preset", sw_preset, "-crf", sw_crf]
    if b.codec_name == "h264":
        x264_prof = _X264_PROFILE_MAP.get(b.profile or "")
        if x264_prof is not None:
            sw_args.extend(["-profile:v", x264_prof])
        # libx264 ultrafast 默认关 cabac/8x8dct 会降级产出 Constrained Baseline，按首卷 profile 显式补齐
        if sw_preset == "ultrafast" and b.profile == "High":
            sw_args.extend(["-x264-params", "cabac=1:8x8dct=1"])
        elif sw_preset == "ultrafast" and b.profile == "Main":
            sw_args.extend(["-x264-params", "cabac=1"])
        if b.level is not None and b.level > 0:
            sw_args.extend(["-level", f"{b.level // 10}.{b.level % 10}"])

    if mode == "libx264":
        return sw_args

    vt_ok = render._videotoolbox_available() if vt_available is None else bool(vt_available)
    if mode == "videotoolbox" and not vt_ok:
        raise AssembleError(
            1,
            "video.encoder=videotoolbox 但本机 ffmpeg 无法启用 h264_videotoolbox；请改回 auto 或 libx264",
        )

    vt_pl = _vt_profile_level_args(b)
    if vt_ok and vt_pl is not None:
        raw_vt_q = vt_quality if vt_quality is not None else paths.conf("video.vt_quality", render.VT_QUALITY)
        try:
            vt_q = render._parse_vt_quality(raw_vt_q)
        except SystemExit as exc:
            raise AssembleError(2, str(exc)) from None
        return ["-c:v", "h264_videotoolbox", "-q:v", vt_q, *vt_pl, "-spatial_aq", "1"]

    return sw_args


def _part_audio_enc_args(b: Base, *, aac_at_available: bool | None = None) -> list[str]:
    """合集部件音频编码参数：统一内置 aac 192k。

    实测 macOS aac_at 的 2112-sample priming 会令每个拼接件额外引入 +23~34ms 音画累积滞后，
    且在 concat 缝口触发双倍 [aost#0:1/copy] Non-monotonic DTS 与 extradata 异构（2B vs 5B）；
    内置 aac 软编已达 50–100× 实时，统一使用 TRIM_AUDIO_ARGS 守住多卷合集音画同步。
    """
    _ = b, aac_at_available
    return list(TRIM_AUDIO_ARGS)


def _assemble_workers(video_enc: Sequence[str], *, cpu_count: int | None = None) -> int:
    """按实际视频编码器选择多卷并发度：VT 限 2 路防单媒体引擎争抢，SW 限半核最多 4 路。"""
    if "h264_videotoolbox" in video_enc:
        return ASSEMBLE_VT_WORKERS
    if cpu_count is None:
        return ASSEMBLE_SW_WORKERS
    return min(4, max(1, (cpu_count or 4) // 2))


@functools.lru_cache(maxsize=1)
def _vt_decode_available() -> bool:
    """探测本机 macOS ffmpeg 是否支持 videotoolbox 硬件解码（进程内缓存）。"""
    if sys.platform != "darwin":
        return False
    try:
        r = subprocess.run(
            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-hide_banner", "-hwaccels"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and any(line.strip() == "videotoolbox" for line in r.stdout.splitlines())


def _verify_decode(
    path: Path,
    runner: Runner,
    *,
    use_hwaccel: bool | None = None,
    log: Callable[[str], None] = print,
) -> None:
    """全片逐帧解码自证：macOS 硬解可用时先试 videotoolbox，硬解异常自动回退纯软解复跑定罪。"""
    ff_bin = ffmpeg_env.ffmpeg_cmd_name()
    hw = _vt_decode_available() if use_hwaccel is None else bool(use_hwaccel)
    if hw:
        hw_dec = runner([ff_bin, "-v", "error", "-hwaccel", "videotoolbox", "-i", str(path), "-f", "null", "-"])
        hw_detail = ((hw_dec.stdout or "") + (hw_dec.stderr or "")).strip()
        if not hw_detail and hw_dec.returncode == 0:
            return
        log("  ⚠ 硬件解码自证异常，回退软件解码复核...")

    dec = runner([ff_bin, "-v", "error", "-i", str(path), "-f", "null", "-"])
    detail = ((dec.stdout or "") + (dec.stderr or "")).strip()
    if detail or dec.returncode != 0:
        raise AssembleError(1, "全片解码有报错：\n" + "\n".join(detail.splitlines()[:5]))


def card_argv(
    cover: Path,
    out: Path,
    b: Base,
    *,
    video_enc: Sequence[str] | None = None,
    audio_enc: Sequence[str] | None = None,
) -> list[str]:
    fade_out = f"{CARD_SECONDS - CARD_FADE_S:.2f}"
    v_enc = TRIM_VIDEO_ARGS if video_enc is None else video_enc
    a_enc = TRIM_AUDIO_ARGS if audio_enc is None else audio_enc
    return [
        ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error", "-loop", "1", "-t", str(CARD_SECONDS), "-i", str(cover),
        "-f", "lavfi", "-t", str(CARD_SECONDS), "-i", f"anullsrc=r={b.sample_rate}:cl={b.layout}",
        "-map", "0:v", "-map", "1:a",
        "-vf", (f"scale={b.width}:{b.height}:force_original_aspect_ratio=increase,crop={b.width}:{b.height},"
                f"fps={b.fps},format={b.pix_fmt},fade=t=in:st=0:d={CARD_FADE_S},"
                f"fade=t=out:st={fade_out}:d={CARD_FADE_S}"),
        *v_enc, "-color_range", COLOR_RANGE,
        *a_enc, "-ac", str(b.channels), "-ar", b.sample_rate, "-shortest", str(out),
    ]


def trim_argv(
    src: Path,
    out: Path,
    cut: str,
    b: Base,
    *,
    video_enc: Sequence[str] | None = None,
    audio_enc: Sequence[str] | None = None,
) -> list[str]:
    st = f"{float(cut) - TRIM_FADE_S:.2f}"
    v_enc = TRIM_VIDEO_ARGS if video_enc is None else video_enc
    a_enc = TRIM_AUDIO_ARGS if audio_enc is None else audio_enc
    return [
        ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error", "-ss", "0", "-to", cut, "-i", str(src),
        "-vf", f"fade=t=out:st={st}:d={TRIM_FADE_S}", "-af", f"afade=t=out:st={st}:d={TRIM_FADE_S}",
        *v_enc, "-pix_fmt", b.pix_fmt, "-color_range", COLOR_RANGE, "-r", b.fps,
        *a_enc, "-ac", str(b.channels), "-ar", b.sample_rate, str(out),
    ]


def cut_argv(
    src: Path,
    out: Path,
    kept: list[tuple[float, float]],
    seam: float,
    tail_cut: bool,
    b: Base,
    *,
    video_enc: Sequence[str] | None = None,
    audio_enc: Sequence[str] | None = None,
) -> list[str]:
    """中段切除：各保留段 trim 后缝口淡出/淡入，concat 滤波一次重编码（流拷贝跨不过切口）。

    缝口参数 seam：切口左侧 fade out + 右侧 fade in，各 seam 秒（删减清单 `seam_fade_s`，文档常用 0.5–1s）。
    末保留段被截尾时尾部补 TRIM_FADE_S 淡出（与 trim_argv 的 1s 截尾淡出同一语义）；完整保留的末段自然收尾。
    """
    v_enc = TRIM_VIDEO_ARGS if video_enc is None else video_enc
    a_enc = TRIM_AUDIO_ARGS if audio_enc is None else audio_enc
    v_parts, a_parts, n = [], [], len(kept)
    for i, (a, c) in enumerate(kept):
        dur = c - a
        v = f"[0:v]trim=start={a:.2f}:end={c:.2f},setpts=PTS-STARTPTS"
        au = f"[0:a]atrim=start={a:.2f}:end={c:.2f},asetpts=PTS-STARTPTS"
        if a > 0:                                        # 切口右侧淡入
            v += f",fade=t=in:st=0:d={seam:g}"
            au += f",afade=t=in:st=0:d={seam:g}"
        if i + 1 < n:                                    # 切口左侧淡出
            st = max(dur - seam, 0.0)
            v += f",fade=t=out:st={st:.2f}:d={seam:g}"
            au += f",afade=t=out:st={st:.2f}:d={seam:g}"
        elif tail_cut:                                   # 截尾末端淡出（同 trim_argv 的 1s）
            st = max(dur - TRIM_FADE_S, 0.0)
            v += f",fade=t=out:st={st:.2f}:d={TRIM_FADE_S:g}"
            au += f",afade=t=out:st={st:.2f}:d={TRIM_FADE_S:g}"
        v_parts.append(v + f"[v{i}]")
        a_parts.append(au + f"[a{i}]")
    fc = (";".join(v_parts + a_parts)
          + ";" + "".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[v]"
          + ";" + "".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[a]")
    return [ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error", "-i", str(src),
            "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
            *v_enc, "-pix_fmt", b.pix_fmt, "-color_range", COLOR_RANGE, "-r", b.fps,
            *a_enc, "-ac", str(b.channels), "-ar", b.sample_rate, str(out)]


def concat_argv(listing: Path, out: Path) -> list[str]:
    return [ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy",
            str(out)]


def concat_line(path: Path) -> str:
    """concat demuxer 的一行：单引号包裹，内部 `'` 写成 `'\\''`；换行 / 控制字符直接拒（会多出一条指令）。"""
    s = str(path)
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in s):
        raise AssembleError(2, f"部件路径含换行或控制字符，拼接清单写不安全：{s!r}")
    return "file '" + s.replace("'", "'\\''") + "'\n"


def _probe_video_meta(src: Path, runner: Runner) -> tuple[int, float] | None:
    """读取源片视频流 `(timescale, start_pts)`；非 H.264 或无有效 time_base 返回 None。"""
    p = runner([
        ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,time_base,start_time", "-of", "json", str(src),
    ])
    if p.returncode != 0:
        return None
    try:
        streams = json.loads(p.stdout).get("streams", [])
        if not streams:
            return None
        s = streams[0]
        if s.get("codec_name") != "h264":
            return None
        tb = str(s.get("time_base") or "")
        num_s, _, den_s = tb.partition("/")
        if num_s != "1" or not den_s.isdigit() or int(den_s) <= 0:
            return None
        start_time = float(s.get("start_time") or 0.0)
        return int(den_s), start_time
    except (ValueError, KeyError, TypeError):
        return None


def _probe_keyframes(src: Path, lo: float, hi: float, runner: Runner) -> list[tuple[float, int]]:
    """探测区间 `[lo, hi]` 内的视频关键帧（MP4 同步样本 `(pts_time, size)` 升序去重）。"""
    p = runner([
        ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-read_intervals", f"{max(0.0, lo):.2f}%{hi:.2f}",
        "-select_streams", "v:0", "-show_entries", "packet=pts_time,size,flags", "-of", "json", str(src),
    ])
    if p.returncode != 0:
        return []
    try:
        pkts = json.loads(p.stdout).get("packets", [])
        by_pts: dict[float, int] = {}
        for pk in pkts:
            if "K" not in str(pk.get("flags", "")) or pk.get("pts_time") is None:
                continue
            pt = float(pk["pts_time"])
            if pt < lo - 1e-3 or pt > hi + 1e-3:
                continue
            by_pts.setdefault(pt, int(pk.get("size") or 0))
        return sorted(by_pts.items(), key=lambda x: x[0])
    except (ValueError, KeyError, TypeError):
        return []


def _probe_pkt_stats(path: Path, runner: Runner) -> tuple[int, int] | None:
    """返回视频流 `(总包数, 首包字节数)`；探测失败返回 None。"""
    p = runner([
        ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=size", "-of", "json", str(path),
    ])
    if p.returncode != 0:
        return None
    try:
        pkts = json.loads(p.stdout).get("packets", [])
        if not pkts:
            return 0, 0
        return len(pkts), int(pkts[0].get("size") or 0)
    except (ValueError, KeyError, TypeError):
        return None


def _probe_pkt_count(path: Path, runner: Runner) -> int | None:
    p = runner([
        ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-count_packets", "-select_streams", "v:0",
        "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path),
    ])
    if p.returncode != 0:
        return None
    try:
        return int(p.stdout.strip().splitlines()[0].split(",")[0])
    except (ValueError, IndexError):
        return None


def _seek_before_frame(t: float) -> float:
    """在目标帧 PTS 前 2ms 起 seek（远小于帧间隔 ~41.7ms），避免 `1/24000` 浮点舍入跳过目标帧。"""
    return max(0.0, t - 0.002)


def _smart_splice_part(
    src: Path, out: Path, windows: list[tuple[float, float]],
    seam: float, tail_cut: bool, b: Base, work: Path, tag: str, runner: Runner,
    *,
    video_enc: Sequence[str] | None = None,
    audio_enc: Sequence[str] | None = None,
    cancel_ev: threading.Event | None = None,
) -> bool:
    """关键帧局部重编：按源帧网格量化，保留主体 `-c:v copy`，只重编切口 / 淡出前后数秒。

    不满足阈值、关键帧分布不足、包数/首包不对齐或子段编码出错时均安全清理并返回 False，交回全重编路径。
    """
    def cancelled() -> bool:
        return cancel_ev is not None and cancel_ev.is_set()

    if cancelled() or sum(c - a for a, c in windows) < SMART_SPLICE_MIN_S:
        return False
    meta = _probe_video_meta(src, runner)
    if cancelled() or meta is None:
        return False
    timescale, start_pts = meta
    fps = float(Fraction(b.fps))
    src_pkts = _probe_pkt_count(src, runner)
    if cancelled() or src_pkts is None or src_pkts < 2:
        return False

    sp_dir = work / f"splice_{tag}"
    sp_dir.mkdir(exist_ok=True)
    v_enc = TRIM_VIDEO_ARGS if video_enc is None else video_enc
    a_enc = TRIM_AUDIO_ARGS if audio_enc is None else audio_enc
    enc = [
        *v_enc, "-pix_fmt", b.pix_fmt, "-color_range", COLOR_RANGE,
        "-r", b.fps, "-video_track_timescale", str(timescale),
    ]

    v_segs: list[Path] = []
    a_wins: list[tuple[float, float, bool]] = []
    copy_count = 0
    n_win = len(windows)

    try:
        for idx, (a, c) in enumerate(windows):
            if cancelled():
                return False
            fade_in = seam if a > 0.0 else 0.0
            fade_out = seam if (idx + 1 < n_win) else (TRIM_FADE_S if tail_cut else 0.0)
            idx_a = 0 if a == 0.0 else max(0, math.ceil((a - start_pts) * fps - 1e-4))
            idx_c = (
                src_pkts if (idx + 1 == n_win and not tail_cut)
                else min(src_pkts, math.ceil((c - start_pts) * fps - 1e-4))
            )
            win_frames = idx_c - idx_a
            if win_frames < 2:
                return False
            a_q = start_pts + idx_a / fps
            c_q = start_pts + idx_c / fps
            a_wins.append((a_q, c_q, idx + 1 == n_win and not tail_cut))

            if a == 0.0:
                kfs = _probe_keyframes(src, max(0.0, c - fade_out - 20.0), c - fade_out - 0.5, runner)
                if cancelled():
                    return False
                kf_out = max((t for t, _sz in kfs if 5.0 <= t <= c - fade_out - 0.5), default=None)
                if kf_out is not None:
                    idx_kf_out = round((kf_out - start_pts) * fps)
                    head_want = idx_kf_out
                    tail_want = idx_c - idx_kf_out
                    if head_want >= 24 and tail_want >= 1:
                        hv = sp_dir / f"w{idx}_head.mp4"
                        _ffmpeg([
                            ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error", "-i", str(src),
                            "-frames:v", str(head_want), "-an", "-c:v", "copy",
                            "-video_track_timescale", str(timescale), str(hv),
                        ], runner, f"关键帧拷贝 {tag} 头段")
                        if cancelled():
                            return False
                        if _probe_pkt_count(hv, runner) == head_want:
                            tv = sp_dir / f"w{idx}_tail.mp4"
                            vf_ops = ["setpts=PTS-STARTPTS"]
                            if fade_out > 0:
                                fst = max(0.0, tail_want / fps - fade_out)
                                vf_ops.append(f"fade=t=out:st={fst:.3f}:d={fade_out:g}")
                            if cancelled():
                                return False
                            _ffmpeg([
                                ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error", "-ss", f"{_seek_before_frame(kf_out):.6f}", "-i", str(src),
                                "-frames:v", str(tail_want), "-an", "-vf", ",".join(vf_ops), *enc, str(tv),
                            ], runner, f"尾段重编 {tag}")
                            if cancelled():
                                return False
                            if _probe_pkt_count(tv, runner) == tail_want:
                                v_segs.extend([hv, tv])
                                copy_count += 1
                                continue
            else:
                kfs_lo = _probe_keyframes(src, a_q, min(c_q, a_q + fade_in + 20.0), runner)
                if cancelled():
                    return False
                kf_pair = next(((t, sz) for t, sz in kfs_lo if t >= a_q + fade_in + 1.0), None)
                need_tail = fade_out > 0.0
                kf_out: float | None = None
                if need_tail:
                    kfs_hi = _probe_keyframes(src, max(a_q, c_q - fade_out - 20.0), c_q - fade_out - 0.5, runner)
                    if cancelled():
                        return False
                    kf_out = max((t for t, _sz in kfs_hi if t <= c_q - fade_out - 0.5), default=None)
                if kf_pair is not None and (
                    (need_tail and kf_out is not None and kf_out - kf_pair[0] >= 5.0)
                    or (not need_tail and c_q - kf_pair[0] >= 5.0)
                ):
                    kf_in, kf_in_size = kf_pair
                    idx_kf_in = round((kf_in - start_pts) * fps)
                    idx_kf_out = round((kf_out - start_pts) * fps) if need_tail else idx_c
                    head_want = idx_kf_in - idx_a
                    mid_want = idx_kf_out - idx_kf_in
                    tail_want = (idx_c - idx_kf_out) if need_tail else 0
                    if head_want >= 1 and mid_want >= 24 and (not need_tail or tail_want >= 1):
                        mv = sp_dir / f"w{idx}_mid.mp4"
                        if cancelled():
                            return False
                        _ffmpeg([
                            ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error",
                            "-noaccurate_seek", "-ss", f"{kf_in + 0.01:.6f}", "-i", str(src),
                            "-frames:v", str(mid_want), "-an", "-c:v", "copy",
                            "-avoid_negative_ts", "make_zero", "-video_track_timescale", str(timescale), str(mv),
                        ], runner, f"关键帧拷贝 {tag} 主体")
                        if cancelled():
                            return False
                        mv_stats = _probe_pkt_stats(mv, runner)
                        if mv_stats is not None and mv_stats[0] == mid_want and (kf_in_size <= 0 or mv_stats[1] == kf_in_size):
                            hv = sp_dir / f"w{idx}_hseam.mp4"
                            h_ops = ["setpts=PTS-STARTPTS"]
                            if fade_in > 0:
                                h_ops.append(f"fade=t=in:st=0:d={fade_in:g}")
                            if cancelled():
                                return False
                            _ffmpeg([
                                ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error", "-ss", f"{_seek_before_frame(a_q):.6f}", "-i", str(src),
                                "-frames:v", str(head_want), "-an", "-vf", ",".join(h_ops), *enc, str(hv),
                            ], runner, f"头缝重编 {tag}")
                            if cancelled():
                                return False
                            if _probe_pkt_count(hv, runner) == head_want:
                                if not need_tail:
                                    v_segs.extend([hv, mv])
                                    copy_count += 1
                                    continue
                                tv = sp_dir / f"w{idx}_tseam.mp4"
                                t_ops = ["setpts=PTS-STARTPTS"]
                                fst = max(0.0, tail_want / fps - fade_out)
                                t_ops.append(f"fade=t=out:st={fst:.3f}:d={fade_out:g}")
                                if cancelled():
                                    return False
                                _ffmpeg([
                                    ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error", "-ss", f"{_seek_before_frame(kf_out):.6f}", "-i", str(src),
                                    "-frames:v", str(tail_want), "-an", "-vf", ",".join(t_ops), *enc, str(tv),
                                ], runner, f"尾缝重编 {tag}")
                                if cancelled():
                                    return False
                                if _probe_pkt_count(tv, runner) == tail_want:
                                    v_segs.extend([hv, mv, tv])
                                    copy_count += 1
                                    continue

            # 本窗口过短、未命中关键帧边界或子段校验未对齐：单窗口完整重编
            if cancelled():
                return False
            wv = sp_dir / f"w{idx}_full.mp4"
            w_ops = ["setpts=PTS-STARTPTS"]
            if fade_in > 0:
                w_ops.append(f"fade=t=in:st=0:d={fade_in:g}")
            if fade_out > 0:
                fst = max(0.0, win_frames / fps - fade_out)
                w_ops.append(f"fade=t=out:st={fst:.3f}:d={fade_out:g}")
            _ffmpeg([
                ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error", "-ss", f"{_seek_before_frame(a_q):.6f}", "-i", str(src),
                "-frames:v", str(win_frames), "-an", "-vf", ",".join(w_ops), *enc, str(wv),
            ], runner, f"窗口重编 {tag}")
            if cancelled() or _probe_pkt_count(wv, runner) != win_frames:
                return False
            v_segs.append(wv)

        if cancelled() or copy_count == 0:
            return False

        vlist = sp_dir / "vconcat.txt"
        vlist.write_text("".join(concat_line(v) for v in v_segs), encoding="utf-8")

        if n_win == 1 and windows[0][0] == 0.0:
            cut_end = a_wins[0][1]
            af = (f"afade=t=out:st={max(0.0, cut_end - TRIM_FADE_S):.3f}:d={TRIM_FADE_S}"
                  if tail_cut else "anull")
            _ffmpeg([
                ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(vlist),
                *([] if a_wins[0][2] else ["-to", f"{cut_end:.6f}"]), "-i", str(src),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-af", af,
                *a_enc, "-ac", str(b.channels), "-ar", b.sample_rate,
                str(out),
            ], runner, f"局部重编混流 {tag}")
        else:
            a_parts = []
            for idx, (a_q, c_q, to_eof) in enumerate(a_wins):
                dur = c_q - a_q
                trim_end = "" if to_eof else f":end={c_q:.6f}"
                au = f"[1:a]atrim=start={a_q:.6f}{trim_end},asetpts=PTS-STARTPTS"
                if windows[idx][0] > 0.0:
                    au += f",afade=t=in:st=0:d={seam:g}"
                if idx + 1 < n_win:
                    au += f",afade=t=out:st={max(dur - seam, 0.0):.3f}:d={seam:g}"
                elif tail_cut:
                    au += f",afade=t=out:st={max(dur - TRIM_FADE_S, 0.0):.3f}:d={TRIM_FADE_S:g}"
                a_parts.append(au + f"[a{idx}]")
            fc = ";".join(a_parts) + ";" + "".join(f"[a{i}]" for i in range(n_win)) + f"concat=n={n_win}:v=0:a=1[a]"
            _ffmpeg([
                ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(vlist), "-i", str(src),
                "-filter_complex", fc, "-map", "0:v:0", "-map", "[a]",
                "-c:v", "copy", *a_enc,
                "-ac", str(b.channels), "-ar", b.sample_rate, str(out),
            ], runner, f"局部重编混流 {tag}")
        return not cancelled()
    except AssembleError:
        return False
    finally:
        shutil.rmtree(sp_dir, ignore_errors=True)


def _ff_filter_escape(s: str) -> str:
    """两级转义 ffmpeg filtergraph 选项值中的反斜杠、冒号、单引号与滤镜分隔符。"""
    s = s.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    return (
        s.replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:")
        .replace("[", "\\[").replace("]", "\\]").replace(",", "\\,").replace(";", "\\;")
    )


def _resolve_member_hud_full(member: Path):
    from . import chapters, music, render

    sp = member / SCRIPT
    if not sp.is_file():
        return None, (), ()
    mf_path = member.joinpath(*MANIFEST)
    if not mf_path.is_file():
        return None, (), ()
    manifest = json.loads(mf_path.read_text(encoding="utf-8"))
    chap_spec = chapters.parse_script_chapters(sp)
    doc_specs = chapters.parse_script_doc_overlays(sp)
    mplan = None
    bplan = None
    if music.parse_script_music(sp):
        mplan = music.build_timeline(member, manifest, music.load_tracks_multi(member))
        seg_span = {s["index"]: (s["start"], s["start"] + s["dur"]) for s in mplan["segments"]}
        vol_total = float(mplan["total_duration"])
    elif music.has_timeline_blocks(sp):
        mplan = music.build_timeline(member, manifest, {"tracks": {}})
        seg_span = {s["index"]: (s["start"], s["start"] + s["dur"]) for s in mplan["segments"]}
        vol_total = float(mplan["total_duration"])
        bplan = render._bgm_plan(
            member, vol_total, [float(s["start"]) for s in mplan["segments"]],
        )
    else:
        seg_span = {}
        starts = []
        t_acc = 0.0
        for s in manifest["segments"]:
            starts.append(t_acc)
            dur = float(s["duration"])
            seg_span[s["index"]] = (t_acc, t_acc + dur)
            t_acc += dur
        vol_total = t_acc
        bplan = render._bgm_plan(member, vol_total, starts)
    resolved = (
        chapters.resolve_chapters(member, chap_spec, seg_span, mplan, vol_total, check_widths=False)
        if chap_spec is not None else None
    )
    music_spans = chapters.collect_music_hud_spans(mplan, bplan, vol_total)
    # 净顶条重烧只覆盖顶部 128px：仅保留顶部 `角标:` 参与重烧，底部 Lower-third 保留在主画面不重复烧录
    corner_overlays = tuple(
        chapters.ResolvedDocOverlay(start=o.start, end=o.end, corner=o.corner)
        for o in (chapters.resolve_doc_overlays(doc_specs, seg_span, mplan) if doc_specs else ())
        if o.corner
    )
    if resolved is None and not music_spans and not corner_overlays:
        return None, (), ()
    return resolved, music_spans, corner_overlays


def _resolve_member_hud_info(member: Path):
    resolved, music_spans, _corners = _resolve_member_hud_full(member)
    return resolved, music_spans


def _resolve_member_chapters(member: Path):
    return _resolve_member_hud_info(member)[0]


def _prepare_hud_reburn(
    p: Part,
    windows: list[tuple[float, float]],
    tail_cut: bool,
    work: Path,
    idx: int,
    log: Callable[[str], None],
    *,
    base: Base | None = None,
    runner: Runner = default_runner,
) -> tuple[Path, Path | None, Path | None] | None:
    """若刀口切入章节顶栏、右上角歌名浮标或顶部角标区间，按保留窗口重算 ASS 并返回重烧物料。"""
    from . import chapters

    try:
        resolved, music_spans, corner_overlays = _resolve_member_hud_full(p.member)
        if resolved is None and not music_spans and not corner_overlays:
            return None
        hud_end = max(
            resolved.bar_end if resolved is not None else 0.0,
            max((sp.end for sp in music_spans), default=0.0),
            max((o.end for o in corner_overlays), default=0.0),
        )
        tail_fade = TRIM_FADE_S if tail_cut else 0.0
        first_rf = p.seam if len(windows) > 1 else tail_fade
        if hud_end <= 1e-3 or (windows[0][0] == 0.0 and windows[0][1] - first_rf >= hud_end - 1e-3):
            return None
    except (SystemExit, Exception) as exc:
        log(f"  ⚠ {p.name} 顶栏重算跳过：{exc}")
        return None

    clean_top = p.member / "_agent" / "hud_clean_top.mp4"
    if not clean_top.is_file():
        log(f"  ⚠ {p.name} 刀口触及章节顶栏区间，但缺少 _agent/hud_clean_top.mp4，保留原画面顶栏（重跑该卷 render 可补齐）")
        return None
    real_top = clean_top.resolve()
    if not _inside(real_top, p.member.resolve()):
        log(f"  ⚠ {p.name}/_agent/hud_clean_top.mp4 指向成员目录之外，跳过顶栏重算")
        return None

    try:
        can_reburn_corners = True
        if base is not None:
            top_streams = probe_streams(real_top, runner)
            top_v = next((s for s in top_streams if s.get("codec_type") == "video"), None)
            if top_v is None:
                log(f"  ⚠ {p.name}/_agent/hud_clean_top.mp4 无视频流，跳过顶栏重算（重跑该卷 render 可补齐）")
                return None
            got_w, got_h = int(top_v["width"]), int(top_v["height"])
            want_h = chapters.hud_strip_height(base.height)
            if got_w != base.width or got_h < want_h:
                log(
                    f"  ⚠ {p.name}/_agent/hud_clean_top.mp4 尺寸 {got_w}x{got_h} "
                    f"小于现行净顶条 {base.width}x{want_h}，跳过顶栏重算（重跑该卷 render 可补齐）"
                )
                return None
            if corner_overlays:
                orig_has_sub = bool(resolved and any(c.subs for c in resolved.chapters))
                corner_want_h = chapters.doc_corner_strip_height(
                    corner_overlays,
                    base.height,
                    has_top_bar=resolved is not None,
                    has_music_hud=bool(music_spans),
                    has_sub_chapters=orig_has_sub,
                )
                if got_h < corner_want_h:
                    log(
                        f"  ⚠ {p.name}/_agent/hud_clean_top.mp4 高度 {got_h}px "
                        f"未覆盖三顶栏下移角标区（需 {corner_want_h}px），保留原画面角标不重烧（重跑该卷 render 可补齐）"
                    )
                    can_reburn_corners = False

        projected = (
            chapters.project_chapters_to_kept(resolved, windows, seam=p.seam, tail_fade=tail_fade)
            if resolved is not None else None
        )
        proj_music = chapters.project_music_spans_to_kept(
            music_spans, windows, seam=p.seam, tail_fade=tail_fade,
        )
        proj_corners = (
            chapters.project_doc_overlays_to_kept(
                corner_overlays, windows, seam=p.seam, tail_fade=tail_fade,
            )
            if can_reburn_corners else ()
        )
        if projected is None and not proj_music and not proj_corners:
            return real_top, None, None
        fonts_dir = chapters.verify_hud_fonts()
        hud_ass = work / f"part{idx}_hud.ass"
        chapters.write_standalone_hud_ass(
            projected, hud_ass, music_spans=proj_music, doc_overlays=proj_corners,
        )
        return real_top, hud_ass, fonts_dir
    except (SystemExit, Exception) as exc:
        log(f"  ⚠ {p.name} 顶栏重算跳过：{exc}")
        return None


def _hud_reburn_argv(
    src: Path,
    clean_top: Path,
    out: Path,
    windows: list[tuple[float, float]],
    seam: float,
    tail_cut: bool,
    b: Base,
    hud_ass: Path | None,
    fonts_dir: Path | None,
    *,
    video_enc: Sequence[str] | None = None,
    audio_enc: Sequence[str] | None = None,
) -> list[str]:
    """还原顶部净画面并按投影后章节重烧新顶栏（保留底部既有烧录字幕）。"""
    v_enc = TRIM_VIDEO_ARGS if video_enc is None else video_enc
    a_enc = TRIM_AUDIO_ARGS if audio_enc is None else audio_enc
    v_parts, a_parts, n = [], [], len(windows)
    for i, (a, c) in enumerate(windows):
        dur = c - a
        v_parts.append(f"[0:v]trim=start={a:.3f}:end={c:.3f},setpts=PTS-STARTPTS[vm{i}]")
        v_parts.append(f"[1:v]trim=start={a:.3f}:end={c:.3f},setpts=PTS-STARTPTS[vt{i}]")
        ov = f"[vm{i}][vt{i}]overlay=x=0:y=0:eof_action=repeat"
        if a > 0.0:
            ov += f",fade=t=in:st=0:d={seam:g}"
        if i + 1 < n:
            ov += f",fade=t=out:st={max(dur - seam, 0.0):.3f}:d={seam:g}"
        v_parts.append(ov + f"[v{i}]")

        au = f"[0:a]atrim=start={a:.3f}:end={c:.3f},asetpts=PTS-STARTPTS"
        if a > 0.0:
            au += f",afade=t=in:st=0:d={seam:g}"
        if i + 1 < n:
            au += f",afade=t=out:st={max(dur - seam, 0.0):.3f}:d={seam:g}"
        elif tail_cut:
            au += f",afade=t=out:st={max(dur - TRIM_FADE_S, 0.0):.3f}:d={TRIM_FADE_S:g}"
        a_parts.append(au + f"[a{i}]")

    v_concat = "".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[vcat]"
    tail_filters: list[str] = []
    if hud_ass is not None:
        ass_opt = f"ass=filename={_ff_filter_escape(str(hud_ass))}"
        if fonts_dir is not None:
            ass_opt += f":fontsdir={_ff_filter_escape(str(fonts_dir))}"
        tail_filters.append(ass_opt)
    if tail_cut:
        kept_total = sum(c - a for a, c in windows)
        tail_filters.append(f"fade=t=out:st={max(kept_total - TRIM_FADE_S, 0.0):.3f}:d={TRIM_FADE_S:g}")
    if tail_filters:
        v_tail = "[vcat]" + ",".join(tail_filters) + "[v]"
        v_map = "[v]"
    else:
        v_tail = None
        v_map = "[vcat]"

    fc_parts = [*v_parts, v_concat]
    if v_tail is not None:
        fc_parts.append(v_tail)
    fc_parts.extend([*a_parts, "".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[a]"])
    ff_bin = ffmpeg_env.ffmpeg_cmd_name(require_libass=hud_ass is not None)
    return [
        ff_bin, "-y", "-loglevel", "error",
        "-i", str(src), "-i", str(clean_top),
        "-filter_complex", ";".join(fc_parts),
        "-map", v_map, "-map", "[a]",
        *v_enc, "-pix_fmt", b.pix_fmt, "-color_range", COLOR_RANGE, "-r", b.fps,
        *a_enc, "-ac", str(b.channels), "-ar", b.sample_rate, str(out),
    ]


def _write_collection_chapters(pl: Plan, ledger_parts: list[dict], total_duration: float) -> None:
    """当企划任一卷声明 `## 章节` 时，按实测账本与保留窗口推导合集 `07-chapters.txt`。"""
    from . import chapters

    specs: list[chapters.ChapterSpec | None] = []
    for p in pl.parts:
        sp = p.member / SCRIPT
        specs.append(chapters.parse_script_chapters(sp) if sp.is_file() else None)
    if not any(specs):
        return

    entries: list[tuple[float, str]] = []
    for idx, (p, chap_spec) in enumerate(zip(pl.parts, specs)):
        card_rec = ledger_parts[2 * idx]
        part_rec = ledger_parts[2 * idx + 1]
        clean_title = re.sub(r"^(?:\d{4}[-_]\d{1,2}[-_]\d{1,2}[-_.\s]+|\d+[-_.·\s]+)", "", p.name) or p.name
        entries.append((float(card_rec["offset"]), f"第{p.seq}卷 · {clean_title}"))
        if chap_spec is None:
            continue

        resolved = _resolve_member_chapters(p.member)
        if resolved is None:
            continue
        vol_total = resolved.total_duration
        if p.kept is not None:
            windows = p.kept
            tail_fade = TRIM_FADE_S if p.tail_cut else 0.0
        elif p.cut is not None:
            windows = [(0.0, float(p.cut))]
            tail_fade = TRIM_FADE_S
        else:
            windows = [(0.0, vol_total + 1.0)]
            tail_fade = 0.0

        part_offset = float(part_rec["offset"])
        for st, ed, title in chapters.episode_chapter_spans(resolved):
            mapped = chapters.map_chapter_to_kept(st, ed, windows, seam=p.seam, tail_fade=tail_fade)
            if mapped is not None:
                entries.append((part_offset + mapped[0], title))

    txt = chapters.format_chapters_txt(entries, total_duration)
    if txt:
        paths.atomic_write(pl.out_dir / CHAPTERS_TXT, txt)


def _ffmpeg(argv: list[str], runner: Runner, what: str) -> None:
    p = runner(argv)
    if p.returncode != 0:
        raise AssembleError(1, f"{what} 失败（ffmpeg 退出码 {p.returncode}）：{(p.stderr or '').strip()[-800:]}")


# ---------------------------------------------------------------- 主流程


def _fingerprint(files: list[Path]) -> dict[Path, tuple[int, int]]:
    return {f: (f.stat().st_size, f.stat().st_mtime_ns) for f in files}


def _lock(out_dir: Path) -> int:
    d = out_dir.joinpath(*LOCK[:-1])
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(d / LOCK[-1]), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise AssembleError(3, f"另一个总装正在用输出目录 {out_dir}（{'/'.join(LOCK)} 被占用）") from None
    return fd


def _build_parts_parallel(
    pl: Plan,
    cards: Path,
    work: Path,
    base: Base,
    video_enc: Sequence[str],
    audio_enc: Sequence[str],
    workers: int,
    runner: Runner,
    log: Callable[[str], None],
) -> list[tuple[str, str, Path, Path | None]]:
    """按卷并发构建过场卡与截尾/切除/顶栏重绘部件，严格按原卷序返回装配表；任一卷失败即取消并清理。"""
    tasks = list(enumerate(pl.parts, 1))
    cancel_ev = threading.Event()
    cancelable = _CancelableRunner(cancel_ev) if runner is default_runner else None
    part_runner: Runner = cancelable if cancelable is not None else runner
    state_lock = threading.Lock()
    created_files: list[Path] = []
    built: dict[int, list[tuple[str, str, Path, Path | None]]] = {}

    def safe_log(msg: str) -> None:
        with state_lock:
            log(msg)

    def track(path: Path) -> None:
        with state_lock:
            created_files.append(path)

    def trigger_cancel() -> None:
        if cancelable is not None:
            cancelable.abort()
        else:
            cancel_ev.set()

    def build_one(i: int, p: Part) -> list[tuple[str, str, Path, Path | None]]:
        if cancel_ev.is_set():
            return []
        try:
            entries: list[tuple[str, str, Path, Path | None]] = []
            card = cards / f"card_part{i}.mp4"
            track(card)
            _ffmpeg(
                card_argv(p.cover, card, base, video_enc=video_enc, audio_enc=audio_enc),
                part_runner,
                f"过场卡 card_part{i}",
            )
            entries.append((f"card_part{i}", "card", card, None))
            if cancel_ev.is_set():
                return []

            if p.kept is not None:
                cut = work / f"part{i}_cut.mp4"
                track(cut)
                reburn = _prepare_hud_reburn(p, p.kept, p.tail_cut, work, i, safe_log, base=base, runner=part_runner)
                if reburn is not None:
                    clean_top, hud_ass, fonts_dir = reburn
                    if hud_ass is not None:
                        track(hud_ass)
                    if cancel_ev.is_set():
                        return []
                    safe_log(f"  重算并重绘 part{i}_cut 顶栏（刀口触及章节区）")
                    _ffmpeg(
                        _hud_reburn_argv(
                            p.final, clean_top, cut, p.kept, p.seam, p.tail_cut, base, hud_ass, fonts_dir,
                            video_enc=video_enc, audio_enc=audio_enc,
                        ),
                        part_runner,
                        f"重绘顶栏 part{i}_cut",
                    )
                else:
                    if cancel_ev.is_set():
                        return []
                    spliced = _smart_splice_part(
                        p.final, cut, p.kept, p.seam, p.tail_cut, base, work, f"part{i}", part_runner,
                        video_enc=video_enc, audio_enc=audio_enc, cancel_ev=cancel_ev,
                    )
                    if not spliced:
                        if cancel_ev.is_set():
                            return []
                        _ffmpeg(
                            cut_argv(
                                p.final, cut, p.kept, p.seam, p.tail_cut, base,
                                video_enc=video_enc, audio_enc=audio_enc,
                            ),
                            part_runner,
                            f"切除 part{i}_cut",
                        )
                entries.append((f"part{i}_cut", "part", cut, p.member.resolve()))
            elif p.cut is not None:
                trimmed = work / f"part{i}_trimmed.mp4"
                track(trimmed)
                win = [(0.0, float(p.cut))]
                reburn = _prepare_hud_reburn(p, win, True, work, i, safe_log, base=base, runner=part_runner)
                if reburn is not None:
                    clean_top, hud_ass, fonts_dir = reburn
                    if hud_ass is not None:
                        track(hud_ass)
                    if cancel_ev.is_set():
                        return []
                    safe_log(f"  重算并重绘 part{i}_trimmed 顶栏（刀口触及章节区）")
                    _ffmpeg(
                        _hud_reburn_argv(
                            p.final, clean_top, trimmed, win, p.seam, True, base, hud_ass, fonts_dir,
                            video_enc=video_enc, audio_enc=audio_enc,
                        ),
                        part_runner,
                        f"重绘顶栏 part{i}_trimmed",
                    )
                else:
                    if cancel_ev.is_set():
                        return []
                    spliced = _smart_splice_part(
                        p.final, trimmed, win, p.seam, True, base, work, f"part{i}", part_runner,
                        video_enc=video_enc, audio_enc=audio_enc, cancel_ev=cancel_ev,
                    )
                    if not spliced:
                        if cancel_ev.is_set():
                            return []
                        _ffmpeg(
                            trim_argv(p.final, trimmed, p.cut, base, video_enc=video_enc, audio_enc=audio_enc),
                            part_runner,
                            f"截尾 part{i}_trimmed",
                        )
                entries.append((f"part{i}_trimmed", "part", trimmed, p.member.resolve()))
            else:
                entries.append((p.name, "part", p.final, p.member.resolve()))
            return entries
        except BaseException:
            # 失败线程在交还线程池前同步置位取消，避免同一工作线程在主线程醒来前拉起下一卷
            trigger_cancel()
            raise

    max_workers = max(1, min(workers, len(tasks)))
    first_exc: BaseException | None = None
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        fut_to_idx = {pool.submit(build_one, i, p): i for i, p in tasks}
        for fut in as_completed(fut_to_idx):
            idx = fut_to_idx[fut]
            try:
                built[idx] = fut.result()
            except CancelledError:
                continue
            except BaseException as exc:
                if first_exc is None:
                    first_exc = exc
                    trigger_cancel()
                    for other in fut_to_idx:
                        other.cancel()

    if first_exc is not None:
        for f in created_files:
            try:
                if f.exists():
                    f.unlink()
            except OSError:
                pass
        for i, _p in tasks:
            shutil.rmtree(work / f"splice_part{i}", ignore_errors=True)
        raise first_exc

    assembly: list[tuple[str, str, Path, Path | None]] = []
    for i, _p in tasks:
        assembly.extend(built[i])
    return assembly


def run(pl: Plan, runner: Runner = default_runner, log: Callable[[str], None] = print) -> int:
    _check_space(pl)
    for p in pl.parts:   # 拼接清单的每个路径先验（任何文件创建之前）
        concat_line(p.final)
    fd = _lock(pl.out_dir)
    tmp = pl.out_dir / TMP_FINAL
    try:
        sources = [f for p in pl.parts for f in (p.final, p.cover)]
        for p in pl.parts:
            ct = p.member / "_agent" / "hud_clean_top.mp4"
            if ct.is_file() and _inside(ct.resolve(), p.member.resolve()):
                sources.append(ct.resolve())
        before = _fingerprint(sources)
        base_streams = probe_streams(pl.parts[0].final, runner)
        max_b_frames = 0
        enc_tag = ""
        for p in pl.parts:
            bf, tag = _probe_video_codec_hints(p.final, runner)
            if bf > max_b_frames:
                max_b_frames = bf
            if "libx264" in tag.lower():
                enc_tag = tag
            elif not enc_tag and tag:
                enc_tag = tag
        base = base_from(base_streams, has_b_frames=max_b_frames, video_encoder_tag=enc_tag)
        video_enc = _part_video_enc_args(base)
        audio_enc = _part_audio_enc_args(base)
        workers = _assemble_workers(video_enc)
        cards, work = pl.out_dir / "cards", pl.out_dir / "work"
        cards.mkdir(exist_ok=True)
        work.mkdir(exist_ok=True)

        log("=== 保留窗口（删减清单 + 卷表片尾）===")
        for p in pl.parts:
            if p.kept is not None:
                desc = "保留 " + " ∪ ".join(f"[{a:.2f},{c:.2f})" for a, c in p.kept)
            elif p.cut is not None:
                desc = f"截到 {p.cut}s"
            else:
                desc = "完整保留"
            log(f"  {p.name} → {desc}")
        for w in pl.warnings:
            log(f"  ⚠ {w}")

        assembly = _build_parts_parallel(pl, cards, work, base, video_enc, audio_enc, workers, runner, log)

        log("=== 参数一致性自检 ===")
        want = signature(base_streams)
        for name, _k, f, _s in assembly:
            got = signature(probe_streams(f, runner))
            if got != want:
                diff = [f"  - {','.join(map(str, w))}" for w in want] + [f"  + {','.join(map(str, g))}" for g in got]
                raise AssembleError(1, f"编码参数不一致，禁止流拷贝拼接：{name}\n" + "\n".join(diff))
            log(f"  ✓ {name}")

        listing = work / "concat.txt"
        listing.write_text("".join(concat_line(f) for _n, _k, f, _s in assembly), encoding="utf-8")
        _ffmpeg(concat_argv(listing, tmp), runner, "concat 拼接")

        log("=== 自证：总长 = 部件之和、全片解码零报错 ===")
        durs = [probe_duration(f, runner) for _n, _k, f, _s in assembly]
        got_total = probe_duration(tmp, runner)
        if abs(got_total - sum(durs)) >= DURATION_TOLERANCE_S:
            raise AssembleError(1, f"总装时长 {got_total:.3f}s ≠ 部件之和 {sum(durs):.3f}s（容差 {DURATION_TOLERANCE_S}s）")
        _verify_decode(tmp, runner, log=log)

        if _fingerprint(sources) != before:
            changed = [str(f) for f, fp in before.items() if not f.exists() or _fingerprint([f])[f] != fp]
            raise AssembleError(1, "总装期间部件源文件变了（被重渲？），不替换、不写账本：" + "、".join(changed))
        os.replace(tmp, pl.target)

        parts, t = [], 0.0
        for (name, kind, f, src), d in zip(assembly, durs):
            rec = {"name": name, "path": str(f.resolve()), "kind": kind, "offset": round(t, 3), "duration": round(d, 3)}
            if src is not None:
                rec["src"] = str(src)
            parts.append(rec)
            t += d
        paths.atomic_write(pl.out_dir / LEDGER, json.dumps(
            {"total_duration": got_total, "parts": parts,
             "_note": "总装账本：部件实测窗口，由 pipeline.assemble 生成。别手改——"
                      "qc 的黑帧归因与静音豁免按 offset/duration 定位。"},
            ensure_ascii=False, indent=2))
        try:
            _write_collection_chapters(pl, parts, got_total)
        except (SystemExit, Exception) as exc:
            log(f"  ⚠ 跳过 {CHAPTERS_TXT} 生成：{exc}")
        log(f"  总长 {got_total:.2f}s，{len(parts)} 个部件，解码零报错；账本 {LEDGER}")
    finally:
        if tmp.exists():
            tmp.unlink()   # 自证没过的临时成片（本工序自己写的），旧成片原样保留
        os.close(fd)

    log("=== 收尾：pipeline.qc ===")
    return runner([sys.executable, "-m", "pipeline.qc", str(pl.out_dir)], capture=False).returncode


def main(argv: list[str] | None = None, runner: Runner = default_runner) -> int:
    a = _parser().parse_args(argv)
    try:
        pl = plan(a.project, a.out, a.replace)
        for line in preview_lines(pl):
            print(line)
        return run(pl, runner)
    except AssembleError as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
