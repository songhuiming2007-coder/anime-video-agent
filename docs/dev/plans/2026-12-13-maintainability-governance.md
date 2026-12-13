# 代码膨胀后的可维护性专项治理诊断与分期方案

> 对应问题单：`N1`（WD tagger 保留红线）、`N4`（ONNX 固定 CPU）、`D26`（`SPEED_WORDS` 暂缓保留）  
> 关联 ADR：`ADR-0003`、`ADR-0014`、`ADR-0015`、`ADR-0018`、`ADR-0020`、`ADR-0021`、`ADR-0022`、`ADR-0024`、`ADR-0025`、`ADR-0030`  
> 状态：P0 已施工并完成红队整改·机检通过，待二审与文档人审（worktree 分支 `refactor/maintainability`，基线 `main` `0b10c48`，2026-12-13）

---

## 一、目标与核心原则

本轮治理不是“为了降行数机械切碎文件”，而是从架构边界、深模块（Deep Modules）接口与防反弹机械守卫三个维度根治代码膨胀后的可维护性退化：

1. **深模块优先，反对浅层碎片化**：拆解上帝文件前先厘清稳定子域与窄接口接缝（Seam），以「子包内部严格有向无环图（DAG）+ 薄门面（`__init__.py` + `__main__.py`）」替代单文件巨无霸；绝不制造相互导入 `_helper` 的循环碎片。
2. **外部公开契约 100% 兼容**：`pyproject.toml` `[project.scripts]`、`python -m pipeline.<模块>`、桌面端 IPC/protocol、既有外部导入路径及测试 `monkeypatch` 注入点全部无损保持，不留半截双轨烂尾。
3. **纯重构与行为改动严格分离**：所有结构拆分 commit 保证零行为变更；调研发现的真实 bug（`assembly.py::_active_cloud_provider` 配置键漂移）与测试边界抖动分别拆入独立极小 commit 并附单测与变异检验。
4. **棘轮守卫（Ratchet）防反弹**：在 Python 与 Desktop 双端落地可机械执行的架构守卫（行数棘轮、零跨模块私有符号耦合、零顶层循环依赖、新建子包内部零循环、模块导航文档一致性、Python↔Desktop 帧协议一致），每条守卫自带正反例自测防假绿。

---

## 二、前置条件与实测基线（`0b10c48`）

- **隔离环境**：独立兄弟 worktree `../anime-video-agent-ava-maintainability`，分支 `refactor/maintainability`（主目录 `main` 零改动），无实体 `data/` 目录。
- **工具链**：CPython `3.12.13`（`uv sync --extra dev`）、Node `v22.22.0`（`desktop/ npm ci`）。
- **测试基线**：
  - 全量 `uv run pytest -q --durations=60`：**385.13s（6m 25s）**，4,864 collected（4,856 passed, 7 skipped, 1 处 1 秒壁钟边界抖动失败：`tests/test_cloud.py::test_d130_写标记命令遇到写坏的旧标记_重新起算且不报错` — 两次 `date +%s` 恰跨整秒边界导致 `got[1] - got[2] == 7199 != 7200`）。
  - 桌面端 `cd desktop && npm run typecheck && npm run test`：**38.18s**，`tsc --noEmit` 零错误，56 test files / **794 passed**。

---

## 三、全面定量诊断账本

### 3.1 代码规模与文件行数分布

| 区域 | 文件数 | 总行数 | `≥3000` 行 | `1500–2999` 行 | `800–1499` 行 | `400–799` 行 | `<400` 行 |
|---|---:|---:|---:|---:|---:|---:|---:|
| `pipeline/`（核心） | 58 | 56,848 | 3 | 7 | 13 | 15 | 20 |
| `pipeline/agent/` | 30 | 38,569 | 5 | 2 | 7 | 7 | 9 |
| `tools/` | 6 | 4,604 | 0 | 1 | 1 | 2 | 2 |
| `scripts/` | 2 | 1,536 | 0 | 0 | 1 | 0 | 1 |
| `tests/`（Python） | 130 | 93,971 | 3 | 10 | 28 | 27 | 62 |
| `desktop/src/` | 84 | 29,101 | 0 | 4 | 6 | 14 | 60 |
| `desktop/tests/` | 62 | 13,901 | 0 | 0 | 3 | 8 | 51 |

