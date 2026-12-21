"""`bash` 工具词元级硬危险规则（建期 CLI 防绕过 + 引擎源码出网防护 + ADR-0030 词法加固）。

独立深模块承载词元级静态规则，保持 `status_card.py` 精简在行数棘轮内，同时让
`gate.py` 与 `status_card.py` 共用同一份标签常量与「禁本会话都批准」清单。
词法切分与混淆原语检测委托 `bash_lexer.py`，词元级 ADR-0030 危险规则与虚拟 CWD
路径归一化委托 `bash_danger_tokens.py`。
"""

from __future__ import annotations

from pathlib import Path
import posixpath
import re

from pipeline.agent.bash_danger_tokens import (
    AGENT_TAG,
    DELETE_TAG,
    FACTS_TAG,
    FORCE_TAG,
    FREEZE_TAG,
    GIT_HISTORY_TAG,
    GLOBAL_INSTALL_TAG,
    NETWORK_TAG,
    PRIVESC_TAG,
    SECRET_ACCESS_TAG,
    SHELL_OBFUSCATION_TAG,
    TICKETS_TAG,
    UNSEAL_TAG,
    advance_virtual_cwd,
    evaluate_node_danger_tags,
    evaluate_python_danger_tags,
    evaluate_python_module_tags,
    evaluate_redirection_tags,
    evaluate_ruby_danger_tags,
    evaluate_segment_danger_tags,
    init_virtual_cwd,
    resolve_candidate_paths,
)
from pipeline.agent.bash_lexer import (
    ShellToken,
    echo_pipe_payload,
    eval_has_indirection,
    extract_heredocs,
    extract_substitutions_with_kind,
    has_dynamic_command_indirection,
    is_obfuscated_command_word,
    node_inline_codes,
    node_runs_stdin,
    python_runs_stdin,
    ruby_inline_codes,
    ruby_runs_stdin,
    split_segments,
    strip_redirections,
    subshell_c_script,
)

# 建期 CLI 防绕过：在会话内经 bash 跑 `ava new` 会绕过人审卡、宿主侧栏刷新与对话迁移
EPISODE_CREATE_CLI_TAG = "[建期命令行] 建期请用 create_episode 工具或桌面端「＋ 新建一期」"

# 源码出网防护：`director.md` §3 要求 `pipeline/` 源码绝不出网；bash 读源码会直接把代码塞进 LLM 请求
SOURCE_READ_TAG = "[读取引擎源码] pipeline/ 源码不得出网"

# 命中这些标签一律逐条弹卡，绝不开放「本会话都批准」（同 [访问敏感凭据] / [网络外传/下载]）
NO_SESSION_ALLOW_BASH_TAGS: frozenset[str] = frozenset(
    {EPISODE_CREATE_CLI_TAG, SOURCE_READ_TAG, SHELL_OBFUSCATION_TAG}
)

_TAG_ORDER: tuple[str, ...] = (
    DELETE_TAG,
    GIT_HISTORY_TAG,
    PRIVESC_TAG,
    GLOBAL_INSTALL_TAG,
    NETWORK_TAG,
    SECRET_ACCESS_TAG,
    UNSEAL_TAG,
    FORCE_TAG,
    FREEZE_TAG,
    TICKETS_TAG,
    AGENT_TAG,
    FACTS_TAG,
    EPISODE_CREATE_CLI_TAG,
    SOURCE_READ_TAG,
    SHELL_OBFUSCATION_TAG,
)

_CREATE_SUBCMDS = frozenset({"new", "new-project", "attach-idea"})
_SHELL_KEYWORDS = frozenset({"then", "do", "else", "elif", "!", "{", "}", "if", "while", "until"})
_SUBSHELL_CMDS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)?)?$")
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_DATA_SUBPATH_RE = re.compile(r"(?:^|/)data/(?:episodes|library|_idea)(?:/|$)")
_AVA_ROOT_PREFIX_RE = re.compile(r"^(?:\$AVA_ROOT|\$\{AVA_ROOT\}|\$PWD|\$\{PWD\})/")
_AVA_ROOT_VARS = frozenset({"$AVA_ROOT", "${AVA_ROOT}"})
_CWD_ROOT_TOKENS = frozenset({".", "./", "$PWD", "${PWD}"})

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
_SUDO_VALUE_FLAGS = frozenset({"-u", "-g", "-C", "-p", "-h", "-r", "-t", "-U", "-D", "-R", "-T"})
_DOAS_VALUE_FLAGS = frozenset({"-u", "-C"})
_SU_VALUE_FLAGS = frozenset({"-s", "--shell", "-g", "--group", "-G", "--supp-group", "-w", "--whitelist-environment"})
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
_FIND_EXEC_FLAGS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_GIT_GLOBAL_VALUE_FLAGS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"})
_GIT_SOURCE_READ_SUBCMDS = frozenset({
    "show", "grep", "diff", "log", "cat-file", "blame", "annotate",
    "archive", "format-patch", "whatchanged", "ls-files", "ls-tree",
})


