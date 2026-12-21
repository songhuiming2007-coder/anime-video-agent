"""Defense-in-depth 密钥脱敏辅助模块（明文 + URL/Hex/Base64 编码变体，含大小写不敏感 Hex/%xx）。

纯标准库、零仓内依赖，供 `pipeline.agent.tools.scrub_secrets` 与 `pipeline.jobs._scrub_text` /
`_ScrubbingEcho` 共用，防止通过编码转储（URL-encoding / Hex / Base64，含混合大小写与 64/76 列折行）
绕过明文字符串替换。含孤立 UTF-16 代理字符的异常值安全降级为仅明文脱敏，绝不抛 `UnicodeEncodeError`。
注意：静态字符串替换无法覆盖任意解释器变换，属纵深防御层而非 OS 沙箱替代品。
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
from dataclasses import dataclass
import re
import urllib.parse

#: 生成编码变体的最小密钥长度：避免短值在编码空间造成误伤，同时覆盖全部真实 API Key / Token。
ENCODED_SECRET_MIN_LEN = 12

#: 统一脱敏占位符（与 ADR-0029 / D83 口径一致）。
REDACTED_PLACEHOLDER = "[已脱敏]"

_PCT_UPPER_RE = re.compile(r"%[0-9A-F]{2}")
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _lower_pct_escapes(encoded: str) -> str:
    return _PCT_UPPER_RE.sub(lambda m: m.group(0).lower(), encoded)


def _pct_to_ci_regex(encoded: str) -> str:
    """将 URL 编码串转为正则：非转义字面量保持大小写精确，所有 `%XX` 转义按大小写不敏感匹配。"""
    parts: list[str] = []
    i = 0
    n = len(encoded)
    while i < n:
        if encoded[i] == "%" and i + 2 < n and encoded[i + 1] in _HEX_CHARS and encoded[i + 2] in _HEX_CHARS:
            parts.append(f"%(?i:{encoded[i + 1 : i + 3]})")
            i += 3
        else:
            parts.append(re.escape(encoded[i]))
            i += 1
    return "".join(parts)


@dataclass(frozen=True, slots=True)
class SecretScrubber:
    """预编译纵深脱敏器：支持明文/Base64 精确替换、Hex/%xx 混合大小写正则替换与流式跨块前缀扣留。"""

    exact_variants: tuple[str, ...]
    ci_regex: re.Pattern[str] | None
    ci_lower_variants: tuple[str, ...]

    def scrub(self, text: str) -> str:
        if not text:
            return text
        for v in self.exact_variants:
            if v in text:
                text = text.replace(v, REDACTED_PLACEHOLDER)
        if self.ci_regex is not None:
            text = self.ci_regex.sub(REDACTED_PLACEHOLDER, text)
        return text

    def held_suffix(self, text: str) -> int:
        """返回 text 末尾与任意密钥明文或编码变体（含混合大小写 Hex/%xx）匹配的最长真前缀长度。"""
        if not text:
            return 0
        longest = 0
        for v in self.exact_variants:
            for n in range(min(len(v) - 1, len(text)), longest, -1):
                if text.endswith(v[:n]):
                    longest = n
                    break
        if self.ci_lower_variants:
            low = text.lower()
            for v in self.ci_lower_variants:
                for n in range(min(len(v) - 1, len(low)), longest, -1):
                    if low.endswith(v[:n]):
                        longest = n
                        break
        return longest


def build_secret_scrubber(
    secrets: Sequence[str],
    *,
    encoded_min_len: int = ENCODED_SECRET_MIN_LEN,
) -> SecretScrubber:
    """构建预编译 `SecretScrubber`（长变体优先替换，孤立代理安全降级）。"""
    exact: set[str] = set()
    # (literal_len, regex_arm, lower_prefix_candidate)
    ci_items: dict[str, tuple[int, str]] = {}
    ci_lowers: set[str] = set()

    for raw_secret in secrets:
        if not raw_secret:
            continue
        exact.add(raw_secret)
        if len(raw_secret) < encoded_min_len:
            continue

        try:
            raw_bytes = raw_secret.encode("utf-8")
        except UnicodeEncodeError:
            continue

        # 1) URL 编码（保留字面量大小写，%xx 大小写不敏感）与全字节 %xx（整串大小写不敏感）
        for encoded in (
            urllib.parse.quote(raw_secret, safe=""),
            urllib.parse.quote(raw_secret, safe="/"),
            urllib.parse.quote_plus(raw_secret),
        ):
            if encoded and encoded != raw_secret:
                arm = _pct_to_ci_regex(encoded)
                ci_items[arm] = (len(encoded), arm)
                ci_lowers.add(encoded.lower())
        full_pct_lower = "".join(f"%{b:02x}" for b in raw_bytes)
        arm_pct = f"(?i:{re.escape(full_pct_lower)})"
        ci_items[arm_pct] = (len(full_pct_lower), arm_pct)
        ci_lowers.add(full_pct_lower)

        # 2) Hex 编码（大小写不敏感，覆盖任意混合大小写绕过）
        hex_lower = raw_bytes.hex()
        arm_hex = f"(?i:{hex_lower})"
        ci_items[arm_hex] = (len(hex_lower), arm_hex)
        ci_lowers.add(hex_lower)

        # 3) Base64 编码（大小写敏感：标准 / URL-safe / 无填充 / 带尾换行 / 64&76 列折行 / 3 偏移对齐内核）
        for payload in (raw_bytes, raw_bytes + b"\n"):
            for b64 in (
                base64.b64encode(payload).decode("ascii"),
                base64.urlsafe_b64encode(payload).decode("ascii"),
            ):
                exact.add(b64)
                unpadded = b64.rstrip("=")
                if unpadded:
                    exact.add(unpadded)
                for width in (64, 76):
                    if len(b64) > width:
                        lines = [b64[j : j + width] for j in range(0, len(b64), width)]
                        exact.add("\n".join(lines))
                        exact.add("\r\n".join(lines))

        for skip in (0, 1, 2):
            end = skip + ((len(raw_bytes) - skip) // 3) * 3
            chunk = raw_bytes[skip:end]
            if len(chunk) >= 9:  # >= 9 bytes -> >= 12 Base64 chars (72 bits entropy)
                for cb64 in (
                    base64.b64encode(chunk).decode("ascii"),
                    base64.urlsafe_b64encode(chunk).decode("ascii"),
                ):
                    exact.add(cb64)
                    if len(cb64) > 48:
                        for j in range(0, len(cb64) - 23, 24):
                            exact.add(cb64[j : j + 24])

    sorted_exact = tuple(sorted(exact, key=lambda s: (-len(s), s)))
    sorted_arms = [arm for _, arm in sorted(ci_items.values(), key=lambda x: (-x[0], x[1]))]
    ci_regex = re.compile("|".join(sorted_arms)) if sorted_arms else None
    sorted_lowers = tuple(sorted(ci_lowers, key=lambda s: (-len(s), s)))
    return SecretScrubber(exact_variants=sorted_exact, ci_regex=ci_regex, ci_lower_variants=sorted_lowers)


def expand_secret_variants(
    secrets: Sequence[str],
    *,
    encoded_min_len: int = ENCODED_SECRET_MIN_LEN,
) -> list[str]:
    """展开密钥及其编码变体（URL 编码、Hex、Base64），按长度降序去重返回。"""
    scrubber = build_secret_scrubber(secrets, encoded_min_len=encoded_min_len)
    variants: set[str] = set(scrubber.exact_variants)
    for raw_secret in secrets:
        if not raw_secret or len(raw_secret) < encoded_min_len:
            continue
        try:
            raw_bytes = raw_secret.encode("utf-8")
        except UnicodeEncodeError:
            continue
        for encoded in (
            urllib.parse.quote(raw_secret, safe=""),
            urllib.parse.quote(raw_secret, safe="/"),
            urllib.parse.quote_plus(raw_secret),
        ):
            if encoded and encoded != raw_secret:
                variants.add(encoded)
                variants.add(_lower_pct_escapes(encoded))
        full_pct_lower = "".join(f"%{b:02x}" for b in raw_bytes)
        variants.add(full_pct_lower)
        variants.add(full_pct_lower.upper())
        hx = raw_bytes.hex()
        variants.add(hx)
        variants.add(hx.upper())
    return sorted(variants, key=lambda s: (-len(s), s))


def scrub_text_with_variants(text: str, variants: Sequence[str]) -> str:
    """用已预展开并按长度降序排好的变体清单替换文本中的密钥。"""
    if not text or not variants:
        return text
    for v in variants:
        if v and v in text:
            text = text.replace(v, REDACTED_PLACEHOLDER)
    return text


def scrub_text_with_secrets(
    text: str,
    secrets: Sequence[str],
    *,
    encoded_min_len: int = ENCODED_SECRET_MIN_LEN,
) -> str:
    """把文本中的已知密钥明文及其编码变体（含混合大小写 Hex/%xx 与折行 Base64）全部替换为 `[已脱敏]`。"""
    if not text or not secrets:
        return text
    return build_secret_scrubber(secrets, encoded_min_len=encoded_min_len).scrub(text)
