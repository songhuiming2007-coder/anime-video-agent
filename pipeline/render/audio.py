"""响度测量、BGM 铺轨与闪避、原声/音乐抽轨、多轨混音与音频准备。"""

from __future__ import annotations
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
import json
import math
import re
import subprocess
import sys
import threading
from pathlib import Path
from .. import bgm, ffmpeg_env, paths
from ..music import FOREGROUND_LUFS, SOUNDBITE_FADE_S, SOUNDBITE_LUFS  # 前景/同期声响度与淡入出，music.py 单源
from . import motion_sfx, probe


# 响度目标，见 CLAUDE.md「质检门禁」
LUFS = paths.conf("audio.lufs", -16)

TRUE_PEAK = paths.conf("audio.true_peak_max", -1.0) - 0.5   # 归一留 0.5dB 余量给编码

LRA = 11

# 段落首尾的淡入淡出。见下方拼人声轨处的注释——TTS 的尾音是被硬切的，
# 不磨掉阶跃就会在每个段落交界听到「蹬」的一声。
FADE_IN, FADE_OUT = 0.008, 0.012

# BGM 相关。曲目在 config/bgm.json，见 CLAUDE.md「BGM 约定」。
#
# **靠闪避，不靠选曲。** 2026-07-29 量过 8 首原声碟曲子在语音带（300–3400Hz）的能量
# 占比，全都是 67–82%——管弦和钢琴本来就是宽频的，指望挑出一首「不占语音带」的不现实。
# 所以用侧链压缩让 BGM 在口播出声时自动让路，选曲就可以纯按听感来。
# 参数是量出来的，不是拍的。2026-07-29 把闪避后的 BGM 单独输出来量，人声 -20.9 dBFS：
#     gain=0.22 thr=0.02 ratio=6    BGM -54.8 dBFS   低于人声 33.9dB  →  听不见，等于没加
#     gain=0.30 thr=0.06 ratio=3    BGM -41.7 dBFS   低于人声 20.8dB  →  偏轻
#     gain=0.35 thr=0.10 ratio=2.5  BGM -37.2 dBFS   低于人声 16.3dB  ←  取这个
#     gain=0.40 thr=0.15 ratio=2    BGM -34.0 dBFS   低于人声 13.1dB  →  偏抢
# 旁白类视频的常规是 BGM 低于人声 15–22dB。
#
# **别在句尾后 100ms 之内量闪避深度**——释放时间 200ms，那时压缩器还没松开，
# 量到的是过程不是稳态。初版就这么量的，得出「闪避 26dB」的错误结论。
#
# **音量控制量是「归一到目标响度」，不是「乘一个固定系数」。** 初版写的是
# volume=0.35，那个 0.35 是对着 繋ぎとめた世界（-16.9 LUFS）调出来的，只对这一首成立。
# 2026-07-29 量完全表才看清：劇伴 -14.4…-18.1，OP/ED 单曲伴奏 -7.1…-13.2，极差 11dB。
# 换成 芽ぐみの雨（-7.1）而不改系数，BGM 会凭空大 9.8dB 直接压过口播——
# 而且不会报错，只会某一期突然特别吵。所以按每首的实测 LUFS 折算增益，
# 目标值就取当初那组参数的等效值：-16.9 + 20·log10(0.35) = -26.0。
BGM_TARGET_LUFS = -26.0

BGM_THRESHOLD = 0.10   # 侧链触发门限

BGM_RATIO = 2.5        # 压缩比

BGM_ATTACK, BGM_RELEASE = 20, 200   # ms

BGM_FADE = 2.0         # 片头淡入 / 片尾淡出的秒数

# 结尾换曲（CLAUDE.md 允许「最多两首：正文一首、结尾一首」）。
# 换曲点卡在**段落边界**而不是固定秒数——BGM 在句子中间换会很突兀。
# 往回找最后一个「离片尾还有 ≥ BGM_OUTRO_MIN 秒」的段落起点：本期最后一段只有 2.35s，
# 卡在那里等于没换，退到段 20 才给得出 19.3 秒的收尾。
BGM_OUTRO_MIN = 15.0

BGM_XFADE = 3.0

# ITU-R BS.775 5.1/7.1 → 立体声对白保护下混滤镜：先显式切至 fltp 浮点域（防 FLAC/TrueHD/DTS-HD/PCM 等
# 整型解码流在 pan 系数和 > 1.0 时于滤镜内当场硬削波），再将中置 FC 取 -3 dB（0.707）送入左右声道、
# 环绕声（BL/BR/SL/SR）衰减至 0.35，保留峰值交下游 pcm_f32le + bgm.measure 线性归一。
SURROUND_DOWNMIX_FILTER = (
    "aformat=sample_fmts=fltp,"
    "pan=stereo|FL=0.5*FL+0.707*FC+0.35*BL+0.35*SL"
    "|FR=0.5*FR+0.707*FC+0.35*BR+0.35*SR"
)

# 普通 BGM 遇到 `## 原声段` 槽位时淡出静音让路、槽后恢复的斜坡秒数（300ms 听感自然且不吃字）。
BGM_MUTE_RAMP_S = 0.3

def surround_downmix_filter(channels: int | None) -> str | None:
    """5.1/7.1（channels >= 6）片源的对白保护下混滤镜；双声道/单声道返回 None。纯函数。"""
    if channels is not None and not isinstance(channels, bool) and int(channels) >= 6:
        return SURROUND_DOWNMIX_FILTER
    return None

def resolve_audio_stream_spec(rec: dict | None) -> str:
    """从 sources.json 片源记录读取音轨流定位符（`a:<idx>`），缺省回退 `a:0`。纯函数。"""
    if not rec or rec.get("audio_stream") is None:
        return "a:0"
    raw = rec["audio_stream"]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise SystemExit(f"FAIL sources.json 的 audio_stream 必须为非负整数，收到 {raw!r}")
    return f"a:{raw}"

def audio_slice_params(block: dict) -> tuple[float, float]:
    """返回源片原声切片的 `(目标响度 LUFS, 淡入出秒数)`。纯函数。

    - `## 原声段`（kind == "soundbite"）：语音级响度 `SOUNDBITE_LUFS`（默认 -16.0）+ 短斜坡（默认 0.06s）；
    - `## 音乐段` 音画同源块：维持音乐前景响度 `FOREGROUND_LUFS`（-19.0）+ `VOL_RAMP`（0.5s）。
    """
    if block.get("kind") == "soundbite":
        return float(SOUNDBITE_LUFS), float(block.get("fade_s", SOUNDBITE_FADE_S))
    return float(FOREGROUND_LUFS), float(VOL_RAMP)

