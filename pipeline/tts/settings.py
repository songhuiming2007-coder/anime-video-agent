"""TTS 配置模型、稿件解析、文本注音清洗、音色/情绪/停顿与采样纯函数。"""

from __future__ import annotations
import contextvars
import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from .. import paths  # 必须在任何 HF 库之前，把模型缓存钉到 SSD
from .. import g2p
from .. import tts_daemon
from ..script_fields import (
    DEFAULT_TURN_GAP,
    DEFAULT_VOICE,
    find_single_line_fields,
    iter_segment_blocks_with_music_gap,
    merge_voices_dict,
    parse_pause_value,
    parse_positive_cpm,
    validate_voice_entry,
)


_DEFAULT_CONFIG_DIR = paths.CONFIG

CONFIG = _DEFAULT_CONFIG_DIR / "voice.json"

EXAMPLE_CONFIG = _DEFAULT_CONFIG_DIR / "voice.example.json"

_ACTIVE_VOICE_TABLES: contextvars.ContextVar[tuple[dict, dict[str, str]] | None] = (
    contextvars.ContextVar("_ACTIVE_VOICE_TABLES", default=None)
)

def active_config_path() -> Path:
    """优先尊重对 `tts.CONFIG` 的显式打桩；未单改 `tts.CONFIG` 时跟随 `paths.CONFIG`。"""
    if CONFIG != _DEFAULT_CONFIG_DIR / "voice.json":
        return CONFIG
    return paths.CONFIG / "voice.json"

@contextmanager
def use_voice_cfg(cfg: dict):
    """在 run / probe / rerun_labels 作用域内将已加载的基配置绑定给读音表/歌名表查询。"""
    tok = _ACTIVE_VOICE_TABLES.set((cfg, g2p.load_injections(cfg)))
    try:
        yield
    finally:
        _ACTIVE_VOICE_TABLES.reset(tok)

def current_voice_cfg() -> dict:
    active = _ACTIVE_VOICE_TABLES.get()
    if active is not None:
        return active[0]
    return _voice_cfg(active_config_path())

CPM = paths.conf("script.cpm", 380)   # 与 check_script 同源同 fallback；真值在

                                      # config/project.json（2026-08-10 校准 315），
                                      # 注释不再声称「同源」却各写各的数
DUR_BAND = (0.5, 2.0)   # 单段实际时长 / 估算时长的允许区间，超出说明念飞了

MAX_CER = 0.20      # 回读音节错误率上限。ASR 自身的听岔约 5%，留了余量

ATTEMPTS = 3

@dataclass
class Segment:
    """稿件里的一段口播。label 是稿件标注的段落号，可能不连续。

    `emotion`/`speed`/`voice`/`pause` 是**可选**字段：不写时为 None，
    `emotion`/`speed` 由 `resolve_emotion`/`resolve_speed` 落到默认值（平静叙述/中），
    `voice` 为 None 时走 `config/voice.json` 顶层默认 `ref_audio`，
    `pause` 为 None 时由 `resolve_tail_pause` 按是否换人落到 `turn_gap`/`para_gap`——旧稿零迁移。
    """

    index: int      # 出现顺序，1-based，决定文件名与渲染顺序
    label: str      # 稿件里写的「段落 N」
    text: str
    emotion: str | None = None   # 受控词表内的情绪名（check_script 已拦表外值）
    speed: str | None = None     # 慢/中/快（check_script 已拦表外值）
    voice: str | None = None     # 可选：voice.json `voices` 表内的音色名（不写走默认 ref_audio）
    pause: float | None = None   # 可选：本段说完后的显式留白秒数（覆盖 para_gap / turn_gap）
    followed_by_music: bool = False  # 本段与下一段落间夹有前景音乐段（非背景铺底）时不按紧接换人加 turn_gap

@dataclass
class Take:
    """一段的最终成品。duration 由 ffprobe 复核，不信模型自报。

    `sentences` 记每一句在本段内的起点与时长。**这是字幕分卡的依据**——
    按句合成本来就是分开量的，把它记下来，字幕就能按句上屏而不必整段一张卡。
    整段一张卡的后果是长段落要折三行糊住半个画面。
    """

    index: int
    label: str
    text: str
    file: str
    duration: float
    cer: float
    attempts: int
    sentences: list[dict] | None = None
    qc_skip: str | None = None   # "asr-blind" = ASR 对音色严重失真，CER 不可用，交人前必须人耳确认
    speakable: str | None = None  # 实际喂给模型的文本（剥引号+读音替换后）：段级复用比对的依据
    # v2 新增（架构设计 3.3）：情感与语速声明必须与合成结果一起进 manifest，
    # eval 才能按情绪分组统计 f0/停顿——回答「情感声明是否真的改变了声学输出」，
    # 防止情绪字段沦为写了不生效的安慰剂。
    emotion: str | None = None
    speed: str | None = None
    # 级联仲裁通过（架构设计三.5）：主读不过、仲裁读通过。落痕是为了观察
    # 仲裁率——某段仲裁率 >30% 说明主读对该音色系统性失真，需与 ASR 盲区同源审查。
    asr_arbitrated: bool | None = None
    # 拼音直注的替换记录（架构设计三.2 要点 3）：机器做的替换与 readings 表
    # 一样需要可审计。
    g2p_injections: list[dict] | None = None
    # **产出这段音频的引擎代码版本**（见 SYNTH_LOGIC_VERSION）。段级而不是 manifest 级：
    # 分次重跑会做出「同一期里新老逻辑混着」的 manifest，顶层一个数字表达不了它。
    # 陈旧段**不拦复用**（2026-09-13 拍板：不替人花钱），但逐段标出来，运行结尾报账。
    synth_logic: int | None = None
    # 该段每个合成单元当时实际用的**钉种子**（元素 None = 那道单元走派生式）。
    # 段级复用判据的一部分：改了 segment_seeds 却不重做，就是「配置里写了不生效」。
    seed_pins: list[int | None] | None = None
    # 该段每个合成单元**实际用掉的种子**（生效值，不是「没钉」这种说法）。
    # 审计与 eval 用：manifest 里直接能读到这段音频是哪个种子产的，不必反推公式。
    seeds_used: list[int] | None = None
    # 产出这段音频时的**全局基准** seed_offset。判据用：它一变，所有没钉种子的段
    # 实际用的种子都跟着变（2026-09-13 补）。此前只比 segment_seeds，于是改基准
    # 是「改了没生效」——旧音频原地复用，没有任何一处会说话。
    # **只记不拦**：要不要重做由人点名（`--redo` / `--redo stale`），判据不替人花钱。
    seed_base: int | None = None
    # 分段多音色声明与实际生效的参考干声键（均在声明了 `音色:` 时落盘，默认音色为 None）：
    # 段级复用判据的一部分——改段内音色名或换 voices 表中该音色的 ref_audio/icl_anchor_audio，
    # 仅受影响段自动重做，其余段照常复用。
    voice: str | None = None
    voice_ref: str | None = None
    # 本段末尾实际补上的纯静音秒数（来自显式 `停顿:`、换人默认 `turn_gap` 或 `para_gap`）。
    # 落盘后若只调 `停顿:` 或 `turn_gap`，可按此值无损重垫尾静音（免重跑 TTS 模型）。
    pause_after: float | None = None
    # 默认音色下实际生效的情绪 ICL 覆盖锚点键（`<icl_anchor_audio>#<sha8(text)>`）；
    # 沿用顶层默认锚点或使用命名音色时为 None。用于段级精准增量复用：
    # 改某段 `情绪:` 或替换该情绪锚点时，只重配受影响段，不波及全篇。
    emotion_anchor: str | None = None

