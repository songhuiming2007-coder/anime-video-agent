"""云端协同常量、配置/槽位解析、GPU/磁盘评估与账簿纯函数。"""

from __future__ import annotations
from collections.abc import Callable, Iterator, Mapping, Sequence
import hashlib
import json
import os
import re
import sys
import threading
from pathlib import Path
from typing import Any
from .. import cloud_colab_boot, cloud_colab_cli, cloud_drive, paths
from ..keys import EP_NUM, SP_NUM


# ---------------------------------------------------------------------------
# 常量定义与判据依据（E3：每个常量后面写「为什么是这个数」）
# ---------------------------------------------------------------------------

# 可用 cloud fix-env / 医生检查或切换的提供商标识
VALID_PROVIDERS = ("autodl", "colab", "colab-drive")

# 多开实例槽位默认名称与合法字符集（缺省沿用 default / ava-colab / autodl，保持 100% 向后兼容）
DEFAULT_SLOT = "default"

_SLOT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

# 允许通过 run 命令透传执行的远端任务白名单
# 为什么是白名单：禁止透传任意 shell 命令，杜绝远端非预期写操作破坏环境
ALLOWED_TASKS = {
    "tts",       # 语音合成与回读质检（对应 python -m pipeline.tts <期>）
    "probe",     # M1b 闭环自检验收探针（GPU + PyTorch 连通性测试）
    "captions",  # VLM 逐镜头意象打标（对应 python -m pipeline.vindex captions）
}

# 远端 ML 第三方库降噪环境变量（仅抑无害启动刷屏，不吞项目与 PyTorch/CUDA 真实告警；设 AVA_CLOUD_RAW_ENV=1 可关闭）
REMOTE_ML_QUIET_ENV: tuple[tuple[str, str], ...] = (
    ("TF_CPP_MIN_LOG_LEVEL", "2"),
    ("ABSL_MIN_LOG_LEVEL", "2"),
    ("TQDM_DISABLE", "1"),
    ("HF_HUB_DISABLE_PROGRESS_BARS", "1"),
    ("PYTHONWARNINGS", "ignore::UserWarning:pandas,ignore::UserWarning:triton"),
)

# cloud run / lib-captions 启动后短时存活探针等待秒数（3s 足以捕到 paths/ImportError 秒挂，又不拖慢正常启动）
STARTUP_PROBE_WAIT_S = 3.0

# 默认远端骨架子目录（只补缺，绝不动已有数据）
REMOTE_DATA_SKELETON_SUBDIRS: tuple[str, ...] = ("library", "episodes", "voice", "cloud")

# 默认心跳文件位置与空闲关机阈值
WATCHDOG_HEARTBEAT_PATH = "/root/.ava_heartbeat"

COLAB_HEARTBEAT_PATH = "/content/.ava_heartbeat"

DEFAULT_IDLE_SHUTDOWN_SECONDS = 300  # 300s：无操作 5 分钟关机，给 pull 预留容错窗口

# 显存提示线（D102 起不再是硬门槛）：24GB 依据 Qwen3-VL-8B bf16 权重 17.5GB 加推理开销。
# 卡型改为按需租，只配音的任务（Qwen3-TTS 1.7B，权重约 4GB）不需要这么大的卡，所以低于它只报 WARN；
# 各任务的实测峰值等第一台新实例测过再写进配置（D102 施工图第五节 ③）。
MIN_VRAM_GB = 24.0

# D102：模型放区级文件存储（全区实例开机自动挂载、不随实例释放），数据盘上的模型目录软链过去。
# 可用 `config/cloud.json` 的 `fs_models` 覆盖。
DEFAULT_FS_MODELS = "/root/autodl-fs/models"

# 租机条件里的 CUDA 下限：镜像是 torch 2.8 + cu128，驱动支持不到 12.8 的机器起不来
RENT_MIN_CUDA = "12.8"

# 远端日志根目录
REMOTE_LOG_DIR = "/root/autodl-tmp/logs"

COLAB_LOG_DIR = "/content/logs"

# 远端解释器。**必须是装了模型栈的那一个。** 2026-09-11 实测：这台实例上
# `/root/miniconda3/bin/python` 里连 transformers 都没有（torch/torchvision 有，模型栈在
# `/root/it-venv`），而 `run ... tts` / 模型结构探针走的正是它——写死旧值的后果是任务
# 起来第一行就 ImportError，而账簿里只记「任务已启动」。可用 `config/cloud.json`
# 的 `remote_python` 覆盖（换实例/换镜像只改配置，不改代码）。
DEFAULT_REMOTE_PYTHON = "/root/it-venv/bin/python"

COLAB_REMOTE_PYTHON = "/content/venv/bin/python"

# watchdog 脚本与心跳的远端路径。**只此一处定义**：部署与查进程必须指同一个文件，
# 各写一份的下场是 status 去 pgrep 一个不存在的路径，永远报「未运行」。
REMOTE_WATCHDOG_PATH = "/root/watchdog.sh"

COLAB_WATCHDOG_PATH = "/content/watchdog.sh"

# D130（2026-10-23 人提、10-24 人定）：「配完不关机」的保持标记。一行两个远端 epoch 秒「开始 到期」，
# 看门狗见未到期的标记就刷新心跳；过期视同没有，从到期那一刻起照常计空闲。
# 2 h：人定的自动释放时长——一轮 03.5 顺听加点名重配够用，忘了 release 最多多计两小时；要更久就再 hold 续期。
# 可用 `config/cloud.json` 的 `hold_seconds` 覆盖
REMOTE_HOLD_PATH = "/root/.ava_hold"

COLAB_HOLD_PATH = "/content/.ava_hold"

COLAB_UNASSIGN_PATH = "/content/.ava_unassign"

# ---------------------------------------------------------------------------
# 第一节：纯函数计算层
# ---------------------------------------------------------------------------