def build_source_audio_extract_cmd(
    src: Path,
    dest: Path,
    t0: float,
    dur: float,
    *,
    audio_stream: str = "a:0",
    channels: int | None = None,
) -> list[str]:
    """构造抽取源片原声切片的 ffmpeg 命令（纯函数）：选轨 + 5.1/7.1 对白保护下混 + 32-bit 浮点立体声 48kHz PCM。

    临时切片用 `pcm_f32le` 而非 `pcm_s16le`：5.1/7.1 对白保护 pan 系数和超过 1.0，大动态多声道源片
    写入 16-bit 整型会产生永久硬削波；32-bit 浮点无损保留峰值，交下游 `bgm.measure` + 线性增益归一。
    """
    cmd = [
        ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
        "-ss", f"{t0:.3f}", "-t", f"{dur:.3f}", "-i", str(src),
        "-map", f"0:{audio_stream}", "-vn",
    ]
    downmix = surround_downmix_filter(channels)
    if downmix is not None:
        cmd += ["-af", downmix]
    cmd += ["-ac", "2", "-ar", "48000", "-c:a", "pcm_f32le", str(dest)]
    return cmd

def _balanced_piecewise_expr(segs: list[tuple[float, str]], default_expr: str = "1") -> str:
    """将严格递增的分段区间 `[(t_end, expr), ...]` + 尾段 `default_expr` 编译为平衡二叉树 if() 表达式。

    线性右嵌套在 ≥25 个槽位（~100 层）会撞上 FFmpeg `av_expr_parse` 的 `MAX_RECURSION_DEPTH=100` 崩溃（rc=234）；
    平衡二叉树将 25–1000 个槽位的递归深度压到 7–12 层。
    """
    if not segs:
        return default_expr
    splits = [t_end for t_end, _ in segs]
    leaves = [expr for _, expr in segs] + [default_expr]

    def _build(lo: int, hi: int) -> str:
        if lo == hi:
            return leaves[lo]
        mid = (lo + hi) // 2
        return f"if(lt(t,{splits[mid]:.3f}),{_build(lo, mid)},{_build(mid + 1, hi)})"

    return _build(0, len(leaves) - 1)

def build_bgm_mute_expr(
    slots: list[tuple[float, float]],
    *,
    ramp_s: float = BGM_MUTE_RAMP_S,
) -> str | None:
    """将原声段静音槽位列表编译为 ffmpeg `volume` 平衡二叉树分段线性表达式（纯函数）。

    槽前 `ramp_s` 秒平滑淡出至 0，槽内 `[a, b]` 严格静音为 0，槽后 `ramp_s` 秒平滑恢复至 1。
    斜坡触发门槛收紧为 `>= 0.001s` 防止格式化为 `/0.000` 触发除零；无槽位返回 None。
    """
    clean = sorted((max(0.0, float(a)), max(0.0, float(b))) for a, b in slots if float(b) > float(a) + 1e-6)
    if not clean:
        return None
    # 合并重叠或间距极小（<= 0.05s）的相邻槽位，避免槽间闪出短暂底噪
    merged: list[list[float]] = [[clean[0][0], clean[0][1]]]
    for a, b in clean[1:]:
        if a <= merged[-1][1] + 0.05:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])

    r = max(0.0, float(ramp_s))
    segs: list[tuple[float, str]] = []
    n = len(merged)
    for idx, (a, b) in enumerate(merged):
        prev_b = merged[idx - 1][1] if idx > 0 else 0.0
        nxt_a = merged[idx + 1][0] if idx + 1 < n else float("inf")
        gap_before = a - prev_b
        gap_after = nxt_a - b
        r_in = min(r, gap_before / 2.0) if idx > 0 else min(r, a)
        r_out = min(r, gap_after / 2.0) if idx + 1 < n else r

        fade_out_st = a - r_in if r_in >= 0.001 else a
        if fade_out_st > (segs[-1][0] if segs else 0.0) + 1e-6:
            segs.append((fade_out_st, "1"))
        if r_in >= 0.001:
            segs.append((a, f"(1-(t-{fade_out_st:.3f})/{r_in:.3f})"))
        segs.append((b, "0"))
        if r_out >= 0.001:
            segs.append((b + r_out, f"((t-{b:.3f})/{r_out:.3f})"))

    return _balanced_piecewise_expr(segs, "1")

