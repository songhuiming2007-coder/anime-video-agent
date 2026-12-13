"""`pipeline.pkg_facade` 纯函数与穿透语义单测（含 monkeypatch 往返与非法入参防呆）。"""

from __future__ import annotations

import sys
import types

import pytest

from pipeline.pkg_facade import build_owner_map, install_facade


def _make_fake_pkg(monkeypatch: pytest.MonkeyPatch, name: str):
    pkg = types.ModuleType(name)
    pkg.__path__ = []  # type: ignore[attr-defined]
    sub_a = types.ModuleType(f"{name}.a")
    sub_b = types.ModuleType(f"{name}.b")

    sub_a.VALUE = 10  # type: ignore[attr-defined]

    def _helper() -> int:
        return sub_a.VALUE * 2  # type: ignore[attr-defined]

    _helper.__module__ = sub_a.__name__
    sub_a._helper = _helper  # type: ignore[attr-defined]

    def call_via_a() -> int:
        return sub_a._helper()  # type: ignore[attr-defined]

    call_via_a.__module__ = sub_b.__name__
    sub_b.call_via_a = call_via_a  # type: ignore[attr-defined]

    pkg.a = sub_a  # type: ignore[attr-defined]
    pkg.b = sub_b  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, name, pkg)
    monkeypatch.setitem(sys.modules, sub_a.__name__, sub_a)
    monkeypatch.setitem(sys.modules, sub_b.__name__, sub_b)
    return pkg, sub_a, sub_b


def test_facade_read_write_and_monkeypatch_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    pkg, sub_a, sub_b = _make_fake_pkg(monkeypatch, "_test_facade_pkg_1")
    owners = build_owner_map((sub_a, sub_b))
    install_facade(pkg.__name__, owners)

    assert pkg.VALUE == 10
    assert pkg._helper() == 20
    assert pkg.call_via_a() == 20

    # 1) monkeypatch 改门面 → 子模块内通过 sub_a._helper() 立刻可见，退出作用域精准恢复
    with monkeypatch.context() as mp:
        mp.setattr(pkg, "_helper", lambda: 999)
        assert pkg._helper() == 999
        assert sub_a._helper() == 999
        assert pkg.call_via_a() == 999
    assert pkg._helper() == 20
    assert sub_a._helper() == 20
    assert pkg.call_via_a() == 20

    # 2) 直接改子模块 → 门面读穿透立刻可见
    with monkeypatch.context() as mp:
        mp.setattr(sub_a, "VALUE", 42)
        assert pkg.VALUE == 42
        assert pkg.call_via_a() == 84
    assert pkg.VALUE == 10

    # 3) 字符串路径 monkeypatch 同样穿透
    with monkeypatch.context() as mp:
        mp.setattr(f"{pkg.__name__}.VALUE", 7)
        assert sub_a.VALUE == 7
        assert pkg.call_via_a() == 14
    assert sub_a.VALUE == 10

    # 4) 未登记临时属性（raising=False）照常增删，不污染子模块
    with monkeypatch.context() as mp:
        mp.setattr(pkg, "EXTRA_TEMP", "ok", raising=False)
        assert pkg.EXTRA_TEMP == "ok"
        assert not hasattr(sub_a, "EXTRA_TEMP")
    assert not hasattr(pkg, "EXTRA_TEMP")


def test_facade_rejects_missing_symbol_dunder_and_unloaded_pkg(monkeypatch: pytest.MonkeyPatch) -> None:
    pkg, sub_a, _sub_b = _make_fake_pkg(monkeypatch, "_test_facade_pkg_2")

    with pytest.raises(KeyError, match="尚未载入"):
        install_facade("_no_such_pkg_xyz", {})

    with pytest.raises(ValueError, match="dunder"):
        install_facade(pkg.__name__, {"__name__": sub_a})

    with pytest.raises(AttributeError, match="缺少符号"):
        install_facade(pkg.__name__, {"does_not_exist": sub_a})

    with pytest.raises(TypeError, match="必须是模块"):
        install_facade(pkg.__name__, {"VALUE": object()})  # type: ignore[dict-item]


