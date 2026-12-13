"""远端任务执行、日志跟踪、阻塞等待、期产物同步与番池打标 CLI 命令实现。"""

from __future__ import annotations
import argparse
import json
import shlex
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from .. import cloud_colab_boot, cloud_colab_cli, cloud_drive, paths
from . import config, ssh_plan, task_plan, transport


def cmd_exec(args: argparse.Namespace) -> int:
    """远端执行核心：一律 tmux 包裹后台化，仅 --fg 允许直连短命令。"""
    ctx = transport.cloud_context_impl(args)
    slot = ctx["slot"]
    if ctx["provider"] == "colab-drive":
        raise SystemExit("FAIL colab-drive 为无隧道队列模式，不支持 exec；请改用 run / sync-code 或切换到 --provider colab")
    transport.require_local_cloudflared(ctx["profile"])
    host = ctx["host"]
    rpaths = ctx["rpaths"]
    remote_cmd = args.command.strip()

    if not transport.is_ssh_reachable(host):
        slot_flag = f" --slot {slot}" if slot != config.DEFAULT_SLOT else ""
        raise SystemExit(f"FAIL 远端实例不可达 ({host})。请先运行 python -m pipeline.cloud up{slot_flag} 确认开机。")

    # 1. 前台直连通道（严格限制 <60s 探针短命令）
    if args.fg:
        print(f"[*] 前台直连执行 (限短命令, Host: {host}): {remote_cmd}")
        try:
            # BatchMode 与 _ssh 同标配（公钥失效必须立刻失败，不许挂交互）；
            # timeout 兑现上面「限 <60s」的承诺——裸 run 会把挂死的远端命令
            # 变成本地进程永久挂起（2026-09-16 审计 R2）
            p = subprocess.run([*transport.ssh_base(), "-o", "BatchMode=yes", host, remote_cmd],
                               timeout=60)
        except subprocess.TimeoutExpired:
            print("FAIL 前台命令 60s 未返回，已掐断——长任务去掉 --fg 走 tmux 通道",
                  file=sys.stderr)
            return 124
        return p.returncode

    # 2. 默认后台 tmux 通道
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    session_name = f"ava-{ts}"
    tmux_cmd, log_path = task_plan.build_exec_tmux_command(
        remote_cmd,
        session_name,
        log_dir=rpaths["remote_log_dir"],
        heartbeat_path=rpaths["heartbeat_path"],
    )

    transport.ssh(tmux_cmd, host=host, check=True)

    slot_flag = f" --slot {slot}" if slot != config.DEFAULT_SLOT else ""
    print("=" * 65)
    print(f"OK    远端后台任务已启动 (Host: {host}, tmux 会话: {session_name})")
    print(f"      远端命令: {remote_cmd}")
    print(f"      日志文件: {log_path}")
    print(f"      查看进度: python -m pipeline.cloud logs {session_name} -f{slot_flag}")
    print("=" * 65)
    return 0

def cmd_logs(args: argparse.Namespace) -> int:
    """查看或追踪远端 tmux 任务日志（默认过滤第三方 ML 噪音，加 --raw 看全量；支持位置参数与 --session）。"""
    ctx = transport.cloud_context_impl(args)
    session_name = (
        getattr(args, "session_opt", None)
        or getattr(args, "session", None)
        or "ava-tts"
    ).strip()
    if session_name.endswith(".log"):
        session_name = session_name[:-4]
    raw_mode = bool(getattr(args, "raw", False))
    lines_n = max(1, int(getattr(args, "lines", 30) or 30))

    if ctx["provider"] == "colab-drive":
        drive_root = transport.require_drive_root_impl(ctx)
        jobs = cloud_drive.list_drive_jobs(drive_root)
        job_id = session_name
        if not any(j["job_id"] == job_id for j in jobs):
            # 允许传 task/ava-tts 等模糊前缀匹配最近任务
            task_hint = session_name.removeprefix("ava-")
            match = cloud_drive.latest_job_for(drive_root, task=task_hint) or (jobs[0] if jobs else None)
            if not match:
                print("FAIL Drive 队列中没有任何任务日志", file=sys.stderr)
                return 1
            job_id = match["job_id"]
        if not args.follow:
            content = cloud_drive.read_drive_job_logs(drive_root, job_id, lines=lines_n if raw_mode else max(lines_n * 4, 200))
            if content is None:
                print(f"FAIL 未找到任务 {job_id} 的 worker.log（可能尚未被 Colab Worker 接单）", file=sys.stderr)
                return 1
            if raw_mode:
                print(content, end="")
            else:
                filtered, dropped = task_plan.filter_remote_task_log(content)
                tail_lines = filtered.splitlines()[-lines_n:]
                if tail_lines:
                    print("\n".join(tail_lines))
                if dropped > 0:
                    print(f"（已过滤 {dropped} 行第三方库启动噪音，加 --raw 查看全量）")
            return 0
        seen_len = 0
        while True:
            content = cloud_drive.read_drive_job_logs(drive_root, job_id, lines=0) or ""
            if len(content) > seen_len:
                chunk = content[seen_len:]
                seen_len = len(content)
                if raw_mode:
                    print(chunk, end="", flush=True)
                else:
                    filtered, _ = task_plan.filter_remote_task_log(chunk)
                    if filtered:
                        print(filtered, end="", flush=True)
            cur = next((j for j in cloud_drive.list_drive_jobs(drive_root) if j["job_id"] == job_id), None)
            if cur and cur["status"].get("state") in ("succeeded", "failed"):
                return 0 if cur["status"].get("state") == "succeeded" else 1
            time.sleep(3)

    transport.require_local_cloudflared(ctx["profile"])
    host = ctx["host"]
    log_dir = ctx["rpaths"]["remote_log_dir"]
    remote_root = ctx["rpaths"]["remote_root"]
    log_path = task_plan.remote_task_log_path(session_name, log_dir)
    legacy_path = f"{remote_root.rstrip('/')}/.ava_task_{session_name}.log"

    if args.follow:
        cmd = (
            f"if [ -f {shlex.quote(log_path)} ]; then tail -n {lines_n} -f {shlex.quote(log_path)}; "
            f"elif [ -f {shlex.quote(legacy_path)} ]; then tail -n {lines_n} -f {shlex.quote(legacy_path)}; "
            f"else echo 'No such file or directory: {log_path}' >&2; exit 1; fi"
        )
        return subprocess.call([*transport.ssh_base(), host, cmd])

    fetch_n = lines_n if raw_mode else max(lines_n * 5, 200)
    cmd = (
        f"if [ -f {shlex.quote(log_path)} ]; then tail -n {fetch_n} {shlex.quote(log_path)}; "
        f"elif [ -f {shlex.quote(legacy_path)} ]; then tail -n {fetch_n} {shlex.quote(legacy_path)}; "
        f"else tail -n {fetch_n} {shlex.quote(log_path)}; fi"
    )
    res = transport.ssh(cmd, host=host, check=False)
    if res.returncode == 0:
        if raw_mode:
            print(res.stdout, end="")
        else:
            filtered, dropped = task_plan.filter_remote_task_log(res.stdout)
            tail_lines = filtered.splitlines()[-lines_n:]
            if tail_lines:
                print("\n".join(tail_lines))
            elif not res.stdout.strip():
                print(f"[*] 远端日志 {log_path} 尚无内容。")
            if dropped > 0:
                print(f"（已过滤 {dropped} 行第三方库启动噪音，加 --raw 查看全量）")
        return 0
    print(f"FAIL 无法读取远端日志 {log_path}: {res.stderr.strip()}", file=sys.stderr)
    return res.returncode

