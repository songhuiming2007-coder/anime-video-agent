"""多卡分片规格解析、分片切分、WAV 实测校验与无损清单合并（D178）。"""

from __future__ import annotations
import copy
import json
import math
import re
import sys
from pathlib import Path
from .. import ffmpeg_env, paths  # 必须在任何 HF 库之前，把模型缓存钉到 SSD
from ..align import compute_script_vo_hash
from . import settings, audio


# ---------- 多卡分片（D178：--shard k/N + merge-shards） ----------

_SHARD_SPEC_RE = re.compile(r"^([1-9]\d*)/([1-9]\d*)$")

_MERGE_FP_KEYS: tuple[str, ...] = (
    "engine",
    "model",
    "ref_audio",
    "icl_anchor_audio",
    "readings",
    "injections",
    "synth_logic",
)

def parse_shard_spec(raw: str) -> tuple[int, int]:
    """解析 1-based 分片规格 `k/N`（纯函数）：要求 `1 <= k <= N`，非法输入抛 ValueError。"""
    s = str(raw or "").strip()
    m = _SHARD_SPEC_RE.fullmatch(s)
    if not m:
        raise ValueError(f"非法分片规格 {raw!r}（须为 1-based 的 k/N，例如 1/3，且 k、N 为正整数）")
    k, n = int(m.group(1)), int(m.group(2))
    if k > n:
        raise ValueError(f"非法分片规格 {raw!r}：分片序号 {k} 大于总片数 {n}（须满足 1 <= k <= N）")
    return k, n

def shard_manifest_name(shard_index: int, shard_total: int) -> str:
    """分片独立清单文件名（纯函数）：`manifest.shard-k-of-N.json`，绝不与主 `manifest.json` 冲突。"""
    if (
        not isinstance(shard_index, int)
        or not isinstance(shard_total, int)
        or isinstance(shard_index, bool)
        or isinstance(shard_total, bool)
        or shard_index < 1
        or shard_total < 1
        or shard_index > shard_total
    ):
        raise ValueError(f"非法分片参数 ({shard_index}, {shard_total})，须满足 1 <= k <= N")
    return f"manifest.shard-{shard_index}-of-{shard_total}.json"

def shard_segments(segs: list[settings.Segment] | tuple[settings.Segment, ...], shard_index: int, shard_total: int) -> list[settings.Segment]:
    """将全量段落按均衡连续块切出第 `shard_index/shard_total` 片（纯函数）。

    保持每段原始 `index` / `label` / `text` / `pause` / `voice` 完整不变：
    - `N=1` 返回全量段落；
    - `N > len(segs)` 时前 `len(segs)` 片各 1 段、后续片返回空列表；
    - `1..N` 顺次拼接严格等于原 `segs`，无缺失、无重复。
    """
    shard_manifest_name(shard_index, shard_total)  # 复用边界校验
    base, rem = divmod(len(segs), shard_total)
    start = (shard_index - 1) * base + min(shard_index - 1, rem)
    size = base + (1 if shard_index <= rem else 0)
    return list(segs[start : start + size])

