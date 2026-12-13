"""企划文档注入与活动稿件同步快照。"""

from __future__ import annotations
import copy
import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, Protocol, Sequence
from pipeline import paths


def read_review_table(stdout_tail: str, incoming: Path) -> tuple[str, str] | None:
    """`acquire check` 末行 `REVIEW_FILE <路径>` → (路径, 表)。路径须在 incoming/ 内、名为 review-*.md，否则 None。"""
    lines = [ln for ln in stdout_tail.splitlines() if ln.strip()]
    if not lines or not lines[-1].startswith("REVIEW_FILE "):
        return None
    target = Path(lines[-1][len("REVIEW_FILE "):].strip())
    try:
        resolved = target.resolve()
        if resolved.parent != incoming.resolve() or not (resolved.name.startswith("review-")
                                                         and resolved.suffix == ".md"):
            return None
        return str(target), resolved.read_text(encoding="utf-8")
    except OSError:
        return None

def read_json_list(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

# D81 §6.4：企划文件全文注入上限。依据同 memory.DIGEST_MAX_CHARS = 8000（不大于仓库里最重的单篇注入文档）；
# EGOIST 总纲原稿 5455 字走全文分支，踩坑全录 10075 字若并进来就走「机读部分 + 章节目录」分支
PROJECT_DOC_INJECT_MAX_CHARS = 8000

def render_project_doc(project_dir: Path, text: str) -> str:
    """`00-project.md` 的注入正文（§4.6）：≤ 上限注全文；超了注机读头 + 卷表 + 章节标题 + 读全文的指路，
    **不从中间截断**；解析失败注前 N 字原文 + 一行解析错误（人要看到问题，模型也要知道卷表不可信）。"""
    from pipeline import project as project_mod

    try:
        doc = project_mod.parse(text)
    except project_mod.ParseError as exc:
        return (f"[企划 · {project_dir.name}] 00-project.md 解析失败，卷表不可信：{exc}\n\n"
                f"{text[:PROJECT_DOC_INJECT_MAX_CHARS]}")
    head = f"[企划 · {doc.name}] 本企划的立项文件 00-project.md（卷表即分卷边界）"
    if len(text) <= PROJECT_DOC_INJECT_MAX_CHARS:
        return f"{head}\n\n{text}"
    lines = text.split("\n")
    first_h2 = next((i for i, ln in enumerate(lines) if ln.startswith("## ")), len(lines))
    at = next(i for i, ln in enumerate(lines) if ln.startswith("## ") and ln[3:].strip() == project_mod.VOLUME_TABLE_HEADING)
    end = next((i for i in range(at + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    parts = [*lines[:first_h2], *lines[at:end], "章节: " + " / ".join(doc.sections),
             '全文：read_artifact(path="00-project.md", area="project")']
    return f"{head}（全文超 {PROJECT_DOC_INJECT_MAX_CHARS} 字，只注机读部分与章节目录）\n\n" + "\n".join(parts)

def project_injections(project_dir: Path, root: Path | None) -> list[tuple[str, str, str | None]]:
    """[(相对仓库根的路径, 注入正文, 告警类别)]：企划文件、企划记忆（告警类别 unconfirmed / invalid / None）。"""
    from pipeline import project as project_mod
    from pipeline.agent import memory
    from pipeline.agent.tools import scrub_restricted

    key = project_mod.episode_key(project_dir, root)
    if key is None or len(key) != 1:
        return []
    rel = f"data/episodes/{key[0]}"
    out: list[tuple[str, str, str | None]] = []
    try:
        text = (Path(project_dir) / project_mod.PROJECT_FILE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        text = None
    if text is not None:
        out.append((f"{rel}/{project_mod.PROJECT_FILE}", scrub_restricted(render_project_doc(Path(project_dir), text)), None))
    try:
        store = memory.project_store(project_dir, root)
    except PermissionError:
        return out
    mem = memory.render_injection(root, store=store)
    if mem is not None:
        warning = None
        if mem.startswith(memory.PROJECT_WARNING_PREFIX):
            warning = "unconfirmed" if "之外的改动" in mem else "invalid"
        out.append((f"{rel}/{memory.PROJECT_MEMORY_FILE}", scrub_restricted(mem), warning))
    return out

def replay_script_sync_messages(
    messages: list[dict[str, Any]],
    ep_dir: Path | str | None,
    *,
    initial_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """D172：按时间正序回放主稿件（定稿与草稿）的读/写与同步记录，支持从快照增量续演（崩溃恢复）。"""
    import hashlib

    from pipeline.agent import aging
    from pipeline.agent import compact as cp
    from pipeline.agent.artifact_slice import (
        SCRIPT_SYNC_MAX_DRIFT_SEGMENTS,
        count_script_drift,
    )
    from pipeline.agent.tools import DRAFT_FILENAME, SCRIPT_FILENAME

    if ep_dir is None:
        return copy.deepcopy(initial_state) if isinstance(initial_state, dict) else None
    try:
        base = Path(ep_dir).resolve()
    except OSError:
        return copy.deepcopy(initial_state) if isinstance(initial_state, dict) else None
    script_targets = {
        str(base / SCRIPT_FILENAME): SCRIPT_FILENAME,
        str(base / DRAFT_FILENAME): DRAFT_FILENAME,
    }
    name_to_path = {fn: p for p, fn in script_targets.items()}

    meta_by_idx = aging.tool_calls_meta_by_tool_index(messages)
    state: dict[str, Any] | None = copy.deepcopy(initial_state) if isinstance(initial_state, dict) else None

    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user" and cp.is_file_sync(msg):
            content = str(msg.get("content") or "")
            if state is not None and ("已有较大变动" in content or "累计大幅漂移" in content):
                state["stale"] = True
            continue
        if role != "tool" or not isinstance(msg.get("content"), str):
            continue
        tool_name, call_args = meta_by_idx.get(i, ("", {}))
        if tool_name == "read_artifact":
            res_path = aging.read_artifact_full_path(msg["content"], call_args)
            if res_path not in script_targets:
                continue
            try:
                obj = json.loads(msg["content"])
                text = obj.get("result", {}).get("text")
            except (json.JSONDecodeError, AttributeError):
                continue
            if not isinstance(text, str):
                continue
            sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            state = {
                "path": res_path,
                "filename": script_targets[res_path],
                "last_sync_sha": sha,
                "last_sync_text": text,
                "full_read_sha": sha,
                "full_read_text": text,
                "stale": False,
            }
        elif tool_name == "write_episode_file":
            try:
                obj = json.loads(msg["content"])
            except json.JSONDecodeError:
                continue
            if not (isinstance(obj, dict) and obj.get("ok") is True):
                continue
            written_name = Path(str(call_args.get("filename", ""))).name
            if written_name not in name_to_path:
                continue
            w_path = name_to_path[written_name]
            content_arg = call_args.get("content")
            edits_arg = call_args.get("edits")
            if isinstance(content_arg, str):
                new_sha = hashlib.sha256(content_arg.encode("utf-8")).hexdigest()
                if state is None or state.get("path") != w_path:
                    state = {
                        "path": w_path,
                        "filename": written_name,
                        "last_sync_sha": new_sha,
                        "last_sync_text": content_arg,
                        "full_read_sha": "",
                        "full_read_text": "",
                        "stale": False,
                    }
                else:
                    state["last_sync_sha"] = new_sha
                    state["last_sync_text"] = content_arg
                    if state.get("full_read_sha") and new_sha != state["full_read_sha"]:
                        state["stale"] = True
            elif isinstance(edits_arg, list) and state is not None and state.get("path") == w_path:
                cur = str(state.get("last_sync_text") or "")
                applied = True
                for item in edits_arg:
                    if not isinstance(item, dict):
                        applied = False
                        break
                    old_s, new_s = item.get("old"), item.get("new")
                    if not (isinstance(old_s, str) and isinstance(new_s, str)) or cur.count(old_s) != 1:
                        applied = False
                        break
                    cur = cur.replace(old_s, new_s, 1)
                if applied:
                    new_sha = hashlib.sha256(cur.encode("utf-8")).hexdigest()
                    state["last_sync_sha"] = new_sha
                    state["last_sync_text"] = cur
                    if state.get("full_read_text"):
                        cum, _ = count_script_drift(str(state["full_read_text"]), cur)
                        if len(cum) > SCRIPT_SYNC_MAX_DRIFT_SEGMENTS:
                            state["stale"] = True
    return state

def messages_after_last_sync_meta(loaded: Any) -> list[dict[str, Any]]:
    """D172（P2-2）：提取末条有效 `script_sync_meta` 之后未回滚的 `msg` 列表，用于回合中途 SIGKILL 崩溃续演。"""
    rolled_back = {str(r.get("turn_id")) for r in loaded.records if r.get("k") == "turn_rollback"}
    meta_idx = -1
    last_compaction_idx = -1
    for idx, record in enumerate(loaded.records):
        kind = record.get("k")
        if kind == "compaction":
            last_compaction_idx = idx
        if kind == "turn_end":
            if str(record.get("turn_id")) in rolled_back:
                continue
        elif kind != "compaction":
            continue
        meta = record.get("script_sync_meta")
        if isinstance(meta, dict) and isinstance(meta.get("path"), str) and isinstance(meta.get("last_sync_sha"), str):
            meta_idx = idx
    if meta_idx < 0 or last_compaction_idx > meta_idx:
        return []
    out: list[dict[str, Any]] = []
    for record in loaded.records[meta_idx + 1:]:
        if record.get("k") != "msg":
            continue
        if str(record.get("turn_id")) in rolled_back:
            continue
        msg = record.get("message")
        if isinstance(msg, dict):
            out.append(msg)
    return out

def script_sync_meta(state: dict[str, Any] | None) -> dict[str, Any] | None:
    """D172：从 tracker.script_sync 提取可写进 session.jsonl 的轻量校验元数据（不含全文）。"""
    if not isinstance(state, dict):
        return None
    path = state.get("path")
    last_sha = state.get("last_sync_sha")
    if not (isinstance(path, str) and path and isinstance(last_sha, str) and last_sha):
        return None
    return {
        "path": path,
        "filename": str(state.get("filename") or Path(path).name),
        "last_sync_sha": last_sha,
        "full_read_sha": str(state.get("full_read_sha") or ""),
        "stale": bool(state.get("stale")),
    }

def _script_sync_cache_file(ep_dir: Path | str, sid: str) -> Path:
    safe_sid = Path(sid).name
    return Path(ep_dir) / "_agent" / "script-sync" / f"{safe_sid}.json"

def persist_script_sync_snapshot(ep_dir: Path | str, sid: str, state: dict[str, Any]) -> None:
    """D172：原子落盘当前 sid 的最新稿件同步快照（单文件覆盖不膨胀；写失败不阻断回合）。"""
    from pipeline import paths as paths_mod

    meta = script_sync_meta(state)
    if meta is None:
        return
    payload = {
        **meta,
        "last_sync_text": str(state.get("last_sync_text") or ""),
        "full_read_text": str(state.get("full_read_text") or ""),
    }
    try:
        target = _script_sync_cache_file(ep_dir, sid)
        target.parent.mkdir(parents=True, exist_ok=True)
        paths_mod.atomic_write(target, json.dumps(payload, ensure_ascii=False))
    except OSError:
        pass

def load_script_sync_snapshot(
    ep_dir: Path | str | None, sid: str, expected_meta: dict[str, Any] | None
) -> dict[str, Any] | None:
    """D172：加载并严格校验持久化的稿件同步快照（必须与 session.jsonl 末条非回滚 meta 逐项吻合）。"""
    if ep_dir is None or not sid or not isinstance(expected_meta, dict):
        return None
    cache_file = _script_sync_cache_file(ep_dir, sid)
    try:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    for key in ("path", "filename", "last_sync_sha", "full_read_sha", "stale"):
        if raw.get(key) != expected_meta.get(key):
            return None
    if not isinstance(raw.get("last_sync_text"), str) or not isinstance(raw.get("full_read_text"), str):
        return None
    return {
        "path": raw["path"],
        "filename": raw["filename"],
        "last_sync_sha": raw["last_sync_sha"],
        "last_sync_text": raw["last_sync_text"],
        "full_read_sha": raw["full_read_sha"],
        "full_read_text": raw["full_read_text"],
        "stale": bool(raw["stale"]),
    }

def doc_shas(docs: list[Any]) -> list[dict[str, str]]:
    """注入时记下每份文档的路径与正文 sha（N56）：恢复后 `_reinject_changed` 据此比对、重注入改过的。

    sha 的算法必须与 `_reinject_changed` 比对时一致（`doc.content` 的 UTF-8 sha256）。
    """
    import hashlib

    return [{"path": d.rel_path, "sha256": hashlib.sha256(d.content.encode("utf-8")).hexdigest()} for d in docs]
