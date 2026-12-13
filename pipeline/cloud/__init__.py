"""pipeline.cloud: 端云协同引擎（支持 AutoDL / Colab SSH / Colab Drive 多槽位调度）。"""

from __future__ import annotations

from pipeline.pkg_facade import build_owner_map, install_facade
from . import config, ssh_plan, task_plan, transport, setup_ops, lifecycle, status_ops, ops, cli

_SUBMODULES = (config, ssh_plan, task_plan, transport, setup_ops, lifecycle, status_ops, ops, cli)
_BROADCAST_IMPORTS = (
    "json",
    "paths",
    "shutil",
    "subprocess",
    "time",
)
_COMPAT_ALIASES = {
    "_FATAL_LOG_RE": (config, "FATAL_LOG_RE"),
    "_LIB_KEY": (config, "LIB_KEY"),
    "_LOGIN_HOST_RE": (config, "LOGIN_HOST_RE"),
    "_LOGIN_USER_RE": (config, "LOGIN_USER_RE"),
    "_LOG_NOISE_LINE_PATTERNS": (config, "LOG_NOISE_LINE_PATTERNS"),
    "_LOG_SIGNAL_KEEP_RE": (config, "LOG_SIGNAL_KEEP_RE"),
    "_ORIGINAL_IS_SSH_REACHABLE": (transport, "ORIGINAL_IS_SSH_REACHABLE"),
    "_ORIGINAL_RUN_RSYNC": (transport, "ORIGINAL_RUN_RSYNC"),
    "_ParserHelpExit": (cli, "ParserHelpExit"),
    "_SEG_DONE_RE": (config, "SEG_DONE_RE"),
    "_SHARD_INCOMPATIBLE_FLAGS": (config, "SHARD_INCOMPATIBLE_FLAGS"),
    "_SSH_VALUED_OPTS": (config, "SSH_VALUED_OPTS"),
    "_STATE_RLOCK": (config, "STATE_RLOCK"),
    "_SilentArgumentParser": (cli, "SilentArgumentParser"),
    "_TMUX_SESSION_NAME_RE": (config, "TMUX_SESSION_NAME_RE"),
    "_ansi": (config, "ansi"),
    "_append_ledger_entry": (transport, "append_ledger_entry"),
    "_apply_ssh_profile_connection": (transport, "apply_ssh_profile_connection"),
    "_check_remote_drift": (transport, "check_remote_drift"),
    "_cli_scope_flags": (config, "cli_scope_flags"),
    "_close_ssh_control_master": (transport, "close_ssh_control_master"),
    "_cloud_context": (transport, "cloud_context"),
    "_cost_prefix": (config, "cost_prefix"),
    "_ensure_remote_code_synced": (transport, "ensure_remote_code_synced"),
    "_extract_cloud_flags_from_extra": (task_plan, "extract_cloud_flags_from_extra"),
    "_extract_run_control_flags": (task_plan, "extract_run_control_flags"),
    "_extract_slots_from_extra": (task_plan, "extract_slots_from_extra"),
    "_fmt_amount": (config, "fmt_amount"),
    "_fmt_rate": (config, "fmt_rate"),
    "_format_wait_progress_line": (task_plan, "format_wait_progress_line"),
    "_lib_target": (task_plan, "lib_target"),
    "_note_session_task": (transport, "note_session_task"),
    "_preflight_remote_capacity": (transport, "preflight_remote_capacity"),
    "_probe_reachable_with_retry": (transport, "probe_reachable_with_retry"),
    "_rate_label": (config, "rate_label"),
    "_remote_maintenance": (transport, "remote_maintenance"),
    "_require_drive_root": (transport, "require_drive_root"),
    "_require_local_cloudflared": (transport, "require_local_cloudflared"),
    "_reserve_auto_slot": (transport, "reserve_auto_slot"),
    "_resolve_drive_root": (transport, "resolve_drive_root"),
    "_rewrite_ledger_lines": (transport, "rewrite_ledger_lines"),
    "_session_tasks": (transport, "session_tasks"),
    "_session_tts_shard": (transport, "session_tts_shard"),
    "_session_unit": (config, "session_unit"),
    "_settle_replaced_session": (transport, "settle_replaced_session"),
    "_ssh": (transport, "ssh"),
    "_ssh_host": (transport, "ssh_host"),
    "_strip_leading_remainder_sep": (task_plan, "strip_leading_remainder_sep"),
    "_sync_code_to_remote": (transport, "sync_code_to_remote"),
    "_verify_launched_task_alive": (transport, "verify_launched_task_alive"),
    "_wait_colab_unassign_disconnect": (transport, "wait_colab_unassign_disconnect"),
    "_watchdog_proc_pattern": (ssh_plan, "watchdog_proc_pattern"),
    "_watchdog_supports_hold": (transport, "watchdog_supports_hold"),
}

install_facade(__name__, build_owner_map(_SUBMODULES, broadcast=_BROADCAST_IMPORTS, extra=_COMPAT_ALIASES))
