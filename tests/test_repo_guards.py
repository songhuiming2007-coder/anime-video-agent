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
import sys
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

# `pyproject.toml` 包名到 Python 顶层 import 名的显式映射（默认规则为 `-` -> `_`）
DIST_TO_IMPORT = {
    "pillow": "PIL",
    "scikit-learn": "sklearn",
    "yt-dlp": "yt_dlp",
    "huggingface-hub": "huggingface_hub",
    "sentence-transformers": "sentence_transformers",
}

# `pipeline/` 内允许延迟导入的可选 extra / 云端 GPU 运行时依赖（不进核心 dependencies）
OPTIONAL_OR_CLOUD_IMPORTS = frozenset({
    # apple extra
    "mlx",
    "mlx_audio",
    "mlx_whisper",
    "mlx_lm",
    # crawl / browser extras
    "crawl4ai",
    "camoufox",
    "playwright",
    # cloud GPU（tools/colab_worker.py COLAB_CLOUD_PACKAGES）与 sentence-transformers 运行时
    "torch",
    "transformers",
    "qwen_tts",
    "funasr",
    "flash_attn",
})

# `pipeline/ffmpeg_env.py` 保留 `-filter_script:v` 作为 FFmpeg <=7.0 的运行时探测回落常量
FFMPEG_FLAG_EXEMPT = frozenset({"pipeline/ffmpeg_env.py"})

_DEPRECATED_FFMPEG_FLAG_RE = re.compile(
    r"(?:^|\s)(-(?:vsync|filter_script(?::\w+)?|filter_complex_script))(?=$|\s)"
)

DEPRECATED_PIL_RESAMPLE_ATTRS = frozenset({
    "LANCZOS",
    "BILINEAR",
    "BICUBIC",
    "NEAREST",
    "BOX",
    "HAMMING",
    "ANTIALIAS",
})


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
        "docs/dev/DEPENDENCY-SOP.md",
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


# ---------------------------------------------------------------------------
# 6. 依赖向前适配守卫（隐式导入、FFmpeg 9 参数、Pillow 13、跨 extra、Colab 单源、ONNX N4）
# ---------------------------------------------------------------------------


def _declared_core_import_names(pyproject: dict) -> frozenset[str]:
    names: set[str] = set()
    for dep in pyproject["project"]["dependencies"]:
        pkg = re.split(r"[\[\s<>=!~;]", dep, maxsplit=1)[0].lower()
        names.add(DIST_TO_IMPORT.get(pkg, pkg.replace("-", "_")))
    return frozenset(names)


def find_undeclared_third_party_imports(
    source: str,
    rel_path: str,
    declared: frozenset[str],
    optional_allowlist: frozenset[str] = OPTIONAL_OR_CLOUD_IMPORTS,
) -> list[str]:
    """检查源码中直接导入的第三方包是否已显式声明在 pyproject.toml 或可选白名单中。"""
    tree = ast.parse(source, filename=rel_path)
    stdlib = sys.stdlib_module_names
    local_roots = frozenset({"pipeline", "tools", "__future__"})
    hits: list[str] = []
    for node in ast.walk(tree):
        mods: list[str] = []
        if isinstance(node, ast.Import):
            mods = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            mods = [node.module.split(".")[0]]
        for mod in mods:
            if mod in stdlib or mod in local_roots or mod in declared or mod in optional_allowlist:
                continue
            hits.append(f"{rel_path}:{node.lineno}: 未声明的直接第三方导入 {mod}")
    return hits


def find_deprecated_ffmpeg_flags(source: str, rel_path: str) -> list[str]:
    """检查非 docstring 字符串字面量中是否硬编码已废弃/FFmpeg 9 移除的 CLI 参数。"""
    tree = ast.parse(source, filename=rel_path)
    doc_ids = _docstring_node_ids(tree)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            m = _DEPRECATED_FFMPEG_FLAG_RE.search(node.value)
            if m:
                hits.append(f"{rel_path}:{node.lineno}: 禁用已废弃 FFmpeg 参数 {m.group(1)} ({node.value!r})")
    return hits


def find_deprecated_pillow_apis(source: str, rel_path: str) -> list[str]:
    """检查 Pillow 13 弃用/移除的 API：`Image.LANCZOS` 等顶层重采样常量与 `Image.fromarray(..., mode=...)`。"""
    tree = ast.parse(source, filename=rel_path)
    hits: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "Image"
            and node.attr in DEPRECATED_PIL_RESAMPLE_ATTRS
        ):
            hits.append(f"{rel_path}:{node.lineno}: 使用了已弃用的 Image.{node.attr}（请改用 Image.Resampling.{node.attr}）")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "fromarray"
            and any(kw.arg == "mode" for kw in node.keywords)
        ):
            hits.append(f"{rel_path}:{node.lineno}: 使用了 Pillow 13 移除的 Image.fromarray(..., mode=...)")
    return hits