def build_stereo_mix_filter(
    want: float,
    *,
    has_bgm: bool,
    has_soundbite: bool,
    has_sfx: bool = False,
) -> str:
    """构造立体声混音 filtergraph（纯函数）：单声道 TTS 自动置中上混至立体声，BGM/原声/动效音效保持立体声。

    单声道人声经 `aformat=channel_layouts=stereo` 恒功率上混后每声道幅度降 -3.01 dB（1/√2），
    `sidechaincompress` 默认 `link=average` 按 `(|L|+|R|)/2` 触发，需传 `level_sc=1.4142`
    补回 +3.01 dB 以对齐单声道标定的 `BGM_THRESHOLD=0.10` 闪避深度。
    独立原声段（`sb_bed`）与动效音效总线（`sfx_bed`）始终旁路侧链压缩：原声段防前段尾音 200ms
    释放期误压首字，动效音效落于口播拍点且已在总线层按相对人声目标响度归一并限幅压在人声之下。
    """
    if not (has_bgm or has_soundbite or has_sfx):
        raise ValueError("build_stereo_mix_filter 至少需要 BGM、原声段或动效音效之一")

    sc_filter = (
        f"sidechaincompress=threshold={BGM_THRESHOLD}:ratio={BGM_RATIO}:"
        f"attack={BGM_ATTACK}:release={BGM_RELEASE}:makeup=1:level_sc=1.4142"
    )
    parts: list[str] = []
    mix_labels: list[str] = []
    idx = 0

    if has_bgm:
        parts.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo[bed];")
        idx += 1
        parts.append(
            f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,apad=whole_dur={want:.3f},asplit=2[sc][vo];"
        )
        idx += 1
        parts.append(f"[bed][sc]{sc_filter}[duck];")
        mix_labels.extend(["[duck]", "[vo]"])
    else:
        parts.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,apad=whole_dur={want:.3f}[vo];")
        idx += 1
        mix_labels.append("[vo]")

    if has_soundbite:
        parts.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo[sb];")
        idx += 1
        mix_labels.append("[sb]")

    if has_sfx:
        parts.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo[sfx];")
        idx += 1
        mix_labels.append("[sfx]")

    parts.append(f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=longest:normalize=0[out]")
    return "".join(parts)

def _extract_loudnorm_json(stderr: str) -> dict:
    """从 `loudnorm=...:print_format=json` 的 stderr 提取测量 JSON。

    纯函数，好测。委托 `ffmpeg_env.extract_loudnorm_json` 按含 `input_i` 键的独立块定位，
    免疫前后普通日志/警告中出现其他花括号的干扰。
    """
    doc = ffmpeg_env.extract_loudnorm_json(
        stderr,
        required_keys=ffmpeg_env.LOUDNORM_REQUIRED_KEYS | {"target_offset"},
    )
    if doc is None:
        raise SystemExit("FAIL loudnorm 测量输出里没有 JSON")
    return doc

def _measure_loudnorm(path: Path) -> dict:
    """两遍归一的第一遍：量整条音频的 input_i/input_tp/input_lra/thresh/offset。

    为什么两遍（2026-08-16 改，试听型实测踩的坑）：loudnorm 单次调用是
    **动态模式**（逐帧增益），音乐响的时段把增益压低后，紧随其后的旁白段被
    连带压掉——实测段落 8 人声 -13.3 dBFS vs 段落 1 -8.2，差 5dB，而两段
    TTS 原始电平几乎相同。普通期音乐全程平铺没触发；试听型前景/natural
    大音量音乐 + 旁白交替必踩。第二遍用测到的值做**线性增益**重放
    （linear=true），段落间相对响度与混音时完全一致。
    """
    cmd = [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-loglevel", "info",
           "-i", str(path),
           "-af", f"loudnorm=I={LUFS}:TP={TRUE_PEAK}:LRA={LRA}:print_format=json",
           "-f", "null", "-"]
    r = subprocess.run(cmd, capture_output=True, text=True, check=True)
    m = _extract_loudnorm_json(r.stderr)
    return {k: m[k] for k in ("input_i", "input_tp", "input_lra",
                              "input_thresh", "target_offset")}

def _outro_start(starts: list[float], total: float) -> float | None:
    """结尾曲从哪一秒切入。返回 None 表示这条片子太短，不值得换曲。

    卡段落边界，不卡固定秒数——BGM 在句子中间换掉会很突兀。
    取「离片尾还有 ≥ BGM_OUTRO_MIN 秒」的最后一个段落起点。
    """
    ok = [s for s in starts if total - s >= BGM_OUTRO_MIN]
    return max(ok) if ok else None

BODY_ENTRY = re.compile(r"^\s*BGM正文切入点\s*[:：]\s*([\d.]+)\s*秒", re.M)

def _body_entry_delay(episode: Path) -> float:
    """`01-topic.md` 的 `BGM正文切入点: N秒` → 正文 BGM 从第 N 秒才开始（前面留静音，给片头曲/开场让位）。

    没写就是 0（BGM 从片头就铺）。写了但格式不对直接报错——静默退回 0 是
    「写错了却不报」，等于让人以为配了实际没配。
    """
    topic = episode / "01-topic.md"
    if not topic.exists():
        return 0.0
    text = topic.read_text(encoding="utf-8")
    m = BODY_ENTRY.search(text)
    if m:
        return float(m.group(1))
    if "BGM正文切入点" in text:
        raise SystemExit("FAIL `BGM正文切入点` 格式不对，应为 `BGM正文切入点: 36秒`")
    return 0.0

BGM_MID_ENTRY = re.compile(r"^\s*BGM中段切入点\s*[:：]\s*([\d.]+)\s*秒", re.M)

BGM_OUTRO_ENTRY = re.compile(r"^\s*BGM结尾切入点\s*[:：]\s*([\d.]+)\s*秒", re.M)

bgm_list = bgm.topic_bgm_list

def _seg_entry(episode: Path, slot: str, pattern: re.Pattern) -> float | None:
    """读 `BGM{slot}切入点: N秒`。写了但格式不对直接报错，不静默退回。"""
    topic = episode / "01-topic.md"
    if not topic.exists():
        return None
    text = topic.read_text(encoding="utf-8")
    m = pattern.search(text)
    if m:
        return float(m.group(1))
    if f"BGM{slot}切入点" in text:
        raise SystemExit(f"FAIL `BGM{slot}切入点` 格式不对，应为 `BGM{slot}切入点: N秒`")
    return None

def bgm_plan(episode: Path, total: float, starts: list[float]) -> list[tuple[dict, float, float]] | None:
    """拼 BGM 段序列 [(曲目记录, 绝对起点, 曲内偏移)]。起点显式或自动接上一首结尾。

    没配曲目表返回 None（渲染无 BGM 版，允许状态）。`BGM:` 列表优先，
    没有就退回命名槽位。

    配了 BGM 却读不到 `番:` 字段 → 报错，不静默渲无 BGM 版（2026-08-16
    审计 2-11）。「没配曲库不拦渲染」指的是允许不配 BGM；配了却被静默丢弃
    是「写错了却不报」，与试听型路径（`_maybe_music_plan`）同一口径。
    """
    seq = bgm_list(episode)
    anime = bgm.anime_of(episode)
    if not anime:
        if seq or bgm.episode_choice(episode, "正文"):
            raise SystemExit(
                "FAIL 01-topic.md 配了 BGM（`BGM:` 列表或 `BGM正文`）但读不到"
                " `番: ` 字段，渲染会静默丢掉全部 BGM。补 `番: <番名>` 再跑")
        return None
    # 跨番/企划池（2026-09-06）：曲库回查顺序 = 番字段（可为企划名，如 EGOIST）
    # 在前 + 素材番剧在后。单番期池长 1，与旧版行为一致。
    pools = list(dict.fromkeys([anime] + bgm.animes_of(episode)))

    if seq is not None:
        plan: list[tuple[dict, float, float]] = []
        for name, at, offset in seq:
            rec = bgm.resolve(pools, "列表", name)
            if not 0 <= offset < rec["dur"]:
                raise SystemExit(
                    f"FAIL BGM「{name}」曲内偏移 {offset:g}s 越界（曲长 {rec['dur']:g}s）")
            if at is None:
                # 自动接棒点 = 上一首起点 + 上一首有效曲长（曲内偏移要吃掉片头）
                at = plan[-1][1] + (plan[-1][0]["dur"] - plan[-1][2]) if plan else 0.0
            plan.append((rec, at, offset))
        return plan

    body = bgm.resolve(pools, "正文", bgm.episode_choice(episode, "正文"))
    if not body:
        return None
    plan = [(body, _body_entry_delay(episode), 0.0)]
    mid = bgm.episode_choice(episode, "中段")
    if mid:
        c1 = _seg_entry(episode, "中段", BGM_MID_ENTRY)
        if c1 is None:
            raise SystemExit("FAIL 有 `BGM中段` 就必须写 `BGM中段切入点: N秒`")
        plan.append((bgm.resolve(pools, "中段", mid), c1, 0.0))
    outro = bgm.episode_choice(episode, "结尾")
    if outro:
        c2 = _seg_entry(episode, "结尾", BGM_OUTRO_ENTRY)
        if c2 is None:
            c2 = _outro_start(starts, total)
        if c2 is not None:
            plan.append((bgm.resolve(pools, "结尾", outro), c2, 0.0))
    return plan

def _bgm_layout(plan: list[tuple[dict, float, float]], total: float) -> tuple[list[float], list[int]]:
    """每段的循环输入长度 + 各 run 的首段下标。纯函数，好测。

    - 曲内偏移 o：从曲内第 o 秒放起，有效曲长 = dur - o，接棒/交叉/停顿判定全用它。
    - 非末段、后一段起点 ≤ 本段自然结尾 → 交叉，长度 = 距后一段 + XFADE。
    - 非末段、后一段起点 > 本段自然结尾 → 停顿，长度 = 有效曲长（放一遍即止）。
    - 末段 → 铺到片尾，长度 = total - 起点。
    run = 连续可交叉的一段链；run 与 run 之间有停顿，靠 adelay 各自定位、amix 合并。
    """
    n = len(plan)
    lens: list[float] = []
    run_starts: list[int] = []
    for i, (rec, s, o) in enumerate(plan):
        d = rec["dur"] - o
        if i == n - 1:
            lens.append(total - s)
        elif plan[i + 1][1] <= s + d:
            lens.append(plan[i + 1][1] - s + BGM_XFADE)
        else:
            lens.append(d)
        if i == 0 or plan[i][1] > plan[i - 1][1] + (plan[i - 1][0]["dur"] - plan[i - 1][2]):
            run_starts.append(i)
    return lens, run_starts

def _bgm_bed(
    plan: list[tuple[dict, float, float]] | None,
    total: float,
    work: Path,
    *,
    mute_slots: list[tuple[float, float]] | None = None,
) -> Path | None:
    """铺 BGM 垫底轨：`01-topic.md` 的 BGM 序列逐首拼接，全长 `total` 秒（立体声 48kHz）。

    `plan` 由 run() 入口的 `_bgm_plan` 解析（配置前置校验，切片前就把曲名/
    文件/响度的错报掉）；这里只执行。每首从自己的起点播放：
    - 后一首起点 ≤ 前一首自然结尾 → acrossfade 交叉（qsin，功率恒定），
      前一首多播 XFADE 秒供重叠。
    - 后一首起点 > 前一首自然结尾 → 停顿（前一首放完即止，间隙留白）。
    最后一首循环/裁剪铺到片尾。
    `mute_slots`：独立 `## 原声段` 槽位列表，槽前淡出、槽内严格静音让路、槽后恢复。

    没配曲目表（plan 为 None）就返回 None，渲染出无 BGM 版——这是允许的状态，不报错。
    曲内偏移 o > 0 时输入加 `-ss o` 从曲内第 o 秒放起（跳片头引子）。
    """
    if not plan:
        return None

    for i, (rec, s, o) in enumerate(plan):
        if s < 0 or s >= total - BGM_FADE:
            raise SystemExit(
                f"FAIL 第 {i + 1} 首 BGM 起点 {s:g}s 越界，须在 "
                f"[0, {total - BGM_FADE:.0f})（太晚会盖掉片尾淡出）")
        if i and s <= plan[i - 1][1]:
            raise SystemExit(
                f"FAIL BGM 起点必须严格递增：第 {i + 1} 首 {s:g}s 不晚于"
                f" 第 {i} 首 {plan[i - 1][1]:g}s")

    def gain(rec: dict) -> str:
        return f"{BGM_TARGET_LUFS - rec['lufs']:.2f}dB"

    lens, run_starts = _bgm_layout(plan, total)
    for i, (rec, s, o) in enumerate(plan):
        if o and rec["dur"] - o < lens[i]:
            raise SystemExit(
                f"FAIL 第 {i + 1} 首 BGM 从曲内 {o:g}s 放起只剩 {rec['dur'] - o:.1f}s，"
                f"不够铺 {lens[i]:.1f}s。`-ss` 与 `-stream_loop` 的回绕组合没实测过，"
                "不许静默绕——把起点后移、缩短偏移或换更长的曲")
    start_run = set(run_starts)
    bed = work / "bgm.wav"
    fades = (f"afade=t=in:st={plan[0][1]:.3f}:d={BGM_FADE},"
             f"afade=t=out:st={max(0.0, total - BGM_FADE):.3f}:d={BGM_FADE}")
    mute_expr = build_bgm_mute_expr(mute_slots or [])
    # asetnsamples=n=512 将 frame 粒度收紧到 ~10.7ms（48kHz），消除槽口前 ~50ms 帧级残留
    tail_fx = f"{fades},asetnsamples=n=512,volume='{mute_expr}':eval=frame" if mute_expr else fades

    inputs, fg = [], []
    for i, (rec, s, o) in enumerate(plan):
        inputs += ["-stream_loop", "-1"]
        if o:
            # 输入级 seek 跳片头引子。gain 仍按全曲实测 lufs 算：跳过的引子比全曲
            # 安静时实际响度略高于表值，归一后 BGM 略偏小——偏小是安全方向
            # （压过口播才是事故），不单独重测。
            inputs += ["-ss", f"{o:.3f}"]
        inputs += ["-t", f"{lens[i]:.3f}", "-i", str(rec["path"])]
        v = f"aresample=48000,aformat=channel_layouts=stereo,volume={gain(rec)}"
        if i in start_run and s > 0:
            v += f",adelay={int(round(s * 1000))}:all=1"
        fg.append(f"[{i}:a]{v}[s{i}];")

    # 每个 run 内部 acrossfade 串成一条链；run 与 run 之间不重叠（有停顿），amix 合并。
    labels, i = [], 0
    while i < len(plan):
        j = i
        while (j + 1 < len(plan)
               and plan[j + 1][1] <= plan[j][1] + (plan[j][0]["dur"] - plan[j][2])):
            j += 1
        if j == i:
            labels.append(f"[s{i}]")
        else:
            cur = f"[s{i}]"
            for k in range(i, j):
                out = f"[x{k}]"
                # 曲线用 qsin（四分之一正弦）不用默认的 tri。两首不同的曲子互不相关，
                # 功率相加而不是幅度相加：线性交叉走到中点时两边各剩半幅，
                # 合成功率只有 √(0.5²+0.5²)=0.707，听感上是个坑。实测 tri 掉 4–5dB。
                # qsin 满足 sin²+cos²=1，不相关信号的功率全程恒定。
                fg.append(f"{cur}[s{k + 1}]acrossfade=d={BGM_XFADE}:"
                          f"c1=qsin:c2=qsin{out};")
                cur = out
            labels.append(cur)
        i = j + 1

    if len(labels) == 1:
        fg.append(f"{labels[0]}{tail_fx}[out]")
    else:
        fg.append("".join(labels)
                  + f"amix=inputs={len(labels)}:duration=longest:normalize=0,"
                  + f"{tail_fx}[out]")

    cmd = [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
           *inputs, "-filter_complex", "".join(fg),
           "-map", "[out]", "-ac", "2", "-ar", "48000",
           "-c:a", "pcm_s16le", str(bed)]
    subprocess.run(cmd, check=True, capture_output=True)

    print("  BGM  " + " → ".join(
        f"{rec['name']}（{s:.0f}s 起{f' 曲内+{o:g}s' if o else ''}）" for rec, s, o in plan))
    return bed

# 前景↔BGM 音量切换的斜坡秒数。阶跃切换会「登」；0.5s 对听感平滑且
# 短到不影响任何语义边界（段落/音乐段边界都远大于 0.5s）。
VOL_RAMP = 0.5

def _runs(events: list[dict]) -> list[list[dict]]:
    """把「曲目内位置连续」的事件合并成一个 run。

    连续 = 前一事件 t1 与后一事件 t0 相同（同一音轨继续播放，只是音量状态
    变化）**且成片位置也连续**。run 内用音量表达式做斜坡过渡（审查 F2：
    各事件独立成段再做淡入淡出会在交界处剪出 V 形断口，违反「不重新切
    一份音频」）。

    成片连续性必须显式判（2026-09-08 皮套囚徒期实测）：自然收尾事件的
    曲目内位置接前景块（M2 94s 续播），但成片位置在最后一个段落之后
    （503s），与前景块的成片位置（96s）隔几百秒——只判曲目连续会把
    230s 收尾错摆到前景块后面，音乐床比成片短一半（不变量 4.5 拦下）。
    第一期 M6 前景→收尾两处都连续，补判后行为不变。
    """
    runs: list[list[dict]] = []
    for ev in events:
        if runs:
            prev = runs[-1][-1]
            track_cont = abs(prev["t1"] - ev["t0"]) < 1e-6
            # 缺 at 的是合成事件（测试），走旧的纯曲目连续判定；
            # 生产事件必带 at（build_timeline 写入）
            out_cont = (prev.get("at") is None or ev.get("at") is None
                        or abs(prev["at"] + (prev["t1"] - prev["t0"]) - ev["at"]) < 1e-6)
            if track_cont and out_cont:
                runs[-1].append(ev)
                continue
        runs.append([ev])
    return runs

def _vol_expr(events: list[dict], lufs: float) -> str:
    """run 内音量表达式：每事件一个目标增益，切换处 VOL_RAMP 秒线性斜坡。

    **表达式必须用线性域，不能用 dB 值。** volume 滤镜的 dB 后缀只对字面量
    有效（volume=-4.00dB 是 -4dB），放进表达式（volume='if(...)dB'）直接解析
    报错，而裸数字（volume='-4.00'）被当成**线性倍率**——-4.00 是 4 倍放大、
    相位反转，-15.90 比 -4.00 响得多，前景/BGM 关系完全反转（2026-08-16
    二轮审查实测：BGM 平台比前景响 8dB、整床响 20-36dB）。
    所以这里把每个平台的 dB 增益预算为线性常量 pow(10, dB/20)，斜坡在
    线性值之间插值（对音量来说线性插值就是对数域的 dB 斜坡，听感平滑）。
    """
    targets = [(ev["t1"] - ev["t0"],
                10 ** ((BGM_TARGET_LUFS - lufs if ev["vol"] == "bgm"
                        else FOREGROUND_LUFS - lufs) / 20))
               for ev in events]
    if len(targets) == 1:
        return f"{targets[0][1]:.4f}"
    parts, t, closes = [], 0.0, 0
    for i in range(len(targets) - 1):
        dur, g = targets[i]
        ng = targets[i + 1][1]
        switch = t + dur
        parts.append(f"if(lt(t,{switch:.3f}),{g:.4f},"
                     f"if(lt(t,{switch + VOL_RAMP:.3f}),"
                     f"{g:.4f}+({ng:.4f}-{g:.4f})*(t-{switch:.3f})/{VOL_RAMP:.2f},")
        t = switch  # 斜坡占用下一段开头，不延长时间轴
        closes += 2
    return "".join(parts) + f"{targets[-1][1]:.4f}" + ")" * closes

def _probe_audio_stream(src: Path, audio_stream: str) -> tuple[bool, int | None]:
    """探测源片指定音轨是否存在并返回实际声道数。"""
    p = subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-select_streams", audio_stream,
         "-show_entries", "stream=codec_type,channels", "-of", "json", str(src)],
        capture_output=True, text=True, check=True,
    )
    try:
        streams = json.loads(p.stdout).get("streams") or []
    except ValueError:
        return False, None
    if not streams:
        return False, None
    ch_raw = streams[0].get("channels")
    try:
        ch = int(ch_raw) if ch_raw is not None else None
    except (TypeError, ValueError):
        ch = None
    return True, ch

