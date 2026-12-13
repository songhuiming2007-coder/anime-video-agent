# 依赖向前适配专项治理方案

> 对应问题单：`D184`（`openrsync` 中文路径 `UnicodeDecodeError`）、`N4`（ONNX 固定 CPU）、`N11`（Python 3.15 上界）  
> 关联 ADR：`ADR-0001`、`ADR-0002`、`ADR-0003`、`ADR-0006`、`ADR-0014`、`ADR-0021`  
> 状态：已施工·完成红队整改复验（待复审与文档人审，2026-12-13）

---

## 一、目标与原则

本轮治理不是盲目拉高版本号，而是从根因消除依赖演进反复踩坑的结构性隐患，建立长期可持续的向前适配机制：

1. **代码层去版本脆性**：外部二进制路径与 CLI 参数改为运行时能力探测，消除对版本号或固定输出格式的隐式假设。
2. **依赖分层与契约显式化**：区分「可宽容范围」与「必须钉死/设上界」两类依赖；显式声明核心直接导入，杜绝依赖传递链意外消失；每条钉死或上界写清阻塞原因、解除条件与升级验真命令。
3. **诚实推进与诚实留白**：上游已修且本机可完整验真的问题直接落地；受上游阻塞或缺少真机/云端/实网条件无法实证的项（`mlx`、`numpy 2.5` + `numba` JIT、Python 3.15、云端 GPU、YouTube 实网探针、桌面端跨大版本迁移）维持原边界，落盘实测证据与解除门禁。
4. **机械防回归**：把关键契约固化进自动化守卫测试、`preflight.sh` 与 CI，并落盘可复用的依赖升级 SOP（`docs/dev/DEPENDENCY-SOP.md`）。

---

## 二、前置条件与调研基线

- **工作区**：独立 git worktree 分支 `chore/dep-forward-compat`（基线 `main` SHA `d6d1887849c8e2c4756e5542c552a85dfb713da9`），无实体 `data/` 目录。
- **本机工具链基线（2026-12-13 实测）**：
  - Python 虚拟环境：CPython `3.12.13`（`uv 0.11.21`）；本机同时存在 `3.13.14`、`3.14.5`、`3.15.0`。
  - 系统二进制：`ffmpeg 8.0.1`（Homebrew，带 `--enable-libass`）、`ffprobe 8.0.1`、`openrsync`（protocol 29 / rsync 2.6.9 compatible）、`deno 2.9.7`、`aria2c 1.37.0`、`node v22.22.0`、`npm 10.9.4`、`Apple Swift 6.4.2`。
- **基线自检结果**：
  - `uv run pytest -q tests/test_static.py tests/test_repo_guards.py tests/test_docs_invariants.py tests/test_shots.py tests/test_subtitle_metrics.py`：138 passed（15.47s）。
  - `cd desktop && npm run typecheck && npm run test`：56 files / 793 passed（36.81s）。
  - `./pipeline/preflight.sh`：因 worktree 无 `data/` 退出码 1，其余探针（`ffmpeg`、`ffprobe`、`python3`、`ffmpeg 带 libass`）通过。

---

## 三、五维全量调研结论与根因账本

### 3.1 Python 依赖、版本带与隐式导入

