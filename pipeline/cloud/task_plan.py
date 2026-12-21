"""同步文件清单、白名单命令构造、多卡分片规划、日志过滤与番池纯函数。"""

from __future__ import annotations
import argparse
import base64
from collections.abc import Mapping, Sequence
import json
import os
import re
import shlex
from datetime import datetime
from pathlib import Path
from typing import Any
from .. import paths
from . import config


SESSION_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z")


def validate_session_name(raw: str, *, strip_log_suffix: bool = False) -> str:
    """校验并归一化远端 tmux 会话名、Drive job_id 或任务标识（纯函数，防命令注入与路径穿越）。

    仅接受 `[A-Za-z0-9][A-Za-z0-9_.-]{0,79}` 且禁止 `..` 与控制字符。
    `strip_log_suffix=True` 时剥离一次可选 `.log` 后缀（仅用于 SSH `logs`/`wait` CLI 入口）。
    """
    if not isinstance(raw, str) or any(ord(c) < 32 for c in raw):
        raise ValueError(f"非法会话名/任务标识: {raw!r}（不得包含控制字符）")
    s = raw.strip()
    if ".." in s:
        raise ValueError(f"非法会话名/任务标识: {raw!r}（禁止包含 '..' 路径穿越片段）")
    if strip_log_suffix and s.endswith(".log"):
        s = s[:-4]
    if not s or not SESSION_NAME_RE.fullmatch(s):
        raise ValueError(
            f"非法会话名/任务标识: {raw!r}（仅允许字母、数字、点、下划线与连字符，长度 1–80，且以字母或数字开头）"
        )
    return s


def validate_status_task_name(raw: str, *, provider: str | None = None) -> str:
    """校验 `cloud status --task` 参数（纯函数）：非 `colab-drive` 后端会补 `ava-` 前缀，需确保补齐后总长 <= 80。"""
    clean = validate_session_name(raw)
    if provider != "colab-drive" and not clean.startswith("ava-"):
        return validate_session_name(f"ava-{clean}")
    return clean


def build_exec_tmux_command(
    cmd: str,
    session_name: str,
    log_dir: str = config.REMOTE_LOG_DIR,
    heartbeat_path: str = config.WATCHDOG_HEARTBEAT_PATH,
) -> tuple[str, str]:
    """生成 exec 命令的 tmux 包裹字符串与远端日志落盘路径（纯函数）。

    机制说明（S1/P0-1）：
    远端长任务必须用 tmux 包裹并在后台执行（断开 SSH 不收 SIGHUP），
    首尾主动 touch 心跳文件，同时使用 tee 将 stdout/stderr 实时落地至数据盘日志。
    """
    clean_session = validate_session_name(session_name)
    log_path = remote_task_log_path(clean_session, log_dir)
    hb_q = shlex.quote(heartbeat_path)
    log_q = shlex.quote(log_path)
    inner_cmd = f"(touch {hb_q} && ({cmd}); touch {hb_q}) 2>&1 | tee {log_q}"
    safe_inner = inner_cmd.replace("'", "'\\''")
    tmux_cmd = (
        f"mkdir -p {shlex.quote(log_dir)} && "
        f"tmux new-session -d -s {shlex.quote(clean_session)} "
        f"'{safe_inner}'"
    )
    return tmux_cmd, log_path

def voice_reference_sync_items(config_dir: Path | None = None) -> list[str]:
    """从 voice.cloud.json / voice.json 读取需随 `cloud push` 上行的参考干声与 ICL 锚点路径。

    只返回位于仓库 `data/` 下的相对路径（去重保序），避免换新实例或更新 `seg6_zh_anchor.wav`
    后忘记手工上传导致云端 `tts` 启动即报文件不存在。配置缺失或不可读时返回空表。
    `_extends` 合并对 `voices` 做字段级合并（与 `tts.load_config` 同口径），避免云端覆盖
    单音色 `cpm` 时抹掉基配置里的 `ref_audio`/锚点。
    """
    from ..script_fields import DEFAULT_VOICE, load_voice_cfg_with_extends

    cdir = config_dir or paths.CONFIG
    ordered_cfg_paths = [cdir / "voice.cloud.json", cdir / "voice.json"]
    cfg: dict[str, Any] = {}
    for p in ordered_cfg_paths:
        if not p.is_file():
            continue
        try:
            loaded = load_voice_cfg_with_extends(p)
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if isinstance(loaded, dict):
            cfg = loaded
            break

    items: list[str] = []

    def _collect(val: Any) -> None:
        if not isinstance(val, str):
            return
        rel = val.strip().lstrip("./")
        if not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
            return
        if rel.startswith("data/") and rel not in items:
            items.append(rel)

    for key in ("ref_audio", "icl_anchor_audio"):
        _collect(cfg.get(key))
    voices = cfg.get("voices")
    if isinstance(voices, dict):
        for name, entry in voices.items():
            k = str(name)
            if k.startswith("_") or k == DEFAULT_VOICE or not isinstance(entry, dict):
                continue
            for key in ("ref_audio", "icl_anchor_audio"):
                _collect(entry.get(key))
    emotions = cfg.get("emotions")
    if isinstance(emotions, dict):
        for name, entry in emotions.items():
            k = str(name)
            if k.startswith("_") or not isinstance(entry, dict):
                continue
            _collect(entry.get("icl_anchor_audio"))
    return items

