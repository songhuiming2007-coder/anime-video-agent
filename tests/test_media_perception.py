"""原生多模态看短片与听音频（M1 / ADR-0034）纯函数与真实 I/O 边界单测。

纪律：不 mock ffmpeg / ffprobe 或模型推理；使用真实 `ffmpeg` 在 `tmp_path` 合成极小测试媒体文件，
并针对读域白名单、软链逃逸、时长/体积上限、窗口裁剪与临时清理、无能力模型诚实拒发、
请求时纯投影（历史零 base64）、新鲜度 sha 校验与四家线协议序列化逐项验收。
"""

from __future__ import annotations

import base64
import copy
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from pipeline.agent import llm as llm_mod
from pipeline.agent import media, media_caps, vision
from pipeline.agent.llm import LLMConfig, LLMError, STEER_KEY, _WRAPUP_KEY, run_tool_loop
from pipeline.agent.session import presentation, review_tool_call
from pipeline.agent.tools import ToolContext, execute_tool
from tests.test_agent_loop import Script as LoopScript
from tests.test_agent_loop import build_control, make_agent_root


@pytest.fixture(autouse=True)
def _fresh_media_caches():
    media._CACHE.clear()
    vision._CACHE.clear()
    yield
    media._CACHE.clear()
    vision._CACHE.clear()


def _make_mp4(
    path: Path,
    *,
    duration_s: float = 3.0,
    with_audio: bool = True,
    color: str = "red",
    size: str = "160x90",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c={color}:s={size}:d={duration_s}:r=12",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=16000:duration={duration_s}"]
    cmd += [
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "32", "-pix_fmt", "yuv420p",
    ]
    if with_audio:
        cmd += ["-c:a", "aac", "-b:a", "48k"]
    cmd += ["-movflags", "+faststart", str(path)]
    subprocess.run(cmd, check=True)
    return path


def _make_wav(path: Path, *, duration_s: float = 3.0, freq: int = 440) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=16000:duration={duration_s}",
            "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
            str(path),
        ],
        check=True,
    )
    return path


def _make_mp3(path: Path, *, duration_s: float = 2.0, freq: int = 660) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=24000:duration={duration_s}",
            "-ac", "1", "-ar", "24000", "-c:a", "libmp3lame", "-b:a", "64k",
            str(path),
        ],
        check=True,
    )
    return path


def _make_png(path: Path, color: str = "#ff0000") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (120, 80), color).save(path, "PNG")
    return path