| 问题面 | 现状与实测证据（2026-12-13） | 根因判定 | 本轮处置 |
|---|---|---|---|
| **隐式传递依赖** | AST 扫描显示 `pipeline/` 直接导入 `huggingface_hub`（5 文件）、`sklearn`（`faces.py`）、`scipy`（`tts.py`），但 `pyproject.toml` 均未显式声明，仅靠 `sentence-transformers` 间接带入 | 上游拆包或换后端会直接触发 `ModuleNotFoundError` | 显式声明进 `pyproject.toml` 核心依赖，并加 AST 守卫测试 |
| **`requires-python = ">=3.12,<3.15"`（N11）** | `uv pip compile --python-version 3.15` 实测：`numba 0.68.1` 已提供 `cp315` wheel，但 **`onnxruntime`（最新 `1.32.0`）无 `cp315` wheel**；且 `mlx` 系列未在 3.15 真机实测 | 上游硬阻塞（`onnxruntime`）+ 本地 MLX 缺验证；旧注释仅写「numba 未支持」已失实 | 维持 `<3.15` 上界；更正 `pyproject.toml` 与 `N11` 阻塞证据 |
| **`numpy>=2.0,<2.5`** | PyPI `numba 0.67.0` / `0.68.1` 已支持 `numpy<2.6,>=1.22`；`uv pip compile` 试算可解析至 `numpy 2.5.5` + `numba 0.68.1`。但本 worktree 无 `--extra apple` 与真实模型/音频数据，无法做 `mlx-whisper` + `numba` JIT 真机验证 | 缺少真机 MLX + numba JIT 实证（按红线禁止盲放） | 维持 `<2.5` 上界，更新注释写明上游已支持与解除验真命令 |
| **`crawl` vs `browser` 隐性冲突** | `crawl4ai 0.9.6` 将依赖提升至 `playwright>=1.64.1`，而 `camoufox 0.5.6–0.5.9` 全部要求 `playwright<1.63`。`pyproject.toml` 原写 `crawl4ai>=0.9.4` 无上界，单独装 `--extra crawl` 会装入 `0.9.6 + playwright 1.66`，再装 `--extra browser` 即冲突降级 | 跨 extra 隐式版本约束未显式化 | 收紧为 `crawl4ai>=0.9.4,<0.9.6`，`camoufox==0.5.6` 与 `playwright>=1.62.0,<1.63` 保持钉死并补守卫 |
| **`yt-dlp[default]==2026.12.6`** | PyPI 最新 `2026.12.12`（同配 `yt-dlp-ejs==0.9.0`）；worktree 无 `data/browser-profile-firefox` 无法实跑 YouTube cookies 探针 | 缺少实网 YouTube 探针（按红线禁止盲升） | 维持钉死；在 `pipeline/acquire.py` 增加 EJS/`deno` 求解故障分类诊断与运行时能力探针 |
| **`mlx-audio`（ADR-0002）** | PyPI 最新 `0.6.10`（依赖 `transformers>=5.14.0`），`uv.lock` 为 `0.4.6`；ADR-0002 已被 ADR-0006 取代（主用 Qwen3-TTS），本地无 MLX 权重实测 | 缺 Apple Silicon 真机配音回读实测 | 维持 `mlx-audio>=0.4.6` 与锁版本，SOP 明确升级验真门禁 |
| **ONNX CPU 绑定（N4）** | `faces.py`、`vindex.py`、`tools/motion_decompose.py` 均显式传 `providers=["CPUExecutionProvider"]` | 若将来误启 CoreML 会使标定阈值静默失效 | 增加静态守卫禁止源码引入 `CoreMLExecutionProvider` |
| **Pillow 13 弃用/移除 API** | PyPI `pillow 13.0.0` 已发布；仓内发现 7 处已弃用/待移除调用：`Image.LANCZOS` / `Image.BILINEAR`（`vision.py`×3、`cover.py`、`vindex.py`）与 `Image.fromarray(..., mode=...)`（`motion_decompose.py`×2） | 升 Pillow 13 即崩或报大量弃用告警 | 本轮全部迁移至 `Image.Resampling.*` 与无 `mode=` 形态，并加静态守卫 |
| **`paths.py` HF 缓存检查** | `huggingface-hub 2.7.0` 已发布（`uv.lock` 为 `1.26.0`）；`paths.py` 直接访问 `_hf.HF_HUB_CACHE`，若未来重命名会抛无指引 `AttributeError` | 私有常量直接属性访问缺乏防御 | 改为 `_check_hf_cache_guard`：属性缺失或为空时当场 `SystemExit`（绝不静默放行），并补 `tests/test_paths.py` 三态单测 |

### 3.2 系统二进制与本机工具链

