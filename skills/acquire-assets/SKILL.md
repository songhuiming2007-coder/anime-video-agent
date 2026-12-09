---
name: acquire-assets
description: 为素材池检索并扩充素材（Live/MV/扫图/访谈），产出人审用的 candidates.json，再走 fetch → gate → register 入库。用于动漫二创纪录片的 Phase 0 素材搜集，或用户要求「给这个池子找素材/扩充素材池/找 Live 全场」时。
---

# 素材搜集

**判断归 agent，确定性归代码。** 检索与考据由你做，抓取/门禁/登记走 `pipeline/acquire.py`，人审是不可绕过的闸门（禁自动 fetch，禁 `bash` 跑 `curl`/`yt-dlp` 绕开 acquire）。

## 一、候选交接契约（`acquire_propose` → `candidates.json`）
必填字段：`title`（去广告词的可读名）、`url`（http/https 直链或视频页）、`found_on`（发现该候选的已抓页面；本身即出处时填自己）、`type`（`live`/`mv`/`scan`/`interview`，静图一律 `scan`）、`source`（站点 + 检索路径）、`why`（**所补缺口 + 确认依据**，禁空泛夸奖与「可能」）；可选 `expected_dur`（秒数，检剪辑版偏差 >5%）、`segment`（段号）、`also`（备选源 URL 列表）。
- ✅ `「终场 Live 仅入库 19 分钟精华版（SP05），本条为 2 小时全程，补『消散段落』；标题卡与 SP05 帧内一致」`
- ❌ `「高质量 Live，可能有用」`

## 二、衔接顺序（全程经 `run_pipeline`，人只拍板）
1. **检索 → 核对 → 人点名 → 抓取**：
   - `acquire_propose` 只登记并逐条核对、不下载，返回 `review.table` 机器表原样给人（对话不另写表或自补规格）；外部抓登录态页可用 `python -m pipeline.agent.fetch <url> --browser|--chrome --caller <名>`。
   - 不稳的源先 `acquire probe all` 预检；需登录态的域让人用 `browser` 登一次并记入 `web.json` `browser.cookies_for`。
   - 人点名后 `acquire fetch <号>`（仅抓结论为「可下载」项；核不上换出处页重提）。
2. **门禁**：`acquire gate <文件>`，判据表原样给人看。
3. **登记选池（D129）**：gate 无 FAIL 才提议 `acquire register`（gate FAIL 但人坚持收须人批 `--waive "<理由>"`，不得自决）；图片登记自动转 12s 1080p 微动视频（23.976fps / `-an`）。
   - **企划卷**：一律 `--pool <企划名> --bucket <桶名>` 进企划池（单次用图亦然，供跨卷回扣与 2× 复用计数；桶名按 `docs/runbook/00-phase0-calibration.md` §三选 `MV` / `现场-Live` / `动画-OPED` / `空镜-BRoll` / `静图-盘面扫图` / `静图-史料截图`）；
   - **普通期**：`--to-patch <期目录>` 进补丁池，接 `ingest_patch`（只写锚点加 `--anchor-only`）。
4. **番池 SP 入库全链**（让素材可被检索，不止写锚点）：
   1. `shots calibrate <样本>` → 人定阈值 → `calibration set visual.scene_threshold.<池>[/SPnn] <值> --evidence "…"`；
   2. `shots build <文件> --anime <池> --sp <N>`；
   3. 长镜头补刀：单镜头 > 30s 从起点起每 15s 注一刀，列清单获同意后 `shots rebuild --anime <池> --episode SPnn --also-cut MM:SS,…`；
   4. `shots caption-frames <池> SPnn`；
   5. 云端打标（计费先问人，Colab 推荐 **A100**，并发可用 `--slot`）：`cloud up` → `cloud lib-push <池> SPnn …` → `cloud lib-captions <池> SPnn …`（代码漂移先 `cloud sync-code`）→ `cloud status`/`cloud logs` 等完 → `cloud lib-pull <池> SPnn …`（番池不走期级 `cloud push/run/pull`）；
   6. `vindex embed <池>`（本机跑）；
   7. `vindex status --anime <池>` 七项集数对齐即完成。（联系表另走 `shots frames` + `shots gallery <池> SPnn`。）
5. **要重抓**（撤回未登记项）：`acquire forget <候选号或incoming文件路径>`（移入 `incoming/attic/`，不删）。

## 三、渠道与硬核红线
- **Live / MV**：YouTube 官方频道、B 站无台标版、BDRip 特典原盘（前景试听段禁台标/广播录像）；Nyaa/动漫花园别下整包合集。
- **扫图 / 示意图（`scan`）**：找原图（16:9 横图需 ≥ 2208×1242，避免放大被门禁拒）；Wikimedia Commons 换原始文件，SVG 用 PNG 渲染 `…/3840px-<名>.svg.png`（`register` 不收 `.svg`）；CC 授权在 `source` 记作者。
- **专辑/单曲封面**：优先 **Cover Art Archive** → **iTunes Search/Lookup API**（`is1-ssl.mzstatic.com` 3000px）；都缺就如实报缺，**禁抓 `music.apple.com` 网页播放器截图**。
- **网页物证截图**：仅用于不可替代事实证据（发售/榜单/公告/频谱），**乐评长文一律配视频不截图**；必须局部裁剪（`H/W <= 1.35`、`frame_fit >= 0.30`、`peak_magnify <= 1.0`、`expect_text` 过 1080p OCR；栏窄加 `scale` 3/4；命令行 `python -m pipeline.agent.screenshot <url> --selector|--text ... --reason ... --expect-text ... --caller <名>`）。
- **访谈**：必须有音轨，无音轨门禁硬拒；官方付费资源只列清单不下单。
- **反爬升级**：按常驻升级链 `web_fetch` → `crawl` → `browser` → `chrome`，每升一级在 `reason` 写明原因；全失败如实停下，不降级凑合。

> EGOIST 历史快照参考见 [`docs/dev/plans/archive/2026-09-11-egoist-pool-notes.md`](../../docs/dev/plans/archive/2026-09-11-egoist-pool-notes.md)（检索前先以 `vindex status` 与 `sources.json` 核实当前编号）。
