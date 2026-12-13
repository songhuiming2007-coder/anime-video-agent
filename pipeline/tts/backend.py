"""本地 MLX 与云端 CUDA 模型加载、说话人/ICL 声学档案与推理引擎接缝。"""

from __future__ import annotations
import copy
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
from .. import ffmpeg_env, paths  # 必须在任何 HF 库之前，把模型缓存钉到 SSD
from .. import asr
from .. import tts_daemon
from ..script_fields import (
    DEFAULT_TURN_GAP,
    DEFAULT_VOICE,
    PAUSE_MAX_S,
    PAUSE_MIN_S,
    find_single_line_fields,
    iter_segment_blocks_with_music_gap,
    merge_voices_dict,
    parse_pause_value,
    parse_positive_cpm,
    validate_voice_entry,
)
from . import settings


# ---------- 引擎 ----------

def _resolve_model(ref: str) -> str | Path:
    """本地目录（相对仓库根）优先，否则当作 HuggingFace 仓库名。"""
    local = paths.ROOT / ref
    return local if local.is_dir() else ref

def display_model_ref(cfg: dict) -> str:
    """返回即将实际载入的模型路径/仓库名（修复 Colab 日志打印 AutoDL 残留路径的误导）。"""
    if cfg.get("engine") == "qwen3_tts_cuda":
        return str(_resolve_cloud_model(cfg["model"]))
    return str(_resolve_model(cfg["model"]))

def _resolve_cloud_model(ref: str) -> str | Path:
    """云端 CUDA 模型目录解析：AVA_REMOTE_MODELS → 给定目录 → cloud.json 当前 provider → HF 回退。"""
    repo_rel = ref.removeprefix("/root/autodl-tmp/models/").lstrip("/") if ref.startswith("/root/autodl-tmp/models/") else ref
    env_root = os.environ.get("AVA_REMOTE_MODELS", "").strip()
    if env_root:
        cand = Path(env_root) / repo_rel
        if cand.is_dir():
            return cand
    if Path(ref).is_dir():
        return ref
    resolved = asr.cloud_model_dir(repo_rel, ref)
    if Path(resolved).is_dir():
        return resolved
    if asr.hf_fallback_allowed():
        return repo_rel
    return _resolve_model(ref)

def _load_indextts(ref: str | Path):
    """IndexTTS 要手工搭一下。

    mlx-audio 的 ModelArgs 把 `tokenizer_name` 列为必填，而 mlx-community 的
    仓库 config.json 里没有这个字段——直接 `load()` 会 TypeError。
    tokenizer.model 本来就和权重同目录，补上指向自身即可。
    """
    import mlx.core as mx
    from mlx_audio.tts.models.indextts import Model
    from mlx_audio.utils import get_model_path, load_config, load_weights

    path = ref if isinstance(ref, Path) else get_model_path(str(ref))
    cfg = load_config(path)
    cfg["tokenizer_name"] = str(path)
    if "dataset" in cfg and "sample_rate" in cfg["dataset"]:
        cfg["sample_rate"] = cfg["dataset"]["sample_rate"]

    model = Model(cfg)
    model.load_weights(list(model.sanitize(load_weights(path)).items()), strict=False)
    mx.eval(model.parameters())
    model.eval()
    return model

def _load_generic(ref: str | Path):
    from mlx_audio.tts.utils import load

    return load(str(ref))

def _load_qwen3(ref: str | Path):
    from mlx_audio.tts.utils import load_model

    return load_model(str(ref))

def _flash_attn_usable() -> bool:
    """检查当前环境是否实际可导入 `flash_attn`（纯探测+安全导入，不抛错）。"""
    if importlib.util.find_spec("flash_attn") is None:
        return False
    try:
        import flash_attn  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False

def _resolve_qwen3_attn_impl(opts: dict, torch_mod) -> str:
    """为 Qwen3-TTS CUDA 选择高效注意力实现：显式配置优先；否则 Ampere+ 且装了 flash_attn 用 flash_attention_2，其余显式用 PyTorch sdpa。"""
    explicit = opts.get("attn_implementation")
    if explicit and str(explicit).strip().lower() != "auto":
        return str(explicit).strip()
    dtype_name = settings.normalize_qwen3_dtype_name(opts.get("dtype", "bfloat16"))
    if (
        _flash_attn_usable()
        and dtype_name in ("float16", "bfloat16", "half")
        and torch_mod.cuda.is_available()
    ):
        dev = settings.cuda_device_index(opts.get("device_map", "cuda:0"))
        try:
            major, _ = torch_mod.cuda.get_device_capability(dev)
            if major >= 8:
                return "flash_attention_2"
        except Exception:  # noqa: BLE001
            pass
    return "sdpa"

