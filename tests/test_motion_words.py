"""纯函数与真实 I/O 边界单测：M2a 动效关键词毫秒级时间轴（`MOTION.words`）。

覆盖：
- `pipeline.asr.extract_whisper_words`（标签剥离、越界幻觉过滤、段级回退与偏置注记）；
- `pipeline.motion_words.align_script_words`（标点/空白忽略、同音字/近音字、繁简、中文/阿拉伯数字与百分比、
  重复词、漏字插值、多字插词、拉丁专名音译窗、单调性与空输入）；
- WAV 指纹缓存命中与多维度失效（字节改动、mtime 改动、稿件改动、段号/schema 失配、损坏/空词表、缺 WAV）；
- `tools.motion_render.build_motion_payload` / `run_context` 集成与向后兼容；
- 浏览器端 `window.MOTION.{words,findWord,wordMs,wordSec}` 确定性行为（Node 实跑）。

绝不 mock ffmpeg 或 ASR 模型推理。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import wave
from pathlib import Path

from PIL import Image
import pytest

from pipeline import asr
from pipeline import motion_words as MW
from tools import motion_render as MR


def _write_pcm_wav(path: Path, *, duration_s: float = 1.0, sample_rate: int = 16000, fill: bytes = b"\x00\x00") -> Path:
    """写出真实 16-bit 单声道 PCM WAV 文件（无 ffmpeg 依赖）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, int(round(duration_s * sample_rate)))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(fill * n_frames)
    return path


# ---------------------------------------------------------------------------
# 1. 轻量化导入与 pipeline.asr.extract_whisper_words
# ---------------------------------------------------------------------------