@pytest.fixture(scope="module")
def sample_media_templates(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """模块级复用真实 ffmpeg 合成模板，避免每个用例重复编码拖慢回归。"""
    base = tmp_path_factory.mktemp("m1_media_templates")
    return {
        "mp4_3s": _make_mp4(base / "av_3s.mp4", duration_s=3.0, with_audio=True, color="red"),
        "mp4_3s_blue": _make_mp4(base / "av_3s_blue.mp4", duration_s=3.0, with_audio=True, color="blue"),
        "mp4_silent_2s": _make_mp4(base / "silent_2s.mp4", duration_s=2.0, with_audio=False, color="green"),
        "wav_3s": _make_wav(base / "tone_3s.wav", duration_s=3.0, freq=440),
        "wav_32s": _make_wav(base / "long_32s.wav", duration_s=32.0, freq=520),
        "mp3_2s": _make_mp3(base / "bgm_2s.mp3", duration_s=2.0, freq=660),
    }


def _copy_tpl(tpl: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(tpl.read_bytes())
    return dest


@pytest.fixture
def ep_repo(tmp_path: Path, sample_media_templates: dict[str, Path]) -> tuple[Path, Path]:
    repo = make_agent_root(tmp_path / "repo", "https://generativelanguage.googleapis.com/v1beta")
    ep = repo / "data" / "episodes" / "2026-12-21-demo"
    _copy_tpl(sample_media_templates["mp4_3s"], ep / "motion" / "_scratch" / "splice-seg1.mp4")
    _copy_tpl(sample_media_templates["mp4_silent_2s"], ep / "patch_assets" / "intro-motion.mp4")
    _copy_tpl(sample_media_templates["wav_3s"], ep / "motion" / "_scratch" / "clip.wav")
    _copy_tpl(sample_media_templates["wav_32s"], ep / "motion" / "_scratch" / "long.wav")
    _copy_tpl(sample_media_templates["mp3_2s"], repo / "data" / "library" / "bgm" / "main-theme.mp3")
    _copy_tpl(sample_media_templates["wav_3s"], repo / "data" / "library" / "bgm" / "cue.wav")
    return repo, ep


def _ctx(repo: Path, ep: Path | None, **kw: Any) -> ToolContext:
    return ToolContext(scope="creative", root=repo, episode_dir=ep, **kw)


def _inspect(repo: Path, ep: Path | None, args: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return execute_tool("inspect_media", args, _ctx(repo, ep, **kw))


def _media_parts(message: dict[str, Any]) -> list[dict[str, Any]]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [p for p in content if isinstance(p, dict) and p.get("type") == media.MEDIA_PART_TYPE]


def _texts(message: dict[str, Any]) -> str:
    content = message.get("content")
    if not isinstance(content, list):
        return str(content or "")
    return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")


# ---------------------------------------------------------------------------
# 1. 能力矩阵（media_caps）：保守默认 False + 原生白名单 + 协议硬界
# ---------------------------------------------------------------------------


def test_media_caps_google_native_gemini_verified_matrix() -> None:
    official_google_targets = (
        ("google-generative-ai", "https://generativelanguage.googleapis.com/v1beta"),
        ("google-generative-ai", "https://generativelanguage.googleapis.com:443/v1beta"),
        ("google-generative-ai", ""),
        ("google-vertex", "https://aiplatform.googleapis.com/v1"),
        ("google-vertex", "https://us-central1-aiplatform.googleapis.com/v1"),
        ("google-vertex", "https://us-central1.aiplatform.googleapis.com/v1"),
        ("google-vertex", "https://aiplatform.googleapis.com:443/v1"),
        ("google-vertex", ""),
    )
    for proto, base_url in official_google_targets:
        for model in (
            "gemini-2.5-pro",
            "gemini-2.5-flash",
            "gemini-3.5-flash",
            "gemini-3.8-flash-high",
            "gemini-4-pro",
            "gemini-flash-latest",
        ):
            cfg = LLMConfig(
                base_url=base_url,
                model=model,
                api_key="k",
                api_protocol=proto,
            )
            assert media_caps.supports_video(cfg, "reasoning") is True, (proto, base_url, model)
            assert media_caps.supports_audio(cfg, "reasoning") is True, (proto, base_url, model)
            assert media_caps.check_media_capability(cfg, "reasoning", "video", mime_type="video/mp4").supported
            assert media_caps.check_media_capability(cfg, "reasoning", "audio", mime_type="audio/flac").supported

        # 非视听模型（含 Vertex 上的 Claude / embedding / imagen / flash-image / gemini-1.0）保守拒绝
        for bad_model in (
            "gemini-1.0-pro",
            "text-embedding-004",
            "imagen-3.0-generate-002",
            "gemini-3.1-flash-image",
            "claude-sonnet-4-6",
        ):
            cfg_bad = LLMConfig(
                base_url=base_url,
                model=bad_model,
                api_key="k",
                api_protocol=proto,
            )
            assert media_caps.supports_video(cfg_bad, "reasoning") is False, (proto, base_url, bad_model)
            assert media_caps.supports_audio(cfg_bad, "reasoning") is False, (proto, base_url, bad_model)


def test_media_caps_rejects_unverified_google_proxy_and_nonstandard_ports() -> None:
    # Google 原生协议指向本地/第三方反代、非 HTTPS、非标准端口或错配域名时，默认双 False（绝不盲信协议名）
    for proto, bad_url in (
        ("google-generative-ai", "http://127.0.0.1:8317"),
        ("google-generative-ai", "http://127.0.0.1:8317/v1beta"),
        ("google-generative-ai", "https://proxy.example.org/v1beta"),
        ("google-generative-ai", "http://generativelanguage.googleapis.com/v1beta"),
        ("google-generative-ai", "https://generativelanguage.googleapis.com:8443/v1beta"),
        ("google-generative-ai", "https://user@generativelanguage.googleapis.com/v1beta"),
        ("google-generative-ai", "https://generativelanguage.googleapis.com:99999/v1beta"),
        ("google-generative-ai", "https://aiplatform.googleapis.com/v1"),
        ("google-vertex", "http://127.0.0.1:8317"),
        ("google-vertex", "https://proxy.example.org/v1"),
        ("google-vertex", "http://aiplatform.googleapis.com/v1"),
        ("google-vertex", "https://aiplatform.googleapis.com:8443/v1"),
        ("google-vertex", "https://generativelanguage.googleapis.com/v1beta"),
        ("google-vertex", "https://us-central1-aiplatform.googleapis.com.evil.com/v1"),
    ):
        cfg = LLMConfig(
            base_url=bad_url,
            model="gemini-2.5-pro",
            api_key="k",
            api_protocol=proto,
        )
        assert media_caps.supports_video(cfg, "reasoning") is False, (proto, bad_url)
        assert media_caps.supports_audio(cfg, "reasoning") is False, (proto, bad_url)

    # 显式通过 extra_config opt-in 的自定义 Google 反代允许放行
    opt_in_google = LLMConfig(
        base_url="http://127.0.0.1:8317/v1beta",
        model="gemini-2.5-pro",
        api_key="k",
        api_protocol="google-generative-ai",
        extra_config={"media_supports_video": "true", "media_supports_audio": "true"},
    )
    assert media_caps.supports_video(opt_in_google, "reasoning") is True
    assert media_caps.supports_audio(opt_in_google, "reasoning") is True

    # OpenAI 官方端点拒绝非标准端口、userinfo 与非法端口，仅允许标准 443
    for bad_oai_url in (
        "https://api.openai.com:8443/v1",
        "https://user:pass@api.openai.com/v1",
        "https://api.openai.com:99999/v1",
    ):
        cfg_bad_oai = LLMConfig(
            base_url=bad_oai_url,
            model="gpt-4o-audio-preview",
            api_key="k",
            api_protocol="openai-completions",
            provider="openai",
        )
        assert media_caps.supports_audio(cfg_bad_oai) is False, bad_oai_url

    cfg_oai_443 = LLMConfig(
        base_url="https://api.openai.com:443/v1",
        model="gpt-4o-audio-preview",
        api_key="k",
        api_protocol="openai-completions",
        provider="openai",
    )
    assert media_caps.supports_audio(cfg_oai_443) is True


def test_media_caps_conservative_default_false_for_proxies_and_other_protocols() -> None:
    # 关键防线：即使模型名叫 gemini-2.5-pro，走任意 OpenAI 兼容反代时绝不假定支持视频或音频
    proxy_gemini = LLMConfig(
        base_url="http://127.0.0.1:8317/v1",
        model="gemini-2.5-pro",
        api_key="k",
        api_protocol="openai-completions",
    )
    assert media_caps.supports_video(proxy_gemini) is False
    assert media_caps.supports_audio(proxy_gemini) is False

    # 标准 gpt-4o（非 audio-preview）默认双 False
    gpt4o = LLMConfig(
        base_url="https://api.openai.com/v1",
        model="gpt-4o",
        api_key="k",
        api_protocol="openai-completions",
        provider="openai",
    )
    assert media_caps.supports_video(gpt4o) is False
    assert media_caps.supports_audio(gpt4o) is False

    # OpenAI 官方 audio-preview 仅支持 wav/mp3 音频，绝不支持视频或 flac
    oai_audio = LLMConfig(
        base_url="https://api.openai.com/v1",
        model="gpt-4o-audio-preview",
        api_key="k",
        api_protocol="openai-completions",
        provider="openai",
    )
    assert media_caps.supports_video(oai_audio) is False
    assert media_caps.supports_audio(oai_audio) is True
    assert media_caps.check_media_capability(oai_audio, None, "audio", mime_type="audio/wav").supported
    assert media_caps.check_media_capability(oai_audio, None, "audio", mime_type="audio/mpeg").supported
    assert not media_caps.check_media_capability(oai_audio, None, "audio", mime_type="audio/flac").supported
    assert not media_caps.check_media_capability(oai_audio, None, "video", mime_type="video/mp4").supported

    # 第三方反代上的 gpt-4o-audio-preview 未显式 opt-in 保持 False（即便 provider="openai" 也须核验 base_url！）
    proxy_oai_audio = LLMConfig(
        base_url="https://proxy.example.org/v1",
        model="gpt-4o-audio-preview",
        api_key="k",
        api_protocol="openai-completions",
    )
    assert media_caps.supports_audio(proxy_oai_audio) is False

    proxy_oai_spoofed_provider = LLMConfig(
        base_url="http://127.0.0.1:8317/v1",
        model="gpt-4o-audio-preview",
        api_key="k",
        api_protocol="openai-completions",
        provider="openai",
    )
    assert media_caps.supports_audio(proxy_oai_spoofed_provider) is False

    http_oai_non_tls = LLMConfig(
        base_url="http://api.openai.com/v1",
        model="gpt-4o-audio-preview",
        api_key="k",
        api_protocol="openai-completions",
        provider="openai",
    )
    assert media_caps.supports_audio(http_oai_non_tls) is False

    empty_base_oai = LLMConfig(
        base_url="",
        model="gpt-4o-audio-preview",
        api_key="k",
        api_protocol="openai-completions",
        provider="openai",
    )
    assert media_caps.supports_audio(empty_base_oai) is True

    # OpenAI 协议即使显式 extra_config 也不放行视频（协议无线格式）；音频可显式 opt-in
    proxy_opt_in = LLMConfig(
        base_url="https://proxy.example.org/v1",
        model="custom-audio",
        api_key="k",
        api_protocol="openai-completions",
        extra_config={"media_supports_video": "true", "media_supports_audio": "true"},
    )
    assert media_caps.supports_video(proxy_opt_in) is False
    assert media_caps.supports_audio(proxy_opt_in) is True

    # Anthropic / Bedrock / Responses / Codex / Mistral 一律不支持（即便填 extra_config）
    for proto, model in (
        ("anthropic-messages", "claude-sonnet-4-6"),
        ("bedrock-converse-stream", "anthropic.claude-sonnet-4-6"),
        ("openai-responses", "gpt-5.4"),
        ("openai-codex-responses", "gpt-5.4"),
        ("azure-openai-responses", "gpt-5.4"),
        ("mistral-conversations", "mistral-large-latest"),
    ):
        cfg = LLMConfig(
            base_url="https://api.example.invalid",
            model=model,
            api_key="k",
            api_protocol=proto,
            extra_config={"media_supports_video": "true", "media_supports_audio": "true"},
        )
        assert media_caps.supports_video(cfg) is False, proto
        assert media_caps.supports_audio(cfg) is False, proto
        dec = media_caps.check_media_capability(cfg, None, "video", mime_type="video/mp4")
        assert not dec.supported and proto in dec.reason and model in dec.reason


# ---------------------------------------------------------------------------
# 2. 纯函数窗口规划与 ffprobe 解析
# ---------------------------------------------------------------------------


def test_plan_media_window_contracts() -> None:
    # 短片省略 start/duration → 全段不裁
    w_full = media.plan_media_window(12.5)
    assert (w_full.start_s, w_full.duration_s, w_full.end_s, w_full.is_subwindow) == (0.0, 12.5, 12.5, False)

    # 短片显式裁子窗
    w_sub = media.plan_media_window(12.5, start=2.0, duration=4.0)
    assert (w_sub.start_s, w_sub.duration_s, w_sub.end_s, w_sub.is_subwindow) == (2.0, 4.0, 6.0, True)

    # 超 30 秒文件未同时传 start 与 duration → 硬拒
    with pytest.raises(ValueError, match="超过单次上限 30s"):
        media.plan_media_window(45.0)
    with pytest.raises(ValueError, match="超过单次上限 30s"):
        media.plan_media_window(45.0, duration=10.0)
    with pytest.raises(ValueError, match="超过单次上限 30s"):
        media.plan_media_window(45.0, start=5.0)

    # 超 30 秒文件传合法窗口 → 放行并标记 is_subwindow=True
    w_long = media.plan_media_window(120.0, start=40.0, duration=15.0)
    assert (w_long.start_s, w_long.duration_s, w_long.end_s, w_long.is_subwindow) == (40.0, 15.0, 55.0, True)

    # 超出 30 秒 duration / 负 start / 越界 start / bool / 过短 → 硬拒
    with pytest.raises(ValueError, match="超过上限 30s"):
        media.plan_media_window(60.0, start=0.0, duration=30.5)
    with pytest.raises(ValueError, match="负数"):
        media.plan_media_window(10.0, start=-1.0, duration=3.0)
    with pytest.raises(ValueError, match="超出文件总时长"):
        media.plan_media_window(10.0, start=10.0, duration=2.0)
    with pytest.raises(ValueError, match="有限数字"):
        media.plan_media_window(10.0, start=True, duration=2.0)
    with pytest.raises(ValueError, match="过短"):
        media.plan_media_window(10.0, start=0.0, duration=0.05)


def test_parse_ffprobe_payload_rejects_attached_pic_and_corrupt_streams() -> None:
    attached_pic_only = {
        "format": {"duration": "3.0"},
        "streams": [
            {"codec_type": "video", "width": 600, "height": 600, "disposition": {"attached_pic": 1}},
            {"codec_type": "audio", "sample_rate": "44100", "channels": 2},
        ],
    }
    with pytest.raises(ValueError, match="不含有效视频流"):
        media.parse_ffprobe_payload(attached_pic_only, "video")
    p_audio = media.parse_ffprobe_payload(attached_pic_only, "audio")
    assert p_audio.kind == "audio" and p_audio.sample_rate == 44100 and p_audio.channels == 2

    with pytest.raises(ValueError, match="有效时长"):
        media.parse_ffprobe_payload({"format": {}, "streams": [{"codec_type": "audio"}]}, "audio")


# ---------------------------------------------------------------------------
# 3. 读域白名单、软链逃逸、禁区拦截与超长/超体积拒收（真实文件 + 真实 ffprobe）
# ---------------------------------------------------------------------------


def test_inspect_media_success_video_audio_and_bgm(ep_repo: tuple[Path, Path]) -> None:
    repo, ep = ep_repo

    # 当期视频（含音频）
    out_v = _inspect(repo, ep, {"path": "motion/_scratch/splice-seg1.mp4"})
    assert out_v["ok"], out_v
    rv = out_v["result"]
    assert rv["kind"] == "video" and rv["mime_type"] == "video/mp4"
    assert (rv["width"], rv["height"]) == (160, 90)
    assert rv["has_audio"] is True and rv["clipped"] is False
    assert abs(rv["duration_s"] - 3.0) < 0.2
    assert media.OUTCOME_MEDIA_KEY in rv and len(rv[media.OUTCOME_MEDIA_KEY]["sha256"]) == 64

    # 当期无声动效视频
    out_s = _inspect(repo, ep, {"path": "patch_assets/intro-motion.mp4"})
    assert out_s["ok"], out_s
    assert out_s["result"]["has_audio"] is False

    # 曲库音频（无期 idea 会话与企划会话也可用 area="bgm"）
    out_bgm = _inspect(repo, None, {"path": "main-theme.mp3", "area": "bgm"})
    assert out_bgm["ok"], out_bgm
    assert out_bgm["result"]["path"] == "data/library/bgm/main-theme.mp3"
    assert out_bgm["result"]["kind"] == "audio" and out_bgm["result"]["mime_type"] == "audio/mpeg"


@pytest.mark.parametrize("args, needle", [
    ({"path": ""}, "不能为空"),
    ({"path": "../secret.mp4"}, "不含 .."),
    ({"path": "/tmp/a.mp4"}, "不含 .."),
    ({"path": "motion/a\\b.mp4"}, "非法字符"),
    ({"path": "02-script.md"}, "只允许音视频"),
    ({"path": "03-audio/seg1.wav"}, "03-audio"),
    ({"path": "03-AUDIO/seg1.wav"}, "03-audio"),
    ({"path": "04-patch/raw.mp4"}, "04-patch"),
    ({"path": "session-trash/old.mp4"}, "session-trash"),
    ({"path": "script-sync/x.wav"}, "script-sync"),
    ({"path": "motion/nope.mp4"}, "不存在"),
    ({"path": "main-theme.mp3", "area": "unknown"}, "area 只能是"),
])
def test_inspect_media_rejects_forbidden_paths(
    ep_repo: tuple[Path, Path],
    sample_media_templates: dict[str, Path],
    args: dict[str, Any],
    needle: str,
) -> None:
    repo, ep = ep_repo
    _copy_tpl(sample_media_templates["wav_3s"], ep / "03-audio" / "seg1.wav")
    _copy_tpl(sample_media_templates["wav_3s"], ep / "03-AUDIO" / "seg1.wav")
    _copy_tpl(sample_media_templates["mp4_3s"], ep / "04-patch" / "raw.mp4")
    _copy_tpl(sample_media_templates["mp4_3s"], ep / "session-trash" / "old.mp4")
    _copy_tpl(sample_media_templates["wav_3s"], ep / "script-sync" / "x.wav")
    (ep / "02-script.md").write_text("# 稿\n", encoding="utf-8")

    out = _inspect(repo, ep, args)
    assert out["ok"] is False and needle in out["error"], out


def test_inspect_media_blocks_symlink_escapes_and_forbidden_targets(
    ep_repo: tuple[Path, Path],
    sample_media_templates: dict[str, Path],
    tmp_path: Path,
) -> None:
    repo, ep = ep_repo
    outside = _copy_tpl(sample_media_templates["mp4_3s"], tmp_path / "outside.mp4")
    (ep / "motion" / "_scratch" / "escape.mp4").symlink_to(outside)
    out1 = _inspect(repo, ep, {"path": "motion/_scratch/escape.mp4"})
    assert not out1["ok"] and "越界" in out1["error"], out1

    # 软链指向非媒体后缀
    (ep / "01-topic.md").write_text("# topic\n", encoding="utf-8")
    (ep / "motion" / "_scratch" / "fake.mp4").symlink_to(ep / "01-topic.md")
    out2 = _inspect(repo, ep, {"path": "motion/_scratch/fake.mp4"})
    assert not out2["ok"] and "只允许音视频" in out2["error"], out2

    # 软链指向硬排除目录 03-audio / 04-patch
    _copy_tpl(sample_media_templates["wav_3s"], ep / "03-audio" / "seg1.wav")
    (ep / "motion" / "_scratch" / "sneaky.wav").symlink_to(ep / "03-audio" / "seg1.wav")
    out3 = _inspect(repo, ep, {"path": "motion/_scratch/sneaky.wav"})
    assert not out3["ok"] and "03-audio" in out3["error"], out3

    # bgm 域拒绝软链逃逸 & 拒绝视频后缀
    outside_wav = _copy_tpl(sample_media_templates["wav_3s"], tmp_path / "ext.wav")
    (repo / "data" / "library" / "bgm" / "escape.wav").symlink_to(outside_wav)
    out4 = _inspect(repo, ep, {"path": "escape.wav", "area": "bgm"})
    assert not out4["ok"] and "越界" in out4["error"], out4

    _copy_tpl(sample_media_templates["mp4_3s"], repo / "data" / "library" / "bgm" / "clip.mp4")
    out5 = _inspect(repo, ep, {"path": "clip.mp4", "area": "bgm"})
    assert not out5["ok"] and "只允许音频" in out5["error"], out5


def test_inspect_media_episode_session_guards_and_over_duration_and_size_caps(
    ep_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, ep = ep_repo

    # 无期会话与企划会话访问 area=episode 均拒绝
    assert not _inspect(repo, None, {"path": "motion/_scratch/splice-seg1.mp4"})["ok"]
    out_proj = _inspect(repo, ep, {"path": "motion/_scratch/splice-seg1.mp4"}, session_kind="project")
    assert not out_proj["ok"] and "企划会话里不做" in out_proj["error"]

    # 真实 32s WAV 不传窗口被硬拒；传 start/duration 窗口放行
    out_long = _inspect(repo, ep, {"path": "motion/_scratch/long.wav"})
    assert not out_long["ok"] and "超过单次上限 30s" in out_long["error"], out_long

    out_win = _inspect(repo, ep, {"path": "motion/_scratch/long.wav", "start": 5.0, "duration": 2.0})
    assert out_win["ok"], out_win
    assert out_win["result"]["clipped"] is True and out_win["result"]["duration_s"] == 2.0

    # 损坏非媒体字节伪装为 .mp4 被真实 ffprobe 拦截
    (ep / "motion" / "_scratch" / "corrupt.mp4").write_bytes(b"not a valid mp4 stream")
    out_bad = _inspect(repo, ep, {"path": "motion/_scratch/corrupt.mp4"})
    assert not out_bad["ok"] and ("打不开" in out_bad["error"] or "损坏" in out_bad["error"]), out_bad

    # 超出源文件字节上限拦截
    monkeypatch.setattr(media, "MAX_FILE_BYTES", 100)
    out_big = _inspect(repo, ep, {"path": "motion/_scratch/splice-seg1.mp4"})
    assert not out_big["ok"] and "超过源文件上限" in out_big["error"], out_big


# ---------------------------------------------------------------------------
# 4. 真实 ffmpeg 窗口裁剪 + 临时目录确定性清理
# ---------------------------------------------------------------------------


def test_clip_media_to_bytes_real_ffmpeg_and_temp_cleanup(ep_repo: tuple[Path, Path], tmp_path: Path) -> None:
    _, ep = ep_repo
    tmp_root = Path(tempfile.gettempdir())
    before_dirs = {p.name for p in tmp_root.glob("ava-media-clip-*")}

    # 裁剪带音视频 1.5s 窗口
    mp4_bytes, mp4_mime = media.clip_media_to_bytes(
        ep / "motion" / "_scratch" / "splice-seg1.mp4",
        kind="video",
        mime_type="video/mp4",
        start_s=1.0,
        duration_s=1.5,
    )
    assert mp4_mime == "video/mp4" and len(mp4_bytes) > 500
    check_mp4 = tmp_path / "clipped.mp4"
    check_mp4.write_bytes(mp4_bytes)
    p_v = media.probe_media_file(check_mp4, "video")
    assert 1.1 <= p_v.duration_s <= 1.9 and p_v.has_audio is True

    # 裁剪无声动效视频（0:a? 不可因缺音轨报错）
    silent_bytes, silent_mime = media.clip_media_to_bytes(
        ep / "patch_assets" / "intro-motion.mp4",
        kind="video",
        mime_type="video/mp4",
        start_s=0.5,
        duration_s=1.0,
    )
    assert silent_mime == "video/mp4" and len(silent_bytes) > 200
    check_s = tmp_path / "clipped_silent.mp4"
    check_s.write_bytes(silent_bytes)
    p_s = media.probe_media_file(check_s, "video")
    assert 0.7 <= p_s.duration_s <= 1.3 and p_s.has_audio is False

    # 裁剪 32s 长音频的 2.0s 窗口
    wav_bytes, wav_mime = media.clip_media_to_bytes(
        ep / "motion" / "_scratch" / "long.wav",
        kind="audio",
        mime_type="audio/wav",
        start_s=10.0,
        duration_s=2.0,
    )
    assert wav_mime == "audio/wav" and len(wav_bytes) > 1000
    check_w = tmp_path / "clipped.wav"
    check_w.write_bytes(wav_bytes)
    p_w = media.probe_media_file(check_w, "audio")
    assert 1.8 <= p_w.duration_s <= 2.2

    # 裁剪后超出单次内联字节上限 → 显式抛错，且临时目录仍清理干净
    with pytest.raises(ValueError, match="超过单次传输上限"):
        media.clip_media_to_bytes(
            ep / "motion" / "_scratch" / "long.wav",
            kind="audio",
            mime_type="audio/wav",
            start_s=0.0,
            duration_s=2.0,
            max_bytes=128,
        )

    after_dirs = {p.name for p in tmp_root.glob("ava-media-clip-*")}
    assert after_dirs == before_dirs, f"存在泄漏的临时裁剪目录: {after_dirs - before_dirs}"


# ---------------------------------------------------------------------------
# 5. 请求时纯投影（attach_media）、历史洁净、新鲜度校验与看图混用
# ---------------------------------------------------------------------------


def _call_media(*ids: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": cid, "type": "function", "function": {"name": "inspect_media", "arguments": "{}"}}
            for cid in ids
        ],
    }


def _seen_media(repo: Path, ep: Path, call_id: str, args: dict[str, Any]) -> dict[str, Any]:
    return llm_mod._tool_message({"id": call_id}, _inspect(repo, ep, args))


def test_attach_media_pure_projection_history_purity_cap_and_freshness(
    ep_repo: tuple[Path, Path],
    sample_media_templates: dict[str, Path],
) -> None:
    repo, ep = ep_repo

    # 无媒体原样返回同一对象
    plain = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}]
    assert media.attach_media(plain) is plain

    # tool_message 剥离 _media 到 MEDIA_KEY，不 mutate 入参
    raw_out = _inspect(repo, ep, {"path": "motion/_scratch/splice-seg1.mp4"})
    tmsg = llm_mod._tool_message({"id": "m1"}, raw_out)
    assert media.OUTCOME_MEDIA_KEY not in tmsg["content"] and "abs_path" not in tmsg["content"]
    assert media.OUTCOME_MEDIA_KEY in raw_out["result"]
    assert tmsg[media.MEDIA_KEY]["kind"] == "video"

    # 纯投影不改原 messages，base64 不进原历史，wire_messages 剥除 MEDIA_KEY
    msgs = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "帮我看下连切"},
        _call_media("m1"),
        tmsg,
    ]
    before = copy.deepcopy(msgs)
    projected = media.attach_media(msgs)
    assert msgs == before
    assert "base64" not in json.dumps(msgs, ensure_ascii=False)
    assert [m["role"] for m in projected] == ["system", "user", "assistant", "tool", "user"]
    mparts = _media_parts(projected[-1])
    assert len(mparts) == 1 and mparts[0]["kind"] == "video" and mparts[0]["mime_type"] == "video/mp4"
    assert len(base64.b64decode(mparts[0]["data"])) > 1000
    wired = llm_mod._wire_messages(projected, "reasoning")
    assert all(media.MEDIA_KEY not in m for m in wired)

    # 跨回合不附旧媒体；STEER_KEY / WRAPUP_KEY 不截断本回合
    turn2 = [*msgs, {"role": "assistant", "content": "看完了"}, {"role": "user", "content": "下一回合"}]
    assert media.attach_media(turn2) is turn2
    with_steer = [*msgs, {"role": "user", "content": "补充一句", STEER_KEY: True}, {"role": "user", "content": "收尾", _WRAPUP_KEY: True}]
    proj_steer = media.attach_media(with_steer)
    assert len(_media_parts(proj_steer[4])) == 1

    # 单批最多 2 段：同一工具批并发看 3 段时第 1 段省略、后 2 段附上
    msgs3 = [
        {"role": "user", "content": "看三段"},
        _call_media("a", "b", "c"),
        _seen_media(repo, ep, "a", {"path": "motion/_scratch/splice-seg1.mp4"}),
        _seen_media(repo, ep, "b", {"path": "patch_assets/intro-motion.mp4"}),
        _seen_media(repo, ep, "c", {"path": "motion/_scratch/clip.wav"}),
    ]
    assert media.count_turn_media(msgs3) == media.MAX_MEDIA_PER_TURN
    proj3 = media.attach_media(msgs3)
    host_msgs = [m for m in proj3 if m.get("role") == "user" and isinstance(m.get("content"), list)]
    assert len(host_msgs) == 1
    assert len(_media_parts(host_msgs[0])) == media.MAX_MEDIA_PER_TURN
    assert "已省略" in _texts(host_msgs[0])

    # D186：紧邻步挂载——同回合后续走非媒体工具或新一批 inspect_media 时绝不重复重传先前视频
    after_other_tool = [
        *msgs,
        {"role": "assistant", "content": None, "tool_calls": [{"id": "t_stat", "type": "function", "function": {"name": "read_status", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t_stat", "content": "{\"ok\": true}"},
    ]
    assert media.has_turn_media(after_other_tool) is False
    assert media.attach_media(after_other_tool) is after_other_tool

    next_media_step = [
        *msgs,
        _call_media("m2"),
        _seen_media(repo, ep, "m2", {"path": "patch_assets/intro-motion.mp4"}),
    ]
    assert media.count_turn_media(next_media_step) == 1
    proj_next = media.attach_media(next_media_step)
    host_next = [m for m in proj_next if m.get("role") == "user" and isinstance(m.get("content"), list)]
    assert len(host_next) == 1 and len(_media_parts(host_next[0])) == 1
    assert "intro-motion.mp4" in _texts(host_next[0]) and "splice-seg1.mp4" not in _texts(host_next[0])

    # 文件在查看之后被覆盖或删除（即使缓存已预热）→ 绝不发旧媒体
    _copy_tpl(sample_media_templates["mp4_3s_blue"], ep / "motion" / "_scratch" / "splice-seg1.mp4")
    stale_proj = media.attach_media(msgs)
    assert not _media_parts(stale_proj[-1]) and "文件变了或不在了" in _texts(stale_proj[-1])
    (ep / "motion" / "_scratch" / "splice-seg1.mp4").unlink()
    missing_proj = media.attach_media(msgs)
    assert not _media_parts(missing_proj[-1]) and "文件变了或不在了" in _texts(missing_proj[-1])


def test_attach_media_coexists_with_attach_images_same_turn(ep_repo: tuple[Path, Path]) -> None:
    """同一工具批与同回合连续批次混用 view_image + inspect_media，两者均正确挂载且不误判回合边界。"""
    repo, ep = ep_repo
    _make_png(ep / "07-cover" / "seams.png")
    img_msg = llm_mod._tool_message({"id": "v1"}, execute_tool("view_image", {"path": "07-cover/seams.png"}, _ctx(repo, ep)))
    med_msg = _seen_media(repo, ep, "m1", {"path": "motion/_scratch/splice-seg1.mp4"})

    same_batch = [
        {"role": "user", "content": "同时看接缝图和连切视频"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "v1", "type": "function", "function": {"name": "view_image", "arguments": "{}"}},
                {"id": "m1", "type": "function", "function": {"name": "inspect_media", "arguments": "{}"}},
            ],
        },
        img_msg,
        med_msg,
    ]
    projected = media.attach_media(vision.attach_images(same_batch))
    host_users = [m for m in projected if m.get("role") == "user" and isinstance(m.get("content"), list)]
    img_cnt = sum(1 for m in host_users for p in m["content"] if p.get("type") == "image_url")
    med_cnt = sum(len(_media_parts(m)) for m in host_users)
    assert img_cnt == 1 and med_cnt == 1

    # 批次 1 看图，批次 2 看视频（attach_images 在前仍不能阻断 media 找真实人类回合起点）
    two_batches = [
        {"role": "user", "content": "先看图再看片"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "v1", "type": "function", "function": {"name": "view_image", "arguments": "{}"}}]},
        img_msg,
        _call_media("m1"),
        med_msg,
    ]
    projected2 = media.attach_media(vision.attach_images(two_batches))
    host_users2 = [m for m in projected2 if m.get("role") == "user" and isinstance(m.get("content"), list)]
    assert sum(1 for m in host_users2 for p in m["content"] if p.get("type") == "image_url") == 1
    assert sum(len(_media_parts(m)) for m in host_users2) == 1

    # 反向组合顺序：vision.attach_images(media.attach_media(msgs)) 也须保持两者完整挂载（顺序无关）
    for combo in (same_batch, two_batches):
        rev = vision.attach_images(media.attach_media(combo))
        rev_users = [m for m in rev if m.get("role") == "user" and isinstance(m.get("content"), list)]
        assert sum(1 for m in rev_users for p in m["content"] if p.get("type") == "image_url") == 1
        assert sum(len(_media_parts(m)) for m in rev_users) == 1


