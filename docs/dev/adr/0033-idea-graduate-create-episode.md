---
related-issues: D42, D58, D92
related-plans: —
status: accepted
---

# ADR-0033：新增 `create_episode` 工具——选题会话经人审卡原地转正建期

日期：2026-12-20
状态：**已通过**（2026-12-20 选题会话事故复盘后人裁决按方案 A 直接施工）
前置：ADR-0027（所有模式开放全部工具，边界在实现/门控层）、ADR-0029（bash 不加沙箱）、ADR-0030（审批只拦不可逆与花钱操作）、ADR-0032（工具表软约束：每工具须有出处并回答为何不复用现有工具）

## 背景

2026-12-20 真实选题会话（`data/_idea/session.jsonl`，`sid=0de1430b616c8c42`）暴露了「选题讨论 → 建期并继承对话」的结构性矛盾：

1. 桌面端 `NewEpisodeForm.tsx` 按早期防代拍板规则（`TG-10`/`TG-15`）禁止从对话预填期名，要求用户聊完后自己去侧栏手打 20 字期名点建期；
2. Agent 侧没有建期工具，但提示词要求「授权即办 / 命令你发不叫人跑终端」，且 `bash` 对 `ava new` 与读取 `pipeline/` 源码均免卡；
3. 当用户在对话里说「选 2 吧，你直接建期」时，模型经 `bash` 检索 `pipeline/agent/cli.py`（导致宿主源码出网）并绕过 `--from-idea` 跑了裸 `ava new`，留下空期、未刷新桌面端侧栏、当前会话继续困在 `scope: idea`，且因 `migrate_idea_session` 被自身 `_idea` 活锁挡住并强绑定新建目录动作，对话彻底无法带入新期。

## 为什么不能复用现有工具（ADR-0032 要求）

- **不能复用 `bash`**：`bash` 跑 `ava new` 会绕过人审卡、无法豁免本进程自身的 `_idea/_agent/live/<sid>.pid` 活锁、无法更新运行中会话进程的 `SessionHost.ep_dir`/`lease`/`scope`，且桌面端宿主无从得知新期已建并切期。`bash` 调 `ava new` / `ava new-project` / `ava attach-idea` 现已纳入硬危险规则 `[建期命令行]`（逐条弹卡，不开放本会话放行）。
- **不能复用 `run_pipeline`**：`run_pipeline` 属于 `NEEDS_EPISODE_TOOLS`，在无期 `idea` 会话里在弹卡前统一拒收，且它的语义是派发流水线阶段子进程作业，不负责变更当前会话进程的期绑定与日志句柄。
- **不能复用 `write_episode_file`**：写期文件同样要求已有 `ep_dir`，不负责立项建目录与会话日志原子迁移。

## 决策

1. **新增工具 `create_episode`（`side_effect: True`，进入 `CRITICAL_TOOLS`）**：
   - 参数仅需 `name`（建议期名，普通期格式如 `YYYY-MM-DD-<番>-<标题>`）。
   - **仅限无期选题会话（`session_kind == "idea"` 且 `ep_dir is None`）使用**：在已有期/卷/企划会话中调用，在弹卡前由 `gate.py` 直接拒绝。
   - **前置预检**：期名不合规、目标目录已存在、或存在**其他** `_idea` 活会话（防止原子重写 `_idea/session.jsonl` 丢失并发写）时，均在弹卡前拒绝。
2. **强制逐条人审卡 + 卡面绑定防 TOCTOU**：
   - `create_episode` 永不免卡、永不开放「本会话都批准」（`allow_key=None`）。
   - 桌面端卡片预填模型建议的期名，**允许人在卡片上直接微调期名后再点「批准建期」**；批准时若改名则经 `answer.feedback` 传回，由会话层绑定至 `Decision.bind["episode_name"]`；执行层只认 `ctx.human_approved == True` 且 `ctx.bound["episode_name"]` 中的期名并二次校验。
3. **原地转正（In-place Graduation）**：
   - 建期目录与初始 `01-topic.md` 落盘后，在中断延迟区（`interrupt.defer()`）内原地将当前会话 `sid` 从 `data/_idea/session.jsonl` 迁入 `data/episodes/<名>/session.jsonl`（豁免本进程自锁，持 `session_admin_lock` 保护读-写-清临界区，顺带迁移 `session_titles` 与 `model_switch` 设置）；
   - 释放 `_idea` 侧 presence、认领新期 presence、原位切换 `SessionHost` 的 `ep_dir`/`log_dir`/`lease`（延续 `seq` 单调递增）/`session_kind="episode"`/`scope="creative"` 与工具循环上下文，**同一回合后续的 `write_episode_file("01-topic.md", ...)` 立即生效**；
   - 协议层发送出站帧 `episode_bound`，桌面端宿主原地重键活会话、刷新侧栏并自动切入新期视图，对话流不断开。
4. **配套补迁与守卫**：
   - 解耦建目录与迁对话，提供 `ava attach-idea <期名> [--sid=<16位会话号>]` 支持将选题段补迁进已有空期；
   - `bash` 新增 `[建期命令行]` 与 `[读取引擎源码]`（拦截读 `pipeline/` 与整仓 `*.py` 枚举，守住 `director.md` §3 源码不出网），均禁止本会话自动放行。

## 取代与修订

- 保留桌面端侧栏独立表单 `NewEpisodeForm.tsx` 的 `TG-10`/`TG-15` 静态守卫不动；修订 Spec 18 中「建期只能由人切出对话手打期名再杀进程迁移」的唯一路径假设，增加「选题会话内经人审卡确认/微调期名后原地转正」为主路径。
- 修订 ADR-0030 中「Code Freeze 仅拦写 `pipeline/`、不拦读 `pipeline/`」：`bash` 读取 `pipeline/` 源码现须逐条弹卡确认。

## 推翻条件

出现以下任一实例即复议：
- 模型绕过审批卡或未经人确认即触发建期落盘；
- 原地转正导致 `_idea/session.jsonl` 或新期 `session.jsonl` 出现丢行、乱序或双活锁残留；
- 卡片预填期名导致用户频繁未核对即误建错名期目录。
