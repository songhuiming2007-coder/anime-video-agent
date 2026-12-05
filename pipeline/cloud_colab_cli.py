"""Google Colab 官方 CLI（`google-colab-cli`）接入封装（`pipeline/cloud_colab_cli.py`）。

取代脆弱的 Camoufox 浏览器自举与 `cloudflared` 隧道，成为 `provider == "colab"` 的默认主通道：
1. 本机优先发现用户级 `colab` 命令（如 `uv tool install google-colab-cli` 安装在 `~/.local/bin/colab`），
   不强绑项目 `.venv`，方便跨项目共用；亦兼容环境变量 `AVA_COLAB_CLI_BIN` 或当前解释器内安装的 `colab_cli`。
2. 会话元数据隔离在 `data/cloud/colab_cli_sessions.json`（不污染用户 `~/.config/colab-cli/sessions.json`），
   按槽位映射为确定性会话名 `ava-<slot>`。
3. SSH 走官方 WebSocket 通道（`colab ssh --proxy-mode`），经本模块 `proxy` 子命令作为 OpenSSH
   `ProxyCommand` 护卫：先校验 `sessions.json` 中存在该会话再拉起桥接，杜绝离线探测或手敲 `ssh`
   触发上游 `--proxy-mode` 静默自动开机计费。
4. 首次挂载 Google Drive 若遇到交互授权提示，在非交互 `cloud up` 中立刻安全降级走 `uv` 在线建 venv，
   绝不卡死等待回车。
"""

from __future__ import annotations

import argparse
import codecs
from collections.abc import Callable, Mapping, Sequence
import importlib.util
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any

from . import paths

# 上游 google-colab-cli GPU_ACCELERATORS 白名单（未知型号提前拒收，绝不静默升配）
VALID_COLAB_GPUS: tuple[str, ...] = ("T4", "L4", "G4", "A100", "H100")
DEFAULT_COLAB_GPU = "T4"

COLAB_CLI_HOST = "colab-runtime"
COLAB_CLI_USER = "root"
COLAB_CLI_INSTALL_HINT = "uv tool install google-colab-cli"
DEFAULT_REPO_URL = "https://github.com/songhuiming2007-coder/anime-video-agent.git"
DEFAULT_REPO_BRANCH = "main"

# Colab /colab/ssh 服务端拒绝 ssh-rsa，仅接受 Ed25519 / ECDSA 公钥
_SSH_KEY_CANDIDATES: tuple[str, ...] = ("id_ed25519", "id_ecdsa")
_SESSION_SLOT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

# 匹配非交互调用中 `colab` 触发登录或 Drive 授权提示的特征文本
# Google Colab usage API 在 `colab new` 刚分配 VM 后存在数秒最终一致性延迟：
# 写入时间短于该宽限期的 `sessions.json` 绝不因 `active_assignments == 0` 触发删库。
STALE_USAGE_GRACE_S = 60.0
_AUTH_PROMPT_MARKERS: tuple[str, ...] = (
    "Go to the following link",
    "Enter verification code",
    "Enter the authorization code",
    "authorization code",
    "applicationdefaultauthcode.html",
)
_DRIVE_AUTH_PROMPT_MARKERS: tuple[str, ...] = (
    "REQUIRED: Google Drive Authorization needed",
    "unauthorized_redirect_uri",
    "Press Enter after you have granted access",
)


# ---------------------------------------------------------------------------
# 第一节：纯函数与路径/参数解析层
# ---------------------------------------------------------------------------


def colab_cli_sessions_file(data_dir: Path | None = None) -> Path:
    """AVA 隔离的 `google-colab-cli` 会话元数据文件（`data/cloud/colab_cli_sessions.json`）。"""
    base = data_dir if data_dir is not None else paths.DATA
    return base / "cloud" / "colab_cli_sessions.json"


def colab_session_name_for_slot(slot: str = "default") -> str:
    """将 AVA 云端槽位映射为确定性 `colab` 会话名（如 `default` → `ava-default`）。"""
    s = (slot or "default").strip() or "default"
    if not _SESSION_SLOT_RE.fullmatch(s):
        raise ValueError(f"非法 Colab 会话槽位名: {slot!r}")
    return f"ava-{s}"


