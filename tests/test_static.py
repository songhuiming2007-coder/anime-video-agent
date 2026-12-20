"""静态门禁：必然出错的那几类问题，pytest 一跑就拦下。

只选「运行到就崩或逻辑必然有误」的零误报规则，不碰风格：
  E9    语法错误 / 解析失败
  F601/F602  字典重复字面量/变量键
  F621/F622  非法星号解包
  F631/F632/F633/F634  恒真 assert 元组、`is` 比较字面量、非法 print/if-tuple
  F701/F702/F704/F706/F707  循环/函数/except 结构性语法错误
  F821  未定义名（2026-10-13：tts 用了没导入的 datetime，有纠错条目时合成一段即崩；
        clips 写错变量名，NameError 被 except 吞掉，scout 提示一次都没打出来过）
  F822  __all__ 里列了不存在的名字
  F823  局部变量在赋值前被引用

两个 bug 都是 ruff 一跑就报的，却在 main 上待了几周——它们藏在测试没走到的分支里。
测试只能覆盖想到的路径，静态检查不挑路径。

ruff 在 `dev` 依赖里（`pyproject.toml`）。没装就失败而不是跳过：跳过不是通过。
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES = (
    "E9,"
    "F601,F602,F621,F622,F631,F632,F633,F634,"
    "F701,F702,F704,F706,F707,"
    "F821,F822,F823"
)
TARGETS = ["pipeline", "scripts", "tools", "tests"]

# argparse HelpFormatter._expand_help 用 `help_str % params` 格式化：
# 合法片段只有 `%%` 或 `%(name)s` 等命名占位符，裸 `%`（如 `75%`、`SP%02d`）一跑 `--help` 即崩。
_ARGPARSE_FMT_CALLS = frozenset({"add_argument", "add_parser", "add_subparsers", "ArgumentParser"})
_ARGPARSE_VALID_PCT = re.compile(r"%(?:%|\([A-Za-z_][A-Za-z0-9_]*\)[#0\- +]?(?:\d+)?(?:\.\d+)?[diouxXeEfFgGcrsa])")


def find_unescaped_argparse_percent(source: str, rel_path: str) -> list[str]:
    """静态扫描 argparse `help=`/`usage=` 字面量中的未转义 `%`（纯函数，含正反例自测）。"""
    tree = ast.parse(source, filename=rel_path)
    hits: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        call_name = (
            func.attr if isinstance(func, ast.Attribute)
            else func.id if isinstance(func, ast.Name)
            else None
        )
        if call_name not in _ARGPARSE_FMT_CALLS:
            continue
        for kw in node.keywords:
            if kw.arg not in ("help", "usage"):
                continue
            if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                text = kw.value.value
                stripped = _ARGPARSE_VALID_PCT.sub("", text)
                if "%" in stripped:
                    hits.append(f"{rel_path}:{kw.value.lineno}: {call_name}({kw.arg}=...) 含未转义 `%`: {text!r}")
    return hits


def test_没有必然出错的静态问题():
    r = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--select", RULES, "--output-format", "concise",
         "--no-cache", *TARGETS],
        cwd=ROOT, capture_output=True, text=True,
    )
    if "No module named ruff" in r.stderr:
        raise AssertionError("没装 ruff：`uv pip install --python .venv/bin/python ruff`（dev 依赖），"
                             "或 `uv sync --extra dev` 时带上本机在用的其余 extras")
    assert r.returncode == 0, f"ruff {RULES} 报错：\n{r.stdout}{r.stderr}"


def test_argparse_percent_checker_self_test():
    ok = (
        'p.add_argument("--sp", help="SP%%02d（25/50/75%%），默认 %(default)s")\n'
        'ArgumentParser(description="50% 不经过 _expand_help", usage="%(prog)s [opts]")\n'
    )
    bad_pct = 'sub.add_parser("cf", help="长镜头三帧（25/50/75%）")\n'
    bad_fmt = 'g.add_argument("--sp", help="SP%02d")\n'
    assert find_unescaped_argparse_percent(ok, "ok.py") == []
    assert len(find_unescaped_argparse_percent(bad_pct, "bad1.py")) == 1
    assert len(find_unescaped_argparse_percent(bad_fmt, "bad2.py")) == 1


def test_pipeline_argparse_help_no_unescaped_percent():
    """全仓 `pipeline/` 的 argparse `help=`/`usage=` 不得含未转义 `%`（防 `--help` 崩溃）。"""
    violations: list[str] = []
    for py in sorted((ROOT / "pipeline").rglob("*.py")):
        rel = py.relative_to(ROOT).as_posix()
        violations.extend(find_unescaped_argparse_percent(py.read_text(encoding="utf-8"), rel))
    assert not violations, "发现未转义 `%` 的 argparse 帮助串（一跑 --help 就崩）：\n" + "\n".join(violations)


def test_python_file_line_ratchet_fast():
    """迭代快检同步执行文件行数棘轮（纯内存 <50ms），避免迭代期跑 `test_static.py` 漏掉 1200 行膨胀。"""
    from tests.test_arch_guards import _collect_prod_python_files, check_python_line_ratchet

    files = _collect_prod_python_files()
    counts = {rel: len(text.splitlines()) for rel, text in files.items()}
    errors = check_python_line_ratchet(counts)
    assert errors == [], "Python 文件行数棘轮触发：\n" + "\n".join(errors)
