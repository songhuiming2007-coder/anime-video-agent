"""路径与模型缓存的唯一来源。

**任何会下载 HuggingFace 模型的模块，`from . import paths` 必须排在所有第三方 import 前面。**

HuggingFace 默认把权重下到 `~/.cache/huggingface`，也就是内置盘——这直接违反
`docs/dev/STANDARD.md` E5「模型一律不落内置盘」。2026-07-29 检查时 `~/.cache/huggingface`
已经积了 1.0G，就是漏在这里。本模块在 import 时把 HF_HOME 指到 SSD，
并对「已经晚了」的情况当场报错（见下方注释）。

用 setdefault：外部显式设了 HF_HOME 就尊重外部，方便临时换缓存位置。
"""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
MODELS = DATA / "models"
VOICE = DATA / "voice"
EPISODES = DATA / "episodes"
CONFIG = ROOT / "config"

os.environ.setdefault("HF_HOME", str(MODELS))
# HF_HUB_CACHE 的默认值必须**派生自生效的 HF_HOME**，而不是钉死 MODELS/hub：
# 外部显式设了 HF_HOME=/my/ssd 而不设 HF_HUB_CACHE 时，钉死会让模型照样写进
# 项目目录——docstring 承诺的「尊重外部」就成了一句空话（红队 R5）。
os.environ.setdefault("HF_HUB_CACHE", str(Path(os.environ["HF_HOME"]) / "hub"))

# `huggingface_hub.constants` 一旦被 import，缓存路径就算死成常量，此后改环境变量无效。
# 注意查的是 constants 而不是 huggingface_hub：后者是惰性模块，光 import 它还没定死。
# 真正会提前触发的是 mlx_audio / sentence_transformers 这类库——它们 import 时就用了
# hub 的功能。晚于它们 import 本模块等于什么都没做，而且不会报错，模型安安静静写进内置盘。
# 2026-07-29 就这么漏了 2.6G（whisper 在内置盘重下了一份）。这里把静默泄漏变成当场报错。
def _check_hf_cache_guard(hf_mod: object | None, expected_hub_cache: str) -> None:
    """E5 守卫：禁止 `huggingface_hub.constants` 先于 `pipeline.paths` 被导入并把缓存钉死在错误位置。

    若模块已被提前导入却读不到 `HF_HUB_CACHE`（例如未来版本重命名常量），绝不静默放行，
    当场报错要求调整 import 顺序并同步更新此处校验。
    """
    if hf_mod is None:
        return
    hf_cache = getattr(hf_mod, "HF_HUB_CACHE", None)
    if not hf_cache:
        raise SystemExit(
            "FAIL huggingface_hub.constants 已先于 pipeline.paths 被导入，"
            "且未能读取 HF_HUB_CACHE（可能为新版本改名）；无法确认模型缓存是否已钉在指定目录。\n"
            "     请把 `from . import paths` 挪到该文件所有第三方 import 之前，并检查 paths.py 校验。"
        )
    if os.path.normpath(str(hf_cache)) != os.path.normpath(expected_hub_cache):
        raise SystemExit(
            f"FAIL huggingface_hub 的缓存已被钉在 {hf_cache}，再设 HF_HOME 无效，"
            f"模型会写错位置。\n"
            f"     把 `from . import paths` 挪到该文件所有第三方 import 的前面。"
        )


_check_hf_cache_guard(sys.modules.get("huggingface_hub.constants"), os.environ["HF_HUB_CACHE"])


def _pipeline_excepthook(exc_type, exc_value, exc_traceback):
    """流水线哨卫：任何未捕获异常尾部追加「不许私改 pipeline」的硬提示。

    防的是 Agent 见到报错就顺手给 pipeline/ 加单期特判（三期踩出过的形态）。
    只追加提示，不改退出行为；pytest 下不装（测试需要原样的异常语义）。
    """
    import traceback

    traceback.print_exception(exc_type, exc_value, exc_traceback)
    if not issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
        print(
            "\n" + "=" * 64 + "\n"
            "🛑 [PIPELINE GUARD] 流水线执行异常中断！\n"
            "👉 先检查当期输入（文稿字段格式、语法、素材缺失）——多数异常出在这里。\n"
            "👉 严禁 Agent 私自修改 pipeline/ 源码或添加单期特判。\n"
            "👉 如确信为通用引擎 Bug，必须停下来向人类汇报报错与理由，获准后方可改动代码。\n"
            + "=" * 64,
            file=sys.stderr,
        )


