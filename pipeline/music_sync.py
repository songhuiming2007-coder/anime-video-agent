"""同版 MV 的音轨定位与成片采样。匹配无解时交人判，不以手填时间冒充同步。"""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

from . import paths

# 8 kHz 单声道保留节拍和人声，定位粒度 0.125 ms；限制整轨 FFT 内存，不拿长演唱会当单曲 MV。
RATE = 8000
MAX_MV_S = 900


def _decode(path: Path, start: float, args: list[str]) -> bytes:
    proc = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{start:.6f}",
                           "-i", str(path), *args, "-"], check=False,
                          capture_output=True)
    if proc.returncode or not proc.stdout:
        raise ValueError(f"{path.name} 解码失败：{proc.stderr.decode(errors='replace')[-300:]}")
    return proc.stdout


def audio(path: Path, start: float, dur: float, stream: str = "a:0") -> np.ndarray:
    raw = _decode(path, start, ["-map", f"0:{stream}", "-t", f"{dur:.6f}", "-ac", "1",
                                "-ar", str(RATE), "-f", "f32le"])
    return np.frombuffer(raw, dtype="<f4")


def lag(source: np.ndarray, sample: np.ndarray, expected: float,
        max_jump: float | None = None) -> float:
    """归一化互相关（逐窗口能量归一）：只在完整覆盖 sample 的位置找唯一峰。

    `max_jump` 把搜索限制在期望位置附近，防止响度相近的重复段落抢峰。
    """
    if len(sample) < RATE or len(source) < len(sample):
        raise ValueError("不足 1 秒或源片过短")
    n = 1 << (len(source) + len(sample) - 2).bit_length()
    cross = np.fft.rfft(source, n) * np.fft.rfft(sample, n).conj()
    z = np.fft.irfft(cross, n)[:len(source) - len(sample) + 1]
    # 按窗口局部能量归一：音量、侧链和淡入淡出都不改变峰的位置。
    cum = np.concatenate(([0.0], np.cumsum(source.astype(float) ** 2)))
    scores = z / (np.sqrt(np.maximum(cum[len(sample):] - cum[:-len(sample)], 1e-12))
                  * np.linalg.norm(sample))
    i0 = round(expected * RATE)
    span = round(max_jump * RATE) if max_jump else None
    lo = max(0, i0 - span) if span else 0
    hi = min(len(scores) - 1, i0 + span) if span else len(scores) - 1
    if lo > hi:
        raise ValueError(f"期望位置 {expected:.1f}s 不在源片可匹配范围内")
    i = lo + int(scores[lo:hi + 1].argmax())
    peak = float(scores[i])
    # ±20ms 内属于同一瞬态；其余位置至少低 20%。噪声峰一般 <6σ，实测混合旁白 >30σ。
    radius = RATE // 50
    near = scores[lo:hi + 1]
    keep = max(0, i - lo - radius)
    near[keep:min(len(near), keep + 2 * radius + 1)] = 0
    if not np.isfinite(peak) or peak < .15 or peak <= 1.15 * near.max():
        raise ValueError(f"源片 {expected:.1f}s 处无唯一可信波形峰"
                         f"（静音、MV 剪辑或版本不同，峰值 {peak:.2f}）")
    return i / RATE - expected


def locate(mv: np.ndarray, song: np.ndarray) -> float:
    """从头、中、尾独立反推同一起点，拒绝中途剪辑、变速和弱相关的录音。"""
    size = min(5 * RATE, len(song) // 3)
    starts = []
    for offset in (0, (len(song) - size) // 2, len(song) - size):
        sample = song[offset:offset + size]
        start = lag(mv, sample, offset / RATE)
        pos = round(start * RATE) + offset
        ref = mv[pos:pos + size]
        # 同版转码通常 >0.9，带音效的 MV 实测约 0.55，现场不同录音不应靠弱峰通过。
        if np.dot(sample, ref) < .45 * np.linalg.norm(sample) * np.linalg.norm(ref):
            raise ValueError(f"曲内 {offset / RATE:.1f}s 处音轨相关性不足，需确认是否同版")
        starts.append(start)
    if max(starts) - min(starts) > .020:
        raise ValueError(f"首中尾偏移不一致（{min(starts):.3f}/{max(starts):.3f}s，超过半个 24fps 帧）")
    start = round(sorted(starts)[1], 3)
    if start < 0 or round(start * RATE) + len(song) > len(mv) + RATE // 1000:
        raise ValueError("匹配区间超出 MV 音轨")
    return start


def resolve(episode: Path, visual: str, track: str, t0: float, dur: float) -> tuple[Path, float]:
    from . import render
    tag, _ = visual.rsplit(None, 1)
    src, rec = render._source_record(episode, tag)
    length, _, gap = render._probe_source(src)
    if length > MAX_MV_S or dur > length:
        raise ValueError(f"仅接受不超过 {MAX_MV_S}s 且能覆盖前景的单曲 MV")
    mv = audio(src, 0, length, render.resolve_audio_stream_spec(rec))
    song = audio(paths.ROOT / track, t0, dur)
    if len(song) < round((dur - .020) * RATE):
        raise ValueError("曲库选段解码不完整")
    start = locate(mv, song)
    if start + dur > length - gap + 1e-6:
        raise ValueError("MV 画面不足，不能放慢同步段")
    return src, start


def align_plan(episode: Path, plan: dict) -> list[str]:
    """只更新内存画面起点，绝不改变歌曲、成片时长或稿件。"""
    tracks = {tr['name']: tr['path'] for tr in plan.get('tracks') or []}
    changes = []
    for b in plan.get('blocks') or []:
        if not b.get('mv_sync'):
            continue
        vis = b['visual']
        try:
            _, start = resolve(episode, vis, tracks[b['title']], b['t0'], b['dur'])
        except (ValueError, OSError, subprocess.CalledProcessError, SystemExit) as exc:
            raise SystemExit(f"FAIL {b['label']} MV同步 {vis}：{exc}，需人审") from exc
        b['visual'] = f"{vis.rsplit(None, 1)[0]} {start:.3f}"
        changes.append(f"{b['label']} {vis} → {start:.3f}s")
    return changes


def frame(path: Path, at: float) -> np.ndarray:
    # 只取画面中心，避开顶栏、歌名和字幕，按渲染的等比缩放留边。
    raw = _decode(path, at, ["-map", "0:v:0", "-frames:v", "1", "-vf",
                            "scale=96:54:force_original_aspect_ratio=decrease,pad=96:54:(ow-iw)/2:(oh-ih)/2,format=gray",
                            "-f", "rawvideo"])
    return np.frombuffer(raw, np.uint8).reshape(54, 96)[10:-10, 12:-12]


def frame_score(a: np.ndarray, b: np.ndarray) -> float | None:
    if min(a.std(), b.std()) < 3:  # 灰度 0–255：近纯色画面无法证明同步
        return None
    return float(np.corrcoef(a.ravel(), b.ravel())[0, 1])
