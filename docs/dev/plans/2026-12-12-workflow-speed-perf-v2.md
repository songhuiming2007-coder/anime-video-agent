# 工作流速度与交互响应二期提速计划（Perf v2）

> 状态：**P1–P6 已施工·机检通过（待真机验收）**

## 1. 目标与对应 issue / 相关 ADR

- **目标**：继 `3d4ddff`（核心渲染/质检/封面 2.6–3.0× 提速）与 `448c027`（Agent 链路/并发/流式提速）之后，消除当前仓库剩余 **6 处高体感、未优化的串行或冷启动瓶颈**，在不降低任何门禁精度、不改变产物真源协议、不引入 NLE/DB/Web 框架的前提下，显著压缩**微调重渲、审片刷页、桌面端高频交互、本地 03.5 顺听修音、合集总装与 Phase 0 新番入库**的真实等待时间。
- **对应 issue**：新增独立性能演进计划（施工/审查若检出存量缺陷再按 `pipeline.tickets` 流程建单）。
- **相关 ADR / 依据**：
  - [ADR-0001：用 ffmpeg 替代剪映](../adr/0001-ffmpeg-instead-of-jianying.md)（渲染、审看页、合集总装与切镜全部直走 ffmpeg 确定性管线）
  - [ADR-0002：本地 IndexTTS 配音](../adr/0002-tts-local-indextts.md) 与 [ADR-0017：v2 配音引擎选型](../adr/0017-tts-engine-selection-v2.md)（本地 MLX 权重冷加载占 03.5 迭代大头）
  - [ADR-0016：本地渲染与云端推理分工](../adr/0016-render-local-inference-cloud.md)（本地 Apple Silicon 硬件编解码与多核利用）
  - [ADR-0019：期级覆盖与纠错生命周期](../adr/0019-episode-overlay-and-corrections-lifecycle.md)（03.5 增量补丁迭代与锁纪律）
  - [ADR-0020：事件化 Harness 与 Electron 桌面端](../adr/0020-harness-eventization-and-electron-desktop.md)（只读镜子 + host 隔离 + TG 静态守卫）

### 模块总览与并行关系

```text
P1  render.py 切片内容寻址缓存 + 普通期音频并行   ← 微调重渲提速 5–10×（最高 ROI）
P2  review.py 审看页同源合批抽帧                  ← 05 审片刷页提速 4–6×（独立无依赖）
P3  desktop host 常驻只读 Python Query Worker     ← 切期/刷新/顺听延迟 20–50×（独立无依赖）
P4  tts.py 本地 03.5 短保活推理守护进程            ← 连续修音重配提速 3–5×（独立无依赖）
P5  assemble.py 合集总装编码提速 + 多卷并发        ← 长合集总装提速 ~3×（独立无依赖）
P6  ingest.py + shots.py Phase 0 按集限流并发      ← 24 集新番入库提速 ~3×（独立无依赖）
```

6 个模块代码改动面高度正交，可按 `P1 → P2 → P3 → P4 → P5 → P6` 顺序推进，也可将文件完全不相交的模块放独立工作树并行推进（每项严格走「施工 session → 对抗审查 session」双闭环）。

---

## 2. 前置条件

1. **基线绿灯**：每个施工 session 开工前必须跑对应基线验证（Python 侧 `uv run pytest -q tests/test_<模块>.py tests/test_static.py tests/test_repo_guards.py`；桌面端 `cd desktop && npm run typecheck && npm run test`），基线不绿不开工。
2. **环境与盘**：macOS Apple Silicon + 带 `libass` / `h264_videotoolbox` / `aac_at` 的 `ffmpeg` 与 `ffprobe`。单元测试严禁依赖外置盘 `data/` 或 mock ffmpeg/模型（I/O 边界只允许注入确定性观测值或使用微型合成夹具，遵循 `AGENTS.md` §三）。
3. **跨平台兜底**：所有硬件加速（`h264_videotoolbox` / `-hwaccel videotoolbox`）与本地保活机制必须带自动能力探测和无痛回退，确保 Linux/Windows CI 与无头环境行为 100% 一致。

---

## 3. 分模块改动清单（文件 + 符号/原文锚点）

