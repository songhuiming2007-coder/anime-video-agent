"""Defense-in-depth 密钥脱敏辅助模块（明文 + URL/Hex/Base64 编码变体）。

纯标准库、零仓内依赖，供 `pipeline.agent.tools.scrub_secrets` 与 `pipeline.jobs._scrub_text` /
`_ScrubbingEcho` 共用，防止通过编码转储（URL-encoding / Hex / Base64）绕过明文字符串替换。
注意：静态字符串替换无法覆盖任意解释器变换，属纵深防御层而非 OS 沙箱替代品。
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
import re
import urllib.parse

#: 生成编码变体的最小密钥长度：避免短值在编码空间造成误伤，同时覆盖全部真实 API Key / Token。
ENCODED_SECRET_MIN_LEN = 12

#: 统一脱敏占位符（与 ADR-0029 / D83 口径一致）。
REDACTED_PLACEHOLDER = "[已脱敏]"

_PCT_UPPER_RE = re.compile(r"%[0-9A-F]{2}")


def _lower_pct_escapes(encoded: str) -> str:
    return _PCT_UPPER_RE.sub(lambda m: m.group(0).lower(), encoded)


def expand_secret_variants(
    secrets: Sequence[str],
    *,
    encoded_min_len: int = ENCODED_SECRET_MIN_LEN,
) -> list[str]:
    """展开密钥及其编码变体（URL 编码、Hex、Base64），按长度降序去重返回。

    - 长度 < `encoded_min_len` 的密钥仅保留明文；
    - 长度 >= `encoded_min_len` 的密钥额外展开：
      1) URL 编码：`quote(safe="")` / `quote(safe="/")` / `quote_plus` 及其小写 `%xx`，以及全字节 `%xx`/`%XX`；
      2) Hex 编码：小写与大写十六进制；
      3) Base64 编码：标准与 URL-safe、去填充、带尾换行（`echo $KEY | base64`），
         以及 3 字节对齐的 0/1/2 偏移内核切片（至少 9 字节 = 12 字符，拦截整文件 `base64 config/*.local.json`）。
    """
    variants: set[str] = set()
    for raw_secret in secrets:
        if not raw_secret:
            continue
        variants.add(raw_secret)
        if len(raw_secret) < encoded_min_len:
            continue

        raw_bytes = raw_secret.encode("utf-8")

        # 1) URL 编码变体（含默认 quote、safe=""、quote_plus 大小写 %xx 及全字节 percent-encoding）
        for encoded in (
            urllib.parse.quote(raw_secret, safe=""),
            urllib.parse.quote(raw_secret, safe="/"),
            urllib.parse.quote_plus(raw_secret),
        ):
            if encoded and encoded != raw_secret:
                variants.add(encoded)
                low = _lower_pct_escapes(encoded)
                if low != encoded:
                    variants.add(low)
        full_pct_lower = "".join(f"%{b:02x}" for b in raw_bytes)
        variants.add(full_pct_lower)
        variants.add(full_pct_lower.upper())

        # 2) Hex 编码变体（小写 / 大写）
        hex_lower = raw_bytes.hex()
        variants.add(hex_lower)
        variants.add(hex_lower.upper())

        # 3) Base64 编码变体（标准 / URL-safe / 无填充 / 带尾换行 / 64&76 列折行 / 3 偏移对齐内核）
        for payload in (raw_bytes, raw_bytes + b"\n"):
            for b64 in (
                base64.b64encode(payload).decode("ascii"),
                base64.urlsafe_b64encode(payload).decode("ascii"),
            ):
                variants.add(b64)
                unpadded = b64.rstrip("=")
                if unpadded:
                    variants.add(unpadded)
                for width in (64, 76):
                    if len(b64) > width:
                        lines = [b64[j : j + width] for j in range(0, len(b64), width)]
                        variants.add("\n".join(lines))
                        variants.add("\r\n".join(lines))

        for skip in (0, 1, 2):
            end = skip + ((len(raw_bytes) - skip) // 3) * 3
            chunk = raw_bytes[skip:end]
            if len(chunk) >= 9:  # >= 9 bytes -> >= 12 Base64 chars (72 bits entropy)
                for cb64 in (
                    base64.b64encode(chunk).decode("ascii"),
                    base64.urlsafe_b64encode(chunk).decode("ascii"),
                ):
                    variants.add(cb64)
                    # 超长密钥在 64/76 列任意偏移折行时，至少有一段 24 字符（18 字节 / 144 bit）连续落在一行内
                    if len(cb64) > 48:
                        for j in range(0, len(cb64) - 23, 24):
                            variants.add(cb64[j : j + 24])

    return sorted(variants, key=lambda s: (-len(s), s))


def scrub_text_with_variants(text: str, variants: Sequence[str]) -> str:
    """用已预展开并按长度降序排好的变体清单替换文本中的密钥（供流式回显零重复展开）。"""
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
    """把文本中的已知密钥明文及其编码变体全部替换为 `[已脱敏]`。"""
    if not text or not secrets:
        return text
    return scrub_text_with_variants(
        text, expand_secret_variants(secrets, encoded_min_len=encoded_min_len)
    )