def build_sync_up_files(
    ep_dir: Path, sync_items: list[str], remote_ep_dir: str, remote_root: str
) -> list[tuple[str, str]]:
    """构建上行同步的 (src, dst) 清单（P1-1）。

    目录同步规则：src 必须带尾斜杠 '/'，dst 不带尾斜杠，
    防范 rsync 在远端创建 config/config/ 之类的多重嵌套。
    以 `config` 或 `data/` 开头的条目按仓库根解析并落到远端仓库根；其余按当期目录解析。
    """
    pairs: list[tuple[str, str]] = []
    for item in sync_items:
        is_root_item = item.startswith("config") or item.startswith("data/")
        src_path = paths.ROOT / item if is_root_item else ep_dir / item
        if not src_path.exists():
            continue

        item_clean = item.rstrip("/")
        if src_path.is_dir():
            src_str = f"{str(src_path)}/"
            dst_str = f"{remote_root}/{item_clean}" if is_root_item else f"{remote_ep_dir}/{item_clean}"
        else:
            src_str = str(src_path)
            dst_str = f"{remote_root}/{item}" if is_root_item else f"{remote_ep_dir}/{item}"

        pairs.append((src_str, dst_str))
    return pairs

def build_sync_down_files(
    ep_dir: Path, sync_items: list[str], remote_ep_dir: str
) -> list[tuple[str, str]]:
    """构建下行拉取的 (src, dst) 清单（P1-1）。

    目录同步规则：远端 src 带尾斜杠 '/'，本地 dst 不带尾斜杠。
    """
    pairs: list[tuple[str, str]] = []
    for item in sync_items:
        item_clean = item.rstrip("/")
        is_dir_hint = item.endswith("/")
        if is_dir_hint:
            src_str = f"{remote_ep_dir.rstrip('/')}/{item_clean}/"
            dst_str = f"{str(ep_dir)}/{item_clean}"
        else:
            src_str = f"{remote_ep_dir.rstrip('/')}/{item}"
            dst_str = f"{str(ep_dir)}/{item}"
        pairs.append((src_str, dst_str))
    return pairs

_REMOTE_EXISTS_MARK = "__AVA_EXISTS__:"

def build_remote_exists_probe_cmd(remote_paths: Sequence[str]) -> str:
    """单次 SSH 批量探测远端下行路径是否存在（纯函数，带哨兵前缀防 MOTD 纯数字干扰）。"""
    if not remote_paths:
        return "true"
    checks = [
        f"[ -e {shlex.quote(p.rstrip('/'))} ] && printf '%s%d\\n' {_REMOTE_EXISTS_MARK} {idx}"
        for idx, p in enumerate(remote_paths)
    ]
    return "; ".join(checks) + "; true"

def parse_remote_exists_probe(stdout: str, remote_paths: Sequence[str]) -> set[str]:
    """解析 `build_remote_exists_probe_cmd` 输出，仅认哨兵前缀行，返回远端确实存在的原路径集合（纯函数）。"""
    present: set[str] = set()
    for ln in (stdout or "").splitlines():
        tok = ln.strip()
        if tok.startswith(_REMOTE_EXISTS_MARK):
            idx_s = tok[len(_REMOTE_EXISTS_MARK):].strip()
            if idx_s.isdigit():
                idx = int(idx_s)
                if 0 <= idx < len(remote_paths):
                    present.add(remote_paths[idx])
    return present

def validate_task_whitelist(task: str) -> str:
    """校验远端任务白名单。"""
    t = task.strip().lower()
    if t not in config.ALLOWED_TASKS:
        raise SystemExit(
            f"FAIL 任务 '{task}' 不在允许的远端任务白名单内（当前放行：{sorted(config.ALLOWED_TASKS)}）。\n"
            f"     远端禁止透传任意 shell 命令，杜绝环境破坏。"
        )
    return t

def remote_task_log_path(session_name: str, log_dir: str = config.REMOTE_LOG_DIR) -> str:
    """统一远端任务日志路径（写与读唯一真源，纯函数）。"""
    clean_name = validate_session_name(session_name)
    return f"{log_dir.rstrip('/')}/{clean_name}.log"

def remote_task_exit_path(session_name: str, log_dir: str = config.REMOTE_LOG_DIR) -> str:
    """统一远端任务真实退出码落盘路径（纯函数）。"""
    clean_name = validate_session_name(session_name)
    return f"{log_dir.rstrip('/')}/{clean_name}.exit"

def build_remote_skeleton_command(
    remote_root: str,
    log_dir: str,
    models_root: str | None = None,
) -> str:
    """生成远端 `data/` 骨架自愈命令（只补缺、绝不动已有数据，纯函数）。"""
    dirs = [f"{remote_root.rstrip('/')}/data/{sub}" for sub in config.REMOTE_DATA_SKELETON_SUBDIRS]
    dirs.append(log_dir.rstrip("/"))
    if models_root:
        dirs.append(models_root.rstrip("/"))
    return "mkdir -p " + " ".join(shlex.quote(d) for d in dirs)

def _ml_quiet_env_parts(*, env: Mapping[str, str] | None = None) -> list[str]:
    """返回注入远端 ML 任务的降噪环境变量赋值列表（AVA_CLOUD_RAW_ENV=1 时关闭）。"""
    e = env if env is not None else os.environ
    if str(e.get("AVA_CLOUD_RAW_ENV") or "").strip() == "1":
        return []
    return [f"{k}={shlex.quote(v)}" for k, v in config.REMOTE_ML_QUIET_ENV]

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

