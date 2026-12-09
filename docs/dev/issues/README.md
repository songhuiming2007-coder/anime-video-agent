# Issues：anime-video-agent 公开缺陷与备忘总表

> **开发开工先跑 `uv run python -m pipeline.tickets inbox`**（统一汇总本表与本地 `tickets/` 活跃工单）。
> 本表只记录**公开、脱敏、跨期或系统性**问题；运行现场工单落在 gitignored 的 `tickets/`。已验收通过的条目直接移出（历史完整保留在 git 中），编号永不回填。

---

## 一、待处理 / 复现中

| 编号 | 状态 | 一句话 | 位置 | 关联 | 现状 / 下一步 |
|---|---|---|---|---|---|
| D92 | 复现中（2026-10-17） | 做片期模型反复先斩后奏、抢拍板或过度请示 | `config/agent/scopes/{production,director,creative}.md`、`pipeline/agent/tools.py` | D78, D90, ADR-0030 | 2026-10-14 规程与工具描述首轮收口后，10-16/10-17 supercell 卷一仍复现擅自改稿与未查旧期经验即张口编造；待进一步收紧硬约束或机制拦截。 |
| D101 | 待处理（2026-10-15） | 文案浮夸腔残留与「娓娓道来」叙事感待 A/B | `skills/write-script/SKILL.md`、`pipeline/paths.py`、`docs/WORKFLOW.md` | D100 | 说明书与 runbook 标题已改中性并增 `语体:` 字段；待定两项：① 终稿样例驱动「娓娓道来」的下一轮 A/B；② `paths.py` excepthook / runbook 正文残余「严禁」与停机点叹号是否统一改中性。 |
| D129 | 待人审（2026-10-20） | 企划卷补料一律进企划池的规程已起草待审 | `skills/acquire-assets/SKILL.md`、`skills/write-script/SKILL.md` | D121, D126, D127 | 人定「企划卷补料一律进企划池，补丁池仅归独立期」，对应两份 skill 条文已起草；待人审阅确认后移出。 |
| D177 | 待处理（2026-12-09） | TTS 拉丁专名首轮即放行应去掉 `_latin_blind_prone` >20% 前置门槛，直接以中文主干回读为准 | `pipeline/tts.py::{_latin_blind_prone,_non_latin_readback_passes,_render_one}` | D161, D167, N22 | 现行 D167 要求剩余拉丁字母数独自超过 `MAX_CER`（20%）才触发 `_non_latin_readback_passes`；长句里未豁免拉丁词占比 ≤20% 却叠加已豁免歌名漏挖等噪音使总 CER 越线时，仍会空烧重试并触发段内种子不一致重排。下一步：移除 >20% 前置门槛，只要句子含拉丁字且总 CER 越线即调用 `_non_latin_readback_passes` 查中文主干，中文主干 + 时长 + 死寂全过则第 1 次即放行归 03.5 人耳。 |
| D178 | 待处理（2026-12-09） | 长企划卷（200+ 段）支持多张云端小卡分片并行跑 TTS 并自动合并 `manifest.json` | `pipeline/tts.py`、`pipeline/cloud.py` | D102 | 200+ 段超长卷单张 L4 全量配音耗时超 1 小时，而 Colab 侧高端卡（A100/G4/H100）常年无容量；单账号可改用多槽位小卡并行提速。下一步：设计 `tts run --shard k/N`（按原段号切片，严格保持原段 `index` 派生种子与单期指纹一致，产出独立分片清单）及 `cloud` 多槽位分发/拉回/无损合并 `manifest.json` 的机制，避免手工切稿导致种子漂移或锁冲突。 |
| D179 | 待处理（2026-12-09） | `pipeline/acquire.py` 下载器支持自动探测 `aria2c` 分段提速，并提供批量两阶段下载能力 | `pipeline/acquire.py::fetch_argv`、`docs/runbook/00-phase0-calibration.md` | ADR-0021 | 实测 YouTube 单连接流常被服务端限速在 ~20 KiB/s，而 `aria2c -x 16 -s 16 -k 1M` 分段拉取单曲提速约 10 倍；批量多 URL 独立调用 `yt-dlp` 还会每条重复 ~60s JS 求解。下一步：① `fetch_argv()` 检测到 `shutil.which("aria2c")` 时对非直链/YouTube 源自动附加 `--downloader aria2c --downloader-args "aria2c:-x 16 -s 16 -k 1M"`（未装则回落原生）；② 评估为多候选批抓提供单会话解析直链 + `aria2c` 并发拉取封装，补齐单测。 |

---

## 二、已施工·待人验收

