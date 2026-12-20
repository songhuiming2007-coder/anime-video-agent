"""`bash` 工具新增硬危险规则（建期 CLI 防绕过 + 引擎源码出网防护）。

独立深模块承载新增静态规则，保持 `status_card.py` 精简在行数棘轮内，同时让
`gate.py` 与 `status_card.py` 共用同一份标签常量与「禁本会话都批准」清单。
基于 `shlex` 拆段与词法解包（支持引号、路径 `normpath`、相对/变量路径、`uv [opts] run [flags]`、
`sh -c` 粘连选项、`eval`、`{ ...; }`、`command/exec` 包装、heredoc/herestring/管道喂解释器、
`git` 读源码子命令、虚拟 `cd` 目录与 `python -m/-c` 源码自省检测），避免绕过与误报。
"""

from __future__ import annotations

import posixpath
import re
import shlex
from pathlib import Path

# 建期 CLI 防绕过：在会话内经 bash 跑 `ava new` 会绕过人审卡、宿主侧栏刷新与对话迁移
EPISODE_CREATE_CLI_TAG = "[建期命令行] 建期请用 create_episode 工具或桌面端「＋ 新建一期」"

# 源码出网防护：`director.md` §3 要求 `pipeline/` 源码绝不出网；bash 读源码会直接把代码塞进 LLM 请求
SOURCE_READ_TAG = "[读取引擎源码] pipeline/ 源码不得出网"

# 命中这两类标签一律逐条弹卡，绝不开放「本会话都批准」（同 [访问敏感凭据] / [网络外传/下载]）
NO_SESSION_ALLOW_BASH_TAGS: frozenset[str] = frozenset(
    {EPISODE_CREATE_CLI_TAG, SOURCE_READ_TAG}
)

_CREATE_SUBCMDS = frozenset({"new", "new-project", "attach-idea"})
_SHELL_KEYWORDS = frozenset({"then", "do", "else", "elif", "!", "{", "}", "if", "while", "until"})
_SHELL_SEP_TOKENS = frozenset({";", "&", "|", "&&", "||", "\n"})
_SUBSHELL_CMDS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)?)?$")
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_DATA_SUBPATH_RE = re.compile(r"(?:^|/)data/(?:episodes|library|_idea)(?:/|$)")
_AVA_ROOT_PREFIX_RE = re.compile(r"^(?:\$AVA_ROOT|\$\{AVA_ROOT\}|\$PWD|\$\{PWD\})/")
_AVA_ROOT_VARS = frozenset({"$AVA_ROOT", "${AVA_ROOT}"})
_CWD_ROOT_TOKENS = frozenset({".", "./", "$PWD", "${PWD}"})
_AMP_REDIR_RE = re.compile(r"(?:\d*>&\d+|\d+>\s*/dev/null)")
_REDIR_OP_ONLY = re.compile(r"^(?:\d*>>?|\d*<|&>>?)$")
_REDIR_WITH_TARGET = re.compile(r"^(?:\d*>>?|\d*<|&>>?)\S+")
_CMD_SUBST_BACKTICK = re.compile(r"`([^`\n]+)`")
_CMD_SUBST_DOLLAR = re.compile(r"\$\(([^()]+)\)")

_PY_CREATE_CALL_RE = re.compile(
    r"\b(?:create_new_episode|create_episode_dir_only|create_new_project|"
    r"attach_idea_cli|migrate_idea_session|migrate_idea_to_episode|tool_create_episode)\b"
    r"|(?:\b(?:pipeline\.agent\.cli|pipeline\.agent\.idea_ops)\b[\s\S]*\b(?:main|run_module|run_path)\b)"
    r"|(?:\b(?:run_module|run_path)\s*\([^)]*['\"]pipeline\.agent\.(?:cli|idea_ops)['\"])"
    r"|(?:\bfrom\s+pipeline\.agent\s+import\s+[^;\n]*\bcli\b[\s\S]*\bcli\.main\s*\()"
    r"|(?:\b(?:subprocess|os\.system|os\.popen|os\.exec[a-z]*)\b[\s\S]*['\"]ava['\"][\s\S]*['\"](?:new|new-project|attach-idea)['\"])"
    r"|(?:['\"]ava\s+(?:new|new-project|attach-idea)\b)"
)
_PY_SOURCE_READ_RE = re.compile(
    r"\binspect\.(?:getsource|getsourcelines|getfile|getsourcefile|findsource)\b"
    r"|\bpipeline(?:\.[A-Za-z0-9_]+)*\.__file__\b"
    r"|(?:\bpipeline\b[\s\S]*\.__file__)"
    r"|(?:['\"](?:[^'\"]*/)?pipeline(?:/[^'\"]*)?['\"])"
)
_PY_INSPECT_MODS = frozenset({"pydoc", "inspect", "dis", "ast", "tokenize"})