def test_motion_words_and_asr_imports_have_no_heavy_deps():
    code = (
        "import sys; from pipeline import asr, motion_words; "
        "bad = [m for m in ('playwright', 'torch', 'numpy', 'mlx_whisper') if m in sys.modules]; "
        "assert not bad, f'违规导入: {bad}'"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_extract_whisper_words_normalizes_clamps_and_drops_hallucinations():
    raw = {
        "segments": [
            {
                "start": 0.0,
                "end": 2.4,
                "text": "你好世界",
                "words": [
                    {"word": "   ", "start": 0.0, "end": 0.05},
                    {"word": "<|zh|> 你好", "start": -0.02, "end": 0.6},
                    {"word": "世界", "start": 0.9, "end": 0.85},  # 倒挂应钳制到 end==start
                    {"word": "微超", "start": 2.35, "end": 2.65},  # 距 2.5s 不超过 +1.0s，钳制至 2.5
                    {"word": "坏数据", "start": float("nan"), "end": 1.0},
                ],
            },
            {
                "start": 2.6,
                "end": 18.0,
                "text": "尾部幻觉",
                "words": [
                    {"word": "尾部幻觉", "start": 2.6, "end": 18.0},  # > 2.5 + 1.0，必须丢弃
                ],
            },
            {
                "start": 9.0,
                "end": 10.0,
                "text": "整段越界",
            },
        ]
    }
    got = asr.extract_whisper_words(raw, max_duration=2.5)
    assert got == [
        {"word": "你好", "start": 0.0, "end": 0.6},
        {"word": "世界", "start": 0.9, "end": 0.9},
        {"word": "微超", "start": 2.35, "end": 2.5},
    ]

    # 缺失 words 明细时回退到整段，不静默丢失
    fallback_raw = {"segments": [{"start": 0.3, "end": 1.2, "text": " <|zh|>整段回退 "}]}
    assert asr.extract_whisper_words(fallback_raw, max_duration=3.0) == [
        {"word": "整段回退", "start": 0.3, "end": 1.2}
    ]
    # words 非空但全为控制标签/缺失时间戳（且非越界丢弃）时，仍应回退整段而非静默丢段
    tag_only_words = {
        "segments": [
            {
                "start": 0.1,
                "end": 1.0,
                "text": "你好",
                "words": [{"word": "<|zh|>", "start": 0.1, "end": 0.2}],
            },
            {
                "start": 1.2,
                "end": 2.0,
                "text": "世界",
                "words": [{"word": "世界", "start": None, "end": 2.0}],
            },
        ]
    }
    assert asr.extract_whisper_words(tag_only_words, max_duration=3.0) == [
        {"word": "你好", "start": 0.1, "end": 1.0},
        {"word": "世界", "start": 1.2, "end": 2.0},
    ]
    # words 全部因超过 max_duration + 1.0 被丢弃时，绝不可回退复活尾部幻觉段
    oob_only_words = {
        "segments": [
            {
                "start": 2.2,
                "end": 2.4,
                "text": "幻觉不应复活",
                "words": [{"word": "幻觉", "start": 2.2, "end": 15.0}],
            }
        ]
    }
    assert asr.extract_whisper_words(oob_only_words, max_duration=2.5) == []
    assert asr.extract_whisper_words({}, max_duration=3.0) == []
    assert "0.340s" in asr.WORD_TIMING_BIAS_NOTE


def test_transcribe_words_missing_file_and_invalid_max_duration_raise_honestly(tmp_path: Path):
    with pytest.raises(FileNotFoundError, match="找不到音频文件"):
        asr.transcribe_words(tmp_path / "does-not-exist.wav")

    wav = _write_pcm_wav(tmp_path / "ok.wav", duration_s=0.5)
    for bad in (-0.1, True, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="max_duration"):
            asr.transcribe_words(wav, max_duration=bad)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. 原文-ASR 确定性对齐（标点、同音、繁简、数字/百分比、重复词、缺口、混合语种）
# ---------------------------------------------------------------------------


def test_align_script_words_ignores_punctuation_and_preserves_exact_timings():
    script = "你好，世界！"
    asr_words = [
        {"word": "你好，", "start": 0.2, "end": 0.6},
        {"word": "！", "start": 0.6, "end": 0.65},
        {"word": "世界。", "start": 0.7, "end": 1.1},
    ]
    aligned, stats = MW.align_script_words_with_stats(script, asr_words, duration=1.5)
    assert [w["word"] for w in aligned] == ["你", "好", "世", "界"]
    assert aligned[0] == {"word": "你", "start": 0.2, "end": 0.4, "startMs": 200, "endMs": 400}
    assert aligned[1] == {"word": "好", "start": 0.4, "end": 0.6, "startMs": 400, "endMs": 600}
    assert aligned[2] == {"word": "世", "start": 0.7, "end": 0.9, "startMs": 700, "endMs": 900}
    assert aligned[3] == {"word": "界", "start": 0.9, "end": 1.1, "startMs": 900, "endMs": 1100}
    assert stats["matched_tokens"] == 4
    assert stats["coverage"] == 1.0


def test_align_script_words_handles_homophones_and_near_homophones():
    """Whisper 典型同音/近音错字（只→之、跨→夸、企谷町→奇古丁、生→声）应全部对齐到原文词元。"""
    script = "只剩下曲风跨度，比企谷小町的原生感。"
    asr_words = [
        {"word": "之剩下", "start": 0.1, "end": 0.7},
        {"word": "曲风", "start": 0.8, "end": 1.2},
        {"word": "夸度", "start": 1.2, "end": 1.6},
        {"word": "比奇古小丁", "start": 1.8, "end": 2.8},
        {"word": "的原声感", "start": 2.8, "end": 3.6},
    ]
    aligned, stats = MW.align_script_words_with_stats(script, asr_words, duration=4.0)
    assert "".join(w["word"] for w in aligned) == "只剩下曲风跨度比企谷小町的原生感"
    assert stats["coverage"] == 1.0

    hit_only = MW.find_word_timing(aligned, "只剩下", fuzzy=False)
    assert hit_only is not None and hit_only["startMs"] == 100 and hit_only["endMs"] == 700

    hit_span = MW.find_word_timing(aligned, "跨度", fuzzy=False)
    assert hit_span is not None and hit_span["startMs"] == 1200 and hit_span["endMs"] == 1600

    hit_name = MW.find_word_timing(aligned, "比企谷小町", fuzzy=False)
    assert hit_name is not None and hit_name["startMs"] == 1800 and hit_name["endMs"] == 2800

    hit_raw = MW.find_word_timing(aligned, "原生感", fuzzy=False)
    assert hit_raw is not None and hit_raw["startMs"] == 3000 and hit_raw["endMs"] == 3600

    # 同音字旁有冗余插入字时，拼音代价必须驱动「只↔之」(0.4s) 而非「只↔呃」(0.0s)
    aligned_disambig = MW.align_script_words(
        "只剩下",
        [
            {"word": "呃", "start": 0.0, "end": 0.2},
            {"word": "之", "start": 0.4, "end": 0.6},
            {"word": "剩下", "start": 0.6, "end": 1.0},
        ],
    )
    hit_disambig = MW.find_word_timing(aligned_disambig, "只剩下", fuzzy=False)
    assert hit_disambig is not None and hit_disambig["startMs"] == 400 and hit_disambig["endMs"] == 1000


def test_align_script_words_handles_traditional_and_number_forms_both_directions():
    # 方向 1：稿件中文数字 + 简体 vs ASR 阿拉伯数字 + 繁体
    script1 = "把百分之五十塞进四十八分钟里。"
    asr1 = [
        {"word": "把", "start": 0.0, "end": 0.2},
        {"word": "50%", "start": 0.2, "end": 1.2},
        {"word": "塞進", "start": 1.2, "end": 1.6},
        {"word": "48", "start": 1.8, "end": 2.4},
        {"word": "分鐘裡", "start": 2.4, "end": 3.0},
    ]
    aligned1, stats1 = MW.align_script_words_with_stats(script1, asr1)
    assert stats1["coverage"] == 1.0
    assert MW.word_start_ms(aligned1, "百分之五十", fuzzy=False) == 200
    hit48 = MW.find_word_timing(aligned1, "四十八分钟", fuzzy=False)
    assert hit48 is not None and hit48["startMs"] == 1800 and hit48["endMs"] == 2800

    # 方向 2：稿件阿拉伯数字/百分比 vs ASR 中文口播数字
    script2 = "2011年有50%观众。"
    asr2 = [
        {"word": "二零一一年", "start": 0.5, "end": 1.5},
        {"word": "有", "start": 1.5, "end": 1.7},
        {"word": "百分之五十", "start": 1.8, "end": 2.8},
        {"word": "观众", "start": 2.8, "end": 3.2},
    ]
    aligned2, stats2 = MW.align_script_words_with_stats(script2, asr2)
    assert [w["word"] for w in aligned2] == ["2011", "年", "有", "50%", "观", "众"]
    assert stats2["coverage"] == 1.0
    assert MW.find_word_timing(aligned2, "2011", fuzzy=False)["startMs"] == 500
    assert MW.find_word_timing(aligned2, "2011", fuzzy=False)["endMs"] == 1300
    assert MW.find_word_timing(aligned2, "50%", fuzzy=False)["startMs"] == 1800
    assert MW.find_word_timing(aligned2, "50%", fuzzy=False)["endMs"] == 2800

    # 回归：五位数末四位落入 1900–2099（如 12011）不得被误按年份逐位展开
    aligned3, stats3 = MW.align_script_words_with_stats(
        "共一万二千零一十一帧",
        [{"word": "共", "start": 0.0, "end": 0.2}, {"word": "12011", "start": 0.2, "end": 1.8}, {"word": "帧", "start": 1.8, "end": 2.0}],
    )
    assert stats3["coverage"] == 1.0
    hit_big = MW.find_word_timing(aligned3, "一万二千零一十一", fuzzy=False)
    assert hit_big is not None and (hit_big["startMs"], hit_big["endMs"]) == (200, 1800)


def test_align_script_words_repeated_words_and_gaps_and_fillers():
    # 重复词：两次「冲击」各自拿到真实区间
    script = "第一次冲击很轻，第二次冲击才引爆。"
    asr_words = [
        {"word": "第一次", "start": 0.0, "end": 0.6},
        {"word": "冲击", "start": 1.0, "end": 1.4},
        {"word": "很轻", "start": 1.4, "end": 1.8},
        {"word": "第二次", "start": 2.5, "end": 3.1},
        {"word": "冲击", "start": 3.5, "end": 3.9},
        {"word": "才引爆", "start": 3.9, "end": 4.5},
    ]
    aligned = MW.align_script_words(script, asr_words, duration=5.0)
    first = MW.find_word_timing(aligned, "冲击", occurrence=0, fuzzy=False)
    second = MW.find_word_timing(aligned, "冲击", occurrence=1, fuzzy=False)
    third = MW.find_word_timing(aligned, "冲击", occurrence=2, fuzzy=False)
    assert first is not None and (first["startMs"], first["endMs"]) == (1000, 1400)
    assert second is not None and (second["startMs"], second["endMs"]) == (3500, 3900)
    assert third is None

    # 1. 中段漏字插值 + 首尾漏字插值（纯漏听）
    aligned_drop = MW.align_script_words(
        "其实绝对核心啊",
        [
            {"word": "绝", "start": 0.6, "end": 0.8},
            {"word": "核", "start": 1.2, "end": 1.4},
            {"word": "心", "start": 1.4, "end": 1.6},
        ],
        duration=2.0,
    )
    by_word = {w["word"]: w for w in aligned_drop}
    assert by_word["其"]["startMs"] == 0 and by_word["实"]["endMs"] == 600
    assert by_word["绝"]["startMs"] == 600 and by_word["绝"]["endMs"] == 800
    # 「对」在「绝」(end=0.8) 与「核」(start=1.2) 间线性插值
    assert by_word["对"]["startMs"] == 800 and by_word["对"]["endMs"] == 1200
    assert by_word["核"]["startMs"] == 1200
    assert by_word["啊"]["startMs"] == 1600 and by_word["啊"]["endMs"] == 2000

    # 2. 中段多余语气词插入（跳过「呃」，前后实词时间戳不受污染）
    aligned_ins = MW.align_script_words(
        "绝对核心",
        [
            {"word": "绝", "start": 0.6, "end": 0.8},
            {"word": "呃", "start": 0.8, "end": 0.9},
            {"word": "对", "start": 0.9, "end": 1.1},
            {"word": "核心", "start": 1.2, "end": 1.6},
        ],
        duration=2.0,
    )
    by_ins = {w["word"]: w for w in aligned_ins}
    assert (by_ins["绝"]["startMs"], by_ins["绝"]["endMs"]) == (600, 800)
    assert (by_ins["对"]["startMs"], by_ins["对"]["endMs"]) == (900, 1100)
    assert (by_ins["核"]["startMs"], by_ins["心"]["endMs"]) == (1200, 1600)

    # 3. 单字错听替换（绝 [呃→对] 核 心）：继承错听字真实发声窗，不把后续静音算进去
    aligned_sub, stats_sub = MW.align_script_words_with_stats(
        "绝对核心",
        [
            {"word": "绝", "start": 0.6, "end": 0.8},
            {"word": "呃", "start": 0.8, "end": 0.9},
            {"word": "核", "start": 1.2, "end": 1.4},
            {"word": "心", "start": 1.4, "end": 1.6},
        ],
        duration=2.0,
    )
    by_sub = {w["word"]: w for w in aligned_sub}
    assert (by_sub["对"]["startMs"], by_sub["对"]["endMs"]) == (800, 900)
    assert stats_sub["matched_tokens"] == 3  # 绝/核/心 命中，「对↔呃」不虚报为语音匹配


def test_align_script_words_latin_transliteration_and_monotonic_edge_cases():
    # 拉丁专名被 Whisper 音译为汉字时仍应落进真实说话窗口，且 coverage 诚实反映非精确匹配
    script = "我的EGOIST专辑"
    asr_words = [
        {"word": "我的", "start": 0.0, "end": 0.4},
        {"word": "伊戈伊斯特", "start": 0.5, "end": 1.3},
        {"word": "专辑", "start": 1.4, "end": 1.8},
    ]
    aligned, stats = MW.align_script_words_with_stats(script, asr_words, duration=2.5)
    hit = MW.find_word_timing(aligned, "egoist", fuzzy=False)
    assert hit is not None
    assert 500 <= hit["startMs"] <= 600
    assert 1200 <= hit["endMs"] <= 1300
    assert stats["matched_tokens"] == 4  # 我、的、专、辑；EGOIST 为音译对齐，不虚报为同音命中
    assert stats["total_tokens"] == 5

    # 时间倒挂/越界输入经对齐后必须严格单调不减且在 [0, duration] 内
    messy = MW.align_script_words(
        "一二三",
        [
            {"word": "一", "start": 0.5, "end": 0.9},
            {"word": "二", "start": 0.3, "end": 1.0},
            {"word": "三", "start": 1.2, "end": 3.0},
        ],
        duration=1.5,
    )
    assert [w["start"] for w in messy] == sorted(w["start"] for w in messy)
    assert all(0.0 <= w["start"] <= w["end"] <= 1.5 for w in messy)

    # 空/纯标点输入必须诚实返回空列表，不伪造均匀时间戳
    assert MW.align_script_words("", [{"word": "你好", "start": 0.0, "end": 0.5}]) == []
    assert MW.align_script_words("，。！？  ", [{"word": "你好", "start": 0.0, "end": 0.5}]) == []
    assert MW.align_script_words("你好世界", []) == []
    assert MW.align_script_words("你好世界", [{"word": "，。", "start": 0.0, "end": 0.2}]) == []


# ---------------------------------------------------------------------------
# 3. 关键词查找契约（精确/跨标点/子词插值/同音回退/非法参数）
# ---------------------------------------------------------------------------


def test_find_word_timing_exact_subentry_interpolation_and_fuzzy_modes():
    multi_entry = [
        {"word": "四十八", "start": 1.0, "end": 1.6, "startMs": 1000, "endMs": 1600},
        {"word": "分钟", "start": 1.6, "end": 2.0, "startMs": 1600, "endMs": 2000},
    ]
    # 子串起于多字词中间：十八 → 1.0 + 0.6*(1/3)=1.2s .. 1.6s
    sub = MW.find_word_timing(multi_entry, "十八", fuzzy=False)
    assert sub is not None
    assert sub["startMs"] == 1200 and sub["endMs"] == 1600
    assert sub["matchMode"] == "exact"

    # 查询带标点与繁体也能命中
    cross = MW.find_word_timing(multi_entry, "四十八，分鐘！", fuzzy=False)
    assert cross is not None
    assert cross["startMs"] == 1000 and cross["endMs"] == 2000

    # 未对齐原始 ASR 同音错字：fuzzy=True 按文档顺序单趟计数，不与后续精确命中碰撞
    raw_asr = [
        {"word": "之剩下", "start": 0.5, "end": 1.1},
        {"word": "回忆", "start": 1.2, "end": 1.6},
        {"word": "只剩下", "start": 2.0, "end": 2.6},
    ]
    # fuzzy=False 只认精确命中
    ex0 = MW.find_word_timing(raw_asr, "只剩下", occurrence=0, fuzzy=False)
    assert ex0 is not None and ex0["startMs"] == 2000 and ex0["matchMode"] == "exact"
    assert MW.find_word_timing(raw_asr, "只剩下", occurrence=1, fuzzy=False) is None

    # fuzzy=True 同音在前、精确在后：occurrence=0 -> 500ms (pinyin)，occurrence=1 -> 2000ms (exact)，永不碰撞
    f0 = MW.find_word_timing(raw_asr, "只剩下", occurrence=0, fuzzy=True)
    f1 = MW.find_word_timing(raw_asr, "只剩下", occurrence=1, fuzzy=True)
    assert f0 is not None and f0["startMs"] == 500 and f0["matchMode"] == "pinyin"
    assert f1 is not None and f1["startMs"] == 2000 and f1["matchMode"] == "exact"
    assert MW.find_word_timing(raw_asr, "只剩下", occurrence=2, fuzzy=True) is None

    # 反向（精确在前、同音在后）：同样保持文档顺序不碰撞
    raw_rev = [
        {"word": "只剩下", "start": 0.5, "end": 1.1},
        {"word": "回忆", "start": 1.2, "end": 1.6},
        {"word": "之剩下", "start": 2.0, "end": 2.6},
    ]
    r0 = MW.find_word_timing(raw_rev, "只剩下", occurrence=0, fuzzy=True)
    r1 = MW.find_word_timing(raw_rev, "只剩下", occurrence=1, fuzzy=True)
    assert r0 is not None and r0["startMs"] == 500 and r0["matchMode"] == "exact"
    assert r1 is not None and r1["startMs"] == 2000 and r1["matchMode"] == "pinyin"
    assert MW.find_word_timing(raw_asr, "不存在", fuzzy=True) is None

    # 畸形词条（None / bool / 字符串 / 负时间戳）在查找时必须被跳过，不强转为 0/1
    malformed = [
        {"word": "坏空", "start": None, "end": 0.5},
        {"word": "坏布尔", "start": False, "end": True},
        {"word": "坏负", "start": -0.2, "end": 0.4},
        {"word": "正常", "start": 1.5, "end": 1.9},
    ]
    assert MW.find_word_timing(malformed, "坏空") is None
    assert MW.find_word_timing(malformed, "坏布尔") is None
    assert MW.find_word_timing(malformed, "坏负") is None
    ok_hit = MW.find_word_timing(malformed, "正常")
    assert ok_hit is not None and ok_hit["startMs"] == 1500

    # 回归：非法时间戳词条绝不可把前后合法词拼接成假跨缺口命中（精确与拼音模式均禁止跨缺口）
    gapped = [
        {"word": "关", "start": 0.1, "end": 0.2},
        {"word": "坏", "start": None, "end": 0.3},
        {"word": "键", "start": 0.4, "end": 0.5},
    ]
    assert MW.find_word_timing(gapped, "关键", fuzzy=False) is None
    assert MW.find_word_timing(gapped, "关键", fuzzy=True) is None
    hit_l = MW.find_word_timing(gapped, "关", fuzzy=False)
    hit_r = MW.find_word_timing(gapped, "键", fuzzy=False)
    assert hit_l is not None and (hit_l["startMs"], hit_l["endMs"], hit_l["word"]) == (100, 200, "关")
    assert hit_r is not None and (hit_r["startMs"], hit_r["endMs"], hit_r["word"]) == (400, 500, "键")

    # 非 dict / 负时间 / NaN 中间坏词条同样阻断跨缺口；合法纯标点词条可跨过且不泄漏到 hit["word"]
    for bad_mid in ("not-a-dict", {"word": "坏", "start": -0.1, "end": 0.3}, {"word": "坏", "start": float("nan"), "end": 0.3}):
        seq = [{"word": "关", "start": 0.1, "end": 0.2}, bad_mid, {"word": "键", "start": 0.4, "end": 0.5}]
        assert MW.find_word_timing(seq, "关键", fuzzy=False) is None  # type: ignore[arg-type]
        assert MW.find_word_timing(seq, "关键", fuzzy=True) is None  # type: ignore[arg-type]
    punct_mid = [
        {"word": "关", "start": 0.1, "end": 0.2},
        {"word": "，", "start": 0.2, "end": 0.25},
        {"word": "键", "start": 0.4, "end": 0.5},
    ]
    hit_p = MW.find_word_timing(punct_mid, "关键", fuzzy=False)
    assert hit_p is not None and (hit_p["startMs"], hit_p["endMs"], hit_p["word"]) == (100, 500, "关键")

    # 非法 occurrence 与 fallback 语义
    assert MW.find_word_timing(multi_entry, "四十八", occurrence=-1) is None
    assert MW.find_word_timing(multi_entry, "四十八", occurrence=True) is None  # type: ignore[arg-type]
    assert MW.word_start_ms(multi_entry, "缺失", fallback=2500) == 2500
    assert MW.word_start_sec(multi_entry, "缺失", fallback=2.5) == 2.5


# ---------------------------------------------------------------------------
# 4. WAV 指纹缓存命中与全维度失效（真实 WAV + JSON 落盘）
# ---------------------------------------------------------------------------


def test_wav_fingerprint_cache_hit_and_all_invalidation_reasons(tmp_path: Path):
    ep = tmp_path / "ep1"
    wav = _write_pcm_wav(ep / "03-audio" / "seg-07.wav", duration_s=1.0, fill=b"\x01\x00")
    cache = MW.words_cache_path(ep, 7)
    assert cache == ep / "motion" / "_scratch" / "words-seg7.json"

    sample_words = [
        {"word": "四", "start": 0.2, "end": 0.35},
        {"word": "十", "start": 0.35, "end": 0.5},
        {"word": "八", "start": 0.5, "end": 0.65},
    ]
    MW.save_word_timings_cache(
        cache,
        seg=7,
        wav_path=wav,
        script_text="四十八",
        words=sample_words,
        duration=1.0,
        timing_bias_note=asr.WORD_TIMING_BIAS_NOTE,
    )

    # 1. 正常命中
    loaded, reason = MW.load_cached_word_timings(cache, wav_path=wav, seg=7, script_text="四十八")
    assert reason == "hit"
    assert loaded is not None and len(loaded) == 3
    assert loaded[0]["startMs"] == 200

    # 2. 稿件原文变化 → script_changed；稿件缺失或空白 → script_missing（绝不静默复用旧缓存）
    loaded, reason = MW.load_cached_word_timings(cache, wav_path=wav, seg=7, script_text="四十九")
    assert loaded is None and reason == "script_changed"
    for empty_script in (None, "", "   \n\t "):
        loaded, reason = MW.load_cached_word_timings(cache, wav_path=wav, seg=7, script_text=empty_script)
        assert loaded is None and reason == "script_missing"

    # 3. 段号不匹配 → seg_mismatch
    loaded, reason = MW.load_cached_word_timings(cache, wav_path=wav, seg=8, script_text="四十八")
    assert loaded is None and reason == "seg_mismatch"

    # 4. WAV 内容变化（保持完全相同字节长度与强制恢复原 mtime_ns，专测 sha256 守卫）
    orig_st = wav.stat()
    _write_pcm_wav(wav, duration_s=1.0, fill=b"\x02\x00")
    os.utime(wav, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    assert wav.stat().st_size == orig_st.st_size
    assert wav.stat().st_mtime_ns == orig_st.st_mtime_ns
    loaded, reason = MW.load_cached_word_timings(cache, wav_path=wav, seg=7, script_text="四十八")
    assert loaded is None and reason == "wav_changed"

    # 5. 重存后再仅改 mtime_ns → wav_changed
    MW.save_word_timings_cache(cache, seg=7, wav_path=wav, script_text="四十八", words=sample_words)
    st2 = wav.stat()
    os.utime(wav, ns=(st2.st_atime_ns, st2.st_mtime_ns + 5_000_000))
    loaded, reason = MW.load_cached_word_timings(cache, wav_path=wav, seg=7, script_text="四十八")
    assert loaded is None and reason == "wav_changed"

    # 6. schema 版本失配 / JSON 布尔冒充整型 / 损坏 JSON / 空 words 均拒收
    MW.save_word_timings_cache(cache, seg=7, wav_path=wav, script_text="四十八", words=sample_words)
    raw_json = json.loads(cache.read_text(encoding="utf-8"))
    raw_json["schema_version"] = 999
    cache.write_text(json.dumps(raw_json), encoding="utf-8")
    assert MW.load_cached_word_timings(cache, wav_path=wav, seg=7) == (None, "schema_mismatch")

    # JSON true == 1 不得绕过 schema_version=1 或 seg=1/0 校验
    raw_json["schema_version"] = True
    cache.write_text(json.dumps(raw_json), encoding="utf-8")
    assert MW.load_cached_word_timings(cache, wav_path=wav, seg=7) == (None, "schema_mismatch")

    raw_json["schema_version"] = MW.CACHE_SCHEMA_VERSION
    raw_json["seg"] = True
    cache.write_text(json.dumps(raw_json), encoding="utf-8")
    assert MW.load_cached_word_timings(cache, wav_path=wav, seg=1) == (None, "seg_mismatch")

    raw_json["seg"] = False
    cache.write_text(json.dumps(raw_json), encoding="utf-8")
    assert MW.load_cached_word_timings(cache, wav_path=wav, seg=0) == (None, "seg_mismatch")

    assert MW.fingerprint_matches({"sha256": "abc", "size": True, "mtime_ns": 1}, {"sha256": "abc", "size": 1, "mtime_ns": 1}) is False
    assert MW.fingerprint_matches({"sha256": "abc", "size": 1, "mtime_ns": False}, {"sha256": "abc", "size": 1, "mtime_ns": 0}) is False

    raw_json["seg"] = 7
    raw_json["script_sha256"] = 123
    cache.write_text(json.dumps(raw_json), encoding="utf-8")
    assert MW.load_cached_word_timings(cache, wav_path=wav, seg=7, script_text="四十八") == (None, "script_changed")

    raw_json["script_sha256"] = MW.script_fingerprint("四十八")
    raw_json["words"] = []
    cache.write_text(json.dumps(raw_json), encoding="utf-8")
    assert MW.load_cached_word_timings(cache, wav_path=wav, seg=7, script_text="四十八") == (None, "invalid_words")

    cache.write_text("{broken json", encoding="utf-8")
    assert MW.load_cached_word_timings(cache, wav_path=wav, seg=7) == (None, "corrupt")

    # 7. WAV 缺失 → wav_missing
    assert MW.load_cached_word_timings(cache, wav_path=ep / "03-audio" / "missing.wav", seg=7) == (
        None,
        "wav_missing",
    )


def test_resolve_episode_word_timings_modes_without_invoking_asr(tmp_path: Path):
    ep = tmp_path / "ep_res"
    ep.mkdir()
    (ep / "02-script.md").write_text("## 段落 6\n配音：关键词测试。\n", encoding="utf-8")
    wav = _write_pcm_wav(ep / "03-audio" / "seg-06.wav", duration_s=1.0, fill=b"\x03\x00")

    # 1. 无缓存且 compute=False → 静默禁用，返回 []
    res_off = MW.resolve_episode_word_timings(ep, 6, compute=False)
    assert res_off["status"] == "disabled"
    assert res_off["words"] == []
    assert res_off["warning"] is None

    # 2. 落盘有效缓存后，compute=False 自动加载；compute=True 直接命中缓存（不触 ASR）
    cache = MW.words_cache_path(ep, 6)
    cached_words = [{"word": "关", "start": 0.1, "end": 0.3}, {"word": "键", "start": 0.3, "end": 0.5}]
    MW.save_word_timings_cache(cache, seg=6, wav_path=wav, script_text="关键词测试。", words=cached_words)

    res_hit = MW.resolve_episode_word_timings(ep, 6, compute=False)
    assert res_hit["status"] == "cache_hit"
    assert res_hit["cache_path"] == str(cache)
    assert [w["word"] for w in res_hit["words"]] == ["关", "键"]
    assert res_hit["warning"] is None

    res_hit_compute = MW.resolve_episode_word_timings(ep, 6, compute=True)
    assert res_hit_compute["status"] == "cache_hit"
    assert [w["word"] for w in res_hit_compute["words"]] == ["关", "键"]

    # 2b. 删除稿件或清空本段配音后，绝不静默复用已含 script_sha256 的缓存（必须报告 stale:script_missing）
    (ep / "02-script.md").unlink()
    res_no_script = MW.resolve_episode_word_timings(ep, 6, compute=False)
    assert res_no_script["status"] == "stale:script_missing"
    assert res_no_script["words"] == []
    assert res_no_script["cache_path"] is None
    assert res_no_script["warning"] and "script_missing" in res_no_script["warning"]

    (ep / "02-script.md").write_text("## 段落 6\n配音：   \n", encoding="utf-8")
    res_blank_script = MW.resolve_episode_word_timings(ep, 6, compute=False)
    assert res_blank_script["status"] == "stale:script_missing"
    assert res_blank_script["words"] == []

    # 恢复原稿后重新命中缓存
    (ep / "02-script.md").write_text("## 段落 6\n配音：关键词测试。\n", encoding="utf-8")
    assert MW.resolve_episode_word_timings(ep, 6, compute=False)["status"] == "cache_hit"

    # 3. 音频改动后 compute=False 绝不复用脏缓存，必须返回空列表并给出清晰告警
    _write_pcm_wav(wav, duration_s=1.2, fill=b"\x04\x00")
    res_stale = MW.resolve_episode_word_timings(ep, 6, compute=False)
    assert res_stale["status"] == "stale:wav_changed"
    assert res_stale["words"] == []
    assert res_stale["cache_path"] is None
    assert res_stale["warning"] and "wav_changed" in res_stale["warning"]

    # 4. compute=True 但缺音频文件时诚实抛 FileNotFoundError
    with pytest.raises(FileNotFoundError, match="--word-timings 找不到段落 99"):
        MW.resolve_episode_word_timings(ep, 99, compute=True)


def test_save_and_resolve_word_timings_reject_mid_run_wav_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """回归（TOCTOU 防护）：转录/对齐期间若 WAV 被替换或删除，必须拒绝落盘并报错，绝不用新指纹签旧词轴。"""
    ep = tmp_path / "ep_toctou"
    ep.mkdir()
    (ep / "02-script.md").write_text("## 段落 3\n配音：核心词。\n", encoding="utf-8")
    wav = _write_pcm_wav(ep / "03-audio" / "seg-03.wav", duration_s=1.0, fill=b"\x11\x00")
    cache = MW.words_cache_path(ep, 3)
    sample_words = [{"word": "核", "start": 0.1, "end": 0.2}, {"word": "心", "start": 0.2, "end": 0.35}, {"word": "词", "start": 0.35, "end": 0.5}]

    # 1. save_word_timings_cache 显式校验预采 wav_fp：WAV 未变时落盘并写入 pre_fp
    pre_fp = MW.wav_fingerprint(wav)
    MW.save_word_timings_cache(cache, seg=3, wav_path=wav, script_text="核心词。", words=sample_words, wav_fp=pre_fp)
    saved_payload = json.loads(cache.read_text(encoding="utf-8"))
    assert saved_payload["wav_fingerprint"] == pre_fp

    # 2. WAV 在 pre_fp 采集后被改动：拒绝覆写缓存并诚实抛 RuntimeError
    _write_pcm_wav(wav, duration_s=1.0, fill=b"\x22\x00")
    with pytest.raises(RuntimeError, match="在对齐期间发生变化"):
        MW.save_word_timings_cache(
            cache,
            seg=3,
            wav_path=wav,
            script_text="核心词。",
            words=[{"word": "新", "start": 0.0, "end": 0.2}],
            wav_fp=pre_fp,
        )
    # 既有缓存文件未被新内容覆写污染
    assert json.loads(cache.read_text(encoding="utf-8"))["wav_fingerprint"] == pre_fp

    # 3. WAV 被删除时同样拒绝落盘
    cache.unlink()
    fp_before_del = MW.wav_fingerprint(wav)
    wav.unlink()
    with pytest.raises(RuntimeError, match="在对齐期间发生变化"):
        MW.save_word_timings_cache(cache, seg=3, wav_path=wav, script_text="核心词。", words=sample_words, wav_fp=fp_before_del)
    assert not cache.exists()

    # 4. resolve_episode_word_timings(compute=True) 必须在转录前采集 pre_fp，捕获中途 WAV 变更且不写缓存
    _write_pcm_wav(wav, duration_s=1.0, fill=b"\x33\x00")

    def _mutating_transcribe(audio_path: Path, **_kw):
        _write_pcm_wav(audio_path, duration_s=1.2, fill=b"\x44\x00")
        return [{"word": "核心词", "start": 0.1, "end": 0.5}]

    monkeypatch.setattr(asr, "transcribe_words", _mutating_transcribe)
    with pytest.raises(RuntimeError, match="在对齐期间发生变化"):
        MW.resolve_episode_word_timings(ep, 3, compute=True)
    assert not cache.exists()

    # 5. 转录期间 WAV 保持稳定时正常落盘，后续 compute=False 直接命中
    stable_fp = MW.wav_fingerprint(wav)
    monkeypatch.setattr(asr, "transcribe_words", lambda *_a, **_kw: [{"word": "核心词", "start": 0.1, "end": 0.5}])
    computed = MW.resolve_episode_word_timings(ep, 3, compute=True)
    assert computed["status"] == "computed"
    assert json.loads(cache.read_text(encoding="utf-8"))["wav_fingerprint"] == stable_fp
    assert MW.resolve_episode_word_timings(ep, 3, compute=False)["status"] == "cache_hit"


# ---------------------------------------------------------------------------
# 5. tools/motion_render.py 载荷注入、run_context 与 CLI 守卫集成
# ---------------------------------------------------------------------------


def test_build_motion_payload_words_injection_and_backwards_compat():
    # 默认缺省：向后兼容，words 为空数组
    default_payload = MR.build_motion_payload(
        duration=6.0,
        sentences=[{"text": "第一句", "start": 0.0, "duration": 3.0}],
        has_chapters=False,
        params={},
    )
    assert default_payload["words"] == []
    assert default_payload["sentences"] == [{"text": "第一句", "start": 0.0, "duration": 3.0}]

    # 传入最小 {word, start, end} 自动补全 startMs / endMs
    with_words = MR.build_motion_payload(
        duration=6.0,
        sentences=[{"text": "高光时刻", "start": 0.0, "duration": 3.0}],
        words=[{"word": "高", "start": 1.25, "end": 1.5}, {"word": "光", "start": 1.5, "end": 1.8}],
        has_chapters=True,
        params={"mode": "a"},
    )
    assert with_words["words"] == [
        {"word": "高", "start": 1.25, "end": 1.5, "startMs": 1250, "endMs": 1500},
        {"word": "光", "start": 1.5, "end": 1.8, "startMs": 1500, "endMs": 1800},
    ]

    # 非法词条直接拒绝，不静默污染 window.MOTION
    for bad in (
        [{"word": "", "start": 0.0, "end": 0.2}],
        [{"word": "错", "start": -0.1, "end": 0.2}],
        [{"word": "错", "start": 0.8, "end": 0.4}],
    ):
        with pytest.raises(ValueError):
            MR.build_motion_payload(duration=1.0, sentences=[], words=bad, has_chapters=False, params={})


def test_run_context_auto_loads_valid_words_cache_and_rejects_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ep = tmp_path / "ep_ctx"
    ep.mkdir()
    (ep / "02-script.md").write_text("## 段落 6\n配音：关键落点。\n", encoding="utf-8")
    wav = _write_pcm_wav(ep / "03-audio" / "seg-06.wav", duration_s=2.0, fill=b"\x05\x00")
    (ep / "03-audio" / "manifest.json").write_text(
        json.dumps({"segments": [{"index": 6, "file": "seg-06.wav", "duration": 2.0, "sentences": [{"text": "关键落点。", "start": 0.0, "duration": 2.0}]}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(MR, "FONT_FILE", tmp_path / "missing-font.otf")
    monkeypatch.setattr(MR, "_extract_video_frame", lambda *_a, **_kw: Image.new("RGB", (64, 36), (30, 30, 30)))

    out_dir = ep / "motion" / "_scratch"

    # 1. 无缓存时 words 为 []
    assert MR.run_context(ep, 6, out_dir) == 0
    meta0 = json.loads((out_dir / "context-seg6.json").read_text(encoding="utf-8"))
    assert meta0["words"] == []
    assert meta0["words_cache"] is None

    # 2. 有有效缓存时自动载入
    cache = MW.words_cache_path(ep, 6)
    MW.save_word_timings_cache(
        cache,
        seg=6,
        wav_path=wav,
        script_text="关键落点。",
        words=[
            {"word": "关", "start": 0.2, "end": 0.4},
            {"word": "键", "start": 0.4, "end": 0.6},
            {"word": "落", "start": 0.8, "end": 1.1},
            {"word": "点", "start": 1.1, "end": 1.4},
        ],
        duration=2.0,
    )
    assert MR.run_context(ep, 6, out_dir) == 0
    meta1 = json.loads((out_dir / "context-seg6.json").read_text(encoding="utf-8"))
    assert [w["word"] for w in meta1["words"]] == ["关", "键", "落", "点"]
    assert meta1["words_cache"] == str(cache)

    # 3. 音频改动后，自动忽略脏缓存，不输出过时时间轴
    _write_pcm_wav(wav, duration_s=2.1, fill=b"\x06\x00")
    assert MR.run_context(ep, 6, out_dir) == 0
    meta2 = json.loads((out_dir / "context-seg6.json").read_text(encoding="utf-8"))
    assert meta2["words"] == []
    assert meta2["words_cache"] is None

    # 4. 显式 --word-timings 但缺段音频时诚实报错退出
    with pytest.raises(SystemExit, match="FAIL --word-timings"):
        MR.run_context(ep, 99, out_dir, word_timings=True)


def test_motion_render_cli_word_timings_wiring_and_guards(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    scene = tmp_path / "dummy.html"
    scene.write_text("<html><script>function renderFrame(t){}</script></html>", encoding="utf-8")

    # 1. --duration 模式下 --word-timings 必须显式报错
    r_dur = subprocess.run(
        [
            sys.executable,
            "tools/motion_render.py",
            str(scene),
            "--duration",
            "3.0",
            "--word-timings",
            "--stills",
            "0.5",
            "--stills-dir",
            str(tmp_path),
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert r_dur.returncode != 0
    assert "--word-timings 必须配 --episode 和 --seg" in (r_dur.stdout + r_dur.stderr)

    # 2. 独立 --splice 模式下 --word-timings 必须显式报错，不静默忽略
    r_sp = subprocess.run(
        [
            sys.executable,
            "tools/motion_render.py",
            "--episode",
            str(tmp_path),
            "--seg",
            "1",
            "--motion",
            str(tmp_path / "a-motion.mp4"),
            "--splice",
            str(tmp_path / "s.mp4"),
            "--word-timings",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert r_sp.returncode != 0
    assert "--word-timings 仅适用于 --context 或场景渲染" in (r_sp.stdout + r_sp.stderr)

    # 3. CLI --context 端到端走通：命中有效缓存自动写入 context-segN.json，无 wav 且传 --word-timings 诚实失败
    ep = tmp_path / "ep_cli"
    ep.mkdir()
    (ep / "02-script.md").write_text("## 段落 4\n配音：测试词轴。\n", encoding="utf-8")
    wav = _write_pcm_wav(ep / "03-audio" / "seg-04.wav", duration_s=1.5, fill=b"\x07\x00")
    (ep / "03-audio" / "manifest.json").write_text(
        json.dumps({"segments": [{"index": 4, "file": "seg-04.wav", "duration": 1.5, "sentences": [{"text": "测试词轴。", "start": 0.0, "duration": 1.5}]}]}),
        encoding="utf-8",
    )
    cache = MW.words_cache_path(ep, 4)
    MW.save_word_timings_cache(
        cache,
        seg=4,
        wav_path=wav,
        script_text="测试词轴。",
        words=[{"word": "测", "start": 0.1, "end": 0.3}, {"word": "试", "start": 0.3, "end": 0.5}],
        duration=1.5,
    )
    out_dir = ep / "motion" / "_scratch"
    r_ctx = subprocess.run(
        [
            sys.executable,
            "tools/motion_render.py",
            "--episode",
            str(ep),
            "--seg",
            "4",
            "--context",
            str(out_dir),
            "--word-timings",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert r_ctx.returncode == 0, r_ctx.stdout + r_ctx.stderr
    ctx_json = json.loads((out_dir / "context-seg4.json").read_text(encoding="utf-8"))
    assert [w["word"] for w in ctx_json["words"]] == ["测", "试"]
    assert ctx_json["words_cache"] == str(cache)

    r_miss = subprocess.run(
        [
            sys.executable,
            "tools/motion_render.py",
            "--episode",
            str(ep),
            "--seg",
            "88",
            "--context",
            str(out_dir),
            "--word-timings",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert r_miss.returncode != 0
    assert "--word-timings 找不到段落 88" in (r_miss.stdout + r_miss.stderr)

    # 4. CLI 场景模式（main() -> prepare_scene_motion）真实接线验证：
    #    seg 99 在 manifest.json 中有记录但缺 WAV，传 --word-timings 必须在进入 Playwright 前诚实报错
    mf_with_99 = {
        "segments": [
            {"index": 4, "file": "seg-04.wav", "duration": 1.5, "sentences": [{"text": "测试词轴。", "start": 0.0, "duration": 1.5}]},
            {"index": 99, "file": "seg-99.wav", "duration": 2.0, "sentences": [{"text": "缺音频段。", "start": 0.0, "duration": 2.0}]},
        ]
    }
    (ep / "03-audio" / "manifest.json").write_text(json.dumps(mf_with_99), encoding="utf-8")
    r_scene_miss = subprocess.run(
        [
            sys.executable,
            "tools/motion_render.py",
            str(scene),
            "--episode",
            str(ep),
            "--seg",
            "99",
            "--word-timings",
            "--stills",
            "0.5",
            "--stills-dir",
            str(out_dir),
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert r_scene_miss.returncode != 0
    assert "--word-timings 找不到段落 99" in (r_scene_miss.stdout + r_scene_miss.stderr)


def test_prepare_scene_motion_wires_words_cache_stale_warning_and_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """直接测 main() 场景模式所调的 prepare_scene_motion：缓存命中注入 words、脏缓存告警回落 []、缺音频硬失败。"""
    ep = tmp_path / "ep_scene"
    ep.mkdir()
    (ep / "02-script.md").write_text("## 段落 5\n配音：落点关键词。\n", encoding="utf-8")
    wav = _write_pcm_wav(ep / "03-audio" / "seg-05.wav", duration_s=2.0, fill=b"\x09\x00")
    (ep / "03-audio" / "manifest.json").write_text(
        json.dumps(
            {
                "segments": [
                    {"index": 5, "file": "seg-05.wav", "duration": 2.0, "sentences": [{"text": "落点关键词。", "start": 0.0, "duration": 2.0}]},
                    {"index": 6, "file": "seg-06.wav", "duration": 2.0, "sentences": [{"text": "无音频。", "start": 0.0, "duration": 2.0}]},
                ]
            }
        ),
        encoding="utf-8",
    )

    # 1. 无缓存时 words == []
    m0, dur0, _ = MR.prepare_scene_motion(episode=ep, seg=5, duration=None)
    assert dur0 == 2.0 and m0["words"] == []

    # 2. 有有效缓存时，word_timings=False 自动注入 words，word_timings=True 直接命中缓存
    cache = MW.words_cache_path(ep, 5)
    MW.save_word_timings_cache(
        cache,
        seg=5,
        wav_path=wav,
        script_text="落点关键词。",
        words=[{"word": "落", "start": 0.2, "end": 0.4}, {"word": "点", "start": 0.4, "end": 0.6}],
        duration=2.0,
    )
    m_hit, _, _ = MR.prepare_scene_motion(episode=ep, seg=5, duration=None, word_timings=False)
    assert [w["word"] for w in m_hit["words"]] == ["落", "点"]
    assert m_hit["words"][0]["startMs"] == 200

    m_hit2, _, _ = MR.prepare_scene_motion(episode=ep, seg=5, duration=None, word_timings=True)
    assert [w["word"] for w in m_hit2["words"]] == ["落", "点"]

    # 3. 改音频使缓存失效后，word_timings=False 告警并回落 []（绝不喂脏词轴）
    _write_pcm_wav(wav, duration_s=2.1, fill=b"\x0a\x00")
    capsys.readouterr()
    m_stale, _, _ = MR.prepare_scene_motion(episode=ep, seg=5, duration=None, word_timings=False)
    assert m_stale["words"] == []
    assert "wav_changed" in capsys.readouterr().out

    # 4. 缺音频且 word_timings=True 时诚实退出；--duration 模式默认 words=[]
    with pytest.raises(SystemExit, match="FAIL --word-timings 找不到段落 6"):
        MR.prepare_scene_motion(episode=ep, seg=6, duration=None, word_timings=True)

    m_dur, _, _ = MR.prepare_scene_motion(episode=None, seg=None, duration=3.0, word_timings=False)
    assert m_dur["words"] == []
    with pytest.raises(SystemExit, match="--word-timings 必须配 --episode 和 --seg"):
        MR.prepare_scene_motion(episode=None, seg=None, duration=3.0, word_timings=True)


# ---------------------------------------------------------------------------
# 6. 浏览器端 JS 查词助手确定性与 Python 同口径校验
# ---------------------------------------------------------------------------


def test_motion_words_js_helper_deterministic_and_matches_python_contract():
    banned = re.compile(r"\b(Math\.random|Date\.now|new\s+Date|performance\.now|requestAnimationFrame)\b")
    code_only = "\n".join(re.sub(r"//.*", "", ln) for ln in MW.MOTION_WORDS_HELPER_JS.splitlines())
    m = banned.search(code_only)
    assert m is None, f"MOTION_WORDS_HELPER_JS 含禁用非确定性调用: {m.group(0)}"

    node = shutil.which("node")
    if not node:
        pytest.skip("当前环境未安装 node，跳过 JS 行为单测")

    aligned = MW.align_script_words(
        "第一次冲击在Track 12的50%处，第二次冲击才彻底引爆。",
        [
            {"word": "第一次", "start": 0.0, "end": 0.6},
            {"word": "冲击", "start": 0.8, "end": 1.2},
            {"word": "在", "start": 1.2, "end": 1.35},
            {"word": "Track", "start": 1.4, "end": 1.8},
            {"word": "12", "start": 1.8, "end": 2.1},
            {"word": "的", "start": 2.1, "end": 2.25},
            {"word": "百分之五十", "start": 2.3, "end": 3.0},
            {"word": "处", "start": 3.0, "end": 3.2},
            {"word": "第二次", "start": 3.6, "end": 4.2},
            {"word": "冲击", "start": 4.4, "end": 4.8},
            {"word": "才彻底引爆", "start": 4.8, "end": 5.8},
        ],
        duration=6.0,
    )
    payload = MR.build_motion_payload(
        duration=6.0,
        sentences=[{"text": "整句", "start": 0.0, "duration": 6.0}],
        words=aligned,
        has_chapters=False,
        params={},
    )
    empty_payload = MR.build_motion_payload(duration=3.0, sentences=[], has_chapters=False, params={})

    # Python 基准预期（验证 JS 与 Python 毫秒/秒完全一致）
    py_hit0 = MW.find_word_timing(aligned, "冲击", 0, fuzzy=False)
    py_hit1 = MW.find_word_timing(aligned, "冲击", 1, fuzzy=False)
    py_track = MW.find_word_timing(aligned, "track 12", 0, fuzzy=False)
    py_pct = MW.find_word_timing(aligned, "50%", 0, fuzzy=False)
    py_punct = MW.find_word_timing(aligned, "处，第二次", 0, fuzzy=False)
    py_trad0 = MW.find_word_timing(aligned, "衝擊", 0, fuzzy=False)
    py_trad1 = MW.find_word_timing(aligned, "處，第二次", 0, fuzzy=False)
    assert py_hit0 and py_hit1 and py_track and py_pct and py_punct and py_trad0 and py_trad1
    # 独立基准核验：「处」来自 3.0..3.2s，「第二次」来自 3.6..4.2s
    assert (py_punct["startMs"], py_punct["endMs"]) == (3000, 4200)
    assert (py_trad0["startMs"], py_trad0["endMs"]) == (py_hit0["startMs"], py_hit0["endMs"]) == (800, 1200)
    assert (py_trad1["startMs"], py_trad1["endMs"]) == (3000, 4200)

    # 繁体原文段（塞進 / 分鐘裡）用于验证 JS 侧繁→简反向查询与 Python fuzzy=False 同口径，
    # 同时验证 JS 不做拼音模糊匹配（仅 Python fuzzy=True 支持）
    trad_words = [
        {"word": "塞", "start": 0.2, "end": 0.4},
        {"word": "進", "start": 0.4, "end": 0.6},
        {"word": "分", "start": 0.8, "end": 1.0},
        {"word": "鐘", "start": 1.0, "end": 1.2},
        {"word": "裡", "start": 1.2, "end": 1.5},
        {"word": "之剩下", "start": 2.0, "end": 2.6},
    ]
    py_trad_hit = MW.find_word_timing(trad_words, "塞进分钟里", 0, fuzzy=False)
    assert py_trad_hit is not None and (py_trad_hit["startMs"], py_trad_hit["endMs"]) == (200, 1500)
    assert MW.find_word_timing(trad_words, "只剩下", 0, fuzzy=False) is None
    py_fuzzy_only = MW.find_word_timing(trad_words, "只剩下", 0, fuzzy=True)
    assert py_fuzzy_only is not None and py_fuzzy_only["matchMode"] == "pinyin" and py_fuzzy_only["startMs"] == 2000

    trad_payload = MR.build_motion_payload(
        duration=3.0, sentences=[], words=trad_words, has_chapters=False, params={},
    )
    init_scripts = MR.scene_init_scripts(payload)
    trad_init_scripts = MR.scene_init_scripts(trad_payload)
    empty_init_scripts = MR.scene_init_scripts(empty_payload)
    probe = f"""
const assert = require('assert');
global.window = {{}};
global.performance = {{ now: () => 0 }};

// 1. 直接执行 tools/motion_render.py::scene_init_scripts 产出的初始化脚本链（确保 open_scene 接线受单测保护）
for (const src of {json.dumps(init_scripts, ensure_ascii=False)}) {{
  eval(src);
}}

const M = window.MOTION;
assert.ok(Array.isArray(M.words) && M.words.length > 0);
assert.strictEqual(typeof M.findWord, 'function');
assert.strictEqual(typeof M.wordMs, 'function');
assert.strictEqual(typeof M.wordSec, 'function');

// 确认方法不可枚举，JSON.stringify 保持纯净数据载荷
assert.strictEqual(Object.keys(M).includes('wordMs'), false);
assert.strictEqual(JSON.parse(JSON.stringify(M)).words.length, M.words.length);

// 2. 与 Python 同口径：首次/第 2 次出现、跨标点（对照独立基准 ms 而非自对比）、英文大小写、百分比、繁体查询
const h0 = M.findWord('冲击', 0);
const h1 = M.findWord('冲击', 1);
assert.strictEqual(h0.startMs, {py_hit0['startMs']});
assert.strictEqual(h0.endMs, {py_hit0['endMs']});
assert.strictEqual(h1.startMs, {py_hit1['startMs']});
assert.strictEqual(h1.endMs, {py_hit1['endMs']});
assert.strictEqual(M.wordMs('冲击', 0), {py_hit0['startMs']});
assert.strictEqual(M.wordSec('冲击', 1), {py_hit1['start']});
assert.strictEqual(M.findWord('冲击', 2), null);

assert.strictEqual(M.wordMs('track 12'), {py_track['startMs']});
assert.strictEqual(M.wordMs('50%'), {py_pct['startMs']});
const hPunct = M.findWord('处，第二次');
assert.strictEqual(hPunct.startMs, 3000);
assert.strictEqual(hPunct.endMs, 4200);
assert.strictEqual(M.wordMs('处，第二次'), 3000);

// 简体词表用繁体查询：与 Python fuzzy=False 完全同口径
const hTrad0 = M.findWord('衝擊', 0);
const hTrad1 = M.findWord('處，第二次', 0);
assert.strictEqual(hTrad0.startMs, 800);
assert.strictEqual(hTrad0.endMs, 1200);
assert.strictEqual(hTrad1.startMs, 3000);
assert.strictEqual(hTrad1.endMs, 4200);

// 3. 缺省回退与非法参数防呆
assert.strictEqual(M.wordMs('不存在', 0, 2750), 2750);
assert.strictEqual(M.wordSec('不存在', 0, 2.75), 2.75);
assert.strictEqual(M.findWord('', 0), null);
assert.strictEqual(M.findWord('，。', 0), null);
assert.strictEqual(M.findWord('冲击', -1), null);
assert.strictEqual(M.findWord('冲击', 1.5), null);
assert.strictEqual(M.findWord('冲击', NaN), null);
assert.strictEqual(M.findWord(null, 0), null);

// 4. 畸形时间戳（null / '' / bool / 字符串 / 负数 / NaN）必须跳过且阻断跨缺口拼接，绝不强转为 0 或 1
M.words = [
  {{ word: '空值', start: null, end: 0.5 }},
  {{ word: '空串', start: '', end: 0.5 }},
  {{ word: '假值', start: false, end: true }},
  {{ word: '字串', start: '1.0', end: '1.5' }},
  {{ word: '负数', start: -0.2, end: 0.3 }},
  {{ word: '四十八', start: 1.0, end: 1.6 }},
  {{ word: '分钟', start: 1.6, end: 2.0 }},
];
assert.strictEqual(M.findWord('空值'), null);
assert.strictEqual(M.findWord('空串'), null);
assert.strictEqual(M.findWord('假值'), null);
assert.strictEqual(M.findWord('字串'), null);
assert.strictEqual(M.findWord('负数'), null);
const sub = M.findWord('十八');
assert.strictEqual(sub.startMs, 1200);
assert.strictEqual(sub.endMs, 1600);

// 回归（Comment 3）：非法时间戳中间词条绝不可把相邻合法词拼接成假命中
M.words = [
  {{ word: '关', start: 0.1, end: 0.2 }},
  {{ word: '坏', start: null, end: 0.3 }},
  {{ word: '键', start: 0.4, end: 0.5 }},
];
assert.strictEqual(M.findWord('关键'), null);
assert.strictEqual(M.findWord('关').startMs, 100);
assert.strictEqual(M.findWord('关').word, '关');
assert.strictEqual(M.findWord('键').startMs, 400);
assert.strictEqual(M.findWord('键').word, '键');

// 合法纯标点词条可跨过，且 hit.word 仅收集命中词条文本不泄漏跳过词条
M.words = [
  {{ word: '关', start: 0.1, end: 0.2 }},
  {{ word: '，', start: 0.2, end: 0.25 }},
  {{ word: '键', start: 0.4, end: 0.5 }},
];
const hClean = M.findWord('关键');
assert.strictEqual(hClean.startMs, 100);
assert.strictEqual(hClean.endMs, 500);
assert.strictEqual(hClean.word, '关键');

// 5. 回归（Comment 5）：原地修改 M.words[i] 的文本或时间戳（保持数组引用与长度不变）必须即时生效无脏索引
const mutableWords = [
  {{ word: '核心', start: 0.2, end: 0.5 }},
  {{ word: '连贯', start: 0.5, end: 0.8 }},
  {{ word: '引爆', start: 0.8, end: 1.1 }},
];
M.words = mutableWords;
assert.strictEqual(M.wordMs('核心'), 200);
assert.strictEqual(M.wordMs('核心连贯引爆'), 200);
mutableWords[0].word = '改写';
mutableWords[0].start = 1.25;
mutableWords[0].end = 1.55;
assert.strictEqual(M.findWord('核心'), null);
const hMut = M.findWord('改写');
assert.strictEqual(hMut.startMs, 1250);
assert.strictEqual(hMut.endMs, 1550);
// 原地把中间项时间戳置非法后，相邻词不得跨缺口拼合
mutableWords[1].start = null;
assert.strictEqual(M.findWord('改写引爆'), null);
assert.strictEqual(M.findWord('改写连贯引爆'), null);

// 6. 繁体词表用简体查询同口径 + 确认 JS 仅精确查找（不做拼音模糊匹配）
global.window = {{}};
global.performance = {{ now: () => 0 }};
for (const src of {json.dumps(trad_init_scripts, ensure_ascii=False)}) {{
  eval(src);
}}
const Mt = window.MOTION;
const hSimpFromTrad = Mt.findWord('塞进分钟里');
assert.strictEqual(hSimpFromTrad.startMs, 200);
assert.strictEqual(hSimpFromTrad.endMs, 1500);
assert.strictEqual(Mt.findWord('只剩下'), null);

// 7. 空 words 向后兼容（走 scene_init_scripts 完整链路，未开启词对齐时零报错）
global.window = {{}};
global.performance = {{ now: () => 0 }};
for (const src of {json.dumps(empty_init_scripts, ensure_ascii=False)}) {{
  eval(src);
}}
assert.deepStrictEqual(window.MOTION.words, []);
assert.strictEqual(window.MOTION.findWord('任何词'), null);
assert.strictEqual(window.MOTION.wordMs('任何词', 0, 900), 900);
assert.strictEqual(window.MOTION.wordSec('任何词', 0, 0.9), 0.9);
"""
    r = subprocess.run([node, "-e", probe], capture_output=True, text=True)
    assert r.returncode == 0, f"JS 词查找单测失败:\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