# ---------------------------------------------------------------------------
# 6. 四家线协议序列化与无能力诚实拒发
# ---------------------------------------------------------------------------


def _sample_wired_with_media(kind: str, mime_type: str, raw: bytes = b"fake-bytes-123") -> list[dict[str, Any]]:
    b64 = base64.b64encode(raw).decode("ascii")
    return [
        {"role": "system", "content": "sys"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "[宿主附媒体，不是人发的消息] inspect_media 的结果："},
                {"type": media.MEDIA_PART_TYPE, "kind": kind, "mime_type": mime_type, "data": b64},
            ],
        },
    ]


def test_wire_google_serializes_video_and_audio_inline_data_and_refuses_unsupported() -> None:
    wired_v = _sample_wired_with_media("video", "video/mp4", b"MP4DATA")
    wired_a = _sample_wired_with_media("audio", "audio/wav", b"WAVDATA")

    for proto, base_url in (
        ("google-generative-ai", "https://generativelanguage.googleapis.com/v1beta"),
        ("google-vertex", "https://us-central1-aiplatform.googleapis.com/v1"),
    ):
        cfg = LLMConfig(
            base_url=base_url,
            model="gemini-2.5-pro",
            api_key="k",
            api_protocol=proto,
        )
        p_v, _ = llm_mod._google_request(cfg, wired_v, None, "reasoning", None)
        parts_v = p_v["contents"][0]["parts"]
        inline_v = [p["inlineData"] for p in parts_v if "inlineData" in p]
        assert inline_v == [{"mimeType": "video/mp4", "data": base64.b64encode(b"MP4DATA").decode("ascii")}]

        p_a, _ = llm_mod._google_request(cfg, wired_a, None, "reasoning", None)
        parts_a = p_a["contents"][0]["parts"]
        inline_a = [p["inlineData"] for p in parts_a if "inlineData" in p]
        assert inline_a == [{"mimeType": "audio/wav", "data": base64.b64encode(b"WAVDATA").decode("ascii")}]

    # 不支持的 Google 模型必须显式报错（非重试）
    cfg_bad = LLMConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="gemini-1.0-pro",
        api_key="k",
        api_protocol="google-generative-ai",
    )
    with pytest.raises(LLMError) as exc_info:
        llm_mod._google_request(cfg_bad, wired_v, None, "reasoning", None)
    assert exc_info.value.retryable is False and "不支持原生视频" in str(exc_info.value)

    # 空载荷拒绝
    cfg_ok = LLMConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="gemini-2.5-flash",
        api_key="k",
        api_protocol="google-generative-ai",
    )
    with pytest.raises(LLMError, match="媒体载荷为空"):
        llm_mod._google_request(cfg_ok, _sample_wired_with_media("video", "video/mp4", b""), None, "reasoning", None)


def test_wire_openai_audio_serialization_and_honest_refusal() -> None:
    # OpenAI 官方 audio-preview 序列化 wav / mp3 为 input_audio，不 mutate 入参
    cfg_audio = LLMConfig(
        base_url="https://api.openai.com/v1",
        model="gpt-4o-audio-preview",
        api_key="k",
        api_protocol="openai-completions",
        provider="openai",
    )
    for mime, expected_fmt in (("audio/wav", "wav"), ("audio/mpeg", "mp3")):
        wired_a = _sample_wired_with_media("audio", mime, b"AUDIODATA")
        snap = copy.deepcopy(wired_a)
        payload, _ = llm_mod._completions_request(cfg_audio, wired_a, None, "reasoning", None)
        assert wired_a == snap, "不 mutate 入参"
        user_parts = payload["messages"][1]["content"]
        ia = [p for p in user_parts if isinstance(p, dict) and p.get("type") == "input_audio"]
        assert ia == [{
            "type": "input_audio",
            "input_audio": {
                "data": base64.b64encode(b"AUDIODATA").decode("ascii"),
                "format": expected_fmt,
            },
        }]

    # 同一模型拒收视频与 flac 音频
    for kind, mime in (("video", "video/mp4"), ("audio", "audio/flac")):
        with pytest.raises(LLMError) as exc_info:
            llm_mod._completions_request(cfg_audio, _sample_wired_with_media(kind, mime), None, "reasoning", None)
        assert exc_info.value.retryable is False

    # 任意 OpenAI 兼容代理（含 gemini-2.5-pro）与标准 gpt-4o 必须拒收视频与音频
    for cfg in (
        LLMConfig(base_url="http://127.0.0.1:8317/v1", model="gemini-2.5-pro", api_key="k", api_protocol="openai-completions"),
        LLMConfig(base_url="https://api.openai.com/v1", model="gpt-4o", api_key="k", api_protocol="openai-completions", provider="openai"),
    ):
        for kind, mime in (("video", "video/mp4"), ("audio", "audio/wav")):
            with pytest.raises(LLMError) as exc_info:
                llm_mod._completions_request(cfg, _sample_wired_with_media(kind, mime), None, "reasoning", None)
            assert exc_info.value.retryable is False

    # Responses / Codex 协议绝不把 media_inline 静默吞成空 input_text
    for proto in ("openai-responses", "openai-codex-responses", "azure-openai-responses"):
        cfg_r = LLMConfig(base_url="https://api.openai.com/v1", model="gpt-5.4", api_key="k", api_protocol=proto)
        for kind, mime in (("video", "video/mp4"), ("audio", "audio/wav")):
            with pytest.raises(LLMError) as exc_info:
                llm_mod._codex_request(cfg_r, _sample_wired_with_media(kind, mime), None, "reasoning", None)
            assert exc_info.value.retryable is False


def test_wire_anthropic_and_bedrock_honestly_refuse_media_inline() -> None:
    anth_cfg = LLMConfig(
        base_url="https://api.anthropic.com",
        model="claude-sonnet-4-6",
        api_key="k",
        api_protocol="anthropic-messages",
    )
    bed_cfg = LLMConfig(
        base_url="https://bedrock-runtime.us-east-1.amazonaws.com",
        model="anthropic.claude-sonnet-4-6",
        api_key="k",
        api_protocol="bedrock-converse-stream",
    )
    for kind, mime in (("video", "video/mp4"), ("audio", "audio/wav")):
        wired = _sample_wired_with_media(kind, mime)
        with pytest.raises(LLMError) as exc_a:
            llm_mod._anthropic_request(anth_cfg, wired, None, "reasoning", None)
        assert exc_a.value.retryable is False

        with pytest.raises(LLMError) as exc_b:
            llm_mod._bedrock_request(bed_cfg, wired, None, "reasoning", None)
        assert exc_b.value.retryable is False