def _cd_target(rest: list[str]) -> str | None:
    j = 0
    while j < len(rest):
        a = rest[j]
        if a == "--":
            return rest[j + 1] if j + 1 < len(rest) else None
        if a.startswith("-") and a != "-":
            j += 1
            continue
        return a
    return None


def _unwrap_prefix(
    tokens: list[ShellToken],
) -> tuple[list[ShellToken], list[str], bool, bool, str | None]:
    """剥离前导关键词、赋值、包装命令（含 `sudo`/`env -C`）与 `uv [opts] run [flags]`。"""
    extra_scripts: list[str] = []
    saw_obfuscated = False
    saw_privesc = False
    temp_chdir: str | None = None
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        val = tok.val
        if val in _SHELL_KEYWORDS or _ASSIGN_RE.match(val):
            i += 1
            continue
        base = posixpath.basename(val)
        if base in ("nohup", "builtin"):
            if is_obfuscated_command_word(tok.raw):
                saw_obfuscated = True
            i += 1
            if i < n and tokens[i].val == "--":
                i += 1
            continue
        if base == "time":
            if is_obfuscated_command_word(tok.raw):
                saw_obfuscated = True
            i += 1
            while i < n and tokens[i].val in ("-p", "--"):
                is_end = tokens[i].val == "--"
                i += 1
                if is_end:
                    break
            continue
        if base in ("sudo", "doas"):
            if is_obfuscated_command_word(tok.raw):
                saw_obfuscated = True
            saw_privesc = True
            val_flags = _SUDO_VALUE_FLAGS if base == "sudo" else _DOAS_VALUE_FLAGS
            i += 1
            while i < n:
                a = tokens[i].val
                if a == "--":
                    i += 1
                    break
                if a in val_flags:
                    i += 2
                    continue
                if a.startswith("-") or (base == "sudo" and _ASSIGN_RE.match(a)):
                    i += 1
                    continue
                break
            continue
        if base == "su":
            if is_obfuscated_command_word(tok.raw):
                saw_obfuscated = True
            saw_privesc = True
            k = i + 1
            saw_user = False
            while k < n:
                a = tokens[k].val
                if a == "--":
                    k += 1
                    break
                if a in ("-c", "--command") and k + 1 < n:
                    extra_scripts.append(tokens[k + 1].val)
                    k += 2
                    continue
                if a.startswith("--command="):
                    extra_scripts.append(a.split("=", 1)[1])
                    k += 1
                    continue
                if a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
                    c_pos = a.find("c", 1)
                    if c_pos < len(a) - 1:
                        extra_scripts.append(a[c_pos + 1 :])
                        k += 1
                    elif k + 1 < n:
                        extra_scripts.append(tokens[k + 1].val)
                        k += 2
                    else:
                        k += 1
                    continue
                if a in _SU_VALUE_FLAGS:
                    k += 2
                    continue
                if a == "-" or a.startswith("-"):
                    k += 1
                    continue
                if not saw_user:
                    saw_user = True
                    k += 1
                    continue
                break
            i = k
            continue
        if base == "command":
            if is_obfuscated_command_word(tok.raw):
                saw_obfuscated = True
            i += 1
            while i < n:
                a = tokens[i].val
                if a == "--":
                    i += 1
                    break
                if a in ("-v", "-V"):
                    return [], extra_scripts, saw_obfuscated, saw_privesc, temp_chdir
                if a.startswith("-") and not a.startswith("--") and set(a[1:]) <= {"p"}:
                    i += 1
                    continue
                break
            continue
        if base == "exec":
            if is_obfuscated_command_word(tok.raw):
                saw_obfuscated = True
            i += 1
            while i < n:
                a = tokens[i].val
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
            if is_obfuscated_command_word(tok.raw):
                saw_obfuscated = True
            i += 1
            while i < n:
                a = tokens[i].val
                if a == "--":
                    i += 1
                    break
                if a == "-S" and i + 1 < n:
                    extra_scripts.append(tokens[i + 1].val)
                    i += 2
                    continue
                if a in ("-C", "--chdir") and i + 1 < n:
                    temp_chdir = tokens[i + 1].val
                    i += 2
                    continue
                if a.startswith("--chdir="):
                    temp_chdir = a.split("=", 1)[1]
                    i += 1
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
            if is_obfuscated_command_word(tok.raw):
                saw_obfuscated = True
            i += 1
            while i < n:
                a = tokens[i].val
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
                a = tokens[k].val
                if a == "run":
                    if is_obfuscated_command_word(tok.raw):
                        saw_obfuscated = True
                    i = k + 1
                    while i < n:
                        ra = tokens[i].val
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
            if k < n and tokens[k].val == "run":
                continue
            break
        break
    return tokens[i:], extra_scripts, saw_obfuscated, saw_privesc, temp_chdir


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


