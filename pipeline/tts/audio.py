"""静音裁剪、尾噪检测、段落拼接、段尾静音垫补与单段重试渲染。"""

from __future__ import annotations
import json
import math
import os
import re
import shutil
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, asdict, replace
from pathlib import Path
from .. import ffmpeg_env, paths  # 必须在任何 HF 库之前，把模型缓存钉到 SSD
from .. import asr
from ..align import verify_alignment   # 叶子模块，无环
from . import settings, qc_readback, backend


_COMMA = "，、；："

# **送进合成器之前剥掉的符号：纯书面标记，念不出来。**
#
# 2026-07-30 实测：「谁更该“赢”。」念成「谁更该**非赢匪**」，
# 「她那句“好啊”后面」念成「她那句**非好啊非**」——IndexTTS 把弯引号
# 当成字符各吐了一个音节出来。回读 CER 只有 7%，**没到 20% 的门槛，门禁放行了**，
# 要人听出来才发现。
#
# 与 write-script 里那条同源：「补充信息写成短句，不塞括号——括号念不出来」。
# 引号当时漏了，而它比括号更常用。
#
# **只剥没有读音的符号。** 逗号、句号、破折号一律保留：它们控制停顿，
# IndexTTS 靠它们断气口，剥了语速会乱。破折号实测不会被念出音（回读里它安静地消失了）。
#
# 字幕那一侧不受影响——引号照常显示，剥的只是喂给合成器的那份文本。
_MUTE = re.compile(r"[“”‘’\"'「」『』《》〈〉（）()\[\]【】]")

def split_sentences(text: str) -> list[str]:
    out = []
    for s in (x.strip() for x in settings.SENT_END.split(text) if x.strip()):
        out.extend(_split_at_commas(s) if len(qc_readback.normalize(s)) > settings.MAX_SYNTH_CHARS else [s])
    # 剥 _MUTE 后什么都不剩（空/纯标点）的片段没有任何读音——引号喂合成器前
    # 本就剥掉——却被当成独立句子送进时长门禁：D162 的内层引号残句 `」`
    # 估算 0.2s 永远过不了 DUR_BAND，三次重试全挂后整期配音静默退出。
    return [s for s in out if qc_readback.normalize(_MUTE.sub("", s))]

def _split_at_commas(s: str) -> list[str]:
    """长句在逗号处断成若干合成单元，尽量均匀。"""
    pieces, cur = [], ""
    for ch in s:
        cur += ch
        if ch in _COMMA and len(qc_readback.normalize(cur)) >= settings.MAX_SYNTH_CHARS * 0.5:
            pieces.append(cur)
            cur = ""
    if cur:
        # 尾巴太短就并回上一段，别留下三五个字的碎片
        if pieces and len(qc_readback.normalize(pieces[-1] + cur)) <= settings.MAX_SYNTH_CHARS:
            pieces[-1] += cur
        else:
            pieces.append(cur)
    return pieces or [s]