def filter_remote_task_log(raw: str) -> tuple[str, int]:
    """过滤远端 ML 第三方库无害启动噪音（纯函数），返回 `(过滤后文本, 隐藏行数)`。

    保留全部真实信号行（`OK/skip/repad 段落`、`载入`、`总时长`、`WARN`、`FAIL`、`Traceback`、`Error` 等）。
    """
    if not raw:
        return "", 0
    cleaned = _ANSI_ESCAPE_RE.sub("", raw)
    out_lines: list[str] = []
    dropped = 0
    for raw_line in cleaned.splitlines():
        if "\r" in raw_line:
            parts = [p for p in raw_line.split("\r") if p.strip()]
            line = parts[-1] if parts else ""
        else:
            line = raw_line
        stripped = line.strip()
        if not stripped:
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            continue
        if config.LOG_SIGNAL_KEEP_RE.search(stripped):
            out_lines.append(line.rstrip())
            continue
        if any(pat.search(stripped) for pat in config.LOG_NOISE_LINE_PATTERNS):
            dropped += 1
            continue
        out_lines.append(line.rstrip())
    while out_lines and out_lines[-1] == "":
        out_lines.pop()
    return ("\n".join(out_lines) + ("\n" if out_lines else "")), dropped

_PROBE_ALIVE_MARK = "___AVA_ALIVE___"

_PROBE_EXIT_MARK = "___AVA_EXIT___"

_PROBE_LOG_MARK = "___AVA_LOG___"

def build_remote_task_probe_cmd(
    session_name: str,
    log_dir: str,
    remote_root: str,
    *,
    lines: int = 80,
) -> str:
    """构建单次 SSH 探针命令：同时读 tmux 存活、`.exit` 真实退出码与日志尾部（兼容旧日志路径）。"""
    clean_name = validate_session_name(session_name)
    log_path = remote_task_log_path(clean_name, log_dir)
    legacy_log = f"{remote_root.rstrip('/')}/.ava_task_{clean_name}.log"
    exit_path = remote_task_exit_path(clean_name, log_dir)
    n = max(1, int(lines))
    return (
        f"printf '%s\\n' {_PROBE_ALIVE_MARK}; "
        f"tmux has-session -t {shlex.quote(clean_name)} 2>/dev/null && echo 1 || echo 0; "
        f"printf '%s\\n' {_PROBE_EXIT_MARK}; "
        f"cat {shlex.quote(exit_path)} 2>/dev/null || true; "
        f"printf '%s\\n' {_PROBE_LOG_MARK}; "
        f"if [ -f {shlex.quote(log_path)} ]; then tail -n {n} {shlex.quote(log_path)}; "
        f"elif [ -f {shlex.quote(legacy_log)} ]; then tail -n {n} {shlex.quote(legacy_log)}; fi"
    )

def parse_remote_task_snapshot(
    raw_probe: str,
    *,
    session_name: str,
    raw_log: bool = False,
) -> dict[str, Any]:
    """解析 `build_remote_task_probe_cmd` 输出为结构化任务快照（纯函数）。"""
    alive = False
    exit_code: int | None = None
    log_text = ""

    if _PROBE_ALIVE_MARK in raw_probe and _PROBE_EXIT_MARK in raw_probe and _PROBE_LOG_MARK in raw_probe:
        after_alive = raw_probe.split(_PROBE_ALIVE_MARK, 1)[1]
        alive_part, after_exit = after_alive.split(_PROBE_EXIT_MARK, 1)
        exit_part, log_part = after_exit.split(_PROBE_LOG_MARK, 1)
        alive = alive_part.strip().splitlines()[:1] == ["1"]
        exit_str = exit_part.strip().splitlines()[0].strip() if exit_part.strip() else ""
        if re.fullmatch(r"-?\d+", exit_str):
            exit_code = int(exit_str)
        log_text = log_part.lstrip("\r\n")
    else:
        log_text = raw_probe

    filtered_text, noise_dropped = filter_remote_task_log(log_text)
    display_log = log_text if raw_log else filtered_text

    completed_labels: list[str] = []
    for m in config.SEG_DONE_RE.finditer(filtered_text):
        lbl = m.group(1)
        if lbl not in completed_labels:
            completed_labels.append(lbl)

    non_empty = [ln.strip() for ln in filtered_text.splitlines() if ln.strip()]
    latest_progress = non_empty[-1] if non_empty else ""
    has_fatal = bool(config.FATAL_LOG_RE.search(filtered_text))

    if alive:
        state = "running"
    elif exit_code == 0:
        state = "succeeded"
    elif exit_code is not None:
        state = "failed"
    elif has_fatal:
        state = "failed"
    elif any(kw in filtered_text for kw in ("总时长", "GPU Probe:")):
        state = "succeeded"
    else:
        state = "unknown"

    error_tail: list[str] = []
    if state == "failed" or has_fatal:
        fatal_idx = next((i for i, ln in enumerate(non_empty) if config.FATAL_LOG_RE.search(ln)), None)
        if fatal_idx is not None:
            error_tail = non_empty[max(0, fatal_idx - 2) : fatal_idx + 12]
        else:
            error_tail = non_empty[-12:]

    return {
        "session": session_name,
        "alive": alive,
        "exit_code": exit_code,
        "state": state,
        "completed_segments": len(completed_labels),
        "latest_progress": latest_progress,
        "has_fatal": has_fatal,
        "error_tail": error_tail,
        "log": display_log,
        "filtered_log": filtered_text,
        "noise_dropped": noise_dropped,
    }