def test_build_owner_map_skips_imported_modules_and_respects_exclude(monkeypatch: pytest.MonkeyPatch) -> None:
    import json as _json
    from pathlib import Path as _Path
    from typing import Any as _Any

    pkg, sub_a, sub_b = _make_fake_pkg(monkeypatch, "_test_facade_pkg_3")
    sub_a.json = _json  # type: ignore[attr-defined]
    sub_a.Path = _Path  # type: ignore[attr-defined]
    sub_a.Any = _Any  # type: ignore[attr-defined]
    sub_a.LOCAL_PATH = _Path("/tmp/demo")  # type: ignore[attr-defined]
    owners = build_owner_map((sub_a, sub_b), exclude=("VALUE",))
    assert "json" not in owners
    assert "Path" not in owners
    assert "Any" not in owners
    assert "VALUE" not in owners
    assert owners["LOCAL_PATH"] is sub_a
    assert owners["_helper"] is sub_a
    assert owners["call_via_a"] is sub_b
    install_facade(pkg.__name__, owners)
    assert not hasattr(pkg, "json")
    assert pkg.LOCAL_PATH == _Path("/tmp/demo")


def test_facade_alias_tuple_penetrates_to_public_attr(monkeypatch: pytest.MonkeyPatch) -> None:
    pkg, sub_a, sub_b = _make_fake_pkg(monkeypatch, "_test_facade_pkg_4")
    owners = build_owner_map((sub_a, sub_b), extra={"public_helper": (sub_a, "_helper")})
    install_facade(pkg.__name__, owners)

    assert pkg.public_helper() == 20
    with monkeypatch.context() as mp:
        mp.setattr(pkg, "public_helper", lambda: 777)
        assert sub_a._helper() == 777
        assert pkg.call_via_a() == 777
    assert sub_a._helper() == 20
    assert pkg.public_helper() == 20