# ---------------------------------------------------------------------------
# 7. 端到端 run_tool_loop、审批门控与桌面呈现摘要
# ---------------------------------------------------------------------------


def test_review_gate_and_presentation_for_inspect_media(ep_repo: tuple[Path, Path]) -> None:
    repo, ep = ep_repo
    verdict = review_tool_call(
        "inspect_media",
        {"path": "motion/_scratch/splice-seg1.mp4", "start": 0.5, "duration": 2.0},
        ep_dir=ep,
        scope="creative",
        root=repo,
    )
    assert verdict.action == "allow" and verdict.request is None

    summary = presentation.tool_summary(
        "inspect_media",
        {"path": "motion/_scratch/splice-seg1.mp4", "start": 0.5, "duration": 2.0},
        root=repo,
    )
    assert "motion/_scratch/splice-seg1.mp4" in summary and "0.5s+2.0s" in summary

    bgm_summary = presentation.tool_summary("inspect_media", {"path": "main-theme.mp3", "area": "bgm"}, root=repo)
    assert "[bgm]" in bgm_summary and "main-theme.mp3" in bgm_summary

    out = _inspect(repo, ep, {"path": "motion/_scratch/splice-seg1.mp4", "start": 0.5, "duration": 2.0})
    clean_out, _ = media.split_outcome(out)
    meta, _ = presentation.tool_result_preview("inspect_media", {"path": "motion/_scratch/splice-seg1.mp4"}, clean_out, root=repo)
    assert meta is not None and "视频" in meta and "160×90" in meta


def test_run_tool_loop_gemini_projects_media_and_keeps_history_and_trace_clean(
    ep_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, ep = ep_repo
    gemini_cfg = LLMConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="gemini-2.5-pro",
        api_key="sk-test",
        api_protocol="google-generative-ai",
    )
    inspect_call = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "m_call_1",
            "type": "function",
            "function": {
                "name": "inspect_media",
                "arguments": json.dumps({"path": "motion/_scratch/splice-seg1.mp4", "start": 0.5, "duration": 1.5}),
            },
        }],
    }
    script = LoopScript([inspect_call, {"role": "assistant", "content": "这段 1.5 秒连切节奏平稳。"}])
    monkeypatch.setattr(llm_mod, "chat_complete", script)

    convo: list[dict[str, Any]] = [{"role": "system", "content": "s"}, {"role": "user", "content": "检查动效连切"}]
    frames: list[dict[str, Any]] = []
    control = build_control(convo, on_trace=frames.append)
    out = run_tool_loop(
        convo,
        ctx=_ctx(repo, ep),
        config=gemini_cfg,
        control=control,
    )
    assert out["stopped"] == "done", out.get("error")
    assert len(script.requests) == 2

    second_msgs = script.requests[1]["messages"]
    assert second_msgs[-1]["role"] == "user"
    mparts = _media_parts(second_msgs[-1])
    assert len(mparts) == 1 and mparts[0]["kind"] == "video" and mparts[0]["mime_type"] == "video/mp4"
    assert len(base64.b64decode(mparts[0]["data"])) > 500

    # 会话史（即 session.jsonl 落盘体）绝不含 base64 或原始媒体字节
    dumped_convo = json.dumps(convo, ensure_ascii=False)
    assert mparts[0]["data"][:32] not in dumped_convo
    assert "media_inline" not in dumped_convo
    tool_msg = next(m for m in convo if m.get("role") == "tool")
    assert tool_msg[media.MEDIA_KEY]["path"] == "motion/_scratch/splice-seg1.mp4"
    assert tool_msg[media.MEDIA_KEY]["duration_s"] == 1.5

    # 工具帧绝不泄露私有 _media 或 abs_path
    end_frame = next(f for f in frames if f.get("phase") == "end")
    assert media.OUTCOME_MEDIA_KEY not in end_frame["content"]["result"]
    assert "abs_path" not in json.dumps(end_frame, ensure_ascii=False)


def test_run_tool_loop_unsupported_model_fails_in_tool_and_allows_fallback(
    ep_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D186 P0：不支持原生视频的模型在 inspect_media 执行期即返回 ok:false，不硬杀整回合、让模型可平滑回落。"""
    repo, ep = ep_repo
    unsupported_cfg = LLMConfig(
        base_url="https://api.openai.com/v1",
        model="gpt-4o",
        api_key="sk-test",
        api_protocol="openai-completions",
        provider="openai",
    )
    inspect_call = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "m_call_u1",
            "type": "function",
            "function": {
                "name": "inspect_media",
                "arguments": json.dumps({"path": "motion/_scratch/splice-seg1.mp4"}),
            },
        }],
    }
    script = LoopScript([inspect_call, {"role": "assistant", "content": "当前模型不支持原生视频，改用 view_image 抽帧核查。"}])
    probe_calls: list[Path] = []
    orig_probe = media.probe_media_file

    def _spy_probe(path: Path, expected_kind: str) -> media.MediaProbe:
        probe_calls.append(path)
        return orig_probe(path, expected_kind)

    monkeypatch.setattr(media, "probe_media_file", _spy_probe)
    monkeypatch.setattr(llm_mod, "chat_complete", script)

    convo: list[dict[str, Any]] = [{"role": "system", "content": "s"}, {"role": "user", "content": "看视频"}]
    control = build_control(convo)
    out = run_tool_loop(convo, ctx=_ctx(repo, ep), config=unsupported_cfg, control=control)

    assert out["stopped"] == "done", out.get("error")
    assert probe_calls == [], "模型不支持原生视频时应在 ffprobe 探测前即前置拒收"
    assert len(script.requests) == 2
    tool_msg = next(m for m in convo if m.get("role") == "tool")
    parsed = json.loads(tool_msg["content"])
    assert parsed["ok"] is False and "不支持原生视频" in parsed["error"]
    assert media.MEDIA_KEY not in tool_msg
    assert "media_inline" not in json.dumps(script.requests[1]["messages"], ensure_ascii=False)
    assert "media_inline" not in json.dumps(convo, ensure_ascii=False)


def test_run_tool_loop_preflight_still_blocks_preexisting_turn_media_on_unsupported_model(
    ep_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """纵深防线保留：若对话末尾已携带 _ava_media（例如中途切到不支持模型），发包前预检仍硬拒且零网络请求。"""
    repo, ep = ep_repo
    unsupported_cfg = LLMConfig(
        base_url="https://api.openai.com/v1",
        model="gpt-4o",
        api_key="sk-test",
        api_protocol="openai-completions",
        provider="openai",
    )
    tmsg = _seen_media(repo, ep, "m_pre", {"path": "motion/_scratch/splice-seg1.mp4"})
    script = LoopScript([{"role": "assistant", "content": "不该到达此处"}])
    monkeypatch.setattr(llm_mod, "chat_complete", script)

    convo: list[dict[str, Any]] = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "看视频"},
        _call_media("m_pre"),
        tmsg,
    ]
    control = build_control(convo)
    out = run_tool_loop(convo, ctx=_ctx(repo, ep), config=unsupported_cfg, control=control)

    assert out["stopped"] == "error"
    assert out["wrapup"] == "skipped"
    assert "不支持原生视频" in str(out.get("error") or "")
    assert len(script.requests) == 0
    assert all(_WRAPUP_KEY not in m for m in convo), "不应向 convo 写入悬空 _ava_wrapup 消息"


def test_estimate_turn_media_tokens_accounts_for_video_and_audio(ep_repo: tuple[Path, Path]) -> None:
    repo, ep = ep_repo
    msgs = [
        {"role": "user", "content": "看一段视频和一段音频"},
        _call_media("m1", "m2"),
        _seen_media(repo, ep, "m1", {"path": "motion/_scratch/splice-seg1.mp4"}),
        _seen_media(repo, ep, "m2", {"path": "motion/_scratch/clip.wav"}),
    ]
    est = media.estimate_turn_media_tokens(msgs)
    # 3s * 300 + 3s * 32 ≈ 996 tokens
    assert 900 <= est <= 1150


def test_directory_symlink_escape_and_empty_file_rejected(
    ep_repo: tuple[Path, Path],
    sample_media_templates: dict[str, Path],
    tmp_path: Path,
) -> None:
    repo, ep = ep_repo
    ext_dir = tmp_path / "external_media"
    _copy_tpl(sample_media_templates["mp4_3s"], ext_dir / "leak.mp4")
    (ep / "motion" / "ext_link").symlink_to(ext_dir)
    out = _inspect(repo, ep, {"path": "motion/ext_link/leak.mp4"})
    assert not out["ok"] and "越界" in out["error"], out

    (ep / "motion" / "_scratch" / "empty.mp4").write_bytes(b"")
    out_empty = _inspect(repo, ep, {"path": "motion/_scratch/empty.mp4"})
    assert not out_empty["ok"] and "为空" in out_empty["error"], out_empty


def test_chat_complete_e2e_wire_google_sends_inline_data_and_unsupported_zero_network(
    ep_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不 mock 线协议与 ffmpeg：经真实 chat_complete → wire_google / wire_anthropic，仅在 urlopen 边界截获请求体。"""
    import urllib.request

    repo, ep = ep_repo
    sent_payloads: list[dict[str, Any]] = []

    class _FakeResp:
        headers = {"Content-Type": "application/json"}

        def __init__(self, body: bytes) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

    def fake_urlopen(req: urllib.request.Request, timeout: float | None = None) -> _FakeResp:
        sent_payloads.append(json.loads(req.data.decode("utf-8")))
        resp = {"candidates": [{"content": {"parts": [{"text": "红绿蓝跳变"}]}, "finishReason": "STOP"}]}
        return _FakeResp(json.dumps(resp).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    tmsg = _seen_media(repo, ep, "m1", {"path": "motion/_scratch/splice-seg1.mp4"})
    msgs = [{"role": "user", "content": "看视频"}, _call_media("m1"), tmsg]
    projected = media.attach_media(msgs)

    # 1) Google 原生 Gemini 正常序列化 inlineData 并通过出网断言
    g_cfg = LLMConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="gemini-2.5-pro",
        api_key="sk-test",
        api_protocol="google-generative-ai",
    )
    reply = llm_mod.chat_complete(projected, config=g_cfg, purpose="reasoning")
    assert reply["content"] == "红绿蓝跳变"
    assert len(sent_payloads) == 1
    user_turns = [c for c in sent_payloads[0]["contents"] if c["role"] == "user"]
    inlines = [p["inlineData"] for turn in user_turns for p in turn["parts"] if "inlineData" in p]
    assert len(inlines) == 1 and inlines[0]["mimeType"] == "video/mp4"
    assert len(base64.b64decode(inlines[0]["data"])) > 1000

    # 2) 不支持的协议（Anthropic / OpenAI gpt-4o）在发包前即抛非重试 LLMError，urlopen 零调用
    sent_payloads.clear()
    for bad_cfg in (
        LLMConfig(base_url="https://api.anthropic.com", model="claude-sonnet-4-6", api_key="sk", api_protocol="anthropic-messages"),
        LLMConfig(base_url="https://api.openai.com/v1", model="gpt-4o", api_key="sk", api_protocol="openai-completions", provider="openai"),
    ):
        with pytest.raises(LLMError) as exc_info:
            llm_mod.chat_complete(projected, config=bad_cfg, purpose="reasoning")
        assert exc_info.value.retryable is False
    assert sent_payloads == [], "不支持的协议绝不发出任何网络请求"


def test_run_tool_loop_clip_oversize_raises_non_retryable_error(
    ep_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """裁剪后仍超 MAX_INLINE_BYTES 时必须显式失败（不静默降级、不盲重试）。"""
    repo, ep = ep_repo
    gemini_cfg = LLMConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="gemini-2.5-pro",
        api_key="sk-test",
        api_protocol="google-generative-ai",
    )
    inspect_call = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "m_over",
            "type": "function",
            "function": {
                "name": "inspect_media",
                "arguments": json.dumps({"path": "motion/_scratch/splice-seg1.mp4", "start": 0.0, "duration": 2.0}),
            },
        }],
    }
    script = LoopScript([inspect_call, {"role": "assistant", "content": "不该到达"}])
    monkeypatch.setattr(llm_mod, "chat_complete", script)
    monkeypatch.setattr(media, "MAX_INLINE_BYTES", 128)

    convo: list[dict[str, Any]] = [{"role": "system", "content": "s"}, {"role": "user", "content": "看片"}]
    control = build_control(convo)
    out = run_tool_loop(convo, ctx=_ctx(repo, ep), config=gemini_cfg, control=control)
    assert out["stopped"] == "error"
    assert out["wrapup"] == "skipped"
    assert "超过单次传输上限" in str(out.get("error") or "")
    assert len(script.requests) == 1
    assert all(_WRAPUP_KEY not in m for m in convo), "裁剪失败不应向 convo 写入悬空 _ava_wrapup 消息"


