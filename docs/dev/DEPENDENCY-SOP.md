# 依赖升级与向前适配规程（DEPENDENCY-SOP）

> 本文件定义本仓库 Python、系统二进制、桌面端 Node/Electron 与 Colab 云端依赖的分层契约、解除/升级条件及防回归机检入口。
> 配套规格见 [STANDARD.md](STANDARD.md)、[公开问题账本](issues/README.md) 与 [2026-12-13 专项治理方案](plans/2026-12-13-dep-forward-compat.md)。

---

## 一、依赖分层原则

仓库依赖按风险特征分为两类，不得混为一谈：

1. **严格上界 / 精确钉死（第一类）**：仅用于存在已实证上游断裂、跨 extra 冲突、外部站点求解器耦合或二进制缓存绑定的依赖。每条约束必须在清单注释与本规程中同时写明**阻塞原因、解除条件、升级后必跑验真命令**。
2. **可宽容范围（第二类）**：无已知行为耦合的核心库仅声明语义下界（如 `>=1.13`），由 `uv.lock` 锁定复现基线。`pipeline/` 与 `tools/` 直接导入的第三方包必须显式写入 [`pyproject.toml`](../../pyproject.toml)（或在守卫白名单中注明可选/云端来源），不得隐式依赖传递链。

对应机检入口：[`tests/test_repo_guards.py`](../../tests/test_repo_guards.py)（`test_pipeline_direct_third_party_imports_declared_in_pyproject`、`test_pyproject_numpy_upper_bound_and_python_range`、`test_pyproject_crawl_browser_and_desktop_engines_contract`）。

---

## 二、Python 严格约束台账（解除与升级门禁）

| 约束项 | 当前边界 | 阻塞 / 钉死原因（2026-12-13 实测） | 解除 / 升级条件 | 升级后必跑验真命令 |
|---|---|---|---|---|
| `requires-python` | `>=3.12,<3.15` | `N11`：`numba 0.68.1` 已有 `cp315` wheel，但 `onnxruntime` 截至 `1.32.0` 仍无 `cp315` wheel，且 MLX 未在 3.15 实证 | `onnxruntime` 发布 `cp315` wheel、`uv pip compile --python-version 3.15` 通过、Apple Silicon MLX 实算通过 | `uv lock --check && uv run --isolated --python 3.15 --extra dev pytest -q` + 真机 MLX 冒烟 + 同步更新 `test_repo_guards.py` 与 `N11` |
| `numpy` | `>=2.0,<2.5` | 历史：`numba 0.66` 要求 `<2.5`，缺失会导致全新 clone 回退源码构建失败；现状：`numba 0.67+/0.68.1` 已支持 `<2.6`，但尚未做 Apple Silicon `--extra apple` + 真音频 `mlx-whisper` / `numba` JIT 端到端实证 | 本机安装 `--extra apple` 完成真音频 `mlx-whisper` + `numba` JIT 与全量回归 | `uv sync --extra apple --extra dev && uv run pytest -q` + 真音频 ASR 冒烟 + 同步更新 `test_repo_guards.py` |
| `yt-dlp[default]` | `==2026.12.6` | `[default]` 带 YouTube 签名求解器 `yt-dlp-ejs`（当前 `0.9.0`）；YouTube player 变更曾导致旧版 `deno` 求解失败 | 准备有效本机 Firefox cookies 配置，实网验证新版本无警告解析多档格式 | `uv run yt-dlp --no-cache-dir --cookies-from-browser ... -F <YouTube URL>` + `uv run pytest -q tests/test_acquire.py`（动态读取 `pyproject.toml` 比对） |
| `crawl4ai` / `playwright` / `camoufox` | `crawl4ai>=0.9.4,<0.9.6`、`playwright>=1.62.0,<1.63`、`camoufox==0.5.6` | `crawl4ai 0.9.6` 将依赖拉高至 `playwright>=1.64.1`，与 `camoufox 0.5.6–0.5.9` 的 `playwright<1.63` 直接互斥；`camoufox 0.5.6` 绑定本机缓存浏览器本体 | `camoufox` 发布支持 `playwright>=1.64` 的版本且本机重新拉取浏览器本体 | `uv pip compile` 同解 `--extra crawl --extra browser`、`uv run camoufox fetch`、`web_crawl` 与 `web_browser` 登录态烟测 + 同步 `test_repo_guards.py` |
| `apple` extra (`mlx*`) | `mlx>=0.32`、`mlx-audio>=0.4.6`、`mlx-whisper>=0.4.3`、`mlx-lm>=0.31` | Apple Silicon 专用；`mlx-audio` 历史上存在 ADR-0002 解码绕行（现默认 Qwen3-TTS，见 ADR-0006），高版本可能连带提升 `transformers` | 需升级本地 MLX 推理栈时在 Apple Silicon 真机验证 | `uv sync --extra apple --extra dev` + 真实 TTS/ASR 片段合成与回读验证 |
| `onnxruntime` | `>=1.28.0`（固定 `CPUExecutionProvider`） | `N4`：CoreML 分区实测输出偏差（CCIP 最大逐元素差 `1.12`）且部分图运行时报错 | 切 provider 前按新 provider 重标全部 `ccip_same/margin` | `uv run pytest -q tests/test_repo_guards.py`（`test_no_coreml_execution_provider_in_codebase`） |
| `chrome-devtools-mcp` | `1.13.0`（`pipeline/agent/web_chrome.py` 钉死） | `npx` 供应链安全钉死，防远端静默拉取未审代码 | 人工审阅上游 release 变更并更新常量 | `uv run pytest -q tests/test_agent_chrome.py` + 本机后台 Chrome 联调 |

