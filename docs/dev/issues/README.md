# Issues：anime-video-agent 公开缺陷与备忘总表

> **开发开工先跑 `uv run python -m pipeline.tickets inbox`**（统一汇总本表与本地 `tickets/` 活跃工单）。
> 本表只记录**公开、脱敏、跨期或系统性**问题；运行现场工单落在 gitignored 的 `tickets/`。已验收通过的条目直接移出（历史完整保留在 git 中），编号永不回填。

---

## 一、待处理 / 复现中

| 编号 | 状态 | 一句话 | 位置 | 关联 | 现状 / 下一步 |
|---|---|---|---|---|---|
| D92 | 复现中（2026-10-17） | 做片期模型反复先斩后奏、抢拍板或过度请示 | `config/agent/scopes/{production,director,creative}.md`、`pipeline/agent/tools.py` | D78, D90, ADR-0030 | 2026-10-14 规程与工具描述首轮收口后，10-16/10-17 supercell 卷一仍复现擅自改稿与未查旧期经验即张口编造；待进一步收紧硬约束或机制拦截。 |
| D101 | 待处理（2026-10-15） | 文案浮夸腔残留与「娓娓道来」叙事感待 A/B | `skills/write-script/SKILL.md`、`pipeline/paths.py`、`docs/WORKFLOW.md` | D100 | 说明书与 runbook 标题已改中性并增 `语体:` 字段；待定两项：① 终稿样例驱动「娓娓道来」的下一轮 A/B；② `paths.py` excepthook / runbook 正文残余「严禁」与停机点叹号是否统一改中性。 |
| D129 | 待人审（2026-12-12） | 企划卷外部补料进企划池、单段定制动效走当期补丁池规程已对齐 | `skills/acquire-assets/SKILL.md`、`skills/write-script/SKILL.md`、`skills/make-motion-asset/SKILL.md` | D121, D126, D127 | 外部图/视频企划卷一律进企划池、补丁池仅归独立期；2026-12-12 确认例外：单段定制时长的程序化动效无论普通期或企划卷均落当期 `patch_assets/*-motion.mp4` 走 `ingest_patch --anchor-only` 入补丁池，三份 skill 口径已对齐；待整体归档确认后移出。 |

---

## 二、已施工·待人验收

