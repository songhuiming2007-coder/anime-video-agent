# 动效素材体系 v3：电影级 2.5D 光学底座、物理通道拆解与主动高光选点施工图

日期：2026-11-30
状态：**PR-3A / 3B / 3C 均已施工·两轮独立红队复审全部收口（累计变异 26/26 KILLED、双后端 Chromium 探针与全量回归通过），待真实一期制作验收**
关联：[动效素材体系升级 v2](2026-11-26-motion-asset-v2-spec.md)、ADR-0010、ADR-0022、D84、D92、D101

---

## 一、目标与问题定位

v2（2026-11-26）已经打通了动效的上下文衔接（`--context` / `--splice`）与 WebGL2 确定性渲染通道，但在真实产出对照与 2026-11-30 三形态原型实测中，暴露出工程底座与流程定位两层瓶颈：

1. **流程定位偏窄（只当成“缺图兜底”）**：现有 `skills/write-script/SKILL.md` §8.5、`docs/runbook/04-clips.md` 与 `config/agent/scopes/` 仅把动效定义成「原片和静图都讲不清原理/数据时才用的补丁」。实际在两类高频高价值场景中效果最明显——**核心静态物证的物理化陈列**（替代扁平 `-still.mp4`）与**强语义/情绪断层的上下文光学焊缝**（复用前后真实原片首尾帧）——目前没有引导 AVA 主动发现并向人提案。
2. **渲染底座缺真实纹理输入与电影光学链路**：`tools/motion_render.py` 尚不支持本地离线图像注入（`--asset`）、180° 快门运动模糊（`--shutter-samples`）与 Apple Silicon 硬件 Metal 加速（`--gpu`）；`tools/motion/gl.js` 只有基础上下文与矩阵，缺少风格中立的 HDR 物理 Bloom / ACES Filmic 色调映射 / 3D 倒角展板等光学原语；`--context` 未导出无水印原帧，导致跨镜光学转场仍需手工抽帧。
3. **2.5D 视差缺物理通道拆解**：直接对单张原图做深度 UV 位移会产生明显的边缘拉丝；要实现零拉丝的 2.5D 视差推进与跨镜焊缝，需要把静态帧拆出精细前景抠图（`fg.png`）、背景补全底图（`bg_clean.png`）与可选深度/法线图。

本方案分三批施工（PR-3A / PR-3B / PR-3C），**不动 `pipeline/` 既有渲染、排片与质检代码，不新增 `pyproject.toml` 第三方依赖**。

---

## 二、前置条件与 2026-11-30 原型实测证据（S7：先验后写）

### 环境与基线
- 仓库基线：v2 已落盘（`tools/motion_render.py`、`tools/motion/{runtime,gl}.js`、`tests/test_motion_render.py`）；
- `.venv` 已有 `torch 2.13.0`（Apple M4 MPS 可用）、`transformers`、`onnxruntime`、`pillow`、`numpy`、`scipy`、`playwright`，无 `torchvision`；
- 外置数据盘 `data/` 可达（模型缓存位于 `data/models/hub/`）；纯函数测试与三平台 CI 不依赖数据盘、Playwright 或模型权重。

### 2026-11-30 三形态真实素材原型实测记录
在会话 scratch 目录（零污染仓库）对三组真实期素材完成了端到端验证与人审：

1. **零新增依赖的本机 2.5D 物理通道拆解**（1080p 原片帧，Apple M4）：
   - `depth-anything/Depth-Anything-V2-Base-hf`（绕开 `AutoImageProcessor` 避免依赖 `torchvision`，纯 PIL+numpy `924×518` 前处理，MPS 推理）：**0.71–0.89 s / 帧**；
   - `onnx-community/BiRefNet_lite-ONNX`（`onnxruntime` CPUExecutionProvider）：**6.76–8.06 s / 帧**，发丝与人物轮廓完整；
   - `Carve/LaMa-ONNX`（`onnxruntime` CPUExecutionProvider，前景遮罩膨胀 16px + 羽化混合）：**1.82–2.25 s / 帧**，《你的名字》彗星极光与东京站站台背景均无拉丝干净补回。
2. **Apple M4 ANGLE Metal 加速与逐帧确定性**：
   - 同场景（HDR `RGBA16F` + 4× 线性快门累加 + 5 级 Dual-Kawase Bloom + Anamorphic + ACES + 粗糙镜面反射地面）6 帧静图基准：`SwiftShader` **5.88 s** vs `ANGLE Metal` **2.51 s**（提速约 2.3–3×）；
   - 三段全片成片实测（形态 A 144f / 51.54 s、形态 B 207f / 57.64 s、形态 C 200f @ 6× 快门 / 78.88 s）：全部 `blackdetect=NONE`，跨全新 Chromium 进程采样 4/4 帧 **SHA-256 逐比特完全一致**。
