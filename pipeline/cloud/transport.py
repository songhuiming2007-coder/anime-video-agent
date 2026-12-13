"""SSH / Rsync 执行薄壳、远端探针、会话与账簿状态持久化。"""

from __future__ import annotations
import argparse
from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
import fcntl
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from .. import cloud_colab_boot, cloud_colab_cli, cloud_drive, paths
from . import config, ssh_plan, task_plan


def remote_code_drift(host: str, cfg_global: dict, *, provider: str | None = None) -> dict[str, list[str]] | str:
    """远端与本地代码比对：成功返回 compare_code_manifest 的结果；核对不了返回原因字符串。"""
    st = config.provider_settings(cfg_global, provider) if provider else cfg_global
    remote_root = str(st.get("remote_root", "/root/anime-video-agent"))
    py = config.remote_python(cfg_global, provider=provider)
    res = ssh(ssh_plan.build_code_manifest_cmd(remote_root, py), host=host, check=False, timeout=90)
    try:
        remote = json.loads(res.stdout.strip().splitlines()[-1]) if res.returncode == 0 else None
    except (ValueError, IndexError):
        remote = None
    if not isinstance(remote, dict):
        return f"远端清单没算出来（returncode={res.returncode}，{(res.stderr or '').strip()[:200] or '无输出'}）"
    if not remote:
        return f"远端 {remote_root} 下一个代码文件都没有（仓库不在？先 cloud fix-env）"
    return ssh_plan.compare_code_manifest(ssh_plan.code_manifest(paths.ROOT), remote)

def check_remote_drift(host: str, cfg_global: dict, provider: str) -> dict[str, list[str]] | str:
    """兼容仅接受两参 (host, cfg_global) 的测试桩，仅非 AutoDL 后端传入 provider。"""
    if provider == "autodl":
        return remote_code_drift(host, cfg_global)
    return remote_code_drift(host, cfg_global, provider=provider)

def resolve_drive_root(st: dict, prof: dict) -> Path | None:
    """获取 colab-drive 的本地挂载根目录（profile 配置优先，其次自动探测 Google Drive for Desktop）。"""
    raw = prof.get("drive_root")
    if raw:
        return Path(os.path.expanduser(str(raw)))
    return cloud_drive.detect_drive_root(str(prof.get("drive_queue_subpath") or st.get("drive_queue_subpath") or "ava_cloud"))

def _resolve_provider_for_existing_slot(
    cfg_global: dict,
    cfg_local: dict,
    default_provider: str,
    slot: str,
    *,
    cloud_dir: Path | None = None,
) -> str:
    """当未传 `--provider` 且默认后端不存在该命名槽位时，从活跃会话或已配置槽位反查唯一后端。"""
    slots_map = ((cfg_local.get("profiles") or {}).get(default_provider) or {}).get("slots") or {}
    default_sess_exists = (
        (cloud_dir / "sessions" / f"{default_provider}_{config.normalize_slot(slot)}.json").exists()
        if cloud_dir is not None
        else session_file_for(default_provider, slot, migrate=False).exists()
    )
    if slot in slots_map or default_sess_exists:
        return default_provider

    sess_matches = sorted({
        str(s["provider"]) for s in list_active_sessions(cloud_dir=cloud_dir)
        if s.get("slot") == slot and str(s.get("provider") or "") in config.VALID_PROVIDERS
    })
    if len(sess_matches) == 1:
        return sess_matches[0]
    if len(sess_matches) > 1:
        raise SystemExit(
            f"FAIL 多个后端存在槽位 {slot!r} 的活跃会话 ({', '.join(sess_matches)})，请显式传入 --provider"
        )

    cfg_matches = [
        p for p in config.VALID_PROVIDERS
        if isinstance((((cfg_local.get("profiles") or {}).get(p) or {}).get("slots") or {}).get(slot), dict)
    ]
    if len(cfg_matches) == 1:
        return cfg_matches[0]
    if len(cfg_matches) > 1:
        raise SystemExit(
            f"FAIL 多个后端均配置了槽位 {slot!r} ({', '.join(cfg_matches)})，请显式传入 --provider"
        )
    return default_provider

def resolve_effective_cloud_provider_for_agent(
    prov_flag: str | None,
    slot_flag: str | None,
    subcommand: str | None,
    *,
    root: Path | None = None,
) -> str:
    """为 Agent 审查与审批卡解析命令实际命中的云端后端（含 `AVA_CLOUD_SLOT` 与跨后端既有命名槽位反查）。"""
    if prov_flag:
        return prov_flag
    try:
        cfg_dir = (Path(root) / "config") if root is not None else None
        cdir = (Path(root) / "data" / "cloud") if root is not None else None
        cfg_g, cfg_l = config.load_cloud_config(config_dir=cfg_dir) if cfg_dir is not None else config.load_cloud_config()
        eff_prov = config.resolve_provider(cfg_g, cfg_l, None)
        try:
            eff_slot, _ = config.resolve_slot(slot_flag, allow_auto=True)
        except ValueError:
            eff_slot = (slot_flag or "").strip() or config.DEFAULT_SLOT
        if (
            not os.environ.get("AVA_CLOUD_PROVIDER", "").strip()
            and eff_slot
            and eff_slot not in (config.DEFAULT_SLOT, "auto")
            and subcommand not in ("up", "connect", "use", None)
        ):
            try:
                eff_prov = _resolve_provider_for_existing_slot(
                    cfg_g, cfg_l, eff_prov, eff_slot, cloud_dir=cdir
                )
            except SystemExit:
                pass
        return eff_prov
    except Exception:
        return "autodl"