def build_tmux_launch_command(
    session_name: str,
    remote_cmd: str,
    remote_root: str = "/root",
    *,
    log_dir: str | None = None,
) -> str:
    """生成 tmux 后台任务启动命令（纯函数）。

    为什么要把 remote_cmd base64 落地成脚本再跑：
    `tmux new-session -d -s name '<cmd>'` 靠单引号把命令括成一个参数，
    而我们的远端命令里既有单引号（`python -c '...'`）又有双引号，嵌套会当场破裂。
    base64 保证任意引号与变量原样落盘，再由 `bash -o pipefail` + `tee` 写到与 `cmd_logs` / `cmd_wait`
    完全同一份日志路径 `{log_dir}/{session_name}.log`，并把真实退出码落入 `{log_dir}/{session_name}.exit`。
    """
    if (
        not session_name
        or ".." in session_name
        or len(session_name) > 80
        or not config.TMUX_SESSION_NAME_RE.fullmatch(session_name)
    ):
        raise ValueError(
            f"tmux 会话名必须符合 ava-[A-Za-z0-9_.-]+（watchdog 靠 ava- 前缀判活跃，且拒绝特殊字符与路径穿越）: {session_name!r}"
        )
    target_root = remote_root.rstrip("/") or "/"
    target_log_dir = (log_dir or config.REMOTE_LOG_DIR).rstrip("/") or "/"
    script_path = f"{target_root}/.ava_task_{session_name}.sh"
    wrap_path = f"{target_root}/.ava_wrap_{session_name}.sh"
    log_path = remote_task_log_path(session_name, target_log_dir)
    exit_path = remote_task_exit_path(session_name, target_log_dir)
    encoded = base64.b64encode(remote_cmd.encode("utf-8")).decode("ascii")
    wrapper_body = (
        "set -o pipefail\n"
        f"bash {shlex.quote(script_path)} 2>&1 | tee {shlex.quote(log_path)}\n"
        "rc=${PIPESTATUS[0]}\n"
        f"printf '%s\\n' \"$rc\" > {shlex.quote(exit_path)}\n"
        "exit \"$rc\"\n"
    )
    wrap_encoded = base64.b64encode(wrapper_body.encode("utf-8")).decode("ascii")
    tmux_cmd_arg = f"bash {shlex.quote(wrap_path)}"
    return (
        f"mkdir -p {shlex.quote(target_root)} {shlex.quote(target_log_dir)} && "
        f"rm -f {shlex.quote(exit_path)} && "
        f"echo {encoded} | base64 -d > {shlex.quote(script_path)} && "
        f"chmod +x {shlex.quote(script_path)} && "
        f"echo {wrap_encoded} | base64 -d > {shlex.quote(wrap_path)} && "
        f"chmod +x {shlex.quote(wrap_path)} && "
        f"tmux kill-session -t {shlex.quote(session_name)} 2>/dev/null; "
        f"tmux new-session -d -s {shlex.quote(session_name)} {shlex.quote(tmux_cmd_arg)}"
    )

def parse_shard_spec(raw: str) -> tuple[int, int]:
    """校验 1-based 分片规格 `k/N`（纯函数，`1 <= k <= N`）。"""
    s = str(raw or "").strip()
    m = re.fullmatch(r"([1-9]\d*)/([1-9]\d*)", s)
    if not m:
        raise ValueError(f"非法分片规格 {raw!r}（须为 1-based k/N，例如 1/3）")
    k, n = int(m.group(1)), int(m.group(2))
    if k > n:
        raise ValueError(f"非法分片规格 {raw!r}：分片序号 {k} 大于总片数 {n}")
    return k, n

def parse_slots_arg(raw: str | Sequence[str]) -> list[str]:
    """解析并校验逗号分隔的多槽位名列表（纯函数）：去空白、校验字符集、拒绝 `auto` 与重复槽位。"""
    if isinstance(raw, str):
        parts = raw.split(",")
    else:
        parts = []
        for item in raw:
            parts.extend(str(item).split(","))
    if not parts or all(not p.strip() for p in parts):
        raise ValueError("--slots 不能为空（示例：--slots s1,s2,s3）")
    slots: list[str] = []
    seen: set[str] = set()
    for p in parts:
        tok = p.strip()
        if not tok:
            raise ValueError(f"--slots 含空槽位项：{raw!r}")
        norm = config.normalize_slot(tok, allow_auto=False)
        if norm in seen:
            raise ValueError(f"--slots 包含重复槽位：{norm!r}")
        seen.add(norm)
        slots.append(norm)
    return slots

def plan_sharded_slots(slots: str | Sequence[str]) -> list[tuple[str, str]]:
    """按输入顺序将多个槽位映射为 1-based 分片 `(slot, "k/N")` 列表（纯函数）。"""
    norm = parse_slots_arg(slots)
    n = len(norm)
    return [(slot, f"{k}/{n}") for k, slot in enumerate(norm, 1)]

def shard_pull_excludes() -> list[str]:
    """分片拉回 `03-audio/` 时的防御排除列表（纯函数）：绝不覆盖本地主 `manifest.json` 与 `corrections.json`。"""
    return ["manifest.json", "corrections.json", "attic/", ".tts*.lock"]

def shard_pull_whitelist_for_segments(segs: Sequence[Any], shard_spec: str) -> list[str]:
    """按全量段落列表与分片规格 `k/N` 计算该分片专属可拉回文件名白名单（纯函数，P0-2）。

    仅包含 `manifest.shard-k-of-N.json` 与本片 `seg-XX.wav`，彻底隔绝兄弟槽位旧音频、
    旧拆法残留 `manifest.shard-*-of-M.json` 及主 `manifest.json` / `corrections.json` / `attic/`。
    """
    from .. import tts as tts_mod

    k, n = parse_shard_spec(shard_spec)
    target = tts_mod.shard_segments(list(segs), k, n)
    return [tts_mod.shard_manifest_name(k, n), *(f"seg-{s.index:02d}.wav" for s in target)]

def shard_pull_allowed_files(ep_dir: Path, shard_spec: str) -> list[str]:
    """基于本地 `02-script.md` 计算分片 `k/N` 专属拉回文件白名单；缺稿件时诚实失败。"""
    from .. import tts as tts_mod

    script = ep_dir / "02-script.md"
    if not script.is_file():
        raise ValueError(f"找不到 {script}，无法计算分片 {shard_spec} 专属文件白名单（拒绝整目录盲拉）")
    segs = tts_mod.parse_script(script)
    return shard_pull_whitelist_for_segments(segs, shard_spec)

