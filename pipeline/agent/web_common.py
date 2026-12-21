"""Web 检索 / 抓取 / 渲染 / Chrome 四级通道共用纯函数与安全原语（纯 stdlib，零重依赖）。

收口原分散在 `web.py`、`web_browser.py`、`web_crawl.py`、`web_chrome.py` 中的重复实现与跨模块私有导入：
- 配置路径解析与假 IP 白名单网段解析（`active_web_config_path`、`parse_trusted_ranges`）
- 出网归一、SSRF/私网拒连守卫与密钥脱敏（`normalized_for_assert`、`guard_url`、`guard_browser_request_url`、`scrub`、`redact_secret`、`redact_all`）
- HTML 净文 / 链接 / 图片直链提取与双帽截断（`TextExtractor`、`extract_links`、`extract_images`、`cap_links`、`cap_images`、`clean_refs`）
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from pipeline import paths
from pipeline.agent.tools import scrub_restricted

# Spec 13 §3.2 常量依据：ANCHOR_MAX_CHARS=60（实测四页锚文本绝大多数 <40 字符，
# 60 容下长句锚并截断异常值）；LINKS_MAX_COUNT/CHARS=200/12000（JSON 口径实测四类
# 真实页面，内容链接区止于 idx 185 / 累计 11373 字符，覆盖全部样本的最小整百/整千值，
# 12000 ≈ max_fetch_chars(30000) 的 40%）。调大常量须附新实测表（§10 RF-1）。
ANCHOR_MAX_CHARS = 60
LINKS_MAX_COUNT = 200
LINKS_MAX_CHARS = 12000  # JSON 计长口径（json.dumps(entry, ensure_ascii=False)）
# D84 图片直链清单（`images`）：2026-10-13 实测六类公开页，最多 68 条 / 累计 11412 字符（英文维基），
# 取覆盖全部样本的最小整十 / 整千值。调大常量须附新实测表。
IMAGES_MAX_COUNT = 80
IMAGES_MAX_CHARS = 12000  # 同 LINKS_MAX_CHARS 的 JSON 计长口径
_IMAGE_SIZE_ATTR = re.compile(r"^\d{1,5}$")


def is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def active_web_config_path(root: Path | None = None) -> Path:
    """实际生效的配置文件：web.local.json 存在时整份取代 web.json（Spec 4 §3.1 覆盖语义）。"""
    cfg_dir = Path(root or paths.ROOT) / "config" / "agent"
    local_cfg = cfg_dir / "web.local.json"
    return local_cfg if local_cfg.exists() else (cfg_dir / "web.json")


def parse_trusted_ranges(
    raw_ranges: Any,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """解析 `trusted_fake_ip_ranges` CIDR 列表；任一项非法返回空元组（fail-closed）。"""
    if not isinstance(raw_ranges, list):
        return ()
    parsed: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in raw_ranges:
        if not isinstance(item, str) or not item.strip():
            return ()
        try:
            parsed.append(ipaddress.ip_network(item.strip(), strict=False))
        except ValueError:
            return ()
    return tuple(parsed)


def normalized_for_assert(text: str) -> str:
    """egress 断言前的归一（v0.2，🟡-7）：迭代 urllib.parse.unquote 至稳定（封顶 5 轮）。"""
    cur = text
    for _ in range(5):
        nxt = urllib.parse.unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def scrub(text: str) -> str:
    """RESTRICTED_EGRESS_PATTERNS 替换为 [已脱敏]（re.IGNORECASE，复用 tools.scrub_restricted）。"""
    return scrub_restricted(text)


def redact_secret(text: str, api_key: str) -> str:
    if not api_key or not text:
        return text
    out = text.replace(api_key, "***")
    quoted = urllib.parse.quote(api_key, safe="")
    if quoted and quoted != api_key:
        out = out.replace(quoted, "***")
    return out


def redact_all(text: str, secrets: tuple[str, ...]) -> str:
    """链上全部非空 key 逐一 redact_secret（Spec 15 §4.1，v0.2 🟡-4）。"""
    for secret in secrets:
        text = redact_secret(text, secret)
    return text


def parse_ip_literal(
    host_clean: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """识别 IP 字面量（含十进制/缩写/十六进制/八进制等非标准 IPv4 写法，v0.4 D）。"""
    try:
        return ipaddress.ip_address(host_clean)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host_clean))
    except OSError:
        return None


def guard_url(
    url: str,
    *,
    trusted_ranges: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (),
) -> None:
    """出网目标收敛（§2.6）：scheme 白名单 + 私网/保留地址拒连 + 域名 fake-ip 段放行。"""
    if "\\" in url:
        raise PermissionError("拒绝包含反斜杠的 URL（防止浏览器解析差异绕过主机校验）")
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise PermissionError(f"仅允许 http/https 协议，拒绝 scheme '{parsed.scheme}'")
    if parsed.username is not None or parsed.password is not None:
        raise PermissionError("拒绝包含内嵌凭据（userinfo）的 URL")
    host = parsed.hostname
    if not host:
        raise PermissionError("URL 缺少主机名")

    host_clean = host.split("%")[0]
    literal_ip = parse_ip_literal(host_clean)
    if literal_ip is not None:
        is_ip_literal = True
        resolved_ips = [literal_ip]
    else:
        is_ip_literal = False
        infos = socket.getaddrinfo(host, None)
        if not infos:
            raise PermissionError(f"无法解析主机名 '{host}'")
        resolved_ips = []
        for info in infos:
            raw_ip = str(info[4][0]).split("%")[0]
            try:
                resolved_ips.append(ipaddress.ip_address(raw_ip))
            except ValueError as exc:
                raise PermissionError(f"非法 IP 地址 '{raw_ip}'") from exc

    for ip in resolved_ips:
        if not is_ip_literal and any(
            ip.version == net.version and ip in net for net in trusted_ranges
        ):
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise PermissionError(f"拒绝访问内网或保留地址: {host} ({ip})")


def guard_browser_request_url(
    url: str,
    *,
    trusted_ranges: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (),
) -> None:
    """浏览器内核子请求前置 SSRF 守卫（Playwright `context.route` 专用）。

    - 放行纯内存/空白内置地址：`about:blank`（拒 `about:config` 等特权页）、`data:`、`blob:`；
    - `ws:`/`wss:` 规范化为 `http:`/`https:` 后复用 `guard_url`（同步拒绝私网/回环/链路本地/内嵌凭据/反斜杠）；
    - 其余全部交 `guard_url` 校验（拒绝 `file:`/`ftp:` 等非 http(s) 协议与私网/保留 IP）。
    """
    raw = str(url or "").strip()
    if not raw:
        raise PermissionError("拒绝空浏览器请求 URL")
    if raw.split("#", 1)[0].split("?", 1)[0].lower() == "about:blank":
        return
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        raise PermissionError(f"拒绝非法 URL: {exc}") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme in ("data", "blob"):
        return
    target = raw
    if scheme in ("ws", "wss"):
        mapped = "http" if scheme == "ws" else "https"
        _, sep, rest = raw.partition(":")
        if not sep:
            raise PermissionError(f"拒绝非法 WebSocket URL: {raw}")
        target = f"{mapped}:{rest}"
    try:
        guard_url(target, trusted_ranges=trusted_ranges)
    except ValueError as exc:
        raise PermissionError(f"拒绝非法 URL: {exc}") from exc


class TextExtractor(HTMLParser):
    """HTML → 净文：收集文本节点，跳过 script/style/noscript 整块，丢弃全部属性。"""

    _SKIP_TAGS = frozenset({"script", "style", "noscript"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in self._SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            cleaned = data.replace("<", " ").replace(">", " ").strip()
            if cleaned:
                self._chunks.append(cleaned)

    def get_text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self._chunks)).strip()


class LinkExtractor(HTMLParser):
    """<a> 链接提取：收集 (href, 锚文本) 对；跳过 script/style/noscript。"""

    _SKIP_TAGS = TextExtractor._SKIP_TAGS

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_anchor = False
        self._href = ""
        self._parts: list[str] = []
        self.pairs: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth or self._in_anchor or tag != "a":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        href = attr_map.get("href", "").strip()
        if href:
            self._in_anchor = True
            self._href = href
            self._parts = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if tag == "a" and self._in_anchor:
            anchor = re.sub(r"\s+", " ", "".join(self._parts)).strip()
            self.pairs.append((self._href, anchor))
            self._in_anchor = False
            self._href = ""
            self._parts = []

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and self._in_anchor and data:
            self._parts.append(data)


class ImageExtractor(HTMLParser):
    """图片直链提取（D84 PR-E）：`og:image` / `twitter:image` meta 与 `<img>`。"""

    _SKIP_TAGS = TextExtractor._SKIP_TAGS

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.meta: list[str] = []
        self.imgs: list[dict[str, str]] = []

    @staticmethod
    def _best_srcset(srcset: str) -> str:
        best, best_score = "", -1.0
        for part in srcset.split(","):
            bits = part.strip().split()
            if not bits:
                continue
            score = 1.0
            if len(bits) > 1:
                m = re.fullmatch(r"(\d+(?:\.\d+)?)([wx])", bits[1].lower())
                if m:
                    score = float(m.group(1))
            if score > best_score:
                best, best_score = bits[0], score
        return best

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        a = {k.lower(): (v or "").strip() for k, v in attrs}
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key in ("og:image", "og:image:url", "og:image:secure_url", "twitter:image") and a.get("content"):
                self.meta.append(a["content"])
            return
        if tag != "img":
            return
        src = self._best_srcset(a.get("srcset", "")) if a.get("srcset") else ""
        if not src:
            src = a.get("src", "")
            if not src or src.lower().startswith("data:"):
                src = a.get("data-src") or a.get("data-original") or ""
        if src:
            self.imgs.append({
                "src": src,
                "alt": re.sub(r"\s+", " ", a.get("alt", "")).strip(),
                "width": a.get("width", ""),
                "height": a.get("height", ""),
            })

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1


def extract_images(html: str, base_url: str) -> list[dict[str, str]]:
    """HTML → [{"url", "alt"[, "width", "height"]}]，未 scrub、未截断（D84 PR-E）。"""
    parser = ImageExtractor()
    parser.feed(html)
    seen: dict[str, dict[str, str]] = {}
    items = [{"src": m, "alt": "", "width": "", "height": ""} for m in parser.meta] + parser.imgs
    for it in items:
        absolute = urllib.parse.urljoin(base_url, it["src"])
        parts = urllib.parse.urlsplit(absolute)
        if (parts.scheme or "").lower() not in ("http", "https"):
            continue
        url = urllib.parse.urlunsplit(parts._replace(fragment=""))
        entry = seen.get(url)
        if entry is None:
            entry = seen[url] = {"url": url, "alt": it["alt"][:ANCHOR_MAX_CHARS]}
        elif not entry["alt"] and it["alt"]:
            entry["alt"] = it["alt"][:ANCHOR_MAX_CHARS]
        for k in ("width", "height"):
            if k not in entry and _IMAGE_SIZE_ATTR.match(it[k]):
                entry[k] = it[k]
    return list(seen.values())


def cap_images(
    entries: list[dict[str, str]], secrets: tuple[str, ...]
) -> tuple[list[dict[str, str]], bool]:
    """url 与 alt 逐条 scrub + redact_all，再按条数帽 / JSON 字符帽截断。"""
    images: list[dict[str, str]] = []
    used_chars = 0
    for entry in entries:
        cleaned = {
            k: (redact_all(scrub(v), secrets) if k in ("url", "alt") else v)
            for k, v in entry.items()
        }
        size = len(json.dumps(cleaned, ensure_ascii=False))
        if len(images) >= IMAGES_MAX_COUNT or used_chars + size > IMAGES_MAX_CHARS:
            return images, True
        used_chars += size
        images.append(cleaned)
    return images, False


def clean_refs(entries: list[dict[str, str]], secrets: tuple[str, ...]) -> list[dict[str, str]]:
    """留档用：逐条 scrub + redact_all，但不截断（D100）。"""
    return [
        {k: (redact_all(scrub(v), secrets) if k in ("url", "alt", "anchor") else v) for k, v in e.items()}
        for e in entries
    ]


def extract_links(html: str, base_url: str, *, keep_unanchored: bool = False) -> list[dict[str, str]]:
    """Spec 13 §3.2 七步管线 → [{"url", "anchor"}]，未 scrub、未做清单双帽截断。"""
    parser = LinkExtractor()
    parser.feed(html)

    base_host = (urllib.parse.urlparse(base_url).hostname or "").lower()
    entries: dict[str, dict[str, str]] = {}
    for href, anchor in parser.pairs:
        absolute = urllib.parse.urljoin(base_url, href)
        parts = urllib.parse.urlsplit(absolute)
        if (parts.scheme or "").lower() not in ("http", "https"):
            continue
        url = urllib.parse.urlunsplit(parts._replace(fragment=""))
        entry = entries.get(url)
        if entry is None:
            entries[url] = {"url": url, "anchor": anchor[:ANCHOR_MAX_CHARS]}
        elif not entry["anchor"] and anchor:
            entry["anchor"] = anchor[:ANCHOR_MAX_CHARS]

    same_site: list[dict[str, str]] = []
    cross_site: list[dict[str, str]] = []
    for entry in entries.values():
        if not entry["anchor"] and not keep_unanchored:
            continue
        host = (urllib.parse.urlparse(entry["url"]).hostname or "").lower()
        (same_site if host == base_host else cross_site).append(entry)
    return same_site + cross_site


def cap_links(
    entries: list[dict[str, str]], secrets: tuple[str, ...]
) -> tuple[list[dict[str, str]], bool]:
    """逐条 scrub + redact_all，再双帽截断（条数帽或 JSON 字符帽任一触发即截断）。"""
    links: list[dict[str, str]] = []
    used_chars = 0
    truncated = False
    for entry in entries:
        cleaned = {
            "url": redact_all(scrub(entry["url"]), secrets),
            "anchor": redact_all(scrub(entry["anchor"]), secrets),
        }
        size = len(json.dumps(cleaned, ensure_ascii=False))
        if len(links) >= LINKS_MAX_COUNT or used_chars + size > LINKS_MAX_CHARS:
            truncated = True
            break
        used_chars += size
        links.append(cleaned)
    return links, truncated
