"""会话日志 `data/episodes/<期>/session.jsonl` 的纯函数与期租约（Spec 9 §2.5、§2.8、§3.3、§4.2）。

选题会话（idea）的日志落在库级 `data/_idea/session.jsonl`（Spec 18 §3.1）：同一格式、同一租约，
`EpisodeLease` 管的是「日志目录」，不要求它是期目录（`acquire_idea_lease`）。

三条纪律：

1. **append-only**：已提交的整行一字不改；修复一律写成**追加记录**，由 `rebuild_messages`
   在重建时插回正确位置。截断只有两处：`truncate_torn_tail()`（末尾没换行的残行 = 未提交
   记录）；以及 `clear()`——`ava new --from-idea` 把 `_idea` 记录整段复制进新期**成功之后**、
   持租约把 `_idea/session.jsonl` 截为空文件（Spec 18 §3.2 d，2026-10-08 D42 修订注记）；
   以及 `move_session_to_trash()`——人在桌面端点「删除会话」并过确认框后，持租约把该 sid 的
   整行搬进 `_agent/session-trash/`、其余行逐字节写回（D45，2026-10-08）。
2. **按 sid 的多写者（D157，2026-11-03 修订）**：同一日志文件允许**多个**协议进程并发
   append（一期多会话后台并存，对齐 Pi / Codex「会话即并发单元」）。每条 append 在
   写期间对日志文件持短 `flock(LOCK_EX)`；追加用 `O_APPEND`，单行一次 `os.write` 循环写满，
   行不撕裂。同一 sid 至多一个活进程由 `_agent/live/<sid>.pid` presence 文件保证
   （`claim_sid` / `release_sid`）。`_idea` 建期迁移与 `/delete-session` 需要整文件快照 + 重写，
   另持 `_agent/session-admin.lock`（**不含**日志 fd，故协议进程 append 不受其阻塞）；
   delete 额外校验目标 sid 无 presence。
3. **零重依赖**：只用 stdlib（§5）。

记录格式见 §3.3：公共键 `k` / `sid` / `seq`（会话内单调，跨段连续）/ `ts`（UTC ISO）。
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = 1
LOG_NAME = "session.jsonl"
# shortcut: 与 compact.STATUS_CARD_KEY / FILE_SYNC_KEY / MODEL_HANDOFF_KEY / PREFIX 同字面量。本模块零重依赖，不 import compact；改键名时两处一起改。
_STATUS_CARD_KEY = "_ava_status_card"
_FILE_SYNC_KEY = "_ava_file_sync"
_MODEL_HANDOFF_KEY = "_ava_model_handoff"
_STATUS_CARD_PREFIX = "[状态卡]"
FIRST_USER_CHARS = 60
#: 选题会话的库级日志目录名（`data/_idea/`）。`_` 前缀：`_episode_name_problem` 禁止这样的期名，
#: 而且它在 `data/` 下、不在 `data/episodes/` 下，任何期枚举都够不着（Spec 18 §3.1 / R4）。
IDEA_DIR = "_idea"

# 无法判断归属时的保守取舍：坏行出现在目标会话的 `session_start` 之后 → 拒绝恢复。
_STATUS_OK = "ok"
_STATUS_CORRUPT = "corrupt"
_STATUS_SCHEMA_UNKNOWN = "schema_unknown"

# 修复用的两句话（§2.8 第 4 步，逐字）。
REPAIR_STARTED = "执行已开始、结果未知：会话在执行期间中断。若是 run_pipeline，请用 read_status 核实产物"
REPAIR_NOT_STARTED = "未执行：会话中断（人审未答复或尚未开始）"

_LEASES: dict[str, "EpisodeLease"] = {}
_LEASES_LOCK = threading.Lock()


class SessionLocked(RuntimeError):
    """同一期已被另一个进程持有（跨进程互斥）。"""


class SessionLogBroken(RuntimeError):
    """会话记录写盘失败：本回合按 error 停止，此后不再写盘（§2.5）。"""


class DataUnreachable(RuntimeError):
    """`data/` 不可达（盘没挂 / 悬空链接）：选题会话与期会话同一道闸，拒绝启动（Spec 18 §3.1）。"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def dumps(record: dict[str, Any]) -> bytes:
    """确定性序列化（§2.5）：sort_keys + ensure_ascii=False + 一个换行。"""
    return (json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def parse_lines(raw: bytes) -> tuple[list[tuple[int, dict[str, Any] | None]], int]:
    """切成带行号的条目（`None` = 无法解析的完整行）。返回 (entries, 残行字节数)。

    末尾没有换行的碎片是**未提交记录**：只忽略、不截断（截断要持锁，见 `truncate_torn_tail`）。
    坏行的**位置**很重要：它决定能否归属到某个会话（§2.8 第 2 步）。
    """
    text = raw.decode("utf-8", errors="replace")
    if not text:
        return [], 0
    complete, _, tail = text.rpartition("\n")
    torn = len(tail.encode("utf-8"))
    if not complete:
        return [], len(raw)
    entries: list[tuple[int, dict[str, Any] | None]] = []
    for index, line in enumerate(complete.split("\n")):
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            entries.append((index, None))
            continue
        entries.append((index, parsed if isinstance(parsed, dict) else None))
    return entries, torn


@dataclass(frozen=True)
class SessionSummary:
    """`--sessions` / `ready.other_sessions` 用的会话摘要。"""

    sid: str
    messages: int = 0
    assistants: int = 0
    last_activity: str = ""
    segments: int = 0
    first_user: str = ""   # 首条 user 消息（截 FIRST_USER_CHARS 字），会话列表的标题

    @property
    def resumable(self) -> bool:
        """「有实质对话」的唯一判据：含 ≥1 条 assistant 消息（§2.5）。"""
        return self.assistants > 0


@dataclass
class LoadedSession:
    sid: str
    records: list[dict[str, Any]] = field(default_factory=list)
    status: str = _STATUS_OK
    torn_tail_bytes: int = 0
    bad_line: bool = False

    @property
    def last_seq(self) -> int:
        return max((int(r.get("seq", 0)) for r in self.records), default=0)


def list_sessions(raw: bytes) -> list[SessionSummary]:
    """按 sid 聚合（记录可以交错：恢复较早会话时段尾追加）。末尾残行只忽略。"""
    entries, _torn = parse_lines(raw)
    order: list[str] = []
    counters: dict[str, dict[str, Any]] = {}
    for _index, record in entries:
        if record is None:
            continue
        sid = record.get("sid")
        if not isinstance(sid, str) or not sid:
            continue
        if sid not in counters:
            counters[sid] = {"messages": 0, "assistants": 0, "last": "", "segments": 0, "first_user": ""}
            order.append(sid)
        bucket = counters[sid]
        ts = str(record.get("ts") or "")
        if ts > bucket["last"]:
            bucket["last"] = ts
        kind = record.get("k")
        if kind == "msg":
            bucket["messages"] += 1
            message = record.get("message") or {}
            if message.get("role") == "assistant":
                bucket["assistants"] += 1
            elif (
                message.get("role") == "user"
                and record.get("origin") in (None, "user")
                and not message.get(_STATUS_CARD_KEY)
                and not message.get(_FILE_SYNC_KEY)
                and not message.get(_MODEL_HANDOFF_KEY)
                and not (
                    record.get("origin") is None
                    and str(message.get("content") or "").startswith(_STATUS_CARD_PREFIX + "\n")
                )
                and not bucket["first_user"]
            ):
                text = " ".join(str(message.get("content") or "").split())
                bucket["first_user"] = text[:FIRST_USER_CHARS]
        elif kind == "session_start":
            bucket["segments"] += 1
    return [
        SessionSummary(
            sid=sid,
            messages=counters[sid]["messages"],
            assistants=counters[sid]["assistants"],
            last_activity=counters[sid]["last"],
            segments=counters[sid]["segments"],
            first_user=counters[sid]["first_user"],
        )
        for sid in order
    ]


def split_by_sid(raw: bytes, sid: str) -> tuple[list[bytes], list[bytes]]:
    """日志整行按会话拆成 (属于 sid 的行, 其余行)，每行带回换行，各自保持原顺序（D45 / D58）。

    只看完整行（末尾不带换行的残行由调用方先截掉）；解析不了的坏行无法归属，一律算「其余」留在原处。
    回收站与选题建期迁移共用这一份拆法。
    """
    moved: list[bytes] = []
    kept: list[bytes] = []
    for line in raw.split(b"\n")[:-1] if raw else []:
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            record = None
        owner = record.get("sid") if isinstance(record, dict) else None
        (moved if owner == sid else kept).append(line + b"\n")
    return moved, kept


def move_session_to_trash(lease: "EpisodeLease", sid: str) -> tuple[int, Path]:
    """把会话 `sid` 的整行搬进 `<日志目录>/_agent/session-trash/`，其余行逐字节写回（D45）。

    D157：不再靠「整期排他租约」保证快照一致——调用方已在 `session_admin_lock` 内，且本函数
    会拒删仍有活进程的 sid（`sid_alive`，多会话下别的段可继续 append）。顺序：先截末尾残行 →
    回收站文件落盘成功 → 再原子替换日志。解析不了的坏行无法归属，一律留在原文件。
    **调用后租约即作废并关闭**（fd 仍指向被替换的旧文件）。返回（搬走的行数，回收站文件）。

    D66（红队发现 1）：两次写持 `_agent/session-trash.lock` 共用锁——否则 purge 可插进
    「回收站落盘」与「主日志替换」之间，段从两个位置同时消失且双向报成功（静默永失）。
    取锁顺序恒为「管理锁 → trash 锁」，无反向（purge 只取 trash 锁），无 AB-BA 面。
    """
    from pipeline.paths import atomic_write

    if sid_alive(lease.ep_dir, sid):
        raise SessionLocked(f"会话 {sid} 仍在运行")
    lease.truncate_torn_tail()
    moved, kept = split_by_sid(lease.read(), sid)
    if not moved:
        raise ValueError(f"会话 {sid} 不存在")
    trash_dir = lease.ep_dir / "_agent" / "session-trash"
    trash_dir.mkdir(parents=True, exist_ok=True)
    dest = trash_dir / f"{sid}.jsonl"
    if dest.exists():
        dest = trash_dir / f"{sid}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')}.jsonl"
    with _trash_lock(trash_dir.parent):
        atomic_write(dest, b"".join(moved))
        atomic_write(lease.path, b"".join(kept))
    lease.close()
    return len(moved), dest


@contextlib.contextmanager
def _trash_lock(agent_dir: Path) -> "Iterator[None]":
    """`_agent/session-trash.lock` 的 fcntl 文件锁（D66 §五.3）：move 与 purge 共用。

    不许用 `EpisodeLease.acquire` 当这把锁——它 `O_RDWR|O_CREAT` 会在没有主日志时
    创建主日志，直接打破 purge 的「主日志零接触」。锁文件落在 `_agent/` 而非
    `session-trash/` 内：不会被 `*.jsonl` 枚举、也不会被 purge 的后缀校验误纳。
    非阻塞：被占即 `SessionLocked`（调用方映射退出码 3，与期租约被占同码）。
    """
    agent_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(agent_dir / "session-trash.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise SessionLocked("回收站锁被占：另一个进程正在删除或彻底清空会话") from None
    try:
        yield
    finally:
        os.close(fd)


def purge_trash_file(trash_dir: Path | str, name: str) -> Path:
    """彻底删除回收站里的一段（D66，不可恢复）：持 `_trash_lock` 跨 `unlink`。**主日志零接触。**

    校验（§五.2）：主校验是 basename——拒分隔符、`..`、非 `.jsonl` 后缀（`unlink` 不跟随
    符号链接，「软链逃逸删外部文件」本不成立；resolve 是纵深：双侧 resolve 后父目录精确等值，
    软链指向回收站外 → 拒；`data/` 可以是符号链接，单侧 resolve 会误伤，故双侧都 resolve）。
    异常即退出码：`ValueError` → 2（参数非法）；`FileNotFoundError` → 1（不存在，如实报错，
    不幂等——重复删是 bug 信号）；`SessionLocked` → 3（锁被占）。
    """
    trash_dir = Path(trash_dir)
    if Path(name).name != name or name == ".." or not name.endswith(".jsonl"):
        raise ValueError(f"非法回收站文件名: {name!r}")
    target = trash_dir / name
    if not target.exists() and not target.is_symlink():
        raise FileNotFoundError(f"回收站里没有这个文件: {name}")
    with _trash_lock(trash_dir.parent):
        resolved = target.resolve()
        if resolved.parent != trash_dir.resolve():
            raise ValueError(f"目标路径越界：{resolved} 不在回收站 {trash_dir.resolve()} 内")
        target.unlink()
    return target


def restore_trash_file(lease: "EpisodeLease", name: str) -> tuple[str, int, Path]:
    """把回收站里的一段会话还原回主日志，再移除回收站文件（与 delete/purge 同取锁序：管理锁 → trash 锁）。

    - 使用追加写（`flock` + `os.write` + `fsync`），不替换主日志 inode，不干扰其他并发运行会话的追加句柄；
    - 若目标 `sid` 已存在于主日志（例如同名删后又手工合并过），自动分配新 16 位 `sid` 并复制标题，避免交错损坏；
    - 先落盘主日志成功再 `unlink` 回收站文件，崩溃零丢失。
    返回 `(还原后的 sid, 还原行数, 回收站路径)`。
    """
    import secrets

    trash_dir = lease.ep_dir / "_agent" / "session-trash"
    if Path(name).name != name or name == ".." or not name.endswith(".jsonl"):
        raise ValueError(f"非法回收站文件名: {name!r}")
    target = trash_dir / name
    if not target.exists() and not target.is_symlink():
        raise FileNotFoundError(f"回收站里没有这个文件: {name}")

    with _trash_lock(trash_dir.parent):
        resolved = target.resolve()
        if resolved.parent != trash_dir.resolve():
            raise ValueError(f"目标路径越界：{resolved} 不在回收站 {trash_dir.resolve()} 内")
        raw = target.read_bytes()
        entries, _torn = parse_lines(raw)
        summaries = list_sessions(raw)
        if not summaries:
            raise ValueError("回收站文件为空或无法解析，无法还原")

        raw_lines = raw.split(b"\n")
        sid_map: dict[str, str] = {}
        out_lines: list[bytes] = []

        # 残行清理、现有 sid 判重、追加落盘与 fsync 全部放在同一把文件写锁内原子完成，
        # 并核验 lease._fd 指向当前路径 inode，防止跨进程替换后写向已解链孤儿 inode。
        with lease._lock:
            try:
                fcntl.flock(lease._fd, fcntl.LOCK_EX)
            except OSError as exc:
                raise SessionLogBroken(f"会话记录取写锁失败: {exc}") from None
            try:
                try:
                    st_fd = os.fstat(lease._fd)
                    st_path = os.stat(lease.path)
                except OSError as exc:
                    raise SessionLogBroken(f"会话日志文件不可达: {exc}") from None
                if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
                    raise SessionLogBroken("会话日志文件已被其他操作替换，请重试还原")

                cur_raw = lease.read()
                existing_sids = {s.sid for s in list_sessions(cur_raw)}
                for s in summaries:
                    if s.sid in existing_sids or sid_alive(lease.ep_dir, s.sid):
                        new_sid = secrets.token_hex(8)
                        while new_sid in existing_sids or new_sid in sid_map.values():
                            new_sid = secrets.token_hex(8)
                        sid_map[s.sid] = new_sid
                    else:
                        sid_map[s.sid] = s.sid

                for idx, rec in entries:
                    if rec is None:
                        continue
                    orig_sid = rec.get("sid")
                    if isinstance(orig_sid, str) and orig_sid in sid_map and sid_map[orig_sid] != orig_sid:
                        rec_copy = dict(rec)
                        rec_copy["sid"] = sid_map[orig_sid]
                        out_lines.append(dumps(rec_copy))
                    else:
                        out_lines.append(raw_lines[idx] + b"\n")

                if not out_lines:
                    raise ValueError("回收站文件没有可还原的记录")

                payload = b"".join(out_lines)
                cut = st_fd.st_size
                if cur_raw and not cur_raw.endswith(b"\n"):
                    cut = cur_raw.rfind(b"\n") + 1
                    try:
                        os.ftruncate(lease._fd, cut)
                    except OSError as exc:
                        raise SessionLogBroken(f"清理会话末尾残行失败: {exc}") from None

                try:
                    written = 0
                    while written < len(payload):
                        n = os.write(lease._fd, payload[written:])
                        if n <= 0:
                            raise OSError(errno.EIO, "os.write returned 0")
                        written += n
                    try:
                        os.fsync(lease._fd)
                    except OSError as exc:
                        _unsupported = (
                            errno.EINVAL,
                            errno.ENOTSUP,
                            getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
                        )
                        if exc.errno not in _unsupported:
                            raise
                except OSError as exc:
                    try:
                        os.ftruncate(lease._fd, cut)
                    except OSError:
                        pass
                    raise SessionLogBroken(f"还原会话写入落盘失败: {exc}") from None
            finally:
                try:
                    fcntl.flock(lease._fd, fcntl.LOCK_UN)
                except OSError:
                    pass

        # 若 sid 因冲突换了新号，顺带把标题与会话模型设置复制过去，界面与模型不断档
        for orig_sid, new_sid in sid_map.items():
            if orig_sid != new_sid:
                try:
                    from pipeline.agent import session_titles

                    titles = session_titles.load(lease.ep_dir)
                    entry = titles.get(orig_sid)
                    if entry and entry.get("title"):
                        src = str(entry.get("source") or "custom")
                        if src not in ("generated", "custom"):
                            src = "custom"
                        session_titles.write(lease.ep_dir, new_sid, str(entry["title"]), src)
                except Exception:
                    pass
                try:
                    from pipeline.agent import model_switch

                    model_switch.copy_entry(lease.ep_dir, lease.ep_dir, orig_sid, dst_sid=new_sid)
                except Exception:
                    pass

        target.unlink()

    restored_sid = sid_map[summaries[-1].sid]
    return restored_sid, len(out_lines), target


def load_session(raw: bytes, sid: str) -> LoadedSession:
    """取某个会话的记录（文件序）。坏行归属判断见 §2.8 第 2 步。"""
    entries, torn = parse_lines(raw)
    mine: list[dict[str, Any]] = []
    start_index: int | None = None
    for index, record in entries:
        if record is None or record.get("sid") != sid:
            continue
        if record.get("k") == "session_start":
            if start_index is None:
                start_index = index
            if record.get("schema") != SCHEMA:
                return LoadedSession(sid, mine, _STATUS_SCHEMA_UNKNOWN, torn, True)
        mine.append(record)
    # 每行都带 sid，坏行无法归属：它出现在目标会话的 session_start **之后**就保守拒恢；
    # 全在它之前时视为别的会话的残骸，正常恢复（§2.8 第 2 步）。
    bad_after_start = start_index is not None and any(
        record is None and index > start_index for index, record in entries
    )
    bad_anywhere = any(record is None for _index, record in entries)
    return LoadedSession(
        sid, mine, _STATUS_CORRUPT if bad_after_start else _STATUS_OK, torn, bad_anywhere
    )


def _assistant_index(records: list[dict[str, Any]]) -> dict[str, int]:
    """tool_call_id → 它所属 assistant 记录的位置（只认同一会话的记录序）。"""
    owner: dict[str, int] = {}
    for index, record in enumerate(records):
        if record.get("k") != "msg":
            continue
        message = record.get("message") or {}
        for call in message.get("tool_calls") or []:
            owner[str(call.get("id"))] = index
    return owner


def find_tool_exchange(
    records: list[dict[str, Any]], call_id: str
) -> tuple[str, dict[str, Any], dict[str, Any]] | str:
    """D82：按 tool_call_id 找配对 → (工具名, 调用参数, 结果记录)；不成立返回原因（纯函数，不改写日志）。

    只数 `k == "msg"` 的记录（与 `_assistant_index` 同口径）：压缩事件的 `tail` 是同一批消息的副本，
    数进去的话压缩过的会话里任何调用都「出现两次」（红队 R-12）。要求**恰好**一个调用与一个结果。
    """
    calls: list[tuple[str, dict[str, Any]]] = []
    results: list[dict[str, Any]] = []
    for record in records:
        if record.get("k") != "msg":
            continue
        message = record.get("message") or {}
        for call in message.get("tool_calls") or []:
            if str((call or {}).get("id")) == call_id:
                fn = (call or {}).get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except (TypeError, ValueError):
                    args = {}
                calls.append((str(fn.get("name") or ""), args if isinstance(args, dict) else {}))
        if message.get("role") == "tool" and str(message.get("tool_call_id")) == call_id:
            results.append(record)
    if len(calls) != 1:
        return f"会话日志里 {call_id} 的调用有 {len(calls)} 个（要恰好一个）"
    if len(results) != 1:
        return f"会话日志里 {call_id} 的结果有 {len(results)} 个（要恰好一个）"
    return calls[0][0], calls[0][1], results[0]


def _last_compaction(records: list[dict[str, Any]]) -> int:
    """最后一个压缩事件的位置（D62）；没有为 -1。"""
    return max((i for i, r in enumerate(records) if r.get("k") == "compaction"), default=-1)


def plan_repairs(session: LoadedSession) -> list[dict[str, Any]]:
    """崩溃恢复要追加的记录（§2.8 第 4–6 步）。返回的记录**不含** sid/seq/ts，由租约补。

    已提交的整行一字不改——修复全部是追加，由 `rebuild_messages` 插回正确位置。
    D62：工具结果的修复只看最后一次压缩**之后**的 assistant——之前的要么已被压进摘要
    （补了也插不回去），要么随压缩事件的 tail 原样保留（压缩只在全部闭环时发生，不缺结果）。
    """
    records = session.records
    repairs: list[dict[str, Any]] = []
    compacted_at = _last_compaction(records)

    owner = _assistant_index(records)
    started = {
        str(r.get("tool_call_id"))
        for r in records
        if r.get("k") == "tool_exec_started"
    }
    satisfied: dict[str, bool] = {}
    for record in records:
        if record.get("k") != "msg":
            continue
        message = record.get("message") or {}
        if message.get("role") != "tool":
            continue
        satisfied[str(message.get("tool_call_id"))] = True
    # 已追加过的修复同样算「已有结果」（Spec 18 §3.2 第 6 条，人 2026-10-08 裁决 (A)）：
    # 不认它，同一段每恢复一次就再补一份，重建出两条同 tool_call_id 的 tool 消息（API 直接 400）。
    # id 级口径：同 session 内 tool_call_id 复用属病态历史，不在本修复范围。
    for record in records:
        if record.get("k") == "repair_tool_results":
            for item in record.get("results") or []:
                satisfied[str(item.get("tool_call_id"))] = True

    for index, record in enumerate(records):
        if record.get("k") != "msg" or index < compacted_at:
            continue
        message = record.get("message") or {}
        calls = message.get("tool_calls") or []
        if not calls:
            continue
        missing = [str(c.get("id")) for c in calls if not satisfied.get(str(c.get("id")))]
        if not missing:
            continue
        repairs.append({
            "k": "repair_tool_results",
            "after_seq": int(record.get("seq", 0)),
            "results": [
                {
                    "tool_call_id": cid,
                    "content": json.dumps(
                        {"ok": False, "error": REPAIR_STARTED if cid in started else REPAIR_NOT_STARTED},
                        ensure_ascii=False,
                    ),
                }
                for cid in missing
            ],
        })

    opened = {str(r.get("request_id")) for r in records if r.get("k") == "request_opened"}
    closed = {str(r.get("request_id")) for r in records if r.get("k") == "request_closed"}
    for request_id in sorted(opened - closed):
        repairs.append({
            "k": "request_closed",
            "request_id": request_id,
            "reason": "voided",
            "decision": None,
            "channel": None,
            "latency_s": None,
            "cause": "session_ended",
        })

    ended = {str(r.get("turn_id")) for r in records if r.get("k") == "turn_end"}
    started_turns: list[str] = []
    rolled_back = {str(r.get("turn_id")) for r in records if r.get("k") == "turn_rollback"}
    for record in records:
        if record.get("k") == "turn_start":
            turn_id = str(record.get("turn_id"))
            if turn_id in ended or turn_id in rolled_back or turn_id in started_turns:
                continue
            started_turns.append(turn_id)
    for turn_id in started_turns:
        repairs.append({
            "k": "turn_end",
            "turn_id": turn_id,
            "stopped": "crashed",
            "recovered": True,
            "llm_calls": 0, "tool_calls": 0, "tool_executions": 0,
            "duplicates_rejected": 0, "checkpoints": 0,
            "wrapup": "none", "duration_s": 0.0, "prompt_chars": 0,
        })
        repairs.append({
            "k": "msg",
            "turn_id": turn_id,
            "origin": "recovery_note",
            "message": {
                "role": "user",
                "content": (
                    "[恢复] 上一次会话在这轮中途结束（进程被杀或断电）。这一轮没有收尾总结，"
                    "它的工具结果只保留了已写进会话的部分；产物与审批状态不受影响，"
                    "需要的话用 read_status 核实后再继续。"
                ),
            },
        })
    return repairs


def _copy(message: Any) -> Any:
    return json.loads(json.dumps(message, ensure_ascii=False))


def _stamp_legacy_status_card(message: Any, *, origin: str | None = None) -> Any:
    """旧日志没有内部键：injection 卡、以及压缩尾部里带换行的卡，补上键。"""
    if not isinstance(message, dict) or message.get(_STATUS_CARD_KEY):
        return message
    content = str(message.get("content") or "")
    if origin == "injection" and content.startswith(_STATUS_CARD_PREFIX):
        message[_STATUS_CARD_KEY] = True
    elif origin is None and message.get("role") == "user" and content.startswith(_STATUS_CARD_PREFIX + "\n"):
        message[_STATUS_CARD_KEY] = True
    return message


def rebuild_messages(session: LoadedSession) -> list[dict[str, Any]]:
    """按记录重建 `messages[1:]`（不含 system）：丢弃回滚回合，按 after_seq 插回修复结果。

    D62 压缩投影：遇到 `compaction` 事件，此前重建的全部丢掉，换成事件里的摘要 +（一次性重注入卡）+ 保留尾部
    （事件自带两者的完整消息，不靠序号对位）；此前的修复锚点随之失效，跳过。
    """
    rolled_back = {str(r.get("turn_id")) for r in session.records if r.get("k") == "turn_rollback"}
    rebuilt: list[dict[str, Any]] = []
    positions: dict[int, int] = {}   # seq → rebuilt 下标
    for record in session.records:
        kind = record.get("k")
        if kind == "msg":
            if str(record.get("turn_id")) in rolled_back:
                continue
            if (record.get("message") or {}).get("role") == "system":
                # 首轮落盘的 system（常驻层）不重建：调用方会按**当前**文件现建 messages[0]。
                continue
            positions[int(record.get("seq", 0))] = len(rebuilt)
            rebuilt.append(_stamp_legacy_status_card(
                _copy(record.get("message")), origin=str(record.get("origin") or "") or None,
            ))
        elif kind == "compaction":
            card = [_stamp_legacy_status_card(_copy(record["card"]))] if record.get("card") else []
            rebuilt = [
                _copy(record.get("summary")),
                *card,
                *(_stamp_legacy_status_card(_copy(m)) for m in record.get("tail") or []),
            ]
            positions = {}
    # 修复结果插在所属 assistant 之后、其已有 tool 消息之后（§2.8 第 4 步）
    for record in session.records:
        if record.get("k") != "repair_tool_results":
            continue
        anchor = positions.get(int(record.get("after_seq", 0)))
        if anchor is None:
            continue
        cursor = anchor + 1
        while cursor < len(rebuilt) and rebuilt[cursor].get("role") == "tool":
            cursor += 1
        for offset, item in enumerate(record.get("results") or []):
            rebuilt.insert(cursor + offset, {
                "role": "tool",
                "tool_call_id": str(item.get("tool_call_id")),
                "content": str(item.get("content", "")),
            })
        positions = {seq: (index + len(record.get("results") or []) if index > anchor else index)
                     for seq, index in positions.items()}
    return rebuilt


def last_context_reading(session: LoadedSession) -> tuple[int | None, int | None]:
    """恢复时带回的上下文读数（D64）：最后一个**测到过**读数的 `turn_end` 的 `(prompt_tokens, prompt_chars)`。

    继续会话后新回合跑完之前，桌面端会话头原本是空的；这里把上次测得的值带回去，标「上次」显示。
    跳过：回滚回合（它的消息已不在重建的历史里，读数偏大）；两项都没有的 `turn_end`
    （崩溃修复补写的、度数前就失败的）——取不到不等于是 0，往前找上一次真测到的。
    `prompt_chars` 为 0 视同没有：D41 的缺省值，不是测出来的空上下文。
    """
    def count(v: Any, *, positive: bool = False) -> int | None:
        if isinstance(v, bool) or not isinstance(v, int) or v < (1 if positive else 0):
            return None
        return v

    rolled_back = {str(r.get("turn_id")) for r in session.records if r.get("k") == "turn_rollback"}
    out: tuple[int | None, int | None] = (None, None)
    for record in session.records:
        if record.get("k") != "turn_end" or str(record.get("turn_id")) in rolled_back:
            continue
        reading = (count(record.get("prompt_tokens")), count(record.get("prompt_chars"), positive=True))
        if reading != (None, None):
            out = reading
    return out


def last_script_sync_meta(session: LoadedSession) -> dict[str, Any] | None:
    """D172：恢复时带回最后一条有效（非回滚）的稿件同步元数据（来自 `turn_end` 或 `compaction`）。"""
    rolled_back = {str(r.get("turn_id")) for r in session.records if r.get("k") == "turn_rollback"}
    out: dict[str, Any] | None = None
    for record in session.records:
        kind = record.get("k")
        if kind == "turn_end":
            if str(record.get("turn_id")) in rolled_back:
                continue
        elif kind != "compaction":
            continue
        meta = record.get("script_sync_meta")
        if isinstance(meta, dict) and isinstance(meta.get("path"), str) and isinstance(meta.get("last_sync_sha"), str):
            out = {
                "path": meta["path"],
                "filename": str(meta.get("filename") or ""),
                "last_sync_sha": meta["last_sync_sha"],
                "full_read_sha": str(meta.get("full_read_sha") or ""),
                "stale": bool(meta.get("stale")),
            }
    return out


def last_model(session: LoadedSession) -> str | None:
    """D106：恢复时带回最后一条有效（非回滚）`turn_end` 记录的模型名，供中途换模型检测交接边界。"""
    rolled_back = {
        str(r["turn_id"])
        for r in session.records
        if r.get("k") == "turn_rollback" and r.get("turn_id") is not None
    }
    out: str | None = None
    for record in session.records:
        if record.get("k") != "turn_end":
            continue
        turn_id = record.get("turn_id")
        if turn_id is not None and str(turn_id) in rolled_back:
            continue
        model = record.get("model")
        if isinstance(model, str) and model.strip():
            out = model.strip()
    return out


def resume_target(
    summaries: list[SessionSummary], prefix: str | None = None
) -> tuple[SessionSummary | None, list[SessionSummary]]:
    """`--continue` 的选择规则（§2.5）。

    - 无前缀：取「最后活动时间最新、且含 ≥1 条 assistant 消息」的会话；没有就返回 None；
    - 有前缀：只在 sid 前缀命中里选；命中多个 → 返回全部候选（调用方列出来并退出 2）。
      显式指定不受「必须有 assistant 消息」限制（用户知道自己要哪个）。
    """
    if prefix:
        hits = [s for s in summaries if s.sid.startswith(prefix)]
        if len(hits) > 1:
            return None, hits
        return (hits[0] if hits else None), []
    resumable = [s for s in summaries if s.resumable]
    if not resumable:
        return None, []
    return max(resumable, key=lambda s: s.last_activity), []


class EpisodeLease:
    """期日志句柄（D157 起不再是整期排他锁）：进程持有 fd + append 短锁，`os.write` 循环写满。

    每进程每期至多一个实例（`acquire` 内部查表）；同进程再要同一个期，拿到的是**同一个对象**。
    D157 起 `acquire` **不再** `flock(LOCK_EX|LOCK_NB)` 占整期——真正的排他边界是
    `claim_sid`（同一 sid 至多一个活进程）与 `session_admin_lock`（迁移/删除时整文件重写）。
    多进程并发 append 时行不撕裂靠「`O_APPEND` + 单行写循环 + 写期间短 `flock`」。
    """

    def __init__(self, ep_dir: Path, fd: int) -> None:
        self.ep_dir = ep_dir
        self.path = ep_dir / LOG_NAME
        self._fd = fd
        self._closed = False
        self._lock = threading.Lock()
        self.sid: str | None = None
        self.seq = 0

    @classmethod
    def acquire_with_status(cls, ep_dir: Path | str) -> tuple["EpisodeLease", bool]:
        """原子获取期日志句柄，返回 `(lease, created)`（`created=True` 表示本调用新建）。"""
        resolved = Path(ep_dir).resolve()
        key = str(resolved)
        with _LEASES_LOCK:
            existing = _LEASES.get(key)
            if existing is not None and not existing._closed and existing._fd >= 0:
                return existing, False
            if not resolved.is_dir():
                raise SessionLogBroken(f"期目录不存在，拒绝建目录与写会话记录: {resolved}")
            fd = os.open(str(resolved / LOG_NAME), os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o644)
            lease = cls(resolved, fd)
            _LEASES[key] = lease
            return lease, True

    @classmethod
    def acquire(cls, ep_dir: Path | str) -> "EpisodeLease":
        return cls.acquire_with_status(ep_dir)[0]

    @classmethod
    def is_cached(cls, ep_dir: Path | str) -> bool:
        """当前进程是否已持有该目录的活单例句柄（用于借用方避免误关宿主租约）。"""
        key = str(Path(ep_dir).resolve())
        with _LEASES_LOCK:
            existing = _LEASES.get(key)
            return existing is not None and not existing._closed and existing._fd >= 0

    @classmethod
    def _reset_for_testing(cls) -> None:
        with _LEASES_LOCK:
            leases = list(_LEASES.values())
            _LEASES.clear()
        for lease in leases:
            lease.close()

    def _same_inode_unlocked(self) -> bool:
        if self._closed or self._fd < 0:
            return False
        try:
            fd_st = os.fstat(self._fd)
            path_st = os.stat(self.path)
            return fd_st.st_dev == path_st.st_dev and fd_st.st_ino == path_st.st_ino
        except OSError:
            return False

    def _refresh_fd_unlocked(self) -> None:
        """若磁盘文件已换 inode（如外部 atomic_write 删会话），重开至最新文件；已关闭租约严禁复活。"""
        if self._closed or self._fd < 0:
            raise OSError(errno.EBADF, "租约已关闭")
        if self._same_inode_unlocked():
            return
        new_fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o644)
        old_fd = self._fd
        self._fd = new_fd
        if old_fd >= 0:
            try:
                os.close(old_fd)
            except OSError:
                pass

    def begin(self, sid: str, *, resumed_from_seq: int = 0) -> None:
        """登记本进程当前会话的 sid；`seq` 跨段连续（恢复时从上一段的末号续）。"""
        self.sid = sid
        self.seq = resumed_from_seq

    def read(self) -> bytes:
        try:
            with open(self.path, "rb") as handle:
                return handle.read()
        except OSError:
            return b""

    def append(self, record: dict[str, Any]) -> None:
        """补 sid/seq/ts 后整行写出。失败抛 `SessionLogBroken`（绝不静默吞掉）。"""
        payload = dict(record)
        payload.setdefault("sid", self.sid)
        if "seq" not in payload:
            self.seq += 1
            payload["seq"] = self.seq
        else:
            self.seq = max(self.seq, int(payload["seq"]))
        payload.setdefault("ts", _now_iso())
        line = dumps(payload)
        with self._lock:
            # D157：多进程并发 append——写前校验 inode 防止写进外部 atomic_write 替换后的孤立 fd
            for _ in range(3):
                try:
                    self._refresh_fd_unlocked()
                    fcntl.flock(self._fd, fcntl.LOCK_EX)
                except OSError as exc:
                    raise SessionLogBroken(f"会话记录取写锁失败: {exc}") from None
                if self._same_inode_unlocked():
                    break
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            else:
                try:
                    self._refresh_fd_unlocked()
                    fcntl.flock(self._fd, fcntl.LOCK_EX)
                except OSError as exc:
                    raise SessionLogBroken(f"会话记录取写锁失败: {exc}") from None
            try:
                written = 0
                while written < len(line):
                    try:
                        written += os.write(self._fd, line[written:])
                    except OSError as exc:
                        raise SessionLogBroken(f"会话记录写入失败: {exc}") from None
                try:
                    os.fsync(self._fd)
                except OSError:
                    pass
            finally:
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
                except OSError:
                    pass

    def close(self) -> None:
        """注销并释放（§2.6：登记的生命期就是上下文管理器的范围）；幂等且不可逆，杜绝双重 os.close 与复活。"""
        with _LEASES_LOCK:
            self._closed = True
            if _LEASES.get(str(self.ep_dir)) is self:
                _LEASES.pop(str(self.ep_dir), None)
        with self._lock:
            self._closed = True
            fd = self._fd
            if fd < 0:
                return
            self._fd = -1
            try:
                os.close(fd)
            except OSError:
                pass

    def clear(self) -> None:
        """把整个日志截为空文件（第二个截断点，Spec 18 §3.2 d）：只用于 `_idea`，且只在
        整段复制进新期**成功之后**、持租约时调用。失败照抛 `OSError`，由调用方如实报错。"""
        with self._lock:
            self._refresh_fd_unlocked()
            os.ftruncate(self._fd, 0)
            os.fsync(self._fd)

    def truncate_torn_tail(self) -> int:
        """截断末尾残行（只在持锁后调用；另一处截断见 `clear`）。返回被丢弃的字节数。"""
        with self._lock:
            self._refresh_fd_unlocked()
            raw = self.read()
            if not raw or raw.endswith(b"\n"):
                return 0
            cut = raw.rfind(b"\n") + 1
            os.ftruncate(self._fd, cut)
            try:
                os.fsync(self._fd)
            except OSError:
                pass
            return len(raw) - cut


# ---------------------------------------------------------------------------
# D157：同一 sid 至多一个活进程的 presence 锁（_agent/live/<sid>.pid）与整文件管理锁
# ---------------------------------------------------------------------------

_LIVE_DIR_NAME = "live"


def _live_dir(log_dir: Path | str) -> Path:
    return Path(log_dir).resolve() / "_agent" / _LIVE_DIR_NAME


def _pid_alive(path: Path) -> bool:
    """presence 文件里的 pid 仍是活进程：内容非法、进程不在、或进程不是 python 协议进程都按「非活」。

    `os.kill(pid, 0)` 只证存在，不证是这个会话——pid 可能已被别的进程复用，所以同时校验
    `/proc` 不可得时回退 `ps -p <pid> -o comm=` 匹配 python；都拿不到时保守按「活」处理（不删）。
    """
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        import subprocess

        comm = subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True, timeout=5).stdout.strip()
        return "python" in comm.lower()
    except Exception:
        return True  # 拿不到进程名时保守按「活」：宁可挡一次删除，不误删活会话


