---
related-issues: D90, D185, D186
related-plans: 2026-12-21-multimodal-perception-motion-timing-model-roles
status: accepted
---

# ADR-0034：新增只读多模态工具 `inspect_media`——受控看短片与听音频

日期：2026-12-21
状态：**已通过**（2026-12-21 人审通过）
前置：[ADR-0031 `view_image`](0031-view-image-tool.md)（请求时投影、`session.jsonl` 不落盘媒体体、读域双端 `resolve()` 隔离）、[ADR-0032 工具表软约束](0032-tool-table-soft-constraint.md)（新工具须书面论证为何不复用现有工具）、[ADR-0026 出网边界断言](0026-egress-assert-trusted-repo-docs.md)、[ADR-0001 确定性 ffmpeg 渲染](0001-ffmpeg-instead-of-jianying.md)

## 背景

`view_image`（ADR-0031）解决了静态图（封面叠字、关键帧、构图检查）的盲区，但动画二创制片中仍有三类关键判断是静图看不出来的：

1. **动效连切预览自查**：`motion/_scratch/splice-segN.mp4` 的入/出点呼吸感、缓动卡顿、文字闪现与人声/BGM 落点是否早拍或晚拍；
2. **曲库 BGM / 音乐段试听**：`data/library/bgm/` 或当期渲染短片中的音乐情绪、铺底与前景衔接听感；
3. **05 审片争议片段复核**：单段短片动作节奏与口播情绪是否贴合。

仅靠 `splice-segN-seams.png` 静态抽帧只能看单帧构图，看不到运动曲线与声画对拍。当后端模型与线协议原生支持视频/音频输入（如 Gemini 原生 REST / Vertex AI）时，需要为 AVA 提供受控的短片与音频感知入口，用于前置自查、压缩人工返工轮次——同时严格守住边界：**绝不替代 `pipeline/qc.py` 确定性机器门禁、03.5 人工顺听与 05 人工审片终审**。

## 为什么不能复用现有工具（ADR-0032 要求）

- **不扩展 `view_image`**：
  1. **参数契约与硬门槛本质不同**：`view_image` 仅接受单个 `path`，面向静态图像（Pillow 像素炸弹检查 + 1568px JPEG 缩放，单回合 4 张）；音视频必须强制时间窗语义（`start`/`duration`）、`ffprobe` 流结构验真、超 30 秒硬拒全片与 `ffmpeg` 临时裁剪，且需开放受控曲库音频读域（`area="bgm"`）。把这些参数和错误语义塞进 `view_image` 会污染高频静图工具 schema，增加模型误传 `start`/`duration` 给静图或对视频省略裁剪窗的风险。
  2. **模型能力边界不同**：几乎所有主流视觉模型都能看静态图（`view_image`），但原生视频/音频输入仅在极少数协议与模型上可用（如 Google 原生 Gemini 2.x/3.x+、OpenAI 专用 audio-preview 模型的 `wav`/`mp3` 音频）。独立工具让工具描述、能力预检、token 预算估算与桌面端预览（时长/窗口 vs 像素尺寸）语义完全清晰，不支持原生视频时可明确回落到 `view_image` 看关键帧。
- **不能复用 `bash`**：`bash` 只能把 stdout 文本回给模型，无法向 LLM 多模态消息注入 `inlineData` / `input_audio`，且缺乏读域白名单与请求时纯投影（若让模型自己 `base64` 打到 stdout 会直接把 MB 级二进制写进 `session.jsonl` 与对话历史）。
- **不能复用 `read_artifact`**：`read_artifact` 严格限定文本与 JSONL（`READ_ALLOWED_SUFFIXES`），硬拒二进制媒体文件。

## 协议与能力实证记录（Plan §3 前置条件 2）

- **探测日期**：2026-12-21
- **探测环境**：主仓库本机实测（`load_llm_config()` 解析至 `google` / `google-generative-ai` 官方端点 `https://generativelanguage.googleapis.com`；本机未配置 `openai-completions` 独立凭据；全程未输出或记录任何密钥/凭据）。
- **合成探测载荷（真实 `ffmpeg` / `ffprobe` 生成于临时目录并即时清理）**：
  - 3.0s 合成 MP4（非 RGB 跳变色序防先验猜测：`0–1s` 黄 `#ffe600` + `440Hz` 纯音 / `1–2s` 蓝 `#0044ff` + 静音 / `2–3s` 红 `#ff1111` + `880Hz` 高八度纯音，`320×180@24fps` `h264` + `aac 64k 16kHz`）：`18,563 B`；
  - 3.0s 合成 WAV（`0–0.8s` `330Hz` 低音 / `0.8–1.8s` 静音 / `1.8–2.6s` `880Hz` 高音 / `2.6–3.0s` 静音，`16kHz mono pcm_s16le`）：`96,078 B`。
