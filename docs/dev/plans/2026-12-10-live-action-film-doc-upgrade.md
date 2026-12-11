# 真人电影、电视剧与纪录片扩展改造计划

> 状态：**M1–M4 均已施工落仓（M4：`3e194ef`、`b983936`，机检全绿且文档人审已过）；M1–M3 待真机验收（由人确认）**

## 1. 目标与对应 issue / 相关 ADR

- **目标**：在不破坏现有动漫 / ACG 企划全流程与存量产物兼容性的前提下，补齐 AVA 在**真人电影、多季/长篇电视剧、现实与历史纪录片**三类题材下的硬断裂与剪辑表达短板，使同一套流水线能够稳定承接实拍片源入库、多语种字幕检索、HDR/隔行/异画幅渲染、同期声/采访插播、出处角标与实拍人物识别。
- **对应 issue**：新增中长期演进计划（施工前若拆出独立缺陷单再挂 `docs/dev/issues/README.md` 编号）。
- **相关 ADR / 依据**：
  - [ADR-0003：视觉索引作过滤器](../adr/0003-visual-index-as-filter.md)（通道 1 可插拔要求：「booru tagger 是动漫专用的，换真人影视直接作废，不许让它成为架构里拔不掉的一环」）
  - [ADR-0007：不支持日语无字幕片源](../adr/0007-no-japanese-subs-support.md)（M1 触及该推翻条件：当业务扩展到多语种真人电影与外语纪录片时，须以「语言显式声明/探测 + 多语种 `bge-m3` + 对应语种校验」完整替代原日语-only 假定）
  - [ADR-0010：跨番与 SP 素材池](../adr/0010-cross-anime-and-sp-assets.md)（复用 `anime` 作为「素材池」抽象与 `SPxx` 档案池机制，不做全仓重命名）
  - [ADR-0013：音画同源协议](../adr/0013-dual-mode-clip-protocol.md)（M2 将同期声/原声片段从音乐试听块解耦为独立块类型）
  - [ADR-0015：VLM 意象打标与文-文检索](../adr/0015-vlm-caption-textual-scene-retrieval.md)（M3 升级 `CAPTION_PROMPT_VERSION` 与长镜头采样策略）
  - [ADR-0022：上下文装配与规则分层](../adr/0022-context-assembly-and-agents-md-slimming.md)（M4 通过配置/题材文档扩展写稿规范，不污染核心执行逻辑）
  - [D99 事实关卡规格书](2026-10-15-fact-gate-spec.md)（M4 将 `facts.jsonl` 接入 `adversarial.py` 02.8 对抗审查）

### 总体阶段划分与依赖关系

```text
M1（底座打通：入库/字幕/渲染/长片边界）  ← 跑通第一部真人电影/纪录片的最小闭环
   │
   ├─► M2（叙事与剪辑表达：独立同期声段 + 立体声混音 + 出处角标/头衔条 HUD）
   │
   ├─► M3（实拍视觉感知：InsightFace 真人人脸 + TransNetV2 切镜 + VLM v2）
   │
   └─► M4（事实审查闭环 + 写稿/分桶规范 + 桌面端残留校验收口）
```

各阶段严格按「机制进代码、内容进配置」原则设计，**每完成一个阶段即可独立回归并用于真实做片**，不强制一次性全部上线。

---

## 2. 前置条件

1. **基线绿灯**：开工前必须在仓库根目录跑通 `uv run pytest -q` 与 `cd desktop && npm run typecheck && npm run test`；基线不绿不开工。
2. **环境与盘**：macOS Apple Silicon + 带 `libass` / `zscale` / `tonemap` / `bwdif` 的 `ffmpeg`（施工 M1 前用 `ffmpeg -filters | rg 'zscale|tonemap|bwdif'` 确认滤镜可用）；外置盘 `data/` 仅在实片标定时使用，自动化单元测试严禁依赖外置盘或真实视频。
3. **实测标定样本（仅各阶段真机验收时提供）**：
   - M1：至少 1 部英语或中文真人电影（含外挂双语 SRT 或内封 PGS）+ 1 段 HDR10/HLG 4K 样本 + 1 段 1080i 隔行/4:3 档案素材。
   - M2：至少 1 条 5.1 声道电影对白切片 + 1 条带中文字幕的纪录片 `SPxx` 采访片段。
   - M3：至少 1 部多主角真人电影/剧集（含换装/不同光影/侧脸）+ 1 段含叠化转场与 30s+ 长镜头的实拍片源。

