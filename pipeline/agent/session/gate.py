"""工具调用人审规则、云端/只读豁免判定与审批卡片构造。"""

from __future__ import annotations
from pathlib import Path
from typing import Any, Sequence
from . import types, presentation


def proposed_urls(args: dict[str, Any]) -> list[str]:
    """`acquire_propose` 入参里的 URL：按输入顺序去重，与 `propose_candidates` 同样 strip。"""
    urls: list[str] = []
    for item in args.get("candidates") or []:
        url = item.get("url") if isinstance(item, dict) else None
        if isinstance(url, str) and url.strip() and url.strip() not in urls:
            urls.append(url.strip())
    return urls

# ADR-0030 决策 3/4（D78）：可回退的写入与抓取类工具免卡。回退靠写前留底（草稿 / 定稿 / 笔记 /
# 其余期文件）与记忆日志的 before/after；browser 用独立 profile。未登记的新工具照旧按 side_effect fail-closed
AUTO_APPROVED_TOOLS = frozenset(
    {"write_episode_file", "write_note", "write_memory", "cover_edit", "acquire_propose", "browser",
     "fact_add", "source_track"}  # D99：事实库与调研覆盖台账（锁内写、可人工核查），拒写由校验本身完成
)

# ADR-0030 决策 2（修订）：run_pipeline 只有这些 cloud 子命令弹卡——开机 / 跑任务花钱，down / 清理销毁云端东西；
# sync-code 为非破坏性代码对齐，已移出审批清单；已获批开机的活跃 `(provider, slot)` 内常规 `cloud run` 由会话授权自动放行
CLOUD_CARD_SUBCOMMANDS = frozenset({"up", "run", "down", "clean-frames", "relocate-data", "lib-captions"})

# AGENTS.md Code Freeze 的四条例外（读音表 / 标定值 / 曲库登记 / 云端连接）写 config/，规定「人审卡批准后」才写：
# 与 bash「写 config/ 算硬危险」同一口径，逐条弹卡。D82：它是 tools.HUMAN_GATED_COMMANDS 的子集（审查走后者）
CONFIG_WRITE_COMMANDS = frozenset({("corrections", "global"), ("calibration", "set"), ("bgm", "register"),
                                   ("cloud", "connect"), ("cloud", "use")})

def has_help_flag(tokens: Sequence[str]) -> bool:
    """检查命令行参数（`--` 之前）是否包含 `-h` / `--help`，防止帮助退出套取会话授权。"""
    for tok in tokens:
        s = str(tok)
        if s == "--":
            break
        if s in ("-h", "--help"):
            return True
    return False

def _resolve_cloud_norm_slot(slot_flag: str | None, *, sub: str | None = None) -> str:
    """与 `pipeline.cloud._cloud_context` 同口径解析有效槽位（涵盖 strip 与 `AVA_CLOUD_SLOT`）。"""
    from pipeline import cloud

    try:
        resolved, _ = cloud.resolve_slot(slot_flag, allow_auto=(sub in ("up", "connect", None)))
        return resolved
    except ValueError:
        return (slot_flag or "").strip() or cloud.DEFAULT_SLOT

def cloud_scope_from_argv(
    argv: Sequence[str], *, root: Path | None = None
) -> tuple[str, str, str, list[str], str | None, str | None] | None:
    """从规范化 `pipeline.cloud` argv 提取 `(subcmd, effective_provider, norm_slot, rest, prov_flag, slot_flag)`。"""
    argv_list = [str(a) for a in argv]
    if _pipeline_module_of(argv_list) != "cloud" or "-m" not in argv_list:
        return None
    from pipeline import cloud
    from pipeline.agent.tools import strip_cloud_flags

    raw_rest = argv_list[argv_list.index("-m") + 2:]
    prov_flag, slot_flag, rest = strip_cloud_flags(raw_rest)
    if not rest:
        return None
    sub = rest[0]
    norm_slot = _resolve_cloud_norm_slot(slot_flag, sub=sub)
    eff_prov = cloud.resolve_effective_cloud_provider_for_agent(prov_flag, norm_slot, sub, root=root)
    return sub, eff_prov, norm_slot, rest, prov_flag, slot_flag

