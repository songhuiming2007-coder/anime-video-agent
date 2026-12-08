# AGENTS.md — anime-video-agent

本文件供开发本仓库的 coding agent 加载；制片运行时 agent（AVA）不加载本文件（规则在 `config/agent/scopes/production.md`）。

## 一、定位与边界

- **机制进代码，内容进配置**：判断逻辑是否应配置化，问「换一部番它变不变」——会变就放 `config/` 或 Phase 0 资产，不写死在 `pipeline/`；新番阈值逐番标定，索引与配置按番隔离。`paths.conf(key, default)` 的默认值必须保证无本地配置文件时也能正常运行，不顺手改动无关 `config/*.example.json`。
- **范围边界**：不做纯搬运、自动上传、无限打磨；政治议题不进自动管道；不引入外部 NLE/视频框架、数据库、编排或 Web 服务端层（桌面端 Electron 与 harness 事件层见 ADR-0020）；不 mock ffmpeg 或模型；不通过调宽阈值让门禁通过；检索落空不自动降级塞空镜。
- **做片期代码只读**：执行做视频任务期间，`pipeline/`、`config/`、`tests/` 视为只读（四项经人审卡放行的 config 写入见 `config/agent/scopes/production.md`）；确认是引擎缺陷时先出示报错堆栈、成因证明与最小方案，获人明确同意后再改源码。
- **文档人审**：由模型起草或改写的 `skills/`、`docs/`、`config/agent/`、`AGENTS.md` 与面向模型的提示词，提交前交人审阅；采用中性规则语气，只写规则、理由与对应机检入口。

## 二、不可简化的工程判断

完整编号标准（`R1–R7`、`S1–S12`、`E1–E12`、`N1–N7`）见 `docs/dev/STANDARD.md`，决策见 `docs/dev/adr/`，生产流程见 `docs/WORKFLOW.md` 与 `docs/runbook/`。

- **测真实产物**：门禁必须测量真实产物（libass 真实像素宽度、ffmpeg 实际帧数与时长），不测代理指标。
- **门槛不等于排序**：能卡门槛的量不直接拿来排序（封面候选只剔除不排名；唯一受控例外是台词通道同档候选的 `presence` tie-break，ADR-0004）；分数不跨通道比较。
- **不可证伪时跳过不定罪，且跳过不算通过**：门禁拿不到可证伪信息时跳过样本（如 `qc.Check.skip(...)`，`ok=False, skipped=True`），既不误判通过也不当成真实故障定罪；缺前置文件无法执行的检查必须显式暴露。
- **修成因不调阈值**：门禁误报/漏报回到成因修判据；先归一化再比对时核对被抹掉的部分是否正是缺陷本身。
- **诚实失败**：素材不足、三阶检索落空（`查询` → `备选` → `配音` 原文，只救不比）或截取/质检不达标时直接报错交人处理；素材边界以 `vindex status` 七项集数相等为准。
- **产物即状态**：每阶段产物落盘于 `data/episodes/<期>/`，人机交接走文件；新增常量写明取值依据，workaround 写明不这么做会怎样；人类耗时记入 `human_time.json` 作观测量，不设硬预算。

## 三、测试与验证

- **纯函数测试**：`tests/` 只测纯函数，不 mock ffmpeg 或模型（允许在 I/O 边界注入真实观测值测裁决逻辑）。先理解并核实期望值再写断言；写完做变异检验（直接 edit 改回变异点或先备份 diff，避免 `git checkout` 覆盖未提交改动）。
- **已机械化守卫**：语法与必然错误（`tests/test_static.py`）、`numpy<2.5`、入口解析、`paths` 导入顺序、禁硬编码 `/Volumes/`、禁引入 NLE/DB/Web 框架、仓库根洁净、本地凭据不入 git、禁自动建 `data/`、工单格式/隔离与文档不变量由 `tests/test_repo_guards.py`、`tests/test_tickets_static.py` 与 `tests/test_docs_invariants.py` 自动拦截。
- **缺陷协同入口**：开工先跑 `uv run python -m pipeline.tickets inbox` 同看本地工单与 `docs/dev/issues/README.md`；工单状态流转只走 `tickets close / reopen / archive`（禁手改状态行），纯一次性小 bug 结单即闭环，系统性或待人验收项再记入公开总表。

```bash
uv run python -m pipeline.tickets inbox                      # 统一待办看板（本地工单 + 公开 issues）
uv run pytest -q tests/test_<模块>.py tests/test_static.py   # 迭代期定向验证
uv run pytest -q                                             # 合并前全量回归（约 4–5 分钟）
cd desktop && npm run typecheck && npm run test              # 桌面端类型检查与单测
./pipeline/preflight.sh                                      # 本机 data/ 与 ffmpeg libass 自检
cd desktop && npm run release-install                        # 桌面端打包安装（需先退出 AVA）
```
