# Runbook: 03 语音合成（TTS）

根据定稿脚本进行增量语音合成，确定各段真实物理时长。

## 执行
agent 先问人，再经 `run_pipeline` 跑 `tts`（期目录自动补上）。云端无头 GPU 实例（ADR-0016）：agent 依次执行 `cloud up` → `cloud push` → `cloud run tts --wait`（或 `cloud run tts` 后接 `cloud wait ava-tts`）→ `cloud pull`，期目录参数均自动补齐为仓库相对路径 `data/episodes/<期>`。审批边界：`connect`、`use`、`up`、`run`、`down`、`clean-frames`、`relocate-data`、`lib-captions` 弹审批卡；`sync-code`、`push`、`pull`、`wait`、`logs`、`status`、`hold`、`release` 免卡；同一 `(provider, slot)` 在本会话已获批 `cloud up` 并开机成功后，常规白名单 `cloud run`（`tts`/`captions`/`probe`，不含 `--force`）自动放行并记入 `_agent/approvals.jsonl`（`channel="cloud_session"`），直到 `cloud down` 成功撤销。`cloud run` 启动前会自动同步代码漂移、补齐远端 `data/` 骨架目录，并在拉起后做短时存活探针，启动即退时直接报出根因。查看进度与日志使用免卡的 `cloud wait`、`cloud logs`（默认过滤 ML 第三方库启动噪音，加 `--raw` 看全量）或 `cloud status --task tts`，不走 `bash` 调 `sleep && ssh` 轮询。`cloud push` 会自动把 `config/voice.json` / `config/voice.cloud.json` 里配置的顶层及 `voices` 表内全部 `ref_audio` 与 `icl_anchor_audio`（位于 `data/` 下）一并同步到远端，换新实例或更换锚点无需手工上传；`icl_anchor_audio` 与 `icl_anchor_text` 必须成对配置（或同为 `null`），改动已生效锚点会使复配指纹失效，`tts probe --ref <音频>` 会自动清空旧锚点。合成阈值已放宽至 `MAX_SYNTH_CHARS = 90` 整句直出（端云对齐，ADR-0006）。跑完不立刻提议 `cloud down`，见下一节「配完不关机」。

## 分段多音色（对话 / 多角色期）
- **配置方式**：在 `config/voice.json` 增加 `voices` 字典（模板见 `config/voice.example.json`），每项必填 `ref_audio`（相对仓库根），可选 `ref_text`、`icl_anchor_audio`/`icl_anchor_text`（须成对）、`lang_code`（默认继承顶层）、`cpm`（该音色实测语速字/分钟，避免慢腔音色沿用快语速全局 `script.cpm` 触发时长门禁误杀）。命名音色**不继承**顶层 `icl_anchor_*`，避免默认音色的声学锚点串入其他说话人。`voice.cloud.json` 经 `_extends` 继承并按名合并 `voices`。
- **稿件标注**：在 `02-script.md` 段落块内写 `音色: <名>`（全角/半角冒号均可；混用顶层默认音色写 `音色: default`），写法与防漏标门禁见 `skills/write-script/SHOTLIST.md`「音色」节。
- **试音与缓存**：模型权重全程只加载一次，各音色的说话人嵌入 / ICL 前缀按名缓存复用；单句试音可用 `python -m pipeline.tts probe "测试文本" --voice <名>`（与 `--ref` 互斥；本地 MLX 较慢，整期配音优先走云端 GPU）。
- **段级增量复用**：`manifest.json` 逐段记录 `voice`、`voice_ref` 与 `pause_after`；改某段 `音色:` 或换 `voices` 中单个音色的干声/锚点时，只重配受影响的段，其余音色的已配段落照常复用。
- **换人停顿与原地重垫**：相邻两段切换说话人时，段尾默认补 `script.turn_gap`（默认 `1.08s`，可在 `config/project.json` 覆盖；同人续说或末段仍用 `script.para_gap = 0.72s`）；稿件段内写了 `停顿: <秒>` 时按显式值覆盖。已合成且记有 `pause_after` 的段在仅调整 `停顿:` 或 `turn_gap` 后，重跑 `tts` 会在原地无损重垫尾静音（不启动 TTS 模型、不改变语音本体），并提示重跑 `clips --refit` 对齐时长。