def load_cloud_config(config_dir: Path | None = None) -> tuple[dict, dict]:
    """读取 config/cloud.json（机制）与 config/cloud.local.json（凭据）。"""
    cdir = config_dir or paths.CONFIG
    f_global = cdir / "cloud.json"
    f_local = cdir / "cloud.local.json"

    cfg_global = json.loads(f_global.read_text(encoding="utf-8")) if f_global.exists() else {}
    cfg_local = json.loads(f_local.read_text(encoding="utf-8")) if f_local.exists() else {}
    return cfg_global, cfg_local

def resolve_provider(
    cfg_global: dict | None = None,
    cfg_local: dict | None = None,
    cli_provider: str | None = None,
) -> str:
    """按优先级解析云算力后端（纯函数）：CLI --provider > AVA_CLOUD_PROVIDER > cloud.local.json > cloud.json > autodl。"""
    raw = (
        cli_provider
        or os.environ.get("AVA_CLOUD_PROVIDER")
        or (cfg_local or {}).get("active_provider")
        or (cfg_global or {}).get("provider")
        or "autodl"
    )
    provider = str(raw).strip()
    if provider not in VALID_PROVIDERS:
        raise ValueError(f"不支持的云算力后端 {provider!r}，可选: {', '.join(VALID_PROVIDERS)}")
    return provider


