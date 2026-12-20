# 依赖升级与向前适配运维手册（DEPENDENCY-SOP）

> 低频运维手册：仅记录**代码中无法直观推断的阻塞解除条件、暂缓迁移清单与真机/云端验真规程**。精确约束、包清单、CI 步骤与静态守卫以 [`pyproject.toml`](../../pyproject.toml)、[`desktop/package.json`](../../desktop/package.json)、[`tools/colab_worker.py`](../../tools/colab_worker.py)、[`.github/workflows/test.yml`](../../.github/workflows/test.yml) 及 `tests/test_repo_guards.py` 为唯一真源。

## 一、阻塞上界解除与真机验真条件

| 项 | 解除 / 升级前置条件 | 升级后必跑验真 |
|---|---|---|
| Python `<3.15`（`N11`） | `onnxruntime` 发布 `cp315` wheel、`uv pip compile --python-version 3.15` 通过、Apple Silicon MLX 实算通过 | `uv lock --check && uv run --isolated --python 3.15 --extra dev pytest -q` + 真机 MLX 冒烟 |
| `numpy<2.5` | 本机装 `--extra apple` 完成真音频 `mlx-whisper` + `numba` JIT 实证 | `uv sync --extra apple --extra dev && uv run pytest -q` + 真音频 ASR 冒烟 + 同步 `tests/test_repo_guards.py` |
| `yt-dlp[default]` | 配置有效本机 Firefox cookies，实网无警告解析多档 YouTube 格式 | `uv run yt-dlp --no-cache-dir --cookies-from-browser ... -F <URL>` + `uv run pytest -q tests/test_acquire.py` |
| `crawl4ai` / `playwright` / `camoufox` | `camoufox` 上游支持 `playwright>=1.64` 且重拉本机缓存浏览器本体 | `uv pip compile` 同解 `--extra crawl --extra browser` + `uv run camoufox fetch` + `web_crawl`/`web_browser` 烟测 |
| `onnxruntime`（`N4`） | 切换非 `CPUExecutionProvider` 前须按新 provider 重标全部 `ccip_same/margin` | 重标验证后同步 `tests/test_repo_guards.py` |
| `chrome-devtools-mcp` | 人工审阅上游 release 变更后更新 `pipeline/agent/web_chrome.py::_PINNED_MCP_PACKAGE` | `uv run pytest -q tests/test_agent_chrome.py` + 本机后台 Chrome 联调 |

## 二、常规更新与云端边界

- **Python 更新**：改 `pyproject.toml` 后只用 `uv lock --upgrade-package <pkg>`（禁无目标全量 `uv lock --upgrade`），随后跑 `uv lock --check && uv sync --frozen --extra dev`、全量 `pytest` 与 3.14 向前兼容回归。
- **Desktop 补丁升级**：同步更新 `desktop/package.json` 精确版本与 `desktop/tests/static/guards.test.ts` `TG-1` 白名单 → `cd desktop && npm install --package-lock-only && npm ci && npm run typecheck && npm run test && npm run build` → 核查 `npm audit`。
- **Desktop 暂缓跨主版本迁移（须单独立项并打包真机验收）**：`vite 8.x` + `electron-vite 6.x` + `@vitejs/plugin-react 6.x`、`electron 45.x`、`typescript 7.x`、`@playwright/test 1.66+`、`lucide-react 1.91+`。
- **AutoDL 远端镜像**：沿用远端 `/root/it-venv`（`pipeline/cloud/config.py::DEFAULT_REMOTE_PYTHON`），不经仓库冷启动脚本自动覆写；升级须在真实实例验证 `cloud run ... tts` 后固化镜像。
- **Colab 改包本地可解性预检**：改动 `tools/colab_worker.py::COLAB_CLOUD_PACKAGES` 前，用 `uv pip compile --python-version 3.12 --python-platform x86_64-unknown-linux-gnu` 验证 `-e .` + 清单同解。

## 三、升级红线

- 不通过删守卫、降级测试或调宽阈值换取绿灯。
- 缺少真机、实网或云端 GPU 实证时，不得放开上界或宣称已验证通过。
- 修改 `AGENTS.md`、`docs/`、`skills/`、`config/agent/` 等规则与流程文档后，提交前交人审阅。