def _is_pipeline_norm_path(cleaned: str, *, had_slash: bool, allow_bare: bool) -> bool:
    if not cleaned or cleaned == ".":
        return False
    if _URL_SCHEME_RE.match(cleaned) or "://" in cleaned:
        return False
    if _DATA_SUBPATH_RE.search(cleaned):
        return False
    if cleaned == "pipeline":
        return allow_bare or had_slash
    if cleaned.startswith("pipeline/"):
        return not cleaned[len("pipeline/") :].startswith("__pycache__")
    if "/pipeline/" in cleaned:
        return not cleaned.split("/pipeline/", 1)[1].startswith("__pycache__")
    if cleaned.endswith("/pipeline") and (allow_bare or had_slash):
        return True
    return False


def _is_pipeline_path_token(
    tok: str, *, allow_bare: bool, rel_cwd: str = "", repo_cwd: str | None = None
) -> bool:
    cleaned, had_slash = _norm_token_path(tok)
    if _is_pipeline_norm_path(cleaned, had_slash=had_slash, allow_bare=allow_bare):
        return True
    if rel_cwd or repo_cwd is not None:
        cands, c_slash = resolve_candidate_paths(tok, rel_cwd, repo_cwd)
        for c in cands:
            if _is_pipeline_norm_path(c, had_slash=(c_slash or "/" in c), allow_bare=allow_bare):
                return True
    return False


def _is_explicit_repo_root(tok: str) -> bool:
    return tok.strip().strip("\"'").rstrip("/") in _AVA_ROOT_VARS


def _is_cwd_root(tok: str) -> bool:
    raw = tok.strip().strip("\"'")
    if raw in _CWD_ROOT_TOKENS:
        return True
    normed, _ = _norm_token_path(raw)
    return normed == "."


def _parse_grep_args(cmd: str, args: list[str]) -> tuple[list[str], bool]:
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
    return (pos if has_pattern_flag else pos[1:]), is_recursive


def _grep_hits_source(
    operands: list[str],
    is_recursive: bool,
    *,
    cwd_state: str,
    rel_cwd: str,
    repo_cwd: str | None,
    from_pipe: bool,
    has_stdin_redir: bool,
) -> bool:
    for op in operands:
        if _is_pipeline_path_token(op, allow_bare=True, rel_cwd=rel_cwd, repo_cwd=repo_cwd):
            return True
        if is_recursive and (_is_explicit_repo_root(op) or (cwd_state in ("repo", "pipeline") and _is_cwd_root(op))):
            return True
    if not operands and is_recursive and not from_pipe and not has_stdin_redir and cwd_state in ("repo", "pipeline"):
        return True
    return False


def _git_hits_source(args: list[str], *, cwd_state: str, rel_cwd: str, repo_cwd: str | None) -> bool:
    i = 0
    n = len(args)
    git_in_pipeline = cwd_state == "pipeline"
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            break
        if a == "-C" and i + 1 < n:
            if _is_pipeline_path_token(args[i + 1], allow_bare=True, rel_cwd=rel_cwd, repo_cwd=repo_cwd):
                git_in_pipeline = True
            i += 2
            continue
        if a.startswith("-C") and len(a) > 2:
            if _is_pipeline_path_token(a[2:], allow_bare=True, rel_cwd=rel_cwd, repo_cwd=repo_cwd):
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
            return True
        return any(
            _is_pipeline_path_token(op, allow_bare=True, rel_cwd=rel_cwd, repo_cwd=repo_cwd)
            or _is_explicit_repo_root(op)
            or _is_cwd_root(op)
            for op in operands
        )
    after_ddash = False
    for tok in sub_args:
        if tok == "--" and not after_ddash:
            after_ddash = True
            continue
        if not after_ddash and tok.startswith("-"):
            continue
        if _is_pipeline_path_token(tok, allow_bare=True, rel_cwd=rel_cwd, repo_cwd=repo_cwd):
            return True
        if ":" in tok and not _URL_SCHEME_RE.match(tok):
            if _is_pipeline_path_token(tok.split(":", 1)[1], allow_bare=True, rel_cwd=rel_cwd, repo_cwd=repo_cwd):
                return True
    return False


def _find_hits_source(args: list[str], *, cwd_state: str, rel_cwd: str, repo_cwd: str | None) -> bool:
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
    if any(_is_pipeline_path_token(r, allow_bare=True, rel_cwd=rel_cwd, repo_cwd=repo_cwd) for r in effective_roots):
        return True
    scans_py = False
    for j in range(i, len(args)):
        if args[j] in _FIND_NAME_FLAGS and j + 1 < len(args) and ".py" in args[j + 1]:
            scans_py = True
            break
        if any(args[j].startswith(f"{flag}=") and ".py" in args[j] for flag in _FIND_NAME_FLAGS):
            scans_py = True
            break
    if not scans_py:
        return False
    return any(
        _is_explicit_repo_root(r) or (cwd_state in ("repo", "pipeline") and _is_cwd_root(r))
        for r in effective_roots
    )


