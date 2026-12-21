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

# `pipeline/` 与 `tools/` 内允许延迟导入（函数体内）的可选 extra / 云端 GPU 运行时依赖（不进核心 dependencies）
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
    # cloud GPU（tools/colab_worker.py COLAB_CLOUD_PACKAGES / Colab 运行时）与 sentence-transformers 运行时
    "torch",
    "transformers",
    "qwen_tts",
    "funasr",
    "flash_attn",
    "google",
})

# 精确豁免仅限于 `pipeline/ffmpeg_env.py` 顶层常量 `FILTER_SCRIPT_LEGACY = "-filter_script:v"`，
# 不再整文件豁免（避免 ffmpeg_env.py 其他位置误写 `-vsync` 或多段 `-filter_script:v:0` 漏拦）。
FFMPEG_LEGACY_CONST_TARGET = ("pipeline/ffmpeg_env.py", "FILTER_SCRIPT_LEGACY")

_DEPRECATED_FFMPEG_FLAG_RE = re.compile(
    r"(?:^|\s)(-(?:vsync(?=$|\s)|filter_script(?::[^\s'\"]*)?|filter_complex_script(?::[^\s'\"]*)?))(?=$|\s)"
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
    """AGENTS §五 / STANDARD §七 & C5：git 绝不追踪本地配置、逐番配置、密钥、媒体/字幕二进制、data/ 或 .DS_Store。"""
    bad = find_forbidden_tracked_files(_git_ls_files())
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
        "docs/dev/STITCH-CONTEXT.md",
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
    """检查源码中第三方包导入：核心依赖须在 `pyproject.toml` 声明，可选/云端白名单依赖必须延迟到函数体内导入。"""
    tree = ast.parse(source, filename=rel_path)
    stdlib = sys.stdlib_module_names
    local_roots = frozenset({"pipeline", "tools", "__future__"})
    hits: list[str] = []

    def _visit(node: ast.AST, *, in_function: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.iter_child_nodes(node):
                _visit(child, in_function=True)
            return
        mods: list[str] = []
        if isinstance(node, ast.Import):
            mods = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            mods = [node.module.split(".")[0]]
        for mod in mods:
            if mod in stdlib or mod in local_roots or mod in declared:
                continue
            if mod in optional_allowlist:
                if not in_function:
                    hits.append(
                        f"{rel_path}:{node.lineno}: 可选/云端依赖 {mod} 禁止在模块顶层直接导入（须延迟到函数体内）"
                    )
                continue
            hits.append(f"{rel_path}:{node.lineno}: 未声明的直接第三方导入 {mod}")
        for child in ast.iter_child_nodes(node):
            _visit(child, in_function=in_function)

    _visit(tree, in_function=False)
    return hits


def find_deprecated_ffmpeg_flags(source: str, rel_path: str) -> list[str]:
    """检查非 docstring 字符串字面量与 f-string 中是否硬编码已废弃/FFmpeg 9 移除的 CLI 参数。"""
    tree = ast.parse(source, filename=rel_path)
    doc_ids = _docstring_node_ids(tree)
    exempt_const_ids: set[int] = set()
    if rel_path == FFMPEG_LEGACY_CONST_TARGET[0]:
        for stmt in tree.body:
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and stmt.targets[0].id == FFMPEG_LEGACY_CONST_TARGET[1]
                and isinstance(stmt.value, ast.Constant)
                and stmt.value.value == "-filter_script:v"
            ):
                exempt_const_ids.add(id(stmt.value))
            elif (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.target.id == FFMPEG_LEGACY_CONST_TARGET[1]
                and isinstance(stmt.value, ast.Constant)
                and stmt.value.value == "-filter_script:v"
            ):
                exempt_const_ids.add(id(stmt.value))

    joined_const_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for part in node.values:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    joined_const_ids.add(id(part))

    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr) and id(node) not in doc_ids:
            rendered = "".join(
                p.value if isinstance(p, ast.Constant) and isinstance(p.value, str) else "{expr}"
                for p in node.values
            )
            m = _DEPRECATED_FFMPEG_FLAG_RE.search(rendered)
            if m:
                hits.append(f"{rel_path}:{node.lineno}: 禁用已废弃 FFmpeg 参数 {m.group(1)} (f-string {rendered!r})")
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in doc_ids
            and id(node) not in exempt_const_ids
            and id(node) not in joined_const_ids
        ):
            m = _DEPRECATED_FFMPEG_FLAG_RE.search(node.value)
            if m:
                hits.append(f"{rel_path}:{node.lineno}: 禁用已废弃 FFmpeg 参数 {m.group(1)} ({node.value!r})")
    return hits


def find_deprecated_pillow_apis(source: str, rel_path: str) -> list[str]:
    """检查 Pillow 13 弃用/移除的 API：顶层重采样别名（含限定名/别名/直接导入）与 `fromarray` 的 `mode` 参数（含位置参数）。"""
    tree = ast.parse(source, filename=rel_path)
    pil_aliases: set[str] = {"PIL"}
    image_aliases: set[str] = {"Image"}
    fromarray_aliases: set[str] = set()
    hits: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "PIL":
                    pil_aliases.add(alias.asname or "PIL")
                elif alias.name == "PIL.Image":
                    if alias.asname:
                        image_aliases.add(alias.asname)
                    else:
                        pil_aliases.add("PIL")
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module == "PIL":
                for alias in node.names:
                    if alias.name == "Image":
                        image_aliases.add(alias.asname or "Image")
            elif node.module == "PIL.Image":
                for alias in node.names:
                    if alias.name in DEPRECATED_PIL_RESAMPLE_ATTRS:
                        hits.append(
                            f"{rel_path}:{node.lineno}: 禁止从 PIL.Image 直接导入已弃用重采样常量 {alias.name}"
                            f"（请改用 Image.Resampling.{alias.name}）"
                        )
                    elif alias.name == "fromarray":
                        fromarray_aliases.add(alias.asname or "fromarray")

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in DEPRECATED_PIL_RESAMPLE_ATTRS:
            is_image_attr = isinstance(node.value, ast.Name) and node.value.id in image_aliases
            is_pil_image_attr = (
                isinstance(node.value, ast.Attribute)
                and node.value.attr == "Image"
                and isinstance(node.value.value, ast.Name)
                and node.value.value.id in pil_aliases
            )
            if is_image_attr or is_pil_image_attr:
                hits.append(
                    f"{rel_path}:{node.lineno}: 使用了已弃用的 Image.{node.attr}（请改用 Image.Resampling.{node.attr}）"
                )
        elif isinstance(node, ast.Call):
            is_fromarray = (
                (isinstance(node.func, ast.Attribute) and node.func.attr == "fromarray")
                or (isinstance(node.func, ast.Name) and node.func.id in fromarray_aliases)
            )
            if is_fromarray and (any(kw.arg == "mode" for kw in node.keywords) or len(node.args) >= 2):
                hits.append(
                    f"{rel_path}:{node.lineno}: 使用了 Pillow 13 移除的 Image.fromarray(..., mode) 参数"
                )
    return hits


