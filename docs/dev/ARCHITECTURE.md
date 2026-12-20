# 代码架构与模块导航（Developer）

> 本文件供开发本仓库的工程师与 coding agent 快速定位模块边界、入口、跨端协议与防反弹守卫。生产作业规程见 [`docs/WORKFLOW.md`](../WORKFLOW.md) 与 [`docs/INDEX.md`](../INDEX.md)。

---

## 一、顶层目录边界

| 目录 / 文件 | 职责边界 | 禁止越界（由机检守卫锁定） |
|---|---|---|
| `pipeline/` | 制片核心流水线与共享原语（Phase 0 资产、脚本、配音、排片、渲染、质检、封面、总装、云端） | 禁引入外部 NLE/DB/Web 框架；禁跨模块私有符号导入与属性访问；顶层零循环依赖 |
| `pipeline/agent/` | AVA 制片运行时 agent（会话状态机、多协议 LLM 循环、人审门控、工具沙箱、四级 Web 通道、CLI/stdio 协议） | 核心模块（`session_log` / `session` / `protocol`）禁加载重 ML 库与 server/DB 原语（`tests/test_agent_session_static.py`、`tests/test_desktop_core_isolation.py`） |
| `tools/` | 独立工具脚本：`tools/motion_render.py`（程序化动效渲染）、`tools/motion_decompose.py`（动效拆解）、`tools/colab_worker.py`（Colab 远端 worker）、`tools/bgm_albumize.py`（BGM 专辑规整）、`tools/link_subs.py`（字幕软链批处理）、`tools/raw_bucketize.py`（源片分桶整理） | 受 Python 行数棘轮与零私有耦合守卫约束 |
| `desktop/src/shared/` | 前后端共用纯 TypeScript 契约、帧校验、无损 JSON 与视图折叠 | 纯 TS，零 Node 内建与 DOM 全局（`TG-3`） |
| `desktop/src/host/` | 桌面端宿主服务（只读观测、RPC 分派、子进程托管、人时计时、钥匙串探针） | 对 `data/` 零写操作（写配置仅 `desktop/src/host/settings.ts` `TG-2`）；spawn 仅 `desktop/src/host/spawner.ts`（`TG-3`）；入站帧构造仅 `desktop/src/host/sessions.ts`（`TG-11`） |
| `desktop/src/main/` | Electron 主进程壳层（窗口、协议网关、原生对话框、熔断） | 禁直接 `child_process`（`TG-3`） |
| `desktop/src/preload/` | 受控 `contextBridge` 暴露面 | 仅允许导入 `electron` 的 `ipcRenderer`（`TG-3`） |
| `desktop/src/renderer/` | React 审阅与对话 UI | 动作型 RPC 须位于原生元素受信任事件内（`TG-4′`/`TG-10`）；Markdown 渲染仅 `desktop/src/renderer/PreviewPane.tsx`（`TG-13`）；图标仅 `desktop/src/renderer/icons.tsx`；浮层仅 `desktop/src/renderer/floating.tsx`；编辑器仅 `desktop/src/renderer/ScriptEditor.tsx` |
| `config/` | 换番/换环境会变的内容与策略配置（`.local.json` 为本机私有，不入 git） | 本地凭据严禁入库（`tests/test_repo_guards.py`） |
| `tests/` & `desktop/tests/` | 纯函数测试、I/O 边界注入测试与架构/静态守卫 | 不 mock ffmpeg 或 ML 模型；禁通过放宽阈值换绿灯 |

---

## 二、五大深模块子包与严格 DAG

以下五个核心大模块已重构为**内部零循环严格 DAG 子包**，并通过 `pipeline/pkg_facade.py` 维持旧顶层导入路径（含测试 `monkeypatch.setattr(pkg, ...)` 写穿透）100% 兼容：