def cmd_wait(args: argparse.Namespace) -> int:
    """免卡阻塞等待远端任务结束，返回结构化状态、进度与失败根因尾部（取代 bash sleep && ssh 轮询）。"""
    ctx = transport.cloud_context_impl(args)
    session_name = (
        getattr(args, "session_opt", None)
        or getattr(args, "session", None)
        or "ava-tts"
    ).strip()
    if session_name.endswith(".log"):
        session_name = session_name[:-4]
    interval = max(1.0, float(getattr(args, "interval", 15) or 15))
    timeout_s = max(0.0, float(getattr(args, "timeout", 1800) if getattr(args, "timeout", None) is not None else 1800))
    raw_mode = bool(getattr(args, "raw", False))

    if ctx["provider"] == "colab-drive":
        drive_root = transport.require_drive_root_impl(ctx)
        jobs = cloud_drive.list_drive_jobs(drive_root)
        job_id = session_name
        if not any(j["job_id"] == job_id for j in jobs):
            task_hint = session_name.removeprefix("ava-")
            expected_shard = getattr(args, "_expected_shard", None)
            expected_ep = getattr(args, "_expected_ep_rel_path", None)
            if expected_shard:
                # Round-2 P0-1：显式等待指定分片时严禁回落到其他分片/其他期的历史任务，找不到必须诚实报错
                match = cloud_drive.latest_job_for(
                    drive_root,
                    task=task_hint,
                    ep_rel_path=expected_ep,
                    shard_spec=expected_shard,
                )
                if not match:
                    print(
                        f"FAIL Drive 队列中未找到分片 {expected_shard} 对应任务"
                        + (f"（{expected_ep}）" if expected_ep else ""),
                        file=sys.stderr,
                    )
                    return 1
            else:
                match = cloud_drive.latest_job_for(drive_root, task=task_hint) or (jobs[0] if jobs else None)
                if not match:
                    print("FAIL Drive 队列中没有任何任务可等待", file=sys.stderr)
                    return 1
            job_id = match["job_id"]
        start = time.monotonic()
        last_line = ""
        while True:
            cur = next((j for j in cloud_drive.list_drive_jobs(drive_root) if j["job_id"] == job_id), None)
            st_dict = (cur or {}).get("status") or {}
            st_name = str(st_dict.get("state") or "queued")
            raw_log = cloud_drive.read_drive_job_logs(drive_root, job_id, lines=120) or ""
            filtered, dropped = task_plan.filter_remote_task_log(raw_log)
            non_empty = [ln.strip() for ln in filtered.splitlines() if ln.strip()]
            latest = non_empty[-1] if non_empty else ""
            if st_name == "succeeded":
                print(f"[OK] state=succeeded | job={job_id} | 用时 {int(time.monotonic() - start)}s")
                if latest:
                    print(f"     摘要: {latest}")
                return 0
            if st_name == "failed":
                print(f"FAIL state=failed | job={job_id} | 用时 {int(time.monotonic() - start)}s", file=sys.stderr)
                tail = (raw_log.splitlines()[-20:] if raw_mode else non_empty[-15:])
                for ln in tail:
                    print(f"     {ln}", file=sys.stderr)
                return 1
            line = f"[{int(time.monotonic() - start)}s] {job_id} state={st_name}" + (f" | 最新: {latest[:100]}" if latest else "")
            if line != last_line:
                print(line, flush=True)
                last_line = line
            elapsed = time.monotonic() - start
            if timeout_s <= 0 or elapsed >= timeout_s:
                print(f"[*] state=running | job={job_id} | 已等待 {int(elapsed)}s（可继续执行 cloud wait {job_id} --provider colab-drive）")
                return 0 if timeout_s == 0 else 124
            time.sleep(min(interval, max(0.5, timeout_s - elapsed)))

    transport.require_local_cloudflared(ctx["profile"])
    host = ctx["host"]
    log_dir = ctx["rpaths"]["remote_log_dir"]
    remote_root = ctx["rpaths"]["remote_root"]
    probe_cmd = task_plan.build_remote_task_probe_cmd(session_name, log_dir, remote_root, lines=200)

    start = time.monotonic()
    last_printed = ""
    consecutive_ssh_errors = 0
    while True:
        res = transport.ssh(probe_cmd, host=host, check=False, timeout=30)
        if res.returncode != 0:
            consecutive_ssh_errors += 1
            err = (res.stderr or "").strip() or f"SSH 退出码 {res.returncode}"
            elapsed = time.monotonic() - start
            if timeout_s <= 0 or consecutive_ssh_errors >= 3 or elapsed >= timeout_s:
                print(f"FAIL 等待远端任务时 SSH 探测失败 ({host}): {err}", file=sys.stderr)
                return 1
            print(f"[{int(elapsed)}s] SSH 探测短暂异常（第 {consecutive_ssh_errors}/3 次重试）: {err[:100]}", flush=True)
            time.sleep(min(interval, 5.0, max(0.5, timeout_s - elapsed)))
            continue
        consecutive_ssh_errors = 0
        snap = task_plan.parse_remote_task_snapshot(res.stdout, session_name=session_name, raw_log=raw_mode)
        elapsed = time.monotonic() - start
        state = snap["state"]
        if state == "succeeded":
            print(
                f"[OK] state=succeeded | session={session_name} | "
                f"已完成段数={snap['completed_segments']} | 用时 {int(elapsed)}s"
            )
            tail_src = snap["log"] if raw_mode else snap["filtered_log"]
            tail_lines = [ln for ln in tail_src.splitlines() if ln.strip()][-8:]
            for ln in tail_lines:
                print(f"     {ln}")
            if not raw_mode and snap["noise_dropped"] > 0:
                print(f"     （已过滤 {snap['noise_dropped']} 行第三方库启动噪音）")
            return 0
        if state == "failed":
            ec = snap["exit_code"]
            ec_str = f"exit={ec}" if ec is not None else "exit=unknown"
            print(
                f"FAIL state=failed | session={session_name} ({ec_str}) | "
                f"已完成段数={snap['completed_segments']} | 用时 {int(elapsed)}s",
                file=sys.stderr,
            )
            err_lines = (
                snap["log"].splitlines()[-20:]
                if raw_mode
                else (snap["error_tail"] or snap["filtered_log"].splitlines()[-15:])
            )
            for ln in err_lines:
                print(f"     {ln}", file=sys.stderr)
            return 1
        if state == "unknown":
            print(
                f"FAIL state=unknown | session={session_name} 未在运行且未找到退出码或完成标记（日志可能尚未生成或任务被外部中断）",
                file=sys.stderr,
            )
            if snap["filtered_log"].strip():
                for ln in snap["filtered_log"].splitlines()[-10:]:
                    print(f"     {ln}", file=sys.stderr)
            return 1

        prog_line = task_plan.format_wait_progress_line(snap, elapsed_s=elapsed)
        if prog_line != last_printed:
            print(prog_line, flush=True)
            last_printed = prog_line

        if timeout_s <= 0 or elapsed >= timeout_s:
            slot_flag = config.cli_scope_flags(ctx["cfg_global"], ctx["cfg_local"], ctx["provider"], ctx["slot"])
            print(
                f"[*] state=running | session={session_name} | "
                f"已完成段数={snap['completed_segments']} | 已等待 {int(elapsed)}s"
                + (f"（可续跑 cloud wait {session_name}{slot_flag}）" if timeout_s > 0 else "")
            )
            return 0 if timeout_s == 0 else 124
        time.sleep(min(interval, max(0.5, timeout_s - elapsed)))