- **在线 LLM 协议真请求实测结果（走生产 `transport.chat_complete` + `wire_google.google_request` `inlineData`）**：
  1. **`google-generative-ai` + `gemini-4-hydrogen`（`purpose="visual_motion"`）**：
     - **MP4（视频 + 伴音）**：**通过**（`2.14s`）——准确报出 `Yellow (0–1s), blue (1–2s), red (2–3s)` 三色顺序与时刻，并准确识别出「第 1 秒稳态哔声 → 第 2 秒静音 → 第 3 秒更高音调哔声」；
     - **WAV（纯音频）**：**通过**（`2.77s`）——准确识别出 2 段独立音调、约 1 秒静音间隔，以及第二声高于第一声。
  2. **`google-generative-ai` + `gemini-3.8-flash`（`purpose="light"`）**：
     - **MP4（视频 + 伴音）**：**视频通过 / 音频结构通过、音高方向反转**（`26.49s`）——准确报出 `Yellow → Blue → Red` 及 `0–1s` 有声 / `1–2s` 完全静音 / `2–3s` 有声，但将 `440Hz → 880Hz` 误判为「音调降低」；
     - **WAV（纯音频）**：**结构通过、音高方向反转**（`4.95s`）——准确识别 2 段音调与静音间隔，但同样将 `330Hz → 880Hz` 误判为「第二声更低」。
     - **工程含义**：实证验证 `wire_google` 的 `inlineData` 端到端真实送达视频帧与音轨（零静默丢包），同时也印证了两项架构决策：① 动效与视听自查须经 M3 路由到高能力 `visual_motion` 档位而非 `light` 档；② 轻量档对细粒度音高方向仍可能误判，`inspect_media` 只能做前置自查辅助，绝不替代确定性门禁与人工顺听。
  3. **`wire_openai`（`openai-completions` / 兼容代理）**：**未实测（本机未配置 OpenAI 兼容凭据，诚实留档）**。
- **保守能力矩阵（`pipeline/agent/media_caps.py`）**：
  1. 任何未验证协议、任意 OpenAI 兼容反代/中转（即使模型名为 `gemini-*` 或 `provider="openai"` 配非官方 `base_url`）默认 `supports_video=False, supports_audio=False`，绝不假定反代支持视频或音频而放任静默丢弃或幻觉编造；
  2. 仅对协议契约明确支持原生内联多模态的官方原生协议家族开启：
     - Google 原生 `google-generative-ai` / `google-vertex` 上的 Gemini 2.x/3.x/4.x+（排除 `embedding` / `imagen` / `veo` / `aqa` / `tts` / `-image` 等非视听模型）：`supports_video=True, supports_audio=True`，走官方 `inlineData`；
     - OpenAI `openai-completions` 仅在官方 HTTPS 端点（`https://api.openai.com`，或未配 `base_url` 且 `provider == "openai"`）搭配 `gpt-4o-audio-preview*` / `gpt-4o-mini-audio-preview*` / `gpt-audio*` 时开启 `supports_audio=True`（仅 `wav`/`mp3`，走官方 `input_audio`），`supports_video` 恒为 `False`；
     - `anthropic-messages`、`bedrock-converse-stream`、`openai-responses`、`openai-codex-responses`、`azure-openai-responses`、`mistral-conversations` 一律 `supports_video=False, supports_audio=False`；
  3. 允许经 `extra_config` 的 `media_supports_video` / `media_supports_audio`（`"true"`/`"false"`）显式覆写，但**覆写仍受协议线格式硬约束**（协议本身无视频线格式时即使显式覆写也不放行视频）。
- **待补真网验真项**：若后续接入官方 OpenAI 音频模型（`gpt-4o-audio-preview` / `gpt-audio`）或自建代理并计划开启覆写，须先用同款 3 秒 WAV 合成探针实测通过后再追加记录。

