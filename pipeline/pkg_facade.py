"""深模块子包门面同步工具（纯 stdlib，零第三方依赖）。

将大模块拆为内部严格有向无环（DAG）的子包后，外部调用方与既有测试仍可能通过
顶层包门面（如 `pipeline.cloud`、`pipeline.render`）读取符号或执行
`monkeypatch.setattr(facade, "sym", fake)`。若子模块各自 `from .x import sym`
或门面只做静态复制，会形成「改门面不透传到子模块」的假补丁。

本模块提供的 `install_facade(pkg_name, owners)` 保证：
1. 子模块之间始终保持严格无环 DAG（子模块绝不反向 import 顶层包 `__init__`）；
2. 对门面上登记符号的读/写/删实时穿透到权威归属子模块，并支持多子模块广播
   （用于多个子模块共享导入的 `subprocess`、`os`、`paths` 等外部依赖）；
3. `monkeypatch.setattr(facade, name, val)`、`monkeypatch.setattr("pkg.name", val)`
   与直接 `monkeypatch.setattr(submodule, name, val)` 行为一致且干净回滚；
4. 安装期立即校验每个登记槽位确实存在于对应子模块且非 dunder，拼写错当场失败。
"""

from __future__ import annotations

import ast
import sys
import types
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any


TargetSlot = tuple[types.ModuleType, str]
OwnerSpec = types.ModuleType | TargetSlot | Sequence[types.ModuleType | TargetSlot]


