"""把一个视频文件变成可检索的字幕索引。

    视频 → 探测内封字幕 ─┬─ 有 → ffmpeg 提取
                        └─ 无 → ASR 转录该文件
                      → subindex 建索引

字幕的轴**必须**是照这个视频文件打的。跨版本配对（BD 字幕配 TV 视频等）的差异是
中间插入与删除、不是恒定偏移，而失败是静默的：视频照常渲染，只是全程画面对不上话。

同发布的外挂字幕（压制组把 `.ass` 单独随片发）是允许的第三种来源，但**必须先过 verify**：
文件名对得上只能证明打包时放在一起，证明不了轴没错——只有拿视频自己的声音去对才能证伪。
判据见 CLAUDE.md。

用法：
    python -m pipeline.ingest intact <视频>...                # 片源完整性，重新拷贝后先跑这个
    python -m pipeline.ingest probe  <视频>
    python -m pipeline.ingest subs   <视频> -o out.ass
    python -m pipeline.ingest verify <视频> <字幕>          # 外挂字幕对轴校验
    python -m pipeline.ingest run    <视频> --anime 春物 --season 1 --episode 3
    python -m pipeline.ingest phase0 <视频>... --anime 春物 --season 2   # 整季入库
    python -m pipeline.ingest phase0 <电影.mkv> --anime 君名 --season 1 --episode 1  # 剧场版单文件
"""

from __future__ import annotations

from . import ffmpeg_env, paths  # 必须在任何 HF 库之前：把模型缓存钉到 SSD

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import random
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from .keys import ep_key, format_key
from .shots import VFR_TOL, is_vfr_rates
from .subindex import CJK, INDEX_DIR, build, clean_text as _clean, has_index, sniff_encoding

# 字幕轨优先级：简体 > 未标注中文 > 繁体。日文、位图图形字幕、非中文外语轨与"注释/staff"轨永不选中。
_LANG_ALIASES = {
    "zh": {
        "chi", "zho", "cmn", "zh", "chs", "cht",
        "zh-cn", "zh-tw", "zh-hk", "zh-hans", "zh-hant", "chinese",
    },
    "en": {"eng", "en", "en-us", "en-gb", "english"},
    "ja": {"jpn", "ja", "jp", "japanese"},
}
LANG_ZH = _LANG_ALIASES["zh"]
_UNSPECIFIED_LANG = {"", "und", "unk", "unknown"}
SIMPLIFIED = re.compile(r"(简|簡体|chs|hans|(?<!en-)(?<!en_)\bgb(?:2312|k|18030)?\b)", re.I)
# 用于区分「借非中文语言码封装的中文双语轨」与「English (GB)」：不含裸 gb，避免英国缩写误判。
_ZH_EXPLICIT_TITLE = re.compile(r"(简|簡体|繁|正體|chs|cht|hans|hant|big5|中文|中字|国语|國語|双语|雙語|中英|中日|中法)", re.I)
TRADITIONAL = re.compile(r"(繁|正體|cht|hant|big5)", re.I)
JAPANESE = re.compile(r"(日本語|日文|jpn|jp)", re.I)
NON_ZH_TITLE = re.compile(
    r"(?:\b(?:english|eng|french|fre|fra|german|ger|deu|spanish|spa|korean|kor|"
    r"russian|rus|italian|ita|portuguese|por|arabic|ara|thai|tha|vietnamese|vie)\b|"
    r"英文|英语|法语|德语|韩语|俄语|西班牙语)",
    re.I,
)
NON_DIALOGUE = re.compile(r"(注释|註釋|comment|staff|songs?|op|ed|karaoke)", re.I)
# FFmpeg 无法通过 `-c:s text` 将位图字幕转纯文本，显式列举蓝光/DVD/广播常见位图编码，
# 在 probe/extract 阶段提前拒收并引导走外挂 SRT 或 ASR。
BITMAP_SUB_CODECS = frozenset({"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"})
COMMENTARY_AUDIO = re.compile(
    r"(commentary|director|audio\s*desc|descriptive|导演评论|评论音轨|口述影像|副音轨)", re.I
)
LATIN = re.compile(r"[A-Za-z]")
VERIFY_LANGS = ("ja", "zh", "en", "auto")

# Phase 0 整季入库按集限流并发常量（Perf v2 P6）：
# 外置 T7 SSD 顺序读 ~1 GB/s 可喂饱 3–4 路 1080p 蓝光解封装/字幕提取，同时留足系统交互核余量；
# 上限 8 路：超 8 路全片解复用与音频抽帧会打崩外置盘随机读及 16GB 统一内存。
INGEST_WORKERS = 4
INGEST_MAX_WORKERS = 8
# 共享 sources.json 读写锁：保护并发 register / phase0 落盘零丢项、不写坏 JSON。
_SOURCES_LOCK = threading.Lock()
# 本地 Whisper ASR 单槽信号量：串行化 Apple Silicon GPU/ANE 推理防多路 OOM，
# 不阻塞其余集的 ffmpeg 解封装、音频切片与字幕提取。
asr_sem = threading.Semaphore(1)


def resolve_ingest_workers(workers: int) -> int:
    """解析 phase0 有效并发度（纯函数）：校验正整数并夹紧至安全上限 `INGEST_MAX_WORKERS`。"""
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise SystemExit(f"FAIL --workers 必须是 >= 1 的整数，实得 {workers!r}")
    return min(workers, INGEST_MAX_WORKERS)


@dataclass
class SubTrack:
    index: int
    codec: str
    language: str
    title: str

    @property
    def is_bitmap(self) -> bool:
        return self.codec.lower() in BITMAP_SUB_CODECS

    def score(self) -> int:
        """越大越优先。负分表示不可用。"""
        if self.is_bitmap:
            return -200
        lang_low = self.language.strip().lower()
        is_zh_lang = lang_low in LANG_ZH
        blob = f"{self.language} {self.title}"
        if JAPANESE.search(blob) and not _ZH_EXPLICIT_TITLE.search(self.title) and not is_zh_lang:
            return -100
        if NON_DIALOGUE.search(self.title):
            return -50
        # 显式非中文语言码（如 eng / en-GB / fre / kor）除非标题明确带中文标记，绝不靠标题里的 "(GB)" 翻盘
        if not is_zh_lang:
            if lang_low not in _UNSPECIFIED_LANG:
                if not _ZH_EXPLICIT_TITLE.search(self.title):
                    return -100
            elif NON_ZH_TITLE.search(self.title) and not _ZH_EXPLICIT_TITLE.search(self.title):
                return -100
        s = 0
        if is_zh_lang:
            s += 10
        # 仅在中文语种或未标语种下用 SIMPLIFIED（允许裸 gb 如 "GB简体"）；借非中文语种壳时仍只认明确简中标记
        simp_src = blob if is_zh_lang else self.title
        if SIMPLIFIED.search(simp_src) and (is_zh_lang or lang_low in _UNSPECIFIED_LANG or _ZH_EXPLICIT_TITLE.search(self.title)):
            s += 5
        if TRADITIONAL.search(blob):
            s -= 2  # 繁体可用但不优先，转简成本另算
        if self.codec in ("ass", "ssa"):
            s += 1  # ASS 通常带说话人字段，信息更全
        return s


def _bitmap_reject_msg(codecs: list[str]) -> str:
    found = ", ".join(sorted(set(codecs)))
    return (
        f"检测到图形位图字幕（{found}），无法经 ffmpeg -c:s text 提取为纯文本。\n"
        f"     请改用同发布外挂 .srt/.ass（配合 `python -m pipeline.ingest verify <视频> <字幕> --lang ...`），\n"
        f"     或对本片走本机 ASR 转录（`python -m pipeline.ingest subs <视频> -o out.srt` 会自动回退 ASR）"
    )