def _validate_merged_segment_row(row: object, seg: settings.Segment, shard_label: str) -> None:
    """校验单条分片段落元数据完整性（纯函数），缺字段、非有限数（NaN/Inf）或失配即抛 ValueError。"""
    if not isinstance(row, dict):
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 元数据不是对象")
    if str(row.get("label")) != str(seg.label):
        raise ValueError(
            f"分片 {shard_label} index={seg.index} 标签不匹配（清单 {row.get('label')!r} vs 稿件 {seg.label!r}）"
        )
    if row.get("text") != seg.text:
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 文本与当前 02-script.md 不一致")
    expected_file = f"seg-{seg.index:02d}.wav"
    if row.get("file") != expected_file:
        raise ValueError(
            f"分片 {shard_label} 段落 {seg.label} 音频文件名异常（清单 {row.get('file')!r} vs 期望 {expected_file!r}）"
        )
    dur = row.get("duration")
    if isinstance(dur, bool) or not isinstance(dur, (int, float)) or not math.isfinite(float(dur)) or float(dur) <= 0:
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 缺少有效 duration（{dur!r}）")
    cer_val = row.get("cer")
    if (
        isinstance(cer_val, bool)
        or not isinstance(cer_val, (int, float))
        or not math.isfinite(float(cer_val))
        or float(cer_val) < 0
    ):
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 缺少有效 cer（{cer_val!r}）")
    attempts = row.get("attempts")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 1:
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 缺少有效 attempts（{attempts!r}）")
    sents = row.get("sentences")
    if not isinstance(sents, list) or not sents:
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 缺少非空 sentences 句级元数据")
    for s_idx, s_item in enumerate(sents, 1):
        if not isinstance(s_item, dict):
            raise ValueError(f"分片 {shard_label} 段落 {seg.label} 第 {s_idx} 句元数据不是对象")
        s_txt = s_item.get("text")
        s_start = s_item.get("start")
        s_dur = s_item.get("duration")
        if not isinstance(s_txt, str) or not s_txt:
            raise ValueError(f"分片 {shard_label} 段落 {seg.label} 第 {s_idx} 句缺少文本")
        if (
            isinstance(s_start, bool)
            or not isinstance(s_start, (int, float))
            or not math.isfinite(float(s_start))
            or float(s_start) < 0
        ):
            raise ValueError(f"分片 {shard_label} 段落 {seg.label} 第 {s_idx} 句 start 非法（{s_start!r}）")
        if (
            isinstance(s_dur, bool)
            or not isinstance(s_dur, (int, float))
            or not math.isfinite(float(s_dur))
            or float(s_dur) <= 0
        ):
            raise ValueError(f"分片 {shard_label} 段落 {seg.label} 第 {s_idx} 句 duration 非法（{s_dur!r}）")
    seeds_used = row.get("seeds_used")
    if (
        not isinstance(seeds_used, list)
        or not seeds_used
        or any(isinstance(x, bool) or not isinstance(x, int) for x in seeds_used)
    ):
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 缺少有效 seeds_used（{seeds_used!r}）")
    sl = row.get("synth_logic")
    if isinstance(sl, bool) or not isinstance(sl, int):
        raise ValueError(f"分片 {shard_label} 段落 {seg.label} 缺少有效 synth_logic（{sl!r}）")
    if "seed_base" in row and row["seed_base"] is not None:
        sb = row["seed_base"]
        if isinstance(sb, bool) or not isinstance(sb, int):
            raise ValueError(f"分片 {shard_label} 段落 {seg.label} 的 seed_base 非法（{sb!r}）")