| 工具 | 现状与脆性点 | 本轮治本方案 |
|---|---|---|
| **`ffmpeg` / `ffprobe` / `libass`** | ① Homebrew 自 FFmpeg 9 起将 `libass` 移入 keg-only 的 `ffmpeg-full`，但 `preflight.sh` 仍提示「`brew install ffmpeg` 的默认版本带」；② Python 侧直调裸 `"ffmpeg"`，桌面端 `spawner.ts` 的 `homebrewPath` 不含 `/opt/homebrew/opt/ffmpeg-full/bin`，且 `CHECK_SCRIPT` 根本未开 `homebrewPath: true` 导致桌面端脚本检查静默退回 `check_px=False`；③ `shots.py` 硬写 `-/filter:v`（FFmpeg <7.1 不可用）；④ `render.py:_extract_loudnorm_json` 按首 `{` 到末 `}` 截取，stderr 出现其他花括号即炸；`qc.py` 与 `motion_render.py` 的 `blackdetect` 正则要求单空格 | 新建 `pipeline/ffmpeg_env.py`（E8）：按真实能力探针解析 `ffmpeg`（需 `libass` 时自动回落探测 Homebrew keg-only `ffmpeg-full`）、动态探测 `-/filter:v` vs `-filter_script:v`、统一二进制指纹签名；接入 `shots.py`/`subtitle_metrics.py`/`check_script.py`/`render.py`；加固 `loudnorm` JSON 与 `blackdetect` 解析；更新 `desktop/src/host/spawner.ts` 的 `homebrewPath` 与 `CHECK_SCRIPT`；升级 `preflight.sh`（支持 `ffmpeg-full`、`fc-match`、`--tools` 扩展探针） |
| **`openrsync`（D184）** | `pipeline/cloud.py` 的 `run_rsync` 与 `_ssh` 使用 `subprocess.run(..., text=True)` 未指定 `encoding`/`errors`，macOS `openrsync` 输出中文文件名时抛 `UnicodeDecodeError` | `cloud.py` 统一补 `encoding="utf-8", errors="replace"` 并补回归单测，推动 D184 进入待人验收 |
| **`yt-dlp` / `ejs` / `deno` / `aria2c`** | `acquire.py` 已有 `aria2c` 运行时探测与 `LenientSimpleCookie` 回退，但 `_probe_ytdlp_report` 未识别 EJS/`deno` JS 求解失败，无统一运行时诊断 | `acquire.py` 新增 `_ytdlp_error_hint` 区分登录与 EJS/`deno` 故障，新增 `yt_dlp_runtime_status()` 探针供 `preflight.sh --tools` 调用 |
| **macOS Vision（`ocr_vision.swift`）** | `swiftc -typecheck` 在 Swift 6.4.2 零警告通过；但缺参时会数组越界，`ocr.py` 未显式设 `encoding="utf-8", errors="replace"` | `ocr_vision.swift` 补参数个数守卫，`ocr.py` 补 `encoding`/`errors` |
| **Camoufox / Playwright / `chrome-devtools-mcp`** | `web_browser.py` 已禁用自动下载、`web_chrome.py` 安全钉死 `chrome-devtools-mcp@1.13.0`；`tools/motion_render.py` 缺少 `playwright` 时直接裸抛 `ModuleNotFoundError` | `motion_render.py` 补友好安装指引；其余维持安全钉死并记入 SOP |

### 3.3 桌面端 Node / Electron 依赖

