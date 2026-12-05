"""Phase 2：四层上下文治理测试——有效工作预算、工具源头限流与批溢出落盘、迟滞微老化、大载荷超时减重与收尾加固。"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from pipeline.agent import aging as aging_mod
from pipeline.agent import compact as compact_mod
from pipeline.agent import fetch as fetch_mod
from pipeline.agent import llm as llm_mod
from pipeline.agent import tools as tools_mod
from pipeline.agent.tools import MAX_ACTIVE_SCRIPT_READ_BYTES, MAX_BATCH_TOOL_CHARS, MAX_READ_BYTES, ToolContext, execute_tool
from tests.test_agent_loop import ROOT_URL, build_control, patch_execute
from tests.test_agent_tools import make_agent_root, tool_call

CFG_1M = llm_mod.LLMConfig(base_url=ROOT_URL, model="gemini-4-neon", api_key="sk-test")
CFG_UNKNOWN = llm_mod.LLMConfig(base_url=ROOT_URL, model="unknown-custom-model", api_key="sk-test")


def _write_compact(root: Path, data: dict[str, Any]) -> None:
    p = root / "config" / "agent" / "compact.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Layer 1：有效工作上下文预算（已知窗口缩放 + 未知窗口字节护栏 + 配置校验）
# ---------------------------------------------------------------------------


def test_working_budget_scales_for_small_and_large_windows_and_unknown_models() -> None:
    cfg = compact_mod.parse_compact_config({
        "models": {
            "gemini-4-neon": {"window": 1048576, "reliable_ratio": 1.0},
            "claude-opus-4-6-thinking": {"window": 200000, "reliable_ratio": 1.0},
            "gpt-4o": {"window": 128000, "reliable_ratio": 1.0},
        }
    })
    b_1m = cfg.working_budget_for("google/gemini-4-neon")
    assert b_1m.soft_tokens == 180_000
    assert b_1m.low_tokens == 100_000
    assert b_1m.hard_tokens == 280_000
    assert b_1m.soft_bytes == 400_000
    assert b_1m.low_bytes == 250_000
    assert b_1m.hard_bytes == 650_000

    b_200k = cfg.working_budget_for("claude-opus-4-6-thinking")
    assert b_200k.soft_tokens == 150_000
    assert b_200k.low_tokens == 90_000
    assert b_200k.hard_tokens == 190_000

    b_128k = cfg.working_budget_for("gpt-4o")
    assert b_128k.soft_tokens == 96_000
    assert b_128k.low_tokens == 57_600
    assert b_128k.hard_tokens == 121_600

    # 未知窗口不猜 token 窗口，但保留字节护栏
    b_unk = cfg.working_budget_for("unknown-model")
    assert b_unk.soft_tokens is None and b_unk.low_tokens is None and b_unk.hard_tokens is None
    assert b_unk.soft_bytes == 400_000 and b_unk.hard_bytes == 650_000

    with pytest.raises(compact_mod.CompactConfigError, match="working_low_tokens"):
        compact_mod.parse_compact_config({"working_low_tokens": 200_000, "working_soft_tokens": 180_000})
    with pytest.raises(compact_mod.CompactConfigError, match="working_low_bytes"):
        compact_mod.parse_compact_config({"working_low_bytes": 500_000, "working_soft_bytes": 400_000})


def test_unknown_window_model_still_protected_by_byte_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    _write_compact(
        root,
        {
            "working_soft_bytes": 24_000,
            "working_low_bytes": 12_000,
            "working_hard_bytes": 50_000,
            "models": {},
        },
    )
    big1 = "甲" * 6_000  # ~18 KB UTF-8
    big2 = "乙" * 6_000  # ~18 KB UTF-8
    items = iter([{"ok": True, "result": {"text": big1}}, {"ok": True, "result": {"text": big2}}])
    patch_execute(monkeypatch, lambda n, a, c: next(items))

    seen: list[list[dict[str, Any]]] = []
    replies = iter([
        tool_call("read_artifact", {"path": "a.md"}, call_id="c1"),
        tool_call("read_artifact", {"path": "b.md"}, call_id="c2"),
        {"role": "assistant", "content": "ok"},
    ])

    def fake_chat(msgs, tools=None, **kw):
        seen.append(copy.deepcopy(msgs))
        return next(replies)

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    convo: list[dict[str, Any]] = [{"role": "system", "content": "S"}, {"role": "user", "content": "开始"}]
    out = llm_mod.run_tool_loop(
        convo,
        ctx=ToolContext(scope="creative", root=root),
        config=CFG_UNKNOWN,
        control=build_control(convo),
    )
    assert out["stopped"] == "done"
    req3_tools = [m["content"] for m in seen[2] if m.get("role") == "tool"]
    assert req3_tools[0].startswith("[工具结果已老化｜"), "未知窗口模型越过字节软线后仍须老化旧批次"
    assert big2 in req3_tools[1], "最新 1 批应完整保留"


# ---------------------------------------------------------------------------
# Layer 2：工具输出治理（fetch_file/refs_file、精简 refs、read_artifact 64KB/100KB、批溢出落盘）
# ---------------------------------------------------------------------------


def test_fetch_keep_record_exposes_readable_paths_and_slim_refs_by_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    (root / "data" / "library").mkdir(parents=True, exist_ok=True)
    ep = root / "data" / "episodes" / "01-test"
    ep.mkdir(parents=True, exist_ok=True)

    full_links = [{"url": f"https://example.org/p/{i}", "anchor": f"链接{i}"} for i in range(30)]
    full_images = [{"url": f"https://example.org/img/{i}.jpg", "alt": f"图{i}"} for i in range(20)]

    def fake_fetch_web(url: str, **kwargs: Any) -> dict[str, Any]:
        return {
            "url": url,
            "final_url": url,
            "status": 200,
            "content_type": "text/html",
            "text": "正文前段" * 100,
            "truncated": True,
            "fetched_bytes": 50_000,
            "links": list(full_links),
            "links_truncated": False,
            "images": list(full_images),
            "images_truncated": False,
            "full_text": "正文前段\n关键藏匿句：一色彩羽咖啡厅戏份。\n正文尾段",
            "full_links": list(full_links),
            "full_images": list(full_images),
        }

    import pipeline.agent.web as web_mod

    monkeypatch.setattr(web_mod, "fetch_web", fake_fetch_web)

    # creative 模式默认精简 links / images 至前 5 条，同时返回可读 fetch_file / refs_file
    ctx_creative = ToolContext(scope="creative", episode_dir=ep, root=root, session_id="sid1")
    r_cre = execute_tool("web_fetch", {"url": "https://example.org/article"}, ctx_creative)
    assert r_cre["ok"], r_cre
    res = r_cre["result"]
    assert len(res["links"]) == tools_mod.WEB_SLIM_REFS_SAMPLE
    assert res["links_total"] == 30 and res["links_omitted"] == 25
    assert len(res["images"]) == tools_mod.WEB_SLIM_REFS_SAMPLE
    assert res["images_total"] == 20 and res["images_omitted"] == 15
    assert res["fetch_file"].startswith("fetch-log/") and res["fetch_file"].endswith(".txt")
    assert res["refs_file"].startswith("fetch-log/") and res["refs_file"].endswith(".refs.json")
    assert "read_artifact" in res.get("hint", "")

    # 校验 fetch_file 与 refs_file 可直接被 read_artifact(area="library") 检索重读
    r_txt = execute_tool(
        "read_artifact",
        {"path": res["fetch_file"], "area": "library", "query": "咖啡厅戏份"},
        ctx_creative,
    )
    assert r_txt["ok"] and "一色彩羽咖啡厅戏份" in r_txt["result"]["text"]
    r_refs = execute_tool(
        "read_artifact",
        {"path": res["refs_file"], "area": "library", "query": "p/29"},
        ctx_creative,
    )
    assert r_refs["ok"] and "https://example.org/p/29" in r_refs["result"]["text"]

    # 显式传 include_refs=True 返回完整列表
    r_full = execute_tool(
        "web_fetch", {"url": "https://example.org/article", "include_refs": True}, ctx_creative
    )
    assert r_full["ok"] and len(r_full["result"]["links"]) == 30 and len(r_full["result"]["images"]) == 20

    # asset 模式下默认返回完整列表（零破坏 acquire-assets）
    ctx_asset = ToolContext(scope="asset", episode_dir=ep, root=root, session_id="sid1")
    r_asset = execute_tool("web_fetch", {"url": "https://example.org/article"}, ctx_asset)
    assert r_asset["ok"] and len(r_asset["result"]["links"]) == 30 and len(r_asset["result"]["images"]) == 20


def test_read_artifact_64kb_default_with_outline_and_100kb_active_script_exception(tmp_path: Path) -> None:
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    ep = root / "data" / "episodes" / "01-test"
    ep.mkdir(parents=True, exist_ok=True)
    ctx = ToolContext(scope="creative", episode_dir=ep, root=root)

    # 普通笔记 80 KB（介于 64 KB 与 100 KB 之间）→ 截断并附 total_lines 与 Markdown outline
    note_lines = []
    for i in range(1, 20):
        note_lines.append(f"## 第 {i} 集笔记")
        note_lines.append("这是一段详细剧情考据。" * 200)
    note_text = "\n".join(note_lines)
    assert MAX_READ_BYTES < len(note_text.encode("utf-8")) < MAX_ACTIVE_SCRIPT_READ_BYTES * 2
    (ep / "notes.md").write_text(note_text, encoding="utf-8")

    r_note = execute_tool("read_artifact", {"path": "notes.md"}, ctx)
    assert r_note["ok"] and r_note["result"]["truncated"] is True
    assert r_note["result"]["total_lines"] == len(note_lines)
    assert any("第 1 集笔记" in h for h in r_note["result"]["outline"])
    assert str(MAX_READ_BYTES) in r_note["result"]["hint"]

    # 当期活跃主稿件 02-script.md 为 80 KB（>64 KB 且 <100 KB）→ 完整不截断
    script_text = "## 段落 1\n配音：" + ("字" * 25_000) + "\n"  # ~75 KB UTF-8
    assert MAX_READ_BYTES < len(script_text.encode("utf-8")) < MAX_ACTIVE_SCRIPT_READ_BYTES
    (ep / "02-script.md").write_text(script_text, encoding="utf-8")

    r_script = execute_tool("read_artifact", {"path": "02-script.md"}, ctx)
    assert r_script["ok"] and r_script["result"]["truncated"] is False
    assert r_script["result"]["text"] == script_text


def test_parallel_batch_ingestion_guard_spills_to_disk_and_is_rereadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    ep = root / "data" / "episodes" / "01-test"
    ep.mkdir(parents=True, exist_ok=True)

    # 6 路并发 web_fetch，每路返回 18,000 字（合计 108,000 字 > 60,000 批上限）
    def fake_exec(name: str, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        url = str(args.get("url", ""))
        return {
            "ok": True,
            "result": {
                "url": url,
                "text": f"HEAD-{url}-" + ("考据正文" * 4400) + f"-TAIL-{url}",
                "fetch_file": f"fetch-log/demo/{url.rsplit('/', 1)[-1]}.txt",
            },
        }

    patch_execute(monkeypatch, fake_exec)
    calls = [
        {"id": f"wf_{i}", "type": "function", "function": {"name": "web_fetch", "arguments": json.dumps({"url": f"https://example.org/{i}"})}}
        for i in range(6)
    ]
    seen_reqs: list[list[dict[str, Any]]] = []
    replies = iter([
        {"role": "assistant", "content": None, "tool_calls": calls},
        {"role": "assistant", "content": "已读完"},
    ])

    def fake_chat(msgs, tools=None, **kw):
        seen_reqs.append(copy.deepcopy(msgs))
        return next(replies)

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    convo: list[dict[str, Any]] = [{"role": "system", "content": "S"}, {"role": "user", "content": "调研6页"}]
    out = llm_mod.run_tool_loop(
        convo,
        ctx=ToolContext(scope="creative", episode_dir=ep, root=root, session_id="sidbatch"),
        config=CFG_1M,
        control=build_control(convo),
    )
    assert out["stopped"] == "done"

    tool_msgs = [m for m in seen_reqs[1] if m.get("role") == "tool"]
    assert len(tool_msgs) == 6
    total_batch_chars = sum(len(m["content"]) for m in tool_msgs)
    assert total_batch_chars <= MAX_BATCH_TOOL_CHARS + 3_000, f"批上限未生效: {total_batch_chars}"

    # 校验溢出落盘文件存在且可直接被 read_artifact 读出完整尾部
    spilled_items = [json.loads(m["content"])["result"] for m in tool_msgs if json.loads(m["content"])["result"].get("spilled")]
    assert len(spilled_items) >= 3
    first_spill = spilled_items[0]
    assert first_spill["spill_path"].startswith("_agent/tool-outputs/")
    r_back = execute_tool(
        "read_artifact",
        {"path": first_spill["spill_path"], "query": f"-TAIL-{first_spill['url']}"},
        ToolContext(scope="creative", episode_dir=ep, root=root),
    )
    assert r_back["ok"] and f"-TAIL-{first_spill['url']}" in r_back["result"]["text"]


# ---------------------------------------------------------------------------
# Layer 3：迟滞微老化（KV Cache 前缀稳定）+ 结构化占位指针
# ---------------------------------------------------------------------------


def test_hysteresis_micro_aging_preserves_kv_cache_and_structured_placeholders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    # 设定小测试窗口下的清晰迟滞带：High = 24k, Low = 10k, Hard = 45k
    _write_compact(
        root,
        {
            "working_soft_tokens": 24_000,
            "working_low_tokens": 10_000,
            "working_hard_tokens": 45_000,
            "working_soft_bytes": 200_000,
            "working_low_bytes": 100_000,
            "working_hard_bytes": 400_000,
            "models": {"gemini-4-neon": {"window": 1048576, "reliable_ratio": 1.0}},
        },
    )

    # 连续 5 批，每批 8,000 字 web_fetch（总计 40k 字）：
    # Step 1(0) -> Step 2(8k) -> Step 3(16k) -> Step 4(24k+, 触发一次老化至 <=10k: 老化批1&2，保批3=8k)
    # -> Step 5(批3+批4=16k < 24k，前缀不动！) -> Step 6(批3+批4+批5=24k+, 再老化一次)
    # 迟滞设计下，Step 4 一次性把批 1 和批 2 都老掉，Step 5 不击穿前缀缓存！
    def fake_exec(name: str, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        u = str(args.get("url", ""))
        return {
            "ok": True,
            "result": {
                "url": u,
                "fetch_file": f"fetch-log/abcd/{u.rsplit('/', 1)[-1]}.txt",
                "refs_file": f"fetch-log/abcd/{u.rsplit('/', 1)[-1]}.refs.json",
                "text": f"BODY-{u}-" + ("a" * 7_800),
            },
        }

    patch_execute(monkeypatch, fake_exec)
    sent_reqs: list[list[dict[str, Any]]] = []
    replies = iter([
        tool_call("web_fetch", {"url": "https://example.org/p1"}, call_id="c1"),
        tool_call("web_fetch", {"url": "https://example.org/p2"}, call_id="c2"),
        tool_call("web_fetch", {"url": "https://example.org/p3"}, call_id="c3"),
        tool_call("web_fetch", {"url": "https://example.org/p4"}, call_id="c4"),
        {"role": "assistant", "content": "done"},
    ])

    def fake_chat(msgs, tools=None, **kw):
        sent_reqs.append(copy.deepcopy(msgs))
        return next(replies)

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    convo: list[dict[str, Any]] = [{"role": "system", "content": "S"}, {"role": "user", "content": "开始调研"}]
    out = llm_mod.run_tool_loop(
        convo,
        ctx=ToolContext(scope="creative", root=root),
        config=CFG_1M,
        control=build_control(convo),
    )
    assert out["stopped"] == "done"

    # Step 4（sent_reqs[3]，含 p1, p2, p3）：触发 High=24k 后扫到 Low=10k，p1 与 p2 一次同时老化，p3 保留！
    # （若退化为无迟滞 target=High=24k，则 Step 4 只会老掉 p1，留下 p2+p3=16k，导致 Step 5 再次击穿缓存）
    req4_tools = [m["content"] for m in sent_reqs[3] if m.get("role") == "tool"]
    assert req4_tools[0].startswith("[工具结果已老化｜")
    assert req4_tools[1].startswith("[工具结果已老化｜"), "迟滞低水位应一次把 p1 与 p2 一并老化，留出 2-3 轮缓存缓冲"
    assert "BODY-https://example.org/p3-" in req4_tools[2]

    # 结构化占位指针必须保留 fetch_file / refs_file / url / area='library'
    assert "fetch_file=fetch-log/abcd/p1.txt" in req4_tools[0]
    assert "refs_file=fetch-log/abcd/p1.refs.json" in req4_tools[0]
    assert "area='library'" in req4_tools[0]

    # Step 5（sent_reqs[4]，新加 p4）：前缀与 Step 4 完全一致（0 次额外前缀改写 → 命中 KV Cache）
    prefix_len = len(sent_reqs[3])
    assert sent_reqs[4][:prefix_len] == sent_reqs[3], "迟滞生效后 Step 5 前缀须逐字节稳定以命中 KV Cache"


# ---------------------------------------------------------------------------
# Layer 4：大载荷首包超时减重重试（最多 1 次）、无法减重快失败、_wrapup 强制瘦身加固
# ---------------------------------------------------------------------------


def test_large_payload_ttfb_timeout_slims_once_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    _write_compact(
        root,
        {
            "working_soft_tokens": 500_000,
            "working_low_tokens": 250_000,
            "working_hard_tokens": 800_000,
            "working_soft_bytes": 900_000,
            "working_low_bytes": 500_000,
            "working_hard_bytes": 1_200_000,
            "models": {"gemini-4-neon": {"window": 1048576, "reliable_ratio": 1.0}},
        },
    )
    sleeps: list[float] = []
    monkeypatch.setattr(llm_mod, "_sleep", sleeps.append)

    big_text = "超长考据" * 20_000  # 80,000 chars / 240 KB UTF-8 (> TIMEOUT_SLIM_BYTES=200KB)
    patch_execute(monkeypatch, lambda n, a, c: {"ok": True, "result": {"text": big_text}})

    sent_sizes: list[int] = []
    call_n = 0

    def fake_chat(msgs, tools=None, **kw):
        nonlocal call_n
        call_n += 1
        sent_sizes.append(compact_mod.messages_utf8_bytes(msgs))
        if call_n == 1:
            return tool_call("read_artifact", {"path": "big1.md"}, call_id="c1")
        if call_n == 2:
            # 240 KB 载荷遭遇首包超时 → 应减重 ≥20% 后重试 1 次
            raise llm_mod.LLMError("LLM 请求失败（等待首包超时）: timed out", retryable=True, error_kind="ttfb_timeout")
        return {"role": "assistant", "content": "减重后成功"}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    convo: list[dict[str, Any]] = [{"role": "system", "content": "S"}, {"role": "user", "content": "查 big1"}]
    notices: list[str] = []
    ctrl = build_control(convo)
    ctrl.on_context_guard = notices.append

    out = llm_mod.run_tool_loop(
        convo,
        ctx=ToolContext(scope="creative", root=root),
        config=CFG_1M,
        control=ctrl,
    )
    assert out["stopped"] == "done"
    assert out["final"]["content"] == "减重后成功"
    assert call_n == 3
    assert sleeps == [llm_mod.LLM_RETRY_BASE_S]
    assert sent_sizes[1] > llm_mod.TIMEOUT_SLIM_BYTES
    assert sent_sizes[2] < sent_sizes[1] * 0.5, "减重重试后的实际发送体量须显著下降"
    assert any("减重" in n for n in notices)


def test_large_payload_ttfb_timeout_fast_fails_and_hardens_wrapup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    _write_compact(
        root,
        {
            "working_soft_tokens": 500_000,
            "working_low_tokens": 250_000,
            "working_hard_tokens": 800_000,
            "working_soft_bytes": 900_000,
            "working_low_bytes": 500_000,
            "working_hard_bytes": 1_200_000,
            "models": {"gemini-4-neon": {"window": 1048576, "reliable_ratio": 1.0}},
        },
    )
    sleeps: list[float] = []
    monkeypatch.setattr(llm_mod, "_sleep", sleeps.append)

    big_text = "长文" * 45_000  # 90k chars / 270 KB UTF-8
    patch_execute(monkeypatch, lambda n, a, c: {"ok": True, "result": {"text": big_text}})

    calls_meta: list[dict[str, Any]] = []
    call_n = 0

    def fake_chat(msgs, tools=None, **kw):
        nonlocal call_n
        call_n += 1
        calls_meta.append({
            "tool_choice": kw.get("tool_choice"),
            "timeout": kw.get("timeout"),
            "bytes": compact_mod.messages_utf8_bytes(msgs),
            "tools": [m["content"] for m in msgs if m.get("role") == "tool"],
        })
        if call_n == 1:
            return tool_call("read_artifact", {"path": "big1.md"}, call_id="c1")
        # 之后的主请求与减重重试均首包超时；_wrapup 也超时时应 0 重试立即走本地收尾
        raise llm_mod.LLMError("LLM 请求失败（等待首包超时）: timed out", retryable=True, error_kind="ttfb_timeout")

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    convo: list[dict[str, Any]] = [{"role": "system", "content": "S"}, {"role": "user", "content": "查 big1"}]
    out = llm_mod.run_tool_loop(
        convo,
        ctx=ToolContext(scope="creative", root=root),
        config=CFG_1M,
        control=build_control(convo),
    )

    assert out["stopped"] == "error"
    assert out["wrapup"] == "failed"
    assert out["local_note"] and "[收尾·本地]" in out["local_note"]
    # Call 1(发工具) + Call 2(270KB 首包超时) + Call 3(减重重试 1 次仍超时→快失败) + Call 4(_wrapup 单次 90s 无重试) = 4 次！
    # 绝不再出现 1+3 主重试 + 1+3 收尾重试 = 8 次 40 分钟死等
    assert len(calls_meta) == 4
    assert len(sleeps) == 1
    wrapup_call = calls_meta[3]
    assert wrapup_call["tool_choice"] == "none"
    assert wrapup_call["timeout"] == llm_mod.WRAPUP_SLIM_TIMEOUT_S
    assert wrapup_call["tools"][0].startswith("[工具结果已老化｜"), "_wrapup 须强制 k=0 瘦身"


def test_large_irreducible_payload_ttfb_timeout_fails_immediately_with_zero_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    sleeps: list[float] = []
    monkeypatch.setattr(llm_mod, "_sleep", sleeps.append)

    calls = 0

    def fake_chat(msgs, tools=None, **kw):
        nonlocal calls
        calls += 1
        raise llm_mod.LLMError("LLM 请求失败（等待首包超时）: timed out", retryable=True, error_kind="ttfb_timeout")

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    # 不可老化的超大 user 输入（>200 KB），无工具结果可减重 → 0 重试立即诚实失败
    convo: list[dict[str, Any]] = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "长" * 80_000},
    ]
    out = llm_mod.run_tool_loop(
        convo,
        ctx=ToolContext(scope="creative", root=root),
        config=CFG_1M,
        control=build_control(convo),
    )
    assert out["stopped"] == "error"
    assert calls == 1
    assert sleeps == []
    assert "无法进一步减重" in (out["error"] or "")


# ---------------------------------------------------------------------------
# 端到端回归：模拟 sid=24b71032d3604473（10 步 48 工具重度调研），峰值须 < 420 KB（远低于 1.12 MB 事故线）
# ---------------------------------------------------------------------------


def test_incident_scale_10_step_48_tool_research_stays_under_420kb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    ep = root / "data" / "episodes" / "2026-12-05-sim"
    ep.mkdir(parents=True, exist_ok=True)
    _write_compact(
        root,
        {"models": {"gemini-4-neon": {"window": 1048576, "reliable_ratio": 1.0}}},
    )

    # 模拟 9 轮重度并发调研（含 15 次 15k 网页 + 19 次 7k 字幕 + 6 次 12k 读稿 + 8 次其余工具 = 48 工具）
    def fake_exec(name: str, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        if name == "web_fetch":
            return {
                "ok": True,
                "result": {
                    "url": args["url"],
                    "text": "网页深度分析内容" * 1850,  # ~14.8k chars（Layer 2 15k 限流后真实规模）
                    "links": [{"url": f"{args['url']}/l{i}", "anchor": f"锚{i}"} for i in range(5)],
                    "links_total": 120,
                    "fetch_file": f"fetch-log/sim/{args['url'].rsplit('/', 1)[-1]}.txt",
                },
            }
        if name == "search_notes":
            return {
                "ok": True,
                "result": {
                    "source": "subs",
                    "episode": args.get("episode", "01"),
                    "transcript": "00:12 台词原文内容。" * 700,  # ~7k chars
                },
            }
        return {"ok": True, "result": {"path": args.get("path", "x.md"), "text": "旧笔记段落。" * 1500}}

    patch_execute(monkeypatch, fake_exec)

    def _mk_calls(spec: list[tuple[str, dict[str, Any]]], step_tag: str) -> dict[str, Any]:
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"{step_tag}_{i}",
                    "type": "function",
                    "function": {"name": n, "arguments": json.dumps(a, ensure_ascii=False)},
                }
                for i, (n, a) in enumerate(spec)
            ],
        }

    plan = [
        _mk_calls([("read_artifact", {"path": f"n{i}.md"}) for i in range(3)], "s1"),
        _mk_calls([("web_fetch", {"url": f"https://example.org/a{i}"}) for i in range(5)], "s2"),
        _mk_calls([("web_fetch", {"url": f"https://example.org/b{i}"}) for i in range(5)], "s3"),
        _mk_calls([("web_fetch", {"url": f"https://example.org/c{i}"}) for i in range(5)], "s4"),
        _mk_calls([("search_notes", {"source": "subs", "episode": f"{i:02d}"}) for i in range(1, 6)], "s5"),
        _mk_calls([("search_notes", {"source": "subs", "episode": f"{i:02d}"}) for i in range(6, 14)], "s6"),
        _mk_calls([("search_notes", {"source": "subs", "episode": f"{i:02d}"}) for i in range(14, 20)], "s7"),
        _mk_calls([("read_artifact", {"path": f"m{i}.md"}) for i in range(3)], "s8"),
        _mk_calls([("web_search", {"query": f"q{i}"}) for i in range(8)], "s9"),
        {"role": "assistant", "content": "全量调研完毕"},
    ]

    req_bytes: list[int] = []
    sent_snapshots: list[list[dict[str, Any]]] = []
    it = iter(plan)

    def fake_chat(msgs, tools=None, **kw):
        sent_snapshots.append(copy.deepcopy(msgs))
        req_bytes.append(compact_mod.messages_utf8_bytes(msgs))
        return next(it)

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    convo: list[dict[str, Any]] = [{"role": "system", "content": "System prompt"}, {"role": "user", "content": "重修写厚春物笔记"}]
    out = llm_mod.run_tool_loop(
        convo,
        ctx=ToolContext(scope="creative", episode_dir=ep, root=root, session_id="sim48"),
        config=CFG_1M,
        control=build_control(convo),
    )

    assert out["stopped"] == "done"
    assert out["tool_executions"] == 48
    peak_bytes = max(req_bytes)
    assert peak_bytes < 420_000, f"10 步 48 工具重度调研峰值应远低于 1.12 MB 事故线，实测 {peak_bytes} B"
    assert req_bytes[-1] < 360_000, f"最终步请求体量应受控在 360 KB 内，实测 {req_bytes[-1]} B"
    # 统计前缀改写次数（验证迟滞护住大多数步骤的 KV Cache）
    busts = sum(
        1
        for i in range(1, len(sent_snapshots))
        if sent_snapshots[i][: len(sent_snapshots[i - 1])] != sent_snapshots[i - 1]
    )
    assert busts <= 5, f"迟滞微老化下前缀击穿次数过多: {busts}/9"


# ---------------------------------------------------------------------------
# Code Review P0-2 / P0-3 / P1-4 / P1-6 / P2-1 / P2-4 / P2-6 回归
# ---------------------------------------------------------------------------


def test_spill_over_64kb_tail_queryable_and_cross_turn_unique(tmp_path: Path) -> None:
    """P0-2 & P0-3：>64 KB 单条（含超长无换行行）溢出落盘后尾部可被 query/start_line 检索，且跨回合同名调用不覆写。"""
    ep = tmp_path / "data" / "episodes" / "01-ep"
    ep.mkdir(parents=True)
    big = "开头说明\n" + ("中" * 30_000) + "\nTAIL_NEEDLE_999\n"
    o1 = tools_mod.spill_tool_outcome(
        {"ok": True, "result": {"path": "a.md", "text": big, "truncated": False}},
        call_id="call_gemini_1",
        tool_name="read_artifact",
        spill_dir=ep,
        max_inline_chars=10_000,
        turn_id="24b71032d3604473-s1",
    )
    p1 = o1["result"]["spill_path"]
    r_q = tools_mod.execute_tool(
        "read_artifact",
        {"path": p1, "query": "TAIL_NEEDLE_999"},
        ToolContext(scope="creative", episode_dir=ep, root=tmp_path),
    )
    assert r_q["ok"] and "TAIL_NEEDLE_999" in r_q["result"]["text"]

    # 尾部行号也可分页到达
    r_lines = tools_mod.execute_tool(
        "read_artifact",
        {"path": p1, "start_line": 20, "end_line": 60},
        ToolContext(scope="creative", episode_dir=ep, root=tmp_path),
    )
    assert r_lines["ok"] and "TAIL_NEEDLE_999" in r_lines["result"]["text"]

    # 跨回合相同 turn_id / call_id 绝不覆盖旧落盘文件
    o2 = tools_mod.spill_tool_outcome(
        {"ok": True, "result": {"text": "TURN2_DATA_" * 3000}},
        call_id="call_gemini_1",
        tool_name="web_fetch",
        spill_dir=ep,
        max_inline_chars=4_000,
        turn_id="24b71032d3604473-s1",
    )
    assert o2["result"]["spill_path"] != p1
    assert "TAIL_NEEDLE_999" in (ep / p1).read_text(encoding="utf-8")


def test_spilled_preview_not_pinned_dedup_released_and_interleaved_batch_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-4 & P2-4：spilled 预览不被 D172 钉住、无盘溢出释放 dedup、交错并行子批共享 60k 预算、串行 trace 不报 0 B。"""
    from pipeline.agent import aging as aging_mod
    from pipeline.agent import session as session_mod

    # 1) D172 不把 spilled 预览当全量读本钉住
    spilled_json = json.dumps(
        {"ok": True, "result": {"path": "/ep/02-script.md", "truncated": False, "spilled": True, "preview_head": "X" * 5000}},
        ensure_ascii=False,
    )
    assert aging_mod._read_artifact_full_path(spilled_json, {"path": "02-script.md"}) is None

    # 2) tool_result_preview 对 spilled 预览不渲染 0 B · 0 行
    meta, preview = session_mod.tool_result_preview("read_artifact", {"path": "02-script.md"}, spilled_json)
    assert meta is not None and "0 B" not in meta and preview is not None and preview.startswith("X")

    # 3) idea 无盘落盘溢出后释放 dedup，且交错并行子批共享 60k 单步预算
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    _write_compact(root, {"models": {"gemini-4-neon": {"window": 1048576, "reliable_ratio": 1.0}}})
    exec_calls: list[tuple[str, str]] = []
    trace_ends: list[tuple[str, dict[str, Any]]] = []

    def fake_exec(name: str, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        exec_calls.append((name, str(args.get("url") or args.get("command") or "")))
        if name == "bash":
            return {"ok": True, "result": {"returncode": 0, "stdout_tail": "B" * 20_000}}
        return {"ok": True, "result": {"url": args["url"], "text": f"HEAD-{args['url']}-" + ("正" * 22_000)}}

    patch_execute(monkeypatch, fake_exec)
    step = 0

    def fake_chat(msgs, tools=None, **kw):
        nonlocal step
        step += 1
        if step == 1:
            # 交错调用：[web_fetch×2, bash, web_fetch×2]，总量 > 100k
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "c0", "type": "function", "function": {"name": "web_fetch", "arguments": '{"url":"https://e.org/1"}'}},
                    {"id": "c1", "type": "function", "function": {"name": "web_fetch", "arguments": '{"url":"https://e.org/2"}'}},
                    {"id": "c2", "type": "function", "function": {"name": "bash", "arguments": '{"command":"echo hi"}'}},
                    {"id": "c3", "type": "function", "function": {"name": "web_fetch", "arguments": '{"url":"https://e.org/3"}'}},
                    {"id": "c4", "type": "function", "function": {"name": "web_fetch", "arguments": '{"url":"https://e.org/4"}'}},
                ],
            }
        if step == 2:
            # 单独重调之前被无盘裁剪的 url/4：不得撞 dedup 死锁
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "c5", "type": "function", "function": {"name": "web_fetch", "arguments": '{"url":"https://e.org/4"}'}},
                ],
            }
        return {"role": "assistant", "content": "完成"}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat)
    convo: list[dict[str, Any]] = [{"role": "user", "content": "idea 调研"}]
    ctrl = build_control(convo)
    ctrl.on_trace = lambda ev: trace_ends.append((ev["name"], ev["content"])) if ev.get("phase") == "end" else None
    out = llm_mod.run_tool_loop(
        convo,
        ctx=ToolContext(scope="idea", episode_dir=None, project_dir=None, root=root, session_id="idea1"),
        config=CFG_1M,
        control=ctrl,
    )
    assert out["stopped"] == "done"
    assert out["duplicates_rejected"] == 0, "无盘溢出后的只读工具重调不应撞 dedup 死锁"
    # 第 1 步 5 条工具（总原始 ~108k）：交错的第 2 子批（c3/c4）因继承 prior_batch_chars 必须触发 spill，不再各自独立拿满 60k
    step1_tools = [m for m in convo if m.get("role") == "tool" and m.get("tool_call_id") in {"c0", "c1", "c2", "c3", "c4"}]
    by_cid = {m["tool_call_id"]: json.loads(m["content"]) for m in step1_tools}
    assert by_cid["c3"]["result"].get("spilled") is True
    assert by_cid["c4"]["result"].get("spilled") is True
    assert sum(len(str(m["content"])) for m in step1_tools) < 82_000
    # 串行 bash 的 _trace 应拿到未溢出前的真实 stdout_tail
    bash_trace = [c for n, c in trace_ends if n == "bash"][0]
    assert len(bash_trace["result"].get("stdout_tail", "")) == 20_000