def detect_active_cloud_provider(
    config_dir: Path | None = None,
    *,
    global_cfg: Mapping[str, Any] | None = None,
) -> str:
    """只读探测当前激活的云端算力后端（单源供 assembly / asr / vindex 共用，绝不读凭据值）。

    优先级与 `resolve_provider` 同源：
    `AVA_CLOUD_PROVIDER` > `cloud.local.json["active_provider"]`（兼容旧键 `default_provider`）
    > `cloud.json["provider"]`（兼容旧键 `default_provider`）> `"autodl"`。
    """
    env_p = os.environ.get("AVA_CLOUD_PROVIDER", "").strip().lower()
    if env_p in VALID_PROVIDERS:
        return env_p
    cfg_dir = config_dir if config_dir is not None else paths.CONFIG
    local_p = cfg_dir / "cloud.local.json"
    if local_p.is_file():
        try:
            ldata = json.loads(local_p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            ldata = None
        if isinstance(ldata, dict):
            for key in ("active_provider", "default_provider"):
                prov = str(ldata.get(key) or "").strip().lower()
                if prov in VALID_PROVIDERS:
                    return prov
    gdata: Mapping[str, Any] | None = global_cfg
    if gdata is None:
        global_p = cfg_dir / "cloud.json"
        if global_p.is_file():
            try:
                loaded = json.loads(global_p.read_text(encoding="utf-8"))
                gdata = loaded if isinstance(loaded, dict) else None
            except (OSError, json.JSONDecodeError):
                gdata = None
    if isinstance(gdata, Mapping):
        for key in ("provider", "default_provider"):
            prov = str(gdata.get(key) or "").strip().lower()
            if prov in VALID_PROVIDERS:
                return prov
    return "autodl"

def provider_settings(cfg_global: dict, provider: str | None = None) -> dict[str, Any]:
    """合并顶层 cloud.json 与 providers.<provider> 配置（纯函数）。"""
    p = provider or str(cfg_global.get("provider") or "autodl")
    merged = {k: v for k, v in cfg_global.items() if k != "providers"}
    sub = (cfg_global.get("providers") or {}).get(p)
    if isinstance(sub, dict):
        merged.update(sub)
    merged.setdefault("provider", p)
    if p == "autodl":
        merged.setdefault("transport", "ssh")
        merged.setdefault("billing_unit", "cny")
        merged.setdefault("remote_root", "/root/anime-video-agent")
        merged.setdefault("remote_models", "/root/autodl-tmp/models")
        merged.setdefault("fs_models", DEFAULT_FS_MODELS)
        merged.setdefault("remote_data_disk", "/root/autodl-tmp")
        merged.setdefault("remote_log_dir", REMOTE_LOG_DIR)
        merged.setdefault("remote_python", DEFAULT_REMOTE_PYTHON)
        merged.setdefault("ssh_host", "autodl")
    else:
        merged.setdefault("transport", "drive" if p == "colab-drive" else "ssh")
        merged.setdefault("billing_unit", "cu")
        merged.setdefault("remote_root", "/content/anime-video-agent")
        merged.setdefault("remote_models", "/content/models")
        merged.setdefault("remote_data_disk", "/content")
        merged.setdefault("remote_log_dir", COLAB_LOG_DIR)
        merged.setdefault("remote_python", COLAB_REMOTE_PYTHON)
        if p == "colab":
            merged.setdefault("ssh_host", "ava-colab")
            merged.setdefault("boot_mode", "cli")
            merged.setdefault("default_gpu", cloud_colab_cli.DEFAULT_COLAB_GPU)
    return merged

def normalize_slot(raw: str | None, *, allow_auto: bool = False) -> str:
    """校验并归一化实例槽位名（纯函数）：缺省或空白返回 `default`。"""
    s = (raw or "").strip()
    if not s:
        return DEFAULT_SLOT
    if not _SLOT_RE.fullmatch(s):
        raise ValueError(
            f"非法槽位名 {s!r}（仅允许字母、数字、下划线与连字符，长度 1–32，且以字母或数字开头）"
        )
    if s == "auto" and not allow_auto:
        raise ValueError(
            "--slot auto 仅支持 cloud up / cloud connect 自动分配新槽位；"
            "操作已有实例请指定具体 --slot <名称>（可运行 cloud status 查看）"
        )
    return s

def resolve_slot(
    cli_slot: str | None = None,
    *,
    allow_auto: bool = False,
    env: Mapping[str, str] | None = None,
) -> tuple[str, bool]:
    """按优先级解析槽位（纯函数）：CLI `--slot` / `--instance` > `AVA_CLOUD_SLOT` > `default`。

    返回 `(slot, is_explicit)`；`is_explicit=True` 表示用户或环境变量显式指定了槽位。
    """
    if cli_slot is not None and not str(cli_slot).strip():
        raise ValueError("--slot 值不能为空")
    raw_cli = cli_slot.strip() if isinstance(cli_slot, str) else ""
    raw_env = str((env if env is not None else os.environ).get("AVA_CLOUD_SLOT") or "").strip()
    chosen = raw_cli or raw_env
    return normalize_slot(chosen or None, allow_auto=allow_auto), bool(chosen)

def default_slot_ssh_host(
    provider: str,
    slot: str = DEFAULT_SLOT,
    cfg_global: dict | None = None,
) -> str:
    """生成指定后端+槽位的默认 SSH Host 别名（纯函数）：default 沿用原名，命名槽位追加 `-<slot>`。"""
    base = str(
        provider_settings(cfg_global or {}, provider).get("ssh_host")
        or ("ava-colab" if provider == "colab" else "autodl")
    )
    return base if slot == DEFAULT_SLOT else f"{base}-{slot}"

def slot_control_path(slot: str = DEFAULT_SLOT) -> str:
    """生成槽位独立的 SSH ControlPath（纯函数），落 `/tmp` 并带 `%i`（UID 隔离）。

    避免不同实例共用控制套接字，同时规避长用户名展开 `~/.ssh/cm-%C` 撞上 macOS `UNIX_PATH_MAX=104`
    或无 `~/.ssh` 目录的问题。
    """
    if slot == DEFAULT_SLOT:
        return "/tmp/ava-%i-cm-%C"
    tag = slot if len(slot) <= 6 else hashlib.sha1(slot.encode("utf-8")).hexdigest()[:6]
    return f"/tmp/ava-%i-cm-{tag}-%C"

def cli_scope_flags(
    cfg_global: dict,
    cfg_local: dict,
    provider: str,
    slot: str,
) -> str:
    """生成后续命令指引所需的 `--provider` / `--slot` 参数片段（仅在偏离当前默认值时附带）。"""
    parts: list[str] = []
    if provider != resolve_provider(cfg_global, cfg_local):
        parts.append(f"--provider {provider}")
    if slot != DEFAULT_SLOT:
        parts.append(f"--slot {slot}")
    return (" " + " ".join(parts)) if parts else ""

def list_configured_slots(cfg_local: dict, provider: str) -> list[str]:
    """列出 `cloud.local.json` 中指定后端已配置的全部槽位（总是以 `default` 开头，纯函数）。"""
    slots = [DEFAULT_SLOT]
    raw_prov = (cfg_local.get("profiles") or {}).get(provider)
    if isinstance(raw_prov, dict) and isinstance(raw_prov.get("slots"), dict):
        for k in sorted(raw_prov["slots"]):
            ks = str(k)
            if ks != DEFAULT_SLOT and _SLOT_RE.fullmatch(ks):
                slots.append(ks)
    return slots

def provider_profile(cfg_local: dict, provider: str, slot: str = DEFAULT_SLOT) -> dict[str, Any]:
    """读取 `cloud.local.json` 指定后端与槽位的配置段，兼容旧版无槽位结构（纯函数）。"""
    profiles = cfg_local.get("profiles") or {}
    raw_prov = profiles.get(provider) if isinstance(profiles.get(provider), dict) else {}
    slots_map = raw_prov.get("slots") if isinstance(raw_prov.get("slots"), dict) else {}

    if slot == DEFAULT_SLOT:
        prof = {k: v for k, v in raw_prov.items() if k != "slots"}
        if isinstance(slots_map.get(DEFAULT_SLOT), dict):
            prof.update(slots_map[DEFAULT_SLOT])
        if provider == "autodl":
            for k in ("ssh_host", "server", "port", "user"):
                if k in cfg_local and k not in prof:
                    prof[k] = cfg_local[k]
            prof.setdefault("ssh_host", "autodl")
        elif provider == "colab":
            prof.setdefault("ssh_host", "ava-colab")
            if "port" not in prof:
                default_pt = "cloudflared" if str(prof.get("server") or "").endswith(".trycloudflare.com") else "colab_cli"
                prof.setdefault("proxy_type", default_pt)
            if prof.get("proxy_type") == "colab_cli":
                prof.setdefault("colab_session", cloud_colab_cli.colab_session_name_for_slot(DEFAULT_SLOT))
        elif provider == "colab-drive":
            prof.setdefault("drive_queue_subpath", "ava_cloud")
        return prof

    slot_raw = slots_map.get(slot)
    prof = dict(slot_raw) if isinstance(slot_raw, dict) else {}
    if provider == "colab":
        if "browser_profile" not in prof and raw_prov.get("browser_profile"):
            prof["browser_profile"] = raw_prov["browser_profile"]
        prof.setdefault("ssh_host", default_slot_ssh_host(provider, slot))
        if "port" not in prof:
            default_pt = "cloudflared" if str(prof.get("server") or "").endswith(".trycloudflare.com") else "colab_cli"
            prof.setdefault("proxy_type", default_pt)
        if prof.get("proxy_type") == "colab_cli":
            prof.setdefault("colab_session", cloud_colab_cli.colab_session_name_for_slot(slot))
    elif provider == "autodl":
        prof.setdefault("ssh_host", default_slot_ssh_host(provider, slot))
    elif provider == "colab-drive":
        prof.setdefault("drive_queue_subpath", f"ava_cloud_{slot}")
    return prof

def provider_remote_paths(cfg_global: dict, provider: str | None = None) -> dict[str, str]:
    """返回指定后端的远端工作/模型/心跳/hold 路径字典（纯函数）。"""
    p = provider or str(cfg_global.get("provider") or "autodl")
    st = provider_settings(cfg_global, p)
    is_colab = p in ("colab", "colab-drive")
    return {
        "remote_root": str(st["remote_root"]),
        "remote_models": str(st["remote_models"]),
        "fs_models": str(st.get("fs_models") or ""),
        "remote_data_disk": str(st["remote_data_disk"]),
        "remote_log_dir": str(st["remote_log_dir"]),
        "remote_python": str(st["remote_python"]),
        "heartbeat_path": COLAB_HEARTBEAT_PATH if is_colab else WATCHDOG_HEARTBEAT_PATH,
        "hold_path": COLAB_HOLD_PATH if is_colab else REMOTE_HOLD_PATH,
        "unassign_path": COLAB_UNASSIGN_PATH if is_colab else "",
        "watchdog_path": COLAB_WATCHDOG_PATH if is_colab else REMOTE_WATCHDOG_PATH,
    }

def provider_ssh_host(
    cfg_global: dict,
    cfg_local: dict,
    provider: str | None = None,
    *,
    slot: str = DEFAULT_SLOT,
) -> str:
    """获取指定后端与槽位的 SSH Host 别名（纯函数）。"""
    p = provider or resolve_provider(cfg_global, cfg_local)
    prof = provider_profile(cfg_local, p, slot=slot)
    return str(prof.get("ssh_host") or default_slot_ssh_host(p, slot, cfg_global))

def billing_unit_of(cfg_global: dict, provider: str | None = None) -> str:
    """返回指定后端的计费单位（'cny' 或 'cu'）。"""
    st = provider_settings(cfg_global, provider or str(cfg_global.get("provider") or "autodl"))
    return str(st.get("billing_unit") or ("cu" if st.get("provider") in ("colab", "colab-drive") else "cny"))

def remote_python(cfg: dict | None = None, *, provider: str | None = None) -> str:
    """远端解释器路径：`config/cloud.json` 的 `remote_python` 优先，缺了用默认值。

    做成可配不是洁癖：云端环境里同时存在多个 venv，模型栈只在其中一个里（见常量注释）。
    写死在代码里就是把这个实例的现状当机制（ADR-0003 R2：换台机器就要改代码即缺陷）。
    """
    if cfg is None:
        cfg_global, cfg_local = load_cloud_config()
        p = provider or resolve_provider(cfg_global, cfg_local)
        return str(provider_settings(cfg_global, p).get("remote_python") or DEFAULT_REMOTE_PYTHON)
    if provider is not None:
        return str(provider_settings(cfg, provider).get("remote_python") or (COLAB_REMOTE_PYTHON if provider != "autodl" else DEFAULT_REMOTE_PYTHON))
    if "remote_python" in cfg:
        return str(cfg["remote_python"] or DEFAULT_REMOTE_PYTHON)
    p = str(cfg.get("provider") or "autodl")
    return str(provider_settings(cfg, p).get("remote_python") or DEFAULT_REMOTE_PYTHON)

def parse_gpu_query(raw: str) -> tuple[str | None, float | None]:
    """解析 `nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits` 的首行（纯函数）。

    返回 (型号, 显存 MiB)；只有一列数字时当作旧格式（只查 memory.total），型号为 None。
    解析不出返回 (None, None)。
    """
    lines = raw.strip().splitlines()
    if not lines:
        return None, None
    cols = [c.strip() for c in lines[0].split(",")]
    try:
        mem = float(cols[-1])
    except ValueError:
        return None, None
    name = cols[0] if len(cols) >= 2 and cols[0] else None
    return name, mem

def evaluate_doctor_gpu(
    raw_vram_output: str,
    returncode: int,
    *,
    provider: str = "autodl",
    task: str | None = None,
) -> tuple[str, str, bool]:
    """评估 GPU 项健康状态（纯函数）。

    判据：
    - AutoDL 无 GPU / nvidia-smi 失败 → 判定为「无卡模式，GPU 未挂载」（状态陈述，非失败）
    - Colab 无 GPU → 判 FAIL，提示通过 `cloud up --provider colab --gpu T4|L4|A100` 分配带卡运行时
    - 有 GPU → 报型号与显存；低于 MIN_VRAM_GB 时：
      - 常规巡检或 `tts`/`probe` 任务报 `INFO`（T4 15GB 跑配音完全正常，不制造告警噪音）；
      - 显式 `--task captions`（VLM 打标）报 `WARN` 提示显存不足。
    返回: (状态标签 OK/INFO/WARN/FAIL, 详情描述, 是否通过质检)
    """
    if returncode != 0 or not raw_vram_output.strip():
        if provider in ("colab", "colab-drive"):
            return "FAIL", "Colab 运行时未挂载 GPU（请用 `cloud up --provider colab --gpu T4|L4|A100` 或在 Notebook 选择 GPU）", False
        return "INFO", "无卡模式，GPU 未挂载（0.10元/h 节能维护模式）", True

    name, vram_mb = parse_gpu_query(raw_vram_output)
    if vram_mb is None:
        return "FAIL", f"解析 nvidia-smi 显存输出失败 ({raw_vram_output.strip()})", False
    vram_gb = round(vram_mb / 1024.0, 1)
    label = f"{name}，" if name else ""
    if vram_gb >= MIN_VRAM_GB:
        return "OK", f"{label}显存 {vram_gb}GB ≥ {MIN_VRAM_GB}GB（VLM 打标与配音都能跑）", True
    if task == "captions":
        return "WARN", (
            f"{label}显存 {vram_gb}GB < {MIN_VRAM_GB}GB：VLM 打标（Qwen3-VL-8B，bf16 权重 17.5GB）"
            f"在这张卡上会显存不足，建议改用 A100（≥ {MIN_VRAM_GB:g}GB）"
        ), True
    return "INFO", (
        f"{label}显存 {vram_gb}GB（适合配音 / 探针；若跑 VLM 打标 Qwen3-VL-8B 建议 ≥ {MIN_VRAM_GB:g}GB，如 A100）"
    ), True

def lookup_gpu_rate(gpu_name: str | None, rates: dict, fallback: float) -> tuple[float, bool]:
    """按实测 GPU 型号查 `cloud.json` 的 `gpu_rates_cny` 或 `cu_rates`（纯函数）。返回 (费率, 是否估算)。

    表的键是算力市场的卡型名，nvidia-smi 报的名字常带厂商前缀（如 `NVIDIA GeForce RTX 4090`），
    所以按「键是型号名的子串」匹配、忽略大小写；多个键命中取最长的（`RTX 4090D` 不被 `RTX 4090` 抢走）。
    查不到就用 fallback，并标估算，账本照实记。
    """
    if gpu_name:
        low = gpu_name.lower()
        hits = [k for k in rates if not k.startswith("_") and k.lower() in low]
        if hits:
            return float(rates[max(hits, key=len)]), False
    return float(fallback), True

def evaluate_doctor_disk(avail_gb_str: str, disk_path: str = "/root/autodl-tmp") -> tuple[str, str, bool]:
    """评估数据盘可用空间（纯函数）。"""
    try:
        val = int(avail_gb_str.strip())
        if val >= 10:
            return "OK", f"{disk_path} 数据盘可用空间充足: {val}GB", True
        else:
            return "FAIL", f"{disk_path} 剩余空间不足 10GB (仅剩 {val}GB)", False
    except Exception:
        return "FAIL", f"数据盘 {disk_path} 未挂载或不可读", False

# ---------------------------------------------------------------------------
# D102：实例用完即弃——连接信息、ssh 配置、模型软链（纯函数）
# ---------------------------------------------------------------------------

# 写进 ssh_config 的三项只许这些字符：解析结果原样落进配置文件，放过空白或引号
# 就能塞进 ProxyCommand 之类的指令
LOGIN_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,252})$")