def find_crawl_browser_contract_violations(
    crawl_specs: list[str],
    browser_specs: list[str],
) -> list[str]:
    """用 PEP 440 语义检查 `crawl` 与 `browser` 跨 extra 约束：当 `browser` 不允许 `playwright>=1.64.1` 时，`crawl4ai` 不得允许 `>=0.9.6`。"""
    from packaging.requirements import Requirement
    from packaging.version import Version

    pw_blocks_164 = False
    for spec in browser_specs:
        req = Requirement(spec)
        if req.name.lower().replace("_", "-") == "playwright":
            if Version("1.64.1") not in req.specifier:
                pw_blocks_164 = True
                break
    if not pw_blocks_164:
        return []

    hits: list[str] = []
    probe_versions = ("0.9.6", "0.9.7", "0.9.60", "0.10.0", "1.0.0")
    for spec in crawl_specs:
        req = Requirement(spec)
        if req.name.lower().replace("_", "-") != "crawl4ai":
            continue
        has_upper_op = any(s.operator in ("<", "<=", "==", "~=", "===") for s in req.specifier)
        leaked = [v for v in probe_versions if Version(v) in req.specifier]
        if (not has_upper_op) or leaked:
            hits.append(
                f"crawl4ai 允许安装 >=0.9.6（命中版本 {leaked or ['unbounded']}；"
                f"0.9.6 起拉高 playwright>=1.64.1，与 browser 的 playwright 约束冲突）: {spec}"
            )
    return hits


def _colab_forbidden_pkg_tokens() -> frozenset[str]:
    from tools import colab_worker

    tokens: set[str] = set()
    for spec in colab_worker.COLAB_CLOUD_PACKAGES:
        pkg = re.split(r"[\[\s<>=!~;]", spec, maxsplit=1)[0].strip().lower()
        if pkg:
            tokens.add(pkg)
            tokens.add(pkg.replace("-", "_"))
            tokens.add(pkg.replace("_", "-"))
    return frozenset(tokens)