## 决策

1. **新增只读免卡工具 `inspect_media`（`side_effect: False`，不进 `CRITICAL_TOOLS`）**：
   - 入参：`path`（必填相对路径）、`area`（可选 `"episode"` 默认 / `"bgm"`）、`start`（可选起始秒数 `>= 0`）、`duration`（可选时长 `0.1–30.0` 秒）。
   - 工具结果仅返回轻量元信息（`path`/`area`/`kind`/`mime_type`/`start_s`/`duration_s`/`source_duration_s`、视频宽高帧率或音频采样率声道、是否需裁剪）；私有键 `_media` 由 `loop_types.tool_message` 剥离至消息内部键 `_ava_media`，同时在 `loop_types.trace` 中剥离，不进模型可见 JSON、不进人类工具帧。
2. **读域白名单与软链逃逸守卫（对齐 `view_image`）**：
   - 拒绝空路径、绝对路径、反斜杠、控制字符与 `..` 段；对路径与 `resolve()` 后真实路径**双端校验**后缀与目录边界，彻底阻断软链逃逸与循环软链。
   - `area="episode"`（默认）：须绑定具体期/卷目录（无期 `idea` 报 `NO_EPISODE_MESSAGE`，企划会话报 `PROJECT_VOLUME_ONLY_MESSAGE`）；目标解析后必须严格落在 `ctx.episode_dir.resolve()` 之内；沿用 `read_artifact` / `view_image` 的硬排除目录 `READ_DENY_PARTS`（`03-audio/`、`04-patch/`、`session-trash/`、`script-sync/`）与 `READ_DENY_BASENAMES`。支持视频 `.mp4/.mov/.webm` 与音频 `.wav/.mp3/.m4a/.flac`。
   - `area="bgm"`：目标解析后必须严格落在 `data/library/bgm/` 之内，**仅允许音频后缀**（`.wav/.mp3/.m4a/.flac`），并同样受 `READ_DENY_PARTS` / `READ_DENY_BASENAMES` 拦截。
   - 硬流校验：经真实 `ffprobe` 验证文件非损坏、时长有限为正，且视频文件必含真实视频流（排除仅封面 `attached_pic`）、音频文件必含真实音频流。
3. **时长、体积、窗口裁剪与临时文件清理**：
   - **单片段时长上限**：`MAX_CLIP_DURATION_S = 30.0` 秒（下限 `0.1` 秒）。源文件总时长 `> 30.0` 秒时**强制要求**同时传入 `start` 与 `duration` 裁剪窗口，直接拒收整集/整期长片。
   - **体积上限**：源文件上限 `MAX_FILE_BYTES = 200 MB`；单段上网内联载荷上限 `MAX_INLINE_BYTES = 12 MB`（Base64 约 16 MB，安全低于 Gemini 20 MB 单请求内联上限）。
   - **按需 `ffmpeg` 裁剪**：未裁窗且原始体积 `<= 12 MB` 时直接读盘编码；指定子窗或原始体积超过 `12 MB` 时，在 `tempfile.TemporaryDirectory(prefix="ava-media-clip-")` 中由 `ffmpeg` 精确裁剪并受控转码（视频 720p 上限 `libx264 crf=28 +faststart`，音频保持目标格式如 16kHz 单声道 WAV 或 96kbps MP3），校验输出非空且 `<= 12 MB` 后读入内存，退出 `with` 块确定性删除临时目录。
   - **单回合上限**：`MAX_MEDIA_PER_TURN = 2`（超限时较早调用以文本提示省略，不附旧媒体）。
4. **请求时纯投影与历史洁净纪律（复刻 ADR-0031）**：
   - `convo` 与 `session.jsonl` 只存 `_ava_media` 轻量引用（路径、窗口、`sha256`、元信息），**媒体二进制与 Base64 永不落盘进日志或对话历史**。
   - `media.attach_media(messages)` 仅投影**本回合**媒体（在工具批之后插宿主 `role:"user"` 消息，携带标准化内部部件 `{"type": "media_inline", "kind": "video"|"audio", "mime_type": ..., "data": <base64>}`，并兼容同回合与 `vision.attach_images` 混用而不误判回合边界）。
   - 发包前每次核对文件仍存在、未超限且 `sha256` 未变（缓存命中同样核验），变更或消失时不附旧媒体并明确提示模型重调。
   - `settings._INTERNAL_KEYS` 收录 `_ava_media`，`wire_messages` 在进线协议前剥离该键。