def cmd_push(args: argparse.Namespace) -> int:
    """上行同步命令：SSH 后端走 rsync；colab-drive 暂存到 Drive `staging/`；`--slots` 顺序推送到多个槽位。"""
    raw_slots = getattr(args, "slots", None)
    if raw_slots:
        if getattr(args, "slot", None):
            raise SystemExit("FAIL --slot 与 --slots 互斥，请择一使用")
        try:
            slots = task_plan.parse_slots_arg(raw_slots)
        except ValueError as exc:
            raise SystemExit(f"FAIL {exc}") from exc
        failed_slots: list[str] = []
        for s in slots:
            print(f"\n[*] [多槽位 push] 槽位 {s} ({slots.index(s) + 1}/{len(slots)})")
            sub = argparse.Namespace(**{**vars(args), "slot": s, "slots": None})
            try:
                rc = cmd_push(sub)
            except SystemExit as ex:
                print(f"FAIL 槽位 {s} push 失败：{ex.code}", file=sys.stderr)
                rc = 1
            if rc != 0:
                failed_slots.append(s)
        if failed_slots:
            print(f"FAIL 多槽位 push 存在失败槽位：{', '.join(failed_slots)}", file=sys.stderr)
            return 1
        print(f"[OK] 多槽位 push 全部完成（{', '.join(slots)}）。")
        return 0

    try:
        ep_dir, rel_path = config.resolve_episode_rel_path(args.target)
    except ValueError as exc:
        raise SystemExit(f"FAIL {exc}") from exc
    if not ep_dir.is_dir():
        raise SystemExit(f"FAIL 本期目录不存在: {ep_dir}")

    ctx = transport.cloud_context_impl(args)
    cfg_global = ctx["cfg_global"]
    provider = ctx["provider"]
    sync_items = list(cfg_global.get(
        "sync", {}
    ).get("up", ["02-script.md", "01-topic.md", "config/", "03-audio/corrections.json", "04-patch/"]))
    for extra_item in ["03-audio/corrections.json", "04-patch/", *task_plan.voice_reference_sync_items()]:
        if extra_item not in sync_items:
            sync_items.append(extra_item)
    with_audio = bool(getattr(args, "with_audio", False))
    if with_audio:
        if not (ep_dir / "03-audio" / "manifest.json").exists():
            raise SystemExit(f"FAIL --with-audio：本地没有 {ep_dir.name}/03-audio/manifest.json，没有可上行的配音")
        if provider != "colab-drive":
            sync_items = [*sync_items, config.AUDIO_SYNC_ITEM]

    if provider == "colab-drive":
        drive_root = transport.require_drive_root_impl(ctx)
        staged = cloud_drive.stage_episode_inputs(
            drive_root, ep_dir, rel_path, sync_items, paths.ROOT, with_audio=with_audio
        )
        print(f"[OK] push 完成（Drive 暂存 {len(staged)} 项）→ {drive_root / 'staging' / rel_path}")
        return 0

    transport.require_local_cloudflared(ctx["profile"])
    host = ctx["host"]
    remote_root = ctx["rpaths"]["remote_root"]
    remote_ep_dir = f"{remote_root}/{rel_path}"
    print(f"[*] 正在推送当期必要资产至远端（后端: {provider}）...")
    print(f"    本地源: {ep_dir}")
    print(f"    远端宿: {host}:{remote_ep_dir}")

    sync_pairs = task_plan.build_sync_up_files(ep_dir, sync_items, remote_ep_dir, remote_root)
    dirs = [remote_ep_dir] + sorted({dst.rsplit("/", 1)[0] for src, dst in sync_pairs
                                     if not src.endswith("/")} - {remote_ep_dir})
    skeleton_cmd = task_plan.build_remote_skeleton_command(
        remote_root, ctx["rpaths"]["remote_log_dir"], ctx["rpaths"]["remote_models"]
    )
    transport.ssh(skeleton_cmd + " && mkdir -p " + " ".join(shlex.quote(d) for d in dirs), host=host)

    transport.preflight_remote_capacity(host, remote_root, remote_ep_dir, sync_pairs)

    for src, dst in sync_pairs:
        excl = ["attic/"] if src.rstrip("/").endswith("/" + config.AUDIO_SYNC_ITEM.rstrip("/")) else None
        res = transport.run_rsync(src, f"{host}:{dst}", extra_excludes=excl)
        if res.returncode != 0:
            raise SystemExit(f"FAIL 推送失败 {src} -> {dst}: {res.stderr.strip()}")
        print(f"  ✓ 已同步: {src} -> {dst}")

    print("[OK] push 完成。资产已在云端就位。")
    return 0

def cmd_lib_push(args: argparse.Namespace) -> int:
    """番池素材打标输入上行：镜头表 + 打标帧。缺一样整批拒，不发送。"""
    keys = task_plan.lib_target(args)
    paths.require_data()
    dirs = task_plan.lib_dirs()
    shots_rel, frames_rel, _ = dirs
    if not any((paths.ROOT / shots_rel).glob(f"{args.pool}_*.json")):
        raise SystemExit(f"FAIL 本地 {shots_rel}/ 下没有池「{args.pool}」的任何镜头表：池名写错了？")
    miss = task_plan.lib_missing_inputs(args.pool, keys, dirs, paths.ROOT)
    if miss:
        raise SystemExit("FAIL 打标输入不全，整批没传：\n     " + "\n     ".join(miss))

    ctx = transport.cloud_context_impl(args)
    provider = ctx["provider"]
    slot = ctx["slot"]
    slot_flag = config.cli_scope_flags(ctx["cfg_global"], ctx["cfg_local"], provider, slot)
    if provider == "colab-drive":
        drive_root = transport.require_drive_root_impl(ctx)
        staged = cloud_drive.stage_lib_inputs(drive_root, args.pool, keys, shots_rel, frames_rel, paths.ROOT)
        print(f"[OK] lib-push 完成（Drive 暂存 {len(staged)} 项）：{args.pool} {' '.join(keys)}。下一步 cloud lib-captions {args.pool} {' '.join(keys)} --provider colab-drive{f' --slot {slot}' if slot != config.DEFAULT_SLOT else ''}")
        return 0

    transport.require_local_cloudflared(ctx["profile"])
    host = ctx["host"]
    remote_root = ctx["rpaths"]["remote_root"]
    if not transport.is_ssh_reachable(host):
        raise SystemExit(f"FAIL 实例不可达/已关机 ({host})，先 cloud up{slot_flag}")
    remote_shots = f"{remote_root}/{shots_rel}"
    skeleton_cmd = task_plan.build_remote_skeleton_command(
        remote_root, ctx["rpaths"]["remote_log_dir"], ctx["rpaths"]["remote_models"]
    )
    transport.ssh(
        f"{skeleton_cmd} && mkdir -p {shlex.quote(remote_shots)} {shlex.quote(f'{remote_root}/{frames_rel}')}",
        host=host,
    )
    pairs = task_plan.build_lib_up_pairs(args.pool, keys, remote_root, dirs, paths.ROOT)
    transport.preflight_remote_capacity(host, remote_root, remote_shots, pairs)
    for src, dst in pairs:
        res = transport.run_rsync(src, f"{host}:{dst}")
        if res.returncode != 0:
            raise SystemExit(f"FAIL 上传失败 {src} -> {dst}: {res.stderr.strip()}")
        print(f"  ✓ 已同步: {src} -> {dst}")
    print(f"[OK] lib-push 完成（{host}）：{args.pool} {' '.join(keys)}。下一步 cloud lib-captions {args.pool} {' '.join(keys)}{slot_flag}（计费）")
    return 0