def normalize_colab_gpu(gpu: str | None, *, default: str = DEFAULT_COLAB_GPU) -> str:
    """校验并规范化 Colab GPU 型号（纯函数）。"""
    raw = (gpu or "").strip()
    chosen = raw.upper() if raw else default.upper()
    if chosen not in VALID_COLAB_GPUS:
        raise ValueError(
            f"不支持的 Colab GPU 型号 {gpu!r}（可选: {', '.join(VALID_COLAB_GPUS)}）"
        )
    return chosen


def resolve_colab_cli_command(
    *,
    explicit_bin: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    python_exe: str | None = None,
    allow_python_module: bool = True,
) -> list[str] | None:
    """按优先级解析 `google-colab-cli` 可执行命令（纯函数可注入）。

    优先级：
    1. 显式 `explicit_bin` 或环境变量 `AVA_COLAB_CLI_BIN`；
    2. `PATH` 中的 `colab`（`shutil.which("colab")`）；
    3. macOS/Linux 常见用户工具目录（`~/.local/bin/colab`、`/opt/homebrew/bin/colab`、`/usr/local/bin/colab`），
       解决 Electron GUI 启动时 `PATH` 缺少 `~/.local/bin` 导致找不到 `uv tool install` 安装项的问题；
    4. 当前 Python 环境已装 `colab_cli.cli` 时回落 `[sys.executable, "-m", "colab_cli.cli"]`。
    """
    env_map = env if env is not None else os.environ
    override = (explicit_bin or env_map.get("AVA_COLAB_CLI_BIN") or "").strip()
    if override:
        expanded = os.path.expanduser(override)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return [expanded]
        found = which(override)
        if found:
            return [found]
        return None

    found = which("colab")
    if found:
        return [found]

    home_dir = home if home is not None else Path.home()
    for cand in (
        home_dir / ".local" / "bin" / "colab",
        Path("/opt/homebrew/bin/colab"),
        Path("/usr/local/bin/colab"),
    ):
        try:
            if cand.is_file() and os.access(cand, os.X_OK):
                return [str(cand)]
        except OSError:
            continue

    if allow_python_module:
        try:
            if importlib.util.find_spec("colab_cli.cli") is not None:
                return [python_exe or sys.executable, "-m", "colab_cli.cli"]
        except (ImportError, ValueError):
            pass
    return None