### Python 常规更新步骤

1. 修改 [`pyproject.toml`](../../pyproject.toml) 后执行 `uv lock`（仅在明确目标升级时传 `--upgrade-package <pkg>`，禁止无目标全量 `uv lock --upgrade`）。
2. 执行 `uv lock --check && uv sync --frozen --extra dev`。
3. 验证本机支持的上下界版本与全量测试：
   ```bash
   uv lock --check
   uv run python -m pipeline.ffmpeg_env --check
   uv run pytest -q
   uv run --isolated --frozen --extra dev --python 3.14 pytest -q \
     tests/test_static.py tests/test_repo_guards.py tests/test_docs_invariants.py \
     tests/test_colab_worker.py tests/test_cloud_colab_cli.py tests/test_acquire.py \
     tests/test_paths.py tests/test_ffmpeg_env.py tests/test_desktop_core_isolation.py
   ```
4. 代码层面保持与未来大版本 API 兼容：禁止 `Image.LANCZOS` 等顶层重采样别名与 `Image.fromarray(..., mode=...)`（由 `test_no_deprecated_pillow_apis_in_codebase` 机械拦截）。

---

## 三、系统二进制与运行时能力契约

原则：**以运行时真实能力探测代替版本号猜测**。

- **`ffmpeg` / `ffprobe` / `libass`**：
  - 全仓运行时与字幕/章节测试统一经 [`pipeline/ffmpeg_env.py`](../../pipeline/ffmpeg_env.py)（`ffmpeg_cmd_name` / `ffprobe_cmd_name` / `resolve_ffmpeg` / `resolve_ffprobe`）解析二进制与滤镜能力。
  - Homebrew 自 FFmpeg 9 起将 `libass` 移入 keg-only 的 `ffmpeg-full`；当 `PATH` 缺失 `ffmpeg`/`ffprobe` 或 `PATH` 中的 `ffmpeg` 缺少 `ass` 滤镜时，Python 侧 `ffmpeg_env` 与 [`pipeline/preflight.sh`](../../pipeline/preflight.sh) 自动回落探测 `/opt/homebrew/opt/ffmpeg-full/bin`（Apple Silicon）与 `/usr/local/opt/ffmpeg-full/bin`（Intel macOS）；桌面端 `desktop/src/host/spawner.ts` 仅面向 Apple Silicon（`mac arm64`）打包，故 `homebrewPath` 仅纳入 `/opt/homebrew/opt/ffmpeg-full/bin` 与 `/opt/homebrew/bin`。
  - 多版本混装场景（`PATH` 默认 `ffmpeg` 缺 `libass` 而 `ffmpeg-full` 提供 `libass`）下，`probe_toolchain_capabilities()` 对非字幕路径 `default_ff` 与字幕路径 `libass_ff` 分别验真，禁止单边探针掩盖另一侧缺失滤镜或脚本参数故障。
  - 滤镜帮助探测免疫首行 Fontconfig / dyld 前导警告；滤镜脚本参数通过 1 帧 `lavfi` 真测优先选用 `-/filter:v`，仅老版 FFmpeg 回落 `-filter_script:v`；源码（仅精确豁免 `pipeline/ffmpeg_env.py` 顶层常量 `FILTER_SCRIPT_LEGACY`）禁止硬编码 `-vsync`、`-filter_script`、`-filter_complex_script`（由 `test_no_deprecated_ffmpeg_flags_in_codebase` 拦截）。
  - `loudnorm`（含 `render/audio.py`、`qc.py`、`bgm.py`）与 `blackdetect` stderr 解析统一经 `ffmpeg_env.extract_loudnorm_json`（支持嵌套 JSON、校必需键集、多块取尾）与 `ffmpeg_env.parse_blackdetect`。
