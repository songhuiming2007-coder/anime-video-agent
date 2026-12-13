"""SSH 配置渲染、槽位守卫、代码漂移清单、看门狗与维护脚本纯函数。"""

from __future__ import annotations
import base64
from collections.abc import Callable, Iterator, Mapping, Sequence
import hashlib
import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any
from .. import cloud_colab_boot, cloud_colab_cli, cloud_drive, paths
from . import config


DEFAULT_HOLD_SECONDS = 7200

def parse_login_command(text: str) -> dict[str, Any]:
    """解析控制台复制来的 SSH 登录指令（纯函数）：`ssh -p <端口> <用户>@<主机>` → {server, port, user}。

    认 `-p 端口` / `-p端口`、`-l 用户`、夹在中间的 `-o 选项` 与其他带值选项；缺端口、缺主机、
    多个主机或字符不合法一律 ValueError，消息里列出已经认出来的部分，方便人对照原文。
    缺端口不补 22：AutoDL 的登录指令总带 `-p`，缺了说明复制不完整。
    """
    try:
        tokens = shlex.split(text.strip())
    except ValueError as exc:
        raise ValueError(f"登录指令无法分词：{exc}") from exc
    found: dict[str, Any] = {}
    targets: list[str] = []
    if not tokens or tokens[0] != "ssh":
        raise ValueError(f"登录指令要以 ssh 开头，实际开头是 {tokens[0] if tokens else '（空）'!r}")
    i = 1
    while i < len(tokens):
        t = tokens[i]
        if t.startswith("-") and len(t) >= 2:
            opt, inline = t[1], t[2:]
            if opt in config.SSH_VALUED_OPTS:
                if inline:
                    val = inline
                    i += 1
                elif i + 1 < len(tokens):
                    val = tokens[i + 1]
                    i += 2
                else:
                    raise ValueError(f"选项 -{opt} 缺值；已认出：{found or '无'}")
                if opt == "p":
                    found["port"] = val
                elif opt == "l":
                    found["user"] = val
            else:
                i += 1
            continue
        targets.append(t)
        i += 1
    if len(targets) != 1:
        raise ValueError(f"要恰好一个「用户@主机」，实际 {targets or '没有'}；已认出：{found or '无'}")
    target = targets[0]
    if "@" in target:
        found["user"], found["server"] = target.rsplit("@", 1)
    else:
        found["server"] = target
    missing = [k for k in ("server", "port", "user") if not found.get(k)]
    if missing:
        raise ValueError(f"登录指令缺 {'、'.join(missing)}；已认出：{found}")
    port_s = str(found["port"])
    if not port_s.isdigit() or not 1 <= int(port_s) <= 65535:
        raise ValueError(f"端口不合法：{port_s!r}；已认出：{found}")
    if not config.LOGIN_HOST_RE.match(found["server"]):
        raise ValueError(f"主机名含不允许的字符：{found['server']!r}")
    if not config.LOGIN_USER_RE.match(found["user"]):
        raise ValueError(f"用户名含不允许的字符：{found['user']!r}")
    return {"server": found["server"], "port": int(port_s), "user": found["user"]}

