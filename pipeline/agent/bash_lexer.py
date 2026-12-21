"""POSIX shell 单遍词法分析、heredoc/命令替换提取与混淆原语检测。

纯标准库叶模块，供 `pipeline.agent.bash_guards` 与 `pipeline.agent.bash_danger_tokens` 使用，
提供 O(n) 无回溯的词法切分（同时保留去引号词元值、原始文本与词元类别），
并精准识别 shell 混淆原语：ANSI-C `$'...'`、未闭合引号/括号语法、命令位词中空引号/转义、
以及命令头与 `eval` 的变量/命令替换间接求值。
"""

from __future__ import annotations

from dataclasses import dataclass
import re

_FD_DUP_REDIR_RE = re.compile(r"^(?:\d*)[<>]&(?:\d+|-)$")
_SAFE_CMD_ROOT_PREFIX_RE = re.compile(r"^(?:\$AVA_ROOT|\$\{AVA_ROOT\}|\$PWD|\$\{PWD\}|\$HOME|\$\{HOME\})/")


@dataclass(frozen=True, slots=True)
class ShellToken:
    """POSIX 词法分析产出的单个词元（同时保留去引号值、原始文本与词元类别）。"""

    val: str
    raw: str
    kind: str  # "word" | "sep" | "redir"


def _decode_ansi_c(src: str, start: int) -> tuple[str, str, int, bool]:
    """解析 `$'...'` ANSI-C 引用，返回 `(decoded, raw_slice, next_idx, unclosed)`。"""
    n = len(src)
    i = start + 2  # 跳过 `$'`
    out: list[str] = []
    simple = {
        "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f",
        "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"',
    }
    while i < n:
        ch = src[i]
        if ch == "'":
            return "".join(out), src[start : i + 1], i + 1, False
        if ch == "\\" and i + 1 < n:
            nxt = src[i + 1]
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
                continue
            if nxt == "x":
                m = re.match(r"[0-9A-Fa-f]{1,2}", src[i + 2 : i + 4])
                if m:
                    out.append(chr(int(m.group(0), 16)))
                    i += 2 + len(m.group(0))
                    continue
            if nxt in ("u", "U"):
                max_len = 4 if nxt == "u" else 8
                m = re.match(rf"[0-9A-Fa-f]{{1,{max_len}}}", src[i + 2 : i + 2 + max_len])
                if m:
                    cp = int(m.group(0), 16)
                    if 0 <= cp <= 0x10FFFF:
                        out.append(chr(cp))
                    i += 2 + len(m.group(0))
                    continue
            if nxt in "01234567":
                m = re.match(r"[0-7]{1,3}", src[i + 1 : i + 4])
                if m:
                    out.append(chr(int(m.group(0), 8) & 0xFF))
                    i += 1 + len(m.group(0))
                    continue
            out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out), src[start:n], n, True


def _consume_balanced(src: str, start: int, open_ch: str, close_ch: str) -> tuple[str, int, bool]:
    """消费平衡括号结构（`$(...)` 或 `${...}`），尊重内部引号与转义，返回 `(slice, next_idx, unclosed)`。"""
    n = len(src)
    i = start + 2
    depth = 1
    in_single = False
    in_double = False
    while i < n and depth > 0:
        ch = src[i]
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
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return src[start : i + 1], i + 1, False
        i += 1
    return src[start:n], n, True


