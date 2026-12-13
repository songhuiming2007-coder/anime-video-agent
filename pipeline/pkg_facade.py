"""深模块子包门面同步工具（纯 stdlib，零第三方依赖）。

将大模块拆为内部严格有向无环（DAG）的子包后，外部调用方与既有测试仍可能通过
顶层包门面（如 `pipeline.cloud`、`pipeline.render`）读取符号或执行
`monkeypatch.setattr(facade, "sym", fake)`。若子模块各自 `from .x import sym`
或门面只做静态复制，会形成「改门面不透传到子模块」的假补丁。

本模块提供的 `install_facade(pkg_name, owners)` 保证：
1. 子模块之间始终保持严格无环 DAG（子模块绝不反向 import 顶层包 `__init__`）；
2. 对门面上登记符号的读/写/删实时穿透到唯一权威归属子模块（`owners[name]`）；
3. `monkeypatch.setattr(facade, name, val)`、`monkeypatch.setattr("pkg.name", val)`
   与直接 `monkeypatch.setattr(submodule, name, val)` 三路行为完全一致且干净回滚；
4. 安装期立即校验每个登记符号确实存在于其归属子模块且非 dunder，拼写错当场失败。
"""

from __future__ import annotations

import sys
import types
from collections.abc import Iterable, Mapping
from typing import Any


OwnerSpec = types.ModuleType | tuple[types.ModuleType, str]


class _PackageFacade(types.ModuleType):
    """按 `_facade_owners` 将属性读/写/删穿透至权威归属子模块的模块基类。"""

    _facade_owners: Mapping[str, tuple[types.ModuleType, str]] = {}

    def __getattribute__(self, name: str) -> Any:
        owners = object.__getattribute__(self, "__class__")._facade_owners
        target = owners.get(name)
        if target is not None:
            owner, attr = target
            return getattr(owner, attr)
        return object.__getattribute__(self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        owners = object.__getattribute__(self, "__class__")._facade_owners
        target = owners.get(name)
        if target is not None:
            owner, attr = target
            setattr(owner, attr, value)
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        owners = object.__getattribute__(self, "__class__")._facade_owners
        target = owners.get(name)
        if target is not None:
            owner, attr = target
            if hasattr(owner, attr):
                delattr(owner, attr)
            d = object.__getattribute__(self, "__dict__")
            if name in d:
                object.__delattr__(self, name)
            return
        object.__delattr__(self, name)


def build_owner_map(
    modules: Iterable[types.ModuleType],
    *,
    extra: Mapping[str, OwnerSpec] | None = None,
    exclude: Iterable[str] = (),
) -> dict[str, OwnerSpec]:
    """从一组有序子模块收集应由门面穿透导出的符号映射（先出现或高优先级模块优先）。

    仅收集在模块内定义/显式列出的非 dunder 符号（跳过导入进来的其他模块对象），
    避免把 `os`、`json`、`paths` 等子模块内部依赖误绑为门面归属。
    `extra` 支持 `(owner_mod, target_attr)` 别名映射，便于把旧私有门面名穿透到
    子模块里的公开符号（例如 `"_ssh": (transport, "run_ssh")`）。
    """
    skip = set(exclude)
    owners: dict[str, OwnerSpec] = {}
    for mod in modules:
        mod_name = mod.__name__
        for name, val in vars(mod).items():
            if name in skip or (name.startswith("__") and name.endswith("__")):
                continue
            if isinstance(val, types.ModuleType):
                continue
            # 跳过从其他模块 `from x import Foo` 引入的函数、类与 typing 泛型对象
            if isinstance(val, (types.FunctionType, types.BuiltinFunctionType, type)):
                if getattr(val, "__module__", None) != mod_name:
                    continue
            elif getattr(type(val), "__module__", None) in ("typing", "collections.abc", "_collections_abc"):
                continue
            if name not in owners:
                owners[name] = mod
    if extra:
        for name, spec in extra.items():
            owners[name] = spec
    return owners


def install_facade(
    pkg_name: str,
    owners: Mapping[str, OwnerSpec],
) -> dict[str, tuple[types.ModuleType, str]]:
    """为已加载的包 `pkg_name` 安装属性穿透门面，并即时校验全部归属条目。"""
    pkg = sys.modules.get(pkg_name)
    if pkg is None or not isinstance(pkg, types.ModuleType):
        raise KeyError(f"包尚未载入 sys.modules: {pkg_name!r}")

    validated: dict[str, tuple[types.ModuleType, str]] = {}
    for name, spec in owners.items():
        if name.startswith("__") and name.endswith("__"):
            raise ValueError(f"禁止将 dunder 属性登记进门面穿透表: {name!r}")
        if isinstance(spec, tuple):
            if len(spec) != 2 or not isinstance(spec[0], types.ModuleType) or not isinstance(spec[1], str):
                raise TypeError(f"符号 {name!r} 的别名归属必须为 (module, attr_name)，实得 {spec!r}")
            owner, attr = spec
        elif isinstance(spec, types.ModuleType):
            owner, attr = spec, name
        else:
            raise TypeError(f"符号 {name!r} 的归属对象必须是模块，实得 {type(spec).__name__}")
        if not hasattr(owner, attr):
            raise AttributeError(f"归属模块 {owner.__name__} 缺少符号 {attr!r}")
        validated[name] = (owner, attr)
        object.__setattr__(pkg, name, getattr(owner, attr))

    facade_cls = type(
        f"_PackageFacade_{pkg_name.replace('.', '_')}",
        (_PackageFacade,),
        {"_facade_owners": validated},
    )
    pkg.__class__ = facade_cls
    return validated
