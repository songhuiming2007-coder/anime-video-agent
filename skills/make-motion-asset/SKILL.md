---
name: make-motion-asset
description: 为某一段配音写一张程序化动效场景页（HTML，支持 Canvas 2D / WebGL2 / SVG），用 tools/motion_render.py 逐帧渲成 *-motion.mp4，作为补料走 ingest_patch --anchor-only 进锚点。用于原片和静态图都讲不清的原理、结构对比与数据跨度，或经人确认的高光动效镜头（开篇定调、静态核心物料的物理空间舞台、强转折跨镜光学转场、无动态原片的静态插画 2.5D 分层等）。
---

# 动效讲解素材

画面由程序画（Canvas 2D / WebGL2 / SVG），`tools/motion_render.py` 逐帧截图、合成与合约校验。动效是整期视频里的一个镜头，评判标准是切进前后相邻素材时能否自然承接色温、质感与叙事动机。

## 选点、边界与介入时机
- **高回报选点**：开篇定调（前 5–10s）、静态核心物料 3D 物理空间舞台（替代扁平静图微动段，判据为 `04-clips.json` 的 `still: true` 或 `-still.mp4`，以 `review` 末尾机器候选清单为准）、强转折跨镜 2.5D/光学焊缝、无动态原片的静态插画分层视差、抽象原理与数据跨度。
- **三条边界**：① 原片已有优质动态画面不截单帧重做 2.5D 抢戏；② 需读清文字/数据的网页与榜单截图不做大倾角或强虚化；③ 控制全片动效密度保反差。无独立无配音轨：可占满当段、同段多锚点吃进首尾几秒，或挂在前景 `## 音乐段` 的 `画面:` 上。
- **时机**：02 仅登记 `02-asset-requests.json` 不空跑渲染；正式渲染在 03 配音后（推荐 04 初排后，便于 `--context` 抽真实前后切点帧）；短转场可用 `--duration` 单独定长。

## 一、开工前置：抽上下文并定视觉简报
写代码前先运行 `--context` 抽前后相邻画面、明暗/5 色色卡、生效 BGM 床、本段分句时长及 1080p 切点原帧（`segN-prev-tail.png`/`segN-next-head.png`/`segN-cur-head.png`），用 `view_image` 看过 `motion/_scratch/context-segN.png` 并定好四项基准：
- **明度基调**（暗/中/亮调一致，避免暗镜间突插刺眼白底）；
- **提纯三档色板**（取色温方向，拉开底色 / 结构墨色 / 1–2 个强调色明度差，不照搬发灰实拍色）；
- **材质语汇与视觉母题**（与本期素材同源，不套无关皮肤）；
- **节奏与句轴**（据 `context-segN.json` 的配乐/情绪与 `MOTION.sentences` 规划每句节拍；涉及关键词卡点——大字落位、数值跳变、对比切换、光学冲击——在 `--context` 或渲染命令加 `--word-timings`，仅对本段按需跑本地 `mlx-whisper` 原文对齐并缓存到 `motion/_scratch/words-segN.json`，按 `segN.wav` 与原文指纹自动校验失效，后续 `--stills`/`--out` 自动读取有效缓存）。

## 二、视觉构成与输出合约
- **构成六条**：单一核心隐喻（不堆仪表盘装饰）；三层景深（氛围微光+颗粒 `makeGrainPattern` / 中景参考结构 / 前景高对比主体）；非对称主次版式与防抖等宽读数（画面只放 2–8 字视觉锚点/数值，不放完整口播字幕）；句内「预备→主显→持续呼吸」（`camera2d` 1.00→1.03 慢推等，避免弹完死停，切换错开退/入场不叠影）；数值与几何按公式/实测算准（无出处不上屏）；留空上下安全区（底留 `MOTION.safeBottom`，`MOTION.hasChapters` 时顶留 `y ≥ 80px`，`--debug` 可叠安全带）。
- **渲染通道**：细腻颗粒与排版选 **Canvas 2D**；3D 纵深/体积光用 **WebGL2 + 顶层透明 Canvas 2D 双画布叠层**（中文字体放 2D 层，着色器精简保 SwiftShader 秒级一致）；线稿可用 SVG。
- **输出合约（`patch_assets/<名>-motion.mp4`，不过不落盘）**：分辨率与 fps 同 `config/project.json`；帧数 = `ceil(时长 × fps)`；仅单视频流无声；`blackdetect` 禁近黑（暗调底色稳在 luma ≥ 28 如 `#1c1e26` 以上或非暗像素 ≥ 2%，开头不从纯黑淡入）；`--verify-repro` 逐帧哈希一致；文件名必以 `-motion.mp4` 结尾。