def cmd_lib_captions(args: argparse.Namespace) -> int:
    """番池素材云端打标：先核远端/Drive 代码（D107），再提交任务。"""
    keys = task_plan.lib_target(args)
    ctx = transport.cloud_context_impl(args)
    cfg_global = ctx["cfg_global"]
    provider = ctx["provider"]
    slot = ctx["slot"]
    slot_flag = config.cli_scope_flags(cfg_global, ctx["cfg_local"], provider, slot)
    drive_slot_flag = f" --slot {slot}" if slot != config.DEFAULT_SLOT else ""
    rpaths = ctx["rpaths"]

    if provider == "colab-drive":
        drive_root = transport.require_drive_root_impl(ctx)
        mf = cloud_drive.read_drive_code_manifest(drive_root)
        if isinstance(mf, str):
            raise SystemExit(f"FAIL 没开跑：{mf}")
        code_ok, code_lines = ssh_plan.code_drift_lines(ssh_plan.compare_code_manifest(ssh_plan.code_manifest(paths.ROOT), mf))
        if not code_ok:
            raise SystemExit("FAIL 没开跑：" + "\n     ".join(code_lines))
        active = cloud_drive.active_drive_jobs(drive_root)
        if active:
            raise SystemExit(f"FAIL Drive 队列仍有未完成任务（{', '.join(active)}），请等待完成后再发")
        transport.note_session_task("captions", f"library:{args.pool}", provider=provider, slot=slot)
        extra_tokens: list[str] = list(keys)
        if args.batch is not None:
            extra_tokens.extend(["--batch", str(int(args.batch))])
        if args.limit is not None:
            extra_tokens.extend(["--limit", str(int(args.limit))])
        if args.confirm_cost:
            extra_tokens.append("--confirm-cost")
        job_id = f"lib_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        cloud_drive.submit_drive_job(
            drive_root,
            job_id=job_id,
            task="captions",
            ep_rel_path="",
            extra_args=" ".join(shlex.quote(t) for t in extra_tokens),
            lib_pool=args.pool,
            lib_keys=keys,
        )
        print(f"[OK] 已提交 Drive 队列番池打标任务: {job_id}")
        print(f"     查看日志: python -m pipeline.cloud logs {job_id} -f --provider colab-drive{drive_slot_flag}")
        print(f"     跑完后:   python -m pipeline.cloud lib-pull {args.pool} {' '.join(keys)} --provider colab-drive{drive_slot_flag}")
        return 0

    transport.require_local_cloudflared(ctx["profile"])
    host = ctx["host"]
    remote_root = rpaths["remote_root"]
    log_dir = rpaths["remote_log_dir"]
    auto_sync = not bool(getattr(args, "no_auto_sync", False))
    transport.ensure_remote_code_synced(host, cfg_global, provider, remote_root, auto_sync=auto_sync)
    if ssh_plan.LIB_CAPTIONS_SESSION in transport.remote_active_tasks(host=host):
        raise SystemExit(f"FAIL 上一批番池打标（{ssh_plan.LIB_CAPTIONS_SESSION}）还在跑；跑完再开下一批，"
                         f"进度看 cloud wait {ssh_plan.LIB_CAPTIONS_SESSION}{slot_flag}")

    transport.note_session_task("captions", f"library:{args.pool}", provider=provider, slot=slot)
    skeleton_cmd = task_plan.build_remote_skeleton_command(remote_root, log_dir, rpaths["remote_models"])
    transport.ssh(f"{skeleton_cmd} && touch {shlex.quote(rpaths['heartbeat_path'])}", host=host)
    remote_cmd = task_plan.build_lib_captions_command(
        args.pool,
        keys,
        remote_root,
        rpaths["remote_python"],
        batch=args.batch,
        limit=args.limit,
        confirm_cost=args.confirm_cost,
        provider=provider,
        models_root=rpaths["remote_models"] if provider != "autodl" else None,
        heartbeat_path=rpaths["heartbeat_path"],
    )
    print(f"[*] 启动远端番池打标 (Host: {host}, tmux: {ssh_plan.LIB_CAPTIONS_SESSION})")
    print(f"    远端执行: {remote_cmd}")
    transport.ssh(task_plan.build_tmux_launch_command(ssh_plan.LIB_CAPTIONS_SESSION, remote_cmd, remote_root, log_dir=log_dir), host=host)
    snap = transport.verify_launched_task_alive(host, ssh_plan.LIB_CAPTIONS_SESSION, log_dir, remote_root)
    if snap is None:
        print(
            f"WARN 已发送远端番池打标启动命令，但启动后存活探针 SSH 未返回，无法确认任务是否存活。\n"
            f"     请立即复核: python -m pipeline.cloud logs {ssh_plan.LIB_CAPTIONS_SESSION}{slot_flag}",
            file=sys.stderr,
        )
        return 1
    if snap["state"] == "failed":
        print(f"FAIL 远端番池打标启动后立即退出（exit={snap['exit_code']}）：", file=sys.stderr)
        for ln in (snap["error_tail"] or snap["filtered_log"].splitlines()[-15:]):
            print(f"     {ln}", file=sys.stderr)
        return 1
    if snap["state"] == "unknown":
        print(
            f"FAIL 远端番池打标启动后未在 tmux 存活且无退出码（state=unknown），疑似秒挂：",
            file=sys.stderr,
        )
        for ln in (snap["error_tail"] or snap["filtered_log"].splitlines()[-15:]):
            print(f"     {ln}", file=sys.stderr)
        print(f"     排查命令: python -m pipeline.cloud logs {ssh_plan.LIB_CAPTIONS_SESSION}{slot_flag}", file=sys.stderr)
        return 1
    if snap["state"] == "succeeded":
        print("[OK] 远端番池打标已完成。")
    else:
        print("[OK] 已在远端后台运行。")
        print(f"     等待完成: python -m pipeline.cloud wait {ssh_plan.LIB_CAPTIONS_SESSION}{slot_flag}")
        print(f"     查看日志: python -m pipeline.cloud logs {ssh_plan.LIB_CAPTIONS_SESSION}{slot_flag}")
    print(f"     跑完后:   python -m pipeline.cloud lib-pull {args.pool} {' '.join(keys)}{slot_flag}，再本地 vindex embed {args.pool}")
    return 0

