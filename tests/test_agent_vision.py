"""看图（D90 / ADR-0031）：`view_image` 的读域闸、请求时附图投影、工具循环里的接线。

LLM 全用脚本替身，不打真网；图片在 tmp 里现画，不碰真 data/。
"""

from __future__ import annotations

import base64
import copy
import io
import json
from pathlib import Path

import pytest
from PIL import Image

from pipeline.agent import llm as llm_mod
from pipeline.agent import vision
from pipeline.agent.llm import _WRAPUP_KEY, STEER_KEY, run_tool_loop
from pipeline.agent.tools import ToolContext, execute_tool
from tests.test_agent_loop import CFG as LOOP_CFG
from tests.test_agent_loop import Script as LoopScript
from tests.test_agent_loop import build_control, make_agent_root, ROOT_URL


@pytest.fixture(autouse=True)
def _fresh_cache():
    vision._CACHE.clear()
    yield
    vision._CACHE.clear()


def _png(path: Path, size=(320, 180), color="#ff0000") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "PNG")
    return path


@pytest.fixture
def ep(tmp_path: Path) -> Path:
    d = tmp_path / "ep"
    _png(d / "07-cover" / "edit-1.png")
    return d


def _ctx(ep: Path | None, **kw) -> ToolContext:
    return ToolContext(scope="creative", episode_dir=ep, **kw)


def _view(ep: Path | None, path: str, **kw) -> dict:
    return execute_tool("view_image", {"path": path}, _ctx(ep, **kw))


# ---------------------------------------------------------------------------
# 工具本身
# ---------------------------------------------------------------------------


def test_view_image_returns_size_and_private_ref(ep: Path) -> None:
    out = _view(ep, "07-cover/edit-1.png")
    assert out["ok"], out
    r = out["result"]
    assert (r["width"], r["height"], r["shown"]) == (320, 180, "320×180")
    ref = r[vision.OUTCOME_IMAGE_KEY]
    assert Path(ref["abs_path"]) == (ep / "07-cover/edit-1.png").resolve()
    assert len(ref["sha256"]) == 64


def test_tool_message_moves_ref_off_the_wire_text(ep: Path) -> None:
    out = _view(ep, "07-cover/edit-1.png")
    msg = llm_mod._tool_message({"id": "c1"}, out)
    assert vision.OUTCOME_IMAGE_KEY not in msg["content"] and "abs_path" not in msg["content"]
    assert json.loads(msg["content"])["result"]["path"] == "07-cover/edit-1.png"
    assert msg[vision.IMAGE_KEY]["path"] == "07-cover/edit-1.png"
    assert vision.OUTCOME_IMAGE_KEY in out["result"], "不 mutate 入参"


def test_shown_size_caps_long_side(ep: Path) -> None:
    _png(ep / "07-cover/big.png", size=(3136, 1000))
    r = _view(ep, "07-cover/big.png")["result"]
    assert r["shown"] == "1568×500"


@pytest.mark.parametrize("path, needle", [
    ("../x.png", "不含 .."),
    ("/etc/x.png", "不含 .."),
    ("02-script.md", "只看图片"),
    ("04-patch/a.png", "04-patch"),
    ("03-AUDIO/a.png", "03-audio"),
    ("07-cover/nope.png", "不存在"),
    ("", "不能为空"),
])
def test_view_image_rejects(ep: Path, path: str, needle: str) -> None:
    for sub in ("04-patch", "03-AUDIO"):
        _png(ep / sub / "a.png")
    out = _view(ep, path)
    assert not out["ok"] and needle in out["error"], out


def test_symlink_escape_rejected(ep: Path, tmp_path: Path) -> None:
    outside = _png(tmp_path / "outside.png")
    (ep / "07-cover" / "link.png").symlink_to(outside)
    out = _view(ep, "07-cover/link.png")
    assert not out["ok"] and "越界" in out["error"], out


def test_symlink_to_non_image_rejected(ep: Path) -> None:
    (ep / "02-script.md").write_text("稿", encoding="utf-8")
    (ep / "07-cover" / "fake.png").symlink_to(ep / "02-script.md")
    out = _view(ep, "07-cover/fake.png")
    assert not out["ok"] and "只看图片" in out["error"], out


