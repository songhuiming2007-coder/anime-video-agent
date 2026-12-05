# 云端算力双后端改造施工图（AutoDL + Google Colab SSH / Drive）

- **状态**：已施工·机检与 Colab L4 实机验证通过（2026-11-14 初版落盘，11-18/20 完成多槽位并发 `c08582a`/`2a2743d`/`2917e20`、Drive venv `.sha256` 校验与 `flash-attn` 探测 `586b27d`，并在真实 Colab L4 跑通配音与音频回传）
- **关联 ADR**：[ADR-0014](../adr/0014-cloud-gpu-headless-model-stack.md)、[ADR-0016](../adr/0016-render-local-inference-cloud.md)、[ADR-0030](../adr/0030-approval-danger-only.md)
- **目标**：把 AVA 全部云端 GPU 能力（`tts` 配音与回读、`captions` / `lib-captions` VLM 打标、`ingest_patch` 补料打标、`probe` 探针）解耦为 **AutoDL** 与 **Google Colab** 两条平行通道；其中 Colab 同时支持 **SSH 隧道（`colab`，优先 `cloudflared`）** 与 **Google Drive 共享队列（`colab-drive`）** 两种接入，且全程对 `ava` agent 透明友好。

---

## 一、需求与裁决汇总

| 维度 | 选定方案 | 理由 |
|---|---|---|
| **Colab 接入方式** | **双通道并存**：`colab`（固定 Notebook + `cloudflared` / TCP SSH 隧道）与 `colab-drive`（Google Drive 共享任务队列） | 隧道可用时走 `colab` 复用 `rsync` + `tmux` 全套能力；隧道受限或无 `cloudflared` 时走 `colab-drive` 零端口直跑 |
| **Colab 冷启动与缓存** | **混合策略**：Python 依赖/venv 缓存存 Google Drive，模型权重由 Colab GCP 内网直连 HuggingFace 拉取到本地 `/content/models`（可选 Drive 备份） | 避免每次开机重复编译安装依赖，同时利用 GCP 内网高速下载，避免大权重直接走 Drive FUSE 拖慢推理 |
| **双后端切换方式** | **独立双配置 + 显式切换**：`cloud.local.json` 各自保存 `profiles.{autodl,colab,colab-drive}` 与 `active_provider`，支持 `cloud use <provider>` 与单命令 `--provider <name>` 覆盖 | 切换后端不互相覆盖已有连接信息；agent 可按当前任务/卡型随时指定后端 |
| **计费与停机释放** | **原生双口径记账 + 自动释放**：AutoDL 记人民币 `cny`，Colab 记 Compute Units `cu`；无 `hold` 且空闲超时或收到 `down`/释放信号时，Colab 内核调用 `google.colab.runtime.unassign()` | 不把人民币单期预算误套到 Colab CU；避免 `down` 依赖不存在的 `/usr/bin/shutdown` |
| **SSH 隧道工具** | **优先 `cloudflared`（兼容标准 TCP `ssh -p`）**：`cloud connect` 识别隧道地址并生成带 `ProxyCommand` 的 `ssh_config` | 免费、免账号、不限流量；HostName 严格校验防命令注入 |

---

## 二、架构与文件改动清单

### 1. 配置层：`config/cloud.json` 与 `config/cloud.local.json`

- `config/cloud.json` 保留现有顶层键（保证旧代码与现有测试兼容），新增 `"providers"` 字典：
  - `autodl`：`transport: "ssh"`、`remote_root`、`remote_models`、`fs_models`、`remote_python`、`remote_data_disk`、`billing_unit: "cny"`。
  - `colab`：`transport: "ssh"`、`remote_root: "/content/anime-video-agent"`、`remote_models: "/content/models"`、`remote_python: "/content/venv/bin/python"`、`remote_data_disk: "/content"`、`remote_log_dir: "/content/logs"`、`drive_cache_dir: "/content/drive/MyDrive/ava_cache"`、`billing_unit: "cu"`、`cu_rates`（T4/L4/A100 参考 CU/h）、`budget_per_episode_cu`、`budget_per_phase0_cu`。
  - `colab-drive`：`transport: "drive"`、同上远端与 CU 预算配置，任务队列通过本地挂载的 `drive_root` 交互。
