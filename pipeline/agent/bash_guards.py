"""`bash` 工具新增硬危险规则（建期 CLI 防绕过 + 引擎源码出网防护）。

独立深模块承载新增静态规则，保持 `status_card.py` 精简在行数棘轮内，同时让
`gate.py` 与 `status_card.py` 共用同一份标签常量与「禁本会话都批准」清单。
基于 `shlex` 拆段与词法解包（支持引号、相对/变量路径、`uv run [flags]`、`sh -c`/`eval`、
`cd` 虚拟目录与 `python -c` 源码自省检测），避免脆弱原始字符串正则被轻松绕过。
"""

from __future__ import annotations

import posixpath
import re
import shlex

# 建期 CLI 防绕过：在会话内经 bash 跑 `ava new` 会绕过人审卡、宿主侧栏刷新与对话迁移
EPISODE_CREATE_CLI_TAG = "[建期命令行] 建期请用 create_episode 工具或桌面端「＋ 新建一期」"

# 源码出网防护：`director.md` §3 要求 `pipeline/` 源码绝不出网；bash 读源码会直接把代码塞进 LLM 请求
SOURCE_READ_TAG = "[读取引擎源码] pipeline/ 源码不得出网"

# 命中这两类标签一律逐条弹卡，绝不开放「本会话都批准」（同 [访问敏感凭据] / [网络外传/下载]）
NO_SESSION_ALLOW_BASH_TAGS: frozenset[str] = frozenset(
    {EPISODE_CREATE_CLI_TAG, SOURCE_READ_TAG}
)

_CREATE_SUBCMDS = frozenset({"new", "new-project", "attach-idea"})
_SHELL_KEYWORDS = frozenset({"then", "do", "else", "elif", "!"})
_SHELL_SEP_TOKENS = frozenset({";", "&", "|", "&&", "||", "\n"})
_WRAPPERS = frozenset({"nohup", "exec", "command", "time", "builtin"})
_SUBSHELL_CMDS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)?)?$")
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_DATA_SUBPATH_RE = re.compile(r"(?:^|/)data/(?:episodes|library|_idea)(?:/|$)")
_AVA_ROOT_PREFIX_RE = re.compile(r"^(?:\$AVA_ROOT|\$\{AVA_ROOT\})/")
_AVA_ROOT_EXACT = frozenset({"$AVA_ROOT", "${AVA_ROOT}", "$PWD", "${PWD}", ".", "./"})
_AMP_REDIR_RE = re.compile(r"(?:\d*>&\d+|\d+>\s*/dev/null)")
_REDIR_OP_ONLY = re.compile(r"^(?:\d*>>?|\d*<<?<?|&>>?)$")
_REDIR_WITH_TARGET = re.compile(r"^(?:\d*>>?|\d*<|&>>?)\S+")
_CMD_SUBST_BACKTICK = re.compile(r"`([^`\n]+)`")
_CMD_SUBST_DOLLAR = re.compile(r"\$\(([^()]+)\)")

_PY_CREATE_CALL_RE = re.compile(
    r"\b(?:create_new_episode|create_episode_dir_only|create_new_project|"
    r"attach_idea_cli|migrate_idea_session|migrate_idea_to_episode|tool_create_episode)\b"
)
_PY_SOURCE_READ_RE = re.compile(
    r"\binspect\.(?:getsource|getsourcelines|getfile|getsourcefile|findsource)\b"
    r"|\bpipeline(?:\.[A-Za-z0-9_]+)*\.__file__\b"
    r"|(?:\bpipeline\b[\s\S]*\.__file__)"
    r"|(?:['\"](?:[^'\"]*/)?pipeline(?:/[^'\"]*)?['\"])"
)

