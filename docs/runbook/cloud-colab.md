# 云端后端参考：Google Colab / colab-drive 与多槽位并发

## 后端选择
- **`colab`（默认，走本机 `google-colab-cli`）**：
  - 一次性前置：人安装 `uv tool install google-colab-cli` 并运行 `python -m pipeline.cloud connect --provider colab`（可选 `--drive-auth` 复用 Drive venv 缓存）。
  - 日常运行：`cloud up --provider colab [--gpu T4|L4|A100]`（经 `cloud_colab_cli proxy` 守卫连接，按 CU 计费）；TTS 配音选 **T4** 即可，VLM 视觉打标（`captions`/`lib-captions`）推荐 **A100**。
  - 浏览器回退：无法使用 CLI 时显式走 `cloud connect --provider colab --browser-login` + `cloud up --provider colab --boot-mode browser`（[`tools/ava_colab_bootstrap.ipynb`](../../tools/ava_colab_bootstrap.ipynb) + `cloudflared`）。
- **`colab-drive`（零隧道兜底）**：Notebook 跑 `MODE = "drive"`，本机 `cloud connect --provider colab-drive --drive-root "<Drive同步目录>/ava_cloud"`，复用全套 `push/run/pull/logs/hold/down`。

## 切换与并发槽位
- 切默认后端用 `cloud use <autodl|colab|colab-drive>`（弹卡），单命令可用 `--provider <后端>` 覆盖。
- 并发重任务（如配音 + VLM 打标）可提议 `--slot <名|auto>`（重建加 `--recreate`，多账号 Colab 用 `--browser-profile`/`--notebook-url`），会话按 `data/cloud/sessions/<provider>_<slot>.json` 隔离；仅非默认槽位在跑时 `cloud down` 须显式带 `--slot`。

## 常见排障
- **已分配但「WebSocket SSH 握手未就绪」**：macOS 带 passphrase 的 `~/.ssh/id_ed25519` 仅靠 `~/.ssh/config` 对 `ava-colab` 启用 `UseKeychain yes`，非默认槽位（`ava-colab-s1` 等）不命中该段配置；重启后若 `ssh-add -l` 为空，非交互 SSH 会直接鉴权失败并触发自动释放。先跑 `ssh-add --apple-load-keychain` 加载私钥，再执行 `cloud up`。