---

## 3. 分阶段改动清单（文件 + 符号/原文锚点）

> 遵循 `docs/dev/plans/README.md` 约定：只列文件与符号/原文片段锚点，不写死行号。

### M1：入库、多语种字幕检索与实拍渲染底座（P0 最小闭环）

**目标**：消除阻断真人电影/剧集/纪录片进入流水线的全部硬断裂，允许在不依赖人脸通道的前提下，靠「锚点 + 多语种字幕索引 + VLM 通道 2 + 正确色彩/画幅渲染」跑通首期真人作品。

| 文件 | 改动锚点与内容 |
|---|---|
| `pipeline/ingest.py` | 1. `SubTrack.score` 与 `extract`：显式识别并过滤图形字幕编码（`hdmv_pgs_subtitle`、`dvd_subtitle`、`dvb_subtitle`、`xsub`），给出走外挂 SRT 或 ASR 的明确指引，不再传给 `ffmpeg -c:s text` 裸崩。<br>2. `_subs_in_window`、`_hear`、`verify`：解除 `KANA` 与 `language="ja"` 硬编码，新增显式 `--lang`（`zh/en/ja/auto`），按源音轨语言提取对应字幕文本（中文取含汉字行、英文/拉丁语取去中文后的拉丁文本、日语保持 `KANA`）；`verify` 输出标注所用语言与音轨号。<br>3. `probe_video` 与 `register`：新增采集视频色彩与扫描规格（`color_transfer`、`color_primaries`、`field_order`、`is_vfr`）及首选音轨流（`audio_stream`、`audio_lang`、`audio_channels`），可选写入 `sources.json`（旧条目缺省按 SDR/逐行/CFR/`a:0` 向后兼容）。<br>4. `EP_PATTERN`、`SUB_GLOB`、`phase0`：保持旧日漫默认行为不破，补充电影/剧集常用集号与 `.srt`/`.ass` 匹配辅助或预设，确保多季美剧/国产剧与单文件电影都能无摩擦入库。 |
| `pipeline/asr.py` | `extract_audio` 与 `run`：支持可选 `audio_stream`（映射 `-map 0:a:<idx>`，避免误抽导演评论轨或次要配音轨）及显式 `language` 参数（保持默认 `"zh"` 兼容现有调用方）。 |
| `pipeline/subindex.py` | 1. `MODEL_NAME` 与 `QUERY_PREFIX`：支持迁移到仓库已用的多语种 **`BAAI/bge-m3`**（或配置化按池指定，默认新索引走 `bge-m3`，`meta()` 如实写入 `model_id`/`dim`，加载时严格校验，绝不混维/混空间）。<br>2. `parse` 与 `_clean`：新增 SRT 听障标记清洗（如 `[music]`、`(laughs)`、`♪...♪`）；处理中英双语单事件 `\N` 合并行（优先保留中文行，若全片无汉字则放行纯外语台词供 `bge-m3` 跨语种检索，不再因缺 `CJK` 整集报空）。 |
| `pipeline/render.py` | 1. `cut` 滤镜链（锚点：`vf = (f"scale={W}:{H}:force_original_aspect_ratio=decrease,"`）：按 `sources.json`（或即时 probe）检测结果注入：<br>   - 隔行源（`tt`/`bb`/`tb`/`bt`）前置 `bwdif=mode=send_frame:parity=auto:deint=interlaced`；<br>   - HDR10 / HLG（`smpte2084` / `arib-std-b67`）走 `zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p`；<br>   - 可选 4:3 / 竖屏 `pillarbox_mode`（`black` 默认不变；`blur` 叠加高斯模糊背景铺底，供档案/访谈片源按池或单期开启）。<br>2. 硬字幕避让（锚点：`Style: VO,{FONT},{FONT_SIZE},...`）：支持在 `config/project.json` 的 `subtitle` 段或单期配置开启 `bg_box: true`（`BorderStyle=3` 半透明黑底框）或覆盖 `margin_v`，避免与国产电影/纪录片自带硬字幕叠字。<br>3. `VT_QUALITY`：支持 `video.vt_quality_by_pool` 按素材池覆盖，实拍颗粒片源按需下调至 `65–68` 或切 `libx264`，不影响存量动漫默认 `75`。 |
| `pipeline/shots.py` | `frames` 与 `_extract`：检测片源为 VFR（`avg_frame_rate != r_frame_rate` 且偏离阈值）时显式报错并给出无损/低损转 CFR 命令或改走按时间戳抽帧路径，避免出现静默错位或无提示失败。 |
| `pipeline/cover.py` | 1. `_notes_points`（锚点：`re.match(r"^\|\s*(\d{1,2}):(\d{2})\s*\|", line)`）：分钟位扩为 `\d{1,3}`，修复 >99 分钟电影名场面静默漏抽。<br>2. `_episode_points`（锚点：`SKIP_HEAD, SKIP_TAIL`、`EP_STEP`）：对单文件长片（如片长 >3600s）支持配置化或按比例计算跳过片尾演职员表与取样步长，避免 2.5 小时电影盲抽 700+ 帧或跳过开场经典镜头。 |
| `pipeline/qc.py` | `BLACK_MAX`（锚点：`BLACK_MAX = 0.5` / `BLACK_MAX_SP = 1.5`）：支持按素材池从 `config/project.json` 读取 `qc.black_max_by_pool`，适配电影暗场与纪录片黑底转场，默认保持 `0.5s` 不变。 |
| `pipeline/keys.py`、`pipeline/vindex.py`、`pipeline/clips.py`、`pipeline/shots.py`、`pipeline/cover.py` | 集号键解析（锚点：`S(\d{2})E(\d{2})` / `S{season:02d}E{episode:02d}`）：统一收口到 `pipeline/keys.py` 辅助函数，支持三位数集号（`S01E100`–`S01E999`，与 `SP100` 同构），向后兼容全部两位 `SxxEyy`。 |
| `tests/` | 新增/扩充纯函数单测（`test_ingest.py`、`test_subindex.py`、`test_render.py`、`test_cover.py`、`test_qc.py`、`test_keys.py`），覆盖图形字幕拒收、多语种窗口抽取、SRT 清洗、HDR/隔行滤镜拼接、硬字幕底框 ASS、三位分钟与三位集号。 |

