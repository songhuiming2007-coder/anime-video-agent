<!--
PR 可审计证据包模板：由 `.github/workflows/pr-governance.yml`（`pr-governance / policy-and-evidence`）校验。
支持中/英文对应二级标题；Draft PR 豁免硬拦，转正式 PR 前请替换所有 `<待填...>` 占位提示。
-->

## 1. 来源与范围
- 关联 Issue / Goal：<待填 Issue 编号（如 Closes #12）或任务来源>
- 根因与目标：<待填一句话说明解决什么问题>
- Out of Scope（本次明确不碰什么）：<待填未触碰的模块/边界>

## 2. 风险分级
- Risk Tier：<待填 T0 / T1 / T2 / T3>
- 边界自检说明：<待填说明未触碰 02.5/03.5/05/09 闸门、凭据、守卫放宽与 issues §三暂缓项，或写明例外理由>

## 3. 验证与变异证据
- 实跑命令与结果：<待填实际执行的 pytest / vitest / build 命令及结果摘要>
- 变异自证（Mutation）：<待填故意改坏哪一行行为后哪条测试变红及报错摘要；纯文档变更写明 N/A 原因>

## 4. 接线与调用方核对
- 声明 → 消费点：<待填新增参数/配置键/帧字段的声明处与读取处 file:line；无改动填 N/A>
- 兄弟调用方：<待填修改共享函数签名时已排查的 caller 列表；无改动填 N/A>

## 5. 回滚方案
- 回滚方式：<待填 Single-commit `git revert <sha>`；若涉缓存键/产物格式/SYNTH_LOGIC_VERSION，写明旧产物兼容与回退步骤>