**Top 10 Python 生产上帝文件**：

| 文件 | 基线行数 | 巨型函数 / 巨型类 | 混杂职责 |
|---|---:|---|---|
| `pipeline/cloud.py` | 7,550 | `cmd_up`（620L）、`cmd_connect`（314L）、`cmd_down`（294L）、`cmd_run`（269L） | 配置/槽位纯函数、SSH/rsync 薄壳、AutoDL/Colab/Drive 生命周期、任务推送/分片/拉回、番池打标、CLI 解析 |
| `pipeline/agent/llm.py` | 5,435 | `run_tool_loop`（**1,613L**）、`_run_parallel_readonly_batch`（314L）、`_KeepAlivePool`（194L） | 配置/路由、四套线协议（OpenAI/Codex、Anthropic、Google/Vertex、AWS Bedrock）、Keep-Alive 传输层、工具调用状态机 |
| `pipeline/tts.py` | 4,788 | `_run_loaded`（442L）、`Engine`（389L）、`_render_one`（206L）、`_non_latin_readback_passes`（189L） | 稿件解析、文本注音/静音/拼接、回读质检、MLX/CUDA 引擎加载与推理、多卡分片与合并、增量主流程与 CLI |
| `pipeline/agent/session.py` | 4,283 | `AgentSession`（**1,805L / 45 方法**）、`review_tool_call`（361L）、`tool_result_preview`（313L）、`compact`（249L） | 人审类型/中断控制、工具审查闸、摘要/预览/脱敏展示层、D172 稿件同步与恢复、`SessionHost`、会话主状态机与压缩 |
| `pipeline/agent/auth.py` | 3,796 | `complete_auth_flow`（325L）、`run_auth_command`（225L）、`_refresh_authenticated_models_with_meta`（173L） | 静态服务商注册表（~740L）、钥匙串加密存储、OAuth/PKCE/Device Code HTTP 流程、凭据/模型目录解析、REPL/CLI 命令 |
| `pipeline/render.py` | 3,652 | `run`（661L）、`_still_frames`（227L）、`_prepare_audio`（186L）、`cut`（114L） | ffprobe/切片缓存、硬件编码与视频滤镜/截取守卫、ASS 字幕折行与像素门禁、BGM/原声/响度混音、总编排与 CLI |
| `pipeline/agent/cli.py` | 3,544 | `main`（334L）、`_run_repl_body`（290L）、`run_voice_loop`（235L） | 停机点裸命令族、会话/回收站管理、顺听播放器与循环、建期/选题迁移、终端 REPL 与入口 |
| `pipeline/agent/tools.py` | 3,537 | `validate_pipeline_command`（190L）、`spill_tool_outcome`（151L）、`_tool_read_artifact`（142L） | 路径/越界/出网/密钥护栏、白名单校验、工具 Schema、18 个工具实现、bash 只读判定与 TailBuffer |
| `pipeline/agent/web_chrome.py` | 2,549 | `chrome_action`（324L）、`_McpStdioClient`（211L） | MCP stdio 客户端、Chrome 会话/权限审批、页面抓取与交互 |
| `pipeline/agent/protocol.py` | 2,261 | `main`（366L）、`FrameReader`（204L） | 帧读写线程、日志重定向流、协议通道、历史重放、控制命令主循环 |

**Top 8 Desktop TypeScript 热点文件**：

