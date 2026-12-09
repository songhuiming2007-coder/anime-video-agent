---
related-issues: B2, D23, D30, D179
related-plans: 2026-09-21-pi-scout-handoff-spec, 2026-09-18-ava-agent-harness
status: accepted
---

# ADR-0021：网络与素材工具内化，scout 派工降级为升级通道

日期：2026-09-22
状态：**已通过**
前置：ADR-0018, ADR-0020
依据：Hermes 工具系统调研（2026-09-22）、STANDARD.md 五节反爬升级链（2026-09-03 立）、scout-handoff 八会话施工复盘

> **修订注（2026-10-15，ADR-0032）**：工具表取消数量硬上限，改为软约束（每个工具的 `adr` 字段指向现存 ADR 或施工图，出处里回答「为什么不复用现有工具」）。本文中的封顶数字已失效。
>
> **修订注（2026-11-14）**：升级链增第四级 `chrome`（`chrome-devtools-mcp --autoConnect` 接主力 Chrome 登录态；公开页仍先走 `web_fetch` / `crawl` / `browser`），规格见 plans/2026-11-14-chrome-devtools-mcp-spec.md。「browser 不接主力 Chrome Default 配置」的边界不变，`chrome` 是经显式授权的通道。

> **修订注（2026-10-15，D96）**：第三级浏览器由 Playwright 启动的 Chromium（`data/browser-profile`）改为 Camoufox（Firefox 内核，`data/browser-profile-firefox`）：Chromium 里 Google 拒绝登录，YouTube 不登录过不了 bot 检查；Camoufox 下 Google 等 8 个站登录、重开保持均实测通过。yt-dlp 改读配置目录下的 `cookies.sqlite`（`--cookies-from-browser firefox:<目录>`，不经钥匙串），仍是「整个目录交给 yt-dlp，AVA 不碰 cookie 本体」。人补登录走 `uv run python -m pipeline.agent.web_browser login [URL ...]`。依据见 `2026-10-15-browser-login-options.md`、`2026-10-15-browser-camoufox-spec.md`（已清理，历史见 git）。
>
> **修订注（2026-12-09，D179）**：实测 YouTube 单连接流会被限速至 ~20 KiB/s，且独立启动 `yt-dlp` 每次均需重跑 player JS 求解。批量下载 YouTube 音视频时采用两阶段管线（单会话 `yt-dlp --skip-download --write-info-json` 共用求解缓存 → `aria2c -x 16 -s 16 -k 1M` 分段并发拉取，详见 `docs/runbook/00-phase0-calibration.md` §一）；`pipeline/acquire.py::fetch_argv()` 侧的 `aria2c` 自动接入记为 `D179` 待实施。

## 背景

ADR-0018 冻结的 6 工具表 + scout-handoff 派工单模式，在实践中暴露结构性矛盾：

1. **升级链的规矩在 ava，工具在 pi**。STANDARD.md 五节立的反爬升级链（静态获取 → `agent_crawl` 无头绕盾 → `agent_browser` 登录态）是 ava 的生产纪律，但两个工具本体都是 pi 环境的设施。ava 立了自己执行不了的规矩，只能把整条链以工单形式外包——每次缺料都要人工搬运工单、开外部会话、等回接，直接吃人时预算。
2. **上网检索、爬取、素材搜集是 ava 的核心业务能力，不是边缘需求**。02 写稿考据、Phase 0 素材扩充、04 排片落空补料，三条主干工序全部依赖它。核心能力外包意味着 ava 的能力闭环断裂。
3. **ADR-0020 的 Electron 路线使矛盾尖锐化**：外包给 pi 的动作不产生 ava 的事件流，桌面端 UI 无从呈现「agent 正在检索/正在绕盾/正在下载」。

Hermes 调研给出可抄的现成范式：toolsets 分组授权（webhook 面只暴露 4 个只读工具）、危险工具独立 approval 门、浏览器工具独立持久化 profile。

## 决策

### 1. 网络工具三级链内化进 ava 仓库，与 STANDARD.md 已立升级链一一对应

| 工具 | 对应升级链 | 职责（单一，禁止瑞士军刀） |
|---|---|---|
| `web_search` | —（探测） | 关键词探测，返回标题/URL/摘要，只读 |
| `web_fetch` | 第一级：静态获取 | 单 URL 静态抓取净文，只读 |
| `crawl` | 第二级：`agent_crawl` | 无头抓取，可开 stealth 绕盾，只读 |
| `browser` | 第三级：`agent_browser` | 登录态/交互式浏览器，**approval 门**，独立持久化 profile |