def _load_qwen3_cuda(cfg: dict, model_dir: str | Path):
    """Qwen3-TTS 的 **PyTorch/CUDA** 版 loader（云端主选，2026-09-11 实测通过）。

    与 `_load_qwen3` 是同一个模型的两条实现路径：
    - `_load_qwen3`（mlx）：本地 Apple Silicon，v1 一直在用
    - `_load_qwen3_cuda`（本函数）：云端 CUDA，`pip install qwen-tts`

    两者**权重相同**，所以音色一致——用户实听「音色相当好，很纯净」，
    这是选它作 v2 云端引擎的决定性理由。

    ## 克隆路径必须走 x-vector（ADR-0006 的教训）

    `generate_voice_clone(..., x_vector_only_mode=True)`：官方 PyTorch 版把
    x-vector 路径做成了显式开关。mlx 版的 ICL 路径（传 ref_text）有 bug——
    模型会把参考转录当正文念出来；x-vector 路径（纯说话人嵌入）实测正常。
    本 loader 固定用它，**不传 ref_text**（我们的参考干声是日文，本来也没有可靠转录）。

    ## Index 系列为何出局（2026-09-11 记录，避免以后重走）

    架构设计 3.1 原定 IndexTTS2 主选，实测否决：
    1. **不是多语种模型**（官方：仅中文+拼音；日语是 IndexTTS2.5 才加的），
       而本项目旁白含英日歌名——与 ADR-0006 换掉 IndexTTS-1.5 的理由直接冲突；
    2. 用户实听 seg6 参考下「音色浑浊、字听不清」且语速异常；
    3. 部署成本高：IndexTTS2 与 2.5 的 transformers 版本冲突。
    另 CosyVoice2 亦因 pip 卡死未能评估，留待以后。
    """
    from qwen_tts import Qwen3TTSModel

    opts = cfg.get("qwen3_cuda") or {}
    import torch

    kwargs: dict = {
        "device_map": opts.get("device_map", "cuda:0"),
        "dtype": getattr(torch, settings.normalize_qwen3_dtype_name(opts.get("dtype", "bfloat16"))),
    }
    attn_impl = _resolve_qwen3_attn_impl(opts, torch)
    params = inspect.signature(Qwen3TTSModel.from_pretrained).parameters
    if "attn_implementation" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        kwargs["attn_implementation"] = attn_impl

    return Qwen3TTSModel.from_pretrained(str(model_dir), **kwargs)

LOADERS = {"indextts": _load_indextts, "qwen3_tts": _load_qwen3}

def _indextts_audio(model, ref_mel, text: str, temp: float, top_k: int, max_tokens: int):
    """IndexTTS 的自回归解码。**不要改回 model.generate()。**

    mlx-audio 0.4.6 的 `Model.generate` 有两处错：
      1. 把 start_mel_token 塞进 text_embedding 查表，它属于 mel 码本；
      2. mel 位置编码从「前缀长度」起算，应当从 0 起算。
    症状不是报错而是念漏字、提前收口——2026-07-29 实测
    「这不叫牺牲，这叫止损」被念成「这不叫止损」，回读 CER 44%。
    照下面这样自己解码，同一句 CER 归 0。

    与上游对齐后可以删掉本函数，删之前先跑 probe 验证。
    """
    import mlx.core as mx
    import numpy as np
    from mlx_lm.models.cache import KVCache
    from mlx_lm.sample_utils import make_sampler
    from mlx_audio.tts.models.indextts import normalize as tts_norm

    g = model.args.gpt
    tokens = model.tokenizer.encode(
        tts_norm.tokenize_by_CJK_char(tts_norm.normalize(text))
    )
    tokens = [g.start_text_token, *tokens, g.stop_text_token]
    tok = mx.array(tokens)[None, :]

    prefix = mx.concat(
        [
            model.get_conditioning(ref_mel),
            model.text_embedding(tok) + model.text_pos_embedding(tok),
            model.mel_embedding(mx.array([[g.start_mel_token]]))
            + model.mel_pos_embedding(mx.array([[g.start_mel_token]]), 0),
        ],
        axis=1,
    )

    cache = [KVCache() for _ in range(g.layers)]
    sampler = make_sampler(temp=temp, top_k=top_k)
    inputs, latents, pos = prefix, [], 1
    for _ in range(max_tokens):
        hidden = model.final_norm(model.gpt(inputs, cache=cache))
        latents.append(hidden[:, -1:, :])
        nxt = sampler(model.mel_head(hidden[:, -1:, :]))
        if nxt.item() == g.stop_mel_token:
            break
        inputs = model.mel_embedding(nxt) + model.mel_pos_embedding(nxt, pos)
        pos += 1

    latent = mx.concat(latents, axis=-2)
    audio = model.bigvgan(latent.transpose(0, 2, 1), ref_mel.transpose(0, 2, 1))
    mx.clear_cache()
    return np.asarray(audio.squeeze(), dtype=np.float32), model.sample_rate