| 编号 | 状态 | 一句话 | 位置 | 关联 | 现状 / 下一步 |
|---|---|---|---|---|---|
| D54 | 待人验收（2026-12-08，`8fe8f72`） | 缺信息编造剧情事实与工具全败后仍声称已核查 | `config/agent/scopes/director.md`、`pipeline/agent/aging.py`、`desktop/src/shared/convFold.ts` | D105, D106, ADR-0025 | 规程、在场索引、`02.8`、D106 请求期出处加签及桌面端 `all_tools_failed` 警示条已落地且机检全绿；待打包真机验收全工具失败警示条。 |
| D168 | 待人验收（2026-11-14） | 推理强度调节重做：对齐 Pi Agent 分段控件与多协议映射 | `desktop/src/renderer/SessionHeader.tsx`、`pipeline/agent/{compact,llm}.py` | D91, D154, D155, D156 | 已落地多协议映射（`reasoning_effort`/`thinkingConfig`）、启动前预设与 5 格横向分段控件 + `Shift+Tab` 循环；待打包真机验收。 |
| D169 | 待人验收（2026-11-14，`3a10c46`） | 移除侧栏重复产物树，统一收口至预览区切换器 | `desktop/src/renderer/{App,PreviewSwitcher,PreviewPane}.tsx` | D49, D152 | 侧栏已删产物树与画廊列表并整合进预览区，`3a10c46` 移除阶段胶囊；机检与截图通过，待打包真机验收。 |
| D170 | 待人验收（2026-11-14） | Pi 风格 `/login` 多提供商交互登录与自动凭据管理 | `pipeline/agent/{auth,llm,protocol}.py`、`desktop/src/renderer/LoginModal.tsx` | D91, D168, ADR-0021 | 已支持多提供商凭据、`<provider>/<model>` 分组切换与 `LoginModal`（密钥走 `--stdin`）；待打包真机验收登录与切源。 |
| D173 | 待人验收（2026-12-04，`7dada38`） | 对话流模型行为展示重构（1A/2A/3A/4A） | `pipeline/agent/{llm,session,protocol}.py`、`desktop/src/renderer/ConversationPane.tsx` | D80, D105, D118, D172 | 已按方案 `1A/2A/3A/4A` 完成展开态、底栏工具数、结果元信息/预览、流式思考与历史对齐，两轮红队清零；待打包真机验收。 |
| D174 | 待人验收（2026-12-05，`5b2803a`） | 重复调用防重拦截改为中性展示，不误报整轮失败 | `pipeline/agent/{llm,session,protocol}.py`、`desktop/src/shared/{convFold,toolView}.ts` | D118, D166, D173 | `duplicate=true` 已改为中性 `note`（「已跳过（重复）」），不染红、不计回合失败且可随长回合收拢；待打包真机验收。 |
| D176 | 待人验收（2026-12-08，`da2c94d`） | 对话流工具入参透明化、摘要去吞参及人拒对齐「已拒绝」 | `pipeline/agent/{llm,session,protocol,tools}.py`、`desktop/src/renderer/ConversationPane.tsx` | D118, D159, D173, D174 | 实时/历史全链脱敏透传 `args`（≤4 KB）、修复 `tool_summary` 9 处吞参、校验报错回显、展开区方案 A 键值表与人拒「已拒绝」三轮审查清零；待打包真机验收。 |

---

## 三、暂缓与长期备忘

