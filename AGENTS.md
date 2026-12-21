# AGENTS.md — anime-video-agent

本文件供开发本仓库的 coding agent 加载；制片运行时 agent（AVA）不加载本文件（规则在 `config/agent/scopes/production.md`）。

## 核心工程边界

- **机制进代码，内容进配置**：换一部番会变的放 `config/` 或 Phase 0 资产；`paths.conf(key, default)` 须带安全默认值，不顺手改无关 `config/*.example.json`。
- **做片期代码只读**：做视频期间 `pipeline/`、`config/`、`tests/` 视为只读；确认为引擎缺陷时先出示堆栈与最小方案，获人同意后再改。
- **文档人审**：模型起草或改写的 `skills/`、`docs/`、`config/agent/`、`AGENTS.md` 与面向模型的提示词，提交前交人审阅。
- **不可化简判据**：门禁测真实产物；门槛不用于排序；不可证伪时经 `qc.Check.skip(...)` 显式跳过且不判通过；修成因不调阈值；诚实失败不塞空镜；人时记入 `human_time.json` 作观测量，不设硬预算。
- **纯函数与变异检验**：`tests/` 只测纯函数与真实观测值 I/O 边界，不 mock ffmpeg 或模型；写完做变异检验（改坏行为确认测试变红）。

## 云端异步代理边界（GitHub Actions 云端 Worker）

- **交付与范围**：禁直推 `main`，非 `local/*` 维护者 PR 默认走云端红线（五段证据包、≤ 8 文件 / ≤ 350 总增删行、不混改 `pipeline/` 与 `desktop/`、有效返修超 3 轮熔断交本地）。
- **T3 禁区与守卫红线**：禁触碰四大人工卡点（`02.5`/`03.5`/`05`/`09`）闸门、凭据/安全边界、依赖锁与 CI/治理基建；对既有守卫只紧不松（禁删测/加 skip/恒真断言/放宽棘轮）。
- **刻意设计保护与沉淀**：禁把 `docs/dev/issues/README.md` §三暂缓项当缺陷修改；防错沉淀优先写回归单测或静态守卫，未经人审禁改文档（详见 `docs/dev/STITCH-CONTEXT.md`）。

## 验证与协同入口

```bash
uv run python -m pipeline.tickets inbox                      # 统一待办看板（本地工单 + 公开 issues）
uv run pytest -q tests/test_<模块>.py tests/test_static.py   # 迭代期定向验证（含静态与行数棘轮）
uv run pytest -q                                             # 合并前全量回归（含全部架构与仓库守卫）
cd desktop && npm run typecheck && npm run test && npm run build
./pipeline/preflight.sh                                      # 本机 data/ 与 ffmpeg libass 自检
```