class _PackageFacade(types.ModuleType):
    """按 `_facade_owners` 将属性读/写/删穿透（或广播）至归属子模块的模块基类。"""

    _facade_owners: Mapping[str, tuple[TargetSlot, ...]] = {}

    def __getattribute__(self, name: str) -> Any:
        owners = object.__getattribute__(self, "__class__")._facade_owners
        slots = owners.get(name)
        if slots is not None:
            owner, attr = slots[0]
            return getattr(owner, attr)
        return object.__getattribute__(self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        owners = object.__getattribute__(self, "__class__")._facade_owners
        slots = owners.get(name)
        if slots is not None:
            for owner, attr in slots:
                setattr(owner, attr, value)
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        owners = object.__getattribute__(self, "__class__")._facade_owners
        slots = owners.get(name)
        if slots is not None:
            for owner, attr in slots:
                if hasattr(owner, attr):
                    delattr(owner, attr)
            d = object.__getattribute__(self, "__dict__")
            if name in d:
                object.__delattr__(self, name)
            return
        object.__delattr__(self, name)


def _local_defined_names(mod: types.ModuleType) -> set[str] | None:
    """用 AST 提取真实源码模块顶层显式定义/赋值的符号名。

    相较于仅靠 `val.__module__` / `type(val).__module__` 的运行时启发式过滤，AST 判定可
    精确区分「本地定义的类型别名（如 `ErrorKind = Literal[...]`）或函数引用别名（如
    `_ORIG_URLOPEN = urllib.request.urlopen`）」与「纯 import 引入的外部模块/泛型对象」。
    动态内存模块（无 `__file__`）返回 `None`，调用方回退到运行时过滤。
    """
    path = getattr(mod, "__file__", None)
    if not path:
        return None
    p = Path(path)
    if p.suffix != ".py" or not p.is_file():
        return None
    try:
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
    except (OSError, SyntaxError):
        return None

    names: set[str] = set()

    def _record_target(target: ast.AST) -> None:
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                _record_target(elt)
        elif isinstance(target, ast.Starred):
            _record_target(target.value)

    def _walk(stmts: list[ast.stmt]) -> None:
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    _record_target(target)
            elif isinstance(node, ast.AnnAssign):
                _record_target(node.target)
            elif hasattr(ast, "TypeAlias") and isinstance(node, ast.TypeAlias):
                if isinstance(node.name, ast.Name):
                    names.add(node.name.id)
            elif isinstance(node, ast.If):
                test = node.test
                is_tc = (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
                    isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
                )
                if is_tc:
                    _walk(node.orelse)
                else:
                    _walk(node.body)
                    _walk(node.orelse)
            elif isinstance(node, ast.Try):
                _walk(node.body)
                for handler in node.handlers:
                    _walk(handler.body)
                _walk(node.orelse)
                _walk(node.finalbody)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        _record_target(item.optional_vars)
                _walk(node.body)

    _walk(tree.body)
    return names


def _normalize_slots(name: str, spec: OwnerSpec) -> tuple[TargetSlot, ...]:
    """将单模块、单槽位 `(mod, attr)` 或多槽位序列规范化为非空 `(mod, attr)` 元组。"""
    if isinstance(spec, types.ModuleType):
        return ((spec, name),)
    if isinstance(spec, tuple) and len(spec) == 2 and isinstance(spec[0], types.ModuleType) and isinstance(spec[1], str):
        return ((spec[0], spec[1]),)
    if isinstance(spec, (list, tuple)):
        if not spec:
            raise ValueError(f"符号 {name!r} 的广播槽位列表不能为空")
        slots: list[TargetSlot] = []
        for item in spec:
            if isinstance(item, types.ModuleType):
                slots.append((item, name))
            elif (
                isinstance(item, tuple)
                and len(item) == 2
                and isinstance(item[0], types.ModuleType)
                and isinstance(item[1], str)
            ):
                slots.append((item[0], item[1]))
            else:
                raise TypeError(
                    f"符号 {name!r} 的槽位项必须是模块或 (module, attr_name)，实得 {item!r}"
                )
        return tuple(slots)
    raise TypeError(
        f"符号 {name!r} 的归属对象必须是模块、(module, attr_name) 或槽位序列，实得 {type(spec).__name__}"
    )


def build_owner_map(
    modules: Iterable[types.ModuleType],
    *,
    extra: Mapping[str, OwnerSpec] | None = None,
    broadcast: Iterable[str] = (),
    exclude: Iterable[str] = (),
) -> dict[str, OwnerSpec]:
    """从一组有序子模块收集应由门面穿透导出的符号映射（先出现或高优先级模块优先）。

    1. 真实 `.py` 子模块通过 AST 精确收集本地定义/赋值的非 dunder 符号（涵盖类型别名、
       模块级常量、函数/类及本地重绑定别名，同时天然排除纯 `import` 引入的外部符号）；
    2. `broadcast` 用于显式声明需要在所有导入该符号的子模块间广播同步的共享外部依赖
       （如 `subprocess`、`paths`、`os`），杜绝单点挂载造成的 monkeypatch 裂脑；
    3. `extra` 支持 `(owner_mod, target_attr)` 或槽位序列，用于兼容旧门面别名。
    """
    mod_list = tuple(modules)
    skip = set(exclude)
    owners: dict[str, OwnerSpec] = {}
    for mod in mod_list:
        mod_name = mod.__name__
        defined = _local_defined_names(mod)
        mod_vars = vars(mod)
        for name, val in mod_vars.items():
            if name in skip or (name.startswith("__") and name.endswith("__")):
                continue
            if defined is not None:
                if name not in defined:
                    continue
            else:
                if isinstance(val, types.ModuleType):
                    continue
                if isinstance(val, (types.FunctionType, types.BuiltinFunctionType, type)):
                    if getattr(val, "__module__", None) != mod_name:
                        continue
                elif getattr(type(val), "__module__", None) in ("typing", "collections.abc", "_collections_abc"):
                    continue
            if name not in owners:
                owners[name] = mod

    for name in broadcast:
        if name in skip:
            continue
        slots = tuple((m, name) for m in mod_list if name in vars(m))
        if not slots:
            raise AttributeError(f"广播符号 {name!r} 未在任何子模块中导入")
        owners[name] = slots

    if extra:
        for name, spec in extra.items():
            owners[name] = spec
    return owners


def install_facade(
    pkg_name: str,
    owners: Mapping[str, OwnerSpec],
) -> dict[str, tuple[TargetSlot, ...]]:
    """为已加载的包 `pkg_name` 安装属性穿透门面，并即时校验全部归属槽位。"""
    pkg = sys.modules.get(pkg_name)
    if pkg is None or not isinstance(pkg, types.ModuleType):
        raise KeyError(f"包尚未载入 sys.modules: {pkg_name!r}")

    validated: dict[str, tuple[TargetSlot, ...]] = {}
    for name, spec in owners.items():
        if name.startswith("__") and name.endswith("__"):
            raise ValueError(f"禁止将 dunder 属性登记进门面穿透表: {name!r}")
        slots = _normalize_slots(name, spec)
        for owner, attr in slots:
            if not hasattr(owner, attr):
                raise AttributeError(f"归属模块 {owner.__name__} 缺少符号 {attr!r}")
        validated[name] = slots
        primary_owner, primary_attr = slots[0]
        object.__setattr__(pkg, name, getattr(primary_owner, primary_attr))

    facade_cls = type(
        f"_PackageFacade_{pkg_name.replace('.', '_')}",
        (_PackageFacade,),
        {"_facade_owners": validated},
    )
    pkg.__class__ = facade_cls
    return validated
