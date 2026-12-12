"""MV 音轨定位、窗口边界与画面序列比对纯函数测试。"""
from pathlib import Path

import numpy as np
import pytest

from pipeline import music_sync as sync


def test_定位不受增益前奏和背景声影响():
    rng = np.random.default_rng(12)
    song = rng.normal(size=sync.RATE * 12)
    offset = 13 * sync.RATE + 321
    mv = rng.normal(size=offset + len(song) + 200)
    mv[offset:offset + len(song)] += song * 1.2
    assert sync.locate(mv, song) == pytest.approx(offset / sync.RATE, abs=.001)
    assert sync.locate(song, song) == 0


def test_locate三道守卫各自拦截():
    rng = np.random.default_rng(21)
    song = rng.normal(size=12 * sync.RATE)

    # 1) 弱相关混合：相关度约 0.33（高于 lag 的 0.15 门槛，但低于 locate 的 0.45 门槛）
    mv_weak = rng.normal(size=14 * sync.RATE)
    mv_weak[sync.RATE:sync.RATE + len(song)] += 0.35 * song
    with pytest.raises(ValueError, match="音轨相关性不足"):
        sync.locate(mv_weak, song)

    # 2) 首中尾偏移不一致：在第 4s 插入 30ms 静音，整段 lag 命中后 8s，首窗相对中尾窗偏 30ms (>20ms)
    gap_30ms = np.zeros(round(0.030 * sync.RATE))
    mv_cut = np.concatenate([rng.normal(size=sync.RATE),
                             song[:4 * sync.RATE], gap_30ms, song[4 * sync.RATE:],
                             rng.normal(size=sync.RATE)])
    with pytest.raises(ValueError, match="首中尾偏移不一致"):
        sync.locate(mv_cut, song)

    # 3) 匹配区间越界：中尾窗相对首窗早 10ms（在 20ms 容忍内），中位数 start = -0.010s < 0
    shift_10ms = round(0.010 * sync.RATE)
    mv_oob = np.concatenate([song[:4 * sync.RATE - shift_10ms], song[4 * sync.RATE:],
                             rng.normal(size=sync.RATE)])
    with pytest.raises(ValueError, match="匹配区间超出 MV 音轨"):
        sync.locate(mv_oob, song)


@pytest.mark.parametrize('case', ['无声', '重复', '错版', '过短'])
def test_异常输入在lag即拦截(case):
    rng = np.random.default_rng(8)
    song = rng.normal(size=12 * sync.RATE)
    mv = {'无声': np.zeros_like(song), '重复': np.tile(song, 2),
          '错版': rng.normal(size=len(song) * 2),
          '过短': song[:-sync.RATE]}[case]
    with pytest.raises(ValueError, match="无唯一可信波形峰|不足 1 秒"):
        sync.locate(mv, song)


def test_质检能区分盖着旁白的跳拍与低置信度():
    rng = np.random.default_rng(5)
    src = rng.normal(size=10 * sync.RATE)
    voice = rng.normal(size=6 * sync.RATE)
    for jump in (-.455, 0, .505):
        i = round((2 + jump) * sync.RATE)
        mix = voice + .30 * src[i:i + len(voice)]
        assert sync.lag(src, mix, 2) == pytest.approx(jump, abs=.001)
    with pytest.raises(ValueError, match="无唯一可信波形峰"):
        sync.lag(src, voice, 2)


