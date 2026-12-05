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
                "efforts": ["low", "medium", "high", "xhigh"],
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

        # Gemini 4 Hydrogen 未声明 efforts：按 S7 不猜 xhigh，安全钳制到 HIGH；effort="none" 发 thinkingBudget=0 且绝不带 includeThoughts
        p_h_xhigh, _ = llm_mod._google_request(
            _google_cfg("gemini-4-hydrogen", "xhigh"), [{"role": "user", "content": "hi"}], None, None, None
        )
        assert p_h_xhigh["generationConfig"] == {
            "thinkingConfig": {"thinkingLevel": "HIGH", "includeThoughts": True}
        }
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

    # 切到 OpenAI Completions 时剥离 text_thought_signature / _ava_text_sig_model / _ava_text_sig_protocol
    oai_cfg = llm_mod.LLMConfig(base_url=ROOT_URL, model="gpt-4o", api_key="sk-test")
    oai_payload, _ = llm_mod._completions_request(oai_cfg, convo, None, None, None)
    oai_asst = oai_payload["messages"][1]
    assert "text_thought_signature" not in oai_asst
    assert "_ava_text_sig_model" not in oai_asst
    assert "_ava_text_sig_protocol" not in oai_asst
    assert "_ava_sig_protocol" not in oai_asst["tool_calls"][0]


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


# ---------------------------------------------------------------------------
# 6. P0-1 / P1-3 / P1-7 / P2-5 回归：跨协议签名隔离、effort_map、0 重试与探针安全写盘
# ---------------------------------------------------------------------------


def test_cross_protocol_thinking_signature_isolation() -> None:
    """Google ↔ Anthropic / Bedrock 双向切换绝不互传异源思考签名。"""
    g_cfg = _google_cfg("gemini-4-neon", "high")
    anth_cfg = llm_mod.LLMConfig(
        base_url="https://api.anthropic.com",
        model="claude-sonnet-4-6",
        api_key="sk-ant-test",
        api_protocol="anthropic-messages",
    )
    bed_cfg = llm_mod.LLMConfig(
        base_url="https://bedrock.example",
        model="anthropic.claude-opus-4-6-v1:0",
        api_key="bk",
        api_protocol="bedrock-converse-stream",
    )

    g_msg = llm_mod._stamp_sig_provenance(
        {
            "role": "assistant",
            "content": "hi",
            "thinking_blocks": [{"type": "thinking", "thinking": "g-think", "signature": "GOOGLE_SIG"}],
        },
        g_cfg,
        None,
    )
    assert g_msg["thinking_blocks"][0]["_ava_sig_protocol"] == "google-generative-ai"

    # Google → Anthropic：剥离 Google 签名与异源 thinking 块
    anth_p, _ = llm_mod._anthropic_request(
        anth_cfg, [{"role": "user", "content": "u"}, g_msg, {"role": "user", "content": "n"}], None, None, None
    )
    assert not any(b.get("signature") == "GOOGLE_SIG" for b in anth_p["messages"][1]["content"])

    # Google → Bedrock Claude：剥离 Google 签名（降级为无签名文本，不发 signature）
    bed_p, _ = llm_mod._bedrock_request(
        bed_cfg, [{"role": "user", "content": "u"}, g_msg, {"role": "user", "content": "n"}], None, None, None
    )
    bed_asst = bed_p["messages"][1]["content"]
    assert not any(
        ((b.get("reasoningContent") or {}).get("reasoningText") or {}).get("signature") == "GOOGLE_SIG"
        for b in bed_asst
    )

    # Anthropic（带戳与历史无戳两种）→ Google：绝不当成 thoughtSignature 发往 Gemini
    anth_stamped = llm_mod._stamp_sig_provenance(
        {
            "role": "assistant",
            "content": "ok",
            "thinking_blocks": [{"type": "thinking", "thinking": "c-think", "signature": "ANTH_SIG_STAMPED"}],
        },
        anth_cfg,
        None,
    )
    anth_legacy = {
        "role": "assistant",
        "content": "ok2",
        "thinking_blocks": [{"type": "thinking", "thinking": "c-legacy", "signature": "ANTH_SIG_LEGACY"}],
    }
    for bad_msg in (anth_stamped, anth_legacy):
        g_p, _ = llm_mod._google_request(
            g_cfg, [{"role": "user", "content": "u"}, bad_msg, {"role": "user", "content": "n"}], None, None, None
        )
        for part in g_p["contents"][1]["parts"]:
            assert "thoughtSignature" not in part

    # Anthropic 同协议回放：保留 Anthropic 签名
    anth_same, _ = llm_mod._anthropic_request(
        anth_cfg, [{"role": "user", "content": "u"}, anth_stamped, {"role": "user", "content": "n"}], None, None, None
    )
    assert anth_same["messages"][1]["content"][0]["signature"] == "ANTH_SIG_STAMPED"


