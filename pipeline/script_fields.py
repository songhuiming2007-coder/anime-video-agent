"""稿件结构字段与音色配置纯 stdlib 共享层。

独立为纯标准库叶子模块（仅依赖 stdlib + `pipeline.paths`，不引入 pypinyin/torch/numpy），
供 `check_script`、`chapters`、`align`、`cloud`、`tts` 共同调用，避免各端正则分叉与
`check_script` 误拉入重依赖。
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from . import paths

# 保留音色名：表示显式使用 config/voice.json 顶层默认 ref_audio，不许在 voices 表中作键名。
DEFAULT_VOICE = "default"

# 显式段尾停顿（`停顿: <秒>`）的合法范围。
# 下限 0.0 允许打断/抢话紧接（句首尾仍保留 TRIM_PAD_S×2 = 60ms 气口与余弦淡边，不会爆音）；
# 上限 3.0 防止误把段号或毫秒填进停顿字段（如 `停顿: 15`）造成长时间冷场，
# 对应无 BGM 场景下由 qc._silence_exempt 按 manifest.pause_after 声明豁免。
PAUSE_MIN_S = 0.0
PAUSE_MAX_S = 3.0

# 相邻两段切换说话人（`音色` 不同）时的默认段尾停顿秒数（`config/project.json` 的 `script.turn_gap`）。
# 单音色快腔独白（~257 CPM）的 `para_gap = 0.72s` 放到慢腔双人/多人对手戏（155–185 CPM）里
# 几乎等于上一人尾音刚落、下一人立刻抢答；多出 0.36s（总段间呼吸约 1.14s）留出「听完再接」的对手戏节奏。
DEFAULT_TURN_GAP = 1.08

# `## 段落 N` 块的正文区间：到任意下一个 `## ` 二级标题（段落/音乐段/章节/角色对照表/备注等）或 `### 子节` 或文尾。
# 兼容 LF 与 CRLF（`[ \t]*\r?\n`），与 chapters.py / music.py 的 `^##\s+` 块边界同口径，避免跨块误吞字段。
SEGMENT_BLOCK_RE = re.compile(
    r"^##\s*段落\s*(\S+)[ \t]*\r?\n(.*?)(?=^##\s+|^###\s*子节|\Z)",
    re.M | re.S,
)

# 顶层结构块头：用于按顺序扫描段落与前景音乐段相对位置（识别相邻段落间是否隔着前景音乐段）。
# 段落标题与 SEGMENT_BLOCK_RE 同口径（行尾不允许多余后缀），并在任意 `## ` 二级标题或 `### 子节` 截断。
_STRUCT_HEAD_RE = re.compile(
    r"^(?:##\s*(?P<seg_kw>段落)\s*(?P<seg_label>\S+)[ \t]*$"
    r"|##\s*(?P<mus_kw>音乐段|原声段)\s*(?P<mus_label>[^\s·:：]+)"
    r"|##\s+|###\s*子节)",
    re.M,
)
_STATUS_BGM_RE = re.compile(r"^状态[：:][ \t]*背景铺底", re.M)


def parse_pause_value(raw: str) -> float:
    """解析稿件 `停顿:` 字段值（支持 `1.5` / `1.5s` / `1.5秒`），越界或非数字抛 ValueError。纯函数。"""
    cleaned = raw.strip()
    if cleaned.endswith(("秒", "s", "S")):
        cleaned = cleaned[:-1].strip()
    try:
        val = float(cleaned)
    except ValueError as ex:
        raise ValueError(f"无法解析为秒数：{raw!r}") from ex
    if not math.isfinite(val):
        raise ValueError(f"停顿秒数不能为非有限值：{raw!r}")
    if val < PAUSE_MIN_S or val > PAUSE_MAX_S:
        raise ValueError(
            f"停顿 {val:g}s 超出允许范围 [{PAUSE_MIN_S:g}, {PAUSE_MAX_S:g}]s"
        )
    rounded = round(val, 3)
    return 0.0 if rounded == 0.0 else rounded


def find_single_line_fields(block: str, field_name: str) -> list[str]:
    """提取段块内全部 `<field_name>:` 同行值（不跨行吞噬，保留空串以拦截空值）。"""
    pat = re.compile(rf"^{re.escape(field_name)}[：:][ \t]*([^\r\n]*)$", re.M)
    return [m.group(1).strip() for m in pat.finditer(block)]


def iter_segment_blocks(text: str) -> list[tuple[str, str]]:
    """按统一边界切出全部 `(段落号, 段块正文)`（统一换行符并按音乐段/章节截断）。"""
    norm = text.replace("\r\n", "\n")
    return [(m.group(1), m.group(2)) for m in SEGMENT_BLOCK_RE.finditer(norm)]


def iter_segment_blocks_with_music_gap(text: str) -> list[tuple[str, str, bool]]:
    """切出 `(段落号, 段块正文, 之后到下一段落前是否夹有前景音乐段)`。

    背景铺底块（`状态: 背景铺底`）为零时长 BGM 标记，不阻断相邻段落的说话人切换停顿；
    前景音乐段/原声试看块本身占据独立成片时段，其前一段落不再视作「紧接换人」。
    """
    norm = text.replace("\r\n", "\n")
    matches = list(_STRUCT_HEAD_RE.finditer(norm))
    items: list[tuple[str, str, str]] = []
    for idx, m in enumerate(matches):
        if m.group("seg_kw") is not None:
            kind, label = "段落", m.group("seg_label")
        elif m.group("mus_kw") is not None:
            kind, label = m.group("mus_kw"), m.group("mus_label")
        else:
            continue
        line_end = norm.find("\n", m.start())
        body_start = len(norm) if line_end == -1 else line_end + 1
        body_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(norm)
        body = norm[body_start:body_end]
        if kind == "音乐段" and _STATUS_BGM_RE.search(body):
            continue
        items.append((kind, label, body))

    out: list[tuple[str, str, bool]] = []
    for i, (kind, label, body) in enumerate(items):
        if kind != "段落":
            continue
        has_fg_music_before_next_seg = False
        for nxt_kind, _, _ in items[i + 1 :]:
            if nxt_kind == "段落":
                break
            if nxt_kind in ("音乐段", "原声段"):
                has_fg_music_before_next_seg = True
        out.append((label, body, has_fg_music_before_next_seg))
    return out


def merge_voices_dict(base_voices: Any, child_voices: Any) -> dict:
    """字段级合并 `voices` 字典：同名音色条目合并字段，避免覆盖 `cpm` 时抹掉 `ref_audio`/锚点。"""
    merged: dict = {}
    if isinstance(base_voices, dict):
        for k, v in base_voices.items():
            merged[k] = dict(v) if isinstance(v, dict) else v
    if isinstance(child_voices, dict):
        for k, v in child_voices.items():
            if isinstance(v, dict) and isinstance(merged.get(k), dict):
                merged[k] = {**merged[k], **v}
            else:
                merged[k] = dict(v) if isinstance(v, dict) else v
    return merged


def merge_voice_config_dicts(base: dict, child: dict) -> dict:
    """合并基础 voice 配置与 `_extends` 子配置（对 `voices` / `emotions` 做字段级合并）。"""
    base_voices = base.get("voices")
    child_voices = child.get("voices")
    base_emotions = base.get("emotions")
    child_emotions = child.get("emotions")
    merged = {**base, **{k: v for k, v in child.items() if k != "_extends"}}
    if isinstance(base_voices, dict) and isinstance(child_voices, dict):
        merged["voices"] = merge_voices_dict(base_voices, child_voices)
    if isinstance(base_emotions, dict) and isinstance(child_emotions, dict):
        merged["emotions"] = merge_voices_dict(base_emotions, child_emotions)
    return merged


def load_voice_cfg_with_extends(path: Path, *, _seen: frozenset[Path] = frozenset()) -> dict:
    """读取单份 voice JSON 并递归解析 `_extends`（字段级合并 `voices`）。文件不存在抛 FileNotFoundError。"""
    resolved = path.resolve()
    if resolved in _seen:
        raise ValueError(f"voice 配置存在循环 _extends：{path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {}
    extends = raw.get("_extends")
    if extends:
        base_path = Path(str(extends))
        if not base_path.is_absolute():
            base_path = path.parent / base_path
        if base_path.is_file():
            base = load_voice_cfg_with_extends(base_path, _seen=_seen | {resolved})
            return merge_voice_config_dicts(base, raw)
    return raw


def load_effective_voice_cfg(
    config_dir: Path | None = None,
    *,
    fallback_example: Path | None = None,
    strict: bool = False,
) -> dict:
    """读取本机生效的 voice 配置视图（合并 `voice.json` 与可选 `voice.cloud.json` 的 `voices`）。

    供 `check_script` / `chapters` 使用：
    - 仅在 `voice.cloud.json` 中新增或覆写字段（如 `cpm`）的音色也会被机检与章节预估识别；
    - 本机未建 `voice.json`（fresh clone / CI）时回退模板 `voice.example.json`；
    - `strict=True`（机检路径）遇损坏 JSON 或循环 `_extends` 显式抛错，不静默回退为空字典。
    """
    cdir = config_dir or paths.CONFIG
    base_path = cdir / "voice.json"
    if not base_path.is_file():
        ex = cdir / "voice.example.json"
        if ex.is_file():
            base_path = ex
        elif fallback_example is not None and fallback_example.is_file():
            base_path = fallback_example

    cfg: dict = {}
    if base_path.is_file():
        try:
            cfg = load_voice_cfg_with_extends(base_path)
        except (OSError, json.JSONDecodeError, ValueError):
            if strict:
                raise
            cfg = {}

    cloud_path = cdir / "voice.cloud.json"
    if cloud_path.is_file():
        try:
            cloud_cfg = load_voice_cfg_with_extends(cloud_path)
        except (OSError, json.JSONDecodeError, ValueError):
            if strict:
                raise
            cloud_cfg = {}
        if not cfg:
            cfg = cloud_cfg
        elif isinstance(cloud_cfg.get("voices"), dict):
            cfg = {**cfg, "voices": merge_voices_dict(cfg.get("voices"), cloud_cfg["voices"])}
    return cfg


def parse_positive_cpm(raw_cpm: Any, *, owner: str = "cpm") -> float:
    """校验并转换正有限 CPM 值（拒绝 bool / NaN / Inf / <=0）。非法抛 ValueError。"""
    if isinstance(raw_cpm, bool):
        raise ValueError(f"{owner} 不能是布尔值：{raw_cpm!r}")
    try:
        val = float(raw_cpm)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{owner} 不是有效数字：{raw_cpm!r}") from exc
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"{owner} 必须大于 0 且为有限数字：{raw_cpm!r}")
    return val


def validate_voice_entry(name: str, entry: Any) -> str | None:
    """校验 `voices.<name>` 条目完整性；合法返回 None，非法返回可读错误说明。"""
    if name == DEFAULT_VOICE:
        return f"音色名不能使用保留字 '{DEFAULT_VOICE}'"
    if not isinstance(entry, dict):
        return f"音色 '{name}' 必须是配置对象（dict）"
    ref_audio = entry.get("ref_audio")
    if not isinstance(ref_audio, str) or not ref_audio.strip():
        return f"音色 '{name}' 缺少有效的 ref_audio"
    raw_anc_audio = entry.get("icl_anchor_audio")
    raw_anc_text = entry.get("icl_anchor_text")
    if raw_anc_audio is not None and not isinstance(raw_anc_audio, str):
        return f"音色 '{name}' 的 icl_anchor_audio 必须是字符串或 null"
    if raw_anc_text is not None and not isinstance(raw_anc_text, str):
        return f"音色 '{name}' 的 icl_anchor_text 必须是字符串或 null"
    anc_audio = raw_anc_audio.strip() if isinstance(raw_anc_audio, str) else ""
    anc_text = raw_anc_text.strip() if isinstance(raw_anc_text, str) else ""
    if bool(anc_audio) != bool(anc_text):
        return f"音色 '{name}' 的 icl_anchor_audio 与 icl_anchor_text 必须成对配置（且非空）"
    raw_cpm = entry.get("cpm")
    if raw_cpm is not None:
        try:
            parse_positive_cpm(raw_cpm, owner=f"音色 '{name}' 的 cpm")
        except ValueError as exc:
            return str(exc)
    return None


def parse_voice_cpm_map(voice_cfg: dict) -> dict[str, float]:
    """从 voice 配置提取 `{音色名: cpm}` 映射，忽略注释键与未配/非法 cpm。"""
    out: dict[str, float] = {}
    voices = voice_cfg.get("voices")
    if not isinstance(voices, dict):
        return out
    for name, entry in voices.items():
        k = str(name)
        if k.startswith("_") or k == DEFAULT_VOICE or not isinstance(entry, dict):
            continue
        raw_cpm = entry.get("cpm")
        if raw_cpm is None:
            continue
        try:
            out[k] = parse_positive_cpm(raw_cpm, owner=f"voices.{k}.cpm")
        except ValueError:
            continue
    return out