def parse_colab_connect_target(text: str) -> dict[str, Any]:
    """解析 Colab 连接目标（纯函数）：支持 cloudflared 隧道、SSH `-p` 指令或 bare hostname。

    支持形态：
    1. `ssh -o ProxyCommand="cloudflared access ssh --hostname %h" root@xxx.trycloudflare.com`
    2. `root@xxx.trycloudflare.com` / `xxx.trycloudflare.com` / `https://xxx.trycloudflare.com`
    3. `ssh -p <端口> <用户>@<主机>`（与 AutoDL TCP 隧道相同，委托 parse_login_command）
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("Colab 连接目标不能为空")

    # 形态 2：bare host / URL（不含 ssh 前缀，含 trycloudflare.com）
    if not raw.startswith("ssh ") and " " not in raw:
        cleaned = raw
        if "://" in cleaned:
            cleaned = cleaned.split("://", 1)[1]
        cleaned = cleaned.split("/", 1)[0]
        user = "root"
        host = cleaned
        if "@" in cleaned:
            user, host = cleaned.rsplit("@", 1)
        if not config.LOGIN_HOST_RE.match(host):
            raise ValueError(f"Colab 主机名含不允许的字符：{host!r}")
        if not config.LOGIN_USER_RE.match(user):
            raise ValueError(f"Colab 用户名含不允许的字符：{user!r}")
        return {"server": host, "port": 22, "user": user, "proxy_type": "cloudflared"}

    # 形态 1：带 cloudflared ProxyCommand 的 ssh 命令（通常不带 -p）
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        raise ValueError(f"Colab 登录指令无法分词：{exc}") from exc

    has_cloudflared = any("cloudflared" in t or "trycloudflare.com" in t for t in tokens)
    if has_cloudflared and "-p" not in tokens and not any(t.startswith("-p") and len(t) > 2 for t in tokens):
        if tokens[0] != "ssh":
            raise ValueError(f"登录指令要以 ssh 开头，实际开头是 {tokens[0]!r}")
        targets: list[str] = []
        user_opt: str | None = None
        i = 1
        while i < len(tokens):
            t = tokens[i]
            if t.startswith("-") and len(t) >= 2:
                opt, inline = t[1], t[2:]
                if opt in config.SSH_VALUED_OPTS:
                    val = inline if inline else (tokens[i + 1] if i + 1 < len(tokens) else None)
                    if val is None:
                        raise ValueError(f"选项 -{opt} 缺值")
                    if opt == "l":
                        user_opt = val
                    i += 1 if inline else 2
                else:
                    i += 1
                continue
            targets.append(t)
            i += 1
        if len(targets) != 1:
            raise ValueError(f"要恰好一个「用户@主机」，实际 {targets or '没有'}")
        target = targets[0]
        user, host = target.rsplit("@", 1) if "@" in target else (user_opt or "root", target)
        if not config.LOGIN_HOST_RE.match(host):
            raise ValueError(f"主机名含不允许的字符：{host!r}")
        if not config.LOGIN_USER_RE.match(user):
            raise ValueError(f"用户名含不允许的字符：{user!r}")
        return {"server": host, "port": 22, "user": user, "proxy_type": "cloudflared"}

    # 形态 3：标准 TCP SSH (`ssh -p ...`)
    conn = parse_login_command(raw)
    conn["proxy_type"] = "direct"
    return conn

def merge_local_connection(local: dict, conn: dict) -> dict:
    """把连接三项并进 cloud.local.json 的内容（纯函数）：只改 server / port / user，其余键与顺序原样。"""
    out = dict(local)
    for k in ("server", "port", "user"):
        out[k] = conn[k]
    return out

def _apply_conn_fields(
    prof: dict[str, Any],
    provider: str,
    conn: dict,
    ssh_host: str | None,
    default_alias: str,
) -> dict[str, Any]:
    """将连接字段合入单个 profile/slot 字典（纯函数）。"""
    updated = dict(prof)
    if provider == "colab-drive":
        updated.update(conn)
        return updated
    for k in ("server", "port", "user"):
        if k in conn:
            updated[k] = conn[k]
    for opt_key in (
        "proxy_type",
        "notebook_url",
        "browser_profile",
        "colab_session",
        "ssh_identity",
        "colab_gpu",
        "boot_mode",
        "cli_bin",
    ):
        if conn.get(opt_key):
            updated[opt_key] = conn[opt_key]
    if conn.get("proxy_type") == "colab_cli":
        # 切换至 google-colab-cli 通道时清理旧 cloudflared 域名与端口，避免脏字段混淆
        updated["server"] = str(conn.get("server") or cloud_colab_cli.COLAB_CLI_HOST)
        updated["user"] = str(conn.get("user") or cloud_colab_cli.COLAB_CLI_USER)
        updated.pop("port", None)
    if ssh_host:
        updated["ssh_host"] = ssh_host
    else:
        updated.setdefault("ssh_host", default_alias)
    return updated

def merge_profile_connection(
    local: dict,
    provider: str,
    conn: dict,
    ssh_host: str | None = None,
    *,
    slot: str = config.DEFAULT_SLOT,
) -> dict:
    """把指定后端（及槽位）的连接信息写入 `cloud.local.json`（纯函数），互不覆盖其他后端或槽位。"""
    norm_slot = config.normalize_slot(slot)
    out = dict(local)
    if norm_slot != config.DEFAULT_SLOT:
        profiles = dict(out.get("profiles") or {})
        prov_dict = dict(profiles.get(provider) or {})
        slots_map = dict(prov_dict.get("slots") or {})
        s_prof = dict(slots_map.get(norm_slot) or {})
        default_alias = config.default_slot_ssh_host(provider, norm_slot)
        slots_map[norm_slot] = _apply_conn_fields(s_prof, provider, conn, ssh_host, default_alias)
        prov_dict["slots"] = slots_map
        profiles[provider] = prov_dict
        out["profiles"] = profiles
        return out

    if provider == "autodl":
        out = merge_local_connection(out, conn)
        if ssh_host:
            out["ssh_host"] = ssh_host
        if "profiles" in out:
            profiles = dict(out.get("profiles") or {})
            prof = dict(profiles.get("autodl") or {})
            for k in ("server", "port", "user"):
                prof[k] = conn[k]
            prof["ssh_host"] = ssh_host or out.get("ssh_host", "autodl")
            profiles["autodl"] = prof
            out["profiles"] = profiles
        return out

    profiles = dict(out.get("profiles") or {})
    prof = dict(profiles.get(provider) or {})
    profiles[provider] = _apply_conn_fields(prof, provider, conn, ssh_host, "ava-colab")
    out["profiles"] = profiles
    return out

def merge_active_provider(local: dict, provider: str) -> dict:
    """切换 `cloud.local.json` 的 `active_provider`（纯函数），保留所有 profiles。"""
    if provider not in config.VALID_PROVIDERS:
        raise ValueError(f"不支持的云算力后端 {provider!r}，可选: {', '.join(config.VALID_PROVIDERS)}")
    out = dict(local)
    out["active_provider"] = provider
    return out

def _render_ssh_host_block(
    alias: str,
    conn: dict,
    known_hosts: Path,
    *,
    slot: str = config.DEFAULT_SLOT,
) -> str:
    """生成单个 Host 块（纯函数），位于 `Include ~/.ssh/config` 之前以钉死实例地址、主机密钥与槽位 ControlPath。"""
    proxy_type = conn.get("proxy_type")
    if proxy_type == "colab_cli":
        sess_name = str(conn.get("colab_session") or cloud_colab_cli.colab_session_name_for_slot(slot))
        sessions_file = cloud_colab_cli.colab_cli_sessions_file()
        identity = conn.get("ssh_identity")
        cli_bin = conn.get("cli_bin")
        proxy_cmd = cloud_colab_cli.build_colab_proxy_command(
            sess_name,
            sessions_file,
            identity=identity,
            cli_bin=cli_bin,
        )
        lines = [
            f"Host {alias}",
            f"    HostName {conn.get('server') or cloud_colab_cli.COLAB_CLI_HOST}",
            f"    User {conn.get('user') or cloud_colab_cli.COLAB_CLI_USER}",
            f"    ProxyCommand {proxy_cmd}",
        ]
        if identity:
            lines.append(f'    IdentityFile "{identity}"')
            lines.append("    IdentitiesOnly yes")
        lines.extend([
            f"    ControlPath {config.slot_control_path(slot)}",
            "    StrictHostKeyChecking no",
            f"    UserKnownHostsFile {os.devnull}",
            "    LogLevel ERROR",
        ])
        return "\n".join(lines) + "\n"

    lines = [
        f"Host {alias}",
        f"    HostName {conn['server']}",
        f"    User {conn.get('user', 'root')}",
    ]
    if proxy_type == "cloudflared":
        lines.append("    ProxyCommand cloudflared access ssh --hostname %h")
    else:
        lines.append(f"    Port {int(conn['port'])}")
    lines.extend([
        f"    ControlPath {config.slot_control_path(slot)}",
        "    StrictHostKeyChecking accept-new",
        f'    UserKnownHostsFile "{known_hosts}"',
    ])
    return "\n".join(lines) + "\n"

def _render_ssh_mux_defaults_block(alias: str, conn: dict) -> str:
    """生成位于 `Include ~/.ssh/config` 之后的默认复用与心跳块（纯函数）。

    OpenSSH 对同名指令采用先匹配优先：放在 Include 之后可让用户在 `~/.ssh/config` 中显式覆写
    ControlMaster / ControlPersist / ServerAliveInterval，未配置时则自动生效默认复用与心跳保活。
    """
    pt = conn.get("proxy_type")
    if pt == "colab_cli":
        persist = config.SSH_COLAB_CLI_CONTROL_PERSIST_S
    elif pt == "cloudflared":
        persist = config.SSH_CLOUDFLARED_CONTROL_PERSIST_S
    else:
        persist = config.SSH_CONTROL_PERSIST_S
    return "\n".join([
        f"Host {alias}",
        "    ControlMaster auto",
        f"    ControlPersist {persist}",
        f"    ServerAliveInterval {config.SSH_SERVER_ALIVE_INTERVAL_S}",
        f"    ServerAliveCountMax {config.SSH_SERVER_ALIVE_COUNT_MAX}",
    ]) + "\n"

def render_ssh_config(
    alias: str,
    conn: dict,
    known_hosts: Path,
    *,
    slot: str = config.DEFAULT_SLOT,
) -> str:
    """生成 `data/cloud/ssh_config`（纯函数）。

    - `StrictHostKeyChecking accept-new`：新实例第一次连接自动记下主机密钥，之后密钥变了照常拒绝；
    - 主机密钥记在项目自己的 known_hosts，不写用户的 ~/.ssh/known_hosts；
    - 中段 `Match all` + `Include ~/.ssh/config`：沿用用户原有的密钥与自定义复用设置；
      OpenSSH 先匹配优先，前面的 HostName / Port / User / ControlPath 优先于 ~/.ssh/config，
      后面的默认 ControlMaster / ControlPersist / ServerAlive 仅在用户未显式配置时兜底生效。
    """
    return (
        "# 由 python -m pipeline.cloud connect 生成（D102），换实例时重写；手改会被下次 connect 覆盖\n"
        + _render_ssh_host_block(alias, conn, known_hosts, slot=slot)
        + "\nMatch all\nInclude ~/.ssh/config\n\n"
        + _render_ssh_mux_defaults_block(alias, conn)
    )

def render_all_ssh_configs(cfg_global: dict, cfg_local: dict, known_hosts: Path) -> str:
    """为所有已配置连接的 SSH 后端与槽位（autodl / colab）生成多 Host 块 `ssh_config`（纯函数）。"""
    blocks: list[str] = []
    mux_blocks: list[str] = []
    seen_aliases: set[str] = set()
    for p in ("autodl", "colab"):
        for slot in config.list_configured_slots(cfg_local, p):
            prof = config.provider_profile(cfg_local, p, slot=slot)
            if prof.get("proxy_type") == "colab_cli":
                if not prof.get("colab_session") and not prof.get("server"):
                    continue
            else:
                if not prof.get("server") or not prof.get("user"):
                    continue
                if prof.get("proxy_type") != "cloudflared" and not prof.get("port"):
                    continue
            alias = str(prof.get("ssh_host") or config.default_slot_ssh_host(p, slot, cfg_global))
            if alias in seen_aliases:
                continue
            seen_aliases.add(alias)
            blocks.append(_render_ssh_host_block(alias, prof, known_hosts, slot=slot))
            mux_blocks.append(_render_ssh_mux_defaults_block(alias, prof))
    if not blocks:
        return ""
    return (
        "# 由 python -m pipeline.cloud connect 生成（D102 / Colab），换实例时重写；手改会被下次 connect 覆盖\n"
        + "\n".join(blocks)
        + "\nMatch all\nInclude ~/.ssh/config\n\n"
        + "\n".join(mux_blocks)
    )

def known_colab_tunnel_hosts(
    cfg_local: dict,
    active_sessions: Sequence[dict[str, Any]] = (),
    *,
    exclude_slot: str | None = None,
) -> set[str]:
    """收集已知 Colab 隧道主机名（活跃会话 + 已配置槽位），供 auto_boot 过滤防止抓错旧/并发隧道（纯函数）。"""
    hosts: set[str] = set()
    for slot in config.list_configured_slots(cfg_local, "colab"):
        if exclude_slot is not None and slot == exclude_slot:
            continue
        prof = config.provider_profile(cfg_local, "colab", slot=slot)
        srv = str(prof.get("server") or "").strip()
        if "trycloudflare.com" in srv:
            hosts.add(cloud_colab_boot.normalize_tunnel_host(srv))
    for sess in active_sessions:
        if str(sess.get("provider") or "") != "colab":
            continue
        if exclude_slot is not None and str(sess.get("slot") or config.DEFAULT_SLOT) == exclude_slot:
            continue
        tgt = str(sess.get("target") or "").strip()
        if "trycloudflare.com" in tgt:
            hosts.add(cloud_colab_boot.normalize_tunnel_host(tgt))
    return hosts

def allocate_auto_slot(
    cfg_local: dict,
    provider: str,
    active_sessions: Sequence[dict[str, Any]],
    *,
    is_reachable_fn: Callable[[str], bool] | None = None,
    cfg_global: dict | None = None,
) -> str:
    """为 `--slot auto` 分配首个空闲槽位（纯函数）：优先 default，被占或在线则按 gpu2..gpu64 递增。"""
    busy_slots = {
        str(s.get("slot") or config.DEFAULT_SLOT)
        for s in active_sessions
        if str(s.get("provider") or "autodl") == provider
    }
    candidates = [config.DEFAULT_SLOT, *(f"gpu{i}" for i in range(2, 65))]
    for cand in candidates:
        if cand in busy_slots:
            continue
        if cand == config.DEFAULT_SLOT and is_reachable_fn is not None:
            prof = config.provider_profile(cfg_local, provider, slot=cand)
            if prof.get("server") or prof.get("drive_root"):
                alias = config.provider_ssh_host(cfg_global or {}, cfg_local, provider, slot=cand)
                if provider != "colab-drive" and is_reachable_fn(alias):
                    continue
        return cand
    raise RuntimeError("无可用自动槽位（gpu2–gpu64 均被占用）")

def evaluate_slot_busy_guard(
    *,
    provider: str,
    slot: str,
    host: str,
    slot_explicit: bool,
    action: str,
    active_tasks: Sequence[str],
    hold: tuple[int, int, int] | None,
    recreate: bool = False,
    online: bool = False,
) -> str | None:
    """槽位防误覆盖护栏（纯函数）：槽位正跑任务、保活中或仍在线时，拦截不安全的覆盖操作。"""
    hold_active = hold is not None and hold[2] < hold[1]
    tasks_list = [str(t) for t in active_tasks if str(t)]
    if not tasks_list and not hold_active and not (action == "connect" and online):
        return None

    reasons: list[str] = []
    if tasks_list:
        reasons.append(f"活跃后台任务: {', '.join(tasks_list)}")
    if hold is not None and hold_active:
        rem_min = max((hold[1] - hold[2]) // 60, 0)
        reasons.append(f"保活 hold 中（剩余约 {rem_min} 分钟）")
    if not reasons and action == "connect" and online:
        reasons.append("原实例仍在线计费中，尚未 down 结算释放")
    reason_str = "；".join(reasons)

    if action == "connect":
        down_slot = f" --slot {slot}" if slot != config.DEFAULT_SLOT else ""
        return (
            f"FAIL 槽位 {slot!r}（{provider}, {host}）当前正在运行中（{reason_str}），"
            "拒绝直接覆盖连接导致原实例失联变成孤儿计费！\n"
            f"     如要再开一台并发实例，请指定新槽位：\n"
            f"       python -m pipeline.cloud connect \"<登录指令>\" --provider {provider} --slot <新槽位名>\n"
            f"     或自动分配新槽位：--slot auto\n"
            f"     如确实不再需要原实例，请先释放：python -m pipeline.cloud down --provider {provider}{down_slot}"
        )

    if action == "up" and recreate:
        return (
            f"FAIL 槽位 {slot!r}（{provider}, {host}）当前正在运行中（{reason_str}），"
            "拒绝 --recreate 重建以免中断任务并造成孤儿计费。\n"
            f"     如要再开一台并发 GPU，请改用：\n"
            f"       python -m pipeline.cloud up --provider {provider} --slot <新槽位名>  # 或 --slot auto"
        )

    if action == "up" and not slot_explicit:
        return (
            f"FAIL 默认槽位 ({slot}, {provider}, {host}) 当前正忙（{reason_str}），"
            "不带 --slot 执行 up 可能误覆盖或混淆实例。\n"
            f"     可选操作：\n"
            f"       1. 再开一台并发 GPU（推荐）：python -m pipeline.cloud up --provider {provider} --slot <名称>  # 如 tts / captions / --slot auto\n"
            f"       2. 查看所有槽位状态：python -m pipeline.cloud status\n"
            f"       3. 如确认只是刷新/沿用该槽位本身：python -m pipeline.cloud up --provider {provider} --slot {slot}"
        )

    return None

def models_link_script(fs_models: str, tmp_models: str, *, create: bool = True) -> str:
    """远端模型目录软链脚本（纯函数，D102）：`<数据盘模型目录>` → `<文件存储模型目录>`，幂等。

    输出首词是结论：ALREADY（已指向文件存储）/ LINKED（新建）/ RELINKED（原软链指向别处，改指）/
    REALDIR（已是实体目录，如 F29 那台，不动它）/ NOFS（文件存储里没有模型目录，没挂上或没拷）/
    CONFLICT（同名普通文件，交人看）。用 `ln -sfn` 前先分情况：对实体目录用它会在目录里面再建一个链接。
    `create=False` 是 doctor 用的只读版：该建 / 该改指的地方只报 MISSING / ELSEWHERE，不动远端。
    """
    fs, tmp = shlex.quote(fs_models), shlex.quote(tmp_models)
    relink = f"ln -sfn {fs} {tmp} && echo RELINKED" if create else "echo ELSEWHERE"
    link = f"mkdir -p \"$(dirname {tmp})\" && ln -s {fs} {tmp} && echo LINKED" if create else "echo MISSING"
    return (
        f"if [ -L {tmp} ]; then "
        f"  if [ \"$(readlink {tmp})\" = {fs} ]; then echo ALREADY; "
        f"  else {relink}; fi; "
        f"elif [ -d {tmp} ]; then echo REALDIR; "
        f"elif [ -e {tmp} ]; then echo CONFLICT; "
        f"elif [ ! -d {fs} ]; then echo NOFS; "
        f"else {link}; fi"
    )

def evaluate_models_link(stdout: str, fs_models: str, tmp_models: str) -> tuple[str, str, bool]:
    """解读 models_link_script 的输出（纯函数）→ (标签, 说明, 是否通过)。

    REALDIR 判通过：实体目录里的模型由 doctor 的逐模型检查核，这里只报一句。
    """
    word = (stdout.strip().split() or [""])[0]
    if word in ("ALREADY", "LINKED", "RELINKED"):
        verb = {"ALREADY": "已指向", "LINKED": "已新建软链指向", "RELINKED": "已改指"}[word]
        return "OK", f"{tmp_models} {verb} {fs_models}", True
    if word == "REALDIR":
        return "INFO", f"{tmp_models} 是这台实例数据盘上的实体目录，不动它（模型完整性见下方逐模型检查）", True
    if word == "NOFS":
        return "FAIL", f"文件存储里没有 {fs_models}（文件存储没挂上，或模型没拷进去）", False
    if word == "CONFLICT":
        return "FAIL", f"{tmp_models} 是普通文件，不覆盖，交人看", False
    if word in ("MISSING", "ELSEWHERE"):
        what = "还没有" if word == "MISSING" else "是指向别处的软链"
        return "FAIL", f"{tmp_models} {what}（cloud up / cloud connect 会建软链指向 {fs_models}）", False
    return "FAIL", f"软链检查没有给出结论（输出：{stdout.strip()[:120]!r}）", False

def rent_instructions(cfg_global: dict, provider: str = "autodl") -> list[str]:
    """`up` 连不上时打印的接入指引（纯函数）：AutoDL 租机四项 / Colab 启动指南。"""
    if provider == "colab":
        return [
            "Colab 运行时未就绪。可用以下任一方式接入：",
            f"  方式 A（官方 CLI，推荐）：先全局装一次 `{cloud_colab_cli.COLAB_CLI_INSTALL_HINT}`，再执行 `cloud connect --provider colab` 完成一次 OAuth 登录，之后 `cloud up --provider colab [--gpu T4|L4|A100]` 直接选卡开机。",
            "  方式 B（浏览器应急兜底）：执行 `cloud connect --provider colab --browser-login`，再运行 `cloud up --provider colab --boot-mode browser`。",
            "  方式 C（零隧道队列）：切换 `cloud use colab-drive` 走 Google Drive 共享队列。",
        ]
    if provider == "colab-drive":
        return [
            "Colab Drive Worker 未在线（未探测到最新心跳）。请确认：",
            "  1. 本机 Google Drive for Desktop 已运行且 `drive_root` 已通过 `cloud connect --drive-root <路径> --provider colab-drive` 绑定",
            "  2. Colab 中 `tools/ava_colab_bootstrap.ipynb` 已选 GPU 并运行唯一代码格（`MODE = \"drive\"`）",
            "  3. Drive 目录下的 `heartbeat/worker.json` 会在 15s 内更新，随后执行 `cloud up --provider colab-drive`",
        ]
    region = cfg_global.get("region", "西北B区")
    image = cfg_global.get("image", "（cloud.json 未写 image）")
    return [
        "实例连不上。实例用完即弃（D102），到算力市场新租一台：",
        f"  · 地区：{region}（模型在这个区的文件存储里，别的区挂不上）",
        f"  · 显存：VLM 打标选 ≥ {config.MIN_VRAM_GB:g}GB（Qwen3-VL-8B bf16 权重 17.5GB）；只配音不需要大卡（Qwen3-TTS 1.7B 权重约 4GB）",
        f"  · CUDA：≥ {config.RENT_MIN_CUDA}（镜像是 torch 2.8 + cu128）",
        f"  · 镜像：「我的镜像」里的 {image}",
        "  · 控制台：https://www.autodl.com/market/list",
        "开机后把控制台的 SSH 登录指令（ssh -p … root@…）和这台的按量单价（元/小时）交给 AVA，"
        "走 cloud connect --provider autodl，再 cloud up --provider autodl --rate <单价>（账本按这个数记，不报只能估算）。",
        "  · 若需全自动无头开机，可改用 Colab：cloud up --provider colab（或 cloud use colab 切为默认后端）。",
    ]

def has_valid_active_session_for_target(
    prev: Any,
    current_target: str | None,
) -> bool:
    """判断本地会话记录是否属于当前连接目标的有效活跃会话（纯函数）。

    损坏 JSON（prev 非 dict）、缺 session 标识、未配置连接目标、或 prev.target 与当前目标
    不一致（换实例/过期残留）一律返回 False，避免绕过 AutoDL 快速失败护栏。
    """
    if not isinstance(prev, dict) or not prev.get("session") or not current_target:
        return False
    prev_target = prev.get("target")
    if prev_target and prev_target != current_target:
        return False
    return True

def should_fast_fail_unreachable_up(
    provider: str,
    has_active_session: bool,
    *,
    explicit_timeout: bool = False,
    timeout: int = 300,
) -> bool:
    """判断 `cloud up` 初探 SSH 不可达时是否应直接快速失败（纯函数）。

    AutoDL 实例用完即弃（D102），且 `cloud connect` 已前置验过连通；
    当前槽位无匹配的有效活跃会话、且用户未显式传 `--timeout > 0` 等待时，
    继续 300s 轮询毫无意义。
    """
    if provider != "autodl":
        return False
    if explicit_timeout and timeout > 0:
        return False
    return not has_active_session

def sync_pairs_bytes(pairs) -> int:
    """估算上行清单的总体积（字节）。目录递归累加，文件取 stat 大小。"""
    total = 0
    for src, _dst in pairs:
        p = Path(str(src).rstrip("/"))
        try:
            if p.is_dir():
                total += sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            elif p.is_file():
                total += p.stat().st_size
        except OSError:
            continue
    return total

def evaluate_upload_capacity(
    upload_bytes: int, avail_gb_str: str, factor: float = config.UPLOAD_HEADROOM_FACTOR,
) -> tuple[str, str]:
    """上行体积 vs 远端目标盘余量（纯函数）。返回 (判定, 说明)。

    判定三态：
      · `ok`           —— 余量充足；
      · `insufficient` —— 拦下（这是我们要提前发现的那个失败）；
      · `unknown`      —— df 读不到数。**「不知道」不等于「有危险」**：不许
                          假装知道，但也不许拿它当借口拦人，由调用方打 WARN 放行。
    """
    try:
        avail_gb = float(str(avail_gb_str).strip())
    except (TypeError, ValueError):
        return "unknown", f"读不到远端余量（df 输出：{str(avail_gb_str).strip()!r}）"
    need_gb = upload_bytes / (1024 ** 3) * factor
    up_mb = upload_bytes / (1024 ** 2)
    if need_gb > avail_gb:
        return "insufficient", (
            f"本次上行 {up_mb:.1f}MB，按 {factor:g}× 安全系数需 {need_gb:.2f}GB，"
            f"远端仅剩 {avail_gb:.1f}GB"
        )
    return "ok", (
        f"本次上行 {up_mb:.1f}MB（按 {factor:g}× 需 {need_gb:.2f}GB）"
        f"< 远端余量 {avail_gb:.1f}GB"
    )

# 远端模型权重结构校验脚本（任务 0，2026-09-11）
#
# **为什么需要它**：原来的 doctor 只比 `du` 体积，而截断的权重照样能凑够体积——
# 例如 Qwen3-VL 四块共 17.5GB，少一块会掉到 12.6GB 被体积判据抓住，
# 但某一块内部截断 300MB 则体积照样过 15GB 阈值，doctor 一声不呵。
# 体积是存在性证据，不是完整性证据。
#
# 校验策略按格式分派：
#   .safetensors —— 读 8 字节头长 + header JSON，断言 8+header+max(data_offsets) 与文件字节数相等。
#                    这是**字节级**证明：任何截断都会让最大偏移越界。不加载权重，秒级完成。
#   .bin/.pt/.pth —— 新版 PyTorch 用 zip 容器存（torch>=1.6 默认）：is_zipfile 能读出
#                    中央目录即算通过（截断会先毁掉位于末尾的中央目录，自然落到损坏
#                    分支）。不跑 testzip，那要全量读盘（数 GB），而本项目的真实失效
#                    模式是「下载中断导致截断」，不是「字节被篡改导致 CRC 不符」。
#                    裸 pickle（\x80 开头）无内建完整性信息，诚实记为 unverifiable。
# 返回一行 JSON，由 parse_model_structure_result 解析。
_MODEL_STRUCT_PROBE_SCRIPT = r'''
import json, struct, sys, zipfile
from pathlib import Path

root = Path(sys.argv[1])
WEIGHT_SUFFIXES = {".safetensors", ".bin", ".pt", ".pth"}
files = sorted(p for p in root.rglob("*") if p.is_file() and p.suffix in WEIGHT_SUFFIXES)

checked, bad, unverifiable = 0, [], []
for p in files:
    try:
        if p.suffix == ".safetensors":
            with p.open("rb") as f:
                n = struct.unpack("<Q", f.read(8))[0]
                hdr = json.loads(f.read(n))
            max_end = max(
                (v["data_offsets"][1] for k, v in hdr.items() if k != "__metadata__"),
                default=0,
            )
            expect = 8 + n + max_end
            actual = p.stat().st_size
            if expect != actual:
                bad.append(f"{p.name}: 字节数不符 (期望 {expect}, 实得 {actual})")
            else:
                checked += 1
        elif zipfile.is_zipfile(p):
            size = p.stat().st_size
            with zipfile.ZipFile(p) as z:
                truncated = [
                    i.filename for i in z.infolist()
                    if i.header_offset + i.compress_size > size
                ]
            if truncated:
                bad.append(f"{p.name}: zip 条目越界（截断）{truncated[:2]}")
            else:
                checked += 1
        else:
            # 既不是可读的 zip，就看它到底是「裸 pickle」还是「压根就坏了」。
            # **这一步不能省**：zip 容器被截断时中央目录读不出来，is_zipfile 会返回 False，
            # 若一律归入 unverifiable，就把「损坏」当成「无法校验」报上去——
            # 而下载中断导致的截断正是本项目最真实的失效模式。
            with p.open("rb") as f:
                head = f.read(4)
            if len(head) < 4:
                bad.append(f"{p.name}: 文件过短")
            elif head[:2] == b"PK":
                bad.append(f"{p.name}: zip 容器中央目录不可读（截断）")
            elif head[:1] == b"\x80":
                unverifiable.append(p.name)   # 裸 pickle：无内建完整性信息，不猜
            else:
                bad.append(f"{p.name}: 既非 zip 也非 pickle，格式异常")
    except Exception as e:
        bad.append(f"{p.name}: {type(e).__name__} {e}")

print(json.dumps({"files": len(files), "checked": checked,
                  "bad": bad, "unverifiable": unverifiable}))
'''

def build_model_structure_probe_cmd(
    model_dir: str, models_root: str = "/root/autodl-tmp/models",
    python: str = config.DEFAULT_REMOTE_PYTHON,
) -> str:
    """生成远端模型结构校验命令（纯函数）。

    脚本经 base64 落地：内联走 ssh 时，脚本里的引号会在 shell → ssh → 远端 shell
    三层之间互相切断（M1b 踩过同样的坑），base64 是唯一不需要在三层引号间走钢练的做法。
    """
    encoded = base64.b64encode(_MODEL_STRUCT_PROBE_SCRIPT.encode("utf-8")).decode("ascii")
    return (
        f"echo {encoded} | base64 -d > /tmp/.ava_model_probe.py && "
        f"{python} /tmp/.ava_model_probe.py '{models_root}/{model_dir}'"
    )

def parse_model_structure_result(stdout: str, returncode: int) -> tuple[str, str]:
    """解析远端结构校验输出 → (状态标签, 描述)。纯函数。

    标签语义：OK=已验证完好；WARN=无法验证（不是「通过」，也不该判失败）；FAIL=确实损坏。
    **三者必须区分**：把 unverifiable 当 OK 是撒谎，当 FAIL 是冤枉。
    """
    if returncode != 0 or not stdout.strip():
        return "WARN", "结构校验未能执行（体积判据不受影响）"
    try:
        data = json.loads(stdout.strip().splitlines()[-1])
    except Exception:
        return "WARN", "结构校验输出无法解析（体积判据不受影响）"

    n_files = int(data.get("files", 0))
    checked = int(data.get("checked", 0))
    bad = list(data.get("bad", []))
    unverifiable = list(data.get("unverifiable", []))

    if bad:
        return "FAIL", f"结构损坏 {len(bad)} 个: {'; '.join(bad[:3])}"
    if n_files == 0:
        return "WARN", "未发现任何权重文件（.safetensors/.bin/.pt/.pth）"
    if checked == 0 and unverifiable:
        return "WARN", f"{len(unverifiable)} 个 pickle 权重无内建完整性信息，无法静态校验"

    desc = f"结构校验 {checked} 文件通过"
    if unverifiable:
        desc += f"（另 {len(unverifiable)} 个 pickle 无法静态校验）"
    return "OK", desc

# ---------------------------------------------------------------------------
# D107：远端代码与本地是否一致（按文件内容哈希，不按 git HEAD）
# ---------------------------------------------------------------------------
# 为什么不比 HEAD：10-17 那台远端仓库停在 545 个 commit 前，靠 rsync 把本地代码推上去才跑通——
# rsync 不动 HEAD，本地又常有未推送 commit 与未提交改动，HEAD 两头都说明不了「跑的是哪份代码」。
# 只比远端任务真正会读的三类：pipeline 源码、config 下的 json（*.local.json 是本机私有，不上传不比）、
# pyproject.toml。脚本只此一份：本地 exec 它、远端 base64 落地后跑它，两头算法不可能分叉。
_CODE_MANIFEST_SCRIPT = r'''
import hashlib, json, sys
from pathlib import Path

GLOBS = ("pipeline/**/*.py", "config/**/*.json", "pyproject.toml")


def manifest(root):
    root = Path(root)
    out = {}
    for pat in GLOBS:
        for f in sorted(root.glob(pat)):
            if f.is_file() and not f.name.endswith(".local.json") and "__pycache__" not in f.parts:
                out[f.relative_to(root).as_posix()] = hashlib.sha256(f.read_bytes()).hexdigest()
    return out


if __name__ == "__main__":
    print(json.dumps(manifest(sys.argv[1])))
'''

_manifest_ns: dict[str, Any] = {"__name__": "ava_code_manifest"}

exec(compile(_CODE_MANIFEST_SCRIPT, "<code_manifest>", "exec"), _manifest_ns)

def code_manifest(root: Path) -> dict[str, str]:
    """本地代码清单 {相对路径: sha256}（纯函数，与远端同一段脚本）。"""
    return _manifest_ns["manifest"](root)

def build_code_manifest_cmd(remote_root: str, python: str = config.DEFAULT_REMOTE_PYTHON) -> str:
    """远端算同一份清单的命令（base64 落地，理由同 build_model_structure_probe_cmd）。"""
    encoded = base64.b64encode(_CODE_MANIFEST_SCRIPT.encode("utf-8")).decode("ascii")
    return (f"echo {encoded} | base64 -d > /tmp/.ava_code_manifest.py && "
            f"{python} /tmp/.ava_code_manifest.py {shlex.quote(remote_root)}")

def compare_code_manifest(local: dict[str, str], remote: dict[str, str]) -> dict[str, list[str]]:
    """→ {missing: 远端缺, differ: 内容不同, extra: 远端多出}（纯函数）。

    extra 不算不一致：rsync 不删远端文件，本地删掉的旧模块会一直留在远端；它们没人 import，
    算失败的话同步完也永远绿不了。
    """
    return {
        "missing": sorted(k for k in local if k not in remote),
        "differ": sorted(k for k in local if k in remote and remote[k] != local[k]),
        "extra": sorted(k for k in remote if k not in local),
    }

def code_drift_lines(drift: dict[str, list[str]] | str) -> tuple[bool, list[str]]:
    """→ (是否一致, 给人看的行)。纯函数。"""
    if isinstance(drift, str):
        return False, [f"核对不了远端代码版本：{drift}"]
    bad = drift["missing"] + drift["differ"]
    extra = f"（远端另有 {len(drift['extra'])} 个本地已没有的旧文件，不影响）" if drift["extra"] else ""
    if not bad:
        return True, [f"远端代码与本地一致{extra}"]
    shown = [f"缺 {k}" for k in drift["missing"]] + [f"不同 {k}" for k in drift["differ"]]
    return False, [f"远端代码与本地不一致：缺 {len(drift['missing'])} 个、内容不同 {len(drift['differ'])} 个{extra}",
                   *("  " + x for x in shown[:10]), *(["  ……"] if len(shown) > 10 else []),
                   "修法: python -m pipeline.cloud sync-code（把本地 pipeline/ config/ pyproject.toml 推上去）"]

def watchdog_hold_function(hold_path: str = config.REMOTE_HOLD_PATH) -> str:
    """看门狗里判「人要求保持开机」的 bash 函数（D130）：标记存在、到期字段是整数、且没到期才算。

    单独生成是为了能在测试里真用 bash 跑它（看门狗主循环 sleep 20 跑不完）。标记写坏了按没有处理——
    宁可照常空闲关机，也不因为一个读不懂的文件让实例一直计费。
    """
    return f"""hold_active() {{
    [ -f "{hold_path}" ] || return 1
    local hold_start hold_until
    read -r hold_start hold_until < "{hold_path}" || return 1
    case "$hold_until" in ''|*[!0-9]*) return 1 ;; esac
    [ "$(date +%s)" -lt "$hold_until" ]
}}"""

def generate_watchdog_script(
    idle_seconds: int = config.DEFAULT_IDLE_SHUTDOWN_SECONDS,
    heartbeat_path: str = config.WATCHDOG_HEARTBEAT_PATH,
    hold_path: str = config.REMOTE_HOLD_PATH,
    *,
    unassign_path: str | None = None,
    log_path: str = "/root/watchdog.log",
) -> str:
    """生成远端自动关机 / Colab 运行时释放 watchdog 脚本（P0-1 核心修复）。

    判据（S1 测真实状态）：
    循环内必须先检查 `tmux ls 2>/dev/null | grep -q '^ava-'`。
    只要存在以 `ava-` 开头的活跃会话，说明有任务正在后台执行，绝对不可关机或释放！

    关机/释放命令：
    - AutoDL：`unassign_path` 为 None 时调 `/usr/bin/shutdown -h now`；
    - Colab：`unassign_path` 指定时写释放信号文件（由 Colab sentinel / worker 调 `google.colab.runtime.unassign()`）。
    """
    if unassign_path:
        action_block = (
            f'            touch "{unassign_path}"\n'
            f'            echo "$(date \'+%F %T\') [watchdog] unassign 信号已写入 {unassign_path}" >> "$LOG"'
        )
    else:
        action_block = (
            '            if /usr/bin/shutdown -h now >> "$LOG" 2>&1; then\n'
            '                echo "$(date \'+%F %T\') [watchdog] shutdown 已下发" >> "$LOG"\n'
            '            else\n'
            '                echo "$(date \'+%F %T\') [watchdog] shutdown 下发失败，需人工到控制台关机" >> "$LOG"\n'
            '            fi'
        )
    return f"""#!/bin/bash