# ---------- 稿件解析 ----------

def parse_script(path: Path) -> list[Segment]:
    """稿件 → 口播段。**按段落块切，`配音：` 可在块内任意位置**（2026-08-16
    审计 2-19 改）：旧正则要求「配音：」紧跟段落标题，标题与配音之间夹一个
    `画面：` 块的段会被静默跳过、后续段序号全部前移，只能靠 clips 的段数
    对账兜住且报错指错方向。与 clips.parse_shots / check_script.parse 同口径。
    块边界统一截断于 `## 音乐段`/`## 章节`/`### 子节`，避免跨块误吞字段。
    """
    text = path.read_text(encoding="utf-8")
    segs: list[Segment] = []
    for label, block, has_music_gap in iter_segment_blocks_with_music_gap(text):
        vo = re.search(r"^配音[：:][ \t]*([^\r\n]*\S[^\r\n]*)$", block, re.M)
        if not vo:
            if has_music_gap and segs:
                segs[-1] = replace(segs[-1], followed_by_music=True)
            continue
        # 可选字段：不写 = None，与 check_script 同口径。
        # 全角/半角冒号都认——稿件里中英冒号混用是常态；要求含非空字符避免纯空白行误建空值。
        emo = re.search(r"^情绪[：:][ \t]*([^\r\n]*\S[^\r\n]*)$", block, re.M)
        spd = re.search(r"^语速[：:][ \t]*([^\r\n]*\S[^\r\n]*)$", block, re.M)

        voi_vals = find_single_line_fields(block, "音色")
        if len(voi_vals) > 1:
            raise SystemExit(
                f"FAIL 段落 {label} 重复声明了 {len(voi_vals)} 条 `音色:` 字段（每段只能声明一个）"
            )
        voice_val: str | None = None
        if voi_vals:
            if not voi_vals[0]:
                raise SystemExit(f"FAIL 段落 {label} 的 `音色:` 字段为空")
            voice_val = voi_vals[0]

        pau_vals = find_single_line_fields(block, "停顿")
        if len(pau_vals) > 1:
            raise SystemExit(
                f"FAIL 段落 {label} 重复声明了 {len(pau_vals)} 条 `停顿:` 字段（每段只能声明一个）"
            )
        pause_val: float | None = None
        if pau_vals:
            try:
                pause_val = parse_pause_value(pau_vals[0])
            except ValueError as ex:
                raise SystemExit(f"FAIL 段落 {label} 的 `停顿:` 字段无效：{ex}") from ex

        segs.append(Segment(
            len(segs) + 1, label, vo.group(1).strip(),
            emo.group(1).strip() if emo else None,
            spd.group(1).strip() if spd else None,
            voice_val,
            pause_val,
            followed_by_music=has_music_gap,
        ))
    if not segs:
        raise SystemExit(f"FAIL 没从 {path} 解析出任何「## 段落 N + 配音：」，检查稿件格式")
    return segs

# Qwen3-TTS PyTorch 版只认语言**全名**，不认 ISO 码（2026-09-11 云端实测抓出：
# 传 lang_code="zh" 直接 ValueError）。voice.json 的 lang_code 是给 mlx 版用的，
# 两版对同一字段的解释不同，所以这里必须做一层翻译，不能让配置原样透传。
_QWEN3_LANG_NAMES = {
    "zh": "chinese", "zh-cn": "chinese", "chinese": "chinese",
    "en": "english", "english": "english",
    "ja": "japanese", "jp": "japanese", "japanese": "japanese",
    "ko": "korean", "korean": "korean",
    "fr": "french", "french": "french",
    "de": "german", "german": "german",
    "it": "italian", "italian": "italian",
    "pt": "portuguese", "portuguese": "portuguese",
    "ru": "russian", "russian": "russian",
    "es": "spanish", "spanish": "spanish",
    "auto": "auto",
}

def qwen3_language_name(code: str | None) -> str:
    """把 voice.json 的 lang_code 翻成 Qwen3-TTS 认的语言名（纯函数）。

    未知码**报错而非猜**：猜错的语言会静默改变输出（比如把中文旁白按日语念），
    而这是听感上要整期返工的错误，必须早失败（S1）。
    """
    key = (code or "auto").strip().lower()
    if key not in _QWEN3_LANG_NAMES:
        raise SystemExit(
            f"FAIL 未知语言码 {code!r}。Qwen3-TTS 只认 "
            f"{sorted(set(_QWEN3_LANG_NAMES.values()))}，请检查 config/voice.json 的 lang_code。"
        )
    return _QWEN3_LANG_NAMES[key]

def cuda_device_index(device_map: object) -> int:
    """从 `device_map` 解析目标 CUDA 设备编号，默认 0。"""
    if isinstance(device_map, int):
        return device_map
    if isinstance(device_map, str) and device_map.startswith("cuda:"):
        tail = device_map.split(":", 1)[1].strip()
        if tail.isdigit():
            return int(tail)
    return 0

_QWEN3_DTYPE_ALIASES = {"fp16": "float16", "bf16": "bfloat16"}

def normalize_qwen3_dtype_name(raw: object) -> str:
    """将 Qwen3 CUDA `dtype` 配置规整为 `torch.<name>` 属性名，兼容大小写、空白与 fp16/bf16 别名。"""
    name = str(raw or "bfloat16").strip().lower() or "bfloat16"
    return _QWEN3_DTYPE_ALIASES.get(name, name)

TTS_DAEMON_IDLE_S = tts_daemon.TTS_DAEMON_IDLE_S

# ---------- 主流程 ----------

def ref_text_for(ref: Path) -> str | None:
    """参考干声的文本。VoxCPM 这类引擎要 ref_text，IndexTTS 用不上。"""
    book = (paths.ROOT / ref).resolve().parent / "transcripts.json"
    if not book.exists():
        return None
    return json.loads(book.read_text(encoding="utf-8")).get(Path(ref).name)