## 配完不关机与主动释放（AutoDL / Colab 通用）

云端配音跑完、`cloud pull` 拉回音频后，常规先把实例保留到 03.5 顺听纠错全部做完，避免重配时卡被租走、还要重新 connect 和 push。但只要出现以下任一情形，agent 应主动向人申请执行 `cloud down`（AutoDL 与 Colab 均适用，弹卡确认后 Colab 优先调用 `colab stop`（浏览器回退模式调用 `runtime.unassign()`）释放运行时，AutoDL 关闭实例；非默认槽位须带 `--slot <槽位>`）：
- 人明确说「配音完全没有问题」；
- 人明确说「这一部分的素材已经全部达标结束了」；
- agent 判断接下来会有较长时间不会用到 GPU。

`cloud up` 启动的看门狗在远端没有 `ava-` 开头的 tmux 任务、且空闲 300 s 时会自动关机，配音一结束就会触发。所以 `cloud run … tts` 发出后，接着跑 `cloud hold`（不弹卡）：看门狗在 2 小时内不做空闲关机，到期自动释放；顺听还没完就再跑一次 `cloud hold` 续期。告诉人实例在保持期间一直计费，`cloud status` 能看到各槽位剩余时间和已花的钱/CU。人说关时提议 `cloud down`（会顺带撤掉保持）；只想撤掉保持、让实例空闲后自己关，用 `cloud release`。

## 云端双后端与多槽位并发（AutoDL + Google Colab）

除 AutoDL（见下文「用完即弃」）外，`pipeline.cloud` 同时支持 Google Colab 与多槽位并发：
- `colab`（推荐，默认走官方 `google-colab-cli`）：
  - **前置准备（一次性）**：人在终端执行用户级安装 `uv tool install google-colab-cli`（与本机其他项目共用，不写入本仓库 `.venv`），随后运行 `python -m pipeline.cloud connect --provider colab` 完成 OAuth 登录（刷新令牌存入 macOS Keychain，无需自建 GCP 项目；可选加 `--drive-auth` 一次性授权 Google Drive 挂载以复用 Drive 上的 venv 缓存）。
  - **日常运行**：`cloud up --provider colab [--gpu T4|L4|A100]` 直接调用官方 CLI 申请运行时、通过 `pipeline.cloud_colab_cli proxy` 守卫（会话不存在时立即拒绝，不误建计费 VM）与 SSH 多路复用连接实例、自举远端仓库与 `data/` 骨架并启动看门狗，无需打开浏览器点页面，也不依赖 `cloudflared` 隧道；按 Compute Units（CU）计费，`cloud down` 调用 `colab stop` 释放运行时并结算账簿。Colab 上 TTS 配音选 **T4** 即可（`cloud doctor` 常规检查把 T4 `< 24GB` 记为 `INFO`，仅 `--task captions` 报 `WARN`），VLM 视觉打标（`captions` / `lib-captions`）推荐 **A100**。
  - **浏览器回退模式**：若某环境暂无法使用官方 CLI，仍可显式执行 `cloud connect --provider colab --browser-login` + `cloud up --provider colab --boot-mode browser` 走原 [`tools/ava_colab_bootstrap.ipynb`](../../tools/ava_colab_bootstrap.ipynb) + `cloudflared` 隧道路径。
- `colab-drive`（零隧道兜底）：在 Notebook 跑 `MODE = "drive"`，本机 `cloud connect --provider colab-drive --drive-root "<Drive同步目录>/ava_cloud"` 绑定共享队列目录，全流程复用 `push / run / pull / logs / hold / down`。
- 切换与多槽位并发：`cloud use <autodl|colab|colab-drive>`（弹卡）切换默认后端，单条命令也可用 `--provider <后端>` 临时覆盖，三套配置互不覆盖。需要并发跑不同重任务时（如一边配音一边做 VLM 视觉打标），agent 可主动提议加 `--slot <名>`（或 `up`/`connect` 用 `--slot auto` 自动分配 `gpu2..gpu64`、`--recreate` 释放旧会话重建、Colab 用 `--browser-profile` / `--notebook-url` 隔离多账号）：连接与状态按 `data/cloud/sessions/<provider>_<slot>.json` 隔离并带占位防误覆盖保护，未传 `--slot` 默认读 `default` 槽位（仅非默认槽位在跑时，裸 `cloud down` 会提示显式指定 `--slot`）。

