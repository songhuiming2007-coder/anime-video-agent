"""Phase 1：Google 原生协议四项对齐（thinkingLevel / thought 合并 / text thoughtSignature / toolCall id）、
结构化 error_kind、compact.json 能力准入与 includeThoughts 运行期自动降级熔断测试。
"""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from pipeline.agent import compact as compact_mod
from pipeline.agent import llm as llm_mod
from pipeline.agent.tools import ToolContext
from tests.test_agent_loop import ROOT_URL, build_control
from tests.test_agent_tools import make_agent_root


def _write_compact(root: Path, models: dict[str, Any]) -> None:
    cfg_path = root / "config" / "agent" / "compact.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps({"models": models}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _google_cfg(
    model: str = "gemini-4-neon",
    effort: str | None = "high",
    protocol: str = "google-generative-ai",
) -> llm_mod.LLMConfig:
    return llm_mod.LLMConfig(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model=model,
        api_key="AIza-test",
        api_protocol=protocol,
        reasoning_effort=effort,
    )


# ---------------------------------------------------------------------------
# 1. compact.json 新增字段校验
# ---------------------------------------------------------------------------


def test_compact_config_parses_and_validates_google_capability_fields() -> None:
    cfg = compact_mod.parse_compact_config({
        "models": {
            "gemini-4-neon": {
                "window": 1048576,
                "reliable_ratio": 1.0,
                "google_thinking_mode": "level",
                "google_include_thoughts": True,
            },
            "gemini-2.5-pro": {
                "window": 1048576,
                "reliable_ratio": 1.0,
                "google_thinking_mode": "budget",
                "google_include_thoughts": False,
            },
        }
    })
    neon = cfg.window_for("gemini-4-neon")
    assert neon is not None
    assert neon.google_thinking_mode == "level"
    assert neon.google_include_thoughts is True
    pro25 = cfg.window_for("gemini-2.5-pro")
    assert pro25 is not None
    assert pro25.google_thinking_mode == "budget"
    assert pro25.google_include_thoughts is False

    with pytest.raises(compact_mod.CompactConfigError, match="google_thinking_mode"):
        compact_mod.parse_compact_config({
            "models": {"m": {"window": 1000, "google_thinking_mode": "auto"}}
        })
    with pytest.raises(compact_mod.CompactConfigError, match="google_include_thoughts"):
        compact_mod.parse_compact_config({
            "models": {"m": {"window": 1000, "google_include_thoughts": "yes"}}
        })


# ---------------------------------------------------------------------------
# 2. thinkingLevel vs thinkingBudget + includeThoughts 准入开关
# ---------------------------------------------------------------------------