def tokenize_shell(command: str) -> tuple[list[ShellToken], bool, bool]:
    """单遍 POSIX shell 词法分析器，返回 `(tokens, parse_error, has_ansi_c)`。"""
    tokens: list[ShellToken] = []
    val_buf: list[str] = []
    raw_buf: list[str] = []
    has_word = False
    in_single = False
    in_double = False
    parse_error = False
    has_ansi_c = False
    i = 0
    n = len(command)

    def flush_word() -> None:
        nonlocal has_word
        if has_word:
            tokens.append(ShellToken("".join(val_buf), "".join(raw_buf), "word"))
            val_buf.clear()
            raw_buf.clear()
            has_word = False

    while i < n:
        ch = command[i]
        if in_single:
            raw_buf.append(ch)
            if ch == "'":
                in_single = False
            else:
                val_buf.append(ch)
            i += 1
            continue

        if in_double:
            if ch == "\\":
                if i + 1 >= n:
                    parse_error = True
                    raw_buf.append(ch)
                    i += 1
                    continue
                nxt = command[i + 1]
                if nxt == "\n":
                    i += 2
                    continue
                if nxt == "\r" and i + 2 < n and command[i + 2] == "\n":
                    i += 3
                    continue
                raw_buf.append(ch)
                raw_buf.append(nxt)
                if nxt in ('"', "\\", "$", "`"):
                    val_buf.append(nxt)
                else:
                    val_buf.append(ch)
                    val_buf.append(nxt)
                i += 2
                continue
            if ch == "$" and i + 1 < n and command[i + 1] in ("(", "{"):
                open_c = command[i + 1]
                close_c = ")" if open_c == "(" else "}"
                sl, i, unclosed = _consume_balanced(command, i, open_c, close_c)
                val_buf.append(sl)
                raw_buf.append(sl)
                if unclosed:
                    parse_error = True
                continue
            raw_buf.append(ch)
            if ch == '"':
                in_double = False
            else:
                val_buf.append(ch)
            i += 1
            continue

        if ch == "\\":
            if i + 1 >= n:
                parse_error = True
                has_word = True
                raw_buf.append(ch)
                i += 1
                continue
            nxt = command[i + 1]
            if nxt == "\n":
                i += 2
                continue
            if nxt == "\r" and i + 2 < n and command[i + 2] == "\n":
                i += 3
                continue
            has_word = True
            raw_buf.append(ch)
            raw_buf.append(nxt)
            val_buf.append(nxt)
            i += 2
            continue

        if ch == "$" and i + 1 < n and command[i + 1] == "'":
            has_ansi_c = True
            has_word = True
            dec, raw_sl, i, unclosed = _decode_ansi_c(command, i)
            val_buf.append(dec)
            raw_buf.append(raw_sl)
            if unclosed:
                parse_error = True
            continue

        if ch == "$" and i + 1 < n and command[i + 1] in ("(", "{"):
            has_word = True
            open_c = command[i + 1]
            close_c = ")" if open_c == "(" else "}"
            sl, i, unclosed = _consume_balanced(command, i, open_c, close_c)
            val_buf.append(sl)
            raw_buf.append(sl)
            if unclosed:
                parse_error = True
            continue

        if ch == "`":
            has_word = True
            j = i + 1
            closed = False
            while j < n:
                if command[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if command[j] == "`":
                    j += 1
                    closed = True
                    break
                j += 1
            sl = command[i:j]
            val_buf.append(sl)
            raw_buf.append(sl)
            if not closed:
                parse_error = True
            i = j
            continue

        if ch == "'":
            has_word = True
            in_single = True
            raw_buf.append(ch)
            i += 1
            continue

        if ch == '"':
            has_word = True
            in_double = True
            raw_buf.append(ch)
            i += 1
            continue

        if ch == "#" and not has_word:
            while i < n and command[i] != "\n":
                i += 1
            continue

        if ch in " \t\r":
            flush_word()
            i += 1
            continue

        if ch == "\n":
            flush_word()
            tokens.append(ShellToken("\n", "\n", "sep"))
            i += 1
            continue

        if ch == "&" and i + 1 < n and command[i + 1] == ">":
            flush_word()
            if i + 2 < n and command[i + 2] == ">":
                tokens.append(ShellToken("&>>", "&>>", "redir"))
                i += 3
            else:
                tokens.append(ShellToken("&>", "&>", "redir"))
                i += 2
            continue

        if ch == "|" and i + 1 < n and command[i + 1] == "&":
            flush_word()
            tokens.append(ShellToken("|", "|&", "sep"))
            i += 2
            continue

        if ch in (";", "&", "|", "(", ")"):
            flush_word()
            if ch in (";", "&", "|") and i + 1 < n and command[i + 1] == ch:
                op = ch + ch
                tokens.append(ShellToken(op, op, "sep"))
                i += 2
            else:
                tokens.append(ShellToken(ch, ch, "sep"))
                i += 1
            continue

        if ch in ("<", ">") and i + 1 < n and command[i + 1] == "(":
            flush_word()
            sl, i, unclosed = _consume_balanced(command, i, "(", ")")
            tokens.append(ShellToken(sl, sl, "word"))
            if unclosed:
                parse_error = True
            continue

        if ch in ("<", ">"):
            fd = ""
            if has_word and raw_buf and "".join(raw_buf).isdigit():
                fd = "".join(raw_buf)
                val_buf.clear()
                raw_buf.clear()
                has_word = False
            else:
                flush_word()
            if ch == "<":
                if command[i : i + 3] == "<<<":
                    op, step = fd + "<<<", 3
                elif command[i : i + 3] == "<<-":
                    op, step = fd + "<<-", 3
                elif command[i : i + 2] == "<<":
                    op, step = fd + "<<", 2
                elif command[i : i + 2] == "<>":
                    op, step = fd + "<>", 2
                elif command[i : i + 2] == "<&":
                    j = i + 2
                    if j < n and command[j] == "-":
                        j += 1
                    else:
                        while j < n and command[j].isdigit():
                            j += 1
                    op, step = fd + command[i:j], j - i
                else:
                    op, step = fd + "<", 1
            else:
                if command[i : i + 2] == ">>":
                    op, step = fd + ">>", 2
                elif command[i : i + 2] == ">|":
                    op, step = fd + ">|", 2
                elif command[i : i + 2] == ">&":
                    j = i + 2
                    if j < n and command[j] == "-":
                        j += 1
                    else:
                        while j < n and command[j].isdigit():
                            j += 1
                    op, step = fd + command[i:j], j - i
                else:
                    op, step = fd + ">", 1
            tokens.append(ShellToken(op, op, "redir"))
            i += step
            continue

        has_word = True
        val_buf.append(ch)
        raw_buf.append(ch)
        i += 1

    if in_single or in_double:
        parse_error = True
    flush_word()
    return tokens, parse_error, has_ansi_c


def _unquoted_heredoc_ops(line: str) -> list[tuple[bool, str]]:
    """提取行内不在单/双引号中的 `<<` / `<<-` heredoc 操作符及去引号定界符。"""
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
                i += 3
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


def extract_heredocs(command: str) -> tuple[str, list[tuple[str, str]]]:
    """剥离已闭合 heredoc 正文（防引号干扰词法），并返回 `(header_line, body)` 列表。

    若未找到闭合定界符行，绝不吞掉后续命令行（保留在 `out_lines` 继续扫描）。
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


def split_segments(command: str) -> tuple[list[tuple[list[ShellToken], str, str]], bool, bool]:
    """按 shell 控制分隔符拆分子命令，返回 `(segments, parse_error, has_ansi_c)`。"""
    tokens, parse_error, has_ansi_c = tokenize_shell(command)
    raw_items: list[tuple[list[ShellToken], str]] = []
    cur: list[ShellToken] = []
    prev_sep = ""
    for tok in tokens:
        if tok.kind == "sep" and tok.val in ("(", ")"):
            if cur:
                raw_items.append((cur, prev_sep))
                cur = []
                prev_sep = ""
            raw_items.append(([tok], ""))
            continue
        if tok.kind == "sep":
            if cur:
                raw_items.append((cur, prev_sep))
                cur = []
            prev_sep = tok.val
            continue
        cur.append(tok)
    if cur:
        raw_items.append((cur, prev_sep))

    out: list[tuple[list[ShellToken], str, str]] = []
    for idx, (seg, p_sep) in enumerate(raw_items):
        n_sep = raw_items[idx + 1][1] if idx + 1 < len(raw_items) else ""
        out.append((seg, p_sep, n_sep))
    return out, parse_error, has_ansi_c


def strip_redirections(
    tokens: list[ShellToken],
) -> tuple[list[ShellToken], list[str], list[str], bool, list[str]]:
    """剥离重定向词，返回 `(剩余词元, 输入目标, 输出目标, 是否有输入重定向, herestring 列表)`。"""
    out: list[ShellToken] = []
    in_redirs: list[str] = []
    out_redirs: list[str] = []
    herestrings: list[str] = []
    has_stdin_redir = False
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.kind != "redir":
            out.append(tok)
            i += 1
            continue
        op = tok.val
        if _FD_DUP_REDIR_RE.match(op):
            i += 1
            continue
        if op.endswith("<<<"):
            has_stdin_redir = True
            if i + 1 < n and tokens[i + 1].kind == "word":
                herestrings.append(tokens[i + 1].val)
                i += 2
            else:
                i += 1
            continue
        if op.endswith(("<<", "<<-")):
            has_stdin_redir = True
            i += 2 if (i + 1 < n and tokens[i + 1].kind == "word") else 1
            continue
        if op.endswith("<>"):
            has_stdin_redir = True
            if i + 1 < n and tokens[i + 1].kind == "word":
                in_redirs.append(tokens[i + 1].val)
                out_redirs.append(tokens[i + 1].val)
                i += 2
            else:
                i += 1
            continue
        if op.endswith("<"):
            has_stdin_redir = True
            if i + 1 < n and tokens[i + 1].kind == "word":
                in_redirs.append(tokens[i + 1].val)
                i += 2
            else:
                i += 1
            continue
        if i + 1 < n and tokens[i + 1].kind == "word":
            out_redirs.append(tokens[i + 1].val)
            i += 2
        else:
            i += 1
    return out, in_redirs, out_redirs, has_stdin_redir, herestrings


def extract_substitutions_with_kind(command: str) -> list[tuple[str, bool]]:
    """提取命令/进程替换体，返回 `(inner_cmd, is_output_proc_subst)` 列表。

    - 跳过单引号内内容与 `$((...))` 算术展开；
    - `is_output_proc_subst` 仅对未引的 `>(...)` 为 True（其 stdin 来自外层命令输出，等价管道输入）。
    """
    out: list[tuple[str, bool]] = []
    in_single = False
    in_double = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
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
        else:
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
            if ch == "#" and (i == 0 or command[i - 1] in " \t;&|(\n"):
                while i < n and command[i] != "\n":
                    i += 1
                continue
        if not in_double and ch in ("<", ">") and i + 1 < n and command[i + 1] == "(":
            sl, nxt_i, unclosed = _consume_balanced(command, i, "(", ")")
            inner = sl[2:] if unclosed else sl[2:-1]
            if inner.strip():
                out.append((inner, ch == ">"))
            i = nxt_i
            continue
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            if i + 2 < n and command[i + 2] == "(":
                sl, nxt_i, unclosed = _consume_balanced(command, i, "(", ")")
                _, arith_end, arith_unclosed = _consume_balanced(command, i + 1, "(", ")")
                if not unclosed and not arith_unclosed and arith_end == nxt_i - 1:
                    arith_inner = sl[3:-2]
                    if arith_inner.strip():
                        out.extend(extract_substitutions_with_kind(arith_inner))
                else:
                    inner = sl[2:] if unclosed else sl[2:-1]
                    if inner.strip():
                        out.append((inner, False))
                i = nxt_i
                continue
            sl, nxt_i, unclosed = _consume_balanced(command, i, "(", ")")
            inner = sl[2:] if unclosed else sl[2:-1]
            if inner.strip():
                out.append((inner, False))
            i = nxt_i
            continue
        if ch == "`":
            j = i + 1
            chars: list[str] = []
            while j < n:
                if command[j] == "\\" and j + 1 < n:
                    nxt = command[j + 1]
                    if nxt in ("`", "\\", "$") or (in_double and nxt == '"'):
                        chars.append(nxt)
                    else:
                        chars.append("\\")
                        chars.append(nxt)
                    j += 2
                    continue
                if command[j] == "`":
                    j += 1
                    break
                chars.append(command[j])
                j += 1
            inner = "".join(chars)
            if inner.strip():
                out.append((inner, False))
            i = j
            continue
        i += 1
    return out


def extract_command_substitutions(command: str) -> list[str]:
    """提取未在单引号内的 `$(...)`（跳过 `$((...))` 算术展开）、`<(...)`/`>(...)` 与反引号命令替换体。"""
    return [inner for inner, _ in extract_substitutions_with_kind(command)]


def _is_single_balanced_quote(raw: str) -> bool:
    if len(raw) < 3 or raw[0] not in ("'", '"') or raw[-1] != raw[0]:
        return False
    q = raw[0]
    i = 1
    end = len(raw) - 1
    while i < end:
        if q == '"' and raw[i] == "\\" and i + 1 < len(raw):
            if i + 1 == end:
                return False
            i += 2
            continue
        if raw[i] == q:
            return False
        i += 1
    return True


def is_obfuscated_command_word(raw_tok: str) -> bool:
    """判定命令位原始词元是否含混淆原语：词中空引号、非空白反斜杠转义、通配符/花括号展开或可执行名段内拆引号。"""
    if not raw_tok or raw_tok in ("[", "[["):
        return False
    if raw_tok in ('""', "''"):
        return True

    in_single = False
    in_double = False
    last_unquoted_slash = -1
    i = 0
    n = len(raw_tok)
    while i < n:
        ch = raw_tok[i]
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
            nxt = raw_tok[i + 1]
            if nxt.isalnum() or nxt in "_./-$'\"\\":
                return True
            i += 2
            continue
        if ch == "$" and i + 1 < n and raw_tok[i + 1] == "{":
            _, i, _ = _consume_balanced(raw_tok, i, "{", "}")
            continue
        if ch in ("*", "?", "["):
            return True
        if ch == "{":
            depth_b = 1
            k = i + 1
            while k < n and depth_b > 0:
                if raw_tok[k] == "{":
                    depth_b += 1
                elif raw_tok[k] == "}":
                    depth_b -= 1
                k += 1
            if depth_b == 0:
                inner = raw_tok[i + 1 : k - 1]
                if "," in inner or ".." in inner:
                    return True
        if ch == "'":
            if i + 1 < n and raw_tok[i + 1] == "'":
                return True
            in_single = True
            i += 1
            continue
        if ch == '"':
            if i + 1 < n and raw_tok[i + 1] == '"':
                return True
            in_double = True
            i += 1
            continue
        if ch == "/":
            last_unquoted_slash = i
        i += 1

    if _is_single_balanced_quote(raw_tok):
        return False

    raw_base = raw_tok[last_unquoted_slash + 1 :] if last_unquoted_slash != -1 else raw_tok
    if '"' in raw_base or "'" in raw_base:
        if _is_single_balanced_quote(raw_base) and " " in raw_base:
            return False
        return True
    return False


def has_dynamic_command_indirection(head_val: str) -> bool:
    """判定命令头是否含动态变量/命令替换间接求值（豁免 `$AVA_ROOT/`、`$PWD/`、`$HOME/` 路径前缀）。"""
    if "$(" in head_val or "`" in head_val:
        return True
    stripped = _SAFE_CMD_ROOT_PREFIX_RE.sub("", head_val)
    return "$" in stripped


def eval_has_indirection(eval_args: list[str]) -> bool:
    """判定 `eval` 参数中是否含变量展开或命令替换（动态代码求值）。"""
    return any("$" in a or "`" in a for a in eval_args)


_OPAQUE_ESCAPE_RE = re.compile(r"\\(?:x[0-9A-Fa-f]|u[0-9A-Fa-f]|U[0-9A-Fa-f]|[0-7])")


def raw_has_shell_expansion(raw_tok: str) -> bool:
    """检查原始词元在单引号之外是否含 `$` 或反引号展开（双引号内的 `'` 不切入单引号状态）。"""
    in_single = False
    in_double = False
    i = 0
    n = len(raw_tok)
    while i < n:
        ch = raw_tok[i]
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
            if ch in ("$", "`"):
                return True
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
        if ch in ("$", "`"):
            return True
        i += 1
    return False


def echo_pipe_payload(base: str, rest_toks: list[ShellToken]) -> str | None:
    """仅当上游 echo/printf 输出为静态可判定字面量时返回载荷；动态格式化/转义/变量展开返回 None。"""
    if any(raw_has_shell_expansion(t.raw) for t in rest_toks):
        return None
    rest = [t.val for t in rest_toks]
    if base == "printf":
        args = rest[1:] if rest and rest[0] == "--" else rest
        if len(args) != 1:
            return None
        fmt = args[0]
        if "%" in fmt.replace("%%", "") or _OPAQUE_ESCAPE_RE.search(fmt):
            return None
        return fmt.replace("%%", "%").replace("\\n", "\n").replace("\\t", "\t")
    idx = 0
    decode_escapes = False
    while idx < len(rest) and rest[idx].startswith("-") and set(rest[idx][1:]) <= {"n", "e", "E"}:
        if "e" in rest[idx]:
            decode_escapes = True
        idx += 1
    text = " ".join(rest[idx:])
    if decode_escapes:
        if _OPAQUE_ESCAPE_RE.search(text):
            return None
        return text.replace("\\n", "\n").replace("\\t", "\t")
    return text


_SUBSHELL_VALUE_FLAGS = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
_NODE_INLINE_FLAGS = frozenset({"-e", "--eval", "-p", "--print", "-pe", "-ep"})
_NODE_VALUE_FLAGS = frozenset({"-r", "--require", "--import", "--loader", "--conditions", "-C", "--env-file"})
_RUBY_VALUE_FLAGS = frozenset({"-I", "-r", "-C", "-F", "-K", "-E"})


def subshell_c_script(rest: list[str]) -> str | None:
    """提取 `sh/bash [-ce/-cl/-O opt/+e/--rcfile f] -c <script>` 或粘连 `sh -c\"<script>\"` 的嵌套脚本。"""
    saw_c = False
    attached_fallback: str | None = None
    j = 0
    n = len(rest)
    while j < n:
        a = rest[j]
        if a == "--":
            j += 1
            break
        if a in _SUBSHELL_VALUE_FLAGS:
            j += 2
            continue
        if a.startswith("--"):
            j += 1
            continue
        if a.startswith("+") and len(a) > 1:
            j += 2 if a[-1] in ("o", "O") else 1
            continue
        if a.startswith("-") and len(a) > 1:
            c_pos = a.find("c", 1)
            if c_pos != -1:
                attached = a[c_pos + 1 :]
                if attached and not attached.isalpha():
                    return attached
                saw_c = True
                if attached:
                    attached_fallback = attached
            j += 2 if a[-1] in ("o", "O") else 1
            continue
        break
    if saw_c:
        return rest[j] if j < n else attached_fallback
    return None


def python_runs_stdin(args: list[str]) -> bool:
    """判断 `python [opts]` 是否从 stdin 执行代码（排除 `-c`/`-m`/脚本文件，保留 `python3` 与 `python3 -`）。"""
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == "-":
            return True
        if a == "--":
            return i + 1 >= n
        if a.startswith("-") and not a.startswith("--") and len(a) > 1:
            consumed_next = False
            for idx_c, ch in enumerate(a[1:]):
                if ch in ("m", "c"):
                    return False
                if ch in ("W", "X"):
                    if idx_c == len(a) - 2:
                        consumed_next = True
                    break
            i += 2 if consumed_next else 1
            continue
        if a.startswith("--"):
            i += 1
            continue
        return False
    return True


def node_inline_codes(args: list[str]) -> list[str]:
    codes: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            break
        if a in _NODE_INLINE_FLAGS and i + 1 < len(args):
            codes.append(args[i + 1])
            i += 2
            continue
        if a.startswith(("--eval=", "--print=")):
            codes.append(a.split("=", 1)[1])
        i += 1
    return codes


def node_runs_stdin(args: list[str]) -> bool:
    """判断 `node [opts]` 是否从 stdin 执行代码（排除 `-e`/`--eval`/`-p`/`--print`/`-pe`/`-ep`/脚本文件）。"""
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == "-":
            return True
        if a == "--":
            return i + 1 >= n
        if a in _NODE_INLINE_FLAGS or a.startswith(("--eval=", "--print=")):
            return False
        if a in _NODE_VALUE_FLAGS:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return False
    return True


def ruby_inline_codes(args: list[str]) -> tuple[list[str], list[str]]:
    """提取 `ruby` 的 `-e` 内联代码与 `-r` 预加载库列表。"""
    codes: list[str] = []
    requires: list[str] = []
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == "--":
            break
        if a == "-e" and i + 1 < n:
            codes.append(args[i + 1])
            i += 2
            continue
        if a.startswith("-e") and len(a) > 2:
            codes.append(a[2:])
            i += 1
            continue
        if a == "-r" and i + 1 < n:
            requires.append(args[i + 1])
            i += 2
            continue
        if a.startswith("-r") and len(a) > 2:
            requires.append(a[2:])
            i += 1
            continue
        if a in _RUBY_VALUE_FLAGS:
            i += 2
            continue
        i += 1
    return codes, requires


def ruby_runs_stdin(args: list[str]) -> bool:
    """判断 `ruby [opts]` 是否从 stdin 执行代码（排除 `-e`/脚本文件，保留 `ruby` 与 `ruby -`）。"""
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == "-":
            return True
        if a == "--":
            return i + 1 >= n
        if a == "-e" or a.startswith("-e"):
            return False
        if a in _RUBY_VALUE_FLAGS:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return False
    return True