3. **人审原型结论（2026-11-30）**：
   - 形态 B（`2026-11-11-EGOIST-行星生物` seg 4 专辑物理舞台，替换原 `-still.mp4`）与形态 C（`2026-09-06-你的名字-遗忘的代价` seg 5→6 彗星奔跑到 2021 东京光学焊缝）在时机、语义与画面质感上均获认可；
   - 形态 A（单帧活体化）视觉成立，但不应用于替换本来就有优质动态的原片，仅适用于手里只有静态插画/漫画/海报且无动态原片的段落；
   - 文档不把落点写成封闭清单（鼓励 AVA 主动发现并向人提案），也不写死具体视觉皮肤或转场归属（留给当时的模型结合上下文自由发挥）；
   - 两轮 Lookdev 自查（首轮审结构安全区，次轮专修过曝泛光、灯位遮挡与接缝色温）经三组原型实证有效。

---

## 三、改动清单（文件与锚点）

### PR-3A：渲染器与电影光学底座（`tools/motion_render.py` + `tools/motion/cine.js`）

#### 1. `tools/motion_render.py`
- **锚点 1（模块顶层常量与 JS 路径）**：紧跟 `GL_JS = Path(__file__).with_name("motion") / "gl.js"` 新增 `CINE_JS = Path(__file__).with_name("motion") / "cine.js"`，及 `SHUTTER_SAMPLES_MAX = 16`、`GPU_MODES = ("auto", "metal", "swiftshader")`。
- **锚点 2（纯函数层）**：新增 3 个可脱离浏览器单测的纯函数：
  - `parse_assets(raw_items: list[str]) -> dict[str, str]`：解析 `--asset key=path`；拒绝空键、非 `[A-Za-z0-9_-]+` 键名、重复键或不存在的文件，返回 `{key: resolved_file_uri}`；
  - `validate_shutter_samples(n: int) -> int`：校验 `1 <= n <= SHUTTER_SAMPLES_MAX`，越界抛 `ValueError`；
  - `chromium_launch_args(gpu: str, *, platform_name: str | None = None, machine: str | None = None) -> list[str]`：`gpu="swiftshader"` 返回 `["--allow-file-access-from-files"]`；`gpu="metal"` 或 `gpu="auto"` 且 `(darwin, arm64)` 返回附加 `--use-gl=angle --use-angle=metal --enable-webgl --ignore-gpu-blocklist` 的列表；非法的 `gpu` 值抛 `ValueError`。
- **锚点 3（`--context` 导出精确切点原帧）**：在 `run_context`（原锚点 `render_context_sheet` 与写 `context-seg{seg}.json` 处）中：
  - 将「色卡参考帧（`frame_t = ±0.5s`）」与「真实切点无水印原帧（`seam_t`：前镜末帧 `start + dur - 1/FPS`、后镜与当前段原片首帧 `start`，按成片 `W×H` 比例归一化）」拆分；
  - 分别落盘 `seg{seg}-prev-tail.png`、`seg{seg}-next-head.png` 与 `seg{seg}-cur-head.png`（当前段首个非 motion 原片片段首帧，供吃进段头的跨镜转场使用）；若源片缺失仅回退缩略图，不落盘低清假高清帧并显式标记 `is_fallback_thumb: true`；
  - 在 `context-seg{seg}.json` 的 `neighbors.{prev,next,cur}` 对象中写入 `"frame_path"`、`"seam_t"` 与 `"is_fallback_thumb"`，供形态 C 或拆解脚本直接消费。
- **锚点 4（`open_scene` 与 `MOTION` 注入）**：
  - 原锚点 `browser = p.chromium.launch(args=["--allow-file-access-from-files"])` 改为调用 `chromium_launch_args(gpu)`；
  - 原锚点 `if GL_JS.is_file(): page.add_init_script(...)` 之后追加 `if CINE_JS.is_file(): page.add_init_script(CINE_JS.read_text(encoding="utf-8"))`；
  - `MOTION` 字典新增 `"assets": assets_map` 与 `"shutterSamples": shutter_samples`。
- **锚点 5（CLI 参数）**：在 `argparse` 补入 `--asset`（`action="append"`, `key=path`）、`--shutter-samples`（`int`, 默认 `1`）、`--gpu`（`choices=GPU_MODES`, 默认 `"auto"`）。`--verify-repro` 复用同一 `gpu` 配置跨独立渲染遍逐帧比对 SHA-256。