---

### M2：同期声 / 原声片段一等公民、立体声混音与纪实 HUD（P1 剪辑表达）

**目标**：让电影对白片段、纪录片采访同期声（含 `SPxx` 档案采访）与出处角标/人物头衔条成为一等叙事积木，不再借壳 `## 音乐段`，并把成片混音从单声道升级为立体声。

| 文件 | 改动锚点与内容 |
|---|---|
| `pipeline/music.py`、`pipeline/check_script.py`、`pipeline/clips.py` | 1. 新增独立脚本块 `## 原声段 <编号>`（支持 `来源: \`[池名] SxxEyy|SPxx\` MM:SS.xx-MM:SS.xx`、`原声字幕: 开|关`、`画外音画面:` 可选压画面 B-roll、`淡入出:` 可选覆盖）。<br>2. **解耦音乐铺底门禁**：含 `## 原声段` 但不含 `## 音乐段` 的普通电影/纪录片期，继续沿用 `01-topic.md` 的简单 BGM 配置，**不强制**全片写 `背景铺底` 且允许显式留白；在原声段槽位内自动让底层 BGM 淡出静音让路，槽后恢复。<br>3. `check_script.py` 同步校验 `## 原声段` 语法、源片越界检查与配对字幕索引存在性。 |
| `pipeline/render.py` | 1. `_music_bed` / 原声段音频切片：原声对白与采访采用语音级目标响度（默认与旁白对齐 `-16.0` LUFS，区别于音乐前景 `-19.0`）与短斜坡淡入淡出（默认 `0.06s`，不吃掉首尾音节）；抽取源片音轨时按 `sources.json` 的 `audio_stream` 选轨。<br>2. `_avsync_cues`（锚点：`if key.startswith("SP"): continue`）：取消对 `SPxx` 的硬跳过——只要对应 `SPxx` 存在字幕索引且未写 `原声字幕: 关`，同样自动烧录同步中文字幕；无字幕索引且显式 `原声字幕: 开` 时报错提醒先建索引或关掉。<br>3. **立体声混音链升级**：`_bgm_bed`、`_music_bed`、`_prepare_audio` 与最终合成从 `-ac 1` 升级为 `-ac 2`（单声道 TTS 人声置中上混至双声道，BGM/电影原声保留立体声；5.1/7.1 源片下混立体声采用带中置对白保护的显式 `pan` 系数，不靠裸 `-ac 1` 压平对白）。<br>4. 可选支持「压画面同期声」（音频走原声段，画面可切至声明的 B-roll 片段）及块首尾 J-cut / L-cut 音频提前/延后偏移（受段边界安全守卫约束）。 |
| `pipeline/chapters.py`、`pipeline/render.py` | 复用 libass HUD 与字体预检通路（`verify_hud_fonts`），新增两类纪实叠字：<br>1. `角标: <出处文字>`（角落半透明小号出处标注，如 `资料画面：BBC 1969` / `《奥本海默》(2023)`）；<br>2. `头衔: <姓名> | <身份>`（纪录片受访人 Lower-third 两行名条，首帧出现 4–5 秒后淡出，且与顶部章节栏、底部字幕严格错开安全区）。 |
| `tests/` | 新增 `test_soundbite.py`（或扩充 `test_music.py`、`test_render.py`、`test_chapters.py`、`test_check_script.py`），覆盖原声段与普通 BGM 共存、响度/短淡入参数、`SPxx` 原声字幕、立体声与 5.1 下混滤镜、HUD 安全区几何不重叠。 |