- `config/cloud.local.json`（不进 git，受出网敏感词保护）：
  - 新增 `active_provider`（默认 `"autodl"`）与 `profiles.{autodl, colab, colab-drive}.slots.<slot>` 多槽位配置（同时兼容旧版扁平 profile 读取）。
  - 保留顶层 `server` / `port` / `user` / `ssh_host` 向下兼容：读写 `autodl` 默认槽位时同步顶层字段。

### 2. 核心调度层：`pipeline/cloud.py`

1. **Provider 解析、切换与多槽位隔离**：
   - `resolve_provider(cfg_global, cfg_local, cli_provider=None) -> str`
   - `provider_settings(cfg_global, provider) -> dict` 与 `provider_profile(cfg_local, provider, slot=DEFAULT_SLOT) -> dict`
   - 新增子命令 `cloud use <provider>`：切换 `active_provider` 写入 `cloud.local.json`（Code Freeze 例外同 `cloud connect`）。
   - 所有子命令支持 `--provider {autodl,colab,colab-drive}` 与 `--slot <name>` / `--instance`（环境变量 `AVA_CLOUD_SLOT`），`up` / `connect` 支持 `--slot auto`（基于 `.alloc_<provider>_<slot>.lock` 自动分配 `gpu2..gpu64`）、`--recreate`、`--browser-profile`、`--notebook-url`。
2. **`colab`（SSH 隧道）支持**：
   - `parse_login_command(text)` 解析严格 `ssh -p <port> user@host`；Colab `cloudflared`（`ssh -o "ProxyCommand=cloudflared access ssh --hostname %h" root@xxxx.trycloudflare.com`）与裸域名由 `parse_colab_connect_target(text)` 解析，严格校验主机名与用户名字符集。
   - `render_ssh_config(...)` 按连接类型生成直连或带 `ProxyCommand cloudflared access ssh --hostname %h` 的配置，使用按槽位区分的 Host 别名（`autodl` / `autodl-<slot>` / `ava-colab` / `ava-colab-<slot>`）与紧凑 `ControlPath` 互不干扰。
   - 远端模型目录、数据盘、日志目录、解释器按当前 provider 读取，并支持 `AVA_REMOTE_MODELS` 环境变量注入远端运行命令。
   - `doctor` / `fix-env` 按 provider 分派：Colab 下检查 `cloudflared`（仅 `cloudflared` 隧道）、不查 `/root/autodl-fs`、不执行 `/etc/network_turbo` 与 `hf-mirror.com`，直接从 HuggingFace 拉取模型；TTS 选 T4 即可，VLM 打标（`captions` / `lib-captions`）统一推荐 A100（L4 可用显存 ~22.5GB 低于 `MIN_VRAM_GB=24.0` 告警）。
   - Watchdog 与 `down`：Colab 写入 `/content/.ava_unassign` 标记通知内核释放运行时（`google.colab.runtime.unassign()`），不依赖 `/usr/bin/shutdown`。
3. **`colab-drive`（Google Drive 共享队列）支持**：
   - `cloud connect --provider colab-drive --drive-root <drive_path>` 记录 `drive_root` 并验证目录可读可写。
   - 共享目录契约：
     - `code/`（`sync-code` 同步 `pipeline/`、`config/`、`pyproject.toml` + `code_manifest.json`）
     - `staging/`（`push` / `lib-push` 暂存输入）
     - `jobs/<job_id>/`（`request.json`、`status.json`、`worker.log`、`output/`）
     - `heartbeat/worker.json`（worker 定时上报 GPU、显存、磁盘、活跃任务）
     - `control/hold.json` & `control/shutdown.flag`（对应 `hold`、`release`、`down`）
   - 完整支持 `up`、`doctor`、`status`、`sync-code`、`push`、`run`、`logs`、`pull`、`lib-push`、`lib-captions`、`lib-pull`、`hold`、`release`、`down`。
