"""pipeline.cloud 命令行解析器、审批前预检与主入口。"""

from __future__ import annotations
import argparse
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from .. import cloud_colab_cli
from . import config, task_plan, setup_ops, lifecycle, status_ops, ops


# ---------------------------------------------------------------------------
# 第四节：CLI 入口
# ---------------------------------------------------------------------------


class _ExplicitTimeoutAction(argparse.Action):
    """记录 CLI 是否显式传入 `--timeout`，同时保持默认值 300 兼容既有调用。"""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, "_timeout_explicit", True)

class ParserHelpExit(Exception):
    """内部哨兵：预检时识别 `-h/--help` 无错误退出。"""

class SilentArgumentParser(argparse.ArgumentParser):
    """静默 argparse（不写 stderr/stdout、不调 sys.exit），供审批前参数预检线程安全复用。"""

    def _print_message(self, message: str, file: Any = None) -> None:
        return

    def error(self, message: str):
        raise ValueError(message)

    def exit(self, status: int = 0, message: str | None = None):
        if status != 0:
            raise ValueError((message or f"参数解析失败（退出码 {status}）").strip())
        raise ParserHelpExit()

class _UniqueSlotsAction(argparse.Action):
    """防重复 `--slots` 的 argparse Action（Round-2 P1-5）：二次出现立即报错，绝不静默覆盖前一份。"""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            parser.error("--slots 不能重复指定")
        setattr(namespace, self.dest, values)