---

### M3：实拍视觉感知升级（真人人脸 + 实拍切镜 + VLM v2）（P1 视觉索引）

**目标**：让通道 1（角色在场）与通道 2（画面语义）在真人电影、多季剧集和纪录片上达到与动漫同级的可信度与可标定性。

| 文件 | 改动锚点与内容 |
|---|---|
| `pipeline/faces.py`、`pipeline/vindex.py` | 1. 在 `faces.py` 中抽象 `FaceBackend`（`ccip` 保持原样不变；新增 `arcface` 实拍后端，采用 InsightFace **RetinaFace 检测 + 5 点仿射对齐 + ArcFace `w600k_r50` ONNX** 嵌入，不走动漫 `face_expand=1.6`）。<br>2. `config/project.json` 的 `visual.presence_producer` 支持按池覆盖（`ccip` / `arcface` / `tagger` / `none`），逐池标定阈值键（`arcface_same` / `arcface_margin`）沿用 `_calibrated` 缺键硬失败机制，不许跨片抄数。<br>3. `vindex.load_presence` 与 `write_presence` 沿用统一格式，记录 `producer="arcface"`、模型 revision 与 `decision_threshold`，跨 producer 严禁混比分数（ADR-0003/ADR-0004）。<br>4. 仅当启用 `arcface` 时才延迟导入其推理依赖，保持现有测试与动漫路径零额外开销；HF/模型下载严格遵守 `paths` 先导守卫（`test_repo_guards.py`）。 |
| `pipeline/shots.py` | 1. 增加可选实拍切镜后端 **`transnetv2`**（配置键 `visual.shot_detector.<池>`，默认仍为 `scdet` 保兼容）：解决实拍电影/纪录片中叠化（dissolve）、慢淡出、手持晃动、闪光灯导致的 `scdet` 漏切与过切；产物 `shots/<池>_<键>.json` 保持同构，写入 `meta.detector = "transnetv2"`。<br>2. `caption_points`（锚点：`CAPTION_LONG_SHOT = 8.0` / `CAPTION_POINTS = (0.25, 0.5, 0.75)`）：对超长实拍镜头（如 >20s 的单镜头调度或访谈）提供自适应等距多帧采样策略（带上限封顶防 token 爆炸），并将采样规格如实写入 `caption_input_spec()` 参与元数据硬校验。 |
| `pipeline/vindex.py` | `CAPTION_SYSTEM`、`CAPTION_PROMPT_VERSION`、`CAPTION_MAX_CHARS`：升级至 `v2`，支持按池类型选用 `anime`（保留现行口径）或 `live_action` 模板（上限 60 字，明确覆盖景别、运镜/构图、主体动作、光影年代质感与画面内可见文字/标识），并在 `captions.json` meta 中固化 `prompt_version` 与 `prompt_profile`。 |
| `pipeline/vprobe.py`、`pipeline/calibration.py` | 适配 `arcface` 的留一法阈值标定、`transnetv2` 切点抽检与 `v2` caption 抽验；允许通过 `calibration set` 写入新标定键。 |
| `tests/` | 扩充 `test_faces.py`、`test_shots.py`、`test_vindex.py`、`test_calibration.py`、`test_repo_guards.py`（验证新后端的纯函数距离判定/对齐/元数据指纹校验/长镜头采样计划/v2 caption 校验及 `paths` 导入顺序）。 |