def _extract_cloud_slots_for_review(raw_rest: Sequence[str]) -> list[str] | None:
    """从规范化 `pipeline.cloud` 参数中提取 `--slots` 多槽位列表（纯函数，P0-3 防越权绕过）。"""
    from pipeline import cloud

    tokens = [str(t) for t in raw_rest]
    found: str | None = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--slots" and i + 1 < len(tokens):
            found = tokens[i + 1]
            i += 2
        elif tok.startswith("--slots="):
            found = tok.split("=", 1)[1]
            i += 1
        else:
            i += 1
    if found is None:
        return None
    try:
        return cloud.parse_slots_arg(found)
    except ValueError:
        return None

def _is_auto_allowable_cloud_run(raw_rest: Sequence[str]) -> bool:
    """判断 `cloud run` 是否属于白名单常规任务（无 `--force` / `--force-all`），满足开机后免重复弹卡条件。"""
    tokens = [str(t) for t in raw_rest]
    for tok in tokens:
        bare = tok.split("=", 1)[0]
        if bare.startswith("--") and len(bare) >= 3:
            body = bare[2:]
            if any(f.startswith(body) for f in ("force", "force-all")):
                return False
    from pipeline import cloud

    parser = cloud.build_parser(parser_cls=cloud.SilentArgumentParser)
    try:
        ns = parser.parse_args(tokens)
    except (ValueError, cloud.ParserHelpExit):
        return False
    if ns.cmd != "run":
        return False
    return str(getattr(ns, "task", "")).strip().lower() in cloud.ALLOWED_TASKS