def _pin_cuda_speaker_embedding(icl_prompt, xvec_prompt):
    """把 ICL prompt 的说话人嵌入钉死为 `ref_audio`（如 seg6.wav）提取的原始 x-vector。

    2026-11-20 实测依据：中文黄金锚点 ICL 负责锁住响度、贴耳距离、共鸣与语速基调，
    但纯由锚点自提 x-vector 会使声纹相似度略降（0.9801→0.9760）；将 `ref_spk_embedding`
    显式钉回原始 `ref_audio` 后，声纹保持 0.9775+ 且不牺牲任何句间一致性。
    """
    pinned = copy.deepcopy(icl_prompt)
    src_items = xvec_prompt if isinstance(xvec_prompt, list) else [xvec_prompt]
    dst_items = pinned if isinstance(pinned, list) else [pinned]
    if not src_items or not dst_items:
        raise RuntimeError("voice_clone_prompt 为空，无法钉死说话人嵌入")
    src = src_items[0]
    for dst in dst_items:
        replaced = False
        for attr in ("ref_spk_embedding", "spk_embedding", "speaker_embedding"):
            if hasattr(src, attr) and hasattr(dst, attr):
                setattr(dst, attr, copy.deepcopy(getattr(src, attr)))
                replaced = True
                break
        if not replaced and isinstance(src, dict) and isinstance(dst, dict):
            for key in ("ref_spk_embedding", "spk_embedding", "speaker_embedding"):
                if key in src and key in dst:
                    dst[key] = copy.deepcopy(src[key])
                    replaced = True
                    break
        if not replaced:
            raise RuntimeError(
                f"无法在 {type(dst).__name__} 上定位说话人嵌入字段（ref_spk_embedding），"
                "请核对 qwen-tts 版本兼容性"
            )
    return pinned

def _qwen3_mlx_icl_audio(
    model,
    text: str,
    *,
    ref_codes,
    ref_text_ids,
    speaker_embed,
    lang_code: str,
    temp: float,
    top_k: int,
    top_p: float,
    sub_temp: float,
    sub_top_k: int,
    sub_top_p: float,
    repetition_penalty: float = 1.05,
    max_tokens: int = 1200,
):
    """本地 MLX 通道的固定中文锚点 ICL 解码（与 PyTorch CUDA 路径对齐）。

    不用 `mlx_audio` 默认 `generate(..., ref_text=...)` 的三点原因：
    1. `generate()` 内部从 `ref_audio` 重提说话人嵌入，无法钉死 `ref_audio`（seg6）原始 x-vector；
    2. `generate()` 强制把 ICL 的 `repetition_penalty` 拉高到 1.5（官方 PyTorch 为 1.05）；
    3. `generate()` 让主解码与子解码共用同一套 temperature/top_k，无法与云端解耦子解码对齐。
    """
    import mlx.core as mx
    import numpy as np

    config = model.config.talker_config
    target_chat = f"<|im_start|>assistant\n{text}<|im_end|>\n<|im_start|>assistant\n"
    target_ids = mx.array(model.tokenizer.encode(target_chat))[None, :]
    text_ids = target_ids[:, 3:-5]

    tts_tokens = mx.array([[
        model.config.tts_bos_token_id,
        model.config.tts_eos_token_id,
        model.config.tts_pad_token_id,
    ]])
    tts_embeds = model.talker.text_projection(model.talker.get_text_embeddings()(tts_tokens))
    tts_bos_embed = tts_embeds[:, 0:1, :]
    tts_eos_embed = tts_embeds[:, 1:2, :]
    tts_pad_embed = tts_embeds[:, 2:3, :]

    combined_text_ids = mx.concatenate([ref_text_ids, text_ids], axis=1)
    text_embed = model.talker.text_projection(model.talker.get_text_embeddings()(combined_text_ids))
    text_embed = mx.concatenate([text_embed, tts_eos_embed], axis=1)
    text_lens = text_embed.shape[1]

    first_cb = ref_codes[:, 0, :]
    ref_codec_embed = model.talker.get_input_embeddings()(first_cb)
    for i in range(config.num_code_groups - 1):
        ref_codec_embed = ref_codec_embed + model.talker.code_predictor.codec_embedding[i](
            ref_codes[:, i + 1, :]
        )
    codec_bos_embed = model.talker.get_input_embeddings()(mx.array([[config.codec_bos_id]]))
    codec_embed_icl = mx.concatenate([codec_bos_embed, ref_codec_embed], axis=1)
    codec_lens = codec_embed_icl.shape[1]

    codec_pad_embed = model.talker.get_input_embeddings()(mx.array([[config.codec_pad_id]]))
    text_with_codec_pad = text_embed + mx.broadcast_to(
        codec_pad_embed, (1, text_lens, codec_pad_embed.shape[-1])
    )
    codec_with_text_pad = codec_embed_icl + mx.broadcast_to(
        tts_pad_embed, (1, codec_lens, tts_pad_embed.shape[-1])
    )
    icl_input_embed = mx.concatenate([text_with_codec_pad, codec_with_text_pad], axis=1)

    language_id = None
    if lang_code.lower() != "auto" and config.codec_language_id:
        language_id = config.codec_language_id.get(lang_code.lower())
    if language_id is None:
        codec_prefill = [config.codec_nothink_id, config.codec_think_bos_id, config.codec_think_eos_id]
    else:
        codec_prefill = [config.codec_think_id, config.codec_think_bos_id, language_id, config.codec_think_eos_id]

    codec_prefix = model.talker.get_input_embeddings()(mx.array([codec_prefill]))
    codec_suffix = model.talker.get_input_embeddings()(mx.array([[config.codec_pad_id, config.codec_bos_id]]))
    codec_prefix = mx.concatenate(
        [codec_prefix, speaker_embed.reshape(1, 1, -1), codec_suffix], axis=1
    )

    role_embed = model.talker.text_projection(model.talker.get_text_embeddings()(target_ids[:, :3]))
    pad_count = codec_prefix.shape[1] - 2
    pad_embeds = mx.broadcast_to(tts_pad_embed, (1, pad_count, tts_pad_embed.shape[-1]))
    combined_prefix = mx.concatenate([pad_embeds, tts_bos_embed], axis=1) + codec_prefix[:, :-1, :]
    input_embeds = mx.concatenate([role_embed, combined_prefix, icl_input_embed], axis=1)

    cache = model.talker.make_cache()
    code_cache = model.talker.code_predictor.make_cache()
    generated_codes = []
    generated_token_ids: list[int] = []
    eos_token_id = config.codec_eos_token_id
    suppress_tokens = [
        i for i in range(config.vocab_size - 1024, config.vocab_size) if i != eos_token_id
    ]

    for _ in range(max_tokens):
        logits, hidden = model.talker(input_embeds, cache=cache)
        next_token = model._sample_token(
            logits,
            temperature=temp,
            top_k=top_k,
            top_p=top_p,
            repetition_penalty=repetition_penalty,
            generated_tokens=generated_token_ids or None,
            suppress_tokens=suppress_tokens,
            eos_token_id=eos_token_id,
        )
        is_eos = next_token[0, 0] == eos_token_id
        code_tokens = [next_token]
        code_hidden = hidden[:, -1:, :]
        for c in code_cache:
            c.keys = None
            c.values = None
            c.offset = 0

        for code_idx in range(config.num_code_groups - 1):
            if code_idx == 0:
                code_0_embed = model.talker.get_input_embeddings()(next_token)
                code_input = mx.concatenate([code_hidden, code_0_embed], axis=1)
            else:
                code_input = model.talker.code_predictor.codec_embedding[code_idx - 1](code_tokens[-1])
            code_logits, code_cache, _ = model.talker.code_predictor(
                code_input, cache=code_cache, generation_step=code_idx
            )
            next_code = model._sample_token(
                code_logits,
                temperature=sub_temp,
                top_k=sub_top_k,
                top_p=sub_top_p,
                repetition_penalty=1.0,
            )
            code_tokens.append(next_code)

        all_codes = mx.concatenate(code_tokens, axis=1)
        codec_embed = model.talker.get_input_embeddings()(next_token)
        for i, code in enumerate(code_tokens[1:]):
            codec_embed = codec_embed + model.talker.code_predictor.codec_embedding[i](code)
        input_embeds = tts_pad_embed + codec_embed
        mx.eval(input_embeds, is_eos)
        if is_eos.item():
            break
        generated_token_ids.append(int(next_token[0, 0]))
        generated_codes.append(all_codes)

    if not generated_codes:
        mx.clear_cache()
        raise RuntimeError("模型没有产出任何音频")

    gen_codes = mx.stack(generated_codes, axis=1)
    ref_codes_t = mx.transpose(ref_codes, (0, 2, 1))
    full_codes = mx.concatenate([ref_codes_t, gen_codes], axis=1)
    ref_len = ref_codes.shape[2]
    total_len = full_codes.shape[1]
    audio, audio_lengths = model.speech_tokenizer.decode(full_codes)
    audio = audio[0]
    valid_len = int(audio_lengths[0])
    if 0 < valid_len < audio.shape[0]:
        audio = audio[:valid_len]
    cut = int(ref_len / max(total_len, 1) * audio.shape[0])
    if 0 < cut < audio.shape[0]:
        audio = audio[cut:]
    mx.eval(audio)
    out = np.asarray(audio, dtype=np.float32).reshape(-1)
    mx.clear_cache()
    return out, model.sample_rate