#### 2. 新增 `tools/motion/cine.js`
风格中立的 WebGL2 电影光学原语库（不写死任何色板、灯柱皮肤或字体排版；不使用时不建任何 FBO、对 2D/SVG 场景零开销）：
- `window.cine.FS_QUAD_VS`：标准全屏三角形带顶点着色器；
- `window.cine.createHDRTarget(gl, w, h, withDepth)`：`RGBA16F` 浮点离屏目标 + 可选 `DEPTH_COMPONENT24`，检查 `FRAMEBUFFER_COMPLETE`；
- `window.cine.createTexture(gl, source, opts)`：支持 `srgb`、`mipmap`、`clamp`、`flipY` 与 `EXT_texture_filter_anisotropic`（上限 `aniso=8`）；
- `window.cine.loadImage(url)`：异步加载 `MOTION.assets[k]` 本地图像；
- `window.cine.createSlabMesh(gl, width, height, thickness)`：带法线、UV 与面片标识（正面/侧面/背面）的 3D 物理展板几何；
- `window.cine.invertMat4(m)`：纯函数 4×4 伴随矩阵求逆（供相机射线重建、镜面反射等 3D 光学计算，奇异矩阵返回单位阵或抛错）；
- `window.cine.createPostPipeline(gl, width, height)`：
  - `drawWithShutter(t, opts, drawSceneFn)`：按 `opts.shutterSamples ?? MOTION.shutterSamples ?? 1` 与 `shutterAngle`（默认 `180`）在 `RGBA16F` 累加缓冲内完成线性光空间运动模糊；
  - 软膝亮部提取（含 Karis 防萤火虫抑制）→ 5 级 Dual-Kawase 降采样/升采样物理 Bloom → 2-pass 水平 Anamorphic 光晕 → ACES Filmic 色调映射 + 可选径向色散、物理 `cos^4` 暗角、确定性胶片颗粒与闪光过曝合成（`flashMix` / `flashColor`）。

---

### PR-3B：零新增依赖的 2.5D 物理通道拆解工具（`tools/motion_decompose.py`）

新增独立 CLI 工具 `tools/motion_decompose.py`：
- **依赖与缓存纪律**：
  - 模块顶层只导入标准库与 `from pipeline import paths`（确保 `HF_HUB_CACHE` 钉在 `data/models/hub/`）；`numpy`、`PIL`、`scipy`、`onnxruntime`、`torch`、`transformers` 全部在执行函数内延迟导入，确保三平台 CI 纯函数单测导入零重依赖；
  - 不往 `pyproject.toml` 新增任何依赖；若当前环境缺 `onnxruntime` 或运行 `--with-depth` 时缺 `torch`/`transformers`，给出清晰报错退出。
- **CLI 接口**：
  ```bash
  uv run python tools/motion_decompose.py <输入图路径> --out-dir <输出目录> \
      [--with-depth] [--dilate 16] [--feather-sigma 4.0] [--normal-strength 16.0] \
      [--inspect] [--force]
  ```
- **核心纯函数（全可离线单测）**：
  - `input_fingerprint(img_path: Path, opts: dict) -> str`：输入文件 SHA-256 + 拆解参数生成缓存指纹，写进 `meta.json`；指纹一致且所需产物全在时跳过推理直接复用（传 `--force` 重跑）；
  - `depth_to_normal_rgb(depth, *, strength=16.0, sigma=3.0)`：平滑深度图梯度转切线空间法线 RGB；
  - `normalize_depth_percentiles(pred, low=1.0, high=99.5)`：分位数归一化到 `[0, 1]`，对极值异常像素稳健；
  - `blend_inpainted_background(orig_rgb, inpaint_rgb, mask_full, *, feather_sigma=4.0)`：仅在遮罩羽化区替换 LaMa 补全结果，保留原图背景区域 100% 原始清晰度；
  - `compute_depth_input_size(width: int, height: int, *, patch: int = 14, short_side: int = 518)`：保持画幅比且宽高均为 `patch=14` 倍数（1920×1080 → `924×518`）。
- **产物契约**（写入 `--out-dir`，通常为当期 `motion/_scratch/channels/<名>/`）：
  - `color.png`（原图副本）、`fg.png`（BiRefNet_lite 精细 RGBA 抠图）、`bg_clean.png`（LaMa 背景补全，零边缘拉丝）；
  - 加 `--with-depth` 时增产 `depth.png`（Depth Anything V2 Base，Apple Silicon 自动用 MPS、否则 CPU）与 `normal.png`；
  - 加 `--inspect` 时产出 `inspect.jpg`（2×2 拼图），供 AVA 调用 `view_image` 在写场景页前自查抠图与修补质量；
  - `meta.json`：记录指纹、源图路径、模型 ID 与各产物文件名。

---

### PR-3C：文档与 Context 层更新（以下为完整拟改措辞草稿，按 D101 供人审阅）