def test_no_episode_and_project_session_rejected(ep: Path) -> None:
    out = _view(None, "07-cover/edit-1.png")
    assert not out["ok"] and "没有期目录" in out["error"]
    out = _view(ep, "07-cover/edit-1.png", session_kind="project")
    assert not out["ok"] and "企划会话里不做" in out["error"]


def test_size_limits(ep: Path, monkeypatch) -> None:
    monkeypatch.setattr(vision, "MAX_PIXELS", 1000)
    out = _view(ep, "07-cover/edit-1.png")
    assert not out["ok"] and "像素过大" in out["error"]
    monkeypatch.setattr(vision, "MAX_FILE_BYTES", 10)
    out = _view(ep, "07-cover/edit-1.png")
    assert not out["ok"] and "超过上限" in out["error"]


def test_undecodable_image_rejected(ep: Path) -> None:
    (ep / "07-cover" / "bad.png").write_bytes(b"not a png")
    out = _view(ep, "07-cover/bad.png")
    assert not out["ok"] and "打不开" in out["error"]


# ---------------------------------------------------------------------------
# 附图投影
# ---------------------------------------------------------------------------


def _call(*ids: str) -> dict:
    return {
        "role": "assistant", "content": None,
        "tool_calls": [
            {"id": i, "type": "function", "function": {"name": "view_image", "arguments": "{}"}}
            for i in ids
        ],
    }


def _seen(ep: Path, call_id: str, rel: str) -> dict:
    return llm_mod._tool_message({"id": call_id}, _view(ep, rel))


def _images(message: dict) -> list[str]:
    return [p["image_url"]["url"] for p in message["content"] if p.get("type") == "image_url"]


def _texts(message: dict) -> str:
    return "".join(p.get("text", "") for p in message["content"] if p.get("type") == "text")


def test_no_images_returns_same_object() -> None:
    msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]
    assert vision.attach_images(msgs) is msgs


def test_attached_after_whole_batch_not_between(ep: Path) -> None:
    _png(ep / "07-cover/edit-2.png", color="#00ff00")
    msgs = [
        {"role": "system", "content": "s"}, {"role": "user", "content": "看两张"},
        _call("a", "b"), _seen(ep, "a", "07-cover/edit-1.png"), _seen(ep, "b", "07-cover/edit-2.png"),
    ]
    before = copy.deepcopy(msgs)
    out = vision.attach_images(msgs)
    assert msgs == before, "不 mutate 入参"
    assert [m["role"] for m in out] == ["system", "user", "assistant", "tool", "tool", "user"]
    extra = out[-1]
    assert len(_images(extra)) == 2
    assert "宿主附图，不是人发的消息" in _texts(extra)
    assert "07-cover/edit-1.png" in _texts(extra) and "07-cover/edit-2.png" in _texts(extra)


def test_each_batch_gets_its_own_attachment(ep: Path) -> None:
    msgs = [
        {"role": "user", "content": "看"},
        _call("a"), _seen(ep, "a", "07-cover/edit-1.png"),
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "x", "type": "function", "function": {"name": "read_status", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "x", "content": "{}"},
    ]
    out = vision.attach_images(msgs)
    roles = [m["role"] for m in out]
    assert roles == ["user", "assistant", "tool", "user", "assistant", "tool"]


def test_previous_turn_images_not_attached(ep: Path) -> None:
    msgs = [
        {"role": "user", "content": "回合一"},
        _call("a"), _seen(ep, "a", "07-cover/edit-1.png"),
        {"role": "assistant", "content": "看完了"},
        {"role": "user", "content": "回合二"},
    ]
    assert vision.attach_images(msgs) is msgs


def test_wrapup_and_steer_do_not_end_the_turn(ep: Path) -> None:
    msgs = [
        {"role": "user", "content": "看"},
        _call("a"), _seen(ep, "a", "07-cover/edit-1.png"),
        {"role": "user", "content": "排队消息", STEER_KEY: True},
        {"role": "user", "content": "收尾", _WRAPUP_KEY: True},
    ]
    out = vision.attach_images(msgs)
    assert [m["role"] for m in out] == ["user", "assistant", "tool", "user", "user", "user"]
    assert len(_images(out[3])) == 1


