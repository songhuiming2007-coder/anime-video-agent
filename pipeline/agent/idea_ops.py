"""选题会话立项、模板生成、空期补迁与原地转正核心事务。

解耦「新建期目录」与「迁入选题会话」：
1. `render_initial_topic_template`：与 `docs/runbook/01-topic.md` 对齐的标准 frontmatter 模板；
2. `migrate_idea_to_episode`：原子迁移 `_idea` 指定会话段到尚无 `session.jsonl` 的合法期目录，
   同时支持外部补迁（`self_sid=None`）与活会话原地转正（`self_sid=<当前 sid>` 豁免自锁）；
3. `attach_idea_cli`：`ava attach-idea <期名> [--sid=<16位会话号>]` 命令行入口；
4. `tool_create_episode`：供 `create_episode` 一等工具调用，创建普通期并原地返回建期结果。
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Any, Callable

from pipeline import paths
from pipeline import project as project_mod
from pipeline.agent.session_log import (
    DataUnreachable,
    EpisodeLease,
    IDEA_DIR,
    LOG_NAME,
    SessionLocked,
    SessionLogBroken,
    acquire_idea_lease_with_status,
    list_sessions,
    load_session,
    resume_target,
    session_admin_lock,
    sid_alive,
    split_by_sid,
)

# 与 `cli.py` 一致的退出码与机器可读标注
RC_IDEA_BUSY = 3
RC_MIGRATE_FAILED = 4
RC_CLEAR_FAILED = 5

FROM_IDEA_MARKER = "[from-idea] migrated={migrated} sid={sid} messages={messages}"
SESSION_ID_RE = re.compile(r"^[0-9a-f]{16}$")


def render_initial_topic_template(ep_name: str) -> str:
    """生成对齐 `docs/runbook/01-topic.md` 的初始 `01-topic.md` 模板。

    保留 `# {ep_name} 选题配置` 标题行以兼容历史断言；`类型:` 置空以触发 C10-R3「01 未填完」判断。
    """
    return (
        "---\n"
        "番:\n"
        "类型:\n"
        "模式:\n"
        "张力:\n"
        "锚点:\n"
        "封面集:\n"
        "时长目标: 不限\n"
        "配音:\n"
        "语体:\n"
        "---\n\n"
        f"# {ep_name} 选题配置\n"
    )


def write_new_log_atomic(dest: Path, raw: bytes) -> None:
    """整段落盘到目标期的 `session.jsonl`：随机唯一临时文件 + fsync + `os.link` 原子新建，绝不覆盖既有日志。"""
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(f"{dest} 已存在，拒绝覆盖")
    tmp = dest.with_name(f".{dest.name}.from-idea.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        try:
            view = memoryview(raw)
            written = 0
            while written < len(raw):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp, dest)
        except OSError as exc:
            if exc.errno in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV):
                if dest.exists() or dest.is_symlink():
                    raise FileExistsError(f"{dest} 已存在，拒绝覆盖") from None
                os.replace(tmp, dest)
                return
            raise
        tmp.unlink(missing_ok=True)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def live_idea_sids(idea_dir: Path, *, exclude_sid: str | None = None) -> list[str]:
    """返回 `data/_idea/_agent/live/` 中仍在运行的会话号列表（可排除当前原地转正的 `exclude_sid`）。"""
    live_dir = idea_dir / "_agent" / "live"
    if not live_dir.is_dir():
        return []
    out: list[str] = []
    try:
        for p in sorted(live_dir.glob("*.pid")):
            sid = p.stem
            if exclude_sid is not None and sid == exclude_sid:
                continue
            if sid_alive(idea_dir, sid):
                out.append(sid)
    except OSError:
        pass
    return out


def validate_new_episode_target(ep_name: str, *, root: Path | None = None) -> tuple[Path | None, str | None]:
    """校验新建普通期的前置条件（data 可达、期名合规、目录尚不存在），不写盘。"""
    base = Path(root) if root is not None else paths.ROOT
    data = base / "data"
    try:
        paths.require_data_at(data)
    except SystemExit as exc:
        return None, (exc.code if isinstance(exc.code, str) else str(exc))
    ep_root = data / "episodes"
    if not ep_root.is_dir():
        return None, f"FAIL {ep_root} 不存在：先跑 ./pipeline/preflight.sh --init"
    problem = project_mod.episode_name_problem(ep_name)
    if problem is not None:
        return None, f"期名不合规：{problem}"
    target_dir = ep_root / ep_name
    if target_dir.exists() or target_dir.is_symlink():
        return None, f"期目录已存在：{target_dir.name}，拒绝覆盖"
    return target_dir, None


def create_episode_dir_only(ep_name: str, *, root: Path | None = None) -> tuple[Path | None, str | None]:
    """创建普通期目录与初始 `01-topic.md` 模板（原子写入，写模板失败回滚空目录）。"""
    target_dir, err = validate_new_episode_target(ep_name, root=root)
    if err is not None or target_dir is None:
        return None, err
    parent = target_dir.parent
    created = False
    topic_file = target_dir / project_mod.TOPIC_FILE
    try:
        target_dir.mkdir(parents=False, exist_ok=False)
        created = True
        if target_dir.resolve().parent != parent.resolve():
            target_dir.rmdir()
            return None, f"期目录会落在 {parent} 之外，已删除：{target_dir}"
        paths.atomic_write(topic_file, render_initial_topic_template(ep_name))
    except OSError as exc:
        if created:
            with contextlib.suppress(OSError):
                topic_file.unlink(missing_ok=True)
                target_dir.rmdir()
        return None, f"创建期目录失败：{exc}"
    return target_dir, None


def migrate_idea_to_episode(
    target_dir: Path,
    sid: str | None = None,
    *,
    root: Path | None = None,
    self_sid: str | None = None,
    require_resumable: bool = True,
    strict_sid: bool = False,
    conflict_rc: int = 2,
    lease: EpisodeLease | None = None,
    before_clear: Callable[[str, int], None] | None = None,
) -> dict[str, Any]:
    """把 `_idea` 的一段选题会话原子迁入尚无 `session.jsonl` 的合法期目录。

    - 外部补迁（`self_sid=None`）：任一 `_idea` 活会话存在都拒迁（`rc=3`），默认只迁可恢复段。
    - 原地转正（`self_sid=<当前会话号>`）：豁免自身活锁，仅在存在**其他** `_idea` 活会话时拒迁；
      `require_resumable=False` 允许首回合即转正（当前回合已落盘但尚未完成首轮 `turn_end`）。
    - 固定锁序：`session_admin_lock(idea_dir)` → `session_admin_lock(target)`，杜绝 TOCTOU 覆盖活期日志。
    - `before_clear(chosen_sid, last_seq)` 在写妥目标日志后、清理 `_idea` 前于双锁临界区内执行（用于原地转正
      先拿妥新期 lease + presence）；若回调抛错则删除刚写的目标日志、保持 `_idea` 完整不动，彻底杜绝双向撕裂。
    - 仅关闭本调用自建的 `EpisodeLease`，绝不关闭宿主借出的进程单例句柄。
    """
    base = Path(root) if root is not None else paths.ROOT
    target = Path(target_dir)
    if not target.is_dir():
        return {"ok": False, "rc": 2, "migrated": False, "error": f"目标期目录不存在：{target}"}
    dest_log = target / LOG_NAME
    if dest_log.exists() or dest_log.is_symlink():
        return {"ok": False, "rc": conflict_rc, "migrated": False, "error": f"目标期已有会话记录（{LOG_NAME}），拒绝覆盖"}
    target_busy = live_idea_sids(target)
    if target_busy:
        return {
            "ok": False,
            "rc": RC_IDEA_BUSY,
            "migrated": False,
            "error": f"目标期有活会话进行中（会话号 {target_busy[0][:8]}…），拒绝迁入",
        }

    idea_dir = base / "data" / IDEA_DIR
    source = idea_dir / LOG_NAME
    if not source.is_file():
        if strict_sid and sid is not None:
            return {"ok": False, "rc": 1, "migrated": False, "error": f"找不到可迁入的选题会话 {sid}"}
        return {"ok": True, "rc": 0, "migrated": False, "sid": None, "messages": 0, "last_seq": 0, "warnings": []}

    owns_lease = False
    active_lease = lease
    if active_lease is None:
        try:
            active_lease, owns_lease = acquire_idea_lease_with_status(base)
        except (DataUnreachable, SessionLogBroken) as exc:
            return {"ok": False, "rc": RC_MIGRATE_FAILED, "migrated": False, "error": f"选题日志不可用：{exc}"}

    try:
        busy = live_idea_sids(active_lease.ep_dir, exclude_sid=self_sid)
        if busy:
            return {
                "ok": False,
                "rc": RC_IDEA_BUSY,
                "migrated": False,
                "error": f"其他选题会话进行中（会话号 {busy[0][:8]}…），请先退出它再迁移",
            }
        try:
            with session_admin_lock(active_lease.ep_dir):
                busy_again = live_idea_sids(active_lease.ep_dir, exclude_sid=self_sid)
                if busy_again:
                    return {
                        "ok": False,
                        "rc": RC_IDEA_BUSY,
                        "migrated": False,
                        "error": f"其他选题会话进行中（会话号 {busy_again[0][:8]}…），请先退出它再迁移",
                    }
                try:
                    active_lease.truncate_torn_tail()
                    with open(active_lease.path, "rb") as handle:
                        raw = handle.read()
                except OSError as exc:
                    return {"ok": False, "rc": RC_MIGRATE_FAILED, "migrated": False, "error": f"读取选题记录失败：{exc}"}

                summaries = list_sessions(raw)
                chosen_sid: str | None = None
                chosen_messages = 0
                if sid is None:
                    picked, _ = resume_target(summaries)
                    if picked is not None:
                        chosen_sid, chosen_messages = picked.sid, picked.messages
                else:
                    picked = next(
                        (s for s in summaries if s.sid == sid and (s.resumable or not require_resumable)),
                        None,
                    )
                    if picked is not None:
                        chosen_sid, chosen_messages = picked.sid, picked.messages

                if chosen_sid is None:
                    if strict_sid and sid is not None:
                        return {"ok": False, "rc": 1, "migrated": False, "error": f"找不到可迁入的选题会话 {sid}"}
                    return {
                        "ok": True, "rc": 0, "migrated": False,
                        "sid": None, "messages": 0, "last_seq": 0, "warnings": [],
                    }

                moved, kept = split_by_sid(raw, chosen_sid)
                if not moved:
                    if strict_sid and sid is not None:
                        return {"ok": False, "rc": 1, "migrated": False, "error": f"找不到可迁入的选题会话 {sid}"}
                    return {
                        "ok": True, "rc": 0, "migrated": False,
                        "sid": None, "messages": 0, "last_seq": 0, "warnings": [],
                    }
                moved_bytes = b"".join(moved)
                loaded = load_session(moved_bytes, chosen_sid)
                try:
                    with session_admin_lock(target):
                        target_busy_again = live_idea_sids(target)
                        if target_busy_again:
                            return {
                                "ok": False,
                                "rc": RC_IDEA_BUSY,
                                "migrated": False,
                                "error": f"目标期有活会话进行中（会话号 {target_busy_again[0][:8]}…），拒绝迁入",
                            }
                        if dest_log.exists() or dest_log.is_symlink():
                            return {
                                "ok": False,
                                "rc": conflict_rc,
                                "migrated": False,
                                "error": f"目标期已有会话记录（{LOG_NAME}），拒绝覆盖",
                            }
                        write_new_log_atomic(dest_log, moved_bytes)
                        if before_clear is not None:
                            try:
                                before_clear(chosen_sid, loaded.last_seq)
                            except Exception as exc:
                                with contextlib.suppress(OSError):
                                    dest_log.unlink(missing_ok=True)
                                return {
                                    "ok": False,
                                    "rc": RC_MIGRATE_FAILED,
                                    "migrated": False,
                                    "error": f"新期会话日志接管失败：{exc}",
                                }
                            except BaseException:
                                with contextlib.suppress(OSError):
                                    dest_log.unlink(missing_ok=True)
                                raise
                except SessionLocked:
                    return {
                        "ok": False,
                        "rc": RC_IDEA_BUSY,
                        "migrated": False,
                        "error": "目标期会话管理操作进行中，请稍后再试",
                    }
                except (SessionLogBroken, OSError) as exc:
                    return {"ok": False, "rc": RC_MIGRATE_FAILED, "migrated": False, "error": f"写入目标期会话失败：{exc}"}

                try:
                    if kept:
                        paths.atomic_write(active_lease.path, b"".join(kept))
                    else:
                        active_lease.clear()
                except OSError as exc:
                    return {
                        "ok": False,
                        "rc": RC_CLEAR_FAILED,
                        "migrated": True,
                        "has_kept": bool(kept),
                        "sid": chosen_sid,
                        "messages": chosen_messages,
                        "last_seq": loaded.last_seq,
                        "error": f"已迁入目标期，但清理 _idea 原记录失败（会话号 {chosen_sid}）：{exc}",
                    }
        except SessionLocked:
            return {
                "ok": False,
                "rc": RC_IDEA_BUSY,
                "migrated": False,
                "error": "选题会话管理操作进行中，请稍后再试",
            }
        except SessionLogBroken as exc:
            return {
                "ok": False,
                "rc": RC_MIGRATE_FAILED,
                "migrated": False,
                "error": f"选题管理锁不可用：{exc}",
            }

        warnings: list[str] = []
        try:
            from pipeline.agent import session_titles

            session_titles.copy_entry(idea_dir, target, chosen_sid)
        except (OSError, ValueError, RuntimeError):
            pass
        try:
            from pipeline.agent import model_switch

            warn = model_switch.copy_entry(idea_dir, target, chosen_sid)
            if warn:
                warnings.append(f"会话模型设置未迁入（将回落默认模型）：{warn}")
        except (OSError, ValueError, RuntimeError) as exc:
            warnings.append(f"会话模型设置迁移失败（将回落默认模型）：{exc}")

        return {
            "ok": True,
            "rc": 0,
            "migrated": True,
            "has_kept": bool(kept),
            "sid": chosen_sid,
            "messages": chosen_messages,
            "last_seq": loaded.last_seq,
            "warnings": warnings,
        }
    finally:
        if owns_lease:
            active_lease.close()


def attach_idea_cli(args: list[str], *, root: Path | None = None) -> int:
    """`ava attach-idea <期名或企划/卷> [--sid=<16位会话号>]`：把 `_idea` 会话补迁到已有空期。"""
    if not args or len(args) > 2:
        print("[ERROR] 用法: ava attach-idea <期名或企划/卷> [--sid=<16位会话号>]", file=sys.stderr)
        return 2
    ep_arg = args[0].strip()
    sid: str | None = None
    if len(args) == 2:
        if not args[1].startswith("--sid="):
            print("[ERROR] 用法: ava attach-idea <期名或企划/卷> [--sid=<16位会话号>]", file=sys.stderr)
            return 2
        sid = args[1].split("=", 1)[1]
        if not SESSION_ID_RE.match(sid):
            print(f"[ERROR] 会话号不合规（须为 16 位小写十六进制）：{sid}", file=sys.stderr)
            return 2

    base = Path(root) if root is not None else paths.ROOT
    data = base / "data"
    try:
        paths.require_data_at(data)
    except SystemExit as exc:
        print(exc.code if isinstance(exc.code, str) else str(exc), file=sys.stderr)
        return 2

    ep_root = data / "episodes"
    candidate = Path(ep_arg) if Path(ep_arg).is_absolute() else ep_root / ep_arg
    literal = project_mod.literal_episode_path(candidate, base)
    kind = project_mod.classify_dir(literal, base) if literal is not None else None
    if literal is None or kind not in ("episode", "volume"):
        print(f"[ERROR] 不是已存在的期目录或卷目录：{ep_arg}", file=sys.stderr)
        return 2

    res = migrate_idea_to_episode(
        literal, sid, root=base, self_sid=None, require_resumable=True, strict_sid=(sid is not None)
    )
    for w in res.get("warnings") or ():
        print(f"[WARN] {w}", file=sys.stderr)
    if not res["ok"]:
        print(f"[ERROR] 补迁失败：{res['error']}", file=sys.stderr)
        return int(res["rc"])
    migrated = bool(res["migrated"])
    out_sid = str(res["sid"]) if migrated and res.get("sid") else "-"
    msgs = int(res.get("messages", 0)) if migrated else 0
    print(FROM_IDEA_MARKER.format(migrated="true" if migrated else "false", sid=out_sid, messages=msgs))
    if not migrated:
        print("[INFO] 没有可迁入的选题会话记录。")
    return 0


# ---------------------------------------------------------------------------
# create_episode 一等工具（ADR-0033）与会话原地转正
# ---------------------------------------------------------------------------

CREATE_EPISODE_SCHEMA: dict[str, Any] = {
    "name": "create_episode",
    "side_effect": True,
    "adr": "ADR-0033",
    "description": (
        "仅在无期选题会话（idea）定稿后使用：发起人审卡建新普通期，批准后创建期目录与初始 01-topic.md，"
        "并将当前选题对话原地转正迁入新期（随后可在同回合直接 write_episode_file 落 01-topic.md）。"
        "严禁改用 bash 跑 ava new；期名由人在卡上确认或微调。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "建议的普通期目录全名（格式 YYYY-MM-DD-<番>-<标题>，不含路径分隔符）",
            },
        },
        "required": ["name"],
        "additionalProperties": False,
    },
}


def render_create_episode_card(args: dict[str, Any]) -> str:
    """渲染 `create_episode` 人审卡全文（供 `status_card.render_approval_card` 复用）。"""
    raw_name = str(args.get("name") or "").strip()
    safe_name = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", raw_name.splitlines()[0] if raw_name else "").strip()
    lines = [
        "┌─ 建期审批 ──────────────────────────────────────────",
        "│ 工具: create_episode",
        "│ 危险标记: [立项建期] 批准后创建新期目录并将当前选题对话迁入该期",
        f"│ 建议期名: {safe_name or '(空)'}",
        f"│ 目标目录: data/episodes/{safe_name}/" if safe_name else "│ 目标目录: (未指定)",
        "└─ 批准建期? [y/N]: ",
    ]
    return "\n".join(lines)


def precheck_create_episode(
    name: str,
    *,
    ep_dir: Path | None,
    session_kind: str,
    root: Path | None = None,
    self_sid: str | None = None,
) -> str | None:
    """`create_episode` 弹卡前 / 执行前共用预检。通过返回 None，不通过返回明确中文拒因。"""
    if session_kind != "idea" or ep_dir is not None:
        return "当前不在选题会话内，不可原地转正建期；新建普通期请回「选题」会话或点侧栏「＋ 新建一期」"
    cleaned = str(name or "").strip()
    if not cleaned:
        return "期名不能为空"
    _, err = validate_new_episode_target(cleaned, root=root)
    if err is not None:
        return err
    base = Path(root) if root is not None else paths.ROOT
    idea_dir = base / "data" / IDEA_DIR
    other_busy = live_idea_sids(idea_dir, exclude_sid=self_sid)
    if other_busy:
        return (
            f"另有其他选题会话进行中（会话号 {other_busy[0][:8]}…），"
            "当前无法原地迁出 _idea 记录；请先关闭其他选题会话后再建期"
        )
    return None


def tool_create_episode(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """`create_episode` 执行层：只认卡面绑定的人确认期名，持 `_idea` 管理锁二次核查后创建目录与初始模板。"""
    bound = ctx.bound if isinstance(ctx.bound, dict) else None
    if not ctx.human_approved or not bound or not str(bound.get("episode_name") or "").strip():
        raise PermissionError("需人类在审批卡上确认期名后方可建期")
    final_name = str(bound["episode_name"]).strip()
    base = Path(ctx.root) if ctx.root is not None else paths.ROOT
    idea_dir = base / "data" / IDEA_DIR

    def _run() -> tuple[Path | None, str | None]:
        err = precheck_create_episode(
            final_name,
            ep_dir=ctx.episode_dir,
            session_kind=ctx.session_kind,
            root=ctx.root,
            self_sid=ctx.session_id,
        )
        if err is not None:
            raise ValueError(err)
        return create_episode_dir_only(final_name, root=ctx.root)

    if idea_dir.is_dir():
        try:
            with session_admin_lock(idea_dir):
                target_dir, create_err = _run()
        except SessionLocked as exc:
            raise ValueError(f"选题会话管理操作进行中，请稍后再试：{exc}") from None
    else:
        target_dir, create_err = _run()
    if create_err is not None or target_dir is None:
        raise OSError(create_err or "创建期目录失败")
    return {
        "episode": target_dir.name,
        "episode_dir": str(target_dir.resolve()),
        "topic_path": str((target_dir / project_mod.TOPIC_FILE).resolve()),
    }


def graduate_host_to_episode(host: Any, ep_dir: Path, *, root: Path | None = None) -> dict[str, Any]:
    """在 `create_episode` 建目录成功后，将活 `SessionHost` 原地从 `_idea` 切换绑定到新期。

    安全不变量：
    - 非临时且已有 `sid` 的会话，必须先在双锁内写妥目标日志并经 `before_clear` 成功拿妥新期
      `EpisodeLease` 与 `claim_sid(target, old_sid)`，确认接管成功后再清 `_idea`；任一步失败都立即
      删除刚写的目标日志、保持 `_idea` 完整不动并中止原地转正（`graduated=False`），彻底消灭双向撕裂。
    - 接管完成且 `_idea` 迁移落盘后，再释放 `_idea` 侧 presence 并关闭旧 lease。
    """
    from pipeline.agent.session_log import claim_sid, release_sid

    eff_root = Path(root) if root is not None else (Path(host.root) if host.root is not None else paths.ROOT)
    target = Path(ep_dir).resolve()
    old_lease = host.lease
    old_log_dir = host.log_dir
    old_sid = host.sid

    migrated = False
    messages = 0
    warnings: list[str] = []
    new_lease: EpisodeLease | None = None

    def _acquire_target(sid_to_bind: str | None, resumed_seq: int) -> EpisodeLease:
        acquired: EpisodeLease | None = None
        created_new = False
        claimed = False
        try:
            acquired, created_new = EpisodeLease.acquire_with_status(target)
            if sid_to_bind is not None:
                claim_sid(target, sid_to_bind)
                claimed = True
                acquired.begin(sid_to_bind, resumed_from_seq=resumed_seq)
            return acquired
        except BaseException:
            if claimed and sid_to_bind is not None:
                release_sid(target, sid_to_bind)
            if acquired is not None and created_new:
                acquired.close()
            raise

    if not host.ephemeral and old_sid is not None and old_log_dir is not None:
        def _takeover_before_clear(chosen_sid: str, seq: int) -> None:
            nonlocal new_lease
            new_lease = _acquire_target(chosen_sid, seq)

        mig = migrate_idea_to_episode(
            target,
            old_sid,
            root=eff_root,
            self_sid=old_sid,
            require_resumable=False,
            lease=old_lease,
            before_clear=_takeover_before_clear,
        )
        warnings.extend(mig.get("warnings") or ())
        migrated = bool(mig.get("migrated"))
        messages = int(mig.get("messages") or 0)
        if not migrated:
            reason = str(mig.get("error") or "未在 data/_idea/session.jsonl 中找到当前会话记录")
            warnings.append(
                f"选题记录未能迁入（{reason}），已中止原地转正并保持在选题会话；"
                f"新期 {target.name} 已保留为空期，待其他选题会话关闭后可运行 `ava attach-idea {target.name}` 补迁"
            )
            return {
                "episode": target.name,
                "graduated": False,
                "migrated": False,
                "sid": old_sid,
                "messages": 0,
                "error": reason,
                "warnings": warnings,
            }
        if not mig.get("ok"):
            warnings.append(str(mig.get("error") or "迁入后清理 _idea 原记录失败"))
    elif not host.ephemeral:
        try:
            new_lease = _acquire_target(old_sid, 0)
        except Exception as exc:
            reason = f"新期会话日志接管失败：{exc}"
            warnings.append(f"{reason}，已中止原地转正并保持在选题会话")
            return {
                "episode": target.name,
                "graduated": False,
                "migrated": False,
                "sid": old_sid,
                "messages": 0,
                "error": reason,
                "warnings": warnings,
            }

    if old_sid is not None and old_log_dir is not None:
        release_sid(old_log_dir, old_sid)
    if old_lease is not None:
        old_lease.close()

    host.ep_dir = target
    host.log_dir = target
    host.lease = new_lease
    if new_lease is not None:
        host.lease_error = None
    host.session_kind = "episode"
    host.project_dir = None
    host.resume_state = None
    host.set_scope_override(None)
    return {
        "episode": target.name,
        "graduated": True,
        "migrated": migrated,
        "sid": old_sid,
        "messages": messages,
        "warnings": warnings,
    }


def graduate_session_after_create(
    *,
    host: Any,
    tracker: Any,
    messages: list[dict[str, Any]],
    channel: Any,
    root: Path | None,
    extra_prompt: str,
    outcome: dict[str, Any],
    egress_trusted: list[str] | None = None,
    pending_approval: tuple[str, float | None, str | None] | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """供 `AgentSession._post_execute` 调用：完成宿主转正、刷新常驻提示与出网可信集、写审批审计并通知通道。

    当人已批准但 `tool_create_episode` 执行抛错（`outcome["ok"] == False`）时，同样消费 `pending_approval`
    并补记一次无期 `APPROVAL_RESOLVED` 审计事件，避免遗漏埋点或滞留至下回合。
    """
    from pipeline.agent.status_card import log_approval_decision

    pend_target, lat, ch = pending_approval if pending_approval is not None else ("", None, None)
    if not outcome.get("ok"):
        if pending_approval is not None:
            log_approval_decision(
                None, "create_episode", pend_target, "y",
                latency_s=lat,
                channel=ch or getattr(channel, "name", None),
            )
        return outcome, None
    res = dict(outcome.get("result") or {})
    raw_dir = res.get("episode_dir")
    if not raw_dir:
        if pending_approval is not None:
            log_approval_decision(
                None, "create_episode", pend_target, "y",
                latency_s=lat,
                channel=ch or getattr(channel, "name", None),
            )
        return outcome, None
    ep_dir = Path(str(raw_dir)).resolve()
    grad = host.graduate_to_episode(ep_dir, root=root)
    log_approval_decision(
        ep_dir, "create_episode", ep_dir.name, "y",
        latency_s=lat,
        channel=ch or getattr(channel, "name", None),
    )
    if not grad.get("graduated"):
        merged_fail = {
            **res,
            "graduated": False,
            "migrated": bool(grad.get("migrated")),
            "sid": grad.get("sid"),
            "messages": int(grad.get("messages") or 0),
            "scope": "idea",
        }
        if grad.get("warnings"):
            merged_fail["warnings"] = list(grad["warnings"])
        if grad.get("error"):
            merged_fail["graduation_error"] = str(grad["error"])
        return {**outcome, "result": merged_fail}, None

    if tracker is not None:
        from pipeline.agent.assembly import (
            assemble_resident_prompt,
            route_trusted_texts,
            trusted_texts_of_resident,
        )

        resident = assemble_resident_prompt("creative", root=root, extra_prompt=extra_prompt)
        tracker.resident_prompt = resident.content
        tracker.active_scope = "creative"
        trusted_resident = trusted_texts_of_resident(resident, root)
        tracker.trust(trusted_resident)
        if egress_trusted is not None:
            egress_trusted.extend(trusted_resident)
            egress_trusted.extend(route_trusted_texts("creative", root=root))
        if messages and messages[0].get("role") == "system":
            messages[0]["content"] = tracker.get_initial_system_prompt()
    if channel is not None:
        channel.show("episode_bound", {
            "episode": ep_dir.name,
            "session_kind": "episode",
            "scope": "creative",
            "migrated": bool(grad.get("migrated")),
            "messages": int(grad.get("messages") or 0),
        })
    merged = {
        **res,
        "graduated": True,
        "migrated": bool(grad.get("migrated")),
        "sid": grad.get("sid"),
        "messages": int(grad.get("messages") or 0),
        "scope": "creative",
    }
    if grad.get("warnings"):
        merged["warnings"] = list(grad["warnings"])
    return {**outcome, "result": merged}, ep_dir


def idea_repl_banner() -> str:
    """终端 `ava idea` 启动横幅文本。"""
    bar = "=" * 68
    return (
        f"\n{bar}\n"
        "  ava 选题会话（idea scope · 无期目录）\n"
        "  - 讨论定稿后可直接让模型经 create_episode 弹卡建期并原地切入新期\n"
        "  - 可通过 read_status 查看既有期状态，或通过 search_notes 查阅番剧笔记\n"
        "  - 会话记录保存在库级（data/_idea/），退出后再进可继续\n"
        "  - 也可退出后手动执行 'ava new <期名> --from-idea' 或 'ava attach-idea <期名>'\n"
        f"{bar}"
    )