| 编号 | 状态 | 一句话 | 位置 | 关联 | 现状 / 下一步 |
|---|---|---|---|---|---|
| D1 | 暂缓（2026-09-28） | ADR-0005 台词通道候选复核四子题暂缓 | `docs/dev/adr/0005-clip-mismatch-is-similarity-not-comprehension.md`、`docs/dev/plans/2026-08-14-p1-recheck-probe.md` | ADR-0005, ADR-0008 | 锚点上线后台词通道占比已降至每期 0–3 段，暂不投入人工真值标注。重启条件：出现台词通道占比回升期型，或 05 留痕台词通道人工换片单期 ≥2 段。 |
| D13 | 备忘（待新番验证） | 对抗性审查三步流水线待下一部新番从零建笔记复盘 | `docs/WORKFLOW.md`「番剧笔记」 | — | 罪恶王冠大修已实战一轮有效；触发条件：下一部新番从零建笔记时复盘实效。 |
| D24 | 暂缓（2026-09-28） | 海量素材增量变更检测与代表帧缓存淘汰暂不做 | `pipeline/ingest.py` | ADR-0012 | ③ 跨挂载点已修；现数据盘远未达 TB 级，`--reindex` 已有三项指纹。重启条件：单次 `--reindex` >1 h、出现指纹撞漏，或 `shots/` 超盘余量 10% / >50 GB。 |
| D26 | 暂缓（2026-09-28） | 语速调整 `speed` 系数未接入合成链（安慰剂） | `pipeline/tts.py`、`pipeline/corrections.py::SPEED_WORDS` | — | `/voice` 对语速词明确报错不假装可修，尚无真实语速纠错需求。重启条件：真实期跨期撞到语速禁用报错 ≥2 次，或 03.5 明确提出语速问题（届时走 `ffmpeg atempo` 后处理）。 |
| D63 | 暂缓（2026-10-09） | 建期后无桌面端/工具级重命名入口 | `pipeline/agent/cli.py::create_new_episode`、`desktop/src/renderer/NewEpisodeForm.tsx` | — | 已堵住期名末尾标点入口；运行期改名牵动会话进程与事件日志，收益低。重启条件：再次出现需要改名的期。 |
| N1 | 备忘 | WD tagger 占位死代码按 ADR-0015 保留 | `pipeline/vindex.py::TAGGERS` | ADR-0003, ADR-0015 | 仅 `presence_producer="tagger"` 且 `tagger="wd"` 时触发，当前走 `ccip`/`camie`；作为 camie 不可得兜底保留，换真人影视时整块摘除。 |
| N4 | 备忘 | ONNX 推理固定走 CPU，不切 CoreML | `pipeline/faces.py::_session`、`pipeline/vindex.py::tagger` | ADR-0003 | 实测 CoreML 输出与 CPU 存在偏差（CCIP 最大逐元素差 1.12）且更慢，切 provider 会令已标定阈值失效。换 provider 前置条件：按新 provider 重标全部 `ccip_same/margin`。 |
| N6 | 设计边界 | ASR 兜底同音字错误属已知限制 | `pipeline/asr.py`、`pipeline/ingest.py`、`pipeline/tts.py::cer` | N22 | 可用于语义检索、对轴窗相对比较与回读抓漏读/跑飞；不得作台词原文引用或读音正确性证明。 |
| N9 | 备忘（2026-09-28） | `PRESENCE_BAND=0.06` 随台词通道触发重测 | `pipeline/clips.py`、`docs/dev/adr/0004-script-episode-lock.md` | ADR-0004 | 0.06 标定自东京喰种，当前大多段走锚点。到期条件：某期台词通道 ≥5 段时按原法（20 段×2 变体）重测，偏出 `0.06±0.02` 再迁按番配置。 |
| N11 | 备忘 | Python 3.15 尚未验证，维持 `<3.15` 上界 | `pyproject.toml` | ADR-0006 | TTS/ASR 接缝已多后端实现；待 CPython 3.15 正式版且 numba 声明支持后，按全量测试 + mlx + numba JIT 实测放开上界。 |
| N14 | 备忘 | `FACE_EXPAND=1.6` 为纯起点值，待认混时标定 | `config/project.json`、`pipeline/faces.py::face_expand` | ADR-0003 | 6 番均暂用 1.6、无对照实验。到期条件：任一番 `vprobe presence` 抽检出现认混时，先固定 `ccip_same` 扫扩框倍数对照。 |
| N17 | 备忘 | 七番 262 个未贴名角色簇（仅春物「阳乃」缺口） | `vindex/*.clusters.json` | D11 | 未贴名簇仅影响台词同档次级排序，其余 261 簇对现稿无影响；仅剩可选人工用 `faces sheet 春物` 扫 40 簇找阳乃。 |
| N22 | 设计边界 | 回读质检漏报静默错读，设计上归 03.5 人耳兜底 | `pipeline/tts.py::cer`、`config/voice.json` | ADR-0006, N6 | Whisper 语言模型会把错读纠正回期望词，同源 ASR 不可自证；维持「回读抓漏读/重复/跑飞，读音正确性归 03.5 + `g2p.scan_heteronyms`」分工。 |
| N31 | 备忘 | 真图片形态补料三堵硬墙，现行走自动转视频兜底 | `pipeline/vindex.py::_parse_key`、`pipeline/render.py::duration`、`pipeline/acquire.py` | — | 入口已自动 `still_to_clip` 转微动 mp4 且 `render.duration()` 按 `image2`/`*_pipe` 拒收静图；①② 按视频单元设计保留，真图片形态列独立提案。 |
| N58 | 观察 | Tavily 免费额度（1000 credits/月）暂不做硬限额 | `pipeline/agent/web.py::search_web` | D29 | 默认主答走 `exa_mcp`，仅失败回落 Tavily；若月耗超 500 credits 或 Exa 频繁 429，再另立项限额或补 `EXA_API_KEY`。 |

---

## 维护规则

1. **三节固定结构与受控状态**：本表固定为「一、待处理 / 复现中」「二、已施工·待人验收」「三、暂缓与长期备忘」三节；状态列前缀受控（§一：`待处理`/`复现中`/`待人审`/`待验证`；§二：`待人验收`/`待观察`；§三：`暂缓`/`备忘`/`观察`/`设计边界`）。
2. **解决即移出，编号永不回填**：人验收通过后直接删除对应行（git 保留完整历史）。新号顺延递增，已分配高水位：`B2` / `D179` / `N58`。
3. **单元格瘦身上限（机检守卫）**：状态列 ≤ 60 字、单行 ≤ 800 字；正文只留根因/现行结论、锚点与下一步（验收项或重启条件），过程日志留 git commit 与本地工单。
4. **公开隐私边界与升级门槛**：本表入 git 公开，禁写本机绝对路径（`/Users/`、`/Volumes/`）或工单现场原文；纯一次性后台小 bug 修完直接 `tickets close` 结单，仅跨期/系统性或待人验收项升级进本表。
5. **双账本协同与机械守卫**：开发入口统一跑 `uv run python -m pipeline.tickets inbox`；ADR frontmatter `related-issues` 与 plans 正文第一节引用本表编号。本表结构、重号、受控状态、行宽与路径隐私由 `tests/test_docs_invariants.py` 自动拦截。