def _extract_source_audio_slices(
    blocks: list[dict],
    episode: Path | None,
    work: Path,
    *,
    start_idx: int = 0,
) -> tuple[list[str], list[str], list[str], int]:
    """抽取 `## 原声段` 与 `## 音乐段` 音画同源块的源片原声切片并构造立体声滤镜段。"""
    inputs: list[str] = []
    fg: list[str] = []
    labels: list[str] = []
    n = start_idx
    for b in blocks:
        av = b.get("avsync")
        if not av:
            continue
        is_sb = b.get("kind") == "soundbite"
        kind_name = "原声段" if is_sb else "音乐段"
        if episode is None:
            raise SystemExit(f"FAIL {kind_name}需要 episode 解析源片路径（内部调用错误）")
        if probe.source_path is probe.DEFAULT_SOURCE_PATH:
            src, rec = probe.source_record(episode, av)
        else:
            src, rec = probe.source_path(episode, av), {}
        t0, dur, at = b["t0"], b["dur"], b["start"]
        # 切前守卫（E11 同口径）：ffmpeg 对超界区间静默截短，当场失败不静默。
        if t0 + dur > probe.duration(src) + probe.frame_time(src):
            raise SystemExit(
                f"FAIL {kind_name} {b['label']} 源片原声区间越界："
                f"{t0:.2f}+{dur:.2f}s > 源片 {probe.duration(src):.2f}s（{src.name}）")
        stream_spec = resolve_audio_stream_spec(rec)
        has_audio, probed_ch = _probe_audio_stream(src, stream_spec)
        if not has_audio:
            raise SystemExit(
                f"FAIL {kind_name} {b['label']} 的源片 {src.name} 没有音频流（0:{stream_spec}），"
                f"无法抽取源片原声——检查 sources.json 的 audio_stream 或更换有声源片")
        channels = probed_ch if probed_ch is not None else rec.get("audio_channels")
        slice_path = work / f"{'soundbite' if is_sb else 'avsync'}-{n:02d}.wav"
        subprocess.run(
            build_source_audio_extract_cmd(
                src, slice_path, t0, dur, audio_stream=stream_spec, channels=channels,
            ),
            check=True, capture_output=True,
        )
        # 切后时长守卫：捕获源片音轨比容器早结束导致的静默截短
        got_dur = probe.duration(slice_path)
        if abs(got_dur - dur) > 0.1:
            raise SystemExit(
                f"FAIL {kind_name} {b['label']} 源片原声切片时长不符："
                f"要 {dur:.2f}s，实得 {got_dur:.2f}s（疑似源片音轨提前结束）"
            )
        measured = bgm.measure(slice_path)["lufs"]
        if measured is None or not math.isfinite(measured):
            raise SystemExit(
                f"FAIL {kind_name} {b['label']} 源片原声切片响度测量无效（{measured!r}，疑似纯静音或过短）"
            )
        target_lufs, fade_s = audio_slice_params(b)
        gain = target_lufs - measured
        out_s = f"s{n}"
        fade_chain = ""
        if fade_s > 0.0:
            fade_chain = (
                f",afade=t=in:st=0:d={fade_s:.3f}"
                f",afade=t=out:st={max(0.0, dur - fade_s):.3f}:d={fade_s:.3f}"
            )
        fg.append(
            f"[{n}:a]volume={gain:.2f}dB,aresample=48000,aformat=channel_layouts=stereo"
            f"{fade_chain},adelay={int(round(at * 1000))}:all=1[{out_s}];"
        )
        labels.append(f"[{out_s}]")
        inputs += ["-i", str(slice_path)]
        n += 1
        ch_note = f"，{channels}ch→2.0对白保护" if surround_downmix_filter(channels) else ""
        print(
            f"  {'原声段' if is_sb else '音画同源'} {b['label']}：{src.name} {t0:.1f}-{t0 + dur:.1f}s"
            f"（实测 {measured:.1f} → 目标 {target_lufs:.1f} LUFS，增益 {gain:+.1f} dB，"
            f"淡入出 {fade_s:g}s{ch_note}）",
            file=sys.stderr,
        )
    return inputs, fg, labels, n