def load_config(path: Path | None = None) -> dict:
    """读配音配置，支持 `_extends` 覆盖层。

    **为什么要覆盖层**（2026-09-11）：本地 Mac 只装得了 mlx（qwen3_tts），
    云端只装得了 CUDA（indextts2），同一个 `engine` 字段喂不了两边。
    若让云端配置整份复制，两份必然分叉——加一条 readings 词条要改两处，
    漏一处就是静默不一致（而读音分叉的代价是某一期突然念错）。
    覆盖层只写差异，其余字段从基配置继承。
    """
    if path is None:
        path = active_config_path()
    if not path.exists():
        hint = (
            "若首次拉取仓库，先 `cp config/voice.example.json config/voice.json` "
            "并填入本机 `ref_audio`。"
            if path.name == "voice.json"
            else "先跑 `python -m pipeline.tts probe` 选定音色，再把结论写进这个文件。"
        )
        raise SystemExit(f"FAIL 缺少 {path}。{hint}")
    # 前置校验（2026-08-18 复盘②）：坏 JSON / 缺必要键在加载处当场报——
    # 不拦的话，流到 Engine 构造或 _voice_fingerprint 才是裸 KeyError，
    # 报错离病根隔了好几层
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit(f"FAIL {path} 不是合法 JSON：{e}")

    base_name = cfg.get("_extends")
    if base_name:
        base_path = Path(base_name)
        if not base_path.is_absolute():
            base_path = paths.CONFIG / base_name
        if not base_path.exists():
            extra = (
                "（请先在本机 cp config/voice.example.json config/voice.json 填好 ref_audio；"
                "若在云端运行，请先在本机执行 python -m pipeline.cloud push 或 cloud sync-code 同步配置）"
                if base_path.name == "voice.json"
                else ""
            )
            raise SystemExit(f"FAIL {path} 的 _extends 指向不存在的 {base_path}{extra}")
        base = load_config(base_path)
        base_voices = base.get("voices")
        child_voices = cfg.get("voices")
        base_emotions = base.get("emotions")
        child_emotions = cfg.get("emotions")
        base.update({k: v for k, v in cfg.items() if k != "_extends"})
        if isinstance(base_voices, dict) and isinstance(child_voices, dict):
            base["voices"] = merge_voices_dict(base_voices, child_voices)
        if isinstance(base_emotions, dict) and isinstance(child_emotions, dict):
            base["emotions"] = merge_voices_dict(base_emotions, child_emotions)
        cfg = base

    raw_voices = cfg.get("voices")
    if isinstance(raw_voices, dict) and DEFAULT_VOICE in raw_voices:
        raise SystemExit(
            f"FAIL {path} 的 voices 表不能包含保留键 '{DEFAULT_VOICE}'"
            f"（默认音色由顶层 ref_audio 定义）"
        )

    missing = [k for k in ("engine", "model", "ref_audio") if not cfg.get(k)]
    if missing:
        raise SystemExit(
            f"FAIL {path} 缺必要字段：{'、'.join(missing)}。"
            f"engine/model/ref_audio 缺一不可，对照 config/voice.json 的 _note 补齐"
        )
    return cfg

# 按句合成，不按段合成。
#
# **IndexTTS 对整句时长有先验，文本一长就压着念。** 2026-07-29 实测段 17：
#     整段 82 字一次合成  →  14.46s = 5.67 字/秒
#     拆 4 句分别合成      →  20.22s = 4.05 字/秒，句间 3.55–4.51
# 全篇按段合成时语速落在 3.66–5.67（极差 1.55×），且与字数正相关 r=+0.613——
# 也就是说长段落必然念得快，这是系统性的，不是随机波动。听感上就是「语速不统一」。
#
# 按句合成还有个附带好处：单句更短，回读质检的粒度也更细，出问题时能定位到句。
SENT_END = re.compile(r"(?<=[。？！])")

# 单个合成单元的字数上限。超过就在逗号处再断。
#
# 历史演进：
# - 2026-07-29（IndexTTS-1.5）：模型有整句时长压缩先验，超过 30 字会压语速吞字，故定 30。
# - 2026-11-20（Qwen3-TTS 1.7B Base 消融）：Qwen3 无时长压缩先验，反而是按 30 字在逗号处
#   强拆冷启动会把句内 F0/RMS 跳变放大 2–3 倍（C0→C1：21.9 Hz → 8.0 Hz，CER 3.1% → 1.9%）。
#   升至 90 字后正常整句一次合成（下游 render._split_long 照常按显示行宽拆字幕卡），
#   仅极端超长复句（>90 字）仍保留逗号兜底。
MAX_SYNTH_CHARS = 90

# 句间停顿。2026-11-23 改用 25ms 帧 RMS（-45 dBFS）裁净首尾死静音并保留 30ms 气口后，
# 句间总停顿 = 0.03 + 0.46 + 0.03 = 0.52s（复刻旧版真实成片 B0_prod_actual 节奏，
# 消除 ICL 首尾 0.7–0.9s 近静音漏裁造成的 1.55–1.83s 冷场，又不致过紧）。
SENT_GAP = 0.46

# 裁静音门限：主口径走 25ms 窗 RMS > TRIM_RMS_DB（与 _longest_gap 的 GAP_DB 同口径），
# 防止 -64 dB 死静音里零星 -53 dB 单点微底噪骗过单采样点阈值；极短片段（< 1 窗）退回 TRIM_DB。
TRIM_DB = 1e-3

TRIM_RMS_DB = -45.0

TRIM_WIN_S = 0.025

TRIM_HOP_S = 0.010

TRIM_PAD_S = 0.030

# D180（2026-12-09）：中文包裹类引号/书名号不再一律删空导致专名与正文黏连（`CD《StarRingChild》`→`CDStarRingChild`），
# 改为在两侧均邻近发音正文且无既有停顿标点时转成逗号 `，` 给出气口（本地 MLX Qwen3-TTS 实测：
# 删空在《Kowairo》与「比弦乐器……」处均 0ms 停顿；转 `，` 后两处分别产出 260–280ms 与 580ms 自然停顿，
# 书名号连排场景产出 380–560ms 停顿，Whisper 回读零额外音节）。ASCII 引号/撇号与括号仍静默剥除，
# 避免撕裂英文缩写/所有格（`we'll`、`Rockin'on`、`Heaven's Feel`）。
_PAUSE_MARKS = re.compile(r"[“”‘’「」『』《》〈〉【】]+")

_SILENT_MUTE = re.compile(r"[\"'（）()\[\]]")