_UV_RUN_VALUE_FLAGS = frozenset({
    "--project", "--directory", "-C", "--python", "-p", "--with", "--with-editable",
    "--with-requirements", "--env-file", "--group", "--extra", "--package",
    "--index", "--default-index", "--cache-dir", "--python-preference", "--resolution",
})
_XARGS_VALUE_FLAGS = frozenset({"-n", "-L", "-P", "-I", "-J", "-E", "-d", "-s", "-a"})
_ENV_VALUE_FLAGS = frozenset({"-u", "--unset", "-C", "--chdir", "-P"})
_GREP_CMDS = frozenset({"grep", "egrep", "fgrep", "rg", "ag"})
_GREP_VALUE_FLAGS = frozenset({
    "-e", "--regexp", "-f", "--file", "-m", "--max-count", "-A", "-B", "-C",
    "--after-context", "--before-context", "--context", "-g", "--glob",
    "-t", "--type", "-T", "--type-not", "--include", "--exclude", "--exclude-dir",
    "--label", "--color", "--colour", "-d", "--directories", "-D", "--devices",
    "--binary-files", "-j", "--threads",
})
_PATH_READ_CMDS = frozenset({
    "cat", "head", "tail", "less", "more", "nl", "sed", "awk", "gawk", "mawk",
    "ls", "tree", "wc", "file", "stat", "bat", "xxd", "od", "strings", "base64",
    "cp", "mv", "tar", "zip", "diff", "du", "fd", "cd", "pushd", "readlink", "realpath",
})
_FIND_NAME_FLAGS = frozenset({"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex"})


def _split_segments(command: str) -> list[list[str]]:
    """按 shell 控制分隔符拆分子命令词列表（保留引号脱壳结果）。"""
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
    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok in ("(", ")"):
            if cur:
                segments.append(cur)
                cur = []
            segments.append([tok])
            continue
        if tok in _SHELL_SEP_TOKENS or (tok and set(tok) <= {";", "&", "|", "\n"}):
            if cur:
                segments.append(cur)
                cur = []
            continue
        cur.append(tok)
    if cur:
        segments.append(cur)
    return segments


def _strip_redirections(tokens: list[str]) -> tuple[list[str], list[str]]:
    """剥离重定向词，同时收集重定向目标路径（防止 `cat < pipeline/agent/cli.py` 借输入重定向绕过）。"""
    out: list[str] = []
    redir_targets: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if _REDIR_WITH_TARGET.match(tok):
            target = re.sub(r"^(?:\d*>>?|\d*<|&>>?)", "", tok)
            if target:
                redir_targets.append(target)
            i += 1
            continue
        if _REDIR_OP_ONLY.match(tok):
            if i + 1 < len(tokens):
                redir_targets.append(tokens[i + 1])
            i += 2
            continue
        out.append(tok)
        i += 1
    return out, redir_targets


def _unwrap_prefix(tokens: list[str]) -> tuple[list[str], list[str]]:
    """剥离前导关键词、环境变量赋值、包装命令与 `uv run [flags]`。返回 `(核心词列, 额外嵌套脚本)`。"""
    extra_scripts: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok in _SHELL_KEYWORDS or _ASSIGN_RE.match(tok):
            i += 1
            continue
        base = posixpath.basename(tok)
        if base in _WRAPPERS:
            i += 1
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
        if base == "uv" and i + 1 < n and tokens[i + 1] == "run":
            i += 2
            while i < n:
                a = tokens[i]
                if a == "--":
                    i += 1
                    break
                if a in _UV_RUN_VALUE_FLAGS:
                    i += 2
                    continue
                if a.startswith("-"):
                    i += 1
                    continue
                break
            continue
        break
    return tokens[i:], extra_scripts


def _norm_token_path(tok: str) -> str:
    raw = tok.strip()
    if raw.startswith("--") and "=" in raw:
        raw = raw.split("=", 1)[1].strip()
    raw = raw.strip("\"'")
    raw = _AVA_ROOT_PREFIX_RE.sub("", raw)
    while raw.startswith("./"):
        raw = raw[2:]
    return raw