def require_colab_cli_command(
    *,
    explicit_bin: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> list[str]:
    """解析 `colab` CLI 命令；未安装时抛明确指引异常。"""
    cmd = resolve_colab_cli_command(explicit_bin=explicit_bin, which=which, env=env, home=home)
    if cmd is None:
        raise RuntimeError(
            "未检测到官方 Google Colab CLI (`colab`)。\n"
            f"     安装命令（跨项目共用，推荐）: {COLAB_CLI_INSTALL_HINT}\n"
            "     如已安装但不在默认 PATH，可设置环境变量 AVA_COLAB_CLI_BIN=/路径/to/colab；\n"
            "     或临时回退旧浏览器通道: cloud up --provider colab --boot-mode browser"
        )
    return cmd


def _is_rsa_key_file(key_path: Path) -> bool:
    """检测指定 SSH 私钥或对应 `.pub` 是否为服务端拒绝的 `ssh-rsa` 密钥。"""
    pub = key_path if key_path.suffix == ".pub" else key_path.with_name(key_path.name + ".pub")
    if pub.is_file():
        try:
            first = pub.read_text(encoding="utf-8", errors="replace").strip()
            if first.startswith("ssh-rsa "):
                return True
        except OSError:
            pass
    if key_path.name in ("id_rsa", "id_rsa.pub"):
        return True
    return False


def resolve_ssh_identity(
    explicit: str | Path | None = None,
    *,
    home: Path | None = None,
) -> Path:
    """解析用于 Colab WebSocket SSH 的私钥路径（仅允许 Ed25519 / ECDSA，拒 RSA）。"""
    if explicit:
        raw = Path(os.path.expanduser(str(explicit)))
        priv = raw.with_suffix("") if raw.suffix == ".pub" else raw
        if not priv.is_file():
            raise ValueError(f"指定的 SSH 私钥不存在: {priv}")
        if _is_rsa_key_file(priv) or _is_rsa_key_file(raw):
            raise ValueError(
                f"Colab SSH 服务端拒绝 RSA 密钥（{priv}）。"
                "请改用 Ed25519 密钥（`ssh-keygen -t ed25519`）并通过 --identity 指定。"
            )
        return priv

    ssh_dir = (home if home is not None else Path.home()) / ".ssh"
    for name in _SSH_KEY_CANDIDATES:
        cand = ssh_dir / name
        if cand.is_file():
            return cand
    raise ValueError(
        f"在 {ssh_dir} 未找到可用的 Ed25519/ECDSA SSH 密钥（Colab 拒绝 ssh-rsa）。\n"
        "     请先生成密钥: ssh-keygen -t ed25519"
    )


def session_exists_in_store(sessions_file: Path, session_name: str) -> bool:
    """只读检查 `colab_cli_sessions.json` 中是否存在有效的命名会话（零网络、防误开机）。"""
    if not session_name or not sessions_file.is_file():
        return False
    try:
        data = json.loads(sessions_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    entry = data.get(session_name)
    if not isinstance(entry, dict):
        return False
    return bool(str(entry.get("endpoint") or "").strip() and str(entry.get("url") or "").strip())


def remove_session_from_store(sessions_file: Path, session_name: str) -> bool:
    """从 `colab_cli_sessions.json` 中原子剔除指定过期/已释放会话（存在并删除返 True）。"""
    if not session_name or not sessions_file.is_file():
        return False
    try:
        data = json.loads(sessions_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or session_name not in data:
        return False
    data.pop(session_name, None)
    try:
        paths.atomic_write(sessions_file, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        return False
    return True


def sessions_store_age_seconds(sessions_file: Path, *, now: float | None = None) -> float | None:
    """返回 `colab_cli_sessions.json` 距上次写入经过的秒数；不存在或不可读返回 None。"""
    try:
        mtime = sessions_file.stat().st_mtime
    except OSError:
        return None
    cur = time.time() if now is None else float(now)
    return max(0.0, cur - mtime)


def build_colab_cli_args(
    cli_cmd: Sequence[str],
    sessions_file: Path,
    subargs: Sequence[str],
    *,
    auth_provider: str | None = None,
) -> list[str]:
    """拼装带隔离 `--config` 的 `colab` 子进程参数列表（纯函数）。"""
    cmd = [*cli_cmd, "--config", str(sessions_file)]
    if auth_provider:
        cmd.extend(["--auth", auth_provider])
    cmd.extend(subargs)
    return cmd


def build_colab_proxy_command(
    session_name: str,
    sessions_file: Path,
    *,
    identity: Path | str | None = None,
    python_exe: str | None = None,
    cli_bin: str | None = None,
    auth_provider: str | None = None,
) -> str:
    """生成写入 `data/cloud/ssh_config` 的防误开机 `ProxyCommand`（纯函数）。

    调用 `python -m pipeline.cloud_colab_cli proxy ...`：先查 `sessions.json`，会话不存在直接退出码 2，
    防止 `cloud status` / `doctor` / 手敲 `ssh` 触发上游 `colab ssh --proxy-mode` 静默开出新计费 VM。
    """
    argv = [
        python_exe or sys.executable,
        "-m",
        "pipeline.cloud_colab_cli",
        "proxy",
        "--config",
        str(sessions_file),
        "--session",
        session_name,
    ]
    if identity:
        argv.extend(["--identity", str(identity)])
    if cli_bin:
        argv.extend(["--cli-bin", cli_bin])
    if auth_provider:
        argv.extend(["--auth", auth_provider])
    return shlex.join(argv)


def parse_colab_usage(raw: str) -> dict[str, Any] | None:
    """解析 `colab usage` 输出为结构化余额/消耗速率/活跃数（纯函数）。"""
    if not raw or not raw.strip():
        return None
    bal_m = re.search(r"Current\s+balance:\s*([0-9]+(?:\.[0-9]+)?)\s*compute\s+units", raw, re.IGNORECASE)
    rate_m = re.search(r"Usage\s+rate:\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*hr", raw, re.IGNORECASE)
    act_m = re.search(r"Active\s+assignments:\s*([0-9]+)", raw, re.IGNORECASE)
    if not (bal_m or rate_m or act_m):
        return None
    out: dict[str, Any] = {}
    if bal_m:
        out["balance_cu"] = float(bal_m.group(1))
    if rate_m:
        out["rate_cu_per_hr"] = float(rate_m.group(1))
    if act_m:
        out["active_assignments"] = int(act_m.group(1))
    return out


def parse_colab_whoami(raw: str) -> dict[str, str] | None:
    """解析 `colab whoami` 输出的邮箱与认证通道（纯函数）。"""
    if not raw or not raw.strip():
        return None
    email_m = re.search(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", raw)
    prov_m = re.search(r"(?:auth|provider)\s*[:=]\s*([A-Za-z0-9_-]+)", raw, re.IGNORECASE)
    if not email_m and not prov_m:
        return None
    out: dict[str, str] = {}
    if email_m:
        out["email"] = email_m.group(1)
    if prov_m:
        out["provider"] = prov_m.group(1)
    return out


def output_requests_auth(text: str) -> bool:
    """检测非交互子进程输出是否卡在 Google OAuth 登录提示。"""
    low = (text or "").lower()
    return any(m.lower() in low for m in _AUTH_PROMPT_MARKERS)


def output_requests_drive_auth(text: str) -> bool:
    """检测 `colab drivemount` 输出是否需要人工在浏览器完成首次 Drive 授权。"""
    low = (text or "").lower()
    return any(m.lower() in low for m in _DRIVE_AUTH_PROMPT_MARKERS)


def build_colab_remote_bootstrap_script(
    *,
    repo_url: str = DEFAULT_REPO_URL,
    repo_branch: str = DEFAULT_REPO_BRANCH,
    remote_root: str = "/content/anime-video-agent",
    remote_models: str = "/content/models",
    remote_log_dir: str = "/content/logs",
    remote_python: str = "/content/venv/bin/python",
    drive_cache_dir: str = "/content/drive/MyDrive/ava_cache",
    use_drive_cache: bool = True,
) -> str:
    """生成通过 SSH 在全新 Colab VM 上执行的幂等初始化脚本（纯函数）。

    完成五件事：
    1. 补齐远端 `data/{library,episodes,voice,cloud}`、`remote_log_dir`、`remote_models` 骨架；
    2. 确保 `tmux` 与 `rsync` 可用（缺则静默 apt 安装）；
    3. 克隆或更新仓库到 `remote_root`；
    4. 优先从 Drive 缓存恢复 `/content/venv`（校验 `.sha256`），无缓存则用 `uv venv --system-site-packages`
       在线秒建（复用 Colab 预装 CUDA PyTorch），并做 `torch / qwen_tts / transformers / funasr` 导入烟测；
    5. 如 Drive 已挂载且缓存缺失/更新，原子回写 Drive 缓存以便下次秒开。
    """
    q_repo_url = shlex.quote(repo_url)
    q_branch = shlex.quote(repo_branch)
    q_root = shlex.quote(remote_root)
    q_models = shlex.quote(remote_models)
    q_logs = shlex.quote(remote_log_dir)
    venv_dir = str(Path(remote_python).parent.parent)
    q_venv = shlex.quote(venv_dir)
    q_drive_cache = shlex.quote(drive_cache_dir)
    use_drive_flag = "1" if use_drive_cache else "0"

    return (
        "set -euo pipefail\n"
        f"mkdir -p {q_logs} {q_models}\n"
        "if ! command -v tmux >/dev/null 2>&1 || ! command -v rsync >/dev/null 2>&1; then\n"
        "  DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null 2>&1 && "
        "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq tmux rsync >/dev/null 2>&1\n"
        "fi\n"
        f"if [ ! -d {q_root}/.git ]; then\n"
        f"  git clone --depth 1 -b {q_branch} {q_repo_url} {q_root}\n"
        "else\n"
        f"  git -C {q_root} fetch origin {q_branch} --depth 1 >/dev/null 2>&1 && "
        f"git -C {q_root} reset --hard origin/{q_branch} >/dev/null 2>&1\n"
        "fi\n"
        f"mkdir -p {q_root}/data/library {q_root}/data/episodes {q_root}/data/voice {q_root}/data/cloud\n"
        "python3 - <<'AVA_PY_BOOT'\n"
        "import os, shutil, subprocess, sys\n"
        "from pathlib import Path\n"
        f"REPO_DIR = Path({remote_root!r})\n"
        f"VENV_DIR = Path({venv_dir!r})\n"
        f"DRIVE_CACHE = Path({drive_cache_dir!r})\n"
        f"USE_DRIVE = {use_drive_flag!r} == '1'\n"
        "sys.path.insert(0, str(REPO_DIR))\n"
        "from tools import colab_worker\n"
        "venv_py = VENV_DIR / 'bin' / 'python'\n"
        "smoke_code = (\n"
        "    'import torch, qwen_tts, transformers; '\n"
        "    'from funasr import AutoModel; '\n"
        "    'print(\"[OK] VENV CUDA:\", torch.cuda.is_available(), '\n"
        "    'torch.cuda.get_device_name(0) if torch.cuda.is_available() else \"CPU\")'\n"
        ")\n"
        "def run_smoke():\n"
        "    return subprocess.run([str(venv_py), '-c', smoke_code], check=False).returncode == 0\n"
        "py_tag = f'py{sys.version_info.major}{sys.version_info.minor}'\n"
        "drive_mounted = USE_DRIVE and DRIVE_CACHE.parent.is_dir()\n"
        "if drive_mounted:\n"
        "    DRIVE_CACHE.mkdir(parents=True, exist_ok=True)\n"
        "venv_tar = DRIVE_CACHE / f'ava_venv_{py_tag}.tar.gz'\n"
        "restored = False\n"
        "force_pub = False\n"
        "if venv_py.is_file() and run_smoke():\n"
        "    restored = True\n"
        "elif drive_mounted and venv_tar.is_file():\n"
        "    print(f'[*] 从 Drive 缓存恢复 venv: {venv_tar}', flush=True)\n"
        "    if colab_worker.restore_colab_venv_cache(venv_tar, VENV_DIR.parent):\n"
        "        _, mutated = colab_worker.ensure_colab_flash_attn(venv_py)\n"
        "        if run_smoke():\n"
        "            restored = True\n"
        "            if mutated:\n"
        "                colab_worker.publish_colab_venv_cache(VENV_DIR, venv_tar, force=True)\n"
        "        else:\n"
        "            shutil.rmtree(VENV_DIR, ignore_errors=True)\n"
        "            force_pub = True\n"
        "    else:\n"
        "        force_pub = True\n"
        "if not restored:\n"
        "    print('[*] 在线构建 /content/venv（复用 Colab 预装 CUDA PyTorch）...', flush=True)\n"
        "    if not shutil.which('uv'):\n"
        "        subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', 'uv'], check=True)\n"
        "    if VENV_DIR.exists():\n"
        "        shutil.rmtree(VENV_DIR, ignore_errors=True)\n"
        "    subprocess.run(['uv', 'venv', '--system-site-packages', '--python', sys.executable, str(VENV_DIR)], check=True)\n"
        "    subprocess.run([\n"
        "        'uv', 'pip', 'install', '--python', str(venv_py),\n"
        "        '-e', str(REPO_DIR),\n"
        "        'qwen-tts', 'funasr', 'torch_complex', 'transformers>=4.57',\n"
        "        'accelerate', 'soundfile', 'scipy', 'huggingface_hub', 'hf_transfer',\n"
        "    ], check=True)\n"
        "    colab_worker.try_install_flash_attn_wheel(venv_py)\n"
        "    if not run_smoke():\n"
        "        raise SystemExit('FAIL /content/venv 构建后烟测失败')\n"
        "    if drive_mounted:\n"
        "        print(f'[*] 备份 venv 到 Drive 缓存: {venv_tar}', flush=True)\n"
        "        colab_worker.publish_colab_venv_cache(VENV_DIR, venv_tar, force=force_pub)\n"
        "AVA_PY_BOOT\n"
    )


def build_kernel_unassign_watcher_code(
    unassign_path: str = "/content/.ava_unassign",
    poll_s: float = 5.0,
) -> str:
    """生成注入 Colab Jupyter 内核的轻量守护线程代码（纯函数）。

    线程为 daemon 且单例防重复启动，立即返回不阻塞内核：当远端 `watchdog.sh` 空闲超时写入
    `unassign_path` 时，由内核侧调用 `google.colab.runtime.unassign()` 释放运行时，本机合盖也能止损。
    """
    return (
        "import os, threading, time\n"
        "if not globals().get('_AVA_UNASSIGN_WATCHER_STARTED'):\n"
        "    globals()['_AVA_UNASSIGN_WATCHER_STARTED'] = True\n"
        "    def _ava_watch_unassign():\n"
        f"        flag = {unassign_path!r}\n"
        "        while True:\n"
        "            if os.path.exists(flag):\n"
        "                try:\n"
        "                    from google.colab import runtime\n"
        "                    runtime.unassign()\n"
        "                except Exception:\n"
        "                    pass\n"
        "                break\n"
        f"            time.sleep({float(poll_s)!r})\n"
        "    threading.Thread(target=_ava_watch_unassign, daemon=True, name='ava-unassign-watcher').start()\n"
        "print('AVA_UNASSIGN_WATCHER_OK')\n"
    )


# ---------------------------------------------------------------------------
# 第二节：运行时子进程交互封装
# ---------------------------------------------------------------------------


def check_auth_status(
    *,
    sessions_file: Path,
    cli_cmd: Sequence[str],
    auth_provider: str | None = None,
    timeout_s: int = 20,
) -> tuple[bool, str, dict[str, str] | None]:
    """非交互检查 `colab` OAuth2 登录态（`stdin=DEVNULL`，绝不阻塞）。"""
    cmd = build_colab_cli_args(cli_cmd, sessions_file, ["whoami"], auth_provider=auth_provider)
    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"检测 Colab 登录态失败: {exc}", None
    combined = f"{res.stdout}\n{res.stderr}".strip()
    if res.returncode == 0 and not output_requests_auth(combined):
        info = parse_colab_whoami(combined)
        label = (info or {}).get("email") or "已登录"
        return True, label, info
    if output_requests_auth(combined):
        return False, "尚未完成 Google Colab CLI 登录（需要一次性 OAuth 授权）", None
    tail = (combined.splitlines() or ["未知错误"])[-1][:160]
    return False, f"Colab CLI 认证未就绪: {tail}", None


def interactive_cli_login(
    *,
    sessions_file: Path,
    cli_cmd: Sequence[str],
    auth_provider: str | None = None,
) -> dict[str, str] | None:
    """在交互终端触发一次 `colab whoami` 完成 OAuth2 登录并存入系统钥匙串。"""
    if not sys.stdin.isatty():
        raise RuntimeError(
            "当前为非交互终端（无 TTY），无法完成 Google OAuth 交互登录。\n"
            "     请在系统终端手工执行一次: python -m pipeline.cloud connect --provider colab"
        )
    sessions_file.parent.mkdir(parents=True, exist_ok=True)
    cmd = build_colab_cli_args(cli_cmd, sessions_file, ["whoami"], auth_provider=auth_provider)
    rc = subprocess.call(cmd)
    if rc != 0:
        raise RuntimeError(f"Google Colab CLI 交互登录未完成（退出码 {rc}）")
    ok, msg, info = check_auth_status(
        sessions_file=sessions_file,
        cli_cmd=cli_cmd,
        auth_provider=auth_provider,
    )
    if not ok:
        raise RuntimeError(f"登录校验未通过: {msg}")
    return info


def allocate_colab_runtime(
    session_name: str,
    *,
    gpu: str = DEFAULT_COLAB_GPU,
    high_mem: bool = False,
    sessions_file: Path,
    cli_cmd: Sequence[str],
    auth_provider: str | None = None,
    timeout_s: int = 180,
) -> str:
    """调用 `colab new` 分配 GPU 运行时（非交互，失败返回可读诊断）。"""
    norm_gpu = normalize_colab_gpu(gpu)
    sessions_file.parent.mkdir(parents=True, exist_ok=True)
    subargs = ["new", "-s", session_name, "--gpu", norm_gpu]
    if high_mem:
        subargs.append("--high-mem")
    cmd = build_colab_cli_args(cli_cmd, sessions_file, subargs, auth_provider=auth_provider)
    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"colab new 分配 {norm_gpu} 超时（>{timeout_s}s）") from exc
    except OSError as exc:
        raise RuntimeError(f"无法执行 colab CLI: {exc}") from exc

    combined = f"{res.stdout}\n{res.stderr}".strip()
    if output_requests_auth(combined):
        raise RuntimeError(
            "Google Colab CLI 尚未登录或凭据已失效。\n"
            "     请先在终端执行一次: python -m pipeline.cloud connect --provider colab"
        )
    if res.returncode != 0:
        tail = "\n".join(combined.splitlines()[-6:]) if combined else f"退出码 {res.returncode}"
        raise RuntimeError(f"colab new 分配 {norm_gpu} 失败:\n{tail}")
    if not session_exists_in_store(sessions_file, session_name):
        raise RuntimeError(
            f"colab new 返回 0，但在 {sessions_file} 中未找到会话 {session_name!r}。"
        )
    return combined


def stop_colab_runtime(
    session_name: str,
    *,
    sessions_file: Path,
    cli_cmd: Sequence[str],
    auth_provider: str | None = None,
    timeout_s: int = 60,
    force_call: bool = False,
) -> tuple[bool, str]:
    """调用 `colab stop -s <session>` 直接经官方 API 释放运行时并停止计费。

    `force_call=True` 用于刚分配 VM 后的失败回滚路径：即使本地 `sessions.json` 因故缺失，
    仍强制发出真实的 `colab stop`，避免跳过停机造成计费 VM 孤儿。
    """
    if not force_call and not session_exists_in_store(sessions_file, session_name):
        return True, f"本地会话表无 {session_name} 记录（可能已释放）"
    cmd = build_colab_cli_args(cli_cmd, sessions_file, ["stop", "-s", session_name], auth_provider=auth_provider)
    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"colab stop 执行异常: {exc}"
    combined = f"{res.stdout}\n{res.stderr}".strip()
    if res.returncode == 0 or "not found" in combined.lower():
        remove_session_from_store(sessions_file, session_name)
        return True, combined or "Session terminated."
    return False, combined or f"退出码 {res.returncode}"


def try_mount_drive_noninteractive(
    session_name: str,
    *,
    sessions_file: Path,
    cli_cmd: Sequence[str],
    auth_provider: str | None = None,
    timeout_s: int = 45,
) -> tuple[bool, str]:
    """非交互尝试静默挂载 Google Drive；一旦检测到首次授权提示立即终止，绝不挂死。"""
    cmd = build_colab_cli_args(
        cli_cmd, sessions_file, ["drivemount", "-s", session_name], auth_provider=auth_provider
    )
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
    except OSError as exc:
        return False, f"启动 colab drivemount 失败: {exc}"

    chunks: list[str] = []
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    deadline = time.monotonic() + max(5, int(timeout_s))
    auth_needed = False
    timed_out = False
    sel = selectors.DefaultSelector()
    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)
        sel.register(fd, selectors.EVENT_READ)
        eof = False
        while not eof:
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
                break
            events = sel.select(timeout=min(0.25, rem))
            if events:
                try:
                    raw = os.read(fd, 4096)
                except BlockingIOError:
                    continue
                except OSError:
                    eof = True
                    break
                if not raw:
                    tail_txt = decoder.decode(b"", final=True)
                    if tail_txt:
                        chunks.append(tail_txt)
                    eof = True
                    break
                piece = decoder.decode(raw)
                if piece:
                    chunks.append(piece)
                    if output_requests_drive_auth("".join(chunks)):
                        auth_needed = True
                        proc.terminate()
                        try:
                            proc.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            try:
                                proc.wait(timeout=3)
                            except subprocess.TimeoutExpired:
                                pass
                        break
            elif proc.poll() is not None:
                # 排空非阻塞管道剩余字节
                while True:
                    try:
                        raw = os.read(fd, 4096)
                    except (BlockingIOError, OSError):
                        break
                    if not raw:
                        break
                    piece = decoder.decode(raw)
                    if piece:
                        chunks.append(piece)
                tail_txt = decoder.decode(b"", final=True)
                if tail_txt:
                    chunks.append(tail_txt)
                break
    finally:
        sel.close()
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass

    joined = "".join(chunks).strip()
    if auth_needed or output_requests_drive_auth(joined):
        return False, "drive_auth_required"
    if timed_out:
        return False, f"drivemount 超时（>{timeout_s}s）"
    if proc.returncode == 0 and ("Mounted at" in joined or "already mounted" in joined.lower()):
        return True, "mounted"
    tail = (joined.splitlines() or [f"退出码 {proc.returncode}"])[-1][:160]
    return False, tail


def interactive_drive_mount(
    session_name: str,
    *,
    sessions_file: Path,
    cli_cmd: Sequence[str],
    auth_provider: str | None = None,
) -> bool:
    """交互终端运行 `colab drivemount`（供 `cloud connect --provider colab --drive-auth` 一次性授权）。"""
    if not sys.stdin.isatty():
        raise RuntimeError(
            "当前为非交互终端（无 TTY），无法完成 Google Drive 交互授权。\n"
            "     请在系统终端手工执行: python -m pipeline.cloud connect --provider colab --drive-auth"
        )
    cmd = build_colab_cli_args(
        cli_cmd, sessions_file, ["drivemount", "-s", session_name], auth_provider=auth_provider
    )
    return subprocess.call(cmd) == 0


def start_kernel_unassign_watcher(
    session_name: str,
    *,
    unassign_path: str = "/content/.ava_unassign",
    sessions_file: Path,
    cli_cmd: Sequence[str],
    auth_provider: str | None = None,
    timeout_s: int = 25,
) -> bool:
    """经 `colab exec` 在内核内拉起 `.ava_unassign` 监听线程（失败不阻塞开机）。"""
    cmd = build_colab_cli_args(
        cli_cmd,
        sessions_file,
        ["exec", "-s", session_name, "--timeout", str(max(10, int(timeout_s)))],
        auth_provider=auth_provider,
    )
    code = build_kernel_unassign_watcher_code(unassign_path=unassign_path)
    try:
        res = subprocess.run(
            cmd,
            input=code,
            capture_output=True,
            text=True,
            timeout=timeout_s + 5,
            check=False,
        )
        return res.returncode == 0 and "AVA_UNASSIGN_WATCHER_OK" in (res.stdout or "")
    except (OSError, subprocess.TimeoutExpired):
        return False


def query_colab_usage(
    *,
    sessions_file: Path,
    cli_cmd: Sequence[str],
    auth_provider: str | None = None,
    timeout_s: int = 15,
) -> dict[str, Any] | None:
    """读取 `colab usage` 真实 CU 余额与速率；失败返回 None（绝不阻塞 status）。"""
    cmd = build_colab_cli_args(cli_cmd, sessions_file, ["usage"], auth_provider=auth_provider)
    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    return parse_colab_usage(res.stdout or "")


# ---------------------------------------------------------------------------
# 第三节：OpenSSH ProxyCommand 护卫入口（`python -m pipeline.cloud_colab_cli proxy ...`）
# ---------------------------------------------------------------------------


def run_proxy_guard(
    sessions_file: Path,
    session_name: str,
    *,
    identity: str | None = None,
    cli_bin: str | None = None,
    auth_provider: str | None = None,
    runner: Callable[[list[str]], int] | None = None,
    check_live_usage: bool | None = None,
    stale_grace_s: float = STALE_USAGE_GRACE_S,
) -> int:
    """OpenSSH ProxyCommand 防误开机守卫：仅当本地 `sessions.json` 存在且未过期时才桥接 WebSocket。

    注：上游 `colab usage` 仅返回账号聚合 `active_assignments`；多槽位并发下若仅单一槽位在远端过期
    而其他槽位仍活跃（`active_assignments >= 1`），此聚合检查不会误杀，需经 SSH 失败或显式 `cloud down` 清理。
    """
    if not session_exists_in_store(sessions_file, session_name):
        print(
            f"[ava-colab] 会话 {session_name!r} 不存在于 {sessions_file}（可能未开机或已释放），"
            "已拦截自动建机。",
            file=sys.stderr,
        )
        return 2
    try:
        cli_cmd = require_colab_cli_command(explicit_bin=cli_bin)
    except RuntimeError as exc:
        print(f"[ava-colab] {exc}", file=sys.stderr)
        return 2

    should_check_usage = (runner is None) if check_live_usage is None else bool(check_live_usage)
    age_s = sessions_store_age_seconds(sessions_file)
    # 刚分配 < stale_grace_s 的会话跳过 usage==0 删库，吸收 Colab usage API 的最终一致性延迟
    if should_check_usage and (stale_grace_s <= 0 or (age_s is not None and age_s >= stale_grace_s)):
        usage = query_colab_usage(
            sessions_file=sessions_file,
            cli_cmd=cli_cmd,
            auth_provider=auth_provider,
            timeout_s=8,
        )
        if usage is not None and usage.get("active_assignments") == 0:
            remove_session_from_store(sessions_file, session_name)
            print(
                f"[ava-colab] 账号当前 Active assignments=0，会话 {session_name!r} 已由远端释放，"
                "已清理本地过期记录并拦截自动建机。",
                file=sys.stderr,
            )
            return 2

    subargs = ["ssh", "--proxy-mode", "-s", session_name]
    if identity:
        subargs.extend(["-i", identity])
    cmd = build_colab_cli_args(cli_cmd, sessions_file, subargs, auth_provider=auth_provider)
    exec_fn = runner if runner is not None else subprocess.call
    return int(exec_fn(cmd))


def _main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="AVA Google Colab CLI 辅助入口")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_proxy = sub.add_parser("proxy", help="OpenSSH ProxyCommand 护卫（防会话缺失时静默开机）")
    p_proxy.add_argument("--config", required=True, type=Path)
    p_proxy.add_argument("--session", required=True, type=str)
    p_proxy.add_argument("--identity", default=None, type=str)
    p_proxy.add_argument("--cli-bin", default=None, type=str)
    p_proxy.add_argument("--auth", default=None, type=str)
    args = ap.parse_args(argv)
    if args.cmd == "proxy":
        return run_proxy_guard(
            args.config,
            args.session,
            identity=args.identity,
            cli_bin=args.cli_bin,
            auth_provider=args.auth,
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
