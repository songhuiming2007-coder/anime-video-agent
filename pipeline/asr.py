"""无内封字幕时的兜底：对视频文件本身做 ASR，产出带时间码的字幕。

字幕**必须**出自这个视频文件本身，见 ingest.py 与 CLAUDE.md。

2026-07-28 基准（macOS 内置中文语音合成真值音轨，mlx-whisper large-v3-turbo）：

    word_timestamps=False   起点误差 中位 1.009s   11.2x 实时
    word_timestamps=True    起点误差 中位 0.340s    6.1x 实时   ← 采用

误差全部同向偏早、离散度仅 0.17s，是系统性偏置而非随机误差。

**偏早在本流水线里是安全的**：旁白是自己的 TTS，其时长决定画面轨长度，
字幕时间戳不参与音画同步，只决定从源片何处起切。偏早 0.34s 相当于留了个入点，
比偏晚（切掉第一个字）好得多。因此不做偏置补偿——补过头反而可能切晚。

已知限制：会出同音字错误（实测"只剩下"→"之剩下"）。语义检索对此鲁棒，
但精确文本匹配不要依赖 ASR 结果。
"""

from __future__ import annotations

import inspect
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any

from . import ffmpeg_env, paths  # 必须在 mlx_whisper 之前：把模型缓存钉到 SSD

REPO = "mlx-community/whisper-large-v3-turbo"

# 2026-07-28 模块头实测注记：mlx-whisper large-v3-turbo（word_timestamps=True）相对参考音轨
# 起点中位偏早约 0.340s（离散度 0.17s）。此处如实保留原始观测时间戳，不拍脑袋套用未标定补偿值。
WORD_TIMING_BIAS_NOTE = (
    "2026-07-28 实测 mlx-whisper large-v3-turbo (word_timestamps=True) 相对真值中位偏早约 0.340s"
    "（离散度 0.17s）；保留原始观测时间戳，不硬填未标定偏置魔数。"
)