def review_tool_call(
    name: str,
    args: dict[str, Any],
    *,
    ep_dir: Path | None,
    scope: str,
    status: Any = None,
    root: Path | None = None,
    origin: str = "model",
    turn_id: str | None = None,
    draft_writes_this_turn: int = 0,
    session_kind: str = "episode",
    project_dir: Path | None = None,
    session_id: str | None = None,
) -> types.ToolVerdict:
    """工具审查（原 `cli._default_approve` 的确定性部分，Spec 9 §2.4.2/§2.6）。

    顺序（D43 / Spec 17 §3.2/§3.4）：未注册 → 无期会话的需期工具「先建期」→
    run_pipeline dry-run → write_memory dry-run → 参数级免卡（只读 pipeline 模块、
    限次的草稿写入，2026-10-08 spec）→ fail-closed `side_effect` 分流 → 弹卡。
    「越 scope」拒绝已随 D43 删除（所有模式开放全部工具）。

    `draft_writes_this_turn`：本轮已放行的 02-script.draft.md 写入次数，由 Session 计数传入。
    `session_kind` / `project_dir`（D81）：宿主绑定的会话类型与所属企划；企划会话的需期工具逐个定口径（§4.2）。
    """
    from pipeline.agent.tools import (
        DRAFT_FILENAME,
        DRAFT_FREE_WRITES_PER_TURN,
        NEEDS_EPISODE_TOOLS,
        NO_EPISODE_MESSAGE,
        PROJECT_FILE,
        PROJECT_VOLUME_ONLY_MESSAGE,
        PROJECT_VOLUME_ONLY_TOOLS,
        READONLY_PIPELINE_MODULES,
        TOOL_SCHEMAS,
        crosscheck_writes,
        memory_store_for,
        plan_project_write,
        project_module_refusal,
        project_write_preview,
        resolve_write_content,
        run_pipeline,
        script_write_refusal,
        topic_bgm_write_refusal,
    )

    if name not in TOOL_SCHEMAS:
        return types.ToolVerdict("reject", reason=f"未注册的工具 '{name}'（工具清单不现场发明）")

    # D43 / Spec 17 §3.4：无期会话（idea）调需期工具，在弹卡之前统一报「先建期」。
    # 位置写死（D43-R2 🔵 R2-6）：排在未注册检查之后、一切 dry-run 之前——否则一条本身
    # 非法的命令（如 faces unknown）拿到的是白名单拒因，不是统一文案。
    if ep_dir is None and name in NEEDS_EPISODE_TOOLS:
        return types.ToolVerdict("reject", reason=NO_EPISODE_MESSAGE)
    # D81 §4.2（红队 R-3）：企划会话的期目录绑定是企划目录，卷级操作不落到默认分支（封面 / 抓取提案不写进母目录）
    if session_kind == "project" and name in PROJECT_VOLUME_ONLY_TOOLS:
        return types.ToolVerdict("reject", reason=PROJECT_VOLUME_ONLY_MESSAGE.format(tool=name))

    if name == "create_episode":
        from pipeline.agent.idea_ops import precheck_create_episode

        proposed = str(args.get("name") or "").strip()
        err = precheck_create_episode(
            proposed, ep_dir=ep_dir, session_kind=session_kind, root=root, self_sid=session_id
        )
        if err is not None:
            return types.ToolVerdict("reject", reason=err)
        return types.ToolVerdict(
            "ask",
            request=_tool_request(
                name, args, None, ep_dir, status, None, turn_id,
                session_allow=False, root=root,
            ),
            allow_key=None,
            bind={"episode_name": proposed},
        )

    argv: list[str] | None = None
    if name == "run_pipeline":
        cmd_str = str(args.get("command", ""))
        outcome = run_pipeline(
            cmd_str, episode_dir=ep_dir, scope=scope, confirmed=False, project_dir=project_dir, root=root
        )
        if not outcome["ok"]:
            # 先走既有的白名单/dry-run 拒因（--force 全量覆盖等），文案不许被下面的模型规则截走
            return types.ToolVerdict("reject", reason=outcome["message"])
        argv = list(outcome["argv"])
        # D81 §4.2（Q2）：企划会话只跑企划级模块；企划级专属模块只在企划会话里跑
        refusal = project_module_refusal(argv, session_kind, project_dir)
        if refusal:
            return types.ToolVerdict("reject", reason=refusal)
        if origin == "model" and _model_argv_has_options(argv, ep_dir):
            # §2.4.3（🔴-1）：模型发起的 review 只能生成审片页，任何以 `-` 开头的 token 一律拒。
            # 前缀缩写（--a/--ap/--appr）与 `pipeline.review` 写法一并在规范化 argv 上拦。
            return types.ToolVerdict(
                "reject",
                reason=(
                    f"模型只能生成审片页（review <期>），不得携带任何选项：{cmd_str}。"
                    "停机点 05 的批准只能由人经 /approve 或桌面端决策条完成（ADR-0020 §3）"
                ),
            )

    memory_plan = None
    if name == "write_memory":
        from pipeline.agent import memory

        try:
            # D81 §4.5：target=project 写企划记忆（企划目录取自宿主绑定）；去掉 target 再交给记忆层
            store, mem_args = memory_store_for(args, session_kind, project_dir, root)
            memory_plan = memory.plan_op(
                str(mem_args.get("op", "")), mem_args, root=root, episode_dir=ep_dir, store=store
            )
        except (ValueError, PermissionError, OSError) as exc:
            return types.ToolVerdict("reject", reason=f"{type(exc).__name__}: {exc}")
        if not memory_plan.requires_card:
            return types.ToolVerdict("allow", echo=f"[memory] {memory_plan.summary}")

    # 参数级免卡（2026-10-08 spec §A）。只认规范化 argv 里的模块名，不认模型写的原始串。
    if argv is not None and _pipeline_module_of(argv) in READONLY_PIPELINE_MODULES:
        return types.ToolVerdict("allow", echo=presentation.echo_line(name, args))
    if argv is not None and _readonly_asset_subcommand(argv):
        return types.ToolVerdict("allow", echo=presentation.echo_line(name, args))
    # D81 §4.8：crosscheck 不带 --write 才算只读（整模块不进只读集合：--write 会落盘）
    if argv is not None and _pipeline_module_of(argv) == "crosscheck" and not crosscheck_writes(argv):
        return types.ToolVerdict("allow", echo=presentation.echo_line(name, args))

    # D51：读音纠错录入。check 只读、免卡；add / global 在弹卡前跑同一组校验，不成立不弹卡，
    # 成立则把「写什么、读音核对、本期受影响段」放上卡面
    command_preview: list[str] | None = None
    card_summary: list[str] | None = None
    if argv is not None and _pipeline_module_of(argv) == "corrections":
        from pipeline import corrections

        rest = argv[argv.index("-m") + 2:]
        if rest[:1] == ["check"]:
            return types.ToolVerdict("allow", echo=presentation.echo_line(name, args))
        ok, command_preview = corrections.preview(rest)
        if not ok:
            return types.ToolVerdict("reject", reason="\n".join(command_preview))

    # D60：标定值写入。键不在白名单 / 越界 / 实录太短在弹卡前拒；成立则把旧值 → 新值、实录与影响面放上卡面
    if argv is not None and _pipeline_module_of(argv) == "calibration":
        from pipeline import calibration

        ok, calib_preview = calibration.preview(argv[argv.index("-m") + 2:])
        if not ok:
            return types.ToolVerdict("reject", reason="\n".join(calib_preview))
        command_preview = calib_preview

    # D82：开工单。现场取不到 / 参数不合规 / 期目录不是本会话绑定的目录 → 弹卡前拒；成立则卡面是工单全文
    if argv is not None and _pipeline_module_of(argv) == "tickets":
        from pipeline import tickets

        rest = argv[argv.index("-m") + 2:]
        if rest[:1] == ["open"]:
            ok, ticket_preview = tickets.preview(rest, bound_dir=ep_dir, root=root)
            if not ok:
                return types.ToolVerdict("reject", reason="\n".join(ticket_preview))
            command_preview = ticket_preview
            card_summary = tickets.preview_summary(rest, bound_dir=ep_dir, root=root)

    # D81 §10.3 ⑭：总装。卷表错、缺部件、已有成片未带 --replace、参数不成立 → 弹卡前拒；成立则卡面是部件与截断点
    if argv is not None and _pipeline_module_of(argv) == "assemble":
        from pipeline import assemble

        ok, assemble_preview = assemble.preview(argv[argv.index("-m") + 2:])
        if not ok:
            return types.ToolVerdict("reject", reason="\n".join(assemble_preview))
        command_preview = assemble_preview

    # D61 / ADR-0028：write_note 的番名 / 目标 / 新建前提与 edits 成立性，在弹卡前拒
    if name == "write_note":
        from pipeline.agent.tools import note_write_refusal, resolve_note_content

        refusal = note_write_refusal(args, root)
        if refusal:
            return types.ToolVerdict("reject", reason=refusal)
        try:
            resolve_note_content(args, root)
        except (ValueError, PermissionError) as exc:
            return types.ToolVerdict("reject", reason=f"{type(exc).__name__}: {exc}")

    loop_label = None
    if name == "write_episode_file" and session_kind == "project":
        # D81 §4.4（Q4）：企划会话只写 00-project.md。写后解析不了 → 弹卡前拒；机读字段（企划名 / 合集 / 卷表）
        # 有变 → 弹卡带 diff、不开放「本会话都批准」，卡上绑定盘上 base_sha；只改散文 → 免卡（写前留底）
        try:
            plan = plan_project_write(project_dir or ep_dir, args, root)  # type: ignore[arg-type]
        except (ValueError, PermissionError, OSError) as exc:
            return types.ToolVerdict("reject", reason=f"{type(exc).__name__}: {exc}")
        if not plan.machine_diff:
            return types.ToolVerdict("allow", echo=presentation.echo_line(name, args))
        return types.ToolVerdict(
            "ask",
            request=_tool_request(
                name, args, None, ep_dir, status, None, turn_id, command_preview=project_write_preview(plan),
            ),
            bind={"base_sha": plan.base_sha},
        )
    if name == "write_episode_file" and str(args.get("filename", "")).strip() == PROJECT_FILE:
        return types.ToolVerdict(
            "reject", reason=f"{PROJECT_FILE} 只在企划会话里写（卷会话的写域是本卷目录，企划级改动回企划会话做）",
        )
    if name == "write_episode_file":
        # D47：定稿只能改不能新建；定稿存在后草稿冻结。在弹卡之前拒，人不必为必然失败的写入点卡
        refusal = script_write_refusal(ep_dir, str(args.get("filename", "")))
        if refusal:
            return types.ToolVerdict("reject", reason=refusal)
        # D48：content / edits 不成立（edits 找不到或不唯一）在弹卡前拒，人不必为必然失败的写入点卡
        try:
            planned_content = resolve_write_content(ep_dir, args)
        except (ValueError, PermissionError) as exc:
            return types.ToolVerdict("reject", reason=f"{type(exc).__name__}: {exc}")
        bgm_refusal = topic_bgm_write_refusal(
            ep_dir,
            str(args.get("filename", "")),
            planned_content,
            session_kind=session_kind,
            project_dir=project_dir,
        )
        if bgm_refusal:
            return types.ToolVerdict("reject", reason=bgm_refusal)
    if name == "write_episode_file" and str(args.get("filename", "")) == DRAFT_FILENAME:
        if draft_writes_this_turn < DRAFT_FREE_WRITES_PER_TURN:
            return types.ToolVerdict("allow", echo=presentation.echo_line(name, args))
        # 超限恢复弹卡：这是防打转的刹车，卡上写明第几次，人一眼看出它在原地转（ADR-0030 保留）
        loop_label = f"本轮第 {draft_writes_this_turn + 1} 次重写草稿"
        return types.ToolVerdict(
            "ask",
            request=_tool_request(
                name, args, argv, ep_dir, status, memory_plan, turn_id, loop_label=loop_label,
                command_preview=command_preview,
            ),
        )

    # ADR-0030 决策 1（取代 ADR-0029 决策 4）：bash 只在命中硬危险时弹卡，其余免卡
    allow_key: str | None = None
    verdict_bind: dict[str, Any] | None = None
    cloud_scope: tuple[str, str, str] | None = None
    cloud_scopes: tuple[tuple[str, str, str], ...] = ()
    cloud_run_auto_eligible = False
    if name == "bash":
        from pipeline.agent.bash_guards import NO_SESSION_ALLOW_BASH_TAGS
        from pipeline.agent.status_card import bash_danger_tags

        tags = bash_danger_tags(str(args.get("command", "")), episode_dir=ep_dir)
        if not tags:
            return types.ToolVerdict("allow", echo=presentation.echo_line(name, args))
        # 访问敏感凭据、网络外传/下载、移动/重命名期目录、Code Freeze 写源码/配置、建期命令行、读取引擎源码、停机点解封与禁用 --force 固定逐条审批，绝不开放「本会话都批准」
        if (
            "[访问敏感凭据]" not in tags
            and "[网络外传/下载]" not in tags
            and "[移动/重命名期目录]" not in tags
            and not any(t in NO_SESSION_ALLOW_BASH_TAGS for t in tags)
            and not any(
                t.startswith(("[停机点解封物]", "[禁用 --force]", "[写源码/配置]"))
                for t in tags
            )
        ):
            allow_key = "bash:" + "".join(sorted(set(tags)))
    elif name == "chrome":
        from pipeline.agent.status_card import chrome_danger_tags
        from pipeline.agent.web_chrome import (
            coerce_page_id,
            is_owned_page,
            is_sensitive_host,
            url_host,
            known_page_url,
            load_chrome_section,
            page_origin,
            precheck_chrome_access,
        )

        act = str(args.get("action") or "").strip()
        precheck_err = precheck_chrome_access(act, args, root=root)
        if precheck_err:
            return types.ToolVerdict("reject", reason=precheck_err)
        danger_tags = chrome_danger_tags(args, root=root)
        if not danger_tags:
            return types.ToolVerdict("allow", echo=presentation.echo_line(name, args))
        pid = coerce_page_id(args.get("page_id"))
        known_url = known_page_url(pid)
        origin = page_origin(known_url)
        # 仅涉及同个既有标签页同 origin 的常规操作允许本会话放行；
        # navigate（会改变页面 origin）、JS 执行与高敏站点固定逐次审批
        if danger_tags == ["[用户既有标签页]"] and act != "navigate":
            if pid is not None and origin:
                allow_key = f"chrome:existing:{pid}:{origin}"
        # 卡面绑定：执行层仅对卡面明确展示并经人批过的高敏主机与既有页 origin 放行（防 TOCTOU 与跨标记绕过）
        approved_sensitive: list[str] = []
        if "[高敏站点交互]" in danger_tags:
            try:
                sensitive_hosts = load_chrome_section(root).sensitive_hosts
            except Exception:
                sensitive_hosts = None
            seen_hosts: set[str] = set()
            for cand in (known_url, str(args.get("url") or "").strip()):
                if cand and is_sensitive_host(cand, sensitive_hosts):
                    h = url_host(cand)
                    if h and h not in seen_hosts:
                        seen_hosts.add(h)
                        approved_sensitive.append(h)
        verdict_bind = {"chrome_approved_sensitive_hosts": approved_sensitive}
        if pid is not None and not is_owned_page(pid) and act not in {"list_pages", "open", "close", "navigate"} and origin:
            verdict_bind["chrome_approved_origin"] = origin
    elif name == "run_pipeline":
        from pipeline.agent.tools import strip_cloud_flags

        # ADR-0030 决策 2：白名单内全部免卡，只有 cloud 花钱 / 销毁子命令弹卡
        raw_rest = argv[argv.index("-m") + 2:] if argv and "-m" in argv else []
        module = _pipeline_module_of(argv or [])
        if module == "cloud":
            prov_flag, slot_flag, rest = strip_cloud_flags(raw_rest)
        else:
            prov_flag, slot_flag, rest = None, None, raw_rest
        multi_slots = _extract_cloud_slots_for_review(raw_rest) if module == "cloud" else None
        if module == "cloud" and rest[:1] and rest[0] in CLOUD_CARD_SUBCOMMANDS and multi_slots:
            from pipeline import cloud

            sub = rest[0]
            is_help = has_help_flag(raw_rest)
            # D178 P0-3：多槽位 `--slots` 逐槽位绑定真实 (provider, slot)，绝不退化为 default 越权放行
            slot_pairs = [
                (s, cloud.resolve_effective_cloud_provider_for_agent(prov_flag, s, sub, root=root))
                for s in multi_slots
            ]
            if not is_help:
                cloud_scopes = tuple((sub, ep, s) for s, ep in slot_pairs)
            if sub == "run" and not is_help:
                cloud_run_auto_eligible = _is_auto_allowable_cloud_run(raw_rest)
            if is_help:
                allow_key = None
            else:
                norm_pairs = ",".join(f"{ep}:{s}" for ep, s in sorted({(ep, s) for s, ep in slot_pairs}))
                allow_key = f"run_pipeline:cloud {sub}:slots:{norm_pairs}"
        elif module == "cloud" and rest[:1] and rest[0] in CLOUD_CARD_SUBCOMMANDS:
            from pipeline import cloud

            sub = rest[0]
            norm_slot = _resolve_cloud_norm_slot(slot_flag, sub=sub)
            eff_prov = cloud.resolve_effective_cloud_provider_for_agent(
                prov_flag, norm_slot, sub, root=root
            )
            is_help = has_help_flag(raw_rest)
            recreate_or_auto = sub == "up" and (
                norm_slot == "auto"
                or any(t == "--recreate" or t.startswith("--recreate=") for t in rest[1:])
            )
            if not is_help and not (sub == "up" and norm_slot == "auto"):
                cloud_scope = (sub, eff_prov, norm_slot)
            if sub == "run" and not is_help:
                cloud_run_auto_eligible = _is_auto_allowable_cloud_run(raw_rest)
            if recreate_or_auto or is_help:
                allow_key = None
            else:
                # 始终绑定实际生效的 (provider, slot)，防止 cloud use 切换后端后跨后端越权放行
                allow_key = f"run_pipeline:cloud {sub}:{eff_prov}:{norm_slot}"
        elif _human_gated(module, rest):
            # D82 §4.4：逐条人审的模块命令（Code Freeze 四条例外写 config/ + tickets open）：每次弹卡，不开放「本会话都批准」
            pass
        elif _skips_human_gate(raw_rest):
            # 越过人工关卡（ADR-0030 决策 7 同一口径）：--confirm-patch 跳过 03.5 补丁段二次确认、
            # --waive 豁免素材门禁。逐条弹卡，不开放「本会话都批准」
            pass
        else:
            return types.ToolVerdict("allow", echo=presentation.echo_line(name, args))
    elif name in AUTO_APPROVED_TOOLS:
        if memory_plan is not None:  # 与 cite 免卡同一回显：写了什么一眼可见，不是截断的参数 JSON
            return types.ToolVerdict("allow", echo=f"[memory] {memory_plan.summary}")
        return types.ToolVerdict("allow", echo=presentation.echo_line(name, args))
    elif not TOOL_SCHEMAS[name].get("side_effect", True):
        return types.ToolVerdict("allow", echo=presentation.echo_line(name, args))

    return types.ToolVerdict(
        "ask",
        request=_tool_request(
            name, args, argv, ep_dir, status, memory_plan, turn_id, loop_label=loop_label,
            command_preview=command_preview, session_allow=allow_key is not None, card_summary=card_summary,
            root=root,
        ),
        allow_key=allow_key,
        bind=verdict_bind,
        cloud_scope=cloud_scope,
        cloud_scopes=cloud_scopes,
        cloud_run_auto_eligible=cloud_run_auto_eligible,
    )

