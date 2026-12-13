"""test_colab_worker.py：Colab Drive Worker 与 SSH Release Sentinel 单元测试。"""

import json
import sys
import time
from pathlib import Path

import pytest

from pipeline import cloud_drive
from tools import colab_worker


def test_build_job_argv_白名单与参数校验():
    probe_argv = colab_worker.build_job_argv(
        {"task": "probe", "ep_rel_path": "data/episodes/ep01"},
        "/content/venv/bin/python",
    )
    assert probe_argv[:2] == ["/content/venv/bin/python", "-c"]

    tts_argv = colab_worker.build_job_argv(
        {"task": "tts", "ep_rel_path": "data/episodes/ep01", "extra_args": "--redo 3,7"},
        "/content/venv/bin/python",
    )
    assert tts_argv == [
        "/content/venv/bin/python", "-m", "pipeline.tts", "data/episodes/ep01",
        "--config", "config/voice.cloud.json", "--redo", "3,7",
    ]

    lib_argv = colab_worker.build_job_argv(
        {"task": "captions", "lib_pool": "demo", "lib_keys": ["SP01", "SP02"], "extra_args": "--limit 10"},
        "/content/venv/bin/python",
    )
    assert lib_argv == [
        "/content/venv/bin/python", "-m", "pipeline.vindex", "captions",
        "demo", "SP01", "SP02", "--limit", "10",
    ]

    with pytest.raises(SystemExit, match="白名单"):
        colab_worker.build_job_argv({"task": "bash", "ep_rel_path": "x"}, "python3")

    with pytest.raises(ValueError, match="不支持或未授权的远端参数旗标"):
        colab_worker.build_job_argv(
            {"task": "tts", "ep_rel_path": "data/episodes/ep01", "extra_args": "--force"},
            "python3",
        )


def test_process_one_job与should_release_drive(tmp_path):
    drive_root = tmp_path / "ava_cloud"
    work_dir = tmp_path / "work"
    models_root = tmp_path / "models"
    work_dir.mkdir()
    models_root.mkdir()
    cloud_drive.ensure_drive_layout(drive_root)
    (drive_root / "code" / "pipeline").mkdir(parents=True, exist_ok=True)
    (drive_root / "code" / "pipeline" / "__init__.py").write_text("", encoding="utf-8")

    job_dir = cloud_drive.submit_drive_job(
        drive_root,
        job_id="ep_probe_test1",
        task="probe",
        ep_rel_path="data/episodes/ep-test",
    )

    # 覆盖 build_job_argv 执行一个无 GPU 依赖的轻量脚本，真实验证子进程执行、日志与输出回拷
    orig = colab_worker.build_job_argv
    try:
        def _fake_argv(req, py_exe):
            code = (
                "import pathlib; "
                "p = pathlib.Path('data/episodes/ep-test/03-audio/probe.log'); "
                "p.parent.mkdir(parents=True, exist_ok=True); "
                "p.write_text('GPU Probe: ok\\n', encoding='utf-8'); "
                "print('probe-done')"
            )
            return [py_exe, "-c", code]

        colab_worker.build_job_argv = _fake_argv  # type: ignore[assignment]
        state = colab_worker.process_one_job(drive_root, job_dir, work_dir, sys.executable, models_root)
    finally:
        colab_worker.build_job_argv = orig  # type: ignore[assignment]

    assert state == "succeeded"
    assert "probe-done" in (job_dir / "worker.log").read_text(encoding="utf-8")
    assert (job_dir / "output" / "data" / "episodes" / "ep-test" / "03-audio" / "probe.log").is_file()

    # hold 未过期时不释放；shutdown.flag 一旦存在立刻释放
    now = time.time()
    cloud_drive.write_drive_hold(drive_root, 3600, now_epoch=now)
    rel, reason = colab_worker.should_release_drive(drive_root, last_activity_epoch=now - 1000, idle_seconds=300, now_epoch=now)
    assert not rel and reason == "hold"

    cloud_drive.clear_drive_hold(drive_root)
    rel_idle, reason_idle = colab_worker.should_release_drive(drive_root, last_activity_epoch=now - 350, idle_seconds=300, now_epoch=now)
    assert rel_idle and "idle" in reason_idle

    cloud_drive.request_drive_shutdown(drive_root)
    rel_flag, reason_flag = colab_worker.should_release_drive(drive_root, last_activity_epoch=now, idle_seconds=300, now_epoch=now)
    assert rel_flag and reason_flag == "shutdown.flag"