_UV_VALUE_FLAGS = frozenset({
    "--project", "--directory", "-C", "--python", "-p", "--with", "--with-editable",
    "--with-requirements", "--env-file", "--group", "--extra", "--package",
    "--index", "--default-index", "--cache-dir", "--config-file", "--color",
    "--python-preference", "--resolution", "--link-mode",
})
_XARGS_VALUE_FLAGS = frozenset({"-n", "-L", "-P", "-I", "-J", "-E", "-d", "-s", "-a"})
_ENV_VALUE_FLAGS = frozenset({"-u", "--unset", "-C", "--chdir", "-P"})
_GREP_CMDS = frozenset({"grep", "egrep", "fgrep", "rg", "ag"})
_GREP_LONG_VALUE_FLAGS = frozenset({
    "--regexp", "--file", "--max-count", "--after-context", "--before-context",
    "--context", "--glob", "--iglob", "--type", "--type-not", "--include",
    "--exclude", "--exclude-dir", "--label", "--color", "--colour",
    "--directories", "--devices", "--binary-files", "--threads", "--max-depth",
    "--encoding", "--replace", "--pre", "--pre-glob", "--sort", "--sortr",
})
_GREP_SHORT_VALUE_CHARS = frozenset({"m", "A", "B", "C", "g", "t", "T", "d", "D", "j", "M"})
_PATH_READ_CMDS = frozenset({
    "cat", "head", "tail", "less", "more", "nl", "sed", "awk", "gawk", "mawk",
    "ls", "tree", "wc", "file", "stat", "bat", "xxd", "od", "strings", "base64",
    "cp", "mv", "tar", "zip", "diff", "du", "fd", "cd", "pushd", "readlink", "realpath",
})
_FIND_NAME_FLAGS = frozenset({"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex"})
_GIT_GLOBAL_VALUE_FLAGS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"})
_GIT_SOURCE_READ_SUBCMDS = frozenset({
    "show", "grep", "diff", "log", "cat-file", "blame", "annotate",
    "archive", "format-patch", "whatchanged", "ls-files", "ls-tree",
})


def _unquoted_heredoc_ops(line: str) -> list[tuple[bool, str]]:
    """提取行内不在单/双引号中的 `<<` / `<<-` heredoc 操作符及去引号定界符（忽略 `<<<` 与引号字面量）。"""
    ops: list[tuple[bool, str]] = []
    in_single = False
    in_double = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "#" and (i == 0 or line[i - 1] in " \t;&|("):
            break
        if ch == "<" and i + 1 < n and line[i + 1] == "<":
            if i + 2 < n and line[i + 2] == "<":
                i += 3  # herestring `<<<`
                continue
            j = i + 2
            strip_tabs = j < n and line[j] == "-"
            if strip_tabs:
                j += 1
            while j < n and line[j] in " \t":
                j += 1
            delim_chars: list[str] = []
            q: str | None = None
            while j < n:
                c = line[j]
                if q is not None:
                    if c == "\\" and q == '"' and j + 1 < n:
                        delim_chars.append(line[j + 1])
                        j += 2
                        continue
                    if c == q:
                        q = None
                        j += 1
                        continue
                    delim_chars.append(c)
                    j += 1
                    continue
                if c in " \t;&|()<>":
                    break
                if c in ("'", '"'):
                    q = c
                    j += 1
                    continue
                if c == "\\" and j + 1 < n:
                    delim_chars.append(line[j + 1])
                    j += 2
                    continue
                delim_chars.append(c)
                j += 1
            delim = "".join(delim_chars)
            if delim:
                ops.append((strip_tabs, delim))
            i = j
            continue
        i += 1
    return ops


