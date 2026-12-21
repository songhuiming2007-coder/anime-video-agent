# 云端异步协作上下文（STITCH-CONTEXT）

> 本文档面向自托管 GitHub Actions 云端开发 Worker 及人工维护者，定义物理边界、风险禁区、刻意设计保护清单、PR 证据契约与全自动闭环架构。日常开发铁律仍以根目录 [`AGENTS.md`](../../AGENTS.md) 为唯一常驻真源。

---

## 一、产品形态与云端沙箱边界

- `anime-video-agent`（ava）是 **macOS 本地 CLI（`pipeline/`）+ Electron 桌面端（`desktop/`）** 工程，核心资产与出片数据落外置盘 `data/`（gitignored）。
- **无线上 Web 服务，无线上用户遥测**（`desktop/tests/static/guards.test.ts` `TG-8` 禁崩溃上报与自动更新）。
- 云端 Linux 沙箱无外置盘、无 Apple Silicon MLX、无真实片源与 macOS Vision；验收一律以纯函数单测、静态/架构守卫与离线构建为准，不伪造端到端出片结果，也不 mock `ffmpeg` / ML 模型。

## 二、分层权限与 T3 云端禁区

路径分级与策略判定单一真源见 [`scripts/pr_governance.py`](../../scripts/pr_governance.py)，由 `.github/workflows/pr-governance.yml` 的 `pr-governance / policy-and-evidence` 执行：

- **身份识别（fail-closed）**：仅维护者 `@songhuiming2007-coder` 在 `local/*` 分支且无云端标签时按本地 PR 放宽；其余来源（含云端 Worker 的 `cloud/*` 分支与带 `cloud-agent` 标签的 PR、以及任何非 `local/*` 分支 PR）默认受云端红线约束。
- **T0 低危 / T1 中危（允许全自动 Squash 合入 `main`）**：在默认规模上限（≤ 8 文件、≤ 350 总增删行 `additions + deletions`、不混改 `pipeline/` 与 `desktop/`）内开 PR；通过全部必检 CI、治理门禁、定向变异门禁且 Sourcery AI 完成审查、未解决行内评论清零后自动 Squash 合并。
- **T2 高危（须人工贴 `stitch-approved` 标签并审批合入）**：五大严格 DAG 子包（`pipeline/{cloud,render,tts}/`、`pipeline/agent/{llm,session}/`）、跨端帧协议、桌面宿主核心，以及全部面向模型文档、本地派单 Skill 与配置（`AGENTS.md`、`.agents/`、`docs/runbook/`、`skills/`、`config/`）。
- **T3 禁区（云端只读，发现隐患仅提 Issue 交本地修复）**：
  - 四大人工停机点与审批/质检闸门（`02.5` / `03.5` / `05` / `09`）：`pipeline/approvals.py`、`pipeline/agent/session/gate.py`、`pipeline/qc.py`、`desktop/src/host/{gateCheck,stopPointOps,confirm,decide,settings}.ts`、`desktop/src/main/confirm.ts`、`desktop/src/renderer/HumanCards.tsx`。
  - 凭据、外发与安全渲染边界：`pipeline/agent/{auth,bash_guards,bash_lexer,bash_danger_tokens,secret_scrub,tools}.py`、`desktop/src/host/secrets.ts`、`desktop/src/shared/{secretsRules,constants}.ts`、`desktop/src/main/{egress,mediaProtocol,index}.ts`、`desktop/src/preload/`、`desktop/src/renderer/{LoginModal,PreviewPane}.tsx`。
  - 治理、CI、依赖锁、忽略规则与自动闭环基建（含 `scripts/l2_watchdog.py`、`scripts/cloud_dispatch.py`、`scripts/cloud_worker.py`、`scripts/cloud_feedback_bridge.py`、`scripts/cloud_auto_merge.py` 及对应守卫单测；**例外**：允许向既有守卫文件「只紧不松」追加守卫或下调行数棘轮上限，严禁删测、加 `skip`、恒真断言、放宽上限或新增棘轮/豁免项）。

## 三、PR 证据包契约（正式 PR 必检）

GitHub API 开 PR 不会自动套用 `.github/pull_request_template.md`。Draft PR 豁免硬拦；转正式 PR 前须包含以下五段结构（支持对应英文二级标题，失败时门禁会回写 PR 评论 `<!-- ava-pr-governance -->`）：

```markdown
## 1. 来源与范围
- 关联 Issue / Goal：...
- Out of Scope：...

## 2. 风险分级
- Risk Tier：T0 / T1 / T2
- 边界自检说明：...

## 3. 验证与变异证据
- 实跑命令与结果：...
- 变异自证（Mutation）：改坏 <file:line> 后 <测试名> 变红（纯文档写明 N/A 原因）

## 4. 接线与调用方核对
- 声明 → 消费点 / 兄弟调用方（无改动填 N/A）

## 5. 回滚方案
- Single-commit `git revert <sha>`（若涉状态/格式变更写清兼容与回退步骤）
```

## 四、刻意设计保护清单（严禁当缺陷「修掉」）

动工前先核对 [`docs/dev/issues/README.md`](issues/README.md) §三与 [`docs/dev/DEPENDENCY-SOP.md`](DEPENDENCY-SOP.md)：