- **全钉死策略根因**：`desktop/tests/static/guards.test.ts` 的 `TG-1`（Spec 8 §5.1）主动要求精确版本号白名单且禁用 `overrides`/`peerDependencies` 等旁路，属于供应链安全约束，**必须保留**。
- **`npm audit` 与可升级面分析**：基线存在 21 条告警（1 critical / 6 high / 14 moderate）。
  - **本轮可安全升级并完整验真（同主版本内安全/补丁升级）**：
    - `vite`: `7.3.6` → `7.3.8`（修复 5 条 High CVE）
    - `vitest`: `5.0.1` → `5.1.2`（修复 2 条 Moderate CVE，peer `vite ^7.0.0` 兼容）
    - `markdown-it`: `15.0.2` → `15.0.3`（修复 High CVE）
    - `electron`: `44.4.5` → `44.12.2`（修复 2 条 High CVE，同 Electron 44 系列）
    - `electron-builder`: `26.15.3` → `26.18.0`（同 26.x，刷新传递依赖）
    - `react` / `react-dom`: `19.3.0` → `19.3.1`，`@types/react`: `19.3.0` → `19.3.3`
    - `@codemirror/commands` `6.11.2`、`@codemirror/lang-markdown` `6.5.3`、`@codemirror/language` `6.13.1`、`@codemirror/view` `6.44.3`、`@lezer/highlight` `1.2.5`
    - 同步更新 `TG-1` 白名单，并在 `desktop/package.json` 补全 `"engines": { "node": ">=22.12.0" }`（与 Electron 44 / Vitest 5 / CI Node 22 对齐）。
  - **本轮明确不升（跨主版本破坏风险，写入 SOP 阻塞表）**：
    - `vite 8.4.2` + `electron-vite 6.0.0` + `@vitejs/plugin-react 6.3.1`（Oxc/Rolldown 耦合大迁移，需打包版 + e2e 全回归）
    - `electron 45.7.0`（跨大版本 Chromium/Node ABI，需真机打包 + TCC/Fuses 验真）
    - `typescript 7.0.2`（跨大版本重写）
    - `@playwright/test 1.66.0`（与 e2e 浏览器二进制耦合）、`lucide-react 1.91.0`（大跨度图标集变更）

### 3.4 云端 GPU / Colab 远端依赖

- **根因**：
  1. `pipeline/cloud_colab_cli.py` 与 `tools/ava_colab_bootstrap.ipynb` 双份硬编码 `uv pip install -e . qwen-tts funasr torch_complex 'transformers>=4.57' ...`，极易分叉。
  2. `qwen-tts 0.1.1` 精确钉死 `transformers==4.57.3`，而 `sentence-transformers>=6.0` 要求 `transformers>=5.0.0`；一旦云端装包不显式约束 `sentence-transformers>=5.0,<6` 与 `transformers>=4.57.3,<5`，解析会在未来直接失败。
  3. Drive 缓存键仅按 `py{major}{minor}`（`ava_venv_py312.tar.gz`）命名，不校验依赖清单指纹与 Colab 宿主 `torch`/`cuda` 版本（`--system-site-packages` 继承宿主 CUDA PyTorch），宿主机升级后可能静默复用不兼容 venv。
- **治本方案**：
  - 在 `tools/colab_worker.py` 建立单一真源：`COLAB_CLOUD_PACKAGES`、`build_colab_pip_install_argv()`、`colab_venv_spec_hash()`、`validate_venv_manifest()`、`ensure_colab_venv()`。
  - 缓存文件仍复用 `ava_venv_{py_tag}.tar.gz`（不往 Drive 堆多份数 GB 孤儿包），在 venv 内写入 `.ava_venv_manifest.json` 记录 `spec_hash` + 宿主 `torch`/`cuda` + Python 版本，恢复时硬校验，不匹配即诚实重建。
  - `pipeline/cloud_colab_cli.py` 与 `tools/ava_colab_bootstrap.ipynb` 统一委托 `colab_worker.ensure_colab_venv()`，并用静态守卫锁死禁止再写第二份 `uv pip install ... qwen-tts`。

### 3.5 CI 与回归基线

- **根因**：`.github/workflows/test.yml` 未跑 `uv lock --check`、`uv sync` 未带 `--frozen`、未测支持带上界 Python 3.14、未测 `electron-vite build`、也未校验 `ffmpeg` 除 `ass` 外的核心滤镜与能力。
- **治本方案**：
  - `python` job 增加 `uv lock --check`、`uv sync --frozen` 与 `python -m pipeline.ffmpeg_env --check` 能力门禁。
  - 新增 `dep-compat` job（`ubuntu-latest / py3.14`），跑 `uv lock --check`、`uv sync --frozen --extra dev --python 3.14` 及静态/仓库守卫/纯函数核心回归，提前暴露高版本 Python 破坏性变更。
  - `desktop` job 增加 `uv sync --frozen --python 3.12` 与 `npm run build` 产线构建验证。