if "pytest" not in sys.modules:
    sys.excepthook = _pipeline_excepthook


_CONF: dict | None = None


def conf(dotted: str, default=None):
    """读 `config/project.json` 的一个值，键用点分：`conf("video.crf", "18")`。

    **每个调用点都必须给出 default，而且 default 要等于原来写死的那个值。**
    这样配置文件缺失、键写错、或者别人 clone 下来还没建配置时，行为与从前完全一致——
    配置是用来「调」的，不是用来「让程序能跑」的。
    把默认值搬进 json 会让缺文件变成一种新的失败模式，而这个项目今天已经有太多静默失败了。
    """
    global _CONF
    if _CONF is None:
        f = CONFIG / "project.json"
        if not f.exists():
            f = CONFIG / "project.example.json"
        try:
            _CONF = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        except json.JSONDecodeError as e:
            raise SystemExit(f"FAIL {f} 不是合法 JSON：{e}")
    cur = _CONF
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def model_revision(repo_id: str) -> str | None:
    """本地缓存里这个模型的 commit sha。取不到返回 None。

    **索引必须自描述模型身份**（ADR-0003）。理由是这类不一致不会自己暴露：
    维度不同会崩，那算运气好；**同维度换 backbone 不会崩**——余弦照样算得出来，
    分数照样落在看起来正常的区间，照样过阈值、照样返回 Top-K、照样渲染出片。
    视觉模型这个风险比文本大得多：CLIP ViT-B/32 与 B/16 都是 512 维。

    从本地缓存目录名读，不走网络：建索引时可能没网，而没网不该导致元信息缺一块。
    """
    root = Path(os.environ.get("HF_HUB_CACHE", str(MODELS / "hub")))
    d = root / f"models--{repo_id.replace('/', '--')}"
    ref = d / "refs" / "main"
    if ref.exists():
        return ref.read_text(encoding="utf-8").strip()
    snaps = sorted((d / "snapshots").glob("*")) if (d / "snapshots").is_dir() else []
    return snaps[-1].name if snaps else None


def atomic_write(dest: Path, data: str | bytes) -> None:
    """写临时文件再 os.replace：落盘要么完整要么没有，不许半份。

    写一半崩溃（断电 / Ctrl-C）的 JSON 会让下次读取在 json.loads 上裸抛，
    比「没有文件」更难办——没有文件报的是「先跑 X 步」，半份文件报的是一行
    离病根很远的解析错误。tmp 与 dest 同目录，os.replace 是同卷原子重命名。
    此前是 subindex/vindex 各一份孪生实现（2026-09-05 审计合并于此）。

    `bytes` 形态（Spec 12 C12-R2）：图片字节绝不重编码，原样落盘——
    走 `write_text` 会多一次 UTF-8 解码/编码往返，非 UTF-8 的二进制当场抛错。
    """
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}_{threading.get_ident()}.tmp")
    try:
        if isinstance(data, bytes):
            tmp.write_bytes(data)
        else:
            tmp.write_text(data, encoding="utf-8")
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def repo_rel(path: Path) -> str:
    """转为相对于 ROOT 的统一相对路径字符串。

    `data` 通常是指向外置盘的符号链接：外置盘上的绝对路径（`/Volumes/<卷>/…/library/…`）
    resolve 之后不在仓库根下，必须再按 `data` 的真实位置折回 `data/…`——否则写进
    登记表的是卷路径，换盘即废（2026-10-11 伪恋期 `bgm register` 实录：「恋人」的
    path 被写成 `/Volumes/Samsung T7/…`；N59 补料池 pool.json 同病）。
    仓库根与 data 之外的路径（测试的 tmp 目录等）原样返回。
    """
    try:
        rel = path.resolve().relative_to(ROOT.resolve())
        return str(rel).replace("\\", "/")
    except ValueError:
        pass
    data = ROOT / "data"
    try:
        rel = path.resolve().relative_to(data.resolve())
        return ("data/" + str(rel)).replace("\\", "/")
    except (ValueError, OSError):
        pass
    try:
        rel = path.relative_to(ROOT)
        return str(rel).replace("\\", "/")
    except ValueError:
        return str(path).replace("\\", "/")