def cloud_context_impl(
    args: argparse.Namespace | None = None,
    *,
    cli_provider: str | None = None,
    cli_slot: str | None = None,
    allow_auto_slot: bool = False,
    prefer_existing_slot: bool = True,
) -> dict[str, Any]:
    """统一解析当前命令的提供商与槽位上下文。"""
    cfg_global, cfg_local = config.load_cloud_config()
    raw_cli = cli_provider if cli_provider is not None else getattr(args, "provider", None)
    raw_slot = cli_slot if cli_slot is not None else getattr(args, "slot", None)
    try:
        provider = config.resolve_provider(cfg_global, cfg_local, raw_cli)
        slot, slot_explicit = config.resolve_slot(raw_slot, allow_auto=allow_auto_slot)
    except ValueError as exc:
        raise SystemExit(f"FAIL {exc}") from exc
    if (
        prefer_existing_slot
        and raw_cli is None
        and not os.environ.get("AVA_CLOUD_PROVIDER", "").strip()
        and slot_explicit
        and slot not in (config.DEFAULT_SLOT, "auto")
    ):
        provider = _resolve_provider_for_existing_slot(cfg_global, cfg_local, provider, slot)
    st = config.provider_settings(cfg_global, provider)
    rpaths = config.provider_remote_paths(cfg_global, provider)
    lookup_slot = config.DEFAULT_SLOT if slot == "auto" else slot
    prof = config.provider_profile(cfg_local, provider, slot=lookup_slot)
    host = config.provider_ssh_host(cfg_global, cfg_local, provider, slot=lookup_slot)
    unit = config.billing_unit_of(cfg_global, provider)
    drive_root = resolve_drive_root(st, prof) if provider == "colab-drive" else None
    return {
        "cfg_global": cfg_global,
        "cfg_local": cfg_local,
        "provider": provider,
        "slot": slot,
        "slot_explicit": slot_explicit,
        "settings": st,
        "rpaths": rpaths,
        "profile": prof,
        "host": host,
        "unit": unit,
        "drive_root": drive_root,
    }

def require_drive_root_impl(ctx: dict[str, Any]) -> Path:
    """确保 colab-drive 的本地 Drive 目录可用；不可达则给出明确指引并 SystemExit。"""
    drive_root = ctx.get("drive_root")
    if not cloud_drive.is_drive_reachable(drive_root):
        slot = str(ctx.get("slot") or config.DEFAULT_SLOT)
        subpath = "ava_cloud" if slot == config.DEFAULT_SLOT else f"ava_cloud_{slot}"
        slot_flag = f" --slot {slot}" if slot != config.DEFAULT_SLOT else ""
        hint = (
            f"当前 drive_root={drive_root}"
            if drive_root is not None
            else "未探测到 Google Drive for Desktop 挂载盘（~/Library/CloudStorage/GoogleDrive-*/My Drive）"
        )
        raise SystemExit(
            f"FAIL colab-drive 队列目录不可用（{hint}）。\n"
            f"     修法: python -m pipeline.cloud connect --provider colab-drive{slot_flag} --drive-root \"<GoogleDrive同步目录>/{subpath}\""
        )
    assert drive_root is not None
    return drive_root

def require_local_cloudflared(prof: dict) -> None:
    """若 Colab SSH 配置采用 cloudflared ProxyCommand，先检查本机是否已装 cloudflared。"""
    if prof.get("proxy_type") == "cloudflared" and not shutil.which("cloudflared"):
        raise SystemExit(
            "FAIL 本机未安装 cloudflared（Colab Cloudflare 隧道需要 ProxyCommand cloudflared）。\n"
            "     修法（macOS）: brew install cloudflared\n"
            "     或切换零隧道队列模式: python -m pipeline.cloud use colab-drive"
        )

def _ssh_host(cfg_local: dict, provider: str | None = None, *, slot: str = config.DEFAULT_SLOT) -> str:
    """获取 SSH 连接目标 Host 别名（定义在 data/cloud/ssh_config，没有该文件时走 ~/.ssh/config）。"""
    p = provider or "autodl"
    prof = config.provider_profile(cfg_local, p, slot=slot)
    return str(prof.get("ssh_host") or config.default_slot_ssh_host(p, slot))

def ssh_config_file() -> Path:
    """`cloud connect` 生成的 ssh 配置（D102）。在 data/ 下：本机事实，不进 git。"""
    return paths.DATA / "cloud" / "ssh_config"

def known_hosts_file() -> Path:
    return paths.DATA / "cloud" / "known_hosts"

def ssh_base() -> list[str]:
    """所有 ssh 调用的开头：有 `data/cloud/ssh_config` 就 `-F` 指向它，没有就退回旧行为（~/.ssh/config）。

    每次调用现查文件：connect 重写之后，下一条 ssh 立刻连新实例。
    """
    try:
        present = ssh_config_file().is_file()
    except OSError:
        present = False
    return ["ssh", "-F", str(ssh_config_file())] if present else ["ssh"]