| 子包 | 严格 DAG 分层（自底向上，上层仅依赖下层） | CLI / 门面入口 |
|---|---|---|
| `pipeline/cloud/` | `config` ← `ssh_plan` / `task_plan` ← `transport` ← `setup_ops` / `lifecycle` / `status_ops` / `ops` ← `cli` | `pipeline/cloud/__init__.py`、`pipeline/cloud/__main__.py` |
| `pipeline/agent/llm/` | `settings` ← `wire_openai` / `wire_anthropic` / `wire_google` / `wire_bedrock` ← `transport` ← `loop_types` ← `loop_state` ← `loop_chat` / `loop_parallel` ← `loop` | `pipeline/agent/llm/__init__.py` |
| `pipeline/tts/` | `settings` ← `qc_readback` / `backend` ← `audio` ← `sharding` ← `runner` | `pipeline/tts/__init__.py`、`pipeline/tts/__main__.py` |
| `pipeline/agent/session/` | `types` ← `presentation` ← `gate` ← `script_sync` ← `context_ops` ← `runtime` ← `host` | `pipeline/agent/session/__init__.py` |
| `pipeline/render/` | `probe` ← `video_ops` / `subtitles` / `audio` ← `orchestrator` | `pipeline/render/__init__.py`、`pipeline/render/__main__.py` |

**兼容门面摘除条件（`pipeline/pkg_facade.py`）**：
- 各子包 `__init__.py` 中的 `_COMPAT_ALIASES` 仅用于承接既有测试与历史调用方通过顶层包名访问旧私有符号（如 `cloud._ssh`、`tts._seed_for`）。
- 后续若将测试按子包镜像拆分（P2-1）并把外部引用全部切换为子模块公开 API，可逐包删除对应 `_COMPAT_ALIASES` 条目；在全量 `tests/` 仍通过门面打桩期间保留。

---

## 三、`pipeline/` 全量模块地图

### 基础原语与工程协同
- `pipeline/paths.py` — 仓库根、配置读取 `conf()`、原子写 `atomic_write()`、进程存活探测 `pid_alive()`、零重依赖云后端探测 `detect_active_cloud_provider()`、SSD/HF 缓存锚定
- `pipeline/pkg_facade.py` — 子包门面动态读写穿透与共享依赖广播工具（AST 归属、零循环、兼容 `monkeypatch`）
- `pipeline/ffmpeg_env.py` — ffmpeg/ffprobe 能力探测、libass/VideoToolbox 环境抽象
- `pipeline/keys.py` — 集号键解析与归一化（`S01E01` / `SP01`）
- `pipeline/jobs.py` — 后台作业事件流、`events.jsonl` 发布与 `TailBuffer`
- `pipeline/approvals.py` — 人工停机点审批存储与状态校验
- `pipeline/status.py` — 生产开工状态诊断与唯一推荐命令路由
- `pipeline/tickets.py` — 本地工单与公开 issues 统一待办看板
- `pipeline/eval.py` — 质量指标阈值汇总与离线评估
- `pipeline/recheck.py` — 产物一致性复核入口

### Phase 0 素材与检索索引
- `pipeline/ingest.py` — 源片与外挂字幕入库准备
- `pipeline/ingest_patch.py` — 入库清单增量修补
- `pipeline/acquire.py` — 外部视频/音频下载（`yt-dlp`）与落地校验
- `pipeline/vprobe.py` — 视频流探测与画面元信息提取
- `pipeline/subindex.py` — 字幕语义向量索引构建与检索（`bge-base-zh-v1.5`）
- `pipeline/subcues.py` — 原片字幕时间轴 cue 抽取
- `pipeline/subgrep.py` — 字幕原文全文检索
- `pipeline/dump_cn.py` — 中文字幕文本导出
- `pipeline/shots.py` — 镜头切分、代表帧抽取与画廊 HTML 生成
- `pipeline/vindex.py` — 视觉意象打标、嵌入索引与检索（保留 `N1` WD tagger）
- `pipeline/faces.py` — 人脸检测、聚类、贴名联系表与在场索引（`N4` ONNX CPU）
- `pipeline/sheet.py` — 联系表拼图生成
- `pipeline/bgm.py` — BGM 曲目分轨、响度指标与曲目表读取
- `pipeline/scout.py` — 候选素材探路与素材摸底

### 脚本、事实与人审
- `pipeline/script_fields.py` — 稿件结构化字段解析、停顿/音色校验单源
- `pipeline/check_script.py` — 02 稿件机检（字数、节奏、格式、读音预检）
- `pipeline/facts.py` — 事实库读写与引用校验
- `pipeline/fact_review.py` — 事实核验辅助流程
- `pipeline/notes_review.py` — 资料笔记复核
- `pipeline/adversarial.py` — 稿件对抗式自审
- `pipeline/crosscheck.py` — 跨文档/跨阶段交叉核验
- `pipeline/calibration.py` — 新番阈值标定辅助
- `pipeline/project.py` — 多卷企划元信息与卷表解析