def test_find_matching_flash_attn_wheel_精确匹配与版本排序():
    assets = [
        {
            "name": "flash_attn-2.7.4.post1+cu12torch2.8cxx11abiFALSE-cp312-cp312-linux_x86_64.whl",
            "browser_download_url": "https://example.com/2.7.4.post1.whl",
        },
        {
            "name": "flash_attn-2.8.3+cu12torch2.8cxx11abiFALSE-cp312-cp312-linux_x86_64.whl",
            "browser_download_url": "https://example.com/2.8.3.whl",
        },
        {
            "name": "flash_attn-2.9.9+cu12torch2.8cxx11abiFALSE-cp312-cp312-linux_x86_64.whl.sha256",
            "browser_download_url": "https://example.com/2.9.9.whl.sha256",
        },
        {
            "name": "flash_attn-2.9.9+cu12torch2.8cxx11abiFALSE-cp312-cp312-linux_x86_64.whl.asc",
            "browser_download_url": "https://example.com/2.9.9.whl.asc",
        },
        {
            "name": "flash_attn-2.8.3+cu12torch2.8cxx11abiTRUE-cp312-cp312-linux_x86_64.whl",
            "browser_download_url": "https://example.com/abi_true.whl",
        },
    ]
    assert (
        colab_worker.find_matching_flash_attn_wheel(
            assets, cu_tag="12", torch_mm="2.8", cxx11_abi="FALSE", py_tag="cp312"
        )
        == "https://example.com/2.8.3.whl"
    )
    # 不匹配（如 torch 2.15 + cu13）必须返回 None，不跨版本瞎猜
    assert (
        colab_worker.find_matching_flash_attn_wheel(
            assets, cu_tag="13", torch_mm="2.15", cxx11_abi="FALSE", py_tag="cp312"
        )
        is None
    )

    # _collect_release_assets：聚合多版本正式 Release 资产，跳过 draft/prerelease
    collected = colab_worker._collect_release_assets([
        {"draft": True, "prerelease": False, "assets": [{"name": "draft.whl"}]},
        {"draft": False, "prerelease": True, "assets": [{"name": "pre.whl"}]},
        {"draft": False, "prerelease": False, "assets": [{"name": "v2.whl"}]},
        {"draft": False, "prerelease": False, "assets": [{"name": "v1.whl"}]},
    ])
    assert [a["name"] for a in collected] == ["v2.whl", "v1.whl"]


def test_try_install_flash_attn_wheel_精确轮子走only_binary否则秒级跳过(monkeypatch, tmp_path):
    import io
    import subprocess
    import urllib.request

    venv_py = tmp_path / "venv" / "bin" / "python"
    cmds: list[list[str]] = []

    def make_fake_run(probe_info: dict):
        def _fake_run(cmd, **_kw):
            cmds.append(cmd)
            if len(cmd) >= 3 and cmd[1] == "-c" and "has_flash" in cmd[2]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(probe_info) + "\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        return _fake_run

    release_payload = json.dumps({
        "assets": [
            {
                "name": "flash_attn-2.8.3+cu12torch2.8cxx11abiFALSE-cp312-cp312-linux_x86_64.whl",
                "browser_download_url": "https://example.com/fa-2.8.3.whl",
            }
        ]
    }).encode("utf-8")

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=8.0: _FakeResp(release_payload))

    # 1. 匹配到轮子（L4 + CUDA 12.8 + torch 2.8）→ --only-binary :all: 安装并校验
    monkeypatch.setattr(
        subprocess,
        "run",
        make_fake_run({
            "has_flash": False,
            "cuda": "12.8",
            "torch": "2.8.0+cu128",
            "abi": "FALSE",
            "py": "cp312",
            "plat": "linux_x86_64",
            "sm_major": 8,
        }),
    )
    assert colab_worker.try_install_flash_attn_wheel(venv_py) is True
    uv_inst = [c for c in cmds if c[:3] == ["uv", "pip", "install"]]
    assert len(uv_inst) == 1
    assert "--only-binary" in uv_inst[0] and ":all:" in uv_inst[0]
    assert "https://example.com/fa-2.8.3.whl" in uv_inst[0]

    # 2. torch 2.15 + cu132 无匹配轮子 → 直接跳过，绝不调 uv install
    cmds.clear()
    monkeypatch.setattr(
        subprocess,
        "run",
        make_fake_run({
            "has_flash": False,
            "cuda": "13.2",
            "torch": "2.15.0+cu132",
            "abi": "FALSE",
            "py": "cp312",
            "plat": "linux_x86_64",
            "sm_major": 8,
        }),
    )
    assert colab_worker.try_install_flash_attn_wheel(venv_py) is False
    assert not [c for c in cmds if c[:3] == ["uv", "pip", "install"]]