class Engine:
    """TTS 引擎的接缝。换引擎只改 config/voice.json，别处不动。"""

    # 重试时逐次降温：2026-12-06 黄金三锚 + 采样甜点盲测定稿（S1 胜出）——
    # 首试主解码 0.82/35/top_p=0.93、子解码 0.65/28/top_p=0.90 兼顾低方差统一性与情绪起伏
    # （S2 0.88/45/p0.95 触发断词失稳与跨段响度差放大；S0 0.70/25 在反转句偏平）；
    # 子解码下限严守 >=0.40（0.1 实测触发无 EOS 死循环）。
    SAMPLING = [(0.82, 35), (0.72, 28), (0.60, 20)]
    SUB_SAMPLING = [(0.65, 28), (0.55, 22), (0.45, 16)]
    TOP_P = [0.93, 0.90, 0.88]
    SUB_TOP_P = [0.90, 0.88, 0.85]
    MAX_MEL_TOKENS = 1200   # ≈ 51s，远超单段上限，纯粹兜底防死循环

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.kind = cfg["engine"]
        self.ref_audio = str((paths.ROOT / cfg["ref_audio"]).resolve())
        self.ref_text = cfg.get("ref_text")
        self.lang_code = cfg.get("lang_code", "auto")
        self.seed_offset = int(cfg.get("seed_offset", 0))
        self.segment_seeds = {str(k): int(v) for k, v in cfg.get("segment_seeds", {}).items()
                              if not str(k).startswith("_")}   # 配置纪律：_note 注释键不入表
        if not Path(self.ref_audio).exists():
            raise SystemExit(f"FAIL 参考干声不存在：{self.ref_audio}")

        raw_anchor_audio = cfg.get("icl_anchor_audio")
        raw_anchor_text = cfg.get("icl_anchor_text")
        if bool(raw_anchor_audio) != bool(raw_anchor_text):
            raise SystemExit("FAIL icl_anchor_audio 与 icl_anchor_text 必须成对配置")
        self.icl_anchor_audio: str | None = None
        self.icl_anchor_text: str | None = None
        self.use_icl = False
        if raw_anchor_audio and raw_anchor_text:
            anchor_path = (paths.ROOT / str(raw_anchor_audio)).resolve()
            if not anchor_path.exists():
                raise SystemExit(f"FAIL ICL 锚点干声不存在：{anchor_path}")
            self.icl_anchor_audio = str(anchor_path)
            self.icl_anchor_text = str(raw_anchor_text)
            self.use_icl = True

        self.voice_prompt = None
        self._mlx_spk_embed = None
        self._mlx_anchor_codes = None
        self._mlx_anchor_text_ids = None
        self.ref_mel = None
        if self.kind == "qwen3_tts_cuda":
            self.model = _load_qwen3_cuda(cfg, _resolve_cloud_model(cfg["model"]))
        else:
            loader = LOADERS.get(self.kind, _load_generic)
            self.model = loader(_resolve_model(cfg["model"]))

        default_profile = self._build_voice_profile(
            ref_audio=self.ref_audio,
            ref_text=self.ref_text,
            lang_code=self.lang_code,
            icl_anchor_audio=self.icl_anchor_audio,
            icl_anchor_text=self.icl_anchor_text,
        )
        self.voice_prompt = default_profile["voice_prompt"]
        self._default_xvec_prompt = default_profile["_cuda_xvec_prompt"]
        self._mlx_spk_embed = default_profile["_mlx_spk_embed"]
        self._mlx_anchor_codes = default_profile["_mlx_anchor_codes"]
        self._mlx_anchor_text_ids = default_profile["_mlx_anchor_text_ids"]
        self.ref_mel = default_profile["ref_mel"]
        # 命名音色与默认音色情绪锚点档案缓存：按需首次合成时提取说话人嵌入 / ICL 前缀并复用，
        # 模型权重全程只加载一次，避免每句重提导致段内漂移。
        self._voice_profiles: dict[str, dict] = {}
        self._emotion_profiles: dict[tuple[str, str], dict] = {}

    def _build_voice_profile(
        self,
        *,
        ref_audio: str,
        ref_text: str | None,
        lang_code: str,
        icl_anchor_audio: str | None,
        icl_anchor_text: str | None,
        xvec_prompt=None,
        mlx_spk_embed=None,
    ) -> dict:
        """为单一音色（或默认音色的某档情绪锚点）预提说话人嵌入 / ICL 前缀 / 梅尔谱。"""
        use_icl = bool(icl_anchor_audio and icl_anchor_text)
        profile: dict = {
            "ref_audio": ref_audio,
            "ref_text": ref_text,
            "lang_code": lang_code,
            "icl_anchor_audio": icl_anchor_audio,
            "icl_anchor_text": icl_anchor_text,
            "use_icl": use_icl,
            "voice_prompt": None,
            "_cuda_xvec_prompt": None,
            "_mlx_spk_embed": None,
            "_mlx_anchor_codes": None,
            "_mlx_anchor_text_ids": None,
            "ref_mel": None,
        }
        if self.kind == "qwen3_tts_cuda":
            # **说话人嵌入只提一次，全程复用。** 2026-09-11 人耳验收抓出：
            # 每句各自提特征会让段内音色漂移（听感是「同一段里像换了好几个人」）。
            # 2026-11-20 升级：配置了同语种中文黄金锚点（icl_anchor_audio/text）时，
            # 走 ICL 声学前缀锁定响度/贴耳度/语速，同时把 ref_spk_embedding 显式钉回 ref_audio。
            if xvec_prompt is None:
                xvec_prompt = self.model.create_voice_clone_prompt(
                    ref_audio=ref_audio, x_vector_only_mode=True
                )
            profile["_cuda_xvec_prompt"] = xvec_prompt
            if use_icl:
                icl_prompt = self.model.create_voice_clone_prompt(
                    ref_audio=icl_anchor_audio,
                    ref_text=icl_anchor_text,
                    x_vector_only_mode=False,
                )
                profile["voice_prompt"] = _pin_cuda_speaker_embedding(icl_prompt, xvec_prompt)
            else:
                profile["voice_prompt"] = xvec_prompt
        elif self.kind == "qwen3_tts" and use_icl:
            import mlx.core as mx
            from mlx_audio.utils import load_audio

            if mlx_spk_embed is None:
                ref_wav = load_audio(ref_audio, sample_rate=self.model.sample_rate)
                spk_embed = self.model.extract_speaker_embedding(ref_wav)
            else:
                spk_embed = mlx_spk_embed
            anc_wav = load_audio(icl_anchor_audio, sample_rate=self.model.sample_rate)
            if anc_wav.ndim == 1:
                anc_wav = anc_wav[None, None, :]
            elif anc_wav.ndim == 2:
                anc_wav = anc_wav[None, :]
            anchor_codes = self.model.speech_tokenizer.encode(anc_wav)
            ref_chat = f"<|im_start|>assistant\n{icl_anchor_text}<|im_end|>\n"
            anchor_text_ids = mx.array(self.model.tokenizer.encode(ref_chat))[None, 3:-2]
            mx.eval(spk_embed, anchor_codes, anchor_text_ids)
            profile["_mlx_spk_embed"] = spk_embed
            profile["_mlx_anchor_codes"] = anchor_codes
            profile["_mlx_anchor_text_ids"] = anchor_text_ids
        elif self.kind == "indextts":
            from mlx_audio.utils import load_audio
            from mlx_audio.tts.models.indextts.mel import log_mel_spectrogram

            # 参考梅尔谱每段都一样，算一次就够
            profile["ref_mel"] = log_mel_spectrogram(
                load_audio(ref_audio, sample_rate=self.model.sample_rate)
            )
        return profile

    def _get_voice_profile(
        self, voice: str | None, emo_params: dict | None = None
    ) -> dict:
        """取默认或命名音色的声学档案。

        - `voice=None` 或 `'default'`：若 `emo_params` 配有成对的 `icl_anchor_audio`/`icl_anchor_text`
          且当前引擎为 Qwen3（CUDA/MLX），按 `(anchor_audio, anchor_text)` 懒加载并缓存情绪 ICL
          档案（始终把 `ref_spk_embedding` 钉死在 `self.ref_audio`）；否则直接读实例默认字段
          （兼容裸测桩）。
        - 命名音色（如 `caocao`/`liubei`）：从 `cfg["voices"]` 取专属档案，**绝不继承默认音色的
          情绪 ICL 锚点**。
        """
        if voice is None or voice == DEFAULT_VOICE:
            if (
                isinstance(emo_params, dict)
                and getattr(self, "kind", None) in ("qwen3_tts_cuda", "qwen3_tts")
            ):
                emo_anc_audio, emo_anc_text = settings.emotion_anchor_pair("情绪", emo_params)
                if emo_anc_audio and emo_anc_text:
                    anc_path = (paths.ROOT / emo_anc_audio).resolve()
                    if not anc_path.exists():
                        raise SystemExit(f"FAIL 情绪 ICL 锚点干声不存在：{anc_path}")
                    anc_str = str(anc_path)
                    if (
                        anc_str != getattr(self, "icl_anchor_audio", None)
                        or emo_anc_text != getattr(self, "icl_anchor_text", None)
                    ):
                        emo_cache = getattr(self, "_emotion_profiles", None)
                        if emo_cache is None:
                            emo_cache = {}
                            self._emotion_profiles = emo_cache
                        cache_key = (anc_str, emo_anc_text)
                        if cache_key in emo_cache:
                            return emo_cache[cache_key]
                        profile = Engine._build_voice_profile(
                            self,
                            ref_audio=self.ref_audio,
                            ref_text=getattr(self, "ref_text", None),
                            lang_code=getattr(self, "lang_code", "auto"),
                            icl_anchor_audio=anc_str,
                            icl_anchor_text=emo_anc_text,
                            xvec_prompt=getattr(self, "_default_xvec_prompt", None),
                            mlx_spk_embed=getattr(self, "_mlx_spk_embed", None),
                        )
                        emo_cache[cache_key] = profile
                        return profile
            return {
                "ref_audio": getattr(self, "ref_audio", None),
                "ref_text": getattr(self, "ref_text", None),
                "lang_code": getattr(self, "lang_code", "auto"),
                "use_icl": bool(getattr(self, "use_icl", False)),
                "voice_prompt": getattr(self, "voice_prompt", None),
                "_mlx_spk_embed": getattr(self, "_mlx_spk_embed", None),
                "_mlx_anchor_codes": getattr(self, "_mlx_anchor_codes", None),
                "_mlx_anchor_text_ids": getattr(self, "_mlx_anchor_text_ids", None),
                "ref_mel": getattr(self, "ref_mel", None),
            }
        cache = getattr(self, "_voice_profiles", None)
        if cache is None:
            cache = {}
            self._voice_profiles = cache
        if voice in cache:
            return cache[voice]

        spec = settings.resolve_voice(self.cfg, voice)
        ref_path = (paths.ROOT / spec["ref_audio"]).resolve()
        if not ref_path.exists():
            raise SystemExit(f"FAIL 音色 '{voice}' 的参考干声不存在：{ref_path}")
        anc_audio = None
        anc_text = None
        if spec["icl_anchor_audio"] and spec["icl_anchor_text"]:
            anc_path = (paths.ROOT / spec["icl_anchor_audio"]).resolve()
            if not anc_path.exists():
                raise SystemExit(f"FAIL 音色 '{voice}' 的 ICL 锚点干声不存在：{anc_path}")
            anc_audio = str(anc_path)
            anc_text = spec["icl_anchor_text"]

        profile = Engine._build_voice_profile(
            self,
            ref_audio=str(ref_path),
            ref_text=spec["ref_text"],
            lang_code=spec["lang_code"],
            icl_anchor_audio=anc_audio,
            icl_anchor_text=anc_text,
        )
        cache[voice] = profile
        return profile

    def synthesize(
        self, text: str, dest: Path, attempt: int, seed: int,
        emo_params: dict | None = None,
        voice: str | None = None,
    ) -> int:
        """生成一段并落盘，返回采样率。attempt 从 1 起，决定采样温度。

        `emo_params` 来自 voice.json 的情绪词表（架构设计 3.3）：
        - qwen3_tts / qwen3_tts_cuda（2026-12-06 接入）：默认音色下消费成对的
          `icl_anchor_audio`/`icl_anchor_text` 切换同语种黄金 ICL 声学前缀，并钉死 `ref_audio`
          原始 x-vector；缺省时沿用顶层默认锚点。非默认命名音色不继承默认情绪锚点。
        `voice` 为 None 时走默认 `ref_audio`；传命名音色名时从 `cfg["voices"]` 取对应档案。
        """
        import numpy as np
        from scipy.io import wavfile

        # **云端路径与 mlx 路径必须彻底分开**：云端没有 mlx（Apple Silicon 专有），
        # 任何无条件 import 都会让 qwen3_tts_cuda 直接 ImportError——而它正是云端
        # 唯一的引擎。2026-09-11 由 TestQwen3CudaLoader 抓出，故拆成两条独立分支。
        if self.kind == "qwen3_tts_cuda":
            audio, rate = self._synthesize_cuda(
                text, attempt, seed, voice=voice, emo_params=emo_params
            )
        else:
            audio, rate = self._synthesize_mlx(
                text, attempt, seed, voice=voice, emo_params=emo_params
            )

        audio = audio.reshape(-1)
        if not audio.size or float(np.max(np.abs(audio))) == 0.0:
            raise RuntimeError("模型产出全静音")

        dest.parent.mkdir(parents=True, exist_ok=True)
        wavfile.write(dest, rate, (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16))
        return rate

    def _synthesize_cuda(
        self,
        text: str,
        attempt: int,
        seed: int,
        voice: str | None = None,
        emo_params: dict | None = None,
    ):
        """云端 CUDA 通道（Qwen3-TTS PyTorch 版）。**不碰 mlx。**

        关键不变量：
        1. `use_icl=True`（配置了同语种中文黄金锚点或情绪覆盖锚点）走 `x_vector_only_mode=False`
           + 钉死 `ref_audio` 原始 `ref_spk_embedding`；未配置锚点时退回 `x_vector_only_mode=True`
           （绝不对日文原参考直接开中文 ICL，2026-11-20 实测 CER 40.1%）。
        2. `voice_clone_prompt`（按音色与情绪锚点预算并缓存）：同组复用同一份，避免声学漂移。
        3. `torch.manual_seed`：固定每句随机源。
        4. 主解码与子解码按 `sampling_for` / `top_p_for` / `sub_sampling_for` 显式传参，端云对齐。
        """
        import numpy as np
        import torch

        torch.manual_seed(seed)
        if torch.cuda.is_available():
            torch.cuda.manual_seed_all(seed)

        temp, top_k = sampling_for(attempt)
        top_p = top_p_for(attempt)
        sub_temp, sub_top_k, sub_top_p = sub_sampling_for(attempt)
        profile = Engine._get_voice_profile(self, voice, emo_params=emo_params)
        use_icl = bool(profile["use_icl"])
        wavs, rate = self.model.generate_voice_clone(
            text=text,
            language=settings.qwen3_language_name(profile["lang_code"]),
            voice_clone_prompt=profile["voice_prompt"],
            x_vector_only_mode=not use_icl,
            temperature=temp,
            top_k=top_k,
            top_p=top_p,
            subtalker_temperature=sub_temp,
            subtalker_top_k=sub_top_k,
            subtalker_top_p=sub_top_p,
        )
        return np.asarray(wavs[0]).reshape(-1), rate

    def _synthesize_mlx(
        self,
        text: str,
        attempt: int,
        seed: int,
        voice: str | None = None,
        emo_params: dict | None = None,
    ):
        """本地 mlx 通道（Apple Silicon，v1 一直在用）。返回 (audio, rate)。"""
        import numpy as np
        import mlx.core as mx

        mx.random.seed(seed)
        temp, top_k = sampling_for(attempt)
        top_p = top_p_for(attempt)
        sub_temp, sub_top_k, sub_top_p = sub_sampling_for(attempt)
        profile = Engine._get_voice_profile(self, voice, emo_params=emo_params)

        if self.kind == "indextts":
            audio, rate = _indextts_audio(
                self.model, profile["ref_mel"], text, temp, top_k, self.MAX_MEL_TOKENS
            )
        elif self.kind == "qwen3_tts":
            # 2026-11-20 修隐藏 bug：mlx-audio 的 codec_language_id 只认全名（"chinese"），
            # 传 ISO 码 "zh" 会静默回退到 language_id=None（nothink/auto），导致 CER 翻倍。
            lang_name = settings.qwen3_language_name(profile["lang_code"])
            if (
                profile["use_icl"]
                and profile["_mlx_anchor_codes"] is not None
            ):
                audio, rate = _qwen3_mlx_icl_audio(
                    self.model,
                    text,
                    ref_codes=profile["_mlx_anchor_codes"],
                    ref_text_ids=profile["_mlx_anchor_text_ids"],
                    speaker_embed=profile["_mlx_spk_embed"],
                    lang_code=lang_name,
                    temp=temp,
                    top_k=top_k,
                    top_p=top_p,
                    sub_temp=sub_temp,
                    sub_top_k=sub_top_k,
                    sub_top_p=sub_top_p,
                    max_tokens=self.MAX_MEL_TOKENS,
                )
            else:
                kwargs: dict = {
                    "text": text,
                    "ref_audio": profile["ref_audio"],
                    "lang_code": lang_name,
                    "temperature": temp,
                    "top_k": top_k,
                    "top_p": top_p,
                }
                chunks, rate = [], None
                for r in self.model.generate(**kwargs):
                    chunks.append(np.asarray(r.audio, dtype=np.float32).reshape(-1))
                    rate = r.sample_rate
                if not chunks:
                    raise RuntimeError("模型没有产出任何音频")
                audio = np.concatenate(chunks)
        else:
            kwargs: dict = {"text": text, "ref_audio": profile["ref_audio"]}
            if profile["ref_text"] is not None:
                kwargs["ref_text"] = profile["ref_text"]
            # generate 是生成器：长文本会分块 yield，只取最后一块会丢音频
            chunks, rate = [], None
            for r in self.model.generate(**kwargs):
                chunks.append(np.asarray(r.audio, dtype=np.float32).reshape(-1))
                rate = r.sample_rate
            if not chunks:
                raise RuntimeError("模型没有产出任何音频")
            audio = np.concatenate(chunks)

        return audio, rate

