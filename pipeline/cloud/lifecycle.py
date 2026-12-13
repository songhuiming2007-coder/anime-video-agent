"""云端实例开机、关机结算、保活与多槽位工况查询 CLI 命令实现。"""

from __future__ import annotations
import argparse
import base64
from collections.abc import Callable, Iterator, Mapping, Sequence
import inspect
import json
import os
import shlex
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from .. import cloud_colab_boot, cloud_colab_cli, cloud_drive, paths
from . import config, ssh_plan, task_plan, transport


def cmd_up(args: argparse.Namespace) -> int:
    """开机/接入命令：检测 AutoDL 或 Colab 运行时状态、激活 watchdog 并开启计费会话（支持 --slot 多开）。"""
    ctx = transport.cloud_context_impl(args, allow_auto_slot=True, prefer_existing_slot=False)
    cfg_global, cfg_local = ctx["cfg_global"], ctx["cfg_local"]
    provider, slot, slot_explicit, st, rpaths, host, unit = (
        ctx["provider"],
        ctx["slot"],
        ctx["slot_explicit"],
        ctx["settings"],
        ctx["rpaths"],
        ctx["host"],
        ctx["unit"],
    )
    declared = getattr(args, "mode", None)
    rate = config.check_rate(getattr(args, "rate", None), unit=unit)
    recreate = bool(getattr(args, "recreate", False))

    alloc_lock: Path | None = None
    try:
        if slot == "auto":
            slot, alloc_lock = transport.reserve_auto_slot(cfg_global, provider)
            slot_explicit = True
            ctx["slot"] = slot
            ctx["slot_explicit"] = True
            _, cfg_local = config.load_cloud_config()
            ctx["cfg_local"] = cfg_local
            ctx["profile"] = config.provider_profile(cfg_local, provider, slot=slot)
            host = config.provider_ssh_host(cfg_global, cfg_local, provider, slot=slot)
            ctx["host"] = host
            ctx["drive_root"] = transport.resolve_drive_root(st, ctx["profile"]) if provider == "colab-drive" else None
            print(f"[*] 自动分配并发槽位: {slot} (Host: {host})")

        if provider == "colab-drive":
            drive_root = transport.require_drive_root_impl(ctx)
            cloud_drive.ensure_drive_layout(drive_root)
            print(f"[*] 检查 Colab Drive Worker 在线状态 (槽位: {slot}, 目录: {drive_root})...")
            hb = cloud_drive.parse_worker_heartbeat(drive_root)
            if not hb or not hb.get("online"):
                print()
                for line in ssh_plan.rent_instructions(cfg_global, "colab-drive"):
                    print(f"[!] {line}")
                print(f"[*] 轮询等待 Colab Worker 心跳上线（超时 {args.timeout} 秒）...")
                start_wait = time.time()
                last_beat = start_wait
                while time.time() - start_wait < args.timeout:
                    hb = cloud_drive.parse_worker_heartbeat(drive_root)
                    if hb and hb.get("online"):
                        break
                    now_t = time.time()
                    if now_t - last_beat >= 15:
                        print(f"    …已等待 {int(now_t - start_wait)}s / {args.timeout}s", flush=True)
                        last_beat = now_t
                    time.sleep(5)
                if not hb or not hb.get("online"):
                    raise SystemExit(f"FAIL 在 {args.timeout} 秒内未检测到在线 Colab Drive Worker 心跳。")
            if hb and hb.get("online"):
                guard_err = ssh_plan.evaluate_slot_busy_guard(
                    provider="colab-drive",
                    slot=slot,
                    host=str(drive_root),
                    slot_explicit=slot_explicit,
                    action="up",
                    active_tasks=cloud_drive.active_drive_jobs(drive_root),
                    hold=cloud_drive.read_drive_hold(drive_root),
                    recreate=recreate,
                )
                if guard_err:
                    raise SystemExit(guard_err)
            gpu_name = hb.get("gpu")
            gpu_mem = hb.get("gpu_mem_mib")
            mode = "gpu" if gpu_name else "cardless"
            print(f"[OK] Colab Worker 在线：GPU={gpu_name or '未知'}" + (f"，显存 {float(gpu_mem) / 1024:.1f}GB" if gpu_mem else ""))
            sfile = transport.session_file_for("colab-drive", slot, migrate=True)
            now_epoch = time.time()
            target = f"drive:{drive_root}"
            boot_ep = hb.get("boot_epoch")
            try:
                prev = json.loads(sfile.read_text(encoding="utf-8")) if sfile.exists() else None
            except (OSError, ValueError):
                prev = None
            resumed = ssh_plan.resumable_session(prev, target, float(boot_ep) if boot_ep is not None else None)
            if resumed and prev is not None:
                session_data = dict(prev)
                print(f"[OK] 沿用当前 Colab 会话 {prev.get('session')}（开始于 {prev.get('up')}）")
            else:
                session_data = {
                    "session": datetime.now().strftime("%Y%m%d_%H%M%S"),
                    "provider": "colab-drive",
                    "slot": slot,
                    "billing_unit": "cu",
                    "mode": mode,
                    "up": datetime.now().strftime("%H:%M:%S"),
                    "up_epoch": now_epoch,
                    "episode": getattr(args, "episode", None),
                    "tasks": [],
                    "target": target,
                }
            session_data.setdefault("slot", slot)
            if gpu_name:
                session_data["gpu"] = gpu_name
            if gpu_mem:
                session_data["gpu_mem_mib"] = gpu_mem
            if rate is not None:
                session_data["rate_cu"] = rate
                session_data["rate_source"] = "人报（up --rate）"
            sfile.parent.mkdir(parents=True, exist_ok=True)
            paths.atomic_write(sfile, json.dumps(session_data, ensure_ascii=False, indent=2))
            if not resumed:
                print(f"[OK] 会话已开启: {session_data['session']} (后端: colab-drive, 槽位: {slot}, 计费单位: CU)")
            return 0

        prof_boot_mode = str(ctx["profile"].get("boot_mode") or "").strip().lower()
        legacy_cloudflared = (
            provider == "colab"
            and ctx["profile"].get("proxy_type") == "cloudflared"
            and bool(ctx["profile"].get("server"))
        )
        boot_mode = str(
            getattr(args, "boot_mode", None)
            or prof_boot_mode
            or ("browser" if legacy_cloudflared else None)
            or st.get("boot_mode")
            or "cli"
        ).strip().lower()
        if provider == "colab" and boot_mode not in ("cli", "browser"):
            raise SystemExit(f"FAIL 不支持的 --boot-mode {boot_mode!r}（可选: cli, browser）")
        if provider == "colab" and boot_mode == "browser":
            transport.require_local_cloudflared({"proxy_type": "cloudflared"})
        elif provider != "colab":
            transport.require_local_cloudflared(ctx["profile"])
        print(f"[*] 检查云端实例连通性 (后端: {provider}, 槽位: {slot}, Host: {host}, 模式: {declared or '开机后探测'})...")
        sfile = transport.session_file_for(provider, slot, migrate=True)
        session_corrupt = False
        try:
            prev = json.loads(sfile.read_text(encoding="utf-8")) if sfile.exists() else None
        except (OSError, ValueError):
            prev = None
            session_corrupt = True
        if sfile.exists() and not isinstance(prev, dict):
            prev = None
            session_corrupt = True
        if session_corrupt:
            print(f"[WARN] 会话文件已损坏 ({sfile.name})，按无活跃会话处理。", file=sys.stderr)

        cur_target = config.connection_target(ctx["cfg_local"], provider=provider, slot=slot)
        has_active_session = ssh_plan.has_valid_active_session_for_target(prev, cur_target)
        switching_legacy_to_cli = (
            provider == "colab"
            and boot_mode == "cli"
            and ctx["profile"].get("proxy_type") != "colab_cli"
        )
        # 已配置目标的 AutoDL 或已有有效活跃会话做一次 2s 短重试，吸收单次公网/隧道瞬断；
        # 尚未配置目标的槽位、或 colab_cli 本地会话表无记录的全新槽位直接判离线，免无谓 SSH 探测。
        colab_cli_absent = (
            provider == "colab"
            and boot_mode == "cli"
            and ctx["profile"].get("proxy_type") == "colab_cli"
            and not cloud_colab_cli.session_exists_in_store(
                cloud_colab_cli.colab_cli_sessions_file(),
                str(
                    ctx["profile"].get("colab_session")
                    or cloud_colab_cli.colab_session_name_for_slot(slot)
                ),
            )
        )
        if (switching_legacy_to_cli and not cur_target) or colab_cli_absent:
            reachable = False
        else:
            should_retry_probe = has_active_session or (provider == "autodl" and bool(cur_target))
            reachable = transport.probe_reachable_with_retry(host, should_retry=should_retry_probe)

        if reachable and (not slot_explicit or recreate or switching_legacy_to_cli):
            active_tasks = transport.remote_active_tasks(host=host)
            hold_res = transport.ssh(f"cat {rpaths['hold_path']} 2>/dev/null; date +%s", host=host, check=False)
            hold = ssh_plan.parse_hold(hold_res.stdout) if hold_res.returncode == 0 else None
            guard_err = ssh_plan.evaluate_slot_busy_guard(
                provider=provider,
                slot=slot,
                host=host,
                slot_explicit=slot_explicit,
                action="up",
                active_tasks=active_tasks,
                hold=hold,
                recreate=recreate,
            )
            if guard_err:
                raise SystemExit(guard_err)
            if switching_legacy_to_cli and not recreate:
                raise SystemExit(
                    f"FAIL 槽位 {slot!r} 已有在线的 cloudflared/browser 运行时 ({cur_target})，"
                    "直接切到 --boot-mode cli 会同时开出两台计费 VM。\n"
                    "     如需释放旧运行时并迁到 CLI，请加 --recreate；"
                    "如需沿用现有运行时，请加 --boot-mode browser。"
                )

        if provider == "colab" and recreate:
            if sfile.exists() and prev is not None:
                transport.settle_replaced_session(
                    sfile,
                    cfg_global,
                    provider="colab",
                    slot=slot,
                    reachable=reachable,
                    reason="up --recreate 重建前结算旧会话",
                )
                prev = None
            if ctx["profile"].get("proxy_type") == "colab_cli":
                old_sess = str(
                    ctx["profile"].get("colab_session")
                    or cloud_colab_cli.colab_session_name_for_slot(slot)
                )
                sessions_file = cloud_colab_cli.colab_cli_sessions_file()
                cli_cmd_opt = cloud_colab_cli.resolve_colab_cli_command(explicit_bin=ctx["profile"].get("cli_bin"))
                transport.close_ssh_control_master(host)
                if cli_cmd_opt is not None:
                    print(f"[*] --recreate：经 google-colab-cli 释放旧运行时 {old_sess}...")
                    ok_stop, stop_msg = cloud_colab_cli.stop_colab_runtime(
                        old_sess, sessions_file=sessions_file, cli_cmd=cli_cmd_opt
                    )
                    if ok_stop:
                        print(f"[OK] 旧 Colab 运行时已释放：{stop_msg}")
                    else:
                        print(f"[WARN] 释放旧 Colab 运行时返回异常（继续重建）: {stop_msg}", file=sys.stderr)
                reachable = False
            elif reachable:
                unassign = rpaths["unassign_path"]
                print("[*] 正在通知旧 Colab 运行时释放（runtime.unassign），等待旧隧道断开...")
                transport.ssh(
                    f"touch {shlex.quote(unassign)} && "
                    f"(nohup {shlex.quote(rpaths['remote_python'])} -c 'from google.colab import runtime; runtime.unassign()' >/dev/null 2>&1 &); sleep 1",
                    host=host,
                    check=False,
                    timeout=15,
                )
                if transport.wait_colab_unassign_disconnect(host):
                    print("[OK] 旧 Colab SSH 隧道已断开，继续拉起新运行时。")
                    reachable = False
                else:
                    print(
                        "[WARN] 等待旧 Colab 隧道断开超时（若非 Notebook 内核启动则 sentinel 未运行），继续尝试拉起新运行时...",
                        file=sys.stderr,
                    )

        if not reachable or (provider == "colab" and recreate):
            if provider == "colab" and boot_mode == "cli" and not getattr(args, "no_auto_boot", False):
                cli_bin_opt = (getattr(args, "cli_bin", None) or "").strip() or ctx["profile"].get("cli_bin")
                id_opt = (getattr(args, "identity", None) or "").strip() or ctx["profile"].get("ssh_identity")
                gpu_default = str(st.get("default_gpu") or cloud_colab_cli.DEFAULT_COLAB_GPU)
                try:
                    req_gpu = cloud_colab_cli.normalize_colab_gpu(getattr(args, "gpu", None), default=gpu_default)
                    cli_cmd = cloud_colab_cli.require_colab_cli_command(explicit_bin=cli_bin_opt)
                    identity_path = cloud_colab_cli.resolve_ssh_identity(id_opt)
                except (RuntimeError, ValueError) as exc:
                    raise SystemExit(f"FAIL {exc}") from exc

                sessions_file = cloud_colab_cli.colab_cli_sessions_file()
                sess_name = cloud_colab_cli.colab_session_name_for_slot(slot)
                high_mem = bool(getattr(args, "high_mem", False))
                # 若本地 sessions.json 存在过期死会话，先停掉清理再重新分配
                if cloud_colab_cli.session_exists_in_store(sessions_file, sess_name):
                    print(f"[*] 发现槽位 {slot} 残留不可达会话 {sess_name}，先清理再重建...")
                    cloud_colab_cli.stop_colab_runtime(
                        sess_name, sessions_file=sessions_file, cli_cmd=cli_cmd
                    )
                print(
                    f"[*] 经 google-colab-cli 分配 Colab 运行时 "
                    f"(会话: {sess_name}, GPU: {req_gpu}"
                    f"{', high-mem' if high_mem else ''})..."
                )
                try:
                    cloud_colab_cli.allocate_colab_runtime(
                        sess_name,
                        gpu=req_gpu,
                        high_mem=high_mem,
                        sessions_file=sessions_file,
                        cli_cmd=cli_cmd,
                        timeout_s=max(60, int(args.timeout or 180)),
                    )
                except RuntimeError as exc:
                    raise SystemExit(f"FAIL Colab CLI 开机失败: {exc}") from exc

                conn_cli: dict[str, Any] = {
                    "server": cloud_colab_cli.COLAB_CLI_HOST,
                    "user": cloud_colab_cli.COLAB_CLI_USER,
                    "proxy_type": "colab_cli",
                    "colab_session": sess_name,
                    "ssh_identity": str(identity_path),
                    "colab_gpu": req_gpu,
                    "boot_mode": "cli",
                }
                if cli_bin_opt:
                    conn_cli["cli_bin"] = cli_bin_opt
                paths.require_data()
                _, fresh_local = config.load_cloud_config()
                merged, host, endpoint = transport.apply_ssh_profile_connection(
                    cfg_global,
                    fresh_local,
                    paths.CONFIG / "cloud.local.json",
                    "colab",
                    conn_cli,
                    alias=host,
                    slot=slot,
                )
                ctx["cfg_local"] = merged
                ctx["profile"] = config.provider_profile(merged, "colab", slot=slot)
                print(f"[OK] Colab 运行时已分配并刷新 SSH 配置：{endpoint}（别名 {host}, 槽位 {slot}）")

                def _rollback_allocated_colab(reason: str) -> str:
                    transport.close_ssh_control_master(host)
                    ok_rb, rb_msg = cloud_colab_cli.stop_colab_runtime(
                        sess_name, sessions_file=sessions_file, cli_cmd=cli_cmd, force_call=True
                    )
                    if ok_rb:
                        return f"{reason}\n     已自动释放刚分配的运行时 {sess_name} 以停止计费。"
                    return (
                        f"{reason}\n"
                        f"     [WARN] 自动释放 {sess_name} 失败 ({rb_msg})，"
                        f"请立即执行 `cloud down --provider colab` 停止计费！"
                    )

                # 等待 WebSocket SSH 就绪（通常 2–5 秒）；新开机握手轮询绝不触发 stale 删库
                ssh_ready = False
                for _ in range(10):
                    ok_reach = (
                        transport.is_ssh_reachable(host, cleanup_stale=False)
                        if transport.is_ssh_reachable is transport.ORIGINAL_IS_SSH_REACHABLE
                        else transport.is_ssh_reachable(host)
                    )
                    if ok_reach:
                        ssh_ready = True
                        break
                    time.sleep(2)
                if not ssh_ready:
                    raise SystemExit(
                        _rollback_allocated_colab(
                            f"FAIL Colab 运行时已分配 ({sess_name})，但 WebSocket SSH 握手未就绪。\n"
                            "     请检查 `~/.ssh/id_ed25519` 或稍后重试。"
                        )
                    )

                # 尝试非交互静默挂载 Drive 以复用 venv 缓存；未授权时零阻塞降级走 uv 在线建 venv
                drive_mounted = False
                if not getattr(args, "no_drive", False):
                    print("[*] 尝试静默挂载 Google Drive 以复用 venv 缓存...")
                    dm_ok, dm_reason = cloud_colab_cli.try_mount_drive_noninteractive(
                        sess_name, sessions_file=sessions_file, cli_cmd=cli_cmd
                    )
                    if dm_ok:
                        drive_mounted = True
                        print("[OK] Google Drive 已静默挂载。")
                    elif dm_reason == "drive_auth_required":
                        print(
                            "[*] Drive 尚未完成首次授权，本次跳过缓存直接走 uv 在线构建 /content/venv"
                            "（后续在终端跑一次 `cloud connect --provider colab --drive-auth` 即可启用秒开缓存）。"
                        )
                    else:
                        print(f"[*] Drive 未挂载（{dm_reason}），本次直接走 uv 在线构建 /content/venv。")

                # 远端幂等自举：补齐 data/ 骨架 + tmux/rsync + 仓库 + /content/venv
                print("[*] 正在初始化远端仓库、data/ 骨架与 /content/venv...")
                boot_script = cloud_colab_cli.build_colab_remote_bootstrap_script(
                    repo_url=str(st.get("repo_url") or cloud_colab_cli.DEFAULT_REPO_URL),
                    repo_branch=str(st.get("repo_branch") or cloud_colab_cli.DEFAULT_REPO_BRANCH),
                    remote_root=rpaths["remote_root"],
                    remote_models=rpaths["remote_models"],
                    remote_log_dir=rpaths["remote_log_dir"],
                    remote_python=rpaths["remote_python"],
                    drive_cache_dir=str(st.get("drive_cache_dir") or "/content/drive/MyDrive/ava_cache"),
                    use_drive_cache=drive_mounted,
                )
                boot_b64 = base64.b64encode(boot_script.encode("utf-8")).decode("ascii")
                boot_res = transport.ssh(
                    f"echo {boot_b64} | base64 -d | bash",
                    host=host,
                    check=False,
                    timeout=360,
                )
                if boot_res.returncode != 0:
                    err_tail = "\n".join(
                        (f"{boot_res.stdout}\n{boot_res.stderr}".strip()).splitlines()[-15:]
                    )
                    raise SystemExit(
                        _rollback_allocated_colab(
                            f"FAIL Colab 远端环境初始化失败（退出码 {boot_res.returncode}）:\n{err_tail}"
                        )
                    )
                for ln in (boot_res.stdout or "").splitlines():
                    if ln.strip().startswith(("[OK]", "[*]")):
                        print(f"    {ln.strip()}")

                # 注入非阻塞内核 unassign 监听线程，保障 watchdog 空闲 300s 即使本机合盖也能释放 CU
                if cloud_colab_cli.start_kernel_unassign_watcher(
                    sess_name,
                    unassign_path=rpaths["unassign_path"] or config.COLAB_UNASSIGN_PATH,
                    sessions_file=sessions_file,
                    cli_cmd=cli_cmd,
                ):
                    print("[OK] 内核自动释放监听已就绪（配合 Watchdog 防止空闲空转）。")

            elif provider == "colab" and boot_mode == "browser" and not getattr(args, "no_auto_boot", False):
                bp_name = (getattr(args, "browser_profile", None) or "").strip() or ctx["profile"].get("browser_profile")
                try:
                    prof_dir = cloud_colab_boot.colab_browser_profile_dir(profile_name=bp_name)
                except ValueError as exc:
                    raise SystemExit(f"FAIL {exc}") from exc
                if cloud_colab_boot.has_saved_browser_profile(prof_dir):
                    with cloud_colab_boot.colab_browser_lock(
                        prof_dir, timeout_s=max(30, int(args.timeout)), blocking=True
                    ):
                        _, fresh_local = config.load_cloud_config()
                        active_all = transport.list_active_sessions()
                        other_busy = any(s["provider"] == "colab" and s["slot"] != slot for s in active_all)
                        default_busy = any(
                            s["provider"] == "colab" and s["slot"] == config.DEFAULT_SLOT and s["slot"] != slot
                            for s in active_all
                        )
                        url_sig = inspect.signature(cloud_colab_boot.resolve_colab_notebook_url).parameters
                        url_kwargs: dict[str, Any] = {"slot": slot, "default_slot_busy": default_busy}
                        if "other_colab_busy" in url_sig or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in url_sig.values()
                        ):
                            url_kwargs["other_colab_busy"] = other_busy
                        nb_url = cloud_colab_boot.resolve_colab_notebook_url(
                            cfg_global,
                            fresh_local,
                            getattr(args, "notebook_url", None),
                            **url_kwargs,
                        )
                        exclude_hosts = ssh_plan.known_colab_tunnel_hosts(fresh_local, active_all)
                        print(f"[*] Colab 尚未连通（槽位: {slot}，应急浏览器模式），拉起：{nb_url}")
                        try:
                            boot_fn = cloud_colab_boot.auto_boot_colab_ssh
                            sig_params = inspect.signature(boot_fn).parameters
                            accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
                            boot_kwargs: dict[str, Any] = {"profile_dir": prof_dir, "timeout_s": int(args.timeout)}
                            if accepts_kw or "slot" in sig_params:
                                boot_kwargs["slot"] = slot
                            if accepts_kw or "exclude_hosts" in sig_params:
                                boot_kwargs["exclude_hosts"] = exclude_hosts
                            if accepts_kw or "recreate" in sig_params:
                                boot_kwargs["recreate"] = recreate
                            if accepts_kw or "_lock_held" in sig_params:
                                boot_kwargs["_lock_held"] = True
                            tunnel_target = boot_fn(nb_url, **boot_kwargs)
                        except RuntimeError as exc:
                            raise SystemExit(f"FAIL Colab 自动拉起失败: {exc}") from exc
                        conn = ssh_plan.parse_colab_connect_target(tunnel_target)
                        conn["notebook_url"] = nb_url
                        if bp_name:
                            conn["browser_profile"] = bp_name
                        paths.require_data()
                        merged, host, endpoint = transport.apply_ssh_profile_connection(
                            cfg_global,
                            fresh_local,
                            paths.CONFIG / "cloud.local.json",
                            "colab",
                            conn,
                            alias=host,
                            slot=slot,
                        )
                        ctx["cfg_local"] = merged
                        ctx["profile"] = config.provider_profile(merged, "colab", slot=slot)
                        print(f"[OK] Colab 自动拉起成功，隧道已刷新：{endpoint}（别名 {host}, 槽位 {slot}）")
                else:
                    print("[*] 尚未检测到 Colab 隔离浏览器登录态；应急浏览器通道需先执行：")
                    print("    python -m pipeline.cloud connect --provider colab --browser-login")

            still_unreachable = (not transport.is_ssh_reachable(host)) if provider == "colab" else True
            if still_unreachable:
                print()
                for line in ssh_plan.rent_instructions(cfg_global, provider):
                    print(f"[!] {line}")
                explicit_timeout = bool(getattr(args, "_timeout_explicit", False))
                if ssh_plan.should_fast_fail_unreachable_up(
                    provider,
                    has_active_session,
                    explicit_timeout=explicit_timeout,
                    timeout=int(getattr(args, "timeout", 300)),
                ):
                    autodl_flags = "--provider autodl" + (f" --slot {slot}" if slot != config.DEFAULT_SLOT else "")
                    if cur_target:
                        raise SystemExit(
                            f"FAIL AutoDL 槽位 {slot}（{cur_target}）不可达且当前无匹配活跃会话："
                            f'请确认实例已开机，或新租实例后执行 `cloud connect "<SSH指令>" {autodl_flags}`'
                            "（等待刚开机实例可显式传 `--timeout <秒>`，免手动租机可改用 `--provider colab` / `cloud use colab`）。"
                        )
                    raise SystemExit(
                        f"FAIL AutoDL 槽位 {slot} 不可达且当前无活跃会话："
                        f'请先新租实例并执行 `cloud connect "<SSH指令>" {autodl_flags}`，'
                        "或改用 `--provider colab`（`cloud use colab`）。"
                    )
                print(f"[*] 轮询等待 SSH 可达中（超时 {args.timeout} 秒；期间 connect 换了连接也会接上）...")

                start_wait = time.time()
                connected = False
                while time.time() - start_wait < args.timeout:
                    if transport.is_ssh_reachable(host):
                        connected = True
                        break
                    time.sleep(5)

                if not connected:
                    raise SystemExit(f"FAIL 实例在 {args.timeout} 秒内未能成功连接，请核查实例是否已开机。")

        print("[OK] SSH 连通就绪。")

        actual = config.detect_runtime_mode_from_gpu_probe(
            transport.ssh("nvidia-smi -L", host=host, check=False).returncode)
        if declared and actual != declared:
            print(f"WARN --mode {declared} 与实测不符：这台实例当前是【{actual}】。")
            if actual == "cardless":
                print("     → 无 GPU：带卡任务（VLM 打标/重推理）会在加载权重时被 OOM 杀掉，"
                      "而且报错只有一行 Killed。\n"
                      "     → 账簿已按实测的 cardless 记；"
                      "要跑 GPU 任务请更换带卡运行时。")
        mode = actual

        gpu_name, gpu_mem = (None, None)
        if mode == "gpu":
            gpu_name, gpu_mem = config.parse_gpu_query(transport.ssh(config.GPU_QUERY_CMD, host=host, check=False).stdout)
            print(f"[OK] GPU：{gpu_name or '型号未读出'}" + (f"，显存 {gpu_mem / 1024:.1f}GB" if gpu_mem else ""))
        if provider == "autodl" and not transport.ensure_models_link(host, cfg_global):
            print("WARN 模型目录没接上文件存储：带模型的任务会找不到权重，先看 cloud doctor", file=sys.stderr)

        # 部署并激活远端 watchdog（AutoDL 写 /usr/bin/shutdown，Colab 写 .ava_unassign 触发 runtime.unassign）
        idle_sec = int(st.get("idle_shutdown_seconds") or config.DEFAULT_IDLE_SHUTDOWN_SECONDS)
        wd_log = "/content/watchdog.log" if provider == "colab" else "/root/watchdog.log"
        watchdog_content = ssh_plan.generate_watchdog_script(
            idle_sec,
            heartbeat_path=rpaths["heartbeat_path"],
            hold_path=rpaths["hold_path"],
            unassign_path=rpaths["unassign_path"] or None,
            log_path=wd_log,
        )
        deploy_cmd = ssh_plan.build_watchdog_deploy_command(
            watchdog_content,
            heartbeat_path=rpaths["heartbeat_path"],
            script_path=rpaths["watchdog_path"],
            log_path=wd_log,
        )
        res = transport.ssh(deploy_cmd, host=host, check=False)
        wd_pid = res.stdout.strip()
        if res.returncode != 0 or not wd_pid:
            raise SystemExit(
                f"FAIL Watchdog 部署后未能确认进程存活。\n"
                f"     ssh returncode={res.returncode} (255 = 连接层断开，通常是 pkill 误伤自身会话)\n"
                f"     stdout={res.stdout.strip()!r}\n"
                f"     stderr={res.stderr.strip()!r}\n"
                f"     不会假装成功：不验证就宣布成功会重演 2026-09-11 空转事故"
            )
        wd_action = "写入释放信号 (unassign)" if provider == "colab" else "自动关机"
        print(f"[OK] 远端守卫 Watchdog 已激活 (PID {wd_pid}，无活跃任务且空闲 {idle_sec}s {wd_action})。")

        now_epoch = time.time()
        target = config.connection_target(ctx["cfg_local"], provider=provider, slot=slot)
        resumed = ssh_plan.resumable_session(prev, target, transport.remote_boot_epoch(host, now_epoch))
        if resumed and prev is not None:
            session_data = dict(prev)
            session_data["mode"] = mode
            print(f"[OK] 沿用本次开机的活跃会话 {prev.get('session')}（槽位: {slot}，开始于 {prev.get('up')}），开机时刻与已报单价不变")
        else:
            if prev is not None:
                print(f"WARN 上一个会话 {prev.get('session')}（槽位 {slot}，开始于 {prev.get('up')}）没有 down 结算就被替换："
                      "实例已重启或换了一台，那段费用不进账本", file=sys.stderr)
            session_data = {
                "session": f"{datetime.now().strftime('%Y%m%d_%H%M%S')}",
                "provider": provider,
                "slot": slot,
                "billing_unit": unit,
                "mode": mode,
                "up": datetime.now().strftime("%H:%M:%S"),
                "up_epoch": now_epoch,
                "episode": getattr(args, "episode", None),
                "tasks": [],
            }
        session_data.setdefault("slot", slot)
        if target:
            session_data["target"] = target
        if gpu_name:
            session_data["gpu"] = gpu_name
        if gpu_mem:
            session_data["gpu_mem_mib"] = gpu_mem
        rate_key = "rate_cu" if unit == "cu" else "rate_cny"
        if rate is not None and mode == "gpu" and declared in (None, "gpu"):
            session_data[rate_key] = rate
            session_data["rate_source"] = "人报（up --rate）"
        elif rate is not None and mode == "gpu":
            print(f"WARN 报的单价 {rate:g} {config.rate_label(unit)} 是按 --mode {declared} 报的，实测是 {mode}，"
                  "这个价不记；结算时用 down --rate 补实际单价", file=sys.stderr)
        elif rate is not None:
            print(f"WARN 实测是无卡模式，按平台固定价记，报的单价 {rate:g} {config.rate_label(unit)} 不记", file=sys.stderr)
        elif mode == "gpu" and rate_key not in session_data:
            scope_flag = config.cli_scope_flags(cfg_global, ctx["cfg_local"], provider, slot)
            matched_cu = False
            if provider in ("colab", "colab-drive") and gpu_name:
                cu_rates = st.get("cu_rates", {}) or {}
                cu_fb = float(st.get("cu_rate_fallback", 1.5))
                ref_rate, missed = config.lookup_gpu_rate(gpu_name, cu_rates, cu_fb)
                if not missed:
                    matched_cu = True
                    print(
                        f"INFO 单价未显式指定：已按实测卡型 {gpu_name} 自动匹配参考价 {ref_rate:g} CU/小时"
                        f"（结算时可用 cloud down{scope_flag} --rate <单价> 覆写）"
                    )
            if not matched_cu:
                print(
                    f"WARN 没报单价：账本会按参考价估算（{config.rate_label(unit)}）。"
                    f"结算时可用 cloud down{scope_flag} --rate <单价> 补上",
                    file=sys.stderr,
                )
        if declared and mode != declared:
            session_data["mode_corrected"] = f"up 声明 --mode {declared}，实测为 {mode}，按实测记账"
        sfile.parent.mkdir(parents=True, exist_ok=True)
        paths.atomic_write(sfile, json.dumps(session_data, ensure_ascii=False, indent=2))
        if not resumed:
            print(f"[OK] 会话已开启: {session_data['session']} (后端: {provider}, 槽位: {slot}, 模式: {mode})")
        return 0
    finally:
        if alloc_lock is not None:
            alloc_lock.unlink(missing_ok=True)