| 文件 | 基线行数 | 巨型组件 / 函数 | 混杂职责与现存守卫约束 |
|---|---:|---|---|
| `desktop/src/host/service.ts` | 2,195 | `HostService`（~1,950L） | 期订阅/轮询、审批裁决、建期/企划、会话管理、停机点 I/O 桥接（受 `TG-2`/`TG-3`/`TG-9` 约束） |
| `desktop/src/renderer/App.tsx` | 2,036 | `Main`（1,166L）、`EpisodeList`（303L）、`ThemeMenu`（178L） | 顶层应用壳 + 侧栏期/企划列表 + 主题菜单 + 致命面板 |
| `desktop/src/renderer/SessionHeader.tsx` | 1,799 | `ModelControls`（827L）、`SessionHeader`（479L） | 顶栏状态条与独立模型/推理档选择器混在同一文件（`test_agent_auth.py` 静态校验家族启发式） |
| `desktop/src/host/sessions.ts` | 1,703 | `SessionManager`（~1,400L） | 会话子进程状态机 + 帧协议收发（`TG-11` 锁定入站帧唯一构造点） |
| `desktop/src/renderer/ConversationPane.tsx` | 1,563 | `ConversationPane`（418L）、`ToolLine`（182L） | 对话流虚拟/选区引用 + 回合渲染 + 工具/思考块 |
| `desktop/src/renderer/PreviewPane.tsx` | 1,411 | `ImagePreview`（**746L**） | 图片缩放平移框选批注画布 + 音视频/HTML/文本/Markdown 预览（`TG-13` 锁定 `markdown-it` 归本文件） |
| `desktop/src/renderer/VoicePanel.tsx` | 1,386 | `VoicePanel`（805L）、`FixCard`（250L）、`NowPlayingBar`（234L） | 顺听主面板 + 底部播控条 + 纠错弹窗卡片 |
| `desktop/src/host/spawner.ts` | 1,218 | `buildArgv`（272L） | `child_process` 唯一入口（`TG-3`/`TG-12` 锁定） |

Python 侧共检出 **142 个 ≥100 行函数**（其中 35 个 ≥200 行）与 **5 个巨型类**（`AgentSession` 1,805L / 45 方法居首）。

### 3.2 耦合、循环依赖与跨模块私有符号访问

1. **循环依赖现状**：
   - **运行时顶层循环依赖**（排除 `if TYPE_CHECKING:`）：Python **0 个**，Desktop TypeScript **0 个**（应立即用守卫锁死在 0）。
   - **含函数内延迟导入的运行时强连通分量（SCC）**：存在 2 个 SCC——3 节点媒体环（`music_sync ↔ render ↔ subtitle_metrics`）与 **45 节点巨环**（含 26 对双向延迟耦合及 11 处 `pipeline/<核心>` 反向导入 `pipeline/agent/*`：`jobs → agent.tools`、`tickets → agent.{tools,session_log,assembly}`、`approvals → agent.status_card`、`acquire/candidate_check/cloud_colab_boot → agent.web_browser`、`facts/fact_review/candidates → agent.fetch*`、`adversarial/notes_review → agent.{llm,tools}`）。
2. **跨模块私有符号耦合（生产代码 `pipeline/` + `tools/`）**：
   - 合计 **120 处访问**（`from ... import _x` 53 处 + `mod._x` 属性访问 67 处），涉及 **77 个唯一 `(目标模块, _符号)` 对**、**95 条唯一 `(调用文件, 目标模块, _符号)` 边**。
   - 前五大重灾区：
     - `pipeline.agent.web`（8 个 `_` 符号被 `web_browser`/`web_chrome`/`web_crawl` 导入 21 次）
     - `pipeline.agent.auth`（8 个 `_` 符号被 `llm`/`model_switch` 访问 17 次）
     - `pipeline.agent.llm`（7 个 `_` 符号被 `probe_google_thoughts`/`aging`/`vision`/`session` 访问 14 次）
     - `pipeline.agent.tools`（`_secret_values`/`_TailBuffer`/`_keep_history` 被 `session`/`protocol`/`jobs`/`cli` 访问 10 次）
     - `pipeline.render`（7 个 `_` 符号被 `assemble`/`check_script`/`music_sync` 访问 10 次）
     - 其余分布在 `cloud`（5）、`vindex`（5）、`shots`（3）、`aging`（3）、`session`（3）、`subindex`（3）等 18 个模块。

### 3.3 重复实现与发现的真实配置漂移 Bug