> 严格按 `docs/dev/plans/README.md` 约定：只写文件与符号/原文锚点，不写死行号。

### P1：`render.py` 切片内容寻址缓存 + 普通期音频并行

- **目标**：消除后期微调（改 1–2 个镜头、补配几段音、调字幕/BGM）时全量重切 60–120 个视频切片的浪费，同时让普通期（`music_plan is None`）在切视频期间后台并行准备音频。
- **改动清单**：

| 文件 | 改动锚点与内容 |
|---|---|
| `pipeline/render.py` | 1. 新增纯函数 `_clip_cache_key(...)`：基于**完整输入指纹**计算稳定短哈希——必须涵盖规范化源片路径 + 源片 `(size, mtime_ns)`、`start`、`frames`、`slow`、`want`/`ext`、规范化后的 `video_spec`（分辨率/色彩/扫描/HDR）、`pillarbox_mode`、`FPS`、`W`/`H`、`CUT_CRF`、`CUT_PRESET` 以及渲染切片逻辑版本常量 `CLIP_CACHE_VERSION`；**任何一项变化都必须命中新键（绝不复用脏切片）**。<br>2. 在 `run()`（锚点：`with ThreadPoolExecutor(max_workers=workers) as pool:`）引入 `05-work/clip_cache/` 目录（仅在 `force=False` 时启用复用；`force=True` 强制重切并刷新缓存；单切片命中前必须复核缓存文件存在且经 `_probe_cut_result` 确认帧数与时长仍严丝合缝，坏文件静默丢弃重切）。写入采用同目录 `.tmp.mp4` + `os.replace` 原子落盘防中断留半截。<br>3. `video.mp4` 整轨快捷复用：当本次所有片段 + 定格段 100% 命中且拼接清单指纹与已有 `video.mp4` 一致时，允许复核后直接跳过视频拼接阶段（仍跑完整音画时长对齐守卫与最终合成）。<br>4. 缓存自清理：本次渲染完成后清理 `05-work/clip_cache/` 中未在本期引用且超过上限（按 mtime 留最近使用）的孤儿缓存，防止多轮迭代撑爆磁盘；`keep=False` 仍保留 `clip_cache/` 或提供明确清理开关（默认随期留存，受上限约束）。<br>5. 普通期音频并行（锚点：`if music_plan is not None:` / `audio_pool = ThreadPoolExecutor(max_workers=1)`）：解除 `music_plan is not None` 限制，当待切新片段数量 `>= AUDIO_PARALLEL_MIN_CUTS` 时，普通期同样在后台单线程预跑 `_prepare_audio` 与切片重叠执行；视频切错立即置 `audio_cancel` 取消并传播原异常，不掩盖错误。 |
| `tests/test_render.py` | 补纯函数单测：缓存键对每一维敏感度（改 `mtime_ns` / `start` / `frames` / `slow` / `pillarbox_mode` / `video_spec` / `CUT_CRF` / `CLIP_CACHE_VERSION` 必出不同键）、命中校验拦截坏帧数/空文件、原子写入防残留、`--force` 旁路、普通期音频并行与异常取消传播。 |

---

### P2：`review.py` 审看页同源合批抽帧

- **目标**：复刻 `cover.py` 在 `3d4ddff` 中的同源合批顺序解码思路，消除 `review.py` 每片段启 3 次独立 `ffmpeg`（一期 100 片段 = 300 次冷启与重复解封装）的开销，将审看页生成压缩 4–6×，且保持缩略图命名契约与画质一致。
- **改动清单**：