LOGIN_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9._-]{0,31}$")

# ssh 里要带值的单字母选项（OpenSSH man ssh 的 SYNOPSIS），解析时跳过它们的值
SSH_VALUED_OPTS = set("BbcDEeFIiJLlmOoPpQRSWw")

# SSH 控制连接保活与心跳参数（秒）：
# - 直连（AutoDL）保活 120s，覆盖单次上传/推理/拉回链路中的连续 ssh/rsync 调用；
# - cloudflared 隧道易瞬断，保活收窄到 30s，避免隧道失联后僵死主连接拖慢探测；
# - ServerAlive 15s × 3：实例关机、休眠切网或隧道中断后 ≤45s 自动清理半开 ControlMaster。
SSH_CONTROL_PERSIST_S = 120

SSH_CLOUDFLARED_CONTROL_PERSIST_S = 30

# google-colab-cli 单机有并发 SSH 连接数限额（HTTP 429），较长 ControlPersist 把整轮 push/run/wait/pull 复用到 1 条 WebSocket
SSH_COLAB_CLI_CONTROL_PERSIST_S = 600

SSH_SERVER_ALIVE_INTERVAL_S = 15

SSH_SERVER_ALIVE_COUNT_MAX = 3

FS_MOUNT_CHECK_CMD = "mountpoint -q /root/autodl-fs && echo MOUNTED || echo NOT_MOUNTED"

