# 每期作业流程 (WORKFLOW)

产物即状态，落盘于 `data/episodes/<期号>/`。无数据库与外部队列，任意步骤失败修好输入后从断点续跑。

## 一、入口与执行纪律
- **主入口**：桌面端 AVA 或终端 `ava <期号>` / `ava idea` / `ava new <名>`；`/` 快捷键（`/status` `/voice` `/run` 等）毫秒响应且零 token。
- **命令与审批**：流水线命令由 agent 经 `run_pipeline` 发起（有副作用先问人；人明确指令直接执行）。仅云端计费/维护、写 `config/` 四例外（`corrections global`/`calibration set`/`bgm register`/`cloud connect|use`）、越过人工关卡选项、`tickets open`、`assemble`、`facts promote`、草稿单轮写超 3 次、`00-project.md` 机读字段变更与 `bash`/`chrome` 硬危险弹卡。
- **单一事实来源（SSOT）**：解说词、分镜、`## 音乐段` 与音画同源开关只写在 `02-script.md`。
- **Phase 0（每部番一次，不在 01–09）**：素材入库、全季打标与标定重测见 [00-phase0-calibration.md](runbook/00-phase0-calibration.md) 与 [`skills/acquire-assets/SKILL.md`](../skills/acquire-assets/SKILL.md)；云端全季打标前先跑 `cloud relocate-data`。

## 二、四阶段工序与人工停机点（01 – 09）

| 阶段 | 步骤与手册 | agent 命令 | 🛑 人工停机点 / 硬门禁 |
|---|---|---|---|
| **A. 脚本分镜** | [01 选题](runbook/01-topic.md) → [02 写稿](runbook/02-script.md) | `check_script`、`adversarial`（02.8 必跑） | **[02.5 人审改稿](runbook/02.5-human-review.md)**：人精修并批准封板生成 `02-diff.patch`，严禁跳过。 |
| **B. 配音顺听** | [03 语音合成](runbook/03-tts.md) | `tts`（本地或云端）、`corrections add/global` → `tts --apply-patch` | **[03.5 配音顺听](runbook/03.5-voice-check.md)**：桌面端顺听面板或 `/voice` 纠错（`corrections.json` → `--apply-patch`），结论仅来自人耳。 |
| **C. 排片审片** | [04 排片](runbook/04-clips.md) | `clips`、`review`（产出 `04-review.html`） | **[05 审时间码](runbook/05-timecode.md)**：人审片并批准产出 `04-clips.approved.json`（agent 不可 approve）；普通期在此定 BGM。 |
| **D. 渲染发布** | [06 渲染](runbook/06-render.md) → [07 质检](runbook/07-qc.md) → [08 封面标题](runbook/08-cover-title.md) | `render`、`qc`（10 项全绿）、`cover` / `cover_edit` | **[09 人工发布](runbook/09-publish.md)**：人选定稿封面（16:9 / 3:4 / 4:3）与标题，手动上传并在 09 卡登记。 |
| **补料通道** | 不固定步骤（企划常多轮） | `scout` → `acquire_propose` / `make-motion-asset` → `acquire fetch/gate/register` → `ingest_patch` → `clips` | 缺口段带「必审」标进 05，不得绕过审片。 |

> 企划多卷总装见 [10 企划总装](runbook/10-assemble.md) 与 `config/agent/scopes/project.md`；底层排查可将命令等价替换为 `python -m pipeline.<模块> <期>`。

## 三、四大物理红线
1. **配音只有首次是全量**：后续改动一律点名重配（`corrections.json` → `--apply-patch` 或 `--redo`），ava 层拒收 `--force`/`--force-all`。
2. **时间码未经批准绝不渲染**：缺 `04-clips.approved.json` 渲染器立即终止。
3. **标题与封面由人拍板**：agent 只出候选与叠字图，不自行定稿，不自动上传。
4. **素材边界以集数对齐为准**：`vindex status` 七项集数不等时不启动排片与渲染。

> 历史演进与详注归档于 [`docs/dev/postmortems/workflow-history.md`](dev/postmortems/workflow-history.md)。