def require_data_at(data: Path) -> Path:
    """`data` 不可达就立刻退出，**绝不自动创建**（`AGENTS.md` / `docs/dev/STANDARD.md` E5）。

    与 preflight.sh 的 require_data 同义，Python 侧的等价物。

    三种失败分开报，因为修法完全不同：还没建 / 盘没挂 / 建了但骨架不全。
    2026-07-30 之前这里只认符号链接，于是没有外置盘、把 data 建成真实目录的人
    拿到的提示是「可能已被误建成本地目录」——**指错了方向，而且是唯一的提示**。
    存放位置是使用者的选择，符号链接只是其中一种放法。

    参数化（Spec 10 C10-R1）：调用方要**检查与写入同一个 data/**，就得在调用时
    取路径——`DATA` 是 import 时算好的模块常量，测试替换 `paths.ROOT` 后它不会变，
    于是检查落在真实 `data/` 上、写入落在临时根里（`ava new` 曾因此建出仓库根
    之外的期目录）。
    """
    if not data.exists():           # 跟随符号链接，悬空即为 False
        if data.is_symlink():
            hint = conf("storage.volume_hint", "外置盘")
            raise SystemExit(
                f"FAIL {data} 是悬空的符号链接，指向 {os.readlink(data)}\n"
                f"     插上{hint} 再跑。别 mkdir——那会在挂载点里建出实体目录，"
                f"盘插上之后反而看不见"
            )
        raise SystemExit(
            f"FAIL {data} 不存在。先建存储骨架：\n"
            f"     ./pipeline/preflight.sh --init [外置盘上的目标目录]"
        )
    if not (data / "library").is_dir():
        raise SystemExit(
            f"FAIL {data} 在，但 {data / 'library'} 不在——骨架不全，或者指错了位置\n"
            f"     ./pipeline/preflight.sh --init [外置盘上的目标目录] 会补齐"
        )
    return data


def require_data() -> Path:
    """模块常量 `DATA` 上的 `require_data_at`，行为与输出字节不变。"""
    return require_data_at(DATA)


def pid_alive(pid: int) -> bool:
    """判断本机 POSIX 进程 ID 是否存活（pid <= 0 恒为 False；PermissionError 视为存活）。"""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


VALID_CLOUD_PROVIDERS: tuple[str, ...] = ("autodl", "colab", "colab-drive")


def detect_active_cloud_provider(
    config_dir: Path | None = None,
    *,
    global_cfg: Mapping[str, Any] | None = None,
) -> str:
    """只读探测当前激活的云端算力后端（零重依赖叶子实现，绝不加载 `pipeline.cloud` 或读凭据值）。

    优先级与 `pipeline.cloud.resolve_provider` 同源：
    `AVA_CLOUD_PROVIDER` > `cloud.local.json["active_provider"]`（兼容旧键 `default_provider`）
    > `cloud.json["provider"]`（兼容旧键 `default_provider`）> `"autodl"`。
    """
    env_p = os.environ.get("AVA_CLOUD_PROVIDER", "").strip().lower()
    if env_p in VALID_CLOUD_PROVIDERS:
        return env_p
    cfg_dir = config_dir if config_dir is not None else CONFIG
    local_p = cfg_dir / "cloud.local.json"
    if local_p.is_file():
        try:
            ldata = json.loads(local_p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            ldata = None
        if isinstance(ldata, dict):
            for key in ("active_provider", "default_provider"):
                prov = str(ldata.get(key) or "").strip().lower()
                if prov in VALID_CLOUD_PROVIDERS:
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
            if prov in VALID_CLOUD_PROVIDERS:
                return prov
    return "autodl"
