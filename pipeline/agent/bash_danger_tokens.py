"""双轨虚拟 CWD 路径归一化与词元级 ADR-0030 硬危险规则评估器。

纯标准库叶模块，供 `pipeline.agent.bash_guards` 调用，确保 `[删除]`、`[提权]`、
`[网络外传/下载]`、`[访问敏感凭据]`、`[写源码/配置]`、`[停机点解封物]`、`[事实库]` 等标签
全部在去引号与路径 `normpath` 后评估，不再受词中空引号、反斜杠、`cd config && ...` 或
相对路径回退绕过。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import posixpath
import re

# 与 status_card.py / gate.py 严格对齐的硬危险标签常量
DELETE_TAG = "[删除]"
GIT_HISTORY_TAG = "[git 改历史/推远端]"
PRIVESC_TAG = "[提权]"
GLOBAL_INSTALL_TAG = "[全局装依赖]"
NETWORK_TAG = "[网络外传/下载]"
SECRET_ACCESS_TAG = "[访问敏感凭据]"
UNSEAL_TAG = "[停机点解封物] 批准只能由人做"
FORCE_TAG = "[禁用 --force] 增量操作请用 --redo / --apply-patch"
FREEZE_TAG = "[写源码/配置] Code Freeze 范围"
TICKETS_TAG = "[写工单目录]"
AGENT_TAG = "[拉起 coding agent]"
FACTS_TAG = "[事实库] 绕过 fact_add / 抓取留档写入"
SHELL_OBFUSCATION_TAG = "[命令混淆/不可解析] 含逃逸/动态求值/异常引号，须人工逐条审阅"

_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_DATA_SUBPATH_RE = re.compile(r"(?:^|/)data/(?:episodes|library|_idea)(?:/|$)")
_AVA_ROOT_PREFIX_RE = re.compile(r"^(?:\$AVA_ROOT|\$\{AVA_ROOT\})/")
_PWD_PREFIX_RE = re.compile(r"^(?:\$PWD|\$\{PWD\})/")
_HOME_PREFIX_RE = re.compile(r"^(?:\$HOME|\$\{HOME\})(/|$)")
_DEV_NET_PATH_RE = re.compile(r"^/dev/(?:tcp|udp)/", re.IGNORECASE)

_NETWORK_CMDS = frozenset({
    "curl", "wget", "yt-dlp", "youtube-dl", "aria2c", "gallery-dl",
    "nc", "ncat", "netcat", "socat", "scp", "sftp", "ssh", "ftp", "telnet",
    "colab", "google-colab-cli", "colab_cli",
})
_DELETE_CMDS = frozenset({"rm", "rmdir", "unlink"})
_PRIVESC_CMDS = frozenset({"sudo", "su", "doas"})
_CODING_AGENT_CMDS = frozenset({"claude", "codex", "opencode", "pi", "aider", "gemini", "cursor-agent"})
_SECURITY_SECRET_SUBCMDS = frozenset({
    "find-generic-password", "find-internet-password", "dump-keychain", "export", "unlock-keychain",
})
_GIT_HISTORY_SUBCMDS = frozenset({"push", "reset", "rebase", "clean"})
_GIT_NETWORK_SUBCMDS = frozenset({"clone", "fetch", "pull", "push", "ls-remote"})
_GIT_WRITE_SUBCMDS = frozenset({"checkout", "restore", "mv", "apply"})
_GIT_GLOBAL_VALUE_FLAGS = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
})
_BREW_GLOBAL_SUBCMDS = frozenset({"install", "reinstall", "upgrade", "uninstall"})
_UV_GLOBAL_VALUE_FLAGS = frozenset({
    "--project", "--directory", "-C", "--python", "-p", "--cache-dir", "--config-file", "--color",
})
_SIMPLE_WRITE_CMDS = frozenset({"touch", "truncate", "mkdir", "rm", "rmdir", "unlink"})
_COPY_DEST_CMDS = frozenset({"cp", "ln", "install", "rsync"})
_COPY_VALUE_FLAGS = frozenset({"-t", "--target-directory", "-S", "--suffix", "-m", "-o", "-g", "-b", "--backup-dir"})
_SIMPLE_WRITE_VALUE_FLAGS = frozenset({"-t", "-r", "-d", "-s", "-m", "--size", "--reference", "--date", "--mode"})
_SED_VALUE_FLAGS = frozenset({"-e", "-f", "--expression", "--file"})
_AWK_VALUE_FLAGS = frozenset({"-F", "-v", "-f", "--field-separator", "--assign", "--file"})
_PERL_VALUE_FLAGS = frozenset({"-e", "-E", "-I", "-M", "-m", "-x"})
_CURL_OUT_FLAGS = frozenset({"-o", "--output"})
_WGET_OUT_FLAGS = frozenset({"-O", "--output-document"})
_FIND_SECRET_NAME_FLAGS = frozenset({"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex"})

_PY_NET_RE = re.compile(
    r"\b(?:urllib\.request|from\s+urllib\s+import\s+request|http\.client|from\s+http\s+import\s+client"
    r"|socket\.create_connection|requests\.(?:get|post|put|patch|delete|request|Session)"
    r"|httpx\.(?:get|post|put|patch|delete|request|Client|AsyncClient)|aiohttp\.ClientSession"
    r"|colab_cli(?:\.cli)?|urllib3)\b"
    r"|\bsocket\.socket\s*\("
)
_PY_SECRET_RE = re.compile(
    r"(?i)\b(?:pipeline\.agent\.auth|collect_stored_secret_values|_load_master_key)\b"
    r"|\.local\.json\b|cookies\.sqlite\b|browser-profile-firefox|DevToolsActivePort\b"
    r"|Application\s+Support/Google/Chrome|Login\s+Data\b|Library/Keychains"
    r"|application_default_credentials\.json\b"
    r"|(?:^|['\"/\s~])\.(?:ssh|aws|netrc)(?:/|['\"\s]|$)"
    r"|(?:^|['\"/\s])\.env(?:\.(?!example\b|sample\b|template\b)[A-Za-z0-9_.-]+)?(?=['\"\s]|$)"
    r"|config/[^'\"\s]*local"
)
_PY_WRITE_OP_RE = re.compile(
    r"\bopen\s*\([^)]*['\"][^'\"]*[wax+][^'\"]*['\"]"
    r"|\.(?:write_text|write_bytes|unlink|rmdir)\s*\("
    r"|\b(?:shutil\.(?:copy|copy2|copyfile|copytree|move|rmtree)|os\.(?:rename|replace|remove|unlink))\s*\("
)
_INLINE_FREEZE_PATH_RE = re.compile(r"['\"](?:[^'\"]*/)?(?:pipeline|config)(?:/[^'\"]*)?['\"]")
_INLINE_TICKETS_PATH_RE = re.compile(r"['\"](?:[^'\"]*/)?tickets(?:/[^'\"]*)?['\"]")
_PY_UNSEAL_PATH_RE = re.compile(r"02-diff\.patch|04-clips\.approved\.json|07-cover/selected")
_PY_FACTS_PATH_RE = re.compile(r"facts\.jsonl|fetch-log(?:/|['\"])")
_NODE_NET_RE = re.compile(
    r"\b(?:fetch\s*\(|https?\.(?:request|get)\s*\(|net\.(?:connect|createConnection)\s*\(|dgram\.createSocket\s*\()"
    r"|\brequire\s*\(\s*['\"](?:node:)?(?:https?|net|tls|dgram|dns)['\"]\s*\)"
    r"|\bimport\s*\(\s*['\"](?:node:)?(?:https?|net|tls|dgram|dns)['\"]\s*\)"
    r"|\bfrom\s+['\"](?:node:)?(?:https?|net|tls|dgram|dns)['\"]"
    r"|\b(?:axios|got|undici|node-fetch|superagent)\b"
)
_NODE_WRITE_OP_RE = re.compile(
    r"\b(?:writeFile(?:Sync)?|appendFile(?:Sync)?|createWriteStream|rename(?:Sync)?|copyFile(?:Sync)?|rm(?:Sync)?|unlink(?:Sync)?|truncate(?:Sync)?|cp(?:Sync)?)\s*\("
    r"|\bfs\.(?:promises\.)?open(?:Sync)?\s*\([^)]*['\"][^'\"]*[wax+][^'\"]*['\"]"
)
_RUBY_NET_RE = re.compile(
    r"\b(?:Net::HTTP|TCPSocket|UDPSocket|Socket\.(?:tcp|new|open)|URI\.open|OpenURI)\b"
    r"|\brequire\s*[\s(]['\"](?:net/http|open-uri|socket|resolv)['\"]"
)
_RUBY_NET_REQUIRES = frozenset({"net/http", "open-uri", "socket", "resolv"})
_RUBY_WRITE_OP_RE = re.compile(
    r"\b(?:File\.(?:write|binwrite|open|rename|delete|unlink|truncate)|IO\.write|FileUtils\.(?:cp|mv|rm|touch|install))\b"
)
_ENV_SAFE_SUFFIXES = (".example", ".sample", ".template")


def _norm_abs_or_rel(path_str: str) -> str:
    collapsed = re.sub(r"^/+", "/", path_str)
    normed = posixpath.normpath(collapsed)
    if normed == ".":
        return ""
    if normed.startswith("./"):
        return normed[2:]
    return normed


def _norm_home_path(tail: str) -> str:
    if not tail:
        return "~"
    normed = posixpath.normpath(tail)
    if normed == ".":
        return "~"
    if normed.startswith(".."):
        return normed
    return f"~/{normed}"


def _join_cwd(cwd: str, target: str) -> str:
    raw = target.strip().strip("\"'")
    if not raw:
        return "~"
    if raw in ("$AVA_ROOT", "${AVA_ROOT}"):
        return ""
    if _AVA_ROOT_PREFIX_RE.match(raw):
        return _norm_abs_or_rel(_AVA_ROOT_PREFIX_RE.sub("", raw))
    if raw in ("$HOME", "${HOME}", "~"):
        return "~"
    if _HOME_PREFIX_RE.match(raw):
        return _norm_home_path(_HOME_PREFIX_RE.sub("", raw).lstrip("/"))
    if raw.startswith("~/"):
        return _norm_home_path(raw[2:])
    if raw in ("$PWD", "${PWD}", ".", "./"):
        return cwd
    if _PWD_PREFIX_RE.match(raw):
        raw = _PWD_PREFIX_RE.sub("", raw)
    if raw.startswith("/"):
        return _norm_abs_or_rel(raw)
    if cwd == "~" or cwd.startswith("~/"):
        base = cwd[2:] if cwd.startswith("~/") else ""
        return _norm_home_path(posixpath.join(base, raw))
    if cwd:
        return _norm_abs_or_rel(posixpath.join(cwd, raw))
    return _norm_abs_or_rel(raw)


def _cwd_state_from_paths(rel_cwd: str, repo_cwd: str | None) -> str:
    for p in (rel_cwd, repo_cwd):
        if not p:
            continue
        if not _DATA_SUBPATH_RE.search(p) and (
            p == "pipeline" or p.startswith("pipeline/") or "/pipeline/" in p or p.endswith("/pipeline")
        ):
            return "pipeline"
    if repo_cwd == "":
        return "repo"
    return "other"


def init_virtual_cwd(episode_dir: Path | str | None) -> tuple[str, str | None, str]:
    """初始化双轨虚拟工作目录 `(rel_cwd, repo_cwd, cwd_state)`。"""
    if episode_dir is None:
        return "", "", "repo"
    ep_posix = Path(episode_dir).as_posix()
    m = re.search(r"(?:^|/)(data/episodes(?:/.*)?)$", ep_posix)
    if m:
        return "", _norm_abs_or_rel(m.group(1)), "other"
    return "", None, "other"


def advance_virtual_cwd(
    rel_cwd: str, repo_cwd: str | None, target: str | None
) -> tuple[str, str | None, str]:
    """按 `cd` / `pushd` 目标推进双轨虚拟工作目录。"""
    if target is None or not target.strip():
        return "~", "~", "other"
    raw = target.strip().strip("\"'")
    if raw in ("$AVA_ROOT", "${AVA_ROOT}") or _AVA_ROOT_PREFIX_RE.match(raw):
        next_path = _join_cwd("", raw)
        return next_path, next_path, _cwd_state_from_paths(next_path, next_path)
    if raw.startswith(("/", "~", "$HOME", "${HOME}")):
        next_path = _join_cwd("", raw)
        return next_path, next_path, _cwd_state_from_paths(next_path, next_path)
    new_rel = _join_cwd(rel_cwd, raw)
    new_repo = _join_cwd(repo_cwd, raw) if repo_cwd is not None else None
    return new_rel, new_repo, _cwd_state_from_paths(new_rel, new_repo)


def resolve_candidate_paths(tok: str, rel_cwd: str, repo_cwd: str | None) -> tuple[list[str], bool]:
    """将词元归一化为候选 POSIX 路径列表（含独立路径、相对 `rel_cwd` 与相对 `repo_cwd`）。"""
    raw = tok.strip()
    if raw.startswith("--") and "=" in raw:
        raw = raw.split("=", 1)[1].strip()
    raw = raw.strip("\"'")
    if not raw or _URL_SCHEME_RE.match(raw) or "://" in raw:
        return [], False
    had_slash = "/" in raw

    if raw in ("$AVA_ROOT", "${AVA_ROOT}"):
        return ["."], had_slash
    if _AVA_ROOT_PREFIX_RE.match(raw):
        p = _norm_abs_or_rel(_AVA_ROOT_PREFIX_RE.sub("", raw))
        return ([p] if p else ["."]), True
    if raw in ("$HOME", "${HOME}", "~"):
        return ["~"], had_slash
    if _HOME_PREFIX_RE.match(raw):
        return [_norm_home_path(_HOME_PREFIX_RE.sub("", raw).lstrip("/"))], True
    if raw.startswith("~/"):
        return [_norm_home_path(raw[2:])], True
    if raw.startswith("/"):
        return [_norm_abs_or_rel(raw)], True

    cands: list[str] = []
    eff_raw = _PWD_PREFIX_RE.sub("", raw) if _PWD_PREFIX_RE.match(raw) else raw
    rel_resolved = _join_cwd(rel_cwd, eff_raw)
    cands.append(rel_resolved or ".")
    if repo_cwd is not None:
        repo_resolved = _join_cwd(repo_cwd, eff_raw)
        if (repo_resolved or ".") not in cands:
            cands.append(repo_resolved or ".")
    if rel_cwd:
        bare = _norm_abs_or_rel(eff_raw)
        if bare and bare not in cands:
            cands.append(bare)
    return cands, had_slash


def _path_parts(path_str: str) -> list[str]:
    return [p for p in path_str.split("/") if p and p != "."]


def is_config_dir_root(norm_path: str) -> bool:
    if not norm_path or _DATA_SUBPATH_RE.search(norm_path):
        return False
    low = norm_path.rstrip("/").lower()
    return low == "config" or low.endswith("/config")


def is_freeze_path(norm_path: str) -> bool:
    if not norm_path or _DATA_SUBPATH_RE.search(norm_path):
        return False
    p = norm_path.rstrip("/")
    return (
        p in ("pipeline", "config")
        or p.startswith(("pipeline/", "config/"))
        or "/pipeline/" in p
        or "/config/" in p
        or p.endswith(("/pipeline", "/config"))
    )


def is_tickets_path(norm_path: str) -> bool:
    if not norm_path or _DATA_SUBPATH_RE.search(norm_path):
        return False
    p = norm_path.rstrip("/")
    return p == "tickets" or p.startswith("tickets/") or "/tickets/" in p or p.endswith("/tickets")


def is_unseal_path(norm_path: str) -> bool:
    if not norm_path:
        return False
    p = norm_path.rstrip("/")
    base = posixpath.basename(p)
    if base in ("02-diff.patch", "04-clips.approved.json"):
        return True
    return bool(re.search(r"(?:^|/)07-cover/selected", p))


def is_facts_path(norm_path: str) -> bool:
    if not norm_path:
        return False
    p = norm_path.rstrip("/")
    base = posixpath.basename(p)
    return (
        base in ("facts.jsonl", "sources.jsonl")
        or p == "fetch-log"
        or p.startswith("fetch-log/")
        or "/fetch-log/" in p
        or p.endswith("/fetch-log")
    )


def is_secret_path(norm_path: str) -> bool:
    if not norm_path or norm_path == ".":
        return False
    p = norm_path.rstrip("/")
    low = p.lower()
    parts = [x.lower() for x in _path_parts(p)]
    base = parts[-1] if parts else ""

    if base.endswith(".local.json") or any(x.endswith(".local.json") for x in parts):
        return True
    if base in (
        "cookies.sqlite", "devtoolsactiveport", "login data",
        "application_default_credentials.json", ".netrc",
    ):
        return True
    if base == ".env" or (base.startswith(".env.") and not base.endswith(_ENV_SAFE_SUFFIXES)):
        return True
    if any(
        x in ("browser-profile-firefox", ".ssh", ".aws", "cookies.sqlite", "devtoolsactiveport", "login data", ".netrc")
        for x in parts
    ):
        return True
    if "application support/google/chrome" in low or "library/keychains" in low:
        return True
    if not _DATA_SUBPATH_RE.search(p):
        cfg_tail: str | None = None
        if low.startswith("config/"):
            cfg_tail = low[len("config/") :]
        elif "/config/" in low:
            cfg_tail = low.split("/config/", 1)[1]
        if cfg_tail is not None:
            if "local" in cfg_tail:
                return True
            if any(ch in cfg_tail for ch in ("*", "?", "[", "$")) and not cfg_tail.endswith(".example.json"):
                return True
    return False


def _is_in_config_root(rel_cwd: str, repo_cwd: str | None) -> bool:
    return is_config_dir_root(rel_cwd) or (repo_cwd is not None and is_config_dir_root(repo_cwd))


def _is_in_freeze_dir(rel_cwd: str, repo_cwd: str | None) -> bool:
    return is_freeze_path(rel_cwd) or (repo_cwd is not None and is_freeze_path(repo_cwd))


def _is_in_tickets_dir(rel_cwd: str, repo_cwd: str | None) -> bool:
    return is_tickets_path(rel_cwd) or (repo_cwd is not None and is_tickets_path(repo_cwd))


def _is_in_facts_dir(rel_cwd: str, repo_cwd: str | None) -> bool:
    return is_facts_path(rel_cwd) or (repo_cwd is not None and is_facts_path(repo_cwd))


def _inline_path_hit(code: str, pat: re.Pattern[str], pred: Callable[[str], bool]) -> bool:
    for m in pat.finditer(code):
        if pred(_norm_abs_or_rel(m.group(0)[1:-1])):
            return True
    return False


def _apply_inline_write_tags(code: str, *, rel_cwd: str, repo_cwd: str | None, tags: set[str]) -> None:
    if _inline_path_hit(code, _INLINE_FREEZE_PATH_RE, is_freeze_path) or _is_in_freeze_dir(rel_cwd, repo_cwd):
        tags.add(FREEZE_TAG)
    if _inline_path_hit(code, _INLINE_TICKETS_PATH_RE, is_tickets_path) or _is_in_tickets_dir(rel_cwd, repo_cwd):
        tags.add(TICKETS_TAG)
    if _PY_FACTS_PATH_RE.search(code) or _is_in_facts_dir(rel_cwd, repo_cwd):
        tags.add(FACTS_TAG)


def _apply_write_path_tags(path_tok: str, rel_cwd: str, repo_cwd: str | None, tags: set[str]) -> None:
    if not path_tok or path_tok == "/dev/null":
        return
    cands, _ = resolve_candidate_paths(path_tok, rel_cwd, repo_cwd)
    for c in cands:
        if is_freeze_path(c):
            tags.add(FREEZE_TAG)
        if is_unseal_path(c):
            tags.add(UNSEAL_TAG)
        if is_facts_path(c):
            tags.add(FACTS_TAG)
        if is_tickets_path(c):
            tags.add(TICKETS_TAG)


def _apply_secret_path_tags(path_tok: str, rel_cwd: str, repo_cwd: str | None, tags: set[str]) -> None:
    if not path_tok:
        return
    cands, _ = resolve_candidate_paths(path_tok, rel_cwd, repo_cwd)
    if any(is_secret_path(c) for c in cands):
        tags.add(SECRET_ACCESS_TAG)


def _positional_args(args: list[str], value_flags: frozenset[str] = frozenset()) -> list[str]:
    pos: list[str] = []
    after_dd = False
    i = 0
    while i < len(args):
        a = args[i]
        if after_dd:
            pos.append(a)
            i += 1
            continue
        if a == "--":
            after_dd = True
            i += 1
            continue
        if a in value_flags:
            i += 2
            continue
        if a.startswith("-") and a != "-":
            i += 1
            continue
        pos.append(a)
        i += 1
    return pos


def _sed_file_args(args: list[str]) -> tuple[list[str], bool]:
    in_place = False
    has_expr_flag = False
    pos: list[str] = []
    after_dd = False
    i = 0
    while i < len(args):
        a = args[i]
        if after_dd:
            pos.append(a)
            i += 1
            continue
        if a == "--":
            after_dd = True
            i += 1
            continue
        if a in ("-i", "--in-place"):
            in_place = True
            if a == "-i" and i + 1 < len(args) and (args[i + 1] == "" or (args[i + 1].startswith(".") and "/" not in args[i + 1])):
                i += 2
                continue
            i += 1
            continue
        if a.startswith("--in-place=") or (a.startswith("-") and not a.startswith("--") and "i" in a[1:]):
            in_place = True
            i += 1
            continue
        if a in _SED_VALUE_FLAGS:
            has_expr_flag = True
            i += 2
            continue
        if a.startswith(("--expression=", "--file=")):
            has_expr_flag = True
            i += 1
            continue
        if a.startswith("-") and a != "-":
            i += 1
            continue
        pos.append(a)
        i += 1
    return (pos if has_expr_flag else pos[1:]), in_place


def _awk_file_args(args: list[str]) -> list[str]:
    has_file_prog = False
    pos: list[str] = []
    after_dd = False
    i = 0
    while i < len(args):
        a = args[i]
        if after_dd:
            pos.append(a)
            i += 1
            continue
        if a == "--":
            after_dd = True
            i += 1
            continue
        if a in ("-f", "--file"):
            has_file_prog = True
            i += 2
            continue
        if a.startswith("--file="):
            has_file_prog = True
            i += 1
            continue
        if a in _AWK_VALUE_FLAGS:
            i += 2
            continue
        if a.startswith("-") and a != "-":
            i += 1
            continue
        pos.append(a)
        i += 1
    return pos if has_file_prog else pos[1:]


def _perl_info(args: list[str]) -> tuple[list[str], bool]:
    in_place = False
    pos: list[str] = []
    after_dd = False
    i = 0
    while i < len(args):
        a = args[i]
        if after_dd:
            pos.append(a)
            i += 1
            continue
        if a == "--":
            after_dd = True
            i += 1
            continue
        if a in _PERL_VALUE_FLAGS:
            i += 2
            continue
        if a.startswith("-") and not a.startswith("--"):
            if "i" in a[1:]:
                in_place = True
            i += 1
            continue
        if a.startswith("--"):
            i += 1
            continue
        pos.append(a)
        i += 1
    return pos, in_place


def _git_subcommand(args: list[str]) -> tuple[str | None, list[str]]:
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            break
        if a in _GIT_GLOBAL_VALUE_FLAGS:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return a, args[i + 1 :]
    return (args[i], args[i + 1 :]) if i < n else (None, [])


def evaluate_redirection_tags(
    in_redirs: list[str],
    out_redirs: list[str],
    *,
    rel_cwd: str,
    repo_cwd: str | None,
) -> set[str]:
    """独立检查段内输入/输出重定向目标（含无命令头的 `> config/project.json`）。"""
    tags: set[str] = set()
    for t in in_redirs + out_redirs:
        if _DEV_NET_PATH_RE.match(t):
            tags.add(NETWORK_TAG)
        _apply_secret_path_tags(t, rel_cwd, repo_cwd, tags)
    for t in out_redirs:
        _apply_write_path_tags(t, rel_cwd, repo_cwd, tags)
    return tags


def evaluate_python_danger_tags(code: str, *, rel_cwd: str, repo_cwd: str | None) -> set[str]:
    """检查 Python 内联代码（`-c` / heredoc / herestring / 管道）命中的硬危险。"""
    tags: set[str] = set()
    if not code:
        return tags
    if _PY_NET_RE.search(code):
        tags.add(NETWORK_TAG)
    if _PY_SECRET_RE.search(code):
        tags.add(SECRET_ACCESS_TAG)
    if _PY_UNSEAL_PATH_RE.search(code) or (rel_cwd.rstrip("/").endswith("07-cover") and "selected" in code):
        tags.add(UNSEAL_TAG)
    if _PY_WRITE_OP_RE.search(code):
        _apply_inline_write_tags(code, rel_cwd=rel_cwd, repo_cwd=repo_cwd, tags=tags)
    return tags


def evaluate_node_danger_tags(code: str, *, rel_cwd: str, repo_cwd: str | None) -> set[str]:
    """检查 Node 内联代码（`-e` / heredoc / herestring / 管道）命中的硬危险。"""
    tags: set[str] = set()
    if not code:
        return tags
    if _NODE_NET_RE.search(code):
        tags.add(NETWORK_TAG)
    if _PY_SECRET_RE.search(code):
        tags.add(SECRET_ACCESS_TAG)
    if _PY_UNSEAL_PATH_RE.search(code) or (rel_cwd.rstrip("/").endswith("07-cover") and "selected" in code):
        tags.add(UNSEAL_TAG)
    if _NODE_WRITE_OP_RE.search(code):
        _apply_inline_write_tags(code, rel_cwd=rel_cwd, repo_cwd=repo_cwd, tags=tags)
    return tags


def evaluate_ruby_danger_tags(
    code: str, *, rel_cwd: str, repo_cwd: str | None, requires: list[str] | None = None
) -> set[str]:
    """检查 Ruby 内联代码（`-e` / `-r` / heredoc / herestring / 管道）命中的硬危险。"""
    tags: set[str] = set()
    if requires and any(r.strip().lower() in _RUBY_NET_REQUIRES for r in requires):
        tags.add(NETWORK_TAG)
    if not code:
        return tags
    if _RUBY_NET_RE.search(code):
        tags.add(NETWORK_TAG)
    if _PY_SECRET_RE.search(code):
        tags.add(SECRET_ACCESS_TAG)
    if _PY_UNSEAL_PATH_RE.search(code) or (rel_cwd.rstrip("/").endswith("07-cover") and "selected" in code):
        tags.add(UNSEAL_TAG)
    if _RUBY_WRITE_OP_RE.search(code):
        _apply_inline_write_tags(code, rel_cwd=rel_cwd, repo_cwd=repo_cwd, tags=tags)
    return tags


def evaluate_python_module_tags(mod: str, rest: list[str]) -> set[str]:
    """检查 `python -m <mod> ...` 的凭据/外网/停机点解封/--force 规则。"""
    tags: set[str] = set()
    if mod in ("colab_cli", "colab_cli.cli", "http.server"):
        tags.add(NETWORK_TAG)
    if mod == "pipeline.agent.auth":
        tags.add(SECRET_ACCESS_TAG)
    if mod == "pipeline.review":
        for tok in rest:
            flag = tok.split("=", 1)[0]
            if len(flag) >= 3 and flag.startswith("--") and ("--approve".startswith(flag) or "--confirm-patch".startswith(flag)):
                tags.add(UNSEAL_TAG)
                break
    if mod.startswith("pipeline."):
        for tok in rest:
            flag = tok.split("=", 1)[0]
            if len(flag) >= 3 and flag.startswith("--") and ("--force".startswith(flag) or "--force-all".startswith(flag)):
                tags.add(FORCE_TAG)
                break
    return tags


def evaluate_segment_danger_tags(
    base: str,
    rest: list[str],
    *,
    rel_cwd: str,
    repo_cwd: str | None,
    from_pipe: bool,
    has_stdin_redir: bool,
    grep_operands: tuple[list[str], bool] | None = None,
) -> set[str]:
    """对已解包命令段评估全部词元级 ADR-0030 硬危险标签。"""
    tags: set[str] = set()

    if base in _DELETE_CMDS:
        tags.add(DELETE_TAG)
    if base in _PRIVESC_CMDS:
        tags.add(PRIVESC_TAG)
    if base in _NETWORK_CMDS:
        tags.add(NETWORK_TAG)
    if base in _CODING_AGENT_CMDS:
        tags.add(AGENT_TAG)
    if base == "brew":
        pos = _positional_args(rest)
        if pos and pos[0] in _BREW_GLOBAL_SUBCMDS:
            tags.add(GLOBAL_INSTALL_TAG)
    elif base == "npm":
        if any(a in ("-g", "--global") for a in rest):
            tags.add(GLOBAL_INSTALL_TAG)
    elif base == "pipx":
        pos = _positional_args(rest)
        if pos and pos[0] == "install":
            tags.add(GLOBAL_INSTALL_TAG)
    elif base == "uv":
        pos = _positional_args(rest, _UV_GLOBAL_VALUE_FLAGS)
        if len(pos) >= 2 and pos[0] == "tool" and pos[1] == "install":
            tags.add(GLOBAL_INSTALL_TAG)
    elif base == "security":
        if any(a in _SECURITY_SECRET_SUBCMDS for a in rest):
            tags.add(SECRET_ACCESS_TAG)

    if grep_operands is not None:
        operands, is_recursive = grep_operands
        for op in operands:
            _apply_secret_path_tags(op, rel_cwd, repo_cwd, tags)
            if is_recursive:
                cands, _ = resolve_candidate_paths(op, rel_cwd, repo_cwd)
                if any(is_config_dir_root(c) for c in cands):
                    tags.add(SECRET_ACCESS_TAG)
        if not operands and is_recursive and not from_pipe and not has_stdin_redir and _is_in_config_root(rel_cwd, repo_cwd):
            tags.add(SECRET_ACCESS_TAG)
        return tags

    if base == "find":
        if "-delete" in rest:
            tags.add(DELETE_TAG)
        roots: list[str] = []
        i = 0
        while i < len(rest):
            a = rest[i]
            if a in ("-H", "-L", "-P"):
                i += 1
                continue
            if a.startswith("-") or a in ("!", "(", ")"):
                break
            roots.append(a)
            i += 1
        for r in roots or ["."]:
            _apply_secret_path_tags(r, rel_cwd, repo_cwd, tags)
            cands, _ = resolve_candidate_paths(r, rel_cwd, repo_cwd)
            if any(is_config_dir_root(c) for c in cands):
                tags.add(SECRET_ACCESS_TAG)
        for j in range(i, len(rest)):
            if rest[j] in _FIND_SECRET_NAME_FLAGS and j + 1 < len(rest):
                pat = rest[j + 1].lower()
                if any(k in pat for k in (".local.json", "cookies.sqlite", "devtoolsactiveport", "login data", ".netrc")):
                    tags.add(SECRET_ACCESS_TAG)
        return tags

    if base == "git":
        sub, sub_args = _git_subcommand(rest)
        if sub in _GIT_HISTORY_SUBCMDS:
            tags.add(GIT_HISTORY_TAG)
        if sub in _GIT_NETWORK_SUBCMDS:
            tags.add(NETWORK_TAG)
        if sub == "archive":
            for idx, tok in enumerate(sub_args):
                if tok in ("-o", "--output") and idx + 1 < len(sub_args):
                    _apply_write_path_tags(sub_args[idx + 1], rel_cwd, repo_cwd, tags)
                elif tok.startswith("--output="):
                    _apply_write_path_tags(tok.split("=", 1)[1], rel_cwd, repo_cwd, tags)
                elif tok.startswith("-o") and len(tok) > 2:
                    _apply_write_path_tags(tok[2:], rel_cwd, repo_cwd, tags)
        if sub in _GIT_WRITE_SUBCMDS:
            for tok in _positional_args(sub_args, frozenset({"-b", "-B", "-s", "--source"})):
                _apply_write_path_tags(tok, rel_cwd, repo_cwd, tags)
        if sub != "commit":
            for tok in sub_args:
                if tok.startswith("-"):
                    continue
                _apply_secret_path_tags(tok, rel_cwd, repo_cwd, tags)
                if ":" in tok and not _URL_SCHEME_RE.match(tok):
                    _apply_secret_path_tags(tok.split(":", 1)[1], rel_cwd, repo_cwd, tags)
        return tags

    if base == "sed":
        files, in_place = _sed_file_args(rest)
        for f in files:
            _apply_secret_path_tags(f, rel_cwd, repo_cwd, tags)
            if in_place:
                _apply_write_path_tags(f, rel_cwd, repo_cwd, tags)
        return tags
    if base in ("awk", "gawk", "mawk"):
        for f in _awk_file_args(rest):
            _apply_secret_path_tags(f, rel_cwd, repo_cwd, tags)
        return tags
    if base == "perl":
        files, in_place = _perl_info(rest)
        for f in files:
            _apply_secret_path_tags(f, rel_cwd, repo_cwd, tags)
            if in_place:
                _apply_write_path_tags(f, rel_cwd, repo_cwd, tags)
        if any(_PY_UNSEAL_PATH_RE.search(a) for a in rest):
            tags.add(UNSEAL_TAG)
        return tags

    if base == "tee":
        for f in _positional_args(rest):
            _apply_write_path_tags(f, rel_cwd, repo_cwd, tags)
            _apply_secret_path_tags(f, rel_cwd, repo_cwd, tags)
        return tags
    if base == "mv":
        for f in _positional_args(rest, frozenset({"-t", "--target-directory", "-S", "--suffix"})):
            _apply_write_path_tags(f, rel_cwd, repo_cwd, tags)
            _apply_secret_path_tags(f, rel_cwd, repo_cwd, tags)
        return tags
    if base in _COPY_DEST_CMDS:
        is_recursive_cp = base == "rsync" or any(
            a in ("--recursive", "--archive") or (a.startswith("-") and not a.startswith("--") and any(c in a[1:] for c in "rRa"))
            for a in rest
        )
        target_dir: str | None = None
        for idx, a in enumerate(rest):
            if a in ("-t", "--target-directory") and idx + 1 < len(rest):
                target_dir = rest[idx + 1]
            elif a.startswith("--target-directory="):
                target_dir = a.split("=", 1)[1]
        pos = _positional_args(rest, _COPY_VALUE_FLAGS)
        for f in pos:
            _apply_secret_path_tags(f, rel_cwd, repo_cwd, tags)
            if is_recursive_cp:
                cands, _ = resolve_candidate_paths(f, rel_cwd, repo_cwd)
                if any(is_config_dir_root(c) for c in cands):
                    tags.add(SECRET_ACCESS_TAG)
        for d in ([target_dir] if target_dir else (pos[-1:] if len(pos) >= 2 else pos)):
            _apply_write_path_tags(d, rel_cwd, repo_cwd, tags)
        return tags
    if base in _SIMPLE_WRITE_CMDS:
        for f in _positional_args(rest, _SIMPLE_WRITE_VALUE_FLAGS):
            _apply_write_path_tags(f, rel_cwd, repo_cwd, tags)
            _apply_secret_path_tags(f, rel_cwd, repo_cwd, tags)
        return tags
    if base == "dd":
        for a in rest:
            if a.startswith("of="):
                _apply_write_path_tags(a[3:], rel_cwd, repo_cwd, tags)
                _apply_secret_path_tags(a[3:], rel_cwd, repo_cwd, tags)
            elif a.startswith("if="):
                _apply_secret_path_tags(a[3:], rel_cwd, repo_cwd, tags)
        return tags
    if base in ("tar", "zip", "unzip"):
        tar_extract = (
            base == "unzip"
            or any(a == "--extract" or (a.startswith("-") and not a.startswith("--") and "x" in a[1:]) for a in rest)
            or (base == "tar" and bool(rest) and not rest[0].startswith("-") and "x" in rest[0])
        )
        tar_create = base == "tar" and (
            any(
                a in ("--create", "--append", "--update")
                or (a.startswith("-") and not a.startswith("--") and any(c in a[1:] for c in "cru"))
                for a in rest
            )
            or (bool(rest) and not rest[0].startswith("-") and any(c in rest[0] for c in "cru"))
        )
        chdir_target: str | None = None
        archive_out: str | None = None
        zip_first_pos_seen = False
        i = 0
        while i < len(rest):
            a = rest[i]
            if base == "tar" and a in ("-C", "--directory") and i + 1 < len(rest):
                chdir_target = rest[i + 1]
                i += 2
                continue
            if base == "tar" and a.startswith("--directory="):
                chdir_target = a.split("=", 1)[1]
                i += 1
                continue
            if base == "tar" and a in ("-f", "--file") and i + 1 < len(rest):
                archive_out = rest[i + 1]
                i += 2
                continue
            if base == "tar" and a.startswith("--file="):
                archive_out = a.split("=", 1)[1]
                i += 1
                continue
            if base == "tar" and a.startswith("-") and not a.startswith("--") and "f" in a[1:]:
                f_pos = a.find("f", 1)
                if f_pos < len(a) - 1:
                    archive_out = a[f_pos + 1 :]
                    i += 1
                elif i + 1 < len(rest):
                    archive_out = rest[i + 1]
                    i += 2
                else:
                    i += 1
                continue
            if base == "tar" and i == 0 and not a.startswith("-") and "f" in a and i + 1 < len(rest):
                archive_out = rest[i + 1]
                i += 2
                continue
            if base == "unzip" and a == "-d" and i + 1 < len(rest):
                chdir_target = rest[i + 1]
                i += 2
                continue
            if base == "zip" and a in ("-x", "-i", "-b", "-t", "-tt") and i + 1 < len(rest):
                i += 2
                continue
            if not a.startswith("-"):
                if base == "zip" and not zip_first_pos_seen:
                    zip_first_pos_seen = True
                    archive_out = a
                _apply_secret_path_tags(a, rel_cwd, repo_cwd, tags)
                cands, _ = resolve_candidate_paths(a, rel_cwd, repo_cwd)
                if any(is_config_dir_root(c) for c in cands):
                    tags.add(SECRET_ACCESS_TAG)
                if tar_extract:
                    _apply_write_path_tags(a, rel_cwd, repo_cwd, tags)
            i += 1
        if archive_out and archive_out != "-":
            _apply_secret_path_tags(archive_out, rel_cwd, repo_cwd, tags)
            if tar_create or base == "zip":
                _apply_write_path_tags(archive_out, rel_cwd, repo_cwd, tags)
        if chdir_target:
            cands, _ = resolve_candidate_paths(chdir_target, rel_cwd, repo_cwd)
            if any(is_config_dir_root(c) for c in cands):
                tags.add(SECRET_ACCESS_TAG)
            if tar_extract:
                _apply_write_path_tags(chdir_target, rel_cwd, repo_cwd, tags)
        elif tar_extract and _is_in_freeze_dir(rel_cwd, repo_cwd):
            tags.add(FREEZE_TAG)
        return tags
    if base in ("curl", "wget"):
        out_flags = _CURL_OUT_FLAGS if base == "curl" else _WGET_OUT_FLAGS
        for idx, a in enumerate(rest):
            if a in out_flags and idx + 1 < len(rest):
                _apply_write_path_tags(rest[idx + 1], rel_cwd, repo_cwd, tags)
            elif a.startswith(("--output=", "--output-document=")):
                _apply_write_path_tags(a.split("=", 1)[1], rel_cwd, repo_cwd, tags)
            elif base == "curl" and a.startswith("-o") and len(a) > 2:
                _apply_write_path_tags(a[2:], rel_cwd, repo_cwd, tags)
            elif base == "wget" and a.startswith("-O") and len(a) > 2:
                _apply_write_path_tags(a[2:], rel_cwd, repo_cwd, tags)
            elif not a.startswith("-"):
                cand = a.split("=", 1)[1] if "=" in a and "@" in a.split("=", 1)[1] else a
                _apply_secret_path_tags(cand.lstrip("@"), rel_cwd, repo_cwd, tags)
        return tags
    if base == "ruby":
        for a in rest:
            _apply_secret_path_tags(a, rel_cwd, repo_cwd, tags)
            if _PY_UNSEAL_PATH_RE.search(a):
                tags.add(UNSEAL_TAG)
        return tags

    if base not in ("echo", "printf"):
        for a in rest:
            if a.startswith("-") and "=" not in a:
                continue
            _apply_secret_path_tags(a, rel_cwd, repo_cwd, tags)
    return tags