| 编号 | 状态 | 一句话 | 位置 | 关联 | 现状 / 下一步 |
|---|---|---|---|---|---|
| D54 | 待人验收（2026-12-08，`8fe8f72`） | 缺信息编造剧情事实与工具全败后仍声称已核查 | `config/agent/scopes/director.md`、`pipeline/agent/aging.py`、`desktop/src/shared/convFold.ts` | D105, D106, ADR-0025 | 规程、在场索引、`02.8`、D106 请求期出处加签及桌面端 `all_tools_failed` 警示条已落地且机检全绿；待打包真机验收全工具失败警示条。 |
| D168 | 待人验收（2026-11-14） | 推理强度调节重做：对齐 Pi Agent 分段控件与多协议映射 | `desktop/src/renderer/SessionHeader.tsx`、`pipeline/agent/compact.py`、`pipeline/agent/llm/` | D91, D154, D155, D156 | 已落地多协议映射（`reasoning_effort`/`thinkingConfig`）、启动前预设与 5 格横向分段控件 + `Shift+Tab` 循环；待打包真机验收。 |
| D169 | 待人验收（2026-11-14，`3a10c46`） | 移除侧栏重复产物树，统一收口至预览区切换器 | `desktop/src/renderer/{App,PreviewSwitcher,PreviewPane}.tsx` | D49, D152 | 侧栏已删产物树与画廊列表并整合进预览区，`3a10c46` 移除阶段胶囊；机检与截图通过，待打包真机验收。 |
| D170 | 待人验收（2026-11-14） | Pi 风格 `/login` 多提供商交互登录与自动凭据管理 | `pipeline/agent/{auth,protocol}.py`、`pipeline/agent/llm/`、`desktop/src/renderer/LoginModal.tsx` | D91, D168, ADR-0021 | 已支持多提供商凭据、`<provider>/<model>` 分组切换与 `LoginModal`（密钥走 `--stdin`）；待打包真机验收登录与切源。 |
| D173 | 待人验收（2026-12-04，`7dada38`） | 对话流模型行为展示重构（1A/2A/3A/4A） | `pipeline/agent/llm/`、`pipeline/agent/session/`、`pipeline/agent/protocol.py`、`desktop/src/renderer/ConversationPane.tsx` | D80, D105, D118, D172 | 已按方案 `1A/2A/3A/4A` 完成展开态、底栏工具数、结果元信息/预览、流式思考与历史对齐，两轮红队清零；待打包真机验收。 |
| D174 | 待人验收（2026-12-05，`5b2803a`） | 重复调用防重拦截改为中性展示，不误报整轮失败 | `pipeline/agent/llm/`、`pipeline/agent/session/`、`pipeline/agent/protocol.py`、`desktop/src/shared/{convFold,toolView}.ts` | D118, D166, D173 | `duplicate=true` 已改为中性 `note`（「已跳过（重复）」），不染红、不计回合失败且可随长回合收拢；待打包真机验收。 |
| D176 | 待人验收（2026-12-08，`da2c94d`） | 对话流工具入参透明化、摘要去吞参及人拒对齐「已拒绝」 | `pipeline/agent/llm/`、`pipeline/agent/session/`、`pipeline/agent/{protocol,tools}.py`、`desktop/src/renderer/ConversationPane.tsx` | D118, D159, D173, D174 | 实时/历史全链脱敏透传 `args`（≤4 KB）、修复 `tool_summary` 9 处吞参、校验报错回显、展开区方案 A 键值表与人拒「已拒绝」三轮审查清零；待打包真机验收。 |
| D177 | 待人验收（2026-12-09） | TTS 拉丁专名首轮即放行应去掉 `_latin_blind_prone` >20% 前置门槛，直接以中文主干回读为准 | `pipeline/tts/qc_readback.py::{_latin_blind_prone,non_latin_readback_passes}`、`pipeline/tts/audio.py::_render_one` | D161, D167, N22 | 已移除 `_latin_blind_prone` 的 `>20%` / `MIN_EDITS` 前置门槛，含未豁免拉丁字母且总 CER 越线即走 `non_latin_readback_passes` 复核中文骨架（纯中文句与仅含已豁免歌名句零放宽）；单测与变异检验通过，待下期配音实测验收并审阅 `STANDARD.md`/`07-qc.md` 文案同步。 |
| D178 | 待人验收（2026-12-09） | 长企划卷（200+ 段）支持多张云端小卡分片并行跑 TTS 并自动合并 `manifest.json` | `pipeline/tts/`、`pipeline/cloud/`、`pipeline/agent/tools.py` | D102 | 已落地 `tts run --shard k/N`（原 `index`/种子/跨片 `turn_gap`/单期指纹与全量跑 100% 等价，独立写 `manifest.shard-k-of-N.json` 与分片锁）、`tts merge-shards`（全分片/无重复/指纹一致/音频真存在校验，缺片或漂移诚实拒合）及 `cloud push/run/pull --slots` 多槽位分发拉回自动合并（兼容单卡 `--slot`）；待多卡云端真机验收。 |
| D179 | 待人验收（2026-12-09） | `pipeline/acquire.py` 下载器支持自动探测 `aria2c` 分段提速，并提供批量两阶段下载能力 | `pipeline/acquire.py::{fetch_argv,cmd_fetch}`、`tests/test_acquire.py` | ADR-0021 | `fetch_argv()` 已支持 YouTube 域自动探测 `aria2c` 附加 `-x 16 -s 16 -k 1M`（未装静默回落，B 站/直链 curl 零副作用）；`cmd_fetch` 已支持 ≥2 条同 cookies YouTube 候选自动走单会话 `--skip-download --write-info-json` + `aria2c` 并发拉取与无损混流，失败/HLS 项回落原生 `yt-dlp` 且保留已成功项；待真网实测验收。 |
| D180 | 待人验收（2026-12-09） | `speakable` 剥除《》「」等包裹标点时保留逗号气口，消除歌名/引语与正文黏连 | `pipeline/tts/settings.py::{_mute_for_speech,speakable_traced,SYNTH_LOGIC_VERSION}`、`tests/test_tts.py` | D177, D178 | 沿用自 IndexTTS 时代的 `_MUTE.sub("", s)` 将 `《》「」『』“”` 直接删空导致 Qwen3-TTS 念专名与引语无气口；已改为 `_mute_for_speech`（仅在两侧均邻近发音正文且无既有停顿标点时转 `,`，ASCII 撇号/括号照旧静默剥除，不含此类标点的纯中文段 `speakable` 零变动以保增量复用），`SYNTH_LOGIC_VERSION` 升至 10；本地实测停顿 260–580ms 且回读无杂音，待本期增量重配后人耳验收。 |
| D181 | 待人验收（2026-12-10） | 多卡分片 `--shard k/N` 复用旧音频时须回退读取主 `manifest.json`，避免首次切分片把未改段全部重配 | `pipeline/tts/runner.py::{_load_old_manifests_for_run,_reusable,run}`、`tests/test_tts.py` | D178, D180 | D178 分片模式下 `run()` 仅读取 `manifest.shard-k-of-N.json`，从单卡或已合并多卡期首次切分片增量重配时 `old_mf=None` 导致未改段全部重配、已审听段落作废；已新增 `_load_old_manifests_for_run` 兼顾四态（仅分片清单、仅主清单回退、主清单更新于残留分片清单时忽略过时分片清单、分片清单更新于主清单时仅对分片未记录段号回填主清单）并收紧切引擎守卫；`_reusable` 增加 `only_indices` 避免跨片噪音日志；单测与双点变异检验通过，待下次多卡增量重配实测验收。 |
| D182 | 待人验收（2026-12-10） | 停机点 02.5 封板强依赖 `02-script.draft.md` 非空 diff，导致直接定稿或已过 03 配音的期目录必报错 | `pipeline/agent/cli.py`、`pipeline/approvals.py`、`pipeline/status.py`、`pipeline/align.py` | D104, ADR-0024 | ① `/seal-script` 拒空稿/非 UTF-8/待办标记，有差异走 `git diff --no-index`，无草稿或免改写含 `sha256` 的显式留痕；02.5 自动封板下沉为 `approve(..., before_gate=...)` 锁内钩子，失败请求不写盘；② `align.has_valid_audio_manifest`（拒损坏/空 `segments: []`）统一 `status`/`approvals`/`tools`/`status_card`，过 03 后 02.5 `PENDING` 转 `SUPERSEDED`、已对齐待确认卡同步收口 `confirmed_by="artifact"` 并清过时驳回提示。单测与变异检验全绿，待真机验收并审阅 `ADR-0024` 与 `02.5` runbook。 |
| D183 | 待人验收（2026-12-10） | `review.py` 缩略图缓存名 `_thumb_path` 未编入片源标识，跨源替换后若起止秒数相同会误复用旧图 | `pipeline/review.py::{_source_key,_thumb_path,extract_frames}`、`tests/test_review.py` | — | 已在 `_thumb_path` 新增必填参数 `source` 与可选 `source_fp=(size, mtime_ns)`，经 `_source_key` 对归一化路径及文件指纹取 SHA-256 前 10 位编入 `{tag}-{src_hash}-{start:.2f}-{dur:.2f}-{n}.jpg`，`extract_frames` 传入 `clip["source"]` 与 stat 指纹（缺 `source` 返回空列表）；跨 SP、同名异池及原地覆写均不撞缓存，同源未改稳定命中。单测与变异检验全绿，待下次跨源换片重跑 `review` 实测验收。 |
| D184 | 待人验收（2026-12-13，`c0f051a`） | `cloud` `run_rsync` 同步中文文件名时在 macOS `openrsync` 下触发 UTF-8 `UnicodeDecodeError` | `pipeline/cloud/transport.py::{run_rsync,ssh}`、`tests/test_cloud.py` | — | 已在 `run_rsync`、`ssh`、`ssh-keygen` 及控制主连接清理统一补全 `encoding="utf-8", errors="replace"`，新增真实子进程非 UTF-8 字节流回归测试并通过变异检验；待下次云端 `lib-push`/`lib-pull` 含中文文件名真机验收。 |
| D185 | 待人验收（2026-12-11） | 音乐段「铺底 → 前景」接缝跳拍与 MV 画面错位 | `pipeline/music.py`、`pipeline/music_sync.py`、`pipeline/render/`、`pipeline/qc.py`、`tests/test_music.py`、`tests/test_music_sync.py`、`tests/test_qc.py` | ADR-0013 | 铺底起点改由前景区间反推、音量斜坡不再顺延事件终点；`MV同步: 是` 按整段+首中尾波形定画面起点；07 新增「同曲衔接不跳拍」「MV 音画同步」两项成片实测门禁（读真实成片音轨与帧序列，不拿手填时间码卡通过）。单测、6 点变异检验与本期成片实测全绿（10 处跳拍与 5 处 MV 错位全检出），待下一期试听型稿件实跑验收。 |
| D186 | 待人验收（2026-12-22） | `inspect_media` 真片核查暴露 7 项缺陷（缺原片读域、能力正则误杀与硬杀回合、Schema 缺上限与按整回合重传等） | `pipeline/agent/{media,media_paths,media_caps,tools}.py`、`pipeline/agent/llm/{loop,loop_parallel,loop_state,loop_chat}.py`、`docs/`、`skills/` | D90, ADR-0034 | 已整套收口 P0+P1+P2：①`media_caps` 放行 `gemini-helium`/`omni-*` 并排除 `transcribe`/`computer-use`/`robotics`/`nano-banana`，能力校验前置到工具执行期回 `ok:false`（保留发包前纵深守卫），Schema 明示 2 段/14 MB 与紧邻步规则；②新增只读 `area="raw"`（`data/library/raw/`，支持 `.mkv` 与 10 GB 片源、毫秒级采样指纹+零整集拷贝），`attach_media` 改为仅紧邻工具批挂载防重复重传；③裁窗默认叠加原片绝对时间码、发转码活动态并同步 02/02.5 规程。单测与 4 点变异检验全绿，待真片核查与规程文档人审验收。 |