def test_build_owner_map_preserves_type_alias_and_rebound_external_fn(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AST 归属扫描不得丢弃本地定义的 Literal 类型别名（如 ErrorKind）或外部函数重绑定（如 _ORIG_URLOPEN）。"""
    import importlib.util

    mod_file = tmp_path / "_facade_ast_sample.py"
    mod_file.write_text(
        "import os\n"
        "import urllib.request\n"
        "from typing import Any, Literal\n"
        'ErrorKind = Literal["transient", "fatal"]\n'
        "_ORIG_URLOPEN = urllib.request.urlopen\n"
        "def run() -> Any:\n"
        "    return os.name\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("_facade_ast_sample", mod_file)
    assert spec is not None and spec.loader is not None
    sub = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sub)

    pkg = types.ModuleType("_test_facade_ast_pkg")
    pkg.__path__ = []  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, pkg.__name__, pkg)
    monkeypatch.setitem(sys.modules, sub.__name__, sub)

    owners = build_owner_map((sub,))
    assert owners["ErrorKind"] is sub
    assert owners["_ORIG_URLOPEN"] is sub
    assert owners["run"] is sub
    assert "os" not in owners
    assert "Any" not in owners
    assert "Literal" not in owners

    install_facade(pkg.__name__, owners)
    assert pkg.ErrorKind is sub.ErrorKind
    assert pkg._ORIG_URLOPEN is sub._ORIG_URLOPEN


def test_facade_broadcast_synchronizes_all_importing_submodules(monkeypatch: pytest.MonkeyPatch) -> None:
    """广播槽位写入/回滚须同步穿透到全部导入该符号的子模块，杜绝单点挂载裂脑。"""
    import json as _json

    pkg, sub_a, sub_b = _make_fake_pkg(monkeypatch, "_test_facade_pkg_broadcast")
    sub_a.shared = _json  # type: ignore[attr-defined]
    sub_b.shared = _json  # type: ignore[attr-defined]

    owners = build_owner_map((sub_a, sub_b), broadcast=("shared",))
    install_facade(pkg.__name__, owners)
    assert pkg.shared is _json

    sentinel = object()
    with monkeypatch.context() as mp:
        mp.setattr(pkg, "shared", sentinel)
        assert pkg.shared is sentinel
        assert sub_a.shared is sentinel
        assert sub_b.shared is sentinel
    assert pkg.shared is _json
    assert sub_a.shared is _json
    assert sub_b.shared is _json

    with pytest.raises(AttributeError, match="广播符号"):
        build_owner_map((sub_a, sub_b), broadcast=("never_imported",))

    with pytest.raises(ValueError, match="不能为空"):
        install_facade(pkg.__name__, {"VALUE": []})


def test_five_split_subpackages_zero_split_brain_and_no_missing_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    """实仓五大子包门面回归：关键公开/兼容符号不丢失、零 *_impl 残留、别名与广播穿透一致。"""
    import pipeline.agent.llm as llm
    import pipeline.agent.session as session
    import pipeline.cloud as cloud
    import pipeline.render as render
    import pipeline.tts as tts

    # 1. 关键回归符号存在
    assert hasattr(llm, "ErrorKind")
    assert hasattr(llm, "_ORIG_URLOPEN")
    assert hasattr(tts, "_pid_alive")

    # 2. 五大子包门面均不得暴露任何公开 *_impl 三轨别名残留（排除领域私有词 _resolve_qwen3_attn_impl）
    for pkg in (cloud, llm, tts, session, render):
        leaked = [
            n for n in dir(pkg)
            if n.endswith("_impl") and (not n.startswith("_") or hasattr(pkg, n[:-5]))
        ]
        assert leaked == [], f"{pkg.__name__} 残留 *_impl 别名：{leaked}"

    # 3. 公开名/旧私有名单槽一致（无三轨裂脑）
    fake_fn = lambda *a, **kw: ("fake",)  # noqa: E731
    with monkeypatch.context() as mp:
        mp.setattr(render, "probe_source", fake_fn)
        assert render._probe_source is fake_fn
        assert render.probe.probe_source is fake_fn
        assert render.probe.probe_source is not render.probe.DEFAULT_PROBE_SOURCE

        mp.setattr(tts, "_seed_pins", fake_fn)
        assert tts.seed_pins is fake_fn
        assert tts.audio.seed_pins is fake_fn

        mp.setattr(llm, "_wire_messages", fake_fn)
        assert llm.wire_messages is fake_fn
        assert llm.settings.wire_messages is fake_fn

        mp.setattr(cloud, "cloud_context", fake_fn)
        assert cloud._cloud_context is fake_fn
        assert cloud.transport.cloud_context is fake_fn

        mp.setattr(session, "_scrub_raw", fake_fn)
        assert session.scrub_raw is fake_fn
        assert session.presentation.scrub_raw is fake_fn

    # 4. 多子模块共享依赖广播穿透（修改顶层门面同步到全部导入该依赖的子模块）
    fake_subproc = object()
    with monkeypatch.context() as mp:
        mp.setattr(render, "subprocess", fake_subproc)
        for sub in (render.probe, render.video_ops, render.audio, render.orchestrator):
            if "subprocess" in vars(sub):
                assert sub.subprocess is fake_subproc

        mp.setattr(cloud, "subprocess", fake_subproc)
        for sub in (cloud.transport, cloud.ops):
            if "subprocess" in vars(sub):
                assert sub.subprocess is fake_subproc

        mp.setattr(tts, "os", fake_subproc)
        for sub in (tts.audio, tts.backend):
            if "os" in vars(sub):
                assert sub.os is fake_subproc