def test_google_thinking_config_level_vs_budget_and_include_thoughts(tmp_path: Path) -> None:
    _write_compact(
        tmp_path,
        {
            "gemini-4-neon": {
                "window": 1048576,
                "reliable_ratio": 1.0,
                "google_thinking_mode": "level",
                "google_include_thoughts": True,
            },
            "gemini-4-argon": {
                "window": 1048576,
                "reliable_ratio": 1.0,
                "google_thinking_mode": "level",
                "google_include_thoughts": False,
            },
            "gemini-4-hydrogen": {
                "window": 1048576,
                "reliable_ratio": 1.0,
                "google_none_thinking_budget": 0,
                "google_include_thoughts": True,
            },
            "gemini-2.5-pro": {
                "window": 1048576,
                "reliable_ratio": 1.0,
                "google_include_thoughts": False,
            },
        },
    )
    tok = llm_mod._REQUEST_ROOT.set(tmp_path)
    try:
        # Gemini 4 Neon（已准入）：发 thinkingLevel + includeThoughts=True
        p_high, _ = llm_mod._google_request(
            _google_cfg("gemini-4-neon", "high"), [{"role": "user", "content": "hi"}], None, None, None
        )
        assert p_high["generationConfig"] == {
            "thinkingConfig": {"thinkingLevel": "HIGH", "includeThoughts": True}
        }
        p_xhigh, _ = llm_mod._google_request(
            _google_cfg("gemini-4-neon", "xhigh"), [{"role": "user", "content": "hi"}], None, None, None
        )
        assert p_xhigh["generationConfig"] == {
            "thinkingConfig": {"thinkingLevel": "XHIGH", "includeThoughts": True}
        }
        # Gemini 4 不支持 MINIMAL，应钳制到 LOW
        p_min, _ = llm_mod._google_request(
            _google_cfg("gemini-4-neon", "minimal"), [{"role": "user", "content": "hi"}], None, None, None
        )
        assert p_min["generationConfig"] == {
            "thinkingConfig": {"thinkingLevel": "LOW", "includeThoughts": True}
        }
        # 未指定 effort 时，已准入模型仍可开启 includeThoughts
        p_default, _ = llm_mod._google_request(
            _google_cfg("gemini-4-neon", None), [{"role": "user", "content": "hi"}], None, None, None
        )
        assert p_default["generationConfig"] == {"thinkingConfig": {"includeThoughts": True}}

        # Gemini 4 Argon（未准入）：发 thinkingLevel，不带 includeThoughts；xhigh 钳制到 HIGH
        p_argon, _ = llm_mod._google_request(
            _google_cfg("gemini-4-argon", "xhigh"), [{"role": "user", "content": "hi"}], None, None, None
        )
        assert p_argon["generationConfig"] == {"thinkingConfig": {"thinkingLevel": "HIGH"}}

        # Gemini 4 Hydrogen effort="none"：仍发 thinkingBudget=0 且绝不带 includeThoughts
        p_h_none, _ = llm_mod._google_request(
            _google_cfg("gemini-4-hydrogen", "none"), [{"role": "user", "content": "hi"}], None, None, None
        )
        assert p_h_none["generationConfig"] == {"thinkingConfig": {"thinkingBudget": 0}}

        # Gemini 3.5 Flash：支持 MINIMAL
        p_35, _ = llm_mod._google_request(
            _google_cfg("gemini-3.5-flash", "minimal"), [{"role": "user", "content": "hi"}], None, None, None
        )
        assert p_35["generationConfig"] == {"thinkingConfig": {"thinkingLevel": "MINIMAL"}}

        # Gemini 2.5 Pro：仍发 thinkingBudget 且未准入时不带 includeThoughts
        p_25, _ = llm_mod._google_request(
            _google_cfg("gemini-2.5-pro", "medium"), [{"role": "user", "content": "hi"}], None, None, None
        )
        assert p_25["generationConfig"] == {"thinkingConfig": {"thinkingBudget": 8192}}

        # 熔断覆写 False 压制 includeThoughts
        ov = llm_mod._GOOGLE_THOUGHTS_OVERRIDE.set(False)
        try:
            p_ov, _ = llm_mod._google_request(
                _google_cfg("gemini-4-neon", "high"), [{"role": "user", "content": "hi"}], None, None, None
            )
            assert p_ov["generationConfig"] == {"thinkingConfig": {"thinkingLevel": "HIGH"}}
        finally:
            llm_mod._GOOGLE_THOUGHTS_OVERRIDE.reset(ov)
    finally:
        llm_mod._REQUEST_ROOT.reset(tok)


# ---------------------------------------------------------------------------
# 3. 流式 thought 合并 + retainThoughtSignature + text thoughtSignature 保留
# ---------------------------------------------------------------------------