# AVA Remote Watchdog: AutoDL/Colab idle shutdown with active task guard
HEARTBEAT_FILE="{heartbeat_path}"
IDLE_LIMIT={idle_seconds}
LOG="{log_path}"
{watchdog_hold_function(hold_path)}

touch "$HEARTBEAT_FILE"
while true; do
    sleep 20
    # S1 真实状态检查：只要有 ava- 开头的 tmux 任务活着，就绝不关机，刷新心跳
    if tmux ls 2>/dev/null | grep -q '^ava-'; then
        touch "$HEARTBEAT_FILE"
        continue
    fi
    # D130 人要求保持开机（cloud hold），未到期就刷新心跳；过期后从到期那一刻起照常计空闲
    if hold_active; then
        touch "$HEARTBEAT_FILE"
        continue
    fi

    if [ -f "$HEARTBEAT_FILE" ]; then
        now=$(date +%s)
        mtime=$(stat -c %Y "$HEARTBEAT_FILE" 2>/dev/null || stat -f %m "$HEARTBEAT_FILE" 2>/dev/null || echo "$now")
        idle=$((now - mtime))
        if [ "$idle" -ge "$IDLE_LIMIT" ]; then
            echo "$(date '+%F %T') [watchdog] Idle $idle s >= $IDLE_LIMIT s, no ava-* task. Shutting down." >> "$LOG"
{action_block}
            exit 0
        fi
    fi
