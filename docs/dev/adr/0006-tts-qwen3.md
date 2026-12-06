---
related-issues: D21, D25, N7, N11, N12, N19, N22
related-plans: —
status: accepted
---

# ADR-0006：配音引擎换成 Qwen3-TTS 1.7B Base（多语种）

日期：2026-08-15
状态：已采纳
前置：ADR-0002（决定一「本地不用云」不变；决定二/三已被本 ADR 取代）

## 背景

ADR-0002 定的 IndexTTS-1.5 是**纯中文模型**。罪恶王冠音乐乐评期（2026-08-15）的
旁白里有英日歌名（My Dearest、エウテルペ、The Everlasting Guilty Crown…），
IndexTTS 把 `My Dearest` 念成 `Femi Dearest Faye`（实测），CER 28% 且人耳直接出戏。

两条路：
1. 稿子里的歌名全部改成中文指代（「第一首片头曲」），歌名靠画面字幕呈现——试过，效果大打折扣；
2. 换多语种 TTS 引擎，歌名直接念原文——本文档说的就是这条路。

## 决定一：引擎 = Qwen3-TTS 1.7B Base（mlx-community 转换版）

| 候选 | 结论 |
|---|---|
| Qwen3-TTS 0.6B Base | 多语种（中英日韩德法俄葡西意），音色最像参考（用户原话「完全是可爱的音色」），但**口齿不清**——「第一」「响起」这类词念糊，是模型太小，不是克隆问题 |
| Qwen3-TTS 1.7B Base | 口齿清晰度「改善可以说很大」，音色略逊于 0.6B，用户拍板要清晰度，**采纳** |

0.6B（4.4G）与 1.7B（4.3G）均已下载到 SSD。0.6B 暂留作音色对照，验证 1.7B 整篇
语速/音色稳定后再删。

## 决定二：克隆走 x-vector 路径，不传 ref_text

> **补注（2026-11-20）**：仅限以中文黄金锚点自举参考（`icl_anchor_audio` + `icl_anchor_text`）并钉死 `seg6` 原始 x-vector 时，新版 `mlx-audio` 与 PyTorch `qwen-tts` 已启用同语种 ICL；日文原参考仍禁止直接走中文 ICL。详见文末「2026-11-20 补记」。

新版 mlx-audio（0.4.8 重写版，`qwen3_tts` 模块）有两条克隆路径：

| 路径 | 触发条件 | 实测结果 |
|---|---|---|
| ICL（In-Context Learning） | `ref_audio` + `ref_text` 齐传 | **有 bug：模型把 ref_text 当正文复述**。用户听输出，听到的是参考转录原文（たよりになる仲間が増えるなんて…）而不是目标文本 |
| x-vector 说话人嵌入 | 只传 `ref_audio`，不传 `ref_text` | 念的是目标文本，音色照样来自参考，实测正常 |

ICL 复述的根因在 mlx-audio 的 `_prepare_icl_generation_inputs`：
`combined_text_ids = ref_text_ids + text_ids` 拼接后整体当文本输入，模型学到的行为是
「把整段（含参考转录）念出来」。上游没修好之前**不要启用 ICL 路径**。

所以 `config/voice.json` 的 `ref_text` 保持 `null`，`pipeline/tts.py` 的 qwen3 分支
只传 `ref_audio` + `lang_code`。这也顺带消除了对 `transcripts.json` 的依赖。

## 决定三：语言用 lang_code 控制，写进 voice.json

> **补注（2026-11-20）**：本地 `_synthesize_mlx` 已修复直传 `"zh"` 静默退化的问题，统一经 `qwen3_language_name()` 转为 `"chinese"` 传入 `mlx-audio`（见文末「2026-11-20 补记」）。

Qwen3-TTS 的 `lang_code` 参数控制发音语言（auto / chinese / english / japanese…）。
本项目的旁白是中文、夹英日歌名，实测 `lang_code="zh"` 时中文正常、歌名按原文念。

`config/voice.json` 新增 `lang_code` 字段（默认 `"auto"`，本项目 `"zh"`）。
这是**内容相关**配置：换番时若旁白语言变化，改这一个字段即可，不动代码。

## 音色：seg7（2026-08-15 用户自录）

用户录了 7 段日文参考干声（`~/sysaudio/seg1-7.wav`，48kHz 双声道，峰值 -5 dBFS）。

**试听踩过一个坑：参考干声音量太低会把整个克隆搞坏。** 第一批参考音峰值只有
0.043–0.048（约 -26 dBFS），模型提取不到说话人特征，输出是「像嚎叫的杂音」。
重新录制（峰值约 0.5 / -5 dBFS）后正常。

候选 7 段各生成同一句，再取前 4 段念完整旁白句复选。**seg7 胜出**（用户原话「最后一个最好」）。
完整句子试听存 `data/voice/probe/p12-seg7.wav`。