def cmd_down(args: argparse.Namespace) -> int:
    """关机/释放结算命令：按后端+槽位双单位精算费用，落盘账簿，只释放对应槽位实例。"""
    ctx = transport.cloud_context_impl(args)
    cfg_global = ctx["cfg_global"]
    provider = ctx["provider"]
    slot = ctx["slot"]
    slot_explicit = ctx["slot_explicit"]
    host = ctx["host"]
    rpaths = ctx["rpaths"]
    st = ctx["settings"]
    drive_root = ctx.get("drive_root")

    sfile = transport.session_file_for(provider, slot, migrate=False)
    if not sfile.exists():
        all_sessions = transport.list_active_sessions()
        if slot_explicit and getattr(args, "provider", None) is None:
            matches = [s for s in all_sessions if s["slot"] == slot]
            if len(matches) == 1:
                provider = matches[0]["provider"]
                st = config.provider_settings(cfg_global, provider)
                rpaths = config.provider_remote_paths(cfg_global, provider)
                prof = config.provider_profile(ctx["cfg_local"], provider, slot=slot)
                host = config.provider_ssh_host(cfg_global, ctx["cfg_local"], provider, slot=slot)
                drive_root = transport.resolve_drive_root(st, prof) if provider == "colab-drive" else None
                sfile = matches[0]["_file"]
            elif len(matches) > 1:
                provs = ", ".join(m["provider"] for m in matches)
                raise SystemExit(f"FAIL 多个后端存在槽位 {slot!r} 的活跃会话 ({provs})，请显式传入 --provider")
        elif not slot_explicit and getattr(args, "provider", None) is None and not os.environ.get("AVA_CLOUD_PROVIDER", "").strip():
            def_matches = [s for s in all_sessions if s["slot"] == config.DEFAULT_SLOT]
            if len(def_matches) == 1:
                provider = def_matches[0]["provider"]
                st = config.provider_settings(cfg_global, provider)
                rpaths = config.provider_remote_paths(cfg_global, provider)
                prof = config.provider_profile(ctx["cfg_local"], provider, slot=slot)
                host = config.provider_ssh_host(cfg_global, ctx["cfg_local"], provider, slot=slot)
                drive_root = transport.resolve_drive_root(st, prof) if provider == "colab-drive" else None
                sfile = def_matches[0]["_file"]
            elif len(def_matches) > 1:
                provs = ", ".join(m["provider"] for m in def_matches)
                raise SystemExit(
                    f"FAIL 多个后端同时存在默认槽位 (default) 的活跃会话 ({provs})，请显式传入 --provider"
                )

    session_info: dict = {}
    session_corrupt = False
    if sfile.exists():
        try:
            session_info = json.loads(sfile.read_text(encoding="utf-8"))
        except Exception as e:
            session_corrupt = True
            print(f"WARN 会话文件损坏，按未知会话结算（时长/费用不可靠）: {e}",
                  file=sys.stderr)

    # 若未显式传 --provider，优先继承活跃会话自己的 provider/unit，防止切默认后端后算错账
    if getattr(args, "provider", None) is None and session_info.get("provider") in config.VALID_PROVIDERS:
        provider = session_info["provider"]
        st = config.provider_settings(cfg_global, provider)
        rpaths = config.provider_remote_paths(cfg_global, provider)
        prof = config.provider_profile(ctx["cfg_local"], provider, slot=slot)
        host = config.provider_ssh_host(cfg_global, ctx["cfg_local"], provider, slot=slot)
        drive_root = transport.resolve_drive_root(st, prof) if provider == "colab-drive" else None

    unit = config.billing_unit_of(cfg_global, provider)
    if provider == "colab-drive":
        reachable = bool(drive_root and cloud_drive.is_drive_reachable(drive_root)
                         and (hb := cloud_drive.parse_worker_heartbeat(drive_root)) and hb.get("online"))
    else:
        transport.require_local_cloudflared(config.provider_profile(ctx["cfg_local"], provider, slot=slot))
        reachable = transport.is_ssh_reachable(host)

    rate_arg = config.check_rate(getattr(args, "rate", None), unit=unit)
    if not sfile.exists() and not reachable:
        if not slot_explicit and rate_arg is None:
            all_sessions = transport.list_active_sessions()
            if all_sessions:
                desc = "、".join(f"{s['provider']}:{s['slot']}" for s in all_sessions)
                first = all_sessions[0]
                raise SystemExit(
                    f"FAIL 默认槽位 (default) 没有活跃会话且实例未连通，当前有其他并发槽位在运行（{desc}）。\n"
                    f"     请指定 --slot 结算并释放目标实例，例如：\n"
                    f"       python -m pipeline.cloud down --provider {first['provider']} --slot {first['slot']}"
                )
        if rate_arg is not None:
            lfile, entry = transport.rewrite_ledger_lines(
                lambda lines: config.rerate_last_entry(
                    lines,
                    rate_arg,
                    datetime.now().strftime("%Y-%m-%d"),
                    slot=slot,
                    provider=provider,
                )
            )
            cost_val = entry.get("cu") if entry.get("unit") == "cu" else entry.get("cny", 0.0)
            print(f"[*] 没有活跃会话、实例已关：把最近一条结算（会话 {entry['session']}）的估算单价改为 "
                  f"{rate_arg:g} {config.rate_label(entry.get('unit', 'cny'))}，重算为 {config.cost_prefix(entry.get('unit', 'cny'))}{cost_val:.4f}"
                  f"（时长 {entry['gpu_seconds']}s 不变）")
            return 0

    mode = session_info.get("mode")
    if not mode:
        if provider == "colab-drive":
            mode = "gpu" if reachable else "unknown"
        elif reachable:
            mode = config.detect_runtime_mode_from_gpu_probe(transport.ssh("nvidia-smi -L", host=host, check=False).returncode)
        else:
            mode = "unknown"

    gpu_name = session_info.get("gpu")
    if mode == "gpu" and not gpu_name and reachable:
        if provider == "colab-drive" and drive_root is not None:
            hb_gpu = cloud_drive.parse_worker_heartbeat(drive_root) or {}
            gpu_name = hb_gpu.get("gpu")
        else:
            gpu_name = config.parse_gpu_query(transport.ssh(config.GPU_QUERY_CMD, host=host, check=False).stdout)[0]

    reported = rate_arg
    if reported is None:
        r_key = "rate_cu" if unit == "cu" else "rate_cny"
        if isinstance(session_info.get(r_key), (int, float)):
            reported = float(session_info[r_key])
    rate, rate_estimate_note = config.session_rate(cfg_global, mode, gpu_name, reported, provider=provider)

    budget = float(st.get("budget_per_episode_cu", 1.5) if unit == "cu" else st.get("budget_per_episode_cny", 0.35))
    up_epoch = session_info.get("up_epoch", time.time())
    duration_sec = int(max(time.time() - up_epoch, 0))
    cost_val = config.calculate_session_cost(duration_sec, rate)
    down_time = datetime.now().strftime("%H:%M:%S")

    note = None
    if not reachable:
        note = (
            "实例在结算前已停止响应（多为 watchdog 自动释放/关机）；"
            "gpu_seconds 为上界估计，含关机到本地发现之间的延迟"
        )
    if session_corrupt:
        note = (note + "；" if note else "") + "会话文件损坏，时长从 0 起算，费用严重低估"
    if rate_estimate_note:
        note = (note + "；" if note else "") + rate_estimate_note

    slot_label = f", 槽位: {slot}" if slot != config.DEFAULT_SLOT else ""
    slot_flag = config.cli_scope_flags(cfg_global, ctx["cfg_local"], provider, slot)

    # 先核查远端活跃任务再结算与删除会话文件，避免拒绝关机却提前清空会话计时
    # 例外：无活跃会话文件且显式传 --rate 的手动结算（D131），允许照常补记一条账目但仍不强制关机
    deferred_active_tasks: Any = None
    if provider == "colab-drive" and drive_root is not None:
        cloud_drive.clear_drive_hold(drive_root)
        active_jobs = cloud_drive.active_drive_jobs(drive_root) if reachable else []
        if active_jobs and not getattr(args, "force", False):
            if sfile.exists() or rate_arg is None:
                print(f"[*] 提示: 已解除会话保持；Drive 队列仍有未完成任务 ({active_jobs})，暂不结算也不释放运行时，保留当前会话继续计费。")
                print(f"    如需强制释放请加 --force: python -m pipeline.cloud down --force --provider colab-drive{slot_flag}")
                return 0
            deferred_active_tasks = active_jobs
    elif reachable:
        transport.ssh(f"rm -f {rpaths['hold_path']}", host=host, check=False)
        active_tasks = transport.remote_active_tasks(host=host)
        if active_tasks and not getattr(args, "force", False):
            if sfile.exists() or rate_arg is None:
                print(f"[*] 提示: 已解除远端会话保持；远端仍有活跃的后台任务正在运行 ({active_tasks})，暂不结算也不关机，保留当前会话继续计费。")
                print(f"    待任务完成后再运行 down，或加 --force 强制停机: python -m pipeline.cloud down --force{slot_flag}")
                return 0
            deferred_active_tasks = active_tasks

    ledger_entry = config.format_ledger_entry(
        session_id=session_info.get("session", f"manual_{datetime.now().strftime('%Y%m%d_%H%M%S')}"),
        up_time=session_info.get("up", down_time),
        down_time=down_time,
        gpu_seconds=duration_sec,
        cost_cny=cost_val,
        episode=session_info.get("episode"),
        tasks=session_info.get("tasks", []),
        budget_cny=budget,
        mode=mode,
        note=note,
        gpu=gpu_name,
        rate_cny=rate,
        provider=provider,
        billing_unit=unit,
        slot=slot,
    )
    lfile = transport.append_ledger_entry(ledger_entry)

    if sfile.exists() and not session_corrupt:
        sfile.unlink()

    print("=" * 60)
    print(f"会话结算完成（后端: {provider}{slot_label}）：")
    print(f"  会话模式: {mode} (计费单价: {config.fmt_rate(rate, unit)})")
    print(f"  运行时长: {duration_sec // 60} 分 {duration_sec % 60} 秒 ({duration_sec}s)")
    print(f"  本次计费: {config.fmt_amount(cost_val, unit)}")
    if ledger_entry["over_budget"]:
        print("  " + config.ansi("91", f"⚠️  警告: 本次花费超出单期预算 {config.fmt_amount(budget, unit, 2)}！"))
    elif ledger_entry["budget_scoped"]:
        print(f"  预算状态: 达标 (≤ {config.fmt_amount(budget, unit, 2)})")
    else:
        print(f"  预算状态: 本会话未绑定某一期（{ledger_entry['episode']}），单期预算不适用")
    print(f"  账簿记录: → {lfile}")
    print("=" * 60)

    if deferred_active_tasks:
        print(f"[*] 提示: 远端仍有活跃任务 ({deferred_active_tasks})，账簿已结算，暂不关机。")
        print(f"    如需强制停机请加 --force: python -m pipeline.cloud down --force{slot_flag}")
        return 0

    if provider == "colab-drive" and drive_root is not None:
        flag = cloud_drive.request_drive_shutdown(drive_root)
        print(f"[*] 已写入 Colab 运行时释放信号: {flag}")
        if not reachable:
            print("[提示] Worker 当前已离线；请在 Colab 页面确认运行时已断开以停止 CU 消耗。")
            return 0
        print("[*] 等待 Colab Worker 响应并断开运行时（最多 60 秒）...")
        for step_i in range(1, 13):
            time.sleep(5)
            hb_now = cloud_drive.parse_worker_heartbeat(drive_root)
            if not hb_now or not hb_now.get("online"):
                print("[OK] Worker 已停止心跳，Colab 运行时已释放。")
                return 0
            if step_i % 3 == 0:
                print(f"    …已等待 {step_i * 5}s / 60s", flush=True)
        print("[!] 60 秒内 Worker 仍在心跳（Drive 同步可能有延迟），请到 Colab 界面确认断开连接。")
        return 0

    if provider == "colab":
        prof_down = config.provider_profile(ctx["cfg_local"], provider, slot=slot)
        if prof_down.get("proxy_type") == "colab_cli":
            sess_name = str(
                prof_down.get("colab_session")
                or cloud_colab_cli.colab_session_name_for_slot(slot)
            )
            sessions_file = cloud_colab_cli.colab_cli_sessions_file()
            has_cli_session = cloud_colab_cli.session_exists_in_store(sessions_file, sess_name)
            if reachable or has_cli_session:
                cli_cmd = cloud_colab_cli.resolve_colab_cli_command(explicit_bin=prof_down.get("cli_bin"))
                transport.close_ssh_control_master(host)
                if cli_cmd is None:
                    print(
                        f"FAIL 未检测到 google-colab-cli，无法释放运行时 {sess_name}；"
                        f"请手动执行 `colab stop -s {sess_name}` 或在 Colab 网页端释放！",
                        file=sys.stderr,
                    )
                    return 1
                print(f"[*] 正在经 google-colab-cli 释放运行时 ({sess_name})...")
                ok_stop, stop_msg = cloud_colab_cli.stop_colab_runtime(
                    sess_name, sessions_file=sessions_file, cli_cmd=cli_cmd
                )
                if ok_stop:
                    print(f"[OK] 已验证：Colab 运行时 {sess_name} 已停止并释放（CU 计费已停止）。")
                    return 0
                print(f"FAIL colab stop 释放 {sess_name} 失败: {stop_msg}", file=sys.stderr)
                return 1

    if reachable:
        if provider == "colab":
            print("[*] 正在通知 Colab 运行时释放（runtime.unassign）...")
            unassign = rpaths["unassign_path"]
            transport.ssh(
                f"touch {shlex.quote(unassign)} && "
                f"(nohup {shlex.quote(rpaths['remote_python'])} -c 'from google.colab import runtime; runtime.unassign()' >/dev/null 2>&1 &); sleep 1",
                host=host,
                check=False,
                timeout=15,
            )
            transport.close_ssh_control_master(host)
            print("[*] 正在验证 Colab 隧道是否已断开（最多等 60 秒）...")
            for _ in range(12):
                time.sleep(5)
                if not transport.is_ssh_reachable(host):
                    print("[OK] 已验证：Colab SSH 隧道已断开，运行时释放信号已生效。")
                    return 0
            print("[WARN] 60 秒内 SSH 仍可达（若通过终端直跑未走 Notebook 内核，runtime.unassign 需由 Bootstrap sentinel 执行）；请在 Colab 页面点「断开连接并删除运行时」。", file=sys.stderr)
            return 1

        print("[*] 正在发送远端停机指令...")
        transport.ssh("nohup /usr/bin/shutdown -h now >/dev/null 2>&1 & sleep 1", host=host, check=False, timeout=15)
        transport.close_ssh_control_master(host)

        print("[*] 正在验证实例是否真的停止响应（最多等 60 秒）...")
        for _ in range(12):
            time.sleep(5)
            if not transport.is_ssh_reachable(host):
                print("[OK] 已验证：实例已停止响应，关机生效。")
                return 0
        print("[FAIL] 60 秒内实例仍可连接，关机未生效 —— 不会假装成功。", file=sys.stderr)
        print(f"       请到控制台手动关机：https://www.autodl.com/console/instance/list", file=sys.stderr)
        return 1

    if provider == "colab":
        print("[提示] Colab 运行时当前不可达（可能已释放）。请在 Colab 页面确认 CU 计费已停止。")
    else:
        print(f"[提示] 实例当前不可达（可能已关机）。请在控制台确认计费已停止：")
        print(f"       https://www.autodl.com/console/instance/list")
    return 0

