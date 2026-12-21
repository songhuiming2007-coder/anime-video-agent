"""仓库离线工程健康指标脚本 `scripts/repo_metrics.py` 的纯函数单测与反假绿检验。"""

from __future__ import annotations

import json
from pathlib import Path

from scripts import pr_governance as gov
from scripts import repo_metrics as rm
from tests import test_repo_guards as repo_guards

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_find_subprocess_missing_utf8_self_test() -> None:
    ok = 'subprocess.run(cmd, text=True, encoding="utf-8", errors="replace")\nsubprocess.run(cmd)\n'
    bad = 'subprocess.run(cmd, text=True)\nsubprocess.Popen(cmd, universal_newlines=True, encoding="utf-8")\n'
    assert rm.find_subprocess_missing_utf8(ok, "ok.py") == []
    hits = rm.find_subprocess_missing_utf8(bad, "bad.py")
    assert len(hits) == 2
    assert {h["call"] for h in hits} == {"subprocess.run", "subprocess.Popen"}


def test_subprocess_utf8_scanner_parity_with_repo_guards() -> None:
    """指标脚本的 UTF-8 缺口扫描必须与 `test_repo_guards.find_cloud_subprocess_missing_utf8` 完全同口径。"""
    sample = (
        'subprocess.run(c, text=True)\n'
        'subprocess.run(c, text=True, encoding="utf-8", errors="replace")\n'
        'subprocess.Popen(c, universal_newlines=True, encoding="utf-8", errors="strict")\n'
    )
    m_hits = rm.find_subprocess_missing_utf8(sample, "x.py")
    g_hits = repo_guards.find_cloud_subprocess_missing_utf8(sample, "x.py")
    assert len(m_hits) == len(g_hits) == 2


def test_ratchet_parsers_and_summary_filters_t3_and_missing() -> None:
    py_max, py_ratchet = rm.parse_python_ratchet_spec(
        (REPO_ROOT / "tests" / "test_arch_guards.py").read_text(encoding="utf-8")
    )
    assert py_max == 1200
    assert "pipeline/acquire.py" in py_ratchet

    ts_max, ts_ratchet = rm.parse_desktop_ratchet_spec(
        (REPO_ROOT / "desktop" / "tests" / "static" / "architecture.test.ts").read_text(encoding="utf-8")
    )
    assert ts_max == 900
    assert "host/service.ts" in ts_ratchet

    summary = rm.summarize_ratchet(
        {
            "pipeline/approvals.py": 1300,  # T3 禁区
            "pipeline/acquire.py": 1400,    # T1 云端安全
            "pipeline/graduated.py": 1250,  # 已降至 <= 1200
            "pipeline/deleted.py": 1300,    # 磁盘缺失
        },
        {
            "pipeline/approvals.py": 1250,
            "pipeline/acquire.py": 1350,
            "pipeline/graduated.py": 1100,
        },
        1200,
    )
    assert summary["over_limit_files"] == 2
    assert summary["total_excess_lines"] == 200
    assert summary["missing_files"] == ["pipeline/deleted.py"]
    cloud_files = [item["file"] for item in summary["cloud_safe_nearest"]]  # type: ignore[index]
    assert cloud_files == ["pipeline/acquire.py"]


def test_find_untested_desktop_pure_modules_synthetic(tmp_path: Path) -> None:
    shared = tmp_path / "desktop" / "src" / "shared"
    renderer = tmp_path / "desktop" / "src" / "renderer"
    tests_dir = tmp_path / "desktop" / "tests" / "shared"
    shared.mkdir(parents=True)
    renderer.mkdir(parents=True)
    tests_dir.mkdir(parents=True)

    # 1. 有运行时导出且无单测的 T0 模块 -> 应命中
    (shared / "alpha.ts").write_text("export function calc(x: number) { return x + 1; }\n", encoding="utf-8")
    (renderer / "demoLogic.ts").write_text("export const pick = () => 1;\n", encoding="utf-8")
    # 2. 已有单测 -> 不报
    (shared / "covered.ts").write_text("export function ok() { return true; }\n", encoding="utf-8")
    (tests_dir / "covered.test.ts").write_text("// test\n", encoding="utf-8")
    # 3. 纯类型导出 -> 不报
    (shared / "lifecycle.ts").write_text("export type Phase = 'idle' | 'run';\nexport interface Foo { a: number }\n", encoding="utf-8")
    # 4. 常量表白名单 & T3 安全文件 -> 不报
    (shared / "stopPreview.ts").write_text("export const MAP = {};\n", encoding="utf-8")
    (shared / "secretsRules.ts").write_text("export function check() { return true; }\n", encoding="utf-8")

    got = rm.find_untested_desktop_pure_modules(tmp_path)
    assert got == [
        "desktop/src/shared/alpha.ts",
        "desktop/src/renderer/demoLogic.ts",
    ]


def test_collect_ruff_backlog_handles_exit_2_honestly(tmp_path: Path) -> None:
    """ruff 遇到坏配置以退出码 2 失败时，严禁静默返回 available=True, total=0。"""
    (tmp_path / "pipeline").mkdir()
    (tmp_path / "pipeline" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[tool.ruff\nbad=\n", encoding="utf-8")
    res = rm._collect_ruff_backlog(tmp_path)
    assert res["available"] is False
    assert res["total"] is None


def test_summarize_issues_md() -> None:
    sample = (
        "## 一、待处理 / 复现中\n"
        "| D92 | 复现中 | x | y | z | w |\n"
        "## 二、已施工·待人验收\n"
        "| D180 | 待人验收 | x | y | z | w |\n"
        "| D181 | 待人验收 | x | y | z | w |\n"
        "## 三、暂缓与长期备忘\n"
        "| N4 | 备忘 | x | y | z | w |\n"
        "## 维护规则\n"
        "1. rule\n"
    )
    assert rm.summarize_issues_md(sample) == {
        "open_or_repro": 1,
        "awaiting_human_accept": 2,
        "deferred_or_memo": 1,
    }


def test_collect_repo_metrics_real_repo_excludes_t3_from_cloud_candidates_and_cli(tmp_path: Path) -> None:
    out_file = tmp_path / "metrics.json"
    assert rm.main(["--repo-root", str(REPO_ROOT), "--no-ruff", "--out", str(out_file)]) == 0
    snap = json.loads(out_file.read_text(encoding="utf-8"))

    assert snap["schema_version"] == 2
    assert snap["agents_md_budget"]["max_lines"] == 60
    assert snap["subprocess_utf8_gaps"]["cloud_safe_total"] <= snap["subprocess_utf8_gaps"]["total"]

    for f in snap["subprocess_utf8_gaps"]["cloud_safe_by_file"]:
        assert gov.classify_path_risk(f) in ("T0", "T1"), f"云端候选混入高危文件: {f}"
    for item in snap["python_line_ratchet"]["cloud_safe_nearest"]:
        assert item["risk_tier"] in ("T0", "T1"), f"Python 棘轮云端候选混入高危文件: {item}"
    for item in snap["desktop_line_ratchet"]["cloud_safe_nearest"]:
        assert item["risk_tier"] in ("T0", "T1"), f"Desktop 棘轮云端候选混入高危文件: {item}"
    for mod in snap["untested_desktop_pure_modules"]:
        assert gov.classify_path_risk(mod) in ("T0", "T1"), f"Desktop 未测模块混入高危文件: {mod}"