| 文件 | 改动锚点与内容 |
|---|---|
| `pipeline/review.py` | 1. `_frames` 与 `build`（锚点：`with ThreadPoolExecutor(max_workers=6) as pool:`）：保留 `_thumb_path` 文件名与源片指纹（`source_fp`）缓存契约不变，已存在的缩略图 0 开销跳过。<br>2. 新增纯函数 `_plan_thumb_batches(...)`：收集所有缺失的 `(source_str, t, dest_path)` 抽帧任务，按规范化 `source_str` 分组并按时间 `t` 升序排列；**同一源片内相邻点间隔 `<= REVIEW_BATCH_GAP_S`（且单批跨度 `<= REVIEW_BATCH_MAX_SPAN_S`）的合并为一次连续顺序解码批次**（同片段的进/中/出 3 帧只要片段不超长天然合为 1 次 `ffmpeg` 进程），跨度过大时仍按独立 `-ss` 切批，避免为了抽 2 帧去空解码几分钟视频。<br>3. 新增 `_extract_thumb_batch(...)`：批量顺序解码优先用单次 `ffmpeg` 多输出或受控 `select` 滤镜按准确时间戳落盘（带与 `cover.py` 同款原子临时目录 + 改名落盘、无漂移校验、失败单点回退 `_grab_single` 不静默丢帧），外层按批走 `ThreadPoolExecutor(max_workers=REVIEW_WORKERS)` 并发。<br>4. 保持 `recheck.py` 等外部直接调 `review._frames` 的调用方 100% 向后兼容（`_frames` 内部同样走单片段 3 帧合批逻辑）。 |
| `tests/test_review.py` | 补纯函数单测：分批规划边界（同源近邻合批、超 `REVIEW_BATCH_GAP_S` 拆批、跨源不混批、已存在缓存跳过）、无源片/越界防御、命令构建纯函数断言、合批失败安全回退单点不丢帧。 |

---

### P3：桌面端 `host` 常驻只读 Python Query Worker

- **目标**：消除桌面端高频只读查询（`STATUS`、`VOICE_INFO`、`AUTH_STATUS`、`PROBE_MODEL_LIST`、`PROJECT_META`、`SCRIPT_STAT`）每次冷启 Python 解释器的 300–600ms 延迟，将交互响应压到 10–30ms；严守只读/写隔离与全部 `desktop/tests/static/guards.test.ts`（TG-1–16）红线。
- **改动清单**：

| 文件 | 改动锚点与内容 |
|---|---|
| `pipeline/agent/query_worker.py`（新增） | 极简只读 JSONL 守护入口（`python -m pipeline.agent.query_worker`）：逐行读 stdin `{"id": ..., "op": ..., "args": {...}}`，只派发**白名单内纯只读操作**（`STATUS` / `VOICE_INFO` / `AUTH_STATUS` / `PROBE_MODEL_LIST` / `PROJECT_META` / `SCRIPT_STAT`，直接复调既有纯 Python 模块函数，不重写任何业务逻辑），捕获 stdout/异常封回单行 JSON `{"id": ..., "ok": ..., "stdout": ..., "stderr": ..., "returncode": ...}` 并 `flush`；**严禁包含任何写操作**，stdin EOF 即干净退出，单条输出超字节上限截断并报 `stdoutOverflow`（与 `spawner.ts` 同口径）。 |
| `desktop/src/host/spawner.ts` | 1. 保持全仓 `node:child_process` 唯一落点（TG-3），新增 `spawnQueryWorker(repoRoot)` 及内部常驻池管理（按 `repoRoot` 懒启动 1 个只读 worker，切仓/关停时主动销毁，异常退出或单请求超时立刻 kill 并**自动透明降级回一次性 `runCore` 冷启**，保证零回归、零卡死）。<br>2. 在 `runCore` 对白名单只读模板（`STATUS` / `VOICE_INFO` / `AUTH_STATUS` / `PROBE_MODEL_LIST` / `PROJECT_META` / `SCRIPT_STAT`）优先走常驻 worker 派发；**关键兼容**：继续调用 `recordSpawn(...)` 记录逻辑调用（或同步对齐 `e2e/stopPoint.spec.ts` 对 `spawnNames(L, "VOICE_INFO")` 等既有契约），且在测试桩拦截（`__avaTestKeychainExec` 等）或自定义 env 生效时自动绕过/透传环境，不破坏任何既有单测与 E2E。<br>3. 所有写类模板（`APPROVAL_DECIDE`、`SAVE_SCRIPT`、`SEAL_SCRIPT`、`VOICE_ADD`、`VOICE_APPLY_PATCH`、`COVER_IMPORT`、`AUTH_COMPLETE` 等）**一律不经过常驻 worker**，继续走独立短命子进程。 |
| `desktop/src/host/service.ts` | 在 `stop()` 与仓库热切（`switchRepo`）时显式关闭旧 `repoRoot` 的常驻 query worker，确保切仓与退出零孤儿进程。 |
| `tests/test_query_worker.py` + `desktop/tests/host/queryWorker.test.ts` | Python 侧测白名单拒收未知/写操作、EOF 干净退出、单条异常不崩进程、大输出溢出标记；TS 侧测并发多请求乱序回包按 `id` 精准匹配、worker 崩溃自动回退冷启、切仓销毁旧 worker、超时清理及 TG-1–16 静态守卫全绿。 |

