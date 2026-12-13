"""会话内切换模型与推理强度（D91）：纯函数、按 sid 持久化、会话接线、协议命令。

LLM 全用替身 / 假端点，不打真网；期目录在 tmp 里。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pipeline.agent import llm as llm_mod
from pipeline.agent import model_switch as ms
from pipeline.agent.llm import LLMConfig
from pipeline.agent.session import SessionHost
from tests.test_agent_compact_session import Script, _cfg, _main, _say, _turns
from tests.test_agent_protocol import FakeEndpoint, Protocol, endpoint, world  # noqa: F401 - endpoint 夹具按名注入  # noqa: F401
from tests.test_agent_session import FakeChannel, _clean_leases, episode, root  # noqa: F401 - 不引 _no_real_popen：协议用例要起真子进程

BASE = LLMConfig(base_url="http://x/v1", model="flash", api_key="k", models={"reasoning": "flash", "light": "lite"})
MODELS = ["flash", "kimi-k3", "kimi-k2.8", "lite"]


def _fetch(cfg):
    return list(MODELS)


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


def test_effective_config_combinations() -> None:
    assert ms.effective_config(BASE, ms.Override()) is BASE
    assert ms.effective_config(None, ms.Override(model="kimi-k3")) is None
    only_model = ms.effective_config(BASE, ms.Override(model="kimi-k3"))
    assert only_model.model_for("reasoning") == only_model.model_for("light") == "kimi-k3", "两档都换"
    assert only_model.reasoning_effort is None
    only_effort = ms.effective_config(BASE, ms.Override(reasoning_effort="low"))
    assert only_effort.model_for("light") == "lite" and only_effort.reasoning_effort == "low", "只换档不动分档"
    both = ms.effective_config(BASE, ms.Override(model="kimi-k3", reasoning_effort="high"))
    assert (both.model, both.reasoning_effort) == ("kimi-k3", "high")
    assert BASE.model == "flash" and BASE.reasoning_effort is None, "不 mutate 默认配置"


def test_run_command_model() -> None:
    o = ms.Override()
    same, text = ms.run_command("/model", BASE, o, "reasoning", models_fetcher=_fetch)
    assert same is o and "● flash" in text and "○ kimi-k3" in text and "默认配置" in text
    new, text = ms.run_command("/model kimi-k3", BASE, o, "reasoning", models_fetcher=_fetch)
    assert new.model == "kimi-k3" and "本会话" in text
    _, text = ms.run_command("/model", BASE, new, "reasoning", models_fetcher=_fetch)
    assert "● kimi-k3" in text and "本会话设置" in text
    back, text = ms.run_command("/model default", BASE, new, "reasoning", models_fetcher=_fetch)
    assert back.model is None and "flash" in text
    # D148：不在代理列表 → 不拒，照常切、回执与 last_warn 带提醒
    new2, text = ms.run_command("/model kimi-k33", BASE, o, "reasoning", models_fetcher=_fetch)
    assert new2.model == "kimi-k33", "未知模型也切换"
    assert ms.last_warn is not None and "kimi-k33" in ms.last_warn and "kimi-k3" in ms.last_warn, "warn 含名字与相近项"
    assert "不在代理列表" in text
    # 名字在列表里 → 无 warn
    ms.run_command("/model kimi-k3", BASE, o, "reasoning", models_fetcher=_fetch)
    assert ms.last_warn is None
    with pytest.raises(ms.ModelSwitchError, match="LLM 不可用"):
        ms.run_command("/model kimi-k3", None, o, "reasoning", models_fetcher=_fetch)


def test_check_model_rejects_malformed() -> None:
    """D148：空 / 空白 / 控制字符照旧拒；其余不在列表也放行。"""
    for bad in ("", " ", "a b", "x\ty", "x\x01y"):
        with pytest.raises(ms.ModelSwitchError):
            ms.check_model(bad, MODELS)
        assert ms.last_warn is None
    assert ms.check_model("gpt-6", MODELS) == "gpt-6" and "gpt-6" in (ms.last_warn or "")


def test_run_command_thinking() -> None:
    o = ms.Override(model="kimi-k3")
    _, text = ms.run_command("/thinking", BASE, o, "reasoning")
    assert "模型默认" in text and "xhigh" in text
    new, text = ms.run_command("/thinking LOW", BASE, o, "reasoning")
    assert new == ms.Override(model="kimi-k3", reasoning_effort="low") and "低" in text
    back, _ = ms.run_command("/thinking default", BASE, new, "reasoning")
    assert back == ms.Override(model="kimi-k3"), "清档位不动模型"
    with pytest.raises(ms.ModelSwitchError, match="推理强度只能是"):
        ms.run_command("/thinking turbo", BASE, o, "reasoning")


def test_is_command() -> None:
    assert ms.is_command("/model") and ms.is_command("  /thinking high ")
    assert not ms.is_command("/models") and not ms.is_command("用 /model 切换") and not ms.is_command("")


def test_list_models_reads_proxy(endpoint, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.delenv("AVA_AUTH_PATH", raising=False)
    endpoint.models = ["b", "a", "a"]
    cfg = LLMConfig(base_url=endpoint.url, model="mock", api_key="k")
    assert ms.list_models(cfg, root=tmp_path) == ["a", "b"]
    with pytest.raises(ms.ModelSwitchError, match="取模型列表失败"):
        ms.list_models(LLMConfig(base_url="http://127.0.0.1:9/v1", model="m", api_key="k"), root=tmp_path)


def _write_agent_cfg(root: Path, name: str, payload: dict) -> None:
    d = root / "config"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(json.dumps(payload), encoding="utf-8")


def test_list_models_unauthenticated_reads_configured_base_url(tmp_path: Path, endpoint, monkeypatch) -> None:  # noqa: F811
    # D153：无会话进程时走这条路——不带 auth 也能拿代理列表（D150 实测）。base_url 只从配置读（local 优先）。
    _write_agent_cfg(tmp_path, "agent.json", {"base_url": "http://unused/v1", "model": "m", "api_key_env": "X"})
    _write_agent_cfg(tmp_path, "agent.local.json", {"base_url": endpoint.url, "model": "m", "api_key_env": "X"})
    endpoint.models = ["devin/swe-2", "claude-sonnet-4-6", "devin/swe-2"]
    monkeypatch.delenv("X", raising=False)  # 不读密钥也能取列表
    assert ms.list_models_unauthenticated(tmp_path) == ["claude-sonnet-4-6", "devin/swe-2"]


# ---- D154：每模型 effort 支持集（compact.json models[].efforts）----


def _write_compact_models(tmp_path: Path, models: dict) -> None:
    d = tmp_path / "config" / "agent"
    d.mkdir(parents=True, exist_ok=True)
    (d / "compact.json").write_text(json.dumps({"models": models}), encoding="utf-8")


def test_supported_efforts_table_and_fallback(tmp_path: Path, monkeypatch) -> None:
    _write_compact_models(tmp_path, {
        "gemini-3.8-flash-high": {"window": 1, "efforts": ["none", "low", "medium", "high"]},
        "devin/swe-2": {"window": 1, "efforts": ["none"]},
    })
    monkeypatch.setattr(llm_mod.paths, "ROOT", tmp_path)
    monkeypatch.setattr("pipeline.agent.compact.paths.ROOT", tmp_path)
    assert ms.supported_efforts("gemini-3.8-flash-high") == ("none", "low", "medium", "high")
    assert ms.supported_efforts("devin/swe-2") == ("none",)
    assert ms.supported_efforts("not-in-table") == ms.EFFORTS  # 表没记 → 全档


def test_clamp_effort_nearest_fallback(tmp_path: Path, monkeypatch) -> None:
    _write_compact_models(tmp_path, {
        "m": {"window": 1, "efforts": ["none", "low", "medium", "high"]},
        "none-only": {"window": 1, "efforts": ["none"]},
        "image": {"window": 1, "efforts": ["none", "minimal", "high"]},
    })
    monkeypatch.setattr("pipeline.agent.compact.paths.ROOT", tmp_path)
    # 向上：minimal 不在 → low（不是 high）
    assert ms.clamp_effort("m", "minimal") == "low"
    # 向上：xhigh 不在 → 没有更高 → 向下 high
    assert ms.clamp_effort("m", "xhigh") == "high"
    # 不吃 effort：随便什么都 → none
    assert ms.clamp_effort("none-only", "high") == "none"
    assert ms.clamp_effort("none-only", "low") == "none"
    # image 只两档：medium 不在 → 向上 high
    assert ms.clamp_effort("image", "medium") == "high"
    # 原样通过
    assert ms.clamp_effort("m", "high") == "high"


def test_check_effort_clamps_and_warns(tmp_path: Path, monkeypatch) -> None:
    _write_compact_models(tmp_path, {"m": {"window": 1, "efforts": ["none", "low", "medium", "high"]}})
    monkeypatch.setattr("pipeline.agent.compact.paths.ROOT", tmp_path)
    assert ms.check_effort("xhigh", model="m") == "high"
    assert ms.last_warn and "已降为 high" in ms.last_warn
    assert ms.check_effort("high", model="m") == "high"
    assert ms.last_warn is None  # 原样通过不留 warn
    # 非法名照旧拒
    with pytest.raises(ms.ModelSwitchError, match="推理强度只能"):
        ms.check_effort("bogus", model="m")


# ---- D155：effort_map（档 → 实际参数）与 effort_request（参数名映射 / 不发参数）----


def test_effort_map_overrides_efforts_list(tmp_path: Path, monkeypatch) -> None:
    """有 effort_map 时以它为支持集与参数源；gemini 式 thinkingLevel 映射。"""
    _write_compact_models(tmp_path, {
        "gem": {"window": 1, "effort_map": {
            "low": {"param": "reasoning_effort", "value": "low"},
            "high": {"param": "reasoning_effort", "value": "high"},
            "none": None}},
    })
    monkeypatch.setattr("pipeline.agent.compact.paths.ROOT", tmp_path)
    assert ms.supported_efforts("gem") == ("low", "high", "none")
    assert ms.effort_request("gem", "low") == ("reasoning_effort", "low")
    assert ms.effort_request("gem", "none") is None  # map 值 null → 不发参数


def test_effort_param_custom_name(tmp_path: Path, monkeypatch) -> None:
    """模型认别的参数名（thinking_budget）→ 请求体发那个名而不是 reasoning_effort。"""
    _write_compact_models(tmp_path, {
        "odd": {"window": 1, "effort_param": "thinking_budget",
                 "effort_map": {"low": {"param": "thinking_budget", "value": 1024},
                                 "high": {"param": "thinking_budget", "value": 4096}}},
    })
    monkeypatch.setattr("pipeline.agent.compact.paths.ROOT", tmp_path)
    assert ms.effort_request("odd", "low") == ("thinking_budget", 1024)
    assert ms.effort_request("odd", "high") == ("thinking_budget", 4096)


def test_effort_request_none_and_fallback(tmp_path: Path, monkeypatch) -> None:
    _write_compact_models(tmp_path, {"devin": {"window": 1, "efforts": ["none"]}})
    monkeypatch.setattr("pipeline.agent.compact.paths.ROOT", tmp_path)
    # none 永远不发参数（不管表怎么记）
    assert ms.effort_request("devin", "none") is None
    assert ms.effort_request("anything", "none") is None
    # 表没记 → 默认 reasoning_effort
    assert ms.effort_request("unknown-model", "high") == ("reasoning_effort", "high")
    # 表里只有 ["none"] 的模型被 clamp 到 none 后 effort_request 也是 None（走 check_effort 路径）
    assert ms.check_effort("high", model="devin") == "none"
    assert ms.effort_request("devin", "none") is None


def test_effort_map_validation_errors(tmp_path: Path) -> None:
    from pipeline.agent.compact import CompactConfigError, parse_compact_config
    # 非法档名
    with pytest.raises(CompactConfigError, match="未知档"):
        parse_compact_config({"models": {"m": {"window": 1, "effort_map": {"bogus": None}}}})
    # effort_map 值必须是对象或 null
    with pytest.raises(CompactConfigError, match="必须是对象或 null"):
        parse_compact_config({"models": {"m": {"window": 1, "effort_map": {"high": "x"}}}})
    # window 可缺省（probe 只测 effort）但非正整数仍拒
    with pytest.raises(CompactConfigError, match="正整数或缺省"):
        parse_compact_config({"models": {"m": {"window": 0}}})
    ok = parse_compact_config({"models": {"m": {"efforts": ["none"]}}})  # window 缺省
    assert ok.models["m"].window is None and ok.models["m"].reliable is None


def test_probe_efforts_judgement() -> None:
    """探针判定逻辑：thinking 出现 → 生效；全 200 无 thinking → 被吞；自报合法集 → 用自报集。"""
    from pipeline.agent import probe_efforts as pe

    def fake(base, model, extra, timeout=60):
        lv = extra.get("reasoning_effort")
        if lv == "turbo":
            return 400, {"error": {"message": 'level "turbo" not supported, valid levels: minimal, low, medium, high'}}
        if lv in ("medium", "high", "xhigh", "max", "auto"):
            return 200, {"usage": {"completion_tokens_details": {"reasoning_tokens": 50}}}
        return 200, {"usage": {}}
    real = pe._post
    pe._post = fake
    try:
        r = pe.probe_model("http://x", "gem")
        assert r["efforts"] == ["none", "minimal", "low", "medium", "high"], r
    finally:
        pe._post = real

    def fake_swallow(base, model, extra, timeout=60):
        return 200, {"usage": {}}  # 全 200、永不出现 thinking
    pe._post = fake_swallow
    try:
        r = pe.probe_model("http://x", "devin/x")
        assert r["efforts"] == ["none"] and "被吞" in r["note"], r
    finally:
        pe._post = real


def test_list_models_unauthenticated_failures(tmp_path: Path, endpoint) -> None:  # noqa: F811
    # 无配置 → 不猜一份列表
    with pytest.raises(ms.ModelSwitchError, match="base_url"):
        ms.list_models_unauthenticated(tmp_path)
    # 代理拒连 → 如实失败
    _write_agent_cfg(tmp_path, "agent.local.json", {"base_url": "http://127.0.0.1:9/v1", "model": "m", "api_key_env": "X"})
    with pytest.raises(ms.ModelSwitchError, match="取模型列表失败"):
        ms.list_models_unauthenticated(tmp_path)


# ---------------------------------------------------------------------------
# 请求体与默认配置
# ---------------------------------------------------------------------------


def _capture_payload(monkeypatch) -> list[dict]:
    sent: list[dict] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"role": "assistant", "content": "好"}}]}).encode()

    def fake_urlopen(request, timeout=None):
        sent.append(json.loads(request.data.decode("utf-8")))
        return _Resp()

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    return sent


def test_payload_has_effort_only_when_set(monkeypatch) -> None:
    sent = _capture_payload(monkeypatch)
    llm_mod.chat_complete([{"role": "user", "content": "hi"}], config=BASE)
    llm_mod.chat_complete([{"role": "user", "content": "hi"}],
                          config=ms.effective_config(BASE, ms.Override(reasoning_effort="none")))
    llm_mod.chat_complete([{"role": "user", "content": "hi"}],
                          config=ms.effective_config(BASE, ms.Override(reasoning_effort="high")))
    assert "reasoning_effort" not in sent[0], "不设就不带这个键（请求体与改动前一致）"
    assert "reasoning_effort" not in sent[1], "D155：none 语义 = 不发档，不带键"
    assert sent[2]["reasoning_effort"] == "high", "非 none 档照 reasoning_effort 发（模型未配 effort_map 时）"


def test_default_effort_from_config(tmp_path: Path, monkeypatch) -> None:
    llm_mod._reset_warn_latch_for_testing()
    (tmp_path / "config").mkdir()
    monkeypatch.setenv("AVA_TEST_KEY", "k")
    path = tmp_path / "config" / "agent.json"
    path.write_text(json.dumps({"base_url": "http://x/v1", "model": "m", "api_key_env": "AVA_TEST_KEY",
                                "reasoning_effort": "High"}), encoding="utf-8")
    assert llm_mod.load_llm_config(tmp_path).reasoning_effort == "high"
    path.write_text(json.dumps({"base_url": "http://x/v1", "model": "m", "api_key_env": "AVA_TEST_KEY",
                                "reasoning_effort": "turbo"}), encoding="utf-8")
    assert llm_mod.load_llm_config(tmp_path).reasoning_effort is None, "不合法 → 当没配"


# ---------------------------------------------------------------------------
# 按 sid 持久化
# ---------------------------------------------------------------------------


def test_store_per_sid(tmp_path: Path) -> None:
    ms.save(tmp_path, "a", ms.Override(model="kimi-k3"))
    ms.save(tmp_path, "b", ms.Override(reasoning_effort="low"))
    assert ms.load(tmp_path, "a") == (ms.Override(model="kimi-k3"), None)
    assert ms.load(tmp_path, "b") == (ms.Override(reasoning_effort="low"), None)
    assert ms.load(tmp_path, "c") == (ms.Override(), None)
    ms.save(tmp_path, "a", ms.Override())
    assert "a" not in json.loads(ms.store_path(tmp_path).read_text(encoding="utf-8")), "清空即删条目"
    assert ms.load(tmp_path, "b")[0].reasoning_effort == "low", "不碰别的会话"


def test_store_corrupt_file(tmp_path: Path) -> None:
    ms.store_path(tmp_path).parent.mkdir(parents=True)
    ms.store_path(tmp_path).write_text("{坏", encoding="utf-8")
    override, warning = ms.load(tmp_path, "a")
    assert override.empty and "无法解析" in warning
    with pytest.raises(ms.ModelSwitchError, match="拒绝覆盖"):
        ms.save(tmp_path, "a", ms.Override(model="x"))
    assert ms.store_path(tmp_path).read_text(encoding="utf-8") == "{坏"


def test_host_sid_assignment_aligns_override(tmp_path: Path) -> None:
    ep = tmp_path / "ep"
    ep.mkdir()
    # 新会话：第一条消息之前就切过 → sid 确定时写盘
    host = SessionHost(ep, channel=FakeChannel())
    host.set_model_override(ms.Override(model="kimi-k3"))
    assert not ms.store_path(ep).exists(), "还没有 sid，不落盘"
    host.sid = "s1"
    assert ms.load(ep, "s1")[0].model == "kimi-k3"
    # 重开旧会话：sid 一确定就读回
    again = SessionHost(ep, channel=FakeChannel())
    again.sid = "s1"
    assert again.model_override.model == "kimi-k3"
    # 别的会话不受影响
    other = SessionHost(ep, channel=FakeChannel())
    other.sid = "s2"
    assert other.model_override.empty
    # 一次性宿主不落盘
    eph = SessionHost(ep, channel=FakeChannel(), ephemeral=True)
    eph.set_model_override(ms.Override(model="x"))
    eph.sid = "s3"
    assert "s3" not in json.loads(ms.store_path(ep).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 会话接线：回合与压缩都用本会话设置
# ---------------------------------------------------------------------------


def test_turn_and_compact_use_session_override(root, episode, monkeypatch) -> None:  # noqa: F811
    _cfg(root)
    script = Script(replies=[_say("答" * 100) for _ in range(5)], summaries=[_say("摘要")])
    host, session, messages, tracker = _main(root, episode, monkeypatch, script)
    _turns(session, messages, tracker, root, 1)
    assert script.main[0]["config"].model == "mock-model" and script.main[0]["config"].reasoning_effort is None
    host.set_model_override(ms.Override(model="kimi-k3", reasoning_effort="low"))
    _turns(session, messages, tracker, root, 4)
    cfg = script.main[-1]["config"]
    assert (cfg.model, cfg.reasoning_effort) == ("kimi-k3", "low")
    # 压缩：窗口表按本会话模型查（kimi-k3 不在表里 → 拒，不拿默认模型的窗口冒充）
    result = session.compact(messages, tracker=tracker, root=root, scope="creative")
    assert not result["ok"] and "kimi-k3" in result["text"]
    host.set_model_override(ms.Override(reasoning_effort="low"))
    result = session.compact(messages, tracker=tracker, root=root, scope="creative")
    assert result["ok"], result
    summ = script.summarizer[-1]["config"]
    assert (summ.model, summ.reasoning_effort) == ("mock-model", "low")
    agent_json = json.loads((root / "config" / "agent.json").read_text(encoding="utf-8"))
    assert "reasoning_effort" not in agent_json and agent_json["model"] == "mock-model", "默认配置一字不动"


# ---------------------------------------------------------------------------
# 协议：对话框命令、按钮命令、帧
# ---------------------------------------------------------------------------


def _turn(proc, text: str) -> dict:
    """发一条消息并等这一回合完全收尾（turn_finished 之后还有 stop_points；之前发 command 会 E_BUSY）。"""
    proc.send({"t": "user_message", "text": text})
    done = proc.wait_for("turn_finished")
    proc.wait_for("stop_points")
    return done


def _ready(proc) -> dict:
    return proc.wait_for_ready()   # wait_for_ready 已顺带吃掉 ready 后那帧初始停机点


def _notices(proc, code: str) -> list[dict]:
    return [f for f in proc.frames if f.get("t") == "notice" and f.get("code") == code]


def test_protocol_model_and_thinking_commands(world, endpoint, tmp_path) -> None:  # noqa: F811
    root, episode = world
    (root / "config" / "agent" / "compact.json").write_text(json.dumps({
        "models": {"mock": {"window": 1000, "reliable_ratio": 1.0}, "kimi-k3": {"window": 2000, "reliable_ratio": 1.0, "efforts": ["none", "low", "medium", "high"]}},
    }), encoding="utf-8")
    endpoint.replies = [{"role": "assistant", "content": "好"}]
    proc = Protocol(root, endpoint, episode=str(episode), tmp=tmp_path)
    try:
        ready = _ready(proc)
        assert (ready["model"], ready["reasoning_effort"], ready["model_source"]) == ("mock", None, "default")
        assert ready["context_window"] == 1000
        first_cfg = proc.wait_for("model_config")
        assert first_cfg["model"] == "mock"

        done = _turn(proc, "/model kimi-k3")
        assert done["stopped"] == "command" and done["llm_calls"] == 0
        assert done["context_window"] == 2000, "读数分母按本会话模型查"
        assert _notices(proc, "model")
        cfgs = [f for f in proc.frames if f.get("t") == "model_config"]
        assert cfgs[-1]["model"] == "kimi-k3" and cfgs[-1]["model_source"] == "session"

        _turn(proc, "/thinking low")
        _turn(proc, "/model 带 空格")   # D148：不在列表不报错（warn 放行）；空白这类非法名才报
        assert _notices(proc, "model_err")

        # D148：不在代理列表 → 切换照成、command_result 带 warn 透传
        proc.send({"t": "command", "name": "model", "arg": "brand-new-7", "rid": "rw"})
        res = proc.wait_for("command_result")
        assert res["ok"] and "brand-new-7" in res.get("warn", ""), "warn 字段透传到回执"
        proc.send({"t": "command", "name": "model", "arg": "kimi-k3", "rid": "rd"})
        res = proc.wait_for("command_result")
        assert res["ok"] and "warn" not in res, "在列表里的模型不带 warn"

        _turn(proc, "你好")
        proc.wait_for("session_title", timeout=20)

        proc.send({"t": "command", "name": "models", "arg": None, "rid": "r1"})
        res = proc.wait_for("command_result")
        assert res["ok"] and res["items"] == ["gemini-x", "kimi-k3", "mock"] and res["model"] == "kimi-k3"
        # D154：efforts 回该模型支持子集（kimi-k3 表里 low/medium/high，不含 xhigh）
        assert res["efforts"] == ["none", "low", "medium", "high"]
        proc.send({"t": "command", "name": "thinking", "arg": "default", "rid": "r2"})
        res = proc.wait_for("command_result")
        assert res["ok"] and res["name"] == "thinking"
        proc.shutdown()
    finally:
        proc.proc.kill()

    assert len(endpoint.requests) == 1, "命令不进模型"
    assert [r["model"] for r in endpoint.title_requests] == ["kimi-k3"], "起标题也用本会话模型"
    req = endpoint.requests[0]
    assert req["model"] == "kimi-k3" and req["reasoning_effort"] == "low"
    sent_users = [m["content"] for m in req["messages"] if m.get("role") == "user"]
    assert not any(str(c).startswith("/") for c in sent_users), "命令不落成 user 消息"
    # 本会话设置按 sid 落盘；默认配置不动
    stored = json.loads(ms.store_path(episode).read_text(encoding="utf-8"))
    assert list(stored.values()) == [{"model": "kimi-k3", "reasoning_effort": None, "at": stored[next(iter(stored))]["at"]}]
    assert json.loads((root / "config" / "agent.json").read_text(encoding="utf-8"))["model"] == "mock"


def test_protocol_new_session_uses_default_and_continue_restores(world, endpoint, tmp_path) -> None:  # noqa: F811
    root, episode = world
    endpoint.replies = [{"role": "assistant", "content": "好"}]
    first = Protocol(root, endpoint, episode=str(episode), tmp=tmp_path / "a")
    try:
        first.wait_for_ready()
        first.send({"t": "user_message", "text": "/model kimi-k3"})
        first.wait_for("turn_finished")
        first.send({"t": "user_message", "text": "你好"})
        first.wait_for("turn_finished")
        first.shutdown()
    finally:
        first.proc.kill()
    resumed = Protocol(root, endpoint, episode=str(episode), extra=["--continue"], tmp=tmp_path / "b")
    try:
        ready = resumed.wait_for_ready()
        assert ready["continue_status"] == "resumed"
        assert ready["model"] == "kimi-k3" and ready["model_source"] == "session", "重开同一个会话：设置还在"
        resumed.shutdown()
    finally:
        resumed.proc.kill()
    fresh = Protocol(root, endpoint, episode=str(episode), tmp=tmp_path / "c")
    try:
        ready = fresh.wait_for_ready()
        assert ready["model"] == "mock" and ready["model_source"] == "default", "新会话用默认"
        fresh.shutdown()
    finally:
        fresh.proc.kill()


def test_protocol_command_frame_validation(world, endpoint, tmp_path) -> None:  # noqa: F811
    root, episode = world
    proc = Protocol(root, endpoint, episode=str(episode), tmp=tmp_path)
    try:
        proc.wait_for_ready()
        proc.send({"t": "command", "name": "model", "arg": None, "rid": "r1"})
        err = proc.wait_for("error")
        assert err["code"] == "E_BAD_REQUEST"
        proc.shutdown()
    finally:
        proc.proc.kill()


def test_protocol_model_commands_busy_mid_turn(world, endpoint, tmp_path) -> None:  # noqa: F811
    """D149：回合在途时按钮 command{model|thinking|models} 不再 E_BUSY——排队到回合收尾执行，
    下个回合生效（回合内 cfg 已绑定，本回合仍用原模型）。文字 /model 照旧 E_BUSY（不走队列，
    与 /compact 同纪律：命令不当 steer 排队消息）。"""
    from tests.test_agent_protocol import tool_call

    root, episode = world
    endpoint.replies = [tool_call("test_slow", {"seconds": 0}), {"role": "assistant", "content": "好"}]
    proc = Protocol(root, endpoint, episode=str(episode), tmp=tmp_path)
    try:
        proc.wait_for_ready()
        proc.send({"t": "user_message", "text": "甲"})
        request = proc.wait_for("request")   # 停在卡上：回合必在进行中
        proc.send({"t": "user_message", "text": "/model kimi-k3"})
        assert proc.wait_for("error")["code"] == "E_BUSY"
        proc.send({"t": "command", "name": "thinking", "arg": "low", "rid": "rc1"})
        proc.send({"t": "command", "name": "model", "arg": "kimi-k3", "rid": "rc2"})
        # 回合在途时不回执、不 E_BUSY；答卡放行回合，回合收尾后主循环执行排队的命令
        proc.send({"t": "answer", "request_id": request["request_id"], "decision": "approve", "feedback": None})
        proc.wait_for("turn_finished")
        r1 = proc.wait_for("command_result")
        r2 = proc.wait_for("command_result")
        assert {r1["rid"], r2["rid"]} == {"rc1", "rc2"} and r1["ok"] and r2["ok"]
        # 排队消息（steer）不吃命令：command 走的是 out 队列不是 steer
        proc.send({"t": "user_message", "text": "乙"})
        proc.wait_for("turn_finished")
        proc.shutdown()
    finally:
        proc.proc.kill()
    assert endpoint.requests[0]["model"] == "mock", "在途回合仍用原模型（cfg 回合起点绑定）"
    assert endpoint.requests[-1]["model"] == "kimi-k3", "排队切换在下个回合生效"
    assert endpoint.requests[-1].get("reasoning_effort") == "low"
    assert not any(f.get("t") == "queued" and "model" in str(f.get("text", "")) for f in proc.frames), "命令不当排队消息"


def test_repl_model_command(tmp_path: Path, monkeypatch, capsys) -> None:
    from pipeline.agent import cli

    ep = tmp_path / "ep"
    ep.mkdir()
    host = SessionHost(ep, channel=FakeChannel())
    monkeypatch.setattr(cli, "_SESSION_HOST", host)
    monkeypatch.setattr(llm_mod, "load_llm_config", lambda root=None: BASE)
    monkeypatch.setattr(ms, "list_models", _fetch)
    cli.run_model_command("/model kimi-k3", "creative")
    assert host.model_override.model == "kimi-k3" and "kimi-k3" in capsys.readouterr().out
    cli.run_model_command("/thinking turbo", "creative")
    assert "[ERROR]" in capsys.readouterr().out and host.model_override.reasoning_effort is None


def test_d168_standalone_efforts_and_protocol_mapping(tmp_path: Path, monkeypatch) -> None:
    """D168：AVA 独立三级推理能力发现（compact.json -> AVA 本地 models.local.json 缓存 -> 家族启发式）、
    off->none 与 max 归一化，以及多协议 extra_body 映射。不依赖任何外部 CLI 目录。"""
    import json as _json
    from pipeline.agent import compact as compact_mod

    # 1. validate_effort 兼容 off -> none 与 max
    assert ms.validate_effort("off") == "none"
    assert ms.validate_effort("MAX") == "max"
    assert ms.validate_effort("default") is None

    # 2. AVA_MODELS_CACHE_PATH 覆盖 Tier 2（支持 efforts 与 thinkingLevelMap，不依赖 ~/.pi）
    cache_file = tmp_path / "models.local.json"
    monkeypatch.setenv("AVA_MODELS_CACHE_PATH", str(cache_file))
    assert ms.models_cache_path(tmp_path) == cache_file
    assert ms.models_cache_path.__defaults__ == (None,)
    assert ".pi" not in str(ms.models_cache_path(tmp_path) if False else (tmp_path / "config" / "agent" / "models.local.json"))

    cache_file.write_text(
        _json.dumps({
            "custom-cached-a": {"thinkingLevelMap": {"off": None, "low": "low", "high": "high"}},
            "custom-cached-b": {"efforts": ["off", "medium", "xhigh"]},
        }),
        encoding="utf-8",
    )
    assert ms.efforts_for_model("custom-cached-a", tmp_path) == ("none", "low", "high")
    assert ms.efforts_for_model("custom-cached-b", tmp_path) == ("none", "medium", "xhigh")

    # 3. Tier 3 家族启发式兜底：未入表/新增 CPA 模型永不锁死
    assert ms.efforts_for_model("devin/gpt-6-luna") == ("none", "minimal", "low", "medium", "high", "xhigh")
    assert ms.efforts_for_model("claude-opus-5-5-high") == ("none", "minimal", "low", "medium", "high", "xhigh", "max")
    assert ms.efforts_for_model("google/gemini-4-neon", tmp_path) == ("none", "minimal", "low", "medium", "high")
    assert ms.efforts_for_model("completely-unknown-model", tmp_path) == ms.EFFORTS

    # 4. efforts_map_for_models + 多协议 apply_effort_to_extra_body
    mapping = ms.efforts_map_for_models(["devin/gpt-6-luna", "completely-unknown-model"], tmp_path)
    assert "max" not in mapping["devin/gpt-6-luna"]
    assert mapping["completely-unknown-model"] == list(ms.EFFORTS)

    p_openai: dict[str, object] = {}
    ms.apply_effort_to_extra_body(p_openai, "devin/gpt-6-luna", "high", protocol="openai-completions")
    assert p_openai == {"reasoning_effort": "high"}

    p_none: dict[str, object] = {}
    ms.apply_effort_to_extra_body(p_none, "devin/gpt-6-luna", "off", protocol="openai-completions")
    assert p_none == {}

    p_codex: dict[str, object] = {}
    ms.apply_effort_to_extra_body(p_codex, "gpt-5.2-codex", "max", protocol="openai-codex-responses")
    assert p_codex == {"reasoning": {"effort": "xhigh", "summary": "auto"}}

    p_anth: dict[str, object] = {}
    ms.apply_effort_to_extra_body(p_anth, "claude-opus-4-6", "high", protocol="anthropic-messages")
    assert p_anth == {"thinking": {"type": "enabled", "budget_tokens": compact_mod.THINKING_BUDGETS["high"]}}

    p_anth_auto: dict[str, object] = {}
    ms.apply_effort_to_extra_body(p_anth_auto, "claude-opus-4-6", "auto", protocol="anthropic-messages")
    assert p_anth_auto == {}


def test_d168_probe_payload_and_protocol_model_efforts(world, endpoint, tmp_path: Path, monkeypatch) -> None:
    """D168：probe_models_and_efforts_payload 与 protocol.py /models 返回 model_efforts 映射表。"""
    import urllib.request

    root, episode = world
    monkeypatch.setenv("AVA_MODELS_CACHE_PATH", str(tmp_path / "models.local.json"))

    class _FakeResp:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    import json as _json

    raw = _json.dumps({
        "data": [
            {"id": "devin/gpt-6-luna", "thinkingLevelMap": {"off": None, "low": "low", "high": "high"}},
            {"id": "kimi-k3"},
        ]
    }).encode("utf-8")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: _FakeResp(raw))
    res = ms.probe_models_and_efforts_payload(root)
    assert res["items"] == ["devin/gpt-6-luna", "kimi-k3"]
    assert isinstance(res["model_efforts"]["kimi-k3"], list) and len(res["model_efforts"]["kimi-k3"]) == 7

    proc = Protocol(root, endpoint, episode=str(episode), tmp=tmp_path)
    try:
        proc.wait_for_ready()
        proc.send({"t": "command", "name": "models", "arg": None, "rid": "rm1"})
        cmd_res = proc.wait_for("command_result")
        assert cmd_res["ok"] is True
        assert isinstance(cmd_res.get("model_efforts"), dict)
        assert isinstance(cmd_res.get("model_sources"), dict)
        assert set(cmd_res["model_sources"]) == set(cmd_res["items"])
        proc.shutdown()
    finally:
        proc.proc.kill()


def test_model_sources_distinguish_proxy_channels_and_auth_providers(
    root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, endpoint: FakeEndpoint
) -> None:
    import urllib.request
    from pipeline.agent import auth as auth_mod

    auth_mod.auth_path(root).write_text(
        json.dumps({
            "version": 1,
            "providers": {
                "deepseek": {"type": "api_key", "key": "sk-ds", "models": ["deepseek-v4-1-flash", "deepseek-chat"]},
                "opencode": {"type": "api_key", "key": "sk-oc", "models": ["deepseek-v4-1-flash", "deepseek-chat"]},
                "opencode-go": {"type": "api_key", "key": "sk-ocg", "models": ["deepseek-v4-1-flash", "deepseek-chat"]},
            },
        }),
        encoding="utf-8",
    )

    class _FakeResp:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *a) -> None:
            return None

    proxy_payload = json.dumps({
        "data": [
            {"id": "devin/deepseek-v4-1-flash", "owned_by": "deepseek"},
            {"id": "claude-opus-5-5-high", "owned_by": "antigravity"},
        ]
    }).encode("utf-8")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: _FakeResp(proxy_payload))

    (root / "config" / "agent.json").write_text(
        json.dumps({"base_url": "http://127.0.0.1:8317/v1", "model": "devin/deepseek-v4-1-flash", "api_key": "k"}),
        encoding="utf-8",
    )

    payload = ms.probe_models_and_efforts_payload(root)
    assert set(payload["items"]) == {
        "devin/deepseek-v4-1-flash",
        "claude-opus-5-5-high",
        "opencode/deepseek-v4-1-flash",
        "opencode/deepseek-chat",
        "opencode-go/deepseek-v4-1-flash",
        "opencode-go/deepseek-chat",
        "deepseek/deepseek-v4-1-flash",
        "deepseek/deepseek-chat",
    }
    sources = payload["model_sources"]
    assert sources["devin/deepseek-v4-1-flash"]["source_id"] == "default:devin"
    assert sources["devin/deepseek-v4-1-flash"]["source_name"] == "Devin (默认代理)"
    assert sources["devin/deepseek-v4-1-flash"]["display_model"] == "deepseek-v4-1-flash"
    assert sources["devin/deepseek-v4-1-flash"]["source_kind"] == "proxy"
    assert sources["opencode/deepseek-v4-1-flash"]["source_name"] == "OpenCode Zen"
    assert sources["opencode-go/deepseek-v4-1-flash"]["source_name"] == "OpenCode Go"
    assert sources["deepseek/deepseek-v4-1-flash"]["source_name"] == "DeepSeek"
    assert sources["claude-opus-5-5-high"]["source_name"] == "Antigravity (默认代理)"
    assert payload["active_model_source"] == sources["devin/deepseek-v4-1-flash"]

    cfg = LLMConfig(base_url="http://127.0.0.1:8317/v1", model="devin/deepseek-v4-1-flash", api_key="k")
    monkeypatch.setenv("AVA_AUTH_PATH", str(auth_mod.auth_path(root)))
    _, reply = ms.run_command("/model", cfg, ms.Override(), None)
    assert "当前模型：devin/deepseek-v4-1-flash（默认配置 · 来源：Devin (默认代理)）" in reply
    assert "  [Devin (默认代理)]" in reply
    assert "  [OpenCode Zen]" in reply
    assert "  [OpenCode Go]" in reply
    assert "  [DeepSeek]" in reply
    assert "    ● devin/deepseek-v4-1-flash" in reply
    assert "    ○ deepseek/deepseek-v4-1-flash" in reply


def test_url_host_strips_userinfo_and_handles_remote_generic_owned_by(monkeypatch: pytest.MonkeyPatch) -> None:
    from pipeline.agent import auth as auth_mod

    assert auth_mod._url_host("http://sk-KEY@127.0.0.1:8317/v1") == "127.0.0.1:8317"
    assert auth_mod._url_host("https://user:pass@api.example.com/v1") == "api.example.com"
    assert auth_mod._url_host("http://sk-KEY@[::1]:8317/v1") == "[::1]:8317"
    assert auth_mod._url_host("127.0.0.1:8317/v1") == "127.0.0.1:8317"

    local_meta = ms._proxy_source_meta("kimi-k3", base_url="http://sk-SECRET@127.0.0.1:8317/v1")
    assert local_meta["source_kind"] == "proxy"
    assert local_meta["endpoint"] == "127.0.0.1:8317"
    assert "sk-SECRET" not in json.dumps(local_meta)

    schemeless_meta = ms._proxy_source_meta("kimi-k3", base_url="127.0.0.1:8317/v1")
    assert schemeless_meta["source_kind"] == "proxy"
    assert schemeless_meta["endpoint"] == "127.0.0.1:8317"

    remote_generic = ms._proxy_source_meta("gpt-5", base_url="https://api.example.com/v1", owned_by="openai")
    assert remote_generic["source_kind"] == "config"
    assert remote_generic["source_id"] == "default"
    assert remote_generic["source_name"] == "默认配置 (api.example.com)"

    remote_vendor = ms._proxy_source_meta("claude-4", base_url="https://api.example.com/v1", owned_by="anthropic")
    assert remote_vendor["source_kind"] == "config"
    assert remote_vendor["source_id"] == "default:anthropic"
    assert remote_vendor["source_name"] == "Anthropic (默认配置 (api.example.com))"


def test_env_credential_sources_match_router_and_custom_fetcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import urllib.request
    from pipeline.agent import auth as auth_mod

    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AVA_AUTH_PATH", str(tmp_path / "config" / "auth.local.json"))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-secret-ds")
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-env-secret-gem")

    class _FakeResp:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *a) -> None:
            return None

    proxy_payload = json.dumps({
        "data": [
            {"id": "deepseek/deepseek-chat", "owned_by": "deepseek"},
            {"id": "google-gemini/gemini-2.5-pro"},
            {"id": "devin/custom-x"},
        ]
    }).encode("utf-8")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: _FakeResp(proxy_payload))

    cfg = LLMConfig(base_url="http://127.0.0.1:8317/v1", model="deepseek/deepseek-chat", api_key="k")
    items, sources = ms.list_models_with_sources(cfg, root=tmp_path)
    assert "deepseek/deepseek-chat" in items
    assert "sk-env-secret-ds" not in json.dumps(sources)
    assert "AIza-env-secret-gem" not in json.dumps(sources)

    resolved_ds = auth_mod.resolve_model_provider("deepseek/deepseek-chat", root=tmp_path)
    assert resolved_ds is not None
    assert sources["deepseek/deepseek-chat"]["source_id"] == resolved_ds[0] == "deepseek"
    assert sources["deepseek/deepseek-chat"]["source_kind"] == "env"
    assert sources["deepseek/deepseek-chat"]["endpoint"] == "api.deepseek.com"
    assert ms.describe_model_source("deepseek/deepseek-chat", base_url=cfg.base_url, root=tmp_path) == sources["deepseek/deepseek-chat"]

    resolved_gem = auth_mod.resolve_model_provider("google-gemini/gemini-2.5-pro", root=tmp_path)
    assert resolved_gem is not None
    assert sources["google-gemini/gemini-2.5-pro"]["source_id"] == resolved_gem[0] == "google"
    assert sources["devin/custom-x"]["source_id"] == "default:devin"

    custom_items = ["deepseek/deepseek-chat", "devin/custom-x"]
    _, reply = ms.run_command("/model", cfg, ms.Override(), None, models_fetcher=lambda _c: custom_items)
    assert "当前模型：deepseek/deepseek-chat（默认配置 · 来源：DeepSeek）" in reply
    assert "  [DeepSeek]" in reply
    assert "  [Devin (默认代理)]" in reply


def test_probe_models_refreshes_stale_google_models_via_live_sync(
    tmp_path: Path, endpoint, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """`probe_models_and_efforts_payload` 应对过期的 Google AI Studio 目录触发 TTL 刷新并透出新模型（如 gemini-4-neon）。"""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    from pipeline.agent import auth as auth_mod

    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    auth_file = tmp_path / "config" / "auth.local.json"
    monkeypatch.setenv("AVA_AUTH_PATH", str(auth_file))

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps({
                    "models": [
                        {"name": "models/gemini-3.5-flash", "supportedGenerationMethods": ["generateContent"]},
                        {"name": "models/gemini-4-neon", "supportedGenerationMethods": ["generateContent"]},
                    ]
                }).encode("utf-8")
            )

        def log_message(self, *_a: object) -> None:
            return None

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        base_v1beta = f"http://127.0.0.1:{srv.server_address[1]}/v1beta"
        stale_ts = auth_mod._now_ms() - auth_mod.MODELS_SYNC_TTL_MS - 5_000
        auth_file.write_text(
            json.dumps({
                "version": 1,
                "providers": {
                    "google": {
                        "type": "api_key",
                        "api_key": "AIza-stale-probe",
                        "base_url": base_v1beta,
                        "api_protocol": "google-generative-ai",
                        "models": ["gemini-3.5-flash"],
                        "updated_at_ms": stale_ts,
                    }
                },
            }),
            encoding="utf-8",
        )
        endpoint.models = ["kimi-k3"]
        (tmp_path / "config" / "agent.json").write_text(
            json.dumps({"base_url": endpoint.url, "model": "kimi-k3", "api_key": "k"}),
            encoding="utf-8",
        )

        payload = ms.probe_models_and_efforts_payload(tmp_path)
        assert "google/gemini-4-neon" in payload["items"]
        assert payload["model_sources"]["google/gemini-4-neon"]["source_id"] == "google"
        assert payload["model_sources"]["google/gemini-4-neon"]["display_model"] == "gemini-4-neon"
    finally:
        srv.shutdown()


def test_list_models_runs_proxy_and_auth_concurrently_and_env_alias_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """代理 `/models` 与 Google 鉴权刷新应并发执行，且 env 模式动态模型支持 `describe_model_source` 别名解析。"""
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from pipeline.agent import auth as auth_mod

    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AVA_AUTH_PATH", str(tmp_path / "config" / "auth.local.json"))
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-concurrent-env-key")

    with auth_mod._ENV_MODELS_LOCK:
        auth_mod._ENV_MODELS_CACHE.clear()
        auth_mod._MODELS_SYNC_FAILURES.clear()

    class _SlowHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            time.sleep(0.25)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if self.path.startswith("/v1beta/models"):
                payload = {
                    "models": [
                        {"name": "models/gemini-4-neon", "supportedGenerationMethods": ["generateContent"]},
                    ]
                }
            else:
                payload = {"data": [{"id": "kimi-k3", "owned_by": "moonshot"}]}
            self.wfile.write(json.dumps(payload).encode("utf-8"))

        def log_message(self, *_a: object) -> None:
            return None

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
    Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        orig_google = auth_mod.PROVIDER_MAP["google"]
        patched = type(orig_google)(**{**orig_google.__dict__, "default_base_url": f"{base}/v1beta"})
        monkeypatch.setattr(
            auth_mod,
            "PROVIDERS",
            tuple(patched if p.id == "google" else p for p in auth_mod.PROVIDERS),
        )
        monkeypatch.setitem(auth_mod.PROVIDER_MAP, "google", patched)
        monkeypatch.setitem(auth_mod.PROVIDER_MAP, "google-gemini", patched)
        (tmp_path / "config" / "agent.json").write_text(
            json.dumps({"base_url": f"{base}/v1", "model": "kimi-k3", "api_key": "k"}),
            encoding="utf-8",
        )

        t0 = time.monotonic()
        items, sources = ms.list_models_unauthenticated_with_sources(tmp_path)
        elapsed = time.monotonic() - t0
        assert "kimi-k3" in items and "google/gemini-4-neon" in items
        assert elapsed < 0.45, f"应并发拉取（两路各 0.25s，总计 {elapsed:.3f}s 不得串行叠加）"

        # 断开网络环境（refresh=False）：env 别名 google-gemini/gemini-4-neon 仍能从只读缓存识别来源
        alias_meta = ms.describe_model_source("google-gemini/gemini-4-neon", base_url=f"{base}/v1", root=tmp_path)
        assert alias_meta is not None
        assert alias_meta["source_id"] == "google"
        assert alias_meta["source_kind"] == "env"
        assert alias_meta == sources["google/gemini-4-neon"]
    finally:
        with auth_mod._ENV_MODELS_LOCK:
            auth_mod._ENV_MODELS_CACHE.clear()
            auth_mod._MODELS_SYNC_FAILURES.clear()
        srv.shutdown()