| 重复逻辑 | 落点 | 风险定性 | 治理动作 |
|---|---|---|---|
| **`_active_cloud_provider`（三份实现，已发生真实漂移 Bug！）** | `pipeline/agent/assembly.py:97`（读 **`default_provider`**）、`pipeline/asr.py:161`（读 `active_provider`/`provider`）、`pipeline/vindex.py:970`（读 `active_provider`/`provider`） | **高危真 Bug**：`pipeline/cloud/` 实写 `cloud.local.json["active_provider"]` 且 `config/cloud.json` 键名为 `"provider"`，`assembly.py` 读 `"default_provider"` 导致真实环境切 Colab 时上下文装配仍回落 `autodl` | **独立 `[bugfix]` commit**：下沉至零重依赖叶子 `pipeline/paths.py::detect_active_cloud_provider`（不急切加载 `pipeline.cloud`、兼容旧测试键），补单测 + 变异检验 |
| **`_parse_trusted_ranges`（14 行 AST 逐节点完全相同）** | `web_browser.py:115`、`web_crawl.py:54`（`web_chrome.py:51` 又私有导入前者） | 改一处漏一处，SSRF/假 IP 白名单易漂移 | 收口至 `pipeline/agent/web_common.py` |
| **`_is_number` / `_is_int` / `_active_config_path`** | `web.py`、`web_browser.py`、`web_crawl.py` | 配置覆盖与类型判断三份平行拷贝 | 收口至 `pipeline/agent/web_common.py` |
| **`_pid_alive`（4 份）** | `cli.py:1563`、`tts.py:3527`、`tts_daemon.py:507`（另 `session_log.py:891` 带 `ps` 校验，语义不同保留） | `tts.py` 缺 `pid <= 0` 守卫（传 0 会向进程组发信号） | `pid_alive(pid: int)` 收口至 `pipeline/paths.py`（或共用原语），`session_log` 专有进程名验证不动 |
| **`_lock`（阻塞 fcntl 锁）** | `model_switch.py:780`、`session_titles.py:96` | 同一 `_agent/*.lock` 阻塞锁两份拷贝 | P1 视需收口（仅 9 行，当前两处无漂移） |

### 3.4 零引用死代码审计（严格守住 ADR/issues 保留项）

全仓文本 + AST 扫描确认仅 **8 处严格零引用私有死函数**（总出现次数 = 1，仅自身定义）：
- `pipeline/agent/tools.py::_allowed_read_roots`（11L，已被 `_read_candidates` 取代）
- `pipeline/check_script.py::_voice_cfg_path`（9L）
- `pipeline/agent/llm.py::_known_model_window`（8L，已被 `_working_budget_for_loop` 取代）
- `pipeline/agent/session.py::_jsonable`（6L）
- `pipeline/acquire.py::_fetch_one`（5L，D179 批量拉取重构残留）
- `pipeline/cloud.py::_extract_provider_from_extra`（4L，已被 `_extract_cloud_flags_from_extra` 取代）
- `pipeline/agent/aging.py::_tool_names`（3L）
- `pipeline/tts.py::_valid_wav_file`（3L）

**明确保护不删的保留项**：`pipeline/vindex.py::TAGGERS` 中 WD tagger（`N1` / `ADR-0015` 显式保留）、`pipeline/corrections.py::SPEED_WORDS`（`D26` 显式保留）、`pipeline/agent/web_crawl.py::close_crawlers`（公开清理钩子）、`pipeline/agent/vision.py::count_annotation_images`、`pipeline/cloud.py::get_sessions_dir`、`pipeline/agent/tools.py::strip_provider_flags`（公开工具函数，暂保留不删）。

### 3.5 测试套件慢点根因分析（基线 385.13s）