def cmd_hold(args: argparse.Namespace) -> int:
    """D130：人要求配完不关机。写保持标记（再次 hold 即续期），看门狗到期前不做空闲关机/释放。"""
    ctx = transport.cloud_context_impl(args)
    cfg_global, provider, host, rpaths = ctx["cfg_global"], ctx["provider"], ctx["host"], ctx["rpaths"]
    seconds = int(ctx["settings"].get("hold_seconds", ssh_plan.DEFAULT_HOLD_SECONDS))

    if provider == "colab-drive":
        drive_root = transport.require_drive_root_impl(ctx)
        now = int(time.time())
        start, until = cloud_drive.write_drive_hold(drive_root, seconds, now_epoch=now)
        renewed = start < now
        print(f"[OK] Drive 保持标记已写入，有效至 {datetime.fromtimestamp(until).strftime('%H:%M')}（本机时间）"
              f"（{(until - now) // 60} 分钟后自动释放{'；已续期，已保持 ' + str((now - start) // 60) + ' 分钟' if renewed else ''}）。"
              "用完 cloud release，或直接 cloud down")
        return 0

    transport.require_local_cloudflared(ctx["profile"])
    if not transport.is_ssh_reachable(host):
        raise SystemExit("FAIL 实例联系不上：没开机，或已经被看门狗关掉了，hold 无从谈起")
    wd_path = rpaths["watchdog_path"]
    hold_path = rpaths["hold_path"]
    if not transport.watchdog_supports_hold(host, wd_path):
        idle_sec = int(ctx["settings"].get("idle_shutdown_seconds", config.DEFAULT_IDLE_SHUTDOWN_SECONDS))
        wd_log = "/content/watchdog.log" if provider == "colab" else "/root/watchdog.log"
        wd_script = ssh_plan.generate_watchdog_script(
            idle_sec,
            heartbeat_path=rpaths["heartbeat_path"],
            hold_path=hold_path,
            unassign_path=rpaths["unassign_path"] or None,
            log_path=wd_log,
        )
        res = transport.ssh(ssh_plan.build_watchdog_deploy_command(
            wd_script,
            heartbeat_path=rpaths["heartbeat_path"],
            script_path=wd_path,
            log_path=wd_log,
        ), host=host, check=False)
        if res.returncode != 0 or not res.stdout.strip():
            raise SystemExit(f"FAIL 远端看门狗是旧版、不认保持标记，换新版没成功（returncode={res.returncode}，"
                             f"stderr={res.stderr.strip()!r}）；不写标记，免得以为保住了")
        print(f"[*] 远端看门狗是旧版，已换成认保持标记的新版（PID {res.stdout.strip()}）")
    res = transport.ssh(ssh_plan.hold_write_command(seconds, hold_path=hold_path), host=host, check=False)
    hold = ssh_plan.parse_hold(res.stdout) if res.returncode == 0 else None
    if hold is None:
        raise SystemExit(f"FAIL 保持标记没写上（returncode={res.returncode}，stderr={res.stderr.strip()!r}）")
    start, until, now = hold
    renewed = start < now
    print(f"[OK] 保持开机到 {datetime.fromtimestamp(until).strftime('%H:%M')}（本机时间）"
          f"（{(until - now) // 60} 分钟后自动释放{'；已续期，从第一次 hold 起算已保持 ' + str((now - start) // 60) + ' 分钟' if renewed else ''}）。"
          "实例这段时间一直计费；用完 cloud release，或直接 cloud down")
    return 0

