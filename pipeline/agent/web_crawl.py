"""pipeline.agent.web_crawl: crawl 无头渲染抓取工具（Spec 5 / ADR-0021，升级链第二级）。

纪律：
1. 顶层零重依赖：crawl4ai 只在 _default_crawl_fn 内函数级延迟 import；
   顶层只 import stdlib + pipeline.agent.web（Spec 4 的守卫/清洗/配置复用）；
2. 出网双闸沿用 Spec 4：发送前 assert_egress_boundary（迭代 unquote 归一后）
   + _guard_url（scheme 白名单 + 私网拒连）；
3. 只读：不写任何文件；抓回内容经 _scrub 后作数据回喂；
4. 诚实失败：渲染失败如实报错并提示升级 browser，严禁静默降级水百科
   （STANDARD.md:196-199）。
"""

from __future__ import annotations

import atexit
import contextlib
import inspect
import ipaddress
import json
import logging
import os
import sys
import threading
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from pipeline import paths
from pipeline.agent.tools import assert_egress_boundary
from pipeline.agent.web_common import (
    active_web_config_path,
    cap_images,
    clean_refs,
    extract_images,
    extract_links,
    guard_browser_request_url,
    guard_url,
    is_int,
    is_number,
    normalized_for_assert,
    parse_trusted_ranges,
    scrub,
)


@dataclass(frozen=True)
class CrawlSection:
    timeout_s: float
    max_chars: int
    trusted_fake_ip_ranges: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()


def load_crawl_section(root: Path | None = None) -> CrawlSection | None:
    """读 web.local.json（优先）/ web.json 的 crawl 段，逐字段按 §3.1 校验。

    缺失/损坏/违例 → None（显式降级，不拖垮基座段，§2.6）。
    """
    cfg_file = active_web_config_path(root)
    if not cfg_file.exists():
        return None
    try:
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None

    crawl = data.get("crawl")
    if not isinstance(crawl, dict):
        return None

    timeout_s = crawl.get("timeout_s")
    max_chars = crawl.get("max_chars")
    if not is_number(timeout_s) or not (0 < float(timeout_s) <= 120):
        return None
    if not is_int(max_chars) or int(max_chars) < 1000:
        return None

    trusted_ranges = parse_trusted_ranges(data.get("trusted_fake_ip_ranges", []))
    return CrawlSection(
        timeout_s=float(timeout_s),
        max_chars=int(max_chars),
        trusted_fake_ip_ranges=trusted_ranges,
    )


def _resolve_bound_crawl4ai_dir() -> str | None:
    """读取已导入 crawl4ai 在首次 import 时绑定的基目录的父目录（即当时生效的 env 值）。

    真包 crawl4ai/async_database.py:17-19 的写法是
    ``base_directory = os.path.join(os.getenv("CRAWL4_AI_BASE_DIRECTORY", Path.home()), ".crawl4ai")``，
    故 parent 恰为当时生效的 ``CRAWL4_AI_BASE_DIRECTORY``（未设时为 home）。
    取不到该子模块或它没有 base_directory（旧版/部分安装/假包）→ None（绑定目录不可知）。
    """
    async_db = sys.modules.get("crawl4ai.async_database")
    if async_db is None:
        return None
    bound = getattr(async_db, "base_directory", None)
    if not bound:
        return None
    return str(Path(str(bound)).parent)


# 复用常驻无头浏览器的并发槽上限（2026-11-24 03-破晓淬火实测 36 次 crawl 每次冷启/销毁 Chromium
# 共耗 166.4 s；复用到同一后台事件循环 + 按 (base_dir, stealth, trusted_ranges) 缓存实例，
# 变更 trusted_ranges 时淘汰同 (base_dir, stealth) 旧槽位防浏览器泄漏，并用信号量限制并发页数防内存尖峰）。
_CRAWL_MAX_CONCURRENT_PAGES = 4
_ROUTE_GUARD_TIMEOUT_S = 5.0
_LOG = logging.getLogger(__name__)
_CRAWL4AI_IMPORT_LOCK = threading.Lock()
_BROWSER_CRASH_KEYWORDS = (
    "target closed",
    "browser has been closed",
    "browser closed",
    "crashed",
    "connection closed",
    "broken pipe",
    "epipe",
    "disconnected",
)