---

### P4：`tts.py` 本地 03.5 短保活推理守护进程

- **目标**：消除本地配音在 03.5 顺听修音期间每次点「只重配这 1–2 段」都要冷加载 15–30 秒本地 MLX 权重的等待，让连续修音迭代直接 5–8 秒出声；空闲超时自动退出释放全部统一内存。
- **改动清单**：

| 文件 | 改动锚点与内容 |
|---|---|
| `pipeline/tts.py` | 1. 新增纯函数与轻量 Unix Domain Socket 守护模块（或同目录 `pipeline/tts_daemon.py` 由 `tts.py` 调度）：仅针对本地推理引擎（如 MLX IndexTTS / Qwen3 MLX，云端引擎不触发），通过受控本地 socket（路径放 `/tmp/ava-tts-<uid>-<repo_hash>.sock`，权限 `0600`）常驻已加载的模型对象（按 `(engine, resolved_model_dir, ref_audio_fp)` 缓存；模型或参考音变了自动切换并卸载旧权重，绝不双倍占内存）。<br>2. **空闲自动退休**：默认空闲 `TTS_DAEMON_IDLE_S`（300 秒 / 5 分钟，支持 `config/project.json` 的 `voice.daemon_idle_s` 覆盖，设 `0` 可显式关闭守护走直跑）无请求后自动退出并清理 socket/pid 文件。<br>3. **零改动上层协议**：`tts.py` 的 `run()` / `--apply-patch` / `--redo` 入口与现行 `_synth_lock`、种子口径（`SYNTH_LOGIC_VERSION`）、`manifest.json` 落盘与 ASR 回读完全保持不变——守护进程只替代「冷加载模型 + 调 `_synthesize_mlx` 产出单句 wav」，客户端连不上或守护异常退出时**诚实打印降级提示并自动回退本地直跑**，绝不让配音链路变脆。<br>4. 必须遵守 `paths` 先导守卫（`test_repo_guards.py`）与显式 CLI 控制命令（`--daemon-status` / `--daemon-stop`），且严禁绕过现有读音/种子失效校验。 |
| `tests/test_tts.py`（或新增 `tests/test_tts_daemon.py`） | 纯函数与轻量协议测试：socket 路径 UID 隔离与权限 `0600`、缓存键变化（换模型/换参考音）触发重载、空闲超时计算、客户端连接失败回退直跑逻辑、`--daemon-stop` 清理、HF 导入顺序守卫。 |

---

### P5：`assemble.py` 合集总装编码提速 + 多卷并发

- **目标**：解决多卷/三部曲合集总装全部写死 `libx264 -preset medium` 且逐卷串行、末段单线程软解自证导致耗时过长的问题，在不破坏「流拷贝参数签名一致」硬约束的前提下提速约 3×。
- **改动清单**：