_BOUNDARY_PUNCT = frozenset("，。！？；：、—…,.!?;: \t\n")

# 状语助词「地」（读 de）正向白名单架构：只改写高置信状语模式，绝不默认把未收录名词/专名改成「的」。
# 1) 叠词状语：覆盖 AA（轻轻/缓缓/静静）、ABB（冷冰冰/急匆匆）、AABB（清清楚楚/原原本本）、
#    ABCC（小心翼翼）以及 一X一X / 一个X一个X（一句一句/一个字一个字）。
_DI_REDUPLICATED_ADV_RE = re.compile(
    r"(?:"
    r"([\u4e00-\u9fff])\1"
    r"|一([\u4e00-\u9fff])一\2"
    r"|一个([\u4e00-\u9fff])一个\3"
    r")地(?=[\u4e00-\u9fff，、])"
)

# 2) 多字固定状语与四字成语前缀
_DI_MULTI_ADV_RE = re.compile(
    r"(?:"
    r"毫不[\u4e00-\u9fff]{2}|毫无[\u4e00-\u9fff]{2}|不可[\u4e00-\u9fff]{2}|不知[\u4e00-\u9fff]{2}|"
    r"不约而同|理所当然|理直气壮|严丝合缝|原封不动|声嘶力竭|撕心裂肺|马不停蹄|煞有介事|"
    r"直截了当|干脆利落|心照不宣|漫不经心|破天荒|不自觉|不疾不徐|一动不动|一字不差|"
    r"一件不落|一字不落|一个不落|毫秒不差|有意识|无意识|下意识|无预兆|不漏气|闪闪发光|"
    r"满眼笑意|眼眶通红|无心理防线|发自内心|真心实意|全神贯注|目不转睛|不动声色|不以为然|"
    r"津津有味|聚精会神|一点不留|滤镜不留|同样|一样|奇迹般|魔术般|本能般"
    r")地(?=[\u4e00-\u9fff，、])"
)

# 3) 高频纯副词词干（刻意排除「小心」「伤心」等可直接带名词宾语/定语的词，防误伤「小心地雷」「伤心地带」）
_DI_STEM_ADV_RE = re.compile(
    r"(?:"
    r"真切|真实|真诚|平静|冷静|坚定|坚决|愤怒|冷漠|冷淡|笨拙|熟练|完整|直接|彻底|真正|"
    r"罕见|巧妙|精准|准确|自然|本能|机械|麻木|贪婪|艰难|自豪|惊讶|惊喜|激动|无声|平淡|"
    r"安静|干脆|粗暴|严密|严厉|严肃|严格|耐心|诚心|真心|专心|细心|开心|放心|热心|虚心|"
    r"狠心|静心|温柔|温和|温暖|腼腆|害羞|礼貌|认真|仔细|细致|清楚|清晰|明确|直白|坦诚|"
    r"纯粹|由衷|不停|不断|持续|连续|永远|永久|长久|深情|热情|淡定|从容|优雅|轻快|轻松|"
    r"轻盈|轻声|大声|小声|低声|高声|放声|失声|打趣|漂亮|精彩|完美|成片|成群|主动|被动|"
    r"刻意|故意|有意|无意|暗自|独自|单独|共同|联合|公开|秘密|正式|完全|充分|广泛|深入|"
    r"全面|迅速|快速|飞快|急速|缓慢|逐渐|逐步|反复|频繁|偶尔|偶然|意外|突然|骤然|猛然|"
    r"悄然|毅然|欣然|坦然|默然|黯然|断然|公然|悍然|赫然|贸然|徒然|凄然|恍然|浑然|天然|"
    r"显然|必然|竟然|居然|依然|仍然|照常|正常|异常|格外|特别|尤其|极力|尽力|全力|拼命|"
    r"奋力|用力|使劲|吃力|费力|轻易|顺利|成功|圆满|遗憾|无奈|痛苦|悲伤|悲痛|绝望|疯狂|"
    r"狂热|痴迷|专注|投入|沉浸|积极|消极|猛烈|剧烈|强烈|激烈|热烈|天真|幼稚|单纯|固执|"
    r"倔强|拼死|死命|肆意|随意|任意|放肆|克制|谨慎|审慎|客气|友好|冷酷|无情|残酷|狠毒|"
    r"恶毒|轻柔|柔和|猛"
    r")地(?=[\u4e00-\u9fff，、])"
)

# 语法结构保护：状语「地」绝不会紧跟「的/之/里」；强名词首字保护防「自然地理」「天然地貌」「秘密地点」「发生猛烈地震」等跨词碰撞
_DI_NON_ADV_FOLLOWERS = frozenset("的之里")
_DI_STRONG_NOUN_TAIL = re.compile(
    r"地(?:"
    r"方|雷|面|带|球|狱|盘|基|图|位|址|区|板|毯|铁|步|平|点|理|貌|热|形|势|壳|脉|磁|核|幔|"
    r"标|段|名|底|缝|窖|主|痞|沟|瓜|鼠|精|牢|租|税|亩|契|界|缘|域|藏|府|宫|库|穴|洞|坑|气|质|层|皮|"
    r"产(?!生)|震(?!动)|表(?!示|达|现|态|明|决|演|白)|道(?!出|破|明|来|谢|歉|别|喜)|摊(?!在|开|上|平)|"
    r"上(?!下|升|涨|扬|前|去|来)|下(?!降|落|沉|滑|跌|坠|去|来)"
    r")"
)
_DI_REDUPLICATED_NOUN_TAIL = re.compile(
    r"地(?:方|雷|球|狱|盘|基|图|位|址|区|板|毯|铁|点|理|貌|热|形|势|壳|脉|磁|核|幔|标|段|名|底|缝|窖|主|痞|沟|瓜|鼠|精|牢|租|税|亩|契|界|缘|域|藏|府|宫|库|穴|洞|坑|气|质|层|皮)"
)
_DI_VERB_REDUP_CHARS = frozenset("看听走试想找问说扫拖擦挖拍摸踩踏逛跑坐站躺睡画写查测量选买租卖建修盖种耕")