## 云端实例用完即弃（D102）

实例绑定一台物理机，关机后那台的卡会被别人租走，所以不再保留固定实例。模型在西北B区的文件存储（`/root/autodl-fs/models`，全区实例开机自动挂载），环境在自定义镜像里（`config/cloud.json` 的 `image`）。

1. 人租机（约 1 分钟）：算力市场选西北B区、驱动支持 CUDA ≥ 12.8、显存够本次任务的机器（VLM 打标 ≥ 24GB；只配音不需要大卡），镜像选「我的镜像」里 `config/cloud.json` 的 `image`。`cloud up` 连不上时会打印这几项。
2. 人把控制台的 SSH 登录指令（`ssh -p 端口 root@主机`）和这台实例的按量单价（元/小时）贴给 agent，agent 提议 `cloud connect "<原文>"`（弹卡）：写连接信息、生成 `data/cloud/ssh_config`、验连通、把 `/root/autodl-tmp/models` 软链到文件存储。
3. `cloud doctor` 看文件存储挂载、软链、显存、模型，以及远端代码与本地是否一致（`[CODE]`；不一致先 `cloud sync-code`，否则 `run` 不开跑）；之后照常 `up --rate <单价>` → `push` → `run` → `pull`，03.5 改完、人说关再 `down`。卡和单价每次都可能不同，账本按人报的单价记；没报就按 `gpu_rates_cny` 参考价或 `hourly_rate_cny` 估算并标出，结算时可用 `down --rate` 补；已经结算完、实例也关了才拿到单价时，照样跑 `down --rate <单价>`，它改写账本最近那一条估算单价，不另记会话。
4. 改过远端环境（装包、升级 torch）后要在控制台重新保存一次镜像，并更新 `config/cloud.json` 的 `image`；不保存的话下一台新实例还是旧环境。

底层排查参考：`python -m pipeline.tts data/episodes/<期号>`；云端 `python -m pipeline.cloud connect|push|run|pull …`。

## 产物与位置
- `data/episodes/<期号>/03-audio/seg-*.wav`（逐段音频）
- `data/episodes/<期号>/03-audio/manifest.json`（各段实际物理时长与回读元数据）

## 开配前先定本地还是云端

`01-topic.md` 写了 `配音: 本地` 或 `配音: 云端` 就照办；没写，agent 先问人，不自己挑。首次配音之后，重配与 apply 一律跟随本期 `manifest.json` 记录的引擎侧（见 03.5「核心纪律」第 3 条），不再问。

## 规则
1. **配音只有首次是全量，后续改动一律增量**：
   - 严禁擅自使用 `--force` 或 `--force-all` 全量重配洗掉已通过音频；
   - 点名重配：录纠错（桌面端顺听面板、终端 `/voice`，或 agent 跑 `corrections add`）→ `tts --apply-patch`；或 agent 跑 `tts --redo 2,4,5`（段号逗号分隔）。重配哪几段先列给人定，人同意再跑。
2. **多音字错音修正**：改读音表，不改稿、不动音色参考干声。三层表（全局 `config/voice.json` 的 `pinyin_injections` / `readings`，期级 `03-audio/corrections.json`）的分工与写法见 `03.5-voice-check.md`。
3. **换引擎/改全局基准必须先报影响范围**：动全局参数前必须告知用户会有多少段作废，由人类拍板。
4. **句内死寂判不合格**（D87）：每个合成单元裁掉首尾静音后，句内连续静音（50 ms 窗 RMS < -45 dB）达到 2.0 s 就判不过，换种子重试，而且不能走 ASR 盲区豁免。拆句段如果在基准种子下必出死寂，会整段统一改用第一遍试出来的替代种子（stderr 有 WARN，`seeds_used` 有记录）；替代种子也不过才报错，提示人去钉种子。
5. **同一期同时只能有一个 tts 在合成**：所有会合成的跑法都要拿 `03-audio/.tts.lock`。第二个进程会直接报「已有一个配音进程在跑」，这时等前一个跑完，进度在 03.5 预览栏看。持锁进程已经不在了（比如作业被强停）的残留锁会被自动接管。这把锁和 `.apply_patch.lock` 是分开的，普通重配期间仍然可以边听边标错。