def test_only_last_four_images_attached(ep: Path) -> None:
    msgs: list[dict] = [{"role": "user", "content": "看六张"}]
    for i in range(6):
        _png(ep / f"07-cover/e{i}.png", color=(i * 40, 0, 0))
        msgs += [_call(f"c{i}"), _seen(ep, f"c{i}", f"07-cover/e{i}.png")]
    out = vision.attach_images(msgs)
    extras = [m for m in out if m["role"] == "user" and isinstance(m["content"], list)]
    assert sum(len(_images(m)) for m in extras) == vision.MAX_IMAGES_PER_TURN
    assert "已省略" in _texts(extras[0]) and "已省略" in _texts(extras[1])
    assert not _images(extras[0]) and _images(extras[-1])


def test_changed_or_missing_file_not_sent(ep: Path) -> None:
    msgs = [{"role": "user", "content": "看"}, _call("a"), _seen(ep, "a", "07-cover/edit-1.png")]
    _png(ep / "07-cover/edit-1.png", color="#0000ff")       # 看过之后被改了
    out = vision.attach_images(msgs)
    assert not _images(out[-1]) and "文件变了或不在了" in _texts(out[-1])
    (ep / "07-cover/edit-1.png").unlink()
    vision._CACHE.clear()
    out = vision.attach_images(msgs)
    assert not _images(out[-1]) and "文件变了或不在了" in _texts(out[-1])


def test_encoded_image_is_downscaled_jpeg(ep: Path) -> None:
    _png(ep / "07-cover/big.png", size=(3136, 1764))
    msgs = [{"role": "user", "content": "看"}, _call("a"), _seen(ep, "a", "07-cover/big.png")]
    url = _images(vision.attach_images(msgs)[-1])[0]
    assert url.startswith("data:image/jpeg;base64,")
    with Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) as img:
        assert img.size == (1568, 882)


def test_wire_strips_image_ref(ep: Path) -> None:
    msgs = [{"role": "user", "content": "看"}, _call("a"), _seen(ep, "a", "07-cover/edit-1.png")]
    wired = llm_mod._wire_messages(vision.attach_images(msgs), "reasoning")
    assert all(vision.IMAGE_KEY not in m for m in wired)


# ---------------------------------------------------------------------------
# 工具循环接线（真 execute_tool + 脚本化 chat_complete）
# ---------------------------------------------------------------------------


def test_run_tool_loop_sends_image_but_never_stores_it(ep: Path, tmp_path: Path, monkeypatch) -> None:
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    view_call = {
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "v1", "type": "function", "function": {
            "name": "view_image", "arguments": json.dumps({"path": "07-cover/edit-1.png"})}}],
    }
    script = LoopScript([view_call, {"role": "assistant", "content": "红色的"}])
    monkeypatch.setattr(llm_mod, "chat_complete", script)
    convo: list[dict] = [{"role": "system", "content": "s"}, {"role": "user", "content": "什么颜色"}]
    frames: list[dict] = []
    control = build_control(convo, on_trace=frames.append)
    out = run_tool_loop(convo, ctx=ToolContext(scope="creative", root=root, episode_dir=ep),
                        config=LOOP_CFG, control=control)
    assert out["stopped"] == "done", out.get("error")

    second = script.requests[1]["messages"]
    assert second[-1]["role"] == "user" and len(_images(second[-1])) == 1, "第二次请求带图"
    assert second[-2]["role"] == "tool"
    assert "base64" not in json.dumps(convo, ensure_ascii=False), "会话史（即落盘内容）不含图"
    stored = next(m for m in convo if m.get("role") == "tool")
    assert stored[vision.IMAGE_KEY]["path"] == "07-cover/edit-1.png"
    end = next(f for f in frames if f.get("phase") == "end")
    assert vision.OUTCOME_IMAGE_KEY not in end["content"]["result"], "人看的工具帧不带私有键"


# ---------------------------------------------------------------------------
# 图片区域批注（Region Comment）：校验、安全读域、像素裁切与多图上限策略
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fresh_annot_cache():
    vision._ANNOT_CACHE.clear()
    yield
    vision._ANNOT_CACHE.clear()