| 文件 | 改动锚点与内容 |
|---|---|
| `pipeline/assemble.py` | 1. 编码参数对齐基线（锚点：`TRIM_VIDEO_ARGS = ("-c:v", "libx264", "-preset", "medium", "-crf", "18")`）：新增纯函数 `_part_video_enc_args(base, ...)`，在保证输出 `codec_name / profile / pix_fmt / r_frame_rate / width / height` 与 `pl.parts[0].final` 的 `signature(base_streams)` 严格一致（否则后续参数一致性自检会硬拦）的前提下：<br>   - macOS 且 `base` 为 H.264 + `yuv420p` 且 `_videotoolbox_available()` 通过（并复用 `render.py` 同源探测与 `aac_at` 能力探测）时，可选走 `h264_videotoolbox`（或软件编码默认由 `medium` 提速到 `faster`，与 `render.py` 保持同口径，支持配置覆写）。<br>   - 显式验证过场卡 / 截尾 / 切除 / 重绘顶栏产物经过 `signature()` 与首卷 100% 匹配，避免流拷贝拼接出现 VUI/profile/level 错配。<br>2. 多卷并行构建（锚点：`for i, p in enumerate(pl.parts, 1):`）：将各卷独立的过场卡生成、截尾/切除/顶栏重绘组装为有序任务表，经 `ThreadPoolExecutor(max_workers=ASSEMBLE_WORKERS)` 并发执行（硬件编码时自动收窄至 `ASSEMBLE_VT_WORKERS` 防 Apple Silicon 单媒体引擎争抢降速，遵循 `render.py` 实测教训），完成后按原卷序组装 `assembly` 列表，**任何单卷失败立刻终止并清理临时文件**。<br>3. 全片自证解码（锚点：`dec = runner(["ffmpeg", "-v", "error", "-i", str(tmp), "-f", "null", "-"])`）：保留「全片逐帧解码零报错」的真自证语义不变，允许在探测通过时加 `-hwaccel videotoolbox`（失败则自动回退软解复跑一次再定罪，确保不因硬件解码兼容问题误报失败）。 |
| `tests/test_assemble.py` | 补纯函数单测：编码参数选择与回退、软件 preset / VT 并发度选择、多卷并发保序组装、单卷失败异常传播与清理、自证硬解回退软解路径。 |

---

### P6：`ingest.py` + `shots.py` Phase 0 新番入库按集限流并发

- **目标**：消除 12–24 集新番入库时 `ingest.phase0` 与 `shots` 批量扫描逐集单线程串行的瓶颈，压榨 Apple Silicon 多核与外置 SSD 顺序读带宽，同时保留实时逐集进度输出、fail-fast 信号与严格确定性产物。
- **改动清单**：

| 文件 | 改动锚点与内容 |
|---|---|
| `pipeline/ingest.py` | 1. `phase0`（锚点：`for video in sorted(videos):`）：新增 `--workers` 参数（默认 `INGEST_WORKERS`），将每集独立的「片源完整性验证 + 字幕定位 + 字幕抽取/音轨轴核验 + 规格探测 + 字幕建索引」封装为单集 worker，按 `ThreadPoolExecutor(max_workers=workers)` 并发执行。<br>2. **共享写点线程安全**：`sources.json` 注册表写入与控制台 `say(...)` 必须收口到主线程（或受单锁保护 + 原子落盘），绝不让多线程并发读写 `sources.json` 互相覆盖；控制台输出每完成一集即 `flush=True` 打印真实状态，不攒到最后。<br>3. 若某集走本地 Whisper ASR（吃满 Apple Silicon GPU/Neural Engine），对 Whisper 调用加单槽信号量 `asr_sem = threading.Semaphore(1)`，让其他集的 `ffmpeg` 解封装/字幕提取仍并行推进而不抢 GPU 导致 OOM 或降速。 |
| `pipeline/shots.py` | 1. 批量建镜头表 / 批量抽帧入口：支持 `--workers`（默认 `SHOTS_SCAN_WORKERS`）按集并发跑 `ffmpeg-scdet`（每路 `ffmpeg` 显式带 `-threads SHOTS_SCAN_THREADS` 避免 4 路全核互抢；若启用 `transnetv2` 走神经网络推理则自动串行或限 1 路 GPU 推理 + 后台解码）。<br>2. 保持单集输出 JSON 原子落盘与旧有 CLI 默认调用方式 100% 兼容。 |
| `tests/test_ingest.py` + `tests/test_shots.py` | 补纯函数与并发安全单测：多集并发写入 `sources.json` 无丢项且顺序确定、单集失败不破坏其余集产物并准确累计 `bad` 计数、`workers=1` 与 `workers>1` 产物字节/结构一致、`scdet` 线程上限参数与 `transnetv2` 自动限流断言。 |

---

## 4. 新常量与新判据的取值理由