def _has_ast_ensure_colab_venv_call(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "ensure_colab_venv":
                return True
            if isinstance(node.func, ast.Attribute) and node.func.attr == "ensure_colab_venv":
                return True
    return False


def find_duplicate_colab_install_specs(
    source: str,
    rel_path: str,
    *,
    require_direct_call: bool = True,
) -> list[str]:
    """检查 Colab 启动入口是否经 AST 真实委托 `ensure_colab_venv` 且不再硬编码第二份装包清单。"""
    tree = ast.parse(source, filename=rel_path)
    doc_ids = _docstring_node_ids(tree)
    pkg_tokens = _colab_forbidden_pkg_tokens()
    # 针对仅属于 Colab 云端装包清单的专属包名（不含通用标准库或业务常见词），同时检测列表/命令中的 pip install
    distinct_pkgs = frozenset(
        tok
        for tok in pkg_tokens
        if tok.replace("_", "-") in {
            "qwen-tts", "funasr", "torch-complex", "sentence-transformers", "hf-transfer",
        }
    )
    hits: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            low = node.value.lower()
            for tok in sorted(distinct_pkgs):
                if re.search(rf"(?<![a-z0-9_-]){re.escape(tok)}(?![a-z0-9_-])", low):
                    hits.append(
                        f"{rel_path}:{node.lineno}: 禁止在 colab_worker.py 之外重复硬编码云端装包 {tok!r} ({node.value!r})"
                    )
                    break
            if re.search(r"\b(?:uv\s+)?pip\s+install\b", low) and not re.search(r"\bpip\s+install(?:\s+-q)?\s+uv\b", low):
                hits.append(f"{rel_path}:{node.lineno}: 禁止在 colab_worker.py 之外直接硬编码 pip install 命令 ({node.value!r})")
        elif isinstance(node, (ast.List, ast.Tuple)):
            str_items = [
                e.value.lower()
                for e in node.elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            ]
            if "pip" in str_items and "install" in str_items:
                # 允许仅安装 `uv` 工具本身，禁止安装其他云端依赖包
                non_flags = [
                    x for x in str_items
                    if x not in {"uv", "pip", "install", "-m", "-q", "--quiet", "--python"} and not x.startswith("-")
                ]
                if non_flags:
                    hits.append(
                        f"{rel_path}:{node.lineno}: 禁止在 colab_worker.py 之外用列表构造 pip install 命令 ({str_items!r})"
                    )

    if require_direct_call and not _has_ast_ensure_colab_venv_call(tree):
        hits.append(f"{rel_path}: 未经 AST 调用委托 tools.colab_worker.ensure_colab_venv(...)")
    return hits


def find_coreml_provider_literals(source: str, rel_path: str) -> list[str]:
    """检查 N4：非 docstring 不得引入 `CoreMLExecutionProvider`，且所有 `InferenceSession(...)` 必须显式绑定 `CPUExecutionProvider`。"""
    tree = ast.parse(source, filename=rel_path)
    doc_ids = _docstring_node_ids(tree)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            if "CoreMLExecutionProvider" in node.value:
                hits.append(f"{rel_path}:{node.lineno}: N4 禁止引入 CoreMLExecutionProvider ({node.value!r})")
        elif isinstance(node, ast.Call):
            is_ort_session = (
                (isinstance(node.func, ast.Name) and node.func.id == "InferenceSession")
                or (isinstance(node.func, ast.Attribute) and node.func.attr == "InferenceSession")
            )
            if not is_ort_session:
                continue
            prov_node = next((kw.value for kw in node.keywords if kw.arg == "providers"), None)
            if prov_node is None and len(node.args) >= 3:
                prov_node = node.args[2]
            if prov_node is None:
                hits.append(
                    f"{rel_path}:{node.lineno}: N4 InferenceSession(...) 省略 providers= 参数（默认会尝试非 CPU provider）"
                )
            elif not isinstance(prov_node, (ast.List, ast.Tuple)):
                hits.append(
                    f"{rel_path}:{node.lineno}: N4 InferenceSession providers 必须显式为字面量列表/元组"
                    f"（禁止动态表达式绕过 CPUExecutionProvider 约束）"
                )
            else:
                if not prov_node.elts:
                    hits.append(f"{rel_path}:{node.lineno}: N4 InferenceSession providers 列表不得为空")
                for elt in prov_node.elts:
                    if not (isinstance(elt, ast.Constant) and elt.value == "CPUExecutionProvider"):
                        got = repr(elt.value) if isinstance(elt, ast.Constant) else type(elt).__name__
                        hits.append(
                            f"{rel_path}:{node.lineno}: N4 InferenceSession providers 仅允许字面量 CPUExecutionProvider，实得 {got}"
                        )
    return hits


def test_undeclared_third_party_import_checker_self_test() -> None:
    declared = frozenset({"numpy", "PIL"})
    ok = "import json\nimport numpy\nfrom PIL import Image\nfrom . import paths\ndef f():\n    import mlx\n    import torch\n"
    bad_undeclared = "import requests\nfrom bs4 import BeautifulSoup\n"
    bad_top_optional = "import torch\nfrom playwright.sync_api import sync_playwright\nimport mlx\n"
    assert find_undeclared_third_party_imports(ok, "ok.py", declared) == []
    assert len(find_undeclared_third_party_imports(bad_undeclared, "bad1.py", declared)) == 2
    assert len(find_undeclared_third_party_imports(bad_top_optional, "bad2.py", declared)) == 3


def test_pipeline_direct_third_party_imports_declared_in_pyproject() -> None:
    """`pipeline/` 与 `tools/` 直接导入的第三方库必须显式声明在 `pyproject.toml`，可选/云端白名单依赖必须延迟到函数体内导入。"""
    pp = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    declared = _declared_core_import_names(pp)
    violations: list[str] = []
    for base in ("pipeline", "tools"):
        for py in sorted((REPO / base).rglob("*.py")):
            rel = py.relative_to(REPO).as_posix()
            violations.extend(find_undeclared_third_party_imports(py.read_text(encoding="utf-8"), rel, declared))
    assert not violations, "pipeline/ 或 tools/ 存在未声明或顶层导入可选/云端依赖的违例：\n" + "\n".join(violations)


def test_deprecated_ffmpeg_flags_checker_self_test() -> None:
    ok = '"""旧参数 -filter_script:v 说明"""\ncmd = ["ffmpeg", "-/filter:v", "a.txt", "-fps_mode", "vfr"]\n'
    ok_exempt = 'FILTER_SCRIPT_LEGACY = "-filter_script:v"\n'
    bad = (
        'a = ["ffmpeg", "-vsync", "0"]\n'
        'b = ["ffmpeg", "-filter_script:v", "a.txt"]\n'
        'c = "ffmpeg -filter_complex_script x.txt"\n'
        'd = ["ffmpeg", "-filter_script:v:0", "a.txt"]\n'
        'e = f"-filter_script:{s}"\n'
    )
    bad_in_ffmpeg_env = 'FILTER_SCRIPT_LEGACY = "-filter_script:v"\ncmd = ["ffmpeg", "-vsync", "0"]\n'
    bad_wrong_exempt = 'FILTER_SCRIPT_LEGACY = "-vsync"\n'
    assert find_deprecated_ffmpeg_flags(ok, "ok.py") == []
    assert find_deprecated_ffmpeg_flags(ok_exempt, "pipeline/ffmpeg_env.py") == []
    assert len(find_deprecated_ffmpeg_flags(bad, "bad.py")) == 5
    assert len(find_deprecated_ffmpeg_flags(bad_in_ffmpeg_env, "pipeline/ffmpeg_env.py")) == 1
    assert len(find_deprecated_ffmpeg_flags(bad_wrong_exempt, "pipeline/ffmpeg_env.py")) == 1


def test_no_deprecated_ffmpeg_flags_in_codebase() -> None:
    """FFmpeg 9 向前兼容守卫：源码不得硬编码 `-vsync` / `-filter_script` / `-filter_complex_script`（仅精确豁免 `ffmpeg_env.FILTER_SCRIPT_LEGACY`）。"""
    violations: list[str] = []
    for base in ("pipeline", "tools", "scripts"):
        for py in sorted((REPO / base).rglob("*.py")):
            rel = py.relative_to(REPO).as_posix()
            violations.extend(find_deprecated_ffmpeg_flags(py.read_text(encoding="utf-8"), rel))
    assert not violations, "发现已废弃或 FFmpeg 9 移除的参数：\n" + "\n".join(violations)


def test_deprecated_pillow_apis_checker_self_test() -> None:
    ok = "from PIL import Image\nim.resize((10, 10), Image.Resampling.LANCZOS)\nImage.fromarray(arr)\n"
    bad = (
        "import PIL.Image\n"
        "from PIL import Image as P\n"
        "from PIL.Image import LANCZOS, fromarray\n"
        "im.resize((10, 10), Image.LANCZOS)\n"
        "im.resize((10, 10), Image.ANTIALIAS)\n"
        "im.resize((10, 10), PIL.Image.LANCZOS)\n"
        "im.resize((10, 10), P.BILINEAR)\n"
        'Image.fromarray(arr, mode="RGB")\n'
        'Image.fromarray(arr, "RGB")\n'
        'fromarray(arr, "RGBA")\n'
    )
    assert find_deprecated_pillow_apis(ok, "ok.py") == []
    # 1 条 from PIL.Image import LANCZOS + 4 条重采样属性 + 3 条 fromarray mode（含位置参数与直接导入）= 8
    assert len(find_deprecated_pillow_apis(bad, "bad.py")) == 8


def test_no_deprecated_pillow_apis_in_codebase() -> None:
    """Pillow 13 向前兼容守卫：禁止顶层重采样别名与 `Image.fromarray(..., mode)`（含位置参数与别名导入）。"""
    violations: list[str] = []
    for base in ("pipeline", "tools", "scripts"):
        for py in sorted((REPO / base).rglob("*.py")):
            rel = py.relative_to(REPO).as_posix()
            violations.extend(find_deprecated_pillow_apis(py.read_text(encoding="utf-8"), rel))
    assert not violations, "发现 Pillow 13 弃用/移除的 API：\n" + "\n".join(violations)


def test_crawl_browser_contract_checker_self_test() -> None:
    # 合法：满足 <0.9.6，及更严格的 <0.9.5（不得误报）
    assert find_crawl_browser_contract_violations(["crawl4ai>=0.9.4,<0.9.6"], ["playwright>=1.62.0,<1.63"]) == []
    assert find_crawl_browser_contract_violations(["crawl4ai>=0.9.4,<0.9.5"], ["playwright>=1.62.0,<1.63"]) == []
    assert find_crawl_browser_contract_violations(["crawl4ai>=0.9.6"], ["playwright>=1.64.1"]) == []
    # 违规：无上界、<0.9.60 放行 0.9.6、playwright==1.62.0 精确锁定时 crawl4ai>=0.9.6
    assert len(find_crawl_browser_contract_violations(["crawl4ai>=0.9.4"], ["playwright>=1.62.0,<1.63"])) == 1
    assert len(find_crawl_browser_contract_violations(["crawl4ai>=0.9.4,<0.9.60"], ["playwright>=1.62.0,<1.63"])) == 1
    assert len(find_crawl_browser_contract_violations(["crawl4ai>=0.9.6"], ["playwright==1.62.0"])) == 1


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
    bad_comment_only = "# colab_worker.ensure_colab_venv(REPO_DIR, VENV_DIR)\nx = 1\n"
    bad_underscore = 'colab_worker.ensure_colab_venv(REPO_DIR, VENV_DIR)\npkg = "qwen_tts"\n'
    bad_list_funasr = 'colab_worker.ensure_colab_venv(REPO_DIR, VENV_DIR)\ncmd = ["uv", "pip", "install", "funasr"]\n'
    bad_missing = "x = 1\n"
    assert find_duplicate_colab_install_specs(ok, "ok.py") == []
    assert len(find_duplicate_colab_install_specs(bad_comment_only, "bad_comment.py")) == 1
    assert len(find_duplicate_colab_install_specs(bad_underscore, "bad_u.py")) == 1
    assert len(find_duplicate_colab_install_specs(bad_list_funasr, "bad_list.py")) >= 1
    assert len(find_duplicate_colab_install_specs(bad_missing, "bad_m.py")) == 1


def test_colab_install_single_source_enforced() -> None:
    """Colab 云端装包单一真源守卫：`cloud_colab_cli.py` 与 `ava_colab_bootstrap.ipynb` 须经 AST 真实委托 `colab_worker.ensure_colab_venv`。"""
    from pipeline import cloud_colab_cli

    cli_src = (REPO / "pipeline/cloud_colab_cli.py").read_text(encoding="utf-8")
    violations = find_duplicate_colab_install_specs(
        cli_src, "pipeline/cloud_colab_cli.py", require_direct_call=False
    )
    # 解析 build_colab_remote_bootstrap_script 实际生成的远端 Python heredoc，AST 核验真实调用 ensure_colab_venv
    script = cloud_colab_cli.build_colab_remote_bootstrap_script(
        repo_url="https://example.com/repo.git", repo_branch="main"
    )
    m = re.search(r"python3\s+-\s+<<'AVA_PY_BOOT'\n(.*?)\nAVA_PY_BOOT", script, re.S)
    assert m is not None, "cloud_colab_cli.build_colab_remote_bootstrap_script 缺少 AVA_PY_BOOT Python 段"
    violations.extend(
        find_duplicate_colab_install_specs(
            m.group(1), "pipeline/cloud_colab_cli.py::AVA_PY_BOOT", require_direct_call=True
        )
    )

    nb = json.loads((REPO / "tools/ava_colab_bootstrap.ipynb").read_text(encoding="utf-8"))
    nb_src = "\n".join("".join(c.get("source", [])) for c in nb.get("cells", []) if c.get("cell_type") == "code")
    violations.extend(find_duplicate_colab_install_specs(nb_src, "tools/ava_colab_bootstrap.ipynb"))
    assert not violations, "Colab 启动脚本违反单一真源契约：\n" + "\n".join(violations)


def test_coreml_provider_checker_self_test() -> None:
    ok = (
        '"""N4 说明：不用 CoreMLExecutionProvider"""\n'
        's = ort.InferenceSession("m.onnx", providers=["CPUExecutionProvider"])\n'
    )
    bad = (
        'p = ["CoreMLExecutionProvider", "CPUExecutionProvider"]\n'
        's1 = ort.InferenceSession("m.onnx")\n'
        's2 = ort.InferenceSession("m.onnx", providers=[])\n'
        's3 = InferenceSession("m.onnx", providers=["CUDAExecutionProvider"])\n'
        's4 = ort.InferenceSession("m.onnx", providers=ort.get_available_providers())\n'
        's5 = ort.InferenceSession("m.onnx", providers=[prov])\n'
    )
    assert find_coreml_provider_literals(ok, "ok.py") == []
    assert len(find_coreml_provider_literals(bad, "bad.py")) == 6


def test_no_coreml_execution_provider_in_codebase() -> None:
    """N4 守卫：ONNX 推理固定走 CPUExecutionProvider，源码不得引入 CoreMLExecutionProvider 或省略 providers=。"""
    violations: list[str] = []
    for base in ("pipeline", "tools", "scripts"):
        for py in sorted((REPO / base).rglob("*.py")):
            rel = py.relative_to(REPO).as_posix()
            violations.extend(find_coreml_provider_literals(py.read_text(encoding="utf-8"), rel))
    assert not violations, "N4 违例（禁止引入 CoreMLExecutionProvider 或省略 providers=）：\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# 7. 文档机械化补充守卫：敏感/媒体追踪、/Users/ 隐私、FFmpeg 单源、Cloud UTF-8、
#    chrome-devtools-mcp 精确 SemVer、qc.Check.skip 工厂统一
# ---------------------------------------------------------------------------

PER_ANIME_LOCAL_CONFIGS = frozenset({
    "config/project.json",
    "config/voice.json",
    "config/bgm.json",
    "config/characters.json",
    "config/scenes.json",
})

FORBIDDEN_MEDIA_SUFFIXES = frozenset({
    ".mp4", ".mkv", ".mov", ".avi", ".webm",
    ".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg",
    ".ass", ".srt", ".vtt",
})

_SUBPROCESS_CALL_NAMES = frozenset({"run", "Popen", "check_output", "check_call", "call"})
_USER_HOME_PATH_RE = re.compile(r"/Users/[A-Za-z0-9._-]+/")
_ADHOC_BLACKDETECT_RE = re.compile(r"\b(?:black_start|black_end|black_duration)\b")
_EXACT_CHROME_MCP_PIN_RE = re.compile(r"^chrome-devtools-mcp@\d+\.\d+\.\d+$")


def find_forbidden_tracked_files(tracked_files: list[str]) -> list[str]:
    """纯函数：拦截不应入库的本地私有文件、逐番配置、密钥、大件媒体/字幕二进制、data/ 与 .DS_Store。"""
    bad: list[str] = []
    for f in tracked_files:
        norm = f.replace("\\", "/")
        name = Path(norm).name
        suffix = Path(norm).suffix.lower()
        if ".local." in name and not name.endswith(".example"):
            bad.append(f"本地私有文件: {norm}")
        if name == ".env" or (name.startswith(".env.") and not name.endswith(".example")):
            bad.append(f"环境变量凭据: {norm}")
        if norm in PER_ANIME_LOCAL_CONFIGS:
            bad.append(f"逐番本地配置（模板须用 *.example.json）: {norm}")
        if norm.startswith("data/"):
            bad.append(f"大件数据目录: {norm}")
        if name == ".DS_Store":
            bad.append(f"系统垃圾文件: {norm}")
        if suffix in FORBIDDEN_MEDIA_SUFFIXES:
            bad.append(f"媒体/字幕二进制文件: {norm}")
    return bad


def test_forbidden_tracked_files_self_test() -> None:
    """正反例自测：合法模板/文档/特殊文件名放行；逐番配置、媒体/字幕、本地私有与特殊路径全拦。"""
    ok = [
        "config/project.example.json",
        "config/voice.example.json",
        "config/agent.json",
        ".env.example",
        "config/agent.local.json.example",
        "skills/write-script/genres/拉片视听.md",
        "docs/notes.mp4.md",
        "tests/golden/G1.stdout.txt",
    ]
    assert find_forbidden_tracked_files(ok) == []

    bad = [
        "config/project.json",
        "config/voice.json",
        "config/agent.local.json",
        ".env.production",
        "data/episodes/ep01/05-final.mp4",
        "sub/.DS_Store",
        "assets/测试 片段 (1).mkv",
        "subs/S01E01.ass",
        "audio/ref.wav",
    ]
    hits = find_forbidden_tracked_files(bad)
    # data/episodes/ep01/05-final.mp4 同时命中 data/ 与 .mp4，共 >= len(bad) 条
    assert len(hits) >= len(bad)
    assert any("逐番本地配置" in h and "config/project.json" in h for h in hits)
    assert any("媒体/字幕二进制" in h and "测试 片段 (1).mkv" in h for h in hits)
    assert any("媒体/字幕二进制" in h and "S01E01.ass" in h for h in hits)


def find_hardcoded_user_home_literals(source: str, rel_path: str) -> list[str]:
    """纯函数：扫描 Python 非 docstring 字面量/f-string 中硬编码的 `/Users/<name>/` 本机路径。"""
    tree = ast.parse(source, filename=rel_path)
    doc_ids = _docstring_node_ids(tree)
    joined_const_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for part in node.values:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    joined_const_ids.add(id(part))

    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr) and id(node) not in doc_ids:
            rendered = "".join(
                p.value if isinstance(p, ast.Constant) and isinstance(p.value, str) else "{expr}"
                for p in node.values
            )
            if _USER_HOME_PATH_RE.search(rendered) and not any(ph in rendered for ph in ("...", "…", "<")):
                hits.append(f"{rel_path}:{node.lineno}: 硬编码本机 /Users/ 路径 (f-string {rendered!r})")
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in doc_ids
            and id(node) not in joined_const_ids
        ):
            val = node.value
            if _USER_HOME_PATH_RE.search(val) and not any(ph in val for ph in ("...", "…", "<")):
                hits.append(f"{rel_path}:{node.lineno}: 硬编码本机 /Users/ 路径 ({val!r})")
    return hits