def _srt_time(t: float) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _extract_audio_cmd(
    video: Path, dest: Path, audio_stream: int | None = None
) -> list[str]:
    """构造抽单声道 16k 音轨的 ffmpeg 命令（纯函数）。

    `audio_stream` 非空时显式 `-map 0:a:<idx>`，避免多音轨电影误抽导演评论轨或次要配音轨。
    """
    cmd = [ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error", "-i", str(video)]
    if audio_stream is not None:
        if isinstance(audio_stream, bool) or audio_stream < 0:
            raise ValueError(f"audio_stream 必须为非负整数，实得 {audio_stream!r}")
        cmd += ["-map", f"0:a:{audio_stream}"]
    cmd += ["-vn", "-ar", "16000", "-ac", "1", str(dest)]
    return cmd


def extract_audio(video: Path, dest: Path, audio_stream: int | None = None) -> Path:
    """抽单声道 16k 音轨——Whisper 的原生采样率，避免内部重采样。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        _extract_audio_cmd(video, dest, audio_stream=audio_stream),
        check=True, capture_output=True,
    )
    return dest


def run(
    video: Path,
    dest: Path,
    language: str = "zh",
    audio_stream: int | None = None,
) -> Path:
    """视频 → SRT。dest 后缀应为 .srt。"""
    import mlx_whisper

    # **临时音轨走系统临时目录，不写进片源旁边。**
    # 初版是 `video.with_suffix(".16k.wav")` + `tmp = not audio.exists()`：
    # 文件已存在就复用且不清理，于是换了一个同名片源时会拿**上一个文件的音轨**去转录，
    # 结果照常产出字幕、没有任何报错。2026-07-29 审计发现。
    # 顺带解决另一件事：片源目录在外置盘上，往那里写几十 M 的临时 wav 没有道理。
    work = Path(tempfile.mkdtemp(prefix="asr-"))
    audio = work / "16k.wav"
    try:
        extract_audio(video, audio, audio_stream=audio_stream)
        dur = float(subprocess.run(
            [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(audio)],
            capture_output=True, text=True, check=True).stdout.strip())

        result = mlx_whisper.transcribe(
            str(audio),
            path_or_hf_repo=REPO,
            language=language,
            word_timestamps=True,   # 见模块头：把起点误差从 1.0s 降到 0.34s
            # Whisper 会在静音段上进入重复循环，把自己的上一段输出当上文喂回去。
            # 2026-07-29 同一集 A/B 实测（S02E03，24 分钟，language=ja）：
            #     True （原状）  248s   非空段 430   连续重复段 31
            #     False（现在）  191s   非空段 419   连续重复段 23
            # 效果是**小幅正向**，不要当成显著改善。代价是长片上下文连贯性略降，
            # 而本流水线只拿字幕做语义检索，这点连贯性不值得拿捏造台词去换。
            condition_on_previous_text=False,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)

    # 越界段一律丢弃。判据可证伪：音频只有 dur 秒，不可能有结束于 dur 之后的语音。
    #
    # **注意适用工况。** 这道守卫防的是「短片段 + 尾部静音」——2026-07-29 在
    # verify 里实测到 Whisper 对 60s 片段吐出结束于 75.5s 的「俺し続きました俺」，
    # 后面跟 80 多个 76.0-76.0 的空段，只滤空文本拦不住这种有文字的幻觉段。
    # 但同日在整片转录上 A/B，越界段是 **0 vs 0**：整片有充足上下文，不会跑飞到
    # 这个程度。所以这里是保险，不是热路径——别拿整片的实测去说它有多重要。
    segs = [s for s in result["segments"]
            if s["text"].strip() and s.get("end", 0.0) <= dur + 1.0]
    dropped = len(result["segments"]) - len(segs)
    if dropped:
        print(f"     丢弃 {dropped} 个空段/越界段（音频 {dur:.1f}s）")
    if not segs:
        raise RuntimeError(f"ASR 未产出任何片段：{video}")

    lines = []
    for i, s in enumerate(segs, 1):
        lines += [
            str(i),
            f"{_srt_time(s['start'])} --> {_srt_time(s['end'])}",
            s["text"].strip(),
            "",
        ]
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines), encoding="utf-8")
    return dest


# ---------------------------------------------------------------------------
# 音频转录后端（v2，架构设计三.5）：TTS 回读质检的算力抽象
# ---------------------------------------------------------------------------
#
# **为什么与上面的 `run()` 分开**：`run()` 是 ingest 的一次性兜底（整集视频 → 带
# 时间码 SRT）；这里是逐段 TTS 音频的短文本回读。共用的只是「ASR 引擎」这一层，
# 所以共用后端表，而不是把两个用途塞进一个函数。
#
# **为什么是级联而非融合**（架构设计三.5）：两个 ASR 的 CER 不可比——不同模型的
# 错误率不是同一个量（S10 同构）。所以是「主读不过才请仲裁」，不是分数混合。
#
# **本地/云端同一份裁决代码，两处算力**：ADR-0014 解耦在代码层的落地。
# 本地 Mac 无 CUDA 时自动走 mlx-whisper，云端走 CUDA 后端。

# 云端模型路径与 config/cloud.json 的 models 段对应（那份是机制配置，这份是代码默认）
CLOUD_WHISPER_DIR = "/root/autodl-tmp/models/openai/whisper-large-v3"
CLOUD_SENSEVOICE_DIR = "/root/autodl-tmp/models/FunAudioLLM/SenseVoiceSmall"
SENSEVOICE_REPO = "FunAudioLLM/SenseVoiceSmall"

# 后端优先级：主读取第一个可用的；仲裁取与主读不同的下一个
PRIMARY_ORDER = ("sensevoice_cuda", "whisper_large_v3_cuda", "mlx_whisper_local")


def _active_cloud_provider() -> str:
    return paths.detect_active_cloud_provider(paths.CONFIG)


def cloud_model_dir(repo_id: str, default_dir: str) -> str:
    """按远端环境（AVA_REMOTE_MODELS → cloud.json 非 autodl provider → 代码默认）解析云端 ASR 模型目录。"""
    env_root = os.environ.get("AVA_REMOTE_MODELS", "").strip()
    if env_root:
        return str(Path(env_root) / repo_id)
    prov = _active_cloud_provider()
    if prov != "autodl":
        global_cfg = paths.CONFIG / "cloud.json"
        if global_cfg.is_file():
            try:
                cf = json.loads(global_cfg.read_text(encoding="utf-8"))
                p_cfg = (cf.get("providers") or {}).get(prov) or {}
                root = p_cfg.get("remote_models") or cf.get("remote_models")
                entry = (cf.get("models") or {}).get(repo_id) or {}
                sub = entry.get("dir", repo_id)
                if root:
                    return str(Path(root) / sub)
            except Exception:
                pass
    return default_dir


def hf_fallback_allowed() -> bool:
    return (
        os.environ.get("AVA_CLOUD_HF_FALLBACK", "").strip() == "1"
        or _active_cloud_provider().startswith("colab")
    )


_ASR_CONTROL_TAG_RE = re.compile(r"<\|[^|>]+\|>")

_SENSEVOICE_CACHE: dict[tuple[object, ...], object] = {}
_WHISPER_CACHE: dict[tuple[object, ...], object] = {}


def strip_asr_tags(text: str) -> str:
    """剥离 ASR 输出中的 `<|...|>` 控制标签（如 SenseVoice 的 `<|zh|><|NEUTRAL|><|Speech|><|withitn|>`）。

    不用 FunASR 的 `rich_transcription_postprocess`：它会把 `<|HAPPY|>`/`<|Laughter|>` 等标签
    替换成 `😊`/`😄` 等 Emoji，进入 `tts.syllables()` 仍会拆成额外非汉字音节污染 CER。
    """
    return _ASR_CONTROL_TAG_RE.sub("", text).strip()


def clear_model_cache() -> None:
    """清空云端 ASR 后端进程内模型缓存（供单测隔离或显存回收使用）。"""
    _SENSEVOICE_CACHE.clear()
    _WHISPER_CACHE.clear()


def _backend_mlx_whisper(path: Path) -> str:
    """本地 Apple Silicon 通道（mlx-whisper）。"""
    import mlx_whisper

    return strip_asr_tags(
        mlx_whisper.transcribe(
            str(path), path_or_hf_repo=REPO, language="zh", verbose=None
        )["text"]
    )


#: Whisper 一次只看 30 秒（3000 帧 mel）。更长的音频 transformers 走逐窗的长音频生成，
#: 而那条路要求模型预测时间戳：不传 `return_timestamps=True` 直接抛异常
#: （2026-10-17 supercell 卷一段 44：主读不过、请仲裁时整轮配音因此退出）。
WHISPER_WINDOW_S = 30.0


def _whisper_call_kwargs(duration_s: float) -> dict:
    """只有超过一个窗口才开时间戳：30 秒以内保持原来的解码方式，
    回读 CER 的门槛是按不预测时间戳的解码标定的。"""
    return {"return_timestamps": True} if duration_s > WHISPER_WINDOW_S else {}


def _wav_seconds(path: Path) -> float:
    """回读的输入都是 tts 写出的 16-bit PCM wav（`wavfile.write`），标准库就能读时长。"""
    with wave.open(str(path)) as w:
        return w.getnframes() / w.getframerate()


def _get_whisper_pipeline():
    """按模型路径与 dtype 懒加载并缓存云端 Whisper 仲裁管线（显式 fp16 控制显存）。"""
    import torch
    from transformers import pipeline

    model_dir = cloud_model_dir("openai/whisper-large-v3", CLOUD_WHISPER_DIR)
    model_ref = model_dir if Path(model_dir).is_dir() or not hf_fallback_allowed() else "openai/whisper-large-v3"
    params = inspect.signature(pipeline).parameters
    dtype_key = "torch_dtype" if ("torch_dtype" in params and "dtype" not in params) else "dtype"
    whisper_dtype = torch.float16
    cache_key = (model_ref, 0, whisper_dtype, pipeline)
    pipe = _WHISPER_CACHE.get(cache_key)
    if pipe is None:
        pipe = pipeline(
            "automatic-speech-recognition",
            model=model_ref,
            device=0,
            generate_kwargs={"language": "zh", "task": "transcribe"},
            **{dtype_key: whisper_dtype},
        )
        _WHISPER_CACHE[cache_key] = pipe
    return pipe


def _backend_whisper_cuda(path: Path) -> str:
    """云端 Whisper Large-v3（transformers pipeline，按需懒加载缓存）。"""
    pipe = _get_whisper_pipeline()
    return strip_asr_tags(pipe(str(path), **_whisper_call_kwargs(_wav_seconds(path)))["text"])


def _hf_cached_dir(repo_id: str) -> Path | None:
    """HF_HUB_CACHE 中已完整落盘的 snapshot 目录（纯本地读取，不触网）。"""
    rev = paths.model_revision(repo_id)
    if not rev:
        return None
    root = Path(os.environ.get("HF_HUB_CACHE", str(paths.MODELS / "hub")))
    snap = root / f"models--{repo_id.replace('/', '--')}" / "snapshots" / rev
    if (snap / "configuration.json").is_file() and (snap / "model.pt").is_file():
        return snap
    return None


def _sensevoice_model_kwargs() -> dict[str, object]:
    """构造 funasr.AutoModel 的加载参数（纯函数）。

    FunASR 默认 `hub="ms"`（ModelScope），而 ModelScope 上仓库名叫 `iic/SenseVoiceSmall`；
    Colab 冷启动未预载模型时若传 HF 仓库名 `FunAudioLLM/SenseVoiceSmall` 却漏传 `hub="hf"`，
    会请求 `modelscope.cn/.../FunAudioLLM/SenseVoiceSmall` 报 404，异常被吞后在 `build_model`
    抛 `model 'FunAudioLLM/SenseVoiceSmall' is not registered`。
    此外 `funasr` 的 `get_or_download_model_dir_hf` 忽略 `disable_update=True`，每次构造都会跑
    `snapshot_download(model)` 联网核对；首段落进 `HF_HUB_CACHE` 后第 2 段起改喂本地 snapshot
    路径，避免全期几十段逐段请求 HF API 撞 429。
    """
    model_dir = cloud_model_dir(SENSEVOICE_REPO, CLOUD_SENSEVOICE_DIR)
    if Path(model_dir).is_dir() or not hf_fallback_allowed():
        return {"model": model_dir, "disable_update": True}
    cached = _hf_cached_dir(SENSEVOICE_REPO)
    if cached is not None:
        return {"model": str(cached), "disable_update": True}
    return {"model": SENSEVOICE_REPO, "hub": "hf", "disable_update": True}


def _sensevoice_cache_key(auto_model_cls: object) -> tuple[object, ...]:
    """为 SenseVoice 生成进程级缓存键，避免 Colab 首段落盘 HF 缓存后第 2 段双载。"""
    model_dir = cloud_model_dir(SENSEVOICE_REPO, CLOUD_SENSEVOICE_DIR)
    if Path(model_dir).is_dir() or not hf_fallback_allowed():
        return ("dir", model_dir, auto_model_cls)
    hf_root = str(Path(os.environ.get("HF_HUB_CACHE", str(paths.MODELS / "hub"))))
    return ("hf", SENSEVOICE_REPO, hf_root, auto_model_cls)


def _get_sensevoice_model():
    """获取并缓存 SenseVoice AutoModel 实例。"""
    from funasr import AutoModel

    cache_key = _sensevoice_cache_key(AutoModel)
    model = _SENSEVOICE_CACHE.get(cache_key)
    if model is None:
        model = AutoModel(**_sensevoice_model_kwargs())
        _SENSEVOICE_CACHE[cache_key] = model
    return model


def _backend_sensevoice_cuda(path: Path) -> str:
    """云端 SenseVoice-Small（funasr）。

    主读候选：快（≈15× 实时）。`transcribe_audio` 通道必须返回剥离 `<|...|>` 后的纯文本，
    否则语言/情感/ITN 控制前缀会直接污染 CER；若未来需要观测情感标签，应在剥离前走独立
    结构化字段（且只进 manifest 观测，不进任何门禁——S1），绝不混入转录纯文本。
    """
    model = _get_sensevoice_model()
    res = model.generate(input=str(path), language="zh", use_itn=True)
    return strip_asr_tags(res[0]["text"]) if res else ""


BACKENDS = {
    "mlx_whisper_local": _backend_mlx_whisper,
    "whisper_large_v3_cuda": _backend_whisper_cuda,
    "sensevoice_cuda": _backend_sensevoice_cuda,
}


def backend_unavailable_reason(name: str) -> str | None:
    """后端不可用则返回原因，可用返回 None（纯探测，不加载模型）。"""
    import importlib.util

    if name == "mlx_whisper_local":
        return None if importlib.util.find_spec("mlx_whisper") else "未安装 mlx_whisper（需 Apple Silicon）"
    if name == "whisper_large_v3_cuda":
        if importlib.util.find_spec("transformers") is None:
            return "未安装 transformers"
        model_dir = cloud_model_dir("openai/whisper-large-v3", CLOUD_WHISPER_DIR)
        if not Path(model_dir).is_dir() and not hf_fallback_allowed():
            return f"模型目录不存在: {model_dir}"
        return None
    if name == "sensevoice_cuda":
        if importlib.util.find_spec("funasr") is None:
            return "未安装 funasr"
        model_dir = cloud_model_dir(SENSEVOICE_REPO, CLOUD_SENSEVOICE_DIR)
        if not Path(model_dir).is_dir() and not hf_fallback_allowed():
            return f"模型目录不存在: {model_dir}"
        # `find_spec` 只回答「包在不在」，不回答「能不能用」。2026-09-11 实测：
        # funasr 装上了，但它依赖的 torch_complex 缺失，`from funasr import
        # AutoModel` 直接抛——于是 pick_backends 选中它当仲裁，整期跑到第一段
        # 才炸。**故障晚发现比一开始不可用贵得多**（那一次白烧了 7 段的算力）。
        # 所以探测必须深到真能拿到 AutoModel。
        try:
            from funasr import AutoModel  # noqa: F401
        except Exception as e:  # noqa: BLE001 —— 探测就是要吞一切异常
            return f"funasr 在但 AutoModel 不可用（{type(e).__name__}: {e}）"
        return None
    return f"未知后端: {name}"


def pick_backends(prefer: str | None = None) -> tuple[str, str | None]:
    """选 (主读后端, 仲裁后端或 None)。纯函数。

    按 PRIMARY_ORDER 取第一个可用的作主读；仲裁取**与主读不同的**下一个可用后端。
    没有第二档时返回 None——此时主读不过就直落既有重试/豁免链，不做无意义的
    「用同一份裁决再判一次」。**不假装仲裁存在**。
    """
    order = list(PRIMARY_ORDER)
    if prefer and prefer in order:
        order.remove(prefer)
        order.insert(0, prefer)
    usable = [n for n in order if backend_unavailable_reason(n) is None]
    if not usable:
        raise RuntimeError(
            "没有任何可用的 ASR 后端："
            + "; ".join(f"{n}({backend_unavailable_reason(n)})" for n in order)
        )
    return usable[0], (usable[1] if len(usable) > 1 else None)


def transcribe_audio(path: Path, backend: str | None = None) -> tuple[str, str]:
    """音频 → (文本, 实际使用的后端名)。接缝函数。

    显式传 backend 时不做降级——调用方指定了就该按它执行，静默换后端会让
    「主读/仲裁」的分工失去意义（而分工正是级联仲裁成立的前提）。
    """
    if backend is not None:
        reason = backend_unavailable_reason(backend)
        if reason:
            raise RuntimeError(f"指定后端 {backend} 不可用: {reason}")
        return BACKENDS[backend](path), backend

    primary, _ = pick_backends()
    return BACKENDS[primary](path), primary


def _finite_float(val: object) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def extract_whisper_words(
    result: dict[str, Any],
    *,
    max_duration: float | None = None,
) -> list[dict[str, Any]]:
    """纯函数：把 Whisper (`word_timestamps=True`) 原始输出归一为 `[{"word", "start", "end"}]`。

    - 剥离控制标签与空白，过滤空词；
    - 当给定 `max_duration` 时，沿用 `run()` 同口径丢弃尾部越界幻觉段/词（`> max_duration + 1.0`），
      并将有效时间钳制在 `[0.0, max_duration]` 内；
    - 若某段缺失 `words` 明细但存在非空段文本，则回退为整段条目，确保不静默丢失。
    """
    if not isinstance(result, dict):
        return []
    cap = _finite_float(max_duration)
    if cap is not None and cap < 0.0:
        cap = 0.0

    out: list[dict[str, Any]] = []
    for seg in result.get("segments") or []:
        if not isinstance(seg, dict):
            continue
        seg_start = _finite_float(seg.get("start"))
        seg_end = _finite_float(seg.get("end"))
        if cap is not None and seg_start is not None and seg_start > cap + 1.0:
            continue

        raw_words = seg.get("words")
        if isinstance(raw_words, list) and raw_words:
            emitted_in_seg = 0
            dropped_oob_in_seg = 0
            for item in raw_words:
                if not isinstance(item, dict):
                    continue
                st = _finite_float(item.get("start"))
                ed = _finite_float(item.get("end"))
                if cap is not None and (
                    (st is not None and st > cap + 1.0)
                    or (ed is not None and ed > cap + 1.0)
                ):
                    dropped_oob_in_seg += 1
                    continue
                word = strip_asr_tags(str(item.get("word", ""))).strip()
                if not word or st is None or ed is None:
                    continue
                st = max(0.0, st)
                ed = max(st, ed)
                if cap is not None:
                    st = min(st, cap)
                    ed = max(st, min(ed, cap))
                out.append({"word": word, "start": round(st, 3), "end": round(ed, 3)})
                emitted_in_seg += 1
            if emitted_in_seg > 0 or dropped_oob_in_seg > 0:
                continue

        seg_text = strip_asr_tags(str(seg.get("text", ""))).strip()
        if not seg_text or seg_start is None or seg_end is None:
            continue
        if cap is not None and seg_end > cap + 1.0:
            continue
        st = max(0.0, seg_start)
        ed = max(st, seg_end)
        if cap is not None:
            st = min(st, cap)
            ed = max(st, min(ed, cap))
        out.append({"word": seg_text, "start": round(st, 3), "end": round(ed, 3)})
    return out


def _audio_duration_hint(audio_path: Path) -> float | None:
    """尽量用标准库读 WAV 时长；非 PCM WAV 时静默返回 None，不强依赖 ffprobe。"""
    try:
        return _wav_seconds(audio_path)
    except (wave.Error, EOFError, OSError, ZeroDivisionError):
        return None


def transcribe_words(
    audio_path: Path,
    *,
    language: str = "zh",
    max_duration: float | None = None,
) -> list[dict[str, Any]]:
    """单段配音音频（如 `03-audio/segN.wav`）→ 本地 `mlx_whisper` 词级时间戳列表。

    复用既有 `mlx-whisper`（`word_timestamps=True`, `condition_on_previous_text=False`）能力，
    仅按需对单段音频运行，无全期开销；时间偏置详见 `WORD_TIMING_BIAS_NOTE`。
    `max_duration` 显式传入时作为越界幻觉上限（避免非 PCM WAV 时 `wave.open` 失败导致守卫失效），
    未传时回退 `_audio_duration_hint(audio_path)`。
    """
    if not audio_path.is_file():
        raise FileNotFoundError(f"找不到音频文件：{audio_path}")
    cap: float | None = None
    if max_duration is not None:
        cap = _finite_float(max_duration)
        if cap is None or cap < 0.0:
            raise ValueError(f"max_duration 必须为非负有限数（实得 {max_duration!r}）")
    reason = backend_unavailable_reason("mlx_whisper_local")
    if reason:
        raise RuntimeError(f"无法提取词级时间戳（mlx_whisper_local 不可用）：{reason}")

    import mlx_whisper

    dur = cap if cap is not None else _audio_duration_hint(audio_path)
    result = mlx_whisper.transcribe(
        str(audio_path),
        path_or_hf_repo=REPO,
        language=language,
        word_timestamps=True,
        condition_on_previous_text=False,
        verbose=None,
    )
    return extract_whisper_words(result, max_duration=dur)