4. **双口径账本与预算**：
   - `format_ledger_entry` / `parse_ledger` 兼容原有 `cny` 条目，新增 `provider`、`billing_unit`（`"cny"` | `"cu"`）、`cu` 字段；`status` 按单位汇总展示。

### 3. 推理模块去硬编码：`pipeline/tts.py`、`pipeline/asr.py`、`pipeline/vindex.py`、`pipeline/ingest_patch.py`

- 统一优先读取环境变量 `AVA_REMOTE_MODELS`（由 `cloud.py` 按当前 provider 注入远端执行命令），其次读 `config/cloud.json` 当前 provider 的 `remote_models`，避免写死 `/root/autodl-tmp/models`。
- `pipeline/asr.py`：若本地模型目录不存在且处于 Colab/显式允许 HF 回退时，允许回退到 HF repo id（AutoDL 仍优先走目录校验，不静默往系统盘写模型）。
- `pipeline/tts.py`：`qwen3_tts_cuda` 同口径解析 `AVA_REMOTE_MODELS` 下的 `Qwen/Qwen3-TTS-12Hz-1.7B-Base`。
- `pipeline/vindex.py`：`caption_model_ref()` 优先 `AVA_REMOTE_MODELS`；新增 `cloud_budget_info(provider=None)` 返回带单位的预算信息，保留 `cloud_budget()` 返回 `(rate, budget)` 兼容既有调用与测试。
- `pipeline/ingest_patch.py`：透传 `--provider` 参数给 `cloud.cmd_pull`/`cmd_push`/`cmd_run`，并在 Drive 模式下支持轮询/拉取补丁池打标结果。

### 4. Colab 端 Worker 与启动模板：`tools/colab_worker.py` & `tools/ava_colab_bootstrap.ipynb`

- `tools/colab_worker.py`：纯 Python（标准库为主）实现：
  - `drive` 模式队列 worker：写 `heartbeat/worker.json`、校验 `code_manifest.json`、执行白名单任务（`tts`/`captions`/`probe`）、流式写 `worker.log`、归档产物到 `output/`、检测 `control/hold.json` 与 `control/shutdown.flag` 并调用回调/退出释放。
  - `ssh` 模式保活/自动释放哨兵：巡检 `tmux ls | grep '^ava-'`、`.ava_hold`、`.ava_unassign`，满足空闲或主动关机条件时返回退出信号触发 Notebook 内核 `google.colab.runtime.unassign()`。
- `tools/ava_colab_bootstrap.ipynb`（联合 `pipeline/cloud_colab_boot.py`）：已收口为**单格一键 Notebook** + **隔离浏览器全自动拉起**：
  - Notebook 仅保留 1 个整合代码格：自动挂 Drive、恢复/构建 `/content/venv` 缓存、更新仓库并按 `TASK_PROFILE` 准备权重、按 `sshd_config` 实际端口启动 `sshd` + `cloudflared`，并在输出打印 `AVA_COLAB_SSH_READY: root@<host>.trycloudflare.com`。
  - 一次性 `--browser-login`（`cloud connect --provider colab --browser-login`）：在严格隔离的 Camoufox（Firefox）目录 `data/cloud/colab-browser-profile-firefox`（`0700`）完成一次 Google 登录；此后 `cloud up --provider colab` 自动无头拉起 Colab、触发运行、抓取隧道并刷新 `profiles.colab` 与 `ssh_config`，对 Agent 全程无感自治。

### 5. Agent 友好性：`pipeline/agent/*`、`config/agent/scopes/pipeline.md`、`docs/`

- `pipeline/agent/tools.py`：
  - `ASSET_COMMANDS["cloud"]` 增加 `"use"`；`HUMAN_GATED_COMMANDS` 增加 `("cloud", "use")`（与 `("cloud", "connect")` 同级，逐条人审，不开放「本会话都批准」）。
  - `cloud exec` 继续永久禁用。
- `pipeline/agent/session.py`：
  - `CONFIG_WRITE_COMMANDS` 增加 `("cloud", "use")`。
- `pipeline/agent/status_card.py`：
  - 云端审批卡提示区分当前/指定 provider 的计费口径（AutoDL 按量计费 vs Colab 消耗 Compute Units）。