---

### M4：事实审查闭环、写稿规则与桌面端收口（P2 生态完善）

**目标**：补齐纪录片与电影评论的事实核查闭环、创作规范与桌面端交互细节。

| 文件 | 改动锚点与内容 |
|---|---|
| `pipeline/adversarial.py` | `gather_evidence` 与引用核验：当期目录或所属企划目录存在 `facts.jsonl`（D99）时，自动预取已核验（「一手」/「二手」）事实条目喂给 02.8 审查者，并支持事实审查引用 `Fxxx` 编号并做机械回查；文案内「番剧笔记」措辞中性化为「作品笔记/资料笔记」。 |
| `skills/write-script/SKILL.md`、`skills/write-script/genres/`、`config/agent/assembly.json` | 1. `SKILL.md` §2 补充欧美/多语种电影人名、片名与机构缩写在口播稿与 `02-subtitles.json` 的读音与上屏规范。<br>2. `genres/` 新增 `拉片视听.md`（电影/剧集视听语言与场面调度分析）与通用纪实模板，并在 `config/agent/assembly.json` 的 `conditional_routes` 注册路由（同步检查 `test_repo_guards.py` 与 `test_agent_assembly.py`）。 |
| `docs/runbook/00-phase0-calibration.md` | 补充真人影视/纪录片 `raw/<池>/` 分桶约定（`正片-Film/`、`访谈-Interview/`、`档案-Archive/`、`空镜-BRoll/`、`剧照海报-Stills/`、`文献截图-Docs/`）与换条件重测表新增项（`arcface_*`、`shot_detector`、实拍 `vt_quality`）。 |
| `desktop/src/` | 排查渲染层与宿主层中仅认两位数 `SxxEyy` 或硬编码「番剧」的表单校验/展示逻辑，使其兼容 `SxxEyyy` 与 `## 原声段` 预览，不破坏既有 E2E 与单测。 |
| `tests/` & `desktop/tests/` | 扩充 `test_adversarial.py`、`test_agent_assembly.py`、`test_docs_invariants.py`、`test_repo_guards.py` 及对应 `desktop` Vitest 单测。 |

---

## 4. 新常量与新判据的取值理由

