"""文档不变量测试（PR0 固化，进总闸）

验证：
1. AGENTS.md 是唯一常驻规则真源，CLAUDE.md 已废除（由 Claude Code 2.1.277+ 原生支持）；
2. 操作类文档白名单内文件存在、超 N 字、且受 git 追踪；
3. 操作类文档绝不含旧手册变体串（rm seg, 删除.*seg, ava-cloud）；
4. 配音操作与导航文档具备正向新路锚点（--apply-patch 或 corrections.json）；
5. ADR-0018 / ADR-0019 具备推翻条件小节。
"""

from pathlib import Path
import re
import subprocess
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# 操作类规程文档白名单（记录类天然豁免，见 spec §5 PR0）
OPERATIONAL_DOCS = [
    "AGENTS.md",
    "README.md",
    "docs/INDEX.md",
    "docs/WORKFLOW.md",
    "docs/dev/STANDARD.md",
    "docs/dev/DEPENDENCY-SOP.md",
    "docs/dev/STITCH-CONTEXT.md",
    "docs/runbook/01-topic.md",
    "docs/runbook/02-script.md",
    "docs/runbook/02.5-human-review.md",
    "docs/runbook/03-tts.md",
    "docs/runbook/03.5-voice-check.md",
    "docs/runbook/04-clips.md",
    "docs/runbook/05-timecode.md",
    "docs/runbook/06-render.md",
    "docs/runbook/07-qc.md",
    "docs/runbook/08-cover-title.md",
    "docs/runbook/09-publish.md",
]

# 涉及配音规程与工序导航的核心操作文档（必须包含新路锚点）
# README.md 不在列：2026-10-12 人重写 README（403f66f）为面向新读者的介绍，有意不再承载操作锚点
# AGENTS.md 不在列：2026-12-06 精简为 coding agent 专用（做片常驻规则在 config/agent/scopes/production.md）
VOICE_DOCS = [
    "docs/INDEX.md",
    "docs/WORKFLOW.md",
    "docs/dev/STANDARD.md",
    "docs/runbook/03-tts.md",
    "docs/runbook/03.5-voice-check.md",
    "docs/runbook/04-clips.md",
]

FORBIDDEN_VARIANTS = [
    (re.compile(r"rm\s+seg", re.IGNORECASE), "rm seg"),
    (re.compile(r"删除.*seg", re.IGNORECASE), "删除.*seg"),
    (re.compile(r"ava-cloud", re.IGNORECASE), "ava-cloud"),
]


def test_agents_md_is_unified_ssot_and_no_claude_md():
    """AGENTS.md 是唯一常驻规则真源，CLAUDE.md 已废除（由 Claude Code 2.1.277+ 原生支持）"""
    claude_path = REPO_ROOT / "CLAUDE.md"
    agents_path = REPO_ROOT / "AGENTS.md"

    assert not claude_path.exists(), (
        "CLAUDE.md 已于 2026-09-19 正式废除（Claude Code ≥2.1.277 已原生支持 AGENTS.md），"
        "严禁重新引入双写维护！"
    )
    assert agents_path.exists(), "AGENTS.md 必须存在且作为唯一真源"

    agents_lines = agents_path.read_text(encoding="utf-8").splitlines()
    assert len(agents_lines) >= 20, "AGENTS.md 正文过短"


def test_operational_docs_exist_and_tracked_in_git():
    """操作类文档必须存在、正文非空、且被 git 追踪"""
    git_files = set(
        subprocess.check_output(
            ["git", "ls-files"], cwd=REPO_ROOT, text=True
        ).splitlines()
    )

    for rel_path in OPERATIONAL_DOCS:
        doc_path = REPO_ROOT / rel_path
        assert doc_path.exists(), f"操作文档缺失: {rel_path}"
        content = doc_path.read_text(encoding="utf-8")
        assert len(content.strip()) > 100, f"操作文档正文过短（疑似空壳）: {rel_path}"
        assert rel_path in git_files, f"操作文档未被 git 追踪: {rel_path}"