def select_sub_track(tracks: list[SubTrack]) -> SubTrack:
    """从探测到的字幕轨中选最优文本字幕轨；仅剩位图字幕轨时给明确拒收指引（纯函数）。"""
    usable = [t for t in tracks if t.score() >= 0]
    if usable:
        return max(usable, key=lambda t: t.score())
    bitmap = [t.codec for t in tracks if t.is_bitmap]
    if bitmap:
        raise LookupError(_bitmap_reject_msg(bitmap))
    raise LookupError("无可用中文内封字幕轨")


def probe(video: Path) -> list[SubTrack]:
    r = subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-select_streams", "s",
         "-show_entries", "stream=index,codec_name:stream_tags=language,title",
         "-of", "json", str(video)],
        capture_output=True, text=True, check=True,
    )
    out = []
    for s in json.loads(r.stdout).get("streams", []):
        tags = s.get("tags", {})
        out.append(SubTrack(
            index=s["index"],
            codec=s.get("codec_name", ""),
            language=tags.get("language", ""),
            title=tags.get("title", ""),
        ))
    return out


def extract(video: Path, dest: Path, track: SubTrack | None = None) -> Path:
    """提取内封字幕。track 为空则自动挑最优轨；禁止把位图图形字幕传给 ffmpeg -c:s text。"""
    if track is not None and track.is_bitmap:
        raise LookupError(_bitmap_reject_msg([track.codec]))
    all_tracks = probe(video)
    if track is None:
        track = select_sub_track(all_tracks)

    dest.parent.mkdir(parents=True, exist_ok=True)
    # -map 用的是流的绝对 index，需换算成 s:N 序号
    sub_indices = [t.index for t in all_tracks]
    rel = sub_indices.index(track.index)
    subprocess.run(
        [ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error", "-i", str(video),
         "-map", f"0:s:{rel}", "-c:s", "copy" if dest.suffix == ".ass" and
         track.codec in ("ass", "ssa") else "text", str(dest)],
        check=True, capture_output=True,
    )
    return dest


def transcribe(
    video: Path,
    dest: Path,
    language: str = "zh",
    audio_stream: int | None = None,
) -> Path:
    """无内封字幕时的兜底：对这个文件本身做 ASR。"""
    from .asr import run as asr_run  # 延迟导入，未装 ASR 依赖时不影响提取路径

    with asr_sem:
        return asr_run(video, dest, language=language, audio_stream=audio_stream)


# ---------- 外挂字幕对轴校验 ----------

VERIFY_WINDOW = 60.0    # 每个采样窗口的秒数
VERIFY_SAMPLES = 2      # 采样窗口数。取两处，避开只有片头对上的情况
VERIFY_SHIFT = 120.0    # 对照窗偏移量。**必须大于窗长**，否则两窗重叠、对照组不干净
VERIFY_MARGIN = 0.15    # 对齐窗要比对照窗低这么多才算有信号
VERIFY_CEILING = 0.80   # 绝对上限，兜住整段听不出东西的情况
# ASR 输出比字幕长这么多倍就判定「这次转录坏了」，弃用该窗，**不算轴对不上**。
# 同一段语音，字幕和转录的长度本该相当；长出两倍以上只有一种成因——Whisper 进了
# 复读循环。2026-07-30 实测 S2E13 的 953s 窗吐出「pada pada pada…」，CER 1297%。
# 门禁于是报「轴对不上」，可真相是「ASR 坏了」——把这两件事混为一谈，
# 结果就是一集轴完全正确的片源被挡在索引外面，而且换个 seed 又能过，看起来像玄学。
VERIFY_BABBLE = 2.0


INTACT_DURATION_TOLERANCE = 2.0
# 真残缺是硬断：零填充的空洞打穿 EBML/MPEG 结构，处理到的时长会明显短于
# ffprobe 报的时长，不是差一两秒的量级。2 秒够吸收容器时间戳取整、
# 尾包边界这类正常噪声，同时远小于任何一次真正的截断缺口。


def intact(video: Path) -> tuple[bool, str]:
    """片源完整性：ffmpeg 只解复用地走一遍全片，判据是**处理到的时长够不够**，
    不是「有没有报错」。

    **不要用「ffprobe 能不能打开」来判完整。** 没下完的文件是稀疏文件——中间是零填充的
    空洞，文件头往往还在，ffprobe 照样读出时长，只有解到空洞处才报错。
    2026-07-29 就这么误判过：38 集里有 16 集"通过"了文件头检查，实际全都残缺。
    下面仍然会解复用全片，ffprobe 只用来拿一个「应该处理到多少秒」的参照值，
    不是拿它「能打开」这件事本身当判据。

    **也不要用「实占块 ÷ 逻辑大小」。** 那是本函数最初的实现，2026-07-29 推翻——
    拿 qBittorrent 的 piece 级校验当真值比对 89 个 mkv，块判据漏放 14/72 个残缺文件，
    最大高估 83pp（真实 16.7% 的文件读出 100.1%）。成因见 CLAUDE.md 同名小节：
    piece 校验失败后下载器只在逻辑上把该片标回缺失，磁盘上的字节还留着。

    块比例只当**前置快筛**：少块一定是残缺（不会凭空少块），够块不代表完整。
    快筛能免掉大部分文件的全片扫描，实测过判据的文件平均 0.88s。

    **判据也不是「stderr 是否为空」。** 2026-08-07 实测东京喰种 12/12 集在
    `-v error` 下都吐一行 `Error parsing Opus packet header`，集中在片尾最后
    ~90s 内，退出码 0，`-progress` 显示处理到的时长与 ffprobe 报的时长差
    <0.1s——是该压制组 Opus 编码器收尾时写出的一个畸形包，libavcodec 的包头
    解析器报错但没打断解复用，属于良性噪声，不是本函数要防的「文件没下完」。
    旧版把这两件事混为一谈：凡是 stderr 非空一律判残缺，等于把「有没有产生
    任何警告」当成了「文件是否完整」的代理，而这条检查真正该测的是后者。
    """
    # 批量校验时一个路径写错不该打断整批：报 FAIL，让其余文件照常跑完
    try:
        st = video.stat()
    except OSError as e:
        return False, f"读不到：{e.strerror}"
    if st.st_size == 0:
        return False, "0 字节"
    pct = st.st_blocks * 512 / st.st_size
    if pct < 0.99:  # 单向快筛：只在判「残缺」时可信
        return False, f"实占块仅 {pct:.0%}，未下完"

    try:
        expected = _video_duration(video)
    except (subprocess.CalledProcessError, ValueError):
        return False, "ffprobe 读不出时长，容器已损坏"

    # -c copy 不解码，只走容器：零填充的空洞会直接打断 EBML/MPEG 结构，
    # 足以抓出所有残缺，比全解码快一个量级。实测 89 个文件零漏放零误杀。
    # -progress 把实际处理到的时长吐到 stdout，用来跟 expected 比。
    proc = subprocess.run(
        [ffmpeg_env.ffmpeg_cmd_name(), "-nostdin", "-v", "error", "-progress", "pipe:1",
         "-i", str(video), "-c", "copy", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    processed = 0.0
    for ln in proc.stdout.splitlines():
        # ffmpeg 的 -progress 有个多年未修的命名 bug：out_time_ms 实际是微秒
        # （与 out_time_us 数值相同），按名字当毫秒用会把时长算小一千倍。
        if ln.startswith("out_time_us="):
            v = ln.split("=", 1)[1].strip()
            if v.lstrip("-").isdigit():
                processed = int(v) / 1_000_000

    err = proc.stderr.strip()
    if proc.returncode != 0 or expected - processed > INTACT_DURATION_TOLERANCE:
        # 剥掉 ffmpeg 的模块前缀「[matroska,webm @ 0x7d4c38000] 」，它占掉半行又不含信息
        first = (re.sub(r"^\[[^\]]+@\s*0x[0-9a-f]+\]\s*", "", err.splitlines()[0])
                  if err else f"退出码 {proc.returncode}")
        return False, f"只处理到 {processed:.0f}/{expected:.0f}s：{first[:36]}"
    note = "（有非致命解码警告，未截断处理）" if err else ""
    return True, f"{st.st_size / 2**20:.0f}M 全片解复用通过{note}"


def _video_duration(video: Path) -> float:
    return float(subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(video)],
        capture_output=True, text=True, check=True,
    ).stdout.strip())