GPU_QUERY_CMD = "nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits"

# 上行前的余量安全系数。为什么是 2×：
#   ① `rsync --partial` 把未传完的文件留在目标盘上，单个大文件在传输中的
#      峰值占用可达其体积的两倍（已存在的一份 + 传了一半的临时件）；
#   ② 目标盘同时躺着 OS、Python 环境与远端 checkout，「刚好够」迟早变成「刚好炸」。
UPLOAD_HEADROOM_FACTOR = 2.0

# 绝不过滤的真实信号与错误行（守住诚实失败与进度可读性）
LOG_SIGNAL_KEEP_RE = re.compile(
    r"(?:^|\b)(?:FAIL|Traceback|Error:|Exception:|Killed|OutOfMemoryError|CUDA error|"
    r"CUDA out of memory|Segmentation fault|"
    r"RuntimeError|ValueError|ImportError|ModuleNotFoundError|FileNotFoundError|SystemExit|"
    r"AssertionError|OSError|KeyError|TypeError|MemoryError)\b"
    r"|(?i:\b(?:ERROR|FATAL|failed|Unauthorized|Forbidden|Timeout|Connection\w*Error)\b)"
    r"|^\s*(?:OK|skip|repad|WARN)\s"
    r"|段落\s+\d|第\s*\d+\s*次不过|总时长|载入\s|\[OK\]|\[FAIL\]|GPU Probe:"
)

# 已知无害第三方 ML 启动刷屏单行正则
LOG_NOISE_LINE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/bin/sh:\s*\d+:\s*sox:\s*not found$", re.IGNORECASE),
    re.compile(r"^(?:WARNING:sox:)?SoX could not be found!", re.IGNORECASE),
    re.compile(r"^If you do not have SoX,\s*proceed here:", re.IGNORECASE),
    re.compile(r"^-\s*-\s*-\s*http://sox\.sourceforge\.net/", re.IGNORECASE),
    re.compile(r"^If you do \(or think that you should\) have SoX", re.IGNORECASE),
    re.compile(r"^path variables\.$", re.IGNORECASE),
    re.compile(r"^Warning:\s*flash-attn is not installed\b", re.IGNORECASE),
    re.compile(r"^\*{4,}$"),
    re.compile(r"^WARNING:\s*All log messages before absl::InitializeLog\(\)"),
    re.compile(r"^[IWEF]\d{4}\s+\d{2}:\d{2}:[^\]]*(?:cpu_feature_guard|cudart_stub)\.cc:"),
    re.compile(r"^To enable the following instructions:\s*AVX"),
    re.compile(r"UserWarning:\s*Pandas requires version\s*'[\d.]+'\s*or newer of\s*'bottleneck'"),
    re.compile(r"^\s*from pandas\.core import \("),
    re.compile(r"UserWarning:\s*TRITON_DEFAULT_FP_FUSION is unset:"),
    re.compile(r"^\s*warn_once\(FP_FUSION_DEFAULT_WARNING\)$"),
    re.compile(r"^Setting `pad_token_id` to `eos_token_id`:"),
    re.compile(r"^\[WARNING\]\s*Max value of input waveform signal is\s"),
    re.compile(r"^funasr version:\s"),
    re.compile(r"^WARNING:root:trust_remote_code:\s*False$"),
    re.compile(
        r"^(?:(?:Fetching \d+ files:|Downloading\b)[^\n]*(?:%\s*\||(?:[kMGT]?i?B|it)/s\])|"
        r"rtf_avg:\s|\{'load_data':|\d+%\s*\|)"
    ),
)