---

## 四、分步改造清单（文件与原文锚点）

### 阶段 A：FFmpeg 运行时能力探测与桌面 PATH 适配
- **新增** `pipeline/ffmpeg_env.py`（`resolve_ffmpeg`、`resolve_ffprobe`、`ffmpeg_cmd_name`、`ffprobe_cmd_name`、`has_filter`、`filter_script_flag`、`ffmpeg_binary_sig`、`extract_loudnorm_json`、`parse_blackdetect`、`probe_toolchain_capabilities`、CLI `--check` / `--json`）；混装场景对 `default_ff` 与 `libass_ff` 双端验真，滤镜探针免疫前导告警，`extract_loudnorm_json` 支持嵌套 JSON / 必选键校验 / 尾部取块。
- 全仓运行时接线：`pipeline/shots.py`（`_extract_cmd` 同步使用 `ffmpeg_cmd_name` 与 `filter_script_flag`）、`pipeline/subtitle_metrics.py`、`pipeline/check_script.py`、`pipeline/render.py`、`pipeline/assemble.py`、`pipeline/qc.py`、`pipeline/bgm.py`（含 `extract_loudnorm_json` 迁移）、`pipeline/acquire.py`、`pipeline/asr.py`、`pipeline/cover.py`、`pipeline/ingest.py`、`pipeline/music_sync.py`、`pipeline/review.py`、`pipeline/tts.py`、`tools/motion_render.py` 统一收口 `ffmpeg_cmd_name()` / `ffprobe_cmd_name()` 与 `parse_blackdetect()`。
- 字幕/章节测试同步接线：`tests/test_subtitle_metrics.py` 与 `tests/test_chapters.py` 改用 `ffmpeg_env.resolve_ffmpeg(require_libass=True)` / `ffmpeg_cmd_name(require_libass=True)`。
- `desktop/src/host/spawner.ts`：
  - 锚点 `const path = homebrewPath ? "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"` → 前置 `/opt/homebrew/opt/ffmpeg-full/bin`（仍在系统四目录之后；桌面端仅面向 Apple Silicon `mac arm64`）；
  - 锚点 `case "CHECK_SCRIPT":` → 显式设 `homebrewPath: true`，避免桌面端静默跳过 `subtitle_metrics`。
  - 同步更新 `desktop/tests/host/spawner.test.ts` 与 `desktop/tests/host/sessions.test.ts` 的 PATH 断言。
- **新增/补充测试**：`tests/test_ffmpeg_env.py`、`tests/test_render.py`、`tests/test_bgm.py`、`tests/test_shots.py`。

### 阶段 B：D184 `openrsync` 修复、YouTube EJS 诊断、Pillow 13 与 OCR 加固
- `pipeline/cloud.py`：锚点 `return subprocess.run(cmd, capture_output=True, text=True)`（`run_rsync`）与 `_ssh`、`subprocess.run([*ssh_base(), ...])` → 全部显式加 `encoding="utf-8", errors="replace"`。
- `pipeline/acquire.py`：锚点 `def _probe_ytdlp_report(proc, c: dict) -> bool:` → 拆出纯函数 `_ytdlp_error_hint(err)` 同时识别登录缺失与 EJS/`deno` 求解故障；新增 `yt_dlp_runtime_status()`。
- `pipeline/agent/vision.py`、`pipeline/cover.py`、`pipeline/vindex.py`：所有 `Image.LANCZOS` / `Image.BILINEAR` → `Image.Resampling.*`。
- `tools/motion_decompose.py`：锚点 `Image.fromarray(np.dstack([rgb_u8, a_u8]), mode="RGBA")` 与 `Image.fromarray(normal_rgb, mode="RGB")` → 移除已弃用 `mode=` 参数。
- `pipeline/agent/ocr.py` 与 `pipeline/agent/ocr_vision.swift`：补 UTF-8 容错编码与参数个数保护。
- `pipeline/paths.py`：锚点 `_hf = sys.modules.get("huggingface_hub.constants")` → 抽为 `_check_hf_cache_guard`，模块提前导入但属性缺失时当场 `SystemExit`（绝不静默放行）。
- `tools/motion_render.py`：锚点 `from playwright.sync_api import sync_playwright` → 缺失时给出可执行安装指引。
- **补充测试**：`tests/test_cloud.py`、`tests/test_acquire.py`、`tests/test_paths.py`（及对应变异检验）。