def test_build_clip_ffmpeg_cmd_selects_non_attached_pic_video_stream(tmp_path: Path) -> None:
    cmd = media.build_clip_ffmpeg_cmd(
        tmp_path / "in.mp4",
        tmp_path / "out.mp4",
        kind="video",
        mime_type="video/mp4",
        start_s=1.0,
        duration_s=2.0,
        ffmpeg_exe="ffmpeg",
    )
    map_vals = [cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-map"]
    assert "0:V:0" in map_vals and "0:v:0" not in map_vals
    assert "0:a?" in map_vals


def test_preflight_and_media_caps_respect_per_purpose_models_tiering(ep_repo: tuple[Path, Path]) -> None:
    repo, ep = ep_repo
    tiered_cfg = LLMConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="gemini-1.0-pro",
        models={"reasoning": "gemini-2.5-pro", "light": "gemini-1.0-pro"},
        api_key="sk-test",
        api_protocol="google-generative-ai",
    )
    assert media_caps.supports_video(tiered_cfg, "reasoning") is True
    assert media_caps.supports_video(tiered_cfg, "light") is False

    tmsg = _seen_media(repo, ep, "m1", {"path": "motion/_scratch/splice-seg1.mp4"})
    msgs = [{"role": "user", "content": "看片"}, _call_media("m1"), tmsg]
    media.preflight_check_turn_media(msgs, tiered_cfg, "reasoning", error_cls=LLMError)

    with pytest.raises(LLMError) as exc_info:
        media.preflight_check_turn_media(msgs, tiered_cfg, "light", error_cls=LLMError)
    assert exc_info.value.retryable is False
    assert exc_info.value.error_kind == media_caps.MEDIA_UNSUPPORTED_ERROR_KIND
    assert "gemini-1.0-pro" in str(exc_info.value)