def test_google_stream_coalesces_thought_chunks_and_retains_text_signature() -> None:
    think_deltas: list[str] = []
    text_deltas: list[str] = []
    t_thk = llm_mod._ON_THINKING_DELTA.set(think_deltas.append)
    t_txt = llm_mod._ON_TEXT_DELTA.set(text_deltas.append)
    try:
        msg, usage = llm_mod._assemble_google_stream(iter([
            'data: {"candidates":[{"content":{"parts":[{"thought":true,"text":"步骤1：","thoughtSignature":"sig-t1"}]}}]}\n',
            'data: {"candidates":[{"content":{"parts":[{"thought":true,"text":"查表；"}]}}]}\n',
            'data: {"candidates":[{"content":{"parts":[{"thought":true,"text":"完成。","thoughtSignature":"sig-t3"}]}}]}\n',
            'data: {"candidates":[{"content":{"parts":[{"text":"","thoughtSignature":"sig-empty-text"}]}}]}\n',
            'data: {"candidates":[{"content":{"parts":[{"functionCall":{"id":"fc_1","name":"read_artifact","args":{"path":"a.md"}},"thoughtSignature":"sig-fc1"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":100,"candidatesTokenCount":20,"thoughtsTokenCount":55,"totalTokenCount":175}}\n',
        ]))
    finally:
        llm_mod._ON_TEXT_DELTA.reset(t_txt)
        llm_mod._ON_THINKING_DELTA.reset(t_thk)

    assert think_deltas == ["步骤1：", "查表；", "完成。"]
    assert text_deltas == []
    assert msg["reasoning_content"] == "步骤1：查表；完成。"
    # 3 个连续 thought chunk 应合并成单个 block 并保留末个非空签名
    assert msg["thinking_blocks"] == [
        {"type": "thinking", "thinking": "步骤1：查表；完成。", "signature": "sig-t3"}
    ]
    # 非思考空文本块上的 thoughtSignature 必须保留
    assert msg["text_thought_signature"] == "sig-empty-text"
    assert usage is not None and usage["thoughts_tokens"] == 55

    # 打上来源模型戳后回放：同模型保留空文本签名 + 工具调用 id，异模型丢弃签名，OpenAI Completions 剥离内部键
    stamped = llm_mod._stamp_google_sig_model(msg, _google_cfg("gemini-4-neon"), None)
    assert stamped["_ava_text_sig_model"] == "gemini-4-neon"
    convo = [
        {"role": "user", "content": "查 a.md"},
        stamped,
        {"role": "tool", "tool_call_id": "fc_1", "name": "read_artifact", "content": '{"ok":true}'},
    ]

    same_payload, _ = llm_mod._google_request(_google_cfg("gemini-4-neon"), convo, None, None, None)
    model_parts = same_payload["contents"][1]["parts"]
    assert model_parts[0] == {"thought": True, "text": "步骤1：查表；完成。", "thoughtSignature": "sig-t3"}
    assert model_parts[1] == {"text": "", "thoughtSignature": "sig-empty-text"}
    assert model_parts[2]["functionCall"] == {"name": "read_artifact", "args": {"path": "a.md"}, "id": "fc_1"}
    assert model_parts[2]["thoughtSignature"] == "sig-fc1"
    user_tool_part = same_payload["contents"][2]["parts"][0]
    assert user_tool_part["functionResponse"]["id"] == "fc_1"

    other_payload, _ = llm_mod._google_request(_google_cfg("gemini-4-argon"), convo, None, None, None)
    other_parts = other_payload["contents"][1]["parts"]
    assert "thoughtSignature" not in other_parts[0]
    # 异模型丢弃空文本签名后，不应发无意义的空 text part
    assert all(p.get("text") != "" for p in other_parts)
    assert "thoughtSignature" not in other_parts[-1]

    # Gemini 2.5 不发送 functionCall.id / functionResponse.id
    g25_payload, _ = llm_mod._google_request(_google_cfg("gemini-2.5-pro"), convo, None, None, None)
    g25_fc = [p for p in g25_payload["contents"][1]["parts"] if "functionCall" in p][0]["functionCall"]
    assert "id" not in g25_fc
    assert "id" not in g25_payload["contents"][2]["parts"][0]["functionResponse"]

    # 切到 OpenAI Completions 时剥离 text_thought_signature / _ava_text_sig_model
    oai_cfg = llm_mod.LLMConfig(base_url=ROOT_URL, model="gpt-4o", api_key="sk-test")
    oai_payload, _ = llm_mod._completions_request(oai_cfg, convo, None, None, None)
    oai_asst = oai_payload["messages"][1]
    assert "text_thought_signature" not in oai_asst
    assert "_ava_text_sig_model" not in oai_asst


# ---------------------------------------------------------------------------
# 4. 结构化 LLMError.error_kind 分类（含 ttfb_timeout vs stream_idle_timeout）
# ---------------------------------------------------------------------------


