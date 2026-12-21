#!/usr/bin/env python3
"""仓库离线工程健康指标快照（供周度巡检面板与人工挑题转 `stitch-ready` Issue 使用）。

纯只读统计，不依赖外置盘 `data/`、ffmpeg 或模型权重：
  uv run python scripts/repo_metrics.py --out metrics.json

所有候选榜同步标注 `risk_tier` 并提供剔除 T2/T3 的 `cloud_safe_*` 视图，避免把云端代理推向禁区。
核心统计函数均为纯函数，测试见 `tests/test_repo_metrics.py`。
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.pr_governance import classify_path_risk

_SUBPROCESS_CALL_NAMES = frozenset({"run", "Popen", "check_output", "check_call", "call"})
_RUFF_BACKLOG_RULES = ("F401", "B904", "B007")
_DESKTOP_RATCHET_ENTRY_RE = re.compile(r'^\s*"([^"]+\.tsx?)"\s*:\s*(\d+)\s*,?\s*$')
_DESKTOP_MAX_RE = re.compile(r"DESKTOP_NEW_FILE_MAX_LINES\s*=\s*(\d+)")
_ISSUES_ROW_RE = re.compile(r"^\|\s*([BDN]\d+)\s*\|")
_CLOUD_SAFE_TIERS = frozenset({"T0", "T1"})
_DESKTOP_PURE_SKIP_STEMS = frozenset({"constants", "contracts", "protocol", "stopPreview"})
_TS_RUNTIME_EXPORT_RE = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function|const|let|var|class|enum)\b",
    re.MULTILINE,
)


def find_subprocess_missing_utf8(source: str, rel_path: str) -> list[dict[str, object]]:
    """纯函数：扫描 `subprocess.*(text=True)` 缺失显式 `encoding='utf-8', errors='replace'` 的调用点。"""
    tree = ast.parse(source, filename=rel_path)
    hits: list[dict[str, object]] = []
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
            hits.append({"file": rel_path, "line": node.lineno, "call": f"subprocess.{fn.attr}"})
    return hits


def parse_python_ratchet_spec(arch_guards_src: str) -> tuple[int, dict[str, int]]:
    """从 `tests/test_arch_guards.py` 解析 `PYTHON_NEW_FILE_MAX_LINES` 与 `PYTHON_LINE_RATCHET`。"""
    tree = ast.parse(arch_guards_src)
    new_max = 1200
    ratchet: dict[str, int] = {}
    for stmt in tree.body:
        name: str | None = None
        value: ast.AST | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name, value = stmt.targets[0].id, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            name, value = stmt.target.id, stmt.value
        if name == "PYTHON_NEW_FILE_MAX_LINES" and isinstance(value, ast.Constant) and isinstance(value.value, int):
            new_max = value.value
        elif name == "PYTHON_LINE_RATCHET" and isinstance(value, ast.Dict):
            for k, v in zip(value.keys, value.values):
                if isinstance(k, ast.Constant) and isinstance(k.value, str) and isinstance(v, ast.Constant) and isinstance(v.value, int):
                    ratchet[k.value] = v.value
    return new_max, ratchet


def parse_desktop_ratchet_spec(arch_ts_src: str) -> tuple[int, dict[str, int]]:
    """从 `desktop/tests/static/architecture.test.ts` 解析桌面端行数棘轮。"""
    m_max = _DESKTOP_MAX_RE.search(arch_ts_src)
    new_max = int(m_max.group(1)) if m_max else 900
    ratchet: dict[str, int] = {}
    in_block = False
    for line in arch_ts_src.splitlines():
        if "DESKTOP_LINE_RATCHET" in line and "{" in line:
            in_block = True
            continue
        if in_block:
            if line.strip().startswith("};"):
                break
            m = _DESKTOP_RATCHET_ENTRY_RE.match(line)
            if m:
                ratchet[m.group(1)] = int(m.group(2))
    return new_max, ratchet


def summarize_ratchet(
    ratchet: dict[str, int],
    actual_lines: dict[str, int],
    new_max: int,
    *,
    repo_prefix: str = "",
) -> dict[str, object]:
    """统计超限文件数、总超限行数、全量前 5 与云端安全（T0/T1）前 5 候选。"""
    items: list[dict[str, object]] = []
    missing_files: list[str] = []
    total_excess = 0
    over_limit_count = 0
    for rel, cap in sorted(ratchet.items()):
        if rel not in actual_lines:
            missing_files.append(rel)
            continue
        cur = actual_lines[rel]
        excess = max(0, cur - new_max)
        if excess > 0:
            over_limit_count += 1
            total_excess += excess
        repo_rel = f"{repo_prefix}{rel}" if repo_prefix else rel
        tier = classify_path_risk(repo_rel)
        items.append({
            "file": repo_rel,
            "lines": cur,
            "cap": cap,
            "excess": excess,
            "risk_tier": tier,
        })
    over_items = [x for x in items if int(x["excess"]) > 0]
    nearest_all = sorted(over_items, key=lambda x: (int(x["excess"]), str(x["file"])))[:5]
    nearest_cloud = sorted(
        [x for x in over_items if str(x["risk_tier"]) in _CLOUD_SAFE_TIERS],
        key=lambda x: (int(x["excess"]), str(x["file"])),
    )[:5]
    return {
        "new_file_max_lines": new_max,
        "over_limit_files": over_limit_count,
        "total_excess_lines": total_excess,
        "missing_files": missing_files,
        "nearest_to_graduation": nearest_all,
        "cloud_safe_nearest": nearest_cloud,
    }


def summarize_issues_md(issues_text: str) -> dict[str, int]:
    """按三节统计 `docs/dev/issues/README.md` 活跃条目数。"""
    counts = {"open_or_repro": 0, "awaiting_human_accept": 0, "deferred_or_memo": 0}
    cur_key: str | None = None
    for line in issues_text.splitlines():
        if line.startswith("## 一、"):
            cur_key = "open_or_repro"
        elif line.startswith("## 二、"):
            cur_key = "awaiting_human_accept"
        elif line.startswith("## 三、"):
            cur_key = "deferred_or_memo"
        elif line.startswith("## "):
            cur_key = None
        elif cur_key and _ISSUES_ROW_RE.match(line):
            counts[cur_key] += 1
    return counts


def _collect_ruff_backlog(repo_root: Path) -> dict[str, object]:
    rules_arg = ",".join(_RUFF_BACKLOG_RULES)
    targets = [d for d in ("pipeline", "tools", "scripts") if (repo_root / d).is_dir()]
    if not targets:
        return {"available": False, "error": "no target directories", "total": None, "by_rule": {}}
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "ruff",
                "check",
                "--select",
                rules_arg,
                "--output-format",
                "json",
                "--no-cache",
                *targets,
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        return {"available": False, "error": str(exc), "total": None, "by_rule": {}}

    # ruff 约定：0 = 无违例，1 = 检出违例，2 = 配置错误/内部异常（严禁静默当 0 条！）
    if proc.returncode not in (0, 1):
        detail = (proc.stderr or proc.stdout).strip()[:240] or f"ruff exited {proc.returncode}"
        return {"available": False, "error": detail, "total": None, "by_rule": {}}

    try:
        rows = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return {"available": False, "error": proc.stderr.strip()[:200] or "invalid json", "total": None, "by_rule": {}}

    by_rule: dict[str, int] = {r: 0 for r in _RUFF_BACKLOG_RULES}
    by_file: dict[str, int] = {}
    for row in rows:
        code = str(row.get("code", ""))
        if code in by_rule:
            by_rule[code] += 1
        fname = str(row.get("filename", ""))
        try:
            rel = Path(fname).resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            rel = fname
        by_file[rel] = by_file.get(rel, 0) + 1

    top_files = [
        {"file": f, "count": c, "risk_tier": classify_path_risk(f)}
        for f, c in sorted(by_file.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    ]
    cloud_safe_files = [
        {"file": f, "count": c, "risk_tier": classify_path_risk(f)}
        for f, c in sorted(by_file.items(), key=lambda kv: (-kv[1], kv[0]))
        if classify_path_risk(f) in _CLOUD_SAFE_TIERS
    ][:10]
    return {
        "available": True,
        "total": len(rows),
        "by_rule": by_rule,
        "top_files": top_files,
        "cloud_safe_top_files": cloud_safe_files,
    }


def _has_ts_runtime_exports(ts_src: str) -> bool:
    """判断 TS 模块是否包含运行时导出（过滤纯 `export type` / `export interface` 文件）。"""
    return bool(_TS_RUNTIME_EXPORT_RE.search(ts_src))


def find_untested_desktop_pure_modules(repo_root: Path) -> list[str]:
    """找出 `desktop/src/shared/*.ts` 及 `*Logic.ts` 中含运行时逻辑、属 T0/T1 且尚无专属单测的模块。"""
    tests_root = repo_root / "desktop" / "tests"
    existing_stems = {
        p.name.removesuffix(".test.ts").removesuffix(".test.tsx")
        for p in tests_root.rglob("*.test.ts*")
    } if tests_root.is_dir() else set()

    missing: list[str] = []
    candidates: list[Path] = []
    shared_dir = repo_root / "desktop" / "src" / "shared"
    if shared_dir.is_dir():
        candidates.extend(sorted(shared_dir.glob("*.ts")))
    renderer_dir = repo_root / "desktop" / "src" / "renderer"
    if renderer_dir.is_dir():
        candidates.extend(sorted(renderer_dir.glob("*Logic.ts")))

    for p in candidates:
        if p.stem in _DESKTOP_PURE_SKIP_STEMS or p.stem in existing_stems:
            continue
        rel = p.relative_to(repo_root).as_posix()
        if classify_path_risk(rel) not in _CLOUD_SAFE_TIERS:
            continue
        if not _has_ts_runtime_exports(p.read_text(encoding="utf-8")):
            continue
        missing.append(rel)
    return missing


def collect_repo_metrics(repo_root: Path = REPO_ROOT, *, include_ruff: bool = True) -> dict[str, object]:
    """收集仓库级离线工程健康指标快照（含云端安全 T0/T1 候选视图）。"""
    # 1. subprocess UTF-8 缺口
    utf8_hits: list[dict[str, object]] = []
    for base in ("pipeline", "tools", "scripts"):
        base_dir = repo_root / base
        if not base_dir.is_dir():
            continue
        for py in sorted(base_dir.rglob("*.py")):
            if "__pycache__" in py.parts:
                continue
            rel = py.relative_to(repo_root).as_posix()
            utf8_hits.extend(find_subprocess_missing_utf8(py.read_text(encoding="utf-8"), rel))

    utf8_by_file: dict[str, int] = {}
    for h in utf8_hits:
        f = str(h["file"])
        utf8_by_file[f] = utf8_by_file.get(f, 0) + 1

    sorted_utf8 = sorted(utf8_by_file.items(), key=lambda kv: (-kv[1], kv[0]))
    utf8_cloud_safe = {f: c for f, c in sorted_utf8 if classify_path_risk(f) in _CLOUD_SAFE_TIERS}

    # 2. Python 行数棘轮
    arch_py = repo_root / "tests" / "test_arch_guards.py"
    py_max, py_ratchet = parse_python_ratchet_spec(arch_py.read_text(encoding="utf-8")) if arch_py.is_file() else (1200, {})
    py_actual = {
        rel: len((repo_root / rel).read_text(encoding="utf-8").splitlines())
        for rel in py_ratchet
        if (repo_root / rel).is_file()
    }
    py_ratchet_summary = summarize_ratchet(py_ratchet, py_actual, py_max)

    # 3. Desktop 行数棘轮
    arch_ts = repo_root / "desktop" / "tests" / "static" / "architecture.test.ts"
    ts_max, ts_ratchet = parse_desktop_ratchet_spec(arch_ts.read_text(encoding="utf-8")) if arch_ts.is_file() else (900, {})
    ts_actual = {
        rel: len((repo_root / "desktop" / "src" / rel).read_text(encoding="utf-8").splitlines())
        for rel in ts_ratchet
        if (repo_root / "desktop" / "src" / rel).is_file()
    }
    ts_ratchet_summary = summarize_ratchet(ts_ratchet, ts_actual, ts_max, repo_prefix="desktop/src/")

    # 4. AGENTS.md 行预算
    agents_md = repo_root / "AGENTS.md"
    agents_lines = len(agents_md.read_text(encoding="utf-8").splitlines()) if agents_md.is_file() else 0

    # 5. 公开缺陷总表计数
    issues_md = repo_root / "docs" / "dev" / "issues" / "README.md"
    issues_counts = summarize_issues_md(issues_md.read_text(encoding="utf-8")) if issues_md.is_file() else {}

    # 6. Desktop 纯函数缺口 + Ruff 缺陷积压
    untested_desktop = find_untested_desktop_pure_modules(repo_root)
    ruff_backlog = _collect_ruff_backlog(repo_root) if include_ruff else {"available": False, "skipped": True}

    return {
        "schema_version": 2,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "subprocess_utf8_gaps": {
            "total": len(utf8_hits),
            "cloud_safe_total": sum(utf8_cloud_safe.values()),
            "by_file": dict(sorted_utf8),
            "cloud_safe_by_file": utf8_cloud_safe,
        },
        "ruff_backlog": ruff_backlog,
        "python_line_ratchet": py_ratchet_summary,
        "desktop_line_ratchet": ts_ratchet_summary,
        "untested_desktop_pure_modules": untested_desktop,
        "agents_md_budget": {"lines": agents_lines, "max_lines": 60},
        "public_issues_summary": issues_counts,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="生成 AVA 离线工程健康指标快照 JSON")
    p.add_argument("--repo-root", default=str(REPO_ROOT), help="仓库根目录")
    p.add_argument("--out", help="写入 JSON 输出路径；省略时打印到 stdout")
    p.add_argument("--no-ruff", action="store_true", help="跳过 ruff 扫描")
    args = p.parse_args(argv)

    data = collect_repo_metrics(Path(args.repo_root), include_ruff=not args.no_ruff)
    rendered = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