def _soundbite_bed(plan: dict, work: Path, episode: Path | None = None) -> Path | None:
    """独立原声段音轨（立体声 48kHz）：用于无 `## 音乐段`、仅有 `## 原声段` 的普通期。"""
    sb_blocks = [b for b in plan.get("blocks", []) if b.get("kind") == "soundbite"]
    if not sb_blocks:
        return None
    inputs, fg, labels, n = _extract_source_audio_slices(sb_blocks, episode, work, start_idx=0)
    if not labels:
        return None
    if len(labels) == 1:
        fg.append(f"{labels[0]}anull[out]")
    else:
        fg.append("".join(labels) + f"amix=inputs={n}:duration=longest:normalize=0[out]")
    bed = work / "soundbites.wav"
    subprocess.run(
        [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
         *inputs, "-filter_complex", "".join(fg),
         "-map", "[out]", "-ac", "2", "-ar", "48000",
         "-c:a", "pcm_s16le", str(bed)],
        check=True, capture_output=True,
    )
    return bed

def _music_bed(plan: dict, work: Path, episode: Path | None = None) -> Path | None:
    """试听型音乐床（立体声 48kHz）：按 `music.build_timeline` 的事件序列生成整条音乐轨。

    每个 run（曲目内位置连续的事件链）切成一个输入段，音量用表达式自动化
    （前景 -19 / BGM -26，切换处 0.5s 斜坡）；淡入淡出只加在真正跳点的两端
    （run 开头淡入、run 末尾淡出）。natural（自然收尾）不淡出——
    cue 原则「让歌曲自然结束」。事件按成片起点 adelay 后 amix 合并。
    侧链闪避在混音阶段统一做（前景段无口播触发，自然不被压）。

    形态 2（音画同源，ADR-0013）与独立 `## 原声段` 统一通过 `_extract_source_audio_slices`
    抽轨：音乐同源块走 `FOREGROUND_LUFS` / `VOL_RAMP`，原声段走 `SOUNDBITE_LUFS` / `fade_s`。
    """
    inputs, fg, labels = [], [], []
    n = 0
    runs_by_track = {tr["name"]: _runs(tr["events"]) for tr in plan["tracks"]}
    for tr in plan["tracks"]:
        for run in runs_by_track[tr["name"]]:
            t0, t1 = run[0]["t0"], run[-1]["t1"]
            dur, at = t1 - t0, run[0]["at"]
            inputs += ["-ss", f"{t0:.3f}", "-t", f"{dur:.3f}",
                       "-i", str(tr["path"])]
            out_s = f"s{n}"
            chain = (f"volume='{_vol_expr(run, tr['lufs'])}':eval=frame,"
                     f"aresample=48000,aformat=channel_layouts=stereo,"
                     f"afade=t=in:st=0:d={VOL_RAMP:.2f}")
            if run[-1]["vol"] != "natural":
                chain += (f",afade=t=out:st={max(0.0, dur - VOL_RAMP):.3f}"
                          f":d={VOL_RAMP:.2f}")
            fg.append(f"[{n}:a]{chain},"
                      f"adelay={int(round(at * 1000))}:all=1[{out_s}];")
            labels.append(f"[{out_s}]")
            n += 1
    # 音乐床仅承接曲库事件与 `## 音乐段` 音画同源块；`## 原声段` 由 `_soundbite_bed` 独立抽取并旁路侧链压缩
    music_av_blocks = [b for b in plan["blocks"] if b.get("kind") != "soundbite"]
    av_in, av_fg, av_lbls, n = _extract_source_audio_slices(
        music_av_blocks, episode, work, start_idx=n,
    )
    inputs.extend(av_in)
    fg.extend(av_fg)
    labels.extend(av_lbls)
    if not labels:
        return None
    fg.append("".join(labels)
              + f"amix=inputs={n}:duration=longest:normalize=0[out]")
    bed = work / "music-bed.wav"
    print(f"  音乐床 {n} 个 run…", file=sys.stderr)
    cmd = [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
           *inputs, "-filter_complex", "".join(fg),
           "-map", "[out]", "-ac", "2", "-ar", "48000",
           "-c:a", "pcm_s16le", str(bed)]
    subprocess.run(cmd, check=True, capture_output=True)
    print("  音乐床 " + " + ".join(
        f"{name}({len(runs)}段)" for name, runs in runs_by_track.items()))
    return bed

