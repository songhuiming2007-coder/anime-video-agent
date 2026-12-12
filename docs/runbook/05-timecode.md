# Runbook: 05 审时间码（停机点 3）

【🛑 强制物理停机点】：整条流水线唯一硬阻断人工闸门；缺 `04-clips.approved.json` 渲染器拒绝启动。

## 执行与审批
1. **生成审看页**：agent 跑 `run_pipeline review`（不带任何选项，期目录自动补位），产出 `04-review.html` 交人审看。若 `review` 末尾输出「动效候选」机器清单（覆盖 `still: true` 长静图/多静图连切段与 `02-asset-requests.json` 待造登记），移交审看页时从中挑 1–3 条顺附一句话动效提案（段号、原因与形式）交人拍板；清单为空或平时不插播。
2. **人工审查要点**：排查「台词对了画面不对」的画外音错配，以及切点是否截断关键动作。
3. **批准封板（仅人可做）**：人在桌面端决策条批准或终端 `/approve 05`（含补丁段时须二次确认，终端加 `--confirm-patch`），产出 `04-clips.approved.json`。agent 不得携带 `--approve` 等选项。

## 普通期在此定 BGM
配音与排片出炉后由人点名曲目与用法，agent 回写 `01-topic.md` 的 `BGM:` 字段；若稿件已含 `## 音乐段`，BGM 只认稿件块（见 `skills/write-script/SKILL.md` §8.3）。人未点名不选曲。