def cmd_lib_pull(args: argparse.Namespace) -> int:
    """番池打标产物下行：只拉命令里写的集键；远端没有的列出来，退出码非 0。"""
    keys = task_plan.lib_target(args)
    paths.require_data()
    _, _, vindex_rel = task_plan.lib_dirs()
    ctx = transport.cloud_context_impl(args)
    provider = ctx["provider"]
    slot = ctx["slot"]
    slot_flag = config.cli_scope_flags(ctx["cfg_global"], ctx["cfg_local"], provider, slot)
    local_dir = paths.ROOT / vindex_rel
    local_dir.mkdir(parents=True, exist_ok=True)

    if provider == "colab-drive":
        drive_root = transport.require_drive_root_impl(ctx)
        if cloud_drive.active_drive_jobs(drive_root):
            raise SystemExit("FAIL Drive 队列仍有未完成任务，跑完再 lib-pull")
        job_id, ok_list, missing = cloud_drive.pull_drive_lib_outputs(
            drive_root, args.pool, keys, vindex_rel, local_dir
        )
        for name in ok_list:
            print(f"  ✓ 已从 Drive ({job_id}) 拉取: {vindex_rel}/{name}")
        if missing:
            print("FAIL Drive 未见产物：" + "；".join(missing), file=sys.stderr)
            return 1
        print(f"[OK] lib-pull 完成。下一步本地 vindex embed {args.pool}，再 vindex status --anime {args.pool} 对账")
        return 0

    transport.require_local_cloudflared(ctx["profile"])
    host = ctx["host"]
    remote_root = ctx["rpaths"]["remote_root"]
    if not transport.is_ssh_reachable(host):
        raise SystemExit(f"FAIL 实例不可达/已关机 ({host})，先 cloud up{slot_flag}")
    if ssh_plan.LIB_CAPTIONS_SESSION in transport.remote_active_tasks(host=host):
        raise SystemExit(f"FAIL 番池打标（{ssh_plan.LIB_CAPTIONS_SESSION}）还在跑，跑完再拉：中途拉到的可能是半份产物")
    missing: list[str] = []
    for k in keys:
        name = f"{args.pool}_{k}.captions.json"
        dst = local_dir / name
        existed = dst.exists()
        res = transport.run_rsync(f"{host}:{remote_root}/{vindex_rel}/{name}", str(dst))
        if res.returncode == 0:
            print(f"  ✓ 已拉取{'（覆盖本地旧文件）' if existed else ''}: {vindex_rel}/{name}")
        else:
            tail = (res.stderr.strip().splitlines() or [""])[-1][:120]
            missing.append(f"{k}（rsync 退出码 {res.returncode}：{tail}）")
    if missing:
        print("FAIL 远端没拉到：" + "；".join(missing) + "。打标没跑完或失败，看 cloud logs / attach", file=sys.stderr)
        return 1
    print(f"[OK] lib-pull 完成。下一步本地 vindex embed {args.pool}，再 vindex status --anime {args.pool} 对账")
    return 0

def _verify_pulled_outputs(
    ep_dir: Path,
    *,
    provider: str = "autodl",
    slot: str = config.DEFAULT_SLOT,
    rsync_failed: bool = False,
    expected_shard: str | None = None,
    shard_only: bool = False,
) -> int:
    """统一校验从云端拉回的本期产物（SSH 与 Drive 后端共用；兼容单卡全量与多槽位分片清单）。

    当 `shard_only=True`（多槽位分片拉回，只同步 `03-audio/`）时，仅校验本分片清单与传输状态，
    不因槽位历史会话里曾跑过 `probe`/`captions` 而误报拒合（P1-6）。
    """
    session_tasks: list[str] = []
    session_shard: str | None = None
    sfile = transport.session_file_for(provider, slot, migrate=False)
    if sfile.exists():
        try:
            sdata = json.loads(sfile.read_text(encoding="utf-8"))
            session_tasks = sdata.get("tasks", [])
            raw_sh = sdata.get("tts_shard")
            if isinstance(raw_sh, str) and raw_sh.strip():
                k, n = task_plan.parse_shard_spec(raw_sh)
                session_shard = f"{k}/{n}"
        except Exception as e:
            print(f"WARN 会话文件损坏，无法确定本次应产出何种产物: {e}", file=sys.stderr)

    eff_shard = expected_shard or session_shard
    probe_log = ep_dir / "03-audio" / "probe.log"
    mf = ep_dir / "03-audio" / "manifest.json"
    shard_mf: Path | None = None
    if eff_shard:
        sk, sn = task_plan.parse_shard_spec(eff_shard)
        shard_mf = ep_dir / "03-audio" / f"manifest.shard-{sk}-of-{sn}.json"
    cap_dir = ep_dir / "04-patch" / "vindex"
    cap_files = list(cap_dir.glob("*.captions.json")) if cap_dir.is_dir() else []
    verified_any = False
    has_failure = bool(rsync_failed)

    if shard_only and shard_mf is not None:
        if shard_mf.exists():
            try:
                json.loads(shard_mf.read_text(encoding="utf-8"))
                print(f"[OK] 03-audio/{shard_mf.name} 结构校验通过。")
                verified_any = True
            except Exception as e:
                print(f"FAIL 拉回的分片清单 {shard_mf.name} 损坏: {e}", file=sys.stderr)
                has_failure = True
        else:
            print(f"FAIL 本次分片 tts 任务未拉回 03-audio/{shard_mf.name}", file=sys.stderr)
            has_failure = True
    elif session_tasks or expected_shard:
        if "probe" in session_tasks:
            if probe_log.exists():
                print(f"[OK] 03-audio/probe.log 已拉回: {probe_log.read_text(encoding='utf-8').strip()[:80]}")
                verified_any = True
            else:
                print("FAIL 本次 probe 任务未拉回 03-audio/probe.log", file=sys.stderr)
                has_failure = True

        if "tts" in session_tasks or expected_shard:
            if shard_mf is not None:
                if shard_mf.exists():
                    try:
                        json.loads(shard_mf.read_text(encoding="utf-8"))
                        print(f"[OK] 03-audio/{shard_mf.name} 结构校验通过。")
                        verified_any = True
                    except Exception as e:
                        print(f"FAIL 拉回的分片清单 {shard_mf.name} 损坏: {e}", file=sys.stderr)
                        has_failure = True
                else:
                    print(f"FAIL 本次分片 tts 任务未拉回 03-audio/{shard_mf.name}", file=sys.stderr)
                    has_failure = True
            elif mf.exists():
                try:
                    json.loads(mf.read_text(encoding="utf-8"))
                    print("[OK] 03-audio/manifest.json 结构校验通过。")
                    verified_any = True
                except Exception as e:
                    print(f"FAIL 拉回的 manifest.json 损坏: {e}", file=sys.stderr)
                    has_failure = True
            else:
                print("FAIL 本次 tts 任务未拉回 03-audio/manifest.json", file=sys.stderr)
                has_failure = True

        if "captions" in session_tasks:
            if cap_files:
                total_pending = 0
                for cf in cap_files:
                    try:
                        cdata = json.loads(cf.read_text(encoding="utf-8"))
                        rows = cdata.get("captions", [])
                        total_pending += sum(1 for r in rows if r.get("status") not in ("ok", "failed"))
                    except Exception:
                        total_pending += 1
                if total_pending > 0:
                    print(f"FAIL 拉回的 captions 尚有 {total_pending} 个镜头未完成（pending）", file=sys.stderr)
                    has_failure = True
                else:
                    print("[OK] 04-patch/vindex/ captions 校验通过（无 pending 行）。")
                    verified_any = True
            else:
                print("FAIL 本次 captions 任务未拉回 04-patch/vindex/*.captions.json", file=sys.stderr)
                has_failure = True
    else:
        # 无活跃会话任务记录（如 down 后补拉或会话文件损坏）：按实际已存在的产物做结构核验，不强求 probe.log
        if probe_log.exists():
            print(f"[OK] 03-audio/probe.log 存在: {probe_log.read_text(encoding='utf-8').strip()[:80]}")
            verified_any = True
        if mf.exists():
            try:
                json.loads(mf.read_text(encoding="utf-8"))
                print("[OK] 03-audio/manifest.json 结构校验通过。")
                verified_any = True
            except Exception as e:
                print(f"FAIL 拉回的 manifest.json 损坏: {e}", file=sys.stderr)
                has_failure = True
        if cap_files:
            total_pending = 0
            for cf in cap_files:
                try:
                    cdata = json.loads(cf.read_text(encoding="utf-8"))
                    rows = cdata.get("captions", [])
                    total_pending += sum(1 for r in rows if r.get("status") not in ("ok", "failed"))
                except Exception:
                    total_pending += 1
            if total_pending > 0:
                print(f"FAIL 拉回的 captions 尚有 {total_pending} 个镜头未完成（pending）", file=sys.stderr)
                has_failure = True
            else:
                print("[OK] 04-patch/vindex/ captions 校验通过（无 pending 行）。")
                verified_any = True

    if not verified_any and not rsync_failed:
        print(f"WARN 未验证到任何本次任务产物（本次任务: {session_tasks or '未知'}）", file=sys.stderr)

    if has_failure:
        if rsync_failed:
            print("FAIL pull 存在 rsync 传输失败，拒绝标为完成。", file=sys.stderr)
        return 1
    if verified_any:
        print("[OK] pull 完成。")
        return 0
    return 0

