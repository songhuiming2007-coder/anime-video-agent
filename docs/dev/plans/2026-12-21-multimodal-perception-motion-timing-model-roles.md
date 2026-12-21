# 原生多模态看听闭环、动效词级卡点与模型认知模态分工计划

> 状态：**已实现·文档已人审（待真片验收）**（2026-12-21 分拆为 M1 / M2 / M3 三个独立 PR 推进；本 PR 落地 M1 原生多模态看视频与听音频 `inspect_media`、`google-generative-ai` 真网合成媒体探针、桌面端工具类别同步与人审通过的 `ADR-0034`，M2 与 M3 由同批独立 PR 落地）

## 1. 目标与相关 ADR / 背景

- **目标**：在不破坏现有 ffmpeg 确定性渲染主链、产物即状态契约、4 处人工停机点与 `*-motion.mp4` 纯视频输出合约的前提下，补齐 AVA 在多模态感知、程序化动效节奏精度与模型能力匹配上的三项高回报演进：
  1. **M1 原生多模态看视频与听音频**：突破 `view_image` 的静图盲区，让支持原生视频/音频输入的模型能够直接看动效连切短片、看疑难镜头片段、听配乐/原声/配音衔接，做首版自查与降人时辅助；
  2. **M2 动效时间轴下钻至关键词毫秒级 + 动效音效位**：将 `tools/motion_render.py` 的节拍粒度从分句级（`MOTION.sentences`）推进到关键词毫秒级（`MOTION.words`），并在渲染混音层为动效镜头补齐克制的过渡音效通道；
  3. **M3 模型分层从「强/弱」演进为「认知模态分工」**：在 `ADR-0023` 的按用途分层基础上，区分中文长文叙事与视觉/动效编码两类不同认知模态，避免单一模型兼扛风格冲突的任务。
- **对应 issue**：中长期演进 backlog（各模块正式施工前，如触发新增工具或契约变更，再按规范补 ADR 或建单）。
- **相关 ADR / 依据**：
  - [ADR-0031：`view_image`——让模型看期目录里的图](../adr/0031-view-image-tool.md)（请求时投影、`session.jsonl` 不落盘媒体体、读域隔离与回合规限额的设计蓝本）
  - [ADR-0032：工具表软约束](../adr/0032-tool-table-soft-constraint.md)（若 M1 新增独立工具而非扩展现有工具，须先立 ADR 说明为何不复用）
  - [ADR-0023：跨期记忆层与模型按用途分层](../adr/0023-cross-episode-memory-and-model-tiering.md)（M3 扩展现有 `models` 分档体系的直接前置）
  - [ADR-0001：放弃剪映草稿生成，直接用 ffmpeg 渲染成片](../adr/0001-ffmpeg-instead-of-jianying.md) & [ADR-0013：音画同源协议](../adr/0013-dual-mode-clip-protocol.md)（M2 动效音效位继续走确定性 ffmpeg 混音，绝不回退 NLE）
  - [ADR-0006：TTS 选型](../adr/0006-tts-qwen3.md) / 公开备忘 `N6`、`N22`、`D101`、`D185`（明确多模态听片与机器门禁、人耳兜底的分工边界）

### 模块总览与依赖关系

```text
M1  原生多模态看视频 / 听音频（受控短片与音频感知）  ← 独立，可直接提升动效自查、审片与配乐检查
M2  动效关键词毫秒级时间轴 + 动效音效位              ← 独立；与 M1 联动时可形成「卡词渲染 → 看片听片自查」闭环
M3  模型分层按认知模态分工（writing / visual_motion）← 独立，最小改动面，可随时先行落地
```

三项相互正交，按需单独启动施工，不要求打包上线。

---

## 2. 明确不做的事（边界防漂移）

1. **不做「标杆视频拆解 → 视觉母题卡」**：当前 `tools/motion_render.py --context` 抽取的前后相邻素材色卡与切点帧已够用，不额外引入外部标杆拆解流程或独立风格配方体系。
2. **不引入外部 NLE MCP 替代 `ffmpeg` 主渲染链**：长视频 200+ 切片、BGM 铺底/前景无缝衔拍与 10 项机器质检继续由 `pipeline/render/` 确定性完成（守住 `ADR-0001`）。
3. **不替换 `tools/motion_render.py` 为第三方网页录屏框架**：保留现有非确定性 API 拦截、`--verify-repro` 逐帧哈希、安全区注入、`cine.js` 管线与 `blackdetect` 合约。
4. **不拿多模态看片/听片替代确定性门禁或人工停机点**：`pipeline/qc.py`（含 `D185` 波形/帧差门禁）、03.5 人工顺听（`N22`）与 05 人工审片仍为不可绕过的终审边界；M1 只负责前置发现问题、压缩人工返工轮次。
5. **不放开无审批全自动模式**：继续维持分级审批卡与 4 处人工停机点。