KANA = re.compile(r"[ぁ-んァ-ヴー]")   # 双语字幕里日文行的判据。汉字两边都有，假名只有日文有
_SPLIT_LINE_RE = re.compile(r"(?:\\N|\\n|\r?\n)")


def normalize_lang(raw: str | None) -> str | None:
    """将容器/用户语言码归一为 zh / en / ja；无法识别返回 None。"""
    if not raw:
        return None
    low = raw.strip().lower().replace("_", "-")
    for canon, aliases in _LANG_ALIASES.items():
        if low in aliases or low.split("-", 1)[0] in aliases:
            return canon
    return None


def extract_window_line(raw_text: str, lang: str = "ja") -> str | None:
    """按目标音轨语言从单条字幕事件原文抽取对照文本（纯函数）。

    - `ja`：保留含假名的日文行（兼容中日双语字幕）。
    - `zh`：保留含汉字且不含假名的中文行（兼容中英/中日双语单事件合并行）。
    - `en`：保留含拉丁字母的子行并剥离同行残余汉字（兼容中英双语 SRT 合并行）。
    """
    if lang not in ("ja", "zh", "en"):
        raise ValueError(f"不支持的对照语言：{lang!r}（仅允许 ja / zh / en）")
    parts = [_clean(p) for p in _SPLIT_LINE_RE.split(raw_text)]
    parts = [p for p in parts if p]
    if not parts:
        return None

    if lang == "ja":
        kept = [p for p in parts if KANA.search(p)]
        return "".join(kept) if kept else None
    if lang == "zh":
        kept = [p for p in parts if CJK.search(p) and not KANA.search(p)]
        return "".join(kept) if kept else None
    # lang == "en"：双语多行事件中优先只取「含拉丁字母且不含汉字/假名」的纯外语子行，
    # 防止中文行里的英文缩写/专名（如 FBI/MIT）混入英文对照文本虚高 CER。
    pure_en = [p for p in parts if LATIN.search(p) and not CJK.search(p) and not KANA.search(p)]
    if pure_en:
        return " ".join(pure_en)
    kept = []
    for p in parts:
        if not LATIN.search(p) or KANA.search(p):
            continue
        stripped = re.sub(r"[\u3000-\u303F\uFF00-\uFFEF]+", " ", CJK.sub(" ", p))
        stripped = re.sub(r"\s+", " ", stripped).strip()
        if LATIN.search(stripped):
            kept.append(stripped)
    return " ".join(kept) if kept else None


def _subs_in_window(
    sub_path: Path, start: float, end: float, lang: str = "ja"
) -> str:
    """字幕在 [start, end) 内对应源音轨语言的文本，拼成一串。

    必须取源片音轨对应的语种而不是译文：番剧日语音轨对日文行、华语电影对中文行、
    英语电影对英文行——拿译文去跟 ASR 出来的原声比字符错误率，无论轴对不对都会 100% 不过。
    """
    import pysubs2

    out = []
    for ev in pysubs2.load(str(sub_path), encoding=sniff_encoding(sub_path)):
        if ev.is_comment:
            continue
        t0 = ev.start / 1000.0
        if start <= t0 < end:
            picked = extract_window_line(ev.text, lang)
            if picked:
                out.append(picked)
    return (" " if lang == "en" else "").join(out)


def _clip_audio(
    video: Path, dest: Path, start: float, dur: float, audio_stream: int = 0
) -> Path:
    """切一段 16k 单声道音频。-ss 放在 -i 前面走快速定位，显式映射目标音轨。"""
    if isinstance(audio_stream, bool) or audio_stream < 0:
        raise ValueError(f"audio_stream 必须为非负整数，实得 {audio_stream!r}")
    subprocess.run(
        [ffmpeg_env.ffmpeg_cmd_name(), "-y", "-loglevel", "error", "-ss", f"{start:.3f}",
         "-i", str(video), "-t", f"{dur:.3f}",
         "-map", f"0:a:{audio_stream}",
         "-vn", "-ar", "16000", "-ac", "1", str(dest)],
        check=True, capture_output=True,
    )
    return dest


def _hear(clip_path: Path, mlx_whisper, language: str = "ja") -> str:
    """把一段音频转成文本，并挡住 Whisper 在尾部静音上的重复幻觉。

    2026-07-29 实测：春物 S2E02 的 905s 窗，对话部分与字幕逐字吻合，但 Whisper 在
    片尾静音处进入重复循环，吐出「俺し続きました俺」并**把时间码写到 75.5s——
    片段本身只有 60s**，后面还跟着 80 多个 76.0-76.0 的空段。幻觉长度每次不同，
    同一时间点两次跑出 375% 和 166% 的 CER，把一集轴完全正确的片源判成了对不上。

    两道防线，都针对成因而不是调阈值：

    1. `condition_on_previous_text=False`——循环的成因就是模型把自己的输出当上文喂回去
    2. 丢掉结束时间超出片段长度的段落。这是**可证伪的**判据：60 秒的音频里
       不可能有结束于 75 秒的语音，凡是超出的一定是幻觉
    """
    from .asr import REPO  # 与 verify() 一样延迟导入：模型库很重，不进 import 时开销

    with asr_sem:
        res = mlx_whisper.transcribe(
            str(clip_path), path_or_hf_repo=REPO, language=language, verbose=None,
            condition_on_previous_text=False,
        )
    kept = [s["text"] for s in res.get("segments", [])
            if s.get("end", 0.0) <= VERIFY_WINDOW + 1.0]   # +1s 容忍边界上的取整
    return "".join(kept).strip() if kept else res["text"].strip()


def resolve_verify_target(
    lang: str = "ja",
    video_meta: dict | None = None,
    audio_stream: int | None = None,
) -> tuple[str, int]:
    """解析 verify 实际使用的 `(language, audio_stream)`（纯函数）。

    - 未传 `--lang` 时默认 `"ja"`，保持既有日漫双语对轴契约；
    - `--lang auto` 依据 `video_meta["audio_lang"]` 映射到 `zh/en/ja`，识别不出直接报错要求显式声明；
    - 音轨优先显式 `audio_stream`，否则取 `video_meta["audio_stream"]`，缺失回退 `0`。
    """
    if lang not in VERIFY_LANGS:
        raise SystemExit(f"FAIL --lang 不支持 {lang!r}（仅允许 {' / '.join(VERIFY_LANGS)}）")
    if audio_stream is not None:
        if isinstance(audio_stream, bool) or audio_stream < 0:
            raise SystemExit(f"FAIL --audio-stream 必须为非负整数，实得 {audio_stream!r}")
        eff_audio = audio_stream
    else:
        meta_stream = (video_meta or {}).get("audio_stream")
        eff_audio = int(meta_stream) if isinstance(meta_stream, int) and meta_stream >= 0 else 0

    if lang == "auto":
        meta_stream = (video_meta or {}).get("audio_stream")
        if (
            audio_stream is not None
            and isinstance(meta_stream, int)
            and not isinstance(meta_stream, bool)
            and meta_stream != audio_stream
        ):
            raise SystemExit(
                f"FAIL --lang auto 传入了 --audio-stream {audio_stream}，"
                f"但提供的片源元数据来自音轨 0:a:{meta_stream}，禁止错配另一条音轨的语言"
            )
        raw_lang = (video_meta or {}).get("audio_lang")
        eff_lang = normalize_lang(raw_lang)
        if eff_lang is None:
            raise SystemExit(
                f"FAIL --lang auto 无法从首选音轨（0:a:{eff_audio}，lang={raw_lang!r}）识别语言。\n"
                f"     请显式传 `--lang zh` / `--lang en` / `--lang ja`"
            )
        return eff_lang, eff_audio
    return lang, eff_audio