def _is_idea_log_dir(log_dir: Path | str) -> bool:
    """判定日志目录是否为库级选题目录 `data/_idea`（兼容软链 `_idea`，不误判 `episodes/_idea`）。"""
    p = Path(log_dir)
    try:
        from pipeline import paths

        if p.resolve() == (paths.ROOT / "data" / IDEA_DIR).resolve():
            return True
    except Exception:
        pass
    return p.name == IDEA_DIR and p.absolute().parent.name != "episodes"


def claim_sid(log_dir: Path | str, sid: str) -> Path:
    """登记 sid 的活进程 presence：`_agent/live/<sid>.pid` 写本进程 pid；已有活 presence → `SessionLocked`。

    返回写下的文件路径，进程退出前必须 `release_sid`（否则残留；`sid_alive` 会按 pid 判活，
    死了的 pid 文件不挡——但 pid 复用期可能造成一次误报，仍要尽释放）。
    """
    live_dir = _live_dir(log_dir)
    try:
        live_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SessionLogBroken(f"无法建立会话 presence 目录 {live_dir}: {exc}") from None
    path = live_dir / f"{sid}.pid"
    if path.exists() and _pid_alive(path):
        label = "另一个选题会话进行中" if _is_idea_log_dir(log_dir) else "另一个会话进程进行中"
        raise SessionLocked(f"{label}（会话 {sid[:8]}… 仍在另一个进程里运行）")
    try:
        path.write_text(str(os.getpid()), encoding="utf-8")
    except OSError as exc:
        raise SessionLogBroken(f"会话 presence 写入失败: {exc}") from None
    return path