def cmd_release(args: argparse.Namespace) -> int:
    """D130：撤掉保持标记，看门狗恢复空闲关机/释放。"""
    ctx = transport.cloud_context_impl(args)
    provider, host, rpaths, st = ctx["provider"], ctx["host"], ctx["rpaths"], ctx["settings"]
    idle_sec = int(st.get("idle_shutdown_seconds", config.DEFAULT_IDLE_SHUTDOWN_SECONDS))
    if provider == "colab-drive":
        drive_root = transport.require_drive_root_impl(ctx)
        cloud_drive.clear_drive_hold(drive_root)
        print(f"[OK] 已撤 Drive 保持标记：没有活跃任务时，Worker 约 {idle_sec} 秒后自动释放（要马上释放用 cloud down）")
        return 0
    transport.require_local_cloudflared(ctx["profile"])
    if not transport.is_ssh_reachable(host):
        print("[*] 实例联系不上，已经关了，没有要撤的保持")
        return 0
    res = transport.ssh(f"rm -f {rpaths['hold_path']}", host=host, check=False)
    if res.returncode != 0:
        raise SystemExit(f"FAIL 保持标记没删掉（returncode={res.returncode}，stderr={res.stderr.strip()!r}）")
    print(f"[OK] 已撤保持：没有 ava- 任务时，看门狗约 {idle_sec} 秒后关机/释放（要马上结算用 cloud down）")
    return 0

