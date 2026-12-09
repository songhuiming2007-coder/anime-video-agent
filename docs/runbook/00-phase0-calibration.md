# Phase 0 标定与曲库整理参考（按需读取 / asset scope）

本文件归档从 `01-topic.md` 拆出的 Phase 0 资产建设与换条件重测规程，单期选题时无需全量载入。

## 一、BGM 曲库整理与响度约束
- **选曲时机**：Phase 0 通过 `pipeline.bgm`（`scan`/`extract`/`register`）建可选曲库；普通期具体选曲待 03 配音后由人耳定并回写 `01-topic.md`（支持 `BGM:` 多首列表 `@N秒` 拼接及老格式 `BGM正文/中段/结尾`）。
- **响度与 cue**：曲目表无实测 `lufs` 一律拒用（归一目标 -26 LUFS）；整轨镜像 + cue 必须先解 cue 再扫库。曲库双份同步：`config/bgm.json` + 番剧笔记。
- **目录分桶（`bgm/<番>/`）**：按 `单曲/`、`专辑/`、`现场/`、`原声带/`、`原曲-<来源>/`、`伴奏/`、`合作-feat/` 分目录（不明归属落 `_未归类/`），完整原始下载（含 BD 附赠 CD）统一放 `bgm/<番>/raw/`，不混入 `raw/<番>/`；每池附 `README.md` 索引，可用 `tools/bgm_albumize.py` 整理。
- **批量抓取两阶段管线（YouTube 官方母带 / 视频）**：批量抓取 YouTube 源时拆成两阶段——① 单会话 `yt-dlp --cookies-from-browser firefox:data/browser-profile-firefox --skip-download --write-info-json -a <urls.txt>`（同进程复用 player JS 求解缓存，避免每曲重跑 ~60s JS 解密；Premium 登录态对音频优先 `-f "141/140/bestaudio[ext=m4a]/bestaudio"` 可直出 258 kbps 原生 `.m4a`）；② 从 `.info.json` 抽出直链与请求头，交由本机 `aria2c -j 5 -x 16 -s 16 -k 1M` 多连接分段拉取（实测可绕开单连接 ~20 KiB/s 服务端限速，单曲提速约 10 倍），落盘后逐条 `ffprobe` 校验时长与码率再走 `pipeline.bgm register`。单条素材抓取的 `aria2c` 自动化改造见 `docs/dev/issues/README.md` `D179`。

## 二、换条件重测清单（开新番 / 换引擎 / 换音色时必经）
标定量换条件必重测，不沿用旧值。测量由 agent 经 `run_pipeline` 跑（`shots calibrate`、`vprobe *`、`tts probe`、`vindex status`），人拍板后由 agent 提议 `calibration set <键路径> <值> --evidence "<实录>"`（弹卡写 config；可写键：`visual.scene_threshold.<番>[/SPxx]`、`visual.ccip_same|ccip_margin|face_expand.<番>`、`script.cpm`、`script.turn_gap`、`scenes.<番>.no_match`、`titles.<歌名>`、`voices.<音色名>.cpm`）。

| 触发事件 | 重测量 | 配置位置 | 方法指针 |
|---|---|---|---|
| 开新番 | `scene_threshold` | `config/project.json` `visual.scene_threshold.<番>` | `_scene_threshold_note`；ADR-0003 |
| 开新番 | `ccip_same` / `ccip_margin` / `face_expand` | `config/project.json` `visual.*.<番>` | 留一法 + 逐角色 `vprobe presence` 抽检（远景小人不计） |
| 开新番（台词通道 ≥5 段） | `PRESENCE_BAND` | `pipeline/clips.py` 常量 | ADR-0004 实测（20 段 × 2 同义改写） |
| 开新番 | 歌词是否混入对白轨 | 人工核验 | 抽看 OP/ED/插曲带 `\fad` 等覆写标签的连续字幕行 |
| 换 TTS 引擎 / 音色 | `cpm`、歌名秒数、读音表条目 | `project.json` `script.cpm`；`voice.json` `titles` / `readings_provenance` | manifest 复算；`tts probe`；按 `readings_provenance` 复测 |
| 换参考音频 / TTS 引擎 | `icl_anchor_audio` / `icl_anchor_text` | `config/voice.json` | 成对同步重制或清空，否则指纹失效重配 |
| 换 embedding 模型 / provider | `PRESENCE_BAND` / 0.45 / `ccip_*` | `clips.py` / `subindex.py` / `project.json` | 重建索引并按新 provider 重标 |

## 三、企划视频素材库（`raw/<池>/`）分桶约定
- **适用范围**：企划/纪录片类 SP 池（如 `Aimer`、`supercell`、`EGOIST`）；常规季番（`S01`/`S02`/`OVA` 子目录）保持原状不动。
- **一级分桶与命名**：按媒介形态与素材角色分为 6 个一级子目录，兜底 `_未归类/`；文件名一律保留 `SPxx-<slug>.<ext>` 主键前缀（`vindex`、`shots` 与文案锚点均按 `SPxx` 主键寻址，不依赖平铺）：
  - `MV/`（官方 MV、官方原曲视频、Special Video）
  - `现场-Live/`（演唱会全场/单曲 Live、直播录像、纪录短片、访谈与幕后映像）
  - `动画-OPED/`（关联动画无字幕 OP/ED、番宣 PV、动画剪辑）
  - `空镜-BRoll/`（实景延时、城市/场馆/录音棚/乐器/氛围视频素材）
  - `静图-盘面扫图/`（专辑/单曲封面、封底、Obi、booklet、官方画册/立绘微动视频）
  - `静图-史料截图/`（新闻照片、官网/访谈/榜单/Wiki 网页截图与技术图示微动视频）
- **入库与批量整理**：新素材经 `acquire register <文件> --pool <池> --bucket <桶名>` 直接落桶（`--bucket` 仅收合法单级目录名；`next_key` 递归扫描 `raw/<池>/` 全树防撞号）。存量平铺池与分桶调整走 `tools/raw_bucketize.py <池> --map <json> [--apply]`，默认预览、`--apply` 时同步更新 `sources.json`（`path` 与 `bucket`）、`shots/<池>_SPxx.json`（`meta.source`）、`incoming/fetched.json`（`file`）、已完结期 `04-clips*.json`（`source`），并刷新 `raw/<池>/README.md` 索引表；无需重跑 `shots build` 或 `vindex`。