def find_hardcoded_user_home_in_ts(source: str, rel_path: str) -> list[str]:
    """纯函数：扫描 TypeScript/TSX 非注释代码中的 `/Users/<name>/` 字面量。"""
    hits: list[str] = []
    in_block = False
    for lineno, line in enumerate(source.splitlines(), 1):
        s = line.strip()
        if in_block:
            if "*/" in s:
                in_block = False
            continue
        if s.startswith("/*"):
            if "*/" not in s:
                in_block = True
            continue
        code = s.split("//", 1)[0]
        if _USER_HOME_PATH_RE.search(code) and not any(ph in code for ph in ("...", "…", "<")):
            hits.append(f"{rel_path}:{lineno}: 硬编码本机 /Users/ 路径 ({code!r})")
    return hits


def test_hardcoded_user_home_checker_self_test() -> None:
    ok_py = '"""说明：/Users/alice/x"""\nHINT = "/Users/<user>/repo"\nHINT2 = "/Users/.../demo"\n'
    bad_py = 'P = "/Users/alice/code/repo"\nQ = f"/Users/bob/{sub}"\n'
    assert find_hardcoded_user_home_literals(ok_py, "ok.py") == []
    assert len(find_hardcoded_user_home_literals(bad_py, "bad.py")) == 2

    ok_ts = '// 示例 /Users/alice/x\nconst h = "/Users/<you>/repo";\n'
    bad_ts = 'const p = "/Users/alice/project/file.ts";\n'
    assert find_hardcoded_user_home_in_ts(ok_ts, "ok.ts") == []
    assert len(find_hardcoded_user_home_in_ts(bad_ts, "bad.ts")) == 1