def verify(
    video: Path,
    sub_path: Path,
    seed: int = 0,
    lang: str = "ja",
    audio_stream: int | None = None,
) -> tuple[bool, list[str]]:
    """拿视频自己的声音去对字幕的轴。

    对若干个时间窗做 ASR，把听到的原声语言跟字幕对应语种比字符错误率。文件名对得上只能说明
    打包时放在一起，证明不了轴——只有拿视频自己的声音去对才能证伪。

    **判据是对照组，不是绝对阈值。** ASR 在专有名词上噪声极大（实测同一句
    「私は雪ノ下陽乃ね」被听成「私は雪の下春のね」，CER 57% 但轴完全正确），
    绝对阈值要么放到无效，要么把对的也毙掉。所以同一段音频比两次：
    一次跟对齐窗，一次跟偏移 VERIFY_SHIFT 秒的对照窗。轴对 → 对齐窗明显更低；
    轴错 → 两边一样烂，差值消失。
    """
    dur = _video_duration(video)
    # 避开片头片尾：只在中段取样
    lo, hi = dur * 0.2, dur * 0.8 - VERIFY_WINDOW
    if hi <= lo:
        # 短于 ~100s 的视频采不出不重叠的对齐/对照窗（2026-08-16 审计 2-31：
        # hi<lo 时 rng.uniform 会给出负起点，ffmpeg -ss 负值报错，离病根很远）。
        # 护栏放在 ASR 依赖 import 之前，短片的失败不需要等模型加载
        raise SystemExit(
            f"FAIL {video.name} 全长 {dur:.0f}s，verify 采不出不重叠的对齐/对照窗"
            f"（需要 > {VERIFY_WINDOW / 0.6:.0f}s）。OVA/短特典改走 ASR 兜底转录：\n"
            f"     python -m pipeline.ingest subs {video.name} -o <输出.ass>")
    video_meta: dict | None = None
    if lang == "auto" or (audio_stream is None and video.is_file()):
        prefer = None if lang == "auto" else lang
        video_meta = probe_video(video, prefer_lang=prefer, audio_stream=audio_stream)
    eff_lang, eff_audio = resolve_verify_target(lang, video_meta, audio_stream)

    from .asr import REPO  # noqa: F401
    from .tts import cer, normalize
    import mlx_whisper

    rng = random.Random(seed)
    starts = sorted(rng.uniform(lo, hi) for _ in range(VERIFY_SAMPLES))

    # 走系统临时目录，不写进片源旁边：片源在外置盘上，而且同一个视频并发跑两次
    # 会用同一个 `.verify.wav` 互相覆盖，结果是两边都在听对方的音频。
    work = Path(tempfile.mkdtemp(prefix="verify-"))
    clip_path = work / "clip.wav"
    lines, ok = [f"  语言={eff_lang}  音轨=0:a:{eff_audio}"], True
    try:
        for st in starts:
            want = _subs_in_window(sub_path, st, st + VERIFY_WINDOW, lang=eff_lang)
            ctrl = _subs_in_window(sub_path, st + VERIFY_SHIFT,
                                   st + VERIFY_SHIFT + VERIFY_WINDOW, lang=eff_lang)
            if len(normalize(want)) < 20 or len(normalize(ctrl)) < 20:
                lines.append(f"  {st:6.0f}s  跳过（该窗 {eff_lang} 字幕过少）")
                continue
            _clip_audio(video, clip_path, st, VERIFY_WINDOW, audio_stream=eff_audio)
            heard = _hear(clip_path, mlx_whisper, language=eff_lang)
            # 复读幻觉：弃用该窗，不参与判定。**不能算「对不上」**——
            # 这一窗没提供任何关于轴的证据，把它记成反证等于凭 ASR 的故障给片源定罪。
            if len(normalize(heard)) > len(normalize(want)) * VERIFY_BABBLE:
                lines.append(f"  {st:6.0f}s  跳过（ASR 复读幻觉，输出长 "
                             f"{len(normalize(heard)) / max(1, len(normalize(want))):.1f} 倍）")
                lines.append(f"          听到「{heard[:20]}…」")
                continue
            _, err = cer(want, heard)
            _, err_ctrl = cer(ctrl, heard)
            good = err <= VERIFY_CEILING and err + VERIFY_MARGIN <= err_ctrl
            ok &= good
            lines.append(
                f"  {st:6.0f}s  对齐窗 {err:5.0%}  对照窗 {err_ctrl:5.0%}  "
                f"差 {err_ctrl - err:+5.0%}  {'对上' if good else '对不上'}"
            )
            lines.append(f"          字幕「{want[:20]}…」")
            lines.append(f"          听到「{heard[:20]}…」")
    finally:
        shutil.rmtree(work, ignore_errors=True)

    if not any("对齐窗" in ln for ln in lines):
        return False, lines + ["  没有可用采样窗，无法判定——不许当作通过"]
    return ok, lines


SOURCES = paths.DATA / "library" / "sources.json"


def pick_audio_stream(
    audio_streams: list[dict], prefer_lang: str | None = None
) -> dict | None:
    """从 ffprobe 音频流列表里选首选主音轨（纯函数），避开导演评论轨与口述影像轨。"""
    if not audio_streams:
        return None
    want_lang = normalize_lang(prefer_lang) if prefer_lang else None

    def _score(rel_idx: int, st: dict) -> tuple[int, int]:
        tags = st.get("tags") or {}
        title = str(tags.get("title", ""))
        lang = str(tags.get("language", ""))
        disp = st.get("disposition") or {}
        s = 0
        if COMMENTARY_AUDIO.search(title):
            s -= 100
        if want_lang and normalize_lang(lang) == want_lang:
            s += 30
        if disp.get("default") == 1:
            s += 10
        channels = int(st.get("channels") or 0)
        if channels >= 2:
            s += 2
        return (s, -rel_idx)

    best_idx, best_st = max(
        enumerate(audio_streams), key=lambda pair: _score(pair[0], pair[1])
    )
    tags = best_st.get("tags") or {}
    return {
        "audio_stream": best_idx,
        "audio_lang": str(tags.get("language", "")),
        "audio_channels": int(best_st.get("channels") or 0),
    }


def parse_video_probe(
    data: dict,
    prefer_lang: str | None = None,
    audio_stream: int | None = None,
) -> dict:
    """从 ffprobe JSON 解析片源规格：时长/帧率/分辨率 + 色彩/扫描/VFR/首选音轨（纯函数）。

    若显式传 `audio_stream`，按该 0-based 相对音轨序号读取对应音轨的语言与声道，避免
    `verify --lang auto --audio-stream N` 或 `phase0 --audio-stream N` 误用默认轨元数据。
    """
    streams = data.get("streams") or []
    v_streams = [s for s in streams if s.get("codec_type", "video") == "video"]
    if not v_streams:
        raise ValueError("ffprobe 输出缺少视频流")
    s = v_streams[0]
    num, den = (int(x) for x in str(s["r_frame_rate"]).split("/"))
    field_order = str(s.get("field_order") or "progressive")
    out = {
        "duration": float(data["format"]["duration"]),
        "fps": s["r_frame_rate"],
        "frame": den / num,
        "width": int(s["width"]),
        "height": int(s["height"]),
        "color_transfer": str(s.get("color_transfer") or "unknown"),
        "color_primaries": str(s.get("color_primaries") or "unknown"),
        "color_space": str(s.get("color_space") or "unknown"),
        "field_order": field_order,
        "is_vfr": is_vfr_rates(s.get("r_frame_rate"), s.get("avg_frame_rate"), field_order=field_order),
    }
    a_streams = [st for st in streams if st.get("codec_type") == "audio"]
    if audio_stream is not None:
        if isinstance(audio_stream, bool) or not (0 <= audio_stream < len(a_streams)):
            raise SystemExit(
                f"FAIL 指定的音轨序号 0:a:{audio_stream} 超出片源音轨范围（共 {len(a_streams)} 条音轨）"
            )
        chosen = a_streams[audio_stream]
        tags = chosen.get("tags") or {}
        out.update({
            "audio_stream": audio_stream,
            "audio_lang": str(tags.get("language", "")),
            "audio_channels": int(chosen.get("channels") or 0),
        })
    else:
        picked = pick_audio_stream(a_streams, prefer_lang=prefer_lang)
        if picked is not None:
            out.update(picked)
    return out


