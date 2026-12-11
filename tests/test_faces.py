"""人脸检测的框运算与裁剪几何。

这里全是坐标算术，而坐标算错**不会报错**：偏了的框裁出来仍然是一张「像脸」的图，
送进 CCIP 仍然得到一个向量，仍然能算距离、仍然能归队。
症状要到「角色过滤偶尔选错镜头」才显形，那时已经查不动了。

不测模型本身（那要下 1.9 亿参数的权重），只测夹在模型两头的这些纯函数。
"""

import json

import numpy as np
import pytest

from pipeline import faces


class TestXywh2xyxy:
    def test_中心宽高转左上右下(self):
        out = faces._xywh2xyxy(np.array([[10.0, 20.0, 4.0, 6.0]]))
        assert out.tolist() == [[8.0, 17.0, 12.0, 23.0]]

    def test_不改原数组(self):
        # 原地改会污染调用方后面还要用的 scores 切片
        x = np.array([[10.0, 20.0, 4.0, 6.0]])
        faces._xywh2xyxy(x)
        assert x.tolist() == [[10.0, 20.0, 4.0, 6.0]]

    def test_批量(self):
        out = faces._xywh2xyxy(np.array([[10.0, 10.0, 2.0, 2.0], [50.0, 50.0, 10.0, 10.0]]))
        assert out.tolist() == [[9.0, 9.0, 11.0, 11.0], [45.0, 45.0, 55.0, 55.0]]


class TestNms:
    def test_重叠的框只留分高的(self):
        boxes = np.array([[0.0, 0.0, 10.0, 10.0], [1.0, 1.0, 11.0, 11.0]])
        keep = faces._nms(boxes, np.array([0.9, 0.8]), 0.5)
        assert keep == [0]

    def test_不重叠的框都留(self):
        boxes = np.array([[0.0, 0.0, 10.0, 10.0], [100.0, 100.0, 110.0, 110.0]])
        keep = faces._nms(boxes, np.array([0.5, 0.9]), 0.5)
        assert sorted(keep) == [0, 1]

    def test_按分数降序返回(self):
        boxes = np.array([[0.0, 0.0, 10.0, 10.0], [100.0, 100.0, 110.0, 110.0]])
        assert faces._nms(boxes, np.array([0.5, 0.9]), 0.5) == [1, 0]

    def test_同一场戏里两个人不该被并掉(self):
        # 正反打里两张脸常常挨得很近。阈值调过头会把其中一个人整段抹掉，
        # 而抹掉之后「这个镜头里没有他」看起来完全正常。
        boxes = np.array([[0.0, 0.0, 20.0, 20.0], [18.0, 0.0, 38.0, 20.0]])
        keep = faces._nms(boxes, np.array([0.9, 0.85]), faces.FACE_IOU)
        assert sorted(keep) == [0, 1]

    def test_单个框(self):
        assert faces._nms(np.array([[0.0, 0.0, 5.0, 5.0]]), np.array([0.9]), 0.5) == [0]


