"""架构可维护性与防反弹机械守卫（棘轮 + 零私有耦合 + 零循环 + 子包零死导入 + 文档/协议一致性）。

每项守卫检查器均配备合成正反例自测（含首轮红队检出的全部 10 类绕过反例），防止空跑或假绿。
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# 1. 文件行数棘轮（Ratchet）
# ---------------------------------------------------------------------------

# 新建源码文件硬上限（pipeline/ 与 tools/）。
# 依据：五大核心上帝文件拆包并拆解巨型函数后，全部新建深模块子文件落在 206–1,186 行（零入存量棘轮）；
# 1,200 行足够承载完整深模块且远低于上帝文件劣化拐点。
PYTHON_NEW_FILE_MAX_LINES = 1200

# 存量超限文件基线表（只降不升，不含任何本轮新建子包文件）：
# - 若某文件增长超过基线 → 立即报错拦截；
# - 若某文件降到 <= 1,200 行或被删除 → 报错催促移出基线表，防止死条目占位。
PYTHON_LINE_RATCHET: dict[str, int] = {
    "pipeline/agent/auth.py": 3796,
    "pipeline/agent/cli.py": 3536,
    "pipeline/agent/tools.py": 3506,
    "pipeline/agent/web_chrome.py": 2550,
    "pipeline/agent/protocol.py": 2261,
    "pipeline/shots.py": 1974,
    "pipeline/vindex.py": 1943,
    "pipeline/chapters.py": 1900,
    "pipeline/acquire.py": 1827,
    "tools/motion_render.py": 1811,
    "pipeline/assemble.py": 1712,
    "pipeline/check_script.py": 1705,
    "pipeline/tts_daemon.py": 1690,
    "pipeline/clips.py": 1471,
    "pipeline/agent/status_card.py": 1444,
    "pipeline/agent/memory.py": 1414,
    "pipeline/corrections.py": 1410,
    "pipeline/tickets.py": 1409,
    "pipeline/review.py": 1405,
    "pipeline/faces.py": 1368,
    "pipeline/ingest.py": 1334,
    "tools/colab_worker.py": 1333,
    "pipeline/approvals.py": 1326,
}


def check_python_line_ratchet(
    line_counts: dict[str, int],
    *,
    ratchet: dict[str, int] = PYTHON_LINE_RATCHET,
    new_max: int = PYTHON_NEW_FILE_MAX_LINES,
) -> list[str]:
    """纯函数：校验文件行数棘轮（新增上限 + 存量只降不升 + 禁死条目）。"""
    errors: list[str] = []
    for rel, count in sorted(line_counts.items()):
        cap = ratchet.get(rel, new_max)
        if count > cap:
            kind = "存量超限文件继续膨胀" if rel in ratchet else "新建/达标文件超过硬上限"
            errors.append(f"{rel}: {count} 行 > 上限 {cap} 行（{kind}）")
    for rel, cap in sorted(ratchet.items()):
        if rel not in line_counts:
            errors.append(f"棘轮基线死条目（文件已不存在，请移出 PYTHON_LINE_RATCHET）: {rel}")
        elif line_counts[rel] <= new_max:
            errors.append(
                f"棘轮基线过期（{rel} 已降至 {line_counts[rel]} 行 <= {new_max}，请移出 PYTHON_LINE_RATCHET）"
            )
    return errors


def _collect_prod_python_files() -> dict[str, str]:
    out: dict[str, str] = {}
    for base in (ROOT / "pipeline", ROOT / "tools"):
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            out[p.relative_to(ROOT).as_posix()] = p.read_text(encoding="utf-8")
    return out


def test_line_ratchet_self_test() -> None:
    """正反例自测：合法/超限新文件/膨胀存量/过期死条目。"""
    sample_ratchet = {"pipeline/big.py": 1500}
    assert check_python_line_ratchet({"pipeline/small.py": 400, "pipeline/big.py": 1480}, ratchet=sample_ratchet) == []
    assert any(
        "超过硬上限" in e
        for e in check_python_line_ratchet({"pipeline/new.py": 1201, "pipeline/big.py": 1500}, ratchet=sample_ratchet)
    )
    assert any("继续膨胀" in e for e in check_python_line_ratchet({"pipeline/big.py": 1501}, ratchet=sample_ratchet))
    assert any("死条目" in e for e in check_python_line_ratchet({"pipeline/small.py": 100}, ratchet=sample_ratchet))
    assert any("基线过期" in e for e in check_python_line_ratchet({"pipeline/big.py": 1100}, ratchet=sample_ratchet))


def test_python_line_ratchet_real_repo() -> None:
    files = _collect_prod_python_files()
    counts = {rel: len(text.splitlines()) for rel, text in files.items()}
    errors = check_python_line_ratchet(counts)
    assert errors == [], "Python 文件行数棘轮触发：\n" + "\n".join(errors)


# ---------------------------------------------------------------------------
# 2. 零生产跨模块私有符号耦合（完整词法作用域 AST 扫描）
# ---------------------------------------------------------------------------


def _is_private_symbol(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _is_internal_module(mod: str | None, level: int) -> bool:
    if level > 0:
        return True
    if not mod:
        return False
    return mod.split(".")[0] in ("pipeline", "tools")


def _module_name_set(files: dict[str, str]) -> set[str]:
    mods: set[str] = set()
    for rel in files:
        if rel.endswith("/__init__.py"):
            mods.add(rel[: -len("/__init__.py")].replace("/", "."))
        elif rel.endswith(".py"):
            mods.add(rel[:-3].replace("/", "."))
    return mods


def _resolve_import_from_target(cur_rel: str, module: str | None, level: int) -> str:
    if level == 0:
        return module or ""
    pkg_parts = cur_rel[:-3].split("/")[:-1]
    up = level - 1
    if up > len(pkg_parts):
        return ""
    base = pkg_parts[: len(pkg_parts) - up] if up else pkg_parts
    if module:
        return ".".join(base + module.split("."))
    return ".".join(base)


def _record_target_names(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _record_target_names(elt, out)
    elif isinstance(target, ast.Starred):
        _record_target_names(target.value, out)


def _collect_direct_scope_bindings(stmts: list[ast.stmt]) -> set[str]:
    """仅收集当前词法作用域直接绑定的变量名，绝不穿透内嵌函数/类/Lambda/推导式。"""
    bound: set[str] = set()

    def _walk_expr(expr: ast.AST) -> None:
        if isinstance(expr, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            return
        if isinstance(expr, ast.NamedExpr):
            bound.add(expr.target.id)
        for child in ast.iter_child_nodes(expr):
            _walk_expr(child)

    def _walk_stmts(body: list[ast.stmt]) -> None:
        for st in body:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(st.name)
                continue
            if isinstance(st, ast.Assign):
                for t in st.targets:
                    _record_target_names(t, bound)
                _walk_expr(st.value)
            elif isinstance(st, ast.AnnAssign):
                _record_target_names(st.target, bound)
                if st.value is not None:
                    _walk_expr(st.value)
            elif isinstance(st, ast.AugAssign):
                _record_target_names(st.target, bound)
                _walk_expr(st.value)
            elif isinstance(st, (ast.For, ast.AsyncFor)):
                _record_target_names(st.target, bound)
                _walk_expr(st.iter)
                _walk_stmts(st.body)
                _walk_stmts(st.orelse)
            elif isinstance(st, (ast.With, ast.AsyncWith)):
                for item in st.items:
                    _walk_expr(item.context_expr)
                    if item.optional_vars is not None:
                        _record_target_names(item.optional_vars, bound)
                _walk_stmts(st.body)
            elif isinstance(st, (ast.Try, getattr(ast, "TryStar", ast.Try))):
                _walk_stmts(st.body)
                for h in st.handlers:
                    if h.name:
                        bound.add(h.name)
                    _walk_stmts(h.body)
                _walk_stmts(st.orelse)
                _walk_stmts(st.finalbody)
            elif isinstance(st, (ast.If, ast.While)):
                _walk_expr(st.test)
                _walk_stmts(st.body)
                _walk_stmts(st.orelse)
            elif isinstance(st, ast.Delete):
                for t in st.targets:
                    _record_target_names(t, bound)
            elif hasattr(ast, "Match") and isinstance(st, ast.Match):
                _walk_expr(st.subject)
                for case in st.cases:
                    if case.guard is not None:
                        _walk_expr(case.guard)
                    _walk_stmts(case.body)
            elif not isinstance(st, (ast.Import, ast.ImportFrom)):
                for child in ast.iter_child_nodes(st):
                    if isinstance(child, ast.expr):
                        _walk_expr(child)

    _walk_stmts(stmts)
    return bound


def _resolve_mod_expr(expr: ast.expr, aliases: dict[str, str], known_mods: set[str]) -> str | None:
    """解析 `a` 或链式 `pipeline.a` / `pipeline.a.b` 是否指向已导入的内部模块。"""
    parts: list[str] = []
    cur: ast.AST = expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name):
        return None
    base = aliases.get(cur.id)
    if base is None:
        return None
    if not parts:
        return base if (base in known_mods or base in ("pipeline", "tools")) else None
    parts.reverse()
    full = ".".join([base, *parts])
    return full if full in known_mods else None


def find_private_cross_module_couplings(files: dict[str, str]) -> list[str]:
    """纯函数：以完整词法作用域 AST Visitor 扫描跨模块私有导入、链式属性与 getattr/setattr/hasattr/delattr。"""
    known_mods = _module_name_set(files)
    hits: list[str] = []

    for rel, text in sorted(files.items()):
        tree = ast.parse(text, filename=rel)

        class _Visitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self.scopes: list[dict[str, str]] = [{}]

            def cur(self) -> dict[str, str]:
                return self.scopes[-1]

            def visit_Import(self, node: ast.Import) -> None:
                for alias in node.names:
                    if _is_internal_module(alias.name, 0):
                        if alias.asname:
                            self.cur()[alias.asname] = alias.name
                        else:
                            top = alias.name.split(".")[0]
                            self.cur()[top] = top

            def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
                if _is_internal_module(node.module, node.level):
                    base = _resolve_import_from_target(rel, node.module, node.level)
                    for alias in node.names:
                        if _is_private_symbol(alias.name):
                            hits.append(f"{rel}:{node.lineno}: 跨模块私有导入 {base or node.module}.{alias.name}")
                        else:
                            cand = f"{base}.{alias.name}" if base else alias.name
                            if cand in known_mods:
                                self.cur()[alias.asname or alias.name] = cand

            def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
                # 装饰器、默认参数值、注解均在外层作用域求值
                for dec in node.decorator_list:
                    self.visit(dec)
                for default in node.args.defaults:
                    self.visit(default)
                for kw_def in node.args.kw_defaults:
                    if kw_def is not None:
                        self.visit(kw_def)
                for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                    if arg.annotation is not None:
                        self.visit(arg.annotation)
                if node.args.vararg and node.args.vararg.annotation is not None:
                    self.visit(node.args.vararg.annotation)
                if node.args.kwarg and node.args.kwarg.annotation is not None:
                    self.visit(node.args.kwarg.annotation)
                if node.returns is not None:
                    self.visit(node.returns)

                inner = dict(self.cur())
                for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                    inner.pop(arg.arg, None)
                if node.args.vararg:
                    inner.pop(node.args.vararg.arg, None)
                if node.args.kwarg:
                    inner.pop(node.args.kwarg.arg, None)
                for local_name in _collect_direct_scope_bindings(node.body):
                    inner.pop(local_name, None)

                self.scopes.append(inner)
                for st in node.body:
                    self.visit(st)
                self.scopes.pop()

            visit_FunctionDef = _visit_func
            visit_AsyncFunctionDef = _visit_func

            def visit_Lambda(self, node: ast.Lambda) -> None:
                for default in node.args.defaults:
                    self.visit(default)
                for kw_def in node.args.kw_defaults:
                    if kw_def is not None:
                        self.visit(kw_def)
                inner = dict(self.cur())
                for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                    inner.pop(arg.arg, None)
                if node.args.vararg:
                    inner.pop(node.args.vararg.arg, None)
                if node.args.kwarg:
                    inner.pop(node.args.kwarg.arg, None)
                self.scopes.append(inner)
                self.visit(node.body)
                self.scopes.pop()

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                for dec in node.decorator_list:
                    self.visit(dec)
                for base in node.bases:
                    self.visit(base)
                for kw in node.keywords:
                    self.visit(kw.value)
                inner = dict(self.cur())
                for local_name in _collect_direct_scope_bindings(node.body):
                    inner.pop(local_name, None)
                self.scopes.append(inner)
                for st in node.body:
                    self.visit(st)
                self.scopes.pop()

            def _visit_comp(self, generators: list[ast.comprehension], body_exprs: list[ast.expr]) -> None:
                # 首个 generator 的 iter 在外层作用域求值
                if generators:
                    self.visit(generators[0].iter)
                inner = dict(self.cur())
                self.scopes.append(inner)
                for idx, gen in enumerate(generators):
                    if idx > 0:
                        self.visit(gen.iter)
                    bound: set[str] = set()
                    _record_target_names(gen.target, bound)
                    for name in bound:
                        inner.pop(name, None)
                    for cond in gen.ifs:
                        self.visit(cond)
                for expr in body_exprs:
                    self.visit(expr)
                self.scopes.pop()

            def visit_ListComp(self, node: ast.ListComp) -> None:
                self._visit_comp(node.generators, [node.elt])

            def visit_SetComp(self, node: ast.SetComp) -> None:
                self._visit_comp(node.generators, [node.elt])

            def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
                self._visit_comp(node.generators, [node.elt])

            def visit_DictComp(self, node: ast.DictComp) -> None:
                self._visit_comp(node.generators, [node.key, node.value])

            def visit_Attribute(self, node: ast.Attribute) -> None:
                if _is_private_symbol(node.attr):
                    mod = _resolve_mod_expr(node.value, self.cur(), known_mods)
                    if mod is not None:
                        hits.append(f"{rel}:{node.lineno}: 跨模块私有属性访问 {mod}.{node.attr}")
                self.generic_visit(node)

            def visit_Call(self, node: ast.Call) -> None:
                if (
                    isinstance(node.func, ast.Name)
                    and node.func.id in ("getattr", "setattr", "hasattr", "delattr")
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                    and _is_private_symbol(node.args[1].value)
                ):
                    mod = _resolve_mod_expr(node.args[0], self.cur(), known_mods)
                    if mod is not None:
                        hits.append(
                            f"{rel}:{node.lineno}: 跨模块反射访问 {node.func.id}({mod}, {node.args[1].value!r})"
                        )
                self.generic_visit(node)

        _Visitor().visit(tree)

    return sorted(set(hits))


def test_private_coupling_guard_self_test() -> None:
    """正反例自测：合法遮蔽放行，并覆盖 8 类曾经绕过的私有耦合反例。"""
    clean = {
        "pipeline/a.py": "def pub(): return 1\n",
        "pipeline/b.py": (
            "from pipeline import a\n"
            "from pipeline.a import pub\n"
            "def f(a):\n"
            "    return a._inst_field\n"
            "def h(items):\n"
            "    return [a._inst for a in items]\n"
            "def g():\n"
            "    return a.pub() + pub()\n"
        ),
    }
    assert find_private_cross_module_couplings(clean) == []

    # 8 类绕过反例 + 基础导入/属性反例，每类均须精确命中
    bypass_cases = [
        ("from_import", "from pipeline.a import _s\n"),
        ("basic_attr", "from pipeline import a\ndef run():\n    return a._s()\n"),
        ("if_header", "from pipeline import a\nif a._s():\n    pass\n"),
        ("for_header", "from pipeline import a\nfor x in a._s():\n    pass\n"),
        ("while_header", "from pipeline import a\nwhile a._s():\n    break\n"),
        ("with_header", "from pipeline import a\nwith a._s():\n    pass\n"),
        ("chained_import", "import pipeline.a\npipeline.a._s()\n"),
        ("default_arg", "from pipeline import a\ndef f(x=a._X):\n    return x\n"),
        ("decorator", "from pipeline import a\n@a._dec\ndef f():\n    return 1\n"),
        ("nested_fn_shadow", "from pipeline import a\ndef f():\n    def inner():\n        a = 1\n        return a\n    return a._s()\n"),
        ("getattr_call", "from pipeline import a\ndef f():\n    return getattr(a, '_s')()\n"),
        ("setattr_call", "from pipeline import a\ndef f():\n    setattr(a, '_s', 1)\n"),
        ("comp_iter", "from pipeline import a\ndef f():\n    return [x for x in a._s()]\n"),
    ]
    for label, src in bypass_cases:
        sample = {"pipeline/a.py": "_X = 1\ndef _s(): return []\n", "pipeline/b.py": src}
        got = find_private_cross_module_couplings(sample)
        assert len(got) >= 1, f"私有耦合守卫漏报反例 [{label}]: {src!r}"


def test_zero_production_private_cross_module_coupling() -> None:
    files = _collect_prod_python_files()
    hits = find_private_cross_module_couplings(files)
    assert hits == [], "检测到生产代码跨模块私有符号耦合：\n" + "\n".join(hits)


# ---------------------------------------------------------------------------
# 3. 零运行时循环依赖（全仓顶层 + 五大深模块子包内部含门面反导与跨外部桥接环）
# ---------------------------------------------------------------------------

STRICT_DAG_PACKAGES = (
    "pipeline.cloud",
    "pipeline.agent.llm",
    "pipeline.tts",
    "pipeline.agent.session",
    "pipeline.render",
)


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _tarjan_cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    cycles: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(graph.get(v, ())):
            if w not in graph:
                continue
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1 or (len(comp) == 1 and comp[0] in graph.get(comp[0], ())):
                cycles.append(sorted(comp))

    for node in sorted(graph):
        if node not in indices:
            strongconnect(node)
    return cycles


def _extract_imports_from_stmts(
    stmts: list[ast.stmt], *, include_lazy: bool
) -> list[ast.Import | ast.ImportFrom]:
    out: list[ast.Import | ast.ImportFrom] = []

    def walk_stmts(body: list[ast.stmt]) -> None:
        for node in body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                out.append(node)
            elif isinstance(node, ast.If):
                if _is_type_checking_guard(node.test):
                    walk_stmts(node.orelse)
                else:
                    walk_stmts(node.body)
                    walk_stmts(node.orelse)
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
                walk_stmts(node.body)
                walk_stmts(node.orelse)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                walk_stmts(node.body)
            elif isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
                walk_stmts(node.body)
                for h in node.handlers:
                    walk_stmts(h.body)
                walk_stmts(node.orelse)
                walk_stmts(node.finalbody)
            elif hasattr(ast, "Match") and isinstance(node, ast.Match):
                for case in node.cases:
                    walk_stmts(case.body)
            elif include_lazy and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                walk_stmts(node.body)

    walk_stmts(stmts)
    return out


def _build_import_graph(
    files: dict[str, str],
    *,
    include_lazy: bool = False,
    skip_outgoing_for: set[str] | None = None,
) -> dict[str, set[str]]:
    rel_to_mod: dict[str, str] = {}
    for rel in files:
        if rel.endswith("/__init__.py"):
            rel_to_mod[rel] = rel[: -len("/__init__.py")].replace("/", ".")
        elif rel.endswith(".py"):
            rel_to_mod[rel] = rel[:-3].replace("/", ".")
    known = set(rel_to_mod.values())
    graph: dict[str, set[str]] = {m: set() for m in known}
    skip_out = skip_outgoing_for or set()

    for rel, text in files.items():
        mod = rel_to_mod[rel]
        if mod in skip_out:
            continue
        tree = ast.parse(text, filename=rel)
        for imp in _extract_imports_from_stmts(tree.body, include_lazy=include_lazy):
            targets: list[str] = []
            if isinstance(imp, ast.Import):
                targets.extend(a.name for a in imp.names)
            else:
                base = _resolve_import_from_target(rel, imp.module, imp.level)
                sub_matched = False
                for a in imp.names:
                    cand = f"{base}.{a.name}" if base else a.name
                    if cand in known:
                        targets.append(cand)
                        sub_matched = True
                # 若是 `from . import submod` 且全部命中同包子模块，不再向父包 __init__ 建假边；
                # 仅当显式指名模块（from .pkg import sym）或导入 __init__ 自身符号时指向 base。
                if base and (imp.module is not None or not sub_matched):
                    targets.append(base)
            for tgt in targets:
                if tgt in known and tgt != mod:
                    graph[mod].add(tgt)
    return graph


def find_runtime_import_cycles(files: dict[str, str], *, include_lazy: bool = False) -> list[list[str]]:
    """纯函数：扫描内部模块导入图中的环（自动忽略 `if TYPE_CHECKING:`）。"""
    return _tarjan_cycles(_build_import_graph(files, include_lazy=include_lazy))


def find_package_internal_cycles(pkg_mod: str, files: dict[str, str]) -> list[list[str]]:
    """纯函数：校验指定深模块子包内部（含门面反导与经外部桥接模块回指子包）严格无环。

    分两层检查：
    1. 子包图（含 `pkg_mod/__init__.py`、不含 `__main__.py`，含函数内延迟导入）：
       拦截子模块间直接/延迟互导，以及任意子模块静态或延迟反导所属顶层包门面 `pkg_mod`。
    2. 全仓跨桥图（含延迟导入，剔除 `pkg_mod.__init__` 自身的扇出边以避免外部合法调门面造成假并环）：
       拦截 `pkg.a -> bridge -> pkg.b -> pkg.a` 等经包外模块绕回同包子模块的隐蔽环。
    """
    prefix = pkg_mod.replace(".", "/") + "/"
    pkg_with_init = {
        rel: text
        for rel, text in files.items()
        if rel.startswith(prefix) and not rel.endswith("/__main__.py")
    }
    cycles = find_runtime_import_cycles(pkg_with_init, include_lazy=True)

    # 2. 跨外部桥接环检测
    sub_mods = {
        rel[:-3].replace("/", ".")
        for rel in files
        if rel.startswith(prefix) and not rel.endswith(("/__init__.py", "/__main__.py"))
    }
    bridge_graph = _build_import_graph(files, include_lazy=True, skip_outgoing_for={pkg_mod})
    for scc in _tarjan_cycles(bridge_graph):
        if any(m in sub_mods for m in scc) and scc not in cycles:
            cycles.append(scc)

    return sorted(cycles)


def test_cycle_guard_self_test() -> None:
    """正反例自测：放行无环/TYPE_CHECKING，拦截顶层环、子包内懒循环、子模块延迟反导门面与跨外部桥接环。"""
    acyclic = {
        "pipeline/a.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from pipeline import b\n",
        "pipeline/b.py": "from pipeline import a\n",
    }
    assert find_runtime_import_cycles(acyclic) == []

    cyclic = {
        "pipeline/a.py": "from pipeline import b\n",
        "pipeline/b.py": "from pipeline import a\n",
    }
    assert find_runtime_import_cycles(cyclic) == [["pipeline.a", "pipeline.b"]]

    acyclic_pkg = {
        "pipeline/p/__init__.py": "from . import a, b\n",
        "pipeline/p/a.py": "X = 1\n",
        "pipeline/p/b.py": "from . import a\nY = a.X\n",
    }
    assert find_runtime_import_cycles(acyclic_pkg) == []
    assert find_package_internal_cycles("pipeline.p", acyclic_pkg) == []

    cyclic_pkg_init = {
        "pipeline/p/__init__.py": "CONST = 1\nfrom . import a\n",
        "pipeline/p/a.py": "from . import CONST\n",
    }
    assert find_runtime_import_cycles(cyclic_pkg_init) == [["pipeline.p", "pipeline.p.a"]]

    lazy_pkg_cycle = {
        "pipeline/foo/__init__.py": "from . import x, y\n",
        "pipeline/foo/x.py": "def f():\n    from . import y\n",
        "pipeline/foo/y.py": "from . import x\n",
    }
    assert find_package_internal_cycles("pipeline.foo", lazy_pkg_cycle) == [["pipeline.foo.x", "pipeline.foo.y"]]

    # 反例 9：子模块函数内延迟反导所属顶层包门面 `from pipeline import foo`
    lazy_facade_backedge = {
        "pipeline/foo/__init__.py": "from . import a, b\n",
        "pipeline/foo/a.py": "def f():\n    from pipeline import foo\n    return foo.b.g()\n",
        "pipeline/foo/b.py": "from . import a\ndef g():\n    return 1\n",
    }
    assert find_package_internal_cycles("pipeline.foo", lazy_facade_backedge) == [
        ["pipeline.foo", "pipeline.foo.a", "pipeline.foo.b"]
    ]

    # 反例 10：经包外桥接模块 `bridge.py` 绕回同包另一子模块成环
    external_bridge_cycle = {
        "pipeline/foo/__init__.py": "from . import a, b\n",
        "pipeline/foo/a.py": "def f():\n    from pipeline import bridge\n    return bridge.call()\n",
        "pipeline/foo/b.py": "from . import a\ndef g():\n    return 1\n",
        "pipeline/bridge.py": "from pipeline.foo import b\ndef call():\n    return b.g()\n",
    }
    assert find_package_internal_cycles("pipeline.foo", external_bridge_cycle) == [
        ["pipeline.bridge", "pipeline.foo.a", "pipeline.foo.b"]
    ]


def test_zero_top_level_runtime_cycles_and_strict_subpackage_dags() -> None:
    files = _collect_prod_python_files()
    top_cycles = find_runtime_import_cycles(files, include_lazy=False)
    assert top_cycles == [], f"检测到顶层运行时循环依赖：{top_cycles}"

    for pkg in STRICT_DAG_PACKAGES:
        pkg_cycles = find_package_internal_cycles(pkg, files)
        assert pkg_cycles == [], f"深模块子包 {pkg} 内部/跨桥存在循环依赖（含延迟导入）：{pkg_cycles}"


# ---------------------------------------------------------------------------
# 3b. 五大深模块子包严格自底向上分层 DAG 守卫
# ---------------------------------------------------------------------------

# 每层为同级模块元组，索引越小层级越低；上层模块只能导入严格更低层（rank[dst] < rank[src]）。
# 仅统计运行时导入（含函数内延迟导入，自动忽略 `if TYPE_CHECKING:` 静态类型注解）。
STRICT_DAG_LAYERS: dict[str, tuple[tuple[str, ...], ...]] = {
    "pipeline.cloud": (
        ("config",),
        ("ssh_plan", "task_plan"),
        ("transport",),
        ("setup_ops", "lifecycle", "status_ops", "ops"),
        ("cli",),
    ),
    "pipeline.agent.llm": (
        ("settings",),
        ("wire_openai", "wire_anthropic", "wire_google", "wire_bedrock"),
        ("transport",),
        ("loop_types",),
        ("loop_state",),
        ("loop_chat", "loop_parallel"),
        ("loop",),
    ),
    "pipeline.tts": (
        ("settings",),
        ("qc_readback", "backend"),
        ("audio",),
        ("sharding",),
        ("runner",),
    ),
    "pipeline.agent.session": (
        ("types", "presentation", "script_sync"),
        ("gate",),
        ("context_ops",),
        ("runtime",),
        ("host",),
    ),
    "pipeline.render": (
        ("probe",),
        ("video_ops", "subtitles", "audio"),
        ("orchestrator",),
    ),
}


def find_subpackage_layer_violations(
    pkg_mod: str,
    layers: tuple[tuple[str, ...], ...],
    files: dict[str, str],
) -> list[str]:
    """纯函数：校验深模块子包所有模块均已归层且所有运行时导入严格指向更低层。"""
    prefix = pkg_mod.replace(".", "/") + "/"
    pkg_files = {
        rel: text
        for rel, text in files.items()
        if rel.startswith(prefix) and not rel.endswith(("/__init__.py", "/__main__.py"))
    }
    rank: dict[str, int] = {}
    for tier_idx, tier in enumerate(layers):
        for name in tier:
            rank[name] = tier_idx

    actual_mods = {rel[len(prefix) : -3] for rel in pkg_files}
    errors: list[str] = []
    for mod in sorted(actual_mods - set(rank)):
        errors.append(f"{pkg_mod}.{mod}: 未在 STRICT_DAG_LAYERS 中登记所属层级")
    for mod in sorted(set(rank) - actual_mods):
        errors.append(f"{pkg_mod}.{mod}: STRICT_DAG_LAYERS 存在已删除死条目")

    graph = _build_import_graph(pkg_files, include_lazy=True)
    mod_prefix = pkg_mod + "."
    for full_src, targets in sorted(graph.items()):
        if not full_src.startswith(mod_prefix):
            continue
        src = full_src[len(mod_prefix) :]
        if src not in rank:
            continue
        for full_dst in sorted(targets):
            if not full_dst.startswith(mod_prefix):
                continue
            dst = full_dst[len(mod_prefix) :]
            if dst not in rank:
                continue
            if rank[dst] >= rank[src]:
                kind = "同层横向依赖" if rank[dst] == rank[src] else "逆向上层依赖"
                errors.append(
                    f"{pkg_mod}.{src}(L{rank[src]}) -> {pkg_mod}.{dst}(L{rank[dst]}): 违反严格分层 DAG（{kind}）"
                )
    return errors


def test_subpackage_layer_guard_self_test() -> None:
    """正反例自测：严格下层导入与 TYPE_CHECKING 放行；同层、逆向、延迟逆向与未登记模块均拦截。"""
    layers = (("base",), ("mid_a", "mid_b"), ("top",))
    ok_files = {
        "pipeline/p/base.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from .top import Top\nX = 1\n",
        "pipeline/p/mid_a.py": "from . import base\nA = base.X\n",
        "pipeline/p/mid_b.py": "from . import base\nB = base.X\n",
        "pipeline/p/top.py": "from . import mid_a, mid_b\nclass Top: pass\n",
    }
    assert find_subpackage_layer_violations("pipeline.p", layers, ok_files) == []

    peer_files = {**ok_files, "pipeline/p/mid_a.py": "from . import base, mid_b\n"}
    assert any("同层横向依赖" in e for e in find_subpackage_layer_violations("pipeline.p", layers, peer_files))

    upward_lazy = {**ok_files, "pipeline/p/base.py": "def f():\n    from . import mid_a\n    return mid_a\n"}
    assert any("逆向上层依赖" in e for e in find_subpackage_layer_violations("pipeline.p", layers, upward_lazy))

    unregistered = {**ok_files, "pipeline/p/rogue.py": "X = 1\n"}
    assert any("未在 STRICT_DAG_LAYERS 中登记" in e for e in find_subpackage_layer_violations("pipeline.p", layers, unregistered))

    dead_entry = {k: v for k, v in ok_files.items() if k != "pipeline/p/mid_b.py"}
    assert any("已删除死条目" in e for e in find_subpackage_layer_violations("pipeline.p", layers, dead_entry))


def test_strict_subpackage_layer_hierarchy_real_repo() -> None:
    files = _collect_prod_python_files()
    assert tuple(STRICT_DAG_LAYERS) == STRICT_DAG_PACKAGES
    for pkg, layers in STRICT_DAG_LAYERS.items():
        errs = find_subpackage_layer_violations(pkg, layers, files)
        assert errs == [], f"深模块子包 {pkg} 违反严格自底向上分层 DAG：\n" + "\n".join(errs)


# ---------------------------------------------------------------------------
# 4. 五大深模块子包零未用死 import（F401 门禁）
# ---------------------------------------------------------------------------


def check_unused_imports_f401(targets: list[Path], *, cwd: Path = ROOT) -> list[str]:
    """纯函数包装：通过 ruff F401 检查目标文件/目录中的未用 import。"""
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--select",
            "F401",
            "--output-format",
            "concise",
            "--no-cache",
            *[str(t) for t in targets],
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        return []
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip() and not ln.startswith("Found ")]
    return lines or [proc.stderr.strip() or f"ruff F401 exited {proc.returncode}"]


def test_subpackage_f401_guard_self_test(tmp_path: Path) -> None:
    """正反例自测：干净模块放行，未用 import 必拦。"""
    ok_file = tmp_path / "clean.py"
    ok_file.write_text("import os\nX = os.name\n", encoding="utf-8")
    assert check_unused_imports_f401([ok_file], cwd=tmp_path) == []

    bad_file = tmp_path / "dirty.py"
    bad_file.write_text("import json\nX = 1\n", encoding="utf-8")
    hits = check_unused_imports_f401([bad_file], cwd=tmp_path)
    assert any("F401" in h and "json" in h for h in hits), hits


def test_strict_subpackages_zero_unused_imports() -> None:
    targets = [ROOT / pkg.replace(".", "/") for pkg in STRICT_DAG_PACKAGES]
    hits = check_unused_imports_f401(targets)
    assert hits == [], "五大深模块子包存在未用死 import（F401）：\n" + "\n".join(hits)


# ---------------------------------------------------------------------------
# 5. 架构导航文档（docs/dev/ARCHITECTURE.md）与真实代码库一致性
# ---------------------------------------------------------------------------

_DOC_PATH_RE = re.compile(r"`((?:pipeline|tools|desktop/src|tests|docs)/[^`\s]+)`")


def check_architecture_doc(doc_text: str, repo_root: Path) -> list[str]:
    """纯函数：校验架构文档引用路径全部存在，且覆盖 `pipeline/`、`pipeline/agent/` 与 `tools/` 全量现役模块。"""
    errors: list[str] = []
    for raw in sorted(set(_DOC_PATH_RE.findall(doc_text))):
        if any(ch in raw for ch in ("*", "<", ">", "{", "}", "…")):
            continue
        clean = raw.rstrip("/")
        if not (repo_root / clean).exists():
            errors.append(f"架构文档引用了不存在的路径: `{raw}`")

    scan_dirs: tuple[tuple[str, bool], ...] = (
        ("pipeline", True),
        ("pipeline/agent", True),
        ("tools", False),
    )
    for rel_dir, include_subpkgs in scan_dirs:
        base_dir = repo_root / rel_dir
        if not base_dir.is_dir():
            continue
        for p in sorted(base_dir.iterdir()):
            if p.name.startswith("_") or p.name == "__pycache__":
                continue
            if p.is_file() and p.suffix == ".py":
                token = f"{rel_dir}/{p.name}"
            elif include_subpkgs and p.is_dir() and (p / "__init__.py").is_file():
                token = f"{rel_dir}/{p.name}/"
            else:
                continue
            if f"`{token}`" not in doc_text:
                errors.append(f"现役模块未在 docs/dev/ARCHITECTURE.md 登记: `{token}`")
    return errors


def test_architecture_doc_guard_self_test(tmp_path: Path) -> None:
    """正反例自测：文档路径存在性及 pipeline/、pipeline/agent/、tools/ 全量覆盖校验。"""
    (tmp_path / "pipeline" / "agent").mkdir(parents=True)
    (tmp_path / "tools").mkdir()
    (tmp_path / "pipeline" / "alpha.py").write_text("", encoding="utf-8")
    (tmp_path / "pipeline" / "agent" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pipeline" / "agent" / "beta.py").write_text("", encoding="utf-8")
    (tmp_path / "tools" / "gamma.py").write_text("", encoding="utf-8")

    ok_doc = "`pipeline/alpha.py` `pipeline/agent/` `pipeline/agent/beta.py` `tools/gamma.py`"
    assert check_architecture_doc(ok_doc, tmp_path) == []
    assert any("不存在的路径" in e for e in check_architecture_doc(ok_doc + " `pipeline/ghost.py`", tmp_path))
    assert any("pipeline/agent/beta.py" in e for e in check_architecture_doc("`pipeline/alpha.py` `pipeline/agent/` `tools/gamma.py`", tmp_path))
    assert any("tools/gamma.py" in e for e in check_architecture_doc("`pipeline/alpha.py` `pipeline/agent/` `pipeline/agent/beta.py`", tmp_path))


def test_architecture_doc_matches_real_repo() -> None:
    doc_path = ROOT / "docs" / "dev" / "ARCHITECTURE.md"
    assert doc_path.is_file(), "缺少 docs/dev/ARCHITECTURE.md"
    errors = check_architecture_doc(doc_path.read_text(encoding="utf-8"), ROOT)
    assert errors == [], "docs/dev/ARCHITECTURE.md 与真实代码树不一致：\n" + "\n".join(errors)


# ---------------------------------------------------------------------------
# 5b. 全量活动工程文档仓内路径有效性 + plans/ 命名与索引对齐守卫
# ---------------------------------------------------------------------------

_ENG_DOC_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"((?:pipeline|tools|scripts|desktop/src|desktop/tests|tests|docs|config|skills)/"
    r"[A-Za-z0-9_./-]+(?:\.(?:tsx|mjs|cjs|ipynb|json|yml|ts|py|js|sh|md)|/))"
)

# 合法本机私有/逐番配置路径（gitignored，干净 clone 下本就不应存在）
_GITIGNORED_LOCAL_DOC_PATHS = frozenset({
    "config/project.json",
    "config/voice.json",
    "config/bgm.json",
    "config/characters.json",
    "config/scenes.json",
    "config/agent.local.json",
    "config/auth.local.json",
    "config/cloud.local.json",
    "config/web.local.json",
    "skills/write-script/SKILL.local.md",
    "skills/write-script/VOICE.local.md",
})

ENGINEERING_DOCS_FOR_PATH_CHECK = (
    "AGENTS.md",
    "docs/INDEX.md",
    "docs/dev/ARCHITECTURE.md",
    "docs/dev/DEPENDENCY-SOP.md",
    "docs/dev/STANDARD.md",
    "docs/dev/plans/README.md",
)


def check_engineering_doc_repo_paths(doc_text: str, rel_doc: str, repo_root: Path) -> list[str]:
    """纯函数：校验工程文档行内代码与命令行代码块中引用的仓内路径全部存在。"""
    errors: list[str] = []
    in_fence = False
    for lineno, line in enumerate(doc_text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        # 行内代码段或围栏代码块内容均提取校验（保留命令行如 `uv run pytest -q tests/test_x.py`）
        segments = [line] if in_fence else re.findall(r"`([^`]+)`", line)
        for seg in segments:
            for m in _ENG_DOC_PATH_RE.finditer(seg):
                raw = m.group(1)
                clean = raw.rstrip("/")
                if any(ch in raw for ch in ("*", "<", ">", "{", "}", "…")):
                    continue
                if clean in _GITIGNORED_LOCAL_DOC_PATHS or ".local." in clean:
                    continue
                if not (repo_root / clean).exists():
                    errors.append(f"{rel_doc}:{lineno}: 引用了不存在的仓内路径 `{raw}`")
    return errors


def test_engineering_doc_repo_paths_self_test(tmp_path: Path) -> None:
    """正反例自测：合法路径、命令串、.tsx、特殊文件名与 gitignored 本地配置放行；断链与错误测试路径必拦。"""
    (tmp_path / "tests").mkdir()
    (tmp_path / "desktop/src/renderer").mkdir(parents=True)
    (tmp_path / "docs/runbook").mkdir(parents=True)
    (tmp_path / "tests/test_agent_chrome.py").write_text("", encoding="utf-8")
    (tmp_path / "desktop/src/renderer/PreviewPane.tsx").write_text("", encoding="utf-8")
    (tmp_path / "docs/runbook/02.5-human-review.md").write_text("", encoding="utf-8")

    ok = (
        "运行 `uv run pytest -q tests/test_agent_chrome.py` 与 `desktop/src/renderer/PreviewPane.tsx`。\n"
        "特殊名 `docs/runbook/02.5-human-review.md`、占位 `tests/test_<模块>.py` 与本地 `config/project.json`、`config/foo.local.json` 放行。\n"
        "```bash\n"
        "uv run pytest -q tests/test_agent_chrome.py\n"
        "```\n"
    )
    assert check_engineering_doc_repo_paths(ok, "docs/dev/SOP.md", tmp_path) == []

    bad = (
        "命令 `uv run pytest -q tests/test_web_chrome.py`\n"
        "渲染 `desktop/src/renderer/Ghost.tsx`\n"
        "```bash\n"
        "uv run pytest -q tests/test_missing.py\n"
        "```\n"
    )
    errs = check_engineering_doc_repo_paths(bad, "docs/dev/SOP.md", tmp_path)
    assert len(errs) == 3
    assert any("tests/test_web_chrome.py" in e for e in errs)
    assert any("desktop/src/renderer/Ghost.tsx" in e for e in errs)
    assert any("tests/test_missing.py" in e for e in errs)


def test_engineering_docs_repo_paths_exist() -> None:
    all_errors: list[str] = []
    for rel in ENGINEERING_DOCS_FOR_PATH_CHECK:
        p = ROOT / rel
        if not p.is_file():
            continue
        all_errors.extend(check_engineering_doc_repo_paths(p.read_text(encoding="utf-8"), rel, ROOT))
    assert all_errors == [], "活动工程文档存在失效的仓内路径引用：\n" + "\n".join(all_errors)


_PLAN_FILENAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-[a-z0-9]+(?:-[a-z0-9]+)*\.md$")
LEGACY_PLAN_NAME_EXEMPT = frozenset({"2026-08-21-检索降级红旗.md"})


def check_plans_naming_and_registry(
    plan_filenames: list[str],
    readme_text: str,
    *,
    legacy_exempt: frozenset[str] = LEGACY_PLAN_NAME_EXEMPT,
) -> list[str]:
    """纯函数：校验 `docs/dev/plans/*.md` 命名规范（有界历史豁免）及与 `README.md` 索引表双向一致。"""
    errors: list[str] = []
    actual = sorted(f for f in plan_filenames if f != "README.md")
    actual_set = set(actual)

    for stale in sorted(legacy_exempt - actual_set):
        errors.append(f"plans 命名豁免存在已删除死条目（请移出 LEGACY_PLAN_NAME_EXEMPT）: {stale}")

    for name in actual:
        if name in legacy_exempt:
            continue
        if not _PLAN_FILENAME_RE.match(name):
            errors.append(f"方案文件名不符合 YYYY-MM-DD-<ascii-kebab>.md 规范: {name}")

    linked = set(re.findall(r"\]\(([^)#/]+\.md)\)", readme_text))
    for missing_in_readme in sorted(actual_set - linked):
        errors.append(f"方案文件未在 docs/dev/plans/README.md 登记: {missing_in_readme}")
    for ghost_in_readme in sorted(linked - actual_set):
        errors.append(f"docs/dev/plans/README.md 登记了不存在的方案文件: {ghost_in_readme}")
    return errors


def test_plans_naming_and_registry_self_test() -> None:
    """正反例自测：合法命名与历史豁免放行；新增中文/大写/无日期/漏登记/死豁免全拦。"""
    readme = (
        "| [A](2026-12-13-dep-forward-compat.md) |\n"
        "| [B](2026-08-21-检索降级红旗.md) |\n"
    )
    assert check_plans_naming_and_registry(
        ["README.md", "2026-12-13-dep-forward-compat.md", "2026-08-21-检索降级红旗.md"],
        readme,
    ) == []

    errs_bad_name = check_plans_naming_and_registry(
        ["README.md", "2026-12-13-dep-forward-compat.md", "2026-08-21-检索降级红旗.md", "2026-12-20-Bad_Name.md", "2026-12-20-中文新方案.md"],
        readme + "| [C](2026-12-20-Bad_Name.md) |\n| [D](2026-12-20-中文新方案.md) |\n",
    )
    assert len(errs_bad_name) == 2

    errs_unlisted = check_plans_naming_and_registry(
        ["README.md", "2026-12-13-dep-forward-compat.md", "2026-08-21-检索降级红旗.md", "2026-12-20-unlisted.md"],
        readme,
    )
    assert any("未在 docs/dev/plans/README.md 登记" in e for e in errs_unlisted)

    errs_stale_exempt = check_plans_naming_and_registry(
        ["README.md", "2026-12-13-dep-forward-compat.md"],
        "| [A](2026-12-13-dep-forward-compat.md) |\n",
    )
    assert any("已删除死条目" in e for e in errs_stale_exempt)


def test_plans_naming_and_readme_registry_parity() -> None:
    plans_dir = ROOT / "docs" / "dev" / "plans"
    files = sorted(p.name for p in plans_dir.glob("*.md"))
    readme_text = (plans_dir / "README.md").read_text(encoding="utf-8")
    errors = check_plans_naming_and_registry(files, readme_text)
    assert errors == [], "docs/dev/plans/ 命名或索引登记不一致：\n" + "\n".join(errors)


# ---------------------------------------------------------------------------
# 6. Python ↔ Desktop 出站/入站帧协议双向一致性
# ---------------------------------------------------------------------------


def extract_python_inbound_frames(src: str) -> set[str]:
    """从 protocol.py AST 中提取 `_INBOUND_KEYS` 闭集键名。"""
    tree = ast.parse(src)
    for stmt in tree.body:
        target_name: str | None = None
        value: ast.AST | None = None
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target_name, value = stmt.target.id, stmt.value
        elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            target_name, value = stmt.targets[0].id, stmt.value
        if target_name == "_INBOUND_KEYS" and isinstance(value, ast.Dict):
            keys: set[str] = set()
            for k in value.keys:
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    keys.add(k.value)
            return keys
    raise AssertionError("未在 protocol.py 中找到 _INBOUND_KEYS 字典声明")


def extract_desktop_inbound_frames(scan_ts_src: str) -> set[str]:
    """从 desktop/tests/static/scan.ts 中提取 `INBOUND_TYPES = new Set([...])` 闭集。"""
    m = re.search(r"const\s+INBOUND_TYPES\s*=\s*new\s+Set\(\[(.*?)\]\)", scan_ts_src, re.DOTALL)
    assert m is not None, "未在 desktop/tests/static/scan.ts 中找到 INBOUND_TYPES 声明"
    return set(re.findall(r'"([a-z_]+)"', m.group(1)))


def extract_python_outbound_frames(src: str, inbound_types: set[str] | None = None) -> set[str]:
    """从 protocol.py AST 中提取全部出站帧 `{"t": "<kind>"}` 字面量集合。"""
    if inbound_types is None:
        inbound_types = extract_python_inbound_frames(src) if "_INBOUND_KEYS" in src else set()
    tree = ast.parse(src)
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        for k, v in zip(node.keys, node.values):
            if (
                isinstance(k, ast.Constant)
                and k.value == "t"
                and isinstance(v, ast.Constant)
                and isinstance(v.value, str)
                and v.value not in inbound_types
            ):
                found.add(v.value)
    return found


def extract_ts_outbound_frames(src: str) -> set[str]:
    """从 desktop/src/shared/convFrames.ts 中提取 `export const OUT_TYPES = [...]` 闭集。"""
    m = re.search(r"export\s+const\s+OUT_TYPES\s*=\s*\[(.*?)\]\s*as\s+const", src, re.DOTALL)
    assert m is not None, "未在 convFrames.ts 中找到 OUT_TYPES 闭集声明"
    return set(re.findall(r'"([a-z_]+)"', m.group(1)))


def test_protocol_frame_parity_self_test() -> None:
    py_ok = (
        '_INBOUND_KEYS: dict[str, frozenset[str]] = {"user_message": frozenset({"text"}), "shutdown": frozenset()}\n'
        'def emit(): return {"t": "ready"}, {"t": "bye"}, {"t": "shutdown"}\n'
    )
    ts_out_ok = 'export const OUT_TYPES = ["ready", "bye"] as const;\n'
    ts_in_ok = 'const INBOUND_TYPES = new Set(["user_message", "shutdown"]);\n'
    assert extract_python_outbound_frames(py_ok) == extract_ts_outbound_frames(ts_out_ok)
    assert extract_python_inbound_frames(py_ok) == extract_desktop_inbound_frames(ts_in_ok)

    ts_out_drift = 'export const OUT_TYPES = ["ready"] as const;\n'
    ts_in_drift = 'const INBOUND_TYPES = new Set(["user_message", "shutdown", "extra"]);\n'
    assert extract_python_outbound_frames(py_ok) != extract_ts_outbound_frames(ts_out_drift)
    assert extract_python_inbound_frames(py_ok) != extract_desktop_inbound_frames(ts_in_drift)


def test_python_desktop_outbound_frame_parity() -> None:
    py_src = (ROOT / "pipeline" / "agent" / "protocol.py").read_text(encoding="utf-8")
    ts_src = (ROOT / "desktop" / "src" / "shared" / "convFrames.ts").read_text(encoding="utf-8")
    py_frames = extract_python_outbound_frames(py_src)
    ts_frames = extract_ts_outbound_frames(ts_src)
    assert py_frames == ts_frames, (
        f"Python protocol.py 与 Desktop convFrames.ts 出站帧集合漂移：\n"
        f"  仅 Python 有: {sorted(py_frames - ts_frames)}\n"
        f"  仅 Desktop 有: {sorted(ts_frames - py_frames)}"
    )


def test_python_desktop_inbound_frame_parity() -> None:
    py_src = (ROOT / "pipeline" / "agent" / "protocol.py").read_text(encoding="utf-8")
    scan_src = (ROOT / "desktop" / "tests" / "static" / "scan.ts").read_text(encoding="utf-8")
    py_in = extract_python_inbound_frames(py_src)
    ts_in = extract_desktop_inbound_frames(scan_src)
    assert py_in == ts_in, (
        f"Python protocol.py::_INBOUND_KEYS 与 Desktop scan.ts::INBOUND_TYPES 入站帧集合漂移：\n"
        f"  仅 Python 有: {sorted(py_in - ts_in)}\n"
        f"  仅 Desktop 有: {sorted(ts_in - py_in)}"
    )