def probe_video(
    video: Path,
    prefer_lang: str | None = None,
    audio_stream: int | None = None,
) -> dict:
    """渲染与入库需要的片源规格：时长、帧率、分辨率、色彩/扫描、VFR 与首选音轨。

    帧率取 `r_frame_rate` 的分数原样（如 `24000/1001`），不要先转成 23.976 再用——
    截取守卫的「1 帧」容差要按精确值算，浮点近似会在长片上攒出误差。
    """
    out = subprocess.run(
        [ffmpeg_env.ffprobe_cmd_name(), "-v", "error",
         "-show_entries",
         "stream=index,codec_type,r_frame_rate,avg_frame_rate,width,height,"
         "color_transfer,color_primaries,color_space,field_order,channels:"
         "stream_tags=language,title:stream_disposition=default",
         "-show_entries", "format=duration",
         "-of", "json", str(video)],
        capture_output=True, text=True, check=True,
    ).stdout
    return parse_video_probe(json.loads(out), prefer_lang=prefer_lang, audio_stream=audio_stream)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _prepare_source_entry(
    video: Path,
    *,
    sub_path: Path | None = None,
    title: str | None = None,
    still: bool = False,
    bucket: str | None = None,
    prefer_lang: str | None = None,
    audio_stream: int | None = None,
) -> dict:
    """单集片源完整性校验 + 视频规格探测 + 指纹计算（无共享写点，可安全并发执行）。"""
    ok, detail = intact(video)
    if not ok:
        raise SystemExit(f"FAIL 片源不完整，不予登记：{detail}\n     {video}")
    meta_info = (
        probe_video(video)
        if prefer_lang is None and audio_stream is None
        else probe_video(video, prefer_lang=prefer_lang, audio_stream=audio_stream)
    )
    entry = {
        "path": str(video),
        "size": video.stat().st_size if video.exists() else 0,
        **meta_info,
    }
    if sub_path is not None and sub_path.exists():
        entry["sub_sha256"] = _sha256(sub_path)
    if title:
        entry["title"] = title
    if still:
        entry["still"] = True
    if bucket:
        entry["bucket"] = bucket
    return entry


def _reorder_anime_entries(
    anime_db: dict[str, dict],
    pre_existing_keys: tuple[str, ...],
    batch_key_order: tuple[str, ...],
) -> dict[str, dict]:
    """按既有键优先 + 本批排序键顺序重排单番片源表，使并发落盘顺序与 workers=1 严格一致（纯函数）。"""
    ordered: dict[str, dict] = {}
    for k in pre_existing_keys:
        if k in anime_db:
            ordered[k] = anime_db[k]
    for k in batch_key_order:
        if k in anime_db and k not in ordered:
            ordered[k] = anime_db[k]
    for k, v in anime_db.items():
        if k not in ordered:
            ordered[k] = v
    return ordered