_REAL_ENGINE_CLS = Engine

def create_engine(cfg: dict):
    """创建推理引擎：本地 MLX 路径且未禁用守护时优先走短保活守护代理，失败自动回退本地直跑。

    若调用方（如单元测试）已 monkeypatch `tts.Engine`，直接尊重测试桩、不拉起外部守护进程。
    """
    if Engine is not _REAL_ENGINE_CLS:
        return Engine(cfg)
    return tts_daemon.create_engine_or_proxy(cfg, direct_factory=Engine)

def sampling_for(attempt: int) -> tuple[float, int]:
    """第 attempt 次（从 1 起）合成的主解码 (temperature, top_k)。本地 mlx 与云端 CUDA 共用。

    超出阶梯长度的重试停在最冷一档，不越界。
    """
    if attempt < 1:
        raise ValueError(f"attempt 从 1 起，收到 {attempt}")
    return Engine.SAMPLING[min(attempt, len(Engine.SAMPLING)) - 1]

def top_p_for(attempt: int) -> float:
    """第 attempt 次（从 1 起）合成的主解码 top_p。本地 mlx 与云端 CUDA 共用。"""
    if attempt < 1:
        raise ValueError(f"attempt 从 1 起，收到 {attempt}")
    return Engine.TOP_P[min(attempt, len(Engine.TOP_P)) - 1]