def cmd_run(args: argparse.Namespace) -> int:
    """远端任务触发命令：白名单限制，支持 AutoDL/Colab SSH (tmux) 与 Colab Drive 队列。"""
    task = task_plan.validate_task_whitelist(args.task)
    try:
        ep_dir, rel_path = config.resolve_episode_rel_path(args.target)
    except ValueError as exc:
        raise SystemExit(f"FAIL {exc}") from exc
    if not ep_dir.is_dir():
        raise SystemExit(f"FAIL 本期目录不存在: {ep_dir}")

    raw_extra = list(getattr(args, "extra", None) or [])
    try:
        extra_provider, extra_slot, rest_after_cloud = task_plan.extract_cloud_flags_from_extra(raw_extra)
        extra_slots, rest_after_slots = task_plan.extract_slots_from_extra(rest_after_cloud)
        extra_wait, extra_no_auto_sync, extra_w_int, extra_w_to, clean_extra = task_plan.extract_run_control_flags(
            rest_after_slots
        )
        clean_extra = task_plan.strip_leading_remainder_sep(clean_extra)
    except ValueError as exc:
        raise SystemExit(f"FAIL {exc}") from exc

    do_wait = bool(getattr(args, "wait", False)) or extra_wait
    auto_sync = not (bool(getattr(args, "no_auto_sync", False)) or extra_no_auto_sync)
    wait_interval = extra_w_int if extra_w_int is not None else getattr(args, "wait_interval", None)
    wait_timeout = extra_w_to if extra_w_to is not None else getattr(args, "wait_timeout", None)

    cli_prov = extra_provider if extra_provider is not None else getattr(args, "provider", None)
    cli_slot = extra_slot if extra_slot is not None else getattr(args, "slot", None)
    top_slots = getattr(args, "slots", None)
    if extra_slots is not None and top_slots is not None:
        raise SystemExit("FAIL --slots 不能重复指定")
    cli_slots = extra_slots if extra_slots is not None else top_slots

    if cli_slots is not None:
        if cli_slot is not None:
            raise SystemExit("FAIL --slot 与 --slots 互斥，请择一使用")
        try:
            plans = task_plan.build_sharded_run_plans(
                task,
                rel_path,
                cli_slots,
                extra_args=" ".join(clean_extra),
            )
        except ValueError as exc:
            raise SystemExit(f"FAIL {exc}") from exc
        slots_list = [p["slot"] for p in plans]
        launched: list[dict[str, Any]] = []
        failed_slots: list[str] = []
        for p in plans:
            print(f"\n[*] [多槽位分片 TTS] 槽位 {p['slot']} → 分片 {p['shard']}")
            sub = argparse.Namespace(
                provider=cli_prov,
                slot=p["slot"],
                slots=None,
                target=args.target,
                task="tts",
                extra=[*clean_extra, "--shard", p["shard"]],
                wait=False,
                no_auto_sync=not auto_sync,
                wait_interval=wait_interval,
                wait_timeout=wait_timeout,
            )
            try:
                rc = cmd_run(sub)
            except SystemExit as ex:
                print(f"FAIL 槽位 {p['slot']}（分片 {p['shard']}）启动失败：{ex.code}", file=sys.stderr)
                rc = 1
            if rc == 0:
                launched.append(p)
            else:
                failed_slots.append(f"{p['slot']}({p['shard']})")

        if do_wait and launched:
            for p in launched:
                print(f"\n[*] [多槽位等待] 槽位 {p['slot']}（分片 {p['shard']}）...")
                try:
                    wrc = cmd_wait(argparse.Namespace(
                        provider=cli_prov,
                        slot=p["slot"],
                        session=p["session"],
                        session_opt=None,
                        interval=wait_interval if wait_interval is not None else 15.0,
                        timeout=wait_timeout if wait_timeout is not None else 1800.0,
                        raw=False,
                        _expected_shard=p["shard"],
                        _expected_ep_rel_path=rel_path,
                    ))
                except SystemExit as ex:
                    print(f"FAIL 槽位 {p['slot']}（分片 {p['shard']}）等待异常退出：{ex.code}", file=sys.stderr)
                    wrc = 1
                if wrc != 0:
                    failed_slots.append(f"{p['slot']}({p['shard']}:wait)")

        slots_csv = ",".join(slots_list)
        prov_hint = f" --provider {cli_prov}" if cli_prov else ""
        if failed_slots:
            print(f"\nFAIL 多槽位分片 TTS 存在失败项：{', '.join(failed_slots)}", file=sys.stderr)
            return 1
        print(f"\n[OK] 已向 {len(launched)} 个槽位分发分片 TTS（{slots_csv}）。")
        print("     全部完成后拉回并自动合并 manifest.json：")
        print(f"       python -m pipeline.cloud pull {args.target} --slots {slots_csv}{prov_hint}")
        return 0

    ctx = transport.cloud_context_impl(args, cli_provider=cli_prov, cli_slot=cli_slot)
    cfg_global = ctx["cfg_global"]
    provider = ctx["provider"]
    slot = ctx["slot"]
    slot_flag = config.cli_scope_flags(cfg_global, ctx["cfg_local"], provider, slot)
    drive_slot_flag = f" --slot {slot}" if slot != config.DEFAULT_SLOT else ""
    rpaths = ctx["rpaths"]

    if provider == "colab-drive":
        drive_root = transport.require_drive_root_impl(ctx)
        mf = cloud_drive.read_drive_code_manifest(drive_root)
        if isinstance(mf, str):
            raise SystemExit(f"FAIL 没开跑：{mf}")
        code_ok, code_lines = ssh_plan.code_drift_lines(ssh_plan.compare_code_manifest(ssh_plan.code_manifest(paths.ROOT), mf))
        if not code_ok:
            raise SystemExit("FAIL 没开跑：" + "\n     ".join(code_lines))
        if task == "tts" and "--apply-patch" in clean_extra:
            staged_mf = drive_root / "staging" / rel_path / "03-audio" / "manifest.json"
            if not staged_mf.is_file():
                raise SystemExit(
                    "FAIL 没开跑：Drive 暂存区没有 03-audio/manifest.json，--apply-patch 会整期重配。\n"
                    f"     先 `python -m pipeline.cloud push {args.target} --with-audio --provider colab-drive{drive_slot_flag}`"
                )
        extra_str = " ".join(clean_extra)
        try:
            task_plan.build_remote_run_command(
                task, rel_path, rpaths["remote_root"], python=rpaths["remote_python"],
                extra_args=extra_str, provider="colab-drive",
                models_root=rpaths["remote_models"], heartbeat_path=rpaths["heartbeat_path"],
            )
        except ValueError as exc:
            raise SystemExit(f"FAIL 远端命令参数非法: {exc}") from exc
        tts_shard_spec = task_plan.extract_shard_from_extra(clean_extra) if task == "tts" else None
        transport.note_session_task(task, ep_dir.name, provider=provider, slot=slot, tts_shard=tts_shard_spec)
        base_job_id = task_plan.build_drive_job_id(task, shard_spec=tts_shard_spec, slot=slot)
        job_id = base_job_id
        suffix_n = 2
        while (drive_root / "jobs" / job_id / "request.json").exists():
            job_id = f"{base_job_id[:74]}_{suffix_n}"
            suffix_n += 1
        cloud_drive.submit_drive_job(
            drive_root,
            job_id=job_id,
            task=task,
            ep_rel_path=rel_path,
            extra_args=extra_str,
        )
        print(f"[OK] Drive 队列任务已提交: {job_id} (task={task}, 槽位={slot})")
        print(f"     等待完成: python -m pipeline.cloud wait {job_id} --provider colab-drive{drive_slot_flag}")
        print(f"     查看日志: python -m pipeline.cloud logs {job_id} -f --provider colab-drive{drive_slot_flag}")
        print(f"     完成后请执行:")
        print(f"       python -m pipeline.cloud pull {args.target} --provider colab-drive{drive_slot_flag}")
        print(f"       python -m pipeline.cloud down --provider colab-drive{drive_slot_flag}")
        if do_wait:
            return cmd_wait(argparse.Namespace(
                provider="colab-drive",
                slot=slot,
                session=job_id,
                session_opt=None,
                interval=wait_interval if wait_interval is not None else 15,
                timeout=wait_timeout if wait_timeout is not None else 1800,
                raw=False,
            ))
        return 0

    transport.require_local_cloudflared(ctx["profile"])
    host = ctx["host"]
    remote_root = rpaths["remote_root"]
    log_dir = rpaths["remote_log_dir"]

    transport.ensure_remote_code_synced(host, cfg_global, provider, remote_root, auto_sync=auto_sync)

    if task == "tts" and "--apply-patch" in clean_extra:
        remote_mf = f"{remote_root}/{rel_path}/03-audio/manifest.json"
        probe = transport.ssh(f"test -f {shlex.quote(remote_mf)} && echo present || echo absent",
                     host=host, check=False)
        if (probe.stdout or "").strip() == "absent":
            raise SystemExit(
                "FAIL 没开跑：远端没有 03-audio/manifest.json（多半是换了实例），--apply-patch 会整期重配。\n"
                f"     先 `python -m pipeline.cloud push {args.target} --with-audio{slot_flag}` 把本地配音带上去")

    session_name = f"ava-{task}"
    extra_str = " ".join(clean_extra)
    try:
        remote_cmd = task_plan.build_remote_run_command(
            task,
            rel_path,
            remote_root,
            python=rpaths["remote_python"],
            extra_args=extra_str,
            provider=provider,
            models_root=rpaths["remote_models"] if provider != "autodl" else None,
            heartbeat_path=rpaths["heartbeat_path"],
        )
    except ValueError as exc:
        raise SystemExit(f"FAIL 远端命令参数非法: {exc}") from exc

    tts_shard_spec = task_plan.extract_shard_from_extra(clean_extra) if task == "tts" else None
    transport.note_session_task(task, ep_dir.name, provider=provider, slot=slot, tts_shard=tts_shard_spec)
    skeleton_cmd = task_plan.build_remote_skeleton_command(remote_root, log_dir, rpaths["remote_models"])
    transport.ssh(f"{skeleton_cmd} && touch {shlex.quote(rpaths['heartbeat_path'])}", host=host)

    tmux_launch = task_plan.build_tmux_launch_command(session_name, remote_cmd, remote_root, log_dir=log_dir)

    print(f"[*] 启动远端任务: {task} (后端: {provider}, 槽位: {slot}, Host: {host}, tmux: {session_name})")
    print(f"    远端执行: {remote_cmd}")
    transport.ssh(tmux_launch, host=host)

    snap = transport.verify_launched_task_alive(host, session_name, log_dir, remote_root)
    if snap is None:
        print(
            f"WARN 已发送启动命令，但启动后存活探针 SSH 未返回，无法确认任务 {session_name} 是否存活。",
            file=sys.stderr,
        )
        print(f"     排查命令: python -m pipeline.cloud logs {session_name}{slot_flag}", file=sys.stderr)
        if do_wait:
            return cmd_wait(argparse.Namespace(
                provider=provider,
                slot=slot,
                session=session_name,
                session_opt=None,
                interval=wait_interval if wait_interval is not None else 15,
                timeout=wait_timeout if wait_timeout is not None else 1800,
                raw=False,
            ))
        return 1
    if snap["state"] == "failed":
        print(f"FAIL 远端任务 {session_name} 启动后立即退出（exit={snap['exit_code']}）：", file=sys.stderr)
        for ln in (snap["error_tail"] or snap["filtered_log"].splitlines()[-15:]):
            print(f"     {ln}", file=sys.stderr)
        return 1
    if snap["state"] == "unknown":
        print(
            f"FAIL 远端任务 {session_name} 启动后未在 tmux 存活且无退出码（state=unknown），疑似秒挂：",
            file=sys.stderr,
        )
        for ln in (snap["error_tail"] or snap["filtered_log"].splitlines()[-15:]):
            print(f"     {ln}", file=sys.stderr)
        print(f"     排查命令: python -m pipeline.cloud logs {session_name}{slot_flag}", file=sys.stderr)
        return 1
    if snap["state"] == "succeeded":
        print(f"[OK] 远端任务 {session_name} 已完成。")
        if snap["latest_progress"]:
            print(f"     {snap['latest_progress']}")
        print(f"     下一步请执行:")
        print(f"       python -m pipeline.cloud pull {args.target}{slot_flag}")
        print(f"       python -m pipeline.cloud down{slot_flag}")
        return 0

    print("[OK] 任务已在远端 tmux 会话运行。")
    print(f"     等待完成: python -m pipeline.cloud wait {session_name}{slot_flag}")
    print(f"     查看日志: python -m pipeline.cloud logs {session_name}{slot_flag}")
    print(f"     完成后请执行:")
    print(f"       python -m pipeline.cloud pull {args.target}{slot_flag}")
    print(f"       python -m pipeline.cloud down{slot_flag}")
    if do_wait:
        return cmd_wait(argparse.Namespace(
            provider=provider,
            slot=slot,
            session=session_name,
            session_opt=None,
            interval=wait_interval if wait_interval is not None else 15,
            timeout=wait_timeout if wait_timeout is not None else 1800,
            raw=False,
        ))
    return 0

