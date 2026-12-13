"""同版 MV 的音轨定位与成片采样。匹配无解时交人判，不以手填时间冒充同步。"""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

from . import ffmpeg_env, paths

# 8 kHz 单声道保留节拍和人声，定位粒度 0.125 ms；限制整轨 FFT 内存，不拿长演唱会当单曲 MV。
RATE = 8000
MAX_MV_S = 900


def _decode(path: Path, start: float, args: list[str]) -> bytes:
    if start < 0:
        raise ValueError(f"解码起点不能为负：{start:.3f}s")
    proc = subprocess.run([ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-v", "error", "-ss", f"{start:.6f}",
                           "-i", str(path), *args, "-"], check=False,
                          capture_output=True)
    if proc.returncode or not proc.stdout:
        raise ValueError(f"{path.name} 解码失败：{proc.stderr.decode(errors='replace')[-300:]}")
    return proc.stdout


def audio(path: Path, start: float, dur: float | None = None,
          stream: str = "a:0") -> np.ndarray:
    args = ["-map", f"0:{stream}"]
    if dur is not None:
        if dur <= 0:
            raise ValueError(f"解码时长必须为正：{dur:.3f}s")
        args += ["-t", f"{dur:.6f}"]
    args += ["-ac", "1", "-ar", str(RATE), "-f", "f32le"]
    return np.frombuffer(_decode(path, start, args), dtype="<f4")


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
    if max_jump is not None and max_jump < 0:
        raise ValueError(f"搜索半径不能为负：{max_jump:.3f}s")
    i0 = round(expected * RATE)
    span = round(max_jump * RATE) if max_jump is not None else None
    lo = max(0, i0 - span) if span is not None else 0
    hi = min(len(scores) - 1, i0 + span) if span is not None else len(scores) - 1
    if lo > hi:
        raise ValueError(f"期望位置 {expected:.1f}s 不在源片可匹配范围内")
    i = lo + int(scores[lo:hi + 1].argmax())
    peak = float(scores[i])
    # ±20ms 内属于同一瞬态，严格按峰位置对称抹除；其余位置必须低 15% 以上。
    radius = RATE // 50
    rel = i - lo
    near = scores[lo:hi + 1]
    near[max(0, rel - radius):min(len(near), rel + radius + 1)] = 0
    if not np.isfinite(peak) or peak < .15 or peak <= 1.15 * near.max():
        raise ValueError(f"源片 {expected:.1f}s 处无唯一可信波形峰"
                         f"（静音、MV 剪辑或版本不同，峰值 {peak:.2f}）")
    return i / RATE - expected


def locate(mv: np.ndarray, song: np.ndarray) -> float:
    """整段粗定位 + 首中尾三窗独立复核，拒绝重复段误伤、中途剪辑、变速与弱相关录音。"""
    coarse = lag(mv, song, 0.0)
    size = min(5 * RATE, len(song) // 3)
    starts = []
    for offset in (0, (len(song) - size) // 2, len(song) - size):
        sample = song[offset:offset + size]
        delta = lag(mv, sample, coarse + offset / RATE, max_jump=1.0)
        start = coarse + delta
        pos = round(start * RATE) + offset
        ref = mv[pos:pos + size]
        # 同版转码通常 >0.9，带音效的 MV 实测约 0.55，现场不同录音不应靠弱峰通过。
        if np.dot(sample, ref) <= .45 * np.linalg.norm(sample) * np.linalg.norm(ref):
            raise ValueError(f"曲内 {offset / RATE:.1f}s 处音轨相关性不足，需确认是否同版")
        starts.append(start)
    if max(starts) - min(starts) > .020:
        raise ValueError(f"首中尾偏移不一致（{min(starts):.3f}/{max(starts):.3f}s，超过半个 24fps 帧）")
    start = round(sorted(starts)[1], 3)
    if start < 0 or round(start * RATE) + len(song) > len(mv) + RATE // 1000:
        raise ValueError("匹配区间超出 MV 音轨")
    return start


def load_mv(episode: Path, tag: str) -> tuple[Path, float, float, np.ndarray]:
    from . import render
    src, rec = render._source_record(episode, tag)
    length, _, gap = render._probe_source(src)
    if length > MAX_MV_S:
        raise ValueError(f"仅接受不超过 {MAX_MV_S}s 的单曲 MV（当前 {length:.1f}s）")
    return src, length, gap, audio(src, 0, length, render.resolve_audio_stream_spec(rec))


def resolve(episode: Path, visual: str, track: str, t0: float, dur: float) -> tuple[Path, float]:
    tag, _ = visual.rsplit(None, 1)
    src, length, gap, mv = load_mv(episode, tag)
    if dur > length:
        raise ValueError(f"MV 时长 {length:.1f}s 不足以覆盖前景 {dur:.1f}s")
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


def frames(path: Path, start: float, dur: float, fps: int = 5) -> np.ndarray:
    """按固定帧率抽中心裁剪灰度帧序列 (N, H*W)，避开顶栏、歌名浮标与底部字幕。"""
    if dur <= 0:
        raise ValueError(f"画面抽帧时长必须为正：{dur:.3f}s")
    vf = (f"fps={fps},scale=64:36:force_original_aspect_ratio=decrease,"
          "pad=64:36:(ow-iw)/2:(oh-ih)/2,format=gray")
    raw = _decode(path, start, ["-map", "0:v:0", "-t", f"{dur:.6f}", "-vf", vf, "-f", "rawvideo"])
    return np.frombuffer(raw, np.uint8).reshape(-1, 36, 64)[:, 6:-6, 8:-8].reshape(-1, 24 * 48)


def visual_match(mv_seq: np.ndarray, vid_seq: np.ndarray,
                 fps: float, pad_pre: float) -> tuple[float, float, float] | None:
    """比对成片帧序列与 MV 窗口帧序列，返回 (零偏移相关度, 最佳相关度, 最佳偏移秒)。"""
    n_mv, n_vid = len(mv_seq), len(vid_seq)
    if n_vid == 0 or n_mv < n_vid:
        raise ValueError("画面帧序列不足，无法比对")
    k0 = round(pad_pre * fps)
    if not (0 <= k0 <= n_mv - n_vid):
        raise ValueError("零偏移不在画面比对窗口内")
    if float(vid_seq.std()) < 3:  # 灰度 0–255：近纯色静态画面无法证明同步
        return None
    v = vid_seq.ravel().astype(float)
    v -= v.mean()
    vn = float(np.linalg.norm(v))
    rs: list[float] = []
    for k in range(n_mv - n_vid + 1):
        m = mv_seq[k:k + n_vid].ravel().astype(float)
        m -= m.mean()
        mn = float(np.linalg.norm(m))
        rs.append(float(np.dot(v, m) / (vn * mn)) if mn > 1e-6 else 0.0)
    kb = int(np.argmax(rs))
    return rs[k0], rs[kb], (kb - k0) / fps
