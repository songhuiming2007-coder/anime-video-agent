"""架构可维护性与防反弹机械守卫（棘轮 + 零私有耦合 + 零循环 + 文档/协议一致性）。

每项守卫检查器均配备合成正反例自测，防止空跑或假绿。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# 1. 文件行数棘轮（Ratchet）
# ---------------------------------------------------------------------------

# 新建源码文件硬上限（pipeline/ 与 tools/）。
# 依据：五处核心上帝文件拆包后，绝大部分深模块子文件落在 200–1,110 行；
# 1,200 行足够承载完整深模块且远低于上帝文件劣化拐点。
PYTHON_NEW_FILE_MAX_LINES = 1200

# 存量超限文件基线表（只降不升）：
# - 若某文件增长超过基线 → 立即报错拦截；
# - 若某文件降到 <= 1,200 行或被删除 → 报错催促移出基线表，防止死条目占位。
PYTHON_LINE_RATCHET: dict[str, int] = {
    "pipeline/agent/auth.py": 3807,
    "pipeline/agent/cli.py": 3537,
    "pipeline/agent/tools.py": 3510,
    "pipeline/agent/web_chrome.py": 2554,
    "pipeline/agent/protocol.py": 2261,
    "pipeline/shots.py": 1978,
    "pipeline/vindex.py": 1949,
    "pipeline/chapters.py": 1900,
    "pipeline/acquire.py": 1827,
    "tools/motion_render.py": 1811,
    "pipeline/assemble.py": 1712,
    "pipeline/check_script.py": 1707,
    "pipeline/tts_daemon.py": 1690,
    "pipeline/agent/llm/loop.py": 1665,
    "pipeline/clips.py": 1474,
    "pipeline/agent/status_card.py": 1444,
    "pipeline/agent/memory.py": 1417,
    "pipeline/corrections.py": 1410,
    "pipeline/tickets.py": 1409,
    "pipeline/review.py": 1408,
    "pipeline/faces.py": 1368,
    "pipeline/ingest.py": 1334,
    "tools/colab_worker.py": 1333,
    "pipeline/approvals.py": 1331,
    "pipeline/cloud/lifecycle.py": 1292,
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
    assert any("超过硬上限" in e for e in check_python_line_ratchet({"pipeline/new.py": 1201, "pipeline/big.py": 1500}, ratchet=sample_ratchet))
    assert any("继续膨胀" in e for e in check_python_line_ratchet({"pipeline/big.py": 1501}, ratchet=sample_ratchet))
    assert any("死条目" in e for e in check_python_line_ratchet({"pipeline/small.py": 100}, ratchet=sample_ratchet))
    assert any("基线过期" in e for e in check_python_line_ratchet({"pipeline/big.py": 1100}, ratchet=sample_ratchet))


def test_python_line_ratchet_real_repo() -> None:
    files = _collect_prod_python_files()
    counts = {rel: len(text.splitlines()) for rel, text in files.items()}
    errors = check_python_line_ratchet(counts)
    assert errors == [], "Python 文件行数棘轮触发：\n" + "\n".join(errors)


# ---------------------------------------------------------------------------
# 2. 零生产跨模块私有符号耦合（from x import _foo 与 mod._foo）
# ---------------------------------------------------------------------------

def _is_private_symbol(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _is_internal_module(mod: str | None, level: int) -> bool:
    if level > 0:
        return True
    if not mod:
        return False
    top = mod.split(".")[0]
    return top in ("pipeline", "tools")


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
    parts = cur_rel[:-3].split("/")
    if parts[-1] == "__init__":
        pkg_parts = parts[:-1]
    else:
        pkg_parts = parts[:-1]
    up = level - 1
    if up > len(pkg_parts):
        return ""
    base = pkg_parts[: len(pkg_parts) - up] if up else pkg_parts
    if module:
        return ".".join(base + module.split("."))
    return ".".join(base)


def find_private_cross_module_couplings(files: dict[str, str]) -> list[str]:
    """纯函数：扫描跨模块私有符号导入与 `mod._sym` 属性访问。"""
    known_mods = _module_name_set(files)
    hits: list[str] = []

    for rel, text in sorted(files.items()):
        tree = ast.parse(text, filename=rel)

        def scan_block(stmts: list[ast.stmt], mod_aliases: dict[str, str]) -> None:
            local_aliases = dict(mod_aliases)
            for node in stmts:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if _is_internal_module(alias.name, 0):
                            bind = alias.asname or alias.name.split(".")[0]
                            local_aliases[bind] = alias.name
                elif isinstance(node, ast.ImportFrom):
                    if _is_internal_module(node.module, node.level):
                        base = _resolve_import_from_target(rel, node.module, node.level)
                        for alias in node.names:
                            if _is_private_symbol(alias.name):
                                hits.append(f"{rel}:{node.lineno}: 跨模块私有导入 {base or node.module}.{alias.name}")
                            else:
                                cand = f"{base}.{alias.name}" if base else alias.name
                                if cand in known_mods:
                                    local_aliases[alias.asname or alias.name] = cand
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    # 参数名屏蔽外层同名的模块别名（如 def f(host): host._x）
                    fn_aliases = dict(local_aliases)
                    for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                        fn_aliases.pop(arg.arg, None)
                    if node.args.vararg:
                        fn_aliases.pop(node.args.vararg.arg, None)
                    if node.args.kwarg:
                        fn_aliases.pop(node.args.kwarg.arg, None)
                    # 函数体先扫局部遮蔽再扫属性访问
                    for sub in ast.walk(node):
                        if isinstance(sub, (ast.Assign, ast.AnnAssign)):
                            targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
                            for tg in targets:
                                if isinstance(tg, ast.Name):
                                    fn_aliases.pop(tg.id, None)
                    scan_block(node.body, fn_aliases)
                    continue
                elif isinstance(node, ast.ClassDef):
                    scan_block(node.body, dict(local_aliases))
                    continue

                # 扫描当前语句内部的 Attribute 访问及复合语句子块
                if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                    scan_block(node.body, local_aliases)
                    scan_block(node.orelse, local_aliases)
                elif isinstance(node, (ast.With, ast.AsyncWith)):
                    scan_block(node.body, local_aliases)
                elif isinstance(node, ast.Try):
                    scan_block(node.body, local_aliases)
                    for h in node.handlers:
                        scan_block(h.body, local_aliases)
                    scan_block(node.orelse, local_aliases)
                    scan_block(node.finalbody, local_aliases)
                else:
                    for sub in ast.walk(node):
                        if (
                            isinstance(sub, ast.Attribute)
                            and isinstance(sub.value, ast.Name)
                            and sub.value.id in local_aliases
                            and _is_private_symbol(sub.attr)
                        ):
                            hits.append(
                                f"{rel}:{sub.lineno}: 跨模块私有属性访问 {local_aliases[sub.value.id]}.{sub.attr}"
                            )

        scan_block(tree.body, {})

    return sorted(set(hits))


def test_private_coupling_guard_self_test() -> None:
    """正反例自测：公开导入与同类遮蔽参数放行，跨模块私有导入与 mod._x 拦截。"""
    clean = {
        "pipeline/a.py": "def pub(): return 1\n",
        "pipeline/b.py": "from pipeline import a\nfrom pipeline.a import pub\ndef f(a):\n    return a._inst_field\ndef g():\n    return a.pub() + pub()\n",
    }
    assert find_private_cross_module_couplings(clean) == []

    bad_import = {
        "pipeline/a.py": "def _secret(): return 1\n",
        "pipeline/b.py": "from pipeline.a import _secret\n",
    }
    assert len(find_private_cross_module_couplings(bad_import)) == 1

    bad_attr = {
        "pipeline/a.py": "def _secret(): return 1\n",
        "pipeline/b.py": "from pipeline import a\ndef run():\n    return a._secret()\n",
    }
    assert len(find_private_cross_module_couplings(bad_attr)) == 1


def test_zero_production_private_cross_module_coupling() -> None:
    files = _collect_prod_python_files()
    hits = find_private_cross_module_couplings(files)
    assert hits == [], "检测到生产代码跨模块私有符号耦合：\n" + "\n".join(hits)


# ---------------------------------------------------------------------------
# 3. 零运行时循环依赖（全仓顶层 + 五大深模块子包内部含懒导入）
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
            elif isinstance(node, ast.Try):
                walk_stmts(node.body)
                for h in node.handlers:
                    walk_stmts(h.body)
                walk_stmts(node.orelse)
                walk_stmts(node.finalbody)
            elif include_lazy and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                walk_stmts(node.body)

    walk_stmts(stmts)
    return out


def find_runtime_import_cycles(files: dict[str, str], *, include_lazy: bool = False) -> list[list[str]]:
    """纯函数：扫描内部模块导入图中的环（自动忽略 `if TYPE_CHECKING:`）。"""
    rel_to_mod: dict[str, str] = {}
    for rel in files:
        if rel.endswith("/__init__.py"):
            rel_to_mod[rel] = rel[: -len("/__init__.py")].replace("/", ".")
        elif rel.endswith(".py"):
            rel_to_mod[rel] = rel[:-3].replace("/", ".")
    known = set(rel_to_mod.values())
    graph: dict[str, set[str]] = {m: set() for m in known}

    for rel, text in files.items():
        mod = rel_to_mod[rel]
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
    return _tarjan_cycles(graph)


def find_package_internal_cycles(pkg_mod: str, files: dict[str, str]) -> list[list[str]]:
    """纯函数：校验指定深模块子包内部（含函数内延迟导入）严格无环。"""
    prefix = pkg_mod.replace(".", "/") + "/"
    sub_files = {
        rel: text
        for rel, text in files.items()
        if rel.startswith(prefix) and not rel.endswith(("/__init__.py", "/__main__.py"))
    }
    return find_runtime_import_cycles(sub_files, include_lazy=True)


def test_cycle_guard_self_test() -> None:
    """正反例自测：无环与 TYPE_CHECKING 放行，真循环（含子包内懒循环）拦截。"""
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

    cyclic_pkg_init = {
        "pipeline/p/__init__.py": "CONST = 1\nfrom . import a\n",
        "pipeline/p/a.py": "from . import CONST\n",
    }
    assert find_runtime_import_cycles(cyclic_pkg_init) == [["pipeline.p", "pipeline.p.a"]]

    lazy_pkg_cycle = {
        "pipeline/foo/x.py": "def f():\n    from . import y\n",
        "pipeline/foo/y.py": "from . import x\n",
    }
    assert find_package_internal_cycles("pipeline.foo", lazy_pkg_cycle) == [["pipeline.foo.x", "pipeline.foo.y"]]


def test_zero_top_level_runtime_cycles_and_strict_subpackage_dags() -> None:
    files = _collect_prod_python_files()
    top_cycles = find_runtime_import_cycles(files, include_lazy=False)
    assert top_cycles == [], f"检测到顶层运行时循环依赖：{top_cycles}"

    for pkg in STRICT_DAG_PACKAGES:
        pkg_cycles = find_package_internal_cycles(pkg, files)
        assert pkg_cycles == [], f"深模块子包 {pkg} 内部存在循环依赖（含延迟导入）：{pkg_cycles}"


# ---------------------------------------------------------------------------
# 4. 架构导航文档（docs/dev/ARCHITECTURE.md）与真实代码库一致性
# ---------------------------------------------------------------------------

_DOC_PATH_RE = re.compile(r"`((?:pipeline|tools|desktop/src|tests|docs)/[^`\s]+)`")


def check_architecture_doc(doc_text: str, repo_root: Path) -> list[str]:
    """纯函数：校验架构文档中引用的仓内路径全部真实存在，且覆盖全部顶层 pipeline/ 模块与子包。"""
    errors: list[str] = []
    for raw in sorted(set(_DOC_PATH_RE.findall(doc_text))):
        if any(ch in raw for ch in ("*", "<", ">", "{", "}", "…")):
            continue
        clean = raw.rstrip("/")
        if not (repo_root / clean).exists():
            errors.append(f"架构文档引用了不存在的路径: `{raw}`")

    pipeline_dir = repo_root / "pipeline"
    if pipeline_dir.is_dir():
        for p in sorted(pipeline_dir.iterdir()):
            if p.name.startswith("_") or p.name == "__pycache__":
                continue
            if p.is_file() and p.suffix == ".py":
                token = f"pipeline/{p.name}"
            elif p.is_dir() and (p / "__init__.py").is_file():
                token = f"pipeline/{p.name}/"
            else:
                continue
            if f"`{token}`" not in doc_text:
                errors.append(f"顶层模块未在 docs/dev/ARCHITECTURE.md 登记: `{token}`")
    return errors


def test_architecture_doc_guard_self_test(tmp_path: Path) -> None:
    """正反例自测：文档路径存在性与顶层模块覆盖校验。"""
    (tmp_path / "pipeline").mkdir()
    (tmp_path / "pipeline" / "alpha.py").write_text("", encoding="utf-8")
    assert check_architecture_doc("使用 `pipeline/alpha.py`。", tmp_path) == []
    assert any("不存在的路径" in e for e in check_architecture_doc("使用 `pipeline/alpha.py` 与 `pipeline/ghost.py`。", tmp_path))
    assert any("未在 docs/dev/ARCHITECTURE.md 登记" in e for e in check_architecture_doc("空白文档", tmp_path))


def test_architecture_doc_matches_real_repo() -> None:
    doc_path = ROOT / "docs" / "dev" / "ARCHITECTURE.md"
    assert doc_path.is_file(), "缺少 docs/dev/ARCHITECTURE.md"
    errors = check_architecture_doc(doc_path.read_text(encoding="utf-8"), ROOT)
    assert errors == [], "docs/dev/ARCHITECTURE.md 与真实代码树不一致：\n" + "\n".join(errors)


# ---------------------------------------------------------------------------
# 5. Python ↔ Desktop 出站帧协议类型一致性
# ---------------------------------------------------------------------------

_INBOUND_FRAME_TYPES = frozenset({"user_message", "answer", "interrupt", "command", "shutdown"})


def extract_python_outbound_frames(src: str) -> set[str]:
    """从 protocol.py AST 中提取全部出站帧 `{"t": "<kind>"}` 字面量集合。"""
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
                and v.value not in _INBOUND_FRAME_TYPES
            ):
                found.add(v.value)
    return found


def extract_ts_outbound_frames(src: str) -> set[str]:
    """从 desktop/src/shared/convFrames.ts 中提取 `export const OUT_TYPES = [...]` 闭集。"""
    m = re.search(r"export\s+const\s+OUT_TYPES\s*=\s*\[(.*?)\]\s*as\s+const", src, re.DOTALL)
    assert m is not None, "未在 convFrames.ts 中找到 OUT_TYPES 闭集声明"
    return set(re.findall(r'"([a-z_]+)"', m.group(1)))


def test_protocol_frame_parity_self_test() -> None:
    py_ok = 'def emit(): return {"t": "ready"}, {"t": "bye"}, {"t": "shutdown"}\n'
    ts_ok = 'export const OUT_TYPES = ["ready", "bye"] as const;\n'
    assert extract_python_outbound_frames(py_ok) == extract_ts_outbound_frames(ts_ok)
    ts_drift = 'export const OUT_TYPES = ["ready"] as const;\n'
    assert extract_python_outbound_frames(py_ok) != extract_ts_outbound_frames(ts_drift)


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