def _make_repo_with_covers(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    ep1 = repo / "data" / "episodes" / "2026-ep1"
    ep2 = repo / "data" / "episodes" / "2026-ep2"
    shots = repo / "data" / "library" / "shots"
    _png(ep1 / "07-cover" / "edit-16x9.png", size=(1920, 1080), color="#112233")
    _png(ep1 / "07-cover" / "edit-4x3.png", size=(1200, 900), color="#223344")
    _png(ep1 / "07-cover" / "edit-3x4.png", size=(900, 1200), color="#334455")
    _png(ep2 / "07-cover" / "other.png", size=(640, 360), color="#445566")
    _png(shots / "demo" / "sheet.png", size=(1600, 900), color="#556677")
    return repo, ep1


def test_validate_annotations_payload_bounds_and_rejects() -> None:
    good = {
        "root": "episodes", "rel": "2026-ep1/07-cover/edit-16x9.png",
        "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.25, "comment": "  标题太小  ",
    }
    res = vision.validate_annotations_payload([good])
    assert len(res) == 1 and res[0]["comment"] == "标题太小"

    with pytest.raises(ValueError, match="不能为空数组"):
        vision.validate_annotations_payload([])
    with pytest.raises(ValueError, match="最多附带"):
        vision.validate_annotations_payload([good] * (vision.MAX_REGION_COMMENTS_PER_MESSAGE + 1))
    with pytest.raises(ValueError, match="不允许空段或点段"):
        vision.validate_annotations_payload([{**good, "rel": "2026-ep1/../secret.png"}])
    with pytest.raises(ValueError, match="路径非法"):
        vision.validate_annotations_payload([{**good, "rel": "/etc/passwd.png"}])
    with pytest.raises(ValueError, match="只支持图片"):
        vision.validate_annotations_payload([{**good, "rel": "2026-ep1/02-script.md"}])
    with pytest.raises(ValueError, match="有限数字"):
        vision.validate_annotations_payload([{**good, "x": True}])
    with pytest.raises(ValueError, match="超出图片边界"):
        vision.validate_annotations_payload([{**good, "x": 0.85, "w": 0.3}])
    with pytest.raises(ValueError, match="comment 不能为空"):
        vision.validate_annotations_payload([{**good, "comment": "   "}])


def test_resolve_annotations_security_boundaries(tmp_path: Path, monkeypatch) -> None:
    repo, ep1 = _make_repo_with_covers(tmp_path)
    items = vision.resolve_annotations(
        [
            {"root": "episodes", "rel": "2026-ep1/07-cover/edit-16x9.png", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "comment": "改字"},
            {"root": "shots", "rel": "demo/sheet.png", "x": 0.2, "y": 0.2, "w": 0.3, "h": 0.3, "comment": "换镜头"},
        ],
        repo_root=repo,
        ep_dir=ep1,
    )
    assert [i["display_path"] for i in items] == ["07-cover/edit-16x9.png", "data/library/shots/demo/sheet.png"]
    assert "base64" not in json.dumps(items, ensure_ascii=False)

    # 跨期目录访问必须被拒
    with pytest.raises(PermissionError, match="不在当前期"):
        vision.resolve_annotations(
            [{"root": "episodes", "rel": "2026-ep2/07-cover/other.png", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "comment": "跨期"}],
            repo_root=repo,
            ep_dir=ep1,
        )

    # 软链逃逸必须被拒
    outside = _png(tmp_path / "outside.png")
    (ep1 / "07-cover" / "escape.png").symlink_to(outside)
    with pytest.raises(PermissionError, match="越界"):
        vision.resolve_annotations(
            [{"root": "episodes", "rel": "2026-ep1/07-cover/escape.png", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "comment": "逃逸"}],
            repo_root=repo,
            ep_dir=ep1,
        )

    # 读域硬排除目录（03-audio / 04-patch）必须被拒
    _png(ep1 / "04-patch" / "p.png")
    with pytest.raises(PermissionError, match="04-patch"):
        vision.resolve_annotations(
            [{"root": "episodes", "rel": "2026-ep1/04-patch/p.png", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "comment": "补片"}],
            repo_root=repo,
            ep_dir=ep1,
        )

    # 像素炸弹上限拒收
    monkeypatch.setattr(vision, "MAX_PIXELS", 1000)
    with pytest.raises(ValueError, match="像素非法或超过上限"):
        vision.resolve_annotations(
            [{"root": "episodes", "rel": "2026-ep1/07-cover/edit-16x9.png", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "comment": "超大"}],
            repo_root=repo,
            ep_dir=ep1,
        )


def test_clamp_pixel_box_and_context_bounds() -> None:
    # 右下角极小框也保证至少 1×1 且不越界
    assert vision.clamp_pixel_box(0.999, 0.999, 0.002, 0.002, 100, 100) == (99, 99, 100, 100)
    assert vision.clamp_pixel_box(0.0, 0.0, 1.0, 1.0, 1920, 1080) == (0, 0, 1920, 1080)
    # 留白按 15%（下限 16px）外扩并 clamp 到图片边界
    assert vision.crop_bounds_with_context(10, 10, 50, 50, 100, 100) == (0, 0, 66, 66)
    assert vision.crop_bounds_with_context(200, 200, 400, 300, 1000, 1000) == (170, 184, 430, 316)


def test_multi_cover_six_regions_projection_never_drops_annotations(tmp_path: Path) -> None:
    """典型 08 审封面场景：3 张封面 × 每张 2 处批注（共 6 处）→ 3 总览 + 6 局部裁切 = 9 张图全附，零静默丢弃。"""
    repo, ep1 = _make_repo_with_covers(tmp_path)
    raw = [
        {"root": "episodes", "rel": "2026-ep1/07-cover/edit-16x9.png", "x": 0.05, "y": 0.08, "w": 0.35, "h": 0.2, "comment": "横版主标题偏小"},
        {"root": "episodes", "rel": "2026-ep1/07-cover/edit-16x9.png", "x": 0.65, "y": 0.65, "w": 0.25, "h": 0.25, "comment": "右下角人物裁边"},
        {"root": "episodes", "rel": "2026-ep1/07-cover/edit-4x3.png", "x": 0.1, "y": 0.1, "w": 0.4, "h": 0.2, "comment": "4:3 副标题换色"},
        {"root": "episodes", "rel": "2026-ep1/07-cover/edit-4x3.png", "x": 0.5, "y": 0.5, "w": 0.3, "h": 0.3, "comment": "4:3 主体偏暗"},
        {"root": "episodes", "rel": "2026-ep1/07-cover/edit-3x4.png", "x": 0.15, "y": 0.7, "w": 0.7, "h": 0.2, "comment": "竖版底部字幕压脸"},
        {"root": "episodes", "rel": "2026-ep1/07-cover/edit-3x4.png", "x": 0.2, "y": 0.05, "w": 0.6, "h": 0.15, "comment": "竖版顶部留白太窄"},
    ]
    resolved = vision.resolve_annotations(raw, repo_root=repo, ep_dir=ep1)
    user_msg = {
        "role": "user",
        "content": vision.format_annotations_text(resolved, "请按这 6 处批注一起改三版封面"),
        vision.ANNOTATIONS_KEY: vision.make_annotations_meta(resolved, "请按这 6 处批注一起改三版封面"),
    }
    msgs = [{"role": "system", "content": "s"}, user_msg]
    assert vision.count_turn_images(msgs) == 9

    before = copy.deepcopy(msgs)
    out = vision.attach_images(msgs)
    assert msgs == before, "纯投影不 mutate 原消息"
    assert vision.ANNOTATIONS_KEY not in out[1]
    urls = _images(out[1])
    assert len(urls) == 9
    for url in urls:
        assert url.startswith("data:image/jpeg;base64,")
        with Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) as decoded:
            assert max(decoded.size) <= vision.ANNOTATION_OVERVIEW_LONG_SIDE
    txt = _texts(out[1])
    for idx in range(1, 7):
        assert f"#{idx}" in txt
    assert "请按这 6 处批注一起改三版封面" in txt

    # 第二回合不再附第一回合的批注图，且 _wire_messages 剥除内部键
    turn2 = [*msgs, {"role": "assistant", "content": "已改好"}, {"role": "user", "content": "下一回合"}]
    assert vision.count_turn_images(turn2) == 0
    assert vision.attach_images(turn2) is turn2
    wired = llm_mod._wire_messages(turn2, "reasoning")
    assert all(vision.ANNOTATIONS_KEY not in m for m in wired)