def normalize_adverbial_di(s: str, *, protected_mask: list[bool] | None = None) -> str:
    """将口播文本中的状语助词「地」（读 de）转为「的」，默认不触碰任何名词/专名中的「地」（读 dì）。

    采用正向高置信状语白名单（叠词 + 多字固定状语 + 高频纯副词词干），避免黑名单法漏掉未收录名词
    （如「房地产」「海地」「随地」「菊地创」「小心地雷」「伤心地带」）导致静默误改；同时支持
    `protected_mask` 跳过显式 `readings`/`pinyin_injections`/段级 `overlay` 覆盖区间。纯函数。
    """
    if "地" not in s:
        return s
    out = list(s)
    strong_noun_di = {m.start() for m in _DI_STRONG_NOUN_TAIL.finditer(s)}
    redup_noun_di = {m.start() for m in _DI_REDUPLICATED_NOUN_TAIL.finditer(s)}

    def _can_rewrite(di_pos: int, *, redup: bool = False) -> bool:
        if protected_mask is not None and protected_mask[di_pos]:
            return False
        if di_pos <= 0 or di_pos + 1 >= len(s):
            return False
        if s[di_pos + 1] in _DI_NON_ADV_FOLLOWERS:
            return False
        if redup:
            if s[di_pos - 1] == "地" or di_pos in redup_noun_di:
                return False
            # 动词叠词（如「扫扫地面」「看看地下」）后接名词首字不转换
            if s[di_pos - 1] in _DI_VERB_REDUP_CHARS and (
                di_pos in strong_noun_di or s[di_pos + 1] in ("下", "上")
            ):
                return False
            return True
        return di_pos not in strong_noun_di

    for m in _DI_REDUPLICATED_ADV_RE.finditer(s):
        di_pos = m.end() - 1
        if _can_rewrite(di_pos, redup=True):
            out[di_pos] = "的"
    for pat in (_DI_MULTI_ADV_RE, _DI_STEM_ADV_RE):
        for m in pat.finditer(s):
            di_pos = m.end() - 1
            if _can_rewrite(di_pos, redup=False):
                out[di_pos] = "的"
    return "".join(out)

def _apply_readings_with_mask(
    s: str, readings: dict[str, str], inj: dict[str, str]
) -> tuple[str, list[bool]]:
    """按 `readings` 顺序做替换（跳过与 `inj` 同键条目），同时返回替换产出的受保护字符掩码。"""
    mask = [False] * len(s)
    for src, rep in readings.items():
        if not src or src in inj or src not in s:
            continue
        out_chars: list[str] = []
        out_mask: list[bool] = []
        i = 0
        src_len = len(src)
        rep_mask = [True] * len(rep)
        while True:
            pos = s.find(src, i)
            if pos == -1:
                out_chars.append(s[i:])
                out_mask.extend(mask[i:])
                break
            out_chars.append(s[i:pos])
            out_mask.extend(mask[i:pos])
            out_chars.append(rep)
            out_mask.extend(rep_mask)
            i = pos + src_len
        s = "".join(out_chars)
        mask = out_mask
    return s, mask

def _mute_for_speech(s: str) -> str:
    """剥除纯书面符号，同时在中文书名号/引号边界保留逗号气口（D180）。纯函数。"""
    s = _SILENT_MUTE.sub("", s)

    def _repl(m: re.Match[str]) -> str:
        left = s[:m.start()].rstrip()
        right = s[m.end():].lstrip()
        if not left or not right:
            return ""
        if left[-1] in _BOUNDARY_PUNCT or right[0] in _BOUNDARY_PUNCT:
            return ""
        return "，"

    s = _PAUSE_MARKS.sub(_repl, s)
    return re.sub(r"[ \t]+，", "，", s)

@lru_cache(maxsize=8)
def _voice_cfg(path: Path) -> dict:
    """voice.json 按路径缓存：同一份配置一个进程只读一次。

    `speakable` 每句都要调，绝不能每句读一次盘（下面 `_readings` 的注释
    早就写明了这条约束）。**按路径做缓存键**而不是零参缓存：测试会
    monkeypatch `CONFIG` 指到临时文件，零参缓存会让后来的用例吃到上一个
    用例的脏缓存（红队核实的假红陷阱）；路径变了自然 miss。

    `config/voice.json` 本机未创建（如 CI / fresh clone）时，回退读同目录
    `voice.example.json`（或返回空字典），确保纯函数测验与受控词表查询可用。
    """
    p = Path(path)
    if not p.exists() and p.name == "voice.json":
        example = p.with_name("voice.example.json")
        if example.is_file():
            p = example
        elif EXAMPLE_CONFIG.is_file():
            p = EXAMPLE_CONFIG
        else:
            return {}
    elif not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))

@lru_cache(maxsize=8)
def _injections_for(path: Path) -> dict[str, str]:
    """按路径缓存 `pinyin_injections`（TONE3 统一表示，引擎语法由 g2p 分派）。"""
    return g2p.load_injections(_voice_cfg(path))

def _readings() -> dict[str, str]:
    """`config/voice.json` 的读音替换表（键 = 原文词，值 = 合成侧同音替换词）。

    **IndexTTS 念错多音字/生僻字没有参数能修**——读音由模型内部判断。
    只能在合成文本上换成模型不会念错的同音字（2026-08-09 实测：
    喰种→餐种、绚都→绚督 有效）。字幕用稿子原文，替换只发生在合成侧。
    每次合成句都调 speakable，表必须只读一次，不能每句读文件。

    **v2 起降级为「逐案 override」**：音读泄漏改由 `g2p` 的拼音直注层治理，
    本表只保留自动注音仍读错的残余个例。
    """
    return current_voice_cfg().get("readings", {})

def _injections() -> dict[str, str]:
    """voice.json 的 `pinyin_injections`（TONE3 统一表示，引擎语法由 g2p 分派）。"""
    active = _ACTIVE_VOICE_TABLES.get()
    if active is not None:
        return active[1]
    return _injections_for(active_config_path())

def speakable_traced(
    s: str, engine_kind: str, overlay: dict | None = None, label: str | None = None
) -> tuple[str, list[dict]]:
    """念得出来的那份文本 + 注入记录（v2 链路，架构设计三.2）。

    链路：剥不发音符号 → readings 逐案 override → 拼音直注。

    **两层分工（2026-09-12 修正）：**
      · 与拼音表**同键**的 readings 条目跳过：同键一律交拼音——拼音对模型是
        物理阻断（无日语语义映射可借调），同音字只是概率规避（换个字赌它不漂）。
      · 其余 readings 条目必须**抢在直注之前**跑。旧顺序（先直注、后 readings）
        有一个静默失效：readings 的长键只要含一个会被注入的子串就整条失配，
        于是落到更短的键上。2026-09-12 EGOIST 一期顺听实录：长键「koeda 以活人
        身份走上台前」含 g2p 会注入的「台前」→ 失配 → 落到短键 `koeda→こえだ`
        → **整句被 Qwen3 当日语念**（人耳确认，Whisper 三次回读全是乱码）。
        旧顺序下 60 余条同键条目也一直在静默死着（拼音先吃掉了原文）。

    顺序反过来（readings 全覆盖在前）也不行：那会把 60 余个已在拼音表里的词
    从「拼音直注」降级成「同音字替换」，是拿强手段换弱手段。
    """
    s = _mute_for_speech(s)
    inj = _injections()
    if overlay:
        from .. import corrections

        eff = corrections.effective_injections(overlay, label)
        inj = {**inj, **eff}
    s, locked = _apply_readings_with_mask(s, _readings(), inj)
    if "地" in s:
        for key in inj:
            if "地" not in key:
                continue
            start = 0
            klen = len(key)
            while True:
                pos = s.find(key, start)
                if pos == -1:
                    break
                for idx in range(pos, pos + klen):
                    locked[idx] = True
                start = pos + 1
        s = normalize_adverbial_di(s, protected_mask=locked)
    s, applied = g2p.inject(s, inj, engine_kind)
    return s, applied