def _is_browser_crash_error(msg: str) -> bool:
    low = msg.lower()
    return any(k in low for k in _BROWSER_CRASH_KEYWORDS)


class _CrawlerSlot:
    """单条常驻 `AsyncWebCrawler` 实例的并发引用计数与淘汰状态。"""

    __slots__ = ("crawler", "in_flight", "retired", "closed")

    def __init__(self, crawler: Any) -> None:
        self.crawler = crawler
        self.in_flight = 0
        self.retired = False
        self.closed = False


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    """判断可调用对象是否接受指定关键字参数（或 `**kwargs`），兼容只收旧签名的测试替身。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _async_pw_error_types() -> tuple[type[BaseException], ...]:
    """playwright async 异常族（函数级延迟 import；未安装 → 空元组）。"""
    try:
        from playwright.async_api import (  # type: ignore[import-not-found]
            Error as AsyncPWError,
            TimeoutError as AsyncPWTimeoutError,
        )
        return (AsyncPWError, AsyncPWTimeoutError)
    except ImportError:
        return ()


def _is_context_marked(target: Any, attr: str, marked: weakref.WeakSet[Any]) -> bool:
    if getattr(target, attr, False):
        return True
    try:
        return target in marked
    except TypeError:
        return False


def _mark_context(target: Any, attr: str, marked: weakref.WeakSet[Any]) -> None:
    try:
        setattr(target, attr, True)
        return
    except (AttributeError, TypeError):
        pass
    try:
        marked.add(target)
    except TypeError:
        pass


def _context_blocks_service_workers(
    target: Any, sw_blocked: weakref.WeakSet[Any]
) -> bool:
    if _is_context_marked(target, "_ava_sw_blocked", sw_blocked):
        return True
    impl = getattr(target, "_impl_obj", None)
    opts = getattr(impl, "_options", None)
    return isinstance(opts, dict) and opts.get("serviceWorkers") == "block"


async def _finish_async_route(route: Any, *, allow: bool) -> None:
    try:
        if allow:
            await route.continue_()
        else:
            await route.abort("blockedbyclient")
    except Exception as exc:
        pw_errs = _async_pw_error_types()
        if pw_errs and isinstance(exc, pw_errs):
            return
        raise


async def _finish_async_ws_route(ws: Any, *, allow: bool) -> None:
    """Playwright async WebSocketRoute 契约：`connect_to_server()` 同步，`close()` 异步。"""
    try:
        if allow:
            ws.connect_to_server()
        else:
            await ws.close(code=1008, reason="blockedbyclient")
    except Exception as exc:
        pw_errs = _async_pw_error_types()
        if pw_errs and isinstance(exc, pw_errs):
            return
        raise


def _canonical_trusted_ranges(
    trusted_ranges: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """去重并按规范字符串排序（兼容 IPv4/IPv6 混排），保证缓存键稳定。"""
    return tuple(sorted(set(trusted_ranges), key=str))


def _install_crawler_route_guard(
    crawler: Any,
    *,
    trusted_ranges: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
    require_route_guard: bool,
) -> None:
    """为 crawl4ai 的 Playwright 策略挂载 `on_browser_created` 与 `on_page_context_created` SSRF 守卫。

    实测 crawl4ai 0.9.4：
    - `on_browser_created(browser, context=default_context)` 在 `BrowserManager.start()` 之后、任何
      `BrowserContext` 创建之前触发；经此包装 `browser.new_context` 强制注入 `service_workers="block"`，
      堵住页面注册 Service Worker 绕过 `context.route`/`route_web_socket` 的路径；
    - `on_page_context_created(page, context=context, config=config)` 在每次 `arun` 导航前触发且同配置
      会复用 `BrowserContext`；以协程锁与上下文标记保证每个 `context` 仅安装一次
      `context.route("**/*", ...)` 与 `context.route_web_socket("**/*", ...)`，并校验 SW 已禁用。
    """
    strategy = getattr(crawler, "crawler_strategy", None)
    if strategy is None or not hasattr(strategy, "set_hook"):
        if require_route_guard:
            raise RuntimeError("crawl4ai crawler_strategy 缺少 set_hook，拒绝无 SSRF 路由守卫启动")
        return

    import asyncio

    ranges = _canonical_trusted_ranges(trusted_ranges)
    hook_lock = asyncio.Lock()
    guarded: weakref.WeakSet[Any] = weakref.WeakSet()
    sw_blocked: weakref.WeakSet[Any] = weakref.WeakSet()

    async def _handle_route(route: Any) -> None:
        req_url = str(getattr(getattr(route, "request", None), "url", "") or "")
        try:
            await asyncio.wait_for(
                asyncio.to_thread(guard_browser_request_url, req_url, trusted_ranges=ranges),
                timeout=_ROUTE_GUARD_TIMEOUT_S,
            )
        except PermissionError:
            await _finish_async_route(route, allow=False)
            return
        except Exception as exc:
            _LOG.warning(
                "crawl HTTP 路由守卫异常 fail-closed (%s: %s): %s",
                type(exc).__name__,
                scrub(str(exc)),
                scrub(req_url),
            )
            await _finish_async_route(route, allow=False)
            return
        await _finish_async_route(route, allow=True)

    async def _handle_ws_route(ws: Any) -> None:
        ws_url = str(getattr(ws, "url", "") or "")
        try:
            await asyncio.wait_for(
                asyncio.to_thread(guard_browser_request_url, ws_url, trusted_ranges=ranges),
                timeout=_ROUTE_GUARD_TIMEOUT_S,
            )
        except PermissionError:
            await _finish_async_ws_route(ws, allow=False)
            return
        except Exception as exc:
            _LOG.warning(
                "crawl WebSocket 路由守卫异常 fail-closed (%s: %s): %s",
                type(exc).__name__,
                scrub(str(exc)),
                scrub(ws_url),
            )
            await _finish_async_ws_route(ws, allow=False)
            return
        await _finish_async_ws_route(ws, allow=True)

    async def _on_browser_created(browser: Any, context: Any = None, **_kwargs: Any) -> Any:
        if browser is None or not hasattr(browser, "new_context"):
            if require_route_guard:
                raise RuntimeError(
                    "crawl4ai browser 缺少 new_context 方法，拒绝无 service_workers='block' 守卫启动"
                )
            return browser
        if not getattr(browser, "_ava_sw_block_wrapped", False):
            orig_new_context = browser.new_context

            async def _new_context_block_sw(*args: Any, **kwargs: Any) -> Any:
                kwargs["service_workers"] = "block"
                ctx = await orig_new_context(*args, **kwargs)
                _mark_context(ctx, "_ava_sw_blocked", sw_blocked)
                return ctx

            try:
                browser.new_context = _new_context_block_sw
                setattr(browser, "_ava_sw_block_wrapped", True)
            except (AttributeError, TypeError) as exc:
                if require_route_guard:
                    raise RuntimeError(
                        f"无法拦截 crawl4ai browser.new_context 强制禁用 Service Worker: {exc}"
                    ) from exc
        return browser

    async def _on_page_context_created(page: Any, context: Any = None, **_kwargs: Any) -> Any:
        target = context if context is not None else getattr(page, "context", None)
        if target is None or not hasattr(target, "route") or not hasattr(target, "route_web_socket"):
            raise RuntimeError(
                "crawl4ai 页面上下文缺少 route/route_web_socket 方法，拒绝无 SSRF 路由守卫导航"
            )
        if require_route_guard and not _context_blocks_service_workers(target, sw_blocked):
            raise RuntimeError(
                "crawl4ai 页面上下文未启用 service_workers='block'，拒绝存在 Service Worker 绕过风险的导航"
            )
        async with hook_lock:
            if _is_context_marked(target, "_ava_ssrf_route_installed", guarded):
                return page
            await target.route("**/*", _handle_route)
            await target.route_web_socket("**/*", _handle_ws_route)
            _mark_context(target, "_ava_ssrf_route_installed", guarded)
        return page

    strategy.set_hook("on_browser_created", _on_browser_created)
    strategy.set_hook("on_page_context_created", _on_page_context_created)


_CrawlerBaseKey = tuple[str, bool]
_CrawlerCacheKey = tuple[
    str,
    bool,
    tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
]


class _PersistentCrawlerRuntime:
    """独立后台事件循环线程，按 `(base_dir, stealth, trusted_ranges)` 复用 `AsyncWebCrawler` 实例。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: Any = None
        self._thread: threading.Thread | None = None
        self._crawlers: dict[_CrawlerCacheKey, _CrawlerSlot] = {}
        self._retired_slots: set[_CrawlerSlot] = set()
        self._key_locks: dict[_CrawlerBaseKey, Any] = {}
        self._sem: Any = None

    def _ensure_loop_locked(self) -> Any:
        import asyncio

        if self._loop is not None and not self._loop.is_closed():
            return self._loop
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _runner() -> None:
            asyncio.set_event_loop(loop)
            ready.set()
            try:
                loop.run_forever()
            finally:
                with contextlib.suppress(Exception):
                    loop.close()

        t = threading.Thread(target=_runner, name="ava-crawl4ai-loop", daemon=True)
        t.start()
        ready.wait()
        self._loop = loop
        self._thread = t
        self._sem = None
        self._key_locks.clear()
        return loop

    def run_crawl(
        self,
        url: str,
        *,
        target_base_dir: str,
        stealth: bool,
        timeout_s: float,
        crawler_cls: Any,
        browser_cfg_cls: Any,
        run_cfg_cls: Any,
        trusted_ranges: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (),
        require_route_guard: bool = False,
    ) -> dict[str, str]:
        import asyncio

        base_key: _CrawlerBaseKey = (target_base_dir, bool(stealth))
        ranges_key = _canonical_trusted_ranges(trusted_ranges)
        key: _CrawlerCacheKey = (target_base_dir, bool(stealth), ranges_key)

        async def _close_if_idle(slot: _CrawlerSlot) -> None:
            if slot.retired and slot.in_flight == 0 and not slot.closed:
                slot.closed = True
                self._retired_slots.discard(slot)
                with contextlib.suppress(Exception):
                    await slot.crawler.__aexit__(None, None, None)

        async def _acquire() -> tuple[_CrawlerSlot, bool]:
            lock = self._key_locks.get(base_key)
            if lock is None:
                lock = asyncio.Lock()
                self._key_locks[base_key] = lock
            superseded: list[_CrawlerSlot] = []
            async with lock:
                existing = self._crawlers.get(key)
                if existing is not None and not existing.retired and not existing.closed:
                    existing.in_flight += 1
                    return existing, True
                browser_cfg = browser_cfg_cls(headless=True, enable_stealth=bool(stealth))
                crawler = crawler_cls(config=browser_cfg)
                _install_crawler_route_guard(
                    crawler,
                    trusted_ranges=ranges_key,
                    require_route_guard=require_route_guard,
                )
                await crawler.__aenter__()
                slot = _CrawlerSlot(crawler)
                slot.in_flight = 1
                # 淘汰同一 (base_dir, stealth) 下旧 trusted_ranges 的槽位，避免常驻浏览器进程泄漏
                for old_key in [
                    k for k in self._crawlers if k[0] == base_key[0] and k[1] == base_key[1] and k != key
                ]:
                    old_slot = self._crawlers.pop(old_key, None)
                    if old_slot is not None:
                        old_slot.retired = True
                        if not old_slot.closed:
                            self._retired_slots.add(old_slot)
                            superseded.append(old_slot)
                self._crawlers[key] = slot
            for old_slot in superseded:
                await _close_if_idle(old_slot)
            return slot, False

        def _retire(target: _CrawlerSlot) -> None:
            if self._crawlers.get(key) is target:
                self._crawlers.pop(key, None)
            target.retired = True
            if not target.closed:
                self._retired_slots.add(target)

        async def _release(slot: _CrawlerSlot) -> None:
            slot.in_flight = max(0, slot.in_flight - 1)
            await _close_if_idle(slot)

        async def _do_arun() -> dict[str, str]:
            if self._sem is None:
                self._sem = asyncio.Semaphore(_CRAWL_MAX_CONCURRENT_PAGES)
            run_cfg = run_cfg_cls(page_timeout=int(timeout_s * 1000))
            async with self._sem:
                last_exc: Exception | None = None
                for attempt in range(2):
                    slot, reused = await _acquire()
                    should_retry = False
                    try:
                        res = await slot.crawler.arun(url=url, config=run_cfg)
                    except Exception as exc:
                        last_exc = exc
                        # 仅当复用的浏览器本身崩溃/断连时淘汰该槽位并冷启重拉一次，
                        # 绝不因单页普通超时/网络错杀掉同浏览器上其他并发页面。
                        if reused and attempt == 0 and _is_browser_crash_error(str(exc)):
                            _retire(slot)
                            should_retry = True
                        else:
                            raise
                    else:
                        if not getattr(res, "success", True):
                            err_msg = getattr(res, "error_message", "") or "crawl4ai arun failed"
                            if reused and attempt == 0 and _is_browser_crash_error(err_msg):
                                _retire(slot)
                                should_retry = True
                            else:
                                raise RuntimeError(err_msg)
                        else:
                            md_obj = getattr(res, "markdown", None)
                            if hasattr(md_obj, "fit_markdown") and md_obj.fit_markdown:
                                md_text = str(md_obj.fit_markdown)
                            elif hasattr(md_obj, "raw_markdown") and md_obj.raw_markdown:
                                md_text = str(md_obj.raw_markdown)
                            else:
                                md_text = str(md_obj or "")
                            final_u = str(
                                getattr(res, "redirected_url", None) or getattr(res, "url", None) or url
                            )
                            return {
                                "final_url": final_u,
                                "markdown": md_text,
                                "html": str(getattr(res, "html", "") or ""),
                            }
                    finally:
                        await _release(slot)
                    if should_retry:
                        continue
                raise last_exc or RuntimeError("crawl4ai arun failed")

        with self._lock:
            loop = self._ensure_loop_locked()
            fut = asyncio.run_coroutine_threadsafe(_do_arun(), loop)
        # 防御性上限：覆盖两次重试（冷启+单页超时）并防止后台循环异常停止时永久阻塞
        wait_limit = max(30.0, float(timeout_s) * 2.0 + 30.0)
        try:
            return fut.result(timeout=wait_limit)
        except TimeoutError:
            fut.cancel()
            raise RuntimeError(f"crawl4ai 后台任务超时（>{wait_limit:.0f}s）") from None

    def close_all(self) -> None:
        import asyncio

        with self._lock:
            loop = self._loop
            thread = self._thread
            if loop is None or loop.is_closed():
                self._crawlers.clear()
                self._retired_slots.clear()
                self._key_locks.clear()
                self._loop = None
                self._thread = None
                return
            self._loop = None
            self._thread = None

        async def _shutdown() -> None:
            slots = list(self._crawlers.values()) + list(self._retired_slots)
            self._crawlers.clear()
            self._retired_slots.clear()
            self._key_locks.clear()
            seen: set[int] = set()
            for slot in slots:
                if id(slot) in seen or slot.closed:
                    continue
                seen.add(id(slot))
                slot.retired = True
                slot.closed = True
                with contextlib.suppress(Exception):
                    await slot.crawler.__aexit__(None, None, None)

        try:
            fut = asyncio.run_coroutine_threadsafe(_shutdown(), loop)
            fut.result(timeout=5.0)
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                loop.call_soon_threadsafe(loop.stop)
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=2.0)