> **预算核查（2026-11-30 实测）**：
> - `config/agent/scopes/creative.md` 当前 1815 字（上限 2000，余量 185 字）→ 拟增约 +55 字（总计 ~1870 字）；
> - `config/agent/scopes/asset.md` 当前 761 字（上限 2000）→ 拟增约 +65 字（总计 ~826 字）；
> - `config/agent/scopes/pipeline.md` 当前 1641 字（上限 2000）→ 拟增约 +55 字（总计 ~1696 字）；
> - `docs/runbook/04-clips.md` 当前 53 行（硬门禁 ≤80 行）→ 原位扩展条目，保持 53 行；
> - `docs/WORKFLOW.md` 原位同步补料通道说明（保持 78 行 ≤ 100 行）。

#### 1. `skills/make-motion-asset/SKILL.md` 拟改内容（D101 中性规则语气）
- **锚点 A（开头定位与介入时机）**：替换现有开头两段（从 `**核心定位：动效素材是整期视频里的一个镜头...` 到 `**介入时机**...`）：
  > **核心定位：动效素材是整期视频里的一个镜头，不是独立的视觉展示页。** 它既可以补齐原片拍不出来的原理与结构，也可以承担关键节点的电影级视觉演出。评判标准是切进前后相邻素材时能否自然承接情绪与画风、服务这一句的叙事动机，而不是单看一段有多花哨。
  >
  > **主动提案与高光选点（不只限于缺图兜底）**：在写稿（02）、补料（03/04）或初排完成看到真实前后镜头（04 后）时，只要你觉得某处适合做动效，可以积极主动向人汇报提案（说明位置、剪辑动机与画面构想），等人的反馈后再动工。以下几类位置通常回报较高，供启发参考（不限于此）：
  > - **开篇定调**：前 5–10 秒立住整期视觉气质或核心张力；
  > - **静态核心物料升维**：专辑封面、实体册、经典漫画封面、重要人物写真等具有视觉价值的 D 类静态素材，可放进贴合前后色温的 3D 物理空间舞台替代扁平 `-still.mp4`；
  > - **强语义或情绪断层的上下文焊缝**：时空跳跃、命运反转、虚实切换或大章节换气处，可直接用 `--context` 导出的前后原帧做 2.5D 纵深与光学转场；
  > - **无动态原片的静态叙事**：仅手握单幅插画、漫画彩页或海报且没有对应动画原片时，可做分层 2.5D 活体化与光影呼吸；
  > - **抽象机制与跨度**：原片拍不出来的受力、曲线、曲速或结构关系。
  >
  > **三条边界**：① 原片本身已有优质动态画面时，不强行截单帧重做 2.5D 抢戏；② 需要观众读清文字或数据的网页/榜单/表格截图，不做妨碍阅读的大倾角或强虚化；③ 控制全片动效密度，保留反差感。具体视觉风格（暗调/亮调、展台材质）与跨镜转场归属（吃进下一段开头几秒，或夹在段间做纯视觉过场）不做硬性规定，结合当期真实上下文自由发挥并交人确认。
  >
  > **介入时机**：02 写稿阶段可先在 `02-asset-requests.json` 登记待造动效，不空跑 `--episode --seg`；正式渲染放在 03 配音后（推荐 04 初排后，方便 `--context` 导出前后真实画面与原帧，也更适合识别跨镜焊缝时机）。不跟配音走的独立镜头可用 `--duration` 单独渲染。

- **锚点 B（第四节 运行时与工具契约）**：在 `window.motionGL` 一条之后追加：
  > - 电影光学底座 `window.cine`（`tools/motion/cine.js`，零固定皮肤、2D 场景零开销）提供 HDR 浮点目标 `createHDRTarget`、GPU 线性快门模糊与 5 级 Dual-Kawase Bloom + Anamorphic + ACES Filmic 后处理 `createPostPipeline`、各向异性纹理加载 `createTexture` / `loadImage`、3D 倒角展板 `createSlabMesh` 与 `invertMat4`。
  > - 本地静态图像经 `--asset key=path` 离线注入 `MOTION.assets[key]`（`file://` URI，不破离线守卫）；快推、闪回或大幅运动镜头可加 `--shutter-samples 4`（或 `6`）启用 180° 线性快门运动模糊；渲染默认 `--gpu auto`（Apple Silicon 走 ANGLE Metal 提速，其他平台回退 SwiftShader，同样受 `--verify-repro` 逐帧哈希校验）。
  > - 需要零拉丝 2.5D 视差或跨镜分层时，先用 `tools/motion_decompose.py <图> --out-dir motion/_scratch/channels/<名> [--with-depth] --inspect` 拆出 `fg.png`（抠图）+ `bg_clean.png`（背景补全）+ 可选 `depth.png`/`normal.png`，先 `view_image` 看过 `inspect.jpg` 确认边缘干净再写场景页。