def _extract_find_exec_segments(tokens: list[ShellToken]) -> list[list[ShellToken]]:
    subs: list[list[ShellToken]] = []
    i = 0
    n = len(tokens)
    while i < n:
        if tokens[i].val in _FIND_EXEC_FLAGS:
            j = i + 1
            sub: list[ShellToken] = []
            while j < n and tokens[j].val not in (";", "+"):
                sub.append(tokens[j])
                j += 1
            if sub:
                subs.append(sub)
            i = j + 1
            continue
        i += 1
    return subs


def _check_python_code(code: str, *, rel_cwd: str, repo_cwd: str | None) -> set[str]:
    tags: set[str] = set()
    if _PY_CREATE_CALL_RE.search(code):
        tags.add(EPISODE_CREATE_CLI_TAG)
    if _PY_SOURCE_READ_RE.search(code):
        tags.add(SOURCE_READ_TAG)
    tags.update(evaluate_python_danger_tags(code, rel_cwd=rel_cwd, repo_cwd=repo_cwd))
    return tags


def _python_segment_tags(args: list[str], *, rel_cwd: str, repo_cwd: str | None) -> set[str]:
    tags: set[str] = set()
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == "-":
            return tags
        if a == "--":
            i += 1
            break
        if a.startswith("-") and not a.startswith("--") and len(a) > 1:
            consumed_next = False
            for idx_c, ch in enumerate(a[1:]):
                if ch == "m":
                    mod = a[idx_c + 2 :] if idx_c + 2 < len(a) else (args[i + 1] if i + 1 < n else "")
                    rest = args[i + 1 :] if idx_c + 2 < len(a) else args[i + 2 :]
                    if (mod == "pipeline.agent.cli" and rest and rest[0] in _CREATE_SUBCMDS) or mod == "pipeline.agent.idea_ops":
                        tags.add(EPISODE_CREATE_CLI_TAG)
                    if mod in _PY_INSPECT_MODS and any("pipeline" in tok for tok in rest):
                        tags.add(SOURCE_READ_TAG)
                    elif any(_is_pipeline_path_token(tok, allow_bare=False, rel_cwd=rel_cwd, repo_cwd=repo_cwd) for tok in rest):
                        tags.add(SOURCE_READ_TAG)
                    tags.update(evaluate_python_module_tags(mod, rest))
                    tags.update(
                        evaluate_segment_danger_tags(
                            "cat", rest, rel_cwd=rel_cwd, repo_cwd=repo_cwd, from_pipe=False, has_stdin_redir=False
                        )
                        & {SECRET_ACCESS_TAG}
                    )
                    return tags
                if ch == "c":
                    code = a[idx_c + 2 :] if idx_c + 2 < len(a) else (args[i + 1] if i + 1 < n else "")
                    return _check_python_code(code, rel_cwd=rel_cwd, repo_cwd=repo_cwd)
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
        if (norm.endswith("pipeline/agent/cli.py") and rest and rest[0] in _CREATE_SUBCMDS) or norm.endswith(
            "pipeline/agent/idea_ops.py"
        ):
            tags.add(EPISODE_CREATE_CLI_TAG)
        if norm.endswith("pipeline/review.py"):
            tags.update(evaluate_python_module_tags("pipeline.review", rest))
        elif norm.startswith("pipeline/") and norm.endswith(".py"):
            tags.update(evaluate_python_module_tags("pipeline." + Path(norm).stem, rest))
        if any(_is_pipeline_path_token(tok, allow_bare=False, rel_cwd=rel_cwd, repo_cwd=repo_cwd) for tok in rest):
            tags.add(SOURCE_READ_TAG)
        tags.update(
            evaluate_segment_danger_tags(
                "cat", [script, *rest], rel_cwd=rel_cwd, repo_cwd=repo_cwd, from_pipe=False, has_stdin_redir=False
            )
            & {SECRET_ACCESS_TAG}
        )
    return tags


def _has_proc_subst_input(toks: list[ShellToken], in_redirs: list[str]) -> bool:
    return any(t.raw.startswith("<(") for t in toks) or any(r.startswith("<(") for r in in_redirs)


