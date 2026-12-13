"""实例接入、环境诊断、修复维护与代码同步 CLI 命令实现。"""

from __future__ import annotations
import argparse
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any
from .. import cloud_colab_boot, cloud_colab_cli, cloud_drive, paths
from . import config, ssh_plan, transport


def cmd_use(args: argparse.Namespace) -> int:
    """切换默认云算力后端（Code Freeze 例外 ④：只改 cloud.local.json 的 active_provider，保留各后端 profiles）。"""
    try:
        target = config.resolve_provider(cli_provider=args.provider_name)
    except ValueError as exc:
        raise SystemExit(f"FAIL {exc}") from exc
    paths.require_data()
    f_local = paths.CONFIG / "cloud.local.json"
    with transport.cloud_state_lock():
        local = json.loads(f_local.read_text(encoding="utf-8")) if f_local.exists() else {}
        merged = ssh_plan.merge_active_provider(local, target)
        paths.atomic_write(f_local, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
    cfg_global, _ = config.load_cloud_config()
    unit = config.billing_unit_of(cfg_global, target).upper()
    prof = config.provider_profile(merged, target)
    if target == "colab-drive":
        detail = prof.get("drive_root") or "待 cloud connect --drive-root 绑定 / 自动探测"
    else:
        detail = f"host={prof.get('ssh_host')}" + (f" ({prof['server']})" if prof.get("server") else "（尚未 connect）")
    print(f"[OK] 当前默认云端后端已切换为: {target}（计费单位: {unit}，{detail}）")
    return 0

def cmd_connect(args: argparse.Namespace) -> int:
    """接入/换实例（D102 + Colab）：解析 SSH/cloudflared 或绑定 Drive 共享队列，写入对应 profile/slot。

    Code Freeze 第 ④ 条例外：只写 `config/cloud.local.json` 的连接字段，其余键原样保留。
    输出不回显该文件的其他内容。
    """
    cfg_global, cfg_local = config.load_cloud_config()
    try:
        provider = config.resolve_provider(cfg_global, cfg_local, getattr(args, "provider", None))
        slot, slot_explicit = config.resolve_slot(getattr(args, "slot", None), allow_auto=True)
    except ValueError as exc:
        raise SystemExit(f"FAIL {exc}") from exc

    drive_root_arg = getattr(args, "drive_root", None)
    if drive_root_arg and getattr(args, "provider", None) is None:
        provider = "colab-drive"

    paths.require_data()
    f_local = paths.CONFIG / "cloud.local.json"
    local = json.loads(f_local.read_text(encoding="utf-8")) if f_local.exists() else {}

    alloc_lock: Path | None = None
    if slot == "auto":
        slot, alloc_lock = transport.reserve_auto_slot(cfg_global, provider)
        slot_explicit = True
        print(f"[*] 自动分配并发槽位: {slot}")

    try:
        local = json.loads(f_local.read_text(encoding="utf-8")) if f_local.exists() else {}
        if provider == "colab-drive":
            st = config.provider_settings(cfg_global, "colab-drive")
            prof = config.provider_profile(local, "colab-drive", slot=slot)
            if drive_root_arg:
                try:
                    drive_root = cloud_drive.validate_drive_root(drive_root_arg)
                except ValueError as exc:
                    raise SystemExit(f"FAIL {exc}") from exc
            else:
                subpath = str(prof.get("drive_queue_subpath") or (
                    "ava_cloud" if slot == config.DEFAULT_SLOT else f"ava_cloud_{slot}"
                ))
                drive_root = cloud_drive.detect_drive_root(subpath)
                if drive_root is None:
                    slot_flag = f" --slot {slot}" if slot != config.DEFAULT_SLOT else ""
                    raise SystemExit(
                        "FAIL 未自动探测到 Google Drive for Desktop 本地目录。\n"
                        f"     请显式传入: python -m pipeline.cloud connect --provider colab-drive{slot_flag} --drive-root \"<Drive目录>/{subpath}\""
                    )
            resolved_drive = drive_root.resolve()
            with transport.cloud_state_lock():
                latest_local = json.loads(f_local.read_text(encoding="utf-8")) if f_local.exists() else dict(local)
                for other_s in config.list_configured_slots(latest_local, "colab-drive"):
                    if other_s == slot:
                        continue
                    other_prof = config.provider_profile(latest_local, "colab-drive", slot=other_s)
                    other_raw = other_prof.get("drive_root")
                    if other_raw and Path(os.path.expanduser(str(other_raw))).resolve() == resolved_drive:
                        raise SystemExit(
                            f"FAIL 目录 {drive_root} 已绑定在 colab-drive 槽位 {other_s!r}；"
                            "多槽位并发共用同一 Drive 队列目录会导致 shutdown.flag / hold.json 互相误杀。\n"
                            f"     请为槽位 {slot!r} 指定独立目录（如 .../ava_cloud_{slot}）。"
                        )
                cloud_drive.ensure_drive_layout(drive_root)
                merged = ssh_plan.merge_profile_connection(latest_local, "colab-drive", {"drive_root": str(drive_root)}, slot=slot)
                paths.atomic_write(f_local, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
            print(f"[OK] Colab Drive 共享队列已绑定（槽位: {slot}）: {drive_root}")
            hb = cloud_drive.parse_worker_heartbeat(drive_root)
            if hb and hb.get("online"):
                print(f"[OK] Colab Worker 在线：GPU={hb.get('gpu') or '未知'}（心跳延迟 {hb.get('stale_s')}s）")
            else:
                print("[*] 当前未检测到在线 Worker 心跳，请确保 Colab Bootstrap Notebook (MODE=\"drive\") 已运行")
            if merged.get("active_provider", cfg_global.get("provider", "autodl")) != "colab-drive":
                print("[*] 提示: 默认后端仍未切换，如需默认走 Drive 队列请执行: python -m pipeline.cloud use colab-drive")
            return 0

        bp_arg = (getattr(args, "browser_profile", None) or "").strip() or None
        if getattr(args, "browser_login", False):
            if provider != "colab":
                raise SystemExit("FAIL --browser-login 仅支持 --provider colab")
            nb_url = cloud_colab_boot.resolve_colab_notebook_url(
                cfg_global, local, getattr(args, "notebook_url", None), slot=slot
            )
            try:
                prof_dir = cloud_colab_boot.colab_browser_profile_dir(profile_name=bp_arg)
                saved_url = cloud_colab_boot.interactive_browser_login(
                    nb_url,
                    profile_dir=prof_dir,
                    timeout_s=int(getattr(args, "timeout", 300) or 300),
                )
            except (ValueError, RuntimeError) as exc:
                raise SystemExit(f"FAIL {exc}") from exc
            if isinstance(saved_url, str) and saved_url.strip():
                nb_url = saved_url.strip()
            login_conn: dict[str, Any] = {"notebook_url": nb_url, "boot_mode": "browser"}
            if bp_arg:
                login_conn["browser_profile"] = bp_arg
            with transport.cloud_state_lock():
                latest_local = json.loads(f_local.read_text(encoding="utf-8")) if f_local.exists() else dict(local)
                merged = ssh_plan.merge_profile_connection(latest_local, "colab", login_conn, ssh_host=None, slot=slot)
                paths.atomic_write(f_local, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
            print(f"[OK] Google/Colab 登录态已保存到隔离浏览器目录: {prof_dir}")
            slot_flag = f" --slot {slot}" if slot != config.DEFAULT_SLOT else ""
            print(f"[*] 之后执行 `python -m pipeline.cloud up --provider colab --boot-mode browser{slot_flag}` 可自动无头拉起 Colab 并接通 SSH。")
            return 0

        login_text = (getattr(args, "login", None) or "").strip()
        if provider == "colab" and not login_text:
            cli_bin_arg = (getattr(args, "cli_bin", None) or "").strip() or None
            id_arg = (getattr(args, "identity", None) or "").strip() or None
            try:
                cli_cmd = cloud_colab_cli.require_colab_cli_command(explicit_bin=cli_bin_arg)
                identity_path = cloud_colab_cli.resolve_ssh_identity(id_arg)
            except (RuntimeError, ValueError) as exc:
                raise SystemExit(f"FAIL {exc}") from exc

            sess_name = cloud_colab_cli.colab_session_name_for_slot(slot)
            new_cli_target = f"colab-cli:{sess_name}"
            local = json.loads(f_local.read_text(encoding="utf-8")) if f_local.exists() else local
            existing_target = config.connection_target(local, provider=provider, slot=slot)
            existing_sfile = transport.session_file_for(provider, slot, migrate=False)
            if existing_target and existing_target != new_cli_target and (existing_sfile.exists() or transport.ssh_config_file().is_file()):
                existing_alias = config.provider_ssh_host(cfg_global, local, provider, slot=slot)
                reachable_old = transport.probe_reachable_with_retry(existing_alias, should_retry=existing_sfile.exists())
                if reachable_old:
                    rpaths_old = config.provider_remote_paths(cfg_global, provider)
                    active_tasks = transport.remote_active_tasks(host=existing_alias)
                    hold_res = transport.ssh(f"cat {rpaths_old['hold_path']} 2>/dev/null; date +%s", host=existing_alias, check=False)
                    hold = ssh_plan.parse_hold(hold_res.stdout) if hold_res.returncode == 0 else None
                    guard_err = ssh_plan.evaluate_slot_busy_guard(
                        provider=provider,
                        slot=slot,
                        host=existing_alias,
                        slot_explicit=slot_explicit,
                        action="connect",
                        active_tasks=active_tasks,
                        hold=hold,
                        online=True,
                    )
                    if guard_err:
                        raise SystemExit(guard_err)
                elif existing_sfile.exists():
                    transport.settle_replaced_session(
                        existing_sfile,
                        cfg_global,
                        provider=provider,
                        slot=slot,
                        reachable=False,
                        reason="connect 切至 colab_cli 前自动补结算离线旧会话",
                    )

            sessions_file = cloud_colab_cli.colab_cli_sessions_file()
            auth_ok, auth_msg, auth_info = cloud_colab_cli.check_auth_status(
                sessions_file=sessions_file,
                cli_cmd=cli_cmd,
            )
            if not auth_ok:
                print(f"[*] {auth_msg}，启动一次性 Google OAuth2 登录（凭据将存入系统钥匙串）...")
                try:
                    auth_info = cloud_colab_cli.interactive_cli_login(
                        sessions_file=sessions_file,
                        cli_cmd=cli_cmd,
                    )
                except RuntimeError as exc:
                    raise SystemExit(f"FAIL {exc}") from exc
                auth_msg = (auth_info or {}).get("email") or "已登录"

            conn_cli: dict[str, Any] = {
                "server": cloud_colab_cli.COLAB_CLI_HOST,
                "user": cloud_colab_cli.COLAB_CLI_USER,
                "proxy_type": "colab_cli",
                "colab_session": sess_name,
                "ssh_identity": str(identity_path),
                "boot_mode": "cli",
            }
            if cli_bin_arg:
                conn_cli["cli_bin"] = cli_bin_arg
            merged, alias, endpoint = transport.apply_ssh_profile_connection(
                cfg_global, local, f_local, "colab", conn_cli, slot=slot
            )
            slot_desc = f"，槽位 {slot}" if slot != config.DEFAULT_SLOT else ""
            slot_flag = f" --slot {slot}" if slot != config.DEFAULT_SLOT else ""
            print(f"[OK] Google Colab CLI 认证就绪（账号: {auth_msg}，SSH 密钥: {identity_path}）")
            print(f"[OK] colab 连接配置已写入：{endpoint}（别名 {alias}{slot_desc}）")

            drive_cleanup_failed = False
            if getattr(args, "drive_auth", False):
                created_tmp = False
                if not cloud_colab_cli.session_exists_in_store(sessions_file, sess_name):
                    print(f"[*] --drive-auth：分配临时 T4 运行时 {sess_name} 以完成一次性 Drive 授权...")
                    try:
                        cloud_colab_cli.allocate_colab_runtime(
                            sess_name,
                            gpu=cloud_colab_cli.DEFAULT_COLAB_GPU,
                            sessions_file=sessions_file,
                            cli_cmd=cli_cmd,
                        )
                        created_tmp = True
                    except RuntimeError as exc:
                        raise SystemExit(f"FAIL {exc}") from exc
                try:
                    ok_dm = cloud_colab_cli.interactive_drive_mount(
                        sess_name, sessions_file=sessions_file, cli_cmd=cli_cmd
                    )
                    if ok_dm:
                        print("[OK] Google Drive 授权与挂载完成，后续 cloud up 可静默恢复 venv 缓存。")
                    else:
                        print("[WARN] Google Drive 授权未完成（不影响后续 cloud up 在线构建 venv）。", file=sys.stderr)
                except RuntimeError as exc:
                    raise SystemExit(f"FAIL {exc}") from exc
                finally:
                    if created_tmp:
                        ok_stop, stop_msg = cloud_colab_cli.stop_colab_runtime(
                            sess_name, sessions_file=sessions_file, cli_cmd=cli_cmd, force_call=True
                        )
                        if ok_stop:
                            print(f"[*] 已释放临时 Drive 授权运行时 {sess_name}。")
                        else:
                            drive_cleanup_failed = True
                            print(
                                f"FAIL 释放临时 Drive 授权运行时 {sess_name} 失败: {stop_msg}\n"
                                f"     请立即执行 `python -m pipeline.cloud down --provider colab{slot_flag}` 停止计费！",
                                file=sys.stderr,
                            )

            print(f"[*] 之后执行 `python -m pipeline.cloud up --provider colab{slot_flag}` 即可自动选卡开机。")
            if merged.get("active_provider", cfg_global.get("provider", "autodl")) != "colab":
                print("[*] 提示: 如需默认走 Colab，请执行: python -m pipeline.cloud use colab")
            return 1 if drive_cleanup_failed else 0

        if not login_text:
            raise SystemExit(f"FAIL {provider} 需要提供控制台登录指令或隧道主机，如: cloud connect \"ssh -p ...\" --provider {provider}")
        try:
            conn = ssh_plan.parse_colab_connect_target(login_text) if provider == "colab" else ssh_plan.parse_login_command(login_text)
        except ValueError as exc:
            raise SystemExit(f"FAIL 登录指令解析不出：{exc}") from exc

        nb_override = (getattr(args, "notebook_url", None) or "").strip()
        if nb_override and provider == "colab":
            conn["notebook_url"] = nb_override
        if bp_arg and provider == "colab":
            conn["browser_profile"] = bp_arg

        new_target = (
            f"{conn['user']}@{conn['server']}"
            if conn.get("proxy_type") == "cloudflared"
            else f"{conn['user']}@{conn['server']}:{conn['port']}"
        )
        local = json.loads(f_local.read_text(encoding="utf-8")) if f_local.exists() else local
        for other_s in config.list_configured_slots(local, provider):
            if other_s == slot:
                continue
            if config.connection_target(local, provider=provider, slot=other_s) == new_target:
                raise SystemExit(
                    f"FAIL 目标 {new_target} 已绑定在 {provider} 槽位 {other_s!r}；"
                    "将同一实例绑定到多个槽位会导致 hold/unassign 互相干扰。\n"
                    f"     若要操作该实例请直接使用 `--slot {other_s}`。"
                )

        # 防误覆盖护栏：若原槽位仍在线（无论有无任务/hold），阻止覆盖导致孤儿计费；若原会话已离线未结清，自动补入账簿
        existing_target = config.connection_target(local, provider=provider, slot=slot)
        existing_sfile = transport.session_file_for(provider, slot, migrate=False)
        if existing_target and existing_target != new_target and (existing_sfile.exists() or transport.ssh_config_file().is_file()):
            existing_alias = config.provider_ssh_host(cfg_global, local, provider, slot=slot)
            reachable_old = transport.probe_reachable_with_retry(existing_alias, should_retry=existing_sfile.exists())
            if reachable_old:
                rpaths = config.provider_remote_paths(cfg_global, provider)
                active_tasks = transport.remote_active_tasks(host=existing_alias)
                hold_res = transport.ssh(f"cat {rpaths['hold_path']} 2>/dev/null; date +%s", host=existing_alias, check=False)
                hold = ssh_plan.parse_hold(hold_res.stdout) if hold_res.returncode == 0 else None
                guard_err = ssh_plan.evaluate_slot_busy_guard(
                    provider=provider,
                    slot=slot,
                    host=existing_alias,
                    slot_explicit=slot_explicit,
                    action="connect",
                    active_tasks=active_tasks,
                    hold=hold,
                    online=True,
                )
                if guard_err:
                    raise SystemExit(guard_err)
            elif existing_sfile.exists():
                transport.settle_replaced_session(
                    existing_sfile,
                    cfg_global,
                    provider=provider,
                    slot=slot,
                    reachable=False,
                    reason="connect 换实例前自动补结算离线旧会话",
                )

        merged, alias, endpoint = transport.apply_ssh_profile_connection(
            cfg_global, local, f_local, provider, conn, slot=slot, reject_duplicate_target=True
        )
        slot_desc = f"，槽位 {slot}" if slot != config.DEFAULT_SLOT else ""
        print(f"[OK] {provider} 连接信息已更新：{endpoint}（别名 {alias}{slot_desc}）")

        transport.require_local_cloudflared(conn)
        if not transport.is_ssh_reachable(alias):
            print(f"FAIL 连不上 {endpoint}。实例刚开机可能还没起来，过半分钟再 connect 一次；"
                  "仍不通就确认隧道服务（sshd / cloudflared）是否已就绪", file=sys.stderr)
            return 1
        print("[OK] SSH 连通")
        if provider == "autodl":
            return 0 if transport.ensure_models_link(alias, cfg_global) else 1
        gpu_res = transport.ssh(config.GPU_QUERY_CMD, host=alias, check=False)
        tag, desc, ok = config.evaluate_doctor_gpu(gpu_res.stdout, gpu_res.returncode, provider=provider)
        print(f"{tag:<5} [GPU] {desc}")
        if merged.get("active_provider", cfg_global.get("provider", "autodl")) != "colab":
            print("[*] 提示: 如需默认走 Colab，请执行: python -m pipeline.cloud use colab")
        return 0 if ok else 1
    finally:
        if alloc_lock is not None:
            alloc_lock.unlink(missing_ok=True)

def _doctor_colab_drive(ctx: dict[str, Any], *, task: str | None = None) -> int:
    """colab-drive 后端诊断：本地 Drive 目录、Worker 心跳、代码一致性、GPU 与模型报告。"""
    cfg_global = ctx["cfg_global"]
    drive_root = ctx.get("drive_root")
    print("=" * 65)
    print("  Colab Drive 队列诊断 (pipeline.cloud doctor --provider colab-drive)")
    print("=" * 65)
    all_passed = True

    if cloud_drive.is_drive_reachable(drive_root):
        cloud_drive.ensure_drive_layout(drive_root)
        print(f"OK    [DRIVE] Drive 队列目录可读写: {drive_root}")
    else:
        print(f"FAIL  [DRIVE] Drive 队列目录不可用: {drive_root}")
        print("      修法: 确认 Google Drive for Desktop 已运行，并执行 cloud connect --provider colab-drive --drive-root <路径>")
        return 1

    mf = cloud_drive.read_drive_code_manifest(drive_root)
    if isinstance(mf, str):
        all_passed = False
        print(f"FAIL  [CODE] {mf}")
    else:
        drift = ssh_plan.compare_code_manifest(ssh_plan.code_manifest(paths.ROOT), mf)
        code_ok, code_lines = ssh_plan.code_drift_lines(drift)
        print(f"{'OK' if code_ok else 'FAIL':<5} [CODE] {code_lines[0]}")
        for line in code_lines[1:]:
            print(f"      {line}")
        if not code_ok:
            all_passed = False

    hb = cloud_drive.parse_worker_heartbeat(drive_root)
    if not hb:
        all_passed = False
        print("FAIL  [WORKER] 尚未检测到 Colab Worker 心跳 (heartbeat/worker.json)")
        print("      修法: 在 Colab 运行 tools/ava_colab_bootstrap.ipynb 唯一代码格 (MODE = \"drive\")")
    elif not hb.get("online"):
        all_passed = False
        print(f"FAIL  [WORKER] Colab Worker 心跳已过期（最后上报于 {hb.get('stale_s')}s 前）")
        print("      修法: 检查 Colab 运行时是否已断开，并在 Colab 重跑 Bootstrap 唯一代码格")
    else:
        print(f"OK    [WORKER] Colab Worker 在线（心跳延迟 {hb.get('stale_s')}s，活跃任务: {hb.get('active_job') or '无'}）")
        gpu_str = str(hb.get("gpu") or "")
        vram_mib = hb.get("gpu_mem_mib")
        raw_gpu = f"{gpu_str}, {int(vram_mib)}" if (gpu_str and vram_mib) else ""
        g_tag, g_desc, g_ok = config.evaluate_doctor_gpu(
            raw_gpu, 0 if raw_gpu else 1, provider="colab-drive", task=task
        )
        print(f"{g_tag:<5} [GPU] {g_desc}")
        if not g_ok:
            all_passed = False
        if hb.get("torch_cuda"):
            print(f"OK    [TORCH] PyTorch {hb.get('torch_version', '?')}, CUDA可用=True")
        else:
            all_passed = False
            print(f"FAIL  [TORCH] PyTorch CUDA 不可用 ({hb.get('torch_version', '未知')})")
        if hb.get("disk_free_gb") is not None:
            d_tag, d_desc, d_ok = config.evaluate_doctor_disk(str(hb["disk_free_gb"]), disk_path=ctx["rpaths"]["remote_data_disk"])
            print(f"{d_tag:<5} [DISK] {d_desc}")
            if not d_ok:
                all_passed = False
        reported_models = hb.get("models") or {}
        for m_id in cfg_global.get("models", {}):
            st_m = reported_models.get(m_id)
            if st_m == "ok":
                print(f"OK    [MODEL] {m_id}")
            elif st_m:
                all_passed = False
                print(f"FAIL  [MODEL] {m_id}: {st_m}")
            else:
                print(f"INFO  [MODEL] {m_id}（尚未上报；Colab 按需从 HuggingFace 拉取）")

    print("=" * 65)
    print("[✓] Drive 队列诊断完成。" if all_passed else "[✗] 存在未通过检查项，请依据上方提示处理。")
    return 0 if all_passed else 1

def cmd_doctor(args: argparse.Namespace) -> int:
    """环境自检诊断命令（逐项检查，支持 AutoDL / Colab SSH / Colab Drive）。"""
    ctx = transport.cloud_context_impl(args)
    provider = ctx["provider"]
    slot = ctx["slot"]
    if provider == "colab-drive":
        return _doctor_colab_drive(ctx, task=getattr(args, "task", None))

    cfg_global = ctx["cfg_global"]
    rpaths = ctx["rpaths"]
    host = ctx["host"]
    remote_root = rpaths["remote_root"]
    models_root = rpaths["remote_models"]
    py_exe = rpaths["remote_python"]
    disk_path = rpaths["remote_data_disk"]
    models_spec = cfg_global.get("models", {})

    transport.require_local_cloudflared(ctx["profile"])
    doctor_task = getattr(args, "task", None)
    is_colab_cli = provider == "colab" and ctx["profile"].get("proxy_type") == "colab_cli"
    title = "Google Colab CLI SSH" if is_colab_cli else ("Google Colab SSH" if provider == "colab" else "AutoDL")
    slot_suffix = f" | 槽位: {slot}" if slot != config.DEFAULT_SLOT else ""
    print("=" * 65)
    print(f"  {title} 云端环境诊断 (pipeline.cloud doctor{slot_suffix})")
    print("=" * 65)

    all_passed = True

    if is_colab_cli:
        cli_cmd = cloud_colab_cli.resolve_colab_cli_command(explicit_bin=ctx["profile"].get("cli_bin"))
        if cli_cmd is None:
            print(f"FAIL  [CLI] 未检测到 colab CLI（请运行: {cloud_colab_cli.COLAB_CLI_INSTALL_HINT}）")
            return 1
        auth_ok, auth_msg, _ = cloud_colab_cli.check_auth_status(
            sessions_file=cloud_colab_cli.colab_cli_sessions_file(),
            cli_cmd=cli_cmd,
        )
        if auth_ok:
            print(f"OK    [CLI] google-colab-cli 就绪 ({' '.join(cli_cmd)}，账号: {auth_msg})")
        else:
            print(f"FAIL  [CLI] {auth_msg}")
            print("      修法: python -m pipeline.cloud connect --provider colab")
            return 1

    # 1. SSH 连通性
    ssh_ok = transport.is_ssh_reachable(host)
    if ssh_ok:
        print(f"OK    [SSH] 远端连通 ({host})")
    else:
        print(f"FAIL  [SSH] 无法通过 SSH 连接远端实例 ({host})")
        if provider == "colab":
            print("      修法: 1. 直接运行 cloud up --provider colab [--gpu T4|L4|A100] 选卡开机（首次先 cloud connect --provider colab）；")
            print("            2. 应急浏览器通道: cloud up --provider colab --boot-mode browser；")
            print("            3. 或切换无隧道队列: cloud use colab-drive。")
        else:
            print("      修法: 1. 确认控制台实例是否已开机 (https://www.autodl.com/console/instance/list);")
            print("            2. 换过实例的话，把控制台的 SSH 登录指令交给 cloud connect。")
        return 1

    # 2. NVIDIA GPU
    gpu_res = transport.ssh(config.GPU_QUERY_CMD, host=host, check=False)
    status_tag, desc, passed = config.evaluate_doctor_gpu(
        gpu_res.stdout, gpu_res.returncode, provider=provider, task=doctor_task
    )
    print(f"{status_tag:<5} [GPU] {desc}")
    if not passed:
        all_passed = False

    # 3. 远端代码仓库与内容核对
    repo_res = transport.ssh(f"test -d {remote_root}/.git && cd {remote_root} && git rev-parse --short HEAD", host=host, check=False)
    if repo_res.returncode == 0:
        print(f"OK    [REPO] 远端仓库就绪 ({remote_root}, commit: {repo_res.stdout.strip()})")
    else:
        all_passed = False
        print(f"FAIL  [REPO] 远端仓库不存在或未完成初始化: {remote_root}")
        print("      修法: cloud fix-env（需确认；克隆仓库到远端，已在就跳过）")

    if repo_res.returncode == 0:
        code_ok, code_lines = ssh_plan.code_drift_lines(transport.check_remote_drift(host, cfg_global, provider))
        print(f"{'OK' if code_ok else 'FAIL':<5} [CODE] {code_lines[0]}")
        for line in code_lines[1:]:
            print(f"      {line}")
        if not code_ok:
            all_passed = False

    # 4. PyTorch 与 CUDA 可用性
    torch_cmd = (
        f"{py_exe} -c "
        "'import torch; print(f\"{torch.__version__}___{torch.cuda.is_available()}\")'"
    )
    torch_res = transport.ssh(torch_cmd, host=host, check=False)
    if torch_res.returncode == 0 and "___" in torch_res.stdout:
        t_ver, c_avail = torch_res.stdout.strip().split("___")
        if c_avail == "True":
            print(f"OK    [TORCH] PyTorch {t_ver}, CUDA可用=True")
        elif provider == "colab":
            all_passed = False
            print(f"FAIL  [TORCH] Colab PyTorch {t_ver} CUDA 不可用")
        else:
            print(f"INFO  [TORCH] PyTorch {t_ver} (无卡模式，CUDA暂离线)")
    else:
        all_passed = False
        print(f"FAIL  [TORCH] PyTorch 未安装或环境损坏: {torch_res.stderr.strip()}")
        print(f"      修法: 在 {py_exe} 对应 venv 安装依赖")

    # 5. 数据盘 / Colab 运行盘存储
    disk_res = transport.ssh(f"df -BG {shlex.quote(disk_path)} | tail -1 | awk '{{print $4}}' | tr -d 'G'", host=host, check=False)
    d_tag, d_desc, d_passed = config.evaluate_doctor_disk(disk_res.stdout, disk_path=disk_path)
    print(f"{d_tag:<5} [DISK] {d_desc}")
    if not d_passed:
        all_passed = False

    # 5b. AutoDL 文件存储软链 / Colab Drive 缓存检查
    if provider == "autodl":
        fs_res = transport.ssh(config.FS_MOUNT_CHECK_CMD, host=host, check=False)
        if fs_res.stdout.strip() == "MOUNTED":
            print("OK    [FS] 文件存储 /root/autodl-fs 已挂载")
        else:
            all_passed = False
            print("FAIL  [FS] 文件存储 /root/autodl-fs 没挂载")
            print(f"      修法: 控制台「文件存储」页看 {cfg_global.get('region', '西北B区')} 是否已初始化；"
                  "已初始化仍没挂上就重启实例（文件存储只在开机时挂载）")
        fs = config.fs_models_dir(cfg_global)
        ln_res = transport.ssh(ssh_plan.models_link_script(fs, models_root, create=False), host=host, check=False)
        l_tag, l_desc, l_ok = ssh_plan.evaluate_models_link(ln_res.stdout, fs, models_root)
        print(f"{l_tag:<5} [LINK] {l_desc}")
        if not l_ok:
            all_passed = False
    else:
        drive_cache = str(ctx["settings"].get("drive_cache_dir") or "/content/drive/MyDrive/ava_cache")
        dc_res = transport.ssh(f"test -d {shlex.quote(drive_cache)} && echo MOUNTED || echo MISSING", host=host, check=False)
        if dc_res.stdout.strip() == "MOUNTED":
            print(f"OK    [DRIVE] Drive 依赖缓存已挂载: {drive_cache}")
        else:
            print(f"INFO  [DRIVE] 未挂载 Drive 缓存 {drive_cache}（冷启动可跑，但无法复用 venv 缓存）")

    # 6. 模型资产核查
    print("-" * 65)
    print(f"模型资产在位核查 ({models_root}):")
    for m_id, spec in models_spec.items():
        m_dir = spec.get("dir", m_id)
        min_gb = float(spec.get("min_gb", 1.0))
        desc = spec.get("description", "")
        chk_cmd = (
            f"if [ -d '{models_root}/{m_dir}' ]; then "
            f"  du -s -BG '{models_root}/{m_dir}' | awk '{{print $1}}' | tr -d 'G'; "
            f"else echo 'MISSING'; fi"
        )
        m_res = transport.ssh(chk_cmd, host=host, check=False)
        sz_str = m_res.stdout.strip()
        if sz_str and sz_str != "MISSING":
            try:
                sz_gb = float(sz_str)
                if sz_gb >= min_gb:
                    print(f"OK    [MODEL] {m_id:<30} ({sz_gb:.1f}GB ≥ {min_gb}GB) - {desc}")
                    st_res = transport.ssh(ssh_plan.build_model_structure_probe_cmd(m_dir, models_root=models_root, python=py_exe),
                                  host=host, check=False, timeout=90)
                    st_tag, st_desc = ssh_plan.parse_model_structure_result(st_res.stdout, st_res.returncode)
                    print(f"{st_tag:<5} [STRUCT] {m_id:<30} {st_desc}")
                    if st_tag == "FAIL":
                        all_passed = False
                        print("      修法: cloud fix-env（需确认；重新下载结构校验不过的模型）")
                else:
                    all_passed = False
                    print(f"FAIL  [MODEL] {m_id:<30} 体积不足 ({sz_gb:.1f}GB < {min_gb}GB) - {desc}")
                    print("      修法: cloud fix-env（需确认；补下体积不足的模型）")
            except ValueError:
                all_passed = False
                print(f"FAIL  [MODEL] {m_id:<30} 状态异常 - {desc}")
        else:
            if provider == "colab":
                print(f"INFO  [MODEL] {m_id:<30} 尚未预载到 {models_root}（Colab 支持运行时从 HF 直拉，或先 cloud fix-env 预载）")
            else:
                all_passed = False
                print(f"FAIL  [MODEL] {m_id:<30} 缺失 - {desc}")
                print("      修法: cloud fix-env（需确认；下载缺失的模型）")

    print("=" * 65)
    if all_passed:
        print("[✓] 全部环境与模型指标通过，系统处于可直接出片状态。")
        return 0
    else:
        print("[✗] 存在未通过检查项，请依据上方命令修复后重新运行 doctor。")
        return 1

def cmd_fix_env(args: argparse.Namespace) -> int:
    """按 doctor 的判据修远端环境：仓库缺了就克隆、模型缺 / 小 / 坏就重下（D59，弹卡）。"""
    ctx = transport.cloud_context_impl(args)
    provider = ctx["provider"]
    if provider == "colab-drive":
        print("[*] colab-drive 队列模式的模型与环境由 Colab Bootstrap Cell 1 就地安装；如需预检请在 Colab 运行 Cell 1。")
        return 0
    transport.require_local_cloudflared(ctx["profile"])
    cfg_global = ctx["cfg_global"]
    rpaths = ctx["rpaths"]
    host = ctx["host"]
    remote_root = rpaths["remote_root"]
    models_root = rpaths["remote_models"]
    py_exe = rpaths["remote_python"]
    if not transport.is_ssh_reachable(host):
        raise SystemExit("FAIL 实例不可达/已关机，请先运行 cloud up 开启实例")
    active = transport.remote_active_tasks(host)
    if active:
        raise SystemExit(f"FAIL 远端还有任务在跑（{', '.join(active)}），等它结束再修环境")
    repo_missing = transport.ssh(f"test -d {shlex.quote(remote_root)}/.git", host=host, check=False).returncode != 0
    bad: list[tuple[str, str]] = []
    for m_id, spec in cfg_global.get("models", {}).items():
        m_dir = spec.get("dir", m_id)
        min_gb = float(spec.get("min_gb", 1.0))
        res = transport.ssh(f"du -s -BG {shlex.quote(models_root + '/' + m_dir)} 2>/dev/null | awk '{{print $1}}' | tr -d 'G'",
                   host=host, check=False)
        try:
            ok = float(res.stdout.strip()) >= min_gb
        except ValueError:
            ok = False
        if ok:
            st = transport.ssh(ssh_plan.build_model_structure_probe_cmd(m_dir, models_root=models_root, python=py_exe),
                      host=host, check=False, timeout=90)
            ok = ssh_plan.parse_model_structure_result(st.stdout, st.returncode)[0] != "FAIL"
        if not ok:
            bad.append((m_id, m_dir))
    cmds = ssh_plan.fix_env_commands(remote_root=remote_root, models_root=models_root,
                            repo_missing=repo_missing, bad_models=bad,
                            provider=provider, python=py_exe)
    if not cmds:
        print("OK 仓库与模型都在位，无需修复")
        return 0
    for cmd in cmds:
        print(f"[*] {cmd}")
        res = transport.ssh(cmd, host=host, check=False, timeout=3 * 3600, capture_output=False)
        if res.returncode != 0:
            raise SystemExit(f"FAIL 远端修复失败（退出码 {res.returncode}）：{cmd}")
    print("OK 修复完成；再跑一次 cloud doctor 确认")
    return 0

def cmd_relocate_data(args: argparse.Namespace) -> int:
    return transport.remote_maintenance(args, ssh_plan.relocate_data_script, "远端 data/ 改道数据盘")

def cmd_clean_frames(args: argparse.Namespace) -> int:
    return transport.remote_maintenance(args, ssh_plan.clean_frames_script, "清远端打标帧")

def cmd_sync_code(args: argparse.Namespace) -> int:
    """D107：把本地 pipeline/ config/（不含 *.local.json）pyproject.toml 推到远端或 Drive 队列，再按哈希核对一遍。"""
    ctx = transport.cloud_context_impl(args)
    cfg_global = ctx["cfg_global"]
    provider = ctx["provider"]

    if provider == "colab-drive":
        drive_root = transport.require_drive_root_impl(ctx)
        active = cloud_drive.active_drive_jobs(drive_root)
        if active:
            raise SystemExit(f"FAIL Drive 队列有未完成任务（{', '.join(active)}），跑完再 sync-code")
        local_mf = ssh_plan.code_manifest(paths.ROOT)
        synced = cloud_drive.sync_code_to_drive(drive_root, paths.ROOT, local_mf)
        print(f"[OK] 已同步 {synced} 个代码文件至 Drive {drive_root / 'code'}")
        return 0

    transport.require_local_cloudflared(ctx["profile"])
    host = ctx["host"]
    remote_root = ctx["rpaths"]["remote_root"]
    if not transport.is_ssh_reachable(host):
        raise SystemExit("FAIL 实例不可达/已关机，先 cloud up")
    active = transport.remote_active_tasks(host=host)
    if active:
        raise SystemExit(f"FAIL 远端有任务在跑（{', '.join(active)}），这时换代码会让它半新半旧；跑完再同步")
    code_ok, code_lines = transport.sync_code_to_remote(host, cfg_global, provider, remote_root)
    print(("[OK] " if code_ok else "FAIL ") + "\n     ".join(code_lines))
    return 0 if code_ok else 1
