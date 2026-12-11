"""纯函数测试：上下文装配器与路由引擎（Spec 1 PR1）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from pipeline.agent.assembly import (
    AssembledResident,
    InjectedDoc,
    SessionContextTracker,
    assemble_resident_prompt,
    load_injected_doc,
    render_step_injection,
    resident_token_budget,
    resolve_step_docs,
    step_key_of,
)


def test_assembly_zero_heavy_deps():
    """装配器热路径严禁拖入重依赖（独立子进程探针，Spec 1 §6.1）。"""
    probe_code = (
        "import pipeline.agent.assembly, sys; "
        "forbidden = ('numpy', 'torch', 'mlx_whisper', 'moviepy', 'transformers'); "
        "leaked = [m for m in forbidden if m in sys.modules]; "
        "assert not leaked, f'装配器顶层违规引入重量级包: {leaked}'"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe_code],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"依赖纯洁性检验失败:\n{res.stderr}"


@pytest.mark.parametrize("current_step,expected", [
    ("01 选题", "01"),
    ("02 脚本写作", "02"),
    ("02 脚本写作（草稿待定稿）", "02"),
    ("02.5 人审改稿", "02.5"),
    ("03 语音合成", "03"),
    ("03.5 配音顺听 / 04 排片", "03.5"),
    ("05 审时间码", "05"),
    ("06 本地渲染", "06"),
    ("07 自动质检", "07"),
    ("07 自动质检（未通过）", "07"),
    ("08 封面与标题候选", "08"),
    ("09 人工发布", "09"),
    (None, "default"),
    ("未知状态", "default"),
])
def test_step_key_of_full_coverage(current_step, expected):
    """工序键映射全覆盖（Spec 1 §6.2）。"""
    assert step_key_of(current_step) == expected


def test_load_injected_doc_symlink_loop(tmp_path):
    """循环软链安全返回 None，不崩溃（Spec 1 §6.3）。"""
    doc = tmp_path / "doc.md"
    doc.symlink_to(doc)  # 自指循环
    result = load_injected_doc(str(doc.relative_to(tmp_path)), root=tmp_path)
    assert result is None


def test_load_injected_doc_encoding_fallback(tmp_path):
    """非 UTF-8 字符降级替换，不抛出 UnicodeDecodeError（Spec 1 §6.3）。"""
    (tmp_path / "docs").mkdir()
    doc = tmp_path / "docs" / "doc.md"  # 读域内（N55）
    doc.write_bytes(b"\xff\xfe\x00\x01")  # 非法 UTF-8
    result = load_injected_doc(str(doc.relative_to(tmp_path)), root=tmp_path)
    assert result is not None
    assert result.content  # 已替换为可显示字符


def test_resolve_step_docs_corrupted_config(tmp_path):
    """配置 JSON 损坏时回退空清单，不抛出 KeyError（Spec 1 §6.3）。"""
    config = tmp_path / "assembly.json"
    config.write_text("{invalid json", encoding="utf-8")
    result = resolve_step_docs("creative", "02", config_path=config, root=tmp_path)
    assert result == []


def test_resolve_step_docs_routes():
    """解析真实 assembly.json 路由表与继承机制。"""
    # 1. creative 继承 _base 并覆盖 02
    creative_02 = resolve_step_docs("creative", "02")
    assert len(creative_02) == 2
    assert Path("docs/runbook/02-script.md") in creative_02
    assert Path("skills/write-script/SKILL.md") in creative_02

    # 2. pipeline 纯继承 _base，02 只有 1 个文档
    pipeline_02 = resolve_step_docs("pipeline", "02")
    assert len(pipeline_02) == 1
    assert pipeline_02[0] == Path("docs/runbook/02-script.md")

    # 3. 03.5 默认只注顺听规程，批准 03.5 后再条件注入 04-clips.md
    pipeline_035 = resolve_step_docs("pipeline", "03.5")
    assert pipeline_035 == [Path("docs/runbook/03.5-voice-check.md")]

    # 4. idea scope 回退为空清单
    idea_01 = resolve_step_docs("idea", "01")
    assert idea_01 == []
    idea_default = resolve_step_docs("idea", "default")
    assert idea_default == []

    # 5. asset 显式 _extends _base，工序 runbook 非空
    asset_03 = resolve_step_docs("asset", "03")
    assert asset_03
    assert Path("docs/runbook/03-tts.md") in asset_03


def test_assemble_resident_prompt_structure():
    """常驻层组装三源内容且字节级稳定。"""
    resident = assemble_resident_prompt("creative")
    assert isinstance(resident, AssembledResident)
    assert resident.scope == "creative"
    assert resident.token_estimate > 0
    # 必须包含 director 人格、scope 边界与做片常驻规则（D92 起第三份是 production.md，不再是仓库 AGENTS.md）
    assert "总监" in resident.content or "Director" in resident.content
    assert "Creative Scope" in resident.content or "创意" in resident.content
    assert "# 做片常驻规则" in resident.content

    # 再次组装内容完全一致（字节级恒定）
    resident_2 = assemble_resident_prompt("creative")
    assert resident.content == resident_2.content


def test_session_context_tracker():
    """SessionContextTracker 首轮与警告去重行为。"""
    tracker = SessionContextTracker(resident_prompt="RESIDENT_PROMPT", active_scope="creative")
    init_prompt = tracker.get_initial_system_prompt()
    assert init_prompt == "RESIDENT_PROMPT"
    assert tracker.active_scope == "creative"

    # 警告去重测试
    tracker.warn_once("foo/bar.md", "缺失文件 1")
    assert "foo/bar.md" in tracker._warned_paths
    tracker.warn_once("foo/bar.md", "缺失文件 1（重复）")
    assert len(tracker._warned_paths) == 1


def test_render_step_injection():
    """测试工序层注入文本渲染。"""
    doc1 = InjectedDoc(
        rel_path="docs/runbook/01.md",
        abs_path=Path("/tmp/01.md"),
        content="# Runbook 01\n内容 1",
        token_estimate=10,
    )
    doc2 = InjectedDoc(
        rel_path="docs/runbook/02.md",
        abs_path=Path("/tmp/02.md"),
        content="# Runbook 02\n内容 2",
        token_estimate=10,
    )

    rendered = render_step_injection([doc1, doc2], step_name="01 选题")
    assert "[系统提示更新] 当前工序已进入 01 选题。" in rendered
    assert "# Runbook 01\n内容 1" in rendered
    assert "# Runbook 02\n内容 2" in rendered
    assert "**注意**：以上规程仅适用于当前工序" in rendered

    # 空列表返回空字符串
    assert render_step_injection([]) == ""


def _n55_repo(tmp_path):
    """读域夹具：读域内一份正常规程 + 四种读域外的文件，正文都带可辨认的暗号。"""
    (tmp_path / "docs").mkdir()
    (tmp_path / "config" / "agent" / "scopes").mkdir(parents=True)
    (tmp_path / "notes").mkdir()
    (tmp_path / "docs" / "ok.md").write_text("OK-DOC", encoding="utf-8")
    (tmp_path / "config" / "cloud.local.json").write_text('{"key": "SECRET-CLOUD"}', encoding="utf-8")
    (tmp_path / "notes" / "private.md").write_text("SECRET-NOTES", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.md"
    outside.write_text("SECRET-OUTSIDE", encoding="utf-8")
    (tmp_path / "docs" / "link.md").symlink_to(outside)
    return outside


def test_n55_load_injected_doc_refuses_outside_read_domain(tmp_path, capsys):
    """N55：路由误配到凭据、读域外文件、软链出根、仓库外绝对路径 → 拒载并告警；读域内照常。"""
    outside = _n55_repo(tmp_path)
    assert load_injected_doc("docs/ok.md", root=tmp_path).content == "OK-DOC"
    for rel in ("config/cloud.local.json", "notes/private.md", "docs/link.md", str(outside)):
        assert load_injected_doc(rel, root=tmp_path) is None, rel
    err = capsys.readouterr().err
    assert err.count("不在读域内") == 4
    assert load_injected_doc("docs/missing.md", root=tmp_path) is None
    assert "不在读域内" not in capsys.readouterr().err  # 缺文件照旧静默


def test_n55_resident_refuses_outside_read_domain(tmp_path, capsys):
    """N55：assembly.json 的 resident 误配到凭据与软链出根 → 常驻层不读入其正文。"""
    _n55_repo(tmp_path)
    cfg = tmp_path / "config" / "agent" / "assembly.json"
    cfg.write_text(
        json.dumps({"resident": {"director": "config/cloud.local.json", "scope": "docs/link.md", "agents": "docs/ok.md"}}),
        encoding="utf-8",
    )
    resident = assemble_resident_prompt("creative", root=tmp_path)
    assert "SECRET" not in resident.content
    assert "OK-DOC" in resident.content
    assert [rel for rel, _ in resident.doc_texts] == ["docs/ok.md"]
    assert capsys.readouterr().err.count("不在读域内") == 2


@pytest.mark.parametrize("scope", ["creative", "pipeline", "idea", "asset", "project"])
def test_resident_token_budget(scope: str):
    """常驻层 token_estimate 不超过 assembly.json resident_budget；表必须存在。"""
    cfg = json.loads((Path(__file__).resolve().parents[1] / "config" / "agent" / "assembly.json").read_text(encoding="utf-8"))
    assert isinstance(cfg.get("resident_budget"), dict)
    assert scope in cfg["resident_budget"]
    resident = assemble_resident_prompt(scope)
    budget = resident_token_budget(scope)
    assert resident.token_estimate <= budget
    # 预算贴着现状：施工前 creative ~2675 tok 的体积必须红
    assert budget <= resident.token_estimate + 400


@pytest.mark.parametrize("scope", ["creative", "pipeline", "idea", "asset", "project"])
def test_resident_scope_size_caps(scope: str):
    """每份 scope.md ≤ 2000 字且非空；asset/idea 常驻 ≤ 5000 字。不做 40% 灌字。"""
    resident = assemble_resident_prompt(scope)
    scope_text = next(text for rel, text in resident.doc_texts if rel.endswith(f"/{scope}.md"))
    assert 400 <= len(scope_text) <= 2000
    if scope in ("asset", "idea"):
        assert len(resident.content) <= 5000


def test_resident_contains_egress_boundary():
    text = assemble_resident_prompt("idea").content
    assert "唯一出网的是 LLM 请求文本" in text
    assert "pipeline/" in text


def test_resident_token_budget_missing_key_fails(tmp_path):
    cfg = tmp_path / "assembly.json"
    cfg.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="resident_budget"):
        resident_token_budget("creative", config_path=cfg, root=tmp_path)


def test_topic_genre_lapian_routes_and_matches_check_script_genres(tmp_path: Path):
    """M4：新增「拉片视听」题材在 assembly.json / assembly.py / check_script.py 三处口径对齐且路由生效。"""
    from pipeline import check_script
    from pipeline.agent import assembly as asm_mod

    ep = tmp_path / "ep-lapian"
    ep.mkdir()
    (ep / "01-topic.md").write_text("番: 奥本海默\n类型: 拉片视听（诺兰剪辑节奏）\n", encoding="utf-8")
    docs = resolve_step_docs("creative", "02", ep_dir=ep)
    assert Path("skills/write-script/genres/拉片视听.md") in docs
    assert Path("skills/write-script/genres/纪录片.md") not in docs

    # 全部已注册题材在三处保持一致（check_script.GENRES ↔ assembly._TOPIC_GENRES ↔ assembly.json conditional_routes）
    repo = Path(__file__).resolve().parents[1]
    cfg = json.loads((repo / "config" / "agent" / "assembly.json").read_text(encoding="utf-8"))
    routed_genres = {
        rule["when"]["topic_genre"]: rule["docs"]
        for rule in cfg.get("conditional_routes", [])
        if isinstance(rule, dict) and isinstance(rule.get("when"), dict) and "topic_genre" in rule["when"]
    }
    assert set(check_script.GENRES) == set(asm_mod._TOPIC_GENRES)
    for g in check_script.GENRES:
        assert g in routed_genres, f"assembly.json 缺少题材路由：{g}"
        for rel in routed_genres[g]:
            assert (repo / rel).is_file(), f"题材路由文档不存在：{rel}"