def _human_gated(module: str | None, rest: list[str]) -> bool:
    from pipeline.agent.tools import HUMAN_GATED_COMMANDS

    sub = rest[0] if rest else None
    return (module, sub) in HUMAN_GATED_COMMANDS or (module, None) in HUMAN_GATED_COMMANDS

def _skips_human_gate(tokens: list[str]) -> bool:
    """规范化 argv 里是否带越过人工关卡的旗标（含 argparse 前缀缩写与 `=` 写法）。"""
    for tok in tokens:
        flag = tok.split("=", 1)[0]
        if len(flag) > 2 and flag.startswith("--") and (
            "--confirm-patch".startswith(flag) or "--waive".startswith(flag)
        ):
            return True
    return False

def _pipeline_module_of(argv: list[str]) -> str | None:
    """规范化 argv（`python -m pipeline.<模块> ...`）里的模块短名；形状不符返回 None。"""
    if "-m" not in argv:
        return None
    module_at = argv.index("-m") + 1
    if module_at >= len(argv) or not argv[module_at].startswith("pipeline."):
        return None
    return argv[module_at].removeprefix("pipeline.")

def _readonly_asset_subcommand(argv: list[str]) -> bool:
    """规范化 argv 是否 asset 侧的只读子命令（D54 ③：`vindex who`）。子命令取模块名后第一个参数。"""
    from pipeline.agent.tools import READONLY_ASSET_SUBCOMMANDS

    module = _pipeline_module_of(argv)
    if module not in READONLY_ASSET_SUBCOMMANDS:
        return False
    rest = argv[argv.index("-m") + 2:]
    return bool(rest) and rest[0] in READONLY_ASSET_SUBCOMMANDS[module]