def speakable(
    s: str, engine_kind: str = "qwen3_tts", overlay: dict | None = None, label: str | None = None
) -> str:
    """念得出来的那份文本。字幕用原文，合成用这个。"""
    return speakable_traced(s, engine_kind, overlay=overlay, label=label)[0]

# 默认情绪/语速/音色：不写字段的段落落到这些默认值，行为与单音色期一致。
DEFAULT_EMOTION = "平静叙述"

DEFAULT_SPEED = "中"

def emotion_anchor_pair(emo_name: str, emo_params: dict | None) -> tuple[str | None, str | None]:
    """解析并校验情绪条目中的可选成对 ICL 锚点 `(icl_anchor_audio, icl_anchor_text)`。纯函数。"""
    if not isinstance(emo_params, dict):
        return None, None
    raw_audio = emo_params.get("icl_anchor_audio")
    raw_text = emo_params.get("icl_anchor_text")
    if raw_audio is not None and not isinstance(raw_audio, str):
        raise SystemExit(f"FAIL 情绪 '{emo_name}' 的 icl_anchor_audio 必须是字符串或 null")
    if raw_text is not None and not isinstance(raw_text, str):
        raise SystemExit(f"FAIL 情绪 '{emo_name}' 的 icl_anchor_text 必须是字符串或 null")
    anc_audio = raw_audio.strip() if isinstance(raw_audio, str) and raw_audio.strip() else None
    anc_text = raw_text.strip() if isinstance(raw_text, str) and raw_text.strip() else None
    if bool(anc_audio) != bool(anc_text):
        raise SystemExit(
            f"FAIL 情绪 '{emo_name}' 的 icl_anchor_audio 与 icl_anchor_text 必须成对配置（且非空）"
        )
    return anc_audio, anc_text

def emotion_anchor_key(cfg: dict, emotion: str | None, voice: str | None = None) -> str | None:
    """计算默认音色情绪覆写锚点的指纹键 `<icl_anchor_audio>#<sha8(text)>`；
    未覆写或使用非默认命名音色时返回 None。纯函数。
    """
    if norm_voice(voice) is not None:
        return None
    emo_name, emo_params = resolve_emotion(cfg, emotion)
    anc_audio, anc_text = emotion_anchor_pair(emo_name, emo_params)
    if not anc_audio or not anc_text:
        return None
    anc_h = hashlib.sha256(anc_text.encode("utf-8")).hexdigest()[:8]
    return f"{anc_audio}#{anc_h}"

def emotion_anchor_key_for_reuse(
    cfg: dict, emotion: str | None, voice: str | None = None
) -> str | None:
    """复用比对专用版本：配置未提供 emotions 表（如极简单测桩）或未命中时返回 None，
    命中表内条目时严格校验并返回与 `_emotion_anchor_key` 一致的指纹键。
    """
    if norm_voice(voice) is not None:
        return None
    table = {
        k: v
        for k, v in (cfg.get("emotions") or {}).items()
        if not str(k).startswith("_") and isinstance(v, dict)
    }
    name = emotion or DEFAULT_EMOTION
    if name not in table:
        return None
    anc_audio, anc_text = emotion_anchor_pair(name, table[name])
    if not anc_audio or not anc_text:
        return None
    anc_h = hashlib.sha256(anc_text.encode("utf-8")).hexdigest()[:8]
    return f"{anc_audio}#{anc_h}"

def resolve_emotion(cfg: dict, emotion: str | None) -> tuple[str, dict]:
    """情绪名 → (实际生效的情绪名, 引擎参数字典)。纯函数。

    表外词在 check_script 已拦下；这里若再遇一次（比如绕过 check 直接调 run）
    就报错而不静默回退——静默回退会造出「写了但没生效」的安慰剂，
    而防止这种安慰剂正是这两个字段进 manifest 的目的。
    """
    table = {k: v for k, v in (cfg.get("emotions") or {}).items() if not k.startswith("_")}
    name = emotion or DEFAULT_EMOTION
    if name not in table:
        raise SystemExit(
            f"FAIL 情绪 '{name}' 不在 voice.json 的受控词表内（{sorted(table)}）。"
            f"表外词无法映射到引擎参数，也不会进 manifest——不静默回退。"
        )
    params = dict(table[name])
    emotion_anchor_pair(name, params)
    return name, params

def resolve_speed(cfg: dict, speed: str | None) -> tuple[str, float]:
    """语速名 → (实际生效的语速名, 时长系数)。纯函数。"""
    table = {k: v for k, v in (cfg.get("speed") or {}).items() if not k.startswith("_")}
    name = speed or DEFAULT_SPEED
    if name not in table:
        raise SystemExit(
            f"FAIL 语速 '{name}' 不在 voice.json 的受控词表内（{sorted(table)}）。"
        )
    return name, float(table[name])