def test_loop_chat_estimate_projected_tokens_and_compact_hint_include_media_delta(
    ep_repo: tuple[Path, Path],
) -> None:
    """直接验证 loop_chat.estimate_projected_tokens（无锚/精确前缀锚/老化前缀锚）与 loop._maybe_compact_before_request hint 计入媒体 delta。"""
    from pipeline.agent.compact import message_chars
    from pipeline.agent.llm import loop as loop_mod
    from pipeline.agent.llm import loop_chat, loop_state

    repo, ep = ep_repo
    gemini_cfg = LLMConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="gemini-2.5-pro",
        api_key="sk-test",
        api_protocol="google-generative-ai",
    )
    tmsg_v = _seen_media(repo, ep, "m1", {"path": "motion/_scratch/splice-seg1.mp4"})
    tmsg_plain = {k: v for k, v in tmsg_v.items() if k != media.MEDIA_KEY}
    media_tok = media.estimate_turn_media_tokens([{"role": "user", "content": "看"}, _call_media("m1"), tmsg_v])
    assert media_tok >= 850  # 3s * 300 tok/s ≈ 900

    base_prefix: list[dict[str, Any]] = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "帮我看连切"},
    ]
    aged_with_media = [*base_prefix, _call_media("m1"), tmsg_v]
    aged_without_media = [*base_prefix, _call_media("m1"), tmsg_plain]

    hints_seen: list[int | None] = []

    def spy_compact(_convo: list[dict[str, Any]], hint: int | None) -> None:
        hints_seen.append(hint)
        return None

    convo = list(aged_with_media)
    control = build_control(convo)
    control.compact = spy_compact
    state = loop_state.LoopState.create(
        convo=convo,
        context=_ctx(repo, ep),
        effective_root=repo,
        cfg=gemini_cfg,
        tools=[],
        purpose="reasoning",
        bare=False,
        control=control,
        egress_trusted=(),
    )

    # 1) 无 usage_anchor：必须把本回合媒体 token 计入预测值
    est_with = loop_chat.estimate_projected_tokens(state, aged_with_media)
    est_without = loop_chat.estimate_projected_tokens(state, aged_without_media)
    assert est_with - est_without == media_tok

    # 2) 有 usage_anchor（步骤 1 时还未看视频，步骤 2 新增 3s 视频）：精确前缀分支必须叠加 delta_media
    anchor_chars = sum(message_chars(m) for m in base_prefix)
    state.usage_anchor = (500, len(base_prefix), anchor_chars, 0)
    est_anchor_with = loop_chat.estimate_projected_tokens(state, aged_with_media)
    est_anchor_without = loop_chat.estimate_projected_tokens(state, aged_without_media)
    assert est_anchor_with - est_anchor_without == media_tok

    # 同步验证 sibling loop._maybe_compact_before_request 传给 compact 的 hint 也包含 delta_media
    hints_seen.clear()
    loop_mod._maybe_compact_before_request(state)
    assert len(hints_seen) == 1 and hints_seen[0] is not None
    assert hints_seen[0] == est_anchor_with

    # 3) 步骤 3 锚点已覆盖该视频且仅追加普通文本工具：紧邻步已卸掉该视频，必须扣除 anchor_media_tokens 避免幽灵虚高
    step3_msgs = [
        *aged_with_media,
        {"role": "assistant", "content": None, "tool_calls": [{"id": "t2", "type": "function", "function": {"name": "read_status", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t2", "content": "{\"ok\": true}"},
    ]
    step2_chars = sum(message_chars(m) for m in aged_with_media)
    state.usage_anchor = (1500, len(aged_with_media), step2_chars, 0)
    est_step3 = loop_chat.estimate_projected_tokens(state, step3_msgs)
    state.convo = list(step3_msgs)
    hints_seen.clear()
    loop_mod._maybe_compact_before_request(state)
    assert hints_seen == [est_step3]
    assert est_step3 < 1500, f"紧邻步卸掉视频后不得残留上一步媒体 token 虚高: {est_step3}"

    # 4) 老化前缀分支（prefix_chars < anchor_chars，且新增视频在锚点之后）：同样必须计入 delta_media
    state.usage_anchor = (800, len(base_prefix), anchor_chars + 400, 0)
    est_aged_with = loop_chat.estimate_projected_tokens(state, aged_with_media)
    est_aged_without = loop_chat.estimate_projected_tokens(state, aged_without_media)
    assert est_aged_with - est_aged_without == media_tok


# ---------------------------------------------------------------------------
# 8. Round-3 安全与可靠性回归：BGM 目录软链逃逸、TOCTOU/软链替换、
#    单回合总字节预算、竖屏 720p 盒缩放、同回合变脏去重释放、UTF-8 编码
# ---------------------------------------------------------------------------


def test_bgm_directory_and_parent_symlink_escape_rejected(
    tmp_path: Path,
    sample_media_templates: dict[str, Path],
) -> None:
    outside_bgm = tmp_path / "outside_bgm"
    _copy_tpl(sample_media_templates["wav_3s"], outside_bgm / "leak.wav")

    # 1) data/library/bgm 本身是指向仓外目录的软链 → 必须拒看
    repo1 = make_agent_root(tmp_path / "repo_bgm_link", "https://generativelanguage.googleapis.com/v1beta")
    (repo1 / "data" / "library").mkdir(parents=True, exist_ok=True)
    (repo1 / "data" / "library" / "bgm").symlink_to(outside_bgm)
    out1 = _inspect(repo1, None, {"path": "leak.wav", "area": "bgm"})
    assert not out1["ok"] and "越界" in out1["error"], out1

    # 2) 父目录 data/library 是指向仓外目录的软链 → 同样必须拒看
    outside_lib = tmp_path / "outside_lib"
    _copy_tpl(sample_media_templates["wav_3s"], outside_lib / "bgm" / "leak.wav")
    repo2 = make_agent_root(tmp_path / "repo_lib_link", "https://generativelanguage.googleapis.com/v1beta")
    (repo2 / "data").mkdir(parents=True, exist_ok=True)
    (repo2 / "data" / "library").symlink_to(outside_lib)
    out2 = _inspect(repo2, None, {"path": "leak.wav", "area": "bgm"})
    assert not out2["ok"] and "越界" in out2["error"], out2

    # 3) data/library/bgm 指向仓库根目录自身 → 拒看
    repo3 = make_agent_root(tmp_path / "repo_self_link", "https://generativelanguage.googleapis.com/v1beta")
    _copy_tpl(sample_media_templates["wav_3s"], repo3 / "root_leak.wav")
    (repo3 / "data" / "library").mkdir(parents=True, exist_ok=True)
    (repo3 / "data" / "library" / "bgm").symlink_to(repo3)
    out3 = _inspect(repo3, None, {"path": "root_leak.wav", "area": "bgm"})
    assert not out3["ok"] and "越界" in out3["error"], out3

    # 4) 回旋镖软链：中间父目录 data/library 逃逸到仓外后再折回仓内 → 中间段软链检查也必须拦截
    repo4 = make_agent_root(tmp_path / "repo_boomerang", "https://generativelanguage.googleapis.com/v1beta")
    real_in_repo = repo4 / "data" / "real_bgm"
    _copy_tpl(sample_media_templates["wav_3s"], real_in_repo / "track.wav")
    outside_bounce = tmp_path / "outside_bounce"
    outside_bounce.mkdir(parents=True, exist_ok=True)
    (outside_bounce / "bgm").symlink_to(real_in_repo)
    (repo4 / "data" / "library").symlink_to(outside_bounce)
    out4 = _inspect(repo4, None, {"path": "track.wav", "area": "bgm"})
    assert not out4["ok"] and "越界" in out4["error"], out4


def test_bgm_external_drive_data_symlink_supported_while_blocking_escapes(
    tmp_path: Path,
    sample_media_templates: dict[str, Path],
) -> None:
    """官方外置盘布局 `<repo>/data -> /Volumes/.../anime-video-data` 下 BGM 必须全链路可用，且仍阻断子目录软链逃逸与自指循环。"""
    ext_data = tmp_path / "ext_volume_data"
    track_path = _copy_tpl(sample_media_templates["wav_3s"], ext_data / "library" / "bgm" / "track.wav")
    _copy_tpl(sample_media_templates["wav_3s"], ext_data / "voice" / "secret_voice.wav")

    repo_ext = make_agent_root(tmp_path / "repo_ext_data", "https://generativelanguage.googleapis.com/v1beta")
    (repo_ext / "data").symlink_to(ext_data)

    # 1) 外置盘 data/library/bgm/track.wav 经 inspect_media 与 attach_media 均须成功
    out_ok = _inspect(repo_ext, None, {"path": "track.wav", "area": "bgm"})
    assert out_ok["ok"], out_ok
    assert out_ok["result"]["path"] == "data/library/bgm/track.wav"
    tmsg = llm_mod._tool_message({"id": "ext_bgm_1"}, out_ok)
    projected = media.attach_media([{"role": "user", "content": "听外置盘 BGM"}, _call_media("ext_bgm_1"), tmsg])
    parts = _media_parts(projected[-1])
    assert len(parts) == 1 and base64.b64decode(parts[0]["data"]) == track_path.read_bytes()

    # 2) 外置盘内 library/bgm -> 仓外目录：拒绝
    outside_dir = tmp_path / "outside_ext_bgm"
    _copy_tpl(sample_media_templates["wav_3s"], outside_dir / "leak.wav")
    ext_esc1 = tmp_path / "ext_data_esc1"
    (ext_esc1 / "library").mkdir(parents=True, exist_ok=True)
    (ext_esc1 / "library" / "bgm").symlink_to(outside_dir)
    repo_e1 = make_agent_root(tmp_path / "repo_ext_e1", "https://generativelanguage.googleapis.com/v1beta")
    (repo_e1 / "data").symlink_to(ext_esc1)
    out_e1 = _inspect(repo_e1, None, {"path": "leak.wav", "area": "bgm"})
    assert not out_e1["ok"] and "越界" in out_e1["error"], out_e1

    # 3) 外置盘内 library/bgm -> ext_data/voice（横向越界出 library/）：拒绝
    ext_esc2 = tmp_path / "ext_data_esc2"
    _copy_tpl(sample_media_templates["wav_3s"], ext_esc2 / "voice" / "actor.wav")
    (ext_esc2 / "library").mkdir(parents=True, exist_ok=True)
    (ext_esc2 / "library" / "bgm").symlink_to(ext_esc2 / "voice")
    repo_e2 = make_agent_root(tmp_path / "repo_ext_e2", "https://generativelanguage.googleapis.com/v1beta")
    (repo_e2 / "data").symlink_to(ext_esc2)
    out_e2 = _inspect(repo_e2, None, {"path": "actor.wav", "area": "bgm"})
    assert not out_e2["ok"] and "越界" in out_e2["error"], out_e2

    # 4) 外置盘内 library -> 仓外目录：拒绝
    outside_lib = tmp_path / "outside_ext_lib"
    _copy_tpl(sample_media_templates["wav_3s"], outside_lib / "bgm" / "leak.wav")
    ext_esc3 = tmp_path / "ext_data_esc3"
    ext_esc3.mkdir(parents=True, exist_ok=True)
    (ext_esc3 / "library").symlink_to(outside_lib)
    repo_e3 = make_agent_root(tmp_path / "repo_ext_e3", "https://generativelanguage.googleapis.com/v1beta")
    (repo_e3 / "data").symlink_to(ext_esc3)
    out_e3 = _inspect(repo_e3, None, {"path": "leak.wav", "area": "bgm"})
    assert not out_e3["ok"] and "越界" in out_e3["error"], out_e3

    # 5) 自指循环 `<repo>/data -> <repo>`：拒绝
    repo_loop = make_agent_root(tmp_path / "repo_data_self", "https://generativelanguage.googleapis.com/v1beta")
    _copy_tpl(sample_media_templates["wav_3s"], repo_loop / "library" / "bgm" / "loop.wav")
    (repo_loop / "data").symlink_to(repo_loop)
    out_loop = _inspect(repo_loop, None, {"path": "loop.wav", "area": "bgm"})
    assert not out_loop["ok"] and "越界" in out_loop["error"], out_loop

    # 6) 外置盘未挂载（悬空 `<repo>/data` 软链）：报不存在而非崩溃
    repo_dangling = make_agent_root(tmp_path / "repo_dangling", "https://generativelanguage.googleapis.com/v1beta")
    (repo_dangling / "data").symlink_to(tmp_path / "unmounted_volume_missing")
    out_dangling = _inspect(repo_dangling, None, {"path": "track.wav", "area": "bgm"})
    assert not out_dangling["ok"] and "不存在" in out_dangling["error"], out_dangling


def test_toctou_mutation_during_inspect_and_symlink_swap_before_attach(
    ep_repo: tuple[Path, Path],
    sample_media_templates: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, ep = ep_repo

    # 1) 探测期间内容被篡改（调用真实 ffprobe 后立刻覆写磁盘文件）→ inspect_media 必须显式失败
    orig_probe = media.probe_media_file
    target_mp4 = ep / "motion" / "_scratch" / "splice-seg1.mp4"

    def _mutate_during_probe(path: Path, expected_kind: str) -> media.MediaProbe:
        res = orig_probe(path, expected_kind)
        _copy_tpl(sample_media_templates["mp4_3s_blue"], path)
        return res

    monkeypatch.setattr(media, "probe_media_file", _mutate_during_probe)
    out_mut = _inspect(repo, ep, {"path": "motion/_scratch/splice-seg1.mp4"})
    assert not out_mut["ok"] and "探测期间内容发生变化" in out_mut["error"], out_mut
    monkeypatch.setattr(media, "probe_media_file", orig_probe)

    # 2) inspect 后直读路径被替换为指向仓外“完全相同字节/同 sha”文件的软链（即使缓存已预热）→ attach_media 必须拒绝
    _copy_tpl(sample_media_templates["mp4_3s"], target_mp4)
    outside_identical = _copy_tpl(sample_media_templates["mp4_3s"], tmp_path / "outside_same.mp4")
    tmsg_direct = _seen_media(repo, ep, "m_direct", {"path": "motion/_scratch/splice-seg1.mp4"})
    msgs_direct = [{"role": "user", "content": "看直读"}, _call_media("m_direct"), tmsg_direct]
    warm = media.attach_media(msgs_direct)
    assert len(_media_parts(warm[-1])) == 1

    target_mp4.unlink()
    target_mp4.symlink_to(outside_identical)
    swapped_direct = media.attach_media(msgs_direct)
    assert not _media_parts(swapped_direct[-1]) and "文件变了或不在了" in _texts(swapped_direct[-1])

    # 3) inspect 后裁剪路径（needs_clip=True）：
    #    3a) 正常裁剪时，ffmpeg 必须收到临时目录内的隔离快照路径，绝不直接读活路径
    long_wav = ep / "motion" / "_scratch" / "long.wav"
    tmsg_clip = _seen_media(repo, ep, "m_clip", {"path": "motion/_scratch/long.wav", "start": 5.0, "duration": 1.5})
    msgs_clip = [{"role": "user", "content": "听裁剪"}, _call_media("m_clip"), tmsg_clip]
    seen_ffmpeg_srcs: list[Path] = []
    orig_build_cmd = media.build_clip_ffmpeg_cmd

    def _spy_build_cmd(src: Path, *args: Any, **kwargs: Any) -> list[str]:
        seen_ffmpeg_srcs.append(src)
        return orig_build_cmd(src, *args, **kwargs)

    monkeypatch.setattr(media, "build_clip_ffmpeg_cmd", _spy_build_cmd)
    clipped_ok = media.attach_media(msgs_clip)
    assert len(_media_parts(clipped_ok[-1])) == 1
    assert len(seen_ffmpeg_srcs) == 1
    assert seen_ffmpeg_srcs[0].resolve() != long_wav.resolve(), "ffmpeg 不得直接读取可变活路径"
    assert "ava-media-clip-" in str(seen_ffmpeg_srcs[0].parent)

    #    3b) 裁剪目标被替换为指向仓外同字节文件的软链 → 拒发且零调用 ffmpeg
    seen_ffmpeg_srcs.clear()
    outside_long = _copy_tpl(sample_media_templates["wav_32s"], tmp_path / "outside_long.wav")
    long_wav.unlink()
    long_wav.symlink_to(outside_long)
    swapped_clip = media.attach_media(msgs_clip)
    assert not _media_parts(swapped_clip[-1]) and "文件变了或不在了" in _texts(swapped_clip[-1])
    assert seen_ffmpeg_srcs == [], "软链替换后不得触发 ffmpeg"

    #    3c) 裁剪目标被就地覆写 → 拒发且零调用 ffmpeg
    media._CACHE.clear()
    long_wav.unlink()
    _copy_tpl(sample_media_templates["wav_3s"], long_wav)
    mutated_clip = media.attach_media(msgs_clip)
    assert not _media_parts(mutated_clip[-1]) and "文件变了或不在了" in _texts(mutated_clip[-1])
    assert seen_ffmpeg_srcs == []

    # 4) BGM 目录在 inspect 后被替换为仓外同内容目录软链 → attach_media 同样拒绝
    bgm_msg = _seen_media(repo, ep, "m_bgm", {"path": "main-theme.mp3", "area": "bgm"})
    msgs_bgm = [{"role": "user", "content": "听 BGM"}, _call_media("m_bgm"), bgm_msg]
    assert len(_media_parts(media.attach_media(msgs_bgm)[-1])) == 1
    outside_bgm_swap = tmp_path / "outside_bgm_swap"
    _copy_tpl(sample_media_templates["mp3_2s"], outside_bgm_swap / "main-theme.mp3")
    bgm_dir = repo / "data" / "library" / "bgm"
    for child in list(bgm_dir.iterdir()):
        child.unlink()
    bgm_dir.rmdir()
    bgm_dir.symlink_to(outside_bgm_swap)
    swapped_bgm = media.attach_media(msgs_bgm)
    assert not _media_parts(swapped_bgm[-1]) and "文件变了或不在了" in _texts(swapped_bgm[-1])


def test_attach_media_combined_turn_inline_budget_prefers_most_recent(
    ep_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, ep = ep_repo
    assert media.MAX_TURN_INLINE_BYTES == 14 * 1024 * 1024
    assert media.MAX_INLINE_BYTES < media.MAX_TURN_INLINE_BYTES < 2 * media.MAX_INLINE_BYTES

    tmsg_old = _seen_media(repo, ep, "m_old", {"path": "motion/_scratch/splice-seg1.mp4"})
    tmsg_new = _seen_media(repo, ep, "m_new", {"path": "patch_assets/intro-motion.mp4"})
    len_old = (ep / "motion" / "_scratch" / "splice-seg1.mp4").stat().st_size
    len_new = (ep / "patch_assets" / "intro-motion.mp4").stat().st_size
    assert len_old > 500 and len_new > 500

    msgs = [
        {"role": "user", "content": "对比两段视频"},
        _call_media("m_old", "m_new"),
        tmsg_old,
        tmsg_new,
    ]

    # 当总预算足以单独容纳任一段（max(len_old, len_new)）、但不足以同时容纳两段时：
    # 必须优先保留最新段、省略较早段并附明确预算说明
    cap_single = max(len_old, len_new)
    assert cap_single < len_old + len_new
    monkeypatch.setattr(media, "MAX_TURN_INLINE_BYTES", cap_single)
    proj_capped = media.attach_media(msgs)
    host_msgs = [m for m in proj_capped if m.get("role") == "user" and isinstance(m.get("content"), list)]
    assert len(host_msgs) == 1
    assert "总预算上限" in _texts(host_msgs[0]) and "已省略" in _texts(host_msgs[0])
    new_parts = _media_parts(host_msgs[0])
    assert len(new_parts) == 1
    assert base64.b64decode(new_parts[0]["data"]) == (ep / "patch_assets" / "intro-motion.mp4").read_bytes()

    # 当总预算正好等于两段之和时：两段均保留
    monkeypatch.setattr(media, "MAX_TURN_INLINE_BYTES", len_old + len_new)
    proj_both = media.attach_media(msgs)
    host_both = [m for m in proj_both if m.get("role") == "user" and isinstance(m.get("content"), list)]
    assert len(host_both) == 1 and len(_media_parts(host_both[0])) == 2


def test_clip_media_scales_landscape_and_portrait_within_720p_box_without_upscaling(tmp_path: Path) -> None:
    landscape_src = _make_mp4(tmp_path / "land_1080p.mp4", duration_s=0.6, with_audio=False, color="red", size="1920x1080")
    portrait_src = _make_mp4(tmp_path / "port_1080x1920.mp4", duration_s=0.6, with_audio=False, color="blue", size="1080x1920")
    small_src = _make_mp4(tmp_path / "small_160x90.mp4", duration_s=0.6, with_audio=False, color="green", size="160x90")

    for src, check_fn in (
        (landscape_src, lambda w, h: w == 1280 and h == 720),
        (portrait_src, lambda w, h: w <= 1280 and h == 720 and w < h),
        (small_src, lambda w, h: w == 160 and h == 90),
    ):
        clipped, mime = media.clip_media_to_bytes(
            src,
            kind="video",
            mime_type="video/mp4",
            start_s=0.0,
            duration_s=0.5,
        )
        assert mime == "video/mp4"
        out_p = tmp_path / f"out_{src.name}"
        out_p.write_bytes(clipped)
        probe = media.probe_media_file(out_p, "video")
        assert probe.width is not None and probe.height is not None
        assert probe.width <= 1280 and probe.height <= 720
        assert probe.width % 2 == 0 and probe.height % 2 == 0
        assert check_fn(probe.width, probe.height), (src.name, probe.width, probe.height)


def test_run_tool_loop_allows_reinspect_media_after_file_change_and_dedups_unchanged(
    ep_repo: tuple[Path, Path],
    sample_media_templates: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """文件变脏后同回合用完全相同参数重调 inspect_media 必须放行并附新片；未变更的重复调用仍判重。"""
    repo, ep = ep_repo
    target_mp4 = ep / "motion" / "_scratch" / "splice-seg1.mp4"
    blue_bytes = sample_media_templates["mp4_3s_blue"].read_bytes()

    gemini_cfg = LLMConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="gemini-2.5-pro",
        api_key="sk-test",
        api_protocol="google-generative-ai",
    )

    def _call(cid: str) -> dict[str, Any]:
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": cid,
                "type": "function",
                "function": {
                    "name": "inspect_media",
                    "arguments": json.dumps({"path": "motion/_scratch/splice-seg1.mp4"}),
                },
            }],
        }

    # 第 1 次 inspect_media 执行完后，在第 2 次 LLM 请求前覆写磁盘文件；
    # 模型看到“文件变了或不在了”后同参重调 m2 → 必须执行并附新片；
    # 第 3 次文件未再变、模型仍同参调用 m3 → 必须命中去重防止打转。
    script = LoopScript([
        _call("m1"),
        _call("m2"),
        _call("m3"),
        {"role": "assistant", "content": "已重新核对新版蓝底连切。"},
    ])
    orig_attach = media.attach_media
    mutated = {"done": False}

    def _mutate_before_second_attach(messages: list[Any], **kwargs: Any) -> list[Any]:
        if not mutated["done"] and media.has_turn_media(messages):
            mutated["done"] = True
            _copy_tpl(sample_media_templates["mp4_3s_blue"], target_mp4)
        return orig_attach(messages, **kwargs)

    monkeypatch.setattr(media, "attach_media", _mutate_before_second_attach)
    monkeypatch.setattr(llm_mod, "chat_complete", script)

    convo: list[dict[str, Any]] = [{"role": "system", "content": "s"}, {"role": "user", "content": "检查最新连切"}]
    control = build_control(convo)
    out = run_tool_loop(convo, ctx=_ctx(repo, ep), config=gemini_cfg, control=control)

    assert out["stopped"] == "done", out.get("error")
    assert out["tool_executions"] == 2
    assert out["duplicates_rejected"] == 1

    # 第 2 次请求：m1 对应文件已变，宿主消息不含旧媒体并提示重调
    req2_host = script.requests[1]["messages"][-1]
    assert not _media_parts(req2_host) and "文件变了或不在了" in _texts(req2_host)

    # 第 3 次请求：m2 重新读取了覆盖后的新文件并正确附上蓝底视频字节
    req3_host = script.requests[2]["messages"][-1]
    fresh_parts = _media_parts(req3_host)
    assert len(fresh_parts) == 1
    assert base64.b64decode(fresh_parts[0]["data"]) == blue_bytes

    # 第 4 次请求（m3 命中判重）：最后一条 tool 消息是重复调用提示
    tool_msgs = [m for m in convo if m.get("role") == "tool"]
    assert len(tool_msgs) == 3
    assert "重复调用" in json.loads(tool_msgs[2]["content"]).get("error", "")


def test_run_tool_loop_releases_dedup_when_file_mutates_after_attach_or_clip_omitted(
    ep_repo: tuple[Path, Path],
    sample_media_templates: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即使文件在 attach_media 之后、下一次 inspect_media 执行前变更，或较早段因超 2 段被省略，同参重调也必须放行。"""
    repo, ep = ep_repo
    target_mp4 = ep / "motion" / "_scratch" / "splice-seg1.mp4"
    blue_bytes = sample_media_templates["mp4_3s_blue"].read_bytes()
    gemini_cfg = LLMConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="gemini-2.5-pro",
        api_key="sk-test",
        api_protocol="google-generative-ai",
    )

    def _call(cid: str, path: str) -> dict[str, Any]:
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": cid,
                "type": "function",
                "function": {"name": "inspect_media", "arguments": json.dumps({"path": path})},
            }],
        }

    # 场景 A：第 1 次 attach 正常附上红底视频，模型回调里（attach 之后）覆写磁盘再发同参 m2 →
    # _execute_serial_call 的 maybe_release_stale_media_dedup 必须放行
    step = {"n": 0}
    replies_a = [
        _call("a1", "motion/_scratch/splice-seg1.mp4"),
        _call("a2", "motion/_scratch/splice-seg1.mp4"),
        {"role": "assistant", "content": "已看新版"},
    ]
    reqs_a: list[list[dict[str, Any]]] = []

    def _fake_chat_a(messages: list[dict[str, Any]], **_kwargs: Any) -> dict[str, Any]:
        reqs_a.append(messages)
        idx = step["n"]
        step["n"] += 1
        if idx == 1:
            _copy_tpl(sample_media_templates["mp4_3s_blue"], target_mp4)
        return replies_a[idx]

    monkeypatch.setattr(llm_mod, "chat_complete", _fake_chat_a)
    convo_a: list[dict[str, Any]] = [{"role": "system", "content": "s"}, {"role": "user", "content": "看片"}]
    out_a = run_tool_loop(convo_a, ctx=_ctx(repo, ep), config=gemini_cfg, control=build_control(convo_a))
    assert out_a["stopped"] == "done" and out_a["tool_executions"] == 2 and out_a["duplicates_rejected"] == 0
    assert base64.b64decode(_media_parts(reqs_a[2][-1])[0]["data"]) == blue_bytes

    # 场景 B：连续看 3 段（a, b, c）使第 1 段被 MAX_MEDIA_PER_TURN 省略，随后同参重调第 1 段 → 必须放行
    script_b = LoopScript([
        _call("b1", "motion/_scratch/splice-seg1.mp4"),
        _call("b2", "patch_assets/intro-motion.mp4"),
        _call("b3", "motion/_scratch/clip.wav"),
        _call("b4", "motion/_scratch/splice-seg1.mp4"),
        {"role": "assistant", "content": "全部复核完毕"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script_b)
    convo_b: list[dict[str, Any]] = [{"role": "system", "content": "s"}, {"role": "user", "content": "看多段再回看"}]
    out_b = run_tool_loop(convo_b, ctx=_ctx(repo, ep), config=gemini_cfg, control=build_control(convo_b))
    assert out_b["stopped"] == "done" and out_b["tool_executions"] == 4 and out_b["duplicates_rejected"] == 0


def test_media_subprocesses_specify_utf8_encoding_and_handle_unicode_filenames(
    ep_repo: tuple[Path, Path],
    sample_media_templates: dict[str, Path],
) -> None:
    import ast

    src_text = Path(media.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src_text)
    subproc_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "subprocess"
    ]
    assert len(subproc_calls) == 2
    for call in subproc_calls:
        kws = {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}
        assert isinstance(kws.get("encoding"), ast.Constant) and kws["encoding"].value == "utf-8"
        assert isinstance(kws.get("errors"), ast.Constant) and kws["errors"].value == "replace"

    repo, ep = ep_repo
    uni_path = _copy_tpl(sample_media_templates["mp4_3s"], ep / "motion" / "_scratch" / "中文连切_测试.mp4")
    out = _inspect(repo, ep, {"path": "motion/_scratch/中文连切_测试.mp4", "start": 0.2, "duration": 1.0})
    assert out["ok"], out
    clipped, mime = media.clip_media_to_bytes(
        uni_path, kind="video", mime_type="video/mp4", start_s=0.2, duration_s=1.0
    )
    assert mime == "video/mp4" and len(clipped) > 500


# ---------------------------------------------------------------------------
# 9. D186 回归：官方无数字别名白名单、raw 原片直读（含 .mkv）、Schema 上限明示、
#    紧邻步附媒防重传、原片时间码水印与转码活动状态提示
# ---------------------------------------------------------------------------


def test_d186_media_caps_allows_helium_omni_and_excludes_transcribe_computer_use() -> None:
    for ok_model in (
        "gemini-helium",
        "gemini-4-helium",
        "gemini-4-hydrogen",
        "gemini-neon",
        "gemini-carbon",
        "gemini-argon",
        "gemini-omni-1.1-flash",
        "gemini-omni-flash-preview",
    ):
        cfg = LLMConfig(
            base_url="https://generativelanguage.googleapis.com/v1beta",
            model=ok_model,
            api_key="k",
            api_protocol="google-generative-ai",
        )
        assert media_caps.supports_video(cfg, "reasoning") is True, ok_model
        assert media_caps.supports_audio(cfg, "reasoning") is True, ok_model

    for bad_model in (
        "gemini-3.5-transcribe",
        "gemini-transcribe-1",
        "gemini-2.5-computer-use-preview-10-2025",
        "gemini-2.5-robotics-er-preview",
        "gemini-robotics-er-2-preview",
        "gemini-3-nano-banana",
        "gemini-nano-banana-3",
        "gemini-3.1-flash-image-preview",
    ):
        cfg = LLMConfig(
            base_url="https://generativelanguage.googleapis.com/v1beta",
            model=bad_model,
            api_key="k",
            api_protocol="google-generative-ai",
        )
        assert media_caps.supports_video(cfg, "reasoning") is False, bad_model
        assert media_caps.supports_audio(cfg, "reasoning") is False, bad_model


def test_d186_schema_declares_raw_area_mkv_batch_caps_and_timestamp_overlay() -> None:
    desc = media.INSPECT_MEDIA_SCHEMA["description"]
    props = media.INSPECT_MEDIA_SCHEMA["parameters"]["properties"]
    assert "raw" in props["area"]["enum"]
    assert "timestamp_overlay" in props and props["timestamp_overlay"]["type"] == "boolean"
    assert "2 段" in desc and "14 MB" in desc and ".mkv" in desc and "紧邻" in desc


def test_d186_raw_area_supports_mp4_mkv_external_data_and_blocks_escapes(
    tmp_path: Path,
    sample_media_templates: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 合成真实 .mkv 原片（容器 video/x-matroska，须自动转码成 video/mp4 内联）
    ext_data = tmp_path / "ext_raw_volume"
    raw_mp4 = _copy_tpl(sample_media_templates["mp4_3s"], ext_data / "library" / "raw" / "尼古喵喵" / "S00E14.mp4")
    raw_mkv = ext_data / "library" / "raw" / "Aimer" / "SP204.mkv"
    raw_mkv.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-i", str(sample_media_templates["mp4_3s"]),
            "-c", "copy",
            str(raw_mkv),
        ],
        check=True,
    )

    repo = make_agent_root(tmp_path / "repo_raw", "https://generativelanguage.googleapis.com/v1beta")
    (repo / "data").symlink_to(ext_data)

    # 1) 无期会话（ep_dir=None）也可直读 area="raw"，且不触发全集拷盘到临时输入文件
    out_mp4 = _inspect(repo, None, {"path": "尼古喵喵/S00E14.mp4", "area": "raw", "start": 0.5, "duration": 1.5})
    assert out_mp4["ok"], out_mp4
    assert out_mp4["result"]["path"] == "data/library/raw/尼古喵喵/S00E14.mp4"
    assert out_mp4["result"]["clipped"] is True
    assert out_mp4["result"]["timestamp_overlay"] is True

    seen_srcs: list[Path] = []
    orig_build = media.build_clip_ffmpeg_cmd

    def _spy_build(src: Path, *args: Any, **kwargs: Any) -> list[str]:
        seen_srcs.append(src)
        return orig_build(src, *args, **kwargs)

    monkeypatch.setattr(media, "build_clip_ffmpeg_cmd", _spy_build)
    tmsg_mp4 = llm_mod._tool_message({"id": "raw_1"}, out_mp4)
    proj_mp4 = media.attach_media([{"role": "user", "content": "看原片"}, _call_media("raw_1"), tmsg_mp4])
    parts_mp4 = _media_parts(proj_mp4[-1])
    assert len(parts_mp4) == 1 and parts_mp4[0]["mime_type"] == "video/mp4"
    assert "原片 0.50+t 秒" in _texts(proj_mp4[-1])
    assert len(seen_srcs) == 1
    assert "ava-media-clip-" not in str(seen_srcs[0]), "raw 域裁剪不得将整集原片拷贝到临时目录"
    if Path("/dev/fd").exists():
        assert str(seen_srcs[0]).startswith("/dev/fd/"), f"POSIX 下 raw 域应经 /dev/fd 锁死已验证 inode，收到: {seen_srcs[0]}"

    # 原地修改非采样区字节并人工恢复 mtime：内核 st_ctime_ns 必然变化，指纹必须检出
    import os as _os
    from pipeline.agent import media_paths as _mp

    big_raw = ext_data / "library" / "raw" / "big_inplace.bin"
    big_raw.write_bytes(b"A" * (300 * 1024))
    st0 = big_raw.stat()
    fp0, _ = _mp.fingerprint_raw_file(big_raw)
    with big_raw.open("r+b") as fh:
        fh.seek(90 * 1024)  # 避开首/中/尾各 64 KiB 采样点
        fh.write(b"Z")
    _os.utime(big_raw, ns=(st0.st_atime_ns, st0.st_mtime_ns))
    fp1, _ = _mp.fingerprint_raw_file(big_raw)
    assert fp1 != fp0, "原地改写非采样区字节并恢复 mtime 仍须被 st_ctime_ns 检出"

    # 2) .mkv 原片即使不传裁剪窗也自动转码为 video/mp4 内联
    out_mkv = _inspect(repo, None, {"path": "Aimer/SP204.mkv", "area": "raw"})
    assert out_mkv["ok"], out_mkv
    assert out_mkv["result"]["clipped"] is True and out_mkv["result"]["mime_type"] == "video/mp4"
    tmsg_mkv = llm_mod._tool_message({"id": "raw_mkv"}, out_mkv)
    proj_mkv = media.attach_media([{"role": "user", "content": "看 MKV"}, _call_media("raw_mkv"), tmsg_mkv])
    parts_mkv = _media_parts(proj_mkv[-1])
    assert len(parts_mkv) == 1 and parts_mkv[0]["mime_type"] == "video/mp4"
    assert len(base64.b64decode(parts_mkv[0]["data"])) > 500

    # 3) presentation 摘要正确展示 [raw]
    raw_summary = presentation.tool_summary("inspect_media", {"path": "Aimer/SP204.mkv", "area": "raw", "start": 10, "duration": 15}, root=repo)
    assert "[raw]" in raw_summary and "Aimer/SP204.mkv" in raw_summary and "10s+15s" in raw_summary

    # 4) raw 软链逃逸必须拦截
    outside = tmp_path / "outside_raw"
    _copy_tpl(sample_media_templates["mp4_3s"], outside / "secret.mp4")
    repo_esc = make_agent_root(tmp_path / "repo_raw_esc", "https://generativelanguage.googleapis.com/v1beta")
    (repo_esc / "data" / "library").mkdir(parents=True, exist_ok=True)
    (repo_esc / "data" / "library" / "raw").symlink_to(outside)
    out_esc = _inspect(repo_esc, None, {"path": "secret.mp4", "area": "raw"})
    assert not out_esc["ok"] and "越界" in out_esc["error"], out_esc

    # 5) raw 源片在 inspect 后被替换内容 → attach_media 拒绝附旧片
    _copy_tpl(sample_media_templates["mp4_3s_blue"], raw_mp4)
    proj_stale = media.attach_media([{"role": "user", "content": "看原片"}, _call_media("raw_1"), tmsg_mp4])
    assert not _media_parts(proj_stale[-1]) and "文件变了或不在了" in _texts(proj_stale[-1])


def test_d186_timestamp_overlay_cmd_and_loop_no_retransmit_with_activity(
    ep_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, ep = ep_repo

    # 1) 纯函数：timestamp_overlay=True 在 -vf 中包含带 start_s 偏移的 drawtext；False 不包含
    cmd_on = media.build_clip_ffmpeg_cmd(
        Path("in.mp4"), Path("out.mp4"),
        kind="video", mime_type="video/mp4", start_s=24.5, duration_s=5.0,
        ffmpeg_exe="ffmpeg", timestamp_overlay=True,
    )
    vf_on = cmd_on[cmd_on.index("-vf") + 1]
    assert "drawtext=" in vf_on and "24.500" in vf_on

    cmd_off = media.build_clip_ffmpeg_cmd(
        Path("in.mp4"), Path("out.mp4"),
        kind="video", mime_type="video/mp4", start_s=24.5, duration_s=5.0,
        ffmpeg_exe="ffmpeg", timestamp_overlay=False,
    )
    vf_off = cmd_off[cmd_off.index("-vf") + 1]
    assert "drawtext=" not in vf_off

    # 2) run_tool_loop：Step 1 调 inspect_media 附视频并发出裁剪活动态；Step 2 调 read_status 不再重传视频
    gemini_cfg = LLMConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="gemini-helium",
        api_key="sk-test",
        api_protocol="google-generative-ai",
    )
    call_inspect = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "m_step1",
            "type": "function",
            "function": {
                "name": "inspect_media",
                "arguments": json.dumps({"path": "motion/_scratch/splice-seg1.mp4", "start": 0.5, "duration": 1.0}),
            },
        }],
    }
    call_status = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "s_step2",
            "type": "function",
            "function": {"name": "read_status", "arguments": "{}"},
        }],
    }
    script = LoopScript([call_inspect, call_status, {"role": "assistant", "content": "检查完毕。"}])
    monkeypatch.setattr(llm_mod, "chat_complete", script)

    activities: list[dict[str, Any]] = []
    convo: list[dict[str, Any]] = [{"role": "system", "content": "s"}, {"role": "user", "content": "先看片再查状态"}]
    control = build_control(convo)
    control.on_activity = activities.append

    out = run_tool_loop(convo, ctx=_ctx(repo, ep), config=gemini_cfg, control=control)
    assert out["stopped"] == "done", out.get("error")
    assert len(script.requests) == 3

    # 第 2 次请求附带了 Step 1 的视频，第 3 次请求（Step 2 read_status 后）零 media_inline 重传
    assert len(_media_parts(script.requests[1]["messages"][-1])) == 1
    assert all(not _media_parts(m) for m in script.requests[2]["messages"]), "非媒体后续步绝不得重传旧视频"

    # 活动态里包含转码/准备媒体的 tools 提示帧
    assert any(
        a.get("phase") == "tools"
        and any(t.get("name") == "inspect_media" and "准备/裁剪媒体" in str(t.get("summary") or "") for t in (a.get("active") or []))
        for a in activities
    ), activities


def test_d186_review_major1_no_phantom_media_tokens_on_eviction_and_prefix_aging() -> None:
    """Major #1：Step 2 看完 2×30s 视频后，Step 3 走普通工具时精确前缀、compact hint 与老化前缀均不得残留 18,000 幽灵 token。"""
    from pipeline.agent.compact import message_chars
    from pipeline.agent.llm import loop as loop_mod
    from pipeline.agent.llm import loop_chat, loop_state

    cfg = LLMConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="gemini-2.5-pro",
        api_key="k",
        api_protocol="google-generative-ai",
    )
    ref = {"kind": "video", "duration_s": 30.0, "mime_type": "video/mp4", "start_s": 0.0, "end_s": 30.0}
    s2: list[dict[str, Any]] = [
        {"role": "system", "content": "s" * 2000},
        {"role": "user", "content": "u" * 1000},
        _call_media("m1", "m2"),
        {"role": "tool", "tool_call_id": "m1", "content": "{\"ok\":true}", media.MEDIA_KEY: ref},
        {"role": "tool", "tool_call_id": "m2", "content": "{\"ok\":true}", media.MEDIA_KEY: ref},
    ]
    s3: list[dict[str, Any]] = [
        *s2,
        {"role": "assistant", "content": None, "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "read_status", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "{\"ok\":true}"},
    ]
    hints_seen: list[int | None] = []
    convo = list(s3)
    control = build_control(convo)
    control.compact = lambda _c, h: (hints_seen.append(h), None)[1]
    st = loop_state.LoopState.create(
        convo=convo,
        context=ToolContext(),
        effective_root=None,
        cfg=cfg,
        tools=[],
        purpose="reasoning",
        bare=False,
        control=control,
        egress_trusted=(),
    )
    s2_chars = sum(message_chars(m) for m in s2)
    st.usage_anchor = (19000, len(s2), s2_chars, 0)

    # 1) 精确前缀分支与 compact hint 均须卸掉上一步 18,000 视频 token
    est = loop_chat.estimate_projected_tokens(st, s3)
    assert est < 5000, f"phantom media tokens leaked into step 3: {est}"
    loop_mod._maybe_compact_before_request(st)
    assert hints_seen == [est]

    # 2) 前缀老化分支（prefix_chars < anchor_chars）：不得把旧视频 token 错算为 non_text_overhead 锁死
    s3_aged = copy.deepcopy(s3)
    s3_aged[1]["content"] = "u" * 200  # 模拟前缀缩短
    est_aged = loop_chat.estimate_projected_tokens(st, s3_aged)
    assert est_aged < est, f"前缀缩短后预测值应随之下降而非锁死在幽灵高值: aged={est_aged}, full={est}"

    # 3) 若服务商实测视频计费低于 300 tok/s（如 16,500 < 18,000），文本下界保护仍保证不为负数或接近零，
    #    且前缀微老化时不得因 anchor_text_est 归零而把预测值坍缩到几十 token
    from pipeline.agent.compact import estimate_tokens

    st.usage_anchor = (16500, len(s2), s2_chars, 0)
    est_low = loop_chat.estimate_projected_tokens(st, s3)
    assert 1000 <= est_low < 5000, est_low
    est_low_aged = loop_chat.estimate_projected_tokens(st, s3_aged)
    assert est_low_aged >= estimate_tokens(s3_aged), f"aged prefix collapsed under low video rate: {est_low_aged}"

    # 4) 纯文本回合（anchor_media_tokens == 0）：必须原样信任服务商实测 usage_anchor，不得被 1 char/tok 估算覆盖虚高
    m_en: list[dict[str, Any]] = [
        {"role": "system", "content": "You are a helpful assistant. " * 200},
        {"role": "user", "content": "Please check carefully. " * 200},
    ]
    m_en2 = [*m_en, {"role": "assistant", "content": "ok"}, {"role": "user", "content": "next"}]
    hints_en: list[int | None] = []
    ctrl_en = build_control(m_en2)
    ctrl_en.compact = lambda _c, h: (hints_en.append(h), None)[1]
    st_en = loop_state.LoopState.create(
        convo=m_en2,
        context=ToolContext(),
        effective_root=None,
        cfg=cfg,
        tools=[],
        purpose="reasoning",
        bare=False,
        control=ctrl_en,
        egress_trusted=(),
    )
    st_en.usage_anchor = (3200, len(m_en), sum(message_chars(m) for m in m_en), 0)
    est_en_raw = loop_chat.estimate_projected_tokens(st_en, m_en2)
    est_en_aged = loop_chat.estimate_projected_tokens(st_en, st_en.base_aged(m_en2, allow_pin=True))
    loop_mod._maybe_compact_before_request(st_en)
    assert 3200 <= est_en_raw < 4000, f"pure-text anchor overridden: est_raw={est_en_raw}"
    assert 3200 <= est_en_aged < 4000 and hints_en == [est_en_aged], (
        f"pure-text compact hint overridden: est_aged={est_en_aged}, hints={hints_en}"
    )


def test_d186_review_major2_drawtext_missing_font_falls_back_gracefully(
    tmp_path: Path,
    sample_media_templates: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Major #2 & Minor #5：空 fontconfig 致 drawtext 运行期失败时自动回退无水印，且 overlay_applied 如实为 False。"""
    mp4 = _copy_tpl(sample_media_templates["mp4_3s"], tmp_path / "in.mp4")
    fc = tmp_path / "empty.conf"
    fc.write_text('<?xml version="1.0"?><fontconfig></fontconfig>', encoding="utf-8")
    monkeypatch.setenv("FONTCONFIG_FILE", str(fc))

    out, mime, applied = media._run_ffmpeg_clip_in_dir(
        mp4,
        tmp_path,
        kind="video",
        mime_type="video/mp4",
        start_s=0.5,
        duration_s=1.0,
        max_bytes=media.MAX_INLINE_BYTES,
        display_name="in.mp4",
        timestamp_overlay=True,
    )
    assert len(out) > 500 and mime == "video/mp4" and applied is False


def test_d186_review_major3_reinspect_allowed_after_non_media_step_but_immediate_repeat_blocked(
    ep_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Major #3：inspect(A) → read_status → inspect(A) 合法回看必须放行；紧邻原地重复 inspect(A) → inspect(A) 仍判重。"""
    repo, ep = ep_repo
    gemini_cfg = LLMConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="gemini-helium",
        api_key="sk-test",
        api_protocol="google-generative-ai",
    )

    def _m_call(cid: str) -> dict[str, Any]:
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": cid,
                "type": "function",
                "function": {"name": "inspect_media", "arguments": json.dumps({"path": "motion/_scratch/splice-seg1.mp4"})},
            }],
        }

    status_call = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "st_mid",
            "type": "function",
            "function": {"name": "read_status", "arguments": "{}"},
        }],
    }
    # Step 1 inspect(A) -> Step 2 read_status -> Step 3 inspect(A)（合法回看放行）-> Step 4 紧邻原地再调 inspect(A)（判重拦截）
    script = LoopScript([
        _m_call("m1"),
        status_call,
        _m_call("m2_revisit"),
        _m_call("m3_immediate_dup"),
        {"role": "assistant", "content": "完成。"},
    ])
    monkeypatch.setattr(llm_mod, "chat_complete", script)

    convo: list[dict[str, Any]] = [{"role": "system", "content": "s"}, {"role": "user", "content": "看片再回看"}]
    out = run_tool_loop(convo, ctx=_ctx(repo, ep), config=gemini_cfg, control=build_control(convo))
    assert out["stopped"] == "done", out.get("error")
    assert out["tool_executions"] == 3  # m1 + read_status + m2_revisit
    assert out["duplicates_rejected"] == 1  # m3_immediate_dup
    by_cid = {m["tool_call_id"]: m for m in convo if m.get("role") == "tool"}
    assert json.loads(by_cid["m1"]["content"])["ok"] is True
    assert json.loads(by_cid["m2_revisit"]["content"])["ok"] is True and media.MEDIA_KEY in by_cid["m2_revisit"]
    m3_out = json.loads(by_cid["m3_immediate_dup"]["content"])
    assert m3_out["ok"] is False and "重复调用" in m3_out["error"]