def test_no_hardcoded_user_home_paths_in_production_code() -> None:
    """STANDARD E4 / C5 隐私守卫：生产源码不得硬编码本机 `/Users/<name>/` 路径。"""
    violations: list[str] = []
    for base in ("pipeline", "tools", "scripts"):
        for py in sorted((REPO / base).rglob("*.py")):
            rel = py.relative_to(REPO).as_posix()
            violations.extend(find_hardcoded_user_home_literals(py.read_text(encoding="utf-8"), rel))
    for ts in sorted((REPO / "desktop" / "src").rglob("*")):
        if ts.is_file() and ts.suffix in (".ts", ".tsx"):
            rel = ts.relative_to(REPO).as_posix()
            violations.extend(find_hardcoded_user_home_in_ts(ts.read_text(encoding="utf-8"), rel))
    assert not violations, "禁止在生产源码中硬编码 `/Users/` 本机路径：\n" + "\n".join(violations)


def find_direct_ffmpeg_invocations(source: str, rel_path: str) -> list[str]:
    """纯函数：禁止在 `pipeline/ffmpeg_env.py` 之外直接用字面量 `"ffmpeg"` / `"ffprobe"` 组装命令或调 `shutil.which`。"""
    if rel_path == "pipeline/ffmpeg_env.py":
        return []
    tree = ast.parse(source, filename=rel_path)
    hits: list[str] = []
    for node in ast.walk(tree):
        # 1. 列表/元组命令首元素为字面量 "ffmpeg" 或 "ffprobe"（如 ["ffmpeg", "-i", ...]）
        if isinstance(node, (ast.List, ast.Tuple)) and len(node.elts) >= 2:
            first = node.elts[0]
            if isinstance(first, ast.Constant) and first.value in ("ffmpeg", "ffprobe"):
                # 排除纯命令名枚举表（如 ("ffmpeg", "ffprobe") 等全裸短单词清单）
                second = node.elts[1]
                is_flag_or_non_const = (
                    not isinstance(second, ast.Constant)
                    or (isinstance(second.value, str) and (second.value.startswith("-") or "/" in second.value))
                )
                if is_flag_or_non_const:
                    hits.append(
                        f"{rel_path}:{node.lineno}: 禁止硬编码裸 {first.value!r} 命令，请经 pipeline.ffmpeg_env 解析"
                    )
        # 2. shutil.which("ffmpeg" | "ffprobe")
        elif isinstance(node, ast.Call):
            fn = node.func
            fn_name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if (
                fn_name == "which"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value in ("ffmpeg", "ffprobe")
            ):
                hits.append(
                    f"{rel_path}:{node.lineno}: 禁止直接 which({node.args[0].value!r})，请经 pipeline.ffmpeg_env.resolve_* 解析"
                )
            elif (
                fn_name in _SUBPROCESS_CALL_NAMES
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and re.match(r"^\s*(?:ffmpeg|ffprobe)(?:\s|$)", node.args[0].value)
            ):
                hits.append(
                    f"{rel_path}:{node.lineno}: 禁止 shell 字符串直接调用裸 ffmpeg/ffprobe ({node.args[0].value!r})"
                )
    return hits