def _step_cwd_cmd(
    base: str,
    target: str | None,
    *,
    rel_cwd: str,
    repo_cwd: str | None,
    cwd_state: str,
    prev_cwd: tuple[str, str | None, str] | None,
    cwd_stack: list[tuple[str, str | None, str]],
    init_cwd: tuple[str, str | None, str],
) -> tuple[str, str | None, str, tuple[str, str | None, str] | None]:
    """统一执行 `cd`（含 `cd -`）、`pushd`（含无参交换栈顶两项）与 `popd` 状态迁移。"""
    cur = (rel_cwd, repo_cwd, cwd_state)
    if base == "popd":
        nxt = cwd_stack.pop() if cwd_stack else init_cwd
        return nxt[0], nxt[1], nxt[2], prev_cwd
    if base == "cd":
        if target == "-":
            if prev_cwd is not None:
                return prev_cwd[0], prev_cwd[1], prev_cwd[2], cur
            return rel_cwd, repo_cwd, cwd_state, prev_cwd
        nr, np, ns = advance_virtual_cwd(rel_cwd, repo_cwd, target)
        return nr, np, ns, cur
    # pushd：无参交换当前目录与栈顶；有参压栈并切换
    if target is None:
        if cwd_stack:
            top = cwd_stack.pop()
            cwd_stack.append(cur)
            return top[0], top[1], top[2], prev_cwd
        return rel_cwd, repo_cwd, cwd_state, prev_cwd
    cwd_stack.append(cur)
    nr, np, ns = advance_virtual_cwd(rel_cwd, repo_cwd, target)
    return nr, np, ns, prev_cwd


def _header_interpreters(
    header_line: str, rel_cwd: str, repo_cwd: str | None, cwd_state: str
) -> tuple[bool, bool, bool, bool, str, str | None, str]:
    """判断 heredoc 所在命令行是否接入 shell / python / node / ruby 解释器，并跟踪行内前置 `cd`/`pushd`。"""
    has_shell = False
    has_python = False
    has_node = False
    has_ruby = False
    cur_rel, cur_repo, cur_state = rel_cwd, repo_cwd, cwd_state
    prev_cwd: tuple[str, str | None, str] | None = None
    cwd_stack: list[tuple[str, str | None, str]] = []
    init_cwd = (rel_cwd, repo_cwd, cwd_state)
    segments, _, _ = split_segments(header_line)
    for raw_seg, _, _ in segments:
        seg, _, _, _, _ = strip_redirections(raw_seg)
        core, _, _, _, temp_chdir = _unwrap_prefix(seg)
        if not core:
            continue
        base = posixpath.basename(core[0].val)
        if base in ("cd", "pushd", "popd"):
            cur_rel, cur_repo, cur_state, prev_cwd = _step_cwd_cmd(
                base,
                _cd_target([t.val for t in core[1:]]) if base != "popd" else None,
                rel_cwd=cur_rel,
                repo_cwd=cur_repo,
                cwd_state=cur_state,
                prev_cwd=prev_cwd,
                cwd_stack=cwd_stack,
                init_cwd=init_cwd,
            )
            continue
        eff_rel, eff_repo, eff_state = (
            advance_virtual_cwd(cur_rel, cur_repo, temp_chdir) if temp_chdir else (cur_rel, cur_repo, cur_state)
        )
        if base in _SUBSHELL_CMDS:
            has_shell = True
            cur_rel, cur_repo, cur_state = eff_rel, eff_repo, eff_state
        elif _PYTHON_BIN_RE.match(base):
            has_python = True
            cur_rel, cur_repo, cur_state = eff_rel, eff_repo, eff_state
        elif base == "node":
            has_node = True
            cur_rel, cur_repo, cur_state = eff_rel, eff_repo, eff_state
        elif base == "ruby":
            has_ruby = True
            cur_rel, cur_repo, cur_state = eff_rel, eff_repo, eff_state
    return has_shell, has_python, has_node, has_ruby, cur_rel, cur_repo, cur_state