---

## 三、暂缓与长期备忘

| 编号 | 状态 | 一句话 | 位置 | 关联 | 现状 / 下一步 |
|---|---|---|---|---|---|
| D1 | 暂缓（2026-09-28） | ADR-0005 台词通道候选复核四子题暂缓 | `docs/dev/adr/0005-clip-mismatch-is-similarity-not-comprehension.md`、`docs/dev/plans/2026-08-14-p1-recheck-probe.md` | ADR-0005, ADR-0008 | 锚点上线后台词通道占比已降至每期 0–3 段，暂不投入人工真值标注。重启条件：出现台词通道占比回升期型，或 05 留痕台词通道人工换片单期 ≥2 段。 |
| D13 | 备忘（待新番验证） | 对抗性审查三步流水线待下一部新番从零建笔记复盘 | `docs/WORKFLOW.md`「番剧笔记」 | — | 罪恶王冠大修已实战一轮有效；触发条件：下一部新番从零建笔记时复盘实效。 |
| D24 | 暂缓（2026-09-28） | 海量素材增量变更检测与代表帧缓存淘汰暂不做 | `pipeline/ingest.py` | ADR-0012 | ③ 跨挂载点已修；现数据盘远未达 TB 级，`--reindex` 已有三项指纹。重启条件：单次 `--reindex` >1 h、出现指纹撞漏，或 `shots/` 超盘余量 10% / >50 GB。 |
| D26 | 暂缓（2026-09-28） | 语速调整 `speed` 系数未接入合成链（安慰剂） | `pipeline/tts/`、`pipeline/corrections.py::SPEED_WORDS` | — | `/voice` 对语速词明确报错不假装可修，尚无真实语速纠错需求。重启条件：真实期跨期撞到语速禁用报错 ≥2 次，或 03.5 明确提出语速问题（届时走 `ffmpeg atempo` 后处理）。 |
| D63 | 暂缓（2026-10-09） | 建期后无桌面端/工具级重命名入口 | `pipeline/agent/cli.py::create_new_episode`、`desktop/src/renderer/NewEpisodeForm.tsx` | — | 已堵住期名末尾标点入口；运行期改名牵动会话进程与事件日志，收益低。重启条件：再次出现需要改名的期。 |
| N1 | 备忘 | WD tagger 占位死代码按 ADR-0015 保留 | `pipeline/vindex.py::TAGGERS` | ADR-0003, ADR-0015 | 仅 `presence_producer="tagger"` 且 `tagger="wd"` 时触发，当前走 `ccip`/`camie`；作为 camie 不可得兜底保留，换真人影视时整块摘除。 |
| N4 | 备忘 | ONNX 推理固定走 CPU，不切 CoreML | `pipeline/faces.py::_session`、`pipeline/vindex.py::tagger` | ADR-0003 | 实测 CoreML 输出与 CPU 存在偏差（CCIP 最大逐元素差 1.12）且更慢，切 provider 会令已标定阈值失效。换 provider 前置条件：按新 provider 重标全部 `ccip_same/margin`。 |
| N6 | 设计边界 | ASR 兜底同音字错误属已知限制 | `pipeline/asr.py`、`pipeline/ingest.py`、`pipeline/tts/qc_readback.py::cer` | N22 | 可用于语义检索、对轴窗相对比较与回读抓漏读/跑飞；不得作台词原文引用或读音正确性证明。 |
| N9 | 备忘（2026-09-28） | `PRESENCE_BAND=0.06` 随台词通道触发重测 | `pipeline/clips.py`、`docs/dev/adr/0004-script-episode-lock.md` | ADR-0004 | 0.06 标定自东京喰种，当前大多段走锚点。到期条件：某期台词通道 ≥5 段时按原法（20 段×2 变体）重测，偏出 `0.06±0.02` 再迁按番配置。 |
| N11 | 备忘（2026-12-13） | Python 3.15 受 `onnxruntime` 缺 wheel 阻塞，维持 `<3.15` 上界 | `pyproject.toml`、`docs/dev/DEPENDENCY-SOP.md` | ADR-0006 | 2026-12-13 实测：`numba 0.68.1` 已有 `cp315` wheel，但 `onnxruntime`（截至 `1.32.0`）仍无 `cp315` wheel，且 MLX 未在 3.15 实证；CI 已增设 3.14 向前兼容门禁。解除条件：`onnxruntime` 提供 `cp315` wheel 且 3.15 全量测试 + MLX 真算通过。 |
| N14 | 备忘 | `FACE_EXPAND=1.6` 为纯起点值，待认混时标定 | `config/project.json`、`pipeline/faces.py::face_expand` | ADR-0003 | 6 番均暂用 1.6、无对照实验。到期条件：任一番 `vprobe presence` 抽检出现认混时，先固定 `ccip_same` 扫扩框倍数对照。 |
| N17 | 备忘 | 七番 262 个未贴名角色簇（仅春物「阳乃」缺口） | `vindex/*.clusters.json` | D11 | 未贴名簇仅影响台词同档次级排序，其余 261 簇对现稿无影响；仅剩可选人工用 `faces sheet 春物` 扫 40 簇找阳乃。 |
| N22 | 设计边界 | 回读质检漏报静默错读，设计上归 03.5 人耳兜底 | `pipeline/tts/qc_readback.py::cer`、`config/voice.json` | ADR-0006, N6 | Whisper 语言模型会把错读纠正回期望词，同源 ASR 不可自证；维持「回读抓漏读/重复/跑飞，读音正确性归 03.5 + `g2p.scan_heteronyms`」分工。 |
| N31 | 备忘 | 真图片形态补料三堵硬墙，现行走自动转视频兜底 | `pipeline/vindex.py::parse_episode_key`、`pipeline/render/probe.py::duration`、`pipeline/acquire.py` | — | 入口已自动 `still_to_clip` 转微动 mp4 且 `render.duration()` 按 `image2`/`*_pipe` 拒收静图；①② 按视频单元设计保留，真图片形态列独立提案。 |
| N58 | 观察 | Tavily 免费额度（1000 credits/月）暂不做硬限额 | `pipeline/agent/web.py::search_web` | D29 | 默认主答走 `exa_mcp`，仅失败回落 Tavily；若月耗超 500 credits 或 Exa 频繁 429，再另立项限额或补 `EXA_API_KEY`。 |

