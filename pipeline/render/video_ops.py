"""编解码器探测、视频滤镜、帧网格拼接、切片与定格画面生成。"""

from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor, wait as _futures_wait
import functools
import math
import re
import subprocess
import sys
from pathlib import Path
from .. import bgm, ffmpeg_env, paths
from ..align import SEG_TOL, has_clips_approved_diff, verify_alignment, verify_script_vo_hash   # 叶子模块，无环；不挂 clips（否则把检索的 ML 栈拖进渲染）
from . import probe


def _parse_vt_quality(raw: str | int) -> str:
    """校验 video.vt_quality 必须为 1–100 的整数，避免非法配置值在能力探测中被静默吞掉。"""
    try:
        q = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise SystemExit(
            f"FAIL video.vt_quality 必须是 1–100 的整数，收到 {raw!r}"
        ) from exc
    if not (1 <= q <= 100):
        raise SystemExit(
            f"FAIL video.vt_quality 必须是 1–100 的整数，收到 {raw!r}"
        )
    return str(q)

@functools.lru_cache(maxsize=1)
def _videotoolbox_available() -> bool:
    """探测本机 ffmpeg 是否可真正跑通 h264_videotoolbox 硬件编码（进程内缓存）。

    使用固定测试质量 `_VT_PROBE_QUALITY` 跑 1 帧 64x64 空输出，与可调 `VT_QUALITY` 解耦，
    既避免「无头/虚拟机无法建 VT 会话」或旧版 ffmpeg 不认 `-spatial_aq` 在正式合成中途炸掉，
    也防止配置错误被误判为硬件不可用。
    """
    if sys.platform != "darwin":
        return False
    try:
        r = subprocess.run(
            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "color=c=black:s=64x64:r=24:d=0.05",
             "-frames:v", "1", "-c:v", "h264_videotoolbox", "-q:v", probe.VT_PROBE_QUALITY,
             "-pix_fmt", "yuv420p", "-color_range", "tv",
             "-profile:v", "high", "-spatial_aq", "1",
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0

def resolve_vt_quality(pool: str | None = None) -> str:
    """按素材池解析 VideoToolbox 质量档（纯函数）：`video.vt_quality_by_pool.<池>` 优先，默认回退 VT_QUALITY（75）。"""
    if pool:
        by_pool = paths.conf("video.vt_quality_by_pool", {})
        if isinstance(by_pool, dict) and pool in by_pool:
            return _parse_vt_quality(by_pool[pool])
    return _parse_vt_quality(probe.VT_QUALITY)

def final_video_encoder_args(
    encoder: str | None = None, pool: str | None = None
) -> list[str]:
    """最终合成的视频编码参数：支持 auto（macOS 优先 VT、其余回退 libx264）/ videotoolbox / libx264。"""
    mode = (probe.ENCODER if encoder is None else encoder).strip().lower()
    if mode not in ("auto", "videotoolbox", "libx264"):
        raise SystemExit(
            f"FAIL video.encoder 不支持 {mode!r}（仅允许 auto / videotoolbox / libx264）"
        )
    if mode == "videotoolbox":
        vt_q = resolve_vt_quality(pool)
        if not _videotoolbox_available():
            raise SystemExit(
                "FAIL video.encoder=videotoolbox 但本机 ffmpeg 无法启用 h264_videotoolbox；"
                "请改回 auto 或 libx264"
            )
        return [
            "-c:v", "h264_videotoolbox", "-q:v", vt_q,
            "-pix_fmt", "yuv420p", "-color_range", "tv",
            "-profile:v", "high", "-spatial_aq", "1",
        ]
    if mode == "auto" and _videotoolbox_available():
        vt_q = resolve_vt_quality(pool)
        return [
            "-c:v", "h264_videotoolbox", "-q:v", vt_q,
            "-pix_fmt", "yuv420p", "-color_range", "tv",
            "-profile:v", "high", "-spatial_aq", "1",
        ]
    return ["-c:v", "libx264", "-preset", probe.PRESET, "-crf", probe.CRF, "-pix_fmt", "yuv420p"]

DEFAULT_FINAL_VIDEO_ENCODER_ARGS = final_video_encoder_args

@functools.lru_cache(maxsize=1)
def _aac_at_available() -> bool:
    """探测本机 ffmpeg 是否可跑通 macOS AudioToolbox 的 aac_at 编码器（进程内缓存）。

    2026-12-01 实测：FFmpeg 内置软件 aac 在 192k 人声瞬态上会出现约 +1.7 dB 的
    量化过冲（把 loudnorm 压在 -1.50 dBTP 的平滑波形打到 +0.16 dBTP，与 supercell 卷一
    1.89 dBTP 同源）；macOS 原生 aac_at 在同源输入上仅 +0.12 dB（-1.38 dBTP），且产出的
    mp4a / AAC-LC / 48000 / stereo 流签名与内置 aac 完全一致，不影响 assemble 拼接与 qc 包校验。
    """
    if sys.platform != "darwin":
        return False
    try:
        r = subprocess.run(
            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
             "-t", "0.1", "-c:a", "aac_at", "-b:a", "192k", "-ar", "48000",
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0

def final_audio_encoder_args() -> list[str]:
    """最终合成的音频编码参数：macOS 优先 aac_at 192k，其余回退内置 aac 256k。"""
    if _aac_at_available():
        return ["-c:a", "aac_at", "-b:a", "192k", "-ar", "48000"]
    return ["-c:a", "aac", "-b:a", "256k", "-ar", "48000"]

def _frame_edge(t: float) -> int:
    """成片时间 t 最近的输出帧边界序号。"""
    return math.floor(t / probe.fps_to_frame_time(probe.FPS) + 0.5)

def span_frames(t0: float, t1: float) -> int:
    """成片区间 [t0, t1) 在画面轨里占几帧（D145）。

    按计划时间轴的累计边界分帧：n = B(t1) − B(t0)。相邻片段共用同一个边界，
    拼接后第 k 段的第一帧正好是 B(t0_k)，任一位置离计划不超过半帧。
    此前每段各按 `-t dur` 截，编码器把尾巴凑到整帧，平均每段多约 18.6 ms，
    单段在 1 帧容差内、守卫放行，卷三 191 段累积到片尾晚了 3.6 s。
    """
    return _frame_edge(t1) - _frame_edge(t0)

def segment_clip_frames(segments: list[dict],
                        seg_span: dict[int, tuple[float, float]]) -> list[int]:
    """每个段落切片的帧数，顺序同 `[c for s in segments for c in s["clips"]]`。

    段内按 dur(+extend) 累计推边界；末片的终点钉在本段计划终点（= 配音结束），
    段内 Σdur 与配音的差（≤ SEG_TOL）由末片吸收，不带进下一段。
    """
    out: list[int] = []
    for s in segments:
        if s["index"] not in seg_span:
            raise SystemExit(f"FAIL 段落 {s['index']} 不在成片时间轴里")
        t, end = seg_span[s["index"]]
        clips = s["clips"]
        for j, c in enumerate(clips):
            t1 = end if j == len(clips) - 1 else t + c["dur"] + c.get("extend", 0.0)
            n = span_frames(t, t1)
            if n < 1:
                raise SystemExit(
                    f"FAIL 段{s['index']} 第 {j + 1} 个片段在成片里不足 1 帧"
                    f"（{t:.3f}–{t1:.3f}s）")
            out.append(n)
            t = t1
    return out

def check_tiling(spans: list[tuple[float, float, str]], total: float) -> None:
    """画面轨是按顺序拼的，各占位必须首尾相接铺满 [0, total]，否则拼出来的位置就不是计划位置。"""
    t = 0.0
    for t0, t1, name in sorted(spans, key=lambda x: x[0]):
        if abs(t0 - t) > 1e-3:
            raise SystemExit(
                f"FAIL 画面占位不连续：{name} 计划 {t0:.3f}s 起，上一段到 {t:.3f}s 止"
                f"（差 {(t0 - t) * 1000:+.0f}ms）——画面轨顺序拼接会把它放错位置")
        t = t1
    if abs(t - total) > 1e-3:
        raise SystemExit(f"FAIL 画面占位到 {t:.3f}s 止，成片计划 {total:.3f}s")

def check_video_track(video: Path, frames: int, total: float) -> None:
    """拼完、合成前核画面轨（D145）：帧数等于分帧之和，时长与计划差 ≤ 1 帧。

    合成用 `-shortest` 按音频截尾，画面多出来的尾巴在成片里看不见，
    所以这一关只能放在 mux 之前。
    """
    ft = probe.fps_to_frame_time(probe.FPS)
    if probe.frame_count is probe.DEFAULT_FRAME_COUNT and probe.duration is probe.DEFAULT_DURATION:
        got_n, got = probe.probe_cut_result(video)
    else:
        got_n = probe.frame_count(video)
        got = probe.duration(video)
    if got_n != frames or abs(got - total) > ft + 1e-6:
        raise SystemExit(
            f"FAIL 画面轨与计划不符：{got_n} 帧 / {got:.3f}s，"
            f"应为 {frames} 帧 / 计划 {total:.3f}s（差 {(got - total) * 1000:+.0f}ms，"
            f"容差 1 帧 {ft * 1000:.1f}ms）")

# ffmpeg setparams 滤镜接受的合法色域/色彩矩阵枚举，避免受损 VUI 的 "reserved"/"unspecified" 触发 exit 234。
_SETPARAMS_PRIMARIES = frozenset({
    "bt709", "bt470m", "bt470bg", "smpte170m", "smpte240m", "film",
    "bt2020", "smpte428", "smpte431", "smpte432", "jedec-p22",
})

_SETPARAMS_COLORSPACES = frozenset({
    "rgb", "bt709", "fcc", "bt470bg", "smpte170m", "smpte240m", "ycgco",
    "bt2020nc", "bt2020c", "smpte2085", "chroma-derived-nc", "chroma-derived-c", "ictcp",
})

def is_hdr_spec(spec: dict | None) -> bool:
    """片源是否为 HDR10 (PQ) / HLG，需要线性化 + Hable 色调映射回 BT.709。"""
    if not spec:
        return False
    return str(spec.get("color_transfer") or "").strip().lower() in probe.HDR_TRANSFERS

def is_interlaced_spec(spec: dict | None) -> bool:
    """片源是否为隔行扫描（tt/bb/tb/bt），需要前置 bwdif 去隔行。"""
    if not spec:
        return False
    return str(spec.get("field_order") or "").strip().lower() in probe.INTERLACED_ORDERS

def build_video_filter(
    spec: dict | None = None,
    *,
    width: int | None = None,
    height: int | None = None,
    slow: float = 1.0,
    pad: float | None = None,
    pillarbox_mode: str = "black",
) -> tuple[str, bool]:
    """构造切片视频滤镜链，返回 `(filter_str, is_complex)`（纯函数）。

    - 隔行源（`tt`/`bb`/`tb`/`bt`）前置 `bwdif=mode=send_frame:parity=auto:deint=interlaced`；
    - HDR10 / HLG（`smpte2084`/`arib-std-b67`）走线性化 + Hable 色调映射回 BT.709 限幅 `yuv420p`；
    - `pillarbox_mode="black"`（默认）：普通 `-vf` 黑边缩放填充，存量 SDR 逐行片源输出与原串逐字节一致；
    - `pillarbox_mode="blur"`：`-filter_complex` 高斯模糊背景铺底 + 原比例前景居中叠加（4:3 / 竖屏档案片源用）。
    """
    mode = str(pillarbox_mode or "black").strip().lower()
    if mode not in ("black", "blur"):
        raise SystemExit(f"FAIL video.pillarbox_mode 不支持 {pillarbox_mode!r}（仅允许 black / blur）")
    w = probe.W if width is None else width
    h = probe.H if height is None else height

    pre: list[str] = []
    if is_interlaced_spec(spec):
        pre.append("bwdif=mode=send_frame:parity=auto:deint=interlaced")
    if is_hdr_spec(spec):
        # 缺失或损坏 colormatrix / colorprim（unknown / reserved / unspecified）的重封装 HDR10/HLG
        # 在 zscale / setparams 会直接崩溃（exit 187 / 234）；按 BT.2100 白名单兜底后再线性化映射回 BT.709。
        trc = str((spec or {}).get("color_transfer") or "smpte2084").strip().lower()
        prim = str((spec or {}).get("color_primaries") or "").strip().lower()
        if prim not in _SETPARAMS_PRIMARIES:
            prim = "bt2020"
        space = str((spec or {}).get("color_space") or "").strip().lower()
        if space not in _SETPARAMS_COLORSPACES:
            space = "bt2020nc"
        pre.append(
            f"setparams=color_primaries={prim}:color_trc={trc}:colorspace={space},"
            "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
            "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
        )

    post: list[str] = []
    if slow > 1.0:
        post.append(f"setpts=PTS*{slow:.6f}")
    if pad is not None:
        post.append(f"tpad=stop_mode=clone:stop_duration={pad:.3f}")

    if mode == "black":
        core = (
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p"
        )
        return ",".join([*pre, core, *post]), False

    head = f"[0:v]{','.join(pre)},split=2[bg][fg];" if pre else "[0:v]split=2[bg][fg];"
    mid = (
        f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,"
        f"crop={w}:{h},gblur=sigma=24,setsar=1[bg2];"
        f"[fg]scale={w}:{h}:force_original_aspect_ratio=decrease,setsar=1[fg2];"
        f"[bg2][fg2]overlay=(W-w)/2:(H-h)/2,format=yuv420p"
    )
    tail = ("," + ",".join(post)) if post else ""
    return f"{head}{mid}{tail}[vout]", True

_PILLARBOX_TOPIC_RE = re.compile(r"^\s*(?:画幅填充|pillarbox)\s*[:：]\s*(\S+)", re.M | re.I)

def resolve_pillarbox_mode(
    episode: Path | None = None, pool: str | None = None
) -> str:
    """解析 4:3 / 竖屏画幅填充模式（期级 01-topic.md > 池级配置 > 全局配置 > 默认 black）。"""
    raw: str | None = None
    if episode is not None:
        topic = episode / "01-topic.md"
        if topic.is_file():
            m = _PILLARBOX_TOPIC_RE.search(topic.read_text(encoding="utf-8"))
            if m:
                raw = m.group(1)
    if raw is None and pool:
        by_pool = paths.conf("video.pillarbox_by_pool", {})
        if isinstance(by_pool, dict) and pool in by_pool:
            raw = str(by_pool[pool])
    if raw is None:
        raw = str(paths.conf("video.pillarbox_mode", "black"))
    mode = raw.strip().lower()
    if mode not in ("black", "blur"):
        raise SystemExit(f"FAIL 画幅填充模式不支持 {raw!r}（仅允许 black / blur）")
    return mode

def cut(
    clip: dict,
    dest: Path,
    slow: float = 1.0,
    *,
    frames: int,
    src_info: tuple[float, float, float] | None = None,
    video_spec: dict | None = None,
    pillarbox_mode: str = "black",
) -> None:
    """切一个片段，切前切后都校验（CLAUDE.md「截取守卫」，缺一不可）。

    ffmpeg 在请求时长超出源片剩余长度时**静默截断且不报错**，踩到就整条音画错位
    而没有任何提示。所以两头都要卡。负起点是同一类静默错：ffmpeg 的 `-ss`
    对负值按片尾倒数解释，切出完全不相干的画面，而时长复核照样通过
    （2026-08-16 审计 2-12，人工写 `画面:` 时间码的试听型路径会踩到）。

    `slow > 1`：槽位比素材长时把**声明的起点到源片末尾**这一段按比例放慢铺满
    （`take = want / slow`），用于试听型音乐段的短素材（6s 封面微动铺 17/32/11s，
    2026-09-13 三期）。放弃「素材长度不够就报错」的那条路 —— 试听段的画面就是这样
    指定的，报错只会逼写稿人换一个不相干的源。**放慢不是静止**：滑镜仍在滑，只是慢，
    不碰 2026-08-16「试听段不允许静止画面」那条裁定。上限见 MAX_SLOW。

    `frames`：输出帧数，由调用方按成片时间轴分好（`span_frames`，D145）。
    输出按帧数截（`-frames:v`），不按时长截：`-t` 会被编码器凑到整帧，逐段多出的
    零头在拼接后累积成音画错位。
    """
    src = Path(clip["source"])
    want = clip["dur"]
    # 尾帧定格延展（ok_extended 段，2026-09-07）：锚点段素材不够长时，末帧克隆
    # 补足口播时长。定格不读源片 extend 部分，守卫 1 仍只按真实素材时长卡。
    ext = round(float(clip.get("extend", 0.0)), 3)
    if slow < 1.0:
        raise SystemExit(f"FAIL 截取放慢系数小于 1（没有加速这条路径）：slow={slow}")
    take = want / slow          # 真正要从源片读的秒数

    # 守卫 0：负起点（在守卫 1 之前，连 ffprobe 都不必跑就能拦下）
    if clip["start"] < 0:
        raise SystemExit(
            f"FAIL 截取起点为负：{src.name} start={clip['start']:.3f}s。\n"
            f"     ffmpeg 的 -ss 对负值按片尾倒数解释，会切出错误画面且不报错。"
            f"检查 `画面:` 行的时间码"
        )

    # 守卫 1：切之前。放慢时卡的是 take，不是 want —— 真正的边界是「读到哪儿」。
    # 生产路径用单次 JSON ffprobe（或外层按源文件缓存的 src_info），测试若 monkeypatch
    # duration/frame_time/_video_tail_gap 则自动沿用旧三连路径。
    if src_info is not None:
        src_dur, src_ft, tail_gap = src_info
    elif (
        probe.duration is probe.DEFAULT_DURATION
        and probe.frame_time is probe.DEFAULT_FRAME_TIME
        and probe.video_tail_gap is probe.DEFAULT_TAIL_GAP
    ):
        src_dur, src_ft, tail_gap = probe.probe_source_impl(src)
    else:
        src_dur = probe.duration(src)
        src_ft = None
        tail_gap = None

    if clip["start"] + take > src_dur + 1e-6:
        raise SystemExit(
            f"FAIL 截取越界：{src.name}\n"
            f"     请求 {clip['start']:.3f}+{take:.3f}="
            f"{clip['start'] + take:.3f}s > 源时长 {src_dur:.3f}s"
            + (f"（槽位 {want:.3f}s 已按 {slow:.2f}× 折算）" if slow > 1.0 else "")
        )

    out_ft = probe.fps_to_frame_time(probe.FPS)
    if src_ft is None:
        src_ft = probe.frame_time(src)
    if tail_gap is None:
        tail_gap = probe.video_tail_gap(src, src_dur)
    # 分帧后的输出长度与 want+ext 差不到 1 帧（末片另吸收段内 ≤ SEG_TOL 的零头）
    if abs(frames * out_ft - (want + ext)) > SEG_TOL + 2 * out_ft:
        raise SystemExit(
            f"FAIL 切片帧数与时长对不上：{dest.name} 要 {want + ext:.3f}s，"
            f"分到 {frames} 帧 = {frames * out_ft:.3f}s")
    # 末帧克隆垫底，只补读到源片末尾时的三样零头，再由 -frames:v 截到恰好 frames 帧：
    # ① 分帧后比 want+ext 多要的部分；② 末帧时长不随 setpts 拉长，差一个源帧 × slow；
    # ③ 守卫 1 按容器时长卡，视频流可能比容器早结束（D144：SP05 容器 378.541 s、
    # 视频流 378.51 s，放慢 1.42× 后 ②③ 合计短 70 ms）。另留一个输出帧给帧率换算的取整。
    # 源片真不够长由守卫 1 拦，不靠垫。
    pad = (ext + max(0.0, frames * out_ft - (want + ext))
           + slow * (src_ft + tail_gap) + out_ft)
    filt, is_complex = build_video_filter(
        video_spec, slow=slow, pad=pad, pillarbox_mode=pillarbox_mode
    )
    cmd = [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
           "-ss", f"{clip['start']:.3f}"]
    if slow > 1.0:
        # 输入级 -t（放在 -i 前）：只读 take 秒，交给 setpts 拉成 want。
        # 若写成输出级 -t take，它会按**输出**时长截，放慢后正好被砍成 1/slow。
        cmd += ["-t", f"{take:.3f}"]
    cmd += ["-i", str(src), "-frames:v", str(frames), "-an", "-sn"]
    if is_complex:
        cmd += ["-filter_complex", filt, "-map", "[vout]"]
    else:
        cmd += ["-vf", filt]
    cmd += ["-r", probe.FPS, "-c:v", "libx264", "-preset", probe.CUT_PRESET, "-crf", probe.CUT_CRF,
            str(dest)]
    subprocess.run(cmd, check=True, capture_output=True)

    # 守卫 2：切之后。帧数必须恰好是分到的帧数，时长与帧数差不过半帧
    if probe.frame_count is probe.DEFAULT_FRAME_COUNT and probe.duration is probe.DEFAULT_DURATION:
        got_n, got = probe.probe_cut_result(dest)
    else:
        got_n = probe.frame_count(dest)
        got = probe.duration(dest)
    if got_n != frames or abs(got - frames * out_ft) > out_ft / 2:
        raise SystemExit(
            f"FAIL 切后时长不符：{dest.name}\n"
            f"     要 {frames} 帧 = {frames * out_ft:.3f}s，实得 {got_n} 帧 / {got:.3f}s"
        )

def music_visual_slots(plan: dict) -> list[tuple[float, float, str | None]]:
    """时间轴上要画面的非口播块（音乐段 + 原声段 + 自然收尾）：[(成片起点, 时长, 画面声明或 None)]，按起点排序。"""
    # 画面占位段 = 前景块 + 原声段 + natural 事件（at 在最后一个段落之后）。
    # natural 段继承同曲目最后一个前景块的画面源并**连续接续**（起点 += 前景时长），
    # 保证同一曲目的画面与音乐一样不重切。
    visual: list[tuple[float, float, str | None]] = []
    for b in plan["blocks"]:
        if b.get("kind") == "soundbite":
            # 独立原声段：不写 `画面:` 为音画同源，写了 `画面:` 则压画面切 B-roll
            vis = b.get("visual") or f"{b['avsync']} {b['t0']:.2f}"
            visual.append((b["start"], b["dur"], vis))
            continue
        if b.get("avsync"):
            # 形态 2（ADR-0013）：画面与声音切自同一源片同一时间码，
            # 不走 `画面:` 声明（解析期已强制为「同源」）。
            visual.append((b["start"], b["dur"], f"{b['avsync']} {b['t0']:.2f}"))
            continue
        visual.append((b["start"], b["dur"], b.get("visual")))
    last_seg_end = max(s["start"] + s["dur"] for s in plan["segments"])
    for tr in plan["tracks"]:
        for ev in tr["events"]:
            if ev["vol"] == "natural" and ev["at"] >= last_seg_end - 1e-6:
                vis = ev.get("visual")
                if vis is None:
                    fgs = [b for b in plan["blocks"] if b["title"] == tr["name"]]
                    if fgs and fgs[-1].get("visual"):
                        ep_tag, start_s = fgs[-1]["visual"].rsplit(None, 1)
                        # 统一走 _hhmmss_to_sec（审查 B3'：float() 只认纯秒数，
                        # 换期写 `1:33.75` 冒号格式会 ValueError 崩溃）
                        vis = f"{ep_tag} {probe.hhmmss_to_sec_impl(start_s) + fgs[-1]['dur']:.2f}"
                visual.append((ev["at"], ev["t1"] - ev["t0"], vis))
    visual.sort(key=lambda v: v[0])
    return visual

def still_frames(
    episode: Path,
    plan: dict,
    parts_by_seg: dict[int, list[Path]],
    work: Path,
    *,
    workers: int = 1,
    src_cache: dict[str, tuple[float, float, float]] | None = None,
    src_specs: dict[str, dict] | None = None,
    pillarbox_mode: str = "black",
    clip_cache_dir: Path | None = None,
    force: bool = False,
    cache_tracker: dict[str, object] | None = None,
) -> list[tuple[Path, float, float, int]]:
    """音乐段画面。

    前景音乐段（blocks）与结尾自然收尾段（natural 事件）都要画面——
    声明了 `画面:` 的段从源片切实画面（OP/ED/插曲/回忆场景，2026-08-16
    用户拍板：不允许静止画面）；没声明的回退为上一段最后一帧定格。
    natural 段继承同曲目最后前景块的画面源并连续接续。
    返回 [(视频段, 时长, 成片起点, 帧数)]；帧数按成片时间轴分（span_frames，D145）。
    """
    seg_starts = sorted((s["index"], s["start"]) for s in plan["segments"])
    visual = music_visual_slots(plan)
    slots_out: list[tuple[Path, float, float, int] | None] = [None] * len(visual)
    vis_jobs: list[tuple[int, dict, Path, int, float, float, float, float, tuple[float, float, float] | None, dict | None, str | None]] = []
    local_cache: dict[str, tuple[float, float, float]] = (
        {probe.src_cache_key(k): v for k, v in src_cache.items()} if src_cache else {}
    )
    use_fast_probe = (
        probe.duration is probe.DEFAULT_DURATION
        and probe.frame_time is probe.DEFAULT_FRAME_TIME
        and probe.video_tail_gap is probe.DEFAULT_TAIL_GAP
    )
    tracker_keys: dict[Path, str] | None = (
        cache_tracker["keys"] if cache_tracker is not None else None  # type: ignore[assignment]
    )
    tracker_used: set[str] | None = (
        cache_tracker["used"] if cache_tracker is not None else None  # type: ignore[assignment]
    )
    part_keys: dict[Path, str] = (
        cache_tracker.get("part_keys") or {} if cache_tracker is not None else {}  # type: ignore[assignment]
    )

    for k, (start, dur, vis) in enumerate(visual):
        n = span_frames(start, start + dur)
        # 声明了 `画面:` 的段先在主线程做全量解析与 MAX_SLOW 前置校验，再多线程并行切片；
        # 没声明的回退为上一段最后一帧定格。
        if vis:
            ep_tag, start_s = vis.rsplit(None, 1)
            src = probe.source_path(episode, ep_tag)
            clip_start = probe.hhmmss_to_sec_impl(start_s)
            # 素材比槽位短 → 按比例放慢铺满（试听型短片源，三期 6s 封面微动铺 17/32/11s）。
            # 上限 MAX_SLOW：越限声称自己“还在动”就不成立了，当场 FAIL 而不是
            # 静默出一个卡帧的伪静止画面。
            slow = 1.0
            src_key = probe.src_cache_key(src)
            info = local_cache.get(src_key)
            if info is not None:
                src_dur = info[0]
            elif use_fast_probe:
                info = probe.probe_source_impl(Path(src))
                local_cache[src_key] = info
                src_dur = info[0]
            else:
                src_dur = probe.duration(src)
            avail = src_dur - clip_start
            if clip_start + dur > src_dur + 1e-6:
                slow = dur / avail if avail > 0 else float("inf")
                if slow > probe.MAX_SLOW:
                    raise SystemExit(
                        f"FAIL 音乐段画面放慢超限：{vis}\n"
                        f"     槽位 {dur:.2f}s，源片从 {clip_start:.2f}s 起只剩"
                        f" {avail:.2f}s，要放慢 {slow:.2f}× > 上限 {probe.MAX_SLOW:g}×。\n"
                        f"     报错的诱因是素材太短：把 `画面:` 的起点往前挪（用满整段源）"
                        f"或改指一个更长的源片，不要指望放慢到卡住还看着像在动"
                    )
            spec = src_specs.get(src_key) if src_specs is not None else None
            if (
                not probe.spec_has_video_meta(spec)
                and probe.probe_source_impl is probe.DEFAULT_PROBE_SOURCE
                and Path(src).is_file()
            ):
                spec = probe.probe_source_spec(Path(src))
                if src_specs is not None:
                    src_specs[src_key] = spec
            slot_pool = probe.resolve_tag_impl(episode, ep_tag)[0] if (ep_tag and bgm.anime_of(episode)) else None
            slot_pb = resolve_pillarbox_mode(episode, slot_pool) if slot_pool else pillarbox_mode
            clip = {"source": str(src), "start": clip_start, "dur": dur, "_pillarbox": slot_pb}
            seg_path = work / f"visual-{k:02d}.mp4"
            vkey: str | None = None
            if clip_cache_dir is not None:
                st = probe.source_stat(Path(src))
                if st is not None:
                    vkey = probe.clip_cache_key(
                        src, st,
                        start=clip_start, frames=n, want=dur, ext=0.0,
                        slow=slow, video_spec=spec, pillarbox_mode=slot_pb,
                    )
                    cpath = clip_cache_dir / f"{vkey}.mp4"
                    if not force and probe.verify_cached_clip(cpath, n):
                        slots_out[k] = (cpath, dur, start, n)
                        if tracker_keys is not None and tracker_used is not None:
                            tracker_keys[cpath] = vkey
                            tracker_used.add(cpath.name)
                        continue
                    if not force and cpath.exists():
                        cpath.unlink(missing_ok=True)
            if cache_tracker is not None:
                cache_tracker["all_hits"] = False
            vis_jobs.append((k, clip, seg_path, n, slow, avail, dur, start, info, spec, vkey))
            continue
        prev = [idx for idx, st in seg_starts if st <= start + 1e-6]
        if not prev:
            # 片头音乐段（成片第 0 秒）前面没有段落——取第一段的第一帧预告画面
            first = min(seg_starts, key=lambda x: x[1])[0]
            src, sseof = parts_by_seg[first][0], False
        else:
            src, sseof = parts_by_seg[prev[-1]][-1], True
        skey_still: str | None = None
        if clip_cache_dir is not None:
            st = probe.source_stat(src)
            if st is not None:
                skey_still = probe.still_cache_key(
                    src, st, sseof=sseof, frames=n, src_key=part_keys.get(src),
                )
                cpath = clip_cache_dir / f"{skey_still}.mp4"
                if not force and probe.verify_cached_clip(cpath, n):
                    slots_out[k] = (cpath, dur, start, n)
                    if tracker_keys is not None and tracker_used is not None:
                        tracker_keys[cpath] = skey_still
                        tracker_used.add(cpath.name)
                    continue
                if not force and cpath.exists():
                    cpath.unlink(missing_ok=True)
        if cache_tracker is not None:
            cache_tracker["all_hits"] = False
        frame = work / f"still-{k:02d}.png"
        subprocess.run(
            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
             *(["-sseof", "-0.05"] if sseof else []),
             "-i", str(src), "-frames:v", "1", str(frame)],
            check=True, capture_output=True,
        )
        still = work / f"still-{k:02d}.mp4"
        # 抽帧存 PNG 而非 JPEG（审查 B1：JPEG 是 yuvj420p 全范围，
        # -pix_fmt 只打标签不做范围转换，concat 后整轨按限幅解释，
        # 黑场压扁白场溢出）；PNG 的 RGB→限幅 YUV 转换定义良好，
        # 再加 -vf format=yuv420p 显式走滤镜转换双保险。
        # 定格段用 CUT_PRESET：单帧循环帧间冗余极大，编码快且后续合成会重编。
        def _encode_still(dest: Path, _frame: Path = frame, _n: int = n) -> None:
            subprocess.run(
                [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
                 "-loop", "1", "-framerate", probe.FPS, "-i", str(_frame),
                 "-frames:v", str(_n),
                 "-vf", "format=yuv420p",
                 "-c:v", "libx264", "-preset", probe.CUT_PRESET, "-crf", probe.CUT_CRF,
                 "-pix_fmt", "yuv420p", "-r", probe.FPS, str(dest)],
                check=True, capture_output=True,
            )

        if clip_cache_dir is not None and skey_still is not None:
            out_still = probe.atomic_cache_produce(clip_cache_dir, skey_still, k, still, _encode_still)
            if (
                tracker_keys is not None
                and tracker_used is not None
                and out_still == clip_cache_dir / f"{skey_still}.mp4"
            ):
                tracker_keys[out_still] = skey_still
                tracker_used.add(out_still.name)
        else:
            _encode_still(still)
            out_still = still
        print(f"  定格段 {k + 1}/{len(visual)}（{dur:.0f}s）", file=sys.stderr)
        slots_out[k] = (out_still, dur, start, n)

    if vis_jobs:
        # 同键音乐段画面单飞去重：每个唯一 vkey 仅切一次并原子落盘，结果回填全部同键槽位
        vis_groups: list[list[tuple[int, dict, Path, int, float, float, float, float, tuple[float, float, float] | None, dict | None, str | None]]] = []
        vis_by_key: dict[str, list[tuple[int, dict, Path, int, float, float, float, float, tuple[float, float, float] | None, dict | None, str | None]]] = {}
        for job in vis_jobs:
            vkey = job[10]
            if vkey is not None and vkey in vis_by_key:
                vis_by_key[vkey].append(job)
            else:
                grp = [job]
                vis_groups.append(grp)
                if vkey is not None:
                    vis_by_key[vkey] = grp

        def _run_vis_group(grp):
            k, clip, seg_path, n, slow, _avail, _dur, _start, info, spec, vkey = grp[0]
            job_pb = str(clip.get("_pillarbox") or pillarbox_mode)

            def _do_vis_cut(dest: Path) -> None:
                if spec is not None or job_pb != "black":
                    cut(
                        clip, dest, slow=slow, frames=n, src_info=info,
                        video_spec=spec, pillarbox_mode=job_pb,
                    )
                else:
                    cut(clip, dest, slow=slow, frames=n, src_info=info)

            if clip_cache_dir is not None and vkey is not None:
                out_p = probe.atomic_cache_produce(clip_cache_dir, vkey, k, seg_path, _do_vis_cut)
                key_out = vkey if out_p == clip_cache_dir / f"{vkey}.mp4" else None
            else:
                _do_vis_cut(seg_path)
                out_p = seg_path
                key_out = None
            return grp, out_p, key_out

        if workers > 1 and len(vis_groups) > 1:
            with ThreadPoolExecutor(max_workers=min(workers, len(vis_groups))) as pool:
                group_results = list(pool.map(_run_vis_group, vis_groups))
        else:
            group_results = [_run_vis_group(grp) for grp in vis_groups]
        for grp, out_p, key_out in group_results:
            if key_out is not None and tracker_keys is not None and tracker_used is not None:
                tracker_keys[out_p] = key_out
                tracker_used.add(out_p.name)
            for k, _clip, _seg_path, n, slow, avail, dur, start, _info, _spec, _vkey in grp:
                if slow > 1.0:
                    print(f"  放慢 {slow:.2f}×（{avail:.1f}s → {dur:.1f}s）", file=sys.stderr)
                slots_out[k] = (out_p, dur, start, n)

    return [item for item in slots_out if item is not None]

DEFAULT_STILL_FRAMES = still_frames

def videotoolbox_available(*args, **kwargs):
    return _videotoolbox_available(*args, **kwargs)

parse_vt_quality = _parse_vt_quality