def ssh(
    cmd: str,
    host: str = "autodl",
    check: bool = True,
    timeout: int = 60,
    capture_output: bool = True,
) -> subprocess.CompletedProcess:
    """subprocess 封装 ssh。

    Host 是 ssh_config 里的 autodl 别名（ControlMaster 复用在 config 层解决，代码不重复造）。
    """
    ssh_args = [*ssh_base(), "-o", "BatchMode=yes", host, cmd]
    res = subprocess.run(
        ssh_args,
        capture_output=capture_output,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if check and res.returncode != 0:
        err = res.stderr.strip() if res.stderr else f"Exit code {res.returncode}"
        raise SystemExit(f"FAIL 远端 SSH 执行失败: {err}\n     命令: {cmd}")
    return res

def _colab_cli_proxy_target_for_host(host: str) -> tuple[Path, str, str | None] | None:
    """从 `data/cloud/ssh_config` 解析该 Host 是否走 `cloud_colab_cli proxy`，返回 `(sessions_file, session_name, cli_bin)`。"""
    cfg_path = ssh_config_file()
    try:
        if not cfg_path.is_file():
            return None
        lines = cfg_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    in_host = False
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        low = s.lower()
        if low.startswith("host "):
            aliases = s.split()[1:]
            in_host = host in aliases
            continue
        if low.startswith("match "):
            in_host = False
            continue
        if in_host and low.startswith("proxycommand "):
            pc = s.split(None, 1)[1]
            if "pipeline.cloud_colab_cli" not in pc or " proxy " not in f" {pc} ":
                return None
            try:
                toks = shlex.split(pc)
            except ValueError:
                return None
            cfg_val = None
            sess_val = None
            cli_bin_val = None
            for i, tok in enumerate(toks):
                if tok == "--config" and i + 1 < len(toks):
                    cfg_val = toks[i + 1]
                elif tok.startswith("--config="):
                    cfg_val = tok.split("=", 1)[1]
                elif tok == "--session" and i + 1 < len(toks):
                    sess_val = toks[i + 1]
                elif tok.startswith("--session="):
                    sess_val = tok.split("=", 1)[1]
                elif tok == "--cli-bin" and i + 1 < len(toks):
                    cli_bin_val = toks[i + 1]
                elif tok.startswith("--cli-bin="):
                    cli_bin_val = tok.split("=", 1)[1]
            if cfg_val and sess_val:
                return Path(cfg_val), sess_val, cli_bin_val
            return None
    return None

def is_ssh_reachable(host: str = "autodl", *, cleanup_stale: bool = True) -> bool:
    """探测 SSH 连通性（colab_cli 槽位先查本地 sessions.json，离线零网络秒返 False）。"""
    proxy_target = _colab_cli_proxy_target_for_host(host)
    if proxy_target is not None:
        sessions_file, sess_name, _cli_bin = proxy_target
        if not cloud_colab_cli.session_exists_in_store(sessions_file, sess_name):
            return False
    try:
        res = ssh("true", host=host, check=False, timeout=8)
        if res.returncode == 0:
            return True
    except Exception:
        pass
    if cleanup_stale and proxy_target is not None:
        sessions_file, sess_name, cli_bin = proxy_target
        age_s = cloud_colab_cli.sessions_store_age_seconds(sessions_file)
        if age_s is not None and age_s >= cloud_colab_cli.STALE_USAGE_GRACE_S:
            cli_cmd = cloud_colab_cli.resolve_colab_cli_command(explicit_bin=cli_bin)
            if cli_cmd is not None:
                usage = cloud_colab_cli.query_colab_usage(
                    sessions_file=sessions_file, cli_cmd=cli_cmd, timeout_s=8
                )
                if usage is not None and usage.get("active_assignments") == 0:
                    cloud_colab_cli.remove_session_from_store(sessions_file, sess_name)
    return False

ORIGINAL_IS_SSH_REACHABLE = is_ssh_reachable

def probe_reachable_with_retry(host: str, *, should_retry: bool = False) -> bool:
    """SSH 连通探测：对已有活跃会话做一次短暂退避重试，防 cloudflared 瞬断误判离线。"""
    if is_ssh_reachable(host):
        return True
    if should_retry:
        time.sleep(2)
        return is_ssh_reachable(host)
    return False

def remote_active_tasks(host: str = "autodl") -> list[str]:
    """查询远端正在运行的 ava-* 后台 tmux 任务列表（纯查询，~8 行，Spec §4.3 r10）。"""
    tmux_check = ssh("tmux ls 2>/dev/null | grep '^ava-' || true", host=host, check=False)
    return [ln.split(":")[0].strip() for ln in tmux_check.stdout.splitlines() if ln.strip().startswith("ava-")]

def run_rsync(
    src: str,
    dst: str,
    extra_excludes: list[str] | None = None,
    *,
    only_files: list[str] | None = None,
) -> subprocess.CompletedProcess:
    """执行安全 rsync 增量同步。

    当 `only_files` 给定（分片拉回白名单模式，P0-2）时，在防御排除之后仅 `--include` 白名单内的
    顶层文件并以 `--exclude *` 封口，绝不同步兄弟槽位旧音频、旧拆法分片清单或主 `manifest.json`。
    """
    excludes = [
        "*.local.json",
        ".git",
        "__pycache__",
        "*.pyc",
        ".DS_Store",
    ]
    if extra_excludes:
        excludes.extend(extra_excludes)

    filter_args: list[str] = []
    for ex in excludes:
        filter_args.extend(["--exclude", ex])
    if only_files is not None:
        for fname in only_files:
            filter_args.extend(["--include", fname])
        filter_args.extend(["--exclude", "*"])

    # Round-2 P2-2：only_files 模式要求 src 目录以 `/` 结尾，否则 macOS openrsync 会把目录本身排除导致静默拉回 0 文件
    eff_src = src if (only_files is None or src.endswith("/")) else f"{src}/"

    cmd = [
        "rsync",
        "-avz",
        "--partial",
        "--checksum",
        "-e",
        " ".join(shlex.quote(a) for a in ssh_base()),
        *filter_args,
        eff_src,
        dst,
    ]
    # D184：macOS 自带 openrsync 输出中文路径时可能吐出非标准 UTF-8 字节序列，
    # 裸 text=True 会抛 UnicodeDecodeError 中断 lib-push/lib-pull；统一宽容解码不吞退出码。
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")

ORIGINAL_RUN_RSYNC = run_rsync

# ---------------------------------------------------------------------------
# 第三节：CLI 命令实现
# ---------------------------------------------------------------------------


def get_active_session_file() -> Path:
    paths.require_data()
    cloud_dir = paths.DATA / "cloud"
    cloud_dir.mkdir(parents=True, exist_ok=True)
    return cloud_dir / "active_session.json"

_ORIGINAL_GET_ACTIVE_SESSION_FILE = get_active_session_file

def get_sessions_dir() -> Path:
    paths.require_data()
    sdir = paths.DATA / "cloud" / "sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    return sdir

def _infer_provider_slot_from_filename(stem: str) -> tuple[str, str]:
    for p in sorted(config.VALID_PROVIDERS, key=len, reverse=True):
        prefix = f"{p}_"
        if stem.startswith(prefix):
            return p, stem[len(prefix):] or config.DEFAULT_SLOT
    return "autodl", config.DEFAULT_SLOT

def migrate_legacy_active_session(
    cloud_dir: Path | None = None,
    *,
    fallback_provider: str = "autodl",
) -> Path | None:
    """将旧版单文件 `active_session.json` 迁移到 `sessions/<provider>_<slot>.json`（幂等）。"""
    cdir = cloud_dir or (paths.DATA / "cloud")
    legacy = cdir / "active_session.json"
    if not legacy.exists():
        return None
    sdir = cdir / "sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(legacy.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("active_session.json root must be object")
    except Exception:
        dest = sdir / f"{fallback_provider}_{config.DEFAULT_SLOT}.json"
        if not dest.exists():
            os.replace(legacy, dest)
        return dest

    prov = str(data.get("provider") or fallback_provider)
    if prov not in config.VALID_PROVIDERS:
        prov = fallback_provider
    try:
        slot = config.normalize_slot(data.get("slot"))
    except ValueError:
        slot = config.DEFAULT_SLOT
    data.setdefault("provider", prov)
    data.setdefault("slot", slot)
    dest = sdir / f"{prov}_{slot}.json"
    if not dest.exists():
        paths.atomic_write(dest, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    legacy.unlink()
    return dest

def session_file_for(
    provider: str,
    slot: str = config.DEFAULT_SLOT,
    *,
    migrate: bool = False,
) -> Path:
    """定位指定后端与槽位的会话文件（兼容测试 monkeypatch `get_active_session_file`）。"""
    norm_slot = config.normalize_slot(slot)
    if get_active_session_file is not _ORIGINAL_GET_ACTIVE_SESSION_FILE:
        legacy_mock = get_active_session_file()
        if norm_slot == config.DEFAULT_SLOT:
            return legacy_mock
        sdir = legacy_mock.parent / "sessions"
        if migrate:
            sdir.mkdir(parents=True, exist_ok=True)
        return sdir / f"{provider}_{norm_slot}.json"

    paths.require_data()
    cloud_dir = paths.DATA / "cloud"
    sdir = cloud_dir / "sessions"
    if migrate:
        migrate_legacy_active_session(cloud_dir, fallback_provider="autodl")
        return sdir / f"{provider}_{norm_slot}.json"

    target = sdir / f"{provider}_{norm_slot}.json"
    if target.exists():
        return target
    legacy = cloud_dir / "active_session.json"
    if norm_slot == config.DEFAULT_SLOT and legacy.exists():
        try:
            data = json.loads(legacy.read_text(encoding="utf-8"))
            if isinstance(data, dict) and str(data.get("provider") or "autodl") == provider:
                return legacy
        except Exception:
            return legacy
    return target

def list_active_sessions(cloud_dir: Path | None = None) -> list[dict[str, Any]]:
    """只读列出当前所有活跃会话（同时读取 `sessions/*.json` 与未迁移的 `active_session.json`）。"""
    candidates: list[Path] = []
    if cloud_dir is not None:
        sdir = cloud_dir / "sessions"
        if sdir.is_dir():
            candidates.extend(sorted(p for p in sdir.glob("*.json") if not p.name.startswith(".")))
        legacy = cloud_dir / "active_session.json"
        if legacy.is_file():
            candidates.append(legacy)
    elif get_active_session_file is not _ORIGINAL_GET_ACTIVE_SESSION_FILE:
        legacy_mock = get_active_session_file()
        sdir = legacy_mock.parent / "sessions"
        if sdir.is_dir():
            candidates.extend(sorted(p for p in sdir.glob("*.json") if not p.name.startswith(".")))
        if legacy_mock.is_file():
            candidates.append(legacy_mock)
    else:
        paths.require_data()
        resolved_cloud_dir = paths.DATA / "cloud"
        sdir = resolved_cloud_dir / "sessions"
        if sdir.is_dir():
            candidates.extend(sorted(p for p in sdir.glob("*.json") if not p.name.startswith(".")))
        legacy = resolved_cloud_dir / "active_session.json"
        if legacy.is_file():
            candidates.append(legacy)

    sessions: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for p in candidates:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                continue
        except Exception as exc:
            print(f"WARN 会话文件损坏已跳过 ({p.name}): {exc}", file=sys.stderr)
            continue
        if p.parent.name == "sessions":
            inf_p, inf_s = _infer_provider_slot_from_filename(p.stem)
        else:
            inf_p, inf_s = "autodl", config.DEFAULT_SLOT
        prov = str(data.get("provider") or inf_p)
        slot = str(data.get("slot") or inf_s)
        key = (prov, slot)
        if key in seen:
            continue
        seen.add(key)
        entry = dict(data)
        entry["provider"] = prov
        entry["slot"] = slot
        entry["_file"] = p
        sessions.append(entry)
    return sessions

def _state_lock_dir(explicit_dir: Path | None = None) -> Path:
    if explicit_dir is not None:
        return explicit_dir
    if get_active_session_file is not _ORIGINAL_GET_ACTIVE_SESSION_FILE:
        return get_active_session_file().parent
    paths.require_data()
    return paths.DATA / "cloud"

@contextlib.contextmanager
def cloud_state_lock(lock_dir: Path | None = None) -> Iterator[None]:
    """跨线程 + 跨进程串行保护 `cloud.local.json`、`ssh_config` 与 `ledger.jsonl` 的读改写。"""
    target_dir = _state_lock_dir(lock_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    lock_path = target_dir / ".state.lock"
    with config.STATE_RLOCK:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

def get_ledger_file() -> Path:
    paths.require_data()
    cloud_dir = paths.DATA / "cloud"
    cloud_dir.mkdir(parents=True, exist_ok=True)
    return cloud_dir / "ledger.jsonl"

def append_ledger_entry(entry: dict[str, Any]) -> Path:
    lfile = get_ledger_file()
    with cloud_state_lock(lfile.parent):
        with lfile.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    return lfile

def rewrite_ledger_lines(mutator: Callable[[list[str]], tuple[list[str], dict]]) -> tuple[Path, dict]:
    lfile = get_ledger_file()
    with cloud_state_lock(lfile.parent):
        lines = lfile.read_text(encoding="utf-8").splitlines() if lfile.exists() else []
        new_lines, entry = mutator(lines)
        paths.atomic_write(lfile, "\n".join(new_lines) + "\n")
    return lfile, entry

def settle_replaced_session(
    sfile: Path,
    cfg_global: dict,
    *,
    provider: str,
    slot: str,
    reachable: bool,
    reason: str,
) -> bool:
    """在 `--recreate` 或 `connect` 覆盖前先把旧会话文件结算入账簿，防止时长/费用丢失。"""
    if not sfile.exists():
        return False
    try:
        sdata = json.loads(sfile.read_text(encoding="utf-8"))
        if not isinstance(sdata, dict):
            return False
    except Exception:
        return False

    sp = str(sdata.get("provider") or provider)
    unit = str(sdata.get("billing_unit") or config.billing_unit_of(cfg_global, sp))
    st = config.provider_settings(cfg_global, sp)
    mode = str(sdata.get("mode") or "gpu")
    gpu_name = sdata.get("gpu")
    r_key = "rate_cu" if unit == "cu" else "rate_cny"
    reported = float(sdata[r_key]) if isinstance(sdata.get(r_key), (int, float)) else None
    rate, est_note = config.session_rate(cfg_global, mode, gpu_name, reported, provider=sp)
    budget = float(st.get("budget_per_episode_cu", 1.5) if unit == "cu" else st.get("budget_per_episode_cny", 0.35))
    up_epoch = float(sdata.get("up_epoch", time.time()))
    duration_sec = int(max(time.time() - up_epoch, 0))
    cost_val = config.calculate_session_cost(duration_sec, rate)
    down_time = datetime.now().strftime("%H:%M:%S")
    notes = [reason]
    if not reachable:
        notes.append("实例在结算前已停止响应（gpu_seconds 为上界估计）")
    if est_note:
        notes.append(est_note)
    entry = config.format_ledger_entry(
        session_id=str(sdata.get("session") or f"manual_{datetime.now().strftime('%Y%m%d_%H%M%S')}"),
        up_time=str(sdata.get("up") or down_time),
        down_time=down_time,
        gpu_seconds=duration_sec,
        cost_cny=cost_val,
        episode=sdata.get("episode"),
        tasks=list(sdata.get("tasks") or []),
        budget_cny=budget,
        mode=mode,
        note="；".join(notes),
        gpu=gpu_name,
        rate_cny=rate,
        provider=sp,
        billing_unit=unit,
        slot=str(sdata.get("slot") or slot),
    )
    lfile = append_ledger_entry(entry)
    sfile.unlink(missing_ok=True)
    print(f"[*] 已自动结算并归档被替换会话 {entry['session']}（{sp}:{slot}, 时长 {duration_sec}s）→ {lfile}")
    return True

def ensure_models_link(host: str, cfg_global: dict) -> bool:
    """远端建 / 核模型软链（D102 第三节 B），打印一行结论；返回是否可用。"""
    fs = config.fs_models_dir(cfg_global)
    tmp = cfg_global.get("remote_models", "/root/autodl-tmp/models")
    res = ssh(ssh_plan.models_link_script(fs, tmp), host=host, check=False)
    tag, desc, ok = ssh_plan.evaluate_models_link(res.stdout, fs, tmp)
    print(f"{tag:<5} [MODELS] {desc}")
    return ok

def forget_known_host(conn: dict) -> None:
    """作废项目 known_hosts 里这个「主机:端口」的旧密钥。

    AutoDL 各实例共用同一个 connect 主机、按端口区分，端口回收后会分给别的实例；
    connect 本身表示人换了一台实例，旧密钥留着只会让 accept-new 当场拒连。
    """
    kh = known_hosts_file()
    if not kh.is_file():
        return
    if conn.get("proxy_type") == "colab_cli":
        return
    if conn.get("proxy_type") == "cloudflared":
        subprocess.run(["ssh-keygen", "-R", conn["server"], "-f", str(kh)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    else:
        subprocess.run(["ssh-keygen", "-R", f"[{conn['server']}]:{int(conn['port'])}", "-f", str(kh)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")

def close_ssh_control_master(host: str) -> None:
    """主动退出指定别名的旧 ControlMaster 复用连接，防止换机/停机后复用到半开旧套接字。"""
    if not ssh_config_file().is_file():
        return
    try:
        subprocess.run(
            [*ssh_base(), "-O", "exit", host],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        pass

def reserve_auto_slot(cfg_global: dict, provider: str) -> tuple[str, Path]:
    """在状态锁下原子分配并占位首个空闲槽位，防止并发 `--slot auto` 撞到同一槽位。"""
    lock_dir = _state_lock_dir()
    with cloud_state_lock(lock_dir):
        _, fresh_local = config.load_cloud_config()
        active_all = list(list_active_sessions())
        now = time.time()
        prefix = f".alloc_{provider}_"
        for p in sorted(lock_dir.glob(f"{prefix}*.lock")):
            stem = p.name.removesuffix(".lock")
            res_slot = stem[len(prefix):]
            try:
                meta = json.loads(p.read_text(encoding="utf-8"))
                ts = float(meta.get("ts") or 0)
            except Exception:
                ts = 0.0
            if now - ts < 600 and res_slot:
                active_all.append({"provider": provider, "slot": res_slot})
            else:
                p.unlink(missing_ok=True)

        if provider == "colab-drive":
            st = config.provider_settings(cfg_global, "colab-drive")

            def _reach(_alias: str) -> bool:
                prof = config.provider_profile(fresh_local, "colab-drive", slot=config.DEFAULT_SLOT)
                dr = resolve_drive_root(st, prof)
                if not dr or not cloud_drive.is_drive_reachable(dr):
                    return False
                hb = cloud_drive.parse_worker_heartbeat(dr)
                return bool(hb and hb.get("online"))
        else:
            _reach = is_ssh_reachable

        chosen = ssh_plan.allocate_auto_slot(
            fresh_local,
            provider,
            active_all,
            is_reachable_fn=_reach,
            cfg_global=cfg_global,
        )
        rpath = lock_dir / f".alloc_{provider}_{chosen}.lock"
        paths.atomic_write(rpath, json.dumps({"provider": provider, "slot": chosen, "ts": now, "pid": os.getpid()}))
        return chosen, rpath

def apply_ssh_profile_connection(
    cfg_global: dict,
    local: dict,
    f_local: Path,
    provider: str,
    conn: dict,
    *,
    alias: str | None = None,
    slot: str = config.DEFAULT_SLOT,
    reject_duplicate_target: bool = False,
) -> tuple[dict, str, str]:
    """在状态锁保护下重新读取最新 `cloud.local.json` 并合并连接配置，重绘 `data/cloud/ssh_config`。"""
    norm_slot = config.normalize_slot(slot)
    if conn.get("proxy_type") == "colab_cli":
        sess = conn.get("colab_session") or cloud_colab_cli.colab_session_name_for_slot(norm_slot)
        endpoint = f"colab-cli:{sess}"
    elif conn.get("proxy_type") == "cloudflared":
        endpoint = f"{conn['user']}@{conn['server']}"
    else:
        endpoint = f"{conn['user']}@{conn['server']}:{conn['port']}"
    with cloud_state_lock():
        latest_local = json.loads(f_local.read_text(encoding="utf-8")) if f_local.exists() else dict(local)
        if reject_duplicate_target:
            for other_s in config.list_configured_slots(latest_local, provider):
                if other_s == norm_slot:
                    continue
                if config.connection_target(latest_local, provider=provider, slot=other_s) == endpoint:
                    raise SystemExit(
                        f"FAIL 目标 {endpoint} 已绑定在 {provider} 槽位 {other_s!r}；"
                        "将同一实例绑定到多个槽位会导致 hold/unassign 互相干扰。\n"
                        f"     若要操作该实例请直接使用 `--slot {other_s}`。"
                    )
        resolved_alias = alias or str(
            config.provider_profile(latest_local, provider, slot=norm_slot).get("ssh_host")
            or config.default_slot_ssh_host(provider, norm_slot, cfg_global)
        )
        merged = ssh_plan.merge_profile_connection(latest_local, provider, conn, ssh_host=resolved_alias, slot=norm_slot)
        paths.atomic_write(f_local, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
        ssh_config_file().parent.mkdir(parents=True, exist_ok=True)
        close_ssh_control_master(resolved_alias)
        forget_known_host(conn)
        rendered = (
            ssh_plan.render_all_ssh_configs(cfg_global, merged, known_hosts_file())
            or ssh_plan.render_ssh_config(resolved_alias, conn, known_hosts_file(), slot=norm_slot)
        )
        paths.atomic_write(ssh_config_file(), rendered)
    return merged, resolved_alias, endpoint

def wait_colab_unassign_disconnect(
    host: str,
    *,
    timeout_s: float = 28.0,
    poll_s: float = 2.0,
) -> bool:
    """等待旧 Colab 运行时响应 `.ava_unassign` 哨兵并断开隧道，防 --recreate 抢开时撞上旧内核。"""
    max_polls = max(1, int(timeout_s / max(0.1, poll_s)))
    for _ in range(max_polls):
        time.sleep(poll_s)
        if not is_ssh_reachable(host):
            return True
    return False

def remote_boot_epoch(host: str, now_epoch: float) -> float | None:
    """远端本次开机的本地时刻：now − /proc/uptime。读不出为 None（调用方按「不能沿用」处理）。"""
    res = ssh("cat /proc/uptime", host=host, check=False)
    try:
        return now_epoch - float(res.stdout.split()[0])
    except (ValueError, IndexError):
        return None

def watchdog_supports_hold(host: str, watchdog_path: str = config.REMOTE_WATCHDOG_PATH) -> bool:
    return ssh(f"grep -q hold_active {watchdog_path}", host=host, check=False).returncode == 0

def preflight_remote_capacity(host: str, remote_root: str, remote_ep_dir: str,
                              sync_pairs) -> None:
    """上行前的远端余量 pre-flight（Spec §4.6）。

    **为什么单开一条闸：仓库里所有 `df` 都只查数据盘 `autodl-tmp`**
    （doctor:920 / status:1216），但上行实际落在**系统盘**——远端 `data/` 是
    `/root/anime-video-agent/data` 的实体目录，`config/cloud.json` 的 `remote_data`
    是有意不接线的。于是 doctor 会打「数据盘空间充足 ✓」的同时，让全季帧
    （~550MB）或 2h Live（~1GB）把系统盘写满。判据一直在回答另一个问题。

    失败模式的代价不是钱（停机不计数）：是**那次开机任务跑到一半才炸**。
    所以放在入闸处拒，而不是等 rsync 写爆。
    """
    upload_bytes = ssh_plan.sync_pairs_bytes(sync_pairs)
    if upload_bytes <= 0:
        return
    res = ssh(
        f"df -BG {shlex.quote(remote_ep_dir)} | tail -1 | awk '{{print $4}}' | tr -d 'G'",
        host=host, check=False,
    )
    verdict, detail = ssh_plan.evaluate_upload_capacity(upload_bytes, res.stdout)
    if verdict == "ok":
        print(f"  ✓ 远端余量充足：{detail}")
        return
    if verdict == "unknown":
        print(f"WARN 无法确认远端余量（{detail}），继续上行", file=sys.stderr)
        return
    cleanup_cmd = "cloud clean-frames（需确认；清的是可秒级重抽的 *_cap 打标帧）"
    raise SystemExit(
        f"FAIL 远端目标盘余量不足，拒绝上行：{detail}\n"
        f"     上行落在 {remote_ep_dir}，而远端 data/ 在**系统盘**上\n"
        f"     （config/cloud.json 的 remote_data 有意未接线）。两条修法任选：\n"
        f"       ① 清掉上一轮打标帧（本地 shots caption-frames 可秒级重抽）：\n"
        f"          {cleanup_cmd}\n"
        f"       ② 全季打标前把远端 data/ 改道数据盘（一次性）：cloud relocate-data（需确认，幂等）\n"
        f"     详情：docs/dev/postmortems/workflow-history.md「云端中间物」"
    )

def remote_maintenance(args: argparse.Namespace, script_of, label: str) -> int:
    """relocate-data / clean-frames 共用的前置：实例可达、没有活跃任务，再执行脚本。"""
    ctx = cloud_context_impl(args)
    if ctx["provider"] == "colab-drive":
        print(f"[*] {label} 仅适用于 SSH 挂载实例，colab-drive 队列模式无需此维护操作。")
        return 0
    require_local_cloudflared(ctx["profile"])
    host = ctx["host"]
    rpaths = ctx["rpaths"]
    remote_root = rpaths["remote_root"]
    if not is_ssh_reachable(host):
        raise SystemExit("FAIL 实例不可达/已关机，请先运行 cloud up 开启实例")
    active = remote_active_tasks(host)
    if active:
        raise SystemExit(f"FAIL 远端还有任务在跑（{', '.join(active)}），{label}会动到它在用的数据——等它结束再来")
    script = script_of(remote_root) if label != "远端 data/ 改道数据盘" else ssh_plan.relocate_data_script(remote_root, rpaths["remote_data_disk"])
    print(f"[*] {label}：{host}\n    {script}")
    res = ssh(script, host=host, check=False, timeout=600)
    out = (res.stdout or "").strip()
    print(out)
    if res.returncode == 3 and "CONFLICT" in out:
        raise SystemExit(f"FAIL 数据盘上已有 {rpaths['remote_data_disk']}/data（上次挪到一半？），不覆盖不合并——交人看")
    if res.returncode != 0:
        raise SystemExit(f"FAIL {label}失败（退出码 {res.returncode}）：{(res.stderr or '').strip()[:300]}")
    return 0

def sync_code_to_remote(host: str, cfg_global: dict, provider: str, remote_root: str) -> tuple[bool, list[str]]:
    """把本地 pipeline/ config/（不含 *.local.json）pyproject.toml 推到远端并复核哈希。"""
    for item in config.CODE_SYNC_ITEMS:
        res = run_rsync(
            str(paths.ROOT / item) + ("/" if item.endswith("/") else ""),
            f"{host}:{remote_root}/{item}",
        )
        if res.returncode != 0:
            raise SystemExit(f"FAIL 同步 {item} 失败: {res.stderr.strip()}")
        print(f"  ✓ 已同步 {item}")
    return ssh_plan.code_drift_lines(check_remote_drift(host, cfg_global, provider))

def ensure_remote_code_synced(
    host: str,
    cfg_global: dict,
    provider: str,
    remote_root: str,
    *,
    auto_sync: bool = True,
) -> None:
    """核查远端代码漂移；存在漂移且允许自动同步、远端无活跃任务时无缝先 sync-code。"""
    code_ok, code_lines = ssh_plan.code_drift_lines(check_remote_drift(host, cfg_global, provider))
    if code_ok:
        return
    if not auto_sync:
        raise SystemExit("FAIL 没开跑：" + "\n     ".join(code_lines))
    active = remote_active_tasks(host=host)
    if active:
        raise SystemExit(
            f"FAIL 没开跑：远端代码有漂移，但当前有活跃任务（{', '.join(active)}），"
            "无法自动 sync-code（跑完再同步，避免把正在跑的任务写半新半旧）。\n"
            "     " + "\n     ".join(code_lines)
        )
    print(f"[*] 检测到远端代码漂移（{code_lines[0]}），自动执行 sync-code...")
    synced_ok, synced_lines = sync_code_to_remote(host, cfg_global, provider, remote_root)
    if not synced_ok:
        raise SystemExit("FAIL 自动 sync-code 后远端代码仍不一致：" + "\n     ".join(synced_lines))
    print("[OK] 远端代码已自动同步一致。")

def verify_launched_task_alive(
    host: str,
    session_name: str,
    log_dir: str,
    remote_root: str,
    *,
    wait_s: float | None = None,
) -> dict[str, Any] | None:
    """`cloud run` / `lib-captions` 拉起 tmux 后的短时存活探针：秒挂立刻返回 FAIL 根因，绝不假报 [OK]。"""
    if wait_s is None:
        wait_s = config.STARTUP_PROBE_WAIT_S
    if wait_s > 0:
        time.sleep(wait_s)
    probe_cmd = task_plan.build_remote_task_probe_cmd(session_name, log_dir, remote_root, lines=60)
    res = ssh(probe_cmd, host=host, check=False, timeout=20)
    if res.returncode != 0:
        return None
    return task_plan.parse_remote_task_snapshot(res.stdout, session_name=session_name)

def note_session_task(
    task: str,
    label: str,
    *,
    provider: str = "autodl",
    slot: str = config.DEFAULT_SLOT,
    tts_shard: str | None = None,
) -> None:
    """把任务记进对应后端与槽位的活跃会话文件；文件坏了只警告，不挡远端执行。"""
    sfile = session_file_for(provider, slot, migrate=False)
    if not sfile.exists():
        return
    if sfile.name == "active_session.json":
        sfile = session_file_for(provider, slot, migrate=True)
    try:
        sdata = json.loads(sfile.read_text(encoding="utf-8"))
        sdata.setdefault("tasks", [])
        if task not in sdata["tasks"]:
            sdata["tasks"].append(task)
        sdata["episode"] = label
        if task == "tts":
            if tts_shard:
                sdata["tts_shard"] = tts_shard
            else:
                sdata.pop("tts_shard", None)
        paths.atomic_write(sfile, json.dumps(sdata, ensure_ascii=False, indent=2))
    except Exception as e:
        print(f"WARN 会话文件损坏，本次任务未记账（不影响远端执行）: {e}", file=sys.stderr)

def session_tts_shard(provider: str, slot: str) -> str | None:
    """读取槽位活跃会话记录的 `tts_shard`（如 `"1/3"`）；无或损坏返回 None。"""
    sfile = session_file_for(provider, slot, migrate=False)
    if not sfile.exists():
        return None
    try:
        raw = json.loads(sfile.read_text(encoding="utf-8")).get("tts_shard")
        if isinstance(raw, str) and raw.strip():
            k, n = task_plan.parse_shard_spec(raw)
            return f"{k}/{n}"
    except Exception:
        return None
    return None

def session_tasks(provider: str, slot: str) -> list[str]:
    """读取槽位活跃会话记录的 `tasks` 列表；无或损坏返回空列表。"""
    sfile = session_file_for(provider, slot, migrate=False)
    if not sfile.exists():
        return []
    try:
        tasks = json.loads(sfile.read_text(encoding="utf-8")).get("tasks", [])
        return [str(x) for x in tasks] if isinstance(tasks, list) else []
    except Exception:
        return []

def cloud_context(*args: Any, **kwargs: Any):
    return cloud_context_impl(*args, **kwargs)

def require_drive_root(*args: Any, **kwargs: Any):
    return require_drive_root_impl(*args, **kwargs)

def ssh_host(*args: Any, **kwargs: Any):
    return _ssh_host(*args, **kwargs)
