"""仓库级可机械执行工程守卫（把原 AGENTS.md / STANDARD.md 中的自然语言纪律转为自动化测试）。

覆盖规则（全部在三平台 CI 随 `pytest` 自动执行）：
1. 依赖契约：`pyproject.toml` 必须锁住 `numpy<2.5` 上界（AGENTS §七 / STANDARD S7）与 Python 版本带，
   且 `[project.scripts]` 全部入口可解析为可调用对象（STANDARD E9）；
2. HF 缓存钉盘（AGENTS §五 / STANDARD E5）：`pipeline/` 与本地 `tools/` 下凡导入 HF/ML 库的模块，
   `paths` 必须在第一个 HF/ML 导入之前导入（防止模型静默写入系统盘 `~/.cache/huggingface`）；
3. 禁止硬编码外置盘卷路径（AGENTS §五 / STANDARD E4）：`pipeline/` 与 `tools/` 运行时字面量不含真实 `/Volumes/` 路径；
4. 禁止引入 NLE / 数据库 / Web 服务端框架（AGENTS §一 / STANDARD §一）；
5. 仓库根洁净度（AGENTS §五「临时脚本不落仓库根」）：仓库根已追踪文件不含临时脚本；
6. 存储隔离与凭据不入库（AGENTS §五）：git 不追踪 `*.local.*`（`*.example` 除外）、`.env*`、`data/`、`.DS_Store`；
7. 绝不自动创建 `data/` 根（AGENTS §五）：`pipeline/` 内 Python 源码不直接对 `DATA` 调用 `.mkdir(`；
8. 配置与文档导航一致性：`config/agent/assembly.json` 路由与常驻文件、`pipeline/status.py` 的 `docs_ref` 全部落盘存在，
   ADR 编号连续，活动 Markdown 文档相对链接全部有效且不含已废除的 `9:14` 竖版封面比例。

每个静态检查器均自带正反例自测（防假绿）。
"""

from __future__ import annotations

import ast
import importlib
import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

HF_ML_PACKAGES = frozenset({
    "huggingface_hub",
    "transformers",
    "sentence_transformers",
    "mlx_audio",
    "mlx_whisper",
    "mlx_lm",
    "diffusers",
    "insightface",
    "transnetv2_pytorch",
})

# 远端 Colab 无头工作脚本运行在云端临时盘，不走本机 pipeline.paths
HF_ORDER_EXEMPT = frozenset({"tools/colab_worker.py"})

FORBIDDEN_FRAMEWORKS = frozenset({
    "moviepy",
    "remotion",
    "sqlalchemy",
    "sqlite3",
    "flask",
    "fastapi",
    "django",
    "celery",
    "prefect",
    "airflow",
    "starlette",
    "aiohttp",
})

SCRIPT_EXTENSIONS = frozenset({".py", ".sh", ".js", ".mjs", ".cjs", ".ts"})


# ---------------------------------------------------------------------------
# 纯函数检查器（便于合成片段正反例自测）
# ---------------------------------------------------------------------------


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                ids.add(id(node.body[0].value))
    return ids