- `config/agent/scopes/pipeline.md` 与 `docs/runbook/03-tts.md`：更新双后端操作说明，告知 agent 可询问或按 `--provider colab|colab-drive|autodl` 切换。

---

## 三、验证命令与完成判定

1. **静态门禁与现有测试全绿**：
   - `.venv/bin/pytest tests/test_static.py`
   - `.venv/bin/pytest tests/test_cloud.py tests/test_ingest_patch.py tests/test_agentic_ops.py tests/test_agent_tools.py tests/test_agent_session.py`
   - `.venv/bin/pytest`（全量测试无回归）
2. **新增单元测试覆盖**：
   - `provider` 解析、`--provider` 临时覆盖与 `cloud use` 切换不覆盖已有 profile 连接；
   - `parse_login_command` / `render_ssh_config` 对 `cloudflared` 隧道解析与注入拦截；
   - Colab `doctor` / `fix-env` / `down` / CU 账本核算纯函数；
   - `colab-drive` 完整闭环（`connect` → `up` → `sync-code` → `push` → `run` → `logs` → `pull` → `hold` → `release` → `down`，以及 `lib-push`/`lib-captions`/`lib-pull`）；
   - `tools/colab_worker.py` 任务分派、白名单校验与异常日志落盘；
   - `tts` / `asr` / `vindex` 经 `AVA_REMOTE_MODELS` 解析模型目录；
   - `ava` agent 对 `cloud use` 逐条弹卡与 `--provider` 透传校验。
3. **Notebook 结构校验**：`json.loads` 解析 `tools/ava_colab_bootstrap.ipynb` 为合法 `.ipynb` 格式。
4. **待人手验项（已验更新）**：`colab`（`cloudflared` SSH）与 `tts` / `down` 已在真实 Colab L4 GPU 跑通；`colab-drive` 与 VLM `captions` 待后续真实跑批进一步验证。

---

## 四、后续增量回填（2026-11-18 ~ 2026-11-20：`c08582a` / `2a2743d` / `2917e20` / `586b27d` / `cce8449`）

1. **多槽位并发与会话隔离**：活动会话文件由单文件 `active_session.json` 迁为按 `(provider, slot)` 隔离的 `data/cloud/sessions/<provider>_<slot>.json`；新增 `evaluate_slot_busy_guard` 占位保护、跨提供商同名槽位查找、`--recreate` 释放旧隧道并等待断连后再拉新、`colab_browser_lock` 串行化 Camoufox 拉起、`--browser-profile` 隔离多账号目录（`colab-browser-profile-firefox-<name>`）。agent 侧 `up --recreate` 与 `up --slot auto` 强制逐次弹审批卡。
2. **Colab Worker 缓存与依赖硬化**：`tools/colab_worker.py` 新增 `.sha256` 校验与原子替换的 Drive venv 缓存恢复/发布（`restore_colab_venv_cache` / `publish_colab_venv_cache`），以及仅使用预编译轮子、跳过失败源码编译的 `ensure_colab_flash_attn`。
3. **语音资产自动同步**：`cloud push`（SSH 与 Drive 路径）自动读取 `config/voice.json` / `config/voice.cloud.json` 中的 `ref_audio` 与 `icl_anchor_audio`（位于 `data/` 下）随当期一并上行（`cce8449`）。

---

## 五、后续升级回填（2026-12-05：google-colab-cli 主后端、端云健壮性与一次授权闭环）