def cmd_pull(args: argparse.Namespace) -> int:
    """下行拉取命令：支持 AutoDL/Colab SSH (rsync)、Colab Drive 队列与 `--slots` 多槽位分片拉回+自动合并。"""
    try:
        ep_dir, rel_path = config.resolve_episode_rel_path(args.target)
    except ValueError as exc:
        raise SystemExit(f"FAIL {exc}") from exc
    if not ep_dir.is_dir():
        raise SystemExit(f"FAIL 本期目录不存在: {ep_dir}")

    raw_slots = getattr(args, "slots", None)
    if raw_slots:
        if getattr(args, "slot", None):
            raise SystemExit("FAIL --slot 与 --slots 互斥，请择一使用")
        try:
            assignments = task_plan.plan_sharded_slots(raw_slots)
        except ValueError as exc:
            raise SystemExit(f"FAIL {exc}") from exc
        total = len(assignments)
        failed_slots: list[str] = []
        for s, shard_spec in assignments:
            print(f"\n[*] [多槽位 pull] 槽位 {s}（分片 {shard_spec}）...")
            sub = argparse.Namespace(**{**vars(args), "slot": s, "slots": None, "_expected_shard": shard_spec})
            try:
                rc = cmd_pull(sub)
            except SystemExit as ex:
                print(f"FAIL 槽位 {s}（分片 {shard_spec}）拉回失败：{ex.code}", file=sys.stderr)
                rc = 1
            if rc != 0:
                failed_slots.append(f"{s}({shard_spec})")
        if failed_slots:
            print(
                f"\nFAIL 以下分片槽位拉回失败：{', '.join(failed_slots)}；"
                "已拉回分片保留在本地 03-audio/，暂不合并 manifest.json。",
                file=sys.stderr,
            )
            return 1
        print(f"\n[*] 全部 {total} 份分片已拉回，开始校验并无损合并 manifest.json...")
        from .. import tts as tts_mod
        try:
            tts_mod.merge_shards(ep_dir, expected_total=total)
        except SystemExit as ex:
            print(str(ex.code), file=sys.stderr)
            return 1
        return 0

    ctx = transport.cloud_context_impl(args)
    cfg_global = ctx["cfg_global"]
    provider = ctx["provider"]
    slot = ctx["slot"]
    slot_flag = config.cli_scope_flags(cfg_global, ctx["cfg_local"], provider, slot)
    expected_shard: str | None = getattr(args, "_expected_shard", None)
    eff_shard = expected_shard or transport.session_tts_shard(provider, slot)
    sync_items = list(cfg_global.get("sync", {}).get("down", ["03-audio/", "04-clips.json", "06-check.log", "04-patch/"]))
    if "04-patch/" not in sync_items:
        sync_items.append("04-patch/")
    if expected_shard:
        # 多槽位分片拉回只同步音频目录，避免互相覆盖其他产物
        sync_items = ["03-audio/"]

    shard_allowed_files: list[str] | None = None
    if eff_shard:
        try:
            shard_allowed_files = task_plan.shard_pull_allowed_files(ep_dir, eff_shard)
        except ValueError as exc:
            raise SystemExit(f"FAIL {exc}") from exc
        # Round-2 P1-3：单槽位曾先跑 probe 再跑 tts --shard 时，并入 probe.log 防白名单挡掉 probe 产物导致自相矛盾失败
        if not expected_shard and "probe" in transport.session_tasks(provider, slot) and "probe.log" not in shard_allowed_files:
            shard_allowed_files = [*shard_allowed_files, "probe.log"]

    if provider == "colab-drive":
        drive_root = transport.require_drive_root_impl(ctx)
        active = cloud_drive.active_drive_jobs(drive_root)
        if active:
            print(f"[*] 提示: Drive 队列仍有未完成任务 ({active})")
        if eff_shard and shard_allowed_files is not None:
            job_id, pulled = cloud_drive.pull_drive_outputs(
                drive_root,
                ep_dir,
                rel_path,
                sync_items,
                only_names_by_item={"03-audio": set(shard_allowed_files)},
                exclude_names_by_item={"03-audio": set(task_plan.shard_pull_excludes())},
                shard_spec=eff_shard,
            )
        else:
            job_id, pulled = cloud_drive.pull_drive_outputs(drive_root, ep_dir, rel_path, sync_items)
        if not job_id:
            print(f"[*] Drive 队列尚未找到 {rel_path} 的任务输出。")
        else:
            for item in pulled:
                print(f"  ✓ 已从 Drive ({job_id}) 拉取: {item}")
        return _verify_pulled_outputs(
            ep_dir,
            provider=provider,
            slot=slot,
            expected_shard=eff_shard,
            shard_only=bool(expected_shard),
        )

    transport.require_local_cloudflared(ctx["profile"])
    host = ctx["host"]
    remote_root = ctx["rpaths"]["remote_root"]

    remote_ep_dir = f"{remote_root}/{rel_path}"
    sync_pairs = task_plan.build_sync_down_files(ep_dir, sync_items, remote_ep_dir)

    present_srcs: set[str] | None = None
    if transport.run_rsync is transport.ORIGINAL_RUN_RSYNC:
        if not transport.is_ssh_reachable(host):
            raise SystemExit(f"FAIL 实例不可达/已关机 ({host})，先 `python -m pipeline.cloud up{slot_flag}`")
        active = transport.remote_active_tasks(host=host)
        if active:
            print(f"[*] 提示: 远端仍有活跃后台任务正在运行 ({active})")
        all_srcs = [src for src, _ in sync_pairs]
        probe_res = transport.ssh(task_plan.build_remote_exists_probe_cmd(all_srcs), host=host, check=False, timeout=20)
        if probe_res.returncode == 0:
            present_srcs = task_plan.parse_remote_exists_probe(probe_res.stdout, all_srcs)

    print(f"[*] 从远端拉取执行产物（后端: {provider}, Host: {host}）...")

    skipped_optional = 0
    rsync_failed = False
    for src, dst in sync_pairs:
        if present_srcs is not None and src not in present_srcs:
            skipped_optional += 1
            continue
        if eff_shard and src.rstrip("/").endswith("/03-audio"):
            res = transport.run_rsync(
                f"{host}:{src}",
                dst,
                extra_excludes=task_plan.shard_pull_excludes(),
                only_files=shard_allowed_files,
            )
        else:
            res = transport.run_rsync(f"{host}:{src}", dst)
        if res.returncode == 0:
            print(f"  ✓ 已拉取: {src} -> {dst}")
        else:
            rsync_failed = True
            tail = (res.stderr.strip().splitlines() or [""])[-1][:120]
            print(f"  ! 拉取失败: {src}（rsync 退出码 {res.returncode}：{tail}）")

    if skipped_optional > 0 and present_srcs:
        print(f"  （已跳过 {skipped_optional} 项远端尚未生成的可选产物）")

    return _verify_pulled_outputs(
        ep_dir,
        provider=provider,
        slot=slot,
        rsync_failed=rsync_failed,
        expected_shard=eff_shard,
        shard_only=bool(expected_shard),
    )

def cmd_attach(args: argparse.Namespace) -> int:
    """本地接入远端 tmux 会话（colab-drive 自动回退为实时跟踪 Drive 任务日志）。"""
    ctx = transport.cloud_context_impl(args)
    session_name = (getattr(args, "session_pos", None) or args.session or "ava-tts").strip()
    if ctx["provider"] == "colab-drive":
        return cmd_logs(argparse.Namespace(
            provider="colab-drive",
            slot=ctx["slot"],
            session=session_name,
            follow=True,
            lines=50,
        ))
    transport.require_local_cloudflared(ctx["profile"])
    host = ctx["host"]
    print(f"[*] 接入 tmux 会话 {session_name} ({host})...")
    return subprocess.call([*transport.ssh_base(), "-t", host, f"tmux attach-session -t {session_name}"])