| 慢点类别 | 基线耗时贡献 | 根因定位 | 零妥协优化方案（不 mock ffmpeg/模型、不减断言） |
|---|---:|---|---|
| **`pipeline/faces.py::cluster()` 过早导入 `sklearn`** | **27.07s**（单测第 1 慢） | `from sklearn.cluster import OPTICS` 写在已贴名拒覆与空集数 fail-fast 守卫之前 | 将 `from sklearn.cluster import OPTICS` 下沉到前置守卫通过之后（同时提速真实 CLI fail-fast） |
| **`Protocol.drain(0.5)` 无 EOF 哨兵** | **~40s**（69 个协议子进程） | `tests/test_agent_protocol.py` 的 `_pump_stdout` 在子进程关闭管道后不投递 EOF 哨兵，导致每次 `shutdown()` 必死等 `drain(0.5)` 满 0.5–1.0s | `_pump_stdout` 读完流后投递 `_EOF` 哨兵，`drain()` 收到即刻返回（0.1ms vs 500ms） |
| **`HTTPServer.serve_forever()` 默认 `poll_interval=0.5`** | **~35s**（16+ 处测试 HTTP 服务） | Python `socketserver` 默认 0.5s 轮询，导致每次 `server.shutdown()` 平均白等 0.3–0.5s | 所有测试本地服务器改为 `serve_forever(poll_interval=0.01)` |
| **`cloud._verify_launched_task_alive` 默认参数绑定** | **~18s**（5 个 `test_cloud.py` 用例各 3.0s） | 函数签名 `wait_s: float = STARTUP_PROBE_WAIT_S` 在定义期求值，导致 `monkeypatch.setattr(cloud, "STARTUP_PROBE_WAIT_S", 0.0)` 完全失效，每次实睡 3.0s | 改为 `wait_s: float | None = None` 运行时读 `STARTUP_PROBE_WAIT_S`，并为 `test_cloud.py` 非计时用例统一置 0 |
| **`tests/test_assemble.py` 合成样片走 `-preset medium` 编码偏慢** | **~15–20s** | `TestSmartSplice` / `TestPerfV2P5` 中两处合成纯色测试夹具直接套用生产 `-preset medium`（`asm.TRIM_VIDEO_ARGS`），单次造样片耗时偏高 | 仅对测试夹具造纯色样片改用 `-preset ultrafast`（保持真实 ffmpeg 生成真实 H.264 MP4），下游所有真实 ffmpeg 裁剪/拼接/QC 丝毫不变 |
| **`tests/test_cloud.py::test_d130_写标记命令...` 1s 抖动** | 基线唯一红灯 | 两次 `date +%s` 跨越整秒边界导致 `got[1] - got[2]` 为 `7199` 而断言 `== 7200` | 改为同时校验精确 `got[1] - got[0] == 7200` 与 `7198 <= got[1] - got[2] <= 7200` |

### 3.6 导航与认知摩擦点

1. **缺少总览模块地图**：`docs/INDEX.md` 仅有工序手册与 ADR/plans 索引，没有「模块 → 职责 → 入口 → 对应测试」地图，新开发者或 coding agent 改一个功能需全仓 grep。
2. **Python↔Desktop 协议双端分散**：帧类型、斜杠命令与 RPC 契约分散在 `pipeline/agent/protocol.py`（2,261L）、`desktop/src/shared/protocol.ts`（721L）、`desktop/src/shared/convFrames.ts` 与 `desktop/src/host/sessions.ts`（1,703L），无静态跨端帧类型一致性守卫。

---

## 四、分阶段治理路线图（P0 立即落地 / P1–P2 沉淀路线）

### P0（本分支完整施工并全量验真）