def _commit_source_entry(
    path: Path,
    anime: str,
    key: str,
    entry: dict,
    *,
    pre_existing_keys: tuple[str, ...] | None = None,
    batch_key_order: tuple[str, ...] | None = None,
) -> dict:
    """受单锁保护 + 临时文件 os.replace 原子写入 sources.json（共享写点唯一收口）。"""
    with _SOURCES_LOCK:
        db = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        anime_db = db.setdefault(anime, {})
        anime_db[key] = entry
        if batch_key_order is not None:
            db[anime] = _reorder_anime_entries(
                anime_db, pre_existing_keys or (), batch_key_order
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        paths.atomic_write(path, json.dumps(db, ensure_ascii=False, indent=2))
    return entry


def register(video: Path, anime: str, season: int, episode: int,
             path: Path | None = None, sp: int | None = None,
             title: str | None = None,
             sub_path: Path | None = None, still: bool = False,
             bucket: str | None = None,
             prefer_lang: str | None = None,
             audio_stream: int | None = None) -> dict:
    """把一集片源登记进 sources.json，登记前强制过完整性校验。

    渲染阶段要从 (season, episode) 找到 mkv，而索引里只有集号没有路径——
    这张表就是那座桥。**它同时是「这一集验过」的凭证**：`intact` 不过就不许登记，
    所以渲染永远不可能切到残缺片源上。

    N5（2026-09-25）：同时落盘视频字节大小 `size` 与（若给 `sub_path`）外挂字幕
    `sub_sha256`。`phase0 --reindex` 仅在 `path + size + sub_sha256` 三项全部匹配时
    才免跑 `verify`；同名替换 `.mkv`/`.ass` 或换路径都会因指纹不一致自动重跑 `verify`。

    `sp`（ADR-0010 决策二，2026-09-07）：给值就登记为 SP 特典集（`SP01`…），
    season/episode 忽略。MV/Live/物证都走这里，挂企划名（`--anime EGOIST`）下。

    `still`（D84）：这条是图片转出的微动视频（`acquire.still_to_clip`），登记 `"still": true`。
    排片的微动物证豁免（`clips._is_micro`）认这个标——原先只能拿「片长 ≤ 8 s」代理，
    微动改成 12 s 后代理失效。

    合并写入，不覆盖其他集。
    """
    path = path if path is not None else SOURCES
    entry = _prepare_source_entry(
        video, sub_path=sub_path, title=title, still=still, bucket=bucket,
        prefer_lang=prefer_lang, audio_stream=audio_stream,
    )
    key = format_key(None if sp is not None else season, sp if sp is not None else episode)
    return _commit_source_entry(path, anime, key, entry)


_DEFAULT_REGISTER = register


def load_sources(anime: str, path: Path | None = None) -> dict[str, dict]:
    path = path if path is not None else SOURCES
    if not path.exists():
        raise SystemExit(f"FAIL 没有片源登记表 {path}，先跑 `ingest sources`")
    db = json.loads(path.read_text(encoding="utf-8"))
    if anime not in db:
        raise SystemExit(f"FAIL 片源登记表里没有《{anime}》，先跑 `ingest sources`")
    return db[anime]


def load_sources_multi(animes: list[str], path: Path = SOURCES) -> dict:
    """多番联合加载片源表（跨番混剪，2026-09-06）。

    单番返回与 `load_sources` 完全同形的平面 dict（`SxxEyy → entry`），
    单番路径逐字节不变；多番返回复合键 dict（`(anime, SxxEyy) → entry`）。
    两种形状的查找统一走 `sources_get`。
    """
    if len(animes) == 1:
        return load_sources(animes[0], path)
    out = {}
    for a in animes:
        for key, entry in load_sources(a, path).items():
            out[(a, key)] = entry
    return out


def sources_get(sources: dict, anime: str | None, key: str) -> dict | None:
    """片源查找：复合键 `(anime, key)` 优先，平面键 `key` 回退。

    回退存在是因为单番期的 sources 是平面 dict（load_sources 原样），
    手写/旧产物里的 clip 也可能没有 anime 字段——两种形状都认，
    查不到一律返回 None 由调用方判失败，不在这里猜。
    """
    if anime is not None and (anime, key) in sources:
        return sources[(anime, key)]
    return sources.get(key)


# ---------- 整季入库 ----------

# 集号从文件名取。压制组的命名千差万别，但「[NN]」这一段几乎是通例；
# 不合的用 --pattern 换掉，不要去改这个默认值。
#
# OVA 也收，编号为该季的 E00。它是正片内容不是花絮（春物三季的 OVA 都是正传后日谈），
# 漏掉等于凭「文件名里没有数字」把三集素材扔了。一季只有一个 OVA，不会撞号。
EP_PATTERN = r"\[(?P<episode>\d{2}|OVA)\]"
# 美剧/国产剧/纪录片分集常用命名（如 Show.S01E01.mkv / Show.S01E105.mkv，尾边界防截断 4 位集号）
EP_PATTERN_SERIES = r"S\d{1,2}E(?P<episode>\d{1,3})(?!\d)"
# 双语字幕：verify 要日文行去对 ASR，subindex 要中文行进索引，同一个文件两用。
SUB_GLOB = "*.Chs&Jap.ass"
SUB_GLOB_SRT = "*.srt"
SUB_GLOB_TEXT = "*.srt,*.ass"


def resolve_phase0_preset(
    preset: str | None,
    pattern: str | None,
    sub_glob: str | None,
    episode: int | None,
) -> tuple[str, str, int | None]:
    """解析 phase0 的媒体命名预设（纯函数）。

    - `None` / `"anime"`：完全保持既有日漫默认（`EP_PATTERN` + `SUB_GLOB`）；
    - `"series"`：多季剧集（`S01E01`–`S01E999` + `.srt`/`.ass`）；
    - `"movie"`：单文件电影（缺 `--episode` 时默认 `1` + `.srt`/`.ass`）。
    显式传入的 `--pattern` / `--sub-glob` / `--episode` 始终优先于预设。
    """
    if preset is None or preset == "anime":
        return (
            EP_PATTERN if pattern is None else pattern,
            SUB_GLOB if sub_glob is None else sub_glob,
            episode,
        )
    if preset == "series":
        return (
            EP_PATTERN_SERIES if pattern is None else pattern,
            SUB_GLOB_TEXT if sub_glob is None else sub_glob,
            episode,
        )
    if preset == "movie":
        return (
            EP_PATTERN if pattern is None else pattern,
            SUB_GLOB_TEXT if sub_glob is None else sub_glob,
            1 if episode is None else episode,
        )
    raise SystemExit(f"FAIL --preset 不支持 {preset!r}（仅允许 anime / series / movie）")


def _find_sub(video: Path, glob: str) -> Path | None:
    """只在**同目录、同主文件名**下找字幕（支持逗号分隔多通配符，如 `*.srt,*.ass`）。

    这是 CLAUDE.md「第 3 种字幕来源」判据的第 1 条。放宽到全目录搜索就等于
    允许拿隔壁集的字幕配这一集——轴会整集错开，而且不报错。
    """
    stem = video.stem
    globs = [g.strip() for g in glob.split(",") if g.strip()]
    hits_map: dict[Path, None] = {}
    for g in globs:
        for p in video.parent.glob(g):
            if p.name.startswith(stem):
                hits_map[p] = None
    hits = list(hits_map)
    return hits[0] if len(hits) == 1 else None


@dataclass
class _Phase0Outcome:
    index: int
    status: str  # "OK" | "SKIP" | "FAIL"
    tag: str
    detail: str
    extra_lines: list[str]
    video: Path
    ep: int | None = None
    sub_path: Path | None = None
    source_entry: dict | None = None
    needs_custom_register: bool = False


def _phase0_one(
    index: int,
    video: Path,
    *,
    anime: str,
    season: int,
    pattern: str,
    glob: str,
    index_dir: Path,
    force: bool,
    reindex: bool,
    episode: int | None,
    lang: str,
    audio_stream: int | None,
    existing_entry: dict | None,
    use_default_register: bool,
    cancel_event: threading.Event | None = None,
) -> _Phase0Outcome:
    """单集入库纯任务函数：集号解析 → 跳过判据 → 字幕定位 → 对轴核验 → 建索引 → 完整性与规格探测。

    不直接读写 sources.json 也不直接 print，供主线程收口落盘与实时输出。
    """
    if cancel_event is not None and cancel_event.is_set():
        return _Phase0Outcome(index, "CANCELLED", video.name, "已取消", [], video)
    if episode is not None:
        # 剧场版/电影单文件：文件名没有 [NN] 通例可循（N26），集号由人显式给
        ep = episode
    else:
        m = re.search(pattern, video.name, re.I)
        if not m:
            return _Phase0Outcome(
                index, "FAIL", video.name,
                "文件名里找不到集号（剧场版/电影用 --episode 或 --preset movie，"
                "美剧/国产剧用 --preset series）",
                [], video,
            )
        raw = m.group("episode")
        ep = int(raw) if raw.isdigit() else 0
    tag = ep_key(season, ep)

    if not (force or reindex) and has_index(index_dir, anime, season, ep):
        return _Phase0Outcome(index, "SKIP", tag, "已索引，--force 可重建", [], video, ep=ep)

    sub_path = _find_sub(video, glob)
    if sub_path is None:
        return _Phase0Outcome(
            index, "FAIL", tag, f"同名字幕不唯一或缺失（{glob}）", [], video, ep=ep
        )

    # --reindex 免跑 verify，但**只对已登记且片源/字幕指纹未变的集生效**（N5）。
    # 登记过 = 当初过了 verify（register 是 phase0 里 verify 之后才做的），
    # 而 verify 判的是「这个字幕的轴对不对得上这个视频」——解析器改了不影响这个结论，
    # 但若片源 .mkv 或外挂 .ass 被同名替换（或换了文件）而仍只看集号 tag 在不在表里，
    # 就会把没对过轴的新片源/新字幕静默塞进索引。因此必须同时核对 path + size + sub_sha256。
    try:
        registered = bool(
            existing_entry
            and existing_entry.get("path") == str(video)
            and existing_entry.get("size") == video.stat().st_size
            and existing_entry.get("sub_sha256") == _sha256(sub_path)
        )
    except OSError as e:
        return _Phase0Outcome(
            index, "FAIL", tag, str(e).strip() or e.__class__.__name__,
            [], video, ep=ep, sub_path=sub_path,
        )
    reverified = bool(existing_entry and not registered)
    if not registered:
        if cancel_event is not None and cancel_event.is_set():
            return _Phase0Outcome(index, "CANCELLED", tag, "已取消", [], video, ep=ep, sub_path=sub_path)
        try:
            if lang == "ja" and audio_stream is None:
                ok, detail = verify(video, sub_path)
            else:
                ok, detail = verify(video, sub_path, lang=lang, audio_stream=audio_stream)
        except (SystemExit, subprocess.CalledProcessError, OSError) as e:
            return _Phase0Outcome(
                index, "FAIL", tag, str(e).strip() or e.__class__.__name__,
                [], video, ep=ep, sub_path=sub_path,
            )
        if not ok:
            # 把 verify 的采样明细一起打出来。**门禁只说「不过」不说为什么，
            # 等于逼人重跑一遍去猜**，而重跑要花半分钟 ASR；更糟的是猜不出来的人
            # 会直接去关掉这道门禁。
            return _Phase0Outcome(
                index, "FAIL", tag, "对轴校验不过，不许进索引",
                list(detail), video, ep=ep, sub_path=sub_path,
            )

    if cancel_event is not None and cancel_event.is_set():
        return _Phase0Outcome(index, "CANCELLED", tag, "已取消", [], video, ep=ep, sub_path=sub_path)

    # build/register 的失败也要逐集报 FAIL、不打断整批（E10）：verify 分支
    # 早就是这样的，这两条曾是裸奔——一集字幕解析不出台词（build 直接
    # SystemExit）或 intact 不过（register SystemExit），后面二十几集全停。
    # 批量命令里单点失败停下整批，等于逼人一次次重跑前端。
    try:
        n = build(sub_path, anime, season, ep, index_dir)
        if cancel_event is not None and cancel_event.is_set():
            return _Phase0Outcome(index, "CANCELLED", tag, "已取消", [], video, ep=ep, sub_path=sub_path)
        source_entry: dict | None = None
        if use_default_register:
            if lang == "ja" and audio_stream is None:
                source_entry = _prepare_source_entry(video, sub_path=sub_path)
            else:
                reg_lang = None if lang == "auto" else lang
                source_entry = _prepare_source_entry(
                    video, sub_path=sub_path,
                    prefer_lang=reg_lang, audio_stream=audio_stream,
                )
    except (SystemExit, subprocess.CalledProcessError, OSError) as e:
        return _Phase0Outcome(
            index, "FAIL", tag, str(e).strip() or e.__class__.__name__,
            [], video, ep=ep, sub_path=sub_path,
        )
    suffix = ("（重建，未重跑 verify）" if registered
              else "（片源/字幕指纹变更或缺失，已重跑 verify）" if reverified else "")
    return _Phase0Outcome(
        index, "OK", tag, f"{n} 个检索单元{suffix}", [], video,
        ep=ep, sub_path=sub_path,
        source_entry=source_entry,
        needs_custom_register=not use_default_register,
    )


def _phase0_run(
    videos: list[Path],
    anime: str,
    season: int,
    pattern: str = EP_PATTERN,
    glob: str = SUB_GLOB,
    index_dir: Path = INDEX_DIR,
    force: bool = False,
    reindex: bool = False,
    episode: int | None = None,
    lang: str = "ja",
    audio_stream: int | None = None,
    workers: int = INGEST_WORKERS,
) -> tuple[list[tuple[str, str, str]], int]:
    """整季入库核心执行：按集限流并发跑单集任务，主线程收口 sources.json 与实时输出。

    返回 `(按视频排序的确定性结果行, 失败集数)`。
    """
    capped_workers = resolve_ingest_workers(workers)
    if workers > capped_workers:
        print(
            f"INFO  --workers {workers} 超出安全上限 {INGEST_MAX_WORKERS}，已夹紧为 {capped_workers}",
            flush=True,
        )
    # 主线程预热配置缓存，避免并发工作线程首次竞态读盘初始化 paths._CONF
    paths.conf("subtitle")

    ordered_videos = sorted(videos)
    use_default_register = register is _DEFAULT_REGISTER
    anime_snapshot: dict[str, dict] = {}
    if reindex or use_default_register:
        with _SOURCES_LOCK:
            raw_db = json.loads(SOURCES.read_text(encoding="utf-8")) if SOURCES.exists() else {}
        if isinstance(raw_db.get(anime), dict):
            anime_snapshot = dict(raw_db[anime])
    pre_existing_keys = tuple(anime_snapshot.keys())

    batch_keys: list[str] = []
    seen_keys: set[str] = set()
    has_dup_tags = False
    item_existing: list[dict | None] = []
    for video in ordered_videos:
        if episode is not None:
            ep_tag: str | None = ep_key(season, episode)
        else:
            m = re.search(pattern, video.name, re.I)
            if m:
                raw_ep = m.group("episode")
                ep_tag = ep_key(season, int(raw_ep) if raw_ep.isdigit() else 0)
            else:
                ep_tag = None
        if ep_tag is not None:
            if ep_tag in seen_keys:
                has_dup_tags = True
            else:
                seen_keys.add(ep_tag)
                batch_keys.append(ep_tag)
        item_existing.append(anime_snapshot.get(ep_tag) if (reindex and ep_tag is not None) else None)
    batch_key_order = tuple(batch_keys)

    def _finalize(res: _Phase0Outcome) -> _Phase0Outcome:
        if res.status == "OK":
            if res.needs_custom_register:
                try:
                    assert res.ep is not None
                    if lang == "ja" and audio_stream is None:
                        register(res.video, anime, season, res.ep, sub_path=res.sub_path)
                    else:
                        reg_lang = None if lang == "auto" else lang
                        register(
                            res.video, anime, season, res.ep, sub_path=res.sub_path,
                            prefer_lang=reg_lang, audio_stream=audio_stream,
                        )
                except (SystemExit, subprocess.CalledProcessError, OSError) as e:
                    res = _Phase0Outcome(
                        res.index, "FAIL", res.tag,
                        str(e).strip() or e.__class__.__name__, [],
                        res.video, ep=res.ep, sub_path=res.sub_path,
                    )
            elif res.source_entry is not None:
                _commit_source_entry(
                    SOURCES, anime, res.tag, res.source_entry,
                    pre_existing_keys=pre_existing_keys,
                    batch_key_order=batch_key_order,
                )
        # 逐集实时在主线程打印：不攒到最后也不互相插行乱码。
        print(f"{res.status:<5} {res.tag:<12} {res.detail}", flush=True)
        for ln in res.extra_lines:
            print(ln, flush=True)
        return res

    outcomes: list[_Phase0Outcome | None] = [None] * len(ordered_videos)
    eff_workers = 1 if (has_dup_tags or len(ordered_videos) <= 1) else min(capped_workers, len(ordered_videos))
    if eff_workers == 1:
        for idx, video in enumerate(ordered_videos):
            res = _phase0_one(
                idx, video,
                anime=anime, season=season, pattern=pattern, glob=glob,
                index_dir=index_dir, force=force, reindex=reindex,
                episode=episode, lang=lang, audio_stream=audio_stream,
                existing_entry=item_existing[idx],
                use_default_register=use_default_register,
            )
            outcomes[idx] = _finalize(res)
    else:
        cancel_event = threading.Event()
        pool = ThreadPoolExecutor(max_workers=eff_workers)
        try:
            futs = [
                pool.submit(
                    _phase0_one, idx, video,
                    anime=anime, season=season, pattern=pattern, glob=glob,
                    index_dir=index_dir, force=force, reindex=reindex,
                    episode=episode, lang=lang, audio_stream=audio_stream,
                    existing_entry=item_existing[idx],
                    use_default_register=use_default_register,
                    cancel_event=cancel_event,
                )
                for idx, video in enumerate(ordered_videos)
            ]
            for fut in as_completed(futs):
                res = _finalize(fut.result())
                outcomes[res.index] = res
        except BaseException:
            cancel_event.set()
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        else:
            pool.shutdown(wait=True)

    rows = [(r.status, r.tag, r.detail) for r in outcomes if r is not None]
    bad = sum(1 for status, _, _ in rows if status == "FAIL")
    print("-" * 60, flush=True)
    done = sum(1 for status, _, _ in rows if status == "OK")
    skipped = sum(1 for status, _, _ in rows if status == "SKIP")
    print(f"{done} 集入库，{skipped} 集跳过，{bad} 集失败", flush=True)
    return rows, bad


def phase0(videos: list[Path], anime: str, season: int, pattern: str = EP_PATTERN,
           glob: str = SUB_GLOB, index_dir: Path = INDEX_DIR,
           force: bool = False, reindex: bool = False,
           episode: int | None = None,
           lang: str = "ja", audio_stream: int | None = None,
           workers: int = INGEST_WORKERS) -> int:
    """一整季入库：验对轴 → 建索引 → 登记片源。返回失败集数。

    **这是 Phase 0 动作，一部番跑一次。** 单独跑 verify / subindex build / sources
    三条命令也能达到同样效果，写成一条是因为漏掉其中任何一条都是静默失败：
    漏 verify → 轴没验过的字幕进了索引；漏 register → 渲染时找不到片源；
    只建了半季 → 检索池悄悄比你以为的小，选题会在一个假的素材边界里做。

    最后那条不是假想。2026-07-30 发现片源 41 集早已完整，索引却只建了 6 集——
    中间每一期都在 6 集的池子里挑素材，没有任何地方报错。

    `episode` 参数：剧场版/电影单文件跳过文件名集号正则（N26），由人显式给号。
    `workers` 参数：按集并发数（默认 `INGEST_WORKERS = 4`，传 `1` 显式退回串行）。
    """
    _, bad = _phase0_run(
        videos, anime, season, pattern=pattern, glob=glob,
        index_dir=index_dir, force=force, reindex=reindex,
        episode=episode, lang=lang, audio_stream=audio_stream,
        workers=workers,
    )
    return bad


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("probe", help="列出字幕轨与选择评分")
    p.add_argument("video", type=Path)

    e = sub.add_parser("subs", help="提取字幕（无内封或位图字幕则转 ASR）")
    e.add_argument("video", type=Path)
    e.add_argument("-o", "--out", type=Path, required=True)
    e.add_argument("--lang", default="zh", help="ASR 回退语言（默认 zh，如 en / ja）")
    e.add_argument("--audio-stream", type=int, default=None,
                   help="ASR 回退时指定音频流序号 0:a:<N>（默认 0）")

    i = sub.add_parser("intact", help="片源完整性（重新拷贝后必跑）")
    i.add_argument("videos", type=Path, nargs="+")

    v = sub.add_parser("verify", help="外挂字幕对轴校验（进索引前必跑）")
    v.add_argument("video", type=Path)
    v.add_argument("subtitle", type=Path)
    v.add_argument("--seed", type=int, default=0)
    v.add_argument("--lang", choices=VERIFY_LANGS, default="ja",
                   help="源片音轨语言（ja / zh / en / auto；默认 ja 保兼容）")
    v.add_argument("--audio-stream", type=int, default=None,
                   help="指定对轴使用的音轨相对序号 0:a:<N>（默认自动选主音轨）")

    r = sub.add_parser("run", help="提取字幕并建索引")
    r.add_argument("video", type=Path)
    r.add_argument("--anime", required=True)
    r.add_argument("--season", type=int, default=1)
    r.add_argument("--episode", type=int, required=True)
    r.add_argument("--index-dir", type=Path, default=INDEX_DIR)
    r.add_argument("--lang", default="zh", help="无内封字幕走 ASR 时的语言（默认 zh）")
    r.add_argument("--audio-stream", type=int, default=None,
                   help="无内封字幕走 ASR 时的音频流序号 0:a:<N>")

    g = sub.add_parser("sources", help="把片源登记进 sources.json（渲染要靠它找文件）")
    g.add_argument("video", type=Path)
    g.add_argument("--anime", required=True)
    g.add_argument("--season", type=int)
    g.add_argument("--episode", type=int)
    g.add_argument("--sp", type=int, metavar="N",
                   help="登记为 SP 特典集 SP%%02d（MV/Live/物证，ADR-0010），"
                        "与 --season/--episode 互斥")

    z = sub.add_parser("phase0", help="整季入库：验对轴 → 建索引 → 登记片源")
    z.add_argument("videos", type=Path, nargs="+")
    z.add_argument("--anime", required=True)
    z.add_argument("--season", type=int, required=True)
    z.add_argument("--preset", choices=("anime", "series", "movie"), default=None,
                   help="命名预设：anime（默认 [NN]+Chs&Jap.ass）/ series（SxxEyy+.srt,.ass）/ movie（单文件+.srt,.ass）")
    z.add_argument("--pattern", default=None, help="从文件名取集号的正则，需含 (?P<episode>…)")
    z.add_argument("--sub-glob", default=None, help="同名字幕的通配符（支持逗号分隔，如 *.srt,*.ass）")
    z.add_argument("--index-dir", type=Path, default=INDEX_DIR)
    z.add_argument("--force", action="store_true", help="已索引的也重建（含重跑 verify）")
    z.add_argument("--reindex", action="store_true",
                   help="重建索引但不重跑 verify，仅对已登记的集生效（解析器改了之后用）")
    z.add_argument("--episode", type=int,
                   help="剧场版/电影单文件用：跳过文件名集号正则，显式指定集号（一次只能给一部）")
    z.add_argument("--lang", choices=VERIFY_LANGS, default="ja",
                   help="verify 对轴语言（ja / zh / en / auto；默认 ja 保兼容）")
    z.add_argument("--audio-stream", type=int, default=None,
                   help="verify 对轴音轨序号 0:a:<N>（默认自动选主音轨）")
    z.add_argument("--workers", type=int, default=INGEST_WORKERS,
                   help=f"按集并发数（默认 {INGEST_WORKERS}；传 1 退回串行）")

    a = ap.parse_args()
    paths.require_data()      # 绝不自动创建 data/：register/build 都会往里写（审计 2-17）

    if a.cmd == "phase0":
        pat, sglob, ep_num = resolve_phase0_preset(a.preset, a.pattern, a.sub_glob, a.episode)
        if ep_num is not None and len(a.videos) != 1:
            raise SystemExit("FAIL --episode / --preset movie 是单文件剧场版/电影的显式集号，一次只能给一部")
        bad = phase0(a.videos, a.anime, a.season, pat, sglob,
                     a.index_dir, a.force, a.reindex, ep_num,
                     lang=a.lang, audio_stream=a.audio_stream,
                     workers=a.workers)
        raise SystemExit(1 if bad else 0)

    if a.cmd == "sources":
        # --sp 与 --season/--episode 互斥且必居其一（argparse 表达不了「二选一必填」）
        if (a.sp is None) == (a.episode is None or a.season is None):
            raise SystemExit("FAIL 二选一：普通集给 --season N --episode N，特典给 --sp N")
        e = register(a.video, a.anime, a.season or 0, a.episode or 0, sp=a.sp)
        tag = format_key(None if a.sp is not None else a.season, a.sp if a.sp is not None else a.episode)
        print(f"OK  {a.anime} {tag}  "
              f"{e['duration']:.1f}s  {e['fps']}  {e['width']}x{e['height']}")
        return

    if a.cmd == "probe":
        tracks = probe(a.video)
        if not tracks:
            print("无内封字幕轨 → 需走 ASR 兜底")
            return
        print(f"{'idx':<5}{'codec':<20}{'lang':<7}{'score':<7}title")
        best = max(tracks, key=lambda x: x.score())
        for t in sorted(tracks, key=lambda t: -t.score()):
            mark = " ←选中" if t is best and t.score() >= 0 else (" [位图不可提]" if t.is_bitmap else "")
            print(f"{t.index:<5}{t.codec:<20}{t.language:<7}{t.score():<7}{t.title}{mark}")
        return

    if a.cmd == "intact":
        bad = 0
        for f in sorted(a.videos):
            ok, detail = intact(f)
            bad += not ok
            print(f"{'OK  ' if ok else 'FAIL'}  {detail:<48}{f.name}")
        print("-" * 60)
        print(f"{len(a.videos) - bad}/{len(a.videos)} 完整")
        raise SystemExit(1 if bad else 0)

    if a.cmd == "verify":
        ok, lines = verify(a.video, a.subtitle, a.seed, lang=a.lang, audio_stream=a.audio_stream)
        print(f"{a.video.name}")
        for ln in lines:
            print(ln)
        print("PASS 轴对得上，可以进索引" if ok else "FAIL 轴对不上，不许进索引")
        raise SystemExit(0 if ok else 1)

    if a.cmd == "subs":
        try:
            out = extract(a.video, a.out)
            print(f"OK 内封提取 → {out}")
        except LookupError as ex:
            print(f"无法内封提取（{ex}），转 ASR")
            out = transcribe(a.video, a.out, language=a.lang, audio_stream=a.audio_stream)
            print(f"OK ASR 转录 → {out}")
        return

    subs_path = a.video.with_suffix(".zh.ass")
    try:
        extract(a.video, subs_path)
        src = "内封"
    except LookupError:
        subs_path = a.video.with_suffix(".zh.srt")
        transcribe(a.video, subs_path, language=a.lang, audio_stream=a.audio_stream)
        src = "ASR"
    n = build(subs_path, a.anime, a.season, a.episode, a.index_dir)
    print(f"OK [{src}] {a.video.name} → {n} 个检索单元")


if __name__ == "__main__":
    main()