---

## 3. 前置条件

1. **基线绿灯**：任一模块开工前须确认 `uv run pytest -q` 与（若涉及桌面端）`cd desktop && npm run typecheck && npm run test` 全绿。
2. **协议与能力实证（M1 开工前必需）**：用极小合成短片（如 3 秒带纯音与跳变色块的 MP4 / WAV）对当前接入的各家模型协议（Google 原生 `wire_google`、OpenAI 兼容网关 `wire_openai`）做真请求探测，验证视频与音频载荷确实被模型原生解析而非被网关静默降级或幻觉编造（沿用 `ADR-0031` 合成图实测纪律）。
3. **纯函数测试纪律**：`tests/` 只测纯函数与真实观测值 I/O 边界，不 mock `ffmpeg` 或模型推理；每模块施工完成后须做变异检验确认测试有效。

---

## 4. 分模块规划（文件 + 符号锚点）

> 只列文件与符号/原文片段锚点，不写死行号。

### M1：原生多模态看视频与听音频（受控短片/音频感知）

**目标**：当后端模型与传输协议原生支持视频/音频模态时，允许 agent 在受控范围内“看短片、听音频”，填补静图（`view_image`）看不出运动卡顿、切镜呼吸感、声画落点与音乐情绪衔接的盲区。

**典型高回报场景**：
- 动效连切预览自查：`motion/_scratch/splice-segN.mp4`（含伴音/BGM，检查进出点衔接、动画流畅度、节奏是否早拍/晚拍）；
- 音乐/BGM 听辨辅助：期目录或素材池中的音乐段/BGM 片段试听，核对情绪基调与前景/铺底衔接听感；
- 05 审片疑难镜头复核：单段争议片段的动作节奏与情绪匹配检查；
- 03.5 辅助定位：仅在人要求排查某段异常时辅助听辨明显截断/杂音（不替代人耳审字与同音错读裁决）。

| 文件 | 改动锚点与设计要点（M1 已落地实现） |
|---|---|
| `docs/dev/adr/0034-multimodal-media-perception.md` | 满足 `ADR-0032`：论证独立只读工具 `inspect_media`（不复用 `view_image`/`bash`/`read_artifact`），记录 2026-12-21 `google-generative-ai` 3s 合成 MP4/WAV 真网实测、读域/时长/体积/token 预算、出网边界与推翻条件（已人审通过）。 |
| `pipeline/agent/media.py`、`pipeline/agent/media_caps.py`、`pipeline/agent/vision.py` | 复刻 `view_image` 与 `attach_images` 的**请求时纯投影**纪律：<br>1. `session.jsonl` 与对话历史仅存 `_ava_media` 轻量引用（路径、窗口、`sha256` 与元信息），媒体二进制/base64 永不落盘；<br>2. 仅投影本回合媒体，硬上限 `MAX_CLIP_DURATION_S=30.0`、`MAX_FILE_BYTES=200MB`、`MAX_INLINE_BYTES=12MB`、`MAX_MEDIA_PER_TURN=2`；超长文件强制 `start`/`duration` 裁剪窗，真实 `ffmpeg`（`-map 0:V:0`）在临时目录裁剪并确定性清理；`vision._turn_boundary` 兼容同回合图文与音视频混用；<br>3. 双端 `resolve()` 白名单隔离 `area="episode"`（沿用 `READ_DENY_PARTS`/`READ_DENY_BASENAMES`）与纯音频 `area="bgm"`（`data/library/bgm/`）。 |
| `pipeline/agent/llm/wire_google.py` | 扩展 `google_request`：核验能力后将 `media_inline` 投影为 Gemini 原生 `inlineData`（携带真实 `mimeType`）。 |
| `pipeline/agent/llm/wire_openai.py`、`pipeline/agent/llm/wire_anthropic.py`、`pipeline/agent/llm/wire_bedrock.py`、`pipeline/agent/llm/transport.py` | `completions_request` 仅在官方 OpenAI 音频模型上序列化 `input_audio`（`wav`/`mp3`）；不支持视频/音频的协议与代理均在 `loop_chat` 预检及各线协议层显式抛出非重试 `LLMError`（`NON_WRAPUP_MEDIA_ERROR_KINDS` 走 `wrapup="skipped"` 不留悬挂收尾消息），绝不静默丢弃；`transport.chat_complete` 做发包前纵深兜底。 |
| `pipeline/agent/media_caps.py`、`pipeline/agent/llm/settings.py`、`pipeline/agent/llm/loop.py`、`pipeline/agent/llm/loop_chat.py`、`pipeline/agent/llm/loop_types.py` | `media_caps.resolve_capabilities` / `supports_video` / `supports_audio` 保守 fail-closed（`base_url` 优先防反代伪造）；`settings._INTERNAL_KEYS` 注册 `MEDIA_KEY`；`loop_chat.estimate_projected_tokens` 与 `loop._maybe_compact_before_request` 同步计入本回合媒体 token 增量。 |
| `config/agent/tools.json`、`pipeline/agent/tools.py`、`pipeline/agent/session/presentation.py`、`desktop/src/shared/toolView.ts` | 注册只读免卡工具 `inspect_media`（`INSPECT_MEDIA_SCHEMA` 标注 `"adr": "ADR-0034"`）及桌面端工具摘要/类别词（`TOOL_CATEGORY` 与 `tools.json` 1:1 对齐）。 |
| `skills/make-motion-asset/SKILL.md` | 第 4 步连切复核补充：模型支持原生视频时先用 `inspect_media` 自查 `motion/_scratch/splice-segN.mp4`，不支持时平滑回落静态接缝图，不替代人工终审。 |
| `tests/test_media_perception.py`、`desktop/tests/shared/toolView.test.ts` | 纯函数与真实 `ffmpeg`/`ffprobe` 单测：读域/软链逃逸、超长超体积、无能力模型发包前拒收、请求时投影历史洁净、`wire_google`/`wire_openai`/`wire_anthropic`/`wire_bedrock` 校验、媒体 token 预算与桌面端类别词 1:1 校验。 |

