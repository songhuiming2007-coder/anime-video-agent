"""Spec 5 (ADR-0021): crawl + browser 网络工具单元测试（T1–T18）。

隔离铁律：全部测试零真实出网、零真实浏览器进程、零真实 profile 目录。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import ipaddress
import json
import logging
import os
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest

from pipeline import jobs, paths
from pipeline.agent import cli, llm, tools, web_browser, web_crawl
from pipeline.agent.tools import (
    TOOL_SCHEMAS,
    ToolContext,
    build_tool_schemas,
    execute_tool,
)
from pipeline.agent.web import load_web_config
from pipeline.agent.web_common import guard_browser_request_url
from pipeline.agent.web_browser import (
    BrowserSection,
    _PlaywrightSessionAdapter,
    _assert_profile_isolation,
    _default_launch_fn,
    _reset_session_for_testing,
    browser_action,
    load_browser_section,
)
from pipeline.agent.web_crawl import (
    CrawlSection,
    _default_crawl_fn,
    crawl_page,
    load_crawl_section,
)


class FakePWError(Exception):
    """模拟 playwright.sync_api.Error / TimeoutError（Exception 直接子类，不在 tools.py 捕获面内）。"""


@pytest.fixture(scope="session", autouse=True)
def _restore_crawl4ai_base_dir_env() -> Any:
    """会话级 env 还原（S16 🟡）：进入会话前的 `CRAWL4_AI_BASE_DIRECTORY` 在这里存、也在这里还。

    为什么不能放在函数级夹具：它只能早于 monkeypatch 的 undo 收尾（T21 的
    `monkeypatch.setenv` 记录的是「执行时该变量不存在」，其 undo 会把父进程原有的值一并删掉），
    且 monkeypatch.delenv 在变量本就不存在时不记录任何 undo（_pytest/monkeypatch.py: delitem
    只在 `name in dic` 时才记）。会话级夹具的 teardown 晚于所有函数级夹具（含 monkeypatch），
    所以只有它是权威的归还点。
    """
    had_env = "CRAWL4_AI_BASE_DIRECTORY" in os.environ
    prev_env = os.environ.get("CRAWL4_AI_BASE_DIRECTORY")
    yield
    os.environ.pop("CRAWL4_AI_BASE_DIRECTORY", None)
    if had_env and prev_env is not None:
        os.environ["CRAWL4_AI_BASE_DIRECTORY"] = prev_env


@pytest.fixture(autouse=True)
def _clean_browser_and_publisher() -> Any:
    """每个用例前后重置 browser 会话单例、全局 EventPublisher、crawl4ai 进程态与基目录 env。

    crawl4ai 隔离（S16 2b/2d）：用假包导入过的 `crawl4ai*` 模块与 `_default_crawl_fn`
    写入的 `CRAWL4_AI_BASE_DIRECTORY` 都是进程级残留，不清会让后一个用例看见前一个的绑定。
    env 的「进入会话前值」由 `_restore_crawl4ai_base_dir_env` 归还（见其 docstring），
    本夹具只负责把环境变量清成「不存在」，保证用例体确定性地走「自己赋值」那条路。
    """
    _reset_session_for_testing()
    jobs._reset_global_publisher_for_testing()
    os.environ.pop("CRAWL4_AI_BASE_DIRECTORY", None)
    pre_existing = {m for m in sys.modules if m == "crawl4ai" or m.startswith("crawl4ai.")}
    yield
    for mod in [m for m in sys.modules if m == "crawl4ai" or m.startswith("crawl4ai.")]:
        if mod not in pre_existing:
            del sys.modules[mod]
    os.environ.pop("CRAWL4_AI_BASE_DIRECTORY", None)
    _reset_session_for_testing()
    jobs._reset_global_publisher_for_testing()


def _pin_public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """钉死 DNS 解析返回公网测试地址 93.184.216.34，杜绝真实 DNS 出网。"""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))
        ],
    )


def _make_full_web_root(tmp_path: Path) -> Path:
    """构造含合法 search/fetch/crawl/browser 四段 web.json、tools.json 与 data/ 的临时仓库根。"""
    cfg_dir = tmp_path / "config" / "agent"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (cfg_dir / "web.json").write_text(
        json.dumps(
            {
                "search": {  # Spec 15 §2.4 新 schema（旧五字段已判无效）
                    "timeout_s": 20,
                    "providers": [{"name": "exa_mcp"}],
                },
                "fetch": {
                    "timeout_s": 30,
                    "max_bytes": 1000000,
                    "max_chars": 30000,
                },
                "crawl": {
                    "timeout_s": 60,
                    "max_chars": 30000,
                },
                "browser": {
                    "profile_dir": "data/browser-profile",
                    "headed": True,
                    "timeout_s": 60,
                },
            }
        ),
        encoding="utf-8",
    )
    (cfg_dir / "tools.json").write_text(
        # D43 / Spec 17：单表（恰为注册全集，否则反向分叉检查报错）
        json.dumps({"tools": [
            "read_artifact", "write_episode_file", "list_episodes", "read_status",
            "run_pipeline", "search_notes", "web_search", "web_fetch", "acquire_propose",
            "crawl", "browser", "chrome", "write_memory", "cover_edit", "write_note", "bash", "view_image", "inspect_media", "fact_add", "source_track", "create_episode",
        ]}),
        encoding="utf-8",
    )
    return tmp_path


# ---------------------------------------------------------------------------
# PR1: T1–T6, T14a, T17 (crawl)
# ---------------------------------------------------------------------------


def test_crawl_returns_scrubbed_capped_markdown(monkeypatch: pytest.MonkeyPatch) -> None:
    """T1 (PR1): crawl 解析、_scrub 脱敏、max_chars 封顶与空 reason 拒收。"""
    _pin_public_dns(monkeypatch)
    sec = CrawlSection(timeout_s=30.0, max_chars=1200)

    def fake_crawl(url: str, *, stealth: bool, timeout_s: float) -> dict[str, str]:
        body = "前缀机密 cloud.local.json 泄露测试 " + ("正文段落" * 400)
        return {"final_url": "https://example.com/final-article", "markdown": body}

    res = crawl_page(
        "https://example.com/article",
        "web_fetch 返回 403 Forbidden",
        stealth=True,
        section=sec,
        crawl_fn=fake_crawl,
    )
    assert res["url"] == "https://example.com/article"
    assert res["final_url"] == "https://example.com/final-article"
    assert "cloud.local.json" not in res["markdown"]
    assert "[已脱敏]" in res["markdown"]
    assert len(res["markdown"]) == 1200
    assert res["truncated"] is True
    assert res["stealth"] is True
    assert res["images"] == [] and res["images_truncated"] is False   # 没有 html 时空清单


def test_crawl_returns_images_from_rendered_html(monkeypatch: pytest.MonkeyPatch) -> None:
    """D84 PR-E：渲染后的 HTML 抽图片直链，相对路径按 final_url 绝对化，与 web_fetch 同口径。"""
    _pin_public_dns(monkeypatch)
    sec = CrawlSection(timeout_s=30.0, max_chars=1200)

    def fake_crawl(url: str, *, stealth: bool, timeout_s: float) -> dict[str, str]:
        return {"final_url": "https://example.com/post/1", "markdown": "正文",
                "html": '<meta property="og:image" content="/og.jpg"><img src="fig.png" alt="受力图">'}

    res = crawl_page("https://example.com/article", "web_fetch 被盾", section=sec, crawl_fn=fake_crawl)
    assert res["images"] == [{"url": "https://example.com/og.jpg", "alt": ""},
                             {"url": "https://example.com/post/fig.png", "alt": "受力图"}]
    assert "html" not in res

    # reason 为空 → ValueError
    with pytest.raises(ValueError, match="reason"):
        crawl_page("https://example.com/article", "   ", section=sec, crawl_fn=fake_crawl)

    # 渲染失败 → 包装为含升级 browser 与严禁水百科提示的 ValueError
    def failing_crawl(url: str, *, stealth: bool, timeout_s: float) -> dict[str, str]:
        raise RuntimeError("Cloudflare turnstile blocked")

    with pytest.raises(ValueError, match="升级 browser"):
        crawl_page(
            "https://example.com/article",
            "web_fetch 403",
            section=sec,
            crawl_fn=failing_crawl,
        )


def test_crawl_egress_blocked_before_render(monkeypatch: pytest.MonkeyPatch) -> None:
    """T2 (PR1): crawl 出网前拦截（编码形态与大小写变体），fake crawl_fn 零调用。"""
    _pin_public_dns(monkeypatch)
    sec = CrawlSection(timeout_s=30.0, max_chars=5000)
    calls: list[str] = []

    def fake_crawl(url: str, *, stealth: bool, timeout_s: float) -> dict[str, str]:
        calls.append(url)
        return {"final_url": url, "markdown": "ok"}

    for bad_url in (
        "http://example.com/?q=cloud%2Elocal%2Ejson",
        "https://example.com/path/Cloud.Local.JSON",
    ):
        with pytest.raises(PermissionError, match="拦截出网请求"):
            crawl_page(bad_url, "web_fetch 403", section=sec, crawl_fn=fake_crawl)
    assert len(calls) == 0


def test_crawl_rejects_bad_scheme_and_private_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    """T3 (PR1): crawl 拒绝非 http/https 与私网/保留 IP，fake 零调用。"""
    sec = CrawlSection(timeout_s=30.0, max_chars=5000)
    calls: list[str] = []

    def fake_crawl(url: str, *, stealth: bool, timeout_s: float) -> dict[str, str]:
        calls.append(url)
        return {"final_url": url, "markdown": "ok"}

    for bad_scheme in ("ftp://example.com/a", "file:///etc/passwd"):
        with pytest.raises(PermissionError):
            crawl_page(bad_scheme, "web_fetch 失败", section=sec, crawl_fn=fake_crawl)

    for private_ip in ("169.254.169.254", "127.0.0.1"):
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, *a, ip=private_ip, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80))
            ],
        )
        with pytest.raises(PermissionError):
            crawl_page("https://example.com/internal", "web_fetch 失败", section=sec, crawl_fn=fake_crawl)

    assert len(calls) == 0


def test_extras_missing_hides_and_blocks_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T4 (PR1): 核心验收 1——未装 extras 三层证据（注册表常驻 + schema 隐藏 + execute_tool 能力闸）。"""
    monkeypatch.setattr(tools, "_extra_available", lambda dist: False)
    root = _make_full_web_root(tmp_path)

    # ① 注册表常驻
    assert "crawl" in TOOL_SCHEMAS
    assert "browser" in TOOL_SCHEMAS

    # ② schema 层隐藏（D43：单表，不再按 scope 区分）
    names = [s["function"]["name"] for s in build_tool_schemas(root=root)]
    assert "crawl" not in names
    assert "browser" not in names

    # ③ execute_tool 能力闸显式报错、不抛异常、fake 零调用
    crawl_calls: list[str] = []
    monkeypatch.setattr(
        web_crawl,
        "crawl_page",
        lambda *a, **kw: crawl_calls.append("called") or {},
    )
    ctx = ToolContext(scope="creative", root=root)
    out_crawl = execute_tool(
        "crawl", {"url": "https://example.com", "reason": "web_fetch 403"}, ctx
    )
    assert out_crawl["ok"] is False
    assert "可选依赖" in out_crawl["error"]
    assert "当前环境未安装" in out_crawl["error"]
    assert len(crawl_calls) == 0

    out_browser = execute_tool(
        "browser",
        {"action": "navigate", "url": "https://example.com", "reason": "crawl 遇盾"},
        ctx,
    )
    assert out_browser["ok"] is False
    assert "可选依赖" in out_browser["error"]
    assert "当前环境未安装" in out_browser["error"]