def test_twelve_distinct_images_keeps_all_crops_within_cap(tmp_path: Path) -> None:
    """极端多图场景：12 张不同图片各标 1 处 → 总图数封顶 16，但全部 12 处局部裁切 100% 保留，零静默丢弃。"""
    repo = tmp_path / "repo"
    ep1 = repo / "data" / "episodes" / "2026-ep1"
    raw = []
    for i in range(12):
        rel = f"2026-ep1/07-cover/c{i}.png"
        _png(ep1 / "07-cover" / f"c{i}.png", size=(640, 360), color=(i * 20, 80, 120))
        raw.append({"root": "episodes", "rel": rel, "x": 0.2, "y": 0.2, "w": 0.3, "h": 0.3, "comment": f"批注{i + 1}"})
    resolved = vision.resolve_annotations(raw, repo_root=repo, ep_dir=ep1)
    msgs = [{
        "role": "user",
        "content": vision.format_annotations_text(resolved),
        vision.ANNOTATIONS_KEY: vision.make_annotations_meta(resolved, ""),
    }]
    assert vision.count_turn_images(msgs) == vision.MAX_ANNOTATION_IMAGES_PER_TURN
    out = vision.attach_images(msgs)
    assert len(_images(out[0])) == vision.MAX_ANNOTATION_IMAGES_PER_TURN
    txt = _texts(out[0])
    # 全部 12 处局部裁切都出现了，且省略总览的 8 张图有明确说明
    for idx in range(1, 13):
        assert f"[局部裁切 #{idx}]" in txt
    assert "省略该图全览" in txt