def _extract_heredocs(command: str) -> tuple[str, list[tuple[str, str]]]:
    """剥离已闭合 heredoc 正文（防引号干扰 shlex），并返回 `(header_line, body)` 供解释器检测。

    若未找到闭合定界符行，绝不吞掉后续命令行（保留在 `out_lines` 继续扫描），同时仍向解释器检查器提供正文副本。
    """
    lines = command.splitlines()
    out_lines: list[str] = []
    heredocs: list[tuple[str, str]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out_lines.append(line)
        ops = _unquoted_heredoc_ops(line)
        i += 1
        for strip_tabs, delim in ops:
            body_lines: list[str] = []
            j = i
            closed = False
            while j < len(lines):
                cand = lines[j].lstrip("\t") if strip_tabs else lines[j]
                if cand == delim:
                    j += 1
                    closed = True
                    break
                body_lines.append(lines[j])
                j += 1
            heredocs.append((line, "\n".join(body_lines)))
            if closed:
                i = j
    return "\n".join(out_lines), heredocs


def _split_segments(command: str) -> list[tuple[list[str], str, str]]:
    """按 shell 控制分隔符拆分子命令，返回 `(tokens, prev_sep, next_sep)`。"""
    normalized = _AMP_REDIR_RE.sub(" ", re.sub(r"\\\r?\n", "", command))
    try:
        lex = shlex.shlex(normalized, posix=True, punctuation_chars=";&|()\n")
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        lex.commenters = ""
        tokens = list(lex)
    except ValueError:
        tokens = []
        for line in normalized.splitlines():
            for part in re.split(r"(&&|\|\||[;&|()])", line):
                part = part.strip()
                if not part:
                    continue
                if part in _SHELL_SEP_TOKENS or part in ("(", ")"):
                    tokens.append(part)
                else:
                    tokens.extend(t.strip("\"'") for t in part.split())
            tokens.append("\n")

    raw_items: list[tuple[list[str], str]] = []
    cur: list[str] = []
    prev_sep = ""
    for tok in tokens:
        if tok in ("(", ")"):
            if cur:
                raw_items.append((cur, prev_sep))
                cur = []
                prev_sep = ""
            raw_items.append(([tok], ""))
            continue
        if tok in _SHELL_SEP_TOKENS or (tok and set(tok) <= {";", "&", "|", "\n"}):
            if cur:
                raw_items.append((cur, prev_sep))
                cur = []
            prev_sep = tok
            continue
        cur.append(tok)
    if cur:
        raw_items.append((cur, prev_sep))

    out: list[tuple[list[str], str, str]] = []
    for idx, (seg, p_sep) in enumerate(raw_items):
        n_sep = raw_items[idx + 1][1] if idx + 1 < len(raw_items) else ""
        out.append((seg, p_sep, n_sep))
    return out


def _strip_redirections(tokens: list[str]) -> tuple[list[str], list[str], bool, list[str]]:
    """剥离重定向词，返回 `(剩余词, 重定向目标路径, 是否有输入重定向, herestring 列表)`。"""
    out: list[str] = []
    redir_targets: list[str] = []
    herestrings: list[str] = []
    has_stdin_redir = False
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "<<<":
            has_stdin_redir = True
            if i + 1 < len(tokens):
                herestrings.append(tokens[i + 1])
            i += 2
            continue
        if tok.startswith("<<<") and len(tok) > 3:
            has_stdin_redir = True
            herestrings.append(tok[3:])
            i += 1
            continue
        if tok in ("<<", "<<-"):
            has_stdin_redir = True
            i += 2
            continue
        if tok.startswith("<<") and len(tok) > 2:
            has_stdin_redir = True
            i += 1
            continue
        if _REDIR_WITH_TARGET.match(tok):
            if "<" in tok and ">" not in tok.split("<", 1)[0]:
                has_stdin_redir = True
            target = re.sub(r"^(?:\d*>>?|\d*<|&>>?)", "", tok)
            if target:
                redir_targets.append(target)
            i += 1
            continue
        if _REDIR_OP_ONLY.match(tok):
            if "<" in tok:
                has_stdin_redir = True
            if i + 1 < len(tokens):
                redir_targets.append(tokens[i + 1])
            i += 2
            continue
        out.append(tok)
        i += 1
    return out, redir_targets, has_stdin_redir, herestrings


def _unwrap_prefix(tokens: list[str]) -> tuple[list[str], list[str]]:
    """剥离前导关键词、环境变量赋值、包装命令与 `uv [global-opts] run [flags]`。"""
    extra_scripts: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok in _SHELL_KEYWORDS or _ASSIGN_RE.match(tok):
            i += 1
            continue
        base = posixpath.basename(tok)
        if base in ("nohup", "builtin"):
            i += 1
            if i < n and tokens[i] == "--":
                i += 1
            continue
        if base == "time":
            i += 1
            while i < n and tokens[i] in ("-p", "--"):
                is_end = tokens[i] == "--"
                i += 1
                if is_end:
                    break
            continue
        if base == "command":
            i += 1
            while i < n:
                a = tokens[i]
                if a == "--":
                    i += 1
                    break
                if a in ("-v", "-V"):
                    return [], extra_scripts  # `command -v ava` 仅查询路径不执行
                if a.startswith("-") and not a.startswith("--") and set(a[1:]) <= {"p"}:
                    i += 1
                    continue
                break
            continue
        if base == "exec":
            i += 1
            while i < n:
                a = tokens[i]
                if a == "--":
                    i += 1
                    break
                if a == "-a":
                    i += 2
                    continue
                if a.startswith("-"):
                    i += 1
                    continue
                break
            continue
        if base == "env":
            i += 1
            while i < n:
                a = tokens[i]
                if a == "--":
                    i += 1
                    break
                if a == "-S" and i + 1 < n:
                    extra_scripts.append(tokens[i + 1])
                    i += 2
                    continue
                if a in _ENV_VALUE_FLAGS:
                    i += 2
                    continue
                if a.startswith("-") or _ASSIGN_RE.match(a):
                    i += 1
                    continue
                break
            continue
        if base == "xargs":
            i += 1
            while i < n:
                a = tokens[i]
                if a == "--":
                    i += 1
                    break
                if a in _XARGS_VALUE_FLAGS:
                    i += 2
                    continue
                if a.startswith("-"):
                    i += 1
                    continue
                break
            continue
        if base == "uv":
            k = i + 1
            while k < n:
                a = tokens[k]
                if a == "run":
                    i = k + 1
                    while i < n:
                        ra = tokens[i]
                        if ra == "--":
                            i += 1
                            break
                        if ra in _UV_VALUE_FLAGS:
                            i += 2
                            continue
                        if ra.startswith("-"):
                            i += 1
                            continue
                        break
                    break
                if a in _UV_VALUE_FLAGS:
                    k += 2
                    continue
                if a.startswith("-"):
                    k += 1
                    continue
                break
            else:
                break
            if k < n and tokens[k] == "run":
                continue
            break
        break
    return tokens[i:], extra_scripts


def _norm_token_path(tok: str) -> tuple[str, bool]:
    """归一化路径词元并做 `posixpath.normpath`（消除 `data/episodes/../../pipeline` 等回退绕过）。"""
    raw = tok.strip()
    if raw.startswith("--") and "=" in raw:
        raw = raw.split("=", 1)[1].strip()
    raw = raw.strip("\"'")
    if not raw:
        return "", False
    if _URL_SCHEME_RE.match(raw) or "://" in raw:
        return raw, False
    had_slash = "/" in raw
    raw = _AVA_ROOT_PREFIX_RE.sub("", raw)
    if not raw:
        return ".", had_slash
    normed = posixpath.normpath(raw)
    if normed.startswith("./"):
        normed = normed[2:]
    return normed, had_slash


def _is_pipeline_path_token(tok: str, *, allow_bare: bool) -> bool:
    """判断单个词元是否指向仓内 `pipeline` 源码目录/文件（先 `normpath`，排除 URL、__pycache__ 与 data/.../pipeline/）。"""
    cleaned, had_slash = _norm_token_path(tok)
    if not cleaned or cleaned == ".":
        return False
    if _URL_SCHEME_RE.match(cleaned) or "://" in cleaned:
        return False
    if _DATA_SUBPATH_RE.search(cleaned):
        return False
    if cleaned == "pipeline":
        return allow_bare or had_slash
    if cleaned.startswith("pipeline/"):
        rest = cleaned[len("pipeline/"):]
        return not rest.startswith("__pycache__")
    if "/pipeline/" in cleaned:
        tail = cleaned.split("/pipeline/", 1)[1]
        return not tail.startswith("__pycache__")
    if cleaned.endswith("/pipeline") and (allow_bare or had_slash):
        return True
    return False


def _is_explicit_repo_root(tok: str) -> bool:
    raw = tok.strip().strip("\"'").rstrip("/")
    return raw in _AVA_ROOT_VARS


def _is_cwd_root(tok: str) -> bool:
    raw = tok.strip().strip("\"'")
    if raw in _CWD_ROOT_TOKENS:
        return True
    normed, _ = _norm_token_path(raw)
    return normed == "."


def _parse_grep_args(cmd: str, args: list[str]) -> tuple[list[str], bool]:
    """解析 grep/rg/ag 参数，返回 `(路径操作数列表, 是否递归)`。支持 `--files`、粘连短参数 `-efrom-idea` 与捆绑短开关。"""
    has_pattern_flag = False
    is_recursive = cmd in ("rg", "ag")
    pos: list[str] = []
    after_ddash = False
    i = 0
    while i < len(args):
        a = args[i]
        if after_ddash:
            pos.append(a)
            i += 1
            continue
        if a == "--":
            after_ddash = True
            i += 1
            continue
        if a == "--files":
            has_pattern_flag = True
            i += 1
            continue
        if a in ("--recursive", "--dereference-recursive"):
            is_recursive = True
            i += 1
            continue
        if a in ("--regexp", "--file"):
            has_pattern_flag = True
            i += 2
            continue
        if a.startswith(("--regexp=", "--file=")):
            has_pattern_flag = True
            i += 1
            continue
        if a in _GREP_LONG_VALUE_FLAGS:
            i += 2
            continue
        if a.startswith("--"):
            i += 1
            continue
        if a.startswith("-") and len(a) > 1:
            short_val_chars = _GREP_SHORT_VALUE_CHARS | ({"E"} if cmd == "rg" else set())
            consumed_next = False
            for idx_c, ch in enumerate(a[1:]):
                if ch in ("e", "f"):
                    has_pattern_flag = True
                    if idx_c == len(a) - 2:
                        consumed_next = True
                    break
                if ch in short_val_chars:
                    if idx_c == len(a) - 2:
                        consumed_next = True
                    break
                if ch in ("r", "R"):
                    is_recursive = True
            i += 2 if consumed_next else 1
            continue
        pos.append(a)
        i += 1
    operands = pos if has_pattern_flag else pos[1:]
    return operands, is_recursive


def _grep_hits_source(
    cmd: str, args: list[str], *, cwd_state: str, from_pipe: bool, has_stdin_redir: bool
) -> bool:
    operands, is_recursive = _parse_grep_args(cmd, args)
    for op in operands:
        if _is_pipeline_path_token(op, allow_bare=True):
            return True
        if is_recursive and (_is_explicit_repo_root(op) or (cwd_state in ("repo", "pipeline") and _is_cwd_root(op))):
            return True
    if not operands and is_recursive and not from_pipe and not has_stdin_redir and cwd_state in ("repo", "pipeline"):
        return True
    return False


def _git_hits_source(args: list[str], *, cwd_state: str) -> bool:
    """检查 `git` 子命令是否读取 `pipeline/` 源码（`show`/`grep`/`diff`/`log`/`cat-file` 等），豁免 `commit`/`status` 等元数据操作。"""
    i = 0
    n = len(args)
    git_in_pipeline = cwd_state == "pipeline"
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            break
        if a == "-C" and i + 1 < n:
            if _is_pipeline_path_token(args[i + 1], allow_bare=True):
                git_in_pipeline = True
            i += 2
            continue
        if a.startswith("-C") and len(a) > 2:
            if _is_pipeline_path_token(a[2:], allow_bare=True):
                git_in_pipeline = True
            i += 1
            continue
        if a in _GIT_GLOBAL_VALUE_FLAGS:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        break
    if i >= n:
        return git_in_pipeline
    sub = args[i]
    sub_args = args[i + 1 :]
    if git_in_pipeline and sub in _GIT_SOURCE_READ_SUBCMDS:
        return True
    if sub not in _GIT_SOURCE_READ_SUBCMDS:
        return False
    if sub == "grep":
        operands, _ = _parse_grep_args("rg", sub_args)
        if not operands:
            return True  # `git grep <pat>` 无路径默认全仓检索（含 pipeline/）
        return any(
            _is_pipeline_path_token(op, allow_bare=True) or _is_explicit_repo_root(op) or _is_cwd_root(op)
            for op in operands
        )
    after_ddash = False
    for tok in sub_args:
        if tok == "--" and not after_ddash:
            after_ddash = True
            continue
        if not after_ddash and tok.startswith("-"):
            continue
        if _is_pipeline_path_token(tok, allow_bare=True):
            return True
        if ":" in tok and not _URL_SCHEME_RE.match(tok):
            rhs = tok.split(":", 1)[1]
            if _is_pipeline_path_token(rhs, allow_bare=True):
                return True
    return False


def _find_hits_source(args: list[str], *, cwd_state: str) -> bool:
    """检查 `find` 是否枚举 `pipeline` 目录或从仓根 / `.` / `$AVA_ROOT` 扫描 `*.py`。"""
    roots: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-H", "-L", "-P"):
            i += 1
            continue
        if a.startswith("-") or a in ("!", "(", ")"):
            break
        roots.append(a)
        i += 1
    effective_roots = roots or ["."]
    if any(_is_pipeline_path_token(r, allow_bare=True) for r in effective_roots):
        return True
    scans_py = False
    for j in range(i, len(args)):
        if args[j] in _FIND_NAME_FLAGS and j + 1 < len(args):
            if ".py" in args[j + 1]:
                scans_py = True
                break
        elif any(args[j].startswith(f"{flag}=") and ".py" in args[j] for flag in _FIND_NAME_FLAGS):
            scans_py = True
            break
    if not scans_py:
        return False
    return any(
        _is_explicit_repo_root(r) or (cwd_state in ("repo", "pipeline") and _is_cwd_root(r))
        for r in effective_roots
    )


def _check_python_code(code: str) -> tuple[bool, bool]:
    return bool(_PY_CREATE_CALL_RE.search(code)), bool(_PY_SOURCE_READ_RE.search(code))


def _python_segment_hits(args: list[str]) -> tuple[bool, bool]:
    """解析 `python [opts] (-m mod | -c code | script.py) [args]`，支持粘连 `-m`/`-c` 与捆绑短开关 `-um`。"""
    create_hit = False
    source_hit = False
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == "-":
            return create_hit, source_hit
        if a == "--":
            i += 1
            break
        if a.startswith("-") and not a.startswith("--") and len(a) > 1:
            consumed_next = False
            for idx_c, ch in enumerate(a[1:]):
                if ch == "m":
                    mod = a[idx_c + 2 :] if idx_c + 2 < len(a) else (args[i + 1] if i + 1 < n else "")
                    rest = args[i + 1 :] if idx_c + 2 < len(a) else args[i + 2 :]
                    if mod == "pipeline.agent.cli" and rest and rest[0] in _CREATE_SUBCMDS:
                        create_hit = True
                    elif mod == "pipeline.agent.idea_ops":
                        create_hit = True
                    if mod in _PY_INSPECT_MODS and any("pipeline" in tok for tok in rest):
                        source_hit = True
                    elif any(_is_pipeline_path_token(tok, allow_bare=False) for tok in rest):
                        source_hit = True
                    return create_hit, source_hit
                if ch == "c":
                    code = a[idx_c + 2 :] if idx_c + 2 < len(a) else (args[i + 1] if i + 1 < n else "")
                    return _check_python_code(code)
                if ch in ("W", "X"):
                    if idx_c == len(a) - 2:
                        consumed_next = True
                    break
            i += 2 if consumed_next else 1
            continue
        if a.startswith("--"):
            i += 1
            continue
        break
    if i < n:
        script = args[i]
        rest = args[i + 1 :]
        norm, _ = _norm_token_path(script)
        if norm.endswith("pipeline/agent/cli.py") and rest and rest[0] in _CREATE_SUBCMDS:
            create_hit = True
        elif norm.endswith("pipeline/agent/idea_ops.py"):
            create_hit = True
        # 直接运行 `python pipeline/check_script.py` 属于执行脚本，不判读源码；仅检查传给脚本的额外路径参数
        if any(_is_pipeline_path_token(tok, allow_bare=False) for tok in rest):
            source_hit = True
    return create_hit, source_hit


def _subshell_c_script(rest: list[str]) -> str | None:
    """提取 `sh/bash [-lc] <script>` 或粘连 `sh -c"<script>"` 的嵌套脚本。"""
    j = 0
    while j < len(rest):
        a = rest[j]
        if a == "--":
            return None
        if a in ("-o", "+o"):
            j += 2
            continue
        if a.startswith("--"):
            j += 1
            continue
        if a.startswith("-"):
            c_pos = a.find("c", 1)
            if c_pos != -1:
                attached = a[c_pos + 1 :]
                if attached:
                    return attached
                idx = j + 1
                if idx < len(rest) and rest[idx] == "--":
                    idx += 1
                return rest[idx] if idx < len(rest) else None
            j += 1
            continue
        break
    return None


def _echo_pipe_payload(base: str, rest: list[str]) -> str:
    idx = 0
    decode_escapes = base == "printf"
    if base == "echo":
        while idx < len(rest) and rest[idx].startswith("-") and set(rest[idx][1:]) <= {"n", "e", "E"}:
            if "e" in rest[idx]:
                decode_escapes = True
            idx += 1
    text = " ".join(rest[idx:])
    return text.replace("\\n", "\n").replace("\\t", "\t") if decode_escapes else text


def _header_interpreters(header_line: str) -> tuple[bool, bool]:
    """判断 heredoc 所在命令行是否接入 shell 或 python 解释器（避免 `cat <<EOF > 01-topic.md` 误报）。"""
    has_shell = False
    has_python = False
    for raw_seg, _, _ in _split_segments(header_line):
        seg, _, _, _ = _strip_redirections(raw_seg)
        core, _ = _unwrap_prefix(seg)
        if not core:
            continue
        base = posixpath.basename(core[0])
        if base in _SUBSHELL_CMDS:
            has_shell = True
        elif _PYTHON_BIN_RE.match(base):
            has_python = True
    return has_shell, has_python


def _scan_command(
    command: str, *, _depth: int = 0, init_cwd_state: str = "repo"
) -> tuple[bool, bool]:
    """递归扫描命令及其子 shell / heredoc / herestring / 管道喂解释器，返回 `(create_cli_hit, source_read_hit)`。"""
    create_hit = False
    source_hit = False
    if _depth > 4 or not command.strip():
        return False, False

    stripped_cmd, heredocs = _extract_heredocs(command)
    for header_line, body in heredocs:
        has_shell, has_python = _header_interpreters(header_line)
        if has_shell:
            c_hit, s_hit = _scan_command(body, _depth=_depth + 1, init_cwd_state=init_cwd_state)
            create_hit = create_hit or c_hit
            source_hit = source_hit or s_hit
        if has_python:
            c_hit, s_hit = _check_python_code(body)
            create_hit = create_hit or c_hit
            source_hit = source_hit or s_hit

    for pat in (_CMD_SUBST_BACKTICK, _CMD_SUBST_DOLLAR):
        for m in pat.finditer(stripped_cmd):
            c_hit, s_hit = _scan_command(m.group(1), _depth=_depth + 1, init_cwd_state=init_cwd_state)
            create_hit = create_hit or c_hit
            source_hit = source_hit or s_hit

    cwd_state = init_cwd_state
    cwd_stack: list[str] = []
    subshell_stack: list[str] = []
    pipe_payload: str | None = None

    for raw_seg, prev_sep, next_sep in _split_segments(stripped_cmd):
        from_pipe = prev_sep == "|"
        incoming_payload = pipe_payload if from_pipe else None
        pipe_payload = None

        if raw_seg == ["("]:
            subshell_stack.append(cwd_state)
            continue
        if raw_seg == [")"]:
            if subshell_stack:
                cwd_state = subshell_stack.pop()
            continue

        seg, redir_targets, has_stdin_redir, herestrings = _strip_redirections(raw_seg)
        if any(_is_pipeline_path_token(t, allow_bare=False) for t in redir_targets):
            source_hit = True
        core, extra_scripts = _unwrap_prefix(seg)
        for sub_script in extra_scripts:
            c_hit, s_hit = _scan_command(sub_script, _depth=_depth + 1, init_cwd_state=cwd_state)
            create_hit = create_hit or c_hit
            source_hit = source_hit or s_hit
        if not core:
            continue

        head = core[0]
        base = posixpath.basename(head)
        rest = core[1:]

        if base in ("echo", "printf") and next_sep == "|":
            pipe_payload = _echo_pipe_payload(base, rest)

        # 1) 递归展开 `eval` / `sh -c` / `bash <<< ...` / `echo ... | sh`
        if base == "eval":
            eval_args = rest[1:] if rest and rest[0] == "--" else rest
            if eval_args:
                c_hit, s_hit = _scan_command(" ".join(eval_args), _depth=_depth + 1, init_cwd_state=cwd_state)
                create_hit = create_hit or c_hit
                source_hit = source_hit or s_hit
            continue
        if base in _SUBSHELL_CMDS:
            sub_script = _subshell_c_script(rest)
            if sub_script:
                c_hit, s_hit = _scan_command(sub_script, _depth=_depth + 1, init_cwd_state=cwd_state)
                create_hit = create_hit or c_hit
                source_hit = source_hit or s_hit
            for hs in herestrings:
                c_hit, s_hit = _scan_command(hs, _depth=_depth + 1, init_cwd_state=cwd_state)
                create_hit = create_hit or c_hit
                source_hit = source_hit or s_hit
            if incoming_payload:
                c_hit, s_hit = _scan_command(incoming_payload, _depth=_depth + 1, init_cwd_state=cwd_state)
                create_hit = create_hit or c_hit
                source_hit = source_hit or s_hit
            continue

        # 2) 建期 CLI 判定：`ava new / new-project / attach-idea` 及直接执行 `cli.py` / `idea_ops.py`
        if base == "ava" and rest and rest[0] in _CREATE_SUBCMDS:
            create_hit = True
        head_norm, _ = _norm_token_path(head)
        if head_norm.endswith("pipeline/agent/cli.py") and rest and rest[0] in _CREATE_SUBCMDS:
            create_hit = True
        elif head_norm.endswith("pipeline/agent/idea_ops.py"):
            create_hit = True

        # 3) Python 入口判定（-m / -c / script.py / herestring / 管道喂 stdin）
        if _PYTHON_BIN_RE.match(base):
            c_hit, s_hit = _python_segment_hits(rest)
            create_hit = create_hit or c_hit
            source_hit = source_hit or s_hit
            for hs in herestrings:
                hc, hs_hit = _check_python_code(hs)
                create_hit = create_hit or hc
                source_hit = source_hit or hs_hit
            if incoming_payload:
                pc, ps = _check_python_code(incoming_payload)
                create_hit = create_hit or pc
                source_hit = source_hit or ps
            continue

        # 4) 虚拟 cd / pushd / popd 追踪：切进 pipeline/ 目录即命中源码读取
        if base in ("cd", "pushd"):
            target = next((a for a in rest if not a.startswith("-")), "")
            if base == "pushd":
                cwd_stack.append(cwd_state)
            if _is_pipeline_path_token(target, allow_bare=True):
                cwd_state = "pipeline"
                source_hit = True
            elif _is_explicit_repo_root(target) or (cwd_state == "repo" and _is_cwd_root(target)):
                cwd_state = "repo"
            else:
                cwd_state = "other"
            continue
        if base == "popd":
            cwd_state = cwd_stack.pop() if cwd_stack else init_cwd_state
            continue

        # 5) 若虚拟工作目录已切入 pipeline/，后续任何文件读/列命令都命中源码读取
        if cwd_state == "pipeline" and (base in _PATH_READ_CMDS or base in _GREP_CMDS or base == "find"):
            source_hit = True

        # 6) 源码路径判定：git / find / grep / 路径读命令 / 通用参数
        if base == "git":
            if _git_hits_source(rest, cwd_state=cwd_state):
                source_hit = True
            continue
        if base == "find":
            if _find_hits_source(rest, cwd_state=cwd_state):
                source_hit = True
            continue
        if base in _GREP_CMDS:
            if _grep_hits_source(
                base, rest, cwd_state=cwd_state, from_pipe=from_pipe, has_stdin_redir=has_stdin_redir
            ):
                source_hit = True
            continue
        if base in _PATH_READ_CMDS:
            if any(_is_pipeline_path_token(tok, allow_bare=True) for tok in rest):
                source_hit = True
            continue
        # 其余命令：仅检查参数 `rest` 中显式带斜杠的 `pipeline/...`（允许直接运行 `./pipeline/preflight.sh`）
        if base not in ("echo", "printf"):
            if any(_is_pipeline_path_token(tok, allow_bare=False) for tok in rest):
                source_hit = True

    return create_hit, source_hit


def extra_bash_danger_tags(
    command: str,
    *,
    stripped: str,
    is_freeze_write: bool,
    episode_dir: Path | str | None = None,
) -> list[str]:
    """返回新增两类硬危险标签列表（供 `status_card.bash_danger_tags` 追加）。

    绝不因 `is_freeze_write` 抑制 `SOURCE_READ_TAG`：否则给读源码命令附加重定向会反向降级允许 `session_allow`。
    """
    _ = (stripped, is_freeze_write)
    init_cwd = "repo" if episode_dir is None else "other"
    create_hit, source_hit = _scan_command(command, init_cwd_state=init_cwd)
    tags: list[str] = []
    if create_hit:
        tags.append(EPISODE_CREATE_CLI_TAG)
    if source_hit:
        tags.append(SOURCE_READ_TAG)
    return tags