- **锚点 C（第五节 流程第 1、2 步）**：
  - 第 1 步补充：`--context` 除拼图 `context-segN.png` 外，同时落盘无水印原始 `segN-prev-tail.png` 与 `segN-next-head.png`（并在 `context-segN.json` 记录路径），供跨镜转场直接通过 `--asset` 或 `motion_decompose.py` 使用。
  - 第 2 步拆成明确**两轮自查（Layout → Lookdev）**：
    - 第 1 轮（Layout）：看接触表核对安全区、构图重心、信息清晰度、分句节拍与物理公式；
    - 第 2 轮（Lookdev）：专查曝光与高光是否过曝冲白、灯位/光效是否穿字或干扰主体、暗部是否有层次、边缘有无拉丝与前后镜头色温是否协调，**至少精修一轮**再交人或出全片。

#### 2. `config/agent/scopes/creative.md`（最小增量，守 ≤2000 字）
- **锚点**（原文）：
  `原片拍不出来不硬凑角色镜头：按 skills/write-script/SKILL.md §8.5 补图，或登记动效缺口待 03/04 后走 skills/make-motion-asset/SKILL.md 制作。`
- **拟改为**：
  `原片拍不出来不硬凑角色镜头：按 skills/write-script/SKILL.md §8.5 补图或登记动效；若某处（静态核心物料、强转折接缝、开篇定调等）适合做动效演出，也可主动向人提案，获批后待 03/04 后走 skills/make-motion-asset/SKILL.md 制作。`

#### 3. `config/agent/scopes/asset.md`（最小增量，守 ≤2000 字）
- **锚点**（原文）：
  `原片与静图都讲不清的原理、结构对比或数据跨度，走 skills/make-motion-asset/SKILL.md 做程序化动效：先看前后相邻段落的真实画面与配乐情绪，风格顺着整期素材长出来，不脱离上下文单独炫技。`
- **拟改为**：
  `除原片与静图讲不清的原理外，若遇到静态核心物料（封面、画册等）或强转折镜头适合用动效提升质感，可主动向人汇报提案；获批后走 skills/make-motion-asset/SKILL.md，先看前后真实画面与配乐情绪，按 Layout 与 Lookdev 两轮看图精修，不脱离上下文单独炫技。`

#### 4. `config/agent/scopes/pipeline.md`（最小增量，守 ≤2000 字）
- **锚点**（原文）：
  `05 解封物是 04-clips.approved.json；排片后等人看审看页，改锚点重排不动配音。`
- **拟改为**：
  `05 解封物是 04-clips.approved.json；排片后等人看审看页，改锚点重排不动配音。04 初排看到真实前后镜头后，若发现静态图腾或强情绪转折处适合做高光动效，可顺带主动向人提简短选点建议，人同意再走 make-motion-asset。`

#### 5. `skills/write-script/SKILL.md` §8.2 E 类 & §8.5
- **锚点（§8.2 第 5 条 E 类）**：在 `以及原片和静图都讲不清时用代码生成的程序化动效（skills/make-motion-asset/SKILL.md...）` 后补一句：`写稿或排片时若觉得某处核心静态物料、开篇定调或强转折接缝适合做动效演出，也可主动向人提案。`
- **锚点（§8.5 第 2 条第二项）**：将 `若找不到合适静图，或需要表达动态机制、曲线演变与曲速跨度...` 扩展为：`若找不到合适静图、需要表达动态机制与跨度，或判断某处静态物料/强转折节点值得做电影级动效演出（先向人汇报想法获确认），02 阶段可先在 02-asset-requests.json 登记待造动效，待 03/04 后走 skills/make-motion-asset/SKILL.md 制作。`

#### 6. `docs/runbook/04-clips.md`（守 ≤80 行硬门禁）
- **锚点（04.5 第 2 条）**：在原有动效说明后补一句：`04 初排看到前后真实画面后，若发现核心静态物证或强转折接缝适合升维为动效镜头，也可主动向人提案，经确认后再走 skills/make-motion-asset/SKILL.md 制作并经 ingest_patch 入池。`

---

## 四、新常量与新判据的取值理由

