"""通道 1 的 producer：人脸检测 → 角色嵌入 → 聚类 → 人工贴名（ADR-0003 第 1 层）。

    python -m pipeline.faces detect 春物 S01E01 ...   # ① 检测 + 嵌入（最贵的一步）
    python -m pipeline.faces cluster 春物              # ② 聚类，出联系表
    python -m pipeline.faces sheet 春物                # 出联系表看图
    python -m pipeline.faces name 春物 3 雪乃           # ③ 人给每簇贴名
    python -m pipeline.faces presence 春物             # ④ 落角色在场索引

支持按素材池插拔两种人脸后端（由 `visual.presence_producer_by_pool.<池>` / `visual.presence_producer` 决定）：
- `ccip`（动漫默认）：YOLOv8 动漫人脸检测 + 正方形扩边（`face_expand`）+ CCIP 768 维嵌入 + 学出来的度量；
- `arcface`（实拍影视/纪录片）：InsightFace RetinaFace/SCRFD (`det_10g`) 人脸与 5 点关键点检测
  + 5 点仿射对齐（112×112，不走动漫 `face_expand=1.6`）+ ArcFace (`w600k_r50` ONNX) 512 维 L2 归一化嵌入 + 余弦距离。
两种后端复用相同的 4 步工作流与 `vindex.write_presence` 输出格式，元信息自描述 `producer` / `model_id` / `decision_threshold`，
严禁跨 producer 混用或跨作品抄阈值（ADR-0003 / ADR-0004）。

**为什么不是更便宜的 booru tagger。** ADR-0003 把 tagger 排在这条路之前当探针，
理由是它可能连聚类和贴名一起顶掉。2026-08-03 探针跑完，答案是不能：

| tagger | 春物 12 角色词表覆盖 | 实测置信度 |
|---|---|---|
| SmilingWolf/wd-swinv2-tagger-v3 | 3/12（**连主角八幡都没有**） | 雪乃 0.99、结衣 0.997 |
| deepghs/camie_tagger_onnx | 11/12 | **0.03–0.14，等于认不出** |
| pixai-tagger-v0.9 | 4/12 | 620 GFLOPs，一季 8.4 小时 |

**词表大的认不准，认得准的词表小。** 而这条路的词表不受限——它不从预训练标签集里
认人，是从这部作品自己的素材里聚出簇再由人贴名，所以能覆盖到任意冷门角色或真人演员。

第 3 步的人工介入**是设计的一部分，不是妥协**：一部作品只做一次，与音色、BGM 曲目表、
作品笔记同属 Phase 0 资产；而姐妹脸/同妆容演员这类只有人能一眼分开。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date
from pathlib import Path

from . import paths, sheet, shots, vindex

import numpy as np

# YOLOv8 动漫人脸检测。imgutils 的默认档（level='s', version='v1.4'）。
FACE_REPO = "deepghs/anime_face_detection"
FACE_MODEL = "face_detect_v1.4_s"
FACE_CONF = 0.25          # imgutils 默认
FACE_IOU = 0.7            # imgutils 默认

# CCIP：**专门为「两张图是不是同一个动漫角色」训练的度量**，不是通用人脸嵌入。
# 这一点对本项目要紧：雪乃/陽乃是姐妹、人设高度相似，ADR-0003 把她们列为
# 「第 1 层最大的单点风险」，而通用人脸嵌入在动漫上本来就弱。
CCIP_REPO = "deepghs/ccip_onnx"
CCIP_MODEL = "ccip-caformer-24-randaug-pruned"
CCIP_SIZE = 384
# CLIP 的均值方差，不是 ImageNet 的。抄错不会报错，只会让所有距离一起漂。
CCIP_MEAN = (0.48145466, 0.4578275, 0.40821073)
CCIP_STD = (0.26862954, 0.26130258, 0.27577711)

# 作者验证集上的同人阈值（`metrics.json`），f1 0.917 / 精确率 0.933 / 召回率 0.901。
# **留在这里只作参照，判定不用它**——理由见下面那条。
CCIP_AUTHOR_THRESHOLD = 0.17847511429108218

# 判定用的同人上界。**必须在本部番上重新标定，作者那个数在这里太松。**
#
# 作者的 0.1785 是跨多部番标的：它要回答的是「这两张图是不是同一个角色」，
# 跨番时不同角色差得远，松一点无所谓。而这里要回答的是
# **「这张脸是这部番里已登记的哪一个角色」**——同一部番的角色是同一个人设计的，
# 距离整体压缩，而且画面里还有大量没登记的路人。
#
# 2026-08-03 两次标定，第二次推翻第一次：
#
# 1. 在 S01E01 的 67 张人工确认过的代表脸上留一评测：
#    到**同人**其他脸的最近距离 中位 0.016 / 90 分位 0.028 / **最大 0.045**；
#    到**别人**的最近距离 中位 0.208 / **最小 0.051**。两个分布不重叠，边界在 0.05。
# 2. 但当时只有 4 个角色，用作者的 0.1785 当门槛也是 20/20 全对，就没换。
#    **全季 10 个角色时它崩了**：阳乃抽检 20 张只有 3–4 张真是她，
#    被判给她的其实是八幡、海老名、平冢静和各种背景路人，距离全在 0.07–0.17。
#    全季 2936 张脸的 best 距离中位数是 0.083——**一半的脸压根不属于任何已登记角色**，
#    而 0.05–0.1785 这一段里「最近的那个」基本是随机的。
#
# 所以门槛取 0.05。代价是召回率从 77% 掉到 31%，**这是要的方向**：
# 整条角色过滤链建在「检测到 X 可信」上，宁可少认，不可认错（ADR-0003「检测的不对称」）。
# 2026-08-16 从硬编码迁进 config（project.json 的 visual.ccip_same）；
# 2026-09-05 起按番分键（审计 P1-1，与 shots.threshold 的「换番即崩」同源修复），
# 缺键当场失败，不许抄别番的数。
def _calibrated(key: str, anime: str) -> float:
    """逐池标定值的统一读取：按池分键，缺键当场失败。

    这些值曾是全局标量——给新作品标定就覆盖旧作品口径，「换一部作品就要动全局」
    正是总纲点名的缺陷。按池分键后新作品标定只加一行配置，绝不跨作品抄阈值。
    """
    table = paths.conf(f"visual.{key}")
    v = table.get(anime) if isinstance(table, dict) else None
    if v is None:
        note_key = "_arcface_note" if key.startswith("arcface_") else "_ccip_note"
        hint = (f"先跑 `python -m pipeline.vprobe arcface {anime}` 做留一法标定"
                if key.startswith("arcface_")
                else f"先在这部作品上标定（方法见本文件上方各注释与 config/project.json 的 {note_key}）")
        raise SystemExit(
            f"FAIL config/project.json 的 visual.{key} 里没有《{anime}》。\n"
            f"     逐池标定值，不许跨作品抄阈值：{hint}，"
            f"再通过 `python -m pipeline.calibration set visual.{key}.{anime} <值> --evidence ...` 写入")
    return float(v)


def ccip_same(anime: str) -> float:
    return _calibrated("ccip_same", anime)

# 归队时要求最近的角色比第二近的角色近这么多。
#
# **只用上面那个阈值不够，这是实测出来的。** 作者的 0.1785 是跨多部番标定的，
# 而同一部番里角色画风是同一个人设计的，距离整体压缩得多。
# 2026-08-03 在 S01E01 的 7 个簇、67 张人工确认过的代表脸上留一评测：
#
# | | 中位 | 90 分位 | 极值 |
# |---|---|---|---|
# | 到**同一个人**其他脸的最近距离 | 0.016 | 0.028 | 最大 **0.045** |
# | 到**别人**的最近距离 | 0.208 | — | 最小 **0.051** |
#
# 两个分布不重叠，「离谁最近就是谁」67/67 全对。**但最难的一对是平冢静与雪乃：
# 0.051**——两人都是黑长直，人设本来就像，绝对阈值 0.1785 会把她们判成同一个人。
# 初版就是这么写的（「只落进一个人的半径才算数」），结果 391 张脸有 249 张
# 因为同时落进静和雪乃的半径被丢掉，雪乃全集只认出 2 个镜头。
#
# 0.02 的依据：最难那一对的领先量是 0.022，取 0.02 恰好 67 张全保留且全判对。
# **这是在代表脸上标定的，而代表脸是各簇里最典型的那些**，所以真实素材上的领先量
# 只会更小——那些会被判成「没认出来」，这正是安全的方向（ADR-0003「检测的不对称」）。
# 逐角色抽检见 `python -m pipeline.vprobe presence`。
# 2026-08-16 迁进 config；2026-09-05 起按番分键（visual.ccip_margin.<番>）。
def ccip_margin(anime: str) -> float:
    return _calibrated("ccip_margin", anime)

# 聚类用 OPTICS，参数取 imgutils 的库默认（`ccip_clustering` 的 method='optics'）。
#
# **DBSCAN 那组参数在这份素材上不能用。** 2026-08-03 实测 S01E01 的 391 张脸：
#
# | 方法 | 簇数 | 噪声 | 最大簇 |
# |---|---|---|---|
# | DBSCAN eps=0.1292 min=2（作者 cluster.json） | 3 | 10 | **377** |
# | DBSCAN eps=0.1785 min=2 | 1 | 3 | **388** |
# | OPTICS max_eps=0.5 min=5（库默认） | 7 | 324 | 13 |
#
# 成因是 DBSCAN 的密度连通：侧脸和背影在两个角色之间充当桥，A~B、B~C 就把 A 和 C
# 并进一簇，整季的脸最后串成一坨。**而并错了不会报错**——它只是让贴名时看到一个
# 「什么人都有」的簇，人贴不下去，或者更糟，随手贴了一个名字。
#
# OPTICS 噪声率高（83%）不构成问题：**聚类这一步只负责找出可供人确认的代表脸**，
# 剩下的脸在第 ④ 步按到代表脸的距离归队。
CCIP_MAX_EPS = 0.5
CCIP_MIN_SAMPLES = 5

# 人脸框往外扩多少倍再送 CCIP。**动漫角色的身份信息大半在头发上**，
# 而检测框只框脸，直接裁会把最有辨识度的部分切掉。1.6 是起点，
# 抽检（`vprobe presence`）发现认混了就回来调，调完要重跑嵌入。
# 2026-08-16 迁进 config；2026-09-05 起按番分键（visual.face_expand.<番>）。
def face_expand(anime: str) -> float:
    return _calibrated("face_expand", anime)

# 聚类用的采样上限。全季一万八千张脸，两两距离矩阵是 O(n²)——
# 18000² 的 float32 是 1.3G。这一步的目的只是**让人看见有哪些簇**，采样足够；
# 剩下的脸在第 ④ 步按到各簇代表脸的距离归队，那一步是 O(n × 代表脸数)。
#
# 度量本身很便宜（2026-08-03 实测：4000×4000 只要 0.04 秒、峰值 727MB），
# 真正的约束是**人要看的簇数**——采样越大簇越碎，贴名的人工就越多。
CLUSTER_SAMPLE = 4000
# 每簇留几张代表脸，用于第 ④ 步给全部脸归队，以及出联系表给人看
PROTOTYPES = 24

# ---------------------------------------------------------------- 实拍后端常量（InsightFace RetinaFace + ArcFace）

# InsightFace buffalo_l 组合：SCRFD/RetinaFace 检测器（det_10g）+ ArcFace ResNet-50 识别器（w600k_r50）。
# 权重优先读取本机 `data/models/insightface/buffalo_l/` 平铺文件，缺失时经 HF_HOME（已由 paths 钉盘）下载，
# 绝不依赖 insightface 包自带的 `~/.insightface/` 系统盘默认缓存。
ARCFACE_REPO = "lithiumice/insightface"
ARCFACE_DET_FILE = "models/buffalo_l/det_10g.onnx"
ARCFACE_REC_FILE = "models/buffalo_l/w600k_r50.onnx"
ARCFACE_DET_ID = "insightface/buffalo_l/det_10g"
ARCFACE_MODEL_ID = "insightface/buffalo_l/w600k_r50"
ARCFACE_DET_SIZE = (640, 640)
ARCFACE_DET_CONF = 0.5          # InsightFace RetinaFace/SCRFD 默认检测置信度
ARCFACE_DET_IOU = 0.4           # InsightFace RetinaFace/SCRFD 默认 NMS IoU
ARCFACE_DET_STRIDES = (8, 16, 32)
ARCFACE_DET_NUM_ANCHORS = 2
ARCFACE_DET_MEAN = 127.5        # RetinaFace/SCRFD 训练归一化：(RGB - 127.5) / 128.0
ARCFACE_DET_STD = 128.0

ARCFACE_SIZE = 112              # ArcFace 标准 5 点仿射对齐输入尺寸（112×112，不走动漫 face_expand=1.6）
ARCFACE_DIM = 512               # w600k_r50 输出 512 维 L2 归一化特征
ARCFACE_REC_MEAN = 127.5        # ArcFace 训练归一化：(RGB - 127.5) / 127.5
ARCFACE_REC_STD = 127.5

# ArcFace 5 点标准参考关键点（InsightFace `face_align.py` arcface_dst，对应 112×112）：
# 顺序固定为 [左眼, 右眼, 鼻尖, 左嘴角, 右嘴角]。抄错顺序或坐标不会报错，只会让对齐后的脸扭曲/错位。
ARCFACE_DST = np.array([
    [38.2946, 51.6963],
    [73.5318, 51.5014],
    [56.0252, 71.7366],
    [41.5493, 92.3655],
    [70.7299, 92.2041],
], dtype=np.float32)

# OPTICS 实拍聚类参数：仅用于产出供人工确认的代表簇（真正归队由逐池标定的 arcface_same / arcface_margin 裁决）。
# 真人同人 ArcFace 余弦距离通常在 0.15–0.55，max_eps=0.6 覆盖跨打光/微侧脸，同时避免跨演员密度桥连。
ARCFACE_MAX_EPS = 0.6
ARCFACE_MIN_SAMPLES = 5


def arcface_same(anime: str) -> float:
    """实拍 ArcFace 同人余弦距离上界：严格按池分键读取，无代码默认值，缺键当场硬失败。"""
    return _calibrated("arcface_same", anime)


def arcface_margin(anime: str) -> float:
    """实拍 ArcFace 归队领先量（第二近 − 最近 ≥ margin）：严格按池分键读取，无代码默认值，缺键硬失败。"""
    return _calibrated("arcface_margin", anime)


_SHA256_CACHE: dict[tuple[str, int, int, int, int, int], str] = {}
_SHA256_CACHE_MIN_BYTES = 1 << 20  # 仅缓存 >=1MB 真实权重文件；小文件直算避免同毫秒覆写失敏


def _file_sha256_prefix(path: Path, n_hex: int = 16) -> str:
    st = path.stat()
    cache_key: tuple[str, int, int, int, int, int] | None = None
    if st.st_size >= _SHA256_CACHE_MIN_BYTES:
        cache_key = (str(path.resolve()), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, n_hex)
        cached = _SHA256_CACHE.get(cache_key)
        if cached is not None:
            return cached
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    digest = h.hexdigest()[:n_hex]
    if cache_key is not None:
        _SHA256_CACHE[cache_key] = digest
    return digest


def arcface_revision(local_name: str = "w600k_r50.onnx") -> str | None:
    """ArcFace 模型版本标识：本地平铺 ONNX 取内容指纹 `local:<sha256前16位>`，否则读 HF 缓存 revision。

    不给本地平铺文件算指纹时，替换同维度（512 维）本地权重不会触发 `_check_meta` 报错，
    导致新旧嵌入空间静默混用（ADR-0003）。
    """
    local = _local_arcface_path(local_name)
    if local is not None:
        return f"local:{_file_sha256_prefix(local)}"
    return paths.model_revision(ARCFACE_REPO)


def faces_path(anime: str, key: str) -> Path:
    return vindex.VINDEX_DIR / f"{anime}_{key}.faces.json"


def clusters_path(anime: str) -> Path:
    return vindex.VINDEX_DIR / f"{anime}.clusters.json"


# ---------------------------------------------------------------- 模型


_M: dict = {}


def _session(repo: str, filename: str):
    key = f"{repo}/{filename}"
    if key not in _M:
        import onnxruntime as ort
        from huggingface_hub import hf_hub_download

        _M[key] = ort.InferenceSession(
            hf_hub_download(repo, filename), providers=["CPUExecutionProvider"])
    return _M[key]


def _face_session():
    s = _session(FACE_REPO, f"{FACE_MODEL}/model.onnx")
    meta = s.get_modelmeta().custom_metadata_map
    imgsz = json.loads(meta["imgsz"]) if "imgsz" in meta else [640, 640]
    # 模型元数据里的 names（{0: 'face'} 标签表）在 detect 里从未被用到，
    # 原先拿 eval 去解它纯属给下载来的字符串开任意代码面——2026-08-16
    # 审计 2-33 连解析带返回值一起删了，这里只取 imgsz
    return s, tuple(imgsz)


# ---------------------------------------------------------------- 检测


def _xywh2xyxy(x: np.ndarray) -> np.ndarray:
    y = np.copy(x)
    y[..., 0] = x[..., 0] - x[..., 2] / 2
    y[..., 1] = x[..., 1] - x[..., 3] / 2
    y[..., 2] = x[..., 0] + x[..., 2] / 2
    y[..., 3] = x[..., 1] + x[..., 3] / 2
    return y


def _nms(boxes: np.ndarray, scores: np.ndarray, iou_threshold: float) -> list[int]:
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = (x2 - x1 + 1) * (y2 - y1 + 1)
    order = scores.argsort()[::-1]
    keep = []
    while order.size > 0:
        i = order[0]
        keep.append(int(i))
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        w = np.maximum(0.0, xx2 - xx1 + 1)
        h = np.maximum(0.0, yy2 - yy1 + 1)
        inter = w * h
        iou = inter / (areas[i] + areas[order[1:]] - inter)
        order = order[np.where(iou <= iou_threshold)[0] + 1]
    return keep


def detect(img) -> list[tuple[tuple[int, int, int, int], float]]:
    """一张图 → [(x0,y0,x1,y1), 置信度]。

    预处理照 imgutils 的 `yolo_predict`：**直接缩到模型的 imgsz，不做 letterbox**，
    坐标按缩放比还原回原图。不是我偷懒——letterbox 与直缩的坐标还原方式不同，
    混用会让框整体偏移，而偏移了的框裁出来仍然是一张「像脸」的图，不报错。
    """
    sess, imgsz = _face_session()
    ow, oh = img.size
    im = img.resize(imgsz)
    x = (np.asarray(im, dtype=np.float32) / 255.0).transpose(2, 0, 1)[None]
    out = sess.run(None, {sess.get_inputs()[0].name: x})[0][0]   # [4+nc, boxes]

    max_scores = out[4:, :].max(axis=0)
    out = out[:, max_scores > FACE_CONF].transpose(1, 0)
    if not out.size:
        return []
    boxes, scores = _xywh2xyxy(out[:, :4]), out[:, 4:].max(axis=1)
    keep = _nms(boxes, scores, FACE_IOU)
    sx, sy = ow / imgsz[0], oh / imgsz[1]
    return [((int(np.clip(boxes[i][0] * sx, 0, ow)), int(np.clip(boxes[i][1] * sy, 0, oh)),
              int(np.clip(boxes[i][2] * sx, 0, ow)), int(np.clip(boxes[i][3] * sy, 0, oh))),
             float(scores[i])) for i in keep]


def crop(img, box: tuple[int, int, int, int], expand: float):
    """按 `expand` 往外扩再裁。扩的是**正方形**，避免拉伸——CCIP 会把图直缩到 384×384。"""
    x0, y0, x1, y1 = box
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    half = max(x1 - x0, y1 - y0) * expand / 2
    return img.crop((int(cx - half), int(cy - half), int(cx + half), int(cy + half)))


# ---------------------------------------------------------------- 嵌入


def embed(crops: list) -> np.ndarray:
    """人脸裁片 → CCIP 768 维特征。"""
    sess = _session(CCIP_REPO, f"{CCIP_MODEL}/model_feat.onnx")
    mean = np.asarray(CCIP_MEAN, dtype=np.float32)[:, None, None]
    std = np.asarray(CCIP_STD, dtype=np.float32)[:, None, None]
    out = []
    for im in crops:
        a = np.asarray(im.convert("RGB").resize((CCIP_SIZE, CCIP_SIZE)),
                       dtype=np.float32).transpose(2, 0, 1) / 255.0
        out.append((a - mean) / std)
    if not out:
        return np.zeros((0, 768), dtype=np.float32)
    return sess.run(["output"], {"input": np.stack(out)})[0].astype(np.float32)


def differences(feats: np.ndarray) -> np.ndarray:
    """两两「是不是同一个角色」的距离矩阵。**这是学出来的度量，不是余弦。**

    所以阈值也必须用作者给的那个（0.1785），不能套用别处的经验值。
    """
    sess = _session(CCIP_REPO, f"{CCIP_MODEL}/model_metrics.onnx")
    return sess.run(["output"], {"input": feats.astype(np.float32)})[0]


def cross_differences(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """A 中每张脸到 B 中每张脸的距离。度量模型只吃一个批次并吐全矩阵，所以拼起来取块。"""
    n = len(a)
    return differences(np.vstack([a, b]))[:n, n:]


# ---------------------------------------------------------------- 实拍后端（RetinaFace + 5 点仿射 + ArcFace）


def _local_arcface_path(local_name: str) -> Path | None:
    """优先查找本地平铺模型文件（`data/models/insightface/buffalo_l/` 或配置目录）。"""
    cfg_dir = paths.conf("visual.arcface_model_dir")
    cands = []
    if cfg_dir:
        cands.append(Path(str(cfg_dir)) / local_name)
    cands.append(paths.MODELS / "insightface" / "buffalo_l" / local_name)
    for p in cands:
        if p.is_file():
            return p
    return None


def _arcface_session(hf_filename: str, local_name: str):
    key = f"arcface:{local_name}"
    if key not in _M:
        import onnxruntime as ort

        local = _local_arcface_path(local_name)
        if local is not None:
            model_path = str(local)
        else:
            from huggingface_hub import hf_hub_download

            model_path = hf_hub_download(ARCFACE_REPO, hf_filename)
        _M[key] = ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])
    return _M[key]


def estimate_similarity_transform(src_pts: np.ndarray, dst_pts: np.ndarray) -> np.ndarray:
    """Umeyama 2D 相似变换（纯 NumPy）：旋转 + 等比缩放 + 平移，返回 `(2, 3)` 仿射矩阵。

    前向映射：`[x', y']^T = M @ [x, y, 1]^T`。不引入剪切变形，保持五官相对比例
    （与 InsightFace `face_align.estimate_norm` 同源）。退化关键点（共点/非有限数）直接报错。
    """
    src = np.asarray(src_pts, dtype=np.float64)
    dst = np.asarray(dst_pts, dtype=np.float64)
    if src.ndim != 2 or dst.ndim != 2 or src.shape != dst.shape or src.shape[1] != 2 or src.shape[0] < 2:
        raise ValueError(f"关键点形状不合法：src={src.shape}, dst={dst.shape}（期望同形且为 (N>=2, 2)）")
    if not (np.all(np.isfinite(src)) and np.all(np.isfinite(dst))):
        raise ValueError("关键点含 NaN/Inf，无法估计仿射变换")

    mu_s = src.mean(axis=0)
    mu_d = dst.mean(axis=0)
    sc = src - mu_s
    dc = dst - mu_d
    var_s = float(np.mean(np.sum(sc ** 2, axis=1)))
    if var_s < 1e-12:
        raise ValueError("源关键点退化（方差为零），无法估计相似变换")

    cov = (dc.T @ sc) / len(src)
    u, d, vt = np.linalg.svd(cov)
    sign = np.ones(2, dtype=np.float64)
    if np.linalg.det(cov) < 0:
        sign[1] = -1.0
    elif np.linalg.matrix_rank(cov) == 1 and np.linalg.det(u) * np.linalg.det(vt) < 0:
        sign[1] = -1.0

    rot = u @ np.diag(sign) @ vt
    scale = float(np.sum(d * sign)) / var_s
    if not np.isfinite(scale) or scale <= 1e-12:
        raise ValueError("相似变换缩放因子退化，无法对齐人脸")

    t = mu_d - scale * (rot @ mu_s)
    m = np.zeros((2, 3), dtype=np.float64)
    m[:, :2] = scale * rot
    m[:, 2] = t
    return m


def align_face(img, landmarks, size: int = ARCFACE_SIZE):
    """按 5 点关键点将真人人脸仿射对齐到 `size×size`（默认 112×112，不走动漫 `face_expand`）。

    Pillow `Image.transform(AFFINE)` 以像素中心 `(x + 0.5, y + 0.5)` 求值逆矩阵，
    因此用 `T(+0.5) @ M^{-1} @ T(-0.5)` 补偿半像素偏移，与 `cv2.warpAffine` 保持亚像素级对齐。
    """
    from PIL import Image

    if size <= 0:
        raise ValueError(f"对齐尺寸必须 > 0，收到 {size}")
    dst = ARCFACE_DST.astype(np.float64) * (size / 112.0)
    m = estimate_similarity_transform(landmarks, dst)
    m3 = np.vstack([m, [0.0, 0.0, 1.0]])
    inv = np.linalg.inv(m3)
    t_plus = np.array([[1.0, 0.0, 0.5], [0.0, 1.0, 0.5], [0.0, 0.0, 1.0]], dtype=np.float64)
    t_minus = np.array([[1.0, 0.0, -0.5], [0.0, 1.0, -0.5], [0.0, 0.0, 1.0]], dtype=np.float64)
    pil_inv = t_plus @ inv @ t_minus
    coeffs = tuple(float(x) for x in pil_inv[:2].ravel())
    return img.convert("RGB").transform(
        (size, size), Image.Transform.AFFINE, coeffs, resample=Image.Resampling.BILINEAR
    )


def _distance2bbox(points: np.ndarray, distance: np.ndarray,
                   max_shape: tuple[int, int] | None = None) -> np.ndarray:
    x1 = points[:, 0] - distance[:, 0]
    y1 = points[:, 1] - distance[:, 1]
    x2 = points[:, 0] + distance[:, 2]
    y2 = points[:, 1] + distance[:, 3]
    boxes = np.stack([x1, y1, x2, y2], axis=-1)
    if max_shape is not None:
        boxes[:, 0] = np.clip(boxes[:, 0], 0, max_shape[1])
        boxes[:, 1] = np.clip(boxes[:, 1], 0, max_shape[0])
        boxes[:, 2] = np.clip(boxes[:, 2], 0, max_shape[1])
        boxes[:, 3] = np.clip(boxes[:, 3], 0, max_shape[0])
    return boxes


def _distance2kps(points: np.ndarray, distance: np.ndarray,
                  max_shape: tuple[int, int] | None = None) -> np.ndarray:
    preds = []
    for i in range(0, distance.shape[1], 2):
        px = points[:, 0] + distance[:, i]
        py = points[:, 1] + distance[:, i + 1]
        if max_shape is not None:
            px = np.clip(px, 0, max_shape[1])
            py = np.clip(py, 0, max_shape[0])
        preds.append(px)
        preds.append(py)
    return np.stack(preds, axis=-1).reshape((-1, 5, 2))


def _scrfd_decode(
    outputs: list[np.ndarray],
    input_size: tuple[int, int],
    det_scale: float,
    orig_size: tuple[int, int],
    *,
    conf: float = ARCFACE_DET_CONF,
    iou: float = ARCFACE_DET_IOU,
    strides: tuple[int, ...] = ARCFACE_DET_STRIDES,
    num_anchors: int = ARCFACE_DET_NUM_ANCHORS,
) -> list[tuple[tuple[int, int, int, int], float, np.ndarray]]:
    """RetinaFace / SCRFD (`det_10g.onnx`) 多尺度 FPN 输出解码（纯 NumPy）。

    `outputs` 为 9 个张量：`[scores×3, bboxes×3, kps×3]`，依次对应 `strides=(8, 16, 32)`。
    """
    fmc = len(strides)
    if len(outputs) < fmc * 3:
        raise ValueError(f"SCRFD/RetinaFace 输出张量数不足：期望 >= {fmc * 3}，实际 {len(outputs)}")
    in_w, in_h = input_size
    ow, oh = orig_size
    scores_all, boxes_all, kps_all = [], [], []
    for idx, stride in enumerate(strides):
        sc = np.asarray(outputs[idx], dtype=np.float32).reshape(-1)
        bbox_preds = np.asarray(outputs[idx + fmc], dtype=np.float32).reshape(-1, 4) * stride
        kps_preds = np.asarray(outputs[idx + fmc * 2], dtype=np.float32).reshape(-1, 10) * stride

        fh, fw = in_h // stride, in_w // stride
        centers = np.stack(np.mgrid[:fh, :fw][::-1], axis=-1).astype(np.float32) * stride
        centers = centers.reshape(-1, 2)
        if num_anchors > 1:
            centers = np.stack([centers] * num_anchors, axis=1).reshape(-1, 2)

        if len(sc) != len(centers) or len(bbox_preds) != len(centers) or len(kps_preds) != len(centers):
            raise ValueError(
                f"SCRFD stride={stride} 锚点数不匹配：centers={len(centers)}, "
                f"scores={len(sc)}, boxes={len(bbox_preds)}, kps={len(kps_preds)}"
            )
        pos = np.where(sc >= conf)[0]
        if pos.size == 0:
            continue
        boxes = _distance2bbox(centers, bbox_preds)[pos]
        kps = _distance2kps(centers, kps_preds)[pos]
        scores_all.append(sc[pos])
        boxes_all.append(boxes)
        kps_all.append(kps)

    if not scores_all:
        return []
    scores = np.concatenate(scores_all, axis=0)
    boxes = np.concatenate(boxes_all, axis=0) / det_scale
    kps = np.concatenate(kps_all, axis=0) / det_scale

    keep = _nms(boxes, scores, iou)
    out = []
    for i in keep:
        b = (
            int(np.clip(round(float(boxes[i, 0])), 0, ow)),
            int(np.clip(round(float(boxes[i, 1])), 0, oh)),
            int(np.clip(round(float(boxes[i, 2])), 0, ow)),
            int(np.clip(round(float(boxes[i, 3])), 0, oh)),
        )
        out.append((b, float(scores[i]), kps[i].astype(np.float32)))
    return out


def detect_arcface(img) -> list[tuple[tuple[int, int, int, int], float, np.ndarray]]:
    """RetinaFace / SCRFD 真人人脸检测 → `[((x0, y0, x1, y1), 置信度, kps_5x2)]`。

    预处理照 InsightFace `RetinaFace.detect`：保持纵横比缩放贴左上角补黑至 640×640，
    RGB `(x - 127.5) / 128.0` NCHW；坐标按缩放比还原回原图。
    """
    from PIL import Image

    sess = _arcface_session(ARCFACE_DET_FILE, "det_10g.onnx")
    rgb = img.convert("RGB")
    ow, oh = rgb.size
    in_w, in_h = ARCFACE_DET_SIZE
    im_ratio = oh / ow
    model_ratio = in_h / in_w
    if im_ratio > model_ratio:
        new_h = in_h
        new_w = max(1, int(new_h / im_ratio))
    else:
        new_w = in_w
        new_h = max(1, int(new_w * im_ratio))
    det_scale = float(new_h) / float(oh)

    canvas = Image.new("RGB", (in_w, in_h), (0, 0, 0))
    canvas.paste(rgb.resize((new_w, new_h), Image.Resampling.BILINEAR), (0, 0))
    x = (np.asarray(canvas, dtype=np.float32) - ARCFACE_DET_MEAN) / ARCFACE_DET_STD
    x = x.transpose(2, 0, 1)[None]
    outputs = sess.run(None, {sess.get_inputs()[0].name: x})
    return _scrfd_decode(outputs, ARCFACE_DET_SIZE, det_scale, (ow, oh))


def l2_normalize(vecs: np.ndarray) -> np.ndarray:
    """按行 L2 归一化（纯 NumPy）。全零向量保持为零，不产生 NaN。"""
    v = np.asarray(vecs, dtype=np.float32)
    if v.ndim != 2:
        raise ValueError(f"期望二维矩阵 (N, D)，收到 {v.shape}")
    if v.shape[0] == 0:
        return v.copy()
    norms = np.linalg.norm(v, axis=1, keepdims=True)
    safe = np.where(norms > 1e-12, norms, 1.0)
    return np.where(norms > 1e-12, v / safe, 0.0).astype(np.float32)


def embed_arcface(aligned_crops: list) -> np.ndarray:
    """112×112 仿射对齐人脸裁片 → ArcFace (`w600k_r50`) 512 维 L2 归一化特征。"""
    if not aligned_crops:
        return np.zeros((0, ARCFACE_DIM), dtype=np.float32)
    sess = _arcface_session(ARCFACE_REC_FILE, "w600k_r50.onnx")
    inp = sess.get_inputs()[0]
    batch = []
    for im in aligned_crops:
        rgb = im.convert("RGB")
        if rgb.size != (ARCFACE_SIZE, ARCFACE_SIZE):
            rgb = rgb.resize((ARCFACE_SIZE, ARCFACE_SIZE))
        a = (np.asarray(rgb, dtype=np.float32) - ARCFACE_REC_MEAN) / ARCFACE_REC_STD
        batch.append(a.transpose(2, 0, 1))
    arr = np.stack(batch)
    # 兼容静态 batch=1 导出的 w600k_r50.onnx，避免多人同框推理时报维度不匹配
    if len(batch) > 1 and inp.shape and inp.shape[0] == 1:
        out = np.concatenate(
            [sess.run(None, {inp.name: arr[i : i + 1]})[0] for i in range(len(batch))],
            axis=0,
        )
    else:
        out = sess.run(None, {inp.name: arr})[0]
    return l2_normalize(out)


def cosine_distance_matrix(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """A 中每条向量到 B 中每条向量的余弦距离矩阵 `1 - cos(a, b) ∈ [0, 2]`（纯 NumPy）。

    内部强制做 L2 归一化，即使传入未归一化向量也保证度量成立；两矩阵维度不符当场抛 ValueError。
    """
    a_n = l2_normalize(a)
    b_n = l2_normalize(b)
    if a_n.shape[1] != b_n.shape[1]:
        raise ValueError(f"向量维度不一致：{a_n.shape[1]} vs {b_n.shape[1]}")
    if a_n.shape[0] == 0 or b_n.shape[0] == 0:
        return np.zeros((a_n.shape[0], b_n.shape[0]), dtype=np.float32)
    sim = np.clip(a_n @ b_n.T, -1.0, 1.0)
    return np.clip(1.0 - sim, 0.0, 2.0).astype(np.float32)


def assign_faces(
    dist: np.ndarray,
    tags: list[str],
    same: float,
    margin: float,
) -> list[tuple[str | None, float | None, bool]]:
    """纯函数归队裁决：`dist[n_faces, n_tags]` → `[(命中角色或 None, 相似度 1-d 或 None, 是否因 margin 模糊放弃)]`。

    两条判据缺一不可（CCIP 与 ArcFace 共享同一裁决逻辑，阈值各自逐池标定、绝不混用）：
    1. `best < same`（像某个已登记角色）；
    2. `second - best >= margin`（明确像谁，不落在两个角色中间的模糊带）。
    """
    d = np.asarray(dist, dtype=np.float64)
    if d.ndim != 2 or d.shape[1] != len(tags):
        raise ValueError(f"距离矩阵形状 {d.shape} 与角色数 {len(tags)} 对不上")
    if not tags:
        raise ValueError("角色列表 tags 不能为空")
    if same <= 0 or margin < 0:
        raise ValueError(f"归队阈值非法：same={same}, margin={margin}")
    if d.shape[0] == 0:
        return []

    order = np.argsort(d, axis=1)
    decisions: list[tuple[str | None, float | None, bool]] = []
    for row, od in zip(d, order):
        best = float(row[od[0]])
        second = float(row[od[1]]) if len(tags) > 1 else float("inf")
        if best >= same:
            decisions.append((None, None, False))
            continue
        if second - best < margin:
            decisions.append((None, None, True))
            continue
        decisions.append((tags[int(od[0])], round(1.0 - best, 4), False))
    return decisions


# ---------------------------------------------------------------- 后端抽象


class FaceBackend:
    """通道 1 人脸识别后端抽象：同一套 4 步工作流对接不同域模型（ADR-0003）。"""

    name: str
    detector_id: str
    embedder_id: str
    dim: int
    distance_metric: str
    max_eps: float
    min_samples: int

    def detector_revision(self) -> str | None:
        raise NotImplementedError

    def embedder_revision(self) -> str | None:
        raise NotImplementedError

    def detect_and_embed(self, img, anime: str, shot_idx: int) -> tuple[list[dict], np.ndarray | None]:
        raise NotImplementedError

    def crop_for_sheet(self, img, rec: dict, anime: str):
        raise NotImplementedError

    def differences(self, feats: np.ndarray) -> np.ndarray:
        raise NotImplementedError

    def cross_differences(self, a: np.ndarray, b: np.ndarray) -> np.ndarray:
        raise NotImplementedError

    def thresholds(self, anime: str) -> tuple[float, float]:
        raise NotImplementedError

    def cluster_threshold_meta(self, anime: str) -> float | None:
        raise NotImplementedError

    def faces_meta_extra(self, anime: str) -> dict:
        raise NotImplementedError

    def presence_meta_extra(self, anime: str, same: float, margin: float,
                            named: dict[str, str], tags: list[str]) -> dict:
        raise NotImplementedError


class CcipBackend(FaceBackend):
    name = "ccip"
    detector_id = FACE_REPO + "/" + FACE_MODEL
    embedder_id = CCIP_REPO + "/" + CCIP_MODEL
    dim = 768
    distance_metric = "ccip_learned"
    max_eps = CCIP_MAX_EPS
    min_samples = CCIP_MIN_SAMPLES

    def detector_revision(self) -> str | None:
        return paths.model_revision(FACE_REPO)

    def embedder_revision(self) -> str | None:
        return paths.model_revision(CCIP_REPO)

    def detect_and_embed(self, img, anime: str, shot_idx: int) -> tuple[list[dict], np.ndarray | None]:
        hits = detect(img)
        if not hits:
            return [], None
        exp = face_expand(anime)
        feats = embed([crop(img, b, exp) for b, _ in hits])
        recs = [{"shot": shot_idx, "box": list(b), "score": round(sc, 4)} for b, sc in hits]
        return recs, feats

    def crop_for_sheet(self, img, rec: dict, anime: str):
        # expand 必传（与嵌入侧同源用 face_expand）：脸部框不外扩会把头发这些身份信息裁掉
        return crop(img, tuple(rec["box"]), face_expand(anime))

    def differences(self, feats: np.ndarray) -> np.ndarray:
        return differences(feats)

    def cross_differences(self, a: np.ndarray, b: np.ndarray) -> np.ndarray:
        return cross_differences(a, b)

    def thresholds(self, anime: str) -> tuple[float, float]:
        return ccip_same(anime), ccip_margin(anime)

    def cluster_threshold_meta(self, anime: str) -> float | None:
        return ccip_same(anime)

    def faces_meta_extra(self, anime: str) -> dict:
        return {"conf": FACE_CONF, "iou": FACE_IOU, "expand": face_expand(anime)}

    def presence_meta_extra(self, anime: str, same: float, margin: float,
                            named: dict[str, str], tags: list[str]) -> dict:
        return {
            "detector": self.detector_id,
            "model_id": self.embedder_id,
            "revision": self.embedder_revision(),
            "expand": face_expand(anime),
            "distance_threshold": same,
            "author_threshold": CCIP_AUTHOR_THRESHOLD,
            "margin": margin,
            # 落盘的分数是 1 − 距离，所以判定阈值也要换算成同一个量纲。
            # 全部落盘的条目都已经过了这道线，这里写下来是为了让加载端不必知道
            # 「ccip 的分数是怎么来的」——量纲跟着文件走。
            "decision_threshold": round(1.0 - same, 6),
            "keep_threshold": round(1.0 - same, 6),
            "clusters": {cid: named[cid] for cid in named},
            "characters": tags,
        }


class ArcFaceBackend(FaceBackend):
    name = "arcface"
    detector_id = ARCFACE_DET_ID
    embedder_id = ARCFACE_MODEL_ID
    dim = ARCFACE_DIM
    distance_metric = "cosine"
    max_eps = ARCFACE_MAX_EPS
    min_samples = ARCFACE_MIN_SAMPLES

    def detector_revision(self) -> str | None:
        return arcface_revision("det_10g.onnx")

    def embedder_revision(self) -> str | None:
        return arcface_revision("w600k_r50.onnx")

    def detect_and_embed(self, img, anime: str, shot_idx: int) -> tuple[list[dict], np.ndarray | None]:
        hits = detect_arcface(img)
        if not hits:
            return [], None
        aligned = []
        valid_hits = []
        for b, sc, kps in hits:
            try:
                aligned.append(align_face(img, kps, ARCFACE_SIZE))
            except ValueError as exc:
                print(
                    f"WARN shot {shot_idx} 跳过退化人脸关键点（box={list(b)}）：{exc}",
                    file=sys.stderr,
                )
                continue
            valid_hits.append((b, sc, kps))
        if not valid_hits:
            return [], None
        feats = embed_arcface(aligned)
        recs = [
            {
                "shot": shot_idx,
                "box": list(b),
                "kps": [[round(float(x), 2), round(float(y), 2)] for x, y in kps],
                "score": round(sc, 4),
            }
            for b, sc, kps in valid_hits
        ]
        return recs, feats

    def crop_for_sheet(self, img, rec: dict, anime: str):
        # 实拍联系表直接展示 5 点仿射对齐后的 112×112 脸（不走动漫 face_expand=1.6）
        if rec.get("kps"):
            try:
                return align_face(img, rec["kps"], ARCFACE_SIZE)
            except ValueError:
                pass
        return crop(img, tuple(rec["box"]), 1.15)

    def differences(self, feats: np.ndarray) -> np.ndarray:
        return cosine_distance_matrix(feats, feats)

    def cross_differences(self, a: np.ndarray, b: np.ndarray) -> np.ndarray:
        return cosine_distance_matrix(a, b)

    def thresholds(self, anime: str) -> tuple[float, float]:
        return arcface_same(anime), arcface_margin(anime)

    def cluster_threshold_meta(self, anime: str) -> float | None:
        # 实拍标定顺序为 detect → cluster → name → vprobe arcface(留一法) → calibration set → presence；
        # cluster 阶段允许尚未标定阈值（写 None），真正归队（presence）时由 thresholds() 硬校验。
        table = paths.conf("visual.arcface_same")
        v = table.get(anime) if isinstance(table, dict) else None
        return float(v) if v is not None else None

    def faces_meta_extra(self, anime: str) -> dict:
        return {"conf": ARCFACE_DET_CONF, "iou": ARCFACE_DET_IOU, "align_size": ARCFACE_SIZE}

    def presence_meta_extra(self, anime: str, same: float, margin: float,
                            named: dict[str, str], tags: list[str]) -> dict:
        return {
            "detector": self.detector_id,
            "model_id": self.embedder_id,
            "revision": self.embedder_revision(),
            "align_size": ARCFACE_SIZE,
            "distance_metric": self.distance_metric,
            "distance_threshold": same,
            "margin": margin,
            "decision_threshold": round(1.0 - same, 6),
            "keep_threshold": round(1.0 - same, 6),
            "clusters": {cid: named[cid] for cid in named},
            "characters": tags,
        }


CCIP_BACKEND = CcipBackend()
ARCFACE_BACKEND = ArcFaceBackend()
BACKENDS: dict[str, FaceBackend] = {
    "ccip": CCIP_BACKEND,
    "arcface": ARCFACE_BACKEND,
}


def get_backend(anime: str) -> FaceBackend:
    """按素材池配置返回人脸后端（`ccip` 或 `arcface`）；`none` / `tagger` 当场报错指引。"""
    prod = vindex.presence_producer(anime)
    if prod in BACKENDS:
        return BACKENDS[prod]
    if prod == "none":
        raise SystemExit(
            f"FAIL 素材池《{anime}》的通道 1 已配置为 none（visual.presence_producer_by_pool.{anime}=none），\n"
            f"     不运行人脸检测/聚类/在场索引；如需人物识别请改配 arcface（实拍）或 ccip（动漫）"
        )
    raise SystemExit(
        f"FAIL 素材池《{anime}》的通道 1 配置为 {prod!r}，不走 pipeline.faces。\n"
        f"     tagger 通道请跑：python -m pipeline.vindex presence {anime} <集号>"
    )


# ---------------------------------------------------------------- ① 检测 + 嵌入


def build_faces(anime: str, key: str, progress=None) -> int:
    backend = get_backend(anime)
    d = shots.load(anime, key)
    from PIL import Image

    recs, feats = [], []
    for s in d["shots"]:
        f = shots.frame_path(anime, key, s["i"])
        if not f.exists():
            raise SystemExit(
                f"FAIL 缺代表帧 {f}，先跑 `python -m pipeline.shots frames {anime} {key}`")
        img = Image.open(f).convert("RGB")
        shot_recs, shot_feats = backend.detect_and_embed(img, anime, s["i"])
        if shot_recs and shot_feats is not None:
            feats.append(shot_feats)
            recs += shot_recs
        if progress:
            progress(s["i"] + 1, len(d["shots"]))

    vec = np.vstack(feats) if feats else np.zeros((0, backend.dim), dtype=np.float32)
    vindex.VINDEX_DIR.mkdir(parents=True, exist_ok=True)
    vindex._atomic_save(vindex.VINDEX_DIR / f"{anime}_{key}.faces.npy", vec)
    vindex._atomic_write(faces_path(anime, key), json.dumps({
        "meta": {
            "kind": "faces", "producer": backend.name, "anime": anime, "episode": key,
            "detector": backend.detector_id,
            "detector_revision": backend.detector_revision(),
            **backend.faces_meta_extra(anime),
            "embedder": backend.embedder_id,
            "embedder_revision": backend.embedder_revision(),
            "dim": int(vec.shape[1]) if vec.size else backend.dim,
            "shots": vindex._shots_fingerprint(d["meta"]),
            "built_at": date.today().isoformat(),
        },
        "faces": recs,
    }, ensure_ascii=False))
    return len(recs)


_UNSET = object()


def _check_embedder_meta(
    meta: dict,
    path: Path,
    backend: FaceBackend,
    cur_rev: str | None,
    *,
    rebuild_cmd: str,
) -> None:
    """硬校验 `.faces.json` / `.clusters.json` 的嵌入模型与权重指纹，防止同维换权重静默混算。"""
    file_emb = meta.get("embedder")
    if file_emb is not None and file_emb != backend.embedder_id:
        raise SystemExit(
            f"FAIL {path.name} 的嵌入模型是 {file_emb}，当前 {backend.name} 期望 {backend.embedder_id}。\n"
            f"     不同嵌入模型的特征空间不可混用，请重跑 `{rebuild_cmd}`"
        )
    file_rev = meta.get("embedder_revision")
    if cur_rev and file_rev and file_rev != cur_rev:
        raise SystemExit(
            f"FAIL {path.name} 的嵌入模型版本是 {file_rev[:22]}，当前本机权重版本是 {cur_rev[:22]}。\n"
            f"     同维度替换权重不会在距离计算时报错，却会静默混算两个嵌入空间。\n"
            f"     请重跑 `{rebuild_cmd}`"
        )


def load_faces(anime: str, key: str, *, expected_revision=_UNSET) -> tuple[list[dict], np.ndarray]:
    backend = get_backend(anime)
    p = faces_path(anime, key)
    if not p.exists():
        raise SystemExit(f"FAIL 没有 {p.name}，先跑 `python -m pipeline.faces detect {anime} {key}`")
    d = json.loads(p.read_text(encoding="utf-8"))
    meta = d["meta"]
    file_prod = meta.get("producer") or "ccip"
    if file_prod != backend.name:
        raise SystemExit(
            f"FAIL {p.name} 是 {file_prod} 建的，当前《{anime}》配置为 {backend.name}。\n"
            f"     不同人脸后端的嵌入空间不可混用，请重跑 `python -m pipeline.faces detect {anime} {key}`")
    cur_rev = backend.embedder_revision() if expected_revision is _UNSET else expected_revision
    _check_embedder_meta(
        meta, p, backend, cur_rev,
        rebuild_cmd=f"python -m pipeline.faces detect {anime} {key}",
    )
    vindex._check_meta_shots(meta, p)
    v = np.load(p.with_suffix(".npy"))
    if v.shape[0] != len(d["faces"]):
        # 多半是重建时在 .npy 与 .json 两步写之间被打断：两份文件都在、成对判据放行，而下标从这一集起整体错位，检索命中会静默指向别的台词 / 镜头
        raise SystemExit(
            f"FAIL {p.with_suffix('.npy').name} 有 {v.shape[0]} 条嵌入，{p.name} 有 {len(d['faces'])} 张脸，对不上。\n"
            f"     多半是重跑时在两步写之间被打断。重跑：`python -m pipeline.faces detect {anime} {key}`")
    if v.ndim != 2 or (v.shape[0] > 0 and v.shape[1] != backend.dim):
        raise SystemExit(
            f"FAIL {p.with_suffix('.npy').name} 的向量形状是 {v.shape}，{backend.name} 期望维度 {backend.dim}。\n"
            f"     不同后端特征不可混用，重跑：`python -m pipeline.faces detect {anime} {key}`")
    return d["faces"], v


def episodes(anime: str) -> list[str]:
    import glob

    return sorted(p.name[len(anime) + 1:-len(".faces.json")]
                  for p in vindex.VINDEX_DIR.glob(f"{glob.escape(anime)}_*.faces.json"))


# ---------------------------------------------------------------- ② 聚类


def cluster(anime: str, sample: int = CLUSTER_SAMPLE, seed: int = 0) -> dict:
    """在采样的脸上聚类，每簇留若干代表脸。

    **聚类只是为了让人看见有哪些角色**，不是最终判定。最终判定在第 ④ 步：
    每张脸按到各簇代表脸的距离归队。这样做的原因是 O(n²)——
    全季两万张脸的距离矩阵是 1.6G，而采样四千张只要 64M。
    """
    from sklearn.cluster import OPTICS

    # 已贴名的簇表不许静默覆盖（2026-08-16 审计 2-5）：name/named_at 是
    # 全项目唯一需要人类劳动的 Phase 0 资产，自然的「补几集 detect → 重新
    # cluster」流程会把它无声清零。要重建就把旧文件挪开保住贴名、聚完再对
    # 照代表脸把名字搬回去——这一步目前没有自动化，不许拿「顺手覆盖」冒充。
    p = clusters_path(anime)
    if p.exists():
        db = json.loads(p.read_text(encoding="utf-8"))
        named = [cid for cid, c in db.get("clusters", {}).items() if c.get("name")]
        if named:
            raise SystemExit(
                f"FAIL {p.name} 里已有 {len(named)} 个贴了名的簇，重跑 cluster 会把"
                f"人工贴名全部抹掉，拒绝覆盖。\n"
                f"     要重建：先把旧文件挪走保住贴名（mv {p} {p}.bak），重跑 cluster，"
                f"再对照新旧簇的代表脸（sheet 联系表）把名字补回去。\n"
                f"     只补几集检测/在场时不必重跑 cluster：detect 只会新增各集的"
                f" faces 索引，presence 归队用的是已贴名簇的代表脸。")

    backend = get_backend(anime)
    cur_rev = backend.embedder_revision()
    keys = episodes(anime)
    if not keys:
        raise SystemExit(f"FAIL 没有《{anime}》的人脸数据，先跑 `faces detect`")

    allv, src = [], []
    for k in keys:
        recs, vec = load_faces(anime, k, expected_revision=cur_rev)
        allv.append(vec)
        src += [(k, i) for i in range(len(recs))]
    allv = np.vstack(allv) if allv else np.zeros((0, backend.dim), dtype=np.float32)
    if len(allv) == 0:
        raise SystemExit(f"FAIL 《{anime}》的人脸数据为空（0 张脸），无法聚类")

    rng = np.random.default_rng(seed)
    idx = (rng.choice(len(allv), sample, replace=False)
           if len(allv) > sample else np.arange(len(allv)))
    idx.sort()
    sub = allv[idx]

    diff = backend.differences(sub)
    labels = OPTICS(max_eps=backend.max_eps, min_samples=backend.min_samples,
                    metric="precomputed").fit_predict(diff)

    clusters = {}
    for lab in sorted(set(labels)):
        if lab < 0:                       # OPTICS 判为噪声，不成簇
            continue
        members = np.nonzero(labels == lab)[0]
        # 代表脸取「到同簇其他脸平均距离最小」的那几张——最典型的，不是最边缘的
        order = members[np.argsort(diff[np.ix_(members, members)].mean(axis=1))]
        protos = order[:PROTOTYPES]
        clusters[str(int(lab))] = {
            "name": None, "n": int(len(members)),
            "protos": [{"episode": src[idx[j]][0], "face": src[idx[j]][1]} for j in protos],
        }

    out = {
        "meta": {
            "kind": "clusters", "producer": backend.name, "anime": anime,
            "embedder": backend.embedder_id,
            "embedder_revision": cur_rev,
            "distance_metric": backend.distance_metric,
            "cluster": "optics", "max_eps": backend.max_eps, "min_samples": backend.min_samples,
            "threshold": backend.cluster_threshold_meta(anime),
            "sample": int(len(idx)), "total_faces": int(len(allv)),
            "episodes": keys, "built_at": date.today().isoformat(),
        },
        "clusters": dict(sorted(clusters.items(),
                                key=lambda kv: -kv[1]["n"])),
    }
    # 贴名库是人工劳动产物（不可重生成），必须原子写
    paths.atomic_write(clusters_path(anime), json.dumps(out, ensure_ascii=False, indent=1))
    return out


def load_clusters(anime: str, *, expected_revision=_UNSET) -> dict:
    p = clusters_path(anime)
    if not p.exists():
        raise SystemExit(f"FAIL 没有 {p.name}，先跑 `python -m pipeline.faces cluster {anime}`")
    db = json.loads(p.read_text(encoding="utf-8"))
    backend = get_backend(anime)
    meta = db.get("meta", {})
    file_prod = meta.get("producer") or "ccip"
    if file_prod != backend.name:
        raise SystemExit(
            f"FAIL {p.name} 是 {file_prod} 聚类的，当前《{anime}》配置为 {backend.name}。\n"
            f"     不同人脸后端的簇表不可混用，请迁移旧贴名后按当前后端重跑 detect 与 cluster")
    cur_rev = backend.embedder_revision() if expected_revision is _UNSET else expected_revision
    _check_embedder_meta(
        meta, p, backend, cur_rev,
        rebuild_cmd=f"python -m pipeline.faces detect {anime} <集号> && python -m pipeline.faces cluster {anime}",
    )
    return db


def proto_vectors(anime: str, cid: str, db: dict | None = None, *, expected_revision=_UNSET) -> np.ndarray:
    # 已知可优化（2026-08-16 审计 2-34，未动）：cache 是函数局部的，build_presence
    # 逐簇调用会重复加载各集 npy（10 簇 × 41 集数百次）。只在有性能实测问题时
    # 再提为模块级缓存——凭感觉改性能不属于本仓库的改动纪律。
    backend = get_backend(anime)
    cur_rev = backend.embedder_revision() if expected_revision is _UNSET else expected_revision
    db = db or load_clusters(anime, expected_revision=cur_rev)
    cache: dict[str, np.ndarray] = {}
    out = []
    for p in db["clusters"][cid]["protos"]:
        if p["episode"] not in cache:
            cache[p["episode"]] = load_faces(anime, p["episode"], expected_revision=cur_rev)[1]
        out.append(cache[p["episode"]][p["face"]])
    return np.stack(out) if out else np.zeros((0, backend.dim), dtype=np.float32)


def _crops(anime: str, cid: str, db: dict, limit: int,
           tmp: Path) -> list[tuple[Path, str]]:
    from PIL import Image

    backend = get_backend(anime)
    tmp.mkdir(parents=True, exist_ok=True)
    cells = []
    for n, p in enumerate(db["clusters"][cid]["protos"][:limit]):
        recs, _ = load_faces(anime, p["episode"])
        r = recs[p["face"]]
        img = Image.open(shots.frame_path(anime, p["episode"], r["shot"])).convert("RGB")
        dest = tmp / f"{anime}-c{cid}-{n:02d}.jpg"
        backend.crop_for_sheet(img, r, anime).save(dest, quality=90)
        cells.append((dest, f'{p["episode"]} 镜{r["shot"]}'))
    return cells


def cluster_sheet(anime: str, cid: str, out_dir: Path | None = None) -> Path:
    """一簇的代表脸拼成一张图，给人细看用。"""
    out_dir = out_dir or vindex.VINDEX_DIR / "probe"
    db = load_clusters(anime)
    cells = _crops(anime, cid, db, PROTOTYPES, out_dir / "crops")
    return sheet.build(cells, out_dir / f"cluster-{anime}-{cid}.jpg",
                       cols=8, cell_w=200, ratio=1.0)


def overview_sheet(anime: str, per: int = 3, out_dir: Path | None = None) -> Path:
    """所有簇拼成**一张**总览图，每簇 `per` 张代表脸。

    **贴名这一步的人工预算是分钟级的，逐簇开图撑不住。** 全季四万来张脸能聚出
    几十个簇（实测 19499 张脸采样 4000 出 64 簇），一簇一张图就是几十次点击；
    而认人只需要扫一眼——总览图上认出哪几簇是要的角色，再对那几簇单独开图细看。

    没贴名的簇不影响任何事：归队只认已贴名的角色，其余的脸就是「没认出来」。
    """
    out_dir = out_dir or vindex.VINDEX_DIR / "probe"
    db = load_clusters(anime)
    cells = []
    for cid, c in db["clusters"].items():
        got = _crops(anime, cid, db, per, out_dir / "crops")
        tag = f'簇{cid} {c["n"]}张' + (f' ={c["name"]}' if c.get("name") else "")
        cells += [(f, tag if i == 0 else "") for i, (f, _) in enumerate(got)]
    return sheet.build(cells, out_dir / f"clusters-{anime}.jpg",
                       cols=per * 6, cell_w=150, ratio=1.0)


def name_cluster(anime: str, cid: str, name: str) -> dict:
    """给一簇贴名。名字必须在角色名表里，写错当场报错。"""
    db = load_clusters(anime)
    if cid not in db["clusters"]:
        raise SystemExit(f"FAIL 没有簇 {cid}，现有：{'、'.join(db['clusters'])}")
    alias = vindex.alias_map(anime)
    if name not in alias:
        raise SystemExit(
            f"FAIL 角色名表里没有「{name}」，先补进 {vindex.CHARACTERS} 的《{anime}》一节")
    db["clusters"][cid]["name"] = alias[name]
    db["clusters"][cid]["named_at"] = date.today().isoformat()
    paths.atomic_write(clusters_path(anime), json.dumps(db, ensure_ascii=False, indent=1))
    return db


# ---------------------------------------------------------------- ④ 落索引


def build_presence(anime: str, progress=None) -> dict[str, int]:
    """把「每张脸属于哪个已贴名的簇」变成「每个镜头里有谁」。

    **判据两条，缺一不可**（依据见 `ccip_margin` 上方的实测表；`arcface` 同构但逐池独立标定）：

    1. 到最近角色的距离 < `same`（`ccip_same` 或 `arcface_same`）——像不像某个已登记角色
    2. 比第二近的角色近至少 `margin`（`ccip_margin` 或 `arcface_margin`）——**像谁**

    到某个角色的距离取到他所有**代表脸**的最小值（不是平均值）：同一个角色在不同集、
    不同角度下差异很大，平均会把「和其中一张几乎一样」这个强证据稀释掉。
    一个角色可能有好几个簇（正脸一簇、侧脸一簇），先按名字合并再算。

    两条都不满足的脸判成**没认出来**，不判成「可能是谁」：整条角色过滤链建在
    「检测到 X 可信」上，把说不准的记成「是 X」是在拆地基；记成「没认出来」
    只是少一个候选，而排片那一侧本来就设计成过滤为空则退回
    （ADR-0003「检测的不对称」）。
    """
    backend = get_backend(anime)
    cur_rev = backend.embedder_revision()
    db = load_clusters(anime, expected_revision=cur_rev)
    named = {cid: c["name"] for cid, c in db["clusters"].items() if c.get("name")}
    if not named:
        raise SystemExit(
            f"FAIL 一个簇都还没贴名。先看图再贴：\n"
            f"     python -m pipeline.faces sheet {anime}\n"
            f"     python -m pipeline.faces name {anime} <簇号> <角色名>")

    # 同一个角色可能有好几个簇（正脸一簇、侧脸一簇），按名字合并代表脸
    protos: dict[str, np.ndarray] = {}
    for cid, tag in named.items():
        v = proto_vectors(anime, cid, db, expected_revision=cur_rev)
        protos[tag] = np.vstack([protos[tag], v]) if tag in protos else v
    tags = sorted(protos)
    same, margin = backend.thresholds(anime)
    # 整池共用同一份 presence 元信息：提到循环外，避免多集循环反复计算 174MB 权重 sha256
    extra_meta = backend.presence_meta_extra(anime, same, margin, named, tags)
    out = {}
    for n, key in enumerate(db["meta"]["episodes"], 1):
        recs, vec = load_faces(anime, key, expected_revision=cur_rev)
        per_shot: dict[int, dict[str, float]] = {}
        ambiguous = 0
        if len(vec):
            # [脸数, 角色数]：每张脸到每个角色全部代表脸的最小距离
            dist = np.stack([backend.cross_differences(vec, protos[t]).min(axis=1)
                             for t in tags], axis=1)
            for r, (hit_tag, sim, is_amb) in zip(recs, assign_faces(dist, tags, same, margin)):
                if is_amb:
                    ambiguous += 1
                    continue
                if hit_tag is None or sim is None:
                    continue
                cur = per_shot.setdefault(r["shot"], {})
                # 存「相似度」= 1 − 距离，只为了让落盘的数与 tagger 通道同向；
                # **对外仍然只有布尔**，见 vindex.Presence
                cur[hit_tag] = max(cur.get(hit_tag, 0.0), sim)
        sh = shots.load(anime, key)["shots"]
        vindex.write_presence(
            anime, key,
            [{"i": s["i"], "char": per_shot.get(s["i"], {})} for s in sh],
            producer=backend.name,
            extra=extra_meta,
            out_dir=vindex.VINDEX_DIR,
        )
        out[key] = {"镜头": len(sh), "认出角色的镜头": sum(1 for s in sh if per_shot.get(s["i"])),
                    "脸": len(recs), "说不准而放弃": ambiguous}
        if progress:
            progress(n, len(db["meta"]["episodes"]))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("detect", help="① 检测人脸 + 算角色嵌入")
    d.add_argument("anime")
    d.add_argument("episode", nargs="+")

    c = sub.add_parser("cluster", help="② 聚类，出簇")
    c.add_argument("anime")
    c.add_argument("--sample", type=int, default=CLUSTER_SAMPLE)

    s = sub.add_parser("sheet", help="出联系表给人贴名")
    s.add_argument("anime")
    s.add_argument("cluster", nargs="?", help="不给就出前 12 大簇")

    n = sub.add_parser("name", help="③ 给一簇贴名")
    n.add_argument("anime")
    n.add_argument("cluster")
    n.add_argument("name")

    p = sub.add_parser("presence", help="④ 落角色在场索引（全季一次）")
    p.add_argument("anime")

    a = ap.parse_args()
    paths.require_data()

    if a.cmd == "detect":
        # 最贵的一步（一集几分钟），逐集报 FAIL 不打断整批（E10）
        bad = 0
        for key in a.episode:
            try:
                n_ = build_faces(a.anime, key)
            except SystemExit as e:
                bad += 1
                print(f"FAIL {key}  {e}", flush=True)
                continue
            print(f"OK {key} {n_} 张脸 → {faces_path(a.anime, key).name}", flush=True)
        if bad:
            print(f"{bad} 集失败")
        return 1 if bad else 0

    if a.cmd == "cluster":
        out = cluster(a.anime, a.sample)
        cs = out["clusters"]
        print(f"OK [{out['meta'].get('producer', 'ccip')}] {out['meta']['total_faces']} 张脸，"
              f"采样 {out['meta']['sample']} 聚出 {len(cs)} 簇")
        for cid, c in list(cs.items())[:20]:
            print(f"   簇 {cid:>3}  {c['n']:5d} 张")
        print(f"\n下一步：python -m pipeline.faces sheet {a.anime}   然后逐簇贴名")
        return 0

    if a.cmd == "sheet":
        if a.cluster:
            db = load_clusters(a.anime)
            print(f"  簇 {a.cluster}（{db['clusters'][a.cluster]['n']} 张）→ "
                  f"{cluster_sheet(a.anime, a.cluster)}")
            return 0
        p = overview_sheet(a.anime)
        print(f"OK 全部簇的总览 → {p}\n"
              f"   认出哪几簇是要的角色就贴名，其余不用管：\n"
              f"   python -m pipeline.faces name {a.anime} <簇号> <角色名>\n"
              f"   某一簇要细看：python -m pipeline.faces sheet {a.anime} <簇号>")
        return 0

    if a.cmd == "name":
        db = name_cluster(a.anime, a.cluster, a.name)
        done = [f"{cid}={c['name']}" for cid, c in db["clusters"].items() if c.get("name")]
        print(f"OK 已贴名 {len(done)} 簇：{'、'.join(done)}")
        if db.get("meta", {}).get("producer") == "arcface":
            print(f"   贴完后跑留一法标定：python -m pipeline.vprobe arcface {a.anime}")
        return 0

    got = build_presence(a.anime)
    n_shot = sum(v["镜头"] for v in got.values())
    n_hit = sum(v["认出角色的镜头"] for v in got.values())
    n_face = sum(v["脸"] for v in got.values())
    n_amb = sum(v["说不准而放弃"] for v in got.values())
    ratio = (n_hit / n_shot) if n_shot else 0.0
    print(f"OK {len(got)} 集 / {n_shot} 个镜头，其中 {n_hit} 个认出了角色（{ratio:.0%}）")
    print(f"   {n_face} 张脸，{n_amb} 张同时落进多个角色的半径而放弃"
          f"（侧脸/背影/糊帧，判成没认出来而不是认错）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