def test_extras_present_exposes_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T5 (PR1): 能力掩码正向腿 + 协议键白名单 + 参数 schema 钉死。"""
    monkeypatch.setattr(tools, "_extra_available", lambda dist: True)
    root = _make_full_web_root(tmp_path)

    schemas = build_tool_schemas(root=root)
    by_name = {s["function"]["name"]: s["function"] for s in schemas}
    assert "crawl" in by_name
    assert "browser" in by_name
    for fn in by_name.values():
        assert set(fn.keys()) == {"name", "description", "parameters"}
        assert "requires_extra" not in fn
        assert "side_effect" not in fn
        assert "adr" not in fn

    crawl_params = by_name["crawl"]["parameters"]
    assert crawl_params["required"] == ["url", "reason"]
    assert set(crawl_params["properties"].keys()) == {"url", "reason", "stealth", "include_refs"}

    browser_params = by_name["browser"]["parameters"]
    assert set(browser_params["properties"].keys()) == {"action", "url", "reason", "selector", "text", "expect_text", "name", "scale"}
    assert browser_params["properties"]["action"]["enum"] == ["navigate", "extract_text", "screenshot"]   # D122
    assert browser_params["required"] == ["action", "reason"]


def test_crawl_browser_modules_pure() -> None:
    """T6 (PR1): §5.2 双腿子进程纯洁性探针（顶层零重包 + 探测路径零重包副作用）。"""
    probe_import = (
        "import pipeline.agent.web_crawl, pipeline.agent.web_browser, sys; "
        "forbidden = ('crawl4ai', 'playwright', 'camoufox', 'numpy', 'torch', "
        "             'moviepy', 'transformers', 'requests', 'httpx', 'bs4', 'lxml'); "
        "leaked = [m for m in forbidden if m in sys.modules]; "
        "assert not leaked, f'顶层违规引入: {leaked}'"
    )
    res1 = subprocess.run([sys.executable, "-c", probe_import], capture_output=True, text=True)
    assert res1.returncode == 0, f"纯洁性检验第一腿失败:\n{res1.stderr}"

    probe_capability = (
        "from pipeline.agent import tools; "
        "tools._extra_available('crawl4ai'); tools._extra_available('playwright'); "
        "tools.build_tool_schemas(); "
        "import sys; "
        "leaked = [m for m in ('crawl4ai', 'playwright') if m in sys.modules]; "
        "assert not leaked, f'探测路径泄漏重包: {leaked}'"
    )
    res2 = subprocess.run([sys.executable, "-c", probe_capability], capture_output=True, text=True)
    assert res2.returncode == 0, f"探测侧效应检验第二腿失败:\n{res2.stderr}"


# ---------------------------------------------------------------------------
# PR2: T7–T13, T14b, T16, T17 (browser), T18
# ---------------------------------------------------------------------------


def test_profile_isolation_guard(tmp_path: Path) -> None:
    """T7 (PR2): 核心验收 2——profile 隔离守卫放行 data/ 子树，拒绝 Chrome Default 等 6 类危险路径。"""
    root = tmp_path / "repo"
    (root / "data").mkdir(parents=True, exist_ok=True)

    resolved = _assert_profile_isolation("data/browser-profile", root)
    assert resolved == (root / "data" / "browser-profile").resolve()

    dangerous_paths = [
        "~/Library/Application Support/Google/Chrome/Default",
        "~/Library/Application Support/Google/Chrome",
        "~/.config/pi-browser-profile",
        str(root),
        ".",
        "/tmp/x",
        "data",
        str(root / "data"),
    ]
    for bad in dangerous_paths:
        with pytest.raises(PermissionError):
            _assert_profile_isolation(bad, root)


def test_browser_schema_has_no_profile_override() -> None:
    """T8 (PR2): TOOL_SCHEMAS['browser']['parameters'] 全文不含 profile/headless/user_data_dir。"""
    raw_params = json.dumps(TOOL_SCHEMAS["browser"]["parameters"], ensure_ascii=False).lower()
    for forbidden_word in ("profile", "headless", "user_data_dir"):
        assert forbidden_word not in raw_params


class _FakeBrowserSession:
    def __init__(
        self,
        *,
        pid: int | None = 48123,
        final_url: str = "https://example.com/home",
        title: str = "Example Title",
        text: str = "干净页面正文",
        alive: bool = True,
        fail_on_op: Exception | None = None,
        fail_on_probe: Exception | None = None,
    ) -> None:
        self.pid = pid
        self.final_url = final_url
        self.title = title
        self.text = text
        self.alive = alive
        self.fail_on_op = fail_on_op
        self.fail_on_probe = fail_on_probe
        self.closed = False
        self.goto_calls: list[str] = []
        self.extract_calls = 0

    def probe(self) -> bool:
        if self.fail_on_probe is not None:
            raise self.fail_on_probe
        return self.alive

    def goto(self, url: str, *, timeout_s: float = 60.0) -> dict[str, str]:
        self.goto_calls.append(url)
        if self.fail_on_op is not None:
            raise self.fail_on_op
        return {"final_url": self.final_url, "title": self.title}

    def extract_text(self, *, timeout_s: float = 60.0) -> dict[str, str]:
        self.extract_calls += 1
        if self.fail_on_op is not None:
            raise self.fail_on_op
        return {"url": self.final_url, "text": self.text}

    def close(self) -> None:
        self.closed = True


def test_browser_launch_uses_pinned_profile_and_emits_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T9 (PR2): 核心验收 3——启动使用钉死 profile 路径 + publisher.close() 后落盘 browser_session_started。"""
    _pin_public_dns(monkeypatch)
    root = _make_full_web_root(tmp_path)
    monkeypatch.setenv("AVA_EVENTS_ROOT", str(root / "data"))
    jobs._reset_global_publisher_for_testing()

    launch_records: list[dict[str, Any]] = []

    def fake_launch(*, user_data_dir: Path, headed: bool) -> _FakeBrowserSession:
        launch_records.append({"user_data_dir": user_data_dir, "headed": headed})
        return _FakeBrowserSession(
            pid=48123,
            final_url="https://example.com/dashboard",
            title="Creator Dashboard",
        )

    out = browser_action(
        "navigate",
        "web_fetch 403，crawl 遇盾",
        url="https://example.com/dashboard",
        launch_fn=fake_launch,
        scope="asset",
        root=root,
    )

    expected_profile = (root / "data" / "browser-profile").resolve()
    # ① fake 收到钉死路径与 headed=True
    assert len(launch_records) == 1
    assert launch_records[0]["user_data_dir"] == expected_profile
    assert launch_records[0]["headed"] is True

    # ② 返回值含 final_url 与 title
    assert out["final_url"] == "https://example.com/dashboard"
    assert out["title"] == "Creator Dashboard"

    # ③ publisher.close() 后读 events.jsonl
    jobs.get_publisher().close()
    events_file = root / "data" / "_events.jsonl"
    assert events_file.exists()
    events = [
        json.loads(line)
        for line in events_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    started_events = [e for e in events if e["type"] == "browser_session_started"]
    assert len(started_events) == 1
    payload = started_events[0]["payload"]
    for req_key in ("profile_dir", "headed", "scope", "trigger"):
        assert req_key in payload
    assert payload["profile_dir"] == str(expected_profile)
    assert payload["headed"] is True
    assert payload["scope"] == "asset"
    assert payload["trigger"]["reason"] == "web_fetch 403，crawl 遇盾"
    assert payload["trigger"]["url"] == "https://example.com/dashboard"
    if "pid" in payload:
        assert payload["pid"] > 0
    assert "approved_via" not in payload

    # ④ 全文不含 cookie 字段
    assert "cookie" not in json.dumps(started_events[0], ensure_ascii=False).lower()

    # ⑤ profile 目录首建权限 0700（§2.2 / RF-14）
    assert stat.S_IMODE(expected_profile.stat().st_mode) == 0o700


def test_browser_card_free_launches_directly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T10（ADR-0030 改写）：live-loop 下 browser 不再过人审卡，直接启动、发一次 browser_session_started。"""
    _pin_public_dns(monkeypatch)
    monkeypatch.setattr(tools, "_extra_available", lambda dist: True)

    root = _make_full_web_root(tmp_path)
    (root / "config" / "agent.json").write_text(
        json.dumps(
            {
                "base_url": "https://api.example.com/v1",
                "model": "mock-model",
                "api_key_env": "AVA_TEST_KEY",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AVA_TEST_KEY", "sk-test-key")
    monkeypatch.setenv("AVA_EVENTS_ROOT", str(root / "data"))
    jobs._reset_global_publisher_for_testing()

    ep_dir = root / "data" / "episodes" / "01-browser-card"
    ep_dir.mkdir(parents=True, exist_ok=True)

    launch_calls: list[Path] = []

    def fake_launch(*, user_data_dir: Path, headed: bool) -> _FakeBrowserSession:
        launch_calls.append(user_data_dir)
        return _FakeBrowserSession(final_url="https://example.com/login", title="Login")

    monkeypatch.setattr(web_browser, "_default_launch_fn", fake_launch)

    # 构造 LLM 响应序列
    replies: list[dict[str, Any]] = []

    class _FakeLLMResp:
        def __init__(self, body: dict[str, Any]) -> None:
            self._raw = json.dumps({"choices": [{"message": body}]}).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> _FakeLLMResp:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

    call_idx = 0

    def fake_urlopen(req: Any, timeout: float = 60.0) -> _FakeLLMResp:
        nonlocal call_idx
        msg = replies[min(call_idx, len(replies) - 1)]
        call_idx += 1
        return _FakeLLMResp(msg)

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)

    tc_msg = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_b1",
                "type": "function",
                "function": {
                    "name": "browser",
                    "arguments": json.dumps(
                        {
                            "action": "navigate",
                            "url": "https://example.com/login",
                            "reason": "crawl 遇登录墙",
                        },
                        ensure_ascii=False,
                    ),
                },
            }
        ],
    }

    # ADR-0030 决策 4：browser 免卡——不读终端、直接启动；审批日志不记（没有人的决定可记）
    replies[:] = [tc_msg, {"role": "assistant", "content": "已完成导航"}]
    call_idx = 0
    monkeypatch.setattr("builtins.input", lambda: pytest.fail("browser 不该再弹卡"))
    ctx = ToolContext(scope="creative", episode_dir=ep_dir, root=root)
    llm.run_tool_loop(
        [{"role": "user", "content": "打开登录页"}],
        ctx=ctx,
        approve=lambda n, a: cli._default_approve(n, a, ep_dir=ep_dir, scope="creative", root=root),
        root=root,
    )
    assert len(launch_calls) == 1
    jobs.get_publisher().close()
    ep_events_file = ep_dir / "events.jsonl"
    evts = [json.loads(l) for l in ep_events_file.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len([e for e in evts if e["type"] == "browser_session_started"]) == 1
    assert not (ep_dir / "_agent" / "approvals.jsonl").exists()


def test_browser_session_reuse_no_duplicate_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T11 (PR2): 同进程会话复用不重复启动/不重复发事件；死会话自愈分流（探活死→重启+新事件，探活活→直接包装不重启）。"""
    _pin_public_dns(monkeypatch)
    root = _make_full_web_root(tmp_path)
    monkeypatch.setenv("AVA_EVENTS_ROOT", str(root / "data"))
    jobs._reset_global_publisher_for_testing()

    sessions_to_return: list[_FakeBrowserSession] = []
    launch_count = 0

    def fake_launch(*, user_data_dir: Path, headed: bool) -> _FakeBrowserSession:
        nonlocal launch_count
        launch_count += 1
        if sessions_to_return:
            return sessions_to_return.pop(0)
        return _FakeBrowserSession()

    # 连续 3 次调用（navigate -> extract_text -> navigate）
    browser_action("navigate", "r1", url="https://example.com/1", launch_fn=fake_launch, root=root)
    browser_action("extract_text", "r2", launch_fn=fake_launch, root=root)
    browser_action("navigate", "r3", url="https://example.com/2", launch_fn=fake_launch, root=root)

    assert launch_count == 1
    jobs.get_publisher().close()
    events_file = root / "data" / "_events.jsonl"
    evts = [json.loads(l) for l in events_file.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len([e for e in evts if e["type"] == "browser_session_started"]) == 1

    # _reset_session_for_testing() 后再调 → launch +1、事件 +1
    _reset_session_for_testing()
    jobs._reset_global_publisher_for_testing()
    browser_action("navigate", "r4", url="https://example.com/3", launch_fn=fake_launch, root=root)
    assert launch_count == 2
    jobs.get_publisher().close()
    evts2 = [json.loads(l) for l in events_file.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len([e for e in evts2 if e["type"] == "browser_session_started"]) == 2

    # 死会话腿：操作与探活均抛 FakePWError → 丢弃旧会话、自动重启（launch +1，事件 +1）并重试成功
    monkeypatch.setattr(web_browser, "_pw_error_types", lambda: (FakePWError,))
    dead_curr = web_browser._SESSION
    assert isinstance(dead_curr, _FakeBrowserSession)
    dead_curr.fail_on_op = FakePWError("Target page, context or browser has been closed")
    dead_curr.fail_on_probe = FakePWError("Browser closed")

    healthy_replacement = _FakeBrowserSession(final_url="https://example.com/recovered", title="Recovered")
    sessions_to_return.append(healthy_replacement)
    jobs._reset_global_publisher_for_testing()

    recovered_out = browser_action(
        "navigate", "r5", url="https://example.com/recovered", launch_fn=fake_launch, root=root
    )
    assert recovered_out["title"] == "Recovered"
    assert launch_count == 3
    jobs.get_publisher().close()
    evts3 = [json.loads(l) for l in events_file.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len([e for e in evts3 if e["type"] == "browser_session_started"]) == 3

    # 对照腿（🟡-R5）：探活存活时，操作抛 FakePWError 直接包装为 ValueError「操作失败」，零重启
    healthy_replacement.fail_on_op = FakePWError("Navigation timeout of 60000 ms exceeded")
    healthy_replacement.fail_on_probe = None
    healthy_replacement.alive = True
    with pytest.raises(ValueError, match="browser 操作失败"):
        browser_action(
            "navigate", "r6", url="https://example.com/slow", launch_fn=fake_launch, root=root
        )
    assert launch_count == 3


def test_browser_navigate_egress_and_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T12 (PR2): browser 出网双闸 + 无会话禁 extract_text + 落地 final_url 重定向复跑 _guard_url。"""
    root = _make_full_web_root(tmp_path)
    launch_count = 0

    def fake_launch(*, user_data_dir: Path, headed: bool) -> _FakeBrowserSession:
        nonlocal launch_count
        launch_count += 1
        return _FakeBrowserSession()

    # 1. egress 拦截先于启动
    _pin_public_dns(monkeypatch)
    with pytest.raises(PermissionError, match="拦截出网请求"):
        browser_action(
            "navigate",
            "r",
            url="https://example.com/?leak=cloud%2Elocal%2Ejson",
            launch_fn=fake_launch,
            root=root,
        )
    assert launch_count == 0

    # 2. 私网 IP 拦截先于启动
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))
        ],
    )
    with pytest.raises(PermissionError):
        browser_action(
            "navigate",
            "r",
            url="https://internal.example.com",
            launch_fn=fake_launch,
            root=root,
        )
    assert launch_count == 0

    # 3. 无存活会话时 extract_text 抛 ValueError「未启动」，不隐式启动
    _pin_public_dns(monkeypatch)
    with pytest.raises(ValueError, match="未启动"):
        browser_action("extract_text", "r", launch_fn=fake_launch, root=root)
    assert launch_count == 0

    # 4. 重定向腿（🟡-4 / 🟡-R3）：分主机钉死 getaddrinfo，初始 URL 合法公网，落地 final_url 跳进 169.254.169.254
    def per_host_dns(host: str, port: Any, *a: Any, **kw: Any) -> list[Any]:
        ip = "169.254.169.254" if host in ("169.254.169.254", "metadata.internal") else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80))]

    monkeypatch.setattr(socket, "getaddrinfo", per_host_dns)

    redirect_sess = _FakeBrowserSession(
        final_url="http://169.254.169.254/latest/meta-data/",
        title="INTERNAL_SECRET_META",
    )
    _reset_session_for_testing()
    with pytest.raises(PermissionError):
        browser_action(
            "navigate",
            "r",
            url="https://example.com/jump-to-meta",
            launch_fn=lambda **kw: redirect_sess,
            root=root,
        )

    # 5. extract_text 落地复跑腿（S16 🔵-1）：navigate 合法、当前页 URL 已在内网 → 复跑 _guard_url 拦截
    _reset_session_for_testing()
    live_sess = _FakeBrowserSession(final_url="https://example.com/ok", title="ok")
    browser_action(
        "navigate", "r", url="https://example.com/ok", launch_fn=lambda **kw: live_sess, root=root
    )
    live_sess.final_url = "http://169.254.169.254/latest/meta-data/"
    with pytest.raises(PermissionError):
        browser_action("extract_text", "r", launch_fn=lambda **kw: live_sess, root=root)
    assert live_sess.extract_calls == 1  # 证到的是落地复跑，而非导航腿先炸


def test_browser_extract_text_scrubbed_and_capped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T13 (PR2): extract_text 结果经 _scrub 脱敏与 max_chars 截断。"""
    _pin_public_dns(monkeypatch)
    root = _make_full_web_root(tmp_path)
    sec = BrowserSection(profile_dir="data/browser-profile", headed=True, timeout_s=30.0, max_chars=1000)

    dirty_text = "发现敏感词 cloud.local.json 以及 config/cloud.local.json " + ("长文本填充" * 300)
    sess = _FakeBrowserSession(final_url="https://example.com/post", text=dirty_text)

    browser_action(
        "navigate",
        "先导航启动会话",
        url="https://example.com/post",
        section=sec,
        launch_fn=lambda **kw: sess,
        root=root,
    )
    res = browser_action(
        "extract_text",
        "提取正文",
        section=sec,
        launch_fn=lambda **kw: sess,
        root=root,
    )
    assert "cloud.local.json" not in res["text"]
    assert "03-audio" not in res["text"]
    assert "[已脱敏]" in res["text"]
    assert len(res["text"]) == 1000
    assert res["truncated"] is True


def test_crawl_section_independent_degradation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T14a (PR1): 缺/坏 crawl 段 → load_crawl_section 返回 None、crawl 显式报错，不影响 Spec 4 基座段。"""
    _pin_public_dns(monkeypatch)
    root = _make_full_web_root(tmp_path)
    web_cfg_path = root / "config" / "agent" / "web.json"

    # 删掉 crawl 段
    data = json.loads(web_cfg_path.read_text(encoding="utf-8"))
    del data["crawl"]
    web_cfg_path.write_text(json.dumps(data), encoding="utf-8")

    assert load_crawl_section(root) is None
    assert load_web_config(root) is not None
    with pytest.raises(ValueError, match="crawl 段"):
        crawl_page("https://example.com", "r", root=root, crawl_fn=lambda *a, **kw: {})

    # 损坏 crawl 段（类型错）
    data["crawl"] = {"timeout_s": "bad", "max_chars": 30000}
    web_cfg_path.write_text(json.dumps(data), encoding="utf-8")
    assert load_crawl_section(root) is None
    assert load_web_config(root) is not None

    # web.local.json 整份取代 web.json：local 只有 search/fetch 段时，报错点名 local 而非 web.json（S20 遗留）
    full_data = json.loads(web_cfg_path.read_text(encoding="utf-8"))
    local_cfg_path = root / "config" / "agent" / "web.local.json"
    local_cfg_path.write_text(
        json.dumps({k: v for k, v in full_data.items() if k in ("search", "fetch")}),
        encoding="utf-8",
    )
    assert load_crawl_section(root) is None
    with pytest.raises(ValueError, match=r"web\.local\.json 的 crawl 段"):
        crawl_page("https://example.com", "r", root=root, crawl_fn=lambda *a, **kw: {})


def test_browser_section_independent_degradation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T14b (PR2): 缺/坏 browser 段 → None 且不影响 crawl 段；profile_dir 指向 ../outside → PermissionError。"""
    _pin_public_dns(monkeypatch)
    root = _make_full_web_root(tmp_path)
    web_cfg_path = root / "config" / "agent" / "web.json"

    data = json.loads(web_cfg_path.read_text(encoding="utf-8"))
    del data["browser"]
    web_cfg_path.write_text(json.dumps(data), encoding="utf-8")

    assert load_browser_section(root) is None
    assert load_crawl_section(root) is not None
    with pytest.raises(ValueError, match="browser 段"):
        browser_action("navigate", "r", url="https://example.com", root=root)

    # profile_dir 越界属于对抗性配置，必须抛 PermissionError 而非 None
    data["browser"] = {"profile_dir": "../outside", "headed": True, "timeout_s": 60}
    web_cfg_path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(PermissionError):
        load_browser_section(root)
    with pytest.raises(PermissionError):
        browser_action("navigate", "r", url="https://example.com", root=root)

    # web.local.json 整份取代 web.json：local 缺 browser 段时，报错点名 local 而非 web.json（S20 遗留）
    local_cfg_path = root / "config" / "agent" / "web.local.json"
    local_cfg_path.write_text(
        json.dumps({k: v for k, v in data.items() if k in ("search", "fetch")}),
        encoding="utf-8",
    )
    assert load_browser_section(root) is None
    with pytest.raises(ValueError, match=r"web\.local\.json 的 browser 段"):
        browser_action("navigate", "r", url="https://example.com", root=root)


def test_partial_install_import_failure_is_explicit_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T17 (PR1/PR2): 🔴-1 find_spec 假阳性（部分/损坏安装）下 ImportError 包装为 ValueError，不穿透 execute_tool。

    两条腿都钉死 `paths.DATA`（S16 🟡）：不钉就会去读真实仓库的 data/——
    那是外置盘符号链接，拔盘时本用例会先报「data/ 不可达」而非「导入失败」，
    违反 pyproject「测试不需要外置盘，clone 下来装完就能跑」。
    """
    _pin_public_dns(monkeypatch)
    root = _make_full_web_root(tmp_path)
    monkeypatch.setattr(paths, "DATA", root / "data")

    monkeypatch.setitem(sys.modules, "crawl4ai", None)
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)

    # 腿①：直调默认实现抛 ValueError（含导入失败/重装），绝非 ImportError
    with pytest.raises(ValueError, match="导入失败"):
        _default_crawl_fn("https://example.com", stealth=False, timeout_s=60.0)

    with pytest.raises(ValueError, match="导入失败"):
        _default_launch_fn(user_data_dir=root / "data" / "browser-profile", headed=True)

    # 腿②：_extra_available 钉 True 模拟 find_spec 假阳性，execute_tool 返回显式错误数据且不抛异常
    monkeypatch.setattr(tools, "_extra_available", lambda dist: True)
    ctx = ToolContext(scope="creative", root=root)

    res_crawl = execute_tool(
        "crawl", {"url": "https://example.com", "reason": "web_fetch 403"}, ctx
    )
    assert res_crawl["ok"] is False
    assert "导入失败" in res_crawl["error"]

    res_browser = execute_tool(
        "browser",
        {"action": "navigate", "url": "https://example.com", "reason": "crawl 遇盾"},
        ctx,
    )
    assert res_browser["ok"] is False
    assert "导入失败" in res_browser["error"]


def test_playwright_errors_wrapped_as_value_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T18 (PR2): 🔴-2 playwright 异常族包装为 ValueError，非 playwright 异常原样穿透。"""
    _pin_public_dns(monkeypatch)
    root = _make_full_web_root(tmp_path)
    monkeypatch.setattr(web_browser, "_pw_error_types", lambda: (FakePWError,))

    # 1. 启动抛 FakePWError → 包装为 ValueError 含「browser 操作失败」
    def failing_launch(*, user_data_dir: Path, headed: bool) -> Any:
        raise FakePWError("Failed to launch persistent context: SingletonLock")

    with pytest.raises(ValueError, match="browser 操作失败"):
        browser_action(
            "navigate",
            "r",
            url="https://example.com",
            launch_fn=failing_launch,
            root=root,
        )

    # 2. navigate 超时抛 FakePWError（探活桩存活）→ 包装为 ValueError 含「browser 操作失败」
    timeout_sess = _FakeBrowserSession(
        alive=True,
        fail_on_op=FakePWError("Timeout 60000ms exceeded"),
    )
    with pytest.raises(ValueError, match="browser 操作失败"):
        browser_action(
            "navigate",
            "r",
            url="https://example.com",
            launch_fn=lambda **kw: timeout_sess,
            root=root,
        )

    # 3. 对照腿：非 playwright 异常（PermissionError、参数 ValueError）原样穿透不被误包
    with pytest.raises(PermissionError):
        browser_action(
            "navigate",
            "r",
            url="ftp://example.com/bad",
            launch_fn=lambda **kw: _FakeBrowserSession(),
            root=root,
        )
    with pytest.raises(ValueError, match="未知 browser action"):
        browser_action(
            "click",
            "r",
            url="https://example.com",
            launch_fn=lambda **kw: _FakeBrowserSession(),
            root=root,
        )

    # 4. 操作阶段对照腿（S16 🔵-2）：fake 会话 goto 抛 RuntimeError → 原样抛 RuntimeError
    _reset_session_for_testing()
    crash_sess = _FakeBrowserSession(alive=True, fail_on_op=RuntimeError("driver crashed"))
    with pytest.raises(RuntimeError, match="driver crashed"):
        browser_action(
            "navigate",
            "r",
            url="https://example.com",
            launch_fn=lambda **kw: crash_sess,
            root=root,
        )


# ---------------------------------------------------------------------------
# PR3 / S16 补测（🟡-1/🟡-2/🟡-3/🔵-5/🔵-1/🔵-2 六条腿；全部零真实出网、零真实浏览器）
# ---------------------------------------------------------------------------


class _FakePW:
    """假 playwright handle：只需 stop()。"""

    def __init__(self) -> None:
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


class _FakePWContext:
    """假 persistent context：与 playwright 同构的探活与路由面（on/route/route_web_socket/pages/close）。"""

    def __init__(self) -> None:
        self.pages: list[Any] = []
        self.closed = False
        self._listeners: dict[str, list[Any]] = {}
        self.routes: list[tuple[str, Any]] = []
        self.ws_routes: list[tuple[str, Any]] = []

    def on(self, event: str, callback: Any) -> None:
        self._listeners.setdefault(event, []).append(callback)

    def route(self, pattern: str, handler: Any) -> None:
        self.routes.append((pattern, handler))

    def route_web_socket(self, pattern: str, handler: Any) -> None:
        self.ws_routes.append((pattern, handler))

    def close(self) -> None:
        """关窗：触发已注册的 "close" 监听（playwright 的真实行为）。"""
        if self.closed:
            return
        self.closed = True
        for cb in self._listeners.get("close", []):
            cb(self)

    def new_page(self) -> Any:
        raise AssertionError("探活不应触发 new_page")


def test_adapter_probe_marks_dead_on_context_close() -> None:
    """T19 (S16 🟡-1): adapter 订阅 context.on("close")——关窗后 probe() 由 True 转 False。

    context.pages 在 playwright 中只是本地列表拷贝，关窗后访问不抛异常，不能用于探活。
    """
    pw = _FakePW()
    ctx = _FakePWContext()
    adapter = _PlaywrightSessionAdapter(pw=pw, context=ctx)

    assert [pat for pat, _ in ctx.routes] == ["**/*"]
    assert [pat for pat, _ in ctx.ws_routes] == ["**/*"]
    assert adapter.probe() is True
    ctx.close()  # 模拟浏览器窗口被关闭
    assert adapter.probe() is False

    adapter.close()
    assert pw.stopped is True


_FAKE_CRAWL4AI_INIT = '''\
"""假 crawl4ai 包：与真包同构的最小面（S16 2b/2d）。

真包 import 链会拉入 crawl4ai.async_database，基目录在那里定死（async_database.py:17-19）。
"""
import os

from . import async_database  # noqa: F401
from .crawler import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig  # noqa: F401

# import 时记录当时生效的 CRAWL4_AI_BASE_DIRECTORY，供测试断言「赋值先于 import」
_CAPTURED_ENV = os.environ.get("CRAWL4_AI_BASE_DIRECTORY")
'''

_FAKE_CRAWL4AI_ASYNC_DB = '''\
import os

# 与真包 crawl4ai/async_database.py:17-19 逐字同构（真包用 getenv(..., Path.home()) 兜底，
# 假包用 [] 直取：env 未设即 KeyError 大声失败，好让「删赋值行」的变异必红）
base_directory = os.path.join(os.environ["CRAWL4_AI_BASE_DIRECTORY"], ".crawl4ai")
'''

_FAKE_CRAWL4AI_CRAWLER = '''\
class BrowserConfig:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class CrawlerRunConfig:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class _Markdown:
    fit_markdown = "# fit 正文"
    raw_markdown = "# raw 正文"


class _Result:
    success = True
    error_message = ""
    markdown = _Markdown()
    redirected_url = "https://example.com/final"


class _CrawlerStrategy:
    def __init__(self):
        self.hooks = {"on_browser_created": None, "on_page_context_created": None}

    def set_hook(self, hook_type, hook):
        if hook_type not in self.hooks:
            raise ValueError(f"Invalid hook type: {hook_type}")
        self.hooks[hook_type] = hook


class AsyncWebCrawler:
    def __init__(self, config=None):
        self.config = config
        self.arun_calls = []
        self.crawler_strategy = _CrawlerStrategy()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def arun(self, url, config=None):
        self.arun_calls.append(url)
        return _Result()
'''


def _make_fake_crawl4ai_pkg(tmp_path: Path) -> Path:
    """在 tmp 下造一个与真包同构的假 crawl4ai 包，返回可前插 sys.path 的父目录。"""
    pkg = tmp_path / "fakepkgs" / "crawl4ai"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(_FAKE_CRAWL4AI_INIT, encoding="utf-8")
    (pkg / "async_database.py").write_text(_FAKE_CRAWL4AI_ASYNC_DB, encoding="utf-8")
    (pkg / "crawler.py").write_text(_FAKE_CRAWL4AI_CRAWLER, encoding="utf-8")
    return tmp_path / "fakepkgs"


def _purge_crawl4ai_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for mod in [m for m in sys.modules if m == "crawl4ai" or m.startswith("crawl4ai.")]:
        monkeypatch.delitem(sys.modules, mod, raising=False)


def test_default_crawl_fn_runs_coroutine_in_worker_thread(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T20 (S16 🟡-2): 当前线程已有 running loop 时，_default_crawl_fn 仍能跑完协程并返回 markdown。

    协程走 ThreadPoolExecutor 的独立线程，故主线程遗留的 _set_running_loop 状态不影响它。
    """
    root = tmp_path / "repo"
    (root / "data").mkdir(parents=True)
    monkeypatch.setattr(paths, "DATA", root / "data")
    monkeypatch.syspath_prepend(str(_make_fake_crawl4ai_pkg(tmp_path)))
    _purge_crawl4ai_modules(monkeypatch)

    loop = asyncio.new_event_loop()
    asyncio._set_running_loop(loop)
    try:
        out = _default_crawl_fn("https://example.com/rendered", stealth=False, timeout_s=30.0)
    finally:
        asyncio._set_running_loop(None)
        loop.close()

    # html：渲染后的 HTML，crawl_page 只拿它抽图片直链（D84 PR-E）；替身结果没有 html 属性 → 空串
    assert out == {"final_url": "https://example.com/final", "markdown": "# fit 正文", "html": ""}


def test_default_crawl_fn_forces_base_dir_env_before_import(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T21 (S16 🔵-5): 假包 import 时记录的 CRAWL4_AI_BASE_DIRECTORY 必为目标 data/crawl4ai。

    预设成别的值（模拟 pi 侧为 agent_crawl 设的值）仍被覆盖；已导入且绑定别处的包 → ValueError。
    """
    root = tmp_path / "repo"
    data = root / "data"
    data.mkdir(parents=True)
    monkeypatch.setattr(paths, "DATA", data)
    monkeypatch.syspath_prepend(str(_make_fake_crawl4ai_pkg(tmp_path)))
    _purge_crawl4ai_modules(monkeypatch)

    preset = str(tmp_path / "pi-shared-home")
    monkeypatch.setenv("CRAWL4_AI_BASE_DIRECTORY", preset)

    _default_crawl_fn("https://example.com/x", stealth=False, timeout_s=30.0)

    target = str(data / "crawl4ai")
    assert preset  # 预设值确实在场，不是空跑
    assert sys.modules["crawl4ai"]._CAPTURED_ENV == target
    assert os.path.normpath(sys.modules["crawl4ai.async_database"].base_directory) == os.path.normpath(
        str(data / "crawl4ai" / ".crawl4ai")
    )

    # 已导入且绑定别处：诚实失败，绝不静默污染 home/共用目录，且不改 env
    _purge_crawl4ai_modules(monkeypatch)
    fake_pkg = types.ModuleType("crawl4ai")
    fake_db = types.ModuleType("crawl4ai.async_database")
    fake_db.base_directory = os.path.join(str(tmp_path / "elsewhere"), ".crawl4ai")
    fake_pkg.async_database = fake_db
    monkeypatch.setitem(sys.modules, "crawl4ai", fake_pkg)
    monkeypatch.setitem(sys.modules, "crawl4ai.async_database", fake_db)

    with pytest.raises(ValueError, match="无法重绑定"):
        _default_crawl_fn("https://example.com/x", stealth=False, timeout_s=30.0)
    assert os.environ["CRAWL4_AI_BASE_DIRECTORY"] == target

    # 第三腿（S16 X-6）：已导入但绑定目录不可知（无 crawl4ai.async_database）→ 同样拒绝，不静默写 home
    _purge_crawl4ai_modules(monkeypatch)
    _default_crawl_fn("https://example.com/x", stealth=False, timeout_s=30.0)
    fake_pkg = sys.modules["crawl4ai"]
    monkeypatch.delitem(sys.modules, "crawl4ai.async_database", raising=False)
    monkeypatch.delattr(fake_pkg, "async_database", raising=False)
    assert web_crawl._resolve_bound_crawl4ai_dir() is None
    with pytest.raises(ValueError, match="未知目录"):
        _default_crawl_fn("https://example.com/x", stealth=False, timeout_s=30.0)


def test_missing_data_dir_is_explicit_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T22 (S16 🟡-3): data/ 不可达 → ValueError 含「data/ 不可达」，且绝不自动创建 data/。"""
    _pin_public_dns(monkeypatch)
    root = _make_full_web_root(tmp_path)
    shutil.rmtree(root / "data")

    launch_calls: list[dict[str, Any]] = []

    def fake_launch(*, user_data_dir: Path, headed: bool) -> _FakeBrowserSession:
        launch_calls.append({"user_data_dir": user_data_dir, "headed": headed})
        return _FakeBrowserSession()

    with pytest.raises(ValueError, match="data/ 不可达"):
        browser_action(
            "navigate",
            "r",
            url="https://example.com",
            launch_fn=fake_launch,
            root=root,
        )
    assert launch_calls == []
    assert not (root / "data").exists()

    monkeypatch.setattr(paths, "DATA", root / "data")
    with pytest.raises(ValueError, match="data/ 不可达"):
        _default_crawl_fn("https://example.com", stealth=False, timeout_s=10.0)
    assert not (root / "data").exists()


# ---------- cookies 桥（2026-10-10，B1）：域命中给 yt-dlp 规格，ava 不碰 cookie 本体 ----------


def _cookies_root(tmp_path: Path, cookies_for: list[str], with_db: bool = True) -> Path:
    cfg_dir = tmp_path / "config" / "agent"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "web.json").write_text(json.dumps({"browser": {
        "profile_dir": "data/browser-profile-firefox", "headed": True, "timeout_s": 60,
        "cookies_for": cookies_for}}), encoding="utf-8")
    prof = tmp_path / "data" / "browser-profile-firefox"
    prof.mkdir(parents=True)
    if with_db:
        (prof / "cookies.sqlite").write_bytes(b"")   # D96：Camoufox（Firefox）的 cookie 库
    return tmp_path


def test_cookies_spec_命中域名给规格_子域名也算(tmp_path: Path) -> None:
    from pipeline.agent import web_browser as wb
    root = _cookies_root(tmp_path, ["youtube.com"])
    spec = wb.cookies_spec_for("https://www.youtube.com/watch?v=x", root=root)
    assert spec == f"firefox:{root.resolve() / 'data' / 'browser-profile-firefox'}"
    assert wb.cookies_spec_for("https://youtu.be/x", root=root) is None          # 不在清单
    assert wb.cookies_spec_for("https://notyoutube.com/x", root=root) is None    # 后缀撞名不算


def test_cookies_spec_空清单一律不挂(tmp_path: Path) -> None:
    from pipeline.agent import web_browser as wb
    root = _cookies_root(tmp_path, [])
    assert wb.cookies_spec_for("https://www.youtube.com/watch?v=x", root=root) is None


def test_cookies_spec_命中但没登录过要响(tmp_path: Path) -> None:
    from pipeline.agent import web_browser as wb
    root = _cookies_root(tmp_path, ["nicovideo.jp"], with_db=False)
    with pytest.raises(PermissionError, match="登录") as info:
        wb.cookies_spec_for("https://www.nicovideo.jp/watch/sm9", root=root)
    assert f"{wb.LOGIN_COMMAND} https://www.nicovideo.jp/" in str(info.value)


def test_cookies_spec_只有旧Chromium库不算登录过(tmp_path: Path) -> None:
    # D96：换 Camoufox 后，配置目录里残留的 Chromium 库（Default/Cookies）yt-dlp 用 firefox: 读不到
    from pipeline.agent import web_browser as wb
    root = _cookies_root(tmp_path, ["youtube.com"], with_db=False)
    (root / "data" / "browser-profile-firefox" / "Default").mkdir()
    (root / "data" / "browser-profile-firefox" / "Default" / "Cookies").write_bytes(b"")
    with pytest.raises(PermissionError, match="登录"):
        wb.cookies_spec_for("https://www.youtube.com/watch?v=x", root=root)


def test_真实web配置_换Camoufox配置且cookies_for逐个有依据() -> None:
    """config/agent/web.json：cookies_for 只放实测有收益的域（施工图 2026-10-15-browser-camoufox-spec §四），
    随手加域要先在施工图写依据再改这里。"""
    raw = json.loads((paths.ROOT / "config" / "agent" / "web.json").read_text(encoding="utf-8"))["browser"]
    assert raw["profile_dir"] == "data/browser-profile-firefox"
    assert raw["cookies_for"] == ["youtube.com", "youtu.be", "bilibili.com", "x.com", "twitter.com"]


# ---------- D96：启动器换 Camoufox ----------


class _FakePW:
    def __init__(self) -> None:
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


def _fake_camoufox(monkeypatch: pytest.MonkeyPatch, *, missing: Exception | None = None,
                   boom: Exception | None = None) -> dict[str, Any]:
    seen: dict[str, Any] = {"pw": _FakePW()}

    def camoufox_path(download_if_missing: bool = True) -> Path:
        seen["download_if_missing"] = download_if_missing
        if missing is not None:
            raise missing
        return Path("/cache/camoufox")

    def new_browser(pw: Any, **kwargs: Any) -> Any:
        seen["kwargs"] = kwargs
        if boom is not None:
            raise boom
        return types.SimpleNamespace(
            on=lambda *a: seen.setdefault("on", a[0]),
            route=lambda pat, fn: seen.setdefault("routes", []).append((pat, fn)),
            route_web_socket=lambda pat, fn: seen.setdefault("ws_routes", []).append((pat, fn)),
            pages=[],
        )

    pkgman = types.ModuleType("camoufox.pkgman")
    pkgman.camoufox_path = camoufox_path  # type: ignore[attr-defined]
    sync_api = types.ModuleType("camoufox.sync_api")
    sync_api.NewBrowser = new_browser  # type: ignore[attr-defined]
    pw_api = types.ModuleType("playwright.sync_api")
    pw_api.sync_playwright = lambda: types.SimpleNamespace(start=lambda: seen["pw"])  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "camoufox", types.ModuleType("camoufox"))
    monkeypatch.setitem(sys.modules, "camoufox.pkgman", pkgman)
    monkeypatch.setitem(sys.modules, "camoufox.sync_api", sync_api)
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", pw_api)
    return seen


@pytest.mark.parametrize("headed", [True, False])
def test_启动器用Camoufox持久配置(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, headed: bool) -> None:
    seen = _fake_camoufox(monkeypatch)
    sess = _default_launch_fn(user_data_dir=tmp_path / "prof", headed=headed)
    assert seen["download_if_missing"] is False                 # 预检不许自动下载
    kwargs = dict(seen["kwargs"])
    env = kwargs.pop("env")                                     # N50：去掉密钥变量的环境，细节见 test_n50_secret_env
    assert isinstance(env, dict) and env.get("PATH") == os.environ.get("PATH")
    assert kwargs == {
        "persistent_context": True,
        "user_data_dir": str(tmp_path / "prof"),
        "headless": not headed,
        "os": "macos",
        "service_workers": "block",
        "firefox_user_prefs": {"dom.serviceWorkers.enabled": False},
    }
    assert seen["on"] == "close"                                # 死会话探活回调照旧挂上
    assert [pat for pat, _ in seen["routes"]] == ["**/*"]       # HTTP 前置 SSRF 路由守卫同步挂上
    assert [pat for pat, _ in seen["ws_routes"]] == ["**/*"]    # WebSocket 前置 SSRF 路由守卫同步挂上
    assert sess.probe() is True

    # 即使调用方传 prefs（如截图密度或试图打开 SW），仍合并保留密度且强制禁用 Service Worker
    seen2 = _fake_camoufox(monkeypatch)
    _default_launch_fn(
        user_data_dir=tmp_path / "prof",
        headed=headed,
        prefs={"layout.css.devPixelsPerPx": "3.0", "dom.serviceWorkers.enabled": True},
    )
    assert seen2["kwargs"]["service_workers"] == "block"
    assert seen2["kwargs"]["firefox_user_prefs"] == {
        "layout.css.devPixelsPerPx": "3.0",
        "dom.serviceWorkers.enabled": False,
    }


def test_启动器_本体缺失提示人fetch且不启动(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # 文案取自 camoufox 0.5.6 pkgman.launch_path 的原话
    seen = _fake_camoufox(monkeypatch, missing=FileNotFoundError(
        "Camoufox is not installed at /x. Please run `camoufox fetch` to install."))
    with pytest.raises(ValueError, match="uv run camoufox fetch"):
        _default_launch_fn(user_data_dir=tmp_path / "prof", headed=True)
    assert "kwargs" not in seen                                 # 没走到启动


def test_启动器_配置被占用给出提示并停掉playwright(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # 文案取自 2026-10-15 施工实测：同一配置第二个进程启动时 Camoufox 的报错
    seen = _fake_camoufox(monkeypatch, boom=RuntimeError(
        "Failed to launch the browser process. A copy of Camoufox is already open. Only one copy of Camoufox can be open at a time."))
    with pytest.raises(ValueError, match="正被另一个窗口占用"):
        _default_launch_fn(user_data_dir=tmp_path / "prof", headed=True)
    assert seen["pw"].stopped is True


def test_启动器_camoufox导入失败是显式错误(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fake_camoufox(monkeypatch)
    monkeypatch.setitem(sys.modules, "camoufox.sync_api", None)
    with pytest.raises(ValueError, match="导入失败"):
        _default_launch_fn(user_data_dir=tmp_path / "prof", headed=True)


# ---------- D96：人补登录入口 ----------


class _FakeLoginSession:
    def __init__(self, log: list[Any], bad: str = "") -> None:
        self.log, self.bad = log, bad

    def open_tab(self, url: str, *, timeout_s: float = 60.0) -> None:
        if url == self.bad:
            raise RuntimeError("net::ERR")
        self.log.append(("open", url))

    def wait_closed(self) -> None:
        self.log.append("wait_closed")

    def close(self) -> None:
        self.log.append("close")


def test_login_有界面开配置_逐个开网址_等关窗(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _cookies_root(tmp_path, [])
    log: list[Any] = []

    def fake_launch(*, user_data_dir: Path, headed: bool) -> Any:
        log.append(("launch", user_data_dir, headed))
        return _FakeLoginSession(log, bad="https://down.example/")

    rc = web_browser.login_main(["login", "https://a.example/", "https://down.example/", "https://b.example/"],
                                root=root, launch_fn=fake_launch)
    assert rc == 0
    assert log == [("launch", root.resolve() / "data" / "browser-profile-firefox", True),
                   ("open", "https://a.example/"), ("open", "https://b.example/"), "wait_closed", "close"]
    assert "打不开 https://down.example/" in capsys.readouterr().out


def test_login_CtrlC照常关浏览器_不打堆栈(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _cookies_root(tmp_path, [])
    log: list[Any] = []

    class _Interrupted(_FakeLoginSession):
        def wait_closed(self) -> None:
            raise KeyboardInterrupt

    rc = web_browser.login_main(["login"], root=root, launch_fn=lambda **_k: _Interrupted(log))
    assert rc == 130 and log == ["close"]
    assert "已中断" in capsys.readouterr().out


def test_login_配置目录越界被守卫拦(tmp_path: Path) -> None:
    root = _cookies_root(tmp_path, [])
    (root / "config" / "agent" / "web.json").write_text(json.dumps({"browser": {
        "profile_dir": "../outside", "headed": True, "timeout_s": 60}}), encoding="utf-8")
    with pytest.raises(PermissionError):
        web_browser.login_main(["login"], root=root, launch_fn=lambda **k: pytest.fail("不该启动"))


def test_login_启动失败退出码非0(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _cookies_root(tmp_path, [])

    def fake_launch(**_k: Any) -> Any:
        raise ValueError("browser 操作失败（启动失败: x）（这份浏览器配置正被另一个窗口占用：先关掉它，或结束 AVA 里的浏览器会话）")

    assert web_browser.login_main(["login"], root=root, launch_fn=fake_launch) == 1
    assert "正被另一个窗口占用" in capsys.readouterr().out


def test_login_不认识的子命令(tmp_path: Path) -> None:
    assert web_browser.login_main([], root=tmp_path) == 2
    assert web_browser.login_main(["logn"], root=tmp_path) == 2


# ---------------------------------------------------------------------------
# D99 PR-1：keep_full 给截断前的全文（抓取留档用；tools 包装层记完即 pop）
# ---------------------------------------------------------------------------


def test_d99_crawl_keep_full给截断前全文(monkeypatch: pytest.MonkeyPatch) -> None:
    _pin_public_dns(monkeypatch)
    sec = CrawlSection(timeout_s=30.0, max_chars=1200)

    def fake_crawl(url: str, *, stealth: bool, timeout_s: float) -> dict[str, str]:
        return {"final_url": url, "markdown": "机密 cloud.local.json " + "正文段落" * 400}

    res = crawl_page("https://example.com/a", "web_fetch 403", section=sec, crawl_fn=fake_crawl, keep_full=True)
    assert len(res["markdown"]) == 1200
    assert len(res["full_text"]) > 1200 and res["full_text"].startswith(res["markdown"])
    assert "cloud.local.json" not in res["full_text"]          # 与 LLM 所见同口径脱敏
    assert "full_text" not in crawl_page("https://example.com/a", "web_fetch 403", section=sec, crawl_fn=fake_crawl)


def test_d99_browser_keep_full给截断前全文(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _pin_public_dns(monkeypatch)
    root = _make_full_web_root(tmp_path)
    monkeypatch.setenv("AVA_EVENTS_ROOT", str(root / "data"))
    sess = _FakeBrowserSession(text="字" * 40000, final_url="https://example.com/x")
    browser_action("navigate", "要登录", url="https://example.com/x", launch_fn=lambda **k: sess, root=root)
    out = browser_action("extract_text", "读正文", launch_fn=lambda **k: sess, root=root, keep_full=True)
    assert len(out["text"]) == 30000 and out["truncated"] is True
    assert out["full_text"] == "字" * 40000


# ---------------------------------------------------------------------------
# Finding #3A：Playwright 前置子资源/iframe/XHR/JS-navigation SSRF 路由守卫
# ---------------------------------------------------------------------------


class _FakeSyncRoute:
    def __init__(self, url: str) -> None:
        self.request = types.SimpleNamespace(url=url)
        self.aborted: list[str | None] = []
        self.continued: int = 0

    def abort(self, error_code: str | None = None) -> None:
        self.aborted.append(error_code)

    def continue_(self) -> None:
        self.continued += 1


class _FakeAsyncRoute:
    def __init__(self, url: str) -> None:
        self.request = types.SimpleNamespace(url=url)
        self.aborted: list[str | None] = []
        self.continued: int = 0

    async def abort(self, error_code: str | None = None) -> None:
        self.aborted.append(error_code)

    async def continue_(self) -> None:
        self.continued += 1


class _FakeSyncWSRoute:
    """与 Playwright sync WebSocketRoute 同构：url 属性、同步 connect_to_server() 与同步 close()。"""

    def __init__(self, url: str) -> None:
        self.url = url
        self.connected: int = 0
        self.closed: list[tuple[int | None, str | None]] = []

    def connect_to_server(self) -> "_FakeSyncWSRoute":
        self.connected += 1
        return self

    def close(self, *, code: int | None = None, reason: str | None = None) -> None:
        self.closed.append((code, reason))


class _FakeAsyncWSRoute:
    """与 Playwright async WebSocketRoute 同构：connect_to_server() 同步、close() 异步。"""

    def __init__(self, url: str) -> None:
        self.url = url
        self.connected: int = 0
        self.closed: list[tuple[int | None, str | None]] = []

    def connect_to_server(self) -> "_FakeAsyncWSRoute":
        self.connected += 1
        return self

    async def close(self, *, code: int | None = None, reason: str | None = None) -> None:
        self.closed.append((code, reason))


def test_guard_browser_request_url_schemes_and_private_ips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """纯函数守卫：放行无出网内置 scheme，归一化 ws/wss，拒绝危险 scheme 与私网/回环/链路本地。"""
    def dns_map(host: str, port: Any, *a: Any, **kw: Any) -> list[Any]:
        table = {
            "example.com": "93.184.216.34",
            "fakeip.example.com": "198.18.1.1",
            "internal.example.com": "127.0.0.1",
            "meta.example.com": "169.254.169.254",
        }
        if host not in table:
            raise socket.gaierror(8, f"unresolvable: {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (table[host], 80))]

    monkeypatch.setattr(socket, "getaddrinfo", dns_map)
    fake_ranges = (ipaddress.ip_network("198.18.0.0/15"),)

    # 1. 放行惰性非出网地址与公网 HTTP(S)/WS(S)
    for allowed in (
        "about:blank",
        "ABOUT:BLANK",
        "about:blank#top",
        "about:blank?x=1",
        "data:text/plain;base64,SGVsbG8=",
        "DATA:image/svg+xml,<svg/>",
        "blob:https://example.com/550e8400-e29b-41d4-a716-446655440000",
        "blob:null/opaque-id",
        "https://example.com/app.js",
        "http://example.com/img.png",
        "ws://example.com/live",
        "wss://example.com/live?token=1",
        "WSS://example.com/live",
    ):
        guard_browser_request_url(allowed)

    # 2. 拒绝特权 about:、file/ftp/非 http(s)、私网/回环/元数据 IP、WS 私有目标与畸形 URL
    for blocked in (
        "",
        "   ",
        "about:config",
        "about:preferences",
        "about://blank",
        "about:blank;extra",
        "about:",
        "file:///etc/passwd",
        "FILE:///etc/hosts",
        "ftp://example.com/secret.zip",
        "javascript:alert(1)",
        "chrome://settings",
        "//127.0.0.1/secret",
        "http://127.0.0.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/api",
        "http://172.16.0.1/api",
        "http://192.168.1.1/router",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://0x7f000001/",
        "http://[::1/",
        "https://internal.example.com/leak",
        "https://meta.example.com/latest",
        "ws://127.0.0.1:9222/devtools/browser",
        "wss://169.254.169.254/socket",
        "ws://[::1]:8080/ws",
        "ws://internal.example.com/ws",
        "ws://user:pass@example.com/ws",
        "ws://example.com\\@127.0.0.1/ws",
        "ws://[::1/",
    ):
        with pytest.raises(PermissionError, match="拒绝|仅允许|缺少主机名"):
            guard_browser_request_url(blocked)

    # 3. trusted_ranges：仅放行域名解析结果（含 wss://），字面量 IP 仍拒绝
    with pytest.raises(PermissionError):
        guard_browser_request_url("https://fakeip.example.com/api")
    with pytest.raises(PermissionError):
        guard_browser_request_url("wss://fakeip.example.com/ws")
    guard_browser_request_url("https://fakeip.example.com/api", trusted_ranges=fake_ranges)
    guard_browser_request_url("wss://fakeip.example.com/ws", trusted_ranges=fake_ranges)
    for literal in ("http://198.18.1.1/", "ws://198.18.1.1/sock"):
        with pytest.raises(PermissionError):
            guard_browser_request_url(literal, trusted_ranges=fake_ranges)


def test_browser_adapter_route_guard_aborts_ssrf_and_allows_safe_requests(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """_PlaywrightSessionAdapter 同步注册 HTTP context.route 与 WS context.route_web_socket 双守卫。"""
    def dns_map(host: str, port: Any, *a: Any, **kw: Any) -> list[Any]:
        if host == "example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))]
        if host == "fakeip.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.2.3", 80))]
        if host == "rebind.internal":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
        raise socket.gaierror(8, "nxdomain")

    monkeypatch.setattr(socket, "getaddrinfo", dns_map)
    ctx = _FakePWContext()
    adapter = _PlaywrightSessionAdapter(pw=_FakePW(), context=ctx)
    assert len(ctx.routes) == 1
    assert len(ctx.ws_routes) == 1
    pattern, handler = ctx.routes[0]
    ws_pattern, ws_handler = ctx.ws_routes[0]
    assert pattern == "**/*"
    assert ws_pattern == "**/*"

    # 1. HTTP/子资源路由守卫（context.route）
    caplog.set_level(logging.WARNING, logger=web_browser.__name__)
    for blocked_url in (
        "http://127.0.0.1:8080/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "file:///etc/passwd",
        "ftp://example.com/a",
        "about:config",
        "https://rebind.internal/xhr",
        "https://fakeip.example.com/untrusted-yet",
    ):
        route = _FakeSyncRoute(blocked_url)
        handler(route)
        assert route.aborted == ["blockedbyclient"], f"应拦截 {blocked_url}"
        assert route.continued == 0
    # 预期 PermissionError 拦截不打运营告警日志
    assert caplog.records == []

    # 非 PermissionError 运营错误（如 DNS gaierror）同样 fail-closed 拦截且记 warning 日志（含脱敏）
    r_dns = _FakeSyncRoute("https://nxdomain.invalid/cloud.local.json")
    handler(r_dns)
    assert r_dns.aborted == ["blockedbyclient"] and r_dns.continued == 0
    assert any("gaierror" in rec.message and "cloud.local.json" not in rec.message for rec in caplog.records)
    caplog.clear()

    for allowed_url in (
        "about:blank",
        "data:image/png;base64,iVBORw0KGgo=",
        "blob:https://example.com/abc-123",
        "https://example.com/app.js",
    ):
        route = _FakeSyncRoute(allowed_url)
        handler(route)
        assert route.continued == 1, f"应放行 {allowed_url}"
        assert route.aborted == []

    # 2. WebSocket 路由守卫（context.route_web_socket）
    for blocked_ws in (
        "ws://127.0.0.1:9222/devtools/browser",
        "wss://169.254.169.254/socket",
        "ws://[::1]:8080/ws",
        "ws://rebind.internal/ws",
        "wss://fakeip.example.com/untrusted-yet",
    ):
        ws_route = _FakeSyncWSRoute(blocked_ws)
        ws_handler(ws_route)
        assert ws_route.closed == [(1008, "blockedbyclient")], f"应拒绝 WS {blocked_ws}"
        assert ws_route.connected == 0
    assert caplog.records == []

    ws_dns = _FakeSyncWSRoute("wss://nxdomain.invalid/ws")
    ws_handler(ws_dns)
    assert ws_dns.closed == [(1008, "blockedbyclient")] and ws_dns.connected == 0
    assert any("gaierror" in rec.message for rec in caplog.records)

    for allowed_ws in (
        "ws://example.com/live",
        "wss://example.com/socket",
    ):
        ws_route = _FakeSyncWSRoute(allowed_ws)
        ws_handler(ws_route)
        assert ws_route.connected == 1, f"应放行 WS {allowed_ws}"
        assert ws_route.closed == []

    # 3. 动态更新 trusted_ranges（复用会话配置热更新，对 HTTP 与 WS 同时生效）
    adapter.set_trusted_ranges((ipaddress.ip_network("198.18.0.0/15"),))
    r_fakeip = _FakeSyncRoute("https://fakeip.example.com/after-trust")
    handler(r_fakeip)
    assert r_fakeip.continued == 1 and r_fakeip.aborted == []
    ws_fakeip = _FakeSyncWSRoute("wss://fakeip.example.com/after-trust")
    ws_handler(ws_fakeip)
    assert ws_fakeip.connected == 1 and ws_fakeip.closed == []

    # 4. fail-closed：缺少 route_web_socket 的上下文拒绝初始化
    ctx_no_ws = types.SimpleNamespace(on=lambda *a: None, route=lambda *a: None, pages=[])
    with pytest.raises(AttributeError):
        _PlaywrightSessionAdapter(pw=_FakePW(), context=ctx_no_ws)


def test_browser_start_and_screenshot_wire_route_guard_with_trusted_ranges(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """_start_new_session 与 _screenshot_action 均经 _PlaywrightSessionAdapter 挂上路由守卫并保留落地 guard_url。"""
    def dns_map(host: str, port: Any, *a: Any, **kw: Any) -> list[Any]:
        if host == "fakeip.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.9.9", 80))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))]

    monkeypatch.setattr(socket, "getaddrinfo", dns_map)
    root = _make_full_web_root(tmp_path)
    cfg_path = root / "config" / "agent" / "web.json"
    cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg_data["trusted_fake_ip_ranges"] = ["198.18.0.0/15"]
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    monkeypatch.setenv("AVA_EVENTS_ROOT", str(root / "data"))

    contexts_created: list[Any] = []
    next_final_url = {"value": "https://fakeip.example.com/page"}
    http_subresources = [
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "about:blank",
        "https://fakeip.example.com/bundle.js",
    ]
    ws_probes = [
        "ws://127.0.0.1:9222/devtools",
        "wss://fakeip.example.com/live",
    ]

    class _RoutedFakePage:
        def __init__(self, ctx: Any) -> None:
            self._ctx = ctx
            self.url = ""

        def goto(self, url: str, **_kw: Any) -> None:
            self.url = next_final_url["value"]
            for sub in http_subresources:
                r = _FakeSyncRoute(sub)
                for _pat, h in self._ctx.routes:
                    h(r)
                self._ctx.route_log.append((sub, r.aborted, r.continued))
            for ws_url in ws_probes:
                ws = _FakeSyncWSRoute(ws_url)
                for _pat, h in self._ctx.ws_routes:
                    h(ws)
                self._ctx.ws_log.append((ws_url, ws.closed, ws.connected))

        def title(self) -> str:
            return "Fake Title"

        def evaluate(self, _js: str, _args: Any) -> dict[str, Any]:
            return {"why": "missing"}

    class _RoutedFakeContext(_FakePWContext):
        def __init__(self) -> None:
            super().__init__()
            self.route_log: list[tuple[str, list[str | None], int]] = []
            self.ws_log: list[tuple[str, list[tuple[int | None, str | None]], int]] = []

        def new_page(self) -> _RoutedFakePage:
            p = _RoutedFakePage(self)
            self.pages.append(p)
            return p

    launch_kwargs_log: list[dict[str, Any]] = []

    def fake_new_browser(pw: Any, **kwargs: Any) -> _RoutedFakeContext:
        launch_kwargs_log.append(dict(kwargs))
        ctx = _RoutedFakeContext()
        contexts_created.append(ctx)
        return ctx

    _fake_camoufox(monkeypatch)
    sys.modules["camoufox.sync_api"].NewBrowser = fake_new_browser  # type: ignore[attr-defined]

    # 1. navigate -> _start_new_session
    out = browser_action(
        "navigate",
        "验证 navigate 路由守卫",
        url="https://fakeip.example.com/page",
        root=root,
    )
    assert out["final_url"] == "https://fakeip.example.com/page"
    assert len(contexts_created) == 1
    assert launch_kwargs_log[0]["service_workers"] == "block"
    assert launch_kwargs_log[0]["firefox_user_prefs"]["dom.serviceWorkers.enabled"] is False
    assert [p for p, _ in contexts_created[0].routes] == ["**/*"]
    assert [p for p, _ in contexts_created[0].ws_routes] == ["**/*"]
    assert contexts_created[0].route_log == [
        ("http://169.254.169.254/latest/meta-data/", ["blockedbyclient"], 0),
        ("file:///etc/passwd", ["blockedbyclient"], 0),
        ("about:blank", [], 1),
        ("https://fakeip.example.com/bundle.js", [], 1),
    ]
    assert contexts_created[0].ws_log == [
        ("ws://127.0.0.1:9222/devtools", [(1008, "blockedbyclient")], 0),
        ("wss://fakeip.example.com/live", [], 1),
    ]

    # 2. screenshot -> _screenshot_action（临时会话同样禁用 SW + 挂 HTTP + WS 双路由守卫 + 传入 trusted_ranges）
    with pytest.raises(ValueError, match="找不到包含"):
        browser_action(
            "screenshot",
            "验证 screenshot 路由守卫",
            url="https://fakeip.example.com/page",
            text="不存在的字",
            expect_text="不存在的字",
            root=root,
        )
    assert len(contexts_created) == 2
    assert launch_kwargs_log[1]["service_workers"] == "block"
    assert launch_kwargs_log[1]["firefox_user_prefs"]["dom.serviceWorkers.enabled"] is False
    assert launch_kwargs_log[1]["firefox_user_prefs"]["layout.css.devPixelsPerPx"] == "2.0"
    assert [p for p, _ in contexts_created[1].routes] == ["**/*"]
    assert [p for p, _ in contexts_created[1].ws_routes] == ["**/*"]
    assert contexts_created[1].route_log == contexts_created[0].route_log
    assert contexts_created[1].ws_log == contexts_created[0].ws_log
    assert contexts_created[1].closed is True

    # 3. 二层防线：服务端 3xx 重定向导致 final_url 落到元数据 IP 时，post-navigation guard_url 仍拒
    next_final_url["value"] = "http://169.254.169.254/latest/meta-data/"
    with pytest.raises(PermissionError):
        browser_action(
            "screenshot",
            "验证落地 guard_url 第二层防线",
            url="https://fakeip.example.com/redirect",
            text="任意文字",
            expect_text="任意文字",
            root=root,
        )


def test_crawl_route_guard_hook_and_cache_key_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """web_crawl 挂载 on_browser_created(禁 SW) + on_page_context_created(HTTP/WS 路由)、规范缓存键、旧槽位淘汰与超时 fail-closed。"""
    def dns_map(host: str, port: Any, *a: Any, **kw: Any) -> list[Any]:
        if host == "fakeip.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.4.5", 80))]
        if host == "slow.example.com":
            time.sleep(0.25)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))]

    monkeypatch.setattr(socket, "getaddrinfo", dns_map)
    monkeypatch.setattr(web_crawl, "_ROUTE_GUARD_TIMEOUT_S", 0.05)
    caplog.set_level(logging.WARNING, logger=web_crawl.__name__)

    runtime = web_crawl._PersistentCrawlerRuntime()
    created_crawlers: list[Any] = []
    shared_ctx_holder: dict[str, Any] = {}
    inflight_gate = {"entered": threading.Event(), "release": threading.Event(), "hold_url": ""}

    class _FakeAsyncContext:
        def __init__(self, *, new_ctx_kwargs: dict[str, Any] | None = None) -> None:
            self.routes: list[tuple[str, Any]] = []
            self.ws_routes: list[tuple[str, Any]] = []
            self.new_ctx_kwargs = dict(new_ctx_kwargs or {})

        async def route(self, pattern: str, handler: Any) -> None:
            self.routes.append((pattern, handler))

        async def route_web_socket(self, pattern: str, handler: Any) -> None:
            self.ws_routes.append((pattern, handler))

    class _FakeAsyncBrowser:
        def __init__(self) -> None:
            self.new_context_calls: list[dict[str, Any]] = []

        async def new_context(self, **kwargs: Any) -> _FakeAsyncContext:
            self.new_context_calls.append(dict(kwargs))
            return _FakeAsyncContext(new_ctx_kwargs=kwargs)

    class _FakeStrategy:
        def __init__(self) -> None:
            self.hooks: dict[str, Any] = {
                "on_browser_created": None,
                "on_page_context_created": None,
            }

        def set_hook(self, hook_type: str, hook: Any) -> None:
            if hook_type not in self.hooks:
                raise ValueError(f"Invalid hook type: {hook_type}")
            self.hooks[hook_type] = hook

    class _FakeRes:
        success = True
        markdown = "正文"
        html = "<p>正文</p>"
        redirected_url = None

        def __init__(self, url: str) -> None:
            self.url = url

    class _FakeCrawler:
        def __init__(self, config: Any = None) -> None:
            self.config = config
            self.crawler_strategy = _FakeStrategy()
            self.browser = _FakeAsyncBrowser()
            self.route_logs: list[list[tuple[str, list[str | None], int]]] = []
            self.ws_logs: list[list[tuple[str, list[tuple[int | None, str | None]], int]]] = []
            self.context: _FakeAsyncContext | None = None
            self.exits = 0
            created_crawlers.append(self)

        async def __aenter__(self) -> "_FakeCrawler":
            # 严格复现 crawl4ai 0.9.4 AsyncPlaywrightCrawlerStrategy.start() 调用顺序
            browser_hook = self.crawler_strategy.hooks["on_browser_created"]
            assert browser_hook is not None
            await browser_hook(self.browser, context=self.browser)
            return self

        async def __aexit__(self, *_a: Any) -> None:
            self.exits += 1
            return None

        async def arun(self, *, url: str, config: Any = None) -> _FakeRes:
            if inflight_gate["hold_url"] == url:
                inflight_gate["entered"].set()
                await asyncio.to_thread(inflight_gate["release"].wait, 5.0)
                assert self.exits == 0, "在途请求未结束前不得关闭被淘汰的旧槽位"
            hook = self.crawler_strategy.hooks["on_page_context_created"]
            assert hook is not None
            if "override_ctx" in shared_ctx_holder:
                ctx = shared_ctx_holder["override_ctx"]
            elif shared_ctx_holder.get("fresh_via_browser"):
                ctx = await self.browser.new_context(service_workers="allow")
                shared_ctx_holder["last_fresh_ctx"] = ctx
            else:
                if self.context is None:
                    # 模拟上游即使显式传 allow，也被包装器强制覆写为 block
                    self.context = await self.browser.new_context(service_workers="allow")
                ctx = self.context
            page = types.SimpleNamespace(context=ctx)
            # 严格复现 crawl4ai 0.9.4 调用签名：hook(page, context=context, config=config)
            await hook(page, context=ctx, config=config)
            assert [p for p, _ in ctx.routes] == ["**/*"]
            assert [p for p, _ in ctx.ws_routes] == ["**/*"]
            _, route_handler = ctx.routes[0]
            _, ws_handler = ctx.ws_routes[0]
            log: list[tuple[str, list[str | None], int]] = []
            for probe_url in (
                "http://127.0.0.1:8080/admin",
                "http://169.254.169.254/latest/meta-data/",
                "file:///etc/passwd",
                "ftp://example.com/a",
                "about:config",
                "about:blank",
                "data:text/css,body{}",
                "blob:https://example.com/uuid",
                "https://example.com/main.js",
                "https://fakeip.example.com/api",
            ):
                r = _FakeAsyncRoute(probe_url)
                await route_handler(r)
                log.append((probe_url, r.aborted, r.continued))
            self.route_logs.append(log)

            ws_log: list[tuple[str, list[tuple[int | None, str | None]], int]] = []
            for probe_ws in (
                "ws://127.0.0.1:9222/ws",
                "wss://169.254.169.254/socket",
                "wss://example.com/feed",
                "wss://fakeip.example.com/ws",
            ):
                ws = _FakeAsyncWSRoute(probe_ws)
                await ws_handler(ws)
                ws_log.append((probe_ws, ws.closed, ws.connected))
            self.ws_logs.append(ws_log)
            return _FakeRes(url)

    class _Cfg:
        def __init__(self, **kw: Any) -> None:
            self.kw = kw

    net_v4 = ipaddress.ip_network("198.18.0.0/15")
    net_v6 = ipaddress.ip_network("fd12:3456::/32")
    fake_ranges = (net_v4,)
    try:
        # 1. 空 trusted_ranges 连续跑两次：复用同一 crawler，SW 强制 block，同 context 只挂一次 HTTP + WS route
        runtime.run_crawl(
            "https://example.com/1",
            target_base_dir=str(tmp_path / "c4"),
            stealth=False,
            timeout_s=10,
            crawler_cls=_FakeCrawler,
            browser_cfg_cls=_Cfg,
            run_cfg_cls=_Cfg,
            trusted_ranges=(),
            require_route_guard=True,
        )
        runtime.run_crawl(
            "https://example.com/2",
            target_base_dir=str(tmp_path / "c4"),
            stealth=False,
            timeout_s=10,
            crawler_cls=_FakeCrawler,
            browser_cfg_cls=_Cfg,
            run_cfg_cls=_Cfg,
            trusted_ranges=(),
            require_route_guard=True,
        )
        assert len(created_crawlers) == 1
        c_plain = created_crawlers[0]
        assert c_plain.browser.new_context_calls == [{"service_workers": "block"}]
        assert c_plain.context is not None
        assert len(c_plain.context.routes) == 1     # 同 context 复用不重复注册 HTTP route
        assert len(c_plain.context.ws_routes) == 1  # 同 context 复用不重复注册 WS route
        assert c_plain.route_logs[0] == [
            ("http://127.0.0.1:8080/admin", ["blockedbyclient"], 0),
            ("http://169.254.169.254/latest/meta-data/", ["blockedbyclient"], 0),
            ("file:///etc/passwd", ["blockedbyclient"], 0),
            ("ftp://example.com/a", ["blockedbyclient"], 0),
            ("about:config", ["blockedbyclient"], 0),
            ("about:blank", [], 1),
            ("data:text/css,body{}", [], 1),
            ("blob:https://example.com/uuid", [], 1),
            ("https://example.com/main.js", [], 1),
            ("https://fakeip.example.com/api", ["blockedbyclient"], 0),
        ]
        assert c_plain.ws_logs[0] == [
            ("ws://127.0.0.1:9222/ws", [(1008, "blockedbyclient")], 0),
            ("wss://169.254.169.254/socket", [(1008, "blockedbyclient")], 0),
            ("wss://example.com/feed", [], 1),
            ("wss://fakeip.example.com/ws", [(1008, "blockedbyclient")], 0),
        ]
        assert caplog.records == []  # 预期 PermissionError 拦截不打 warning

        # 1b. DNS 校验超时（asyncio.wait_for）fail-closed 拦截 HTTP 与 WS 并记 warning 日志
        _, http_h = c_plain.context.routes[0]
        _, ws_h = c_plain.context.ws_routes[0]
        r_slow = _FakeAsyncRoute("https://slow.example.com/hang")
        ws_slow = _FakeAsyncWSRoute("wss://slow.example.com/hang")
        asyncio.run(http_h(r_slow))
        asyncio.run(ws_h(ws_slow))
        assert r_slow.aborted == ["blockedbyclient"] and r_slow.continued == 0
        assert ws_slow.closed == [(1008, "blockedbyclient")] and ws_slow.connected == 0
        assert len([rec for rec in caplog.records if "TimeoutError" in rec.message]) == 2
        caplog.clear()

        # 2. 经 browser.new_context 创建的新 context 自动带 service_workers="block" 并重新挂 HTTP + WS route
        shared_ctx_holder["fresh_via_browser"] = True
        runtime.run_crawl(
            "https://example.com/3",
            target_base_dir=str(tmp_path / "c4"),
            stealth=False,
            timeout_s=10,
            crawler_cls=_FakeCrawler,
            browser_cfg_cls=_Cfg,
            run_cfg_cls=_Cfg,
            trusted_ranges=(),
            require_route_guard=True,
        )
        fresh_ctx = shared_ctx_holder["last_fresh_ctx"]
        assert fresh_ctx.new_ctx_kwargs["service_workers"] == "block"
        assert len(fresh_ctx.routes) == 1
        assert len(fresh_ctx.ws_routes) == 1
        shared_ctx_holder.clear()

        # 3. trusted_ranges 变更 → 新建 crawler 且立即关闭并淘汰空闲旧槽位（零 Chromium 泄漏）
        assert c_plain.exits == 0
        runtime.run_crawl(
            "https://fakeip.example.com/page",
            target_base_dir=str(tmp_path / "c4"),
            stealth=False,
            timeout_s=10,
            crawler_cls=_FakeCrawler,
            browser_cfg_cls=_Cfg,
            run_cfg_cls=_Cfg,
            trusted_ranges=(net_v6, net_v4, net_v6),
            require_route_guard=True,
        )
        assert len(created_crawlers) == 2
        assert c_plain.exits == 1  # 旧空闲槽位已立即关闭淘汰
        assert len(runtime._crawlers) == 1
        assert len(runtime._retired_slots) == 0
        c_trusted = created_crawlers[1]
        assert c_trusted.route_logs[0][-1] == ("https://fakeip.example.com/api", [], 1)
        assert c_trusted.route_logs[0][0] == ("http://127.0.0.1:8080/admin", ["blockedbyclient"], 0)
        assert c_trusted.ws_logs[0][-1] == ("wss://fakeip.example.com/ws", [], 1)
        assert c_trusted.ws_logs[0][0] == ("ws://127.0.0.1:9222/ws", [(1008, "blockedbyclient")], 0)

        # 3b. 规范缓存键去重排序：重排/去重后的等价 trusted_ranges（含 IPv4+IPv6）复用同一槽位不重建
        runtime.run_crawl(
            "https://fakeip.example.com/page2",
            target_base_dir=str(tmp_path / "c4"),
            stealth=False,
            timeout_s=10,
            crawler_cls=_FakeCrawler,
            browser_cfg_cls=_Cfg,
            run_cfg_cls=_Cfg,
            trusted_ranges=(net_v4, net_v6),
            require_route_guard=True,
        )
        assert len(created_crawlers) == 2
        assert c_trusted.exits == 0

        # 3c. 并发在途槽位淘汰：旧槽位有在途请求时不中断，请求收尾后自动关闭回收
        inflight_gate["hold_url"] = "https://fakeip.example.com/inflight"
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_old = pool.submit(
                runtime.run_crawl,
                "https://fakeip.example.com/inflight",
                target_base_dir=str(tmp_path / "c4"),
                stealth=False,
                timeout_s=10,
                crawler_cls=_FakeCrawler,
                browser_cfg_cls=_Cfg,
                run_cfg_cls=_Cfg,
                trusted_ranges=(net_v4, net_v6),
                require_route_guard=True,
            )
            assert inflight_gate["entered"].wait(timeout=3.0)
            f_new = pool.submit(
                runtime.run_crawl,
                "https://fakeip.example.com/supersede",
                target_base_dir=str(tmp_path / "c4"),
                stealth=False,
                timeout_s=10,
                crawler_cls=_FakeCrawler,
                browser_cfg_cls=_Cfg,
                run_cfg_cls=_Cfg,
                trusted_ranges=fake_ranges,
                require_route_guard=True,
            )
            f_new.result(timeout=5.0)
            assert c_trusted.exits == 0  # 在途请求仍在运行，尚未关停
            inflight_gate["release"].set()
            f_old.result(timeout=5.0)
        assert c_trusted.exits == 1      # 在途请求释放后自动关闭回收
        assert len(runtime._crawlers) == 1
        assert len(runtime._retired_slots) == 0
        inflight_gate["hold_url"] = ""

        # 4a. fail-closed：缺少 route_web_socket 的 context 拒绝导航
        class _CtxMissingWS:
            async def route(self, pattern: str, handler: Any) -> None:
                pass

        shared_ctx_holder["override_ctx"] = _CtxMissingWS()
        with pytest.raises(RuntimeError, match="route_web_socket"):
            runtime.run_crawl(
                "https://example.com/no-ws-route",
                target_base_dir=str(tmp_path / "c4"),
                stealth=False,
                timeout_s=10,
                crawler_cls=_FakeCrawler,
                browser_cfg_cls=_Cfg,
                run_cfg_cls=_Cfg,
                trusted_ranges=fake_ranges,
                require_route_guard=True,
            )
        shared_ctx_holder.clear()

        # 4b. fail-closed：绕过 browser.new_context、未禁用 Service Worker 的 context 拒绝导航
        shared_ctx_holder["override_ctx"] = _FakeAsyncContext()
        with pytest.raises(RuntimeError, match="service_workers='block'"):
            runtime.run_crawl(
                "https://example.com/sw-unblocked",
                target_base_dir=str(tmp_path / "c4"),
                stealth=False,
                timeout_s=10,
                crawler_cls=_FakeCrawler,
                browser_cfg_cls=_Cfg,
                run_cfg_cls=_Cfg,
                trusted_ranges=fake_ranges,
                require_route_guard=True,
            )
        shared_ctx_holder.clear()

        # 4c. fail-closed：on_browser_created 收到缺少 new_context 的 browser 拒绝启动
        class _NoNewContextCrawler(_FakeCrawler):
            def __init__(self, config: Any = None) -> None:
                super().__init__(config=config)
                self.browser = object()  # type: ignore[assignment]

        with pytest.raises(RuntimeError, match="new_context"):
            runtime.run_crawl(
                "https://example.com/no-new-ctx",
                target_base_dir=str(tmp_path / "c4-nonewctx"),
                stealth=False,
                timeout_s=10,
                crawler_cls=_NoNewContextCrawler,
                browser_cfg_cls=_Cfg,
                run_cfg_cls=_Cfg,
                require_route_guard=True,
            )

        # 4d. fail-closed：缺少 crawler_strategy.set_hook 时拒绝启动
        class _UnguardedCrawler:
            def __init__(self, config: Any = None) -> None:
                pass

            async def __aenter__(self) -> "_UnguardedCrawler":
                return self

            async def __aexit__(self, *_a: Any) -> None:
                return None

        with pytest.raises(RuntimeError, match="SSRF 路由守卫"):
            runtime.run_crawl(
                "https://example.com/bad",
                target_base_dir=str(tmp_path / "c4-unguarded"),
                stealth=False,
                timeout_s=10,
                crawler_cls=_UnguardedCrawler,
                browser_cfg_cls=_Cfg,
                run_cfg_cls=_Cfg,
                require_route_guard=True,
            )
    finally:
        runtime.close_all()

    # 5. crawl_page 透传 trusted_fake_ip_ranges 且保留落地 final_url guard_url 第二层防线
    captured_ranges: list[Any] = []
    sec = CrawlSection(timeout_s=15.0, max_chars=2000, trusted_fake_ip_ranges=fake_ranges)

    def spy_crawl(
        url: str, *, stealth: bool, timeout_s: float, trusted_ranges: Any = ()
    ) -> dict[str, str]:
        captured_ranges.append(trusted_ranges)
        return {"final_url": "http://169.254.169.254/latest/meta-data/", "markdown": "leaked"}

    with pytest.raises(PermissionError):
        crawl_page(
            "https://fakeip.example.com/start",
            "验证透传与落地防线",
            section=sec,
            crawl_fn=spy_crawl,
        )
    assert captured_ranges == [fake_ranges]