### 阶段 C：Colab 云端依赖单一真源与缓存指纹校验
- `tools/colab_worker.py`：新增 `COLAB_CLOUD_PACKAGES`、`COLAB_VENV_MANIFEST_NAME`、`build_colab_pip_install_argv`、`colab_venv_spec_hash`、`validate_venv_manifest`、`ensure_colab_venv`；`ensure_colab_flash_attn` 无 `uv` 时回落 `venv_python -m pip` 且回滚卸载受异常保护；`probe_host_runtime_abi` 超时 60s 且失败不静默吞错、禁止覆盖 Drive 缓存或空 ABI 判等价；`restore_colab_venv_cache` 透传 `venv_name`；`write_venv_manifest` 置于 `_run_smoke()`（含 `sentence_transformers`/`huggingface_hub`/`pipeline` 与损坏 `flash_attn` 拦截）通过之后。
- `pipeline/cloud_colab_cli.py`：锚点 `def build_colab_remote_bootstrap_script(` → 委托 `colab_worker.ensure_colab_venv(...)`。
- `tools/ava_colab_bootstrap.ipynb`：Cell 1 第 3 步恢复/构建 venv 段 → 委托 `colab_worker.ensure_colab_venv(...)`。
- **补充测试**：`tests/test_colab_worker.py`、`tests/test_cloud_colab_cli.py`（及变异检验）。

### 阶段 D：依赖分层显式化与可验真安全补丁升级
- `pyproject.toml` + `uv.lock`：显式补齐 `huggingface-hub>=0.25`、`scikit-learn>=1.5`、`scipy>=1.13`；补 `crawl4ai>=0.9.4,<0.9.6`；完善分层注释；跑 `uv lock` 同步锁文件（不盲升未验真 ML 主包）。
- `desktop/package.json` + `desktop/package-lock.json` + `desktop/tests/static/guards.test.ts`：升级同大版本可验真补丁包，补 `"engines": { "node": ">=22.12.0" }`，同步 `TG-1`。

### 阶段 E：自动化守卫、`preflight.sh` 与 CI 加固
- `pipeline/preflight.sh`：修复 `ffmpeg` / `ffmpeg-full` 提示与探测、增加 `fc-match` 检查与 `--tools` 扩展诊断模式。
- `tests/test_repo_guards.py`：新增 6 项静态守卫（直接第三方导入全覆盖、禁废弃 FFmpeg 参数、禁 Pillow 13 弃用 API、`crawl4ai`/`playwright` 约束一致性、Colab 单一真源、ONNX 禁 CoreML），全部自带正反例自测。
- `.github/workflows/test.yml`：补 `uv lock --check`、`--frozen`、`ffmpeg_env --check`、新增 `dep-compat`（Python 3.14，动态跳过 Linux CUDA `torch`/`nvidia-*` 并纳入 `test_paths.py`/`test_ffmpeg_env.py`）与 `desktop` 的轻量同步 + `npm run build`。

### 阶段 F：依赖升级 SOP、入口文档与公开账本同步
- **新增** `docs/dev/DEPENDENCY-SOP.md`（中性规则语气，纳入 `OPERATIONAL_DOCS` 与 `docs/INDEX.md`），明确 Python/二进制/桌面端/Colab/AutoDL 边界与门禁。
- 同步更新 `README.md` 与 `README_EN.md`（`ffmpeg-full`、`uv sync --frozen`、`Node.js >= 22.12.0`）。
- 更新 `docs/dev/issues/README.md`：`D184` 转入 §二 已施工·待人验收，`N11` 补全 `onnxruntime` 无 `cp315` wheel 实测证据。