def build_drive_job_id(
    task: str,
    *,
    shard_spec: str | None = None,
    slot: str | None = None,
    now: datetime | None = None,
) -> str:
    """构造唯一 Drive 队列任务 ID（纯函数，Round-2 P0-1）：
    分片/多槽位在同一秒内依次提交时附带 `_s{k}of{n}` 与槽位后缀，避免 1 秒级时间戳撞车覆写前片。
    """
    ts = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    parts = [f"ep_{task}_{ts}"]
    if shard_spec:
        k, n = parse_shard_spec(shard_spec)
        parts.append(f"s{k}of{n}")
    if slot and slot != config.DEFAULT_SLOT:
        safe_slot = re.sub(r"[^A-Za-z0-9_-]+", "-", str(slot).strip()).strip("-")
        if safe_slot:
            parts.append(safe_slot[:24])
    return "_".join(parts)[:80]

def extract_shard_from_extra(extra_args: str | Sequence[str]) -> str | None:
    """从透传参数中提取并校验 `--shard k/N`（纯函数）；未指定返回 None。"""
    if not extra_args:
        return None
    if isinstance(extra_args, str):
        if not extra_args.strip():
            return None
        tokens = shlex.split(extra_args.strip())
    else:
        tokens = [str(t) for t in extra_args]
    found: str | None = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        val: str | None = None
        if tok == "--shard":
            if i + 1 >= len(tokens):
                raise ValueError("参数 --shard 缺少值")
            val = tokens[i + 1].strip()
            i += 2
        elif tok.startswith("--shard="):
            val = tok.split("=", 1)[1].strip()
            i += 1
        else:
            i += 1
            continue
        k, n = parse_shard_spec(val)
        canon = f"{k}/{n}"
        if found is not None and found != canon:
            raise ValueError(f"--shard 重复且冲突：{found} vs {canon}")
        found = canon
    return found

def validate_extra_args(extra_args: str | list[str]) -> str:
    """按 flag+值对白名单校验远端命令参数（Spec §2.4 Y3）。"""
    if not extra_args:
        return ""
    if isinstance(extra_args, str):
        if not extra_args.strip():
            return ""
        try:
            tokens = shlex.split(extra_args.strip())
        except ValueError as exc:
            raise ValueError(f"extra_args 无法解析: {exc}") from exc
    else:
        tokens = list(extra_args)

    validated: list[str] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        flag = token
        val: str | None = None
        if "=" in token and token.startswith("--"):
            flag, val = token.split("=", 1)

        if flag in config.EXTRA_ARG_RULES:
            if val is None:
                if i + 1 >= len(tokens):
                    raise ValueError(f"参数 {flag} 缺少值")
                val = tokens[i + 1]
                if val.startswith("--"):
                    raise ValueError(f"参数 {flag} 缺少值")
                i += 2
            else:
                i += 1
            pat = config.EXTRA_ARG_RULES[flag]
            if not re.fullmatch(pat, val.strip()):
                raise ValueError(f"参数 {flag} 的值非法: {val!r}")
            if flag == "--shard":
                parse_shard_spec(val.strip())
            validated.extend([flag, val.strip()])
        elif flag in config.EXTRA_ARG_BOOLEAN:
            if val is not None:
                raise ValueError(f"布尔旗标 {flag} 不得带值: {val!r}")
            validated.append(flag)
            i += 1
        else:
            raise ValueError(f"不支持或未授权的远端参数旗标: {flag}")

    return " ".join(shlex.quote(tok) for tok in validated)

