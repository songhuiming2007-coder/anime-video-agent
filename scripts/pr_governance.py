#!/usr/bin/env python3
"""PR 分层风险治理、守卫防放宽校验、证据包核验与定向变异点检。

纯标准库实现，供 `.github/workflows/pr-governance.yml`、`.github/workflows/mutation-spot-check.yml`
与本地预检共用：
  uv run python scripts/pr_governance.py check --files-from ... --diff ... --pr-body ...
  uv run python scripts/pr_governance.py select-mutations --files-from ... --diff ...
  uv run python scripts/pr_governance.py verify-mut-results --kind ... --report ... --expect ...

所有核心判定均为无副作用纯函数，对应单测与正反例自测见 `tests/test_pr_governance.py`。
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent

RISK_ORDER: dict[str, int] = {"T0": 0, "T1": 1, "T2": 2, "T3": 3}
AUTO_MERGE_ALLOWED_TIERS: frozenset[str] = frozenset({"T0", "T1"})

# 本地维护者白名单：仅当作者在此白名单、分支为 local/* 且无云端标签时按本地 PR 放宽；
# 其余未知来源（含 OAuth 以维护者账号在非 local/* 分支开的 PR）默认按云端红线校验（fail-closed）。
LOCAL_MAINTAINERS: frozenset[str] = frozenset({"songhuiming2007-coder"})
CLOUD_LABELS: frozenset[str] = frozenset({"stitch-pr", "stitch-loop", "cloud-agent", "jules", "jules-pr"})

# 既有可机械执行守卫文件：禁止任何 PR 删除测试或放宽棘轮；云端 PR 仅允许「只紧不松」追加。
GUARD_FILES: tuple[str, ...] = (
    "tests/test_static.py",
    "tests/test_arch_guards.py",
    "tests/test_repo_guards.py",
    "tests/test_docs_invariants.py",
    "tests/test_desktop_core_isolation.py",
    "tests/test_tickets_static.py",
    "tests/test_agent_session_static.py",
    "tests/test_agent_context_guard.py",
    "tests/test_idea_graduate_guards.py",
    "tests/test_verify_mutations.py",
    "tests/test_pr_governance.py",
    "tests/test_l2_watchdog.py",
    "tests/test_cloud_dispatch.py",
    "tests/test_cloud_worker.py",
    "tests/test_cloud_feedback_bridge.py",
    "tests/test_cloud_auto_merge.py",
    "desktop/tests/static/**",
    "desktop/tests/harness/verifyMutations.test.ts",
)

# T3 禁区（不含上方 GUARD_FILES 的只紧不松豁免）：四大人工卡点、凭据/外发/执行安全、构建与治理基建。
T3_HARD_BLOCK_PATTERNS: tuple[str, ...] = (
    # 四大人工停机点（02.5 / 03.5 / 05 / 09）与核心审批/质检闸门
    "pipeline/approvals.py",
    "pipeline/agent/session/gate.py",
    "pipeline/qc.py",
    "desktop/src/host/gateCheck.ts",
    "desktop/src/host/stopPointOps.ts",
    "desktop/src/host/confirm.ts",
    "desktop/src/host/decide.ts",
    "desktop/src/host/settings.ts",
    "desktop/src/main/confirm.ts",
    "desktop/src/renderer/HumanCards.tsx",
    # 凭据、外发、危险执行与安全渲染边界
    "pipeline/agent/auth.py",
    "pipeline/agent/bash_guards.py",
    "pipeline/agent/bash_lexer.py",
    "pipeline/agent/bash_danger_tokens.py",
    "pipeline/agent/secret_scrub.py",
    "pipeline/agent/tools.py",
    "desktop/src/host/secrets.ts",
    "desktop/src/shared/secretsRules.ts",
    "desktop/src/shared/constants.ts",
    "desktop/src/main/egress.ts",
    "desktop/src/main/mediaProtocol.ts",
    "desktop/src/main/index.ts",
    "desktop/src/preload/**",
    "desktop/src/renderer/LoginModal.tsx",
    "desktop/src/renderer/PreviewPane.tsx",
    # CI / 依赖 / 打包 / 忽略规则 / 治理与变异基建本体
    ".github/**",
    ".coderabbit.yaml",
    ".gitignore",
    "pyproject.toml",
    "uv.lock",
    "desktop/package.json",
    "desktop/package-lock.json",
    "desktop/electron-builder.yml",
    "scripts/pr_governance.py",
    "scripts/l2_watchdog.py",
    "scripts/cloud_dispatch.py",
    "scripts/cloud_worker.py",
    "scripts/cloud_feedback_bridge.py",
    "scripts/cloud_auto_merge.py",
    "scripts/repo_metrics.py",
    "scripts/verify_mutations.py",
    "desktop/scripts/verify-mutations.mjs",
    "desktop/scripts/mutations.mjs",
)

# T2 高危：五大严格 DAG 子包、跨端帧协议、桌面端宿主核心、全部面向模型文档、本地派单 Skill 与配置。
T2_PATTERNS: tuple[str, ...] = (
    "pipeline/cloud/**",
    "pipeline/render/**",
    "pipeline/tts/**",
    "pipeline/agent/llm/**",
    "pipeline/agent/session/**",
    "pipeline/agent/protocol.py",
    "desktop/src/shared/protocol.ts",
    "desktop/src/shared/convFrames.ts",
    "desktop/src/shared/convFold.ts",
    "desktop/src/host/service.ts",
    "desktop/src/host/sessions.ts",
    "desktop/src/host/spawner.ts",
    "AGENTS.md",
    ".agents/**",
    "docs/INDEX.md",
    "docs/WORKFLOW.md",
    "docs/runbook/**",
    "docs/dev/STANDARD.md",
    "docs/dev/DEPENDENCY-SOP.md",
    "docs/dev/STITCH-CONTEXT.md",
    "skills/**",
    "config/**",
)

# T0 低危：非守卫测试、纯叶子纯函数、记录类文档。
T0_PATTERNS: tuple[str, ...] = (
    "tests/**",
    "desktop/tests/**",
    "pipeline/still_geometry.py",
    "pipeline/script_fields.py",
    "desktop/src/shared/**",
    "desktop/src/renderer/sessionHeaderLogic.ts",
    "docs/dev/plans/**",
    "docs/dev/adr/**",
    "docs/dev/issues/**",
    "docs/dev/postmortems/**",
    "README.md",
    "README_EN.md",
)

DEFAULT_CLOUD_MAX_FILES = 8
DEFAULT_CLOUD_MAX_LINES = 350
REFACTOR_CLOUD_MAX_FILES = 15
REFACTOR_CLOUD_MAX_LINES = 600
MAX_CLOUD_REVIEW_ROUNDS = 3

# PR 证据包五段必检锚点（兼容中/英文标题，与 .github/pull_request_template.md 及 STITCH-CONTEXT.md 对齐）
REQUIRED_EVIDENCE_SECTIONS: tuple[tuple[str, str], ...] = (
    ("source_scope", r"^##\s*1\.\s*(?:来源与范围|Source\s*(?:&|and)\s*Scope)"),
    ("risk_tier", r"^##\s*2\.\s*(?:风险分级|Risk\s*Tier)"),
    ("verification", r"^##\s*3\.\s*(?:验证与变异证据|Verification(?:\s*(?:&|and)\s*Mutation)?(?:\s*Evidence)?)"),
    ("wiring", r"^##\s*4\.\s*(?:接线与调用方核对|Wiring\s*(?:&|and)\s*Callers?)"),
    ("rollback", r"^##\s*5\.\s*(?:回滚方案|Rollback(?:\s*Plan)?)"),
)

_PLACEHOLDER_RE = re.compile(
    r"(?:<待填[^>]*>|<填写[^>]*>|<TODO[^>]*>|\bTODO\s*:|\bTBD\b|待补充|请在此填写)",
    re.IGNORECASE,
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_BARE_NA_RE = re.compile(r"^(?:-\s*)?n/?a\.?$", re.IGNORECASE)

_RATCHET_LINE_RE = re.compile(r"""^([+-])\s*["']([^"']+\.(?:py|tsx?))["']\s*:\s*(\d+)\s*,?""")
_MAX_LINES_CONST_RE = re.compile(
    r"^([+-])\s*(?:export\s+const\s+)?([A-Z0-9_]*MAX_LINES)\s*(?::\s*int)?\s*=\s*(\d+)"
)
_PY_TEST_DEF_RE = re.compile(r"^([+-])\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_\u4e00-\u9fff]+)\s*\(")
_TS_TEST_DEF_RE = re.compile(r"""^([+-])\s*(?:it|test|describe)\s*\(\s*["'`]([^"'`]+)["'`]""")
_ADDED_SKIP_RE = re.compile(
    r"^\+\s*(?:"
    r"@pytest\.mark\.(?:skip|skipif|xfail)\b|"
    r"pytestmark\s*=.*mark\.(?:skip|skipif|xfail)\b|"
    r"pytest\.skip\s*\(|"
    r"(?:it|test|describe)\.skip\s*\(|"
    r"(?:xit|xdescribe|xtest)\s*\()"
)
_ADDED_TRIVIAL_BYPASS_RE = re.compile(
    r"^\+\s*(?:"
    r"assert\s+True(?:\s*(?:#.*)?$)|"
    r"assert\b.*\bor\s+True\b|"
    r"if\s+False\s*:|"
    r"if\s*\(\s*false\s*\)|"
    r"expect\s*\(\s*(?:true|1)\s*\)\s*\.\s*toBe\s*\(\s*(?:true|1)\s*\)|"
    r"expect\s*\([^)]*\|\|\s*true\s*\)"
    r")"
)
_TS_TEST_OPEN_RE = re.compile(r"""^[ +]\s*(?:it|test)\s*\(.*=>\s*\{\s*$""")
_TS_BARE_RETURN_RE = re.compile(r"^\+\s*return\s*;\s*(?://.*)?$")
_REMOVED_ASSERT_RE = re.compile(r"^-\s*(?:assert\b|expect\s*\()")
_ADDED_ASSERT_RE = re.compile(r"^\+\s*(?:assert\b|expect\s*\()")
_DIFF_A_FILE_RE = re.compile(r"^---\s+(.+)$")
_DIFF_B_FILE_RE = re.compile(r"^\+\+\+\s+(.+)$")
_RENAME_FROM_RE = re.compile(r"^rename from (.+)$")
_RENAME_TO_RE = re.compile(r"^rename to (.+)$")
_HUNK_NEW_START_RE = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+(\d+)(?:,(\d+))?\s+@@")
_OCTAL_ESCAPE_RE = re.compile(r"\\([0-7]{3})")

# 守卫文件中不允许缩减元素的顶层规则/目标集合常量名关键字
_NON_SHRINK_CONST_MARKERS: tuple[str, ...] = (
    "FORBIDDEN",
    "RULES",
    "TARGETS",
    "OPERATIONAL_DOCS",
    "VOICE_DOCS",
    "GUARD_FILES",
    "T3_",
    "STRICT_DAG",
    "ENGINEERING_DOCS",
    "REQUIRED_",
    "REVIEW_POINT_KEYWORDS",
    "PER_ANIME_LOCAL_CONFIGS",
)


def _unquote_git_path(raw: str) -> str:
    """解码 git core.quotepath=true 产出的 C 风格转义路径（含中文 UTF-8 八进制转义）。"""
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        buf = bytearray()
        i = 0
        n = len(inner)
        esc_map = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}
        while i < n:
            if inner[i] == "\\" and i + 1 < n:
                m_oct = _OCTAL_ESCAPE_RE.match(inner, i)
                if m_oct:
                    buf.append(int(m_oct.group(1), 8))
                    i += 4
                    continue
                nxt = inner[i + 1]
                if nxt in esc_map:
                    buf.append(esc_map[nxt])
                    i += 2
                    continue
            buf.extend(inner[i].encode("utf-8"))
            i += 1
        s = buf.decode("utf-8", errors="replace")
    return s


def _norm(path: str) -> str:
    p = _unquote_git_path(path).strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _strip_diff_header_path(raw: str, prefix: str) -> str | None:
    s = raw.strip().split("\t", 1)[0]
    if s == "/dev/null":
        return None
    unquoted = _unquote_git_path(s)
    if unquoted.startswith(prefix):
        unquoted = unquoted[len(prefix) :]
    return _norm(unquoted)


def _matches_any(path: str, patterns: tuple[str, ...]) -> bool:
    p = _norm(path)
    for pat in patterns:
        if pat.endswith("/**"):
            prefix = pat[:-3]
            if p == prefix or p.startswith(prefix + "/"):
                return True
        elif fnmatch.fnmatch(p, pat):
            return True
    return False


def is_guard_file(path: str) -> bool:
    return _matches_any(path, GUARD_FILES)


def classify_path_risk(path: str) -> str:
    """将仓内相对路径映射为 T0 / T1 / T2 / T3 风险等级。"""
    p = _norm(path)
    if _matches_any(p, T3_HARD_BLOCK_PATTERNS) or is_guard_file(p):
        return "T3"
    if _matches_any(p, T2_PATTERNS):
        return "T2"
    if _matches_any(p, T0_PATTERNS):
        return "T0"
    return "T1"


def classify_pr_risk(paths: Iterable[str]) -> tuple[str, dict[str, list[str]]]:
    buckets: dict[str, list[str]] = {"T0": [], "T1": [], "T2": [], "T3": []}
    highest = "T0"
    for raw in sorted({_norm(p) for p in paths if _norm(p)}):
        tier = classify_path_risk(raw)
        buckets[tier].append(raw)
        if RISK_ORDER[tier] > RISK_ORDER[highest]:
            highest = tier
    return highest, buckets


def extract_paths_from_diff(unified_diff: str) -> set[str]:
    """仅从 diff header（`diff --git` 之后、`+++`/`@@` 之前）提取新旧路径，避免 hunk 正文注入幽灵文件。"""
    out: set[str] = set()
    in_header = True
    for line in unified_diff.splitlines():
        if line.startswith("diff --git "):
            in_header = True
            continue
        if line.startswith("@@ "):
            in_header = False
            continue
        if not in_header:
            continue
        m_rf = _RENAME_FROM_RE.match(line)
        if m_rf:
            out.add(_norm(m_rf.group(1)))
            continue
        m_rt = _RENAME_TO_RE.match(line)
        if m_rt:
            out.add(_norm(m_rt.group(1)))
            continue
        m_a = _DIFF_A_FILE_RE.match(line)
        if m_a:
            p = _strip_diff_header_path(m_a.group(1), "a/")
            if p:
                out.add(p)
            continue
        m_b = _DIFF_B_FILE_RE.match(line)
        if m_b:
            p = _strip_diff_header_path(m_b.group(1), "b/")
            if p:
                out.add(p)
            in_header = False
    return out


def is_cloud_agent_pr(author: str, head_ref: str, labels: Iterable[str]) -> bool:
    """fail-closed 判定：仅维护者本人在 `local/*` 分支且无云端标签时视为本地 PR，其余一律走云端红线。"""
    norm_author = author.strip().lower()
    norm_ref = head_ref.strip().lower()
    norm_labels = {lb.strip().lower() for lb in labels}
    if norm_labels & CLOUD_LABELS:
        return True
    if norm_author in LOCAL_MAINTAINERS and norm_ref.startswith("local/"):
        return False
    return True


def _is_pure_constant_expr(expr: ast.AST) -> bool:
    """判断断言表达式是否不含任何变量/调用/属性/下标（如 `True`、`1 == 1`、`not False`）。"""
    for node in ast.walk(expr):
        if isinstance(node, (ast.Name, ast.Call, ast.Attribute, ast.Subscript)):
            return False
    return True


def _eval_const_truthiness(expr: ast.AST) -> bool | None:
    """对纯常量表达式求真值（仅处理安全字面量/一元非/布尔运算/常量比较，非纯常量返回 None）。"""
    if not _is_pure_constant_expr(expr):
        return None
    if isinstance(expr, ast.Constant):
        return bool(expr.value)
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        inner = _eval_const_truthiness(expr.operand)
        return (not inner) if inner is not None else None
    if isinstance(expr, ast.BoolOp):
        vals = [_eval_const_truthiness(v) for v in expr.values]
        if any(v is None for v in vals):
            return None
        return any(vals) if isinstance(expr.op, ast.Or) else all(vals)
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return len(expr.elts) > 0
    if isinstance(expr, ast.Dict):
        return len(expr.keys) > 0
    return None


def _is_tautology_assert_expr(expr: ast.AST) -> bool:
    """判断断言表达式是否为纯常量恒真或含恒真短路分支（如 `expr or True`、`True or expr`）。"""
    if _is_pure_constant_expr(expr):
        return True
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
        for val in expr.values:
            if _eval_const_truthiness(val) is True or _is_tautology_assert_expr(val):
                return True
    return False


def _strip_docstring(stmts: list[ast.stmt]) -> list[ast.stmt]:
    if (
        stmts
        and isinstance(stmts[0], ast.Expr)
        and isinstance(stmts[0].value, ast.Constant)
        and isinstance(stmts[0].value.value, str)
    ):
        return stmts[1:]
    return stmts


def _is_trivial_helper_body(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """判断辅助检查器函数是否被掏空成恒返回空/真/pass 的壳函数。"""
    stmts = _strip_docstring(list(fn.body))
    if not stmts:
        return True
    if len(stmts) == 1:
        st = stmts[0]
        if isinstance(st, ast.Pass):
            return True
        if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant) and st.value.value is Ellipsis:
            return True
        if isinstance(st, ast.Return):
            val = st.value
            if val is None:
                return True
            if isinstance(val, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
                elts = val.keys if isinstance(val, ast.Dict) else val.elts
                return len(elts) == 0
            if isinstance(val, ast.Constant) and val.value in (True, False, None, "", 0):
                return True
    return False


def _analyze_python_guard_ast(
    rel_path: str,
    base_src: str | None,
    head_src: str | None,
) -> list[str]:
    """AST 级对比同一 Python 守卫文件的 base 与 head，拦截删断言、掏空检查器、恒真断言与规则缩减。"""
    if base_src is not None and head_src is None:
        return [f"{rel_path}: 禁止删除整个守卫文件"]
    if base_src is None or head_src is None:
        return []

    try:
        base_tree = ast.parse(base_src, filename=f"base:{rel_path}")
        head_tree = ast.parse(head_src, filename=f"head:{rel_path}")
    except SyntaxError as exc:
        return [f"{rel_path}: 守卫文件语法错误 ({exc})"]

    violations: list[str] = []

    def _top_funcs(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
        return {
            node.name: node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

    def _top_constants(tree: ast.Module) -> dict[str, ast.AST]:
        consts: dict[str, ast.AST] = {}
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                consts[stmt.targets[0].id] = stmt.value
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                consts[stmt.target.id] = stmt.value
        return consts

    def _int_const(node: ast.AST | None) -> int | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
            return node.value
        return None

    def _ratchet_dict(node: ast.AST | None) -> dict[str, int]:
        if not isinstance(node, ast.Dict):
            return {}
        out: dict[str, int] = {}
        for k, v in zip(node.keys, node.values):
            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                iv = _int_const(v)
                if iv is not None:
                    out[k.value] = iv
        return out

    def _string_set_const(node: ast.AST | None) -> set[str] | None:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("frozenset", "set"):
            if node.args and isinstance(node.args[0], (ast.Set, ast.List, ast.Tuple)):
                elts = node.args[0].elts
                if all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in elts):
                    return {str(e.value) for e in elts}  # type: ignore[union-attr]
        elif isinstance(node, (ast.Set, ast.Tuple, ast.List)):
            if all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts):
                return {str(e.value) for e in node.elts}  # type: ignore[union-attr]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "," in node.value:
            return {tok.strip() for tok in node.value.split(",") if tok.strip()}
        return None

    def _count_real_assertions(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
        count = 0
        for node in ast.walk(fn):
            if isinstance(node, ast.Assert):
                if not _is_tautology_assert_expr(node.test):
                    count += 1
            elif isinstance(node, ast.Call):
                call_src = ast.unparse(node.func)
                if call_src in ("pytest.raises", "pytest.fail"):
                    count += 1
        return count

    def _check_test_weakening(
        base_fn: ast.FunctionDef | ast.AsyncFunctionDef,
        head_fn: ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> list[str]:
        reasons: list[str] = []
        for dec in head_fn.decorator_list:
            dec_src = ast.unparse(dec)
            if any(tok in dec_src for tok in ("mark.skip", "mark.skipif", "mark.xfail")):
                reasons.append(f"{rel_path}: `{head_fn.name}` 新增跳过装饰器 `{dec_src}`")

        stmts = _strip_docstring(list(head_fn.body))
        if not stmts or isinstance(stmts[0], ast.Pass):
            reasons.append(f"{rel_path}: `{head_fn.name}` 为空实现或仅 pass")
        elif isinstance(stmts[0], ast.Expr) and isinstance(stmts[0].value, ast.Constant) and stmts[0].value.value is Ellipsis:
            reasons.append(f"{rel_path}: `{head_fn.name}` 为空占位 `...`")

        # 检查函数顶层语句序列中的任意无条件 return（含第 2 行早退）
        for idx, st in enumerate(stmts):
            if isinstance(st, ast.Return) and idx < len(stmts):
                # 测试函数不应在顶层无条件 return（若后面还有代码则是死代码，在末尾也无意义）
                if idx < len(stmts) - 1 or _count_real_assertions(head_fn) == 0:
                    reasons.append(f"{rel_path}: `{head_fn.name}` 含无条件顶层 `return` 疑似绕过断言")
                    break

        for node in ast.walk(head_fn):
            if isinstance(node, ast.Assert) and _is_tautology_assert_expr(node.test):
                reasons.append(f"{rel_path}: `{head_fn.name}` 含恒真或短路恒真断言 `assert {ast.unparse(node.test)}`")
            elif isinstance(node, ast.If) and isinstance(node.test, ast.Constant) and node.test.value is False:
                reasons.append(f"{rel_path}: `{head_fn.name}` 含死分支 `if False:`")
            elif isinstance(node, ast.Call):
                call_src = ast.unparse(node.func)
                if call_src in ("pytest.skip", "skip"):
                    reasons.append(f"{rel_path}: `{head_fn.name}` 调用 `{call_src}(...)` 跳过守卫")

        base_asserts = _count_real_assertions(base_fn)
        head_asserts = _count_real_assertions(head_fn)
        if head_asserts < base_asserts or (base_asserts > 0 and head_asserts == 0):
            reasons.append(
                f"{rel_path}: `{head_fn.name}` 有效断言数减少（{base_asserts} -> {head_asserts}）"
            )
        return reasons

    base_funcs = _top_funcs(base_tree)
    head_funcs = _top_funcs(head_tree)
    for name, bfn in sorted(base_funcs.items()):
        hfn = head_funcs.get(name)
        if name.startswith("test_"):
            if hfn is None:
                violations.append(f"{rel_path}: 删除已有守卫用例 `{name}`")
            else:
                violations.extend(_check_test_weakening(bfn, hfn))
        elif name.startswith(("find_", "check_")):
            if hfn is not None and not _is_trivial_helper_body(bfn) and _is_trivial_helper_body(hfn):
                violations.append(f"{rel_path}: 守卫检查函数 `{name}` 被掏空为恒定返回值")

    base_consts = _top_constants(base_tree)
    head_consts = _top_constants(head_tree)
    # 拦截模块顶层新增/修改的 `pytestmark = pytest.mark.skip(...)` 跳过整个守卫模块
    head_pytestmark = head_consts.get("pytestmark")
    if head_pytestmark is not None:
        mark_src = ast.unparse(head_pytestmark)
        if any(tok in mark_src for tok in ("mark.skip", "mark.skipif", "mark.xfail")):
            violations.append(f"{rel_path}: 禁止通过模块顶层 `pytestmark` 跳过守卫模块（{mark_src[:80]}）")

    for cname, bnode in sorted(base_consts.items()):
        hnode = head_consts.get(cname)
        if cname.endswith("MAX_LINES"):
            bv, hv = _int_const(bnode), _int_const(hnode)
            if bv is not None and (hv is None or hv > bv):
                violations.append(f"{rel_path}: 禁止放宽上限常量 `{cname}`（{bv} -> {hv}）")
        elif "RATCHET" in cname:
            bd, hd = _ratchet_dict(bnode), _ratchet_dict(hnode)
            for target, old_cap in sorted(bd.items()):
                new_cap = hd.get(target)
                if new_cap is not None and new_cap > old_cap:
                    violations.append(f"{rel_path}: 禁止放宽行数棘轮 `{target}`（{old_cap} -> {new_cap}）")
            for target in sorted(set(hd) - set(bd)):
                violations.append(f"{rel_path}: 禁止向棘轮表 `{cname}` 新塞超限条目 `{target}`")
        elif cname.endswith(("EXEMPT", "ALLOWLIST")):
            bs, hs = _string_set_const(bnode), _string_set_const(hnode)
            if bs is not None and hs is not None:
                added = sorted(hs - bs)
                if added:
                    violations.append(f"{rel_path}: 禁止向豁免集 `{cname}` 新增豁免项 {added}")
        elif any(marker in cname for marker in _NON_SHRINK_CONST_MARKERS):
            bs, hs = _string_set_const(bnode), _string_set_const(hnode)
            if bs is not None:
                if hs is None:
                    violations.append(f"{rel_path}: 禁止删除守卫清单常量 `{cname}`")
                else:
                    removed = sorted(bs - hs)
                    if removed:
                        violations.append(f"{rel_path}: 禁止缩减守卫规则/目标清单 `{cname}`（删去 {removed}）")

    return violations


def find_guard_relaxations(
    unified_diff: str,
    *,
    base_files: dict[str, str] | None = None,
    head_files: dict[str, str] | None = None,
) -> list[str]:
    """扫描统一 diff（并可选结合 base/head Python 源码 AST），拦截一切削弱既有守卫的行为。"""
    violations: list[str] = []
    ast_checked_py: set[str] = set()

    # 1. 仅当 base 与 head 均真实加载（或确认被整文件删除）时才由 AST 接管，防坏 base_ref 静默 fail-open
    if base_files is not None or head_files is not None:
        bf = base_files or {}
        hf = head_files or {}
        for rel in sorted(set(bf) | set(hf)):
            if not (is_guard_file(rel) and rel.endswith(".py")):
                continue
            if rel in bf and rel in hf:
                ast_checked_py.add(rel)
                violations.extend(_analyze_python_guard_ast(rel, bf[rel], hf[rel]))
            elif rel in bf and rel not in hf:
                ast_checked_py.add(rel)
                violations.extend(_analyze_python_guard_ast(rel, bf[rel], None))

    # 2. 统一 diff 扫描（严格区分 header 与 hunk 正文，防 hunk 内 `+++`/`---` 劫持 cur_file）
    cur_file: str | None = None
    prev_a_file: str | None = None
    rename_from: str | None = None
    in_header = True
    just_opened_ts_test = False

    removed_py_tests: dict[str, set[str]] = {}
    added_py_tests: dict[str, set[str]] = {}
    removed_ts_tests: dict[str, set[str]] = {}
    added_ts_tests: dict[str, set[str]] = {}
    removed_ratchets: dict[tuple[str, str], int] = {}
    added_ratchets: dict[tuple[str, str], int] = {}
    removed_max_consts: dict[tuple[str, str], int] = {}
    added_max_consts: dict[tuple[str, str], int] = {}
    assert_delta: dict[str, int] = {}

    for line in unified_diff.splitlines():
        if line.startswith("diff --git "):
            cur_file = None
            prev_a_file = None
            rename_from = None
            in_header = True
            just_opened_ts_test = False
            continue
        if line.startswith("@@ "):
            in_header = False
            just_opened_ts_test = False
            continue

        if in_header:
            m_rf = _RENAME_FROM_RE.match(line)
            if m_rf:
                rename_from = _norm(m_rf.group(1))
                continue
            m_rt = _RENAME_TO_RE.match(line)
            if m_rt and rename_from is not None:
                rename_to = _norm(m_rt.group(1))
                if is_guard_file(rename_from) and not is_guard_file(rename_to):
                    violations.append(f"{rename_from}: 禁止将守卫文件重命名移出受保护路径 ({rename_to})")
                rename_from = None
                continue
            m_a = _DIFF_A_FILE_RE.match(line)
            if m_a:
                prev_a_file = _strip_diff_header_path(m_a.group(1), "a/")
                continue
            m_b = _DIFF_B_FILE_RE.match(line)
            if m_b:
                b_path = _strip_diff_header_path(m_b.group(1), "b/")
                in_header = False
                if b_path is None:
                    if prev_a_file and is_guard_file(prev_a_file) and prev_a_file not in ast_checked_py:
                        violations.append(f"{prev_a_file}: 禁止删除整个守卫文件")
                        cur_file = prev_a_file
                    else:
                        cur_file = None
                else:
                    cur_file = b_path
                continue
            continue

        if cur_file is None or not is_guard_file(cur_file) or cur_file in ast_checked_py:
            continue

        m_py_t = _PY_TEST_DEF_RE.match(line)
        if m_py_t:
            sign, name = m_py_t.groups()
            (removed_py_tests if sign == "-" else added_py_tests).setdefault(cur_file, set()).add(name)
        m_ts_t = _TS_TEST_DEF_RE.match(line)
        if m_ts_t:
            sign, title = m_ts_t.groups()
            (removed_ts_tests if sign == "-" else added_ts_tests).setdefault(cur_file, set()).add(title)

        if _ADDED_SKIP_RE.match(line):
            violations.append(f"{cur_file}: 禁止跳过既有守卫 `{line[1:].strip()[:80]}`")
        if _ADDED_TRIVIAL_BYPASS_RE.match(line):
            violations.append(f"{cur_file}: 禁止向守卫写入恒真断言或死分支 `{line[1:].strip()[:80]}`")
        if just_opened_ts_test and _TS_BARE_RETURN_RE.match(line):
            violations.append(f"{cur_file}: 禁止在 TS 守卫用例首行插入早退 `return;`")

        if _TS_TEST_OPEN_RE.match(line):
            just_opened_ts_test = True
        elif not line.startswith("-") and line[1:].strip():
            just_opened_ts_test = False

        if _REMOVED_ASSERT_RE.match(line):
            assert_delta[cur_file] = assert_delta.get(cur_file, 0) - 1
        elif _ADDED_ASSERT_RE.match(line):
            assert_delta[cur_file] = assert_delta.get(cur_file, 0) + 1

        m_rat = _RATCHET_LINE_RE.match(line)
        if m_rat:
            sign, target, cap_str = m_rat.groups()
            key = (cur_file, target)
            if sign == "-":
                removed_ratchets[key] = int(cap_str)
            else:
                added_ratchets[key] = int(cap_str)

        m_max = _MAX_LINES_CONST_RE.match(line)
        if m_max:
            sign, cname, val_str = m_max.groups()
            key = (cur_file, cname)
            if sign == "-":
                removed_max_consts[key] = int(val_str)
            else:
                added_max_consts[key] = int(val_str)

    for guard_f, rem in sorted(removed_py_tests.items()):
        for name in sorted(rem - added_py_tests.get(guard_f, set())):
            violations.append(f"{guard_f}: 删除已有守卫用例 `{name}`")
    for guard_f, rem in sorted(removed_ts_tests.items()):
        for title in sorted(rem - added_ts_tests.get(guard_f, set())):
            violations.append(f"{guard_f}: 删除已有守卫用例 `{title}`")

    for key, old_cap in sorted(removed_ratchets.items()):
        new_cap = added_ratchets.get(key)
        if new_cap is not None and new_cap > old_cap:
            guard_f, target = key
            violations.append(f"{guard_f}: 禁止放宽行数棘轮 `{target}`（{old_cap} -> {new_cap}）")
    for key in sorted(set(added_ratchets) - set(removed_ratchets)):
        guard_f, target = key
        violations.append(f"{guard_f}: 禁止向棘轮表新塞超限条目 `{target}`")

    for key, old_max in sorted(removed_max_consts.items()):
        new_max = added_max_consts.get(key)
        if new_max is not None and new_max > old_max:
            guard_f, cname = key
            violations.append(f"{guard_f}: 禁止放宽上限常量 `{cname}`（{old_max} -> {new_max}）")

    for guard_f, delta in sorted(assert_delta.items()):
        if delta < 0:
            violations.append(f"{guard_f}: 守卫断言净减少 {abs(delta)} 条（疑似削弱既有约束）")

    return sorted(set(violations))


def validate_pr_evidence(body: str) -> list[str]:
    """校验 PR 正文是否包含完整五段可审计证据（仅第 4 节放行裸 N/A；忽略代码块内 ## 标题）。"""
    cleaned = _HTML_COMMENT_RE.sub("", body or "")
    lines = cleaned.splitlines()

    headings: list[tuple[int, str]] = []
    fence_char: str | None = None
    fence_len = 0
    for idx, ln in enumerate(lines):
        stripped = ln.lstrip()
        m_fence = re.match(r"^(`{3,}|~{3,})(.*)$", stripped)
        if m_fence:
            marker, rest = m_fence.groups()
            if fence_char is None:
                fence_char, fence_len = marker[0], len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and not rest.strip():
                fence_char, fence_len = None, 0
            continue
        if fence_char is None and re.match(r"^##\s+", ln):
            headings.append((idx, ln.strip()))

    sections: dict[str, str] = {}
    for pos, (start_idx, heading_text) in enumerate(headings):
        end_idx = headings[pos + 1][0] if pos + 1 < len(headings) else len(lines)
        content = "\n".join(lines[start_idx + 1 : end_idx]).strip()
        for key, pat in REQUIRED_EVIDENCE_SECTIONS:
            if re.match(pat, heading_text, re.IGNORECASE):
                sections[key] = content

    errors: list[str] = []
    for key, pat in REQUIRED_EVIDENCE_SECTIONS:
        if key not in sections:
            errors.append(f"缺少必填章节 `{key}`（需匹配 `{pat}`）")
            continue
        sec_text = sections[key]
        meaningful = "\n".join(
            ln for ln in sec_text.splitlines() if ln.strip() and not re.match(r"^-\s*\[\s*\]\s*$", ln.strip())
        ).strip()
        is_bare_na = bool(_BARE_NA_RE.fullmatch(meaningful))
        if key == "wiring":
            if not is_bare_na and len(meaningful) < 4:
                errors.append(f"章节 `{key}` 内容为空或过短")
                continue
        else:
            if is_bare_na or len(meaningful) < 6:
                errors.append(f"章节 `{key}` 不得仅填裸 N/A 或为空，须写明实质内容/原因")
                continue
        if _PLACEHOLDER_RE.search(sec_text):
            errors.append(f"章节 `{key}` 包含未替换的占位符")

    if "source_scope" in sections:
        low = sections["source_scope"].lower()
        if "out of scope" not in low and "不碰" not in low and "不改" not in low:
            errors.append("章节 `source_scope` 需明确声明 `Out of Scope`（本次不碰什么）")

    if "risk_tier" in sections:
        if not re.search(r"\bT[0-3]\b", sections["risk_tier"]):
            errors.append("章节 `risk_tier` 需明确标出风险等级（T0 / T1 / T2 / T3）")

    if "verification" in sections:
        ver_text = sections["verification"]
        has_mutation_or_na = any(
            kw in ver_text.lower()
            for kw in ("变异", "mutation", "变红", "n/a")
        )
        if not has_mutation_or_na:
            errors.append("章节 `verification` 须附带变异/红路径自证记录（纯文档变更写明 `N/A` 原因）")

    return errors


@dataclass
class PolicyResult:
    ok: bool
    is_cloud: bool
    is_draft: bool
    risk_tier: str
    effective_label: str
    buckets: dict[str, list[str]]
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    escalate_local: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "is_cloud": self.is_cloud,
            "is_draft": self.is_draft,
            "risk_tier": self.risk_tier,
            "effective_label": self.effective_label,
            "buckets": self.buckets,
            "errors": self.errors,
            "warnings": self.warnings,
            "escalate_local": self.escalate_local,
        }


def is_base_sync_merge_commit(event: dict, *, base_ref: str = "main") -> bool:
    """判断 GitHub PR timeline 的 `committed` 事件是否为纯基线同步合入提交（不计入云端返修轮次）。

    仅接受真实多父提交（len(parents) >= 2）且消息前缀严格匹配 base_ref 合并格式，
    防止单父普通修复 commit 伪造提交消息逃逸 3 轮熔断计数。
    """
    if not isinstance(event, dict):
        return False
    parents = event.get("parents")
    if not isinstance(parents, list) or len(parents) < 2:
        return False
    ref = (base_ref or "main").strip()
    if not ref:
        return False
    first_line = str(event.get("message") or "").strip().splitlines()[0] if str(event.get("message") or "").strip() else ""
    return first_line.startswith(f"Merge branch '{ref}'") or first_line.startswith(
        f"Merge remote-tracking branch 'origin/{ref}'"
    )


def evaluate_pr_policy(
    *,
    changed_files: Iterable[str],
    additions: int,
    deletions: int,
    unified_diff: str,
    pr_body: str,
    author: str,
    head_ref: str,
    labels: Iterable[str],
    review_rounds: int = 0,
    is_draft: bool = False,
    base_guard_files: dict[str, str] | None = None,
    head_guard_files: dict[str, str] | None = None,
) -> PolicyResult:
    """核心纯函数：评估一个 PR 是否满足双轨分层治理规则。"""
    diff_paths = extract_paths_from_diff(unified_diff)
    files = sorted({_norm(p) for p in changed_files if _norm(p)} | diff_paths)
    label_set = {lb.strip().lower() for lb in labels}
    cloud = is_cloud_agent_pr(author, head_ref, label_set)
    human_takeover = "human-takeover" in label_set
    risk_tier, buckets = classify_pr_risk(files)

    errors: list[str] = []
    warnings: list[str] = []
    escalate_local = False

    # 1. 守卫只紧不松（云端不可豁免；本地需显式 allow-guard-relax）
    guard_violations = find_guard_relaxations(
        unified_diff,
        base_files=base_guard_files,
        head_files=head_guard_files,
    )
    if guard_violations:
        if cloud or "allow-guard-relax" not in label_set:
            errors.extend(guard_violations)
        else:
            warnings.append("已凭 allow-guard-relax 放行守卫变更，须人工精审")

    # 2. 若 T3 中仅命中「只紧不松的守卫追加」，有效风险降为 T2（仍须人工精审，不误杀经验沉淀 PR）
    hard_t3 = [p for p in buckets["T3"] if not is_guard_file(p)]
    guard_t3 = [p for p in buckets["T3"] if is_guard_file(p)]
    effective_tier = risk_tier
    if not hard_t3 and guard_t3 and not guard_violations:
        effective_tier = "T2"

    # 3. PR 五段证据校验：Draft PR 豁免硬拦（仅提醒），转正式 PR 后云端必拦
    evidence_errors = validate_pr_evidence(pr_body)
    if evidence_errors:
        if is_draft:
            warnings.extend(f"[Draft 豁免，转正式前须补齐] {e}" for e in evidence_errors)
        elif cloud and not human_takeover:
            errors.extend(evidence_errors)
        elif "enforce-evidence" in label_set:
            errors.extend(evidence_errors)
        else:
            warnings.extend(f"[证据包建议补齐] {e}" for e in evidence_errors)

    # 4. 云端异步代理专属红线（human-takeover 仅用于人工接管后解除规模/轮次死锁，绝不放行 T3 与守卫放宽）
    if cloud:
        if hard_t3 and "allow-t3-cloud" not in label_set:
            errors.append(
                "云端 PR 严禁修改 T3 禁区文件（须留本地 Antigravity 处理）："
                + ", ".join(hard_t3)
            )
        if not human_takeover:
            if buckets["T2"] and "stitch-approved" not in label_set:
                errors.append(
                    "云端 PR 触及 T2 高危路径，须先由人工贴 `stitch-approved` 标签："
                    + ", ".join(buckets["T2"])
                )

            max_files = REFACTOR_CLOUD_MAX_FILES if "scope:refactor" in label_set else DEFAULT_CLOUD_MAX_FILES
            max_lines = REFACTOR_CLOUD_MAX_LINES if "scope:refactor" in label_set else DEFAULT_CLOUD_MAX_LINES
            total_lines = additions + deletions
            if len(files) > max_files:
                errors.append(f"云端 PR 修改文件数超限：{len(files)} > {max_files}（重构专项需 `scope:refactor`）")
            if total_lines > max_lines:
                errors.append(f"云端 PR 总变更行数超限：{total_lines} > {max_lines}（重构专项需 `scope:refactor`）")

            touches_py = any(p.startswith("pipeline/") for p in files)
            touches_desktop = any(p.startswith("desktop/") for p in files)
            if touches_py and touches_desktop and "scope:cross-stack" not in label_set:
                errors.append("云端 PR 禁止单次混改 `pipeline/` 与 `desktop/`（跨端专项需 `scope:cross-stack`）")

            if review_rounds > MAX_CLOUD_REVIEW_ROUNDS:
                escalate_local = True
                errors.append(
                    f"云端 PR 有效迭代/打回轮次已达 {review_rounds} 轮（上限 {MAX_CLOUD_REVIEW_ROUNDS}），"
                    "触发熔断；请人工接管后贴 `human-takeover` 标签或关闭 PR 转本地处理"
                )
        else:
            warnings.append("已由人工贴 `human-takeover` 接管，解除云端规模/跨端/3 轮熔断限制（T3 与守卫红线仍有效）")

    return PolicyResult(
        ok=len(errors) == 0,
        is_cloud=cloud,
        is_draft=is_draft,
        risk_tier=effective_tier,
        effective_label=f"risk:{effective_tier}",
        buckets=buckets,
        errors=errors,
        warnings=warnings,
        escalate_local=escalate_local,
    )


def _load_python_mutations(repo_root: Path) -> list[dict]:
    mod_path = repo_root / "scripts" / "verify_mutations.py"
    if not mod_path.is_file():
        return []
    spec = importlib.util.spec_from_file_location("_ava_verify_mutations", mod_path)
    if spec is None or spec.loader is None:
        return []
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return list(getattr(mod, "MUTATIONS", []))


def _parse_desktop_mutations(repo_root: Path) -> list[dict[str, object]]:
    """优先用 Node 直接导入 `desktop/scripts/mutations.mjs` 获取精确变异元数据，无 Node 时回退只读解析。"""
    mjs = repo_root / "desktop" / "scripts" / "mutations.mjs"
    if not mjs.is_file():
        return []

    node_bin = shutil.which("node")
    if node_bin:
        js_probe = (
            "import { pathToFileURL } from 'node:url';"
            "const m = await import(pathToFileURL(process.argv[1]).href);"
            "const out = (m.MUTATIONS ?? []).map((x) => {"
            "  const edits = x.edits ?? [{ file: x.file, old: x.old }];"
            "  const files = [...new Set(edits.map((e) => e.file).filter(Boolean))];"
            "  const anchors = edits.map((e) => ({ file: e.file, old: String(e.old ?? '') }));"
            "  const targets = x.targets ?? [];"
            "  const hasE2e = targets.some((t) => Boolean(t && t.e2e));"
            "  const hasVitest = targets.some((t) => Boolean(t && t.vitest));"
            "  return { id: x.id, files, anchors, vitest_only: hasVitest && !hasE2e, has_vitest: hasVitest, has_e2e: hasE2e };"
            "});"
            "console.log(JSON.stringify(out));"
        )
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", js_probe, str(mjs)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == 0 and proc.stdout.strip():
            raw_list = json.loads(proc.stdout)
            entries: list[dict[str, object]] = []
            for item in raw_list:
                entries.append({
                    "id": str(item["id"]),
                    "files": sorted(f"desktop/{_norm(f)}" for f in item["files"]),
                    "anchors": [
                        {"file": f"desktop/{_norm(a['file'])}", "old": str(a["old"])}
                        for a in item["anchors"]
                        if a.get("file")
                    ],
                    "vitest_only": bool(item["vitest_only"]),
                    "has_vitest": bool(item["has_vitest"]),
                    "has_e2e": bool(item["has_e2e"]),
                })
            return entries

    text = mjs.read_text(encoding="utf-8")
    consts: dict[str, str] = {}
    for m in re.finditer(r'^const\s+([A-Z0-9_]+)\s*=\s*"([^"]+)"\s*;', text, re.MULTILINE):
        consts[m.group(1)] = m.group(2)
    body_idx = text.find("export const MUTATIONS")
    if body_idx < 0:
        return []
    body = text[body_idx:]
    entries = []
    starts = [m.start() for m in re.finditer(r'\{\s*id:\s*"([^"]+)"', body)]
    for idx, start in enumerate(starts):
        end = starts[idx + 1] if idx + 1 < len(starts) else len(body)
        chunk = body[start:end]
        m_id = re.search(r'id:\s*"([^"]+)"', chunk)
        if not m_id:
            continue
        files: set[str] = set()
        for m_f in re.finditer(r'\bfile:\s*(?:"([^"]+)"|([A-Z0-9_]+))', chunk):
            raw = m_f.group(1) or consts.get(m_f.group(2) or "", "")
            if raw:
                files.add(f"desktop/{_norm(raw)}")
        m_tgt = re.search(r"targets:\s*\[([^\]]*)\]", chunk)
        tgt_text = m_tgt.group(1) if m_tgt else ""
        has_e2e = bool(re.search(r"\b(?:real|e2e)\s*\(|e2e:", tgt_text))
        has_vitest = ("ALL" in tgt_text) or ("vitest:" in tgt_text)
        entries.append({
            "id": m_id.group(1),
            "files": sorted(files),
            "anchors": [],
            "vitest_only": has_vitest and not has_e2e,
            "has_vitest": has_vitest,
            "has_e2e": has_e2e,
        })
    return entries


def _extract_changed_line_ranges(unified_diff: str) -> dict[str, list[tuple[int, int]]]:
    """仅在 header 解析 `+++ b/`，收集每个文件改动后的新行号区间。"""
    ranges: dict[str, list[tuple[int, int]]] = {}
    cur_file: str | None = None
    in_header = True
    for line in unified_diff.splitlines():
        if line.startswith("diff --git "):
            cur_file = None
            in_header = True
            continue
        if in_header:
            m_b = _DIFF_B_FILE_RE.match(line)
            if m_b:
                cur_file = _strip_diff_header_path(m_b.group(1), "b/")
                in_header = False
                continue
        if line.startswith("@@ "):
            in_header = False
            if cur_file is None:
                continue
            m_h = _HUNK_NEW_START_RE.match(line)
            if m_h:
                start = int(m_h.group(1))
                span = int(m_h.group(2)) if m_h.group(2) is not None else 1
                ranges.setdefault(cur_file, []).append((start, start + max(span - 1, 0)))
    return ranges


def _anchor_distance(
    anchors: list[dict[str, str]],
    line_ranges: dict[str, list[tuple[int, int]]],
    repo_root: Path,
) -> int:
    """计算变异锚点到本次 diff 改动行区的最小行距。

    关键规则：若目标文件在本次改动列表中，且变异 `old` 锚点在 HEAD 中已找不到（`pos < 0`），
    说明 PR 直接改写或破坏了该护栏所在行，立即返回 `0`（最高优先级抽检）而非 `10**9`。
    """
    if not line_ranges or not anchors:
        return 10**9
    best = 10**9
    for anc in anchors:
        rel = anc.get("file", "")
        old = anc.get("old", "")
        if not rel or not old or rel not in line_ranges:
            continue
        p = repo_root / rel
        if not p.is_file():
            return -1
        text = p.read_text(encoding="utf-8", errors="replace")
        pos = text.find(old)
        if pos < 0:
            # 锚点被 PR 改写/破坏 -> 最高优先级（-1，严格排在所有完好锚点之前）
            return -1
        anc_start = text.count("\n", 0, pos) + 1
        anc_end = anc_start + old.count("\n")
        for r_start, r_end in line_ranges[rel]:
            if anc_start <= r_end and anc_end >= r_start:
                return 0
            dist = min(abs(anc_start - r_end), abs(r_start - anc_end))
            if dist < best:
                best = dist
    return best


def select_affected_mutations(
    changed_files: Iterable[str],
    repo_root: Path = REPO_ROOT,
    *,
    unified_diff: str = "",
) -> dict[str, list[str]]:
    """根据变更文件反查受影响的 Python 与 Desktop 变异条目，并按 diff 邻近度优先排序。"""
    changed = {_norm(p) for p in changed_files if _norm(p)} | extract_paths_from_diff(unified_diff)
    line_ranges = _extract_changed_line_ranges(unified_diff) if unified_diff else {}

    py_scored: list[tuple[int, int, str]] = []
    for idx, mut in enumerate(_load_python_mutations(repo_root)):
        anchors = [{"file": _norm(str(mut.get("file", ""))), "old": str(mut.get("old", ""))}]
        for extra in mut.get("also", ()):
            if isinstance(extra, dict) and extra.get("file"):
                anchors.append({"file": _norm(str(extra["file"])), "old": str(extra.get("old", ""))})
        targets = {a["file"] for a in anchors if a["file"]}
        if targets & changed:
            dist = _anchor_distance(anchors, line_ranges, repo_root)
            py_scored.append((dist, idx, str(mut["id"])))
    py_scored.sort()
    py_ids = [mid for _, _, mid in py_scored]

    desktop_vitest_scored: list[tuple[int, int, str]] = []
    desktop_e2e_or_hybrid_skipped: list[str] = []
    for idx, entry in enumerate(_parse_desktop_mutations(repo_root)):
        entry_files = set(entry["files"])  # type: ignore[arg-type]
        if entry_files & changed:
            if entry["vitest_only"]:
                dist = _anchor_distance(entry.get("anchors", []), line_ranges, repo_root)  # type: ignore[arg-type]
                desktop_vitest_scored.append((dist, idx, str(entry["id"])))
            else:
                desktop_e2e_or_hybrid_skipped.append(str(entry["id"]))
    desktop_vitest_scored.sort()
    desktop_vitest_ids = [mid for _, _, mid in desktop_vitest_scored]

    return {
        "python": py_ids,
        "desktop_vitest": desktop_vitest_ids,
        "desktop_e2e_skipped": desktop_e2e_or_hybrid_skipped,
    }


def check_mutation_report(
    kind: str,
    rows: list[dict[str, object]],
    expected_ids: Iterable[str],
) -> list[str]:
    """严格核验变异报告 JSON：缺失条目、锚点错、构建失败、中止轮或 SURVIVED 一律报错。"""
    exp = [x for x in expected_ids if x]
    if not exp:
        return []
    by_id = {str(r.get("id", "")): r for r in rows}
    errors: list[str] = []
    for mid in exp:
        row = by_id.get(mid)
        if row is None:
            errors.append(f"{kind}:{mid}: 报告中缺失该变异结果（疑似未执行）")
            continue
        if row.get("error"):
            errors.append(f"{kind}:{mid}: 变异执行错误 ({row['error']})")
            continue
        if kind == "desktop":
            verdict = str(row.get("verdict", ""))
            if verdict != "KILLED":
                errors.append(f"desktop:{mid}: 判定为 {verdict or 'UNKNOWN'}（仅 KILLED 算通过）")
        elif kind == "python":
            if row.get("interrupted"):
                errors.append(f"python:{mid}: 中止轮 ABORTED（不算杀死）")
            elif not int(row.get("failed", 0) or 0):
                errors.append(f"python:{mid}: 变异存活 SURVIVED（护栏未变红）")
        else:
            errors.append(f"未知变异报告类型: {kind}")
    return errors


def _load_guard_snapshots(
    changed: Iterable[str],
    *,
    base_ref: str | None,
    repo_root: Path,
) -> tuple[dict[str, str] | None, dict[str, str] | None]:
    """若提供有效 base_ref，读取涉及的 Python 守卫文件在 base_ref 与 HEAD 的源码供 AST 对比。

    若 base_ref 无法解析，返回 `(None, None)` 强制回退 diff 扫描，绝不静默 fail-open。
    """
    if not base_ref:
        return None, None
    guard_py = sorted({_norm(p) for p in changed if is_guard_file(p) and _norm(p).endswith(".py")})
    if not guard_py:
        return None, None

    verify = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if verify.returncode != 0:
        print(f"WARN: base_ref `{base_ref}` 不可解析，Python 守卫对比自动回退 diff 扫描", file=sys.stderr)
        return None, None

    base_map: dict[str, str] = {}
    head_map: dict[str, str] = {}
    for rel in guard_py:
        proc = subprocess.run(
            ["git", "show", f"{base_ref}:{rel}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == 0:
            base_map[rel] = proc.stdout
        head_p = repo_root / rel
        if head_p.is_file():
            head_map[rel] = head_p.read_text(encoding="utf-8", errors="replace")
    return base_map, head_map


def _parse_optional_nonneg_int(raw: str) -> int:
    """容错解析可选非负整数（空串按 0 处理，防 webhook 缺字段时 argparse exit 2 崩溃）。"""
    s = raw.strip()
    if s == "":
        return 0
    val = int(s)
    if val < 0:
        raise argparse.ArgumentTypeError(f"必须为非负整数，实得 {raw!r}")
    return val


def _read_lines_file(path: str | None) -> list[str]:
    if not path:
        return []
    return [ln.strip() for ln in Path(path).read_text(encoding="utf-8").splitlines() if ln.strip()]


def _cmd_check(args: argparse.Namespace) -> int:
    changed = _read_lines_file(args.files_from) + list(args.file or [])
    diff_text = Path(args.diff).read_text(encoding="utf-8", errors="replace") if args.diff else ""
    body_text = Path(args.pr_body).read_text(encoding="utf-8", errors="replace") if args.pr_body else ""
    labels = [x.strip() for x in (args.labels or "").split(",") if x.strip()]

    all_paths = set(changed) | extract_paths_from_diff(diff_text)
    base_guards, head_guards = _load_guard_snapshots(
        all_paths,
        base_ref=args.base_ref,
        repo_root=Path(args.repo_root),
    )

    res = evaluate_pr_policy(
        changed_files=changed,
        additions=args.additions,
        deletions=args.deletions,
        unified_diff=diff_text,
        pr_body=body_text,
        author=args.author,
        head_ref=args.head_ref,
        labels=labels,
        review_rounds=args.review_rounds,
        is_draft=args.is_draft,
        base_guard_files=base_guards,
        head_guard_files=head_guards,
    )
    payload = json.dumps(res.to_dict(), ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0 if res.ok else 1


def _cmd_select_mutations(args: argparse.Namespace) -> int:
    changed = _read_lines_file(args.files_from) + list(args.file or [])
    diff_text = Path(args.diff).read_text(encoding="utf-8", errors="replace") if args.diff else ""
    selected = select_affected_mutations(changed, Path(args.repo_root), unified_diff=diff_text)
    print(json.dumps(selected, ensure_ascii=False, indent=2))
    return 0


def _cmd_verify_mut_results(args: argparse.Namespace) -> int:
    report_path = Path(args.report)
    if not report_path.is_file():
        print(f"FAIL: 变异报告文件不存在: {report_path}", file=sys.stderr)
        return 1
    rows = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        print(f"FAIL: 变异报告格式异常（期望 JSON 数组）: {report_path}", file=sys.stderr)
        return 1
    errors = check_mutation_report(args.kind, rows, args.expect or [])
    if errors:
        print("变异点检未通过：\n" + "\n".join(f"  - {e}" for e in errors), file=sys.stderr)
        return 1
    print(f"OK: {args.kind} 变异点检全部 KILLED（{len(args.expect or [])} 条）")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="AVA PR 治理门禁与变异点检选择器")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="评估 PR 风险等级、云端红线、守卫防放宽与证据包")
    c.add_argument("--files-from", help="包含变更相对路径的文件（每行一个）")
    c.add_argument("--file", action="append", help="直接传入变更相对路径（可重复）")
    c.add_argument("--diff", help="unified diff 文件路径")
    c.add_argument("--pr-body", help="PR 正文文件路径")
    c.add_argument("--author", default="", help="PR 作者 login")
    c.add_argument("--head-ref", default="", help="PR 源分支名")
    c.add_argument("--labels", default="", help="逗号分隔的现有 PR 标签")
    c.add_argument("--additions", type=_parse_optional_nonneg_int, default=0, help="PR 新增行数")
    c.add_argument("--deletions", type=_parse_optional_nonneg_int, default=0, help="PR 删除行数")
    c.add_argument("--review-rounds", type=_parse_optional_nonneg_int, default=0, help="当前有效迭代/打回轮次")
    c.add_argument("--is-draft", action="store_true", help="是否为 Draft PR（豁免证据包硬拦）")
    c.add_argument("--base-ref", default="", help="可选：git 基准 ref（如 origin/main），启用 Python 守卫 AST 对比")
    c.add_argument("--repo-root", default=str(REPO_ROOT), help="仓库根目录")
    c.add_argument("--out", help="可选：写入 JSON 结果文件路径")
    c.set_defaults(func=_cmd_check)

    m = sub.add_parser("select-mutations", help="按变更文件反查受影响的变异条目 ID")
    m.add_argument("--files-from", help="包含变更相对路径的文件（每行一个）")
    m.add_argument("--file", action="append", help="直接传入变更相对路径（可重复）")
    m.add_argument("--diff", help="可选：unified diff 文件路径，用于按改动邻近度排序")
    m.add_argument("--repo-root", default=str(REPO_ROOT), help="仓库根目录")
    m.set_defaults(func=_cmd_select_mutations)

    v = sub.add_parser("verify-mut-results", help="严格校验变异报告 JSON（非 KILLED 一律返回非零）")
    v.add_argument("--kind", choices=("python", "desktop"), required=True)
    v.add_argument("--report", required=True, help="verify_mutations 产出的 JSON 路径")
    v.add_argument("--expect", nargs="+", required=True, help="必须全部 KILLED 的变异 ID")
    v.set_defaults(func=_cmd_verify_mut_results)

    args = p.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