| 批次 | 类型标签 | 改动范围与目标模块边界 | 验收判据 |
|---|---|---|---|
| **P0-1** | `[文档]` | 落盘本方案并登记进 `docs/dev/plans/README.md` | `test_repo_guards.py` + `test_docs_invariants.py` 全绿 |
| **P0-2** | `[纯重构]` | 新增 `pipeline/pkg_facade.py`（零依赖子包门面同步工具，基于 AST 本地定义发现 + 多槽位广播穿透，支持 `monkeypatch` 完美回滚、零符号丢失）+ `tests/test_pkg_facade.py` | 新单测与五包符号完整性回归全绿、零循环依赖 |
| **P0-3** | `[去重]` | 抽出 `pipeline/agent/web_common.py`，收敛 `web`/`web_browser`/`web_crawl`/`web_chrome` 共有清洗/SSRF/配置助手，消除 22 处跨模块私有导入与 4 份重复实现 | `test_agent_web*`、`test_agent_crawl_browser`、`test_agent_chrome` 全绿 |
| **P0-4** | `[去重]` | 全仓生产跨模块私有符号解耦（95 条边 → **0 条**）+ `pid_alive` 收口 + 清理 8 处零引用私有死函数（`TailBuffer` 归位 `pipeline/jobs.py`） | 全仓 `pipeline/`+`tools/` 跨模块私有导入/属性访问 = **0** |
| **P0-5** | `[纯重构]` | `pipeline/cloud.py`（7,550L）→ `pipeline/cloud/` 严格 DAG 子包：`config` ← `ssh_plan` / `task_plan` ← `transport` ← `setup_ops` / `lifecycle` / `status_ops` / `ops` ← `cli` ← `__init__` + `__main__`（拆解 `cmd_up`/`cmd_down` 巨型函数） | `test_cloud.py`、`test_colab_boot.py`、`test_ux_step5.py` 全绿；全子模块 ≤1,200L（零入存量棘轮） |
| **P0-6** | `[纯重构]` | `pipeline/agent/llm.py`（5,435L）→ `pipeline/agent/llm/` 严格 DAG 子包：`settings` ← `wire_openai` / `wire_anthropic` / `wire_google` / `wire_bedrock` ← `transport` ← `loop_types` ← `loop_state` ← `loop_chat` / `loop_parallel` ← `loop` ← `__init__`（拆解 1,613L `run_tool_loop`） | `test_agent_loop.py`、`test_agent_context_guard.py`、`test_agent_protocol.py`、`test_agent_session_static.py` 全绿；全子模块 ≤1,200L（零入存量棘轮） |
| **P0-7** | `[纯重构]` | `pipeline/tts.py`（4,788L）→ `pipeline/tts/` 严格 DAG 子包：`settings` ← `qc_readback` / `backend` ← `audio` ← `sharding` ← `runner` ← `__init__` + `__main__` | `test_tts.py`、`test_tts_daemon.py`、`test_corrections.py`、`test_agent_tools.py` 全绿；全子模块 ≤1,200L |
| **P0-8** | `[纯重构]` | `pipeline/agent/session.py`（4,283L）→ `pipeline/agent/session/` 严格 DAG 子包：`types` ← `presentation` ← `gate` ← `script_sync` ← `context_ops`（显式 `SessionContextPort` 组合协作者，非 Mixin）← `runtime` ← `host` ← `__init__` | `test_agent_session*.py`、`test_agent_protocol.py`、`test_agent_compact*.py` 全绿；全子模块 ≤1,200L |
| **P0-9** | `[纯重构]` | `pipeline/render.py`（3,652L）→ `pipeline/render/` 严格 DAG 子包：`probe` ← `video_ops` / `subtitles` / `audio` ← `orchestrator` ← `__init__` + `__main__` | `test_render*.py`、`test_qc.py`、`test_music_sync.py`、`test_assemble.py` 全绿；全子模块 ≤1,200L |
| **P0-10** | `[纯重构]` | Desktop 高 ROI 热点拆解（严守 `TG-1~TG-17`）：`PreviewPane.tsx` 拆出 `ImagePreview.tsx`、`VoicePanel.tsx` 拆出 `VoiceAudioBar.tsx`、`App.tsx` 拆出 `AppChromePanels.tsx` + `EpisodeSidebar.tsx`、`SessionHeader.tsx` 拆出纯 `.ts` `sessionHeaderLogic.ts`、`host/service.ts` 拆出 `stopPointOps.ts` + `hostReadUtils.ts`（`HostService` 主体留 P1-2） | `cd desktop && npm run typecheck && npm run test` 100% 全绿 + `test_agent_auth.py` 全绿 |
| **P0-11** | `[测试优化]` | 落地 §3.5 全部 6 项测试提速与 1s 边界抖动修复（注：`e050686` 含 `pipeline/faces.py` 延迟导入 `OPTICS` 与 `pipeline/cloud/transport.py` 运行时读 `STARTUP_PROBE_WAIT_S` 两处零语义变化辅助改动） | 全量 `pytest` 耗时显著下降（实测 385s → ~224s）且 0 failed |
| **P0-12** | `[bugfix]` | 修复 `assembly.py::_active_cloud_provider` 误读 `default_provider`，并下沉统一入口 `pipeline/paths.py::detect_active_cloud_provider` 避免热路径加载 `pipeline.cloud` | 专属回归单测（含子进程零加载校验）+ 变异检验全绿 |
| **P0-13** | `[机械守卫]` + `[文档]` | 新增并加固 `tests/test_arch_guards.py`（词法作用域私有耦合扫描、子包含门面与跨桥零循环、五大子包 F401 门禁、全量模块导航覆盖）、`desktop/tests/static/architecture.test.ts` 与 `docs/dev/ARCHITECTURE.md`（并挂入 `docs/INDEX.md`） | 全部守卫正反例自测（含 10 类绕过反例）与全仓实扫全绿 |