选音色判据沿用 ADR-0002：语速优先、音色最后。本项目的语速估算是另一条线
（`script.cpm`），换引擎后 cpm **必须重测**——1.7B 与 IndexTTS 的语速特性不同
（IndexTTS 语速与文本长度正相关 r=+0.613，Qwen3 待实测）。

## 回读质检：拼音比对保留，英日部分按字符保留

ADR-0002 的「回读比对在带声调拼音上做」（`tts.syllables()`）继续有效。
`normalize` 后，汉字走 pypinyin、其余字符（英文/日文假名）按原样逐字保留——
歌名虽然 Whisper 回读可能听岔（エウテルペ→Eutelope），但漏读/重复/跑飞
改变的是音节数量与顺序，拼音/字符照样抓得住。

第一次整篇配音时留意：含歌名的段落 CER 会偏高（英日假名 vs 拼音比对），
如误伤严重，给歌名区段单独做豁免，不给整段放松阈值。

## 遗留

### 补记（2026-08-27）：x-vector 参考优化实验，三路全否，seg6 维持现状

为治「1.7B + 日文参考配中文，常用词声调跑偏（少年/警察/体制/世界，readings 表持续在补）」的问题，跑了三组对照实验，同句同种子盲听，**seg6 全胜**：

| 参考 | 结果 |
|---|---|
| 母带长参考（2h17m 读书视频抽轨，4:01-9:00 纯朗读段，归一 -5dBFS） | 底噪大、音量低 4dB——成片音轨的制作染色（压限/混响尾）被 x-vector 编码进嗓音表征 |
| 母带清洗参考（afftdn 降噪 + loudnorm 链） | 听感「远远不如 seg6」——稳态降噪只去加性噪声，救不回动态损伤 |
| seg6（现状） | **胜** |

结论：**参考质量 >> 参考时长**。ECAPA 长参考的表征增益是真的（结构上无截断已核实），但前提是干净录音；脏母带做不出好参考。合成速度/内存与参考时长无关（0.22× 实时，两者一致）。

另：4bit 量化版（`mlx-community/Qwen3-TTS-12Hz-1.7B-Base-4bit`）引擎切换初期已实测音色完全丢失，否决——量化对音色伤害远大于对口齿，x-vector 说话人表征对数值精度极敏感。**音色资产寄生在合成模型内部表征上，换量化/版本/框架即陪葬**，这是 RVC 两段式的核心动机。

发音稳定性问题的下一步若要再攻，只剩 RVC 两段式（发音交给念得稳的中文引擎 + 母带训 RVC 转换音色），未立项。素材已备：`data/voice/raw/vtuber_part1-4.wav`（2h17m，需剔除变声线段）。

### 补记（2026-09-08）：云端商业 API (CosyVoice) 评测否决 + CJK 同形字音读泄漏机理与拼音直注治理 (D25)

针对本地 Qwen3-TTS 1.7B 运行时芯片发烫、耗时久以及人工维护 `readings` 错别字替换表边际成本极高的问题，2026-09-08 开展了云端 API 替代方案实测（阿里云百炼 CosyVoice 声音复刻，同等参考干声），并对发音错乱根因做出了底层定性：

#### 1. 云端商业 API 实测否决：字正腔圆但丧失艺术灵魂
- **实测现象**：云端 CosyVoice 多音字与外文词发音稳定性极佳，但听感「毫无感情、冰冷面瘫，且带明显金属编码伪影与频噪」，与本地跑出的声音「隔着十万八千里」；
- **底层根因**：商业云服务为追求万级高并发与低延迟，对模型进行了激进的剪枝量化、动态降噪与有损压缩，把换气、叹息、喉音等声学微动态作为「噪声」过滤，抹杀了严肃纪实长视频的核心叙事张力；而本地 1.7B Base 跑的是全参数无损自回归声学渲染，具备不可替代的「贴耳感与声情并茂」；
- **决策结论**：**坚决否决云端 API 替代路线，确立本地 Qwen3-TTS 1.7B 为不可妥协的声学质量护城河**。

#### 2. 「逆天错别字替换表」的本质根因：CJK 同形字日语音读泄漏 (Cross-lingual On'yomi Bleed)
- 历史积累的 readings 映射（世界→逝戒/秀界、全部→权部/zenbu、早期→藻期/sōki、监督→坚督/kantoku、舞台→舞抬/butai、五百→佰/gohyaku）具有高度一致性；
- **根因定性**：Unicode 中 CJK 统一表意文字的中日汉字在 Tokenizer 中共用 Token ID。Qwen3 作为中日英多语种自回归底模，在上下文微小漂移时，注意力头会发生跨语种声学借调，激活日语汉字的音读/训读隐空间；
- **治理路线（D25）**：人工逐词打地鼠边际成本无限高，未来唯一正确的收敛路径是**拼音直注脱敏（Pinyin Injection）**——拼音无日语语义/声学映射，可物理阻断日语音读借调（先例：`shí六首`、`pèi乐`、`shēng前` 实测 100% 咬死）。后续规划自动化 G2P 预检机制替代人工错别字映射。