def build_remote_run_command(
    task: str,
    ep_rel_path: str,
    remote_root: str = "/root/anime-video-agent",
    python: str = config.DEFAULT_REMOTE_PYTHON,
    extra_args: str = "",
    *,
    provider: str = "autodl",
    models_root: str | None = None,
    heartbeat_path: str | None = None,
) -> str:
    """生成远端安全执行命令（P0-1 首尾心跳，P2-5 probe 任务分支，支持 Colab 环境变量注入）。

    `python` 由调用方从配置现取（见 `remote_python`），**不在函数里读配置**：
    这样它仍是纯函数（可测），而「用哪个解释器」这件事只在一个地方决定。
    """
    task = validate_task_whitelist(task)
    hb = heartbeat_path or (config.COLAB_HEARTBEAT_PATH if provider != "autodl" else config.WATCHDOG_HEARTBEAT_PATH)
    env_parts: list[str] = list(_ml_quiet_env_parts())
    if provider != "autodl":
        env_parts.append(f"AVA_CLOUD_PROVIDER={shlex.quote(provider)}")
    if models_root:
        env_parts.append(f"AVA_REMOTE_MODELS={shlex.quote(models_root)}")
    env_prefix = (" ".join(env_parts) + " ") if env_parts else ""

    hb_q = shlex.quote(hb)
    root_q = shlex.quote(remote_root)
    py_q = shlex.quote(python)

    if task == "probe":
        # probe 探针任务：轻量级验证 GPU/Torch/环境，不拖入未移植的 TTS 模块
        audio_dir_q = shlex.quote(f"{ep_rel_path}/03-audio")
        probe_log_q = shlex.quote(f"{ep_rel_path}/03-audio/probe.log")
        cmd = (
            f"cd {root_q} && "
            f"touch {hb_q} && "
            f"mkdir -p {audio_dir_q} && "
            f"{env_prefix}{py_q} -c '"
            f"import torch; "
            f"print(f\"GPU Probe: torch={{torch.__version__}}, cuda={{torch.cuda.is_available()}}\")"
            f"' | tee {probe_log_q} && "
            f"touch {hb_q}"
        )
    elif task == "captions":
        # captions 专用分支（Spec §4.6 R1-r15）：
        # 调用 python -m pipeline.vindex captions，所有路径参数过 shlex.quote
        shots_dir = f"{ep_rel_path}/04-patch/shots"
        frames_dir = f"{ep_rel_path}/04-patch/frames"
        out_dir = f"{ep_rel_path}/04-patch/vindex"
        default_pool = re.sub(r'[^A-Za-z0-9_-]+', '-', Path(ep_rel_path).name) + "-patch"

        pool = default_pool
        keys: list[str] = []
        extra_flags: list[str] = []

        if extra_args:
            tokens = shlex.split(extra_args) if isinstance(extra_args, str) else list(extra_args)
            i = 0
            while i < len(tokens):
                t = tokens[i]
                if t.startswith("--"):
                    flag = t
                    eq_val: str | None = None
                    if "=" in t:
                        flag, eq_val = t.split("=", 1)
                    if flag in config.EXTRA_ARG_BOOLEAN:
                        if eq_val is not None:
                            raise ValueError(f"布尔参数 {flag} 不接受值: {t!r}")
                        extra_flags.append(flag)
                        i += 1
                    elif flag in config.EXTRA_ARG_RULES:
                        if flag == "--shard":
                            raise ValueError("参数 --shard 仅支持 tts 任务")
                        if eq_val is not None:
                            val = eq_val
                            step = 1
                        else:
                            if i + 1 >= len(tokens):
                                raise ValueError(f"参数 {flag} 缺少值")
                            val = tokens[i + 1]
                            step = 2
                        if not re.fullmatch(config.EXTRA_ARG_RULES[flag], val):
                            raise ValueError(f"参数 {flag} 的值非法: {val!r}")
                        if flag == "--shots-dir":
                            shots_dir = val
                        elif flag == "--frames-dir":
                            frames_dir = val
                        elif flag == "--out-dir":
                            out_dir = val
                        else:
                            extra_flags.extend([flag, val])
                        i += step
                    else:
                        raise ValueError(f"不支持或未授权的远端参数旗标: {flag}")
                else:
                    if not re.fullmatch(r'^[A-Za-z0-9_-]+$', t):
                        raise ValueError(f"非法池名或集键: {t!r}")
                    if pool == default_pool and not keys:
                        pool = t
                    else:
                        keys.append(t)
                    i += 1

        if not keys:
            keys = ["SP01"]

        key_str = " ".join(shlex.quote(k) for k in keys)
        flags_str = (" " + " ".join(shlex.quote(f) for f in extra_flags)) if extra_flags else ""
        cmd = (
            f"cd {root_q} && "
            f"touch {hb_q} && "
            f"{env_prefix}{py_q} -m pipeline.vindex captions {shlex.quote(pool)} {key_str} "
            f"--shots-dir {shlex.quote(shots_dir)} "
            f"--frames-dir {shlex.quote(frames_dir)} "
            f"--out-dir {shlex.quote(out_dir)}{flags_str} && "
            f"touch {hb_q}"
        )
    else:
        # tts 必须走云端覆盖层：本地 Mac 只有 mlx（qwen3_tts），云端只有 CUDA（indextts2），
        # 同一个 engine 字段喂不了两边。覆盖层只写差异，其余字段继承 voice.json。
        extra = " --config config/voice.cloud.json" if task == "tts" else ""
        if extra_args:
            validated = validate_extra_args(extra_args)
            if validated:
                shard_spec = extract_shard_from_extra(validated)
                if shard_spec is not None:
                    if task != "tts":
                        raise ValueError("参数 --shard 仅支持 tts 任务")
                    val_tokens = shlex.split(validated)
                    for tok in val_tokens:
                        flag = tok.split("=", 1)[0] if tok.startswith("--") else ""
                        if flag in ("--redo", "--apply-patch", "--allow-engine-mix"):
                            raise ValueError(
                                f"参数 --shard 与 {flag} 互斥（分片模式仅用于整期切片并行合成）"
                            )
                extra += f" {validated}"
        cmd = (
            f"cd {root_q} && "
            f"touch {hb_q} && "
            f"{env_prefix}{py_q} -m pipeline.{task} {shlex.quote(ep_rel_path)}{extra} && "
            f"touch {hb_q}"
        )
    return cmd

def build_sharded_run_plans(
    task: str,
    ep_rel_path: str,
    slots: str | Sequence[str],
    remote_root: str = "/root/anime-video-agent",
    python: str = config.DEFAULT_REMOTE_PYTHON,
    extra_args: str = "",
    *,
    provider: str = "autodl",
    models_root: str | None = None,
    heartbeat_path: str | None = None,
) -> list[dict[str, Any]]:
    """构造多槽位分片 TTS 远端执行计划（纯函数）：逐槽位分配 `k/N` 并复用白名单命令构造。"""
    norm_task = validate_task_whitelist(task)
    if norm_task != "tts":
        raise ValueError(f"--slots 多槽位分片当前仅支持 tts 任务，收到 {task!r}")
    validated_base = validate_extra_args(extra_args)
    if validated_base:
        base_tokens = shlex.split(validated_base)
        for tok in base_tokens:
            flag = tok.split("=", 1)[0] if tok.startswith("--") else ""
            if flag in config.SHARD_INCOMPATIBLE_FLAGS:
                raise ValueError(f"多槽位分片模式不得与 {flag} 同用")
    assignments = plan_sharded_slots(slots)
    total = len(assignments)
    plans: list[dict[str, Any]] = []
    for k, (slot, shard_spec) in enumerate(assignments, 1):
        combined = f"{validated_base} --shard {shard_spec}".strip()
        remote_cmd = build_remote_run_command(
            "tts",
            ep_rel_path,
            remote_root,
            python=python,
            extra_args=combined,
            provider=provider,
            models_root=models_root,
            heartbeat_path=heartbeat_path,
        )
        plans.append({
            "slot": slot,
            "shard": shard_spec,
            "shard_index": k,
            "shard_total": total,
            "session": "ava-tts",
            "extra_args": combined,
            "remote_cmd": remote_cmd,
        })
    return plans