_CRAWLER_RUNTIME = _PersistentCrawlerRuntime()
atexit.register(_CRAWLER_RUNTIME.close_all)


def close_crawlers() -> None:
    """显式关闭复用的无头浏览器实例与后台事件循环（进程退出或测试收尾用）。"""
    _CRAWLER_RUNTIME.close_all()


def _default_crawl_fn(
    url: str,
    *,
    stealth: bool,
    timeout_s: float,
    trusted_ranges: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (),
) -> dict[str, str]:
    """crawl4ai 封装（函数级延迟 import，基于实测版本 crawl4ai 0.9.4 钉死，S16 🔵-6）。

    1. 复用 data/ 可达检查（S16 🟡-3 / 🔵-5）：data/ 不可达立即报错，绝不自动创建 data/；
    2. 在首次 import crawl4ai 前直接赋值 os.environ["CRAWL4_AI_BASE_DIRECTORY"] = str(paths.DATA / "crawl4ai")
       （严禁用 setdefault，防外部/pi 预设值导致两边共用 ~/.crawl4ai）；若导入前 crawl4ai 已在
       sys.modules 且其 crawl4ai.async_database.base_directory 的父目录非目标目录（或不可知），
       当场抛 ValueError 诚实失败（S16 🔵-5）；
    3. 经独立常驻事件循环线程 `_CRAWLER_RUNTIME` 复用 `AsyncWebCrawler` 实例（隔离 playwright sync API
       线程状态，同时避免每次调用冷启动/销毁无头浏览器，支持并发多页抓取）；
    4. import 失败（部分/损坏安装，🔴-1）与渲染异常一律包装为 ValueError（含升级 browser 提示）。
    前置：人工 `uv run crawl4ai-setup` 装浏览器二进制（🟡-6，§10 RF-2）。
    """
    data_dir = Path(paths.DATA)
    if not data_dir.is_dir():
        raise ValueError(
            f"data/ 不可达（{data_dir}）：插盘或 preflight --init（严禁自动创建 data/）"
        )
    target_base_dir = str(data_dir / "crawl4ai")

    with _CRAWL4AI_IMPORT_LOCK:
        if sys.modules.get("crawl4ai") is not None:
            bound_dir = _resolve_bound_crawl4ai_dir()
            if bound_dir is None or os.path.normpath(bound_dir) != os.path.normpath(target_base_dir):
                raise ValueError(
                    f"crawl4ai 已在进程内提前导入并绑定在 {bound_dir or '未知目录'}（非目标 {target_base_dir}），"
                    "无法重绑定 CRAWL4_AI_BASE_DIRECTORY，拒绝静默污染 home 目录"
                )

        os.environ["CRAWL4_AI_BASE_DIRECTORY"] = target_base_dir

        try:
            import crawl4ai  # noqa: F401  # type: ignore[import-not-found]
            from crawl4ai import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ValueError(
                f"crawl 依赖已定位但导入失败（部分或损坏安装: {exc}），"
                "请重装: uv sync --extra crawl（uv sync 会卸掉未列出的 extras，apple/dev 等须一并列出）"
            ) from exc

    try:
        return _CRAWLER_RUNTIME.run_crawl(
            url,
            target_base_dir=target_base_dir,
            stealth=bool(stealth),
            timeout_s=timeout_s,
            crawler_cls=AsyncWebCrawler,
            browser_cfg_cls=BrowserConfig,
            run_cfg_cls=CrawlerRunConfig,
            trusted_ranges=tuple(trusted_ranges),
            require_route_guard=True,
        )
    except PermissionError:
        raise
    except Exception as exc:
        raw_msg = str(exc)
        binary_hint = ""
        if any(k in raw_msg.lower() for k in ("executable doesn't exist", "playwright install", "browsertype.launch")):
            binary_hint = "（浏览器二进制缺失，请人工执行一次 `uv run crawl4ai-setup`，严禁自动下载）"
        raise ValueError(
            f"无头渲染失败（{exc}）{binary_hint}：按 STANDARD.md 五节升级链应升级 browser"
            "（登录态，需人审卡）；严禁静默降级为水百科（STANDARD.md:196-199）。"
        ) from exc


