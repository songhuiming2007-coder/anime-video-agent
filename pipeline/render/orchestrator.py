"""音画对齐锚点、原子成片写入、主渲染流水线 `run` 与 CLI 入口。"""

from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor, wait as _futures_wait
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from .. import bgm, ffmpeg_env, paths
from ..align import has_clips_approved_diff, verify_alignment, verify_script_vo_hash   # 叶子模块，无环；不挂 clips（否则把检索的 ML 栈拖进渲染）
from . import probe, motion_sfx, video_ops, subtitles, audio


def _avsync_cues(episode: Path, plan: dict) -> list[tuple[float, float, str]]:
    """音画同源音乐段与独立原声段窗口内的原片台词 → [(成片起, 成片止, 台词)]（D86 + M2）。

    - 写了 `原声字幕: 关` 的块跳过；
    - 解除对 `SPxx` 的硬跳过：只要对应 `SPxx` 存在字幕索引且未设 `关`，同样烧录同步中文字幕；
    - 无字幕索引时：`SxxEyy` 硬报错，显式写 `原声字幕: 开` 的 `SPxx` 同样硬报错；未显式声明
      `原声字幕: 开` 的无索引 `SPxx`（如演唱会 Live / 纯音乐 MV）继续静默跳过，兼容既有期数。
    """
    from .. import subcues

    out: list[tuple[float, float, str]] = []
    for b in plan.get("blocks", []):
        tag = b.get("avsync")
        if not tag or b.get("src_subs") is False:
            continue
        anime, key = probe.resolve_tag(episode, tag)
        all_cues = subcues.load_cues(anime, key)
        if all_cues is None:
            if key.startswith("SP") and not b.get("src_subs_explicit"):
                continue
            kind_name = "原声段" if b.get("kind") == "soundbite" else "音乐段"
            raise SystemExit(
                f"FAIL {kind_name} {b['label']} 切自《{anime}》{key}，但没有这一集的字幕索引"
                f"（{subcues.index_path(anime, key).name}），渲出来是没有中文字幕的原声对白。\n"
                f"     要么先给这一集建字幕索引，要么在块里写 `原声字幕: 关`")
        for a, z, text in subcues.window(all_cues, b["t0"], b["t0"] + b["dur"]):
            out.append((round(b["start"] + a, 3), round(b["start"] + z, 3), text))
    return out

def _write_final(
    episode: Path,
    work: Path,
    cmd: list[str],
    *,
    extra_args: list[str] | None = None,
) -> Path:
    """最终合成：先写同目录的 `.05-final.partial.mp4`，ffmpeg 成功后原子替换成 `05-final.mp4`。

    此前 ffmpeg 直接写 `05-final.mp4`（这一步 5–10 分钟）：中途被打断（AVA 的作业被停是整组
    SIGKILL）留下半截文件——上一版好的成片已被 `-y` 覆盖没了，而 status 只看文件在不在，
    把这一期报成「渲染完成，待质检」。临时名放同目录（同一文件系统，os.replace 才是原子的），
    后缀仍是 .mp4，ffmpeg 按它推断封装格式。失败 / 中断就删掉临时文件，旧成片原样不动。
    `extra_args` 用于单遍多路输出（如同步落盘 `work/hud_clean_top.mp4`），默认 None 时 `cmd[-1]`
    仍是 `.05-final.partial.mp4`，与既有测试完全兼容。
    """
    out = episode / probe.FINAL
    part = episode / probe.FINAL_PART
    full_cmd = [*cmd, str(part.resolve()), *(extra_args or ())]
    try:
        subprocess.run(full_cmd, check=True, capture_output=True, cwd=work)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    os.replace(part, out)
    return out