def find_hf_import_order_violations(source: str, rel_path: str) -> list[str]:
    """检查单个 Python 源码：若存在 HF/ML 库 import，必须先 import `paths`。"""
    tree = ast.parse(source, filename=rel_path)
    first_paths_line: int | None = None
    first_hf: tuple[int, str] | None = None

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if alias.name == "pipeline.paths":
                    if first_paths_line is None or node.lineno < first_paths_line:
                        first_paths_line = node.lineno
                if top in HF_ML_PACKAGES:
                    if first_hf is None or node.lineno < first_hf[0]:
                        first_hf = (node.lineno, alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            top = mod.split(".")[0] if mod else ""
            names = {alias.name for alias in node.names}
            is_paths_import = (
                (node.level >= 1 and mod == "" and "paths" in names)
                or (mod == "pipeline" and "paths" in names)
                or (mod == "pipeline.paths")
            )
            if is_paths_import:
                if first_paths_line is None or node.lineno < first_paths_line:
                    first_paths_line = node.lineno
            if top in HF_ML_PACKAGES:
                if first_hf is None or node.lineno < first_hf[0]:
                    first_hf = (node.lineno, mod)

    if first_hf is None:
        return []
    if first_paths_line is None or first_paths_line > first_hf[0]:
        return [
            f"{rel_path}:{first_hf[0]} 导入 {first_hf[1]} 前未导入 paths"
            f"（首次 paths 导入行：{first_paths_line}）"
        ]
    return []


def find_hardcoded_volume_literals(source: str, rel_path: str) -> list[str]:
    """检查非 docstring 字符串字面量中是否存在真实 `/Volumes/` 硬编码路径。

    带 `...`、`…` 或 `<` 的占位提示串（如错误指引例句）放行。
    """
    tree = ast.parse(source, filename=rel_path)
    doc_ids = _docstring_node_ids(tree)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            val = node.value
            if "/Volumes/" in val and not any(ph in val for ph in ("...", "…", "<")):
                hits.append(f"{rel_path}:{node.lineno}: {val!r}")
    return hits


def find_forbidden_framework_imports(source: str, rel_path: str) -> list[str]:
    tree = ast.parse(source, filename=rel_path)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in FORBIDDEN_FRAMEWORKS:
                    hits.append(f"{rel_path}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            if top in FORBIDDEN_FRAMEWORKS:
                hits.append(f"{rel_path}:{node.lineno}: from {node.module}")
    return hits


def find_data_root_mkdir_calls(source: str, rel_path: str) -> list[str]:
    """检查是否直接对 `DATA` / `paths.DATA` 调用 `.mkdir(`（严禁自动创建 `data/` 根）。"""
    tree = ast.parse(source, filename=rel_path)
    hits: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "mkdir":
            recv = func.value
            is_data = (
                (isinstance(recv, ast.Name) and recv.id == "DATA")
                or (isinstance(recv, ast.Attribute) and recv.attr == "DATA")
            )
            if is_data:
                hits.append(f"{rel_path}:{node.lineno}: DATA.mkdir(...)")
    return hits


def extract_relative_markdown_links(text: str) -> list[tuple[int, str]]:
    """提取 Markdown 正文中的相对路径链接（忽略围栏代码块、行内代码、外链与页内锚点）。"""
    out: list[tuple[int, str]] = []
    in_fence = False
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        cleaned = re.sub(r"`[^`]*`", "", line)
        for m in re.finditer(r"!?\[[^\]]*\]\(([^)]+)\)", cleaned):
            raw = m.group(1).strip()
            target = raw.split()[0] if raw else ""
            target = target.split("#", 1)[0]
            if not target or target.startswith(("http://", "https://", "mailto:", "file:", "data:")):
                continue
            out.append((lineno, target))
    return out


def find_broken_relative_links(doc_path: Path, repo_root: Path) -> list[str]:
    rel = doc_path.relative_to(repo_root).as_posix()
    text = doc_path.read_text(encoding="utf-8")
    broken: list[str] = []
    for lineno, target in extract_relative_markdown_links(text):
        resolved = (doc_path.parent / target).resolve()
        if not resolved.exists():
            broken.append(f"{rel}:{lineno} -> {target}")
    return broken


def _git_ls_files() -> list[str]:
    out = subprocess.check_output(
        ["git", "-c", "core.quotepath=false", "ls-files"],
        cwd=REPO,
        text=True,
        encoding="utf-8",
    )
    return out.splitlines()


# ---------------------------------------------------------------------------
# 1. 依赖与入口契约
# ---------------------------------------------------------------------------


def test_pyproject_numpy_upper_bound_and_python_range() -> None:
    """AGENTS §七 / STANDARD S7：`numpy<2.5` 上界不可删（只咬新环境），Python 版本带钉在 >=3.12,<3.15。"""
    pp = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    proj = pp["project"]
    assert proj["requires-python"] == ">=3.12,<3.15"

    deps = list(proj["dependencies"])
    numpy_specs = [d for d in deps if re.match(r"^numpy\b", d)]
    assert len(numpy_specs) == 1, f"pyproject.toml 必须声明唯一 numpy 依赖: {numpy_specs}"
    assert "<2.5" in numpy_specs[0], f"numpy 必须保留 <2.5 上界防 numba 回退失败: {numpy_specs[0]}"

    all_deps = list(deps)
    for extra in proj.get("optional-dependencies", {}).values():
        all_deps.extend(extra)
    for dep in all_deps:
        pkg = re.split(r"[\[\s<>=!~;]", dep, maxsplit=1)[0].lower()
        assert pkg not in FORBIDDEN_FRAMEWORKS, f"pyproject.toml 不得引入禁用框架: {dep}"


def test_pyproject_script_entrypoints_resolve() -> None:
    """STANDARD E9：`pyproject.toml` 声明的全部命令行脚本必须指向可导入的可调用入口。"""
    pp = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = pp["project"]["scripts"]
    assert scripts, "pyproject.toml 缺少 [project.scripts]"
    for name, target in scripts.items():
        assert ":" in target, f"脚本 {name} 目标格式非法: {target}"
        mod_name, fn_name = target.split(":", 1)
        mod = importlib.import_module(mod_name)
        assert callable(getattr(mod, fn_name, None)), f"脚本 {name} -> {target} 不可调用"


# ---------------------------------------------------------------------------
# 2. HF 缓存钉盘导入顺序（E5）
# ---------------------------------------------------------------------------


def test_hf_import_order_checker_self_test() -> None:
    ok_src = "from . import paths\nfrom huggingface_hub import hf_hub_download\n"
    bad_missing = "from sentence_transformers import SentenceTransformer\n"
    bad_order = "import mlx_whisper\nfrom . import paths\n"
    assert find_hf_import_order_violations(ok_src, "ok.py") == []
    assert len(find_hf_import_order_violations(bad_missing, "bad1.py")) == 1
    assert len(find_hf_import_order_violations(bad_order, "bad2.py")) == 1


def test_hf_modules_import_paths_before_ml_libs() -> None:
    """AGENTS §五 / STANDARD E5：凡导入 HF/ML 库的模块，`paths` 必须排在首次导入之前。"""
    violations: list[str] = []
    for base in ("pipeline", "tools"):
        for py in sorted((REPO / base).rglob("*.py")):
            rel = py.relative_to(REPO).as_posix()
            if rel in HF_ORDER_EXEMPT:
                continue
            violations.extend(find_hf_import_order_violations(py.read_text(encoding="utf-8"), rel))
    assert not violations, "HF/ML 导入前未先导入 paths（模型可能静默落入系统盘）：\n" + "\n".join(violations)


def test_m3_visual_modules_defer_heavy_inference_imports() -> None:
    """M3 守卫：`faces.py` / `shots.py` / `vindex.py` 顶层不得静态导入重推理库（全部延迟到函数内）。"""
    heavy = frozenset({
        "onnxruntime", "huggingface_hub", "torch", "transformers",
        "sentence_transformers", "sklearn", "insightface", "transnetv2_pytorch",
    })
    violations: list[str] = []
    for rel in ("pipeline/faces.py", "pipeline/shots.py", "pipeline/vindex.py", "pipeline/vprobe.py"):
        tree = ast.parse((REPO / rel).read_text(encoding="utf-8"), filename=rel)
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in heavy:
                        violations.append(f"{rel}:{node.lineno}: top-level import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.split(".")[0] in heavy:
                    violations.append(f"{rel}:{node.lineno}: top-level from {node.module}")
    assert not violations, "推理库必须在函数内延迟导入：\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# 3. 路径相对化与禁用框架（E4 / §一）
# ---------------------------------------------------------------------------


def test_hardcoded_volume_checker_self_test() -> None:
    ok_doc = '"""说明：/Volumes/Samsung T7/x"""\nHINT = "示例 \'/Volumes/Samsung T7/...\'"\n'
    bad_lit = 'SRC = "/Volumes/Samsung T7/EGOIST/cover.jpg"\n'
    assert find_hardcoded_volume_literals(ok_doc, "ok.py") == []
    assert len(find_hardcoded_volume_literals(bad_lit, "bad.py")) == 1


def test_no_hardcoded_volumes_paths_in_pipeline_or_tools() -> None:
    """AGENTS §五 / STANDARD E4：`pipeline/`、`tools/` 与 `scripts/` 禁止硬编码 `/Volumes/...` 路径。"""
    violations: list[str] = []
    for base in ("pipeline", "tools", "scripts"):
        for py in sorted((REPO / base).rglob("*.py")):
            rel = py.relative_to(REPO).as_posix()
            violations.extend(find_hardcoded_volume_literals(py.read_text(encoding="utf-8"), rel))
    assert not violations, "禁止在源码中硬编码外置盘路径：\n" + "\n".join(violations)


def test_forbidden_framework_checker_self_test() -> None:
    assert find_forbidden_framework_imports("import json\nfrom pathlib import Path\n", "ok.py") == []
    assert len(find_forbidden_framework_imports("import sqlite3\n", "bad1.py")) == 1
    assert len(find_forbidden_framework_imports("from moviepy.editor import VideoFileClip\n", "bad2.py")) == 1


def test_no_forbidden_nle_db_or_web_frameworks_in_pipeline() -> None:
    """AGENTS §一 / STANDARD §一：`pipeline/` 禁止引入 NLE / 数据库 / 编排 / Web 服务框架。"""
    violations: list[str] = []
    for py in sorted((REPO / "pipeline").rglob("*.py")):
        rel = py.relative_to(REPO).as_posix()
        violations.extend(find_forbidden_framework_imports(py.read_text(encoding="utf-8"), rel))
    assert not violations, "pipeline/ 引入了明令禁止的框架：\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# 4. 仓库根洁净度、存储隔离与绝不自动建 data/
# ---------------------------------------------------------------------------


def test_no_stray_scripts_in_repo_root() -> None:
    """AGENTS §五「临时脚本不落仓库根」：仓库根已追踪文件不含临时脚本。"""
    tracked_root = [f for f in _git_ls_files() if "/" not in f]
    stray = [f for f in tracked_root if Path(f).suffix.lower() in SCRIPT_EXTENSIONS]
    assert not stray, f"仓库根不得追踪脚本文件（放 tools/ 或 scripts/）：{stray}"


def test_no_local_secret_or_data_files_tracked_in_git() -> None:
    """AGENTS §五「存储分离 / 凭据隔离」：git 绝不追踪本地配置、密钥、data/ 或 .DS_Store。"""
    tracked = _git_ls_files()
    bad: list[str] = []
    for f in tracked:
        name = Path(f).name
        if ".local." in name and not name.endswith(".example"):
            bad.append(f"本地私有文件: {f}")
        if name == ".env" or (name.startswith(".env.") and not name.endswith(".example")):
            bad.append(f"环境变量凭据: {f}")
        if f.startswith("data/"):
            bad.append(f"大件数据目录: {f}")
        if name == ".DS_Store":
            bad.append(f"系统垃圾文件: {f}")
    assert not bad, "发现不应进入 git 的文件：\n" + "\n".join(bad)


def test_data_root_mkdir_checker_self_test() -> None:
    assert find_data_root_mkdir_calls("(paths.DATA / 'x').mkdir()\n", "ok.py") == []
    assert len(find_data_root_mkdir_calls("paths.DATA.mkdir(parents=True)\n", "bad1.py")) == 1
    assert len(find_data_root_mkdir_calls("DATA.mkdir()\n", "bad2.py")) == 1


def test_no_data_dir_mkdir_in_pipeline() -> None:
    """AGENTS §五「脚本绝不自动创建 data/」：建骨架只能走 `./pipeline/preflight.sh --init`。"""
    violations: list[str] = []
    for py in sorted((REPO / "pipeline").rglob("*.py")):
        rel = py.relative_to(REPO).as_posix()
        violations.extend(find_data_root_mkdir_calls(py.read_text(encoding="utf-8"), rel))
    assert not violations, "Python 脚本禁止直接创建 data/ 根目录：\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# 5. 文档、路由、ADR 与相对链接一致性
# ---------------------------------------------------------------------------


def test_assembly_json_and_status_docs_refs_exist() -> None:
    """`config/agent/assembly.json` 全部引用文档与 `pipeline/status.py` 的 `docs_ref` 必须存在。"""
    asm = json.loads((REPO / "config/agent/assembly.json").read_text(encoding="utf-8"))
    scopes = [k for k in asm["resident_budget"] if k != "default"]
    missing: list[str] = []

    for key, template in asm["resident"].items():
        if "{scope}" in template:
            for sc in scopes:
                rel = template.format(scope=sc)
                if not (REPO / rel).is_file():
                    missing.append(f"resident.{key}({sc}): {rel}")
        elif not (REPO / template).is_file():
            missing.append(f"resident.{key}: {template}")

    for scope_name, route_map in asm["routes"].items():
        for step_key, paths_list in route_map.items():
            if step_key.startswith("_"):
                continue
            for rel in paths_list:
                if not (REPO / rel).is_file():
                    missing.append(f"routes.{scope_name}.{step_key}: {rel}")

    for idx, rule in enumerate(asm.get("conditional_routes", [])):
        if not isinstance(rule, dict):
            continue
        for rel in rule.get("docs", []):
            if not (REPO / rel).is_file():
                missing.append(f"conditional_routes[{idx}]: {rel}")

    status_src = (REPO / "pipeline/status.py").read_text(encoding="utf-8")
    for m in re.finditer(r'docs_ref\s*=\s*"([^"]+)"', status_src):
        rel = m.group(1)
        if not (REPO / rel).is_file():
            missing.append(f"pipeline/status.py docs_ref: {rel}")

    assert not missing, "运行时文档引用断链：\n" + "\n".join(missing)


def test_adr_numbering_is_continuous() -> None:
    """ADR 编号必须从 0001 起连续无缺口、无重复。"""
    adr_files = sorted((REPO / "docs/dev/adr").glob("*.md"))
    assert adr_files, "docs/dev/adr 下没有任何 ADR 文件"
    nums: list[int] = []
    for p in adr_files:
        m = re.match(r"^(\d{4})-", p.name)
        assert m, f"ADR 文件名不符合 NNNN-<slug>.md 规范: {p.name}"
        nums.append(int(m.group(1)))
    expected = list(range(1, len(adr_files) + 1))
    assert nums == expected, f"ADR 编号不连续或存在重复: got={nums}, expected={expected}"


def test_markdown_link_checker_self_test(tmp_path: Path) -> None:
    (tmp_path / "ok.md").write_text("# OK\n", encoding="utf-8")
    sample = tmp_path / "doc.md"
    sample.write_text(
        "[valid](ok.md#sec)\n"
        "`[ignored](missing-in-code.md)`\n"
        "```\n[ignored](missing-in-fence.md)\n```\n"
        "[ext](https://example.com/x)\n"
        "[broken](nope.md)\n",
        encoding="utf-8",
    )
    assert find_broken_relative_links(sample, tmp_path) == ["doc.md:7 -> nope.md"]


def test_active_docs_relative_markdown_links_valid() -> None:
    """所有活动文档、索引、runbook、ADR、scope 与 skill 的相对 Markdown 链接必须指向现存路径。"""
    candidates: list[Path] = []
    for rel in (
        "AGENTS.md",
        "README.md",
        "README_EN.md",
        "docs/INDEX.md",
        "docs/WORKFLOW.md",
        "docs/dev/STANDARD.md",
        "docs/dev/postmortems/workflow-history.md",
        "docs/dev/plans/README.md",
        "docs/dev/issues/README.md",
    ):
        p = REPO / rel
        if p.exists():
            candidates.append(p)
    for folder in ("docs/runbook", "docs/dev/adr", "config/agent/scopes"):
        candidates.extend(sorted((REPO / folder).glob("*.md")))
    candidates.extend(
        sorted(p for p in (REPO / "skills").rglob("*.md") if ".local." not in p.name)
    )

    broken: list[str] = []
    for doc in candidates:
        broken.extend(find_broken_relative_links(doc, REPO))
    assert not broken, "发现失效的相对 Markdown 链接：\n" + "\n".join(broken)


def test_active_docs_no_stale_cover_ratio_9_14() -> None:
    """2026-12-05 竖版封面已定为 3:4；现行入口与运行手册不得残留 9:14 活口径（08-cover-title 的原口径括号备注除外）。"""
    targets = [
        "README.md",
        "README_EN.md",
        "docs/WORKFLOW.md",
        "docs/runbook/09-publish.md",
        "config/agent/scopes/production.md",
        "config/agent/scopes/pipeline.md",
    ]
    hits: list[str] = []
    for rel in targets:
        p = REPO / rel
        if not p.exists():
            continue
        for lineno, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if "9:14" in line:
                hits.append(f"{rel}:{lineno}: {line.strip()}")
    assert not hits, "现行文档残留已废除的 9:14 竖版封面比例（现行为 3:4）：\n" + "\n".join(hits)