def test_operational_docs_no_forbidden_variants():
    """操作类文档绝不含已废除旧手册变体串（打印命中清单）"""
    violations = []

    for rel_path in OPERATIONAL_DOCS:
        doc_path = REPO_ROOT / rel_path
        if not doc_path.exists():
            continue
        lines = doc_path.read_text(encoding="utf-8").splitlines()
        for line_no, line in enumerate(lines, 1):
            for pattern, name in FORBIDDEN_VARIANTS:
                if pattern.search(line):
                    violations.append(
                        f"{rel_path}:{line_no}: 命中废弃串 '{name}' -> {line.strip()}"
                    )

    if violations:
        msg = "发现操作文档包含废弃变体串：\n" + "\n".join(violations)
        pytest.fail(msg)


def test_voice_docs_contain_positive_anchors():
    """核心配音与导航操作类文档必须出现新路锚点（--apply-patch 或 corrections.json）"""
    anchor_pattern = re.compile(r"(--apply-patch|corrections\.json)")

    for rel_path in VOICE_DOCS:
        doc_path = REPO_ROOT / rel_path
        assert doc_path.exists(), f"文档缺失: {rel_path}"
        content = doc_path.read_text(encoding="utf-8")
        assert anchor_pattern.search(content), (
            f"{rel_path} 缺少新路锚点（--apply-patch 或 corrections.json）"
        )


def test_adrs_0018_0019_exist_with_reversal_conditions():
    """ADR-0018 与 ADR-0019 必须存在且包含推翻条件"""
    adr_dir = REPO_ROOT / "docs/dev/adr"
    adr18 = list(adr_dir.glob("0018-*.md"))
    adr19 = list(adr_dir.glob("0019-*.md"))

    assert len(adr18) == 1, "缺少 ADR-0018"
    assert len(adr19) == 1, "缺少 ADR-0019"

    for adr_path in [adr18[0], adr19[0]]:
        content = adr_path.read_text(encoding="utf-8")
        assert "推翻" in content, f"{adr_path.name} 缺少推翻条件小节"
    # README 的 ADR 引用要求已撤（2026-10-12 人重写 README，403f66f）：ADR 由 docs/INDEX.md 导航


def test_discredited_budget_not_active_rule():
    """「每期人类投入 ≤ 10 分钟」不得当活规则；现行口径是观测量、不设硬预算。

    「k × 片长」也已废除，STANDARD / AGENTS 只当沿革保留；README 写现行口径即可。
    """
    pattern = re.compile(r"每期人类投入\s*≤\s*10\s*分钟")
    live = {
        "README.md": "不设上限",
        "docs/dev/STANDARD.md": "不设硬预算",
        "AGENTS.md": "不设硬预算",
    }
    for rel_path, marker in live.items():
        content = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert not pattern.search(content), (
            f"{rel_path} 仍包含已被实践否证的活规则「每期人类投入 ≤ 10 分钟」"
        )
        assert marker in content, f"{rel_path} 缺少现行口径「{marker}」"


# 02.5 人审要点六条的**关键串**（Spec 11 §2.6 冻结，2026-11-17 补第 6 条）。真源是 runbook，桌面端
# ScriptEditor.tsx 侧栏硬编码镜像；PR3 的桌面等价断言复用本常量（两处六条同时齐）。
REVIEW_POINT_KEYWORDS = (
    "编辑判断立不立得住",   # 1
    "事实核验",             # 2
    "去模型味",             # 3
    "`人物:` 该写没写",     # 4（Spec 11 新增，D18）
    "抽帧",                 # 5（Spec 11 新增，D19）
    "访谈原话出处顺口带出", # 6（2026-11-17 增）
)


def test_runbook_02_5_review_points_six_items():
    """TC-13（core 半）：runbook 02.5 的审查重点必须六条齐全（Spec 11 §2.6，D18/D19 + 访谈出处）。

    打勾式确认是把形式当实质，与「不立判据」的拍板同源，所以只断言文案在，
    不要求 UI/文档做强制确认。
    """
    runbook = (REPO_ROOT / "docs/runbook/02.5-human-review.md").read_text(encoding="utf-8")
    for kw in REVIEW_POINT_KEYWORDS:
        assert kw in runbook, f"runbook 02.5 缺第 {REVIEW_POINT_KEYWORDS.index(kw) + 1} 条要点关键串：{kw}"