def merge_shard_manifests(
    shard_docs: list[tuple[int, int, dict]] | tuple[tuple[int, int, dict], ...],
    segs: list[settings.Segment] | tuple[settings.Segment, ...],
    *,
    expected_vo_hash: str,
    existing_files: dict[str, int],
    existing_wav_durations: dict[str, float] | None = None,
    existing_review: dict | None = None,
    expected_total_shards: int | None = None,
) -> dict:
    """确定性无损合并全部分片清单（纯函数）。

    严守以下校验（任一项不过即抛 ValueError，绝不产出残缺 manifest）：
    1. 分片覆盖完整 `1..N`、总数一致、无重复分片号；
    2. 全部分片 `script_vo_hash` 与当前稿件一致，7 项音色/配置/逻辑指纹与 `seed_base` 完全一致（零混血）；
    3. 全部分片段落无重复冲突、无越界段号、完整覆盖 `segs` 无缺失；
    4. 每段元数据完整且对应 `seg-XX.wav` 真实存在、非空，且当提供 `existing_wav_durations` 时实测
       WAV 时长与清单 `duration` 偏差 ≤ `SHARD_WAV_DURATION_TOL_S`（0.15s，S1/N1）。
    """
    if not shard_docs:
        raise ValueError("未找到任何分片清单 manifest.shard-*-of-*.json")

    totals: set[int] = set()
    for k, n, _doc in shard_docs:
        shard_manifest_name(k, n)
        totals.add(n)
    if len(totals) != 1:
        raise ValueError(
            f"检测到多种分片总数（{sorted(totals)}），目录中混有不同拆法残留分片；请清理旧分片清单或指定 --shards N 后重试"
        )
    total = next(iter(totals))
    if expected_total_shards is not None and total != expected_total_shards:
        raise ValueError(f"期望合并 {expected_total_shards} 份分片，实际目录中为 {total} 份分片")

    by_shard: dict[int, dict] = {}
    for k, n, doc in shard_docs:
        if k in by_shard:
            raise ValueError(f"分片编号重复：{k}/{n}")
        if not isinstance(doc, dict):
            raise ValueError(f"分片 {k}/{n} 清单顶层不是 JSON 对象")
        by_shard[k] = doc

    missing_shards = [k for k in range(1, total + 1) if k not in by_shard]
    if missing_shards:
        miss_str = "、".join(f"{k}/{total}" for k in missing_shards)
        raise ValueError(f"缺少分片：{miss_str}（共需 {total} 份），拒绝产出残缺 manifest.json")

    seg_by_index = {s.index: s for s in segs}
    base_doc = by_shard[1]
    base_fp: dict = {}
    for fp_k in _MERGE_FP_KEYS:
        if fp_k != "icl_anchor_audio" and base_doc.get(fp_k) is None:
            raise ValueError(f"分片 1/{total} 缺少必要指纹字段 {fp_k}")
        base_fp[fp_k] = base_doc.get(fp_k)

    merged_by_index: dict[int, dict] = {}
    seen_from: dict[int, int] = {}
    seed_bases: set[int] = set()
    rows_without_seed_base = 0

    for k in range(1, total + 1):
        doc = by_shard[k]
        s_lbl = f"{k}/{total}"
        if doc.get("script_vo_hash") != expected_vo_hash:
            raise ValueError(
                f"分片 {s_lbl} 的稿件指纹 script_vo_hash 漂移"
                f"（分片 {doc.get('script_vo_hash')!r} vs 当前稿件 {expected_vo_hash!r}），拒绝合并"
            )
        if doc.get("_mixed_engine"):
            raise ValueError(f"分片 {s_lbl} 包含混引擎标记 _mixed_engine，拒绝合并")
        for fp_k in _MERGE_FP_KEYS:
            if doc.get(fp_k) != base_fp[fp_k]:
                raise ValueError(
                    f"分片 {s_lbl} 与 1/{total} 指纹不一致"
                    f"（{fp_k}: {doc.get(fp_k)!r} vs {base_fp[fp_k]!r}），拒绝混血合并"
                )
        shard_meta = doc.get("shard")
        if shard_meta is not None:
            if not isinstance(shard_meta, dict):
                raise ValueError(f"分片 {s_lbl} 的 shard 元数据非法")
            if shard_meta.get("index") != k or shard_meta.get("total") != total:
                raise ValueError(
                    f"分片 {s_lbl} 内部 shard 声明不符（{shard_meta.get('index')}/{shard_meta.get('total')}）"
                )
            exp_n = shard_meta.get("expected_total_segments")
            if exp_n is not None and exp_n != len(segs):
                raise ValueError(
                    f"分片 {s_lbl} 记录的总段数（{exp_n}）与当前稿件段数（{len(segs)}）不一致"
                )

        rows = doc.get("segments")
        if not isinstance(rows, list):
            raise ValueError(f"分片 {s_lbl} 缺少 segments 列表")
        expected_shard_indices = {s.index for s in shard_segments(segs, k, total)}
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError(f"分片 {s_lbl} 存在非对象段落记录")
            raw_idx = row.get("index")
            if isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
                raise ValueError(f"分片 {s_lbl} 存在非法段号 index={raw_idx!r}")
            if raw_idx in seen_from:
                raise ValueError(
                    f"段号重复冲突：index={raw_idx} 同时出现在分片 {seen_from[raw_idx]}/{total} 与 {s_lbl}"
                )
            if raw_idx not in seg_by_index or raw_idx not in expected_shard_indices:
                raise ValueError(f"分片 {s_lbl} 包含不属于本片的段号 index={raw_idx}")
            seg = seg_by_index[raw_idx]
            _validate_merged_segment_row(row, seg, s_lbl)
            fname = f"seg-{seg.index:02d}.wav"
            fsize = existing_files.get(fname)
            if fsize is None or fsize <= 0:
                raise ValueError(f"分片 {s_lbl} 段落 {seg.label} 缺少有效音频文件 {fname}")
            if existing_wav_durations is not None:
                wav_dur = existing_wav_durations.get(fname)
                if wav_dur is None or not math.isfinite(wav_dur) or wav_dur <= 0:
                    raise ValueError(f"分片 {s_lbl} 段落 {seg.label} 音频文件 {fname} 实测时长无效（{wav_dur!r}）")
                declared = float(row["duration"])
                if abs(wav_dur - declared) > settings.SHARD_WAV_DURATION_TOL_S:
                    raise ValueError(
                        f"分片 {s_lbl} 段落 {seg.label} 音频文件 {fname} 实测时长 {wav_dur:.3f}s "
                        f"与清单声明 {declared:.3f}s 偏差超过 {settings.SHARD_WAV_DURATION_TOL_S:.2f}s，"
                        "疑似音频被旧槽位覆盖或截断，拒绝合并"
                    )
            if "seed_base" in row and row["seed_base"] is not None:
                seed_bases.add(int(row["seed_base"]))
            else:
                rows_without_seed_base += 1
            seen_from[raw_idx] = k
            merged_by_index[raw_idx] = copy.deepcopy(row)

    missing_idxs = sorted(set(seg_by_index) - set(merged_by_index))
    if missing_idxs:
        miss_labels = "、".join(seg_by_index[i].label for i in missing_idxs[:10])
        more = "…" if len(missing_idxs) > 10 else ""
        raise ValueError(
            f"分片合并校验失败，缺少 {len(missing_idxs)} 段（段落 {miss_labels}{more}），拒绝产出残缺 manifest.json"
        )

    if len(seed_bases) > 1 or (seed_bases and rows_without_seed_base > 0):
        raise ValueError(
            f"分片间 seed_base 不一致（检测到 {sorted(seed_bases)}"
            + (f" 与 {rows_without_seed_base} 段缺省" if rows_without_seed_base else "")
            + "），请对齐各槽位 config/voice.cloud.json 的 seed_offset 后重试"
        )

    ordered_rows = [merged_by_index[s.index] for s in segs]
    total_dur = round(sum(float(r["duration"]) for r in ordered_rows), 3)
    return {
        "script_vo_hash": expected_vo_hash,
        **base_fp,
        "total_duration": total_dur,
        "human_review": existing_review,
        "segments": ordered_rows,
    }