def test_ensure_colab_flash_attn_回滚损坏清理与T4降级(monkeypatch, tmp_path):
    import io
    import subprocess
    import urllib.error
    import urllib.request

    venv_py = tmp_path / "venv" / "bin" / "python"
    release_payload = json.dumps([
        {
            "draft": False,
            "prerelease": False,
            "assets": [
                {
                    "name": "flash_attn-2.8.3+cu12torch2.8cxx11abiFALSE-cp312-cp312-linux_x86_64.whl",
                    "browser_download_url": "https://example.com/fa-2.8.3.whl",
                }
            ],
        }
    ]).encode("utf-8")

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    # 1. 安装后 import flash_attn 失败（verify returncode=1）→ 触发 uv pip uninstall 回滚
    cmds: list[list[str]] = []

    def _run_verify_fail(cmd, **_kw):
        cmds.append(cmd)
        if len(cmd) >= 3 and cmd[1] == "-c" and "has_flash" in cmd[2]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "spec_exists": False, "has_flash": False, "cuda": "12.8",
                    "torch": "2.8.0+cu128", "abi": "FALSE", "py": "cp312",
                    "plat": "linux_x86_64", "sm_major": 8,
                }) + "\n",
                "",
            )
        if cmd == [str(venv_py), "-c", "import flash_attn"]:
            return subprocess.CompletedProcess(cmd, 1, "", "ImportError: undefined symbol")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=8.0: _FakeResp(release_payload))
    monkeypatch.setattr(subprocess, "run", _run_verify_fail)
    assert colab_worker.ensure_colab_flash_attn(venv_py) == (False, False)
    assert [str(venv_py), "-c", "import flash_attn"] in cmds
    assert any(c[:3] == ["uv", "pip", "uninstall"] and "flash-attn" in c for c in cmds)

    # 2. 环境里残留 ABI 失配的 flash_attn（spec_exists=True, has_flash=False），
    #    即使在 T4（sm_major=7）或 torch 2.15 无轮子场景也必须清理卸载并标 mutated=True
    for probe_info in (
        {"spec_exists": True, "has_flash": False, "cuda": "12.4", "torch": "2.6.0+cu124", "abi": "FALSE", "py": "cp312", "plat": "linux_x86_64", "sm_major": 7},
        {"spec_exists": True, "has_flash": False, "cuda": "13.2", "torch": "2.15.0+cu132", "abi": "FALSE", "py": "cp312", "plat": "linux_x86_64", "sm_major": 8},
    ):
        cmds.clear()
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, _info=probe_info, **_kw: (
                cmds.append(cmd)
                or (
                    subprocess.CompletedProcess(cmd, 0, json.dumps(_info) + "\n", "")
                    if len(cmd) >= 3 and cmd[1] == "-c" and "spec_exists" in cmd[2]
                    else subprocess.CompletedProcess(cmd, 0, "", "")
                )
            ),
        )
        assert colab_worker.ensure_colab_flash_attn(venv_py) == (False, True)
        assert any(c[:3] == ["uv", "pip", "uninstall"] and "flash-attn" in c for c in cmds)

    # 3. 干净 T4（sm_major=7, spec_exists=False）直接短路，不触网也不调 uv
    cmds.clear()

    def _boom(*_a, **_kw):
        raise AssertionError("T4 不支持 flash-attn2，不得请求 GitHub API")

    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: (
            cmds.append(cmd)
            or subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "spec_exists": False, "has_flash": False, "cuda": "12.4",
                    "torch": "2.6.0+cu124", "abi": "FALSE", "py": "cp312",
                    "plat": "linux_x86_64", "sm_major": 7,
                }) + "\n",
                "",
            )
        ),
    )
    assert colab_worker.ensure_colab_flash_attn(venv_py) == (False, False)
    assert len(cmds) == 1

    # 4. GitHub API 限流/超时优雅降级，不调 uv pip install
    cmds.clear()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_kw: (_ for _ in ()).throw(urllib.error.URLError("timeout")))
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: (
            cmds.append(cmd)
            or subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "spec_exists": False, "has_flash": False, "cuda": "12.8",
                    "torch": "2.8.0+cu128", "abi": "FALSE", "py": "cp312",
                    "plat": "linux_x86_64", "sm_major": 8,
                }) + "\n",
                "",
            )
        ),
    )
    assert colab_worker.ensure_colab_flash_attn(venv_py) == (False, False)
    assert not [c for c in cmds if c[:3] == ["uv", "pip", "install"]]