- `data/models/hub/models--mlx-community--IndexTTS-2-fp16` 4.4G：ADR-0002 遗留的废模型，
  现在引擎已换 Qwen3，**可以删**。
- `_indextts_audio`（自写解码循环）与 `_tail_artifact`（句尾机械声裁剪）仍留在
  `pipeline/tts.py`：IndexTTS 可能回归复用，暂不删；Qwen3 分支不需要它们。
- `readings` 读音替换表（楪祈→夜祈 等）是 IndexTTS 的补偿机制。Qwen3-TTS 多语种、
  多音字处理更强，换引擎后**逐条实测再决定去留**，暂时保留（换了无害、删了要重测）。
- 0.6B 模型待 1.7B 整篇验证后删除。

### 补记（2026-11-20）：句间声学漂移根治 —— 中文黄金锚点 ICL + 钉死 `seg6` x-vector + 整句合成（`SYNTH_LOGIC_VERSION = 7`）

`决定二` 原本因早期 `mlx-audio` 复述 `ref_text` 的 bug 停用 ICL，全线走 `x_vector_only_mode=True` 叠加 IndexTTS 遗留的 `MAX_SYNTH_CHARS = 30` 逗号切片。生产长片（如《行星生物》155 段，全段同 `seed=7`）实测发现，即使无重试，段内相邻句仍存在平均 `17.0 Hz` 基频跳变与 `1.22 dB`（p90 `2.37 dB`）响度跳变，云端 CUDA 同型。

经五层可控消融（本地 MLX + 云端 Colab L4 PyTorch CUDA 共 20+ 组对照与 12 段 ~145s 长程压测）定位：
1. **根因在冷启动条件化与过细切片**：`x-vector` 只提供静态 1D 说话人向量，不锁响度、贴耳距离、共鸣与语速；不同文本复用同一随机种子在分布上仍等价于独立采样。单降采样温度或切单态 `seg6` 切片均无法消除单元边界跳变；子解码过冷（`0.1`）会触发无 EOS 死循环。
2. **日文原参考直接开中文 ICL 不可用**：新版 `mlx-audio 0.4.6` 与 PyTorch `qwen-tts` 虽已修复 `ref_text` 复述 bug，但用日文 `seg6` 切片直接跑中文 ICL 会产生严重跨语种干扰（Whisper CER `40.1%`）。
3. **最终定案（`SYNTH_LOGIC_VERSION = 7`，端云对齐，零后处理直出）**：
   - **同语种中文黄金锚点 ICL + 钉死 `ref_audio` 原始 x-vector**：用 `seg6.wav` 自举一条平稳中性中文独白（`data/voice/reference/seg6_zh_anchor.wav`，配进 `config/voice.json` 的 `icl_anchor_audio` / `icl_anchor_text`）作为每句固定声学前缀，同时把 `ref_spk_embedding` 显式钉回 `seg6.wav` 原始向量。12 段压测段间 RMS 跳变从 `1.10 dB` 压至 `0.38–0.39 dB`，6 段盲听人耳首选（CER `2.1%`，声纹相似度 `0.9775`）。
   - **整句合成**：`MAX_SYNTH_CHARS` 从 `30` 提至 `90`，正常整句一次合成（下游 `render._split_long` 照常按行宽拆字幕卡）。
   - **主/子解码采样解耦**：`SAMPLING = [(0.70, 25), (0.60, 20), (0.50, 15)]`，`SUB_SAMPLING = [(0.60, 25), (0.50, 20), (0.40, 15)]`，`TOP_P = [0.90, 0.88, 0.85]`。
   - **修复本地 MLX 语言码静默退化**：`_synthesize_mlx` 统一经 `qwen3_language_name()` 传入 `"chinese"`（此前直传 `"zh"` 在 `mlx-audio` 中静默回落 `language_id=None`）。
   - **云端资产自动同步**：`cloud push` 自动读取配置中的 `ref_audio` 与 `icl_anchor_audio`（位于 `data/` 下）随当期一并上行。
4. **2026-11-23 补修（`SYNTH_LOGIC_VERSION = 8`）—— 帧 RMS 静音裁切与停顿重标**：
   - 实测发现 ICL 锚点模式下每句会自带 `0.71–0.92s` 句首与 `0.20–0.63s` 句尾的 `-64 dB` 近静音，其中零星 `-53 dB` 单采样毛刺绕过了旧版单采样 `-60 dBFS` 的 `_trim_silence`，与 `SENT_GAP` / `para_gap` 叠加出 `1.55–1.83s` 冷场。
   - `_trim_silence` 改为 **25ms 帧 RMS > `-45 dBFS` + 首尾 `30ms` 保护气口**（与 `_longest_gap` 同口径），同步将 `SENT_GAP` 标定为 `0.46s`、`script.para_gap` 标定为 `0.72s`（总停顿 `0.52s / 0.78s`，三档盲听精准对齐既有成片呼吸节奏）。