SEG_DONE_RE = re.compile(r"^\s*(?:OK|skip|repad)\s+段落\s+(\S+)", re.MULTILINE)

FATAL_LOG_RE = re.compile(
    r"(?:^|\b)(?:FAIL\b|ERROR:|Traceback \(most recent call last\)|"
    r"ImportError:|ModuleNotFoundError:|RuntimeError:|OutOfMemoryError:|"
    r"ValueError:|FileNotFoundError:|OSError:|KeyError:|TypeError:|MemoryError:|AssertionError:|"
    r"CUDA error|CUDA out of memory|Segmentation fault|Killed\b)"
)

TMUX_SESSION_NAME_RE = re.compile(r"^ava-[A-Za-z0-9_.-]+$")

EXTRA_ARG_RULES: dict[str, str] = {
    "--redo": r"^(?:[\d.,\s]+|stale)$",
    "--shard": r"^[1-9]\d*/[1-9]\d*$",
    "--floor": r"^\d+(?:\.\d+)?$",
    "--batch": r"^\d+$",
    "--limit": r"^\d+$",
    "--shots-dir": r"^[A-Za-z0-9_./\-]+$",
    "--frames-dir": r"^[A-Za-z0-9_./\-]+$",
    "--out-dir": r"^[A-Za-z0-9_./\-]+$",
}

EXTRA_ARG_BOOLEAN: set[str] = {
    "--apply-patch",
    "--allow-engine-mix",
    "--dry-run",
    "--confirm-cost",
}

SHARD_INCOMPATIBLE_FLAGS = frozenset({"--shard", "--redo", "--apply-patch", "--allow-engine-mix"})

def calculate_session_cost(duration_seconds: float, hourly_rate_cny: float) -> float:
    """计算会话实际成本（元），保留 4 位小数。"""
    return round(float(duration_seconds) * (hourly_rate_cny / 3600.0), 4)

def format_ledger_entry(
    session_id: str,
    up_time: str,
    down_time: str,
    gpu_seconds: int,
    cost_cny: float,
    episode: str | None,
    tasks: list[str],
    budget_cny: float,
    mode: str = "gpu",
    note: str | None = None,
    gpu: str | None = None,
    rate_cny: float | None = None,
    *,
    provider: str | None = None,
    billing_unit: str = "cny",
    slot: str = DEFAULT_SLOT,
) -> dict[str, Any]:
    """格式化账簿单行 JSON 对象（支持 cny 与 Colab cu 双单位及多实例槽位标记）。

    note 用于标注时长的可信度：实例已被 watchdog 自动关机时，down 根本联系不上远端，
    只能把时长算到「执行 down 的此刻」——这会多算一段关机到发现的延迟，
    属于**上界估计**。记进 note 而不是假装精确。
    """
    budget_scoped = bool(episode) and episode != "unknown"
    over_budget = budget_scoped and cost_cny > budget_cny
    is_cu = billing_unit == "cu"
    entry: dict[str, Any] = {
        "session": session_id,
        "mode": mode,
        "up": up_time,
        "down": down_time,
        "gpu_seconds": int(gpu_seconds),
        "cny": 0.0 if is_cu else round(cost_cny, 4),
        "episode": episode or "unknown",
        "tasks": tasks,
        "over_budget": over_budget,
        "budget_scoped": budget_scoped,
    }
    if is_cu:
        entry["unit"] = "cu"
        entry["cu"] = round(cost_cny, 4)
        entry["provider"] = provider or "colab"
    elif provider and provider != "autodl":
        entry["provider"] = provider
    if slot and slot != DEFAULT_SLOT:
        entry["slot"] = slot
    # D102：卡型不固定，记实际用的卡与按哪个单价算的（估算与否写在 note）
    if gpu:
        entry["gpu"] = gpu
    if rate_cny is not None:
        if is_cu:
            entry["rate_cu"] = rate_cny
        else:
            entry["rate_cny"] = rate_cny
    if note:
        entry["note"] = note
    return entry

def parse_ledger(ledger_text: str) -> tuple[float, int, list[dict]]:
    """解析账簿文本，向 stderr 报告损坏行，不静默吞异常（P2-3）。"""
    records: list[dict] = []
    total_cny = 0.0
    total_sec = 0
    for line in ledger_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
            records.append(r)
            total_cny += float(r.get("cny", 0.0))
            total_sec += int(r.get("gpu_seconds", 0))
        except Exception as e:
            print(f"WARN 账簿行损坏无法解析，已跳过: {line} ({e})", file=sys.stderr)
    return round(total_cny, 4), total_sec, records

def parse_ledger_summary(ledger_text: str) -> dict[str, Any]:
    """按双计费单位（cny / cu）与提供商汇总账簿记录（纯函数）。"""
    total_cny, total_sec, records = parse_ledger(ledger_text)
    total_cu = 0.0
    by_provider: dict[str, dict[str, Any]] = {}
    for r in records:
        p = str(r.get("provider") or "autodl")
        cu_val = float(r.get("cu", 0.0))
        cny_val = float(r.get("cny", 0.0))
        sec_val = int(r.get("gpu_seconds", 0))
        total_cu += cu_val
        bucket = by_provider.setdefault(p, {"sessions": 0, "seconds": 0, "cny": 0.0, "cu": 0.0})
        bucket["sessions"] += 1
        bucket["seconds"] += sec_val
        bucket["cny"] = round(bucket["cny"] + cny_val, 4)
        bucket["cu"] = round(bucket["cu"] + cu_val, 4)
    return {
        "total_cny": total_cny,
        "total_cu": round(total_cu, 4),
        "total_sec": total_sec,
        "records": records,
        "by_provider": by_provider,
    }

STATE_RLOCK = threading.RLock()

def ansi(code: str, text: str) -> str:
    """仅在交互终端且未设 NO_COLOR 时包裹 ANSI 颜色码，避免管道/日志出现乱码。"""
    if os.environ.get("NO_COLOR") or not sys.stdout.isatty():
        return text
    return f"\033[{code}m{text}\033[0m"