def test_runbook_04_patch_anchor_syntax():
    """runbook 04 的补丁锚点示例必须无方括号（避免 _parse_anchor literal 匹配失败）"""
    clips_doc = (REPO_ROOT / "docs/runbook/04-clips.md").read_text(encoding="utf-8")
    assert "锚点: EGOIST--patch SP03 1:20" in clips_doc, (
        "docs/runbook/04-clips.md 缺少对齐 spec 的无括号锚点示例"
    )
    assert "[-patch]" not in clips_doc and "[EGOIST-ep3-patch]" not in clips_doc, (
        "docs/runbook/04-clips.md 的补丁锚点不得带方括号（会被 clips._parse_anchor 当字面量比对失败）"
    )


def test_agents_md_line_budget():
    """AGENTS.md 瘦身后必须 ≤60 行（防再次膨胀；完整编号标准在 docs/dev/STANDARD.md）。"""
    agents_path = REPO_ROOT / "AGENTS.md"
    lines = agents_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 60, f"AGENTS.md 当前 {len(lines)} 行，超出 60 行精简预算"


def test_runbook_04_clips_line_budget():
    """04-clips.md 硬门禁 ≤80 行（Spec v0.4 §4.4，永久门禁非临时放宽）。超限时必须拆分或回退。"""
    clips_path = REPO_ROOT / "docs/runbook/04-clips.md"
    lines = clips_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 80, (
        f"04-clips.md 当前 {len(lines)} 行，超出 80 行硬门禁。"
        "请评估是否将 SP 素材规则拆分为独立 runbook。"
    )


def test_issues_md_parser_self_test():
    """公开 issues 总表结构校验器正反例自测（防假绿）。"""
    from pipeline.tickets import ISSUE_ROW_MAX_CHARS, ISSUE_STATUS_MAX_CHARS, parse_issues_md

    good = (
        "# Issues\n\n"
        "## 一、待处理 / 复现中\n\n"
        "| 编号 | 状态 | 一句话 | 位置 | 关联 | 现状 / 下一步 |\n"
        "|---|---|---|---|---|---|\n"
        "| D92 | 复现中（2026-10-17） | 示例问题 | `pipeline/a.py` | — | 待收紧 |\n\n"
        "## 二、已施工·待人验收\n\n"
        "| 编号 | 状态 | 一句话 | 位置 | 关联 | 现状 / 下一步 |\n"
        "|---|---|---|---|---|---|\n"
        "| D176 | 待人验收（2026-12-08，`da2c94d`） | 示例验收 | `desktop/a.ts` | D92 | 待打包验收 |\n\n"
        "## 三、暂缓与长期备忘\n\n"
        "| 编号 | 状态 | 一句话 | 位置 | 关联 | 现状 / 下一步 |\n"
        "|---|---|---|---|---|---|\n"
        "| N1 | 备忘 | 占位 | `pipeline/b.py` | — | 保留 |\n\n"
        "## 维护规则\n\n"
        "1. 禁写本机路径（`/Users/`）。\n"
    )
    ok_rep = parse_issues_md(good)
    assert ok_rep.errors == () and len(ok_rep.rows) == 3

    # 1) 缺节 & 未注册节
    missing_sec = good.replace("## 三、暂缓与长期备忘", "## 三、随便起的名")
    errs = parse_issues_md(missing_sec).errors
    assert any("未注册的二级标题" in e for e in errs) and any("缺少必需二级标题" in e for e in errs)

    # 2) 跨节重号
    dup_id = good.replace("| N1 |", "| D92 |")
    assert any("重复" in e for e in parse_issues_md(dup_id).errors)

    # 3) 错误节受控状态前缀（把「已修」塞进待处理区）
    bad_status = good.replace("复现中（2026-10-17）", "已修（2026-10-17）")
    assert any("不符合「一、待处理 / 复现中」允许前缀" in e for e in parse_issues_md(bad_status).errors)

    # 4) 状态列超长 & 单行超长
    long_status = good.replace("复现中（2026-10-17）", "复现中（" + "x" * (ISSUE_STATUS_MAX_CHARS + 5) + "）")
    assert any("状态列" in e and "上限" in e for e in parse_issues_md(long_status).errors)
    long_row = good.replace("待收紧", "长" * (ISSUE_ROW_MAX_CHARS + 5))
    assert any("单行" in e and "上限" in e for e in parse_issues_md(long_row).errors)

    # 5) 数据节泄漏本机绝对路径（即使在反引号里也拦）
    priv_path = good.replace("`pipeline/a.py`", "`/Users/alice/repo/a.py`")
    assert any("本机绝对路径" in e for e in parse_issues_md(priv_path).errors)