---

### M2：动效时间轴下钻至关键词毫秒级 + 动效音效位

**目标**：解决分句级节拍导致的“动效系统性早一拍”问题，并在保持 `*-motion.mp4` 无声纯视频合约的前提下，允许为高光动效镜头叠加轻量、确定性的过渡音效。

#### M2a：关键词毫秒级时间轴（`MOTION.words`）

| 文件 | 改动锚点与设计要点 |
|---|---|
| `pipeline/asr.py` | 复用既有本地 `mlx_whisper`（`word_timestamps=True`）能力，抽出纯函数/轻量入口：对单个已配音段落 `03-audio/segN.wav` 提取词级/字级时间表 `[{"word", "start", "end"}]`（并结合 `02-script.md` 本段原文做字符级对齐映射，规避 Whisper 同音字错写导致关键词查不到，同时实测校准偏早偏置——记录在实测注记中，不拍脑袋硬填魔数）。 |
| `tools/motion_render.py` | 1. `run_context` 与 `build_motion_payload`（锚点：`"sentences": sentences,`）：新增可选 `--word-timings`（或自动读取缓存于 `motion/_scratch/words-segN.json`，按 `segN.wav` 指纹失效防脏复用），向 `window.MOTION` 注入 `words` 数组与辅助查找契约（如按原文子串取首个/第 k 次出现毫秒起点）；<br>2. 保持完全向后兼容：未开启或未跑词对齐时 `MOTION.words` 为空数组，既有只读 `MOTION.sentences` 的场景页零破坏；<br>3. 仅针对需要做动效的那 1–3 段按需触发对齐，零全期额外耗时。 |
| `skills/make-motion-asset/SKILL.md` | 在 `window.MOTION` 接口速查与节奏规范中写明：关键视觉动作（大字落位、数值跳变、对比切换、光学冲击）优先卡在 `MOTION.words` 对应的关键词出口毫秒点，而非机械卡在 `MOTION.sentences` 句首。 |
| `tests/` | 纯函数单测：原文-ASR 词对齐映射（含同音字与标点忽略）、wav 指纹缓存失效、`build_motion_payload` 注入 `words` 契约与缺省兼容。 |

#### M2b：动效音效位（侧车事件轨，零破坏视频合约）