def test_layer4_uses_wire_bytes_and_emits_single_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-6 & P2-1：Layer 4 按真实出线 wire bytes 判定（含附图/tools 开销），且单次超时减重只发单条 notice。"""
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    _write_compact(root, {"models": {"gemini-4-neon": {"window": 1048576, "reliable_ratio": 1.0}}})
    monkeypatch.setattr(llm_mod, "_sleep", lambda _s: None)

    # 场景 A：文本消息仅 30 KB，但真实出线载荷（例如多张 base64 图）达 600 KB → 无法靠文本减重 ≥20% → 立即快失败，绝不盲重发 3 次
    attempts_a = 0

    def fake_chat_img(msgs, tools=None, **kw):
        nonlocal attempts_a
        attempts_a += 1
        hook = llm_mod._ON_REQUEST_SENT.get()
        if hook is not None:
            hook({"payload_bytes": 620_000, "model": "gemini-4-neon", "effort": "high", "timeout_s": 300.0})
        raise llm_mod.LLMError("LLM 请求失败（等待首包超时）", retryable=True, error_kind="ttfb_timeout")

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat_img)
    convo_a: list[dict[str, Any]] = [
        {"role": "user", "content": "看图"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "read_artifact", "arguments": '{"path":"a.md"}'}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "文" * 10_000},
    ]
    out_a = llm_mod.run_tool_loop(
        convo_a, ctx=ToolContext(scope="creative", root=root), config=CFG_1M, control=build_control(convo_a)
    )
    assert out_a["stopped"] == "error"
    assert attempts_a == 1
    assert "605 KB" in (out_a["error"] or "")

    # 场景 B：可减重 ≥20% 时触发 1 次减重重试，且只发 on_context_guard（不同时发 on_llm_retry）
    attempts_b = 0

    def fake_chat_slim(msgs, tools=None, **kw):
        nonlocal attempts_b
        attempts_b += 1
        hook = llm_mod._ON_REQUEST_SENT.get()
        if hook is not None:
            hook({
                "payload_bytes": compact_mod.messages_utf8_bytes(msgs) + 25_000,
                "model": "gemini-4-neon",
                "effort": "high",
                "timeout_s": 300.0,
            })
        if attempts_b == 1:
            raise llm_mod.LLMError("LLM 请求失败（等待首包超时）", retryable=True, error_kind="ttfb_timeout")
        return {"role": "assistant", "content": "减重后成功"}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat_slim)
    convo_b: list[dict[str, Any]] = [
        {"role": "user", "content": "分析"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "web_fetch", "arguments": '{"url":"https://a"}'}}]},
        {"role": "tool", "tool_call_id": "t1", "content": json.dumps({"ok": True, "result": {"text": "A" * 110_000}})},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "t2", "type": "function", "function": {"name": "web_fetch", "arguments": '{"url":"https://b"}'}}]},
        {"role": "tool", "tool_call_id": "t2", "content": json.dumps({"ok": True, "result": {"text": "B" * 110_000}})},
    ]
    guard_notices: list[str] = []
    retry_notices: list[tuple[Any, ...]] = []
    ctrl_b = build_control(convo_b)
    ctrl_b.on_context_guard = guard_notices.append
    ctrl_b.on_llm_retry = lambda *a: retry_notices.append(a)
    out_b = llm_mod.run_tool_loop(
        convo_b, ctx=ToolContext(scope="creative", root=root), config=CFG_1M, control=ctrl_b
    )
    assert out_b["stopped"] == "done" and attempts_b == 2
    timeout_notices = [m for m in guard_notices if "首包超时" in m]
    assert len(timeout_notices) == 1
    assert retry_notices == [], "单次超时减重重试不应同时触发 on_context_guard 和 on_llm_retry 双告警"


def test_aging_target_bytes_accounts_for_json_escaping() -> None:
    """P2-6：含大量引号/换行的 JSON 工具结果按序列化字节差精准扣减，不因估算偏小而多老化下一批。"""
    from pipeline.agent import aging as aging_mod

    # 每条含大量 \n 和 "（JSON 序列化后比原始字节多 ~6000 B）
    escaped_body = ('"line"\n' * 1500)
    msgs = [
        {"role": "user", "content": "u"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_artifact", "arguments": '{"path":"1.md"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": escaped_body},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "read_artifact", "arguments": '{"path":"2.md"}'}}]},
        {"role": "tool", "tool_call_id": "c2", "content": escaped_body},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c3", "type": "function", "function": {"name": "read_artifact", "arguments": '{"path":"3.md"}'}}]},
        {"role": "tool", "tool_call_id": "c3", "content": "short"},
    ]
    # 目标字节刚好设在老化 1 条（c1）后的真实 JSON 字节略上方：老化 c1 后即应停下，绝不误老化 c2
    one_aged = aging_mod.age_tool_results_at_indices(msgs, {2})
    target_b = len(json.dumps(one_aged, ensure_ascii=False).encode("utf-8")) + 100
    projected, n_aged = aging_mod.age_current_turn_tool_results(msgs, keep_recent_batches=1, target_bytes=target_b)
    assert n_aged == 1
    assert projected[4]["content"] == escaped_body


# ---------------------------------------------------------------------------
# 二轮审查 P1-1 / P2-1 / P2-3 回归：无损落盘、分隔符断行、单 runnable 与 human_tail 预算闭环
# ---------------------------------------------------------------------------


def test_spill_lossless_for_bash_stderr_structured_fields_and_boundary_keyword(tmp_path: Path) -> None:
    """二轮 P1-1 & P2-3：bash stderr_tail/returncode、结构化 images/links 无损落盘，且 1,000 字边界关键词不被劈断。"""
    ep = tmp_path / "data" / "episodes" / "01-ep"
    ep.mkdir(parents=True)
    ctx = ToolContext(scope="creative", episode_dir=ep, root=tmp_path)

    # 1) bash 失败：短 stdout_tail + 14k stderr_tail + returncode=1 + ok=False 必须完整落盘且元数据不伪装成功
    bash_out = {
        "ok": True,
        "result": {
            "ok": False,
            "cwd": str(ep),
            "returncode": 1,
            "duration_s": 1.2,
            "stdout_tail": "starting task...\n",
            "stderr_tail": ("E" * 14_000) + "\nFATAL_ROOT_CAUSE_42\n",
            "truncated": False,
        },
    }
    slim_bash = tools_mod.spill_tool_outcome(
        bash_out, call_id="b1", tool_name="bash", spill_dir=ep, max_inline_chars=4_000, turn_id="t1"
    )
    assert slim_bash["result"]["returncode"] == 1
    assert slim_bash["result"]["command_ok"] is False
    disk_bash = (ep / slim_bash["result"]["spill_path"]).read_text(encoding="utf-8")
    assert '"ok": false' in disk_bash.splitlines()[0]
    r_bash = tools_mod.execute_tool("read_artifact", {"path": slim_bash["result"]["spill_path"], "query": "FATAL_ROOT_CAUSE_42"}, ctx)
    assert r_bash["ok"] and "FATAL_ROOT_CAUSE_42" in r_bash["result"]["text"]

    # 2) browser 短 text + 80 张 images 结构化列表：完整落盘并可被 query 检索
    asset_out = {
        "ok": True,
        "result": {
            "url": "https://example.com",
            "text": "Gallery",
            "images": [{"url": f"https://cdn.example.com/img_{i}.png", "alt": "x" * 200} for i in range(80)],
        },
    }
    slim_asset = tools_mod.spill_tool_outcome(
        asset_out, call_id="b2", tool_name="browser", spill_dir=ep, max_inline_chars=4_000, turn_id="t1"
    )
    r_img = tools_mod.execute_tool("read_artifact", {"path": slim_asset["result"]["spill_path"], "query": "img_79.png"}, ctx)
    assert r_img["ok"] and "img_79.png" in r_img["result"]["text"]

    # 3) P2-3：关键词恰好跨越 1,000 字符边界（pos 995..1017），断行应在前面空格处切分不劈断关键词
    boundary_text = ("word " * 199) + "CROSS_BOUNDARY_KEY_999 " + ("tail " * 1500)
    slim_kw = tools_mod.spill_tool_outcome(
        {"ok": True, "result": {"path": "x.txt", "text": boundary_text}},
        call_id="b3",
        tool_name="read_artifact",
        spill_dir=ep,
        max_inline_chars=4_000,
        turn_id="t1",
    )
    r_kw = tools_mod.execute_tool("read_artifact", {"path": slim_kw["result"]["spill_path"], "query": "CROSS_BOUNDARY_KEY_999"}, ctx)
    assert r_kw["ok"] and "CROSS_BOUNDARY_KEY_999" in r_kw["result"]["text"]


def test_parallel_single_runnable_and_human_tail_respect_batch_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """二轮 P2-1：并行批 len(runnable)==1 与 human_tail 两个分支均严守单步 MAX_BATCH_TOOL_CHARS。"""
    root = make_agent_root(tmp_path / "repo", ROOT_URL)
    ep = root / "data" / "episodes" / "2026-12-05-b"
    ep.mkdir(parents=True)
    _write_compact(root, {"models": {"gemini-4-neon": {"window": 1048576, "reliable_ratio": 1.0}}})

    # 场景 1：len(runnable)==1（[read_artifact(42k), web_fetch(dup), web_fetch(42k)]）
    def fake_exec1(name: str, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        if name == "read_artifact":
            return {"ok": True, "result": {"path": str(ep / "a.txt"), "text": "R" * 42_000}}
        if args.get("url") == "https://a.test":
            return {"ok": True, "result": {"url": "https://a.test", "text": "short"}}
        return {"ok": True, "result": {"url": "https://b.test", "text": "B" * 42_000}}

    patch_execute(monkeypatch, fake_exec1)
    st1 = {"i": 0}

    def fake_chat1(msgs, tools=None, **kw):
        st1["i"] += 1
        if st1["i"] == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c0", "type": "function", "function": {"name": "web_fetch", "arguments": '{"url":"https://a.test"}'}},
                ],
            }
        if st1["i"] == 2:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "read_artifact", "arguments": '{"path":"a.txt"}'}},
                    {"id": "c2", "type": "function", "function": {"name": "web_fetch", "arguments": '{"url":"https://a.test"}'}},
                    {"id": "c3", "type": "function", "function": {"name": "web_fetch", "arguments": '{"url":"https://b.test"}'}},
                ],
            }
        return {"role": "assistant", "content": "done"}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat1)
    convo1: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    llm_mod.run_tool_loop(
        convo1,
        ctx=ToolContext(scope="creative", episode_dir=ep, root=root, session_id="p1"),
        config=CFG_1M,
        control=build_control(convo1),
    )
    s1 = sum(len(str(m.get("content") or "")) for m in convo1 if m.get("role") == "tool" and m.get("tool_call_id") in {"c1", "c2", "c3"})
    assert s1 <= llm_mod.MAX_BATCH_TOOL_CHARS, f"single-runnable bypass: {s1}"

    # 场景 2：human_tail（[web_fetch(35k), web_fetch(35k), crawl(human_approved, 35k)]）
    def fake_exec2(name: str, args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        return {"ok": True, "result": {"url": args.get("url", "https://c.test"), "text": "C" * 35_000}}

    patch_execute(monkeypatch, fake_exec2)
    st2 = {"i": 0}

    def fake_chat2(msgs, tools=None, **kw):
        st2["i"] += 1
        if st2["i"] == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "h1", "type": "function", "function": {"name": "web_fetch", "arguments": '{"url":"https://1.test"}'}},
                    {"id": "h2", "type": "function", "function": {"name": "web_fetch", "arguments": '{"url":"https://2.test"}'}},
                    {"id": "h3", "type": "function", "function": {"name": "crawl", "arguments": '{"url":"https://3.test"}'}},
                ],
            }
        return {"role": "assistant", "content": "done"}

    monkeypatch.setattr(llm_mod, "chat_complete", fake_chat2)
    convo2: list[dict[str, Any]] = [{"role": "user", "content": "go2"}]
    ctrl2 = build_control(convo2)
    ctrl2.review = lambda name, args: llm_mod.Decision(
        ok=True, provenance="human" if name == "crawl" else "auto"
    )
    llm_mod.run_tool_loop(
        convo2,
        ctx=ToolContext(scope="creative", episode_dir=ep, root=root, session_id="p2"),
        config=CFG_1M,
        control=ctrl2,
    )
    h_msgs = {m["tool_call_id"]: m for m in convo2 if m.get("role") == "tool" and m.get("tool_call_id") in {"h1", "h2", "h3"}}
    s2 = sum(len(str(m.get("content") or "")) for m in h_msgs.values())
    assert s2 <= llm_mod.MAX_BATCH_TOOL_CHARS, f"human_tail bypass: {s2}"
    assert json.loads(h_msgs["h3"]["content"])["result"].get("spilled") is True
