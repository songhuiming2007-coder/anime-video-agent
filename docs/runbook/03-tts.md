# Runbook: 03 语音合成（TTS）

产物：`data/episodes/<期号>/03-audio/seg-*.wav` 与 `03-audio/manifest.json`。

## 一、开配前选择与执行
- **本地 vs 云端**：`01-topic.md` 已写 `配音: 本地/云端` 则照办；未写先问人。首次配音后，重配与 apply 一律跟随 `manifest.json` 引擎侧。
- **本地**：先问人再跑 `run_pipeline tts`（整句阈值 `MAX_SYNTH_CHARS = 90`）。
- **云端通用链**：`cloud up` → `cloud push`（自动同步 `voice.json` / `voice.cloud.json` 全部 `ref_audio` 与成对 `icl_anchor_*`）→ `cloud run tts --wait`（启动前自动同步代码与目录骨架）→ `cloud pull`（期目录均自动补位）。
  - 审批边界：`connect/use/up/run/down/clean-frames/relocate-data/lib-captions` 弹卡；`sync-code/push/pull/wait/logs/status/hold/release` 免卡；同会话已批 `cloud up` 的同 `(provider, slot)` 常规 `cloud run` 自动放行。
  - 进度用免卡 `cloud wait`/`cloud logs`（`--raw` 看全量）/`cloud status --task tts`，禁 `bash` `sleep && ssh`。
  - 具体后端手册按激活配置自动注入，切换时可按需读取 [cloud-autodl.md](cloud-autodl.md) 或 [cloud-colab.md](cloud-colab.md)。

## 二、配完不关机与主动释放（AutoDL / Colab 通用）
- 云端 `cloud pull` 后常规保留实例至 03.5 顺听纠错完成：`cloud run ... tts` 发出后顺跑免卡 `cloud hold`（2 小时防看门狗空闲 300s 关机，可续期；撤保持用 `cloud release`），并告知人实例持续计费。
- 满足任一情形立即主动提议 `cloud down`（非默认槽位带 `--slot`）：人说「配音完全没有问题」/「这部分素材全部达标结束」/ 预计较长时间不用 GPU。

## 三、分段多音色（对话期）
- 在 `config/voice.json` 的 `voices` 配置命名音色（必填 `ref_audio`，可选 `ref_text`/成对 `icl_anchor_*`/`cpm`；命名音色不继承顶层 `icl_anchor_*`），稿件段内写 `音色: <名>`（默认音色写 `音色: default`，规则见 `skills/write-script/SHOTLIST.md`）。
- 仅改某段 `音色:` 或单个音色参考时增量重配受影响段；仅改 `停顿:` / `script.turn_gap`（默认 1.08s）时重跑 `tts` 原地无损重垫静音，随后跑 `clips --refit`。

## 四、硬规则
1. **首次全量，后续一律增量**：严禁 `--force` / `--force-all`。纠错走 `corrections.json` → `tts --apply-patch`；文案改动走 `tts --redo 2,4,5`（先列受影响段由人定范围）。
2. **换引擎/改全局基准前必报作废段数**，由人拍板。
3. **句内死寂门禁（D87）**：裁首尾静音后句内连续静音 ≥ 2.0s 判不过并换种子重试（不走 ASR 盲区豁免）。
4. **单期锁**：同时间仅允许一个 `tts` 写锁（`.tts.lock` 与 `.apply_patch.lock` 分离），残留死锁用 `tts --clear-stale-lock`。
