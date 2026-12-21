"""动效音效位（M2b）：侧车事件轨加载校验、安全电平约束与立体声/连切预览滤镜构造。

设计原则：
1. 机制进代码，内容进配置：本地音效库默认放 `config/sfx.local.json`（已由 `.gitignore` 的
   `config/*.local.json` 忽略，模板见 `config/sfx.example.json`），所有全局可调参数经
   `paths.conf(...)` 读取并带安全默认值，且 `config/project.json` 显式配置优先于 `sfx.local.json`
   的 `defaults`；
2. 零破坏无声视频合约：`patch_assets/*-motion.mp4` 始终保持纯无声视频流，音效仅在渲染混音与
   `--splice` 预览阶段通过期目录侧车 `motion/sfx.json` 确定性叠入；
3. 严拒静默吞错：无 `motion/sfx.json`（或事件表为空）时静默关闭、零回归；一旦声明了事件，
   未知 `sfx_id`、缺失音频文件、负偏移、超出段长/总时长边界或非法增益一律当场硬报错；
4. 压在人声之下：按条目实测 `lufs` 归一至 `target_lufs`（默认 -24.0 LUFS，低于 -16.0 口播 8 dB），
   单条目标响度受 `max_target_lufs <= audio.lufs - min_headroom_below_voice_db` 硬上限钳位，
   音效总线出口再经 `alimiter(..., level=disabled:latency=true)` 将峰值压在 `peak_ceiling_db`
   （默认 -6.0 dBFS）以下，随后整条成片音轨仍由主链统一做两遍 `loudnorm` 与 `qc.py` 响度/真峰值质检。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
from pathlib import Path
import subprocess
import sys

from .. import ffmpeg_env, paths


SFX_SIDECAR_REL = Path("motion") / "sfx.json"
DEFAULT_SFX_CONFIG = "config/sfx.local.json"
_UNSET = object()

DEFAULT_VOICE_LUFS = -16.0
DEFAULT_SFX_TARGET_LUFS = -24.0
DEFAULT_SFX_MAX_TARGET_LUFS = -20.0
DEFAULT_SFX_MIN_HEADROOM_DB = 4.0
DEFAULT_SFX_PEAK_CEILING_DB = -6.0

MIN_EVENT_GAIN_DB = -60.0
MAX_EVENT_GAIN_DB = 24.0
MIN_ENTRY_LUFS = -70.0
MAX_ENTRY_LUFS = 0.0
MIN_PEAK_CEILING_DB = -24.0
MAX_PEAK_CEILING_DB = -1.0
BOUND_TOL_S = 1e-6
SFX_TAIL_FADE_S = 0.005

_ALLOWED_DEFAULTS_KEYS = frozenset({
    "target_lufs",
    "max_target_lufs",
    "peak_ceiling_db",
    "min_headroom_below_voice_db",
})
_ALLOWED_ENTRY_KEYS = frozenset({
    "path",
    "lufs",
    "duration_s",
    "default_gain_db",
    "note",
})
_ALLOWED_EVENT_KEYS = frozenset({
    "seg",
    "offset_s",
    "sfx_id",
    "gain_db",
    "note",
})


@dataclass(frozen=True)
class SfxPolicy:
    """动效音效电平与峰值上限策略（强制低于人声目标响度）。"""

    target_lufs: float
    max_target_lufs: float
    peak_ceiling_db: float
    voice_lufs: float
    min_headroom_db: float

    @property
    def peak_ceiling_linear(self) -> float:
        return 10.0 ** (self.peak_ceiling_db / 20.0)


@dataclass(frozen=True)
class SfxEntry:
    """音效库单条本地素材元数据。"""

    sfx_id: str
    path: Path
    lufs: float
    duration_s: float
    default_gain_db: float = 0.0
    note: str = ""


@dataclass(frozen=True)
class SfxLibrary:
    """已加载并校验的音效库与电平策略。"""

    entries: dict[str, SfxEntry]
    policy: SfxPolicy
    source: Path | None = None
    expected_path: Path | None = None
    disabled: bool = False


@dataclass(frozen=True)
class ResolvedSfxEvent:
    """绑定到确定性时间轴与实际应用增益后的单条动效音效事件。"""

    seg: int
    offset_s: float
    abs_start_s: float
    duration_s: float
    sfx_id: str
    path: Path
    requested_gain_db: float
    applied_gain_db: float
    effective_lufs: float
    clamped: bool
    peak_ceiling_db: float


def _finite_number(raw: object, label: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise SystemExit(f"FAIL {label} 必须是有限数值，收到 {raw!r}")
    val = float(raw)
    if not math.isfinite(val):
        raise SystemExit(f"FAIL {label} 必须是有限数值，收到 {raw!r}")
    return val


def _strict_int(raw: object, label: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise SystemExit(f"FAIL {label} 必须是整数，收到 {raw!r}")
    return int(raw)


def _require_nonneg_int(raw: object, label: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError(f"{label} 必须为非负整数，收到 {raw!r}")
    return int(raw)


def _require_nonneg_finite(raw: object, label: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{label} 必须为非负有限数，收到 {raw!r}")
    val = float(raw)
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(f"{label} 必须为非负有限数，收到 {raw!r}")
    return val


def _require_pos_finite(raw: object, label: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{label} 必须为正有限数，收到 {raw!r}")
    val = float(raw)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"{label} 必须为正有限数，收到 {raw!r}")
    return val


def _validate_peak_ceiling_db(val: float, label: str) -> float:
    if not (MIN_PEAK_CEILING_DB <= val <= MAX_PEAK_CEILING_DB):
        raise SystemExit(
            f"FAIL {label} 须在 [{MIN_PEAK_CEILING_DB:g}, {MAX_PEAK_CEILING_DB:g}] dBFS 内，收到 {val!r}"
        )
    return val


def _build_policy(
    *,
    voice_lufs: float,
    target_lufs: float,
    max_target_lufs: float,
    min_headroom_db: float,
    peak_ceiling_db: float,
    label_prefix: str = "motion_sfx",
) -> SfxPolicy:
    if min_headroom_db < 1.0:
        raise SystemExit(
            f"FAIL {label_prefix}.min_headroom_below_voice_db 至少须 >= 1.0 dB（保障音效压在人声之下），收到 {min_headroom_db!r}"
        )
    peak_db = _validate_peak_ceiling_db(peak_ceiling_db, f"{label_prefix}.peak_ceiling_db")
    voice_cap = voice_lufs - min_headroom_db
    effective_max = min(max_target_lufs, voice_cap)
    effective_target = min(target_lufs, effective_max)
    return SfxPolicy(
        target_lufs=effective_target,
        max_target_lufs=effective_max,
        peak_ceiling_db=peak_db,
        voice_lufs=voice_lufs,
        min_headroom_db=min_headroom_db,
    )


def _project_policy_overrides() -> tuple[float, dict[str, float]]:
    """读取 `config/project.json` 中显式配置的 `audio.lufs` 与 `motion_sfx.*` 覆写项。

    使用 `_UNSET` 哨兵区分「未配置」与「显式配置」：显式 `project.json` 键高于
    `sfx.local.json["defaults"]`，后者再高于代码硬编码默认值。
    """
    voice_lufs = _finite_number(paths.conf("audio.lufs", DEFAULT_VOICE_LUFS), "audio.lufs")
    overrides: dict[str, float] = {}
    for key in ("target_lufs", "max_target_lufs", "min_headroom_below_voice_db", "peak_ceiling_db"):
        raw = paths.conf(f"motion_sfx.{key}", _UNSET)
        if raw is _UNSET or raw is None:
            continue
        overrides[key] = _finite_number(raw, f"motion_sfx.{key}")
    return voice_lufs, overrides


def default_sfx_policy() -> SfxPolicy:
    """从 `paths.conf(...)` 读取动效音效电平策略，全项带安全默认值。"""
    voice_lufs, overrides = _project_policy_overrides()
    return _build_policy(
        voice_lufs=voice_lufs,
        target_lufs=overrides.get("target_lufs", DEFAULT_SFX_TARGET_LUFS),
        max_target_lufs=overrides.get("max_target_lufs", DEFAULT_SFX_MAX_TARGET_LUFS),
        min_headroom_db=overrides.get("min_headroom_below_voice_db", DEFAULT_SFX_MIN_HEADROOM_DB),
        peak_ceiling_db=overrides.get("peak_ceiling_db", DEFAULT_SFX_PEAK_CEILING_DB),
    )


def resolve_sfx_config_path(config_path: Path | None = None) -> tuple[Path | None, Path | None, bool]:
    """解析音效库配置文件路径，返回 `(实际存在路径或None, 期望路径提示, 是否显式禁用)`。

    默认读 `config/sfx.local.json`（已由 `.gitignore` 忽略），绝不自动回退 `sfx.example.json`。
    `motion_sfx.config` 显式设为 `false`/`""`/`null` 时标记 `disabled=True`。
    """
    if config_path is not None:
        p = Path(config_path)
        return (p if p.is_file() else None), p, False

    raw = paths.conf("motion_sfx.config", DEFAULT_SFX_CONFIG)
    if raw is None or raw is False or (isinstance(raw, str) and not raw.strip()):
        return None, None, True
    if not isinstance(raw, str):
        raise SystemExit(f"FAIL motion_sfx.config 必须是路径字符串，收到 {raw!r}")
    norm = raw.strip()
    if norm == DEFAULT_SFX_CONFIG:
        local_cfg = paths.CONFIG / "sfx.local.json"
        return (local_cfg if local_cfg.is_file() else None), local_cfg, False

    custom = Path(norm)
    resolved = custom if custom.is_absolute() else (paths.ROOT / custom)
    return (resolved if resolved.is_file() else None), resolved, False


def load_sfx_library(config_path: Path | None = None) -> SfxLibrary:
    """加载并校验本地音效库配置；配置文件缺失或显式禁用时返回空库与安全默认策略。

    电平策略优先级：`config/project.json` 显式 `motion_sfx.*` > 音效库 `defaults` > 代码默认值；
    且 `sfx.local.json` 的 `defaults.min_headroom_below_voice_db` 绝不可削弱人声下限保护。
    """
    voice_lufs, proj_overrides = _project_policy_overrides()
    base_policy = _build_policy(
        voice_lufs=voice_lufs,
        target_lufs=proj_overrides.get("target_lufs", DEFAULT_SFX_TARGET_LUFS),
        max_target_lufs=proj_overrides.get("max_target_lufs", DEFAULT_SFX_MAX_TARGET_LUFS),
        min_headroom_db=proj_overrides.get("min_headroom_below_voice_db", DEFAULT_SFX_MIN_HEADROOM_DB),
        peak_ceiling_db=proj_overrides.get("peak_ceiling_db", DEFAULT_SFX_PEAK_CEILING_DB),
    )
    found, expected, disabled = resolve_sfx_config_path(config_path)
    if found is None:
        return SfxLibrary(
            entries={},
            policy=base_policy,
            source=None,
            expected_path=expected,
            disabled=disabled,
        )

    try:
        raw = json.loads(found.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"FAIL 动效音效库配置不是合法 JSON（{found}）：{exc}") from exc
    if not isinstance(raw, dict):
        raise SystemExit(f"FAIL 动效音效库配置必须是 JSON 对象：{found}")

    top_unknown = {k for k in raw if not k.startswith("_") and k not in ("defaults", "sfx")}
    if top_unknown:
        raise SystemExit(f"FAIL {found} 包含未知顶层字段：{sorted(top_unknown)}")

    policy = base_policy
    raw_defaults = raw.get("defaults")
    if raw_defaults is not None:
        if not isinstance(raw_defaults, dict):
            raise SystemExit(f"FAIL {found} 的 defaults 必须是对象")
        def_unknown = {k for k in raw_defaults if not k.startswith("_") and k not in _ALLOWED_DEFAULTS_KEYS}
        if def_unknown:
            raise SystemExit(f"FAIL {found} 的 defaults 包含未知字段：{sorted(def_unknown)}")
        # 即使 project.json 覆写了某键，仍校验 defaults 中的显式值，防止静默吞掉损坏配置
        file_defaults: dict[str, float] = {}
        for key in ("target_lufs", "max_target_lufs", "min_headroom_below_voice_db", "peak_ceiling_db"):
            if key in raw_defaults:
                val = _finite_number(raw_defaults[key], f"{found.name}.defaults.{key}")
                if key == "peak_ceiling_db":
                    _validate_peak_ceiling_db(val, f"{found.name}.defaults.peak_ceiling_db")
                elif key == "min_headroom_below_voice_db" and val < 1.0:
                    raise SystemExit(
                        f"FAIL {found.name}.defaults.min_headroom_below_voice_db 至少须 >= 1.0 dB，收到 {val!r}"
                    )
                file_defaults[key] = val

        target_lufs = proj_overrides.get("target_lufs", file_defaults.get("target_lufs", DEFAULT_SFX_TARGET_LUFS))
        max_target_lufs = proj_overrides.get(
            "max_target_lufs", file_defaults.get("max_target_lufs", DEFAULT_SFX_MAX_TARGET_LUFS)
        )
        peak_ceiling_db = proj_overrides.get(
            "peak_ceiling_db", file_defaults.get("peak_ceiling_db", DEFAULT_SFX_PEAK_CEILING_DB)
        )
        if "min_headroom_below_voice_db" in proj_overrides:
            # project.json 显式下限优先，音效库文件不可削弱安全余量
            min_headroom = proj_overrides["min_headroom_below_voice_db"]
        else:
            min_headroom = file_defaults.get("min_headroom_below_voice_db", DEFAULT_SFX_MIN_HEADROOM_DB)

        policy = _build_policy(
            voice_lufs=voice_lufs,
            target_lufs=target_lufs,
            max_target_lufs=max_target_lufs,
            min_headroom_db=min_headroom,
            peak_ceiling_db=peak_ceiling_db,
            label_prefix=f"{found.name}.defaults",
        )

    raw_sfx = raw.get("sfx")
    if not isinstance(raw_sfx, dict):
        raise SystemExit(f"FAIL {found} 缺少合法的 sfx 字典")

    entries: dict[str, SfxEntry] = {}
    for sfx_id, rec in raw_sfx.items():
        if isinstance(sfx_id, str) and sfx_id.startswith("_"):
            continue
        if not isinstance(sfx_id, str) or not sfx_id.strip():
            raise SystemExit(f"FAIL {found} 存在空或非字符串 sfx_id：{sfx_id!r}")
        if not isinstance(rec, dict):
            raise SystemExit(f"FAIL {found} 的 sfx.{sfx_id} 必须是对象")
        rec_unknown = {k for k in rec if not k.startswith("_") and k not in _ALLOWED_ENTRY_KEYS}
        if rec_unknown:
            raise SystemExit(f"FAIL {found} 的 sfx.{sfx_id} 包含未知字段：{sorted(rec_unknown)}")

        raw_path = rec.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise SystemExit(f"FAIL {found} 的 sfx.{sfx_id}.path 必须是非空路径字符串")
        p_obj = Path(raw_path.strip())
        abs_path = p_obj if p_obj.is_absolute() else (paths.ROOT / p_obj)

        if "lufs" not in rec:
            raise SystemExit(f"FAIL {found} 的 sfx.{sfx_id} 缺少实测响度 lufs")
        lufs = _finite_number(rec["lufs"], f"{found.name}.sfx.{sfx_id}.lufs")
        if not (MIN_ENTRY_LUFS <= lufs <= MAX_ENTRY_LUFS):
            raise SystemExit(
                f"FAIL {found.name}.sfx.{sfx_id}.lufs={lufs!r} 超出合理范围 [{MIN_ENTRY_LUFS:g}, {MAX_ENTRY_LUFS:g}]"
            )

        if "duration_s" not in rec:
            raise SystemExit(f"FAIL {found} 的 sfx.{sfx_id} 缺少时长 duration_s")
        dur_s = _finite_number(rec["duration_s"], f"{found.name}.sfx.{sfx_id}.duration_s")
        if dur_s <= 0.0:
            raise SystemExit(f"FAIL {found.name}.sfx.{sfx_id}.duration_s 必须大于 0，收到 {dur_s!r}")

        raw_default_gain = rec.get("default_gain_db", 0.0)
        default_gain_db = _finite_number(
            0.0 if raw_default_gain is None else raw_default_gain,
            f"{found.name}.sfx.{sfx_id}.default_gain_db",
        )
        if not (MIN_EVENT_GAIN_DB <= default_gain_db <= MAX_EVENT_GAIN_DB):
            raise SystemExit(
                f"FAIL {found.name}.sfx.{sfx_id}.default_gain_db={default_gain_db!r} "
                f"超出 [{MIN_EVENT_GAIN_DB:g}, {MAX_EVENT_GAIN_DB:g}] dB"
            )

        note = rec.get("note", "")
        if note is None:
            note = ""
        elif not isinstance(note, str):
            raise SystemExit(f"FAIL {found.name}.sfx.{sfx_id}.note 必须是字符串")

        entries[sfx_id] = SfxEntry(
            sfx_id=sfx_id,
            path=abs_path,
            lufs=lufs,
            duration_s=dur_s,
            default_gain_db=default_gain_db,
            note=note,
        )

    return SfxLibrary(entries=entries, policy=policy, source=found, expected_path=found)


def load_episode_sfx_events(episode: Path, *, sfx_path: Path | None = None) -> list[dict]:
    """读取期目录侧车 `motion/sfx.json`。文件不存在返回空列表（零回归）。"""
    p = Path(sfx_path) if sfx_path is not None else (episode / SFX_SIDECAR_REL)
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"FAIL {p} 不是合法 JSON：{exc}") from exc

    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        non_comment = {k for k in raw if not k.startswith("_")}
        if non_comment != {"events"} or not isinstance(raw.get("events"), list):
            raise SystemExit(f"FAIL {p} 必须是事件数组 [...] 或 {{\"events\": [...]}} 对象")
        items = raw["events"]
    else:
        raise SystemExit(f"FAIL {p} 必须是事件数组 [...] 或 {{\"events\": [...]}} 对象")

    out: list[dict] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise SystemExit(f"FAIL {p}[{idx}] 必须是 JSON 对象，收到 {type(item).__name__}")
        out.append(item)
    return out


def segment_spans(
    manifest: Mapping[str, object],
    music_plan: Mapping[str, object] | None = None,
) -> tuple[dict[int, tuple[float, float]], float]:
    """计算每段在成片时间轴上的 `(seg_start_s, seg_duration_s)` 与成片总时长（纯函数）。

    与 `orchestrator.run` / `audio.prepare_audio` 完全同口径：
    - 试听型 / 原声段（`music_plan is not None`）：取 `music_plan["segments"]` 的 `start` 与 `dur`；
    - 普通期：按 `manifest["segments"]` 顺序累计 `duration`。
    """
    spans: dict[int, tuple[float, float]] = {}
    if music_plan is not None:
        raw_segs = music_plan.get("segments")
        if not isinstance(raw_segs, Sequence):
            raise SystemExit("FAIL music_plan.segments 缺失或格式非法")
        for s in raw_segs:
            seg_idx = _strict_int(s["index"], "music_plan.segments[].index")
            st = _finite_number(s["start"], f"music_plan 段 {seg_idx} start")
            dur = _finite_number(s["dur"], f"music_plan 段 {seg_idx} dur")
            if st < 0.0 or dur <= 0.0:
                raise SystemExit(f"FAIL music_plan 段 {seg_idx} 区间非法：start={st}, dur={dur}")
            spans[seg_idx] = (st, dur)
        total = _finite_number(music_plan["total_duration"], "music_plan.total_duration")
        if total <= 0.0:
            raise SystemExit(f"FAIL music_plan.total_duration 非法：{total}")
        return spans, total

    raw_segs = manifest.get("segments")
    if not isinstance(raw_segs, Sequence):
        raise SystemExit("FAIL manifest.segments 缺失或格式非法")
    acc = 0.0
    for s in raw_segs:
        seg_idx = _strict_int(s["index"], "manifest.segments[].index")
        dur = _finite_number(s["duration"], f"manifest 段 {seg_idx} duration")
        if dur <= 0.0:
            raise SystemExit(f"FAIL manifest 段 {seg_idx} duration 非法：{dur}")
        spans[seg_idx] = (acc, dur)
        acc += dur
    return spans, acc


def resolve_sfx_events(
    raw_events: Sequence[Mapping[str, object]],
    seg_spans: Mapping[int, tuple[float, float]],
    library: SfxLibrary,
    *,
    total_duration: float | None = None,
    check_files: bool = True,
    source_label: str = "motion/sfx.json",
) -> tuple[ResolvedSfxEvent, ...]:
    """严格校验并解析动效音效事件列表（纯确定性；缺文件/越界/未知 ID 一律硬报错）。

    越界判据：
    - `offset_s < 0` 或 `offset_s >= seg_duration` → 硬报错；
    - `offset_s + entry.duration_s > seg_duration` → 硬报错（禁止音效越段外溢进相邻段或原声段）；
    - `seg_start + offset_s + entry.duration_s > total_duration` → 硬报错（禁止拉长成片时间轴）。
    电平判据：
    - `effective_lufs = min(policy.target_lufs + requested_gain_db, policy.max_target_lufs)`，
      确保单条音效严格压在人声目标响度之下，`applied_gain_db = effective_lufs - entry.lufs`。
    """
    if not raw_events:
        return ()

    if total_duration is None:
        tl_total = max((st + dur for st, dur in seg_spans.values()), default=0.0)
    else:
        tl_total = _finite_number(total_duration, "total_duration")

    resolved: list[tuple[float, int, int, ResolvedSfxEvent]] = []
    for idx, raw in enumerate(raw_events):
        loc = f"{source_label}[{idx}]"
        if not isinstance(raw, Mapping):
            raise SystemExit(f"FAIL {loc} 必须是对象，收到 {type(raw).__name__}")
        unknown_keys = {k for k in raw if not str(k).startswith("_") and k not in _ALLOWED_EVENT_KEYS}
        if unknown_keys:
            raise SystemExit(f"FAIL {loc} 包含未知字段：{sorted(unknown_keys)}")

        if "seg" not in raw:
            raise SystemExit(f"FAIL {loc} 缺少必填字段 seg")
        seg = _strict_int(raw["seg"], f"{loc}.seg")
        if seg not in seg_spans:
            raise SystemExit(f"FAIL {loc} 引用了不存在的段落 seg={seg}（可用段落：{sorted(seg_spans)}）")
        seg_start, seg_dur = seg_spans[seg]

        if "sfx_id" not in raw:
            raise SystemExit(f"FAIL {loc} 缺少必填字段 sfx_id")
        sfx_id = raw["sfx_id"]
        if not isinstance(sfx_id, str) or not sfx_id.strip():
            raise SystemExit(f"FAIL {loc}.sfx_id 必须是非空字符串，收到 {sfx_id!r}")
        entry = library.entries.get(sfx_id)
        if entry is None:
            if library.disabled:
                raise SystemExit(
                    f"FAIL {loc} 声明了动效音效 {sfx_id!r}，但 motion_sfx.config 已显式禁用动效音效。\n"
                    f"     若需混入动效音效，请恢复 config/project.json 的 motion_sfx.config 并配置 {DEFAULT_SFX_CONFIG}；"
                    f"若无需音效，请清空或移除 {source_label}"
                )
            if not library.entries and library.source is None:
                hint = str(library.expected_path or DEFAULT_SFX_CONFIG)
                raise SystemExit(
                    f"FAIL {loc} 引用了动效音效 {sfx_id!r}，但未找到音效库配置（{hint}）。\n"
                    f"     请从 config/sfx.example.json 复制创建 {DEFAULT_SFX_CONFIG}"
                )
            raise SystemExit(
                f"FAIL {loc} 未知 sfx_id={sfx_id!r}（当前音效库已登记：{sorted(library.entries)}）"
            )

        if check_files and not entry.path.is_file():
            raise SystemExit(f"FAIL {loc} 音效 {sfx_id!r} 对应的音频文件不存在：{entry.path}")

        if "offset_s" not in raw:
            raise SystemExit(f"FAIL {loc} 缺少必填字段 offset_s")
        offset_s = _finite_number(raw["offset_s"], f"{loc}.offset_s")
        if offset_s < 0.0:
            raise SystemExit(f"FAIL {loc} 段 {seg} 的 offset_s={offset_s:g}s 不能为负")
        if offset_s >= seg_dur:
            raise SystemExit(
                f"FAIL {loc} 段 {seg} 的 offset_s={offset_s:.3f}s 越界（须严格小于段时长 {seg_dur:.3f}s）"
            )
        if offset_s + entry.duration_s > seg_dur + BOUND_TOL_S:
            raise SystemExit(
                f"FAIL {loc} 段 {seg} 的音效 {sfx_id!r} 超出段尾边界："
                f"offset_s({offset_s:.3f}s) + duration_s({entry.duration_s:.3f}s) = "
                f"{offset_s + entry.duration_s:.3f}s > 段时长 {seg_dur:.3f}s"
            )

        abs_start_s = seg_start + offset_s
        if abs_start_s < 0.0 or abs_start_s + entry.duration_s > tl_total + BOUND_TOL_S:
            raise SystemExit(
                f"FAIL {loc} 段 {seg} 的音效 {sfx_id!r} 超出成片总时长边界："
                f"{abs_start_s:.3f}s + {entry.duration_s:.3f}s > 总时长 {tl_total:.3f}s"
            )

        raw_gain = raw.get("gain_db")
        if raw_gain is None:
            requested_gain_db = entry.default_gain_db
        else:
            requested_gain_db = _finite_number(raw_gain, f"{loc}.gain_db")
        if not (MIN_EVENT_GAIN_DB <= requested_gain_db <= MAX_EVENT_GAIN_DB):
            raise SystemExit(
                f"FAIL {loc}.gain_db={requested_gain_db!r} 超出合法区间 "
                f"[{MIN_EVENT_GAIN_DB:g}, {MAX_EVENT_GAIN_DB:g}] dB"
            )

        raw_target_lufs = library.policy.target_lufs + requested_gain_db
        effective_lufs = min(raw_target_lufs, library.policy.max_target_lufs)
        clamped = raw_target_lufs > library.policy.max_target_lufs + 1e-9
        applied_gain_db = effective_lufs - entry.lufs

        ev = ResolvedSfxEvent(
            seg=seg,
            offset_s=offset_s,
            abs_start_s=abs_start_s,
            duration_s=entry.duration_s,
            sfx_id=sfx_id,
            path=entry.path,
            requested_gain_db=requested_gain_db,
            applied_gain_db=applied_gain_db,
            effective_lufs=effective_lufs,
            clamped=clamped,
            peak_ceiling_db=library.policy.peak_ceiling_db,
        )
        resolved.append((abs_start_s, seg, idx, ev))

    resolved.sort(key=lambda item: (item[0], item[1], item[2]))
    return tuple(item[3] for item in resolved)


def resolve_episode_sfx(
    episode: Path,
    manifest: Mapping[str, object],
    music_plan: Mapping[str, object] | None = None,
    *,
    config_path: Path | None = None,
    sfx_path: Path | None = None,
    check_files: bool = True,
) -> tuple[ResolvedSfxEvent, ...]:
    """解析整期动效音效事件表。无 `motion/sfx.json` 或事件为空时直接返回空元组。"""
    raw_events = load_episode_sfx_events(episode, sfx_path=sfx_path)
    if not raw_events:
        return ()
    library = load_sfx_library(config_path=config_path)
    spans, total_dur = segment_spans(manifest, music_plan)
    src_label = str(sfx_path) if sfx_path is not None else str(SFX_SIDECAR_REL)
    return resolve_sfx_events(
        raw_events,
        spans,
        library,
        total_duration=total_dur,
        check_files=check_files,
        source_label=src_label,
    )


def resolve_segment_sfx(
    episode: Path,
    seg: int,
    seg_duration: float,
    *,
    config_path: Path | None = None,
    sfx_path: Path | None = None,
    check_files: bool = True,
) -> tuple[ResolvedSfxEvent, ...]:
    """解析单段动效音效事件（供 `--splice` 连切预览按需调用）。"""
    target_seg = _strict_int(seg, "seg")
    dur = _finite_number(seg_duration, "seg_duration")
    if dur <= 0.0:
        raise SystemExit(f"FAIL seg_duration 必须大于 0，收到 {dur!r}")

    raw_events = load_episode_sfx_events(episode, sfx_path=sfx_path)
    if not raw_events:
        return ()

    src_label = str(sfx_path) if sfx_path is not None else str(SFX_SIDECAR_REL)
    seg_events: list[dict] = []
    for idx, item in enumerate(raw_events):
        if "seg" not in item:
            raise SystemExit(f"FAIL {src_label}[{idx}] 缺少必填字段 seg")
        item_seg = _strict_int(item["seg"], f"{src_label}[{idx}].seg")
        if item_seg == target_seg:
            seg_events.append(item)
    if not seg_events:
        return ()

    library = load_sfx_library(config_path=config_path)
    return resolve_sfx_events(
        seg_events,
        {target_seg: (0.0, dur)},
        library,
        total_duration=dur,
        check_files=check_files,
        source_label=src_label,
    )


def build_sfx_bus_filter(
    events: Sequence[ResolvedSfxEvent],
    *,
    total_duration: float | None = None,
    first_input_idx: int = 0,
    peak_ceiling_db: float | None = None,
    out_label: str = "out",
) -> str:
    """构造立体声 48kHz 动效音效总线 filtergraph（纯函数）。

    每条音效先 `atrim` 防源音频长于登记值、浮点立体声 48kHz 归一增益与微淡出、再 `adelay` 精确定位；
    合并后统一经 `alimiter(..., level=disabled:latency=true)` 锁死峰值上限，绝不自动抬升静音底噪或漂移拍点。
    """
    if not events:
        raise ValueError("build_sfx_bus_filter 至少需要一条动效音效事件")
    base_idx = _require_nonneg_int(first_input_idx, "first_input_idx")

    ceiling_db = (
        _validate_peak_ceiling_db(
            _finite_number(peak_ceiling_db, "peak_ceiling_db"),
            "peak_ceiling_db",
        )
        if peak_ceiling_db is not None
        else _validate_peak_ceiling_db(min(ev.peak_ceiling_db for ev in events), "peak_ceiling_db")
    )
    peak_linear = 10.0 ** (ceiling_db / 20.0)

    fg: list[str] = []
    labels: list[str] = []
    for i, ev in enumerate(events):
        inp = base_idx + i
        delay_ms = int(round(ev.abs_start_s * 1000.0))
        fade_d = min(SFX_TAIL_FADE_S, ev.duration_s * 0.2)
        fade_st = max(0.0, ev.duration_s - fade_d)
        fade_part = f",afade=t=out:st={fade_st:.6f}:d={fade_d:.6f}" if fade_d >= 1e-4 else ""
        delay_part = f",adelay={delay_ms}:all=1" if delay_ms > 0 else ""
        lbl = f"sfx{i}"
        fg.append(
            f"[{inp}:a]atrim=0:{ev.duration_s:.6f},asetpts=PTS-STARTPTS,"
            f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"volume={ev.applied_gain_db:.2f}dB{fade_part}{delay_part}[{lbl}];"
        )
        labels.append(f"[{lbl}]")

    limiter = f"alimiter=limit={peak_linear:.4f}:attack=5:release=50:level=disabled:latency=true"
    trim_part = (
        f",atrim=0:{float(total_duration):.6f},asetpts=PTS-STARTPTS"
        if total_duration is not None
        else ""
    )
    if len(labels) == 1:
        fg.append(f"{labels[0]}{limiter}{trim_part}[{out_label}]")
    else:
        fg.append(
            "".join(labels)
            + f"amix=inputs={len(labels)}:duration=longest:normalize=0,"
            + f"{limiter}{trim_part}[{out_label}]"
        )
    return "".join(fg)


def build_sfx_bus_cmd(
    events: Sequence[ResolvedSfxEvent],
    total_duration: float,
    dest: Path,
    *,
    peak_ceiling_db: float | None = None,
) -> list[str]:
    """构造独立动效音效总线 WAV 渲染命令（立体声 48kHz PCM，纯函数）。"""
    if not events:
        raise ValueError("build_sfx_bus_cmd 至少需要一条动效音效事件")
    inputs: list[str] = []
    for ev in events:
        inputs += ["-i", str(ev.path)]
    fg = build_sfx_bus_filter(
        events,
        total_duration=total_duration,
        first_input_idx=0,
        peak_ceiling_db=peak_ceiling_db,
        out_label="out",
    )
    return [
        ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-y", "-loglevel", "error",
        *inputs, "-filter_complex", fg,
        "-map", "[out]", "-ac", "2", "-ar", "48000",
        "-c:a", "pcm_s16le", str(dest),
    ]


def render_sfx_bed(
    events: Sequence[ResolvedSfxEvent],
    total_duration: float,
    dest: Path,
    *,
    peak_ceiling_db: float | None = None,
) -> Path | None:
    """将已解析的动效音效事件渲染为独立立体声 48kHz 总线 WAV；无事件返回 None。"""
    if not events:
        return None
    cmd = build_sfx_bus_cmd(events, total_duration, dest, peak_ceiling_db=peak_ceiling_db)
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        tail = detail[-1][:200] if detail else f"退出码 {proc.returncode}"
        raise SystemExit(f"FAIL 动效音效总线渲染失败：{tail}")
    clamped_n = sum(1 for ev in events if ev.clamped)
    clamp_note = f"（其中 {clamped_n} 条已钳位至人声下限）" if clamped_n else ""
    print(f"  动效音效 {len(events)} 条{clamp_note}", file=sys.stderr)
    return dest


def build_splice_sfx_mix_args(
    events: Sequence[ResolvedSfxEvent],
    *,
    voice_input_idx: int = 1,
    bgm_input_idx: int | None = None,
    first_sfx_input_idx: int | None = None,
    motion_start_s: float = 0.0,
    motion_audio_offset_s: float = 0.0,
    motion_play_dur_s: float | None = None,
    total_dur_s: float | None = None,
    peak_ceiling_db: float | None = None,
    out_label: str = "aout",
) -> tuple[list[str], str] | None:
    """为 `tools/motion_render.py --splice` 连切预览构造 SFX 输入参数与立体声混音 filter_complex（纯函数）。

    将单段事件按 `motion_start_s + (ev.offset_s - motion_audio_offset_s)` 映射到连切预览时间轴，
    自动兼容多锚点段内子镜头窗口裁剪与可选 `--splice-bgm` 铺底；无命中事件时返回 None。

    返回 `(sfx_input_args, filter_complex)`：
    - `sfx_input_args`：直接拼接在既有 `-i` 列表后的 `["-i", <sfx0>, "-i", <sfx1>, ...]`；
    - `filter_complex`：产出 `[{out_label}]`（与 `vo_full` 等长，`duration=first:normalize=0`）。
    """
    if not events:
        return None
    voice_idx = _require_nonneg_int(voice_input_idx, "voice_input_idx")
    bgm_idx = _require_nonneg_int(bgm_input_idx, "bgm_input_idx") if bgm_input_idx is not None else None
    if bgm_idx is not None and bgm_idx == voice_idx:
        raise ValueError(f"bgm_input_idx 不能与 voice_input_idx 相同：{bgm_idx}")
    start_s = _require_nonneg_finite(motion_start_s, "motion_start_s")
    audio_off_s = _require_nonneg_finite(motion_audio_offset_s, "motion_audio_offset_s")
    play_dur_s = _require_pos_finite(motion_play_dur_s, "motion_play_dur_s") if motion_play_dur_s is not None else None
    total_s = _require_pos_finite(total_dur_s, "total_dur_s") if total_dur_s is not None else None

    used = {voice_idx} | ({bgm_idx} if bgm_idx is not None else set())
    if first_sfx_input_idx is None:
        sfx_start_idx = max(used) + 1
    else:
        sfx_start_idx = _require_nonneg_int(first_sfx_input_idx, "first_sfx_input_idx")
        if sfx_start_idx in used:
            raise ValueError(f"first_sfx_input_idx 与既有音频输入冲突：{sfx_start_idx}")

    shifted: list[ResolvedSfxEvent] = []
    for ev in events:
        rel_in_motion = ev.offset_s - audio_off_s
        if rel_in_motion < -BOUND_TOL_S:
            continue
        if play_dur_s is not None and rel_in_motion >= play_dur_s - BOUND_TOL_S:
            continue
        rel_clamped = max(0.0, rel_in_motion)
        clipped_dur = (
            min(ev.duration_s, play_dur_s - rel_clamped)
            if play_dur_s is not None
            else ev.duration_s
        )
        if clipped_dur <= BOUND_TOL_S:
            continue
        splice_at = start_s + rel_clamped
        if total_s is not None:
            if splice_at >= total_s - BOUND_TOL_S:
                continue
            clipped_dur = min(clipped_dur, total_s - splice_at)
            if clipped_dur <= BOUND_TOL_S:
                continue
        shifted.append(
            ResolvedSfxEvent(
                seg=ev.seg,
                offset_s=ev.offset_s,
                abs_start_s=splice_at,
                duration_s=clipped_dur,
                sfx_id=ev.sfx_id,
                path=ev.path,
                requested_gain_db=ev.requested_gain_db,
                applied_gain_db=ev.applied_gain_db,
                effective_lufs=ev.effective_lufs,
                clamped=ev.clamped,
                peak_ceiling_db=ev.peak_ceiling_db,
            )
        )

    if not shifted:
        return None

    sfx_range = range(sfx_start_idx, sfx_start_idx + len(shifted))
    overlap = [idx for idx in sfx_range if idx in used]
    if overlap:
        raise ValueError(
            f"SFX 输入索引区间 [{sfx_start_idx}, {sfx_start_idx + len(shifted)}) "
            f"与既有音频输入 {sorted(used)} 冲突（重叠：{overlap}）"
        )

    sfx_inputs: list[str] = []
    for ev in shifted:
        sfx_inputs += ["-i", str(ev.path)]

    sfx_bus = build_sfx_bus_filter(
        shifted,
        total_duration=total_s,
        first_input_idx=sfx_start_idx,
        peak_ceiling_db=peak_ceiling_db,
        out_label="sfxbus",
    )
    if bgm_idx is not None:
        mix = (
            f"{sfx_bus};"
            f"[{voice_idx}:a]aresample=48000,aformat=channel_layouts=stereo[sp_vo];"
            f"[{bgm_idx}:a]aresample=48000,aformat=channel_layouts=stereo[sp_bgm];"
            f"[sp_vo][sp_bgm][sfxbus]amix=inputs=3:duration=first:normalize=0[{out_label}]"
        )
    else:
        mix = (
            f"{sfx_bus};"
            f"[{voice_idx}:a]aresample=48000,aformat=channel_layouts=stereo[sp_vo];"
            f"[sp_vo][sfxbus]amix=inputs=2:duration=first:normalize=0[{out_label}]"
        )
    return sfx_inputs, mix


def build_splice_mux_cmd(
    *,
    v_list: Path,
    a_list: Path,
    out_mp4: Path,
    vo_full: Path,
    bgm_file: Path | None = None,
    sfx_events: Sequence[ResolvedSfxEvent] = (),
    motion_start_s: float = 0.0,
    motion_audio_offset_s: float = 0.0,
    motion_play_dur_s: float | None = None,
    total_dur_s: float | None = None,
    peak_ceiling_db: float | None = None,
) -> tuple[list[str], bool, int]:
    """为 `tools/motion_render.py --splice` 构造最终连切封装 ffmpeg 命令（纯函数）。

    返回 `(cmd, needs_vo_concat, mixed_sfx_count)`：
    - 无 BGM 且无命中本窗口的 SFX 时，直接 concat `v_list` + `a_list`（100% 保持原样，`needs_vo_concat=False`）；
    - 有 BGM 或有命中 SFX 时，`needs_vo_concat=True`（由调用方先将 `a_list` 合并为 `vo_full`），
      再把人声、可选 BGM 与可选动效 SFX 总线按 `duration=first:normalize=0` 立体声混音封装。
    """
    sfx_mix = (
        build_splice_sfx_mix_args(
            sfx_events,
            voice_input_idx=1,
            bgm_input_idx=2 if bgm_file is not None else None,
            motion_start_s=motion_start_s,
            motion_audio_offset_s=motion_audio_offset_s,
            motion_play_dur_s=motion_play_dur_s,
            total_dur_s=total_dur_s,
            peak_ceiling_db=peak_ceiling_db,
            out_label="aout",
        )
        if sfx_events
        else None
    )
    ff = ffmpeg_env.ffmpeg_cmd_name()
    if sfx_mix is not None:
        sfx_inputs, filter_complex = sfx_mix
        bgm_inputs = ["-i", str(bgm_file)] if bgm_file is not None else []
        cmd = [
            ff, "-v", "error", "-y",
            "-f", "concat", "-safe", "0", "-i", str(v_list),
            "-i", str(vo_full), *bgm_inputs, *sfx_inputs,
            "-filter_complex", filter_complex,
            "-map", "0:v", "-map", "[aout]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart", str(out_mp4),
        ]
        return cmd, True, len(sfx_inputs) // 2
    if bgm_file is not None:
        cmd = [
            ff, "-v", "error", "-y",
            "-f", "concat", "-safe", "0", "-i", str(v_list),
            "-i", str(vo_full), "-i", str(bgm_file),
            "-filter_complex", "[1:a][2:a]amix=inputs=2:duration=first:normalize=0[aout]",
            "-map", "0:v", "-map", "[aout]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart", str(out_mp4),
        ]
        return cmd, True, 0
    cmd = [
        ff, "-v", "error", "-y",
        "-f", "concat", "-safe", "0", "-i", str(v_list),
        "-f", "concat", "-safe", "0", "-i", str(a_list),
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart", str(out_mp4),
    ]
    return cmd, False, 0