1. **Colab 接入层升级（`pipeline/cloud_colab_cli.py` + `config/cloud.json` `boot_mode: "cli"`）**：
   - 主后端改用用户级安装的 Google 官方 `google-colab-cli`（`uv tool install google-colab-cli`，多项目共用、不写入本仓库 `.venv`），通过 `AVA_COLAB_CLI_BIN` → `PATH` → `~/.local/bin/colab` 等路径自动发现，摆脱 Camoufox 浏览器自动化与 `cloudflared` 隧道对 reCAPTCHA 的依赖；原 `cloud_colab_boot.py` 保留为 `--boot-mode browser` / `--browser-login` 显式回退。
   - 接入 `pipeline.cloud_colab_cli proxy` 作为 `ssh_config` 的 `ProxyCommand` 守卫：在委托上游 `colab ssh --proxy-mode` 之前核查 `sessions.json` 中会话是否存在，阻断离线状态下误自动创建计费 VM；强制检查 Ed25519/ECDSA 私钥并延长 SSH `ControlPersist` 至 600s 避免 Colab 并发连接限流。
   - `cloud connect --provider colab` 完成一次性 OAuth 认证（可选 `--drive-auth` 触发一次性 Drive 授权）；`cloud up --provider colab [--gpu T4|L4|A100] [--high-mem] [--no-drive]` 申请运行时、尝试非交互挂载 Drive 缓存、就地自举仓库/venv/`data/` 骨架并启动看门狗与内核释放监听；`cloud down` 调 `colab stop` 释放运行时并结算账簿；`cloud status` 附加展示 `colab usage` 余额与速率。
2. **日志统一、骨架自愈与存活探针（`pipeline/cloud.py`）**：
   - 统一 `build_tmux_launch_command` 与 `cmd_logs` / `cmd_wait` 到 `{remote_log_dir}/{session}.log` + `{remote_log_dir}/{session}.exit`（兼容读取旧路径 `.ava_task_<session>.log`），新增免卡阻塞等待命令 `cloud wait`、`cloud run ... --wait` 与 `cloud status --task <任务>`。
   - `up` / `push` / `run` / `lib-push` / `lib-captions` 自动补齐远端 `data/{library,episodes,voice,cloud}` 骨架；`run` 与 `lib-captions` 在检测到代码漂移且无活跃任务时自动先 `sync-code`（可用 `--no-auto-sync` 关闭），并在拉起 tmux 后做短时存活探针，秒挂直接返回非零退出码并展示根因尾部。
3. **全链路降噪与信号分层（`pipeline/cloud.py`、`pipeline/tts.py`、`pipeline/agent/session.py`、`desktop/`）**：
   - 远端任务注入定向降噪环境变量（`TF_CPP_MIN_LOG_LEVEL=2`、`ABSL_MIN_LOG_LEVEL=2`、`TQDM_DISABLE=1`、`HF_HUB_DISABLE_PROGRESS_BARS=1`、`PYTHONWARNINGS`），`cloud logs` / `cloud wait` 默认过滤第三方 ML 启动噪音（`--raw` 可查全量，永远保留 `FAIL` / `Traceback` / 进度行）。
   - `pipeline/tts.py` 日志输出经 `_resolve_cloud_model` 解析后的真实模型路径；`cloud pull` 先批量探测远端存在路径再 `rsync`，静默跳过未生成的可选产物，必选产物缺失返回退出码 `1`；`cloud doctor` 增 `--task` 参数（T4 `< 24GB` 常规记 `INFO`，仅 `--task captions` 报 `WARN`）；`cloud up --provider colab` 匹配 `cu_rates` 时输出 `INFO` 而非 `WARN`。
   - `session.py` 与 `desktop/src/shared/toolView.ts` 实现成功时 stdout 优先、失败时高信号错误行置顶的预览策略，并将预检拦截归类为中性状态 `预检拦截`；`HumanCards.tsx` 在保持 `VS-12` 按钮同权与 `TG-4'` 显式点击的前提下完善选项提示与方向键切换。
4. **审批前严格预检与云端一次授权（`pipeline/agent/tools.py`、`pipeline/agent/session.py`、`pipeline/agent/status_card.py`）**：
   - `validate_pipeline_command` 对 `cloud push/run/pull` 自动补齐当期目录并将穿透 `data/` 软链的外置盘绝对路径折回 `data/episodes/...`，并在弹卡前调用 `validate_cloud_cli_args` 做完整 CLI 语法与目录校验。
   - `sync-code` 移出 `CLOUD_CARD_SUBCOMMANDS`；获批 `cloud up` 的具体 `(provider, slot)` 在本会话内自动放行常规白名单 `cloud run`（审计记 `channel="cloud_session"`），`cloud down` 成功或 `cloud up` 失败时立即撤销；`bash` 防外泄硬危险规则原样保留。
