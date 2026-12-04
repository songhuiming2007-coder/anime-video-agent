# D173：对齐 Pi Agent 1.7.0 重构对话流「模型行为展示」施工图

> 关联问题：`D173`（强相关 `D80`、`D105`、`D118`、`D168`、`D170`、`D172`、提交 `0248e08`）  
> 创建日期：2026-12-04  
> 已拍板裁决：**`1A` + `2A` + `3A` + `4A`**（2026-12-04 人批）  
> 状态：已施工·机检通过，待人验收（2026-12-04）

---

## 1. 目标与四项裁决

对照本机 Pi Agent 1.7.0（`interactive-mode.js`、`tool-execution.js`、`assistant-message.js`、`core/tools/renderers/*.js`）与 `data/episodes/Aimer-传奇企划志/03-破晓淬火/session.jsonl`（`sid=29166d3c0903f199`）实证问题，重构 AVA 桌面端对话流的模型行为展示，解决「成功回合自动整块收起导致看不见工具」「0 工具回合视觉不可区分」「成功工具无结果元信息与预览」「思考过程全链隐身」「历史回放脏行与缺失遥测」五类问题：

1. **1A（Google 协议安全边界 + 其余协议全链思考）**：
   - `openai-completions` / `mistral-conversations`、`anthropic-messages`、`openai-codex-responses` / `openai-responses` / `azure-openai-responses`、`bedrock-converse-stream` 全链路接通流式 `thinking_delta` + 定型 `thinking` + 历史 `reasoning_content` 回放；
   - `google-generative-ai` / `google-vertex` 保持 `0248e08` 决定（不附带 `includeThoughts`，杜绝长上下文 `MALFORMED_RESPONSE` 回归），同时透传 `thoughts_tokens` 至 `turn_finished` 与历史 `turn_end` 底栏展示。
2. **2A（扁平时间线直出 + 长任务防刷屏）**：
   - 取消「回合 `done` 自动整块折叠」与连续 `bash` 的 `conv-group` 二次折叠；
   - 常规回合（工具数 `<= INLINE_TOOL_THRESHOLD = 6`）：全部工具块按真实时间顺序直接平铺可见；
   - 长任务回合（工具数 `> 6`）：所有运行中 / 真失败 / 审批卡及末尾 `TAIL_VISIBLE_TOOLS = 4` 条工具常驻可见，其余早期成功步骤收拢为一条带按类计数的摘要折条（点击原地展开，或 `Ctrl+O` 全局联动）。
3. **3A（core 侧受控工具结果摘要与预览，严守 `S9-R1`）**：
   - `session.py` 提供单一纯函数 `tool_result_preview(name, args, content)`，在实时 `tool{phase:"end"}` 与历史 `history{role:"tool"}` 产出两个条件可选键（精确登记于 `convFrames.ts::CONDITIONAL` 过 `TX-0`）：
     - `result_meta`（`<= 80` 字，常驻工具行尾，如 `27.2 KB · 全文`、`5 条结果`、`退出码 0 · 14 行`）；
     - `result_preview`（`<= 12` 行且 `<= 1500` 字截断纯文本，按工具类别决定紧凑露出或展开可见；桌面端零 JSON 解析，大文件不整份入帧）。
4. **4A（思考块形态与双快捷键）**：
   - 思考生成中实时流式展开，定型后收拢为柔和一行 `思考过程 · <首行摘要> · N 字`；点击单块切换单条展开；
   - 全局快捷键 `Ctrl+O` 切换全部工具块展开详略、`Ctrl+T` 切换全部思考块常驻展开/收拢（偏好经 `theme.ts` `try/catch localStorage` 持久化，守 `VS-9`）；对话流顶/工具区附克制可点击按钮。

---

## 2. 改动清单

