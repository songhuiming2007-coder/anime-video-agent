"""增量复用判定、互斥锁、进度落盘、主合成流水线 `run`、试音与 CLI 入口。"""

from __future__ import annotations
import argparse
import contextlib
import hashlib
import io
import json
import re
import sys
import time
from dataclasses import dataclass, asdict, replace
from pathlib import Path
from .. import ffmpeg_env, paths  # 必须在任何 HF 库之前，把模型缓存钉到 SSD
from .. import g2p
from .. import tts_daemon
from ..align import compute_script_vo_hash
from ..script_fields import (
    DEFAULT_TURN_GAP,
    DEFAULT_VOICE,
    PAUSE_MAX_S,
    PAUSE_MIN_S,
    find_single_line_fields,
    iter_segment_blocks_with_music_gap,
    merge_voices_dict,
    parse_pause_value,
    parse_positive_cpm,
    validate_voice_entry,
)
from . import settings, qc_readback, backend, audio, sharding


def _voice_fingerprint(cfg: dict) -> dict:
    """增量重跑的音色指纹：决定旧 wav 能不能复用。

    manifest 顶层从第一天就存了 engine/model/ref_audio，却从没参与比对——
    换音色后忘带 `--force` 会静默复用旧 wav，出一期混两种音色的成片且零警告
    （2026-08-16 审计 2-6；当天恰好发生 seg7→seg6 换音色）。readings 影响
    合成文本，一并入指纹（换读音表现在自动重做受影响的段）；拼音注入表同理
    （2026-09-13 补：它是合成文本的另一个输入，进 manifest 的早期产物没有
    speakable 字段时只靠指纹能兜住）。
    此外还含 `synth_logic`：**配置指纹拦不住引擎代码变化**，2026-09-11 因此
    产出过一期「新旧混血」音频（见 SYNTH_LOGIC_VERSION 注释）。
    顶层这个值是「最后一次写入这份 manifest 的代码版本」——**一期里新老混着时
    看它没用**，混血看每段自己的 `Take.synth_logic`（run() 结尾会汇总报账）。
    """
    return {
        "engine": cfg["engine"],
        "model": cfg["model"],
        "ref_audio": cfg["ref_audio"],
        "icl_anchor_audio": cfg.get("icl_anchor_audio"),
        "readings": hashlib.sha256(json.dumps(
            cfg.get("readings", {}), sort_keys=True, ensure_ascii=False
        ).encode("utf-8")).hexdigest()[:16],
        # 拼音注入表同样是合成文本的输入之一，与 readings 平等。sort_keys 对
        # 「只调插入序」不敏感——那是正常的：注入按词长降序处理，序变化由
        # speakable 的段级比对兜住（与 readings 同一套分工）。
        "injections": hashlib.sha256(json.dumps(
            g2p.load_injections(cfg), sort_keys=True, ensure_ascii=False
        ).encode("utf-8")).hexdigest()[:16],
        # 引擎代码行为版本（见 SYNTH_LOGIC_VERSION 的注释）
        "synth_logic": settings.SYNTH_LOGIC_VERSION,
    }

def _reusable(
    old: dict,
    segs: list[settings.Segment],
    out_dir: Path,
    cfg: dict,
    overlay: dict | None = None,
    only_indices: set[int] | None = None,
) -> dict[int, settings.Take]:
    """从旧 manifest 里挑可复用的段：文本没变 + 钉种子没变 + 音色没变 + 合成文本没变 + wav 在盘。

    读音表的比对是**段级**的：readings 影响的是每段实际喂给模型的文本，
    改一个词只该重做「念出来不一样」的段（WORKFLOW 承诺的「自动重做受影响
    的段」）。此前按全表指纹一刀切，改一个词九段全废（2026-09-02 须贺期
    实录：修段 2/8/9 的读音，指纹一变所有段都不能复用）。段级比对还顺带
    覆盖全表指纹漏检的**键序变化**——指纹 sort_keys 对顺序不敏感，而
    str.replace 按插入序生效，只调键序不改词条时旧行为会静默复用旧音频。

    **判据只管「不能复用」，不管「该不该花钱」**：引擎代码版本（`synth_logic`）
    陈旧不拦复用，由 `run()` 结尾报账 + 人工点名（`--redo`/`--force`）——见
    `SYNTH_LOGIC_VERSION` 的注释（2026-09-13 拍板）。
    """
    if only_indices is not None and not only_indices:
        return {}
    if overlay is None:
        overlay = cfg.get("overlay")
    fp = _voice_fingerprint(cfg)
    texts = {s.index: s.text for s in segs}
    by_index = {s.index: s for s in segs}
    next_by_index = {
        segs[i].index: (segs[i + 1] if i + 1 < len(segs) else None)
        for i in range(len(segs))
    }
    para_gap = round(settings.para_gap(), 3)
    engine_changed = [k for k in ("engine", "model") if old.get(k) != fp[k]]
    default_voice_changed = [k for k in ("ref_audio",) if old.get(k) != fp[k]]
    # v7 起若旧 manifest 已记录过 icl_anchor_audio 且换成了另一条锚点，视同默认音色配置变化；
    # v6 及更早 manifest 无此键（None），交由 synth_logic 报账而不强制废掉已验收旧期。
    if old.get("icl_anchor_audio") is not None and old.get("icl_anchor_audio") != fp["icl_anchor_audio"]:
        default_voice_changed.append("icl_anchor_audio")
    voice_changed = [*engine_changed, *default_voice_changed]
    all_voice_invalidated = bool(engine_changed) or (
        bool(default_voice_changed) and all(settings.norm_voice(s.voice) is None for s in segs)
    )
    if all_voice_invalidated:
        print(f"     音色配置变了（{'、'.join(voice_changed)}），旧配音全部重做")
    elif default_voice_changed:
        print(f"     默认音色配置变了（{'、'.join(default_voice_changed)}），未指定段级音色的旧配音重做")
    # 配置指纹拦不住引擎代码变化，那是 `Take.synth_logic` 逐段管的；但读音表/注入表
    # 变了就是文本输入变了，仍然是一道硬拦。
    readings_changed = old.get("readings") != fp["readings"]
    injections_changed = old.get("injections") != fp["injections"]
    inputs_changed = readings_changed or injections_changed
    done: dict[int, settings.Take] = {}
    affected: list[int] = []
    seed_changed: list[int] = []
    seg_voice_changed: list[int] = []
    emo_changed: list[int] = []
    pause_changed: list[int] = []
    checked_rows: list[dict] = []
    for t in old.get("segments", []):
        if only_indices is not None and t.get("index") not in only_indices:
            continue
        checked_rows.append(t)
        take = settings.Take(**{**t, "qc_skip": t.get("qc_skip")})
        if texts.get(take.index) != take.text:
            continue
        seg = by_index[take.index]
        if engine_changed:
            continue
        cur_voice = settings.norm_voice(seg.voice)
        if default_voice_changed and cur_voice is None:
            continue
        if settings.norm_voice(take.voice) != cur_voice or not settings.voice_ref_matches(take.voice_ref, cfg, cur_voice):
            seg_voice_changed.append(take.index)
            continue
        # 情绪 ICL 锚点段级复用判据（v9 起）：
        # - v9+ 产物：直接比对生效的 emotion_anchor（换段内 `情绪:` 或替换该情绪锚点文件/文本只重配受影响段）；
        # - v8 及更早产物：稿件未改 `情绪:` 时不强制废掉已验收旧期（交由 synth_logic 报账），
        #   仅当人主动修改了该段 `情绪:` 且新旧情绪对应不同有效锚点时自动重配。
        cur_emo = seg.emotion or settings.DEFAULT_EMOTION
        old_emo = take.emotion or settings.DEFAULT_EMOTION
        cur_emo_anc = settings.emotion_anchor_key_for_reuse(cfg, seg.emotion, cur_voice)
        if take.synth_logic is not None and take.synth_logic >= 9:
            if take.emotion_anchor != cur_emo_anc:
                emo_changed.append(take.index)
                continue
        elif old_emo != cur_emo:
            old_emo_anc = settings.emotion_anchor_key_for_reuse(cfg, old_emo, cur_voice)
            if cur_emo_anc != old_emo_anc:
                emo_changed.append(take.index)
                continue
        if not (out_dir / take.file).exists():
            continue
        if take.speakable is not None:
            # 比对必须按**产出方的引擎**重渲（cfg 在混引擎点名时是旧引擎指纹，
            # 见 run() 的 reuse_cfg）：各引擎拼音直注语法不同（SHI4JIE4 vs shìjiè），
            # 用默认引擎比会把含直注的段永远判失配 → 每次重跑都全量重配（红队 R2）
            if take.speakable != settings.speakable(
                take.text, cfg.get("engine") or "qwen3_tts", overlay=overlay, label=take.label
            ):
                affected.append(take.index)
                continue
        elif inputs_changed:
            # 旧 manifest 没存 speakable：退回全表指纹比对，行为与从前一致
            continue
        # **钉种子变了必须重做**：那一段音频不可能是这个种子产的，而复用就变成了
        # 「配置里改了种子却什么也没发生」。旧 manifest 没记 seed_pins（None）时
        # 按「当时没钉」处理——现在也没钉就照样可复用，现在钉了才判重做。
        cur = audio.seed_pins_impl(seg, cfg.get("segment_seeds"))
        old_pins = tuple(take.seed_pins) if take.seed_pins is not None else (None,) * len(cur)
        if cur != old_pins:
            seed_changed.append(take.index)
            continue
        # 停顿变更判定：新 manifest（带 pause_after）留在 done，由 run() 原地无损重垫尾静音；
        # 旧 manifest（无 pause_after）不知道原来补了多长尾静音：当本段需要非默认 para_gap 停顿
        # （包括稿件显式写了 `停顿:` 或多音色换人触发 `turn_gap != para_gap`）时不能静默复用，
        # 避免换人段永远停留在旧 0.72s；常规单音色旧期（target_pause == para_gap）照常 100% 复用。
        target_pause = settings.resolve_tail_pause(seg, next_by_index.get(take.index))
        if take.pause_after is None and (
            seg.pause is not None or abs(target_pause - para_gap) > 1e-3
        ):
            pause_changed.append(take.index)
            continue
        done[take.index] = take
    if inputs_changed and not all_voice_invalidated and checked_rows:
        if affected:
            print(f"     读音表/注入表变了，重做受影响段：{'、'.join(map(str, sorted(affected)))}")
        elif any(t.get("speakable") is not None for t in checked_rows):
            print("     读音表/注入表变了，但各段合成文本不变，全部复用")
    if seed_changed:
        print(f"     钉种子变了，重做这些段：{'、'.join(map(str, sorted(seed_changed)))}")
    if seg_voice_changed:
        print(f"     段级音色变了，重做这些段：{'、'.join(map(str, sorted(seg_voice_changed)))}")
    if emo_changed:
        print(f"     情绪锚点变了，重做这些段：{'、'.join(map(str, sorted(emo_changed)))}")
    if pause_changed:
        print(f"     旧产物未记 pause_after 且需非默认停顿，重做这些段：{'、'.join(map(str, sorted(pause_changed)))}")
    return done