def sub_sampling_for(attempt: int) -> tuple[float, int, float]:
    """第 attempt 次（从 1 起）合成的子解码 (sub_temperature, sub_top_k, sub_top_p)。

    2026-12-06 S1 甜点实测：子解码温和降温（0.65/28/p0.90 → 0.55/22/p0.88 → 0.45/16/p0.85）
    锁住音色与响度纹理，同时严守 >=0.40 下限（0.1 会导致码本塌缩、主解码丢 EOS 死循环）。
    """
    if attempt < 1:
        raise ValueError(f"attempt 从 1 起，收到 {attempt}")
    idx = min(attempt, len(Engine.SUB_SAMPLING)) - 1
    sub_t, sub_k = Engine.SUB_SAMPLING[idx]
    sub_top_p = Engine.SUB_TOP_P[min(attempt, len(Engine.SUB_TOP_P)) - 1]
    return sub_t, sub_k, sub_top_p

def seed_for(engine: Engine, seg: settings.Segment, seed_override: int | None,
              attempt: int) -> int:
    """这一次 attempt 用哪个种子（纯函数）。

    三种情形，判据不一样：

    | 情形 | 种子 | 为什么 |
    |---|---|---|
    | 钉了种子（段级/句级） | 恒为钉值 | 钉值是人对这一段的指定，重试不能偷偷换掉 |
    | 没钉，首次（attempt=1） | `seed_offset` | **同段各句一个种子**：拆句后逐句合成，
      若每句派生不同种子，段内会出现音色与语速断层（2026-09-13 c869b1f 的初衷） |
    | 没钉，重试 | `attempt*1000 + 段号 + seed_offset` | 重试若还用首次那只种子，三次采到的是同一份
      音频，「重试」就是摆设——而重试的用途正是换一次采样看能不能过质检 |

    最后一条是 2026-09-13 补回来的回退：c869b1f 把基准当 override 往下传，
    于是逐句段的三次重试都用了同一个种子，重试机制被静默地关掉了（拆句段恰恰
    是最需要重试的长段）。
    """
    pinned = seed_override if seed_override is not None else \
        getattr(engine, "segment_seeds", {}).get(str(seg.label))
    if pinned is not None:
        return pinned
    off = getattr(engine, "seed_offset", 0)
    return off if attempt == 1 else attempt * 1000 + seg.index + off
