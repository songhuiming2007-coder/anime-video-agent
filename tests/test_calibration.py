"""D60：标定值写入（spec `docs/dev/plans/2026-10-09-calibration-and-notes-spec.md` 一节）。

`paths.CONFIG` 指向 tmp 下复制的三份真实 config（只读复制，不改仓库里的）；
`shots.SHOTS_DIR` 指向 tmp，影响面用临时镜头表算。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from pipeline import calibration as C
from pipeline import paths, shots
from pipeline.agent.session import review_tool_call
from pipeline.agent.tools import validate_pipeline_command

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config"
EVID = "S01E01 整集密度表 thr8–12 中位 3.0s，切点抽检 24 个里 20 个真切点，取 10"


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "config"
    d.mkdir()
    proj = json.loads((REPO_CONFIG / "project.example.json").read_text(encoding="utf-8"))
    proj["visual"]["scene_threshold"] = {"罪恶王冠": 10.0, "EGOIST/SP04": 15.0}
    proj["visual"]["ccip_margin"] = {"春物": 0.02}
    (d / "project.json").write_text(json.dumps(proj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    scenes = json.loads((REPO_CONFIG / "scenes.example.json").read_text(encoding="utf-8"))
    scenes["罪恶王冠"] = {"queries": ["a"], "negative": ["b"], "_no_match_note": "初始实录"}
    scenes["春物"] = {"queries": ["c"], "negative": ["d"]}
    (d / "scenes.json").write_text(json.dumps(scenes, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    shutil.copy2(REPO_CONFIG / "voice.example.json", d / "voice.json")
    monkeypatch.setattr(paths, "CONFIG", d)
    monkeypatch.setattr(shots, "SHOTS_DIR", tmp_path / "shots")
    return d


def _load(cfg: Path, name: str) -> dict:
    return json.loads((cfg / name).read_text(encoding="utf-8"))


# ---------- 白名单与取值域 ----------


@pytest.mark.parametrize("key", [
    "visual.min_shot", "visual.tagger", "video.crf", "readings.肉体", "visual.scene_threshold._note",
    "visual.scene_threshold.a/b", "scenes._note.no_match", "script.max_chars",
])
def test_白名单外的键拒(cfg: Path, key: str):
    with pytest.raises(C.CalibrationError):
        C.plan(key, "10", EVID, via_card=True)


@pytest.mark.parametrize("key,value", [
    ("visual.scene_threshold.新番", "0.5"), ("visual.scene_threshold.新番", "2.9"),
    ("visual.ccip_same.新番", "1.5"),
    ("visual.face_expand.新番", "5"), ("script.cpm", "100"), ("script.cpm", "250.5"),
    ("scenes.罪恶王冠.no_match", "-0.1"), ("titles.My Dearest", "40"),
])
def test_越界或类型不对拒(cfg: Path, key: str, value: str):
    with pytest.raises(C.CalibrationError):
        C.plan(key, value, EVID, via_card=True)


def test_实录太短拒(cfg: Path):
    with pytest.raises(C.CalibrationError, match="实录太短"):
        C.plan("visual.scene_threshold.新番", "10", "看着差不多")


# ---------- 写入 ----------


def test_新番阈值写入_实录追加_其余字节不动(cfg: Path):
    before = _load(cfg, "project.json")
    C.write("visual.scene_threshold.新番", "9.5", EVID, via_card=True)
    after = _load(cfg, "project.json")
    assert after["visual"]["scene_threshold"]["新番"] == 9.5
    note = after["visual"]["_scene_threshold_note"]
    assert note.startswith(before["visual"]["_scene_threshold_note"])
    assert "**新番 = 9.5**" in note and EVID in note and "旧值 无" in note
    # 除了这两处，其余全部不变
    after["visual"]["scene_threshold"].pop("新番")
    after["visual"]["_scene_threshold_note"] = before["visual"]["_scene_threshold_note"]
    assert after == before


def test_按集键覆盖与旧值记录(cfg: Path):
    C.write("visual.scene_threshold.EGOIST/SP04", "14", EVID, via_card=True)
    after = _load(cfg, "project.json")
    assert after["visual"]["scene_threshold"]["EGOIST/SP04"] == 14
    assert "旧值 15.0" in after["visual"]["_scene_threshold_note"]


@pytest.mark.parametrize("key,value,where", [
    ("script.cpm", "240", ("project.json", ("script", "cpm"), ("script", "_cpm_note"))),
    ("scenes.罪恶王冠.no_match", "0.59", ("scenes.json", ("罪恶王冠", "no_match"), ("罪恶王冠", "_no_match_note"))),
    ("titles.My Dearest", "1.5", ("voice.json", ("titles", "My Dearest"), ("titles", "_note"))),
    ("visual.ccip_margin.春物", "0.03", ("project.json", ("visual", "ccip_margin", "春物"), ("visual", "_ccip_note"))),
])
def test_各类目标写对位置(cfg: Path, key: str, value: str, where):
    fname, vkeys, nkeys = where
    C.write(key, value, EVID, via_card=True)
    d = _load(cfg, fname)
    cur = d
    for k in vkeys:
        cur = cur[k]
    assert cur == (int(value) if key == "script.cpm" else float(value))
    note = d
    for k in nkeys:
        note = note[k]
    assert EVID in note


def test_没有note键的番新建note(cfg: Path):
    C.write("scenes.春物.no_match", "0.55", EVID, via_card=True)
    assert EVID in _load(cfg, "scenes.json")["春物"]["_no_match_note"]


def test_读后被人手改_拒写(cfg: Path, monkeypatch):
    real_load = C._load
    calls = []

    def racing(path):
        got = real_load(path)
        calls.append(path)
        if len(calls) == 2:  # write 自己那次读之后、落盘之前，有人手改了文件
            path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
        return got

    monkeypatch.setattr(C, "_load", racing)
    with pytest.raises(C.CalibrationError, match="被改过"):
        C.write("visual.scene_threshold.新番", "10", EVID, via_card=True)


def test_排版不标准拒写(cfg: Path):
    p = cfg / "scenes.json"
    p.write_text(json.dumps(json.loads(p.read_text(encoding="utf-8")), ensure_ascii=False, indent=4), encoding="utf-8")
    with pytest.raises(C.CalibrationError, match="排版"):
        C.plan("scenes.春物.no_match", "0.5", EVID, via_card=True)


def test_影响面列出要重建的集(cfg: Path, tmp_path: Path):
    sd = tmp_path / "shots"
    sd.mkdir()
    for key, thr in (("S01E01", 10.0), ("S01E02", 8.0)):
        (sd / f"新番_{key}.json").write_text(json.dumps({"meta": {"scene_threshold": thr}, "shots": []}),
                                             encoding="utf-8")
    p = C.plan("visual.scene_threshold.新番", "8", EVID, via_card=True)
    assert "S01E01" in p["impact"][0] and "S01E02" not in p["impact"][0]


# ---------- 接入：白名单、免卡、弹卡前预检 ----------


def _review(command: str, tmp_path: Path):
    ep = tmp_path / "data" / "episodes" / "01"
    ep.mkdir(parents=True, exist_ok=True)
    return review_tool_call("run_pipeline", {"command": command}, ep_dir=ep, scope="asset", root=None)


def test_show免卡_set弹卡且卡上有旧值新值(cfg: Path, tmp_path: Path):
    assert validate_pipeline_command("calibration show script.cpm")[0]
    assert _review("calibration show script.cpm", tmp_path).action == "allow"
    v = _review(f'calibration set visual.scene_threshold.罪恶王冠 9 --evidence "{EVID}"', tmp_path)
    assert v.action == "ask"
    card = v.request.card_text
    assert "[全局配置]" in card and "旧值 10.0 → 新值 9" in card and "config/project.json" in card


def test_set不成立在弹卡前拒(cfg: Path, tmp_path: Path):
    v = _review(f'calibration set visual.min_shot 1 --evidence "{EVID}"', tmp_path)
    assert v.action == "reject" and "白名单" in v.reason
    v = _review('calibration set script.cpm 240 --evidence "短"', tmp_path)
    assert v.action == "reject" and "实录太短" in v.reason


# ---------- D110：实录如实写来历 ----------


def test_经卡执行写人审卡(cfg: Path, monkeypatch: pytest.MonkeyPatch):
    from pipeline.jobs import HUMAN_CARD_ENV

    monkeypatch.setenv(HUMAN_CARD_ENV, "1")
    assert C.main(["set", "visual.scene_threshold.新番", "9", "--evidence", EVID]) == 0
    note = _load(cfg, "project.json")["visual"]["_scene_threshold_note"]
    assert "经 AVA `calibration set` 人审卡写入" in note.split("**新番 = 9**")[1]


def test_命令行直调不许冒用人审卡(cfg: Path, monkeypatch: pytest.MonkeyPatch):
    from pipeline.jobs import HUMAN_CARD_ENV

    monkeypatch.delenv(HUMAN_CARD_ENV, raising=False)
    before = (cfg / "project.json").read_bytes()
    with pytest.raises(SystemExit, match="--approved-by"):
        C.main(["set", "visual.scene_threshold.新番", "9", "--evidence", EVID])
    assert (cfg / "project.json").read_bytes() == before

    assert C.main(["set", "visual.scene_threshold.新番", "9", "--evidence", EVID,
                   "--approved-by", "人 2026-10-17 对话中口头授权"]) == 0
    tail = _load(cfg, "project.json")["visual"]["_scene_threshold_note"].split("**新番 = 9**")[1]
    assert "命令行直调 `calibration set` 写入，批准：人 2026-10-17 对话中口头授权" in tail
    assert "人审卡" not in tail


def test_人审卡批准的作业环境带标记(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """run_pipeline(human_card=True) 才注入 HUMAN_CARD_ENV；免卡执行不带。"""
    from pipeline.agent import tools
    from pipeline.jobs import HUMAN_CARD_ENV

    seen: list = []
    monkeypatch.setattr(tools, "pipeline_job_env_drop", lambda argv: ())
    import pipeline.jobs as J

    def fake_execute(job):
        seen.append(dict(job.env_extra))
        job.status = J.JobStatus.SUCCEEDED
        return job

    monkeypatch.setattr(J, "execute_job", fake_execute)
    ep = tmp_path / "data" / "episodes" / "01"
    ep.mkdir(parents=True)
    for card in (True, False):
        tools.run_pipeline("calibration show script.cpm", episode_dir=ep, scope="asset",
                           confirmed=True, human_card=card)
    assert seen == [{HUMAN_CARD_ENV: "1"}, {}]


@pytest.mark.parametrize("name", ["project.example.json", "scenes.example.json", "voice.example.json"])
def test_example模板排版符合calibration标准(name: str):
    cfg_data, raw = C._load(REPO_CONFIG / name)
    assert isinstance(cfg_data, dict) and raw.endswith(b"\n")


def test_P2_4_turn_gap与命名音色cpm标定写入与边界拦截(cfg: Path):
    # 1. script.turn_gap 正常写入 project.json 并追加 _turn_gap_note
    before_proj = _load(cfg, "project.json")
    C.write("script.turn_gap", "1.15", EVID, via_card=True)
    after_proj = _load(cfg, "project.json")
    assert after_proj["script"]["turn_gap"] == 1.15
    assert "**script.turn_gap = 1.15**" in after_proj["script"]["_turn_gap_note"]
    assert EVID in after_proj["script"]["_turn_gap_note"]
    after_proj["script"]["turn_gap"] = before_proj["script"]["turn_gap"]
    after_proj["script"].pop("_turn_gap_note")
    assert after_proj == before_proj

    for bad_gap in ("-0.1", "3.5", "nan"):
        with pytest.raises(C.CalibrationError):
            C.plan("script.turn_gap", bad_gap, EVID, via_card=True)

    # 2. voices.<名>.cpm 要求音色已在 voices 登记且拒绝保留字 default 与越界/非整数
    vdata = _load(cfg, "voice.json")
    vdata["voices"]["caocao"] = {"ref_audio": "data/voice/reference/caocao.wav"}
    (cfg / "voice.json").write_text(json.dumps(vdata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    C.write("voices.caocao.cpm", "165", EVID, via_card=True)
    after_v = _load(cfg, "voice.json")
    assert after_v["voices"]["caocao"]["cpm"] == 165
    assert "**caocao = 165**" in after_v["voices"]["_note"] and EVID in after_v["voices"]["_note"]

    with pytest.raises(C.CalibrationError, match="保留字"):
        C.plan("voices.default.cpm", "165", EVID, via_card=True)
    with pytest.raises(C.CalibrationError, match="还没有音色"):
        C.plan("voices.ghost.cpm", "165", EVID, via_card=True)
    for bad_cpm in ("50", "500", "165.5"):
        with pytest.raises(C.CalibrationError):
            C.plan("voices.caocao.cpm", bad_cpm, EVID, via_card=True)


def test_M3新增标定键白名单_枚举校验_transnetv2概率阈值与preview格式化(cfg: Path, tmp_path: Path):
    # 1. arcface_same / arcface_margin 写入 project.json 并追加 _arcface_note
    C.write("visual.arcface_same.奥本海默", "0.48", EVID, via_card=True)
    C.write("visual.arcface_margin.奥本海默", "0.12", EVID, via_card=True)
    d = _load(cfg, "project.json")
    assert d["visual"]["arcface_same"]["奥本海默"] == 0.48
    assert d["visual"]["arcface_margin"]["奥本海默"] == 0.12
    assert "**奥本海默 = 0.48**" in d["visual"]["_arcface_note"]
    assert "**奥本海默 = 0.12**" in d["visual"]["_arcface_note"]

    for bad_key, bad_val in (
        ("visual.arcface_same.奥本海默", "0"),
        ("visual.arcface_same.奥本海默", "1.5"),
        ("visual.arcface_same.奥本海默", "-0.1"),
        ("visual.ccip_same.春物", "0"),
        ("visual.arcface_margin.奥本海默", "1.2"),
    ):
        with pytest.raises(C.CalibrationError):
            C.plan(bad_key, bad_val, EVID, via_card=True)

    # 2. visual.shot_detector.<池> 与 /SPxx 仅放行 scdet / transnetv2，且 preview 不因字符串值炸 :g 格式化
    ok, lines = C.preview(["set", "visual.shot_detector.奥本海默", "transnetv2", "--evidence", EVID])
    assert ok, lines
    assert any("transnetv2" in ln for ln in lines)

    C.write("visual.shot_detector.奥本海默", "transnetv2", EVID, via_card=True)
    C.write("visual.shot_detector.奥本海默/SP01", "scdet", EVID, via_card=True)
    d = _load(cfg, "project.json")
    assert d["visual"]["shot_detector"]["奥本海默"] == "transnetv2"
    assert d["visual"]["shot_detector"]["奥本海默/SP01"] == "scdet"
    assert "**奥本海默 = transnetv2**" in d["visual"]["_shot_detector_note"]

    with pytest.raises(C.CalibrationError, match="不合法"):
        C.plan("visual.shot_detector.奥本海默", "pyscenedetect", EVID, via_card=True)

    # 3. 设为 transnetv2 后，该池的 scene_threshold 下界对齐 TRANSNET_SCAN_THRESHOLD（0.1），拒绝 0.05 与 scdet 10.0
    C.write("visual.scene_threshold.奥本海默", "0.5", EVID, via_card=True)
    assert _load(cfg, "project.json")["visual"]["scene_threshold"]["奥本海默"] == 0.5
    C.write("visual.scene_threshold.奥本海默", "0.1", EVID, via_card=True)
    assert _load(cfg, "project.json")["visual"]["scene_threshold"]["奥本海默"] == 0.1
    for bad_t in ("0.05", "0.099", "10"):
        with pytest.raises(C.CalibrationError, match="超出取值域"):
            C.plan("visual.scene_threshold.奥本海默", bad_t, EVID, via_card=True)

    # 4. visual.presence_producer_by_pool.<池> 放行 ccip/arcface/tagger/none 并拒非法值
    for val in ("arcface", "none", "ccip", "tagger"):
        C.write("visual.presence_producer_by_pool.纪录片", val, EVID, via_card=True)
        assert _load(cfg, "project.json")["visual"]["presence_producer_by_pool"]["纪录片"] == val
    with pytest.raises(C.CalibrationError, match="不合法"):
        C.plan("visual.presence_producer_by_pool.纪录片", "yolo", EVID, via_card=True)

    # 5. visual.caption_prompt_version.<池> 与 visual.caption_prompt_profile.<池> 放行且拦截 v1+live_action 冲突
    C.write("visual.caption_prompt_profile.奥本海默", "live_action", EVID, via_card=True)
    assert _load(cfg, "project.json")["visual"]["caption_prompt_profile"]["奥本海默"] == "live_action"
    with pytest.raises(C.CalibrationError, match="live_action"):
        C.plan("visual.caption_prompt_version.奥本海默", "v1", EVID, via_card=True)

    C.write("visual.caption_prompt_version.EGOIST", "v1", EVID, via_card=True)
    assert _load(cfg, "project.json")["visual"]["caption_prompt_version"]["EGOIST"] == "v1"
    with pytest.raises(C.CalibrationError, match="prompt_version=v1"):
        C.plan("visual.caption_prompt_profile.EGOIST", "live_action", EVID, via_card=True)

    # 6. AVA 白名单放行 vprobe arcface，且弹卡预检在字符串值上正常产出人审卡
    assert validate_pipeline_command("vprobe arcface 奥本海默")[0]
    v = _review(f'calibration set visual.presence_producer_by_pool.纪录片 none --evidence "{EVID}"', tmp_path)
    assert v.action == "ask"
    assert "新值 none" in v.request.card_text