| 常量 / 判据 | 值或规则 | 依据（拒绝拍脑袋） |
|---|---|---|
| `BITMAP_SUB_CODECS` | `{"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}` | FFmpeg 无法通过 `-c:s text` 将位图字幕转纯文本，显式列举蓝光/DVD/广播常见位图编码，在 `probe` 阶段提前拒收 |
| `HDR_TRANSFERS` | `{"smpte2084", "arib-std-b67"}` | ITU-R BT.2100 定义的 PQ（HDR10）与 HLG 标准传输特性值，命中即需线性化 + Hable 色调映射回 BT.709 |
| `SUBINDEX_MODEL`（多语种升级） | `BAAI/bge-m3`（1024 维） | 仓库 `vindex.py` 已采用并验证的唯一多语种稠密检索模型，零新增模型权重下载；`NO_MATCH` 门槛须按零假设组在 `bge-m3` 上重新实测标定后再落盘，不沿用 `bge-base-zh-v1.5` 的 `0.45` |
| `SOUNDBITE_LUFS` | `-16.0` dB（取自 `audio.lufs`） | 对白/采访同期声与口播旁白同属前景语音，听感响度应与口播平齐（区别于音乐前景 `-19.0`，避免原声对白偏小听不清） |
| `SOUNDBITE_FADE_S` | `0.06` s（60 ms） | 远长于抗阶跃去爆音下限（`FADE_OUT = 0.012s`），又远短于中文/英文单音节时长（~150–250 ms），避免 `VOL_RAMP = 0.5s` 吃掉对白首字 |
| 5.1 → 2.0 对白保护下混 | `pan=stereo\|FL=0.5*FL+0.707*FC+0.35*BL+0.35*SL\|FR=0.5*FR+0.707*FC+0.35*BR+0.35*SR` | ITU-R BS.775 标准中置 `-3 dB`（0.707）权重、环绕声衰减，防止电影对白被环境效淹没，且输出能量不削波 |
| `LOWER_THIRD_DUR_S` | `4.5` s | 纪录片常规两行中文姓名+头衔（10–18 字）按每秒 3–4 字阅读速度加淡入淡出留白所得，超过整段时长时自动夹紧至段长 |
| `CAPTION_MAX_CHARS_LIVE` | `60` 字（实拍 `v2`） | 动漫 `v1` 30 字仅需覆盖场景/动作/光影/情绪；实拍与纪录片额外需要景别、运镜、时代/档案质感与画面文字 4 个维度，翻倍到 60 字同时控制在 `bge-m3` 语义密度甜点内 |
| `CAPTION_ADAPTIVE_STEP_S` / `MAX_FRAMES` | `>20s` 镜头每 `10s` 采 1 帧，上限 `8` 帧 | 兼顾电影长镜头/纪录片访谈（30–120s）的场景位移与云端 Qwen3-VL 视觉 token 预算上限 |
| `arcface_same` / `arcface_margin` | **无代码默认值，逐池标定** | 与 `ccip_same` / `ccip_margin` 同构：不同电影/纪录片打光、年龄跨度与群演密度差异极大，缺键硬失败，强制走留一法 + `vprobe presence` 实测写入 `config/project.json` |

---

## 5. 测试要求

1. **纯函数优先，绝不 mock ffmpeg 或模型**（遵守 `AGENTS.md` §三）：
   - 字幕过滤/双语拆行/SRT 清洗、HDR/隔行/4:3 滤镜串生成、5.1 下混与立体声 filtergraph 拼接、原声段与音乐床时间轴裁剪、HUD 坐标与安全区校验、ArcFace 距离归队与留一法标定、长镜头采样计划、`facts.jsonl` 注入与引用核验，全部做成纯函数并用真实观测值（真实 ffprobe JSON、真实 SRT/ASS 片段、真实向量矩阵）做断言。
2. **先跑实现核对期望值，再落断言**；每个阶段收尾前必须做关键护栏的**手动变异检验**（例如：删掉 HDR 检测分支、删掉 PGS 图形字幕过滤、删掉原声段 BGM 让路、删掉 `SPxx` 字幕缺失报错、删掉 `arcface` 缺键硬失败、删掉 `facts.jsonl` 引用校验），确认对应测试变红后再还原。
3. **向后兼容回归**：任何阶段改动都不得破坏存量动漫期（无 `audio_stream`/无 `color_transfer`/两位 `SxxEyy`/普通 `## 音乐段`/默认 `ccip`）的既有测试与行为。

---

## 6. 验证命令

每个阶段完工后按范围执行对应验证，最终合并前必须跑全量回归：

```bash
# 阶段定向验证（按当前阶段替换模块测试）
uv run pytest -q tests/test_ingest.py tests/test_subindex.py tests/test_render.py tests/test_cover.py tests/test_qc.py tests/test_static.py tests/test_repo_guards.py tests/test_docs_invariants.py

# 全量 Python 回归
uv run pytest -q

# 桌面端检查（M2/M4 触及 desktop/ 时必跑）
cd desktop && npm run typecheck && npm run test

# 本机环境与 ffmpeg 滤镜自检
./pipeline/preflight.sh
```