def test_llm_error_kind_classification(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = llm_mod.LLMConfig(base_url=ROOT_URL, model="mock-model", api_key="sk-test")

    # 首包前超时 → ttfb_timeout
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: (_ for _ in ()).throw(TimeoutError("timed out")))
    with pytest.raises(llm_mod.LLMError) as e_ttfb:
        llm_mod.chat_complete([{"role": "user", "content": "hi"}], config=cfg)
    assert e_ttfb.value.error_kind == "ttfb_timeout"
    assert e_ttfb.value.retryable is True

    # 流中途假死 → stream_idle_timeout
    class _MidTimeoutStream:
        headers = {"Content-Type": "text/event-stream"}

        def __enter__(self) -> "_MidTimeoutStream":
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def set_stream_timeout(self, _t: float | None) -> None:
            pass

        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
            raise TimeoutError("stream stalled")

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: _MidTimeoutStream())
    with pytest.raises(llm_mod.LLMError) as e_idle:
        llm_mod.chat_complete([{"role": "user", "content": "hi"}], config=cfg)
    assert e_idle.value.error_kind == "stream_idle_timeout"
    assert e_idle.value.retryable is True

    # HTTP 分类
    for code, body, expected_kind in [
        (429, b'{"error":"rate limit"}', "rate_limit"),
        (401, b'{"error":"bad key"}', "auth"),
        (503, b'{"error":"unavailable"}', "http_5xx"),
        (400, b'{"error":"input token count exceeds the maximum"}', "context_overflow"),
    ]:
        err = urllib.error.HTTPError(ROOT_URL, code, "x", {}, io.BytesIO(body))
        monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None, _e=err: (_ for _ in ()).throw(_e))
        with pytest.raises(llm_mod.LLMError) as exc:
            llm_mod.chat_complete([{"role": "user", "content": "hi"}], config=cfg)
        assert exc.value.error_kind == expected_kind


# ---------------------------------------------------------------------------
# 5. 运行期 includeThoughts 异常降级熔断（MALFORMED_RESPONSE / empty_response）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fail_exc",
    [
        llm_mod.LLMError("Gemini 返回异常终止 (MALFORMED_RESPONSE)", retryable=True, error_kind="malformed"),
        llm_mod.LLMError("Gemini 返回空响应", retryable=True, error_kind="empty_response"),
    ],
)
def test_google_include_thoughts_runtime_degrade_and_latch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_exc: llm_mod.LLMError
) -> None:
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    _write_compact(
        root,
        {
            "gemini-4-neon": {
                "window": 1048576,
                "reliable_ratio": 1.0,
                "google_thinking_mode": "level",
                "google_include_thoughts": True,
            }
        },
    )
    sleeps: list[float] = []
    monkeypatch.setattr(llm_mod, "_sleep", sleeps.append)

    seen_include: list[bool] = []
    call_count = 0

    def fake_chat_complete(messages, tools=None, **kwargs):
        nonlocal call_count
        call_count += 1
        cfg = kwargs["config"]
        # 通过真实 _google_request 检查当前是否会携带 includeThoughts
        payload, _ = llm_mod._google_request(cfg, messages, tools, kwargs.get("purpose"), kwargs.get("tool_choice"))
        tcfg = (payload.get("generationConfig") or {}).get("thinkingConfig") or {}
        seen_include.append(bool(tcfg.get("includeThoughts")))
        if call_count == 1:
            raise fail_exc
        return {"role": "assistant", "content": "已降级完成"}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat_complete)

    messages = [{"role": "user", "content": "分析这一段"}]
    disabled_set: set[str] = set()
    degraded_notices: list[str] = []
    control = build_control(messages)
    control.google_thoughts_disabled_models = disabled_set
    control.on_thoughts_degraded = degraded_notices.append

    cfg = _google_cfg("gemini-4-neon", "high")
    out = llm_mod.run_tool_loop(
        messages,
        ctx=ToolContext(scope="creative", root=root),
        config=cfg,
        control=control,
    )

    assert out["stopped"] == "done"
    assert out["final"]["content"] == "已降级完成"
    # 第 1 次开启 includeThoughts 失败 → 立即 0 退避关闭重试，不消耗常规重试配额
    assert seen_include == [True, False]
    assert sleeps == []
    assert out["llm_retries"] == 0
    assert len(degraded_notices) == 1
    assert "实时思维流" in degraded_notices[0]
    assert "gemini-4-neon" in disabled_set

    # 同一会话下一回合复用 disabled_set：直接关闭 includeThoughts，不再踩雷
    seen_include.clear()
    messages2 = [{"role": "user", "content": "下一回合"}]
    control2 = build_control(messages2)
    control2.google_thoughts_disabled_models = disabled_set
    out2 = llm_mod.run_tool_loop(
        messages2,
        ctx=ToolContext(scope="creative", root=root),
        config=cfg,
        control=control2,
    )
    assert out2["stopped"] == "done"
    assert seen_include == [False]