def test_near_full_frame_skips_redundant_crop_and_changed_file_not_faked(tmp_path: Path) -> None:
    repo, ep1 = _make_repo_with_covers(tmp_path)
    raw = [
        {"root": "episodes", "rel": "2026-ep1/07-cover/edit-16x9.png", "x": 0.02, "y": 0.02, "w": 0.95, "h": 0.92, "comment": "整张调亮"},
    ]
    resolved = vision.resolve_annotations(raw, repo_root=repo, ep_dir=ep1)
    msgs = [{
        "role": "user",
        "content": vision.format_annotations_text(resolved),
        vision.ANNOTATIONS_KEY: vision.make_annotations_meta(resolved, ""),
    }]
    assert vision.count_turn_images(msgs) == 1
    out = vision.attach_images(msgs)
    assert len(_images(out[0])) == 1 and "几乎覆盖整张" in _texts(out[0])

    # 提交后文件被改写 → sha 对不上，绝不拿旧图冒充现状
    _png(ep1 / "07-cover" / "edit-16x9.png", size=(1920, 1080), color="#ff00ff")
    vision._ANNOT_CACHE.clear()
    out2 = vision.attach_images(msgs)
    assert len(_images(out2[0])) == 0 and "文件已变更或不存在" in _texts(out2[0])


def test_run_tool_loop_projects_user_annotations_without_storing_base64(tmp_path: Path, monkeypatch) -> None:
    repo, ep1 = _make_repo_with_covers(tmp_path)
    root = make_agent_root(repo, ROOT_URL)
    resolved = vision.resolve_annotations(
        [{"root": "episodes", "rel": "2026-ep1/07-cover/edit-16x9.png", "x": 0.1, "y": 0.1, "w": 0.25, "h": 0.25, "comment": "字太小"}],
        repo_root=root,
        ep_dir=ep1,
    )
    script = LoopScript([{"role": "assistant", "content": "收到，我来放大左上角标题"}])
    monkeypatch.setattr(llm_mod, "chat_complete", script)
    convo: list[dict] = [
        {"role": "system", "content": "s"},
        {
            "role": "user",
            "content": vision.format_annotations_text(resolved, "请处理"),
            vision.ANNOTATIONS_KEY: vision.make_annotations_meta(resolved, "请处理"),
        },
    ]
    control = build_control(convo)
    out = run_tool_loop(convo, ctx=ToolContext(scope="creative", root=root, episode_dir=ep1),
                        config=LOOP_CFG, control=control)
    assert out["stopped"] == "done", out.get("error")
    sent_user = script.requests[0]["messages"][-1]
    assert sent_user["role"] == "user" and len(_images(sent_user)) == 2
    assert "base64" not in json.dumps(convo, ensure_ascii=False), "convo / session.jsonl 绝不落盘 base64"