def _probe_slot_summary(
    cfg_global: dict,
    cfg_local: dict,
    sdata: dict[str, Any],
    *,
    cached_probe: tuple[bool, str | None, Sequence[str], tuple[int, int, int] | None] | None = None,
) -> str:
    """采集并格式化单个活跃会话槽位的汇总行（支持复用主槽位已采集的探针结果免重复 SSH）。"""
    sp = str(sdata.get("provider") or "autodl")
    sl = str(sdata.get("slot") or config.DEFAULT_SLOT)
    su = str(sdata.get("billing_unit") or config.billing_unit_of(cfg_global, sp))
    s_st = config.provider_settings(cfg_global, sp)
    s_rpaths = config.provider_remote_paths(cfg_global, sp)
    s_prof = config.provider_profile(cfg_local, sp, slot=sl)
    s_host = config.provider_ssh_host(cfg_global, cfg_local, sp, slot=sl)

    s_online = False
    s_gpu: str | None = sdata.get("gpu")
    s_tasks: list[str] = list(sdata.get("tasks") or [])
    s_hold: tuple[int, int, int] | None = None

    if cached_probe is not None:
        c_online, c_gpu, c_tasks, c_hold = cached_probe
        s_online = c_online
        if c_gpu:
            s_gpu = c_gpu
        if c_online:
            s_tasks = list(c_tasks)
            s_hold = c_hold
        if sp == "colab-drive":
            droot = transport.resolve_drive_root(s_st, s_prof)
            s_host = str(droot or "drive")
    elif sp == "colab-drive":
        droot = transport.resolve_drive_root(s_st, s_prof)
        s_host = str(droot or "drive")
        hb = cloud_drive.parse_worker_heartbeat(droot) if droot and cloud_drive.is_drive_reachable(droot) else None
        s_online = bool(hb and hb.get("online"))
        if hb:
            s_gpu = hb.get("gpu") or s_gpu
            s_tasks = cloud_drive.active_drive_jobs(droot) if droot else s_tasks
            s_hold = cloud_drive.read_drive_hold(droot) if droot else None
    else:
        cf_ok = True
        try:
            transport.require_local_cloudflared(s_prof)
        except SystemExit:
            cf_ok = False
        if cf_ok:
            s_online = transport.is_ssh_reachable(s_host)
        if s_online:
            g_res = transport.ssh(config.GPU_QUERY_CMD, host=s_host, check=False)
            if g_res.returncode == 0 and g_res.stdout.strip():
                g_name, _ = config.parse_gpu_query(g_res.stdout)
                if g_name:
                    s_gpu = g_name
            s_tasks = transport.remote_active_tasks(host=s_host)
            h_res = transport.ssh(f"cat {s_rpaths['hold_path']} 2>/dev/null; date +%s", host=s_host, check=False)
            s_hold = ssh_plan.parse_hold(h_res.stdout) if h_res.returncode == 0 else None

    mode = str(sdata.get("mode") or "gpu")
    r_key = "rate_cu" if su == "cu" else "rate_cny"
    reported = sdata.get(r_key) if isinstance(sdata.get(r_key), (int, float)) else None
    rate_now, _ = config.session_rate(cfg_global, mode, s_gpu, reported, provider=sp)
    elapsed = int(max(time.time() - float(sdata.get("up_epoch", time.time())), 0))
    cost_now = config.calculate_session_cost(elapsed, rate_now)
    return ssh_plan.format_slot_summary_line(
        provider=sp,
        slot=sl,
        host=s_host,
        online=s_online,
        gpu=s_gpu,
        active_tasks=s_tasks,
        hold=s_hold,
        elapsed_sec=elapsed,
        cost=cost_now,
        unit=su,
    )