| 层 | 文件 | 改动要点 |
|---|---|---|
| Python Core | `pipeline/agent/llm.py` | 新增 `_ON_THINKING_DELTA` ContextVar、`_emit_thinking_delta()`、`LoopControl.on_thinking_delta`；在 `_assemble_stream` / `_assemble_anthropic_stream` / `_assemble_codex_stream` / `_collect_google_candidate` 发射思考增量；保留 Google 无 `includeThoughts` 边界（防 `0248e08` 回归）。 |
| Python Core | `pipeline/agent/session.py` | 新增 `extract_thinking_text(message)` 与 `tool_result_preview(name, args, content) -> tuple[str | None, str | None]`（覆盖 18 个工具，硬上限 80 字 / 12 行 1500 字）；新增思考增量 50ms/48 字批攒与重试丢弃；`_commit` 落助手消息前发射定型 `thinking`；`_on_trace` 在 `end` 阶段附带条件键 `result_meta` / `result_preview`。 |
| Python Core | `pipeline/agent/protocol.py` | `ProtocolChannel.show` 新增 `thinking_delta` / `thinking` 帧；`turn_finished` 条件附带 `thoughts_tokens`；`_send_history` 滤除 `turn_rollback` 回合、按序拆出历史 `thinking`、跳过空正文 `tool_calls` 助手、回放非回滚 `turn_end` 遥测、并为历史工具行补 `summary` / `result_meta` / `result_preview`。 |
| Desktop Shared | `desktop/src/shared/convFrames.ts` | `OUT_TYPES` 与 `REQUIRED` 增 `thinking_delta`、`thinking`；`CONDITIONAL.turn_finished` 登记 `thoughts_tokens`；`CONDITIONAL.tool` / `CONDITIONAL.history` 精确登记 `summary`、`result_meta`、`result_preview` 及 `history{role:"turn_end"}` 遥测键。 |
| Desktop Host & Store | `desktop/src/host/sessions.ts`, `desktop/src/renderer/convStore.ts` | 镜像 `assistant_delta` 实现 `thinking_delta` 尾部合并、定型原地替换与跳过 20Hz 侧栏广播。 |
| Desktop Fold & View | `desktop/src/shared/convFold.ts`, `desktop/src/shared/toolView.ts` | 新增 `ThinkingRow`、扩展 `ToolRow`（`resultMeta` / `resultPreview`）与 `FooterRow`（`llmCalls` / `toolCalls` / `thoughtsTokens` / `durationS` / `hist`）；升级 `footerBrief` 显式标出 `未调工具` 或 `N 个工具`、`思考 Xk token` 与用时；重构 `turnSegments` 为扁平顺序项 + 超 6 步长任务早期成功步骤自动收拢（`collapsed` 项含按类统计）。 |
| Desktop Renderer | `desktop/src/renderer/theme.ts`, `ConversationPane.tsx`, `App.tsx`, `style.css` | `theme.ts` 持久化思考常驻偏好（`VS-9`）；`ConversationPane.tsx` 渲染内联 `ThinkingBlock`、扁平微卡片 `ToolLine`（含紧凑预览）、长任务摘要折条、0 工具 `未调工具` 徽标；`App.tsx` 绑定全局 `Ctrl+O` / `Ctrl+T` 并在偏好设置浮层提供开关；`style.css` 严格复用既有 `tokens.css` 变量（零修改 `tokens.css` / `ui.css` / `package.json`）。 |

---

## 3. 验证清单

- Python：`.venv/bin/pytest`（含 `tests/test_static.py`、`tests/test_agent_d173_conv_behavior.py`、`tests/test_llm_*.py`、`tests/test_agent_*.py`）
- Desktop 静态与单测：`npm --prefix desktop run typecheck`、`npm --prefix desktop test`（含 `guards.test.ts` 与 `visual.test.ts`）
- Playwright E2E：`convTools.spec.ts`、`sessionReal.spec.ts`（`TX-0` / `TX-1`）、`unbackedClaims.spec.ts`、`visual.spec.ts`（`1280×800` 与 `1440×900` 零重叠零溢出）
- 变异检验：覆盖回滚过滤、空正文工具助手过滤、思考增量发射、0 工具底栏、长任务收拢阈值、`result_preview` 截断上限等关键分支。

---

## 4. 完成判定

- [ ] **【人审门禁 · 禁止 agent 代勾】真实任务**：人在真实打包版、真实 `1280×800` 与 `1440×900` 窗口下重开 `Aimer-传奇企划志/03-破晓淬火`（`sid=29166d3c0903f199`）并跑一次实时 02.5 改稿回合，确认工具块、0 工具底栏、思考块与 `Ctrl+O` / `Ctrl+T` 交互符合预期。
- [x] **机检全绿（2026-12-04 实测）**：
  - Python：`.venv/bin/pytest -q` **4191 passed**（含 `tests/test_static.py` 与新增 `tests/test_agent_d173_conv_behavior.py` 9 条）；
  - Desktop 静态与单测：`npm --prefix desktop run typecheck` 0 错、`npm --prefix desktop test` **51 文件 697 passed**（`guards.test.ts` 与 `visual.test.ts` 全绿）；
  - Playwright E2E：`convTools.spec.ts`、`visual.spec.ts`（VE-1 三主题对比度/字号零失败）、`layout.spec.ts`、`unbackedClaims.spec.ts`、`session.spec.ts`（含复验 `TX-D46b`）、`sessionReal.spec.ts`（`TX-0` / `TX-1` / `D56` / `D76` / `D82`）共 **82 passed**（`VE-0` skipped；`sessionReal.spec.ts::D57/D58` 1 条为前序提交 `f043d73` 新增 `ideaCollapsed` 点击折叠导致的既有失败，与 D173 无关）；
  - 真实历史验证：`Aimer-传奇企划志/03-破晓淬火/session.jsonl`（`sid=29166d3c0903f199`）93 条原始记录经 `_send_history` 回放为 57 帧，0 幽灵空助手、0 回滚残留、14 轮 `turn_end` 全还原；
  - 变异检验 **5/5 KILLED**（回滚过滤、空正文工具助手过滤、Google `includeThoughts` 守卫、`INLINE_TOOL_THRESHOLD` 直出阈值、0 工具页脚 `未调工具` 分支）。
