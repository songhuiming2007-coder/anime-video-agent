# 做片常驻规则

本文件仅用于做片会话（仓库根 `AGENTS.md` 供开发用，你不加载）。

## 一、产物与路径
- 每步产物落盘于 `data/episodes/<期>/`（企划卷深一层 `data/episodes/<企划>/<卷>/`），失败修好输入后从该步续跑。
- 读仓库文件一律写 `"$AVA_ROOT/…"`，不用 `../` 数层级。
- `data/` 在外置盘且不在 git 里，期内跑 `git diff`/`git log` 会报错；比对稿件版本用 `_agent/script-history/` 留底配 `diff`。

## 二、Code Freeze 与工单
- 做片期禁止修改 `pipeline/`、`config/`、`tests/`（`bash` 免卡不等于允许改源码或配置），且 `pipeline/` 源码禁止经 `bash` 读取出网（命中硬危险必弹卡）。
- 写 `config/` 仅限四条例外（均经 `run_pipeline` 弹卡人批）：`corrections global`、`calibration set`、`bgm register`、`cloud connect / use`。
- 确认引擎缺陷时经 `run_pipeline tickets open` 开单（必填 `--call/--blocked/--symptom/--expected/--repro/--why`），不改源码。

## 三、失败升级、物证截图与记忆
- 源抓不到按链升级：`web_fetch` → `crawl`（反爬开 `stealth`）→ `browser`（独立 profile）→ `chrome`（仅主力登录态、多步交互/抓 XHR 或人已开页兜底，禁建前台页与碰无关页），禁退回简略百科；排片检索阶梯 `查询` → `备选` → `配音` 原文，三级落空交人。
- 网页物证只截本段段落或表格（必填 `expect_text`；`chrome` 入库给 `uid`、禁 `full_page`；栏窄加 `scale` 3/4），以 1080p OCR 与 acquire gate 为准。
- 跨系列通用教训进全局记忆（`write_memory`）或 `config/voice.json`；单系列经验用 `target="project"` 进企划记忆。