def find_adhoc_ffmpeg_stderr_parsers(source: str, rel_path: str) -> list[str]:
    """纯函数：禁止在 `pipeline/ffmpeg_env.py` 之外手写 `blackdetect` / `loudnorm` stderr 正则解析。"""
    if rel_path == "pipeline/ffmpeg_env.py":
        return []
    tree = ast.parse(source, filename=rel_path)
    doc_ids = _docstring_node_ids(tree)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            if _ADHOC_BLACKDETECT_RE.search(node.value):
                hits.append(
                    f"{rel_path}:{node.lineno}: 禁止手写 blackdetect 解析字面量 ({node.value!r})，请用 ffmpeg_env.parse_blackdetect"
                )
        elif isinstance(node, ast.Call):
            fn = node.func
            is_re_call = (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "re"
                and fn.attr in ("compile", "search", "match", "findall", "finditer")
            )
            if (
                is_re_call
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and "input_i" in node.args[0].value
            ):
                hits.append(
                    f"{rel_path}:{node.lineno}: 禁止手写 loudnorm JSON 正则，请用 ffmpeg_env.extract_loudnorm_json"
                )
    return hits


def test_ffmpeg_single_source_checkers_self_test() -> None:
    """正反例自测：ffmpeg_env 委托与安全白名单放行；裸命令、shutil.which 与手写 stderr 解析必拦。"""
    ok = (
        '"""示例 black_duration 与 ffmpeg"""\n'
        'READONLY = frozenset({"ls", "ffprobe"})\n'
        'ff = ffmpeg_env.ffmpeg_cmd_name()\n'
        'flag = ffmpeg_env.filter_script_flag(None if ff == "ffmpeg" else ff)\n'
        'cmd = [ff, "-i", "a.mp4"]\n'
        'blacks = ffmpeg_env.parse_blackdetect(err)\n'
        'loud = ffmpeg_env.extract_loudnorm_json(err)\n'
        'filt = f":measured_I={loud[\'input_i\']}"\n'
    )
    assert find_direct_ffmpeg_invocations(ok, "pipeline/x.py") == []
    assert find_adhoc_ffmpeg_stderr_parsers(ok, "pipeline/x.py") == []
    # ffmpeg_env.py 自身豁免
    env_src = 'cmd = ["ffmpeg", "-version"]\nPAT = re.compile(r"black_duration:(\\S+)")\n'
    assert find_direct_ffmpeg_invocations(env_src, "pipeline/ffmpeg_env.py") == []
    assert find_adhoc_ffmpeg_stderr_parsers(env_src, "pipeline/ffmpeg_env.py") == []

    bad_inv = (
        'subprocess.run(["ffmpeg", "-i", p])\n'
        'cmd = ("ffprobe", "-v", "error", p)\n'
        'shutil.which("ffmpeg")\n'
        'subprocess.run("ffprobe -version", shell=True)\n'
    )
    assert len(find_direct_ffmpeg_invocations(bad_inv, "pipeline/x.py")) == 4

    bad_parse = (
        're.finditer(r"black_start:(\\S+)\\s+black_end:(\\S+)", err)\n'
        're.search(r\'"input_i"\\s*:\\s*"([^"]+)"\', err)\n'
    )
    assert len(find_adhoc_ffmpeg_stderr_parsers(bad_parse, "pipeline/x.py")) == 2


