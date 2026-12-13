"""纯函数与集成测试：AVA Context Harness 代码下沉护栏与条件路由引擎。"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from unittest.mock import patch

import pytest

from pipeline import paths
from pipeline.agent import assembly, cli, memory
from pipeline.agent.assembly import (
    SessionContextTracker,
    assemble_resident_prompt,
    resolve_step_docs,
    route_trusted_texts,
)
from pipeline.agent.llm import LLMConfig
from pipeline.agent.session import review_tool_call
from pipeline.agent.status_card import bash_danger_tags
from pipeline.agent.tools import (
    ToolContext,
    execute_tool,
    topic_bgm_write_refusal,
    write_episode_file,
)
from pipeline.status import inspect_episode
from tests.test_agent_tools import make_agent_root


# ---------------------------------------------------------------------------
# 1. bash 下沉护栏：yt-dlp / review --approve / pipeline --force
# ---------------------------------------------------------------------------


class TestBashSunkenGuards:
    @pytest.mark.parametrize(
        "cmd",
        [
            "yt-dlp https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "/opt/homebrew/bin/yt-dlp -f best https://example.com/v",
            "ls && youtube-dl https://example.com/v",
            "aria2c https://example.com/file.mp4",
            "gallery-dl https://example.com/album",
        ],
    )
    def test_downloaders_flagged_and_not_session_allowable(self, tmp_path: Path, cmd: str) -> None:
        tags = bash_danger_tags(cmd)
        assert "[网络外传/下载]" in tags
        root = make_agent_root(tmp_path / "repo", "http://127.0.0.1:9/v1")
        ep = root / "data" / "episodes" / "ep"
        ep.mkdir(parents=True)
        verdict = review_tool_call(
            "bash", {"command": cmd, "description": "dl"}, ep_dir=ep, scope="asset", root=root
        )
        assert verdict.action == "ask"
        assert verdict.allow_key is None

    @pytest.mark.parametrize("cmd", ['echo "yt-dlp"', 'git commit -m "avoid yt-dlp"'])
    def test_downloader_word_in_inert_args_not_flagged(self, cmd: str) -> None:
        assert "[网络外传/下载]" not in bash_danger_tags(cmd)

    @pytest.mark.parametrize(
        "cmd",
        [
            "python -m pipeline.review data/episodes/ep --approve",
            "python3 -m pipeline.review . --app",
            "uv run python pipeline/review.py ep --approve=1",
            "python -m pipeline.review ep --confirm-patch",
            "python -m pipeline.review ep --conf",
        ],
    )
    def test_bash_pipeline_review_approve_flagged_no_session_allow(self, tmp_path: Path, cmd: str) -> None:
        tags = bash_danger_tags(cmd)
        assert any(t.startswith("[停机点解封物]") for t in tags)
        root = make_agent_root(tmp_path / "repo", "http://127.0.0.1:9/v1")
        ep = root / "data" / "episodes" / "ep"
        ep.mkdir(parents=True)
        verdict = review_tool_call(
            "bash", {"command": cmd, "description": "approve"}, ep_dir=ep, scope="pipeline", root=root
        )
        assert verdict.action == "ask"
        assert verdict.allow_key is None

    def test_bash_pipeline_review_without_approve_not_unseal(self) -> None:
        assert not any(t.startswith("[停机点解封物]") for t in bash_danger_tags("python -m pipeline.review ."))

    @pytest.mark.parametrize(
        "cmd",
        [
            "python -m pipeline.tts data/episodes/ep --force",
            "python3 -m pipeline.tts . --force-all",
            "python -m pipeline.tts . --for",
            "python pipeline/cloud.py down --force",
        ],
    )
    def test_bash_pipeline_force_flagged_no_session_allow(self, tmp_path: Path, cmd: str) -> None:
        tags = bash_danger_tags(cmd)
        assert any(t.startswith("[禁用 --force]") for t in tags)
        root = make_agent_root(tmp_path / "repo", "http://127.0.0.1:9/v1")
        ep = root / "data" / "episodes" / "ep"
        ep.mkdir(parents=True)
        verdict = review_tool_call(
            "bash", {"command": cmd, "description": "force"}, ep_dir=ep, scope="pipeline", root=root
        )
        assert verdict.action == "ask"
        assert verdict.allow_key is None

    def test_bash_pipeline_tts_redo_not_flagged_as_force(self) -> None:
        assert not any(t.startswith("[禁用 --force]") for t in bash_danger_tags("python -m pipeline.tts . --redo 2,4"))


# ---------------------------------------------------------------------------
# 2. 普通期配音前 01-topic.md 禁填 BGM 护栏
# ---------------------------------------------------------------------------


class TestTopicBgmGuard:
    @pytest.mark.parametrize(
        "body",
        [
            "番: 春物\n类型: 杂谈\nBGM: 待补\n",
            "番: 春物\n类型: 杂谈\nBGM正文：某曲\n",
            "番: 春物\n类型: 杂谈\nBGM结尾: 某曲\n",
            "番: 春物\n类型: 杂谈\nBGM：\n",
            "# 01 选题配置\n- 番: 春物\n- BGM: （配音阶段前待定，暂不填写）\n",
            "- **BGM**：待补\n",
        ],
    )
    def test_ordinary_pre_audio_bgm_rejected_in_both_layers(self, tmp_path: Path, body: str) -> None:
        root = make_agent_root(tmp_path / "repo", "http://127.0.0.1:9/v1")
        ep = root / "data" / "episodes" / "2026-12-06-春物-测试"
        ep.mkdir(parents=True)

        assert topic_bgm_write_refusal(ep, "01-topic.md", body) is not None
        verdict = review_tool_call(
            "write_episode_file",
            {"filename": "01-topic.md", "content": body, "confirmed": True},
            ep_dir=ep,
            scope="creative",
            root=root,
        )
        assert verdict.action == "reject"
        assert "BGM" in verdict.reason

        with pytest.raises(ValueError, match="BGM"):
            write_episode_file(ep, "01-topic.md", body, confirmed=True, root=root)

    def test_ordinary_post_audio_bgm_allowed(self, tmp_path: Path) -> None:
        root = make_agent_root(tmp_path / "repo", "http://127.0.0.1:9/v1")
        ep = root / "data" / "episodes" / "2026-12-06-春物-测试"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "03-audio" / "manifest.json").write_text("{}", encoding="utf-8")

        body = "番: 春物\n类型: 杂谈\nBGM: 某曲\n"
        assert topic_bgm_write_refusal(ep, "01-topic.md", body) is None
        written = write_episode_file(ep, "01-topic.md", body, confirmed=True, root=root)
        assert written.exists()

    def test_project_volume_pre_audio_bgm_allowed(self, tmp_path: Path) -> None:
        root = make_agent_root(tmp_path / "repo", "http://127.0.0.1:9/v1")
        proj = root / "data" / "episodes" / "测试企划"
        vol = proj / "01-卷一"
        vol.mkdir(parents=True)
        (proj / "00-project.md").write_text("企划: 测试企划\n", encoding="utf-8")

        body = "番: 测试企划\n类型: 纪录片\nBGM: 某曲\n"
        assert topic_bgm_write_refusal(vol, "01-topic.md", body, session_kind="volume", project_dir=proj) is None
        assert topic_bgm_write_refusal(vol, "01-topic.md", body) is None  # 目录级兜底同样放行

    def test_ordinary_without_bgm_or_existing_bgm_allowed(self, tmp_path: Path) -> None:
        root = make_agent_root(tmp_path / "repo", "http://127.0.0.1:9/v1")
        ep = root / "data" / "episodes" / "2026-12-06-春物-测试"
        ep.mkdir(parents=True)

        clean = "番: 春物\n类型: 杂谈\n模式: 驳论\n张力: A vs B\n"
        assert topic_bgm_write_refusal(ep, "01-topic.md", clean) is None

        # 盘上已有 BGM 行时不阻断改其他字段
        (ep / "01-topic.md").write_text(clean + "BGM: 人手填的曲子\n", encoding="utf-8")
        assert topic_bgm_write_refusal(ep, "01-topic.md", clean + "张力: 新\nBGM: 人手填的曲子\n") is None


# ---------------------------------------------------------------------------
# 3. acquire_propose why 前置校验 / cover_edit 提示 / read_status 09 缺项
# ---------------------------------------------------------------------------


class TestToolContractEnhancements:
    def test_acquire_propose_rejects_empty_or_hedged_why(self, tmp_path: Path) -> None:
        root = make_agent_root(tmp_path / "repo", "http://127.0.0.1:9/v1")
        ep = root / "data" / "episodes" / "ep"
        ep.mkdir(parents=True)
        ctx = ToolContext(scope="asset", episode_dir=ep, root=root)

        for bad_why in ("", "   ", "可能有用，先备着"):
            res = execute_tool(
                "acquire_propose",
                {
                    "candidates": [
                        {
                            "title": "样本",
                            "url": "https://example.com/a.jpg",
                            "type": "scan",
                            "source": "wiki",
                            "why": bad_why,
                            "found_on": "https://example.com/page",
                        }
                    ]
                },
                ctx,
            )
            assert res["ok"] is False
            assert "why" in res["error"]

    def test_cover_edit_returns_view_image_next_reminder(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = make_agent_root(tmp_path / "repo", "http://127.0.0.1:9/v1")
        ep = root / "data" / "episodes" / "ep"
        ep.mkdir(parents=True)
        from pipeline import cover_edit

        monkeypatch.setattr(
            cover_edit,
            "render_cover",
            lambda ep_dir, params: {"path": "07-cover/edit-1.png", "width": 1920, "height": 1080, "sha256": "abc"},
        )
        res = execute_tool(
            "cover_edit",
            {"source": "07-cover/import/a.png", "output": "07-cover/edit-1.png", "lines": [{"text": "A", "size": 60, "anchor": "cc"}]},
            ToolContext(scope="pipeline", episode_dir=ep, root=root),
        )
        assert res["ok"] is True
        assert "view_image" in res["result"]["next"]

    def test_read_status_exposes_publish_gaps_at_step_09(self, tmp_path: Path) -> None:
        root = make_agent_root(tmp_path / "repo", "http://127.0.0.1:9/v1")
        ep = root / "data" / "episodes" / "ep"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "01-topic.md").write_text("番: 春物\n类型: 杂谈\n", encoding="utf-8")
        (ep / "02-script.md").write_text("## 段落 1\n配音：测试\n", encoding="utf-8")
        (ep / "02-diff.patch").write_text("diff\n", encoding="utf-8")
        (ep / "03-audio" / "manifest.json").write_text("{}", encoding="utf-8")
        (ep / "04-clips.json").write_text("{}", encoding="utf-8")
        (ep / "04-clips.approved.json").write_text("{}", encoding="utf-8")
        (ep / "05-final.mp4").write_bytes(b"mp4")
        (ep / "06-check.log").write_text("PASS 10/10\n", encoding="utf-8")
        (ep / "07-titles.md").write_text("## 标题候选\n1. A\n", encoding="utf-8")

        res = execute_tool("read_status", {}, ToolContext(scope="pipeline", episode_dir=ep, root=root))
        assert res["ok"] is True
        gaps = res["result"]["publish_gaps"]
        assert len(gaps) == 5

        for name in ("08-cover.jpg", "08-cover-vertical.jpg", "08-cover-4x3.jpg"):
            (ep / name).write_bytes(b"jpg")
        (ep / "07-titles.md").write_text("## 简介\n内容\n## 标签\n动漫\n", encoding="utf-8")
        res2 = execute_tool("read_status", {}, ToolContext(scope="pipeline", episode_dir=ep, root=root))
        assert res2["result"]["publish_gaps"] == []


# ---------------------------------------------------------------------------
# 4. assembly.py 条件路由与同工序按需解锁
# ---------------------------------------------------------------------------


def _make_cond_repo(tmp_path: Path) -> Path:
    for rel in (
        "config/agent/scopes/director.md",
        "config/agent/scopes/creative.md",
        "config/agent/scopes/pipeline.md",
        "config/agent/scopes/production.md",
        "docs/runbook/02-script.md",
        "docs/runbook/03-tts.md",
        "docs/runbook/cloud-autodl.md",
        "docs/runbook/cloud-colab.md",
        "docs/runbook/03.5-voice-check.md",
        "docs/runbook/04-clips.md",
        "docs/runbook/08-cover-title.md",
        "docs/runbook/08-cover-project-layout.md",
        "skills/write-script/SKILL.md",
        "skills/write-script/genres/杂谈.md",
        "skills/write-script/genres/纪录片.md",
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# {rel}\n" + ("规程正文内容。" * 40) + "\n", encoding="utf-8")

    cfg = {
        "version": "1.0",
        "resident_budget": {"creative": 1500, "pipeline": 1500, "default": 1500},
        "routes": {
            "_base": {
                "default": [],
                "02": ["docs/runbook/02-script.md"],
                "03": ["docs/runbook/03-tts.md"],
                "03.5": ["docs/runbook/03.5-voice-check.md"],
                "08": ["docs/runbook/08-cover-title.md"],
            },
            "creative": {"_extends": "_base", "02": ["docs/runbook/02-script.md", "skills/write-script/SKILL.md"]},
            "pipeline": {"_extends": "_base"},
        },
        "conditional_routes": [
            {"scopes": ["creative"], "step": "02", "when": {"topic_genre": "杂谈"}, "docs": ["skills/write-script/genres/杂谈.md"]},
            {"scopes": ["creative"], "step": "02", "when": {"topic_genre": "纪录片"}, "docs": ["skills/write-script/genres/纪录片.md"]},
            {"scopes": ["creative", "pipeline"], "step": "03", "when": {"tts_backend": "autodl"}, "docs": ["docs/runbook/cloud-autodl.md"]},
            {"scopes": ["creative", "pipeline"], "step": "03", "when": {"tts_backend": "colab"}, "docs": ["docs/runbook/cloud-colab.md"]},
            {"scopes": ["creative", "pipeline"], "step": "03.5", "when": {"stop_035_approved": True}, "docs": ["docs/runbook/04-clips.md"]},
            {"scopes": ["creative", "pipeline"], "step": "08", "when": {"is_project_volume": True}, "docs": ["docs/runbook/08-cover-project-layout.md"]},
        ],
    }
    (tmp_path / "config" / "agent" / "assembly.json").write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    real_tools = paths.ROOT / "config" / "agent" / "tools.json"
    (tmp_path / "config" / "agent" / "tools.json").write_text(
        real_tools.read_text(encoding="utf-8"), encoding="utf-8"
    )
    return tmp_path


class TestConditionalRouting:
    def test_topic_genre_routes_only_matched_genre(self, tmp_path: Path) -> None:
        root = _make_cond_repo(tmp_path)
        ep = root / "data" / "episodes" / "ep1"
        ep.mkdir(parents=True)
        (ep / "01-topic.md").write_text("番: 春物\n类型: 杂谈（驳论）\n", encoding="utf-8")

        docs = resolve_step_docs("creative", "02", root=root, ep_dir=ep)
        assert Path("skills/write-script/genres/杂谈.md") in docs
        assert Path("skills/write-script/genres/纪录片.md") not in docs

        # 未知题材不额外注入
        (ep / "01-topic.md").write_text("番: 春物\n类型: 自定义私有题材\n", encoding="utf-8")
        docs2 = resolve_step_docs("creative", "02", root=root, ep_dir=ep)
        assert docs2 == [Path("docs/runbook/02-script.md"), Path("skills/write-script/SKILL.md")]

    def test_tts_backend_routes_by_topic_and_active_provider(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AVA_CLOUD_PROVIDER", raising=False)
        root = _make_cond_repo(tmp_path)
        ep = root / "data" / "episodes" / "ep1"
        ep.mkdir(parents=True)

        # 本地配音 → 不注入任何云端手册
        (ep / "01-topic.md").write_text("番: 春物\n类型: 杂谈\n配音: 本地\n", encoding="utf-8")
        (root / "config" / "cloud.local.json").write_text(json.dumps({"default_provider": "colab"}), encoding="utf-8")
        assert resolve_step_docs("pipeline", "03", root=root, ep_dir=ep) == [Path("docs/runbook/03-tts.md")]

        # 云端/未指定 + colab 激活 → 只注入 colab
        (ep / "01-topic.md").write_text("番: 春物\n类型: 杂谈\n配音: 云端\n", encoding="utf-8")
        docs_colab = resolve_step_docs("pipeline", "03", root=root, ep_dir=ep)
        assert Path("docs/runbook/cloud-colab.md") in docs_colab
        assert Path("docs/runbook/cloud-autodl.md") not in docs_colab

        # 切到 autodl → 只注入 autodl
        (root / "config" / "cloud.local.json").write_text(json.dumps({"default_provider": "autodl"}), encoding="utf-8")
        docs_auto = resolve_step_docs("pipeline", "03", root=root, ep_dir=ep)
        assert Path("docs/runbook/cloud-autodl.md") in docs_auto
        assert Path("docs/runbook/cloud-colab.md") not in docs_auto

    def test_tts_backend_routes_real_cloud_config_keys(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """回归：cloud switch 实写 cloud.local.json["active_provider"]、cloud.json 实写 "provider"；
        assembly 必须识别这两个正式键（而非仅旧测试键 default_provider）。"""
        monkeypatch.delenv("AVA_CLOUD_PROVIDER", raising=False)
        root = _make_cond_repo(tmp_path)
        ep = root / "data" / "episodes" / "ep1"
        ep.mkdir(parents=True)
        (ep / "01-topic.md").write_text("番: 春物\n类型: 杂谈\n配音: 云端\n", encoding="utf-8")

        # 1. cloud.json["provider"] = "colab" → 注入 colab 手册
        (root / "config" / "cloud.json").write_text(json.dumps({"provider": "colab"}), encoding="utf-8")
        docs_global = resolve_step_docs("pipeline", "03", root=root, ep_dir=ep)
        assert Path("docs/runbook/cloud-colab.md") in docs_global
        assert Path("docs/runbook/cloud-autodl.md") not in docs_global

        # 2. cloud.local.json["active_provider"] 覆盖 cloud.json["provider"]
        (root / "config" / "cloud.local.json").write_text(json.dumps({"active_provider": "autodl"}), encoding="utf-8")
        docs_local_auto = resolve_step_docs("pipeline", "03", root=root, ep_dir=ep)
        assert Path("docs/runbook/cloud-autodl.md") in docs_local_auto
        assert Path("docs/runbook/cloud-colab.md") not in docs_local_auto

        # 3. active_provider = "colab-drive" 归入 colab 手册桶
        (root / "config" / "cloud.local.json").write_text(
            json.dumps({"active_provider": "colab-drive"}), encoding="utf-8"
        )
        docs_drive = resolve_step_docs("pipeline", "03", root=root, ep_dir=ep)
        assert Path("docs/runbook/cloud-colab.md") in docs_drive
        assert Path("docs/runbook/cloud-autodl.md") not in docs_drive

        # 4. 环境变量优先级最高
        monkeypatch.setenv("AVA_CLOUD_PROVIDER", "autodl")
        docs_env = resolve_step_docs("pipeline", "03", root=root, ep_dir=ep)
        assert Path("docs/runbook/cloud-autodl.md") in docs_env
        assert Path("docs/runbook/cloud-colab.md") not in docs_env

    def test_active_cloud_provider_does_not_eager_load_cloud_package(self, tmp_path: Path) -> None:
        """回归：热路径轻量云后端探测不得急切加载 `pipeline.cloud` 整包。"""
        import subprocess
        import sys

        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "cloud.json").write_text(json.dumps({"provider": "colab"}), encoding="utf-8")
        code = (
            "import sys; from pathlib import Path; "
            "from pipeline.agent.assembly import _active_cloud_provider; "
            f"p = _active_cloud_provider(Path({str(tmp_path)!r})); "
            "loaded = [m for m in sys.modules if m == 'pipeline.cloud' or m.startswith('pipeline.cloud.')]; "
            "assert p == 'colab', p; "
            "assert loaded == [], loaded"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr or proc.stdout

    def test_step_035_defers_04_clips_until_approved(self, tmp_path: Path) -> None:
        root = _make_cond_repo(tmp_path)
        ep = root / "data" / "episodes" / "ep1"
        (ep / "_agent").mkdir(parents=True)

        # 未批准 03.5 → 不提前塞 04-clips.md
        assert resolve_step_docs("pipeline", "03.5", root=root, ep_dir=ep) == [Path("docs/runbook/03.5-voice-check.md")]

        # pending 状态照样不塞
        (ep / "_agent" / "approvals.json").write_text(
            json.dumps({"approvals": [{"type": "03.5", "status": "pending"}]}), encoding="utf-8"
        )
        assert resolve_step_docs("pipeline", "03.5", root=root, ep_dir=ep) == [Path("docs/runbook/03.5-voice-check.md")]

        # approved 后解锁 04-clips.md
        (ep / "_agent" / "approvals.json").write_text(
            json.dumps({"approvals": [{"type": "03.5", "status": "approved"}]}), encoding="utf-8"
        )
        assert resolve_step_docs("pipeline", "03.5", root=root, ep_dir=ep) == [
            Path("docs/runbook/03.5-voice-check.md"),
            Path("docs/runbook/04-clips.md"),
        ]

    def test_project_volume_cover_layout_only_on_volume(self, tmp_path: Path) -> None:
        root = _make_cond_repo(tmp_path)
        ep = root / "data" / "episodes" / "单期"
        ep.mkdir(parents=True)
        assert resolve_step_docs("pipeline", "08", root=root, ep_dir=ep) == [Path("docs/runbook/08-cover-title.md")]

        proj = root / "data" / "episodes" / "某企划"
        vol = proj / "01-卷一"
        vol.mkdir(parents=True)
        (proj / "00-project.md").write_text("企划: 某企划\n", encoding="utf-8")
        assert resolve_step_docs("pipeline", "08", root=root, ep_dir=vol) == [
            Path("docs/runbook/08-cover-title.md"),
            Path("docs/runbook/08-cover-project-layout.md"),
        ]

    def test_route_trusted_texts_includes_conditional_docs(self, tmp_path: Path) -> None:
        root = _make_cond_repo(tmp_path)
        texts = route_trusted_texts("creative", root=root)
        assert any("skills/write-script/genres/杂谈.md" in t for t in texts)
        assert any("docs/runbook/cloud-colab.md" in t for t in texts)

    def test_mid_step_conditional_unlock_preserves_steady_kv_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """同工序内稳态回合零额外注入；条件翻转为真后增量追加新文档一次。"""
        root = _make_cond_repo(tmp_path)
        ep = root / "data" / "episodes" / "ep1"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "_agent").mkdir(parents=True)
        (ep / "01-topic.md").write_text("番: 春物\n类型: 杂谈\n", encoding="utf-8")
        (ep / "02-script.md").write_text("## 段落 1\n配音：测试\n", encoding="utf-8")
        (ep / "02-diff.patch").write_text("diff\n", encoding="utf-8")
        (ep / "03-audio" / "manifest.json").write_text("{}", encoding="utf-8")

        monkeypatch.setattr(
            "pipeline.agent.llm.load_llm_config",
            lambda *a, **kw: LLMConfig(base_url="http://mock/v1", model="mock-model", api_key="sk-mock"),
        )
        monkeypatch.setattr(memory, "render_injection", lambda *a, **kw: None)

        class _Resp:
            def __init__(self, text: str) -> None:
                self._raw = json.dumps({
                    "choices": [{"message": {"role": "assistant", "content": text}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10},
                }).encode("utf-8")
            def read(self) -> bytes:
                return self._raw
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return None

        tracker = SessionContextTracker()
        tracker.resident_prompt = assemble_resident_prompt("pipeline", root=root).content
        messages: list[dict] = []
        status = inspect_episode(ep)
        assert status.current_step.startswith("03.5")

        # Turn 1: 未批 03.5，只注 03.5-voice-check.md
        with patch.object(urllib.request, "urlopen", return_value=_Resp("r1")):
            cli._dispatch_agent_turn("顺听第 1 段", messages, ep, "pipeline", status, root=root, tracker=tracker)
        assert "docs/runbook/03.5-voice-check.md" in tracker.injected_paths
        assert "docs/runbook/04-clips.md" not in tracker.injected_paths
        inj_count_1 = sum(1 for m in messages if "[系统提示更新]" in str(m.get("content", "")))
        assert inj_count_1 == 1

        # Turn 2: 稳态同工序 → 0 新增注入
        with patch.object(urllib.request, "urlopen", return_value=_Resp("r2")):
            cli._dispatch_agent_turn("顺听第 2 段", messages, ep, "pipeline", status, root=root, tracker=tracker)
        assert sum(1 for m in messages if "[系统提示更新]" in str(m.get("content", ""))) == 1

        # Turn 3: 批准 03.5 → 同工序下按需解锁 04-clips.md（仅注入新文档一次）
        (ep / "_agent" / "approvals.json").write_text(
            json.dumps({"approvals": [{"type": "03.5", "status": "approved"}]}), encoding="utf-8"
        )
        with patch.object(urllib.request, "urlopen", return_value=_Resp("r3")):
            cli._dispatch_agent_turn("开始排片", messages, ep, "pipeline", status, root=root, tracker=tracker)
        assert "docs/runbook/04-clips.md" in tracker.injected_paths
        injs = [m["content"] for m in messages if "[系统提示更新]" in str(m.get("content", ""))]
        assert len(injs) == 2
        assert "04-clips.md" in injs[1] and "03.5-voice-check.md" not in injs[1]

        # Turn 4: 解锁后稳态 → 0 新增注入
        with patch.object(urllib.request, "urlopen", return_value=_Resp("r4")):
            cli._dispatch_agent_turn("看结果", messages, ep, "pipeline", status, root=root, tracker=tracker)
        assert sum(1 for m in messages if "[系统提示更新]" in str(m.get("content", ""))) == 2