def test_google_thinking_config_effort_map_fallback_and_none(tmp_path: Path) -> None:
    """P1-3：effort_map 为非 Google 参数时回退 Google 路由；显式 None 时直接返回 None 不误开 includeThoughts。"""
    _write_compact(
        tmp_path,
        {
            "gemini-4-neon": {
                "window": 1048576,
                "reliable_ratio": 1.0,
                "google_include_thoughts": True,
                "effort_map": {
                    "low": {"param": "reasoning_effort", "value": "low"},
                    "auto": None,
                },
            }
        },
    )
    assert llm_mod._google_thinking_config("gemini-4-neon", "low", root=tmp_path) == {
        "thinkingLevel": "LOW",
        "includeThoughts": True,
    }
    assert llm_mod._google_thinking_config("gemini-4-neon", "auto", root=tmp_path) is None


def test_google_thoughts_degrade_respects_zero_retry_wrapup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-7：slim wrapup（max_retries=0）遇 MALFORMED_RESPONSE 仅记录熔断不重发二次请求。"""
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    _write_compact(
        root,
        {
            "gemini-4-neon": {
                "window": 1048576,
                "reliable_ratio": 1.0,
                "google_include_thoughts": True,
            }
        },
    )
    monkeypatch.setattr(llm_mod, "_sleep", lambda _s: None)
    monkeypatch.setattr(
        llm_mod,
        "execute_tool",
        lambda n, a, c: {"ok": True, "result": {"text": "ok"}},
    )
    calls = 0

    def fake_chat(messages, tools=None, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "read_artifact", "arguments": '{"path":"a.md"}'}}
                ],
            }
        if calls == 2:
            # 触发 slim wrapup（ttfb_timeout）
            raise llm_mod.LLMError("LLM 请求失败（等待首包超时）", retryable=False, error_kind="ttfb_timeout")
        # 第 3 次是 slim wrapup（max_retries=0）：抛 MALFORMED_RESPONSE 时不得再发起第 4 次请求
        raise llm_mod.LLMError("MALFORMED_RESPONSE", retryable=False, error_kind="malformed")

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    disabled: set[str] = set()
    convo: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
    ctrl = build_control(convo)
    ctrl.google_thoughts_disabled_models = disabled
    out = llm_mod.run_tool_loop(
        convo,
        ctx=ToolContext(scope="creative", root=root),
        config=_google_cfg("gemini-4-neon", "high"),
        control=ctrl,
    )
    assert out["stopped"] == "error"
    assert out["wrapup"] == "failed"
    assert calls == 3
    assert "gemini-4-neon" in disabled


def test_probe_google_thoughts_write_safety(tmp_path: Path) -> None:
    """P2-5：--write 不为未登记模型猜窗口、不无限拼接 _source、瞬时故障不把已准入模型覆写成 false。"""
    from pipeline.agent import probe_google_thoughts as pgt

    _write_compact(
        tmp_path,
        {
            "gemini-4-neon": {
                "window": 1048576,
                "reliable_ratio": 1.0,
                "google_include_thoughts": True,
                "_source": "原始来源。probe_google_thoughts 2026-12-01: 旧记录。",
            },
            "gemini-4-argon": {
                "window": 1048576,
                "reliable_ratio": 1.0,
                "google_include_thoughts": True,
                "_source": "原始来源。",
            },
        },
    )
    results = [
        {
            "model": "gemini-4-neon",
            "thinking_mode": "level",
            "passed": True,
            "inconclusive": False,
            "cases": {
                "case1_short_stream": {"ok": True, "first_think_s": 1.0, "think_chars": 200},
                "case2_tool_signature_replay": {"ok": True},
                "case3_long_context_100k": {"ok": True, "first_think_s": 2.0, "total_s": 10.0},
            },
        },
        {
            "model": "gemini-4-argon",
            "thinking_mode": "level",
            "passed": False,
            "inconclusive": True,
            "cases": {"case1_short_stream": {"ok": False, "error": "429", "transient": True}},
        },
        {
            "model": "gemini-unregistered-x",
            "thinking_mode": "level",
            "passed": True,
            "inconclusive": False,
            "cases": {},
        },
    ]
    pgt._apply_to_compact_json(results, tmp_path)
    pgt._apply_to_compact_json(results, tmp_path)
    data = json.loads((tmp_path / "config" / "agent" / "compact.json").read_text(encoding="utf-8"))
    assert "gemini-unregistered-x" not in data["models"]
    assert data["models"]["gemini-4-argon"]["google_include_thoughts"] is True
    neon_src = data["models"]["gemini-4-neon"]["_source"]
    assert neon_src.count("probe_google_thoughts") == 1
    assert "旧记录" not in neon_src


def test_probe_case1_answer_regex_rejects_false_positive() -> None:
    """二轮 P2-2：复述条件提及四人但给出错误排列时不得误判为答对。"""
    from pipeline.agent import probe_google_thoughts as pgt

    wrong = "条件分析：丁不在4号位，甲不在两端，乙在丙左边。因此唯一排列是：1丙 2乙 3甲 4丁。"
    assert pgt._is_case1_solved(wrong) is False
    assert pgt._is_case1_solved("排除后得唯一排列：\nFINAL: 1丁 2甲 3乙 4丙") is True
    assert pgt._is_case1_solved("唯一合法排列为 1号丁、2号甲、3号乙、4号丙。") is True