def _is_pipeline_path_token(tok: str, *, allow_bare: bool) -> bool:
    """判断单个词元是否指向仓内 `pipeline` 源码目录/文件（排除 URL、__pycache__ 与 data/.../pipeline/）。"""
    cleaned = _norm_token_path(tok)
    if not cleaned:
        return False
    if _URL_SCHEME_RE.match(cleaned) or "://" in cleaned:
        return False
    if _DATA_SUBPATH_RE.search(cleaned):
        return False
    if cleaned == "pipeline":
        return allow_bare
    if cleaned.startswith("pipeline/"):
        rest = cleaned[len("pipeline/"):]
        return not rest.startswith("__pycache__")
    # 绝对路径或带目录前缀的 `.../pipeline` 或 `.../pipeline/...`（例如 `$AVA_ROOT/pipeline` 或 `/repo/pipeline/agent/cli.py`）
    if "/pipeline/" in cleaned:
        tail = cleaned.split("/pipeline/", 1)[1]
        return not tail.startswith("__pycache__")
    if cleaned.endswith("/pipeline") and allow_bare:
        return True
    if cleaned in ("$AVA_ROOT/pipeline", "${AVA_ROOT}/pipeline"):
        return True
    return False


def _grep_path_operands(args: list[str]) -> list[str]:
    """提取 grep/rg 命令的路径操作数（把首位置搜索模式与路径参数区分开，避免 `grep pipeline 01-topic.md` 误报）。"""
    has_pattern_flag = False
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
        if a in ("-e", "--regexp", "-f", "--file"):
            has_pattern_flag = True
            i += 2
            continue
        if a.startswith(("--regexp=", "--file=")):
            has_pattern_flag = True
            i += 1
            continue
        if a in _GREP_VALUE_FLAGS:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        pos.append(a)
        i += 1
    return pos if has_pattern_flag else pos[1:]


def _find_hits_source(args: list[str]) -> bool:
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
    return any(r.strip("\"'") in _AVA_ROOT_EXACT or _norm_token_path(r) == "" for r in effective_roots)


def _python_segment_hits(args: list[str]) -> tuple[bool, bool]:
    """解析 `python [opts] (-m mod | -c code | script.py) [args]`，返回 `(create_hit, source_read_hit)`。"""
    create_hit = False
    source_hit = False
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == "-m" and i + 1 < n:
            mod = args[i + 1]
            rest = args[i + 2 :]
            if mod == "pipeline.agent.cli" and rest and rest[0] in _CREATE_SUBCMDS:
                create_hit = True
            elif mod == "pipeline.agent.idea_ops":
                create_hit = True
            return create_hit, source_hit
        if a == "-c" and i + 1 < n:
            code = args[i + 1]
            if _PY_CREATE_CALL_RE.search(code):
                create_hit = True
            if _PY_SOURCE_READ_RE.search(code):
                source_hit = True
            return create_hit, source_hit
        if a in ("-W", "-X"):
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        # 脚本文件位
        norm = _norm_token_path(a)
        if norm.endswith("pipeline/agent/cli.py") and i + 1 < n and args[i + 1] in _CREATE_SUBCMDS:
            create_hit = True
        elif norm.endswith("pipeline/agent/idea_ops.py"):
            create_hit = True
        if _is_pipeline_path_token(a, allow_bare=False):
            source_hit = True
        return create_hit, source_hit
    return create_hit, source_hit


