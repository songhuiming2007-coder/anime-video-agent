"""流水线状态诊断与工序路由工具。

根据当期落盘物理产物诊断当前阶段，识别是否处于人工停机点，并给出下一步唯一执行命令与操作文档。
杜绝 Agent 越过未批准节点盲目串联。
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .align import has_clips_approved_diff, has_valid_audio_manifest

_SHELL_UNSAFE = set(" \t\n\r\"'\\$&;|<>()[]*?#~")


def _cmd_path(p: Path) -> str:
    """路径含空白或 shell 元字符时才加引号，常规路径保持原文以便人眼与脚本复核。"""
    s = str(p)
    return shlex.quote(s) if any(ch in _SHELL_UNSAFE for ch in s) else s


@dataclass
class EpisodeStatus:
    episode_dir: str
    episode_name: str
    current_step: str
    is_blocked: bool
    block_reason: str | None
    completed_steps: list[str]
    next_action: str
    next_command: str | None
    docs_ref: str
    advisories: list[str] = field(default_factory=list)


def notes_review_advisories(d: Path) -> list[str]:
    """D61：本期涉及的番的笔记审查状态（只读）。报告按文件名排序取最新（日期在名里，-n 递增）。"""
    import re

    from . import paths
    from .bgm import animes_of

    notes = paths.DATA / "library" / "notes"
    out = []
    for anime in animes_of(d) if (d / "01-topic.md").exists() else []:
        if not (notes / f"{anime}.md").exists():
            continue
        def _order(f: Path) -> tuple[str, int]:
            # notes_review 的命名：<番>-对抗审查报告-<日期>[-n].md；pi 时代的旧名不带日期，排最前
            m = re.search(r"-(\d{4}-\d{2}-\d{2})(?:-(\d+))?\.md$", f.name)
            return (m.group(1), int(m.group(2) or 1)) if m else ("", 0)

        reports = sorted(notes.glob(f"{anime}-对抗审查报告*.md"), key=_order)
        if not reports:
            out.append(f"《{anime}》笔记还没有对抗审查报告：`notes_review {anime}`（每集一次模型调用；只提示不拦）")
            continue
        text = reports[-1].read_text(encoding="utf-8")
        if "## 终审裁决" not in text:
            continue  # pi 时代的旧报告，格式不同，不判
        table = text.split("## 终审裁决", 1)[1]
        open_rows = [ln for ln in table.splitlines() if re.match(r"^\|\s*[QF]\d+\s*\|", ln) and ln.rstrip().endswith("|  |")]
        if open_rows:
            out.append(f"《{anime}》笔记审查报告 {reports[-1].name} 还有 {len(open_rows)} 条未终审"
                       "（逐条裁决，采纳的用 write_note 改笔记）")
    return out


def _detect_advisories(d: Path) -> list[str]:
    """常驻检测各阶段 advisory（Spec §2.2 + §2.6 + scout §4 + D48/D61 + 动效登记接棒）。

    纪律：常驻性（解耦阶段）、坏文件免疫（各自 try/except）、零重依赖（内联轻逻辑）。
    """
    advisories: list[str] = []

    # 1. 03-audio/corrections.json 未完成条目检测
    corr_path = d / "03-audio" / "corrections.json"
    if corr_path.exists():
        try:
            items = json.loads(corr_path.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                advisories.append("corrections.json 格式错误（非列表）")
            else:
                pending_count = 0
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    applied = item.get("applied", False)
                    affected = item.get("affected")
                    done_segments = item.get("done_segments")
                    is_done = applied
                    if affected is not None and done_segments is not None:
                        if not set(affected).issubset(set(done_segments)):
                            is_done = False
                    if not is_done:
                        pending_count += 1
                if pending_count > 0:
                    mf_path = d / "03-audio" / "manifest.json"
                    engine_hint = "先看配音 manifest 的 engine 字段决定本地/云端"
                    if mf_path.exists():
                        try:
                            m_data = json.loads(mf_path.read_text(encoding="utf-8"))
                            engine = m_data.get("engine")
                            if engine == "qwen3_tts_cuda":
                                engine_hint = "这期是云端配音，apply 走 `cloud run`"
                            elif engine:
                                engine_hint = "本地配音，apply 走 `tts --apply-patch`"
                        except Exception:
                            pass
                    advisories.append(f"{pending_count} 条纠错待应用/待收尾（{engine_hint}）")
        except Exception as e:
            advisories.append(f"corrections.json 不可读：{e}")

    # 2. patch_assets/ 未入库文件检测
    patch_dir = d / "patch_assets"
    if patch_dir.is_dir():
        try:
            patch_files = [
                f for f in patch_dir.iterdir()
                if f.is_file() and not f.name.startswith(".")
            ]
            if patch_files:
                pool_path = d / "04-patch" / "pool.json"
                registered_names: set[str] = set()
                if pool_path.exists():
                    try:
                        p_data = json.loads(pool_path.read_text(encoding="utf-8"))
                        assets = []
                        if isinstance(p_data, list):
                            assets = p_data
                        elif isinstance(p_data, dict):
                            raw_assets = p_data.get("assets", [])
                            if isinstance(raw_assets, dict):
                                assets = list(raw_assets.values())
                            elif isinstance(raw_assets, list):
                                assets = raw_assets
                        for a in assets:
                            if isinstance(a, dict) and "path" in a:
                                registered_names.add(Path(a["path"]).name)
                    except Exception:
                        pass
                # 图片入库时转成 `<名>-still.mp4` 登记、原图保留在 patch_assets/（ingest_patch.convert_stills）：
                # 它的 -still.mp4 已登记就不算挂起，否则每补一张图这里就永远误报一条（D84）
                unregistered = [f for f in patch_files
                                if f.name not in registered_names
                                and f"{f.stem}-still.mp4" not in registered_names]
                if unregistered:
                    advisories.append(f"补料挂起：{len(unregistered)} 个文件待入库")
        except Exception as e:
            advisories.append(f"patch_assets 检查失败：{e}")

    # 3. 04-clips.approved.json 与 04-clips.json 段级内容 diff 检测
    clips_path = d / "04-clips.json"
    appr_path = d / "04-clips.approved.json"
    if appr_path.exists() and clips_path.exists():
        try:
            if has_clips_approved_diff(d):
                advisories.append("approved 已过期，必须重走 05")
        except Exception as e:
            advisories.append(f"04-clips.json / approved 不可读：{e}")

    # 4. 人时观测（r19 / v1.20；2026-09-23 降为观测量：只呈现读数与参考线，不构成门禁）
    ht_path = d / "human_time.json"
    if ht_path.exists():
        try:
            ht_data = json.loads(ht_path.read_text(encoding="utf-8"))
            if isinstance(ht_data, list):
                total_human_min = sum(entry.get("minutes", 0.0) for entry in ht_data if isinstance(entry, dict))
                duration_sec: float | None = None
                if clips_path.exists():
                    try:
                        c_data = json.loads(clips_path.read_text(encoding="utf-8"))
                        if isinstance(c_data, dict) and "total_duration" in c_data:
                            duration_sec = float(c_data["total_duration"])
                    except Exception:
                        pass
                if duration_sec is None:
                    mf_path = d / "03-audio" / "manifest.json"
                    if mf_path.exists():
                        try:
                            m_data = json.loads(mf_path.read_text(encoding="utf-8"))
                            if isinstance(m_data, dict):
                                if "total_duration" in m_data:
                                    duration_sec = float(m_data["total_duration"])
                                elif "segments" in m_data:
                                    duration_sec = sum(float(s.get("duration", 0.0)) for s in m_data["segments"])
                        except Exception:
                            pass
                if duration_sec is not None and duration_sec > 0:
                    ep_duration_min = duration_sec / 60.0
                    k = 1.5  # 暂以 03.5 ≈ 1.5×片长 为基准锚点
                    budget_min = k * ep_duration_min
                    if total_human_min > budget_min:
                        advisories.append(
                            f"人类耗时：本期已记 {total_human_min:.1f} 分钟，"
                            f"参考线 {budget_min:.1f} 分钟（k={k} × {ep_duration_min:.1f} 分钟片长，仅观测）"
                        )
        except Exception as e:
            advisories.append(f"human_time.json 不可读：{e}")

    # 7. 02.8 对抗审查还没跑（D48 ②，2026-10-09 人裁决：只提示、不拦）。只在有稿件、还没配音时提示
    try:
        has_script = (d / "02-script.draft.md").exists() or (d / "02-script.md").exists()
        if has_script and not (d / "02-adversarial.md").exists() and not has_valid_audio_manifest(d):
            advisories.append("02.8 对抗审查还没跑：`adversarial`（审事实、衔接、语言；只提示不拦）")
    except OSError as e:
        advisories.append(f"02.8 报告检查失败：{e}")

    # 8. 番剧笔记对抗审查（D61：只提示、不拦）。本期涉及的番有笔记却从没审过，或最新报告终审表还有空行
    try:
        advisories.extend(notes_review_advisories(d))
    except (OSError, ValueError, SystemExit) as e:
        advisories.append(f"笔记审查报告检查失败：{e}")

    # 9. 02-asset-requests.json 待落实动效登记（仅 03 配音后至 05 封板前透出：02 禁渲染不争状态卡预算，
    # 05 新鲜批准封板或 05-final.mp4 落盘后自动收口）
    try:
        req_path = d / "02-asset-requests.json"
        if req_path.is_file() and has_valid_audio_manifest(d) and not (d / "05-final.mp4").exists():
            freshly_approved = False
            if appr_path.exists() and clips_path.exists():
                try:
                    freshly_approved = not has_clips_approved_diff(d)
                except Exception:
                    freshly_approved = False
            if not freshly_approved:
                clips_data = None
                if clips_path.exists():
                    try:
                        clips_data = json.loads(clips_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                        clips_data = None
                from .review import clean_seg_label as _clean_seg_label, pending_motion_requests
                pending_reqs = pending_motion_requests(d, clips_data)
                if pending_reqs:
                    seg_tags = [
                        _clean_seg_label(r.get("seg"), max_len=14)
                        for r in pending_reqs[:4]
                        if r.get("seg") not in (None, "")
                    ]
                    seg_hint = f"，{'/'.join(seg_tags)}{'…' if len(pending_reqs) > 4 else ''}" if seg_tags else ""
                    advisories.append(
                        f"动效登记待落实：{len(pending_reqs)} 条（见 02-asset-requests.json{seg_hint}）"
                    )
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as e:
        advisories.append(f"动效登记检查失败：{e}")

    # 5 & 6. 排片缺口与素材番笔记检测（Spec §4 / scout.probe 单次探测，消灭重复 WARN）
    try:
        from . import scout
        probe_data = scout.probe(d)
        patchable = probe_data.get("patchable", [])
        unrescuable = probe_data.get("unrescuable", [])
        if patchable:
            advisories.append(
                f"{len(patchable)} 段排片落空可补料（agent 跑 scout 看缺口，自己查证 → acquire_propose → 抓取 → register --to-patch → ingest_patch）"
            )
        elif unrescuable:
            advisories.append(
                f"{len(unrescuable)} 段排片失败且补丁池救不了（改锚点或改稿）"
            )

        missing_notes = probe_data.get("missing_notes", [])
        if missing_notes:
            first = missing_notes[0]
            advisories.append(
                f"缺《{first}》等 {len(missing_notes)} 部番剧笔记（agent 自己研究写厚、用 write_note 落盘，再 notes_review 审；ava 三级网络工具都查不到时才用 scout --type notes 出工单交外部 agent）"
            )
    except Exception:
        pass

    return advisories


def _topic_type_unfilled(topic: Path) -> bool:
    r"""存在「类型」行、且**所有**这样的行的值都为空 → True（Spec 10 C10-R3 §3.8）。

    逐行匹配、不跨行：曾用可跨行的 `\s*` 正则，对 `ava new` 模板解析出
    「类型 = 模式：」（Spec 10 C10-R4 / E9）。为什么只拿这条最小规则（而不是
    「类型须属题材表」）：更严的规则会让 26 个真实期里的 5 个倒退回 01（E7）。
    """
    try:
        lines = topic.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    seen = False
    for raw in lines:
        line = raw.lstrip(" \t")
        if not line.startswith("类型"):
            continue
        rest = line[len("类型"):].lstrip(" \t")
        if not rest or rest[0] not in ":：":
            continue
        seen = True
        if rest[1:].strip(" \t"):
            return False
    return seen


def _review_page_fresh(d: Path) -> bool:
    """05 审看页可用：`04-review.html` 存在且不早于 `04-clips.json`（mtime_ns）。

    review 总在 clips 之后跑；页面比排片旧 = 排片重跑过、页面没重出，看的是上一版画面。
    """
    page, clips = d / "04-review.html", d / "04-clips.json"
    try:
        return page.stat().st_mtime_ns >= clips.stat().st_mtime_ns
    except OSError:
        return False


def inspect_episode(ep_dir: Path) -> EpisodeStatus:
    d = ep_dir.resolve()
    status = _inspect_episode_core(d)
    status.advisories = _detect_advisories(d)
    return status


def _inspect_episode_core(d: Path) -> EpisodeStatus:
    name = d.name

    has_topic = (d / "01-topic.md").exists()
    has_script_draft = (d / "02-script.draft.md").exists()
    has_script = (d / "02-script.md").exists()
    has_diff = (d / "02-diff.patch").exists()
    has_audio = has_valid_audio_manifest(d)
    has_clips = (d / "04-clips.json").exists()
    has_approved = (d / "04-clips.approved.json").exists()
    has_final = (d / "05-final.mp4").exists()
    # 质检的判据是 log **内容**，不是 log 存在——qc 失败也写 06-check.log，
    # 只看存在会把 FAIL 的期报成「质检已通过」（审计 F8）。判据复用
    # eval.parse_qc_log（认 FAIL/SKIP 行），不在这里发明第二份解析。
    qc_log = d / "06-check.log"
    qc_failed: list[str] | None = None
    if qc_log.exists():
        try:
            from .eval import parse_qc_log
            ok, qc_failed = parse_qc_log(qc_log.read_text(encoding="utf-8"))
            if ok:
                qc_failed = None
        except Exception:
            qc_failed = ["06-check.log 读取或解析失败"]
    has_qc = qc_log.exists() and qc_failed is None
    # 封面同理：build() 一开始就建 07-cover/ 目录，筛空崩掉也留目录——
    # 认目录会误报 08 完成，认最终产物 index.html 才是「真出过候选」
    has_cover = (d / "07-titles.md").exists() or (d / "07-cover" / "index.html").exists()

    completed: list[str] = []
    if has_topic:
        completed.append("01 选题")
    if has_script:
        completed.append("02 写稿")
    if has_audio:
        completed.append("03 配音")
    if has_clips:
        completed.append("04 排片")
    if has_approved:
        completed.append("05 审时间码")
    if has_final:
        completed.append("06 渲染")
    if has_qc:
        completed.append("07 质检")
    if has_cover:
        completed.append("08 封面标题")

    # 1. 未立项
    if not has_topic:
        return EpisodeStatus(
            episode_dir=str(d),
            episode_name=name,
            current_step="01 选题",
            is_blocked=True,
            block_reason="缺少 01-topic.md 选题配置",
            completed_steps=[],
            next_action="请人类创建 01-topic.md 并填写番剧、类型、锚点与张力。",
            next_command=None,
            docs_ref="docs/runbook/01-topic.md",
        )

    # 1.5 已立项但「类型」未填：01 还没完成（Spec 10 C10-R3 §3.8）。
    # 不是停机点（is_blocked=False）——agent 可以自己推断后经写入卡填写。
    if _topic_type_unfilled(d / "01-topic.md"):
        return EpisodeStatus(
            episode_dir=str(d),
            episode_name=name,
            current_step="01 选题",
            is_blocked=False,
            block_reason=None,
            completed_steps=[],
            next_action=(
                "01-topic.md 的「类型」尚未填写：在对话里说明本期想做什么，"
                "agent 推断后经写入卡填写；也可以手动填写"
            ),
            next_command=None,
            docs_ref="docs/runbook/01-topic.md",
        )

    # 2. 待写稿
    d_cmd = _cmd_path(d)
    if not has_script and not has_script_draft:
        return EpisodeStatus(
            episode_dir=str(d),
            episode_name=name,
            current_step="02 脚本写作",
            is_blocked=False,
            block_reason=None,
            completed_steps=completed,
            next_action="调 skills/write-script 撰写 02-script.md，并执行 check_script 机检。",
            next_command=f"python -m pipeline.check_script {_cmd_path(d / '02-script.md')}",
            docs_ref="docs/runbook/02-script.md",
        )

    # 2.5. 草稿已出、定稿未成：还在 02，不是 02.5——02.5 的 diff 命令
    # 需要 02-script.md 存在，把它指到一份不存在的文件上是把人往沟里带（审计 F7）
    if not has_script:
        return EpisodeStatus(
            episode_dir=str(d),
            episode_name=name,
            current_step="02 脚本写作（草稿待定稿）",
            is_blocked=False,
            block_reason=None,
            completed_steps=completed,
            next_action="02-script.draft.md 已出。精修后落定为 02-script.md，并执行 check_script 机检。",
            next_command=f"python -m pipeline.check_script {_cmd_path(d / '02-script.md')}",
            docs_ref="docs/runbook/02-script.md",
        )

    # 3. 待人审改稿 (02.5 停机点)
    if not has_audio:
        if not has_diff:
            return EpisodeStatus(
                episode_dir=str(d),
                episode_name=name,
                current_step="02.5 人审改稿",
                is_blocked=True,
                block_reason="停机点 1（02.5 人审改稿）：还没有 02-diff.patch，稿件未封板。",
                completed_steps=completed,
                next_action="由人通读 02-script.md，精修事实与张力，然后批准 02.5（批准时自动封板，D48）：\n"
                "  桌面端在待答区点 02.5「批准」；终端 `/approve 02.5`（封板后再配音）",
                next_command=f"python -m pipeline.tts {d_cmd}",
                docs_ref="docs/runbook/02.5-human-review.md",
            )
        else:
            return EpisodeStatus(
                episode_dir=str(d),
                episode_name=name,
                current_step="03 语音合成",
                is_blocked=False,
                block_reason=None,
                completed_steps=completed,
                next_action="人审已封板。下一步增量配音；不用 --force 全量覆盖（ava 会拒收）。",
                next_command=f"python -m pipeline.tts {d_cmd}",
                docs_ref="docs/runbook/03-tts.md",
            )

    # 4. 配音已出，待顺听 / 待排片
    if not has_clips:
        return EpisodeStatus(
            episode_dir=str(d),
            episode_name=name,
            current_step="03.5 配音顺听 / 04 排片",
            # 03.5 是 runbook 里的【建议】人工停机点（非强制物理关卡，下游不消费
            # 打点产物），机器语义上不阻塞——但建议必须显眼，不能悄悄滑过去
            is_blocked=False,
            block_reason=None,
            completed_steps=completed,
            next_action="⚠️ 建议先过人耳停机点 03.5：抽检开头与最长段音频无错字发飘，\n"
            "  确认后启动三通道画面排片分派。",
            next_command=f"python -m pipeline.clips {d_cmd}",
            docs_ref="docs/runbook/04-clips.md",
        )

    # 5. 排片已出，待审时间码 (05 停机点)
    # D74（2026-10-11 伪恋期）：05 要人看的是 04-review.html，它由单独的 `review` 生成。
    # 只看 04-clips.json 就报「去看审看页 / 直接批准」，agent 照着说、人在哪都找不到那页。
    # 审看页缺失，或比 04-clips.json 旧（重排过片没重出页）→ 下一步先出页，不给批准命令。
    if not has_approved and not _review_page_fresh(d):
        review_page = d / "04-review.html"
        why = "比 04-clips.json 旧（排片重跑过，页面还是上一版）" if review_page.exists() else "还没生成"
        return EpisodeStatus(
            episode_dir=str(d),
            episode_name=name,
            current_step="05 审时间码",
            is_blocked=True,
            block_reason=f"停机点 3（05 审时间码）：审看页 04-review.html {why}，人没法审看。",
            completed_steps=completed,
            next_action=f"审看页 04-review.html {why}。agent 先跑 `review`（不带任何选项，只抽帧出页）生成它，\n"
            "  再请人在桌面端预览区打开 04-review.html 审看；页面生成之前不提批准，也不说「可以查看审看页」。",
            next_command=f"python -m pipeline.review {d_cmd}",
            docs_ref="docs/runbook/05-timecode.md",
        )
    if not has_approved:
        return EpisodeStatus(
            episode_dir=str(d),
            episode_name=name,
            current_step="05 审时间码",
            is_blocked=True,
            block_reason="停机点 3（05 审时间码）：排片已生成，还没有 --approve 批准。",
            completed_steps=completed,
            next_action="先不渲染。请人在浏览器打开 04-review.html 抽检画面与台词，确认没有画外音错配后批准：",
            next_command=f"python -m pipeline.review {d_cmd} --approve",
            docs_ref="docs/runbook/05-timecode.md",
        )

    # 6. 时间码已获批，待渲染
    if not has_final:
        return EpisodeStatus(
            episode_dir=str(d),
            episode_name=name,
            current_step="06 本地渲染",
            is_blocked=False,
            block_reason=None,
            completed_steps=completed,
            next_action="时间码已获批。启动本地渲染流水线（切片、拼装、混 BGM、烧录字幕）。",
            next_command=f"python -m pipeline.render {d_cmd}",
            docs_ref="docs/runbook/06-render.md",
        )

    # 7. 渲染完成，待质检（质检未过 = 打回重修，不是「已完成」）
    if not has_qc:
        if qc_failed:
            return EpisodeStatus(
                episode_dir=str(d),
                episode_name=name,
                current_step="07 自动质检（未通过）",
                is_blocked=False,
                block_reason=None,
                completed_steps=completed,
                next_action="质检门禁未全绿，修复后重跑质检：\n  "
                + "\n  ".join(qc_failed[:5]),
                next_command=f"python -m pipeline.qc {d_cmd}",
                docs_ref="docs/runbook/07-qc.md",
            )
        return EpisodeStatus(
            episode_dir=str(d),
            episode_name=name,
            current_step="07 自动质检",
            is_blocked=False,
            block_reason=None,
            completed_steps=completed,
            next_action="成片已出。执行 10 项机器硬指标质检门禁。",
            next_command=f"python -m pipeline.qc {d_cmd}",
            docs_ref="docs/runbook/07-qc.md",
        )

    # 8. 质检完成，待出封面与标题
    if not has_cover:
        return EpisodeStatus(
            episode_dir=str(d),
            episode_name=name,
            current_step="08 封面与标题候选",
            is_blocked=False,
            block_reason=None,
            completed_steps=completed,
            next_action="质检已通过。生成封面候选帧联系表与 5 条标题候选（定稿由人做）。",
            next_command=f"python -m pipeline.cover {d_cmd}",
            docs_ref="docs/runbook/08-cover-title.md",
        )

    # 9. 所有机器步骤完成，待人工发布 (09 停机点)。D90：交付物没齐不许说「齐备」
    gaps = publish_gaps(d)
    card_hint = "09 卡的封面填 07-cover/ 下的文件（如 07-cover/edit-6.png），不是顶层的 08-cover.jpg。"
    if gaps:
        block_reason = (
            f"停机点 4（09 人工发布）：交付物还缺 {len(gaps)} 项：" + "；".join(gaps) + "。"
        )
        next_action = (
            "先补齐：\n  " + "\n  ".join(gaps)
            + "\n  （定稿封面由人点名用哪一版后再转成顶层 jpg；简介 / 标签写进 07-titles.md）\n  "
            + card_hint
        )
    else:
        block_reason = "停机点 4（09 人工发布）：交付物已齐备，等人拍板发布。"
        next_action = (
            "人类核对 08-cover.jpg / 08-cover-vertical.jpg / 08-cover-4x3.jpg 与 07-titles.md 的标题、简介、标签，"
            "在 09 卡填定稿封面与标题后手动上传发布各平台。"
            + card_hint
            + "（若已在平台手动上传而未在本地填 09 卡，状态仍会停在此处）"
        )
    return EpisodeStatus(
        episode_dir=str(d),
        episode_name=name,
        current_step="09 人工发布",
        is_blocked=True,
        block_reason=block_reason,
        completed_steps=completed,
        next_action=next_action,
        next_command=None,
        docs_ref="docs/runbook/09-publish.md",
    )


# D90：09 交付物（往期惯例，2026-10-13 起写进 runbook 08 / 09）。竖版人裁决为必备；
# 4:3 版 2026-10-18 人定为必备：B站首页与抖音横封面是固定 4:3 框，16:9 图在框里只能平移，
# 字和主体隔得远时框不全（supercell 第一期发布时撞上）
_COVER_EXTS = (".jpg", ".jpeg", ".png")


def publish_gaps(d: Path) -> list[str]:
    """09 发布前还缺的交付物（只读）。顺序固定：横版、竖版、4:3 版、简介、标签。"""
    import re

    gaps: list[str] = []
    for stem, label in (("08-cover", "横版定稿封面"), ("08-cover-vertical", "竖版定稿封面"),
                        ("08-cover-4x3", "4:3 定稿封面")):
        if not any((d / f"{stem}{ext}").is_file() for ext in _COVER_EXTS):
            gaps.append(f"{label} {stem}.jpg（顶层）")
    titles = d / "07-titles.md"
    text = titles.read_text(encoding="utf-8", errors="replace") if titles.is_file() else ""
    # 往期写法不一（`## 简介`、`## 视频简介`、`## 简介（长视频 / B 站版）`、`## 平台标签 / Tags`）：
    # 认「二级标题里含这个词」，不认正文里顺嘴提到的
    if not re.search(r"^##[^#\n]*简介", text, re.M):
        gaps.append("07-titles.md 的「## 简介」节")
    if not re.search(r"^##[^#\n]*(标签|tags)", text, re.M | re.I):
        gaps.append("07-titles.md 的「## 标签」节")
    return gaps


def format_status(status: EpisodeStatus) -> str:
    lines = []
    lines.append("=" * 64)
    lines.append(f"【期号】 {status.episode_name}")
    lines.append(f"【目录】 {status.episode_dir}")
    lines.append(f"【当前阶段】 {status.current_step}")

    if status.completed_steps:
        lines.append(f"【已完成】   {', '.join(status.completed_steps)}")
    else:
        lines.append("【已完成】   无")

    if status.is_blocked:
        lines.append(f"【状态】     {status.block_reason}")
    else:
        lines.append("【状态】     正常进行中（机器可执行）")

    if status.advisories:
        lines.append("【注意事项 / 告警】")
        for adv in status.advisories:
            lines.append(f"  ⚠️ {adv}")

    lines.append(f"【下一步动作】\n  {status.next_action}")

    if status.next_command:
        lines.append(f"【推荐命令】\n  {status.next_command}")

    lines.append(f"【参考文档】 {status.docs_ref}")
    lines.append("=" * 64)
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="anime-video-agent 流水线状态诊断与工序路由")
    parser.add_argument("target", nargs="?", default=None, help="期目录路径或期号名称")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出状态")
    args = parser.parse_args()

    root = Path(__file__).resolve().parent.parent

    target_path: Path | None = None
    if args.target:
        p = Path(args.target)
        if p.exists():
            target_path = p
        else:
            # 尝试在 data/episodes 下寻找
            candidate = root / "data" / "episodes" / args.target
            if candidate.exists():
                target_path = candidate
            else:
                target_path = p  # 传给 inspect 报错
    else:
        episodes_dir = root / "data" / "episodes"
        if not episodes_dir.exists():
            print(
                f"[ERROR] data 目录不可达：{episodes_dir}\n"
                "可能外置硬盘未挂载或尚未初始化。请挂载硬盘或显式指定期目录路径：\n"
                "  python -m pipeline.status <期目录路径>",
                file=sys.stderr,
            )
            return 2

        # 找最近修改的期/卷目录（复用 project.get_episode_tree，兼顾普通期与企划下属卷）
        from .project import get_episode_tree

        tree = get_episode_tree(root)
        subdirs = [*tree.plain, *(m for proj in tree.projects for m in proj.members)]
        hidden_underscore = tree.hidden_underscore
        if not subdirs:
            print(f"[INFO] {episodes_dir} 下暂无期目录。", file=sys.stderr)
            if hidden_underscore > 0:
                print(f"[INFO] 已隐藏 {hidden_underscore} 个下划线目录。", file=sys.stderr)
            return 0
        subdirs.sort(key=lambda x: x.stat().st_mtime, reverse=True)
        target_path = subdirs[0]
        if hidden_underscore > 0:
            print(f"[INFO] 已隐藏 {hidden_underscore} 个下划线目录。", file=sys.stderr)

    if not target_path.exists():
        print(f"[ERROR] 目标期目录不存在：{target_path}", file=sys.stderr)
        return 1

    status = inspect_episode(target_path)
    if args.json:
        print(json.dumps(asdict(status), ensure_ascii=False, indent=2))
    else:
        print(format_status(status))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