def test_d186_review_minor4_5_6_9_slim_wrapup_skips_media_and_red_paths(
    ep_repo: tuple[Path, Path],
    tmp_path: Path,
    sample_media_templates: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """覆盖 Minor #4（减重收尾不重附媒体）、Minor #5（drawtext 无支持时回显 False）、Minor #6 & Nit #9 全部红路径。"""
    from pipeline.agent import media_paths
    from pipeline.agent.llm import loop_chat, loop_state

    repo, ep = ep_repo

    # 1) Minor #4：force_keep_batches == 0（超限/超时减重收尾）必须跳过 media.attach_media 与 preflight
    tmsg = _seen_media(repo, ep, "m_wrap", {"path": "motion/_scratch/splice-seg1.mp4"})
    convo: list[dict[str, Any]] = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "看片"},
        _call_media("m_wrap"),
        tmsg,
        {"role": "user", "content": "请总结", _WRAPUP_KEY: True},
    ]
    seen_req_msgs: list[list[dict[str, Any]]] = []
    monkeypatch.setattr(
        llm_mod,
        "chat_complete",
        lambda msgs, **_kw: (seen_req_msgs.append(msgs), {"role": "assistant", "content": "已收尾"})[1],
    )
    st = loop_state.LoopState.create(
        convo=convo,
        context=_ctx(repo, ep),
        effective_root=repo,
        cfg=LLMConfig(
            base_url="https://generativelanguage.googleapis.com/v1beta",
            model="gemini-helium",
            api_key="k",
            api_protocol="google-generative-ai",
        ),
        tools=[],
        purpose="reasoning",
        bare=False,
        control=build_control(convo),
        egress_trusted=(),
    )
    preflight_calls: list[Any] = []
    attach_calls: list[Any] = []
    orig_preflight = media.preflight_check_turn_media
    orig_attach = media.attach_media
    monkeypatch.setattr(media, "preflight_check_turn_media", lambda *a, **kw: (preflight_calls.append(a), orig_preflight(*a, **kw))[1])
    monkeypatch.setattr(media, "attach_media", lambda *a, **kw: (attach_calls.append(a), orig_attach(*a, **kw))[1])

    # 减重收尾（force_keep_batches=0）与常规收尾（force_keep_batches=None, wrapup_reason="interrupted"）均须零调用 preflight 与 attach
    for fkb, reason in ((0, "overflow"), (None, "interrupted")):
        reply = loop_chat.chat_once(st, "none", force_keep_batches=fkb, wrapup_reason=reason)
        assert reply["content"] == "已收尾"
    assert len(seen_req_msgs) == 2
    assert all(not _media_parts(m) for req in seen_req_msgs for m in req), "任何收尾请求绝不得重附大媒体"
    assert preflight_calls == [], "收尾请求应跳过 preflight_check_turn_media"
    assert attach_calls == [], "收尾请求应跳过 media.attach_media"

    # 2) Minor #5：ffmpeg_has_drawtext 为 False 时 inspect_media 返回 timestamp_overlay=False
    monkeypatch.setattr(media_paths, "ffmpeg_has_drawtext", lambda _exe: False)
    out_no_dt = _inspect(repo, ep, {"path": "motion/_scratch/splice-seg1.mp4", "start": 0.5, "duration": 1.0})
    assert out_no_dt["ok"] and out_no_dt["result"]["timestamp_overlay"] is False
    monkeypatch.undo()

    # 3) Minor #6：timestamp_overlay=False 端到端透传且宿主文本不含「左上角已叠加原片时间码」
    out_off = _inspect(
        repo, ep, {"path": "motion/_scratch/splice-seg1.mp4", "start": 0.5, "duration": 1.0, "timestamp_overlay": False}
    )
    assert out_off["ok"] and out_off["result"]["timestamp_overlay"] is False
    tmsg_off = llm_mod._tool_message({"id": "m_off"}, out_off)
    proj_off = media.attach_media([{"role": "user", "content": "看无水印"}, _call_media("m_off"), tmsg_off])
    assert len(_media_parts(proj_off[-1])) == 1
    assert "左上角已叠加原片时间码" not in _texts(proj_off[-1])

    # 4) Minor #6 & Nit #9：OpenAI 音频模型读 .flac/.m4a 在 coarse_decision 即拒收且零 ffprobe；Gemini 放行 .mkv
    flac_path = repo / "data" / "library" / "bgm" / "hi.flac"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=1",
            "-ac", "1", "-ar", "16000", "-c:a", "flac", str(flac_path),
        ],
        check=True,
    )
    oai_audio_cfg = LLMConfig(
        base_url="https://api.openai.com/v1",
        model="gpt-4o-audio-preview",
        api_key="k",
        api_protocol="openai-completions",
        provider="openai",
    )
    probe_hits: list[Path] = []
    orig_probe = media.probe_media_file
    monkeypatch.setattr(media, "probe_media_file", lambda p, k: (probe_hits.append(p), orig_probe(p, k))[1])
    out_oai_flac = _inspect(
        repo, ep, {"path": "hi.flac", "area": "bgm"}, llm_config=oai_audio_cfg, llm_purpose="reasoning"
    )
    assert not out_oai_flac["ok"] and "audio/flac" in out_oai_flac["error"]
    assert probe_hits == [], "音频 MIME 不支持时应在 ffprobe 前即前置拒收"

    mkv_path = repo / "data" / "library" / "raw" / "demo.mkv"
    mkv_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(sample_media_templates["mp4_3s"]), "-c", "copy", str(mkv_path)],
        check=True,
    )
    gemini_cfg = LLMConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="gemini-helium",
        api_key="k",
        api_protocol="google-generative-ai",
    )
    out_g_mkv = _inspect(
        repo, None, {"path": "demo.mkv", "area": "raw"}, llm_config=gemini_cfg, llm_purpose="reasoning"
    )
    assert out_g_mkv["ok"] and out_g_mkv["result"]["mime_type"] == "video/mp4"

    # 5) Minor #6：Batch 1 inspect_media → Batch 2 view_image 组合顺序（不重传旧视频、正确附新图）
    _make_png(ep / "07-cover" / "after.png")
    img_msg = llm_mod._tool_message(
        {"id": "v_after"}, execute_tool("view_image", {"path": "07-cover/after.png"}, _ctx(repo, ep))
    )
    med_then_img = [
        {"role": "user", "content": "先看片再看图"},
        _call_media("m_first"),
        _seen_media(repo, ep, "m_first", {"path": "motion/_scratch/splice-seg1.mp4"}),
        {"role": "assistant", "content": None, "tool_calls": [{"id": "v_after", "type": "function", "function": {"name": "view_image", "arguments": "{}"}}]},
        img_msg,
    ]
    for projected_combo in (
        media.attach_media(vision.attach_images(med_then_img)),
        vision.attach_images(media.attach_media(med_then_img)),
    ):
        assert all(not _media_parts(m) for m in projected_combo), "Batch 2 看图时不应重传 Batch 1 的视频"
        img_count = sum(
            1
            for m in projected_combo
            if isinstance(m.get("content"), list)
            for p in m["content"]
            if isinstance(p, dict) and p.get("type") == "image_url"
        )
        assert img_count == 1