done
"""

def watchdog_proc_pattern(script_path: str) -> str:
    """返回精确锚定的 watchdog 进程命令行正则（纯函数）。

    必须锚定：包装部署命令的 `bash -c` 进程，其命令行里含有脚本路径文字，
    不锚定就会连同自己一起被 pkill 杀掉（ssh 返回 255，静默失效）。
    点号转义，避免正则通配。
    """
    import re as _re

    return "^/bin/bash " + _re.escape(script_path) + "$"

def build_watchdog_deploy_command(
    watchdog_content: str,
    heartbeat_path: str = config.WATCHDOG_HEARTBEAT_PATH,
    script_path: str = config.REMOTE_WATCHDOG_PATH,
    log_path: str = "/root/watchdog.log",
) -> str:
    """生成 watchdog 部署命令：**必须先 kill 旧进程再起新进程**（纯函数）。

    2026-09-11 实测事故（不可省略此步的理由）：
    bash 是按文件偏移量**流式**读取脚本的，不把整个脚本缓存在内存里。
    用 `pgrep -f watchdog.sh >/dev/null || (启动新进程)` 的写法时，脚本文件被 heredoc
    重写（截断+写入）而旧进程仍按旧偏移继续读 → 读到的是新文件里错位的内容，
    于是循环里反复执行 `touch ''`（HEARTBEAT_FILE 展开为空），永不进入关机分支。
    结果：下载任务 00:52 结束后 watchdog 该在 00:57 关机，实际空转到次日 08:28。
    教训：重写运行中的脚本文件本身就是错误操作，必须 kill 掉旧进程再起新的。

    另一个坑：`pkill -f` / `pgrep -f` 匹配的是**完整命令行**，而这条部署命令本身是通过
    `bash -c "<cmd>"` 执行的，命令字符串里就含有脚本路径文字 → pkill 会匹配到包装进程本身
    并把它杀掉，ssh 连接当场断开（表现为 ssh 返回码 255、stderr 为空，极难定位）。
    2026-09-11 实测：光把 pkill 自己的模式写成 `[b]ash` 字符类是不够的——命令里还有
    `setsid /bin/bash <script>` 这段裸文本，照样会自匹配。
    因此改用**锚定正则**：模式必须是整条命令行恰为 `/bin/bash <script>`，
    包装进程那串长命令行（以 `bash -c` 开头）就永远匹配不上了。

    必须用 setsid 而非 nohup（2026-09-11 实测）：nohup 只忽略 SIGHUP，但 sshd 在会话
    结束时清理的是**整个进程组**，后台进程会一起被杀 → watchdog 静默地根本没起来。
    setsid 开新会话、脱离该进程组，实测在 ssh 断开后仍存活。
    `< /dev/null` 也是必需的：否则新会话会继续持有 ssh 的 stdin。
    """
    pattern = "'" + watchdog_proc_pattern(script_path) + "'"
    return (
        f"cat << 'AVA_WD_EOF' > {script_path}\n{watchdog_content}\nAVA_WD_EOF\n"
        f"chmod +x {script_path} && "
        f"pkill -f {pattern} 2>/dev/null; sleep 1; "
        f"touch {heartbeat_path} && "
        f"(setsid /bin/bash {script_path} >> {log_path} 2>&1 < /dev/null &) && "
        f"sleep 2 && pgrep -f {pattern}"
    )

def resumable_session(prev: dict | None, target: str | None, boot_epoch: float | None,
                      slack: float = 30.0) -> bool:
    """上一个活跃会话能否沿用（纯函数）：同一个连接目标，且远端开机早于会话开始（没重启过）。

    slack 只吸收 ssh 往返的几秒；重启过的实例开机时刻必然晚于会话开始，差距至少是关机到重开的间隔。
    """
    if not prev or boot_epoch is None:
        return False
    up = prev.get("up_epoch")
    if not isinstance(up, (int, float)) or prev.get("target") != target:
        return False
    return boot_epoch <= up + slack

def hold_write_command(seconds: int, hold_path: str = config.REMOTE_HOLD_PATH) -> str:
    """远端写保持标记的命令（纯函数，D130）：到期 = 远端此刻 + seconds；还没到期就续期、保留最初的开始时间。

    用远端时钟算，`status` 也在远端取「此刻」，两边钟差不影响剩余时长。命令最后打印标记与远端此刻供核对。
    """
    return (
        f"now=$(date +%s); start=$now; "
        f"if [ -f {hold_path} ] && read -r s u < {hold_path}; then "
        f"case \"$s\" in ''|*[!0-9]*) ;; *) case \"$u\" in ''|*[!0-9]*) ;; *) "
        f"[ \"$now\" -lt \"$u\" ] && start=$s ;; esac ;; esac; fi; "
        f"echo \"$start $((now + {int(seconds)}))\" > {hold_path} && cat {hold_path} && date +%s"
    )

def parse_hold(text: str) -> tuple[int, int, int] | None:
    """`cat 标记; date +%s` 的输出 → (开始, 到期, 远端此刻)；没有标记或读不懂返回 None（纯函数）。"""
    nums = re.findall(r"\d+", text or "")
    if len(nums) < 3:
        return None
    return int(nums[0]), int(nums[1]), int(nums[-1])

def hold_status_line(hold: tuple[int, int, int] | None, rate: float, *, unit: str = "cny") -> str:
    """status 的「保持开机」一行（纯函数）：剩余多久、已保持多久、保持期间按单价的估算花费。"""
    if hold is None:
        return "未保持（配完照常空闲关机/释放）"
    start, until, now = hold
    held = max(now - start, 0)
    cost = config.calculate_session_cost(min(held, max(until - start, 0)), rate)
    pref = config.cost_prefix(unit)
    u_lbl = config.rate_label(unit)
    if now >= until:
        return (f"已过期 {(now - until) // 60} 分钟（共保持 {(until - start) // 60} 分钟，约 {pref}{cost:.2f}），"
                "看门狗已恢复空闲关机/释放")
    return (f"保持中，剩余 {(until - now) // 60} 分钟；已保持 {held // 60} 分钟，约 {pref}{cost:.2f}"
            f"（{pref}{rate}/{u_lbl.split('/')[1]}）。用完 cloud release，或直接 cloud down")

def format_slot_summary_line(
    *,
    provider: str,
    slot: str,
    host: str,
    online: bool,
    gpu: str | None,
    active_tasks: Sequence[str],
    hold: tuple[int, int, int] | None,
    elapsed_sec: int,
    cost: float,
    unit: str,
) -> str:
    """将单个并发槽位的连通、GPU、活跃任务、hold 剩余及累计费用格式化为汇总行（纯函数）。"""
    status_icon = "● 在线" if online else "○ 离线"
    gpu_str = gpu or "未知/无卡"
    tasks_str = f"[{', '.join(active_tasks)}]" if active_tasks else "无"
    if hold is not None and hold[2] < hold[1]:
        hold_str = f"hold 剩余 {(hold[1] - hold[2]) // 60}m"
    else:
        hold_str = "未 hold"
    pref = config.cost_prefix(unit)
    u_word = "CU" if unit == "cu" else "元"
    mins, secs = elapsed_sec // 60, elapsed_sec % 60
    return (
        f"  [{provider}:{slot}] ({host}) {status_icon} | GPU: {gpu_str} | "
        f"任务: {tasks_str} | {hold_str} | {mins}m{secs}s | {pref}{cost:.4f} {u_word}"
    )

def relocate_data_script(remote_root: str, data_disk: str = config.REMOTE_DATA_DISK) -> str:
    """把远端 `<仓库>/data` 改道到数据盘并软链回来的 shell 脚本（纯函数，D59）。

    取代 WORKFLOW「阶段 0 前置」里要人登远端手敲的 mv + ln -s。幂等：已经是软链直接报
    ALREADY 退出 0；数据盘上已有同名目录（上次挪到一半？）拒，交人看，不覆盖不合并。
    """
    src, dst = shlex.quote(f"{remote_root}/data"), shlex.quote(f"{data_disk}/data")
    return (
        f"set -e; "
        f"if [ -L {src} ]; then echo ALREADY $(readlink {src}); exit 0; fi; "
        f"if [ -e {dst} ]; then echo CONFLICT; exit 3; fi; "
        f"if [ -e {src} ]; then mv {src} {dst}; else mkdir -p {dst}; fi; "
        f"ln -s {dst} {src}; echo MOVED; df -BG / | tail -1"
    )

def clean_frames_script(remote_root: str) -> str:
    """清远端上一轮 VLM 打标帧（`*_cap`，本地 `shots caption-frames` 可秒级重抽）的脚本（D59）。

    取代余量闸报错里让人敲的 `cloud exec --fg "rm -rf …"`（agent 不许用 exec）。
    """
    frames = shlex.quote(f"{remote_root}/data/library/shots/frames")
    return f"cd {frames} 2>/dev/null || {{ echo NONE; exit 0; }}; du -sh -- *_cap 2>/dev/null | tail -5; rm -rf -- *_cap; echo CLEANED"

def fix_env_commands(
    *,
    remote_root: str,
    models_root: str,
    repo_missing: bool,
    bad_models: list[tuple[str, str]],
    repo_url: str = config.REMOTE_REPO_URL,
    provider: str = "autodl",
    python: str = "python3",
) -> list[str]:
    """`cloud fix-env` 要在远端执行的命令（纯函数，D59）。

    只做 doctor 能判定、且修法确定的两件事：克隆缺失的仓库、按 config/cloud.json 的 `models`
    清单重下缺失 / 体积不足 / 结构校验不过的模型。模型 id 只来自配置清单，不接受运行时参数。
    AutoDL 走 network_turbo 与 hf-mirror；Colab 直连 GitHub 与 HuggingFace 官方源。
    """
    is_colab = provider in ("colab", "colab-drive")
    cmds = []
    if repo_missing:
        clone_cmd = f"git clone {shlex.quote(repo_url)} {shlex.quote(remote_root)}"
        cmds.append(clone_cmd if is_colab else f"source /etc/network_turbo && {clone_cmd}")
    py_exe = python if is_colab else "python3"
    for m_id, m_dir in bad_models:
        py = (f"from huggingface_hub import snapshot_download; "
              f"snapshot_download({json.dumps(m_id)}, local_dir={json.dumps(models_root + '/' + m_dir)})")
        dl_cmd = f"{py_exe} -c {shlex.quote(py)}"
        cmds.append(dl_cmd if is_colab else f"export HF_ENDPOINT={config.HF_MIRROR} && {dl_cmd}")
    return cmds

# ---------------------------------------------------------------------------
# D103 ②：番池素材（data/library/ 下的番剧集与 SP）的云端打标
# ---------------------------------------------------------------------------
# push / run / pull 的 captions 分支把目录钉在 `<期>/04-patch/` 下，番池素材上不了云；cloud exec 对 AVA 永久禁用。
# 这三条命令只搬 library 下打标要的两样输入（镜头表、打标帧）与一样产物，远端路径与本地同一相对路径，
# 远端 `vindex captions` 不传目录参数即用默认路径（10-17 supercell 实跑核过只要这两样）。
LIB_CAPTIONS_SESSION = "ava-lib-captions"
