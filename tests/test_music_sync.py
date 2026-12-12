"""只用生成的波形/像素测裁决，真实解码与混音走媒体验收。"""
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


@pytest.mark.parametrize('case', ['无声', '重复', '错版', '中途插帧', '过短'])
def test_不可判定不回退手填时间(case):
    rng = np.random.default_rng(8)
    song = rng.normal(size=12 * sync.RATE)
    mv = {'无声': np.zeros_like(song), '重复': np.tile(song, 2),
          '错版': rng.normal(size=len(song) * 2),
          '中途插帧': np.insert(song, 6 * sync.RATE, np.zeros(sync.RATE)),
          '过短': song[:-sync.RATE]}[case]
    with pytest.raises(ValueError):
        sync.locate(mv, song)


def test_质检能区分盖着旁白的跳拍与低置信度():
    rng = np.random.default_rng(5)
    src = rng.normal(size=10 * sync.RATE)
    voice = rng.normal(size=6 * sync.RATE)
    for jump in (-.455, 0, .505):
        i = round((2 + jump) * sync.RATE)
        mix = voice + .30 * src[i:i + len(voice)]
        assert sync.lag(src, mix, 2) == pytest.approx(jump, abs=.001)
    with pytest.raises(ValueError):
        sync.lag(src, voice, 2)


def test_窗口内等高峰拒绝():
    """副歌重复段落会让两个位置同样吻合；这时给一个数就是猜。"""
    rng = np.random.default_rng(3)
    motif = rng.normal(size=3 * sync.RATE)
    src = np.concatenate([rng.normal(size=2 * sync.RATE), motif,
                          rng.normal(size=sync.RATE), motif,
                          rng.normal(size=2 * sync.RATE)])
    with pytest.raises(ValueError):
        sync.lag(src, motif[:2 * sync.RATE], 2)


def test_画面比较忽略亮度且静态黑场不可判():
    x = np.arange(120).reshape(10, 12)
    assert sync.frame_score(x, 2 * x + 5) == pytest.approx(1)
    assert sync.frame_score(x, x[::-1]) < .1
    assert sync.frame_score(x, x * 0) is None