def resolve_voice(cfg: dict, voice: str | None) -> dict:
    """音色名 → 归一化音色规格字典。纯函数。

    `voice=None` 或保留字 `'default'` 走顶层默认 `ref_audio` 与顶层 ICL 锚点；
    传命名音色名时从 `cfg["voices"]` 查表，**不继承顶层 `icl_anchor_*`**
    （避免默认音色的黄金锚点串进别的说话人，与 `probe --ref` 清掉顶层锚点同源）。
    表外音色直接报错，绝不静默回退到默认音色。
    """
    raw_table = cfg.get("voices")
    if isinstance(raw_table, dict) and DEFAULT_VOICE in raw_table:
        raise SystemExit(
            f"FAIL voice.json 的 voices 表不能包含保留键 '{DEFAULT_VOICE}'"
            f"（默认音色由顶层 ref_audio 定义）"
        )
    if voice is None or voice == DEFAULT_VOICE:
        return {
            "name": None,
            "ref_audio": cfg["ref_audio"],
            "ref_text": cfg.get("ref_text"),
            "icl_anchor_audio": cfg.get("icl_anchor_audio"),
            "icl_anchor_text": cfg.get("icl_anchor_text"),
            "lang_code": cfg.get("lang_code", "auto"),
            "cpm": None,
        }
    table = {
        str(k): v
        for k, v in (raw_table or {}).items()
        if not str(k).startswith("_") and isinstance(v, dict)
    }
    if voice not in table:
        raise SystemExit(
            f"FAIL 音色 '{voice}' 不在 voice.json 的 voices 表内（{sorted(table)}）。"
            f"请先在 config/voice.json 的 voices 中登记该音色，不静默回退到默认音色。"
        )
    entry = table[voice]
    err = validate_voice_entry(voice, entry)
    if err:
        raise SystemExit(f"FAIL {err}")
    ref_audio = entry["ref_audio"].strip()
    raw_anc_audio = entry.get("icl_anchor_audio")
    raw_anc_text = entry.get("icl_anchor_text")
    anc_audio = raw_anc_audio.strip() if isinstance(raw_anc_audio, str) and raw_anc_audio.strip() else None
    anc_text = raw_anc_text.strip() if isinstance(raw_anc_text, str) and raw_anc_text.strip() else None
    raw_cpm = entry.get("cpm")
    voice_cpm = parse_positive_cpm(raw_cpm, owner=f"音色 '{voice}' 的 cpm") if raw_cpm is not None else None
    return {
        "name": voice,
        "ref_audio": ref_audio,
        "ref_text": entry.get("ref_text"),
        "icl_anchor_audio": anc_audio,
        "icl_anchor_text": anc_text,
        "lang_code": str(entry.get("lang_code") or cfg.get("lang_code", "auto")),
        "cpm": voice_cpm,
    }

def _voice_ref_legacy_key(cfg: dict, voice: str | None) -> str | None:
    """兼容 ef461a8..26ab78c 旧 manifest 的 v1 参考干声键（仅 `ref_audio[@icl_anchor_audio]`）。"""
    if voice is None or voice == DEFAULT_VOICE:
        return None
    spec = resolve_voice(cfg, voice)
    if spec["icl_anchor_audio"]:
        return f"{spec['ref_audio']}@{spec['icl_anchor_audio']}"
    return spec["ref_audio"]

def voice_ref_key(cfg: dict, voice: str | None) -> str | None:
    """命名音色进 manifest 与增量复用比对的参考干声键；默认音色（None / 'default'）返回 None。

    包含 ref_audio、icl_anchor_audio + icl_anchor_text 短哈希、ref_text 短哈希与 lang_code，
    确保修改锚点文本、参考文本或语种时自动触发受影响段重配，绝不静默复用旧音频。
    """
    if voice is None or voice == DEFAULT_VOICE:
        return None
    spec = resolve_voice(cfg, voice)
    parts = [spec["ref_audio"]]
    if spec["icl_anchor_audio"]:
        anc_h = hashlib.sha256((spec["icl_anchor_text"] or "").encode("utf-8")).hexdigest()[:8]
        parts.append(f"@{spec['icl_anchor_audio']}#{anc_h}")
    if spec["ref_text"]:
        rt_h = hashlib.sha256(str(spec["ref_text"]).encode("utf-8")).hexdigest()[:8]
        parts.append(f"|rt:{rt_h}")
    parts.append(f"|lang:{spec['lang_code']}")
    return "".join(parts)

def voice_ref_matches(take_vref: str | None, cfg: dict, cur_voice: str | None) -> bool:
    """比对旧 Take 的 voice_ref 与当前配置是否一致，兼容不含 `|lang:` 的 v1 旧多音色 manifest。"""
    if cur_voice is None:
        return take_vref is None
    if take_vref is None:
        return False
    if take_vref == voice_ref_key(cfg, cur_voice):
        return True
    if "|lang:" not in take_vref:
        return take_vref == _voice_ref_legacy_key(cfg, cur_voice)
    return False

def norm_voice(voice: str | None) -> str | None:
    """归一化音色名：保留字 `'default'` 与 None 统一归为 None（走顶层默认音色）。"""
    return None if voice is None or voice == DEFAULT_VOICE else voice

# **句内死寂门禁（D87）。** 2026-10-13《束胸力学》段 6 第 2 句：语音 4.6 s 就念完，引擎又吐出
# 5.8 s 近静音尾巴（-55~-72 dB，中间夹一声 -34 dB 杂音），成片里就是「念到一半愣住」。
# `_trim_silence` 按单个采样 > -60 dBFS 算有声，底噪和那声杂音都够得着，一点没裁；
# 回读 CER 与时长带也都放行了——这类坏样本只能直接量静音。
#
# 门槛取实测：全库 296 段的句内最长静音（50 ms 窗 RMS < -45 dB），正常段 ≤1.75 s
# （多数 ≤1.25 s，逗号气口），段 6 是 4.35 s + 1.75 s 的孤立异常。2.0 s 离正常段有余量。
MAX_INNER_GAP = 2.0

# 每句首尾的淡入淡出长度。
#
# **句子边界必须淡，不能硬拼。** IndexTTS 的 mel 解码遇到停止符就收，尾音是被硬切的，
# `_trim_silence` 也救不了——它按阈值裁，而最后一个「有声样本」本来就在文件末尾，裁无可裁。
# 2026-07-29 实测：37 个句子边界的句尾峰值中位 1513、最高 3022，硬拼上数字静音就是
# 一次包络阶跃，听感是「登」的一声。改成按句合成之后爆点从 20 个涨到 57 个，比改之前更吵。
# 20ms 对语音来说听不出（一个音素通常 50–200ms），但足以把阶跃磨掉。
SENT_FADE = 0.020

def para_gap() -> float:
    """段与段之间的停顿秒数（段落呼吸），`config/project.json` 的 `script.para_gap`。

    2026-08-10 初定 0.4s（彼时单采样裁静音漏留了 ~0.38s 句首静音，实际听感 ~0.78s）；
    2026-11-23 `_trim_silence` 改 25ms 帧 RMS 裁净首尾死静音（仅留 30ms×2 气口）后，
    默认标定为 0.72s（总段间呼吸 0.78s，精准复刻既定成片节奏，经三档人耳盲听拍板）。
    """
    return float(paths.conf("script.para_gap", 0.72))

def _turn_gap() -> float:
    """相邻两段切换说话人时的默认段尾停顿秒数，`config/project.json` 的 `script.turn_gap`。"""
    return float(paths.conf("script.turn_gap", DEFAULT_TURN_GAP))