| 常量 / 参数 | 取值 | 理由（实测/物理依据） |
|---|---|---|
| `SHUTTER_SAMPLES_MAX` | `16`（默认 `1`，推荐快动作用 `4`–`6`） | 180° 快门下 `4`–`6` 采样已消除 24fps 推镜/闪回频闪（2026-11-30 形态 B 4×、形态 C 6× 实测平滑）；上限 16 防止误传大数把单帧渲染拖死 |
| `DEFAULT_SHUTTER_ANGLE` | `180`（度） | 电影摄影机标准 180° 快门角（每帧曝光占帧间隔 50%），运动模糊自然不过糊 |
| `GPU_MODES` & `auto` 策略 | `auto` 仅在 `(darwin, arm64)` 开 ANGLE Metal，其余走 SwiftShader | 2026-11-30 在 Apple M4 实测 Metal 提速 ~2.3–3× 且 4/4 帧跨进程 SHA-256 一致；Linux/Windows 无头 CI 无可验证硬件 GPU，一律稳妥走 SwiftShader 避免环境漂移 |
| `BLOOM_LEVELS` | `5`（`1/2` 到 `1/32` 分辨率） | 1080p 下第 5 级为 `60×33`，覆盖足够宽的柔和光晕衰减（模拟真实光学散射），再多一级收益极小且增加 FBO 开销 |
| `MAX_ANISO` | `8` | 倾斜 3D 展板与粗糙地面远景采样时消除斜角模糊与摩尔纹，主流 WebGL2 实现均支持 `≥8` |
| `DECOMPOSE_DILATE_PX` | `16`（1080p 默认） | 2026-11-30 三张动漫帧实测：16px 膨胀能吃掉 BiRefNet 半透明发丝边缘色晕，避免 LaMa 补全时把前景颜色带回背景 |
| `DECOMPOSE_FEATHER_SIGMA` | `4.0` | LaMa 输出 `512×512` 放大回 1080p 后只在遮罩内部替换，σ=4 羽化消除接缝硬边且不损伤未遮挡区域的原生 1080p 锐度 |
| `DEPTH_PATCH_SIZE` / `DEPTH_SHORT_SIDE` | `14` / `518` | Depth Anything V2 ViT-B/14 要求输入宽高为 14 倍数，官方短边基线 518；16:9 对应 `924×518`，MPS 单帧 0.71–0.89 s 且轮廓精细 |
| `DEPTH_NORM_PERCENTILES` | `(1.0, 99.5)` | 滤除单像素孤立噪点对全局深度拉伸的压缩，2026-11-30 实测楪祈/三叶/泷三帧深度层次稳定 |

---

## 五、测试要求与变异检验清单

1. **扩展 `tests/test_motion_render.py`**（三平台纯函数 + Node JS 校验）：
   - `parse_assets`：正常多键、相对路径转 `file://` URI、缺文件报错、非法键名报错、重复键报错；
   - `validate_shutter_samples`：边界 `1` / `16` 通过，`0` / `-1` / `17` 抛 `ValueError`；
   - `chromium_launch_args`：`swiftshader`、`metal`、`auto` 在 `(darwin, arm64)` vs `(darwin, x86_64)` vs `(linux, x86_64)` 的精确返回与非法值抛错；
   - `--context` 导出原帧路径写入 `context-segN.json`（有前无后、有后无前、均有三种情况）；
   - `tools/motion_render` 顶层导入仍零 `playwright`/`torch`/`numpy`；
   - Node 执行 `tools/motion/cine.js`：`node --check` 语法检查 + `invertMat4`（旋转+平移矩阵乘逆等于单位阵、奇异矩阵安全处理）纯数学行为单测。
2. **新增 `tests/test_motion_decompose.py`**（三平台纯函数，零模型/零外置盘）：
   - 顶层导入不拖入 `torch`/`transformers`/`onnxruntime`；
   - `compute_depth_input_size` 对 1920×1080、1080×1920、正方形均输出 14 的倍数且保画幅比；
   - `normalize_depth_percentiles` 含离群极值与常值数组（防除零）；
   - `depth_to_normal_rgb` 对平面深度输出 `(128, 128, 255)` 朝向相机、对斜坡深度输出正确 X/Y 偏转方向；
   - `blend_inpainted_background` 验证遮罩外像素 100% 保持原图未变、遮罩中心完全取补全像素；
   - `input_fingerprint` 改参数或改输入字节均触发缓存失效。
3. **文档与 Context 门禁**：
   - 跑 `tests/test_docs_invariants.py`、`tests/test_agent_assembly.py`、`tests/test_agent_assembly_integration.py`、`tests/test_agent_context_claims.py`、`tests/test_static.py`；
   - 核对各 scope 字数 ≤ 2000、`04-clips.md` ≤ 80 行、`WORKFLOW.md` ≤ 100 行。
4. **变异检验纪律**：施工后对新增核心判据与分支逐一做手工变异（≥ 8 处，覆盖 `parse_assets` 重复键/存在性、`validate_shutter_samples` 上下界、`chromium_launch_args` 平台判定、`invertMat4` 符号、`compute_depth_input_size` 14 倍数取整、`blend_inpainted_background` 遮罩方向、`input_fingerprint` 参数灵敏度、`--context` 缺帧 `None` 处理），确认每处变异都能把对应测试打红后直接改回。

---

## 六、验证命令