def test_ffmpeg_single_source_resolution_and_parsing_in_codebase() -> None:
    """DEPENDENCY-SOP §三机械守卫：全仓 `pipeline/` 与 `tools/` 统一经 `ffmpeg_env` 解析二进制与 loudnorm/blackdetect。"""
    violations: list[str] = []
    for base in ("pipeline", "tools"):
        for py in sorted((REPO / base).rglob("*.py")):
            rel = py.relative_to(REPO).as_posix()
            text = py.read_text(encoding="utf-8")
            violations.extend(find_direct_ffmpeg_invocations(text, rel))
            violations.extend(find_adhoc_ffmpeg_stderr_parsers(text, rel))
    assert not violations, "违反 ffmpeg_env 单一解析/解析器契约：\n" + "\n".join(violations)


def find_cloud_subprocess_missing_utf8(source: str, rel_path: str) -> list[str]:
    """纯函数（D184 防回归）：文本模式 subprocess 调用必须显式声明 `encoding="utf-8", errors="replace"`。"""
    tree = ast.parse(source, filename=rel_path)
    hits: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        is_subproc = (
            isinstance(fn, ast.Attribute)
            and isinstance(fn.value, ast.Name)
            and fn.value.id == "subprocess"
            and fn.attr in _SUBPROCESS_CALL_NAMES
        )
        if not is_subproc:
            continue
        kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg}
        is_text = any(
            isinstance(kw_map.get(k), ast.Constant) and kw_map[k].value is True
            for k in ("text", "universal_newlines")
        )
        if not is_text:
            continue
        enc_ok = (
            isinstance(kw_map.get("encoding"), ast.Constant)
            and isinstance(kw_map["encoding"].value, str)
            and kw_map["encoding"].value.lower() in ("utf-8", "utf8")
        )
        err_ok = (
            isinstance(kw_map.get("errors"), ast.Constant)
            and kw_map["errors"].value == "replace"
        )
        if not (enc_ok and err_ok):
            hits.append(
                f"{rel_path}:{node.lineno}: subprocess.{fn.attr}(text=True) 缺少显式 encoding='utf-8', errors='replace'"
            )
    return hits


def test_cloud_subprocess_utf8_checker_self_test() -> None:
    ok = (
        'subprocess.run(cmd, text=True, encoding="utf-8", errors="replace")\n'
        'subprocess.run(cmd, timeout=60)\n'
        'subprocess.call(cmd)\n'
    )
    bad = (
        'subprocess.run(cmd, text=True)\n'
        'subprocess.run(cmd, text=True, encoding="utf-8")\n'
        'subprocess.Popen(cmd, universal_newlines=True, encoding="utf-8", errors="strict")\n'
    )
    assert find_cloud_subprocess_missing_utf8(ok, "ok.py") == []
    assert len(find_cloud_subprocess_missing_utf8(bad, "bad.py")) == 3


def test_cloud_transport_and_colab_cli_subprocess_utf8_enforced() -> None:
    """D184 机械守卫：云端传输与 Colab CLI 全部文本子进程显式声明 UTF-8 + errors='replace'。"""
    violations: list[str] = []
    for rel in ("pipeline/cloud/transport.py", "pipeline/cloud_colab_cli.py"):
        text = (REPO / rel).read_text(encoding="utf-8")
        violations.extend(find_cloud_subprocess_missing_utf8(text, rel))
    assert not violations, "云端文本子进程缺少 UTF-8 安全解码声明：\n" + "\n".join(violations)


def find_unpinned_chrome_mcp_specs(source: str, rel_path: str) -> list[str]:
    """纯函数：校验 `web_chrome.py` 的 `_PINNED_MCP_PACKAGE` 精确钉死为 `chrome-devtools-mcp@X.Y.Z`（禁预发布/范围/latest）。"""
    tree = ast.parse(source, filename=rel_path)
    found: list[tuple[int, object]] = []
    for stmt in tree.body:
        target_name: str | None = None
        value: ast.AST | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            target_name, value = stmt.targets[0].id, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target_name, value = stmt.target.id, stmt.value
        if target_name == "_PINNED_MCP_PACKAGE":
            val = value.value if isinstance(value, ast.Constant) else None
            found.append((stmt.lineno, val))
    if not found:
        return [f"{rel_path}: 缺少顶层常量 _PINNED_MCP_PACKAGE"]
    hits: list[str] = []
    for lineno, val in found:
        if not isinstance(val, str) or not _EXACT_CHROME_MCP_PIN_RE.match(val):
            hits.append(
                f"{rel_path}:{lineno}: _PINNED_MCP_PACKAGE 必须精确钉死为 chrome-devtools-mcp@X.Y.Z，实得 {val!r}"
            )
    return hits


def test_chrome_mcp_pin_checker_self_test() -> None:
    """正反例自测：精确 SemVer 放行；预发布版、build 元数据、范围符、@latest 与裸包名均拦截。"""
    assert find_unpinned_chrome_mcp_specs('_PINNED_MCP_PACKAGE = "chrome-devtools-mcp@1.13.0"\n', "ok.py") == []
    assert find_unpinned_chrome_mcp_specs('_PINNED_MCP_PACKAGE: str = "chrome-devtools-mcp@0.20.5"\n', "ok2.py") == []

    for bad_spec in (
        "chrome-devtools-mcp@1.13.0-rc.1",
        "chrome-devtools-mcp@1.13.0-beta.2",
        "chrome-devtools-mcp@1.13.0+build.1",
        "chrome-devtools-mcp@latest",
        "chrome-devtools-mcp@^1.13.0",
        "chrome-devtools-mcp@~1.13.0",
        "chrome-devtools-mcp",
    ):
        errs = find_unpinned_chrome_mcp_specs(f'_PINNED_MCP_PACKAGE = "{bad_spec}"\n', "bad.py")
        assert len(errs) == 1, f"未拦截非法钉死值: {bad_spec}"
    assert len(find_unpinned_chrome_mcp_specs("X = 1\n", "missing.py")) == 1


def test_web_chrome_mcp_exact_semver_pinned() -> None:
    rel = "pipeline/agent/web_chrome.py"
    errs = find_unpinned_chrome_mcp_specs((REPO / rel).read_text(encoding="utf-8"), rel)
    assert not errs, "\n".join(errs)


