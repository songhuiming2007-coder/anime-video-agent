"""云端实例保活（hold/release）与多槽位工况/账簿查询（status）命令实现。"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import shlex
import sys
import time
from datetime import datetime
from typing import Any

from .. import cloud_colab_cli, cloud_drive
from . import config, ssh_plan, task_plan, transport


def cmd_hold(args: argparse.Namespace) -> int:
    """D130：人要求配完不关机。写保持标记（再次 hold 即续期），看门狗到期前不做空闲关机/释放。"""
    ctx = transport.cloud_context(args)
    provider, host, rpaths = ctx["provider"], ctx["host"], ctx["rpaths"]
    seconds = int(ctx["settings"].get("hold_seconds", ssh_plan.DEFAULT_HOLD_SECONDS))

    if provider == "colab-drive":
        drive_root = transport.require_drive_root(ctx)
        now = int(time.time())
        start, until = cloud_drive.write_drive_hold(drive_root, seconds, now_epoch=now)
        renewed = start < now
        print(
            f"[OK] Drive 保持标记已写入，有效至 {datetime.fromtimestamp(until).strftime('%H:%M')}（本机时间）"
            f"（{(until - now) // 60} 分钟后自动释放{'；已续期，已保持 ' + str((now - start) // 60) + ' 分钟' if renewed else ''}）。"
            "用完 cloud release，或直接 cloud down"
        )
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
        res = transport.ssh(
            ssh_plan.build_watchdog_deploy_command(
                wd_script,
                heartbeat_path=rpaths["heartbeat_path"],
                script_path=wd_path,
                log_path=wd_log,
            ),
            host=host,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            raise SystemExit(
                f"FAIL 远端看门狗是旧版、不认保持标记，换新版没成功（returncode={res.returncode}，"
                f"stderr={res.stderr.strip()!r}）；不写标记，免得以为保住了"
            )
        print(f"[*] 远端看门狗是旧版，已换成认保持标记的新版（PID {res.stdout.strip()}）")
    res = transport.ssh(ssh_plan.hold_write_command(seconds, hold_path=hold_path), host=host, check=False)
    hold = ssh_plan.parse_hold(res.stdout) if res.returncode == 0 else None
    if hold is None:
        raise SystemExit(f"FAIL 保持标记没写上（returncode={res.returncode}，stderr={res.stderr.strip()!r}）")
    start, until, now = hold
    renewed = start < now
    print(
        f"[OK] 保持开机到 {datetime.fromtimestamp(until).strftime('%H:%M')}（本机时间）"
        f"（{(until - now) // 60} 分钟后自动释放{'；已续期，从第一次 hold 起算已保持 ' + str((now - start) // 60) + ' 分钟' if renewed else ''}）。"
        "实例这段时间一直计费；用完 cloud release，或直接 cloud down"
    )
    return 0


def cmd_release(args: argparse.Namespace) -> int:
    """D130：撤掉保持标记，看门狗恢复空闲关机/释放。"""
    ctx = transport.cloud_context(args)
    provider, host, rpaths, st = ctx["provider"], ctx["host"], ctx["rpaths"], ctx["settings"]
    idle_sec = int(st.get("idle_shutdown_seconds", config.DEFAULT_IDLE_SHUTDOWN_SECONDS))
    if provider == "colab-drive":
        drive_root = transport.require_drive_root(ctx)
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


def _status_colab_drive(
    args: argparse.Namespace, ctx: dict[str, Any], cfg_global: dict
) -> tuple[bool, str | None, Sequence[str], tuple[int, int, int] | None]:
    task_opt = getattr(args, "task", None)
    q_str: str | None = None
    if task_opt is not None:
        try:
            q_str = task_plan.validate_status_task_name(str(task_opt), provider="colab-drive")
        except ValueError as exc:
            raise SystemExit(f"FAIL {exc}") from exc
    drive_root = ctx.get("drive_root")
    reachable_fs = cloud_drive.is_drive_reachable(drive_root)
    hb = cloud_drive.parse_worker_heartbeat(drive_root) if reachable_fs and drive_root else None
    online = bool(hb and hb.get("online"))
    print(f"Drive 队列目录: {drive_root or '未绑定'}")
    status_txt = (
        config.ansi("92", f"● 在线 (心跳延迟 {hb.get('stale_s')}s)")
        if online
        else config.ansi("90", "○ 离线 / 未启动")
    )
    print(f"Worker 在线状态: {status_txt}")
    if hb:
        print(
            f"显卡与显存   : {hb.get('gpu') or '未知'}"
            + (f", {hb.get('gpu_mem_mib')} MiB" if hb.get("gpu_mem_mib") else "")
        )
        active_jobs = cloud_drive.active_drive_jobs(drive_root) if drive_root else []
        print(f"活跃队列任务 : {active_jobs or '无'}")
        hold = cloud_drive.read_drive_hold(drive_root) if drive_root else None
        rate_now, _ = config.session_rate(cfg_global, "gpu", hb.get("gpu"), provider="colab-drive")
        print(f"保持开机     : {ssh_plan.hold_status_line(hold, rate_now, unit='cu')}")
        probe_cache: tuple[bool, str | None, Sequence[str], tuple[int, int, int] | None] = (
            online,
            hb.get("gpu"),
            active_jobs,
            hold,
        )
    else:
        probe_cache = (online, None, (), None)
    if q_str is not None and reachable_fs and drive_root:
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
    return probe_cache


def _status_ssh(
    args: argparse.Namespace,
    ctx: dict[str, Any],
    *,
    cfg_global: dict,
    provider: str,
    host: str,
    rpaths: dict[str, Any],
    sdata_primary: dict,
) -> tuple[bool, str | None, Sequence[str], tuple[int, int, int] | None]:
    task_opt = getattr(args, "task", None)
    task_sess: str | None = None
    if task_opt is not None:
        try:
            task_sess = task_plan.validate_status_task_name(str(task_opt), provider=provider)
        except ValueError as exc:
            raise SystemExit(f"FAIL {exc}") from exc
    transport.require_local_cloudflared(ctx["profile"])
    reachable = transport.is_ssh_reachable(host)
    ssh_txt = config.ansi("92", "● 运行中 (SSH在线)") if reachable else config.ansi("90", "○ 未开机 / 离线")
    print(f"实例连通状态 : {ssh_txt}")
    if not reachable:
        return (False, None, (), None)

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

    disk_res = transport.ssh(
        f"df -h {shlex.quote(rpaths['remote_data_disk'])} | tail -1 | awk '{{print $4\" 可用 / \"$2\" 总量 (\"$5\" 已用)\"}}'",
        host=host,
        check=False,
    )
    if disk_res.returncode == 0 and disk_res.stdout.strip():
        print(f"数据盘存储   : {disk_res.stdout.strip()}")

    watch_res = transport.ssh(
        f"pgrep -f '{ssh_plan.watchdog_proc_pattern(rpaths['watchdog_path'])}' >/dev/null && echo '运行中' || echo '未运行'",
        host=host,
        check=False,
    )
    print(f"自动关机守卫 : {watch_res.stdout.strip()}")

    active = transport.remote_active_tasks(host=host)
    active_str = f"[{', '.join(active)}]" if active else "无"
    print(f"活跃后台任务 : {active_str}")

    if task_sess is not None:
        probe_res = transport.ssh(
            task_plan.build_remote_task_probe_cmd(
                task_sess, rpaths["remote_log_dir"], rpaths["remote_root"], lines=40
            ),
            host=host,
            check=False,
            timeout=20,
        )
        if probe_res.returncode == 0:
            snap = task_plan.parse_remote_task_snapshot(probe_res.stdout, session_name=task_sess)
            ex_txt = f"exit={snap['exit_code']}" if snap["exit_code"] is not None else "运行/未知"
            print(
                f"任务快照     : {task_sess} | state={snap['state']} | {ex_txt} | 已完成 {snap['completed_segments']} 段"
            )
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
    rate_now, _ = config.session_rate(
        cfg_global, sdata_primary.get("mode", "gpu"), sdata_primary.get("gpu"), reported, provider=sp
    )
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
    return (True, parsed_gpu, active, hold)


def cmd_status(args: argparse.Namespace) -> int:
    """工况与账簿查询命令（支持 AutoDL / Colab SSH / Colab Drive、多槽位汇总、双单位账簿与 --task 任务快照）。"""
    ctx = transport.cloud_context(args)
    if getattr(args, "task", None) is not None:
        try:
            task_plan.validate_status_task_name(str(args.task), provider=ctx["provider"])
        except ValueError as exc:
            raise SystemExit(f"FAIL {exc}") from exc
    cfg_global, provider, slot, slot_explicit, host, rpaths, unit = (
        ctx["cfg_global"],
        ctx["provider"],
        ctx["slot"],
        ctx["slot_explicit"],
        ctx["host"],
        ctx["rpaths"],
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
        primary_probe_cache = _status_colab_drive(args, ctx, cfg_global)
    else:
        primary_probe_cache = _status_ssh(
            args,
            ctx,
            cfg_global=cfg_global,
            provider=provider,
            host=host,
            rpaths=rpaths,
            sdata_primary=sdata_primary,
        )

    if sfile.exists():
        try:
            sdata = json.loads(sfile.read_text(encoding="utf-8"))
            sp, su = config.session_unit(cfg_global, sdata, provider)
            s_st = config.provider_settings(cfg_global, sp)
            s_budget = float(
                s_st.get("budget_per_episode_cu", 1.5)
                if su == "cu"
                else s_st.get("budget_per_episode_cny", 0.35)
            )
            mode = sdata.get("mode", "gpu")
            r_key = "rate_cu" if su == "cu" else "rate_cny"
            reported = sdata.get(r_key) if isinstance(sdata.get(r_key), (int, float)) else None
            rate, estimated = config.session_rate(cfg_global, mode, sdata.get("gpu"), reported, provider=sp)
            elapsed = int(time.time() - sdata.get("up_epoch", time.time()))
            cur_cost = config.calculate_session_cost(elapsed, rate)
            s_slot = str(sdata.get("slot") or slot)
            slot_info = f", 槽位: {s_slot}" if s_slot != config.DEFAULT_SLOT else ""
            print("-" * 65)
            print(
                f"当前活跃会话 : {sdata.get('session')} (后端: {sp}{slot_info}, 开始于 {sdata.get('up')}, 模式: {mode})"
            )
            print(f"已运行时间   : {elapsed // 60} 分 {elapsed % 60} 秒")
            cost_str = config.ansi("91" if cur_cost > s_budget else "92", config.fmt_amount(cur_cost, su))
            print(
                f"已产生费用   : {cost_str} (单价: {config.fmt_rate(rate, su)}{'，估算' if estimated else ''}, 限额: {config.fmt_amount(s_budget, su, 2)})"
            )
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