def _scan_core_segment(
    core: list[ShellToken],
    *,
    tags: set[str],
    rel_cwd: str,
    repo_cwd: str | None,
    cwd_state: str,
    from_pipe: bool,
    has_stdin_redir: bool,
    in_redirs: list[str],
    herestrings: list[str],
    incoming_payload: str | None,
    depth: int,
) -> None:
    if not core:
        return
    head_tok = core[0]
    head = head_tok.val
    base = posixpath.basename(head)
    rest_toks = core[1:]
    rest = [t.val for t in rest_toks]

    if is_obfuscated_command_word(head_tok.raw) or has_dynamic_command_indirection(head):
        tags.add(SHELL_OBFUSCATION_TAG)

    if base in ("source", "."):
        if _has_proc_subst_input(rest_toks, in_redirs):
            tags.add(SHELL_OBFUSCATION_TAG)
        tags.update(
            evaluate_segment_danger_tags(
                "cat", rest, rel_cwd=rel_cwd, repo_cwd=repo_cwd, from_pipe=from_pipe, has_stdin_redir=has_stdin_redir
            )
            & {SECRET_ACCESS_TAG}
        )
        if any(_is_pipeline_path_token(tok, allow_bare=False, rel_cwd=rel_cwd, repo_cwd=repo_cwd) for tok in rest):
            tags.add(SOURCE_READ_TAG)
        return

    if base == "eval":
        eval_args = rest[1:] if rest and rest[0] == "--" else rest
        if eval_args:
            if eval_has_indirection(eval_args):
                tags.add(SHELL_OBFUSCATION_TAG)
            tags.update(
                _scan_command(
                    " ".join(eval_args),
                    _depth=depth + 1,
                    init_rel_cwd=rel_cwd,
                    init_repo_cwd=repo_cwd,
                    init_cwd_state=cwd_state,
                )
            )
        return

    if base in _SUBSHELL_CMDS:
        sub_script = subshell_c_script(rest)
        for nested in [*([] if sub_script is None else [sub_script]), *herestrings, *([] if not incoming_payload else [incoming_payload])]:
            tags.update(
                _scan_command(
                    nested,
                    _depth=depth + 1,
                    init_rel_cwd=rel_cwd,
                    init_repo_cwd=repo_cwd,
                    init_cwd_state=cwd_state,
                )
            )
        if (from_pipe and incoming_payload is None and not sub_script and not herestrings) or _has_proc_subst_input(
            rest_toks, in_redirs
        ):
            tags.add(SHELL_OBFUSCATION_TAG)
        if not sub_script:
            tags.update(
                evaluate_segment_danger_tags(
                    "cat", rest, rel_cwd=rel_cwd, repo_cwd=repo_cwd, from_pipe=from_pipe, has_stdin_redir=has_stdin_redir
                )
                & {SECRET_ACCESS_TAG}
            )
        return

    if base == "ava" and rest and rest[0] in _CREATE_SUBCMDS:
        tags.add(EPISODE_CREATE_CLI_TAG)
    head_norm, _ = _norm_token_path(head)
    if (head_norm.endswith("pipeline/agent/cli.py") and rest and rest[0] in _CREATE_SUBCMDS) or head_norm.endswith(
        "pipeline/agent/idea_ops.py"
    ):
        tags.add(EPISODE_CREATE_CLI_TAG)

    if _PYTHON_BIN_RE.match(base):
        tags.update(_python_segment_tags(rest, rel_cwd=rel_cwd, repo_cwd=repo_cwd))
        for code in [*herestrings, *([] if not incoming_payload else [incoming_payload])]:
            tags.update(_check_python_code(code, rel_cwd=rel_cwd, repo_cwd=repo_cwd))
        if (
            from_pipe and incoming_payload is None and not herestrings and python_runs_stdin(rest)
        ) or _has_proc_subst_input(rest_toks, in_redirs):
            tags.add(SHELL_OBFUSCATION_TAG)
        return

    if base == "node":
        for code in [*node_inline_codes(rest), *herestrings, *([] if not incoming_payload else [incoming_payload])]:
            tags.update(evaluate_node_danger_tags(code, rel_cwd=rel_cwd, repo_cwd=repo_cwd))
        if (
            from_pipe and incoming_payload is None and not herestrings and node_runs_stdin(rest)
        ) or _has_proc_subst_input(rest_toks, in_redirs):
            tags.add(SHELL_OBFUSCATION_TAG)
        tags.update(
            evaluate_segment_danger_tags(
                "cat", rest, rel_cwd=rel_cwd, repo_cwd=repo_cwd, from_pipe=from_pipe, has_stdin_redir=has_stdin_redir
            )
            & {SECRET_ACCESS_TAG}
        )
        return

    if base == "ruby":
        rb_codes, rb_reqs = ruby_inline_codes(rest)
        tags.update(evaluate_ruby_danger_tags("", rel_cwd=rel_cwd, repo_cwd=repo_cwd, requires=rb_reqs))
        for code in [*rb_codes, *herestrings, *([] if not incoming_payload else [incoming_payload])]:
            tags.update(evaluate_ruby_danger_tags(code, rel_cwd=rel_cwd, repo_cwd=repo_cwd))
        if (
            from_pipe and incoming_payload is None and not herestrings and ruby_runs_stdin(rest)
        ) or _has_proc_subst_input(rest_toks, in_redirs):
            tags.add(SHELL_OBFUSCATION_TAG)
        tags.update(
            evaluate_segment_danger_tags(
                "ruby", rest, rel_cwd=rel_cwd, repo_cwd=repo_cwd, from_pipe=from_pipe, has_stdin_redir=has_stdin_redir
            )
        )
        return

    if cwd_state == "pipeline" and (base in _PATH_READ_CMDS or base in _GREP_CMDS or base == "find"):
        tags.add(SOURCE_READ_TAG)

    if base == "git":
        if _git_hits_source(rest, cwd_state=cwd_state, rel_cwd=rel_cwd, repo_cwd=repo_cwd):
            tags.add(SOURCE_READ_TAG)
        tags.update(
            evaluate_segment_danger_tags(
                base, rest, rel_cwd=rel_cwd, repo_cwd=repo_cwd, from_pipe=from_pipe, has_stdin_redir=has_stdin_redir
            )
        )
        return

    if base == "find":
        if _find_hits_source(rest, cwd_state=cwd_state, rel_cwd=rel_cwd, repo_cwd=repo_cwd):
            tags.add(SOURCE_READ_TAG)
        tags.update(
            evaluate_segment_danger_tags(
                base, rest, rel_cwd=rel_cwd, repo_cwd=repo_cwd, from_pipe=from_pipe, has_stdin_redir=has_stdin_redir
            )
        )
        for sub_toks in _extract_find_exec_segments(rest_toks):
            sub_core, extra_s, sub_obf, sub_priv, sub_chdir = _unwrap_prefix(sub_toks)
            if sub_obf:
                tags.add(SHELL_OBFUSCATION_TAG)
            if sub_priv:
                tags.add(PRIVESC_TAG)
            eff_rel, eff_repo, eff_state = (
                advance_virtual_cwd(rel_cwd, repo_cwd, sub_chdir) if sub_chdir else (rel_cwd, repo_cwd, cwd_state)
            )
            for s in extra_s:
                tags.update(
                    _scan_command(s, _depth=depth + 1, init_rel_cwd=eff_rel, init_repo_cwd=eff_repo, init_cwd_state=eff_state)
                )
            _scan_core_segment(
                sub_core,
                tags=tags,
                rel_cwd=eff_rel,
                repo_cwd=eff_repo,
                cwd_state=eff_state,
                from_pipe=False,
                has_stdin_redir=False,
                in_redirs=[],
                herestrings=[],
                incoming_payload=None,
                depth=depth + 1,
            )
        return

    if base in _GREP_CMDS:
        operands, is_recursive = _parse_grep_args(base, rest)
        if _grep_hits_source(
            operands,
            is_recursive,
            cwd_state=cwd_state,
            rel_cwd=rel_cwd,
            repo_cwd=repo_cwd,
            from_pipe=from_pipe,
            has_stdin_redir=has_stdin_redir,
        ):
            tags.add(SOURCE_READ_TAG)
        tags.update(
            evaluate_segment_danger_tags(
                base,
                rest,
                rel_cwd=rel_cwd,
                repo_cwd=repo_cwd,
                from_pipe=from_pipe,
                has_stdin_redir=has_stdin_redir,
                grep_operands=(operands, is_recursive),
            )
        )
        return

    if base in _PATH_READ_CMDS:
        if any(_is_pipeline_path_token(tok, allow_bare=True, rel_cwd=rel_cwd, repo_cwd=repo_cwd) for tok in rest):
            tags.add(SOURCE_READ_TAG)
    elif base not in ("echo", "printf"):
        if any(_is_pipeline_path_token(tok, allow_bare=False, rel_cwd=rel_cwd, repo_cwd=repo_cwd) for tok in rest):
            tags.add(SOURCE_READ_TAG)

    tags.update(
        evaluate_segment_danger_tags(
            base, rest, rel_cwd=rel_cwd, repo_cwd=repo_cwd, from_pipe=from_pipe, has_stdin_redir=has_stdin_redir
        )
    )