| 文件 | 改动锚点与设计要点 |
|---|---|
| `config/`（待定名，如 `sfx.example.json` / `data/library/sfx/`） | 遵循「机制进代码，内容进配置」：维护少量克制、免版税的本地过渡音效清单（如轻冲击、翻页、低频过渡、数据滴答，附预测量响度/时长元信息）；缺配置时静默关闭动效 SFX，带安全默认值。 |
| `pipeline/render/audio.py` | 在 `prepare_audio` / `build_stereo_mix_filter` 中新增可选的**动效 SFX 混音轨**：<br>1. 严格维持 `patch_assets/*-motion.mp4` 的无声单视频流合约不变，不改 `ingest_patch` / `clips`；<br>2. 通过期目录侧车声明（如 `motion/sfx.json` 或按锚点/段号绑定的确定性事件表：`[{"seg", "offset_s", "sfx_id", "gain_db"}]`），在渲染混音阶段将对应 SFX 按段起点 + `offset_s` 精确叠入立体声混音，严格受段边界越界守卫（超段时长或 `sfx_id` 缺失即显式报错，绝不静默跳过）；<br>3. 限制峰值与相对人声电平（压在人声之下，不掩蔽口播，仍由终轨统一 `loudnorm`）。 |
| `tools/motion_render.py` | `--splice` 连切预览支持可选合并该段已声明的动效 SFX，便于在 M1 看片与人工试看 `splice-segN.mp4` 时直接验收声画卡点。 |
| `pipeline/qc.py` | 若涉及真响度/削波风险，确认现有终片响度与削波门禁自动覆盖混入 SFX 后的真实音轨，不豁免。 |
| `tests/` | 纯函数单测：SFX 事件时间换算、越界与未知 `sfx_id` 硬拦截、立体声混音 filter_complex 拼接断言、缺省无 SFX 零回归。 |

---

### M3：模型分层从「强/弱」演进为「认知模态分工」

**目标**：在不破坏现有 `reasoning` / `light` 兼容配置的前提下，把 `config/agent.json` 的用途分档扩充为按认知模态分工，使中文叙事（写稿/选题/对抗审查/标题）与视觉/动效编码（`make-motion-asset`/看图看片/封面微调）能分别绑定最擅长的模型。

| 文件 | 改动锚点与设计要点 |
|---|---|
| `pipeline/agent/llm/settings.py` | 1. 扩展 `PURPOSES` 与 `_parse_models`：在保留 `reasoning`、`light` 的基础上新增认知模态键（建议：`writing`、`visual_motion`，待施工时结合 `purpose_for_scope` 定最终键名）；<br>2. `LLMConfig.model_for(purpose)` 实现逐级回落：`models[purpose]` → `models["reasoning"]` → `model`，老配置零改动 100% 兼容；<br>3. 审视 `purpose_for_scope(scope)` 及调用点传参：确保写稿/对抗审查/标题起草走 `writing`，动效制作/看图看片自查/封面视觉审改走 `visual_motion`，状态问答/压缩/起标题走 `light`（遵循 `ADR-0023`“调用点写死用途，不做 LLM 自动路由套娃”原则）。 |
| `pipeline/agent/model_switch.py` | 核对 `effective_config` 的会话级覆盖契约：当用户通过 `/model` 显式钉死当前会话模型时，继续保持“清分档表全用该模型”的直觉语义（不悄悄在后台回退到别的模型）；同时可评估支持 `/model default` 一键恢复多模态分档，或在桌面端显示当前生效的用途档位。 |
| `docs/dev/adr/0023-cross-episode-memory-and-model-tiering.md` | 施工通过后补充修订注记，记录用途档位扩展、回落链与各档位对应调用点。 |
| `tests/` | 纯函数单测：新旧配置键校验、未知键整段作废守卫保留、逐级回落顺序、`effective_config` 显式切模型清分档表不变、`purpose_for_scope` 映射覆盖。 |

---

## 5. 建议实施顺序与验收标准

1. **先做 M3（改动最小、立即可用）**：验证各用途回落与会话 `/model` 覆盖无回归，实测一期里 `writing` 写稿 + `visual_motion` 做动效的体感差异。
2. **再做 M2a（动效词级时间轴）**：在真实动效段上对比“卡句首”与“卡关键词毫秒点”的 `splice-segN.mp4` 实片观感；确认有明确收益后再补 M2b（动效音效位）。
3. **最后做 M1（原生多模态看视频/听音频）**：先跑通极小合成视频/音频的协议真测（防网关伪解析），立 ADR 后再接 `vision` 投影与 `wire_google`，并在真实动效连切与音乐段上统计是否切实减少人工返工轮次。