def _probe_wav_duration(path: Path) -> float | None:
    """实测 PCM WAV 真实秒数 `nframes / framerate`（不依赖 ffmpeg/ffprobe）；损坏或空文件返回 None。"""
    import wave

    if not path.is_file() or path.stat().st_size <= 0:
        return None
    try:
        with wave.open(str(path), "rb") as w:
            nframes = w.getnframes()
            framerate = w.getframerate()
            if nframes <= 0 or framerate <= 0:
                return None
            dur = nframes / framerate
            return dur if math.isfinite(dur) and dur > 0 else None
    except (OSError, wave.Error, EOFError):
        return None

def merge_shards(
    episode: Path,
    *,
    expected_total: int | None = None,
    cleanup: bool = False,
) -> Path:
    """将 `03-audio/manifest.shard-*-of-*.json` 无损合并为正式 `03-audio/manifest.json`。

    任一项校验（缺分片、缺段、重复冲突、指纹/seed_base 漂移、音频缺失/损坏/实测时长失配）
    不通过即诚实失败退出，绝不写入或覆写主 `manifest.json`。
    当显式传入 `expected_total` 时，仅合并 `*-of-{expected_total}.json` 并 WARN 提示旧拆法残留。
    """
    paths.require_data()
    script = episode / "02-script.md"
    if not script.exists():
        raise SystemExit(f"FAIL 找不到 {script}")
    out_dir = episode / "03-audio"
    if not out_dir.is_dir():
        raise SystemExit(f"FAIL 找不到音频目录 {out_dir}")

    segs = settings.parse_script(script)
    vo_hash = compute_script_vo_hash(script)
    manifest_path = out_dir / "manifest.json"

    with audio.synth_lock(out_dir):
        all_shard_files: list[tuple[int, int, Path]] = []
        for p in sorted(out_dir.iterdir()):
            m = settings.SHARD_MANIFEST_RE.fullmatch(p.name)
            if m and p.is_file():
                all_shard_files.append((int(m.group(1)), int(m.group(2)), p))
        if not all_shard_files:
            raise SystemExit(f"FAIL {out_dir} 下未找到任何分片清单 manifest.shard-*-of-*.json")

        if expected_total is not None:
            matched_files = [item for item in all_shard_files if item[1] == expected_total]
            stale_files = [item for item in all_shard_files if item[1] != expected_total]
            if matched_files:
                if stale_files:
                    stale_names = "、".join(p.name for _, _, p in stale_files[:6])
                    more = "…" if len(stale_files) > 6 else ""
                    print(
                        f"WARN 检测到旧拆法残留分片清单（{stale_names}{more}），"
                        f"本次按 --shards {expected_total} 仅合并 *-of-{expected_total}.json",
                        file=sys.stderr,
                    )
                shard_files = matched_files
            else:
                shard_files = all_shard_files
        else:
            shard_files = all_shard_files

        shard_docs: list[tuple[int, int, dict]] = []
        for k, n, p in shard_files:
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as ex:
                raise SystemExit(f"FAIL 分片清单 {p.name} 不可读或不是合法 JSON：{ex}") from ex
            shard_docs.append((k, n, doc))

        existing_files: dict[str, int] = {}
        existing_wav_durations: dict[str, float] = {}
        for p in out_dir.iterdir():
            if not p.is_file():
                continue
            if p.suffix.lower() == ".wav":
                wav_dur = _probe_wav_duration(p)
                if wav_dur is not None:
                    existing_files[p.name] = p.stat().st_size
                    existing_wav_durations[p.name] = wav_dur
            else:
                existing_files[p.name] = p.stat().st_size

        existing_review = None
        if manifest_path.exists():
            try:
                existing_review = json.loads(manifest_path.read_text(encoding="utf-8")).get("human_review")
            except Exception as ex:
                print(f"WARN 旧 manifest.json 不可读，无法继承 human_review: {ex}", file=sys.stderr)

        try:
            merged = merge_shard_manifests(
                shard_docs,
                segs,
                expected_vo_hash=vo_hash,
                existing_files=existing_files,
                existing_wav_durations=existing_wav_durations,
                existing_review=existing_review,
                expected_total_shards=expected_total,
            )
        except ValueError as ex:
            raise SystemExit(f"FAIL {ex}") from ex

        paths.atomic_write(manifest_path, json.dumps(merged, ensure_ascii=False, indent=2))
        if cleanup:
            for _, _, p in shard_files:
                p.unlink(missing_ok=True)

        total_shards = shard_files[0][1]
        total_dur = float(merged["total_duration"])
        print(
            f"[OK] 已无损合并 {total_shards} 份分片（共 {len(merged['segments'])} 段，"
            f"总时长 {total_dur / 60:.1f} 分钟）→ {manifest_path}"
        )
        stale = audio.stale_downstream(episode, merged["segments"])
        if stale:
            print(
                "WARN 本次合并改了段时长，下游排片已脏：\n"
                + "".join(f"     {s}\n" for s in stale)
                + f"     渲染前必须清算：跑 `python -m pipeline.clips {episode} --refit`。",
                file=sys.stderr,
            )
        skipped = [r for r in merged["segments"] if r.get("qc_skip")]
        if skipped:
            print(
                f"WARN {len(skipped)} 段 ASR 盲区豁免（回读稳定失真，CER 不可用）："
                f"{', '.join(str(r.get('label')) for r in skipped)}。成片交人前必须人耳听一遍这些段。",
                file=sys.stderr,
            )
        return manifest_path