def cmd_status(args: argparse.Namespace) -> int:
    """工况与账簿查询命令（支持 AutoDL / Colab SSH / Colab Drive、多槽位汇总、双单位账簿与 --task 任务快照）。"""
    ctx = transport.cloud_context_impl(args)
    cfg_global, provider, slot, slot_explicit, host, rpaths, st, unit = (
        ctx["cfg_global"],
        ctx["provider"],
        ctx["slot"],
        ctx["slot_explicit"],
        ctx["host"],
        ctx["rpaths"],
        ctx["settings"],
        ctx["unit"],
    )
    sfile = transport.session_file_for(provider, slot, migrate=False)
    sdata_primary: dict = {}
    if sfile.exists():
        try:
            sdata_primary = json.loads(sfile.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            sdata_primary = {}

    all_sessions = transport.list_active_sessions() if not slot_explicit else []
    skip_idle_default_probe = (
        not slot_explicit
        and not sfile.exists()
        and bool(all_sessions)
        and not any(s["provider"] == provider and s["slot"] == slot for s in all_sessions)
    )
    primary_probe_cache: tuple[bool, str | None, Sequence[str], tuple[int, int, int] | None] | None = None

    slot_hdr = f" | 槽位: {slot}" if slot != config.DEFAULT_SLOT else ""
    print("=" * 65)
    print(f"  端云工况状态 (当前后端: {provider}{slot_hdr} | 计费单位: {unit.upper()})")
    print("=" * 65)

    if skip_idle_default_probe:
        print("实例连通状态 : " + config.ansi("90", "○ 默认槽位无活跃会话（详见下方并发槽位汇总）"))
    elif provider == "colab-drive":
        drive_root = ctx.get("drive_root")
        reachable_fs = cloud_drive.is_drive_reachable(drive_root)
        hb = cloud_drive.parse_worker_heartbeat(drive_root) if reachable_fs and drive_root else None
        online = bool(hb and hb.get("online"))
        print(f"Drive 队列目录: {drive_root or '未绑定'}")
        status_txt = config.ansi("92", f"● 在线 (心跳延迟 {hb.get('stale_s')}s)") if online else config.ansi("90", "○ 离线 / 未启动")
        print(f"Worker 在线状态: {status_txt}")
        if hb:
            print(f"显卡与显存   : {hb.get('gpu') or '未知'}" + (f", {hb.get('gpu_mem_mib')} MiB" if hb.get("gpu_mem_mib") else ""))
            active_jobs = cloud_drive.active_drive_jobs(drive_root) if drive_root else []
            print(f"活跃队列任务 : {active_jobs or '无'}")
            hold = cloud_drive.read_drive_hold(drive_root) if drive_root else None
            rate_now, _ = config.session_rate(cfg_global, "gpu", hb.get("gpu"), provider="colab-drive")
            print(f"保持开机     : {ssh_plan.hold_status_line(hold, rate_now, unit='cu')}")
            primary_probe_cache = (online, hb.get("gpu"), active_jobs, hold)
        else:
            primary_probe_cache = (online, None, (), None)
        task_opt = getattr(args, "task", None)
        if task_opt and reachable_fs and drive_root:
            q_str = str(task_opt).strip()
            jobs = cloud_drive.list_drive_jobs(drive_root)
            match = next((j for j in jobs if j["job_id"] == q_str), None)
            if match is None:
                task_hint = q_str.removeprefix("ava-")
                match = cloud_drive.latest_job_for(drive_root, task=task_hint)
            if match is None:
                print(f"任务快照     : 未找到与 {q_str} 匹配的 Drive 队列任务")
            else:
                jid = match["job_id"]
                st_dict = match.get("status") or {}
                st_name = str(st_dict.get("state") or "queued")
                raw_log = cloud_drive.read_drive_job_logs(drive_root, jid, lines=40) or ""
                filtered, _ = task_plan.filter_remote_task_log(raw_log)
                non_empty = [ln.strip() for ln in filtered.splitlines() if ln.strip()]
                completed = len(set(config.SEG_DONE_RE.findall(filtered)))
                print(f"任务快照     : {jid} | state={st_name} | 已完成 {completed} 段")
                if non_empty:
                    print(f"最新有效进度 : {non_empty[-1][:120]}")
                if st_name == "failed" and non_empty:
                    print("最近错误尾部 :")
                    for eln in non_empty[-6:]:
                        print(f"               {eln[:140]}")
    else:
        transport.require_local_cloudflared(ctx["profile"])
        reachable = transport.is_ssh_reachable(host)
        ssh_txt = config.ansi("92", "● 运行中 (SSH在线)") if reachable else config.ansi("90", "○ 未开机 / 离线")
        print(f"实例连通状态 : {ssh_txt}")

        if reachable:
            gpu_res = transport.ssh(
                "nvidia-smi --query-gpu=name,memory.total,memory.used,utilization.gpu --format=csv,noheader",
                host=host,
                check=False,
            )
            parsed_gpu: str | None = None
            if gpu_res.returncode == 0 and gpu_res.stdout.strip():
                raw_gpu_line = gpu_res.stdout.strip()
                print(f"显卡与显存   : {raw_gpu_line}")
                parsed_gpu = raw_gpu_line.splitlines()[0].split(",")[0].strip() or None
            else:
                print("显卡与显存   : 无卡模式，未挂载独立 GPU")

            disk_res = transport.ssh(f"df -h {shlex.quote(rpaths['remote_data_disk'])} | tail -1 | awk '{{print $4\" 可用 / \"$2\" 总量 (\"$5\" 已用)\"}}'", host=host, check=False)
            if disk_res.returncode == 0 and disk_res.stdout.strip():
                print(f"数据盘存储   : {disk_res.stdout.strip()}")

            watch_res = transport.ssh(f"pgrep -f '{ssh_plan.watchdog_proc_pattern(rpaths['watchdog_path'])}' >/dev/null && echo '运行中' || echo '未运行'", host=host, check=False)
            print(f"自动关机守卫 : {watch_res.stdout.strip()}")

            active = transport.remote_active_tasks(host=host)
            active_str = f"[{', '.join(active)}]" if active else "无"
            print(f"活跃后台任务 : {active_str}")

            task_opt = getattr(args, "task", None)
            if task_opt:
                task_sess = str(task_opt).strip()
                if not task_sess.startswith("ava-"):
                    task_sess = f"ava-{task_sess}"
                probe_res = transport.ssh(
                    task_plan.build_remote_task_probe_cmd(task_sess, rpaths["remote_log_dir"], rpaths["remote_root"], lines=40),
                    host=host,
                    check=False,
                    timeout=20,
                )
                if probe_res.returncode == 0:
                    snap = task_plan.parse_remote_task_snapshot(probe_res.stdout, session_name=task_sess)
                    ex_txt = f"exit={snap['exit_code']}" if snap["exit_code"] is not None else "运行/未知"
                    print(f"任务快照     : {task_sess} | state={snap['state']} | {ex_txt} | 已完成 {snap['completed_segments']} 段")
                    if snap["latest_progress"]:
                        print(f"最新有效进度 : {snap['latest_progress'][:120]}")
                    if snap["error_tail"]:
                        print("最近错误尾部 :")
                        for eln in snap["error_tail"][:6]:
                            print(f"               {eln[:140]}")

            hold_res = transport.ssh(f"cat {rpaths['hold_path']} 2>/dev/null; date +%s", host=host, check=False)
            hold = ssh_plan.parse_hold(hold_res.stdout) if hold_res.returncode == 0 else None
            sp, su = config.session_unit(cfg_global, sdata_primary, provider)
            r_key = "rate_cu" if su == "cu" else "rate_cny"
            reported = sdata_primary.get(r_key) if isinstance(sdata_primary.get(r_key), (int, float)) else None
            rate_now, _ = config.session_rate(cfg_global, sdata_primary.get("mode", "gpu"), sdata_primary.get("gpu"), reported, provider=sp)
            print(f"保持开机     : {ssh_plan.hold_status_line(hold, rate_now, unit=su)}")
            if provider == "colab" and ctx["profile"].get("proxy_type") == "colab_cli":
                cli_cmd = cloud_colab_cli.resolve_colab_cli_command(explicit_bin=ctx["profile"].get("cli_bin"))
                if cli_cmd is not None:
                    usage = cloud_colab_cli.query_colab_usage(
                        sessions_file=cloud_colab_cli.colab_cli_sessions_file(),
                        cli_cmd=cli_cmd,
                    )
                    if usage:
                        bal = usage.get("balance_cu")
                        rt = usage.get("rate_cu_per_hr")
                        parts_u = []
                        if bal is not None:
                            parts_u.append(f"剩余 {bal:.2f} CU")
                        if rt is not None:
                            parts_u.append(f"当前速率 {rt:.2f} CU/h")
                        if parts_u:
                            print(f"Colab 账户余额: {' | '.join(parts_u)}")
            primary_probe_cache = (True, parsed_gpu, active, hold)
        else:
            primary_probe_cache = (False, None, (), None)

    if sfile.exists():
        try:
            sdata = json.loads(sfile.read_text(encoding="utf-8"))
            sp, su = config.session_unit(cfg_global, sdata, provider)
            s_st = config.provider_settings(cfg_global, sp)
            s_budget = float(s_st.get("budget_per_episode_cu", 1.5) if su == "cu" else s_st.get("budget_per_episode_cny", 0.35))
            mode = sdata.get("mode", "gpu")
            r_key = "rate_cu" if su == "cu" else "rate_cny"
            reported = sdata.get(r_key) if isinstance(sdata.get(r_key), (int, float)) else None
            rate, estimated = config.session_rate(cfg_global, mode, sdata.get("gpu"), reported, provider=sp)
            elapsed = int(time.time() - sdata.get("up_epoch", time.time()))
            cur_cost = config.calculate_session_cost(elapsed, rate)
            s_slot = str(sdata.get("slot") or slot)
            slot_info = f", 槽位: {s_slot}" if s_slot != config.DEFAULT_SLOT else ""
            print("-" * 65)
            print(f"当前活跃会话 : {sdata.get('session')} (后端: {sp}{slot_info}, 开始于 {sdata.get('up')}, 模式: {mode})")
            print(f"已运行时间   : {elapsed // 60} 分 {elapsed % 60} 秒")
            cost_str = config.ansi("91" if cur_cost > s_budget else "92", config.fmt_amount(cur_cost, su))
            print(f"已产生费用   : {cost_str} (单价: {config.fmt_rate(rate, su)}{'，估算' if estimated else ''}, 限额: {config.fmt_amount(s_budget, su, 2)})")
        except Exception as e:
            print(f"WARN 会话文件损坏，无法展示当前会话: {e}", file=sys.stderr)

    if not slot_explicit:
        has_other = any(not (s["provider"] == provider and s["slot"] == slot) for s in all_sessions)
        if has_other or len(all_sessions) > 1:
            print("-" * 65)
            print(f"多实例并发槽位汇总（共 {len(all_sessions)} 个活跃会话）：")
            for sess in all_sessions:
                cache = primary_probe_cache if (sess["provider"] == provider and sess["slot"] == slot) else None
                print(_probe_slot_summary(cfg_global, ctx["cfg_local"], sess, cached_probe=cache))

    lfile = transport.get_ledger_file()
    if lfile.exists():
        summary = config.parse_ledger_summary(lfile.read_text(encoding="utf-8"))
        records = summary["records"]
        tot_sec = summary["total_sec"]
        print("-" * 65)
        print(f"历史账簿统计 : 共 {len(records)} 次会话，累计计费 {tot_sec // 3600}小时{(tot_sec % 3600) // 60}分")
        print(f"累计消费统计 : AutoDL ¥{summary['total_cny']:.2f} | Colab {summary['total_cu']:.4f} CU")
        over_budget_count = sum(1 for r in records if r.get("over_budget"))
        if over_budget_count > 0:
            print(config.ansi("91", f"⚠️  历史超预算会话: {over_budget_count} 次！"))
        else:
            print("预算合规记录 : 全部会话均在预算控制范围内。")
    print("=" * 65)
    return 0
