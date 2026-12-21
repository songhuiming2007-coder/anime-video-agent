"""M3 模型认知模态分工测试：PURPOSES / 回落链 / tiering_active / 调用点路由 / `/model` 覆盖与恢复。

纯函数与真实配置 I/O 边界测试；不 mock ffmpeg 或真实模型推理。
"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

import pytest

from pipeline.agent import llm as llm_mod
from pipeline.agent import model_switch as ms
from pipeline.agent.llm import (
    PURPOSES,
    SCOPE_PURPOSE,
    LLMConfig,
    _reset_warn_latch_for_testing,
    _wire_messages,
    load_llm_config,
    purpose_for_scope,
    resolve_config_for_purpose,
    run_tool_loop,
)
from pipeline.agent.session import SessionHost
from pipeline.agent.tools import ToolContext
from tests.test_agent_compact_session import Script, _cfg, _main, _say, _turns
from tests.test_agent_session import FakeChannel, _clean_leases, episode, root  # noqa: F401


@pytest.fixture(autouse=True)
def _reset_env_and_latch(monkeypatch: pytest.MonkeyPatch):
    _reset_warn_latch_for_testing()
    monkeypatch.setenv("AVA_TEST_KEY", "sk-test-m3")
    yield
    _reset_warn_latch_for_testing()


def _write_cfg_root(dirpath: Path, *, model: str = "base-model", models=None) -> Path:
    cfg_dir = dirpath / "config" / "agent"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    data: dict = {
        "base_url": "http://127.0.0.1:9/v1",
        "model": model,
        "api_key_env": "AVA_TEST_KEY",
    }
    if models is not None:
        data["models"] = models
    (dirpath / "config" / "agent.json").write_text(json.dumps(data), encoding="utf-8")
    (cfg_dir / "tools.json").write_text(
        json.dumps({"tools": [
            "read_artifact", "write_episode_file", "list_episodes", "read_status",
            "run_pipeline", "search_notes", "web_search", "web_fetch", "acquire_propose",
            "crawl", "browser", "chrome", "write_memory", "cover_edit", "write_note",
            "bash", "view_image", "fact_add", "create_episode",
        ]}),
        encoding="utf-8",
    )
    return dirpath


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def _capture_urlopen(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    requests: list[dict] = []

    def fake_urlopen(request: urllib.request.Request, timeout: int | None = None):
        requests.append(json.loads(request.data.decode("utf-8")))
        return _FakeResponse(
            json.dumps({"choices": [{"message": {"role": "assistant", "content": "好"}}]}).encode("utf-8")
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return requests


# ---------------------------------------------------------------------------
# 1. PURPOSES / SCOPE_PURPOSE / purpose_for_scope
# ---------------------------------------------------------------------------


def test_purposes_and_scope_mapping_contract() -> None:
    assert PURPOSES == ("reasoning", "writing", "visual_motion", "light")
    assert SCOPE_PURPOSE == {
        "idea": "writing",
        "creative": "writing",
        "asset": "visual_motion",
        "project": "reasoning",
        "pipeline": "light",
    }
    assert purpose_for_scope("creative") == "writing"
    assert purpose_for_scope("idea") == "writing"
    assert purpose_for_scope("asset") == "visual_motion"
    assert purpose_for_scope("project") == "reasoning"
    assert purpose_for_scope("pipeline") == "light"
    # 未知 scope 保守回落到 reasoning，绝不误配弱档
    for unknown in ("", "unknown", "review", "05", "custom"):
        assert purpose_for_scope(unknown) == "reasoning"


# ---------------------------------------------------------------------------
# 2. model_for 逐级回落与向后兼容
# ---------------------------------------------------------------------------


def test_model_for_fallback_chain_and_backwards_compatibility() -> None:
    # ① 空 models：全部回落到单一 model
    plain = LLMConfig(base_url="http://x/v1", model="base", api_key="k")
    for p in (*PURPOSES, None, "unknown"):
        assert plain.model_for(p) == "base"

    # ② 全四档认知模态配置：各司其职，purpose=None 仍返回 base
    full = LLMConfig(
        base_url="http://x/v1",
        model="base",
        api_key="k",
        models={
            "reasoning": "m-reason",
            "writing": "m-write",
            "visual_motion": "m-vis",
            "light": "m-light",
        },
    )
    assert full.model_for("reasoning") == "m-reason"
    assert full.model_for("writing") == "m-write"
    assert full.model_for("visual_motion") == "m-vis"
    assert full.model_for("light") == "m-light"
    assert full.model_for(None) == "base"
    assert full.model_for("unknown") == "base"

    # ③ 老两档配置（reasoning + light）：writing / visual_motion 自动回落到 reasoning
    legacy_two = LLMConfig(
        base_url="http://x/v1",
        model="base",
        api_key="k",
        models={"reasoning": "m-reason", "light": "m-light"},
    )
    assert legacy_two.model_for("reasoning") == "m-reason"
    assert legacy_two.model_for("writing") == "m-reason"
    assert legacy_two.model_for("visual_motion") == "m-reason"
    assert legacy_two.model_for("light") == "m-light"
    assert legacy_two.model_for(None) == "base"

    # ④ 老单档 reasoning 配置：writing / visual_motion 回落 reasoning，light 直落 base（不静默升强）
    legacy_reason_only = LLMConfig(
        base_url="http://x/v1",
        model="base",
        api_key="k",
        models={"reasoning": "m-reason"},
    )
    assert legacy_reason_only.model_for("reasoning") == "m-reason"
    assert legacy_reason_only.model_for("writing") == "m-reason"
    assert legacy_reason_only.model_for("visual_motion") == "m-reason"
    assert legacy_reason_only.model_for("light") == "base"
    assert legacy_reason_only.model_for("pipeline") == "base"

    # ⑤ 仅单配部分专档：已配专档走专档，未配专档经 reasoning 再回落 base
    partial_with_reason = LLMConfig(
        base_url="http://x/v1",
        model="base",
        api_key="k",
        models={"reasoning": "m-reason", "writing": "m-write"},
    )
    assert partial_with_reason.model_for("writing") == "m-write"
    assert partial_with_reason.model_for("visual_motion") == "m-reason"
    assert partial_with_reason.model_for("light") == "base"

    only_writing = LLMConfig(
        base_url="http://x/v1",
        model="base",
        api_key="k",
        models={"writing": "m-write"},
    )
    assert only_writing.model_for("writing") == "m-write"
    assert only_writing.model_for("visual_motion") == "base"
    assert only_writing.model_for("reasoning") == "base"
    assert only_writing.model_for("light") == "base"

    only_visual = LLMConfig(
        base_url="http://x/v1",
        model="base",
        api_key="k",
        models={"visual_motion": "m-vis"},
    )
    assert only_visual.model_for("visual_motion") == "m-vis"
    assert only_visual.model_for("writing") == "base"
    assert only_visual.model_for("reasoning") == "base"
    assert only_visual.model_for("light") == "base"

    # ⑥ 直接构造带空白串的 models（不经 _parse_models）也安全回落
    blank_direct = LLMConfig(
        base_url="http://x/v1",
        model="base",
        api_key="k",
        models={"writing": "   ", "reasoning": "m-reason", "light": " "},
    )
    assert blank_direct.model_for("writing") == "m-reason"
    assert blank_direct.model_for("light") == "base"


# ---------------------------------------------------------------------------
# 3. tiering_active 覆盖任意差异专档
# ---------------------------------------------------------------------------


def test_tiering_active_detects_any_distinct_purpose_tier() -> None:
    assert LLMConfig("http://x/v1", "base", "k").tiering_active is False
    # 全部档位解析为同一个模型 → False
    assert LLMConfig(
        "http://x/v1", "base", "k",
        models={"reasoning": "same", "writing": "same", "visual_motion": "same", "light": "same"},
    ).tiering_active is False
    assert LLMConfig("http://x/v1", "same", "k", models={"reasoning": "same"}).tiering_active is False

    # 仅配 writing 或仅配 visual_motion（reasoning == light == base）→ 仍须判定为 True
    assert LLMConfig("http://x/v1", "base", "k", models={"writing": "m-write"}).tiering_active is True
    assert LLMConfig("http://x/v1", "base", "k", models={"visual_motion": "m-vis"}).tiering_active is True
    assert LLMConfig("http://x/v1", "base", "k", models={"light": "m-light"}).tiering_active is True
    assert LLMConfig("http://x/v1", "base", "k", models={"reasoning": "m-reason"}).tiering_active is True
    assert LLMConfig(
        "http://x/v1", "base", "k",
        models={"reasoning": "base", "light": "base", "writing": "m-write"},
    ).tiering_active is True


# ---------------------------------------------------------------------------
# 4. _parse_models 真实配置 I/O 解析与未知键整段作废守卫
# ---------------------------------------------------------------------------


def test_load_llm_config_parses_all_four_purposes_and_strips_blank(tmp_path: Path, capsys) -> None:
    r = _write_cfg_root(
        tmp_path / "four",
        model="base-model",
        models={
            "reasoning": "  m-reason  ",
            "writing": "m-write",
            "visual_motion": "m-vis",
            "light": "   ",
        },
    )
    cfg = load_llm_config(r)
    assert cfg is not None
    assert cfg.models == {"reasoning": "m-reason", "writing": "m-write", "visual_motion": "m-vis"}
    assert cfg.model_for("light") == "base-model"
    assert cfg.tiering_active is True
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "bad_models",
    [
        {"writing": "m-write", "motion": "m-vis"},      # 错误键名（应为 visual_motion）
        {"writing": "m-write", "adversarial": "m-adv"}, # 旧/非法键名
        {"visual_motion": 42},                           # 非字符串值
        ["writing", "visual_motion"],                    # 非对象
    ],
)
def test_load_llm_config_rejects_unknown_keys_and_warns_accurately(
    tmp_path: Path, capsys, bad_models
) -> None:
    r = _write_cfg_root(tmp_path / "bad", model="base-model", models=bad_models)
    cfg1 = load_llm_config(r)
    cfg2 = load_llm_config(r)
    assert cfg1 is not None and cfg2 is not None
    assert cfg1.models == {} and cfg2.models == {}
    assert cfg1.tiering_active is False
    err = capsys.readouterr().err
    assert err.count("[WARN]") == 1
    assert "两档" not in err
    assert "全部用途都回落到 model" in err
    if isinstance(bad_models, dict):
        assert "visual_motion" in err and "writing" in err


# ---------------------------------------------------------------------------
# 5. run_tool_loop 端到端四模态路由、跨档清洗与跨服务商路由
# ---------------------------------------------------------------------------


def test_run_tool_loop_routes_each_scope_to_modality_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reqs = _capture_urlopen(monkeypatch)
    r = _write_cfg_root(
        tmp_path,
        model="base-model",
        models={
            "reasoning": "m-reason",
            "writing": "m-write",
            "visual_motion": "m-vis",
            "light": "m-light",
        },
    )
    cfg = load_llm_config(r)
    assert cfg is not None

    expected_by_scope = {
        "creative": "m-write",
        "idea": "m-write",
        "asset": "m-vis",
        "project": "m-reason",
        "pipeline": "m-light",
        "unrecognized_scope": "m-reason",
    }
    for scope, expected_model in expected_by_scope.items():
        run_tool_loop(
            [{"role": "user", "content": f"hi from {scope}"}],
            ctx=ToolContext(scope=scope, root=r),
            config=cfg,
        )
        assert reqs[-1]["model"] == expected_model, scope


def test_wire_messages_sanitizes_across_new_modality_tiers() -> None:
    history = [
        {
            "role": "assistant",
            "content": "文案思考",
            "reasoning_content": "writing-private-thought",
            "_ava_tier": "writing",
        }
    ]
    same = _wire_messages(history, "writing")
    assert same[0]["reasoning_content"] == "writing-private-thought"
    assert "_ava_tier" not in same[0]

    for other in ("visual_motion", "reasoning", "light", None):
        cross = _wire_messages(history, other)
        assert cross[0] == {"role": "assistant", "content": "文案思考"}, other


def test_resolve_config_for_purpose_routes_cross_provider_modalities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pipeline.agent import auth as auth_mod

    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    auth_file = tmp_path / "config" / "auth.local.json"
    monkeypatch.setenv("AVA_AUTH_PATH", str(auth_file))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    auth_mod.complete_auth_flow(
        "anthropic",
        {"mode": "api_key", "api_key": "sk-ant-test", "base_url": "http://127.0.0.1:9/anth", "skip_probe": True},
        root=tmp_path,
    )
    auth_mod.complete_auth_flow(
        "google",
        {"mode": "api_key", "api_key": "AIza-test", "base_url": "http://127.0.0.1:9/v1beta", "skip_probe": True},
        root=tmp_path,
    )

    # 单端点配置（非 CLIProxyAPI 8317 多厂商网关）：带 <provider>/ 前缀的专档与回落档自动切向已登录服务商
    cfg = LLMConfig(
        base_url="http://127.0.0.1:9/v1",
        model="local-base",
        api_key="sk-local",
        models={
            "reasoning": "anthropic/claude-opus-4-6",
            "visual_motion": "google/gemini-2.5-pro",
            "light": "local-fast",
        },
    )
    # writing 未单配 → 回落到 reasoning（anthropic/claude-opus-4-6）并跨服务商路由
    w_cfg = resolve_config_for_purpose(cfg, "writing", root=tmp_path)
    assert w_cfg.provider == "anthropic"
    assert w_cfg.api_protocol == "anthropic-messages"
    assert w_cfg.wire_model_for("writing") == "claude-opus-4-6"

    v_cfg = resolve_config_for_purpose(cfg, "visual_motion", root=tmp_path)
    assert v_cfg.provider == "google"
    assert v_cfg.api_protocol == "google-generative-ai"
    assert v_cfg.wire_model_for("visual_motion") == "gemini-2.5-pro"

    l_cfg = resolve_config_for_purpose(cfg, "light", root=tmp_path)
    assert l_cfg is cfg
    assert l_cfg.wire_model_for("light") == "local-fast"


# ---------------------------------------------------------------------------
# 6. 显式调用点审计：adversarial / fact_review / notes_review / compact / titles
# ---------------------------------------------------------------------------


def test_notes_review_passes_reasoning_purpose_and_reports_reasoning_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pipeline import notes_review as nr

    seen: list[str | None] = []
    cfg = LLMConfig(
        base_url="http://x/v1",
        model="base-model",
        api_key="k",
        models={"reasoning": "m-reason", "writing": "m-write", "light": "m-light"},
    )
    monkeypatch.setattr(llm_mod, "load_llm_config", lambda root=None: cfg)

    def fake_chat(messages, **kw):
        seen.append(kw.get("purpose"))
        return {"content": json.dumps({"items": []})}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    sec = nr.Section("S01E01", "标题", 1, "1. 场景\n")
    nr.llm_review("测试番", sec, [(1.0, "台词")])
    assert seen == ["reasoning"]


def test_compaction_summarizer_uses_light_purpose_while_window_uses_scope_model(
    root: Path, episode: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    _cfg(root)
    # 写四档配置：creative 的 writing 档映射到 mock-model（窗口表已登记），light 档映射到 cheap-summarizer
    agent_cfg = json.loads((root / "config" / "agent.json").read_text(encoding="utf-8"))
    agent_cfg["models"] = {
        "reasoning": "mock-model",
        "writing": "mock-model",
        "visual_motion": "vis-model",
        "light": "cheap-summarizer",
    }
    (root / "config" / "agent.json").write_text(json.dumps(agent_cfg), encoding="utf-8")

    script = Script(replies=[_say("答" * 100) for _ in range(5)], summaries=[_say("摘要正文")])
    host, session, messages, tracker = _main(root, episode, monkeypatch, script)
    _turns(session, messages, tracker, root, 5)

    assert script.main[-1]["purpose"] == "writing"
    result = session.compact(messages, tracker=tracker, root=root, scope="creative")
    assert result["ok"], result
    assert script.summarizer[-1]["purpose"] == "light"
    assert script.summarizer[-1]["config"].model_for("light") == "cheap-summarizer"

    # 会话显式 /model 钉死模型时，摘要器也跟着钉死（不静默走 cheap-summarizer）
    host.set_model_override(ms.Override(model="mock-model"))
    assert host.effective_llm_config(root).model_for("light") == "mock-model"


def test_session_titles_uses_light_purpose(monkeypatch: pytest.MonkeyPatch) -> None:
    from pipeline.agent import session_titles

    seen: list[str | None] = []
    cfg = LLMConfig("http://x/v1", "base", "k", models={"writing": "m-write", "light": "m-light"})

    def fake_chat(messages, **kw):
        seen.append(kw.get("purpose"))
        return {"role": "assistant", "content": "测试标题"}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    title = session_titles.generate("写一期脚本", "好的", None, "creative", config=cfg)
    assert title == "测试标题"
    assert seen == ["light"]


# ---------------------------------------------------------------------------
# 7. model_switch：/model <name> 钉死、/model default & /model reset 恢复分档与状态展示
# ---------------------------------------------------------------------------


TIERED = LLMConfig(
    base_url="http://x/v1",
    model="base-model",
    api_key="k",
    models={
        "reasoning": "m-reason",
        "writing": "m-write",
        "visual_motion": "m-vis",
        "light": "m-light",
    },
)
AVAILABLE = ["base-model", "m-reason", "m-write", "m-vis", "m-light", "kimi-k3"]


def _fetch_all(_cfg: LLMConfig) -> list[str]:
    return list(AVAILABLE)


def test_model_switch_pin_clears_all_four_tiers_and_default_or_reset_restores() -> None:
    # ① 默认未覆盖：按用途路由四档
    o0 = ms.Override()
    eff0 = ms.effective_config(TIERED, o0)
    assert eff0 is TIERED and eff0.tiering_active is True
    assert eff0.model_for("writing") == "m-write"
    assert eff0.model_for("visual_motion") == "m-vis"
    assert eff0.model_for("light") == "m-light"

    # ② /model kimi-k3：清空分档表，四档全钉死在 kimi-k3，无静默回退
    o_pinned, pin_text = ms.run_command("/model kimi-k3", TIERED, o0, "writing", models_fetcher=_fetch_all)
    assert o_pinned == ms.Override(model="kimi-k3")
    assert "已暂停多用途分档" in pin_text and "/model default" in pin_text
    eff_pinned = ms.effective_config(TIERED, o_pinned)
    assert eff_pinned is not None
    assert eff_pinned.models == {}
    assert eff_pinned.tiering_active is False
    for p in (*PURPOSES, None):
        assert eff_pinned.model_for(p) == "kimi-k3"

    # ③ /model default 恢复多模态分档，同时不丢失 reasoning_effort
    o_with_effort = ms.Override(model="kimi-k3", reasoning_effort="high")
    o_restored, restore_text = ms.run_command(
        "/model default", TIERED, o_with_effort, "writing", models_fetcher=_fetch_all
    )
    assert o_restored == ms.Override(model=None, reasoning_effort="high")
    assert "m-write" in restore_text and "已恢复多用途分档" in restore_text and "writing（文案叙事）" in restore_text
    eff_restored = ms.effective_config(TIERED, o_restored)
    assert eff_restored is not None
    assert eff_restored.tiering_active is True
    assert eff_restored.model_for("writing") == "m-write"
    assert eff_restored.model_for("visual_motion") == "m-vis"
    assert eff_restored.reasoning_effort == "high"

    # ④ /model reset 与大小写变体等价于 /model default
    for cmd in ("/model reset", "/model RESET", "/model DEFAULT"):
        o_back, back_text = ms.run_command(cmd, TIERED, o_pinned, "visual_motion", models_fetcher=_fetch_all)
        assert o_back.model is None
        assert "m-vis" in back_text and "visual_motion（视觉动效）" in back_text
        assert ms.effective_config(TIERED, o_back).tiering_active is True


def test_model_status_reports_active_purpose_tier_and_preserves_describe_keys() -> None:
    # describe() 保持协议 ready/model_config 精确四键契约不变
    info_write = ms.describe(TIERED, ms.Override(), "writing")
    assert set(info_write) == {"model", "reasoning_effort", "model_source", "effort_source"}
    assert info_write["model"] == "m-write" and info_write["model_source"] == "default"

    info_vis = ms.describe(TIERED, ms.Override(), "visual_motion")
    assert info_vis["model"] == "m-vis"

    # /model 列表回显：分档生效时展示当前用途标签与四档映射
    _, status_active = ms.run_command("/model", TIERED, ms.Override(), "writing", models_fetcher=_fetch_all)
    assert "当前模型：m-write（默认配置" in status_active
    assert "当前用途：writing（文案叙事）" in status_active
    assert "多用途分档生效" in status_active
    assert "visual_motion=m-vis" in status_active and "light=m-light" in status_active
    assert "● m-write" in status_active

    # /model 列表回显：本会话钉死单一模型时明确告知分档已暂停与恢复命令
    _, status_pinned = ms.run_command(
        "/model", TIERED, ms.Override(model="kimi-k3"), "visual_motion", models_fetcher=_fetch_all
    )
    assert "当前模型：kimi-k3（本会话设置" in status_pinned
    assert "当前用途：visual_motion（视觉动效）" in status_pinned
    assert "多用途分档已暂停" in status_pinned
    assert "/model default" in status_pinned
    assert "● kimi-k3" in status_pinned

    # 单模型无 purpose 时不输出多余分档噪音
    plain = LLMConfig("http://x/v1", "base-model", "k")
    assert ms.describe_tier_status(plain, ms.Override(), None) is None
    assert "未启用分档" in (ms.describe_tier_status(plain, ms.Override(), "writing") or "")


def test_session_host_roundtrip_pin_then_reset_persists_cleanly(tmp_path: Path) -> None:
    ep = tmp_path / "ep"
    ep.mkdir()
    host = SessionHost(ep, channel=FakeChannel())
    host.sid = "sid-m3"

    pinned, _ = ms.run_command("/model kimi-k3", TIERED, host.model_override, "writing", models_fetcher=_fetch_all)
    host.set_model_override(pinned)
    assert ms.load(ep, "sid-m3")[0] == ms.Override(model="kimi-k3")

    restored, _ = ms.run_command("/model reset", TIERED, host.model_override, "writing", models_fetcher=_fetch_all)
    host.set_model_override(restored)
    assert ms.load(ep, "sid-m3")[0] == ms.Override()
    assert ms.effective_config(TIERED, host.model_override).tiering_active is True


def test_protocol_scope_asset_updates_model_config_and_resets_via_default(
    root: Path, episode: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    from pipeline import paths as paths_mod
    from pipeline.agent import protocol as proto

    agent_cfg = {
        "base_url": "http://127.0.0.1:9/v1",
        "model": "base-model",
        "api_key_env": "AVA_TEST_KEY",
        "models": {
            "reasoning": "m-reason",
            "writing": "m-write",
            "visual_motion": "m-vis",
            "light": "m-light",
        },
    }
    (root / "config" / "agent.json").write_text(json.dumps(agent_cfg), encoding="utf-8")
    monkeypatch.setattr(paths_mod, "ROOT", root)
    monkeypatch.setattr(ms, "list_models", _fetch_all)

    class _Writer:
        def __init__(self) -> None:
            self.frames: list[dict] = []

        def send(self, frame: dict) -> None:
            self.frames.append(frame)

    host = SessionHost(episode, root=root, channel=FakeChannel())
    writer = _Writer()
    slots: dict = {"scope_override": None}

    # 默认 creative 阶段 → writing 档
    assert proto._model_info(host, episode, None)["model"] == "m-write"

    # command{scope: asset} → 刷新 model_config 为 visual_motion 档
    proto._run_command(host, writer, slots, {"name": "scope", "arg": "asset"}, "r-scope", ep_dir=episode)
    cfg_frames = [f for f in writer.frames if f.get("t") == "model_config"]
    assert cfg_frames and cfg_frames[-1]["model"] == "m-vis"

    # /model kimi-k3 → 钉死单一模型；/model default → 恢复 asset 对应的 visual_motion 档
    ok1, txt1 = proto._apply_model_line(host, episode, None, "/model kimi-k3")
    assert ok1 and "已暂停多用途分档" in txt1
    assert proto._model_info(host, episode, None)["model"] == "kimi-k3"

    ok2, txt2 = proto._apply_model_line(host, episode, None, "/model default")
    assert ok2 and "m-vis" in txt2 and "visual_motion" in txt2
    assert proto._model_info(host, episode, None)["model"] == "m-vis"

    # command{scope: auto} → 回到 creative 对应的 writing 档
    proto._run_command(host, writer, slots, {"name": "scope", "arg": "auto"}, "r-auto", ep_dir=episode)
    cfg_frames = [f for f in writer.frames if f.get("t") == "model_config"]
    assert cfg_frames[-1]["model"] == "m-write"