def test_issues_readme_invariants():
    """docs/dev/issues/README.md 必须满足三节固定结构、编号唯一、受控状态、行宽上限与无本机路径。"""
    from pipeline.tickets import ISSUES_DOC_REL, parse_issues_md

    doc = REPO_ROOT / ISSUES_DOC_REL
    assert doc.is_file(), f"缺少公开缺陷总表: {ISSUES_DOC_REL}"
    rep = parse_issues_md(doc.read_text(encoding="utf-8"))
    assert rep.errors == (), "docs/dev/issues/README.md 违反结构/瘦身/隐私守卫：\n" + "\n".join(rep.errors)


def test_m4_phase0_and_write_script_live_action_invariants():
    """M4 守卫：Phase 0 手册含实拍 6 桶与实拍标定量；write-script SKILL 索引涵盖拉片视听与多语种上屏约定。"""
    p0 = (REPO_ROOT / "docs/runbook/00-phase0-calibration.md").read_text(encoding="utf-8")
    for bucket in (
        "正片-Film/",
        "访谈-Interview/",
        "档案-Archive/",
        "空镜-BRoll/",
        "剧照海报-Stills/",
        "文献截图-Docs/",
    ):
        assert bucket in p0, f"00-phase0-calibration.md 缺少实拍分桶：{bucket}"
    for key in ("arcface_same", "shot_detector", "vt_quality_by_pool", "bge-m3", "NO_MATCH"):
        assert key in p0, f"00-phase0-calibration.md 换条件重测清单缺少：{key}"

    skill = (REPO_ROOT / "skills/write-script/SKILL.md").read_text(encoding="utf-8")
    assert "[拉片视听](genres/拉片视听.md)" in skill
    assert "02-subtitles.json" in skill and "pipeline.render` 硬拦截" in skill
    assert "## 原声段" in skill
    assert (REPO_ROOT / "skills/write-script/genres/拉片视听.md").is_file()

    # 上游 01 选题模板、STANDARD N2 与 02 写稿手册同步覆盖新题材与事实库查证链路
    topic_rb = (REPO_ROOT / "docs/runbook/01-topic.md").read_text(encoding="utf-8")
    script_rb = (REPO_ROOT / "docs/runbook/02-script.md").read_text(encoding="utf-8")
    std_doc = (REPO_ROOT / "docs/dev/STANDARD.md").read_text(encoding="utf-8")
    assert "拉片视听" in topic_rb
    assert "拉片视听" in std_doc
    assert "事实库" in script_rb


def test_motion_candidate_docs_bound_to_review_output():
    """动效候选口径守卫：05 移交规程与 pipeline scope 必须绑定 review 输出的「动效候选」清单，
    不得退化回仅按 `-still.mp4` 文件名核查（企划池入库剥除该后缀，只写 still: true）。"""
    for rel in ("config/agent/scopes/pipeline.md", "docs/runbook/05-timecode.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "动效候选" in text, f"{rel} 缺少对 review「动效候选」机器清单的引用"
        assert "-still.mp4" not in text, f"{rel} 不得按 -still.mp4 文件名核查静图（企划池不带该后缀）"