---

## 7. 明确不做的事（范围闸门）

1. **不做全仓 `anime` 字段/目录/CLI 标志大改名**：内部保持 `anime` 作为「素材池」键，避免无收益的大规模破坏性重构与存量 `data/` 迁移风险。
2. **不引入外部 NLE、数据库、队列或 Web 服务端框架**（`test_repo_guards.py` 硬守卫）：所有音视频处理继续走 `ffmpeg` + 磁盘 JSON/ASS 产物。
3. **不内置图形字幕 OCR 引擎**：蓝光 PGS / DVD VobSub 在 M1 阶段只做显式识别与拒收提示，引导使用同发布外挂 SRT 或本机 ASR，不把 PaddleOCR/Tesseract 拖进核心依赖。
4. **不自动降级塞空镜、不跳过核验**：检索落空、标定键缺失、VFR 未处理、原声段缺字幕索引均坚持诚实报错停机。
5. **不碰未经请求的既有模块**：各阶段严格限定在对应清单内，不顺手重写无关测试或重构无关代码。

---

## 8. 完成判定

### M1（底座打通）
- [ ] `ingest.py` 可对中文/英文/日语片源跑通 `verify`，遇到 PGS/VobSub 图形字幕显式报错指引而非 ffmpeg 裸崩，`sources.json` 记录色彩/扫描/音轨元数据。
- [ ] `subindex.py` 支持多语种 `bge-m3`、SRT 听障标签清理、双语 SRT 拆行与纯外语字幕入库，且已完成零假设组 `NO_MATCH` 实测标定。
- [ ] `render.py` 对 HDR10/HLG 自动做 BT.709 色调映射、对隔行片源自动去隔行，支持硬字幕底框避让与 4:3 模糊背景选项。
- [ ] `cover.py`、`qc.py`、`keys.py`、`shots.py` 消除长片 >99 分钟、>99 集与 VFR 静默翻车点。
- [ ] **真机验收（由人确认）**：拿 1 部真实真人电影或纪录片完整跑通 `ingest → subindex → shots → clips → render → qc → cover`，画面无发灰、无拉丝、无双字幕打架。

### M2（叙事与剪辑表达）
- [ ] 支持独立 `## 原声段` 块（不强制绑定全片音乐铺底、语音响度 `-16` LUFS、`0.06s` 短淡入淡出、开放 `SPxx` 原声字幕、可选压画面 B-roll）。
- [ ] 混音链路升级为立体声（`-ac 2`），5.1/7.1 源片下混保留清晰对白，`qc` 全绿。
- [ ] 支持 libass `角标:` 与 `头衔:` Lower-third HUD，与顶部章节栏、底部字幕无重叠。
- [ ] **真机验收（由人确认）**：在含 3+ 段同期声/采访与出处角标的真人片段上听感自然、不吃首字、叠字无遮挡。

### M3（实拍视觉感知）
- [ ] `faces.py` 新增 `arcface` 实拍后端，支持按池配置 `ccip | arcface | none`，缺标定键硬失败。
- [ ] `shots.py` 支持 `transnetv2` 可选切镜后端与超长镜头自适应多帧采样。
- [ ] `vindex.py` 支持实拍 `v2` VLM prompt 并与 `v1` 元数据严格隔离校验。
- [ ] **真机验收（由人确认）**：在真实真人电影/剧集上完成 `faces` 聚类贴名与 `vprobe presence` 抽检，以及 `vprobe captions` 实拍召回抽检。

### M4（生态与桌面端收口）
- [x] `adversarial.py` 自动预取并核验 `facts.jsonl` 已核验条目。
- [x] `skills/write-script/` 与 `docs/runbook/00-phase0-calibration.md` 补齐真人影视与纪录片规范并通过文档不变量与装配路由测试。
- [x] `desktop/` 排查并解除仅限两位数集号与番剧硬编码校验，`typecheck` 与 `test` 全绿。
- [x] 全仓 `uv run pytest -q` 全绿，且既有动漫期全量无回归。