### P1 / P2（明确暂留后续治理路线图，避免大摊子半成品）

| 优先级 | 事项 | 暂留原因与触发/切入条件 |
|---|---|---|
| **P1-1** | 拆解剩余 3 个 >3,500 行 agent 文件：`pipeline/agent/auth.py`（3,796L → `registry/store/flows/resolve/commands`）、`pipeline/agent/cli.py`（3,544L → `stop_commands/session_admin/voice_repl/repl/main`）、`pipeline/agent/tools.py`（3,537L → `guards/schemas/read_write/media_web/bash/dispatch`） | 已被 P0-13 行数棘轮锁住上限只降不升；各自测试耦合面与 D170/D176 待人验收期重叠，适合独立 PR 逐个拆包 |
| **P1-2** | 拆解 `pipeline/agent/web_chrome.py`（2,550L）、`pipeline/agent/protocol.py`（2,261L）与 `desktop/src/host/service.ts`（1,871L，承接剩余 `HostService` 主体）、`desktop/src/host/sessions.ts`（1,703L）、`desktop/src/renderer/ConversationPane.tsx`（1,563L） | `service.ts` 受 `TG-2/TG-3/TG-9` 约束、`sessions.ts` 受 `TG-11` 入站帧唯一落点锁约束，需同步评审守卫扩展；均已进棘轮防膨胀 |
| **P1-3** | 彻底理清 11 处 `pipeline/<核心>` → `pipeline/agent/*` 延迟导入（如抽取 `pipeline/fetch_common.py`、`pipeline/llm_client` 最小接口）以消除 45 节点懒导入 SCC | 涉及 `adversarial`/`notes_review`/`fact_review`/`approvals`/`tickets` 跨层调用协议调整，适合作为独立架构 PR 推进 |
| **P2-1** | 拆分超 3,500 行单测大文件（`test_tts.py` 5,266L、`test_cloud.py` 4,600L、`test_agent_auth.py` 3,665L）按子域归档到 `tests/cloud/`、`tests/tts/`、`tests/auth/` | 优先级低于源码边界与耗时优化；可在 P1 稳定后按子包结构镜像拆测 |
| **P2-2** | 评估将 `test_assemble.py` / `test_render.py` 公共真实 ffmpeg 小样片工厂抽为 `tests/fixtures_media.py` 跨文件 session 级缓存 | 当前单文件 `_CACHE` 已覆盖主要重复耗时，若后续新增更多真实 ffmpeg 测试再跨文件共享 |

---

## 五、防反弹棘轮守卫设计（全部自带正反例自测）

### 5.1 Python 守卫（`tests/test_arch_guards.py`）

1. **文件行数棘轮（`PYTHON_LINE_RATCHET`）**：
   - 新建 `.py` 文件（`pipeline/`、`tools/`）硬上限 **`≤ 1,200` 行**（依据：本次拆包并拆解巨型函数后全部 46 个子包文件稳居 `<= 1,186` 行，零入存量棘轮；1,200 行足够承载完整深模块且远低于上帝文件拐点）。
   - 存量超限文件（23 项）逐一登记在 `PYTHON_LINE_RATCHET` 基线表（基线值为本轮收口后精确行数，**只降不升**）；若某存量文件降至 ≤1,200 行或被删除，守卫自动报错催促移出基线表（防止死条目占位）。
2. **零生产跨模块私有耦合（完整词法作用域 AST Visitor）**：
   - 扫描 `pipeline/` 与 `tools/`，禁止跨模块 `from mod import _private`、链式 `pipeline.a._private` 属性访问（覆盖 `if`/`for`/`while`/`with` 头部、默认参数、装饰器、注解、推导式、内嵌函数作用域隔离）与字面量 `getattr`/`setattr`/`hasattr`/`delattr(mod, "_private")`，放行 dunder `__x__` 与局部遮蔽——本轮收口后生产代码跨模块私有访问 = **0**。