def _load_old_manifests_for_run(
    out_dir: Path,
    manifest_path: Path,
    shard: tuple[int, int] | None,
) -> tuple[dict | None, dict | None, str | None]:
    """读取本轮引擎守卫与增量复用所依据的旧清单（D181）。

    返回 `(primary_mf, backfill_mf, source_note)`：
    - 非分片模式（`shard is None`）：只读 `manifest_path`（即 `manifest.json`）。
    - 分片模式（`shard is not None`）：除本片 `manifest.shard-k-of-N.json` 外，还检查主清单
      `out_dir / "manifest.json"`：
      1. 只有分片清单 → 以分片清单为准（同轮分片断后续跑）；
      2. 只有主清单 → 回退读取主清单（从单卡或已合并多卡期切分片增量重配，绝不废掉未改段审听）；
      3. 两者并存：
         - 主清单严格更新（`main_mtime > shard_mtime`，如合并后跑过 `--apply-patch` 或单卡重跑，
           残留分片清单已过时）→ 仅采信主清单，忽略过时分片清单；
         - 分片清单更新（同轮分片中途断后续跑）→ 以分片清单为主，并把主清单作为 `backfill_mf`，
           仅在同引擎/模型前提下补齐**分片清单中尚未出现过的段号**（已在分片清单中的段绝不回退主清单）。
    """
    def _try_load(path: Path, label: str) -> tuple[dict | None, float | None]:
        if not path.exists():
            return None, None
        try:
            mtime = path.stat().st_mtime
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"WARN 旧 {label} 不可读，human_review 与复用记录可能丢失: {e}", file=sys.stderr)
            return None, None
        if not isinstance(data, dict):
            print(f"WARN 旧 {label} 顶层不是 JSON 对象，已忽略", file=sys.stderr)
            return None, None
        return data, mtime

    if shard is None:
        mf, _ = _try_load(manifest_path, manifest_path.name)
        return mf, None, None

    main_path = out_dir / "manifest.json"
    shard_mf, shard_mtime = _try_load(manifest_path, manifest_path.name)
    main_mf, main_mtime = _try_load(main_path, main_path.name)
    shard_lbl = f"{shard[0]}/{shard[1]}"

    if shard_mf is not None and main_mf is not None:
        assert shard_mtime is not None and main_mtime is not None
        if main_mtime > shard_mtime:
            return (
                main_mf,
                None,
                f"分片 {shard_lbl} 检测到主清单 {main_path.name} 比残留分片清单 {manifest_path.name} 更新，按主清单判定增量复用",
            )
        return (
            shard_mf,
            main_mf,
            f"分片 {shard_lbl} 沿用进行中的 {manifest_path.name}（未写入段回退复用主清单 {main_path.name}）",
        )
    if shard_mf is not None:
        return shard_mf, None, None
    if main_mf is not None:
        return (
            main_mf,
            None,
            f"分片 {shard_lbl} 复用主清单 {main_path.name} 判定增量重配（未改动段跳过）",
        )
    return None, None, None