### 配音、排片、渲染、质检、封面与总装
- `pipeline/g2p.py` — 拼音注音、多音字与读音表核对
- `pipeline/asr.py` — 云端/本地 ASR 回读后端路由与音频转写
- `pipeline/tts/` — 本地/云端语音合成、回读质检、增量复用与多卡分片子包
- `pipeline/tts_daemon.py` — 本地 MLX 短保活推理守护进程
- `pipeline/corrections.py` — 03.5 配音纠错补丁、三层读音表与 attic 回滚（保留 `D26` `SPEED_WORDS`）
- `pipeline/align.py` — 稿件/音频/排片对齐校验叶子模块（无重依赖）
- `pipeline/timeline.py` — 段落与音乐段统一时间轴计算
- `pipeline/music.py` — 音乐段/原声段响度常数与音乐时间轴构建
- `pipeline/music_sync.py` — 音乐与画面节拍/卡点同步规划
- `pipeline/candidates.py` — 排片候选召回与提议
- `pipeline/candidate_check.py` — 候选片段可用性预检
- `pipeline/clips.py` — 04 三通道互斥排片与全局贪心占坑
- `pipeline/review.py` — 05 时间码审片页生成与 `--approve` 写入
- `pipeline/still_geometry.py` — 定格画面几何裁剪与缩放计算
- `pipeline/subtitle_metrics.py` — 基于真实 libass 的字幕像素宽度实测
- `pipeline/render/` — 切片缓存、字幕排版与 ASS 生成、BGM/原声混音及成片压制子包
- `pipeline/qc.py` — 07 自动化成片质量门禁
- `pipeline/cover.py` — 08 封面候选筛选与去重（只剔除不排序）
- `pipeline/cover_edit.py` — 封面裁剪与文字排版辅助
- `pipeline/chapters.py` — 章节时间轴解析、合集章节重算与顶部 HUD 字幕条生成
- `pipeline/assemble.py` — 10 多卷企划总装、Smart Splice 与合集章节导出

### 云端协同与制片 Agent
- `pipeline/cloud/` — AutoDL / Colab 双后端配置、SSH/任务规划、传输、生命周期与 CLI 子包
- `pipeline/cloud_colab_boot.py` — Colab 实例启动与引导脚本构造
- `pipeline/cloud_colab_cli.py` — Colab CLI 会话管理与 SSH ProxyCommand 适配
- `pipeline/cloud_drive.py` — Colab Drive 共享队列传输适配
- `pipeline/agent/` — 制片运行时 agent 包：
  - 核心子包：`pipeline/agent/session/`（会话状态机、组合协作者 `SessionContextOps` 与人审门控）、`pipeline/agent/llm/`（多服务商线协议与 `loop_state`/`loop_chat`/`loop_parallel`/`loop` 工具循环）
  - 四级 Web 通道：`pipeline/agent/web_common.py`、`pipeline/agent/web.py`、`pipeline/agent/web_crawl.py`、`pipeline/agent/web_browser.py`、`pipeline/agent/web_chrome.py`
  - 入口、工具与协议：`pipeline/agent/protocol.py`（stdio JSONL 协议入口）、`pipeline/agent/cli.py`（终端 REPL 与停机点命令）、`pipeline/agent/tools.py`（工具路由与白名单）、`pipeline/agent/bash_guards.py`（bash 建期防绕过与源码出网硬危险守卫）、`pipeline/agent/idea_ops.py`（选题建期模板、空期补迁与原地转正事务）、`pipeline/agent/query_worker.py`（桌面端常驻只读查询 worker）、`pipeline/agent/scopes.py`（工序/会话域定义）、`pipeline/agent/resolver.py`（路径与目标解析）
  - 认证、模型与探针：`pipeline/agent/auth.py`（多服务商 OAuth/API Key 管理）、`pipeline/agent/model_switch.py`（模型/推理档位切换）、`pipeline/agent/probe_efforts.py`（模型推理档位能力探针）、`pipeline/agent/probe_google_thoughts.py`（Google 思维流能力探针）
  - 上下文、稿件同步与持久化：`pipeline/agent/compact.py`（历史压缩）、`pipeline/agent/aging.py`（上下文老化）、`pipeline/agent/artifact_slice.py`（稿件分片读取与增量漂移对比）、`pipeline/agent/assembly.py`（提示词与手册条件装配）、`pipeline/agent/status_card.py`（状态卡渲染）、`pipeline/agent/memory.py`（长期记忆）、`pipeline/agent/session_log.py`（会话日志与互斥租约）、`pipeline/agent/session_titles.py`（异步会话起名）
  - 抓取、视觉与 OCR：`pipeline/agent/fetch.py`（外部页面/素材抓取编排）、`pipeline/agent/fetch_log.py`（抓取留档记录）、`pipeline/agent/vision.py`（图像输入与批注校验）、`pipeline/agent/screenshot.py`（原片抽帧截图工具）、`pipeline/agent/ocr.py`（macOS Vision OCR 桥接）