def crawl_page(
    url: str,
    reason: str,
    *,
    stealth: bool = False,
    section: CrawlSection | None = None,
    crawl_fn: Callable[..., dict[str, str]] | None = None,
    root: Path | None = None,
    keep_full: bool = False,
) -> dict[str, Any]:
    """流程：reason 非空校验 → load_crawl_section（None → ValueError 显式降级）→
    assert_egress_boundary(url, {"url": _normalized_for_assert(url)}) →
    _guard_url(url) → crawl_fn（None 时调用点解析 _default_crawl_fn，B1 纪律）
    → _scrub(markdown) → max_chars 截断（truncated=True）→ 返回 §3.2 契约。
    渲染异常包装为含升级 browser 提示的 ValueError（§3.4）。
    """
    clean_url = str(url or "").strip()
    if not clean_url:
        raise ValueError("url 不能为空")
    clean_reason = str(reason or "").strip()
    if not clean_reason:
        raise ValueError("reason 不能为空（必须说明为什么 web_fetch 不够）")

    cfg = section if section is not None else load_crawl_section(root)
    if cfg is None:
        raise ValueError(
            f"缺少或损坏 {active_web_config_path(root)} 的 crawl 段"
            "（web.local.json 存在时整份取代 web.json）；"
            "按 STANDARD.md 五节升级链应升级 browser（登录态，需人审卡）；"
            "严禁静默降级为水百科（STANDARD.md:196-199）。"
        )

    assert_egress_boundary(
        clean_url,
        {
            "url": normalized_for_assert(clean_url),
            "reason": normalized_for_assert(clean_reason),
        },
    )
    guard_url(clean_url, trusted_ranges=cfg.trusted_fake_ip_ranges)

    fn = _default_crawl_fn if crawl_fn is None else crawl_fn
    try:
        call_kwargs: dict[str, Any] = {"stealth": bool(stealth), "timeout_s": cfg.timeout_s}
        if _accepts_kwarg(fn, "trusted_ranges"):
            call_kwargs["trusted_ranges"] = cfg.trusted_fake_ip_ranges
        raw = fn(clean_url, **call_kwargs)
    except PermissionError:
        raise
    except Exception as exc:
        msg = str(exc)
        if "升级 browser" not in msg and "导入失败" not in msg:
            msg = (
                f"无头渲染失败（{exc}）：按 STANDARD.md 五节升级链应升级 browser"
                "（登录态，需人审卡）；严禁静默降级为水百科（STANDARD.md:196-199）。"
            )
        raise ValueError(msg) from exc

    final_url = str(raw.get("final_url") or clean_url).strip() or clean_url
    if final_url != clean_url:
        guard_url(final_url, trusted_ranges=cfg.trusted_fake_ip_ranges)

    raw_md = str(raw.get("markdown") or "")
    scrubbed_md = scrub(raw_md)
    truncated = len(scrubbed_md) > cfg.max_chars
    capped_md = scrubbed_md[: cfg.max_chars] if truncated else scrubbed_md

    # 图片直链（D84 PR-E）：与 web_fetch 同一套提取与双帽截断；crawl 段不带密钥表，与正文同样只过 _scrub
    raw_html = str(raw.get("html") or "")
    all_images = extract_images(raw_html, final_url)
    images, images_truncated = cap_images(all_images, ())

    return {
        "url": clean_url,
        "final_url": scrub(final_url),
        "markdown": capped_md,
        "truncated": truncated,
        "stealth": bool(stealth),
        "images": images,
        "images_truncated": images_truncated,
        # D99：脱敏后、截断前的全文，给抓取留档；tools 包装层记完即 pop。
        # D100：同一份 html 的完整图片 / 链接列表一并留档（链接不给模型看，crawl 只给正文与图片）
        **({"full_text": scrubbed_md, "full_images": clean_refs(all_images, ()),
            "full_links": clean_refs(extract_links(raw_html, final_url, keep_unanchored=True), ())}
           if keep_full else {}),
    }
