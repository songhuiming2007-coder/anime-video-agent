# Runbook: 04 素材检索与排片

产物：`data/episodes/<期号>/04-clips.json`、`04-review.html`。执行：`run_pipeline clips`（期目录自动补位）。

## 一、排片核心规则
1. **三通道互斥**：`锚点:`（时间码直通） / `查询:`（台词向量检索，可选 `人物:` 在场过滤） / `场景:`（VLM 意象检索）。一段只走一通道，禁跨通道比分。
2. **全局贪心分派**：整期同一镜头不重复使用。
3. **落空阶梯**：`查询` → `备选` → `配音原文`，三级皆落空即报错交人，禁塞空镜。

## 二、04.5 期内补料与恢复（全程 agent 跑，有副作用先问人）
局部出现 `short` / `no_source` 或画文不符时：
1. **看缺口**：`run_pipeline scout` 生成 `scout-ticket-patch.md`（不可救段按指引改稿）。
2. **补外部图或造动效**：外部素材按 `skills/acquire-assets/SKILL.md` 走检索 → `acquire_propose` → 人点名 → `acquire fetch` → `acquire gate` → `acquire register <文件> --to-patch <期目录>`（图片自动转 12s 微动）；静态图讲不清或经人批准的动效走 `skills/make-motion-asset/SKILL.md` 落 `patch_assets/*-motion.mp4`。
3. **增量入补丁池**：`run_pipeline ingest_patch`（仅写锚点不需检索加 `--anchor-only`，不打标不碰云端；池名 `<净化期名>-patch`，编号 `SP01–SP999`；需全量检索则不带 `--anchor-only`，云端 VLM 未开机先提议 `cloud up`；损坏重建用 `--reset`，旧池进 `04-patch.attic/`）。
4. **重排与救援**：重跑 `clips` 自动触发 rescue-A（主池落空查补丁池）与 rescue-B（`no_source` 重排、`short` 尾接补丁）。

## 三、补丁锚点改稿闭环
1. 出画廊：`run_pipeline shots gallery --patch <期目录> SPxx`（产物 `04-patch/shots/<池名>_SPxx_gallery.html`），人报编号或时间码。
2. 写锚点：在 `02-script.md` 写无方括号补丁锚点（池名取 `04-patch/pool.json` 的 `pool` 字段），示例：`锚点: EGOIST--patch SP03 1:20`。
3. 校验重排：`check_script` → `clips`。改画面行不改变 `配音：` 哈希，已配音频与 `03-audio/corrections.json` 免 `--apply-patch` 重配。

## 四、04.6 SP 与静态物证规则
- 支持特典集 `SPxx` 与跨番前缀 `[番名] SxxEyy mm:ss` / 多锚点蒙太奇；SP 无字幕索引，**必须走锚点直通**（时长不足尾帧定格 `ok_extended` 上限 8.0s），切片强制 `-an`，质检黑场豁免 1.5s。
- 静态物证须为紧凑横屏清晰局部（~16:9，宽 ≥ 1920px，无空白/广告/弹窗），禁整页缩微图与 `*_切片XofY` 竖条切片；竖照保持 EXIF 转正；乐评/听感优先视频锚点，不用博客文字截图。
