#!/usr/bin/env python3
"""把平铺的 raw/<企划池>/ 重排成一级语义分桶，并原子同步全部路径引用与 README.md。

规则（docs/runbook/00-phase0-calibration.md §三）：
- 只针对企划 SP 池（常规季番按 S01/S02/OVA 分目录，不动）；
- 6 个标准一级桶：`MV` / `现场-Live` / `动画-OPED` / `空镜-BRoll` / `静图-盘面扫图` / `静图-史料截图`，
  未归类落 `_未归类/` 并在报告里列出，不静默丢弃；
- 文件名保留 `SPxx-<slug>.<ext>` 主键前缀；`vindex` 与文案锚点按 `SPxx` 主键寻址，无需重跑视觉索引；
- `--apply` 时同步 4 处路径引用：`sources.json`（`path` 与 `bucket`）、`shots/<池>_<key>.json`（`meta.source`）、
  `incoming/fetched.json`（`file`）、已完结期 `04-clips*.json`（`segments[*].clips[*].source`），
  并刷新 `data/library/raw/<池>/README.md`。

用法：
    uv run python tools/raw_bucketize.py Aimer --map /tmp/aimer.json            # 预览
    uv run python tools/raw_bucketize.py Aimer --map /tmp/aimer.json --apply    # 落盘并同步引用
    uv run python tools/raw_bucketize.py Aimer --readme-only                    # 仅刷新 README.md
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline import paths  # noqa: E402
from pipeline.acquire import RAW_BUCKETS, validate_bucket  # noqa: E402
from pipeline.keys import key_sort  # noqa: E402
from pipeline.shots import store_source as _store_source  # noqa: E402


@dataclass(frozen=True)
class MovePlan:
    """单条素材的搬移与引用改写计划。"""

    key: str
    bucket: str
    src: Path
    dest: Path
    old_rel: str
    new_rel: str
    shots_source: str

    @property
    def needs_move(self) -> bool:
        return self.src.resolve() != self.dest.resolve()


def _norm_rel(raw: str) -> str:
    return raw.replace("\\", "/")


def _resolve_entry_path(raw: str, *, root: Path, data_dir: Path) -> Path:
    p = Path(raw)
    if p.is_absolute():
        return p
    if p.parts and p.parts[0] == "data":
        cand = data_dir.joinpath(*p.parts[1:])
        if cand.exists():
            return cand
    return root / p


def plan_moves(
    pool: str,
    entries: dict[str, dict],
    mapping: dict[str, str],
    *,
    root: Path = paths.ROOT,
    data_dir: Path = paths.DATA,
) -> tuple[list[MovePlan], list[str], list[str]]:
    """根据 `mapping`（SP 键 → 桶名）生成迁移计划，不碰磁盘。

    返回 `(plans, unclassified, missing)`：
    - `mapping` 未覆盖但已有 `entry["bucket"]` 的保留原桶，避免二次整理把老条目冲进 `_未归类`；
    - 两者都没有时归入 `_未归类` 并记入 `unclassified`；
    - 源文件缺失的条目记入 `missing`，不在 `plans` 中。
    """
    plans: list[MovePlan] = []
    unclassified: list[str] = []
    missing: list[str] = []

    raw_pool_dir = data_dir / "library" / "raw" / pool
    keys = sorted((k for k in entries if not k.startswith("_") and isinstance(entries[k], dict)), key=key_sort)

    for key in keys:
        rec = entries[key]
        old_rel = _norm_rel(str(rec.get("path", "")))
        src = _resolve_entry_path(old_rel, root=root, data_dir=data_dir)
        bucket_raw = mapping.get(key) or rec.get("bucket")
        if not bucket_raw:
            bucket = "_未归类"
            unclassified.append(key)
        else:
            bucket = validate_bucket(str(bucket_raw))

        if not src.exists():
            missing.append(f"{key}: {old_rel}")
            continue

        dest = raw_pool_dir / bucket / src.name
        new_rel = f"data/library/raw/{pool}/{bucket}/{src.name}"
        shots_source = _store_source(new_rel)
        plans.append(
            MovePlan(
                key=key,
                bucket=bucket,
                src=src,
                dest=dest,
                old_rel=old_rel,
                new_rel=new_rel,
                shots_source=shots_source,
            )
        )
    return plans, unclassified, missing


def check_collisions(plans: list[MovePlan]) -> list[str]:
    """落盘前检查目标撞车（已有同名异文件，或两条计划指向同一目标）。"""
    errs: list[str] = []
    seen: dict[Path, str] = {}
    for p in plans:
        resolved_dest = p.dest.resolve()
        if resolved_dest in seen:
            errs.append(f"{p.key} 与 {seen[resolved_dest]} 指向同一目标：{p.new_rel}")
            continue
        seen[resolved_dest] = p.key
        if p.needs_move and p.dest.exists():
            errs.append(f"{p.key} 目标已存在不同文件：{p.dest}")
    return errs


def rewrite_clips_data(data: dict, path_map: dict[str, str]) -> tuple[dict, int]:
    """同步单份 `04-clips*.json` 中的 `clips[*].source`（纯函数，不改入参）。"""
    if not isinstance(data, dict) or not path_map:
        return data, 0
    segments = data.get("segments")
    if not isinstance(segments, list):
        return data, 0

    changed = 0
    new_segments = []
    for seg in segments:
        if not isinstance(seg, dict) or not isinstance(seg.get("clips"), list):
            new_segments.append(seg)
            continue
        seg_changed = False
        new_clips = []
        for clip in seg["clips"]:
            if isinstance(clip, dict) and isinstance(clip.get("source"), str):
                norm = _norm_rel(clip["source"])
                new_src = path_map.get(norm)
                if new_src and new_src != clip["source"]:
                    clip = {**clip, "source": new_src}
                    changed += 1
                    seg_changed = True
            new_clips.append(clip)
        new_segments.append({**seg, "clips": new_clips} if seg_changed else seg)

    if not changed:
        return data, 0
    return {**data, "segments": new_segments}, changed


def rewrite_ledger_entries(
    ledger: list[dict],
    plans: list[MovePlan],
    pool: str,
) -> tuple[list[dict], int]:
    """同步 `incoming/fetched.json` 的 `file` 字段（兼容旧绝对路径与相对路径）。"""
    if not ledger or not plans:
        return ledger, 0
    by_rel: dict[str, str] = {}
    by_suffix: dict[str, str] = {}
    for p in plans:
        by_rel[p.old_rel] = p.new_rel
        # 历史台账存过含旧仓库前缀的绝对路径（如 /.../anime-video-agent-v2/data/library/raw/EGOIST/SP41-...）
        suffix = f"data/library/raw/{pool}/{p.src.name}"
        by_suffix[suffix] = p.new_rel
        old_bucket_suffix = f"data/library/raw/{pool}/{p.src.parent.name}/{p.src.name}"
        by_suffix[old_bucket_suffix] = p.new_rel

    changed = 0
    out: list[dict] = []
    for item in ledger:
        if not isinstance(item, dict) or not isinstance(item.get("file"), str):
            out.append(item)
            continue
        norm = _norm_rel(item["file"])
        target = by_rel.get(norm)
        if target is None:
            for suf, new_rel in by_suffix.items():
                if norm == suf or norm.endswith("/" + suf):
                    target = new_rel
                    break
        if target is not None and target != item["file"]:
            out.append({**item, "file": target})
            changed += 1
        else:
            out.append(item)
    return out, changed


def _bucket_sort_key(bucket: str) -> tuple[int, str]:
    if bucket == "_未归类":
        return (2, bucket)
    if bucket in RAW_BUCKETS:
        return (0, f"{RAW_BUCKETS.index(bucket):02d}")
    return (1, bucket)


def _fmt_duration(dur: object) -> str:
    if not isinstance(dur, (int, float)):
        return "?"
    sec = int(round(dur))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _escape_md(text: str) -> str:
    return re.sub(r"\s+", " ", text).replace("|", "\\|").strip()


def render_readme(pool: str, entries: dict[str, dict]) -> str:
    """生成 `data/library/raw/<池>/README.md` 分桶索引表（纯函数）。"""
    by_bucket: dict[str, list[tuple[str, dict]]] = {}
    valid_entries = {
        k: v for k, v in entries.items()
        if not k.startswith("_") and isinstance(v, dict)
    }
    for key, rec in valid_entries.items():
        bucket = rec.get("bucket")
        if not bucket:
            # 兜底从 path 推断：data/library/raw/<pool>/<bucket>/<file>
            parts = Path(_norm_rel(str(rec.get("path", "")))).parts
            try:
                idx = parts.index(pool)
                bucket = parts[idx + 1] if len(parts) - idx >= 3 else "_未归类"
            except ValueError:
                bucket = "_未归类"
        by_bucket.setdefault(bucket, []).append((key, rec))

    total = len(valid_entries)
    stills = sum(1 for v in valid_entries.values() if v.get("still"))
    videos = total - stills

    lines = [
        f"# {pool} 视频素材库索引",
        "",
        f"自动生成，按目录桶分组（共 {total} 条：动态视频 {videos} 条，静图微动 {stills} 条）；"
        f"新增或重排后可运行 `uv run python tools/raw_bucketize.py {pool} --readme-only` 刷新。",
        "",
    ]

    for bucket in sorted(by_bucket, key=_bucket_sort_key):
        items = sorted(by_bucket[bucket], key=lambda kv: key_sort(kv[0]))
        lines.append(f"## {bucket}（{len(items)}）")
        lines.append("")
        lines.append("| 集键 | 形态 | 时长 | 分辨率 | 标题 / 文件名 |")
        lines.append("|---|---|---|---|---|")
        for key, rec in items:
            kind = "静图微动" if rec.get("still") else "视频"
            dur = _fmt_duration(rec.get("duration"))
            w, h = rec.get("width"), rec.get("height")
            res = f"{w}×{h}" if w and h else "?"
            label = rec.get("title") or Path(str(rec.get("path", ""))).name
            lines.append(f"| {key} | {kind} | {dur} | {res} | {_escape_md(str(label))} |")
        lines.append("")

    return "\n".join(lines)


def apply_bucketize(
    pool: str,
    mapping: dict[str, str],
    *,
    apply: bool = False,
    root: Path = paths.ROOT,
    data_dir: Path = paths.DATA,
) -> dict[str, int]:
    """执行分桶预览或落盘（同步 sources / shots / fetched / 04-clips / README）。"""
    sources_path = data_dir / "library" / "sources.json"
    if not sources_path.exists():
        raise SystemExit(f"FAIL 片源登记表不存在：{sources_path}")
    db = json.loads(sources_path.read_text(encoding="utf-8"))
    if pool not in db or not isinstance(db[pool], dict):
        raise SystemExit(f"FAIL sources.json 里没有素材池 {pool}")

    entries = db[pool]
    plans, unclassified, missing = plan_moves(pool, entries, mapping, root=root, data_dir=data_dir)
    if missing:
        raise SystemExit("FAIL 以下条目源文件不存在，先核实再迁移：\n  " + "\n  ".join(missing[:20]))
    collisions = check_collisions(plans)
    if collisions:
        raise SystemExit("FAIL 目标路径冲突，已中止（未移动任何文件）：\n  " + "\n  ".join(collisions[:20]))

    to_move = [p for p in plans if p.needs_move]
    by_bucket: dict[str, int] = {}
    for p in plans:
        by_bucket[p.bucket] = by_bucket.get(p.bucket, 0) + 1

    print(f"[{pool}] 共 {len(plans)} 条，待移动 {len(to_move)} 条" + ("（--apply 落盘）" if apply else "（预览）"))
    for b in sorted(by_bucket, key=_bucket_sort_key):
        print(f"  - {b}: {by_bucket[b]} 条")
    if unclassified:
        print(f"  ! 未归类 {len(unclassified)} 条：{', '.join(unclassified[:10])}"
              + (" …" if len(unclassified) > 10 else ""))

    if not apply:
        for p in to_move[:15]:
            print(f"  将移 {p.key}: {p.src.relative_to(data_dir)} → library/raw/{pool}/{p.bucket}/{p.src.name}")
        if len(to_move) > 15:
            print(f"  … 其余 {len(to_move) - 15} 条省略（加 --apply 执行）")
        return {"total": len(plans), "moved": len(to_move), "shots": 0, "ledger": 0, "clips_files": 0, "clips_refs": 0}

    # 1. 物理移动
    for p in to_move:
        p.dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(p.src), str(p.dest))

    # 2. 更新 sources.json
    path_map: dict[str, str] = {}
    for p in plans:
        rec = entries[p.key]
        rec["path"] = p.new_rel
        rec["bucket"] = p.bucket
        path_map[p.old_rel] = p.new_rel
        # 兼容不带 data/ 前缀或老路径写法
        if p.old_rel.startswith("data/"):
            path_map[p.old_rel.removeprefix("data/")] = p.new_rel
    paths.atomic_write(sources_path, json.dumps(db, ensure_ascii=False, indent=2) + "\n")

    # 3. 更新 shots/<pool>_<key>.json
    shots_dir = data_dir / "library" / "shots"
    shots_updated = 0
    for p in plans:
        sp = shots_dir / f"{pool}_{p.key}.json"
        if not sp.exists():
            continue
        sd = json.loads(sp.read_text(encoding="utf-8"))
        meta = sd.get("meta")
        if isinstance(meta, dict) and meta.get("source") != p.shots_source:
            meta["source"] = p.shots_source
            paths.atomic_write(sp, json.dumps(sd, ensure_ascii=False, indent=2))
            shots_updated += 1

    # 4. 更新 incoming/fetched.json
    ledger_path = data_dir / "library" / "incoming" / "fetched.json"
    ledger_updated = 0
    if ledger_path.exists():
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        new_ledger, ledger_updated = rewrite_ledger_entries(ledger, plans, pool)
        if ledger_updated:
            paths.atomic_write(ledger_path, json.dumps(new_ledger, ensure_ascii=False, indent=2))

    # 5. 更新所有历史期 04-clips*.json
    clips_files_updated = 0
    clips_refs_updated = 0
    episodes_dir = data_dir / "episodes"
    if episodes_dir.is_dir() and path_map:
        for cf in sorted(episodes_dir.rglob("04-clips*.json")):
            if not cf.is_file():
                continue
            try:
                cd = json.loads(cf.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            new_cd, cnt = rewrite_clips_data(cd, path_map)
            if cnt:
                paths.atomic_write(cf, json.dumps(new_cd, ensure_ascii=False, indent=2))
                clips_files_updated += 1
                clips_refs_updated += cnt

    # 6. 刷新 README.md
    readme_path = data_dir / "library" / "raw" / pool / "README.md"
    readme_path.parent.mkdir(parents=True, exist_ok=True)
    paths.atomic_write(readme_path, render_readme(pool, entries))

    print(
        f"完成 [{pool}]：移动 {len(to_move)} 个文件，"
        f"同步 shots {shots_updated} 份、台账 {ledger_updated} 条、"
        f"04-clips {clips_files_updated} 份（{clips_refs_updated} 处引用），"
        f"索引 → {readme_path}"
    )
    return {
        "total": len(plans),
        "moved": len(to_move),
        "shots": shots_updated,
        "ledger": ledger_updated,
        "clips_files": clips_files_updated,
        "clips_refs": clips_refs_updated,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="企划视频素材库分桶整理与引用同步工具")
    ap.add_argument("pool", help="素材池名（如 Aimer / supercell / EGOIST）")
    ap.add_argument("--map", type=Path, help="集键 → 桶名 的 JSON 文件（如 {\"SP01\": \"MV\"}）")
    ap.add_argument("--apply", action="store_true", help="落盘执行（默认仅预览）")
    ap.add_argument("--readme-only", action="store_true", help="不挪文件，仅按 sources.json 刷新 README.md")
    a = ap.parse_args()

    paths.require_data()
    if a.readme_only:
        sources_path = paths.DATA / "library" / "sources.json"
        db = json.loads(sources_path.read_text(encoding="utf-8"))
        if a.pool not in db:
            raise SystemExit(f"FAIL sources.json 里没有素材池 {a.pool}")
        readme_path = paths.DATA / "library" / "raw" / a.pool / "README.md"
        readme_path.parent.mkdir(parents=True, exist_ok=True)
        paths.atomic_write(readme_path, render_readme(a.pool, db[a.pool]))
        print(f"索引已刷新 → {readme_path}")
        return 0

    if not a.map:
        raise SystemExit("FAIL 请提供 --map <json>（或仅刷新索引时用 --readme-only）")
    mapping: dict[str, str] = json.loads(a.map.read_text(encoding="utf-8"))
    apply_bucketize(a.pool, mapping, apply=a.apply)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