# ---------------------------------------------------------------------------
# 第二节：SSH / Rsync 执行薄壳
# ---------------------------------------------------------------------------


def extract_cloud_flags_from_extra(extra: list[str]) -> tuple[str | None, str | None, list[str]]:
    """从透传参数 `extra` 里剥离 `--provider` 与 `--slot`/`--instance`（纯函数），避免进入白名单参数检查。"""
    found_provider: str | None = None
    found_slot: str | None = None
    rest: list[str] = []
    i = 0
    while i < len(extra):
        tok = extra[i]
        if tok in ("--provider", "--slot", "--instance"):
            if i + 1 >= len(extra):
                raise ValueError(f"{tok} 缺少值")
            val = extra[i + 1]
            if not str(val).strip():
                raise ValueError(f"{tok} 值不能为空")
            if tok == "--provider":
                if val not in config.VALID_PROVIDERS:
                    raise ValueError(f"不支持的云算力后端 {val!r}，可选: {', '.join(config.VALID_PROVIDERS)}")
                found_provider = val
            else:
                config.normalize_slot(val, allow_auto=False)
                found_slot = val
            i += 2
        elif tok.startswith("--provider="):
            val = tok.split("=", 1)[1]
            if not val.strip():
                raise ValueError("--provider 值不能为空")
            if val not in config.VALID_PROVIDERS:
                raise ValueError(f"不支持的云算力后端 {val!r}，可选: {', '.join(config.VALID_PROVIDERS)}")
            found_provider = val
            i += 1
        elif tok.startswith("--slot=") or tok.startswith("--instance="):
            val = tok.split("=", 1)[1]
            if not val.strip():
                raise ValueError(f"{tok.split('=', 1)[0]} 值不能为空")
            config.normalize_slot(val, allow_auto=False)
            found_slot = val
            i += 1
        else:
            rest.append(tok)
            i += 1
    return found_provider, found_slot, rest

def extract_slots_from_extra(extra: list[str]) -> tuple[str | None, list[str]]:
    """从 `cloud run` 的 `extra` 中剥离 `--slots`（纯函数），重复指定直接报错而非静默覆盖。"""
    found_slots: str | None = None
    rest: list[str] = []
    i = 0
    while i < len(extra):
        tok = extra[i]
        if tok == "--slots":
            if i + 1 >= len(extra):
                raise ValueError("--slots 缺少值")
            val = extra[i + 1]
            parse_slots_arg(val)
            if found_slots is not None:
                raise ValueError("--slots 不能重复指定")
            found_slots = val
            i += 2
        elif tok.startswith("--slots="):
            val = tok.split("=", 1)[1]
            parse_slots_arg(val)
            if found_slots is not None:
                raise ValueError("--slots 不能重复指定")
            found_slots = val
            i += 1
        else:
            rest.append(tok)
            i += 1
    return found_slots, rest

def strip_leading_remainder_sep(tokens: list[str]) -> list[str]:
    """剥离 `argparse.REMAINDER` 在控制旗标提取后残留的单个前导 `--` 分隔符（纯函数，P2-4）。"""
    if tokens and tokens[0] == "--":
        return list(tokens[1:])
    return list(tokens)

def extract_run_control_flags(
    extra: list[str],
) -> tuple[bool, bool, float | None, float | None, list[str]]:
    """从 `cloud run` 的 `extra` 中剥离 `--wait` / `--no-auto-sync` / `--wait-interval` / `--wait-timeout`（纯函数）。"""
    wait = False
    no_auto_sync = False
    wait_interval: float | None = None
    wait_timeout: float | None = None
    rest: list[str] = []
    i = 0
    while i < len(extra):
        tok = extra[i]
        if tok == "--wait":
            wait = True
            i += 1
        elif tok == "--no-auto-sync":
            no_auto_sync = True
            i += 1
        elif tok in ("--wait-interval", "--wait-timeout"):
            if i + 1 >= len(extra):
                raise ValueError(f"{tok} 缺少值")
            raw_v = extra[i + 1]
            try:
                num = float(raw_v)
            except ValueError as exc:
                raise ValueError(f"{tok} 必须是数字: {raw_v!r}") from exc
            if tok == "--wait-interval":
                if num <= 0:
                    raise ValueError(f"{tok} 必须大于 0: {raw_v!r}")
                wait_interval = num
            else:
                if num < 0:
                    raise ValueError(f"{tok} 不能为负数: {raw_v!r}")
                wait_timeout = num
            i += 2
        elif tok.startswith("--wait-interval=") or tok.startswith("--wait-timeout="):
            flag, raw_v = tok.split("=", 1)
            try:
                num = float(raw_v)
            except ValueError as exc:
                raise ValueError(f"{flag} 必须是数字: {raw_v!r}") from exc
            if flag == "--wait-interval":
                if num <= 0:
                    raise ValueError(f"{flag} 必须大于 0: {raw_v!r}")
                wait_interval = num
            else:
                if num < 0:
                    raise ValueError(f"{flag} 不能为负数: {raw_v!r}")
                wait_timeout = num
            i += 1
        else:
            rest.append(tok)
            i += 1
    return wait, no_auto_sync, wait_interval, wait_timeout, rest