## 三、场景页运行时与接口速查
- 定义全局 `renderFrame(t)`（纯函数，渲染器拦截 `Math.random`/`Date`/`performance.now`/`rAF`/CSS 动画与联网；随机用 `motion.rng(seed)`）。
- 字体自 `data/fonts/` 加载：`MotionSans`（必需）、`MotionSerif`/`MotionSansRegular`/`MotionMono`（按盘加载）；依赖字体的 `measureText`/离屏贴图须写在 `initScene()` 或 `renderFrame(t)` 首帧，勿写顶层。
- **`window.MOTION.words`（可选词级时间轴）**：未生成缓存时为空数组 `[]`（既有 `MOTION.sentences` 场景页零破坏）；就绪后提供 `MOTION.findWord(query, occurrence=0)`、`MOTION.wordMs(query, occurrence=0, fallback=null)`、`MOTION.wordSec(query, occurrence=0, fallback=null)`，按 `02-script.md` 原文做精确子串匹配（忽略标点空白与英文大小写，并经段内单字繁简映射与 Python `fuzzy=False` 同口径；不做拼音模糊查找，拼音回退仅限 Python 侧 API）取第 `occurrence` 次出现起点，优先把关键视觉落点卡在关键词出口毫秒点而非机械卡句首（实测 `mlx-whisper` 原始时间戳相对真值约偏早 ~0.34s，以连切 `splice-segN.mp4` 听感为准）。
- **可选动效音效位（`motion/sfx.json`）**：`*-motion.mp4` 保持无声纯视频合约不变；需叠加克制过渡音效时在当期 `motion/sfx.json` 按段声明事件（引用 `config/sfx.local.json` 已登记 `sfx_id`，模板见 `config/sfx.example.json`），`--splice` 连切预览与 06 成片混音会自动做段边界硬校验并压在人声之下混入。
- **`window.motion`**（`tools/motion/runtime.js`）：`clamp`/`lerp`/`remap`、缓动族、`prog`/`stagger`/`spring`/`impulse`/`rng`/`camera2d`/`makeGrainPattern`。
- **`window.motionGL`**（`tools/motion/gl.js`）：`createContext`/`compileShader`/`createProgram`/`createFullscreenQuad`/`mat4`（自动补 `preserveDrawingBuffer` 与 `gl.finish()`）。
- **`window.cine`**（`tools/motion/cine.js`，零侵入，不用零 FBO 开销）：
  - `await cine.loadImage(MOTION.assets[key])`（**必须在 `async function initScene()` 内 `await`**）；
  - `cine.createTexture(gl, source, { srgb, mipmap, clamp, flipY, aniso })`（**彩图/原帧必传 `{ srgb: true }`，深度/法线数据图 `{ srgb: false }`**）；
  - `cine.createHDRTarget(gl, w, h, withDepth=false)`、`cine.createSlabMesh(gl, w, h, thickness)`（`location 0=pos, 1=normal, 2=uv, 3=faceId`）、`cine.parseFps`/`cine.invertMat4`；
  - `cine.createPostPipeline(gl, w, h)` → `{ sceneTarget, drawWithShutter(t, opts, drawSceneFn), dispose() }`：`opts` 默认零侵入直通（`toneMapMix: 0` 首尾可零跳色接回原片，按需传 `exposure`/`bloom*`/`anamorphic`/`chroma`/`vignette`/`grain`/`contrast`/`saturation`/`tint*`/`flash*`/`shutterSamples`/`shutterAngle`）。
- **离线图像与分层**：`--asset key=path` 注入 `MOTION.assets[key]`；大幅运动可加 `--shutter-samples 4`（上限 16）；默认 `--gpu auto`（Apple Silicon 走 Metal）。2.5D 分层先跑 `python "$AVA_ROOT/tools/motion_decompose.py" <图> --out-dir motion/_scratch/channels/<名> [--with-depth] --inspect`，`view_image` 看过 `inspect.jpg` 确认无鬼影再写（不干净调 `--dilate` 重试一次，仍不干净放弃分层）。
- **目录与多锚点时长**：场景页放 `motion/`，中间图与连切放 `motion/_scratch/`（禁入 `patch_assets/`）；变体用 `--param k=v`。短转场用 `--duration` 定长（如 2.5–3.5s）；整段多锚点按 `04-clips.json` 实分 `dur` 收紧动作覆盖重渲（保总帧数不变）。

## 四、五步执行流（AVA `bash` cwd=当期目录，CLI 改 `uv run python tools/motion_render.py --episode data/episodes/<期>`）
1. **抽上下文并写 5 行简报**（`view_image` 看 `context-segN.png`；需关键词卡点时附 `--word-timings`）：
```bash
python "$AVA_ROOT/tools/motion_render.py" --episode . --seg N --context motion/_scratch [--word-timings]
```
2. **写场景页 + 两轮关键帧自查**（第 1 轮 Layout 审安全区/重心/节拍；第 2 轮 Lookdev 审明暗反差/可读性/边缘与前后色温衔接，至少精修一轮再交人）：
```bash
python "$AVA_ROOT/tools/motion_render.py" motion/<名>.html --episode . --seg N \
    [--asset cover=patch_assets/<图>] [--shutter-samples 4] \
    --stills 0.5,2.5,5.0,7.5 --stills-dir motion/_scratch --debug
```
3. **人认可构图后出片、验复现并生成连切预览**（`--splice` 仅落 `motion/_scratch/`）：
```bash
python "$AVA_ROOT/tools/motion_render.py" motion/<名>.html --episode . --seg N \
    [--asset cover=patch_assets/<图>] [--shutter-samples 4] \
    --out patch_assets/<名>-motion.mp4 --verify-repro \
    --splice motion/_scratch/splice-segN.mp4 --splice-bgm
```
4. **连切复核**：先 `view_image` 看 `motion/_scratch/splice-segN-seams.png` 核对切入/切出两刀；若当前模型支持原生视频输入（如 Google 原生 Gemini 2.5/3.x/4.x），再调用 `inspect_media` 查看 `motion/_scratch/splice-segN.mp4`（超 30 秒须传 `start`/`duration` 裁剪窗）自查运动流畅度、呼吸感与声画卡点，修完再交人播放确认（不支持原生视频时平滑回落到静态接缝图流程，不替代人工终审）。
5. **入池重排**：无论普通期或企划卷，动效均按单段实测时长落当期 `patch_assets/<名>-motion.mp4`，经 `run_pipeline ingest_patch --anchor-only` 入本期补丁池 → 从输出读真实池名与 `SPxx` 写入 `02-script.md` → `run_pipeline clips`。同帧数覆盖重渲直接重跑 `clips`；改帧数仅在池内无已打标检索素材时才用 `--reset`（否则换新文件名增量入池）。
