"""纯函数测试：tools/motion_decompose.py 延迟导入、几何缩放、16:9 各向同性法线、内羽化混合、缓存安全与 data/ 防误建守卫。

不依赖外置盘、模型权重或 GPU，三平台 CI 直接运行。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image
import pytest

from tools import motion_decompose as MD


def test_motion_decompose_import_has_no_heavy_deps():
    """顶层导入 tools.motion_decompose 不拖入 torch / transformers / onnxruntime / scipy / numpy。"""
    code = (
        "import sys; from tools import motion_decompose; "
        "bad = [m for m in ('torch', 'transformers', 'onnxruntime', 'scipy', 'numpy') if m in sys.modules]; "
        "assert not bad, f'违规顶层导入: {bad}'"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_compute_depth_input_size_preserves_aspect_and_patch_multiple():
    w16, h16 = MD.compute_depth_input_size(1920, 1080)
    assert (w16, h16) == (924, 518)
    assert w16 % 14 == 0 and h16 % 14 == 0

    wv, hv = MD.compute_depth_input_size(1080, 1920)
    assert (wv, hv) == (518, 924)
    assert wv % 14 == 0 and hv % 14 == 0

    wsq, hsq = MD.compute_depth_input_size(1024, 1024)
    assert (wsq, hsq) == (518, 518)

    with pytest.raises(ValueError):
        MD.compute_depth_input_size(0, 1080)
    with pytest.raises(ValueError):
        MD.compute_depth_input_size(1920, -10)


def test_normalize_depth_percentiles_handles_outliers_constant_and_bad_bounds():
    base = np.linspace(10.0, 20.0, 1000, dtype=np.float32).reshape(20, 50)
    base[0, 0] = -9999.0
    base[-1, -1] = 9999.0
    norm = MD.normalize_depth_percentiles(base)
    assert norm.dtype == np.float32
    assert float(norm.min()) == 0.0 and float(norm.max()) == 1.0
    # 中位值应稳定靠近 0.5，而非被极端离群像素压扁
    assert 0.45 <= float(np.median(norm)) <= 0.55

    const = np.full((10, 10), 7.5, dtype=np.float32)
    assert np.all(MD.normalize_depth_percentiles(const) == 0.0)

    with pytest.raises(ValueError):
        MD.normalize_depth_percentiles(np.array([], dtype=np.float32))
    for bad_lo, bad_hi in [(-1.0, 99.0), (50.0, 50.0), (80.0, 20.0), (0.0, 101.0), (float("nan"), 99.0)]:
        with pytest.raises(ValueError, match="分位区间"):
            MD.normalize_depth_percentiles(base, low=bad_lo, high=bad_hi)


def test_depth_to_normal_rgb_flat_slopes_and_16_9_isotropy():
    flat = np.full((32, 32), 0.5, dtype=np.float32)
    n_flat = MD.depth_to_normal_rgb(flat, strength=16.0, sigma=1.0)
    assert n_flat.shape == (32, 32, 3) and n_flat.dtype == np.uint8
    center = n_flat[16, 16]
    assert tuple(int(v) for v in center) == (128, 128, 255)

    # 左低右高斜坡（gx > 0 → nx < 0 → R < 128）
    ramp_x = np.tile(np.linspace(0.0, 1.0, 64, dtype=np.float32), (64, 1))
    n_rx = MD.depth_to_normal_rgb(ramp_x, strength=16.0, sigma=1.0)
    assert int(n_rx[32, 32, 0]) < 110
    assert abs(int(n_rx[32, 32, 1]) - 128) <= 2

    # 上低下高斜坡（gy > 0 → ny > 0 → G > 128）
    ramp_y = np.tile(np.linspace(0.0, 1.0, 64, dtype=np.float32)[:, None], (1, 64))
    n_ry = MD.depth_to_normal_rgb(ramp_y, strength=16.0, sigma=1.0)
    assert int(n_ry[32, 32, 1]) > 145
    assert abs(int(n_ry[32, 32, 0]) - 128) <= 2

    # 16:9 非方形画幅上各向同性 45° 斜坡（每像素 dx == dy）：|nx| 与 |ny| 必须相等，绝不可被拉长 1.78×
    yy, xx = np.mgrid[0:90, 0:160].astype(np.float32)
    iso_16_9 = (xx + yy) / 250.0
    n_iso = MD.depth_to_normal_rgb(iso_16_9, strength=16.0, sigma=1.0)
    r_c, g_c, b_c = (int(v) for v in n_iso[45, 80])
    nx_mag = 128 - r_c
    ny_mag = g_c - 128
    assert nx_mag > 15 and ny_mag > 15
    assert abs(nx_mag - ny_mag) <= 1, f"16:9 各向同性斜坡法线畸变：R={r_c}, G={g_c}, B={b_c}"


def test_dilate_binary_mask_radius():
    m = np.zeros((15, 15), dtype=bool)
    m[7, 7] = True
    assert int(MD.dilate_binary_mask(m, 0).sum()) == 1
    d1 = MD.dilate_binary_mask(m, 1)
    assert int(d1.sum()) == 9 and d1[6, 6] and d1[8, 8] and not d1[5, 7]
    d2 = MD.dilate_binary_mask(m, 2)
    assert int(d2.sum()) == 25 and d2[5, 5] and d2[9, 9] and not d2[4, 7]


def test_blend_inpainted_background_strict_interior_feather_and_validation():
    orig = np.full((64, 64, 3), 0.2, dtype=np.float32)
    inp = np.full((64, 64, 3), 0.9, dtype=np.float32)
    mask = np.zeros((64, 64), dtype=np.float32)
    mask[20:44, 20:44] = 1.0

    comp = MD.blend_inpainted_background(orig, inp, mask, feather_sigma=2.0)
    # 遮罩外所有像素——包含紧贴边界仅 1px 外侧——必须 100% 严格保留原图 0.2（零 LaMa 外溢）
    assert np.allclose(comp[mask == 0.0], 0.2, atol=1e-6)
    assert np.allclose(comp[19, 32], 0.2, atol=1e-6)
    assert np.allclose(comp[44, 32], 0.2, atol=1e-6)
    # 遮罩正中心应完全采用补全值 0.9
    assert np.allclose(comp[32, 32], 0.9, atol=1e-4)
    # 遮罩最内侧边界平滑过渡（严格落在原图与补全值之间，无阶跃突变）
    edge_val = float(comp[20, 32, 0])
    assert 0.2 < edge_val < 0.7

    # feather_sigma=0.0 时半透明软遮罩 0.5 必须精确按 0.5 混合（不得乘 1.25 失真）
    half_mask = np.full((64, 64), 0.5, dtype=np.float32)
    comp0 = MD.blend_inpainted_background(orig, inp, half_mask, feather_sigma=0.0)
    assert np.allclose(comp0, 0.55, atol=1e-5)

    # 软遮罩（<= 0.5）配 feather_sigma > 0 不应被归零
    soft_box = np.zeros((64, 64), dtype=np.float32)
    soft_box[16:48, 16:48] = 0.4
    comp_soft = MD.blend_inpainted_background(orig, inp, soft_box, feather_sigma=2.0)
    assert np.allclose(comp_soft[soft_box == 0.0], 0.2, atol=1e-6)
    assert np.allclose(comp_soft[32, 32], 0.2 * 0.6 + 0.9 * 0.4, atol=1e-4)

    # 细长发丝（1px 核心 + 6px 窄膨胀带）传 core_mask：核心区 100% 抹除零鬼影、遮罩外 1px 严格零外溢
    core_hair = np.zeros((64, 64), dtype=np.float32)
    core_hair[10:54, 32] = 1.0
    thin_dilated = MD.dilate_binary_mask(core_hair > 0.5, 3).astype(np.float32)
    comp_hair = MD.blend_inpainted_background(orig, inp, thin_dilated, feather_sigma=4.0, core_mask=core_hair)
    assert np.allclose(comp_hair[core_hair > 0.5], 0.9, atol=1e-6)
    assert np.allclose(comp_hair[thin_dilated == 0.0], 0.2, atol=1e-6)

    # 非法形状（含 2D 灰度数组、错配 core_mask）与非有限 sigma 均须报错
    with pytest.raises(ValueError, match="形状不一致"):
        MD.blend_inpainted_background(orig, inp[:32, :32], mask)
    with pytest.raises(ValueError, match="形状不一致"):
        MD.blend_inpainted_background(orig[:, :, 0], inp[:, :, 0], mask)
    with pytest.raises(ValueError, match="core_mask 形状不一致"):
        MD.blend_inpainted_background(orig, inp, mask, core_mask=mask[:16, :16])
    for bad_sigma in (-0.5, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="feather_sigma"):
            MD.blend_inpainted_background(orig, inp, mask, feather_sigma=bad_sigma)


def test_input_fingerprint_cache_validity_and_stale_inspect_guard(tmp_path: Path):
    src = tmp_path / "frame.png"
    src.write_bytes(b"fake-png-v1")
    opts = {"with_depth": False, "dilate_px": 16}

    fp1 = MD.input_fingerprint(src, opts)
    assert fp1 == MD.input_fingerprint(src, dict(opts))
    assert fp1 != MD.input_fingerprint(src, {"with_depth": False, "dilate_px": 24})
    src.write_bytes(b"fake-png-v2")
    fp2 = MD.input_fingerprint(src, opts)
    assert fp2 != fp1

    out_dir = tmp_path / "ch"
    out_dir.mkdir()
    for name in ("color.png", "fg.png", "bg_clean.png"):
        (out_dir / name).write_bytes(b"x")
    # 磁盘残留一张旧图的 inspect.jpg，但 meta.files.inspect 为 None：绝不能假命中！
    (out_dir / "inspect.jpg").write_bytes(b"stale-img1-inspect")
    meta = {
        "fingerprint": fp2,
        "files": {
            "color": str(out_dir / "color.png"),
            "fg": str(out_dir / "fg.png"),
            "bg_clean": str(out_dir / "bg_clean.png"),
            "depth": None,
            "normal": None,
            "inspect": None,
        },
    }
    (out_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

    assert MD.cache_is_valid(out_dir, fp2, with_depth=False, inspect=False) is True
    assert MD.cache_is_valid(out_dir, fp1, with_depth=False, inspect=False) is False
    assert MD.cache_is_valid(out_dir, fp2, with_depth=True, inspect=False) is False
    assert MD.cache_is_valid(out_dir, fp2, with_depth=False, inspect=True) is False

    # with_depth=False 时改 normal_strength 不应使缓存选项变化；with_depth=True 时必须变化
    opt_nd_a = MD._build_cache_options(with_depth=False, dilate_px=16, feather_sigma=4.0, normal_strength=10.0)
    opt_nd_b = MD._build_cache_options(with_depth=False, dilate_px=16, feather_sigma=4.0, normal_strength=32.0)
    assert opt_nd_a == opt_nd_b
    opt_wd_a = MD._build_cache_options(with_depth=True, dilate_px=16, feather_sigma=4.0, normal_strength=10.0)
    opt_wd_b = MD._build_cache_options(with_depth=True, dilate_px=16, feather_sigma=4.0, normal_strength=32.0)
    assert opt_wd_a != opt_wd_b


def test_decompose_image_exif_cleanup_and_zero_inference_inspect_backfill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """验证 EXIF 转正、覆写清理残余旧文件，以及仅补 --inspect 时零重跑模型直接读盘生成拼图。"""
    # 构造带 EXIF Orientation=6（90° CW，存储 20x10 旋转后应变为 10x20）的 JPEG
    src = tmp_path / "rotated.jpg"
    im = Image.new("RGB", (20, 10), (30, 80, 140))
    exif = im.getexif()
    exif[274] = 6  # Orientation = Rotate 90 CW
    im.save(src, format="JPEG", exif=exif)

    out_dir = tmp_path / "out_ch"
    out_dir.mkdir()
    # 预先塞入旧残余产物，验证非 --with-depth / 非 --inspect 覆写后被清除
    (out_dir / "inspect.jpg").write_bytes(b"old")
    (out_dir / "depth.png").write_bytes(b"old")
    (out_dir / "normal.png").write_bytes(b"old")

    calls = {"biref": 0, "lama": 0}

    def fake_biref(img):
        calls["biref"] += 1
        return np.full((img.height, img.width), 0.5, dtype=np.float32)

    def fake_lama(img, alpha, *, dilate_px, feather_sigma):
        calls["lama"] += 1
        return img.copy()

    monkeypatch.setattr(MD, "_run_birefnet", fake_biref)
    monkeypatch.setattr(MD, "_run_lama", fake_lama)
    monkeypatch.setattr(MD, "_ensure_model_cache_ready", lambda: None)

    # 第 1 遍：不带 --inspect / --with-depth
    meta1 = MD.decompose_image(src, out_dir, with_depth=False, inspect=False)
    assert calls == {"biref": 1, "lama": 1}
    assert (meta1["width"], meta1["height"]) == (10, 20), "EXIF Orientation=6 应转正为 10×20"
    assert not (out_dir / "inspect.jpg").exists()
    assert not (out_dir / "depth.png").exists()
    assert not (out_dir / "normal.png").exists()

    # 第 2 遍：同图同参追加 --inspect，必须零推理直接读盘补生 inspect.jpg
    meta2 = MD.decompose_image(src, out_dir, with_depth=False, inspect=True)
    assert calls == {"biref": 1, "lama": 1}, "通道指纹已命中时仅补 --inspect 不应重跑神经网络"
    assert meta2["files"]["inspect"] == str(out_dir / "inspect.jpg")
    assert (out_dir / "inspect.jpg").is_file()
    assert MD.cache_is_valid(out_dir, meta2["fingerprint"], with_depth=False, inspect=True) is True


def test_decompose_image_cold_cache_hits_on_second_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """冷缓存首次下载后 model_revision 从 None 变为真实 commit sha，第二次同参必须直接命中缓存不重跑。"""
    src = tmp_path / "cold.png"
    Image.new("RGB", (16, 16), (40, 50, 60)).save(src, format="PNG")
    out_dir = tmp_path / "cold_out"

    revs: dict[str, str | None] = {MD.BIREFNET_REPO: None, MD.LAMA_REPO: None}
    calls = {"biref": 0, "lama": 0}

    def fake_rev(repo_id: str) -> str | None:
        return revs.get(repo_id)

    def fake_biref(img):
        calls["biref"] += 1
        revs[MD.BIREFNET_REPO] = "deadbeef1111"
        return np.full((img.height, img.width), 0.5, dtype=np.float32)

    def fake_lama(img, alpha, *, dilate_px, feather_sigma):
        calls["lama"] += 1
        revs[MD.LAMA_REPO] = "cafebabe2222"
        return img.copy()

    monkeypatch.setattr(MD.paths, "model_revision", fake_rev)
    monkeypatch.setattr(MD, "_run_birefnet", fake_biref)
    monkeypatch.setattr(MD, "_run_lama", fake_lama)
    monkeypatch.setattr(MD, "_ensure_model_cache_ready", lambda: None)

    m1 = MD.decompose_image(src, out_dir, with_depth=False, inspect=False)
    assert calls == {"biref": 1, "lama": 1}
    assert m1["options"]["birefnet_rev"] == "deadbeef1111"
    assert m1["options"]["lama_rev"] == "cafebabe2222"

    m2 = MD.decompose_image(src, out_dir, with_depth=False, inspect=False)
    assert calls == {"biref": 1, "lama": 1}, "冷缓存首次下载完成后，第二次同参必须命中缓存"
    assert m2["fingerprint"] == m1["fingerprint"]


def test_data_guard_blocks_auto_creating_data_and_missing_env_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """遵守 AGENTS.md 硬约束：脚本绝不自动创建 data/，缺 HF_HUB_CACHE 环境变量不裸抛 KeyError。"""
    fake_data = tmp_path / "data"
    monkeypatch.setattr(MD.paths, "DATA", fake_data)
    monkeypatch.setattr(MD.paths, "MODELS", fake_data / "models")

    # 1. 删除 HF_HUB_CACHE 环境变量时，应回退到 data/models/hub 并触发 require_data（而非 KeyError）
    monkeypatch.delenv("HF_HUB_CACHE", raising=False)
    with pytest.raises(SystemExit, match="不存在"):
        MD._ensure_model_cache_ready()
    assert not fake_data.exists()

    # 2. 误建空 data/（缺 data/library 骨架）时，同样必须拦截
    fake_data.mkdir()
    with pytest.raises(SystemExit, match="骨架不全"):
        MD._ensure_model_cache_ready()
    fake_data.rmdir()

    # 3. 即使 HF_HUB_CACHE 指向外部 /tmp，只要 --out-dir 落在未建的 data/ 下，decompose_image 也必须拦截且绝不建 data/
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "ext_hf"))
    src = tmp_path / "sample.png"
    Image.new("RGB", (16, 16), (50, 60, 70)).save(src, format="PNG")
    with pytest.raises(SystemExit, match="不存在"):
        MD.decompose_image(src, fake_data / "episodes" / "ep1" / "ch")
    assert not fake_data.exists()