def test_aging_and_compact_compatible_with_annotated_user_messages(tmp_path: Path) -> None:
    """确认带 ANNOTATIONS_KEY 的用户消息在 aging 与 compact.render_transcript 下不报错、保留文字语义且不带 base64。"""
    from pipeline.agent import aging, compact

    repo, ep1 = _make_repo_with_covers(tmp_path)
    resolved = vision.resolve_annotations(
        [{"root": "episodes", "rel": "2026-ep1/07-cover/edit-16x9.png", "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.25, "comment": "主标题偏左"}],
        repo_root=repo,
        ep_dir=ep1,
    )
    msgs = [
        {"role": "system", "content": "s"},
        {
            "role": "user",
            "content": vision.format_annotations_text(resolved, "帮我改下封面"),
            vision.ANNOTATIONS_KEY: vision.make_annotations_meta(resolved, "帮我改下封面"),
        },
        {"role": "assistant", "content": "好的，马上改"},
        {"role": "user", "content": "第二轮追问"},
    ]
    aged = aging.age_tool_results(msgs)
    assert len(aged) == len(msgs)
    assert "主标题偏左" in aged[1]["content"]
    assert compact.estimate_tokens(msgs) > 0
    transcript = compact.render_transcript(msgs[1:])
    assert "07-cover/edit-16x9.png" in transcript and "主标题偏左" in transcript and "帮我改下封面" in transcript
    assert "base64" not in transcript


def test_resolve_annotations_idea_isolation_and_project_symlink_volume(tmp_path: Path) -> None:
    """P0-1/P0-2：--idea 拒读 episodes（含软链逃逸）；企划会话放行 D81 软链成员卷且仍拒卷内二次软链逃逸。"""
    repo = tmp_path / "repo"
    ep1 = repo / "data" / "episodes" / "ep1"
    (ep1 / "07-cover").mkdir(parents=True)
    _png(ep1 / "07-cover" / "a.png")
    outside = tmp_path / "outside"
    outside.mkdir()
    _png(outside / "secret.png")
    (ep1 / "ext").symlink_to(outside)

    # --idea（ep_dir=None）严禁读 episodes（无论是否软链），但仍允许 shots
    with pytest.raises(PermissionError):
        vision.resolve_annotations(
            [{"root": "episodes", "rel": "ep1/ext/secret.png", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "comment": "逃逸"}],
            repo_root=repo, ep_dir=None,
        )
    with pytest.raises(PermissionError):
        vision.resolve_annotations(
            [{"root": "episodes", "rel": "ep1/07-cover/a.png", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "comment": "跨读"}],
            repo_root=repo, ep_dir=None,
        )
    _png(repo / "data" / "library" / "shots" / "anime-a" / "s1.png")
    shots_ok = vision.resolve_annotations(
        [{"root": "shots", "rel": "anime-a/s1.png", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "comment": "镜头库"}],
        repo_root=repo, ep_dir=None,
    )
    assert shots_ok[0]["display_path"] == "data/library/shots/anime-a/s1.png"

    # 企划会话（D81）：仅放行 project_members 判定的正式成员卷（须含 01-topic.md），
    # 严拒非成员卷软链目录外泄，也拒成员卷内部再放软链逃逸出该卷
    proj = repo / "data" / "episodes" / "P"
    proj.mkdir()
    (proj / "00-project.md").write_text("企划: P\n", encoding="utf-8")
    ext_vol = tmp_path / "ext_vol"
    (ext_vol / "07-cover").mkdir(parents=True)
    (ext_vol / "01-topic.md").write_text("# v1\n类型：杂谈\n", encoding="utf-8")
    _png(ext_vol / "07-cover" / "v.png")
    (ext_vol / "07-cover" / "escape.png").symlink_to(outside / "secret.png")
    (proj / "vol1").symlink_to(ext_vol)
    (proj / "leak").symlink_to(outside)  # 无 01-topic.md，不是 D81 成员卷

    ok_proj = vision.resolve_annotations(
        [{"root": "episodes", "rel": "P/vol1/07-cover/v.png", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "comment": "软链卷"}],
        repo_root=repo, ep_dir=proj,
    )
    assert ok_proj[0]["display_path"] == "vol1/07-cover/v.png"

    with pytest.raises(PermissionError, match="越界"):
        vision.resolve_annotations(
            [{"root": "episodes", "rel": "P/leak/secret.png", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "comment": "非卷软链外泄"}],
            repo_root=repo, ep_dir=proj,
        )

    with pytest.raises(PermissionError, match="越界"):
        vision.resolve_annotations(
            [{"root": "episodes", "rel": "P/vol1/07-cover/escape.png", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "comment": "卷内逃逸"}],
            repo_root=repo, ep_dir=proj,
        )


def test_turn_annotation_cap_across_steer_exif_cache_bad_file_and_bedrock(tmp_path: Path, monkeypatch) -> None:
    """P1-5/P1-6/P1-8：首条+steer 共享 16 张上限；缓存命中零重复 Image.open；截断坏图早报错；EXIF 旋正；Bedrock 不丢图。"""
    repo = tmp_path / "repo"
    ep1 = repo / "data" / "episodes" / "ep1"
    (ep1 / "07-cover").mkdir(parents=True)
    batch = []
    for i in range(12):
        _png(ep1 / "07-cover" / f"c{i}.png", size=(120, 120), color=(i * 20, 60, 100))
        batch.append({"root": "episodes", "rel": f"ep1/07-cover/c{i}.png", "x": 0.1, "y": 0.1, "w": 0.3, "h": 0.3, "comment": f"m{i}"})
    r1 = vision.resolve_annotations(batch, repo_root=repo, ep_dir=ep1)
    r2 = vision.resolve_annotations(batch, repo_root=repo, ep_dir=ep1)
    msgs = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": vision.format_annotations_text(r1), vision.ANNOTATIONS_KEY: vision.make_annotations_meta(r1, "")},
        {"role": "user", "content": vision.format_annotations_text(r2), llm_mod.STEER_KEY: True, vision.ANNOTATIONS_KEY: vision.make_annotations_meta(r2, "")},
    ]
    assert vision.count_turn_images(msgs) == vision.MAX_ANNOTATION_IMAGES_PER_TURN
    vision._ANNOT_CACHE.clear()
    attached = vision.attach_images(msgs)
    total_urls = sum(len(_images(m)) for m in attached if m.get("role") == "user")
    assert total_urls == vision.MAX_ANNOTATION_IMAGES_PER_TURN
    # 最新 steer 的 12 处裁切全部保留，较早消息超出的裁切给出显式省略说明
    assert len(_images(attached[2])) >= 12
    assert "已达上限" in _texts(attached[1])

    # P1-6: 同一回合二次 attach_images 命中缓存时不再触发 Image.open 全图解码
    open_calls = 0
    real_open = Image.open

    def counted_open(*args, **kwargs):
        nonlocal open_calls
        open_calls += 1
        return real_open(*args, **kwargs)

    monkeypatch.setattr(Image, "open", counted_open)
    vision.attach_images(msgs)
    assert open_calls == 0, f"缓存命中不应重新解码原图，实际 Image.open={open_calls}"
    monkeypatch.setattr(Image, "open", real_open)

    # P1-6: 截断坏图必须在 resolve_annotations 阶段直接报 ValueError，不放过再误报文件变更
    good_bytes = (ep1 / "07-cover" / "c0.png").read_bytes()
    (ep1 / "07-cover" / "truncated.png").write_bytes(good_bytes[: max(24, len(good_bytes) // 3)])
    with pytest.raises(ValueError, match="损坏|打不开"):
        vision.resolve_annotations(
            [{"root": "episodes", "rel": "ep1/07-cover/truncated.png", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "comment": "坏图"}],
            repo_root=repo, ep_dir=ep1,
        )

    # P1-8a: EXIF Orientation=6（原始 200×100，浏览器显示 100×200）必须旋正对齐
    img_ex = Image.new("RGB", (200, 100), "white")
    exif = img_ex.getexif()
    exif[274] = 6
    img_ex.save(ep1 / "07-cover" / "exif.jpg", "JPEG", exif=exif)
    r_ex = vision.resolve_annotations(
        [{"root": "episodes", "rel": "ep1/07-cover/exif.jpg", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "comment": "旋正"}],
        repo_root=repo, ep_dir=ep1,
    )
    assert (r_ex[0]["width"], r_ex[0]["height"]) == (100, 200)

    # P1-8b: Bedrock Converse 适配器保留全部多模态 image block（含 format 与 base64 bytes）
    b_cfg = llm_mod.LLMConfig(
        base_url="https://example.invalid",
        model="anthropic.claude-3-5-sonnet",
        api_key="k",
        api_protocol="bedrock-converse-stream",
    )
    b_payload, _ = llm_mod._bedrock_request(
        b_cfg,
        llm_mod._wire_messages(vision.attach_images(msgs[:2]), "reasoning"),
        None,
        "reasoning",
        None,
    )
    user_blocks = b_payload["messages"][0]["content"]
    img_blocks = [b for b in user_blocks if isinstance(b, dict) and "image" in b]
    assert len(img_blocks) == vision.count_turn_images(msgs[:2])
    assert all(b["image"]["format"] == "jpeg" and len(b["image"]["source"]["bytes"]) > 100 for b in img_blocks)