def _model_argv_has_options(argv: list[str], ep_dir: Path | None) -> bool:
    """模型发起的 `run_pipeline`：模块是 pipeline.review 时，除注入的期目录外不许有任何选项。"""
    if "-m" not in argv:
        return False
    module_at = argv.index("-m") + 1
    if argv[module_at] != "pipeline.review":
        return False
    ep_str = str(Path(ep_dir).resolve()) if ep_dir else None
    for token in argv[module_at + 1:]:
        if ep_str is not None and str(Path(token).resolve()) == ep_str:
            continue
        if token.startswith("-"):
            return True
    return False

def _target_of(memory_plan: Any, argv: list[str] | None, args: dict[str, Any]) -> str:
    if memory_plan is not None:
        return str(memory_plan.summary)
    if argv:
        return " ".join(argv)
    from pipeline.agent.cli import candidates_brief

    return str(
        args.get("filename", "")
        or args.get("name", "")
        or args.get("command", "")
        or args.get("url", "")
        or candidates_brief(args.get("candidates"))
    )

def _tool_request(
    name: str,
    args: dict[str, Any],
    argv: list[str] | None,
    ep_dir: Path | None,
    status: Any,
    memory_plan: Any,
    turn_id: str | None = None,
    *,
    loop_label: str | None = None,
    command_preview: list[str] | None = None,
    session_allow: bool = False,
    card_summary: list[str] | None = None,
    root: Path | None = None,
) -> types.HumanRequest:
    from pipeline.agent.memory import render_plan_preview
    from pipeline.agent.status_card import render_approval_card
    from pipeline.approvals import human_stop_of

    stop_label = None
    if status is not None:
        stop = human_stop_of(status.current_step)
        if stop is not None and argv and any(
            m in argv or f"pipeline.{m}" in argv for m in ("tts", "clips", "render")
        ):
            stop_label = f"[{stop}] 当前处于停机点 {status.current_step}"
    if loop_label:
        stop_label = loop_label if stop_label is None else f"{stop_label}；{loop_label}"

    from pipeline.agent.tools import secret_values as _get_secret_values

    secrets = _get_secret_values(root)
    card_args = (
        presentation.scrub_obj_strings(args, root, secrets)
        if secrets and isinstance(args, dict) and name not in ("write_episode_file", "write_note")
        else args
    )
    mem_preview = (
        [presentation.scrub_raw(str(ln), root, secrets) for ln in render_plan_preview(memory_plan)]
        if memory_plan
        else None
    )
    cmd_preview = (
        [presentation.scrub_raw(str(ln), root, secrets) for ln in command_preview]
        if command_preview is not None
        else None
    )
    card = render_approval_card(
        name,
        card_args,
        argv=argv,
        stop_label=stop_label,
        episode_dir=ep_dir,
        memory_preview=mem_preview,
        command_preview=cmd_preview,
        root=root,
    )
    body = card.split("\n")
    if body and body[-1].strip().startswith("└─"):
        body.pop()  # 终端提示符行：协议下由 options 承担
    # §3.2 的 danger = 卡片「危险标记」那一行的值（M9 实测此前取的是末行的终端提示符）。
    # 取第一行：真标记行总在正文之前，其后的记忆全文、写稿 diff（D47）可能含模型写的「危险标记:」字样
    marks = [ln.split("危险标记:", 1)[1].strip() for ln in body if "危险标记:" in ln]
    fields = {
        "tool": name,
        "args": (
            presentation.scrub_arg_tree(args, root=root, secret_values=secrets)
            if isinstance(args, dict)
            else presentation.scrub_str(str(args), root, secrets)
        ),
        "argv": [presentation.scrub_raw(str(x), root, secrets) for x in (argv or [])],
        "target": presentation.scrub_raw(_target_of(memory_plan, argv, args), root, secrets),
        "stop_label": stop_label,
        "danger": presentation.clean(presentation.scrub_raw(marks[0] if marks else "无", root, secrets)),
        "memory_preview": list(mem_preview) if mem_preview else [],
    }
    return types.HumanRequest(
        request_id=types.new_request_id(),
        kind="tool_call",
        # §3.1：回合内的请求带本回合 turn_id（M9 实测此前写死 None，review_tool_call 收到的 turn_id 白传）
        turn_id=turn_id,
        title=f"工具审查: {name}",
        card_text=presentation.scrub_raw("\n".join(body), root, secrets),
        fields=fields,
        # ADR-0030 决策 5：bash 硬危险 / cloud 卡多一个「本会话都批准」（排在中间：终端 y 取首项、其余取末项）
        options=("approve", types.SESSION_ALLOW_DECISION, "reject") if session_allow else ("approve", "reject"),
        feedback_allowed=True,
        card_summary=(
            presentation.scrub_raw("\n".join(presentation.clean(ln) for ln in card_summary), root, secrets)
            if card_summary
            else None
        ),
    )