| 常量 / 判据 | 建议值 | 依据（拒绝拍脑袋） |
|---|---|---|
| `CLIP_CACHE_VERSION` (`render.py`) | `"1"` | 显式逻辑版本号（同 `SYNTH_LOGIC_VERSION` 思路）：将来修改切片滤镜拓扑或缩放算法时递增即可整批安全失效，不靠猜 |
| `CLIP_CACHE_MAX_FILES` (`render.py`) | `240` | 单期常见 60–120 切片，留 2× 余量允许同一期来回对比两版排片而不过早驱逐，同时封顶单期磁盘占用 |
| `AUDIO_PARALLEL_MIN_CUTS` (`render.py`) | `4` | 少于 4 个新切片时视频总耗时 <3s，起后台线程与取消同步收益低于复杂度；≥4 切片时音频准备（8–25s）可完全藏进切片时间里 |
| `REVIEW_BATCH_GAP_S` / `REVIEW_BATCH_MAX_SPAN_S` (`review.py`) | `12.0` s / `45.0` s | 单次 `ffmpeg` 冷启 + MKV 解封装寻帧约 80–150ms；1080p H.264 顺序解 12 秒约耗时 ~60–100ms，间距 ≤12s 顺序解比重启一次进程更快且天然覆盖单片段 3 帧（常规片段 3–10s）；超过 45s 切新批防拖长单批尾延迟 |
| `REVIEW_WORKERS` (`review.py`) | `6` | 沿用 `review.py` 现有实测并发度（`ThreadPoolExecutor(max_workers=6)`），避免盲目扩并发打爆外置盘随机读 |
| `QUERY_WORKER_TIMEOUT_MS` (`spawner.ts`) | 沿用 `SPAWN_TIMEOUT_SHORT_MS` / `SPAWN_TIMEOUT_ACK_MS` | 与原有冷启模板逐一对齐，绝不放宽或收紧既有超时语义 |
| `TTS_DAEMON_IDLE_S` (`tts.py`) | `300` s（5 分钟） | 03.5 顺听连续听 5–10 段约 1–3 分钟，5 分钟足够覆盖整轮修音而不中断；人去干别的事 5 分钟后自动释放 GB 级统一内存 |
| `ASSEMBLE_VT_WORKERS` / `ASSEMBLE_SW_WORKERS` (`assemble.py`) | `2` / `min(4, cpu//2)` | `render.py` 实测（`3d4ddff`）证明 Apple Silicon 并发 6 路 VT 争抢单媒体引擎反慢 22%，限 2 路 VT 既吃满双编码通道（M Pro/Max）又避开排队抖动 |
| `INGEST_WORKERS` / `SHOTS_SCAN_WORKERS` / `SHOTS_SCAN_THREADS` | `4` / `3` / `2` | 外置 T7 SSD 顺序读 ~1 GB/s 可轻松喂饱 3–4 路 1080p 蓝光流（每路 ~3–8 MB/s），每路 `scdet` 限 2 线程总计 6 线程，留足系统与桌面交互核余量 |

---

## 5. 测试要求

1. **纯函数与真实观测优先**：所有缓存键、分批规划、参数构造、协议解析、并发合并逻辑必须抽成纯函数测试；绝不 mock `ffmpeg` 或推理模型（I/O 边界只允许用微型合法夹具或注入观测回调）。
2. **先跑通再写断言 + 变异检验**：每个模块写完单测后必须执行变异验证（带 `PYTHONDONTWRITEBYTECODE=1` 并清理 `__pycache__`）：至少对 2 处核心守卫做反向变异（例如：去掉缓存键里的 `mtime_ns`、去掉只读白名单校验、去掉硬件回退分支、去掉 `sources.json` 写锁），确认对应测试立刻变红，再精确恢复。
3. **不回退全部机械守卫**：Python 侧必过 `tests/test_static.py`、`tests/test_repo_guards.py`、`tests/test_docs_invariants.py`；桌面端必过 `desktop/tests/static/guards.test.ts` 与 `visual.test.ts`。

---

## 6. 验证命令