def resolve_tail_pause(seg: Segment, next_seg: Segment | None = None) -> float:
    """计算本段末尾应补的纯静音秒数（纯函数）。

    优先级：
    1. 稿件显式 `停顿: <秒>` → 按声明值（用于抢话紧接或悬念留白）；
    2. 相邻下一段切换了说话人且中间未隔前景音乐段
       （`not seg.followed_by_music and _norm_voice(seg.voice) != _norm_voice(next_seg.voice)`）
       → `_turn_gap()`（默认 1.08s）；
    3. 同人续说、单音色独白、紧接前景音乐段或全片末段 → `_para_gap()`（默认 0.72s）。
    """
    if seg.pause is not None:
        rounded = round(float(seg.pause), 3)
        return 0.0 if rounded == 0.0 else rounded
    if (
        next_seg is not None
        and not seg.followed_by_music
        and norm_voice(seg.voice) != norm_voice(next_seg.voice)
    ):
        return round(_turn_gap(), 3)
    return round(para_gap(), 3)

# **合成逻辑版本。任何改变合成输出的代码改动都必须 bump 它。**
#
# 为什么需要这个号：增量复用的判据是「文本没变 + 音色没变 + 合成文本没变」，
# 它看不出**引擎代码**变了。2026-09-11 实测栽在这里——修完 seed 与
# voice_clone_prompt 缓存后跑增量重跑，27 段被静默复用为修复前的随机采样产物，
# 只有因注入表变动而 speakable 变化的 7 段重跑，产出一期「新旧混血」音频，
# 而 manifest 已经是新的，看起来一切正常。
#
# 这是 S1「判据测错了对象」在复用维度上的翻版：判据测的是「配置有没有变」，
# 实际需要的是「合成逻辑有没有变」。配置比对覆盖不了代码。
#
# **2026-09-13 拍板改了它的作用方式（不再是「bump 就全量重做」）：**
# 版本号逐段记进 `Take.synth_logic`，陈旧段**不拦复用**，但每段都会被标出来、
# 运行结尾汇总报账（`--redo` 可以只重做你听出来的那几段，`--force` 才全量）。
# 为什么不再自动全量重做：那会直接废掉 WORKFLOW 03.5 的「单段增量重跑」纪律
# （`rm seg-NN.wav` 当时会把全 49 段一起重做），而且自动花掉的钱不归人管。
# 防护从**强制**降为**可见**：谁要拿混血音频交片，manifest 里一行段级记录就是证据。
#
# 版本历史：
#   1 —— Qwen3 CUDA 通道初始（每句重新提取说话人嵌入、无种子控制）
#   2 —— 加 torch.manual_seed + voice_clone_prompt 预计算缓存（2026-09-11）
#   3 —— 首次真正接入复用判据（2026-09-13）：2 只是写进 manifest 从没被读过
#   4 —— 种子口径定案（2026-09-13）：首次 attempt 用全局基准（同段各句一个种子，
#        无段内音色断层）、重试换派生种子（否则重试无意义）；Take 增
#        `seeds_used`（实际用掉的）与 `seed_base`（当时的基准），后者用于基准漂移报账
#   5 —— 段级种子闭环（2026-09-13）：拆句段里某句靠换种子才过质检时，整段**回基准
#        种子**重排一次（不回退、不换采样；过不了就按盲区豁免交人耳）。4 只保证
#        「没钉种子时首次 attempt 同种子」，管不住重试——三期实测段13/22/40 就是
#        「一句 3308/4208/6008 + 邻居 7」的混合采样
#   6 —— 顺听纠错与期级 overlay 接管（2026-09-19，PR2 / r17）：引入 corrections overlay
#        （段级/全局拼音注入与钉种子）接管合成链、speakable 段级比对与 Take 审计；
#        bump 版本以杜绝新老混血与静默复用旧产物。
#   7 —— 句间声学一致性根治（2026-11-20）：固定同语种中文黄金锚点 ICL + 钉死 ref_audio
#        原始 x-vector（端云对齐）、MAX_SYNTH_CHARS 30→90 整句合成、主/子解码采样解耦
#        （0.70/25/p0.90 + 子解码 0.60/25）、修复本地 MLX 透传 lang_code="zh" 静默退化 bug。
#   8 —— 句首尾死静音帧 RMS 精准裁切与停顿重标（2026-11-23）：`_trim_silence` 由单采样
#        -60 dBFS 升级为 25ms 帧 RMS > -45 dBFS + 30ms 气口，根治 ICL 首尾 0.7–0.9s
#        近静音漏裁造成的 1.55–1.83s 冷场；`SENT_GAP` 0.18→0.46s、`para_gap` 0.40→0.72s
#        （总听感 0.52s / 0.78s，精准对齐历史成片呼吸节奏）。
#   9 —— 黄金多锚点 ICL 情绪驱动 + S1 温和采样甜点（2026-12-06）：emotions 词表接入可选
#        `icl_anchor_audio`/`icl_anchor_text`（默认音色替换 ICL 声学前缀并钉死 ref_audio
#        原始 x-vector，命名音色不继承）；主/子解码采样升至 S1 甜点
#        （0.82/35/p0.93，子 0.65/28/p0.90）；Take 记录 `emotion_anchor` 实现段级精准增量复用。
#  10 —— 书名号/引号边界气口停顿（2026-12-09，D180）：`speakable_traced` 改用 `_mute_for_speech`，
#        中文包裹标点（《》「」『』“”〈〉【】）在两侧均有正文且不邻近既有标点时转成逗号 `，`，
#        不再删成空串导致歌名与引语和正文黏连；不含此类标点的纯中文段 speakable 不变，零额外重配。
SYNTH_LOGIC_VERSION = 10

def cfg_with_overlay(cfg: dict, overlay: dict) -> dict:
    """把期级纠错 overlay（钉种子、拼音注入）并进配置。run() 与 rerun_labels() 共用一份。"""
    if overlay.get("segment_seeds"):
        cfg = {
            **cfg,
            "segment_seeds": {**cfg.get("segment_seeds", {}), **overlay["segment_seeds"]},
        }
    # 只把整期级("*")的期级注入并入全局 pinyin_injections；具体段号（如 "83"）必须交由
    # speakable_traced(..., overlay=overlay, label=label) 按段分派，不能污染其他段。
    global_ov_inj = (overlay.get("injections") or {}).get("*")
    if global_ov_inj:
        all_inj = dict(cfg.get("pinyin_injections") or g2p.load_injections(cfg))
        all_inj.update(global_ov_inj)
        cfg = {**cfg, "pinyin_injections": all_inj}
    return {**cfg, "overlay": overlay}

SHARD_MANIFEST_RE = re.compile(r"^manifest\.shard-([1-9]\d*)-of-([1-9]\d*)\.json$")

#: 分片合并实测 WAV 时长与清单 duration 的允许容差（秒）：覆盖 3 位小数取整与 PCM 帧界差，拦截截断/错配音频（S1/N1）
SHARD_WAV_DURATION_TOL_S = 0.15