def test_parse_captions_extra_tokens_拒绝tts专用shard参数():
    """D178 P1-7：captions 任务不得透传 tts 专属 --shard 参数。"""
    for raw in ("--shard 1/2", "--shard=1/2", "SP01 --shard 2/3"):
        with pytest.raises(ValueError, match="仅支持 tts"):
            colab_worker._parse_captions_extra_tokens(raw, "data/episodes/01-test")


def test_colab_cloud_packages_与_venv_manifest指纹契约(tmp_path: Path):
    """Colab 装包单一真源须锁住 qwen-tts/transformers/sentence-transformers 跨栈边界且不覆写宿主 torch。"""
    pkgs = colab_worker.COLAB_CLOUD_PACKAGES
    assert any(p.startswith("qwen-tts") and "<0.2" in p for p in pkgs)
    assert any(p.startswith("transformers") and "<5" in p for p in pkgs)
    assert any(p.startswith("sentence-transformers") and "<6" in p for p in pkgs)
    assert not any(p == "torch" or p.startswith("torch==") or p.startswith("torch>") for p in pkgs)

    argv = colab_worker.build_colab_pip_install_argv(Path("/content/venv/bin/python"), Path("/content/repo"))
    assert argv[:7] == ["uv", "pip", "install", "--python", "/content/venv/bin/python", "-e", "/content/repo"]
    assert tuple(argv[7:]) == pkgs

    # 规格指纹对 py / host_torch / host_cuda / packages 任一变动均敏感
    base = colab_worker.build_venv_manifest(py_tag="py312", host_torch="2.8.0+cu128", host_cuda="12.8")
    diff_torch = colab_worker.build_venv_manifest(py_tag="py312", host_torch="2.9.0+cu128", host_cuda="12.8")
    diff_cuda = colab_worker.build_venv_manifest(py_tag="py312", host_torch="2.8.0+cu128", host_cuda="12.9")
    diff_pkgs = colab_worker.build_venv_manifest(
        py_tag="py312", host_torch="2.8.0+cu128", host_cuda="12.8", packages=(*pkgs, "extra==1.0")
    )
    assert len({base["spec_hash"], diff_torch["spec_hash"], diff_cuda["spec_hash"], diff_pkgs["spec_hash"]}) == 4

    venv_dir = tmp_path / "venv"
    venv_dir.mkdir()
    ok_missing, reason_missing = colab_worker.validate_venv_manifest(venv_dir, base)
    assert ok_missing is False and "缺少" in reason_missing

    colab_worker.write_venv_manifest(venv_dir, base)
    assert colab_worker.validate_venv_manifest(venv_dir, base)[0] is True

    ok_drift, reason_drift = colab_worker.validate_venv_manifest(venv_dir, diff_torch)
    assert ok_drift is False and "host_torch" in reason_drift