- **N1**：`pipeline/vindex.py::TAGGERS` 中 WD tagger 占位按 ADR-0015 保留。
- **N4**：ONNX 固定走 `CPUExecutionProvider`，严禁引入 CoreML（`tests/test_repo_guards.py` 机械锁死）。
- **N6 / N22**：ASR 同音字局限与回读漏报错读属已知边界，读音正确性归 03.5 人耳 + `g2p`。
- **N11 / 依赖上界**：`pyproject.toml` 的 `requires-python = ">=3.12,<3.15"`、`numpy<2.5`、`yt-dlp` 与 `crawl4ai<0.9.6` 均为实证上界；`desktop/package.json` 受 `TG-1` 精确白名单锁定。
- **D26**：`speed` 语速系数刻意未接合成链，严禁做无真实需求的假接入。

## 五、全自动异步闭环架构（零网页 UI 派单 → 自托管云端开发 → 自动返修 → 自动 Squash 合入）

- **断点 1 · 本地零 UI 派单**：本地 Agent 通过 `.agents/skills/cloud-dispatch/SKILL.md` 调用 [`scripts/cloud_dispatch.py`](../../scripts/cloud_dispatch.py)，先跑风险与刻意设计预检（T3 直接本地拦截），再创建带机器可读规格注释的留痕 Issue 并通过 `gh` 触发 `.github/workflows/cloud-dev-worker.yml`（`mode=develop`），用户说完需求即可合盖离开（不依赖任何第三方 Beta SaaS，也不需要本机模型 API Key）。
- **自托管零信任云端开发 Worker**：`.github/workflows/cloud-dev-worker.yml`（[`scripts/cloud_worker.py`](../../scripts/cloud_worker.py)）运行于公开仓免费 GitHub Actions Runner：
  - 仅允许 `workflow_dispatch` 且只接受仓库维护者创建的开放 Issue 或同仓云端 PR；
  - 支持可插拔模型 CLI 驱动（自动探测 `GEMINI_API_KEY` → `@google/gemini-cli`、`ANTHROPIC_API_KEY` → `@anthropic-ai/claude-code`、`OPENAI_API_KEY` → `@openai/codex`、`PI_API_KEY`/`OPENROUTER_API_KEY` → `@mariozechner/pi-coding-agent`，并可通过仓库变量 `CLOUD_AGENT_DRIVER` / `CLOUD_AGENT_MODEL` / `CLOUD_AGENT_BASE_URL` 指定）；
  - **零信任分步隔离**：先备份受信任 `main` 脚本到 `/tmp/trusted_ava`；LLM 运行阶段物理剥离全部 GitHub 写 Token；推前经独立步骤校验白名单 + `pr_governance.py` 红线 + 五段证据包，全部通过后才由最后一步注入单仓 `CLOUD_BOT_TOKEN` 推送 `cloud/*` 分支并开/更新 PR。
- **断点 2 · L2 审查与自动返修桥接（3 轮熔断）**：
  - **主自动 L2（Sourcery AI）**：免费 OSS 自动评审全部非草稿 PR（每 PR 最多 5 轮复审，代码修好后自动 resolve 对应行内线程）；CodeRabbit 仅保留作按需 `@coderabbitai review` 深度复核；`.github/workflows/l2-review-watchdog.yml`（[`scripts/l2_watchdog.py`](../../scripts/l2_watchdog.py)）防静默跳过。
  - **自动打回桥**：`.github/workflows/cloud-feedback-bridge.yml`（[`scripts/cloud_feedback_bridge.py`](../../scripts/cloud_feedback_bridge.py)）等待当前 `head_sha` 全部必检 CI 与 Sourcery settled 后，一次性聚合失败日志、治理阻断项与全部未解 Sourcery 行内评论（含 Low 级），直接派发 `cloud-dev-worker.yml`（`mode=fix`）检出原分支改稿推送；同 `(sha, fp)` 幂等防刷屏，满 3 轮触发熔断贴 `stitch:escalate-local` 交本地。
- **断点 3 · 分层平台锁与自动 Squash 合入**：
  - **原生分层锁**：`main` Ruleset 配 `required_approving_review_count: 0` + `require_code_owner_review: true` + `required_review_thread_resolution: true`；[`.github/CODEOWNERS`](../../.github/CODEOWNERS) 仅锁定 T2 与 T3 路径归 `@songhuiming2007-coder`（不设全局 `*`），实现 GitHub 平台原生「T0/T1 零审批可自动合、T2/T3 硬锁等人工」。
  - **全自动合入**：`.github/workflows/cloud-auto-merge.yml`（[`scripts/cloud_auto_merge.py`](../../scripts/cloud_auto_merge.py)）从 `main` 运行，基于真实变更文件二次校验风险 ∈ `{T0, T1}`、5 项 Required Checks（含 `mutation-spot-check / gate`）全绿、Sourcery 已完成且未解评论为 0、无生效 `CHANGES_REQUESTED` 后，以无 Bypass 权限的 `GITHUB_TOKEN` 按精确 `sha` 原子执行 Squash 合并并删源分支；若分支落后 `main` 则派发 `cloud-dev-worker.yml`（`mode=sync-main`，零 LLM 消耗）同步主干重跑 CI。
- **离线指标与沉淀规范**：`.github/workflows/metrics-snapshot.yml`（[`scripts/repo_metrics.py`](../../scripts/repo_metrics.py)）仅作离线健康快照；经验沉淀优先写进回归单测或静态守卫，未经人审禁改 `AGENTS.md`（硬上限 60 行）与 `docs/runbook/`。