def format_wait_progress_line(snap: dict[str, Any], *, elapsed_s: float) -> str:
    """格式化单次 `cloud wait` 进度行（纯函数，供桌面端 ticker 实时滚动显示）。"""
    state = snap["state"]
    segs = snap["completed_segments"]
    latest = snap.get("latest_progress") or ""
    parts = [f"[{int(elapsed_s)}s] {snap['session']} state={state}"]
    if segs > 0:
        parts.append(f"已完成 {segs} 段")
    if latest:
        parts.append(f"最新: {latest[:100]}")
    return " | ".join(parts)

def lib_dirs() -> tuple[str, str, str]:
    """(镜头表, 打标帧, 打标产物) 相对仓库根的路径：取自 shots / vindex 的常量，不另写一份。"""
    from .. import shots, vindex

    def rel(p: Path) -> str:
        return p.relative_to(paths.ROOT).as_posix()

    return rel(shots.SHOTS_DIR), rel(shots.FRAMES_DIR), rel(vindex.VINDEX_DIR)

def validate_lib_target(pool: str, keys: list[str]) -> list[str]:
    """池名与集键校验（纯函数）→ 去重后的集键。池名允许中文；集键 `SPnn` / `SxxEyy`，可逗号分隔。"""
    if (not pool or pool in (".", "..") or pool.startswith("-") or "/" in pool or "\\" in pool
            or any(c.isspace() or ord(c) < 32 for c in pool)):
        raise ValueError(f"池名不合法：{pool!r}（不能含 / 、空白或控制字符，不能以 - 开头）")
    out: list[str] = []
    for raw in keys:
        for k in (x.strip() for x in raw.split(",")):
            if not k:
                continue
            if not config.LIB_KEY.fullmatch(k):
                raise ValueError(f"集键不合法：{k!r}（写 SP01、SP100 或 S01E01）")
            if k not in out:
                out.append(k)
    if not out:
        raise ValueError("没有给集键：要打哪些集写在命令里（如 SP01 SP02）")
    return out

def lib_missing_inputs(pool: str, keys: list[str], dirs: tuple[str, str, str], root: Path) -> list[str]:
    """本地缺的打标输入（纯函数）→ 给人看的行；空表示齐全。"""
    shots_rel, frames_rel, _ = dirs
    miss: list[str] = []
    for k in keys:
        if not (root / shots_rel / f"{pool}_{k}.json").is_file():
            miss.append(f"{k}：没有镜头表 {shots_rel}/{pool}_{k}.json（先 shots build）")
        cap = root / frames_rel / f"{pool}_{k}_cap"
        if not cap.is_dir() or not any(cap.iterdir()):
            miss.append(f"{k}：没有打标帧 {frames_rel}/{pool}_{k}_cap/（先 shots caption-frames {pool} {k}）")
    return miss

def build_lib_up_pairs(pool: str, keys: list[str], remote_root: str,
                       dirs: tuple[str, str, str], root: Path) -> list[tuple[str, str]]:
    """上行 (src, dst) 清单（纯函数）：镜头表文件 + 打标帧目录（src 带尾斜杠、dst 不带，同 build_sync_up_files）。"""
    shots_rel, frames_rel, _ = dirs
    pairs: list[tuple[str, str]] = []
    for k in keys:
        pairs.append((str(root / shots_rel / f"{pool}_{k}.json"), f"{remote_root}/{shots_rel}/{pool}_{k}.json"))
        pairs.append((f"{root / frames_rel / f'{pool}_{k}_cap'}/", f"{remote_root}/{frames_rel}/{pool}_{k}_cap"))
    return pairs

def build_lib_captions_command(
    pool: str,
    keys: list[str],
    remote_root: str,
    python: str = config.DEFAULT_REMOTE_PYTHON,
    *,
    batch: int | None = None,
    limit: int | None = None,
    confirm_cost: bool = False,
    provider: str = "autodl",
    models_root: str | None = None,
    heartbeat_path: str | None = None,
) -> str:
    """远端打标命令（纯函数）：首尾心跳，与 build_remote_run_command 同口径；目录用 vindex 默认值。"""
    hb = heartbeat_path or (config.COLAB_HEARTBEAT_PATH if provider != "autodl" else config.WATCHDOG_HEARTBEAT_PATH)
    env_parts: list[str] = list(_ml_quiet_env_parts())
    if provider != "autodl":
        env_parts.append(f"AVA_CLOUD_PROVIDER={shlex.quote(provider)}")
    if models_root:
        env_parts.append(f"AVA_REMOTE_MODELS={shlex.quote(models_root)}")
    env_prefix = (" ".join(env_parts) + " ") if env_parts else ""
    flags = ""
    if batch is not None:
        flags += f" --batch {int(batch)}"
    if limit is not None:
        flags += f" --limit {int(limit)}"
    if confirm_cost:
        flags += " --confirm-cost"
    hb_q = shlex.quote(hb)
    return (
        f"cd {shlex.quote(remote_root)} && "
        f"touch {hb_q} && "
        f"{env_prefix}{shlex.quote(python)} -m pipeline.vindex captions {shlex.quote(pool)} "
        f"{' '.join(shlex.quote(k) for k in keys)}{flags} && "
        f"touch {hb_q}"
    )

def lib_target(args: argparse.Namespace) -> list[str]:
    try:
        return validate_lib_target(args.pool, list(args.keys))
    except ValueError as exc:
        raise SystemExit(f"FAIL {exc}") from exc

def session_target(
    args: argparse.Namespace,
    *attrs: str,
    default: str = "ava-tts",
    strip_log_suffix: bool = False,
) -> str:
    raw: Any = None
    for attr in attrs:
        val = getattr(args, attr, None)
        if val is not None:
            raw = val
            break
    if raw is None:
        raw = default
    try:
        return validate_session_name(raw, strip_log_suffix=strip_log_suffix)
    except ValueError as exc:
        raise SystemExit(f"FAIL {exc}") from exc