- **`openrsync` / `ssh`**：`pipeline/cloud/transport.py` 所有文本子进程统一显式声明 `encoding="utf-8", errors="replace"`，避免 macOS `openrsync` 输出中文路径时抛 `UnicodeDecodeError`（`D184`）。
- **工具链自检入口**：
  - 核心自检：`./pipeline/preflight.sh`（检查 `data/`、`ffmpeg`+`libass`、`ffprobe`、`python3`、`fc-match`）。
  - 扩展诊断：`./pipeline/preflight.sh --tools`（追加 `ffmpeg_env --check`、`yt-dlp`/`yt-dlp-ejs`/`deno`/`aria2c`、`rsync`、`swift`、`node` 能力报告；可选工具缺失报 `WARN` 不阻断核心）。

---

## 四、桌面端 Node / Electron 升级规程

1. **供应链白名单策略**：[`desktop/package.json`](../../desktop/package.json) 保持全精确版本号（无 `^`/`~`）且禁止 `overrides`/`optionalDependencies`/`peerDependencies` 旁路，由 [`desktop/tests/static/guards.test.ts`](../../desktop/tests/static/guards.test.ts) 的 `TG-1` 强制守卫；`engines.node` 维持 `>=22.12.0`（匹配 Electron 44 与 Vitest 5 下界）。
2. **同主版本补丁 / 安全升级流程**：
   - 更新 `desktop/package.json` 精确版本号并同步更新 `TG-1` 白名单；
   - 执行 `cd desktop && npm install --package-lock-only && npm ci`；
   - 执行完整机检：`cd desktop && npm run typecheck && npm run test && npm run build`；
   - 检查 `npm audit` 变化（区分运行时依赖与 `electron-builder` 开发打包传递依赖）。
3. **当前暂缓的跨主版本迁移（须单独立项并在打包真机验收）**：
   - `vite 8.x` + `electron-vite 6.x` + `@vitejs/plugin-react 6.x`（Rolldown/Oxc 耦合大迁移，须打包版 + 全量 e2e 验证）；
   - `electron 45.x`（Chromium/Node ABI 升级，须真机打包 + Fuses/TCC/签名验真）；
   - `typescript 7.x`、`@playwright/test 1.66+`（绑定 e2e 浏览器二进制）、`lucide-react 1.91+`（图标集大跨度变更）。

---

## 五、云端依赖边界（Colab 单一真源与 AutoDL 预置环境）