- [x] **红队复审一轮缺陷全清（2026-12-04 复验，2 P0 + 7 P1 + 5 P2 全数收口）**：
  - **P0-1**：`toolView.ts::turnSegments` 在遇 `footer` 封口后立即置空 `cur = null`，防止下一轮前置 `injection` 与孤立崩溃 `footer` 污染已结束回合；全仓 55 个真实生产会话 11,579 帧、1,110 个回合跨端对拍 `malformed=0 / trailingAfterFooter=0 / doubleFooter=0`。
  - **P0-2**：`session.py::tool_result_preview` 对齐 `fact_add`（真实 `ok/id/level/match` + `args.entries[].claim`）、`search_notes`（`path` / `ep` / 整集 `transcript`）与 `browser`/`chrome` 截图（`file` + `size`）的真实返回键名；单测改用真实 `fetch_log.record` + `facts.add` 消除假夹具。
  - **P1-1 / P1-6**：`.conv-tool-{sub,dur,status}` 与 `.conv-foot-{sep,more}` 提色至 `--fg-muted` 满足 4.5:1，`.conv-tool` 启用 `flex-wrap: wrap` + 最小头宽防止 `1280×800` 预览展开时窄中栏横向溢出或压死主文本；`convTools.spec.ts` 新增 `[data-testid=conv-stream]` 浅/深双主题 `VE-1` `domAudit` 审计与窄中栏回归。
  - **P1-2 / P1-5**：`compactPreview` 对失败的 `bash`/`run_pipeline` 预览取末尾报错行并精确匹配截断标记；`/compact` 回合不误标「未调工具」；`buildTimeline` 保护所有 `ok === null` 的未完成工具不折入成功步骤。
  - **P1-3 / P1-4 / P1-7 / P2-1~5**：抽取 `convFold.ts::applyConvEntry`/`mergeConvEntries` 供 host 与 renderer 共用（遇 `STREAM_DROP_NOTICE_CODES` 断扫防重试因果倒置、跨过 `queued` 等旁路帧）；补齐 `run_turn` / `LLMError` / `PermissionError` 的 `_discard_thinking_delta()` 与 `_tool_args` 释放；`_clip_preview` 严格不超过 12 行并先剥除 ANSI 转义序列；`llm.py` 多步请求累加 `thoughts_tokens`；`protocol.py` 过滤 `turn_id=None` 的异常 `turn_rollback` 并对 `user_steer` 回放条件键 `steer=True`；`ConversationPane` 在同会话键 `sessionGen` 切换时清空 `opened`；`fakeLlm.ts` 支持 SSE 流式 `reasoning_content` + `usage.thoughts_tokens` 并在 `sessionReal.spec.ts::TX-0` 纳入实时与历史回放双向精确键对拍。
  - 复验结果：Python `.venv/bin/pytest -q` **4192 passed**、`npm --prefix desktop run typecheck` 0 错、`npm --prefix desktop test` **51 文件 702 passed**、Playwright `convTools.spec.ts` 2/2 passed & `TX-0` 4/4 passed、补充变异检验 **4/4 KILLED**（累计 **9/9 KILLED**）。
- [x] **红队复审二轮缺陷全清（2026-12-04 复验，0 P0 / 1 P1 / 4 P2 全数收口）**：
  - **P1-1**：`protocol.py` 拆分 `_claim_in_flight_leftovers` / `_dispatch_in_flight_leftovers`，将 `/compact` 与 `/model` 命令回合的 `steer_delivered` 移至 `turn_finished` + `stop_points` 之后发射（与 `_run_turn` 同一口径）；`convFold.ts` 仅对运行中回合（`running && turn_id !== ""`）或同批多条 carry 的后续条目标 `steer: true`，避免下一轮被吞入命令回合或沦为 `loose` 孤儿。
  - **P2-1 / P2-2 / P2-3 / P2-4**：`convFold.ts::turnReplyText` 跳过 `steer: true` 防止 0 工具中途插话漏报 D105；`ConversationPane` 按 `sessionGen` 分桶存 `opened` 并同步推进 `mountedAt` 消除切会话 1 帧闪烁与旧活行动画重播；`session.py::tool_result_preview` 移除 4 类列表工具提前 `[:12]` 切片保留 `…（余 N 行）`；`protocol.py::_send_history` 跳过所有空白正文 `assistant` 清零全库最后 6 条真实空助手行（55 会话 11,573 帧 `emptyAssistants=0`）；`audit.ts` 局部选择器未命中直接返 `n: 0` 不再静默回退 `document.body`。
  - 复验结果：Python 全量 `.venv/bin/pytest -q` **4193 passed**、`typecheck` 0 错、`vitest` **51 文件 703 passed**、Playwright `convTools.spec.ts` 2/2 & `TX-0` 4/4 全绿、55 会话 11,573 帧全零异常、累计变异 **11/11 KILLED**。