---

## 维护规则

1. **三节固定结构与受控状态**：本表固定为「一、待处理 / 复现中」「二、已施工·待人验收」「三、暂缓与长期备忘」三节；状态列前缀受控（§一：`待处理`/`复现中`/`待人审`/`待验证`；§二：`待人验收`/`待观察`；§三：`暂缓`/`备忘`/`观察`/`设计边界`）。
2. **解决即移出，编号永不回填**：人验收通过后直接删除对应行（git 保留完整历史）。新号顺延递增，已分配高水位：`B2` / `D186` / `N58`。
3. **单元格瘦身上限（机检守卫）**：状态列 ≤ 60 字、单行 ≤ 800 字；正文只留根因/现行结论、锚点与下一步（验收项或重启条件），过程日志留 git commit 与本地工单。
4. **公开隐私边界与升级门槛**：本表入 git 公开，禁写本机绝对路径（`/Users/`、`/Volumes/`）或工单现场原文；纯一次性后台小 bug 修完直接 `tickets close` 结单，仅跨期/系统性或待人验收项升级进本表。
5. **双账本协同与机械守卫**：开发入口统一跑 `uv run python -m pipeline.tickets inbox`；ADR frontmatter `related-issues` 与 plans 正文第一节引用本表编号。本表结构、重号、受控状态、行宽与路径隐私由 `tests/test_docs_invariants.py` 自动拦截。