def build_parser(parser_cls: type[argparse.ArgumentParser] = argparse.ArgumentParser) -> argparse.ArgumentParser:
    provider_parent = parser_cls(add_help=False, allow_abbrev=False)
    provider_parent.add_argument(
        "--provider",
        choices=list(config.VALID_PROVIDERS),
        default=argparse.SUPPRESS,
        help="覆盖默认云算力后端（autodl / colab / colab-drive）",
    )
    provider_parent.add_argument(
        "--slot",
        "--instance",
        dest="slot",
        type=str,
        default=argparse.SUPPRESS,
        help="实例并发槽位名（如 tts / captions / gpu2，或 up/connect 用 auto；缺省为 default）",
    )

    ap = parser_cls(
        description="端云协同管理系统（E9：python -m pipeline.cloud）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    ap.add_argument(
        "--provider",
        choices=list(config.VALID_PROVIDERS),
        default=None,
        help="覆盖默认云算力后端（autodl / colab / colab-drive）",
    )
    ap.add_argument(
        "--slot",
        "--instance",
        dest="slot",
        type=str,
        default=None,
        help="实例并发槽位名（如 tts / captions / gpu2，或 up/connect 用 auto；缺省为 default）",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    # use
    p_use = sub.add_parser("use", parents=[provider_parent], allow_abbrev=False, help="切换默认云算力后端（autodl / colab / colab-drive，互不覆盖配置）")
    p_use.add_argument("provider_name", choices=list(config.VALID_PROVIDERS), help="目标云算力后端")

    # exec
    p_exec = sub.add_parser("exec", parents=[provider_parent], allow_abbrev=False, help="在远端执行命令（默认强制 tmux 包裹后台化）")
    p_exec.add_argument("command", type=str, help="要执行的远端命令")
    p_exec.add_argument("--fg", action="store_true", help="前台直连执行（限 <60s 探针短命令）")

    # logs
    p_logs = sub.add_parser("logs", parents=[provider_parent], allow_abbrev=False, help="查看或追踪远端/Drive 队列任务日志（默认过滤 ML 噪音）")
    p_logs.add_argument("session", nargs="?", default="ava-tts", type=str, help="tmux 会话名或 Drive job_id（默认 ava-tts）")
    p_logs.add_argument("--session", dest="session_opt", type=str, default=None, help="显式指定 tmux 会话名或 Drive job_id")
    p_logs.add_argument("-f", "--follow", action="store_true", help="实时追踪日志输出")
    p_logs.add_argument("-n", "--lines", type=int, default=30, help="显示末尾行数（默认 30 行）")
    p_logs.add_argument("--raw", action="store_true", help="显示未过滤的原始全量日志")

    # wait
    p_wait = sub.add_parser("wait", parents=[provider_parent], allow_abbrev=False, help="免卡阻塞等待远端任务结束，返回结构化进度与失败根因尾部")
    p_wait.add_argument("session", nargs="?", default="ava-tts", type=str, help="tmux 会话名或 Drive job_id（默认 ava-tts）")
    p_wait.add_argument("--session", dest="session_opt", type=str, default=None, help="显式指定 tmux 会话名或 Drive job_id")
    p_wait.add_argument("--interval", type=float, default=15.0, help="轮询间隔秒数（默认 15s）")
    p_wait.add_argument("--timeout", type=float, default=1800.0, help="最大等待秒数（默认 1800s，0 表示只探一次）")
    p_wait.add_argument("--raw", action="store_true", help="失败或输出日志时展示未过滤原始文本")

    # doctor
    p_doctor = sub.add_parser("doctor", parents=[provider_parent], allow_abbrev=False, help="全面诊断远端环境、显卡、存储与模型资产")
    p_doctor.add_argument("--task", choices=sorted(config.ALLOWED_TASKS), default=None, help="按目标任务分级显存告警（captions 才要求 >=24GB）")

    # connect（D102 + Colab CLI / fallback）
    p_connect = sub.add_parser("connect", parents=[provider_parent], allow_abbrev=False, help="换实例或接入 Colab：默认走 google-colab-cli OAuth，也支持 SSH/Drive/浏览器回退")
    p_connect.add_argument("login", nargs="?", default=None, type=str, help='SSH/cloudflared 登录指令（如 "ssh -p ... root@..." 或 trycloudflare 域名）')
    p_connect.add_argument("--drive-root", type=str, default=None, help="colab-drive 本机 Google Drive 队列目录（含 ava_cloud）")
    p_connect.add_argument("--drive-auth", action="store_true", help="Colab CLI 模式：触发一次性 Google Drive 挂载交互授权（加速后续 venv 复用）")
    p_connect.add_argument("--identity", type=str, default=None, help="Colab CLI 使用的 SSH Ed25519/ECDSA 私钥路径（默认自动探测 ~/.ssh/id_ed25519）")
    p_connect.add_argument("--cli-bin", type=str, default=None, help="显式指定 google-colab-cli 可执行文件路径")
    p_connect.add_argument("--browser-login", action="store_true", help="回退模式：打开隔离浏览器完成一次性 Google/Colab 登录，供 --boot-mode browser 使用")
    p_connect.add_argument("--browser-profile", type=str, default=None, help="指定 Colab Camoufox 浏览器档案名（多 Google 账号隔离用）")
    p_connect.add_argument("--notebook-url", type=str, default=None, help="覆盖保存的 Colab Bootstrap Notebook URL（如 Drive 里的副本链接）")
    p_connect.add_argument("--timeout", type=int, default=300, help="认证等待超时秒数（默认 300s）")

    # up
    p_up = sub.add_parser("up", parents=[provider_parent], allow_abbrev=False, help="开启实例 / 通过 google-colab-cli 申请 Colab 运行时并激活守护脚本")
    p_up.add_argument("--mode", choices=["cardless", "gpu"], default=None,
                      help="声明开机模式 (cardless=无卡节能模式, gpu=带卡模式)；不填按 nvidia-smi 探测记")
    p_up.add_argument("--gpu", type=str, default=None,
                      help=f"Colab CLI 选卡型号（{' / '.join(cloud_colab_cli.VALID_COLAB_GPUS)}，缺省读取 config/cloud.json default_gpu）")
    p_up.add_argument("--high-mem", action="store_true", help="Colab CLI 申请高内存运行时")
    p_up.add_argument("--no-drive", action="store_true", help="Colab CLI 开机时跳过 Google Drive 缓存挂载")
    p_up.add_argument("--boot-mode", choices=["cli", "browser"], default=None,
                      help="Colab 开机方式：cli（默认，官方 google-colab-cli）或 browser（旧 Camoufox 回退）")
    p_up.add_argument("--identity", type=str, default=None, help="Colab CLI 使用的 SSH Ed25519/ECDSA 私钥路径")
    p_up.add_argument("--cli-bin", type=str, default=None, help="显式指定 google-colab-cli 可执行文件路径")
    p_up.add_argument("--rate", type=float, default=None,
                      help="本次单价（AutoDL 元/小时；Colab CU/小时）")
    p_up.add_argument("--timeout", type=int, default=300, action=_ExplicitTimeoutAction,
                      help="开机等待超时秒数（默认 300s；AutoDL 无活跃会话时仅显式传入 >0 才轮询）")
    p_up.add_argument("--episode", type=str, default=None, help="关联合同期号")
    p_up.add_argument("--no-auto-boot", action="store_true", help="Colab 模式下禁用自动拉起，仅等待手动开机")
    p_up.add_argument("--recreate", action="store_true", help="忽略当前空闲运行时，重新拉起新 Colab 运行时（槽位正跑任务或 hold 中会被拒）")
    p_up.add_argument("--browser-profile", type=str, default=None, help="指定本次开机使用的 Colab 浏览器档案名（browser 模式用）")
    p_up.add_argument("--notebook-url", type=str, default=None, help="临时覆盖本次自动拉起使用的 Colab Notebook URL（browser 模式用）")

    # down
    p_down = sub.add_parser("down", parents=[provider_parent], allow_abbrev=False, help="关闭实例或释放 Colab 运行时并完成账簿结算")
    p_down.add_argument("--force", action="store_true", help="强制停机/释放（即使远端仍有活跃任务）")
    p_down.add_argument("--rate", type=float, default=None,
                        help="补报本次单价（AutoDL 元/小时；Colab CU/小时）；优先于 up 时报的")

    # status
    p_status = sub.add_parser("status", parents=[provider_parent], allow_abbrev=False, help="查询实例连通性、GPU工况、任务快照与双单位账簿明细")
    p_status.add_argument("--task", type=str, default=None, help="同时探查指定任务（如 tts / captions / ava-tts）的结构化状态与最新进度")

    # D130：配完不关机
    sub.add_parser("hold", parents=[provider_parent], allow_abbrev=False, help="保持开机（看门狗暂停空闲关机/释放，2 小时后自动恢复；再次 hold 即续期）")
    sub.add_parser("release", parents=[provider_parent], allow_abbrev=False, help="撤掉 hold，看门狗恢复空闲关机/释放")

    # push
    p_push = sub.add_parser("push", parents=[provider_parent], allow_abbrev=False, help="同步本地稿件与配置至云端")
    p_push.add_argument("target", type=Path, help="本期目录路径")
    p_push.add_argument("--slots", type=str, default=None, action=_UniqueSlotsAction,
                        help="逗号分隔的多槽位名（如 s1,s2,s3），依次推送到各分片槽位（与 --slot 互斥）")
    p_push.add_argument("--with-audio", action="store_true",
                        help="连同本地 03-audio/（已配好的 wav 与 manifest，不含 attic）上行；"
                             "换了实例要 --apply-patch 点名重配前用（D143）")

    # run
    p_run = sub.add_parser("run", parents=[provider_parent], allow_abbrev=False, help="在云端执行指定任务（白名单控制：tts, captions, probe）")
    p_run.add_argument("--slots", type=str, default=None, action=_UniqueSlotsAction,
                       help="逗号分隔的多槽位名（如 s1,s2,s3），将 tts 按 1/N..N/N 分片并行分发（与 --slot 互斥）")
    p_run.add_argument("--wait", action="store_true", help="启动后阻塞等待直至任务完成（等价于连续调用 cloud wait）")
    p_run.add_argument("--no-auto-sync", action="store_true", help="禁用检测到代码漂移时的自动 sync-code")
    p_run.add_argument("--wait-interval", type=float, default=None, help="配合 --wait 使用的轮询间隔秒数")
    p_run.add_argument("--wait-timeout", type=float, default=None, help="配合 --wait 使用的最大等待秒数")
    p_run.add_argument("target", type=Path, help="本期目录路径")
    p_run.add_argument("task", type=str, help="任务名称（当前放行：tts, captions, probe）")
    p_run.add_argument("extra", nargs=argparse.REMAINDER, help="透传给远端任务的额外参数（如 --redo 3,7 或 --wait）")

    # pull
    p_pull = sub.add_parser("pull", parents=[provider_parent], allow_abbrev=False, help="拉取云端产物回本地")
    p_pull.add_argument("--slots", type=str, default=None, action=_UniqueSlotsAction,
                        help="逗号分隔的多槽位名（如 s1,s2,s3），逐槽位拉回分片音频并自动校验合并 manifest.json（与 --slot 互斥）")
    p_pull.add_argument("target", type=Path, help="本期目录路径")

    # D59：远端一次性维护
    sub.add_parser("relocate-data", parents=[provider_parent], allow_abbrev=False, help="远端 data/ 改道数据盘并软链回来（幂等；有任务在跑就拒）")
    sub.add_parser("clean-frames", parents=[provider_parent], allow_abbrev=False, help="清远端上一轮 VLM 打标帧 *_cap（本地可秒级重抽）")
    sub.add_parser("fix-env", parents=[provider_parent], allow_abbrev=False, help="按 doctor 判据修远端：克隆缺失的仓库、重下缺失/残缺的模型（清单来自 config）")
    sub.add_parser("sync-code", parents=[provider_parent], allow_abbrev=False, help="把本地 pipeline/ config/ pyproject.toml 推到远端并按哈希核对（D107）")

    # D103 ②：番池素材（data/library/ 下的番剧集与 SP）云端打标
    for name, help_ in (("lib-push", "番池素材打标输入（镜头表 + 打标帧）上传"),
                        ("lib-captions", "番池素材云端打标（计费；先核远端代码）"),
                        ("lib-pull", "番池素材打标产物拉回（只拉写明的集键）")):
        p_lib = sub.add_parser(name, parents=[provider_parent], allow_abbrev=False, help=help_)
        p_lib.add_argument("pool", help="池名（番名 / 企划名）")
        p_lib.add_argument("keys", nargs="+", help="集键 SP01 / S01E01，可多个或逗号分隔")
        if name == "lib-captions":
            p_lib.add_argument("--batch", type=int, default=None, help="一次前向几个镜头（同 vindex captions）")
            p_lib.add_argument("--limit", type=int, default=None, help="冒烟用：只打前 N 个镜头")
            p_lib.add_argument("--confirm-cost", action="store_true", help="预估超预算仍继续（同 vindex captions）")
            p_lib.add_argument("--no-auto-sync", action="store_true", help="禁用检测到代码漂移时的自动 sync-code")

    # attach
    p_attach = sub.add_parser("attach", parents=[provider_parent], allow_abbrev=False, help="终端接驳远端 tmux 会话")
    p_attach.add_argument("session_pos", nargs="?", default=None, help="tmux 会话名（可选，缺省使用 --session 或 ava-tts）")
    p_attach.add_argument("--session", type=str, default="ava-tts", help="tmux 会话名（默认 ava-tts）")
    return ap

def validate_cloud_cli_args(
    args_list: Sequence[str],
    *,
    root: Path | None = None,
    check_episode_exists: bool = True,
) -> tuple[bool, str]:
    """审批前严格预检 `pipeline.cloud` CLI 参数与目标目录合法性（纯本地、无 SSH、不碰 stderr）。

    为什么存在（2026-12-05 现场事故）：审批卡在语法/路径预检之前弹出，导致人刚点完批准，
    命令 1 秒后报 argparse usage error 或路径不存在退出，白耗一次人工确认。
    """
    tokens = [str(t) for t in args_list]
    if not tokens:
        return False, "cloud 缺少子命令（例如 status / up / push / run / wait / logs / pull / down）。"
    parser = build_parser(parser_cls=SilentArgumentParser)
    try:
        ns = parser.parse_args(tokens)
    except ParserHelpExit:
        return True, ""
    except ValueError as exc:
        return False, f"cloud 参数语法错误：{exc}"

    try:
        slot_val = getattr(ns, "slot", None)
        if slot_val is not None:
            config.normalize_slot(slot_val, allow_auto=ns.cmd in ("up", "connect"))

        if ns.cmd == "up":
            gpu_val = getattr(ns, "gpu", None)
            if gpu_val is not None:
                cloud_colab_cli.normalize_colab_gpu(gpu_val)
            timeout_val = getattr(ns, "timeout", None)
            if timeout_val is not None and timeout_val < 0:
                return False, f"--timeout 不能为负数: {timeout_val}"

        elif ns.cmd == "logs":
            strip_log = getattr(ns, "provider", None) != "colab-drive"
            task_plan.validate_session_name(ns.session, strip_log_suffix=strip_log)
            if ns.session_opt is not None:
                task_plan.validate_session_name(ns.session_opt, strip_log_suffix=strip_log)

        elif ns.cmd == "wait":
            strip_log = getattr(ns, "provider", None) != "colab-drive"
            task_plan.validate_session_name(ns.session, strip_log_suffix=strip_log)
            if ns.session_opt is not None:
                task_plan.validate_session_name(ns.session_opt, strip_log_suffix=strip_log)
            if ns.interval <= 0:
                return False, f"--interval 必须大于 0: {ns.interval}"
            if ns.timeout < 0:
                return False, f"--timeout 不能为负数: {ns.timeout}"

        elif ns.cmd == "attach":
            if ns.session_pos is not None:
                task_plan.validate_session_name(ns.session_pos)
            if ns.session is not None:
                task_plan.validate_session_name(ns.session)

        elif ns.cmd == "status":
            if ns.task is not None:
                task_plan.validate_status_task_name(ns.task, provider=getattr(ns, "provider", None))

        elif ns.cmd in ("push", "pull", "run"):
            slots_val = getattr(ns, "slots", None)
            if slots_val is not None:
                if slot_val is not None:
                    return False, "--slot 与 --slots 互斥，请择一使用"
                task_plan.parse_slots_arg(slots_val)
            ep_dir, rel_path = config.resolve_episode_rel_path(ns.target, root=root)
            if not rel_path.startswith("data/episodes/") or len(Path(rel_path).parts) < 3:
                return (
                    False,
                    f"本期目录必须位于 data/episodes/<期名> 下，实际得到: {rel_path}",
                )
            if check_episode_exists and not ep_dir.is_dir():
                return False, f"本期目录不存在: {rel_path}"
            if ns.cmd == "run":
                task_norm = str(ns.task).strip().lower()
                if task_norm not in config.ALLOWED_TASKS:
                    return (
                        False,
                        f"任务 '{ns.task}' 不在允许的远端任务白名单内（当前放行：{sorted(config.ALLOWED_TASKS)}）。",
                    )
                raw_extra = list(getattr(ns, "extra", None) or [])
                _, extra_slot_v, rest_after_cloud = task_plan.extract_cloud_flags_from_extra(raw_extra)
                extra_slots_v, rest_after_slots = task_plan.extract_slots_from_extra(rest_after_cloud)
                _, _, w_int, w_to, clean_extra = task_plan.extract_run_control_flags(rest_after_slots)
                clean_extra = task_plan.strip_leading_remainder_sep(clean_extra)
                eff_slot = extra_slot_v if extra_slot_v is not None else slot_val
                if extra_slots_v is not None and slots_val is not None:
                    return False, "--slots 不能重复指定"
                eff_slots = extra_slots_v if extra_slots_v is not None else slots_val
                if getattr(ns, "wait_interval", None) is not None and ns.wait_interval <= 0:
                    return False, f"--wait-interval 必须大于 0: {ns.wait_interval}"
                if getattr(ns, "wait_timeout", None) is not None and ns.wait_timeout < 0:
                    return False, f"--wait-timeout 不能为负数: {ns.wait_timeout}"
                if w_int is not None and w_int <= 0:
                    return False, f"--wait-interval 必须大于 0: {w_int}"
                if w_to is not None and w_to < 0:
                    return False, f"--wait-timeout 不能为负数: {w_to}"
                if eff_slots is not None:
                    if eff_slot is not None:
                        return False, "--slot 与 --slots 互斥，请择一使用"
                    task_plan.build_sharded_run_plans(task_norm, rel_path, eff_slots, extra_args=" ".join(clean_extra))
                else:
                    if task_norm == "probe" and clean_extra:
                        return False, f"probe 任务不接受额外参数: {' '.join(clean_extra)}"
                    task_plan.build_remote_run_command(task_norm, rel_path, extra_args=" ".join(clean_extra))

        elif ns.cmd in ("lib-push", "lib-captions", "lib-pull"):
            task_plan.validate_lib_target(ns.pool, list(ns.keys))
    except (ValueError, SystemExit) as exc:
        return False, f"cloud 参数预检失败：{exc}"

    return True, ""

def main() -> int:
    args = build_parser().parse_args()

    dispatch = {
        "use": setup_ops.cmd_use,
        "exec": ops.cmd_exec,
        "logs": ops.cmd_logs,
        "wait": ops.cmd_wait,
        "doctor": setup_ops.cmd_doctor,
        "connect": setup_ops.cmd_connect,
        "up": lifecycle.cmd_up,
        "down": lifecycle.cmd_down,
        "status": status_ops.cmd_status,
        "hold": status_ops.cmd_hold,
        "release": status_ops.cmd_release,
        "push": ops.cmd_push,
        "run": ops.cmd_run,
        "pull": ops.cmd_pull,
        "attach": ops.cmd_attach,
        "relocate-data": setup_ops.cmd_relocate_data,
        "clean-frames": setup_ops.cmd_clean_frames,
        "fix-env": setup_ops.cmd_fix_env,
        "sync-code": setup_ops.cmd_sync_code,
        "lib-push": ops.cmd_lib_push,
        "lib-captions": ops.cmd_lib_captions,
        "lib-pull": ops.cmd_lib_pull,
    }

    fn = dispatch.get(args.cmd)
    if fn:
        return fn(args)
    return 0