3. **零顶层运行时循环依赖 & 新子包内部/跨桥零循环**：
   - AST 构图（忽略 `if TYPE_CHECKING:`）：全仓顶层运行时 SCC = **0**；五大深模块子包（`pipeline.cloud`、`pipeline.agent.llm`、`pipeline.tts`、`pipeline.agent.session`、`pipeline.render`）含门面 `__init__.py` 延迟反导与经包外模块跨桥回指均强制 SCC = **0**。
4. **五大深模块子包零未用死 import（`F401` 门禁）**：
   - 调用 `ruff check --select F401` 守卫全部 5 个新建深模块子包，强制 0 条未用 import 防回归。
5. **导航文档与 Python↔Desktop 帧协议一致**：
   - 校验 `docs/dev/ARCHITECTURE.md` 引用的全部仓内模块路径真实存在，且 `pipeline/`、`pipeline/agent/` 与 `tools/` 全部现役模块均已登记；
   - 校验 `pipeline/agent/protocol.py` 发出的核心出站帧类型 `t` 与 `desktop/src/shared/convFrames.ts` `OUT_TYPES` 双向完全一致。

### 5.2 Desktop 守卫（`desktop/tests/static/architecture.test.ts`）

1. **TypeScript 文件行数棘轮（`DESKTOP_LINE_RATCHET`）**：
   - 新建 `.ts`/`.tsx` 文件（`desktop/src/`）硬上限 **`≤ 900` 行**（依据：React 视图与 host 模块在 900 行内可完整承载高内聚组件/状态机）。
   - 存量超 900 行文件锁基线只降不升；跌破 900 行时强制收紧移出基线表。
2. **零循环依赖**：
   - 扫描 `desktop/src/` 全部相对导入边，断言强连通分量 SCC = **0**。

---

## 六、明确不做的事（范围闸门）

- 不在任何 `[纯重构]` commit 中夹带业务行为改动、参数默认值变更或阈值调整；
- 不删除 ADR / `docs/dev/issues/README.md` 显式保留项（`N1` WD tagger、`N4` ONNX CPU、`D26` `SPEED_WORDS`）；
- 不引入任何禁用框架（数据库、ORM、Web 服务端、NLE、测试并行插件等新依赖）；
- 不 mock ffmpeg 或 ML 模型，不删减或放宽既有测试断言；
- 不修改 `.env`、密钥、Token、无关 `config/*.example.json`，不在 worktree 中创建实体 `data/` 目录；
- 不执行 `git push`、`git rebase`、`git reset --hard`，不触碰主仓库 `main` 分支。

---

## 七、验证命令与完成判定

```bash
uv run pytest -q tests/test_static.py tests/test_repo_guards.py tests/test_docs_invariants.py tests/test_tickets_static.py tests/test_arch_guards.py
uv run pytest -q
cd desktop && npm run typecheck && npm run test
```

完成判定：
- [x] P0-1 ~ P0-13 及首轮红队整改项全部按原子 commit 落地（清晰类型标签，零 rebase 改写历史）
- [x] 5 大 Python 上帝文件全部子包化并拆解超限巨型函数，全部新建子模块严格 ≤1,200 行（零入存量棘轮）、内部及跨桥 0 循环、0 未用死 import
- [x] 生产跨模块私有符号耦合由 120 处（95 条边）清零至 0（且零末尾直绑别名刷零），由词法作用域 `test_arch_guards.py` 机械锁死
- [x] Python + Desktop 双端行数棘轮与零循环守卫落地且全部带正反例自测（含 10 类绕过反例）
- [x] 全量 `uv run pytest -q` 全绿且总耗时较基线 385.13s 显著下降
- [x] `cd desktop && npm run typecheck && npm run test` 全绿
- [x] `docs/dev/ARCHITECTURE.md`、`docs/INDEX.md`、`docs/dev/plans/README.md`、`docs/dev/issues/README.md`、`docs/dev/DEPENDENCY-SOP.md` 同步并列入待人审清单
