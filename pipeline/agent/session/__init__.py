"""pipeline.agent.session: AVA 制片会话内核（人审门控、结果呈现、稿件同步、压缩与回合状态机）。"""

from __future__ import annotations

from pipeline.pkg_facade import build_owner_map, install_facade
from . import types, presentation, gate, script_sync, context_ops, runtime, host

_SUBMODULES = (types, presentation, gate, script_sync, context_ops, runtime, host)
_COMPAT_ALIASES = {
    "_HOST_EP": (types, "HOST_EP"),
    "_clean": (presentation, "clean"),
    "_cloud_scope_from_argv": (gate, "cloud_scope_from_argv"),
    "_doc_shas": (script_sync, "doc_shas"),
    "_echo_line": (presentation, "echo_line"),
    "_has_help_flag": (gate, "has_help_flag"),
    "_k": (types, "k"),
    "_load_script_sync_snapshot": (script_sync, "load_script_sync_snapshot"),
    "_messages_after_last_sync_meta": (script_sync, "messages_after_last_sync_meta"),
    "_persist_script_sync_snapshot": (script_sync, "persist_script_sync_snapshot"),
    "_proposed_urls": (gate, "proposed_urls"),
    "_read_json_list": (script_sync, "read_json_list"),
    "_read_review_table": (script_sync, "read_review_table"),
    "_replay_script_sync_messages": (script_sync, "replay_script_sync_messages"),
    "_script_sync_meta": (script_sync, "script_sync_meta"),
    "_scrub_arg_tree": (presentation, "scrub_arg_tree"),
    "_scrub_obj_strings": (presentation, "scrub_obj_strings"),
    "_scrub_raw": (presentation, "scrub_raw_impl"),
    "_scrub_str": (presentation, "scrub_str_impl"),
    "_sigint_blocked": (types, "sigint_blocked"),
}

install_facade(__name__, build_owner_map(_SUBMODULES, extra=_COMPAT_ALIASES))