class TestCrop:
    def img(self, w=400, h=300):
        from PIL import Image
        return Image.new("RGB", (w, h), (128, 128, 128))

    def test_裁的是正方形(self):
        # CCIP 会把图直缩到 384×384，喂非正方形进去等于把脸拉变形
        out = faces.crop(self.img(), (100, 100, 140, 160), expand=1.0)
        assert out.width == out.height

    def test_边长按长边算(self):
        # 框是 40×60，长边 60，expand=1.0 → 60×60
        out = faces.crop(self.img(), (100, 100, 140, 160), expand=1.0)
        assert (out.width, out.height) == (60, 60)

    def test_扩边把头发包进来(self):
        # 动漫角色的身份信息大半在头发上，而检测框只框脸
        out = faces.crop(self.img(), (100, 100, 140, 160), expand=2.0)
        assert (out.width, out.height) == (120, 120)

    def test_中心不变(self):
        # 扩边必须以框中心为心。偏心裁会系统性地切掉一侧的头发，
        # 而切掉之后仍然是一张脸，仍然算得出向量。
        #
        # 判据是**在原图框中心打一个白点，看它落在裁片的正中**——
        # 只比裁片尺寸是证伪不了偏心的（偏了尺寸照样对）。
        im = self.img()
        box = (100, 100, 140, 160)
        im.putpixel(((box[0] + box[2]) // 2, (box[1] + box[3]) // 2), (255, 255, 255))
        for expand in (1.0, 2.0, 1.6):
            out = faces.crop(im, box, expand)
            assert out.getpixel((out.width // 2, out.height // 2)) == (255, 255, 255), expand

    def test_越界时补黑而不是挪位置(self):
        # 贴边的脸扩边会出界。PIL 用黑色补，尺寸仍然对——
        # 若改成夹住边界，裁出来的框会偏心，脸就不在中间了。
        out = faces.crop(self.img(), (0, 0, 40, 40), expand=2.0)
        assert (out.width, out.height) == (80, 80)


class TestCropsWiring:
    """簇联系表抽脸的接线测试（2026-09-16 审计 R1）：_crops 曾漏传 crop 的
    必选参数 expand，一跑 cluster_sheet 就是裸 TypeError——函数级测试全绿、
    整条通路零覆盖。测的是接线，不是 crop 本身。变异：删掉 expand 实参 → TypeError 红。"""

    def test_crops走通(self, tmp_path, monkeypatch):
        from PIL import Image
        monkeypatch.setattr(faces.paths, "CONFIG", tmp_path)
        monkeypatch.setattr(faces.paths, "_CONF", None)
        (tmp_path / "project.json").write_text(json.dumps(
            {"visual": {"face_expand": {"X": 1.6}}}), encoding="utf-8")
        frame = tmp_path / "frame.png"
        Image.new("RGB", (100, 100), (128, 64, 200)).save(frame)
        monkeypatch.setattr(faces, "load_faces",
                            lambda a, ep: ([{"shot": 0, "box": [10, 10, 30, 30]}], None))
        monkeypatch.setattr(faces.shots, "frame_path", lambda a, ep, s: frame)
        db = {"clusters": {"3": {"protos": [{"episode": "S01E01", "face": 0}]}}}
        cells = faces._crops("X", "3", db, 1, tmp_path / "out")
        assert len(cells) == 1 and cells[0][0].exists()


class TestConstants:
    """ccip 三值按番分键（2026-09-05 审计 P1-1）；结构关系与具体数值解耦，
    用临时配置注入，不读本机真实 project.json（clone 下来就能跑）。"""

    @pytest.fixture
    def conf(self, tmp_path, monkeypatch):
        monkeypatch.setattr(faces.paths, "CONFIG", tmp_path)
        monkeypatch.setattr(faces.paths, "_CONF", None)
        (tmp_path / "project.json").write_text(json.dumps({"visual": {
            "ccip_same": {"X": 0.05}, "ccip_margin": {"X": 0.02},
            "face_expand": {"X": 1.6}}}), encoding="utf-8")

    def test_领先量小于同人上界(self, conf):
        # 反了的话没有任何一张脸能同时满足两条判据，索引会安安静静地全空
        assert faces.ccip_margin("X") < faces.ccip_same("X")

    def test_同人上界比作者的跨番值严(self, conf):
        # 作者的 0.1785 是跨多部番标的。同一部番里角色是同一个人设计的，
        # 距离整体压缩，照搬会把八幡、海老名、路人一起判成阳乃——实测过。
        assert faces.ccip_same("X") < faces.CCIP_AUTHOR_THRESHOLD

    def test_缺这部番就当场失败(self, conf):
        # 不许静默沿用别番的数——那是「抄默认值」的换皮
        with pytest.raises(SystemExit):
            faces.ccip_same("没标定的番")

    def test_旧的单标量配置拒绝沿用(self, conf, tmp_path):
        (tmp_path / "project.json").write_text(
            json.dumps({"visual": {"ccip_same": 0.05}}), encoding="utf-8")
        faces.paths._CONF = None
        with pytest.raises(SystemExit):
            faces.ccip_same("X")

    def test_归一化用的是_CLIP_的均值方差(self):
        # 抄成 ImageNet 的不会报错，只会让所有距离一起漂，
        # 而阈值是按作者那套标定的，漂了就全不准
        assert faces.CCIP_MEAN[0] == pytest.approx(0.48145466)
        assert faces.CCIP_STD[0] == pytest.approx(0.26862954)


class TestClusterGuard:
    """重跑 cluster 不许静默覆盖人工贴名（2026-08-16 审计 2-5）。

    name/named_at 是全项目唯一需要人类劳动的 Phase 0 资产；自然的
    「补几集 detect → 重新 cluster」流程此前会把它无声清零，且 detect/
    cluster 的 npy 产物不失效、没有任何警告。
    """

    def _named(self, tmp_path):
        import json as _json
        p = tmp_path / "春物.clusters.json"
        p.write_text(_json.dumps({"meta": {}, "clusters": {
            "3": {"name": "yukinoshita_yukino", "n": 10, "protos": []},
            "7": {"name": None, "n": 4, "protos": []}}}, ensure_ascii=False),
            encoding="utf-8")
        return p

    def test_有贴名就拒绝覆盖(self, tmp_path, monkeypatch):
        monkeypatch.setattr(faces, "clusters_path", lambda anime: self._named(tmp_path))
        with pytest.raises(SystemExit, match="贴了名"):
            faces.cluster("春物")

    def test_全没贴名不拦(self, tmp_path, monkeypatch):
        # 反向护栏：拦的是「会抹掉人工劳动的覆盖」，不是 cluster 本身——
        # 没贴名的旧文件照常重建（走到「没有 faces 数据」的下一步报错）
        import json as _json
        p = tmp_path / "春物.clusters.json"
        p.write_text(_json.dumps({"meta": {}, "clusters": {}}, ensure_ascii=False),
                     encoding="utf-8")
        monkeypatch.setattr(faces, "clusters_path", lambda anime: p)
        monkeypatch.setattr(faces, "episodes", lambda anime: [])
        with pytest.raises(SystemExit, match="人脸数据"):
            faces.cluster("春物")


class TestCcipFromConfig:
    """CCIP 三值从 config 按番读取（2026-08-16 审计 2-16 迁移；2026-09-05 起按番分键）。

    按番分键前是全局标量——给新番标定就覆盖旧番口径，与 shots.threshold 的
    「换番即崩」同源（审计 P1-1）。这里只验证接线：注入临时配置，按番读出对应的值。
    """

    def test_三个标定值按番从config读(self, tmp_path, monkeypatch):
        monkeypatch.setattr(faces.paths, "CONFIG", tmp_path)
        monkeypatch.setattr(faces.paths, "_CONF", None)
        (tmp_path / "project.json").write_text(json.dumps({"visual": {
            "ccip_same": {"春物": 0.05, "某番": 0.07},
            "ccip_margin": {"春物": 0.02},
            "face_expand": {"春物": 1.6}}}), encoding="utf-8")
        assert faces.ccip_same("春物") == 0.05
        assert faces.ccip_same("某番") == 0.07
        assert faces.ccip_margin("春物") == 0.02
        assert faces.face_expand("春物") == 1.6

    def test_config真的声明了这三个键(self):
        ex_cfg = json.loads((faces.paths.CONFIG / "project.example.json").read_text(encoding="utf-8"))
        for k in ("ccip_same", "ccip_margin", "face_expand"):
            assert isinstance(ex_cfg["visual"][k], dict), k
        local = faces.paths.CONFIG / "project.json"
        if local.exists():
            cfg = json.loads(local.read_text(encoding="utf-8"))
            for k in ("ccip_same", "ccip_margin", "face_expand"):
                assert isinstance(cfg["visual"][k], dict), k


class TestEvalRemoved:
    """faces 的元数据解析不再用 eval、也没有死导入（二次审计 §6-2）。

    旧代码 `eval(meta["names"])` 的产物从未被使用，修复时连调用一起删了，
    却留下了未用的 `import ast` 和一条描述「literal_eval 而不是 eval」的
    注释——注释说的是不存在的代码。
    """

    def test_没有eval调用也没有死导入(self):
        import re as _re
        from pathlib import Path as _Path
        src = _Path(faces.__file__).read_text(encoding="utf-8")
        assert not _re.search(r"(?<![_\w])eval\(", src)   # 不对下载来的元数据求值
        assert "import ast" not in src                      # 死导入不回流


def test_load_faces_嵌入与人脸条数对不上当场失败(tmp_path, monkeypatch):
    """detect 重跑时在 .npy 与 .json 两步写之间被打断：嵌入与人脸记录下标错位，
    聚类 / 在场判定静默算到别的脸上。变异：去掉 load_faces 的条数核对 → 本条红。"""
    monkeypatch.setattr(faces.vindex, "VINDEX_DIR", tmp_path)
    monkeypatch.setattr(faces.vindex, "_check_meta_shots", lambda m, p: None)
    p = faces.faces_path("番", "S01E01")
    p.write_text(json.dumps({"meta": {}, "faces": [{"shot": 0}]}), encoding="utf-8")
    np.save(p.with_suffix(".npy"), np.zeros((3, 768), dtype=np.float32))
    with pytest.raises(SystemExit, match="对不上"):
        faces.load_faces("番", "S01E01")
    np.save(p.with_suffix(".npy"), np.zeros((1, 768), dtype=np.float32))
    recs, v = faces.load_faces("番", "S01E01")
    assert len(recs) == 1 and v.shape == (1, 768)


class TestArcFaceGeometryAndAlignment:
    """M3：ArcFace 5 点关键点相似变换与 112×112 仿射对齐纯函数几何验证（零模型）。"""

    def test_相似变换精确还原旋转缩放平移(self):
        theta = np.deg2rad(25.0)
        rot = np.array([[np.cos(theta), -np.sin(theta)], [np.sin(theta), np.cos(theta)]], dtype=np.float64)
        src = (faces.ARCFACE_DST.astype(np.float64) @ rot.T) * 1.8 + np.array([140.0, 90.0])
        m = faces.estimate_similarity_transform(src, faces.ARCFACE_DST)
        assert m.shape == (2, 3)
        pred = (m[:, :2] @ src.T).T + m[:, 2]
        assert np.max(np.abs(pred - faces.ARCFACE_DST)) < 1e-5
        # 相似变换无剪切：两列正交且模长相等
        c0, c1 = m[:, 0], m[:, 1]
        assert abs(float(c0 @ c1)) < 1e-10
        assert abs(float(np.linalg.norm(c0) - np.linalg.norm(c1))) < 1e-10
        assert float(np.linalg.det(m[:, :2])) > 0

    def test_5点仿射对齐把原图关键点落回标准模板像素(self):
        from PIL import Image

        theta = np.deg2rad(-18.0)
        rot = np.array([[np.cos(theta), -np.sin(theta)], [np.sin(theta), np.cos(theta)]], dtype=np.float64)
        src = (faces.ARCFACE_DST.astype(np.float64) @ rot.T) * 1.5 + np.array([120.0, 80.0])
        arr = np.zeros((360, 360, 3), dtype=np.uint8)
        for x, y in src:
            ix, iy = int(round(x)), int(round(y))
            arr[iy - 1 : iy + 2, ix - 1 : ix + 2, :] = 255
        out = faces.align_face(Image.fromarray(arr), src, size=faces.ARCFACE_SIZE)
        assert out.size == (112, 112)
        gray = np.asarray(out, dtype=np.float64).mean(axis=2)
        for dx, dy in faces.ARCFACE_DST:
            x0, y0 = int(round(float(dx))), int(round(float(dy)))
            patch = gray[y0 - 3 : y0 + 4, x0 - 3 : x0 + 4]
            assert patch.sum() > 0, f"目标关键点 ({dx}, {dy}) 处未落入像素"
            yy, xx = np.mgrid[y0 - 3 : y0 + 4, x0 - 3 : x0 + 4]
            cx = float((patch * xx).sum() / patch.sum())
            cy = float((patch * yy).sum() / patch.sum())
            assert np.hypot(cx - float(dx), cy - float(dy)) < 1.0

    def test_退化关键点与非法形状直接报错(self):
        with pytest.raises(ValueError, match="形状"):
            faces.estimate_similarity_transform(np.zeros((4, 2)), faces.ARCFACE_DST)
        with pytest.raises(ValueError, match="方差"):
            faces.estimate_similarity_transform(np.ones((5, 2)) * 50.0, faces.ARCFACE_DST)
        bad = faces.ARCFACE_DST.copy()
        bad[0, 0] = np.nan
        with pytest.raises(ValueError, match="NaN"):
            faces.estimate_similarity_transform(bad, faces.ARCFACE_DST)

    def test_SCRFD多尺度解码与NMS还原原图坐标(self):
        # 构造 640×640 的 3 尺度 (8,16,32) 输出，仅在 stride=32 的 (5, 4) 锚点放一张高置信度脸
        outputs: list[np.ndarray] = []
        shapes = [(80 * 80 * 2), (40 * 40 * 2), (20 * 20 * 2)]
        scores = [np.zeros((n, 1), dtype=np.float32) for n in shapes]
        bboxes = [np.zeros((n, 4), dtype=np.float32) for n in shapes]
        kps = [np.zeros((n, 10), dtype=np.float32) for n in shapes]

        # stride=32 网格 (y=4, x=5) 对应中心 (160, 128)，num_anchors=2 下索引 (4*20 + 5)*2 = 170
        idx = (4 * 20 + 5) * 2
        scores[2][idx, 0] = 0.92
        bboxes[2][idx] = [1.0, 1.5, 2.0, 2.5]  # *32 => x1=128, y1=80, x2=224, y2=208
        kps[2][idx] = [-0.5, -0.5, 0.5, -0.5, 0.0, 0.0, -0.4, 0.6, 0.4, 0.6]
        # 同一位置第二个锚点略低分，应被 NMS 合并
        scores[2][idx + 1, 0] = 0.70
        bboxes[2][idx + 1] = [1.0, 1.5, 2.0, 2.5]
        kps[2][idx + 1] = kps[2][idx]

        outputs = scores + bboxes + kps
        hits = faces._scrfd_decode(outputs, (640, 640), det_scale=0.5, orig_size=(1280, 720))
        assert len(hits) == 1
        box, sc, lm = hits[0]
        assert box == (256, 160, 448, 416)
        assert sc == pytest.approx(0.92, abs=1e-5)
        assert lm.shape == (5, 2)
        # 鼻尖 (0, 0) 偏移应正好落回 (160 / 0.5, 128 / 0.5) = (320, 256)
        assert lm[2].tolist() == pytest.approx([320.0, 256.0], abs=1e-3)


class TestArcFaceDistanceAndAssignment:
    """M3：余弦距离归队、margin 裁决、缺键硬失败与不碰动漫 face_expand。"""

    def test_余弦距离矩阵尺度不变且范围准确(self):
        a = np.array([[3.0, 0.0], [0.0, 2.0], [-1.0, 0.0]], dtype=np.float32)
        b = np.array([[5.0, 0.0], [0.0, 4.0]], dtype=np.float32)
        d = faces.cosine_distance_matrix(a, b)
        assert d.shape == (3, 2)
        assert d[0, 0] == pytest.approx(0.0, abs=1e-6)
        assert d[0, 1] == pytest.approx(1.0, abs=1e-6)
        assert d[1, 1] == pytest.approx(0.0, abs=1e-6)
        assert d[2, 0] == pytest.approx(2.0, abs=1e-6)

        # 全零向量不产 NaN
        z = np.zeros((1, 2), dtype=np.float32)
        dz = faces.cosine_distance_matrix(z, b)
        assert np.all(np.isfinite(dz))

        with pytest.raises(ValueError, match="维度"):
            faces.cosine_distance_matrix(np.ones((1, 512), dtype=np.float32),
                                         np.ones((1, 768), dtype=np.float32))

    def test_归队与margin边界裁决(self):
        # 4 张脸面对两个角色 [A, B]，阈值 same=0.45, margin=0.125（二进制精确边界）
        dist = np.array([
            [0.20, 0.55],    # 明确命中 A（0.20 < 0.45，领先 0.35 >= 0.125）
            [0.30, 0.40],    # 落入模糊带（0.30 < 0.45，但领先 0.10 < 0.125 → 模糊放弃）
            [0.45, 0.90],    # 恰好等于 same（非严格小于 → 未知，非模糊）
            [0.375, 0.25],   # 明确命中 B（0.25 < 0.45，领先 0.125 == margin 边界放行）
        ], dtype=np.float64)
        out = faces.assign_faces(dist, ["A", "B"], same=0.45, margin=0.125)
        assert out == [
            ("A", 0.8, False),
            (None, None, True),
            (None, None, False),
            ("B", 0.75, False),
        ]

    def test_arcface阈值缺键硬失败且拒绝跨池抄数与全局标量(self, tmp_path, monkeypatch):
        monkeypatch.setattr(faces.paths, "CONFIG", tmp_path)
        monkeypatch.setattr(faces.paths, "_CONF", None)
        (tmp_path / "project.json").write_text(json.dumps({
            "visual": {
                "arcface_same": {"奥本海默": 0.48},
                "arcface_margin": {"奥本海默": 0.12},
            }
        }), encoding="utf-8")
        assert faces.arcface_same("奥本海默") == 0.48
        assert faces.arcface_margin("奥本海默") == 0.12

        # 换一部电影没有键 → 当场硬失败，绝不抄别片阈值
        with pytest.raises(SystemExit, match="visual.arcface_same"):
            faces.arcface_same("星际穿越")
        with pytest.raises(SystemExit, match="visual.arcface_margin"):
            faces.arcface_margin("星际穿越")

        # 全局标量也拒绝
        (tmp_path / "project.json").write_text(json.dumps({
            "visual": {"arcface_same": 0.48, "arcface_margin": 0.12}
        }), encoding="utf-8")
        faces.paths._CONF = None
        with pytest.raises(SystemExit):
            faces.arcface_same("奥本海默")

    def test_arcface端到端聚类与presence写盘不碰face_expand且缺阈值硬失败(self, tmp_path, monkeypatch):
        monkeypatch.setattr(faces.paths, "CONFIG", tmp_path)
        monkeypatch.setattr(faces.paths, "_CONF", None)
        monkeypatch.setattr(faces.vindex, "VINDEX_DIR", tmp_path / "vindex")
        monkeypatch.setattr(faces.vindex, "_check_meta_shots", lambda m, p: None)
        fp = {"detector": "transnetv2", "scene_threshold": 0.5, "min_shot": 0.5, "duration": 60.0}
        shot_doc = {
            "meta": fp,
            "shots": [{"i": 0, "start": 0.0, "end": 10.0}, {"i": 1, "start": 10.0, "end": 20.0}],
        }
        monkeypatch.setattr(faces.shots, "load", lambda a, k, **kw: shot_doc)
        # 故意把 face_expand 设成爆炸函数：证明 arcface 全程绝不碰动漫 face_expand
        monkeypatch.setattr(faces, "face_expand", lambda a: pytest.fail("arcface 不得调用动漫 face_expand"))

        # 1. 配置为 arcface，但尚未标定 arcface_same/margin
        (tmp_path / "project.json").write_text(json.dumps({
            "visual": {"presence_producer_by_pool": {"奥本海默": "arcface"}}
        }), encoding="utf-8")
        assert faces.get_backend("奥本海默").name == "arcface"

        # 写入真实 512 维单位向量（两个正交演员，各 6 张脸 → OPTICS 稳定聚出 2 簇）
        vdir = tmp_path / "vindex"
        vdir.mkdir()
        rng = np.random.default_rng(7)
        base_a = np.zeros(512, dtype=np.float32); base_a[0] = 1.0
        base_b = np.zeros(512, dtype=np.float32); base_b[1] = 1.0
        vecs = faces.l2_normalize(np.vstack([
            base_a + rng.normal(0, 0.02, (6, 512)),
            base_b + rng.normal(0, 0.02, (6, 512)),
        ]))
        recs = (
            [{"shot": 0, "box": [10, 10, 80, 80], "kps": faces.ARCFACE_DST.tolist(), "score": 0.95} for _ in range(6)]
            + [{"shot": 1, "box": [20, 20, 90, 90], "kps": faces.ARCFACE_DST.tolist(), "score": 0.93} for _ in range(6)]
        )
        np.save(vdir / "奥本海默_S01E01.faces.npy", vecs)
        (vdir / "奥本海默_S01E01.faces.json").write_text(json.dumps({
            "meta": {"kind": "faces", "producer": "arcface", "anime": "奥本海默",
                     "episode": "S01E01", "dim": 512, "shots": fp},
            "faces": recs,
        }, ensure_ascii=False), encoding="utf-8")

        # 2. cluster 可在标定阈值之前跑通（用于先人工贴名再跑留一法）
        cdb = faces.cluster("奥本海默", sample=100, seed=0)
        assert cdb["meta"]["producer"] == "arcface"
        assert cdb["meta"]["distance_metric"] == "cosine"
        assert cdb["meta"]["threshold"] is None
        assert len(cdb["clusters"]) == 2

        # 贴名两个演员
        cids = sorted(cdb["clusters"])
        cdb["clusters"][cids[0]]["name"] = "oppenheimer"
        cdb["clusters"][cids[1]]["name"] = "strauss"
        faces.clusters_path("奥本海默").write_text(json.dumps(cdb, ensure_ascii=False), encoding="utf-8")

        # 3. 缺少 arcface_same 时 build_presence 必须当场硬失败
        with pytest.raises(SystemExit, match="visual.arcface_same"):
            faces.build_presence("奥本海默")

        # 4. 补齐标定阈值后，build_presence 写出完整 arcface presence.json
        (tmp_path / "project.json").write_text(json.dumps({
            "visual": {
                "presence_producer_by_pool": {"奥本海默": "arcface"},
                "arcface_same": {"奥本海默": 0.45},
                "arcface_margin": {"奥本海默": 0.15},
            }
        }), encoding="utf-8")
        faces.paths._CONF = None
        summary = faces.build_presence("奥本海默")
        assert summary["S01E01"]["认出角色的镜头"] == 2

        pdoc = json.loads((vdir / "奥本海默_S01E01.presence.json").read_text(encoding="utf-8"))
        assert pdoc["meta"]["producer"] == "arcface"
        assert pdoc["meta"]["model_id"] == faces.ARCFACE_MODEL_ID
        assert pdoc["meta"]["decision_threshold"] == pytest.approx(0.55)
        assert pdoc["meta"]["distance_metric"] == "cosine"
        assert "expand" not in pdoc["meta"]
        assert "revision" in pdoc["meta"]
        assert set(pdoc["shots"][0]["char"]) | set(pdoc["shots"][1]["char"]) == {"oppenheimer", "strauss"}

    def test_跨后端faces与clusters拒绝混用且none拒绝进faces(self, tmp_path, monkeypatch):
        monkeypatch.setattr(faces.paths, "CONFIG", tmp_path)
        monkeypatch.setattr(faces.paths, "_CONF", None)
        monkeypatch.setattr(faces.vindex, "VINDEX_DIR", tmp_path)
        monkeypatch.setattr(faces.vindex, "_check_meta_shots", lambda m, p: None)

        (tmp_path / "project.json").write_text(json.dumps({
            "visual": {"presence_producer_by_pool": {"纪录片": "none", "电影": "arcface"}}
        }), encoding="utf-8")

        with pytest.raises(SystemExit, match="none"):
            faces.get_backend("纪录片")

        # 盘上是 ccip 的 faces.json，池切到 arcface 后必须硬拒
        p = faces.faces_path("电影", "S01E01")
        p.write_text(json.dumps({"meta": {"producer": "ccip"}, "faces": [{"shot": 0}]}), encoding="utf-8")
        np.save(p.with_suffix(".npy"), np.zeros((1, 768), dtype=np.float32))
        with pytest.raises(SystemExit, match="不可混用"):
            faces.load_faces("电影", "S01E01")

        # 盘上是 ccip 的 clusters.json，池切到 arcface 后必须硬拒
        faces.clusters_path("电影").write_text(
            json.dumps({"meta": {"producer": "ccip"}, "clusters": {}}), encoding="utf-8"
        )
        with pytest.raises(SystemExit, match="不可混用"):
            faces.load_clusters("电影")

    def test_退化关键点单脸跳过不中断整集(self, monkeypatch, capsys):
        from PIL import Image

        # detect_and_embed 遇到 1 张全共点退化脸 + 1 张正常脸：跳过坏脸、保留好脸并打印 WARN
        img = Image.new("RGB", (160, 160), (120, 130, 140))
        bad_kps = np.ones((5, 2), dtype=np.float32) * 50.0
        good_kps = faces.ARCFACE_DST.copy()
        monkeypatch.setattr(faces, "detect_arcface", lambda im: [
            ((10, 10, 80, 80), 0.91, bad_kps),
            ((20, 20, 130, 130), 0.96, good_kps),
        ])
        seen_n: list[int] = []
        monkeypatch.setattr(faces, "embed_arcface", lambda crops: (
            seen_n.append(len(crops)) or np.ones((len(crops), faces.ARCFACE_DIM), dtype=np.float32)
        ))
        recs, feats = faces.ArcFaceBackend().detect_and_embed(img, "奥本海默", shot_idx=7)
        assert seen_n == [1] and len(recs) == 1 and feats.shape == (1, faces.ARCFACE_DIM)
        assert recs[0]["box"] == [20, 20, 130, 130]
        assert "WARN shot 7 跳过退化人脸关键点" in capsys.readouterr().err

    def test_静态batch1会话多人同框逐张推理不崩(self, monkeypatch):
        from PIL import Image

        class _FakeInp:
            name = "input.1"
            shape = [1, 3, 112, 112]

        class _StaticBatch1Sess:
            def __init__(self):
                self.calls = 0

            def get_inputs(self):
                return [_FakeInp()]

            def run(self, _out, feed):
                x = feed["input.1"]
                assert x.shape == (1, 3, 112, 112)
                self.calls += 1
                v = np.zeros((1, faces.ARCFACE_DIM), dtype=np.float32)
                v[0, self.calls] = 3.0
                return [v]

        fake_sess = _StaticBatch1Sess()
        monkeypatch.setattr(faces, "_arcface_session", lambda hf, loc: fake_sess)
        embs = faces.embed_arcface([
            Image.new("RGB", (112, 112), (10, 20, 30)),
            Image.new("RGB", (112, 112), (40, 50, 60)),
        ])
        assert fake_sess.calls == 2 and embs.shape == (2, faces.ARCFACE_DIM)
        assert np.allclose(np.linalg.norm(embs, axis=1), 1.0, atol=1e-5)

    def test_本地平铺ONNX指纹随文件内容变化且load_presence拒载旧产物(self, tmp_path, monkeypatch):
        from pipeline import vindex

        model_dir = tmp_path / "models" / "insightface" / "buffalo_l"
        model_dir.mkdir(parents=True)
        wfile = model_dir / "w600k_r50.onnx"
        wfile.write_bytes(b"arcface-weights-v1")
        monkeypatch.setattr(faces.paths, "MODELS", tmp_path / "models")
        monkeypatch.setattr(faces.paths, "CONFIG", tmp_path / "cfg")
        monkeypatch.setattr(faces.paths, "_CONF", None)
        (tmp_path / "cfg").mkdir()
        (tmp_path / "cfg" / "project.json").write_text(json.dumps({
            "visual": {"presence_producer_by_pool": {"奥本海默": "arcface"}}
        }), encoding="utf-8")

        rev1 = faces.arcface_revision()
        assert rev1 is not None and rev1.startswith("local:")

        fp = {"detector": "transnetv2", "scene_threshold": 0.5, "min_shot": 0.5, "duration": 10.0}
        monkeypatch.setattr(vindex, "alias_map", lambda a: {"奥本海默": "opp"})
        monkeypatch.setattr(vindex.shots, "load", lambda a, k, **kw: {
            "meta": fp, "shots": [{"i": 0, "start": 0.0, "end": 10.0}],
        })
        vdir = tmp_path / "vindex"
        vdir.mkdir()
        (vdir / "奥本海默_S01E01.presence.json").write_text(json.dumps({
            "meta": {
                "kind": "presence", "producer": "arcface", "anime": "奥本海默",
                "episode": "S01E01", "model_id": faces.ARCFACE_MODEL_ID, "revision": rev1,
                "decision_threshold": 0.55, "keep_threshold": 0.55, "shots": fp,
            },
            "shots": [{"i": 0, "char": {"opp": 0.80}}],
        }), encoding="utf-8")
        assert vindex.load_presence("奥本海默", out_dir=vdir).producer == "arcface"

        # 替换同路径权重内容 → 指纹变化，load_presence / load_faces / load_clusters / build_presence 全部硬拒
        wfile.write_bytes(b"arcface-weights-v2-different-backbone")
        rev2 = faces.arcface_revision()
        assert rev2 != rev1 and rev2.startswith("local:")
        with pytest.raises(SystemExit, match="模型版本"):
            vindex.load_presence("奥本海默", out_dir=vdir)

        # 同时拦截 faces / clusters 增量流程跨权重混算（防 build_presence 洗白新指纹）
        monkeypatch.setattr(vindex, "VINDEX_DIR", vdir)
        monkeypatch.setattr(vindex, "_check_meta_shots", lambda m, p, **kw: None)
        (tmp_path / "cfg" / "project.json").write_text(json.dumps({
            "visual": {
                "presence_producer_by_pool": {"奥本海默": "arcface"},
                "arcface_same": {"奥本海默": 0.45},
                "arcface_margin": {"奥本海默": 0.12},
            }
        }), encoding="utf-8")
        faces.paths._CONF = None
        np.save(vdir / "奥本海默_S01E01.faces.npy", np.eye(1, 512, dtype=np.float32))
        (vdir / "奥本海默_S01E01.faces.json").write_text(json.dumps({
            "meta": {
                "kind": "faces", "producer": "arcface", "anime": "奥本海默", "episode": "S01E01",
                "embedder": faces.ARCFACE_MODEL_ID, "embedder_revision": rev1, "dim": 512, "shots": fp,
            },
            "faces": [{"shot": 0, "box": [0, 0, 10, 10], "score": 0.9}],
        }), encoding="utf-8")
        (vdir / "奥本海默.clusters.json").write_text(json.dumps({
            "meta": {
                "kind": "clusters", "producer": "arcface", "anime": "奥本海默",
                "embedder": faces.ARCFACE_MODEL_ID, "embedder_revision": rev1, "episodes": ["S01E01"],
            },
            "clusters": {"0": {"name": "opp", "n": 1, "protos": [{"episode": "S01E01", "face": 0}]}},
        }), encoding="utf-8")
        with pytest.raises(SystemExit, match="嵌入模型版本"):
            faces.load_faces("奥本海默", "S01E01")
        with pytest.raises(SystemExit, match="嵌入模型版本"):
            faces.load_clusters("奥本海默")
        with pytest.raises(SystemExit, match="嵌入模型版本"):
            faces.build_presence("奥本海默")

        # 若 faces.json 写错 embedder 标识，同样硬拒
        (vdir / "奥本海默_S01E01.faces.json").write_text(json.dumps({
            "meta": {
                "kind": "faces", "producer": "arcface", "anime": "奥本海默", "episode": "S01E01",
                "embedder": "other/backbone", "embedder_revision": rev2, "dim": 512, "shots": fp,
            },
            "faces": [{"shot": 0, "box": [0, 0, 10, 10], "score": 0.9}],
        }), encoding="utf-8")
        with pytest.raises(SystemExit, match="嵌入模型"):
            faces.load_faces("奥本海默", "S01E01")
