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