def _scan_command(command: str, *, _depth: int = 0) -> tuple[bool, bool]:
    """递归扫描命令及其子 shell / 命令替换，返回 `(create_cli_hit, source_read_hit)`。"""
    create_hit = False
    source_hit = False
    if _depth > 4 or not command.strip():
        return False, False

    # 递归扫描命令替换 `` `...` `` 与 `$(...)`
    for pat in (_CMD_SUBST_BACKTICK, _CMD_SUBST_DOLLAR):
        for m in pat.finditer(command):
            c_hit, s_hit = _scan_command(m.group(1), _depth=_depth + 1)
            create_hit = create_hit or c_hit
            source_hit = source_hit or s_hit

    in_pipeline_cwd = False
    cwd_stack: list[bool] = []
    subshell_stack: list[bool] = []

    for raw_seg in _split_segments(command):
        if raw_seg == ["("]:
            subshell_stack.append(in_pipeline_cwd)
            continue
        if raw_seg == [")"]:
            if subshell_stack:
                in_pipeline_cwd = subshell_stack.pop()
            continue

        seg, redir_targets = _strip_redirections(raw_seg)
        if any(_is_pipeline_path_token(t, allow_bare=False) for t in redir_targets):
            source_hit = True
        core, extra_scripts = _unwrap_prefix(seg)
        for sub_script in extra_scripts:
            c_hit, s_hit = _scan_command(sub_script, _depth=_depth + 1)
            create_hit = create_hit or c_hit
            source_hit = source_hit or s_hit
        if not core:
            continue

        head = core[0]
        base = posixpath.basename(head)
        rest = core[1:]

        # 1) 递归展开 `eval` / `sh -c` / `bash -lc`
        if base == "eval":
            eval_args = rest[1:] if rest and rest[0] == "--" else rest
            if eval_args:
                c_hit, s_hit = _scan_command(" ".join(eval_args), _depth=_depth + 1)
                create_hit = create_hit or c_hit
                source_hit = source_hit or s_hit
            continue
        if base in _SUBSHELL_CMDS:
            j = 0
            while j < len(rest):
                a = rest[j]
                if a == "--":
                    break
                if a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
                    idx = j + 1
                    if idx < len(rest) and rest[idx] == "--":
                        idx += 1
                    if idx < len(rest):
                        c_hit, s_hit = _scan_command(rest[idx], _depth=_depth + 1)
                        create_hit = create_hit or c_hit
                        source_hit = source_hit or s_hit
                    break
                j += 1

        # 2) 建期 CLI 判定：`ava new / new-project / attach-idea`
        if base == "ava" and rest and rest[0] in _CREATE_SUBCMDS:
            create_hit = True

        # 3) Python 入口判定（-m / -c / script.py）
        if _PYTHON_BIN_RE.match(base):
            c_hit, s_hit = _python_segment_hits(rest)
            create_hit = create_hit or c_hit
            source_hit = source_hit or s_hit
            continue

        # 4) 虚拟 cd / pushd / popd 追踪：切进 pipeline/ 目录即命中源码读取
        if base in ("cd", "pushd"):
            target = next((a for a in rest if not a.startswith("-")), "")
            if base == "pushd":
                cwd_stack.append(in_pipeline_cwd)
            if _is_pipeline_path_token(target, allow_bare=True):
                in_pipeline_cwd = True
                source_hit = True
            else:
                in_pipeline_cwd = False
            continue
        if base == "popd":
            in_pipeline_cwd = cwd_stack.pop() if cwd_stack else False
            continue

        # 5) 若虚拟工作目录已切入 pipeline/，后续任何文件读/列命令都命中源码读取
        if in_pipeline_cwd and (base in _PATH_READ_CMDS or base in _GREP_CMDS or base == "find"):
            source_hit = True

        # 6) 源码路径判定：grep/find 专用操作数提取 + 通用路径词检查
        if base == "find":
            if _find_hits_source(rest):
                source_hit = True
            continue
        if base in _GREP_CMDS:
            if any(_is_pipeline_path_token(op, allow_bare=True) for op in _grep_path_operands(rest)):
                source_hit = True
            continue
        if base in _PATH_READ_CMDS:
            if any(_is_pipeline_path_token(tok, allow_bare=True) for tok in rest):
                source_hit = True
            continue
        # 其余命令：仅对显式带斜杠的 `pipeline/...`（非 URL、非 data/.../pipeline/）报警
        if base not in ("echo", "printf", "git"):
            if any(_is_pipeline_path_token(tok, allow_bare=False) for tok in core):
                source_hit = True

    return create_hit, source_hit


def extra_bash_danger_tags(
    command: str,
    *,
    stripped: str,
    is_freeze_write: bool,
) -> list[str]:
    """返回新增两类硬危险标签列表（供 `status_card.bash_danger_tags` 追加）。

    绝不因 `is_freeze_write` 抑制 `SOURCE_READ_TAG`：否则给读源码命令附加重定向会反向降级允许 `session_allow`。
    """
    _ = (stripped, is_freeze_write)
    create_hit, source_hit = _scan_command(command)
    tags: list[str] = []
    if create_hit:
        tags.append(EPISODE_CREATE_CLI_TAG)
    if source_hit:
        tags.append(SOURCE_READ_TAG)
    return tags
