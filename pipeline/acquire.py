"""素材自动化搜集：抓取 / 门禁 / 登记（M2.5）。

**分层（[plan 2026-09-10 §6.1](../docs/dev/plans/2026-09-10-v2-architecture-design.md)）**：
检索与「这本画册是不是那本」这类判断是探索密集型劳动，没有机器判据——归 skill + agent；
这里只做**确定性**的三件事：

    python -m pipeline.acquire gate <文件或目录>              # 质量门禁 → 逐项判据
    python -m pipeline.acquire fetch <候选号> [--dry-run]     # 从 candidates.json 抓 → incoming/
    python -m pipeline.acquire register <文件> --pool EGOIST [--bucket MV] [--as SP19] [--waive 理由]
        → 复用 `ingest.register`（登记前强制过 intact）+ 落到 sources.json；
          不给 --as 自动取池里下一个号，图片自动转 12 s 微动视频（D59；D84 由 6 s 改 12 s）
    python -m pipeline.acquire register <文件> --to-patch <期目录>   # 挪进本期 patch_assets/
    python -m pipeline.acquire forget <候选号|incoming 里的文件>     # 台账移走一条，好重抓

这些命令由 agent 经 `run_pipeline` 发：gate 只读免卡，其余弹卡，人只批卡不敲命令（D59）。

自动化的是**抓取与初筛**，入库的最后一公里仍是显式动作（对齐「05 显式 approve」的
人机边界哲学）。`fetch` 只认人/agent 判断过并写进 `candidates.json` 的 URL，
不自己去搜任何东西。

**纯函数层与执行层分开**：判据裁决、candidates 校验、抓取器选择都是纯函数（tests 覆盖），
ffprobe / yt-dlp / curl 的调用集中在文件下半部分。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlparse

from . import ffmpeg_env, paths
from .keys import SP_MAX, SP_NUM
from .still_geometry import (  # noqa: F401  重新导出：门禁、still_argv 与测试照旧从 acquire 取
    SHOT_MAX_H_OVER_W, SHOT_MIN_FRAME_FIT,
    STILL_FILL_TOL, STILL_MARGIN, STILL_MAX_MAGNIFY, STILL_SAFE_H, STILL_SAFE_W, STILL_ZOOM_END,
    screenshot_frame_issue, still_fills, still_frame_fit, still_peak_magnify,
)
from .candidates import (
    TYPES,
    _line_of,
    candidates_path,
    canonical_media_url,
    first_seen_as,
    incoming,
    ledger_load,
    ledger_path,
    ledger_save,
    ledger_seen_urls,
    load_candidates,
    slugify,
)
from .ingest import register as ingest_register
from .ingest import intact

# ---------- 常量（每个数写为什么，E3） ----------

#: 成片是 1080p 输出，720p 是能接受的地板：再低上不了 1080p 时间线而不被看出来。
#: 老 Live 只有 720p 是常态，所以地板不设 1080p——不够 1080p 的走 enhance 通道（plan §6.2）。
RES_FLOOR = (1280, 720)
RES_TARGET = (1920, 1080)


#: `expected_dur` 是 agent 从考据页读来的声明时长（如官方 Live 全场 120 分钟），
#: 只当 WARN：撞车多半是「下到了剪辑版/精华版」，那是内容判断，不是文件坏了。
DUR_TOLERANCE = 0.05

#: 同媒质下的细分类型里，只有访谈是「没音轨就废」的：它的价值全在说话。
#: 而 live/mv **不能要求音轨**——实测本池 SP01–SP17 一共 17 条**全部无音轨**
#: （SP18 是唯一带音轨的），且 01-assets-video.md 铁律一要求池素材切片时强制 `-an` 丢弃音频：
#: 「必须有音轨」当硬判据会把本池 17/18 全拦掉，是典型的「拦了不该拦的」（S3）。
AUDIO_REQUIRED = ("interview",)

#: `.ogv`：Wikimedia Commons 的老视频多是 Ogg Theora，ffmpeg 解得了；不在表里时直链会交给 yt-dlp，
#: 落盘后又认不出产物（D140）
VIDEO_EXT = (".mp4", ".mkv", ".webm", ".mov", ".flv", ".ts", ".avi", ".ogv")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")

#: 直链判定用的后缀：命中就 curl（不经 yt-dlp），否则交给 yt-dlp 解析页面。
DIRECT_EXT = VIDEO_EXT + IMAGE_EXT + (".pdf", ".zip", ".m4v")


# ---------- 判据裁决（纯函数） ----------


@dataclass(frozen=True)
class Verdict:
    """一条判据的结果：**判据名 + 实测值 + 阈值 + 过/不过**（S1 可证伪）。

    不给光秃秃一个布尔：布尔说不清「差多少」「量的是什么」，也就没法判该不该放行。
    """

    name: str
    value: str
    threshold: str
    level: str  # PASS / WARN / FAIL
    note: str = ""

    @property
    def passed(self) -> bool:
        return self.level != "FAIL"

    def line(self, width: int = 10) -> str:
        mark = {"PASS": "✓", "WARN": "!", "FAIL": "✗"}[self.level]
        tail = f"  ← {self.note}" if self.note else ""
        return (f"{mark} {self.name:<{width}} {self.value:<26} "
                f"{self.threshold:<14}{self.level}{tail}")


TABLE_HEAD = f"  {'判据':<10} {'实测值':<26} {'阈值':<14}结论"


def _verdict(name: str, value: str, threshold: str, level: str, note: str = "") -> Verdict:
    return Verdict(name, value, threshold, level, note)


def check_video(*, kind: str, intact_ok: bool, intact_detail: str, width: int, height: int,
                has_audio: bool, audio_detail: str = "",
                duration: float | None = None,
                expected_dur: float | None = None) -> list[Verdict]:
    """视频四判据：完整性 / 分辨率 / 音轨 / 时长偏差。

    `kind` 影响两件事：音轨那一条的判决强度（见 `AUDIO_REQUIRED`），以及展示。
    参数全是**观测值**（ffprobe 与 ffmpeg 的真实输出），函数本身不碰文件——
    与 `tests/` 的「只测纯函数 + 观测值注入」对上（测试标准 2026-08-16 明示例外）。
    """
    out: list[Verdict] = []

    out.append(_verdict(
        "完整性", intact_detail, "全片解复用无截断",
        "PASS" if intact_ok else "FAIL",
        "" if intact_ok else "没下完或容器损坏，重下（.part 可续传）",
    ))

    floor_ok = width >= RES_FLOOR[0] and height >= RES_FLOOR[1]
    need_enhance = width < RES_TARGET[0] or height < RES_TARGET[1]
    out.append(_verdict(
        "分辨率", f"{width}×{height}",
        f"≥{RES_FLOOR[0]}×{RES_FLOOR[1]}",
        "PASS" if floor_ok else "FAIL",
        "低于 1080p → needs_enhance（plan §6.2 超分通道）" if floor_ok and need_enhance
        else ("" if floor_ok else "低于地板，上不了 1080p 时间线"),
    ))

    out.append(_verdict(
        "音轨", audio_detail or ("有" if has_audio else "无"),
        "必须有" if kind in AUDIO_REQUIRED else "可选",
        "PASS" if has_audio else ("FAIL" if kind in AUDIO_REQUIRED else "WARN"),
        "" if has_audio else
        ("访谈的价值全在说话，没音轨就是死素材" if kind in AUDIO_REQUIRED else
         "池素材切片时统一 -an 丢音轨（01-assets 铁律一），无音轨不构成拒收；"
         "要拿 MC/清唱原声的段落才必须有"),
    ))

    if expected_dur is None:
        # S4：拿不到能证伪的信息就不定罪。「没声明」不是「不合格」。
        out.append(_verdict("时长偏差", f"{duration:.1f}s（未声明预期）" if duration else "—",
                            "±5%", "PASS", "candidates 没写 expected_dur，跳过不判"))
    elif duration is None:
        # S4：读不出时长就不判，别把「我不知道」记成「不合格」
        out.append(_verdict("时长偏差", "ffprobe 读不出时长", "±5%", "PASS",
                            "拿不到能证伪的信息，跳过不判"))
    else:
        dev = (duration - expected_dur) / expected_dur if expected_dur else 0.0
        ok = abs(dev) <= DUR_TOLERANCE
        out.append(_verdict(
            "时长偏差", f"{duration:.1f}s vs 声明 {expected_dur:.1f}s（{dev:+.1%}）",
            f"±{DUR_TOLERANCE:.0%}", "PASS" if ok else "WARN",
            "" if ok else "多半下成了剪辑版/精华版——内容判断，交人看一眼",
        ))
    return out


def check_image(*, decoded: bool, decode_detail: str,
                width: int, height: int, is_screenshot: bool = False) -> list[Verdict]:
    """图片判据：可解码 / 峰值不放大（D123）；网页截图再核局部构图（防整页缩糊）。**别拿音轨判据去量扫图。**"""
    mag = still_peak_magnify((width, height)) if width and height else float("inf")
    ok = mag <= STILL_MAX_MAGNIFY
    need = "" if ok or mag == float("inf") else \
        f"放大 {mag:.2f} 倍会糊：原图至少要 {math.ceil(width * mag)}×{math.ceil(height * mag)}"
    vs = [
        _verdict("可解码", decode_detail, "能完整解码", "PASS" if decoded else "FAIL",
                 "" if decoded else "截断或非图片，重下"),
        _verdict("峰值放大", f"{mag:.2f}×（{width}×{height}）", f"≤{STILL_MAX_MAGNIFY:.2f}×",
                 "PASS" if ok else "FAIL", need),
    ]
    if is_screenshot:
        issue = screenshot_frame_issue((width, height)) if (decoded and width and height) else "图片未解出"
        if width and height:
            val = f"高宽比 {height / width:.2f}，成片缩放 {still_frame_fit((width, height)):.2f}×"
        else:
            val = "—"
        vs.append(_verdict(
            "局部构图", val, f"H/W≤{SHOT_MAX_H_OVER_W:g} 且缩放≥{SHOT_MIN_FRAME_FIT:g}×",
            "FAIL" if issue else "PASS", issue or "",
        ))
    return vs


_RANK = {"PASS": 0, "WARN": 1, "FAIL": 2}


def overall(vs: list[Verdict]) -> str:
    """整份素材的结论：按最重的那条判（FAIL > WARN > PASS）。

    WARN 也要能浮到整批结论上：把「有 WARN 的批」打成 PASS，就没人会去看那行 WARN 了
    （首版就是这个 bug，自己跑出来的）。
    """
    return max((v.level for v in vs), key=_RANK.__getitem__, default="PASS")


def kind_of(name: str) -> str:
    """按后缀分派素材类型（gate 的判据分派用它；具体是 live 还是 mv 只影响展示）。"""
    ext = Path(name).suffix.lower()
    if ext in IMAGE_EXT:
        return "scan"
    if ext in VIDEO_EXT:
        return "video"
    return "unknown"


# ---------- candidates.json（纯函数已下移 pipeline.candidates 并 re-export） ----------


def dup_verdicts(*, url: str, slug: str, seen_urls: set[str],
                 existing_names: set[str]) -> list[Verdict]:
    """抓取前查重：URL 抓过没有 / 同名文件在不在。

    **跨源内容级去重不建**（「换个 rip 的同一场 Live」）：那要真撞上才知道需要什么判据，
    YAGNI；本次先挡「同一条链接」「同一个文件名」这两种真会重复下几百 M 的情况。
    """
    prev = first_seen_as(url, seen_urls)      # D109：同一个视频换个链接写法也算抓过
    return [
        _verdict("URL 查重", url, "未抓过",
                 "FAIL" if prev else "PASS",
                 ("台账里已有这一条，别下第二遍" + (f"（登记为 {prev}）" if prev != url else ""))
                 if prev else ""),
        _verdict("同名查重", slug, "不撞名",
                 "FAIL" if slug in existing_names else "PASS",
                 "incoming/ 里已有同名前缀的文件" if slug in existing_names else ""),
    ]


# ---------- 抓取命令（纯函数：选工具 + 造命令 + 批量两阶段规划） ----------

#: 实测 YouTube 单连接流常被服务端限速在 ~20 KiB/s（ADR-0021 / D179），
#: 用 aria2c 多连接分段可提速约 10 倍；B 站 CDN 对高并发 Range 易 403/限流且原生满速，
#: HLS/m3u8 站点也不宜强制外挂 aria2c，因此自动分段加速限定于 YouTube 域。
_YOUTUBE_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
    "youtu.be",
})
#: aria2c 单文件分段参数（00-phase0-calibration.md §一实测值：16 连接 / 16 分段 / 1 MiB 块）
ARIA2C_ARGS = "-x 16 -s 16 -k 1M"
#: 批量并发槽位数（00-phase0-calibration.md §一实测 `-j 5`）
ARIA2C_BATCH_JOBS = 5
#: aria2c 仅接受纯 HTTP/HTTPS 直链流；HLS(m3u8)/分段 DASH 清单须回落原生 yt-dlp
_ARIA2C_HTTP_PROTOCOLS = frozenset({"", "http", "https"})
#: DASH 轨扩展名安全白名单（防恶意 info.json 借 ext 注入 aria2c -i 指令行或路径穿越）
_SAFE_EXT_RE = re.compile(r"^[a-z0-9]{1,8}$")
#: Cookie 头禁止控制字符（防 CRLF / 控制符注入）
_COOKIE_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def is_youtube_url(url: str) -> bool:
    """URL 是否属于 YouTube 域（须为 http/https 且精确主机名匹配，防非 HTTP 协议与子串伪造）。"""
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return host in _YOUTUBE_HOSTS


def aria2c_available() -> bool:
    """本机 PATH 中是否安装 `aria2c`。"""
    return shutil.which("aria2c") is not None


def pick_fetcher(url: str) -> str:
    """直链（后缀认得出来）走 curl，页面走 yt-dlp。

    curl 那条**必须带 `-C -`**：HF 权重那次教训——大文件断在中途，
    不续传就得从头再来（2026-09-11）。
    """
    ext = Path(urlparse(url).path).suffix.lower()
    return "curl" if ext in DIRECT_EXT else "yt-dlp"


def fetch_argv(url: str, dest_dir: Path, slug: str, *, yt_dlp: list[str] | None = None,
               cookies: str | None = None, has_aria2c: bool | None = None) -> list[str]:
    """要执行的抓取命令（`--dry-run` 打印的就是它）。

    cookies 是 yt-dlp 的 `--cookies-from-browser` 规格（如 `firefox:data/browser-profile-firefox`），
    来自 `cookies_spec_for`：域在 web.json browser.cookies_for 里才挂。ava 不碰 cookie 本体，
    profile 目录交给 yt-dlp 自己读（ADR-0021）。

    D179：当 `pick_fetcher(url) == "yt-dlp"`、目标为 YouTube 域且检测到本机 `aria2c` 时，
    自动附加 `--downloader aria2c --downloader-args "aria2c:-x 16 -s 16 -k 1M"` 分段提速；
    未装 `aria2c` 或非 YouTube 站点（B 站等）与直链 `curl` 静默走原生路径，不报错。
    `has_aria2c` 允许纯函数单测显式注入；为 None 时通过 `aria2c_available()` 动态探测。
    """
    if pick_fetcher(url) == "curl":
        return ["curl", "-L", "-C", "-", "--fail", "-o", str(dest_dir / f"{slug}{Path(urlparse(url).path).suffix.lower()}"), url]
    cmd = (yt_dlp or ["yt-dlp"])
    use_aria2c = (aria2c_available() if has_aria2c is None else bool(has_aria2c)) and is_youtube_url(url)
    return cmd + [
        *(["--cookies-from-browser", cookies] if cookies else []),
        "--no-playlist", "--newline", "--continue",
        *(["--downloader", "aria2c", "--downloader-args", f"aria2c:{ARIA2C_ARGS}"] if use_aria2c else []),
        "-f", "bv*+ba/b",
        "--merge-output-format", "mp4",
        "-o", str(dest_dir / f"{slug}.%(ext)s"),
        url,
    ]


@dataclass(frozen=True)
class FetchItem:
    """已过核对闸门与查重、待执行下载的候选条目。"""

    no: int
    candidate: dict
    slug: str
    url: str
    also: tuple[str, ...] = ()
    cookies: str | None = None


@dataclass(frozen=True)
class BatchPlan:
    """批量抓取执行规划：同站同 cookies 的 ≥2 条 YouTube 候选走两阶段批抓，其余逐条执行。"""

    yt_groups: tuple[tuple[str | None, tuple[FetchItem, ...]], ...]
    single_items: tuple[FetchItem, ...]


@dataclass(frozen=True)
class Aria2Stream:
    """aria2c `-i` 输入文件中的单条直链下载任务。"""

    url: str
    out_dir: Path
    out_name: str
    headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ResolvedItemPlan:
    """单条 `.info.json` 经纯函数解析后的 Stage 2 下载与混流方案。"""

    streams: tuple[Aria2Stream, ...]
    final_path: Path
    merge_inputs: tuple[Path, Path] | None = None
    fallback_reason: str | None = None


def plan_fetch_batch(items: Sequence[FetchItem], *, has_aria2c: bool) -> BatchPlan:
    """规划多候选下载路径（D179）：

    - `has_aria2c=False` 时全部回落逐条执行（原生 `yt-dlp` / `curl`）；
    - `has_aria2c=True` 时，将 YouTube 页面候选按 `cookies` 规格分组：
      组内 ≥2 条走单会话 `yt-dlp --skip-download --write-info-json` 共用 JS 求解缓存 +
      `aria2c` 并发拉取；单条 YouTube 仍走单次 `fetch_argv`（已自带 `--downloader aria2c`，
      省去拆两阶段开销）；B 站与直链 `curl` 保持逐条执行不受影响。
    """
    if not has_aria2c:
        return BatchPlan(yt_groups=(), single_items=tuple(items))

    buckets: dict[str | None, list[FetchItem]] = {}
    order: list[str | None] = []
    non_yt: list[FetchItem] = []
    for item in items:
        if pick_fetcher(item.url) == "yt-dlp" and is_youtube_url(item.url):
            if item.cookies not in buckets:
                buckets[item.cookies] = []
                order.append(item.cookies)
            buckets[item.cookies].append(item)
        else:
            non_yt.append(item)

    yt_groups: list[tuple[str | None, tuple[FetchItem, ...]]] = []
    singles: list[FetchItem] = []
    for ck in order:
        grp = buckets[ck]
        if len(grp) >= 2:
            yt_groups.append((ck, tuple(grp)))
        else:
            singles.extend(grp)
    singles.extend(non_yt)
    return BatchPlan(yt_groups=tuple(yt_groups), single_items=tuple(singles))


def batch_resolve_argv(
    urls_file: Path,
    info_dir: Path,
    *,
    yt_dlp: list[str] | None = None,
    cookies: str | None = None,
) -> list[str]:
    """两阶段批抓 Stage 1：单会话 `yt-dlp --skip-download --write-info-json --no-clean-info-json` 共用 JS 求解缓存。

    必须传 `--no-clean-info-json`：yt-dlp 默认 `clean_infojson=True` 会在落盘前剔除
    `requested_formats` 与 `original_url`，导致 DASH 双流直链无法供 Stage 2 提取。
    """
    cmd = yt_dlp or ["yt-dlp"]
    return cmd + [
        *(["--cookies-from-browser", cookies] if cookies else []),
        "--no-playlist",
        "--skip-download",
        "--write-info-json",
        "--no-clean-info-json",
        "--ignore-errors",
        "-f", "bv*+ba/b",
        "-o", str(info_dir / "%(id)s.%(ext)s"),
        "-a", str(urls_file),
    ]


def aria2c_batch_argv(input_file: Path, *, jobs: int = ARIA2C_BATCH_JOBS) -> list[str]:
    """两阶段批抓 Stage 2：`aria2c` 并发多连接分段拉取命令（`--no-conf=true` 隔绝本机全局配置）。"""
    if jobs < 1:
        raise ValueError(f"jobs 必须 ≥1，收到 {jobs}")
    return [
        "aria2c",
        "--no-conf=true",
        "-j", str(jobs),
        "-x", "16",
        "-s", "16",
        "-k", "1M",
        "--continue=true",
        "--auto-file-renaming=false",
        "--allow-overwrite=true",
        "--console-log-level=warn",
        "--summary-interval=0",
        "-i", str(input_file),
    ]


def batch_mux_argv(video_path: Path, audio_path: Path, out_path: Path) -> list[str]:
    """DASH 双流无损混流命令（显式 `-map 0:v:0 -map 1:a:0` + `-c copy`，mp4 附 `+faststart`）。"""
    argv = [
        ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-v", "error", "-y",
        "-i", str(video_path),
        "-i", str(audio_path),
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-c", "copy",
    ]
    if out_path.suffix.lower() == ".mp4":
        argv += ["-movflags", "+faststart"]
    argv.append(str(out_path))
    return argv


def _is_http_direct_format(fmt: dict) -> bool:
    url = str(fmt.get("url") or "").strip()
    if not url or any(ch.isspace() for ch in url):
        return False
    # 分段流（DASH/HLS fragments）不能当作单文件直链交给 aria2c
    if fmt.get("fragments"):
        return False
    scheme = urlparse(url).scheme.lower()
    if scheme not in ("http", "https"):
        return False
    proto = str(fmt.get("protocol") or "").strip().lower()
    return proto in _ARIA2C_HTTP_PROTOCOLS


def _cookie_domain_matches(cookie_domain: str, target_host: str) -> bool:
    """RFC 6265 §5.1.3 域匹配（纯函数）：防止 `.youtube.com` 凭据跨站泄漏至 `googlevideo.com`。"""
    cd = cookie_domain.strip().lstrip(".").lower()
    th = target_host.strip().lower()
    if not cd or not th:
        return False
    return th == cd or th.endswith("." + cd)


def _cookie_path_matches(cookie_path: str, target_path: str) -> bool:
    """RFC 6265 §5.1.4 路径匹配（纯函数）。"""
    cp = cookie_path.strip()
    if not cp:
        return True
    tp = target_path or "/"
    if tp == cp:
        return True
    prefix = cp if cp.endswith("/") else cp + "/"
    return tp.startswith(prefix)


def _sanitize_cookie_header(
    raw_cookies: str,
    *,
    target_url: str = "",
    allow_unscoped: bool = True,
) -> str:
    """将 yt-dlp `cookies` 字段（`LenientSimpleCookie` 编码的 Set-Cookie 串）解码并按目标域过滤为
    RFC 6265 HTTP `Cookie:` 值（纯函数，D179 P1-2）。

    1. 使用 `yt_dlp.cookies.LenientSimpleCookie`（缺依赖时退回 `http.cookies.SimpleCookie`）
       正确解码双引号与八进制转义（如 `PREF="f1=50000000"`、`WEIRD="a\\073b=1\\054c"`），
       同时兼容含 `==` 的真实 YouTube Cookie 值；
    2. 严格按 `Domain` / `Path` / `Secure` 核对 `target_url`：绝不将 `root["cookies"]` 中的
       `.youtube.com` 主站凭据发往 `googlevideo.com` 等第三方 CDN（防 GHSA-v8mc-9377-rwjj）。
    """
    if not raw_cookies or not raw_cookies.strip():
        return ""
    try:
        from yt_dlp.cookies import LenientSimpleCookie

        jar = LenientSimpleCookie()
    except ImportError:
        from http.cookies import SimpleCookie

        jar = SimpleCookie()
    try:
        jar.load(raw_cookies)
    except Exception:
        return ""

    parsed = urlparse(target_url) if target_url else None
    target_host = (parsed.hostname or "").lower() if parsed else ""
    target_path = (parsed.path or "/") if parsed else "/"
    target_is_https = (parsed.scheme.lower() == "https") if parsed else False

    pairs: list[str] = []
    seen_names: set[str] = set()
    for morsel in jar.values():
        ks = str(morsel.key).strip()
        vs = str(morsel.value)
        if not ks or any(ch.isspace() for ch in ks):
            continue
        if _COOKIE_CTRL_RE.search(ks) or _COOKIE_CTRL_RE.search(vs):
            continue
        if target_url:
            if morsel.get("secure") and not target_is_https:
                continue
            dom = str(morsel.get("domain") or "").strip()
            if dom:
                if not _cookie_domain_matches(dom, target_host):
                    continue
            elif not allow_unscoped:
                continue
            cpath = str(morsel.get("path") or "").strip()
            if cpath and not _cookie_path_matches(cpath, target_path):
                continue
        if ks in seen_names:
            continue
        seen_names.add(ks)
        pairs.append(f"{ks}={vs}")
    return "; ".join(pairs)


def _extract_format_headers(fmt: dict, root: dict) -> tuple[tuple[str, str], ...]:
    fmt_hdrs = fmt.get("http_headers")
    raw = fmt_hdrs if (isinstance(fmt_hdrs, dict) and fmt_hdrs) else root.get("http_headers")
    headers: list[tuple[str, str]] = []
    has_cookie = False
    if isinstance(raw, dict):
        for k, v in raw.items():
            ks, vs = str(k).strip(), str(v).strip()
            if not ks or not vs or "\r" in ks or "\n" in ks or "\r" in vs or "\n" in vs:
                continue
            if ks.lower() == "cookie":
                has_cookie = True
            headers.append((ks, vs))
    target_url = str(fmt.get("url") or "").strip()
    if not has_cookie:
        fmt_ck = fmt.get("cookies")
        root_ck = root.get("cookies")
        cleaned = ""
        if isinstance(fmt_ck, str) and fmt_ck.strip():
            cleaned = _sanitize_cookie_header(fmt_ck, target_url=target_url, allow_unscoped=True)
        elif isinstance(root_ck, str) and root_ck.strip():
            # root["cookies"] 归属主站页（如 youtube.com），仅当显式 Domain 匹配流主机或 fmt is root 时才发送
            cleaned = _sanitize_cookie_header(root_ck, target_url=target_url, allow_unscoped=(fmt is root))
        if cleaned:
            headers.append(("Cookie", cleaned))
    return tuple(headers)


def _mux_container_ext(v_ext: str, a_ext: str) -> str:
    """按视频/音频轨后缀选择零转码 `-c copy` 容器（均在 `VIDEO_EXT` 白名单内）。"""
    if v_ext in ("mp4", "m4v") and a_ext in ("m4a", "mp4", "aac"):
        return ".mp4"
    if v_ext == "webm" and a_ext == "webm":
        return ".webm"
    return ".mkv"


def extract_aria2c_plan(
    info: dict,
    *,
    slug: str,
    work_dir: Path,
    dest_dir: Path,
) -> ResolvedItemPlan:
    """将单条 yt-dlp `.info.json` 转为 Stage 2 `aria2c` 下载与可选混流方案。

    不适合 `aria2c` 的流（如 HLS `m3u8_native`、分段 DASH 清单、缺直链或异常后缀）
    不强行拉取，通过 `fallback_reason` 显式指示回落单条原生 `yt-dlp`。
    """
    if not slug or "/" in slug or "\\" in slug or ".." in slug or "\r" in slug or "\n" in slug:
        return ResolvedItemPlan(
            streams=(),
            final_path=dest_dir / "fallback.mp4",
            fallback_reason="输出文件名 slug 含非法路径或换行字符，回落原生 yt-dlp",
        )
    req_fmts = info.get("requested_formats")
    if isinstance(req_fmts, list) and req_fmts:
        if len(req_fmts) != 2 or not all(isinstance(f, dict) for f in req_fmts):
            return ResolvedItemPlan(
                streams=(),
                final_path=dest_dir / f"{slug}.mp4",
                fallback_reason=f"非双流 DASH 格式（{len(req_fmts)} 路流），回落原生 yt-dlp",
            )
        f0, f1 = req_fmts[0], req_fmts[1]
        if not (_is_http_direct_format(f0) and _is_http_direct_format(f1)):
            protos = "/".join(str(f.get("protocol") or "?") for f in req_fmts)
            return ResolvedItemPlan(
                streams=(),
                final_path=dest_dir / f"{slug}.mp4",
                fallback_reason=f"流协议（{protos}）或分段格式不支持 aria2c 分段直拉，回落原生 yt-dlp",
            )
        # 区分视频轨与音频轨（不假设 requested_formats 永远是 [video, audio]）
        if f0.get("vcodec") == "none" and f1.get("vcodec") != "none":
            v_fmt, a_fmt = f1, f0
        else:
            v_fmt, a_fmt = f0, f1
        v_ext = (str(v_fmt.get("ext") or "mp4").lower().lstrip(".")) or "mp4"
        a_ext = (str(a_fmt.get("ext") or "m4a").lower().lstrip(".")) or "m4a"
        if not (_SAFE_EXT_RE.fullmatch(v_ext) and _SAFE_EXT_RE.fullmatch(a_ext)):
            return ResolvedItemPlan(
                streams=(),
                final_path=dest_dir / f"{slug}.mp4",
                fallback_reason="DASH 流后缀含非法字符，拒绝写入 aria2c 清单并回落原生 yt-dlp",
            )
        v_name = f"{slug}.video.{v_ext}"
        a_name = f"{slug}.audio.{a_ext}"
        out_ext = _mux_container_ext(v_ext, a_ext)
        return ResolvedItemPlan(
            streams=(
                Aria2Stream(
                    url=str(v_fmt["url"]).strip(),
                    out_dir=work_dir,
                    out_name=v_name,
                    headers=_extract_format_headers(v_fmt, info),
                ),
                Aria2Stream(
                    url=str(a_fmt["url"]).strip(),
                    out_dir=work_dir,
                    out_name=a_name,
                    headers=_extract_format_headers(a_fmt, info),
                ),
            ),
            final_path=dest_dir / f"{slug}{out_ext}",
            merge_inputs=(work_dir / v_name, work_dir / a_name),
        )

    if not _is_http_direct_format(info):
        proto = str(info.get("protocol") or "未知")
        return ResolvedItemPlan(
            streams=(),
            final_path=dest_dir / f"{slug}.mp4",
            fallback_reason=f"单流协议（{proto}）或分段格式不支持 aria2c 分段直拉，回落原生 yt-dlp",
        )
    ext = (str(info.get("ext") or "mp4").lower().lstrip(".")) or "mp4"
    if not _SAFE_EXT_RE.fullmatch(ext) or f".{ext}" not in VIDEO_EXT:
        return ResolvedItemPlan(
            streams=(),
            final_path=dest_dir / f"{slug}.mp4",
            fallback_reason=f"单流后缀 .{ext} 不在视频白名单，回落原生 yt-dlp",
        )
    out_name = f"{slug}.{ext}"
    return ResolvedItemPlan(
        streams=(
            Aria2Stream(
                url=str(info["url"]).strip(),
                out_dir=work_dir,
                out_name=out_name,
                headers=_extract_format_headers(info, info),
            ),
        ),
        final_path=dest_dir / out_name,
        merge_inputs=None,
    )


def format_aria2c_input(streams: Sequence[Aria2Stream]) -> str:
    """序列化 `aria2c -i` 输入文件文本（纯函数，严格防换行/制表符指令注入，敏感 Cookie 仅落临时目录不进日志）。"""
    lines: list[str] = []
    for st in streams:
        if not st.url or any(ch.isspace() for ch in st.url):
            raise ValueError(f"aria2c URL 含非法空白或控制字符: {st.url!r}")
        out_dir_s = str(st.out_dir)
        if "\r" in out_dir_s or "\n" in out_dir_s:
            raise ValueError(f"aria2c dir 含非法换行符: {out_dir_s!r}")
        if (
            not st.out_name
            or "\r" in st.out_name
            or "\n" in st.out_name
            or "/" in st.out_name
            or "\\" in st.out_name
            or ".." in st.out_name
        ):
            raise ValueError(f"aria2c out 含非法路径或换行符: {st.out_name!r}")
        lines.append(st.url)
        lines.append(f"  dir={out_dir_s}")
        lines.append(f"  out={st.out_name}")
        for k, v in st.headers:
            if "\r" in k or "\n" in k or "\r" in v or "\n" in v:
                raise ValueError(f"aria2c header 含非法换行符: {k!r}")
            lines.append(f"  header={k}: {v}")
    return "\n".join(lines) + ("\n" if lines else "")


def match_info_for_item(url: str, info_docs: Sequence[dict]) -> dict | None:
    """将候选 URL 与 Stage 1 产出的 `.info.json` 列表配对（规范形优先，兼容短链/参数归一）。"""
    want_canon = canonical_media_url(url)
    for doc in info_docs:
        orig = str(doc.get("original_url") or "")
        page = str(doc.get("webpage_url") or "")
        if url in (orig, page):
            return doc
        if orig and canonical_media_url(orig) == want_canon:
            return doc
        if page and canonical_media_url(page) == want_canon:
            return doc
        vid = str(doc.get("id") or "").strip()
        if vid and want_canon == f"youtube:{vid}":
            return doc
    return None


# ---------- 可得性探针（只解析不下载，弹卡；B2，2026-10-10） ----------

PROBE_TIMEOUT_S = 150   # yt-dlp -J 解析大站慢一点正常；curl HEAD 由 --max-time 30 自控
# 登录态缺失与 YouTube EJS/JS 求解失败的 stderr 特征：命中只改提示语，stderr 原文永远照打（S9）
_LOGIN_HINTS = ("sign in", "log in", "login", "ログイン", "members", "会员", "付费")
_EJS_HINTS = (
    "addondisposecallback",
    "no supported javascript runtime",
    "challenge solving failed",
    "signature extraction failed",
    "sig function possibilities",
    "js challenge failed",
    "n challenge failed",
    "ejs challenge failed",
)
# 仅在 yt-dlp-ejs 与明确失败关键词同行/共现时归因，避免正常的
# `[jsc:deno] Solving JS challenges using deno (yt-dlp-ejs 0.9.0)` 信息行触发误报（P1-7）
_EJS_FAIL_RE = re.compile(
    r"yt-dlp-ejs[^\n]*(?:fail|error|missing|not found|unsupported|outdated)"
    r"|(?:fail|error|missing|not found|unsupported|outdated)[^\n]*yt-dlp-ejs",
    re.I,
)


def _match_ytdlp_hint_text(text: str) -> str:
    low = text.casefold()
    if any(m in low for m in _LOGIN_HINTS):
        return "（疑似需要登录态：先把该站域加进 web.json browser.cookies_for 并 browser 登录）"
    if any(m in low for m in _EJS_HINTS) or _EJS_FAIL_RE.search(text):
        return (
            "（疑似 YouTube JS/EJS 签名求解失败：先查 `deno --version` 与项目内 `yt-dlp-ejs`，"
            "若 YouTube 更换 player 脚本，请按 docs/dev/DEPENDENCY-SOP.md 升级 `yt-dlp[default]` 并重跑探针）"
        )
    return ""


def _ytdlp_error_hint(err: str) -> str:
    """按 yt-dlp stderr 归因常见外部依赖故障（纯函数）：`ERROR:` 行严格优先于 `WARNING:` / 信息行。"""
    if not err:
        return ""
    error_lines: list[str] = []
    other_lines: list[str] = []
    for ln in err.splitlines():
        if ln.lstrip().casefold().startswith("error:"):
            error_lines.append(ln)
        else:
            other_lines.append(ln)
    if error_lines:
        hint = _match_ytdlp_hint_text("\n".join(error_lines))
        if hint:
            return hint
    return _match_ytdlp_hint_text("\n".join(other_lines))


def yt_dlp_runtime_status(
    *,
    find_spec=None,
    which=None,
) -> dict[str, object]:
    """探测本机 yt-dlp / yt-dlp-ejs / deno / aria2c 运行时能力（供 preflight 与故障诊断消费）。"""
    _find = importlib.util.find_spec if find_spec is None else find_spec
    _which = shutil.which if which is None else which
    in_venv = _find("yt_dlp") is not None
    has_ejs = _find("yt_dlp_ejs") is not None
    ver = ""
    if in_venv:
        try:
            import yt_dlp.version

            ver = str(getattr(yt_dlp.version, "__version__", "") or "")
        except Exception:
            ver = ""
    return {
        "yt_dlp_in_venv": in_venv,
        "yt_dlp_path": _which("yt-dlp"),
        "yt_dlp_version": ver,
        "yt_dlp_ejs": has_ejs,
        "deno": _which("deno"),
        "aria2c": _which("aria2c"),
    }


def parse_nos(text: str | int | Sequence[str | int], total: int) -> list[int]:
    """「3」/「1,3,5」/「["1", "2", "3"]」/「all」→ 候选号列表（保序去重）；越界、空、非数字都 SystemExit。"""
    if isinstance(text, (list, tuple)):
        raw = ",".join(str(x) for x in text)
    else:
        raw = str(text)
    t = raw.strip().lower()
    if t == "all":
        return list(range(1, total + 1))
    out: list[int] = []
    for part in t.split(","):
        part = part.strip()
        if not part.isdigit():
            raise SystemExit(f"FAIL 候选号只认 数字/逗号/all，收到 {part!r}")
        n = int(part)
        if not 1 <= n <= total:
            raise SystemExit(f"FAIL 候选号 {n} 超出范围（1–{total}）")
        if n not in out:
            out.append(n)
    if not out:
        raise SystemExit("FAIL 没给候选号")
    return out


def probe_argv(url: str, *, yt_dlp: list[str] | None = None, cookies: str | None = None) -> list[str]:
    """解析不下载：直链 curl HEAD（跟随重定向）；页面 yt-dlp -s -J（--no-cache-dir，零落盘）。"""
    if pick_fetcher(url) == "curl":
        return ["curl", "-sSIL", "--max-time", "30", url]
    cmd = (yt_dlp or ["yt-dlp"])
    return cmd + [*(["--cookies-from-browser", cookies] if cookies else []),
                  "-s", "-J", "--no-playlist", "--no-cache-dir", url]


def _probe_curl_report(proc) -> bool:
    """curl -sSIL 的输出：末次状态码 + 类型 + 长度。2xx/3xx 收尾才算可解析。"""
    out = proc.stdout or ""
    status = re.findall(r"^HTTP/\S+\s+(\d+)", out, re.M)
    if proc.returncode != 0 or not status:
        tail = (proc.stderr or out).strip().splitlines()[-5:]
        print(f"  → 失败（curl 退出码 {proc.returncode}）：" + " / ".join(tail))
        return False
    ctype = re.findall(r"(?im)^content-type:\s*(\S+)", out)
    clen = re.findall(r"(?im)^content-length:\s*(\d+)", out)
    size = f"，{int(clen[-1]) / 1048576:.1f} MB" if clen else ""
    ok = status[-1][0] in "23"
    print(f"  → {'可解析' if ok else '失败'}：HTTP {status[-1]}"
          f"{('，' + ctype[-1]) if ctype else ''}{size}")
    return ok


def _probe_ytdlp_report(proc, c: dict) -> bool:
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        tail = " / ".join(err.splitlines()[-5:])
        hint = _ytdlp_error_hint(err)
        print(f"  → 失败（yt-dlp 退出码 {proc.returncode}）{hint}：{tail}")
        return False
    try:
        doc = json.loads(proc.stdout)
    except ValueError:
        print(f"  → 失败：输出不是 JSON：{(proc.stdout or '')[:200]}")
        return False
    fmts = doc.get("formats") or []
    heights = [f.get("height") for f in fmts if isinstance(f, dict) and isinstance(f.get("height"), (int, float))]
    dur = doc.get("duration")
    line = f"  → 可解析：《{doc.get('title', '—')}》，时长 {int(dur)}s" if isinstance(dur, (int, float)) \
        else f"  → 可解析：《{doc.get('title', '—')}》，时长未报"
    exp = c.get("expected_dur")
    if isinstance(dur, (int, float)) and isinstance(exp, (int, float)) and exp:
        delta = abs(dur - exp) / exp * 100
        line += f"（声明 {exp}s，偏差 {delta:.1f}%）" + (" ⚠ 超 5%，gate 会 WARN" if delta > 5 else "")
    line += f"；{len(fmts)} 种格式" + (f"、最高 {int(max(heights))}p" if heights else "")
    print(line)
    return True


def _probe_one(c: dict) -> bool:
    url = c["url"]
    yt_dlp = yt_dlp_argv() if pick_fetcher(url) == "yt-dlp" else None
    cookies = None
    if yt_dlp:
        from pipeline.agent.web_browser import cookies_spec_for
        cookies = cookies_spec_for(url)
    argv = probe_argv(url, yt_dlp=yt_dlp, cookies=cookies)
    print("  执行：" + " ".join(argv))
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=PROBE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        print(f"  → 失败：{PROBE_TIMEOUT_S}s 超时")
        return False
    return _probe_curl_report(proc) if pick_fetcher(url) == "curl" else _probe_ytdlp_report(proc, c)


def cmd_probe(no: str) -> int:
    """可得性探针：提案后、fetch 前先探一遍（死链/要登录/画质/时长偏差提前曝光）。"""
    cp = candidates_path()
    if not cp.exists():
        raise SystemExit(f"FAIL 没有候选清单 {cp}——先按 skills/acquire-assets/SKILL.md 检索并写出它")
    cands = load_candidates(cp.read_text(encoding="utf-8"))
    idxs = parse_nos(no, len(cands))
    fails = 0
    for i in idxs:
        c = cands[i - 1]
        print(f"\n候选 #{i} {c['title']}\n  {c['url']}")
        fails += 0 if _probe_one(c) else 1
    print(f"\n探针整批：{len(idxs) - fails}/{len(idxs)} 可解析" + (f"，{fails} 失败" if fails else ""))
    return 1 if fails else 0


def register_key(text: str) -> int:
    """`--as SP19` → 19。只收规范形（两位补零或三位，ADR-0010 决策二 / D127），别让手输自由发挥。"""
    m = re.fullmatch(rf"SP({SP_NUM})", text.strip())
    if not m:
        raise SystemExit(f"FAIL 集键必须形如 SP19 或 SP100（两位补零，满 99 进三位），收到 {text!r}")
    return int(m.group(1))


#: `(?!\d)`：`SP10-a.mp4` 与 `SP100-b.mp4` 各认各的，`SP10` 不吃掉 `SP100` 的前缀
_SP_PREFIX = re.compile(rf"^SP({SP_NUM})(?!\d)")


#: 企划 SP 池的标准一级分桶（docs/runbook/00-phase0-calibration.md §三）。
#: 校验器只限制「合法单级目录名」而不锁死枚举，方便未来企划按需扩桶；此表供帮助信息与 README 排序用。
RAW_BUCKETS = ("MV", "现场-Live", "动画-OPED", "空镜-BRoll", "静图-盘面扫图", "静图-史料截图", "_未归类")
_BUCKET_BAD = re.compile(r'[/\\:*?"<>|]')


def validate_bucket(name: str) -> str:
    """校验素材池一级分桶名：拒绝空串、隐藏目录、路径分隔符与非法文件名字符。"""
    clean = name.strip()
    if not clean or clean in (".", "..") or clean.startswith(".") or _BUCKET_BAD.search(clean):
        raise SystemExit(
            f"FAIL 分桶名不合法：{name!r}（须为单级目录名，不含路径分隔符或非法字符；"
            f"标准桶：{' / '.join(RAW_BUCKETS)}）"
        )
    return clean


def next_key(registered: set[str], raw_names: list[str]) -> int:
    """池里下一个空号：已登记集键与 `raw/<池>/` 里文件名前缀的最大号 +1（D59）。

    两处都看：只看 sources.json 会撞上「文件挪进来了、登记失败」留下的同号文件。
    空池从 1 起；满 99 进三位（D127），到 SP_MAX 报错。
    """
    nums = [int(m.group(1)) for k in registered if (m := re.fullmatch(rf"SP({SP_NUM})", k))]
    nums += [int(m.group(1)) for n in raw_names if (m := _SP_PREFIX.match(n))]
    nxt = max(nums, default=0) + 1
    if nxt > SP_MAX:
        raise SystemExit(f"FAIL 池里已到 SP{SP_MAX}，集键最多三位（ADR-0010 决策二）——换一个池名或人定怎么扩")
    return nxt


#: 扫图转微动视频（`01-assets-video.md` 铁律三：1920×1080 / yuv420p / 帧率 / 无音轨，四样锁死，
#: 否则 concat 时 `parameters do not match` 整片崩）。帧率与成片同源（render.FPS 的同一个配置键）。
#: 12 s = 微单元上限（skill §8.1 的 8–12 s）：一张图撑满一个微单元全程在动；更长的段由锚点段
#: 尾帧定格补（`ok_extended`，≤8 s，ADR-0011 决策 4）。D84 前是 6 s，放进 8–12 s 的段后半截定格。
STILL_SECONDS = 12.0
STILL_FPS = paths.conf("video.fps", "24000/1001")




def still_argv(src: Path, dest: Path, size: tuple[int, int] | None = None,
               pad: str = "0xffffff") -> list[str]:
    """图片 → STILL_SECONDS 秒缓推视频的 ffmpeg 命令（纯函数，测试与 `--dry-run` 看的就是它）。

    横屏截图（`still_fills`）：放大铺满再居中裁（不留黑边）。其余（图表、方图、扁长图）：缩进安全框、
    用 `pad` 色补边到 1920×1080——底色由 `still_to_clip` 取图片四角颜色（人选 C：白底图表补出来是白边，
    看不出接缝）。两种都缓推 1.0→STILL_ZOOM_END、末帧刚好到顶；`-n` 不覆盖已有文件。
    单张输入不加 `-loop`：zoompan 对一帧输入恰好产出 `d` 帧，再用 `-frames:v` 钉死帧数。
    """
    num, _, den = STILL_FPS.partition("/")
    frames = round(STILL_SECONDS * int(num) / int(den or 1))
    # 按输出帧号 `on`（0 起）算缩放，不靠上一帧 zoom 累加：第 0 帧 1.0，第 frames-1 帧刚好 STILL_ZOOM_END
    step = (STILL_ZOOM_END - 1.0) / max(frames - 1, 1)
    if still_fills(size):
        fit = "scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,"
    else:
        fit = (f"scale={STILL_SAFE_W}:{STILL_SAFE_H}:force_original_aspect_ratio=decrease,"
               f"pad=1920:1080:(ow-iw)/2:(oh-ih)/2:{pad},setsar=1,")
    vf = (fit + f"zoompan=z='1+{step:.8f}*on':d={frames}:x='iw/2-(iw/zoom/2)':"
          f"y='ih/2-(ih/zoom/2)':s=1920x1080:fps={STILL_FPS}")
    return [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-v", "error", "-n", "-i", str(src),
            "-vf", vf, "-frames:v", str(frames), "-r", STILL_FPS,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(dest)]


def still_look(src: Path) -> tuple[tuple[int, int], str]:
    """图片尺寸与补边色（四角像素取平均，`0xRRGGBB`）。先按 EXIF Orientation 转正再读取——
    竖拍实物照（EXIF 6/8 等）若不转正，ffmpeg 对 PNG/JPG 会把竖图当横图铺满放倒 90°。"""
    from PIL import Image, ImageOps

    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        rgb = im.convert("RGB")
        w, h = rgb.size
        inset = max(0, min(2, w - 1, h - 1))
        corners = [rgb.getpixel((x, y)) for x in (inset, w - 1 - inset) for y in (inset, h - 1 - inset)]
    avg = tuple(round(sum(c[i] for c in corners) / 4) for i in range(3))
    return (w, h), "0x%02x%02x%02x" % avg


def still_to_clip(src: Path, dest: Path) -> Path:
    """执行 `still_argv`；若原图含非 1 的 EXIF Orientation，先转正写入临时图再转视频。"""
    import tempfile
    from PIL import Image, ImageOps

    size, pad = still_look(src)
    with Image.open(src) as im:
        orient = im.getexif().get(274, 1)
    if orient not in (None, 1):
        with tempfile.TemporaryDirectory() as tmp:
            upright = Path(tmp) / f"{src.stem}_upright.png"
            with Image.open(src) as im:
                ImageOps.exif_transpose(im).save(upright)
            proc = subprocess.run(still_argv(upright, dest, size=size, pad=pad),
                                  capture_output=True, text=True)
    else:
        proc = subprocess.run(still_argv(src, dest, size=size, pad=pad),
                              capture_output=True, text=True)
    if proc.returncode != 0:
        dest.unlink(missing_ok=True)
        raise SystemExit(f"FAIL 图片转视频失败（ffmpeg 退出码 {proc.returncode}）：{src.name}\n"
                         f"     {proc.stderr.strip()[:300]}")
    return dest


# ---------- 执行层：ffprobe ----------


def probe_media(path: Path) -> dict:
    """ffprobe 一次拿全：视频流尺寸、有没有音轨、时长、编码名。

    `-count_frames` 之类不要：大文件上太慢，判据不需要逐帧数。
    打不开的返回 `{"error": 工具原文}`，由调用方判 FAIL——**不抛异常**：
    批量 gate 里一个坏文件不该打断整批（E10）。
    """
    proc = subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-show_streams", "-show_format",
         "-of", "json", str(path)],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return {"error": (proc.stderr.strip().splitlines() or [f"退出码 {proc.returncode}"])[0][:60]}
    out = proc.stdout
    d = json.loads(out)
    v = next((s for s in d.get("streams", []) if s.get("codec_type") == "video"), None)
    if v is None:
        raise ValueError("没有视频流")
    a = next((s for s in d.get("streams", []) if s.get("codec_type") == "audio"), None)
    return {
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "has_audio": a is not None,
        "audio_detail": (f"有（{a.get('codec_name')} {a.get('channels') or '?'}ch）" if a else "无音轨"),
        "duration": float(d.get("format", {}).get("duration") or 0) or None,
        "vcodec": v.get("codec_name") or "?",
    }


def probe_image(path: Path) -> dict:
    """图片解码 + 尺寸（Pillow 已在依赖里，按 EXIF 转正后取真实显示宽高）。"""
    from PIL import Image, ImageOps

    try:
        with Image.open(path) as im:
            im.load()
            fmt, mode = im.format, im.mode
            tr = ImageOps.exif_transpose(im)
            return {"decoded": True, "detail": f"解出 {fmt} {mode}",
                    "width": tr.width, "height": tr.height}
    except Exception as e:  # Pillow 的异常类型按格式各不相同，一律记「解不开」
        return {"decoded": False, "detail": f"{type(e).__name__}: {e}"[:40],
                "width": 0, "height": 0}


# ---------- 执行层：台账（已下移 pipeline.candidates 并 re-export） ----------


# ---------- 三个子命令 ----------


def cmd_gate(target: Path, *, expected_dur: float | None = None) -> int:
    """逐文件打印判据表。有 FAIL 退出码 1（S9：退出码也算不合格）。"""
    files: list[Path] = []
    if target.is_dir():
        files = sorted(f for f in target.iterdir()
                       if f.suffix.lower() in VIDEO_EXT + IMAGE_EXT)
        if not files:
            raise SystemExit(f"FAIL {target} 里没有可判的视音频或图片文件")
    else:
        files = [target]

    entries = ledger_load()
    worst = "PASS"
    for f in files:
        led = next((e for e in entries if Path(e.get("file", "")).name == f.name), None)
        t = (led or {}).get("type") or kind_of(f.name)
        exp = expected_dur if expected_dur is not None else (led or {}).get("expected_dur")
        print(f"\n素材 {f}（类型 {t}）")
        if kind_of(f.name) == "scan":
            p = probe_image(f)
            vs = check_image(decoded=p["decoded"], decode_detail=p["detail"],
                             width=p["width"], height=p["height"],
                             is_screenshot=(led or {}).get("source") == "screenshot")
        elif kind_of(f.name) == "video":
            p = probe_media(f)
            if "error" in p:
                vs = [_verdict("可打开", p["error"], "ffprobe 能读", "FAIL",
                               "不是视频流或容器坏了")]
            else:
                ok, detail = intact(f)
                vs = check_video(kind=t if t in TYPES else "video",
                                 intact_ok=ok, intact_detail=detail, width=p["width"],
                                 height=p["height"], has_audio=p["has_audio"],
                                 audio_detail=p["audio_detail"], duration=p["duration"],
                                 expected_dur=exp)
        else:
            raise SystemExit(f"FAIL 认不出素材类型（后缀 {f.suffix}），gate 不猜")
        if led:
            vs.append(_verdict("URL 查重", led.get("url", "—"), "未抓过", "PASS",
                               f"台账已有（候选 #{led.get('candidate')}，"
                               f"{led.get('as') or '未登记'}）"))
        print(TABLE_HEAD)
        for v in vs:
            print("  " + v.line())
        verdict = overall(vs)
        print(f"  → {verdict}")
        worst = max(worst, verdict, key=_RANK.__getitem__)
    sys.stdout.write(f"\n整批结论：{worst}\n")
    return 1 if worst == "FAIL" else 0


def _record_fetched(no: int, c: dict, url: str, path: Path) -> None:
    """将已落盘的单个候选写入 fetched.json 台账并打印下一步指引。"""
    entries = ledger_load()
    rel = str(path)
    entries.append({
        "url": url,
        "title": c["title"],
        "type": c["type"],
        "source": c["source"],
        "candidate": no,
        "file": rel,
        "as": None,
        "why": c["why"],
        "expected_dur": c.get("expected_dur"),
    })
    ledger_save(entries)
    print(f"  → 落盘 {rel}；台账 +1（下一步：acquire gate {rel}，免卡）")


def _prepare_fetch_item(
    no: int,
    c: dict,
    *,
    dest: Path,
    extra_seen_urls: set[str] | None = None,
    extra_seen_slugs: set[str] | None = None,
) -> FetchItem:
    """抓取前校验（查重 + 同名冲突），通过返回 `FetchItem`；失败抛 SystemExit。"""
    slug = slugify(c["title"])
    entries = ledger_load()
    urls = [c["url"], *[u for u in c.get("also") or [] if isinstance(u, str)]]
    seen = ledger_seen_urls(entries) | (extra_seen_urls or set())
    names = {f.stem for f in dest.iterdir()} | (extra_seen_slugs or set())
    # 主源与备选源都要过 URL 查重；同名查重只验一次（第二个起传空集，不重复报）
    dvs = [v for j, u in enumerate(urls)
           for v in dup_verdicts(url=u, slug=slug, seen_urls=seen,
                                 existing_names=names if j == 0 else set())]
    print(f"候选 #{no} {c['title']}\n  {urls[0]}"
          + (f"（备选 {len(urls) - 1} 个）" if len(urls) > 1 else "") + f"\n  why: {c['why']}")
    for v in dvs:
        print("  " + v.line(width=0))
    if overall(dvs) == "FAIL":
        if any(v.level == "FAIL" and v.name == "URL 查重" for v in dvs):
            raise SystemExit("查重没过，没抓。确认要重抓：acquire forget <候选号>（弹卡）把旧记录移走再抓")
        # 只撞名、链接没抓过 = 另一条素材恰好折成了同一个文件名（D97）。forget 移走的是那一条的台账，
        # 照旧提示做就会弄丢别人的记录，所以这里指向改标题
        owner = next((e for e in entries if Path(e.get("file", "")).stem == slug), None)
        who = (f"候选 #{owner.get('candidate')}「{owner.get('title')}」" if owner
               else "一个台账里没有记录的文件")
        raise SystemExit(f"没抓：文件名 {slug} 已被{who}占用，但这条链接没抓过——是两条不同素材撞名。"
                         "改 candidates.json 里这一条的 title 让它们区分开再抓；不要 forget，那会移走另一条的记录")
    if extra_seen_urls is not None:
        extra_seen_urls.update(urls)
    if extra_seen_slugs is not None:
        extra_seen_slugs.add(slug)
    return FetchItem(no=no, candidate=c, slug=slug, url=urls[0], also=tuple(urls[1:]))


def _fetch_ready_item(
    item: FetchItem,
    *,
    dest: Path,
    dry_run: bool,
    urls_override: Sequence[str] | None = None,
    has_aria2c: bool | None = None,
) -> None:
    """对已过查重的单条候选逐源尝试下载，成功记台账；全源失败抛 SystemExit。"""
    urls = list(urls_override) if urls_override is not None else [item.url, *item.also]
    if not urls:
        raise SystemExit("没有可用下载源")
    last_err = ""
    planned_any = False
    for idx, url in enumerate(urls):
        # 只有页面那一支才找 yt-dlp：直链走 curl，本机没装 yt-dlp 不该连累它（N35）
        try:
            yt_dlp = yt_dlp_argv() if pick_fetcher(url) == "yt-dlp" else None
            cookies = None
            if yt_dlp:
                from pipeline.agent.web_browser import cookies_spec_for
                cookies = cookies_spec_for(url)
        except PermissionError as e:
            last_err = str(e)
            if len(urls) == 1:
                raise SystemExit(last_err) from e
            print(f"  该源失败（{last_err}）" + ("，换备选源" if idx < len(urls) - 1 else ""))
            continue
        except SystemExit as e:
            last_err = str(e.code)
            if len(urls) == 1:
                raise
            print(f"  该源失败（{last_err}）" + ("，换备选源" if idx < len(urls) - 1 else ""))
            continue
        argv = fetch_argv(url, dest, item.slug, yt_dlp=yt_dlp, cookies=cookies, has_aria2c=has_aria2c)
        is_primary = (urls_override is None and idx == 0)
        print(("  执行：" if is_primary else "  换备选源执行：") + " ".join(argv))
        planned_any = True
        if dry_run:
            continue
        is_ytdlp = pick_fetcher(url) == "yt-dlp"
        if is_ytdlp:
            # 仅捕获 stderr 用于失败归因，stdout 保持直通终端以保留实时下载进度条（P1-7）
            proc = subprocess.run(
                argv, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace"
            )
            if proc.stderr:
                sys.stderr.write(proc.stderr)
        else:
            proc = subprocess.run(argv)
        if proc.returncode == 0:
            made = [f for f in dest.iterdir() if f.stem.startswith(item.slug) and f.suffix.lower() in VIDEO_EXT + IMAGE_EXT]
            if not made:
                # D140：退出码 0 不等于抓成。认不出产物时曾把 incoming/ 目录本身写进台账，回执照报「落盘」
                last_err = f"{pick_fetcher(url)} 退出码 0，但 incoming/ 里没有以「{item.slug}」开头的视频或图片文件"
                print(f"  该源失败（{last_err}）" + ("，换备选源" if idx < len(urls) - 1 else ""))
                continue
            _record_fetched(item.no, item.candidate, url, made[0])
            return
        # S9：工具原文照抄，不压成一句「下载失败」；换源信息是给人看的证据
        hint = _ytdlp_error_hint(proc.stderr or "") if is_ytdlp else ""
        last_err = f"{pick_fetcher(url)} 退出码 {proc.returncode}{hint}"
        print(f"  该源失败（{last_err}）" + ("，换备选源" if idx < len(urls) - 1 else ""))
    if dry_run and planned_any:
        return
    raise SystemExit(f"全部 {len(urls)} 个源都没抓成（最后：{last_err}）；修好或换源后重跑同一条命令即可续传")


def _fetch_one(no: int, c: dict, *, dry_run: bool) -> None:
    """抓一条候选：主源失败按 `also` 顺次换源，台账记实际命中的 URL。失败抛 SystemExit，由 cmd_fetch 收口。"""
    dest = incoming()
    item = _prepare_fetch_item(no, c, dest=dest)
    _fetch_ready_item(item, dest=dest, dry_run=dry_run)


def _stream_ready(st: Aria2Stream) -> bool:
    """aria2c 单流产物是否完整落盘（存在、非空、无 `.aria2` 续传控制残留）。"""
    p = st.out_dir / st.out_name
    ctrl = st.out_dir / f"{st.out_name}.aria2"
    return p.is_file() and p.stat().st_size > 0 and not ctrl.exists()


def _fetch_youtube_batch(
    group: Sequence[FetchItem],
    *,
    cookies: str | None,
    dest: Path,
    yt_dlp: list[str],
    dry_run: bool,
) -> int:
    """D179 两阶段批抓：单会话 `yt-dlp --skip-download --write-info-json` 共用 JS 求解缓存
    → `aria2c` 并发分段拉取 → 必要时 `ffmpeg -c copy` 无损混流落盘并逐条记台账。

    失败条目如实报错或回落单条原生 `yt-dlp`（含 `also` 备选源），绝不阻断或抹掉同批已成功条目。
    """
    nos_label = ",".join(f"#{it.no}" for it in group)
    print(f"\n[两阶段批抓] YouTube 同站 {len(group)} 条（{nos_label}）：单会话解析直链 + aria2c 并发拉取")
    if dry_run:
        stage1 = batch_resolve_argv(Path("<tmp>/urls.txt"), Path("<tmp>/info"), yt_dlp=yt_dlp, cookies=cookies)
        stage2 = aria2c_batch_argv(Path("<tmp>/aria2c-input.txt"))
        print("  阶段 1（解析直链）：" + " ".join(stage1))
        print("  阶段 2（并发拉取）：" + " ".join(stage2))
        return 0

    fails = 0
    # 回落队列：(item, urls_override_or_None, has_aria2c_override)
    fallbacks: list[tuple[FetchItem, Sequence[str] | None, bool | None]] = []

    dest.mkdir(parents=True, exist_ok=True)
    # 临时目录放在 dest 同卷（incoming/ 下隐藏目录），大件 MV 不占内置盘且落盘走同卷原子 os.replace
    with tempfile.TemporaryDirectory(prefix=".ava-yt-batch-", dir=dest) as tmp_str:
        tmp = Path(tmp_str)
        info_dir = tmp / "info"
        work_dir = tmp / "work"
        info_dir.mkdir()
        work_dir.mkdir()
        urls_file = tmp / "urls.txt"
        urls_file.write_text("\n".join(it.url for it in group) + "\n", encoding="utf-8")

        stage1_argv = batch_resolve_argv(urls_file, info_dir, yt_dlp=yt_dlp, cookies=cookies)
        print("  阶段 1（解析直链）：" + " ".join(stage1_argv))
        proc1 = subprocess.run(
            stage1_argv, capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
        if proc1.stdout:
            sys.stdout.write(proc1.stdout)
        if proc1.stderr:
            sys.stderr.write(proc1.stderr)
        stage1_hint = _ytdlp_error_hint((proc1.stderr or "") + "\n" + (proc1.stdout or "")) if proc1.returncode != 0 else ""
        if stage1_hint:
            print(f"  阶段 1 归因提示{stage1_hint}")

        info_docs: list[dict] = []
        for jf in sorted(info_dir.glob("*.info.json")):
            try:
                doc = json.loads(jf.read_text(encoding="utf-8"))
                if isinstance(doc, dict):
                    info_docs.append(doc)
            except (OSError, ValueError) as ex:
                print(f"  WARN 无法解析信息文件 {jf.name}：{ex}")

        aria_items: list[tuple[FetchItem, ResolvedItemPlan]] = []
        all_streams: list[Aria2Stream] = []
        for it in group:
            doc = match_info_for_item(it.url, info_docs)
            if doc is None:
                if it.also:
                    print(f"  候选 #{it.no} 批量解析未产出信息文件，转试 {len(it.also)} 个备选源")
                    fallbacks.append((it, it.also, None))
                else:
                    fails += 1
                    print(f"  候选 #{it.no} 未抓成：批量解析阶段未产出信息文件（yt-dlp 退出码 {proc1.returncode}）")
                continue
            item_plan = extract_aria2c_plan(doc, slug=it.slug, work_dir=work_dir, dest_dir=dest)
            if item_plan.fallback_reason:
                print(f"  候选 #{it.no} {item_plan.fallback_reason}")
                fallbacks.append((it, None, False))
                continue
            aria_items.append((it, item_plan))
            all_streams.extend(item_plan.streams)

        if all_streams:
            aria_input = tmp / "aria2c-input.txt"
            aria_input.write_text(format_aria2c_input(all_streams), encoding="utf-8")
            stage2_argv = aria2c_batch_argv(aria_input)
            print("  阶段 2（并发拉取）：" + " ".join(stage2_argv))
            proc2 = subprocess.run(stage2_argv)
            if proc2.returncode != 0:
                print(f"  WARN aria2c 退出码 {proc2.returncode}，逐条核验已完成文件并对缺失项回落原生 yt-dlp")

            for it, item_plan in aria_items:
                if not all(_stream_ready(st) for st in item_plan.streams):
                    print(f"  候选 #{it.no} aria2c 拉取未完整完成，回落原生 yt-dlp")
                    fallbacks.append((it, None, False))
                    continue
                if item_plan.merge_inputs is not None:
                    v_path, a_path = item_plan.merge_inputs
                    tmp_out = work_dir / item_plan.final_path.name
                    mux = subprocess.run(
                        batch_mux_argv(v_path, a_path, tmp_out),
                        capture_output=True,
                        text=True,
                    )
                    if mux.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
                        tmp_out.unlink(missing_ok=True)
                        err_tail = (mux.stderr or "").strip().splitlines()[-1:] or [f"退出码 {mux.returncode}"]
                        print(f"  候选 #{it.no} 混流失败（{err_tail[0]}），回落原生 yt-dlp")
                        fallbacks.append((it, None, False))
                        continue
                    os.replace(tmp_out, item_plan.final_path)
                else:
                    src_file = item_plan.streams[0].out_dir / item_plan.streams[0].out_name
                    os.replace(src_file, item_plan.final_path)
                _record_fetched(it.no, it.candidate, it.url, item_plan.final_path)

    for it, urls_ov, aria_ov in fallbacks:
        try:
            _fetch_ready_item(it, dest=dest, dry_run=False, urls_override=urls_ov, has_aria2c=aria_ov)
        except SystemExit as e:
            fails += 1
            print(f"  候选 #{it.no} 未抓成：{e.code}")

    return fails


def checks_path() -> Path:
    """候选核对结论（D100），按 URL 追加；fetch 只认最近一次结论为「可下载」的。"""
    return incoming() / "checks.jsonl"


def fetch_refusal(c: dict) -> str | None:
    """D100：核对结论不是「可下载」就不抓，说出原因。核不上的不开豁免口子（人 10-15 定，v1）。"""
    from .candidate_check import latest_check

    r = latest_check(c["url"], checks_path())
    if r is None:
        return "没核对过，先 acquire check <候选号>"
    if r.get("verdict") != "可下载":
        return f"核对结论是「{r.get('verdict')}」（{'；'.join(r.get('reasons') or [])}），不抓；换能核上的出处或源重新提"
    return None


def cmd_check(no: str) -> int:
    """逐条机器核对（D100）：出处、可得性、授权、门禁预判；结论追加进 checks.jsonl，机器表写 review-<时间>.md。

    末行固定打 `REVIEW_FILE <路径>`，提议后的核对钩子按它取表。
    """
    from .candidate_check import append_checks, check_batch, render_table

    cp = candidates_path()
    if not cp.exists():
        raise SystemExit(f"FAIL 没有候选清单 {cp}——先按 skills/acquire-assets/SKILL.md 检索并写出它")
    cands = load_candidates(cp.read_text(encoding="utf-8"))
    idxs = parse_nos(no, len(cands))
    pairs = [(i, cands[i - 1]) for i in idxs]
    records = check_batch(pairs, root=paths.DATA.parent)
    append_checks(records, checks_path())
    table = render_table([(c, r) for (_i, c), r in zip(pairs, records)])
    review = incoming() / f"review-{records[0]['ts']}.md"
    paths.atomic_write(review, table)
    print(table)
    print(f"REVIEW_FILE {review}")
    return 0


def cmd_fetch(no, *, dry_run: bool = False) -> int:
    """抓候选：单号「3」、逗号批「1,3,5」、多参数「1 3 5」或「all」。单条失败不阻塞整批，成功逐条记台账。

    D100：只抓最近一次核对结论为「可下载」的（`acquire check`），其余拒并说原因。
    D179：同批含 ≥2 条同 cookies 规格的 YouTube 候选且本机可用 `aria2c` 时，自动走两阶段批抓
    （单会话 `yt-dlp --skip-download --write-info-json` 共用 JS 求解缓存 + `aria2c` 并发分段拉取）；
    其余候选（单条、非 YouTube、直链 curl、未装 aria2c）保持逐条抓取，失败项互不阻塞。
    """
    cp = candidates_path()
    if not cp.exists():
        raise SystemExit(f"FAIL 没有候选清单 {cp}——先按 skills/acquire-assets/SKILL.md 检索并写出它")
    cands = load_candidates(cp.read_text(encoding="utf-8"))
    idxs = parse_nos(no, len(cands))
    dest = incoming()
    fails = 0
    ready: list[FetchItem] = []
    batch_seen_urls: set[str] = set()
    batch_seen_slugs: set[str] = set()

    for i in idxs:
        try:
            refusal = fetch_refusal(cands[i - 1])
            if refusal:
                raise SystemExit(refusal)
            item = _prepare_fetch_item(
                i, cands[i - 1], dest=dest,
                extra_seen_urls=batch_seen_urls,
                extra_seen_slugs=batch_seen_slugs,
            )
            ready.append(item)
        except SystemExit as e:
            fails += 1
            print(f"  候选 #{i} 未抓成：{e.code}")

    has_aria2c = aria2c_available()
    yt_candidates = [it for it in ready if pick_fetcher(it.url) == "yt-dlp" and is_youtube_url(it.url)]
    yt_dlp_cmd: list[str] | None = None
    planned_ready: list[FetchItem] = list(ready)
    also_fallbacks: list[tuple[FetchItem, tuple[str, ...]]] = []

    if has_aria2c and len(yt_candidates) >= 2:
        try:
            yt_dlp_cmd = yt_dlp_argv()
        except SystemExit as e:
            # 本机缺 yt-dlp：只让 YouTube 主源报错，不连累同批直链 curl（N35），有 also 备选源则转试备选
            yt_nos = {it.no for it in yt_candidates}
            for it in yt_candidates:
                if it.also:
                    print(f"  候选 #{it.no} 主源不可用（{e.code}），转试 {len(it.also)} 个备选源")
                    also_fallbacks.append((it, it.also))
                else:
                    fails += 1
                    print(f"  候选 #{it.no} 未抓成：{e.code}")
            planned_ready = [it for it in ready if it.no not in yt_nos]
        else:
            from pipeline.agent.web_browser import cookies_spec_for
            enriched: list[FetchItem] = []
            for it in ready:
                if pick_fetcher(it.url) == "yt-dlp" and is_youtube_url(it.url):
                    try:
                        ck = cookies_spec_for(it.url)
                    except PermissionError as e:
                        if it.also:
                            print(f"  候选 #{it.no} 主源缺 Cookie（{e}），转试 {len(it.also)} 个备选源")
                            also_fallbacks.append((it, it.also))
                        else:
                            fails += 1
                            print(f"  候选 #{it.no} 未抓成：{e}")
                        continue
                    enriched.append(replace(it, cookies=ck))
                else:
                    enriched.append(it)
            planned_ready = enriched

    plan = plan_fetch_batch(planned_ready, has_aria2c=has_aria2c and yt_dlp_cmd is not None)
    for ck, group in plan.yt_groups:
        assert yt_dlp_cmd is not None
        fails += _fetch_youtube_batch(group, cookies=ck, dest=dest, yt_dlp=yt_dlp_cmd, dry_run=dry_run)

    for it in plan.single_items:
        try:
            _fetch_ready_item(it, dest=dest, dry_run=dry_run)
        except SystemExit as e:
            fails += 1
            print(f"  候选 #{it.no} 未抓成：{e.code}")

    for it, also_urls in also_fallbacks:
        try:
            _fetch_ready_item(it, dest=dest, dry_run=dry_run, urls_override=also_urls)
        except SystemExit as e:
            fails += 1
            print(f"  候选 #{it.no} 未抓成：{e.code}")

    if len(idxs) > 1 or fails:
        print(f"\n抓取整批：{len(idxs) - fails}/{len(idxs)} 成功" + (f"，{fails} 失败" if fails else ""))
    return 1 if fails else 0


def _gate_failed(vs: list[Verdict], *, waive: str | None, force: bool) -> None:
    """门禁 FAIL 时的出口：有豁免理由就放行并把理由打进输出，否则拒。"""
    if overall(vs) != "FAIL":
        return
    if waive:
        print(f"  [门禁豁免] 理由：{waive}")
        return
    if force:  # 终端旧口径；agent 路径上 run_pipeline 拒收 --force，只能走 --waive
        print("  [门禁豁免] --force（终端）")
        return
    raise SystemExit("FAIL 门禁没过，没登记。先修素材；人同意收就带 --waive \"理由\" 重跑（卡上会标 [门禁豁免]）")


def cmd_register(file: Path, *, pool: str, key: int | None = None, force: bool = False,
                 waive: str | None = None, bucket: str | None = None) -> int:
    """登记进 sources.json。**复用 `ingest.register`**（登记前强制过 intact），
    另做几件它不管的事：集键冲突、自动取号、门禁复核、图片转码、落到池的 raw 目录（可选一级分桶）。

    为什么要挪文件：池素材全在 `data/library/raw/<池>/`（或 `<池>/<桶>/`），**集键与文件名同号**（可加语义
    后缀，如 SP41-Aimer_ninelie_MV.mp4）是这套目录能看懂的约定（E1 产物即状态）。
    放进来的东西留在 incoming/ 会让池分叉两处。
    """
    from . import ingest

    clean_bucket = validate_bucket(bucket) if bucket is not None else None
    sources = ingest.SOURCES
    db = json.loads(sources.read_text(encoding="utf-8")) if sources.exists() else {}
    have = db.get(pool, {})
    raw_dir = paths.DATA / "library" / "raw" / pool
    if key is None:
        # 递归扫描池目录：分桶后文件落在 raw/<池>/<桶>/，只看 iterdir() 会漏掉子目录里未登记的同号残留
        raw_names = sorted(f.name for f in raw_dir.rglob("*") if f.is_file()) if raw_dir.is_dir() else []
        key = next_key(set(have), raw_names)
        print(f"  自动取号：{pool}/SP{key:02d}（池里最后一个号 +1）")
    k = f"SP{key:02d}"
    if k in have:
        raise SystemExit(f"FAIL {pool}/{k} 已登记（{have[k]['path']}）。"
                         f"换一个集键，或先想清楚要不要覆盖——覆盖是人的显式决定")

    led = next((e for e in ledger_load() if Path(e.get("file", "")).name == file.name), None)
    original = file
    kind = kind_of(file.name)
    if kind == "scan":
        # 扫图：先按图片判据过门禁，再转微动视频（STILL_SECONDS；register 只收视频，渲染要 mp4）。原图留在原处
        p = probe_image(file)
        vs = check_image(decoded=p["decoded"], decode_detail=p["detail"],
                         width=p["width"], height=p["height"],
                         is_screenshot=(led or {}).get("source") == "screenshot")
        print(TABLE_HEAD)
        for v in vs:
            print("  " + v.line())
        _gate_failed(vs, waive=waive, force=force)
        clip = file.with_name(f"{file.stem}-still.mp4")
        if clip.exists():
            raise SystemExit(f"FAIL 转码目标已存在 {clip}——先人看一眼是不是上次转过")
        file = still_to_clip(file, clip)
        print(f"  图片转 {STILL_SECONDS:g}s 微动视频：{original.name} → {file.name}（原图保留）")
    elif kind == "video":
        p = probe_media(file)
        if "error" in p:
            raise SystemExit(f"FAIL ffprobe 打不开：{p['error']}")
        ok, detail = intact(file)
        vs = check_video(kind=(led or {}).get("type") or "video",
                         intact_ok=ok, intact_detail=detail, width=p["width"],
                         height=p["height"], has_audio=p["has_audio"],
                         audio_detail=p["audio_detail"], duration=p["duration"],
                         expected_dur=(led or {}).get("expected_dur"))
        print(TABLE_HEAD)
        for v in vs:
            print("  " + v.line())
        _gate_failed(vs, waive=waive, force=force)
    else:
        raise SystemExit(f"FAIL 认不出素材类型（后缀 {file.suffix}），register 只收视频或图片")

    slug = slugify((led or {}).get("title") or original.stem)
    dest_dir = raw_dir / clean_bucket if clean_bucket else raw_dir
    dest = dest_dir / f"{k}-{slug}{file.suffix.lower()}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if file.resolve() != dest.resolve():
        if dest.exists():
            raise SystemExit(f"FAIL 目标已存在 {dest}——同名不同文件，先人看一眼再决定")
        shutil.move(str(file), str(dest))
        print(f"  挪入池：{file} → {dest}")
    # 登记表里存**相对仓库根**的路径（E4）；ingest 存的就是传进去的那个字符串
    if Path.cwd() != paths.ROOT:
        os.chdir(paths.ROOT)
    rel = dest.relative_to(paths.ROOT) if dest.is_relative_to(paths.ROOT) else dest
    entry = ingest_register(rel, anime=pool, season=1, episode=0, sp=key,
                            title=(led or {}).get("title"), path=sources,
                            still=file is not original, bucket=clean_bucket)
    print(f"  已登记 {pool}/{k}：{entry['width']}×{entry['height']} "
          f"{entry['duration']:.1f}s fps={entry['fps']}")
    entries = ledger_load()
    for e in entries:
        if Path(e.get("file", "")).name == original.name:
            e["file"], e["as"] = str(dest), k
            if file is not original:
                e["still_from"] = original.name
            if waive:
                e["waived"] = waive
    ledger_save(entries)
    print(f"  下一步：shots calibrate {dest} → 人定阈值 → shots build / gallery")
    return 0


def cmd_to_patch(file: Path, episode: Path) -> int:
    """把 incoming/ 里抓到的文件挪进某期的 `patch_assets/`（期内补料，不进 sources.json）。

    只收 incoming/ 里的文件：池里已登记的素材挪走会让 sources.json 指向空路径。
    图片照收——`ingest_patch` 自己会转码（D59）。
    """
    from .project import classify_dir

    ep = episode.resolve()
    # D81 起期可以是企划下的卷（data/episodes/<企划>/<卷>）；期 / 卷的判定只认 classify_dir，企划目录本身拒
    if classify_dir(episode) not in ("episode", "volume") or not ep.is_dir():
        raise SystemExit(f"FAIL {episode} 不是期目录（data/episodes/<期> 或 <企划>/<卷>）")
    if not file.is_file():
        raise SystemExit(f"FAIL 找不到文件 {file}")
    if file.resolve().parent != incoming().resolve():
        raise SystemExit(f"FAIL 只挪 data/library/incoming/ 里抓到的文件，收到 {file}")
    if kind_of(file.name) not in ("video", "scan"):
        raise SystemExit(f"FAIL 认不出素材类型（后缀 {file.suffix}），补丁池只收视频或图片")
    entries = ledger_load()
    led = next((e for e in entries if Path(e.get("file", "")).name == file.name), None)
    if kind_of(file.name) == "scan" and (led or {}).get("source") == "screenshot":
        p = probe_image(file)
        vs = check_image(decoded=p["decoded"], decode_detail=p["detail"],
                         width=p["width"], height=p["height"], is_screenshot=True)
        if overall(vs) == "FAIL":
            print(TABLE_HEAD)
            for v in vs:
                print("  " + v.line())
            raise SystemExit("FAIL 网页截图未过门禁，不挪入补丁池：请只截本段对应的段落或表格重抓")
    dest = ep / "patch_assets" / file.name
    if dest.exists():
        raise SystemExit(f"FAIL {dest} 已存在——同名不同文件，先人看一眼再决定")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(file), str(dest))
    for e in entries:
        if Path(e.get("file", "")).name == file.name:
            e["file"], e["to_patch"] = str(dest), ep.name
    ledger_save(entries)
    print(f"  挪入补丁池素材：{file.name} → {ep.name}/patch_assets/")
    print("  下一步：ingest_patch（本期补丁池入库）")
    return 0


def cmd_forget(target: int | str) -> int:
    """从抓取台账移走候选 #no 的记录，好让同一条重抓（`fetch` 按台账与文件名查重）。

    `target` 是候选号，或 incoming/ 里的文件路径（D138：截图不走候选表，台账条目没有候选号，
    截歪了只能按文件撤）。不删任何东西：记录追加进 `incoming/forgotten.json`，没登记的下载文件挪进
    `incoming/attic/<时间>/`。已登记进池或已挪进补丁池的拒——那份文件还在用。
    """
    import datetime

    entries = ledger_load()
    by_file = not (isinstance(target, int) or str(target).isdigit())
    want = Path(target).expanduser().resolve() if by_file else None
    no = None if by_file else int(target)
    label = f"文件 {want.name}" if want else f"候选 #{no}"

    def hit(e: dict) -> bool:
        if want:
            return bool(e.get("file")) and Path(e["file"]).expanduser().resolve() == want
        return e.get("candidate") == no

    hits = [e for e in entries if hit(e)]
    if not hits:
        raise SystemExit(f"FAIL 台账里没有{label}的抓取记录")
    used = [e for e in hits if e.get("as") or e.get("to_patch")]
    if used:
        e = used[0]
        raise SystemExit(f"FAIL {label} 已{'登记为 ' + e['as'] if e.get('as') else '挪进 ' + e['to_patch'] + ' 的补丁池'}，"
                         f"文件还在用；重抓前人先决定怎么处理那一份")
    inc = incoming()
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    log_path = inc / "forgotten.json"
    log = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
    for e in hits:
        f = Path(e.get("file", ""))
        moved = None
        if f.is_file() and f.resolve().parent == inc.resolve():
            attic = inc / "attic" / stamp
            attic.mkdir(parents=True, exist_ok=True)
            moved = str(attic / f.name)
            shutil.move(str(f), moved)
            print(f"  下载文件挪走：{f.name} → attic/{stamp}/")
        log.append({**e, "forgotten_at": stamp, "moved_to": moved})
    paths.atomic_write(log_path, json.dumps(log, ensure_ascii=False, indent=2))
    ledger_save([e for e in entries if not hit(e)])
    print(f"  台账移走{label}（{len(hits)} 条，留痕 incoming/forgotten.json）；可以重新走抓取卡")
    return 0


def yt_dlp_argv() -> list[str]:
    """yt-dlp 的调用形态：项目环境优先，找不到再退 PATH，都没有就报出修复命令。

    D96（2026-10-15）：yt-dlp[default] 进了项目依赖（带签名求解器 yt-dlp-ejs）。以前先找 PATH，
    拿到的是全局 Python 3.14 pip 装的那份（没有求解器，YouTube 下载全靠 ~/.cache 里的旧脚本，
    探针一带 --no-cache-dir 就失败）。PATH 只留作项目环境缺失时的退路；不许静默换一个下载器（S9）。
    """
    if importlib.util.find_spec("yt_dlp"):
        return [sys.executable, "-m", "yt_dlp"]
    exe = shutil.which("yt-dlp")
    if exe:
        return [exe]
    raise SystemExit("FAIL 找不到 yt-dlp。项目依赖里有它，先 `uv sync`；"
                     "或系统级 `brew install yt-dlp`")


def main() -> None:
    ap = argparse.ArgumentParser(prog="acquire", description="素材抓取 / 门禁 / 登记（M2.5）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("gate", help="质量门禁：逐项打印判据与结论")
    g.add_argument("target", type=Path, help="文件或目录")
    g.add_argument("--expected-dur", type=float, help="声明时长（秒），用来算时长偏差")

    f = sub.add_parser("fetch", help="从 candidates.json 抓候选到 incoming/（单条失败不阻塞整批）")
    f.add_argument("no", nargs="+", help="候选号：1 / 1,3,5 / 1 3 5 / all")
    f.add_argument("--dry-run", action="store_true", help="只打印将执行的命令")

    p = sub.add_parser("probe", help="可得性探针：只解析不下载，fetch 前先探（死链/要登录/画质/时长）")
    p.add_argument("no", help="候选号：1 / 1,3,5 / all")

    r = sub.add_parser("register", help="登记进 sources.json（走 ingest 既有登记）；或 --to-patch 挪进某期补丁池")
    r.add_argument("file", type=Path)
    # 池名不给默认值：它是登记写操作的目标（R6），写死单企划名会让忘了带 --pool
    # 的素材静默进错池子
    dest = r.add_mutually_exclusive_group(required=True)
    dest.add_argument("--pool", help="素材池名（挂企划名下）")
    dest.add_argument("--to-patch", type=Path, metavar="期目录",
                      help="不登记，挪进该期 patch_assets/（期内补料，接 ingest_patch）")
    r.add_argument("--as", dest="key", metavar="SPxx", help="不给就取池里下一个号")
    r.add_argument("--bucket", metavar="桶名",
                   help=f"素材池一级分桶（如 {' / '.join(RAW_BUCKETS[:-1])}）")
    r.add_argument("--waive", metavar="理由", help="门禁不过也登记：人同意后写明理由（卡上标 [门禁豁免]）")
    r.add_argument("--force", action="store_true", help="终端旧口径，同 --waive 但不留理由；agent 路径拒收")

    ck = sub.add_parser("check", help="逐条机器核对候选：出处、可得性、授权、门禁预判（出网只解析，D100）")
    ck.add_argument("no", help="候选号：1 / 1,3,5 / all")

    fg = sub.add_parser("forget", help="台账移走一条抓取记录，好重抓（不删文件，挪进 attic）")
    fg.add_argument("no", help="候选号，或 incoming/ 里的文件路径（截图条目没有候选号，按文件撤，D138）")

    a = ap.parse_args()
    if a.cmd == "gate":
        raise SystemExit(cmd_gate(a.target, expected_dur=a.expected_dur))
    if a.cmd == "fetch":
        raise SystemExit(cmd_fetch(",".join(a.no), dry_run=a.dry_run))
    if a.cmd == "probe":
        raise SystemExit(cmd_probe(a.no))
    if a.cmd == "check":
        raise SystemExit(cmd_check(a.no))
    if a.cmd == "forget":
        raise SystemExit(cmd_forget(a.no))
    if a.cmd == "register":
        if a.to_patch is not None:
            if a.key or a.bucket or a.waive or a.force:
                raise SystemExit("FAIL --to-patch 只挪文件，不接 --as / --bucket / --waive / --force")
            raise SystemExit(cmd_to_patch(a.file, a.to_patch))
        raise SystemExit(cmd_register(a.file, pool=a.pool,
                                      key=register_key(a.key) if a.key else None,
                                      force=a.force, waive=a.waive, bucket=a.bucket))


if __name__ == "__main__":
    main()
