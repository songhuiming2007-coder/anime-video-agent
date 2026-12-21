# Stitch Loop 云端异步协作上下文（STITCH-CONTEXT）

> 本文档面向 Google Labs Stitch Loop 等云端异步开发代理及人工维护者，定义物理边界、风险禁区、刻意设计保护清单、PR 证据契约与平台能力边界。日常开发铁律仍以根目录 [`AGENTS.md`](../../AGENTS.md) 为唯一常驻真源。

---

## 一、产品形态与云端沙箱边界

- `anime-video-agent`（ava）是 **macOS 本地 CLI（`pipeline/`）+ Electron 桌面端（`desktop/`）** 工程，核心资产与出片数据落外置盘 `data/`（gitignored）。
- **无线上 Web 服务，无线上用户遥测**（`desktop/tests/static/guards.test.ts` `TG-8` 禁崩溃上报与自动更新）。
- 云端 Linux 沙箱无外置盘、无 Apple Silicon MLX、无真实片源与 macOS Vision；验收一律以纯函数单测、静态/架构守卫与离线构建为准，不伪造端到端出片结果，也不 mock `ffmpeg` / ML 模型。

## 二、分层权限与 T3 云端禁区

路径分级与策略判定单一真源见 [`scripts/pr_governance.py`](../../scripts/pr_governance.py)，由 `.github/workflows/pr-governance.yml` 的 `pr-governance / policy-and-evidence` 执行：

- **身份识别（fail-closed）**：仅维护者 `@songhuiming2007-coder` 在 `local/*` 分支且无云端标签时按本地 PR 放宽；其余来源（含 OAuth 以维护者账号在非 `local/*` 分支开的 PR）默认受云端红线约束。
- **T0 低危 / T1 中危**：均可在默认规模上限（≤ 8 文件、≤ 350 总增删行 `additions + deletions`、不混改 `pipeline/` 与 `desktop/`）内开 PR；T1 推荐通过带白名单的 `stitch-ready` Issue 明确范围（CI 对 T1 与 T0 施加相同的机械上限）。
- **T2 高危（须人工贴 `stitch-approved` 标签）**：五大严格 DAG 子包（`pipeline/{cloud,render,tts}/`、`pipeline/agent/{llm,session}/`）、跨端帧协议、桌面宿主核心，以及全部面向模型文档与配置（`AGENTS.md`、`docs/runbook/`、`skills/`、`config/`）。
- **T3 禁区（云端只读，发现隐患仅开 Issue）**：
  - 四大人工停机点与审批/质检闸门（`02.5` / `03.5` / `05` / `09`）：`pipeline/approvals.py`、`pipeline/agent/session/gate.py`、`pipeline/qc.py`、`desktop/src/host/{gateCheck,stopPointOps,confirm,decide,settings}.ts`、`desktop/src/main/confirm.ts`、`desktop/src/renderer/HumanCards.tsx`。
  - 凭据、外发与安全渲染边界：`pipeline/agent/{auth,bash_guards,tools}.py`、`desktop/src/host/secrets.ts`、`desktop/src/shared/{secretsRules,constants}.ts`、`desktop/src/main/{egress,mediaProtocol,index}.ts`、`desktop/src/preload/`、`desktop/src/renderer/{LoginModal,PreviewPane}.tsx`。
  - 治理、CI、依赖锁、忽略规则与守卫本体（**例外**：允许向既有守卫文件「只紧不松」追加守卫或下调行数棘轮上限，严禁删测、加 `skip`、恒真断言、放宽上限或新增棘轮/豁免项）。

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

## 五、离线快照、熔断与平台能力边界（诚实口径）

- **离线健康快照定位（非自动 Reflect）**：`.github/workflows/metrics-snapshot.yml` 调用 [`scripts/repo_metrics.py`](../../scripts/repo_metrics.py) 产出 `metrics.json`（含剔除 T2/T3 后的 `cloud_safe_*` 候选视图）。在尚未接入外部 MCP / 公开 JSON 消费桥前，它仅作**人工周度巡检与挑题面板**，不构成 Stitch Loop 自动 Reflect 信号源。
- **3 轮熔断与人工接管**：`pr-governance / policy-and-evidence` 以 `max(CHANGES_REQUESTED 数, 首次阻断反馈后独立推送批次数) > 3` 判定熔断（Draft 期提交与 60 秒同批 rebase 不误计），红灯阻断并贴 `stitch:escalate-local`。该标签**不会**远程关闭 Stitch 控制台进程，彻底止血须人工关 PR 或暂停 Loop；人工接管该 PR 后贴 `human-takeover` 标签即可解锁合入（T3 与守卫红线仍生效）。
- **独立变异点检工作流**：定向变异抽检独立运行于 `.github/workflows/mutation-spot-check.yml`（仅监听代码变更事件，不被 review/label 取消），按 diff 改动邻近度优先抽检被改写或邻近的护栏锚点。
- **单人仓库 Ruleset 必配 Bypass**：开启 `Require review from Code Owners` 时，必须把 `@songhuiming2007-coder` 加入 GitHub Ruleset Bypass list，否则本地自提 PR 无法自我 Approve 而死锁。
- **反馈回路边界**：若外部云端代理无法自动监听 PR 评论修改 PR 正文或重推 commit，L0/L2 返修仍需人工触发；经验沉淀优先写进回归单测或静态守卫，未经人审禁改 `AGENTS.md`（硬上限 60 行）与 `docs/runbook/`。