---

## 四、Python ↔ Desktop 跨端协议地图

1. **会话进程 stdio 帧协议（v1）**：
   - Python 出站/入站实现：`pipeline/agent/protocol.py`
   - TypeScript 出站帧闭集校验：`desktop/src/shared/convFrames.ts`（`OUT_TYPES`，由 `tests/test_arch_guards.py` 强制与 `protocol.py` 逐项一致）
   - TypeScript 入站帧唯一构造点：`desktop/src/host/sessions.ts`（受 `TG-11` 锁定）
   - TypeScript 帧折叠与展示：`desktop/src/shared/convFold.ts` → `desktop/src/renderer/ConversationPane.tsx`
2. **宿主 ↔ 渲染器 IPC / RPC 契约**：
   - 方法闭集与类型定义：`desktop/src/shared/protocol.ts`
   - 宿主分派与生命周期：`desktop/src/host/service.ts` + `desktop/src/host/stopPointOps.ts` + `desktop/src/host/hostReadUtils.ts`
   - 受控子进程模板与钥匙串探针：`desktop/src/host/spawner.ts` + `desktop/src/host/secrets.ts`
   - 渲染器热点面板拆解：`App.tsx` + `AppChromePanels.tsx` + `EpisodeSidebar.tsx`、`SessionHeader.tsx` + `sessionHeaderLogic.ts`、`PreviewPane.tsx` + `ImagePreview.tsx`、`VoicePanel.tsx` + `VoiceAudioBar.tsx`

---

## 五、改什么先看哪（速查路由）与机械守卫

| 修改诉求 | 首选入口文件 | 对应回归与守卫命令 |
|---|---|---|
| 新增/修改 LLM 服务商或工具循环 | `pipeline/agent/llm/settings.py`、`wire_*.py`、`loop.py` | `uv run pytest -q tests/test_agent_loop.py tests/test_llm_streaming.py tests/test_agent_auth.py` |
| 修改人审门控或会话恢复/压缩 | `pipeline/agent/session/gate.py`、`script_sync.py`、`context_ops.py` | `uv run pytest -q tests/test_agent_session.py tests/test_agent_protocol.py tests/test_agent_session_static.py` |
| 修改云端算力切换、SSH 探测或任务编排 | `pipeline/cloud/config.py`、`transport.py`、`ops.py` | `uv run pytest -q tests/test_cloud.py tests/test_agent_context_harness.py` |
| 修改 TTS 合成、回读 CER 或多卡分片 | `pipeline/tts/settings.py`、`qc_readback.py`、`audio.py`、`sharding.py` | `uv run pytest -q tests/test_tts.py tests/test_tts_daemon.py` |
| 修改字幕排版、BGM 混音或视频压制 | `pipeline/render/subtitles.py`、`audio.py`、`video_ops.py`、`orchestrator.py` | `uv run pytest -q tests/test_render.py tests/test_render_frames.py tests/test_music.py` |
| 修改 Python↔Desktop 帧协议或 RPC | `pipeline/agent/protocol.py`、`desktop/src/shared/convFrames.ts`、`desktop/src/shared/protocol.ts` | `uv run pytest -q tests/test_arch_guards.py tests/test_agent_protocol.py` + `cd desktop && npm run typecheck && npm run test` |
| 架构防反弹与文档不变量全检 | `tests/test_arch_guards.py`、`tests/test_repo_guards.py`、`tests/test_static.py`、`tests/test_docs_invariants.py`、`desktop/tests/static/architecture.test.ts` | `uv run pytest -q tests/test_arch_guards.py tests/test_repo_guards.py tests/test_static.py tests/test_docs_invariants.py` + `cd desktop && npm run test` |