---

## 五、新常量与判据取值理由（E3）

- `HOMEBREW_FFMPEG_FULL_DIRS = ("/opt/homebrew/opt/ffmpeg-full/bin", "/usr/local/opt/ffmpeg-full/bin")`：Homebrew 在 Apple Silicon 与 Intel macOS 上安装 keg-only `ffmpeg-full` 的标准固定前缀（FFmpeg 9 起 `libass` 迁入该配方）。
- `crawl4ai>=0.9.4,<0.9.6`：2026-12-13 PyPI 元数据实测 `crawl4ai 0.9.5` 要求 `playwright>=1.49.0`，`0.9.6` 升为 `playwright>=1.64.1`，与 `camoufox<=0.5.9` 的 `playwright<1.63` 直接互斥。
- `COLAB_CLOUD_PACKAGES` 含 `sentence-transformers>=5.0,<6` 与 `transformers>=4.57.3,<5`：2026-12-13 `uv pip compile` 实测 `qwen-tts 0.1.1` 精确钉死 `transformers==4.57.3`，而 `sentence-transformers>=6.0` 要求 `transformers>=5.0.0`，显式设界避免未来升级无解。
- `desktop/package.json` `engines.node = ">=22.12.0"`：npm 元数据实测 `electron@44` 与 `vitest@5` 均声明 `node >= 22.12.0`。

---

## 六、测试与变异检验要求

- 所有新增/修改纯函数须有单元测试，且逐项执行变异检验（故意破坏判据确认对应测试转红，再恢复）。
- `tests/test_repo_guards.py` 每条新静态扫描器必须附带正反例合成片段自测（防假绿）。
- 禁止 mock `ffmpeg` 或模型；仅允许在 I/O 边界注入真实观测值（如真实 `openrsync` 非法 UTF-8 字节串、真实 `ffmpeg -h filter=ass` 输出片段）。

---

## 七、验证命令

```bash
uv lock --check
uv run python -m pipeline.ffmpeg_env --check
uv run pytest -q
cd desktop && npm ci && npm run typecheck && npm run test && npm run build
./pipeline/preflight.sh
./pipeline/preflight.sh --tools
```

---

## 八、明确不做的事（范围闸门）

- 不放开 `requires-python <3.15`（阻塞：`onnxruntime<=1.32.0` 无 `cp315` wheel，且 MLX 未在 3.15 实测）。
- 不放开 `numpy<2.5`（虽然 `numba 0.67+` 已支持 `<2.6`，但本 worktree 无 `--extra apple` 与真实音频/模型做 `mlx-whisper` + `numba` JIT 实证）。
- 不升级 `yt-dlp==2026.12.6`、`camoufox==0.5.6`、`mlx-audio` 锁版本、`chrome-devtools-mcp@1.13.0`（均缺少对应实网/真机/缓存验真条件）。
- 不做桌面端跨大版本迁移（`electron 45`、`vite 8`、`electron-vite 6`、`@vitejs/plugin-react 6`、`typescript 7`、`@playwright/test 1.66`、`lucide-react 1.91`）。
- 不运行 `git push` / `git rebase` / `git reset --hard`、不装全局 OS 包、不建实体 `data/` 目录、不改 `.env` 或无关 `config/*.example.json`。

---

## 九、完成判定

- [x] 阶段 A–F 全部落地并按职责拆分为原子提交
- [x] 所有新增/修改纯函数测试完成变异检验且全绿
- [x] `uv lock --check` 与全量 `uv run pytest -q` 通过
- [x] `cd desktop && npm run typecheck && npm run test && npm run build` 通过
- [x] `./pipeline/preflight.sh` 与 `./pipeline/preflight.sh --tools` 实跑并核对探针输出
- [x] `docs/dev/DEPENDENCY-SOP.md` 与所有文档改动列明待人审清单