def fmt_amount(val: float, unit: str, precision: int = 4) -> str:
    """按计费单位格式化金额/CU（避免 `CU 0.12 CU` 或 `¥0.12 元` 重复单位）。"""
    if unit == "cu":
        return f"{val:.{precision}f} CU"
    return f"¥{val:.{precision}f}"

def fmt_rate(rate: float, unit: str) -> str:
    if unit == "cu":
        return f"{rate:g} CU/小时"
    return f"¥{rate:g}/小时"

def fs_models_dir(cfg_global: dict) -> str:
    return str(cfg_global.get("fs_models") or DEFAULT_FS_MODELS)

def rate_label(unit: str) -> str:
    return "CU/小时" if unit == "cu" else "元/小时"

def cost_prefix(unit: str) -> str:
    return "CU " if unit == "cu" else "¥"

def session_unit(cfg_global: dict, sdata: dict | None, fallback_provider: str | None = None) -> tuple[str, str]:
    p = str((sdata or {}).get("provider") or fallback_provider or "autodl")
    u = str((sdata or {}).get("billing_unit") or billing_unit_of(cfg_global, p))
    return p, u

def connection_target(
    cfg_local: dict,
    *,
    provider: str | None = None,
    slot: str = DEFAULT_SLOT,
) -> str | None:
    """`cloud connect` 记下的目标字符串（纯函数）；没 connect 过为 None。"""
    p = provider or "autodl"
    prof = provider_profile(cfg_local, p, slot=slot)
    if p == "colab-drive":
        return f"drive:{prof['drive_root']}" if prof.get("drive_root") else None
    if prof.get("proxy_type") == "colab_cli":
        sess = prof.get("colab_session")
        return f"colab-cli:{sess}" if sess else None
    if not prof.get("server"):
        return None
    if prof.get("proxy_type") == "cloudflared":
        return f"{prof.get('user', 'root')}@{prof['server']}"
    if not prof.get("port"):
        return None
    return f"{prof.get('user', 'root')}@{prof['server']}:{prof['port']}"

def detect_runtime_mode_from_gpu_probe(returncode: int) -> str:
    """由 nvidia-smi 探针返回码判定当前运行模式（纯函数）。

    为什么要探测而不是猜：无卡 ¥0.10/h 与带卡 ¥2.40/h 相差 24 倍。
    旧代码在缺少会话文件（用户手动开机后直接跑 down）时一律默认 gpu，
    若实例实际是无卡就会把账目虚高 24 倍。探测比猜测便宜得多。
    """
    return "gpu" if returncode == 0 else "cardless"

def session_rate(
    cfg_global: dict,
    mode: str | None,
    gpu_name: str | None,
    reported: float | None = None,
    *,
    provider: str = "autodl",
) -> tuple[float, str | None]:
    """会话单价（纯函数）→ (元/时 或 CU/时, 估算说明)。说明为 None = 单价可信。

    AutoDL 按 `gpu_rates_cny` / `hourly_rate_cny`（元/h）；Colab 按 `providers.colab.cu_rates` / `cu_rate_fallback`（CU/h）。
    """
    if reported is not None:
        return float(reported), None
    if provider in ("colab", "colab-drive"):
        st = provider_settings(cfg_global, provider)
        fallback = float(st.get("cu_rate_fallback", 1.5))
        cu_rates = st.get("cu_rates", {}) or {}
        if mode != "gpu":
            return fallback, f"单价估算：Colab 按参考 fallback {fallback} CU/h 记"
        rate, missed = lookup_gpu_rate(gpu_name, cu_rates, fallback)
        if missed:
            return rate, f"单价估算：cu_rates 里查不到 {gpu_name or '本次 GPU 型号'}，按 {fallback} CU/h 记"
        return rate, f"单价估算：按 cu_rates 里 {gpu_name} 参考耗电率（{rate} CU/h）记"

    if mode == "cardless":
        return float(cfg_global.get("cardless_rate_cny", 0.10)), None
    fallback = float(cfg_global.get("hourly_rate_cny", 2.40))
    if mode != "gpu":
        return fallback, "单价估算：模式不可知，按 hourly_rate_cny 记"
    rate, missed = lookup_gpu_rate(gpu_name, cfg_global.get("gpu_rates_cny", {}) or {}, fallback)
    if missed:
        return rate, f"单价估算：没有人报单价，gpu_rates_cny 里也查不到 {gpu_name or '本次 GPU 型号'}，按 hourly_rate_cny 记"
    return rate, f"单价估算：没有人报单价（up / down --rate），按 gpu_rates_cny 里 {gpu_name} 的参考价记"

def check_rate(value: float | None, *, unit: str = "cny") -> float | None:
    """人报单价的合理性（纯函数）：必须是正数；>50 多半是误把总价/月费当成了时价。"""
    if value is None:
        return None
    if not (0 < value <= 50):
        u_label = "CU/小时" if unit == "cu" else "元/小时"
        raise SystemExit(f"FAIL --rate {value:g} 不像按量时价（应为 0–50 {u_label}）")
    return float(value)