def maybe_music_plan(episode: Path, manifest: dict) -> dict | None:
    """时间轴判定：稿子有 `音乐段` 或 `原声段` 块就构建统一时间轴，否则返回 None（普通连续路径）。

    - 含 `## 音乐段`（无论是否同时含 `## 原声段`）：加载曲库，`has_music_blocks=True`；
    - 仅含 `## 原声段`（不含 `## 音乐段`）：不强依赖曲库，`has_music_blocks=False`，
      仍沿用 `01-topic.md` 的 `BGM:` 配置并在原声段槽位自动让路。
    """
    from .. import music as music_mod
    script = episode / "02-script.md"
    if not script.exists():
        return None
    if music_mod.parse_script_music(script):
        block = music_mod.load_tracks_multi(episode)
        return music_mod.build_timeline(episode, manifest, block)
    if music_mod.parse_script_soundbites(script):
        return music_mod.build_timeline(episode, manifest, {"tracks": {}})
    return None

def prepare_audio(
    episode: Path,
    audio_dir: Path,
    manifest: dict,
    music_plan: dict | None,
    bgm_plan: list[tuple[dict, float, float]] | None,
    work: Path,
    *,
    cancel: threading.Event | None = None,
    sfx_plan: Sequence[motion_sfx.ResolvedSfxEvent] | None = None,
) -> tuple[Path, dict]:
    """构建人声轨 + 音乐床/BGM 侧链混音 + 可选动效音效侧车轨 + 时长不变量核查 + loudnorm 第一遍测量。

    试听型（`music_plan is not None`）与需切新片段 `>= AUDIO_PARALLEL_MIN_CUTS` 的普通期
    均由 run() 放到独立后台线程与视频切片/画面构建并行执行，并通过 `cancel` 事件在主线程
    异常时尽早停止后续音频子阶段；其余情况在主线程顺序执行。
    """
    def _check_cancel() -> None:
        if cancel is not None and cancel.is_set():
            raise RuntimeError("audio preparation cancelled after video track error")

    _check_cancel()
    resolved_sfx = (
        motion_sfx.resolve_episode_sfx(episode, manifest, music_plan)
        if sfx_plan is None
        else tuple(sfx_plan)
    )
    # 3. 拼人声轨。**每段首尾各加一小段淡入淡出再拼。**
    #
    # IndexTTS 的 mel 解码遇到停止符就收，尾音是被硬切掉的：2026-07-29 实测，
    # 段 1 最后 5ms 的包络峰值还有 6409，下一段开头是 1——从满音量直接掉到静音，
    # 这个包络阶跃就是听感上那声「蹬」。段落越响越明显。
    # 12ms 短到听不出是淡出，但足以把阶跃磨掉；不改时长，所以排片时间轴不受影响。
    segs = manifest["segments"]
    voice = work / "voice.wav"

    # 3.5 拼人声轨。
    # 普通期：多线程并行做首尾淡入淡出后 concat -c copy 连续拼接（旧行为）。
    # 试听型：直接把首尾 afade 并进 adelay+amix 单次滤镜图，省掉 N 次短 ffmpeg 启停与
    # 中间 v*.wav 磁盘往返，同时保持输入句柄数与原 3.5 步完全一致。
    if music_plan is not None:
        seg_start = {s["index"]: s["start"] for s in music_plan["segments"]}
        vfg, vin = [], []
        for i, s in enumerate(segs):
            src = (audio_dir / s["file"]).resolve()
            vin += ["-i", str(src)]
            vfg.append(
                f"[{i}:a]afade=t=in:st=0:d={FADE_IN},"
                f"afade=t=out:st={max(0.0, s['duration'] - FADE_OUT):.4f}:d={FADE_OUT},"
                f"aresample=48000,aformat=channel_layouts=stereo,"
                f"adelay={int(round(seg_start[s['index']] * 1000))}:all=1[v{i}];"
            )
        vfg.append(
            "".join(f"[v{i}]" for i in range(len(segs)))
            + f"amix=inputs={len(segs)}:duration=longest:normalize=0[outv]"
        )
        subprocess.run(
            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
             *vin, "-filter_complex", "".join(vfg),
             "-map", "[outv]", "-ac", "2", "-ar", "48000",
             "-c:a", "pcm_s16le", str(voice)],
            check=True, capture_output=True, cwd=work,
        )
    else:
        def _fade_one(s: dict) -> Path:
            _check_cancel()
            src = (audio_dir / s["file"]).resolve()
            dst = work / f"v{s['index']:03d}.wav"
            subprocess.run(
                [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error", "-i", str(src),
                 "-af", f"afade=t=in:st=0:d={FADE_IN},"
                        f"afade=t=out:st={max(0.0, s['duration'] - FADE_OUT):.4f}:d={FADE_OUT},"
                        f"aresample=48000,aformat=channel_layouts=stereo",
                 "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le", str(dst)],
                check=True, capture_output=True,
            )
            return dst

        if len(segs) > 1:
            with ThreadPoolExecutor(max_workers=min(probe.AFADE_WORKERS, len(segs))) as fpool:
                faded = list(fpool.map(_fade_one, segs))
        else:
            faded = [_fade_one(s) for s in segs]

        _check_cancel()
        alst = work / "audio.txt"
        alst.write_text("".join(f"file '{p.name}'\n" for p in faded),
                        encoding="utf-8")
        subprocess.run(
            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error", "-f", "concat",
             "-safe", "0", "-i", str(alst), "-c", "copy", str(voice)],
            check=True, capture_output=True, cwd=work,
        )

    # 4. 音乐与原声段混音（立体声 48kHz）：
    # - 含 `## 音乐段`（无论是否兼含 `## 原声段`）：走统一音乐床 `_music_bed`；
    # - 仅含 `## 原声段`（无 `## 音乐段`）：沿用 `01-topic.md` 的 BGM（在原声段槽位自动静音让路）
    #   + 独立 `_soundbite_bed` 旁路侧链直混；
    # - 普通期：走全片 BGM 铺底 `_bgm_bed`。
    _check_cancel()
    total = probe.duration(voice)
    has_music_blocks = bool(music_plan is not None and music_plan.get("has_music_blocks", True))
    voice_raw = voice  # 4.5 要查混音前的人声轨（B1'：混音总长测不出人声位置错）
    bed: Path | None = None
    sb_bed: Path | None = None
    if music_plan is not None and has_music_blocks:
        bed = _music_bed(music_plan, work, episode)
        sb_bed = _soundbite_bed(music_plan, work, episode)
    elif music_plan is not None:
        want = float(music_plan["total_duration"])
        sb_slots = [
            (float(b["start"]), float(b["start"]) + float(b["dur"]))
            for b in music_plan.get("blocks", [])
            if b.get("kind") == "soundbite"
        ]
        bed = _bgm_bed(bgm_plan, want, work, mute_slots=sb_slots)
        sb_bed = _soundbite_bed(music_plan, work, episode)
    else:
        bed = _bgm_bed(bgm_plan, total, work)
    _check_cancel()

    want = float(music_plan["total_duration"]) if music_plan is not None else total
    sfx_bed = (
        motion_sfx.render_sfx_bed(resolved_sfx, want, work / "sfx-bed.wav")
        if resolved_sfx
        else None
    )
    _check_cancel()

    if bed or sb_bed or sfx_bed:
        # sidechaincompress 的输出时长 = **先 EOF 的输入**（ffmpeg 8 实测，
        # 不是主输入时长）——试听型音乐床 796s、人声 510s，侧链先 EOF 会把
        # 音乐床尾部整段截掉（三审 S1'：natural 收尾 510-796s 静音消失）。
        # 侧链分支先 pad 到全轴：普通期 bed==voice 恒等长不踩，统一 pad 无害；
        # pad 出来的静音不触发压缩，旁白结束后的音乐段自然不被压。
        mixed = work / "mixed.wav"
        mix_inputs: list[str] = []
        if bed is not None:
            mix_inputs += ["-i", str(bed)]
        mix_inputs += ["-i", str(voice)]
        if sb_bed is not None:
            mix_inputs += ["-i", str(sb_bed)]
        if sfx_bed is not None:
            mix_inputs += ["-i", str(sfx_bed)]
        mix_fg = build_stereo_mix_filter(
            want,
            has_bgm=bed is not None,
            has_soundbite=sb_bed is not None,
            has_sfx=sfx_bed is not None,
        )
        subprocess.run(
            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
             *mix_inputs,
             "-filter_complex", mix_fg,
             "-map", "[out]", "-ac", "2", "-ar", "48000",
             "-c:a", "pcm_s16le", str(mixed)],
            check=True, capture_output=True,
        )
        voice = mixed

    # 4.5 时间轴不变量：各音轨分别校验时长，防「有轨没接时间轴」或动效音效越界拉长成片。
    _check_cancel()
    if sfx_bed is not None:
        got_sfx = probe.duration(sfx_bed)
        if got_sfx > want + 0.05:
            raise SystemExit(
                f"FAIL 动效音效轨时长 {got_sfx:.2f}s > 成片总时长 {want:.2f}s"
                f"（容差 0.05s）——音效越界拉长了时间轴"
            )
    if music_plan is not None:
        want = music_plan["total_duration"]
        voice_end = max(s["start"] + s["dur"]
                        for s in music_plan["segments"])
        checks = [("人声轨", voice_raw, voice_end, 0.05)]
        if bed:
            if has_music_blocks and sb_bed is not None:
                bed_ends = [
                    float(e["at"]) + (float(e["t1"]) - float(e["t0"]))
                    for tr in music_plan.get("tracks", [])
                    for e in tr.get("events", [])
                ] + [
                    float(b["start"]) + float(b["dur"])
                    for b in music_plan.get("blocks", [])
                    if b.get("avsync") and b.get("kind") != "soundbite"
                ]
                bed_want = max(bed_ends, default=want)
            else:
                bed_want = want
            checks.append(("音乐床" if has_music_blocks else "BGM轨", bed, bed_want, 0.05))
        if sb_bed:
            sb_end = max(
                float(b["start"]) + float(b["dur"])
                for b in music_plan.get("blocks", [])
                if b.get("kind") == "soundbite"
            )
            checks.append(("原声段轨", sb_bed, sb_end, 0.05))
        checks.append(("混音轨", voice, want, 0.05))
        for name, p, want_len, tol in checks:
            got = probe.duration(p)
            if abs(got - want_len) > tol:
                raise SystemExit(
                    f"FAIL {name}时长 {got:.1f}s != 应达 {want_len:.1f}s"
                    f"（容差 {tol:.2f}s）——有轨没接时间轴")
    elif sfx_bed is not None:
        got_mix = probe.duration(voice)
        if abs(got_mix - total) > 0.05:
            raise SystemExit(
                f"FAIL 混音轨时长 {got_mix:.2f}s != 应达 {total:.2f}s"
                f"（容差 0.05s）——动效音效改变了成片总时长"
            )

    # 响度归一两遍（2026-08-16 改）：先量整条音频，再线性增益重放——
    # 单次 loudnorm 动态模式会压掉音乐段后的旁白（实测差 5dB），
    # linear=true + measured_* 保证段落间相对响度与混音时一致。
    _check_cancel()
    loud = _measure_loudnorm(voice)
    return voice, loud