def find_crawl_browser_contract_violations(
    crawl_specs: list[str],
    browser_specs: list[str],
) -> list[str]:
    """检查 `crawl` 与 `browser` 跨 extra 约束：当 `browser` 锁 `playwright<1.63` 时，`crawl4ai` 须设 `<0.9.6`。"""
    has_pw_cap = any(re.match(r"^playwright\b", s) and "<1.63" in s for s in browser_specs)
    if not has_pw_cap:
        return []
    hits: list[str] = []
    for spec in crawl_specs:
        if re.match(r"^crawl4ai\b", spec) and "<0.9.6" not in spec:
            hits.append(
                f"crawl4ai 缺少 <0.9.6 上界（0.9.6 起拉高 playwright>=1.64.1，与 browser 的 playwright<1.63 冲突）: {spec}"
            )
    return hits


def find_duplicate_colab_install_specs(source: str, rel_path: str) -> list[str]:
    """检查 Colab 启动入口是否委托单一真源 `ensure_colab_venv` 且不再硬编码第二份装包清单。"""
    tree = ast.parse(source, filename=rel_path)
    doc_ids = _docstring_node_ids(tree)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            val = node.value
            if "qwen-tts" in val or "torch_complex" in val:
                hits.append(f"{rel_path}:{node.lineno}: 禁止在 colab_worker.py 之外重复硬编码云端装包 {val!r}")
    if "ensure_colab_venv(" not in source:
        hits.append(f"{rel_path}: 未委托 tools.colab_worker.ensure_colab_venv(...)")
    return hits


def find_coreml_provider_literals(source: str, rel_path: str) -> list[str]:
    """检查 N4：非 docstring 字面量不得引入 `CoreMLExecutionProvider`。"""
    tree = ast.parse(source, filename=rel_path)
    doc_ids = _docstring_node_ids(tree)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            if "CoreMLExecutionProvider" in node.value:
                hits.append(f"{rel_path}:{node.lineno}: N4 禁止引入 CoreMLExecutionProvider ({node.value!r})")
    return hits


def test_undeclared_third_party_import_checker_self_test() -> None:
    declared = frozenset({"numpy", "PIL"})
    ok = "import json\nimport numpy\nfrom PIL import Image\nimport mlx\nfrom . import paths\n"
    bad = "import requests\nfrom bs4 import BeautifulSoup\n"
    assert find_undeclared_third_party_imports(ok, "ok.py", declared) == []
    assert len(find_undeclared_third_party_imports(bad, "bad.py", declared)) == 2


def test_pipeline_direct_third_party_imports_declared_in_pyproject() -> None:
    """`pipeline/` 直接导入的第三方库必须显式声明在 `pyproject.toml`（或列入明确的可选/云端白名单）。"""
    pp = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    declared = _declared_core_import_names(pp)
    violations: list[str] = []
    for py in sorted((REPO / "pipeline").rglob("*.py")):
        rel = py.relative_to(REPO).as_posix()
        violations.extend(find_undeclared_third_party_imports(py.read_text(encoding="utf-8"), rel, declared))
    assert not violations, "pipeline/ 存在未在 pyproject.toml 显式声明的直接第三方导入：\n" + "\n".join(violations)


def test_deprecated_ffmpeg_flags_checker_self_test() -> None:
    ok = '"""旧参数 -filter_script:v 说明"""\ncmd = ["ffmpeg", "-/filter:v", "a.txt", "-fps_mode", "vfr"]\n'
    bad = 'a = ["ffmpeg", "-vsync", "0"]\nb = ["ffmpeg", "-filter_script:v", "a.txt"]\nc = "ffmpeg -filter_complex_script x.txt"\n'
    assert find_deprecated_ffmpeg_flags(ok, "ok.py") == []
    assert len(find_deprecated_ffmpeg_flags(bad, "bad.py")) == 3


def test_no_deprecated_ffmpeg_flags_in_codebase() -> None:
    """FFmpeg 9 向前兼容守卫：源码不得硬编码 `-vsync` / `-filter_script` / `-filter_complex_script`（除 ffmpeg_env 运行时探测回落外）。"""
    violations: list[str] = []
    for base in ("pipeline", "tools", "scripts"):
        for py in sorted((REPO / base).rglob("*.py")):
            rel = py.relative_to(REPO).as_posix()
            if rel in FFMPEG_FLAG_EXEMPT:
                continue
            violations.extend(find_deprecated_ffmpeg_flags(py.read_text(encoding="utf-8"), rel))
    assert not violations, "发现已废弃或 FFmpeg 9 移除的参数：\n" + "\n".join(violations)