纪律全部沿用 STANDARD.md 既有条款：逐级升级不跳级、严禁失败静默降级为水百科、browser 严禁直连主力 Chrome Default 配置（独立 profile，防 SingletonLock 与 Keychain 阻断）。

### 2. Scope 分组授权（借 Hermes toolsets 模式）

- **网络工具只对 asset scope 与 creative scope 可见**；pipeline scope（渲染/质检等确定性工序）维持只读本地产物，永不见网络工具。（**2026-10-08 修订（D43 / Spec 17 / ADR-0027），经用户裁决**：本条的「按 scope 可见 / 永不见」已被取代——所有模式开放全部工具，`tools.json` 收为单表、不再按 scope 过滤；出网断言、`_guard_url`、人审卡等与模式无关的护栏全部照旧。）
- `browser` 是全表最重工具：execution 前必须过 approval 门（借 Hermes 审批分层：确定性规则，不引入 guardian LLM），且 profile 路径写死在 config、不接受运行时参数覆盖。
- 出网边界沿用 `assert_egress_boundary`（ADR-0018 §2.5），四个新工具全部纳入同一边界检查；密钥/登录态 cookie 属出网敏感物，沿用 RESTRICTED_EGRESS_PATTERNS 机制。

### 3. 素材获取走既有三层分工，人审闸门原样保留

不新造素材工具，只把 agent 侧接口补齐：

- agent 新增 `acquire_propose`（受控写入 `data/library/incoming/candidates.json`，白名单文件，同 `write_episode_file` 的纪律：双端 resolve 防穿透、atomic_write）；
- **人审闸门不变**：candidates.json 必须人逐条批准后才允许 fetch（版权与带宽风险由人的显式动作承担，acquire-assets skill 已立）；
- fetch/gate/register 走现有 `pipeline.acquire` 白名单命令，不新增 LLM 工具。（**2026-10-09 修订（D59）**：S6-R1 施工时只接了 `fetch`，`gate` / `register` 漏在白名单外，变成人在终端手敲——补接：`gate` 只读免卡、`register` 弹卡。并立为原则：**人批准用审批卡，不用人亲手敲命令**；生产流程里凡要人在终端跑的操作一律收进 `run_pipeline` 白名单（只读免卡、写盘弹卡），停机点（05 / 09）仍归人。见 `2026-10-09-agentic-ops-spec.md`（已清理，历史见 git）。）

### 4. scout 派工单降级为升级通道，不废弃

- 常规检索/抓取/补料由 ava 内部工具闭环完成，不再派工；
- 工单保留用于真正需要外部 agent 的重活（批量采掘、需要 pi 侧重资产环境的任务）；
- 判据：**ava 内部工具链三级全部失败或明确超出能力边界时才允许生成工单**——工单从「唯一通道」变为「诚实失败后的显式升级」，与 STANDARD.md 五节「诚实失败优于凑合交付」一致。

### 5. 依赖与实施顺序

- `web_search`/`web_fetch` 保持零重依赖（stdlib + 既有出网路径）；
- `crawl` 的重依赖（Crawl4AI/Camoufox 级）做成 **uv 可选 extras**，未安装时工具在 schema 层隐藏（不注册进工具表），而不是运行时 import 报错；
- 顺序：`web_search` + `web_fetch` → `crawl` → `browser` →（随 ADR-0020 桌面端）BrowserView 嵌入呈现 browser 工具的可见窗口。

## 不做的事

- 不引入通用插件/MCP 体系；工具表保持静态注册、scope 过滤，数量封顶在 14 个（**2026-09-26 经 ADR-0025 由 ~12 上调**：现役 13 + 预留 1，第 15 个须再立 ADR）。
- 不做自动批量 fetch：下载动作永远先过人审闸门，agent 无批量下载工具。
- 不把 pi 的重资产环境（模型、片源库）复制进 ava——那部分仍是工单存在的理由。
- 不修改 6 个既有工具的语义；本条是纯增量。

## 推翻条件

- 若 `crawl`/`browser` 的依赖使 ava 安装体积或维护成本失控（如 Camoufox 二进制更新频繁断裂），允许将第二、三级重新外置为独立 sidecar 进程，ava 经白名单命令调用——但工具 schema 与 scope 授权层保留在 ava 内，UI 事件流不断裂。
- 若人审闸门在真实生产中证明是瓶颈（积压超过人时预算），允许对**白名单站点 + 已有 `why` 充分性机检**的候选开放限额的自动 fetch，但每次开放必须单独立 ADR。