1. **Colab 单一真源**：Colab 云端 GPU 依赖清单仅定义在 [`tools/colab_worker.py`](../../tools/colab_worker.py) 的 `COLAB_CLOUD_PACKAGES`，由 `ensure_colab_venv()` 统一负责缓存恢复、装包、烟测与原子发布（`ensure_colab_flash_attn` 无 `uv` 时自动回落 `venv_python -m pip`）。`pipeline/cloud_colab_cli.py` 与 `tools/ava_colab_bootstrap.ipynb` 不得另写第二份装包命令（由 `test_colab_install_single_source_enforced` 经 AST 机械拦截）。
2. **Colab 跨栈边界**：`qwen-tts 0.1.1` 精确钉死 `transformers==4.57.3`，而 `sentence-transformers>=6.0` 要求 `transformers>=5.0.0`。因此 `COLAB_CLOUD_PACKAGES` 显式锁定 `qwen-tts>=0.1.1,<0.2`、`transformers>=4.57.3,<5`、`sentence-transformers>=5.0,<6`、`huggingface_hub>=0.25,<1.0`，且不列出 `torch`（沿用 `--system-site-packages` 继承 Colab 预装 CUDA PyTorch）。
3. **Colab 缓存指纹与探测保护**：`ensure_colab_venv()` 在烟测（含 `sentence_transformers`、`huggingface_hub`、`pipeline` 与损坏 `flash_attn` 残留拦截）通过后，才向 `<venv>/.ava_venv_manifest.json` 写入 `spec_hash`（涵盖 `COLAB_CLOUD_PACKAGES`、Python 版本、宿主 `torch` 与 `cuda` 版本）。宿主 ABI 探测失败时禁止凭空 ABI 判定缓存等价，也禁止回写覆盖健康 Drive 缓存。
4. **AutoDL 远端依赖边界**：AutoDL 后端沿用远端镜像预置的 `/root/it-venv`（由 `pipeline/cloud/config.py` `DEFAULT_REMOTE_PYTHON` 指向），不经本仓库冷启动装包脚本自动改写；若需升级 AutoDL 远端模型依赖，须在真实 AutoDL 实例上升级验证并重跑 `cloud run ... tts` 实测后单独固化镜像。
5. **Colab 改包前本地可解性预检**：
   ```bash
   uv run python -c '
   import subprocess, tempfile
   from pathlib import Path
   from tools.colab_worker import COLAB_CLOUD_PACKAGES
   p = Path(tempfile.mktemp(suffix=".txt"))
   p.write_text("-e .\n" + "\n".join(COLAB_CLOUD_PACKAGES) + "\n")
   try:
       raise SystemExit(subprocess.run([
           "uv", "pip", "compile", str(p),
           "--python-version", "3.12",
           "--python-platform", "x86_64-unknown-linux-gnu",
       ]).returncode)
   finally:
       p.unlink(missing_ok=True)
   '
   ```

---

## 六、CI 防回归门禁与红线

- **CI 门禁**（[`.github/workflows/test.yml`](../../.github/workflows/test.yml)）：
  - `python`（`macos-latest / py3.12`）：`uv lock --check` → `uv sync --frozen` → `python -m pipeline.ffmpeg_env --check` → 全量 `pytest -q`。
  - `dep-compat`（`ubuntu-latest / py3.14`）：`uv lock --check` 校验全量锁文件 → `uv sync --frozen --extra dev --python 3.14` 动态跳过 Linux CUDA `torch`/`nvidia-*`/`cuda-*`/`triton` wheel（避免 2.9 GB 缓存驱逐） → 静态守卫、仓库守卫、文档不变量、Colab/acquire/paths/ffmpeg_env 纯函数与桌面隔离回归。
  - `desktop`（`ubuntu-latest / node 22`）：`uv sync --frozen --python 3.12`（同样跳过 Linux CUDA `torch`/`nvidia-*`）→ `npm ci` → `npm run typecheck && npm run test && npm run build`。
- **升级红线**：
  - 不通过删守卫、降级测试或调宽门禁阈值换取绿灯。
  - 缺少真机、实网或云端 GPU 实证条件时，不得盲目放开上界或宣称已验证通过。
  - 修改 `AGENTS.md`、`docs/`、`skills/`、`config/agent/` 等规则与流程文档后，须列明变更路径交人审阅。