def _scan_command(
    command: str,
    *,
    _depth: int = 0,
    init_rel_cwd: str = "",
    init_repo_cwd: str | None = "",
    init_cwd_state: str = "repo",
    init_from_pipe: bool = False,
) -> set[str]:
    """递归扫描命令及其子 shell / heredoc / herestring / 管道喂解释器，返回命中的所有硬危险标签集合。"""
    tags: set[str] = set()
    if not command.strip():
        return tags
    if _depth > 4:
        tags.add(SHELL_OBFUSCATION_TAG)
        return tags

    stripped_cmd, heredocs = extract_heredocs(command)
    for header_line, body in heredocs:
        has_shell, has_python, has_node, has_ruby, h_rel, h_repo, h_state = _header_interpreters(
            header_line, init_rel_cwd, init_repo_cwd, init_cwd_state
        )
        if has_shell:
            tags.update(
                _scan_command(
                    body, _depth=_depth + 1, init_rel_cwd=h_rel, init_repo_cwd=h_repo, init_cwd_state=h_state
                )
            )
        if has_python:
            tags.update(_check_python_code(body, rel_cwd=h_rel, repo_cwd=h_repo))
        if has_node:
            tags.update(evaluate_node_danger_tags(body, rel_cwd=h_rel, repo_cwd=h_repo))
        if has_ruby:
            tags.update(evaluate_ruby_danger_tags(body, rel_cwd=h_rel, repo_cwd=h_repo))

    rel_cwd = init_rel_cwd
    repo_cwd = init_repo_cwd
    cwd_state = init_cwd_state
    prev_cwd: tuple[str, str | None, str] | None = None
    init_cwd = (init_rel_cwd, init_repo_cwd, init_cwd_state)
    cwd_stack: list[tuple[str, str | None, str]] = []
    subshell_stack: list[tuple[str, str | None, str, tuple[str, str | None, str] | None]] = []
    pipe_payload: str | None = None

    segments, parse_error, has_ansi_c = split_segments(stripped_cmd)
    if parse_error or has_ansi_c:
        tags.add(SHELL_OBFUSCATION_TAG)

    for raw_seg, prev_sep, next_sep in segments:
        is_pipe_sep = prev_sep == "|"
        from_pipe = is_pipe_sep or init_from_pipe
        incoming_payload = pipe_payload if is_pipe_sep else None
        pipe_payload = None

        if len(raw_seg) == 1 and raw_seg[0].kind == "sep" and raw_seg[0].val == "(":
            subshell_stack.append((rel_cwd, repo_cwd, cwd_state, prev_cwd))
            continue
        if len(raw_seg) == 1 and raw_seg[0].kind == "sep" and raw_seg[0].val == ")":
            if subshell_stack:
                rel_cwd, repo_cwd, cwd_state, prev_cwd = subshell_stack.pop()
            continue

        seg, in_redirs, out_redirs, has_stdin_redir, herestrings = strip_redirections(raw_seg)
        core, extra_scripts, saw_obf, saw_privesc, temp_chdir = _unwrap_prefix(seg)
        if saw_obf:
            tags.add(SHELL_OBFUSCATION_TAG)
        if saw_privesc:
            tags.add(PRIVESC_TAG)

        eff_rel, eff_repo, eff_state = (
            advance_virtual_cwd(rel_cwd, repo_cwd, temp_chdir) if temp_chdir else (rel_cwd, repo_cwd, cwd_state)
        )

        # 按当前段实时虚拟目录扫描所有 `$(...)`、`<(...)`、`>(...)` 与反引号命令替换体
        for tok in raw_seg:
            if "$(" in tok.raw or "`" in tok.raw or "<(" in tok.raw or ">(" in tok.raw:
                for sub_cmd, is_out_proc in extract_substitutions_with_kind(tok.raw):
                    tags.update(
                        _scan_command(
                            sub_cmd,
                            _depth=_depth + 1,
                            init_rel_cwd=eff_rel,
                            init_repo_cwd=eff_repo,
                            init_cwd_state=eff_state,
                            init_from_pipe=is_out_proc,
                        )
                    )

        if any(_is_pipeline_path_token(t, allow_bare=False, rel_cwd=eff_rel, repo_cwd=eff_repo) for t in in_redirs + out_redirs):
            tags.add(SOURCE_READ_TAG)
        tags.update(evaluate_redirection_tags(in_redirs, out_redirs, rel_cwd=eff_rel, repo_cwd=eff_repo))

        for sub_script in extra_scripts:
            tags.update(
                _scan_command(
                    sub_script, _depth=_depth + 1, init_rel_cwd=eff_rel, init_repo_cwd=eff_repo, init_cwd_state=eff_state
                )
            )
        if not core:
            continue

        head = core[0].val
        base = posixpath.basename(head)
        rest = [t.val for t in core[1:]]

        if base in ("echo", "printf") and next_sep == "|":
            pipe_payload = echo_pipe_payload(base, core[1:])

        if base in ("cd", "pushd", "popd"):
            if is_obfuscated_command_word(core[0].raw) or (base != "popd" and has_dynamic_command_indirection(head)):
                tags.add(SHELL_OBFUSCATION_TAG)
            target = _cd_target(rest) if base != "popd" else None
            rel_cwd, repo_cwd, cwd_state, prev_cwd = _step_cwd_cmd(
                base,
                target,
                rel_cwd=rel_cwd,
                repo_cwd=repo_cwd,
                cwd_state=cwd_state,
                prev_cwd=prev_cwd,
                cwd_stack=cwd_stack,
                init_cwd=init_cwd,
            )
            if cwd_state == "pipeline" or (
                target and target != "-" and _is_pipeline_path_token(target, allow_bare=True, rel_cwd=rel_cwd, repo_cwd=repo_cwd)
            ):
                cwd_state = "pipeline"
                tags.add(SOURCE_READ_TAG)
            continue

        _scan_core_segment(
            core,
            tags=tags,
            rel_cwd=eff_rel,
            repo_cwd=eff_repo,
            cwd_state=eff_state,
            from_pipe=from_pipe,
            has_stdin_redir=has_stdin_redir,
            in_redirs=in_redirs,
            herestrings=herestrings,
            incoming_payload=incoming_payload,
            depth=_depth,
        )

    return tags


def extra_bash_danger_tags(
    command: str,
    *,
    stripped: str,
    is_freeze_write: bool,
    episode_dir: Path | str | None = None,
) -> list[str]:
    """返回词元级扫描命中的硬危险标签列表（供 `status_card.bash_danger_tags` 合并去重）。

    绝不因 `is_freeze_write` 抑制 `SOURCE_READ_TAG`：否则给读源码命令附加重定向会反向降级允许 `session_allow`。
    """
    _ = (stripped, is_freeze_write)
    init_rel, init_repo, init_state = init_virtual_cwd(episode_dir)
    hit = _scan_command(
        command,
        init_rel_cwd=init_rel,
        init_repo_cwd=init_repo,
        init_cwd_state=init_state,
    )
    return [tag for tag in _TAG_ORDER if tag in hit]