```bash
# 1. 新增与相关纯函数 + 文档/装配/静态门禁
.venv/bin/python -m pytest -q tests/test_motion_render.py tests/test_motion_decompose.py \
    tests/test_docs_invariants.py tests/test_agent_assembly.py \
    tests/test_agent_assembly_integration.py tests/test_agent_context_claims.py tests/test_static.py

# 2. 全量回归测试（含 ruff 静态门禁）
.venv/bin/python -m pytest -q

# 3. 真实端到端冒烟（全部输出到临时 scratch 目录，零污染期目录）
# 3a. --context 导出原帧 + --asset / --shutter-samples / --gpu auto / --verify-repro / --splice --splice-bgm
uv run python tools/motion_render.py --episode data/episodes/2026-11-11-EGOIST-行星生物 --seg 4 --context /tmp/ava_v3_smoke/ctx_b
# 3b. motion_decompose 真实拆解 1080p 帧 + 缓存复用复跑
uv run python tools/motion_decompose.py /tmp/ava_v3_smoke/ctx_b/seg4-prev-tail.png --out-dir /tmp/ava_v3_smoke/ch --with-depth --inspect
```

---

## 七、明确不做的事（范围闸门）

- **不改 `pipeline/` 任何源码**（不改排片、渲染、质检、harness 事件或审批规则）；
- **不新增 `pyproject.toml` 第三方依赖**（继续零新增包）；
- **不在 `tools/motion/cine.js` 里写死任何单一美术皮肤**（不硬编码暗室灯带颜色、配色表或具体字体版式，保持风格中立）；
- **不在本批引入 Three.js 或外部 NLE / 视频渲染框架**；
- **不替人自动拍板动效选点**（AVA 积极提案，由人决定做哪些、省哪些）；
- **不在文档里替未来模型框死审美细节或转场归属方式**。

---

## 八、完成判定

- [x] 人审阅本施工图及 PR-3C 全部文档措辞草稿（D101）并确认开工；
- [x] PR-3A 落地：`tools/motion_render.py`（`--asset` / `--shutter-samples` / `--gpu` / `--context` 原帧导出）与 `tools/motion/cine.js`；
- [x] PR-3B 落地：`tools/motion_decompose.py`（`BiRefNet_lite` + `LaMa` + 可选 `Depth Anything V2` 深度/法线 + 指纹缓存 + `--inspect`）；
- [x] PR-3C 落地：文档与 Context 层按人审定稿更新，各字数/行数门禁与静态检查全绿；
- [x] `tests/test_motion_render.py` 扩展与 `tests/test_motion_decompose.py` 新增全绿，变异检验 10/10 KILLED；
- [x] 全量 `pytest` 全绿（4112 passed），`pipeline/` 零改动；
- [x] 真实端到端冒烟（`--context` 原帧导出 + `motion_decompose` 拆解与缓存命中 + `tools/motion_render.py` 配合 `cine.js` 跑 `--asset`/`--shutter-samples 4`/`--gpu auto`/`--stills --debug`/`--verify-repro`）通过。

---

## 九、施工与验收记录（2026-11-30）

- **纯函数单测与静态门禁**：`tests/test_motion_render.py` 扩增 5 组纯函数单测及 `cine.js`（`parseFps` / `invertMat4` / 禁用 API 与 `node --check` 语法校验），新增 `tests/test_motion_decompose.py` 7 组纯函数测试（含零重依赖顶层导入检查、纯 numpy 可分离高斯模糊与膨胀，去除 `scipy` 隐式依赖）；相关门禁 104/104 在 `-W error` 零警告通过；全量 `pytest` **4112 passed**，`pipeline/` 零改动。
- **文档与预算门禁**：`asset.md` 800 字、`creative.md` 1856 字、`pipeline.md` 1719 字、`director.md` 1822 字（全部 ≤ 2000 字），`docs/runbook/04-clips.md` 53 行（≤ 80 行），`docs/WORKFLOW.md` 78 行（≤ 100 行）。
- **变异检验（10/10 KILLED）**：覆盖 `parse_assets` 重复键与缺失文件拦截、`validate_shutter_samples` 上界、`chromium_launch_args` 平台判定、`save_context_raw_frames` 文件名、`cine.js` `parseFps` 分数除法与 `invertMat4` 行列式符号、`compute_depth_input_size` 14 倍数对齐、`blend_inpainted_background` 遮罩方向与 `input_fingerprint` 参数灵敏度。
- **真实端到端冒烟（scratch 目录零污染）**：
  - 默认 `HF_HUB_CACHE` 正确钉在 `data/models/hub`；
  - `tools/motion_render.py --episode data/episodes/2026-11-11-EGOIST-行星生物 --seg 4 --context` 同步产出 `context-seg4.png/.json` 及无水印原帧 `seg4-prev-tail.png` / `seg4-next-head.png`；
  - `tools/motion_decompose.py` 对 `seg4-prev-tail.png` 实测完成 `BiRefNet_lite`（7.15 s）+ `LaMa`（3.88 s）+ `Depth-Anything-V2-Base` MPS（2.28 s）全套 6 产物，二次同参运行直接命中指纹缓存 `[CACHE]`；
  - `tools/motion_render.py` 注入生产版 `tools/motion/cine.js`，跑 `--asset cover=... --shutter-samples 4 --gpu auto --stills --debug` 接触表双安全区无越界，`--out ...-motion.mp4 --verify-repro` 24 帧两遍逐帧哈希一致（`7822f8786755a489`），`blackdetect=NONE`。
