# AGENTS.md — anime-video-agent

本文件供开发本仓库的 coding agent 加载；制片运行时 agent（AVA）不加载本文件（规则在 `config/agent/scopes/production.md`）。

## 核心工程边界

- **机制进代码，内容进配置**：换一部番会变的放 `config/` 或 Phase 0 资产；`paths.conf(key, default)` 须带安全默认值，不顺手改无关 `config/*.example.json`。
- **做片期代码只读**：做视频期间 `pipeline/`、`config/`、`tests/` 视为只读；确认为引擎缺陷时先出示堆栈与最小方案，获人同意后再改。
- **文档人审**：模型起草或改写的 `skills/`、`docs/`、`config/agent/`、`AGENTS.md` 与面向模型的提示词，提交前交人审阅。
- **不可化简判据**：门禁测真实产物；门槛不用于排序；不可证伪时经 `qc.Check.skip(...)` 显式跳过且不判通过；修成因不调阈值；诚实失败不塞空镜；人时记入 `human_time.json` 作观测量，不设硬预算。
- **纯函数与变异检验**：`tests/` 只测纯函数与真实观测值 I/O 边界，不 mock ffmpeg 或模型；写完做变异检验（改坏行为确认测试变红）。

## 验证与协同入口

```bash
uv run python -m pipeline.tickets inbox                      # 统一待办看板（本地工单 + 公开 issues）
uv run pytest -q tests/test_<模块>.py tests/test_static.py   # 迭代期定向验证（含静态与行数棘轮）
uv run pytest -q                                             # 合并前全量回归（含全部架构与仓库守卫）
cd desktop && npm run typecheck && npm run test && npm run build
./pipeline/preflight.sh                                      # 本机 data/ 与 ffmpeg libass 自检
```