def test_ensure_colab_venv_缓存命中与宿主ABI漂移自动重建(tmp_path: Path, monkeypatch):
    import subprocess

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    venv_dir = tmp_path / "venv"
    cmds: list[list[str]] = []
    abi_state = {"py": "py312", "host_torch": "2.8.0+cu128", "host_cuda": "12.8"}

    def _fake_runner(cmd, **_kw):
        cmds.append(list(cmd))
        if len(cmd) >= 3 and cmd[1] == "-c" and "host_torch" in cmd[2]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(abi_state) + "\n", "")
        if cmd[:3] == ["uv", "venv", "--system-site-packages"]:
            py = Path(cmd[-1]) / "bin" / "python"
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("#!/bin/sh\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(colab_worker.shutil, "which", lambda n: "/usr/bin/uv" if n == "uv" else None)
    monkeypatch.setattr(colab_worker, "ensure_colab_flash_attn", lambda *_a, **_kw: (False, False))
    monkeypatch.setattr(colab_worker, "try_install_flash_attn_wheel", lambda *_a, **_kw: False)

    # 1. 首次冷构建：执行 uv venv --system-site-packages + uv pip install，落盘 manifest
    out_py = colab_worker.ensure_colab_venv(repo_dir, venv_dir, use_drive_cache=False, runner=_fake_runner)
    assert out_py == venv_dir / "bin" / "python"
    assert any(c[:3] == ["uv", "venv", "--system-site-packages"] for c in cmds)
    assert any(c[:3] == ["uv", "pip", "install"] for c in cmds)
    assert (venv_dir / colab_worker.COLAB_VENV_MANIFEST_NAME).is_file()

    # 2. 同 ABI 二次进入：命中已有 venv，零重装
    cmds.clear()
    colab_worker.ensure_colab_venv(repo_dir, venv_dir, use_drive_cache=False, runner=_fake_runner)
    assert not any(c[:2] == ["uv", "venv"] or c[:3] == ["uv", "pip", "install"] for c in cmds)

    # 3. Colab 宿主升级 PyTorch ABI → 识别指纹失配，自动清理并重建
    abi_state["host_torch"] = "2.9.0+cu128"
    cmds.clear()
    colab_worker.ensure_colab_venv(repo_dir, venv_dir, use_drive_cache=False, runner=_fake_runner)
    assert any(c[:3] == ["uv", "venv", "--system-site-packages"] for c in cmds)
    assert any(c[:3] == ["uv", "pip", "install"] for c in cmds)

    # 4. Drive 缓存存在但宿主 CUDA 升级 → 恢复后识别旧清单失配，重建并刷新缓存
    drive_cache = tmp_path / "drive_cache"
    drive_cache.mkdir()
    tar_path = drive_cache / "ava_venv_py312.tar.gz"
    assert colab_worker.publish_colab_venv_cache(venv_dir, tar_path, scratch_dir=tmp_path / "scratch", force=True)
    import shutil
    shutil.rmtree(venv_dir)
    abi_state["host_cuda"] = "12.9"
    cmds.clear()
    colab_worker.ensure_colab_venv(
        repo_dir, venv_dir, drive_cache_dir=drive_cache, use_drive_cache=True, runner=_fake_runner
    )
    assert any(c[:3] == ["uv", "pip", "install"] for c in cmds)
    new_mf = json.loads((venv_dir / colab_worker.COLAB_VENV_MANIFEST_NAME).read_text(encoding="utf-8"))
    assert new_mf["host_cuda"] == "12.9"


def test_colab_bootstrap_notebook_语法合法且委托单一真源():
    import ast

    nb_path = colab_worker.REPO_DIR / "tools" / "ava_colab_bootstrap.ipynb"
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    code_cells = [c for c in nb.get("cells", []) if c.get("cell_type") == "code"]
    assert len(code_cells) == 1
    src = "".join(code_cells[0].get("source", []))
    ast.parse(src, filename=str(nb_path))
    assert "colab_worker.ensure_colab_venv(" in src
    assert "qwen-tts" not in src


