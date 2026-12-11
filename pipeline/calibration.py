"""标定值写入（D60）：人看测量结果拍板，agent 经人审卡把值和标定实录写进 config。

    python -m pipeline.calibration show <键路径>                         # 只读
    python -m pipeline.calibration set <键路径> <值> --evidence "<标定实录>"   # 弹卡写入
    python -m pipeline.calibration set <键路径> <值> --evidence "…" --approved-by "<谁、何时、怎么批的>"  # 终端直调（D110）

AGENTS.md Code Freeze 的第二个窄口子（第一个是读音表，D51）：只放下表这些**按番 / 按条件
标定的数**，其余 config 照旧只读。写法同 `corrections.write_global_entry`：往返格式校验
（写回不能动到别的字节）、读后 digest 防并发、原子替换；实录追加进对应的 `_note`，
标定证据和值落在同一个文件里（ADR-0003「这里的数全部实测得来」）。

| 键路径 | 文件 | 取值域 |
|---|---|---|
| `visual.scene_threshold.<番>`、`visual.scene_threshold.<番>/SPxx` | project.json | `scdet` 3–50；`transnetv2` 0.1–0.99 |
| `visual.shot_detector.<池>`、`visual.shot_detector.<池>/SPxx` | project.json | `scdet` / `transnetv2` |
| `visual.presence_producer_by_pool.<池>` | project.json | `ccip` / `arcface` / `tagger` / `none` |
| `visual.caption_prompt_version.<池>` | project.json | `v1` / `v2` |
| `visual.caption_prompt_profile.<池>` | project.json | `anime` / `live_action` |
| `visual.ccip_same.<番>`、`visual.ccip_margin.<番>` | project.json | (0, 1] / [0, 1] |
| `visual.arcface_same.<池>`、`visual.arcface_margin.<池>` | project.json | (0, 1] / [0, 1] |
| `visual.face_expand.<番>` | project.json | 1–3 |
| `script.cpm` | project.json | 150–400 |
| `script.turn_gap` | project.json | 0–3 秒 |
| `scenes.<番>.no_match` | scenes.json | 0–1 |
| `titles.<歌名>` | voice.json | 0.1–30 秒 |
| `voices.<音色名>.cpm` | voice.json | 80–400 |
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from . import paths
from .keys import SP_NUM
from .script_fields import DEFAULT_VOICE

EVIDENCE_MIN_CHARS = 20


class CalibrationError(Exception):
    """写不进去的原因（不合白名单、越界、格式或并发问题），原样给人看。"""


@dataclass(frozen=True)
class Rule:
    file: str                      # config/ 下的文件名
    prefix: str                    # 键路径前缀
    suffix: str                    # 键路径后缀（scenes 的 `.no_match`）
    container: tuple[str, ...]     # 值所在的字典路径；名字为空时（script.cpm）最后一段即键
    note: tuple[str, ...] | None   # 实录追加到的 `_note` 路径；None = 追加到 `<容器>/<名字>` 同级的 note_key
    note_key: str | None           # scenes 的 `<番>._no_match_note`
    lo: float | None = None
    hi: float | None = None
    strict_lo: bool = False        # True 时要求值严格大于 lo（如 same > 0，防止 assign_faces 抛 ValueError）
    integer: bool = False
    named: bool = True             # False：键路径就是完整键（script.cpm）
    allow_sp: bool = False         # 名字可带 `/SPxx`（scene_threshold / shot_detector 的按集键覆盖）
    choices: tuple[str, ...] = ()  # 非空时为受控枚举字符串（如 shot_detector / presence_producer_by_pool）


RULES: tuple[Rule, ...] = (
    Rule("project.json", "visual.scene_threshold.", "", ("visual", "scene_threshold"),
         ("visual", "_scene_threshold_note"), None, 3, 50, allow_sp=True),
    Rule("project.json", "visual.shot_detector.", "", ("visual", "shot_detector"),
         ("visual", "_shot_detector_note"), None, allow_sp=True, choices=("scdet", "transnetv2")),
    Rule("project.json", "visual.presence_producer_by_pool.", "", ("visual", "presence_producer_by_pool"),
         ("visual", "_presence_producer_note"), None, choices=("ccip", "arcface", "tagger", "none")),
    Rule("project.json", "visual.caption_prompt_version.", "", ("visual", "caption_prompt_version"),
         ("visual", "_caption_prompt_note"), None, choices=("v1", "v2")),
    Rule("project.json", "visual.caption_prompt_profile.", "", ("visual", "caption_prompt_profile"),
         ("visual", "_caption_prompt_note"), None, choices=("anime", "live_action")),
    Rule("project.json", "visual.ccip_same.", "", ("visual", "ccip_same"),
         ("visual", "_ccip_note"), None, 0, 1, strict_lo=True),
    Rule("project.json", "visual.ccip_margin.", "", ("visual", "ccip_margin"), ("visual", "_ccip_note"), None, 0, 1),
    Rule("project.json", "visual.arcface_same.", "", ("visual", "arcface_same"),
         ("visual", "_arcface_note"), None, 0, 1, strict_lo=True),
    Rule("project.json", "visual.arcface_margin.", "", ("visual", "arcface_margin"), ("visual", "_arcface_note"), None, 0, 1),
    Rule("project.json", "visual.face_expand.", "", ("visual", "face_expand"), ("visual", "_ccip_note"), None, 1, 3),
    Rule("project.json", "script.cpm", "", ("script",), ("script", "_cpm_note"), None, 150, 400,
         integer=True, named=False),
    Rule("project.json", "script.turn_gap", "", ("script",), ("script", "_turn_gap_note"), None, 0.0, 3.0,
         named=False),
    Rule("scenes.json", "scenes.", ".no_match", (), None, "_no_match_note", 0, 1),
    Rule("voice.json", "titles.", "", ("titles",), ("titles", "_note"), None, 0.1, 30),
    Rule("voice.json", "voices.", ".cpm", ("voices",), ("voices", "_note"), None, 80, 400, integer=True),
)

#: 名字不许以 `_` 开头（下划线键是注释，写进去会覆盖 `_note`）、不许带换行与路径分隔符。
_NAME = re.compile(r"^[^_./\s][^/\n\r]*$")
_NAME_SP = re.compile(rf"^([^_./\s][^/\n\r]*?)(/SP{SP_NUM})?$")


@dataclass(frozen=True)
class Target:
    rule: Rule
    name: str        # 番 / 番/SPxx / 歌名 / 音色名；script.* 为 ""

    @property
    def path(self) -> Path:
        return paths.CONFIG / self.rule.file

    def key_path(self) -> tuple[str, ...]:
        if not self.rule.named:
            leaf = self.rule.prefix.rsplit(".", 1)[-1]
            return self.rule.container + (leaf,)
        if self.rule.suffix:
            leaf = self.rule.suffix.lstrip(".")
            return self.rule.container + (self.name, leaf)
        return self.rule.container + (self.name,)

    def note_path(self) -> tuple[str, ...]:
        if self.rule.note is not None:
            return self.rule.note
        return (self.name, self.rule.note_key or "_note")


def parse_target(key: str) -> Target:
    key = key.strip()
    for rule in RULES:
        if not rule.named:
            if key == rule.prefix:
                return Target(rule, "")
            continue
        if key.startswith(rule.prefix) and key.endswith(rule.suffix):
            name = key[len(rule.prefix): len(key) - len(rule.suffix) if rule.suffix else None]
            ok = (_NAME_SP if rule.allow_sp else _NAME).match(name)
            if not name or not ok or (rule.allow_sp and "/" in name and not ok.group(2)):
                raise CalibrationError(f"名字「{name}」不合用：不能空、不能以 _ 开头（那是注释键）、不能含换行或 /"
                                       + ("（按集键覆盖写成 <番>/SPxx）" if rule.allow_sp else ""))
            if rule.prefix == "voices." and name == DEFAULT_VOICE:
                raise CalibrationError(
                    f"音色名不能使用保留字 '{DEFAULT_VOICE}'；默认音色语速请标定 script.cpm"
                )
            return Target(rule, name)
    allowed = "、".join(r.prefix + ("<名>" if r.named else "") + r.suffix for r in RULES)
    raise CalibrationError(f"键路径「{key}」不在标定白名单内（AGENTS.md Code Freeze 例外只放：{allowed}）")


def _fmt_value(v) -> str:
    return f"{v:g}" if isinstance(v, (int, float)) else str(v)


def _scene_threshold_bounds(target: Target, cfg: dict | None) -> tuple[float, float]:
    """根据该池已配置的 `shot_detector` 决定 `scene_threshold` 合法量纲。

    `scdet` 下界与扫描下限 `shots.SCAN_THRESHOLD`（3.0）齐平，为 [3, 50]；
    `transnetv2` 下界与扫描下限 `shots.TRANSNET_SCAN_THRESHOLD`（0.1）齐平，为 [0.1, 0.99]，
    防止低阈值落入扫描截断区或两套量纲互相误填。
    """
    assert target.rule.lo is not None and target.rule.hi is not None
    if cfg is not None and target.rule.prefix == "visual.scene_threshold.":
        det_table = _get(cfg, ("visual", "shot_detector"))
        if isinstance(det_table, dict):
            pool = target.name.partition("/")[0]
            det = det_table.get(target.name) or det_table.get(pool)
            if det == "transnetv2":
                from . import shots

                return shots.TRANSNET_SCAN_THRESHOLD, 0.99
    return target.rule.lo, target.rule.hi


def parse_value(target: Target, raw: str, *, cfg: dict | None = None) -> float | int | str:
    r = target.rule
    if r.choices:
        val = raw.strip()
        if val not in r.choices:
            raise CalibrationError(f"值「{raw}」不合法，可选：{' / '.join(r.choices)}")
        return val
    try:
        v = float(raw)
    except ValueError:
        raise CalibrationError(f"值「{raw}」不是数") from None
    lo, hi = _scene_threshold_bounds(target, cfg)
    if r.strict_lo:
        if not (lo < v <= hi):
            raise CalibrationError(f"值 {raw} 超出取值域 ({lo:g}, {hi:g}]（必须严格大于 {lo:g}）")
    elif not (lo <= v <= hi):
        raise CalibrationError(f"值 {raw} 超出取值域 {lo:g}–{hi:g}")
    if r.integer:
        if v != int(v):
            raise CalibrationError(f"{r.prefix} 只收整数，收到 {raw}")
        return int(v)
    return v


def _load(path: Path) -> tuple[dict, bytes]:
    if not path.exists():
        ex = path.with_name(f"{path.stem}.example.json")
        hint = f"（请先从 config/{ex.name} 复制创建）" if ex.exists() else ""
        raise CalibrationError(f"缺少 config/{path.name}{hint}")
    raw = path.read_bytes()
    cfg = json.loads(raw.decode("utf-8"))
    if _dump(cfg, raw).encode("utf-8") != raw:
        raise CalibrationError(f"config/{path.name} 的排版与标准 JSON 输出不一致，自动写入会改动其他行；请人手改。")
    return cfg, raw


def _dump(cfg: dict, original: bytes) -> str:
    text = json.dumps(cfg, ensure_ascii=False, indent=2)
    return text + "\n" if original.endswith(b"\n") else text


def _get(cfg: dict, keys: tuple[str, ...]):
    cur = cfg
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return None
        cur = cur[k]
    return cur


def _set(cfg: dict, keys: tuple[str, ...], value) -> None:
    cur = cfg
    for k in keys[:-1]:
        nxt = cur.setdefault(k, {})
        if not isinstance(nxt, dict):
            raise CalibrationError(f"{'.'.join(keys)} 的上一层不是对象，结构不认识，请人手改")
        cur = nxt
    cur[keys[-1]] = value


def _source_text(via_card: bool, approved_by: str | None) -> str:
    """实录里「这个数怎么批下来的」（D110）。

    实录是以后判断「这个数谁拍的板」的依据：只有 AVA 里经人审卡执行时作业环境才带
    `jobs.HUMAN_CARD_ENV`；终端直调没经过任何卡，必须由调用者写明批准来历，不许冒用「人审卡」。
    """
    if via_card:
        return "经 AVA `calibration set` 人审卡写入"
    who = (approved_by or "").strip()
    if not who:
        raise CalibrationError(
            "这次是从命令行直接写入，没经过 AVA 人审卡：加 --approved-by \"<谁、何时、怎么批的>\"，"
            "如实写进实录（例：--approved-by \"人 2026-10-17 对话中口头授权\"）")
    return f"命令行直调 `calibration set` 写入，批准：{who}"


def _evidence_line(target: Target, value, old, evidence: str, source: str) -> str:
    label = target.name or ".".join(target.key_path())
    return (f"\n\n**{label} = {_fmt_value(value)}**（{date.today().isoformat()}，{source}；"
            f"旧值 {old if old is not None else '无'}）：{evidence.strip()}")


def plan(key: str, raw_value: str, evidence: str, *, via_card: bool = False,
         approved_by: str | None = None) -> dict:
    """不落盘的写入计划：旧值、新值、追加的实录、影响面。"""
    target = parse_target(key)
    cfg, _raw = _load(target.path)
    value = parse_value(target, raw_value, cfg=cfg)
    if len(evidence.strip()) < EVIDENCE_MIN_CHARS:
        raise CalibrationError(f"标定实录太短（{len(evidence.strip())} 字，至少 {EVIDENCE_MIN_CHARS} 字）："
                               "写清测了什么、在哪集、看到什么、为什么取这个数")
    source = _source_text(via_card, approved_by)
    if target.rule.prefix == "visual.caption_prompt_version." and value == "v1":
        cur_prof = _get(cfg, ("visual", "caption_prompt_profile", target.name))
        if cur_prof == "live_action":
            raise CalibrationError(
                f"《{target.name}》当前 prompt_profile 为 live_action，不能设为 v1（live_action 模板仅在 v2 可用）"
            )
    if target.rule.prefix == "visual.caption_prompt_profile." and value == "live_action":
        cur_ver = _get(cfg, ("visual", "caption_prompt_version", target.name))
        if cur_ver == "v1":
            raise CalibrationError(
                f"《{target.name}》已显式锁为 prompt_version=v1，不能切为 live_action；"
                f"先将 visual.caption_prompt_version.{target.name} 设为 v2"
            )
    if target.rule.prefix == "voices.":
        entry = _get(cfg, ("voices", target.name))
        if not isinstance(entry, dict):
            raise CalibrationError(
                f"config/voice.json 的 voices 表里还没有音色「{target.name}」，"
                f"请先登记 ref_audio 再标定其 cpm"
            )
    old = _get(cfg, target.key_path())
    if isinstance(old, dict):
        raise CalibrationError(f"{key} 现在是一个对象，不是标量值——结构不认识，请人手改")
    return {"target": target, "value": value, "old": old,
            "note": _evidence_line(target, value, old, evidence, source), "impact": impact(target, value)}


def impact(target: Target, value) -> list[str]:
    """改这个数会让哪些已有产物过期（卡面与命令输出都给人看）。"""
    p = target.rule.prefix
    if p == "visual.scene_threshold.":
        from . import shots

        anime, _, key = target.name.partition("/")
        pattern = f"{anime}_{key}.json" if key else f"{anime}_*.json"
        stale = []
        for f in sorted(shots.SHOTS_DIR.glob(pattern)) if shots.SHOTS_DIR.is_dir() else ():
            try:
                thr = json.loads(f.read_text(encoding="utf-8"))["meta"]["scene_threshold"]
            except (OSError, ValueError, KeyError):
                continue
            if abs(thr - value) > 1e-9:
                stale.append(f.stem.removeprefix(f"{anime}_"))
        if not stale:
            return ["已有镜头表与新值一致（或还没建），无需重建"]
        return [f"已建镜头表里 {len(stale)} 集用的是旧阈值，load() 会判过期，要 shots rebuild："
                + "、".join(stale[:12]) + ("…" if len(stale) > 12 else "")]
    if p == "visual.shot_detector.":
        from . import shots

        anime, _, key = target.name.partition("/")
        pattern = f"{anime}_{key}.json" if key else f"{anime}_*.json"
        stale = []
        for f in sorted(shots.SHOTS_DIR.glob(pattern)) if shots.SHOTS_DIR.is_dir() else ():
            try:
                det = shots._detector_from_meta(json.loads(f.read_text(encoding="utf-8"))["meta"].get("detector"))
            except (OSError, ValueError, KeyError):
                continue
            if det != value:
                stale.append(f.stem.removeprefix(f"{anime}_"))
        if not stale:
            return [f"设置《{target.name}》切镜后端为 {value}（无冲突旧镜头表）"]
        return [f"已建镜头表里 {len(stale)} 集由旧后端生成，无法 rebuild，须重跑 shots build："
                + "、".join(stale[:12]) + ("…" if len(stale) > 12 else "")]
    if p == "visual.presence_producer_by_pool.":
        if value == "none":
            return [f"关闭《{target.name}》通道 1：稿件写 `人物:` 会当场报错指引改用 `锚点:` / `查询:` / `场景:`"]
        return [f"《{target.name}》通道 1 切为 {value}；其他 producer 的旧 presence 索引会被 load_presence 硬拒，须重建"]
    if p in ("visual.caption_prompt_version.", "visual.caption_prompt_profile."):
        return [
            f"变更《{target.name}》VLM 打标口径为 {value}：旧口径 captions / scene 索引会被硬拒，"
            f"须重跑 shots caption-frames → vindex captions → vindex embed"
        ]
    if p in ("visual.ccip_same.", "visual.ccip_margin.", "visual.face_expand."):
        return ["改了要从 faces detect 起重跑这部番的整条人脸链（_ccip_note）"]
    if p in ("visual.arcface_same.", "visual.arcface_margin."):
        return [f"改了要重跑 `python -m pipeline.faces presence {target.name}` 并跑 `vprobe presence` 抽检（无需重跑 detect/cluster）"]
    if p == "script.cpm":
        return ["影响所有期的语速粗算（章节顶栏预估格宽与单句 TTS 时长估算）"]
    if p == "script.turn_gap":
        return ["影响多音色对话期的默认换人段尾停顿（已有新 manifest 的期重跑 tts 会原地无损重垫）"]
    if p == "scenes.":
        return ["影响这部番的画面检索门槛（no_match）与补丁池默认 floor"]
    if p == "voices.":
        return [f"影响音色「{target.name}」的 TTS 时长门禁估算与章节顶栏预估格宽"]
    return ["影响含这个歌名的段的时长估算与回读豁免"]


def write(key: str, raw_value: str, evidence: str, *, via_card: bool = False,
          approved_by: str | None = None) -> dict:
    p = plan(key, raw_value, evidence, via_card=via_card, approved_by=approved_by)
    target: Target = p["target"]
    cfg, raw = _load(target.path)
    _set(cfg, target.key_path(), p["value"])
    note_keys = target.note_path()
    _set(cfg, note_keys, str(_get(cfg, note_keys) or "") + p["note"])
    text = _dump(cfg, raw)
    if hashlib.sha256(target.path.read_bytes()).digest() != hashlib.sha256(raw).digest():
        raise CalibrationError(f"config/{target.path.name} 在读取之后被改过（有人在手改？），本次未写入；重新提议即可。")
    tmp = target.path.with_name(target.path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target.path)
    return p


def preview(argv: list[str]) -> tuple[bool, list[str]]:
    """弹卡前预检（不落盘）：(能否写入, 卡面行)。`argv` 为模块名之后的参数。"""
    try:
        ns = _parser().parse_args(argv)
    except SystemExit:
        return False, [f"参数不合用法：{' '.join(argv)}（见 python -m pipeline.calibration -h）"]
    if ns.cmd != "set":
        return True, []
    try:
        p = plan(ns.key, ns.value, ns.evidence, via_card=True)   # 预检只在弹卡前跑：批了就是经卡执行
    except (CalibrationError, OSError, ValueError) as exc:
        return False, [str(exc)]
    t: Target = p["target"]
    return True, [f"写入：config/{t.rule.file} 的 {'.'.join(t.key_path())}（全局配置，所有期生效）",
                  f"旧值 {p['old'] if p['old'] is not None else '无'} → 新值 {_fmt_value(p['value'])}",
                  f"实录追加进 {'.'.join(t.note_path())}：{p['note'].strip()[:200]}",
                  *(f"影响：{line}" for line in p["impact"])]


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m pipeline.calibration", description="标定值写入（D60）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set", help="写一个标定值（弹人审卡）")
    s.add_argument("key")
    s.add_argument("value")
    s.add_argument("--evidence", required=True, help="标定实录：测了什么、在哪集、看到什么、为什么取这个数")
    s.add_argument("--approved-by", default=None,
                   help="命令行直调时必填：谁、何时、怎么批的（AVA 经人审卡执行时不用给）")
    sh = sub.add_parser("show", help="看一个标定值与它的实录（只读）")
    sh.add_argument("key")
    return ap


def main(argv: list[str] | None = None) -> int:
    ns = _parser().parse_args(argv)
    try:
        if ns.cmd == "show":
            target = parse_target(ns.key)
            cfg, _ = _load(target.path)
            print(f"{ns.key} = {_get(cfg, target.key_path())}")
            note = str(_get(cfg, target.note_path()) or "")
            print(f"实录（{'.'.join(target.note_path())}，末 400 字）：{note[-400:] if note else '无'}")
            return 0
        from .jobs import HUMAN_CARD_ENV

        p = write(ns.key, ns.value, ns.evidence, via_card=os.environ.get(HUMAN_CARD_ENV) == "1",
                  approved_by=ns.approved_by)
    except CalibrationError as exc:
        raise SystemExit(f"FAIL {exc}") from None
    t: Target = p["target"]
    print(f"OK config/{t.rule.file} {'.'.join(t.key_path())}：{p['old']} → {_fmt_value(p['value'])}（实录已追加）")
    for line in p["impact"]:
        print(f"   {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