- **红队独立复审修复与二次验收（2026-11-30，全部 P0–P2 收口）**：
  - `tools/motion/cine.js`：修复 `drawWithShutter` 跨子采样 GL 状态泄漏与 `TEXTURE0` 反馈环路（完整保存/恢复 `DEPTH_TEST`、`BLEND`、`CULL_FACE`、`SCISSOR_TEST`、`STENCIL_TEST`、混合函数/方程与 `ACTIVE_TEXTURE`）及 `{ shutterSamples: 0 }` 回退漏洞；`createHDRTarget` 独立启用浮点扩展且 FBO 失败释放全部资源；默认 `cfg` 改为零侵入中性基线（`toneMapMix=0`、`linearToSrgb` 精确 OETF、5 级 Bloom 除以 `BLOOM_LEVELS` 归一、未启用时跳过离屏 pass）；对比度/饱和度/颗粒移至感知 sRGB 空间（`#303030` 经 ACES + `contrast=1.04` 稳留 `sRGB 34` 不再死黑）；`PREFILTER_FS` 软膝钳制在 `threshold` 内；去死 FBO、初始化缓存全部 uniform、颗粒帧号按 `Math.round(t * fps)`、补齐 `dispose()`。本机 SwiftShader 与 Apple M4 Metal 双后端真实 Chromium 探针全项比特级一致通过（`26/48/128/255` 原片直通误差为 `0`）。
  - `tools/motion_decompose.py`：修复 16:9 法线 X 轴畸变（改用各向同性标度 `min(H, W)`）；修复 `blend_inpainted_background` 仅内羽化（遮罩外 1px 严格 0% LaMa 外溢、`sigma=0` 精确保形、3D/非有限值校验）；`_gaussian_blur_f32` 改 1D 核累加循环（1080p 峰值从 240 MB 降至 ~8 MB）；LaMa 实测确定 `[0, 255]` 量纲无条件 `/ 255.0` 与 `BILINEAR > 0` 缩遮罩；新增 `ImageOps.exif_transpose`、`cuda` 设备回退、`.squeeze(0).squeeze(0)`、分位数校验；缓存严格校验 `meta.files`、覆写清理残余旧文件、仅缺 `inspect.jpg` 零重推理读盘补生并 `paths.atomic_write` 落盘；补齐 `data/` 防自动创建守卫（含 `HF_HUB_CACHE` 与 `out_dir` 双重守卫、`paths.require_data_at` 校验）。
  - `tools/motion_render.py`：拆分色卡帧（`frame_t`）与精确切点帧（`seam_t`：`prev` 末帧 `dur - 1/FPS`、`next`/`cur` 首帧 `start`，`1920×1080` 归一化）；新增 `segN-cur-head.png` 导出与 `is_fallback_thumb` 显式标记（回退缩略图不伪装高清切点帧）；`main()` 接线 `parse_assets(..., base_dir=a.episode)`；非 macOS 强传 `--gpu metal` 显式抛错、SwiftShader 显式带 `--use-gl=angle --use-angle=swiftshader`；`RUNTIME_JS`/`GL_JS`/`CINE_JS` 缺失启动前直接报错。
  - 文档与路由闭环：收紧跨镜转场落法与 `pipeline/` 实际轨道一致；在 `skills/make-motion-asset/SKILL.md` 补齐 `window.cine` 紧凑 API / `{ srgb: true }` / `initScene()` / `createSlabMesh` `location 0..3` 速查、`$AVA_ROOT` 路径、拆解失败退路与多锚点时长/`--reset` 提醒；同步打通 `02-script.md`、`04-clips.md`、`05-timecode.md`、`WORKFLOW.md`、`write-script/SKILL.md` 与 `creative`/`pipeline`/`asset` 三个 scope 的可观测交付触发点、中性规则语气与节奏边界。
  - 复审后验证：定向门禁（含 `-W error`、ruff、scope 体积与 token budget）108/108 通过；两轮复审补丁（含冷缓存首次下载后重算 `opts`/`fp`、`blend_inpainted_background` 支持 `core_mask` + 相对归一软遮罩内羽化、`cine.js` `linearToSrgb` `max(c, 0.0031308)` 与 `shutterSamples: NaN` 兜底）累计复审变异 **16/16 KILLED**（含首轮施工总计 **26/26 KILLED**）；《你的名字》seg 6 真实 `--context` 实测精准导出 `seg6-prev-tail.png`、`seg6-cur-head.png`、`seg6-next-head.png`（全部 `1920×1080`、`fallback=False`）；全量回归 `pytest -q` **4117 passed**（`pipeline/` 零改动）。