def _tail_artifact(a: list[int], sr: int, hi: int) -> int:
    """找出结尾那段「机械声」的起点；没有就返回 hi。

    **IndexTTS 在停止符附近会吐出一段条件不良的帧，BigVGAN 把它渲成一声低频闷响。**
    2026-07-29 实测「那不是牺牲。」：话音结束后先安静 100ms，最后 100ms 又冒出能量，
    0–1.5kHz 回到接近正常语音的强度，而 4–12kHz 比正常语音低 15–20dB——
    低频足、高频缺，听感就是「登」。58 句里 39 句有这个尾巴，中位 100ms。

    按响度裁不掉它（它够响，不算静音），得按形状认：
    **主体语音 → 一段明显的谷 → 又冒起来 → 结束**。认这个谷，从谷处切。
    没有谷就说明结尾是正常收音，不动。
    """
    win = int(sr * 0.02)                        # 20ms 一格
    look = min(hi, int(sr * 0.6))
    seg = a[hi - look:hi]
    env = [max((abs(x) for x in seg[i * win:(i + 1) * win]), default=0)
           for i in range(look // win)]
    if len(env) < 6:
        return hi
    peak = max(env) or 1

    # 找最后一段**连续的谷**（≥40ms 低于峰值 12%），谷之后只要还有东西就是尾巴。
    #
    # 判据的关键是「谷」，不是「谷后面有多响」。初版要求谷后冒到峰值 50% 以上，
    # 结果段 2 的两句只冒到 45% 和 29%，全漏了——而人耳照样听得见。
    # 谷后面那截**是长是短**才是可靠的区分：机械声是 60–140ms 的一小截，
    # 真语音接着说下去会长得多，所以用 TAIL_MAX 卡住，不用响度卡。
    QUIET, MIN_RUN, TAIL_MAX = 0.12, 2, 0.25
    runs, rs = [], None
    for i, v in enumerate(env + [peak]):        # 末尾补一格，让最后一段谷也能收口
        if v < peak * QUIET:
            if rs is None:
                rs = i
        else:
            if rs is not None and i - rs >= MIN_RUN:
                runs.append((rs, i))
            rs = None
    if not runs:
        return hi
    start, end = runs[-1]                       # 最后一段谷
    if end >= len(env):
        return hi                               # 谷一直到结尾，本来就是正常收尾
    burst = env[end:]                           # **只量谷之后那一小截**，不含谷本身。
    # 初版把谷也算进长度，而那两句的谷有 460ms，一量就超限，反倒把本来能裁的漏掉了。
    if max(burst) < peak * 0.15:
        return hi                               # 谷之后没东西
    if len(burst) * win > sr * TAIL_MAX:
        return hi                               # 谷之后还很长，那是真语音，不敢动
    return hi - look + start * win              # 从谷的起点切

def _trim_silence(path: Path, check_tail: bool = True) -> None:
    """裁掉首尾静音与结尾的机械声，就地重写。

    每句自带的首尾静音长短不一（ICL 模式下首部常见 0.7–0.9s、尾部 0.2–0.6s 的 -64 dB
    近静音），旧版按单采样 > -60 dBFS 判有声会被 -53 dB 零星微毛刺骗过导致一刀未裁，
    叠加 SENT_GAP / para_gap 后把停顿撑成 1.55–1.83s。2026-11-23 改按 25ms 帧 RMS
    > TRIM_RMS_DB（-45 dBFS，与 _longest_gap 同口径）定位起止并首尾各留 TRIM_PAD_S
    （30ms）保护气口，再由 SENT_GAP / para_gap 精准控制节奏。

    `check_tail`：结尾机械声检测只对 IndexTTS 开——那是 BigVGAN 对停止符附近
    条件不良帧的渲染产物；Qwen3-TTS 没有这个成因（2026-09-05 审计复核：
    Qwen3 时代 80 句产物零触发），白跑一道启发式只会增加误裁句尾真音的机会。
    """
    import wave
    import struct
    import numpy as np

    with wave.open(str(path)) as w:
        sr, n = w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if n == 0:
        return
    a_np = np.frombuffer(raw, dtype=np.int16)
    win = max(1, int(sr * settings.TRIM_WIN_S))
    hop = max(1, int(sr * settings.TRIM_HOP_S))
    if n >= win:
        x = a_np.astype(np.float64) / 32768.0
        n_frames = 1 + (n - win) // hop
        frames = np.lib.stride_tricks.sliding_window_view(x, win)[::hop][:n_frames]
        rms_db = 20.0 * np.log10(np.sqrt(np.mean(frames ** 2, axis=1) + 1e-12) + 1e-12)
        active = np.flatnonzero(rms_db > settings.TRIM_RMS_DB)
        if len(active) == 0:
            lo, hi = 0, n
        else:
            lo = int(active[0]) * hop
            hi = min(n, int(active[-1]) * hop + win)
    else:
        thr = 32768 * settings.TRIM_DB
        a_list = a_np.tolist()
        lo = next((i for i, v in enumerate(a_list) if abs(v) > thr), 0)
        hi = next((i for i in range(n - 1, -1, -1) if abs(a_list[i]) > thr), n - 1) + 1
    if check_tail:
        hi = _tail_artifact(a_np.tolist(), sr, hi)   # 先砍掉结尾的机械声
    pad = int(sr * settings.TRIM_PAD_S)                # 前后各留 30ms，保护柔辅音与气口
    lo = max(0, lo - pad)
    hi = min(n, hi + pad)
    if hi - lo < int(sr * 0.05):              # 兜底：别把整句裁没了
        lo, hi = 0, n
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes(struct.pack(f"<{hi - lo}h", *a_np[lo:hi].tolist()))

_GAP_WIN = 0.05

def _longest_gap(path: Path) -> float:
    """一个合成单元里最长连续静音的秒数（50 ms 窗 RMS 低于 GAP_DB 记为静音）。

    在 `_trim_silence` 之后量，首尾静音已经裁掉，量到的就是句内停顿。
    """
    import wave
    import numpy as np

    with wave.open(str(path)) as w:
        sr = w.getframerate()
        a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float64) / 32768
    win = max(1, int(sr * _GAP_WIN))
    n = len(a) // win
    if n == 0:
        return 0.0
    rms = np.sqrt((a[: n * win].reshape(n, win) ** 2).mean(axis=1))
    quiet = 20 * np.log10(rms + 1e-12) < qc_readback.GAP_DB
    best = run = 0
    for q in quiet:
        run = run + 1 if q else 0
        best = max(best, run)
    return round(best * _GAP_WIN, 2)

def seed_pins_impl(seg: settings.Segment, seeds: dict | None) -> tuple[int | None, ...]:
    """该段每个合成单元会用的**钉种子**（None = 没钉，走派生式 attempt*1000+index+offset）。

    `seeds` 是 `segment_seeds` 的**原始映射**（不是整个 cfg）：调用方一律传
    `engine.segment_seeds` 或 `cfg["segment_seeds"]`，两者同源。键规则与
    `Engine.segment_seeds` 一致：单句段的单元就是这一段（键 = 段号 label）；
    逐句段的单元是每一句，段级键 label 优先，其次句级老键 `21.1`（兼容旧表）。

    **它是段级复用判据的一部分**（2026-09-13）：此前 `segment_seeds` 完全没进复用
    比对，于是配置里给某段钉了/换了种子，同文本同读音的旧 wav 会被静默复用——
    「改了种子却什么也没发生」，与 `synth_logic` 当初的毛病同一类。
    """
    table = {str(k): int(v) for k, v in (seeds or {}).items()
             if not str(k).startswith("_")}   # _note 注释键：全项目配置纪律，漏了 int(v) 当场崩
    n = len(split_sentences(seg.text))
    if n <= 1:
        return (table.get(str(seg.label)),)
    pin = table.get(str(seg.label))
    return tuple(pin if pin is not None else table.get(f"{seg.label}.{i}")
                 for i in range(1, n + 1))

def render_segment(
    engine: backend.Engine, seg: settings.Segment, dest: Path, tail_pause: float | None = None
) -> settings.Take:
    """生成一段：逐句合成、裁静音、按固定停顿拼起来。

    段尾静音优先级：`tail_pause` 显式参数 > `seg.pause`（稿件 `停顿:` 或 `run()` 解析出的换人停顿）
    > `_para_gap()` 默认值。
    """
    overlay = getattr(engine, "cfg", {}).get("overlay")
    pause = round(
        float(tail_pause) if tail_pause is not None
        else (float(seg.pause) if seg.pause is not None else settings.para_gap()),
        3,
    )
    sents = split_sentences(seg.text)
    if len(sents) <= 1:
        take = _render_one(engine, seg, dest, overlay_label=seg.label)
        speak = take.duration
        _pad_tail(dest, pause)
        take.duration = round(qc_readback.probe_duration(dest), 3)
        take.sentences = [{"text": seg.text, "start": 0.0, "duration": round(speak, 3)}]
        take.seed_pins = list(seed_pins_impl(seg, getattr(engine, "segment_seeds", {})))
        take.pause_after = pause
        return take

    tmp_dir = dest.parent / f".{dest.stem}-sents"
    tmp_dir.mkdir(exist_ok=True)
    try:
        # 段级钉种子在此查一次，逐句往下传（句级键 `21.1` 只可能以句级键存在，
        # 让 _render_one 自己查表会把它静默丢掉——见 _render_one 文档）。
        # **只传真正的钉值**：没钉的句子交给 `_seed_for` 走统一基准（同段各句一致，
        # 段内无音色断层），而把基准当 override 传下去会顺手把重试也钉死。
        pinned = getattr(engine, "segment_seeds", {}).get(str(seg.label))

        def render_pass(seed_pin: int | None):
            """把整段的句子排一遍 → (parts, meta, seeds, worst_cer, tries, skipped)。

            `seeds` 是每句实际用掉的种子连同它的 attempt 次数（选统一种子要用）。
            """
            parts: list[Path] = []
            meta: list[dict] = []
            seeds: list[tuple[int | None, int]] = []
            worst_cer, tries, skipped, at = 0.0, 1, False, 0.0
            for i, s in enumerate(sents, 1):
                p = tmp_dir / f"{i:02d}.wav"
                sub_pin = getattr(engine, "segment_seeds", {}).get(f"{seg.label}.{i}")
                take = _render_one(
                    engine,
                    settings.Segment(
                        seg.index * 100 + i,
                        f"{seg.label}.{i}",
                        s,
                        seg.emotion,
                        seg.speed,
                        seg.voice,
                    ),
                    p,
                    seed_override=seed_pin if seed_pin is not None else sub_pin,
                    overlay_label=seg.label,
                )
                seeds.append(((take.seeds_used or [None])[0], take.attempts))
                parts.append(p)
                d = qc_readback.probe_duration(p)
                meta.append({"text": s, "start": round(at, 3), "duration": round(d, 3)})
                at += d + settings.SENT_GAP
                worst_cer = max(worst_cer, take.cer)
                tries = max(tries, take.attempts)
                skipped = skipped or take.qc_skip is not None
            return parts, meta, seeds, worst_cer, tries, skipped

        # 有人钉过种子就不动：句级钉值（`21.2`）本身就是**有意的**段内不一致，
        # 统一重排会把人的指定盖掉。要统一的是「靠重试换种子才过」那种意外分歧。
        has_pin = pinned is not None or any(
            getattr(engine, "segment_seeds", {}).get(f"{seg.label}.{i}") is not None
            for i in range(1, len(sents) + 1))
        parts, meta, seeds, worst_cer, tries, skipped = render_pass(pinned)
        if not has_pin and len({s for s, _ in seeds}) > 1:
            # **段内种子必须一致。** 某一句靠换种子才过质检时，它会落在与邻居不同的
            # 采样上，成片里就是这一句的音色/语速与上下文断层（2026-09-13 三期实测：
            # 段22 第一句 4208、其余四句 7，人耳听出来的正是「段内音色偏移」）。
            # 质检判据本来就是段级的（过不过看整段），执行也得段级：整段**回基准种子**
            # 重排（不是用那句撞出来的派生种子——7 是人耳盲评选定的基准，整段认它），
            # 那一声过不了质检就按 ASR 盲区豁免交人耳。基准种子整段都过不了（豁免也救不了，
            # 如句内死寂）时才退到第一遍撞出来的那个替代种子，仍是整段统一（D87）。
            base = backend.seed_for(engine, seg, None, 1)
            print(f"  段内种子不一致 {[s for s, _ in seeds]} → 整段回基准种子 {base} 重排",
                  file=sys.stderr)
            alts = sorted({s for s, _ in seeds if s is not None and s != base})
            fail: SystemExit | None = None
            try:
                parts, meta, seeds, worst_cer, tries, skipped = render_pass(base)
            except SystemExit as ex:
                fail = ex
            if fail is not None and len(alts) == 1:
                # 基准种子在某句上就是坏的（D87：句内死寂这类坏样本，换回同一种子必然原样复现）。
                # 第一遍撞出来的替代种子只有一个时，整段统一换它重排——段内仍然一致。
                print(f"  WARN 段落 {seg.label} 按基准种子 {base} 整段重排不达标（{fail}），"
                      f"整段改用种子 {alts[0]} 重排", file=sys.stderr)
                _progress_note(f"基准种子 {base} 不达标，整段改用种子 {alts[0]}")
                try:
                    parts, meta, seeds, worst_cer, tries, skipped = render_pass(alts[0])
                    fail = None
                except SystemExit as ex:
                    fail = ex
            if fail is not None:
                # 不回退到第一遍：那会拼出「一半基准种子、一半派生种子」的音频，
                # 比两种都差。诚实失败 + 给出退路（单段钉种子是既有机制）。
                raise SystemExit(
                    f"{fail}\n"
                    f"     ↑ 这段是「某句靠重试换种子才过」的段，按基准种子 {base}"
                    f"{'、替代种子 ' + str(alts[0]) if len(alts) == 1 else ''} 整段重排后"
                    f"仍不达标。\n"
                    f"       退路：给这一段钉另一个种子"
                    f"（config/voice.json 的 segment_seeds，键 \"{seg.label}\"）。")
        seeds_used: list[int] = [s for s, _ in seeds if s is not None]
        _concat_with_gap(parts, dest, settings.SENT_GAP)
        _pad_tail(dest, pause)
        # 段级 Take 的情绪/语速/音色按段落声明记录（与上面逐句渲染无关：
        # 一个段落的声明对它内部每个句子都成立）；注入记录按段汇总去重。
        emo_name, _ = settings.resolve_emotion(engine.cfg, seg.emotion)
        spd_name, _ = settings.resolve_speed(engine.cfg, seg.speed)
        eff_voice = settings.norm_voice(seg.voice)
        voice_ref = settings.voice_ref_key(engine.cfg, eff_voice) if eff_voice is not None else None
        emo_anchor = settings.emotion_anchor_key(engine.cfg, seg.emotion, eff_voice)
        seg_injections = settings.speakable_traced(
            seg.text, getattr(engine, "kind", "qwen3_tts"), overlay=overlay, label=seg.label
        )[1]
        return settings.Take(seg.index, seg.label, seg.text, dest.name,
                    round(qc_readback.probe_duration(dest), 3), round(worst_cer, 4), tries, meta,
                    qc_skip="asr-blind" if skipped else None,
                    speakable=settings.speakable(
                        seg.text, getattr(engine, "kind", "qwen3_tts"), overlay=overlay, label=seg.label
                    ),
                    emotion=emo_name, speed=spd_name,
                    g2p_injections=seg_injections or None,
                    synth_logic=settings.SYNTH_LOGIC_VERSION,
                    seed_pins=list(seed_pins_impl(seg, getattr(engine, "segment_seeds", {}))),
                    seeds_used=seeds_used or None,
                    seed_base=getattr(engine, "seed_offset", 0),
                    voice=eff_voice, voice_ref=voice_ref, pause_after=pause,
                    emotion_anchor=emo_anchor)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

def _fade_edges(samples: list[int], sr: int) -> list[int]:
    """余弦淡入淡出。

    **不要用线性。** 线性淡出在淡出的起点留下一个折角——包络连续但导数不连续，
    那个折角本身就会响。2026-07-29 实测 10ms 线性淡出后仍有 6/37 个句边界
    超过 -29 dBFS，最响 -23 dBFS。余弦曲线两端导数都为零，没有折角。
    """
    k = min(int(sr * settings.SENT_FADE), len(samples) // 2)
    if k <= 0:
        return samples
    out = list(samples)
    for i in range(k):
        g = 0.5 * (1.0 - math.cos(math.pi * i / k))
        out[i] = int(out[i] * g)
        out[-1 - i] = int(out[-1 - i] * g)
    return out

def _concat_with_gap(parts: list[Path], dest: Path, gap: float) -> None:
    import wave
    import struct

    with wave.open(str(parts[0])) as w:
        sr = w.getframerate()
    silence = [0] * int(sr * gap)
    out: list[int] = []
    for i, p in enumerate(parts):
        with wave.open(str(p)) as w:
            n = w.getnframes()
            out.extend(_fade_edges(list(struct.unpack(f"<{n}h", w.readframes(n))), sr))
        if i < len(parts) - 1:
            out.extend(silence)
    with wave.open(str(dest), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes(struct.pack(f"<{len(out)}h", *out))

def _pad_tail(path: Path, secs: float) -> None:
    """段尾追加 `secs` 秒纯静音。必须在 `_trim_silence` / `_concat_with_gap` 之后调用，
    否则会被裁掉。纯数字零不会产生包络阶跃（见 SENT_FADE 注释）。
    """
    if secs <= 0:
        return
    import wave
    import struct
    with wave.open(str(path)) as w:
        sr = w.getframerate()
        data = w.readframes(w.getnframes())
    extra = int(round(sr * secs))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes(data + struct.pack(f"<{extra}h", *([0] * extra)))

def repad_tail(path: Path, old_pause: float, new_pause: float) -> None:
    """无损重垫段尾纯静音：只剥离尾部至多 `old_pause` 秒的精确零值采样，再追加 `new_pause` 秒纯静音。

    用于调 `停顿:` 或 `script.turn_gap` 时原地生效，无需重跑 TTS 模型，语音本体逐采样不变。
    临时文件采用点前缀隐藏命名并在异常时清理，避免残留文件被 `seg-*.wav` 误匹配。
    """
    import struct
    import wave

    with wave.open(str(path)) as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError(
                f"_repad_tail 仅支持单声道 16-bit PCM WAV（收到 {w.getnchannels()}ch / {w.getsampwidth()*8}bit）：{path}"
            )
        sr = w.getframerate()
        n = w.getnframes()
        samples = list(struct.unpack(f"<{n}h", w.readframes(n)))
    trim_max = min(len(samples), int(round(sr * max(0.0, float(old_pause)))))
    trimmed = 0
    while trimmed < trim_max and samples[-1 - trimmed] == 0:
        trimmed += 1
    body = samples[: len(samples) - trimmed] if trimmed else samples
    new_extra = int(round(sr * max(0.0, float(new_pause))))
    out = body + ([0] * new_extra)
    tmp = path.parent / f".{path.stem}.repad.tmp.wav"
    try:
        with wave.open(str(tmp), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
            w.writeframes(struct.pack(f"<{len(out)}h", *out))
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

def _take_path(dest: Path, attempt: int) -> Path:
    """第 attempt 次尝试的临时音频文件。"""
    return dest.parent / f".{dest.stem}.{attempt}.wav"

def _cleanup_takes(dest: Path, attempts: int) -> None:
    """删掉全部尝试的临时文件。"""
    for i in range(1, attempts + 1):
        _take_path(dest, i).unlink(missing_ok=True)

def _best_take(dest: Path, want: float) -> tuple[int, float] | None:
    """豁免路径：从几次尝试里挑「时长达标且最接近估算时长」的一次。

    ASR 盲区段的回读内容不可信，时长是唯一客观质量指标——漏读/重复会改变
    时长（超带被排除），同一句不同种子之间「哪个念得稳」只有时长能比。
    """
    best = None
    for i in range(1, settings.ATTEMPTS + 1):
        p = _take_path(dest, i)
        if not p.exists():
            continue
        d = qc_readback.probe_duration(p)
        ratio = d / want if want else 0.0
        if not (settings.DUR_BAND[0] <= ratio <= settings.DUR_BAND[1]):
            continue
        # 句内死寂不是 ASR 盲区，人耳一听就是坏的——不许经豁免交出去（D87）
        if _longest_gap(p) >= settings.MAX_INNER_GAP:
            continue
        if best is None or abs(d - want) < abs(best[1] - want):
            best = (i, d)
    return best

def _render_one(
    engine: backend.Engine,
    seg: settings.Segment,
    dest: Path,
    seed_override: int | None = None,
    overlay_label: str | None = None,
) -> settings.Take:
    """生成一句，直到它通过质检；用尽重试仍不过则抛错。

    `seed_override` 是 `render_segment` 传下来的**段级固定种子**：逐句合成时
    每句的 Segment.label 是 `21.1`/`21.2`，而 `segment_seeds` 的键是稿件里的
    段号（`21`）——`_render_one` 自己查表永远查不到，钉的种子会静默失效
    （2026-09-12 实测：钉了 21 的种子，重渲染时长与派生种子那版一模一样）。
    所以查表发生在本函数：先看段级 override，再看句级标签（兼容老表的 13.1 式键）。
    段级 override 由 `render_segment` 查好后传入（它的键跟稿件的段号走），本函数
    自己的查表只兜**句级老键**与**单句路径**（单句段的 label 就是段号，两者同键）。
    
    **ASR 盲区豁免（2026-08-15 加，2026-08-16 改判据）：** Qwen3-TTS 用日语参考
    音色念中文时，Whisper 会把整句听成假名/近音字（「世界忽然退远了」→
    「ク兰テイエンロ」），CER 30-100%，而音频实际念对了（人耳确认）。
    这是 ASR 对音色的失真，不是 TTS 随机念错（S4：门禁拿不到能证伪的信息时，
    跳过样本，不定罪）。

    **豁免判据就是「3 次不同种子全部不达标 + 时长达标」。**
    旧判据还要求回读文本两两相似（_reads_agree），2026-08-16 段落 5.1 实测
    证明它是错的：三次回读在「假名乱码」与「近音中文」两种失真模式间摇摆，
    CER 60/60/30%、内容互不相似，而音频是对的——「转录内容稳定」只是盲区的
    充分条件，不是必要条件。到这一步时，三个不同种子生成的音频 Whisper
    全部听不出正常内容，「无论 TTS 怎么生成 ASR 都严重失真」本身就是盲区证据。
    跑飞风险由两道闸兜住：漏读/重复会改变时长（被 ok_dur 拦下）；豁免只保留
    音频并标 `qc_skip`，成片交人前必须人耳确认——跳过不是通过。
    """
    last = ""
    heard_all: list[str] = []
    # 情绪/语速/音色在循环外解析一次。表外词在这里报错而不是静默回退：
    # 静默回退会造出「写了但没生效」的安慰剂，而防这种安慰剂正是它们进 manifest 的目的。
    emo_name, emo_params = settings.resolve_emotion(engine.cfg, seg.emotion)
    spd_name, _spd_coef = settings.resolve_speed(engine.cfg, seg.speed)
    eff_voice = settings.norm_voice(seg.voice)
    voice_spec = settings.resolve_voice(engine.cfg, eff_voice) if eff_voice is not None else None
    voice_ref = settings.voice_ref_key(engine.cfg, eff_voice) if eff_voice is not None else None
    emo_anchor = settings.emotion_anchor_key(engine.cfg, seg.emotion, eff_voice)
    voice_cpm = voice_spec["cpm"] if voice_spec else None
    want = (
        qc_readback.expected_duration(seg.text, cpm=voice_cpm)
        if voice_cpm is not None
        else qc_readback.expected_duration(seg.text)
    )
    engine_kind = getattr(engine, "kind", "qwen3_tts")
    overlay = getattr(engine, "cfg", {}).get("overlay")
    eff_label = overlay_label if overlay_label is not None else seg.label
    # 每次尝试写独立临时文件（最后 os.replace 到 dest），豁免时要挑 3 次里最好的。
    # 旧实现每次覆盖同一 dest：豁免路径保留的是**最后一次**尝试，而三次是不同种子，
    # 最后一次可能最差（2026-08-16 段落 5.1：attempt 3 把エウテルペ 念成 3s，
    # 前两次歌名时长正常——对 ASR 盲区段，时长是唯一客观质量指标）。
    for attempt in range(1, settings.ATTEMPTS + 1):
        # 只有喂给模型的这份要剥引号。**回读比对那边不用管**——
        # `normalize` 早就把引号算进 `_DROP` 里了，这也正是这个 bug 藏得住的原因：
        # 参考文本没引号，回读多出「非」「匪」两个字，只算 2 处插入，
        # CER 7% 远在 20% 门槛之下，门禁照常放行，要人听出来才发现。
        tmp = dest.parent / f".{dest.stem}.{attempt}.wav"
        seed = backend.seed_for(engine, seg, seed_override, attempt)
        # v2 链路（架构设计三.2）：剥符号 → readings 逐案 override → 拼音直注
        #（顺序与理由见 speakable_traced：同键交拼音，其余 readings 必须抢在直注前）。
        # 注入记录进 Take.g2p_injections：机器做的替换与 readings 表一样要可审计。
        spk_text, injections = settings.speakable_traced(
            seg.text, engine_kind, overlay=overlay, label=eff_label
        )
        # 仅在段落显式声明了命名音色时传 `voice=`，保持对只收 5 参的历史单音色测桩兼容。
        if eff_voice is not None:
            engine.synthesize(
                spk_text, tmp, attempt, seed=seed, emo_params=emo_params, voice=eff_voice
            )
        else:
            engine.synthesize(spk_text, tmp, attempt, seed=seed, emo_params=emo_params)
        # **裁剪要排在回读之前。** 裁掉的是首尾静音与结尾的机械声，但判据是启发式的，
        # 万一切进了句尾真实的字，只有回读能发现。放在回读之后裁就没人管了。
        # 机械声检测只对 IndexTTS 有意义（Qwen3 无此成因，80 句零触发——见 _trim_silence）。
        _trim_silence(tmp, check_tail=(engine.kind == "indextts"))
        dur = qc_readback.probe_duration(tmp)
        ratio = dur / want if want else 0.0
        gap = _longest_gap(tmp)
        heard = qc_readback.transcribe(tmp)
        edits, err = qc_readback.cer(seg.text, heard)
        heard_all.append(heard)

        ok_dur = settings.DUR_BAND[0] <= ratio <= settings.DUR_BAND[1]
        ok_cer = qc_readback.readback_passes(edits, err)
        ok_gap = gap < settings.MAX_INNER_GAP

        # 级联仲裁（架构设计三.5）：**主读不过才请仲裁**，不是分数融合——
        # 两个 ASR 的 CER 不可比，混合分数等于把两把不同的尺子接起来量。
        attempt_heards: list[tuple[str, float]] = [(heard, err)]
        arbitrated = False
        if not ok_cer:
            _, arbiter = qc_readback.asr_backends()
            if arbiter:
                try:
                    alt = asr.transcribe_audio(tmp, backend=arbiter)[0]
                    a_edits, a_err = qc_readback.cer(seg.text, alt)
                    attempt_heards.append((alt, a_err))
                    if qc_readback.readback_passes(a_edits, a_err):
                        heard, edits, err = alt, a_edits, a_err
                        ok_cer = True
                        arbitrated = True
                        heard_all.append(f"[仲裁/{arbiter} 通过] {alt}")
                    else:
                        heard_all.append(f"[仲裁/{arbiter} 也未过] {alt}")
                except Exception as ex:
                    # 不静默：仲裁后端故障会让「主读不过」直接掉进重试链，
                    # 若不说清楚，人看到的现象是「质检莫名变严」
                    print(f"    WARN 仲裁后端 {arbiter} 执行失败: {type(ex).__name__}: {ex}",
                          file=sys.stderr)
        if ok_dur and ok_cer and ok_gap:
            os.replace(tmp, dest)
            _cleanup_takes(dest, settings.ATTEMPTS)
            return settings.Take(seg.index, seg.label, seg.text, dest.name,
                        round(dur, 3), round(err, 4), attempt,
                        speakable=spk_text, emotion=emo_name, speed=spd_name,
                        g2p_injections=injections or None, asr_arbitrated=arbitrated,
                        synth_logic=settings.SYNTH_LOGIC_VERSION,
                        seeds_used=[seed], seed_base=getattr(engine, "seed_offset", 0),
                        voice=eff_voice, voice_ref=voice_ref,
                        emotion_anchor=emo_anchor)

        why = []
        if not ok_gap:
            why.append(f"句内静音 {gap:.1f}s（门槛 {settings.MAX_INNER_GAP:.1f}s）")
        if not ok_dur:
            why.append(f"时长 {dur:.1f}s / 估算 {want:.1f}s = {ratio:.2f}×")
        if not ok_cer:
            why.append(f"回读差 {edits} 音节（CER {err:.0%}）「{heard[:40]}」")
            if qc_readback.LATIN.search(seg.text):
                why.append(f"本句含 {len(qc_readback.LATIN.findall(seg.text))} 个拉丁专名，"
                           f"CER 判定参考性下降，归 03.5 人耳")
        last = "；".join(why)
        print(f"  第 {attempt} 次不过：{last}", file=sys.stderr)
        # 段号由读取方给（摘要「段 X 合成中」、该段徽标），这里只说句与次：拆句段的单元 label 是「段号.句号」
        sent = (f"第 {seg.label[len(overlay_label) + 1:]} 句" if overlay_label and seg.label != overlay_label else "")
        _progress_note(f"{sent}第 {attempt} 次不过：{last}")

        # D167 / D177：
        # - 含假名句：Whisper 易切语言模式把整句写乱，ok_dur/ok_gap 达标即按 asr-blind 放行；
        # - 含未豁免拉丁字母句（_latin_blind_prone，已与 cer() 同口径剔除豁免歌名，不设 >20% 前置门槛）：
        #   总 CER 越线时经有界通配符中文骨架复核 `_non_latin_readback_passes`（本轮主读或仲裁任一过关），
        #   证实仅拉丁专名被同音转写、中文主干无漏读/跑飞/重复后当次放行；否则照常重试。
        # 纯中文句不进本分支；时长与句内死寂照常拦，不设首轮限制（某次时长不达标重试后，下次达标当次放行）。
        blind_exempt = False
        blind_err = err
        if not ok_cer and ok_dur and ok_gap and qc_readback.asr_blind_prone(seg.text):
            if qc_readback.KANA.search(seg.text):
                blind_exempt = True
            else:
                for h_text, h_err in attempt_heards:
                    if qc_readback.non_latin_readback_passes(seg.text, h_text):
                        blind_exempt = True
                        blind_err = h_err
                        break
        if blind_exempt:
            os.replace(tmp, dest)
            _cleanup_takes(dest, settings.ATTEMPTS)
            print(
                f"  ASR 盲区即放行（句含假名/拉丁专名，回读不可信，交 03.5 人耳）：{seg.text[:30]}…",
                file=sys.stderr,
            )
            _progress_note(f"{sent}按 ASR 盲区放行（含假名/拉丁专名，未验证，人耳兜底）")
            return settings.Take(seg.index, seg.label, seg.text, dest.name,
                        round(dur, 3), round(blind_err, 4), attempt,
                        sentences=None, qc_skip="asr-blind",
                        speakable=spk_text, emotion=emo_name, speed=spd_name,
                        g2p_injections=injections or None,
                        synth_logic=settings.SYNTH_LOGIC_VERSION,
                        seeds_used=[seed], seed_base=getattr(engine, "seed_offset", 0),
                        voice=eff_voice, voice_ref=voice_ref,
                        emotion_anchor=emo_anchor)

    # 3 次重试都用尽且全不达标。判是否 ASR 盲区：时长达标即豁免，不要求
    # 回读文本两两相似（2026-08-16 段落 5.1：三次回读 CER 60/60/30%、
    # 失真模式在假名乱码与近音中文间摇摆，内容互不相似而音频实际念对）。
    best = _best_take(dest, want)
    if best is not None:
        attempt, dur = best
        os.replace(dest.parent / f".{dest.stem}.{attempt}.wav", dest)
        _cleanup_takes(dest, settings.ATTEMPTS)
        print(f"  ASR 盲区豁免（3 次回读均严重失真，人耳确认）：{seg.text[:30]}…",
              file=sys.stderr)
        print(f"    回读：{['「' + h[:30] + '」' for h in heard_all]}", file=sys.stderr)
        return settings.Take(seg.index, seg.label, seg.text, dest.name,
                    round(dur, 3), round(err, 4), settings.ATTEMPTS,
                    sentences=None, qc_skip="asr-blind",
                    speakable=spk_text, emotion=emo_name, speed=spd_name,
                    g2p_injections=injections or None,
                    synth_logic=settings.SYNTH_LOGIC_VERSION,
                    # 豁免段交的是**被选中那一次** attempt 的音频，所以要按它重算种子，
                    # 不能沿用循环里最后一次的值（选中的未必是最后一次）。
                    seeds_used=[backend.seed_for(engine, seg, seed_override, attempt)],
                    seed_base=getattr(engine, "seed_offset", 0),
                    voice=eff_voice, voice_ref=voice_ref,
                    emotion_anchor=emo_anchor)

    _cleanup_takes(dest, settings.ATTEMPTS)
    raise SystemExit(
        f"FAIL 段落 {seg.label} 重试 {settings.ATTEMPTS} 次仍不达标（{last}）。\n"
        f"     原文：{seg.text}\n"
        f"     不降标准硬交。可能是这段太长或有生僻表达，改稿或换参考干声后重跑。"
    )

def stale_downstream(episode: Path, audio: list[dict]) -> list[str]:
    """级联校验（2026-08-18 复盘①）：本次重跑改了段时长后，下游 04-clips*.json
    里哪些段级时长已经不对齐。

    局部重跑只重写 manifest，`04-clips.json` / `04-clips.approved.json` 存的还是
    旧时长——approve 与 render 的闸当然会拦，但那是几小时后要渲染时才发现，
    排查还得倒推「哪一步改了什么」。脏数据在产生的这一刻就指出来。
    返回告警行列表，空 = 下游干净或还不存在（还没排片，正常）。
    """
    out: list[str] = []
    for name in ("04-clips.json", "04-clips.approved.json"):
        p = episode / name
        if not p.exists():
            continue
        segs = json.loads(p.read_text(encoding="utf-8"))["segments"]
        violations = verify_alignment(segs, audio)
        if violations:
            out.append(f"{name} 与新配音不对齐（{len(violations)} 段）："
                       + "；".join(violations[:3])
                       + ("…" if len(violations) > 3 else ""))
    return out

SYNTH_LOCK = ".tts.lock"

_pid_alive = paths.pid_alive

_SHARD_LOCK_RE = re.compile(r"^\.tts\.shard-([1-9]\d*)-of-([1-9]\d*)\.lock$")

def _check_conflicting_synth_locks(out_dir: Path, lock_name: str) -> None:
    """检查配音主锁 `.tts.lock` 与分片锁 `.tts.shard-k-of-N.lock` 的交叉互斥（P0-6）。

    互斥矩阵：
    - 拿主锁（全量 run / merge-shards）时，拒绝任何存活 PID 的分片锁；
    - 拿分片锁（k/N）时，拒绝存活 PID 的主锁，并拒绝存活 PID 的异 N 分片锁（M != N）；
    - 同 N 不同 k 的分片锁允许并发（各自只写本片 seg-XX.wav 与 manifest.shard-k-of-N.json）。
    """
    m_cur = _SHARD_LOCK_RE.fullmatch(lock_name)
    cur_total = int(m_cur.group(2)) if m_cur else None

    if cur_total is None:
        # 拿主锁：扫描全部存活分片锁
        for p in sorted(out_dir.iterdir()):
            if p.name == lock_name or not _SHARD_LOCK_RE.fullmatch(p.name) or not p.is_file():
                continue
            try:
                raw = p.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if raw.isdigit() and _pid_alive(int(raw)):
                raise SystemExit(
                    f"FAIL 本期正有分片配音进程在跑（pid {raw}，{p.name}）。"
                    "等全部分片结束再执行全量配音或合并，避免读写竞态破坏音频与 manifest"
                )
        return

    # 拿分片锁 k/N：先检主锁，再检异 N 分片锁
    main_lock = out_dir / SYNTH_LOCK
    if main_lock.is_file():
        try:
            raw = main_lock.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            raw = ""
        if raw.isdigit() and _pid_alive(int(raw)):
            raise SystemExit(
                f"FAIL 本期正有主配音/合并进程在跑（pid {raw}，{SYNTH_LOCK}）。"
                "等它结束再启动分片配音，避免互相覆盖音频与 manifest"
            )
    for p in sorted(out_dir.iterdir()):
        if p.name == lock_name or not p.is_file():
            continue
        m_other = _SHARD_LOCK_RE.fullmatch(p.name)
        if not m_other or int(m_other.group(2)) == cur_total:
            continue
        try:
            raw = p.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if raw.isdigit() and _pid_alive(int(raw)):
            raise SystemExit(
                f"FAIL 本期正有不同拆法的分片配音进程在跑（pid {raw}，{p.name}，"
                f"当前拆法总片数 N={cur_total}）。不同拆法的段归属重叠，禁止并发运行"
            )

@contextmanager
def synth_lock(out_dir: Path, lock_name: str = SYNTH_LOCK):
    """同一期同时只许一个 tts 在合成（2026-10-13《束胸力学》实测补；D178 补交叉互斥）。

    此前只有 `--apply-patch` 拿锁（`.apply_patch.lock`），普通 `tts` / `--redo` 不拿：面板的 apply-patch
    与 AVA 在 bash 里跑的 `--redo` 两度同时配同一期，两个进程交替整份重写同一份 manifest、同一批 wav。
    这把锁与 `.apply_patch.lock` 分开：后者还管「应用期间不许录新纠错」，普通重配时人照样可以边听边标；
    apply-patch 外层持纠错锁、内层递归的 run 持这把，两把不嵌套同一文件。

    锁里写持锁 pid。pid 已不在（AVA 的作业被停时整组 SIGKILL，锁来不及删）就接管并说一句——
    判据与 `corrections clear-stale-lock` 相同；pid 还活着就拒。
    D178 交叉互斥：拿锁前后各做一次冲突锁复检（双检消除 TOCTOU 竞态窗口），若复检命中冲突锁则立即释放自锁退出。
    """
    _check_conflicting_synth_locks(out_dir, lock_name)
    lock = out_dir / lock_name
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            break
        except FileExistsError:
            raw = lock.read_text(encoding="utf-8", errors="replace").strip()
            if raw.isdigit() and _pid_alive(int(raw)):
                raise SystemExit(
                    f"FAIL 本期已有一个配音进程在跑（pid {raw}，{lock.name}）。等它结束再重配——"
                    f"进度看 03.5 预览栏；两个进程同时配同一期会互相覆盖 manifest 与音频")
            print(f"WARN 接管残留的配音锁（持锁进程 {raw or '?'} 已不在，多半是被强停的作业）",
                  file=sys.stderr)
            lock.unlink(missing_ok=True)
    else:
        raise SystemExit(f"FAIL 拿不到配音锁 {lock}（反复被占），稍后再试")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    try:
        # 持锁后二次复检：阻断主锁与分片锁（或异 N 分片锁）同时抢锁的 TOCTOU 窗口
        _check_conflicting_synth_locks(out_dir, lock_name)
        yield
    finally:
        try:
            if lock.read_text(encoding="utf-8").strip() == str(os.getpid()):
                lock.unlink()
        except OSError:
            pass

PROGRESS_FILE = ".tts_progress.json"

class Progress:
    """`03-audio/.tts_progress.json`：这一轮配音合成到哪了（D87）。

    重配有三个入口——顺听面板按钮、AVA 在 bash 里跑 `--redo`、终端——面板只能从盘上读状态。
    每次状态变化整份原子重写（文件很小）。SIGKILL/断电会让 state 停在 running，
    由读取方用 pid 判成「中断」（同 `.apply_patch.lock` 的口径）。
    """

    def __init__(self, path: Path, queue: list[str]):
        self.path = path
        self.data: dict = {
            "v": 1, "pid": os.getpid(), "started_at": _now_iso(), "state": "running",
            "queue": queue, "done": {}, "current": None, "note": None,
            "finished_at": None, "error": None,
        }
        self._write()

    def _write(self) -> None:
        paths.atomic_write(self.path, json.dumps(self.data, ensure_ascii=False, indent=2))

    def begin(self, label: str) -> None:
        self.data.update(current=label, note=None)
        self._write()

    def note(self, msg: str) -> None:
        self.data["note"] = msg
        self._write()

    def finish(self, label: str) -> None:
        self.data["done"][label] = _now_iso()
        self.data.update(current=None, note=None)
        self._write()

    def end(self, error: BaseException | None = None) -> None:
        self.data["finished_at"] = _now_iso()
        if error is None:
            self.data["state"] = "ok"
        else:
            self.data["state"] = "failed"
            text = str(error) if not isinstance(error, KeyboardInterrupt) else "被中断（Ctrl-C / SIGINT）"
            self.data["error"] = (text or type(error).__name__)[:300]
        self._write()

#: 正在跑的那一轮（`_render_one` 的「第 k 次不过」经 `_progress_note` 写进去）；非 run 调用时为 None
_ACTIVE_PROGRESS: Progress | None = None

def set_active_progress(prog: Progress | None) -> None:
    global _ACTIVE_PROGRESS
    _ACTIVE_PROGRESS = prog

def _progress_note(msg: str) -> None:
    if _ACTIVE_PROGRESS is not None:
        _ACTIVE_PROGRESS.note(msg)

def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")

# 跨模块公开契约（供 corrections.py 复用）
seed_pins = seed_pins_impl