5. **发包前能力硬守卫与线协议诚实拒收**：
   - `loop_chat.chat_once` 在裁剪编码与网络发包前，先调用 `media.preflight_check_turn_media` 按生效路由配置核查能力；不支持时立即抛出非重试 `LLMError`，给出当前协议/模型与切换建议（零无效 `ffmpeg`、零无效 HTTP 请求）。
   - 各线协议层各自做纵深兜底，**绝不静默丢弃 `media_inline` 部件**：
     - `wire_google.google_request`：核验能力后序列化为 Gemini 原生 `{"inlineData": {"mimeType": ..., "data": ...}}`；
     - `wire_openai.completions_request`：仅在能力核验通过的音频（`wav`/`mp3`）上序列化为 `{"type": "input_audio", "input_audio": {"data": ..., "format": "wav"|"mp3"}}`；视频与不支持的音频/模型显式抛非重试 `LLMError`；
     - `wire_openai.codex_request`、`wire_anthropic.anthropic_request`、`wire_bedrock.bedrock_request`：遇任何 `media_inline` 均显式抛非重试 `LLMError`。

## 后果与约束

- **媒体出网边界**：受控短片（当期 `motion/_scratch/`、`patch_assets/`、`05-review/` 等）与曲库 BGM 片段会以 Base64 内联形式发往已配置的原生多模态 LLM 端点；与 `view_image` 的封面/截图出网同属本项目制片素材，不涉及凭据；`03-audio/` 与 `04-patch/` 继续维持与 `view_image`/`read_artifact` 一致的硬排除；发送前仍经过 `assert_egress_boundary`。
- **Token 预算**：按视频约 `300 tokens/s`、音频约 `32 tokens/s` 计入 `loop_chat.estimate_projected_tokens`（30 秒视频约 `9,000` token，单回合至多 2 段约 `18,000` token，且仅本回合携带、下回合自动剥离，上界可控）。
- **人工终审与机器门禁不变**：`inspect_media` 仅用于前置自查（如动效连切预览、音乐情绪试听），不放宽也不替代 `pipeline.qc`、03.5 人工顺听与 05 人工审片。

## 推翻条件

出现以下任一情况即复议本 ADR：

1. 真网实测表明某默认开启的原生协议/模型出现静默丢帧、无视音轨或系统性幻觉（须立即从 `media_caps.py` 默认白名单移出）；
2. 日常自查频繁需要 >30 秒或 >12 MB 片段且内联 Base64 成为瓶颈（届时再评估引入 Gemini Files API 与生命周期清理）；
3. 经人明示批准在 03.5 排查场景定向开放 `03-audio/seg*.wav` 窄白名单（须另行评估出网边界并写明隔离条件，绝不默许放宽 `READ_DENY_PARTS`）。

## 修订记录（2026-12-22，D186 真片核查复盘）

1. **新增只读 `area="raw"` 读域**：开放 `data/library/raw/`（支持 `.mp4/.mov/.webm/.mkv`，单集上限 10 GB，采用 `O_NOFOLLOW` 三段采样指纹与按需 seek 裁剪，零整集拷盘），解决 02/02.5 核查原片被迫手工切大量 `_scratch/*.mp4` 临时文件的问题；`.mkv` 自动转码为 `video/mp4` 内联发送。
2. **能力矩阵与前置校验**：白名单补充官方无数字别名与多模态家族（`gemini-helium`/`gemini-omni-*` 等）并排除 `transcribe`/`computer-use`/`robotics`/`nano-banana`；能力校验前置到 `inspect_media` 执行期返回 `ok: false` 以便模型当场平滑回落 `view_image`，发包前 `preflight_check_turn_media` 与四家线协议守卫仍作为纵深防线保留。
3. **紧邻步附媒与时间码增强**：`attach_media` 改为仅在紧邻该批 `inspect_media` 调用的下一次模型请求挂载（消除同回合后续非媒体步骤反复重传旧视频），Schema 明示单批最多 2 段 / 14 MB 上限；裁剪视频默认左上角叠加原片绝对时间码（可经 `timestamp_overlay=false` 关闭）并在转码阶段发送 `tools` 活动态提示。