def rerate_last_entry(
    lines: list[str],
    rate: float,
    today: str,
    *,
    slot: str | None = None,
    provider: str | None = None,
) -> tuple[list[str], dict]:
    """D131：把账簿最后一条结算的估算单价换成人事后补报的单价（纯函数）→ (新的各行, 改后的条目)。"""
    non_empty = [i for i, raw in enumerate(lines) if raw.strip()]
    if not non_empty:
        if slot is not None or provider is not None:
            raise SystemExit(
                f"FAIL 账簿里没有后端 {provider or '*'} / 槽位 {slot or '*'} 的可补单价结算记录"
            )
        raise SystemExit("FAIL 账簿是空的，没有可以补单价的结算")

    idx: int | None = None
    for i in reversed(non_empty):
        raw = lines[i].strip()
        if slot is None and provider is None:
            idx = i
            break
        try:
            cand = json.loads(raw)
        except json.JSONDecodeError as e:
            if i == non_empty[-1]:
                raise SystemExit(f"FAIL 账簿最后一行读不出来，不改：{e}") from None
            continue
        if provider is not None and str(cand.get("provider") or "autodl") != provider:
            continue
        if slot is not None and str(cand.get("slot") or DEFAULT_SLOT) != slot:
            continue
        idx = i
        break
    if idx is None:
        if slot is not None or provider is not None:
            raise SystemExit(
                f"FAIL 账簿里没有后端 {provider or '*'} / 槽位 {slot or '*'} 的可补单价结算记录"
            )
        raise SystemExit("FAIL 账簿是空的，没有可以补单价的结算")
    try:
        entry = json.loads(lines[idx])
    except json.JSONDecodeError as e:
        raise SystemExit(f"FAIL 账簿最后一行读不出来，不改：{e}") from None
    note = entry.get("note") or ""
    clauses = [c for c in note.split("；") if c]
    estimated = [c for c in clauses if c.startswith("单价估算")]
    is_cu = entry.get("unit") == "cu"
    rate_key = "rate_cu" if is_cu else "rate_cny"
    cost_key = "cu" if is_cu else "cny"
    u_label = "CU/h" if is_cu else "元/h"
    cost_prefix = "CU " if is_cu else "¥"
    if not estimated:
        raise SystemExit(
            f"FAIL 没有活跃会话，账簿最后一条（会话 {entry.get('session')}）的单价 "
            f"{entry.get(rate_key)} {u_label} 不是估算值，不改。要改人报过的单价请人工改账簿")
    old_rate, old_cost = entry.get(rate_key), entry.get(cost_key)
    entry[rate_key] = float(rate)
    entry[cost_key] = calculate_session_cost(entry.get("gpu_seconds", 0), float(rate))
    clauses = [c for c in clauses if not c.startswith("单价估算")]
    clauses.append(f"单价 {rate:g} {u_label} 为人事后补报（{today}；原按 {old_rate} {u_label} 估算 {cost_prefix}{old_cost}）")
    entry["note"] = "；".join(clauses)
    out = list(lines)
    out[idx] = json.dumps(entry, ensure_ascii=False)
    return out, entry

#: 远端数据盘挂载点（AutoDL 约定；doctor / status 查的就是它）。
REMOTE_DATA_DISK = "/root/autodl-tmp"

#: 远端代码仓库来源（doctor 修法原先让人经 `cloud exec` 手敲 git clone）。
REMOTE_REPO_URL = "https://github.com/songhuiming2007-coder/anime-video-agent.git"

HF_MIRROR = "https://hf-mirror.com"

#: `push --with-audio` 带上的本地配音目录（wav、manifest；attic 留档不传）
AUDIO_SYNC_ITEM = "03-audio/"

CODE_SYNC_ITEMS = ("pipeline/", "config/", "pyproject.toml")

LIB_KEY = re.compile(rf"SP{SP_NUM}|S\d{{2}}E{EP_NUM}")

def resolve_episode_rel_path(target: Any, *, root: Path | None = None) -> tuple[Path, str]:
    """把本期目录参数解析为 (仓库内绝对路径, 相对仓库根的路径)。纯函数。

    支持两种合法输入：
    1. 仓库内路径（如 `data/episodes/<期>` 或 `<ROOT>/data/episodes/<企划>/<卷>`）：按字面相对 `ROOT`，
       允许 `data/` 整体软链指向外置盘，但严格校验真实解析路径未通过内部软链逃逸目录边界；
    2. 穿透 `data/` 软链后的外置盘绝对路径（如 `/Volumes/Samsung T7/.../episodes/<企划>/<卷>`）：
       仅当其真实路径严格位于 `(ROOT / 'data').resolve()` 之下时，按真实子路径完整折回 `data/...`
       （保留全部企划/卷中间层级，绝不静默丢层）；其余仓库外路径一律显式报 `ValueError`。
    """
    repo_root = paths.ROOT if root is None else Path(root)
    raw = Path(target)
    ep_dir = raw if raw.is_absolute() else (repo_root / raw)
    ep_dir = Path(os.path.normpath(ep_dir))
    data_link = repo_root / "data"
    try:
        rel = ep_dir.relative_to(repo_root)
    except ValueError:
        rel = None

    if rel is not None:
        try:
            cand_real = ep_dir.resolve()
        except OSError as exc:
            raise ValueError(f"无法解析本期目录路径 {ep_dir}: {exc}") from exc
        if rel.parts[:2] == ("data", "episodes") and (data_link / "episodes").exists():
            ep_root_real = (data_link / "episodes").resolve()
            try:
                cand_real.relative_to(ep_root_real)
            except ValueError as exc:
                raise ValueError(
                    f"本期目录存在越界符号链接逃逸：{ep_dir} -> {cand_real}（必须位于 {ep_root_real} 内）"
                ) from exc
        elif rel.parts[:1] == ("data",) and data_link.exists():
            data_real = data_link.resolve()
            try:
                cand_real.relative_to(data_real)
            except ValueError as exc:
                raise ValueError(
                    f"路径存在越界符号链接逃逸：{ep_dir} -> {cand_real}（必须位于 {data_real} 内）"
                ) from exc
        else:
            repo_real = repo_root.resolve()
            try:
                cand_real.relative_to(repo_real)
            except ValueError as exc:
                raise ValueError(
                    f"路径存在越界符号链接逃逸：{ep_dir} -> {cand_real}（必须位于 {repo_real} 内）"
                ) from exc
        return ep_dir, rel.as_posix()

    try:
        if data_link.exists():
            data_real = data_link.resolve()
            cand_real = ep_dir.resolve()
            sub_rel = cand_real.relative_to(data_real)
            rel_path = (Path("data") / sub_rel).as_posix()
            return repo_root / rel_path, rel_path
    except (ValueError, OSError):
        pass

    raise ValueError(
        f"本期目录必须位于仓库内 ({repo_root})，实际得到 {ep_dir}。\n"
        f"       注意：不要传入 data/ 之外的路径。"
    )