def find_direct_skipped_check_calls(source: str, rel_path: str) -> list[str]:
    """纯函数（S4/S9）：`pipeline/qc.py` 内除 `Check.skip` 工厂自身外，禁止直接传 `skipped=True` 构造 `Check`。"""
    tree = ast.parse(source, filename=rel_path)
    hits: list[str] = []

    def _walk(node: ast.AST, *, in_skip_factory: bool) -> None:
        if isinstance(node, ast.FunctionDef) and node.name == "skip":
            for child in ast.iter_child_nodes(node):
                _walk(child, in_skip_factory=True)
            return
        if isinstance(node, ast.Call) and not in_skip_factory:
            fn = node.func
            is_check = (isinstance(fn, ast.Name) and fn.id == "Check") or (
                isinstance(fn, ast.Attribute) and fn.attr == "Check"
            )
            if is_check and any(
                kw.arg == "skipped" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                for kw in node.keywords
            ):
                hits.append(f"{rel_path}:{node.lineno}: 跳过门禁必须经 Check.skip(...) 工厂构造（S4/S9）")
        for child in ast.iter_child_nodes(node):
            _walk(child, in_skip_factory=in_skip_factory)

    _walk(tree, in_skip_factory=False)
    return hits


def test_qc_check_skip_factory_self_test() -> None:
    ok = (
        "class Check:\n"
        "    @classmethod\n"
        "    def skip(cls, n, d):\n"
        "        return cls(n, False, d, skipped=True)\n"
        "def run():\n"
        "    return [Check.skip('a', 'why'), Check('b', True, 'ok')]\n"
    )
    bad = (
        "def run():\n"
        "    return [Check('a', False, 'why', skipped=True), Check('b', True, 'bad', skipped=True)]\n"
    )
    assert find_direct_skipped_check_calls(ok, "pipeline/qc.py") == []
    assert len(find_direct_skipped_check_calls(bad, "pipeline/qc.py")) == 2


def test_qc_skipped_checks_use_skip_factory() -> None:
    rel = "pipeline/qc.py"
    errs = find_direct_skipped_check_calls((REPO / rel).read_text(encoding="utf-8"), rel)
    assert not errs, "\n".join(errs)


_FORBIDDEN_MOCK_TARGETS = frozenset({
    "ffmpeg",
    "ffprobe",
    "ffmpeg_env",
    "mlx",
    "mlx_audio",
    "mlx_whisper",
    "mlx_lm",
    "onnxruntime",
    "sentence_transformers",
    "transformers",
    "torch",
    "insightface",
    "transnetv2_pytorch",
})


def find_forbidden_media_or_ml_mocks(source: str, rel_path: str) -> list[str]:
    """纯函数（E7 机械守卫）：禁止在 `tests/` 中使用 `unittest.mock.patch` 模拟 ffmpeg/ffprobe 或 ML 模型库。"""
    tree = ast.parse(source, filename=rel_path)
    hits: list[str] = []

    def _matches_forbidden(target_text: str) -> str | None:
        tokens = re.split(r"[^A-Za-z0-9_]+", target_text)
        for tok in tokens:
            if tok in _FORBIDDEN_MOCK_TARGETS:
                return tok
        return None

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        is_patch = (
            (isinstance(fn, ast.Name) and fn.id == "patch")
            or (isinstance(fn, ast.Attribute) and fn.attr in ("patch", "object") and (
                (isinstance(fn.value, ast.Name) and fn.value.id in ("mock", "patch"))
                or (isinstance(fn.value, ast.Attribute) and fn.value.attr in ("mock", "patch"))
            ))
        )
        if not is_patch or not node.args:
            continue
        # patch("pipeline.ffmpeg_env.resolve_ffmpeg") 或 patch.object(ffmpeg_env, "resolve_ffmpeg")
        arg0 = node.args[0]
        if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
            hit = _matches_forbidden(arg0.value)
            if hit:
                hits.append(f"{rel_path}:{node.lineno}: 禁止 unittest.mock 模拟媒体/ML 目标 {hit!r} ({arg0.value!r})")
        else:
            rendered = ast.unparse(arg0)
            hit = _matches_forbidden(rendered)
            if hit:
                hits.append(f"{rel_path}:{node.lineno}: 禁止 unittest.mock.patch.object 模拟媒体/ML 对象 {hit!r} ({rendered})")
    return hits


def test_forbidden_media_or_ml_mocks_self_test() -> None:
    """正反例自测：合法 CLI/HTTP/input patch 放行；mock ffmpeg/ffprobe/ffmpeg_env/ML 模型库必拦。"""
    ok = (
        "from unittest.mock import patch\n"
        "with patch('builtins.input', return_value=''): pass\n"
        "with patch.object(urllib.request, 'urlopen', return_value=resp): pass\n"
        "with patch('pipeline.agent.tools.validate_pipeline_command', return_value=(True, 'ok', [])): pass\n"
    )
    bad = (
        "from unittest.mock import patch\n"
        "with patch('pipeline.ffmpeg_env.resolve_ffmpeg', return_value='ffmpeg'): pass\n"
        "with patch('onnxruntime.InferenceSession'): pass\n"
        "with patch.object(mlx_whisper, 'transcribe'): pass\n"
        "with patch('pipeline.qc.ffprobe'): pass\n"
    )
    assert find_forbidden_media_or_ml_mocks(ok, "tests/test_ok.py") == []
    assert len(find_forbidden_media_or_ml_mocks(bad, "tests/test_bad.py")) == 4


def test_no_mocking_ffmpeg_or_ml_models_in_tests() -> None:
    """E7 守卫：`tests/` 禁止用 `unittest.mock.patch` 模拟 ffmpeg/ffprobe 或 ML 模型库。"""
    violations: list[str] = []
    for py in sorted((REPO / "tests").glob("test_*.py")):
        rel = py.relative_to(REPO).as_posix()
        if rel == "tests/test_repo_guards.py":
            continue
        violations.extend(find_forbidden_media_or_ml_mocks(py.read_text(encoding="utf-8"), rel))
    assert not violations, "检测到禁止的媒体/ML unittest.mock.patch：\n" + "\n".join(violations)
