"""成片质检（流程第 07 步）。

    python -m pipeline.qc data/episodes/<本期>

逐条实现 CLAUDE.md「质检门禁」，结果落 `06-check.log`，不达标非零退出。
**主观项（节奏、观感）不进门禁**——它们的根在稿子和排片上，
回第 02 / 05 步改，不在成片上补救。
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import ffmpeg_env, paths

# loudnorm 单遍归一的实测残差约 ±1，容差留点余量
LUFS_TARGET = paths.conf("audio.lufs", -16.0)
LUFS_TOL = paths.conf("audio.lufs_tolerance", 1.5)
TRUE_PEAK_MAX = paths.conf("audio.true_peak_max", -1.0)   # dBTP
AV_DRIFT_MAX = 0.5                     # 音画时长差，秒
AUDIO_PKT_GAP_MAX = 0.5                # AAC-LC 音频包总时长相对容器时长的最大允许缺口，秒。
                                        # 正常封装仅差 1 帧级编码预热（≤0.05s）；若渲染期滤镜重初始化
                                        # 丢弃 loudnorm 缓冲，会在容器内留下 ~3s/次的 PTS 断洞，
                                        # 容器时长仍与视频对齐，必须靠音频包数反推抓出静默丢包。
BLACK_MAX = 0.5                        # 单段纯黑上限，秒
BLACK_MAX_SP = 1.5                     # SP 特典素材（MV/Live，ADR-0010）的纯黑上限，秒。
                                        # 演唱会暗灯转场、艺术 MV 的 Fade to Black 是表达本身，
                                        # 按番剧的 0.5s 判会大面积误报——只对 clip 带 sp 标记
                                        # 的源放宽，普通番剧片段的门限不动
BLACK_MATCH_MIN = 0.35                 # 成片黑帧与源片黑段的重叠 ≥ 此值才算「源片自带」
                                        # 为什么不是 BLACK_MAX：切片 seek 有帧级误差
                                        # （0.04–0.08s），成片黑帧 0.5s 映射回源片最多
                                        # 偏出这么点，0.35 = 0.5 − 0.15 的容差。
                                        # 再低会把「源片有黑但没盖住成片黑」误认成内容。
FRAME_BOUND = 0.05                     # 成片位置相对排片的误差上界，秒。D145 起 render
                                        # 按成片时间轴的累计边界分帧，任一片段起点离计划
                                        # ≤ 半帧；常见帧率（23.976/24/29.97/30）一帧
                                        # ≤ 0.0417s，取 0.05 有余量。此前按「第 n 片累计
                                        # ≤ n×0.05」放宽，那是在容忍 D145 的累积漂移，
                                        # 卷三第 177 片的窗口放到 ±8.9 s，等于不核。
SILENCE_MAX = 2.0                      # 单段静音上限，秒
PAUSE_EXEMPT_TOL = 0.15                # 显式段尾停顿（manifest.pause_after）豁免窗口的单侧容差，秒。
                                        # 覆盖段尾 30ms 气口 + 淡出尾音 + 下段 30ms 起首气口 + AAC 帧量化（双侧 0.30s，
                                        # 仅对声明停顿 ≥ 1.7s 的段生效，避免把 1.2s 普通停顿放宽成 2.0s 漏洞）；
                                        # 静音区间必须整体落在 [seg_end - pause_after - tol, seg_end + tol] 内且
                                        # 持续时长 ≤ pause_after + 2*tol，防止异常丢音被误豁免。
BLACK_SRC_BUF = 0.3                    # 对照源片时前后各放宽的秒数
                                        # ffmpeg 快速 seek 会落在关键帧上，实际解码起点
                                        # 可能早于请求位置；不放宽会漏检紧贴边界的黑段。
BLACK_CLUSTER_GAP = 10.0               # 同源多处黑帧间距 ≤ 此秒数才合并为一次扫描窗口；
                                        # 此前按 [min, max] 整段扫，两处相隔 5 分钟的 0.5 s 黑帧
                                        # 会白解中间 319 s 1080p MKV（2026-11-27 EP1 实测占 qc 18.4%）。
ASSEMBLY = "04-assembly.json"   # 总装期部件账本（assemble.sh 写，qc 读）


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    skipped: bool = False   # 缺前置文件或拿不到可证伪信息时跳过（S4/S9）。**不算通过**，见下方 main

    def __post_init__(self) -> None:
        if self.skipped and self.ok:
            raise ValueError(f"skipped Check({self.name!r}) 不得标为 ok=True（S9：跳过不是通过）")

    @classmethod
    def skip(cls, name: str, detail: str) -> Check:
        """构造不可证伪 / 缺前置时的跳过项（S4 跳过不定罪 + S9 跳过不算通过）。"""
        return cls(name, False, detail, skipped=True)


def _run(cmd: list[str]) -> tuple[str, int]:
    """跑 ffmpeg 并回收 (stderr, 退出码)——检测类滤镜的输出都在 stderr 上。

    退出码必须跟回来：blackdetect/silencedetect 失败时 stderr 里没有结果行，
    只看输出会把「检测器跑不动」当成「没检出」判 PASS——文件坏到门禁最该
    报警的时候反而全绿（2026-08-16 审计 2-4）。
    """
    p = subprocess.run(cmd, capture_output=True, text=True)
    return p.stderr, p.returncode


def _tail(err: str) -> str:
    """stderr 的最后一行（截断）——失败详情给一条就够定位，不给半屏日志。"""
    lines = [ln for ln in err.strip().splitlines() if ln.strip()]
    return lines[-1][:120] if lines else ""


def _probe(video: Path, entries: str, stream: str) -> str:
    return subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-select_streams", stream,
         "-show_entries", entries, "-of", "csv=p=0", str(video)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def _duration(video: Path, stream: str) -> float:
    """时长。先问流，问不到退到容器。

    `stream=duration` 不是所有容器都填——某些 mkv/mp4 只在 format 上有。
    初版直接 `float(空串)` 抛 ValueError，报错信息对用户毫无意义
    （只会看到一行 `could not convert string to float: ''`）。
    """
    raw = _probe(video, "stream=duration", stream).split(",")[0].strip()
    if not raw or raw == "N/A":
        raw = subprocess.run(
            [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(video)],
            capture_output=True, text=True, check=True).stdout.strip()
    if not raw or raw == "N/A":
        raise SystemExit(f"FAIL 读不到 {video} 的 {stream} 时长，文件可能损坏")
    return float(raw)


def _audio_packet_check(video: Path, adur: float) -> Check | None:
    """校验 AAC-LC 音频流实际编码帧覆盖时长与容器时长一致，捕获 PTS 断洞/滤镜重建静默丢包。

    拿不到可证伪的 `nb_frames`/`sample_rate`（如无帧数头容器或非 AAC-LC 编码）时返回 None，
    遵循判据 4「拿不到能证伪信息时跳过、不定罪」。
    """
    p = subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=codec_name,profile,sample_rate,nb_frames",
         "-of", "json", str(video)],
        capture_output=True, text=True, check=False,
    )
    if p.returncode != 0 or not p.stdout.strip():
        return None
    try:
        info = json.loads(p.stdout)
    except ValueError:
        return None
    if not isinstance(info, dict):
        return None
    streams = info.get("streams") or []
    if not streams or not isinstance(streams[0], dict):
        return None
    st = streams[0]
    if str(st.get("codec_name", "")).lower() != "aac":
        return None
    prof = str(st.get("profile", "")).lower()
    # 仅 AAC-LC 恒定每帧 1024 样本；HE-AAC/SBR(2048)、LD/ELD(480/512) 帧长不同，按判据 4 跳过不定罪
    if prof not in ("lc", ""):
        return None
    try:
        sr = int(st["sample_rate"])
        nb = int(st["nb_frames"])
    except (KeyError, TypeError, ValueError):
        return None
    if sr <= 0 or nb <= 0:
        return None
    pkt_dur = nb * 1024 / sr
    missing = adur - pkt_dur
    ok = missing <= AUDIO_PKT_GAP_MAX
    detail = (
        f"{nb} 包覆 {pkt_dur:.2f}s / 容器 {adur:.2f}s"
        if ok
        else f"缺失 {missing:.2f}s（{nb} 包仅覆 {pkt_dur:.2f}s / 容器 {adur:.2f}s，疑似滤镜重建丢包）"
    )
    return Check("音频轨包连续", ok, detail)


def _map_black_to_sources(blacks: list[tuple[float, float]],
                          plan: dict,
                          seg_starts: dict[int, float] | None = None
                          ) -> list[tuple[str, float, float, float, float, int, int]]:
    """成片黑帧区间 → 它覆盖的源片段引用。

    成片 = 各段 clips 按顺序拼接（与 render.py 同一份 plan、同一套顺序，
    时间轴才会对得上）。返回
    [(源路径, 源区间起点, 源区间终点, 成片区间起点, 成片区间终点, 累计片段序号, 黑帧序号)]；
    黑帧跨片段边界时一个黑帧映射出多条。片段序号从 1 起；黑帧序号用于把同一条黑
    在多个片段上的映射归拢起来判整体（见 `_black_defects`）。

    段落起点取 `seg_starts`（段落号 → 成片起点）：试听型带音乐段偏移，否则段落连续
    假设会把黑帧映射到错误的源位置（2026-08-16 实测：段落 1 的转场黑被映射到 467s
    报「源无黑」）；普通期是配音实测时长累计（`_voice_starts`），与 render 同口径。

    已知边界（2026-08-16 审计 2-36，核实后有意不修）：音乐段（段落间隙）
    的黑帧不映射不判定——OP/ED 画面自带黑场是内容；要判需把 render 的
    画面段源（_still_frames 的 visual/定格信息）接进 qc，影响面大于收益。
    """
    out: list[tuple[str, float, float, float, float, int, int]] = []
    idx = 0
    t = 0.0
    for seg in plan["segments"]:
        # 试听型：段落起点从音乐时间轴来（含音乐段偏移）；
        # 连续模式（seg_starts=None）：t 自然累计，行为与旧版一致。
        if seg_starts is not None:
            t = seg_starts.get(seg["index"], t)
        for clip in seg["clips"]:
            idx += 1
            # ok_extended 段的末片含定格延展（extend）：占成片时间但不读源片，
            # 映射区间按 dur+extend 推，源区间仍只到 dur 为止
            lo, hi = t, t + clip["dur"] + clip.get("extend", 0.0)
            for bi, (b0, b1) in enumerate(blacks):
                if b1 > lo and b0 < hi:                 # 有交集
                    # 源区间两头都夹在真实素材段内：定格延展区（extend）不读源片，
                    # 映射到源片末帧一个点，不造出倒置区间
                    out.append((
                        clip["source"],
                        clip["start"] + min(clip["dur"], max(0.0, b0 - lo)),
                        clip["start"] + min(clip["dur"], b1 - lo),
                        max(b0, lo), min(b1, hi),
                        idx, bi,
                    ))
            t = hi
    return out


def _seg_starts(mplan: dict | None, audio: list[dict] | None) -> dict[int, float] | None:
    """黑帧映射用的段落成片起点：试听型取音乐时间轴，普通期取配音时长累计。"""
    if mplan:
        return {s["index"]: s["start"] for s in mplan["segments"]}
    return _voice_starts(audio)


def _voice_starts(audio: list[dict] | None) -> dict[int, float] | None:
    """普通期段落的成片起点 = 配音实测时长累计（render 拼人声轨与分帧同一口径，D145）。

    没有 manifest 时返回 None，按片段时长连续累计（旧口径）。
    """
    if not audio:
        return None
    out, t = {}, 0.0
    for a in audio:
        out[a["index"]] = t
        t += a["duration"]
    return out


def _source_black_covers(src_blacks: list[tuple[float, float]],
                         src_lo: float, src_hi: float) -> bool:
    """源片黑段与映射区间的重叠 ≥ 门槛，认定成片黑帧是源片自带。

    源片同样的黑场转场是内容——情绪停顿、转场黑场，成片原样带进来，
    不该算渲染缺陷。
    """
    return any(min(s, src_hi) - max(s0, src_lo) >= BLACK_MATCH_MIN
               for s0, s in src_blacks)


def _mapped_covered(span: tuple[str, float, float, float, float, int],
                    src_blacks: list[tuple[float, float]]) -> bool:
    """一条映射是否被源片黑段覆盖，映射位置允许偏出 FRAME_BOUND。

    render 按成片时间轴分帧（D145），片段起点离排片 ≤ 半帧，不随片段序号累积。
    """
    _, slo, shi, _, _, _idx = span
    return _source_black_covers(src_blacks, slo - FRAME_BOUND, shi + FRAME_BOUND)


def black_max_for_pool(pool: str | None = None) -> float:
    """按素材池解析单段纯黑上限（纯函数）：`qc.black_max_by_pool.<池>` 优先，默认保持 `BLACK_MAX`（0.5s）。"""
    if pool:
        by_pool = paths.conf("qc.black_max_by_pool", {})
        if isinstance(by_pool, dict) and pool in by_pool:
            raw = by_pool[pool]
            if isinstance(raw, bool):
                raise SystemExit(f"FAIL qc.black_max_by_pool.{pool} 必须是正数，收到 {raw!r}")
            try:
                val = float(raw)
            except (TypeError, ValueError) as exc:
                raise SystemExit(
                    f"FAIL qc.black_max_by_pool.{pool} 必须是正数，收到 {raw!r}"
                ) from exc
            if not math.isfinite(val) or val <= 0:
                raise SystemExit(f"FAIL qc.black_max_by_pool.{pool} 必须是正数，收到 {raw!r}")
            return val
    return BLACK_MAX


def _pool_of(episode: Path, plan: dict | None = None) -> str | None:
    """尽最大努力获取本期所属素材池名（用于读取池级门限配置）；取不到返回 None。"""
    if isinstance(plan, dict):
        if plan.get("anime"):
            return str(plan["anime"])
        for seg in plan.get("segments") or ():
            for clip in seg.get("clips") or ():
                if clip.get("anime"):
                    return str(clip["anime"])
    from . import bgm

    return bgm.anime_of(episode)


def _black_defects(mapped: list[tuple[str, float, float, float, float, int, int]],
                   covered: set[tuple],
                   sp_srcs: set[str] | frozenset = frozenset(),
                   *,
                   black_max: float | None = None) -> list[tuple[str, float, float, float, float]]:
    """按「一条黑」聚合，返回未覆盖时长超门限的黑场（的未覆盖映射）。

    判据要的是**一段连续黑的未覆盖部分 ≥ 门槛**，不是逐片段看。黑帧跨切片
    边界时，边界上一两帧的暗场可能落进相邻片段，而源片只在主片段里有转场黑：
    逐片段查会把整段源转场误判成缺陷（2026-08-10 实测：源片淡出黑 1.45s
    接邻片段首帧 0.13s 暗场，被判「源无黑」）。

    `sp_srcs`（2026-09-07）：SP 特典素材（MV/Live）的源路径集合。这些源里的
    暗场按 BLACK_MAX_SP 判——演唱会暗灯/艺术 MV 的黑场转场是表达本身；
    普通番剧片段仍按 BLACK_MAX（或池级 `qc.black_max_by_pool`）。同一条黑跨两类源时分类各自汇总各自判。
    """
    limit = BLACK_MAX if black_max is None else float(black_max)
    sp_limit = max(BLACK_MAX_SP, limit)
    by_black: dict[int, list] = {}
    for span in mapped:
        by_black.setdefault(span[6], []).append(span)
    defects: list[tuple[str, float, float, float, float]] = []
    for spans in by_black.values():
        un = [s for s in spans if s not in covered]
        un_norm = [s for s in un if s[0] not in sp_srcs]
        un_sp = [s for s in un if s[0] in sp_srcs]
        if sum(f1 - f0 for _, _, _, f0, f1, _, _ in un_norm) >= limit:
            defects.extend((src, flo, fhi, slo, shi)
                           for src, slo, shi, flo, fhi, _, _ in un_norm)
        if sum(f1 - f0 for _, _, _, f0, f1, _, _ in un_sp) >= sp_limit:
            defects.extend((src, flo, fhi, slo, shi)
                           for src, slo, shi, flo, fhi, _, _ in un_sp)
    return defects


def _parse_silences(stderr: str, *, end_dur: float | None = None) -> list[tuple[float, float]]:
    """解析 ffmpeg silencedetect 的 stderr（兼容 ffmpeg 7/8 带 `[silencedetect @ 0x...]` 前缀的换行格式）。

    原正则 `silence_start: ...\\s+silence_end: ...` 在 ffmpeg 8 下因第二行开头带滤镜前缀恒返回空，
    导致静音门禁静默失效。按 token 顺序配对可同时兼容前缀、交错的 loudnorm 日志及片尾未闭合静音。
    """
    out: list[tuple[float, float]] = []
    start: float | None = None
    for m in re.finditer(r"silence_(start|end):\s*([\d.]+)", stderr):
        kind, val = m.group(1), float(m.group(2))
        if kind == "start":
            start = val
        elif start is not None:
            out.append((start, val))
            start = None
    if start is not None and end_dur is not None and end_dur >= start:
        out.append((start, end_dur))
    return out


def _pause_exempt_wins(
    audio: list[dict] | None,
    seg_starts: dict[int, float] | None,
) -> list[tuple[float, float, float]]:
    """根据 manifest 中声明的段尾停顿（`pause_after`）计算允许豁免的成片静音窗口。

    返回 `(lo, hi, max_dur)`：仅对有限且非负、且足以触及 `SILENCE_MAX` 的声明停顿（≥ 1.7s）
    生成有界窗口；普通短停顿（如 0.72s / 1.08s / 1.2s）及非法 NaN/Inf 均不生成豁免窗口。
    """
    if not audio or not seg_starts:
        return []
    wins: list[tuple[float, float, float]] = []
    for a in audio:
        p = a.get("pause_after")
        if not isinstance(p, (int, float)) or isinstance(p, bool):
            continue
        pause_s = float(p)
        if not math.isfinite(pause_s) or pause_s < 0:
            continue
        max_dur = pause_s + 2 * PAUSE_EXEMPT_TOL
        if max_dur < SILENCE_MAX:
            continue
        s0 = seg_starts.get(a["index"])
        if s0 is None:
            continue
        dur = float(a["duration"])
        if not (math.isfinite(float(s0)) and math.isfinite(dur)):
            continue
        seg_end = float(s0) + dur
        wins.append((max(0.0, seg_end - pause_s - PAUSE_EXEMPT_TOL), seg_end + PAUSE_EXEMPT_TOL, max_dur))
    return wins


def _assembly_pause_exempt_wins(asm: dict) -> list[tuple[float, float, float]]:
    """总装期汇总各分期 manifest 中声明的长段尾停顿窗口（按部件 offset 平移）。"""
    wins: list[tuple[float, float, float]] = []
    for part in asm.get("parts", []):
        if part.get("kind") != "part" or not part.get("src"):
            continue
        ep = Path(part["src"])
        mf_path = ep / "03-audio" / "manifest.json"
        if not mf_path.is_file():
            continue
        try:
            part_audio = json.loads(mf_path.read_text(encoding="utf-8")).get("segments") or []
        except (OSError, ValueError):
            continue
        part_mplan = _music_plan(ep)
        part_starts = _seg_starts(part_mplan, part_audio)
        offset = float(part.get("offset") or 0.0)
        part_end = offset + float(part.get("duration") or 0.0)
        for lo, hi, max_dur in _pause_exempt_wins(part_audio, part_starts):
            glo = offset + lo
            if glo < part_end:
                wins.append((glo, min(offset + hi, part_end + PAUSE_EXEMPT_TOL), max_dur))
    return wins


def _silence_exempt(start: float, end: float, song_ends, card_wins, pause_wins=()) -> bool:
    """这段静音是不是设计出来的。

    1. 歌曲自然收尾（fade 尾音 < -45dB）不是缺陷——静音区间尾部对齐某个
       音乐事件终点就豁免（2026-08-16 实测：Planetes 自然收尾 793.6s、
       Departures 尾段 428.1s）。
    2. 总装期的章节卡是 3 秒**设计出来的**静音桥接，卡前后各一期的片尾淡出
       自然落进 -45dB 阈值内。桥接要能被声明（`04-assembly.json` 里 kind=card
       的部件窗口）才豁免：写死的豁免清单等于把门禁关掉。
    3. 稿件显式声明的长段尾停顿（`停顿: 2.0`–`3.0` → manifest `pause_after`）：
       在无 BGM 期会触及 2.0s 静音检测，仅当静音区间完整落入该段声明停顿窗口且
       持续时长不超过 `pause_after + 2*PAUSE_EXEMPT_TOL` 时豁免。
    """
    if any(abs(end - x) <= 0.5 for x in song_ends):
        return True
    if any(start < hi and end > lo for lo, hi in card_wins):
        return True
    for win in pause_wins:
        lo, hi = win[0], win[1]
        max_dur = win[2] if len(win) >= 3 else (hi - lo)
        if lo <= start and end <= hi and (end - start) <= max_dur + 1e-6:
            return True
    return False


def assembly_ledger(episode: Path) -> dict | None:
    """总装期账本（`00-*/assemble.sh` 产物）：部件实测窗口。不是总装期返回 None。

    总装期是「把已交付的成片拼起来」，没有自己的 `02-script.md`、也没有自己的
    `04-clips.approved.json`：它的排片基准与黑帧来源都是**三部曲成片本身**。
    账本里的 offset/duration 由 `assemble.sh` 用 ffprobe 实测写入——施工图上
    的期望值不算依据（二期实测与期望差 44 秒）。
    """
    p = episode / ASSEMBLY
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _cluster_black_windows(
    spans: list[tuple],
    *,
    max_gap: float = BLACK_CLUSTER_GAP,
) -> list[tuple[float, float]]:
    """把同一源片/部件的多个黑帧映射区间按间隙聚成紧凑检测窗口 [(lo, hi), ...]。

    每条映射先各自放宽 FRAME_BOUND + BLACK_SRC_BUF 并夹到 >= 0；间距 ≤ max_gap 的合并为
    同一窗口（省掉重复启进程），间距更大的拆成独立短窗（避免两头黑帧把中间数分钟正片白解一遍）。
    """
    pad = FRAME_BOUND + BLACK_SRC_BUF
    wins = sorted((max(0.0, s[1] - pad), s[2] + pad) for s in spans)
    if not wins:
        return []
    merged: list[list[float]] = [[wins[0][0], wins[0][1]]]
    for lo, hi in wins[1:]:
        if lo <= merged[-1][1] + max_gap:
            if hi > merged[-1][1]:
                merged[-1][1] = hi
        else:
            merged.append([lo, hi])
    return [(lo, hi) for lo, hi in merged]


def _probe_source_blacks(
    by_src: dict[str, list[tuple]],
    *,
    black_max: float | None = None,
) -> tuple[set[tuple], list[str]]:
    """对分组后的源片/部件跑分段黑帧对照，返回 (已覆盖映射集合, 失败源说明列表)。

    源片检测门槛取 `min(BLACK_MAX, limit)`：当电影池放宽成片 `black_max`（如 1.2s）时，
    两段源片各含 0.7s 合法转场黑拼成 1.4s 黑场，成片按 1.2s 检出，若源片也按 1.2s 扫会漏检
    0.7s 导致误报；按 0.5s 扫才能准确对照回两段合法源黑。
    """
    limit = BLACK_MAX if black_max is None else min(BLACK_MAX, float(black_max))
    tasks: list[tuple[str, float, float]] = [
        (src, lo, hi)
        for src, spans in by_src.items()
        for lo, hi in _cluster_black_windows(spans)
    ]
    if not tasks:
        return set(), []

    def _check_one(item: tuple[str, float, float]) -> tuple[str, list[tuple[float, float]], str | None]:
        src, lo, hi = item
        err, rc = _run([
            ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-ss", f"{lo:.3f}",
            "-t", f"{hi - lo:.3f}", "-i", src, "-vf",
            f"blackdetect=d={limit}:pic_th=0.98", "-an",
            "-f", "null", "-",
        ])
        if rc != 0:
            return src, [], f"{Path(src).name}：ffmpeg 退出码 {rc}（{_tail(err)}）"
        blacks = [
            (lo + a, lo + b)
            for a, b in ffmpeg_env.parse_blackdetect(err)
        ]
        return src, blacks, None

    if len(tasks) == 1:
        results = [_check_one(tasks[0])]
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(tasks))) as pool:
            results = list(pool.map(_check_one, tasks))

    blacks_by_src: dict[str, list[tuple[float, float]]] = {}
    src_errs: list[str] = []
    for src, found, err_msg in results:
        if err_msg is not None:
            src_errs.append(err_msg)
            continue
        blacks_by_src.setdefault(src, []).extend(found)

    covered: set[tuple] = set()
    for src, spans in by_src.items():
        src_blacks = blacks_by_src.get(src)
        if not src_blacks:
            continue
        covered |= {span for span in spans if _mapped_covered(span[:6], src_blacks)}
    return covered, src_errs


def _assembly_black_spans(blacks: list[tuple[float, float]], asm: dict
                          ) -> tuple[list, list, list]:
    """总装期的黑帧归因：成片黑帧 → 落在哪个部件 → 该部件同位置的黑帧。

    判据不变（成片黑帧必须能对照回它的来源），变的是「来源」：流拷贝这一刀
    切不出新黑场，切出来的黑只可能是某一期成片自带的。

    返回 `(mapped, inherited, src_errs)`；`inherited` 是被部件覆盖的
    (部件路径, 成片起点, 成片终点)——它不是「这里放行」，进 detail 让读者看见
    「这一处黑是某一期已经记过的那个」。部件查不动就记 src_errs（宁严勿松）。
    """
    mapped: list[tuple] = []
    by_part: dict[str, list[tuple]] = {}
    for bi, (b0, b1) in enumerate(blacks):
        for p in asm["parts"]:
            lo, hi = p["offset"], p["offset"] + p["duration"]
            if b1 <= lo or b0 >= hi:
                continue
            flo, fhi = max(b0, lo), min(b1, hi)
            span = (p["path"], flo - lo, fhi - lo, flo, fhi, 1, bi)
            mapped.append(span)
            by_part.setdefault(p["path"], []).append(span)

    covered, src_errs = _probe_source_blacks(by_part)

    defects = _black_defects(mapped, covered)
    inherited = [(s[0], s[3], s[4]) for s in mapped if s in covered]
    return defects, inherited, src_errs


def _music_plan(episode: Path) -> dict | None:
    """含 `## 音乐段` 或 `## 原声段` 时的统一时间轴；纯口播普通期返回 None。

    三审 S2'：qc 的「与排片一致」基准是 04-clips 的段落排片（222.6s），
    试听型/原声段成片按统一时间轴铺，拿旧基准卡必 FAIL——基准要跟着
    时间轴走。黑帧映射的段落起点、静音豁免的块尾位置也在这里拿。
    解析失败/缺前置直接报错，不静默回退（跳过不是通过）。
    """
    from . import music
    script = episode / "02-script.md"
    if not script.exists():
        return None
    has_music = bool(music.parse_script_music(script))
    has_sb = bool(music.parse_script_soundbites(script))
    if not has_music and not has_sb:
        return None
    mf = episode / "03-audio" / "manifest.json"
    if not mf.exists():
        raise SystemExit(f"FAIL 试听型/原声段质检需要 {mf}")
    manifest = json.loads(mf.read_text(encoding="utf-8"))
    block = music.load_tracks_multi(episode) if has_music else {"tracks": {}}
    return music.build_timeline(episode, manifest, block)


def _music_join_checks(video: Path, mplan: dict) -> list[Check]:
    """同曲「铺底 → 前景」的接缝必须无跳拍（D185）。

    稿子只写歌名和「从这里起铺」，铺多长由实际配音决定，接缝要落在前景起点上。
    旧实现按手填的整秒铺底，接缝与前景差 50–505 ms，成片在音量切换处重放或跳过
    一小段。这里测**成片音轨**在接缝前后各自对应到曲库原曲的位置，两者差超过一帧
    （24fps 41.7 ms）就报——稿子里的数字对不对不构成证据，只有成片算。
    """
    from . import music_sync as msy
    from . import paths as paths_mod
    joins = [(tr, i, ev) for tr in (mplan.get("tracks") or [])
             for i, ev in enumerate(tr["events"]) if ev.get("join")]
    if not joins:
        return []
    name = "同曲衔接不跳拍"
    blocks_by_label = {b["label"]: b for b in (mplan.get("blocks") or []) if "label" in b}
    full_cache: dict[str, object] = {}
    rows, bad, skipped = [], [], []
    for tr, idx, ev in joins:
        seam = ev["at"] + (ev["t1"] - ev["t0"])
        nxt_ev = next(
            (e for e in tr["events"][idx + 1:]
             if e.get("vol") == "foreground" and abs(e["at"] - seam) < 1e-6),
            None,
        )
        if nxt_ev is not None:
            fg_dur = nxt_ev["t1"] - nxt_ev["t0"]
        elif ev["join"] in blocks_by_label:
            fg_dur = float(blocks_by_label[ev["join"]]["dur"])
        else:
            skipped.append(f"{ev['join']} 找不到紧接的前景段")
            continue
        w_pre = min(6.0, seam, ev["t1"], ev["t1"] - ev["t0"])
        w_post = min(6.0, fg_dur)
        if min(w_pre, w_post) < 1.5:
            skipped.append(f"{ev['join']} 接缝可用窗不足 1.5s（前 {w_pre:.1f}s / 后 {w_post:.1f}s）")
            continue
        try:
            # 整曲不截断：既防止旁白下局部重复段落抢峰，也给接缝正向跳拍留足搜索余量。
            key = str(tr["path"])
            if key not in full_cache:
                full_cache[key] = msy.audio(paths_mod.ROOT / tr["path"], 0)
            full = full_cache[key]
            pre_lag = msy.lag(full, msy.audio(video, seam - w_pre, w_pre),
                              ev["t1"] - w_pre, max_jump=1.0)
            post_lag = msy.lag(full, msy.audio(video, seam, w_post),
                               ev["t1"], max_jump=1.0)
            jump = post_lag - pre_lag
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            skipped.append(f"{ev['join']} {exc}")
            continue
        line = f"{ev['join']} {jump * 1000:+.0f}ms"
        rows.append(line)
        if abs(jump) > 0.042:
            bad.append(line)
    if bad:
        return [Check(name, False, "接缝跳拍：" + "；".join(bad)
                      + (f"。另有不可判定：{'；'.join(skipped[:2])}" if skipped else "")
                      + "。铺底起点由前景区间反推，手填整秒对不上配音实测时长；"
                        "确要断开就写「同曲衔接: 跳转」")]
    if skipped:
        return [Check.skip(name, f"跳过不可判定：{'；'.join(skipped[:2])}"
                                f"（已测 {'；'.join(rows) or '无'}）")]
    return [Check(name, True, "接缝偏移 " + "；".join(rows))]


def _music_sync_checks(video: Path, mplan: dict) -> list[Check]:
    """「MV同步: 是」的块：画面必须落在成片此刻正在唱的位置（D185）。

    直接解码**成片音轨**反查 MV 里同一段音乐的位置，再比对成片那一刻与 MV 那一点的画面。
    稿件里的手填时间码只作参考、不参与成片，因此这里绝不拿手填时间码卡通过条件。
    """
    from . import music_sync as msy
    blocks = [b for b in (mplan.get("blocks") or []) if b.get("mv_sync")]
    if not blocks:
        return []
    name = "MV 音画同步"
    rows, bad = [], []
    for b in blocks:
        tag, _start_s = b["visual"].rsplit(None, 1)
        trim = 0.5 if b["dur"] >= 6.0 else 0.0
        clip_start = b["start"] + trim
        clip_dur = b["dur"] - 2 * trim
        fps = 5
        win = min(14.0, max(1.0, clip_dur - 1.0))
        off = max(0.0, (clip_dur - win) / 2)
        try:
            src, length, _gap, mv = msy.load_mv(video.parent, tag)
            actual = msy.locate(mv, msy.audio(video, clip_start, clip_dur))
            pad_pre = min(2.0, actual + off)
            pad_post = min(2.0, max(0.0, length - (actual + off + win)))
            fv = msy.frames(video, clip_start + off, win, fps)
            fm = msy.frames(src, actual + off - pad_pre, win + pad_pre + pad_post, fps)
            res = msy.visual_match(fm, fv, fps, pad_pre)
        except (ValueError, OSError, subprocess.CalledProcessError, SystemExit) as exc:
            bad.append(f"{b['label']}：{exc}")
            continue
        if res is None:
            bad.append(f"{b['label']}：画面过平，无法比对")
            continue
        r0, rb, dt = res
        drifted = abs(dt) >= 0.2 and rb >= 0.6 and (rb - r0) > 0.05
        mv_pos = max(0.0, actual - trim)
        line = (f"{b['label']} MV {mv_pos:.2f}s（画面相关 {r0:.2f}"
                + (f"，偏移 {dt:+.2f}s 处 {rb:.2f}" if drifted else "") + "）")
        rows.append(line)
        if r0 < 0.70 or drifted:
            bad.append(line)
    if bad:
        return [Check(name, False, "；".join(bad)
                      + "。同步块的画面起点由渲染按波形定，手填时间码不参与；"
                        "MV 与曲库版不同（剪辑、现场版）时删掉这一行按手填画面走")]
    return [Check(name, True, "；".join(rows))]


def check(video: Path, plan: dict | None = None,
          audio: list[dict] | None = None) -> list[Check]:
    out: list[Check] = []
    asm = assembly_ledger(video.parent)
    # 音乐时间轴一次解析，多处复用（与排片一致 / 黑帧映射 / 静音豁免），
    # 不重复 parse 稿件与 build_timeline
    mplan = _music_plan(video.parent)

    vdur = _duration(video, "v:0")
    adur = _duration(video, "a:0")

    out.append(Check("音画时长对齐",
                     abs(vdur - adur) < AV_DRIFT_MAX,
                     f"画面 {vdur:.3f}s（{vdur / 60:.2f} 分钟）/ 音频 {adur:.3f}s 差 {abs(vdur - adur) * 1000:.0f}ms"))
    pkt_chk = _audio_packet_check(video, adur)
    if pkt_chk is not None:
        out.append(pkt_chk)
    if mplan:
        out += _music_join_checks(video, mplan) + _music_sync_checks(video, mplan)

    if plan or asm:
        if mplan:
            want, basis = mplan["total_duration"], "排片"
        elif plan:
            want, basis = plan["total_duration"], "排片"
        else:
            # 总装期没有自己的排片，基准 = 各部件实测时长之和：
            # 账本数字由 assemble.sh 用 ffprobe 探出来，不是施工图上的期望值。
            want, basis = asm["total_duration"], f"总装账本 {len(asm['parts'])} 部件之和"
        out.append(Check("与排片一致",
                         abs(vdur - want) < AV_DRIFT_MAX,
                         f"{basis} {want:.3f}s 成片 {vdur:.3f}s 差 {abs(vdur - want) * 1000:.0f}ms"))
    else:
        out.append(Check("与排片一致", False,
                         "跳过：没有 04-clips.approved.json", skipped=True))

    # 音视频两路并行扫描（2026-11-27 实证优化）：
    # 1. 音频侧必须加 `-vn`（此前漏传导致 loudnorm 与 silencedetect 各自全片软解 1080p 视频）；
    #    用 `asplit=2` 并行分支同时跑 loudnorm 与 silencedetect（不可串接，否则 loudnorm 改电平门限）。
    # 2. 视频侧 `blackdetect` 仅解码画面（`-an`），与音频侧并发执行，28.6 分钟长片实测 95s → 35s（2.7×）。
    ff_bin = ffmpeg_env.ffmpeg_cmd_name()
    audio_cmd = [
        ff_bin, "-nostdin", "-i", str(video), "-vn",
        "-filter_complex",
        f"[0:a]asplit=2[a1][a2];[a1]loudnorm=print_format=json[o1];"
        f"[a2]silencedetect=n=-45dB:d={SILENCE_MAX}[o2]",
        "-map", "[o1]", "-map", "[o2]", "-f", "null", "-",
    ]
    black_max = black_max_for_pool(_pool_of(video.parent, plan))
    video_cmd = [
        ff_bin, "-nostdin", "-i", str(video), "-vf",
        f"blackdetect=d={black_max}:pic_th=0.98", "-an", "-f", "null", "-",
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_aud = pool.submit(_run, audio_cmd)
        f_vid = pool.submit(_run, video_cmd)
        err_a, rc_a = f_aud.result()
        err_v, rc_v = f_vid.result()

    # 响度与削波：用第二遍 loudnorm 的测量结果，不改文件（优先匹配完整 4 键，至少须含 input_i/input_tp 防 KeyError）
    loud_doc = (
        ffmpeg_env.extract_loudnorm_json(err_a, required_keys=("input_i", "input_tp"))
        if rc_a == 0
        else None
    )
    if rc_a != 0:
        out.append(Check("响度测量", False,
                         f"ffmpeg 退出码 {rc_a}：{_tail(err_a)}"))
    elif loud_doc is not None:
        i, tp = float(loud_doc["input_i"]), float(loud_doc["input_tp"])
        out.append(Check(f"响度 {LUFS_TARGET}±{LUFS_TOL} LUFS",
                         abs(i - LUFS_TARGET) <= LUFS_TOL, f"{i:.2f} LUFS"))
        out.append(Check(f"真峰值 ≤ {TRUE_PEAK_MAX} dBTP",
                         tp <= TRUE_PEAK_MAX, f"{tp:.2f} dBTP"))
    else:
        out.append(Check("响度测量", False, "loudnorm 没吐出 JSON，检查 ffmpeg 构建"))

    # 黑帧。**判据：成片黑帧必须能对照回源片段。**
    # 动画的黑场转场是内容不是故障——源片转场原样带进成片，会被 blackdetect
    # 误报成缺陷（2026-08-09 实证：S01E07 两句台词间的情绪停顿黑场 0.54s、
    # S03E12 台词开口处的转场黑场 0.71s，源片同样黑）。
    # 所以成片黑帧映射回源区间，源片同样黑 = 内容，通过；成片独有黑 = 渲染
    # 缺陷，拦截。没 plan 时退回旧行为：无源可对照，宁严勿松。
    seg_starts = _seg_starts(mplan, audio)
    blacks = ffmpeg_env.parse_blackdetect(err_v) if rc_v == 0 else []
    probe_err = None if rc_v == 0 else f"ffmpeg 退出码 {rc_v}：{_tail(err_v)}"
    defects: list[tuple[str, float, float, float, float]] = []
    src_errs: list[str] = []
    inherited: list[tuple[str, float, float]] = []   # 总装期：继承自分期成片的黑场
    if blacks:
        if asm:
            defects, inherited, src_errs = _assembly_black_spans(
                blacks, asm)
        elif plan:
            mapped = _map_black_to_sources(
                blacks, plan, seg_starts)
            by_src: dict[str, list[tuple]] = {}
            for span in mapped:
                by_src.setdefault(span[0], []).append(span)
            covered, src_errs = _probe_source_blacks(by_src, black_max=black_max)
            # SP 特典素材（clip 带 sp 标记）的艺术暗场按 BLACK_MAX_SP 放宽
            sp_srcs = {c["source"] for s in plan["segments"] for c in s["clips"]
                       if c.get("sp")}
            defects = _black_defects(mapped, covered, sp_srcs, black_max=black_max)
        else:
            defects = [(str(video), a, b, a, b)
                       for a, b in blacks]
    detail = "无" if not (defects or src_errs) else "、".join(
        f"{Path(s).name} 成片 {f0:.1f}-{f1:.1f}s（源 {s0:.1f}-{s1:.1f}s 无黑）"
        for s, f0, f1, s0, s1 in defects[:3])
    if probe_err:
        detail = f"{probe_err}（黑帧检测没跑成，不判无黑）"
    if src_errs:
        detail = (detail + "；" if detail != "无" else "") + \
            f"源片对照失败 {len(src_errs)} 处（{'；'.join(src_errs[:2])}）"
    if inherited:
        # 「对照得回来源」不等于「来源本身没毛病」——一期成片里 SP35 倒A档片头
        # 那段黑是它自己那期记过的 FAIL。这里要把继承事实写出来，别让人以为
        # 总装把问题修好了。
        note = (f"继承分期成片黑场 {len(inherited)} 处（"
                + "、".join(f"{Path(s).name} {f0:.1f}-{f1:.1f}s"
                            for s, f0, f1 in inherited[:3])
                + "），见各期 06-check.log")
        detail = note if detail == "无" else f"{detail}；{note}"
    out.append(Check(f"无 >{black_max:g}s 纯黑（源片转场除外）",
                     not defects and not probe_err and not src_errs, detail))

    # 静音。试听型的歌曲自然收尾（fade 尾音 < -45dB）不是缺陷——
    # 静音区间尾部对齐某个音乐事件终点（曲目/前景/BGM/avsync 试看块的结束）就豁免
    # （2026-08-16 实测：Planetes 自然收尾 793.6s、Departures 尾段 428.1s；
    #  2026-11-28 补齐 D86 avsync 试看块终点，其存在于 mplan["blocks"] 而不在 tracks 中）。
    song_ends: set[float] = set()
    if mplan:
        for tr in mplan.get("tracks", []):
            for ev in tr["events"]:
                song_ends.add(round(ev["at"] + ev["t1"] - ev["t0"], 1))
        for b in mplan.get("blocks", []):
            song_ends.add(round(b["start"] + b["dur"], 1))
    card_wins = ([(p["offset"], p["offset"] + p["duration"])
                  for p in asm["parts"] if p["kind"] == "card"] if asm else [])
    pause_wins = _assembly_pause_exempt_wins(asm) if asm else _pause_exempt_wins(audio, seg_starts)
    sils = _parse_silences(err_a, end_dur=adur) if rc_a == 0 else []
    bad = [s for s, e in sils if not _silence_exempt(s, e, song_ends, card_wins, pause_wins)]
    n_pause_exempt = sum(
        1 for s, e in sils
        if not _silence_exempt(s, e, song_ends, card_wins)
        and _silence_exempt(s, e, (), (), pause_wins)
    )
    if rc_a != 0:
        sil_detail = f"ffmpeg 退出码 {rc_a}：{_tail(err_a)}（静音检测没跑成，不判无静音）"
    elif bad:
        sil_detail = "、".join(f"{s:.1f}s" for s in bad[:3])
    else:
        exempt_notes: list[str] = []
        if card_wins:
            exempt_notes.append(f"章节卡静音桥接豁免 {len(card_wins)} 处")
        if n_pause_exempt:
            exempt_notes.append(f"显式段尾停顿豁免 {n_pause_exempt} 处")
        sil_detail = "无" + (f"（{'；'.join(exempt_notes)}）" if exempt_notes else "")
    out.append(Check(f"无 >{SILENCE_MAX}s 静音", rc_a == 0 and not bad, sil_detail))

    # 字幕。烧录之后没法从成片反查，所以查它的来源。
    # D132：查上屏的那份文本——过了本期字幕替换表之后的
    from .render import apply_subtitle_map, load_subtitle_map, resolve_subtitle_style
    if plan and audio:
        shown = apply_subtitle_map(audio, load_subtitle_map(video.parent))
        sub_mv = int(resolve_subtitle_style(video.parent, _pool_of(video.parent, plan))["margin_v"])
        out.extend(_subtitle_checks([("", s, a) for s, a in zip(plan["segments"], shown)], margin_v=sub_mv))
    elif asm:
        # 总装期：字幕卡由三期成片原样流拷贝带进来（未重编码，参数一致性自检与
        # 解码零报错在 assemble.sh 里），所以查它的产出方——逐期用它自己的
        # plan + manifest 跑同一套 wrap 检查。**这不是跳过**：字形、卡数、
        # 时长的数据是同一批，测的仍是真正上屏的那张卡。
        items: list[tuple[str, dict, dict]] = []
        missing: list[str] = []
        for part in asm["parts"]:
            if part["kind"] != "part":
                continue
            # 分期目录从账本的 `src` 拿：截尾件本体在 work/，它的 plan/manifest
            # 在**产出它的那一期**目录里（按文件位置推会全报缺前置）
            if not part.get("src"):
                missing.append(f"{part['name']} 的账本缺 src")
                continue
            ep = Path(part["src"])
            pt, mt = ep / "04-clips.approved.json", ep / "03-audio" / "manifest.json"
            if not (pt.exists() and mt.exists()):
                missing.append(f"{ep.name}/{pt.name if not pt.exists() else mt.name}")
                continue
            items += [(ep.name, s, a) for s, a in zip(
                json.loads(pt.read_text(encoding="utf-8"))["segments"],
                apply_subtitle_map(json.loads(mt.read_text(encoding="utf-8"))["segments"],
                                   load_subtitle_map(ep)))]
        if missing:
            for n in ("字幕无空段", "字幕不超宽", "字幕每卡一行", "字幕不超高"):
                out.append(Check(n, False, "跳过：缺 " + "、".join(missing), skipped=True))
        else:
            out.extend(_subtitle_checks(items))
    else:
        # **缺文件时必须把这四项显式列出来，不能悄悄不跑。**
        # 初版是 `if plan and audio:` 一个分支，缺了就少四项，最后打印「6/6 通过」——
        # 看着是满分，实际跳了三分之一，而字幕超框恰恰是最容易出事的那一类。
        # 2026-07-29 审计发现。跳过不是通过，退出码也要非零。
        why = "跳过：缺 " + " 和 ".join(
            x for x, ok in (("04-clips.approved.json", plan),
                            ("03-audio/manifest.json", audio)) if not ok)
        for n in ("字幕无空段", "字幕不超宽", "字幕每卡一行", "字幕不超高"):
            out.append(Check(n, False, why, skipped=True))
    return out


def _subtitle_checks(
    items: list[tuple[str, dict, dict]], *, margin_v: int | None = None
) -> list[Check]:
    """字幕四项：`items` = [(前缀, 段落, manifest 段)]。

    查**渲染器真正会写出去的那份文本**，也就是过了 `render.wrap` 之后的每一行。

    初版查的是「原文长度 ÷ 每行容量 ≤ 最大行数」，等于假设了折行一定会发生。
    2026-07-29 实测这个假设是错的：libass 对无空格的中文不折行，91 字的段落
    渲成一整行横贯画面、两端各切掉十几个字，而这条检查判了 PASS。
    检查项一旦测的不是真实产物，通过就毫无意义。

    前缀只在总装期非空（同一部片里有三期的段落号，`3-2` 会撞号）。

    「不超宽」按 libass 的真实像素宽判（D146，`subtitle_metrics`）：render 的 `line_width`
    是折行约定（汉字 1 格 = 54 px、标点与 ASCII 半格），汉字实际约 46.5 px、标点满格、
    大写与数字比半格宽，拿约定宽度卡边距测的不是真实产物。超出边距的行 libass 会在空格处
    再折一次，所以「每卡一行」也把它算作折行。
    """
    from .render import inspect_subtitles

    rep = inspect_subtitles(items, check_px=True, margin_v=margin_v)
    multi = [c.card_id for c in rep.multi]
    return [
        Check("字幕无空段", not rep.empty, f"空段 {rep.empty}" if rep.empty else "无"),
        Check("字幕不超宽", not rep.too_wide,
              f"超宽（px）{rep.too_wide}" if rep.too_wide
              else f"{len(rep.cards)} 张卡，最宽一行 {rep.widest_px:.0f} px ≤ {rep.cap_px} px"),
        Check("字幕每卡一行", not multi,
              f"{len(multi)} 张卡折了行：{multi[:5]}" if multi else f"最多 {rep.tallest} 行"),
        Check("字幕不超高", not rep.too_tall,
              f"超高 {rep.too_tall}" if rep.too_tall else f"最多 {rep.tallest} 行 ≤ {rep.max_lines}"),
    ]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("target", type=Path, help="本期目录，或直接给 mp4")
    ap.add_argument("--json", action="store_true",
                    help="结构化输出给 agent 消费。key 稳定（name/ok/detail/skipped），"
                         "别把 detail 里的中文当接口。退出码与人类模式一致。")
    a = ap.parse_args()
    paths.require_data()

    if a.target.is_dir():
        episode, video = a.target, a.target / "05-final.mp4"
    else:
        episode, video = a.target.parent, a.target
    if not video.exists():
        raise SystemExit(f"FAIL 找不到成片 {video}")

    plan_path = episode / "04-clips.approved.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8")) if plan_path.exists() else None

    mf = episode / "03-audio" / "manifest.json"
    audio = json.loads(mf.read_text(encoding="utf-8"))["segments"] if mf.exists() else None
    checks = check(video, plan, audio)
    passed = sum(c.ok for c in checks)
    skipped = sum(c.skipped for c in checks)
    failed = len(checks) - passed - skipped

    width = max(len(c.name) for c in checks) + 2
    lines = [f"{'SKIP' if c.skipped else 'PASS' if c.ok else 'FAIL'}  "
             f"{c.name:<{width}}{c.detail}" for c in checks]
    lines.append("-" * 62)
    tail = f"{passed}/{len(checks)} 通过"
    if skipped:
        tail += f"，{skipped} 项因缺前置文件未跑——**未跑不是通过**"
    if failed:
        tail += f"，{failed} 项不合格"
    if not failed and not skipped:
        tail += "。主观项仍需人看：节奏、画文是否贴合。"
    lines.append(tail)

    # 06-check.log 始终写：它是这一步落盘的耐久产物，--json 只改 stdout 给机器读。
    log = episode / "06-check.log"
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    if a.json:
        print(json.dumps({
            "passed": passed, "failed": failed, "skipped": skipped,
            "ok": not (failed or skipped),
            "checks": [c.__dict__ for c in checks],
        }, ensure_ascii=False))
    else:
        print("\n".join(lines))
        print(f"→ {log}")
    # 跳过也算不合格：门禁的意义是「全过才放行」，少跑一项就不知道那一项行不行。
    return 1 if (failed or skipped) else 0


if __name__ == "__main__":
    raise SystemExit(main())