def release_sid(log_dir: Path | str, sid: str) -> None:
    try:
        (_live_dir(log_dir) / f"{sid}.pid").unlink()
    except OSError:
        pass


def sid_alive(log_dir: Path | str, sid: str) -> bool:
    """该 sid 是否有一个判活进程（delete 用；含 pid 复用校验）"""
    return _pid_alive(_live_dir(log_dir) / f"{sid}.pid")


@contextlib.contextmanager
def session_admin_lock(log_dir: Path | str) -> "Iterator[None]":
    """整文件快照/重写（`_idea` 迁移、`/delete-session`）的管理锁 `_agent/session-admin.lock`。

    **不含**日志 fd，因此不阻塞协议进程的 append；调用方在用本锁读完 + `atomic_write` 重写期间，
    别的 append 照旧进行——这就要求调用方只对**非活** sid 做整文件重写（delete 已查 `sid_alive`，
    迁移只动 `_idea` 且取锁前先确认选题会话不在跑）。
    """
    agent_dir = Path(log_dir).resolve() / "_agent"
    try:
        agent_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SessionLogBroken(f"无法建立管理锁目录 {agent_dir}: {exc}") from None
    fd = os.open(str(agent_dir / "session-admin.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SessionLocked("另一个会话管理操作进行中") from None
        yield
    finally:
        os.close(fd)


def acquire_idea_lease_with_status(root: Path) -> tuple[EpisodeLease, bool]:
    """原子获取选题会话库级租约并返回 `(lease, created)`（同 `_LEASES_LOCK` 临界区，杜绝 owns_lease 竞态）。"""
    data = Path(root) / "data"
    if not data.is_dir():
        raise DataUnreachable(f"data/ 不可达：{data}")
    log_dir = data / IDEA_DIR
    try:
        log_dir.mkdir(exist_ok=True)
    except OSError as exc:
        raise SessionLogBroken(f"无法建立选题会话记录目录 {log_dir}: {exc}") from None
    try:
        return EpisodeLease.acquire_with_status(log_dir)
    except SessionLocked:
        raise SessionLocked(
            f"另一个选题会话进行中（{log_dir / LOG_NAME} 被另一个进程持有），请先退出它"
        ) from None


def acquire_idea_lease(root: Path) -> EpisodeLease:
    """取选题会话的库级租约（Spec 18 §3.1「启动与降级路径」，终端与协议同口径）。

    - `data/` 不可达 → `DataUnreachable`（与期会话同闸；**绝不**创建 `data/`）；
    - `data/` 可达而 `_idea/` 不存在 → 由这里创建（先例：`log_approval_decision` 自建 `_agent/`）；
    - 建不了目录 / 拿不到锁 → 抛出，调用方**必须**报错退出：选题会话不许静默退回「退出即丢」。
    """
    return acquire_idea_lease_with_status(root)[0]


def read_log(ep_dir: Path | str) -> bytes:
    """未持锁时的只读入口（启动提示、`--sessions`）：只忽略残行，绝不截断。"""
    try:
        with open(Path(ep_dir).resolve() / LOG_NAME, "rb") as handle:
            return handle.read()
    except OSError:
        return b""