def test_lag搜索窗与对称抑制边界():
    rng = np.random.default_rng(3)
    motif = rng.normal(size=3 * sync.RATE)
    # 1) 全曲有两处等高匹配，无界搜索必拒，max_jump 锁定近邻后唯一命中
    src = np.concatenate([rng.normal(size=2 * sync.RATE), motif,
                          rng.normal(size=sync.RATE), motif,
                          rng.normal(size=2 * sync.RATE)])
    with pytest.raises(ValueError, match="无唯一可信波形峰"):
        sync.lag(src, motif[:2 * sync.RATE], 2)
    assert sync.lag(src, motif[:2 * sync.RATE], 2, max_jump=0.5) == pytest.approx(0.0, abs=.001)

    # 2) max_jump=0.0 只看精确期望点，不退化为全曲无界搜索
    shifted = np.concatenate([rng.normal(size=sync.RATE), motif, rng.normal(size=sync.RATE)])
    with pytest.raises(ValueError, match="无唯一可信波形峰"):
        sync.lag(shifted, motif[:2 * sync.RATE], 0.0, max_jump=0.0)
    assert sync.lag(shifted, motif[:2 * sync.RATE], 1.0, max_jump=0.0) == pytest.approx(0.0, abs=.001)

    # 3) 峰落在搜索窗左边界 (lo=0) 时，+30ms 处略低的次峰 (0.95×) 不得被右偏抑制窗抹掉
    d30 = round(0.030 * sync.RATE)
    sample = motif[:2 * sync.RATE]
    twin = np.zeros(len(sample) + d30 + sync.RATE)
    twin[:len(sample)] += sample
    twin[d30:d30 + len(sample)] += 0.95 * sample
    with pytest.raises(ValueError, match="无唯一可信波形峰"):
        sync.lag(twin, sample, 0.0, max_jump=0.5)

    # 4) 负搜索半径 / 负解码起点 / 非正时长均显式拒收
    with pytest.raises(ValueError, match="搜索半径"):
        sync.lag(src, sample, 2.0, max_jump=-0.1)
    with pytest.raises(ValueError, match="解码起点"):
        sync.audio(Path("x.wav"), -0.5, 2.0)
    with pytest.raises(ValueError, match="解码时长"):
        sync.audio(Path("x.wav"), 0.0, 0.0)


def test_visual_match区分同步偏移与纯色静帧():
    rng = np.random.default_rng(9)
    # 25 帧 (5s @ 5fps)，相邻帧平滑演化但有明显切镜变化
    mv_seq = rng.integers(20, 220, size=(25, 120), dtype=np.uint8)
    # 1) 零偏移且亮度缩放不变
    vid_ok = np.clip(mv_seq[5:15].astype(float) * 1.2 + 10, 0, 255).astype(np.uint8)
    r0, rb, dt = sync.visual_match(mv_seq, vid_ok, fps=5, pad_pre=1.0)
    assert r0 > 0.99 and rb > 0.99 and dt == pytest.approx(0.0)

    # 2) 成片画面比 MV 晚 0.6s (3 帧)：r0 低，dt = +0.6s 时 rb ≈ 1.0
    vid_drift = mv_seq[8:18]
    r0_d, rb_d, dt_d = sync.visual_match(mv_seq, vid_drift, fps=5, pad_pre=1.0)
    assert r0_d < 0.3 and rb_d > 0.99 and dt_d == pytest.approx(0.6)

    # 3) 近纯色画面不可判定返回 None
    assert sync.visual_match(mv_seq, np.full((10, 120), 42, dtype=np.uint8), fps=5, pad_pre=1.0) is None

    # 4) 帧数不足或零偏移越界报错
    with pytest.raises(ValueError, match="画面帧序列不足"):
        sync.visual_match(mv_seq[:5], vid_ok, fps=5, pad_pre=0.0)
    with pytest.raises(ValueError, match="零偏移"):
        sync.visual_match(mv_seq[:12], vid_ok, fps=5, pad_pre=1.0)


def test_align_plan只改同步块画面起点并转发失败(tmp_path: Path, monkeypatch):
    plan = {
        "tracks": [{"name": "曲甲", "path": "a.flac"}],
        "blocks": [
            {"label": "M1", "title": "曲甲", "start": 0.0, "dur": 20.0, "visual": "SP01 0:10"},
            {"label": "M2", "title": "曲甲", "start": 30.0, "dur": 20.0, "t0": 43.0,
             "visual": "SP02 0:44", "mv_sync": True},
        ],
    }
    monkeypatch.setattr(sync, "resolve", lambda ep, vis, tr, t0, dur: (tmp_path / "mv.mp4", 43.274))
    changes = sync.align_plan(tmp_path, plan)
    assert changes == ["M2 SP02 0:44 → 43.274s"]
    assert plan["blocks"][0]["visual"] == "SP01 0:10"
    assert plan["blocks"][1]["visual"] == "SP02 43.274"

    monkeypatch.setattr(sync, "resolve", lambda *a: (_ for _ in ()).throw(ValueError("版本不同")))
    with pytest.raises(SystemExit, match="FAIL M2 MV同步.*版本不同"):
        sync.align_plan(tmp_path, plan)