```bash
# Python 模块级定向回归（每个施工/审查 session 必跑）
PYTHONDONTWRITEBYTECODE=1 uv run pytest -q tests/test_render.py tests/test_static.py tests/test_repo_guards.py      # P1
PYTHONDONTWRITEBYTECODE=1 uv run pytest -q tests/test_review.py tests/test_static.py tests/test_repo_guards.py      # P2
PYTHONDONTWRITEBYTECODE=1 uv run pytest -q tests/test_query_worker.py tests/test_static.py tests/test_repo_guards.py # P3 (Python)
cd desktop && npm run typecheck && npm run test && npx playwright test e2e/stopPoint.spec.ts e2e/layout.spec.ts      # P3 (Desktop)
PYTHONDONTWRITEBYTECODE=1 uv run pytest -q tests/test_tts*.py tests/test_static.py tests/test_repo_guards.py        # P4
PYTHONDONTWRITEBYTECODE=1 uv run pytest -q tests/test_assemble.py tests/test_static.py tests/test_repo_guards.py    # P5
PYTHONDONTWRITEBYTECODE=1 uv run pytest -q tests/test_ingest.py tests/test_shots.py tests/test_static.py tests/test_repo_guards.py # P6

# 全部 6 项合入后的全量回归
uv run pytest -q
cd desktop && npm run typecheck && npm run test
```

---

## 7. 明确不做的事（范围闸门）

- **不引入外部框架**：不引 Celery / Ray / Redis / SQLite / FastAPI / Flask 等编排、数据库或 Web 服务框架（`test_repo_guards.py` 强制拦）。
- **不放宽任何质检与对齐门禁**：不降低 `qc.py`、`render.py` 切后帧数/时长校验、`assemble.py` 签名自检与全片解码自证、`ingest.py` 全片完整性解封装校验的标准。
- **不扩大常驻进程权限**：P3 桌面端 query worker 严禁承接任何写操作；P4 本地 TTS 守护进程绝不常驻不退（必须空闲自动释放）且不改动云端 TTS 路径。
- **不触碰真实 `data/` 目录**：所有自动化测试不得对真实外置盘 `data/` 写入或污染。

---

## 8. 完成判定

### 机检与代码闭环（由施工 / 审查 session 逐项勾选）
- [x] **P1 施工 + 审查**：`render.py` 切片内容寻址缓存 + 普通期音频并行落仓，定向单测与变异检验全绿
- [x] **P2 施工 + 审查**：`review.py` 同源合批抽帧落仓，定向单测与变异检验全绿（`4b9b691`、`3ddc891`，二轮红队复审 PASS）
- [x] **P3 施工 + 审查**：`desktop` 只读 Python Query Worker 落仓，Python + Desktop 单测 / TG 守卫 / E2E 全绿（`b0d09b5`、`d9642f2`，二轮红队复审 PASS）
- [x] **P4 施工 + 审查**：`tts.py` 本地短保活守护进程落仓，定向单测与变异检验全绿（`b7e242b`、`24c7dd8`，二轮红队复审 PASS）
- [x] **P5 施工 + 审查**：`assemble.py` 编码提速 + 多卷并发落仓，定向单测与变异检验全绿（`1c9571c`、`6b3c630`，二轮红队复审 PASS）
- [x] **P6 施工 + 审查**：`ingest.py` + `shots.py` Phase 0 按集并发落仓，定向单测与变异检验全绿（`9b1de71`、`ec822e9`，二轮红队复审 PASS）
- [x] 全量回归：`uv run pytest -q`（4813 passed）与 `cd desktop && npm run typecheck && npm run test`（56 files / 793 passed）全部通过

### 真机验收（由人实测并勾选，agent 不得代勾）
- [ ] **真实任务 1（P1 + P2）**：在真实期上微调 1 个片段重跑 `review` 与 `render`，核对审看页刷新 ≤5s、微调重渲显著提速且 `qc` 全绿
- [ ] **真实任务 2（P3）**：重新打包安装 `/Applications/AVA.app` 后切期/开 03.5 顺听面板/点刷新，确认响应无明显卡顿、切仓与退出无残留 Python 进程
- [ ] **真实任务 3（P4）**：在真实期 03.5 连续两轮修改读音点「只重配这 N 段」，确认第二轮免冷加载权重、空闲超时后进程自动退出释放内存
- [ ] **真实任务 4（P5 + P6）**：在真实合集总装与多集新番入库中验证耗时缩短且产物完整性与原路径等价