def rerun_labels(episode: Path, cfg_path: Path | None = None) -> list[str] | None:
    """普通重跑 `tts`（不带 --force/--redo）会重配哪些**已配过**的段。纯读，零写入。

    D72（2026-10-10 伪恋期）：全局读音表改了之后，「哪些段要重配」只记在桌面端组件内存里，
    切走即丢、重配入口随之消失。这里从盘上算：判据就是 run() 自己的 `_reusable`
    （speakable 段级比对 + 钉种子 + 文本 + wav 在盘），不另写一份会漂移的判断。

    只报 manifest 里已有 take 的段：配音进行中还没轮到的段是「未配」，不是「待重配」。
    返回 None = 判不了（无 manifest / 清单不可读 / 本期引擎与当前配置不是同一个，
    例如云端配的期拿本地配置比）——拿不到可证伪信息就不定罪（判据 4）。
    """
    from .. import corrections

    if cfg_path is None:
        cfg_path = settings.active_config_path()
    mf_path = episode / "03-audio" / "manifest.json"
    try:
        old = json.loads(mf_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    base_cfg = settings.load_config(cfg_path)
    if (old.get("engine"), old.get("model")) != (base_cfg["engine"], base_cfg["model"]):
        return None
    with settings.use_voice_cfg(base_cfg):
        segs = settings.parse_script(episode / "02-script.md")
        cfg = settings.cfg_with_overlay(base_cfg, corrections.load_overlay(episode, include_pending=False))
        with contextlib.redirect_stdout(io.StringIO()):   # _reusable 的进度行是给终端看的
            done = _reusable(old, segs, episode / "03-audio", cfg)
        had_take = {int(t["index"]) for t in old.get("segments", []) if "index" in t}
        out: list[str] = []
        for idx, s in enumerate(segs):
            if s.index not in had_take:
                continue
            if s.index not in done:
                out.append(str(s.label))
                continue
            t = done[s.index]
            next_s = segs[idx + 1] if idx + 1 < len(segs) else None
            target_pause = settings.resolve_tail_pause(s, next_s)
            if t.pause_after is not None and abs(t.pause_after - target_pause) > 1e-3:
                out.append(str(s.label))
        return out

# 03.5 打点的允许维度复用 eval 的五键约束（架构设计 2.3）。
# 抄一份到这里必然分叉——评审口径只该有一个真源。
_REVIEW_ALIASES = {"voice": "voice_stability"}

def parse_review_arg(raw: str) -> dict[str, int]:
    """解析 --review 参数（纯函数）：`voice=4,prosody=3` → {"voice_stability": 4, ...}。

    越界/未知键/格式错**当场报错**（E10）：打点是人工评审的唯一入口，
    写错维度名还继续跑，会得到一份「看起来打过点」的空 manifest。
    """
    from ..eval import ALLOWED_HUMAN_REVIEW_KEYS

    out: dict[str, int] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            raise SystemExit(
                f"FAIL --review 项 '{item}' 缺 '='（格式：voice_stability=4,prosody=3,misread=4）"
            )
        k, v = item.split("=", 1)
        key = _REVIEW_ALIASES.get(k.strip(), k.strip())
        if key not in ALLOWED_HUMAN_REVIEW_KEYS:
            raise SystemExit(
                f"FAIL 未知评审维度 '{k.strip()}'。允许：{sorted(ALLOWED_HUMAN_REVIEW_KEYS)}"
                f"（另有别名：{sorted(_REVIEW_ALIASES)}）"
            )
        try:
            score = int(v.strip())
        except ValueError:
            raise SystemExit(f"FAIL 评审分 '{v.strip()}' 不是整数")
        if not 1 <= score <= 5:
            raise SystemExit(f"FAIL 评审分 {score} 越界（合法范围 1-5）")
        out[key] = score
    if not out:
        raise SystemExit("FAIL --review 没解析出任何维度")
    return out

def write_review(episode: Path, review: dict[str, int]) -> Path:
    """把 03.5 打点写进已有 manifest 的 human_review 槽位。

    独立于合成：打点发生在听完音频之后，不该触发重合成。
    **合并而不是覆盖**——一次只打 03.5 的三项、下次再补 05 的两项是正常流程。
    """
    manifest_path = episode / "03-audio" / "manifest.json"
    if not manifest_path.exists():
        raise SystemExit(f"FAIL 找不到 {manifest_path}，先跑配音再打点")
    mf = json.loads(manifest_path.read_text(encoding="utf-8"))
    merged = dict(mf.get("human_review") or {})
    merged.update(review)
    mf["human_review"] = merged
    paths.atomic_write(manifest_path, json.dumps(mf, ensure_ascii=False, indent=2))
    print(f"[OK] 打点已写入 {manifest_path}")
    for k, v in sorted(review.items()):
        print(f"     {k} = {v}")
    return manifest_path

def _seed_drifted(take: settings.Take, cfg: dict) -> bool:
    """这段音频是用**当时的全局基准**产的，而当前配置的基准已经不同。

    只回答「标注」这个问题，不回答「要不要重做」（判据不替人花钱，2026-09-13 拍板）。
    钉了种子的段由 `_reusable` 的硬判据管（钉值变了直接重做），产出与基准无关，跳过。

    旧 manifest 没记 `seed_base`（None）时返回 False——**不知道就不报**：
    拿 None 当真值会把所有旧段刷成漂移，报账就没人看了（没人看的告警等于没有）。
    """
    if take.seed_base is None:
        return False
    if (cfg.get("segment_seeds") or {}).get(str(take.label)) is not None:
        return False
    return take.seed_base != cfg.get("seed_offset", 0)

def _report_seed_drift(takes: list[settings.Take], cfg: dict) -> int:
    """基准漂移报账：全局 seed_offset 变了、旧音频还在用旧基准（本次未重做）。

    与 `_report_stale` 同源（陈旧不拦复用、不替人花钱），也同属地报出「名单 + 怎么点名」。
    两笔账分开报是因为病因不同：一个是引擎代码变了，一个是种子基准变了——
    前者该去看代码改了啥，后者该决定到底要不要换基准。
    """
    drifted = [t for t in takes if _seed_drifted(t, cfg)]
    if not drifted:
        return 0
    names = "、".join(t.label for t in drifted)
    # 基准可能改过多次，漂移段身上的值不一定唯一，报全（不能只拿第一段的值代表全部）
    bases = "/".join(str(b) for b in sorted({t.seed_base for t in drifted}))
    print(f"WARN {len(drifted)}/{len(takes)} 段是 seed_offset={bases} 时的产物，"
          f"当前基准是 {cfg.get('seed_offset', 0)}，本次未重做：{names}\n"
          f"     带着旧基准的段与新段音色不会完全一致（同一个人、不同采样）。"
          f"要重做就点名：`--redo {names}`（只做这些）/ `--redo stale`；全量用 `--force`。",
          file=sys.stderr)
    return len(drifted)

def _report_stale(takes: list[settings.Take], has_overlay: bool = False) -> int:
    """混血报账：把「旧合成逻辑产物」逐段列出来，返回陈旧段数。

    陈旧段不拦复用、也不替人花钱重做（2026-09-13 拍板），所以**这次报账就是
    整套设计的可见性本体**：2026-09-11 事故的现场日志是一堆毫无区别的
    「skip 段落 N（已有 x.xs）」。抽成函数是为了它能被 capsys 直接测。
    """
    stale = [t for t in takes if t.synth_logic != settings.SYNTH_LOGIC_VERSION]
    if not stale:
        return 0
    names = "、".join(t.label for t in stale)
    overlay_note = "     （注：本期存在 overlay 纠错段，其音频由 v6 之后的代码产出）\n" if has_overlay else ""
    print(f"WARN {len(stale)}/{len(takes)} 段是旧合成逻辑的产物（段级 synth_logic != "
          f"{settings.SYNTH_LOGIC_VERSION}，无记录的也算），本次未重做：{names}\n"
          f"{overlay_note}"
          f"     要重做就点名：`--redo {names}`（只做这些）/ `--redo stale`；全量用 `--force`。\n"
          f"     每段自己的版本在 manifest 的段级字段里（不是顶层那一份），"
          f"交片前请看这一项——旧逻辑产物与当前代码的效果不一致是可能的。",
          file=sys.stderr)
    return len(stale)

def _apply_redo(done: dict[int, settings.Take], segs: list[settings.Segment], spec: list[str],
                cfg: dict | None = None) -> list[settings.Segment]:
    """`--redo` 的语义：点名段必须重做，其余段**原样保留**（即使判据说它陈旧）。

    这是「重跑只做人类点名的段落」的唯一通道（2026-09-13 拍板）：判据负责管
    「不能复用」，花钱重做由人点名。`stale` 是关键字，展开成**会被复用且版本陈旧**
    的段（= run() 结尾会报账的那一批：旧合成逻辑产物，或种子基准漂移），
    所以 `--redo stale` 就等于「把陈旧的都重做」，但仍精确到段、不牵连别的。

    未知标签直接报错：打错一个段号会变成「静默漏做」，比多打一个字贵得多。
    """
    labels = {s.label for s in segs}
    want: set[str] = set()
    # 报错时列可用段号：按数字排（1、2、…、10），不按字典序（1、10、2）
    avail = "、".join(sorted(labels, key=lambda s: [int(p) if p.isdigit() else 0
                                                   for p in s.split(".")]))
    for tok in spec:
        if tok == "stale":
            want |= {s.label for s in segs
                     if s.index in done and (
                         done[s.index].synth_logic != settings.SYNTH_LOGIC_VERSION
                         or (cfg is not None and _seed_drifted(done[s.index], cfg)))}
        elif tok in labels:
            want.add(tok)
        else:
            raise SystemExit(f"FAIL --redo 里的 {tok!r} 不是本期的段落标签。"
                             f"可用：{avail}（或 stale = 所有陈旧段）")
    if not want:
        raise SystemExit("FAIL --redo 没点名任何段（stale 展开为空 = 没有陈旧段）")
    targets = [s for s in segs if s.label in want]
    for s in targets:
        done.pop(s.index, None)          # 点名 = 无视已有产物
    return targets

def run(episode: Path, force: bool = False, cfg_path: Path | None = None,
        review: dict[str, int] | None = None, redo: list[str] | None = None,
        force_all: bool = False, allow_engine_mix: bool = False,
        apply_patch: bool = False, _overlay: dict | None = None,
        shard: tuple[int, int] | str | None = None) -> Path:
    # force_all 归一进 force（2026-09-16 审计 F1：接线修复）。两个形参各自独立时，
    # CLI 的 `--force-all` 只置 force_all、force 仍是 False——下方复用闸
    # `if manifest_path.exists() and not force:` 照常走 _reusable，「全量重配」
    # 静默退化成增量（一段都不重配），而摩擦报错指引的正是这个开关。
    # 归一之后 `--force-all --redo` 也进互斥：全量与点名本就是两个意思。
    shard_pair: tuple[int, int] | None = None
    if shard is not None:
        if isinstance(shard, str):
            try:
                shard_pair = sharding.parse_shard_spec(shard)
            except ValueError as ex:
                raise SystemExit(f"FAIL {ex}") from ex
        elif isinstance(shard, tuple) and len(shard) == 2:
            try:
                sharding.shard_manifest_name(shard[0], shard[1])
            except ValueError as ex:
                raise SystemExit(f"FAIL {ex}") from ex
            shard_pair = (shard[0], shard[1])
        else:
            raise SystemExit(f"FAIL 非法 shard 参数：{shard!r}")

    force = force or force_all
    if force and redo:
        raise SystemExit("FAIL --force/--force-all 与 --redo 互斥：前者全量重做，后者只做点名的段")
    if apply_patch and (force or redo or review is not None):
        raise SystemExit("FAIL --apply-patch 与 --redo/--force/--force-all/--review 互斥")
    if shard_pair is not None and (review is not None or apply_patch or redo or allow_engine_mix):
        raise SystemExit("FAIL --shard 与 --review/--apply-patch/--redo/--allow-engine-mix 互斥")
    paths.require_data()
    script = episode / "02-script.md"
    if not script.exists():
        raise SystemExit(f"FAIL 找不到 {script}")

    # --review 是独立动作：听完音频后打点，不该触发重合成
    if review is not None:
        return write_review(episode, review)

    if cfg_path is None:
        cfg_path = settings.active_config_path()
    base_cfg = settings.load_config(cfg_path)
    with settings.use_voice_cfg(base_cfg):
        return _run_loaded(
            episode,
            base_cfg,
            script=script,
            cfg_path=cfg_path,
            force=force,
            redo=redo,
            force_all=force_all,
            allow_engine_mix=allow_engine_mix,
            apply_patch=apply_patch,
            _overlay=_overlay,
            shard=shard_pair,
        )

def _run_loaded(
    episode: Path,
    cfg: dict,
    *,
    script: Path,
    cfg_path: Path,
    force: bool = False,
    redo: list[str] | None = None,
    force_all: bool = False,
    allow_engine_mix: bool = False,
    apply_patch: bool = False,
    _overlay: dict | None = None,
    shard: tuple[int, int] | None = None,
) -> Path:
    segs = settings.parse_script(script)
    out_dir = episode / "03-audio"
    out_dir.mkdir(parents=True, exist_ok=True)
    if shard is not None:
        shard_k, shard_n = shard
        target_segs = sharding.shard_segments(segs, shard_k, shard_n)
        shard_idx_set: set[int] | None = {s.index for s in target_segs}
        manifest_path = out_dir / sharding.shard_manifest_name(shard_k, shard_n)
        lock_name = f".tts.shard-{shard_k}-of-{shard_n}.lock"
        progress_name = f".tts_progress.shard-{shard_k}-of-{shard_n}.json"
    else:
        target_segs = segs
        shard_idx_set = None
        manifest_path = out_dir / "manifest.json"
        lock_name = audio.SYNTH_LOCK
        progress_name = audio.PROGRESS_FILE

    # --apply-patch 流程（Spec §3.5）
    if apply_patch:
        from .. import corrections

        with corrections.apply_patch_lock(episode):
            plan = corrections.plan_apply(episode, segs, cfg)
            if not plan["pending"]:
                print("[*] 没有待应用的纠错。")
                return manifest_path
            if not plan["redo"]:
                print("[*] 待应用纠错中所有受影响段落已全部合成完成。")
                return manifest_path

            # D143：apply-patch 只重配点名的段，其余段要从已配好的音频复用。manifest 在（缺了 plan_apply 已拒）
            # 而别的段的 wav 不在时，下面的 run(redo=…) 会把它们当成未合成一起重配，拉回来就换掉人已顺听认可的音频。
            redo_labels = set(plan["redo"])
            gone = [t.get("label", str(t.get("index"))) for t in
                    json.loads(manifest_path.read_text(encoding="utf-8")).get("segments", [])
                    if t.get("label") not in redo_labels and not (out_dir / t["file"]).exists()]
            if gone:
                raise SystemExit(
                    f"FAIL --apply-patch 只该重配 {len(redo_labels)} 段，但 manifest 里另有 {len(gone)} 段的音频文件不在"
                    f"（段 {'、'.join(gone[:8])}{' …' if len(gone) > 8 else ''}）：照跑会把它们一起重配。\n"
                    "     云端换了实例：先 `python -m pipeline.cloud push <期> --with-audio` 把本地配音带上去再跑")

            # 引擎前置检查：若旧 manifest 存在且引擎不符，直接报错，避免在注定失败前烧掉 attic 快照槽位
            if manifest_path.exists():
                try:
                    cur_mf = json.loads(manifest_path.read_text(encoding="utf-8"))
                    old_pair = (cur_mf.get("engine"), cur_mf.get("model"))
                    new_pair = (cfg["engine"], cfg["model"])
                    if old_pair != new_pair:
                        raise SystemExit(
                            f"FAIL 引擎/模型变了：{old_pair[0]} → {new_pair[0]}\n"
                            f"     当前处于纠错 apply-patch 流程，但本期旧配音由 {old_pair[0]} 产出。\n"
                            f"     同一期音频的 apply 与产出该期的引擎必须同侧（Spec §3.6 侧别纪律）。\n"
                            f"     若本期为云端配音，请在云端执行：\n"
                            f"       python -m pipeline.cloud push\n"
                            f"       python -m pipeline.cloud run <期号> tts -- --apply-patch\n"
                            f"       python -m pipeline.cloud pull"
                        )
                except json.JSONDecodeError:
                    pass

            print(f"[*] 纠错计划：待重配 {len(plan['redo'])} 段（{', '.join(plan['redo'])}）")
            corrections.backup_segments(episode, plan["affected_labels"])
            patch_overlay = corrections.load_overlay(episode, include_pending=True)
            return run(
                episode,
                redo=plan["redo"],
                cfg_path=cfg_path,
                allow_engine_mix=allow_engine_mix,
                _overlay=patch_overlay,
            )

    from .. import corrections

    # 读 manifest → 合成 → 整份重写 manifest 是一次读改写：同一期同时只许一个进程做（_synth_lock）
    with audio.synth_lock(out_dir, lock_name=lock_name):
        if _overlay is not None:
            overlay = _overlay
        else:
            overlay = corrections.load_overlay(episode, include_pending=False)
        cfg = settings.cfg_with_overlay(cfg, overlay)

        # 重跑合成必须保住已有打点：manifest 是整份重写的，不先取出就会把
        # 人工评审结果抹掉（而打点是有人时成本的动作）。
        # 分片模式下除本片 manifest.shard-k-of-N.json 外，还会回退读取主 manifest.json（D181），
        # 防止从单卡/已合并多卡切到 --shard k/N 时把已审听的未改段全部重配。
        old_mf, backfill_mf, reuse_note = _load_old_manifests_for_run(out_dir, manifest_path, shard)
        if reuse_note and not force:
            print(f"[*] {reuse_note}")
        existing_review = old_mf.get("human_review") if old_mf is not None else None
        if existing_review is None and backfill_mf is not None:
            existing_review = backfill_mf.get("human_review")

        # **全量重配的摩擦**（2026-09-13 事故沉淀）。`--force` 顺手一敲就把用户已逐段
        # 审听的 40 段全部重配（本地 36 分钟 + 云端 ¥0.847），32 段「确认无问题」作废。
        # 规则早就写在 WORKFLOW §03 与 SYNTH_LOGIC_VERSION 注释里，而工具零摩擦——
        # 所以把摩擦补在工具里：全量重配得另写一个名字很长的开关。
        if force and not force_all:
            raise SystemExit(
                "FAIL `--force` 不再直接全量重配，全量请用 `--force-all`。\n"
                "     为什么加这道摩擦：全量重配 = 本期每一段都重合成 = 人耳逐段审听全部作废\n"
                "     （2026-09-13 事故：一个顺手的 --force 废掉 40 段审听）。\n"
                "     只想补点名的段：`--redo 3,7`；旧逻辑产物：`--redo stale`。")

        # 换引擎比 --force 更险：engine/model 在复用指纹里，所以**任何**跑法（连 `--redo 3,7`
        # 也一样）都会把本期旧产物全部重配——工具层没有「只换一部分引擎」的路。
        # 不能让调用方在不知情下走进去：报清楚后果，给出两条正路。
        #
        # 2026-09-13 补第三条路（三期实例）：稿子只改了一段，而改它的那天本地只有 mlx——
        # 前两条路一条要求开云端 GPU、一条要求把已审听的 39 段全部重配（人耳是最贵的资源）。
        # 缺的不是答案而是这条路本身，所以把它修成显式开关：点名段用新引擎、其余段按
        # **产出它们的那份引擎**判复用，并把混引擎事实按段序号写在 manifest 里（不静默）。
        mixing = False
        repad_only = False
        repad_done: dict[int, settings.Take] | None = None
        if old_mf is not None and not force_all:
            old_pair = (old_mf.get("engine"), old_mf.get("model"))
            new_pair = (cfg["engine"], cfg["model"])
            if old_pair != new_pair:
                if _overlay is not None:
                    raise SystemExit(
                        f"FAIL 引擎/模型变了：{old_pair[0]} → {new_pair[0]}\n"
                        f"     当前处于纠错 apply-patch 流程，但本期旧配音由 {old_pair[0]} 产出。\n"
                        f"     同一期音频的 apply 与产出该期的引擎必须同侧（Spec §3.6 侧别纪律）。\n"
                        f"     若本期为云端配音，请在云端执行：\n"
                        f"       python -m pipeline.cloud push\n"
                        f"       python -m pipeline.cloud run <期号> tts -- --apply-patch\n"
                        f"       python -m pipeline.cloud pull")
                # P0-3 / R2-P0-3：云端配音期在本地仅调整 `停顿:` / `turn_gap` 时，若按原引擎配置
                # （优先读取同目录 `voice.cloud.json` 以拿到云端独有音色）判定全段可复用且确实存在
                # 停顿变更，放行原地无损重垫，写盘时完整保留原 manifest 顶层指纹字段，不引入本地漂移。
                if shard is None and not allow_engine_mix and not redo and not force and old_pair[0] and old_pair[1]:
                    probe_cfg = {**cfg, "engine": old_pair[0], "model": old_pair[1]}
                    cloud_cand = cfg_path.with_name("voice.cloud.json")
                    if not cloud_cand.is_file():
                        alt_cloud = paths.CONFIG / "voice.cloud.json"
                        if alt_cloud.is_file():
                            cloud_cand = alt_cloud
                    if cloud_cand.is_file() and cloud_cand.resolve() != cfg_path.resolve():
                        try:
                            cloud_raw = settings.load_config(cloud_cand)
                        except (SystemExit, OSError, ValueError):
                            cloud_raw = None
                        if isinstance(cloud_raw, dict):
                            if (cloud_raw.get("engine"), cloud_raw.get("model")) == old_pair:
                                probe_cfg = settings.cfg_with_overlay(cloud_raw, overlay)
                            elif isinstance(cloud_raw.get("voices"), dict):
                                probe_cfg = {
                                    **probe_cfg,
                                    "voices": merge_voices_dict(cfg.get("voices"), cloud_raw["voices"]),
                                }
                    try:
                        with settings.use_voice_cfg(probe_cfg), contextlib.redirect_stdout(io.StringIO()):
                            probe_done = _reusable(old_mf, segs, out_dir, probe_cfg, overlay=overlay)
                    except SystemExit:
                        probe_done = {}
                    has_repad = len(probe_done) == len(segs) and any(
                        probe_done[s.index].pause_after is not None
                        and abs(
                            probe_done[s.index].pause_after
                            - settings.resolve_tail_pause(s, segs[i + 1] if i + 1 < len(segs) else None)
                        )
                        > 1e-3
                        for i, s in enumerate(segs)
                    )
                    if has_repad:
                        repad_only = True
                        repad_done = probe_done
                        print(
                            f"原地停顿重垫模式（全段复用、零合成，不启动 {new_pair[0]} 模型；"
                            f"保留原 manifest 顶层指纹 {old_pair[0]}）"
                        )
                if not repad_only and not (allow_engine_mix and redo):
                    raise SystemExit(
                        f"FAIL 引擎/模型变了：{old_pair[0]} → {new_pair[0]}\n"
                        f"     engine/model 在复用指纹里 → 本期旧产物会**全部**重配\n"
                        f"     （连 `--redo 3,7` 也一样，只换一部分引擎在本工具里没有路）。\n"
                        f"     这意味着人耳审听整期作废。三条正路，由人定：\n"
                        f"       ① 换回产出本期音频的那份 config → 只补点名的段：`--redo 3,7`\n"
                        f"       ② 确认全量重配、接受全部重听 → `--force-all`\n"
                        f"       ③ 只把点名的段换引擎，接受混引擎成片（其余段原样复用、不废审听）\n"
                        f"          → `--redo 3,7 --allow-engine-mix`")
                if not repad_only:
                    mixing = True
                    print(f"WARN 混引擎点名重做：{old_pair[0]} → {new_pair[0]}，"
                          f"只重做点名的段，其余段按 {old_pair[0]} 的指纹复用", file=sys.stderr)

        done: dict[int, settings.Take] = {}
        if repad_done is not None:
            done = repad_done
        elif old_mf is not None and not force:
            # 混引擎时复用判据要退回**旧引擎**的指纹，否则新引擎把整期判成陈旧，
            # 点名重做就变成全量重做（那正是这道开关要避的）。只回退配置指纹这一层，
            # 段级的文本/读音表/钉种子比对一字不动。
            reuse_cfg = ({**cfg, "engine": old_mf.get("engine"), "model": old_mf.get("model")}
                         if mixing else cfg)
            done = _reusable(
                old_mf, segs, out_dir, reuse_cfg, overlay=overlay, only_indices=shard_idx_set
            )
            if backfill_mf is not None and shard_idx_set is not None:
                same_engine = (
                    backfill_mf.get("engine"), backfill_mf.get("model")
                ) == (old_mf.get("engine"), old_mf.get("model"))
                if same_engine:
                    primary_indices = {
                        row.get("index")
                        for row in old_mf.get("segments", [])
                        if isinstance(row, dict)
                    }
                    missing_in_primary = shard_idx_set - primary_indices
                    if missing_in_primary:
                        backfill_done = _reusable(
                            backfill_mf, segs, out_dir, reuse_cfg, overlay=overlay,
                            only_indices=missing_in_primary,
                        )
                        done.update(backfill_done)
        if redo:
            named = _apply_redo(done, segs, redo, cfg)
            print(f"点名重做 {len(named)} 段：{'、'.join(s.label for s in named)}")
        mixed_from = sorted(set(range(1, len(segs) + 1)) - set(done)) if mixing else []

        miss = qc_readback.unmeasured_titles([s.text for s in segs])
        if miss:
            print(f"WARN 歌名 {'、'.join(miss)} 在 voice.json 的 titles 里没有实测时长"
                  f"（值为 null），按 cpm 估算——cpm 估英日歌名会高估 1.5-2 倍，"
                  f"可能触发时长门禁误杀。试音补测："
                  f"python -m pipeline.tts probe \"{' '.join(miss)}\"", file=sys.stderr)

        engine: backend.Engine | None = None
        takes: list[settings.Take] = []
        t0 = time.perf_counter()
        # R2-P2-1：--redo / --apply-patch 跳过非点名段的停顿重垫时，不提前刷新 script_vo_hash，
        # 避免下游 verify_script_vo_hash 误以为全部停顿已同步到位。
        deferred_repad = bool(redo or _overlay is not None) and any(
            s.index in done
            and done[s.index].pause_after is not None
            and abs(
                done[s.index].pause_after
                - settings.resolve_tail_pause(s, segs[i + 1] if i + 1 < len(segs) else None)
            )
            > 1e-3
            for i, s in enumerate(segs)
        )
        vo_hash = (
            old_mf["script_vo_hash"]
            if deferred_repad and old_mf is not None and old_mf.get("script_vo_hash")
            else compute_script_vo_hash(script)
        )

        # 这一轮要真合成的段（D87 进度落盘）。一段都不合成就不写——别把上一轮的「已重配」冲掉
        queue = [str(s.label) for s in target_segs if s.index not in done]

        _FP_KEYS = ("engine", "model", "ref_audio", "icl_anchor_audio", "readings", "injections", "synth_logic")

        def _mixed_note(rows: list[settings.Take]) -> dict:
            """混引擎成片的按段报账（不静默）。

            两边都要写：没有它，顶层 engine 就变成一个会把读者骗到的数字——它只代表
            「最后一次写入这份 manifest 的引擎」，而那一期里其实混着两个引擎。
            R2-P0-2：`--force-all` 全量洗成单一引擎时必须清空；同引擎局部重配时把新合成
            段号迁入当前引擎，归并为单一引擎时自动移除 `_mixed_engine`。
            """
            if force_all:
                return {}
            if mixing:
                return {"_mixed_engine": {
                    old_mf.get("engine"): sorted(set(done)),
                    cfg["engine"]: mixed_from,
                }}
            old_mixed = old_mf.get("_mixed_engine") if old_mf is not None else None
            if not isinstance(old_mixed, dict) or not old_mixed:
                return {}
            if repad_only or not queue:
                return {"_mixed_engine": old_mixed}
            valid_idx = {r.index for r in rows}
            synthesized_now = {t.index for t in takes if t.index not in done}
            updated: dict[str, list[int]] = {}
            for eng_name, idxs in old_mixed.items():
                kept = sorted({int(i) for i in (idxs or ()) if int(i) in valid_idx and int(i) not in synthesized_now})
                if kept:
                    updated[str(eng_name)] = kept
            cur_eng = str(cfg["engine"])
            merged_cur = sorted(set(updated.get(cur_eng, ())) | (synthesized_now & valid_idx))
            if merged_cur:
                updated[cur_eng] = merged_cur
            return {"_mixed_engine": updated} if len(updated) > 1 else {}

        def _save_manifest():
            # **中途写盘也要带上还没走到的可复用段**（2026-10-13《束胸力学》实测）。此前只写已处理的
            # `takes`：每段合成完都写一次，进程在第 k 段被中断（SIGINT/SIGKILL）时 manifest 就截断在 k-1，
            # k 之后完好的段丢了记录，下一轮全当缺席重配——一期里连续三次中断，没点名的段 8/9/10/12
            # 被白配（同文本同种子，产出逐毫秒一致，只是白花时间），面板排队里冒出 13–17。
            # `done` 只装「可复用」的段（点名重做的已被 _apply_redo 摘掉），所以补进来的都是对得上现稿的。
            seen = {t.index for t in takes}
            rows = sorted([*takes, *(t for i, t in done.items() if i not in seen)], key=lambda t: t.index)
            total = sum(t.duration for t in rows)
            fp_block = (
                {k: old_mf[k] for k in _FP_KEYS if k in old_mf}
                if repad_only and old_mf is not None
                else _voice_fingerprint(cfg)
            )
            shard_block = (
                {
                    "shard": {
                        "index": shard[0],
                        "total": shard[1],
                        "expected_total_segments": len(segs),
                        "segment_indices": [s.index for s in target_segs],
                    }
                }
                if shard is not None
                else {}
            )
            # 原子写（2026-08-16 审计 2-27）：写一半崩溃的 manifest 会让下次重跑在
            # json.loads 上裸抛，比「没有 manifest」更难办
            paths.atomic_write(
                manifest_path,
                json.dumps(
                    {
                        "script_vo_hash": vo_hash,
                        **fp_block,
                        **shard_block,
                        "total_duration": round(total, 3),
                        # 03.5/05 人工打点槽位（架构设计 2.3）：eval 从这里取主观分。
                        # 无打点时为 null——**不是 0 分**，缺失与低分必须可区分（E10）。
                        "human_review": existing_review,
                        **_mixed_note(rows),
                        # 每段自带 synth_logic（段级）。顶层这个值只是「最后一次写入者的版本」，
                        # **混血一期里新老交替时它一定是新的**，别拿它判混血（见 run() 结尾报账）。
                        "segments": [asdict(t) for t in rows],
                    },
                    ensure_ascii=False, indent=2,
                ),
            )

        prog = audio.Progress(out_dir / progress_name, queue) if queue else None
        audio.set_active_progress(prog)
        skipped_repad: list[str] = []
        try:
            for idx, seg in enumerate(segs):
                if shard_idx_set is not None and seg.index not in shard_idx_set:
                    continue
                next_seg = segs[idx + 1] if idx + 1 < len(segs) else None
                target_pause = settings.resolve_tail_pause(seg, next_seg)
                if seg.index in done:
                    t = done[seg.index]
                    needs_repad = t.pause_after is not None and abs(t.pause_after - target_pause) > 1e-3
                    if needs_repad and not redo and _overlay is None:
                        old_p = t.pause_after
                        wav_path = out_dir / t.file
                        audio.repad_tail(wav_path, old_p, target_pause)
                        t.pause_after = target_pause
                        t.duration = round(qc_readback.probe_duration(wav_path), 3)
                        takes.append(t)
                        _save_manifest()
                        print(
                            f"repad 段落 {seg.label}（停顿 {old_p:.2f}s → {target_pause:.2f}s，"
                            f"免重配，{t.duration:.1f}s）"
                        )
                        continue
                    if needs_repad:
                        # P0-2：--redo / --apply-patch 严格遵守「只动点名段」契约，
                        # 不顺手覆写未点名段的 wav（它们不在 attic 备份范围内）。
                        skipped_repad.append(str(seg.label))
                    # 陈旧段也照旧复用，但跳过这一行必须把「这是旧逻辑产物」写在脸上——
                    # 2026-09-11 那次事故的现场日志就是一堆毫无区别的「skip 段落 N（已有 x 秒）」。
                    tag = ("，**旧合成逻辑产物 v%s**" % t.synth_logic
                           if t.synth_logic != settings.SYNTH_LOGIC_VERSION else "")
                    takes.append(t)
                    print(f"skip 段落 {seg.label}（已有 {t.duration:.1f}s{tag}）")
                    continue
                if engine is None:
                    print(f"载入 {backend.display_model_ref(cfg)} …")
                    engine = backend.create_engine(cfg)
                dest = out_dir / f"seg-{seg.index:02d}.wav"
                prog.begin(str(seg.label))
                seg_to_render = (
                    seg if seg.pause == target_pause else replace(seg, pause=target_pause)
                )
                take = audio.render_segment(engine, seg_to_render, dest)
                takes.append(take)
                _save_manifest()
                if shard is None:
                    corrections.mark_segment_done(episode, str(seg.label))
                prog.finish(str(seg.label))
                vtag = f" [{take.voice}]" if take.voice else ""
                print(f"OK   段落 {seg.label}{vtag}  {take.duration:5.1f}s  CER {take.cer:4.0%}  "
                      f"{take.attempts} 次  {seg.text[:20]}…")
        except BaseException as ex:
            if prog is not None:
                prog.end(ex)
            raise
        finally:
            audio.set_active_progress(None)
        if prog is not None:
            prog.end()
        if skipped_repad:
            print(
                f"WARN --redo/--apply-patch 仅改动点名段，以下非点名段的停顿变更未原地重垫："
                f"{'、'.join(skipped_repad)}；稍后普通重跑 `python -m pipeline.tts {episode}` 即可无损同步停顿。",
                file=sys.stderr,
            )

        total = sum(t.duration for t in takes)
        _save_manifest()
        print("-" * 60)
        shard_tag = f"（分片 {shard[0]}/{shard[1]}）" if shard is not None else ""
        print(f"OK {len(takes)} 段{shard_tag}，总时长 {total / 60:.1f} 分钟，"
              f"耗时 {time.perf_counter() - t0:.0f}s → {manifest_path}")
        stale = [] if shard is not None else audio.stale_downstream(episode, [asdict(t) for t in takes])
        if stale:
            print("WARN 本次配音改了段时长，下游排片已脏：\n"
                  + "".join(f"     {s}\n" for s in stale)
                  + f"     渲染前必须清算：跑 `python -m pipeline.clips {episode} --refit`"
                    f" 把差额吸进末片（人改过的 start/source 不动）；差额过大 refit 会拒绝，"
                    f"那就整条重跑 `python -m pipeline.clips {episode}` 并重走 05。",
                  file=sys.stderr)
        skipped = [t for t in takes if t.qc_skip]
        if skipped:
            print(f"WARN {len(skipped)} 段 ASR 盲区豁免（回读稳定失真，CER 不可用）："
                  f"{', '.join(t.label for t in skipped)}。"
                  f"成片交人前必须人耳听一遍这些段。", file=sys.stderr)
        # 混血报账（2026-09-13）：陈旧段不拦复用、也不替人花钱重做，但绝不允许静静留下。
        has_ov = bool(overlay.get("injections") or overlay.get("segment_seeds"))
        _report_stale(takes, has_overlay=has_ov)
        _report_seed_drift(takes, cfg)
        return manifest_path

def probe(text: str, cfg_path: Path | None, dest: Path, ref: Path | None = None,
          seed: int = 0, voice: str | None = None, emotion: str | None = None) -> None:
    """试音：单句生成 + 回读，用来比较引擎、参考干声与情绪锚点。

    选音色是 Phase 0 的一次性动作，不进每期循环。

    `seed` 默认 0：比参考音色时固定住随机源，两次试音只差参考干声这一个变量。
    要比种子（同一段在首次 attempt 用的 `seed_offset`、重试用的
    `attempt*1000 + 段号 + seed_offset` 下的表现）就显式传——
    传 `seed_offset` 得到的就是那一期该段首次真正会用的种子。
    """
    if ref is not None and voice is not None:
        raise SystemExit("FAIL --voice 与 --ref 互斥：前者按 voices 表取音色，后者临时指定干声文件")
    if ref is not None and emotion is not None:
        raise SystemExit("FAIL --emotion 与 --ref 互斥：临时干声试音不套用默认音色的情绪锚点")
    cfg = settings.load_config(settings.active_config_path() if cfg_path is None else cfg_path)
    if voice is not None:
        settings.resolve_voice(cfg, voice)
    emo_params: dict | None = None
    if emotion is not None:
        emo_name, emo_params = settings.resolve_emotion(cfg, emotion)
        if settings.norm_voice(voice) is not None and settings.emotion_anchor_pair(emo_name, emo_params)[0]:
            print(
                f"WARN 命名音色 '{voice}' 不继承默认音色的情绪锚点（--emotion {emo_name} 仅作用于默认音色）",
                file=sys.stderr,
            )
    if ref is not None:
        # 显式 --ref 试别的参考音时，清掉原音色的 ICL 锚点，避免把 seg6 锚点混进新音色试音
        cfg = {
            **cfg,
            "ref_audio": str(ref),
            "ref_text": settings.ref_text_for(ref),
            "icl_anchor_audio": None,
            "icl_anchor_text": None,
        }
    with settings.use_voice_cfg(cfg):
        engine = backend.create_engine(cfg)
        t0 = time.perf_counter()
        # speakable 要按试音引擎自己的语法渲染拼音直注（SHI4JIE4 vs shìjiè），
        # 否则试音喂的文本与真实 run 不一致，比音色就比错了对象（审计 F13）
        synth_kw: dict = {}
        if emo_params is not None:
            synth_kw["emo_params"] = emo_params
        if voice is not None:
            synth_kw["voice"] = voice
        engine.synthesize(settings.speakable(text, engine.kind), dest, attempt=1, seed=seed, **synth_kw)
        dur = qc_readback.probe_duration(dest)
        heard = qc_readback.transcribe(dest)
        edits, err = qc_readback.cer(text, heard)
        print(f"{dest}  {dur:.2f}s  {dur / (time.perf_counter() - t0):.2f}× 实时")
        print(f"  回读差 {edits} 音节（CER {err:.0%}）：{heard}")

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--daemon-status", action="store_true",
                    help="查询本地 MLX 配音短保活守护进程状态（存活/加载模型/剩余保活）")
    ap.add_argument("--daemon-stop", action="store_true",
                    help="立即停止本地 MLX 配音短保活守护进程并释放模型内存")
    sub = ap.add_subparsers(dest="cmd")

    r = sub.add_parser("run", help="给一期稿件配音（默认命令）")
    r.add_argument("episode", type=Path)
    r.add_argument("--force", action="store_true",
                   help="已改名：全量重配必须写 --force-all（这条仍然报错，见 run()）")
    r.add_argument("--force-all", action="store_true",
                   help="全量重配（本期每一段都重合成；人耳逐段审听会全部作废，动手前先问人）")
    r.add_argument("--config", type=Path, default=None)
    r.add_argument("--review", type=str, default=None,
                   help="写入 03.5 结构化打点（如 voice=4,prosody=3,misread=4），不触发重合成")
    r.add_argument("--redo", type=str, default=None,
                   help="只重做点名段（逗号分隔的段号，如 11,12.3）；其余段原样保留。"
                        "传 stale = 重做所有旧合成逻辑的段")
    r.add_argument("--apply-patch", action="store_true",
                   help="增量应用 03-audio/corrections.json 中的待处理纠错（与 --redo/--force/--force-all/--review 互斥）")
    r.add_argument("--allow-engine-mix", action="store_true",
                   help="只把 --redo 点名的段换成当前 config 的引擎，其余段按产出它们的"
                        "旧引擎复用（接受一期里混两个引擎的成片；否则换引擎只能全量重配）。"
                        "混的段号会写进 manifest 的 _mixed_engine")

    r.add_argument("--shard", type=str, default=None,
                   help="多卡分片模式（1-based k/N，如 1/3）：按原段号切片，输出独立 manifest.shard-k-of-N.json，"
                        "与 --review/--apply-patch/--redo/--allow-engine-mix 互斥")
    r.add_argument("--clear-stale-lock", action="store_true",
                   help="只清 03-audio/.apply_patch.lock：锁里的 pid 已不存在才清，还活着就拒（不配音）")

    m = sub.add_parser("merge-shards", help="无损合并多卡分片清单 manifest.shard-*-of-*.json 为主 manifest.json")
    m.add_argument("episode", type=Path)
    m.add_argument("--shards", type=int, default=None,
                   help="期望的分片总数 N（可选额外校验；存在旧拆法残留时定向合并 *-of-N.json）")
    m.add_argument("--cleanup", action="store_true",
                   help="合并成功写盘后清理本次合并的分片清单 manifest.shard-*-of-N.json")

    p = sub.add_parser("probe", help="单句试音")
    p.add_argument("text")
    p.add_argument("--config", type=Path, default=None)
    p.add_argument("--out", type=Path, default=paths.VOICE / "probe" / "probe.wav")
    p.add_argument("--ref", type=Path, help="临时换参考干声（相对仓库根），用于比音色")
    p.add_argument("--voice", type=str, default=None,
                   help="按 config/voice.json 的 voices 表指定命名音色试音（与 --ref 互斥）")
    p.add_argument("--emotion", type=str, default=None,
                   help="按 config/voice.json 的 emotions 表指定情绪锚点试音（与 --ref 互斥）")
    p.add_argument("--seed", type=int, default=0,
                   help="合成种子（默认 0）。比种子时：单句段传 1000+段号+seed_offset；"
                        "逐句段传 1000+段号*100+句序+seed_offset（段号、句序与稿件一致）")

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] not in {
        "run", "probe", "merge-shards", "-h", "--help", "--daemon-status", "--daemon-stop"
    }:
        raw_argv = ["run", *raw_argv]
    a = ap.parse_args(raw_argv)

    if a.daemon_status or a.daemon_stop:
        if a.daemon_status and a.daemon_stop:
            raise SystemExit("FAIL --daemon-status 与 --daemon-stop 互斥")
        if a.cmd is not None:
            raise SystemExit("FAIL --daemon-status/--daemon-stop 不能与配音子命令同用")
        if a.daemon_status:
            print(tts_daemon.format_daemon_status(tts_daemon.daemon_status()))
        else:
            print(tts_daemon.format_daemon_stop(tts_daemon.daemon_stop()))
        return 0

    if a.cmd == "probe":
        if a.emotion is not None:
            probe(a.text, a.config, a.out, a.ref, a.seed, voice=a.voice, emotion=a.emotion)
        else:
            probe(a.text, a.config, a.out, a.ref, a.seed, voice=a.voice)
    elif a.cmd == "merge-shards":
        sharding.merge_shards(a.episode, expected_total=a.shards, cleanup=bool(a.cleanup))
    elif a.cmd is None:
        ap.print_help()
        return 2
    elif a.clear_stale_lock:
        if a.force or a.force_all or a.review or a.redo or a.apply_patch or a.shard:
            raise SystemExit("FAIL --clear-stale-lock 只清锁，不与 --redo / --apply-patch / --review / --shard 等同用")
        from .. import corrections

        return corrections.clear_stale_apply_lock(a.episode)
    else:
        run(a.episode, a.force, a.config,
            parse_review_arg(a.review) if a.review else None,
            redo=[t for t in re.split(r"[,\s]+", a.redo) if t] if a.redo else None,
            force_all=a.force_all, allow_engine_mix=a.allow_engine_mix,
            apply_patch=a.apply_patch,
            shard=a.shard)
    return 0