def run(episode: Path, keep: bool = False, force: bool = False) -> Path:
    plan_path = episode / "04-clips.approved.json"
    if not plan_path.exists():
        raise SystemExit(
            f"FAIL 缺 {plan_path}\n"
            f"     04-clips.json 是机器排的，要人抽检过时间码、另存为 approved 版才能渲染"
        )

    # approved 过期硬闸（Spec §4.2 R6 & R3）：
    # 04-clips.json 存在 ∧ approved 存在 ∧ 段级 diff 非空 → SystemExit 指向重走 05
    if not force and has_clips_approved_diff(episode):
        raise SystemExit(
            "FAIL 04-clips.approved.json 已过期（与当前 04-clips.json 存在段级内容差异）！\n"
            f"     必须重走 05 审片并重新批准：\n"
            f"     python -m pipeline.review {episode} --approve\n"
            f"     （若确认强制渲染旧 approved 版，可传 --force 跳过检查）"
        )

    audio_dir = episode / "03-audio"
    manifest = json.loads((audio_dir / "manifest.json").read_text(encoding="utf-8"))
    script_path = episode / "02-script.md"
    if script_path.exists():
        verify_script_vo_hash(script_path, manifest, force=force)
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    segments = plan["segments"]

    bad = [s["index"] for s in segments if s["status"] not in ("ok", "ok_extended")]
    if bad:
        raise SystemExit(f"FAIL 这些段落状态不是 ok，不许渲染：{bad}")

    # 段级不变量第二道闸（approve 是第一道）：防绕过 approve 直接改 approved 文件。
    violations = verify_alignment(segments, manifest["segments"])
    if violations:
        raise SystemExit("FAIL 段级时长不对齐（人审改过画面没 refit？）：\n  " + "\n  ".join(violations))
    # D132：替换表也是只读 JSON 就能判的配置，切片之前先判
    sub_audio = subtitles.apply_subtitle_map(manifest["segments"], subtitles.load_subtitle_map(episode))

    # 配置前置校验（fail-fast，2026-08-18 复盘②）：曲名打错、曲目文件不存在、
    # 缺 lufs、音乐段越界——这些只读 JSON 就能判，而切片要几分钟。先判再切，
    # 不许切完半片才炸。acc 与后面 voice 的实测等长（concat 不改时长），
    # 供 _bgm_plan 的结尾切入点自动定位用。
    starts, acc = [], 0.0
    for s in manifest["segments"]:
        starts.append(acc)
        acc += s["duration"]
    music_plan = audio.maybe_music_plan(episode, manifest)
    has_music_blocks = bool(music_plan is not None and music_plan.get("has_music_blocks", True))
    if music_plan is not None and has_music_blocks:
        # D89：BGM 出处在入口就核——01 的 `BGM:` 列表在试听型时间轴里不生效，此前要等到最后一步
        # 才以「音乐床时长不对——有轨没接时间轴」报出来（判据与 check_script「BGM 出处」同一份）
        from .. import music as music_mod
        issue = music_mod.bgm_source_issue(music_mod.parse_script_music(episode / "02-script.md"),
                                           audio.bgm_list(episode))
        if issue is not None and issue[0] == "FAIL":
            raise SystemExit(f"FAIL {issue[1]}")
        if issue is not None:
            print(f"WARN {issue[1]}", file=sys.stderr)
        # D133：无音乐空档。此前淡出之后到下一个音乐段之间没人铺底，成片就是一段干口播，没有任何一关报
        gaps = [g for g in music_mod.music_gaps(music_plan) if g["dur"] > music_mod.MUSIC_GAP_MAX_S]
        if gaps:
            raise SystemExit(
                f"FAIL 成片有 {len(gaps)} 处没有音乐的口播、共 {sum(g['dur'] for g in gaps):.1f} s："
                f"{music_mod.describe_gaps(gaps)}\n"
                "     在空档前加背景铺底块，或把前一个前景块的 `过渡:` 改成 `降为 BGM`"
                "（check_script「无音乐空档」同一判据）")
        # 同版 MV 的声画同步靠波形定，不靠人眼估时间码；定不准直接交人审（D185）
        from .. import music_sync as sync_mod
        for line in sync_mod.align_plan(episode, music_plan):
            print(f"  MV同步 {line}", file=sys.stderr)
    if music_plan is None:
        bgm_plan = audio.bgm_plan(episode, acc, starts)
    elif not has_music_blocks:
        # 仅含 `## 原声段` 而无 `## 音乐段`：沿用普通期 `01-topic.md` 的 `BGM:` 配置，
        # 在原声段槽位自动淡出静音让路、槽后恢复，不强制 `状态: 背景铺底` 也不触发 D133。
        bgm_plan = audio.bgm_plan(
            episode,
            float(music_plan["total_duration"]),
            [float(s["start"]) for s in music_plan["segments"]],
        )
    else:
        bgm_plan = None

    # D145：画面轨按成片时间轴分帧。段落在成片里的区间——试听型/原声段取时间轴，
    # 普通期段落按配音实测时长首尾相接（与人声轨 concat 同一口径）。
    if music_plan is not None:
        seg_span = {s["index"]: (s["start"], s["start"] + s["dur"])
                    for s in music_plan["segments"]}
        video_total = music_plan["total_duration"]
        slots = video_ops.music_visual_slots(music_plan)
        # 切片要几分钟，占位不连续只读 JSON 就能判，先判
        video_ops.check_tiling([(*seg_span[s["index"]], f"段{s['index']}") for s in segments]
                     + [(st, st + d, f"音乐段画面 {st:.1f}s") for st, d, _v in slots],
                     video_total)
    else:
        slots = []
        seg_span = {s["index"]: (t0, t0 + s["duration"])
                    for s, t0 in zip(manifest["segments"], starts)}
        video_total = acc
    clip_frames = video_ops.segment_clip_frames(segments, seg_span)
    video_frames = sum(clip_frames) + sum(video_ops.span_frames(st, st + d) for st, d, _v in slots)
    # 动效音效侧车前置校验（fail-fast）：未知 sfx_id、缺失文件、越界 offset_s 在切片前即拦下
    sfx_plan = motion_sfx.resolve_episode_sfx(episode, manifest, music_plan)

    from .. import chapters as chapters_mod
    resolved_chaps = None
    resolved_doc = ()
    fonts_dir: Path | None = None
    if script_path.exists():
        chap_spec = chapters_mod.parse_script_chapters(script_path)
        if chap_spec is not None:
            resolved_chaps = chapters_mod.resolve_chapters(
                episode, chap_spec, seg_span, music_plan, video_total
            )
            fonts_dir = chapters_mod.verify_hud_fonts()
        doc_specs = chapters_mod.parse_script_doc_overlays(script_path)
        if doc_specs:
            resolved_doc = chapters_mod.resolve_doc_overlays(doc_specs, seg_span, music_plan)
            if fonts_dir is None:
                fonts_dir = chapters_mod.verify_hud_fonts()
    music_spans = chapters_mod.collect_music_hud_spans(music_plan, bgm_plan, video_total)
    music_font: str | None = None
    if music_spans and fonts_dir is None:
        hud_fonts = paths.ROOT / str(paths.conf("hud.fonts_dir", "data/fonts"))
        if (hud_fonts / "SourceHanSansSC-Bold.otf").is_file():
            fonts_dir = hud_fonts
        else:
            music_font = subtitles.FONT

    pool_name = bgm.anime_of(episode)
    pillarbox_mode = video_ops.resolve_pillarbox_mode(episode, pool_name)
    sub_style = subtitles.resolve_subtitle_style(episode, pool_name)

    # M3 fail-fast：切片前即构建并校验纪实 HUD 安全区，避免跑完高负载切片与混音才在第 5 步报冲突
    has_sub_chaps = bool(resolved_chaps and any(c.subs for c in resolved_chaps.chapters))
    doc_hud = (
        chapters_mod.build_doc_hud_ass(
            resolved_doc, probe.W, probe.H,
            has_top_bar=resolved_chaps is not None,
            has_music_hud=bool(music_spans),
            has_sub_chapters=has_sub_chaps,
            margin_v=int(sub_style["margin_v"]),
            font_size=int(subtitles.FONT_SIZE),
            bg_box=bool(sub_style["bg_box"]),
        )
        if resolved_doc else None
    )

    # D171：所有纯 JSON/字体/HUD 安全区前置校验已过，切片与编码前做 0 秒字幕版式拦截，
    # 绝不跑完高负载全片编码才在 07 qc 因折行/超宽报错（同步生效的 margin_v）。
    subtitles.verify_subtitles(segments, sub_audio, margin_v=int(sub_style["margin_v"]))

    src_specs = probe.load_source_specs()

    work = Path(tempfile.mkdtemp(prefix="render-", dir=str(episode)))
    try:
        # 1. 切片内容寻址缓存（05-work/clip_cache/）+ 逐个切片 + 普通期音频并行（Perf v2 P1）：
        #    - 仅在 force=False 时复用命中且经 _probe_cut_result 复核通过的缓存切片；
        #      坏文件或尺寸异常静默丢弃重切，写入走 .tmp.mp4 + os.replace 原子落盘；
        #    - 普通期（music_plan is None）实际需新切片段数 >= AUDIO_PARALLEL_MIN_CUTS 时，
        #      后台单线程预跑 _prepare_audio 与切片重叠（同时收窄切片并发留出核与 I/O 余量）；
        #    - 试听期（music_plan is not None）仍于步骤 2 启动后台音频线与 _still_frames 重叠，
        #      避免 112 段 amix 与 6 路切片同抢 P 核和外置盘带宽。
        cache_work = (episode / "05-work").resolve()
        clip_cache_dir = cache_work / "clip_cache"
        clips_flat = [c for s in segments for c in s["clips"]]
        n = len(clips_flat)
        workers = min(6, os.cpu_count() or 1)
        src_cache: dict[str, tuple[float, float, float]] = {}
        if (
            probe.duration is probe.DEFAULT_DURATION
            and probe.frame_time is probe.DEFAULT_FRAME_TIME
            and probe.video_tail_gap is probe.DEFAULT_TAIL_GAP
            and not any(c["start"] < 0 for c in clips_flat)
        ):
            uniq_srcs = list(dict.fromkeys(
                probe.src_cache_key(c["source"]) for c in clips_flat if Path(c["source"]).is_file()
            ))
            if len(uniq_srcs) > 1:
                with ThreadPoolExecutor(max_workers=min(workers, len(uniq_srcs))) as ppool:
                    for src_key, info in zip(uniq_srcs, ppool.map(lambda s: probe.probe_source(Path(s)), uniq_srcs)):
                        src_cache[src_key] = info
            elif uniq_srcs:
                src_cache[uniq_srcs[0]] = probe.probe_source(Path(uniq_srcs[0]))
            # 补丁池（04-patch/）或老 sources.json 缺失色彩/隔行字段时即时 probe 补齐，避免静默跳过 HDR/去隔行
            if probe.probe_source is probe.DEFAULT_PROBE_SOURCE:
                missing_specs = [s for s in uniq_srcs if not probe.spec_has_video_meta(src_specs.get(s))]
                if len(missing_specs) > 1:
                    with ThreadPoolExecutor(max_workers=min(workers, len(missing_specs))) as spool:
                        for skey, sp in zip(missing_specs, spool.map(lambda s: probe.probe_source_spec(Path(s)), missing_specs)):
                            src_specs[skey] = sp
                elif missing_specs:
                    src_specs[missing_specs[0]] = probe.probe_source_spec(Path(missing_specs[0]))

        src_stats: dict[str, tuple[int, int] | None] = {}
        planned: list[dict] = []
        for idx, (c, nf) in enumerate(zip(clips_flat, clip_frames), 1):
            skey = probe.src_cache_key(c["source"])
            if skey not in src_stats:
                src_stats[skey] = probe.source_stat(Path(c["source"]))
            st = src_stats[skey]
            spec = src_specs.get(skey)
            clip_pool = c.get("anime") or pool_name
            clip_pb = video_ops.resolve_pillarbox_mode(episode, clip_pool)
            ext = round(float(c.get("extend", 0.0)), 3)
            ckey: str | None = None
            cpath: Path | None = None
            if st is not None:
                ckey = probe.clip_cache_key(
                    c["source"], st,
                    start=c["start"], frames=nf, want=c["dur"], ext=ext,
                    slow=1.0, video_spec=spec, pillarbox_mode=clip_pb,
                )
                cpath = clip_cache_dir / f"{ckey}.mp4"
            planned.append({
                "idx": idx,
                "clip": c,
                "fallback_dest": work / f"c{idx:03d}.mp4",
                "frames": nf,
                "skey": skey,
                "spec": spec,
                "clip_pb": clip_pb,
                "cache_key": ckey,
                "cache_path": cpath,
                "hit": False,
            })

        if not force:
            cand_by_path: dict[Path, list[dict]] = {}
            for item in planned:
                cp = item["cache_path"]
                if cp is not None and cp.is_file():
                    cand_by_path.setdefault(cp, []).append(item)
            if cand_by_path:
                uniq_cands = [(cp, grp[0]["frames"], grp) for cp, grp in cand_by_path.items()]

                def _check_hit(entry: tuple[Path, int, list[dict]]) -> tuple[Path, list[dict], bool]:
                    cp, nf, grp = entry
                    return cp, grp, probe.verify_cached_clip(cp, nf)

                if len(uniq_cands) > 1 and workers > 1:
                    with ThreadPoolExecutor(max_workers=min(workers, len(uniq_cands))) as vpool:
                        checked = list(vpool.map(_check_hit, uniq_cands))
                else:
                    checked = [_check_hit(entry) for entry in uniq_cands]
                for cp, grp, ok in checked:
                    if ok:
                        for item in grp:
                            item["hit"] = True
                    else:
                        cp.unlink(missing_ok=True)

        miss_items = [item for item in planned if not item["hit"]]
        # 同键切片单飞去重：同一期重复引用完全相同切片时仅切一次并原子落盘，避免并发重复编码与同路径竞写
        cut_groups: list[list[dict]] = []
        groups_by_key: dict[str, list[dict]] = {}
        for item in miss_items:
            ckey = item["cache_key"]
            if ckey is not None and ckey in groups_by_key:
                groups_by_key[ckey].append(item)
            else:
                grp = [item]
                cut_groups.append(grp)
                if ckey is not None:
                    groups_by_key[ckey] = grp
        hit_count = n - len(miss_items)
        all_segment_hits = (n > 0 and hit_count == n)

        video = work / "video.mp4"
        audio_pool: ThreadPoolExecutor | None = None
        audio_fut = None
        audio_cancel = threading.Event()
        if probe.should_parallel_audio(music_plan, len(cut_groups)):
            audio_pool = ThreadPoolExecutor(max_workers=1)
            audio_fut = audio_pool.submit(
                audio.prepare_audio, episode, audio_dir, manifest, music_plan, bgm_plan, work,
                cancel=audio_cancel, sfx_plan=sfx_plan,
            )

        part_cache_keys: dict[Path, str] = {}
        used_cache_names: set[str] = set()
        used_cache_paths: set[Path] = set()
        try:
            parts: list[Path | None] = [None] * n
            for item in planned:
                if item["hit"]:
                    p = item["cache_path"]
                    parts[item["idx"] - 1] = p
                    part_cache_keys[p] = item["cache_key"]
                    used_cache_names.add(p.name)
                    used_cache_paths.add(p)

            if cut_groups:
                cut_abort = threading.Event()
                if audio_fut is not None:
                    def _on_audio_done(fut) -> None:
                        if not audio_cancel.is_set() and not fut.cancelled() and fut.exception() is not None:
                            cut_abort.set()
                    audio_fut.add_done_callback(_on_audio_done)

                def _do_cut_group(group: list[dict]) -> tuple[list[dict], Path, str | None] | None:
                    if cut_abort.is_set():
                        return None
                    item = group[0]
                    c = item["clip"]
                    spec = item["spec"]
                    clip_pb = item["clip_pb"]
                    nf = item["frames"]
                    sinfo = src_cache.get(item["skey"])

                    def _run_cut(dest: Path) -> None:
                        if spec is not None or clip_pb != "black":
                            video_ops.cut(
                                c, dest, frames=nf, src_info=sinfo,
                                video_spec=spec, pillarbox_mode=clip_pb,
                            )
                        else:
                            video_ops.cut(c, dest, frames=nf, src_info=sinfo)

                    try:
                        ckey = item["cache_key"]
                        if ckey is not None:
                            out_p = probe.atomic_cache_produce(
                                clip_cache_dir, ckey, item["idx"], item["fallback_dest"], _run_cut,
                            )
                            return group, out_p, (ckey if out_p == item["cache_path"] else None)
                        _run_cut(item["fallback_dest"])
                        return group, item["fallback_dest"], None
                    except BaseException:
                        cut_abort.set()
                        audio_cancel.set()
                        raise

                done_so_far = hit_count

                def _record_group(res: tuple[list[dict], Path, str | None] | None) -> None:
                    nonlocal done_so_far
                    if res is None:
                        return
                    grp, dest, ckey = res
                    for it in grp:
                        parts[it["idx"] - 1] = dest
                    if ckey is not None:
                        part_cache_keys[dest] = ckey
                        used_cache_names.add(dest.name)
                        used_cache_paths.add(dest)
                    done_so_far += len(grp)
                    print(f"\r  切片 {done_so_far}/{n}", end="", flush=True)

                def _check_audio_failed() -> None:
                    # audio_cancel 专指视频侧已切错取消音频，绝不可在此抢抛取消异常吞掉后续 fut 中的视频根因
                    if audio_cancel.is_set():
                        return
                    if audio_fut is not None and audio_fut.done() and audio_fut.exception() is not None:
                        cut_abort.set()
                        audio_fut.result()

                # 与后台音频线重叠时收窄并发留出核与外置盘带宽余量，进度仍在主线程顺序打印；
                # 显式 submit + cancel_futures=True 确保首片切错或音频提前失败时立刻取消排队切片。
                cut_workers = max(1, min(workers - 2, 4)) if audio_pool is not None else workers
                if len(cut_groups) > 1 and cut_workers > 1:
                    pool = ThreadPoolExecutor(max_workers=min(cut_workers, len(cut_groups)))
                    try:
                        futs = [pool.submit(_do_cut_group, grp) for grp in cut_groups]
                        for fut in futs:
                            res = fut.result()
                            _record_group(res)
                            _check_audio_failed()
                    except BaseException:
                        cut_abort.set()
                        audio_cancel.set()
                        pool.shutdown(wait=True, cancel_futures=True)
                        raise
                    else:
                        pool.shutdown(wait=True)
                else:
                    for grp in cut_groups:
                        _check_audio_failed()
                        _record_group(_do_cut_group(grp))
                        _check_audio_failed()
                print()
            elif n > 0:
                print(f"  切片缓存全命中（{hit_count}/{n}）", file=sys.stderr)

            parts_ready: list[Path] = [p for p in parts if p is not None]

            # 2. 拼画面轨 + 音频轨（步骤 3–4.5 + loudnorm 测量）。
            #
            # 段落切片、定格段、OP 画面段全部用同一组编码参数
            # （cut 的 -vf/-r 与定格段的 -framerate/-r 都来自同一常量），
            # 所以统一走 concat demuxer + `-c copy`，秒级完成，不做全量重编码；
            # 若全部片段 + 定格段 100% 命中且拼接清单指纹一致、已有 05-work/video.mp4
            # 经复核通过则跳过拼接（仍跑完整 check_video_track 与最终合成）。
            if music_plan is not None:
                audio_pool = ThreadPoolExecutor(max_workers=1)
                audio_fut = audio_pool.submit(
                    audio.prepare_audio, episode, audio_dir, manifest, music_plan, bgm_plan, work,
                    cancel=audio_cancel, sfx_plan=sfx_plan,
                )

            all_hits = all_segment_hits
            if music_plan is not None:
                parts_by_seg: dict[int, list[Path]] = {}
                i = 0
                for s in segments:
                    parts_by_seg[s["index"]] = parts_ready[i:i + len(s["clips"])]
                    i += len(s["clips"])
                # 与后台音频线重叠时留出 2 核与外置盘带宽余量，避免 6 路 x264 拖慢 amix/loudnorm
                still_workers = max(1, min(workers - 2, 4))
                still_cache_tracker: dict[str, object] = {
                    "part_keys": part_cache_keys,
                    "keys": {},
                    "used": set(),
                    "all_hits": True,
                }
                if video_ops.still_frames is video_ops.DEFAULT_STILL_FRAMES:
                    stills = video_ops.still_frames(
                        episode, music_plan, parts_by_seg, work,
                        workers=still_workers, src_cache=src_cache,
                        src_specs=src_specs, pillarbox_mode=pillarbox_mode,
                        clip_cache_dir=clip_cache_dir, force=force,
                        cache_tracker=still_cache_tracker,
                    )
                else:
                    still_cache_tracker["all_hits"] = False
                    stills = video_ops.still_frames(
                        episode, music_plan, parts_by_seg, work,
                        workers=still_workers, src_cache=src_cache,
                        src_specs=src_specs, pillarbox_mode=pillarbox_mode,
                    )
                for p_s, k_s in still_cache_tracker["keys"].items():  # type: ignore[union-attr]
                    part_cache_keys[p_s] = k_s
                    used_cache_paths.add(p_s)
                used_cache_names.update(still_cache_tracker["used"])  # type: ignore[arg-type]
                all_hits = all_hits and bool(still_cache_tracker["all_hits"])
                # 按成片时间交错：段落切片序列与定格段按起点排序后依次 concat。
                elems: list[tuple[float, list[Path]]] = [
                    (seg_span[s["index"]][0], parts_by_seg[s["index"]])
                    for s in segments]
                for still, _dur, start, _n in stills:
                    elems.append((start, [still]))
                elems.sort(key=lambda e: e[0])
                concat_parts = [f for _at, files in elems for f in files]
            else:
                concat_parts = parts_ready

            concat_keys = [part_cache_keys.get(p) for p in concat_parts]
            concat_sig = (
                probe.concat_manifest_key([k for k in concat_keys if k is not None], video_frames, video_total)
                if concat_parts and all(k is not None for k in concat_keys)
                else None
            )
            cached_video = cache_work / "video.mp4"
            cached_video_sig = cache_work / "video.sig"
            reused_video = False
            if (
                not force
                and all_hits
                and concat_sig is not None
                and cached_video.is_file()
                and cached_video_sig.is_file()
            ):
                try:
                    stored_sig = cached_video_sig.read_text(encoding="utf-8")
                except OSError:
                    stored_sig = ""
                if probe.match_video_sig(stored_sig, concat_sig, probe.source_stat(cached_video)):
                    try:
                        video_ops.check_video_track(cached_video, video_frames, video_total)
                    except (OSError, SystemExit, subprocess.SubprocessError, ValueError):
                        cached_video_sig.unlink(missing_ok=True)
                    else:
                        video = cached_video
                        reused_video = True
                        print(f"  复用画面轨（{len(concat_parts)} 段全命中）", file=sys.stderr)
                else:
                    cached_video_sig.unlink(missing_ok=True)

            if not reused_video:
                lst = work / "concat.txt"
                lst.write_text("".join(probe.concat_entry(p) for p in concat_parts),
                               encoding="utf-8")
                print(f"  拼画面轨（{len(concat_parts)} 段）…", file=sys.stderr)
                if concat_sig is not None:
                    cache_work.mkdir(parents=True, exist_ok=True)
                    tmp_video = cache_work / f".video.{os.getpid()}.{threading.get_ident()}.tmp.mp4"
                    try:
                        subprocess.run(
                            [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error", "-f", "concat",
                             "-safe", "0", "-i", str(lst), "-c", "copy", str(tmp_video)],
                            check=True, capture_output=True, cwd=work,
                        )
                        video_ops.check_video_track(tmp_video, video_frames, video_total)
                        if tmp_video.is_file():
                            # 先删旧签名再原子替换视频，消灭 SIGKILL 导致的「新视频 + 旧签名」撕裂窗
                            cached_video_sig.unlink(missing_ok=True)
                            os.replace(tmp_video, cached_video)
                            st_vid = probe.source_stat(cached_video)
                            if st_vid is not None:
                                paths.atomic_write(cached_video_sig, probe.format_video_sig(concat_sig, st_vid))
                            video = cached_video
                        else:
                            video = tmp_video
                    except BaseException:
                        tmp_video.unlink(missing_ok=True)
                        raise
                else:
                    subprocess.run(
                        [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error", "-f", "concat",
                         "-safe", "0", "-i", str(lst), "-c", "copy", str(video)],
                        check=True, capture_output=True, cwd=work,
                    )
                    video_ops.check_video_track(video, video_frames, video_total)
        except BaseException:
            if audio_pool is not None:
                audio_cancel.set()
                if audio_fut is not None:
                    _futures_wait([audio_fut], timeout=0.1)
                    # shortcut: 后台音频已启动的单个长 ffmpeg 子进程无法跨线程强杀；超时后不阻塞异常传播，
                    # 若 keep=False 则挂回调在音频收尾后补删 work 防残余 render-*（长驻进程反复调用时再升 Popen.terminate）
                    if not keep and not audio_fut.done():
                        audio_fut.add_done_callback(lambda _f: shutil.rmtree(work, ignore_errors=True))
                audio_pool.shutdown(wait=False, cancel_futures=True)
            raise
        if audio_pool is not None and audio_fut is not None:
            try:
                voice, loud = audio_fut.result()
            finally:
                audio_pool.shutdown(wait=True)
        else:
            voice, loud = audio.prepare_audio(
                episode, audio_dir, manifest, music_plan, bgm_plan, work, sfx_plan=sfx_plan,
            )

        # 5. 字幕 + 合成 + 响度归一（有章节或音乐顶栏时经 split=2 单遍同时落盘 hud_clean_top.mp4，
        #    避免单独二次解码整条 1080p video.mp4）
        seg_starts = None
        if music_plan is not None:
            seg_starts = {s["index"]: s["start"]
                          for s in music_plan["segments"]}
        chap_hud = chapters_mod.build_hud_ass(resolved_chaps, probe.W) if resolved_chaps else None
        music_hud = (
            chapters_mod.build_music_hud_ass(
                music_spans, probe.W, has_top_bar=resolved_chaps is not None, font_name=music_font,
            )
            if music_spans else None
        )
        ass = subtitles.build_ass(segments, sub_audio, work / "vo.ass",
                        starts=seg_starts,
                        # D86 + M2：音画同源音乐段与独立原声段窗口内的原片中文台词一并上屏
                        extra=_avsync_cues(episode, music_plan) if music_plan is not None else None,
                        hud=chapters_mod.merge_hud_parts(chap_hud, music_hud, doc_hud),
                        bg_box=bool(sub_style["bg_box"]),
                        margin_v=int(sub_style["margin_v"]))
        vf_ass = f"ass={ass.name}"
        if fonts_dir is not None and (resolved_chaps is not None or music_spans or resolved_doc):
            fonts_link = work / "_fonts"
            if not fonts_link.exists():
                try:
                    os.symlink(fonts_dir.resolve(), fonts_link)
                except OSError:
                    shutil.copytree(fonts_dir.resolve(), fonts_link)
            vf_ass = f"ass={ass.name}:fontsdir=_fonts"
        enc_args = (
            video_ops.final_video_encoder_args(pool=pool_name)
            if video_ops.final_video_encoder_args is video_ops.DEFAULT_FINAL_VIDEO_ENCODER_ARGS
            else video_ops.final_video_encoder_args()
        )
        audio_enc_args = video_ops.final_audio_encoder_args()
        enc_label = "h264_videotoolbox" if "h264_videotoolbox" in enc_args else f"libx264/{probe.PRESET}"
        print(f"  最终合成（{enc_label}）…", file=sys.stderr)
        loudnorm_af = (
            f"loudnorm=I={audio.LUFS}:TP={audio.TRUE_PEAK}:LRA={audio.LRA}:linear=true"
            f":measured_I={loud['input_i']}"
            f":measured_TP={loud['input_tp']}"
            f":measured_LRA={loud['input_lra']}"
            f":measured_thresh={loud['input_thresh']}"
            f":offset={loud['target_offset']}"
        )
        need_clean_top = (
            resolved_chaps is not None
            or bool(music_spans)
            or any(o.corner for o in resolved_doc)
        )
        clean_top_tmp: Path | None = None
        final_ffmpeg = ffmpeg_env.ffmpeg_cmd_name(require_libass=True)
        if need_clean_top:
            clean_top_tmp = work / "hud_clean_top.mp4"
            strip_h = chapters_mod.doc_corner_strip_height(
                resolved_doc,
                probe.H,
                has_top_bar=resolved_chaps is not None,
                has_music_hud=bool(music_spans),
                has_sub_chapters=has_sub_chaps,
            )
            # 音频 loudnorm 必须留在独立 `-af` 链，不可放进含视频的 `-filter_complex`：
            # 异源 concat 片段间若存在 color_range / pix_fmt 切换，libavfilter 会触发整图
            # reinit_filters，把同图里的 loudnorm 中途重建并静默丢弃 ~3 s 内部缓冲。
            fc = (
                f"[0:v:0]split=2[vmain][vhud];"
                f"[vmain]{vf_ass}[vout];"
                f"[vhud]crop={probe.W}:{strip_h}:0:0[hout]"
            )
            final_cmd = [
                final_ffmpeg, "-nostdin", "-y", "-loglevel", "error",
                "-i", str(video.resolve()), "-i", str(voice.resolve()),
                # ass 滤镜要在工作目录里跑，路径带冒号/方括号会把滤镜串解析炸掉
                "-filter_complex", fc,
                "-map", "[vout]", "-map", "1:a:0",
                "-af", loudnorm_af,
                *enc_args,
                *audio_enc_args,
                "-ac", "2",
                "-shortest", "-movflags", "+faststart",
            ]
            # 净顶条是小画幅（如 1920x128）辅助资产，用 CPU libx264 veryfast crf 16 并发编码，
            # 既不与主画面争夺 Apple Silicon 媒体引擎，又保持与旧版 fast/16 接近的紧凑体积。
            extra_args = [
                "-map", "[hout]", "-an",
                "-frames:v", str(video_frames),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                "-pix_fmt", "yuv420p", "-r", probe.FPS,
                str(clean_top_tmp.resolve()),
            ]
            out_video = _write_final(episode, work, final_cmd, extra_args=extra_args)
        else:
            out_video = _write_final(episode, work, [
                final_ffmpeg, "-nostdin", "-y", "-loglevel", "error",
                "-i", str(video.resolve()), "-i", str(voice.resolve()),
                # ass 滤镜要在工作目录里跑，路径带冒号/方括号会把滤镜串解析炸掉
                "-vf", vf_ass,
                "-af", loudnorm_af,
                *enc_args,
                *audio_enc_args,
                "-ac", "2",
                "-map", "0:v:0", "-map", "1:a:0", "-shortest",
                "-movflags", "+faststart"])
        if resolved_chaps is not None:
            chap_txt = chapters_mod.format_chapters_txt(
                chapters_mod.episode_chapter_entries(resolved_chaps), video_total
            )
            if chap_txt:
                paths.atomic_write(episode / "07-chapters.txt", chap_txt)
        if clean_top_tmp is not None and clean_top_tmp.is_file():
            agent_dir = episode / "_agent"
            agent_dir.mkdir(exist_ok=True)
            os.replace(clean_top_tmp, agent_dir / "hud_clean_top.mp4")
        # 渲染完成后刷新本期在用切片的 mtime，并按上限清理超出 CLIP_CACHE_MAX_FILES 的未引用旧孤儿缓存；
        # 无论 keep=False 或 keep=True，05-work/clip_cache/ 均随期留存并受上限约束，
        # keep 仅控制本次临时工作目录 render-XXXXXX/ 是否保留。
        for p in used_cache_paths:
            try:
                os.utime(p, None)
            except OSError:
                pass
        if clip_cache_dir.is_dir():
            probe.prune_clip_cache(clip_cache_dir, used_cache_names, probe.CLIP_CACHE_MAX_FILES)
            probe.cleanup_stale_tmps(clip_cache_dir)
        if cache_work.is_dir():
            probe.cleanup_stale_tmps(cache_work)
        return out_video
    finally:
        if keep:
            print(f"  中间文件留在 {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("episode", type=Path)
    ap.add_argument("--keep", action="store_true", help="保留中间切片，便于排查")
    ap.add_argument("--force", action="store_true",
                     help="跳过 02-script.md 台词哈希与 03-audio 配音的因果一致性检查")
    a = ap.parse_args()
    paths.require_data()

    out = run(a.episode, a.keep, force=a.force)
    v = probe.duration(out)
    plan = json.loads((a.episode / "04-clips.approved.json").read_text(encoding="utf-8"))
    # 审查 B7：试听型的成片基准是音乐时间轴，不是 04-clips 的段落排片
    music_plan = audio.maybe_music_plan(a.episode, json.loads(
        (a.episode / "03-audio" / "manifest.json").read_text(encoding="utf-8")))
    base = music_plan["total_duration"] if music_plan else plan["total_duration"]
    print(f"OK  {out}  {v:.3f}s  （时间轴 {base:.3f}s，"
          f"差 {abs(v - base) * 1000:.0f}ms）")
    return 0