### 补记（2026-12-06）：黄金多锚点 ICL 情绪驱动与 `S1` 采样甜点（`SYNTH_LOGIC_VERSION = 9`）

`v7/v8` 以单一低基频、窄动态中性锚点（`seg6_zh_anchor.wav`，`235.3 Hz`，`250 CPM`）叠加保守采样（`0.70/25/p0.90`，子解码 `0.60/25`）压平了句间跳变，但在需要轻快吐槽或递进强调的稿件中表现出明显平直感。

经三轮受控盲听实验（云端 Colab T4 零后处理无损直出）验证：
1. **单改采样不足以脱平，撤掉 ICL 会复发声纹漂移**：保留单锚点仅拉高温度仍显呆板；撤掉 ICL 退回纯 `x_vector_only_mode=True` 即使配合 `MAX_SYNTH_CHARS = 90` 仍触发明显句间音色跳变（`|ΔF0| = 36.6–67.0 Hz`）。另跨引擎盲测 `openbmb/VoxCPM2`（2B，48 kHz）四组配置在 `seg6.wav` 上出现严重跨语种扩散杂音或声纹丢失，由 4/4 盲评淘汰。
2. **定案（`SYNTH_LOGIC_VERSION = 9`，端云对齐，机检入口 `tests/test_tts.py::TestEmotionMultiAnchor`、`tests/test_cloud.py::test_cloud_push_auto_syncs_voice_ref_and_icl_anchor`）**：
   - **同语速黄金多锚点 ICL + 钉死 `seg6.wav` x-vector**：`config/voice.json` 的 `emotions` 条目支持可选成对字段 `icl_anchor_audio` / `icl_anchor_text`（缺省或 `null` 沿用顶层默认锚点），默认音色按情绪懒加载并缓存独立 ICL 前缀，同时始终把 `ref_spk_embedding` 钉死在 `ref_audio`；非默认命名音色（如 `caocao`/`liubei`）不继承默认音色情绪锚点。经二次对齐四档黄金锚点频段（240–254 Hz）后定型为：`平静叙述`（顶层默认 `seg6_zh_calm.wav`，251 Hz / 279 CPM，替换旧 `seg6_zh_anchor.wav` 的 235 Hz 偏平锚点以消除默认→轻快跳变）、`轻快吐槽`（`seg6_zh_lively.wav`，254 Hz / 254 CPM）、`递进强调`/`激越陈词`（`seg6_zh_emphatic.wav`，247 Hz / 279 CPM）、`低沉克制`（`seg6_zh_somber.wav`，240 Hz / 254 CPM），四档均经离线 Whisper 0% CER 复核。
   - **`CustomVoice` LoRA 对照实验结论（同日补充）**：基于 222 条人工全检 `seg6` 中文干声（17.09 min）在 Colab T4 上对照微调 `Qwen3-TTS-12Hz-1.7B-CustomVoice` LoRA（无 `instruct` vs 4 情绪 `instruct`，`r=16` fp16，初始化 `seg6` x-vector）并与 `v9` Base 多锚点 ICL 盲听对比。`v9` 在轻快吐槽、荒诞递进、严肃反转三项单/双句稳定性测试中胜出；两路 LoRA 均因推理端缺少 ICL 声学前缀锁（每次冷启动在 222 条多模态音色分布中重新采样）在多句连读中出现可感知音色漂移。因此维持 `v9` Base + 四锚点 ICL 为生产架构，不切换至 `CustomVoice` LoRA。
   - **`S1` 温和采样甜点**：`SAMPLING = [(0.82, 35), (0.72, 28), (0.60, 20)]`，`TOP_P = [0.93, 0.90, 0.88]`，`SUB_SAMPLING = [(0.65, 28), (0.55, 22), (0.45, 16)]`，`SUB_TOP_P = [0.90, 0.88, 0.85]`（高于 `S1` 的 `0.88/45/p0.95` 实测触发断词失稳与跨段响度差放大；子解码严守 `>=0.40` 防死循环下限）。
   - **段级情绪复用与云端自动同步**：`Take.emotion_anchor` 记录生效的情绪覆写锚点指纹，修改单段 `情绪:` 或替换该情绪锚点仅重配受影响段，兼容 `v8` 及更早旧 manifest；`cloud push` 自动上行 `emotions.*.icl_anchor_audio`（`data/` 下）。