def test_deprecated_pillow_apis_checker_self_test() -> None:
    ok = "from PIL import Image\nim.resize((10, 10), Image.Resampling.LANCZOS)\nImage.fromarray(arr)\n"
    bad = 'im.resize((10, 10), Image.LANCZOS)\nim.resize((10, 10), Image.ANTIALIAS)\nImage.fromarray(arr, mode="RGB")\n'
    assert find_deprecated_pillow_apis(ok, "ok.py") == []
    assert len(find_deprecated_pillow_apis(bad, "bad.py")) == 3


def test_no_deprecated_pillow_apis_in_codebase() -> None:
    """Pillow 13 向前兼容守卫：禁止 `Image.LANCZOS` 等顶层重采样别名与 `Image.fromarray(..., mode=...)`。"""
    violations: list[str] = []
    for base in ("pipeline", "tools", "scripts"):
        for py in sorted((REPO / base).rglob("*.py")):
            rel = py.relative_to(REPO).as_posix()
            violations.extend(find_deprecated_pillow_apis(py.read_text(encoding="utf-8"), rel))
    assert not violations, "发现 Pillow 13 弃用/移除的 API：\n" + "\n".join(violations)


def test_crawl_browser_contract_checker_self_test() -> None:
    assert find_crawl_browser_contract_violations(["crawl4ai>=0.9.4,<0.9.6"], ["playwright>=1.62.0,<1.63"]) == []
    assert len(find_crawl_browser_contract_violations(["crawl4ai>=0.9.4"], ["playwright>=1.62.0,<1.63"])) == 1


def test_pyproject_crawl_browser_and_desktop_engines_contract() -> None:
    """跨 extra 兼容与桌面 Node 下界契约：`crawl4ai<0.9.6` 防冲突，desktop `engines.node` 对齐 Electron 44/Vitest 5。"""
    pp = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    extras = pp["project"].get("optional-dependencies", {})
    violations = find_crawl_browser_contract_violations(
        list(extras.get("crawl", [])),
        list(extras.get("browser", [])),
    )
    assert not violations, "\n".join(violations)

    pkg = json.loads((REPO / "desktop/package.json").read_text(encoding="utf-8"))
    assert pkg.get("engines", {}).get("node") == ">=22.12.0", f"desktop/package.json engines.node 异常: {pkg.get('engines')}"


def test_colab_single_source_checker_self_test() -> None:
    ok = "colab_worker.ensure_colab_venv(REPO_DIR, VENV_DIR)\n"
    bad_dup = 'colab_worker.ensure_colab_venv(REPO_DIR, VENV_DIR)\ncmd = ["uv", "pip", "install", "qwen-tts"]\n'
    bad_missing = "x = 1\n"
    assert find_duplicate_colab_install_specs(ok, "ok.py") == []
    assert len(find_duplicate_colab_install_specs(bad_dup, "bad1.py")) == 1
    assert len(find_duplicate_colab_install_specs(bad_missing, "bad2.py")) == 1


def test_colab_install_single_source_enforced() -> None:
    """Colab 云端装包单一真源守卫：`cloud_colab_cli.py` 与 `ava_colab_bootstrap.ipynb` 须统一委托 `colab_worker.ensure_colab_venv`。"""
    cli_src = (REPO / "pipeline/cloud_colab_cli.py").read_text(encoding="utf-8")
    violations = find_duplicate_colab_install_specs(cli_src, "pipeline/cloud_colab_cli.py")

    nb = json.loads((REPO / "tools/ava_colab_bootstrap.ipynb").read_text(encoding="utf-8"))
    nb_src = "\n".join("".join(c.get("source", [])) for c in nb.get("cells", []) if c.get("cell_type") == "code")
    violations.extend(find_duplicate_colab_install_specs(nb_src, "tools/ava_colab_bootstrap.ipynb"))
    assert not violations, "Colab 启动脚本违反单一真源契约：\n" + "\n".join(violations)


def test_coreml_provider_checker_self_test() -> None:
    ok = '"""N4 说明：不用 CoreMLExecutionProvider"""\np = ["CPUExecutionProvider"]\n'
    bad = 'p = ["CoreMLExecutionProvider", "CPUExecutionProvider"]\n'
    assert find_coreml_provider_literals(ok, "ok.py") == []
    assert len(find_coreml_provider_literals(bad, "bad.py")) == 1


def test_no_coreml_execution_provider_in_codebase() -> None:
    """N4 守卫：ONNX 推理固定走 CPUExecutionProvider，源码不得引入 CoreMLExecutionProvider。"""
    violations: list[str] = []
    for base in ("pipeline", "tools"):
        for py in sorted((REPO / base).rglob("*.py")):
            rel = py.relative_to(REPO).as_posix()
            violations.extend(find_coreml_provider_literals(py.read_text(encoding="utf-8"), rel))
    assert not violations, "N4 违例（禁止引入 CoreMLExecutionProvider）：\n" + "\n".join(violations)
